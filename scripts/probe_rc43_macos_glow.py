#!/usr/bin/env python3
"""Hosted macos-26 WKWebView visual proof for #6980 on signed rc43 Avibe.app.

Runs ONLY on GitHub-hosted Apple Silicon macOS runners (never on the owner's Mac).
Verifies signed/notarized rc43 DMG + Avibe.app, launches it against an isolated
HOME/AVIBE_HOME, seeds 25 unread Inbox sessions via the app's own bundled runtime,
and captures 4 real macOS WKWebView screenshots WHILE SCROLLING:
  1. settings-dark-scrolling.png   (Settings -> General, Dark, mid-scroll)
  2. console-dark-scrolling.png    (Console -> Inbox, Dark, mid-scroll)
  3. settings-light-scrolling.png  (Settings -> General, Light, mid-scroll)
  4. console-light-scrolling.png   (Console -> Inbox, Light, mid-scroll)
"""
from __future__ import annotations

import hashlib
from http.client import HTTPConnection, HTTPException
import json
import os
from pathlib import Path
import platform
import plistlib
import re
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts import macos_ax_helper as ax_helper  # noqa: E402

REPO = "avibe-bot/avibe"
TAG = os.environ.get("RC43_TAG", "gh-v3.2.15rc43")
DMG_NAME = os.environ.get("RC43_DMG", "Avibe_3.2.15-rc.43_aarch64-apple-darwin.dmg")
DMG_SHA256 = os.environ.get(
    "RC43_DMG_SHA256",
    "98ef116c73af146254f88ae000450c7caf186fdb830fc1e490ff698e89d6aa3e",
)
EXPECTED_VERSION = os.environ.get("RC43_VERSION", "3.2.15rc43")
EXPECTED_BUNDLE_VERSION = os.environ.get("RC43_BUNDLE_VERSION", "3.2.15-rc.43")
PORT = 5123

SWIFT_WINDOW_INFO = r"""
import CoreGraphics
import Foundation

guard CommandLine.arguments.count >= 2, let targetPid = Int32(CommandLine.arguments[1]) else {
    fputs("usage: pid\n", stderr)
    exit(2)
}
let opts: CGWindowListOption = [.optionOnScreenOnly, .excludeDesktopElements]
let list = CGWindowListCopyWindowInfo(opts, kCGNullWindowID) as? [[String: Any]] ?? []
var best: [String: Any]? = nil
var bestArea: Double = 0
for w in list {
    let pid = (w[kCGWindowOwnerPID as String] as? NSNumber)?.int32Value ?? -1
    if pid != targetPid { continue }
    let layer = (w[kCGWindowLayer as String] as? NSNumber)?.intValue ?? -1
    if layer != 0 { continue }
    guard let bounds = w[kCGWindowBounds as String] as? [String: Any] else { continue }
    let bw = (bounds["Width"] as? NSNumber)?.doubleValue ?? 0
    let bh = (bounds["Height"] as? NSNumber)?.doubleValue ?? 0
    let area = bw * bh
    if area > bestArea {
        bestArea = area
        best = [
            "window_id": (w[kCGWindowNumber as String] as? NSNumber)?.intValue ?? 0,
            "x": (bounds["X"] as? NSNumber)?.doubleValue ?? 0,
            "y": (bounds["Y"] as? NSNumber)?.doubleValue ?? 0,
            "w": bw,
            "h": bh,
            "name": (w[kCGWindowName as String] as? String) ?? "",
        ]
    }
}
if let b = best, let data = try? JSONSerialization.data(withJSONObject: b) {
    print(String(data: data, encoding: .utf8)!)
} else {
    print("{}")
}
"""

SWIFT_SMOOTH_SCROLL = r"""
import CoreGraphics
import Foundation

// args: x y deltaY ticks intervalMs
guard CommandLine.arguments.count >= 6,
      let x = Double(CommandLine.arguments[1]),
      let y = Double(CommandLine.arguments[2]),
      let deltaY = Int32(CommandLine.arguments[3]),
      let ticks = Int(CommandLine.arguments[4]),
      let intervalMs = UInt32(CommandLine.arguments[5])
else {
    fputs("usage: x y deltaY ticks intervalMs\n", stderr)
    exit(2)
}

let pt = CGPoint(x: x, y: y)
if let move = CGEvent(mouseEventSource: nil, mouseType: .mouseMoved, mouseCursorPosition: pt, mouseButton: .left) {
    move.post(tap: .cghidEventTap)
}
usleep(60_000)

for _ in 0..<ticks {
    if let move = CGEvent(mouseEventSource: nil, mouseType: .mouseMoved, mouseCursorPosition: pt, mouseButton: .left) {
        move.post(tap: .cghidEventTap)
    }
    if let ev = CGEvent(scrollWheelEvent2Source: nil, units: .pixel, wheelCount: 1, wheel1: deltaY, wheel2: 0, wheel3: 0) {
        ev.post(tap: .cghidEventTap)
    }
    usleep(intervalMs * 1000)
}
"""

