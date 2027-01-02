package bot.avibe.android.push

import org.json.JSONArray
import org.json.JSONObject
import java.net.URI
import java.net.URLEncoder
import java.util.UUID

internal data class PushTap(val id: String, val scope: PushScope, val route: String, val sessionId: String? = null)

internal interface PushTray {
    fun activeTags(): Set<String>
    fun show(tag: String, title: String, body: String, tap: String, quiet: Boolean): Boolean
    fun cancel(tag: String)
}

/** The plaintext is used here only, never in the FCM envelope or a launch intent. */
internal class PushDelivery(
    private val store: PushStore,
    private val tray: PushTray,
    private val now: () -> Long = System::currentTimeMillis,
    private val isForeground: (JSONObject) -> Boolean = { false },
) {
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
                if (!record.optBoolean("ready")) return@change
                val clear = WebPushCrypto.decrypt(decodeBase64Url(ciphertext), record.receiver())
                val payload = JSONObject(clear.decodeToString(throwOnInvalidSequence = true))
                val message = (payload.opt("message_id") as? String)?.takeIf { it.isNotBlank() }
                val payloadTag = (payload.opt("tag") as? String)?.takeIf { it.isNotBlank() }
                val identity = message ?: payloadTag ?: return@change
                val title = (payload.opt("title") as? String)?.takeIf { it.isNotBlank() } ?: return@change
                val body = payload.opt("body") as? String ?: return@change
                val route = route(payload) ?: return@change
                // An older instance can prove it saved this subscription without push.confirm.
                record.put("confirmed", true)
                if (payloadTag != "web-push-test" && isForeground(state)) return@change

                val session = (payload.opt("session_id") as? String)?.takeIf { payloadTag == "session:$it" }
                val quiet = payload.opt("quiet") == true
                val tag = "push:$kid:${identity.toByteArray().digest()}"
                val receipt = if (message == null) ciphertext.toByteArray().digest()
                    else JSONArray(listOf(instance, message, title, body, quiet)).toString().toByteArray().digest()
                val seen = state.optJSONObject("seen") ?: JSONObject().also { state.put("seen", it) }
                val taps = state.optJSONObject("taps") ?: JSONObject().also { state.put("taps", it) }
                val at = now()
                val active = tray.activeTags()
                pruneTaps(taps, active, at)
                for (key in seen.keys().asSequence().toList()) if (seen.getLong(key) < at - RECEIPT_TTL_MS) seen.remove(key)
                if ((quiet && tag !in active) || seen.has(receipt)) return@change

                val id = UUID.randomUUID().toString()
                if (tray.show(tag, title, body, id, quiet)) {
                    val postedAt = now()
                    seen.put(receipt, postedAt)
                    for (entry in taps.keys().asSequence().toList()) {
                        if (taps.getJSONObject(entry).optString("tag") == tag) removeFromTray(taps, entry)
                    }
                    taps.put(id, JSONObject().put("tag", tag).put("instance", instance).put("kid", kid)
                        .put("route", route).put("sessionId", session).put("postedAt", postedAt))
                }
            }
        }
    }

    fun take(id: String): PushTap? = store.change { state ->
        val tap = state.optJSONObject("taps")?.optJSONObject(id) ?: return@change null
        val instance = tap.getString("instance")
        val record = state.optJSONObject("records")?.optJSONObject(instance) ?: return@change null
        if (!record.active() || record.getString("kid") != tap.getString("kid")) return@change null
        tap.put("claimed", true)
        PushTap(id, PushScope(state.getString("account"), instance, record.getString("origin")), tap.getString("route"),
            tap.opt("sessionId") as? String)
    }

    fun acknowledge(id: String): Unit = store.change { state ->
        val taps = state.optJSONObject("taps") ?: return@change
        val tap = taps.optJSONObject(id) ?: return@change
        if (!tap.optBoolean("claimed")) return@change
        if (!tap.optBoolean("removedFromTray")) tray.cancel(tap.getString("tag"))
        taps.remove(id)
    }

    fun release(id: String): Unit = store.change { state ->
        val taps = state.optJSONObject("taps") ?: return@change
        taps.optJSONObject(id)?.remove("claimed")
        pruneTaps(taps, tray.activeTags(), now())
    }

    fun reconcileUnread(scope: PushScope, unreadSessions: Set<String>, asOf: Long): Unit = store.change { state ->
        if (state.optString("account") != scope.account) return@change
        val record = state.optJSONObject("records")?.optJSONObject(scope.instance) ?: return@change
        if (record.optString("origin") != scope.origin) return@change
        val kid = record.getString("kid")
        val taps = state.optJSONObject("taps") ?: return@change
        for (id in taps.keys().asSequence().toList()) {
            val tap = taps.getJSONObject(id)
            val session = tap.opt("sessionId") as? String ?: continue
            if (tap.optString("kid") == kid && !tap.optBoolean("removedFromTray") && session !in unreadSessions &&
                tap.optLong("postedAt", Long.MAX_VALUE) < asOf) {
                tray.cancel(tap.getString("tag"))
                removeFromTray(taps, id)
            }
        }
        pruneTaps(taps, tray.activeTags(), now())
    }

    fun clearRetired() = store.change { state ->
        val records = state.optJSONObject("records")
        val live = records?.keys()?.asSequence()?.map { records.getJSONObject(it).getString("kid") }?.toSet().orEmpty()
        val active = tray.activeTags()
        for (tag in active) if (tag.substringAfter(':').substringBefore(':') !in live) tray.cancel(tag)
        val taps = state.optJSONObject("taps") ?: return@change
        for (id in taps.keys().asSequence().toList()) {
            if (taps.getJSONObject(id).getString("kid") !in live) taps.remove(id)
        }
        pruneTaps(taps, active, now())
    }

    private fun pruneTaps(taps: JSONObject, active: Set<String>, at: Long) {
        for (id in taps.keys().asSequence().toList()) {
            val tap = taps.getJSONObject(id)
            // NotificationManager can enqueue before the tag appears in activeNotifications.
            val freshlyPosted = tap.optLong("postedAt") > at - TRAY_POST_GRACE_MS
            if (!tap.optBoolean("claimed") && (tap.optBoolean("removedFromTray") ||
                    (!freshlyPosted && tap.optString("tag") !in active))) taps.remove(id)
        }
    }

    private fun removeFromTray(taps: JSONObject, id: String) {
        val tap = taps.getJSONObject(id)
        if (tap.optBoolean("claimed")) tap.put("removedFromTray", true) else taps.remove(id)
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

    private companion object {
        const val RECEIPT_TTL_MS = 86_400_000L
        const val TRAY_POST_GRACE_MS = 10_000L
    }
}
