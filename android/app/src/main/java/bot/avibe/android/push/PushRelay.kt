package bot.avibe.android.push

import okhttp3.MediaType.Companion.toMediaType
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.RequestBody.Companion.toRequestBody
import org.json.JSONException
import org.json.JSONObject
import java.io.IOException
import java.security.MessageDigest
import java.util.concurrent.TimeUnit

internal const val RELAY = "https://avibe.bot/api/push/apns"
internal const val TOPIC = "bot.avibe.android"
internal val registrationId = Regex("[A-Za-z0-9_-]{43}")
internal fun ByteArray.digest() = MessageDigest.getInstance("SHA-256").digest(this).joinToString("") { "%02x".format(it) }
internal fun randomId() = ByteArray(32).also(java.security.SecureRandom()::nextBytes).base64Url()

internal data class RelayResponse(val status: Int, val json: JSONObject, val retryAfter: Int? = null) {
    val error get() = json.optJSONObject("error")?.optString("code")
    fun success(vararg codes: Int): JSONObject {
        if (status !in codes || json.opt("ok") != true) throw IOException("push_relay_$status")
        return json
    }
}

internal fun interface PushRelay {
    fun send(method: String, path: String, authorization: String, body: JSONObject?): RelayResponse
}

/** No account cookies, redirects or automatic replays. Only binding uses MobileAccountTransport. */
internal class HttpPushRelay(private val base: String = RELAY) : PushRelay {
    private val client = OkHttpClient.Builder().followRedirects(false).followSslRedirects(false)
        .retryOnConnectionFailure(false).callTimeout(15, TimeUnit.SECONDS).build()

    override fun send(method: String, path: String, authorization: String, body: JSONObject?): RelayResponse {
        val request = Request.Builder().url(base + path).header("Authorization", authorization)
            .header("Accept", "application/json")
            .method(method, body?.toString()?.toRequestBody("application/json".toMediaType())).build()
        return client.newCall(request).execute().use { response ->
            val source = response.body?.source()
            val json = if (source == null || source.request(65_537L)) JSONObject() else {
                try {
                    JSONObject(source.readUtf8())
                } catch (_: JSONException) {
                    JSONObject()
                }
            }
            RelayResponse(response.code, json, response.header("Retry-After")?.toIntOrNull())
        }
    }
}
