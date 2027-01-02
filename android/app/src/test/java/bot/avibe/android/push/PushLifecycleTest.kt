package bot.avibe.android.push

import com.google.android.gms.common.ConnectionResult
import org.json.JSONArray
import org.json.JSONObject
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder

class PushLifecycleTest {
    @get:Rule val folder = TemporaryFolder()

    @Test fun aSecondReaderSeesTheForegroundLeaseOnlyWhileHeld() {
        val file = folder.newFile()
        val workbench = PushForeground(file)
        val receiver = PushForeground(file)
        assertFalse(receiver.active())
        workbench.set(true)
        try {
            assertTrue(receiver.active())
            assertTrue(workbench.active())
        } finally {
            workbench.set(false)
        }
        assertFalse(receiver.active())
    }

    @Test fun temporaryServiceFailuresDoNotClaimGoogleIsMissing() {
        assertTrue(missingGoogleServices(ConnectionResult.SERVICE_MISSING))
        assertTrue(missingGoogleServices(ConnectionResult.SERVICE_INVALID))
        assertFalse(missingGoogleServices(ConnectionResult.SERVICE_UPDATING))
        assertFalse(missingGoogleServices(ConnectionResult.SERVICE_VERSION_UPDATE_REQUIRED))
        assertFalse(missingGoogleServices(ConnectionResult.SERVICE_DISABLED))
    }

    @Test fun onlyACompleteSnapshotCanClearSessionNotifications() {
        val snapshot = JSONObject().put("unreadSessions", JSONArray(listOf("one", "two"))).put("asOf", 1234)
        assertEquals(UnreadSnapshot(setOf("one", "two"), 1234), unreadSnapshot(snapshot))
        assertNull(unreadSnapshot(JSONObject().put("asOf", 1234)))
        assertNull(unreadSnapshot(snapshot.put("asOf", Long.MAX_VALUE)))
        assertNull(unreadSnapshot(snapshot.put("asOf", 1.5)))
        assertNull(unreadSnapshot(snapshot.put("asOf", 1234).put("unreadSessions", JSONArray(listOf("one", "one")))))
        assertNull(unreadSnapshot(snapshot.put("unreadSessions", JSONArray(listOf("one", 2)))))
        assertNull(unreadSnapshot(snapshot.put("unreadSessions", JSONArray(listOf("one", "")))))
    }
}
