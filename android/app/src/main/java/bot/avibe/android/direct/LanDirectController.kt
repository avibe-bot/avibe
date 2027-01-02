package bot.avibe.android.direct

import bot.avibe.android.direct.network.NetworkChange
import bot.avibe.android.direct.proxy.AppliedProxyRoute
import bot.avibe.android.direct.proxy.DirectCandidateDialer
import bot.avibe.android.direct.proxy.DuplexConnection
import bot.avibe.android.direct.proxy.SystemProxyStatus
import bot.avibe.android.direct.rendezvous.ValidatedLanOffer
import java.io.Closeable
import java.io.InputStream
import java.io.OutputStream
import java.util.concurrent.ConcurrentHashMap
import java.util.concurrent.atomic.AtomicReference

internal interface DirectLaunch : Closeable {
    val endpointId: String
    fun connect(offer: ValidatedLanOffer): DirectLink?
}

internal interface DirectLink : DirectCandidateDialer, Closeable {
    val remoteEndpointId: String
}

internal fun interface DirectLaunchFactory {
    fun create(): DirectLaunch
}

internal interface DirectRendezvous {
    fun fetch(): ValidatedLanOffer?
    fun acceptsPeer(offer: ValidatedLanOffer, remoteEndpointId: String): Boolean
}

internal interface DirectRouteInstaller {
    fun eligible(systemProxy: () -> SystemProxyStatus): Boolean
    fun open(
        hostname: String,
        dialer: DirectCandidateDialer,
        systemProxy: () -> SystemProxyStatus,
        applied: (AppliedProxyRoute) -> Unit,
        load: () -> Unit,
    ): Closeable

    fun openDefault(
        systemProxy: () -> SystemProxyStatus,
        applied: (AppliedProxyRoute) -> Unit,
        load: () -> Unit,
    ): Closeable
}

internal class WorkbenchRouteReady(
    val generation: Long,
    val direct: Boolean,
    val isCurrent: () -> Boolean,
)

internal fun interface DirectWork {
    fun execute(task: () -> Unit)
}

internal fun interface DirectMain {
    fun post(task: () -> Unit)
}

internal fun interface DirectDelay {
    fun schedule(delayMillis: Long, task: () -> Unit): Closeable
}

/**
 * One selected Workbench. Lifecycle methods run on the main thread; probes run on one serial worker.
 */
