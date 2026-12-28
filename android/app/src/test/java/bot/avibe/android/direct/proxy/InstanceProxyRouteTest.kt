package bot.avibe.android.direct.proxy

import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Test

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
    ) = open(host, DirectCandidateDialer { _, _ -> null }, systemProxy, load)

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
