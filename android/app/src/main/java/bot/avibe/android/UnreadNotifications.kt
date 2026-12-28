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

    fun permission(asked: Boolean): LocalNotificationPermission {
        if (Build.VERSION.SDK_INT >= 33 &&
            activity.checkSelfPermission(Manifest.permission.POST_NOTIFICATIONS) != PackageManager.PERMISSION_GRANTED
        ) {
            return if (asked) LocalNotificationPermission.DENIED else LocalNotificationPermission.NOT_DETERMINED
        }
        if (!manager.areNotificationsEnabled()) return LocalNotificationPermission.DENIED
        val channel = manager.getNotificationChannel(CHANNEL_ID)
        return if (channel?.importance == NotificationManager.IMPORTANCE_NONE) {
            LocalNotificationPermission.DENIED
        } else {
            LocalNotificationPermission.GRANTED
        }
    }

    fun set(count: Int, foreground: Boolean, notificationsEnabled: Boolean = true): Boolean {
        val action = state.set(count, foreground, notificationsEnabled)
        when (action) {
            UnreadNotificationState.Action.NONE -> Unit
            UnreadNotificationState.Action.CLEAR -> clear()
            UnreadNotificationState.Action.POST -> post(count, null)
        }
        return notificationsEnabled && count > 0
    }

    fun setSessions(
        counts: Map<String, Int>,
        foreground: Boolean,
        notificationsEnabled: Boolean = true,
    ): Boolean {
        if (current?.sessionId?.let { it !in counts } == true || counts.isEmpty()) clear()
        val replies = conversations.update(counts, notificationsEnabled) ?: return false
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

    fun clearAll() {
        clear()
        manager.cancel(TEST_NOTIFICATION_ID)
    }

    fun test(): Boolean =
        post(
            TEST_NOTIFICATION_ID,
            activity.getString(R.string.test_notification_title),
            activity.getString(R.string.test_notification_body),
            null,
        )

    fun reset() {
        state.reset()
        conversations.reset()
        clearAll()
    }

    @SuppressLint("MissingPermission") // The version-specific runtime grant is checked before posting.
    private fun post(count: Int, sessionId: String?) {
        val message = activity.resources.getQuantityString(R.plurals.reply_notification_body, count, count)
        post(NOTIFICATION_ID, activity.getString(R.string.reply_notification_channel), message, sessionId, count)
    }

    @SuppressLint("MissingPermission") // The version-specific runtime grant is checked before posting.
    private fun post(
        notificationId: Int,
        title: String,
        body: String,
        sessionId: String?,
        count: Int? = null,
    ): Boolean {
        if (Build.VERSION.SDK_INT >= 33 &&
            activity.checkSelfPermission(Manifest.permission.POST_NOTIFICATIONS) != PackageManager.PERMISSION_GRANTED
        ) return false
        if (!manager.areNotificationsEnabled()) return false
        if (manager.getNotificationChannel(CHANNEL_ID) == null) {
            manager.createNotificationChannel(NotificationChannel(
                CHANNEL_ID, activity.getString(R.string.reply_notification_channel), NotificationManager.IMPORTANCE_DEFAULT,
            ))
        }
        if (manager.getNotificationChannel(CHANNEL_ID)?.importance == NotificationManager.IMPORTANCE_NONE) return false
        val chat = sessionId?.let { OpenChat(UUID.randomUUID().toString(), it) }
        val intent = Intent(activity, if (chat == null) MainActivity::class.java else activity.javaClass)
            .addFlags(Intent.FLAG_ACTIVITY_CLEAR_TOP or Intent.FLAG_ACTIVITY_SINGLE_TOP)
        if (chat != null) {
            intent.action = OPEN_REPLY
            intent.putExtra(OPEN_TOKEN, chat.token)
        }
        val openApp = PendingIntent.getActivity(
            activity,
            notificationId,
            intent,
            PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_CANCEL_CURRENT,
        )
        val notification = Notification.Builder(activity, CHANNEL_ID)
            .setSmallIcon(android.R.drawable.stat_notify_chat)
            .setContentTitle(title)
            .setContentText(body)
            .setContentIntent(openApp)
            .setAutoCancel(true)
            .setOnlyAlertOnce(true)
            .setVisibility(Notification.VISIBILITY_PRIVATE)
            .apply { count?.let(::setNumber) }
            .build()
        manager.notify(notificationId, notification)
        if (notificationId == NOTIFICATION_ID) current = chat
        return true
    }

    private data class OpenChat(val token: String, val sessionId: String)

    companion object {
        const val OPEN_REPLY = "bot.avibe.android.OPEN_LOCAL_REPLY"
        private const val OPEN_TOKEN = "local_reply_token"
        private const val CHANNEL_ID = "unread_replies"
        private const val NOTIFICATION_ID = 1
        private const val TEST_NOTIFICATION_ID = 2
    }
}
