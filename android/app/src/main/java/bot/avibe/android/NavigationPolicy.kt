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
        val origin = WebOrigin.fromUrl(url)
            ?: return if (isExternalContactUrl(url)) Destination.EXTERNAL else Destination.BLOCKED
        return when {
            origin == instance -> Destination.INSTANCE
            // Reading these must not replace a half-filled sign-in page, which Back cannot restore.
            origin == website && parseUri(url)?.path?.trimEnd('/') in legalPages -> Destination.EXTERNAL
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

    fun restorableRoute(url: String): String? {
        if (WebOrigin.fromUrl(url) != instance) return null
        val route = parseUri(url)?.rawPath ?: return null
        if (route == "/") return route
        val segments = route.removePrefix("/").removeSuffix("/").split('/')
        if (segments.first() !in workbenchRoutes || segments.any {
            it == "." || it == ".." || !routeSegment.matches(it)
        }) return null
        return route
    }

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
        private val routeSegment = Regex("[A-Za-z0-9._~-]+")
        private val workbenchRoutes = setOf(
            "agents", "apps", "balance", "chat", "contacts", "harness", "inbox", "projects", "search", "settings",
            "skills", "vaults",
        )

        private val website = requireNotNull(WebOrigin.configured("https://avibe.bot"))
        private val legalPages = setOf("/terms", "/privacy")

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

internal fun isExternalAppUrl(url: String): Boolean = WebOrigin.fromUrl(url) != null || isExternalContactUrl(url)

internal fun NavigationPolicy.usesDirectTransport(url: String): Boolean =
    destination(url) == Destination.INSTANCE &&
        parseUri(url)?.path?.trimEnd('/') !in setOf("/login", "/auth/login", "/auth/callback")

internal class DirectNavigation(private val policy: NavigationPolicy, private val changed: (Boolean) -> Unit) {
    var eligible = true
        private set

    fun requested(url: String) {
        // Do not wait for a document callback: an authentication round trip can be all redirects.
        // Only an arrived Workbench document can restore eligibility.
        if (policy.isEmbedded(url) && !policy.usesDirectTransport(url)) set(false)
    }

    fun arrived(url: String) {
        set(policy.usesDirectTransport(url))
    }

    private fun set(next: Boolean) {
        if (eligible == next) return
        eligible = next
        changed(next)
    }
}

internal fun isExternalContactUrl(url: String): Boolean {
    val uri = parseUri(url) ?: return false
    return uri.scheme?.lowercase(Locale.ROOT) in setOf("mailto", "tel") &&
        uri.isOpaque && !uri.rawSchemeSpecificPart.isNullOrBlank()
}

internal fun accountProviderOrigin(address: String, providers: Set<String>): String? {
    val uri = parseUri(address) ?: return null
    if (uri.rawPath !in setOf("", "/") || uri.rawQuery != null || uri.rawFragment != null) return null
    return WebOrigin.fromUrl(address)?.url?.takeIf(providers::contains)
}
