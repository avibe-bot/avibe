package bot.avibe.android

import org.json.JSONObject

/** The foreground count is the baseline for deduplicating the next background batch. */
internal class UnreadNotificationState {
    private var highWater: Int? = null

    enum class Action { NONE, CLEAR, POST }

    fun set(count: Int, foreground: Boolean, notificationsEnabled: Boolean = true): Action {
        val previous = highWater
        if (!notificationsEnabled) {
            highWater = count
            return Action.NONE
        }
        if (count == 0) {
            highWater = 0
            return Action.CLEAR
        }
        if (foreground || previous == null || count > previous) highWater = count
        return if (!foreground && previous != null && count > previous) {
            Action.POST
        } else {
            Action.NONE
        }
    }

    fun reset() {
        highWater = null
    }
}

internal fun parseUnreadCount(value: Any?): Int? = (value as? Number)?.toDouble()
    ?.takeIf { it.isFinite() }
    ?.coerceIn(0.0, Int.MAX_VALUE.toDouble())
    ?.toInt()

private val conversationId = Regex("[A-Za-z0-9_-]{1,128}")

internal fun parseUnreadSessions(counts: JSONObject): Map<String, Int>? = buildMap {
    for (id in counts.keys()) {
        if (!conversationId.matches(id)) return null
        val count = parseUnreadCount(counts.opt(id)) ?: return null
        if (count > 0) put(id, count)
    }
}

/** Compare whole snapshots so reading one conversation cannot mask a reply in another. */
internal class UnreadConversationState {
    private var previous: Map<String, Int>? = null

    fun update(counts: Map<String, Int>, notificationsEnabled: Boolean = true): NewReplies? {
        val before = previous
        previous = counts
        if (before == null || !notificationsEnabled) return null
        var total = 0L
        var largest = 0
        var target: String? = null
        for ((id, count) in counts) {
            val increase = count - (before[id] ?: 0)
            if (increase <= 0) continue
            total += increase
            if (increase > largest || (increase == largest && target?.let { id < it } == true)) {
                largest = increase
                target = id
            }
        }
        return target?.let { NewReplies(it, total.coerceAtMost(Int.MAX_VALUE.toLong()).toInt()) }
    }

    fun reset() { previous = null }

    data class NewReplies(val sessionId: String, val count: Int)
}
