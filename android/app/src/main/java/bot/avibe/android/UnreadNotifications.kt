package bot.avibe.android

import android.Manifest
import android.annotation.SuppressLint
import android.app.Activity
import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.content.Intent
import android.content.pm.PackageManager
import android.os.Build
import java.util.UUID

internal class UnreadNotifications(private val activity: Activity) {
    private val manager by lazy { activity.getSystemService(NotificationManager::class.java) }
    private val state = UnreadNotificationState()
    private val conversations = UnreadConversationState()
    private var current: OpenChat? = null

    fun set(count: Int, foreground: Boolean): Boolean {
        val action = state.set(count, foreground)
        when (action) {
            UnreadNotificationState.Action.NONE -> Unit
            UnreadNotificationState.Action.CLEAR -> clear()
            UnreadNotificationState.Action.POST -> post(count, null)
        }
        return count > 0
    }

    fun setSessions(counts: Map<String, Int>, foreground: Boolean): Boolean {
        if (current?.sessionId?.let { it !in counts } == true || counts.isEmpty()) clear()
        val replies = conversations.update(counts) ?: return false
        if (!foreground) post(replies.count, replies.sessionId)
        return true
    }

    fun consumeRoute(intent: Intent): String? {
        val chat = current ?: return null
        if (intent.action != OPEN_REPLY || intent.getStringExtra(OPEN_TOKEN) != chat.token) return null
        clear()
        return "/chat/${chat.sessionId}"
    }

    fun clear() {
        current = null
        manager.cancel(NOTIFICATION_ID)
    }

    fun reset() {
        state.reset()
        conversations.reset()
        clear()
    }

    @SuppressLint("MissingPermission") // The version-specific runtime grant is checked before posting.
    private fun post(count: Int, sessionId: String?) {
        if (Build.VERSION.SDK_INT >= 33 &&
            activity.checkSelfPermission(Manifest.permission.POST_NOTIFICATIONS) != PackageManager.PERMISSION_GRANTED
        ) return
        if (!manager.areNotificationsEnabled()) return
        if (manager.getNotificationChannel(CHANNEL_ID) == null) {
            manager.createNotificationChannel(NotificationChannel(
                CHANNEL_ID, activity.getString(R.string.reply_notification_channel), NotificationManager.IMPORTANCE_DEFAULT,
            ))
        }
        val chat = sessionId?.let { OpenChat(UUID.randomUUID().toString(), it) }
        val intent = Intent(activity, if (chat == null) MainActivity::class.java else activity.javaClass)
            .addFlags(Intent.FLAG_ACTIVITY_CLEAR_TOP or Intent.FLAG_ACTIVITY_SINGLE_TOP)
        if (chat != null) {
            intent.action = OPEN_REPLY
            intent.putExtra(OPEN_TOKEN, chat.token)
        }
        val openApp = PendingIntent.getActivity(activity, 0, intent, PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_CANCEL_CURRENT)
        val message = activity.resources.getQuantityString(R.plurals.reply_notification_body, count, count)
        val notification = Notification.Builder(activity, CHANNEL_ID)
            .setSmallIcon(android.R.drawable.stat_notify_chat)
            .setContentTitle(activity.getString(R.string.reply_notification_channel))
            .setContentText(message)
            .setContentIntent(openApp)
            .setAutoCancel(true)
            .setOnlyAlertOnce(true)
            .setVisibility(Notification.VISIBILITY_PRIVATE)
            .setNumber(count)
            .build()
        manager.notify(NOTIFICATION_ID, notification)
        current = chat
    }

    private data class OpenChat(val token: String, val sessionId: String)

    companion object {
        const val OPEN_REPLY = "bot.avibe.android.OPEN_LOCAL_REPLY"
        private const val OPEN_TOKEN = "local_reply_token"
        private const val CHANNEL_ID = "unread_replies"
        private const val NOTIFICATION_ID = 1
    }
}
