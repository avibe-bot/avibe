package bot.avibe.android

import org.junit.Assert.assertEquals
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Test

class DownloadTargetTest {
    private val instance = requireNotNull(WebOrigin.configured("https://instance.example"))

    @Test fun keepsTheOriginAndConcreteContentType() {
        val url = "https://instance.example/api/files/content?download=1"
        val target = DownloadTarget.create(instance, url, "text/plain; charset=utf-8", false)
        assertEquals(url, target?.url)
        assertEquals("text/plain", target?.mime)
        for (other in listOf(
            "http://instance.example/api/file",
            "https://instance.example:8443/api/file",
            "https://instance.example.invalid/api/file",
            "https://user@instance.example/api/file",
            "blob:https://instance.example/file",
        )) assertNull(DownloadTarget.create(instance, other, "text/plain", false))
        assertNull(DownloadTarget.create(instance, url, "text/*", false))
        assertNull(DownloadTarget.create(instance, url, "text/plain\r\nOther: value", false))
    }

    @Test fun limitsCleartextToTheLocalFixture() {
        val local = requireNotNull(WebOrigin.fromUrl("http://127.0.0.1:48651"))
        val remote = requireNotNull(WebOrigin.fromUrl("http://instance.example"))
        assertNotNull(DownloadTarget.create(local, "${local.url}/download", "application/pdf", true))
        assertNull(DownloadTarget.create(local, "${local.url}/download", "application/pdf", false))
        assertNull(DownloadTarget.create(remote, "${remote.url}/download", "application/pdf", true))
    }

    @Test fun keepsUnicodeNamesAndRemovesDirectorySeparators() {
        assertEquals("résumé.pdf", safeDownloadName("résumé.pdf"))
        assertEquals("a_b_c.txt", safeDownloadName("a/b\\c.txt"))
        assertEquals("download", safeDownloadName(".."))
    }
}
