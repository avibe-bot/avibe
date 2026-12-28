package bot.avibe.android.direct.rendezvous

/** Numeric host without brackets or a scope. The dialer receives the checked spelling. */
internal data class LanAddress(val host: String, val port: Int) {
    companion object {
        private val socket = Regex("(?:([0-9.]+)|\\[([0-9a-fA-F:]+)\\]):([1-9][0-9]{0,4})")
        private val octet = Regex("0|[1-9][0-9]{0,2}")

        fun admit(kind: String?, address: String?): LanAddress? {
            if (kind != "lan" || address == null || address.length > 64) return null
            val match = socket.matchEntire(address) ?: return null
            val port = match.groupValues[3].toInt()
            if (port > 65535) return null
            val host = match.groups[1]?.let { privateIpv4(it.value) }
                ?: match.groups[2]?.let { uniqueLocalIpv6(it.value) }
                ?: return null
            return LanAddress(host, port)
        }

        private fun privateIpv4(host: String): String? {
            val parts = host.split('.')
            if (parts.size != 4 || parts.any { !octet.matches(it) || it.toInt() > 255 }) return null
            val first = parts[0].toInt()
            val second = parts[1].toInt()
            return host.takeIf {
                first == 10 || (first == 172 && second in 16..31) || (first == 192 && second == 168)
            }
        }

        private fun uniqueLocalIpv6(host: String): String? {
            // Parse locally: InetAddress.getByName can fall back to DNS for a malformed literal.
            val halves = host.split("::")
            if (halves.size > 2) return null
            val left = halves.first().split(':')
            val right = halves.getOrNull(1)?.takeIf { it.isNotEmpty() }?.split(':').orEmpty()
            val missing = 8 - left.size - right.size
            if (halves.size == 1 && missing != 0) return null
            if (halves.size == 2 && missing <= 0) return null
            val groups = left + List(missing) { "0" } + right
            if (groups.any { it.length !in 1..4 }) return null
            val values = groups.map { it.toInt(16) }
            if (values.first() !in 0xfc00..0xfdff) return null
            return values.joinToString(":") { it.toString(16) }
        }
    }
}