SWIFT_RESIZE_WINDOW = r"""
import ApplicationServices
import Foundation

// args: pid x y w h
guard CommandLine.arguments.count >= 6,
      let pid = Int32(CommandLine.arguments[1]),
      let x = Double(CommandLine.arguments[2]),
      let y = Double(CommandLine.arguments[3]),
      let w = Double(CommandLine.arguments[4]),
      let h = Double(CommandLine.arguments[5])
else { exit(2) }

let app = AXUIElementCreateApplication(pid)
var winsObj: CFTypeRef?
let err = AXUIElementCopyAttributeValue(app, kAXWindowsAttribute as CFString, &winsObj)
if err == .success, let wins = winsObj as? [AXUIElement], let win = wins.first {
    var pt = CGPoint(x: x, y: y)
    if let posVal = AXValueCreate(.cgPoint, &pt) {
        AXUIElementSetAttributeValue(win, kAXPositionAttribute as CFString, posVal)
    }
    var sz = CGSize(width: w, height: h)
    if let szVal = AXValueCreate(.cgSize, &sz) {
        AXUIElementSetAttributeValue(win, kAXSizeAttribute as CFString, szVal)
    }
    print("resized")
} else {
    print("no_window")
}
"""

SEED_INBOX_CODE = r"""
import json, os
from datetime import datetime, timedelta, timezone
from core.bots import BotService
from storage import messages_service as svc, projects_service, workbench_sessions_service as sessions
from storage.db import get_cached_sqlite_engine

engine = get_cached_sqlite_engine()
now = datetime.now(timezone.utc)

with BotService() as bots:
    bots.ensure_main_bot()

ws_dir = os.path.join(os.environ["AVIBE_HOME"], "glow-check-ws")
os.makedirs(ws_dir, exist_ok=True)

with engine.begin() as conn:
    projects = projects_service.list_projects(conn)
    if projects:
        scope_id = projects[0]["scope_id"]
    else:
        proj = projects_service.create_project(conn, ws_dir, display_name="Glow Check Workspace")
        scope_id = proj["scope_id"]

    created = []
    for idx in range(1, 26):
        ts_u = (now - timedelta(minutes=idx * 2, seconds=15)).isoformat()
        ts_a = (now - timedelta(minutes=idx * 2)).isoformat()
        sid = sessions.create_session(
            conn,
            scope_id=scope_id,
            agent_backend="claude",
            agent_name="claude",
            title=f"Glow Scroll Check Row {idx:02d}",
            visibility="foreground",
        )["id"]
        u_row = svc.append(
            conn,
            scope_id=scope_id,
            session_id=sid,
            platform="avibe",
            author="user",
            message_type="user",
            text=f"Scroll verification prompt {idx:02d}",
        )
        a_row = svc.append(
            conn,
            scope_id=scope_id,
            session_id=sid,
            platform="avibe",
            author="agent",
            message_type="result",
            text=f"Scroll verification reply {idx:02d} — confirming smooth desktop console glow in macOS WKWebView",
        )
        conn.exec_driver_sql("UPDATE messages SET created_at = ? WHERE id = ?", (ts_u, u_row["id"]))
        conn.exec_driver_sql("UPDATE messages SET created_at = ? WHERE id = ?", (ts_a, a_row["id"]))
        conn.exec_driver_sql("UPDATE agent_sessions SET created_at = ?, updated_at = ? WHERE id = ?", (ts_u, ts_a, sid))
        created.append(sid)

print(json.dumps({"seeded_unread_sessions": len(created), "scope_id": scope_id}))
"""


def run_cmd(argv: list[str], *, timeout: int = 120, check: bool = True, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        argv,
        check=check,
        timeout=timeout,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
    )


def compile_swift_helper(src: str, out_bin: Path) -> Path:
    src_path = out_bin.with_suffix(".swift")
    src_path.write_text(src, encoding="utf-8")
    res = run_cmd(["/usr/bin/swiftc", "-O", str(src_path), "-o", str(out_bin)], timeout=120)
    if res.returncode != 0:
        raise RuntimeError(f"swiftc failed: {res.stderr}")
    return out_bin


