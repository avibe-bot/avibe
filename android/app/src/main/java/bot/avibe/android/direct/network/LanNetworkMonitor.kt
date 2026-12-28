package bot.avibe.android.direct.network

import android.net.ConnectivityManager
import android.net.LinkProperties
import android.net.Network
import android.net.NetworkCapabilities
import android.os.Handler
import android.os.Looper
import androidx.annotation.MainThread

internal fun interface NetworkChanges {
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
        val subscription = Subscription()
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

    private inner class Subscription {
        lateinit var unregister: () -> Unit
        var cancelPending: (() -> Unit)? = null

        fun changed() {
            if (active !== this || cancelPending != null) return
            // The first change fixes the deadline. A busy network cannot postpone it indefinitely.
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
    val changes = NetworkChanges { changed ->
        val callback = object : ConnectivityManager.NetworkCallback() {
            override fun onAvailable(network: Network) = changed()
            override fun onLost(network: Network) = changed()
            override fun onCapabilitiesChanged(network: Network, capabilities: NetworkCapabilities) = changed()
            override fun onLinkPropertiesChanged(network: Network, properties: LinkProperties) = changed()
        }
        manager.registerDefaultNetworkCallback(callback, handler)
        val unregister = { manager.unregisterNetworkCallback(callback) }
        unregister
    }
    val queue = ReprobeQueue { delay, action ->
        val task = Runnable(action)
        handler.postDelayed(task, delay)
        val cancel = { handler.removeCallbacks(task) }
        cancel
    }
    return LanNetworkMonitor(changes, queue, reprobe)
}
