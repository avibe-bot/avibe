package bot.avibe.android

import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Test

class CompatibilityWebViewTest {
    @Test fun `account storage needs the restricted message channel and a real isolation mechanism`() {
        assertEquals(AccountStorage.UNAVAILABLE, accountStorage(messaging = false, profiles = true, sdk = 34))
        assertEquals(AccountStorage.PROFILE, accountStorage(messaging = true, profiles = true, sdk = 26))
        assertEquals(AccountStorage.PROCESS, accountStorage(messaging = true, profiles = false, sdk = 34))
        assertEquals(AccountStorage.UNAVAILABLE, accountStorage(messaging = true, profiles = false, sdk = 27))
    }

    @Test fun `bundled account script precedes the web module`() {
        val html = "<html><head><script type=\"module\" src=\"account.js\"></script></head></html>"
        val page = installBundledMobileBridge(html, "window.accountBridge = true;")
        assertTrue(page.indexOf("window.accountBridge") in 1 until page.indexOf("account.js"))
    }
}
