package bot.avibe.android

/** The foreground count is the baseline for deduplicating the next background batch. */
internal class UnreadNotificationState {
    private var highWater: Int? = null

    enum class Action { NONE, CLEAR, POST }

    fun set(count: Int, foreground: Boolean): Action {
        val previous = highWater
        if (count == 0) {
            highWater = 0
            return Action.CLEAR
        }
        if (foreground || previous == null || count > previous) highWater = count
        return if (!foreground && previous != null && count > previous) Action.POST else Action.NONE
    }

    fun reset() {
        highWater = null
    }
}

internal fun parseUnreadCount(value: Any?): Int? = (value as? Number)?.toDouble()
    ?.takeIf { it.isFinite() }
    ?.coerceIn(0.0, Int.MAX_VALUE.toDouble())
    ?.toInt()
