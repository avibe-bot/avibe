package bot.avibe.android

import android.content.Context
import android.content.res.Configuration
import android.view.ContextThemeWrapper

/** The theme chosen in the Workbench. It also holds for the App's own pages and screens; SYSTEM follows the phone. */
internal enum class ChosenTheme(val value: String?) {
    SYSTEM(null), LIGHT("light"), DARK("dark");

    /** Resources and views in this theme, whatever the phone is set to. */
    fun wrap(context: Context): Context = if (this == SYSTEM) context else {
        ContextThemeWrapper(context, R.style.AvibeTheme).apply {
            applyOverrideConfiguration(Configuration().apply {
                fontScale = 0f // Leave the phone's text size alone; a new Configuration would reset it to 1.
                uiMode = if (this@ChosenTheme == DARK) Configuration.UI_MODE_NIGHT_YES else Configuration.UI_MODE_NIGHT_NO
            })
        }
    }

    /** The bundled page in this theme from its first frame, the way the Web UI marks an explicit choice. */
    fun applyTo(page: String): String = if (value == null) page else {
        check("<html" in page)
        page.replaceFirst("<html", "<html data-theme=\"$value\"")
    }

    companion object {
        fun of(value: String?) = entries.firstOrNull { it.value == value } ?: SYSTEM
    }
}
