package bot.avibe.android.push

import org.json.JSONObject
import org.junit.Assert.*
import org.junit.Test
import org.junit.Rule
import org.junit.rules.TemporaryFolder
import java.nio.ByteBuffer
import java.security.SecureRandom
import javax.crypto.Cipher
import javax.crypto.KeyAgreement
import javax.crypto.Mac
import javax.crypto.spec.GCMParameterSpec
import javax.crypto.spec.SecretKeySpec

class PushDeliveryTest {
    @get:Rule val folder = TemporaryFolder()
    private data class Posted(val tag: String, val title: String, val body: String, val id: String, val quiet: Boolean)
    private class TestTray : PushTray {
        val active = mutableMapOf<String, Posted>()
        val history = mutableListOf<Posted>()
        override fun activeTags() = active.keys.toSet()
        override fun show(tag: String, title: String, body: String, tap: String, quiet: Boolean): Boolean {
            val entry = Posted(tag, title, body, tap, quiet)
            active[tag] = entry
            history.add(entry)
            return true
        }
        override fun cancel(tag: String) { active.remove(tag) }
    }

    private val scope = PushScope("alice", "one", "https://one.example")
    private val key = ReceiverKey.generate()
    private val kid = "A".repeat(43)
    private val store = TestStore()
    private val tray = TestTray()
    private var clock = 100_000L
    private val delivery = PushDelivery(store, tray, now = { clock })

    init {
        store.change { it.put("account", scope.account).put("providerReady", true).put("records", JSONObject()) }
        register(scope, kid, key)
    }

    private fun register(target: PushScope, id: String, receiver: ReceiverKey, ready: Boolean = true) = store.change {
        it.records().put(target.instance, JSONObject().put("kid", id).put("origin", target.origin).put("ready", ready)
            .put("private", receiver.privateKey.encoded.base64Url()).put("public", receiver.publicKey.base64Url())
            .put("auth", receiver.auth.base64Url()))
    }

    private fun registration() = store.change { it.records().getJSONObject(scope.instance) }
    private fun confirm() = store.change { it.records().getJSONObject(scope.instance).put("confirmed", true) }
    private fun message(body: String, id: String = "message1", session: String = "session1", quiet: Boolean = false) =
        JSONObject().put("title", "Avibe").put("body", body).put("message_id", id).put("session_id", session)
            .put("url", "/chat/$session").put("tag", "session:$session").put("quiet", quiet)

    @Test fun anOlderInstanceCanProveAcceptanceWithItsFirstAuthenticatedDelivery() {
        val payload = message("first words")
        delivery.receive(envelope(payload, ReceiverKey.generate()))
        assertFalse(registration().optBoolean("confirmed"))
        assertTrue(tray.history.isEmpty())
        delivery.receive(envelope(payload))
        assertTrue(registration().optBoolean("confirmed"))
        assertEquals("first words", tray.history.single().body)
    }

    @Test fun aNewCiphertextRingsAndReplacesTheExistingCardEvenWithTheSamePreview() {
        val payload = message("Same preview")
        val first = envelope(payload)
        delivery.receive(first)
        val original = tray.history.single()
        delivery.receive(envelope(payload))

        val next = ReceiverKey.generate()
        val nextKid = "B".repeat(43)
        register(scope, nextKid, next)
        delivery.receive(envelope(payload, next, nextKid))

        assertEquals(listOf("Same preview", "Same preview", "Same preview"), tray.history.map { it.body })
        assertTrue(tray.history.none { it.quiet })
        assertTrue(tray.history.all { it.tag == original.tag })
        assertEquals(3, tray.history.map { it.id }.toSet().size)
        assertEquals(tray.history.last(), tray.active.values.single())
    }

    @Test fun anIdenticalCiphertextIsSuppressedAcrossRestartUntilItsReceiptExpires() {
        val first = envelope(message("First delivery"))
        delivery.receive(first)
        delivery.receive(envelope(message("Different preview")))
        val restarted = PushDelivery(store, tray, now = { clock })
        clock += 86_399_999L
        restarted.receive(first)
        assertEquals(listOf("First delivery", "Different preview"), tray.history.map { it.body })
        clock++
        restarted.receive(first)
        assertEquals(listOf("First delivery", "Different preview", "First delivery"), tray.history.map { it.body })
    }

    @Test fun quietCiphertextOnlyUpdatesAnExistingCardAndNeverRings() {
        val early = envelope(message("Early quiet edit", quiet = true))
        delivery.receive(early)
        assertTrue(tray.history.isEmpty())
        delivery.receive(envelope(message("Original alert")))
        delivery.receive(early)
        assertEquals(listOf("Original alert"), tray.history.map { it.body })
        val edit = envelope(message("Quiet edit", quiet = true))
        delivery.receive(edit)
        delivery.receive(edit)
        assertEquals(listOf("Original alert", "Quiet edit"), tray.history.map { it.body })
        assertEquals(listOf(false, true), tray.history.map { it.quiet })
        assertEquals(tray.history.last(), tray.active.values.single())
    }

