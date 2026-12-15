package bot.avibe.android

import java.net.URI
import java.security.MessageDigest
import java.security.SecureRandom
import java.util.Base64

private const val BROWSER_PATH = "/api/mobile/auth/browser"
private const val RETURN_PATH = "/mobile/auth/complete"
private const val LIFETIME_MS = 600_000L
private val tokenPattern = Regex("[A-Za-z0-9_-]{43}")
private val codePattern = Regex("[A-Za-z0-9._~-]{1,4096}")
private val continuationPattern = Regex("oauth_continue_[A-Za-z0-9_-]{43}")
private val encoder = Base64.getUrlEncoder().withoutPadding()

private fun canonicalToken(value: String): Boolean =
    tokenPattern.matches(value) && encoder.encodeToString(Base64.getUrlDecoder().decode(value)) == value

private fun uriAt(raw: String, origin: WebOrigin, path: String, allowEmptyFragment: Boolean = false): URI? {
    if (origin.scheme != "https" || raw.length > 8192 || WebOrigin.fromUrl(raw) != origin) return null
    val uri = URI(raw)
    if (uri.rawPath != path || (uri.rawFragment != null && !(allowEmptyFragment && uri.rawFragment == ""))) return null
    return uri
}

// These routes emit ASCII values without escaping. Reject duplicates and unrecognized shapes.
private fun parameters(uri: URI): Map<String, String>? {
    val query = uri.rawQuery ?: return null
    val values = mutableMapOf<String, String>()
    for (field in query.split('&')) {
        val separator = field.indexOf('=')
        if (separator <= 0 || separator == field.lastIndex) return null
        if (values.put(field.substring(0, separator), field.substring(separator + 1)) != null) return null
    }
    return values
}

internal class GitHubLoginContext private constructor(val instance: WebOrigin, val control: WebOrigin, private val query: String) {
    val resumeUrl: String get() = "${control.url}/auth/resume?$query"

    companion object {
        fun fromLogin(instance: WebOrigin, control: WebOrigin, loginUrl: String): GitHubLoginContext? {
            if (instance.scheme != "https" || instance == control) return null
            val uri = uriAt(loginUrl, control, "/login") ?: return null
            val fields = parameters(uri) ?: return null
            if (fields.keys.any { it !in setOf("continuation", "lang") } ||
                fields["continuation"]?.let(continuationPattern::matches) != true ||
                (fields["lang"] != null && fields["lang"] !in setOf("en", "zh"))
            ) return null
            return GitHubLoginContext(instance, control, requireNotNull(uri.rawQuery))
        }
    }
}

/** One in-memory attempt, scoped to a single WebView and its current login document. */
internal class GitHubHandoff(private val now: () -> Long) {
    internal class Start internal constructor(
        val context: GitHubLoginContext,
        val state: String,
        val challenge: String,
        internal val verifier: String,
        internal val startedAt: Long,
    )
    internal class Exchange internal constructor(val transaction: String, val verifier: String, val code: String)
    private enum class Phase { STARTING, BROWSER, EXCHANGING }
    private class Pending(val start: Start, var phase: Phase, var transaction: String? = null)
    private var pending: Pending? = null
    private val random = SecureRandom()

    fun start(context: GitHubLoginContext): Start? {
        if (pending?.let { live(it.start) } == true) return null
        val state = randomToken()
        val verifier = randomToken()
        val challenge = encoder.encodeToString(MessageDigest.getInstance("SHA-256").digest(verifier.toByteArray(Charsets.US_ASCII)))
        return Start(context, state, challenge, verifier, now()).also { pending = Pending(it, Phase.STARTING) }
    }

    fun browser(start: Start, transaction: String, url: String): Boolean {
        val attempt = active(start, Phase.STARTING) ?: return false
        val fields = uriAt(url, start.context.control, BROWSER_PATH)?.let(::parameters)
        if (!canonicalToken(transaction) || fields?.keys != setOf("launch") || !canonicalToken(fields.getValue("launch"))) {
            cancel(start)
            return false
        }
        attempt.transaction = transaction
        attempt.phase = Phase.BROWSER
        return true
    }

    fun exchange(start: Start, callback: String): Exchange? {
        val attempt = active(start, Phase.BROWSER) ?: return null
        val fields = uriAt(callback, start.context.control, RETURN_PATH, allowEmptyFragment = true)?.let(::parameters)
        val code = fields?.get("code")
        val state = fields?.get("state")
        if (fields?.keys != setOf("code", "state") || code == null || !codePattern.matches(code) || state == null ||
            !MessageDigest.isEqual(start.state.toByteArray(Charsets.US_ASCII), state.toByteArray(Charsets.US_ASCII))
        ) {
            cancel(start)
            return null
        }
        // Claim locally before making the one-use exchange, even if the response is lost.
        attempt.phase = Phase.EXCHANGING
        return Exchange(requireNotNull(attempt.transaction), start.verifier, code)
    }

    fun finish(start: Start): GitHubLoginContext? {
        active(start, Phase.EXCHANGING) ?: return null
        cancel(start)
        return start.context
    }

    fun owns(start: Start): Boolean = pending?.start === start && live(start)

    fun cancel(start: Start? = null) {
        if (start == null || pending?.start === start) pending = null
    }

    private fun active(start: Start, phase: Phase): Pending? = pending?.takeIf { owns(start) && it.phase == phase }
    private fun live(start: Start): Boolean = now() - start.startedAt in 0 until LIFETIME_MS
    private fun randomToken(): String = encoder.encodeToString(ByteArray(32).also(random::nextBytes))
}
