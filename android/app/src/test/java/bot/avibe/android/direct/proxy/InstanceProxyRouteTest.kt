package bot.avibe.android.direct.proxy

import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Test
import java.net.InetAddress
import java.net.ServerSocket
import java.net.Socket
import java.util.concurrent.atomic.AtomicInteger

class InstanceProxyRouteTest {
    @Test fun eligibilityUsesTheSameCapabilityAndSystemProxyGateAsOpen() {
        assertTrue(InstanceProxyRoute(FakeOverride()).eligible { SystemProxyStatus.ABSENT })
        assertTrue(!InstanceProxyRoute(FakeOverride(overrideSupported = false)).eligible { SystemProxyStatus.ABSENT })
        assertTrue(!InstanceProxyRoute(FakeOverride(reverseSupported = false)).eligible { SystemProxyStatus.ABSENT })
        assertTrue(!InstanceProxyRoute(FakeOverride()).eligible { SystemProxyStatus.CONFIGURED })
        assertTrue(!InstanceProxyRoute(FakeOverride()).eligible { throw SecurityException() })
    }

    // ANDROID-DIRECT-6793-B3: first load is gated by capabilities and the provider callback.
    @Test fun losingEitherFeatureKeepsTheDefaultRoute() {
        for (provider in listOf(FakeOverride(overrideSupported = false), FakeOverride(reverseSupported = false))) {
            val loads = mutableListOf<String>()
            InstanceProxyRoute(provider).openForTest("instance.example") { loads.add("instance") }.close()
            assertEquals(listOf("instance"), loads)
            assertTrue(provider.calls.isEmpty())
        }
    }

    @Test fun systemProxyMustBeKnownAbsentBeforeOverridingIt() {
        val ineligible = listOf<() -> SystemProxyStatus>(
            { SystemProxyStatus.CONFIGURED }, // Includes an explicit HTTP proxy or a PAC URL.
            { SystemProxyStatus.UNKNOWN },
            { throw SecurityException("Missing permission") },
            { throw IllegalStateException("Proxy information unavailable") },
        )
        for (systemProxy in ineligible) {
            val provider = FakeOverride()
            val loads = mutableListOf<String>()
            InstanceProxyRoute(provider).openForTest("instance.example", systemProxy) { loads.add("instance") }.close()
            assertEquals(listOf("instance"), loads)
            assertTrue(provider.calls.isEmpty())
        }
    }

    @Test fun firstLoadWaitsForSetAndCloseRetiresTheListener() {
        val provider = FakeOverride()
        val route = InstanceProxyRoute(provider)
        val loads = mutableListOf<String>()
        val lease = route.openForTest("instance.example") { loads.add("instance") }
        assertEquals(listOf("set instance.example"), provider.calls)
        assertTrue(loads.isEmpty())
        val port = provider.port
        provider.complete()
        assertEquals(listOf("instance"), loads)
        lease.close()
        assertListenerOpen(port)
        assertEquals(listOf("set instance.example", "clear"), provider.calls)
        provider.complete()
        assertListenerClosed(port)
        assertEquals(listOf("instance"), loads)
    }

    @Test fun failedSetLoadsWhileTheListenerStaysAliveUntilClearIsAcknowledged() {
        val provider = FakeOverride()
        val loads = mutableListOf<String>()
        InstanceProxyRoute(provider).openForTest("instance.example") { loads.add("instance") }.use {
            val port = provider.port
            provider.complete(success = false)
            assertEquals(listOf("set instance.example", "clear"), provider.calls)
            assertEquals(listOf("instance"), loads)
            assertListenerOpen(port)
            provider.complete()
            assertListenerClosed(port)
        }
        assertEquals(listOf("set instance.example", "clear"), provider.calls)
    }

    @Test fun timedOutSetAllowsFallbackPageBytesAcrossClearAcknowledgementUntilLeaseRetirement() {
        val provider = FakeOverride()
        val loopback = InetAddress.getByAddress(byteArrayOf(127, 0, 0, 1))
        ServerSocket(0, 1, loopback).use { upstream ->
            upstream.soTimeout = 2000
            val route = InstanceProxyRoute(provider, DirectCandidateDialer { _, _ ->
                SocketConnection(Socket(loopback, upstream.localPort))
            })
            var client: Socket? = null
            val lease = route.open("instance.example", DirectCandidateDialer { _, _ ->
                error("Timed-out set must not admit direct streams")
            }, { SystemProxyStatus.ABSENT }, Any()) {
                client = connectBrowser(provider.port)
            }
            try {
                provider.complete(success = false)
                checkNotNull(client).use { browser ->
                    upstream.accept().use { origin ->
                        origin.soTimeout = 2000
                        val port = provider.port
                        origin.getOutputStream().write(41)
                        assertEquals(41, browser.getInputStream().read())
                        provider.complete()
                        assertListenerClosed(port)
                        origin.getOutputStream().write(42)
                        assertEquals(42, browser.getInputStream().read())
                        browser.getOutputStream().write(43)
                        assertEquals(43, origin.getInputStream().read())
                        lease.close()
                        assertEquals(-1, browser.getInputStream().read())
                    }
                }
            } finally {
                lease.close()
                client?.close()
            }
        }
    }

