"""Hosted macOS signed-DMG RC8 migration proof runner (`mode=rc8_proof` / `rc8_migration_rows`).

Exercises all signed-DMG macOS acceptance rows on ephemeral hosted `macos-26` using
pure-stdlib ctypes macOS Accessibility (`scripts/macos_ax_helper.py`), real `install.sh`,
real `vibe`, and real signed/notarized `Avibe.app` binaries with zero screenshots:

- R1a (`r1a_script_home_accept`): Running script home -> Ask appears once -> AX click
  "Switch to Desktop" -> 3 take-over steps -> completion toast -> Desktop manages Runtime,
  terminal `vibe` trampoline works & `vibe stop` refuses (exit 3), Settings > General shows
  "On", relaunch shows 0 ask.
- R7 (`r7_old_install_uninstall_after_takeover`, run inside R1a after its take-over, with the
  Desktop still running the home): after a preflight proving every removal target is inside the
  case (launcher dirs, uv dirs, generations, home, no login agent), the old install's own
  `install.sh --uninstall --purge --yes` refuses (non-zero exit, nothing deleted, trampoline and
  Desktop service unchanged, last line `Quit Avibe Desktop, then run this again.`); only then
  `install.sh --uninstall` exits 0, removes the install generations, keeps the data and the
  trampoline and leaves the Desktop service pids alive and serving. Both runs use the repository's
  `install.sh` at the checked-out SHA (the installer users get), not one from the DMG. NOT RUN
  for the exact tags whose install.sh predates #6017 (`R7_NOT_RUN_TAGS`).
- R1b (`r1b_script_home_decline_and_settings`): Running script home -> Ask appears once ->
  AX click "Not now" -> dialog closes, `offer_dismissed=true`, relaunch shows 0 ask ->
  Settings > General shows take-over row -> AX click Settings row re-opens Ask dialog ->
  dismissing leaves script service untouched.
- R1c (`r1c_network_access_takeover`): Repeat R1a on a separate home with network access
  enabled, verifying the script UI's wildcard TCP listener before attach and acceptance.
- R2 (`r2_desktop_only_home`): Fresh Desktop-only home starts cleanly -> Workbench +
  Settings > General + Desktop-shell settings hydrated -> 0 ask, 0 take-over row, and
  0 `desktop-migration.json` created.
- R3 (`r3_unrecovered_fault_and_literal_recovery`): Real host-level filesystem fault
  (`$AVIBE_HOME/attachments` replaced with a regular file after attach) + live AX click
  "Switch to Desktop" -> real binary writes `in_progress`, stops script service, fails
  `start_bundled` and rollback `start_script` -> `migration.rollback outcome=incomplete` ->
  exact state-table `takeover_unrecovered_cli` card shown with `in_progress` preserved ->
  clearing the obstruction and literally following the card (`vibe start` + AX click `#retry`)
  clears `in_progress` and exits the card onto hydrated Workbench (and stays there on relaunch).
- R5 (`r5_desktop_upgrade_from_prev`): Existing Desktop-only home created by prior signed
  Desktop (e.g. rc7) upgraded/handed over by candidate signed Desktop (e.g. rc8) ->
  candidate Runtime serves, Workbench + Settings > General hydrated, 0 ask, 0 take-over row,
  and 0 `desktop-migration.json` created.
- R6 (`r6_lock_30s_migrating_card`): Fresh Desktop home with `fcntl.flock(LOCK_EX)` held on
  `$AVIBE_HOME/state/migration.lock` for 30s -> `/ready` answers HTTP 503 `database_migrating`
  and Desktop bootstrap card shows its second line after `SLOW_START_MS=15s` without `#retry` ->
  releasing the lock causes Desktop to open hydrated Workbench by itself (0 clicks), with
  0 `desktop-migration.json` created.
"""
from __future__ import annotations

import ctypes
import fcntl
import hashlib
import json
import os
from pathlib import Path
import plistlib
import re
import shutil
import stat
import subprocess
import time
from typing import Any
import urllib.error
import urllib.request

try:
    from scripts import macos_ax_helper as ax_helper
    from scripts import smoke_desktop_case_d as case_d
    from scripts import smoke_desktop_first_open_attach as base
    from scripts import smoke_desktop_migration_matrix as matrix
    from scripts import smoke_desktop_migration_smoke as mig
    from scripts import smoke_published_intel_desktop as intel_smoke
except ImportError:  # pragma: no cover - direct invocation from scripts/
    import macos_ax_helper as ax_helper  # type: ignore[no-redef]
    import smoke_desktop_case_d as case_d  # type: ignore[no-redef]
    import smoke_desktop_first_open_attach as base  # type: ignore[no-redef]
    import smoke_desktop_migration_matrix as matrix  # type: ignore[no-redef]
    import smoke_desktop_migration_smoke as mig  # type: ignore[no-redef]
    import smoke_published_intel_desktop as intel_smoke  # type: ignore[no-redef]

REPO_ROOT = Path(__file__).resolve().parents[1]
K_CG_EVENT_FLAG_MASK_COMMAND = 0x100000
K_CG_HID_EVENT_TAP = 0
COMMA_KEYCODE = 43
LOCK_HOLD_SECONDS = 30.0
R6_STARTUP_DEADLINE_SECONDS = 180.0
R6_SECOND_LINE_SLACK_SECONDS = 15.0
MIN_WORKBENCH_WEB_NODES = 25


def _lookup_dotted(obj: dict[str, Any], dotted: str) -> str:
    cur: Any = obj
    for seg in dotted.split("."):
        if not isinstance(cur, dict) or seg not in cur:
            raise ValueError(f"Missing i18n key: {dotted}")
        cur = cur[seg]
    if not isinstance(cur, str) or not cur.strip():
        raise ValueError(f"Non-string/empty i18n key: {dotted}")
    return cur.strip()


def load_rc8_i18n_contract(repo_root: Path = REPO_ROOT) -> dict[str, Any]:
    """Read all user-facing UI strings directly from `ui/src/i18n/{en,zh}.json`."""
    en = json.loads((repo_root / "ui/src/i18n/en.json").read_text(encoding="utf-8"))
    zh = json.loads((repo_root / "ui/src/i18n/zh.json").read_text(encoding="utf-8"))

    forbidden_keys = (
        "desktopTakeover.dialog.title",
        "desktopTakeover.dialog.accept",
        "desktopTakeover.dialog.decline",
        "desktopTakeover.dialog.bodyFirst",
        "desktopTakeover.settings.title",
        "desktopTakeover.settings.action",
        "desktopTakeover.settings.managedDescription",
    )
    forbidden_takeover_labels: list[str] = []
    for catalog in (en, zh):
        for key in forbidden_keys:
            val = _lookup_dotted(catalog, key)
            if val not in forbidden_takeover_labels:
                forbidden_takeover_labels.append(val)

    return {
        "dialog_title": _lookup_dotted(en, "desktopTakeover.dialog.title"),
        "dialog_accept": _lookup_dotted(en, "desktopTakeover.dialog.accept"),
        "dialog_decline": _lookup_dotted(en, "desktopTakeover.dialog.decline"),
        "dialog_body_first": _lookup_dotted(en, "desktopTakeover.dialog.bodyFirst"),
        "toast_finished": _lookup_dotted(en, "desktopTakeover.toast.finished"),
        "settings_title": _lookup_dotted(en, "desktopTakeover.settings.title"),
        "settings_action": _lookup_dotted(en, "desktopTakeover.settings.action"),
        "settings_managed": _lookup_dotted(en, "desktopTakeover.settings.managed"),
        "settings_managed_description": _lookup_dotted(en, "desktopTakeover.settings.managedDescription"),
        "progress_stopping": _lookup_dotted(en, "desktopBootstrap.notices.takeover_stopping"),
        "progress_starting": _lookup_dotted(en, "desktopBootstrap.notices.takeover_starting"),
        "progress_updating_cli": _lookup_dotted(en, "desktopBootstrap.notices.takeover_updating_cli"),
        "unrecovered_cli_do": _lookup_dotted(en, "desktopBootstrap.notices.takeover_unrecovered_cli.do"),
        "unrecovered_cli_why": _lookup_dotted(en, "desktopBootstrap.notices.takeover_unrecovered_cli.why"),
        "bootstrap_retry": _lookup_dotted(en, "desktopBootstrap.retry"),
        "bootstrap_starting": _lookup_dotted(en, "desktopBootstrap.notices.starting"),
        "bootstrap_database_migrating": _lookup_dotted(en, "desktopBootstrap.notices.database_migrating"),
        "settings_general_language": _lookup_dotted(en, "settings.general.languageTitle"),
        "settings_general_appearance": _lookup_dotted(en, "settings.general.appearanceTitle"),
        "settings_general_autosaved": _lookup_dotted(en, "settings.general.autosaved"),
        "settings_general_remote_installs": _lookup_dotted(en, "settings.general.remoteInstallTitle"),
        "settings_general_desktop_mini": _lookup_dotted(en, "settings.general.desktopMini.title"),
        "settings_general_app_lock": _lookup_dotted(en, "settings.general.appLock.title"),
        "open_settings_label": _lookup_dotted(en, "appShell.openControlPanel"),
        "forbidden_takeover_labels": tuple(forbidden_takeover_labels),
    }


_WS_RE = re.compile(r"\s+")
_PUNCT_SPACE_RE = re.compile(r"\s+([.,!?;:。，！？；：])")


def _normalize_ax_text(text: str) -> str:
    collapsed = _WS_RE.sub(" ", text).strip().lower()
    return _PUNCT_SPACE_RE.sub(r"\1", collapsed)


def _web_area_blobs(nodes: list[Any]) -> list[str]:
    return [n.label_blob for n in nodes if n.in_web_area and n.label_blob]


def _web_area_joined(nodes: list[Any]) -> str:
    return _normalize_ax_text(" ".join(_web_area_blobs(nodes)))


def _contains_label(nodes: list[Any], needle: str) -> bool:
    norm_needle = _normalize_ax_text(needle)
    if not norm_needle:
        return False
    blobs = _web_area_blobs(nodes)
    if any(norm_needle in _normalize_ax_text(blob) for blob in blobs):
        return True
    # WebKit splits inline <span> fragments (such as `vibe start` in bootstrapView.ts
    # or `Settings › General` in DesktopTakeoverDialog.tsx) into separate AXStaticText
    # siblings; match normalized text across AXWebArea descendants as well.
    return norm_needle in _normalize_ax_text(" ".join(blobs))


def _find_label_hits(nodes: list[Any], needles: tuple[str, ...]) -> list[str]:
    return [needle for needle in needles if _contains_label(nodes, needle)]


def _settings_general_state(nodes: list[Any], copy: dict[str, Any]) -> dict[str, Any]:
    joined = _web_area_joined(nodes)
    has_language = copy["settings_general_language"].lower() in joined
    has_appearance = copy["settings_general_appearance"].lower() in joined
    has_autosaved = copy["settings_general_autosaved"].lower() in joined
    has_remote_installs = copy["settings_general_remote_installs"].lower() in joined
    has_desktop_mini = copy["settings_general_desktop_mini"].lower() in joined
    has_app_lock = copy["settings_general_app_lock"].lower() in joined
    return {
        "web_area_nodes": sum(1 for n in nodes if n.in_web_area),
        "has_language": has_language,
        "has_appearance": has_appearance,
        "has_autosaved": has_autosaved,
        "has_remote_installs": has_remote_installs,
        "has_desktop_mini": has_desktop_mini,
        "has_app_lock": has_app_lock,
        "hydrated": has_language and has_appearance and has_autosaved,
        "desktop_shell_setting_visible": has_remote_installs or has_desktop_mini or has_app_lock,
    }


def _send_cmd_comma() -> None:
    rt = ax_helper._rt()
    rt.cg.CGEventSetFlags.argtypes = [ctypes.c_void_p, ctypes.c_uint64]
    rt.cg.CGEventSetFlags.restype = None
    for down in (True, False):
        ev = rt.cg.CGEventCreateKeyboardEvent(None, COMMA_KEYCODE, down)
        if ev:
            try:
                rt.cg.CGEventSetFlags(ev, K_CG_EVENT_FLAG_MASK_COMMAND)
                rt.cg.CGEventPost(K_CG_HID_EVENT_TAP, ev)
            finally:
                rt.cf.CFRelease(ev)
        time.sleep(0.08)


def _seed_workbench_config(avibe_home: Path, *, network_access: bool = False) -> None:
    cfg_dir = avibe_home / "config"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    cfg_path = cfg_dir / "config.json"
    data = json.loads(cfg_path.read_text(encoding="utf-8")) if cfg_path.is_file() else {}
    data["setup_completed"] = True
    data.setdefault("platforms", {"enabled": [], "primary": "avibe"})
    ui = data.setdefault("ui", {})
    if isinstance(ui, dict):
        if network_access:
            ui["setup_host"] = "0.0.0.0"
        else:
            ui.setdefault("setup_host", "127.0.0.1")
        ui["setup_port"] = base.PORT
    cfg_path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def _require_wildcard_ui(avibe_home: Path) -> None:
    pid = base.read_pid_file(avibe_home / "runtime/vibe-ui.pid")
    result = subprocess.run(
        ["/usr/sbin/lsof", "-nP", "-a", "-p", str(pid), f"-i4TCP:{base.PORT}", "-sTCP:LISTEN", "-Fn"],
        capture_output=True, text=True, timeout=10, check=False,
    )
    fields = [line for line in result.stdout.splitlines() if line.startswith(("p", "n"))]
    if result.returncode or fields != [f"p{pid}", f"n*:{base.PORT}"]:
        raise base.AttachAssertionError("script_ui_wildcard_unproved")


def _probe_ready_status(timeout: float = 2.0) -> tuple[int | None, dict[str, Any]]:
    """Probe `http://127.0.0.1:<PORT>/ready`, returning `(http_status, json_body)` even on HTTP 503."""
    url = f"http://127.0.0.1:{base.PORT}/ready"
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
            payload = json.loads(raw) if raw else {}
            return resp.status, payload if isinstance(payload, dict) else {}
    except urllib.error.HTTPError as err:
        try:
            raw = err.read()
            payload = json.loads(raw) if raw else {}
        except Exception:
            payload = {}
        return err.code, payload if isinstance(payload, dict) else {}
    except Exception:
        return None, {}


def _wait_for_workbench_ax(pid: int, *, timeout: float = 35.0, min_nodes: int = MIN_WORKBENCH_WEB_NODES) -> list[Any]:
    ax_helper.activate_app(pid)
    nodes: list[Any] = []
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        nodes = ax_helper.walk_app_ax_tree(pid)
        if sum(1 for n in nodes if n.in_web_area) >= min_nodes:
            return nodes
        time.sleep(1.2)
    return nodes


def _open_settings_general_via_ax(
    pid: int,
    copy: dict[str, Any],
    *,
    on_walk: Any = None,
) -> tuple[str, list[Any], dict[str, Any]]:
    def _walk() -> list[Any]:
        cur = ax_helper.walk_app_ax_tree(pid)
        if on_walk is not None:
            on_walk(cur)
        return cur

    ax_helper.activate_app(pid)
    time.sleep(0.4)
    _send_cmd_comma()
    nav_method = "cmd_comma"
    nodes: list[Any] = []
    state: dict[str, Any] = {}
    deadline = time.monotonic() + 12.0
    while time.monotonic() < deadline:
        nodes = _walk()
        state = _settings_general_state(nodes, copy)
        if state["hydrated"]:
            break
        time.sleep(0.8)

    if not state.get("hydrated"):
        click_res = ax_helper.click_matching_element(
            pid,
            roles=frozenset({"AXLink", "AXButton"}),
            in_web_area=True,
            label_substrings=(copy["open_settings_label"].lower(), "settings", "设置"),
            require_frame=True,
            verify_after=lambda cur: _settings_general_state(cur, copy)["hydrated"],
            on_walk=on_walk,
            settle_seconds=2.0,
        )
        nav_method = f"ax_settings_click:{click_res.get('method')}"
        nodes = _walk()
        state = _settings_general_state(nodes, copy)

    time.sleep(2.5)
    nodes = _walk()
    state = _settings_general_state(nodes, copy)
    return nav_method, nodes, state


def _wait_bundled_ready(app_proc: subprocess.Popen[bytes], runtime_id: str, timeout: float = 180.0) -> None:
    def probe() -> bool:
        if app_proc.poll() is not None:
            raise base.AttachAssertionError(f"desktop_exited_early_{app_proc.returncode}")
        status, ready = _probe_ready_status()
        if status != 200:
            return False
        if ready.get("ready") is not True or ready.get("desktop_runtime_id") != runtime_id:
            return False
        health = intel_smoke.local_json("/health")
        return isinstance(health, dict) and health.get("status") == "ok"

    intel_smoke.wait_for(probe, timeout)


def _bootstrap_migration_steps_ok(bootstrap_text: str) -> dict[str, bool]:
    events = mig.parse_migration_bootstrap_events(bootstrap_text)
    return {
        "precheck_ok": any(e["event"] == "migration.precheck" and e["outcome"] == "ok" for e in events),
        "stop_script_ok": any(e["event"] == "migration.step" and e["step"] == "stop_script" and e["outcome"] == "ok" for e in events),
        "start_bundled_ok": any(e["event"] == "migration.step" and e["step"] == "start_bundled" and e["outcome"] == "ok" for e in events),
        "install_trampoline_ok": any(e["event"] == "migration.step" and e["step"] == "install_trampoline" and e["outcome"] == "ok" for e in events),
        "completed_logged": any(e["event"] == "migration.completed" for e in events),
    }


# ---------------------------------------------------------------------------
# Pure evaluators (unit-tested fail-closed contracts for every RC8 row)
# ---------------------------------------------------------------------------


