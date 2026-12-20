"""Hosted macOS Migration acceptance smoke skeleton (mode=migration_smoke).

Covers the real-process invariants verifiable against a signed Desktop carrying PR #5896:
- M1: Desktop opens over a running script service -> offer-only, zero mutation until accepted.
- M2a: Pre-seeded `in_progress` journal over a STOPPED script service -> crash-journal rollback
       restarts the real script service, logs `migration.journal_recovery outcome=rolled_back`,
       clears `in_progress`, and adopts the restored service.
- M2b: Pre-seeded `in_progress` journal while Desktop's bundled Runtime IS serving ->
       logs `migration.journal_recovery outcome=completed_already_running`, records
       `migrated_at`, and clears `in_progress`.
- M3: Desktop opens over a stopped script home -> built-in Runtime starts (reuses Case B).

All PR #5896 state-file and `bootstrap.log` names live in ONE constants block below so
re-syncing after #5896 review settles is a few-line edit.
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import signal
import subprocess
import time
from typing import Any

try:
    from scripts import smoke_desktop_case_d as case_d
    from scripts import smoke_desktop_first_open_attach as base
    from scripts import smoke_desktop_migration_matrix as matrix
    from scripts import smoke_published_intel_desktop as intel_smoke
except ImportError:  # pragma: no cover - direct invocation from scripts/
    import smoke_desktop_case_d as case_d  # type: ignore[no-redef]
    import smoke_desktop_first_open_attach as base  # type: ignore[no-redef]
    import smoke_desktop_migration_matrix as matrix  # type: ignore[no-redef]
    import smoke_published_intel_desktop as intel_smoke  # type: ignore[no-redef]

# ---------------------------------------------------------------------------
# Merged #5896 + #5924 + #5933 (dd79df8c) signal contract — single source of truth.
# ---------------------------------------------------------------------------
MIGRATION_CONTRACT: dict[str, Any] = {
    "source_pr": "#5896+#5924+#5933@dd79df8c",
    "state_file_name": "desktop-migration.json",
    "schema_version": 1,
    "key_schema_version": "schema_version",
    "key_homes": "homes",
    "key_in_progress": "in_progress",
    "key_offer_dismissed": "offer_dismissed",
    "key_migrated_at": "migrated_at",
    "key_original_launcher": "original_launcher",
    "key_autostart_was_on": "autostart_was_on",
    "journal_key_launcher": "launcher",
    "journal_key_autostart_was_on": "autostart_was_on",
    "journal_key_started_at": "started_at",
    "journal_key_origin": "origin",
    "journal_key_attempted_runtime_id": "attempted_runtime_id",
    "event_precheck": "migration.precheck",
    "event_step": "migration.step",
    "event_rollback": "migration.rollback",
    "event_journal_recovery": "migration.journal_recovery",
    "event_completed": "migration.completed",
    "outcome_rolled_back": "rolled_back",
    "outcome_completed_already_running": "completed_already_running",
    "outcome_incomplete": "incomplete",
    "destructive_events": frozenset({"migration.step", "migration.completed", "migration.rollback"}),
    "managed_stop_refusal_en": (
        "This Avibe is managed by the Avibe desktop app. "
        "Stop it from the Avibe menu bar icon. Nothing was changed."
    ),
}


def isolated_migration_state_path(home: Path) -> Path:
    """Return `desktop-migration.json` strictly inside the isolated `$HOME/Library/Application Support`."""
    resolved_home = home.resolve()
    app_support = (resolved_home / case_d.APP_SUPPORT_REL).resolve()
    state_path = (app_support / MIGRATION_CONTRACT["state_file_name"]).resolve()
    if not state_path.is_relative_to(resolved_home):
        raise base.AttachAssertionError("migration_state_path_escaped_isolated_home")
    return state_path


def canonical_home_key(avibe_home: Path) -> str:
    return str(avibe_home.resolve())


def write_preseeded_in_progress_journal(
    *,
    home: Path,
    avibe_home: Path,
    launcher: Path,
    autostart_was_on: bool = False,
    origin: str | None = None,
    attempted_runtime_id: str | None = None,
) -> Path:
    """Pre-seed an `in_progress` journal STRICTLY in the isolated Application Support dir."""
    state_path = isolated_migration_state_path(home)
    state_path.parent.mkdir(parents=True, exist_ok=True)
    key = canonical_home_key(avibe_home)
    journal: dict[str, Any] = {
        MIGRATION_CONTRACT["journal_key_launcher"]: str(launcher),
        MIGRATION_CONTRACT["journal_key_autostart_was_on"]: bool(autostart_was_on),
        MIGRATION_CONTRACT["journal_key_started_at"]: datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        MIGRATION_CONTRACT["journal_key_origin"]: origin or f"http://127.0.0.1:{base.PORT}",
    }
    if attempted_runtime_id is not None:
        journal[MIGRATION_CONTRACT["journal_key_attempted_runtime_id"]] = attempted_runtime_id
    payload = {
        MIGRATION_CONTRACT["key_schema_version"]: MIGRATION_CONTRACT["schema_version"],
        MIGRATION_CONTRACT["key_homes"]: {
            key: {
                MIGRATION_CONTRACT["key_offer_dismissed"]: False,
                MIGRATION_CONTRACT["key_in_progress"]: journal,
            }
        },
    }
    state_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    os.chmod(state_path, 0o600)
    return state_path


def read_home_migration_record(state_path: Path, avibe_home: Path) -> tuple[bool, dict[str, Any] | None]:
    """Read `(file_exists, home_record_or_None)` from `desktop-migration.json`."""
    if not state_path.exists():
        return False, None
    raw = json.loads(state_path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict) or raw.get(MIGRATION_CONTRACT["key_schema_version"]) != MIGRATION_CONTRACT["schema_version"]:
        raise base.AttachAssertionError("migration_state_schema_invalid")
    homes = raw.get(MIGRATION_CONTRACT["key_homes"])
    if not isinstance(homes, dict):
        raise base.AttachAssertionError("migration_state_homes_invalid")
    rec = homes.get(canonical_home_key(avibe_home))
    if rec is not None and not isinstance(rec, dict):
        raise base.AttachAssertionError("migration_state_record_invalid")
    return True, rec


def parse_migration_bootstrap_events(bootstrap_text: str) -> list[dict[str, str]]:
    """Extract sanitized `migration.*` records from raw `bootstrap.log` text."""
    events: list[dict[str, str]] = []
    for raw in bootstrap_text.splitlines():
        match = base.BOOTSTRAP_RECORD_RE.fullmatch(raw)
        if not match:
            continue
        event = match.group("event")
        if not event.startswith("migration."):
            continue
        fields = dict(base.BOOTSTRAP_FIELD_RE.findall(match.group("fields")))
        events.append({"event": event, "outcome": fields.get("outcome", ""), "step": fields.get("step", "")})
    return events


def evaluate_m1_offer_only(
    *,
    bootstrap_text: str,
    state_exists: bool,
    home_record: dict[str, Any] | None,
    version_payload: dict[str, Any],
    expected_version: str,
) -> dict[str, Any]:
    """M1: Opening Desktop over a running script service only offers; nothing mutates until accepted."""
    mig_events = parse_migration_bootstrap_events(bootstrap_text)
    destructive = [e for e in mig_events if e["event"] in MIGRATION_CONTRACT["destructive_events"]]
    in_progress = home_record.get(MIGRATION_CONTRACT["key_in_progress"]) if isinstance(home_record, dict) else None
    migrated_at = home_record.get(MIGRATION_CONTRACT["key_migrated_at"]) if isinstance(home_record, dict) else None
    dismissed = bool(home_record.get(MIGRATION_CONTRACT["key_offer_dismissed"])) if isinstance(home_record, dict) else False
    summary = {
        "state_file_exists": state_exists,
        "has_in_progress": in_progress is not None,
        "has_migrated_at": migrated_at is not None,
        "offer_dismissed": dismissed,
        "migration_events": mig_events[:20],
        "running_version": version_payload.get("current") if isinstance(version_payload, dict) else None,
        "managed_by": version_payload.get("managed_by") if isinstance(version_payload, dict) else None,
    }
    if destructive:
        raise base.AttachAssertionError("m1_unexpected_migration_executed", summary)
    if in_progress is not None or migrated_at is not None or dismissed:
        raise base.AttachAssertionError("m1_migration_state_mutated_without_accept", summary)
    if (
        not isinstance(version_payload, dict)
        or version_payload.get("current") != expected_version
        or version_payload.get("managed_by") is not None
    ):
        raise base.AttachAssertionError("m1_service_not_unmanaged_script", summary)
    return summary


def evaluate_m2a_journal_rollback(
    *,
    bootstrap_text: str,
    home_record: dict[str, Any] | None,
    service_origin: dict[str, str],
    ready_payload: dict[str, Any],
    version_payload: dict[str, Any],
    expected_version: str,
) -> dict[str, Any]:
    """M2a: Leftover `in_progress` journal over stopped script service rolls back & restores real script service."""
    mig_events = parse_migration_bootstrap_events(bootstrap_text)
    rolled_back_logged = any(
        e["event"] == MIGRATION_CONTRACT["event_journal_recovery"]
        and e["outcome"] == MIGRATION_CONTRACT["outcome_rolled_back"]
        for e in mig_events
    )
    in_progress = home_record.get(MIGRATION_CONTRACT["key_in_progress"]) if isinstance(home_record, dict) else None
    migrated_at = home_record.get(MIGRATION_CONTRACT["key_migrated_at"]) if isinstance(home_record, dict) else None
    summary = {
        "rolled_back_logged": rolled_back_logged,
        "migration_events": mig_events[:20],
        "in_progress_cleared": in_progress is None,
        "migrated_at_absent": migrated_at is None,
        "service_origin": service_origin,
        "ready_unmanaged": base.is_unmanaged_ready(ready_payload),
        "running_version": version_payload.get("current") if isinstance(version_payload, dict) else None,
        "managed_by": version_payload.get("managed_by") if isinstance(version_payload, dict) else None,
    }
    if not rolled_back_logged:
        raise base.AttachAssertionError("m2a_journal_rollback_event_missing", summary)
    if in_progress is not None:
        raise base.AttachAssertionError("m2a_in_progress_journal_not_cleared", summary)
    if migrated_at is not None:
        raise base.AttachAssertionError("m2a_unexpected_migrated_at_recorded", summary)
    if service_origin.get("origin") != "script_install_generation":
        raise base.AttachAssertionError("m2a_restored_service_not_script_generation", summary)
    if not base.is_unmanaged_ready(ready_payload):
        raise base.AttachAssertionError("m2a_ready_not_unmanaged", summary)
    if (
        not isinstance(version_payload, dict)
        or version_payload.get("current") != expected_version
        or version_payload.get("managed_by") is not None
    ):
        raise base.AttachAssertionError("m2a_version_not_unmanaged_script", summary)
    return summary


def evaluate_m2b_journal_completed(
    *,
    bootstrap_text: str,
    home_record: dict[str, Any] | None,
    expected_runtime_id: str,
    ready_payload: dict[str, Any],
    version_payload: dict[str, Any],
) -> dict[str, Any]:
    """M2b: Leftover `in_progress` journal while bundled Runtime is already serving completes cleanly."""
    mig_events = parse_migration_bootstrap_events(bootstrap_text)
    completed_logged = any(
        e["event"] == MIGRATION_CONTRACT["event_journal_recovery"]
        and e["outcome"] == MIGRATION_CONTRACT["outcome_completed_already_running"]
        for e in mig_events
    )
    in_progress = home_record.get(MIGRATION_CONTRACT["key_in_progress"]) if isinstance(home_record, dict) else None
    migrated_at = home_record.get(MIGRATION_CONTRACT["key_migrated_at"]) if isinstance(home_record, dict) else None
    summary = {
        "completed_logged": completed_logged,
        "migration_events": mig_events[:20],
        "in_progress_cleared": in_progress is None,
        "migrated_at_recorded": isinstance(migrated_at, str) and bool(migrated_at.strip()),
        "ready_has_expected_runtime_id": (
            isinstance(ready_payload, dict)
            and ready_payload.get("ready") is True
            and ready_payload.get("desktop_runtime_id") == expected_runtime_id
        ),
        "managed_by": version_payload.get("managed_by") if isinstance(version_payload, dict) else None,
    }
    if not completed_logged:
        raise base.AttachAssertionError("m2b_journal_completed_event_missing", summary)
    if in_progress is not None:
        raise base.AttachAssertionError("m2b_in_progress_journal_not_cleared", summary)
    if not summary["migrated_at_recorded"]:
        raise base.AttachAssertionError("m2b_migrated_at_missing", summary)
    if not summary["ready_has_expected_runtime_id"]:
        raise base.AttachAssertionError("m2b_bundled_runtime_not_serving", summary)
    if not isinstance(version_payload, dict) or version_payload.get("managed_by") != "desktop":
        raise base.AttachAssertionError("m2b_version_not_desktop_managed", summary)
    return summary


def _run_m1(
    *,
    main_bundle: matrix.VerifiedReleaseBundle,
    case_root: Path,
    uv_cache: Path,
    uv_python: Path,
    real_launch_agents: Path,
    pre_install_real_launch_agents: dict[str, base.FileEntry],
    pre_install_launchctl_labels: tuple[str, ...],
) -> dict[str, Any]:
    intel_smoke.require(not intel_smoke.occupied())
    home, avibe_home, bin_dir, launch_agents, service_env, desktop_env = base._isolated_envs(
        case_root, uv_cache=uv_cache, uv_python=uv_python
    )
    case_d._seed_disable_auto_update(home)
    vibe_bin = case_d._install_cli_wheel(main_bundle.wheel, case_root, avibe_home, bin_dir, service_env)
    app_proc: subprocess.Popen[bytes] | None = None
    app_pgid: int | None = None
    app_known: dict[int, str] = {}
    service_started = False
    service_stopped = False
    try:
        service_started = True
        case_d._start_cli_service(vibe_bin, case_root, service_env)
        before = base._settled_before_snapshot(
            avibe_home, launch_agents, pre_install_real_launch_agents, pre_install_launchctl_labels
        )
        base.run_control_probes()
        control_after = base.take_snapshot(
            avibe_home, launch_agents, real_launch_agents_dir=real_launch_agents, launchctl_labels=base.current_launchctl_labels()
        )
        app_proc, app_pgid, app_known = matrix._launch_desktop(main_bundle.binary, desktop_env, case_root)
        bootstrap_text = matrix._wait_desktop_attach(app_proc, home / base.BOOTSTRAP_LOG_REL)
        app_known.update(base.pgid_member_entries(app_pgid))

        after = base.take_snapshot(
            avibe_home, launch_agents, real_launch_agents_dir=real_launch_agents, launchctl_labels=base.current_launchctl_labels()
        )
        base.assert_attach_invariants(
            before,
            after,
            intel_smoke.local_json("/ready"),
            intel_smoke.local_json("/health"),
            bootstrap_text,
            control_after=control_after,
            service_alive=base.pid_alive(before.service_pid),
            ui_alive=base.pid_alive(before.ui_pid),
        )
        state_exists, home_rec = read_home_migration_record(isolated_migration_state_path(home), avibe_home)
        details = evaluate_m1_offer_only(
            bootstrap_text=bootstrap_text,
            state_exists=state_exists,
            home_record=home_rec,
            version_payload=intel_smoke.local_json("/api/version"),
            expected_version=main_bundle.package_version,
        )
        base.quit_app_gracefully(app_proc, app_pgid, app_known)
        app_proc = None
        app_pgid = None
        app_known = {}
        matrix._stop_cli_service(vibe_bin, case_root, service_env, (before.service_pid, before.ui_pid))
        service_stopped = True
        return {
            "id": "M1",
            "status": "pass",
            "what_a_user_gets": "Opening Desktop over a running script service only offers; PIDs, ~/.avibe, LaunchAgents, and desktop-migration.json stayed unmutated.",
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


def _run_m2a(
    *,
    main_bundle: matrix.VerifiedReleaseBundle,
    case_root: Path,
    uv_cache: Path,
    uv_python: Path,
) -> dict[str, Any]:
    intel_smoke.require(not intel_smoke.occupied())
    home, avibe_home, bin_dir, _la, service_env, desktop_env = base._isolated_envs(
        case_root, uv_cache=uv_cache, uv_python=uv_python
    )
    case_d._seed_disable_auto_update(home)
    vibe_bin = case_d._install_cli_wheel(main_bundle.wheel, case_root, avibe_home, bin_dir, service_env)
    app_proc: subprocess.Popen[bytes] | None = None
    app_pgid: int | None = None
    app_known: dict[int, str] = {}
    cli_started = False
    cli_stopped = False
    try:
        # Seed a real script install, then explicitly stop the script service via `vibe stop`
        # through the stable launcher (`~/.local/bin/vibe`) in the isolated $HOME so port 5123
        # is down at Desktop launch when crash-journal rollback runs.
        cli_started = True
        case_d._start_cli_service(vibe_bin, case_root, service_env)
        initial_svc = base.read_pid_file(avibe_home / "runtime/vibe.pid")
        initial_ui = base.read_pid_file(avibe_home / "runtime/vibe-ui.pid")
        matrix._stop_cli_service(vibe_bin, case_root, service_env, (initial_svc, initial_ui))
        cli_stopped = True
        intel_smoke.require(not intel_smoke.occupied())

        state_path = write_preseeded_in_progress_journal(
            home=home, avibe_home=avibe_home, launcher=vibe_bin, autostart_was_on=False
        )
        # Mark CLI service as potentially live BEFORE launching journal recovery so any
        # failure after recovery restarts the script service still stops it in `finally`.
        cli_stopped = False
        app_proc, app_pgid, app_known = matrix._launch_desktop(main_bundle.binary, desktop_env, case_root)
        bootstrap_text = matrix._wait_desktop_attach(app_proc, home / base.BOOTSTRAP_LOG_REL)
        app_known.update(base.pgid_member_entries(app_pgid))

        restored_svc_pid = base.read_pid_file(avibe_home / "runtime/vibe.pid")
        service_origin = case_d.inspect_pid_origin(restored_svc_pid, home, avibe_home)
        _exists, home_rec = read_home_migration_record(state_path, avibe_home)
        details = evaluate_m2a_journal_rollback(
            bootstrap_text=bootstrap_text,
            home_record=home_rec,
            service_origin=service_origin,
            ready_payload=intel_smoke.local_json("/ready"),
            version_payload=intel_smoke.local_json("/api/version"),
            expected_version=main_bundle.package_version,
        )
        base.quit_app_gracefully(app_proc, app_pgid, app_known)
        app_proc = None
        app_pgid = None
        app_known = {}
        matrix._stop_cli_service(vibe_bin, case_root, service_env)
        cli_stopped = True
        return {
            "id": "M2a",
            "status": "pass",
            "what_a_user_gets": "Startup crash-journal recovery rolled back a pre-seeded in_progress take-over, restarted the real script service, cleared in_progress, and adopted it.",
            "details": details,
        }
    finally:
        cleanup_error: BaseException | None = None
        try:
            base.cleanup_app_process_group(app_proc, app_pgid, app_known)
        except BaseException as exc:
            cleanup_error = exc
        if cli_started and not cli_stopped and vibe_bin.is_file():
            subprocess.run([str(vibe_bin), "stop"], cwd=case_root, env=service_env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30, check=False)
        try:
            intel_smoke.stop_bundled_runtime(home, main_bundle.manifest, desktop_env)
        except Exception:
            pass
        if cleanup_error is not None:
            raise cleanup_error


def _run_m2b(
    *,
    main_bundle: matrix.VerifiedReleaseBundle,
    case_root: Path,
    uv_cache: Path,
    uv_python: Path,
) -> dict[str, Any]:
    intel_smoke.require(not intel_smoke.occupied())
    home, avibe_home, bin_dir, _la, service_env, desktop_env = base._isolated_envs(
        case_root, uv_cache=uv_cache, uv_python=uv_python
    )
    case_d._seed_disable_auto_update(home)
    vibe_bin = case_d._install_cli_wheel(main_bundle.wheel, case_root, avibe_home, bin_dir, service_env)
    runtime_id = str(main_bundle.manifest["archive_sha256"])
    app_proc: subprocess.Popen[bytes] | None = None
    app_pgid: int | None = None
    app_known: dict[int, str] = {}
    bundled_started = False
    bundled_stopped = False
    try:
        # Start Desktop's bundled Runtime on this isolated home, then SIGKILL only the Desktop
        # shell (simulating a crash right after start_bundled while the detached Runtime stays live).
        app_proc, app_pgid, app_known = matrix._launch_desktop(main_bundle.binary, desktop_env, case_root)
        bundled_started = True
        intel_smoke.wait_for(
            lambda: intel_smoke.local_json("/ready").get("desktop_runtime_id") == runtime_id
            and intel_smoke.local_json("/health").get("status") == "ok",
            180,
        )
        os.kill(app_proc.pid, signal.SIGKILL)
        app_proc.wait(timeout=10)
        app_proc = None
        app_pgid = None
        app_known = {}
        time.sleep(1)
        intel_smoke.require(intel_smoke.local_json("/ready").get("desktop_runtime_id") == runtime_id)

        state_path = write_preseeded_in_progress_journal(
            home=home,
            avibe_home=avibe_home,
            launcher=vibe_bin,
            autostart_was_on=False,
            attempted_runtime_id=runtime_id,
        )
        bootstrap_log = home / base.BOOTSTRAP_LOG_REL
        skip_lines = len(bootstrap_log.read_text(encoding="utf-8", errors="replace").splitlines()) if bootstrap_log.is_file() else 0
        app_proc, app_pgid, app_known = matrix._launch_desktop(main_bundle.binary, desktop_env, case_root)
        bootstrap_text = matrix._wait_desktop_attach(app_proc, bootstrap_log, skip_lines=skip_lines)
        app_known.update(base.pgid_member_entries(app_pgid))

        _exists, home_rec = read_home_migration_record(state_path, avibe_home)
        details = evaluate_m2b_journal_completed(
            bootstrap_text=bootstrap_text,
            home_record=home_rec,
            expected_runtime_id=runtime_id,
            ready_payload=intel_smoke.local_json("/ready"),
            version_payload=intel_smoke.local_json("/api/version"),
        )
        base.cleanup_app_process_group(app_proc, app_pgid, app_known)
        app_proc = None
        app_pgid = None
        app_known = {}
        intel_smoke.stop_bundled_runtime(home, main_bundle.manifest, desktop_env)
        intel_smoke.wait_for(lambda: not intel_smoke.occupied(), 30)
        bundled_stopped = True
        return {
            "id": "M2b",
            "status": "pass",
            "what_a_user_gets": "Startup crash-journal recovery detected the running bundled Runtime, recorded migrated_at, and cleared in_progress.",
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


def evaluate_m5_trampoline_stop_refusal(
    *,
    expected_runtime_id: str,
    before_service_pid: int,
    before_ui_pid: int,
    before_service_lstart: str,
    before_ui_lstart: str,
    plain_stop: dict[str, Any],
    agent_stop: dict[str, Any],
    after_service_pid: int,
    after_ui_pid: int,
    after_service_lstart: str,
    after_ui_lstart: str,
    after_service_alive: bool,
    after_ui_alive: bool,
    after_ready: dict[str, Any],
    observed_restart: dict[str, Any] | None = None,
    observed_start: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """M5: On a Desktop-managed kernel, `vibe stop` refuses from both plain and Agent shells without mutating PIDs.

    Records `vibe restart` and `vibe start` outcomes as plain facts without asserting them.
    """
    expected_msg = str(MIGRATION_CONTRACT["managed_stop_refusal_en"])
    pids_and_starts_unchanged = (
        after_service_pid == before_service_pid
        and after_ui_pid == before_ui_pid
        and bool(before_service_lstart)
        and after_service_lstart == before_service_lstart
        and bool(before_ui_lstart)
        and after_ui_lstart == before_ui_lstart
    )
    plain_refused_code = int(plain_stop.get("exit_code", 0)) != 0
    agent_refused_code = int(agent_stop.get("exit_code", 0)) != 0
    plain_refusal_text_ok = expected_msg in str(plain_stop.get("output_tail", ""))
    agent_refusal_text_ok = expected_msg in str(agent_stop.get("output_tail", ""))
    ready_ok = (
        isinstance(after_ready, dict)
        and after_ready.get("ready") is True
        and after_ready.get("desktop_runtime_id") == expected_runtime_id
    )
    summary = {
        "plain_stop": plain_stop,
        "agent_stop": agent_stop,
        "plain_refused_code": plain_refused_code,
        "agent_refused_code": agent_refused_code,
        "plain_refusal_text_ok": plain_refusal_text_ok,
        "agent_refusal_text_ok": agent_refusal_text_ok,
        "pids_and_starts_unchanged": pids_and_starts_unchanged,
        "after_service_alive": after_service_alive,
        "after_ui_alive": after_ui_alive,
        "after_ready_desktop_managed": ready_ok,
        "observed_restart": observed_restart,
        "observed_start": observed_start,
    }
    if not plain_refused_code or not agent_refused_code:
        raise base.AttachAssertionError("m5_vibe_stop_did_not_refuse", summary)
    if not plain_refusal_text_ok or not agent_refusal_text_ok:
        raise base.AttachAssertionError("m5_vibe_stop_refusal_message_missing", summary)
    if not pids_and_starts_unchanged or not after_service_alive or not after_ui_alive or not ready_ok:
        raise base.AttachAssertionError("m5_service_mutated_after_refused_stop", summary)
    return summary


def _pid_lstart(pid: int) -> str:
    if type(pid) is not int or pid <= 0:
        return ""
    res = subprocess.run(
        ["/bin/ps", "-p", str(pid), "-o", "lstart="],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        timeout=10,
        check=False,
    )
    return " ".join(res.stdout.decode("utf-8", errors="replace").split())


def _run_trampoline_cmd(
    vibe_bin: Path,
    args: tuple[str, ...],
    *,
    env: dict[str, str],
    cwd: Path,
    redact_paths: tuple[Path, ...],
) -> dict[str, Any]:
    res = subprocess.run(
        [str(vibe_bin), *args],
        cwd=cwd,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=60,
        check=False,
    )
    return {
        "args": list(args),
        "exit_code": res.returncode,
        "output_tail": matrix.sanitize_cli_output_tail(res.stdout, res.stderr, redact_paths=redact_paths, max_chars=360),
    }


def _run_m5(
    *,
    main_bundle: matrix.VerifiedReleaseBundle,
    case_root: Path,
    uv_cache: Path,
    uv_python: Path,
) -> dict[str, Any]:
    intel_smoke.require(not intel_smoke.occupied())
    home, avibe_home, bin_dir, _la, service_env, desktop_env = base._isolated_envs(
        case_root, uv_cache=uv_cache, uv_python=uv_python
    )
    case_d._seed_disable_auto_update(home)
    vibe_bin = case_d._install_cli_wheel(main_bundle.wheel, case_root, avibe_home, bin_dir, service_env)
    runtime_id = str(main_bundle.manifest["archive_sha256"])
    app_proc: subprocess.Popen[bytes] | None = None
    app_pgid: int | None = None
    app_known: dict[int, str] = {}
    bundled_started = False
    bundled_stopped = False
    try:
        app_proc, app_pgid, app_known = matrix._launch_desktop(main_bundle.binary, desktop_env, case_root)
        bundled_started = True
        intel_smoke.wait_for(
            lambda: intel_smoke.local_json("/ready").get("desktop_runtime_id") == runtime_id
            and intel_smoke.local_json("/health").get("status") == "ok",
            180,
        )
        app_known.update(base.pgid_member_entries(app_pgid))

        before_svc = base.read_pid_file(avibe_home / "runtime/vibe.pid")
        before_ui = base.read_pid_file(avibe_home / "runtime/vibe-ui.pid")
        before_svc_lstart = _pid_lstart(before_svc)
        before_ui_lstart = _pid_lstart(before_ui)

        plain_env = {
            "PATH": f"{bin_dir}:/usr/bin:/bin",
            "HOME": str(home),
            "AVIBE_HOME": str(avibe_home),
            "TMPDIR": str(case_root / "t"),
        }
        agent_env = {
            **plain_env,
            "AVIBE_SESSION_ID": "ses_m5_agent_probe",
            "VIBE_AGENT_SHELL": "1",
        }
        plain_stop = _run_trampoline_cmd(vibe_bin, ("stop",), env=plain_env, cwd=case_root, redact_paths=(home, case_root))
        agent_stop = _run_trampoline_cmd(vibe_bin, ("stop",), env=agent_env, cwd=case_root, redact_paths=(home, case_root))
        time.sleep(1)

        after_svc = base.read_pid_file(avibe_home / "runtime/vibe.pid")
        after_ui = base.read_pid_file(avibe_home / "runtime/vibe-ui.pid")
        after_svc_lstart = _pid_lstart(after_svc)
        after_ui_lstart = _pid_lstart(after_ui)
        after_ready = intel_smoke.local_json("/ready")
        after_svc_alive = base.pid_alive(after_svc)
        after_ui_alive = base.pid_alive(after_ui)

        # Plain-fact observations (not asserted) for `vibe restart` and `vibe start` in managed mode.
        pre_restart_pids = [after_svc, after_ui]
        obs_restart = _run_trampoline_cmd(
            vibe_bin, ("restart",), env=plain_env, cwd=case_root, redact_paths=(home, case_root)
        )
        time.sleep(1)
        post_restart_pids = [
            case_d._safe_read_pid(avibe_home / "runtime/vibe.pid"),
            case_d._safe_read_pid(avibe_home / "runtime/vibe-ui.pid"),
        ]
        obs_restart["pids_before"] = pre_restart_pids
        obs_restart["pids_after"] = post_restart_pids

        obs_start = _run_trampoline_cmd(
            vibe_bin, ("start", "--no-open-browser"), env=plain_env, cwd=case_root, redact_paths=(home, case_root)
        )
        time.sleep(1)
        post_start_pids = [
            case_d._safe_read_pid(avibe_home / "runtime/vibe.pid"),
            case_d._safe_read_pid(avibe_home / "runtime/vibe-ui.pid"),
        ]
        obs_start["pids_before"] = post_restart_pids
        obs_start["pids_after"] = post_start_pids

        details = evaluate_m5_trampoline_stop_refusal(
            expected_runtime_id=runtime_id,
            before_service_pid=before_svc,
            before_ui_pid=before_ui,
            before_service_lstart=before_svc_lstart,
            before_ui_lstart=before_ui_lstart,
            plain_stop=plain_stop,
            agent_stop=agent_stop,
            after_service_pid=after_svc,
            after_ui_pid=after_ui,
            after_service_lstart=after_svc_lstart,
            after_ui_lstart=after_ui_lstart,
            after_service_alive=after_svc_alive,
            after_ui_alive=after_ui_alive,
            after_ready=after_ready,
            observed_restart=obs_restart,
            observed_start=obs_start,
        )
        base.cleanup_app_process_group(app_proc, app_pgid, app_known)
        app_proc = None
        app_pgid = None
        app_known = {}
        intel_smoke.stop_bundled_runtime(home, main_bundle.manifest, desktop_env)
        intel_smoke.wait_for(lambda: not intel_smoke.occupied(), 30)
        bundled_stopped = True
        return {
            "id": "M5",
            "status": "pass",
            "what_a_user_gets": (
                f"`vibe stop` refused on Desktop-managed runtime (plain exit={plain_stop['exit_code']}, "
                f"agent exit={agent_stop['exit_code']}), leaving PIDs/start times unchanged; "
                f"observed restart exit={obs_restart['exit_code']}, start exit={obs_start['exit_code']}."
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


def render_migration_smoke_markdown(tag: str, records: list[dict[str, Any]]) -> str:
    lines = [
        f"## Desktop take-over migration smoke ({tag}, contract {MIGRATION_CONTRACT['source_pr']})",
        "",
        "| Case | Status | What a user gets |",
        "| --- | --- | --- |",
    ]
    for rec in records:
        what = str(rec.get("what_a_user_gets", "")).replace("|", "/").replace("\n", " ")
        lines.append(f"| {rec['id']} | {str(rec['status']).upper()} | {what} |")
    return "\n".join(lines) + "\n"


def run_migration_smoke(
    *,
    evidence: base.Evidence,
    root: Path,
    main_bundle: matrix.VerifiedReleaseBundle,
    real_launch_agents: Path,
    pre_install_real_launch_agents: dict[str, base.FileEntry],
    pre_install_launchctl_labels: tuple[str, ...],
) -> list[dict[str, Any]]:
    uv_cache = root / "ms-uv-cache"
    uv_python = root / "ms-uv-python"
    uv_cache.mkdir(parents=True, exist_ok=True)
    uv_python.mkdir(parents=True, exist_ok=True)

    specs = (
        ("m1_offer_only", "M1", lambda: _run_m1(main_bundle=main_bundle, case_root=root / "ms-m1", uv_cache=uv_cache, uv_python=uv_python, real_launch_agents=real_launch_agents, pre_install_real_launch_agents=pre_install_real_launch_agents, pre_install_launchctl_labels=pre_install_launchctl_labels)),
        ("m2a_journal_rollback", "M2a", lambda: _run_m2a(main_bundle=main_bundle, case_root=root / "ms-m2a", uv_cache=uv_cache, uv_python=uv_python)),
        ("m2b_journal_completed", "M2b", lambda: _run_m2b(main_bundle=main_bundle, case_root=root / "ms-m2b", uv_cache=uv_cache, uv_python=uv_python)),
        ("m3_stopped_home", "M3", lambda: {**matrix._run_case_b(main_bundle=main_bundle, case_root=root / "ms-m3", uv_cache=uv_cache, uv_python=uv_python), "id": "M3"}),
        ("m5_trampoline_stop_refusal", "M5", lambda: _run_m5(main_bundle=main_bundle, case_root=root / "ms-m5", uv_cache=uv_cache, uv_python=uv_python)),
    )
    records: list[dict[str, Any]] = []
    any_failed = False
    for stage_name, case_id, fn in specs:
        started = time.monotonic()
        evidence.data["verdicts"][stage_name] = "fail"
        try:
            rec = fn()
            evidence.data["verdicts"][stage_name] = "pass"
        except Exception as exc:
            any_failed = True
            reason = exc.reason if isinstance(exc, base.AttachAssertionError) else type(exc).__name__
            if not evidence.data.get("failure_reason"):
                evidence.data["failure_reason"] = f"{stage_name}_{reason}"
            rec = {
                "id": case_id,
                "status": "fail",
                "failure_reason": reason,
                "what_a_user_gets": f"Case {case_id} failed ({reason}).",
                "details": exc.details if isinstance(exc, base.AttachAssertionError) else {},
            }
        finally:
            evidence.data["ms"][stage_name] = round((time.monotonic() - started) * 1000)
        records.append(rec)
        try:
            intel_smoke.wait_for(lambda: not intel_smoke.occupied(), 15)
        except TimeoutError:
            pass

    evidence.data["migration_smoke"] = {
        "contract": MIGRATION_CONTRACT["source_pr"],
        "cases": records,
    }
    evidence.data["migration_smoke_markdown"] = render_migration_smoke_markdown(main_bundle.tag, records)
    if any_failed:
        raise base.AttachAssertionError(evidence.data.get("failure_reason") or "migration_smoke_failed")
    return records