    @Test fun loginConnectAdmittedAfterRetirementSurvivesClearAckWhileOldStreamsCloseImmediately() {
        val provider = FakeOverride()
        val loopback = InetAddress.getByAddress(byteArrayOf(127, 0, 0, 1))
        val owner = Any()
        ServerSocket(0, 2, loopback).use { upstream ->
            upstream.soTimeout = 2000
            val directDials = AtomicInteger()
            val publicDials = AtomicInteger()
            val dialer = DirectCandidateDialer { _, _ ->
                directDials.incrementAndGet()
                SocketConnection(Socket(loopback, upstream.localPort))
            }
            val route = InstanceProxyRoute(provider, DirectCandidateDialer { _, _ ->
                publicDials.incrementAndGet()
                SocketConnection(Socket(loopback, upstream.localPort))
            })
            val lease = route.open("instance.example", dialer, { SystemProxyStatus.ABSENT }, owner) {}
            provider.complete()
            val port = provider.port
            connectBrowser(port).use { oldBrowser ->
                upstream.accept().use { oldOrigin ->
                    oldOrigin.soTimeout = 2000
                    lease.close() // The authenticated document and all its existing streams are retired.
                    assertEquals(-1, oldBrowser.getInputStream().read())
                    assertEquals(-1, oldOrigin.getInputStream().read())
                }
            }
            connectBrowser(port).use { loginBrowser ->
                upstream.accept().use { loginOrigin ->
                    loginOrigin.soTimeout = 2000
                    assertEquals(1, directDials.get())
                    assertEquals(1, publicDials.get())
                    val request = "GET /auth/login HTTP/1.1\r\nHost: instance.example\r\n\r\n".toByteArray()
                    loginBrowser.getOutputStream().write(request)
                    org.junit.Assert.assertArrayEquals(request, loginOrigin.getInputStream().readNBytes(request.size))
                    // The new fallback request is already waiting for its origin's response.
                    provider.complete()
                    assertListenerClosed(port)
                    val response = "HTTP/1.1 302 Found\r\nLocation: https://avibe.bot/oauth/authorize\r\n\r\n".toByteArray()
                    loginOrigin.getOutputStream().write(response)
                    org.junit.Assert.assertArrayEquals(response, loginBrowser.getInputStream().readNBytes(response.size))
                    // The same WebView may request a default route after clearing.
                    route.open(null, dialer, { SystemProxyStatus.ABSENT }, owner) {}.use {
                        loginOrigin.getOutputStream().write(51)
                        assertEquals(51, loginBrowser.getInputStream().read())
                        // A genuinely different owner must close the previous owner's drains.
                        route.open(null, dialer, { SystemProxyStatus.ABSENT }, Any()) {}.use {
                            assertEquals(-1, loginBrowser.getInputStream().read())
                        }
                    }
                }
            }
        }
    }

    private fun connectBrowser(port: Int): Socket {
        return Socket(InetAddress.getByAddress(byteArrayOf(127, 0, 0, 1)), port).apply {
            soTimeout = 2000
            getOutputStream().write("CONNECT instance.example:443 HTTP/1.1\r\n\r\n".toByteArray())
            val response = StringBuilder()
            while (!response.endsWith("\r\n\r\n")) {
                val next = getInputStream().read()
                check(next >= 0)
                response.append(next.toChar())
            }
            assertTrue(response.startsWith("HTTP/1.1 200"))
        }
    }

    @Test fun setTimeoutLetsOlderWebLoadButRouteReadyWaitsForAcknowledgedClear() {
        val provider = FakeOverride()
        val route = InstanceProxyRoute(provider)
        val loads = mutableListOf<String>()
        val acknowledgements = mutableListOf<AppliedProxyRoute>()
        route.open(
            "instance.example", DirectCandidateDialer { _, _ -> null }, { SystemProxyStatus.ABSENT },
            Any(), applied = { acknowledgements.add(it) },
        ) { loads.add("document") }.use {
            assertTrue(loads.isEmpty())
            assertTrue(acknowledgements.isEmpty())
            provider.complete(success = false)
            assertEquals(listOf("document"), loads)
            assertTrue(acknowledgements.isEmpty())
            provider.complete(success = false)
            assertTrue(acknowledgements.isEmpty())
            provider.complete()
            assertEquals(listOf(AppliedProxyRoute.DEFAULT), acknowledgements)
            assertEquals(listOf("document"), loads)
        }
    }

