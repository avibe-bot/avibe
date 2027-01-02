package bot.avibe.android.push

import org.json.JSONArray
import org.json.JSONObject
import org.junit.Assert.*
import org.junit.Test
import java.util.UUID

internal class TestStore : PushStore {
    private var state = JSONObject()
    override fun <T> change(block: (JSONObject) -> T): T {
        val snapshot = JSONObject(state.toString())
        return block(snapshot).also { state = JSONObject(snapshot.toString()) }
    }
    override fun <T> serialized(block: () -> T) = block()
}

/** The relay owns the generation fence, including a delayed PATCH with a higher provider generation. */
private class FakeRelay : PushRelay, PushBinding, PushToken {
    var generation = 0L
    var revoked = false
    var provider: JSONObject? = null
    var unavailable = false
    var tokenUnavailable = false
    var nextError: RelayResponse? = null
    val revokeRequests = mutableListOf<Long>()
    var lastReplacements: List<String> = emptyList()
    var calls = mutableListOf<String>()
    var token = "a".repeat(40)
    val active = mutableSetOf<String>()
    var afterSend: (String) -> Unit = {}
    private lateinit var id: String
    private lateinit var credential: String
    override fun current() = token.also {
        calls.add("token")
        if (tokenUnavailable) error("Google unavailable")
    }
    override fun delete() { calls.add("deleteToken"); token = UUID.randomUUID().toString() }

    override fun bind(id: String, authorization: String, generation: Long): RelayResponse {
        calls.add("bind")
        assertEquals(4, UUID.fromString(id).version())
        assertTrue(authorization.startsWith("AvibeInstallation $id."))
        assertEquals(32, decodeBase64Url(authorization.substringAfter('.')).size)
        if (this.generation == 0L) {
            this.id = id
            credential = authorization
        }
        assertEquals(credential, authorization)
        if (generation < this.generation) return error(409, "stale_bind_generation")
        if (generation > this.generation) {
            this.generation = generation
            revoked = false
            active.clear()
        }
        return ok().put("bind_generation", generation).put("provider", provider ?: JSONObject.NULL)
            .put("active_registration_ids", JSONArray(active)).response()
    }

    private fun ok() = JSONObject().put("ok", true).put("installation_id", id)
    private fun JSONObject.response() = RelayResponse(200, this)
    private fun error(code: Int, reason: String) = RelayResponse(code,
        JSONObject().put("ok", false).put("error", JSONObject().put("code", reason)))

    override fun send(method: String, path: String, authorization: String, body: JSONObject?): RelayResponse {
        calls.add(method)
        if (generation == 0L) return error(404, "installation_not_found")
        assertEquals(credential, authorization)
        nextError?.let { nextError = null; return it }
        val kid = path.substringAfterLast('/')
        val response = when (method) {
            "PATCH" -> {
                assertEquals("/installations/$id/provider", path)
                if (revoked) return error(409, "stale_generation")
                if (unavailable) return error(503, "relay_unavailable")
                val patch = body!!
                assertEquals("production", patch.getString("environment"))
                assertEquals("bot.avibe.android", patch.getString("topic"))
                ok().put("provider_generation", patch.getLong("provider_generation"))
                    .put("topic", TOPIC).put("environment", "production").put("invalid", false)
                    .put("device_token_sha256", patch.getString("device_token").toByteArray().digest())
                    .also { provider = it }.response()
            }
            "PUT" -> {
                if (revoked || body!!.getLong("bind_generation") != generation) return error(409, "stale_generation")
                assertTrue(registrationId.matches(kid))
                val replaces = body.getJSONArray("replaces_registration_ids")
                lastReplacements = (0 until replaces.length()).map(replaces::getString)
                for (id in lastReplacements) active.remove(id)
                active.add(kid)
                ok().put("registration_id", kid).put("endpoint", "$RELAY/$kid").put("bind_generation", generation)
                    .put("vapid_key_sha256", body.getString("vapid_key_sha256")).response()
            }
            "POST" -> {
                assertEquals("/installations/$id/revoke", path)
                val through = body!!.getLong("through_bind_generation")
                revokeRequests.add(through)
                if (through > generation) return RelayResponse(409, JSONObject()
                    .put("ok", false).put("installation_id", id).put("bind_generation", generation)
                    .put("error", JSONObject().put("code", "stale_generation")
                        .put("message", "The registration bind generation is not current.")))
                if (through == generation) {
                    revoked = true
                    active.clear()
                    provider = null
                }
                ok().put("through_bind_generation", through).put("revoked", true).response()
            }
            "DELETE" -> {
                active.remove(kid)
                ok().put("registration_id", kid).put("revoked", true).response()
            }
            else -> error("unexpected method")
        }
        afterSend(method)
        return response
    }

