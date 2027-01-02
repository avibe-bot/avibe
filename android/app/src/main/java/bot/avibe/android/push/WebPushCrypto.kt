package bot.avibe.android.push

import java.math.BigInteger
import java.nio.ByteBuffer
import java.security.AlgorithmParameters
import java.security.KeyFactory
import java.security.KeyPairGenerator
import java.security.PrivateKey
import java.security.SecureRandom
import java.security.interfaces.ECPublicKey
import java.security.spec.ECGenParameterSpec
import java.security.spec.ECParameterSpec
import java.security.spec.ECPoint
import java.security.spec.ECPublicKeySpec
import java.util.Base64
import javax.crypto.Cipher
import javax.crypto.KeyAgreement
import javax.crypto.Mac
import javax.crypto.spec.GCMParameterSpec
import javax.crypto.spec.SecretKeySpec

internal fun ByteArray.base64Url(): String = Base64.getUrlEncoder().withoutPadding().encodeToString(this)

internal fun decodeBase64Url(value: String): ByteArray = Base64.getUrlDecoder().decode(value).also {
    require(it.base64Url() == value)
}

internal data class ReceiverKey(val privateKey: PrivateKey, val publicKey: ByteArray, val auth: ByteArray) {
    companion object {
        fun generate(): ReceiverKey {
            val keys = KeyPairGenerator.getInstance("EC").apply { initialize(ECGenParameterSpec("secp256r1")) }.generateKeyPair()
            val point = (keys.public as ECPublicKey).w
            fun coordinate(n: BigInteger) = n.toByteArray().let { it.copyOfRange(maxOf(0, it.size - 32), it.size) }
                .let { ByteArray(32 - it.size) + it }
            return ReceiverKey(keys.private, byteArrayOf(4) + coordinate(point.affineX) + coordinate(point.affineY),
                ByteArray(16).also(SecureRandom()::nextBytes))
        }
    }
}

/** RFC 8291 single-record Web Push, with the same size and delimiter limits as the iPhone receiver. */
internal object WebPushCrypto {
    private val curve by lazy {
        AlgorithmParameters.getInstance("EC").apply { init(ECGenParameterSpec("secp256r1")) }
            .getParameterSpec(ECParameterSpec::class.java)
    }

    fun publicKey(bytes: ByteArray): ECPublicKey {
        require(bytes.size == 65 && bytes[0] == 4.toByte())
        val point = ECPoint(BigInteger(1, bytes.copyOfRange(1, 33)), BigInteger(1, bytes.copyOfRange(33, 65)))
        return KeyFactory.getInstance("EC").generatePublic(ECPublicKeySpec(point, curve)) as ECPublicKey
    }

    fun decrypt(body: ByteArray, receiver: ReceiverKey): ByteArray {
        require(body.size in 103..2903 && receiver.auth.size == 16 && receiver.publicKey.size == 65)
        val recordSize = ByteBuffer.wrap(body, 16, 4).int.toLong() and 0xffffffffL
        require(recordSize >= 18 && body.size - 86 <= recordSize && body[20] == 65.toByte())
        val sender = body.copyOfRange(21, 86)
        val secret = KeyAgreement.getInstance("ECDH").run {
            init(receiver.privateKey)
            doPhase(publicKey(sender), true)
            generateSecret()
        }
        val keyInfo = "WebPush: info\u0000".toByteArray() + receiver.publicKey + sender
        val ikm = expand(hmac(receiver.auth, secret), keyInfo, 32)
        val prk = hmac(body.copyOfRange(0, 16), ikm)
        val key = expand(prk, "Content-Encoding: aes128gcm\u0000".toByteArray(), 16)
        val nonce = expand(prk, "Content-Encoding: nonce\u0000".toByteArray(), 12)
        val plaintext = Cipher.getInstance("AES/GCM/NoPadding").run {
            init(Cipher.DECRYPT_MODE, SecretKeySpec(key, "AES"), GCMParameterSpec(128, nonce))
            doFinal(body, 86, body.size - 86)
        }
        require(plaintext.lastOrNull() == 2.toByte())
        return plaintext.copyOf(plaintext.size - 1)
    }

    private fun hmac(key: ByteArray, input: ByteArray) = Mac.getInstance("HmacSHA256").run {
        init(SecretKeySpec(key, "HmacSHA256"))
        doFinal(input)
    }

    private fun expand(prk: ByteArray, info: ByteArray, length: Int) = hmac(prk, info + 1.toByte()).copyOf(length)
}
