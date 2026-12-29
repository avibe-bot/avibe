package bot.avibe.android.direct

import android.content.Context
import bot.avibe.android.direct.proxy.DuplexConnection
import bot.avibe.android.direct.proxy.INSTANCE_PORT
import bot.avibe.android.direct.proxy.proxyHostname
import bot.avibe.android.direct.rendezvous.LanAddress
import bot.avibe.android.direct.rendezvous.ValidatedLanOffer
import computer.iroh.BiStream
import computer.iroh.Connection
import computer.iroh.Endpoint
import computer.iroh.EndpointAddr
import computer.iroh.EndpointId
import computer.iroh.EndpointOptions
import computer.iroh.IrohAndroid
import computer.iroh.RecvStream
import computer.iroh.RelayMode
import computer.iroh.SecretKey
import computer.iroh.SendStream
import computer.iroh.presetMinimal
import java.io.ByteArrayInputStream
import java.io.Closeable
import java.io.IOException
import java.io.InputStream
import java.io.OutputStream
import java.util.concurrent.ConcurrentHashMap
import java.util.concurrent.Executors
import java.util.concurrent.atomic.AtomicBoolean
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.Job
import kotlinx.coroutines.runBlocking
import kotlinx.coroutines.withTimeout

internal class IrohDirectLaunch private constructor(
    private val secret: ByteArray,
    override val endpointId: String,
) : DirectLaunch {
    private val closed = AtomicBoolean()

    override fun connect(offer: ValidatedLanOffer): DirectLink? {
        if (closed.get() || offer.clientEndpointId != endpointId) return null
        val key = secret.copyOf()
        val options = EndpointOptions(
            preset = presetMinimal(),
            secretKey = key,
            relayMode = RelayMode.disabled(),
        )
        val endpoint = try {
            runBlocking {
                withTimeout(BIND_TIMEOUT_MILLIS) { Endpoint.bind(options) }
            }
        } catch (_: Exception) {
            return null
        } finally {
            options.destroy()
            key.fill(0)
        }
        if (closed.get()) {
            IrohEndpointCleanup.now(endpoint)
            return null
        }

        val address = try {
            EndpointId.fromString(offer.serverEndpointId).use { serverId ->
                EndpointAddr(serverId, null, offer.addresses.map(LanAddress::socketAddress))
            }
        } catch (_: Exception) {
            IrohEndpointCleanup.now(endpoint)
            return null
        } catch (_: LinkageError) {
            IrohEndpointCleanup.now(endpoint)
            return null
        }
        val connection = try {
            address.use {
                runBlocking {
                    withTimeout(CONNECT_TIMEOUT_MILLIS) {
                        endpoint.connect(it, offer.alpn.toByteArray(Charsets.US_ASCII))
                    }
                }
            }
        } catch (_: Exception) {
            IrohEndpointCleanup.now(endpoint)
            return null
        } catch (_: LinkageError) {
            IrohEndpointCleanup.now(endpoint)
            return null
        }
        val remote = try {
            connection.remoteId().use { it.toString() }
        } catch (_: Exception) {
            connection.closeQuietly()
            connection.close()
            IrohEndpointCleanup.now(endpoint)
            return null
        } catch (_: LinkageError) {
            connection.closeQuietly()
            connection.close()
            IrohEndpointCleanup.now(endpoint)
            return null
        }
        if (remote != offer.serverEndpointId || closed.get()) {
            connection.closeQuietly()
            connection.close()
            IrohEndpointCleanup.now(endpoint)
            return null
        }
        return IrohDirectLink(endpoint, connection, remote)
    }

    override fun close() {
        if (closed.compareAndSet(false, true)) secret.fill(0)
    }

    companion object {
        fun create(context: Context): IrohDirectLaunch {
            IrohContext.install(context.applicationContext)
            return SecretKey.generate().use { key ->
                val bytes = key.toBytes()
                val id = key.public().use { it.toString() }
                IrohDirectLaunch(bytes, id)
            }
        }
    }
}

