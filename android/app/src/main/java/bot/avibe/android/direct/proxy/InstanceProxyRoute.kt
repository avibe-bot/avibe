package bot.avibe.android.direct.proxy

import java.io.Closeable
import java.io.IOException
import java.util.concurrent.ConcurrentHashMap
import java.util.concurrent.atomic.AtomicBoolean

internal interface InstanceProxyOverride {
    fun supportsOverride(): Boolean
    fun supportsReverseBypass(): Boolean
    fun set(host: String, port: Int, completed: (Boolean) -> Unit)
    fun clear(completed: (Boolean) -> Unit)
}

/** HTTP proxy and PAC both count as configured. Unknown includes denied or unavailable detection. */
internal enum class SystemProxyStatus { ABSENT, CONFIGURED, UNKNOWN }

/** Routes known to be ready for new requests, independent of the navigation deadline. */
internal enum class AppliedProxyRoute { OVERRIDE, DEFAULT }

/** Owns the process-wide override. Calls and callbacks must run on the main thread. */
internal class InstanceProxyRoute(
    private val override: InstanceProxyOverride,
    private val publicDialer: DirectCandidateDialer = PublicOriginDialer(),
) {
    private class Request(
        val host: String?,
        val dialer: DirectCandidateDialer,
        val systemProxy: () -> SystemProxyStatus,
        var load: (() -> Unit)?,
        var applied: ((AppliedProxyRoute) -> Unit)?,
    ) {
        var useProxy = host != null
    }

    private class Installed(val request: Request, val listener: ConnectProxy, val admitting: AtomicBoolean)

    private var desired: Request? = null
    private var currentOwner: Any? = null
    private var installed: Installed? = null
    private val draining = ConcurrentHashMap.newKeySet<ConnectProxy>()
    private var changing = false

    fun eligible(systemProxy: () -> SystemProxyStatus): Boolean = canInstall(systemProxy)

    /** Pass the selected HTTPS port-443 hostname. Release the lease when retiring its WebView. */
    fun open(
        hostname: String?,
        directDialer: DirectCandidateDialer,
        systemProxy: () -> SystemProxyStatus,
        owner: Any,
        applied: ((AppliedProxyRoute) -> Unit)? = null,
        load: () -> Unit,
    ): Closeable {
        val request = Request(hostname?.let(::proxyHostname), directDialer, systemProxy, load, applied)
        if (currentOwner !== owner) {
            retireConnections()
            currentOwner = owner
        }
        desired?.load = null
        desired = request
        update()
        return Closeable {
            if (desired === request) {
                suspendOwner(owner)
            }
        }
    }

    /** Ends the current route even if its override has already cleared. The WebView can resume. */
    fun suspendOwner(owner: Any) {
        if (currentOwner !== owner) return
        releaseRoute()
    }

    /** The WebView is gone; there is no later navigation to preserve. */
    fun retireOwner(owner: Any) {
        if (currentOwner !== owner) return
        currentOwner = null
        releaseRoute()
    }

    private fun releaseRoute() {
        desired?.load = null
        desired = null
        retireConnections()
        update()
    }

    private fun update(allowClearRetry: Boolean = true) {
        val request = desired
        val active = installed
        val retire = active != null && (active.request !== request || !active.request.useProxy)
        if (retire && active.admitting.getAndSet(false)) active.listener.retireConnections()
        if (changing) return
        if (retire) {
            changing = true
            override.clear { cleared ->
                changing = false
                if (cleared) {
                    if (currentOwner != null) {
                        // Earlier traffic was closed at retirement. New fallback traffic admitted
                        // before the acknowledgement can still be carrying the next document.
                        draining.add(active.listener)
                        active.listener.stopAccepting { draining.remove(active.listener) }
                    } else active.listener.close()
                    installed = null
                    update()
                } else {
                    // An unacknowledged clear may still leave WebView pointed at this listener.
                    // Keep it alive and unblock navigation; a later lifecycle event retries cleanup.
                    if (allowClearRetry) update(allowClearRetry = false)
                    else completeLoad(desired)
                }
            }
            return
        }

        if (request == null || (request.load == null && request.applied == null)) return
        if (request.load != null && active == null && request.useProxy && canInstall(request.systemProxy)) {
            val host = checkNotNull(request.host)
            val admitting = AtomicBoolean(true)
            val listener = try {
                ConnectProxy(host, DirectCandidateDialer { target, port ->
                    if (admitting.get()) request.dialer.open(target, port) else null
                }, publicDialer)
            } catch (_: IOException) {
                null
            } catch (_: SecurityException) {
                null
            }
            if (listener != null) {
                installed = Installed(request, listener, admitting)
                changing = true
                override.set(host, listener.port) { applied ->
                    changing = false
                    if (!applied) {
                        request.useProxy = false
                        if (admitting.getAndSet(false)) listener.retireConnections()
                        // A timed-out callback does not prove that WebView ignored the override.
                        // The listener remains valid while clear is attempted.
                        completeLoad(request)
                    }
                    update()
                }
                return
            }
        }
        completeLoad(request)
        if (desired === request) {
            val applied = request.applied
            request.applied = null
            applied?.invoke(if (active == null) AppliedProxyRoute.DEFAULT else AppliedProxyRoute.OVERRIDE)
        }
    }

    private fun retireConnections() {
        draining.forEach(ConnectProxy::close)
        draining.clear()
        installed?.let {
            it.admitting.set(false)
            it.listener.retireConnections()
        }
    }

    private fun completeLoad(request: Request?) {
        val load = request?.load ?: return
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
