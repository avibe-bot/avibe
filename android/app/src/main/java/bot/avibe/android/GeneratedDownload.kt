package bot.avibe.android

import java.util.Base64

/** Holds one bounded file in memory until its owning document opens the system picker. */
internal class GeneratedDownload private constructor(
    val id: String,
    val name: String,
    val mime: String,
    val bytes: ByteArray,
) {
    private var received = 0
    val complete get() = received == bytes.size

    fun append(offset: Int, base64: String): Boolean {
        if (offset != received || base64.length !in 4..MAX_ENCODED_CHUNK || base64.length % 4 != 0) return false
        val chunk = try {
            Base64.getDecoder().decode(base64)
        } catch (_: IllegalArgumentException) {
            return false
        }
        if (chunk.isEmpty() || chunk.size > bytes.size - received) return false
        chunk.copyInto(bytes, received)
        received += chunk.size
        return true
    }

    companion object {
        const val MAX_BYTES = 4 * 1024 * 1024
        private const val MAX_ENCODED_CHUNK = 12_000
        private val transferId = Regex("[a-f0-9]{32}")

        fun begin(id: String, filename: String, mime: String, size: Int): GeneratedDownload? {
            if (!transferId.matches(id) || size !in 0..MAX_BYTES || filename.length !in 1..240 ||
                filename.toByteArray().size > 240 || mime.length !in 1..127 || '*' in mime || !isMimeType(mime)
            ) return null
            return GeneratedDownload(id, safeDownloadName(filename), mime, ByteArray(size))
        }
    }
}