private class IrohDirectLink(
    private val endpoint: Endpoint,
    private val connection: Connection,
    override val remoteEndpointId: String,
) : DirectLink {
    private val closed = AtomicBoolean()

    override fun open(host: String, port: Int): DuplexConnection? {
        if (closed.get() || port != INSTANCE_PORT || proxyHostname(host) != host) return null
        var stream: BiStream? = null
        var send: SendStream? = null
        var receive: RecvStream? = null
        return try {
            runBlocking {
                withTimeout(STREAM_CONNECT_TIMEOUT_MILLIS) {
                    val activeStream = connection.openBi().also { stream = it }
                    val activeSend = activeStream.send().also { send = it }
                    val activeReceive = activeStream.recv().also { receive = it }
                    val request = connectHead(host)
                    activeSend.writeAll(request)
                    val prefix = readConnectAnswer(activeReceive)
                    IrohStreamConnection(activeStream, activeSend, activeReceive, prefix)
                }
            }
        } catch (_: Exception) {
            send?.close()
            receive?.close()
            stream?.close()
            null
        } catch (_: LinkageError) {
            send?.close()
            receive?.close()
            stream?.close()
            null
        }
    }

    override fun close() {
        if (!closed.compareAndSet(false, true)) return
        connection.closeQuietly()
        connection.close()
        IrohEndpointCleanup.later(endpoint)
    }
}

private class IrohStreamConnection(
    private val stream: BiStream,
    private val send: SendStream,
    private val receive: RecvStream,
    prefix: ByteArray,
) : DuplexConnection {
    private val closed = AtomicBoolean()
    private val operations = ConcurrentHashMap.newKeySet<Job>()
    private val prefetched = ByteArrayInputStream(prefix)

    override val input: InputStream = object : InputStream() {
        override fun read(): Int {
            if (closed.get()) throw IOException("Direct stream is closed")
            val prefixByte = prefetched.read()
            if (prefixByte != -1) return prefixByte
            val bytes = readFromIroh(1)
            return if (bytes.isEmpty()) -1 else bytes[0].toInt() and 0xff
        }

        override fun read(buffer: ByteArray, offset: Int, length: Int): Int {
            require(offset >= 0 && length >= 0 && offset + length <= buffer.size)
            if (length == 0) return 0
            if (closed.get()) throw IOException("Direct stream is closed")
            val fromPrefix = prefetched.read(buffer, offset, length)
            if (fromPrefix > 0) return fromPrefix
            val bytes = readFromIroh(length)
            if (bytes.isEmpty()) return -1
            bytes.copyInto(buffer, offset)
            return bytes.size
        }

        override fun available(): Int = prefetched.available()

        private fun readFromIroh(limit: Int): ByteArray {
            if (closed.get()) throw IOException("Direct stream is closed")
            return readDirectBytes({ this@IrohStreamConnection.close() }) {
                runOperation { receive.read(limit.toUInt()) }
            }
        }
    }

    override val output: OutputStream = object : OutputStream() {
        override fun write(value: Int) = write(byteArrayOf(value.toByte()))

        override fun write(buffer: ByteArray, offset: Int, length: Int) {
            require(offset >= 0 && length >= 0 && offset + length <= buffer.size)
            if (length == 0) return
            if (closed.get()) throw IOException("Direct stream is closed")
            val bytes = if (offset == 0 && length == buffer.size) buffer else buffer.copyOfRange(offset, offset + length)
            try {
                runOperation { send.writeAll(bytes) }
            } catch (error: Exception) {
                this@IrohStreamConnection.close()
                throw IOException("Direct stream write failed", error)
            } catch (error: LinkageError) {
                this@IrohStreamConnection.close()
                throw IOException("Direct stream write failed", error)
            }
        }
    }

    override fun shutdownOutput() {
        if (closed.get()) return
        try {
            runOperation { send.finish() }
        } catch (_: Exception) {
            close()
        } catch (_: LinkageError) {
            close()
        }
    }

    override fun close() {
        if (!closed.compareAndSet(false, true)) return
        operations.toList().forEach { it.cancel(CancellationException("Direct stream closed")) }
        send.close()
        receive.close()
        stream.close()
    }

    private fun <T> runOperation(operation: suspend () -> T): T = runBlocking {
        val job = checkNotNull(coroutineContext[Job])
        if (closed.get()) throw CancellationException("Direct stream closed")
        operations.add(job)
        try {
            if (closed.get()) job.cancel(CancellationException("Direct stream closed"))
            operation()
        } finally {
            operations.remove(job)
        }
    }
}