def occupied() -> bool:
    with socket.socket() as sock:
        sock.settimeout(1)
        return sock.connect_ex(("127.0.0.1", PORT)) == 0


def local_json(path: str) -> dict[str, Any]:
    conn = HTTPConnection("127.0.0.1", PORT, timeout=2)
    try:
        conn.request("GET", path)
        resp = conn.getresponse()
        if resp.status == 200:
            body = json.loads(resp.read(65536))
            if isinstance(body, dict):
                return body
    except (OSError, HTTPException, ValueError):
        pass
    finally:
        conn.close()
    return {}


def wait_for(probe, seconds: float, desc: str) -> Any:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        res = probe()
        if res:
            return res
        time.sleep(0.5)
    raise TimeoutError(f"Timed out waiting for: {desc}")


def find_bundled_python(home: Path, manifest: dict[str, Any]) -> Path:
    runtime_root = home / "Library/Application Support/bot.avibe.desktop/runtime/trees.noindex"
    runtime_id = manifest["archive_sha256"]
    version_dir = runtime_root / manifest["runtime_version"]
    for slot in (runtime_id[:16], runtime_id[:16] + "-repair"):
        tree = (version_dir / slot).resolve()
        py = (tree / manifest["python_entrypoint"]).resolve()
        if py.is_file() and (tree / ".avibe-runtime.json").is_file():
            return py
    raise FileNotFoundError(f"Bundled runtime python not found under {version_dir}")


def walk_nodes_rich(pid: int, *, max_depth: int = 28, max_nodes: int = 1600) -> list[dict[str, Any]]:
    """Walk AX tree collecting child AXStaticText labels on links/radios/buttons too."""
    rt = ax_helper._rt()
    app_el = int(rt.ax.AXUIElementCreateApplication(pid))
    if not app_el:
        return []
    pairs = rt.walk_with_refs(app_el, max_depth=max_depth, max_nodes=max_nodes)
    rich: list[dict[str, Any]] = []
    try:
        for node, el in pairs:
            labels = list(node.labels)
            if node.role in {"AXLink", "AXRadioButton", "AXButton", "AXPopUpButton", "AXGroup"} and not labels:
                err_c, ch_ref = rt.copy_attr(el, "AXChildren")
                if err_c == 0 and ch_ref:
                    try:
                        if rt.cf.CFGetTypeID(ch_ref) == rt.arr_tid:
                            for idx in range(min(8, rt.cf.CFArrayGetCount(ch_ref))):
                                ch = int(rt.cf.CFArrayGetValueAtIndex(ch_ref, idx))
                                if ch and rt.cf.CFGetTypeID(ch) == rt.el_tid:
                                    for k in ("AXValue", "AXTitle", "AXDescription"):
                                        if val := rt.copy_str_attr(ch, k):
                                            labels.append(val)
                    finally:
                        rt.cf.CFRelease(ch_ref)
            rich.append({
                "role": node.role,
                "subrole": node.subrole,
                "depth": node.depth,
                "in_web_area": node.in_web_area,
                "labels": labels,
                "frame": node.frame,
                "actions": list(node.actions),
                "ref": el,
            })
        # Extract data and perform any immediate inspection before releasing refs
        return [
            {k: v for k, v in item.items() if k != "ref"}
            for item in rich
        ]
    finally:
        for _node, ref in pairs:
            rt.cf.CFRelease(ref)
        rt.cf.CFRelease(app_el)


def find_node(
    nodes: list[dict[str, Any]],
    *,
    label_exact: tuple[str, ...] = (),
    label_substr: tuple[str, ...] = (),
    roles: frozenset[str] | None = None,
    in_web_area: bool = True,
    require_frame: bool = True,
) -> dict[str, Any] | None:
    exact_low = {s.lower() for s in label_exact}
    sub_low = tuple(s.lower() for s in label_substr)
    for n in nodes:
        if in_web_area and not n["in_web_area"]:
            continue
        if roles is not None and n["role"] not in roles:
            continue
        if require_frame:
            fr = n["frame"]
            if not fr or fr[2] <= 1 or fr[3] <= 1:
                continue
        lbls = [str(x).strip().lower() for x in n["labels"] if str(x).strip()]
        if not lbls:
            continue
        if exact_low and any(l in exact_low for l in lbls):
            return n
        if sub_low and any(any(sub in l for sub in sub_low) for l in lbls):
            return n
    return None


