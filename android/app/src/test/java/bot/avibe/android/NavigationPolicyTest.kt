package bot.avibe.android

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

class NavigationPolicyTest {
    private val origin = requireNotNull(WebOrigin.configured("https://instance.avibe.bot"))
    private val policy = NavigationPolicy(origin)

    @Test fun `account grants only use the configured provider root of an approved origin`() {
        val approved = setOf("https://auth.avibe.bot", "https://mctppyrqmrjotgkrwdse.supabase.co")
        for (origin in approved) assertEquals(origin, accountProviderOrigin("$origin/", approved))
        for (bad in listOf("https://avibe.bot", "https://auth.avibe.bot/path", "https://auth.avibe.bot:8443",
            "https://auth.avibe.bot.attacker.example", "https://user@auth.avibe.bot", "http://auth.avibe.bot")) {
            assertNull(bad, accountProviderOrigin(bad, approved))
        }
    }

    @Test
    fun `trust records only a complete and normalized HTTPS origin`() {
        assertEquals(origin, WebOrigin.configured(" HTTPS://Instance.AVIBE.BOT:443/ "))
        assertNotNull(WebOrigin.configured("https://instance.avibe.bot:8443"))
        for (address in listOf(
            "instance.avibe.bot", "http://instance.avibe.bot", "https://instance.avibe.bot:0",
            "https://instance.avibe.bot:65536", "https://instance.avibe.bot/?token=test",
            "https://instance.avibe.bot/#test", "https://instance.avibe.bot/session",
            "https://person@instance.avibe.bot", "https://instance.avibe.bot@other.example",
            "https://instance.avibe.bot\\@other.example", "https://instance%2eexample",
        )) assertNull(address, WebOrigin.configured(address))
    }

    @Test
    fun `only selected instance and exact authentication origins qualify for embedded main frame navigation`() {
        val cases = listOf(
            "https://INSTANCE.AVIBE.BOT:443/chat" to Destination.INSTANCE,
            "https://user@instance.avibe.bot/chat" to Destination.BLOCKED,
            "https://instance.avibe.bot:8443/chat" to Destination.EXTERNAL,
            "https://instance.avibe.bot.evil.example/chat" to Destination.EXTERNAL,
            "https://other.example/" to Destination.EXTERNAL,
            "http://instance.avibe.bot/chat" to Destination.EXTERNAL,
            "mailto:support@example.com" to Destination.EXTERNAL,
            "TEL:+15550100" to Destination.EXTERNAL,
            "mailto://example.com" to Destination.BLOCKED,
            "intent://example/" to Destination.BLOCKED,
            "file:///storage/example" to Destination.BLOCKED,
            "javascript:void(0)" to Destination.BLOCKED,
            "about:blank" to Destination.BLOCKED,
            "data:text/html,fixture" to Destination.BLOCKED,
            "blob:https://instance.avibe.bot/fixture" to Destination.BLOCKED,
            "https://github.com/login/oauth/authorize?redirect_uri=" +
                "https%253A%252F%252Fauth.avibe.bot%252Fauth%252Fv1%252Fcallback" to Destination.EXTERNAL,
        ) + NavigationPolicy.productionAuthentication.flatMap { auth ->
            listOf(
                "${auth.url}/auth/callback?code=fixture" to Destination.AUTHENTICATION,
                "${auth.url}.other.example/" to Destination.EXTERNAL,
            )
        }
        for ((url, expected) in cases) assertEquals(url, expected, policy.destination(url))
    }

    @Test
    fun `terms and privacy leave the sign-in page standing`() {
        for (url in listOf("https://avibe.bot/terms", "https://avibe.bot/privacy", "https://avibe.bot/privacy/?lang=zh#contact")) {
            assertEquals(url, Destination.EXTERNAL, policy.destination(url))
            assertFalse(url, policy.isEmbedded(url))
        }
        for (url in listOf("https://avibe.bot/login", "https://avibe.bot/login?next=/terms", "https://avibe.bot/terms/accept",
            "https://auth.avibe.bot/terms")) assertEquals(url, Destination.AUTHENTICATION, policy.destination(url))
        assertEquals(Destination.INSTANCE, policy.destination("https://instance.avibe.bot/terms"))
    }

    @Test
    fun `direct transport is limited to workbench documents and retires for login`() {
        val origin = requireNotNull(WebOrigin.configured("https://instance.example"))
        val policy = NavigationPolicy(origin)

        assertTrue(policy.usesDirectTransport("https://instance.example/"))
        assertTrue(policy.usesDirectTransport("https://instance.example/chat/1"))
        assertFalse(policy.usesDirectTransport("https://instance.example/login"))
        assertFalse(policy.usesDirectTransport("https://instance.example/login/?next=/chat"))
        assertFalse(policy.usesDirectTransport("https://instance.example/auth/login"))
        assertFalse(policy.usesDirectTransport("https://instance.example/auth/login/"))
        assertFalse(policy.usesDirectTransport("https://instance.example/auth/callback?code=fixture"))
        assertFalse(policy.usesDirectTransport("https://avibe.bot/login"))
    }

