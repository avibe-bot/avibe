#!/usr/bin/env python3
"""Drive the real Android release APK upgrade walk on an emulator via ADB + UIAutomator."""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import ssl
import subprocess
import sys
import time
import struct
import urllib.request
from xml.etree import ElementTree as ET
import zlib

PACKAGE = "bot.avibe.android"
ACTIVITY = f"{PACKAGE}/bot.avibe.android.MainActivity"
ARTIFACTS = Path(os.environ.get("WALK_ARTIFACTS", "walk-artifacts"))
ARTIFACTS.mkdir(parents=True, exist_ok=True)
OLD_APK = Path(os.environ["OLD_APK"])
NEW_APK = Path(os.environ["NEW_APK"]) if os.environ.get("NEW_APK") else None  # None: old half only
CA_CERT = Path(os.environ["CA_CERT_PATH"])
# Old system WebView: the App runs the Workbench in :account_webview, and 0.1.0 has no switcher in the header.
COMPAT = bool(os.environ.get("WALK_COMPAT"))
OLD = (os.environ.get("OLD_VERSION", ""), os.environ.get("OLD_CODE", ""))
NEW = (os.environ.get("NEW_VERSION", ""), os.environ.get("NEW_CODE", ""))


def adb(*args: str, check: bool = True, text: bool = True, timeout: int = 60) -> subprocess.CompletedProcess:
    res = subprocess.run(["adb", *args], capture_output=True, text=text, errors="replace" if text else None, timeout=timeout)
    if check and res.returncode != 0:
        raise RuntimeError(f"adb {' '.join(args)} failed (rc={res.returncode}): {res.stderr.strip() or res.stdout.strip()}")
    return res


