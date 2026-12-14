package bot.avibe.android

import java.net.URI
import java.util.Locale

internal data class WebOrigin private constructor(val scheme: String, val host: String, val port: Int) {
    val url: String
        get() = "$scheme://$host" + if (port == defaultPort(scheme)) "" else ":$port"

    companion object {
        fun fromUrl(value: String): WebOrigin? = parseUri(value)?.let(::fromUri)

        fun configured(value: String): WebOrigin? {
            val uri = parseUri(value.trim()) ?: return null
            val origin = fromUri(uri) ?: return null
            if (origin.scheme != "https" || uri.rawQuery != null || uri.rawFragment != null) return null
            return origin.takeIf { uri.rawPath in setOf("", "/") }
        }

        private fun fromUri(uri: URI): WebOrigin? {
            val scheme = uri.scheme?.lowercase(Locale.ROOT) ?: return null
            val host = uri.host?.lowercase(Locale.ROOT) ?: return null
            if (scheme !in setOf("https", "http") || uri.rawUserInfo != null) return null
            val port = if (uri.port == -1) defaultPort(scheme) else uri.port
            return WebOrigin(scheme, host, port).takeIf { port in 1..65535 }
        }

        private fun defaultPort(scheme: String) = if (scheme == "https") 443 else 80
    }
}

private fun parseUri(value: String): URI? = try {
    URI(value)
} catch (_: java.net.URISyntaxException) {
    null
}

internal enum class Destination { INSTANCE, AUTHENTICATION, EXTERNAL, UNSUPPORTED_SIGN_IN, BLOCKED }

internal class NavigationPolicy(
    private val instance: WebOrigin,
    private val authentication: Set<WebOrigin> = productionAuthentication,
) {
    fun destination(url: String): Destination {
        val origin = WebOrigin.fromUrl(url) ?: return Destination.BLOCKED
        return when {
            origin == instance -> Destination.INSTANCE
            origin in authentication -> Destination.AUTHENTICATION
            usesUnsupportedSignIn(origin, url) -> Destination.UNSUPPORTED_SIGN_IN
            else -> Destination.EXTERNAL
        }
    }

    fun isEmbedded(url: String): Boolean =
        destination(url) in setOf(Destination.INSTANCE, Destination.AUTHENTICATION)

    fun allowsBridge(source: String, isMainFrame: Boolean): Boolean =
        isMainFrame && WebOrigin.fromUrl(source) == instance

    fun allowsBack(currentUrl: String?, previousUrl: String?): Boolean =
        currentUrl?.let(WebOrigin::fromUrl) == instance && previousUrl?.let(WebOrigin::fromUrl) == instance

    private fun usesUnsupportedSignIn(origin: WebOrigin, url: String): Boolean {
        if (origin in googleSignIn) return true
        val uri = parseUri(url) ?: return false
        val path = uri.rawPath.lowercase(Locale.ROOT)
        val signInPath = when (origin.url) {
            "https://github.com" -> path == "/login/oauth" || path.startsWith("/login/oauth/")
            "https://appleid.apple.com" -> path == "/auth/authorize"
            else -> false
        }
        return signInPath && uri.rawQuery.orEmpty().split('&').any { item ->
            if (!item.startsWith("redirect_uri=")) return@any false
            val redirect = try {
                java.net.URLDecoder.decode(item.substringAfter('='), Charsets.UTF_8.name())
            } catch (_: IllegalArgumentException) {
                return@any false
            }
            WebOrigin.fromUrl(redirect) in authentication
        }
    }

    companion object {
        val productionAuthentication = setOf(
            "https://avibe.bot",
            "https://auth.avibe.bot",
            "https://mctppyrqmrjotgkrwdse.supabase.co",
        ).mapTo(mutableSetOf()) { requireNotNull(WebOrigin.configured(it)) }

        private val googleSignIn = setOf(
            "https://accounts.google.com",
            "https://accounts.googleusercontent.com",
        ).mapTo(mutableSetOf()) { requireNotNull(WebOrigin.configured(it)) }
    }
}

internal fun isExternalAppUrl(url: String): Boolean {
    if (WebOrigin.fromUrl(url) != null) return true
    val uri = parseUri(url) ?: return false
    return uri.scheme?.lowercase(Locale.ROOT) in setOf("mailto", "tel") &&
        uri.isOpaque && !uri.rawSchemeSpecificPart.isNullOrBlank()
}
