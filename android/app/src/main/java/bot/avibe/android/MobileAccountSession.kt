package bot.avibe.android

import android.content.Context
import bot.avibe.android.push.push
import bot.avibe.android.push.PushBinding
import bot.avibe.android.push.PushScope
import bot.avibe.android.push.PushTap
import android.content.SharedPreferences
import android.os.Handler
import android.os.Looper
import android.webkit.CookieManager
import androidx.webkit.Profile
import androidx.webkit.ProfileStore
import org.json.JSONArray
import org.json.JSONException
import org.json.JSONObject
import java.io.IOException
import java.util.UUID
import java.util.concurrent.Executors

internal data class InstanceSelection(
    val accountId: String,
    val id: String,
    val origin: WebOrigin,
    val name: String,
    val accountInitial: String?,
)

/** Account operations share a queue across Activity recreation. Only a fresh discovery can open an instance. */
internal class MobileAccountSession(context: Context, private val isolatedProcess: Boolean) {
    private val push = context.push
    private val preferences = if (isolatedProcess) CompatibilityWebView.preferences(context)
        else context.getSharedPreferences("mobile_account", Context.MODE_PRIVATE)
    private val executor = Executors.newSingleThreadExecutor()
    private val main = Handler(Looper.getMainLooper())
    @Volatile private var profileName = if (isolatedProcess) CompatibilityWebView.generation
        else preferences.getString("profile", null) ?: newProfileName()
    private data class Attempt(
        val id: String,
        val profile: String,
        val step: String,
        val email: String,
        val formEmail: String?,
        val accountId: String?,
        var weakPassword: JSONArray? = null,
    )
    private var attempt: Attempt? = null
    private var challengeEmail: String? = null

    init {
        if (!isolatedProcess) {
            check(preferences.edit().putString("profile", profileName).commit())
            val store = ProfileStore.getInstance()
            for (old in store.allProfileNames) {
                if (old.startsWith(PROFILE_PREFIX) && old != profileName) runCatching { store.deleteProfile(old) }
            }
        }
    }

    fun confirmsAccount(id: String): Boolean = preferences.getString("account", null) == id

    fun instanceProfileName(): String? = if (isolatedProcess) null else profile().name

    private fun profile(): Profile = ProfileStore.getInstance().getOrCreateProfile(profileName)

    fun recheckPush(account: String, refreshed: () -> Unit) {
        val submittedProfile = profileName
        executor.execute {
            val result = runCatching {
                check(profileName == submittedProfile && confirmsAccount(account))
                push.coordinator.recheck(account, PushBinding(transport()::bindPush))
            }
            main.post {
                if (profileName == submittedProfile && confirmsAccount(account)) {
                    push.recordFailure(account, result.exceptionOrNull())
                    refreshed()
                }
            }
        }
    }

    fun subscribePush(scope: PushScope, vapid: String, force: Boolean, complete: (Result<JSONObject>) -> Unit) {
        val submittedProfile = profileName
        executor.execute {
            val result = runCatching {
                check(profileName == submittedProfile && confirmsAccount(scope.account))
                val transport = transport()
                push.coordinator.subscribe(scope, vapid, force, PushBinding(transport::bindPush))
            }
            main.post {
                if (profileName == submittedProfile && confirmsAccount(scope.account)) {
                    push.recordFailure(scope.account, result.exceptionOrNull())
                    complete(result)
                } else complete(Result.failure(AccountError("stale_session")))
            }
        }
    }

    private fun transport(): MobileAccountTransport {
        val task = java.util.concurrent.FutureTask { if (isolatedProcess) CookieManager.getInstance() else profile().cookieManager }
        main.post(task)
        return MobileAccountTransport(task.get(5, java.util.concurrent.TimeUnit.SECONDS), BuildConfig.LOCAL_FIXTURE)
    }

