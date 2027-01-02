package bot.avibe.android

import org.json.JSONObject

internal enum class LocalNotificationPermission(val wireValue: String) {
    GRANTED("granted"),
    NOT_DETERMINED("notDetermined"),
    DENIED("denied"),
}

internal data class LocalNotificationStatus(
    val enabled: Boolean,
    val permission: LocalNotificationPermission,
    val googleServices: Boolean? = null,
    val pushOptInRequired: Boolean = false,
) {
    val state: String get() = if (enabled && permission == LocalNotificationPermission.GRANTED) "on" else "off"

    fun toJson(): JSONObject = JSONObject()
        .put("state", state)
        .put("permission", permission.wireValue)
        .put("googleServices", googleServices)
        .put("pushOptInRequired", pushOptInRequired)
}

internal data class LocalNotificationTestResult(
    val status: LocalNotificationStatus,
    val posted: Boolean,
) {
    fun toJson(): JSONObject = status.toJson().put("posted", posted)
}

internal fun localNotificationStatus(
    preferenceEnabled: Boolean,
    permission: LocalNotificationPermission,
): LocalNotificationStatus = LocalNotificationStatus(preferenceEnabled, permission)
