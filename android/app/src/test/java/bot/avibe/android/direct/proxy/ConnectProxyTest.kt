package bot.avibe.android.direct.proxy

import org.junit.Assert.assertArrayEquals
import org.junit.Assert.assertEquals
import org.junit.Assert.assertThrows
import org.junit.Test
import java.io.IOException
import java.io.InputStream
import java.net.InetAddress
import java.net.InetSocketAddress
import java.net.ServerSocket
import java.net.Socket
import java.util.concurrent.atomic.AtomicInteger

class ConnectProxyTest {
    // ANDROID-DIRECT-6793-B1: the selected DNS authority is the sole CONNECT target.
    @Test fun onlyExactHostOn443CanOpenAnUpstream() {
        val attempts = AtomicInteger()
        val dialer = DirectCandidateDialer { _, _ -> attempts.incrementAndGet(); null }
        ConnectProxy(HOST, dialer, dialer).use { proxy ->
            for (request in listOf(
                "CONNECT prefix.$HOST:443", "CONNECT $HOST.invalid:443", "CONNECT $HOST.:443",
                "CONNECT other.example:443", "CONNECT 127.0.0.1:443", "CONNECT [::1]:443",
                "CONNECT $HOST:8443", "CONNECT $HOST", "GET $HOST:443", "CONNECT https://$HOST:443",
            )) {
                client(proxy.port).use { socket ->
                    sendRequest(socket, request)
                    assertEquals("$request must be rejected", 403, responseCode(socket.getInputStream()))
                }
            }
            assertEquals(0, attempts.get())
        }
        for (host in listOf("127.0.0.1", "[::1]", "0177.0.0.1", "0x7f.0.0.0x1", "2130706433")) {
            assertThrows(IllegalArgumentException::class.java) { ConnectProxy(host, dialer) }
        }
    }

    // ANDROID-DIRECT-6793-B2: opaque duplex relay with direct preferred and per-connection public fallback.
    @Test fun directSuccessRelaysBothDirectionsWithoutPublicDial() = exchange("success")

    @Test fun missingDirectCandidateRelaysThroughPublic() = exchange("missing")

    @Test fun failedDirectCandidateRelaysThroughPublic() = exchange("failure")

    @Test fun publicFallbackNeverDialsAnUnsafeDnsAnswer() {
        val unsafe = arrayOf(
            "0.0.0.0", "10.1.2.3", "100.64.0.1", "127.0.0.1", "169.254.169.254",
            "172.31.2.3", "192.168.0.1", "::", "::1", "::ffff:10.1.2.3", "fe80::1",
            "fd00::1", "ff02::1", "64:ff9b::7f00:1", "2002:7f00:1::1",
        ).map(InetAddress::getByName).toTypedArray()
        val attempts = AtomicInteger()
        val fallback = PublicOriginDialer({ unsafe }) { _, _, _ -> attempts.incrementAndGet(); throw IOException() }
        ConnectProxy(HOST, DirectCandidateDialer { _, _ -> null }, fallback).use { proxy ->
            client(proxy.port).use { socket ->
                sendRequest(socket, "CONNECT $HOST:443")
                assertEquals(502, responseCode(socket.getInputStream()))
            }
        }
        assertEquals(0, attempts.get())
    }

    @Test fun publicFallbackCanUseAnAndroidVpnSyntheticAddress() {
        upstream().use { server ->
            val synthetic = InetAddress.getByName("198.18.0.1")
            val fallback = PublicOriginDialer({ arrayOf(synthetic) }) { address, port, _ ->
                assertEquals(synthetic, address)
                assertEquals(443, port)
                SocketConnection(client(server.localPort))
            }
            ConnectProxy(HOST, DirectCandidateDialer { _, _ -> null }, fallback).use { proxy ->
                client(proxy.port).use { socket ->
                    sendRequest(socket, "CONNECT $HOST:443")
                    assertEquals(200, responseCode(socket.getInputStream()))
                }
                server.accept().close()
            }
        }
    }

    @Test fun closingTheListenerDisposesAnActiveTunnel() {
        upstream().use { server ->
            ConnectProxy(HOST, DirectCandidateDialer { _, _ -> SocketConnection(client(server.localPort)) }).use { proxy ->
                val port = proxy.port
                client(port).use { socket ->
                    sendRequest(socket, "CONNECT $HOST:443")
                    assertEquals(200, responseCode(socket.getInputStream()))
                    server.accept().use { peer ->
                        peer.soTimeout = TIMEOUT
                        proxy.close()
                        assertEquals(-1, socket.getInputStream().read())
                        assertEquals(-1, peer.getInputStream().read())
                    }
                    assertListenerClosed(port)
                }
            }
        }
    }

    @Test fun clientFinAllowsAReplyThenClosesTheIdleOriginAndReleasesItsSlot() = halfClose(fromClient = true)

    @Test fun originFinAllowsRemainingUploadThenClosesTheIdleClientAndReleasesItsSlot() = halfClose(fromClient = false)

    @Test fun healthyDuplexIdleDoesNotStartTheHalfCloseDeadline() {
        upstream().use { server ->
            val dialer = DirectCandidateDialer { _, _ -> SocketConnection(client(server.localPort)) }
            ConnectProxy(HOST, dialer, halfCloseGraceMillis = 200).use { proxy ->
                client(proxy.port).use { browser ->
                    sendRequest(browser, "CONNECT $HOST:443")
                    assertEquals(200, responseCode(browser.getInputStream()))
                    server.accept().use { origin ->
                        origin.soTimeout = TIMEOUT
                        Thread.sleep(350)
                        browser.getOutputStream().write(31)
                        assertEquals(31, origin.getInputStream().read())
                        origin.getOutputStream().write(32)
                        assertEquals(32, browser.getInputStream().read())
                    }
                }
            }
        }
    }