    fun openPush(tap: PushTap, complete: (InstanceSelection?) -> Unit) {
        val submittedProfile = profileName
        executor.execute {
            val selected = runCatching {
                check(profileName == submittedProfile && confirmsAccount(tap.scope.account))
                val row = selection(adopt(transport().discover()), tap.scope.instance)
                row?.takeIf { it.accountId == tap.scope.account && it.origin.url == tap.scope.origin }
            }.getOrNull()
            main.post { complete(selected.takeIf { profileName == submittedProfile }) }
        }
    }

    fun submit(method: String, params: JSONObject, restore: Boolean, complete: (Result<Answer>) -> Unit) {
        val submittedProfile = profileName
        executor.execute {
            val answer = runCatching {
                if (profileName != submittedProfile || (isolatedProcess && CompatibilityWebView.retired)) throw AccountError("stale_session")
                perform(transport(), method, params, restore)
            }
            val completedProfile = profileName
            main.post {
                complete(if (profileName == completedProfile) answer else Result.failure(AccountError("stale_session")))
            }
        }
    }

    private fun perform(transport: MobileAccountTransport, method: String, params: JSONObject, restore: Boolean): Answer {
        return when (method) {
            "session.bootstrap", "session.refresh" -> {
                val discovered = adopt(transport.discover())
                Answer(discovered, if (restore) selection(discovered, discovered.opt("selected_instance_id") as? String) else null)
            }
            "auth.requestOtp" -> {
                requireSignedOut(transport)
                attempt = null
                transport.requestOtp(email(params)).let(::Answer)
            }
            "auth.verifyOtp", "auth.signInWithPassword" -> {
                val address = email(params)
                val password = method == "auth.signInWithPassword"
                val secret = if (password) value(params, "password", 1024) else code(params, "email")
                requireSignedOut(transport)
                val submitted = newAttempt(params, method, address, address)
                Answer(submitAttempt(transport, submitted) {
                    if (password) transport.password(address, secret) else transport.verifyOtp(address, secret)
                })
            }
            "auth.resume" -> {
                val pending = attempt?.takeIf { it.profile == profileName && it.id == attemptId(params) }
                    ?: throw AccountError("stale_session")
                if (!sameEmail(pending.formEmail, formEmail(params))) throw AccountError("resume_account_mismatch")
                Answer(reconcile(transport, pending))
            }
            "auth.verifySecondFactor" -> {
                val factor = value(params, "method", 10)
                if (factor != "totp" && factor != "recovery") throw AccountError("invalid_argument")
                val secret = code(params, factor)
                val current = transport.discover()
                if (current.optString("status") != "twoFactorRequired" || current.optString("gate") != "challenge") {
                    throw AccountError("invalid")
                }
                val address = current.opt("email") as? String
                if (!sameEmail(address, formEmail(params))) throw AccountError("resume_account_mismatch")
                val subject = address ?: challengeEmail ?: return Answer(rotate())
                val submitted = newAttempt(params, factor, subject, address)
                Answer(submitAttempt(transport, submitted) {
                    transport.secondFactor(factor, secret)
                    null
                })
            }
            "session.selectInstance", "app.returnToInstance", "app.dismiss" -> {
                val discovered = adopt(transport.discover())
                val id = if (method == "session.selectInstance") value(params, "id", 128)
                    else discovered.opt("selected_instance_id") as? String
                val selected = selection(discovered, id) ?: throw AccountError(
                    if (method == "session.selectInstance") "instance_unavailable" else "runtime_unavailable",
                )
                if (method == "session.selectInstance") {
                    val recent = listOf(selected.id) + recentInstances(selected.accountId).filterNot { it == selected.id }
                    preferences.edit()
                        .putString(selectionKey(selected.accountId), "${selected.id}\n${selected.origin.url}")
                        .putString(recentKey(selected.accountId), JSONArray(recent).toString())
                        .apply()
                }
                val record = instances(discovered).first { it.getString("id") == selected.id }
                Answer(if (method == "session.selectInstance") JSONObject().put("instance", record) else JSONObject.NULL, selected)
            }
            "session.logout" -> {
                attempt = null
                Answer(rotate(transport))
            }
            else -> throw AccountError("unsupported")
        }
    }

