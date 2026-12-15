package bot.avibe.android

import org.junit.Assert.assertArrayEquals
import org.junit.Test

class VoicePcmTest {
    @Test fun `encodes only the captured prefix of a partial buffer`() {
        val samples = shortArrayOf(0x1234, -2, Short.MIN_VALUE, 0x3456)
        assertArrayEquals(
            byteArrayOf(0x34, 0x12, -2, -1, 0, -128),
            pcm16LittleEndian(samples, count = 3),
        )
    }
}