    private fun halfClose(fromClient: Boolean) {
        upstream().use { server ->
            val dialer = DirectCandidateDialer { _, _ -> SocketConnection(client(server.localPort)) }
            ConnectProxy(HOST, dialer, halfCloseGraceMillis = 500, maxConnections = 1).use { proxy ->
                client(proxy.port).use { browser ->
                    sendRequest(browser, "CONNECT $HOST:443")
                    assertEquals(200, responseCode(browser.getInputStream()))
                    server.accept().use { origin ->
                        origin.soTimeout = TIMEOUT
                        val sender = if (fromClient) browser else origin
                        val receiver = if (fromClient) origin else browser
                        sender.shutdownOutput()
                        assertEquals(-1, receiver.getInputStream().read())
                        receiver.getOutputStream().write(77)
                        assertEquals(77, sender.getInputStream().read())
                        // The opposite direction never sends FIN. The grace deadline must end it.
                        assertEquals(-1, sender.getInputStream().read())
                    }
                }
                // A new connection must fit in the single slot after both relay workers exit.
                val deadline = System.nanoTime() + java.util.concurrent.TimeUnit.SECONDS.toNanos(2)
                while (true) {
                    val connected = try {
                        client(proxy.port).use { browser ->
                            sendRequest(browser, "CONNECT $HOST:443")
                            responseCode(browser.getInputStream()) == 200
                        }
                    } catch (_: IOException) {
                        false
                    } catch (_: IllegalStateException) {
                        false
                    }
                    if (connected) break
                    check(System.nanoTime() < deadline) { "Half-closed tunnel retained its connection slot" }
                    Thread.sleep(10)
                }
                server.accept().close()
            }
        }
    }

    private fun exchange(direct: String) {
        val directAttempts = AtomicInteger()
        val publicAttempts = AtomicInteger()
        upstream().use { server ->
            val dialer = DirectCandidateDialer { host, port ->
                assertEquals(HOST, host)
                assertEquals(443, port)
                directAttempts.incrementAndGet()
                when (direct) {
                    "success" -> SocketConnection(client(server.localPort))
                    "failure" -> throw IOException("Direct stream unavailable")
                    else -> null
                }
            }
            val publicAddress = InetAddress.getByName("104.16.0.1")
            val fallback = PublicOriginDialer({ host ->
                assertEquals(HOST, host)
                arrayOf(loopback, publicAddress)
            }) { address, port, _ ->
                assertEquals(publicAddress, address)
                assertEquals(443, port)
                publicAttempts.incrementAndGet()
                SocketConnection(client(server.localPort))
            }
            ConnectProxy(HOST, dialer, fallback).use { proxy ->
                client(proxy.port).use { socket ->
                    val outgoing = byteArrayOf(0x16, 3, 3, 0, 4, 0, -1, 0x0d, 0x0a)
                    val incoming = byteArrayOf(0x17, 3, 3, 0, 3, -128, 0, -1)
                    sendRequest(socket, "CONNECT INSTANCE.EXAMPLE:443", outgoing)
                    assertEquals(200, responseCode(socket.getInputStream()))
                    server.accept().use { peer ->
                        peer.soTimeout = TIMEOUT
                        assertArrayEquals(outgoing, peer.getInputStream().readNBytes(outgoing.size))
                        peer.getOutputStream().write(incoming)
                        assertArrayEquals(incoming, socket.getInputStream().readNBytes(incoming.size))
                        socket.shutdownOutput()
                        assertEquals(-1, peer.getInputStream().read())
                        peer.shutdownOutput()
                        assertEquals(-1, socket.getInputStream().read())
                    }
                }
            }
        }
        assertEquals(1, directAttempts.get())
        assertEquals(if (direct == "success") 0 else 1, publicAttempts.get())
    }

    private fun upstream() = ServerSocket(0, 1, loopback).apply { soTimeout = TIMEOUT }
    private fun client(port: Int) = Socket().apply {
        connect(InetSocketAddress(loopback, port), TIMEOUT)
        soTimeout = TIMEOUT
    }

    private fun sendRequest(socket: Socket, request: String, payload: ByteArray = byteArrayOf()) {
        socket.getOutputStream().write("$request HTTP/1.1\r\nHost: $HOST:443\r\n\r\n".toByteArray() + payload)
    }

    private fun responseCode(input: InputStream): Int {
        val response = StringBuilder()
        while (!response.endsWith("\r\n\r\n")) {
            val next = input.read()
            check(next != -1 && response.length < 1024) { "Incomplete CONNECT response" }
            response.append(next.toChar())
        }
        return response.split(' ')[1].toInt()
    }

    private companion object {
        const val HOST = "instance.example"
        const val TIMEOUT = 2500
        val loopback: InetAddress = InetAddress.getByAddress(byteArrayOf(127, 0, 0, 1))
    }
}

/** On Linux the port can take a connection for some milliseconds after close(), until the thread has left accept(). */
internal fun assertListenerClosed(port: Int) {
    val deadline = System.nanoTime() + 1_000_000_000L
    while (true) {
        try {
            Socket().use { it.connect(InetSocketAddress("127.0.0.1", port), 1000) }
        } catch (_: IOException) {
            return
        }
        if (System.nanoTime() >= deadline) throw AssertionError("Port $port still takes connections one second after closing.")
        Thread.sleep(1)
    }
}
