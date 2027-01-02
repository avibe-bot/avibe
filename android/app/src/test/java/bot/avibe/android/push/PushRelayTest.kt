package bot.avibe.android.push

import org.junit.Assert.*
import org.junit.Test
import java.net.InetAddress
import java.net.ServerSocket
import java.util.concurrent.Executors
import java.util.concurrent.TimeUnit

class PushRelayTest {
    @Test fun proxyErrorsPreserveStatusAndBackoffWithoutAcknowledgingSuccess() {
        val responses = listOf(
            429 to "<html>Too many requests</html>", 503 to "", 404 to "<html>Not found</html>",
            503 to "<html>${"x".repeat(70_000)}</html>",
        )
        val server = ServerSocket(0, 1, InetAddress.getByName("127.0.0.1"))
        val worker = Executors.newSingleThreadExecutor()
        try {
            val responder = worker.submit {
                for ((status, body) in responses) server.accept().use { socket ->
                    socket.soTimeout = 5_000
                    val reader = socket.getInputStream().bufferedReader(Charsets.US_ASCII)
                    while (reader.readLine()?.isNotEmpty() == true) { /* Read through the request headers. */ }
                    val bytes = body.toByteArray()
                    val headers = "HTTP/1.1 $status Proxy error\r\nRetry-After: 19\r\n" +
                        "Content-Length: ${bytes.size}\r\nConnection: close\r\n\r\n"
                    val output = socket.getOutputStream()
                    output.write(headers.toByteArray(Charsets.US_ASCII))
                    output.write(bytes)
                    output.flush()
                }
            }
            val relay = HttpPushRelay("http://127.0.0.1:${server.localPort}")
            for ((status, _) in responses) {
                val reply = relay.send("DELETE", "/registration", "test-only", null)
                assertEquals(status, reply.status)
                assertEquals(19, reply.retryAfter)
                assertNull(reply.error)
                assertTrue(runCatching { reply.success(200) }.isFailure)
            }
            responder.get(5, TimeUnit.SECONDS)
        } finally {
            server.close()
            worker.shutdownNow()
        }
    }
}
