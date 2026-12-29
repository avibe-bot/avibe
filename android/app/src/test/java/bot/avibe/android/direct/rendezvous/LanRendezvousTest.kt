package bot.avibe.android.direct.rendezvous

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertThrows
import org.junit.Assert.assertTrue
import org.junit.Test
import java.io.IOException

class LanRendezvousTest {
    private val client = "a".repeat(64)
    private val server = "b".repeat(64)
    private val host = "alex-app.avibe.bot"
    private val cookie = "__Host-vibe_remote_session=session.sig; vibe_csrf_token=token"
    private val ready = RendezvousAnswer(
        version = 1, status = "ready", instanceId = "inst_123", hostname = host,
        generation = "5f1c9a0b2d3e4f60:3", issuedAt = 1_800_000_000, expiresAt = 1_800_000_300,
        alpn = "avibe-direct/1", serverEndpointId = server,
        addresses = listOf(Candidate("lan", "192.168.1.4:1234")),
        clientEndpointId = client, admittedUntil = 1_800_000_300,
    )
    private var now = 1_000L
    private var answer = ready
    private var credentials: String? = cookie
    private var cookieUrl: String? = null
    private var request: RendezvousRequest? = null
    private var post: () -> RendezvousAnswer? = { answer }
    private fun rendezvous(hostname: String = host, id: String = client) = LanRendezvous(
        "inst_123", hostname, id, RendezvousHttp { request = it; post() },
        InstanceCookies { cookieUrl = it; credentials }, { now },
    )

    @Test fun onlyCanonicalManagedHostsAreEligibleBeforeNativeSetup() {
        assertTrue(isManagedInstanceHost(host))
        for (bad in listOf(
            "avibe.bot", "app.avibe.bot", "alex-app.avibe.bot.evil", "alex-app.avibe.bot:443",
            "Alex-app.avibe.bot", "-app.avibe.bot",
        )) {
            assertFalse(bad, isManagedInstanceHost(bad))
        }
    }

    @Test fun postUsesOnlyTheSelectedOriginAndItsSession() {
        credentials = "other=ignored; $cookie"
        val offer = rendezvous().fetch()!!
        val sent = request!!
        assertEquals("https://alex-app.avibe.bot/api/direct/rendezvous", sent.url)
        assertEquals(sent.url, cookieUrl)
        assertEquals("https://alex-app.avibe.bot", sent.headers["Origin"])
        assertEquals(cookie, sent.headers["Cookie"])
        assertEquals("token", sent.headers["X-Vibe-CSRF-Token"])
        assertEquals("no-store", sent.headers["Cache-Control"])
        assertEquals("application/json", sent.headers["Content-Type"])
        assertEquals("""{"version":1,"client_endpoint_id":"$client"}""", sent.body)
        assertEquals(ready.generation, offer.generation)
        assertEquals(1_800_000_300L, offer.expiresAtEpochSeconds)
        assertEquals(301_000L, offer.deadlineElapsedMillis)
    }

    @Test fun invalidTargetsAndMissingOrAmbiguousCredentialsNeverSend() {
        for (bad in listOf("$host:443", "$host/path", "$host.evil", "user@$host", "avibe.bot", host.uppercase())) {
            assertThrows(IllegalArgumentException::class.java) { rendezvous(bad) }
        }
        assertThrows(IllegalArgumentException::class.java) { rendezvous(id = client.uppercase()) }
        for (bad in listOf(null, "vibe_csrf_token=token", "__Host-vibe_remote_session=abc", "$cookie; vibe_csrf_token=other", "$cookie\r\n")) {
            credentials = bad
            assertNull(rendezvous().fetch())
        }
        assertNull(request)
        assertEquals("https://$host/api/direct/rendezvous", cookieUrl)
    }

    @Test fun onlyReadyAnswersBoundToTheSelectionAndLaunchCanBeUsed() {
        val invalid = listOf(
            ready.copy(version = 2), ready.copy(version = null), ready.copy(status = "unavailable"),
            ready.copy(instanceId = "inst_124"), ready.copy(hostname = host.uppercase()),
            ready.copy(clientEndpointId = server), ready.copy(alpn = "avibe-direct/2"),
            ready.copy(serverEndpointId = client), ready.copy(serverEndpointId = server.uppercase()),
            ready.copy(serverEndpointId = server.dropLast(1)), ready.copy(serverEndpointId = "g".repeat(64)),
            ready.copy(generation = ""), ready.copy(generation = "a".repeat(129)),
            ready.copy(issuedAt = -1), ready.copy(expiresAt = ready.issuedAt),
            ready.copy(admittedUntil = ready.issuedAt), ready.copy(expiresAt = null),
            ready.copy(admittedUntil = null), ready.copy(addresses = emptyList()),
            ready.copy(addresses = null), ready.copy(addresses = List(9) { ready.addresses!!.first() }),
        )
        for (bad in invalid) {
            answer = bad
            assertNull(rendezvous().fetch())
        }
        post = { throw IOException() }
        assertNull(rendezvous().fetch())
    }

    @Test fun leaseStartsAtSendAndEndsAtTheEarliestDeadline() {
        for (wire in listOf(ready.copy(expiresAt = 1_800_000_001), ready.copy(admittedUntil = 1_800_000_001))) {
            now = 1000L
            val session = rendezvous()
            post = { now += 999; wire }
            val offer = session.fetch()!!
            assertTrue(session.acceptsPeer(offer, server))
            now++
            assertFalse(session.acceptsPeer(offer, server))
            post = { now += 1000; wire }
            assertNull(session.fetch())
        }
        post = { now += 300_000; ready.copy(expiresAt = Long.MAX_VALUE, admittedUntil = Long.MAX_VALUE) }
        assertNull(rendezvous().fetch())
    }