def evaluate_r1a_script_accept(
    *,
    ask_seen: bool,
    pre_accept_destructive_events: list[dict[str, str]],
    accept_clicked: bool,
    accept_click_method: str,
    bootstrap_steps: dict[str, bool],
    ax_progress_notices_seen: list[str],
    toast_seen: bool,
    ready_payload: dict[str, Any],
    expected_runtime_id: str,
    version_payload: dict[str, Any],
    expected_version: str,
    home_record: dict[str, Any] | None,
    trampoline_version_ok: bool,
    trampoline_stop_summary: dict[str, Any],
    settings_managed_visible: bool,
    settings_offer_action_absent: bool,
    relaunch_ask_absent: bool,
    cli_autostart_enabled_before: bool = True,
    login_agent_state: dict[str, Any] | None = None,
) -> dict[str, Any]:
    failures: list[str] = []
    if not cli_autostart_enabled_before:
        failures.append("r1a_cli_autostart_not_enabled_before")
    if not ask_seen:
        failures.append("r1a_ask_dialog_not_shown")
    if pre_accept_destructive_events:
        failures.append("r1a_destructive_migration_before_accept")
    if not accept_clicked:
        failures.append("r1a_accept_button_not_clicked")
    for step_key in ("precheck_ok", "stop_script_ok", "start_bundled_ok", "install_trampoline_ok", "completed_logged"):
        if not bootstrap_steps.get(step_key):
            failures.append(f"r1a_missing_{step_key}")
    if not toast_seen:
        failures.append("r1a_completion_toast_not_observed")
    if not (
        isinstance(ready_payload, dict)
        and ready_payload.get("ready") is True
        and ready_payload.get("desktop_runtime_id") == expected_runtime_id
    ):
        failures.append("r1a_bundled_runtime_not_serving")
    if not (
        isinstance(version_payload, dict)
        and version_payload.get("managed_by") == "desktop"
        and version_payload.get("current") == expected_version
    ):
        failures.append("r1a_version_not_desktop_managed")
    migrated_at = home_record.get("migrated_at") if isinstance(home_record, dict) else None
    in_progress = home_record.get("in_progress") if isinstance(home_record, dict) else None
    if not (isinstance(migrated_at, str) and migrated_at.strip()) or in_progress is not None:
        failures.append("r1a_migration_state_not_completed")
    if (
        not isinstance(home_record, dict)
        or home_record.get("autostart_was_on") is not True
        or bool(home_record.get("desktop_autostart_pending"))
    ):
        failures.append("r1a_autostart_handoff_state_invalid")
    agent_state = login_agent_state if isinstance(login_agent_state, dict) else {}
    if not (agent_state.get("old_plist_absent") and agent_state.get("old_agent_unloaded")):
        failures.append("r1a_old_login_agent_still_present")
    if not (agent_state.get("desktop_plist_present") and agent_state.get("desktop_plist_valid")):
        failures.append("r1a_desktop_login_agent_missing_or_invalid")
    if not trampoline_version_ok:
        failures.append("r1a_trampoline_version_failed")
    if not (
        trampoline_stop_summary.get("plain_refused_code")
        and trampoline_stop_summary.get("agent_refused_code")
        and trampoline_stop_summary.get("plain_refusal_text_ok")
        and trampoline_stop_summary.get("agent_refusal_text_ok")
        and trampoline_stop_summary.get("pids_and_starts_unchanged")
    ):
        failures.append("r1a_trampoline_stop_refusal_failed")
    if not settings_managed_visible or not settings_offer_action_absent:
        failures.append("r1a_settings_not_showing_managed")
    if not relaunch_ask_absent:
        failures.append("r1a_ask_reappeared_on_relaunch")

    summary = {
        "ask_seen": ask_seen,
        "accept_clicked": accept_clicked,
        "accept_click_method": accept_click_method,
        "bootstrap_steps": bootstrap_steps,
        "ax_progress_notices_seen": ax_progress_notices_seen,
        "toast_seen": toast_seen,
        "managed_by": version_payload.get("managed_by") if isinstance(version_payload, dict) else None,
        "running_version": version_payload.get("current") if isinstance(version_payload, dict) else None,
        "migrated_at_recorded": isinstance(migrated_at, str) and bool(migrated_at.strip()),
        "in_progress_cleared": in_progress is None,
        "cli_autostart_enabled_before": cli_autostart_enabled_before,
        "autostart_was_on_recorded": isinstance(home_record, dict) and home_record.get("autostart_was_on") is True,
        "desktop_autostart_pending_cleared": isinstance(home_record, dict)
        and not bool(home_record.get("desktop_autostart_pending")),
        "login_agent_state": agent_state,
        "trampoline_version_ok": trampoline_version_ok,
        "trampoline_stop_refusal": trampoline_stop_summary,
        "settings_managed_visible": settings_managed_visible,
        "settings_offer_action_absent": settings_offer_action_absent,
        "relaunch_ask_absent": relaunch_ask_absent,
        "failures": failures,
    }
    if failures:
        raise base.AttachAssertionError(failures[0], summary)
    return summary


def evaluate_r1b_decline_and_settings(
    *,
    ask_seen: bool,
    decline_clicked: bool,
    decline_click_method: str,
    dialog_closed_after_decline: bool,
    home_record: dict[str, Any] | None,
    service_pids_unchanged: bool,
    version_payload: dict[str, Any],
    expected_version: str,
    relaunch_ask_absent: bool,
    settings_hydrated: bool,
    settings_row_visible: bool,
    settings_action_clicked: bool,
    settings_action_click_method: str,
    reopened_dialog_visible: bool,
    second_decline_clicked: bool,
    final_service_pids_unchanged: bool,
) -> dict[str, Any]:
    failures: list[str] = []
    if not ask_seen:
        failures.append("r1b_ask_dialog_not_shown")
    if not decline_clicked or not dialog_closed_after_decline:
        failures.append("r1b_decline_did_not_close_dialog")
    dismissed = bool(home_record.get("offer_dismissed")) if isinstance(home_record, dict) else False
    in_progress = home_record.get("in_progress") if isinstance(home_record, dict) else None
    migrated_at = home_record.get("migrated_at") if isinstance(home_record, dict) else None
    if not dismissed or in_progress is not None or migrated_at is not None:
        failures.append("r1b_offer_dismissed_state_invalid")
    if not service_pids_unchanged:
        failures.append("r1b_service_mutated_after_decline")
    if not (
        isinstance(version_payload, dict)
        and version_payload.get("current") == expected_version
        and version_payload.get("managed_by") is None
    ):
        failures.append("r1b_service_not_unmanaged_script")
    if not relaunch_ask_absent:
        failures.append("r1b_ask_reappeared_after_decline")
    if not settings_hydrated or not settings_row_visible:
        failures.append("r1b_settings_takeover_row_missing")
    if not settings_action_clicked or not reopened_dialog_visible:
        failures.append("r1b_settings_row_did_not_reopen_dialog")
    if not second_decline_clicked or not final_service_pids_unchanged:
        failures.append("r1b_post_reopen_close_failed")

    summary = {
        "ask_seen": ask_seen,
        "decline_clicked": decline_clicked,
        "decline_click_method": decline_click_method,
        "dialog_closed_after_decline": dialog_closed_after_decline,
        "offer_dismissed": dismissed,
        "service_pids_unchanged": service_pids_unchanged,
        "relaunch_ask_absent": relaunch_ask_absent,
        "settings_hydrated": settings_hydrated,
        "settings_row_visible": settings_row_visible,
        "settings_action_clicked": settings_action_clicked,
        "settings_action_click_method": settings_action_click_method,
        "reopened_dialog_visible": reopened_dialog_visible,
        "second_decline_clicked": second_decline_clicked,
        "final_service_pids_unchanged": final_service_pids_unchanged,
        "failures": failures,
    }
    if failures:
        raise base.AttachAssertionError(failures[0], summary)
    return summary


def evaluate_r2_desktop_only(
    *,
    ax_trusted: bool,
    ready_payload: dict[str, Any],
    expected_runtime_id: str,
    version_payload: dict[str, Any],
    expected_version: str,
    home_web_area_nodes: int,
    home_takeover_hits: list[str],
    settings_state: dict[str, Any],
    settings_takeover_hits: list[str],
    migration_state_file_exists: bool,
) -> dict[str, Any]:
    failures: list[str] = []
    if not ax_trusted:
        failures.append("r2_ax_not_trusted")
    if not (
        isinstance(ready_payload, dict)
        and ready_payload.get("ready") is True
        and ready_payload.get("desktop_runtime_id") == expected_runtime_id
    ):
        failures.append("r2_bundled_runtime_not_serving")
    if not (
        isinstance(version_payload, dict)
        and version_payload.get("managed_by") == "desktop"
        and version_payload.get("current") == expected_version
    ):
        failures.append("r2_version_not_desktop_managed")
    if home_web_area_nodes < MIN_WORKBENCH_WEB_NODES:
        failures.append("r2_home_web_area_not_hydrated")
    if home_takeover_hits:
        failures.append("r2_home_takeover_dialog_appeared")
    if not settings_state.get("hydrated"):
        failures.append("r2_settings_general_not_hydrated")
    if not settings_state.get("desktop_shell_setting_visible"):
        failures.append("r2_desktop_shell_setting_missing")
    if settings_takeover_hits:
        failures.append("r2_settings_takeover_row_appeared")
    if migration_state_file_exists:
        failures.append("r2_unexpected_migration_journal_created")

    summary = {
        "ax_trusted": ax_trusted,
        "managed_by": version_payload.get("managed_by") if isinstance(version_payload, dict) else None,
        "running_version": version_payload.get("current") if isinstance(version_payload, dict) else None,
        "home_web_area_nodes": home_web_area_nodes,
        "home_takeover_hits_count": len(home_takeover_hits),
        "settings_general": settings_state,
        "settings_takeover_hits_count": len(settings_takeover_hits),
        "migration_journal_absent": not migration_state_file_exists,
        "failures": failures,
    }
    if failures:
        raise base.AttachAssertionError(failures[0], summary)
    return summary


def _r3_enforces_no_relaunch_ask(release_tag: str) -> bool:
    """Enforce Product's post-rollback no-ask + Settings-row contract on rc9+ and stable.

    Only exact legacy rc8 tags (`gh-v3.2.15rc8` / `v3.2.15rc8`) retain the pre-fix
    compatibility branch; every other tag (including malformed/whitespace-padded
    strings) enforces the strict post-rc8 contract.
    """
    return release_tag not in {"gh-v3.2.15rc8", "v3.2.15rc8"}


def evaluate_r3_unrecovered_fault_and_recovery(
    *,
    ask_seen: bool,
    accept_clicked: bool,
    rollback_incomplete_logged: bool,
    unrecovered_card_do_seen: bool,
    unrecovered_card_why_seen: bool,
    unrecovered_retry_visible: bool,
    journal_preserved_while_unrecovered: bool,
    vibe_start_exit_code: int,
    retry_clicked: bool,
    retry_click_method: str,
    journal_recovery_rolled_back_logged: bool,
    journal_cleared_after_recovery: bool,
    recovered_workbench_nodes: int,
    recovered_unrecovered_card_absent: bool,
    recovered_ready_unmanaged: bool,
    relaunch_workbench_nodes: int,
    relaunch_unrecovered_card_absent: bool,
    relaunch_ask_dialog_visible: bool = False,
    relaunch_ask_dismissed: bool = False,
    relaunch_post_dismiss_workbench_nodes: int = 0,
    enforce_no_relaunch_ask: bool = True,
    relaunch_settings_hydrated: bool = False,
    relaunch_settings_row_visible: bool = False,
    relaunch_settings_action_clicked: bool = False,
    relaunch_settings_action_click_method: str = "none",
    relaunch_settings_reopened_dialog_visible: bool = False,
    relaunch_settings_reopened_dialog_dismissed: bool = False,
) -> dict[str, Any]:
    failures: list[str] = []
    if not ask_seen:
        failures.append("r3_ask_dialog_not_shown")
    if not accept_clicked:
        failures.append("r3_accept_not_clicked")
    if not rollback_incomplete_logged:
        failures.append("r3_rollback_incomplete_not_logged")
    if not (unrecovered_card_do_seen and unrecovered_card_why_seen and unrecovered_retry_visible):
        failures.append("r3_unrecovered_cli_card_not_shown")
    if not journal_preserved_while_unrecovered:
        failures.append("r3_journal_not_preserved_on_unrecovered")
    if vibe_start_exit_code != 0:
        failures.append(f"r3_literal_vibe_start_exit_{vibe_start_exit_code}")
    if not retry_clicked:
        failures.append("r3_literal_retry_not_clicked")
    if not journal_recovery_rolled_back_logged:
        failures.append("r3_journal_recovery_rolled_back_not_logged")
    if not journal_cleared_after_recovery:
        failures.append("r3_journal_not_cleared_after_recovery")
    if recovered_workbench_nodes < MIN_WORKBENCH_WEB_NODES or not recovered_unrecovered_card_absent:
        failures.append("r3_did_not_exit_unrecovered_card_to_workbench")
    if not recovered_ready_unmanaged:
        failures.append("r3_recovered_service_not_unmanaged")
    if not relaunch_unrecovered_card_absent:
        failures.append("r3_relaunch_returned_to_unrecovered_card")
    elif enforce_no_relaunch_ask:
        if relaunch_ask_dialog_visible:
            failures.append("r3_relaunch_unexpected_ask_dialog")
        elif relaunch_workbench_nodes < MIN_WORKBENCH_WEB_NODES:
            failures.append("r3_relaunch_returned_to_unrecovered_card")
        elif not (relaunch_settings_hydrated and relaunch_settings_row_visible):
            failures.append("r3_relaunch_settings_takeover_row_missing")
        elif not (relaunch_settings_action_clicked and relaunch_settings_reopened_dialog_visible):
            failures.append("r3_relaunch_settings_row_did_not_reopen_dialog")
        elif not relaunch_settings_reopened_dialog_dismissed:
            failures.append("r3_relaunch_settings_reopened_dialog_not_dismissed")
    else:
        relaunch_direct_workbench = (
            not relaunch_ask_dialog_visible
            and relaunch_workbench_nodes >= MIN_WORKBENCH_WEB_NODES
        )
        relaunch_ask_over_live_workbench = (
            relaunch_ask_dialog_visible
            and relaunch_ask_dismissed
            and relaunch_post_dismiss_workbench_nodes >= MIN_WORKBENCH_WEB_NODES
        )
        if not (relaunch_direct_workbench or relaunch_ask_over_live_workbench):
            failures.append("r3_relaunch_returned_to_unrecovered_card")

    summary = {
        "fault_injected": "obstructed_avibe_attachments_dir_with_regular_file",
        "expected_state_table_card": "takeover_unrecovered_cli",
        "ask_seen": ask_seen,
        "accept_clicked": accept_clicked,
        "rollback_incomplete_logged": rollback_incomplete_logged,
        "unrecovered_card_do_seen": unrecovered_card_do_seen,
        "unrecovered_card_why_seen": unrecovered_card_why_seen,
        "unrecovered_retry_visible": unrecovered_retry_visible,
        "journal_preserved_while_unrecovered": journal_preserved_while_unrecovered,
        "literal_vibe_start_exit_code": vibe_start_exit_code,
        "literal_retry_clicked": retry_clicked,
        "literal_retry_click_method": retry_click_method,
        "journal_recovery_rolled_back_logged": journal_recovery_rolled_back_logged,
        "journal_cleared_after_recovery": journal_cleared_after_recovery,
        "recovered_workbench_nodes": recovered_workbench_nodes,
        "recovered_unrecovered_card_absent": recovered_unrecovered_card_absent,
        "recovered_ready_unmanaged": recovered_ready_unmanaged,
        "relaunch_no_ask_enforced": enforce_no_relaunch_ask,
        "relaunch_workbench_nodes": relaunch_workbench_nodes,
        "relaunch_unrecovered_card_absent": relaunch_unrecovered_card_absent,
        "relaunch_ask_dialog_visible": relaunch_ask_dialog_visible,
        "relaunch_ask_dismissed": relaunch_ask_dismissed,
        "relaunch_post_dismiss_workbench_nodes": relaunch_post_dismiss_workbench_nodes,
        "relaunch_settings_hydrated": relaunch_settings_hydrated,
        "relaunch_settings_row_visible": relaunch_settings_row_visible,
        "relaunch_settings_action_clicked": relaunch_settings_action_clicked,
        "relaunch_settings_action_click_method": relaunch_settings_action_click_method,
        "relaunch_settings_reopened_dialog_visible": relaunch_settings_reopened_dialog_visible,
        "relaunch_settings_reopened_dialog_dismissed": relaunch_settings_reopened_dialog_dismissed,
        "failures": failures,
    }
    if failures:
        raise base.AttachAssertionError(failures[0], summary)
    return summary