internal fun readDirectBytes(close: () -> Unit, read: () -> ByteArray): ByteArray = try {
    read()
} catch (error: Exception) {
    close()
    throw IOException("Direct stream read failed", error)
} catch (error: LinkageError) {
    close()
    throw IOException("Direct stream read failed", error)
}

private object IrohContext {
    @Volatile private var installed = false

    fun install(context: Context) {
        if (installed) return
        synchronized(this) {
            if (!installed) {
                IrohAndroid.installAndroidContext(context)
                installed = true
            }
        }
    }
}

internal fun connectHead(host: String): ByteArray {
    require(proxyHostname(host) == host)
    return "CONNECT $host:$INSTANCE_PORT HTTP/1.1\r\nHost: $host:$INSTANCE_PORT\r\n\r\n"
        .toByteArray(Charsets.US_ASCII)
}

private suspend fun readConnectAnswer(receive: RecvStream): ByteArray {
    val answer = ArrayList<Byte>()
    while (answer.size < MAX_CONNECT_ANSWER_BYTES) {
        val chunk = receive.read((MAX_CONNECT_ANSWER_BYTES - answer.size).toUInt())
        if (chunk.isEmpty()) throw IOException("Direct ingress closed before CONNECT")
        chunk.forEach(answer::add)
        connectAnswerPrefix(answer.toByteArray())?.let { return it }
    }
    throw IOException("CONNECT response head is too large")
}

internal fun connectAnswerPrefix(answer: ByteArray): ByteArray? {
    val end = answer.headerEnd()
    if (end < 0) return null
    val lineEnd = answer.indexOfCrlf()
    if (lineEnd < 0) throw IOException("Malformed CONNECT response")
    val status = answer.copyOfRange(0, lineEnd).toString(Charsets.US_ASCII)
    if (status != "HTTP/1.1 200" && !status.startsWith("HTTP/1.1 200 ")) {
        throw IOException("Direct ingress refused CONNECT")
    }
    return answer.copyOfRange(end, answer.size)
}

private fun ByteArray.headerEnd(): Int {
    for (index in 3 until size) {
        if (this[index - 3] == '\r'.code.toByte() && this[index - 2] == '\n'.code.toByte() &&
            this[index - 1] == '\r'.code.toByte() && this[index] == '\n'.code.toByte()
        ) return index + 1
    }
    return -1
}

private fun ByteArray.indexOfCrlf(): Int {
    for (index in 1 until size) {
        if (this[index - 1] == '\r'.code.toByte() && this[index] == '\n'.code.toByte()) return index - 1
    }
    return -1
}

private fun LanAddress.socketAddress(): String = if (':' in host) "[$host]:$port" else "$host:$port"

private fun Connection.closeQuietly() {
    try {
        close(0, byteArrayOf())
    } catch (_: Exception) {
        // Dropping the endpoint below is the final transport cleanup.
    }
}

private object IrohEndpointCleanup {
    private val executor = Executors.newCachedThreadPool { task ->
        Thread(task, "avibe-iroh-cleanup").apply { isDaemon = true }
    }

    fun later(endpoint: Endpoint) {
        executor.execute { now(endpoint) }
    }

    fun now(endpoint: Endpoint) {
        try {
            runBlocking { withTimeout(ENDPOINT_SHUTDOWN_TIMEOUT_MILLIS) { endpoint.shutdown() } }
        } catch (_: Exception) {
            // Closing the generated wrapper below still releases the native handle.
        } catch (_: LinkageError) {
            // Native teardown must not prevent the public tunnel fallback.
        } finally {
            endpoint.close()
        }
    }
}

private const val BIND_TIMEOUT_MILLIS = 2_000L
private const val CONNECT_TIMEOUT_MILLIS = 1_500L
private const val STREAM_CONNECT_TIMEOUT_MILLIS = 1_000L
private const val ENDPOINT_SHUTDOWN_TIMEOUT_MILLIS = 2_000L
private const val MAX_CONNECT_ANSWER_BYTES = 4 * 1024
