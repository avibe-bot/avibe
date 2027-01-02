package bot.avibe.android

import android.graphics.Color
import android.webkit.WebView
import androidx.webkit.WebMessageCompat
import androidx.webkit.WebViewCompat
import androidx.webkit.WebViewFeature

/** Follows the page palette while Android owns the space reserved for system icons. */
internal class PageStatusBar(
    private val view: WebView,
    private val origin: WebOrigin,
    private val isCurrentDocument: () -> Boolean,
    private val onColor: (Int) -> Unit,
    private val onTheme: (ChosenTheme) -> Unit = {},
) {
    private var installed = false
    var color: Int? = null
        private set

    fun install() {
        if (!WebViewFeature.isFeatureSupported(WebViewFeature.WEB_MESSAGE_LISTENER)) return
        WebViewCompat.addWebMessageListener(view, PORT, setOf(origin.url)) { owner, message, source, mainFrame, _ ->
            if (owner !== view || !mainFrame || WebOrigin.fromUrl(source.toString()) != origin ||
                !isCurrentDocument() || message.type != WebMessageCompat.TYPE_STRING
            ) return@addWebMessageListener
            message.data?.takeIf { it.startsWith(THEME) }?.let {
                onTheme(ChosenTheme.of(it.removePrefix(THEME)))
                return@addWebMessageListener
            }
            val rgb = message.data?.takeIf { it.length == 6 }?.toIntOrNull(16)
                ?.takeIf { it in 0..0xFFFFFF } ?: return@addWebMessageListener
            val opaque = rgb or Color.BLACK
            if (color != opaque) {
                color = opaque
                onColor(opaque)
            }
        }
        installed = true
    }

    fun pageStarted() {
        color = null
    }

    fun pageVisible() {
        if (installed && isCurrentDocument()) view.evaluateJavascript(OBSERVE_PALETTE, null)
    }

    private companion object {
        const val PORT = "avibeStatusBarColor"
        const val THEME = "theme:"
        val OBSERVE_PALETTE = """
            (() => {
              const port = window.$PORT;
              if (window.top !== window || !port) return;
              const root = document.documentElement;
              let previous = '';
              let chosen = null;
              const report = () => {
                // The choice itself, not what it looks like now: "system" has to go on following the phone.
                let theme = '';
                try { theme = localStorage.getItem('vibe-remote-theme') || ''; } catch {}
                if (theme !== chosen) {
                  chosen = theme;
                  port.postMessage('$THEME' + theme);
                }
                const match = /^rgb\((\d+), (\d+), (\d+)\)$/.exec(getComputedStyle(root).backgroundColor);
                if (!match) return;
                const rgb = match.slice(1).map(value => ('0' + Number(value).toString(16)).slice(-2)).join('');
                if (rgb === previous) return;
                previous = rgb;
                port.postMessage(rgb);
              };
              const theme = window.matchMedia('(prefers-color-scheme: dark)');
              const observer = new MutationObserver(report);
              observer.observe(root, { attributes: true, attributeFilter: ['data-theme'] });
              if (theme.addEventListener) theme.addEventListener('change', report);
              else theme.addListener(report);
              window.addEventListener('pagehide', () => {
                observer.disconnect();
                if (theme.removeEventListener) theme.removeEventListener('change', report);
                else theme.removeListener(report);
              }, { once: true });
              window.requestAnimationFrame(report);
            })();
        """.trimIndent()
    }
}
