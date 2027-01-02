"""Opt-in API 35 exercise, on a disposable offline emulator and a fresh loopback server only."""

import json
import os
from pathlib import Path
import re
import runpy
import shlex
import subprocess
import time
from xml.etree import ElementTree

import httpx
from websockets.sync.client import connect

PACKAGE = "bot.avibe.android.pushprobe"
SERIAL = os.environ["ANDROID_SERIAL"]
PORT = os.environ["ANDROID_ADB_SERVER_PORT"]
ROOT = Path(__file__).resolve().parents[3]
CDP = "127.0.0.1:19547"
ORIGIN = "http://127.0.0.1:48651/"
assert re.fullmatch(r"emulator-\d+", SERIAL) and PORT.isdecimal() and PORT != "5037"


def adb(*args):
    return subprocess.check_output(["adb", "-H", "127.0.0.1", "-P", PORT, "-s", SERIAL, *args], text=True, timeout=25).strip()


def wait(probe, label):
    deadline = time.monotonic() + 25
    while time.monotonic() < deadline:
        if value := probe():
            return value
        time.sleep(0.2)
    raise AssertionError(label)


def evaluate(page, expression):
    with connect(f"ws://{CDP}/devtools/page/{page}", proxy=None, open_timeout=3) as socket:
        socket.send(json.dumps({"id": 1, "method": "Runtime.evaluate", "params": {
            "expression": expression, "returnByValue": True, "awaitPromise": True,
        }}))
        while (reply := json.loads(socket.recv(timeout=8))).get("id") != 1:
            pass
    assert "exceptionDetails" not in reply["result"]
    return reply["result"]["result"].get("value")


