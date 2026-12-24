"""Hosted macOS signed-Desktop standing gate: relaunches (`a`) and self-update (`b`).

Runs only on GitHub-hosted `macos-26` (`workflow_dispatch` from `master`) with
`permissions: contents: read` and zero secrets. DMG URLs are derived canonically
from `previous_tag` / `target_tag`; checksums come from each release's signed
`SHA256SUMS` + `.sig` verified against `desktop/updater/public-key.txt`.
"""
from __future__ import annotations

import argparse, json, os, platform, plistlib, re, shutil, sqlite3, subprocess, sys, time
from dataclasses import dataclass
from http.client import HTTPConnection, HTTPException
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts import macos_ax_helper as ax_helper  # noqa: E402
from scripts import smoke_desktop_case_d as case_d  # noqa: E402
from scripts import smoke_desktop_first_open_attach as base  # noqa: E402
from scripts import smoke_desktop_rc8_proof as rc8  # noqa: E402
from scripts import smoke_published_intel_desktop as intel_smoke  # noqa: E402

PORT = base.PORT
UPDATE_STATUS_REL = case_d.APP_SUPPORT_REL / "update-status.json"
UPDATE_CHANNEL_REL = case_d.APP_SUPPORT_REL / "update-channel.json"
SENTINEL_FILE_REL = Path("state/macgate-sentinel.json")
_COMP = r"(?:0|[1-9][0-9]{0,3})"
STABLE_TAG_RE = re.compile(rf"\Av({_COMP}\.{_COMP}\.{_COMP})\Z")
RC_TAG_RE = re.compile(rf"\Agh-v({_COMP}\.{_COMP}\.{_COMP})rc([1-9][0-9]{{0,3}})\Z")


@dataclass(frozen=True)
class ReleaseSpec:
    tag: str; mode: str; sort_key: tuple[int, int, int, int, int]
    desktop_version: str; package_version: str; dmg_url: str


class GateError(Exception):
    def __init__(self, code: str, classification: str, detail: Any = None) -> None:
        super().__init__(f"{classification}:{code}")
        self.code, self.classification, self.detail = code, classification, detail


def parse_release_tag(tag: str, invalid_code: str = "invalid_release_tag") -> ReleaseSpec:
    if not isinstance(tag, str):
        raise GateError(invalid_code, "input_error")
    stable, rc = STABLE_TAG_RE.fullmatch(tag), RC_TAG_RE.fullmatch(tag)
    match = stable or rc
    if not match:
        raise GateError(invalid_code, "input_error")
    core = match.group(1)
    major, minor, patch = (int(p) for p in core.split("."))
    rc_num = int(rc.group(2)) if rc else 0
    desktop_ver, pkg_ver = (f"{core}-rc.{rc_num}", f"{core}rc{rc_num}") if rc else (core, core)
    dmg_url = f"{intel_smoke.GH_DOWNLOAD}/{tag}/Avibe_{desktop_ver}_{intel_smoke.ARM}.dmg"
    return ReleaseSpec(tag, "rc" if rc else "stable", (major, minor, patch, 0 if rc else 1, rc_num), desktop_ver, pkg_ver, dmg_url)


def plan_self_update(previous_tag: str, target_tag: str) -> dict[str, Any]:
    prev, target = parse_release_tag(previous_tag, "invalid_previous_tag"), parse_release_tag(target_tag, "invalid_target_tag")
    if target.sort_key <= prev.sort_key:
        raise GateError("target_not_forward_from_previous", "input_error")
    action = "rc_explicit_check" if prev.mode == "rc" else ("prerelease_opt_in" if target.mode == "rc" else "stable_explicit_check")
    return {"previous": prev, "target": target, "check_action": action}


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", text or "").strip().lower()


def _read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
    except (OSError, ValueError):
        return {}


def _is_pid_running(pid: int, proc: subprocess.Popen[bytes] | None = None) -> bool:
    if proc is not None and proc.pid == pid and proc.poll() is not None:
        return False
    return base.pid_alive(pid)