def evaluate_r5_desktop_upgrade_from_prev(
    *,
    prev_version: str,
    prev_ready_ok: bool,
    prev_migration_journal_absent: bool,
    new_version: str,
    new_ready_payload: dict[str, Any],
    expected_new_runtime_id: str,
    new_version_payload: dict[str, Any],
    home_web_area_nodes: int,
    home_takeover_hits: list[str],
    settings_state: dict[str, Any],
    settings_takeover_hits: list[str],
    new_migration_state_file_exists: bool,
) -> dict[str, Any]:
    failures: list[str] = []
    if not prev_ready_ok:
        failures.append("r5_prev_desktop_failed_to_start")
    if not prev_migration_journal_absent:
        failures.append("r5_prev_desktop_created_migration_journal")
    if not (
        isinstance(new_ready_payload, dict)
        and new_ready_payload.get("ready") is True
        and new_ready_payload.get("desktop_runtime_id") == expected_new_runtime_id
    ):
        failures.append("r5_new_desktop_runtime_not_serving")
    if not (
        isinstance(new_version_payload, dict)
        and new_version_payload.get("managed_by") == "desktop"
        and new_version_payload.get("current") == new_version
    ):
        failures.append("r5_new_version_not_desktop_managed")
    if home_web_area_nodes < MIN_WORKBENCH_WEB_NODES:
        failures.append("r5_home_web_area_not_hydrated")
    if home_takeover_hits:
        failures.append("r5_home_takeover_dialog_appeared")
    if not settings_state.get("hydrated") or not settings_state.get("desktop_shell_setting_visible"):
        failures.append("r5_settings_general_not_hydrated")
    if settings_takeover_hits:
        failures.append("r5_settings_takeover_row_appeared")
    if new_migration_state_file_exists:
        failures.append("r5_unexpected_migration_journal_created")

    summary = {
        "prev_version": prev_version,
        "new_version": new_version,
        "prev_ready_ok": prev_ready_ok,
        "prev_migration_journal_absent": prev_migration_journal_absent,
        "new_managed_by": new_version_payload.get("managed_by") if isinstance(new_version_payload, dict) else None,
        "new_running_version": new_version_payload.get("current") if isinstance(new_version_payload, dict) else None,
        "home_web_area_nodes": home_web_area_nodes,
        "home_takeover_hits_count": len(home_takeover_hits),
        "settings_general": settings_state,
        "settings_takeover_hits_count": len(settings_takeover_hits),
        "migration_journal_absent": not new_migration_state_file_exists,
        "failures": failures,
    }
    if failures:
        raise base.AttachAssertionError(failures[0], summary)
    return summary


def evaluate_r6_lock_30s_migrating_card(
    *,
    ready_503_database_migrating_seen: bool,
    lock_held_seconds: float,
    first_line_starting_seen: bool,
    second_line_migrating_seen: bool,
    retry_absent_while_migrating: bool,
    auto_opened_ready_ok: bool,
    workbench_web_area_nodes: int,
    migrating_line_gone_after_open: bool,
    migration_state_file_exists: bool,
) -> dict[str, Any]:
    failures: list[str] = []
    if not ready_503_database_migrating_seen:
        failures.append("r6_ready_503_database_migrating_not_observed")
    if lock_held_seconds < LOCK_HOLD_SECONDS:
        failures.append("r6_lock_held_less_than_30s")
    if not first_line_starting_seen:
        failures.append("r6_starting_first_line_not_seen")
    if not second_line_migrating_seen:
        failures.append("r6_database_migrating_second_line_not_seen")
    if not retry_absent_while_migrating:
        failures.append("r6_unexpected_retry_button_while_migrating")
    if not auto_opened_ready_ok:
        failures.append("r6_did_not_become_ready_after_lock_release")
    if workbench_web_area_nodes < MIN_WORKBENCH_WEB_NODES or not migrating_line_gone_after_open:
        failures.append("r6_did_not_open_workbench_by_itself")
    if migration_state_file_exists:
        failures.append("r6_unexpected_migration_journal_created")

    summary = {
        "ready_503_database_migrating_seen": ready_503_database_migrating_seen,
        "lock_held_seconds": round(lock_held_seconds, 2),
        "first_line_starting_seen": first_line_starting_seen,
        "second_line_migrating_seen": second_line_migrating_seen,
        "retry_absent_while_migrating": retry_absent_while_migrating,
        "auto_opened_ready_ok": auto_opened_ready_ok,
        "workbench_web_area_nodes": workbench_web_area_nodes,
        "migrating_line_gone_after_open": migrating_line_gone_after_open,
        "migration_journal_absent": not migration_state_file_exists,
        "failures": failures,
    }
    if failures:
        raise base.AttachAssertionError(failures[0], summary)
    return summary


# ---------------------------------------------------------------------------
# Live macOS runners (signed notarized Avibe.app + real install.sh + AX)
# ---------------------------------------------------------------------------


def _wait_for_ask_dialog(pid: int, copy: dict[str, Any], *, timeout: float = 35.0) -> tuple[bool, list[Any]]:
    ax_helper.activate_app(pid)
    nodes: list[Any] = []
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        nodes = ax_helper.walk_app_ax_tree(pid)
        if (
            _contains_label(nodes, copy["dialog_title"])
            and _contains_label(nodes, copy["dialog_accept"])
            and _contains_label(nodes, copy["dialog_decline"])
        ):
            return True, nodes
        time.sleep(1.0)
    return False, nodes


def _poll_r1a_takeover_and_toast(
    *,
    pid: int,
    poll_exited: Any,
    bootstrap_log: Path,
    skip_lines: int,
    runtime_id: str,
    copy: dict[str, Any],
    deadline_seconds: float = 180.0,
    now_fn: Any = time.monotonic,
    sleep_fn: Any = time.sleep,
    walk_ax_fn: Any = None,
    activate_fn: Any = None,
    probe_ready_fn: Any = None,
) -> tuple[list[str], bool]:
    """Poll R1a take-over progress, bundled `/ready`, completion log, and 3s AX toast.

    Fails closed if the deadline expires without observing both bundled `/ready`
    for `runtime_id` and `migration.completed` inside the polling loop.
    """
    walk_ax = walk_ax_fn or ax_helper.walk_app_ax_tree
    activate = activate_fn or ax_helper.activate_app
    probe_ready = probe_ready_fn or _probe_ready_status

    activate(pid)
    progress_map = {
        "takeover_stopping": copy["progress_stopping"],
        "takeover_starting": copy["progress_starting"],
        "takeover_updating_cli": copy["progress_updating_cli"],
    }
    ax_progress_seen: list[str] = []
    toast_seen = False
    bundled_ready_at: float | None = None
    workbench_reload_at: float | None = None
    deadline = now_fn() + deadline_seconds
    while now_fn() < deadline:
        rc = poll_exited()
        if rc is not None:
            raise base.AttachAssertionError(f"r1a_desktop_exited_{rc}")
        if workbench_reload_at is None and bootstrap_log.is_file():
            cur_post = "\n".join(
                bootstrap_log.read_text(encoding="utf-8", errors="replace").splitlines()[skip_lines:]
            )
            if _bootstrap_migration_steps_ok(cur_post)["completed_logged"]:
                workbench_reload_at = now_fn()
                activate(pid)
        nodes = walk_ax(pid)
        for code, text in progress_map.items():
            if code not in ax_progress_seen and _contains_label(nodes, text):
                ax_progress_seen.append(code)
        if _contains_label(nodes, copy["toast_finished"]):
            toast_seen = True
        if bundled_ready_at is None:
            status_code, ready = probe_ready(timeout=1.5)
            if status_code == 200 and ready.get("ready") is True and ready.get("desktop_runtime_id") == runtime_id:
                bundled_ready_at = now_fn()
                activate(pid)
        if bundled_ready_at is not None and workbench_reload_at is not None:
            if toast_seen or (now_fn() - workbench_reload_at) >= 12.0:
                break
        elif bundled_ready_at is not None and (now_fn() - bundled_ready_at) >= 50.0:
            break
        sleep_fn(0.15 if (bundled_ready_at is not None or workbench_reload_at is not None) else 0.25)

    if bundled_ready_at is None:
        raise base.AttachAssertionError("r1a_poll_timeout_bundled_ready_not_observed")
    if workbench_reload_at is None:
        raise base.AttachAssertionError("r1a_poll_timeout_migration_completed_not_observed")
    return ax_progress_seen, toast_seen


R7_REFUSAL_HEADER = "These processes still use what the uninstall would delete, so nothing was removed:"
R7_QUIT_LINE = "  Quit Avibe Desktop, then run this again."
R7_STOP_THEM_LINE = "  Stop them, then run the uninstall again."
R7_KEPT_RUNNING_LINE = "Avibe Desktop runs this home's service, so the uninstall left it running."
R7_TRAMPOLINE_MARKER_LINE = "# AVIBE_DESKTOP_TRAMPOLINE_V1"
# Written by R7 before either uninstall; its bytes stand for the user's data.
R7_SENTINEL_REL = Path("state/r7-uninstall-sentinel.bin")
R7_DATABASE_REL = Path("state/vibe.sqlite")
R7_CONFIG_REL = Path("config/config.json")
# Data the uninstall must never delete, inventoried path by path (the service may add files).
R7_PROTECTED_DIRS = ("config", "state")
R7_MAX_INVENTORY = 5000
# Files a live service creates and removes on its own (SQLite side files, locks, temporaries).
R7_TRANSIENT_SUFFIXES = ("-wal", "-shm", "-journal", ".lock", ".tmp", ".pid")
R7_SYSTEM_PATH = ("/usr/bin", "/bin", "/usr/sbin", "/sbin")
R7_LOGIN_AGENT_REL = Path("Library/LaunchAgents/bot.avibe.autostart.plist")
CLI_LOGIN_AGENT_LABEL = "bot.avibe.autostart"
DESKTOP_LOGIN_AGENT_LABEL = "Avibe"
DESKTOP_LOGIN_AGENT_REL = Path("Library/LaunchAgents/Avibe.plist")
# Tags whose checked-out install.sh predates #6017; R7 is not run for exactly these.
R7_NOT_RUN_TAGS = frozenset({"gh-v3.2.15rc8", "v3.2.15rc8", "gh-v3.2.15rc9", "v3.2.15rc9"})


def _r7_runs_for(release_tag: str) -> bool:
    """R7 runs for every tag except the exact pre-#6017 ones (malformed tags run it strictly)."""
    return release_tag not in R7_NOT_RUN_TAGS


def _r7_inside(path: Path, root: Path) -> bool:
    try:
        return Path(os.path.realpath(path)).is_relative_to(Path(os.path.realpath(root)))
    except (OSError, ValueError):
        return False


def _r7_uninstall_env(
    *, home: Path, avibe_home: Path, bin_dir: Path, case_root: Path, desktop_env: dict[str, str]
) -> dict[str, str]:
    """The case's own env with launcher and uv discovery pinned inside the case home."""
    env = {
        key: desktop_env[key]
        for key in ("LANG", "LOGNAME", "USER", "XDG_CONFIG_HOME", "XDG_CACHE_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME")
        if key in desktop_env
    }
    env.update(
        HOME=str(home),
        AVIBE_HOME=str(avibe_home),
        TMPDIR=str(case_root / "t"),
        PATH=os.pathsep.join([str(bin_dir), *R7_SYSTEM_PATH]),
        UV_TOOL_BIN_DIR=str(bin_dir),
        UV_TOOL_DIR=str(home / ".local/share/uv/tools"),
        LC_ALL="C",
    )
    return env


R7_VIEW_SEPARATOR = "--r7-view--"


def _r7_installer_view(env: dict[str, str]) -> dict[str, Any] | None:
    """Ask the checked-out install.sh itself, under `env`, what its uninstall searches and would remove.

    Returns the launcher search directories, the removal candidates its own
    selection yields (managed launchers and the launcher markers it deletes),
    and its uv tool directory; None when it cannot answer.
    """
    try:
        source = base.INSTALL_SCRIPT.read_text(encoding="utf-8")
    except OSError:
        return None
    functions, separator, _ = source.rpartition('\nmain "$@"')
    if not separator:
        return None
    query = (
        "\nset +e\n"
        "launcher_search_dirs\n"
        f"printf '%s\\n' '{R7_VIEW_SEPARATOR}'\n"
        "r7_launchers=()\n"
        "while IFS= read -r r7_item; do r7_launchers+=(\"$r7_item\"); printf '%s\\n' \"$r7_item\"; done < <(managed_launchers)\n"
        "stale_launcher_markers \"${r7_launchers[@]}\"\n"
        f"printf '%s\\n' '{R7_VIEW_SEPARATOR}'\n"
        "uv_tool_dir \"$(find_uv || true)\"\n"
        f"printf '%s\\n' '{R7_VIEW_SEPARATOR}'\n"
    )
    try:
        res = subprocess.run(
            ["/bin/bash", "-c", functions + query],
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=60,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    sections: list[list[str]] = [[]]
    for line in res.stdout.decode("utf-8", errors="replace").splitlines():
        if line == R7_VIEW_SEPARATOR:
            sections.append([])
        elif line:
            sections[-1].append(line)
    if res.returncode != 0 or len(sections) != 4 or sections[3]:
        return None
    search, candidates, uv_dir = sections[0], sections[1], sections[2]
    if not search or len(uv_dir) != 1 or not all(line.startswith("/") for line in (*search, *candidates, *uv_dir)):
        return None
    return {
        "search_dirs": [Path(line) for line in search],
        "removal_candidates": [Path(line) for line in candidates],
        "uv_tool_dir": Path(uv_dir[0]),
    }


def r7_isolation_failures(
    *, case_root: Path, home: Path, avibe_home: Path, bin_dir: Path, env: dict[str, str]
) -> list[str]:
    """Prove, before any uninstall runs, that everything it could remove belongs to this case."""
    failures: list[str] = []
    pinned = (home, avibe_home, bin_dir, Path(env.get("UV_TOOL_DIR", "/")), Path(env.get("UV_TOOL_BIN_DIR", "/")))
    if not all(_r7_inside(path, case_root) for path in (*pinned, Path(env.get("TMPDIR", "/")))):
        failures.append("r7_isolation_path_outside_case")
    if not (
        env.get("HOME") == str(home)
        and env.get("AVIBE_HOME") == str(avibe_home)
        and avibe_home == home / ".avibe"
        and env.get("UV_TOOL_BIN_DIR") == str(bin_dir)
    ):
        failures.append("r7_isolation_env_not_the_case")
    if avibe_home.is_symlink() or not avibe_home.is_dir():
        failures.append("r7_isolation_home_not_real_directory")
    legacy = home / ".vibe_remote"
    if (legacy.exists() or legacy.is_symlink()) and not _r7_inside(legacy, case_root):
        failures.append("r7_isolation_legacy_home_outside_case")
    generations = avibe_home / "runtime/install-generations"
    if generations.is_symlink() or not _r7_inside(generations, case_root):
        failures.append("r7_isolation_generations_outside_case")
    for path in (home, avibe_home, *(avibe_home / name for name in (*R7_PROTECTED_DIRS, "runtime"))):
        if path.is_symlink():
            failures.append("r7_isolation_linked_data_path")
            break
    sentinel = avibe_home / R7_SENTINEL_REL
    if sentinel.exists() or sentinel.is_symlink() or not sentinel.parent.is_dir():
        failures.append("r7_isolation_sentinel_not_creatable")
    view = _r7_installer_view(env)
    if view is None:
        failures.append("r7_isolation_discovery_unavailable")
        view = {"search_dirs": [], "removal_candidates": [], "uv_tool_dir": case_root}
    if not _r7_inside(view["uv_tool_dir"], case_root):
        failures.append("r7_isolation_path_outside_case")
    if not all(_r7_inside(candidate, case_root) for candidate in view["removal_candidates"]):
        failures.append("r7_isolation_external_removal_candidate")
    for directory in view["search_dirs"]:
        if _r7_inside(directory, case_root):
            continue
        launcher = directory / "vibe"
        if launcher.exists() or launcher.is_symlink():
            failures.append("r7_isolation_external_vibe")
            break
        marker = directory / ".vibe.avibe-generation"
        if marker.exists() or marker.is_symlink():
            failures.append("r7_isolation_external_removal_candidate")
            break
    login_agent = home / R7_LOGIN_AGENT_REL
    if login_agent.exists() or login_agent.is_symlink():
        # Its removal would also boot the label out of the runner user's real launchd domain.
        failures.append("r7_isolation_login_agent_present")
    if shutil.which("vibe", path=env.get("PATH", "")) != str(bin_dir / "vibe"):
        failures.append("r7_isolation_effective_vibe_not_case_trampoline")
    return failures


def _r7_file_identity(path: Path, *, with_hash: bool) -> dict[str, Any]:
    try:
        st = path.lstat()
    except OSError:
        return {"present": False}
    if not stat.S_ISREG(st.st_mode):
        return {"present": False}
    identity: dict[str, Any] = {"present": True, "inode": st.st_ino, "size": st.st_size}
    if with_hash:
        identity["sha256"] = hashlib.sha256(path.read_bytes()).hexdigest()
    return identity


def _r7_raise(error: OSError) -> None:
    raise error


def _r7_kind(st: os.stat_result) -> str:
    if stat.S_ISLNK(st.st_mode):
        return "l"
    if stat.S_ISDIR(st.st_mode):
        return "d"
    if stat.S_ISREG(st.st_mode):
        return f"f:{st.st_size}"
    return "o"


def _r7_inventory(root: Path) -> dict[str, str] | None:
    """Every path beneath `root` with its kind and size (never following links).

    None when any directory cannot be read or the tree is too large: a
    traversal error is a failure, never a silently shorter inventory.
    """
    if root.is_symlink() or not root.is_dir():
        return {}
    found: dict[str, str] = {}
    try:
        for dirpath, dirnames, filenames in os.walk(root, onerror=_r7_raise, followlinks=False):
            for name in [*dirnames, *filenames]:
                path = Path(dirpath) / name
                found[path.relative_to(root).as_posix()] = _r7_kind(path.lstat())
                if len(found) > R7_MAX_INVENTORY:
                    return None
    except OSError:
        return None
    return found


def _r7_generations(root: Path) -> dict[str, Any]:
    """The install generations: present, a digest of every path with kind and size, and their launchers."""
    if not (root.exists() or root.is_symlink()):
        return {"present": False, "digest": "", "entries": 0, "launchers": 0}
    if root.is_symlink() or not root.is_dir():
        return {"present": False, "digest": None, "entries": 0, "launchers": 0}
    digest = hashlib.sha256()
    entries: list[str] = []
    launchers = 0
    try:
        for dirpath, dirnames, filenames in os.walk(root, onerror=_r7_raise, followlinks=False):
            for name in [*dirnames, *filenames]:
                path = Path(dirpath) / name
                rel = path.relative_to(root)
                entries.append(f"{rel.as_posix()}\t{_r7_kind(path.lstat())}")
                if len(rel.parts) == 3 and rel.parts[1:] == ("bin", "vibe"):
                    launchers += 1
    except OSError:
        return {"present": True, "digest": None, "entries": 0, "launchers": 0}
    for entry in sorted(entries):
        digest.update(entry.encode("utf-8", errors="surrogateescape") + b"\n")
    return {"present": True, "digest": digest.hexdigest(), "entries": len(entries), "launchers": launchers}


def _r7_create_sentinel(path: Path) -> bool:
    """Create the sentinel exclusively, never through a link."""
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags, 0o600)
    except OSError:
        return False
    try:
        os.write(fd, os.urandom(64))
    finally:
        os.close(fd)
    return True


