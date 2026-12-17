"""Opt-in Android lifecycle evidence. ADB stays outside the native-auth mock suite."""

import json
import os
import re
import subprocess
import time
from xml.etree import ElementTree

import httpx
import pytest
from websockets.sync.client import connect


PACKAGE = "bot.avibe.android.fixture"
SERIAL = "emulator-5562"
PROCESS = f"{PACKAGE}:account_webview"
CDP = "127.0.0.1:19235"
ACCOUNT = "https://appassets.androidplatform.net/mobile/mobile.html"
WORKBENCH = "http://127.0.0.1:48651/"
OBSERVATIONS = "http://127.0.0.1:48652/__fixture/observations"


def adb(*args, check=True):
    return subprocess.run(
        ["adb", "-H", "127.0.0.1", "-P", "5038", "-s", SERIAL, *args],
        check=check, capture_output=True, text=True, timeout=25,
    ).stdout.strip()


def wait_for(probe, description):
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        if result := probe():
            return result
        time.sleep(0.15)
    pytest.fail(f"Timed out waiting for {description}")


def evaluate(page, expression):
    with connect(f"ws://{CDP}/devtools/page/{page}", proxy=None, open_timeout=3) as socket:
        socket.send(json.dumps({
            "id": 1, "method": "Runtime.evaluate",
            "params": {"expression": expression, "returnByValue": True, "awaitPromise": True},
        }))
        while (reply := json.loads(socket.recv(timeout=5))).get("id") != 1:
            pass
    assert "error" not in reply and "exceptionDetails" not in reply["result"], "WebView evaluation failed"
    return reply["result"]["result"].get("value")


def press(page, label, *, prefix=False):
    quoted = json.dumps(label)
    match = f".startsWith({quoted})" if prefix else f" === {quoted}"
    wait_for(lambda: evaluate(page, f"""(() => {{
        const button = [...document.querySelectorAll('button')].find(
            item => item.textContent.trim(){match} || item.getAttribute('aria-label') === {quoted}
        );
        if (!button || button.disabled) return false;
        button.click();
        return true;
    }})()"""), label)


def fill(page, selector, value):
    wait_for(lambda: evaluate(page, f"""(() => {{
        const field = document.querySelector({json.dumps(selector)});
        if (!field) return false;
        Object.getOwnPropertyDescriptor(Object.getPrototypeOf(field), 'value').set.call(field, {json.dumps(value)});
        field.dispatchEvent(new Event('input', {{ bubbles: true }}));
        return true;
    }})()"""), selector)


