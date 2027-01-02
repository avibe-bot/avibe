package bot.avibe.android

import org.junit.Assert.assertEquals
import org.junit.Test

class ChosenThemeTest {
    @Test fun `only an explicit choice overrides the phone`() {
        assertEquals(ChosenTheme.DARK, ChosenTheme.of("dark"))
        assertEquals(ChosenTheme.LIGHT, ChosenTheme.of("light"))
        for (value in listOf(null, "", "system", "Dark", "sepia")) assertEquals(ChosenTheme.SYSTEM, ChosenTheme.of(value))
    }

    @Test fun `the bundled page carries the choice before anything is drawn`() {
        val page = "<!doctype html><html lang=\"en\"><head></head><body></body></html>"
        assertEquals(page.replace("<html ", "<html data-theme=\"dark\" "), ChosenTheme.DARK.applyTo(page))
        assertEquals(page.replace("<html ", "<html data-theme=\"light\" "), ChosenTheme.LIGHT.applyTo(page))
        assertEquals(page, ChosenTheme.SYSTEM.applyTo(page))
    }
}
