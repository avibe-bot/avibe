package bot.avibe.android.push

import org.junit.Assert.*
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder
import java.io.FileNotFoundException
import java.security.KeyStoreException
import javax.crypto.KeyGenerator
import javax.crypto.SecretKey

class PushStoreTest {
    private class Disk : PushStateDisk {
        var bytes: ByteArray? = null
        var backup: ByteArray? = null
        var key: SecretKey? = null
        var keyAvailable = true
        override fun read(): ByteArray {
            backup?.let { bytes = it; backup = null }
            return bytes ?: throw FileNotFoundException()
        }
        override fun write(encrypted: ByteArray) { bytes = encrypted }
        override fun discard() { bytes = null; backup = null }
        override fun key(create: Boolean): SecretKey? {
            if (!keyAvailable) throw KeyStoreException("test key unavailable")
            if (create && key == null) key = KeyGenerator.getInstance("AES").apply { init(128) }.generateKey()
            return key
        }
        override fun deleteKey() { key = null }
    }

    @get:Rule val temporary = TemporaryFolder()
    private val disk = Disk()
    private val scope = PushScope("alice", "one", "https://one.example")
    private val deletedTokens = mutableListOf<Unit>()
    private val relay = PushRelay { _, _, _, _ -> error("unexpected relay request") }
    private val token = object : PushToken {
        override fun current() = error("unexpected token request")
        override fun delete() { deletedTokens.add(Unit) }
    }

    @Test fun losingTheKeyOrDamagingTheFileDisablesPushAndAllowsFreshConsent() {
        for (loseKey in listOf(true, false)) {
            val directory = temporary.newFolder()
            val store = DevicePushStore(directory, disk)
            val old = PushCoordinator(store, relay, token)
            old.consent(scope.account)
            val previous = store.change { it.getString("id") }
            if (loseKey) disk.key = null else disk.bytes!!.also { it[it.lastIndex] = (it.last().toInt() xor 1).toByte() }

            val restartedStore = DevicePushStore(directory, disk)
            val restarted = PushCoordinator(restartedStore, relay, token)
            assertEquals("denied", restarted.status(scope, null).getString("permission"))
            restarted.retire(scope.account)
            assertFalse(restarted.enabled(scope.account))
            restarted.cleanup()
            restarted.consent(scope.account)
            assertTrue(restarted.enabled(scope.account))
            assertNotEquals(previous, restartedStore.change { it.getString("id") })
            restarted.retire()
        }
        assertEquals(2, deletedTokens.size)
    }

    @Test fun unavailableKeyStoreDoesNotKeepAccountOperationsDependentOnPush() {
        val store = DevicePushStore(temporary.newFolder(), disk)
        val coordinator = PushCoordinator(store, relay, token)
        coordinator.consent(scope.account)
        disk.keyAvailable = false
        assertEquals("unavailable", coordinator.status(scope, null).getString("state"))
        coordinator.retire(scope.account)
        assertFalse(coordinator.enabled(scope.account))
        disk.keyAvailable = true
        assertFalse(coordinator.enabled(scope.account))
    }

    @Test fun aBackupOnlyStateKeepsTheInstallationAndPendingRevoke() {
        val directory = temporary.newFolder()
        val store = DevicePushStore(directory, disk)
        val coordinator = PushCoordinator(store, relay, token)
        coordinator.consent(scope.account)
        store.change { it.put("bindSent", true) }
        coordinator.retire()
        val installation = store.change { it.getString("id") }
        disk.backup = disk.bytes
        disk.bytes = null
        DevicePushStore(directory, disk).change {
            assertEquals(installation, it.getString("id"))
            assertEquals(1L, it.getLong("revoke"))
        }
    }
}
