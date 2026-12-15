package bot.avibe.android

import java.security.MessageDigest
import java.util.Base64
import org.junit.Assert.*
import org.junit.Test

class GitHubHandoffTest {
    private val control = WebOrigin.configured("https://account.example")!!
    private val instance = WebOrigin.configured("https://instance.example")!!
    private val token = "A".repeat(43)
    private val query = "continuation=oauth_continue_$token&lang=en"
    private val login = "${control.url}/login?$query"
    private val launch = "${control.url}/api/mobile/auth/browser?launch=$token"
    private val context = GitHubLoginContext.fromLogin(instance, control, login)!!
    private var time = 0L
    private val flow = GitHubHandoff { time }

    private fun starting() = checkNotNull(flow.start(context))
    private fun ready() = starting().also { assertTrue(flow.browser(it, token, launch)) }
    private fun callback(start: GitHubHandoff.Start) = "${control.url}/mobile/auth/complete?code=fixture&state=${start.state}"

    @Test fun exchangesOnceAndResumesTheOriginalInstance() {
        val start = ready()
        assertNull(flow.start(context))
        val exchange = flow.exchange(start, callback(start))!!
        assertEquals(token, exchange.transaction)
        assertEquals("fixture", exchange.code)
        assertEquals(start.challenge, Base64.getUrlEncoder().withoutPadding().encodeToString(
            MessageDigest.getInstance("SHA-256").digest(exchange.verifier.toByteArray(Charsets.US_ASCII)),
        ))
        assertNull(flow.exchange(start, callback(start)))
        val restored = flow.finish(start)!!
        assertEquals(instance, restored.instance)
        assertEquals("${control.url}/auth/resume?$query", restored.resumeUrl)
        assertNull(flow.finish(start))
        assertNull(flow.exchange(start, callback(start)))
    }

    @Test fun restrictsTheLoginContext() {
        listOf(
            login.replace("https:", "http:"), login.replace("/login?", "/login/sub?"),
            "$login&next=other", "$login&lang=zh", login.replace("account.example", "account.example.evil.example"),
        ).forEach { assertNull(GitHubLoginContext.fromLogin(instance, control, it)) }
        assertNull(GitHubLoginContext.fromLogin(control, control, login))
    }

    @Test fun restrictsBrowserLaunch() {
        listOf(
            launch.replace("https:", "http:"), launch.replace("account.example", "account.example:444"),
            launch.replace("/browser?", "/browser/other?"), "$launch&launch=$token", "$launch#fragment",
            launch.replace(token, "B".repeat(43)),
        ).forEach { url ->
            val start = starting()
            assertFalse(flow.browser(start, token, url))
            assertFalse(flow.owns(start))
        }
    }

    @Test fun rejectsCallbackOriginPathStateAndAmbiguousParameters() {
        val alterations: List<(String) -> String> = listOf(
            { it.replace("https:", "http:") }, { it.replace("account.example", "account.example.evil.example") },
            { it.replace("account.example", "user@account.example") }, { it.replace("account.example", "account.example:444") },
            { it.replace("/auth/complete", "/auth/%63omplete") }, { "$it&code=again" }, { "$it&state=again" },
            { "$it&error=cancelled" }, { "$it&extra=unexpected" }, { "$it#fragment" },
            { it.substringBefore("state=") + "state=$token" }, { it.replace("code=fixture", "error=cancelled") },
            { it.replace("code=fixture", "code=") }, { it.replace("code=fixture", "code=" + "a".repeat(4097)) },
        )
        for (alter in alterations) {
            val start = ready()
            assertNull(flow.exchange(start, alter(callback(start))))
            assertFalse(flow.owns(start))
        }
    }

    @Test fun cancellationSwitchAndProcessDeathDiscardPendingState() {
        val cancelled = ready()
        flow.cancel(cancelled)
        assertNull(flow.exchange(cancelled, callback(cancelled)))
        val abandoned = ready()
        flow.cancel()
        val replacement = ready()
        flow.cancel(abandoned)
        assertTrue(flow.owns(replacement))
        assertNull(flow.exchange(abandoned, callback(abandoned)))
        assertNull(GitHubHandoff { time }.exchange(replacement, callback(replacement)))
        assertNotNull(flow.exchange(replacement, callback(replacement)))
    }

    @Test fun expiresAndDoesNotRetryFailedExchange() {
        val expired = ready()
        time = 600_000
        assertNull(flow.exchange(expired, callback(expired)))
        val start = ready()
        assertNotNull(flow.exchange(start, callback(start) + "#"))
        flow.cancel(start)
        assertNull(flow.exchange(start, callback(start)))
        assertNull(flow.finish(start))
    }
}
