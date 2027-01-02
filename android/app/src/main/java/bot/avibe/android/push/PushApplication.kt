package bot.avibe.android.push

import android.app.Application
import android.app.Activity
import com.google.android.gms.cloudmessaging.CloudMessage
import com.google.android.gms.cloudmessaging.CloudMessagingReceiver
import android.content.ComponentName
import android.content.Context
import android.content.pm.PackageManager
import android.os.Build
import com.google.android.gms.common.ConnectionResult
import com.google.android.gms.common.GoogleApiAvailabilityLight
import com.google.android.gms.tasks.Tasks
import com.google.firebase.FirebaseApp
import com.google.firebase.FirebaseOptions
import com.google.firebase.installations.FirebaseInstallations
import com.google.firebase.messaging.FirebaseMessaging
import com.google.firebase.messaging.FirebaseMessagingService
import org.json.JSONObject
import java.util.concurrent.Executors
import java.util.concurrent.TimeUnit

internal open class PushApplication : Application() {
    internal open fun createPush() = PushRuntime(this)
    val push by lazy { createPush() }

    override fun onCreate() {
        super.onCreate()
        // The compatibility process can be killed immediately after sign-out. The main process
        // owns recovery and initializes the SDK for background delivery only after recorded consent.
        if (Build.VERSION.SDK_INT < 28 || getProcessName() == packageName) push.start()
    }
}

internal val Context.push: PushRuntime get() = (applicationContext as PushApplication).push

internal class PushRuntime(
    private val context: Context,
    private val provider: PushToken = FirebaseToken(context),
    relay: PushRelay = HttpPushRelay(),
    private val configured: Boolean = context.packageName == TOPIC,
    private val checkServices: () -> Int = { GoogleApiAvailabilityLight.getInstance().isGooglePlayServicesAvailable(context) },
) {
    val store = DevicePushStore(context)
    private val worker = Executors.newSingleThreadExecutor()
    val coordinator = PushCoordinator(store, relay, provider)
    private val services get() = checkServices()
    val googleServices get() = services == ConnectionResult.SUCCESS
    val googleServicesMissing get() = missingGoogleServices(services)
    val supported get() = configured && googleServices
    val canRegister get() = configured && !googleServicesMissing
    val foreground = PushForeground(context.noBackupFilesDir.resolve("push-foreground"))
    val delivery = PushDelivery(store, AndroidTray(context), isForeground = { foreground.active() })
    @Volatile private var googleFailure: String? = null
    @Volatile var storageUnavailable = false
        private set

    // Push storage is optional for account access. Only a confirmed write records consent.
    private inline fun <T> local(fallback: T, operation: () -> T): T = try {
        operation()
    } catch (_: PushStorageException) {
        storageUnavailable = true
        fallback
    }

    fun consent(account: String) = local(false) {
        coordinator.consent(account)
        storageUnavailable = false
        true
    }

    fun enabled(account: String) = local(false) { coordinator.enabled(account) }
    fun ownsDisplay(scope: PushScope) = local(false) { coordinator.ownsDisplay(scope) }
    fun take(id: String, fresh: Boolean = true) = local<PushTap?>(null) { delivery.take(id, fresh) }
    fun release(id: String) = local(Unit) { delivery.release(id) }

    fun recordFailure(account: String, failure: Throwable?) {
        googleFailure = if (failure is GoogleUnavailable) account else null
    }

    fun failure(scope: PushScope): String? = when {
        storageUnavailable -> "unavailable"
        !enabled(scope.account) -> null
        !supported -> "unavailable"
        googleFailure == scope.account -> "google_unreachable"
        !ownsDisplay(scope) -> "unavailable"
        else -> null
    }

    fun start() {
        worker.execute {
            runCatching {
                coordinator.cleanup()
                if (store.change { it.has("account") && it.optBoolean("tokenRequested") } && supported) {
                    provider.start()
                }
            }
        }
    }

    fun retireOtherAccount(account: String) {
        val previous = local<String?>(null) {
            store.change { it.optString("account").takeIf { old -> old.isNotEmpty() && old != account } }
        }
        if (previous != null || storageUnavailable) retire(previous)
    }

    fun retire(account: String? = null, schedule: Boolean = true) {
        googleFailure = null
        storageUnavailable = coordinator.retire(account) != PushRetirementResult.COMMITTED
        local(Unit) { delivery.clearRetired() }
        if (schedule) worker.execute { runCatching { coordinator.cleanup() } }
    }

    fun unsubscribe(scope: PushScope, reply: (Result<JSONObject>) -> Unit) {
        val main = android.os.Handler(android.os.Looper.getMainLooper())
        worker.execute {
            val revoked = runCatching { coordinator.unsubscribe(scope) }.isSuccess
            local(Unit) { delivery.clearRetired() }
            val result = JSONObject().put("revoked", revoked).put("revoke", if (revoked) "confirmed" else "pending")
            main.post { reply(Result.success(result)) }
        }
    }

    fun tokenChanged() {
        worker.execute { runCatching { coordinator.refreshToken() } }
    }
}