    @Test fun anOldTrayTapSurvivesASameScopeRekeyAndRemainsEligibleForUnreadReconciliation() {
        val other = scope.copy(instance = "two", origin = "https://two.example")
        val otherKey = ReceiverKey.generate()
        val otherKid = "B".repeat(43)
        register(other, otherKid, otherKey)
        delivery.receive(envelope(message("An old alert")))
        val old = tray.history.last()
        delivery.receive(envelope(message("A different instance"), otherKey, otherKid))
        val unrelated = tray.history.last()
        register(scope, "C".repeat(43), ReceiverKey.generate(), ready = false)

        delivery.clearRetired()
        assertEquals(setOf(old.tag, unrelated.tag), tray.activeTags())
        assertEquals(scope, delivery.take(old.id)?.scope)
        assertEquals("session1", delivery.take(old.id)?.sessionId)
        delivery.reconcileUnread(scope, emptySet(), ++clock)
        assertEquals(setOf(unrelated.tag), tray.activeTags())
        assertEquals("/chat/session1?msg=message1&from=notification", delivery.take(old.id)?.route)
        delivery.acknowledge(old.id)
        assertEquals(other, delivery.take(unrelated.id)?.scope)
    }

    @Test fun aQuietEditReplacesTheSameTrayCardAfterRekeyWithoutRemovingAClaimedTap() {
        delivery.receive(envelope(message("Before rekey")))
        val original = tray.history.last()
        assertNotNull(delivery.take(original.id))
        val next = ReceiverKey.generate()
        val nextKid = "B".repeat(43)
        register(scope, nextKid, next)

        delivery.receive(envelope(message("After rekey", quiet = true), next, nextKid))
        val update = tray.history.last()
        assertEquals("After rekey", update.body)
        assertTrue(update.quiet)
        assertEquals(original.tag, update.tag)
        assertNotEquals(original.id, update.id)
        assertEquals(scope, delivery.take(original.id)?.scope)
        delivery.acknowledge(original.id)
        assertEquals(update.id, tray.active.getValue(update.tag).id)
    }

    @Test fun tapsCannotCrossAnOriginChangeEvenWithTheSameInstanceId() {
        delivery.receive(envelope(message("Old origin")))
        val old = tray.history.last()
        register(scope.copy(origin = "https://replacement.example"), "B".repeat(43), ReceiverKey.generate())
        assertNull(delivery.take(old.id))
        delivery.clearRetired()
        assertFalse(old.tag in tray.activeTags())
    }

    @Test fun legacyTapsNeedTheirOriginalRegistrationToEstablishScope() {
        delivery.receive(envelope(message("Verified before rotating")))
        val verified = tray.history.last()
        delivery.receive(envelope(message("Unknown after rotating", id = "other")))
        val unknown = tray.history.last()
        store.change { state ->
            val taps = state.getJSONObject("taps")
            for (id in listOf(verified.id, unknown.id)) {
                taps.getJSONObject(id).apply { remove("account"); remove("origin") }
            }
        }
        assertEquals(scope, delivery.take(verified.id)?.scope)
        register(scope, "B".repeat(43), ReceiverKey.generate())

        delivery.clearRetired()
        assertEquals(setOf(verified.tag), tray.activeTags())
        assertEquals(scope, delivery.take(verified.id)?.scope)
        assertNull(delivery.take(unknown.id))
    }

    @Test fun aNotificationStillInTheTrayKeepsItsTapAfterReceiptsExpire() {
        confirm()
        delivery.receive(envelope(message("Friday")))
        val friday = tray.history.single()
        clock += 2 * 86_400_000L
        delivery.receive(envelope(message("Sunday", id = "message2")))
        assertTrue(friday.tag in tray.activeTags())
        assertEquals("/chat/session1?msg=message1&from=notification", delivery.take(friday.id)?.route)
    }

    @Test fun aClaimedTapSurvivesReplacementAndRestartUntilItsOwnNavigationSucceeds() {
        confirm()
        delivery.receive(envelope(message("old words")))
        val old = tray.history.single()
        assertEquals("session1", delivery.take(old.id)?.sessionId)
        delivery.receive(envelope(message("new words")))
        val replacement = tray.history.last()
        val restarted = PushDelivery(store, tray, now = { clock })
        assertEquals("/chat/session1?msg=message1&from=notification", restarted.take(old.id)?.route)
        restarted.acknowledge(old.id)
        assertNull(restarted.take(old.id))
        assertEquals(replacement.id, tray.active.getValue(old.tag).id)
        assertNotNull(restarted.take(replacement.id))
        restarted.acknowledge(replacement.id)
        assertTrue(tray.active.isEmpty())
    }