def click_node_by_match(
    pid: int,
    *,
    label_exact: tuple[str, ...] = (),
    label_substr: tuple[str, ...] = (),
    roles: frozenset[str] | None = None,
    timeout: float = 20.0,
    desc: str = "",
) -> dict[str, Any]:
    ax_helper.activate_app(pid)
    time.sleep(0.3)
    deadline = time.monotonic() + timeout
    last_nodes: list[dict[str, Any]] = []
    while time.monotonic() < deadline:
        nodes = walk_nodes_rich(pid)
        last_nodes = nodes
        target = find_node(
            nodes,
            label_exact=label_exact,
            label_substr=label_substr,
            roles=roles,
            in_web_area=True,
            require_frame=True,
        )
        if target is not None:
            x, y, w, h = target["frame"]
            cx, cy = x + w / 2.0, y + h / 2.0
            ax_helper.activate_app(pid)
            time.sleep(0.15)
            ax_helper._rt().cgevent_click(cx, cy)
            time.sleep(0.6)
            return {"clicked": True, "desc": desc, "role": target["role"], "labels": target["labels"], "point": [cx, cy]}
        time.sleep(0.6)
    sample = [
        {"role": n["role"], "labels": n["labels"], "frame": n["frame"]}
        for n in last_nodes
        if n["in_web_area"] and n["labels"]
    ][:60]
    raise RuntimeError(f"AX target not found ({desc}): exact={label_exact} substr={label_substr} sample={json.dumps(sample, ensure_ascii=False)}")


def get_window_info(win_bin: Path, pid: int) -> dict[str, Any]:
    res = run_cmd([str(win_bin), str(pid)], timeout=15)
    return json.loads(res.stdout.strip() or "{}")


def capture_window(win: dict[str, Any], out_png: Path) -> dict[str, Any]:
    wid = int(win.get("window_id") or 0)
    attempts: list[dict[str, Any]] = []
    if wid > 0:
        res = run_cmd(["/usr/sbin/screencapture", "-x", "-o", "-l", str(wid), str(out_png)], check=False, timeout=20)
        attempts.append({"mode": "window_id", "wid": wid, "rc": res.returncode, "stderr": res.stderr.strip()})
        if res.returncode == 0 and out_png.is_file() and out_png.stat().st_size > 2000:
            return {"mode": "window_id", "wid": wid, "bytes": out_png.stat().st_size, "attempts": attempts}
    x, y, w, h = int(win.get("x", 0)), int(win.get("y", 0)), int(win.get("w", 1280)), int(win.get("h", 800))
    res = run_cmd(["/usr/sbin/screencapture", "-x", "-R", f"{x},{y},{w},{h}", str(out_png)], check=False, timeout=20)
    attempts.append({"mode": "rect", "rect": [x, y, w, h], "rc": res.returncode, "stderr": res.stderr.strip()})
    if res.returncode == 0 and out_png.is_file() and out_png.stat().st_size > 2000:
        return {"mode": "rect", "bytes": out_png.stat().st_size, "attempts": attempts}
    res = run_cmd(["/usr/sbin/screencapture", "-x", str(out_png)], check=False, timeout=20)
    attempts.append({"mode": "fullscreen", "rc": res.returncode, "stderr": res.stderr.strip()})
    if res.returncode == 0 and out_png.is_file() and out_png.stat().st_size > 2000:
        return {"mode": "fullscreen", "bytes": out_png.stat().st_size, "attempts": attempts}
    raise RuntimeError(f"screencapture failed: {attempts}")


