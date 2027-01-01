#!/usr/bin/env python3
"""10-hop hosted macOS self-update button handover frequency & recovery probe.

Runs N consecutive real Desktop self-update button hops (V1 -> V2, e.g. rc41 -> rc42)
with active Turn + Watch + Command Task + OpenCode mid-command, returning to V1 via
back.sh between hops.

During every handover window, a 50ms watcher records every process carrying V1's
AVIBE_DESKTOP_RUNTIME_ID (pid, ppid, status, name, cmdline, AVIBE_DESKTOP_ROLE,
and whether cmdline was empty/unreadable -> _UNKNOWN_DESKTOP_ROLE).

Whenever HandoverFailed appears in bootstrap.log:
  1. Immediately snapshots survivors at t=0s, +1s, +2s + service.lock state.
  2. Records what a user sees (bootstrap.log tail, updater status JSON, /health,
     best-effort System Events window/button text).
  3. Tests quitting and reopening Avibe.app to prove whether V2 comes up cleanly
     and all staged work finishes once.
  4. Continues through all N hops to measure the exact failure frequency.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import threading
import time
from typing import Any
import uuid

import psutil

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import _opencode_cut_helper as oc_helper  # noqa: E402
import _probe_rc37_row3_signed as row3  # noqa: E402
import _rc2_extras_helper as rc2_extras  # noqa: E402
import macos_ax_helper as ax_helper  # noqa: E402

HOPS = int(os.environ.get("HANDOVER_HOPS", "10"))
FORCED_FAULT = os.environ.get("HANDOVER_FORCED_FAULT", "0") == "1"
PRE_7003 = os.environ.get("HANDOVER_PRE_7003", "0") == "1"
VERIFY_CRON_TASK = os.environ.get("HANDOVER_VERIFY_CRON_TASK", "0") == "1"
WITH_OPENCODE = os.environ.get("ROW3_WITH_OPENCODE", "1") == "1"
VERIFY_RC2_EXTRAS = os.environ.get("ROW3_VERIFY_RC2_EXTRAS", "0") == "1"
VERIFY_APPSHELL_ONLY = os.environ.get("ROW3_VERIFY_APPSHELL_ONLY", "0") == "1"
BOUND_HOME = os.environ.get("ROW3_BOUND_HOME", "0") == "1"

_BOUND_SECRETS = ("tunnel_token", "instance_secret", "session_secret")
_BOUND_BIND_CODE = """
from config.v2_config import V2Config
from vibe import remote_access as r

c = V2Config.load()
v = c.remote_access.vibe_cloud
v.enabled = True
v.instance_kind = 'personal'
v.public_url = 'https://alex.avibe.bot'
v.client_id = 'vr_client_123'
v.instance_id = 'inst_123'
v.instance_secret = 'instance-secret'
v.session_secret = 'session-secret'
v.tunnel_token = 'made-up-tunnel-token'
v.backend_url = 'https://127.0.0.1:9'
v.authorization_endpoint = 'https://127.0.0.1:9/oauth/authorize'
v.redirect_uri = 'https://alex.avibe.bot/auth/callback'
c.save()
r._replace_authorization_revision(c, 1)
r._transition_instance_binding(instance_id='inst_123', instance_kind='personal')
print('BOUND_OK')
"""
_BOUND_SIGN_IN_CODE = """
import json
from config.v2_config import V2Config
from vibe import remote_access as r

