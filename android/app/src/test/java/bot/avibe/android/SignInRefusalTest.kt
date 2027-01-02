package bot.avibe.android

import org.json.JSONObject
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Test

class SignInRefusalTest {
    private fun body(code: String) = JSONObject().put("code", 403).put("error_code", code)

    @Test
    fun `a wrong or expired email code is the person's entry, not the connection`() {
        // The real provider's answer on 2 January 2027.
        val real = JSONObject("""{"code":403,"error_code":"otp_expired","msg":"Token has expired or is invalid"}""")
        assertEquals("invalid_or_expired", signInRefusal(403, real, password = false))
        for (status in listOf(400, 401, 422)) assertEquals("invalid_or_expired", signInRefusal(status, body("otp_expired"), password = false))
    }

    @Test
    fun `a wrong password keeps its own words`() {
        assertEquals("invalid_credentials", signInRefusal(400, body("invalid_credentials"), password = true))
        assertEquals("email_not_confirmed", signInRefusal(400, body("email_not_confirmed"), password = true))
        assertNull(signInRefusal(403, body("otp_expired"), password = true))
        assertNull(signInRefusal(400, body("invalid_credentials"), password = false))
    }

    @Test
    fun `everything else stays a failed request`() {
        assertNull(signInRefusal(403, JSONObject(), password = false))
        assertNull(signInRefusal(403, body("user_banned"), password = false))
        for (status in listOf(200, 404, 429, 500, 503)) assertNull(signInRefusal(status, body("otp_expired"), password = false))
    }
}
