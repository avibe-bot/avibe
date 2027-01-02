package bot.avibe.android.direct

import bot.avibe.android.direct.network.NetworkChange
import bot.avibe.android.direct.proxy.AppliedProxyRoute
import bot.avibe.android.direct.proxy.DirectCandidateDialer
import bot.avibe.android.direct.proxy.DuplexConnection
import bot.avibe.android.direct.proxy.SystemProxyStatus
import bot.avibe.android.direct.rendezvous.LanAddress
import bot.avibe.android.direct.rendezvous.ValidatedLanOffer
import java.io.ByteArrayInputStream
import java.io.ByteArrayOutputStream
import java.io.Closeable
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

class LanDirectControllerTest {
    private val host = "alex-app.avibe.bot"
    private val client = "a".repeat(64)
    private val server = "b".repeat(64)
    private val initialOffer = offer("boot:1")
    private val work = Tasks()
    private val main = Tasks()
    private val delays = Delays()
    private val route = FakeRoute()
    private val rendezvous = FakeRendezvous(initialOffer)
    private var launchCount = 0
    private val launches = mutableListOf<FakeLaunch>()
    private val rendezvousSessions = mutableListOf<FakeRendezvous>()
    private var connectCount = 0
    private val links = mutableListOf<FakeLink>()
    private val loads = mutableListOf<String>()
    private val handovers = mutableListOf<WorkbenchRouteReady>()
    private var document = 0
    private var now = 1_000L

    private fun offer(
        generation: String,
        endpoint: String = server,
        deadline: Long = Long.MAX_VALUE,
        clientId: String = client,
    ) = ValidatedLanOffer(
        "instance", host, clientId, endpoint, generation, 2_000_000_000, "avibe-direct/1",
        listOf(LanAddress("192.168.1.4", 443)), deadline,
    )

    private fun controller(
        eligible: Boolean = true,
        distinctSessions: Boolean = false,
        connect: (ValidatedLanOffer) -> FakeLink? = { admitted ->
            FakeLink(admitted.serverEndpointId).also(links::add)
        },
    ): LanDirectController {
        route.canInstall = eligible
        return LanDirectController(
            host,
            DirectLaunchFactory {
                launchCount++
                val endpointId = if (distinctSessions) launchCount.toString(16).padStart(64, '0') else client
                FakeLaunch(endpointId) {
                    connectCount++
                    connect(it)
                }.also(launches::add)
            },
            {
                if (distinctSessions) FakeRendezvous(offer("boot:1", clientId = it)).also(rendezvousSessions::add)
                else {
                    assertEquals(client, it)
                    rendezvous
                }
            },
            route,
            { SystemProxyStatus.ABSENT },
            DirectWork(work::add),
            DirectMain(main::add),
            DirectDelay(delays::add),
            { now },
            {
                val captured = document
                { ready: WorkbenchRouteReady -> if (captured == document) handovers.add(ready) }
            },
        ).also { it.start { loads.add("tunnel") } }
    }

    @Test fun backgroundReusesCredentialsButSignOutClosesThemAndNextLoginCreatesANewSession() {
        val controller = controller(distinctSessions = true)
        controller.foreground()
        controller.reprobe()
        work.runNext()
        main.runNext()
        val firstLaunch = launches.single()
        val firstRendezvous = rendezvousSessions.single()
        controller.background()
        assertFalse(firstLaunch.closed)
        controller.foreground()
        controller.reprobe()
        work.runNext()
        main.runNext()
        assertEquals(1, launches.size)
        assertEquals(1, rendezvousSessions.size)

        controller.authenticationEnded()
        assertTrue(firstLaunch.closed)
        assertNull(route.dialer)
        controller.foreground()
        controller.reprobe()
        work.runNext()
        main.runNext()
        assertEquals(2, launches.size)
        assertEquals(2, rendezvousSessions.size)
        assertTrue(firstLaunch.endpointId != launches.last().endpointId)
        assertTrue(firstRendezvous !== rendezvousSessions.last())
        assertTrue(route.dialer!!.open(host, 443) != null)
        controller.close()
    }

