package bot.avibe.android.direct

import bot.avibe.android.direct.network.NetworkChange
import bot.avibe.android.direct.proxy.AppliedProxyRoute
import bot.avibe.android.direct.proxy.ConnectProxy
import bot.avibe.android.direct.proxy.DirectCandidateDialer
import bot.avibe.android.direct.proxy.DuplexConnection
import bot.avibe.android.direct.proxy.SocketConnection
import bot.avibe.android.direct.proxy.SystemProxyStatus
import bot.avibe.android.direct.rendezvous.LanAddress
import bot.avibe.android.direct.rendezvous.ValidatedLanOffer
import java.io.ByteArrayInputStream
import java.io.ByteArrayOutputStream
import java.io.Closeable
import java.io.InputStream
import java.net.InetAddress
import java.net.ServerSocket
import java.net.Socket
import java.net.SocketException
import java.util.concurrent.ConcurrentLinkedQueue
import java.util.concurrent.LinkedBlockingQueue
import java.util.concurrent.TimeUnit
import org.junit.Assert.assertArrayEquals
import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Test

/** Real local TCP tunnels with a deterministic candidate transport and network event source. */
class LanHandoverTest {
    @Test fun sseAndWebSocketReconnectThroughFallbackOnHandoverAndDirectRecoversOnWifi() {
        val host = "fixture-app.avibe.bot"
        val offer = ValidatedLanOffer(
            "instance", host, "a".repeat(64), "b".repeat(64), "boot:1", 2_000_000_000,
            "avibe-direct/1", listOf(LanAddress("192.168.1.4", 443)), 300_000,
        )
        val jobs = ArrayDeque<() -> Unit>()
        var wifi = true
        var proxy: ConnectProxy? = null
        Peers().use { direct ->
            Peers().use { fallback ->
                val controller = LanDirectController(
                    host,
                    DirectLaunchFactory {
                        object : DirectLaunch {
                            override val endpointId = offer.clientEndpointId
                            override fun connect(offer: ValidatedLanOffer): DirectLink? =
                                if (wifi) FixtureLink(offer.serverEndpointId, direct) else null
                            override fun close() = Unit
                        }
                    },
                    {
                        object : DirectRendezvous {
                            override fun fetch() = offer
                            override fun acceptsPeer(offer: ValidatedLanOffer, remoteEndpointId: String) =
                                remoteEndpointId == offer.serverEndpointId
                        }
                    },
                    object : DirectRouteInstaller {
                        override fun eligible(systemProxy: () -> SystemProxyStatus) = true
                        override fun open(
                            hostname: String,
                            dialer: DirectCandidateDialer,
                            systemProxy: () -> SystemProxyStatus,
                            applied: (AppliedProxyRoute) -> Unit,
                            load: () -> Unit,
                        ): Closeable {
                            check(proxy == null)
                            return ConnectProxy(hostname, dialer, DirectCandidateDialer { _, _ -> fallback.open() }).also {
                                proxy = it
                                load()
                                applied(AppliedProxyRoute.OVERRIDE)
                            }
                        }
                        override fun openDefault(
                            systemProxy: () -> SystemProxyStatus,
                            applied: (AppliedProxyRoute) -> Unit,
                            load: () -> Unit,
                        ): Closeable {
                            load()
                            applied(AppliedProxyRoute.DEFAULT)
                            return Closeable {}
                        }
                    },
                    { SystemProxyStatus.ABSENT },
                    DirectWork(jobs::addLast),
                    DirectMain { it() },
                    DirectDelay { _, _ -> Closeable {} },
                    { 1_000L },
                )
                controller.use {
                    controller.start {}
                    controller.foreground()
                    controller.reprobe(NetworkChange.INITIAL)
                    jobs.removeFirst().invoke()
                    val port = checkNotNull(proxy).port
                    openTunnel(port, host, direct, SSE).use { sse ->
                        openTunnel(port, host, direct, WS).use { ws ->
                            controller.reprobe(NetworkChange.DESCRIPTION)
                            jobs.removeFirst().invoke()
                            sse.assertAlive()
                            ws.assertAlive()

                            wifi = false
                            controller.reprobe(NetworkChange.HANDOVER)
                            sse.assertDisconnected()
                            ws.assertDisconnected()

                            // Reconnect before the cellular reprobe finishes.
                            openTunnel(port, host, fallback, SSE).use { publicSse ->
                                openTunnel(port, host, fallback, WS).use { publicWs ->
                                    jobs.removeFirst().invoke()
                                    publicSse.assertAlive()
                                    publicWs.assertAlive()
                                    wifi = true
                                    controller.reprobe(NetworkChange.HANDOVER)
                                    jobs.removeFirst().invoke()
                                    // Working public connections need not be interrupted on return.
                                    publicSse.assertAlive()
                                    publicWs.assertAlive()
                                    openTunnel(port, host, direct, SSE).use { it.assertAlive() }
                                    openTunnel(port, host, direct, WS).use { it.assertAlive() }
                                }
                            }
                        }
                    }
                }
            }
        }
    }

