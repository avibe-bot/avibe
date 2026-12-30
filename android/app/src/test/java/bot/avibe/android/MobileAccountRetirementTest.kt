package bot.avibe.android

import android.content.SharedPreferences
import java.lang.reflect.InvocationHandler
import java.lang.reflect.Proxy
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test
import org.junit.runner.RunWith
import org.junit.runners.Parameterized

@RunWith(Parameterized::class)
class MobileAccountRetirementTest(private val active: String) {
    companion object {
        @JvmStatic
        @Parameterized.Parameters(name = "{0}")
        fun accountStores() = listOf("mobile_account", "mobile_account_compat")
    }

    @Test fun `explicit logout forgets the active account`() {
        assertRetirement { prefs -> commitAccountRotation(prefs, "next-profile") }
    }

    @Test fun `discovery of server sign-out forgets the active account`() {
        assertDiscoveredRetirement(null, "signedOut")
    }

    @Test fun `discovery of a different account forgets only the outgoing account`() {
        assertDiscoveredRetirement("incoming", "signedIn")
    }

    @Test fun `same account and ongoing challenges keep the current session`() {
        assertFalse(requiresAccountRotation("outgoing", "outgoing", "signedIn"))
        assertFalse(requiresAccountRotation("outgoing", null, "twoFactorRequired"))
        assertFalse(requiresAccountRotation(null, null, "signedOut"))
    }

    @Test fun `rotation without an active account preserves stored records for other accounts`() {
        val prefs = AccountPrefs(mapOf("selection:other" to "instance", "recent:other" to "[]"))
        commitAccountRotation(prefs.api, "next-profile")
        assertEquals(mapOf("selection:other" to "instance", "recent:other" to "[]", "profile" to "next-profile"), prefs.values)
    }

    private fun assertDiscoveredRetirement(account: String?, status: String) {
        assertRetirement { prefs ->
            assertTrue(requiresAccountRotation(prefs.getString("account", null), account, status))
            commitAccountRotation(prefs, "next-profile")
        }
    }

    private fun assertRetirement(rotate: (SharedPreferences) -> Unit) {
        val original = if (active == "mobile_account_compat") savedAccount + ("scope" to "compat-scope") else savedAccount
        val selected = AccountPrefs(original)
        val expected = selected.values - setOf("account", "selection:outgoing", "recent:outgoing") +
            ("profile" to "next-profile")

        rotate(selected.api)

        // The new profile and privacy cleanup must reach disk together before process retirement.
        assertEquals(active, listOf(expected), selected.commits)
        assertEquals(active, expected, selected.values)
    }

    private class AccountPrefs(initial: Map<String, String>) {
        var values = initial.toMap()
            private set
        val commits = mutableListOf<Map<String, String>>()
        val api = stub(SharedPreferences::class.java) { _, method, args ->
            when (method.name) {
                "getString" -> values[args[0]] ?: args[1]
                "edit" -> editor()
                else -> error("Unexpected preference call ${method.name}")
            }
        }

        private fun editor(): SharedPreferences.Editor {
            val pending = values.toMutableMap()
            return stub(SharedPreferences.Editor::class.java) { proxy, method, args ->
                when (method.name) {
                    "remove" -> proxy.also { pending.remove(args[0] as String) }
                    "putString" -> proxy.also { pending[args[0] as String] = args[1] as String }
                    "commit" -> true.also {
                        values = pending.toMap()
                        commits += values
                    }
                    else -> error("Unexpected editor call ${method.name}")
                }
            }
        }

        private fun <T : Any> stub(type: Class<T>, handler: InvocationHandler): T =
            requireNotNull(type.cast(Proxy.newProxyInstance(type.classLoader, arrayOf(type), handler)))
    }

    private val savedAccount = mapOf(
        "account" to "outgoing",
        "profile" to "old-profile",
        "selection:outgoing" to "previous-instance\nhttps://example.test",
        "recent:outgoing" to "[\"previous-instance\"]",
        "selection:incoming" to "other-instance\nhttps://other.example.test",
        "recent:incoming" to "[\"other-instance\"]",
    )
}
