package bot.avibe.android

import android.os.SystemClock
import android.webkit.WebView
import java.net.CookieManager
import java.net.CookiePolicy
import java.net.Proxy
import java.net.URI
import java.util.UUID
import javax.net.ssl.HttpsURLConnection
import org.json.JSONArray
import org.json.JSONObject

/** This adapter is only wired into the isolated HTTPS acceptance APK. */
internal class FixtureGitHubSignIn(
    private val view: WebView,
    private val instance: WebOrigin,
    private val control: WebOrigin,
    private val isControlDocument: () -> Boolean,
    private val restoreForm: () -> Unit,
) {
    private val handoff = GitHubHandoff(SystemClock::elapsedRealtime)

    fun intercept(redirect: String): Boolean {
        // The caller has already classified this request as an unsupported main-frame sign-in.
        if (WebOrigin.fromUrl(redirect)?.url != "https://github.com" || !isControlDocument()) return false
        val login = view.url ?: return false
        val context = GitHubLoginContext.fromLogin(instance, control, login) ?: return false
        val start = handoff.start(context) ?: return true
        fun onLogin() = isControlDocument() && view.url == login
        fun fail() {
            handoff.cancel(start)
            if (onLogin()) restoreForm()
        }
        if (!view.post {
            post(start, login, "/api/mobile/auth/start", JSONObject()
                .put("provider", "github").put("state", start.state).put("code_challenge", start.challenge)) { result ->
                val payload = result?.optJSONObject("start")
                val browser = payload?.optString("browser_url").orEmpty()
                if (!handoff.browser(start, payload?.optString("transaction_id").orEmpty(), browser)) {
                    fail()
                    return@post
                }
                Thread {
                    val callback = runCatching { simulateBrowser(browser, control) }.getOrNull()
                    view.post callbackDelivery@{
                        if (!onLogin() || !handoff.owns(start)) return@callbackDelivery
                        val exchange = callback?.let { handoff.exchange(start, it) }
                        if (exchange == null) {
                            fail()
                            return@callbackDelivery
                        }
                        post(start, login, "/api/mobile/auth/exchange", JSONObject()
                            .put("code", exchange.code).put("code_verifier", exchange.verifier)
                            .put("transaction_id", exchange.transaction)) { exchanged ->
                                if (exchanged?.optBoolean("exchanged") != true) {
                                    fail()
                                } else {
                                    handoff.finish(start)?.let { view.loadUrl(it.resumeUrl) }
                                }
                            }
                    }
                }.start()
            }
        }) {
            handoff.cancel(start)
            return false
        }
        return true
    }

    fun cancel() = handoff.cancel()

    // A bounded fetch from the existing login document uses its own broker cookie store.
    // No message listener, cookie access, injected interface, or cross-origin fetch is needed.
    private fun post(start: GitHubHandoff.Start, login: String, path: String, body: JSONObject, result: (JSONObject?) -> Unit) {
        fun current() = handoff.owns(start) && isControlDocument() && view.url == login
        if (!current()) return
        val key = "fixtureBroker_${UUID.randomUUID()}"
        val slot = "window[${JSONObject.quote(key)}]"
        val quotedLogin = JSONObject.quote(login)
        val script = """
            (() => {
              if (location.href !== $quotedLogin) return false;
              $slot = null;
              fetch(${JSONObject.quote(path)}, {
                method: 'POST', credentials: 'same-origin', cache: 'no-store', redirect: 'error',
                headers: {'Content-Type': 'application/json'}, body: ${JSONObject.quote(body.toString())},
                signal: AbortSignal.timeout(5000)
              }).then(async response => {
                if (response.status === 204) return {exchanged: true};
                if (response.status !== 200) return {};
                const text = await response.text();
                return text.length <= 8192 ? {start: JSON.parse(text)} : {};
              }).catch(() => ({})).then(value => { $slot = value; });
              return true;
            })()
        """.trimIndent()
        val deadline = SystemClock.elapsedRealtime() + 7000
        fun poll() {
            if (!current()) return
            view.evaluateJavascript("(() => { if (location.href !== $quotedLogin) return '{}'; const v = $slot; if (!v) return null; delete $slot; return JSON.stringify(v); })()") { raw ->
                if (!current()) return@evaluateJavascript
                val answer = runCatching { JSONObject(JSONArray("[$raw]").getString(0)) }.getOrNull()
                if (answer != null || SystemClock.elapsedRealtime() >= deadline) result(answer)
                else view.postDelayed(::poll, 100)
            }
        }
        view.evaluateJavascript(script) { started ->
            if (!current()) return@evaluateJavascript
            if (started == "true") poll() else result(null)
        }
    }
}

/** Local browser double. Its in-memory cookie store is independent of WebView. */
private fun simulateBrowser(launch: String, control: WebOrigin): String? {
    require(control.scheme == "https" && control.host == "127.0.0.1")
    val cookies = CookieManager(null, CookiePolicy.ACCEPT_ORIGINAL_SERVER)
    var target = URI(launch)
    repeat(4) {
        if (WebOrigin.fromUrl(target.toString()) != control) return null
        if (target.rawPath == "/mobile/auth/complete") return target.toString()
        if (target.rawPath !in setOf("/api/mobile/auth/browser", "/auth/v1/authorize", "/api/mobile/auth/callback")) return null
        val connection = target.toURL().openConnection(Proxy.NO_PROXY) as HttpsURLConnection
        try {
            connection.instanceFollowRedirects = false
            connection.connectTimeout = 3000
            connection.readTimeout = 6000
            // Match browser cookie syntax. Java's CookieManager formats Max-Age
            // cookies as quoted RFC 2965 fields, which the broker rejects.
            cookies.cookieStore.get(target).singleOrNull {
                it.name == "__Host-avibe-mobile-browser" && it.secure && it.path == "/" && !it.hasExpired()
            }?.let {
                connection.setRequestProperty("Cookie", "${it.name}=${it.value}")
            }
            if (connection.responseCode != 303) return null
            cookies.put(target, connection.headerFields.filterKeys { it != null })
            val location = connection.getHeaderField("Location") ?: return null
            target = target.resolve(location)
        } finally {
            connection.disconnect()
        }
    }
    return null
}
