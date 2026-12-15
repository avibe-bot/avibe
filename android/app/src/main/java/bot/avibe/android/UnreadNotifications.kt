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

internal class UnreadNotifications(private val activity: Activity) {
    private val manager by lazy { activity.getSystemService(NotificationManager::class.java) }
    private val state = UnreadNotificationState()

    fun set(count: Int, foreground: Boolean) {
        when (state.set(count, foreground)) {
            UnreadNotificationState.Action.NONE -> Unit
            UnreadNotificationState.Action.CLEAR -> clear()
            UnreadNotificationState.Action.POST -> post(count)
        }
    }

    fun clear() = manager.cancel(NOTIFICATION_ID)

    fun reset() {
        state.reset()
        clear()
    }

    @SuppressLint("MissingPermission") // The version-specific runtime grant is checked before posting.
    private fun post(count: Int) {
        if (Build.VERSION.SDK_INT >= 33 &&
            activity.checkSelfPermission(Manifest.permission.POST_NOTIFICATIONS) != PackageManager.PERMISSION_GRANTED
        ) return
        if (!manager.areNotificationsEnabled()) return
        if (manager.getNotificationChannel(CHANNEL_ID) == null) {
            manager.createNotificationChannel(NotificationChannel(
                CHANNEL_ID, activity.getString(R.string.reply_notification_channel), NotificationManager.IMPORTANCE_DEFAULT,
            ))
        }
        val intent = Intent(activity, MainActivity::class.java)
            .addFlags(Intent.FLAG_ACTIVITY_CLEAR_TOP or Intent.FLAG_ACTIVITY_SINGLE_TOP)
        val openApp = PendingIntent.getActivity(activity, 0, intent, PendingIntent.FLAG_IMMUTABLE)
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
    }

    private companion object {
        const val CHANNEL_ID = "unread_replies"
        const val NOTIFICATION_ID = 1
    }
}
