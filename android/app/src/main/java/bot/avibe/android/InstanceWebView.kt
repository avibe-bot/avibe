package bot.avibe.android

import android.annotation.SuppressLint
import android.app.Activity
import android.graphics.Color
import android.net.Uri
import android.webkit.CookieManager
import android.webkit.PermissionRequest
import android.webkit.RenderProcessGoneDetail
import android.webkit.WebChromeClient
import android.webkit.WebResourceError
import android.webkit.WebResourceRequest
import android.webkit.WebResourceResponse
import android.webkit.WebSettings
import android.webkit.WebView
import android.webkit.WebViewClient
import androidx.webkit.WebViewCompat
import bot.avibe.android.direct.WorkbenchRouteReady
import bot.avibe.android.push.PushBridge
import java.io.ByteArrayInputStream
import org.json.JSONObject

internal class InstanceWebView(
    activity: Activity,
    private val origin: WebOrigin,
    private val policy: NavigationPolicy,
    enableBridge: Boolean,
    private val openExternal: (String) -> Boolean,
    private val showUnsupportedSignIn: () -> Unit,
    private val showLoadFailure: () -> Unit,
    private val isActivityForeground: () -> Boolean,
    requestRecordingPermission: ((Boolean) -> Unit) -> Unit,
    private val documents: DocumentActions,
    private val setUnreadCount: (Int) -> Unit,
    private val setUnreadSessions: (Map<String, Int>) -> Unit,
    private val resetUnreadCount: () -> Unit,
    localNotificationStatus: () -> LocalNotificationStatus,
    enableLocalNotifications: ((LocalNotificationStatus) -> Unit) -> Unit,
    testLocalNotifications: () -> LocalNotificationTestResult,
    disableLocalNotifications: () -> LocalNotificationStatus,
    profileName: String? = null,
    showAccount: ((String) -> Boolean)? = null,
    private val setAccountActionAvailable: (Boolean) -> Unit = {},
    instanceName: String? = null,
    private val loading: WorkbenchLoading? = null,
    private val onBrandHeader: (Boolean) -> Unit = {},
    private val onDirectNavigation: (Boolean) -> Unit = {},
    private val compatibility: Boolean = false,
    onStatusBarColor: (Int) -> Unit = {},
    onTheme: (ChosenTheme) -> Unit = {},
    push: PushBridge? = null,
    dismissPushSetup: (() -> LocalNotificationStatus)? = null,
) {
    val view = WebView(activity).also { if (profileName != null) WebViewCompat.setProfile(it, profileName) }
    val cookies: CookieManager = if (profileName == null) CookieManager.getInstance() else WebViewCompat.getProfile(view).cookieManager
    private var committedOrigin: WebOrigin? = null
    private var loadingDocument = 0L
    private var initialLoadFinished = false
    private var visitedAuthentication = false
    private var destroyed = false
    private var rendererGone = false
    private val directNavigation = DirectNavigation(policy, onDirectNavigation)
    val directNavigationEligible get() = directNavigation.eligible
    private var pendingBack: Any? = null
    private val statusBar = PageStatusBar(view, origin, { !destroyed && committedOrigin == origin }, onStatusBarColor, onTheme)
    val statusBarColor get() = statusBar.color
    private val voice = VoiceCapture(activity, ::isForegroundInstance, requestRecordingPermission, ::emitVoice)
    private val bridge = NativeBridge(view, origin, policy, { !destroyed && committedOrigin == origin },
        openExternal, ::isForegroundInstance, voice, { method, params -> documents.generated(this, method, params) },
        ::receiveUnreadCount, ::receiveUnreadSessions,
        localNotificationStatus, enableLocalNotifications, testLocalNotifications, disableLocalNotifications,
        showAccount, setAccountActionAvailable, instanceName, compatibility, push, dismissPushSetup)
    val bridgeInstalled: Boolean

    init {
        configure()
        statusBar.install()
        bridgeInstalled = enableBridge && bridge.install()
    }

    fun captureWorkbenchHandover(): ((WorkbenchRouteReady) -> Unit)? {
        bridge.clearWorkbenchRouteReady()
        if (!bridgeInstalled || !isForegroundInstance() || !directNavigationEligible) return null
        val document = loadingDocument
        return { ready ->
            if (loadingDocument == document && isForegroundInstance() && directNavigationEligible) {
                bridge.workbenchRouteReady(ready)
            }
        }
    }

    private fun isForegroundInstance() = !destroyed && !rendererGone && committedOrigin == origin && isActivityForeground()

    private fun receiveUnreadCount(count: Int) {
        if (!destroyed && !rendererGone && committedOrigin == origin) setUnreadCount(count)
    }

    private fun receiveUnreadSessions(counts: Map<String, Int>) {
        if (!destroyed && !rendererGone && committedOrigin == origin) setUnreadSessions(counts)
    }

    fun emit(event: String, payload: JSONObject) {
        if (isForegroundInstance()) bridge.emit(event, payload)
    }

    private fun emitVoice(event: String, payload: JSONObject) {
        bridge.emit(event, payload)
    }

    @SuppressLint("SetJavaScriptEnabled") // The selected Avibe Web UI is a JavaScript app.
    private fun configure() {
        view.settings.apply {
            javaScriptEnabled = true
            if (compatibility) userAgentString += " AvibeAndroidCompat/1"
            domStorageEnabled = true
            allowFileAccess = false
            allowContentAccess = false
            mixedContentMode = WebSettings.MIXED_CONTENT_NEVER_ALLOW
            javaScriptCanOpenWindowsAutomatically = false
            // Treat ordinary user-initiated target=_blank links as top-level navigation.
            setSupportMultipleWindows(false)
        }
        cookies.setAcceptThirdPartyCookies(view, false)
        view.webChromeClient = object : WebChromeClient() {
            override fun onPermissionRequest(request: PermissionRequest) = request.deny()

            override fun onShowFileChooser(view: WebView, callback: android.webkit.ValueCallback<Array<Uri>>, params: FileChooserParams): Boolean {
                if (isForegroundInstance()) documents.choose(this@InstanceWebView, callback, params)
                else callback.onReceiveValue(null)
                return true
            }
        }
        view.setDownloadListener { url, agent, disposition, type, _ ->
            if (isForegroundInstance()) documents.download(this, origin, url, agent, disposition, type)
        }
        view.webViewClient = object : WebViewClient() {
            override fun shouldOverrideUrlLoading(view: WebView, request: WebResourceRequest): Boolean {
                val url = request.url.toString()
                if (!request.isForMainFrame) return !isFrameUrl(request.url)
                // Includes request.isRedirect: intermediate auth URLs may never start a document.
                if (!destroyed && !rendererGone) directNavigation.requested(url)
                return when (policy.destination(url)) {
                    Destination.INSTANCE -> false
                    Destination.AUTHENTICATION -> {
                        visitedAuthentication = true
                        false
                    }
                    Destination.EXTERNAL -> {
                        if (request.hasGesture() && isActivityForeground() && committedOrigin != null &&
                            (!isExternalContactUrl(url) || committedOrigin == origin)
                        ) openExternal(url)
                        true
                    }
                    Destination.UNSUPPORTED_SIGN_IN -> {
                        showUnsupportedSignIn()
                        restoreLoginForm()
                        true
                    }
                    Destination.BLOCKED -> true
                }
            }

            // WebView does not call shouldOverrideUrlLoading for POST. Enforce
            // the main-frame allowlist on initial network requests as well.
            override fun shouldInterceptRequest(view: WebView, request: WebResourceRequest): WebResourceResponse? {
                val url = request.url.toString()
                val foreignFixtureRequest = BuildConfig.LOCAL_FIXTURE && request.url.host != "127.0.0.1"
                val disallowedMainFrame = request.isForMainFrame && !policy.isEmbedded(url)
                if (!foreignFixtureRequest && !disallowedMainFrame) return null
                return WebResourceResponse(
                    "text/plain", "utf-8", 403, "Forbidden", emptyMap(), ByteArrayInputStream(byteArrayOf()),
                )
            }

            override fun onPageStarted(view: WebView, url: String, favicon: android.graphics.Bitmap?) {
                committedOrigin = null
                updateDirectNavigation(url)
                statusBar.pageStarted()
                loadingDocument++
                updateBrandHeader(url)
                pendingBack = null
                voice.invalidate()
                documents.cancel(this@InstanceWebView)
                bridge.clearDocument()
                setAccountActionAvailable(false)
                if (policy.destination(url) == Destination.AUTHENTICATION) {
                    visitedAuthentication = true
                    resetUnreadCount()
                }
                if (!policy.isEmbedded(url)) fail()
            }

            override fun onPageCommitVisible(view: WebView, url: String) {
                if (policy.isEmbedded(url)) {
                    committedOrigin = WebOrigin.fromUrl(url)
                    statusBar.pageVisible()
                    if (committedOrigin == origin && Uri.parse(url).path != "/login") {
                        bridge.installOnCommittedDocument()
                    }
                    updateBrandHeader(url)
                    if (!initialLoadFinished) {
                        loading?.documentVisible()
                        finishInitialLoadIfReady()
                    }
                    if (committedOrigin == origin && visitedAuthentication) {
                        visitedAuthentication = false
                        // The instance callback wrote to WebView's cookie store.
                        // Persist it before the user can leave and kill the app.
                        cookies.flush()
                    }
                } else {
                    fail()
                }
            }

            override fun doUpdateVisitedHistory(view: WebView, url: String, isReload: Boolean) {
                documents.cancelGenerated(this@InstanceWebView)
                updateDirectNavigation(url)
                updateBrandHeader(url)
            }

            override fun onPageFinished(view: WebView, url: String) {
                // The chosen theme bridges the time until the first page has its own colours, which come with its
                // stylesheet, later than its first frame. Pages without a background expect white.
                view.setBackgroundColor(Color.WHITE)
                finishInitialLoadIfReady()
            }

            override fun onReceivedError(view: WebView, request: WebResourceRequest, error: WebResourceError) {
                if (request.isForMainFrame) fail()
            }

            override fun onRenderProcessGone(view: WebView, detail: RenderProcessGoneDetail): Boolean {
                rendererGone = true
                voice.invalidate()
                documents.cancel(this@InstanceWebView)
                showLoadFailure()
                return true
            }
        }
    }

    private fun updateDirectNavigation(url: String) {
        if (destroyed || rendererGone) return
        directNavigation.arrived(url)
    }

    private fun updateBrandHeader(url: String) {
        if (loading == null) return
        val page = Uri.parse(url)
        // These tab roots share the Web brand bar. Chat, settings, and apps have their own controls.
        onBrandHeader(WebOrigin.fromUrl(url) == origin && page.path in brandHeaderPaths)
    }

    private companion object {
        val brandHeaderPaths = setOf("/", "/inbox", "/projects", "/agents", "/contacts", "/skills", "/harness", "/vaults")
    }

    private fun finishInitialLoadIfReady() {
        val overlay = loading ?: return
        if (initialLoadFinished || destroyed || rendererGone || committedOrigin == null) return
        // History changes can produce finish callbacks before the document's load event.
        val document = loadingDocument
        view.evaluateJavascript("document.readyState === 'complete'") { ready ->
            if (ready != "true" || document != loadingDocument || committedOrigin == null || destroyed || rendererGone) {
                return@evaluateJavascript
            }
            initialLoadFinished = true
            overlay.documentFinished()
        }
    }

    fun restorableRoute(): String? =
        view.url?.takeIf { !destroyed && !rendererGone && committedOrigin == origin }?.let(policy::restorableRoute)

    fun load(route: String? = null) {
        val url = origin.url + (route ?: "/")
        val destination = if (policy.restorableRoute(url) == route) url else "${origin.url}/"
        updateBrandHeader(destination)
        view.loadUrl(destination)
    }

    fun openNotificationRoute(route: String) {
        if (!destroyed && !rendererGone && committedOrigin == origin) load(route)
    }

    private fun restoreLoginForm() {
        val current = view.url ?: return
        if (policy.destination(current) != Destination.AUTHENTICATION || Uri.parse(current).encodedPath != "/login") return
        // The Web form keeps its submit controls locked after handing off to a provider.
        // A fresh GET of the same trusted login page preserves the login continuation.
        view.post {
            if (!destroyed && view.url == current) view.loadUrl(current)
        }
    }

    fun back(onExhausted: () -> Unit) {
        if (pendingBack != null) return
        if (committedOrigin != origin) {
            onExhausted()
            return
        }

        val request = Any()
        pendingBack = request
        // Radix dialogs and the Settings overlay already consume Escape when
        // they dismiss. Only an unconsumed event falls through to WebView history.
        view.evaluateJavascript(
            """
            (() => {
              if (location.origin !== ${JSONObject.quote(origin.url)}) return true;
              const target = document.activeElement || document;
              return !target.dispatchEvent(new KeyboardEvent('keydown', {
                key: 'Escape', code: 'Escape', bubbles: true, cancelable: true,
              }));
            })()
            """.trimIndent(),
        ) { consumed ->
            if (destroyed || pendingBack !== request) return@evaluateJavascript
            pendingBack = null
            if (consumed != "true" && !goBack()) onExhausted()
        }
    }

    private fun goBack(): Boolean {
        val history = view.copyBackForwardList()
        val index = history.currentIndex
        val previous = if (index > 0) history.getItemAtIndex(index - 1)?.url else null
        if (committedOrigin != origin || !policy.allowsBack(view.url, previous)) return false
        view.goBack()
        return true
    }

    fun foreground() {
        if (committedOrigin == origin) bridge.emit("app.foreground")
        view.onResume()
    }

    fun background() {
        bridge.clearWorkbenchRouteReady()
        if (committedOrigin == origin) bridge.emit("app.background")
        // The system document picker itself pauses the Activity. Keep its staged
        // file until the result, but do not continue collecting chunks offscreen.
        documents.cancelGenerated(this, includePicker = false)
        voice.stopRecordingForBackground()
        view.onPause()
        cookies.flush()
    }

    fun close() {
        destroyed = true
        voice.invalidate()
        documents.cancel(this)
        bridge.close()
        if (!rendererGone) view.stopLoading()
        view.destroy()
    }

    private fun fail() {
        if (destroyed) return
        committedOrigin = null
        view.stopLoading()
        view.post { if (!destroyed) showLoadFailure() }
    }

    private fun isFrameUrl(url: Uri): Boolean = url.scheme in setOf("https", "http", "about", "blob", "data")

}
