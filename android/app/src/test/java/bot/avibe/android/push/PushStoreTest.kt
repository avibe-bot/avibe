package bot.avibe.android.push

import org.json.JSONObject
import org.junit.Assert.*
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder
import java.io.File
import java.io.FileNotFoundException
import java.io.IOException
import java.nio.file.Files
import java.security.KeyStoreException
import javax.crypto.KeyGenerator
import javax.crypto.SecretKey

class PushStoreTest {
    private class Disk : PushStateDisk {
        var bytes: ByteArray? = null
        var backup: ByteArray? = null
        var key: SecretKey? = null
        var keyAvailable = true
        var writesToFail = 0
        var discardBlocked = false
        var keyDeletionBlocked = false
        override fun read(): ByteArray {
            backup?.let { bytes = it; backup = null }
            return bytes ?: throw FileNotFoundException()
        }
        override fun write(encrypted: ByteArray) {
            if (writesToFail > 0) {
                writesToFail--
                throw IOException("test disk full")
            }
            bytes = encrypted
        }
        override fun discard() {
            if (discardBlocked) throw IOException("test discard blocked")
            bytes = null
            backup = null
        }
        override fun key(create: Boolean): SecretKey? {
            if (!keyAvailable) throw KeyStoreException("test key unavailable")
            if (create && key == null) key = KeyGenerator.getInstance("AES").apply { init(128) }.generateKey()
            return key
        }
        override fun deleteKey() {
            if (keyDeletionBlocked) throw KeyStoreException("test key deletion blocked")
            key = null
        }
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

    @Test fun consentAndClaimReportStorageFailureWithoutReplacingTheCommittedState() {
        val directory = temporary.newFolder()
        val store = DevicePushStore(directory, disk)
        val coordinator = PushCoordinator(store, relay, token)
        disk.keyAvailable = false
        val consent = assertThrows(PushStorageException::class.java) { coordinator.consent(scope.account) }
        assertEquals(PushStorageException.Operation.WRITE, consent.operation)
        assertFalse(coordinator.enabled(scope.account))

        disk.keyAvailable = true
        coordinator.consent(scope.account)
        store.change { it.put("tap", "unclaimed") }
        val previous = disk.bytes!!.copyOf()
        disk.writesToFail = 1
        val claim = assertThrows(PushStorageException::class.java) { store.change { it.put("tap", "claimed") } }
        assertEquals(PushStorageException.Operation.WRITE, claim.operation)
        assertArrayEquals(previous, disk.bytes)
        val reopened = DevicePushStore(directory, disk)
        assertEquals("unclaimed", reopened.change { it.getString("tap") })
        assertTrue(PushCoordinator(reopened, relay, token).enabled(scope.account))
    }

    @Test fun signingOutWithAFullDiskRetiresTheActualBindingBeforeAnotherAccountCanEnroll() {
        val directory = temporary.newFolder()
        val store = DevicePushStore(directory, disk)
        val coordinator = PushCoordinator(store, relay, token)
        coordinator.consent(scope.account)
        store.change { state ->
            state.put("bindSent", true).put("tokenRequested", true).put("token", "old-token")
            state.records().put(scope.instance, JSONObject().put("kid", "old-endpoint").put("origin", scope.origin)
                .put("ready", true).put("confirmed", true).put("private", "old-key"))
        }
        disk.writesToFail = 1
        assertEquals(PushRetirementResult.RECOVERED, coordinator.retire(scope.account))
        val restarted = PushCoordinator(DevicePushStore(directory, disk), relay, token)
        assertFalse(restarted.enabled(scope.account))
        assertFalse(restarted.ownsDisplay(scope))
        assertEquals("pending", restarted.status(scope, null).getString("revokeState"))
        restarted.consent("bob")
        assertTrue(restarted.enabled("bob"))
        assertFalse(restarted.enabled(scope.account))
    }

    @Test fun aFailedRetirementWriteDestroysTheOldKeyAndRecoversOnlyCleanupState() {
        val directory = temporary.newFolder()
        val store = DevicePushStore(directory, disk)
        val before = seed(store)
        val oldKey = disk.key
        disk.writesToFail = 1
        assertEquals(PushRetirementResult.RECOVERED, store.retire(::retireState))
        assertNotEquals(oldKey, disk.key)
        val reopened = DevicePushStore(directory, disk)
        reopened.change { state ->
            assertEquals(before, state.getString("id"))
            assertEquals(1L, state.getLong("revoke"))
            assertTrue(state.optBoolean("deleteToken"))
            assertTrue(state.getJSONObject("deletions").has("retired-endpoint"))
            for (field in listOf("account", "records", "token", "taps")) assertFalse(state.has(field))
        }
        val next = PushCoordinator(reopened, relay, token)
        next.consent("bob")
        assertTrue(next.enabled("bob"))
        assertFalse(next.enabled(scope.account))
        assertEquals(2L, reopened.change { it.getLong("generation") })
    }