@pytest.mark.skipif(os.environ.get("AVIBE_ANDROID_COMPAT_SCENARIO") != "1", reason="needs the isolated API 35 fixture")
def test_android_compat_account_retires_storage_after_failed_sign_out():
    """AUTH-SETUP-949: retire account A locally and restore only B after a cold launch."""
    # Read the guest boot property so pytest can keep its isolated HOME.
    assert adb("shell", "getprop", "ro.boot.qemu.avd_name") == "avibe_api35_aosp_arm64"
    assert adb("shell", "getprop", "ro.build.version.sdk") == "35"
    assert "Active default network: none" in adb("shell", "dumpsys", "connectivity")
    assert adb("shell", "pm", "path", PACKAGE).startswith("package:")

    def process():
        return adb("shell", "pidof", PROCESS, check=False)

    def forward(pid):
        assert pid.isdecimal()
        adb("forward", f"tcp:{CDP.split(':')[1]}", f"localabstract:webview_devtools_remote_{pid}")

    def launch():
        adb("shell", "am", "force-stop", PACKAGE)
        adb("shell", "am", "start", "-W", "-n", f"{PACKAGE}/bot.avibe.android.MainActivity",
            "--ez", "fixture_compatibility", "true")
        pid = wait_for(process, "compatibility account process")
        forward(pid)
        return pid

    with httpx.Client(trust_env=False, timeout=3) as inspector:
        def observed():
            return inspector.get(OBSERVATIONS).raise_for_status().json()

        def target(url):
            try:
                rows = inspector.get(f"http://{CDP}/json/list").raise_for_status().json()
            except httpx.TransportError:
                return None  # The process has started but its WebView may not exist yet.
            return next((row["id"] for row in rows if row["type"] == "page"
                         and row["url"].split("#", 1)[0] == url and re.fullmatch(r"[A-Za-z0-9_-]+", row["id"])), None)

        def login(email):
            page = wait_for(lambda: target(ACCOUNT), "bundled account WebView")
            wait_for(lambda: evaluate(page, "window.avibeMobile?.platform === 'android' && !window.avibeNative"),
                     "native account bridge")
            press(page, "Continue with email")
            fill(page, "#mobile-login-email", email)
            press(page, "Sign in with password")
            fill(page, "#mobile-login-password", "fixture-password")
            press(page, "Sign in")
            press(page, "Personal workstation", prefix=True)
            return wait_for(lambda: target(WORKBENCH), "same Workbench origin")

        def principal(page):
            return evaluate(page, "fetch('/api/session').then(r => r.json()).then(session => session.author_id)")

        def messages(page):
            return evaluate(page, "fetch('/api/sessions/ses_main/messages').then(r => r.json()).then(data => data.messages)")

        def open_account_avatar():
            layout = "/data/local/tmp/avibe-compat-account-scenario.xml"
            adb("shell", "uiautomator", "dump", layout, check=False)
            try:
                xml = adb("exec-out", "cat", layout, check=False)
                if not xml:
                    return False
                for node in ElementTree.fromstring(xml).iter("node"):
                    if node.get("package") == PACKAGE and node.get("content-desc") == "Account" and node.get("clickable") == "true":
                        x1, y1, x2, y2 = map(int, re.findall(r"\d+", node.get("bounds")))
                        adb("shell", "input", "tap", str((x1 + x2) // 2), str((y1 + y2) // 2))
                        return True
                return False
            finally:
                adb("shell", "rm", "-f", layout)

        before = observed()
        assert "failedSignOutsWithSession" in before, "Start the loopback fixture with --compat-chat"
        assert adb("shell", "pm", "clear", PACKAGE) == "Success"
        try:
            old = launch()
            first = login("normal@example.test")
            assert principal(first) == "account-normal"
            fill(first, "textarea", "Isolated account A message")
            press(first, "Send")
            wait_for(lambda: evaluate(first, "document.body?.innerText.includes('Isolated fixture reply')"), "account A reply")
            assert evaluate(first, "localStorage.setItem('fixture-draft-owner', 'A'); localStorage.getItem('fixture-draft-owner')") == "A"
            press(first, "Back")
            wait_for(open_account_avatar, "native account avatar")
            page = wait_for(lambda: target(ACCOUNT), "native account sheet")
            signed_out_before = observed()["signedOutReads"]
            press(page, "Sign out on this device")
            fresh = wait_for(lambda: (pid if (pid := process()) and pid != old else None), "fresh account process")
            forward(fresh)
            page = wait_for(lambda: target(ACCOUNT), "signed-out account page")
            wait_for(lambda: evaluate(page, "document.body?.innerText.includes('Continue with email')"), "welcome after sign-out")
            assert target(WORKBENCH) is None
            after = observed()
            assert after["failedSignOutsWithSession"] == before["failedSignOutsWithSession"] + 1
            assert after["signedOutReads"] > signed_out_before

            second = login("password@example.test")
            assert principal(second) == "account-password"
            assert evaluate(second, "localStorage.getItem('fixture-draft-owner')") is None
            assert messages(second) == []
            signed_in = observed()
            assert signed_in["callbacks"] == before["callbacks"] + 2
            assert launch() not in (old, fresh)
            restored = wait_for(lambda: target(WORKBENCH), "automatic restore on cold launch")
            assert principal(restored) == "account-password"
            assert evaluate(restored, "localStorage.getItem('fixture-draft-owner')") is None
            assert messages(restored) == []
            assert observed()["callbacks"] == signed_in["callbacks"]
        finally:
            adb("forward", "--remove", "tcp:19235", check=False)
            adb("shell", "am", "force-stop", PACKAGE, check=False)
