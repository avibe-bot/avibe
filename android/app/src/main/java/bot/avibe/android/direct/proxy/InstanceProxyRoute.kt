package bot.avibe.android.direct.proxy

import java.io.Closeable
import java.io.IOException

internal interface InstanceProxyOverride {
    fun supportsOverride(): Boolean
    fun supportsReverseBypass(): Boolean
    fun set(host: String, port: Int, completed: (Boolean) -> Unit)
    fun clear(completed: (Boolean) -> Unit)
}

/** HTTP proxy and PAC both count as configured. Unknown includes denied or unavailable detection. */
internal enum class SystemProxyStatus { ABSENT, CONFIGURED, UNKNOWN }

/** Owns the process-wide override. Calls and callbacks must run on the main thread. */
internal class InstanceProxyRoute(private val override: InstanceProxyOverride) {
    private class Request(
        val host: String?,
        val dialer: DirectCandidateDialer,
        val systemProxy: () -> SystemProxyStatus,
        var load: (() -> Unit)?,
    ) {
        var useProxy = host != null
    }

    private class Installed(val request: Request, val listener: ConnectProxy)

    private var desired: Request? = null
    private var installed: Installed? = null
    private var changing = false

    fun eligible(systemProxy: () -> SystemProxyStatus): Boolean = canInstall(systemProxy)

    /** Pass the selected HTTPS port-443 hostname. Release the lease when retiring its WebView. */
    fun open(
        hostname: String?,
        directDialer: DirectCandidateDialer,
        systemProxy: () -> SystemProxyStatus,
        load: () -> Unit,
    ): Closeable {
        val request = Request(hostname?.let(::proxyHostname), directDialer, systemProxy, load)
        desired?.load = null
        desired = request
        update()
        return Closeable {
            if (desired === request) {
                request.load = null
                desired = null
                update()
            }
        }
    }

    private fun update(allowClearRetry: Boolean = true) {
        val request = desired
        val active = installed
        // Retire the sockets immediately, even if WebView is still installing their override.
        val retire = active != null && (active.request !== request || !active.request.useProxy)
        if (retire) active.listener.close()
        if (changing) return
        if (retire) {
            changing = true
            override.clear { cleared ->
                changing = false
                if (cleared) {
                    installed = null
                    update()
                } else if (allowClearRetry) {
                    update(allowClearRetry = false)
                }
                // Until WebView acknowledges clear, a later lifecycle change must still retire this override.
            }
            return
        }

        val load = request?.load ?: return
        if (active == null && request.useProxy && canInstall(request.systemProxy)) {
            val host = checkNotNull(request.host)
            val listener = try {
                ConnectProxy(host, request.dialer)
            } catch (_: IOException) {
                null
            } catch (_: SecurityException) {
                null
            }
            if (listener != null) {
                installed = Installed(request, listener)
                changing = true
                override.set(host, listener.port) { applied ->
                    changing = false
                    if (!applied) request.useProxy = false
                    update()
                }
                return
            }
        }
        request.load = null
        load()
    }

    private fun canInstall(systemProxy: () -> SystemProxyStatus): Boolean {
        if (!override.supportsOverride() || !override.supportsReverseBypass()) return false
        // Reverse bypass would discard the system HTTP proxy or PAC for other hosts.
        return try {
            systemProxy() == SystemProxyStatus.ABSENT
        } catch (_: Exception) {
            false
        }
    }
}
