package bot.avibe.android

import android.content.Context
import android.os.Handler
import android.os.Looper
import androidx.webkit.Profile
import androidx.webkit.ProfileStore
import org.json.JSONArray
import org.json.JSONObject
import java.util.UUID
import java.util.concurrent.Executors

internal data class InstanceSelection(val accountId: String, val id: String, val origin: WebOrigin, val name: String)

/** Account operations share a queue across Activity recreation. Only a fresh discovery can open an instance. */
internal class MobileAccountSession(context: Context) {
    private val preferences = context.getSharedPreferences("mobile_account", Context.MODE_PRIVATE)
    private val executor = Executors.newSingleThreadExecutor()
    private val main = Handler(Looper.getMainLooper())
    @Volatile private var profileName = preferences.getString("profile", null) ?: newProfileName()

    init {
        check(preferences.edit().putString("profile", profileName).commit())
        val store = ProfileStore.getInstance()
        for (old in store.allProfileNames) {
            if (old.startsWith(PROFILE_PREFIX) && old != profileName) runCatching { store.deleteProfile(old) }
        }
    }

    fun confirmsAccount(id: String): Boolean = preferences.getString("account", null) == id

    fun profile(): Profile = ProfileStore.getInstance().getOrCreateProfile(profileName)

    fun submit(method: String, params: JSONObject, restore: Boolean, complete: (Result<Answer>) -> Unit) {
        executor.execute {
            val answer = runCatching {
                val task = java.util.concurrent.FutureTask { profile().cookieManager }
                main.post(task)
                val transport = MobileAccountTransport(task.get(5, java.util.concurrent.TimeUnit.SECONDS), BuildConfig.LOCAL_FIXTURE)
                perform(transport, method, params, restore)
            }
            main.post { complete(answer) }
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
                transport.requestOtp(email(params)).let(::Answer)
            }
            "auth.verifyOtp" -> {
                val address = email(params)
                val digits = code(params, "email")
                Answer(signIn(transport, address) { transport.verifyOtp(address, digits) })
            }
            "auth.signInWithPassword" -> {
                val address = email(params)
                val password = value(params, "password", 1024)
                Answer(signIn(transport, address) { transport.password(address, password) })
            }
            "auth.verifySecondFactor" -> {
                val current = adopt(transport.discover())
                if (current.optString("status") != "twoFactorRequired" || current.optString("gate") != "challenge") {
                    throw AccountError("invalid")
                }
                val factor = value(params, "method", 10)
                if (factor != "totp" && factor != "recovery") throw AccountError("invalid_argument")
                Answer(adopt(transport.secondFactor(factor, code(params, factor))))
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
                runCatching { transport.endSession() }
                val account = preferences.getString("account", null)
                if (account != null) preferences.edit().remove(selectionKey(account)).apply()
                Answer(rotate())
            }
            else -> throw AccountError("unsupported")
        }
    }

    private fun requireSignedOut(transport: MobileAccountTransport) {
        val before = profileName
        if (adopt(transport.discover()).optString("status") != "signedOut") throw AccountError("invalid_argument")
        if (profileName != before) throw AccountError("network")
    }

    /** The callback may have established cookies even if the following discovery failed. */
    private fun signIn(
        transport: MobileAccountTransport,
        email: String,
        authenticate: () -> JSONObject,
    ): JSONObject {
        val before = profileName
        val discovered = transport.discover()
        val discoveredEmail = when (discovered.optString("status")) {
            "signedIn" -> discovered.optJSONObject("account")?.optString("email")
            "twoFactorRequired" -> discovered.opt("email") as? String
            else -> null
        }
        if (discovered.optString("status") != "signedOut" && !email.equals(discoveredEmail, ignoreCase = true)) {
            throw AccountError("invalid_argument")
        }
        val current = adopt(discovered)
        if (profileName != before) throw AccountError("network")
        // Carry forward the server's current status, including any unmet second factor.
        return if (current.optString("status") == "signedOut") adopt(authenticate()) else current
    }

    private fun adopt(discovered: JSONObject): JSONObject {
        val account = discovered.optJSONObject("account")?.getString("id")
        val previous = preferences.getString("account", null)
        if (previous != null && (account != null && account != previous || discovered.optString("status") == "signedOut")) {
            return rotate()
        }
        if (account != null) {
            preferences.edit().putString("account", account).apply()
            val remembered = preferences.getString(selectionKey(account), null)
            val rows = instances(discovered)
            val current = rows.firstOrNull { "${it.getString("id")}\n${it.getString("url")}" == remembered }?.getString("id")
            discovered.put("selected_instance_id", current ?: JSONObject.NULL)
            discovered.put("instances", JSONArray(orderInstances(rows, { it.getString("id") }, current, recentInstances(account))))
        }
        return discovered
    }

    private fun rotate(): JSONObject {
        val old = profileName
        val next = newProfileName()
        check(preferences.edit().remove("account").putString("profile", next).commit())
        profileName = next
        main.post { runCatching { ProfileStore.getInstance().deleteProfile(old) } }
        return JSONObject().put("status", "signedOut")
    }

    private fun selection(session: JSONObject, id: String?): InstanceSelection? {
        val account = session.optJSONObject("account")?.getString("id") ?: return null
        val item = instances(session).singleOrNull { it.getString("id") == id && it.getBoolean("available") } ?: return null
        return WebOrigin.fromUrl(item.getString("url"))?.let { InstanceSelection(account, item.getString("id"), it, item.getString("name")) }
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

    private fun selectionKey(account: String) = "selection:$account"
    private fun recentKey(account: String) = "recent:$account"
    private fun recentInstances(account: String): List<String> {
        val saved = runCatching { JSONArray(preferences.getString(recentKey(account), "[]")) }.getOrNull() ?: return emptyList()
        return (0 until saved.length()).mapNotNull { saved.opt(it) as? String }
    }
    private fun newProfileName() = PROFILE_PREFIX + UUID.randomUUID()

    class Answer(val result: Any, val selection: InstanceSelection? = null)

    companion object {
        private const val PROFILE_PREFIX = "avibe-account-"
        private var session: MobileAccountSession? = null
        fun get(context: Context): MobileAccountSession = session ?: MobileAccountSession(context.applicationContext)
            .also { session = it }
    }
}

/** Stable ordering leaves unvisited instances in the order returned by the server. */
internal fun <T> orderInstances(rows: List<T>, id: (T) -> String, current: String?, recent: List<String>): List<T> {
    val ranks = recent.withIndex().associate { it.value to it.index }
    return rows.sortedBy { row ->
        val key = id(row)
        if (key == current) -1 else ranks[key] ?: Int.MAX_VALUE
    }
}
