package bot.avibe.android.push

import bot.avibe.android.MobileAccountSession
import org.json.JSONObject

/** Bound to one selected main frame. The installation credential, FCM token and private key stay native. */
internal class PushBridge(
    private val runtime: PushRuntime,
    private val session: MobileAccountSession,
    private val scope: PushScope,
    private val allowed: () -> Boolean,
    private val changed: () -> Unit,
    private val opened: () -> PushTap?,
    private val acknowledge: (String) -> Unit,
) {
    fun reconcile(params: JSONObject): Boolean {
        val snapshot = unreadSnapshot(params) ?: return false
        return try {
            runtime.delivery.reconcileUnread(scope, snapshot.sessions, snapshot.asOf)
            true
        } catch (_: PushStorageException) {
            false
        }
    }

    fun call(method: String, params: JSONObject, reply: (Result<JSONObject>) -> Unit) {
        val coordinator = runtime.coordinator
        val key = params.opt("vapidPublicKey") as? String
        when (method) {
            "push.status" -> reply(runCatching {
                require(params.length() == 0 || params.length() == 1 && key != null)
                val status = coordinator.status(scope, key)
                if (!allowed()) {
                    status.remove("keys")
                    status.put("state", "unavailable").put("permission", "denied")
                }
                status
            })
            "push.subscribe" -> {
                if (!allowed() || key == null || params.length() != (if (params.has("forceResubscribe")) 2 else 1) ||
                    params.has("forceResubscribe") && params.opt("forceResubscribe") !is Boolean || !coordinator.enabled(scope.account)) {
                    reply(Result.failure(IllegalStateException("push_unavailable")))
                    return
                }
                session.subscribePush(scope, key, params.optBoolean("forceResubscribe")) { result ->
                    reply(result)
                    changed()
                }
            }
            "push.unsubscribe" -> {
                require(params.length() == 0)
                runtime.unsubscribe(scope) { result ->
                    reply(result)
                    changed()
                }
            }
            "push.confirm" -> reply(runCatching {
                require(allowed() && params.length() == 1)
                coordinator.confirm(scope, params.getString("endpoint"))
                changed()
                JSONObject()
            })
            "push.openedReady" -> reply(runCatching {
                require(params.length() == 0)
                val tap = opened()?.takeIf { it.scope == scope && runtime.delivery.take(it.id, fresh = false)?.scope == scope }
                JSONObject().apply { if (tap != null) put("id", tap.id).put("url", tap.route) }
            })
            "push.openedAck" -> reply(runCatching {
                require(params.length() == 1)
                acknowledge(params.getString("id"))
                JSONObject()
            })
            else -> reply(Result.failure(IllegalArgumentException("unsupported")))
        }
    }
}

internal data class UnreadSnapshot(val sessions: Set<String>, val asOf: Long)

/** A partial or invalid snapshot must never dismiss a notification. */
internal fun unreadSnapshot(params: JSONObject): UnreadSnapshot? {
    if (params.length() != 2) return null
    val sessions = params.optJSONArray("unreadSessions") ?: return null
    if (sessions.length() > 1000) return null
    val asOf = (params.opt("asOf") as? Number)?.toDouble() ?: return null
    if (!asOf.isFinite() || asOf < 0 || asOf > System.currentTimeMillis() || asOf.toLong().toDouble() != asOf) return null
    val ids = mutableSetOf<String>()
    for (i in 0 until sessions.length()) {
        val id = sessions.opt(i) as? String ?: return null
        if (id.length !in 1..200 || !ids.add(id)) return null
    }
    return UnreadSnapshot(ids, asOf.toLong())
}