def smooth_scroll_and_capture(
    *,
    pid: int,
    win_bin: Path,
    scroll_bin: Path,
    out_png: Path,
    anchor_substr: tuple[str, ...],
    scroll_delta_per_tick: int = -30,
    ticks: int = 24,
    interval_ms: int = 35,
    capture_delay_s: float = 0.42,
) -> dict[str, Any]:
    """Scroll continuously inside the right <main> pane and snap mid-scroll."""
    ax_helper.activate_app(pid)
    time.sleep(0.3)
    win = get_window_info(win_bin, pid)
    if not win or not win.get("w"):
        raise RuntimeError(f"No visible Avibe window for pid={pid}: {win}")

    nodes_before = walk_nodes_rich(pid)
    anchor_before = find_node(nodes_before, label_substr=anchor_substr, in_web_area=True, require_frame=True)
    y_before = anchor_before["frame"][1] if anchor_before else None

    # Target inside right <main> content area (well clear of 240px left sidebar & top bar)
    sx = win["x"] + max(340.0, win["w"] * 0.62)
    sy = win["y"] + win["h"] * 0.52

    scroll_err: list[str] = []

    def _do_scroll() -> None:
        try:
            r = run_cmd(
                [str(scroll_bin), f"{sx:.1f}", f"{sy:.1f}", str(scroll_delta_per_tick), str(ticks), str(interval_ms)],
                check=False,
                timeout=30,
            )
            if r.returncode != 0:
                scroll_err.append(f"rc={r.returncode} stderr={r.stderr}")
        except Exception as exc:
            scroll_err.append(repr(exc))

    th = threading.Thread(target=_do_scroll, daemon=True)
    th.start()
    # Wait ~420ms (~11-12 ticks = ~330px scrolled, STILL mid-scroll while ticks 12..24 run!)
    time.sleep(capture_delay_s)
    cap = capture_window(win, out_png)
    th.join(timeout=15)

    nodes_after = walk_nodes_rich(pid)
    anchor_after = find_node(nodes_after, label_substr=anchor_substr, in_web_area=True, require_frame=True)
    y_after = anchor_after["frame"][1] if anchor_after else None

    # Inspect PNG dimensions & luminance via Pillow if installed, else sips
    png_meta: dict[str, Any] = {"file": out_png.name, "bytes": out_png.stat().st_size}
    try:
        from PIL import Image  # type: ignore

        with Image.open(out_png) as im:
            rgb = im.convert("RGB")
            w_px, h_px = rgb.size
            # Sample right-pane background strip (x 65%..95%, y 10%..90%)
            crop = rgb.crop((int(w_px * 0.65), int(h_px * 0.10), int(w_px * 0.95), int(h_px * 0.90)))
            pixels = list(crop.getdata())
            mean_luma = sum(0.2126 * r + 0.7152 * g + 0.0722 * b for r, g, b in pixels) / max(1, len(pixels))
            unique_colors = len(set(pixels[::25]))
            png_meta.update({"width": w_px, "height": h_px, "right_pane_mean_luma": round(mean_luma, 1), "sample_unique_colors": unique_colors})
    except Exception as exc:
        png_meta["pil_note"] = repr(exc)

    delta_y = (y_after - y_before) if (y_before is not None and y_after is not None) else None
    return {
        "window": win,
        "scroll_point": [round(sx, 1), round(sy, 1)],
        "anchor_before_y": y_before,
        "anchor_after_y": y_after,
        "scroll_delta_y": round(delta_y, 1) if delta_y is not None else None,
        "anchor_scrolled_out_of_view": (y_before is not None and y_after is None),
        "scroll_errors": scroll_err,
        "capture": cap,
        "png": png_meta,
    }


def scroll_back_to_top(pid: int, win_bin: Path, scroll_bin: Path) -> None:
    win = get_window_info(win_bin, pid)
    if not win or not win.get("w"):
        return
    sx = win["x"] + max(340.0, win["w"] * 0.62)
    sy = win["y"] + win["h"] * 0.52
    run_cmd([str(scroll_bin), f"{sx:.1f}", f"{sy:.1f}", "80", "22", "20"], check=False, timeout=20)
    time.sleep(0.4)


