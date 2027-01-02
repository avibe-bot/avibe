package bot.avibe.android.push

import org.json.JSONArray
import org.json.JSONObject
import java.security.KeyFactory
import java.security.spec.PKCS8EncodedKeySpec
import java.util.UUID

internal interface PushToken {
    fun start() {}
    fun current(): String
    fun delete()
}

internal fun interface PushBinding {
    fun bind(id: String, authorization: String, generation: Long): RelayResponse
}

internal data class PushScope(val account: String, val instance: String, val origin: String)

internal fun JSONObject.receiver() = ReceiverKey(
    KeyFactory.getInstance("EC").generatePrivate(PKCS8EncodedKeySpec(decodeBase64Url(getString("private")))),
    decodeBase64Url(getString("public")), decodeBase64Url(getString("auth")),
)

internal fun JSONObject.subscription() = JSONObject().put("endpoint", "$RELAY/${getString("kid")}")
    .put("keys", JSONObject().put("p256dh", getString("public")).put("auth", getString("auth")))

internal fun JSONObject.records() = getJSONObject("records")
internal fun JSONObject.active() = optBoolean("ready") && optBoolean("confirmed")
private fun JSONObject.record(scope: PushScope): JSONObject? = optJSONObject("records")?.optJSONObject(scope.instance)
    ?.takeIf { optString("account") == scope.account && it.optString("origin") == scope.origin }
private fun JSONObject.authorization() = "AvibeInstallation ${getString("id")}.${getString("secret")}"
private fun JSONObject.installation() = "/installations/${getString("id")}"
private fun JSONObject.generation() = getLong("generation")
private data class PushActivation(val id: String, val generation: Long)
private fun JSONObject.activation() = PushActivation(getString("id"), generation())
private fun JSONObject.requireCurrent(activation: PushActivation) {
    check(optString("id") == activation.id && optLong("generation") == activation.generation && has("account"))
}

