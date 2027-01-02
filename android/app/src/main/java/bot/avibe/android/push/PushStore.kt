package bot.avibe.android.push

import android.content.Context
import android.security.keystore.KeyGenParameterSpec
import android.security.keystore.KeyProperties
import android.util.AtomicFile
import android.util.Log
import org.json.JSONException
import org.json.JSONObject
import java.io.File
import java.io.FileNotFoundException
import java.io.IOException
import java.io.RandomAccessFile
import java.security.GeneralSecurityException
import java.security.KeyStore
import java.security.ProviderException
import javax.crypto.Cipher
import javax.crypto.KeyGenerator
import javax.crypto.SecretKey
import javax.crypto.spec.GCMParameterSpec

internal interface PushStore {
    fun <T> change(block: (JSONObject) -> T): T
    fun <T> serialized(block: () -> T): T
}

/** Owns platform file recovery and key access. The store owns the encrypted state transaction. */
internal interface PushStateDisk {
    fun read(): ByteArray
    fun write(encrypted: ByteArray)
    fun discard()
    fun key(create: Boolean): SecretKey?
    fun deleteKey()
}

/** The compatibility WebView and FCM service run in different processes. Never cache state or keys. */
internal class DevicePushStore(private val directory: File, private val disk: PushStateDisk) : PushStore {
    constructor(context: Context) : this(context.noBackupFilesDir, AndroidPushStateDisk(context.noBackupFilesDir))

    override fun <T> serialized(block: () -> T): T = locked(network, "push-network", block)

    override fun <T> change(block: (JSONObject) -> T): T = locked(state, "push-lock") {
        var recovered = false
        val data = try {
            read()
        } catch (e: Exception) {
            if (!stateFailure(e)) throw e
            disk.discard()
            bestEffort { disk.deleteKey() }
            recovered = true
            JSONObject().put("deleteToken", true)
        }
        val before = data.toString()
        val result = block(data)
        val after = data.toString()
        if (after != before) write(after)
        // Keep a token deletion when we can, but status and account teardown must also work
        // while the platform will not create a fresh key.
        else if (recovered) bestEffort { write(after) }
        result
    }

    private fun read(): JSONObject {
        val encrypted = try {
            // AtomicFile can restore its backup even when the base file does not exist yet.
            disk.read()
        } catch (_: FileNotFoundException) {
            return JSONObject()
        }
        if (encrypted.size < IV_BYTES + TAG_BITS / 8) throw IOException("truncated_push_state")
        val key = disk.key(create = false) ?: throw GeneralSecurityException("missing_push_state_key")
        val cipher = Cipher.getInstance("AES/GCM/NoPadding")
        cipher.init(Cipher.DECRYPT_MODE, key, GCMParameterSpec(TAG_BITS, encrypted, 0, IV_BYTES))
        return JSONObject(cipher.doFinal(encrypted, IV_BYTES, encrypted.size - IV_BYTES).toString(Charsets.UTF_8))
    }

    private fun write(json: String) {
        val key = disk.key(create = true) ?: throw GeneralSecurityException("missing_push_state_key")
        val cipher = Cipher.getInstance("AES/GCM/NoPadding")
        cipher.init(Cipher.ENCRYPT_MODE, key)
        disk.write(cipher.iv + cipher.doFinal(json.toByteArray()))
    }

    private fun stateFailure(e: Exception) =
        e is IOException || e is GeneralSecurityException || e is ProviderException || e is JSONException

    private inline fun bestEffort(block: () -> Unit) {
        try {
            block()
        } catch (e: Exception) {
            if (!stateFailure(e)) throw e
        }
    }

    private fun <T> locked(monitor: Any, name: String, block: () -> T): T = synchronized(monitor) {
        RandomAccessFile(File(directory, name), "rw").use { handle -> handle.channel.lock().use { block() } }
    }

    private companion object {
        const val IV_BYTES = 12
        const val TAG_BITS = 128
        val state = Any()
        val network = Any()
    }
}

private class AndroidPushStateDisk(directory: File) : PushStateDisk {
    private val file = AtomicFile(File(directory, "push-state"))
    private fun keyStore() = KeyStore.getInstance("AndroidKeyStore").apply { load(null) }

    override fun read(): ByteArray = file.readFully()

    override fun write(encrypted: ByteArray) {
        val output = file.startWrite()
        try {
            output.write(encrypted)
            file.finishWrite(output)
        } catch (e: Exception) {
            file.failWrite(output)
            throw e
        }
    }

    override fun discard() {
        Log.w("AvibePush", "Discarding unreadable push state")
        file.delete()
    }

    override fun key(create: Boolean): SecretKey? {
        val key = keyStore().getKey(ALIAS, null) as? SecretKey
        if (key != null || !create) return key
        return KeyGenerator.getInstance("AES", "AndroidKeyStore").run {
            init(KeyGenParameterSpec.Builder(ALIAS, KeyProperties.PURPOSE_ENCRYPT or KeyProperties.PURPOSE_DECRYPT)
                .setBlockModes(KeyProperties.BLOCK_MODE_GCM).setEncryptionPaddings(KeyProperties.ENCRYPTION_PADDING_NONE).build())
            generateKey()
        }
    }

    override fun deleteKey() = keyStore().deleteEntry(ALIAS)

    private companion object {
        const val ALIAS = "avibe-push-installation"
    }
}
