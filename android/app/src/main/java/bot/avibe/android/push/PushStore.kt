package bot.avibe.android.push

import android.content.Context
import android.security.keystore.KeyGenParameterSpec
import android.security.keystore.KeyProperties
import android.util.Log
import org.json.JSONException
import org.json.JSONObject
import java.io.File
import java.io.FileNotFoundException
import java.io.FileOutputStream
import java.io.IOException
import java.io.RandomAccessFile
import java.nio.channels.OverlappingFileLockException
import java.nio.file.FileAlreadyExistsException
import java.nio.file.Files
import java.nio.file.NoSuchFileException
import java.nio.file.Path
import java.nio.file.StandardCopyOption
import java.nio.file.attribute.BasicFileAttributes
import java.security.GeneralSecurityException
import java.security.KeyStore
import java.security.ProviderException
import javax.crypto.Cipher
import javax.crypto.KeyGenerator
import javax.crypto.SecretKey
import javax.crypto.spec.GCMParameterSpec

internal class PushStorageException(val operation: Operation, cause: Exception) : IOException("push_storage_${operation.name}", cause) {
    enum class Operation { LOCK, READ, WRITE, RECOVERY }
}

internal enum class PushRetirementResult {
    COMMITTED,
    RECOVERED,
    RESET,
    UNAVAILABLE,
}

internal interface PushStore {
    fun <T> change(block: (JSONObject) -> T): T
    fun <T> serialized(block: () -> T): T
    fun retire(block: (JSONObject) -> Unit): PushRetirementResult {
        change(block)
        return PushRetirementResult.COMMITTED
    }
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

    private val fence = directory.toPath().toAbsolutePath().normalize().resolve("push-reset")

    override fun <T> serialized(block: () -> T): T = locked(network, "push-network", block = block)

    override fun <T> change(block: (JSONObject) -> T): T = locked(state, "push-lock") {
        val loaded = load()
        val before = loaded.data.toString()
        val result = block(loaded.data)
        val after = loaded.data.toString()
        if (after != before) {
            if (!loaded.writable || fenced()) throw PushStorageException(PushStorageException.Operation.RECOVERY,
                IOException("push_reset_pending"))
            write(after)
        }
        result
    }

    override fun retire(block: (JSONObject) -> Unit): PushRetirementResult = locked(state, "push-lock", unavailable = {
        // Another process may still own a transaction. Publish the fence without touching its files or key.
        if (setFence()) PushRetirementResult.RESET else PushRetirementResult.UNAVAILABLE
    }) {
        val loaded = load()
        val before = loaded.data.toString()
        block(loaded.data)
        val after = loaded.data.toString()
        if (after == before) return@locked loaded.recovery ?: PushRetirementResult.COMMITTED
        if (loaded.writable && attempt { write(after) }) PushRetirementResult.COMMITTED
        else reset(cleanupOnly(loaded.data))
    }

    private data class Loaded(val data: JSONObject, val recovery: PushRetirementResult? = null) {
        val writable get() = recovery == null || recovery == PushRetirementResult.RECOVERED
    }

    private fun load(): Loaded {
        try {
            if (!fenced()) return Loaded(read())
        } catch (_: PushStorageException) {
            // A partially readable installation cannot safely provide push keys or account state.
        }
        val cleanup = JSONObject().put("deleteToken", true)
        return Loaded(cleanup, reset(cleanup))
    }

    private fun cleanupOnly(data: JSONObject): JSONObject = JSONObject().apply {
        for (key in CLEANUP_FIELDS) if (data.has(key)) put(key, data.get(key))
    }

    private fun reset(cleanup: JSONObject): PushRetirementResult {
        val hasFence = setFence()
        val discarded = attempt { disk.discard() }
        val removedKey = attempt { disk.deleteKey() }
        if (!discarded || !removedKey) {
            return if (hasFence || discarded || removedKey) PushRetirementResult.RESET else PushRetirementResult.UNAVAILABLE
        }
        if (!attempt { write(cleanup.toString()) }) return PushRetirementResult.RESET
        if (!attempt { Files.deleteIfExists(fence) }) return PushRetirementResult.RESET
        unpersistedFences.remove(fence)
        return PushRetirementResult.RECOVERED
    }

    private fun setFence(): Boolean {
        val persisted = attempt {
            try {
                Files.createFile(fence)
            } catch (_: FileAlreadyExistsException) {
                // The previous failure is still fenced.
            }
        }
        if (persisted) unpersistedFences.remove(fence) else unpersistedFences.add(fence)
        return persisted
    }

    private fun fenced(): Boolean = fence in unpersistedFences || storage(PushStorageException.Operation.RECOVERY) {
        try {
            Files.readAttributes(fence, BasicFileAttributes::class.java)
            true
        } catch (_: NoSuchFileException) {
            false
        }
    }