def _r7_snapshot(avibe_home: Path, trampoline: Path) -> dict[str, Any]:
    """What R7 compares before and after each uninstall: launcher, service, data, generations."""
    trampoline_sha256 = ""
    trampoline_marked = False
    trampoline_executable = False
    try:
        st = trampoline.lstat()
        if stat.S_ISREG(st.st_mode):
            raw = trampoline.read_bytes()
            trampoline_sha256 = hashlib.sha256(raw).hexdigest()
            trampoline_marked = R7_TRAMPOLINE_MARKER_LINE in raw.decode("utf-8", errors="replace").splitlines()[:5]
            trampoline_executable = bool(st.st_mode & stat.S_IXUSR) and os.access(trampoline, os.X_OK)
    except OSError:
        pass
    service_pid = _r7_pid(avibe_home / "runtime/vibe.pid")
    ui_pid = _r7_pid(avibe_home / "runtime/vibe-ui.pid")
    home_is_dir = avibe_home.is_dir() and not avibe_home.is_symlink()
    ready = intel_smoke.local_json("/ready")
    generations = _r7_generations(avibe_home / "runtime/install-generations")
    return {
        "trampoline_sha256": trampoline_sha256,
        "trampoline_marked": trampoline_marked,
        "trampoline_executable": trampoline_executable,
        "service_pid": service_pid,
        "ui_pid": ui_pid,
        "service_lstart": mig._pid_lstart(service_pid),
        "ui_lstart": mig._pid_lstart(ui_pid),
        "service_alive": base.pid_alive(service_pid),
        "ui_alive": base.pid_alive(ui_pid),
        "home_is_dir": home_is_dir,
        "home_entries": sorted(entry.name for entry in avibe_home.iterdir()) if home_is_dir else [],
        "protected_inventory": {
            name: _r7_inventory(avibe_home / name) if home_is_dir else [] for name in R7_PROTECTED_DIRS
        },
        "config": _r7_file_identity(avibe_home / R7_CONFIG_REL, with_hash=True),
        "sentinel": _r7_file_identity(avibe_home / R7_SENTINEL_REL, with_hash=True),
        # A live service writes its database: same file, not empty.
        "database": _r7_file_identity(avibe_home / R7_DATABASE_REL, with_hash=False),
        "generations_present": generations["present"],
        "generations_digest": generations["digest"],
        "generations_entries": generations["entries"],
        "generations_launchers": generations["launchers"],
        "ready_ok": isinstance(ready, dict) and ready.get("ready") is True,
        "ready_runtime_id": ready.get("desktop_runtime_id") if isinstance(ready, dict) else None,
    }


def _r7_pid(path: Path) -> int:
    try:
        return base.read_pid_file(path)
    except (OSError, ValueError):
        return 0


def _r7_run_uninstall(*, purge: bool, env: dict[str, str], case_root: Path) -> dict[str, Any]:
    """Run the old install's own uninstall; keep only fixed facts about its output, never its text."""
    args = ["/bin/bash", str(base.INSTALL_SCRIPT), "--uninstall", *(("--purge", "--yes") if purge else ())]
    res = subprocess.run(
        args,
        cwd=case_root,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        timeout=180,
        check=False,
    )
    output = res.stdout.decode("utf-8", errors="replace")
    lines = output.rstrip().splitlines()
    last = lines[-1] if lines else ""
    return {
        "exit_code": res.returncode,
        "last_line_is_quit_desktop": last == R7_QUIT_LINE,
        "last_line_is_stop_them": last == R7_STOP_THEM_LINE,
        "refusal_header_seen": R7_REFUSAL_HEADER in output,
        "kept_running_line_seen": R7_KEPT_RUNNING_LINE in output,
        "listed_process_count": sum(1 for line in lines if line.startswith("  pid ")),
    }


def _r7_service_unchanged(before: dict[str, Any], after: dict[str, Any]) -> bool:
    return (
        type(before.get("service_pid")) is int
        and type(before.get("ui_pid")) is int
        and before["service_pid"] > 0
        and before["ui_pid"] > 0
        and after.get("service_pid") == before["service_pid"]
        and after.get("ui_pid") == before["ui_pid"]
        and isinstance(before.get("service_lstart"), str)
        and isinstance(before.get("ui_lstart"), str)
        and bool(before["service_lstart"])
        and bool(before["ui_lstart"])
        and after.get("service_lstart") == before["service_lstart"]
        and after.get("ui_lstart") == before["ui_lstart"]
        and after.get("service_alive") is True
        and after.get("ui_alive") is True
    )


def _r7_trampoline_unchanged(before: dict[str, Any], after: dict[str, Any]) -> bool:
    sha = before.get("trampoline_sha256")
    return (
        isinstance(sha, str)
        and len(sha) == 64
        and after.get("trampoline_sha256") == sha
        and after.get("trampoline_marked") is True
        and after.get("trampoline_executable") is True
    )


def _r7_same_file(before: Any, after: Any, *, same_bytes: bool) -> bool:
    if not (isinstance(before, dict) and isinstance(after, dict)):
        return False
    if not (before.get("present") is True and after.get("present") is True):
        return False
    if type(before.get("inode")) is not int or after.get("inode") != before["inode"]:
        return False
    if same_bytes:
        sha = before.get("sha256")
        return isinstance(sha, str) and len(sha) == 64 and after.get("sha256") == sha and after.get("size") == before.get("size")
    return type(after.get("size")) is int and after["size"] > 0


def _r7_parse_file_size(entry: Any) -> int | None:
    if isinstance(entry, str) and entry.startswith("f:") and entry[2:].isascii() and entry[2:].isdigit():
        return int(entry[2:])
    return None


def _r7_safe_kind_token(entry: Any) -> str | None:
    if entry in {"d", "l", "o"}:
        return entry
    size = _r7_parse_file_size(entry)
    return f"f:{size}" if size is not None else None


def _r7_path_outcome(full_path: str, before_entry: Any, after_entry: Any) -> str:
    """Classify one protected path across snapshots using closed kind/size tokens only."""
    rel_path = full_path.split("/", 1)[1] if "/" in full_path else full_path
    if rel_path.endswith(R7_TRANSIENT_SUFFIXES):
        return "transient"
    before_tok = _r7_safe_kind_token(before_entry)
    after_tok = _r7_safe_kind_token(after_entry)
    if before_entry is None and after_tok is not None:
        return "added"
    if before_tok is None:
        return "invalid"
    if after_tok is None:
        return "missing"
    before_size = _r7_parse_file_size(before_tok)
    after_size = _r7_parse_file_size(after_tok)
    if before_size is not None:
        if after_size is None:
            return "kind_changed"
        if full_path == R7_DATABASE_REL.as_posix():
            if after_size == 0:
                return "truncated_to_zero"
            return "unchanged" if after_size == before_size else "size_changed"
        if before_size > 0 and after_size == 0:
            return "truncated_to_zero"
        return "unchanged" if after_size == before_size else "size_changed"
    return "unchanged" if after_tok == before_tok else "kind_changed"


def _r7_compare_protected_paths(before: dict[str, Any], after: dict[str, Any]) -> dict[str, Any]:
    """Closed-field before/after kind+size report for every protected config/ and state/ path (no content)."""
    before_inventory = before.get("protected_inventory")
    after_inventory = after.get("protected_inventory")
    paths: dict[str, dict[str, str | None]] = {}
    changed: dict[str, dict[str, str | None]] = {}
    unreadable_dirs: list[str] = []
    for name in R7_PROTECTED_DIRS:
        kept = before_inventory.get(name) if isinstance(before_inventory, dict) else None
        now = after_inventory.get(name) if isinstance(after_inventory, dict) else None
        if not (isinstance(kept, dict) and kept and isinstance(now, dict)):
            unreadable_dirs.append(name)
        all_rels = sorted(
            (set(kept) if isinstance(kept, dict) else set()) | (set(now) if isinstance(now, dict) else set())
        )
        for rel in all_rels:
            if not isinstance(rel, str):
                continue
            full_path = f"{name}/{rel}"
            b_raw = kept.get(rel) if isinstance(kept, dict) else None
            a_raw = now.get(rel) if isinstance(now, dict) else None
            b_tok = _r7_safe_kind_token(b_raw)
            a_tok = _r7_safe_kind_token(a_raw)
            outcome = _r7_path_outcome(full_path, b_raw, a_raw)
            paths[full_path] = {"before": b_tok, "after": a_tok}
            if b_tok != a_tok or outcome not in {"unchanged", "transient"}:
                changed[full_path] = {"before": b_tok, "after": a_tok, "outcome": outcome}
    return {
        "paths": paths,
        "changed": changed,
        "unreadable_dirs": unreadable_dirs,
    }


def _r7_data_kept(before: dict[str, Any], after: dict[str, Any]) -> bool:
    """Nothing the user had is gone or truncated: home entries, every config/state path, config, sentinel, database.

    A path under config/ or state/ that stays present with the same kind may
    change size while the live service runs, except a non-empty file may never
    shrink to 0 bytes (truncated), config and sentinel stay byte-identical, and
    the database stays the same non-empty file.
    """
    entries = before.get("home_entries")
    if not (
        after.get("home_is_dir") is True
        and isinstance(entries, list)
        and bool(entries)
        and set(entries) <= set(after.get("home_entries") or [])
    ):
        return False
    before_inventory = before.get("protected_inventory")
    after_inventory = after.get("protected_inventory")
    if not (isinstance(before_inventory, dict) and isinstance(after_inventory, dict)):
        return False
    for name in R7_PROTECTED_DIRS:
        kept = before_inventory.get(name)
        now = after_inventory.get(name)
        if not (isinstance(kept, dict) and kept and isinstance(now, dict)):
            return False
        for path, kind in kept.items():
            if path.endswith(R7_TRANSIENT_SUFFIXES):
                continue
            if _r7_path_outcome(f"{name}/{path}", kind, now.get(path)) not in {"unchanged", "size_changed"}:
                return False
    return (
        _r7_same_file(before.get("config"), after.get("config"), same_bytes=True)
        and _r7_same_file(before.get("sentinel"), after.get("sentinel"), same_bytes=True)
        and _r7_same_file(before.get("database"), after.get("database"), same_bytes=False)
    )


def _r7_serving(snapshot: dict[str, Any], expected_runtime_id: str) -> bool:
    return (
        isinstance(expected_runtime_id, str)
        and bool(expected_runtime_id)
        and snapshot.get("ready_ok") is True
        and snapshot.get("ready_runtime_id") == expected_runtime_id
    )


def evaluate_r7_preflight(
    *, isolation_failures: list[str], before: dict[str, Any], expected_runtime_id: str
) -> list[str]:
    """Before any uninstall: the case is isolated and Desktop-managed, with everything R7 compares present."""
    failures = [code for code in isolation_failures if isinstance(code, str) and code.startswith("r7_isolation_")]
    if len(failures) != len(isolation_failures):
        failures.append("r7_isolation_unrecognised")
    digest = before.get("generations_digest")
    entries = before.get("generations_entries")
    launchers = before.get("generations_launchers")
    if not (
        before.get("trampoline_marked") is True
        and before.get("trampoline_executable") is True
        and before.get("service_alive") is True
        and before.get("ui_alive") is True
        and before.get("home_is_dir") is True
        and _r7_data_kept(before, before)
        and _r7_serving(before, expected_runtime_id)
    ):
        failures.append("r7_precondition_not_desktop_managed")
    # The service's identity is complete before anything runs, so a later mismatch is a real change.
    if not _r7_service_unchanged(before, before):
        failures.append("r7_precondition_service_identity_incomplete")
    # An installed generation to remove: the tree reads completely and holds at least one launcher.
    if not (
        before.get("generations_present") is True
        and isinstance(digest, str)
        and len(digest) == 64
        and type(entries) is int
        and entries > 0
        and type(launchers) is int
        and launchers > 0
    ):
        failures.append("r7_precondition_generations_not_installed")
    return failures


def evaluate_r7_purge(
    *, before: dict[str, Any], purge_run: dict[str, Any], after_purge: dict[str, Any], expected_runtime_id: str
) -> list[str]:
    """(i) --purge while the Desktop runs: refuses, deletes nothing, names the Desktop."""
    failures: list[str] = []
    exit_code = purge_run.get("exit_code")
    if not (type(exit_code) is int and exit_code != 0):
        failures.append("r7_purge_not_refused")
    if purge_run.get("refusal_header_seen") is not True:
        failures.append("r7_purge_refusal_header_missing")
    count = purge_run.get("listed_process_count")
    if not (type(count) is int and count > 0):
        failures.append("r7_purge_no_process_listed")
    if purge_run.get("last_line_is_quit_desktop") is not True or purge_run.get("last_line_is_stop_them") is not False:
        failures.append("r7_purge_last_line_wrong")
    if not _r7_data_kept(before, after_purge):
        failures.append("r7_purge_deleted_data")
    digest = before.get("generations_digest")
    if not (
        after_purge.get("generations_present") is True
        and isinstance(digest, str)
        and len(digest) == 64
        and after_purge.get("generations_digest") == digest
    ):
        failures.append("r7_purge_changed_generations")
    if not _r7_trampoline_unchanged(before, after_purge):
        failures.append("r7_purge_trampoline_changed")
    if not _r7_service_unchanged(before, after_purge):
        failures.append("r7_purge_service_disturbed")
    if not _r7_serving(after_purge, expected_runtime_id):
        failures.append("r7_purge_runtime_not_serving")
    return failures


def evaluate_r7_plain(
    *, before: dict[str, Any], plain_run: dict[str, Any], after_plain: dict[str, Any], expected_runtime_id: str
) -> list[str]:
    """(ii) without --purge: removes the old install only; the Desktop keeps running."""
    failures: list[str] = []
    exit_code = plain_run.get("exit_code")
    if not (type(exit_code) is int and exit_code == 0):
        failures.append("r7_uninstall_failed")
    if plain_run.get("refusal_header_seen") is not False:
        failures.append("r7_uninstall_refused")
    if plain_run.get("kept_running_line_seen") is not True:
        failures.append("r7_uninstall_kept_running_line_missing")
    if not (after_plain.get("generations_present") is False and after_plain.get("generations_digest") == ""):
        failures.append("r7_uninstall_generations_kept")
    if not _r7_data_kept(before, after_plain):
        failures.append("r7_uninstall_deleted_data")
    if not _r7_trampoline_unchanged(before, after_plain):
        failures.append("r7_uninstall_trampoline_changed")
    if not _r7_service_unchanged(before, after_plain):
        failures.append("r7_uninstall_service_disturbed")
    if not _r7_serving(after_plain, expected_runtime_id):
        failures.append("r7_uninstall_runtime_not_serving")
    return failures


def _r7_details(
    phase: str,
    failures: list[str],
    *,
    before: dict[str, Any] | None = None,
    after_purge: dict[str, Any] | None = None,
    after_plain: dict[str, Any] | None = None,
    **runs: dict[str, Any],
) -> dict[str, Any]:
    """Closed-field evidence: phase, failure codes, each run's facts, and before/after kind+size per protected path."""
    details: dict[str, Any] = {"phase": phase, "failures": list(failures)}
    for name, run in runs.items():
        details[name] = {
            "exit_code": run.get("exit_code") if type(run.get("exit_code")) is int else None,
            "last_line_is_quit_desktop": run.get("last_line_is_quit_desktop") is True,
            "last_line_is_stop_them": run.get("last_line_is_stop_them") is True,
            "refusal_header_seen": run.get("refusal_header_seen") is True,
            "kept_running_line_seen": run.get("kept_running_line_seen") is True,
            "listed_process_count": run.get("listed_process_count")
            if type(run.get("listed_process_count")) is int
            else None,
        }
    if before is not None:
        protected_paths: dict[str, Any] = {}
        if after_purge is not None:
            protected_paths["purge"] = _r7_compare_protected_paths(before, after_purge)
        if after_plain is not None:
            protected_paths["plain"] = _r7_compare_protected_paths(before, after_plain)
        if not protected_paths:
            protected_paths["preflight"] = _r7_compare_protected_paths(before, before)
        details["protected_paths"] = protected_paths
    return details