def main():
    assert adb("shell", "getprop", "ro.kernel.qemu") == "1"
    assert adb("shell", "getprop", "ro.build.version.sdk") == "35"
    assert "Active default network: none" in adb("shell", "dumpsys", "connectivity")
    play = bool(adb("shell", "pm", "list", "packages", "com.google.android.gms"))
    print("Google Play services present" if play else "AOSP: synthetic service availability")
    assert not adb("shell", "pm", "list", "packages", PACKAGE)
    assert not adb("forward", "--list") and not adb("reverse", "--list")
    client = httpx.Client(trust_env=False, timeout=5)

    def relay():
        return client.get("http://127.0.0.1:48652/__fixture/push").raise_for_status().json()

    def target(prefix):
        try:
            pages = client.get(f"http://{CDP}/json/list").raise_for_status().json()
        except httpx.TransportError:
            return None
        return next((row["id"] for row in pages if row["url"].startswith(prefix)), None)

    def launch():
        adb("shell", "am", "start", "-W", "-n", f"{PACKAGE}/bot.avibe.android.MainActivity", "--ez", "fixture_compatibility", "true")
        forward()

    def process():
        try:
            return adb("shell", "pidof", f"{PACKAGE}:account_webview")
        except subprocess.CalledProcessError:
            return None

    def forward():
        pid = wait(process, "isolated account process")
        assert pid.isdecimal()
        adb("forward", "tcp:19547", f"localabstract:webview_devtools_remote_{pid}")

    def background():
        pid = adb("shell", "pidof", f"{PACKAGE}:account_webview")
        assert pid.isdecimal()

        def lifecycle():
            return adb("logcat", "--pid", pid, "-b", "events", "-d", "-s", "wm_on_paused_called", "wm_on_resume_called")

        before = lifecycle().count("wm_on_paused_called")
        adb("shell", "input", "keyevent", "KEYCODE_HOME")
        wait(lambda: lifecycle().count("wm_on_paused_called") > before, "CompatibilityActivity finished onPause")

    def inject(data):
        args = ["shell", "am", "broadcast", "--include-stopped-packages", "-n", f"{PACKAGE}/bot.avibe.android.push.ProbeReceiver"]
        for key, value in data.items():
            args.extend(["--es", key, value])
        adb(*args)

    def tray():
        dump = adb("shell", "dumpsys", "notification", "--noredact")
        return dump.split("Notification List:", 1)[-1].split("  Snoozed notifications", 1)[0]

    def tap(text):
        adb("shell", "cmd", "statusbar", "expand-notifications")
        time.sleep(0.6)
        layout = "/data/local/tmp/avibe-push-probe.xml"
        adb("shell", "uiautomator", "dump", layout)
        xml = ElementTree.fromstring(adb("exec-out", "cat", layout))
        node = next(n for n in xml.iter("node") if n.get("text") == text)
        x1, y1, x2, y2 = map(int, re.findall(r"\d+", node.get("bounds")))
        adb("shell", "input", "tap", str((x1 + x2) // 2), str((y1 + y2) // 2))

    def settings(page):
        wait(lambda: evaluate(page, "!!document.querySelector('a[href=\"/inbox\"]')"), "inbox navigation mounted")
        evaluate(page, "document.querySelector('a[href=\"/inbox\"]').click()")
        press(page, "Notification settings")

    def login(email):
        account = wait(lambda: target("https://appassets.androidplatform.net/mobile/mobile.html"), "account")
        press(account, "Continue with email")
        fill(account, "#mobile-login-email", email)
        press(account, "Sign in with password")
        fill(account, "#mobile-login-password", "fixture-password")
        press(account, "Sign in")
        press(account, "Personal workstation", prefix=True)
        page = wait(lambda: target(ORIGIN), "Workbench")
        wait(lambda: evaluate(page, "!!window.avibeAndroidVoice"), "compatibility bridge")
        return page

    scenario = runpy.run_path(str(ROOT / "tests/scenarios/auth_setup/test_android_compat_account_scenario.py"))
    for name in ("press", "fill"):
        scenario[name].__globals__.update(evaluate=evaluate, wait_for=wait)
    press, fill = scenario["press"], scenario["fill"]
    assert relay()["requests"] == []
    apk = ROOT / "android/app/build/outputs/apk/pushProbe/app-pushProbe.apk"
    adb("install", str(apk))
    try:
        for port in (48651, 48652):
            adb("reverse", "--no-rebind", f"tcp:{port}", f"tcp:{port}")
        adb("shell", "pm", "grant", PACKAGE, "android.permission.POST_NOTIFICATIONS")
        previous = os.environ.get("PUSH_PROBE_PERMISSION") == "previous"
        if previous:
            # Seed only the disposable probe's pre-upgrade app preferences, without a push state.
            xml = '<map><boolean name="notification_permission_asked" value="true"/><boolean name="local_notifications_enabled" value="true"/></map>'
            command = f"mkdir -p shared_prefs && printf %s {shlex.quote(xml)} > shared_prefs/instances.xml"
            adb("shell", "run-as", PACKAGE, "sh", "-c", shlex.quote(command))
        launch()
        page = login("normal@example.test")
        if previous:
            wait(lambda: relay()["active"] == 1, "pre-existing explicit permission enrolled without another press")
            assert evaluate(page, "window.avibeAndroidVoice.call('localNotifications.status').then(s=>!s.pushOptInRequired && s.state==='on')")
            print("Prior explicit grant and enabled switch: enrolled without another prompt")
            settings(page)
        else:
            assert evaluate(page, "window.avibeAndroidVoice.call('push.subscribe',{vapidPublicKey:'test'}).then(()=>false,()=>true)")
            assert relay()["requests"] == []
            assert not evaluate(page, "window.avibeAndroidVoice.call('push.status').then(s=>s.permission==='granted')")
            assert "push-state" not in adb("shell", "run-as", PACKAGE, "ls", "no_backup")
            assert "fixture_token" not in adb("shell", "run-as", PACKAGE, "ls", "shared_prefs")
            print("Granted OS permission alone: no consent, no token, no relay traffic")
            settings(page)
            press(page, "Enable notifications")
        data = wait(lambda: (result if "message" in (result := relay()) else None), "instance subscription")
        assert data["requests"][:3] == ["PUT binding", "PATCH provider", "PUT registration"]
        assert data["requests"].count("PATCH provider") == 1
        wait(lambda: evaluate(page, "[...document.querySelectorAll('button')].some(b => b.textContent.trim() === 'Disable' && !b.disabled)"),
             "Web finished confirming the instance subscription")
        inject(data["message"])
        inject(data["test"])
        wait(lambda: "Foreground test" in tray(), "test notification is visible in the foreground")
        assert "Hello from the fixture" not in tray()
        print("Compatibility Workbench in front: only the test notification appeared")
        tap("Foreground test")
        time.sleep(1)
        forward()
        wait(lambda: target(ORIGIN + "inbox"), "foreground test opened the Inbox")
        wait(lambda: "tag=push:" not in tray(), "the trusted page acknowledged the foreground test tap")
        wait(lambda: client.post("http://127.0.0.1:48652/__fixture/unread", json={"count": 0}).raise_for_status().json()["listeners"],
             "restored Workbench subscribed before backgrounding")
        background()
        unread = client.post("http://127.0.0.1:48652/__fixture/unread", json={"count": 1}).raise_for_status().json()
        assert unread["listeners"] > 0
        inject({**data["message"], "gcm.n.e": "1", "gcm.n.title": "Plaintext"})
        time.sleep(0.3)
        assert "Hello from the fixture" not in tray()
        assert "Plaintext" not in tray()
        assert "tag=push:" not in tray()
        assert not any(PACKAGE in line and "id=1 " in line for line in tray().splitlines())
        # The foreground delivery is already receipted. A replay must stay silent even after Home.
        inject(data["message"])
        time.sleep(0.3)
        assert "tag=push:" not in tray()
        fresh_message = relay()["message"]
        assert fresh_message["ct"] != data["message"]["ct"]
        inject(fresh_message)
        wait(lambda: "Hello from the fixture" in tray(), "decrypted message")
        inject(fresh_message)
        assert sum(line.strip().startswith("NotificationRecord(") and "tag=push:" in line for line in tray().splitlines()) == 1
        inject(data["quiet"])
        wait(lambda: "Updated words" in tray(), "quiet replacement")
        time.sleep(0.3)
        assert sum(line.strip().startswith("NotificationRecord(") and "tag=push:" in line for line in tray().splitlines()) == 1
        print("No plaintext, local duplicate or foreground replay; fresh ciphertext, duplicate and quiet replacement: one notification")
        # Keep the already-open instance reachable while account discovery is offline.
        adb("reverse", "--remove", "tcp:48652")
        try:
            tap("Updated words")
            page = wait(lambda: target(ORIGIN + "chat/ses_main"), "current instance opens without account discovery")
            wait(lambda: "tag=push:" not in tray(), "the page acknowledged the conversation tap")
        finally:
            adb("reverse", "--no-rebind", "tcp:48652", "tcp:48652")
        inject(data["quiet"])
        assert not any(line.strip().startswith("NotificationRecord(") and "tag=push:" in line for line in tray().splitlines())
        print("Tap opened ses_main without account discovery; a late quiet update did not resurrect the notification")
        # A chat can hide the tab bar. The fixture serves its Workbench document at /.
        evaluate(page, "location.assign('/')")
        page = wait(lambda: target(ORIGIN), "Workbench after the offline tap")
        wait(lambda: evaluate(page, "!!window.avibeAndroidVoice"), "bridge on the new document")
        settings(page)
        press(page, "Disable")
        wait(lambda: not relay()["provider"] and not relay()["active"], "whole-device revoke")
        inject(data["message"])
        assert not any(line.strip().startswith("NotificationRecord(") and "tag=push:" in line for line in tray().splitlines())
        assert "fixture_token" not in adb("shell", "run-as", PACKAGE, "ls", "shared_prefs")
        assert not evaluate(page, "window.avibeAndroidVoice.call('push.subscribe',{vapidPublicKey:'test'}).then(()=>true,()=>false)")
        press(page, "Enable notifications")
        wait(lambda: relay()["active"] == 1 and relay()["requests"].count("PATCH provider") == 2, "fresh provider")
        print("Disable revoked the provider and registration; re-enable sent a fresh token")
        wait(lambda: evaluate(page, "[...document.querySelectorAll('button')].some(b => b.textContent.trim() === 'Disable' && !b.disabled)"),
             "fresh subscription confirmed")
        fresh = relay()
        adb("shell", "am", "force-stop", PACKAGE)
        inject(fresh["message"])
        wait(lambda: "Hello from the fixture" in tray(), "background delivery after process death")
        discovery = "http://127.0.0.1:48652/__fixture/push/discovery"
        client.post(discovery, json={"hold": True}).raise_for_status()
        tap("Hello from the fixture")
        wait(lambda: client.get(discovery).json()["waiting"], "cold tap awaiting discovery")
        forward()
        background()
        client.post(discovery, json={"hold": False}).raise_for_status()
        # The tap may not open a Workbench in the background. Keep the original account page
        # alive while the response crosses the process boundary and the callback runs.
        time.sleep(1)
        assert target("https://appassets.androidplatform.net/mobile/mobile.html")
        assert target(ORIGIN) is None, "discovery opened a Workbench before the app resumed"
        assert "Hello from the fixture" in tray()
        # Resume the same task from Recents. Starting MainActivity again would create a second Workbench.
        pid = process()
        adb("shell", "input", "keyevent", "KEYCODE_APP_SWITCH")
        time.sleep(0.7)
        width, height = map(int, adb("shell", "wm", "size").split()[-1].split("x"))
        adb("shell", "input", "tap", str(width // 2), str(height // 2))
        wait(lambda: PACKAGE in adb("shell", "dumpsys", "activity", "activities").split("ResumedActivity:")[-1].splitlines()[0],
             "the original Workbench returned from Recents")
        assert process() == pid
        wait(lambda: target(ORIGIN + "chat/ses_main"), "cold tap opens the conversation after resume")
        wait(lambda: "tag=push:" not in tray(), "the page acknowledged the cold tap")
        print("Process restart and backgrounded discovery restored the correct conversation after resume")
        background()
        inject(fresh["device"])
        wait(lambda: "A new device signed in" in tray(), "new-device notification")
        tap("A new device signed in")
        time.sleep(1)
        forward()
        wait(lambda: target(ORIGIN + "settings/remote-access"), "new-device tap opens the devices page")
        wait(lambda: "tag=push:" not in tray(), "the page acknowledged the new-device tap")
        print("New-device notification opened remote access settings")
        page = target(ORIGIN + "settings/remote-access")
        for email, expected in [("normal@example.test", 3), ("password@example.test", 4), ("normal@example.test", None)]:
            if expected is None:
                await_disable = "window.avibeAndroidVoice.call('localNotifications.disable').then(s=>s.state==='off')"
                assert evaluate(page, await_disable)
            old_process = process()
            evaluate(page, "window.avibeAndroidVoice.call('app.showAccount',{start:'account'})")
            sheet = wait(lambda: target("https://appassets.androidplatform.net/mobile/mobile.html"), "account sheet")
            press(sheet, "Sign out on this device")
            wait(lambda: (pid := process()) and pid != old_process, "new compatibility process")
            forward()
            wait(lambda: not relay()["provider"] and not relay()["active"], "retired account's subscription")
            page = login(email)
            if expected is None:
                assert evaluate(page, "window.avibeAndroidVoice.call('localNotifications.status').then(s=>s.state==='off')")
                assert not evaluate(page, "window.avibeAndroidVoice.call('push.subscribe',{vapidPublicKey:'test'}).then(()=>true,()=>false)")
                assert relay()["requests"].count("PATCH provider") == 4 and not relay()["active"]
                break
            wait(lambda: relay()["active"] == 1 and relay()["requests"].count("PATCH provider") == expected,
                 "fresh account binding without another prompt")
            assert evaluate(page, "window.avibeAndroidVoice.call('localNotifications.status').then(s=>!s.pushOptInRequired)")
        print("Same and different accounts enrolled with fresh tokens after sign-out; an explicit opt-out stayed off")
    finally:
        adb("uninstall", PACKAGE)
        adb("forward", "--remove", "tcp:19547")
        for port in (48651, 48652):
            adb("reverse", "--remove", f"tcp:{port}")
        client.close()


if __name__ == "__main__":
    main()