    @Test fun aDurableFencePreventsOtherStoresFromReadingOrReplacingOldStateUntilRecovery() {
        val directory = temporary.newFolder()
        val store = DevicePushStore(directory, disk)
        val before = seed(store)
        val firstBytes = disk.bytes!!.copyOf()
        disk.writesToFail = 1
        disk.discardBlocked = true
        disk.keyDeletionBlocked = true
        assertEquals(PushRetirementResult.RESET, store.retire(::retireState))
        assertTrue(File(directory, "push-reset").isFile)
        assertArrayEquals(firstBytes, disk.bytes)

        val reopened = DevicePushStore(directory, disk)
        val next = PushCoordinator(reopened, relay, token)
        assertFalse(next.enabled(scope.account))
        assertTrue(reopened.change { it.optBoolean("deleteToken") })
        val consent = assertThrows(PushStorageException::class.java) { next.consent("bob") }
        assertEquals(PushStorageException.Operation.RECOVERY, consent.operation)
        assertArrayEquals(firstBytes, disk.bytes)

        disk.discardBlocked = false
        disk.keyDeletionBlocked = false
        next.consent("bob")
        assertTrue(next.enabled("bob"))
        assertFalse(next.enabled(scope.account))
        assertNotEquals(before, reopened.change { it.getString("id") })
        assertTrue(reopened.change { it.optBoolean("deleteToken") })
        assertTrue(PushCoordinator(DevicePushStore(directory, disk), relay, token).enabled("bob"))
    }

    @Test fun failureToAcquireTheStateLockFencesRetirementWithoutDestroyingAnUnownedFile() {
        val directory = temporary.newFolder()
        val store = DevicePushStore(directory, disk)
        seed(store)
        val old = disk.bytes!!.copyOf()
        val path = File(directory, "push-lock")
        assertTrue(path.delete())
        assertTrue(path.mkdir())
        val fresh = DevicePushStore(directory, disk)
        val failure = assertThrows(PushStorageException::class.java) { fresh.change { it } }
        assertEquals(PushStorageException.Operation.LOCK, failure.operation)
        assertEquals(PushRetirementResult.RESET, store.retire { fail("Must not run without the state lock") })
        assertArrayEquals(old, disk.bytes)
        assertTrue(path.delete())
        assertFalse(PushCoordinator(fresh, relay, token).enabled(scope.account))
        assertTrue(fresh.change { it.optBoolean("deleteToken") })
    }

    @Test fun unreadableFenceAttributesCannotBlockRetirementOrExposeTheOldState() {
        val directory = temporary.newFolder()
        val store = DevicePushStore(directory, disk)
        seed(store)
        val fence = File(directory, "push-reset").toPath()
        Files.createSymbolicLink(fence, fence.fileName)
        assertEquals(PushRetirementResult.RECOVERED, store.retire { state ->
            assertFalse(state.has("account"))
            assertFalse(state.has("token"))
            assertTrue(state.optBoolean("deleteToken"))
        })
        assertFalse(Files.exists(fence))
        assertFalse(PushCoordinator(DevicePushStore(directory, disk), relay, token).enabled(scope.account))
    }

    @Test fun callbackFailuresStayUnchangedAndNeverTriggerStorageRecovery() {
        val store = DevicePushStore(temporary.newFolder(), disk)
        seed(store)
        val previous = disk.bytes!!.copyOf()
        val failure = IOException("business failed")
        assertSame(failure, assertThrows(IOException::class.java) { store.change { throw failure } })
        assertSame(failure, assertThrows(IOException::class.java) { store.serialized { throw failure } })
        assertSame(failure, assertThrows(IOException::class.java) {
            store.retire { state -> retireState(state); throw failure }
        })
        val typed = PushStorageException(PushStorageException.Operation.WRITE, failure)
        assertSame(typed, assertThrows(PushStorageException::class.java) { store.retire { throw typed } })
        assertArrayEquals(previous, disk.bytes)
    }

    @Test fun platformFilesRestoreLegacyBackupAndLeaveTheCommittedFileOnWriteFailure() {
        val directory = temporary.newFolder()
        val file = PushStateFile(directory)
        val previous = byteArrayOf(10, 20, 30)
        File(directory, "push-state.bak").writeBytes(previous)
        assertArrayEquals(previous, file.read())
        val staging = File(directory, "push-state.write")
        assertTrue(staging.mkdir())
        File(staging, "occupied").writeText("staging failure")
        assertThrows(IOException::class.java) { file.write(byteArrayOf(1)) }
        assertArrayEquals(previous, file.read())
        assertTrue(File(staging, "occupied").delete())
        file.write(byteArrayOf(1))
        assertArrayEquals(byteArrayOf(1), file.read())
        assertFalse(staging.exists())
    }

    private fun seed(store: PushStore): String {
        PushCoordinator(store, relay, token).consent(scope.account)
        return store.change {
            it.put("token", "old-token").put("taps", JSONObject().put("old", "route"))
            it.getJSONObject("records").put("one", JSONObject().put("private", "old-key"))
            it.getString("id")
        }
    }

    private fun retireState(state: JSONObject) {
        state.put("revoke", state.getLong("generation")).put("deleteToken", true)
            .put("deletions", JSONObject().put("retired-endpoint", JSONObject()))
        for (key in listOf("account", "records", "token", "taps")) state.remove(key)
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
