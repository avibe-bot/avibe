package bot.avibe.android.push

import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent
import android.util.Log
import com.google.android.gms.cloudmessaging.CloudMessage
import bot.avibe.android.BuildConfig
import java.util.UUID

internal class ProbeApplication : PushApplication() {
    override fun createPush(): PushRuntime {
        check(BuildConfig.LOCAL_FIXTURE && packageName == "bot.avibe.android.pushprobe")
        val playInstalled = runCatching { packageManager.getPackageInfo("com.google.android.gms", 0) }.isSuccess
        val check = if (playInstalled) {
            { com.google.android.gms.common.GoogleApiAvailabilityLight.getInstance().isGooglePlayServicesAvailable(this) == 0 }
        } else {
            { true }
        }
        return PushRuntime(this, object : PushToken {
            override fun start() { Log.i("PushProbe", "provider started") }
            override fun current(): String {
                Log.i("PushProbe", "token requested")
                return getSharedPreferences("fixture_token", MODE_PRIVATE).let {
                    it.getString("token", null) ?: UUID.randomUUID().toString().also { value ->
                        it.edit().putString("token", value).commit()
                    }
                }
            }
            override fun delete() { deleteSharedPreferences("fixture_token") }
        }, HttpPushRelay("http://127.0.0.1:48652/api/push/apns"), configured = true,
            // The AOSP image has no Play services. This overlay exercises the same path with a synthetic provider.
            checkServices = check)
    }
}

internal class ProbeReceiver : BroadcastReceiver() {
    override fun onReceive(context: Context, intent: Intent) {
        EncryptedPushReceiver().onMessageReceive(context, CloudMessage(intent))
    }
}
