package bot.avibe.android.direct.proxy

import java.io.IOException
import java.net.InetAddress
import java.net.InetSocketAddress
import java.net.Proxy
import java.net.Socket
import java.util.concurrent.TimeUnit

internal class PublicOriginDialer(
    private val resolve: (String) -> Array<InetAddress> = InetAddress::getAllByName,
    private val connect: (InetAddress, Int, Int) -> DuplexConnection = ::connectSocket,
) : DirectCandidateDialer {
    override fun open(host: String, port: Int): DuplexConnection? {
        val addresses = try {
            resolve(host)
        } catch (_: IOException) {
            return null
        }
        val deadline = System.nanoTime() + TimeUnit.SECONDS.toNanos(6)
        for (address in addresses) {
            if (!isPublic(address)) continue
            val remaining = TimeUnit.NANOSECONDS.toMillis(deadline - System.nanoTime())
            if (remaining <= 0 || Thread.currentThread().isInterrupted) break
            try {
                // Connect to the validated address without a second DNS lookup or proxy.
                return connect(address, port, minOf(remaining, 2000L).toInt())
            } catch (_: IOException) {
                // A public address can be unreachable on this network. Try another answer.
            }
        }
        return null
    }
}

private fun connectSocket(address: InetAddress, port: Int, timeout: Int): DuplexConnection {
    val socket = Socket(Proxy.NO_PROXY)
    try {
        socket.connect(InetSocketAddress(address, port), timeout)
        return SocketConnection(socket)
    } catch (e: IOException) {
        socket.close()
        throw e
    }
}

private fun isPublic(address: InetAddress): Boolean {
    val bytes = address.address
    if (bytes.size == 4) return isPublicV4(bytes, 0)

    // Honor DNS64's well-known prefix only when its embedded IPv4 address is public.
    val nat64 = byteArrayOf(0x00, 0x64, 0xff.toByte(), 0x9b.toByte(), 0, 0, 0, 0, 0, 0, 0, 0)
    if (nat64.indices.all { bytes[it] == nat64[it] }) return isPublicV4(bytes, 12)

    // Only global unicast, excluding special-purpose and transition prefixes.
    val a = bytes[0].toInt() and 0xff
    val b = bytes[1].toInt() and 0xff
    val c = bytes[2].toInt() and 0xff
    val d = bytes[3].toInt() and 0xff
    return a in 0x20..0x3f &&
        !(a == 0x20 && b == 0x01 && (c < 2 || c == 0x0d && d == 0xb8)) &&
        !(a == 0x20 && b == 0x02) && !(a == 0x3f && b == 0xff && c < 0x10)
}

private fun isPublicV4(bytes: ByteArray, offset: Int): Boolean {
    val a = bytes[offset].toInt() and 0xff
    val b = bytes[offset + 1].toInt() and 0xff
    val c = bytes[offset + 2].toInt() and 0xff
    return a in 1..223 && a != 10 && a != 127 &&
        !(a == 100 && b in 64..127) && !(a == 169 && b == 254) && !(a == 172 && b in 16..31) &&
        !(a == 192 && (b == 168 || b == 0 && (c == 0 || c == 2) || b == 88 && c == 99)) &&
        // Android VPNs commonly synthesize the benchmark range for a fixed, TLS-authenticated hostname.
        !(a == 198 && b == 51 && c == 100) && !(a == 203 && b == 0 && c == 113)
}
