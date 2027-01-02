package bot.avibe.android.push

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
                val at = now()
                val receipt = "envelope:$kid:$ciphertext".toByteArray().digest()
                val seen = state.optJSONObject("seen") ?: JSONObject().also { state.put("seen", it) }
                for (key in seen.keys().asSequence().toList()) {
                    if (seen.optLong(key, Long.MIN_VALUE) <= at - RECEIPT_TTL_MS) seen.remove(key)
                }
                if (seen.has(receipt)) return@change
                // A replay must not turn an intentionally suppressed delivery into a later alert.
                seen.put(receipt, at)
                if (payloadTag != "web-push-test" && isForeground(state)) return@change

                val scope = PushScope(state.getString("account"), instance, record.getString("origin"))
                val session = (payload.opt("session_id") as? String)?.takeIf { payloadTag == "session:$it" }
                val quiet = payload.opt("quiet") == true
                val identityHash = identity.toByteArray().digest()
                val taps = state.optJSONObject("taps") ?: JSONObject().also { state.put("taps", it) }
                val active = tray.activeTags()
                pruneTaps(taps, active, at)
                val tag = liveTag(state, taps, active, scope, identityHash) ?: "push:$kid:$identityHash"
                if (quiet && tag !in active) return@change

                val id = UUID.randomUUID().toString()
                if (tray.show(tag, title, body, id, quiet)) {
                    for (entry in taps.keys().asSequence().toList()) {
                        if (taps.getJSONObject(entry).optString("tag") == tag) removeFromTray(taps, entry)
                    }
                    taps.put(id, JSONObject().put("tag", tag).put("account", scope.account).put("instance", instance)
                        .put("origin", scope.origin).put("kid", kid).put("route", route).put("sessionId", session)
                        .put("postedAt", now()))
                }
            }
        }
    }

    /** Only a new tap starts a navigation window. Activity restoration and retries cannot extend it. */
    fun take(id: String, fresh: Boolean = true): PushTap? = store.change { state ->
        val taps = state.optJSONObject("taps") ?: return@change null
        val tap = taps.optJSONObject(id) ?: return@change null
        val scope = state.scopeForTap(tap)
        if (scope == null) {
            if (!tap.optBoolean("removedFromTray")) tray.cancel(tap.getString("tag"))
            taps.remove(id)
            return@change null
        }
        val at = now()
        if (!fresh && !tap.claimIsLive(at)) {
            tap.remove("claimed")
            tap.remove("claimedAt")
            if (tap.optBoolean("removedFromTray")) taps.remove(id)
            return@change null
        }
        if (fresh) tap.put("claimedAt", at)
        tap.put("claimed", true).put("account", scope.account).put("origin", scope.origin)
        PushTap(id, scope, tap.getString("route"), tap.opt("sessionId") as? String)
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
        taps.optJSONObject(id)?.let {
            it.remove("claimed")
            it.remove("claimedAt")
        }
        pruneTaps(taps, tray.activeTags(), now())
    }

    fun reconcileUnread(scope: PushScope, unreadSessions: Set<String>, asOf: Long): Unit = store.change { state ->
        if (state.optString("account") != scope.account) return@change
        val record = state.optJSONObject("records")?.optJSONObject(scope.instance) ?: return@change
        if (record.optString("origin") != scope.origin) return@change
        val taps = state.optJSONObject("taps") ?: return@change
        for (id in taps.keys().asSequence().toList()) {
            val tap = taps.getJSONObject(id)
            val session = tap.opt("sessionId") as? String ?: continue
            if (state.scopeForTap(tap) == scope && !tap.optBoolean("removedFromTray") && session !in unreadSessions &&
                tap.optLong("postedAt", Long.MAX_VALUE) < asOf) {
                tray.cancel(tap.getString("tag"))
                removeFromTray(taps, id)
            }
        }
        pruneTaps(taps, tray.activeTags(), now())
    }

    fun clearRetired() = store.change { state ->
        val taps = state.optJSONObject("taps") ?: JSONObject()
        val live = mutableSetOf<String>()
        for (id in taps.keys().asSequence().toList()) {
            val tap = taps.getJSONObject(id)
            if (state.scopeForTap(tap) == null) taps.remove(id)
            else if (!tap.optBoolean("removedFromTray")) live.add(tap.getString("tag"))
        }
        val active = tray.activeTags()
        for (tag in active - live) tray.cancel(tag)
        pruneTaps(taps, active, now())
    }

    private fun JSONObject.scopeForTap(tap: JSONObject): PushScope? {
        val account = opt("account") as? String ?: return null
        val instance = tap.getString("instance")
        val record = optJSONObject("records")?.optJSONObject(instance) ?: return null
        val origin = record.getString("origin")
        if (tap.has("account") || tap.has("origin")) {
            if (tap.opt("account") != account || tap.opt("origin") != origin) return null
        } else if (tap.optString("kid") != record.getString("kid")) {
            // Legacy taps only prove their origin while their original registration is still current.
            return null
        }
        return PushScope(account, instance, origin)
    }

    private fun liveTag(state: JSONObject, taps: JSONObject, active: Set<String>, scope: PushScope, identityHash: String): String? {
        for (id in taps.keys()) {
            val tap = taps.getJSONObject(id)
            val tag = tap.getString("tag")
            if (tag in active && tag.substringAfterLast(':') == identityHash && !tap.optBoolean("removedFromTray") &&
                state.scopeForTap(tap) == scope) return tag
        }
        return null
    }

    private fun JSONObject.claimIsLive(at: Long) = optBoolean("claimed") &&
        optLong("claimedAt", -1L) in (at - TAP_WINDOW_MS + 1)..at

    private fun pruneTaps(taps: JSONObject, active: Set<String>, at: Long) {
        for (id in taps.keys().asSequence().toList()) {
            val tap = taps.getJSONObject(id)
            // NotificationManager can enqueue before the tag appears in activeNotifications.
            val freshlyPosted = tap.optLong("postedAt") > at - TRAY_POST_GRACE_MS
            if (!tap.claimIsLive(at) && (tap.optBoolean("removedFromTray") ||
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
        const val TAP_WINDOW_MS = 3 * 60_000L
        const val TRAY_POST_GRACE_MS = 10_000L
    }
}
