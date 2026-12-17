package bot.avibe.android

import org.junit.Assert.assertArrayEquals
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test
import java.util.Base64

class GeneratedDownloadTest {
    private val id = "a".repeat(32)

    @Test fun reassemblesExactBytesAcrossChunks() {
        val data = "\uFEFF日期,🤖\r\n2026-12-18,123".toByteArray()
        val file = requireNotNull(GeneratedDownload.begin(id, "用量🤖.csv", "text/csv", data.size))
        assertEquals("用量🤖.csv", file.name)
        assertEquals("text/csv", file.mime)
        // Split inside a Unicode character. The bridge combines bytes, not text.
        assertTrue(file.append(0, encode(data.copyOfRange(0, 4))))
        assertFalse(file.complete)
        assertTrue(file.append(4, encode(data.copyOfRange(4, data.size))))
        assertTrue(file.complete)
        assertArrayEquals(data, file.bytes)
    }

    @Test fun rejectsBadOffsetsEncodingAndOversizedChunks() {
        val file = requireNotNull(GeneratedDownload.begin(id, "file.bin", "application/octet-stream", 9_001))
        assertFalse(file.append(1, "YQ=="))
        assertFalse(file.append(0, "a?=="))
        assertFalse(file.append(0, encode(ByteArray(9_001))))
        assertTrue(file.append(0, encode(ByteArray(9_000))))
        assertFalse(file.append(0, "YQ=="))
        assertFalse(file.append(9_000, "YWE="))
        assertFalse(file.complete)
        assertTrue(file.append(9_000, "YQ=="))
        assertTrue(file.complete)
    }

    @Test fun validatesMetadataBeforeAllocating() {
        assertNull(GeneratedDownload.begin(id, "file", "text/plain", GeneratedDownload.MAX_BYTES + 1))
        assertNull(GeneratedDownload.begin(id, "file", "text/plain", -1))
        assertNull(GeneratedDownload.begin("wrong", "file", "text/plain", 0))
        assertNull(GeneratedDownload.begin(id, "file", "text/*", 0))
        assertNull(GeneratedDownload.begin(id, "file", "text/plain\r\nother: type", 0))
        assertNull(GeneratedDownload.begin(id, "长".repeat(81), "text/plain", 0))
        val empty = GeneratedDownload.begin(id, "../path\\file\u202e.csv", "text/csv", 0)
        assertNotNull(empty)
        assertEquals(".._path_file_.csv", empty?.name)
        assertTrue(requireNotNull(empty).complete)
    }

    private fun encode(bytes: ByteArray) = Base64.getEncoder().encodeToString(bytes)
}
