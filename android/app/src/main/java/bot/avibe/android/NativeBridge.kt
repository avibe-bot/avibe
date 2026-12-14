package bot.avibe.android

import android.webkit.WebView
import androidx.webkit.JavaScriptReplyProxy
import androidx.webkit.ScriptHandler
import androidx.webkit.WebMessageCompat
import androidx.webkit.WebViewCompat
import androidx.webkit.WebViewFeature
import org.json.JSONException
import org.json.JSONObject

internal class NativeBridge(
    private val webView: WebView,
    private val instance: WebOrigin,
    private val policy: NavigationPolicy,
    private val canOpenExternal: () -> Boolean,
    private val openExternal: (String) -> Boolean,
) {
    private val metadata = JSONObject()
        .put("contract", 1)
        .put("platform", "android")
        .put("shellVersion", "${BuildConfig.VERSION_NAME} (${BuildConfig.VERSION_CODE})")
        .put("capabilities", JSONObject().put("app", 1))
    private var script: ScriptHandler? = null
    private var replyToDocument: JavaScriptReplyProxy? = null

    fun install(): Boolean {
        if (!WebViewFeature.isFeatureSupported(WebViewFeature.WEB_MESSAGE_LISTENER) ||
            !WebViewFeature.isFeatureSupported(WebViewFeature.DOCUMENT_START_SCRIPT)
        ) return false

        val source = webView.context.assets.open("native-bridge.js").bufferedReader().use { it.readText() }
        val javascript = source
            .replace("__AVIBE_ORIGIN__", JSONObject.quote(instance.url))
            .replace("__AVIBE_METADATA__", metadata.toString())
        val origins = setOf(instance.url)
        WebViewCompat.addWebMessageListener(webView, PORT, origins) { view, message, origin, mainFrame, reply ->
            if (view === webView && script != null) receive(message, origin.toString(), mainFrame, reply)
        }
        try {
            script = WebViewCompat.addDocumentStartJavaScript(webView, javascript, origins)
        } catch (_: UnsupportedOperationException) {
            WebViewCompat.removeWebMessageListener(webView, PORT)
            return false
        }
        return true
    }

    fun clearDocument() {
        replyToDocument = null
    }

    fun emit(event: String) {
        replyToDocument?.postMessage(JSONObject().put("event", event).put("payload", JSONObject.NULL).toString())
    }

    fun close() {
        script?.remove()
        if (script != null) WebViewCompat.removeWebMessageListener(webView, PORT)
        script = null
        clearDocument()
    }

    private fun receive(
        message: WebMessageCompat,
        origin: String,
        mainFrame: Boolean,
        reply: JavaScriptReplyProxy,
    ) {
        if (message.type != WebMessageCompat.TYPE_STRING) return
        val data = message.data ?: return
        if (data.length > 16_384) return
        val request = try {
            JSONObject(data)
        } catch (_: JSONException) {
            reply.postMessage(error("invalid_request", "Expected a JSON request object.").toString())
            return
        }
        val id = (request.opt("id") as? String)?.takeIf { it.length in 1..32 }
        if (!policy.allowsBridge(origin, mainFrame)) {
            val denied = error("forbidden", "The sender is outside the selected instance main frame.")
            reply.postMessage(denied.put("id", id).toString())
            return
        }
        if (request.length() == 1 && request.opt("subscribe") == true) {
            replyToDocument = reply
            return
        }
        val method = request.opt("method") as? String
        val params = request.optJSONObject("params")
        val response = if (id == null || method.isNullOrEmpty() || params == null) {
            error("invalid_request", "Expected a method and a parameters object.")
        } else {
            answer(method, params)
        }
        reply.postMessage(response.put("id", id).toString())
    }

    private fun answer(method: String, params: JSONObject): JSONObject = when (method) {
        "app.info" -> if (params.length() == 0) success(metadata)
        else error("invalid_argument", "app.info takes no parameters.")
        "app.openExternal" -> {
            val url = params.opt("url") as? String
            when {
                params.length() != 1 || url == null || !isExternalAppUrl(url) ->
                    error("invalid_argument", "Expected an HTTP, HTTPS, mailto, or tel URL.")
                !canOpenExternal() -> error("forbidden", "The selected instance is not visible.")
                else -> success(JSONObject().put("opened", openExternal(url)))
            }
        }
        else -> error("unsupported", "This native method is unavailable.")
    }

    private fun success(result: JSONObject): JSONObject = JSONObject().put("ok", true).put("result", result)

    private fun error(code: String, message: String): JSONObject = JSONObject().put("ok", false)
        .put("error", JSONObject().put("code", code).put("message", message))

    private companion object {
        const val PORT = "avibeNativePort"
    }
}
