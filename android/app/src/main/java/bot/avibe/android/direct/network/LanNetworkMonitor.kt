package bot.avibe.android.direct.network

import android.net.ConnectivityManager
import android.net.LinkProperties
import android.net.Network
import android.net.NetworkCapabilities
import android.os.Handler
import android.os.Looper
import androidx.annotation.MainThread

internal data class NetworkIdentity(
    val network: String?,
    val addresses: List<String>,
    val routes: List<String>,
    val proxy: String?,
    val transports: Set<Int>,
    val internet: Boolean,
    val validated: Boolean,
)

internal interface NetworkChanges {
    fun current(): NetworkIdentity

    /** Deliver on the lifecycle thread. Return the unregister action for this subscription. */
    fun register(changed: () -> Unit): () -> Unit
}

internal fun interface ReprobeQueue {
    fun schedule(delayMillis: Long, action: () -> Unit): () -> Unit
}

/** All lifecycle calls, notifications and reprobes run on the same thread. */
internal class LanNetworkMonitor(
    private val changes: NetworkChanges,
    private val queue: ReprobeQueue,
    private val reprobe: () -> Unit,
) {
    private var active: Subscription? = null

    @MainThread
    fun foreground() {
        if (active != null) return
        val subscription = Subscription(changes.current())
        subscription.unregister = changes.register(subscription::changed)
        active = subscription
        reprobe()
    }

    @MainThread
    fun background() {
        val subscription = active ?: return
        active = null
        subscription.cancelPending?.invoke()
        subscription.unregister()
    }

    private inner class Subscription(private var identity: NetworkIdentity) {
        lateinit var unregister: () -> Unit
        var cancelPending: (() -> Unit)? = null

        fun changed() {
            if (active !== this) return
            val next = changes.current()
            if (next == identity) return
            identity = next
            if (cancelPending != null) return
            // The first meaningful change fixes the deadline. A busy network cannot postpone it indefinitely.
            cancelPending = queue.schedule(250) {
                cancelPending = null
                if (active === this) reprobe()
            }
        }
    }
}

/** Requires ACCESS_NETWORK_STATE in the integrating app. */
internal fun androidNetworkMonitor(manager: ConnectivityManager, reprobe: () -> Unit): LanNetworkMonitor {
    val handler = Handler(Looper.getMainLooper())
    val changes = object : NetworkChanges {
        override fun current(): NetworkIdentity = manager.networkIdentity()

        override fun register(changed: () -> Unit): () -> Unit {
            val callback = object : ConnectivityManager.NetworkCallback() {
                override fun onAvailable(network: Network) = changed()
                override fun onLost(network: Network) = changed()
                override fun onCapabilitiesChanged(network: Network, capabilities: NetworkCapabilities) = changed()
                override fun onLinkPropertiesChanged(network: Network, properties: LinkProperties) = changed()
            }
            manager.registerDefaultNetworkCallback(callback, handler)
            return { manager.unregisterNetworkCallback(callback) }
        }
    }
    val queue = ReprobeQueue { delay, action ->
        val task = Runnable(action)
        handler.postDelayed(task, delay)
        val cancel: () -> Unit = { handler.removeCallbacks(task) }
        cancel
    }
    return LanNetworkMonitor(changes, queue, reprobe)
}

private fun ConnectivityManager.networkIdentity(): NetworkIdentity {
    val active = activeNetwork
    val capabilities = active?.let(::getNetworkCapabilities)
    val properties = active?.let(::getLinkProperties)
    val configuredProxy = defaultProxy
    return NetworkIdentity(
        network = active?.toString(),
        addresses = properties?.linkAddresses.orEmpty().map { "${it.address.hostAddress}/${it.prefixLength}" }.sorted(),
        routes = properties?.routes.orEmpty().map { it.toString() }.sorted(),
        proxy = configuredProxy?.let {
            listOf(
                it.host.orEmpty(),
                it.port.toString(),
                it.pacFileUrl?.toString().orEmpty(),
                it.exclusionList.orEmpty().sorted().joinToString(","),
            ).joinToString("|")
        },
        transports = (0..10).filterTo(sortedSetOf()) { capabilities?.hasTransport(it) == true },
        internet = capabilities?.hasCapability(NetworkCapabilities.NET_CAPABILITY_INTERNET) == true,
        validated = capabilities?.hasCapability(NetworkCapabilities.NET_CAPABILITY_VALIDATED) == true,
    )
}