def _run_r7_uninstall_after_takeover(
    *,
    home: Path,
    avibe_home: Path,
    bin_dir: Path,
    case_root: Path,
    desktop_env: dict[str, str],
    expected_runtime_id: str,
) -> dict[str, Any]:
    """R7 on R1a's taken-over script home, with the Desktop still running it.

    Both runs use the repository's `install.sh` at the checked-out SHA (the one
    R1a installed the home with), not a copy from the DMG: that file is the
    installer users get. Order: preflight, then purge, then (only if the purge
    phase passed) the plain uninstall.
    """
    trampoline = bin_dir / "vibe"
    env = _r7_uninstall_env(
        home=home, avibe_home=avibe_home, bin_dir=bin_dir, case_root=case_root, desktop_env=desktop_env
    )
    isolation = r7_isolation_failures(case_root=case_root, home=home, avibe_home=avibe_home, bin_dir=bin_dir, env=env)
    if isolation:
        # Nothing is written or run outside a proven case.
        failures = evaluate_r7_preflight(isolation_failures=isolation, before={}, expected_runtime_id=expected_runtime_id)
        raise base.AttachAssertionError(failures[0], _r7_details("preflight", failures))
    if not _r7_create_sentinel(avibe_home / R7_SENTINEL_REL):
        failures = ["r7_isolation_sentinel_not_creatable"]
        raise base.AttachAssertionError(failures[0], _r7_details("preflight", failures))
    before = _r7_snapshot(avibe_home, trampoline)
    failures = evaluate_r7_preflight(isolation_failures=isolation, before=before, expected_runtime_id=expected_runtime_id)
    if failures:
        raise base.AttachAssertionError(failures[0], _r7_details("preflight", failures, before=before))

    purge_run = _r7_run_uninstall(purge=True, env=env, case_root=case_root)
    after_purge = _r7_snapshot(avibe_home, trampoline)
    failures = evaluate_r7_purge(
        before=before, purge_run=purge_run, after_purge=after_purge, expected_runtime_id=expected_runtime_id
    )
    if failures:
        raise base.AttachAssertionError(
            failures[0], _r7_details("purge", failures, before=before, after_purge=after_purge, purge=purge_run)
        )

    plain_run = _r7_run_uninstall(purge=False, env=env, case_root=case_root)
    time.sleep(1.0)
    after_plain = _r7_snapshot(avibe_home, trampoline)
    failures = evaluate_r7_plain(
        before=before, plain_run=plain_run, after_plain=after_plain, expected_runtime_id=expected_runtime_id
    )
    details = _r7_details(
        "plain", failures, before=before, after_purge=after_purge, after_plain=after_plain, purge=purge_run, plain=plain_run
    )
    if failures:
        raise base.AttachAssertionError(failures[0], details)
    return {
        "id": "R7",
        "status": "pass",
        "what_a_user_gets": (
            "After the take-over, the old install's `install.sh --uninstall --purge` refused while Avibe Desktop ran "
            "(nothing deleted, told to quit Avibe Desktop); `--uninstall` removed the old install, kept Desktop's "
            "`vibe` trampoline and left the Desktop service running with the same pids."
        ),
        "details": details,
    }


def _r7_from_r1a(sink: dict[str, Any]) -> dict[str, Any]:
    """R7 runs inside R1a, on its take-over; without that take-over it has no result and fails."""
    error = sink.get("error")
    if isinstance(error, BaseException):
        raise error
    record = sink.get("record")
    if not (isinstance(record, dict) and record.get("id") == "R7" and record.get("status") == "pass"):
        raise base.AttachAssertionError("r7_takeover_not_reached")
    return record


def _r7_not_run(release_tag: str) -> dict[str, Any]:
    return {
        "id": "R7",
        "status": "not_run",
        "what_a_user_gets": "Not run: this tag's install.sh predates the uninstall fix (#6017).",
        "details": {"not_run_reason": "r7_tag_predates_installer_fix"},
    }


def _launchctl_gui_domain() -> str:
    return f"gui/{os.getuid()}"