    fun late(method: String): RelayResponse = send(method, if (method == "PATCH") "/installations/$id/provider" else "/registrations/${randomId()}",
        credential, JSONObject().put("provider_generation", Long.MAX_VALUE).put("bind_generation", generation))
}

class PushCoordinatorTest {
    private val relay = FakeRelay()
    private val store = TestStore()
    private val coordinator = PushCoordinator(store, relay, relay)
    private val scope = PushScope("alice", "one", "https://one.example")
    private val vapid = ReceiverKey.generate().publicKey.base64Url()
    private fun subscribe(target: PushScope = scope, key: String = vapid) =
        coordinator.subscribe(target, key, false, relay).getString("endpoint")

    @Test fun noConsentMeansNoTokenOrNetworkEvenOnAutomaticRegistration() {
        assertEquals("denied", coordinator.status(scope, vapid).getString("permission"))
        assertTrue(runCatching { subscribe() }.isFailure)
        coordinator.refreshToken()
        coordinator.cleanup()
        assertTrue(relay.calls.isEmpty())
    }

    @Test fun onlyTheConfirmedInstanceOwnsDisplayAndDeletingOneLeavesTheOthers() {
        coordinator.consent(scope.account)
        val endpoint = subscribe()
        assertFalse(coordinator.ownsDisplay(scope))
        coordinator.confirm(scope, endpoint)
        assertTrue(coordinator.ownsDisplay(scope))
        assertFalse(coordinator.ownsDisplay(scope.copy(account = "bob")))
        assertFalse(coordinator.ownsDisplay(scope.copy(origin = "https://other.example")))
        val other = scope.copy(instance = "two")
        coordinator.confirm(other, subscribe(other, ReceiverKey.generate().publicKey.base64Url()))
        coordinator.unsubscribe(scope)
        assertFalse(coordinator.ownsDisplay(scope))
        assertTrue(coordinator.ownsDisplay(other))
        assertNotNull(relay.provider)
        assertEquals(1, relay.active.size)
        assertEquals(1, relay.calls.count { it == "PATCH" })
    }

    @Test fun disablingNotificationsFencesLateWritesAndReopeningResendsToken() = retireAndReopen(null, scope)
    @Test fun logoutFencesLateWritesAndReopeningResendsToken() = retireAndReopen(scope.account, scope)
    @Test fun switchingAccountsFencesLateWritesAndReopeningResendsToken() = retireAndReopen(scope.account, scope.copy(account = "bob"))

    private fun retireAndReopen(account: String?, next: PushScope) {
        coordinator.consent(scope.account)
        val endpoint = subscribe()
        coordinator.confirm(scope, endpoint)
        coordinator.retire(account)
        assertFalse(coordinator.ownsDisplay(scope))
        assertTrue(runCatching { subscribe() }.isFailure)
        store.change { assertFalse(it.has("records")); assertFalse(it.has("token")) }
        val restarted = PushCoordinator(store, relay, relay)
        restarted.cleanup()
        assertTrue(relay.active.isEmpty())
        assertNull(relay.provider)
        assertTrue("deleteToken" in relay.calls)
        for (method in listOf("PATCH", "PUT")) {
            val response = relay.late(method)
            assertEquals(409, response.status)
            assertEquals("stale_generation", response.error)
        }
        relay.calls.clear()
        restarted.consent(next.account)
        val fresh = restarted.subscribe(next, vapid, false, relay)
        assertNotEquals(endpoint, fresh.getString("endpoint"))
        assertEquals(2L, relay.generation)
        assertEquals(listOf("bind", "token", "PATCH", "PUT"), relay.calls)
        assertEquals(2L, relay.provider!!.getLong("provider_generation"))
    }