/** Network calls are serialized separately from state. A local opt-out never waits for a response. */
internal class PushCoordinator(
    private val store: PushStore,
    private val relay: PushRelay,
    private val token: PushToken,
    private val now: () -> Long = System::currentTimeMillis,
) {
    fun consent(account: String) = store.change { state ->
        check(!state.has("account") || state.getString("account") == account)
        if (!state.has("account")) {
            if (!state.has("id")) state.put("id", UUID.randomUUID().toString()).put("secret", randomId())
            state.put("generation", Math.addExact(state.optLong("generation"), 1L))
                .put("account", account).put("records", JSONObject())
        }
    }

    fun retire(account: String? = null) = store.retire { state ->
        if (state.has("account") && (account == null || state.getString("account") == account)) {
            if (state.optBoolean("bindSent")) state.put("revoke", state.generation())
            val pending = state.optJSONObject("deletions") ?: JSONObject().also { state.put("deletions", it) }
            val records = state.records()
            for (instance in records.keys()) {
                val record = records.getJSONObject(instance)
                val retired = JSONObject().put("account", state.getString("account"))
                    .put("instance", instance).put("origin", record.getString("origin"))
                // Keep only the exact request, never the retired key, until its outcome is known.
                if (record.optBoolean("sent") && !record.optBoolean("ready")) {
                    retired.put("create", registrationBody(record, state.generation()))
                }
                pending.put(record.getString("kid"), retired)
            }
            if (state.optBoolean("tokenRequested")) state.put("deleteToken", true)
            for (key in listOf("account", "records", "token", "tokenRequested", "bindSent", "providerReady", "unavailable", "seen", "taps")) {
                state.remove(key)
            }
        }
    }

    fun enabled(account: String) = store.change { it.optString("account") == account }
    fun ownsDisplay(scope: PushScope) = store.change { it.optBoolean("providerReady") && it.record(scope)?.active() == true }

    fun status(scope: PushScope, vapid: String?): JSONObject = store.change { state ->
        val enabled = state.optString("account") == scope.account
        val record = state.record(scope)
        val on = record != null && vapid != null && record.optString("hash") == vapidHash(vapid) &&
            record.optBoolean("ready") && state.optBoolean("providerReady")
        val result = if (on) record.subscription() else JSONObject()
        result.put("state", if (on) "on" else if (enabled) "off" else "unavailable")
            .put("permission", if (enabled) "granted" else "denied")
            .put("revokeState", if (record == null) "absent" else "active")
        val pending = state.optJSONObject("deletions")
        val retired = pending?.keys()?.asSequence()?.firstOrNull { kid ->
            val target = pending.getJSONObject(kid)
            target.optString("account") == scope.account && target.optString("instance") == scope.instance &&
                target.optString("origin") == scope.origin
        }
        if (!on && record != null) result.put("endpoint", "$RELAY/${record.getString("kid")}")
        if (record == null && retired != null) result.put("endpoint", "$RELAY/$retired").put("revokeState", "pending")
        result
    }

    fun confirm(scope: PushScope, endpoint: String) = store.change { state ->
        val record = checkNotNull(state.record(scope))
        check(record.optBoolean("ready") && endpoint == "$RELAY/${record.getString("kid")}")
        record.put("confirmed", true)
    }

    fun cleanup() {
        store.serialized { cleanupLocked() }
    }

    private fun cleanupLocked(): Boolean {
        val state = store.change { it }
        val deletion = if (state.optBoolean("deleteToken")) runCatching {
            token.delete()
            store.change { if (it.optString("id") == state.optString("id")) it.remove("deleteToken") }
        } else null
        if (state.has("revoke")) {
            val generation = state.getLong("revoke")
            reconcileCreates(state)
            val revoked = revoke(state, generation)
            if (revoked) {
                store.change {
                    if (it.optString("id") == state.getString("id")) {
                        if (it.optLong("revoke") == generation) it.remove("revoke")
                        it.forgetDeletions(state)
                    }
                }
            }
            deletion?.getOrThrow()
            return revoked
        }
        deletion?.getOrThrow()
        val pending = state.optJSONObject("deletions") ?: return true
        for (kid in pending.keys()) {
            val response = send("DELETE", "/registrations/$kid", state.authorization(), null)
            if (!response.relayNotFound("registration_not_found")) {
                val reply = response.success(200)
                check(reply.getString("registration_id") == kid && reply.opt("revoked") == true)
            }
            store.change { it.optJSONObject("deletions")?.remove(kid) }
        }
        return true
    }

    private fun registrationBody(record: JSONObject, generation: Long) = JSONObject()
        .put("bind_generation", generation).put("vapid_key_sha256", record.getString("hash"))
        .put("replaces_registration_ids", record.getJSONArray("replaces"))

    /** A lost PUT can still commit. Resolve the captured ID before sending its generation's revoke. */
    private fun reconcileCreates(state: JSONObject) {
        val pending = state.optJSONObject("deletions") ?: return
        for (kid in pending.keys()) {
            val body = pending.getJSONObject(kid).optJSONObject("create") ?: continue
            val response = send("PUT", "/registrations/$kid", state.authorization(), body)
            val terminal = response.json.opt("ok") == false && when (response.status) {
                409 -> response.error in setOf("stale_generation", "replacement_set_changed", "registration_id_reuse")
                410 -> response.error == "registration_revoked"
                else -> false
            }
            if (!terminal) validateRegistration(response, kid, body)
            store.change { current ->
                if (current.optString("id") == state.getString("id")) {
                    current.optJSONObject("deletions")?.optJSONObject(kid)?.remove("create")
                }
            }
        }
    }

    private fun validateRegistration(response: RelayResponse, kid: String, body: JSONObject) {
        val reply = response.success(200, 201)
        check(reply.getString("registration_id") == kid && reply.getString("endpoint") == "$RELAY/$kid" &&
            reply.getLong("bind_generation") == body.getLong("bind_generation") &&
            reply.getString("vapid_key_sha256") == body.getString("vapid_key_sha256"))
    }

    private fun RelayResponse.relayNotFound(code: String) = status == 404 && error == code && json.opt("ok") == false

    private fun revoke(state: JSONObject, generation: Long): Boolean {
        val path = "${state.installation()}/revoke"
        val authorization = state.authorization()
        fun sendRevoke(through: Long) = send("POST", path, authorization,
            JSONObject().put("through_bind_generation", through))
        fun RelayResponse.validate(through: Long) {
            val reply = success(200)
            check(reply.getString("installation_id") == state.getString("id") &&
                reply.getLong("through_bind_generation") == through && reply.opt("revoked") == true)
        }

        val response = sendRevoke(generation)
        // A bind can still arrive after a missing installation or a lower generation is observed.
        if (response.relayNotFound("installation_not_found")) return false
        if (response.status == 409 && response.error == "stale_generation") {
            val reported = when (val field = response.json.opt("bind_generation")) {
                is Int -> field.toLong()
                is Long -> field
                else -> error("invalid_revoke_generation")
            }
            check(response.json.opt("ok") == false && response.json.opt("installation_id") == state.getString("id") &&
                reported in 1 until generation)
            val lower = sendRevoke(reported)
            if (!lower.relayNotFound("installation_not_found")) lower.validate(reported)
            return false
        }
        response.validate(generation)
        return true
    }

    private fun JSONObject.forgetDeletions(snapshot: JSONObject) {
        val pending = optJSONObject("deletions") ?: return
        snapshot.optJSONObject("deletions")?.keys()?.forEach { pending.remove(it) }
        if (pending.length() == 0) remove("deletions")
    }

    fun unsubscribe(scope: PushScope) {
        store.change { state ->
            val record = state.record(scope) ?: return@change
            val pending = state.optJSONObject("deletions") ?: JSONObject().also { state.put("deletions", it) }
            pending.put(record.getString("kid"), JSONObject().put("account", scope.account)
                .put("instance", scope.instance).put("origin", scope.origin))
            state.records().remove(scope.instance)
        }
        store.serialized { check(cleanupLocked()) { "push_revoke_pending" } }
    }

    fun subscribe(scope: PushScope, vapid: String, force: Boolean, binding: PushBinding): JSONObject {
        val hash = vapidHash(vapid)
        val activation = store.change { check(it.optString("account") == scope.account); it.activation() }
        return store.serialized {
            // A verified missing or lower relay generation leaves cleanup pending. A newer bind can fence it.
            cleanupLocked()
            val reply = bind(activation, binding)
            register(scope, activation, hash, force, reply.getJSONArray("active_registration_ids"))
        }
    }

    /** A previously valid token may have been invalidated since the last foreground session. */
    fun recheck(account: String, binding: PushBinding) = store.serialized {
        val activation = store.change {
            if (it.optString("account") == account && it.optBoolean("tokenRequested")) it.activation() else null
        } ?: return@serialized
        bind(activation, binding)
    }

    private fun reconcileActive(activation: PushActivation, active: JSONArray, bindState: JSONObject) {
        val ids = (0 until active.length()).map(active::getString)
        store.change { state ->
            state.requireCurrent(activation)
            val retired = bindState.optLong("revoke")
            if (retired in 1 until activation.generation && state.optLong("revoke") == retired) {
                // The higher bind revoked older rows and fenced any late lower-generation bind.
                state.remove("revoke")
                state.forgetDeletions(bindState)
            }
            val records = state.records()
            for (instance in records.keys()) {
                val record = records.getJSONObject(instance)
                if (record.getString("kid") !in ids && record.optBoolean("ready")) {
                    record.put("confirmed", false).put("ready", false).put("revoked", true)
                }
            }
        }
    }

    private fun bind(activation: PushActivation, binding: PushBinding): JSONObject {
        val generation = activation.generation
        val state = store.change { it.requireCurrent(activation); it.put("bindSent", true) }
        val reply = withRetryLimit("binding") { binding.bind(state.getString("id"), state.authorization(), generation) }.success(200, 201)
        check(reply.getString("installation_id") == state.getString("id") && reply.getLong("bind_generation") == generation)
        reconcileActive(activation, reply.getJSONArray("active_registration_ids"), state)
        val provider = if (reply.isNull("provider") && reply.has("provider")) null else reply.getJSONObject("provider")
        val invalid = provider?.getBoolean("invalid") == true
        store.change {
            it.requireCurrent(activation)
            it.put("tokenRequested", true)
            if (invalid || provider == null) it.put("providerReady", false)
        }
        if (invalid) token.delete()
        val current = currentToken(activation)
        val matches = provider != null && !invalid && provider.getString("device_token_sha256") == current.toByteArray().digest() &&
            provider.getString("topic") == TOPIC && provider.getString("environment") == "production" &&
            provider.getLong("provider_generation") == state.optLong("providerGeneration") && state.optString("token") == current
        if (!matches) patch(activation, current, invalid)
        else store.change { it.requireCurrent(activation); it.put("providerReady", true) }
        return reply
    }

    fun refreshToken() = store.serialized {
        val activation = store.change {
            if (it.has("account") && it.optBoolean("tokenRequested") && !it.optBoolean("unavailable")) it.activation() else null
        } ?: return@serialized
        val current = currentToken(activation)
        if (store.change { it.requireCurrent(activation); it.optString("token") != current || !it.optBoolean("providerReady") }) {
            patch(activation, current, false)
        }
    }

    private fun currentToken(activation: PushActivation): String = try {
        token.current()
    } catch (failure: Exception) {
        // A failed recheck must not keep remote display ownership or hide the next retry.
        store.change { state ->
            if (state.has("account") && state.activation() == activation) state.put("providerReady", false)
        }
        throw failure
    }

    private fun patch(activation: PushActivation, current: String, invalid: Boolean) {
        require(current.matches(Regex("[A-Za-z0-9_:.\\-]{32,2048}")))
        val state = store.change {
            it.requireCurrent(activation)
            if (invalid || it.optString("token") != current || it.optBoolean("providerReady")) {
                it.put("providerGeneration", Math.addExact(it.optLong("providerGeneration"), 1L))
            }
            it.put("token", current)
        }
        val number = state.getLong("providerGeneration")
        val body = JSONObject().put("provider_generation", number).put("device_token", current)
            .put("topic", TOPIC).put("environment", "production")
        val response = send("PATCH", "${state.installation()}/provider", state.authorization(), body)
        if (response.status == 503 && response.error == "relay_unavailable") {
            store.change { it.requireCurrent(activation); it.put("unavailable", true).put("providerReady", false) }
        }
        val reply = response.success(200)
        check(reply.getString("installation_id") == state.getString("id") && reply.getLong("provider_generation") == number &&
            reply.getString("device_token_sha256") == current.toByteArray().digest() && reply.getString("topic") == TOPIC &&
            reply.getString("environment") == "production" && !reply.getBoolean("invalid"))
        store.change { it.requireCurrent(activation); it.put("providerReady", true).remove("unavailable") }
    }

    private fun register(scope: PushScope, activation: PushActivation, hash: String, force: Boolean, active: JSONArray): JSONObject {
        val generation = activation.generation
        val ids = (0 until active.length()).map { active.getString(it).also { id -> require(registrationId.matches(id)) } }
        val state = store.change { data ->
            data.requireCurrent(activation)
            val old = data.records().optJSONObject(scope.instance)
            if (old == null || old.optString("hash") != hash || old.optString("origin") != scope.origin ||
                old.optBoolean("revoked") || old.optBoolean("ready") && force) {
                val key = ReceiverKey.generate()
                val replacements = JSONArray()
                if (old != null && old.getString("kid") in ids) replacements.put(old.getString("kid"))
                val record = JSONObject().put("kid", randomId()).put("origin", scope.origin).put("hash", hash)
                    .put("private", key.privateKey.encoded.base64Url()).put("public", key.publicKey.base64Url())
                    .put("auth", key.auth.base64Url()).put("replaces", replacements)
                data.records().put(scope.instance, record)
            }
            data
        }
        val record = checkNotNull(state.record(scope))
        val kid = record.getString("kid")
        if (!record.optBoolean("ready")) {
            val body = store.change { current ->
                current.requireCurrent(activation)
                val saved = checkNotNull(current.record(scope))
                check(saved.getString("kid") == kid)
                saved.put("sent", true)
                registrationBody(saved, generation)
            }
            val response = send("PUT", "/registrations/$kid", state.authorization(), body)
            if (response.status == 409 && response.error == "replacement_set_changed") {
                val activeIds = response.json.getJSONArray("active_registration_ids")
                val observed = (0 until activeIds.length()).map { activeIds.getString(it).also { id -> require(registrationId.matches(id)) } }
                val known = record.getJSONArray("replaces")
                // The relay can report other instances. Never authorize cross-instance deletion.
                val scoped = (0 until known.length()).map(known::getString).filter { it in observed }
                store.change { it.requireCurrent(activation); it.record(scope)?.put("replaces", JSONArray(scoped))?.remove("sent") }
                error("registration_changed")
            }
            if (response.status == 410 && response.error == "registration_revoked") {
                store.change { it.requireCurrent(activation); it.record(scope)?.put("revoked", true)?.remove("sent") }
            }
            validateRegistration(response, kid, body)
        }
        return store.change {
            it.requireCurrent(activation)
            val saved = checkNotNull(it.record(scope))
            check(saved.getString("kid") == kid)
            saved.remove("sent")
            saved.put("ready", true).subscription()
        }
    }

    private fun send(method: String, path: String, authorization: String, body: JSONObject?): RelayResponse =
        withRetryLimit(method) { relay.send(method, path, authorization, body) }

    private fun withRetryLimit(operation: String, request: () -> RelayResponse): RelayResponse {
        val key = "retry:$operation"
        check(store.change { it.optLong(key) <= now() })
        val response = request()
        if (response.status == 429 || response.status == 503) {
            val seconds = response.retryAfter?.coerceAtLeast(0) ?: 0
            store.change { it.put(key, now() + seconds * 1000L) }
        }
        return response
    }

    private fun vapidHash(value: String): String = decodeBase64Url(value).also { WebPushCrypto.publicKey(it) }.digest()
}