    @Test fun signOutDuringProbeClosesTheUncommittedSessionAndLateResultCannotReinstallIt() {
        val controller = controller(distinctSessions = true)
        controller.foreground()
        controller.reprobe()
        work.runNext() // The worker has created the key and link but completion is queued.
        val firstLaunch = launches.single()
        val firstLink = links.single()
        controller.authenticationEnded()
        assertTrue(firstLaunch.closed)
        controller.foreground()
        controller.reprobe()
        main.runNext()
        assertTrue(firstLink.closed)
        assertNull(route.dialer)
        work.runNext()
        main.runNext()
        assertEquals(2, launches.size)
        assertTrue(firstLaunch.endpointId != launches.last().endpointId)
        assertTrue(route.dialer!!.open(host, 443) != null)
        controller.close()
    }

    @Test fun queuedProbeFromBeforeSignOutCannotCreateCredentialsAfterSignOut() {
        val controller = controller(distinctSessions = true)
        controller.foreground()
        controller.reprobe()
        controller.authenticationEnded()
        controller.foreground()
        controller.reprobe()
        work.runNext()
        main.runNext()
        assertTrue(launches.isEmpty())
        assertTrue(rendezvousSessions.isEmpty())
        work.runNext()
        main.runNext()
        assertEquals(1, launches.size)
        assertEquals(1, rendezvousSessions.size)
        assertTrue(route.dialer!!.open(host, 443) != null)
        controller.close()
    }

    @Test fun ineligibleDeviceLoadsThroughTheAcknowledgedDefaultRouteWithoutStartingIroh() {
        val controller = controller(eligible = false)
        controller.foreground()
        controller.reprobe()

        assertTrue(loads.isEmpty())
        assertEquals(listOf<String?>(null), route.openedHosts)
        route.complete()
        assertEquals(listOf("tunnel"), loads)
        assertEquals(0, launchCount)
        assertTrue(work.isEmpty())
    }

    @Test fun validatedPathGatesTheFirstLoadOnTheProxyCallback() {
        val controller = controller()
        controller.foreground()
        controller.reprobe()
        work.runNext()
        main.runNext()

        assertTrue(loads.isEmpty())
        assertEquals(1, links.single().opens)
        assertEquals(host, route.hostname)
        route.complete()
        assertTrue(handovers.isEmpty())
        assertEquals(listOf("tunnel"), loads)

        val stream = route.dialer!!.open(host, 443)
        assertTrue(stream != null)
        assertEquals(2, links.single().opens)
        stream!!.close()
        controller.close()
    }

    @Test fun failedProbeFallsBackAndAChangedNetworkCanRecover() {
        var fail = true
        val controller = controller(connect = { admitted ->
            if (fail) null else FakeLink(admitted.serverEndpointId).also(links::add)
        })
        controller.foreground()
        controller.reprobe()
        work.runNext()
        main.runNext()
        assertTrue(loads.isEmpty())
        assertNull(route.dialer)
        route.complete()
        assertEquals(listOf("tunnel"), loads)

        fail = false
        controller.reprobe()
        work.runNext()
        main.runNext()
        assertTrue(route.dialer != null)
        assertEquals(listOf("tunnel"), loads)
    }

    @Test fun initialDeadlineLoadsTheTunnelButAllowsLateDirectActivation() {
        val controller = controller()
        controller.foreground()
        controller.reprobe()
        delays.runNext()
        assertTrue(loads.isEmpty())
        route.complete()
        assertEquals(listOf("tunnel"), loads)

        work.runNext()
        main.runNext()
        assertTrue(route.dialer != null)
        assertTrue(handovers.isEmpty())
        route.complete()
        assertTrue(handovers.single().direct)
        assertEquals(listOf("tunnel"), loads)
    }