    @Test fun aLostRegistrationReplyIsReplayedBeforeLogoutCanRevokeTheGeneration() {
        coordinator.consent(scope.account)
        relay.afterSend = { if (it == "PUT") error("lost reply") }
        assertTrue(runCatching { subscribe() }.isFailure)
        val original = relay.active.single()
        coordinator.retire()
        assertFalse(coordinator.enabled(scope.account))
        relay.calls.clear()
        val restarted = PushCoordinator(store, relay, relay)
        assertTrue(runCatching { restarted.cleanup() }.isFailure)
        assertEquals(listOf("deleteToken", "PUT"), relay.calls)
        assertTrue(relay.revokeRequests.isEmpty())
        assertEquals(setOf(original), relay.active)
        relay.afterSend = {}
        restarted.cleanup()
        assertEquals(listOf("deleteToken", "PUT", "PUT", "POST"), relay.calls)
        assertTrue(relay.active.isEmpty())
        assertNull(relay.provider)
        assertFalse(store.change { it.has("revoke") })
    }

    @Test fun staleResponsesCannotRestoreAnOptedOutAccount() {
        for (delayed in listOf("PATCH", "PUT")) {
            coordinator.consent(scope.account)
            relay.afterSend = { if (it == delayed) coordinator.retire() }
            assertTrue(runCatching { subscribe() }.isFailure)
            assertFalse(coordinator.ownsDisplay(scope))
            coordinator.cleanup()
            assertNull(relay.provider)
            assertTrue(relay.active.isEmpty())
        }
    }

    @Test fun providerRotationAndInvalidationAdvanceGenerationWithoutChangingEndpoint() {
        coordinator.consent(scope.account)
        val endpoint = subscribe()
        coordinator.confirm(scope, endpoint)
        relay.token = "b".repeat(40)
        coordinator.refreshToken()
        assertEquals(2L, relay.provider!!.getLong("provider_generation"))
        relay.provider!!.put("invalid", true)
        coordinator.recheck(scope.account, relay)
        assertEquals(endpoint, coordinator.status(scope, vapid).getString("endpoint"))
        assertEquals(3L, relay.provider!!.getLong("provider_generation"))
        assertTrue("deleteToken" in relay.calls)
    }

    @Test fun aDisappearedRegistrationGetsANewIdInsteadOfRetryingARevokedOne() {
        coordinator.consent(scope.account)
        val old = subscribe()
        coordinator.confirm(scope, old)
        relay.active.clear()
        coordinator.recheck(scope.account, relay)
        assertFalse(coordinator.ownsDisplay(scope))
        assertNotEquals(old, subscribe())
        assertTrue(relay.lastReplacements.isEmpty())
    }

    @Test fun conflictingReplacementCannotRevokeTheOtherInstance() {
        coordinator.consent(scope.account)
        val old = subscribe()
        val other = subscribe(scope.copy(instance = "two"), ReceiverKey.generate().publicKey.base64Url())
        relay.nextError = RelayResponse(409, JSONObject().put("error", JSONObject().put("code", "replacement_set_changed"))
            .put("active_registration_ids", JSONArray(relay.active)))
        val freshKey = ReceiverKey.generate().publicKey.base64Url()
        assertTrue(runCatching { subscribe(scope, freshKey) }.isFailure)
        subscribe(scope, freshKey)
        assertEquals(listOf(old.substringAfterLast('/')), relay.lastReplacements)
        assertTrue(other.substringAfterLast('/') in relay.active)
    }

    @Test fun failedDeletesKeepTheExactEndpointUntilConfirmed() {
        coordinator.consent(scope.account)
        val old = subscribe()
        relay.nextError = RelayResponse(503, JSONObject())
        assertTrue(runCatching { coordinator.unsubscribe(scope) }.isFailure)
        assertFalse(coordinator.ownsDisplay(scope))
        assertEquals(old, coordinator.status(scope, vapid).getString("endpoint"))
        assertEquals("pending", coordinator.status(scope, vapid).getString("revokeState"))
        assertFalse(coordinator.status(scope.copy(account = "bob"), vapid).has("endpoint"))
        coordinator.cleanup()
        assertEquals("absent", coordinator.status(scope, vapid).getString("revokeState"))
    }