claims = {
    'vibe_instance_id': 'inst_123',
    'vibe_instance_role': 'viewer',
    'vibe_instance_access_source': 'email',
    'vibe_instance_authorization_revision': 1,
}
cookie = r.make_session_cookie(
    V2Config.load(),
    'one@example.com',
    'one',
    session_claims=claims,
    device_headers={'User-Agent': 'Safari'},
)
print('JAR' + json.dumps([r.SESSION_COOKIE_NAME, cookie]))
"""


def _run_bundled_python(
    *,
    home: Path,
    bundle: dict[str, Any],
    desktop_env: dict[str, str],
    cwd: Path,
    code: str,
) -> str:
    py = (
        home
        / "Library"
        / "Application Support"
        / "bot.avibe.desktop"
        / "runtime"
        / "trees.noindex"
        / bundle["slot_prefix"]
        / bundle["manifest"]["python_entrypoint"]
    )
    cp = subprocess.run(
        [str(py), "-I", "-B", "-"],
        input=code,
        capture_output=True,
        text=True,
        timeout=120,
        env=desktop_env,
        cwd=cwd,
        check=False,
    )
    if cp.returncode != 0:
        raise RuntimeError(f"bundled_python_failed:rc={cp.returncode}:err={cp.stderr[-1500:]}")
    return cp.stdout


def _stop_all_case_processes(
    *,
    case_root: Path,
    avibe_home: Path,
    tracker: row3.CaseProcessTracker,
) -> None:
    census = row3.inspect_case_processes(case_root, tracker=tracker)
    for pid in (*census.app_pids, *census.service_pids, *census.ui_pids):
        try:
            os.kill(pid, 15)
        except OSError:
            pass
    row3.wait_until(
        lambda: (
            len(row3.inspect_case_processes(case_root, tracker=tracker).app_pids) == 0
            and len(row3.inspect_case_processes(case_root, tracker=tracker).service_pids) == 0
            and len(row3.inspect_case_processes(case_root, tracker=tracker).ui_pids) == 0
            and not row3.inspect_service_lock(avibe_home).get("locked")
        ),
        timeout=30.0,
        interval=0.2,
        label="bound_home_stop_all_processes",
    )


def _from_afar_status(port: int, jar: list[str] | None) -> int:
    import http.client

    headers = {
        "Host": "alex.avibe.bot",
        "Accept": "application/json",
        "X-Forwarded-Proto": "https",
    }
    if jar:
        headers["Cookie"] = f"{jar[0]}={jar[1]}"
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=30)
    try:
        conn.request("GET", "/api/bots", headers=headers)
        resp = conn.getresponse()
        resp.read()
        return int(resp.status)
    finally:
        conn.close()


def _inspect_bound_config(avibe_home: Path) -> dict[str, Any]:
    cfg_path = avibe_home / "config" / "config.json"
    doc = json.loads(cfg_path.read_text(encoding="utf-8"))
    cloud = (doc.get("remote_access") or {}).get("vibe_cloud") or {}
    keys_state = sorted(
        {
            "PLAIN" if cloud.get(name) else ("moved" if cloud.get(name + "_ref") else "NOTHING")
            for name in _BOUND_SECRETS
        }
    )
    bak_files = sorted(cfg_path.parent.glob("config.json.bak-*"))
    bak_plain = 0
    for bf in bak_files:
        try:
            bdoc = json.loads(bf.read_text(encoding="utf-8"))
            bcloud = (bdoc.get("remote_access") or {}).get("vibe_cloud") or {}
            if any(bcloud.get(name) for name in _BOUND_SECRETS):
                bak_plain += 1
        except Exception:
            pass
    return {
        "enabled": bool(cloud.get("enabled")),
        "instance_id": cloud.get("instance_id"),
        "instance_kind": cloud.get("instance_kind"),
        "public_url": cloud.get("public_url"),
        "client_id": cloud.get("client_id"),
        "keys_state": keys_state,
        "bak_copies_count": len(bak_files),
        "bak_copies_with_plain": bak_plain,
    }


def _verify_bound_home_stop(
    *,
    stage: str,
    avibe_home: Path,
    jar: list[str],
    port: int,
) -> dict[str, Any]:
    last_status = 0

    def _ok_200() -> bool:
        nonlocal last_status
        try:
            last_status = _from_afar_status(port, jar)
            return last_status == 200
        except Exception:
            last_status = -1
            return False

    try:
        row3.wait_until(_ok_200, timeout=60.0, interval=0.5, label=f"bound_{stage}_from_afar_200")
    except Exception:
        cfg_dbg = _inspect_bound_config(avibe_home)
        raise RuntimeError(f"bound_home_from_afar_failed:{stage}:status={last_status}:cfg={cfg_dbg}") from None

    unauth_status = _from_afar_status(port, None)
    cfg_info = _inspect_bound_config(avibe_home)
    binding_ok = (
        cfg_info["enabled"] is True
        and cfg_info["instance_id"] == "inst_123"
        and cfg_info["public_url"] == "https://alex.avibe.bot"
        and cfg_info["client_id"] == "vr_client_123"
        and "NOTHING" not in cfg_info["keys_state"]
        and unauth_status in (401, 403)
    )
    rec = {
        "stage": stage,
        "from_afar_status": last_status,
        "unauth_from_afar_status": unauth_status,
        **cfg_info,
        "ok": binding_ok,
    }
    row3._log(f"[h10x] BOUND HOME CHECK {stage}: {json.dumps(rec)}")
    if not binding_ok:
        raise RuntimeError(f"bound_home_invariant_failed:{stage}:{json.dumps(rec)}")
    return rec
V2_RUN_ID = os.environ.get("ROW3_V2_RUN_ID", "").strip()
V2_ARTIFACT_NAME = os.environ.get("ROW3_V2_ARTIFACT_NAME", "").strip()
ARTIFACT_ONLY = os.environ.get("ROW3_ARTIFACT_ONLY", "0") == "1"


def _extract_signed_app_from_artifact(
    spec: Any,
    dl_dir: Path,
    extract_root: Path,
    *,
    run_id: str,
    artifact_name: str,
    dmg_name: str,
    expected_sha256: str,
    token: str | None,
) -> dict[str, Any]:
    """Download an unpublished signed macOS DMG from a GitHub Actions run artifact
    (for #7146 pre-stage Row 7 verification) and verify its SHA-256 + Developer ID +
    notarization staple using the exact same verifier as published releases."""
    tag_dir = dl_dir / f"artifact-{spec.tag}-{run_id}"
    shutil.rmtree(tag_dir, ignore_errors=True)
    tag_dir.mkdir(parents=True, exist_ok=True)
    env = dict(os.environ)
    if token:
        env["GH_TOKEN"] = token
    cp = subprocess.run(
        [
            "gh", "run", "download", run_id,
            "--repo", "avibe-bot/avibe",
            "--name", artifact_name,
            "--dir", str(tag_dir),
        ],
        env=env,
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )
    if cp.returncode != 0:
        raise RuntimeError(
            f"v2_artifact_download_failed:run={run_id}:name={artifact_name}:rc={cp.returncode}:err={cp.stderr[-400:]}"
        )
    matches = [p for p in tag_dir.rglob(dmg_name) if p.is_file()]
    if not matches:
        found = sorted(str(p.relative_to(tag_dir)) for p in tag_dir.rglob("*") if p.is_file())
        raise RuntimeError(f"v2_artifact_dmg_missing:{dmg_name}:found={found[:20]}")
    dmg = matches[0]
    digest = row3.gate.base.sha256_file(dmg)
    if expected_sha256 and digest != expected_sha256:
        raise RuntimeError(f"v2_artifact_sha256_mismatch:got={digest}:exp={expected_sha256}")
    shutil.rmtree(extract_root, ignore_errors=True)
    extract_root.mkdir(parents=True, exist_ok=True)
    ts_hex = f"{int(time.time()):x}"
    app, binary, manifest = row3.gate.base._verify_extracted_app(
        dmg, spec.desktop_version, f"0081;{ts_hex};Safari;", extract_root, None
    )
    binary_sha = row3.gate.base.sha256_file(binary)
    rid = str(manifest["archive_sha256"])
    return {
        "spec": spec,
        "dmg": dmg,
        "dmg_sha256": digest,
        "app": app,
        "binary": binary,
        "binary_sha256": binary_sha,
        "manifest": manifest,
        "runtime_id": rid,
        "slot_prefix": f"{manifest['runtime_version']}/{rid[:16]}",
        "quarantine_mode": "unapproved",
    }


def _read_handover_json(avibe_home: Path) -> tuple[dict[str, Any] | None, str | None]:
    path = avibe_home / "runtime" / "desktop-handover.json"
    if not path.is_file():
        return None, None
    try:
        return json.loads(path.read_text(encoding="utf-8")), None
    except Exception as exc:
        return None, repr(exc)


def _start_code2_handover_fault(avibe_home: Path, v1_runtime_id: str, v1_svc_pid: int) -> subprocess.Popen[str]:
    """External process (NO AVIBE_DESKTOP_RUNTIME_ID) that waits until V1's real
    service PID exits during stop_desktop_runtime (after found-scan / refusal=None),
    then grabs flock(service.lock) AND spawns a dummy `<tmp>/vibe/service_main.py`
    child carrying v1_runtime_id so `_is_desktop_service_command` classifies it as
    role 'service' -> genuine exit status 2 (HandoverFailed) with desktop-handover.json."""
    lock_path = avibe_home / "runtime" / "service.lock"
    code = (
        "import fcntl, os, pathlib, shutil, signal, subprocess, sys, tempfile, time\n"
        "lock_p, rt_id, svc_pid = sys.argv[1], sys.argv[2], int(sys.argv[3])\n"
        "stop = False\n"
        "child = None\n"
        "fd = None\n"
        "tmpd = pathlib.Path(tempfile.mkdtemp(prefix='avibe-code2-'))\n"
        "dummy_vibe = tmpd / 'vibe'\n"
        "dummy_vibe.mkdir(parents=True, exist_ok=True)\n"
        "dummy_script = dummy_vibe / 'service_main.py'\n"
        "dummy_script.write_text('import time; time.sleep(180)\\n', encoding='utf-8')\n"
        "def _h(*_): global stop; stop = True\n"
        "signal.signal(signal.SIGTERM, _h)\n"
        "while not stop:\n"
        "    try:\n"
        "        os.kill(svc_pid, 0)\n"
        "    except ProcessLookupError:\n"
        "        break\n"
        "    except PermissionError:\n"
        "        pass\n"
        "    time.sleep(0.005)\n"
        "if not stop:\n"
        "    fd = os.open(lock_p, os.O_CREAT | os.O_RDWR, 0o600)\n"
        "    fcntl.flock(fd, fcntl.LOCK_EX)\n"
        "    cenv = dict(os.environ)\n"
        "    cenv['AVIBE_DESKTOP_RUNTIME_ID'] = rt_id\n"
        "    child = subprocess.Popen(\n"
        "        [sys.executable, str(dummy_script)],\n"
        "        env=cenv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,\n"
        "    )\n"
        "    print(f'ARMED_CODE2 lock_held=1 dummy_pid={child.pid} script={dummy_script}', flush=True)\n"
        "    while not stop:\n"
        "        time.sleep(0.05)\n"
        "if child is not None:\n"
        "    try: child.kill(); child.wait(timeout=3)\n"
        "    except Exception: pass\n"
        "if fd is not None:\n"
        "    try: fcntl.flock(fd, fcntl.LOCK_UN); os.close(fd)\n"
        "    except Exception: pass\n"
        "shutil.rmtree(tmpd, ignore_errors=True)\n"
    )
    clean_env = {k: v for k, v in os.environ.items() if not k.startswith("AVIBE_DESKTOP_RUNTIME")}
    return subprocess.Popen(
        [sys.executable, "-c", code, str(lock_path), str(v1_runtime_id), str(v1_svc_pid)],
        env=clean_env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )


def _start_service_lock_fault_blocker(avibe_home: Path) -> subprocess.Popen[str]:
    """External process (NO AVIBE_DESKTOP_RUNTIME_ID) that holds flock(service.lock)
    immediately (for ordinary non-update launch failure -> Try again test)."""
    lock_path = avibe_home / "runtime" / "service.lock"
    code = (
        "import fcntl, os, signal, sys, time\n"
        "p = sys.argv[1]\n"
        "fd = os.open(p, os.O_CREAT | os.O_RDWR, 0o600)\n"
        "fcntl.flock(fd, fcntl.LOCK_EX)\n"
        "print('LOCKED', flush=True)\n"
        "stop = False\n"
        "def _h(*_): global stop; stop = True\n"
        "signal.signal(signal.SIGTERM, _h)\n"
        "while not stop: time.sleep(0.1)\n"
        "fcntl.flock(fd, fcntl.LOCK_UN)\n"
        "os.close(fd)\n"
    )
    clean_env = {k: v for k, v in os.environ.items() if not k.startswith("AVIBE_DESKTOP_RUNTIME")}
    return subprocess.Popen(
        [sys.executable, "-c", code, str(lock_path)],
        env=clean_env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )


def _stop_proc(proc: subprocess.Popen[str] | None) -> str:
    if proc is None:
        return ""
    try:
        proc.terminate()
        out, err = proc.communicate(timeout=5.0)
        return (out + err).strip()[:300]
    except Exception:
        try:
            proc.kill()
            out, err = proc.communicate(timeout=3.0)
            return (out + err).strip()[:300]
        except Exception:
            return ""


def _click_try_again_button(
    evidence_png: Path,
    *,
    app_pid: int | None = None,
) -> dict[str, Any]:
    """Foreground Avibe.app and click the real #retry ('Try again') button.

    Primary path: semantic macOS Accessibility walk via scripts/macos_ax_helper.py
    (AXWebArea dom_id='retry' / 'Try again', AXPress -> CGEvent at live AX center),
    matching smoke_desktop_case_d.py on hosted macos-26.
    Fallback path: screencapture + green #retry button centroid + CGEvent click.
    """
    import ctypes
    from PIL import Image

    subprocess.run(
        [
            "/usr/bin/osascript",
            "-e", 'tell application id "bot.avibe.desktop" to reopen',
            "-e", 'tell application id "bot.avibe.desktop" to activate',
        ],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    time.sleep(0.8)

    # Resolve live avibe-desktop PID if not provided
    live_pid = app_pid
    if not live_pid:
        for p in psutil.process_iter(["pid", "name"]):
            try:
                if (p.info.get("name") or "").lower() == "avibe-desktop":
                    live_pid = int(p.info["pid"])
                    break
            except (psutil.Error, OSError):
                pass

    ax_trusted = ax_helper.is_ax_trusted()
    ax_res: dict[str, Any] = {"ax_trusted": ax_trusted, "app_pid": live_pid, "clicked": False}
    if ax_trusted and live_pid:
        dl = time.monotonic() + 18.0
        while time.monotonic() < dl:
            res = ax_helper.click_matching_element(
                live_pid,
                roles=frozenset({"AXButton"}),
                in_web_area=True,
                dom_ids=frozenset({"retry"}),
                label_substrings=("try again", "重试"),
                require_frame=True,
                verify_after=lambda nodes: not ax_helper.match_nodes(
                    nodes,
                    roles=frozenset({"AXButton"}),
                    in_web_area=True,
                    dom_ids=frozenset({"retry"}),
                    label_substrings=("try again", "重试"),
                    require_frame=True,
                ),
                settle_seconds=1.2,
            )
            ax_res = {"ax_trusted": True, "app_pid": live_pid, **res}
            if res.get("clicked"):
                return {
                    "ok": True,
                    "method": f"macos_ax_helper:{res.get('method')}",
                    "ax_result": ax_res,
                }
            time.sleep(1.5)

    # Fallback: Read Avibe window frame via System Events (or 1024x768) + green button centroid.
    cp_win = subprocess.run(
        [
            "/usr/bin/osascript",
            "-e",
            'tell application "System Events" to tell process "Avibe" to get {position, size} of window 1',
        ],
        capture_output=True,
        text=True,
        timeout=8,
        check=False,
    )
    wx, wy, ww, wh = 0, 0, 1024, 768
    nums = [int(x.strip()) for x in cp_win.stdout.strip().split(",") if x.strip().lstrip("-").isdigit()]
    if len(nums) == 4 and nums[2] >= 200 and nums[3] >= 200:
        wx, wy, ww, wh = nums

    subprocess.run(
        ["/usr/sbin/screencapture", "-x", "-R", f"{wx},{wy},{ww},{wh}", str(evidence_png)],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    if not evidence_png.is_file():
        return {"ok": False, "error": "screencapture_failed", "window": [wx, wy, ww, wh], "ax_result": ax_res}

    im = Image.open(evidence_png).convert("RGB")
    iw, ih = im.size
    pix = im.load()
    # Look in the lower 55% of the window (strictly below the top 56px green Avibe icon)
    # for the primary green #retry button (#5bffa0 dark / #10b981 light).
    xs: list[int] = []
    ys: list[int] = []
    y_start = int(ih * 0.45)
    for y in range(y_start, ih, 2):
        for x in range(0, iw, 2):
            r, g, b = pix[x, y]
            is_dark_btn = g >= 210 and (g - r) >= 100 and (g - b) >= 55 and b >= 110
            is_light_btn = g >= 150 and r <= 65 and (g - r) >= 110 and 90 <= b <= 170
            if is_dark_btn or is_light_btn:
                xs.append(x)
                ys.append(y)

    if len(xs) < 120:
        return {
            "ok": False,
            "error": f"retry_green_button_not_found_pixels={len(xs)}",
            "window": [wx, wy, ww, wh],
            "img_size": [iw, ih],
            "png": evidence_png.name,
            "ax_result": ax_res,
        }

    # Pick median x/y of the detected green button pixels -> immune to stray pixels!
    xs.sort()
    ys.sort()
    cx_px = xs[len(xs) // 2]
    cy_px = ys[len(ys) // 2]
    scale_x = iw / float(ww)
    scale_y = ih / float(wh)
    pt_x = float(wx) + (cx_px / scale_x)
    pt_y = float(wy) + (cy_px / scale_y)

    class CGPoint(ctypes.Structure):
        _fields_ = [("x", ctypes.c_double), ("y", ctypes.c_double)]

    cg = ctypes.CDLL("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")
    cg.CGEventCreateMouseEvent.argtypes = [ctypes.c_void_p, ctypes.c_uint32, CGPoint, ctypes.c_uint32]
    cg.CGEventCreateMouseEvent.restype = ctypes.c_void_p
    cg.CGEventPost.argtypes = [ctypes.c_uint32, ctypes.c_void_p]
    cg.CFRelease.argtypes = [ctypes.c_void_p]

    pt = CGPoint(pt_x, pt_y)
    # kCGHIDEventTap = 0, kCGEventMouseMoved = 5, kCGEventLeftMouseDown = 1, kCGEventLeftMouseUp = 2
    for ev_type, delay in ((5, 0.08), (1, 0.08), (2, 0.05)):
        ev = cg.CGEventCreateMouseEvent(None, ev_type, pt, 0)
        if ev:
            cg.CGEventPost(0, ev)
            cg.CFRelease(ev)
        time.sleep(delay)

    return {
        "ok": True,
        "method": "pixel_centroid_cgevent",
        "ax_result": ax_res,
        "window": [wx, wy, ww, wh],
        "img_size": [iw, ih],
        "matched_pixels_sampled": len(xs),
        "button_bbox_px": [xs[0], ys[0], xs[-1], ys[-1]],
        "click_point": [round(pt_x, 1), round(pt_y, 1)],
        "png": evidence_png.name,
    }


def _try_click_ax_retry() -> dict[str, Any]:
    """Inspect deep AX elements (including AXWebArea) and click Try again / 重试 if found."""
    script = (
        'tell application "System Events"\n'
        '  if not (exists process "Avibe") then return "NO_AVIBE_PROCESS"\n'
        '  tell process "Avibe"\n'
        '    set frontmost to true\n'
        '    set foundText to ""\n'
        '    set clicked to "NONE"\n'
        '    repeat with w in windows\n'
        '      set foundText to foundText & "WIN:" & (name of w as text) & "\\n"\n'
        '      try\n'
        '        repeat with elem in entire contents of w\n'
        '          try\n'
        '            set r to role of elem as text\n'
        '            if r is "AXButton" then\n'
        '              set t to ""\n'
        '              try\n'
        '                set t to (title of elem as text)\n'
        '              end try\n'
        '              if t is "" then\n'
        '                try\n'
        '                  set t to (name of elem as text)\n'
        '                end try\n'
        '              end if\n'
        '              set foundText to foundText & "BTN:" & t & "\\n"\n'
        '              if clicked is "NONE" and (t contains "Try again" or t contains "Retry" or t contains "重试") then\n'
        '                click elem\n'
        '                set clicked to t\n'
        '              end if\n'
        '            else if r is "AXStaticText" then\n'
        '              set v to ""\n'
        '              try\n'
        '                set v to (value of elem as text)\n'
        '              end try\n'
        '              if v is not "" then set foundText to foundText & "TXT:" & v & "\\n"\n'
        '            end if\n'
        '          end try\n'
        '        end repeat\n'
        '      end try\n'
        '    end repeat\n'
        '    return "CLICKED:" & clicked & "\\n" & foundText\n'
        '  end tell\n'
        'end tell'
    )
    cp = subprocess.run(["/usr/bin/osascript", "-e", script], capture_output=True, text=True, timeout=15, check=False)
    out = cp.stdout.strip()
    clicked = out.splitlines()[0].split("CLICKED:", 1)[1] if out.startswith("CLICKED:") else "NONE"
    return {"rc": cp.returncode, "clicked": clicked, "out": out[:2000], "err": cp.stderr.strip()[:400]}


def _snapshot_runtime_carriers(runtime_id: str) -> list[dict[str, Any]]:
    """Inspect all live processes carrying AVIBE_DESKTOP_RUNTIME_ID == runtime_id."""
    out: list[dict[str, Any]] = []
    for proc in psutil.process_iter(["pid", "ppid", "name", "status"]):
        try:
            env = proc.environ()
        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess, OSError):
            continue
        if env.get("AVIBE_DESKTOP_RUNTIME_ID") != runtime_id:
            continue
        env_role = env.get("AVIBE_DESKTOP_ROLE")
        cmdline_err: str | None = None
        try:
            argv = [str(x) for x in proc.cmdline()]
        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess, OSError) as exc:
            argv = []
            cmdline_err = type(exc).__name__
        try:
            status = proc.status()
            running = proc.is_running()
            name = proc.name()
            ppid = proc.ppid()
        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess, OSError):
            status = "gone"
            running = False
            name = proc.info.get("name") or ""
            ppid = proc.info.get("ppid") or 0

        cmd_joined = " ".join(argv)
        if not cmd_joined:
            inferred_role = "gone" if (not running or status == psutil.STATUS_ZOMBIE) else "unknown"
        elif env_role == "installer":
            inferred_role = "installer"
        elif "service_main.py" in cmd_joined or "vibe.service_main" in cmd_joined:
            inferred_role = "service"
        elif "ui_server" in cmd_joined or "vibe-ui" in cmd_joined:
            inferred_role = "ui"
        elif env_role == "opencode" and "serve" in argv:
            inferred_role = "opencode"
        else:
            inferred_role = None

        out.append(
            {
                "pid": proc.pid,
                "ppid": ppid,
                "name": name,
                "status": status,
                "running": running,
                "env_role": env_role,
                "inferred_role": inferred_role,
                "cmdline_empty": not bool(argv),
                "cmdline_err": cmdline_err,
                "cmdline_head": cmd_joined[:180],
            }
        )
    return out


class HandoverWatcher:
    """Poll V1 runtime carriers every 50ms during handover to catch fleeting exiting processes."""

    def __init__(self, old_runtime_id: str, old_service_pid: int) -> None:
        self.old_runtime_id = old_runtime_id
        self.old_service_pid = old_service_pid
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.t0 = 0.0
        self.service_gone_t: float | None = None
        self.post_service_events: list[dict[str, Any]] = []
        self.unknown_sightings: list[dict[str, Any]] = []

    def start(self) -> "HandoverWatcher":
        self.t0 = time.monotonic()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()
        return self

    def _run(self) -> None:
        while not self._stop.is_set():
            dt = round(time.monotonic() - self.t0, 3)
            carriers = _snapshot_runtime_carriers(self.old_runtime_id)
            svc_alive = any(
                c["pid"] == self.old_service_pid and c["status"] not in ("gone", "zombie")
                for c in carriers
            )
            if self.service_gone_t is None and not svc_alive:
                self.service_gone_t = dt
            for c in carriers:
                if c["inferred_role"] == "unknown" or c["cmdline_empty"]:
                    self.unknown_sightings.append({"t_s": dt, **c})
            if self.service_gone_t is not None and carriers and len(self.post_service_events) < 80:
                self.post_service_events.append(
                    {
                        "t_s": dt,
                        "after_svc_exit_s": round(dt - self.service_gone_t, 3),
                        "carriers": carriers,
                    }
                )
            time.sleep(0.05)

    def stop(self) -> dict[str, Any]:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=5.0)
        return {
            "service_gone_t_s": self.service_gone_t,
            "unknown_sightings_count": len(self.unknown_sightings),
            "unknown_sightings_sample": self.unknown_sightings[:20],
            "post_service_events_count": len(self.post_service_events),
            "post_service_events_tail": self.post_service_events[-12:],
        }


def _inspect_user_visible_state(
    *,
    home: Path,
    avibe_home: Path,
    api: row3.LoopbackApiClient,
    status_path: Path,
    bootstrap_path: Path,
    boot_off: int,
) -> dict[str, Any]:
    health_status: int | None = None
    health_body: Any = None
    try:
        health_status, health_body = api.get_raw("/health", timeout=2.0)
    except Exception as exc:
        health_body = repr(exc)

    boot_new = ""
    if bootstrap_path.is_file():
        boot_new = bootstrap_path.read_bytes()[boot_off:].decode("utf-8", errors="replace")

    status_doc: Any = None
    if status_path.is_file():
        try:
            status_doc = json.loads(status_path.read_text(encoding="utf-8"))
        except Exception as exc:
            status_doc = repr(exc)

    # Best-effort macOS System Events query of visible Avibe windows/buttons/text.
    ax_script = (
        'tell application "System Events"\n'
        '  if exists process "Avibe" then\n'
        '    tell process "Avibe"\n'
        '      set out to ""\n'
        '      repeat with w in windows\n'
        '        set out to out & "WIN:" & (name of w as text) & "\\n"\n'
        '        try\n'
        '          repeat with b in buttons of w\n'
        '            set out to out & "BTN:" & (name of b as text) & "\\n"\n'
        '          end repeat\n'
        '        end try\n'
        '        try\n'
        '          repeat with s in static texts of w\n'
        '            set out to out & "TXT:" & (value of s as text) & "\\n"\n'
        '          end repeat\n'
        '        end try\n'
        '      end repeat\n'
        '      return out\n'
        '    end tell\n'
        '  else\n'
        '    return "NO_AVIBE_PROCESS"\n'
        '  end if\n'
        'end tell'
    )
    cp_ax = subprocess.run(
        ["/usr/bin/osascript", "-e", ax_script],
        capture_output=True,
        text=True,
        timeout=8,
        check=False,
    )
    lock_info = row3.inspect_service_lock(avibe_home)
    return {
        "health_http": health_status,
        "health_body": health_body,
        "service_lock": lock_info,
        "updater_status": status_doc,
        "bootstrap_new_lines": [ln for ln in boot_new.splitlines() if ln.strip()][-25:],
        "ax_rc": cp_ax.returncode,
        "ax_out": cp_ax.stdout.strip()[:1000],
        "ax_err": cp_ax.stderr.strip()[:400],
    }


def _quit_and_reopen_app(
    *,
    app_dest: Path,
    case_root: Path,
    desktop_env: dict[str, str],
    owned_pids: set[int],
    tracker: row3.CaseProcessTracker,
    driver_children: list[subprocess.Popen[Any]],
) -> float:
    t0 = time.monotonic()
    census = row3.inspect_case_processes(case_root, tracker=tracker)
    for pid in census.app_pids:
        try:
            os.kill(pid, 15)
        except OSError:
            pass
    row3.wait_until(
        lambda: len(row3.inspect_case_processes(case_root, tracker=tracker).app_pids) == 0,
        timeout=20.0,
        interval=0.2,
        label="reopen_wait_old_app_exit",
    )
    app_bin = app_dest / "Contents" / "MacOS" / "avibe-desktop"
    proc = subprocess.Popen(
        [str(app_bin)],
        cwd=case_root,
        env=desktop_env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    owned_pids.add(proc.pid)
    tracker.observe(proc.pid)
    driver_children.append(proc)
    return round(time.monotonic() - t0, 2)


def main() -> int:
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    row3.EVIDENCE_DIR.mkdir(parents=True, exist_ok=True)
    tmp = Path(os.environ.get("RUNNER_TEMP", "/tmp")) / f"handover-10x-{row3.V1_LABEL}-{row3.V2_LABEL}"
    shutil.rmtree(tmp, ignore_errors=True)
    case_root, dl_dir = tmp / "case", tmp / "dl"
    case_root.mkdir(parents=True, exist_ok=True)
    dl_dir.mkdir(parents=True, exist_ok=True)

    plan = row3.gate.plan_self_update(row3.V1_TAG, row3.V2_TAG)
    v1_spec, v2_spec = plan["previous"], plan["target"]
    home, avibe_home, desktop_env = row3.gate._prepare_env(case_root, seed_workbench=False)
    row3._seed_isolated_avault_machine_key(avibe_home)
    oc_wrapper, oc_version = (
        oc_helper.seed_opencode_wrapper_and_permission(home) if WITH_OPENCODE else (None, None)
    )
    row3._seed_taken_over_cli_state(home, avibe_home)

    desktop_env["AVIBE_PORT"] = str(row3.PORT)
    desktop_env.pop("AVAULT_STORE", None)
    desktop_env.pop("AVAULT_HOME", None)
    status_path = home / row3.gate.UPDATE_STATUS_REL
    channel_path = home / row3.gate.UPDATE_CHANNEL_REL
    bootstrap_path = home / "Library" / "Application Support" / "bot.avibe.desktop" / "bootstrap.log"

    from config.v2_config import V2Config
    from core.services.settings import default_config

    cfg_path = avibe_home / "config" / "config.json"
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    prev_ah = os.environ.get("AVIBE_HOME")
    os.environ["AVIBE_HOME"] = str(avibe_home)
    try:
        cfg = default_config()
        cfg.setup_completed = True
        cfg.platforms.enabled = []
        cfg.platforms.primary = "avibe"
        cfg.ui.setup_host = "127.0.0.1"
        cfg.ui.setup_port = row3.PORT
        cfg.save(cfg_path)
        V2Config.load(cfg_path, recover=False)
    finally:
        if prev_ah is None:
            os.environ.pop("AVIBE_HOME", None)
        else:
            os.environ["AVIBE_HOME"] = prev_ah

    row3.intel_smoke.PORT = row3.PORT
    row3.rc8.PORT = row3.PORT
    row3.gate.PORT = row3.PORT

    owned_pids: set[int] = set()
    driver_children: list[subprocess.Popen[Any]] = []
    tracker = row3.CaseProcessTracker()

    if VERIFY_APPSHELL_ONLY:
        v1_ref = row3.gate._extract_signed_app(v2_spec, dl_dir, case_root / "Applications", token=token)
        v2_ref = v1_ref
        app_dest = v1_ref["app"]
        if row3.V2_SHA256 and v1_ref["dmg_sha256"] != row3.V2_SHA256:
            raise RuntimeError(f"v2_sha256_mismatch:{v1_ref['dmg_sha256']}")
        v1_cua_sig = None
    else:
        v1_ref = row3.gate._extract_signed_app(v1_spec, dl_dir, case_root / "Applications", token=token)
        if V2_RUN_ID and V2_ARTIFACT_NAME:
            row3._log(f"[h10x] Downloading V2 ({row3.V2_TAG}) from signing run {V2_RUN_ID} artifact {V2_ARTIFACT_NAME}...")
            v2_ref = _extract_signed_app_from_artifact(
                v2_spec,
                dl_dir,
                case_root / "ref-v2",
                run_id=V2_RUN_ID,
                artifact_name=V2_ARTIFACT_NAME,
                dmg_name=row3.V2_DMG,
                expected_sha256=row3.V2_SHA256,
                token=token,
            )
        else:
            v2_ref = row3.gate._extract_signed_app(v2_spec, dl_dir, case_root / "ref-v2", token=token)
        app_dest = v1_ref["app"]
        if row3.V1_SHA256 and v1_ref["dmg_sha256"] != row3.V1_SHA256:
            raise RuntimeError(f"v1_sha256_mismatch:{v1_ref['dmg_sha256']}")
        if row3.V2_SHA256 and v2_ref["dmg_sha256"] != row3.V2_SHA256:
            raise RuntimeError(f"v2_sha256_mismatch:{v2_ref['dmg_sha256']}")
        v1_cua_sig = rc2_extras.inspect_cua_driver_signature(v1_ref["app"]) if VERIFY_RC2_EXTRAS else None

    dummy_key = f"h10x-dummy-{uuid.uuid4().hex}"
    upstream = row3.MultiTurnMockUpstream(dummy_key=dummy_key)
    api = row3.LoopbackApiClient(row3.PORT)
    report: dict[str, Any] = {
        "schema_version": 1,
        "ok": False,
        "v1": row3.V1_TAG,
        "v2": row3.V2_TAG,
        "opencode_cli_version": oc_version,
        "hops_requested": HOPS,
        "hops": [],
        "summary": {},
        "error": None,
    }

    try:
        upstream_port = upstream.start()
        row3._log(f"[h10x] Launching signed {row3.V1_TAG} and hydrating...")
        proc1 = row3.gate._launch_and_hydrate(v1_ref, desktop_env, case_root, owned_pids, "_h10x_v1")
        driver_children.append(proc1)
        ps1 = row3.gate.evaluate_single_runtime(row3.gate._ps_case(case_root), v1_ref["slot_prefix"], proc1.pid)
        for p in (ps1["app"], ps1["service"], ps1["ui"]):
            owned_pids.add(int(p))
            tracker.observe(int(p))

        row3.gate._wait_ipc_dependencies(row3.partial(row3.gate._local_request, ipc_setup=True))
        if VERIFY_APPSHELL_ONLY:
            row3._log(f"[h10x] Running List B signed-App #7167 4-page inner scroll + Settings + drag on {row3.V2_TAG}...")
            report["appshell_scroll_7167"] = rc2_extras.verify_appshell_scroll_7167(
                api=api,
                app_pid=int(ps1["app"]),
                evidence_dir=row3.EVIDENCE_DIR,
            )
            report["ok"] = True
            report["summary"] = {"mode": "appshell_only", "app_tag": row3.V2_TAG, "pages": list(report["appshell_scroll_7167"]["pages"].keys())}
            row3._log(f"[h10x] List B AppShell #7167 PASS: {json.dumps(report['appshell_scroll_7167'])}")
            return 0
        row3.configure_loopback_route(api, upstream_port=upstream_port, dummy_key=dummy_key)

        project_dir = case_root / "project"
        project_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        project_id = api.call(
            "POST", "/api/projects", {"folder_path": str(project_dir), "display_name": "Handover 10x"}
        )["id"]
        sender_sid = api.call(
            "POST",
            "/api/sessions",
            {"project_id": project_id, "agent_backend": "vibey", "agent_name": "vibey", "model": row3.MID, "title": "h10x-sender"},
        )["id"]
        # Warm main partner (`ses_main`), pin model, wait until idle
        main_resp = api.call("GET", "/api/sessions/main")
        main_sess = main_resp.get("session") if isinstance(main_resp.get("session"), dict) else main_resp
        if main_sess.get("id") != "ses_main":
            raise RuntimeError(f"unexpected_main_session:{main_resp}")
        api.call("PATCH", "/api/sessions/ses_main", {"model": row3.MID})
        warm_tok = f"h10x_warm_{uuid.uuid4().hex[:8]}"
        warm_plan = upstream.register(warm_tok, hold_on_first_hit=False)
        api.call("POST", "/api/sessions/ses_main/messages", {"text": f"Warmup ROW6_TOKEN:{warm_tok}"})
        if not warm_plan.completed.wait(timeout=60.0):
            raise RuntimeError("warmup_timeout")
        row3.wait_until(
            lambda: api.call("GET", "/api/sessions/ses_main/turn-state").get("foreground") == "idle",
            timeout=30.0,
            label="main_warmup_idle",
        )

        oc_work_dir = case_root / "oc_work"
        oc_sid = None
        if WITH_OPENCODE and oc_wrapper is not None:
            src_id = (api.call("GET", "/api/models/sources").get("sources") or [])[0]["id"]
            oc_sid = oc_helper.configure_opencode_hub_session(
                api=api,
                opencode_wrapper=oc_wrapper,
                source_id=src_id,
                stored_model=row3.MID,
                project_dir=oc_work_dir,
                agent_name="h10x-opencode",
            )
            warm_s = oc_helper.warmup_opencode_session(api=api, upstream=upstream, oc_sid=oc_sid)
            row3._log(f"[h10x] OpenCode {oc_sid} warmed up in {warm_s}s")

        # Stage back.sh for fast V2 -> V1 reset between hops
        cache_dir = home / "Library" / "Caches" / "avibe-row6-back"
        cache_dir.mkdir(parents=True, exist_ok=True)
        script_path = cache_dir / "back.sh"
        shutil.copy2(row3.REPO_ROOT / "scripts" / "back.sh", script_path)
        script_path.chmod(0o755)
        (cache_dir / "back.env").write_text(
            f"TEAM_ID={row3.TEAM_ID}\n"
            f"V1_LABEL={row3.V1_LABEL}\nV1_TAG={row3.V1_TAG}\nV1_DMG={row3.V1_DMG}\nV1_SHA256={row3.V1_SHA256}\n"
            f"V2_LABEL={row3.V2_LABEL}\nV2_TAG={row3.V2_TAG}\nV2_DMG={row3.V2_DMG}\nV2_SHA256={row3.V2_SHA256}\n",
            encoding="utf-8",
        )
        for dmg in dl_dir.rglob("*.dmg"):
            shutil.copy2(dmg, cache_dir / dmg.name)
        base_invoke_env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin:/usr/sbin:/sbin"),
            "HOME": str(home),
            "AVIBE_HOME": str(avibe_home),
            "AVIBE_APP_DEST": str(app_dest),
            "AVIBE_PORT": str(row3.PORT),
            "AVIBE_CACHE_DIR": str(cache_dir),
        }
        log_file = cache_dir / "back.log"

        if not ARTIFACT_ONLY and not row3._mirror_has_desktop_update(row3.V2_TAG, wait_s=480.0):
            raise RuntimeError(f"mirror_missing:{row3.V2_TAG}")

        s_v1 = row3.verify_station_processes(
            stage="initial_v1",
            case_root=case_root,
            avibe_home=avibe_home,
            api=api,
            expected_pkg_ver=v1_spec.package_version,
            tracker=tracker,
            check_clean_env=False,
            driver_children=driver_children,
        )

        bound_jar: list[str] | None = None
        bound_stops: list[dict[str, Any]] = []
        if BOUND_HOME:
            row3._log(f"[h10x] Binding home on {row3.V1_TAG} (leg3mac BIND + SIGN_IN) and restarting V1...")
            _stop_all_case_processes(case_root=case_root, avibe_home=avibe_home, tracker=tracker)
            bind_out = _run_bundled_python(
                home=home, bundle=v1_ref, desktop_env=desktop_env, cwd=case_root, code=_BOUND_BIND_CODE
            )
            if "BOUND_OK" not in bind_out:
                raise RuntimeError(f"bound_home_bind_failed:{bind_out}")
            app_bin = app_dest / "Contents" / "MacOS" / "avibe-desktop"
            proc_b = subprocess.Popen(
                [str(app_bin)],
                cwd=case_root,
                env=desktop_env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            owned_pids.add(proc_b.pid)
            tracker.observe(proc_b.pid)
            driver_children.append(proc_b)
            s_v1 = row3.verify_station_processes(
                stage="initial_v1_bound",
                case_root=case_root,
                avibe_home=avibe_home,
                api=api,
                expected_pkg_ver=v1_spec.package_version,
                tracker=tracker,
                check_clean_env=False,
                driver_children=driver_children,
            )
            sign_out = _run_bundled_python(
                home=home, bundle=v1_ref, desktop_env=desktop_env, cwd=case_root, code=_BOUND_SIGN_IN_CODE
            )
            bound_jar = json.loads(sign_out.split("JAR", 1)[1].strip())
            bound_stops.append(
                _verify_bound_home_stop(
                    stage="stop0_v1_bound", avibe_home=avibe_home, jar=bound_jar, port=row3.PORT
                )
            )
            report["bound_home"] = {"enabled": True, "stops": bound_stops}

        for hop in range(1, HOPS + 1):
            lbl = f"hop{hop}"
            mode_label = "ARTIFACT back.sh + OpenCode" if ARTIFACT_ONLY else "BUTTON + OpenCode"
            row3._log(f"[h10x] ===== HOP {hop}/{HOPS}: {row3.V1_LABEL} -> {row3.V2_LABEL} ({mode_label}) =====")
            wl = row3.stage_partner_turn_and_waiting_message(
                label=lbl, api=api, upstream=upstream, avibe_home=avibe_home, home=home, sender_sid=sender_sid
            )
            wk = row3.stage_running_watch_and_command_task(
                label=lbl, case_root=case_root, api=api, upstream=upstream, avibe_home=avibe_home, home=home, project_id=project_id
            )
            oc = (
                oc_helper.stage_opencode_mid_command(
                    label=lbl,
                    api=api,
                    upstream=upstream,
                    avibe_home=avibe_home,
                    work_dir=oc_work_dir,
                    oc_sid=oc_sid,
                    expect_checkpoint=False,
                    start_timeout=120.0,
                )
                if WITH_OPENCODE and oc_sid is not None
                else None
            )

            old_rt = s_v1["desktop_runtime_id"]
            old_svc_pid = int(s_v1["service_pid"])
            prev_ho, _ = _read_handover_json(avibe_home)
            prev_ho_at = (prev_ho or {}).get("at")
            boot_off = bootstrap_path.stat().st_size if bootstrap_path.is_file() else 0
            watcher = HandoverWatcher(old_rt, old_svc_pid).start()

            t_hop0 = time.monotonic()
            mon = row3.PageAwayMonitor(api, expected_pkg_ver=v2_spec.package_version).start()
            if ARTIFACT_ONLY:
                up_off = log_file.stat().st_size if log_file.is_file() else 0
                row3._invoke_back_from_agent_shell(
                    script_path, [row3.V1_LABEL, row3.V2_LABEL], base_invoke_env, old_rt
                )
                up_res = row3._wait_terminal(log_file, up_off, f"BACK ON {row3.V2_LABEL} ")
                if not up_res["ok"]:
                    raise RuntimeError(f"hop{hop}_artifact_back_sh_up_failed:{up_res['last']}")
                offered_latest = "artifact_prestage_back_sh"
            else:
                row3.gate._trigger_self_update_install(
                    v1_spec, v2_spec, plan["check_action"], s_v1["app_pid"], status_path, channel_path
                )
                offered_status = json.loads(status_path.read_text(encoding="utf-8")) if status_path.is_file() else {}
                offered_latest = offered_status.get("latest") if isinstance(offered_status, dict) else None

            # Race ready(V2) vs HandoverFailed in bootstrap.log!
            outcome = "timeout"
            dl = time.monotonic() + 180.0
            while time.monotonic() < dl:
                if bootstrap_path.is_file():
                    bnew = bootstrap_path.read_bytes()[boot_off:].decode("utf-8", errors="replace")
                    if "HandoverFailed" in bnew or 'runtime.start.receipt app="0.1.0" outcome="Failed"' in bnew:
                        outcome = "handover_failed"
                        break
                try:
                    st_r, r_body = api.get_raw("/ready", timeout=1.5)
                    if st_r == 200 and r_body.get("ready") is True:
                        st_v, v_body = api.get_raw("/api/version", timeout=1.5)
                        if st_v == 200 and v_body.get("current") == v2_spec.package_version:
                            outcome = "ready"
                            break
                except Exception:
                    pass
                time.sleep(0.2)

            hop_rec: dict[str, Any] = {
                "hop": hop,
                "outcome": outcome,
                "wall_to_signal_s": round(time.monotonic() - t_hop0, 2),
                "old_runtime_id": old_rt,
                "old_service_pid": old_svc_pid,
            }

            if outcome == "handover_failed":
                # Capture immediate t=0, +1s, +2s survivor snapshots + what user sees!
                t0_snaps = _snapshot_runtime_carriers(old_rt)
                user_view = _inspect_user_visible_state(
                    home=home, avibe_home=avibe_home, api=api,
                    status_path=status_path, bootstrap_path=bootstrap_path, boot_off=boot_off,
                )
                time.sleep(1.0)
                t1_snaps = _snapshot_runtime_carriers(old_rt)
                time.sleep(1.0)
                t2_snaps = _snapshot_runtime_carriers(old_rt)
                watch_res = watcher.stop()
                away = mon.finish()

                hop_rec.update(
                    {
                        "page_away_before_recovery": away,
                        "survivors_t0": t0_snaps,
                        "survivors_t1": t1_snaps,
                        "survivors_t2": t2_snaps,
                        "user_visible_state": user_view,
                        "watcher": watch_res,
                    }
                )
                row3._log(
                    f"[h10x] HOP {hop} HIT HandoverFailed! t0_carriers={t0_snaps} "
                    f"t1_carriers={t1_snaps} t2_carriers={t2_snaps} lock={user_view['service_lock']}"
                )
                # Save full failure snapshot immediately
                (row3.EVIDENCE_DIR / f"hop{hop}-handover-failed.json").write_text(
                    json.dumps(hop_rec, indent=2, sort_keys=True), encoding="utf-8"
                )
                # Test recovery: Quit and reopen Avibe.app!
                t_rec0 = time.monotonic()
                _quit_and_reopen_app(
                    app_dest=app_dest,
                    case_root=case_root,
                    desktop_env=desktop_env,
                    owned_pids=owned_pids,
                    tracker=tracker,
                    driver_children=driver_children,
                )
                try:
                    s_v2 = row3.verify_station_processes(
                        stage=f"{lbl}_v2_after_reopen",
                        case_root=case_root,
                        avibe_home=avibe_home,
                        api=api,
                        expected_pkg_ver=v2_spec.package_version,
                        tracker=tracker,
                        check_clean_env=False,
                        driver_children=driver_children,
                    )
                    reopen_s = round(time.monotonic() - t_rec0, 2)
                    hop_rec["reopen_recovered"] = True
                    hop_rec["reopen_seconds"] = reopen_s
                    hop_rec["reopen_version"] = s_v2["version"]
                    row3._log(f"[h10x] HOP {hop} RECOVERED BY QUIT+REOPEN in {reopen_s}s (ver={s_v2['version']})")
                except Exception as rec_exc:
                    hop_rec["reopen_recovered"] = False
                    hop_rec["reopen_error"] = repr(rec_exc)
                    report["hops"].append(hop_rec)
                    raise
            elif outcome == "ready":
                s_v2 = row3.verify_station_processes(
                    stage=f"{lbl}_v2_ready",
                    case_root=case_root,
                    avibe_home=avibe_home,
                    api=api,
                    expected_pkg_ver=v2_spec.package_version,
                    tracker=tracker,
                    check_clean_env=False,
                    driver_children=driver_children,
                )
                away = mon.finish()
                watch_res = watcher.stop()
                hop_rec.update(
                    {
                        "page_away_seconds": away.get("page_away_seconds"),
                        "watcher": watch_res,
                    }
                )
                row3._log(
                    f"[h10x] HOP {hop} PASS in {hop_rec['wall_to_signal_s']}s "
                    f"(page_away={away.get('page_away_seconds')}s, unknown_sightings={watch_res['unknown_sightings_count']})"
                )
            else:
                watch_res = watcher.stop()
                hop_rec["watcher"] = watch_res
                hop_rec["user_visible_state"] = _inspect_user_visible_state(
                    home=home, avibe_home=avibe_home, api=api,
                    status_path=status_path, bootstrap_path=bootstrap_path, boot_off=boot_off,
                )
                report["hops"].append(hop_rec)
                raise RuntimeError(f"hop{hop}_timeout_neither_ready_nor_handover_failed")

            # Read desktop-handover.json after every hop and compare `at` timestamp (per #6982)
            ho_doc, ho_err = _read_handover_json(avibe_home)
            hop_rec["desktop_handover_json"] = ho_doc
            hop_rec["desktop_handover_json_fresh"] = bool(
                ho_doc is not None and ho_doc.get("at") != prev_ho_at
            )
            if ho_err:
                hop_rec["desktop_handover_json_error"] = ho_err
            if hop_rec["desktop_handover_json_fresh"]:
                row3._log(f"[h10x] HOP {hop} fresh desktop-handover.json: {json.dumps(ho_doc)}")

            # Verify staged workload & OpenCode finished once after V2 is up!
            row3.verify_partner_workload_completed_once(
                workload=wl, api=api, upstream=upstream, avibe_home=avibe_home, home=home
            )
            row3.verify_watch_and_command_task_after_transition(
                workers=wk, api=api, upstream=upstream, avibe_home=avibe_home, home=home
            )
            oc_res = (
                oc_helper.verify_opencode_after_cut(
                    stage=oc, api=api, upstream=upstream, avibe_home=avibe_home, expect_checkpoint_cleaned=True
                )
                if oc is not None
                else {}
            )
            hop_rec["workload_and_opencode_ok"] = True
            hop_rec["opencode_cut_outcome"] = oc_res.get("cut_terminal_outcome") if oc is not None else "skipped"
            hop_rec["db_revision"] = s_v2.get("db_revision")
            v2_bundle_ver = subprocess.run(
                ["/usr/libexec/PlistBuddy", "-c", "Print :CFBundleShortVersionString", str(app_dest / "Contents" / "Info.plist")],
                capture_output=True, text=True, check=False,
            ).stdout.strip()
            hop_rec["offered_latest"] = offered_latest
            hop_rec["v2_bundle_version"] = v2_bundle_ver
            hop_rec["v2_api_version"] = s_v2.get("version")
            if v2_bundle_ver != v2_spec.desktop_version:
                raise RuntimeError(f"hop{hop}_bundle_version_mismatch:expected={v2_spec.desktop_version}:got={v2_bundle_ver!r}")
            row3._log(
                f"[h10x] HOP {hop} VERSION CHECK UP: offered={offered_latest!r} "
                f"installed_bundle={v2_bundle_ver!r} api={s_v2.get('version')!r}"
            )
            if row3.EXPECT_DB_SUBSTR and row3.EXPECT_DB_SUBSTR not in str(s_v2.get("db_revision") or ""):
                raise RuntimeError(
                    f"hop{hop}_expected_db_{row3.EXPECT_DB_SUBSTR}_got_{s_v2.get('db_revision')!r}"
                )
            if BOUND_HOME and bound_jar is not None:
                b_up = _verify_bound_home_stop(
                    stage=f"hop{hop}_up_v2", avibe_home=avibe_home, jar=bound_jar, port=row3.PORT
                )
                hop_rec["bound_home_up"] = b_up
                bound_stops.append(b_up)
            if hop == 1 and os.environ.get("ROW3_EXPECT_DAILY_COPY") == "1":
                # Gate deputy 63501: with the root key in, the App keeps a daily clone of the database.
                day_dir = avibe_home / "state" / "backups" / "daily"
                began = time.monotonic()
                found: list[str] = []
                while time.monotonic() - began < 240:
                    found = sorted(x.name for x in day_dir.glob("*.sqlite")) if day_dir.is_dir() else []
                    if found:
                        break
                    time.sleep(3)
                waited = round(time.monotonic() - began, 1)
                bad: list[str] = []
                for lf in sorted((avibe_home / "logs").glob("*.log")):
                    for line in lf.read_text(errors="replace").splitlines():
                        if ("program_layer" in line or "daily_backup" in line) and (
                            " ERROR " in line or " WARNING " in line or "Traceback" in line
                        ):
                            bad.append(line[:220])
                hop_rec["daily_copy"] = {"files": found, "waited_s": waited, "log": bad[:8]}
                row3._log(f"[h10x] HOP {hop} DAILY COPY: {json.dumps(hop_rec['daily_copy'])}")
                if not found:
                    raise RuntimeError("hop1_no_daily_copy_within_240s")
            report["hops"].append(hop_rec)

            # Reset back to V1 via back.sh for next hop (if more hops remain)
            if hop < HOPS:
                off = log_file.stat().st_size if log_file.is_file() else 0
                row3._invoke_back_from_agent_shell(
                    script_path, [row3.V2_LABEL, row3.V1_LABEL], base_invoke_env, s_v2["desktop_runtime_id"]
                )
                rb = row3._wait_terminal(log_file, off, f"BACK ON {row3.V1_LABEL} ")
                if not rb["ok"]:
                    raise RuntimeError(f"hop{hop}_reset_to_v1_failed:{rb['last']}")
                s_v1 = row3.verify_station_processes(
                    stage=f"{lbl}_back_v1",
                    case_root=case_root,
                    avibe_home=avibe_home,
                    api=api,
                    expected_pkg_ver=v1_spec.package_version,
                    tracker=tracker,
                    check_clean_env=False,
                    driver_children=driver_children,
                )
                v1_bundle_ver = subprocess.run(
                    ["/usr/libexec/PlistBuddy", "-c", "Print :CFBundleShortVersionString", str(app_dest / "Contents" / "Info.plist")],
                    capture_output=True, text=True, check=False,
                ).stdout.strip()
                hop_rec["rollback_bundle_version"] = v1_bundle_ver
                hop_rec["rollback_api_version"] = s_v1.get("version")
                if v1_bundle_ver != v1_spec.desktop_version:
                    raise RuntimeError(f"hop{hop}_rollback_bundle_version_mismatch:expected={v1_spec.desktop_version}:got={v1_bundle_ver!r}")
                row3._log(
                    f"[h10x] HOP {hop} VERSION CHECK BACK: installed_bundle={v1_bundle_ver!r} api={s_v1.get('version')!r}"
                )
                if BOUND_HOME and bound_jar is not None:
                    b_back = _verify_bound_home_stop(
                        stage=f"hop{hop}_back_v1", avibe_home=avibe_home, jar=bound_jar, port=row3.PORT
                    )
                    hop_rec["bound_home_back"] = b_back
                    bound_stops.append(b_back)

        # Optional post-update cron Task minute-firing check (Steward's tzlocal dependency check for rc48+)
        if HOPS > 0 and VERIFY_CRON_TASK:
            t_cron0 = time.monotonic()
            cron_marker = case_root / "tzlocal-cron-fired.log"
            if cron_marker.exists():
                cron_marker.unlink()
            # 1. Verify tzlocal is importable directly inside the App's active hydrated V2 Python runtime
            ptr_path = home / "Library" / "Application Support" / "bot.avibe.desktop" / "current-runtime.json"
            ptr_doc = json.loads(ptr_path.read_text(encoding="utf-8")) if ptr_path.is_file() else {}
            v2_py = Path(str(ptr_doc.get("python") or ""))
            if not v2_py.is_file():
                raise RuntimeError(f"tzlocal_missing_active_v2_python:{ptr_doc}")
            cp_tz = subprocess.run(
                [str(v2_py), "-c", "import tzlocal; print(tzlocal.get_localzone_name())"],
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
            tzlocal_probe: dict[str, Any] = {
                "python": str(v2_py),
                "rc": cp_tz.returncode,
                "zone": cp_tz.stdout.strip() or None,
                "err": cp_tz.stderr.strip()[-200:] or None,
            }
            if cp_tz.returncode != 0 or not tzlocal_probe["zone"]:
                raise RuntimeError(f"tzlocal_import_failed_in_v2_runtime:{tzlocal_probe}")
            # 2. Schedule a --cron '* * * * *' Task WITHOUT --timezone so Avibe resolves local tz via tzlocal
            cp_add = row3.run_trampoline_vibe(
                [
                    "task", "add",
                    "--name", "rc48-tzlocal-minute-check",
                    "--session-id", "ses_main",
                    "--cron", "* * * * *",
                    "--shell", f"date -u +%FT%TZ >> '{cron_marker}'",
                    "--on-failure", "agent",
                    "--timeout", "60",
                ],
                home=home,
                session_id="ses_main",
                timeout=30.0,
            )
            if cp_add.returncode != 0:
                raise RuntimeError(f"tzlocal_cron_task_add_failed:rc={cp_add.returncode}:err={cp_add.stderr[-240:]}")
            add_doc = json.loads(cp_add.stdout)
            defn = add_doc.get("definition") or add_doc
            cron_task_id = str(defn.get("id") or "")
            if not cron_task_id:
                raise RuntimeError(f"tzlocal_cron_task_missing_id:{add_doc}")
            try:
                def _cron_fired() -> list[str] | None:
                    if not cron_marker.is_file():
                        return None
                    lines = [ln.strip() for ln in cron_marker.read_text(encoding="utf-8").splitlines() if ln.strip()]
                    return lines if lines else None

                fired_lines = row3.wait_until(_cron_fired, timeout=85.0, interval=0.5, label="tzlocal_cron_minute_fire")
                cp_show = row3.run_trampoline_vibe(["task", "show", cron_task_id], home=home, timeout=20.0)
                show_doc = json.loads(cp_show.stdout) if cp_show.returncode == 0 else {}
                show_defn = show_doc.get("definition") or show_doc
                report["tzlocal_cron_task"] = {
                    "ok": True,
                    "task_id": cron_task_id,
                    "tzlocal_probe": tzlocal_probe,
                    "task_timezone": show_defn.get("timezone") or defn.get("timezone"),
                    "next_run_at_initial": defn.get("next_run_at"),
                    "fired_timestamps": fired_lines,
                    "wait_seconds": round(time.monotonic() - t_cron0, 2),
                    "health": show_defn.get("health"),
                }
                row3._log(f"[h10x] tzlocal cron Task minute-fire PASS: {json.dumps(report['tzlocal_cron_task'])}")
            finally:
                row3.run_trampoline_vibe(["task", "remove", cron_task_id], home=home, timeout=20.0)

        # Explicit clean App quit + reopen check on V2 (ordinary start with no pending update)
        s_v2_reopened: dict[str, Any] | None = None
        if HOPS > 0:
            t_reopen0 = time.monotonic()
            reopen_quit_s = _quit_and_reopen_app(
                app_dest=app_dest,
                case_root=case_root,
                desktop_env=desktop_env,
                owned_pids=owned_pids,
                tracker=tracker,
                driver_children=driver_children,
            )
            s_v2_reopened = row3.verify_station_processes(
                stage="final_v2_quit_and_reopen",
                case_root=case_root,
                avibe_home=avibe_home,
                api=api,
                expected_pkg_ver=v2_spec.package_version,
                tracker=tracker,
                check_clean_env=False,
                driver_children=driver_children,
            )
            report["final_app_quit_reopen"] = {
                "ok": True,
                "quit_relaunch_s": reopen_quit_s,
                "total_ready_s": round(time.monotonic() - t_reopen0, 2),
                "version": s_v2_reopened["version"],
            }
            if BOUND_HOME and bound_jar is not None:
                b_final = _verify_bound_home_stop(
                    stage="final_v2_quit_reopen", avibe_home=avibe_home, jar=bound_jar, port=row3.PORT
                )
                report["final_app_quit_reopen"]["bound_home"] = b_final
                bound_stops.append(b_final)
            row3._log(f"[h10x] Final clean App quit+reopen PASS: {report['final_app_quit_reopen']}")

        if HOPS > 0 and VERIFY_RC2_EXTRAS:
            cur_v2 = s_v2_reopened or s_v2
            row3._log("[h10x] Running 3.3.0rc2 Row 9 (#7137 cua-driver signing + harmless MCP/CLI check)...")
            report["cua_driver_7137"] = rc2_extras.verify_cua_driver_harmless(v1_cua_sig or {}, app_dest)
            row3._log(f"[h10x] Row 9 cua-driver PASS: {json.dumps(report['cua_driver_7137'])}")

            row3._log("[h10x] Running 3.3.0rc2 Row 7b (#7104 Dock badge with window closed <=2s + clear on read)...")
            report["dock_badge_7104"] = rc2_extras.verify_dock_badge_7104(
                api=api,
                app_pid=int(cur_v2["app_pid"]),
                project_id=project_id,
                model_id=row3.MID,
                upstream=upstream,
            )
            row3._log(f"[h10x] Row 7b Dock badge PASS: {json.dumps(report['dock_badge_7104'])}")

            row3._log("[h10x] Running 3.3.0rc3 Row 5c (#7109 standalone app window open, reload while loading, close early)...")
            report["app_window_7109"] = rc2_extras.verify_app_window_7109(
                api=api,
                app_pid=int(cur_v2["app_pid"]),
            )
            row3._log(f"[h10x] Row 5c App window PASS: {json.dumps(report['app_window_7109'])}")

            row3._log("[h10x] Running 3.3.0rc3 Row 5d (#7167 4-page inner scroll + Settings overlay + upper-edge drag)...")
            report["appshell_scroll_7167"] = rc2_extras.verify_appshell_scroll_7167(
                api=api,
                app_pid=int(cur_v2["app_pid"]),
            )
            row3._log(f"[h10x] Row 5d AppShell #7167 PASS: {json.dumps(report['appshell_scroll_7167'])}")

        # Forced-fault checks (HANDOVER_FORCED_FAULT=1, required for rc45 List A.2 / #7003):
        #   Scenario A (skipped when PRE_7003=1): Forced code 2 (HandoverFailed) -> cleared during 30s pause -> App auto-retries by itself -> V2 up!
        #   Scenario B: Forced code 2 -> held past 30s pause (or 3s when PRE_7003=1) -> failure card -> click 'Try again' heals V2!
        #   Scenario C: Clean ordinary start (if HOPS==0) + ordinary non-update failed launch (service.lock held) -> click 'Try again' heals V2!
        if FORCED_FAULT:
            def _reset_to_v1(tag: str, cur_rt: str) -> dict[str, Any]:
                off = log_file.stat().st_size if log_file.is_file() else 0
                row3._invoke_back_from_agent_shell(
                    script_path, [row3.V2_LABEL, row3.V1_LABEL], base_invoke_env, cur_rt
                )
                rb = row3._wait_terminal(log_file, off, f"BACK ON {row3.V1_LABEL} ")
                if not rb["ok"]:
                    raise RuntimeError(f"{tag}_reset_to_v1_failed:{rb['last']}")
                return row3.verify_station_processes(
                    stage=f"{tag}_v1",
                    case_root=case_root,
                    avibe_home=avibe_home,
                    api=api,
                    expected_pkg_ver=v1_spec.package_version,
                    tracker=tracker,
                    check_clean_env=False,
                    driver_children=driver_children,
                )

            def _live_app_pid() -> int | None:
                c = row3.inspect_case_processes(case_root, tracker=tracker)
                if c.app_pids:
                    return int(sorted(c.app_pids)[-1])
                return None

            def _wait_boot_contains(boot_off: int, needle: str, timeout: float = 120.0) -> tuple[bool, str]:
                dl = time.monotonic() + timeout
                bnew = ""
                while time.monotonic() < dl:
                    if bootstrap_path.is_file():
                        bnew = bootstrap_path.read_bytes()[boot_off:].decode("utf-8", errors="replace")
                        if needle in bnew:
                            return True, bnew
                    time.sleep(0.2)
                return False, bnew

            def _wait_v2_ready(timeout: float = 90.0) -> tuple[bool, float]:
                t0 = time.monotonic()
                dl = t0 + timeout
                while time.monotonic() < dl:
                    try:
                        st_r, r_body = api.get_raw("/ready", timeout=1.5)
                        if st_r == 200 and r_body.get("ready") is True:
                            st_v, v_body = api.get_raw("/api/version", timeout=1.5)
                            if st_v == 200 and v_body.get("current") == v2_spec.package_version:
                                return True, round(time.monotonic() - t0, 2)
                    except Exception:
                        pass
                    time.sleep(0.3)
                return False, round(time.monotonic() - t0, 2)

            ff_a_rec: dict[str, Any] | None = None
            s_fa_up: dict[str, Any] | None = None
            if not PRE_7003:
                # ---- Scenario A: Forced exit code 2 -> clear within 1s -> App auto-retries after 30s pause! ----
                row3._log("[h10x] ===== FORCED FAULT A: Code 2 -> App auto-retries by itself (#7003) =====")
                s_fa = _reset_to_v1("ff_a", s_v2_reopened["desktop_runtime_id"]) if s_v2_reopened else s_v1
                blocker_a = _start_code2_handover_fault(avibe_home, s_fa["desktop_runtime_id"], int(s_fa["service_pid"]))
                try:
                    boot_off_a = bootstrap_path.stat().st_size if bootstrap_path.is_file() else 0
                    row3.gate._trigger_self_update_install(
                        v1_spec, v2_spec, plan["check_action"], s_fa["app_pid"], status_path, channel_path
                    )
                    hit_code2_a, bnew_a = _wait_boot_contains(boot_off_a, 'outcome="HandoverFailed"', timeout=120.0)
                    if not hit_code2_a:
                        hit_code2_a = 'exit="exit status: 2"' in bnew_a
                finally:
                    blocker_a_out = _stop_proc(blocker_a)

                ho_a, _ = _read_handover_json(avibe_home)
                # Do NOT click or relaunch — wait for #7003's 30s pause + automatic second start!
                auto_ok_a, auto_s_a = _wait_v2_ready(timeout=90.0)
                if auto_ok_a:
                    s_fa_up = row3.verify_station_processes(
                        stage="ff_a_after_auto_retry",
                        case_root=case_root,
                        avibe_home=avibe_home,
                        api=api,
                        expected_pkg_ver=v2_spec.package_version,
                        tracker=tracker,
                        check_clean_env=False,
                        driver_children=driver_children,
                    )
                bnew_a_full = (
                    bootstrap_path.read_bytes()[boot_off_a:].decode("utf-8", errors="replace")
                    if bootstrap_path.is_file()
                    else ""
                )
                ff_a_rec = {
                    "hit_code2_handover_failed": hit_code2_a,
                    "blocker_out": blocker_a_out,
                    "desktop_handover_json": ho_a,
                    "auto_retry_recovered": auto_ok_a,
                    "auto_retry_seconds": auto_s_a,
                    "version": s_fa_up["version"] if s_fa_up else None,
                    "bootstrap_lines": [ln for ln in bnew_a_full.splitlines() if ln.strip()][-30:],
                }
                row3._log(f"[h10x] FORCED FAULT A RESULT: {json.dumps(ff_a_rec, indent=2)}")
                if not (hit_code2_a and auto_ok_a):
                    report["forced_fault_a"] = ff_a_rec
                    raise RuntimeError(f"forced_fault_a_failed:hit_code2={hit_code2_a},auto_ok={auto_ok_a}")

            # ---- Scenario B: Forced code 2 -> held past 30s pause (2nd try abstains) -> click Try again heals! ----
            row3._log("[h10x] ===== FORCED FAULT B: Code 2 + 2nd try fails -> click Try again heals =====")
            if s_fa_up is not None:
                s_fb = _reset_to_v1("ff_b", s_fa_up["desktop_runtime_id"])
            elif s_v2_reopened is not None:
                s_fb = _reset_to_v1("ff_b", s_v2_reopened["desktop_runtime_id"])
            else:
                s_fb = s_v1
            blocker_b = _start_code2_handover_fault(avibe_home, s_fb["desktop_runtime_id"], int(s_fb["service_pid"]))
            try:
                boot_off_b = bootstrap_path.stat().st_size if bootstrap_path.is_file() else 0
                row3.gate._trigger_self_update_install(
                    v1_spec, v2_spec, plan["check_action"], s_fb["app_pid"], status_path, channel_path
                )
                hit_code2_b, bnew_b = _wait_boot_contains(boot_off_b, 'outcome="HandoverFailed"', timeout=120.0)
                if not hit_code2_b:
                    hit_code2_b = 'exit="exit status: 2"' in bnew_b
                # Hold lock + dummy survivor PAST #7003's 30s pause so post_pause_retry_state() returns Abstain!
                time.sleep(3.0 if PRE_7003 else 36.0)
            finally:
                blocker_b_out = _stop_proc(blocker_b)

            time.sleep(2.0)
            ff_b_view = _inspect_user_visible_state(
                home=home, avibe_home=avibe_home, api=api,
                status_path=status_path, bootstrap_path=bootstrap_path, boot_off=boot_off_b,
            )
            ho_b, _ = _read_handover_json(avibe_home)
            boot_before_click_b = bootstrap_path.stat().st_size if bootstrap_path.is_file() else 0
            click_b = _click_try_again_button(
                row3.EVIDENCE_DIR / "forced-code2-try-again.png",
                app_pid=_live_app_pid(),
            )
            ta_ok_b, ta_s_b = _wait_v2_ready(timeout=75.0)
            s_fb_up = None
            if ta_ok_b:
                s_fb_up = row3.verify_station_processes(
                    stage="ff_b_after_try_again",
                    case_root=case_root,
                    avibe_home=avibe_home,
                    api=api,
                    expected_pkg_ver=v2_spec.package_version,
                    tracker=tracker,
                    check_clean_env=False,
                    driver_children=driver_children,
                )
            bnew_b_click = (
                bootstrap_path.read_bytes()[boot_before_click_b:].decode("utf-8", errors="replace")
                if bootstrap_path.is_file()
                else ""
            )
            ff_b_rec = {
                "hit_code2_handover_failed": hit_code2_b,
                "blocker_out": blocker_b_out,
                "desktop_handover_json": ho_b,
                "down_before_click": ff_b_view["health_http"] is None,
                "user_visible_state": ff_b_view,
                "click_try_again": click_b,
                "try_again_recovered": ta_ok_b,
                "try_again_seconds": ta_s_b,
                "version": s_fb_up["version"] if s_fb_up else None,
                "bootstrap_lines_after_click": [ln for ln in bnew_b_click.splitlines() if ln.strip()][-20:],
            }
            row3._log(f"[h10x] FORCED FAULT B RESULT: {json.dumps(ff_b_rec, indent=2)}")
            if not (hit_code2_b and ff_b_view["health_http"] is None and click_b.get("ok") and ta_ok_b):
                if ff_a_rec is not None:
                    report["forced_fault_a"] = ff_a_rec
                report["forced_fault_b"] = ff_b_rec
                raise RuntimeError(
                    f"forced_fault_b_failed:code2={hit_code2_b},down={ff_b_view['health_http'] is None},"
                    f"click={click_b.get('ok')},recovered={ta_ok_b}"
                )

            if HOPS == 0:
                t_reopen0 = time.monotonic()
                reopen_quit_s = _quit_and_reopen_app(
                    app_dest=app_dest,
                    case_root=case_root,
                    desktop_env=desktop_env,
                    owned_pids=owned_pids,
                    tracker=tracker,
                    driver_children=driver_children,
                )
                s_v2_reopened = row3.verify_station_processes(
                    stage="final_v2_quit_and_reopen",
                    case_root=case_root,
                    avibe_home=avibe_home,
                    api=api,
                    expected_pkg_ver=v2_spec.package_version,
                    tracker=tracker,
                    check_clean_env=False,
                    driver_children=driver_children,
                )
                report["final_app_quit_reopen"] = {
                    "ok": True,
                    "quit_relaunch_s": reopen_quit_s,
                    "total_ready_s": round(time.monotonic() - t_reopen0, 2),
                    "version": s_v2_reopened["version"],
                }
                row3._log(f"[h10x] Ordinary clean App quit+reopen PASS: {report['final_app_quit_reopen']}")

            # ---- Scenario C: Ordinary failed launch (no update, lock held) -> click Try again heals! ----
            row3._log("[h10x] ===== FORCED FAULT C: Ordinary failed launch -> click Try again heals =====")
            # Stop current V2 App + service + ui cleanly so ordinary launch hits held external lock
            census_c = row3.inspect_case_processes(case_root, tracker=tracker)
            for pid in (*census_c.app_pids, *census_c.service_pids, *census_c.ui_pids):
                try:
                    os.kill(pid, 15)
                except OSError:
                    pass
            row3.wait_until(
                lambda: (
                    len(row3.inspect_case_processes(case_root, tracker=tracker).app_pids) == 0
                    and len(row3.inspect_case_processes(case_root, tracker=tracker).service_pids) == 0
                    and not row3.inspect_service_lock(avibe_home).get("locked")
                ),
                timeout=25.0,
                interval=0.2,
                label="ff_c_lock_free",
            )
            blocker_c = _start_service_lock_fault_blocker(avibe_home)
            try:
                blocker_c.stdout.readline()  # wait for LOCKED
                boot_off_c = bootstrap_path.stat().st_size if bootstrap_path.is_file() else 0
                app_bin = app_dest / "Contents" / "MacOS" / "avibe-desktop"
                proc_c = subprocess.Popen(
                    [str(app_bin)],
                    cwd=case_root,
                    env=desktop_env,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    start_new_session=True,
                )
                owned_pids.add(proc_c.pid)
                tracker.observe(proc_c.pid)
                driver_children.append(proc_c)
                hit_fail_c, bnew_c_fail = _wait_boot_contains(boot_off_c, 'outcome="Failed"', timeout=60.0)
                time.sleep(2.0)
            finally:
                blocker_c_out = _stop_proc(blocker_c)

            time.sleep(1.5)
            ff_c_view = _inspect_user_visible_state(
                home=home, avibe_home=avibe_home, api=api,
                status_path=status_path, bootstrap_path=bootstrap_path, boot_off=boot_off_c,
            )
            boot_before_click_c = bootstrap_path.stat().st_size if bootstrap_path.is_file() else 0
            click_c = _click_try_again_button(
                row3.EVIDENCE_DIR / "ordinary-try-again.png",
                app_pid=_live_app_pid() or proc_c.pid,
            )
            ta_ok_c, ta_s_c = _wait_v2_ready(timeout=75.0)
            s_fc_up = None
            if ta_ok_c:
                s_fc_up = row3.verify_station_processes(
                    stage="ff_c_after_ordinary_try_again",
                    case_root=case_root,
                    avibe_home=avibe_home,
                    api=api,
                    expected_pkg_ver=v2_spec.package_version,
                    tracker=tracker,
                    check_clean_env=False,
                    driver_children=driver_children,
                )
            bnew_c_click = (
                bootstrap_path.read_bytes()[boot_before_click_c:].decode("utf-8", errors="replace")
                if bootstrap_path.is_file()
                else ""
            )
            ff_c_rec = {
                "hit_ordinary_fail": hit_fail_c,
                "no_handover_pause_on_ordinary_fail": ("HandoverFailed" not in bnew_c_fail and "hand_over=\"true\"" not in bnew_c_fail),
                "blocker_out": blocker_c_out,
                "down_before_click": ff_c_view["health_http"] is None,
                "click_try_again": click_c,
                "try_again_recovered": ta_ok_c,
                "try_again_seconds": ta_s_c,
                "version": s_fc_up["version"] if s_fc_up else None,
                "bootstrap_lines_after_click": [ln for ln in bnew_c_click.splitlines() if ln.strip()][-20:],
            }
            row3._log(f"[h10x] FORCED FAULT C RESULT: {json.dumps(ff_c_rec, indent=2)}")
            if ff_a_rec is not None:
                report["forced_fault_a"] = ff_a_rec
            report["forced_fault_b"] = ff_b_rec
            report["forced_fault_c"] = ff_c_rec
            if not (hit_fail_c and click_c.get("ok") and ta_ok_c):
                raise RuntimeError(
                    f"forced_fault_c_failed:fail={hit_fail_c},click={click_c.get('ok')},recovered={ta_ok_c}"
                )

        passed = sum(1 for h in report["hops"] if h["outcome"] == "ready")
        failed = sum(1 for h in report["hops"] if h["outcome"] == "handover_failed")
        recovered = sum(1 for h in report["hops"] if h.get("reopen_recovered") is True)
        unknown_hops = sum(1 for h in report["hops"] if (h.get("watcher") or {}).get("unknown_sightings_count", 0) > 0)
        fresh_ho_hops = sum(1 for h in report["hops"] if h.get("desktop_handover_json_fresh") is True)
        report["summary"] = {
            "total_hops": len(report["hops"]),
            "passed_first_try": passed,
            "handover_failed_count": failed,
            "reopen_recovered_count": recovered,
            "hops_seeing_unknown_role_in_watcher": unknown_hops,
            "hops_with_fresh_desktop_handover_json": fresh_ho_hops,
            "final_app_quit_reopen_ok": report["final_app_quit_reopen"]["ok"],
            **(
                {"tzlocal_cron_task_ok": bool((report.get("tzlocal_cron_task") or {}).get("ok"))}
                if VERIFY_CRON_TASK
                else {}
            ),
        }
        report["ok"] = True
        row3._log(f"[h10x] DONE: {json.dumps(report['summary'])}")
        return 0
    except Exception as exc:
        report["error"] = repr(exc)
        row3._log(f"[h10x] FATAL: {exc!r}")
        return 1
    finally:
        upstream.close()
        for name, path in (
            ("bootstrap.log", bootstrap_path),
            ("vibe_remote.log", avibe_home / "logs" / "vibe_remote.log"),
            ("vibe_ui.log", avibe_home / "logs" / "vibe_ui.log"),
            ("back.log", home / "Library" / "Caches" / "avibe-row6-back" / "back.log"),
        ):
            if path.is_file():
                (row3.EVIDENCE_DIR / f"tail-{name}").write_text(
                    "\n".join(path.read_text(encoding="utf-8", errors="replace").splitlines()[-300:]),
                    encoding="utf-8",
                )
        (row3.EVIDENCE_DIR / "handover-10x.json").write_text(
            json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
        print(json.dumps(report["summary"] or {"error": report["error"]}, indent=2), flush=True)
        try:
            row3.gate._cleanup_rollback_row(
                f"h10x_{row3.V1_LABEL}_{row3.V2_LABEL}",
                case_root,
                home,
                [v2_ref["manifest"], v1_ref["manifest"]],
                desktop_env,
                owned_pids,
            )
        except Exception:
            pass


if __name__ == "__main__":
    raise SystemExit(main())