    private fun read(): JSONObject = storage(PushStorageException.Operation.READ) {
        val encrypted = try {
            disk.read()
        } catch (_: FileNotFoundException) {
            return@storage JSONObject()
        }
        if (encrypted.size < IV_BYTES + TAG_BITS / 8) throw IOException("truncated_push_state")
        val key = disk.key(create = false) ?: throw GeneralSecurityException("missing_push_state_key")
        val cipher = Cipher.getInstance("AES/GCM/NoPadding")
        cipher.init(Cipher.DECRYPT_MODE, key, GCMParameterSpec(TAG_BITS, encrypted, 0, IV_BYTES))
        JSONObject(cipher.doFinal(encrypted, IV_BYTES, encrypted.size - IV_BYTES).toString(Charsets.UTF_8))
    }

    private fun write(json: String) = storage(PushStorageException.Operation.WRITE) {
        val key = disk.key(create = true) ?: throw GeneralSecurityException("missing_push_state_key")
        val cipher = Cipher.getInstance("AES/GCM/NoPadding")
        cipher.init(Cipher.ENCRYPT_MODE, key)
        disk.write(cipher.iv + cipher.doFinal(json.toByteArray()))
    }

    private fun <T> locked(
        monitor: Any,
        name: String,
        unavailable: (PushStorageException) -> T = { throw it },
        block: () -> T,
    ): T = synchronized(monitor) {
        val handle = try {
            storage(PushStorageException.Operation.LOCK) { RandomAccessFile(File(directory, name), "rw") }
        } catch (failure: PushStorageException) {
            return@synchronized unavailable(failure)
        }
        try {
            try {
                storage(PushStorageException.Operation.LOCK) { handle.channel.lock() }
            } catch (failure: PushStorageException) {
                return@synchronized unavailable(failure)
            }
            block()
        } finally {
            // Close releases the lock. A close failure must not overwrite a transaction's outcome.
            attempt { handle.close() }
        }
    }

    private companion object {
        const val IV_BYTES = 12
        const val TAG_BITS = 128
        val CLEANUP_FIELDS = listOf("id", "secret", "generation", "providerGeneration", "revoke", "deletions", "deleteToken")
        val state = Any()
        val network = Any()
        // Access under the state monitor. This is a local fallback if the durable fence could not be created.
        val unpersistedFences = mutableSetOf<Path>()
    }
}

private inline fun <T> storage(operation: PushStorageException.Operation, block: () -> T): T {
    try {
        return block()
    } catch (failure: Exception) {
        if (failure is PushStorageException) throw failure
        if (failure is IOException || failure is GeneralSecurityException || failure is ProviderException ||
            failure is JSONException || failure is SecurityException || failure is OverlappingFileLockException) {
            throw PushStorageException(operation, failure)
        }
        throw failure
    }
}

private inline fun attempt(block: () -> Unit): Boolean = try {
    storage(PushStorageException.Operation.RECOVERY, block)
    true
} catch (_: PushStorageException) {
    false
}

/** Compatible with existing AtomicFile backups, with a checked commit point for new writes. */
internal class PushStateFile(directory: File) {
    private val base = directory.toPath().resolve("push-state")
    private val backup = base.resolveSibling("push-state.bak")
    private val oldStaging = base.resolveSibling("push-state.new")
    private val staging = base.resolveSibling("push-state.write")

    fun read(): ByteArray {
        if (!Files.notExists(backup)) replace(backup, base)
        return try {
            Files.readAllBytes(base)
        } catch (missing: NoSuchFileException) {
            throw FileNotFoundException().apply { initCause(missing) }
        }
    }

    fun write(encrypted: ByteArray) {
        Files.deleteIfExists(staging)
        try {
            FileOutputStream(staging.toFile()).use {
                it.write(encrypted)
                it.fd.sync()
            }
            replace(staging, base)
        } catch (failure: Exception) {
            if (!attempt { Files.deleteIfExists(staging) }) failure.addSuppressed(IOException("push_staging_cleanup_failed"))
            throw failure
        }
    }

    fun discard() {
        var problem: PushStorageException? = null
        for (path in listOf(staging, oldStaging, backup, base)) {
            try {
                storage(PushStorageException.Operation.RECOVERY) { Files.deleteIfExists(path) }
            } catch (failure: PushStorageException) {
                if (problem == null) problem = failure else problem.addSuppressed(failure)
            }
        }
        problem?.let { throw it }
    }

    private fun replace(from: Path, to: Path) {
        Files.move(from, to, StandardCopyOption.ATOMIC_MOVE, StandardCopyOption.REPLACE_EXISTING)
    }
}

private class AndroidPushStateDisk(directory: File) : PushStateDisk {
    private val file = PushStateFile(directory)
    private fun keyStore() = KeyStore.getInstance("AndroidKeyStore").apply { load(null) }

    override fun read(): ByteArray = file.read()
    override fun write(encrypted: ByteArray) = file.write(encrypted)

    override fun discard() {
        Log.w("AvibePush", "Discarding push state during recovery")
        file.discard()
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

    override fun deleteKey() = keyStore().run {
        deleteEntry(ALIAS)
        if (containsAlias(ALIAS)) throw GeneralSecurityException("push_state_key_not_deleted")
    }

    private companion object {
        const val ALIAS = "avibe-push-installation"
    }
}