    @Test fun fallbackWhileProxySetIsPendingWaitsForTheDefaultRouteAcknowledgement() {
        val controller = controller()
        controller.foreground()
        controller.reprobe()
        work.runNext()
        main.runNext()
        assertEquals(listOf<String?>(host), route.openedHosts)

        route.canInstall = false
        controller.reprobe()
        assertEquals(listOf(host, null), route.openedHosts)
        assertTrue(loads.isEmpty())

        route.complete()
        assertEquals(listOf("tunnel"), loads)
        assertTrue(links.single().closed)
    }

    @Test fun foregroundInitialKeepsThePublicStreamUntilTheCurrentOverrideIsConfirmed() {
        var directAvailable = false
        val controller = controller(connect = { offer ->
            if (directAvailable) FakeLink(offer.serverEndpointId).also(links::add) else null
        })
        controller.foreground()
        controller.reprobe(NetworkChange.INITIAL)
        work.runNext()
        main.runNext()
        route.complete()
        controller.background()
        controller.foreground()
        controller.reprobe(NetworkChange.INITIAL)
        work.runNext()
        main.runNext()
        route.complete()
        assertTrue(handovers.isEmpty())

        directAvailable = true
        delays.runLast()
        work.runNext()
        main.runNext()
        assertTrue(handovers.isEmpty())
        route.complete()
        assertTrue(handovers.single().direct)
        assertTrue(handovers.single().isCurrent())
        assertEquals(listOf("tunnel"), loads)

        controller.reprobe(NetworkChange.INITIAL)
        work.runNext()
        main.runNext()
        assertEquals(1, handovers.size)
        delays.runLast()
        work.runNext()
        main.runNext()
        assertEquals(1, handovers.size)
    }

    @Test fun lateDirectUpgradeReachesTheDocumentThatReplacedThePublicPageDuringRetry() {
        var directAvailable = false
        val controller = controller(connect = { offer ->
            if (directAvailable) FakeLink(offer.serverEndpointId).also(links::add) else null
        })
        controller.foreground()
        controller.reprobe(NetworkChange.INITIAL)
        work.runNext()
        main.runNext()
        route.complete()

        controller.reprobe(NetworkChange.HANDOVER)
        work.runNext()
        main.runNext()
        assertTrue(handovers.isEmpty())
        document++
        directAvailable = true
        delays.runLast()
        work.runNext()
        main.runNext()
        assertTrue(handovers.isEmpty())
        route.complete()
        assertTrue(handovers.single().direct)
        assertTrue(handovers.single().isCurrent())
        assertEquals(listOf("tunnel"), loads)
    }

    @Test fun committedHandoverWaitsForTheCurrentProxyAndNotifiesOnce() {
        var directAvailable = false
        val controller = controller(connect = { offer ->
            if (directAvailable) FakeLink(offer.serverEndpointId).also(links::add) else null
        })
        controller.foreground()
        controller.reprobe(NetworkChange.INITIAL)
        work.runNext()
        main.runNext()
        route.complete()
        directAvailable = true
        controller.reprobe(NetworkChange.HANDOVER)
        work.runNext()
        main.runNext()

        assertEquals(listOf(null, host), route.openedHosts)
        assertTrue(handovers.isEmpty())
        val acknowledge = route.acknowledge(asOverride = true)
        // A newer observation invalidates the completed probe but can reuse its pending override.
        controller.reprobe(NetworkChange.DESCRIPTION)
        acknowledge()
        assertTrue(handovers.isEmpty())
        work.runNext()
        main.runNext()
        acknowledge()
        assertTrue(handovers.single().direct)
        assertEquals(listOf("tunnel"), loads)

        delays.runLast()
        work.runNext()
        main.runNext()
        assertEquals(1, handovers.size)
        assertEquals(listOf(null, host), route.openedHosts)
    }

