package bot.avibe.android.direct.proxy

import java.io.Closeable
import java.io.IOException
import java.io.InputStream
import java.io.OutputStream
import java.net.InetAddress
import java.net.InetSocketAddress
import java.net.ServerSocket
import java.net.Socket
import java.util.Locale
import java.util.concurrent.ExecutionException
import java.util.concurrent.Executors
import java.util.concurrent.RejectedExecutionException
import java.util.concurrent.ScheduledFuture
import java.util.concurrent.ScheduledThreadPoolExecutor
import java.util.concurrent.TimeUnit

/** A raw byte stream. Closing it must promptly unblock both directions. */
internal interface DuplexConnection : Closeable {
    val input: InputStream
    val output: OutputStream
    fun shutdownOutput()
}

/** Opens a verified stream off the UI thread. Implementations must bound dialing time. */
internal fun interface DirectCandidateDialer {
    fun open(host: String, port: Int): DuplexConnection?
}

internal class SocketConnection(private val socket: Socket) : DuplexConnection {
    override val input: InputStream get() = socket.getInputStream()
    override val output: OutputStream get() = socket.getOutputStream()
    override fun shutdownOutput() = socket.shutdownOutput()
    override fun close() = socket.close()
}

internal const val INSTANCE_PORT = 443
private const val MAX_HEADER_BYTES = 8192
private const val HEADER_TIMEOUT_MS = 5000
private const val MAX_CONNECTIONS = 64
private val dnsLabel = Regex("[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
private val numericLabel = Regex("[0-9]+|0x[0-9a-f]*")

internal fun proxyHostname(host: String): String? {
    val canonical = host.lowercase(Locale.ROOT)
    val labels = canonical.removeSuffix(".").split('.')
    return canonical.takeIf {
        host.all { char -> char <= '\u007f' } && canonical.length <= 253 && labels.size >= 2 &&
            labels.all(dnsLabel::matches) && !numericLabel.matches(labels.last())
    }
}

internal class ConnectProxy(
    hostname: String,
    private val directDialer: DirectCandidateDialer,
    private val publicDialer: DirectCandidateDialer = PublicOriginDialer(),
    private val halfCloseGraceMillis: Long = 30_000,
    private val maxConnections: Int = MAX_CONNECTIONS,
) : Closeable {
    private val host = requireNotNull(proxyHostname(hostname))
    private val server = ServerSocket().apply {
        try {
            bind(InetSocketAddress(InetAddress.getByAddress(byteArrayOf(127, 0, 0, 1)), 0))
        } catch (e: Exception) {
            closeQuietly()
            throw e
        }
    }
    val port: Int get() = server.localPort
    private val workers = Executors.newCachedThreadPool { task ->
        Thread(task, "avibe-instance-proxy").apply { isDaemon = true }
    }
    private val deadlines = ScheduledThreadPoolExecutor(1) { task ->
        Thread(task, "avibe-instance-proxy-deadline").apply { isDaemon = true }
    }.apply {
        removeOnCancelPolicy = true
        executeExistingDelayedTasksAfterShutdownPolicy = false
    }
    private val tunnels = mutableSetOf<Tunnel>()
    // Called once, when a retired listener's last admitted tunnel has finished.
    private var onDrained: (() -> Unit)? = null

    init {
        workers.execute(::accept)
    }

    private fun accept() {
        try {
            while (!server.isClosed) {
                val tunnel = Tunnel(server.accept())
                synchronized(tunnels) {
                    if (server.isClosed || tunnels.size >= maxConnections) {
                        tunnel.close()
                    } else {
                        tunnels.add(tunnel)
                        workers.execute {
                            try {
                                handle(tunnel)
                            } finally {
                                tunnel.close()
                                synchronized(tunnels) {
                                    tunnels.remove(tunnel)
                                    shutdownIfDrained()
                                }
                            }
                        }
                    }
                }
            }
        } catch (_: IOException) {
            if (!server.isClosed) close()
        }
    }

    private fun handle(tunnel: Tunnel) {
        val client = tunnel.client
        try {
            client.soTimeout = HEADER_TIMEOUT_MS
            // Keep this same stream for the relay: it can already hold TLS bytes.
            val input = client.getInputStream().buffered()
            val output = client.getOutputStream()
            if (!admits(readRequestLine(input))) {
                output.write("HTTP/1.1 403 Forbidden\r\nConnection: close\r\n\r\n".toByteArray())
                return
            }
            synchronized(tunnels) {
                if (server.isClosed || client.isClosed) return
                tunnel.admitted = true
            }
            client.soTimeout = 0
            val upstream = try {
                directDialer.open(host, INSTANCE_PORT)
            } catch (e: InterruptedException) {
                throw e
            } catch (_: Exception) {
                // A direct candidate can disappear while opening its stream.
                null
            } ?: if (client.isClosed) null else publicDialer.open(host, INSTANCE_PORT)
            if (upstream == null) {
                output.write("HTTP/1.1 502 Bad Gateway\r\nConnection: close\r\n\r\n".toByteArray())
                return
            }
            if (!tunnel.attach(upstream)) return
            val upstreamInput = upstream.input
            val upstreamOutput = upstream.output
            output.write("HTTP/1.1 200 Connection Established\r\n\r\n".toByteArray())
            val upload = workers.submit { tunnel.relay(input, upstreamOutput, upstream::shutdownOutput) }
            tunnel.relay(upstreamInput, output, client::shutdownOutput)
            upload.get()
        } catch (_: IOException) {
            // The peer disconnected or the handshake exceeded its bounds.
        } catch (_: RejectedExecutionException) {
            // The route was closed before the second relay direction started.
        } catch (_: ExecutionException) {
            // Relay worker failure is confined to this tunnel.
        } catch (_: RuntimeException) {
            // Resolver or socket setup failure must not escape the worker.
        } catch (_: InterruptedException) {
            Thread.currentThread().interrupt()
        }
    }

    private fun admits(line: String?): Boolean {
        val parts = line?.split(' ') ?: return false
        return parts.size == 3 && parts[0] == "CONNECT" &&
            parts[1].lowercase(Locale.ROOT) == "$host:$INSTANCE_PORT" &&
            (parts[2] == "HTTP/1.1" || parts[2] == "HTTP/1.0")
    }

    override fun close() {
        synchronized(tunnels) {
            server.closeQuietly()
            tunnels.forEach(Tunnel::close)
            workers.shutdownNow()
            deadlines.shutdownNow()
        }
    }

    /** Remove the listening socket; already admitted traffic may finish using this proxy. */
    fun stopAccepting(drained: () -> Unit) {
        synchronized(tunnels) {
            onDrained = drained
            server.closeQuietly()
            tunnels.filterNot { it.admitted }.forEach(Tunnel::close)
            shutdownIfDrained()
        }
    }

    private fun shutdownIfDrained() {
        if (server.isClosed && tunnels.isEmpty()) {
            workers.shutdown()
            deadlines.shutdown()
            onDrained?.invoke()
            onDrained = null
        }
    }

    /** Keep accepting fallback connections while retiring the current tunnels. */
    fun retireConnections() {
        synchronized(tunnels) {
            tunnels.forEach(Tunnel::close)
        }
    }

    private inner class Tunnel(val client: Socket) : Closeable {
        // Guarded by the listener's tunnels monitor.
        var admitted = false
        private var upstream: DuplexConnection? = null
        private var halfCloseDeadline: ScheduledFuture<*>? = null

        @Synchronized
        fun attach(connection: DuplexConnection): Boolean {
            if (client.isClosed) {
                connection.closeQuietly()
                return false
            }
            upstream = connection
            return true
        }

        fun relay(input: InputStream, output: OutputStream, finish: () -> Unit) {
            try {
                val buffer = ByteArray(16 * 1024)
                while (true) {
                    val size = input.read(buffer)
                    if (size == -1) break
                    output.write(buffer, 0, size)
                    output.flush()
                }
                beginHalfClose()
                finish()
            } catch (_: Exception) {
                // A failed direction must unblock the other one as well.
                close()
            }
        }

        @Synchronized
        private fun beginHalfClose() {
            if (!client.isClosed && halfCloseDeadline == null) {
                halfCloseDeadline = deadlines.schedule({ close() }, halfCloseGraceMillis, TimeUnit.MILLISECONDS)
            }
        }

        @Synchronized
        override fun close() {
            halfCloseDeadline?.cancel(false)
            halfCloseDeadline = null
            client.closeQuietly()
            upstream?.closeQuietly()
            upstream = null
        }
    }
}

private fun readRequestLine(input: InputStream): String? {
    val header = ByteArray(MAX_HEADER_BYTES)
    val deadline = System.nanoTime() + TimeUnit.MILLISECONDS.toNanos(HEADER_TIMEOUT_MS.toLong())
    var lineEnd = -1
    for (index in header.indices) {
        if (System.nanoTime() >= deadline) return null
        val byte = input.read()
        if (byte == -1) return null
        header[index] = byte.toByte()
        if (index > 0 && header[index - 1] == '\r'.code.toByte() && byte == '\n'.code) {
            if (lineEnd == -1) lineEnd = index - 1
            if (index >= 3 && header[index - 3] == '\r'.code.toByte() && header[index - 2] == '\n'.code.toByte()) {
                return String(header, 0, lineEnd, Charsets.US_ASCII)
            }
        }
    }
    return null
}

private fun Closeable.closeQuietly() {
    try {
        close()
    } catch (_: Exception) {
        // Closing one side must not prevent closing the other side.
    }
}
