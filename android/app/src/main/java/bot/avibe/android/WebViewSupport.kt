package bot.avibe.android

private const val MINIMUM_CHROMIUM_MAJOR = 111
private val chromiumMajor = Regex("""(?:^|\s)Chrome/([1-9][0-9]*)(?=\.|\s|$)""")

internal fun webViewNoticeKey(userAgent: String?): String? {
    val major = userAgent?.let(chromiumMajor::find)?.groupValues?.get(1)?.toIntOrNull() ?: return null
    return if (major < MINIMUM_CHROMIUM_MAJOR) "chromium_${major}_acknowledged" else null
}
