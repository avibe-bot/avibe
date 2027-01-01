package bot.avibe.android

private const val MINIMUM_CHROMIUM_MAJOR = 111
/** CSS cascade layers. Without them the bundled sign-in page has no layout and its buttons lie off the screen. */
private const val SIGN_IN_CHROMIUM_MAJOR = 99
private val chromiumMajor = Regex("""(?:^|\s)Chrome/([1-9][0-9]*)(?=\.|\s|$)""")

private fun chromiumMajorOf(userAgent: String?): Int? =
    userAgent?.let(chromiumMajor::find)?.groupValues?.get(1)?.toIntOrNull()

internal fun webViewCannotSignIn(userAgent: String?): Boolean =
    chromiumMajorOf(userAgent)?.let { it < SIGN_IN_CHROMIUM_MAJOR } == true

internal fun webViewNoticeKey(userAgent: String?): String? {
    val major = chromiumMajorOf(userAgent) ?: return null
    return if (major < MINIMUM_CHROMIUM_MAJOR) "chromium_${major}_acknowledged" else null
}