def _local_request(method: str, path: str, payload: dict[str, Any] | None = None) -> tuple[int, dict[str, Any]]:
    body = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"Accept": "application/json", "Host": f"127.0.0.1:{PORT}", "Origin": f"http://127.0.0.1:{PORT}"}
    if method.upper() != "GET":
        st_c, csrf = _local_request("GET", "/api/csrf-token")
        if st_c == 200 and isinstance(csrf.get("csrf_token"), str) and csrf["csrf_token"]:
            headers.update({"Cookie": f"vibe_csrf_token={csrf['csrf_token']}", "X-Vibe-CSRF-Token": csrf["csrf_token"]})
    if body is not None:
        headers["Content-Type"] = "application/json"
    conn = HTTPConnection("127.0.0.1", PORT, timeout=10.0)
    try:
        conn.request(method, path, body=body, headers=headers)
        resp = conn.getresponse()
        raw = resp.read(2 * 1024 * 1024)
        parsed = json.loads(raw) if raw else {}
        return resp.status, parsed if isinstance(parsed, dict) else {"data": parsed}
    except (OSError, HTTPException, ValueError):
        return 0, {}
    finally:
        conn.close()


def _ps_case(case_root: Path) -> list[dict[str, Any]]:
    roots = {str(case_root), str(case_root.resolve())}
    app_bins = {f"{r}/Applications/Avibe.app/Contents/MacOS/avibe-desktop" for r in roots}
    out = intel_smoke.command("/bin/ps", "-axo", "pid=,ppid=,pgid=,command=").decode("utf-8", errors="replace")
    rows: list[dict[str, Any]] = []
    for line in out.splitlines():
        parts = line.strip().split(None, 3)
        if len(parts) < 4 or not all(p.isdigit() for p in parts[:3]):
            continue
        pid, cmd = int(parts[0]), parts[3]
        if pid == os.getpid() or not any(r in cmd for r in roots):
            continue
        m = re.search(r"trees\.noindex/([^/\s]+)/([^/\s]+)", cmd)
        role = (
            "desktop_app" if (any(b in cmd for b in app_bins) and "WebKit" not in cmd)
            else "runtime_ui" if (m and "vibe.ui_server" in cmd and "run_ui_server" in cmd)
            else "runtime_service" if (m and ("service_main.py" in cmd or re.search(r"(?:^|\s|/)main\.py(?:\s|$)", cmd)))
            else "other"
        )
        rows.append({"pid": pid, "role": role, "runtime_slot": f"{m.group(1)}/{m.group(2)}" if m else None})
    return rows


def evaluate_single_runtime(rows: list[dict[str, Any]], expected_slot_prefix: str, expected_app_pid: int | None = None) -> dict[str, Any]:
    app_pids = [r["pid"] for r in rows if r["role"] == "desktop_app"]
    svc_pids = [r["pid"] for r in rows if r["role"] == "runtime_service"]
    ui_pids = [r["pid"] for r in rows if r["role"] == "runtime_ui"]
    slots = sorted({r["runtime_slot"] for r in rows if r["runtime_slot"]})
    bad = [
        *(["desktop_app_count"] if len(app_pids) != 1 else []),
        *(["desktop_app_pid_mismatch"] if expected_app_pid is not None and app_pids != [expected_app_pid] else []),
        *(["runtime_service_count"] if len(svc_pids) != 1 else []),
        *(["runtime_ui_count"] if len(ui_pids) != 1 else []),
        *(["unexpected_runtime_slot"] if not slots or any(not s.startswith(expected_slot_prefix) for s in slots) else []),
    ]
    if bad:
        raise GateError("process_invariant_failed", "product_failure", {"problems": bad, "slots": slots})
    return {"app": app_pids[0], "service": svc_pids[0], "ui": ui_pids[0], "slots": slots}


def _prepare_env(case_root: Path) -> tuple[Path, Path, dict[str, str]]:
    intel_smoke.require(not intel_smoke.occupied())
    home, avibe_home, _, _, _, desktop_env = base._isolated_envs(case_root)
    case_d._seed_disable_auto_update(home)
    rc8._seed_workbench_config(avibe_home)
    return home, avibe_home, desktop_env