    private fun requireSignedOut(transport: MobileAccountTransport) {
        val before = profileName
        if (adopt(transport.discover()).optString("status") != "signedOut") throw AccountError("invalid_argument")
        if (profileName != before) throw AccountError("network")
    }

    private fun newAttempt(params: JSONObject, step: String, email: String, formEmail: String?): Attempt {
        val id = attemptId(params)
        if (attempt?.id == id) throw AccountError("result_uncertain")
        return Attempt(id, profileName, step, email, formEmail, preferences.getString("account", null))
            .also { attempt = it }
    }

    private fun submitAttempt(
        transport: MobileAccountTransport,
        pending: Attempt,
        write: () -> JSONArray?,
    ): JSONObject {
        try {
            pending.weakPassword = write()
        } catch (e: AccountError) {
            if (e.code == "network") throw AccountError("result_uncertain")
            attempt = null
            throw e
        } catch (_: IOException) {
            throw AccountError("result_uncertain")
        } catch (_: JSONException) {
            throw AccountError("result_uncertain")
        }
        if (pending.step == "auth.signInWithPassword" || pending.step == "auth.verifyOtp") challengeEmail = pending.email
        return reconcile(transport, pending, acceptedWrite = true)
    }

    private fun reconcile(
        transport: MobileAccountTransport, pending: Attempt, acceptedWrite: Boolean = false,
    ): JSONObject {
        if (pending.profile != profileName || attempt !== pending) throw AccountError("stale_session")
        val discovered = try {
            transport.discover()
        } catch (e: AccountError) {
            if (e.code != "network") throw e
            throw AccountError("result_uncertain")
        } catch (_: IOException) {
            throw AccountError("result_uncertain")
        } catch (_: JSONException) {
            throw AccountError("result_uncertain")
        }
        val status = discovered.optString("status")
        if (status == "signedOut") {
            if (acceptedWrite) throw AccountError("result_uncertain")
            return adopt(discovered)
        }
        val account = discovered.optJSONObject("account")
        val address = if (status == "signedIn") account?.optString("email") else discovered.opt("email") as? String
        val knownChallenge = status == "twoFactorRequired" && address == null &&
            (acceptedWrite || sameEmail(challengeEmail, pending.email))
        // A challenge with no email can only continue an already bound challenge. Signed-in
        // results always need the server to identify the account.
        if ((!knownChallenge && !sameEmail(address, pending.email)) ||
            (status == "signedIn" && pending.accountId != null && account?.optString("id") != pending.accountId)
        ) {
            throw AccountError("resume_account_mismatch")
        }
        val current = adopt(discovered)
        if (current.optString("status") != "signedOut") {
            pending.weakPassword?.let { current.put("weak_password", JSONObject().put("reasons", it)) }
        }
        return current
    }

    private fun attemptId(params: JSONObject): String = value(params, "attemptId", 36).also {
        if (!it.matches(ATTEMPT_ID)) throw AccountError("invalid_argument")
    }

    private fun sameEmail(left: String?, right: String?): Boolean =
        if (left == null) right == null else left.equals(right, ignoreCase = true)

    private fun formEmail(params: JSONObject): String? = when (val raw = params.opt("email")) {
        is String -> raw.trim()
        JSONObject.NULL -> null
        else -> throw AccountError("invalid_argument")
    }

    private fun adopt(discovered: JSONObject): JSONObject {
        when (discovered.optString("status")) {
            "twoFactorRequired" -> (discovered.opt("email") as? String)?.let { challengeEmail = it }
            else -> challengeEmail = null
        }
        val account = discovered.optJSONObject("account")?.getString("id")
        if (requiresAccountRotation(preferences.getString("account", null), account, discovered.optString("status"))) {
            return rotate()
        }
        if (account != null) {
            push.retireOtherAccount(account)
            preferences.edit().putString("account", account).apply()
            val remembered = preferences.getString(selectionKey(account), null)
            val rows = instances(discovered)
            val current = rows.firstOrNull { "${it.getString("id")}\n${it.getString("url")}" == remembered }?.getString("id")
            discovered.put("selected_instance_id", current ?: JSONObject.NULL)
            discovered.put("instances", JSONArray(orderInstances(rows, { it.getString("id") }, current, recentInstances(account))))
        }
        return discovered
    }

