package bot.avibe.android.direct.rendezvous

import bot.avibe.android.WebOrigin
import java.io.IOException
import java.util.Collections

internal class ValidatedLanOffer(
    val instanceId: String,
    val hostname: String,
    val clientEndpointId: String,
    val serverEndpointId: String,
    val generation: String,
    val expiresAtEpochSeconds: Long,
    val alpn: String,
    addresses: List<LanAddress>,
    val deadlineElapsedMillis: Long,
) {
    val addresses: List<LanAddress> = Collections.unmodifiableList(ArrayList(addresses))
}

internal class RendezvousRequest(val url: String, val headers: Map<String, String>, val body: String)

internal fun interface RendezvousHttp {
    /** POST without redirects or caching. Return only a decoded HTTP 200 answer from this URL. */
    fun post(request: RendezvousRequest): RendezvousAnswer?
}

internal fun interface InstanceCookies {
    fun forUrl(url: String): String?
}

/** One client per selected instance and launch endpoint. Drop it on sign-out or selection change. */
internal class LanRendezvous(
    private val instanceId: String,
    private val hostname: String,
    private val clientEndpointId: String,
    private val http: RendezvousHttp,
    private val cookies: InstanceCookies,
    private val elapsedMillis: () -> Long,
) {
    private val origin = "https://$hostname"
    private val retired = mutableSetOf<String>()
    private var sequence = 0L
    private var current: ValidatedLanOffer? = null
    private var generation: String? = null

    init {
        require(instanceId.isNotBlank() && endpointId.matches(clientEndpointId))
        require(isManagedInstanceHost(hostname))
    }

    /** Blocking. A later request supersedes any earlier response, even if it finishes first. */
    fun fetch(): ValidatedLanOffer? {
        val ticket = synchronized(this) { ++sequence }
        val url = "$origin/api/direct/rendezvous"
        val cookie = cookies.forUrl(url) ?: return null
        if (cookie.any { it.code !in 32..126 }) return null
        val session = cookie.valueOf("__Host-vibe_remote_session") ?: return null
        val csrf = cookie.valueOf("vibe_csrf_token") ?: return null
        val request = RendezvousRequest(
            url,
            mapOf(
                "Origin" to origin,
                "Cookie" to "__Host-vibe_remote_session=$session; vibe_csrf_token=$csrf",
                "X-Vibe-CSRF-Token" to csrf,
                "Content-Type" to "application/json",
                "Cache-Control" to "no-store",
            ),
            """{"version":1,"client_endpoint_id":"$clientEndpointId"}""",
        )
        val sent = elapsedMillis()
        val answer = try {
            http.post(request)
        } catch (_: IOException) {
            null
        } ?: return null
        synchronized(this) {
            if (ticket != sequence) return null
            if (answer.version != 1L || answer.instanceId != instanceId || answer.hostname != hostname) return null
            if (answer.status == "unavailable") changeGeneration(null)
            if (answer.status != "ready") return null
            return validate(answer, sent)
        }
    }

    /** Check the identity supplied by the completed handshake at the point of use. */
    @Synchronized
    fun acceptsPeer(offer: ValidatedLanOffer, remoteEndpointId: String): Boolean =
        current === offer && remoteEndpointId == offer.serverEndpointId && elapsedMillis() < offer.deadlineElapsedMillis

    private fun validate(answer: RendezvousAnswer, sent: Long): ValidatedLanOffer? {
        val generation = answer.generation ?: return null
        if (generation.isBlank() || generation.toByteArray().size > 128 || generation in retired) return null
        if (answer.clientEndpointId != clientEndpointId || answer.alpn != ALPN) return null
        val server = answer.serverEndpointId ?: return null
        if (!endpointId.matches(server) || server == clientEndpointId) return null
        val issued = answer.issuedAt ?: return null
        val expires = answer.expiresAt ?: return null
        val admitted = answer.admittedUntil ?: return null
        if (issued < 0 || expires <= issued || admitted <= issued) return null
        // The instance and phone need not agree on wall time. Count from before the POST.
        val lifetime = minOf(expires - issued, admitted - issued, 300L) * 1000
        if (sent < 0 || sent > Long.MAX_VALUE - lifetime) return null
        val deadline = sent + lifetime
        if (elapsedMillis() !in sent until deadline) return null
        if (answer.addresses == null || answer.addresses.size > 8) return null
        val addresses = answer.addresses.mapNotNull { LanAddress.admit(it.kind, it.address) }
            .distinct().sortedWith(compareBy(LanAddress::host, LanAddress::port))
        // A ready answer with only global addresses or a relay also retires an earlier LAN route.
        if (this.generation == generation && current == null) return null
        changeGeneration(generation)
        val previous = current
        if (previous != null && (previous.serverEndpointId != server || previous.addresses != addresses)) return null
        if (addresses.isEmpty()) return null
        return ValidatedLanOffer(
            instanceId, hostname, clientEndpointId, server, generation, expires, ALPN, addresses, deadline,
        ).also { current = it }
    }

    private fun changeGeneration(next: String?) {
        if (generation == next) return
        generation?.let(retired::add)
        generation = next
        current = null
    }

    private fun String.valueOf(name: String): String? = split(';').map { it.trim() }
        .filter { it.startsWith("$name=") }.singleOrNull()?.substringAfter('=')
        ?.takeIf { it.isNotEmpty() && it.all { char -> char.code in 33..126 && char !in "\",;\\" } }

    private companion object {
        const val ALPN = "avibe-direct/1"
        val endpointId = Regex("[0-9a-f]{64}")
    }
}

private val managedHost = Regex("[a-z0-9][a-z0-9-]{0,58}-app\\.avibe\\.bot")

internal fun isManagedInstanceHost(hostname: String): Boolean {
    val origin = "https://$hostname"
    return managedHost.matches(hostname) && WebOrigin.configured(origin)?.url == origin
}
