package bot.avibe.android.direct.rendezvous

import android.util.JsonReader
import android.util.JsonToken
import java.io.IOException
import java.io.StringReader

internal data class Candidate(val kind: String?, val address: String?)

/** Wire fields only. All bindings and the lease are checked by LanRendezvous. */
internal data class RendezvousAnswer(
    val version: Long?,
    val status: String?,
    val instanceId: String?,
    val hostname: String?,
    val generation: String?,
    val issuedAt: Long?,
    val expiresAt: Long?,
    val alpn: String?,
    val serverEndpointId: String?,
    val addresses: List<Candidate>?,
    val clientEndpointId: String?,
    val admittedUntil: Long?,
) {
    companion object {
        fun decode(text: String): RendezvousAnswer? = try {
            JsonReader(StringReader(text)).use { reader ->
                val fields = reader.fields()
                if (reader.peek() != JsonToken.END_DOCUMENT) return null
                val client = fields["client"] as? Fields
                val endpoint = fields["endpoint"] as? Fields
                RendezvousAnswer(
                    version = fields["version"] as? Long,
                    status = fields["status"] as? String,
                    instanceId = fields["instance_id"] as? String,
                    hostname = fields["hostname"] as? String,
                    generation = fields["generation"] as? String,
                    issuedAt = fields["issued_at"] as? Long,
                    expiresAt = fields["expires_at"] as? Long,
                    alpn = fields["alpn"] as? String,
                    serverEndpointId = endpoint?.get("id") as? String,
                    addresses = endpoint?.addresses,
                    clientEndpointId = client?.get("endpoint_id") as? String,
                    admittedUntil = client?.get("admitted_until") as? Long,
                )
            }
        } catch (_: IOException) {
            null
        } catch (_: IllegalStateException) {
            null
        }
    }
}

private class Fields : HashMap<String, Any?>() {
    var addresses: List<Candidate>? = null
}

// JsonReader's nextString/nextLong coerce numbers and strings. Check tokens first and
// never round a fractional or out-of-range timestamp. Skip unknown fields without recursion.
private fun JsonReader.fields(depth: Int = 0): Fields {
    val result = Fields()
    beginObject()
    while (hasNext()) {
        val name = nextName()
        if (name in result) throw IOException("Duplicate rendezvous field")
        result[name] = when {
            depth == 0 && name in setOf("client", "endpoint") -> fields(1)
            depth == 1 && name == "addresses" -> {
                val candidates = mutableListOf<Candidate>()
                beginArray()
                while (hasNext()) {
                    if (candidates.size == 8) throw IOException("Too many candidates")
                    if (peek() == JsonToken.BEGIN_OBJECT) {
                        val item = fields(2)
                        candidates.add(Candidate(item["kind"] as? String, item["address"] as? String))
                    } else {
                        skipValue()
                        candidates.add(Candidate(null, null))
                    }
                }
                endArray()
                result.addresses = candidates
            }
            peek() == JsonToken.STRING -> nextString()
            peek() == JsonToken.NUMBER -> nextString().toLongOrNull()
            else -> skipValue()
        }
    }
    endObject()
    return result
}