    private fun rotate(logout: MobileAccountTransport? = null): JSONObject {
        attempt = null
        challengeEmail = null
        val old = profileName
        val next = if (isolatedProcess) CompatibilityWebView.newGeneration() else newProfileName()
        push.retire(preferences.getString("account", null), schedule = false)
        commitAccountRotation(preferences, next)
        profileName = next
        push.start()
        if (logout != null) runCatching { logout.endSession() }
        if (isolatedProcess) CompatibilityWebView.retire() else {
            main.post { runCatching { ProfileStore.getInstance().deleteProfile(old) } }
        }
        return JSONObject().put("status", "signedOut")
    }

    private fun selection(session: JSONObject, id: String?): InstanceSelection? {
        val account = session.optJSONObject("account") ?: return null
        val item = instances(session).singleOrNull { it.getString("id") == id && it.getBoolean("available") } ?: return null
        val email = (account.opt("email") as? String)?.trim().orEmpty()
        val initial = email.takeIf { it.isNotEmpty() }?.let {
            String(Character.toChars(it.codePointAt(0))).uppercase()
        }
        return WebOrigin.fromUrl(item.getString("url"))?.let {
            InstanceSelection(account.getString("id"), item.getString("id"), it, item.getString("name"), initial)
        }
    }

    private fun instances(session: JSONObject): List<JSONObject> = session.optJSONArray("instances")?.let {
        (0 until it.length()).map(it::getJSONObject)
    }.orEmpty()

    private fun email(params: JSONObject): String = value(params, "email", 254).trim().also {
        if (!it.matches(Regex("[^\\s@]+@[^\\s@]+\\.[^\\s@]+"))) throw AccountError("invalid_argument")
    }

    private fun code(params: JSONObject, factor: String): String = value(params, "code", 32).trim().also {
        if (factor != "recovery" && !it.matches(Regex("[0-9]{6}"))) throw AccountError("invalid_argument")
    }

    private fun value(params: JSONObject, key: String, max: Int): String = (params.opt(key) as? String)
        ?.takeIf { it.isNotBlank() && it.length <= max } ?: throw AccountError("invalid_argument")

    private fun recentInstances(account: String): List<String> {
        val saved = runCatching { JSONArray(preferences.getString(recentKey(account), "[]")) }.getOrNull() ?: return emptyList()
        return (0 until saved.length()).mapNotNull { saved.opt(it) as? String }
    }
    private fun newProfileName() = PROFILE_PREFIX + UUID.randomUUID()

    class Answer(val result: Any, val selection: InstanceSelection? = null)

    companion object {
        private const val PROFILE_PREFIX = "avibe-account-"
        private val ATTEMPT_ID = Regex("[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}")
        private var session: MobileAccountSession? = null
        fun get(context: Context, isolatedProcess: Boolean): MobileAccountSession =
            session ?: MobileAccountSession(context.applicationContext, isolatedProcess)
            .also { session = it }
    }
}

private fun selectionKey(account: String) = "selection:$account"
private fun recentKey(account: String) = "recent:$account"

internal fun requiresAccountRotation(previous: String?, discovered: String?, status: String): Boolean =
    previous != null && (status == "signedOut" || (discovered != null && discovered != previous))

internal fun commitAccountRotation(preferences: SharedPreferences, nextProfile: String) {
    val outgoing = preferences.getString("account", null)
    val editor = preferences.edit().remove("account").putString("profile", nextProfile)
    if (outgoing != null) editor.remove(selectionKey(outgoing)).remove(recentKey(outgoing))
    check(editor.commit())
}

/** Stable ordering leaves unvisited instances in the order returned by the server. */
internal fun <T> orderInstances(rows: List<T>, id: (T) -> String, current: String?, recent: List<String>): List<T> {
    val ranks = recent.withIndex().associate { it.value to it.index }
    return rows.sortedBy { row ->
        val key = id(row)
        if (key == current) -1 else ranks[key] ?: Int.MAX_VALUE
    }
}
