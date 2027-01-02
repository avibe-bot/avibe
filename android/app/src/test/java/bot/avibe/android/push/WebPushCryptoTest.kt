package bot.avibe.android.push

import java.io.File
import java.math.BigInteger
import java.security.KeyFactory
import java.security.spec.ECPrivateKeySpec
import org.junit.Assert.assertEquals
import org.junit.Assert.assertThrows
import org.junit.Test

class WebPushCryptoTest {
    private fun fixture(name: String) = File("../../tests/fixtures/push/instance-webpush-$name.json").readText()
    private fun field(json: String, name: String) = Regex("\"$name\":\\s*\"([^\"]+)\"").find(json)!!.groupValues[1]
    private val request = fixture("request")
    private val receiver = fixture("receiver")
    private val body = decodeBase64Url(field(request, "body_base64url"))
    // Public half of the synthetic receiver in capture_instance_webpush_request.py.
    private val publicBytes = decodeBase64Url("BCVxsr7N_eNgVRqvHtD0zTZsEc6-VV-JvLexhqUzORcxaOzi6-AYWXvTBHm4bjyPjs7Vd8pZGH6SRpkNtoIAiw4")
    private val key = ReceiverKey(
        KeyFactory.getInstance("EC").generatePrivate(ECPrivateKeySpec(
            BigInteger(1, decodeBase64Url(field(receiver, "receiver_private_key"))),
            WebPushCrypto.publicKey(publicBytes).params,
        )),
        publicBytes,
        decodeBase64Url(field(receiver, "auth_secret")),
    )

    @Test fun decryptsTheInstancesActualNonAsciiPayload() {
        val clear = WebPushCrypto.decrypt(body, key).decodeToString(throwOnInvalidSequence = true)
        for (name in listOf("title", "body", "url", "tag", "message_id", "session_id")) {
            assertEquals(field(receiver, name), field(clear, name))
        }
    }

    @Test fun rejectsCorruptionAndOtherInstallations() {
        for (invalid in listOf(body.copyOf(102), body.copyOf(2904), body.copyOf().apply { this[20] = 64 },
            body.copyOf().apply { this[lastIndex] = (last().toInt() xor 1).toByte() })) {
            assertThrows(Exception::class.java) { WebPushCrypto.decrypt(invalid, key) }
        }
        assertThrows(Exception::class.java) { WebPushCrypto.decrypt(body, ReceiverKey.generate()) }
    }
}
