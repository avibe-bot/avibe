package bot.avibe.android.push

import android.Manifest
import android.annotation.SuppressLint
import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.net.Uri
import android.os.Build
import bot.avibe.android.MainActivity
import bot.avibe.android.BuildConfig
import bot.avibe.android.R
import bot.avibe.android.UnreadNotifications

internal class AndroidTray(private val context: Context) : PushTray {
    private val manager by lazy { context.getSystemService(NotificationManager::class.java) }
    override fun activeTags(): Set<String> = manager.activeNotifications.asSequence()
        .filter { it.id == ID }.mapNotNull { it.tag?.takeIf { tag -> tag.startsWith("push:") } }.toSet()

    override fun cancel(tag: String) = manager.cancel(tag, ID)

    @SuppressLint("MissingPermission") // The runtime grant and the user's channel setting are checked here.
    override fun show(tag: String, title: String, body: String, tap: String, quiet: Boolean): Boolean {
        if (Build.VERSION.SDK_INT >= 33 && context.checkSelfPermission(Manifest.permission.POST_NOTIFICATIONS) != PackageManager.PERMISSION_GRANTED) return false
        if (!manager.areNotificationsEnabled()) return false
        val channel = UnreadNotifications.CHANNEL_ID
        if (manager.getNotificationChannel(channel) == null) {
            manager.createNotificationChannel(NotificationChannel(channel, context.getString(R.string.reply_notification_channel),
                NotificationManager.IMPORTANCE_DEFAULT))
        }
        if (manager.getNotificationChannel(channel)?.importance == NotificationManager.IMPORTANCE_NONE) return false
        val intent = Intent(context, MainActivity::class.java).setAction(OPEN_PUSH)
            .setData(Uri.fromParts("avibe-push", tap, null)).addFlags(Intent.FLAG_ACTIVITY_CLEAR_TOP or Intent.FLAG_ACTIVITY_SINGLE_TOP)
        // The isolated fixture forces compatibility even on an API 35 WebView with profiles.
        if (BuildConfig.LOCAL_FIXTURE) intent.putExtra("fixture_compatibility", true)
        val open = PendingIntent.getActivity(context, ID, intent, PendingIntent.FLAG_IMMUTABLE)
        val notification = Notification.Builder(context, channel).setSmallIcon(android.R.drawable.stat_notify_chat)
            .setContentTitle(title).setContentText(body).setStyle(Notification.BigTextStyle().bigText(body))
            .setContentIntent(open).setOnlyAlertOnce(quiet).setVisibility(Notification.VISIBILITY_PRIVATE)
            .apply { if (quiet) setGroup("push-quiet").setGroupAlertBehavior(Notification.GROUP_ALERT_SUMMARY) }.build()
        manager.notify(tag, ID, notification)
        return true
    }

    companion object {
        const val OPEN_PUSH = "bot.avibe.android.OPEN_PUSH"
        private const val ID = 3
    }
}
