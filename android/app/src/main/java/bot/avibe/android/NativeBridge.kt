package bot.avibe.android

import android.os.Build
import android.os.SystemClock
import android.view.HapticFeedbackConstants
import android.webkit.WebView
import androidx.webkit.JavaScriptReplyProxy
import androidx.webkit.WebMessageCompat
import androidx.webkit.WebViewCompat
import androidx.webkit.WebViewFeature
import bot.avibe.android.direct.WorkbenchRouteReady
import bot.avibe.android.push.PushBridge
import org.json.JSONException
import org.json.JSONObject
import java.util.UUID

internal class NativeBridge(
    private val webView: WebView,
    private val instance: WebOrigin,
    private val policy: NavigationPolicy,
    private val canOpenExternal: () -> Boolean,
    private val openExternal: (String) -> Boolean,
    private val isForegroundInstance: () -> Boolean,
    private val voice: VoiceCapture,
    private val saveGeneratedDocument: (String, JSONObject) -> Boolean,
    private val setUnreadCount: (Int) -> Unit,
    private val setUnreadSessions: (Map<String, Int>) -> Unit,
    private val localNotificationStatus: () -> LocalNotificationStatus,
    private val enableLocalNotifications: ((LocalNotificationStatus) -> Unit) -> Unit,
    private val testLocalNotifications: () -> LocalNotificationTestResult,
    private val disableLocalNotifications: () -> LocalNotificationStatus,
    private val showAccount: ((String) -> Boolean)? = null,
    private val setAccountActionAvailable: (Boolean) -> Unit = {},
    private val instanceName: String? = null,
    private val compatibility: Boolean = false,
    private val push: PushBridge? = null,
    private val dismissPushSetup: (() -> LocalNotificationStatus)? = null,
) {
    private val capabilities = JSONObject().apply {
        put("haptics", 1)
            .put("localNotifications", 1)
            .put("localNotificationSettings", 1)
            .put("documentSave", 1)
        if (push != null) put("push", 2).put("notifications", 1)
        if (!compatibility) put("app", 1).put("badge", 1)
        if (showAccount != null) put("accountPresentation", 2).put("instancePresentation", 1)
        if (voice.isSupported()) put("voice", 1).put("voiceCapture", 1)
    }
    private val metadata = JSONObject()
        .put("contract", 1)
        .put("platform", "android")
        .put("shellVersion", "${BuildConfig.VERSION_NAME} (${BuildConfig.VERSION_CODE})")
        .put("capabilities", capabilities)
        .apply { instanceName?.let { put("instance", JSONObject().put("name", it)) } }
    private var installed = false
    private var compatibilitySource: String? = null
    private var compatibilityDocument: String? = null
    private var replyToDocument: JavaScriptReplyProxy? = null
    private var workbenchRoute: WorkbenchRouteReady? = null
    private var document = 0L
    private var lastHaptic = -100L

    fun install(): Boolean {
        if (!WebViewFeature.isFeatureSupported(WebViewFeature.WEB_MESSAGE_LISTENER) ||
            (!compatibility && !WebViewFeature.isFeatureSupported(WebViewFeature.DOCUMENT_START_SCRIPT))
        ) return false

        val source = webView.context.assets.open("native-bridge.js").bufferedReader().use { it.readText() }
        val javascript = source
            .replace("__AVIBE_ORIGIN__", JSONObject.quote(instance.url))
            .replace("__AVIBE_METADATA__", metadata.toString())
        val origins = setOf(instance.url)
        WebViewCompat.addWebMessageListener(webView, PORT, origins) { view, message, origin, mainFrame, reply ->
            if (view === webView && installed) receive(message, origin.toString(), mainFrame, reply)
        }
        if (compatibility) {
            compatibilitySource = javascript
            installed = true
            return true
        }
        try {
            WebViewCompat.addDocumentStartJavaScript(webView, javascript.replace("__AVIBE_DOCUMENT__", "null"), origins)
        } catch (_: UnsupportedOperationException) {
            WebViewCompat.removeWebMessageListener(webView, PORT)
            return false
        }
        installed = true
        return installed
    }

    fun installOnCommittedDocument() {
        val source = compatibilitySource ?: return
        if (!installed || compatibilityDocument != null) return
        val key = UUID.randomUUID().toString()
        compatibilityDocument = key
        webView.evaluateJavascript(source.replace("__AVIBE_DOCUMENT__", JSONObject.quote(key)), null)
    }

    fun clearDocument() {
        document++
        compatibilityDocument = null
        replyToDocument = null
        clearWorkbenchRouteReady()
    }

    fun emit(event: String, payload: Any = JSONObject.NULL) {
        replyToDocument?.postMessage(JSONObject().put("event", event).put("payload", payload).toString())
    }

    fun workbenchRouteReady(ready: WorkbenchRouteReady) {
        workbenchRoute = ready
        emitWorkbenchRouteReady()
    }

    fun clearWorkbenchRouteReady() {
        workbenchRoute = null
    }

    private fun emitWorkbenchRouteReady() {
        val ready = workbenchRoute ?: return
        if (!isForegroundInstance() || !ready.isCurrent()) return
        emit("android.workbenchRouteReady", JSONObject().put("generation", ready.generation).put("direct", ready.direct))
    }

    /** The view is destroyed next and takes its script and listener along; see [MobileOnboardingView.destroy]. */
    fun close() {
        installed = false
        compatibilitySource = null
        clearDocument()
    }

    private fun receive(
        message: WebMessageCompat,
        origin: String,
        mainFrame: Boolean,
        reply: JavaScriptReplyProxy,
    ) {
        if (!policy.allowsBridge(origin, mainFrame)) return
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
        if (compatibility) {
            val key = compatibilityDocument ?: return
            if (request.opt("document") != key) return
            request.remove("document")
        }
        if (request.length() == 1 && request.opt("subscribe") == true) {
            replyToDocument = reply
            emitWorkbenchRouteReady()
            return
        }
        val method = request.opt("method") as? String
        val params = request.optJSONObject("params")
        if (id == null || method.isNullOrEmpty() || params == null) {
            reply.postMessage(error("invalid_request", "Expected a method and a parameters object.").put("id", id).toString())
            return
        }
        val sourceDocument = document
        val send: (JSONObject) -> Unit = { response ->
            if (installed && sourceDocument == document) reply.postMessage(response.put("id", id).toString())
        }
        if (compatibility && method !in compatibilityMethods) {
            send(unsupported())
            return
        }
        if (method in pushMethods) {
            if (push == null) send(unsupported())
            else if (!isForegroundInstance()) send(inactive())
            else runCatching {
                checkNotNull(push).call(method, params) { result ->
                    val value = result.getOrNull()
                    if (value == null) send(error("unavailable", "Push is unavailable."))
                    else {
                        if (method == "push.openedReady" && sourceDocument == document && value.has("url")) {
                            // The first listener can mount before the standard bridge's pageshow subscription.
                            reply.postMessage(JSONObject().put("event", "push.opened").put("payload", value).toString())
                        }
                        send(if (method == "push.openedReady") success() else success(value))
                    }
                }
            }.onFailure { send(error("invalid_argument", "Invalid push request.")) }
            return
        }
        if (method == "voice.captureStart") {
            val take = takeId(params)
            when {
                !capabilities.has("voiceCapture") -> send(unsupported())
                !isForegroundInstance() -> send(inactive())
                take == null -> send(error("invalid_argument", "Expected a take identifier."))
                else -> voice.start(take) { result, reason ->
                    send(if (result == null) error("failed", reason ?: "gone") else success(result))
                }
            }
        } else if (method == "localNotifications.enable") {
            when {
                params.length() != 0 -> send(error("invalid_argument", "Expected no parameters."))
                !isForegroundInstance() -> send(inactive())
                else -> enableLocalNotifications { send(success(it.toJson())) }
            }
        } else {
            send(answer(method, params))
        }
    }

    private fun answer(method: String, params: JSONObject): JSONObject = when (method) {
        "app.info" -> when {
            params.length() != 0 -> error("invalid_argument", "app.info takes no parameters.")
            compatibility && showAccount == null -> unsupported()
            else -> success(metadata)
        }
        "app.openExternal" -> {
            val url = params.opt("url") as? String
            when {
                params.length() != 1 || url == null || !isExternalAppUrl(url) ->
                    error("invalid_argument", "Expected an HTTP, HTTPS, mailto, or tel URL.")
                !canOpenExternal() -> error("forbidden", "The selected instance is not visible.")
                else -> success(JSONObject().put("opened", openExternal(url)))
            }
        }
        "app.setAccountActionAvailable" -> {
            val available = params.opt("available") as? Boolean
            when {
                showAccount == null -> unsupported()
                available == null || params.length() != 1 -> error("invalid_argument", "Expected a boolean availability value.")
                else -> { setAccountActionAvailable(available); success() }
            }
        }
        "app.showAccount", "app.showInstances" -> {
            val instances = method == "app.showInstances"
            val valid = params.length() == 0 || !instances && params.length() == 1 && params.opt("start") == "account"
            when {
                showAccount == null -> unsupported()
                !valid -> error("invalid_argument", "Invalid account presentation parameters.")
                showAccount(when {
                    instances -> "sheet-instances"
                    params.opt("start") == "account" -> "sheet-account"
                    else -> "sheet"
                }) -> success()
                else -> inactive()
            }
        }
        "badge.set" -> {
            val count = parseUnreadCount(params.opt("count")).takeIf { params.length() == 1 }
            when {
                count == null -> error("invalid_argument", "Expected a numeric unread count.")
                else -> { setUnreadCount(count); success() }
            }
        }
        "notifications.unread" -> {
            val counts = params.optJSONObject("counts")?.let(::parseUnreadSessions)
            if (params.length() != 1 || counts == null) {
                error("invalid_argument", "Expected unread counts by conversation.")
            } else {
                setUnreadSessions(counts)
                success()
            }
        }
        "notifications.reconcile" -> when {
            push == null -> unsupported()
            !canOpenExternal() -> inactive()
            push.reconcile(params) -> success()
            else -> error("invalid_argument", "Expected an unread snapshot.")
        }
        "localNotifications.dismissSetup" -> when {
            dismissPushSetup == null -> unsupported()
            params.length() != 0 -> error("invalid_argument", "Expected no parameters.")
            !isForegroundInstance() -> inactive()
            else -> success(dismissPushSetup().toJson())
        }
        "localNotifications.status" -> when {
            params.length() != 0 -> error("invalid_argument", "Expected no parameters.")
            else -> success(localNotificationStatus().toJson())
        }
        "localNotifications.test" -> {
            when {
                params.length() != 0 -> error("invalid_argument", "Expected no parameters.")
                !isForegroundInstance() -> inactive()
                else -> success(testLocalNotifications().toJson())
            }
        }
        "localNotifications.disable" -> when {
            params.length() != 0 -> error("invalid_argument", "Expected no parameters.")
            !isForegroundInstance() -> inactive()
            else -> success(disableLocalNotifications().toJson())
        }
        in documentSaveMethods -> when {
            !isForegroundInstance() -> inactive()
            saveGeneratedDocument(method, params) -> success()
            else -> error("failed", "Unable to save the generated document.")
        }
        "haptics.impact", "haptics.notify", "haptics.selection" -> haptic(method, params)
        "voice.permission", "voice.capturePrepare", "voice.captureStop" -> when {
            !capabilities.has("voice") -> unsupported()
            !isForegroundInstance() -> inactive()
            method == "voice.captureStop" -> {
                val take = takeId(params)
                if (take == null) error("invalid_argument", "Expected a take identifier.")
                else { voice.stop(take); success() }
            }
            params.length() != 0 -> error("invalid_argument", "Expected no parameters.")
            method == "voice.permission" -> success(JSONObject().put("state", voice.permission()))
            else -> success()
        }
        else -> unsupported()
    }

    private fun haptic(method: String, params: JSONObject): JSONObject {
        if (!isForegroundInstance()) return inactive()
        val feedback = when (method) {
            "haptics.selection" -> HapticFeedbackConstants.CLOCK_TICK.takeIf { params.length() == 0 }
            "haptics.impact" -> when (params.opt("style").takeIf { params.length() == 1 }) {
                "light", "soft" -> HapticFeedbackConstants.CLOCK_TICK
                "medium" -> HapticFeedbackConstants.VIRTUAL_KEY
                "heavy", "rigid" -> HapticFeedbackConstants.LONG_PRESS
                else -> null
            }
            else -> when (params.opt("type").takeIf { params.length() == 1 }) {
                "success" -> if (Build.VERSION.SDK_INT >= 30) HapticFeedbackConstants.CONFIRM else HapticFeedbackConstants.VIRTUAL_KEY
                "warning" -> HapticFeedbackConstants.LONG_PRESS
                "error" -> if (Build.VERSION.SDK_INT >= 30) HapticFeedbackConstants.REJECT else HapticFeedbackConstants.LONG_PRESS
                else -> null
            }
        } ?: return error("invalid_argument", "Invalid haptic parameters.")
        val now = SystemClock.elapsedRealtime()
        if (now - lastHaptic >= 70) {
            lastHaptic = now
            webView.performHapticFeedback(feedback)
        }
        return success()
    }

    private fun takeId(params: JSONObject): String? = (params.opt("take") as? String)
        ?.takeIf { params.length() == 1 && TAKE_ID.matches(it) }

    private fun unsupported() = error("unsupported", "This native method is unavailable.")
    private fun inactive() = error("forbidden", "The selected instance is not visible.")
    private fun success(result: Any = JSONObject.NULL): JSONObject = JSONObject().put("ok", true).put("result", result)

    private fun error(code: String, message: String): JSONObject = JSONObject().put("ok", false)
        .put("error", JSONObject().put("code", code).put("message", message))

    private companion object {
        const val PORT = "avibeNativePort"
        val TAKE_ID = Regex("[A-Za-z0-9_-]{1,64}")
        val documentSaveMethods = setOf("documentSave.begin", "documentSave.append", "documentSave.finish", "documentSave.cancel")
        val pushMethods = setOf("push.status", "push.subscribe", "push.unsubscribe", "push.confirm", "push.openedReady", "push.openedAck")
        val compatibilityMethods = documentSaveMethods + pushMethods + setOf(
            "app.info", "app.setAccountActionAvailable", "app.showAccount", "app.showInstances",
            "voice.permission", "voice.capturePrepare", "voice.captureStart", "voice.captureStop",
            "haptics.impact", "haptics.notify", "haptics.selection", "notifications.unread",
            "localNotifications.status", "localNotifications.enable",
            "localNotifications.test", "localNotifications.disable",
            "localNotifications.dismissSetup", "notifications.reconcile",
        )
    }
}
