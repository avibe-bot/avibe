package bot.avibe.android

import org.junit.Assert.assertEquals
import org.junit.Assert.assertNotEquals
import org.junit.Assert.assertNull
import org.junit.Test

class WebViewSupportTest {
    @Test fun `the Workbench notice begins below Chromium 111`() {
        assertEquals("chromium_110_acknowledged", webViewNoticeKey(webViewAgent("110.0.0.0")))
        assertNull(webViewNoticeKey(webViewAgent("111.0.0.0")))
        assertNull(webViewNoticeKey(webViewAgent("156.0.8078.4")))
    }

    @Test fun `acknowledgement follows the Chromium major across device and patch changes`() {
        val honor = "Mozilla/5.0 (Linux; Android 14; NTH-AN00 Build/HONORNTH-AN00; wv) " +
            "AppleWebKit/537.36 (KHTML, like Gecko) Version/4.0 Chrome/99.0.4844.88 Mobile Safari/537.36"
        assertEquals("chromium_99_acknowledged", webViewNoticeKey(honor))
        assertEquals(webViewNoticeKey(honor), webViewNoticeKey(webViewAgent("99.0.4844.94")))
        assertNotEquals(webViewNoticeKey(honor), webViewNoticeKey(webViewAgent("100.0.0.0")))
    }

    @Test fun `an unrecognized engine version leaves the notice hidden`() {
        for (userAgent in listOf(null, "", "Chromium/99.0.0.0", "VendorChrome/99.0.0.0", webViewAgent("99beta"))) {
            assertNull(webViewNoticeKey(userAgent))
        }
    }

    private fun webViewAgent(version: String) =
        "Mozilla/5.0 (Linux; Android 15; wv) Version/4.0 Chrome/$version Mobile Safari/537.36"
}
