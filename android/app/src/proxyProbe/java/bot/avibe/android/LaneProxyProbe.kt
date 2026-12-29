package bot.avibe.android

import android.app.Activity
import android.net.ConnectivityManager
import android.os.Bundle
import android.util.Log
import android.webkit.WebChromeClient
import android.webkit.WebResourceError
import android.webkit.WebResourceRequest
import android.webkit.WebView
import android.webkit.WebViewClient
import androidx.webkit.WebViewCompat
import androidx.webkit.WebViewFeature
import bot.avibe.android.direct.proxy.DirectCandidateDialer
import bot.avibe.android.direct.proxy.SocketConnection
import bot.avibe.android.direct.proxy.SystemProxyStatus
import bot.avibe.android.direct.proxy.webViewProxyRoute
import java.io.Closeable
import java.net.Socket
import java.util.concurrent.atomic.AtomicInteger

class LaneProxyProbe : Activity() {
    private var lease: Closeable? = null
    private val dials = AtomicInteger()
    private var step = 0
    private var initialDials = 0
    private val proxyOwner = Any()
    private val explicitProxy by lazy { intent.getBooleanExtra("explicit_proxy", false) }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        val browser = WebView(this)
        setContentView(browser)
        browser.settings.javaScriptEnabled = true
        val features = listOf(WebViewFeature.PROXY_OVERRIDE, WebViewFeature.PROXY_OVERRIDE_REVERSE_BYPASS)
        Log.i("LaneProxyProbe", "provider=${WebViewCompat.getCurrentWebViewPackage(this)?.versionName} features=${features.map(WebViewFeature::isFeatureSupported)}")
        val defaultProxy = getSystemService(ConnectivityManager::class.java).defaultProxy
        if (explicitProxy) check(defaultProxy?.host == "127.0.0.1" && defaultProxy.port == 48794)
        else check(defaultProxy == null)
        browser.webViewClient = object : WebViewClient() {
            override fun onReceivedError(view: WebView, request: WebResourceRequest, error: WebResourceError) {
                // JavaScript verifies successful subresources and cancels SSE after its first event.
                if (!request.isForMainFrame) return
                val expected = step == 2 && error.errorCode == ERROR_HOST_LOOKUP && dials.get() == initialDials
                Log.i("LaneProxyProbe", "${if (expected) "PASS clear" else "ERROR"} url=${request.url} error=${error.errorCode} dials=$dials")
            }
        }
        browser.webChromeClient = object : WebChromeClient() {
            override fun onReceivedTitle(view: WebView, title: String) {
                if (step == 0 && title == "PROBE_OK HTTPS cookie SSE WSS") {
                    check(view.url == "https://instance.example/boot")
                    check(explicitProxy || dials.get() > 0)
                    Log.i("LaneProxyProbe", "PASS $title url=${view.url} dials=$dials")
                    initialDials = dials.get()
                    if (explicitProxy) {
                        Log.i("LaneProxyProbe", "${if (initialDials == 0) "PASS" else "ERROR"} system proxy dials=$dials")
                        step = 3
                        return
                    }
                    step++
                    view.loadUrl("https://localhost:48793/other")
                } else if (step == 1 && title == "OTHER_OK" && dials.get() == initialDials) {
                    Log.i("LaneProxyProbe", "PASS bypass url=${view.url} dials=$dials")
                    step++
                    lease?.close()
                    lease = webViewProxyRoute.open(null, DirectCandidateDialer { _, _ -> null }, { SystemProxyStatus.UNKNOWN }, proxyOwner) {
                        view.loadUrl("https://instance.example/retired")
                    }
                }
            }
        }
        lease = webViewProxyRoute.open("instance.example", DirectCandidateDialer { host, port ->
            check(host == "instance.example" && port == 443)
            dials.incrementAndGet()
            SocketConnection(Socket("127.0.0.1", 48793))
        }, {
            if (explicitProxy) SystemProxyStatus.CONFIGURED else SystemProxyStatus.ABSENT
        }, proxyOwner) {
            Log.i("LaneProxyProbe", "route completion; starting first WebView load")
            browser.loadUrl("https://instance.example/boot")
        }
        Log.i("LaneProxyProbe", "route requested")
    }

    override fun onDestroy() {
        lease?.close()
        webViewProxyRoute.retireOwner(proxyOwner)
        super.onDestroy()
    }
}
