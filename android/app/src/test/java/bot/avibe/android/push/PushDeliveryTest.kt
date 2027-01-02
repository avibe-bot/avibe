package bot.avibe.android.push

import org.json.JSONObject
import org.junit.Assert.*
import org.junit.Test
import java.nio.ByteBuffer
import java.security.SecureRandom
import javax.crypto.Cipher
import javax.crypto.KeyAgreement
import javax.crypto.Mac
import javax.crypto.spec.GCMParameterSpec
import javax.crypto.spec.SecretKeySpec

class PushDeliveryTest {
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
        store.change { state ->
            val registration = JSONObject().put("kid", kid).put("origin", scope.origin).put("ready", true)
                .put("private", key.privateKey.encoded.base64Url()).put("public", key.publicKey.base64Url())
                .put("auth", key.auth.base64Url())
            state.put("account", scope.account).put("providerReady", true)
                .put("records", JSONObject().put(scope.instance, registration))
        }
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

    @Test fun changedWordsRingAgainWhileLoudContentReplaysAreDeduplicated() {
        confirm()
        delivery.receive(envelope(message("first words")))
        delivery.receive(envelope(message("first words")))
        delivery.receive(envelope(message("other words", quiet = true)))
        delivery.receive(envelope(message("other words")))
        delivery.receive(envelope(message("other words")))
        delivery.receive(envelope(message("other words").put("title", "New title")))
        assertEquals(listOf("first words", "other words", "other words", "other words"), tray.history.map { it.body })
        assertEquals(listOf(false, true, false, false), tray.history.map { it.quiet })
        assertEquals("New title", tray.history.last().title)
        assertEquals(1, tray.active.size)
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
    private fun envelope(payload: JSONObject, receiver: ReceiverKey = key): Map<String, String> {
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
        return mapOf("v" to "1", "kid" to kid, "ct" to (header + record).base64Url())
    }
}
