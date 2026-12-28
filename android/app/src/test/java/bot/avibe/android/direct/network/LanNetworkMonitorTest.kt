package bot.avibe.android.direct.network

import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Test

class LanNetworkMonitorTest {
    private var callback: (() -> Unit)? = null
    private var pending: (() -> Unit)? = null
    private var now = 0L
    private var due = 0L
    private val probes = mutableListOf<Long>()
    private val monitor = LanNetworkMonitor(
        NetworkChanges { changed ->
            check(callback == null)
            callback = changed
            val unregister = { callback = null }
            unregister
        },
        ReprobeQueue { delay, action ->
            check(pending == null)
            due = now + delay
            pending = action
            val cancel = { pending = null }
            cancel
        },
    ) { probes.add(now) }

    private fun advance(millis: Long) {
        now += millis
        if (now >= due) {
            val task = pending
            pending = null
            task?.invoke()
        }
    }

    @Test fun sustainedChangesCoalesceWithoutStarvingTheReprobe() {
        monitor.foreground()
        monitor.foreground()
        repeat(10) {
            callback!!()
            advance(50)
        }
        assertEquals(listOf(0L, 250L, 500L), probes)
        assertNull(pending)
    }

    @Test fun backgroundUnregistersAndCancelsEvenAcrossAQuickRestart() {
        monitor.background()
        monitor.foreground()
        val oldCallback = callback!!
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
        callback!!()
        advance(250)
        assertEquals(listOf(0L, 0L, 250L), probes)
        monitor.background()
        assertNull(callback)
    }

    @Test fun failedRegistrationLeavesTheMonitorRestartable() {
        var attempts = 0
        val retry = LanNetworkMonitor(NetworkChanges {
            if (++attempts == 1) throw SecurityException()
            val unregister = {}
            unregister
        }, ReprobeQueue { _, _ -> error("Unexpected scheduling") }) { probes.add(now) }
        org.junit.Assert.assertThrows(SecurityException::class.java) { retry.foreground() }
        retry.foreground()
        assertEquals(listOf(0L), probes)
        retry.background()
    }
}