    @Test fun fallbackNavigationDeadlineDoesNotAcknowledgeTheDefaultRoute() {
        val controller = controller()
        controller.foreground()
        controller.reprobe(NetworkChange.INITIAL)
        work.runNext()
        main.runNext()
        route.complete()

        route.canInstall = false
        controller.reprobe(NetworkChange.HANDOVER)
        assertEquals(listOf(host, null), route.openedHosts)
        route.loadWithoutAcknowledging()
        assertTrue(handovers.isEmpty())
        route.complete()
        assertFalse(handovers.single().direct)
        assertTrue(handovers.single().isCurrent())
        assertEquals(listOf("tunnel"), loads)
        controller.background()
        assertFalse(handovers.single().isCurrent())
    }

    @Test fun publicStreamStaysQuietThroughFailuresAndUpgradesOnlyAfterTheLateOverrideAck() {
        var directAvailable = false
        val controller = controller(connect = { offer ->
            if (directAvailable) FakeLink(offer.serverEndpointId).also(links::add) else null
        })
        controller.foreground()
        controller.reprobe(NetworkChange.INITIAL)
        work.runNext()
        main.runNext()
        route.complete()
        controller.reprobe(NetworkChange.HANDOVER)
        work.runNext()
        main.runNext()
        assertTrue(handovers.isEmpty())

        delays.runLast()
        work.runNext()
        main.runNext()
        assertTrue(handovers.isEmpty())

        directAvailable = true
        delays.runLast()
        work.runNext()
        main.runNext()
        assertEquals(listOf(null, host), route.openedHosts)
        assertTrue(handovers.isEmpty())
        route.complete()
        assertTrue(handovers.single().direct)
    }

    @Test fun confirmedOverrideFallsBackOnceAndUpgradesInTheSameHandover() {
        var directAvailable = true
        val controller = controller(connect = { offer ->
            if (directAvailable) FakeLink(offer.serverEndpointId).also(links::add) else null
        })
        controller.foreground()
        controller.reprobe(NetworkChange.INITIAL)
        work.runNext()
        main.runNext()
        route.complete()

        directAvailable = false
        controller.reprobe(NetworkChange.HANDOVER)
        work.runNext()
        main.runNext()
        val fallback = handovers.single()
        assertFalse(fallback.direct)
        assertTrue(fallback.isCurrent())
        delays.runLast()
        work.runNext()
        main.runNext()
        assertEquals(listOf(false), handovers.map { it.direct })

        directAvailable = true
        delays.runLast()
        work.runNext()
        main.runNext()
        assertEquals(listOf(false, true), handovers.map { it.direct })
        assertTrue(handovers.last().generation > fallback.generation)
        assertFalse(fallback.isCurrent())
        assertTrue(handovers.last().isCurrent())
        assertEquals(listOf(host), route.openedHosts)

        delays.runLast()
        work.runNext()
        main.runNext()
        assertEquals(listOf(false, true), handovers.map { it.direct })
        assertEquals(listOf("tunnel"), loads)
    }

    @Test fun pausedOrRetiredHandoverNeverNotifiesFromAnEarlierAcknowledgement() {
        val controller = controller()
        controller.foreground()
        controller.reprobe(NetworkChange.HANDOVER)
        work.runNext()
        main.runNext()
        val obsolete = route.acknowledge(asOverride = true)
        controller.authenticationEnded()
        controller.foreground()
        controller.reprobe(NetworkChange.INITIAL)
        work.runNext()
        main.runNext()
        obsolete()
        route.complete()
        assertEquals(listOf("tunnel"), loads)
        assertTrue(handovers.isEmpty())
    }

    @Test fun networkChangeFencesTheOldResultAndRunsOneReplacementProbe() {
        val controller = controller()
        controller.foreground()
        controller.reprobe()
        controller.reprobe()
        assertEquals(1, work.size)
        work.runNext()
        main.runNext()
        assertTrue(links.first().closed)
        assertNull(route.dialer)
        assertEquals(1, work.size)
        rendezvous.enqueue(offer("boot:2"))
        work.runNext()
        main.runNext()
        assertEquals(2, links.size)
        assertFalse(links.last().closed)
        assertTrue(route.dialer != null)
    }