    @Test fun olderRelayGenerationCanBeRevokedWithoutForgettingTheOutstandingBind() {
        coordinator.consent(scope.account)
        subscribe()
        coordinator.retire()
        coordinator.cleanup()
        coordinator.consent(scope.account)
        lateinit var delayedBind: () -> RelayResponse
        val offline = PushBinding { id, auth, generation ->
            delayedBind = { relay.bind(id, auth, generation) }
            RelayResponse(401, JSONObject())
        }
        assertTrue(runCatching { coordinator.subscribe(scope, vapid, false, offline) }.isFailure)
        coordinator.retire()
        coordinator.cleanup()
        assertEquals(listOf(1L, 2L, 1L), relay.revokeRequests)
        assertEquals(2L, store.change { it.getLong("revoke") })
        assertEquals(200, delayedBind().status)
        coordinator.cleanup()
        assertEquals(listOf(1L, 2L, 1L, 2L), relay.revokeRequests)
        assertFalse(store.change { it.has("revoke") })
    }

    @Test fun aNewerBindCanFenceAnOutstandingBindWhenTheRelayIsStillBehind() {
        coordinator.consent(scope.account)
        subscribe()
        coordinator.retire()
        coordinator.cleanup()
        coordinator.consent(scope.account)
        lateinit var delayedBind: () -> RelayResponse
        val offline = PushBinding { id, auth, generation ->
            if (generation == 2L) delayedBind = { relay.bind(id, auth, generation) }
            RelayResponse(401, JSONObject())
        }
        assertTrue(runCatching { coordinator.subscribe(scope, vapid, false, offline) }.isFailure)
        coordinator.retire()
        val next = scope.copy(account = "bob")
        coordinator.consent(next.account)
        assertTrue(runCatching { coordinator.subscribe(next, vapid, false, offline) }.isFailure)
        assertEquals(2L, store.change { it.getLong("revoke") })
        subscribe(next)
        assertEquals(3L, relay.generation)
        assertFalse(store.change { it.has("revoke") })
        assertEquals("stale_bind_generation", delayedBind().error)
        assertEquals(1, relay.active.size)
    }

    @Test fun aMissingInstallationCanStillReceiveAnOutstandingFirstBind() {
        coordinator.consent(scope.account)
        lateinit var delayedBind: () -> RelayResponse
        val offline = PushBinding { id, auth, generation ->
            delayedBind = { relay.bind(id, auth, generation) }
            RelayResponse(401, JSONObject())
        }
        assertTrue(runCatching { coordinator.subscribe(scope, vapid, false, offline) }.isFailure)
        coordinator.retire()
        assertTrue(runCatching { coordinator.unsubscribe(scope) }.isFailure)
        assertEquals(1L, store.change { it.getLong("revoke") })
        assertEquals(200, delayedBind().status)
        coordinator.cleanup()
        assertEquals(listOf(1L), relay.revokeRequests)
        assertFalse(store.change { it.has("revoke") })
    }

    @Test fun malformedStaleGenerationNeverAuthorizesALowerRevoke() {
        coordinator.consent(scope.account)
        subscribe()
        coordinator.retire()
        coordinator.cleanup()
        coordinator.consent(scope.account)
        val offline = PushBinding { _, _, _ -> RelayResponse(401, JSONObject()) }
        assertTrue(runCatching { coordinator.subscribe(scope, vapid, false, offline) }.isFailure)
        coordinator.retire()
        val installation = store.change { it.getString("id") }
        val malformed = listOf(installation to 0, installation to "1", installation to 2, "foreign" to 1)
        for ((id, generation) in malformed) {
            relay.nextError = RelayResponse(409, JSONObject().put("ok", false).put("installation_id", id)
                .put("bind_generation", generation).put("error", JSONObject().put("code", "stale_generation")))
            assertTrue(runCatching { coordinator.cleanup() }.isFailure)
            assertEquals(listOf(1L), relay.revokeRequests)
            assertEquals(2L, store.change { it.getLong("revoke") })
        }
    }