internal class LanDirectController(
    private val hostname: String,
    private val launchFactory: DirectLaunchFactory,
    private val rendezvousFactory: (String) -> DirectRendezvous,
    private val routes: DirectRouteInstaller,
    private val systemProxy: () -> SystemProxyStatus,
    private val work: DirectWork,
    private val main: DirectMain,
    private val delay: DirectDelay,
    private val elapsedMillis: () -> Long,
    private val captureHandover: () -> ((WorkbenchRouteReady) -> Unit)? = { null },
) : Closeable {
    private enum class ProbeMode { REPLACE, REFRESH }
    private enum class RouteMode { DIRECT, DEFAULT }

    private class Route(val mode: RouteMode) {
        var lease: Closeable? = null
        var applied: AppliedProxyRoute? = null
    }

    private class Handover(
        val notify: (WorkbenchRouteReady) -> Unit,
        var fallbackPending: Boolean,
    ) {
        var resolvedGeneration: Long? = null
    }

    private data class Session(val launch: DirectLaunch, val rendezvous: DirectRendezvous)

    /** The launch key belongs to an authentication lifetime, including while a probe is running. */
    private class AuthenticationEpoch : Closeable {
        private var retired = false
        private var session: Session? = null

        fun obtain(create: () -> Session): Session? {
            synchronized(this) {
                if (retired) return null
                session?.let { return it }
            }
            // The serial probe worker is the only creator. Do not hold the lock across native setup.
            val created = create()
            synchronized(this) {
                if (!retired) {
                    session = created
                    return created
                }
            }
            created.launch.close()
            return null
        }

        @Synchronized
        fun owns(candidate: Session?): Boolean = !retired && candidate != null && candidate === session

        override fun close() {
            val previous = synchronized(this) {
                retired = true
                session.also { session = null }
            }
            previous?.launch?.close()
        }
    }

    private data class Result(
        val session: Session?,
        val offer: ValidatedLanOffer?,
        val link: DirectLink?,
        val reused: ActivePath?,
    )

    /**
     * New streams use the latest admitted offer. Retiring a path stops new streams immediately,
     * while an ordinary refresh lets already-open tunnels drain before closing their Iroh link.
     */
    private class ActivePath(
        private val epoch: AuthenticationEpoch,
        private val session: Session,
        initialOffer: ValidatedLanOffer,
        private val link: DirectLink,
        private val closed: () -> Unit,
        private val failed: () -> Unit,
    ) {
        private val offer = AtomicReference(initialOffer)
        private val lock = Any()
        private var activeStreams = 0
        private var retired = false
        private var linkClosed = false

        fun canRenew(next: ValidatedLanOffer): Boolean {
            val current = offer.get()
            return current.generation == next.generation &&
                current.serverEndpointId == next.serverEndpointId &&
                current.addresses == next.addresses &&
                current.alpn == next.alpn &&
                link.remoteEndpointId == next.serverEndpointId
        }

        fun renew(next: ValidatedLanOffer): Boolean = synchronized(lock) {
            if (retired || linkClosed || !canRenew(next)) return false
            offer.set(next)
            true
        }

        fun probe(): Boolean {
            val stream = open(hostname = offer.get().hostname, port = 443) ?: return false
            stream.close()
            return true
        }

        fun open(hostname: String, port: Int): DuplexConnection? {
            synchronized(lock) {
                if (retired || linkClosed || !epoch.owns(session)) return null
                val current = offer.get()
                if (!session.rendezvous.acceptsPeer(current, link.remoteEndpointId)) return null
                activeStreams++
            }
            val stream = try {
                link.open(hostname, port)
            } catch (_: Exception) {
                null
            } catch (_: LinkageError) {
                null
            }
            if (stream == null) {
                fail()
                releaseStream()
                return null
            }
            return RetainedConnection(stream, ::releaseStream)
        }

        fun retireWhenIdle() {
            val closeLink = synchronized(lock) {
                retired = true
                activeStreams == 0 && markLinkClosed()
            }
            if (closeLink) closeLink()
        }

        fun closeNow() {
            val closeLink = synchronized(lock) {
                retired = true
                markLinkClosed()
            }
            if (closeLink) closeLink()
        }

        private fun fail() {
            var notify = false
            val closeLink = synchronized(lock) {
                if (!retired) {
                    retired = true
                    notify = true
                }
                activeStreams == 0 && markLinkClosed()
            }
            if (closeLink) closeLink()
            if (notify) failed()
        }

        private fun releaseStream() {
            val closeLink = synchronized(lock) {
                check(activeStreams > 0)
                activeStreams--
                retired && activeStreams == 0 && markLinkClosed()
            }
            if (closeLink) closeLink()
        }

        private fun markLinkClosed(): Boolean {
            if (linkClosed) return false
            linkClosed = true
            return true
        }

        private fun closeLink() {
            try {
                link.close()
            } finally {
                closed()
            }
        }
    }

    private class RetainedConnection(
        private val delegate: DuplexConnection,
        private val released: () -> Unit,
    ) : DuplexConnection {
        private var closed = false
        override val input: InputStream get() = delegate.input
        override val output: OutputStream get() = delegate.output
        override fun shutdownOutput() = delegate.shutdownOutput()
        override fun close() {
            synchronized(this) {
                if (closed) return
                closed = true
            }
            try {
                delegate.close()
            } finally {
                released()
            }
        }
    }

    private var authentication = AuthenticationEpoch()
    private val activePath = AtomicReference<ActivePath?>()
    private val allPaths = ConcurrentHashMap.newKeySet<ActivePath>()
    private val routeDialer = DirectCandidateDialer { host, port -> activePath.get()?.open(host, port) }
    private var route: Route? = null
    private var handover: Handover? = null
    private var pendingLoad: (() -> Unit)? = null
    private var fallback: Closeable? = null
    private var renewal: Closeable? = null
    private var generation = 0L
    private var foreground = false
    private var disabled = false
    private var closed = false
    private var probing = false
    private var pendingProbe: ProbeMode? = null
    private var failures = 0

    fun start(load: () -> Unit) {
        check(pendingLoad == null && !closed)
        pendingLoad = load
    }

    fun foreground() {
        if (closed || disabled) return
        foreground = true
    }

    fun reprobe(change: NetworkChange = NetworkChange.DESCRIPTION) {
        if (!foreground || closed || disabled) return
        // A departed default network cannot be trusted to deliver a FIN. Close all of its
        // direct links (including draining generations) so WebView can reconnect promptly.
        // Keep the loopback listener installed for new streams and public fallback.
        if (change == NetworkChange.HANDOVER) {
            val mayHaveDirectStreams = route?.applied == AppliedProxyRoute.OVERRIDE && allPaths.isNotEmpty()
            val fallbackPending = mayHaveDirectStreams || handover?.fallbackPending == true
            handover = captureHandover()?.let { Handover(it, fallbackPending) }
            closeAllPaths()
        } else if (change == NetworkChange.INITIAL && pendingLoad == null && admittedRoute() != true) {
            handover = captureHandover()?.let { Handover(it, fallbackPending = false) }
        }
        requestProbe(ProbeMode.REPLACE)
    }

    private fun refresh() {
        if (!foreground || closed || disabled) return
        requestProbe(ProbeMode.REFRESH)
    }

    private fun requestProbe(mode: ProbeMode) {
        generation++
        if (!routes.eligible(systemProxy)) {
            pendingProbe = null
            retireDirectRoute()
            loadDefault()
            resolveHandover()
            return
        }
        if (mode == ProbeMode.REPLACE) {
            failures = 0
            suspendDirectPath()
        }
        ensureFallback()
        if (probing) {
            if (mode == ProbeMode.REPLACE || pendingProbe == null) pendingProbe = mode
            return
        }
        startProbe(generation, mode)
    }

    fun background() {
        if (!foreground) return
        foreground = false
        handover = null
        generation++
        pendingProbe = null
        fallback?.close()
        fallback = null
        retireDirectRoute()
    }

    fun authenticationEnded() {
        if (closed) return
        authentication.close()
        authentication = AuthenticationEpoch()
        background()
    }

    fun unavailable() {
        if (closed || disabled) return
        foreground = false
        disabled = true
        handover = null
        generation++
        pendingProbe = null
        fallback?.close()
        fallback = null
        retireDirectRoute()
        authentication.close()
        loadDefault()
    }

    override fun close() {
        if (closed) return
        closed = true
        foreground = false
        handover = null
        generation++
        pendingProbe = null
        fallback?.close()
        fallback = null
        renewal?.close()
        renewal = null
        closeRoute()
        closeAllPaths()
        pendingLoad = null
        authentication.close()
    }

    private fun ensureFallback() {
        if (pendingLoad == null || fallback != null) return
        fallback = delay.schedule(INITIAL_FALLBACK_MILLIS) {
            fallback = null
            if (foreground && !closed) loadDefault()
        }
    }

    private fun startProbe(ticket: Long, mode: ProbeMode) {
        probing = true
        val epoch = authentication
        val currentPath = activePath.get().takeIf { mode == ProbeMode.REFRESH }
        try {
            work.execute {
                val result = probe(epoch, currentPath)
                main.post { completed(ticket, mode, epoch, result) }
            }
        } catch (_: RuntimeException) {
            probing = false
            loadDefault()
            resolveHandover()
        }
    }

    private fun probe(epoch: AuthenticationEpoch, currentPath: ActivePath?): Result {
        var current: Session? = null
        var offer: ValidatedLanOffer? = null
        var connected: DirectLink? = null
        try {
            current = epoch.obtain {
                val launch = launchFactory.create()
                try {
                    Session(launch, rendezvousFactory(launch.endpointId))
                } catch (error: Exception) {
                    launch.close()
                    throw error
                } catch (error: LinkageError) {
                    launch.close()
                    throw error
                }
            } ?: return Result(null, null, null, null)
            if (!epoch.owns(current)) return Result(current, null, null, null)
            offer = current.rendezvous.fetch() ?: return Result(current, null, null, null)
            if (!epoch.owns(current)) return Result(current, offer, null, null)
            if (currentPath != null && currentPath.renew(offer) && currentPath.probe()) {
                return Result(current, offer, null, currentPath)
            }
            connected = current.launch.connect(offer) ?: return Result(current, offer, null, null)
            if (!epoch.owns(current) || !current.rendezvous.acceptsPeer(offer, connected.remoteEndpointId)) {
                return Result(current, offer, null, null)
            }
            val probe = connected.open(hostname, 443) ?: return Result(current, offer, null, null)
            probe.use { }
            if (!epoch.owns(current) || !current.rendezvous.acceptsPeer(offer, connected.remoteEndpointId)) {
                return Result(current, offer, null, null)
            }
            return Result(current, offer, connected, null).also { connected = null }
        } catch (_: Exception) {
            return Result(current, offer, null, null)
        } catch (_: LinkageError) {
            return Result(current, offer, null, null)
        } finally {
            connected?.close()
        }
    }

    private fun completed(ticket: Long, mode: ProbeMode, epoch: AuthenticationEpoch, result: Result) {
        probing = false
        val sameAuthentication = epoch === authentication && epoch.owns(result.session)
        val eligibleNow = routes.eligible(systemProxy)
        val accepted = !closed && !disabled && foreground && ticket == generation && eligibleNow &&
            result.offer != null && sameAuthentication &&
            (result.link != null || result.reused != null && activePath.get() === result.reused)
        if (accepted) {
            failures = 0
            fallback?.close()
            fallback = null
            if (result.reused == null) {
                val activeSession = checkNotNull(result.session)
                val activeOffer = checkNotNull(result.offer)
                val activeLink = checkNotNull(result.link)
                lateinit var replacement: ActivePath
                replacement = ActivePath(
                    epoch,
                    activeSession,
                    activeOffer,
                    activeLink,
                    { allPaths.remove(replacement) },
                    { main.post { pathFailed(replacement) } },
                )
                allPaths.add(replacement)
                activePath.getAndSet(replacement)?.retireWhenIdle()
            }
            // The initial deadline or a failed startup probe may have loaded the public
            // document while this probe was running or waiting for a retry. Capture it
            // before switching routes, and keep that document bound to the proxy callback.
            if (handover == null && pendingLoad == null && route?.mode == RouteMode.DEFAULT) {
                handover = captureHandover()?.let { Handover(it, fallbackPending = false) }
            }
            installDirectRoute()
            scheduleRenewal(checkNotNull(result.offer).deadlineElapsedMillis)
            resolveHandover()
        } else {
            result.link?.close()
            if (!closed && !disabled && foreground && ticket == generation && epoch === authentication) {
                if (!eligibleNow) {
                    retireDirectRoute()
                    loadDefault()
                } else {
                    if (mode == ProbeMode.REFRESH) suspendDirectPath()
                    if (mode == ProbeMode.REPLACE || handover != null) loadDefault()
                    scheduleRefresh(RETRY_MILLIS[minOf(failures++, RETRY_MILLIS.lastIndex)])
                }
                resolveHandover()
            }
        }

        val next = pendingProbe
        if (next != null && foreground && !closed && !disabled) {
            pendingProbe = null
            startProbe(generation, next)
        }
    }

    private fun installDirectRoute() {
        if (route?.mode != RouteMode.DIRECT) replaceRoute(RouteMode.DIRECT)
    }

    private fun loadDefault() {
        fallback?.close()
        fallback = null
        if (route?.mode == RouteMode.DEFAULT) return
        if (pendingLoad != null || (handover != null && route == null)) replaceRoute(RouteMode.DEFAULT)
    }

    private fun completeInitialLoad() {
        fallback?.close()
        fallback = null
        val load = pendingLoad ?: return
        pendingLoad = null
        load()
    }

    private fun resolveHandover() {
        handover?.resolvedGeneration = generation
        deliverHandover()
    }

    // A reprobe can reuse a confirmed override. If either the probe or the override is still
    // pending, its completion runs this check again for the same live document.
    private fun deliverHandover() {
        val ready = handover ?: return
        if (ready.resolvedGeneration != generation) return
        val direct = admittedRoute() ?: return
        if (direct) {
            handover = null
        } else {
            // Public fallback settles only this leg of the handover. A later retry may still
            // admit a direct path while the public stream is healthy.
            if (!ready.fallbackPending) return
            ready.fallbackPending = false
        }
        val epoch = authentication
        ready.notify(WorkbenchRouteReady(generation, direct) {
            epoch === authentication && admittedRoute() == direct
        })
    }

    private fun admittedRoute(): Boolean? {
        if (!foreground) return null
        return when (route?.applied) {
            AppliedProxyRoute.DEFAULT -> false
            AppliedProxyRoute.OVERRIDE -> if (routes.eligible(systemProxy)) activePath.get() != null else null
            null -> null
        }
    }

    private fun replaceRoute(mode: RouteMode) {
        val previous = route
        val replacement = Route(mode)
        route = replacement
        val applied: (AppliedProxyRoute) -> Unit = { acknowledged ->
            if (route === replacement) {
                replacement.applied = acknowledged
                deliverHandover()
            }
        }
        val load: () -> Unit = { if (route === replacement) completeInitialLoad() }
        val lease = when (mode) {
            RouteMode.DIRECT -> routes.open(hostname, routeDialer, systemProxy, applied, load)
            RouteMode.DEFAULT -> routes.openDefault(systemProxy, applied, load)
        }
        if (route === replacement) replacement.lease = lease else lease.close()
        previous?.lease?.close()
    }

    private fun closeRoute() {
        val previous = route
        route = null
        previous?.lease?.close()
    }

    private fun retireDirectRoute() {
        renewal?.close()
        renewal = null
        closeRoute()
        closeAllPaths()
    }

    private fun suspendDirectPath() {
        renewal?.close()
        renewal = null
        activePath.getAndSet(null)?.retireWhenIdle()
    }

    private fun pathFailed(path: ActivePath) {
        if (!activePath.compareAndSet(path, null)) return
        renewal?.close()
        renewal = null
        if (foreground && !closed && !disabled) scheduleRefresh(0)
    }

    private fun closeAllPaths() {
        activePath.set(null)
        allPaths.toList().forEach(ActivePath::closeNow)
    }

    private fun scheduleRenewal(deadline: Long) {
        val remaining = (deadline - elapsedMillis()).coerceAtLeast(0L)
        val margin = minOf(RENEWAL_MARGIN_MILLIS, remaining / 5)
        scheduleRefresh((remaining - margin).coerceAtLeast(MIN_RENEWAL_DELAY_MILLIS))
    }

    private fun scheduleRefresh(waitMillis: Long) {
        renewal?.close()
        renewal = delay.schedule(waitMillis) {
            renewal = null
            refresh()
        }
    }

    private companion object {
        const val INITIAL_FALLBACK_MILLIS = 1_500L
        const val RENEWAL_MARGIN_MILLIS = 30_000L
        const val MIN_RENEWAL_DELAY_MILLIS = 5_000L
        val RETRY_MILLIS = longArrayOf(1_000L, 5_000L, 15_000L, 60_000L, 300_000L)
    }
}
