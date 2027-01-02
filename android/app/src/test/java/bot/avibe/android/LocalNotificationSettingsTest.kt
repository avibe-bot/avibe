package bot.avibe.android

import org.junit.Assert.assertEquals
import org.junit.Test

class LocalNotificationSettingsTest {
    @Test fun enabledRequiresBothTheLocalChoiceAndSystemPermission() {
        assertEquals(
            "on",
            localNotificationStatus(
                preferenceEnabled = true,
                LocalNotificationPermission.GRANTED,
            ).state,
        )
        for (permission in listOf(
            LocalNotificationPermission.NOT_DETERMINED,
            LocalNotificationPermission.DENIED,
        )) {
            assertEquals(
                "off",
                localNotificationStatus(preferenceEnabled = true, permission).state,
            )
        }
        assertEquals(
            "off",
            localNotificationStatus(
                preferenceEnabled = false,
                LocalNotificationPermission.GRANTED,
            ).state,
        )
    }

    @Test fun permissionUsesTheSharedNativeVocabulary() {
        assertEquals("granted", LocalNotificationPermission.GRANTED.wireValue)
        assertEquals("notDetermined", LocalNotificationPermission.NOT_DETERMINED.wireValue)
        assertEquals("denied", LocalNotificationPermission.DENIED.wireValue)
    }

    @Test fun testResultReportsWhetherAndroidPostedTheNotification() {
        val result = LocalNotificationTestResult(
            localNotificationStatus(true, LocalNotificationPermission.GRANTED),
            posted = true,
        )

        assertEquals("on", result.status.state)
        assertEquals(LocalNotificationPermission.GRANTED, result.status.permission)
        assertEquals(true, result.posted)
    }

    @Test fun onlyAnExplicitCurrentGrantCanEnrollAutomatically() {
        val on = localNotificationStatus(true, LocalNotificationPermission.GRANTED)
        assertEquals(PushSetup.AUTO, pushSetup(on, runtimePermission = true, asked = true, consent = null))
        assertEquals(PushSetup.NONE, pushSetup(on, runtimePermission = true, asked = false, consent = null))
        assertEquals(PushSetup.CARD, pushSetup(on, runtimePermission = false, asked = false, consent = null))
        for (runtime in listOf(false, true)) {
            // The phone's answer survives account retirement; a new binding still needs both switches.
            assertEquals(PushSetup.AUTO, pushSetup(on, runtime, asked = false, consent = true))
            assertEquals(PushSetup.NONE, pushSetup(on.copy(enabled = false), runtime, true, true))
            assertEquals(PushSetup.NONE, pushSetup(on.copy(permission = LocalNotificationPermission.DENIED), runtime, true, true))
            assertEquals(PushSetup.NONE, pushSetup(on, runtime, asked = true, consent = false))
            assertEquals(PushSetup.NONE, pushSetup(on.copy(enabled = false), runtime, asked = true, consent = null))
            assertEquals(PushSetup.NONE, pushSetup(on.copy(permission = LocalNotificationPermission.DENIED), runtime, true, null))
        }
    }
}