    @Test
    fun `silent authentication redirects retire credentials before the final workbench document`() {
        val events = mutableListOf<Boolean>()
        val navigation = DirectNavigation(policy) { events.add(it) }
        navigation.arrived("${origin.url}/")
        // API 35 delivers these as main-frame navigation requests, with only the final
        // Workbench URL delivered to onPageStarted and doUpdateVisitedHistory.
        navigation.requested("${origin.url}/auth/login")
        navigation.requested("https://avibe.bot/oauth/authorize")
        navigation.requested("https://avibe.bot/oauth/consent")
        navigation.requested("https://avibe.bot/oauth/consent/finish")
        navigation.requested("${origin.url}/auth/callback")
        navigation.requested("${origin.url}/")
        assertFalse(navigation.eligible)
        assertEquals(listOf(false), events)
        navigation.arrived("${origin.url}/")
        assertTrue(navigation.eligible)
        assertEquals(listOf(false, true), events)
    }

    @Test
    fun `recreation saves the same instance Workbench route without URL parameters`() {
        assertEquals("/chat/ses_1", policy.restorableRoute("${origin.url}/chat/ses_1?query=fixture#fragment"))
        assertEquals("/apps/editor", policy.restorableRoute("${origin.url}/apps/editor"))
        assertEquals("/settings/notifications", policy.restorableRoute("${origin.url}/settings/notifications"))
        for (url in listOf(
            "https://other.example/chat/ses_1",
            "${origin.url}/auth/login",
            "${origin.url}/remote/claim/callback?code=fixture",
            "${origin.url}/chat/../auth/callback",
            "${origin.url}/settings/%2e%2e/auth/callback",
            "${origin.url}/api/files/export",
        )) assertNull(url, policy.restorableRoute(url))
    }

    @Test
    fun `same-instance main frame is the sole bridge caller`() {
        assertTrue(policy.allowsBridge("https://instance.avibe.bot:443", true))
        assertFalse(policy.allowsBridge("https://instance.avibe.bot", false))
        assertFalse(policy.allowsBridge("https://instance.avibe.bot:8443", true))
        assertFalse(policy.allowsBridge("https://auth.avibe.bot", true))
        assertFalse(policy.allowsBridge("https://other.example", true))
        assertFalse(policy.allowsBridge("null", true))
    }

    @Test
    fun `history back only traverses an immediate same-instance entry`() {
        assertTrue(policy.allowsBack("${origin.url}/chat/2", "${origin.url}/chat/1"))
        assertFalse(policy.allowsBack("${origin.url}/chat/2", "https://avibe.bot/login"))
        assertFalse(policy.allowsBack("${origin.url}/chat/2", "https://other.example/"))
        assertFalse(policy.allowsBack("https://avibe.bot/login", "${origin.url}/chat/1"))
        assertFalse(policy.allowsBack("${origin.url}/chat/2", null))
    }

    @Test
    fun `unsupported account-provider entry suggests Avibe email sign-in without intercepting unrelated Github links`() {
        assertEquals(Destination.UNSUPPORTED_SIGN_IN, policy.destination("https://accounts.google.com/o/oauth2/auth"))
        assertEquals(Destination.UNSUPPORTED_SIGN_IN, policy.destination(
            "https://github.com/login/oauth/authorize?redirect_uri=https%3A%2F%2Fauth.avibe.bot%2Fauth%2Fv1%2Fcallback",
        ))
        assertEquals(Destination.UNSUPPORTED_SIGN_IN, policy.destination(
            "https://appleid.apple.com/auth/authorize?redirect_uri=https%3A%2F%2Favibe.bot%2Fcallback",
        ))
        assertEquals(Destination.EXTERNAL, policy.destination("https://github.com/login/device"))
        assertEquals(Destination.EXTERNAL, policy.destination(
            "https://github.com/login/oauth/authorize?redirect_uri=https%3A%2F%2Fother.example",
        ))
    }

    @Test
    fun `native external calls accept only web mail and phone targets`() {
        for (url in listOf("http://example.com", "https://example.com", "mailto:hello@example.com", "tel:+15550100")) {
            assertTrue(url, isExternalAppUrl(url))
        }
        for (url in listOf("file:///example", "intent://example", "mailto://example", "tel:", "https://user@example.com")) {
            assertFalse(url, isExternalAppUrl(url))
        }
    }

    @Test
    fun `account pages allow terms and privacy with the app language pinned`() {
        assertEquals(setOf("privacyPolicy", "termsOfUse", "accountDeletion"), MobileOnboardingView.ACCOUNT_PAGES)
        assertEquals("https://avibe.bot/terms?lang=zh", accountPageUrl("https://avibe.bot", "termsOfUse", "zh"))
        assertEquals("https://avibe.bot/terms?lang=zh", accountPageUrl("https://avibe.bot", "termsOfUse", "ZH"))
        assertEquals("https://avibe.bot/terms?lang=en", accountPageUrl("https://avibe.bot", "termsOfUse", "en"))
        assertEquals("https://avibe.bot/terms?lang=en", accountPageUrl("https://avibe.bot", "termsOfUse", "fr"))
        assertEquals("https://avibe.bot/terms?lang=en", accountPageUrl("https://avibe.bot", "termsOfUse", null))
        assertEquals("https://avibe.bot/privacy?lang=zh", accountPageUrl("https://avibe.bot", "privacyPolicy", "zh"))
        assertEquals("https://avibe.bot/privacy?lang=en", accountPageUrl("https://avibe.bot", "privacyPolicy", "en"))
        assertEquals("https://avibe.bot/account/delete", accountPageUrl("https://avibe.bot", "accountDeletion", "zh"))
        assertEquals("https://avibe.bot/account/delete", accountPageUrl("https://avibe.bot", "accountDeletion", "en"))
        assertNull(accountPageUrl("https://avibe.bot", "unknown", "en"))
    }
}
