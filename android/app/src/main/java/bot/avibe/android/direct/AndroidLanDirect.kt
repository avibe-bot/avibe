package bot.avibe.android.direct

import android.app.Activity
import android.net.ConnectivityManager
import android.os.Handler
import android.os.Looper
import android.os.SystemClock
import bot.avibe.android.InstanceSelection
import bot.avibe.android.InstanceWebView
import bot.avibe.android.direct.network.androidNetworkMonitor
import bot.avibe.android.direct.proxy.AppliedProxyRoute
import bot.avibe.android.direct.proxy.DirectCandidateDialer
import bot.avibe.android.direct.proxy.SystemProxyStatus
import bot.avibe.android.direct.proxy.webViewProxyRoute
import bot.avibe.android.direct.rendezvous.androidRendezvous
import bot.avibe.android.direct.rendezvous.isManagedInstanceHost
import java.io.Closeable
import java.util.concurrent.Executors
import java.util.concurrent.RejectedExecutionException

internal class AndroidLanDirect private constructor(
    activity: Activity,
    selection: InstanceSelection,
    browser: InstanceWebView,
    manager: ConnectivityManager,
) : Closeable {
    private val main = Handler(Looper.getMainLooper())
    private val worker = Executors.newSingleThreadExecutor { task ->
        Thread(task, "avibe-lan-direct").apply { isDaemon = true }
    }
    private val systemProxy = { androidSystemProxy(manager) }
    private val proxyOwner = Any()
    private val controller = LanDirectController(
        selection.origin.host,
        DirectLaunchFactory { IrohDirectLaunch.create(activity.applicationContext) },
        { endpointId ->
            val rendezvous = androidRendezvous(selection.id, selection.origin.host, endpointId, browser.cookies)
            object : DirectRendezvous {
                override fun fetch() = rendezvous.fetch()
                override fun acceptsPeer(
                    offer: bot.avibe.android.direct.rendezvous.ValidatedLanOffer,
                    remoteEndpointId: String,
                ) = rendezvous.acceptsPeer(offer, remoteEndpointId)
            }
        },
        object : DirectRouteInstaller {
            override fun eligible(systemProxy: () -> SystemProxyStatus) = webViewProxyRoute.eligible(systemProxy)

            override fun open(
                hostname: String,
                dialer: DirectCandidateDialer,
                systemProxy: () -> SystemProxyStatus,
                applied: (AppliedProxyRoute) -> Unit,
                load: () -> Unit,
            ) = webViewProxyRoute.open(hostname, dialer, systemProxy, proxyOwner, applied, load)

            override fun openDefault(
                systemProxy: () -> SystemProxyStatus,
                applied: (AppliedProxyRoute) -> Unit,
                load: () -> Unit,
            ) = webViewProxyRoute.open(null, DirectCandidateDialer { _, _ -> null }, systemProxy, proxyOwner, applied, load)
        },
        systemProxy,
        DirectWork { task ->
            try {
                worker.execute(task)
            } catch (error: RejectedExecutionException) {
                throw IllegalStateException("Direct worker is closed", error)
            }
        },
        DirectMain { task -> main.post(task) },
        DirectDelay { millis, task ->
            val pending = Runnable(task)
            main.postDelayed(pending, millis)
            Closeable { main.removeCallbacks(pending) }
        },
        SystemClock::elapsedRealtime,
        browser::captureWorkbenchHandover,
    )
    private val monitor = androidNetworkMonitor(manager, controller::reprobe)
    private var disabled = false

    fun start(load: () -> Unit) = controller.start(load)

    fun foreground() {
        if (disabled) return
        controller.foreground()
        try {
            monitor.foreground()
        } catch (_: Exception) {
            try {
                monitor.background()
            } catch (_: Exception) {
                // The direct controller below still retires its route and loads the tunnel.
            }
            disabled = true
            controller.unavailable()
        }
    }

    fun background() {
        if (disabled) return
        try {
            monitor.background()
        } catch (_: Exception) {
            disabled = true
            controller.unavailable()
            return
        }
        controller.background()
        webViewProxyRoute.suspendOwner(proxyOwner)
    }

    fun authenticationEnded() {
        // Retire credentials even if the Activity is already in the background.
        controller.authenticationEnded()
        background()
        if (disabled) webViewProxyRoute.suspendOwner(proxyOwner)
    }

    override fun close() {
        try {
            monitor.background()
        } catch (_: Exception) {
            // Direct access is optional; the controller still retires its route below.
        }
        controller.close()
        webViewProxyRoute.retireOwner(proxyOwner)
        worker.shutdownNow()
    }

    companion object {
        /**
         * Off until the App has an Iroh library without port mapping, as on iOS (packaging/iroh-apple). The published
         * Android library looks for a router with every connection and asks it to open a port to the phone; it has no
         * switch for that.
         */
        private const val ENABLED = false

        fun create(activity: Activity, selection: InstanceSelection?, browser: InstanceWebView): AndroidLanDirect? {
            if (!ENABLED || selection == null || selection.origin.scheme != "https" || selection.origin.port != 443 ||
                !isManagedInstanceHost(selection.origin.host)
            ) return null
            val manager = activity.getSystemService(ConnectivityManager::class.java) ?: return null
            return AndroidLanDirect(activity, selection, browser, manager)
        }
    }
}

internal fun androidSystemProxy(manager: ConnectivityManager): SystemProxyStatus = try {
    if (manager.defaultProxy == null) SystemProxyStatus.ABSENT else SystemProxyStatus.CONFIGURED
} catch (_: Exception) {
    SystemProxyStatus.UNKNOWN
}
