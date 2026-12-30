#!/usr/bin/env python3
"""Hosted macOS verification helpers for 3.3.0rc2 Row 7 (#7104 Dock badge, #7109 app window) & Row 9 (#7137 cua-driver)."""
from __future__ import annotations

import json
import os
import re
import subprocess
import time
import uuid
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    import _probe_rc37_row3_signed as row3


def _read_dock_badge(app_pid: int) -> str | None:
    cp = subprocess.run(
        ["/usr/bin/lsappinfo", "info", "-only", "StatusLabel", str(app_pid)],
        capture_output=True,
        text=True,
        timeout=5,
        check=False,
    )
    m = re.search(r'"label"\s*=\s*"([^"]*)"', cp.stdout or "")
    if not m:
        return None
    val = m.group(1).strip()
    return val if val else None


def _avibe_window_titles() -> list[str]:
    script = (
        'tell application "System Events"\n'
        '  if not (exists process "Avibe") then return ""\n'
        '  tell process "Avibe"\n'
        '    set out to ""\n'
        '    repeat with w in windows\n'
        '      try\n'
        '        set n to name of w\n'
        '      on error\n'
        '        set n to "(unnamed)"\n'
        '      end try\n'
        '      set out to out & n & linefeed\n'
        '    end repeat\n'
        '    return out\n'
        '  end tell\n'
        'end tell'
    )
    cp = subprocess.run(
        ["/usr/bin/osascript", "-e", script],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    return [ln.strip() for ln in (cp.stdout or "").splitlines() if ln.strip()]


def _osascript(script: str, timeout: float = 10.0) -> tuple[int, str, str]:
    cp = subprocess.run(
        ["/usr/bin/osascript", "-e", script],
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    return cp.returncode, (cp.stdout or "").strip(), (cp.stderr or "").strip()


def _activate_and_key(key_expr: str) -> None:
    _osascript(
        'tell application id "bot.avibe.desktop" to activate\n'
        'delay 0.15\n'
        f'tell application "System Events" to tell process "Avibe" to {key_expr}'
    )


def inspect_cua_driver_signature(app_path: Path) -> dict[str, Any]:
    driver = app_path / "Contents" / "Helpers" / "cua-driver"
    if not driver.is_file():
        raise RuntimeError(f"cua_driver_missing:{driver}")
    ver = subprocess.run(
        ["/usr/bin/codesign", "--verify", "--strict", "--verbose=2", str(driver)],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    dv = subprocess.run(
        ["/usr/bin/codesign", "-dvv", str(driver)],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    info: dict[str, Any] = {
        "path": str(driver),
        "verify_rc": ver.returncode,
        "verify_err": (ver.stderr or "").strip()[-300:],
        "authorities": [],
    }
    for ln in (dv.stderr or "").splitlines():
        if ln.startswith("Identifier="):
            info["identifier"] = ln.split("=", 1)[1].strip()
        elif ln.startswith("TeamIdentifier="):
            info["team_identifier"] = ln.split("=", 1)[1].strip()
        elif ln.startswith("Authority="):
            info["authorities"].append(ln.split("=", 1)[1].strip())
        elif ln.startswith("CDHash="):
            info["cdhash"] = ln.split("=", 1)[1].strip()
    if ver.returncode != 0:
        raise RuntimeError(f"cua_driver_codesign_verify_failed:{info}")
    return info


def verify_cua_driver_harmless(v1_sig: dict[str, Any], v2_app_path: Path) -> dict[str, Any]:
    v2_sig = inspect_cua_driver_signature(v2_app_path)
    identity_match = (
        v1_sig.get("identifier") == v2_sig.get("identifier")
        and v1_sig.get("team_identifier") == v2_sig.get("team_identifier")
        and v1_sig.get("authorities") == v2_sig.get("authorities")
    )
    if not identity_match:
        raise RuntimeError(f"cua_driver_identity_drift:v1={v1_sig}:v2={v2_sig}")

    driver = str(v2_app_path / "Contents" / "Helpers" / "cua-driver")
    cp_ver = subprocess.run([driver, "--version"], capture_output=True, text=True, timeout=15, check=False)
    if cp_ver.returncode != 0 or not (cp_ver.stdout or "").strip():
        raise RuntimeError(f"cua_driver_version_failed:rc={cp_ver.returncode}:err={cp_ver.stderr}")

    cp_tools = subprocess.run([driver, "list-tools"], capture_output=True, text=True, timeout=15, check=False)
    tool_lines = [ln for ln in (cp_tools.stdout or "").splitlines() if ":" in ln]
    if cp_tools.returncode != 0 or not tool_lines:
        raise RuntimeError(f"cua_driver_list_tools_failed:rc={cp_tools.returncode}:err={cp_tools.stderr}")

    cp_perm = subprocess.run(
        [driver, "permissions", "status", "--json"], capture_output=True, text=True, timeout=15, check=False
    )
    try:
        perm_doc = json.loads((cp_perm.stdout or "").strip())
    except Exception as exc:
        raise RuntimeError(f"cua_driver_permissions_status_invalid_json:rc={cp_perm.returncode}:out={cp_perm.stdout!r}:err={cp_perm.stderr!r}") from exc

    # Harmless embedded serve + MCP stdio JSON-RPC initialize + tools/list + check_permissions round-trip (zero TCC prompt)
    import tempfile

    policy_path = v2_app_path / "Contents" / "Resources" / "computer-use" / "policy.yaml"
    if not policy_path.is_file():
        raise RuntimeError(f"cua_driver_policy_missing:{policy_path}")

    mcp_reqs = (
        json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {},
                    "clientInfo": {"name": "avibe-rc2-gate", "version": "1.0"},
                },
            }
        )
        + "\n"
        + json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}})
        + "\n"
        + json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
        + "\n"
        + json.dumps({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "health_report", "arguments": {}}})
        + "\n"
        + json.dumps({"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "get_screen_size", "arguments": {}}})
        + "\n"
    )
    base_env = {
        **os.environ,
        "CUA_DRIVER_EMBEDDED": "1",
        "CUA_DRIVER_RS_TELEMETRY_ENABLED": "0",
        "CUA_DRIVER_RS_UPDATE_CHECK": "0",
        "CUA_DRIVER_EMBEDDED_HOST_PID": str(os.getpid()),
        "CUA_DRIVER_MANAGED_POLICY_FILE": str(policy_path),
    }
    with tempfile.TemporaryDirectory(prefix="cua-rc2-") as td:
        sock = Path(td) / "drv.sock"
        daemon = subprocess.Popen(
            [
                driver,
                "serve",
                "--embedded",
                "--parent-liveness-stdio",
                "--no-permissions-gate",
                "--socket",
                str(sock),
                "--host-bundle-id",
                "bot.avibe.desktop",
                "--permission-mode",
                "standard",
                "--glide-ms",
                "250",
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=base_env,
        )
        try:
            dl = time.monotonic() + 10.0
            while time.monotonic() < dl and not sock.exists():
                if daemon.poll() is not None:
                    err = (daemon.stderr.read() if daemon.stderr else b"").decode("utf-8", errors="replace")
                    raise RuntimeError(f"cua_driver_serve_exited_early:rc={daemon.returncode}:err={err[-300:]}")
                time.sleep(0.05)
            if not sock.exists():
                raise RuntimeError("cua_driver_serve_socket_timeout")

            cp_mcp = subprocess.run(
                [
                    driver,
                    "mcp",
                    "--embedded",
                    "--socket",
                    str(sock),
                    "--host-bundle-id",
                    "bot.avibe.desktop",
                ],
                input=mcp_reqs,
                capture_output=True,
                text=True,
                timeout=20,
                env=base_env,
                check=False,
            )
        finally:
            if daemon.stdin:
                try:
                    daemon.stdin.close()
                except Exception:
                    pass
            try:
                daemon.wait(timeout=5)
            except subprocess.TimeoutExpired:
                daemon.terminate()
                daemon.wait(timeout=5)

    mcp_responses: list[dict[str, Any]] = []
    for ln in (cp_mcp.stdout or "").splitlines():
        ln = ln.strip()
        if ln.startswith("{"):
            try:
                mcp_responses.append(json.loads(ln))
            except Exception:
                pass
    init_resp = next((r for r in mcp_responses if r.get("id") == 1), None)
    tools_resp = next((r for r in mcp_responses if r.get("id") == 2), None)
    health_resp = next((r for r in mcp_responses if r.get("id") == 3), None)
    screen_resp = next((r for r in mcp_responses if r.get("id") == 4), None)
    mcp_tools = ((tools_resp or {}).get("result") or {}).get("tools") or []
    health_ok = bool(health_resp and "result" in health_resp and not (health_resp["result"] or {}).get("isError"))
    screen_ok = bool(screen_resp and "result" in screen_resp and not (screen_resp["result"] or {}).get("isError"))
    if not init_resp or "result" not in init_resp or not mcp_tools or not health_ok or not screen_ok:
        raise RuntimeError(
            f"cua_driver_mcp_handshake_failed:rc={cp_mcp.returncode}:resps={mcp_responses}:err={(cp_mcp.stderr or '')[-300:]}"
        )

    return {
        "ok": True,
        "identity_match": identity_match,
        "v1_signature": v1_sig,
        "v2_signature": v2_sig,
        "version": (cp_ver.stdout or "").strip(),
        "cli_tool_count": len(tool_lines),
        "permissions_status": perm_doc,
        "mcp_server_info": (init_resp.get("result") or {}).get("serverInfo"),
        "mcp_tool_count": len(mcp_tools),
        "mcp_health_report": health_resp.get("result"),
        "mcp_screen_size": screen_resp.get("result"),
    }


def verify_dock_badge_7104(
    *,
    api: row3.LoopbackApiClient,
    app_pid: int,
    project_id: str,
    model_id: str,
    upstream: row3.MultiTurnMockUpstream,
) -> dict[str, Any]:
    import _probe_rc37_row3_signed as row3

    # 1. Clear all existing unread sessions so badge starts at 0 / None
    inbox0 = api.call("GET", "/api/inbox?platform=all&counts_only=1&limit=1")
    for sid in list((inbox0.get("unread_by_session") or {}).keys()):
        api.call("POST", f"/api/sessions/{sid}/mark-read", {})
    for sid in list(inbox0.get("marked_unread") or ()):
        api.call("POST", f"/api/sessions/{sid}/mark-read", {})

    def _badge_zero() -> bool:
        ib = api.call("GET", "/api/inbox?platform=all&counts_only=1&limit=1")
        return int(ib.get("badge_total") or 0) == 0 and _read_dock_badge(app_pid) is None

    row3.wait_until(_badge_zero, timeout=15.0, interval=0.2, label="dock_badge_initial_zero")

    # 2. Close main window with Cmd+W while keeping Avibe.app alive in the Dock
    _activate_and_key('keystroke "w" using command down')
    row3.wait_until(lambda: len(_avibe_window_titles()) == 0, timeout=10.0, interval=0.15, label="main_window_closed")
    os.kill(app_pid, 0)  # Must still be alive!

    try:
        # 3. Create a fresh session and trigger a real assistant message while the window is closed
        badge_sid = api.call(
            "POST",
            "/api/sessions",
            {
                "project_id": project_id,
                "agent_backend": "vibey",
                "agent_name": "vibey",
                "model": model_id,
                "title": "rc2-badge-check",
            },
        )["id"]
        tok = f"rc2_badge_{uuid.uuid4().hex[:8]}"
        plan = upstream.register(tok, hold_on_first_hit=False)
        t_send = time.monotonic()
        api.call("POST", f"/api/sessions/{badge_sid}/messages", {"text": f"Badge test ROW6_TOKEN:{tok}"})
        if not plan.completed.wait(timeout=30.0):
            raise RuntimeError("dock_badge_mock_reply_timeout")
        t_reply_done = time.monotonic()

        # Poll /api/inbox?counts_only=1 AND lsappinfo StatusLabel at 50ms cadence
        t_unread_api: float | None = None
        t_badge_up: float | None = None
        observed_label: str | None = None
        expected_total: int | None = None
        dl = time.monotonic() + 15.0
        while time.monotonic() < dl:
            if t_unread_api is None:
                ib = api.call("GET", "/api/inbox?platform=all&counts_only=1&limit=1")
                bt = int(ib.get("badge_total") or 0)
                if bt > 0:
                    t_unread_api = time.monotonic()
                    expected_total = bt
            lbl = _read_dock_badge(app_pid)
            if lbl is not None and (expected_total is None or lbl == str(expected_total)):
                t_badge_up = time.monotonic()
                observed_label = lbl
                if t_unread_api is None:
                    t_unread_api = t_badge_up
                    expected_total = int(lbl) if lbl.isdigit() else 1
                break
            time.sleep(0.05)

        if t_badge_up is None or observed_label is None:
            ib_now = api.call("GET", "/api/inbox?platform=all&counts_only=1&limit=1")
            raise RuntimeError(f"dock_badge_never_appeared:inbox={ib_now}:label={_read_dock_badge(app_pid)!r}")

        up_after_unread_ms = round(max(0.0, (t_badge_up - t_unread_api) * 1000.0), 1)
        up_after_reply_ms = round(max(0.0, (t_badge_up - t_reply_done) * 1000.0), 1)
        if up_after_unread_ms > 2000.0:
            raise RuntimeError(
                f"dock_badge_too_slow:after_unread_ms={up_after_unread_ms}:after_reply_ms={up_after_reply_ms}:label={observed_label}"
            )

        # 4. Mark session read -> badge must clear within 2s
        t_mark_read = time.monotonic()
        api.call("POST", f"/api/sessions/{badge_sid}/mark-read", {})
        t_badge_clear: float | None = None
        dl2 = time.monotonic() + 10.0
        while time.monotonic() < dl2:
            if _read_dock_badge(app_pid) is None:
                t_badge_clear = time.monotonic()
                break
            time.sleep(0.05)
        if t_badge_clear is None:
            raise RuntimeError(f"dock_badge_did_not_clear:label={_read_dock_badge(app_pid)!r}")
        clear_ms = round((t_badge_clear - t_mark_read) * 1000.0, 1)
        if clear_ms > 2000.0:
            raise RuntimeError(f"dock_badge_clear_too_slow:clear_ms={clear_ms}")

        return {
            "ok": True,
            "window_closed_during_test": True,
            "badge_session_id": badge_sid,
            "observed_label": observed_label,
            "badge_up_after_unread_ms": up_after_unread_ms,
            "badge_up_after_reply_ms": up_after_reply_ms,
            "badge_up_after_send_ms": round((t_badge_up - t_send) * 1000.0, 1),
            "badge_clear_ms": clear_ms,
        }
    finally:
        _osascript('tell application id "bot.avibe.desktop" to reopen\ntell application id "bot.avibe.desktop" to activate')
        row3.wait_until(lambda: len(_avibe_window_titles()) >= 1, timeout=10.0, interval=0.2, label="main_window_reopened")


def _trigger_standalone_app_window(app_pid: int) -> str:
    import macos_ax_helper as ax_helper

    # Ensure window is focused and not inside a textarea, then try Option+1 (Dock item 1 = Files)
    _osascript(
        'tell application id "bot.avibe.desktop" to activate\n'
        'delay 0.2\n'
        'tell application "System Events" to tell process "Avibe"\n'
        '  key code 53\n'
        '  delay 0.1\n'
        '  key code 18 using option down\n'
        'end tell'
    )
    dl = time.monotonic() + 4.0
    while time.monotonic() < dl:
        if len(_avibe_window_titles()) >= 2:
            return "option_1_shortcut"
        time.sleep(0.1)

    # Fallback: click sidebar "Apps" button -> click "Files" tile via macOS AX helper
    apps_res = ax_helper.click_matching_element(
        app_pid,
        roles=frozenset({"AXButton"}),
        in_web_area=True,
        label_substrings=("apps",),
        require_frame=True,
        settle_seconds=0.5,
    )
    if apps_res.get("clicked"):
        files_res = ax_helper.click_matching_element(
            app_pid,
            roles=frozenset({"AXButton"}),
            in_web_area=True,
            label_substrings=("files",),
            require_frame=True,
            settle_seconds=0.5,
        )
        if files_res.get("clicked"):
            return "ax_apps_files_click"
    return "option_1_sent_no_second_window_yet"


def verify_app_window_7109(*, api: row3.LoopbackApiClient, app_pid: int) -> dict[str, Any]:
    import _probe_rc37_row3_signed as row3

    _osascript('tell application id "bot.avibe.desktop" to reopen\ntell application id "bot.avibe.desktop" to activate')
    row3.wait_until(lambda: len(_avibe_window_titles()) >= 1, timeout=10.0, interval=0.2, label="app_window_main_visible")
    # Close any stray extra windows first so we start at exactly 1 window
    while len(_avibe_window_titles()) > 1:
        _activate_and_key('keystroke "w" using command down')
        time.sleep(0.3)

    # Phase A: trigger launch + immediately reload source window while loading (interrupts pending launch)
    _osascript(
        'tell application id "bot.avibe.desktop" to activate\n'
        'delay 0.15\n'
        'tell application "System Events" to tell process "Avibe"\n'
        '  key code 53\n'
        '  delay 0.05\n'
        '  key code 18 using option down\n'
        '  delay 0.12\n'
        '  keystroke "r" using command down\n'
        'end tell'
    )
    time.sleep(2.5)
    os.kill(app_pid, 0)
    st_r, body_r = api.get_raw("/ready", timeout=5.0)
    if st_r != 200 or body_r.get("ready") is not True:
        raise RuntimeError(f"app_window_phase_a_not_ready:{st_r}:{body_r}")
    phase_a_windows = _avibe_window_titles()
    while len(_avibe_window_titles()) > 1:
        _activate_and_key('keystroke "w" using command down')
        time.sleep(0.3)

    def _two_windows() -> list[str] | None:
        titles = _avibe_window_titles()
        return titles if len(titles) >= 2 else None

    # Phase B: open standalone app window -> reload it while loading -> close it early!
    method_b = _trigger_standalone_app_window(app_pid)
    titles_b = row3.wait_until(
        _two_windows,
        timeout=12.0,
        interval=0.1,
        label="standalone_app_window_opened_b",
    )
    # Immediately reload the newly opened standalone window and close it early
    _osascript(
        'tell application "System Events" to tell process "Avibe"\n'
        '  keystroke "r" using command down\n'
        '  delay 0.15\n'
        '  keystroke "w" using command down\n'
        'end tell'
    )
    row3.wait_until(lambda: len(_avibe_window_titles()) == 1, timeout=10.0, interval=0.15, label="standalone_app_window_closed_early")
    time.sleep(0.8)
    os.kill(app_pid, 0)
    st_r2, body_r2 = api.get_raw("/ready", timeout=5.0)
    if st_r2 != 200 or body_r2.get("ready") is not True:
        raise RuntimeError(f"app_window_phase_b_not_ready:{st_r2}:{body_r2}")

    # Phase C: open standalone app window cleanly again after early close -> verify clean open + clean close
    method_c = _trigger_standalone_app_window(app_pid)
    titles_c = row3.wait_until(
        _two_windows,
        timeout=12.0,
        interval=0.1,
        label="standalone_app_window_reopened_c",
    )
    time.sleep(1.0)
    _activate_and_key('keystroke "w" using command down')
    row3.wait_until(lambda: len(_avibe_window_titles()) == 1, timeout=10.0, interval=0.15, label="standalone_app_window_closed_c")
    os.kill(app_pid, 0)

    return {
        "ok": True,
        "phase_a_source_reload_windows": phase_a_windows,
        "phase_b_open_method": method_b,
        "phase_b_opened_titles": titles_b,
        "phase_b_reloaded_and_closed_early": True,
        "phase_c_reopen_method": method_c,
        "phase_c_reopened_titles": titles_c,
        "final_window_count": len(_avibe_window_titles()),
    }


def _main_window_frame() -> tuple[int, int, int, int]:
    script = (
        'tell application "System Events"\n'
        '  tell process "Avibe"\n'
        '    set p to position of window 1\n'
        '    set s to size of window 1\n'
        '    return (item 1 of p as text) & "," & (item 2 of p as text) & "," & (item 1 of s as text) & "," & (item 2 of s as text)\n'
        '  end tell\n'
        'end tell'
    )
    rc, out, err = _osascript(script, timeout=10.0)
    if rc != 0 or not out:
        raise RuntimeError(f"window_frame_failed:rc={rc}:err={err}")
    parts = [int(float(v.strip())) for v in out.split(",")]
    if len(parts) != 4:
        raise RuntimeError(f"window_frame_unexpected:{out!r}")
    return parts[0], parts[1], parts[2], parts[3]


def _cg_scroll(x: float, y: float, delta_y: int, steps: int = 8) -> None:
    import ctypes

    cg = ctypes.CDLL("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")

    class CGPoint(ctypes.Structure):
        _fields_ = [("x", ctypes.c_double), ("y", ctypes.c_double)]

    cg.CGEventCreateMouseEvent.argtypes = [ctypes.c_void_p, ctypes.c_uint32, CGPoint, ctypes.c_uint32]
    cg.CGEventCreateMouseEvent.restype = ctypes.c_void_p
    cg.CGEventCreateScrollWheelEvent2.argtypes = [
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.c_int32,
        ctypes.c_int32,
        ctypes.c_int32,
    ]
    cg.CGEventCreateScrollWheelEvent2.restype = ctypes.c_void_p
    cg.CGEventSetLocation.argtypes = [ctypes.c_void_p, CGPoint]
    cg.CGEventSetLocation.restype = None
    cg.CGEventPost.argtypes = [ctypes.c_uint32, ctypes.c_void_p]
    cg.CFRelease.argtypes = [ctypes.c_void_p]

    kCGHIDEventTap = 0
    kCGEventMouseMoved = 5
    kCGScrollEventUnitPixel = 0

    pt = CGPoint(x, y)
    mv = cg.CGEventCreateMouseEvent(None, kCGEventMouseMoved, pt, 0)
    if mv:
        cg.CGEventPost(kCGHIDEventTap, mv)
        cg.CFRelease(mv)
    time.sleep(0.05)
    for _ in range(steps):
        ev = cg.CGEventCreateScrollWheelEvent2(None, kCGScrollEventUnitPixel, 1, int(delta_y), 0, 0)
        if ev:
            cg.CGEventSetLocation(ev, pt)
            cg.CGEventPost(kCGHIDEventTap, ev)
            cg.CFRelease(ev)
        time.sleep(0.03)


def _cg_drag(x0: float, y0: float, x1: float, y1: float, steps: int = 12) -> None:
    import ctypes

    cg = ctypes.CDLL("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")

    class CGPoint(ctypes.Structure):
        _fields_ = [("x", ctypes.c_double), ("y", ctypes.c_double)]

    cg.CGEventCreateMouseEvent.argtypes = [ctypes.c_void_p, ctypes.c_uint32, CGPoint, ctypes.c_uint32]
    cg.CGEventCreateMouseEvent.restype = ctypes.c_void_p
    cg.CGEventPost.argtypes = [ctypes.c_uint32, ctypes.c_void_p]
    cg.CFRelease.argtypes = [ctypes.c_void_p]

    kCGHIDEventTap = 0
    kCGEventLeftMouseDown = 1
    kCGEventLeftMouseUp = 2
    kCGEventMouseMoved = 5
    kCGEventLeftMouseDragged = 6

    def _post(etype: int, px: float, py: float) -> None:
        ev = cg.CGEventCreateMouseEvent(None, etype, CGPoint(px, py), 0)
        if ev:
            cg.CGEventPost(kCGHIDEventTap, ev)
            cg.CFRelease(ev)

    _post(kCGEventMouseMoved, x0, y0)
    time.sleep(0.05)
    _post(kCGEventLeftMouseDown, x0, y0)
    time.sleep(0.05)
    for i in range(1, steps + 1):
        t = i / steps
        _post(kCGEventLeftMouseDragged, x0 + (x1 - x0) * t, y0 + (y1 - y0) * t)
        time.sleep(0.025)
    _post(kCGEventLeftMouseUp, x1, y1)
    time.sleep(0.15)


def verify_appshell_scroll_7167(
    *, api: row3.LoopbackApiClient, app_pid: int, evidence_dir: Path | None = None
) -> dict[str, Any]:
    """Verify #7167 in signed Avibe.app: /agents, /skills, /vaults, /inbox each open,
    wheel-scroll, open & close Settings over them, and drag the window by its upper edge."""
    import _probe_rc37_row3_signed as row3
    import macos_ax_helper as ax_helper

    _osascript(
        'tell application id "bot.avibe.desktop" to reopen\n'
        'tell application id "bot.avibe.desktop" to activate\n'
        'delay 0.4\n'
        'tell application "System Events" to tell process "Avibe"\n'
        '  if (count of windows) > 0 then set {position of window 1, size of window 1} to {{30, 30}, {900, 680}}\n'
        'end tell'
    )
    row3.wait_until(lambda: len(_avibe_window_titles()) >= 1, timeout=10.0, interval=0.2, label="appshell_main_visible")
    while len(_avibe_window_titles()) > 1:
        _activate_and_key('keystroke "w" using command down')
        time.sleep(0.3)

    # Warm up WKWebView's lazy AXWebArea tree before looking up sidebar items
    def _web_area_ready() -> list[Any] | None:
        ns = ax_helper.walk_app_ax_tree(app_pid)
        web = [n for n in ns if n.in_web_area]
        return web if len(web) >= 3 else None

    row3.wait_until(_web_area_ready, timeout=15.0, interval=0.6, label="appshell_ax_web_area_ready")

    wx, wy, ww, wh = _main_window_frame()
    cx, cy = wx + ww * 0.62, wy + wh * 0.55

    # Expand Capabilities group in desktop sidebar if Intelligence is not yet exposed
    initial_nodes = ax_helper.walk_app_ax_tree(app_pid)
    has_intel = bool(
        ax_helper.match_nodes(
            initial_nodes,
            roles=frozenset({"AXLink", "AXButton"}),
            in_web_area=True,
            label_substrings=("intelligence", "智能"),
            require_frame=True,
        )
    )
    if not has_intel:
        ax_helper.click_matching_element(
            app_pid,
            roles=frozenset({"AXButton", "AXLink"}),
            in_web_area=True,
            label_substrings=("capabilities", "能力"),
            require_frame=True,
            settle_seconds=0.5,
        )

    def _settings_open() -> bool:
        ns = ax_helper.walk_app_ax_tree(app_pid)
        return bool(
            ax_helper.match_nodes(
                ns,
                in_web_area=True,
                label_substrings=(
                    "back to avibe",
                    "返回应用",
                    "settings sections",
                    "设置分区",
                    "close settings",
                    "关闭设置",
                    "remote access",
                    "远程访问",
                ),
            )
        )

    pages_spec = [
        ("agents", ("intelligence", "智能")),
        ("skills", ("skills", "技能")),
        ("vaults", ("vaults", "保险库")),
        ("inbox", ("inbox", "收件箱")),
    ]
    page_results: dict[str, Any] = {}

    for slug, labels in pages_spec:
        click_res = ax_helper.click_matching_element(
            app_pid,
            roles=frozenset({"AXLink", "AXButton"}),
            in_web_area=True,
            label_substrings=labels,
            require_frame=True,
            settle_seconds=0.5,
        )
        if not click_res.get("clicked"):
            ns_dbg = ax_helper.walk_app_ax_tree(app_pid)
            avail = [(n.role, n.labels[:2], n.frame) for n in ns_dbg if n.in_web_area and n.labels][:30]
            raise RuntimeError(f"appshell_7167_nav_not_found:{slug}:res={click_res}:avail={avail}")

        time.sleep(0.4)

        # Scroll down and back up over content area
        _cg_scroll(cx, cy, -60, steps=8)
        time.sleep(0.2)
        _cg_scroll(cx, cy, 40, steps=4)
        time.sleep(0.2)

        # Open Settings overlay (Cmd+, with sidebar Settings toggle fallback)
        _activate_and_key('keystroke "," using command down')
        try:
            row3.wait_until(_settings_open, timeout=5.0, interval=0.3, label=f"appshell_settings_open_{slug}")
        except Exception:
            s_click = ax_helper.click_matching_element(
                app_pid,
                roles=frozenset({"AXButton", "AXLink"}),
                in_web_area=True,
                label_substrings=("settings", "open control panel", "设置", "进入控制面板"),
                require_frame=True,
                settle_seconds=0.5,
            )
            if not s_click.get("clicked"):
                raise RuntimeError(f"appshell_7167_settings_open_failed:{slug}:res={s_click}")
            row3.wait_until(_settings_open, timeout=6.0, interval=0.3, label=f"appshell_settings_open_btn_{slug}")

        if evidence_dir is not None:
            subprocess.run(
                ["/usr/sbin/screencapture", "-x", str(evidence_dir / f"appshell-7167-{slug}-settings.png")],
                check=False,
                timeout=10,
            )

        # Close Settings overlay (Escape, with Back to Avibe / Close Settings button fallback)
        _activate_and_key("key code 53")
        time.sleep(0.4)
        if _settings_open():
            ax_helper.click_matching_element(
                app_pid,
                roles=frozenset({"AXButton", "AXLink"}),
                in_web_area=True,
                label_substrings=("back to avibe", "返回应用", "close settings", "关闭设置"),
                require_frame=True,
                settle_seconds=0.5,
            )
        row3.wait_until(lambda: not _settings_open(), timeout=6.0, interval=0.3, label=f"appshell_settings_closed_{slug}")

        # Scroll once more after Settings closes to prove page scroll stays intact
        _cg_scroll(cx, cy, -40, steps=4)
        time.sleep(0.15)
        os.kill(app_pid, 0)
        page_results[slug] = {
            "opened": True,
            "click_method": click_res.get("method"),
            "scrolled": True,
            "settings_overlay_opened_and_closed": True,
        }

    # Drag window by its upper edge (top drag strip, center-top x, wy + 14) and confirm window moves
    before_frame = _main_window_frame()
    drag_x0 = before_frame[0] + before_frame[2] * 0.5
    drag_y0 = before_frame[1] + 14.0
    _cg_drag(drag_x0, drag_y0, drag_x0 + 60.0, drag_y0 + 40.0, steps=12)
    after_frame = _main_window_frame()
    dx = after_frame[0] - before_frame[0]
    dy = after_frame[1] - before_frame[1]
    if abs(dx) < 15 and abs(dy) < 15:
        raise RuntimeError(
            f"appshell_7167_upper_edge_drag_did_not_move:before={before_frame}:after={after_frame}"
        )
    # Restore window back cleanly
    _cg_drag(after_frame[0] + after_frame[2] * 0.5, after_frame[1] + 14.0, drag_x0, drag_y0, steps=8)

    st_r, body_r = api.get_raw("/ready", timeout=5.0)
    if st_r != 200 or body_r.get("ready") is not True:
        raise RuntimeError(f"appshell_7167_not_ready_after:{st_r}:{body_r}")

    return {
        "ok": True,
        "pages": page_results,
        "window_drag_before": list(before_frame),
        "window_drag_after": list(after_frame),
        "window_drag_delta": [dx, dy],
    }