    @Test fun onlyRecognizedRelayNotFoundAcknowledgesAnExactRegistrationDeletion() {
        coordinator.consent(scope.account)
        val endpoint = subscribe()
        relay.nextError = RelayResponse(404, JSONObject())
        assertTrue(runCatching { coordinator.unsubscribe(scope) }.isFailure)
        assertEquals(endpoint, coordinator.status(scope, vapid).getString("endpoint"))
        relay.nextError = RelayResponse(404, JSONObject().put("ok", false)
            .put("error", JSONObject().put("code", "registration_not_found")))
        coordinator.cleanup()
        assertEquals("absent", coordinator.status(scope, vapid).getString("revokeState"))
    }

    @Test fun proxyNotFoundCannotAcknowledgeAnInstallationRevoke() {
        coordinator.consent(scope.account)
        subscribe()
        coordinator.retire()
        relay.nextError = RelayResponse(404, JSONObject())
        assertTrue(runCatching { coordinator.cleanup() }.isFailure)
        assertEquals(1L, store.change { it.getLong("revoke") })
        coordinator.cleanup()
        assertFalse(store.change { it.has("revoke") })
    }

    @Test fun aResponseFromTheDiscardedInstallationCannotRestoreProviderState() {
        coordinator.consent(scope.account)
        val old = store.change { it.getString("id") }
        relay.afterSend = { method ->
            if (method == "PATCH") {
                store.change { it.keys().asSequence().toList().forEach(it::remove) }
                coordinator.consent(scope.account)
            }
        }
        assertTrue(runCatching { subscribe() }.isFailure)
        store.change {
            assertNotEquals(old, it.getString("id"))
            assertFalse(it.optBoolean("providerReady"))
        }
        assertFalse("PUT" in relay.calls)
    }

    @Test fun lostRotationResponseDoesNotStartASecondDisplayPath() {
        coordinator.consent(scope.account)
        coordinator.confirm(scope, subscribe())
        relay.token = "b".repeat(40)
        relay.afterSend = { if (it == "PATCH") error("lost reply") }
        assertTrue(runCatching { coordinator.refreshToken() }.isFailure)
        assertTrue(coordinator.ownsDisplay(scope))
        relay.afterSend = {}
        coordinator.recheck(scope.account, relay)
        assertTrue(coordinator.ownsDisplay(scope))
    }

    @Test fun retryAfterSurvivesAProcessRestart() {
        var clock = 1000L
        val first = PushCoordinator(store, relay, relay) { clock }
        first.consent(scope.account)
        relay.nextError = RelayResponse(429, JSONObject(), 30)
        assertTrue(runCatching { first.subscribe(scope, vapid, false, relay) }.isFailure)
        val next = PushCoordinator(store, relay, relay) { clock }
        clock += 29_000
        assertTrue(runCatching { next.subscribe(scope, vapid, false, relay) }.isFailure)
        assertEquals(1, relay.calls.count { it == "PATCH" })
        clock += 1_000
        next.subscribe(scope, vapid, false, relay)
        assertEquals(2, relay.calls.count { it == "PATCH" })
    }

    @Test fun aGoogleFailureRestoresLocalAlertsAndTheNextReconcileRecoversTheSameEndpoint() {
        coordinator.consent(scope.account)
        val endpoint = subscribe()
        coordinator.confirm(scope, endpoint)
        relay.tokenUnavailable = true
        assertTrue(runCatching { coordinator.recheck(scope.account, relay) }.isFailure)
        assertFalse(coordinator.ownsDisplay(scope))
        assertEquals("off", coordinator.status(scope, vapid).getString("state"))
        relay.tokenUnavailable = false
        assertEquals(endpoint, subscribe())
        assertTrue(coordinator.ownsDisplay(scope))
        assertEquals("on", coordinator.status(scope, vapid).getString("state"))
    }

    @Test fun unavailableRelayFallsBackAndRetriesTheSameGenerationOnNextStart() {
        coordinator.consent(scope.account)
        relay.unavailable = true
        assertTrue(runCatching { subscribe() }.isFailure)
        assertFalse(coordinator.ownsDisplay(scope))
        assertTrue(relay.active.isEmpty())
        relay.unavailable = false
        PushCoordinator(store, relay, relay).subscribe(scope, vapid, false, relay)
        assertEquals(1L, relay.provider!!.getLong("provider_generation"))
    }
}