def _bootout_gui_agent(label: str) -> None:
    subprocess.run(
        ["/bin/launchctl", "bootout", f"{_launchctl_gui_domain()}/{label}"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        timeout=15,
        check=False,
    )


def _enable_isolated_cli_autostart(
    *,
    home: Path,
    avibe_home: Path,
    vibe_bin: Path,
    service_env: dict[str, str],
    case_root: Path,
) -> bool:
    """Seed and load the CLI login LaunchAgent inside the isolated case home.

    Pins EnvironmentVariables to the isolated home so launchd's RunAtLoad check
    never touches the runner's real `~/.avibe`, while still exercising real
    `launchctl bootstrap`, `vibe autostart status --json`, and `vibe autostart off`.
    """
    plist_path = home / R7_LOGIN_AGENT_REL
    plist_path.parent.mkdir(parents=True, exist_ok=True)
    log_file = avibe_home / "logs" / "autostart.log"
    log_file.parent.mkdir(parents=True, exist_ok=True)
    definition: dict[str, Any] = {
        "Label": CLI_LOGIN_AGENT_LABEL,
        "ProgramArguments": [str(vibe_bin), "__login-start"],
        "RunAtLoad": True,
        "LimitLoadToSessionType": "Aqua",
        "StandardOutPath": str(log_file),
        "StandardErrorPath": str(log_file),
        "EnvironmentVariables": {
            key: service_env[key]
            for key in ("HOME", "AVIBE_HOME", "PATH", "TMPDIR", "LANG", "LC_ALL")
            if key in service_env
        },
    }
    with plist_path.open("wb") as handle:
        plistlib.dump(definition, handle, sort_keys=True)
    os.chmod(plist_path, 0o644)
    _bootout_gui_agent(CLI_LOGIN_AGENT_LABEL)
    boot = subprocess.run(
        ["/bin/launchctl", "bootstrap", _launchctl_gui_domain(), str(plist_path)],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        timeout=15,
        check=False,
    )
    if boot.returncode != 0:
        return False
    status = subprocess.run(
        [str(vibe_bin), "autostart", "status", "--json"],
        cwd=case_root,
        env=service_env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        timeout=30,
        check=False,
    )
    if status.returncode != 0:
        return False
    try:
        payload = json.loads(status.stdout.decode("utf-8", errors="replace"))
    except json.JSONDecodeError:
        return False
    return bool(payload.get("enabled") is True and payload.get("loaded") is True)


def _inspect_r1a_login_agents(home: Path, expected_binary: Path) -> dict[str, bool]:
    old_plist = home / R7_LOGIN_AGENT_REL
    old_plist_absent = not old_plist.exists() and not old_plist.is_symlink()
    old_loaded_probe = subprocess.run(
        ["/bin/launchctl", "print", f"{_launchctl_gui_domain()}/{CLI_LOGIN_AGENT_LABEL}"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        timeout=15,
        check=False,
    )
    old_agent_unloaded = old_loaded_probe.returncode != 0

    desktop_plist = home / DESKTOP_LOGIN_AGENT_REL
    desktop_plist_present = desktop_plist.is_file() and not desktop_plist.is_symlink()
    desktop_plist_valid = False
    if desktop_plist_present:
        try:
            with desktop_plist.open("rb") as handle:
                parsed = plistlib.load(handle)
            args = parsed.get("ProgramArguments")
            desktop_plist_valid = (
                isinstance(parsed, dict)
                and parsed.get("Label") == DESKTOP_LOGIN_AGENT_LABEL
                and parsed.get("RunAtLoad") is True
                and isinstance(args, list)
                and len(args) == 1
                and isinstance(args[0], str)
                and os.path.realpath(args[0]) == os.path.realpath(expected_binary)
            )
        except Exception:
            desktop_plist_valid = False
    return {
        "old_plist_absent": old_plist_absent,
        "old_agent_unloaded": old_agent_unloaded,
        "desktop_plist_present": desktop_plist_present,
        "desktop_plist_valid": desktop_plist_valid,
    }


def _verify_desktop_login_agent_launch(
    *,
    home: Path,
    manifest: dict[str, Any],
    desktop_env: dict[str, str],
    case_root: Path,
    runtime_id: str,
    timeout: float = 90.0,
) -> dict[str, bool]:
    """Load Desktop's generated `Avibe.plist` via `launchctl bootout/bootstrap` in the GUI session.

    Copies the generated plist's LaunchAgent definition verbatim into a case-scoped
    plist with `EnvironmentVariables` pinned to the isolated home so launchd never
    writes into the runner's real home, proves the app starts and the taken-over
    bundled Runtime serves `/ready`, then boots out and stops cleanly.
    """
    desktop_plist = home / DESKTOP_LOGIN_AGENT_REL
    with desktop_plist.open("rb") as handle:
        definition = dict(plistlib.load(handle))
    definition["EnvironmentVariables"] = {
        key: desktop_env[key]
        for key in ("HOME", "CFFIXED_USER_HOME", "AVIBE_HOME", "TMPDIR", "PATH", "LANG", "LC_ALL", "LOGNAME", "USER")
        if key in desktop_env
    }
    launch_plist = case_root / "avibe-login-agent-launch.plist"
    with launch_plist.open("wb") as handle:
        plistlib.dump(definition, handle, sort_keys=True)
    os.chmod(launch_plist, 0o644)

    bootstrapped = False
    app_started = False
    runtime_ready = False
    domain = _launchctl_gui_domain()
    try:
        _bootout_gui_agent(DESKTOP_LOGIN_AGENT_LABEL)
        boot = subprocess.run(
            ["/bin/launchctl", "bootstrap", domain, str(launch_plist)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=15,
            check=False,
        )
        bootstrapped = boot.returncode == 0
        if bootstrapped:
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                if not app_started:
                    probe = subprocess.run(
                        ["/bin/launchctl", "print", f"{domain}/{DESKTOP_LOGIN_AGENT_LABEL}"],
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.DEVNULL,
                        timeout=15,
                        check=False,
                    )
                    if probe.returncode == 0 and re.search(
                        r"\bpid\s*=\s*[1-9]\d*\b", probe.stdout.decode("utf-8", errors="replace")
                    ):
                        app_started = True
                _, ready_payload = _probe_ready_status()
                if (
                    isinstance(ready_payload, dict)
                    and ready_payload.get("ready") is True
                    and ready_payload.get("desktop_runtime_id") == runtime_id
                ):
                    runtime_ready = True
                    if app_started:
                        break
                time.sleep(0.5)
    finally:
        _bootout_gui_agent(DESKTOP_LOGIN_AGENT_LABEL)
        time.sleep(1.0)
        try:
            intel_smoke.stop_bundled_runtime(home, manifest, desktop_env)
            intel_smoke.wait_for(lambda: not intel_smoke.occupied(), 30)
        except Exception:
            pass
    return {
        "bootstrapped": bootstrapped,
        "app_started": app_started,
        "runtime_ready": runtime_ready,
    }


def _run_r1a(
    *,
    main_bundle: matrix.VerifiedReleaseBundle,
    case_root: Path,
    uv_cache: Path,
    uv_python: Path,
    copy: dict[str, Any],
    r7_sink: dict[str, Any] | None = None,
    network_access: bool = False,
) -> dict[str, Any]:
    intel_smoke.require(not intel_smoke.occupied())
    home, avibe_home, bin_dir, _la, service_env, desktop_env = base._isolated_envs(
        case_root, uv_cache=uv_cache, uv_python=uv_python
    )
    case_d._seed_disable_auto_update(home)
    vibe_bin = case_d._install_cli_wheel(main_bundle.wheel, case_root, avibe_home, bin_dir, service_env)
    _seed_workbench_config(avibe_home, network_access=network_access)
    runtime_id = str(main_bundle.manifest["archive_sha256"])

    app_proc: subprocess.Popen[bytes] | None = None
    app_pgid: int | None = None
    app_known: dict[int, str] = {}
    service_started = False
    try:
        case_d._start_cli_service(vibe_bin, case_root, service_env)
        service_started = True
        cli_autostart_enabled_before = _enable_isolated_cli_autostart(
            home=home,
            avibe_home=avibe_home,
            vibe_bin=vibe_bin,
            service_env=service_env,
            case_root=case_root,
        )
        app_proc, app_pgid, app_known = matrix._launch_desktop(main_bundle.binary, desktop_env, case_root)
        if network_access:
            _require_wildcard_ui(avibe_home)
        bootstrap_log = home / base.BOOTSTRAP_LOG_REL
        pre_bootstrap = matrix._wait_desktop_attach(app_proc, bootstrap_log)
        app_known.update(base.pgid_member_entries(app_pgid))

        ask_seen, _ = _wait_for_ask_dialog(app_proc.pid, copy)
        pre_events = mig.parse_migration_bootstrap_events(pre_bootstrap)
        pre_destructive = [e for e in pre_events if e["event"] in mig.MIGRATION_CONTRACT["destructive_events"]]

        skip_lines = len(bootstrap_log.read_text(encoding="utf-8", errors="replace").splitlines()) if bootstrap_log.is_file() else 0
        accept_res = ax_helper.click_matching_element(
            app_proc.pid,
            roles=frozenset({"AXButton"}),
            in_web_area=True,
            label_substrings=(copy["dialog_accept"].lower(),),
            require_frame=True,
            settle_seconds=0.3,
        )

        ax_progress_seen, toast_seen = _poll_r1a_takeover_and_toast(
            pid=app_proc.pid,
            poll_exited=app_proc.poll,
            bootstrap_log=bootstrap_log,
            skip_lines=skip_lines,
            runtime_id=runtime_id,
            copy=copy,
        )

        post_lines = bootstrap_log.read_text(encoding="utf-8", errors="replace").splitlines()[skip_lines:]
        post_bootstrap = "\n".join(post_lines)
        bootstrap_steps = _bootstrap_migration_steps_ok(post_bootstrap)
        _, ready_payload = _probe_ready_status()
        version_payload = intel_smoke.local_json("/api/version")
        _, home_rec = mig.read_home_migration_record(mig.isolated_migration_state_path(home), avibe_home)

        # Verify installed terminal `vibe` trampoline: `vibe version --json` ok + `vibe stop` refuses.
        plain_env = {
            "PATH": f"{bin_dir}:/usr/bin:/bin",
            "HOME": str(home),
            "AVIBE_HOME": str(avibe_home),
            "TMPDIR": str(case_root / "t"),
        }
        agent_env = {**plain_env, "AVIBE_SESSION_ID": "ses_r1a_agent_probe", "VIBE_AGENT_SHELL": "1"}
        ver_cmd = mig._run_trampoline_cmd(vibe_bin, ("version", "--json"), env=plain_env, cwd=case_root, redact_paths=(home, case_root))
        trampoline_version_ok = ver_cmd["exit_code"] == 0 and main_bundle.package_version in ver_cmd["output_tail"]

        before_svc = base.read_pid_file(avibe_home / "runtime/vibe.pid")
        before_ui = base.read_pid_file(avibe_home / "runtime/vibe-ui.pid")
        before_svc_lstart = mig._pid_lstart(before_svc)
        before_ui_lstart = mig._pid_lstart(before_ui)
        plain_stop = mig._run_trampoline_cmd(vibe_bin, ("stop",), env=plain_env, cwd=case_root, redact_paths=(home, case_root))
        agent_stop = mig._run_trampoline_cmd(vibe_bin, ("stop",), env=agent_env, cwd=case_root, redact_paths=(home, case_root))
        time.sleep(1.0)
        after_svc = base.read_pid_file(avibe_home / "runtime/vibe.pid")
        after_ui = base.read_pid_file(avibe_home / "runtime/vibe-ui.pid")
        trampoline_stop_summary = mig.evaluate_m5_trampoline_stop_refusal(
            expected_runtime_id=runtime_id,
            before_service_pid=before_svc,
            before_ui_pid=before_ui,
            before_service_lstart=before_svc_lstart,
            before_ui_lstart=before_ui_lstart,
            plain_stop=plain_stop,
            agent_stop=agent_stop,
            after_service_pid=after_svc,
            after_ui_pid=after_ui,
            after_service_lstart=mig._pid_lstart(after_svc),
            after_ui_lstart=mig._pid_lstart(after_ui),
            after_service_alive=base.pid_alive(after_svc),
            after_ui_alive=base.pid_alive(after_ui),
            after_ready=intel_smoke.local_json("/ready"),
        )

        # Open Settings > General and confirm "On" / managed description (and no offer action button).
        _, settings_nodes, _ = _open_settings_general_via_ax(app_proc.pid, copy)
        settings_managed_visible = (
            _contains_label(settings_nodes, copy["settings_title"])
            and _contains_label(settings_nodes, copy["settings_managed_description"])
        )
        settings_offer_action_absent = not _contains_label(settings_nodes, copy["settings_action"])

        # Terminate Desktop shell (leaving bundled Runtime running) and relaunch -> 0 ask dialog.
        base.cleanup_app_process_group(app_proc, app_pgid, app_known)
        app_proc, app_pgid, app_known = None, None, {}
        time.sleep(1.0)
        app_proc, app_pgid, app_known = matrix._launch_desktop(main_bundle.binary, desktop_env, case_root)
        _wait_bundled_ready(app_proc, runtime_id, timeout=90.0)
        app_known.update(base.pgid_member_entries(app_pgid))
        _wait_for_workbench_ax(app_proc.pid)
        time.sleep(3.0)
        relaunch_nodes = ax_helper.walk_app_ax_tree(app_proc.pid)
        relaunch_ask_absent = not _contains_label(relaunch_nodes, copy["dialog_title"])
        login_agent_state = _inspect_r1a_login_agents(home, main_bundle.binary)

        details = evaluate_r1a_script_accept(
            ask_seen=ask_seen,
            pre_accept_destructive_events=pre_destructive,
            accept_clicked=bool(accept_res.get("clicked")),
            accept_click_method=str(accept_res.get("method") or "none"),
            bootstrap_steps=bootstrap_steps,
            ax_progress_notices_seen=ax_progress_seen,
            toast_seen=toast_seen,
            ready_payload=ready_payload,
            expected_runtime_id=runtime_id,
            version_payload=version_payload,
            expected_version=main_bundle.package_version,
            home_record=home_rec,
            trampoline_version_ok=trampoline_version_ok,
            trampoline_stop_summary=trampoline_stop_summary,
            settings_managed_visible=settings_managed_visible,
            settings_offer_action_absent=settings_offer_action_absent,
            relaunch_ask_absent=relaunch_ask_absent,
            cli_autostart_enabled_before=cli_autostart_enabled_before,
            login_agent_state=login_agent_state,
        )
        if network_access:
            details["script_listener"] = f"*:{base.PORT}"

        # R7: the old install's uninstall on this taken-over home, Desktop still running it.
        if r7_sink is not None:
            try:
                r7_sink["record"] = _run_r7_uninstall_after_takeover(
                    home=home,
                    avibe_home=avibe_home,
                    bin_dir=bin_dir,
                    case_root=case_root,
                    desktop_env=desktop_env,
                    expected_runtime_id=runtime_id,
                )
            except base.AttachAssertionError as exc:
                r7_sink["error"] = exc
            except Exception:
                # Never a class name or message in the evidence: one fixed code.
                r7_sink["error"] = base.AttachAssertionError(
                    "r7_unexpected_error", {"phase": "unknown", "failures": ["r7_unexpected_error"]}
                )

        base.cleanup_app_process_group(app_proc, app_pgid, app_known)
        app_proc, app_pgid, app_known = None, None, {}
        intel_smoke.stop_bundled_runtime(home, main_bundle.manifest, desktop_env)
        intel_smoke.wait_for(lambda: not intel_smoke.occupied(), 30)

        # Simulate desktop login via launchctl bootout/bootstrap of Desktop's Avibe.plist.
        login_launch = _verify_desktop_login_agent_launch(
            home=home,
            manifest=main_bundle.manifest,
            desktop_env=desktop_env,
            case_root=case_root,
            runtime_id=runtime_id,
        )
        details["login_agent_launch"] = login_launch
        if not (login_launch.get("bootstrapped") and login_launch.get("app_started") and login_launch.get("runtime_ready")):
            raise base.AttachAssertionError("r1a_desktop_login_agent_launch_failed", details)
        return {
            "id": "R1c" if network_access else "R1a",
            "status": "pass",
            "what_a_user_gets": (
                f"Script home showed Ask once; AX click ({accept_res.get('method')}) ran all 3 steps "
                f"(stop_script/start_bundled/install_trampoline), showed completion toast, switched to Desktop-managed "
                f"{main_bundle.package_version}, replaced CLI LaunchAgent with Desktop Start at Login and launched "
                f"serving via launchctl, wired trampoline (`vibe stop` refused exit {plain_stop['exit_code']}), "
                "showed Settings managed state, and stayed quiet on relaunch."
            ),
            "details": details,
        }
    finally:
        cleanup_error: BaseException | None = None
        _bootout_gui_agent(DESKTOP_LOGIN_AGENT_LABEL)
        _bootout_gui_agent(CLI_LOGIN_AGENT_LABEL)
        try:
            base.cleanup_app_process_group(app_proc, app_pgid, app_known)
        except BaseException as exc:
            cleanup_error = exc
        try:
            intel_smoke.stop_bundled_runtime(home, main_bundle.manifest, desktop_env)
        except Exception:
            pass
        if service_started and vibe_bin.is_file():
            subprocess.run([str(vibe_bin), "stop"], cwd=case_root, env=service_env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30, check=False)
        if cleanup_error is not None:
            raise cleanup_error


def _run_r1b(
    *,
    main_bundle: matrix.VerifiedReleaseBundle,
    case_root: Path,
    uv_cache: Path,
    uv_python: Path,
    copy: dict[str, Any],
) -> dict[str, Any]:
    intel_smoke.require(not intel_smoke.occupied())
    home, avibe_home, bin_dir, _la, service_env, desktop_env = base._isolated_envs(
        case_root, uv_cache=uv_cache, uv_python=uv_python
    )
    case_d._seed_disable_auto_update(home)
    vibe_bin = case_d._install_cli_wheel(main_bundle.wheel, case_root, avibe_home, bin_dir, service_env)
    _seed_workbench_config(avibe_home)

    app_proc: subprocess.Popen[bytes] | None = None
    app_pgid: int | None = None
    app_known: dict[int, str] = {}
    service_started = False
    service_stopped = False
    try:
        case_d._start_cli_service(vibe_bin, case_root, service_env)
        service_started = True
        init_svc = base.read_pid_file(avibe_home / "runtime/vibe.pid")
        init_ui = base.read_pid_file(avibe_home / "runtime/vibe-ui.pid")

        app_proc, app_pgid, app_known = matrix._launch_desktop(main_bundle.binary, desktop_env, case_root)
        bootstrap_log = home / base.BOOTSTRAP_LOG_REL
        matrix._wait_desktop_attach(app_proc, bootstrap_log)
        app_known.update(base.pgid_member_entries(app_pgid))

        ask_seen, _ = _wait_for_ask_dialog(app_proc.pid, copy)
        decline_res = ax_helper.click_matching_element(
            app_proc.pid,
            roles=frozenset({"AXButton"}),
            in_web_area=True,
            label_substrings=(copy["dialog_decline"].lower(),),
            require_frame=True,
            verify_after=lambda nodes: not _contains_label(nodes, copy["dialog_title"]),
            settle_seconds=1.5,
        )
        after_decline_nodes = ax_helper.walk_app_ax_tree(app_proc.pid)
        dialog_closed_after_decline = not _contains_label(after_decline_nodes, copy["dialog_title"])
        _, home_rec = mig.read_home_migration_record(mig.isolated_migration_state_path(home), avibe_home)
        pids_after_decline_ok = (
            base.read_pid_file(avibe_home / "runtime/vibe.pid") == init_svc
            and base.read_pid_file(avibe_home / "runtime/vibe-ui.pid") == init_ui
            and base.pid_alive(init_svc)
            and base.pid_alive(init_ui)
        )
        ver_payload = intel_smoke.local_json("/api/version")

        # Quit gracefully and relaunch -> Ask must NOT re-open automatically.
        base.quit_app_gracefully(app_proc, app_pgid, app_known)
        app_proc, app_pgid, app_known = None, None, {}
        skip_lines = len(bootstrap_log.read_text(encoding="utf-8", errors="replace").splitlines()) if bootstrap_log.is_file() else 0
        app_proc, app_pgid, app_known = matrix._launch_desktop(main_bundle.binary, desktop_env, case_root)
        matrix._wait_desktop_attach(app_proc, bootstrap_log, skip_lines=skip_lines)
        app_known.update(base.pgid_member_entries(app_pgid))
        _wait_for_workbench_ax(app_proc.pid)
        time.sleep(3.0)
        relaunch_nodes = ax_helper.walk_app_ax_tree(app_proc.pid)
        relaunch_ask_absent = not _contains_label(relaunch_nodes, copy["dialog_title"])

        # Open Settings > General -> take-over row must be present and clicking it re-opens Ask.
        _, settings_nodes, settings_state = _open_settings_general_via_ax(app_proc.pid, copy)
        settings_row_visible = (
            _contains_label(settings_nodes, copy["settings_title"])
            and _contains_label(settings_nodes, copy["settings_action"])
        )
        settings_click = ax_helper.click_matching_element(
            app_proc.pid,
            roles=frozenset({"AXButton"}),
            in_web_area=True,
            label_substrings=(copy["settings_action"].lower(),),
            require_frame=True,
            verify_after=lambda nodes: _contains_label(nodes, copy["dialog_title"]),
            settle_seconds=1.5,
        )
        reopened_nodes = ax_helper.walk_app_ax_tree(app_proc.pid)
        reopened_dialog_visible = (
            _contains_label(reopened_nodes, copy["dialog_title"])
            and _contains_label(reopened_nodes, copy["dialog_decline"])
            and _contains_label(reopened_nodes, copy["dialog_accept"])
        )

        # Close reopened dialog cleanly via "Not now" and verify script PIDs still untouched.
        second_decline = ax_helper.click_matching_element(
            app_proc.pid,
            roles=frozenset({"AXButton"}),
            in_web_area=True,
            label_substrings=(copy["dialog_decline"].lower(),),
            require_frame=True,
            verify_after=lambda nodes: not _contains_label(nodes, copy["dialog_title"]),
            settle_seconds=1.0,
        )
        final_pids_ok = (
            base.read_pid_file(avibe_home / "runtime/vibe.pid") == init_svc
            and base.read_pid_file(avibe_home / "runtime/vibe-ui.pid") == init_ui
            and base.pid_alive(init_svc)
            and base.pid_alive(init_ui)
        )

        details = evaluate_r1b_decline_and_settings(
            ask_seen=ask_seen,
            decline_clicked=bool(decline_res.get("clicked")),
            decline_click_method=str(decline_res.get("method") or "none"),
            dialog_closed_after_decline=dialog_closed_after_decline,
            home_record=home_rec,
            service_pids_unchanged=pids_after_decline_ok,
            version_payload=ver_payload,
            expected_version=main_bundle.package_version,
            relaunch_ask_absent=relaunch_ask_absent,
            settings_hydrated=bool(settings_state.get("hydrated")),
            settings_row_visible=settings_row_visible,
            settings_action_clicked=bool(settings_click.get("clicked")),
            settings_action_click_method=str(settings_click.get("method") or "none"),
            reopened_dialog_visible=reopened_dialog_visible,
            second_decline_clicked=bool(second_decline.get("clicked")),
            final_service_pids_unchanged=final_pids_ok,
        )

        base.quit_app_gracefully(app_proc, app_pgid, app_known)
        app_proc, app_pgid, app_known = None, None, {}
        matrix._stop_cli_service(vibe_bin, case_root, service_env, (init_svc, init_ui))
        service_stopped = True
        return {
            "id": "R1b",
            "status": "pass",
            "what_a_user_gets": (
                f"Clicking 'Not now' ({decline_res.get('method')}) dismissed the Ask permanently across relaunch, "
                f"Settings > General offered the take-over row, and clicking it ({settings_click.get('method')}) "
                "re-opened the Ask dialog without disturbing the running script service."
            ),
            "details": details,
        }
    finally:
        cleanup_error: BaseException | None = None
        try:
            base.cleanup_app_process_group(app_proc, app_pgid, app_known)
        except BaseException as exc:
            cleanup_error = exc
        if service_started and not service_stopped and vibe_bin.is_file():
            subprocess.run([str(vibe_bin), "stop"], cwd=case_root, env=service_env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30, check=False)
        if cleanup_error is not None:
            raise cleanup_error


def _run_r2(
    *,
    main_bundle: matrix.VerifiedReleaseBundle,
    case_root: Path,
    uv_cache: Path,
    uv_python: Path,
    copy: dict[str, Any],
) -> dict[str, Any]:
    intel_smoke.require(not intel_smoke.occupied())
    home, avibe_home, _bin_dir, _la, _service_env, desktop_env = base._isolated_envs(
        case_root, uv_cache=uv_cache, uv_python=uv_python
    )
    case_d._seed_disable_auto_update(home)
    _seed_workbench_config(avibe_home)
    runtime_id = str(main_bundle.manifest["archive_sha256"])

    app_proc: subprocess.Popen[bytes] | None = None
    app_pgid: int | None = None
    app_known: dict[int, str] = {}
    bundled_started = False
    bundled_stopped = False
    try:
        app_proc, app_pgid, app_known = matrix._launch_desktop(main_bundle.binary, desktop_env, case_root)
        bundled_started = True
        _wait_bundled_ready(app_proc, runtime_id, timeout=180.0)
        app_known.update(base.pgid_member_entries(app_pgid))

        _, ready_payload = _probe_ready_status()
        version_payload = intel_smoke.local_json("/api/version")
        _wait_for_workbench_ax(app_proc.pid)
        time.sleep(3.0)
        home_nodes = ax_helper.walk_app_ax_tree(app_proc.pid)
        home_hits = _find_label_hits(home_nodes, copy["forbidden_takeover_labels"])

        _, settings_nodes, settings_state = _open_settings_general_via_ax(app_proc.pid, copy)
        settings_hits = _find_label_hits(settings_nodes, copy["forbidden_takeover_labels"])
        mig_exists = mig.isolated_migration_state_path(home).exists()

        details = evaluate_r2_desktop_only(
            ax_trusted=ax_helper.is_ax_trusted(),
            ready_payload=ready_payload,
            expected_runtime_id=runtime_id,
            version_payload=version_payload,
            expected_version=main_bundle.package_version,
            home_web_area_nodes=sum(1 for n in home_nodes if n.in_web_area),
            home_takeover_hits=home_hits,
            settings_state=settings_state,
            settings_takeover_hits=settings_hits,
            migration_state_file_exists=mig_exists,
        )

        base.cleanup_app_process_group(app_proc, app_pgid, app_known)
        app_proc, app_pgid, app_known = None, None, {}
        intel_smoke.stop_bundled_runtime(home, main_bundle.manifest, desktop_env)
        intel_smoke.wait_for(lambda: not intel_smoke.occupied(), 30)
        bundled_stopped = True
        return {
            "id": "R2",
            "status": "pass",
            "what_a_user_gets": (
                f"Fresh Desktop-only home started built-in {main_bundle.package_version}, hydrated Workbench "
                "and Settings > General with Desktop-shell controls, showed 0 ask dialog and 0 take-over row, "
                "and created no desktop-migration.json."
            ),
            "details": details,
        }
    finally:
        cleanup_error: BaseException | None = None
        try:
            base.cleanup_app_process_group(app_proc, app_pgid, app_known)
        except BaseException as exc:
            cleanup_error = exc
        if bundled_started and not bundled_stopped:
            try:
                intel_smoke.stop_bundled_runtime(home, main_bundle.manifest, desktop_env)
            except Exception:
                pass
        if cleanup_error is not None:
            raise cleanup_error


def _wait_stop_script_and_inject_r3_fault(
    *,
    poll_exited: Any,
    bootstrap_log: Path,
    skip_lines: int,
    fault_path: Path,
    deadline_seconds: float = 60.0,
    now_fn: Any = time.monotonic,
    sleep_fn: Any = time.sleep,
) -> None:
    """Wait for `stop_script outcome=ok` in `bootstrap.log`, then obstruct `fault_path`.

    `vibe stop` itself calls `paths.ensure_data_dirs()`, so obstructing
    `$AVIBE_HOME/attachments` before Accept causes `stop_script` to fail and
    roll back as `FailedRestored` instead of reaching `takeover_unrecovered_cli`.
    Fails closed (`r3_injection_window_missed`) if `start_bundled` or
    `migration.completed` already logged or if `stop_script outcome=ok` never arrives.
    """
    deadline = now_fn() + deadline_seconds
    while now_fn() < deadline:
        rc = poll_exited()
        if rc is not None:
            raise base.AttachAssertionError(f"r3_desktop_exited_{rc}")
        if bootstrap_log.is_file():
            cur_log = "\n".join(
                bootstrap_log.read_text(encoding="utf-8", errors="replace").splitlines()[skip_lines:]
            )
            events = mig.parse_migration_bootstrap_events(cur_log)
            if any(
                (e["event"] == "migration.step" and e["step"] == "start_bundled")
                or e["event"] == "migration.completed"
                for e in events
            ):
                raise base.AttachAssertionError("r3_injection_window_missed")
            if any(
                e["event"] == "migration.step" and e["step"] == "stop_script" and e["outcome"] == "ok"
                for e in events
            ):
                if fault_path.is_dir():
                    shutil.rmtree(fault_path)
                elif fault_path.exists() or fault_path.is_symlink():
                    fault_path.unlink()
                fault_path.write_text("rc8-host-fault-injection\n", encoding="utf-8")
                return
        sleep_fn(0.1)
    raise base.AttachAssertionError("r3_injection_window_missed")


def _has_unrecovered_cli_card(nodes: list[Any], copy: dict[str, Any]) -> bool:
    return _contains_label(nodes, copy["unrecovered_cli_do"]) or _contains_label(nodes, copy["unrecovered_cli_why"])


def _has_ask_dialog(nodes: list[Any], copy: dict[str, Any]) -> bool:
    return (
        _contains_label(nodes, copy["dialog_title"])
        and _contains_label(nodes, copy["dialog_accept"])
        and _contains_label(nodes, copy["dialog_decline"])
    )


def _has_any_ask_dialog_evidence(nodes: list[Any], copy: dict[str, Any]) -> bool:
    return (
        _contains_label(nodes, copy["dialog_title"])
        or _contains_label(nodes, copy["dialog_accept"])
        or _contains_label(nodes, copy["dialog_decline"])
    )


def _observe_r3_relaunch(
    *,
    pid: int,
    copy: dict[str, Any],
    enforce_no_relaunch_ask: bool = True,
    timeout: float = 35.0,
    settle_seconds: float = 3.0,
) -> dict[str, Any]:
    """Observe R3 post-recovery relaunch AX state strictly across every walked tree.

    Requires the unrecovered-card copy to stay absent in EVERY walked tree
    (including discovery, retry, verify_after, and Settings navigation walks).

    When `enforce_no_relaunch_ask=True` (default, rc9+ and stable per Product's
    post-rollback ruling):
      - Requires ZERO Ask dialog evidence across the full relaunch and post-
        hydration settle window, with hydrated Workbench (`>= MIN_WORKBENCH_WEB_NODES`).
      - Opens Settings > General, confirms the take-over row is visible, clicks
        it via AX, confirms it opens the same Ask dialog (title + accept + decline),
        and closes the reopened dialog via "Not now".

    When `enforce_no_relaunch_ask=False` (exact legacy `gh-v3.2.15rc8` only):
      - Retains the rc8 compatibility branch where an Ask modal over live Workbench
        must be dismissed via "Not now" to reveal `>= MIN_WORKBENCH_WEB_NODES`
        Workbench nodes with zero remaining Ask evidence.
    """
    unrecovered_seen_ever = False
    ask_seen_during_relaunch = False

    def _track_nodes(nodes: list[Any]) -> list[Any]:
        nonlocal unrecovered_seen_ever
        if _has_unrecovered_cli_card(nodes, copy):
            unrecovered_seen_ever = True
        return nodes

    def _walk_and_track() -> list[Any]:
        return _track_nodes(ax_helper.walk_app_ax_tree(pid))

    def _verify_decline(nodes: list[Any]) -> bool:
        _track_nodes(nodes)
        return not _has_any_ask_dialog_evidence(nodes, copy)

    def _verify_ask_reopened(nodes: list[Any]) -> bool:
        _track_nodes(nodes)
        return _has_ask_dialog(nodes, copy)

    def _has_reopened_ask_evidence(nodes: list[Any]) -> bool:
        # On Settings > General, `settings_action` shares the same label as
        # `dialog_accept` ("Switch to Desktop"), whereas `dialog_title` and
        # `dialog_decline` ("Not now") belong exclusively to the Ask dialog.
        return _contains_label(nodes, copy["dialog_title"]) or _contains_label(nodes, copy["dialog_decline"])

    def _verify_reopened_decline(nodes: list[Any]) -> bool:
        _track_nodes(nodes)
        return not _has_reopened_ask_evidence(nodes) and _settings_general_state(nodes, copy)["hydrated"]

    def _track_before_row_click(nodes: list[Any]) -> list[Any]:
        nonlocal ask_seen_during_relaunch
        _track_nodes(nodes)
        if _has_reopened_ask_evidence(nodes):
            ask_seen_during_relaunch = True
        return nodes

    ax_helper.activate_app(pid)
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        nodes = _walk_and_track()
        if _has_any_ask_dialog_evidence(nodes, copy):
            ask_seen_during_relaunch = True
        if sum(1 for n in nodes if n.in_web_area) >= MIN_WORKBENCH_WEB_NODES or _has_ask_dialog(nodes, copy):
            break
        time.sleep(1.2)

    settled_nodes: list[Any] = []
    if enforce_no_relaunch_ask:
        # Poll throughout the settle window so an Ask that flashes after initial
        # hydration cannot slip past a single late snapshot.
        settle_deadline = time.monotonic() + settle_seconds
        while True:
            settled_nodes = _walk_and_track()
            if _has_any_ask_dialog_evidence(settled_nodes, copy):
                ask_seen_during_relaunch = True
            if time.monotonic() >= settle_deadline:
                break
            time.sleep(min(1.0, max(0.1, settle_deadline - time.monotonic())))
    else:
        time.sleep(settle_seconds)
        settled_nodes = _walk_and_track()

    relaunch_workbench_nodes = sum(1 for n in settled_nodes if n.in_web_area)
    relaunch_ask_dialog_visible = (
        ask_seen_during_relaunch or _has_any_ask_dialog_evidence(settled_nodes, copy)
        if enforce_no_relaunch_ask
        else _has_any_ask_dialog_evidence(settled_nodes, copy)
    )
    relaunch_ask_dismissed = False
    relaunch_post_dismiss_workbench_nodes = 0
    relaunch_settings_hydrated = False
    relaunch_settings_row_visible = False
    relaunch_settings_action_clicked = False
    relaunch_settings_action_click_method = "none"
    relaunch_settings_reopened_dialog_visible = False
    relaunch_settings_reopened_dialog_dismissed = False

    if enforce_no_relaunch_ask:
        if (
            not unrecovered_seen_ever
            and not relaunch_ask_dialog_visible
            and relaunch_workbench_nodes >= MIN_WORKBENCH_WEB_NODES
        ):
            _, settings_nodes, settings_state = _open_settings_general_via_ax(
                pid, copy, on_walk=_track_before_row_click
            )
            if ask_seen_during_relaunch:
                relaunch_ask_dialog_visible = True
            else:
                relaunch_settings_hydrated = bool(settings_state.get("hydrated"))
                relaunch_settings_row_visible = (
                    _contains_label(settings_nodes, copy["settings_title"])
                    and _contains_label(settings_nodes, copy["settings_action"])
                )
            if (
                not relaunch_ask_dialog_visible
                and relaunch_settings_hydrated
                and relaunch_settings_row_visible
            ):
                settings_click = ax_helper.click_matching_element(
                    pid,
                    roles=frozenset({"AXButton"}),
                    in_web_area=True,
                    label_substrings=(copy["settings_action"].lower(),),
                    require_frame=True,
                    verify_after=_verify_ask_reopened,
                    on_walk=_track_nodes,
                    settle_seconds=1.5,
                    allow_cgevent_fallback=False,
                )
                relaunch_settings_action_clicked = bool(settings_click.get("clicked"))
                relaunch_settings_action_click_method = str(settings_click.get("method") or "none")
                reopened_nodes = _walk_and_track()
                relaunch_settings_reopened_dialog_visible = _has_ask_dialog(reopened_nodes, copy)
                if relaunch_settings_reopened_dialog_visible:
                    close_res = ax_helper.click_matching_element(
                        pid,
                        roles=frozenset({"AXButton"}),
                        in_web_area=True,
                        label_substrings=(copy["dialog_decline"].lower(),),
                        require_frame=True,
                        verify_after=_verify_reopened_decline,
                        on_walk=_track_nodes,
                        settle_seconds=1.0,
                        allow_cgevent_fallback=False,
                    )
                    if bool(close_res.get("clicked")):
                        close_deadline = time.monotonic() + 5.0
                        while True:
                            after_close_nodes = _walk_and_track()
                            if (
                                not _has_reopened_ask_evidence(after_close_nodes)
                                and _settings_general_state(after_close_nodes, copy)["hydrated"]
                            ):
                                relaunch_settings_reopened_dialog_dismissed = True
                                break
                            if time.monotonic() >= close_deadline:
                                break
                            time.sleep(0.5)
    elif relaunch_ask_dialog_visible:
        decline_res = ax_helper.click_matching_element(
            pid,
            roles=frozenset({"AXButton"}),
            in_web_area=True,
            label_substrings=(copy["dialog_decline"].lower(),),
            require_frame=True,
            verify_after=_verify_decline,
            on_walk=_track_nodes,
            settle_seconds=1.5,
        )
        if bool(decline_res.get("clicked")):
            post_deadline = time.monotonic() + 10.0
            post_nodes: list[Any] = []
            while time.monotonic() < post_deadline:
                post_nodes = _walk_and_track()
                relaunch_post_dismiss_workbench_nodes = sum(1 for n in post_nodes if n.in_web_area)
                if (
                    not _has_any_ask_dialog_evidence(post_nodes, copy)
                    and relaunch_post_dismiss_workbench_nodes >= MIN_WORKBENCH_WEB_NODES
                ):
                    relaunch_ask_dismissed = True
                    break
                time.sleep(0.5)

    return {
        "relaunch_workbench_nodes": relaunch_workbench_nodes,
        "relaunch_unrecovered_card_absent": not unrecovered_seen_ever,
        "relaunch_ask_dialog_visible": relaunch_ask_dialog_visible,
        "relaunch_ask_dismissed": relaunch_ask_dismissed,
        "relaunch_post_dismiss_workbench_nodes": relaunch_post_dismiss_workbench_nodes,
        "relaunch_settings_hydrated": relaunch_settings_hydrated,
        "relaunch_settings_row_visible": relaunch_settings_row_visible,
        "relaunch_settings_action_clicked": relaunch_settings_action_clicked,
        "relaunch_settings_action_click_method": relaunch_settings_action_click_method,
        "relaunch_settings_reopened_dialog_visible": relaunch_settings_reopened_dialog_visible,
        "relaunch_settings_reopened_dialog_dismissed": relaunch_settings_reopened_dialog_dismissed,
    }


def _run_r3(
    *,
    main_bundle: matrix.VerifiedReleaseBundle,
    case_root: Path,
    uv_cache: Path,
    uv_python: Path,
    copy: dict[str, Any],
) -> dict[str, Any]:
    intel_smoke.require(not intel_smoke.occupied())
    home, avibe_home, bin_dir, _la, service_env, desktop_env = base._isolated_envs(
        case_root, uv_cache=uv_cache, uv_python=uv_python
    )
    case_d._seed_disable_auto_update(home)
    vibe_bin = case_d._install_cli_wheel(main_bundle.wheel, case_root, avibe_home, bin_dir, service_env)
    _seed_workbench_config(avibe_home)

    fault_path = avibe_home / "attachments"
    fault_active = False
    app_proc: subprocess.Popen[bytes] | None = None
    app_pgid: int | None = None
    app_known: dict[int, str] = {}
    service_started = False
    service_stopped = False
    try:
        case_d._start_cli_service(vibe_bin, case_root, service_env)
        service_started = True

        app_proc, app_pgid, app_known = matrix._launch_desktop(main_bundle.binary, desktop_env, case_root)
        bootstrap_log = home / base.BOOTSTRAP_LOG_REL
        matrix._wait_desktop_attach(app_proc, bootstrap_log)
        app_known.update(base.pgid_member_entries(app_pgid))

        ask_seen, _ = _wait_for_ask_dialog(app_proc.pid, copy)

        skip_lines_click = len(bootstrap_log.read_text(encoding="utf-8", errors="replace").splitlines()) if bootstrap_log.is_file() else 0
        accept_res = ax_helper.click_matching_element(
            app_proc.pid,
            roles=frozenset({"AXButton"}),
            in_web_area=True,
            label_substrings=(copy["dialog_accept"].lower(),),
            require_frame=True,
            settle_seconds=0.5,
        )
        if not accept_res.get("clicked"):
            raise base.AttachAssertionError("r3_accept_not_clicked")

        # Inject the real host-level obstruction ONLY AFTER `stop_script` succeeds
        # (during `start_bundled` private runtime extraction) so `stop_script` stops
        # the script service while `start_bundled` and rollback's `start_script` both
        # fail in `ensure_data_dirs()`.
        _wait_stop_script_and_inject_r3_fault(
            poll_exited=app_proc.poll,
            bootstrap_log=bootstrap_log,
            skip_lines=skip_lines_click,
            fault_path=fault_path,
        )
        fault_active = True

        # Wait for real rollback failure (`migration.rollback outcome=incomplete`) AND
        # the exact state-table `takeover_unrecovered_cli` card in AXWebArea.
        unrecovered_do_seen = False
        unrecovered_why_seen = False
        unrecovered_retry_visible = False
        rollback_incomplete_logged = False
        deadline = time.monotonic() + 120.0
        while time.monotonic() < deadline:
            if app_proc.poll() is not None:
                raise base.AttachAssertionError(f"r3_desktop_exited_{app_proc.returncode}")
            cur_log = "\n".join(bootstrap_log.read_text(encoding="utf-8", errors="replace").splitlines()[skip_lines_click:])
            mig_events = mig.parse_migration_bootstrap_events(cur_log)
            if any(e["event"] == "migration.rollback" and e["outcome"] == "incomplete" for e in mig_events):
                rollback_incomplete_logged = True
            nodes = ax_helper.walk_app_ax_tree(app_proc.pid)
            unrecovered_do_seen = _contains_label(nodes, copy["unrecovered_cli_do"])
            unrecovered_why_seen = _contains_label(nodes, copy["unrecovered_cli_why"])
            unrecovered_retry_visible = bool(
                ax_helper.match_nodes(
                    nodes,
                    roles=frozenset({"AXButton"}),
                    in_web_area=True,
                    dom_ids=frozenset({"retry"}),
                    label_substrings=(copy["bootstrap_retry"].lower(),),
                    require_frame=True,
                )
            )
            if rollback_incomplete_logged and unrecovered_do_seen and unrecovered_why_seen and unrecovered_retry_visible:
                break
            time.sleep(1.0)

        _, mid_rec = mig.read_home_migration_record(mig.isolated_migration_state_path(home), avibe_home)
        journal_preserved = isinstance(mid_rec, dict) and mid_rec.get("in_progress") is not None

        # Clear the injected host fault, then FOLLOW THE CARD LITERALLY:
        # 1) Run `vibe start` in a terminal; 2) Press `Try again` (#retry).
        if fault_path.is_file():
            fault_path.unlink()
        fault_active = False

        skip_lines_retry = len(bootstrap_log.read_text(encoding="utf-8", errors="replace").splitlines()) if bootstrap_log.is_file() else 0
        start_res = subprocess.run(
            [str(vibe_bin), "start", "--no-open-browser"],
            cwd=case_root,
            env=service_env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=120,
            check=False,
        )
        if start_res.returncode == 0:
            intel_smoke.wait_for(
                lambda: base.is_unmanaged_ready(intel_smoke.local_json("/ready"))
                and intel_smoke.local_json("/health").get("status") == "ok",
                60,
            )

        retry_res = ax_helper.click_matching_element(
            app_proc.pid,
            roles=frozenset({"AXButton"}),
            in_web_area=True,
            dom_ids=frozenset({"retry"}),
            label_substrings=(copy["bootstrap_retry"].lower(),),
            require_frame=True,
            verify_after=lambda nodes: not _contains_label(nodes, copy["unrecovered_cli_do"]),
            settle_seconds=2.5,
        )

        # Wait for journal recovery (including bounded 55s S3 stop_dispatched_at settle window)
        # + live Workbench hydration (NOT the same unrecovered card).
        recovered_nodes: list[Any] = []
        journal_rolled_back_logged = False
        rec_deadline = time.monotonic() + 120.0
        while time.monotonic() < rec_deadline:
            cur_log = "\n".join(bootstrap_log.read_text(encoding="utf-8", errors="replace").splitlines()[skip_lines_retry:])
            mig_events = mig.parse_migration_bootstrap_events(cur_log)
            if any(e["event"] == "migration.journal_recovery" and e["outcome"] == "rolled_back" for e in mig_events):
                journal_rolled_back_logged = True
            recovered_nodes = ax_helper.walk_app_ax_tree(app_proc.pid)
            if (
                journal_rolled_back_logged
                and sum(1 for n in recovered_nodes if n.in_web_area) >= MIN_WORKBENCH_WEB_NODES
                and not _contains_label(recovered_nodes, copy["unrecovered_cli_do"])
            ):
                break
            time.sleep(1.0)

        _, post_rec = mig.read_home_migration_record(mig.isolated_migration_state_path(home), avibe_home)
        journal_cleared = isinstance(post_rec, dict) and post_rec.get("in_progress") is None
        recovered_ready_unmanaged = base.is_unmanaged_ready(intel_smoke.local_json("/ready"))

        # Quit and relaunch to prove recovery is durable (does not return to unrecovered card).
        base.quit_app_gracefully(app_proc, app_pgid, app_known)
        app_proc, app_pgid, app_known = None, None, {}
        skip_lines_relaunch = len(bootstrap_log.read_text(encoding="utf-8", errors="replace").splitlines()) if bootstrap_log.is_file() else 0
        app_proc, app_pgid, app_known = matrix._launch_desktop(main_bundle.binary, desktop_env, case_root)
        matrix._wait_desktop_attach(app_proc, bootstrap_log, skip_lines=skip_lines_relaunch)
        app_known.update(base.pgid_member_entries(app_pgid))
        enforce_no_relaunch_ask = _r3_enforces_no_relaunch_ask(main_bundle.tag)
        relaunch_obs = _observe_r3_relaunch(
            pid=app_proc.pid,
            copy=copy,
            enforce_no_relaunch_ask=enforce_no_relaunch_ask,
        )

        details = evaluate_r3_unrecovered_fault_and_recovery(
            ask_seen=ask_seen,
            accept_clicked=bool(accept_res.get("clicked")),
            rollback_incomplete_logged=rollback_incomplete_logged,
            unrecovered_card_do_seen=unrecovered_do_seen,
            unrecovered_card_why_seen=unrecovered_why_seen,
            unrecovered_retry_visible=unrecovered_retry_visible,
            journal_preserved_while_unrecovered=journal_preserved,
            vibe_start_exit_code=start_res.returncode,
            retry_clicked=bool(retry_res.get("clicked")),
            retry_click_method=str(retry_res.get("method") or "none"),
            journal_recovery_rolled_back_logged=journal_rolled_back_logged,
            journal_cleared_after_recovery=journal_cleared,
            recovered_workbench_nodes=sum(1 for n in recovered_nodes if n.in_web_area),
            recovered_unrecovered_card_absent=not _has_unrecovered_cli_card(recovered_nodes, copy),
            recovered_ready_unmanaged=recovered_ready_unmanaged,
            enforce_no_relaunch_ask=enforce_no_relaunch_ask,
            relaunch_workbench_nodes=relaunch_obs["relaunch_workbench_nodes"],
            relaunch_unrecovered_card_absent=relaunch_obs["relaunch_unrecovered_card_absent"],
            relaunch_ask_dialog_visible=relaunch_obs["relaunch_ask_dialog_visible"],
            relaunch_ask_dismissed=relaunch_obs["relaunch_ask_dismissed"],
            relaunch_post_dismiss_workbench_nodes=relaunch_obs["relaunch_post_dismiss_workbench_nodes"],
            relaunch_settings_hydrated=relaunch_obs["relaunch_settings_hydrated"],
            relaunch_settings_row_visible=relaunch_obs["relaunch_settings_row_visible"],
            relaunch_settings_action_clicked=relaunch_obs["relaunch_settings_action_clicked"],
            relaunch_settings_action_click_method=relaunch_obs["relaunch_settings_action_click_method"],
            relaunch_settings_reopened_dialog_visible=relaunch_obs["relaunch_settings_reopened_dialog_visible"],
            relaunch_settings_reopened_dialog_dismissed=relaunch_obs["relaunch_settings_reopened_dialog_dismissed"],
        )

        base.quit_app_gracefully(app_proc, app_pgid, app_known)
        app_proc, app_pgid, app_known = None, None, {}
        matrix._stop_cli_service(vibe_bin, case_root, service_env)
        service_stopped = True
        return {
            "id": "R3",
            "status": "pass",
            "what_a_user_gets": (
                "Host-level obstruction during live take-over produced `takeover_unrecovered_cli` with `in_progress` "
                f"preserved; clearing the fault and following the card literally (`vibe start` + AX click `#retry` "
                f"via {retry_res.get('method')}) cleared `in_progress` and exited the card to hydrated Workbench."
            ),
            "details": details,
        }
    finally:
        if fault_active and fault_path.is_file():
            try:
                fault_path.unlink()
            except OSError:
                pass
        cleanup_error: BaseException | None = None
        try:
            base.cleanup_app_process_group(app_proc, app_pgid, app_known)
        except BaseException as exc:
            cleanup_error = exc
        try:
            intel_smoke.stop_bundled_runtime(home, main_bundle.manifest, desktop_env)
        except Exception:
            pass
        if service_started and not service_stopped and vibe_bin.is_file():
            subprocess.run([str(vibe_bin), "stop"], cwd=case_root, env=service_env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30, check=False)
        if cleanup_error is not None:
            raise cleanup_error


def _run_r5(
    *,
    prev_bundle: matrix.VerifiedReleaseBundle,
    main_bundle: matrix.VerifiedReleaseBundle,
    case_root: Path,
    uv_cache: Path,
    uv_python: Path,
    copy: dict[str, Any],
) -> dict[str, Any]:
    intel_smoke.require(not intel_smoke.occupied())
    home, avibe_home, _bin_dir, _la, _service_env, desktop_env = base._isolated_envs(
        case_root, uv_cache=uv_cache, uv_python=uv_python
    )
    case_d._seed_disable_auto_update(home)
    _seed_workbench_config(avibe_home)
    prev_rid = str(prev_bundle.manifest["archive_sha256"])
    new_rid = str(main_bundle.manifest["archive_sha256"])

    app_proc: subprocess.Popen[bytes] | None = None
    app_pgid: int | None = None
    app_known: dict[int, str] = {}
    bundled_stopped = False
    try:
        # Step 1: Prior signed Desktop (e.g. rc7) creates and runs an existing Desktop-only home.
        app_proc, app_pgid, app_known = matrix._launch_desktop(prev_bundle.binary, desktop_env, case_root)
        _wait_bundled_ready(app_proc, prev_rid, timeout=180.0)
        app_known.update(base.pgid_member_entries(app_pgid))
        prev_ver = intel_smoke.local_json("/api/version")
        prev_ready_ok = (
            isinstance(prev_ver, dict)
            and prev_ver.get("managed_by") == "desktop"
            and prev_ver.get("current") == prev_bundle.package_version
        )
        prev_mig_absent = not mig.isolated_migration_state_path(home).exists()

        # Terminate prior shell while leaving prior bundled Runtime live (real in-place Desktop upgrade hand-over).
        base.cleanup_app_process_group(app_proc, app_pgid, app_known)
        app_proc, app_pgid, app_known = None, None, {}
        time.sleep(1.0)

        # Step 2: Candidate signed Desktop (e.g. rc8) opens the existing Desktop home and hands over.
        app_proc, app_pgid, app_known = matrix._launch_desktop(main_bundle.binary, desktop_env, case_root)
        _wait_bundled_ready(app_proc, new_rid, timeout=180.0)
        app_known.update(base.pgid_member_entries(app_pgid))

        _, new_ready = _probe_ready_status()
        new_ver = intel_smoke.local_json("/api/version")
        _wait_for_workbench_ax(app_proc.pid)
        time.sleep(3.0)
        home_nodes = ax_helper.walk_app_ax_tree(app_proc.pid)
        home_hits = _find_label_hits(home_nodes, copy["forbidden_takeover_labels"])

        _, settings_nodes, settings_state = _open_settings_general_via_ax(app_proc.pid, copy)
        settings_hits = _find_label_hits(settings_nodes, copy["forbidden_takeover_labels"])
        new_mig_exists = mig.isolated_migration_state_path(home).exists()

        details = evaluate_r5_desktop_upgrade_from_prev(
            prev_version=prev_bundle.package_version,
            prev_ready_ok=prev_ready_ok,
            prev_migration_journal_absent=prev_mig_absent,
            new_version=main_bundle.package_version,
            new_ready_payload=new_ready,
            expected_new_runtime_id=new_rid,
            new_version_payload=new_ver,
            home_web_area_nodes=sum(1 for n in home_nodes if n.in_web_area),
            home_takeover_hits=home_hits,
            settings_state=settings_state,
            settings_takeover_hits=settings_hits,
            new_migration_state_file_exists=new_mig_exists,
        )

        base.cleanup_app_process_group(app_proc, app_pgid, app_known)
        app_proc, app_pgid, app_known = None, None, {}
        intel_smoke.stop_bundled_runtime(home, main_bundle.manifest, desktop_env)
        intel_smoke.wait_for(lambda: not intel_smoke.occupied(), 30)
        bundled_stopped = True
        return {
            "id": "R5",
            "status": "pass",
            "what_a_user_gets": (
                f"Existing Desktop home upgraded from {prev_bundle.package_version} to {main_bundle.package_version} "
                "via live hand-over with 0 ask dialog, 0 take-over row, and no desktop-migration.json created."
            ),
            "details": details,
        }
    finally:
        cleanup_error: BaseException | None = None
        try:
            base.cleanup_app_process_group(app_proc, app_pgid, app_known)
        except BaseException as exc:
            cleanup_error = exc
        if not bundled_stopped:
            for bundle in (main_bundle, prev_bundle):
                try:
                    intel_smoke.stop_bundled_runtime(home, bundle.manifest, desktop_env)
                except Exception:
                    pass
        if cleanup_error is not None:
            raise cleanup_error


def _observe_r6_migrating_window(
    *,
    pid: int,
    poll_exited: Any,
    copy: dict[str, Any],
    now_fn: Any = time.monotonic,
    sleep_fn: Any = time.sleep,
    walk_ax_fn: Any = None,
    activate_fn: Any = None,
    probe_ready_fn: Any = None,
) -> dict[str, Any]:
    """Wait up to 180s for HTTP 503 `database_migrating`, then hold >= 30s (+15s slack).

    Positive migrating-card labels (`first_line_starting_seen` and
    `second_line_migrating_seen`) MUST be observed inside the confirmed
    migration hold window AFTER the first matching 503 `database_migrating` —
    never latched from pre-503 cold startup. Any `#retry` sighting in either
    phase fails closed.
    """
    walk_ax = walk_ax_fn or ax_helper.walk_app_ax_tree
    activate = activate_fn or ax_helper.activate_app
    probe_ready = probe_ready_fn or _probe_ready_status

    def _has_retry(nodes: list[Any]) -> bool:
        return bool(
            ax_helper.match_nodes(
                nodes,
                roles=frozenset({"AXButton"}),
                in_web_area=True,
                dom_ids=frozenset({"retry"}),
                label_substrings=(copy["bootstrap_retry"].lower(),),
                require_frame=True,
            )
        )

    # Phase 1: Wait up to 180s for Desktop runtime preparation + `/ready` HTTP 503
    # `database_migrating`. Never latch migrating-card labels before 503 arrives,
    # while still failing closed if `#retry` appears.
    migrating_started_at: float | None = None
    ready_503_seen = False
    retry_seen_while_migrating = False
    startup_deadline = now_fn() + R6_STARTUP_DEADLINE_SECONDS
    while now_fn() < startup_deadline:
        rc = poll_exited()
        if rc is not None:
            raise base.AttachAssertionError(f"r6_desktop_exited_{rc}")
        status_code, ready = probe_ready(timeout=1.5)
        nodes = walk_ax(pid)
        if _has_retry(nodes):
            retry_seen_while_migrating = True
        if status_code == 503 and ready.get("code") == "database_migrating":
            ready_503_seen = True
            migrating_started_at = now_fn()
            break
        sleep_fn(1.0)

    # Phase 2: Confirmed migration hold window (>= 30s, +15s slack). Only AX
    # observations inside this post-503 window count as positive migrating-card proof.
    first_line_seen = False
    second_line_seen = False
    if migrating_started_at is not None:
        activate(pid)
        hold_deadline = migrating_started_at + LOCK_HOLD_SECONDS + R6_SECOND_LINE_SLACK_SECONDS
        while now_fn() < hold_deadline:
            rc = poll_exited()
            if rc is not None:
                raise base.AttachAssertionError(f"r6_desktop_exited_{rc}")
            nodes = walk_ax(pid)
            if _contains_label(nodes, copy["bootstrap_starting"]):
                first_line_seen = True
            if _contains_label(nodes, copy["bootstrap_database_migrating"]):
                second_line_seen = True
            if _has_retry(nodes):
                retry_seen_while_migrating = True
            if (now_fn() - migrating_started_at) >= LOCK_HOLD_SECONDS and first_line_seen and second_line_seen:
                break
            sleep_fn(1.0)

    lock_held_seconds = (now_fn() - migrating_started_at) if migrating_started_at is not None else 0.0
    return {
        "ready_503_seen": ready_503_seen,
        "lock_held_seconds": lock_held_seconds,
        "first_line_seen": first_line_seen,
        "second_line_seen": second_line_seen,
        "retry_seen_while_migrating": retry_seen_while_migrating,
    }


def _run_r6(
    *,
    main_bundle: matrix.VerifiedReleaseBundle,
    case_root: Path,
    uv_cache: Path,
    uv_python: Path,
    copy: dict[str, Any],
) -> dict[str, Any]:
    intel_smoke.require(not intel_smoke.occupied())
    home, avibe_home, _bin_dir, _la, _service_env, desktop_env = base._isolated_envs(
        case_root, uv_cache=uv_cache, uv_python=uv_python
    )
    case_d._seed_disable_auto_update(home)
    _seed_workbench_config(avibe_home)
    runtime_id = str(main_bundle.manifest["archive_sha256"])

    state_dir = avibe_home / "state"
    state_dir.mkdir(parents=True, exist_ok=True)
    lock_path = state_dir / "migration.lock"

    lock_handle = None
    app_proc: subprocess.Popen[bytes] | None = None
    app_pgid: int | None = None
    app_known: dict[int, str] = {}
    bundled_stopped = False
    try:
        lock_handle = lock_path.open("a+", encoding="utf-8")
        fcntl.flock(lock_handle.fileno(), fcntl.LOCK_EX)

        app_proc, app_pgid, app_known = matrix._launch_desktop(main_bundle.binary, desktop_env, case_root)
        ax_helper.activate_app(app_proc.pid)

        obs = _observe_r6_migrating_window(
            pid=app_proc.pid,
            poll_exited=app_proc.poll,
            copy=copy,
        )
        ready_503_seen = obs["ready_503_seen"]
        lock_held_seconds = obs["lock_held_seconds"]
        first_line_seen = obs["first_line_seen"]
        second_line_seen = obs["second_line_seen"]
        retry_seen_while_migrating = obs["retry_seen_while_migrating"]

        # Release the migration lock; Desktop MUST open Workbench by itself with zero clicks.
        fcntl.flock(lock_handle.fileno(), fcntl.LOCK_UN)
        lock_handle.close()
        lock_handle = None

        _wait_bundled_ready(app_proc, runtime_id, timeout=120.0)
        app_known.update(base.pgid_member_entries(app_pgid))
        wb_nodes = _wait_for_workbench_ax(app_proc.pid, timeout=45.0)
        time.sleep(2.0)
        wb_nodes = ax_helper.walk_app_ax_tree(app_proc.pid)
        mig_exists = mig.isolated_migration_state_path(home).exists()

        details = evaluate_r6_lock_30s_migrating_card(
            ready_503_database_migrating_seen=ready_503_seen,
            lock_held_seconds=lock_held_seconds,
            first_line_starting_seen=first_line_seen,
            second_line_migrating_seen=second_line_seen,
            retry_absent_while_migrating=not retry_seen_while_migrating,
            auto_opened_ready_ok=True,
            workbench_web_area_nodes=sum(1 for n in wb_nodes if n.in_web_area),
            migrating_line_gone_after_open=not _contains_label(wb_nodes, copy["bootstrap_database_migrating"]),
            migration_state_file_exists=mig_exists,
        )

        base.cleanup_app_process_group(app_proc, app_pgid, app_known)
        app_proc, app_pgid, app_known = None, None, {}
        intel_smoke.stop_bundled_runtime(home, main_bundle.manifest, desktop_env)
        intel_smoke.wait_for(lambda: not intel_smoke.occupied(), 30)
        bundled_stopped = True
        return {
            "id": "R6",
            "status": "pass",
            "what_a_user_gets": (
                f"With migration.lock held {lock_held_seconds:.1f}s, `/ready` answered 503 `database_migrating`, "
                "the Desktop bootstrap card showed its second line without `#retry`, and releasing the lock "
                "opened hydrated Workbench automatically with no desktop-migration.json created."
            ),
            "details": details,
        }
    finally:
        if lock_handle is not None:
            try:
                fcntl.flock(lock_handle.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
            try:
                lock_handle.close()
            except OSError:
                pass
        cleanup_error: BaseException | None = None
        try:
            base.cleanup_app_process_group(app_proc, app_pgid, app_known)
        except BaseException as exc:
            cleanup_error = exc
        if not bundled_stopped:
            try:
                intel_smoke.stop_bundled_runtime(home, main_bundle.manifest, desktop_env)
            except Exception:
                pass
        if cleanup_error is not None:
            raise cleanup_error


def render_rc8_proof_markdown(tag: str, peer_tag: str, records: list[dict[str, Any]]) -> str:
    lines = [
        f"## Signed-DMG RC8 migration proof ({tag}, prior Desktop {peer_tag})",
        "",
        "| Row | Status | What a user gets |",
        "| --- | --- | --- |",
    ]
    for rec in records:
        what = str(rec.get("what_a_user_gets", "")).replace("|", "/").replace("\n", " ")
        lines.append(f"| {rec['id']} | {str(rec['status']).upper()} | {what} |")
    return "\n".join(lines) + "\n"


def run_rc8_proof(
    *,
    evidence: base.Evidence,
    root: Path,
    main_bundle: matrix.VerifiedReleaseBundle,
    peer_bundle: matrix.VerifiedReleaseBundle,
    long_gap_seconds: int,
    post_gap_poll_seconds: int,
    include_case_d: bool = True,
) -> list[dict[str, Any]]:
    copy = load_rc8_i18n_contract(REPO_ROOT)
    uv_cache = root / "rc8-uv-cache"
    uv_python = root / "rc8-uv-python"
    uv_cache.mkdir(parents=True, exist_ok=True)
    uv_python.mkdir(parents=True, exist_ok=True)

    r7_sink: dict[str, Any] = {}
    r7_runs = _r7_runs_for(main_bundle.tag)
    specs = (
        ("r1a_script_home_accept", "R1a", lambda: _run_r1a(main_bundle=main_bundle, case_root=root / "rc8-r1a", uv_cache=uv_cache, uv_python=uv_python, copy=copy, r7_sink=r7_sink if r7_runs else None)),
        ("r7_old_install_uninstall_after_takeover", "R7", lambda: _r7_from_r1a(r7_sink) if r7_runs else _r7_not_run(main_bundle.tag)),
        ("r1b_script_home_decline_and_settings", "R1b", lambda: _run_r1b(main_bundle=main_bundle, case_root=root / "rc8-r1b", uv_cache=uv_cache, uv_python=uv_python, copy=copy)),
        ("r1c_network_access_takeover", "R1c", lambda: _run_r1a(main_bundle=main_bundle, case_root=root / "rc8-r1c", uv_cache=uv_cache, uv_python=uv_python, copy=copy, network_access=True)),
        ("r2_desktop_only_home", "R2", lambda: _run_r2(main_bundle=main_bundle, case_root=root / "rc8-r2", uv_cache=uv_cache, uv_python=uv_python, copy=copy)),
        ("r3_unrecovered_fault_and_literal_recovery", "R3", lambda: _run_r3(main_bundle=main_bundle, case_root=root / "rc8-r3", uv_cache=uv_cache, uv_python=uv_python, copy=copy)),
        ("r5_desktop_upgrade_from_prev", "R5", lambda: _run_r5(prev_bundle=peer_bundle, main_bundle=main_bundle, case_root=root / "rc8-r5", uv_cache=uv_cache, uv_python=uv_python, copy=copy)),
        ("r6_lock_30s_migrating_card", "R6", lambda: _run_r6(main_bundle=main_bundle, case_root=root / "rc8-r6", uv_cache=uv_cache, uv_python=uv_python, copy=copy)),
    )

    records: list[dict[str, Any]] = []
    any_failed = False
    for stage_name, row_id, fn in specs:
        started = time.monotonic()
        evidence.data["verdicts"][stage_name] = "fail"
        try:
            rec = fn()
            evidence.data["verdicts"][stage_name] = "not_run" if rec.get("status") == "not_run" else "pass"
        except Exception as exc:
            any_failed = True
            reason = exc.reason if isinstance(exc, base.AttachAssertionError) else type(exc).__name__
            if not evidence.data.get("failure_reason"):
                evidence.data["failure_reason"] = f"{stage_name}_{reason}"
            rec = {
                "id": row_id,
                "status": "fail",
                "failure_reason": reason,
                "what_a_user_gets": f"Row {row_id} failed ({reason}).",
                "details": exc.details if isinstance(exc, base.AttachAssertionError) else {},
            }
        finally:
            evidence.data["ms"][stage_name] = round((time.monotonic() - started) * 1000)
        records.append(rec)
        try:
            intel_smoke.wait_for(lambda: not intel_smoke.occupied(), 15)
        except TimeoutError:
            pass

    if include_case_d:
        try:
            case_d.run_case_d(
                evidence=evidence,
                root=root,
                tag=main_bundle.tag,
                desktop_version=main_bundle.desktop_version,
                package_version=main_bundle.package_version,
                upgrade_tag=peer_bundle.tag,
                upgrade_package_version=peer_bundle.package_version,
                initial_wheel=main_bundle.wheel,
                upgrade_wheel=peer_bundle.wheel,
                app=main_bundle.app,
                binary=main_bundle.binary,
                manifest=main_bundle.manifest,
                long_gap_seconds=long_gap_seconds,
                post_gap_poll_seconds=post_gap_poll_seconds,
                include_retry_variant=True,
            )
        except Exception as exc:
            any_failed = True
            reason = exc.reason if isinstance(exc, base.AttachAssertionError) else type(exc).__name__
            if not evidence.data.get("failure_reason"):
                evidence.data["failure_reason"] = f"case_d_{reason}"

    evidence.data["rc8_proof"] = {
        "contract": mig.MIGRATION_CONTRACT["source_pr"],
        "tag": main_bundle.tag,
        "peer_tag": peer_bundle.tag,
        "rows": records,
    }
    evidence.data["rc8_proof_markdown"] = render_rc8_proof_markdown(main_bundle.tag, peer_bundle.tag, records)
    if any_failed:
        raise base.AttachAssertionError(evidence.data.get("failure_reason") or "rc8_proof_failed")
    return records