def png_avg_luma(path: Path) -> float:
    """Compute average center-region luminance (0-255) of an 8-bit RGB/RGBA PNG using stdlib only."""
    data = path.read_bytes()
    assert data[:8] == b"\x89PNG\r\n\x1a\n", f"Not a PNG: {path}"
    pos = 8
    width = height = color_type = 0
    idat = bytearray()
    while pos < len(data):
        length, ctype = struct.unpack(">I4s", data[pos : pos + 8])
        chunk = data[pos + 8 : pos + 8 + length]
        pos += 12 + length
        if ctype == b"IHDR":
            width, height, bit_depth, color_type = struct.unpack(">IIBB", chunk[:10])
            assert bit_depth == 8 and color_type in (2, 6), f"Unsupported PNG format: {bit_depth}/{color_type}"
        elif ctype == b"IDAT":
            idat.extend(chunk)
        elif ctype == b"IEND":
            break
    bpp = 4 if color_type == 6 else 3
    stride = width * bpp
    raw = zlib.decompress(bytes(idat))
    prev = bytearray(stride)
    rows: list[bytes] = []
    idx = 0
    for _ in range(height):
        flt = raw[idx]
        idx += 1
        row = bytearray(raw[idx : idx + stride])
        idx += stride
        if flt == 1:
            for i in range(bpp, stride):
                row[i] = (row[i] + row[i - bpp]) & 0xFF
        elif flt == 2:
            for i in range(stride):
                row[i] = (row[i] + prev[i]) & 0xFF
        elif flt == 3:
            for i in range(stride):
                a = row[i - bpp] if i >= bpp else 0
                row[i] = (row[i] + ((a + prev[i]) >> 1)) & 0xFF
        elif flt == 4:
            for i in range(stride):
                a = row[i - bpp] if i >= bpp else 0
                b = prev[i]
                c = prev[i - bpp] if i >= bpp else 0
                p = a + b - c
                pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
                pr = a if pa <= pb and pa <= pc else (b if pb <= pc else c)
                row[i] = (row[i] + pr) & 0xFF
        rows.append(bytes(row))
        prev = row
    total = 0.0
    count = 0
    for y in range(height // 4, 3 * height // 4, 4):
        row = rows[y]
        for x in range(width // 4, 3 * width // 4, 4):
            off = x * bpp
            total += 0.299 * row[off] + 0.587 * row[off + 1] + 0.114 * row[off + 2]
            count += 1
    return total / max(count, 1)


def screenshot(name: str) -> Path:
    out = ARTIFACTS / name
    res = adb("exec-out", "screencap", "-p", text=False, timeout=30)
    out.write_bytes(res.stdout)
    print(f"[shot] saved {out} ({len(res.stdout)} bytes)", flush=True)
    return out


def close_foreign_box(root: ET.Element) -> bool:
    """The emulator's own launcher sometimes stops answering right after the boot, and its box covers the App.
    Only boxes that name another program are closed; one that names Avibe stays and fails the walk."""
    texts = visible_texts(root)
    title = next((t for t in texts if re.search(r"(isn.t responding|keeps stopping|has stopped)$", t)), None)
    if title is None or title.startswith("Avibe"):
        return False
    button = find_node(root, text="Close app") or find_node(root, text="Wait")
    print(f"[kit] a box of another program: {title!r}, closed: {button is not None}", flush=True)
    if button is not None:
        tap_node(button, "the box of another program")
        time.sleep(1.5)
    return button is not None


def dump_ui() -> ET.Element:
    remote = "/data/local/tmp/ui_dump.xml"
    last_err = ""
    for attempt in range(5):
        adb("shell", "rm", "-f", remote, check=False)
        res = adb("shell", "uiautomator", "dump", remote, check=False, timeout=30)
        xml_res = adb("exec-out", "cat", remote, check=False, timeout=30)
        xml_text = xml_res.stdout.strip()
        if xml_text.startswith("<?xml") or xml_text.startswith("<hierarchy"):
            try:
                root = ET.fromstring(xml_text)
                if not close_foreign_box(root):
                    return root
                last_err = "a box of another program lay over the App"
            except ET.ParseError as exc:
                last_err = str(exc)
        else:
            last_err = (res.stdout + " " + res.stderr + " " + xml_text)[:200]
        time.sleep(1.0)
    raise RuntimeError(f"uiautomator dump failed: {last_err}")


def save_ui_dump(name: str, root: ET.Element) -> None:
    (ARTIFACTS / name).write_text(ET.tostring(root, encoding="unicode"), encoding="utf-8")


def all_nodes(root: ET.Element) -> list[dict[str, str]]:
    out = []
    for node in root.iter("node"):
        text = (node.get("text") or "").strip()
        desc = (node.get("content-desc") or "").strip()
        cls = node.get("class") or ""
        bounds = node.get("bounds") or ""
        rid = node.get("resource-id") or ""
        out.append({
            "text": text,
            "desc": desc,
            "class": cls,
            "bounds": bounds,
            "resource_id": rid,
            "clickable": node.get("clickable") or "",
            "checked": node.get("checked") or "",
            "selected": node.get("selected") or "",
            "package": node.get("package") or "",
        })
    return out


def visible_texts(root: ET.Element) -> list[str]:
    vals = []
    for n in all_nodes(root):
        if n["text"]:
            vals.append(n["text"])
        if n["desc"] and n["desc"] != n["text"]:
            vals.append(f"[{n['desc']}]")
    return vals


def bounds_center(bounds: str) -> tuple[int, int]:
    nums = [int(x) for x in re.findall(r"\d+", bounds)]
    if len(nums) != 4:
        raise ValueError(f"Invalid bounds: {bounds!r}")
    return (nums[0] + nums[2]) // 2, (nums[1] + nums[3]) // 2


def find_node(
    root: ET.Element,
    *,
    text: str | None = None,
    text_contains: str | None = None,
    desc: str | None = None,
    desc_contains: str | None = None,
    cls: str | None = None,
    resource_id_contains: str | None = None,
) -> dict[str, str] | None:
    for n in all_nodes(root):
        if text is not None and n["text"] != text:
            continue
        if text_contains is not None and text_contains.lower() not in n["text"].lower() and text_contains.lower() not in n["desc"].lower():
            continue
        if desc is not None and n["desc"] != desc:
            continue
        if desc_contains is not None and desc_contains.lower() not in n["desc"].lower():
            continue
        if cls is not None and cls not in n["class"]:
            continue
        if resource_id_contains is not None and resource_id_contains not in n["resource_id"]:
            continue
        if not n["bounds"] or n["bounds"] == "[0,0][0,0]":
            continue
        return n
    return None


def wait_for_node(label: str, timeout: float = 90.0, **criteria) -> tuple[ET.Element, dict[str, str]]:
    deadline = time.monotonic() + timeout
    last_root = None
    while time.monotonic() < deadline:
        root = dump_ui()
        last_root = root
        node = find_node(root, **criteria)
        if node is not None:
            print(f"[ui] found {label}: text={node['text']!r} desc={node['desc']!r} bounds={node['bounds']}", flush=True)
            return root, node
        time.sleep(1.0)
    if last_root is not None:
        save_ui_dump(f"timeout-{re.sub(r'[^a-zA-Z0-9_-]+', '_', label)}.xml", last_root)
        screenshot(f"timeout-{re.sub(r'[^a-zA-Z0-9_-]+', '_', label)}.png")
        print(f"[ui] visible on timeout ({label}): {visible_texts(last_root)[:40]}", flush=True)
    raise TimeoutError(f"Timed out waiting for {label} ({criteria})")


def tap_node(node: dict[str, str], label: str = "") -> None:
    x, y = bounds_center(node["bounds"])
    print(f"[tap] {label or node['text'] or node['desc']} at ({x}, {y})", flush=True)
    adb("shell", "input", "tap", str(x), str(y))


def hide_keyboard() -> None:
    """Dismiss the soft keyboard if visible so lower WebView buttons are uncovered."""
    for _ in range(3):
        out = adb("shell", "dumpsys", "input_method", check=False).stdout
        if "mInputShown=true" not in out:
            return
        print("[ui] soft keyboard visible; dismissing", flush=True)
        adb("shell", "input", "keyevent", "KEYCODE_BACK")
        time.sleep(1.0)


def type_text(value: str) -> None:
    escaped = value.replace(" ", "%s")
    adb("shell", "input", "text", escaped)
    time.sleep(0.5)
    hide_keyboard()


def swipe_up() -> None:
    adb("shell", "input", "swipe", "540", "1700", "540", "700", "300")


def dumpsys_pkg() -> dict[str, str]:
    out = adb("shell", "dumpsys", "package", PACKAGE).stdout
    info: dict[str, str] = {}
    for key, pattern in (
        ("versionCode", r"versionCode=(\d+)"),
        ("versionName", r"versionName=([^\s]+)"),
        ("firstInstallTime", r"firstInstallTime=([^\n]+)"),
        ("lastUpdateTime", r"lastUpdateTime=([^\n]+)"),
    ):
        m = re.search(pattern, out)
        if m:
            info[key] = m.group(1).strip()
    return info


def read_shared_pref(filename: str) -> str:
    res = adb("shell", "cat", f"/data/data/{PACKAGE}/shared_prefs/{filename}", check=False)
    return res.stdout if res.returncode == 0 else ""


def posted_notifications() -> list[str]:
    """Keys of the App's notifications that are really up now: user|package|id|tag|uid."""
    out = adb("shell", "cmd", "notification", "list").stdout
    return [line.strip() for line in out.splitlines() if f"|{PACKAGE}|" in line]


def fixture_state() -> dict:
    ctx = ssl.create_default_context(cafile=str(CA_CERT))
    port = os.environ.get("HTTPS_PORT", "18443")
    req = urllib.request.Request(f"https://127.0.0.1:{port}/__fixture/state", headers={"Host": "avibe.bot"})
    # Connect directly to 127.0.0.1; skip hostname check since SAN is avibe.bot.
    ctx.check_hostname = False
    with urllib.request.urlopen(req, context=ctx, timeout=10) as resp:
        return json.loads(resp.read().decode("utf-8"))


def open_settings_general() -> None:
    """Open Settings -> General from mobile Workbench (Apps drawer -> Settings -> General)."""
    root = dump_ui()
    save_ui_dump("workbench-before-settings.xml", root)
    print(f"[ui] workbench texts: {visible_texts(root)[:50]}", flush=True)
    if find_node(root, text="Appearance") is not None or find_node(root, text="Dark") is not None:
        return
    # On mobile Workbench, the bottom tab bar has "Apps", which opens MobileDockDrawer containing "Settings".
    node = (
        find_node(root, text="Settings")
        or find_node(root, text="Apps")
        or find_node(root, desc="Apps")
        or find_node(root, text_contains="More")
    )
    if node is None:
        raise RuntimeError(f"Could not locate Apps/Settings entry in Workbench: {visible_texts(root)[:50]}")
    tap_node(node, "open Apps/Settings")
    time.sleep(1.5)
    root = dump_ui()
    save_ui_dump("after-apps-tap.xml", root)
    print(f"[ui] after Apps tap: {visible_texts(root)[:50]}", flush=True)
    if find_node(root, text="Appearance") is None and find_node(root, text="Dark") is None:
        settings_btn = find_node(root, text="Settings") or find_node(root, desc="Settings")
        if settings_btn is not None:
            tap_node(settings_btn, "Settings")
            time.sleep(1.5)
            root = dump_ui()
            save_ui_dump("after-settings-tap.xml", root)
            print(f"[ui] after Settings tap: {visible_texts(root)[:50]}", flush=True)
        if find_node(root, text="Appearance") is None and find_node(root, text="Dark") is None:
            general_btn = find_node(root, text="General") or find_node(root, text_contains="General")
            if general_btn is not None:
                tap_node(general_btn, "General")
                time.sleep(1.5)


def navigate_to_settings_tab(tab_name: str) -> None:
    """From anywhere in Settings (or Workbench), open the given Settings section."""
    for _ in range(4):
        root = dump_ui()
        node = find_node(root, text=tab_name) or find_node(root, desc=tab_name)
        if node is not None:
            tap_node(node, f"settings tab {tab_name}")
            time.sleep(1.5)
            return
        # On narrow mobile view, Settings subpage has an "All settings" button to return to the Settings menu list.
        back_btn = (
            find_node(root, desc="All settings")
            or find_node(root, text_contains="All settings")
            or find_node(root, desc_contains="Back")
        )
        if back_btn is not None:
            tap_node(back_btn, "back to settings list")
            time.sleep(1.5)
        else:
            adb("shell", "input", "keyevent", "KEYCODE_BACK")
            time.sleep(1.5)
    root, node = wait_for_node(f"settings tab {tab_name}", timeout=20, text=tab_name)
    tap_node(node, f"settings tab {tab_name}")
    time.sleep(1.5)


def wait_for_dark_selected() -> dict[str, str]:
    for _ in range(4):
        root = dump_ui()
        node = find_node(root, text="Dark") or find_node(root, desc="Dark")
        if node is not None:
            return node
        swipe_up()
        time.sleep(1.0)
    _, node = wait_for_node("Dark theme choice", timeout=20, text="Dark")
    return node


def is_dark_checked(root: ET.Element) -> bool:
    for node in root.iter("node"):
        if (node.get("text") or "").strip() == "Dark" or (node.get("content-desc") or "").strip() == "Dark":
            if node.get("checked") == "true" or node.get("selected") == "true":
                return True
        # Check parent radio button containing a Dark child
        if node.get("checked") == "true" or node.get("selected") == "true":
            for child in node.iter("node"):
                if (child.get("text") or "").strip() == "Dark":
                    return True
    return False


def assert_app_healthy() -> None:
    """Error dialogs are switched off, so the App's own crashes and ANRs are read from the log."""
    log = adb("logcat", "-d", "-b", "main,system,crash", timeout=60).stdout
    ours = [
        line for line in log.splitlines()
        if PACKAGE in line and ("ANR in " in line or "AndroidRuntime" in line or ">>> " in line)
    ]
    print(f"[health] crash or ANR lines of the App: {ours[:10]}", flush=True)
    assert not ours, f"The App crashed or stopped responding: {ours[:10]}"


def dismiss_old_webview_notice() -> None:
    got_it = find_node(dump_ui(), text="Got it")
    if got_it is not None:
        tap_node(got_it, "Got it (old WebView notice)")
        time.sleep(1.0)


def assert_compat_process() -> None:
    pid = adb("shell", "pidof", f"{PACKAGE}:account_webview", check=False).stdout.strip()
    print(f"[compat] :account_webview pid={pid!r}", flush=True)
    assert pid, "Not in compatibility mode: no :account_webview process"


def check_compat_old() -> str:
    """0.1.0 on an old WebView: no switcher in the header, but the avatar at the top right still gets there."""
    assert_compat_process()
    root = dump_ui()
    save_ui_dump("03a-old-compat-header.xml", root)
    screenshot("03a-old-compat-header.png")
    assert find_node(root, text_contains="Switch instance") is None, "0.1.0 already shows the switcher"
    avatar = find_node(root, desc="Account")
    assert avatar is not None, f"No account avatar in compatibility mode: {visible_texts(root)[:40]}"
    tap_node(avatar, "account avatar")
    wait_for_node("Switch instance in the account sheet", timeout=30, text_contains="Switch instance")
    time.sleep(1.0)
    screenshot("03b-old-compat-account.png")
    adb("shell", "input", "keyevent", "KEYCODE_BACK")
    wait_for_node("Workbench again", timeout=30, text_contains="What\u2019s next")
    time.sleep(1.0)
    return "no switcher in the header; avatar -> Switch instance works"


def main() -> None:
    summary: dict[str, object] = {}

    # 1. Install OLD APK (old)
    print(f"=== Step 1: Install OLD APK {OLD_APK} ===", flush=True)
    adb("uninstall", PACKAGE, check=False)
    adb("install", str(OLD_APK), timeout=240)
    old_pkg = dumpsys_pkg()
    print(f"[pkg] installed old: {old_pkg}", flush=True)
    assert old_pkg.get("versionCode") == OLD[1], f"Expected old {OLD}, got {old_pkg}"
    assert old_pkg.get("versionName") == OLD[0], f"Expected old {OLD}, got {old_pkg}"
    summary["old_package"] = old_pkg

    # 2. Launch OLD APK and sign in (tap Retry if initial boot network race appeared)
    print("=== Step 2: Launch old and sign in ===", flush=True)
    adb("shell", "am", "start", "-W", "-n", ACTIVITY)
    deadline = time.monotonic() + 90.0
    btn = None
    while time.monotonic() < deadline:
        root = dump_ui()
        btn = find_node(root, text_contains="Continue with email")
        if btn is not None:
            break
        retry_btn = find_node(root, text="Retry")
        if retry_btn is not None:
            tap_node(retry_btn, "Retry initial session load")
            time.sleep(2.0)
            continue
        time.sleep(1.0)
    if btn is None:
        _, btn = wait_for_node("Continue with email", timeout=10, text_contains="Continue with email")
    screenshot("01-old-welcome.png")
    tap_node(btn, "Continue with email")

    _, email_field = wait_for_node("email EditText", timeout=30, cls="EditText")
    tap_node(email_field, "email input")
    time.sleep(0.8)
    type_text("normal@example.test")

    _, pw_mode = wait_for_node("Sign in with password", timeout=30, text_contains="Sign in with password")
    tap_node(pw_mode, "Sign in with password")

    # Wait for password field (second or focused EditText)
    time.sleep(1.5)
    root = dump_ui()
    edit_nodes = [n for n in all_nodes(root) if "EditText" in n["class"] and n["bounds"] != "[0,0][0,0]"]
    assert edit_nodes, f"No password EditText found: {visible_texts(root)[:30]}"
    pw_field = edit_nodes[-1]
    tap_node(pw_field, "password input")
    time.sleep(0.8)
    type_text("fixture-password")

    _, signin_btn = wait_for_node("Sign in button", timeout=30, text="Sign in")
    tap_node(signin_btn, "Sign in")

    # Instance picker -> Personal workstation
    _, inst_btn = wait_for_node("Personal workstation", timeout=45, text_contains="Personal workstation")
    screenshot("02-old-instances.png")
    tap_node(inst_btn, "Personal workstation")

    # Wait for Workbench to load
    if COMPAT:
        wait_for_node("Workbench loaded (compatibility)", timeout=90, text_contains="What\u2019s next")
    else:
        wait_for_node("Workbench loaded", timeout=60, text_contains="Personal workstation")
    time.sleep(3.0)
    dismiss_old_webview_notice()
    if COMPAT:
        summary["compat_old"] = check_compat_old() if OLD[0] == "0.1.0" else "0.1.1 and later have the switcher"
    old_wb_shot = screenshot("03-old-workbench.png")
    old_wb_luma = round(png_avg_luma(old_wb_shot), 1)
    print(f"[ui] old initial Workbench luminance={old_wb_luma} (expected light > 180)", flush=True)
    assert old_wb_luma > 180.0, f"Expected initial Light theme (>180), got {old_wb_luma}"
    summary["old_initial_luma"] = old_wb_luma
    st_before = fixture_state()
    print(f"[server] after old sign-in: {st_before['stats']}", flush=True)
    assert st_before["stats"]["authenticatedInstanceReads"] >= 1, "Expected authenticated /api/session on old APK"

    # 3. Switch Appearance -> Dark in Settings -> General, and inspect Notifications on old
    print("=== Step 3: Switch setting (Appearance -> Dark) in old ===", flush=True)
    open_settings_general()
    dark_node = wait_for_dark_selected()
    tap_node(dark_node, "Dark theme")
    time.sleep(1.5)
    root = dump_ui()
    save_ui_dump("04-old-settings-dark.xml", root)
    old_dark_shot = screenshot("04-old-settings-dark.png")
    old_dark_luma = round(png_avg_luma(old_dark_shot), 1)
    print(f"[ui] old after switching to Dark luminance={old_dark_luma} (expected dark < 110)", flush=True)
    assert old_dark_luma < 110.0, f"Dark theme did not activate in old! luma={old_dark_luma}"
    summary["old_dark_luma"] = old_dark_luma
    summary["old_dark_checked"] = True

    # Also check Notifications on old (baseline: androidUpdateRequired)
    print("=== Step 3b: Check Notifications screen on old ===", flush=True)
    navigate_to_settings_tab("Notifications")
    time.sleep(1.5)
    root = dump_ui()
    save_ui_dump("05-old-notifications.xml", root)
    screenshot("05-old-notifications.png")
    old_notif_update_prompt = find_node(root, text_contains="Update the Avibe Android app") is not None
    print(f"[ui] old notifications update prompt visible: {old_notif_update_prompt}", flush=True)
    summary["old_notifications_update_prompt"] = old_notif_update_prompt

    old_prefs_account = read_shared_pref("mobile_account.xml")
    print(f"[prefs] old mobile_account.xml:\n{old_prefs_account}", flush=True)

    if NEW_APK is None:
        assert_app_healthy()
        summary["upgrade_tried"] = False
        (ARTIFACTS / "walk-summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
        print("=== OLD HALF PASSED; NO UPGRADE TRIED (no signed new given) ===", flush=True)
        return

    # 4. In-place upgrade to new
    print(f"=== Step 4: In-place upgrade to NEW APK {NEW_APK} ===", flush=True)
    adb("shell", "am", "force-stop", PACKAGE)
    adb("install", "-r", str(NEW_APK), timeout=240)
    new_pkg = dumpsys_pkg()
    print(f"[pkg] installed new: {new_pkg}", flush=True)
    assert new_pkg.get("versionCode") == NEW[1], f"Expected new {NEW}, got {new_pkg}"
    assert new_pkg.get("versionName") == NEW[0], f"Expected new {NEW}, got {new_pkg}"
    assert new_pkg.get("firstInstallTime") == old_pkg.get("firstInstallTime"), (
        f"firstInstallTime changed ({old_pkg.get('firstInstallTime')} -> {new_pkg.get('firstInstallTime')}); not an in-place upgrade"
    )
    summary["new_package"] = new_pkg

    st_pre_relaunch = fixture_state()["stats"]
    pre_instance_reads = st_pre_relaunch["authenticatedInstanceReads"]
    pre_signins = st_pre_relaunch["passwordSignIns"]

    # 5. Relaunch upgraded new — must open directly signed in AND still Dark!
    print("=== Step 5: Cold launch new and verify still signed in ===", flush=True)
    adb("shell", "am", "start", "-W", "-n", ACTIVITY)
    # Wait for Workbench (should reopen Personal workstation without sign-in screen)
    wait_for_node("Upgraded Workbench loaded", timeout=90, text_contains="Personal workstation, current instance")
    time.sleep(3.0)
    root = dump_ui()
    save_ui_dump("06-new-reopened.xml", root)
    new_reopened_shot = screenshot("06-new-reopened.png")
    new_reopened_luma = round(png_avg_luma(new_reopened_shot), 1)
    print(f"[ui] new reopened Workbench luminance={new_reopened_luma} (expected dark < 110)", flush=True)
    assert find_node(root, text_contains="Continue with email") is None, "Unexpectedly dropped back to sign-in screen!"
    st_after_relaunch = fixture_state()["stats"]
    print(f"[server] after new relaunch: {st_after_relaunch}", flush=True)
    assert st_after_relaunch["passwordSignIns"] == pre_signins, "Password sign-in ran again after upgrade!"
    assert st_after_relaunch["authenticatedInstanceReads"] > pre_instance_reads, "Expected new authenticated /api/session after upgrade!"
    if COMPAT:
        assert_compat_process()
        assert find_node(root, text_contains="Switch instance") is not None, "new header has no switcher"
        summary["compat_header_switcher"] = True
    summary["reopened_signed_in"] = True
    summary["new_reopened_luma"] = new_reopened_luma

    # 6. Verify switched setting (Dark theme) STILL stands!
    print("=== Step 6: Verify Appearance -> Dark still stands in new ===", flush=True)
    open_settings_general()
    wait_for_dark_selected()
    root = dump_ui()
    save_ui_dump("07-new-settings-dark.xml", root)
    new_dark_shot = screenshot("07-new-settings-dark.png")
    new_dark_luma = round(png_avg_luma(new_dark_shot), 1)
    print(f"[ui] new Settings -> General luminance={new_dark_luma} (expected dark < 110)", flush=True)
    assert new_reopened_luma < 110.0 and new_dark_luma < 110.0, (
        f"Dark theme did NOT persist across upgrade! reopened={new_reopened_luma}, settings={new_dark_luma}"
    )
    summary["new_dark_luma"] = new_dark_luma
    summary["dark_persisted_after_upgrade"] = True

    # 7. Verify Notifications can be switched on, tested, disabled, and re-enabled!
    print("=== Step 7: Switch Android notifications in new ===", flush=True)
    navigate_to_settings_tab("Notifications")
    if int(adb("shell", "getprop", "ro.build.version.sdk").stdout.strip()) < 33:
        # Before Android 13 no permission is asked and the App's switch starts on.
        wait_for_node("Notifications on from the start", timeout=30, text_contains="Notifications on")
        screenshot("08-new-notif-initial.png")
    else:
        _, enable_btn = wait_for_node("Enable notifications", timeout=30, text_contains="Enable notifications")
        screenshot("08-new-notif-initial.png")
        tap_node(enable_btn, "Enable notifications")

    # Android 13+ (API 33+) shows a runtime POST_NOTIFICATIONS dialog; API <= 32 enables immediately
    deadline = time.monotonic() + 30.0
    granted_dialog = False
    while time.monotonic() < deadline:
        root = dump_ui()
        allow_btn = find_node(root, text="Allow")
        if allow_btn is not None:
            screenshot("09-new-notif-permission-dialog.png")
            tap_node(allow_btn, "Allow notifications permission")
            granted_dialog = True
            break
        if find_node(root, text_contains="Notifications on") is not None:
            break
        time.sleep(1.0)
    summary["runtime_permission_dialog_shown"] = granted_dialog

    wait_for_node("Notifications on", timeout=30, text_contains="Notifications on")
    root = dump_ui()
    save_ui_dump("10-new-notif-enabled.xml", root)
    screenshot("10-new-notif-enabled.png")
    assert find_node(root, text="Disable") is not None, "Disable button missing after enabling notifications"
    assert find_node(root, text="Test") is not None, "Test button missing after enabling notifications"

    # Tap Test notification: id 2 (TEST_NOTIFICATION_ID) must be absent before and up after
    test_key = f"|{PACKAGE}|2|"
    before = posted_notifications()
    assert not any(test_key in key for key in before), f"Test notification already up before the tap: {before}"
    test_btn = find_node(root, text="Test")
    assert test_btn is not None
    tap_node(test_btn, "Test notification")
    deadline = time.monotonic() + 15.0
    after = posted_notifications()
    while not any(test_key in key for key in after) and time.monotonic() < deadline:
        time.sleep(1.0)
        after = posted_notifications()
    print(f"[notif] before tap: {before}; after tap: {after}", flush=True)
    assert any(test_key in key for key in after), f"Test notification was not posted: {after}"
    adb("shell", "cmd", "statusbar", "expand-notifications")
    time.sleep(1.5)
    screenshot("10b-new-test-notification.png")
    adb("shell", "cmd", "statusbar", "collapse")
    time.sleep(1.5)
    summary["test_notification_posted"] = True

    # Tap Disable -> must persist local_notifications_enabled=false and show Enable notifications
    root = dump_ui()
    disable_btn = find_node(root, text="Disable")
    assert disable_btn is not None
    tap_node(disable_btn, "Disable notifications")
    wait_for_node("Enable notifications after disable", timeout=20, text_contains="Enable notifications")
    screenshot("11-new-notif-disabled.png")
    prefs_disabled = read_shared_pref("instances.xml")
    print(f"[prefs] instances.xml after disable:\n{prefs_disabled}", flush=True)
    assert 'name="local_notifications_enabled" value="false"' in prefs_disabled, (
        f"Expected local_notifications_enabled=false in instances.xml, got: {prefs_disabled}"
    )

    # Re-enable -> must persist local_notifications_enabled=true and show Notifications on
    _, reenable_btn = wait_for_node("Enable notifications again", timeout=20, text_contains="Enable notifications")
    tap_node(reenable_btn, "Re-enable notifications")
    wait_for_node("Notifications on again", timeout=20, text_contains="Notifications on")
    screenshot("12-new-notif-reenabled.png")
    prefs_reenabled = read_shared_pref("instances.xml")
    print(f"[prefs] instances.xml after re-enable:\n{prefs_reenabled}", flush=True)
    assert 'name="local_notifications_enabled" value="true"' in prefs_reenabled, (
        f"Expected local_notifications_enabled=true in instances.xml, got: {prefs_reenabled}"
    )
    summary["notifications_toggled_on_off_on"] = True

    # 8. Verify instance list is present!
    print("=== Step 8: Open instance list in new ===", flush=True)
    # From Settings -> Notifications: tap All settings -> Back to Workbench -> Switch instance
    for _ in range(6):
        root = dump_ui()
        switcher = (
            find_node(root, text_contains="Switch instance")
            or find_node(root, desc_contains="Switch instance")
            or find_node(root, text_contains="Account and Avibes")
            or find_node(root, desc_contains="Account and Avibes")
        )
        if switcher is not None:
            tap_node(switcher, "open instance switcher/account")
            time.sleep(2.0)
            break
        back_to_wb = find_node(root, text="Back to Workbench") or find_node(root, desc="Back to Workbench")
        if back_to_wb is not None:
            tap_node(back_to_wb, "Back to Workbench")
            time.sleep(1.5)
            continue
        all_settings = find_node(root, desc="All settings") or find_node(root, text_contains="All settings")
        if all_settings is not None:
            tap_node(all_settings, "All settings")
            time.sleep(1.5)
            continue
        adb("shell", "input", "keyevent", "KEYCODE_BACK")
        time.sleep(1.5)

    root = dump_ui()
    if find_node(root, text_contains="Shared workspace") is None:
        switch_btn = find_node(root, text_contains="Switch instance")
        if switch_btn is not None:
            tap_node(switch_btn, "Switch instance")
            time.sleep(2.0)
            root = dump_ui()

    wait_for_node("Instance list Shared workspace", timeout=30, text_contains="Shared workspace")
    root = dump_ui()
    save_ui_dump("13-new-instance-list.xml", root)
    screenshot("13-new-instance-list.png")
    assert find_node(root, text_contains="Personal workstation") is not None, "Personal workstation missing from instance list"
    assert find_node(root, text_contains="Shared workspace") is not None, "Shared workspace missing from instance list"
    assert find_node(root, text_contains="Offline workstation") is not None, "Offline workstation missing from instance list"
    version_shown = find_node(root, text_contains="3.3.0") is not None
    print(f"[ui] instance list verified (version 3.3.0 shown={version_shown})", flush=True)
    summary["instance_list_verified"] = True
    summary["instance_version_shown"] = version_shown

    assert_app_healthy()
    summary["no_crash_or_anr"] = True
    final_state = fixture_state()
    summary["server_stats"] = final_state["stats"]
    (ARTIFACTS / "walk-summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    print("=== WALK PASSED ===", flush=True)
    print(json.dumps(summary, indent=2), flush=True)


if __name__ == "__main__":
    main()
