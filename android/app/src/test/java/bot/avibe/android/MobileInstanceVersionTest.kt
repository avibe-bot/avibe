package bot.avibe.android

import org.junit.Assert.assertEquals
import org.junit.Test

class MobileInstanceVersionTest {
    @Test
    fun onlyUsableOptionalCatalogVersionsAreProjected() {
        val samples = listOf(
            null to null, 42 to null, " \uFEFF3.2.15rc45 " to "3.2.15rc45",
            "3.2.15-rc.45" to "3.2.15-rc.45", " " to null,
            "3.2.\u001B15" to null, "3.2.\u200B15" to null, "3.2.15\u0085" to null,
            "3".repeat(81) to null,
        )
        for ((input, expected) in samples) {
            assertEquals(expected, displayInstanceVersion(input))
        }
    }
}
