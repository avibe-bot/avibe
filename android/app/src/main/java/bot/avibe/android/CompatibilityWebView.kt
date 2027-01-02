package bot.avibe.android

import android.app.Activity
import bot.avibe.android.push.push
import android.content.Context
import android.os.Build
import android.os.Handler
import android.os.Looper
import android.os.Process
import android.webkit.WebView
import androidx.webkit.WebViewFeature
import java.io.File
import java.io.RandomAccessFile
import java.lang.ref.WeakReference
import java.nio.channels.FileLock
import java.nio.file.Files
import java.nio.file.FileVisitResult
import java.nio.file.Path
import java.nio.file.SimpleFileVisitor
import java.nio.file.attribute.BasicFileAttributes
import java.util.UUID
import kotlin.concurrent.thread

internal enum class AccountStorage { PROFILE, PROCESS, UNAVAILABLE }

internal fun accountStorage(messaging: Boolean, profiles: Boolean, sdk: Int): AccountStorage = when {
    !messaging -> AccountStorage.UNAVAILABLE
    profiles -> AccountStorage.PROFILE
    sdk >= 28 -> AccountStorage.PROCESS
    else -> AccountStorage.UNAVAILABLE
}

internal class AccountWebViewFeatures(forceCompatibility: Boolean) {
    val documentStart = !forceCompatibility && supports(WebViewFeature.DOCUMENT_START_SCRIPT)
    val storage = accountStorage(
        supports(WebViewFeature.WEB_MESSAGE_LISTENER),
        !forceCompatibility && supports(WebViewFeature.MULTI_PROFILE),
        Build.VERSION.SDK_INT,
    )

    private fun supports(feature: String) = runCatching { WebViewFeature.isFeatureSupported(feature) }.getOrDefault(false)
}

/** Only :account_webview opens these preferences and WebView data directories. */
internal object CompatibilityWebView {
    private val suffixPattern = Regex("avibe-compat-[0-9a-f-]{36}")
    private var lock: FileLock? = null
    private var scope: String? = null
    private var current = WeakReference<CompatibilityActivity>(null)
    lateinit var generation: String
        private set
    @Volatile var retired = false
        private set

    fun preferences(context: Context) = context.getSharedPreferences("mobile_account_compat", Context.MODE_PRIVATE)

    fun newGeneration() = "avibe-compat-${UUID.randomUUID()}"

    fun prepare(activity: CompatibilityActivity, launchScope: String?): Boolean {
        if (Build.VERSION.SDK_INT < 28 || retired || launchScope == null || !suffixPattern.matches(launchScope)) return false
        if (lock != null && scope != launchScope) return false
        current = WeakReference(activity)
        if (lock != null) return true
        return runCatching {
            val file = RandomAccessFile(lockFile(activity), "rw")
            val processLock = file.channel.tryLock()
            if (processLock == null) {
                file.close()
                return false
            }
            try {
                val state = preferences(activity)
                val saved = state.getString("profile", null)?.takeIf(suffixPattern::matches)
                generation = if (saved != null && launchScope == state.getString("scope", null)) saved else newGeneration().also {
                    activity.push.retire()
                    check(state.edit().putString("scope", launchScope).putString("profile", it).remove("account").commit())
                }
                scope = launchScope
                // The directory is fixed for this process before any provider access.
                WebView.setDataDirectorySuffix(generation)
                lock = processLock
                val context = activity.applicationContext
                thread(name = "remove-retired-account-data") { removeRetiredDirectories(context) }
            } catch (failure: Exception) {
                file.close()
                throw failure
            }
            true
        }.getOrDefault(false)
    }

    fun retire() {
        retired = true
        Handler(Looper.getMainLooper()).post {
            current.get()?.finishForNewAccount()
            Process.killProcess(Process.myPid())
        }
    }

    /** The launcher must not relaunch the activity into the outgoing process. */
    fun afterProcessExit(context: Context, ready: (Boolean) -> Unit) {
        val file = lockFile(context)
        val main = Handler(Looper.getMainLooper())
        thread(name = "wait-for-account-process") {
            val available = runCatching {
                RandomAccessFile(file, "rw").use { handle ->
                    repeat(100) {
                        handle.channel.tryLock()?.use { return@runCatching true }
                        Thread.sleep(50)
                    }
                    false
                }
            }.getOrDefault(false)
            main.post { ready(available) }
        }
    }

    private fun removeRetiredDirectories(context: Context) {
        // The app process lock is held. Only collect recognized directories from earlier generations.
        val locations = listOf(context.dataDir to "app_webview_", context.cacheDir to "WebView_")
        for ((parent, prefix) in locations) for (entry in parent.listFiles().orEmpty()) {
            val name = entry.name.removePrefix(prefix)
            if (name == generation || !entry.name.startsWith(prefix) || !suffixPattern.matches(name)) continue
            runCatching {
                Files.walkFileTree(entry.toPath(), object : SimpleFileVisitor<Path>() {
                    override fun visitFile(file: Path, attrs: BasicFileAttributes): FileVisitResult {
                        Files.delete(file)
                        return FileVisitResult.CONTINUE
                    }

                    override fun postVisitDirectory(dir: Path, failure: java.io.IOException?): FileVisitResult {
                        if (failure != null) throw failure
                        Files.delete(dir)
                        return FileVisitResult.CONTINUE
                    }
                })
            }
        }
    }

    private fun lockFile(context: Context) = File(context.noBackupFilesDir, "account-webview.lock")
}

/** Private Activity. Its process is separate from the launcher and full WebView path. */
class CompatibilityActivity : MainActivity() {
    internal fun finishForNewAccount() {
        closeAccountForRestart()
        setResult(Activity.RESULT_FIRST_USER)
        finish()
    }
}