    @Test fun oldLaunchIntentsAndDelayedDiscoveryCannotReopenAnAbandonedTap() {
        delivery.receive(envelope(message("tap")))
        val id = tray.history.single().id
        assertNotNull(delivery.take(id))
        clock += 120_000L
        assertNotNull(delivery.take(id, fresh = false))
        clock += 60_000L
        assertNull(delivery.take(id, fresh = false))
        assertEquals(1, tray.active.size)
        assertNotNull(delivery.take(id)) // A new press starts its own window.
        delivery.release(id)
        assertNull(delivery.take(id, fresh = false))
        assertNotNull(delivery.take(id))
        delivery.acknowledge(id)
        assertNull(delivery.take(id))
        assertTrue(tray.active.isEmpty())
    }

    @Test fun reconciliationOnlyClearsReadSessionAlertsCoveredByTheSnapshot() {
        confirm()
        delivery.receive(envelope(message("already read")))
        val read = tray.history.last()
        assertNotNull(delivery.take(read.id))
        delivery.receive(envelope(message("still unread", id = "unread", session = "session2")))
        val unread = tray.history.last()
        delivery.receive(envelope(JSONObject().put("title", "Device").put("body", "A device signed in")
            .put("url", "/settings/remote-access").put("tag", "new-device:one").put("session_id", "workspace")))
        val device = tray.history.last()
        val snapshot = ++clock
        delivery.receive(envelope(message("newer than the snapshot", id = "new", session = "session3")))
        val newer = tray.history.last()
        delivery.reconcileUnread(scope.copy(origin = "https://other.example"), emptySet(), snapshot)
        assertTrue(read.tag in tray.activeTags())
        delivery.reconcileUnread(scope, setOf("session2"), snapshot)
        assertEquals(setOf(unread.tag, device.tag, newer.tag), tray.activeTags())
        assertNotNull(delivery.take(read.id))
    }

    @Test fun aDismissedUnclaimedTapIsCollectedOnTheNextDelivery() {
        confirm()
        delivery.receive(envelope(message("to be dismissed")))
        val dismissed = tray.history.single()
        tray.cancel(dismissed.tag)
        clock += 86_400_000L
        delivery.receive(envelope(message("next delivery", id = "other")))
        assertNull(delivery.take(dismissed.id))
    }

    @Test fun anUnreadableForegroundProbeDoesNotSilenceAnAuthenticatedDelivery() {
        // A directory at the lock path makes opening its channel fail, even when running as root.
        val probe = PushForeground(folder.newFolder())
        val receiver = PushDelivery(store, tray, now = { clock }, isForeground = { probe.active() })
        val envelope = envelope(message("Still deliver this"))
        receiver.receive(envelope)
        receiver.receive(envelope)
        assertEquals("Still deliver this", tray.history.single().body)
    }

    @Test fun foregroundDeliveryProvesAcceptanceAndOnlyShowsTheTestAlert() {
        val foreground = PushDelivery(store, tray, now = { clock }, isForeground = { true })
        foreground.receive(envelope(message("seen in the app")))
        assertTrue(registration().optBoolean("confirmed"))
        assertTrue(tray.active.isEmpty())
        foreground.receive(envelope(JSONObject().put("title", "Avibe").put("body", "test notification")
            .put("url", "/").put("tag", "web-push-test")))
        assertEquals("test notification", tray.history.single().body)
    }

    // A synthetic sender encrypts variable payloads so the delivery tests exercise real decryption.
    private fun envelope(payload: JSONObject, receiver: ReceiverKey = key, registration: String = kid): Map<String, String> {
        val sender = ReceiverKey.generate()
        val salt = ByteArray(16).also(SecureRandom()::nextBytes)
        val ecdh = KeyAgreement.getInstance("ECDH").run {
            init(sender.privateKey)
            doPhase(WebPushCrypto.publicKey(receiver.publicKey), true)
            generateSecret()
        }
        fun hmac(key: ByteArray, data: ByteArray) = Mac.getInstance("HmacSHA256").run {
            init(SecretKeySpec(key, "HmacSHA256"))
            doFinal(data)
        }
        val ikm = hmac(hmac(receiver.auth, ecdh), "WebPush: info\u0000".toByteArray() +
            receiver.publicKey + sender.publicKey + 1.toByte())
        val prk = hmac(salt, ikm)
        val cek = hmac(prk, "Content-Encoding: aes128gcm\u0000\u0001".toByteArray()).copyOf(16)
        val nonce = hmac(prk, "Content-Encoding: nonce\u0000\u0001".toByteArray()).copyOf(12)
        val record = Cipher.getInstance("AES/GCM/NoPadding").run {
            init(Cipher.ENCRYPT_MODE, SecretKeySpec(cek, "AES"), GCMParameterSpec(128, nonce))
            doFinal(payload.toString().toByteArray() + 2.toByte())
        }
        val header = ByteBuffer.allocate(86).put(salt).putInt(4096).put(65.toByte()).put(sender.publicKey).array()
        return mapOf("v" to "1", "kid" to registration, "ct" to (header + record).base64Url())
    }
}