    @Test fun instanceSwitchSerializesClearAndSetAndDiscardsOldLoad() {
        val provider = FakeOverride()
        val route = InstanceProxyRoute(provider)
        val loads = mutableListOf<String>()
        val old = route.openForTest("old.example") { loads.add("old") }
        val oldPort = provider.port
        val next = route.openForTest("new.example") { loads.add("new") }
        assertListenerOpen(oldPort)
        assertEquals(listOf("set old.example"), provider.calls)
        provider.complete()
        assertEquals(listOf("set old.example", "clear"), provider.calls)
        assertTrue(loads.isEmpty())
        provider.complete()
        assertListenerClosed(oldPort)
        assertEquals(listOf("set old.example", "clear", "set new.example"), provider.calls)
        assertTrue(loads.isEmpty())
        provider.complete()
        old.close()
        assertEquals(listOf("new"), loads)
        assertEquals(listOf("set old.example", "clear", "set new.example"), provider.calls)
        next.close()
        assertListenerOpen(provider.port)
        provider.complete()
        assertListenerClosed(provider.port)
    }

    @Test fun closingDuringSetDiscardsTheLoadAndStillClearsTheOverride() {
        val provider = FakeOverride()
        val route = InstanceProxyRoute(provider)
        route.openForTest("instance.example") { error("Closed runtime must never load") }.close()
        assertListenerOpen(provider.port)
        provider.complete()
        assertEquals(listOf("set instance.example", "clear"), provider.calls)
        provider.complete()
        assertListenerClosed(provider.port)
    }

    @Test fun failedClearRetriesBeforeLoadingOnTheDefaultRoute() {
        val provider = FakeOverride()
        val route = InstanceProxyRoute(provider)
        route.openForTest("old.example") { }
        provider.complete()
        val loads = mutableListOf<String>()
        val next = route.openForTest(null) { loads.add("default") }
        assertListenerOpen(provider.port)

        provider.complete(success = false)
        assertEquals(listOf("set old.example", "clear", "clear"), provider.calls)
        assertTrue(loads.isEmpty())
        provider.complete()
        assertEquals(listOf("default"), loads)
        assertListenerClosed(provider.port)
        next.close()
    }

    @Test fun unconfirmedClearLoadsSafelyAndLeaseCloseRetriesCleanup() {
        val provider = FakeOverride()
        val route = InstanceProxyRoute(provider)
        route.openForTest("old.example") { }
        provider.complete()
        val oldPort = provider.port
        val loads = mutableListOf<String>()
        val next = route.openForTest(null) { loads.add("retired") }
        provider.complete(success = false)
        assertTrue(loads.isEmpty())
        assertListenerOpen(oldPort)
        provider.complete(success = false)
        assertEquals(listOf("retired"), loads)
        assertListenerOpen(oldPort)
        assertEquals(listOf("set old.example", "clear", "clear"), provider.calls)

        next.close()
        assertEquals(listOf("set old.example", "clear", "clear", "clear"), provider.calls)
        route.openForTest(null) { loads.add("replacement") }.use {
            assertEquals(listOf("retired"), loads)
            provider.complete()
            assertListenerClosed(oldPort)
            assertEquals(listOf("retired", "replacement"), loads)
        }
    }

    @Test fun replacementDuringUnconfirmedClearUnblocksTheLatestLoad() {
        val provider = FakeOverride()
        val route = InstanceProxyRoute(provider)
        route.openForTest("old.example") { }
        provider.complete()
        val oldPort = provider.port
        val loads = mutableListOf<String>()
        route.openForTest(null) { loads.add("obsolete") }
        provider.complete(success = false)
        route.openForTest(null) { loads.add("latest") }.use {
            provider.complete(success = false)
            assertEquals(listOf("latest"), loads)
            assertListenerOpen(oldPort)
        }
        provider.complete()
        assertListenerClosed(oldPort)
    }

    private fun InstanceProxyRoute.openForTest(
        host: String?,
        systemProxy: () -> SystemProxyStatus = { SystemProxyStatus.ABSENT },
        load: () -> Unit,
    ) = open(host, DirectCandidateDialer { _, _ -> null }, systemProxy, Any(), load = load)

    private class FakeOverride(
        private val overrideSupported: Boolean = true,
        private val reverseSupported: Boolean = true,
    ) : InstanceProxyOverride {
        val calls = mutableListOf<String>()
        var port = 0
            private set
        private var pending: ((Boolean) -> Unit)? = null

        override fun supportsOverride() = overrideSupported
        override fun supportsReverseBypass() = reverseSupported

        override fun set(host: String, port: Int, completed: (Boolean) -> Unit) {
            check(pending == null)
            calls.add("set $host")
            this.port = port
            pending = completed
        }

        override fun clear(completed: (Boolean) -> Unit) {
            check(pending == null)
            calls.add("clear")
            pending = completed
        }

        fun complete(success: Boolean = true) {
            val callback = checkNotNull(pending)
            pending = null
            callback(success)
        }
    }
}

private fun assertListenerOpen(port: Int) {
    java.net.Socket().use { it.connect(java.net.InetSocketAddress("127.0.0.1", port), 1000) }
}
