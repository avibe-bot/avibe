"""Wire the fixture adapter into an already isolated HTTPS source export."""

from pathlib import Path
import sys

android = Path(sys.argv[1])
path = android / "app/src/main/java/bot/avibe/android/InstanceWebView.kt"
source = path.read_text()
fixture_manifest = android / "app/src/fixture/res/xml/fixture_network_security.xml"
assert "localhost_test_ca" in fixture_manifest.read_text(), "Use the disposable HTTPS fixture config"


def insert(marker: str, replacement: str) -> None:
    global source
    assert source.count(marker) == 1, marker
    source = source.replace(marker, replacement)


insert(
    "    val bridgeInstalled: Boolean",
    '''    private val fixtureProvider = if (BuildConfig.LOCAL_FIXTURE) {
        val control = requireNotNull(WebOrigin.configured("https://127.0.0.1:48652"))
        FixtureGitHubSignIn(view, origin, control, { !destroyed && committedOrigin == control }, ::restoreLoginForm)
    } else null
    val bridgeInstalled: Boolean''',
)
insert(
    "                        showUnsupportedSignIn()\n                        restoreLoginForm()",
    """                        if (fixtureProvider?.intercept(url) != true) {
                            showUnsupportedSignIn()
                            restoreLoginForm()
                        }""",
)
insert("                pendingBack = null", "                pendingBack = null\n                fixtureProvider?.cancel()")
insert("                rendererGone = true", "                rendererGone = true\n                fixtureProvider?.cancel()")
insert("        destroyed = true", "        destroyed = true\n        fixtureProvider?.cancel()")
path.write_text(source)

activity = path.with_name("MainActivity.kt")
source = activity.read_text()
insert("http://127.0.0.1:48654", "https://127.0.0.1:48654")
activity.write_text(source)
