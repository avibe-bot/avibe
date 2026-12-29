package bot.avibe.android

import android.app.Activity
import android.app.Instrumentation
import android.os.Bundle
import bot.avibe.android.direct.IrohDirectLaunch
import bot.avibe.android.direct.connectHead
import bot.avibe.android.direct.rendezvous.LanAddress
import bot.avibe.android.direct.rendezvous.ValidatedLanOffer
import computer.iroh.Endpoint
import computer.iroh.EndpointId
import computer.iroh.EndpointOptions
import computer.iroh.IrohAndroid
import computer.iroh.RelayMode
import computer.iroh.SecretKey
import computer.iroh.presetMinimal
import java.io.IOException
import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicReference
import kotlinx.coroutines.CompletableDeferred
import kotlinx.coroutines.async
import kotlinx.coroutines.runBlocking
import kotlinx.coroutines.withTimeout

class IrohProbe : Instrumentation() {
    override fun onCreate(arguments: Bundle?) {
        super.onCreate(arguments)
        start()
    }

    override fun onStart() {
        IrohAndroid.installAndroidContext(targetContext.applicationContext)
        // RFC 8032 test vector 1 public key. No endpoint or socket is created.
        val publicKey = "d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a"
        EndpointId.fromString(publicKey).use { id ->
            check(id.toString() == publicKey)
        }
        SecretKey.generate().use { key ->
            val expected = key.public().use { it.toString() }
            val options = EndpointOptions(
                preset = presetMinimal(),
                secretKey = key.toBytes(),
                relayMode = RelayMode.disabled(),
            )
            val endpoint = try {
                runBlocking { withTimeout(2_000) { Endpoint.bind(options) } }
            } finally {
                options.destroy()
            }
            endpoint.use {
                check(it.id().use { id -> id.toString() } == expected)
                runBlocking { withTimeout(2_000) { it.shutdown() } }
            }
        }
        directRoundTrip()
        blockedReadCloseRoundTrip(closeConnection = false)
        blockedReadCloseRoundTrip(closeConnection = true)
        finish(Activity.RESULT_OK, Bundle().apply {
            putString("iroh", "context, endpoint bind, CONNECT, stream/connection close and read-after-close OK")
        })
    }

    private fun directRoundTrip() = runBlocking {
        val alpn = "avibe-direct/1"
        val serverOptions = EndpointOptions(
            preset = presetMinimal(),
            alpns = listOf(alpn.toByteArray()),
            relayMode = RelayMode.disabled(),
        )
        val server = try {
            withTimeout(2_000) { Endpoint.bind(serverOptions) }
        } finally {
            serverOptions.destroy()
        }
        server.use {
            val serverId = it.id().use { id -> id.toString() }
            val addresses = it.addr().use { address ->
                address.directAddresses().mapNotNull { socket -> LanAddress.admit("lan", socket) }
            }
            check(addresses.isNotEmpty())
            val accepted = async {
                withTimeout(4_000) {
                    checkNotNull(it.acceptNext()).use { incoming ->
                        incoming.accept().use { accepting ->
                            check(accepting.alpn().contentEquals(alpn.toByteArray()))
                            accepting.connect().use { connection ->
                                connection.acceptBi().use { stream ->
                                    val receive = stream.recv()
                                    val send = stream.send()
                                    try {
                                        val request = ArrayList<Byte>()
                                        while (!request.toByteArray().endsWithHeader()) {
                                            val chunk = receive.read((4096 - request.size).toUInt())
                                            check(chunk.isNotEmpty() && request.size + chunk.size <= 4096)
                                            chunk.forEach(request::add)
                                        }
                                        check(request.toByteArray().contentEquals(connectHead("probe-app.avibe.bot")))
                                        send.writeAll("HTTP/1.1 200 OK\r\n\r\ntls".toByteArray())
                                        send.finish()
                                    } finally {
                                        send.close()
                                        receive.close()
                                    }
                                }
                            }
                        }
                    }
                }
            }
            val launch = IrohDirectLaunch.create(targetContext)
            try {
                val offer = ValidatedLanOffer(
                    "probe", "probe-app.avibe.bot", launch.endpointId, serverId, "probe:1",
                    Long.MAX_VALUE, alpn, addresses, Long.MAX_VALUE,
                )
                val link = checkNotNull(launch.connect(offer))
                link.use {
                    check(it.remoteEndpointId == serverId)
                    val stream = checkNotNull(it.open("probe-app.avibe.bot", 443))
                    stream.use {
                        val prefix = ByteArray(3)
                        check(it.input.read(prefix) == prefix.size)
                        check(prefix.contentEquals("tls".toByteArray()))
                    }
                }
                accepted.await()
            } finally {
                launch.close()
            }
            withTimeout(2_000) { it.shutdown() }
        }
    }

