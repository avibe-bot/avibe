package bot.avibe.android

import android.annotation.SuppressLint
import android.app.Activity
import android.net.Uri
import android.webkit.WebResourceRequest
import android.webkit.WebResourceResponse
import android.webkit.WebView
import android.webkit.WebViewClient
import androidx.webkit.WebMessageCompat
import androidx.webkit.WebViewAssetLoader
import androidx.webkit.WebViewCompat
import org.json.JSONException
import org.json.JSONObject
import java.io.ByteArrayInputStream

/** The package origin is the only page admitted in this WebView. */
internal class MobileOnboardingView(
    activity: Activity,
    private val session: MobileAccountSession,
    private val canRestore: Boolean,
    private val documentStart: Boolean,
    private val onSelected: (InstanceSelection) -> Unit,
    private val openExternal: (String) -> Boolean,
    private val openPage: (String, () -> Unit) -> Boolean,
    private val returnToRuntime: Boolean,
    private val onAccountSettled: (JSONObject) -> Unit,
    private val beforeLogout: () -> Unit,
    private val leaveOnboarding: () -> Unit,
    private val showInstances: () -> Unit,
    onStatusBarColor: (Int) -> Unit,
    private val theme: ChosenTheme = ChosenTheme.SYSTEM,
) {
    val view = theme.wrap(activity).let { themed ->
        WebView(themed).apply { setBackgroundColor(themed.getColor(R.color.page_background)) }
    }
    private var closed = false
    private var busy = false
    private var restored = false
    private var handlingBack = false
    private val statusBar = PageStatusBar(view, requireNotNull(WebOrigin.fromUrl(ORIGIN)),
        { !closed && trustedPage(view.url?.let(Uri::parse)) }, onStatusBarColor)

    @SuppressLint("SetJavaScriptEnabled")
    fun open(fragment: String) {
        val loader = WebViewAssetLoader.Builder().addPathHandler("/", WebViewAssetLoader.AssetsPathHandler(view.context)).build()
        view.settings.apply {
            javaScriptEnabled = true
            allowFileAccess = false
            allowContentAccess = false
            javaScriptCanOpenWindowsAutomatically = false
        }
        val assets = view.context.assets
        val script = assets.open("mobile-bridge.js").bufferedReader().use { it.readText() }
            .replace("__AVIBE_MOBILE_ORIGIN__", JSONObject.quote(ORIGIN))
        val page = theme.applyTo(assets.open("mobile/mobile.html").bufferedReader().use { it.readText() })
        val bundledPage = (if (documentStart) page else installBundledMobileBridge(page, script)).toByteArray(Charsets.UTF_8)
        view.webViewClient = object : WebViewClient() {
            override fun shouldOverrideUrlLoading(view: WebView, request: WebResourceRequest) = true
            override fun onPageCommitVisible(view: WebView, url: String) {
                if (trustedPage(Uri.parse(url))) statusBar.pageVisible()
            }
            override fun shouldInterceptRequest(view: WebView, request: WebResourceRequest): WebResourceResponse =
                if (request.method == "GET" && trustedAsset(request.url) && (!request.isForMainFrame || trustedPage(request.url))) {
                    if (trustedPage(request.url)) {
                        WebResourceResponse("text/html", "utf-8", ByteArrayInputStream(bundledPage))
                    } else loader.shouldInterceptRequest(request.url) ?: denied()
                } else denied()
        }
        statusBar.install()
        WebViewCompat.addWebMessageListener(view, PORT, setOf(ORIGIN)) { source, message, origin, mainFrame, reply ->
            if (closed || source !== view || origin.toString() != ORIGIN || !mainFrame || !trustedPage(view.url?.let(Uri::parse))) {
                return@addWebMessageListener
            }
            val raw = if (message.type == WebMessageCompat.TYPE_STRING) message.data else null
            val request = raw?.takeIf { it.length <= 4096 }?.let {
                try { JSONObject(it) } catch (_: JSONException) { null }
            }
            val id = request?.opt("id") as? String ?: return@addWebMessageListener
            fun send(result: JSONObject) { if (!closed) reply.postMessage(result.put("id", id).toString()) }
            val method = request.opt("method") as? String
            val params = request.optJSONObject("params")
            if (method == null || params == null || request.length() != 3) {
                send(error("invalid_request"))
                return@addWebMessageListener
            }
            val keys = METHODS[method]
            if (keys == null) {
                send(error("unsupported"))
                return@addWebMessageListener
            }
            if (params.keys().asSequence().toSet() != keys) {
                send(error("invalid_argument"))
                return@addWebMessageListener
            }
            if (method == "auth.providers") {
                send(success(JSONObject().put("providers", org.json.JSONArray()).put("passkey", false)))
                return@addWebMessageListener
            }
            if (busy) {
                send(error("busy"))
                return@addWebMessageListener
            }
            if (method == "app.openExternal") {
                val url = params.opt("url") as? String
                if (url == null || url !in HELP_LINKS) send(error("forbidden"))
                else send(success(JSONObject().put("opened", openExternal(url))))
                return@addWebMessageListener
            }
            if (method == "app.openPage") {
                val page = params.opt("page") as? String
                if (page !in ACCOUNT_PAGES) {
                    send(error("forbidden"))
                    return@addWebMessageListener
                }
                busy = true
                if (!openPage(requireNotNull(page)) {
                        busy = false
                        // The browser owns its sign-in and cannot attest to account deletion.
                        send(success(JSONObject().put("completed", false)))
                    }) {
                    busy = false
                    send(error("browser_unavailable"))
                }
                return@addWebMessageListener
            }
            if (method == "session.logout") beforeLogout()
            if (!returnToRuntime && method in setOf("app.returnToInstance", "app.dismiss")) {
                send(error("runtime_unavailable"))
                return@addWebMessageListener
            }
            busy = true
            session.submit(method, params, canRestore && !restored && method == "session.bootstrap") { result ->
                if (closed) return@submit
                busy = false
                result.fold(onSuccess = { answer ->
                    if (method == "session.bootstrap") restored = true
                    (answer.result as? JSONObject)?.takeIf { it.has("status") }?.let(onAccountSettled)
                    send(success(answer.result))
                    answer.selection?.let { selected -> view.post { if (!closed) onSelected(selected) } }
                }, onFailure = {
                    val failure = it as? AccountError
                    send(error(failure?.code ?: "network", failure?.retryAfter))
                })
            }
        }
        if (documentStart) WebViewCompat.addDocumentStartJavaScript(view, script, setOf(ORIGIN))
        view.loadUrl("$ORIGIN/mobile/mobile.html${if (fragment.isEmpty()) "" else "#$fragment"}")
    }

    fun back() {
        if (busy || closed || handlingBack) return
        handlingBack = true
        view.evaluateJavascript(PRESS_BACK) { handled ->
            if (!closed) {
                handlingBack = false
                if (handled == "false" && !busy) leavePage()
            }
        }
    }

    private fun leavePage() {
        if (!returnToRuntime) {
            leaveOnboarding()
            return
        }
        busy = true
        session.submit("app.returnToInstance", JSONObject(), false) { result ->
            if (!closed) {
                busy = false
                val selected = result.getOrNull()?.selection
                if (selected == null) showInstances() else onSelected(selected)
            }
        }
    }

    /** Answers nothing any more from here on; [destroy] follows once the view is off the screen. */
    fun close() {
        closed = true
        view.stopLoading()
    }

    /**
     * The message listeners go with the view. Do not remove them first: up to Chromium 125 that frees what the
     * page's first message on a listener still calls, and the App crashes.
     */
    fun destroy() = view.destroy()

    private fun trustedPage(uri: Uri?) = uri?.path == "/mobile/mobile.html" && trustedAsset(uri)
    private fun trustedAsset(uri: Uri) = uri.scheme == "https" && uri.encodedAuthority == "appassets.androidplatform.net" &&
        uri.pathSegments.firstOrNull() == "mobile" && uri.pathSegments.none { it == "." || it == ".." || '/' in it || '\\' in it }

    private fun denied() = WebResourceResponse("text/plain", "utf-8", 403, "Forbidden", emptyMap(), ByteArrayInputStream(byteArrayOf()))
    private fun success(result: Any) = JSONObject().put("ok", true).put("result", result)
    private fun error(code: String, retry: Int? = null) = JSONObject().put("ok", false).put("error",
        JSONObject().put("code", code).put("message", "The mobile account operation could not be completed.").apply {
            retry?.let { put("retry_after_seconds", it) }
        },
    )

    companion object {
        internal val ACCOUNT_PAGES = setOf("privacyPolicy", "termsOfUse", "accountDeletion")
        private const val ORIGIN = "https://appassets.androidplatform.net"
        private const val PORT = "avibeMobilePort"
        private const val PRESS_BACK = """
            (() => {
                const back = document.querySelector('[data-mobile-back]');
                if (!(back instanceof HTMLButtonElement)) return false;
                if (!back.disabled) back.click();
                return true;
            })()
        """
        private val HELP_LINKS = setOf(
            "https://avibe.bot/#install",
            "https://github.com/avibe-bot/avibe/blob/master/docs/INSTALL_FOR_AI.md",
            "https://github.com/avibe-bot/avibe/blob/master/docs/INSTALL_FOR_AI_ZH.md",
            "https://avibe.bot/app/account/security",
        )
        private val METHODS = mapOf(
            "session.bootstrap" to emptySet(), "session.refresh" to emptySet(),
            "session.selectInstance" to setOf("id"), "session.logout" to emptySet(),
            "auth.providers" to emptySet(), "auth.requestOtp" to setOf("email"),
            "auth.verifyOtp" to setOf("email", "code", "attemptId"),
            "auth.signInWithPassword" to setOf("email", "password", "attemptId"),
            "auth.verifySecondFactor" to setOf("method", "code", "attemptId", "email"),
            "auth.resume" to setOf("attemptId", "email"),
            "app.openExternal" to setOf("url"), "app.dismiss" to emptySet(), "app.returnToInstance" to emptySet(),
            "app.openPage" to setOf("page"),
        )
    }
}

/** Runs the packaged bridge before any account page modules on older providers. */
internal fun installBundledMobileBridge(page: String, script: String): String {
    check("<head>" in page && !script.contains("</script", ignoreCase = true))
    return page.replaceFirst("<head>", "<head><script>$script</script>")
}
