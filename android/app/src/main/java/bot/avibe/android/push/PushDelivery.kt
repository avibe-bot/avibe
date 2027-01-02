package bot.avibe.android.push

import org.json.JSONObject
import java.net.URI
import java.net.URLEncoder
import java.util.UUID

internal data class PushTap(val id: String, val scope: PushScope, val route: String)
internal interface PushTray {
    fun contains(tag: String): Boolean
    fun show(tag: String, title: String, body: String, tap: String, quiet: Boolean): Boolean
    fun clearExcept(live: Set<String>)
}

/** The plaintext is used here only, never in the FCM envelope or a launch intent. */
internal class PushDelivery(private val store: PushStore, private val tray: PushTray) {
    fun receive(data: Map<String, String>) {
        if (data.keys != setOf("v", "kid", "ct") || data["v"] != "1") return
        val kid = data.getValue("kid")
        val ciphertext = data.getValue("ct")
        if (!registrationId.matches(kid) || ciphertext.length > 3871) return
        runCatching {
            store.change { state ->
                if (!state.optBoolean("providerReady")) return@change
                val records = state.records()
                val instance = records.keys().asSequence().firstOrNull { records.getJSONObject(it).optString("kid") == kid }
                    ?: return@change
                val record = records.getJSONObject(instance)
                if (!record.active()) return@change
                val clear = WebPushCrypto.decrypt(decodeBase64Url(ciphertext), record.receiver())
                val payload = JSONObject(clear.decodeToString(throwOnInvalidSequence = true))
                val message = payload.opt("message_id") as? String
                val identity = message?.takeIf { it.isNotBlank() } ?: (payload.opt("tag") as? String)?.takeIf { it.isNotBlank() }
                    ?: return@change
                val tag = "push:$kid:${identity.toByteArray().digest()}"
                // Test and device requests share a stable tray tag but have distinct encrypted deliveries.
                val receipt = if (message.isNullOrBlank()) ciphertext.toByteArray().digest()
                    else "$instance\u0000$message".toByteArray().digest()
                val quiet = payload.opt("quiet") == true
                val seen = state.optJSONObject("seen") ?: JSONObject().also { state.put("seen", it) }
                val now = System.currentTimeMillis()
                for (key in seen.keys().asSequence().toList()) if (seen.getLong(key) < now - 86_400_000L) seen.remove(key)
                if (quiet && !tray.contains(tag) || !quiet && seen.has(receipt)) return@change
                val title = (payload.opt("title") as? String)?.takeIf { it.isNotBlank() } ?: return@change
                val body = payload.opt("body") as? String ?: return@change
                val route = route(payload) ?: return@change
                val id = UUID.randomUUID().toString()
                val taps = state.optJSONObject("taps") ?: JSONObject().also { state.put("taps", it) }
                if (tray.show(tag, title, body, id, quiet)) {
                    seen.put(receipt, now)
                    for (key in taps.keys().asSequence().toList()) {
                        val old = taps.getJSONObject(key)
                        if (old.optString("tag") == tag || !seen.has(old.optString("receipt"))) taps.remove(key)
                    }
                    taps.put(id, JSONObject().put("tag", tag).put("receipt", receipt).put("instance", instance).put("kid", kid).put("route", route))
                }
            }
        }
    }

    fun take(id: String): PushTap? = store.change { state ->
        val tap = state.optJSONObject("taps")?.remove(id) as? JSONObject ?: return@change null
        val instance = tap.getString("instance")
        val record = state.records().optJSONObject(instance) ?: return@change null
        if (!record.active() || record.getString("kid") != tap.getString("kid")) return@change null
        PushTap(id, PushScope(state.getString("account"), instance, record.getString("origin")), tap.getString("route"))
    }

    fun clearRetired() = store.change { state ->
        val records = state.optJSONObject("records")
        val live = records?.keys()?.asSequence()?.map { records.getJSONObject(it).getString("kid") }?.toSet().orEmpty()
        tray.clearExcept(live)
    }

    private fun route(payload: JSONObject): String? {
        val path = payload.opt("url") as? String ?: return null
        val uri = URI(path)
        if (!path.startsWith('/') || path.startsWith("//") || uri.isAbsolute || uri.rawAuthority != null || uri.fragment != null) return null
        val session = payload.opt("session_id") as? String
        return when {
            uri.rawPath in setOf("/contacts", "/harness", "/inbox", "/") -> path
            path == "/settings/remote-access" -> path
            uri.rawPath.matches(Regex("/mobile/health/[A-Za-z0-9_-]{1,200}")) && uri.rawQuery == null -> path
            session != null && session.matches(Regex("[A-Za-z0-9_-]{1,200}")) && uri.rawPath == "/chat/$session" -> {
                val message = payload.opt("message_id") as? String
                val anchor = if (message.isNullOrBlank()) "" else "msg=${URLEncoder.encode(message, "UTF-8")}&"
                "/chat/$session?${anchor}from=notification"
            }
            else -> null
        }
    }
}
