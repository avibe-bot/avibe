package bot.avibe.android.direct

import java.io.IOException
import java.util.concurrent.atomic.AtomicBoolean
import org.junit.Assert.assertArrayEquals
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Assert.assertThrows
import org.junit.Test

class IrohDirectTransportTest {
    @Test fun connectHeadMatchesTheInstanceIngressContract() {
        assertEquals(
            "CONNECT alex-app.avibe.bot:443 HTTP/1.1\r\nHost: alex-app.avibe.bot:443\r\n\r\n",
            connectHead("alex-app.avibe.bot").toString(Charsets.US_ASCII),
        )
        assertThrows(IllegalArgumentException::class.java) { connectHead("127.0.0.1") }
        assertThrows(IllegalArgumentException::class.java) { connectHead("Alex-app.avibe.bot") }
    }

    @Test fun onlyAnHttp11Status200CompletesAndPreservesEarlyTlsBytes() {
        assertNull(connectAnswerPrefix("HTTP/1.1 200 OK\r\nHeader: value\r\n".toByteArray()))
        assertArrayEquals(
            byteArrayOf(0x16, 0x03, 0x01),
            connectAnswerPrefix("HTTP/1.1 200 OK\r\nHeader: value\r\n\r\n\u0016\u0003\u0001".toByteArray()),
        )
        assertArrayEquals(
            byteArrayOf(),
            connectAnswerPrefix("HTTP/1.1 200\r\n\r\n".toByteArray()),
        )
        for (answer in listOf(
            "HTTP/1.0 200 OK\r\n\r\n",
            "HTTP/1.1 201 Created\r\n\r\n",
            "HTTP/1.1 2000 Wrong\r\n\r\n",
            "garbage\r\n\r\n",
        )) {
            assertThrows(IOException::class.java) { connectAnswerPrefix(answer.toByteArray()) }
        }
    }

    @Test fun aNativeReadFailureClosesTheStreamAndRemainsAnErrorRatherThanEof() {
        val closed = AtomicBoolean()
        val failure = assertThrows(IOException::class.java) {
            readDirectBytes({ closed.set(true) }) { throw IllegalStateException("native read failed") }
        }
        assertEquals("Direct stream read failed", failure.message)
        assertEquals(true, closed.get())

        assertArrayEquals(byteArrayOf(), readDirectBytes({ error("EOF must not close") }) { byteArrayOf() })
    }
}
