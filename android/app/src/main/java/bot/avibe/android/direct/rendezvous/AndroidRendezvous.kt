package bot.avibe.android.direct.rendezvous

import android.os.SystemClock
import android.webkit.CookieManager
import java.io.ByteArrayOutputStream
import java.net.URL
import javax.net.ssl.HttpsURLConnection

internal fun androidRendezvous(
    instanceId: String,
    hostname: String,
    clientEndpointId: String,
    cookies: CookieManager,
): LanRendezvous = LanRendezvous(
    instanceId, hostname, clientEndpointId, AndroidRendezvousHttp, cookies::getCookie, SystemClock::elapsedRealtime,
)

/** The account transport is scoped to the control plane. Use the selected instance's own HTTPS origin. */
internal object AndroidRendezvousHttp : RendezvousHttp {
    override fun post(request: RendezvousRequest): RendezvousAnswer? {
        val connection = URL(request.url).openConnection() as HttpsURLConnection
        try {
            connection.instanceFollowRedirects = false
            connection.useCaches = false
            connection.connectTimeout = 5_000
            connection.readTimeout = 5_000
            connection.requestMethod = "POST"
            request.headers.forEach(connection::setRequestProperty)
            connection.doOutput = true
            connection.outputStream.use { it.write(request.body.toByteArray()) }
            if (connection.responseCode != 200 || connection.url.toExternalForm() != request.url) return null
            val bytes = ByteArrayOutputStream()
            connection.inputStream.use { stream ->
                val buffer = ByteArray(4096)
                while (true) {
                    val count = stream.read(buffer)
                    if (count == -1) break
                    if (bytes.size() + count > 16 * 1024) return null
                    bytes.write(buffer, 0, count)
                }
            }
            return RendezvousAnswer.decode(bytes.toByteArray().decodeToString(throwOnInvalidSequence = true))
        } finally {
            connection.disconnect()
        }
    }
}