def _extract_signed_app(spec: ReleaseSpec, dl_dir: Path, extract_root: Path, *, token: str | None) -> dict[str, Any]:
    tag_dir = dl_dir / f"verify-{spec.tag}"
    tag_dir.mkdir(parents=True, exist_ok=True)
    digest = base.signed_digest_for_tag(spec.tag, intel_smoke.ARM, tag_dir, token=token)
    dmg = intel_smoke.verified_dmg(spec.tag, intel_smoke.ARM, digest, tag_dir)
    shutil.rmtree(extract_root, ignore_errors=True)
    extract_root.mkdir(parents=True)
    app, binary, manifest = base._verify_extracted_app(dmg, spec.desktop_version, f"0081;{int(time.time()):x};Safari;", extract_root, None)
    rid = str(manifest["archive_sha256"])
    return {"spec": spec, "dmg_sha256": digest, "app": app, "binary": binary, "binary_sha256": base.sha256_file(binary), "manifest": manifest, "runtime_id": rid, "slot_prefix": f"{manifest['runtime_version']}/{rid[:16]}"}


def _launch_and_hydrate(bundle: dict[str, Any], env: dict[str, str], case_root: Path, owned_pids: set[int], suffix: str = "") -> subprocess.Popen[bytes]:
    proc = subprocess.Popen([str(bundle["binary"])], cwd=case_root, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    owned_pids.add(proc.pid)
    deadline = time.monotonic() + 180.0
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            raise GateError(f"app_exited_early{suffix}", "product_failure", {"rc": proc.returncode})
        st, ready = rc8._probe_ready_status(timeout=2.0)
        if st == 200 and ready.get("ready") is True and ready.get("desktop_runtime_id") == bundle["runtime_id"]:
            ver = intel_smoke.local_json("/api/version")
            if intel_smoke.local_json("/health").get("status") == "ok" and ver.get("managed_by") == "desktop" and ver.get("current") == bundle["spec"].package_version:
                break
        time.sleep(1.0)
    else:
        raise GateError(f"runtime_ready_timeout{suffix}", "product_failure")
    if sum(1 for n in rc8._wait_for_workbench_ax(proc.pid, timeout=45.0) if n.in_web_area) < rc8.MIN_WORKBENCH_WEB_NODES:
        raise GateError(f"workbench_not_hydrated{suffix}", "product_failure")
    return proc


def _create_sentinel(avibe_home: Path, tag: str) -> dict[str, str]:
    proj_dir = avibe_home / "state/macgate-project"
    proj_dir.mkdir(parents=True, exist_ok=True)
    st_p, p_body = _local_request("POST", "/api/projects", {"folder_path": str(proj_dir), "display_name": "MacGate Sentinel Project"})
    proj = p_body.get("project") if isinstance(p_body.get("project"), dict) else p_body
    pid = str(proj["id"]) if st_p in (200, 201) and isinstance(proj, dict) and proj.get("id") else ""
    title = f"MacGate Sentinel {tag}-{int(time.time())}"
    st_s, s_body = _local_request("POST", "/api/sessions", {"project_id": pid, "title": title}) if pid else (0, {})
    sess = s_body.get("session") if isinstance(s_body.get("session"), dict) else s_body
    sid = str(sess["id"]) if st_s in (200, 201) and isinstance(sess, dict) and sess.get("id") else ""
    if not sid:
        raise GateError("sentinel_create_failed", "product_failure")
    sfile = avibe_home / SENTINEL_FILE_REL
    sfile.write_text(json.dumps({"session_id": sid, "title": title}, sort_keys=True) + "\n", encoding="utf-8")
    return {"session_id": sid, "title": title, "file_sha256": base.sha256_file(sfile)}


def _verify_sentinel(avibe_home: Path, sentinel: dict[str, str]) -> dict[str, bool]:
    sfile = avibe_home / SENTINEL_FILE_REL
    file_ok = sfile.is_file() and base.sha256_file(sfile) == sentinel["file_sha256"]
    st, body = _local_request("GET", f"/api/sessions/{sentinel['session_id']}")
    sess = body.get("session") if isinstance(body.get("session"), dict) else body
    api_ok = st == 200 and isinstance(sess, dict) and sess.get("title") == sentinel["title"]
    db, sqlite_ok = avibe_home / "state/vibe.sqlite", False
    if db.is_file():
        conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        try:
            row = conn.execute("SELECT title FROM agent_sessions WHERE id = ?", (sentinel["session_id"],)).fetchone()
            sqlite_ok = bool(row and row[0] == sentinel["title"])
        finally:
            conn.close()
    if not (file_ok and api_ok and sqlite_ok):
        raise GateError("sentinel_data_not_preserved", "product_failure")
    return {"file_ok": file_ok, "api_ok": api_ok, "sqlite_ok": sqlite_ok}


def _click_ax(pid: int, step: str, predicate: Any, *, verify_after: Any = None, timeout: float = 20.0) -> str:
    if not ax_helper.is_ax_trusted():
        raise GateError("ax_not_trusted", "automation_click_failure", {"step": step})
    ax_helper.activate_app(pid)
    time.sleep(0.3)
    rt, deadline = ax_helper._rt(), time.monotonic() + timeout
    while time.monotonic() < deadline:
        app_el = int(rt.ax.AXUIElementCreateApplication(pid))
        if not app_el:
            time.sleep(0.5)
            continue
        pairs = rt.walk_with_refs(app_el)
        try:
            for node, ref in pairs:
                if not predicate(node):
                    continue
                outcome = ax_helper.dispatch_click_strategy(
                    node=node,
                    perform_ax_press=lambda r=ref: rt.perform_action(r, "AXPress"),
                    perform_cgevent_click=rt.cgevent_click,
                    verify_effect=(lambda: (time.sleep(1.5), bool(verify_after(ax_helper.walk_app_ax_tree(pid))))[1]) if verify_after else None,
                )
                if outcome.get("clicked"):
                    return str(outcome.get("method"))
                break
        finally:
            for _, ref in pairs:
                rt.cf.CFRelease(ref)
            rt.cf.CFRelease(app_el)
        time.sleep(0.7)
    raise GateError(f"{step}_click_failed", "automation_click_failure", {"step": step})


def _osascript(script: str, *args: str, step: str = "osascript") -> str:
    try:
        cp = subprocess.run(["/usr/bin/osascript", "-", *args], input=script.encode("utf-8"), stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=20, check=False)
    except subprocess.TimeoutExpired as exc:
        raise GateError(f"{step}_osascript_timeout", "automation_click_failure", {"step": step, "timeout_seconds": exc.timeout}) from exc
    out = cp.stdout.decode("utf-8", errors="replace").strip()
    err = cp.stderr.decode("utf-8", errors="replace").strip()
    if cp.returncode != 0:
        raise GateError(f"{step}_osascript_failed", "automation_click_failure", {"step": step, "returncode": cp.returncode, "stderr": err[:400], "stdout": out[:200]})
    return out


_QUIT_TRIGGER_OSA = (
    "on run argv\n"
    "  set tPid to (item 1 of argv) as integer\n"
    '  tell application "System Events"\n'
    "    set ps to (every process whose unix id is tPid)\n"
    '    if (count of ps) is 0 then return "gone"\n'
    "    set p to item 1 of ps\n"
    "    set frontmost of p to true\n"
    "    delay 0.4\n"
    "    try\n"
    "      set m to menu bar item 2 of menu bar 1 of p\n"
    "      click m\n"
    "      delay 0.3\n"
    '      click menu item "Quit Avibe" of menu 1 of m\n'
    '      return "clicked_menu"\n'
    "    on error\n"
    '      keystroke "q" using command down\n'
    '      return "keystroke_cmd_q"\n'
    "    end try\n"
    "  end tell\n"
    "end run\n"
)
_QUIT_CLICK_OSA = 'on run argv\n  set tPid to (item 1 of argv) as integer\n  set lbl to (item 2 of argv) as text\n  tell application "System Events"\n    set ps to (every process whose unix id is tPid)\n    if (count of ps) is 0 then return "gone"\n    repeat with w in windows of (item 1 of ps)\n      if exists button lbl of w then\n        click button lbl of w\n        return "clicked_window"\n      end if\n      repeat with s in sheets of w\n        if exists button lbl of s then\n          click button lbl of s\n          return "clicked_sheet"\n        end if\n      end repeat\n    end repeat\n    repeat with unc in (every process whose name is "UserNotificationCenter")\n      repeat with w in windows of unc\n        set hit to false\n        try\n          repeat with txt in static texts of w\n            if (value of txt as text) contains "Quit Avibe" then set hit to true\n          end repeat\n        end try\n        if hit and (exists button lbl of w) then\n          click button lbl of w\n          return "clicked_unc"\n        end if\n      end repeat\n    end repeat\n    return "not_found"\n  end tell\nend run\n'
_WINDOW_DIAG_OSA = (
    'tell application "System Events"\n'
    '  set diag to ""\n'
    "  repeat with p in every process\n"
    "    try\n"
    "      set wc to (count of windows of p)\n"
    "      if wc > 0 then\n"
    '        set diag to diag & (name of p as text) & "(" & (unix id of p as text) & ",front=" & (frontmost of p as text) & "):"\n'
    "        repeat with w in windows of p\n"
    '          set diag to diag & "[" & (name of w as text) & "]"\n'
    "        end repeat\n"
    '        set diag to diag & "; "\n'
    "      end if\n"
    "    end try\n"
    "  end repeat\n"
    "  return diag\n"
    "end tell\n"
)


def _window_snapshot() -> str:
    try:
        return _osascript(_WINDOW_DIAG_OSA, step="window_diag")[:1000]
    except GateError as err:
        return f"diag_error:{err.code}:{err.detail}"


def _wait_step(pred: Any, timeout: float, step: str, case_root: Path) -> None:
    try:
        intel_smoke.wait_for(pred, timeout)
    except TimeoutError as exc:
        raise GateError(f"{step}_timeout", "product_failure", {"step": step, "timeout_seconds": timeout, "processes": _ps_case(case_root)}) from exc


def _quit_via_dialog(pid: int, choice_label: str, step: str, case_root: Path, proc: subprocess.Popen[bytes] | None = None) -> str:
    ax_helper.activate_app(pid)
    time.sleep(0.4)
    trigger_res = _osascript(_QUIT_TRIGGER_OSA, str(pid), step=f"{step}_trigger")
    deadline, method, last_probe = time.monotonic() + 18.0, "", ""
    while time.monotonic() < deadline and not method:
        if not _is_pid_running(pid, proc):
            method = "exited_without_dialog"
        else:
            last_probe = _osascript(_QUIT_CLICK_OSA, str(pid), choice_label, step=f"{step}_click")
            if last_probe in {"clicked_window", "clicked_sheet", "clicked_unc", "gone"}:
                method = f"osascript:{last_probe}"
            else:
                time.sleep(0.8)
    if not method:
        raise GateError(f"{step}_quit_dialog_not_found", "automation_click_failure", {"step": step, "trigger": trigger_res, "last_probe": last_probe, "processes": _ps_case(case_root), "windows": _window_snapshot()})
    _wait_step(lambda: not _is_pid_running(pid, proc), 35, f"{step}_app_exit", case_root)
    return method


def _wait_zero_case_processes(case_root: Path, step: str = "zero_case_processes", timeout: float = 45.0) -> None:
    _wait_step(lambda: not any(r["role"] in {"desktop_app", "runtime_service", "runtime_ui"} for r in _ps_case(case_root)), timeout, step, case_root)


def _kill_quiet(pid: int, sig: int) -> None:
    try: os.kill(pid, sig)
    except OSError: pass


def _cleanup_case(case_root: Path, home: Path, manifests: list[dict[str, Any]], desktop_env: dict[str, str], owned_pids: set[int]) -> None:
    for manifest in manifests:
        try: intel_smoke.stop_bundled_runtime(home, manifest, desktop_env)
        except Exception: pass
    for sig in (15, 9):
        targets = sorted(owned_pids & {r["pid"] for r in _ps_case(case_root) if r["role"] in {"desktop_app", "runtime_service", "runtime_ui"}})
        if not targets:
            return
        for pid in targets:
            _kill_quiet(pid, sig)
        time.sleep(1.5)


def run_relaunch(target_tag: str, case_root: Path, dl_dir: Path, *, token: str | None) -> dict[str, Any]:
    spec = parse_release_tag(target_tag, "invalid_target_tag")
    home, avibe_home, desktop_env = _prepare_env(case_root)
    bundle = _extract_signed_app(spec, dl_dir, case_root / "Applications", token=token)
    owned_pids: set[int] = set()
    try:
        proc = _launch_and_hydrate(bundle, desktop_env, case_root, owned_pids)
        ps = evaluate_single_runtime(_ps_case(case_root), bundle["slot_prefix"], proc.pid)
        owned_pids.update((ps["app"], ps["service"], ps["ui"]))
        sentinel, cycles = _create_sentinel(avibe_home, spec.tag), []
        for name, choice, keep in (("cycle_1_keep", "Keep Runtime running", True), ("cycle_2_keep", "Keep Runtime running", True), ("cycle_3_stop", "Quit and stop Runtime", False)):
            method = _quit_via_dialog(ps["app"], choice, name, case_root, proc)
            if keep:
                time.sleep(1.0)
                if not (base.pid_alive(ps["service"]) and base.pid_alive(ps["ui"])):
                    raise GateError("runtime_died_on_keep_quit", "product_failure", {"cycle": name, "processes": _ps_case(case_root)})
            else:
                _wait_zero_case_processes(case_root, f"{name}_zero_processes")
                _wait_step(lambda: not intel_smoke.occupied(), 20, f"{name}_port_release", case_root)
            proc = _launch_and_hydrate(bundle, desktop_env, case_root, owned_pids, "_relaunch")
            ps_next = evaluate_single_runtime(_ps_case(case_root), bundle["slot_prefix"], proc.pid)
            owned_pids.update((ps_next["app"], ps_next["service"], ps_next["ui"]))
            if keep and (ps_next["service"] != ps["service"] or ps_next["ui"] != ps["ui"]):
                raise GateError("keep_relaunch_replaced_runtime", "product_failure", {"before": ps, "after": ps_next})
            if not keep and (base.pid_alive(ps["service"]) or base.pid_alive(ps["ui"])):
                raise GateError("old_runtime_pids_still_alive", "product_failure", {"before": ps, "processes": _ps_case(case_root)})
            cycles.append({"cycle": name, "quit_choice": choice, "quit_method": method, "kept_runtime": keep, "sentinel": _verify_sentinel(avibe_home, sentinel)})
            ps = ps_next
        _quit_via_dialog(ps["app"], "Quit and stop Runtime", "final_stop", case_root, proc)
        _wait_zero_case_processes(case_root, "final_stop_zero_processes")
        return {"case": "a_relaunch", "target_tag": spec.tag, "dmg_sha256": bundle["dmg_sha256"], "runtime_id": bundle["runtime_id"], "cycles": cycles}
    finally:
        _cleanup_case(case_root, home, [bundle["manifest"]], desktop_env, owned_pids)


def run_self_update(previous_tag: str, target_tag: str, case_root: Path, dl_dir: Path, *, token: str | None) -> dict[str, Any]:
    plan = plan_self_update(previous_tag, target_tag)
    prev_spec, target_spec = plan["previous"], plan["target"]
    home, avibe_home, desktop_env = _prepare_env(case_root)
    ref = _extract_signed_app(target_spec, dl_dir, case_root / "ref-target", token=token)
    orig = _extract_signed_app(prev_spec, dl_dir, case_root / "Applications", token=token)
    app_dest, status_path, channel_path, owned_pids = orig["app"], home / UPDATE_STATUS_REL, home / UPDATE_CHANNEL_REL, set()
    try:
        proc = _launch_and_hydrate(orig, desktop_env, case_root, owned_pids, "_predecessor")
        ps_before = evaluate_single_runtime(_ps_case(case_root), orig["slot_prefix"], proc.pid)
        owned_pids.update((ps_before["app"], ps_before["service"], ps_before["ui"]))
        sentinel = _create_sentinel(avibe_home, prev_spec.tag)
        exact_ver = {f"v{prev_spec.package_version}".lower(), prev_spec.package_version.lower(), f"v{prev_spec.desktop_version}".lower(), prev_spec.desktop_version.lower()}
        open_m = _click_ax(ps_before["app"], "open_updates_popover", lambda n: n.in_web_area and n.role in {"AXPopUpButton", "AXButton"} and any(_norm(lbl) in exact_ver for lbl in n.labels), verify_after=lambda nodes: any(k in rc8._web_area_joined(nodes) for k in ("version & updates", "get pre-release updates", "check for updates")))
        if plan["check_action"] == "prerelease_opt_in":
            check_m = _click_ax(ps_before["app"], "toggle_prereleases", lambda n: n.in_web_area and n.role in {"AXCheckBox", "AXButton", "AXSwitch"} and any("get pre-release updates" in _norm(lbl) for lbl in n.labels), verify_after=lambda _: _read_json(channel_path) == "test")
        else:
            check_m = _click_ax(ps_before["app"], "click_check_for_updates", lambda n: n.in_web_area and n.role == "AXButton" and any("check for updates" in _norm(lbl) for lbl in n.labels))
        is_update_btn = lambda n: n.in_web_area and n.role == "AXButton" and n.center is not None and any(_norm(lbl) in {"update", "update this app"} for lbl in n.labels)  # noqa: E731
        offer_deadline = time.monotonic() + 90.0
        while time.monotonic() < offer_deadline:
            st = _read_json(status_path)
            if isinstance(st, dict) and st.get("phase") == "error":
                raise GateError("updater_check_error", "product_failure")
            if isinstance(st, dict) and st.get("phase") == "available" and st.get("latest") == target_spec.desktop_version and any(is_update_btn(n) for n in ax_helper.walk_app_ax_tree(ps_before["app"])):
                break
            time.sleep(1.5)
        else:
            raise GateError("updater_offer_not_discovered", "product_failure")
        install_m = _click_ax(ps_before["app"], "click_update_install", is_update_btn)
        deadline, new_pid = time.monotonic() + 360.0, None
        while time.monotonic() < deadline:
            st = _read_json(status_path)
            if isinstance(st, dict) and st.get("phase") == "error":
                raise GateError("updater_install_error", "product_failure")
            plist_ok = (app_dest / "Contents/Info.plist").is_file() and plistlib.loads((app_dest / "Contents/Info.plist").read_bytes()).get("CFBundleShortVersionString") == target_spec.desktop_version
            apps = [r["pid"] for r in _ps_case(case_root) if r["role"] == "desktop_app" and r["pid"] != ps_before["app"]]
            if apps:
                new_pid = apps[0]
                owned_pids.add(new_pid)
            if plist_ok and (not _is_pid_running(ps_before["app"], proc)) and new_pid is not None:
                code, ready = rc8._probe_ready_status(timeout=2.0)
                ver = intel_smoke.local_json("/api/version")
                if code == 200 and ready.get("ready") is True and ready.get("desktop_runtime_id") == ref["runtime_id"] and intel_smoke.local_json("/health").get("status") == "ok" and ver.get("managed_by") == "desktop" and ver.get("current") == target_spec.package_version:
                    break
            time.sleep(2.0)
        else:
            raise GateError("self_update_did_not_complete", "product_failure")
        time.sleep(5.0)
        intel_smoke.command("/usr/bin/codesign", "--verify", "--deep", "--strict", str(app_dest), timeout=90)
        updated_sha = base.sha256_file(app_dest / "Contents/MacOS/avibe-desktop")
        if updated_sha != ref["binary_sha256"]:
            raise GateError("updated_binary_sha256_mismatch", "product_failure")
        ps_after = evaluate_single_runtime(_ps_case(case_root), ref["slot_prefix"], new_pid)
        owned_pids.update((ps_after["app"], ps_after["service"], ps_after["ui"]))
        if _is_pid_running(ps_before["app"], proc) or base.pid_alive(ps_before["service"]) or base.pid_alive(ps_before["ui"]):
            raise GateError("old_processes_still_alive_after_self_update", "product_failure")
        if sum(1 for n in rc8._wait_for_workbench_ax(new_pid, timeout=45.0) if n.in_web_area) < rc8.MIN_WORKBENCH_WEB_NODES:
            raise GateError("updated_workbench_not_hydrated", "product_failure")
        sentinel_ok = _verify_sentinel(avibe_home, sentinel)
        _kill_quiet(new_pid, 15)
        time.sleep(1.5)
        intel_smoke.stop_bundled_runtime(home, ref["manifest"], desktop_env)
        _wait_zero_case_processes(case_root)
        return {"case": "b_self_update", "previous_tag": prev_spec.tag, "target_tag": target_spec.tag, "check_action": plan["check_action"], "previous_dmg_sha256": orig["dmg_sha256"], "target_dmg_sha256": ref["dmg_sha256"], "updated_binary_sha256": updated_sha, "runtime_id": ref["runtime_id"], "old_pids_all_gone": True, "sentinel_preserved": sentinel_ok, "click_methods": {"open": open_m, "check": check_m, "install": install_m}, "new_runtime_slots": ps_after["slots"]}
    finally:
        _cleanup_case(case_root, home, [ref["manifest"], orig["manifest"]], desktop_env, owned_pids)


def main() -> int:
    gh_tok, gh_tok2 = os.environ.pop("GITHUB_TOKEN", None), os.environ.pop("GH_TOKEN", None)
    token = gh_tok or gh_tok2
    parser = argparse.ArgumentParser(description="Hosted macOS signed-Desktop standing gate")
    parser.add_argument("--case", required=True, choices=["relaunch", "self_update"])
    parser.add_argument("--evidence-dir", required=True)
    args = parser.parse_args()
    if any(os.environ.get(k) != v for k, v in (("GITHUB_ACTIONS", "true"), ("RUNNER_ENVIRONMENT", "github-hosted"), ("GITHUB_REPOSITORY", intel_smoke.REPO), ("GITHUB_EVENT_NAME", "workflow_dispatch"), ("GITHUB_REF", "refs/heads/master"))) or platform.system() != "Darwin" or platform.machine() != "arm64":
        return 2
    evidence_dir, runner_temp = Path(args.evidence_dir).resolve(), Path(os.environ["RUNNER_TEMP"]).resolve()
    case_root, dl_dir = runner_temp / f"macos-gate-{args.case}", runner_temp / "macos-gate-downloads"
    shutil.rmtree(case_root, ignore_errors=True)
    for d in (evidence_dir, case_root, dl_dir):
        d.mkdir(parents=True, exist_ok=True)
    started, rc = time.monotonic(), 1
    verdict: dict[str, Any] = {"schema_version": 1, "case": args.case, "run_id": os.environ.get("GITHUB_RUN_ID"), "run_attempt": os.environ.get("GITHUB_RUN_ATTEMPT"), "status": "fail", "classification": None, "error_code": None, "error_detail": None, "result": None}
    try:
        target_tag = os.environ.get("MACOS_GATE_TARGET_TAG", "").strip()
        verdict["result"] = run_relaunch(target_tag, case_root, dl_dir, token=token) if args.case == "relaunch" else run_self_update(os.environ.get("MACOS_GATE_PREVIOUS_TAG", "").strip(), target_tag, case_root, dl_dir, token=token)
        verdict["status"], rc = "pass", 0
    except GateError as err:
        verdict["classification"], verdict["error_code"], verdict["error_detail"] = err.classification, err.code, err.detail
    except Exception as exc:
        verdict["classification"], verdict["error_code"] = "unexpected_error", type(exc).__name__
        verdict["error_detail"] = {"type": type(exc).__name__, "message": str(exc)[:400]}
    finally:
        verdict["elapsed_seconds"] = round(time.monotonic() - started, 2)
        out = json.dumps(verdict, indent=2, sort_keys=True)
        (evidence_dir / "verdict.json").write_text(out + "\n", encoding="utf-8")
        print(out)
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