def main() -> int:
    if not (
        os.environ.get("GITHUB_ACTIONS") == "true"
        and os.environ.get("RUNNER_ENVIRONMENT") == "github-hosted"
        and platform.system() == "Darwin"
        and platform.machine() == "arm64"
    ):
        print("Refusing to run outside GitHub-hosted Apple Silicon macOS runner.", file=sys.stderr)
        return 2

    out_dir = Path(os.environ.get("GLOW_EVIDENCE_DIR") or Path(os.environ["RUNNER_TEMP"]) / "rc43-macos-glow-6980").resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    evidence: dict[str, Any] = {
        "tag": TAG,
        "dmg": DMG_NAME,
        "expected_sha256": DMG_SHA256,
        "expected_version": EXPECTED_VERSION,
        "macos_sw_vers": run_cmd(["/usr/bin/sw_vers"]).stdout.strip(),
        "uname_m": platform.machine(),
        "ax_trusted": ax_helper.is_ax_trusted(),
        "steps": {},
    }

    app_proc: subprocess.Popen[bytes] | None = None
    runtime_env: dict[str, str] | None = None
    bundled_py: Path | None = None
    manifest: dict[str, Any] | None = None

    with tempfile.TemporaryDirectory(prefix="rc43-macos-glow-", dir=os.environ.get("RUNNER_TEMP")) as tmp_s:
        root = Path(tmp_s).resolve()
        win_bin = compile_swift_helper(SWIFT_WINDOW_INFO, root / "win_info")
        scroll_bin = compile_swift_helper(SWIFT_SMOOTH_SCROLL, root / "smooth_scroll")
        resize_bin = compile_swift_helper(SWIFT_RESIZE_WINDOW, root / "resize_win")

        # 1. Download & verify signed/notarized rc43 DMG
        dmg = root / DMG_NAME
        gh_url = f"https://github.com/{REPO}/releases/download/{TAG}/{DMG_NAME}"
        run_cmd(["/usr/bin/curl", "-q", "-fsSL", "--proto", "=https", "--proto-redir", "=https", "--max-time", "180", "-o", str(dmg), gh_url], timeout=200)
        actual_sha = hashlib.sha256(dmg.read_bytes()).hexdigest()
        actual_bytes = dmg.stat().st_size
        evidence["actual_sha256"] = actual_sha
        evidence["actual_bytes"] = actual_bytes
        if actual_sha != DMG_SHA256:
            raise RuntimeError(f"DMG sha256 mismatch: {actual_sha} != {DMG_SHA256}")

        run_cmd(["/usr/bin/codesign", "--verify", "--strict", str(dmg)], timeout=90)
        run_cmd(["/usr/bin/xcrun", "stapler", "validate", str(dmg)], timeout=90)
        dmg_spctl = run_cmd(["/usr/sbin/spctl", "--assess", "--type", "open", "--context", "context:primary-signature", "--ignore-cache", "--no-cache", "-vvv", str(dmg)], timeout=90)
        assert "Notarized Developer ID" in (dmg_spctl.stdout + dmg_spctl.stderr), dmg_spctl.stdout + dmg_spctl.stderr

        mount = root / "mount"
        mount.mkdir()
        app = root / "Avibe.app"
        run_cmd(["/usr/bin/hdiutil", "attach", "-nobrowse", "-readonly", "-noautoopen", "-mountpoint", str(mount), str(dmg)], timeout=90)
        try:
            run_cmd(["/usr/bin/ditto", str(mount / "Avibe.app"), str(app)], timeout=120)
        finally:
            run_cmd(["/usr/bin/hdiutil", "detach", str(mount)], check=False, timeout=60)

        run_cmd(["/usr/bin/codesign", "--verify", "--deep", "--strict", str(app)], timeout=120)
        run_cmd(["/usr/bin/xcrun", "stapler", "validate", str(app)], timeout=90)
        app_spctl = run_cmd(["/usr/sbin/spctl", "--assess", "--type", "exec", "--ignore-cache", "--no-cache", "-vvv", str(app)], timeout=90)
        assert "Notarized Developer ID" in (app_spctl.stdout + app_spctl.stderr), app_spctl.stdout + app_spctl.stderr
        evidence["app_signed_and_notarized"] = True

        info = plistlib.loads((app / "Contents/Info.plist").read_bytes())
        manifest = json.loads((app / "Contents/Resources/runtime/runtime-manifest.json").read_bytes())
        runtime_id = manifest["archive_sha256"]
        executable = info["CFBundleExecutable"]
        binary = app / "Contents/MacOS" / executable
        evidence["bundle_version"] = info.get("CFBundleShortVersionString")
        evidence["binary_archs"] = run_cmd(["/usr/bin/lipo", "-archs", str(binary)]).stdout.strip()
        assert info.get("CFBundleShortVersionString") == EXPECTED_BUNDLE_VERSION, info

        # 2. Isolated HOME + AVIBE_HOME with setup_completed=true and English UI
        home = root / "home"
        state = root / "state"
        tmp_dir = root / "tmp"
        for p in (home, state, tmp_dir, state / "config"):
            p.mkdir(parents=True, exist_ok=True)
        from config.v2_config import V2Config
        cfg = V2Config.default()
        cfg.setup_completed = True
        cfg.language = "en"
        (state / "config/config.json").write_text(json.dumps(cfg._persisted_payload(), indent=2) + "\n", encoding="utf-8")

        env = {k: os.environ[k] for k in ("PATH", "LANG", "LOGNAME", "USER") if k in os.environ}
        env["HOME"] = str(home)
        env["AVIBE_HOME"] = str(state)
        env["TMPDIR"] = str(tmp_dir)
        runtime_env = env

        try:
            assert not occupied(), f"Port {PORT} already occupied"
            app_proc = subprocess.Popen(
                [str(binary)],
                env=env,
                cwd=root,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            evidence["app_pid"] = app_proc.pid

            def _ready() -> bool:
                if app_proc.poll() is not None:
                    raise RuntimeError(f"Avibe.app exited early with rc={app_proc.returncode}")
                r = local_json("/ready")
                return (
                    r.get("product") == "avibe"
                    and r.get("ready") is True
                    and r.get("desktop_runtime_id") == runtime_id
                    and local_json("/health").get("status") == "ok"
                )

            wait_for(_ready, 180, "Avibe.app bundled runtime /ready")
            ver = local_json("/api/version")
            evidence["api_version"] = ver
            assert ver.get("current") == EXPECTED_VERSION and ver.get("managed_by") == "desktop", ver

            # 3. Seed 25 unread Inbox sessions via Avibe.app's OWN bundled runtime Python
            bundled_py = find_bundled_python(home, manifest)
            evidence["bundled_python"] = str(bundled_py)
            seed_res = run_cmd([str(bundled_py), "-I", "-B", "-c", SEED_INBOX_CODE], env=env, timeout=60, check=False)
            if seed_res.returncode != 0:
                raise RuntimeError(f"seed failed rc={seed_res.returncode} stdout={seed_res.stdout} stderr={seed_res.stderr}")
            evidence["seed"] = json.loads(seed_res.stdout.strip().splitlines()[-1])

            # 4. Wait for WKWebView AX tree and resize window cleanly to 1280x760
            def _web_ready() -> bool:
                ax_helper.activate_app(app_proc.pid)
                nodes = walk_nodes_rich(app_proc.pid)
                return any(n["in_web_area"] and n["labels"] for n in nodes)

            wait_for(_web_ready, 45, "WKWebView AX tree ready")
            time.sleep(2.0)
            resize_out = run_cmd([str(resize_bin), str(app_proc.pid), "0", "31", "1024", "720"], check=False).stdout.strip()
            time.sleep(0.8)
            evidence["window_resize"] = resize_out
            evidence["initial_window"] = get_window_info(win_bin, app_proc.pid)
            init_nodes = walk_nodes_rich(app_proc.pid)
            if find_node(init_nodes, label_substr=("Configuration repair required",), in_web_area=True, require_frame=False) is not None:
                raise RuntimeError("Unexpected Configuration repair required banner on fresh V2Config.default()")

            # ---- SHOT 1: Settings -> Dark (while scrolling) ----
            click_node_by_match(app_proc.pid, label_exact=("Settings",), label_substr=("Settings",), roles=frozenset({"AXLink", "AXButton"}), desc="open Settings (for Dark)")
            time.sleep(1.0)
            click_node_by_match(app_proc.pid, label_exact=("Dark",), roles=frozenset({"AXRadioButton", "AXButton", "AXStaticText"}), desc="select Dark theme")
            time.sleep(0.8)
            evidence["steps"]["settings_dark_scrolling"] = smooth_scroll_and_capture(
                pid=app_proc.pid,
                win_bin=win_bin,
                scroll_bin=scroll_bin,
                out_png=out_dir / "settings-dark-scrolling.png",
                anchor_substr=("Language", "Appearance"),
                scroll_delta_per_tick=-28,
                ticks=24,
                interval_ms=35,
                capture_delay_s=0.45,
            )

            # ---- SHOT 2: Console (/inbox) -> Dark (while scrolling) ----
            click_node_by_match(app_proc.pid, label_substr=("Back to Avibe",), roles=frozenset({"AXLink", "AXButton", "AXStaticText"}), desc="back from Settings (Dark)")
            time.sleep(0.8)
            click_node_by_match(app_proc.pid, label_substr=("Inbox",), roles=frozenset({"AXLink", "AXButton"}), desc="open Inbox (Dark)")
            wait_for(
                lambda: find_node(walk_nodes_rich(app_proc.pid), label_substr=("Glow Scroll Check Row 01", "Glow Scroll Check Row"), in_web_area=True) is not None,
                25,
                "seeded Inbox rows visible (Dark)",
            )
            time.sleep(0.8)
            evidence["steps"]["console_dark_scrolling"] = smooth_scroll_and_capture(
                pid=app_proc.pid,
                win_bin=win_bin,
                scroll_bin=scroll_bin,
                out_png=out_dir / "console-dark-scrolling.png",
                anchor_substr=("Glow Scroll Check Row 01", "Glow Scroll Check Row"),
                scroll_delta_per_tick=-32,
                ticks=26,
                interval_ms=35,
                capture_delay_s=0.45,
            )

            # ---- SHOT 3: Settings -> Light (while scrolling) ----
            click_node_by_match(app_proc.pid, label_exact=("Settings",), label_substr=("Settings",), roles=frozenset({"AXLink", "AXButton"}), desc="open Settings (for Light)")
            time.sleep(0.8)
            scroll_back_to_top(app_proc.pid, win_bin, scroll_bin)
            click_node_by_match(app_proc.pid, label_exact=("Light",), roles=frozenset({"AXRadioButton", "AXButton", "AXStaticText"}), desc="select Light theme")
            time.sleep(0.8)
            evidence["steps"]["settings_light_scrolling"] = smooth_scroll_and_capture(
                pid=app_proc.pid,
                win_bin=win_bin,
                scroll_bin=scroll_bin,
                out_png=out_dir / "settings-light-scrolling.png",
                anchor_substr=("Language", "Appearance"),
                scroll_delta_per_tick=-28,
                ticks=24,
                interval_ms=35,
                capture_delay_s=0.45,
            )

            # ---- SHOT 4: Console (/inbox) -> Light (while scrolling) ----
            click_node_by_match(app_proc.pid, label_substr=("Back to Avibe",), roles=frozenset({"AXLink", "AXButton", "AXStaticText"}), desc="back from Settings (Light)")
            time.sleep(0.8)
            # Ensure we are on Inbox and scrolled back to top before fresh mid-scroll capture
            if find_node(walk_nodes_rich(app_proc.pid), label_substr=("Glow Scroll Check Row",), in_web_area=True) is None:
                click_node_by_match(app_proc.pid, label_substr=("Inbox",), roles=frozenset({"AXLink", "AXButton"}), desc="open Inbox (Light)")
                time.sleep(1.0)
            scroll_back_to_top(app_proc.pid, win_bin, scroll_bin)
            wait_for(
                lambda: find_node(walk_nodes_rich(app_proc.pid), label_substr=("Glow Scroll Check Row 01", "Glow Scroll Check Row"), in_web_area=True) is not None,
                15,
                "seeded Inbox top row visible after scroll-up (Light)",
            )
            time.sleep(0.5)
            evidence["steps"]["console_light_scrolling"] = smooth_scroll_and_capture(
                pid=app_proc.pid,
                win_bin=win_bin,
                scroll_bin=scroll_bin,
                out_png=out_dir / "console-light-scrolling.png",
                anchor_substr=("Glow Scroll Check Row 01", "Glow Scroll Check Row"),
                scroll_delta_per_tick=-32,
                ticks=26,
                interval_ms=35,
                capture_delay_s=0.45,
            )

            # Sanity-check Dark vs Light luminance separation and genuine scroll movement
            s_dark = evidence["steps"]["settings_dark_scrolling"]
            s_light = evidence["steps"]["settings_light_scrolling"]
            c_dark = evidence["steps"]["console_dark_scrolling"]
            c_light = evidence["steps"]["console_light_scrolling"]
            for name, st, expect_dark in (
                ("settings_dark_scrolling", s_dark, True),
                ("console_dark_scrolling", c_dark, True),
                ("settings_light_scrolling", s_light, False),
                ("console_light_scrolling", c_light, False),
            ):
                scrolled = st["anchor_scrolled_out_of_view"] or (st["scroll_delta_y"] is not None and st["scroll_delta_y"] <= -40)
                if not scrolled:
                    raise RuntimeError(f"{name} did not scroll enough: {st}")
                luma = st["png"].get("right_pane_mean_luma")
                if expect_dark and not (isinstance(luma, (int, float)) and luma < 80):
                    raise RuntimeError(f"{name} expected Dark theme (luma<80), got {luma}")
                if not expect_dark and not (isinstance(luma, (int, float)) and luma > 180):
                    raise RuntimeError(f"{name} expected Light theme (luma>180), got {luma}")
            evidence["ok"] = True
        except Exception as exc:
            evidence["ok"] = False
            evidence["error"] = repr(exc)
            if app_proc is not None and app_proc.poll() is None:
                try:
                    w = get_window_info(win_bin, app_proc.pid)
                    if w:
                        capture_window(w, out_dir / "failure-screen.png")
                    nodes = walk_nodes_rich(app_proc.pid)
                    (out_dir / "failure-ax-dump.json").write_text(
                        json.dumps([n for n in nodes if n["labels"]][:120], ensure_ascii=False, indent=2),
                        encoding="utf-8",
                    )
                except Exception:
                    pass
            raise
        finally:
            if app_proc is not None and app_proc.poll() is None:
                app_proc.terminate()
                try:
                    app_proc.wait(timeout=15)
                except subprocess.TimeoutExpired:
                    app_proc.kill()
                    app_proc.wait(timeout=5)
            if bundled_py is not None and manifest is not None and runtime_env is not None:
                subprocess.run(
                    [str(bundled_py), "-I", "-B", "-m", "vibe", "stop", "--expect-runtime-id", manifest["archive_sha256"]],
                    env=runtime_env,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    check=False,
                    timeout=60,
                )
            (out_dir / "evidence.json").write_text(json.dumps(evidence, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            print(json.dumps(evidence, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