    @Test fun networkChangePreservesActiveStreamsWhileProbingAReplacement() {
        val controller = controller()
        controller.foreground()
        controller.reprobe()
        work.runNext()
        main.runNext()
        val first = links.single()
        val existing = route.dialer!!.open(host, 443)!!

        controller.reprobe()
        assertFalse(first.closed)
        assertNull(route.dialer!!.open(host, 443))
        assertEquals(1, work.size)

        rendezvous.enqueue(offer("boot:2"))
        work.runNext()
        main.runNext()
        assertEquals(2, links.size)
        assertFalse(first.closed)
        assertFalse(links.last().closed)
        assertTrue(route.dialer != null)

        existing.close()
        assertTrue(first.closed)
    }

    @Test fun realHandoverClosesCurrentAndDrainingLinksBeforeProbingButKeepsTheFallbackRoute() {
        val controller = controller()
        controller.foreground()
        controller.reprobe(NetworkChange.INITIAL)
        work.runNext()
        main.runNext()
        route.complete()
        val first = links.single()
        val oldStream = route.dialer!!.open(host, 443)!!
        val oldConnection = first.lastConnection!!

        controller.reprobe(NetworkChange.DESCRIPTION)
        work.runNext()
        main.runNext()
        val replacement = links.last()
        val currentStream = route.dialer!!.open(host, 443)!!
        val currentConnection = replacement.lastConnection!!
        assertFalse(oldConnection.closed)
        assertFalse(currentConnection.closed)

        controller.reprobe(NetworkChange.HANDOVER)
        assertTrue(first.closed)
        assertTrue(replacement.closed)
        assertTrue(oldConnection.closed)
        assertTrue(currentConnection.closed)
        assertFalse(route.closed)
        assertNull(route.dialer!!.open(host, 443))
        assertEquals(listOf(host), route.openedHosts)
        assertTrue(handovers.isEmpty())

        work.runNext()
        main.runNext()
        assertEquals(1, handovers.size)
        assertTrue(route.dialer!!.open(host, 443) != null)
        assertEquals(3, links.size)
        assertEquals(listOf(host), route.openedHosts)
        oldStream.close()
        currentStream.close()
        controller.close()
    }

    @Test fun backgroundRetiresTheRouteAndEveryActiveTunnelImmediately() {
        val controller = controller()
        controller.foreground()
        controller.reprobe()
        work.runNext()
        main.runNext()
        val active = links.single()
        route.dialer!!.open(host, 443)
        val stream = active.lastConnection

        controller.background()

        assertTrue(route.closed)
        assertTrue(active.closed)
        assertTrue(stream!!.closed)
        assertNull(route.dialer)
    }

    @Test fun sameGenerationRefreshUsesTheFreshOfferWithoutReplacingTheRouteOrLink() {
        val controller = controller()
        controller.foreground()
        controller.reprobe()
        work.runNext()
        main.runNext()
        route.complete()
        val first = links.single()
        val tunnel = route.dialer!!.open(host, 443)!!
        rendezvous.enqueue(offer("boot:1", deadline = Long.MAX_VALUE - 1))

        delays.runLast()
        work.runNext()
        main.runNext()

        assertEquals(1, connectCount)
        assertEquals(1, route.openedHosts.size)
        assertFalse(first.closed)
        assertTrue(route.dialer!!.open(host, 443) != null)
        tunnel.close()
        assertFalse(first.closed)
    }

