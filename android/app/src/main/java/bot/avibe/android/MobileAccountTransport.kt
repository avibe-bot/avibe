package bot.avibe.android

import android.webkit.CookieManager
import org.json.JSONArray
import org.json.JSONObject
import java.net.HttpURLConnection
import java.net.URL

internal class AccountError(val code: String, val retryAfter: Int? = null) : Exception(code)

/** Only the fixed account API uses the profile's control-plane cookies. Provider tokens stay native. */
internal class MobileAccountTransport(private val cookies: CookieManager, private val fixture: Boolean) {
    private val control = if (fixture) "http://127.0.0.1:48652" else "https://avibe.bot"
    private val providers = if (fixture) setOf(control) else setOf(
        "https://auth.avibe.bot", "https://mctppyrqmrjotgkrwdse.supabase.co",
    )

    fun discover(): JSONObject {
        val response = controlRequest("GET", "/api/mobile/session")
        if (response.status == 401) return JSONObject().put("status", "signedOut")
        if (response.status == 403 && response.body.optString("error") == "two_factor_required") {
            val gate = response.body.optString("gate")
            if (gate !in setOf("challenge", "enroll")) throw AccountError("network")
            val provided = response.body.optJSONArray("methods") ?: JSONArray()
            val methods = (0 until provided.length()).map { provided.optString(it) }
                .filter { it == "totp" || it == "passkey" }.distinct()
            return JSONObject().put("status", "twoFactorRequired").put("gate", gate)
                .put("email", response.body.opt("email") as? String ?: JSONObject.NULL)
                .put("methods", JSONArray(methods))
        }
        response.requireSuccess()
        val account = response.body.getJSONObject("account")
        val list = response.body.getJSONArray("instances")
        val instances = (0 until list.length()).mapNotNull { projectInstance(list.getJSONObject(it)) }
        return JSONObject().put("status", "signedIn")
            .put("account", JSONObject().put("id", account.getString("id")).put("email", account.getString("email")))
            .put("instances", JSONArray(instances))
    }

    fun requestOtp(email: String): JSONObject {
        // The deployed App template selects code-only email for this exact redirect.
        val redirect = java.net.URLEncoder.encode("$control/auth/callback?source=ios-app", "UTF-8")
        val response = providerRequest("/auth/v1/otp?redirect_to=$redirect",
            JSONObject().put("email", email).put("create_user", true))
        response.requireSuccess()
        return JSONObject().put("cooldown_seconds", 60)
    }

    fun verifyOtp(email: String, code: String): JSONArray? = establish(providerRequest(
        "/auth/v1/verify", JSONObject().put("email", email).put("token", code).put("type", "email"),
    ), password = false)

    fun password(email: String, password: String): JSONArray? = establish(providerRequest(
        "/auth/v1/token?grant_type=password", JSONObject().put("email", email).put("password", password),
    ), password = true)

    fun secondFactor(method: String, code: String) {
        val response = controlRequest("POST", "/api/two-factor/verify", JSONObject().put("method", method).put("code", code))
        if (response.status == 400) throw AccountError("invalid")
        response.requireSuccess()
        if (!response.body.optBoolean("ok")) throw AccountError("network")
    }

    fun bindPush(id: String, authorization: String, generation: Long): bot.avibe.android.push.RelayResponse {
        val result = request("$control/api/push/apns/installations/$id/binding", "PUT",
            JSONObject().put("bind_generation", generation), mapOf("Origin" to control, "Authorization" to authorization), true)
        return bot.avibe.android.push.RelayResponse(result.status, result.body, result.retryAfter)
    }

    fun endSession() { controlRequest("DELETE", "/api/mobile/session").requireSuccess() }

    private fun establish(response: Response, password: Boolean): JSONArray? {
        signInRefusal(response.status, response.body, password)?.let { throw AccountError(it) }
        response.requireSuccess()
        val callback = JSONObject().put("access_token", response.body.getString("access_token"))
            .put("refresh_token", response.body.getString("refresh_token"))
        controlRequest("POST", "/auth/callback", callback).requireSuccess()
        return response.body.optJSONObject("weak_password")?.optJSONArray("reasons")?.let { reasons ->
            val known = (0 until reasons.length()).map(reasons::optString)
                .filter { it in setOf("length", "characters", "pwned") }
            known.takeIf { it.isNotEmpty() }?.let(::JSONArray)
        }
    }

    private fun providerRequest(path: String, body: JSONObject): Response {
        val config = controlRequest("GET", "/api/config/auth")
        config.requireSuccess()
        val address = config.body.getString("supabase_url")
        val provider = accountProviderOrigin(address, providers) ?: throw AccountError("network")
        val key = config.body.getString("supabase_anon_key")
        if (key.isBlank()) throw AccountError("network")
        return request(provider + path, "POST", body, mapOf("apikey" to key, "Authorization" to "Bearer $key"), false)
    }