    private class FixtureLink(override val remoteEndpointId: String, private val peers: Peers) : DirectLink {
        private val sockets = ConcurrentLinkedQueue<DuplexConnection>()
        private var probe = true
        override fun open(host: String, port: Int): DuplexConnection {
            if (probe) {
                probe = false
                return object : DuplexConnection {
                    override val input = ByteArrayInputStream(byteArrayOf())
                    override val output = ByteArrayOutputStream()
                    override fun shutdownOutput() = Unit
                    override fun close() = Unit
                }
            }
            return peers.open().also(sockets::add)
        }
        override fun close() = sockets.forEach(DuplexConnection::close)
    }

    private class Peers : Closeable {
        private val pending = LinkedBlockingQueue<Socket>()
        private val accepted = ConcurrentLinkedQueue<Socket>()
        fun open(): DuplexConnection = ServerSocket(0, 1, loopback).use { listener ->
            val socket = Socket(loopback, listener.localPort)
            val peer = listener.accept().apply { soTimeout = TIMEOUT }
            accepted.add(peer)
            pending.add(peer)
            SocketConnection(socket)
        }
        fun next(): Socket = checkNotNull(pending.poll(TIMEOUT.toLong(), TimeUnit.MILLISECONDS))
        override fun close() = accepted.forEach(Socket::close)
    }

    private data class Protocol(val request: String, val response: String, val message: ByteArray)

    private class Tunnel(val client: Socket, val peer: Socket, val protocol: Protocol) : Closeable {
        fun assertAlive() {
            peer.getOutputStream().write(protocol.message)
            peer.getOutputStream().flush()
            assertArrayEquals(protocol.message, client.getInputStream().readNBytes(protocol.message.size))
        }
        fun assertDisconnected() {
            try {
                assertEquals(-1, client.getInputStream().read())
            } catch (_: SocketException) {
                // A reset also unblocks the application immediately. A timeout fails the test.
            }
        }
        override fun close() {
            client.close()
            peer.close()
        }
    }

    private fun openTunnel(port: Int, host: String, upstream: Peers, protocol: Protocol): Tunnel {
        val client = Socket(loopback, port).apply { soTimeout = TIMEOUT }
        client.getOutputStream().write("CONNECT $host:443 HTTP/1.1\r\nHost: $host:443\r\n\r\n".toByteArray())
        assertTrue(readHeader(client.getInputStream()).startsWith("HTTP/1.1 200 "))
        val peer = upstream.next()
        client.getOutputStream().write(protocol.request.toByteArray())
        assertEquals(protocol.request, readHeader(peer.getInputStream()))
        peer.getOutputStream().write(protocol.response.toByteArray())
        assertEquals(protocol.response, readHeader(client.getInputStream()))
        return Tunnel(client, peer, protocol)
    }

    private fun readHeader(input: InputStream): String {
        val result = StringBuilder()
        while (!result.endsWith("\r\n\r\n")) {
            val next = input.read()
            check(next >= 0 && result.length < 4096)
            result.append(next.toChar())
        }
        return result.toString()
    }

    private companion object {
        const val TIMEOUT = 2_000
        val loopback: InetAddress = InetAddress.getByAddress(byteArrayOf(127, 0, 0, 1))
        val SSE = Protocol(
            "GET /events HTTP/1.1\r\nAccept: text/event-stream\r\n\r\n",
            "HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n\r\n",
            "data: event\n\n".toByteArray(),
        )
        val WS = Protocol(
            "GET /ws HTTP/1.1\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n\r\n",
            "HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n\r\n",
            byteArrayOf(0x81.toByte(), 2, 'o'.code.toByte(), 'k'.code.toByte()),
        )
    }
}