    @Test fun failedSameGenerationRefreshStopsNewDirectDialsButLetsAnExistingTunnelDrain() {
        val controller = controller(connect = { admitted ->
            if (connectCount > 1) null else FakeLink(admitted.serverEndpointId).also(links::add)
        })
        controller.foreground()
        controller.reprobe()
        work.runNext()
        main.runNext()
        val first = links.single()
        val existing = route.dialer!!.open(host, 443)!!
        first.failNextOpen = true
        rendezvous.enqueue(offer("boot:1", deadline = Long.MAX_VALUE - 1))

        delays.runLast()
        work.runNext()
        main.runNext()

        assertFalse(first.closed)
        assertNull(route.dialer!!.open(host, 443))
        assertEquals(1, route.openedHosts.size)
        assertTrue(delays.activeCount > 0)

        existing.close()
        assertTrue(first.closed)
    }

    @Test fun aFailedDirectDialIsRetiredBeforeTheNextConnectionAndSchedulesRecovery() {
        val controller = controller()
        controller.foreground()
        controller.reprobe()
        work.runNext()
        main.runNext()
        val first = links.single()
        first.failNextOpen = true

        assertNull(route.dialer!!.open(host, 443))
        main.runNext()
        assertNull(route.dialer!!.open(host, 443))
        assertTrue(first.closed)
        assertTrue(delays.activeCount > 0)
    }

    @Test fun becomingIneligibleDuringRefreshRetiresTheProcessWideRoute() {
        val controller = controller()
        controller.foreground()
        controller.reprobe()
        work.runNext()
        main.runNext()
        route.complete()
        val first = links.single()
        rendezvous.enqueue(offer("boot:1", deadline = Long.MAX_VALUE - 1))

        delays.runLast()
        work.runNext()
        route.canInstall = false
        main.runNext()

        assertTrue(first.closed)
        assertTrue(route.closed)
        assertNull(route.dialer)
    }

    @Test fun newGenerationSwapsNewStreamsButLetsAnExistingTunnelDrain() {
        val controller = controller()
        controller.foreground()
        controller.reprobe()
        work.runNext()
        main.runNext()
        val first = links.single()
        val existing = route.dialer!!.open(host, 443)!!
        rendezvous.enqueue(offer("boot:2"))

        delays.runLast()
        work.runNext()
        main.runNext()

        assertEquals(2, links.size)
        val second = links.last()
        assertFalse(first.closed)
        assertFalse(second.closed)
        assertEquals(1, route.openedHosts.size)
        route.dialer!!.open(host, 443)!!.close()
        assertTrue(second.opens >= 2)

        existing.close()
        assertTrue(first.closed)
    }

    @Test fun aTwentySecondLeaseRefreshesAfterSixteenSeconds() {
        val short = offer("short", deadline = now + 20_000)
        rendezvous.replacePending(short)
        val controller = controller()
        controller.foreground()
        controller.reprobe()
        work.runNext()
        main.runNext()

        assertEquals(16_000L, delays.lastDelay)
    }

    private class Tasks {
        private val tasks = ArrayDeque<() -> Unit>()
        val size get() = tasks.size
        fun add(task: () -> Unit) = tasks.addLast(task)
        fun runNext() = tasks.removeFirst().invoke()
        fun isEmpty() = tasks.isEmpty()
    }

    private class Delays {
        private data class Pending(val delay: Long, val task: () -> Unit, var active: Boolean = true)
        private val pending = ArrayDeque<Pending>()
        val activeCount get() = pending.count(Pending::active)
        val lastDelay get() = pending.last().delay
        fun add(delay: Long, task: () -> Unit): Closeable {
            val item = Pending(delay, task)
            pending.addLast(item)
            return Closeable { item.active = false }
        }
        fun runNext() {
            val item = pending.removeFirst()
            if (item.active) item.task()
        }
        fun runLast() {
            val item = pending.removeLast()
            if (item.active) item.task()
        }
    }

    private class FakeRendezvous(initial: ValidatedLanOffer) : DirectRendezvous {
        private val offers = ArrayDeque<ValidatedLanOffer>().apply { add(initial) }
        private var current: ValidatedLanOffer? = null
        var accepted = true