    @Test fun handshakeRequiresExactIdentityAndCurrentOffer() {
        val session = rendezvous()
        val first = session.fetch()!!
        assertTrue(session.acceptsPeer(first, server))
        for (wrong in listOf(client, server.uppercase(), "$server ", server.dropLast(1))) {
            assertFalse(session.acceptsPeer(first, wrong))
        }
        now += 1000
        val renewed = session.fetch()!!
        assertEquals(first.generation, renewed.generation)
        assertTrue(session.acceptsPeer(renewed, server))
        answer = ready.copy(serverEndpointId = "c".repeat(64))
        assertNull(session.fetch())
        answer = answer.copy(generation = "new-boot:1")
        val next = session.fetch()!!
        assertFalse(session.acceptsPeer(renewed, server))
        assertTrue(session.acceptsPeer(next, "c".repeat(64)))
        answer = ready
        assertNull(session.fetch())
    }

    @Test fun withdrawalRetiresTheGenerationUntilAReplacementArrives() {
        val session = rendezvous()
        val first = session.fetch()!!
        answer = ready.copy(status = "unavailable", hostname = "other-app.avibe.bot")
        assertNull(session.fetch())
        assertTrue(session.acceptsPeer(first, server))
        answer = ready.copy(status = "unavailable", generation = null)
        assertNull(session.fetch())
        assertFalse(session.acceptsPeer(first, server))
        answer = ready
        assertNull(session.fetch())
        answer = ready.copy(generation = "new-boot:1")
        assertTrue(session.acceptsPeer(session.fetch()!!, server))
    }

    @Test fun aNewGenerationWithoutLanAddressesRetiresThePreviousRoute() {
        val session = rendezvous()
        val first = session.fetch()!!
        answer = ready.copy(generation = "next", addresses = listOf(Candidate("ipv6", "[2606:4700::1]:443")))
        assertNull(session.fetch())
        assertFalse(session.acceptsPeer(first, server))
        answer = ready.copy(generation = "next")
        assertNull(session.fetch())
        answer = ready
        assertNull(session.fetch())
    }

    @Test fun lateResponseCannotReplaceANewerAnswer() {
        val session = rendezvous()
        post = {
            post = { ready.copy(generation = "new:1") }
            assertEquals("new:1", session.fetch()!!.generation)
            ready
        }
        assertNull(session.fetch())
    }

    @Test fun candidatesAreCanonicalUniqueOrderedAndImmutable() {
        val candidates = mutableListOf(
            Candidate("lan", "[FD00::1]:65535"), Candidate("lan", "[fd00:0:0:0:0:0:0:1]:65535"),
            Candidate("lan", "10.0.0.1:1"), Candidate("lan", "10.0.0.1:1"),
            Candidate("ipv6", "[2606:4700::1]:443"), Candidate("unknown", "10.0.0.1:2"),
            Candidate("lan", "[fc00::1]:80"), Candidate("lan", "172.31.0.1:80"),
        )
        answer = ready.copy(addresses = candidates)
        val offer = rendezvous().fetch()!!
        candidates.reverse()
        assertEquals(offer.addresses, rendezvous().fetch()!!.addresses)
        candidates.clear()
        assertEquals(listOf(
            LanAddress("10.0.0.1", 1), LanAddress("172.31.0.1", 80),
            LanAddress("fc00:0:0:0:0:0:0:1", 80), LanAddress("fd00:0:0:0:0:0:0:1", 65535),
        ), offer.addresses)
        assertThrows(UnsupportedOperationException::class.java) { (offer.addresses as MutableList).clear() }
    }

    @Test fun noUnsafeOrAmbiguousSocketCanMakeAnOfferDialable() {
        val unsafe = listOf(
            "0.0.0.0", "127.0.0.1", "169.254.1.1", "100.64.0.1", "192.0.2.1", "198.18.0.1",
            "198.51.100.1", "203.0.113.1", "224.0.0.1", "255.255.255.255", "8.8.8.8", "172.15.0.1",
            "172.32.0.1", "192.169.0.1", "[::]", "[::1]", "[fe80::1]", "[ff02::1]", "[2001:db8::1]",
            "[2606:4700::1]", "[::ffff:192.168.0.1]", "[64:ff9b::1]", "[fd00::1%wlan0]", "[fd00:::1]",
            "[fd00::1%25en0]", "[fd00::1::2]", "[fd00:1:2:3:4:5:6::7]", "[fd00:1:2:3:4:5:6]",
            "fd00::1", "10.1", "10.0.00.1", "10.0.0.256", "10.0.0.1 ", "localhost",
        ).map { "$it:443" } + listOf("0", "65536", "-1", "01", "+1", "", "1:2").map { "10.0.0.1:$it" }
        for (socket in unsafe) {
            answer = ready.copy(addresses = listOf(Candidate("lan", socket)))
            assertNull(socket, rendezvous().fetch())
        }
        for (item in listOf(Candidate(null, "10.0.0.1:2"), Candidate("lan", null), Candidate("ipv6", "[fd00::1]:2"))) {
            answer = ready.copy(addresses = listOf(item))
            assertNull(rendezvous().fetch())
        }
    }
}
