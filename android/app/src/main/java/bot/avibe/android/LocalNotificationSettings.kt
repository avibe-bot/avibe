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
    val googleServicesMissing: Boolean = false,
    val pushSetupRequired: Boolean = false,
    val pushFailure: String? = null,
) {
    val state: String get() = if (enabled && permission == LocalNotificationPermission.GRANTED) "on" else "off"

    fun toJson(): JSONObject = JSONObject()
        .put("state", state)
        .put("permission", permission.wireValue)
        .put("googleServices", googleServices)
        .put("pushOptInRequired", pushOptInRequired)
        .put("googleServicesMissing", googleServicesMissing)
        .put("pushSetupRequired", pushSetupRequired)
        .put("pushFailure", pushFailure ?: JSONObject.NULL)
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

internal enum class PushSetup { NONE, AUTO, CARD }

/** An inherited OS grant is not an answer to this app's permission request. */
internal fun pushSetup(
    status: LocalNotificationStatus,
    runtimePermission: Boolean,
    asked: Boolean,
    consent: Boolean?,
): PushSetup = when {
    status.state != "on" || consent == false -> PushSetup.NONE
    consent == true -> PushSetup.AUTO
    !runtimePermission -> PushSetup.CARD
    asked -> PushSetup.AUTO
    else -> PushSetup.NONE
}
