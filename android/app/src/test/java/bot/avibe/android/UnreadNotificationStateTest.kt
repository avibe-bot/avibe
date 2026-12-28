package bot.avibe.android

import bot.avibe.android.UnreadNotificationState.Action.CLEAR
import bot.avibe.android.UnreadNotificationState.Action.NONE
import bot.avibe.android.UnreadNotificationState.Action.POST
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Test

class UnreadNotificationStateTest {
    private val state = UnreadNotificationState()

    @Test fun firstCountAndForegroundChangesAreSilent() {
        assertEquals(NONE, state.set(2, foreground = false))
        assertEquals(NONE, state.set(4, foreground = true))
        assertEquals(NONE, state.set(4, foreground = false))
        assertEquals(POST, state.set(5, foreground = false))
    }

    @Test fun backgroundPostsOnlyForAnIncreaseAndZeroClears() {
        assertEquals(CLEAR, state.set(0, foreground = true))
        assertEquals(POST, state.set(3, foreground = false))
        assertEquals(NONE, state.set(3, foreground = false))
        assertEquals(NONE, state.set(2, foreground = false))
        assertEquals(NONE, state.set(3, foreground = false))
        assertEquals(POST, state.set(4, foreground = false))
        assertEquals(CLEAR, state.set(0, foreground = false))
        assertEquals(POST, state.set(1, foreground = false))
    }

    @Test fun instanceResetDoesNotTreatExistingUnreadAsNew() {
        state.set(0, foreground = true)
        assertEquals(POST, state.set(2, foreground = false))
        state.reset()
        assertEquals(NONE, state.set(1, foreground = false))
        assertEquals(POST, state.set(2, foreground = false))
    }

    @Test fun readingSomeRepliesInTheForegroundLowersTheNextBackgroundBaseline() {
        state.set(0, foreground = true)
        assertEquals(POST, state.set(8, foreground = false))
        assertEquals(NONE, state.set(2, foreground = true))
        assertEquals(NONE, state.set(2, foreground = false))
        assertEquals(POST, state.set(3, foreground = false))
    }

    @Test fun disabledSnapshotsAdvanceTheBaselineWithoutPosting() {
        assertEquals(NONE, state.set(2, foreground = false))
        assertEquals(NONE, state.set(5, foreground = false, notificationsEnabled = false))
        assertEquals(POST, state.set(6, foreground = false))
        assertEquals(NONE, state.set(2, foreground = false, notificationsEnabled = false))
        assertEquals(POST, state.set(3, foreground = false))

        val conversations = UnreadConversationState()
        assertNull(conversations.update(mapOf("ses_a" to 2)))
        assertNull(conversations.update(
            mapOf("ses_a" to 5),
            notificationsEnabled = false,
        ))
        assertEquals(
            UnreadConversationState.NewReplies("ses_a", 1),
            conversations.update(mapOf("ses_a" to 6)),
        )
    }

    @Test fun countMatchesTheBridgeNumberContract() {
        assertEquals(0, parseUnreadCount(-1))
        assertEquals(2, parseUnreadCount(2.9))
        assertEquals(Int.MAX_VALUE, parseUnreadCount(Long.MAX_VALUE))
        assertNull(parseUnreadCount("1"))
        assertNull(parseUnreadCount(Double.NaN))
        assertNull(parseUnreadCount(Double.POSITIVE_INFINITY))
        assertNull(parseUnreadCount(null))
    }

    @Test fun openingAConversationDoesNotMaskAnIncreaseInAnother() {
        val conversations = UnreadConversationState()
        assertNull(conversations.update(mapOf("ses_a" to 3)))
        val next = mapOf("ses_b" to 2)
        assertEquals(UnreadConversationState.NewReplies("ses_b", 2), conversations.update(next))
        assertNull(conversations.update(next))
        assertNull(conversations.update(emptyMap()))
        assertEquals(UnreadConversationState.NewReplies("ses_b", 1), conversations.update(mapOf("ses_b" to 1)))
        conversations.reset()
        assertNull(conversations.update(next))
    }
}