    private fun controlRequest(method: String, path: String, body: JSONObject? = null): Response =
        request(control + path, method, body, if (method == "GET") emptyMap() else mapOf("Origin" to control), true)

    private fun request(
        url: String, method: String, body: JSONObject?, headers: Map<String, String>, useCookies: Boolean,
    ): Response {
        val connection = URL(url).openConnection() as HttpURLConnection
        try {
            connection.instanceFollowRedirects = false
            connection.requestMethod = method
            connection.connectTimeout = 8_000
            connection.readTimeout = 12_000
            connection.useCaches = false
            connection.setRequestProperty("Accept", "application/json")
            headers.forEach(connection::setRequestProperty)
            if (useCookies) cookies.getCookie(url)?.let { connection.setRequestProperty("Cookie", it) }
            if (body != null) {
                connection.doOutput = true
                connection.setRequestProperty("Content-Type", "application/json")
                connection.outputStream.use { it.write(body.toString().toByteArray(Charsets.UTF_8)) }
            }
            val status = connection.responseCode
            if (status in 300..399) throw AccountError("network")
            if (useCookies) {
                connection.headerFields.filterKeys { it.equals("Set-Cookie", ignoreCase = true) }
                    .values.flatten().forEach { cookies.setCookie(url, it) }
                cookies.flush()
            }
            val stream = if (status in 200..299) connection.inputStream else connection.errorStream
            val bytes = stream?.use { input ->
                val result = java.io.ByteArrayOutputStream()
                val buffer = ByteArray(8192)
                while (true) {
                    val count = input.read(buffer)
                    if (count == -1) break
                    if (result.size() + count > 1024 * 1024) throw AccountError("network")
                    result.write(buffer, 0, count)
                }
                result.toByteArray()
            } ?: ByteArray(0)
            val payload = runCatching { JSONObject(bytes.toString(Charsets.UTF_8)) }.getOrElse { JSONObject() }
            return Response(status, payload, connection.getHeaderField("Retry-After")?.toIntOrNull())
        } finally {
            connection.disconnect()
        }
    }

    private class Response(val status: Int, val body: JSONObject, val retryAfter: Int?) {
        fun requireSuccess() {
            if (status == 429) throw AccountError("rate_limited", retryAfter)
            if (status !in 200..299) throw AccountError("network")
        }
    }

    private fun projectInstance(source: JSONObject): JSONObject? {
        val address = source.getString("url")
        val origin = WebOrigin.configured(address) ?: if (fixture) {
            WebOrigin.fromUrl(address)?.takeIf { it.host == "127.0.0.1" && it.port in setOf(48651, 48654) }
        } else null
        if (origin == null || origin in NavigationPolicy.productionAuthentication || origin.host != source.getString("host")) return null
        val relationship = source.getString("relationship")
        if (relationship !in setOf("owner", "shared")) return null
        return JSONObject().put("id", source.getString("id")).put("name", source.getString("name"))
            .put("host", origin.host).put("url", origin.url).put("relationship", relationship)
            .put("owner_email", source.opt("owner_email") as? String ?: JSONObject.NULL)
            .put("available", source.getBoolean("available"))
            .put("version", displayInstanceVersion(source.opt("version")) ?: JSONObject.NULL)
    }
}

/** What the provider says about the person's own entry. Anything else is a failed request. It refuses an email code with 403. */
internal fun signInRefusal(status: Int, body: JSONObject, password: Boolean): String? {
    if (status !in setOf(400, 401, 403, 422)) return null
    val code = body.optString("error_code", body.optString("code"))
    return if (password) code.takeIf { it in setOf("invalid_credentials", "email_not_confirmed") }
    else "invalid_or_expired".takeIf { code in setOf("otp_expired", "invalid_otp", "invalid_grant") }
}

// Keep optional display metadata out of the session's validity checks.
private val unsafeVersionCharacters = Regex("[\\p{Cc}\\p{Cf}\\p{Cs}\\p{Zl}\\p{Zp}]")
private val versionWhitespace = Regex("^[\\p{Zs}\\t\\n\\x0B\\f\\r\\u2028\\u2029\\uFEFF]+|[\\p{Zs}\\t\\n\\x0B\\f\\r\\u2028\\u2029\\uFEFF]+$")
internal fun displayInstanceVersion(value: Any?): String? {
    val version = (value as? String)?.replace(versionWhitespace, "") ?: return null
    return version.takeIf { it.isNotEmpty() && it.length <= 80 && !unsafeVersionCharacters.containsMatchIn(it) }
}
