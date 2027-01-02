package bot.avibe.android.push

import bot.avibe.android.MobileAccountSession
import org.json.JSONObject

/** Bound to one selected main frame. The installation credential, FCM token and private key stay native. */
internal class PushBridge(
    private val runtime: PushRuntime,
    private val session: MobileAccountSession,
    private val scope: PushScope,
    private val allowed: () -> Boolean,
    private val opened: () -> PushTap?,
    private val acknowledge: (String) -> Unit,
) {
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
                session.subscribePush(scope, key, params.optBoolean("forceResubscribe"), reply)
            }
            "push.unsubscribe" -> {
                require(params.length() == 0)
                runtime.unsubscribe(scope, reply)
            }
            "push.confirm" -> reply(runCatching {
                require(allowed() && params.length() == 1)
                coordinator.confirm(scope, params.getString("endpoint"))
                JSONObject()
            })
            "push.openedReady" -> reply(runCatching {
                require(params.length() == 0)
                val tap = opened()?.takeIf { it.scope == scope && coordinator.ownsDisplay(scope) }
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
