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
}