internal fun missingGoogleServices(status: Int) =
    status == ConnectionResult.SERVICE_MISSING || status == ConnectionResult.SERVICE_INVALID

private class GoogleUnavailable(cause: Exception) : Exception(cause)

private class FirebaseToken(private val context: Context) : PushToken {
    private val receiver = ComponentName(context, EncryptedPushReceiver::class.java)

    override fun start() { initialize() }

    @Synchronized private fun initialize(enableReceiver: Boolean = true): FirebaseMessaging {
        val app = FirebaseApp.getApps(context).firstOrNull { it.name == FirebaseApp.DEFAULT_APP_NAME }
            ?: FirebaseApp.initializeApp(context, options())
        if (enableReceiver) context.packageManager.setComponentEnabledSetting(receiver, PackageManager.COMPONENT_ENABLED_STATE_ENABLED,
            PackageManager.DONT_KILL_APP)
        return app.get(FirebaseMessaging::class.java)
    }

    private fun options(): FirebaseOptions {
        check(context.packageName == TOPIC)
        val config = context.assets.open("google-services.json").bufferedReader().use { JSONObject(it.readText()) }
        val project = config.getJSONObject("project_info")
        val client = config.getJSONArray("client").getJSONObject(0)
        val info = client.getJSONObject("client_info")
        check(info.getJSONObject("android_client_info").getString("package_name") == context.packageName)
        return FirebaseOptions.Builder().setApplicationId(info.getString("mobilesdk_app_id"))
            .setProjectId(project.getString("project_id")).setGcmSenderId(project.getString("project_number"))
            .setApiKey(client.getJSONArray("api_key").getJSONObject(0).getString("current_key")).build()
    }

    override fun current(): String = try {
        Tasks.await(initialize().token, 15, TimeUnit.SECONDS)
    } catch (failure: Exception) {
        throw GoogleUnavailable(failure)
    }

    override fun delete() {
        val messaging = initialize(enableReceiver = false)
        context.packageManager.setComponentEnabledSetting(receiver, PackageManager.COMPONENT_ENABLED_STATE_DISABLED,
            PackageManager.DONT_KILL_APP)
        Tasks.await(messaging.deleteToken(), 15, TimeUnit.SECONDS)
        // The token belongs to an installation ID, which Google keeps until the app asks for its deletion.
        // If this fails, the coordinator keeps the deletion pending and runs both steps again.
        Tasks.await(FirebaseInstallations.getInstance().delete(), 15, TimeUnit.SECONDS)
    }
}

internal class PushMessagingService : FirebaseMessagingService() {
    override fun onNewToken(token: String) {
        // Read the current token on the serialized queue, never replay a callback from a retired binding.
        push.tokenChanged()
    }
}

/** Filter before FirebaseMessagingService can auto-display a notification in the background. */
internal class EncryptedPushReceiver : CloudMessagingReceiver() {
    public override fun onMessageReceive(context: Context, message: CloudMessage): Int {
        val extras = message.intent.extras ?: return Activity.RESULT_CANCELED
        if (extras.keySet().any { it.startsWith("gcm.n.") || it.startsWith("gcm.notification.") }) {
            return Activity.RESULT_CANCELED
        }
        if (message.messageType != null && message.messageType != "gcm") return Activity.RESULT_CANCELED
        context.push.delivery.receive(message.data)
        return Activity.RESULT_OK
    }
}
