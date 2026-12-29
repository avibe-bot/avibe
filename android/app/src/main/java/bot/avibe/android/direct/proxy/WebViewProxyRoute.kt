package bot.avibe.android.direct.proxy

import android.os.Handler
import android.os.Looper
import androidx.webkit.ProxyConfig
import androidx.webkit.ProxyController
import androidx.webkit.WebViewFeature
import java.util.concurrent.Executor

internal val webViewProxyRoute by lazy { InstanceProxyRoute(WebViewProxyOverride()) }

private class WebViewProxyOverride : InstanceProxyOverride {
    private val main = Handler(Looper.getMainLooper())
    private val executor = Executor { main.post(it) }

    override fun supportsOverride() = supports(WebViewFeature.PROXY_OVERRIDE)
    override fun supportsReverseBypass() = supports(WebViewFeature.PROXY_OVERRIDE_REVERSE_BYPASS)

    override fun set(host: String, port: Int, completed: (Boolean) -> Unit) = change(completed) { callback ->
        val config = ProxyConfig.Builder()
            .addProxyRule("http://127.0.0.1:$port")
            .addBypassRule("$host:$INSTANCE_PORT")
            .setReverseBypassEnabled(true)
            .build()
        ProxyController.getInstance().setProxyOverride(config, executor, callback)
    }

    override fun clear(completed: (Boolean) -> Unit) = change(completed) { callback ->
        ProxyController.getInstance().clearProxyOverride(executor, callback)
    }

    private fun supports(feature: String): Boolean = try {
        WebViewFeature.isFeatureSupported(feature)
    } catch (_: RuntimeException) {
        false
    }

    private fun change(completed: (Boolean) -> Unit, changeOverride: (Runnable) -> Unit) {
        var pending = true
        val timeout = Runnable {
            pending = false
            completed(false)
        }
        main.postDelayed(timeout, 3000)
        val callback = Runnable {
            if (pending) {
                pending = false
                main.removeCallbacks(timeout)
                completed(true)
            }
        }
        try {
            changeOverride(callback)
        } catch (_: RuntimeException) {
            main.removeCallbacks(timeout)
            pending = false
            // Complete asynchronously just as ProxyController does on success.
            main.post { completed(false) }
        }
    }
}
