package bot.avibe.android.push

import android.content.Context
import android.security.keystore.KeyGenParameterSpec
import android.security.keystore.KeyProperties
import android.util.AtomicFile
import org.json.JSONObject
import java.io.File
import java.io.RandomAccessFile
import java.security.KeyStore
import javax.crypto.Cipher
import javax.crypto.KeyGenerator
import javax.crypto.SecretKey
import javax.crypto.spec.GCMParameterSpec

internal interface PushStore {
    fun <T> change(block: (JSONObject) -> T): T
    fun <T> serialized(block: () -> T): T
}

/** The compatibility WebView and FCM service run in different processes. Never cache a preference snapshot. */
internal class DevicePushStore(context: Context) : PushStore {
    private val directory = context.noBackupFilesDir
    private val file = AtomicFile(File(directory, "push-state"))
    private val key by lazy {
        val store = KeyStore.getInstance("AndroidKeyStore").apply { load(null) }
        store.getKey(ALIAS, null) as? SecretKey ?: KeyGenerator.getInstance("AES", "AndroidKeyStore").run {
            init(KeyGenParameterSpec.Builder(ALIAS, KeyProperties.PURPOSE_ENCRYPT or KeyProperties.PURPOSE_DECRYPT)
                .setBlockModes(KeyProperties.BLOCK_MODE_GCM).setEncryptionPaddings(KeyProperties.ENCRYPTION_PADDING_NONE).build())
            generateKey()
        }
    }

    override fun <T> serialized(block: () -> T): T = locked(network, "push-network", block)

    override fun <T> change(block: (JSONObject) -> T): T = locked(state, "push-lock") {
        val data = if (!file.baseFile.exists()) JSONObject() else {
            val encrypted = file.readFully()
            val cipher = Cipher.getInstance("AES/GCM/NoPadding")
            cipher.init(Cipher.DECRYPT_MODE, key, GCMParameterSpec(128, encrypted, 0, 12))
            JSONObject(cipher.doFinal(encrypted, 12, encrypted.size - 12).toString(Charsets.UTF_8))
        }
        val before = data.toString()
        val result = block(data)
        val after = data.toString()
        if (after != before) {
            val cipher = Cipher.getInstance("AES/GCM/NoPadding")
            cipher.init(Cipher.ENCRYPT_MODE, key)
            val encrypted = cipher.iv + cipher.doFinal(after.toByteArray())
            val output = file.startWrite()
            try {
                output.write(encrypted)
                file.finishWrite(output)
            } catch (e: Exception) {
                file.failWrite(output)
                throw e
            }
        }
        result
    }

    private fun <T> locked(monitor: Any, name: String, block: () -> T): T = synchronized(monitor) {
        RandomAccessFile(File(directory, name), "rw").use { handle -> handle.channel.lock().use { block() } }
    }

    private companion object {
        const val ALIAS = "avibe-push-installation"
        val state = Any()
        val network = Any()
    }
}
