package bot.avibe.android

internal class DownloadTarget private constructor(val url: String, val mime: String) {
    companion object {
        fun create(origin: WebOrigin, url: String, mime: String?, localFixture: Boolean): DownloadTarget? {
            if (WebOrigin.fromUrl(url) != origin) return null
            if (origin.scheme != "https" && !(localFixture && origin.host == "127.0.0.1")) return null
            val contentType = mime?.substringBefore(';')?.trim()?.takeIf(::isMimeType) ?: return null
            if ('*' in contentType) return null
            return DownloadTarget(url, contentType)
        }
    }
}

private val mediaType = Regex("[A-Za-z0-9!#$&^_.+*-]+/[A-Za-z0-9!#$&^_.+*-]+")

internal fun isMimeType(value: String) = mediaType.matches(value)

internal fun safeDownloadName(value: String): String {
    val normalized = value.map { char ->
        if (char == '/' || char == '\\' || char.isISOControl() || Character.getType(char) == Character.FORMAT.toInt()) '_' else char
    }.joinToString("").trim()
    return normalized.takeIf { it.isNotEmpty() && it != "." && it != ".." } ?: "download"
}