    private fun blockedReadCloseRoundTrip(closeConnection: Boolean) = runBlocking {
        val alpn = "avibe-direct/1"
        val serverOptions = EndpointOptions(
            preset = presetMinimal(),
            alpns = listOf(alpn.toByteArray()),
            relayMode = RelayMode.disabled(),
        )
        val server = try {
            withTimeout(2_000) { Endpoint.bind(serverOptions) }
        } finally {
            serverOptions.destroy()
        }
        server.use {
            val serverId = it.id().use { id -> id.toString() }
            val addresses = it.addr().use { address ->
                address.directAddresses().mapNotNull { socket -> LanAddress.admit("lan", socket) }
            }
            check(addresses.isNotEmpty())
            val releaseServer = CompletableDeferred<Unit>()
            val accepted = async {
                withTimeout(4_000) {
                    checkNotNull(it.acceptNext()).use { incoming ->
                        incoming.accept().use { accepting ->
                            accepting.connect().use { connection ->
                                connection.acceptBi().use { stream ->
                                    val receive = stream.recv()
                                    val send = stream.send()
                                    try {
                                        val request = ArrayList<Byte>()
                                        while (!request.toByteArray().endsWithHeader()) {
                                            val chunk = receive.read((4096 - request.size).toUInt())
                                            check(chunk.isNotEmpty() && request.size + chunk.size <= 4096)
                                            chunk.forEach(request::add)
                                        }
                                        send.writeAll("HTTP/1.1 200 OK\r\n\r\n".toByteArray())
                                        releaseServer.await()
                                    } finally {
                                        send.close()
                                        receive.close()
                                    }
                                }
                            }
                        }
                    }
                }
            }
            val launch = IrohDirectLaunch.create(targetContext)
            try {
                val offer = ValidatedLanOffer(
                    "probe", "probe-app.avibe.bot", launch.endpointId, serverId, "probe:blocked",
                    Long.MAX_VALUE, alpn, addresses, Long.MAX_VALUE,
                )
                val link = checkNotNull(launch.connect(offer))
                link.use {
                    val stream = checkNotNull(it.open("probe-app.avibe.bot", 443))
                    val started = CountDownLatch(1)
                    val finished = CountDownLatch(1)
                    val answer = AtomicReference<Any?>()
                    val reader = Thread({
                        started.countDown()
                        try {
                            answer.set(stream.input.read())
                        } catch (error: Throwable) {
                            answer.set(error)
                        } finally {
                            finished.countDown()
                        }
                    }, "iroh-blocked-read")
                    reader.start()
                    check(started.await(1, TimeUnit.SECONDS))
                    Thread.sleep(100)
                    check(reader.isAlive)
                    if (closeConnection) link.close() else stream.close()
                    check(finished.await(2, TimeUnit.SECONDS))
                    check(answer.get() is IOException) { "Blocked read completed with ${answer.get()}" }
                    stream.close()
                    val afterClose = runCatching { stream.input.read() }.exceptionOrNull()
                    check(afterClose is IOException) { "A read started after close must fail" }
                    releaseServer.complete(Unit)
                    accepted.await()
                }
            } finally {
                launch.close()
                releaseServer.complete(Unit)
            }
            withTimeout(2_000) { it.shutdown() }
        }
    }

    private fun ByteArray.endsWithHeader(): Boolean =
        size >= 4 && copyOfRange(size - 4, size).contentEquals("\r\n\r\n".toByteArray())
}
