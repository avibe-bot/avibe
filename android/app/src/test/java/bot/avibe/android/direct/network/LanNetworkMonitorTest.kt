package bot.avibe.android.direct.network

import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Test

class LanNetworkMonitorTest {
    private var callback: (() -> Unit)? = null
    private var pending: (() -> Unit)? = null
    private var now = 0L
    private var due = 0L
    private var identity = identity("wifi-1")
    private val probes = mutableListOf<Long>()
    private val events = mutableListOf<NetworkChange>()
    private val changes = object : NetworkChanges {
        override fun current() = identity
        override fun register(changed: () -> Unit): () -> Unit {
            check(callback == null)
            callback = changed
            return { callback = null }
        }
    }
    private val monitor = LanNetworkMonitor(
        changes,
        ReprobeQueue { delay, action ->
            check(pending == null)
            due = now + delay
            pending = action
            { pending = null }
        },
    ) {
        probes.add(now)
        events.add(it)
    }

    private fun advance(millis: Long) {
        now += millis
        if (now >= due) {
            val task = pending
            pending = null
            task?.invoke()
        }
    }

    @Test fun initialCallbackBurstWithTheSameIdentityDoesNotReplaceTheFirstProbe() {
        monitor.foreground()
        repeat(4) { callback!!() }
        advance(250)

        assertEquals(listOf(0L), probes)
        assertEquals(listOf(NetworkChange.INITIAL), events)
        assertNull(pending)
    }

    @Test fun meaningfulChangesCoalesceWithoutStarvingTheReprobe() {
        monitor.foreground()
        repeat(10) {
            identity = identity("wifi-${it + 2}")
            callback!!()
            advance(50)
        }
        assertEquals(listOf(0L, 250L, 500L), probes)
        assertEquals(listOf(NetworkChange.INITIAL, NetworkChange.HANDOVER, NetworkChange.HANDOVER), events)
        assertNull(pending)
    }

    @Test fun signalOnlyCallbacksAreIgnoredButProxyAndRouteChangesAreNot() {
        monitor.foreground()
        callback!!()
        assertNull(pending)

        identity = identity("wifi-1", internet = false, validated = false)
        callback!!()
        assertNull(pending)

        identity = identity("wifi-1", proxy = "proxy.example|8080")
        callback!!()
        advance(250)
        identity = identity("wifi-1", routes = listOf("192.168.1.0/24"))
        callback!!()
        advance(250)

        assertEquals(listOf(0L, 250L, 500L), probes)
        assertEquals(listOf(NetworkChange.INITIAL, NetworkChange.DESCRIPTION, NetworkChange.DESCRIPTION), events)
    }

    @Test fun wifiToCellularAndBackEachReportOneHandover() {
        monitor.foreground()
        identity = identity("cellular", transports = setOf(0))
        repeat(4) { callback!!() }
        advance(250)
        identity = identity("wifi-2")
        repeat(4) { callback!!() }
        advance(250)
        assertEquals(listOf(NetworkChange.INITIAL, NetworkChange.HANDOVER, NetworkChange.HANDOVER), events)
        assertEquals(listOf(0L, 250L, 500L), probes)
    }

    @Test fun addressChangesDrainButATransportSwitchOnTheSameNetworkIsAHandover() {
        monitor.foreground()
        identity = identity("wifi-1", addresses = listOf("192.168.1.3/24"))
        callback!!()
        advance(250)
        // An unavailable capabilities snapshot is not proof of a transport switch.
        identity = identity.copy(transports = emptySet())
        callback!!()
        assertNull(pending)
        identity = identity.copy(transports = setOf(0))
        callback!!()
        advance(250)
        assertEquals(listOf(NetworkChange.INITIAL, NetworkChange.DESCRIPTION, NetworkChange.HANDOVER), events)
    }

    @Test fun aHandoverSurvivesCoalescedDescriptionChangesAndAReturnToTheOldNetwork() {
        monitor.foreground()
        identity = identity("wifi-1", routes = listOf("192.168.1.0/24"))
        callback!!()
        advance(50)
        identity = identity("cellular", transports = setOf(0))
        callback!!()
        advance(50)
        identity = identity("wifi-1")
        callback!!()
        advance(150)
        assertEquals(listOf(NetworkChange.INITIAL, NetworkChange.HANDOVER), events)
        assertEquals(listOf(0L, 250L), probes)
        assertNull(pending)
    }

    @Test fun backgroundUnregistersAndCancelsEvenAcrossAQuickRestart() {
        monitor.background()
        monitor.foreground()
        val oldCallback = callback!!
        identity = identity("wifi-2")
        oldCallback()
        val oldTask = pending!!
        monitor.background()
        monitor.background()
        assertNull(callback)
        assertNull(pending)
        monitor.foreground()
        oldCallback()
        oldTask()
        assertNull(pending)
        identity = identity("wifi-3")
        callback!!()
        advance(250)
        assertEquals(listOf(0L, 0L, 250L), probes)
        monitor.background()
        assertNull(callback)
    }

    @Test fun failedSnapshotLeavesTheMonitorRestartable() {
        var attempts = 0
        val retry = LanNetworkMonitor(object : NetworkChanges {
            override fun current(): NetworkIdentity {
                if (++attempts == 1) throw SecurityException()
                return identity("wifi")
            }

            override fun register(changed: () -> Unit): () -> Unit = {}
        }, ReprobeQueue { _, _ -> error("Unexpected scheduling") }) { probes.add(now) }
        org.junit.Assert.assertThrows(SecurityException::class.java) { retry.foreground() }
        retry.foreground()
        assertEquals(listOf(0L), probes)
        retry.background()
    }

    private fun identity(
        network: String,
        proxy: String? = null,
        routes: List<String> = listOf("0.0.0.0/0"),
        internet: Boolean = true,
        validated: Boolean = true,
        addresses: List<String> = listOf("192.168.1.2/24"),
        transports: Set<Int> = setOf(1),
    ) = NetworkIdentity(
        network,
        addresses,
        routes,
        proxy,
        transports,
        internet,
        validated,
    )
}