        fun enqueue(offer: ValidatedLanOffer) {
            offers.addLast(offer)
        }

        fun replacePending(offer: ValidatedLanOffer) {
            offers.clear()
            offers.addLast(offer)
        }

        override fun fetch(): ValidatedLanOffer? {
            val next = if (offers.isEmpty()) current else offers.removeFirst()
            current = next
            return next
        }

        override fun acceptsPeer(offer: ValidatedLanOffer, remoteEndpointId: String) =
            accepted && offer === current && remoteEndpointId == offer.serverEndpointId
    }

    private class FakeLaunch(
        override val endpointId: String,
        private val connect: (ValidatedLanOffer) -> FakeLink?,
    ) : DirectLaunch {
        var closed = false
        override fun connect(offer: ValidatedLanOffer) = connect.invoke(offer)
        override fun close() {
            closed = true
        }
    }

    private class FakeLink(override val remoteEndpointId: String) : DirectLink {
        var opens = 0
        var failNextOpen = false
        var closed = false
        private val connections = mutableListOf<FakeConnection>()
        val lastConnection get() = connections.lastOrNull()
        override fun open(host: String, port: Int): DuplexConnection? {
            if (closed) return null
            opens++
            if (failNextOpen) {
                failNextOpen = false
                return null
            }
            return FakeConnection().also(connections::add)
        }
        override fun close() {
            if (closed) return
            closed = true
            connections.forEach(FakeConnection::close)
        }
    }

    private class FakeConnection : DuplexConnection {
        var closed = false
        override val input = ByteArrayInputStream(byteArrayOf())
        override val output = ByteArrayOutputStream()
        override fun shutdownOutput() = Unit
        override fun close() {
            closed = true
        }
    }

    private class FakeRoute : DirectRouteInstaller {
        private class Request(
            val host: String?,
            val dialer: DirectCandidateDialer?,
            var load: (() -> Unit)?,
            val applied: (AppliedProxyRoute) -> Unit,
        )

        var canInstall = true
        val openedHosts = mutableListOf<String?>()
        private var desired: Request? = null
        val hostname get() = desired?.host
        val dialer get() = desired?.dialer
        var closed = false

        override fun eligible(systemProxy: () -> SystemProxyStatus) =
            canInstall && systemProxy() == SystemProxyStatus.ABSENT

        override fun open(
            hostname: String,
            dialer: DirectCandidateDialer,
            systemProxy: () -> SystemProxyStatus,
            applied: (AppliedProxyRoute) -> Unit,
            load: () -> Unit,
        ) = install(hostname, dialer, applied, load)

        override fun openDefault(
            systemProxy: () -> SystemProxyStatus,
            applied: (AppliedProxyRoute) -> Unit,
            load: () -> Unit,
        ) = install(null, null, applied, load)

        fun complete() = acknowledge(asOverride = desired?.host != null).invoke()

        fun acknowledge(asOverride: Boolean): () -> Unit {
            val request = checkNotNull(desired)
            return {
                loadWithoutAcknowledging(request)
                request.applied(if (asOverride) AppliedProxyRoute.OVERRIDE else AppliedProxyRoute.DEFAULT)
            }
        }

        fun loadWithoutAcknowledging() = loadWithoutAcknowledging(checkNotNull(desired))

        private fun loadWithoutAcknowledging(request: Request) {
            val load = request.load ?: return
            request.load = null
            load()
        }

        private fun install(
            host: String?,
            dialer: DirectCandidateDialer?,
            applied: (AppliedProxyRoute) -> Unit,
            load: () -> Unit,
        ): Closeable {
            val request = Request(host, dialer, load, applied)
            desired?.load = null
            desired = request
            openedHosts.add(host)
            closed = false
            return Closeable {
                if (desired === request) {
                    desired = null
                    closed = true
                }
            }
        }
    }
}
