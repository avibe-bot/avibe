"""Unit checks for the Desktop first-open attach workflow and assertion logic."""
from __future__ import annotations

from dataclasses import replace
from email.message import Message
import hashlib
import io
import json
from pathlib import Path
import platform
import re
import signal
import sqlite3
import subprocess
import urllib.error
import urllib.request

import pytest
import yaml

from scripts import ci_manifest_guard
from scripts import smoke_desktop_first_open_attach as attach
from scripts import smoke_published_intel_desktop as intel_smoke

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github/workflows/desktop-first-open-attach.yml"
SHA_PIN_RE = re.compile(r"^[^@\s]+@[0-9a-f]{40}$")

VALID_BOOTSTRAP_LOG = (
    '2026-12-20T03:00:01.000Z runtime.prepare app="3.2.15-rc.4" outcome="installed" ms="1200"\n'
    '2026-12-20T03:00:01.100Z endpoint.fast_path.adopted app="3.2.15-rc.4"\n'
    '2026-12-20T03:00:01.400Z runtime.start.navigation app="3.2.15-rc.4" outcome="success"\n'
)
VALID_CONFIG_HASH = "a" * 64
VALID_READY = {"schema_version": 1, "product": "avibe", "ready": True}
VALID_HEALTH = {"status": "ok"}


def _base_avibe_tree() -> dict[str, attach.FileEntry]:
    return {
        "config": attach.FileEntry(kind="dir", mode=0o755),
        "config/config.json": attach.FileEntry(kind="file", mode=0o600, sha256=VALID_CONFIG_HASH),
        "config/config.json.lock": attach.FileEntry(kind="file", mode=0o600, sha256="1" * 64),
        "logs": attach.FileEntry(kind="dir", mode=0o755),
        "logs/vibe_remote.log": attach.FileEntry(kind="file", mode=0o644, sha256="2" * 64),
        "logs/vibe_ui.log": attach.FileEntry(kind="file", mode=0o644, sha256="3" * 64),
        "runtime": attach.FileEntry(kind="dir", mode=0o755),
        "runtime/service.lock": attach.FileEntry(kind="file", mode=0o600, sha256="4" * 64),
        "runtime/vibe-ui.pid": attach.FileEntry(kind="file", mode=0o644, sha256="5" * 64),
        "runtime/vibe.pid": attach.FileEntry(kind="file", mode=0o644, sha256="6" * 64),
        "state": attach.FileEntry(kind="dir", mode=0o755),
        "state/vibe.sqlite": attach.FileEntry(kind="file", mode=0o644, sha256="7" * 64),
        "state/vibe.sqlite-wal": attach.FileEntry(kind="file", mode=0o644, sha256="8" * 64),
        "state/vibe.sqlite-shm": attach.FileEntry(kind="file", mode=0o644, sha256="9" * 64),
    }


def _base_snapshot() -> attach.AttachSnapshot:
    return attach.AttachSnapshot(
        service_pid=4201,
        ui_pid=4202,
        avibe_tree=_base_avibe_tree(),
        config_sha256=VALID_CONFIG_HASH,
        launch_agents={},
        real_launch_agents={},
        launchctl_labels=("com.apple.Finder",),
    )


def test_workflow_is_dispatch_only_pinned_minimal_and_actionlint_guarded():
    assert "desktop-first-open-attach.yml" in ci_manifest_guard.WORKFLOW_NAMES

    raw = WORKFLOW.read_text(encoding="utf-8")
    wf = yaml.safe_load(raw)
    triggers = wf.get("on", wf.get(True))
    assert set(triggers) == {"workflow_dispatch"}
    inputs = triggers["workflow_dispatch"]["inputs"]
    assert set(inputs) == {
        "release_tag",
        "mode",
        "upgrade_release_tag",
        "long_gap_seconds",
        "post_gap_poll_seconds",
    }
    assert inputs["release_tag"]["required"] is True
    assert inputs["release_tag"]["type"] == "string"
    assert inputs["mode"]["required"] is False
    assert inputs["mode"]["default"] == "auto"
    assert inputs["upgrade_release_tag"]["required"] is False
    assert inputs["upgrade_release_tag"]["default"] == ""
    assert inputs["long_gap_seconds"]["default"] == "90"
    assert inputs["post_gap_poll_seconds"]["default"] == "60"

    assert wf["permissions"] == {"contents": "read"}
    assert "secrets." not in raw
    # Workflow header states the real ephemeral-VM keychain/launchd boundary honestly.
    assert "ephemeral" in raw.lower()
    assert "keychain" in raw.lower()

    assert list(wf["jobs"]) == ["attach", "browser-and-phone"]
    job = wf["jobs"]["attach"]
    assert job["runs-on"] == "macos-26"
    assert job["if"] == "github.repository == 'avibe-bot/avibe' && inputs.mode != 'browser_phone'"
    assert "environment" not in job

    bp_job = wf["jobs"]["browser-and-phone"]
    assert bp_job["runs-on"] == "ubuntu-latest"
    assert bp_job["if"] == "github.repository == 'avibe-bot/avibe' && (inputs.mode == 'rc8_proof' || inputs.mode == 'browser_phone')"
    assert "environment" not in bp_job
    assert bp_job["container"]["image"] == "mcr.microsoft.com/playwright:v1.64.1-noble"
    assert bp_job["defaults"]["run"]["shell"] == "bash"

    intel_wf = yaml.safe_load((ROOT / ".github/workflows/desktop-published-intel-smoke.yml").read_text(encoding="utf-8"))
    pkg_wf = yaml.safe_load((ROOT / ".github/workflows/desktop-package.yml").read_text(encoding="utf-8"))
    allowed_pins = {
        step["uses"].split("@", 1)[0]: step["uses"]
        for src_wf in (intel_wf, pkg_wf)
        for src_job in src_wf["jobs"].values()
        for step in src_job.get("steps", [])
        if "uses" in step
    }
    for checked_job in (job, bp_job):
        for step in checked_job["steps"]:
            if "uses" in step:
                assert SHA_PIN_RE.fullmatch(step["uses"]), step["uses"]
                action = step["uses"].split("@", 1)[0]
                assert step["uses"] == allowed_pins[action], (action, step["uses"], allowed_pins[action])
            run_cmd = step.get("run", "")
            assert "inputs." not in run_cmd, "release_tag must pass through env, not shell interpolation"

    checkout = next(step for step in job["steps"] if step.get("uses", "").startswith("actions/checkout@"))
    assert checkout["with"] == {"ref": "${{ github.sha }}", "persist-credentials": False}
    bp_checkout = next(step for step in bp_job["steps"] if step.get("uses", "").startswith("actions/checkout@"))
    assert bp_checkout["with"] == {"ref": "${{ github.sha }}", "persist-credentials": False}

    run_step = next(step for step in job["steps"] if "smoke_desktop_first_open_attach.py" in step.get("run", ""))
    assert run_step["env"] == {
        "GITHUB_TOKEN": "${{ github.token }}",
        "RELEASE_TAG": "${{ inputs.release_tag }}",
        "ATTACH_MODE": "${{ inputs.mode }}",
        "UPGRADE_RELEASE_TAG": "${{ inputs.upgrade_release_tag }}",
        "LONG_GAP_SECONDS": "${{ inputs.long_gap_seconds }}",
        "POST_GAP_POLL_SECONDS": "${{ inputs.post_gap_poll_seconds }}",
    }

    upload = next(step for step in job["steps"] if step.get("uses", "").startswith("actions/upload-artifact@"))
    assert upload["if"] == "always()"
    assert upload["with"]["path"] == "${{ runner.temp }}/desktop-first-open-attach.json"
    assert upload["with"]["if-no-files-found"] == "error"

    bp_run = next(step for step in bp_job["steps"] if "run_desktop_browser_phone_check.py" in step.get("run", ""))
    assert bp_run["env"] == {
        "GITHUB_TOKEN": "${{ github.token }}",
        "RELEASE_TAG": "${{ inputs.release_tag }}",
    }
    bp_upload = next(step for step in bp_job["steps"] if step.get("uses", "").startswith("actions/upload-artifact@"))
    assert bp_upload["if"] == "always()"
    assert bp_upload["with"]["path"] == "${{ runner.temp }}/desktop-browser-phone.json"
    assert bp_upload["with"]["if-no-files-found"] == "error"


@pytest.mark.parametrize(
    ("tag", "expected"),
    [
        ("gh-v3.2.15rc4", ("3.2.15-rc.4", "3.2.15rc4")),
        ("v3.2.15", ("3.2.15", "3.2.15")),
    ],
)
def test_validate_release_tag_accepts_canonical_rc_and_stable(tag: str, expected: tuple[str, str]):
    assert attach.validate_release_tag(tag, "workflow_dispatch") == expected


@pytest.mark.parametrize(
    ("tag", "event"),
    [
        ("3.2.15", "workflow_dispatch"),
        ("v03.2.15", "workflow_dispatch"),
        ("v3.2.15rc1", "workflow_dispatch"),
        ("gh-v3.2.15", "workflow_dispatch"),
        ("gh-v3.2.15rc4\n", "workflow_dispatch"),
        ("gh-v3.2.15rc4/../x", "workflow_dispatch"),
        ("gh-v3.2.15rc4", "pull_request"),
        ("v3.2.15", "push"),
    ],
)
def test_validate_release_tag_rejects_invalid_tags_or_events(tag: str, event: str):
    with pytest.raises(ValueError):
        attach.validate_release_tag(tag, event)


def test_verified_wheel_checks_published_sha256_and_fails_closed(monkeypatch, tmp_path: Path):
    payload = b"wheel-bytes-for-test"
    good_digest = hashlib.sha256(payload).hexdigest()
    release_doc = {
        "tag_name": "gh-v3.2.15rc4",
        "draft": False,
        "assets": [
            {
                "name": "avibe_os-3.2.15rc4-py3-none-any.whl",
                "digest": f"sha256:{good_digest}",
                "size": len(payload),
            }
        ],
    }

    monkeypatch.setattr(attach, "github_api_json", lambda _path, _root: release_doc)
    monkeypatch.setattr(intel_smoke, "download", lambda _url, dest, _limit: dest.write_bytes(payload))

    wheel = attach.verified_wheel("gh-v3.2.15rc4", "3.2.15rc4", tmp_path)
    assert wheel.name == "avibe_os-3.2.15rc4-py3-none-any.whl"
    assert wheel.read_bytes() == payload

    # Corrupted download bytes of the exact same length must fail closed on SHA-256.
    bad_dir = tmp_path / "bad"
    bad_dir.mkdir()
    monkeypatch.setattr(intel_smoke, "download", lambda _url, dest, _limit: dest.write_bytes(b"tampered-bytes-12345"))
    with pytest.raises(ValueError):
        attach.verified_wheel("gh-v3.2.15rc4", "3.2.15rc4", bad_dir)

    # Size mismatch must fail closed too.
    bad_size_dir = tmp_path / "bad-size"
    bad_size_dir.mkdir()
    monkeypatch.setattr(intel_smoke, "download", lambda _url, dest, _limit: dest.write_bytes(b"short"))
    with pytest.raises(ValueError):
        attach.verified_wheel("gh-v3.2.15rc4", "3.2.15rc4", bad_size_dir)

    # Missing wheel asset raises MissingAsset.
    monkeypatch.setattr(attach, "github_api_json", lambda _path, _root: {**release_doc, "assets": []})
    with pytest.raises(intel_smoke.MissingAsset):
        attach.verified_wheel("gh-v3.2.15rc4", "3.2.15rc4", tmp_path)

    # Missing or malformed published digest fails closed.
    bad_digest_doc = {
        **release_doc,
        "assets": [{"name": "avibe_os-3.2.15rc4-py3-none-any.whl", "digest": "md5:1234", "size": len(payload)}],
    }
    monkeypatch.setattr(attach, "github_api_json", lambda _path, _root: bad_digest_doc)
    with pytest.raises(ValueError):
        attach.verified_wheel("gh-v3.2.15rc4", "3.2.15rc4", tmp_path)

    # Draft release fails closed.
    monkeypatch.setattr(attach, "github_api_json", lambda _path, _root: {**release_doc, "draft": True})
    with pytest.raises(ValueError):
        attach.verified_wheel("gh-v3.2.15rc4", "3.2.15rc4", tmp_path)


def test_bootstrap_log_parser_requires_ordered_real_records():
    ok, events = attach.bootstrap_attach_complete(VALID_BOOTSTRAP_LOG)
    assert ok is True
    assert events == ["runtime.prepare", "endpoint.fast_path.adopted", "runtime.start.navigation"]

    forged = (
        '2026-12-20T03:00:01.000Z endpoint.query app="3.2.15-rc.4" '
        'stderr="endpoint.fast_path.adopted runtime.start.navigation outcome=\\"success\\""\n'
    )
    assert attach.bootstrap_attach_complete(forged)[0] is False

    reversed_order = (
        '2026-12-20T03:00:01.100Z runtime.start.navigation app="3.2.15-rc.4" outcome="success"\n'
        '2026-12-20T03:00:01.400Z endpoint.fast_path.adopted app="3.2.15-rc.4"\n'
    )
    assert attach.bootstrap_attach_complete(reversed_order)[0] is False

    failed_nav = (
        '2026-12-20T03:00:01.100Z endpoint.fast_path.adopted app="3.2.15-rc.4"\n'
        '2026-12-20T03:00:01.400Z runtime.start.navigation app="3.2.15-rc.4" outcome="error"\n'
    )
    assert attach.bootstrap_attach_complete(failed_nav)[0] is False


def test_parse_launchctl_labels_compares_all_domain_labels_excluding_exact_transient_desktop_app():
    sample = (
        "gui/501 = {\n"
        "\tservices = {\n"
        "\t\t   977      - \tcom.apple.Finder\n"
        "\t\t  4205      - \tapplication.bot.avibe.desktop.123456.789012\n"
        "\t\t     0      - \tapplication.bot.avibe.desktop.evil\n"
        "\t\t     0      - \tbot.avibe.autostart\n"
        "\t\t     0      - \tcom.example.helper\n"
        "\t}\n"
        "\tdisabled services = {\n"
        '\t\t"com.example.disabled" => enabled\n'
        "\t}\n"
        "}\n"
    )
    assert attach.parse_launchctl_labels(sample) == (
        "application.bot.avibe.desktop.evil",
        "bot.avibe.autostart",
        "com.apple.Finder",
        "com.example.helper",
    )


def test_assert_attach_invariants_passes_on_matching_snapshots_and_allowlisted_log_growth():
    before = _base_snapshot()
    after_tree = dict(before.avibe_tree)
    # Allowlisted log/lock/-shm content updates with unchanged kind and mode must pass.
    after_tree["logs/vibe_ui.log"] = replace(after_tree["logs/vibe_ui.log"], sha256="f" * 64)
    after_tree["runtime/service.lock"] = replace(after_tree["runtime/service.lock"], sha256="e" * 64)
    after_tree["state/vibe.sqlite-shm"] = replace(after_tree["state/vibe.sqlite-shm"], sha256="d" * 64)
    after = replace(before, avibe_tree=after_tree)

    summary = attach.assert_attach_invariants(
        before,
        after,
        VALID_READY,
        VALID_HEALTH,
        VALID_BOOTSTRAP_LOG,
        service_alive=True,
        ui_alive=True,
    )
    assert summary["service_pid_unchanged"] is True
    assert summary["ui_pid_unchanged"] is True
    assert summary["config_sha256_unchanged"] is True
    assert summary["ready_unmanaged"] is True
    assert summary["added_avibe_files"] == []
    assert summary["removed_avibe_files"] == []
    assert summary["modified_avibe_entries"] == []
    assert summary["added_launch_agents"] == []
    assert summary["added_launchctl_labels"] == []


@pytest.mark.parametrize(
    ("mutation", "expected_reason"),
    [
        ("service_pid_changed", "service_pid_changed"),
        ("ui_pid_changed", "ui_pid_changed"),
        ("service_dead", "service_not_alive"),
        ("ui_dead", "ui_not_alive"),
        ("avibe_file_appeared", "avibe_files_changed"),
        ("desktop_file_under_config", "avibe_files_changed"),
        ("new_top_level_dir", "avibe_files_changed"),
        ("file_inside_bots", "avibe_files_changed"),
        ("non_pyc_inside_pycache", "avibe_files_changed"),
        ("file_named_pycache", "avibe_files_changed"),
        ("dir_named_pyc", "avibe_files_changed"),
        ("nested_file_under_ui_assets", "avibe_files_changed"),
        ("bad_manifest_under_ui_assets_builds", "avibe_files_changed"),
        ("arbitrary_tunnel_quality_suffix", "avibe_files_changed"),
        ("symlink_under_ui_assets", "avibe_files_changed"),
        ("avibe_file_removed", "avibe_files_changed"),
        ("sqlite_modified_in_place", "avibe_entries_modified"),
        ("mode_changed_on_sqlite", "avibe_entries_modified"),
        ("mode_changed_on_allowlisted_log", "avibe_entries_modified"),
        ("mode_changed_on_update_state", "avibe_entries_modified"),
        ("swapped_symlink_on_sqlite", "avibe_entries_modified"),
        ("swapped_symlink_on_allowlisted_log", "avibe_entries_modified"),
        ("swapped_symlink_on_wal", "avibe_entries_modified"),
        ("config_hash_changed", "config_sha256_changed"),
        ("launch_agent_appeared", "launch_agents_changed"),
        ("real_launch_agent_appeared", "launch_agents_changed"),
        ("launchctl_label_appeared", "launchctl_labels_changed"),
        ("foreign_launchctl_label_appeared", "launchctl_labels_changed"),
        ("ready_has_desktop_runtime_id", "ready_has_desktop_runtime_id"),
        ("ready_has_desktop_ui_runtime_id", "ready_has_desktop_runtime_id"),
        ("ready_false", "ready_not_ready"),
        ("health_bad", "health_not_ok"),
        ("missing_fast_path_event", "bootstrap_events_missing"),
        ("missing_navigation_event", "bootstrap_events_missing"),
    ],
)
def test_assert_attach_invariants_negative_cases_fail(mutation: str, expected_reason: str):
    before = _base_snapshot()
    after_tree = dict(before.avibe_tree)
    after = replace(before, avibe_tree=after_tree)
    ready = dict(VALID_READY)
    health = dict(VALID_HEALTH)
    log_text = VALID_BOOTSTRAP_LOG
    service_alive = True
    ui_alive = True

    if mutation == "service_pid_changed":
        after = replace(after, service_pid=before.service_pid + 10)
    elif mutation == "ui_pid_changed":
        after = replace(after, ui_pid=before.ui_pid + 10)
    elif mutation == "service_dead":
        service_alive = False
    elif mutation == "ui_dead":
        ui_alive = False
    elif mutation == "avibe_file_appeared":
        after_tree["state/unexpected.json"] = attach.FileEntry(kind="file", mode=0o644, sha256="b" * 64)
    elif mutation == "desktop_file_under_config":
        after_tree["config/desktop.json"] = attach.FileEntry(kind="file", mode=0o600, sha256="b" * 64)
    elif mutation == "new_top_level_dir":
        after_tree["desktop-state"] = attach.FileEntry(kind="dir", mode=0o755)
        after_tree["desktop-state/marker.json"] = attach.FileEntry(kind="file", mode=0o644, sha256="b" * 64)
    elif mutation == "file_inside_bots":
        after_tree["bots/main/injected.txt"] = attach.FileEntry(kind="file", mode=0o644, sha256="b" * 64)
    elif mutation == "non_pyc_inside_pycache":
        after_tree["runtime/install-generations/gen1/lib/__pycache__/evil.py"] = attach.FileEntry(
            kind="file", mode=0o644, sha256="b" * 64
        )
    elif mutation == "file_named_pycache":
        after_tree["runtime/install-generations/gen1/lib/__pycache__"] = attach.FileEntry(
            kind="file", mode=0o644, sha256="b" * 64
        )
    elif mutation == "dir_named_pyc":
        after_tree["runtime/install-generations/gen1/lib/__pycache__/evil.cpython-315.pyc"] = attach.FileEntry(
            kind="dir", mode=0o755
        )
    elif mutation == "nested_file_under_ui_assets":
        after_tree["runtime/ui-assets/files/nested/evil.js"] = attach.FileEntry(
            kind="file", mode=0o644, sha256="b" * 64
        )
    elif mutation == "bad_manifest_under_ui_assets_builds":
        after_tree["runtime/ui-assets/builds/not-a-hex-id.json"] = attach.FileEntry(
            kind="file", mode=0o644, sha256="b" * 64
        )
    elif mutation == "arbitrary_tunnel_quality_suffix":
        after_tree["runtime/remote-access-tunnel-quality-evil.json"] = attach.FileEntry(
            kind="file", mode=0o644, sha256="b" * 64
        )
    elif mutation == "symlink_under_ui_assets":
        after_tree["runtime/ui-assets/files/evil.js"] = attach.FileEntry(
            kind="symlink", mode=0o777, link_target="/etc/passwd"
        )
    elif mutation == "avibe_file_removed":
        del after_tree["state/vibe.sqlite"]
    elif mutation == "sqlite_modified_in_place":
        after_tree["state/vibe.sqlite"] = replace(after_tree["state/vibe.sqlite"], sha256="b" * 64)
    elif mutation == "mode_changed_on_sqlite":
        after_tree["state/vibe.sqlite"] = replace(after_tree["state/vibe.sqlite"], mode=0o600)
    elif mutation == "mode_changed_on_allowlisted_log":
        after_tree["logs/vibe_ui.log"] = replace(after_tree["logs/vibe_ui.log"], mode=0o600)
    elif mutation == "mode_changed_on_update_state":
        before.avibe_tree["state/update_state.json"] = attach.FileEntry(kind="file", mode=0o644, sha256="1" * 64)
        after_tree["state/update_state.json"] = attach.FileEntry(kind="file", mode=0o600, sha256="1" * 64)
    elif mutation == "swapped_symlink_on_sqlite":
        after_tree["state/vibe.sqlite"] = attach.FileEntry(kind="symlink", mode=0o777, link_target="/tmp/other.db")
    elif mutation == "swapped_symlink_on_allowlisted_log":
        after_tree["logs/vibe_ui.log"] = attach.FileEntry(kind="symlink", mode=0o777, link_target="/tmp/other.log")
    elif mutation == "swapped_symlink_on_wal":
        after_tree["state/vibe.sqlite-wal"] = attach.FileEntry(kind="symlink", mode=0o777, link_target="/tmp/other.wal")
    elif mutation == "config_hash_changed":
        after = replace(after, config_sha256="b" * 64)
    elif mutation == "launch_agent_appeared":
        after = replace(
            after,
            launch_agents={"bot.avibe.autostart.plist": attach.FileEntry(kind="file", mode=0o644, sha256="c" * 64)},
        )
    elif mutation == "real_launch_agent_appeared":
        after = replace(
            after,
            real_launch_agents={"bot.avibe.autostart.plist": attach.FileEntry(kind="file", mode=0o644, sha256="c" * 64)},
        )
    elif mutation == "launchctl_label_appeared":
        after = replace(after, launchctl_labels=(*before.launchctl_labels, "bot.avibe.autostart"))
    elif mutation == "foreign_launchctl_label_appeared":
        after = replace(after, launchctl_labels=(*before.launchctl_labels, "com.example.helper"))
    elif mutation == "ready_has_desktop_runtime_id":
        ready["desktop_runtime_id"] = "c" * 64
    elif mutation == "ready_has_desktop_ui_runtime_id":
        ready["desktop_ui_runtime_id"] = "d" * 64
    elif mutation == "ready_false":
        ready["ready"] = False
    elif mutation == "health_bad":
        health = {}
    elif mutation == "missing_fast_path_event":
        log_text = '2026-12-20T03:00:01.400Z runtime.start.navigation app="3.2.15-rc.4" outcome="success"\n'
    elif mutation == "missing_navigation_event":
        log_text = '2026-12-20T03:00:01.100Z endpoint.fast_path.adopted app="3.2.15-rc.4"\n'

    with pytest.raises(attach.AttachAssertionError) as exc_info:
        attach.assert_attach_invariants(
            before,
            after,
            ready,
            health,
            log_text,
            service_alive=service_alive,
            ui_alive=ui_alive,
        )
    assert exc_info.value.reason == expected_reason
    if mutation == "avibe_file_appeared":
        assert exc_info.value.details["added_avibe_files"] == ["state/unexpected.json"]
    if mutation == "desktop_file_under_config":
        assert exc_info.value.details["added_avibe_files"] == ["config/desktop.json"]
    if mutation == "new_top_level_dir":
        assert exc_info.value.details["added_avibe_files"] == ["desktop-state", "desktop-state/marker.json"]
    if mutation in {"sqlite_modified_in_place", "mode_changed_on_sqlite", "swapped_symlink_on_sqlite"}:
        assert exc_info.value.details["modified_avibe_entries"] == ["state/vibe.sqlite"]
    if mutation in {"mode_changed_on_allowlisted_log", "swapped_symlink_on_allowlisted_log"}:
        assert exc_info.value.details["modified_avibe_entries"] == ["logs/vibe_ui.log"]
    if mutation in {"launch_agent_appeared", "real_launch_agent_appeared"}:
        assert exc_info.value.details["added_launch_agents"] == ["bot.avibe.autostart.plist"]
    if mutation == "launchctl_label_appeared":
        assert exc_info.value.details["added_launchctl_labels"] == ["bot.avibe.autostart"]
    if mutation == "foreign_launchctl_label_appeared":
        assert exc_info.value.details["added_launchctl_labels"] == ["com.example.helper"]


def test_control_phase_and_ambient_classification_accepts_run_50582995104_ambient_writes():
    before_tree = _base_avibe_tree()
    before_tree["config/.config.json.lock"] = attach.FileEntry(kind="file", mode=0o600, sha256="1" * 64)
    before_tree["runtime/model-hub/engine/lifecycle-status.json"] = attach.FileEntry(kind="file", mode=0o644, sha256="2" * 64)
    before_tree["state/update_state.json"] = attach.FileEntry(kind="file", mode=0o644, sha256="3" * 64)
    before = replace(_base_snapshot(), avibe_tree=before_tree)

    # Control phase (GET / + read-only probes without Desktop) materializes UI assets and bots/main.
    control_tree = dict(before_tree)
    control_tree["runtime/ui-assets"] = attach.FileEntry(kind="dir", mode=0o755)
    control_tree["runtime/ui-assets/files"] = attach.FileEntry(kind="dir", mode=0o755)
    control_tree["runtime/ui-assets/files/ChatPage-DI0DTloq.js"] = attach.FileEntry(kind="file", mode=0o644, sha256="c" * 64)
    control_tree["bots"] = attach.FileEntry(kind="dir", mode=0o755)
    control_tree["bots/main"] = attach.FileEntry(kind="dir", mode=0o755)
    control_after = replace(before, avibe_tree=control_tree)

    # Desktop phase sees the control-explained paths plus ambient pyc/telemetry/WAL/status updates.
    after_tree = dict(control_tree)
    after_tree[
        "runtime/install-generations/1797742407-1450-8743/uv/tools/avibe-os/lib/python3.15/site-packages/vibe/__pycache__/event_websocket.cpython-315.pyc"
    ] = attach.FileEntry(kind="file", mode=0o644, sha256="d" * 64)
    after_tree["runtime/remote-access-tunnel-quality.json"] = attach.FileEntry(kind="file", mode=0o644, sha256="e" * 64)
    after_tree["runtime/remote-access-tunnel-quality-history.json"] = attach.FileEntry(kind="file", mode=0o644, sha256="f" * 64)
    after_tree["config/.config.json.lock"] = replace(after_tree["config/.config.json.lock"], sha256="a" * 64)
    after_tree["runtime/model-hub/engine/lifecycle-status.json"] = replace(
        after_tree["runtime/model-hub/engine/lifecycle-status.json"], sha256="b" * 64
    )
    after_tree["state/update_state.json"] = replace(after_tree["state/update_state.json"], sha256="c" * 64)
    after_tree["state/vibe.sqlite-wal"] = replace(after_tree["state/vibe.sqlite-wal"], sha256="d" * 64)
    after = replace(before, avibe_tree=after_tree)

    summary = attach.assert_attach_invariants(
        before, after, VALID_READY, VALID_HEALTH, VALID_BOOTSTRAP_LOG, control_after=control_after
    )
    cls = summary["diff_classification"]
    assert cls["control_explained_counts"] == {"added": 5, "removed": 0, "modified": 0}
    assert cls["ambient_allowlisted_counts"] == {"added": 3, "modified": 4}
    assert cls["unexplained_added"] == []
    assert cls["unexplained_removed"] == []
    assert cls["unexplained_modified"] == []

    md = attach.render_diff_summary_markdown({"tag": "gh-v3.2.15rc4", "diff_summary": summary})
    assert "Control-explained" in md
    assert "Service ambient allowlisted" in md
    assert "| Unexplained (strict fail) | 0 | 0 | 0 | none |" in md

    # Any unexplained Desktop-like file written alongside ambient paths still fails closed.
    bad_tree = dict(after_tree)
    bad_tree["config/desktop-prefs.json"] = attach.FileEntry(kind="file", mode=0o600, sha256="9" * 64)
    with pytest.raises(attach.AttachAssertionError) as exc_info:
        attach.assert_attach_invariants(
            before, replace(after, avibe_tree=bad_tree), VALID_READY, VALID_HEALTH, VALID_BOOTSTRAP_LOG,
            control_after=control_after,
        )
    assert exc_info.value.reason == "avibe_files_changed"
    assert exc_info.value.details["diff_classification"]["unexplained_added"] == ["config/desktop-prefs.json"]


    # Changing mode on a file created during control (even an ambient path) must fail closed.
    control_with_tq = dict(control_tree)
    control_with_tq["runtime/remote-access-tunnel-quality.json"] = attach.FileEntry(kind="file", mode=0o644, sha256="e" * 64)
    chmod_after_tree = dict(after_tree)
    chmod_after_tree["runtime/remote-access-tunnel-quality.json"] = attach.FileEntry(kind="file", mode=0o777, sha256="e" * 64)
    with pytest.raises(attach.AttachAssertionError) as chmod_exc:
        attach.assert_attach_invariants(
            before, replace(after, avibe_tree=chmod_after_tree), VALID_READY, VALID_HEALTH, VALID_BOOTSTRAP_LOG,
            control_after=replace(before, avibe_tree=control_with_tq),
        )
    assert chmod_exc.value.reason == "avibe_entries_modified"
    assert chmod_exc.value.details["diff_classification"]["unexplained_modified"] == [
        "runtime/remote-access-tunnel-quality.json"
    ]


    # Negative: Desktop deleting a path materialized during the control phase
    # (absent from both before and after) must fail closed as an unexplained removal.
    deleted_after_tree = dict(after_tree)
    del deleted_after_tree["runtime/ui-assets/files/ChatPage-DI0DTloq.js"]
    with pytest.raises(attach.AttachAssertionError) as del_exc:
        attach.assert_attach_invariants(
            before, replace(after, avibe_tree=deleted_after_tree), VALID_READY, VALID_HEALTH, VALID_BOOTSTRAP_LOG,
            control_after=control_after,
        )
    assert del_exc.value.reason == "avibe_files_changed"
    assert del_exc.value.details["diff_classification"]["unexplained_removed"] == [
        "runtime/ui-assets/files/ChatPage-DI0DTloq.js"
    ]

    # Negative: a non-allowlisted file (e.g. state/vibe.sqlite) changing A -> B
    # during control and then B -> C during Desktop must NOT be attributed to control.
    control_db_b = dict(control_tree)
    control_db_b["state/vibe.sqlite"] = replace(before_tree["state/vibe.sqlite"], sha256="1" * 64)
    after_db_c = dict(after_tree)
    after_db_c["state/vibe.sqlite"] = replace(before_tree["state/vibe.sqlite"], sha256="2" * 64)
    with pytest.raises(attach.AttachAssertionError) as db_exc:
        attach.assert_attach_invariants(
            before, replace(after, avibe_tree=after_db_c), VALID_READY, VALID_HEALTH, VALID_BOOTSTRAP_LOG,
            control_after=replace(before, avibe_tree=control_db_b),
        )
    assert db_exc.value.reason == "avibe_entries_modified"
    assert db_exc.value.details["diff_classification"]["unexplained_modified"] == ["state/vibe.sqlite"]

    # Positive: if state/vibe.sqlite changed A -> B in control and stayed B during Desktop, it is control-explained.
    after_db_b = dict(after_tree)
    after_db_b["state/vibe.sqlite"] = replace(before_tree["state/vibe.sqlite"], sha256="1" * 64)
    ok_db_b = attach.assert_attach_invariants(
        before, replace(after, avibe_tree=after_db_b), VALID_READY, VALID_HEALTH, VALID_BOOTSTRAP_LOG,
        control_after=replace(before, avibe_tree=control_db_b),
    )
    assert ok_db_b["diff_classification"]["unexplained_modified"] == []


    # [P1-1] Negative: a non-allowlisted path present before, deleted during control,
    # and recreated identically after Desktop (regular file OR symlink) must fail closed.
    before_with_extra = replace(
        before,
        avibe_tree={
            **before_tree,
            "state/marker.dat": attach.FileEntry(kind="file", mode=0o644, sha256="5" * 64),
            "state/link.dat": attach.FileEntry(kind="symlink", mode=0o777, link_target="/tmp/a"),
        },
    )
    after_restored_file = replace(
        after,
        avibe_tree={**after_tree, "state/marker.dat": attach.FileEntry(kind="file", mode=0o644, sha256="5" * 64)},
    )
    with pytest.raises(attach.AttachAssertionError) as restored_exc:
        attach.assert_attach_invariants(
            before_with_extra, after_restored_file, VALID_READY, VALID_HEALTH, VALID_BOOTSTRAP_LOG,
            control_after=control_after,
        )
    assert restored_exc.value.reason == "avibe_files_changed"
    assert restored_exc.value.details["diff_classification"]["unexplained_added"] == ["state/marker.dat"]

    after_restored_link = replace(
        after,
        avibe_tree={**after_tree, "state/link.dat": attach.FileEntry(kind="symlink", mode=0o777, link_target="/tmp/a")},
    )
    with pytest.raises(attach.AttachAssertionError) as restored_link_exc:
        attach.assert_attach_invariants(
            before_with_extra, after_restored_link, VALID_READY, VALID_HEALTH, VALID_BOOTSTRAP_LOG,
            control_after=control_after,
        )
    assert restored_link_exc.value.reason == "avibe_files_changed"
    assert restored_link_exc.value.details["diff_classification"]["unexplained_added"] == ["state/link.dat"]

    # [P1-2] Negative: rewriting a creation-only control entry (ui-assets file) after control fails closed.
    rewritten_asset_tree = dict(after_tree)
    rewritten_asset_tree["runtime/ui-assets/files/ChatPage-DI0DTloq.js"] = attach.FileEntry(
        kind="file", mode=0o644, sha256="0" * 64
    )
    with pytest.raises(attach.AttachAssertionError) as rewrite_exc:
        attach.assert_attach_invariants(
            before, replace(after, avibe_tree=rewritten_asset_tree), VALID_READY, VALID_HEALTH, VALID_BOOTSTRAP_LOG,
            control_after=control_after,
        )
    assert rewrite_exc.value.reason == "avibe_entries_modified"
    assert rewrite_exc.value.details["diff_classification"]["unexplained_modified"] == [
        "runtime/ui-assets/files/ChatPage-DI0DTloq.js"
    ]

    # [P1-2] Positive: a content-allowlisted file created in control and updated after control
    # is counted in ambient_modified, NEVER as an exact control_explained match.
    control_with_tq2 = dict(control_tree)
    control_with_tq2["runtime/remote-access-tunnel-quality.json"] = attach.FileEntry(
        kind="file", mode=0o644, sha256="1" * 64
    )
    after_with_tq2 = dict(after_tree)
    after_with_tq2["runtime/remote-access-tunnel-quality.json"] = attach.FileEntry(
        kind="file", mode=0o644, sha256="2" * 64
    )
    tq_summary = attach.assert_attach_invariants(
        before, replace(after, avibe_tree=after_with_tq2), VALID_READY, VALID_HEALTH, VALID_BOOTSTRAP_LOG,
        control_after=replace(before, avibe_tree=control_with_tq2),
    )
    assert tq_summary["diff_classification"]["control_explained_counts"]["added"] == 5
    assert "runtime/remote-access-tunnel-quality.json" not in tq_summary["diff_classification"]["control_explained_sample"]
    assert "runtime/remote-access-tunnel-quality.json" in tq_summary["diff_classification"]["ambient_allowlisted_sample"]

    # [P3-6] Markdown reports raw unexplained counts even when > 50 paths fail (sample capped at 50).
    many_bad_tree = dict(after_tree)
    for idx in range(60):
        many_bad_tree[f"state/extra-{idx:02d}.json"] = attach.FileEntry(kind="file", mode=0o644, sha256="9" * 64)
    with pytest.raises(attach.AttachAssertionError) as many_exc:
        attach.assert_attach_invariants(
            before, replace(after, avibe_tree=many_bad_tree), VALID_READY, VALID_HEALTH, VALID_BOOTSTRAP_LOG,
            control_after=control_after,
        )
    assert many_exc.value.details["diff_classification"]["unexplained_counts"]["added"] == 60
    assert len(many_exc.value.details["diff_classification"]["unexplained_added"]) == 50
    many_md = attach.render_diff_summary_markdown({"tag": "gh-v3.2.15rc4", "diff_summary": many_exc.value.details})
    assert "| Unexplained (strict fail) | 60 | 0 | 0 |" in many_md


def test_run_control_probes_fetches_root_and_essential_apis_and_fails_closed(monkeypatch, capsys):
    fetched: list[tuple[str, float]] = []
    valid_root = (200, "text/html; charset=utf-8", b'<!doctype html><html><head><title>Avibe</title></head><body><div id="root"></div></body></html>')
    valid_ready = (200, "application/json", b'{"schema_version":1,"product":"avibe","ready":true}')
    valid_health = (200, "application/json", b'{"status":"ok"}')

    def fake_get(path: str, *, timeout: float = 5.0):
        fetched.append((path, timeout))
        if path == "/":
            return valid_root
        if path == "/ready":
            return valid_ready
        if path == "/health":
            return valid_health
        return 200, "application/json", b"{}"

    monkeypatch.setattr(attach, "local_http_get", fake_get)
    monkeypatch.setattr(intel_smoke, "local_json", lambda p: VALID_READY if p == "/ready" else VALID_HEALTH)
    statuses = attach.run_control_probes(duration_seconds=0.0, retry_delay_seconds=0.0)
    assert statuses["/"]["status"] == 200
    assert statuses["/"]["retried"] is False
    assert isinstance(statuses["/"]["ms"], int)
    assert statuses["/ready"]["status"] == 200
    assert statuses["/health"]["status"] == 200
    assert fetched[0] == ("/", 30.0)
    assert all(timeout == 30.0 for _, timeout in fetched)
    assert set(attach.CONTROL_HTTP_PATHS) == set(statuses)
    out = capsys.readouterr().out
    assert "CONTROL_PROBE path=/api/bots status=200" in out

    # Single transport failure (0) on /api/bots retried ONCE after delay and succeeding passes with retried=True.
    bots_attempts = [0]

    def flaky_bots(path: str, *, timeout: float = 5.0):
        if path == "/api/bots":
            bots_attempts[0] += 1
            if bots_attempts[0] == 1:
                return 0, "", b""
        return fake_get(path, timeout=timeout)

    monkeypatch.setattr(attach, "local_http_get", flaky_bots)
    retried_statuses = attach.run_control_probes(duration_seconds=0.0, retry_delay_seconds=0.0)
    assert bots_attempts[0] == 2
    assert retried_statuses["/api/bots"]["status"] == 200
    assert retried_statuses["/api/bots"]["retried"] is True

    # Arbitrary non-Avibe HTML on `/` must fail closed.
    monkeypatch.setattr(
        attach,
        "local_http_get",
        lambda p, *, timeout=5.0: (200, "text/html", b"<html>hello</html>") if p == "/" else fake_get(p, timeout=timeout),
    )
    with pytest.raises(attach.AttachAssertionError) as root_exc:
        attach.run_control_probes(duration_seconds=0.0, retry_delay_seconds=0.0)
    assert root_exc.value.reason == "control_root_invalid"

    # Good `/` with failed `/ready` (503) must fail closed immediately without retry.
    monkeypatch.setattr(
        attach,
        "local_http_get",
        lambda p, *, timeout=5.0: (503, "application/json", b'{"ready":false}') if p == "/ready" else fake_get(p, timeout=timeout),
    )
    with pytest.raises(attach.AttachAssertionError) as ready_exc:
        attach.run_control_probes(duration_seconds=0.0, retry_delay_seconds=0.0)
    assert ready_exc.value.reason == "control_ready_invalid"
    assert ready_exc.value.details["probe_statuses"]["/"]["status"] == 200
    assert ready_exc.value.details["probe_statuses"]["/ready"]["status"] == 503
    assert ready_exc.value.details["probe_statuses"]["/ready"]["retried"] is False

    # Good `/` with failed `/health` (500) must fail closed without retry.
    monkeypatch.setattr(
        attach,
        "local_http_get",
        lambda p, *, timeout=5.0: (500, "application/json", b"{}") if p == "/health" else fake_get(p, timeout=timeout),
    )
    with pytest.raises(attach.AttachAssertionError) as health_exc:
        attach.run_control_probes(duration_seconds=0.0, retry_delay_seconds=0.0)
    assert health_exc.value.reason == "control_health_invalid"
    assert health_exc.value.details["probe_statuses"]["/health"]["retried"] is False

    # 5xx on `/api/bots` fails closed immediately without retry.
    api_5xx_calls = [0]

    def api_5xx(path: str, *, timeout: float = 5.0):
        if path == "/api/bots":
            api_5xx_calls[0] += 1
            return 502, "application/json", b"{}"
        return fake_get(path, timeout=timeout)

    monkeypatch.setattr(attach, "local_http_get", api_5xx)
    with pytest.raises(attach.AttachAssertionError) as api_5xx_exc:
        attach.run_control_probes(duration_seconds=0.0, retry_delay_seconds=0.0)
    assert api_5xx_exc.value.reason == "control_api_probe_failed"
    assert api_5xx_calls[0] == 1
    assert api_5xx_exc.value.details["probe_statuses"]["/api/bots"]["status"] == 502
    assert api_5xx_exc.value.details["probe_statuses"]["/api/bots"]["retried"] is False

    # Two consecutive transport failures (0) on `/api/bots` must fail closed and record status=0, retried=True.
    api_0_calls = [0]

    def api_0(path: str, *, timeout: float = 5.0):
        if path == "/api/bots":
            api_0_calls[0] += 1
            return 0, "", b""
        return fake_get(path, timeout=timeout)

    monkeypatch.setattr(attach, "local_http_get", api_0)
    with pytest.raises(attach.AttachAssertionError) as api_exc:
        attach.run_control_probes(duration_seconds=0.0, retry_delay_seconds=0.0)
    assert api_exc.value.reason == "control_api_probe_failed"
    assert api_0_calls[0] == 2
    assert api_exc.value.details["probe_statuses"]["/api/bots"]["status"] == 0
    assert api_exc.value.details["probe_statuses"]["/api/bots"]["retried"] is True


def test_sqlite_wal_logical_state_and_protected_update_state_invariants(tmp_path: Path):
    avibe_home = tmp_path / ".avibe"
    launch_agents = tmp_path / "LaunchAgents"
    (avibe_home / "runtime").mkdir(parents=True)
    (avibe_home / "config").mkdir(parents=True)
    (avibe_home / "state").mkdir(parents=True)
    launch_agents.mkdir(parents=True)

    (avibe_home / "runtime" / "vibe.pid").write_text("1001\n", encoding="utf-8")
    (avibe_home / "runtime" / "vibe-ui.pid").write_text("1002\n", encoding="utf-8")
    (avibe_home / "config" / "config.json").write_text('{"ui": {"setup_port": 5123}}\n', encoding="utf-8")

    update_path = avibe_home / "state" / "update_state.json"
    update_path.write_text(
        '{"last_activity_at": 100.0, "last_check_at": null, "blocked_auto_update_version": null, "package_failure": null}\n',
        encoding="utf-8",
    )

    # Create a real WAL-mode SQLite DB with core tables (`agents`, `state_meta`) and a non-core telemetry table.
    db_path = avibe_home / "state" / "vibe.sqlite"
    writer = sqlite3.connect(db_path)
    try:
        writer.execute("PRAGMA journal_mode = WAL")
        writer.execute("PRAGMA wal_autocheckpoint = 0")
        writer.execute("CREATE TABLE agents (id TEXT PRIMARY KEY, name TEXT)")
        writer.execute("CREATE TABLE state_meta (key TEXT PRIMARY KEY, value_json TEXT, updated_at TEXT)")
        writer.execute("CREATE TABLE internal_telemetry (k TEXT PRIMARY KEY, v TEXT)")
        writer.execute("INSERT INTO agents VALUES ('a1', 'vibey')")
        writer.execute("INSERT INTO state_meta VALUES ('default_agent_name', '\"vibey\"', '2026-12-20T05:00:00Z')")
        writer.execute("INSERT INTO internal_telemetry VALUES ('tick', '1')")
        writer.commit()

        before = attach.take_snapshot(avibe_home, launch_agents)

        # Positive: non-core WAL write, ambient state_meta retention marker, volatile
        # update_state timestamps, and non-authoritative state/latest_versions.json pass.
        writer.execute("UPDATE internal_telemetry SET v = '2' WHERE k = 'tick'")
        writer.execute(
            "INSERT INTO state_meta VALUES ('agent_events_trace_retention.last_run', '\"2026-12-20\"', '2026-12-20T05:01:00Z')"
        )
        writer.commit()
        update_path.write_text(
            '{"last_activity_at": 200.0, "last_check_at": "2026-12-20T05:00:00Z", "blocked_auto_update_version": null, "package_failure": null}\n',
            encoding="utf-8",
        )
        (avibe_home / "state" / "latest_versions.json").write_text('{"schema_version": 1, "entries": {}}\n', encoding="utf-8")
        after_ok = attach.take_snapshot(avibe_home, launch_agents)
        attach.assert_attach_invariants(before, after_ok, VALID_READY, VALID_HEALTH, VALID_BOOTSTRAP_LOG)

        # [P2-4] Negative: a WAL-only committed mutation in core table `agents` (main DB bytes unchanged)
        # MUST fail closed with sqlite_core_state_changed.
        main_db_hash_before = attach.sha256_file(db_path)
        writer.execute("INSERT INTO agents VALUES ('a2', 'mutated-in-wal')")
        writer.commit()
        assert attach.sha256_file(db_path) == main_db_hash_before
        after_wal_core = attach.take_snapshot(avibe_home, launch_agents)
        with pytest.raises(attach.AttachAssertionError) as wal_exc:
            attach.assert_attach_invariants(before, after_wal_core, VALID_READY, VALID_HEALTH, VALID_BOOTSTRAP_LOG)
        assert wal_exc.value.reason == "sqlite_core_state_changed"
        assert wal_exc.value.details["sqlite_core_tables_changed"] == ["agents"]

        # Negative (Codex): a WAL-only update to `state_meta.default_agent_name` (main DB bytes unchanged)
        # MUST fail closed with sqlite_core_state_changed on `state_meta`.
        writer.execute("DELETE FROM agents WHERE id = 'a2'")
        writer.execute("UPDATE state_meta SET value_json = '\"claude\"' WHERE key = 'default_agent_name'")
        writer.commit()
        assert attach.sha256_file(db_path) == main_db_hash_before
        after_wal_meta = attach.take_snapshot(avibe_home, launch_agents)
        with pytest.raises(attach.AttachAssertionError) as meta_exc:
            attach.assert_attach_invariants(before, after_wal_meta, VALID_READY, VALID_HEALTH, VALID_BOOTSTRAP_LOG)
        assert meta_exc.value.reason == "sqlite_core_state_changed"
        assert meta_exc.value.details["sqlite_core_tables_changed"] == ["state_meta"]

        # Revert state_meta; now mutate a protected field in update_state.json -> MUST fail closed.
        writer.execute("UPDATE state_meta SET value_json = '\"vibey\"' WHERE key = 'default_agent_name'")
        writer.commit()
        update_path.write_text(
            '{"last_activity_at": 300.0, "last_check_at": null, "blocked_auto_update_version": "3.2.16", "package_failure": null}\n',
            encoding="utf-8",
        )
        after_bad_update = attach.take_snapshot(avibe_home, launch_agents)
        with pytest.raises(attach.AttachAssertionError) as upd_exc:
            attach.assert_attach_invariants(before, after_bad_update, VALID_READY, VALID_HEALTH, VALID_BOOTSTRAP_LOG)
        assert upd_exc.value.reason == "update_state_protected_changed"
    finally:
        writer.close()


def test_take_snapshot_detects_real_filesystem_content_mode_symlink_and_agent_mutations(tmp_path: Path):
    avibe_home = tmp_path / ".avibe"
    launch_agents = tmp_path / "LaunchAgents"
    real_launch_agents = tmp_path / "RealLaunchAgents"
    (avibe_home / "runtime").mkdir(parents=True)
    (avibe_home / "config").mkdir(parents=True)
    (avibe_home / "state").mkdir(parents=True)
    (avibe_home / "logs").mkdir(parents=True)
    launch_agents.mkdir(parents=True)
    real_launch_agents.mkdir(parents=True)

    (avibe_home / "runtime" / "vibe.pid").write_text("1001\n", encoding="utf-8")
    (avibe_home / "runtime" / "vibe-ui.pid").write_text("1002\n", encoding="utf-8")
    (avibe_home / "config" / "config.json").write_text('{"ui": {"setup_port": 5123}}\n', encoding="utf-8")
    db_path = avibe_home / "state" / "vibe.sqlite"
    with sqlite3.connect(db_path) as conn:
        conn.execute("CREATE TABLE agents (id TEXT PRIMARY KEY)")
        conn.commit()
    initial_db_bytes = db_path.read_bytes()
    db_path.chmod(0o644)
    log_path = avibe_home / "logs" / "vibe_ui.log"
    log_path.write_text("line1\n", encoding="utf-8")
    log_path.chmod(0o644)

    before = attach.take_snapshot(avibe_home, launch_agents, real_launch_agents_dir=real_launch_agents)

    # Allowlisted log growth passes.
    log_path.write_text("line1\nline2\n", encoding="utf-8")
    after_log = attach.take_snapshot(avibe_home, launch_agents, real_launch_agents_dir=real_launch_agents)
    attach.assert_attach_invariants(before, after_log, VALID_READY, VALID_HEALTH, VALID_BOOTSTRAP_LOG)

    # In-place content mutation of non-allowlisted file fails.
    db_path.write_bytes(b"mutated-sqlite-bytes")
    after_mod = attach.take_snapshot(avibe_home, launch_agents, real_launch_agents_dir=real_launch_agents)
    with pytest.raises(attach.AttachAssertionError) as exc_info:
        attach.assert_attach_invariants(before, after_mod, VALID_READY, VALID_HEALTH, VALID_BOOTSTRAP_LOG)
    assert exc_info.value.reason == "avibe_entries_modified"
    assert exc_info.value.details["modified_avibe_entries"] == ["state/vibe.sqlite"]
    db_path.write_bytes(initial_db_bytes)

    # Mode change on same content fails.
    db_path.chmod(0o600)
    after_mode = attach.take_snapshot(avibe_home, launch_agents, real_launch_agents_dir=real_launch_agents)
    with pytest.raises(attach.AttachAssertionError) as exc_info:
        attach.assert_attach_invariants(before, after_mode, VALID_READY, VALID_HEALTH, VALID_BOOTSTRAP_LOG)
    assert exc_info.value.reason == "avibe_entries_modified"
    assert exc_info.value.details["modified_avibe_entries"] == ["state/vibe.sqlite"]
    db_path.chmod(0o644)

    # Swapping regular file for same-name symlink (even with identical target bytes) fails.
    decoy = tmp_path / "decoy.sqlite"
    decoy.write_bytes(initial_db_bytes)
    db_path.unlink()
    db_path.symlink_to(decoy)
    after_symlink = attach.take_snapshot(avibe_home, launch_agents, real_launch_agents_dir=real_launch_agents)
    with pytest.raises(attach.AttachAssertionError) as exc_info:
        attach.assert_attach_invariants(before, after_symlink, VALID_READY, VALID_HEALTH, VALID_BOOTSTRAP_LOG)
    assert exc_info.value.reason == "avibe_entries_modified"
    assert exc_info.value.details["modified_avibe_entries"] == ["state/vibe.sqlite"]
    db_path.unlink()
    db_path.write_bytes(initial_db_bytes)
    db_path.chmod(0o644)

    # A new file appearing inside ~/.avibe fails.
    extra = avibe_home / "state" / "leaked.txt"
    extra.write_text("x", encoding="utf-8")
    after_extra = attach.take_snapshot(avibe_home, launch_agents, real_launch_agents_dir=real_launch_agents)
    with pytest.raises(attach.AttachAssertionError) as exc_info:
        attach.assert_attach_invariants(before, after_extra, VALID_READY, VALID_HEALTH, VALID_BOOTSTRAP_LOG)
    assert exc_info.value.reason == "avibe_files_changed"
    assert exc_info.value.details["added_avibe_files"] == ["state/leaked.txt"]
    extra.unlink()

    # A new plist appearing in the REAL user's LaunchAgents dir fails.
    real_plist = real_launch_agents / "bot.avibe.autostart.plist"
    real_plist.write_text("<plist/>", encoding="utf-8")
    after_real_plist = attach.take_snapshot(avibe_home, launch_agents, real_launch_agents_dir=real_launch_agents)
    with pytest.raises(attach.AttachAssertionError) as exc_info:
        attach.assert_attach_invariants(before, after_real_plist, VALID_READY, VALID_HEALTH, VALID_BOOTSTRAP_LOG)
    assert exc_info.value.reason == "launch_agents_changed"
    assert exc_info.value.details["added_launch_agents"] == ["bot.avibe.autostart.plist"]

    # Using an immutable pre-install real_launch_agents_override catches a plist
    # written during install.sh/vibe start even before before_snapshot settles.
    pre_install_real = {}
    before_with_preinstall = attach.take_snapshot(
        avibe_home,
        launch_agents,
        real_launch_agents_override=pre_install_real,
    )
    with pytest.raises(attach.AttachAssertionError) as exc_info:
        attach.assert_attach_invariants(
            before_with_preinstall, after_real_plist, VALID_READY, VALID_HEALTH, VALID_BOOTSTRAP_LOG
        )
    assert exc_info.value.reason == "launch_agents_changed"
    assert exc_info.value.details["added_launch_agents"] == ["bot.avibe.autostart.plist"]
    real_plist.unlink()


@pytest.mark.parametrize(
    ("service_pid", "ui_pid", "service_alive", "ui_alive", "ready", "health", "expected_reason"),
    [
        (4201, 4202, True, True, VALID_READY, VALID_HEALTH, None),
        (9999, 4202, True, True, VALID_READY, VALID_HEALTH, "service_pid_changed_after_quit"),
        (4201, 9999, True, True, VALID_READY, VALID_HEALTH, "ui_pid_changed_after_quit"),
        (4201, 4202, False, True, VALID_READY, VALID_HEALTH, "service_not_alive_after_quit"),
        (4201, 4202, True, False, VALID_READY, VALID_HEALTH, "ui_not_alive_after_quit"),
        (4201, 4202, True, True, {}, VALID_HEALTH, "ready_not_ready_after_quit"),
        (4201, 4202, True, True, {**VALID_READY, "desktop_runtime_id": "e" * 64}, VALID_HEALTH, "ready_has_desktop_runtime_id_after_quit"),
        (4201, 4202, True, True, VALID_READY, {}, "health_not_ok_after_quit"),
    ],
)
def test_assert_post_quit_alive_checks_survival(
    service_pid: int,
    ui_pid: int,
    service_alive: bool,
    ui_alive: bool,
    ready: dict,
    health: dict,
    expected_reason: str | None,
):
    before = _base_snapshot()
    if expected_reason is None:
        attach.assert_post_quit_alive(
            before,
            service_pid,
            ui_pid,
            service_alive=service_alive,
            ui_alive=ui_alive,
            ready_payload=ready,
            health_payload=health,
        )
    else:
        with pytest.raises(attach.AttachAssertionError) as exc_info:
            attach.assert_post_quit_alive(
                before,
                service_pid,
                ui_pid,
                service_alive=service_alive,
                ui_alive=ui_alive,
                ready_payload=ready,
                health_payload=health,
            )
        assert exc_info.value.reason == expected_reason


def test_request_appkit_quit_explicitly_invokes_terminate_and_checks_bundle_id(monkeypatch):
    sent: list[tuple[bytes, tuple]] = []
    state = {"app": 0x2000, "bundle": b"bot.avibe.desktop", "terminate_ok": True, "pool_popped": False}

    class FakeFn:
        def __init__(self, fn):
            self._fn = fn
            self.argtypes = None
            self.restype = None

        def __call__(self, *args):
            return self._fn(*args)

    class FakeObjC:
        def __init__(self) -> None:
            self.objc_getClass = FakeFn(lambda name: 0x1000 if name == b"NSRunningApplication" else None)
            self.sel_registerName = FakeFn(lambda name: name)
            self.objc_autoreleasePoolPush = FakeFn(lambda: 0x9000)
            self.objc_autoreleasePoolPop = FakeFn(self._pop)

        def _pop(self, pool):
            assert pool == 0x9000
            state["pool_popped"] = True

    fake_objc = FakeObjC()

    def fake_cdll(_path: str):
        return fake_objc

    def fake_cfunctype(_restype, *_argtypes):
        def factory(spec):
            assert spec[0] == "objc_msgSend"

            def call(receiver, selector, *args):
                sent.append((selector, (receiver, *args)))
                if selector == b"runningApplicationWithProcessIdentifier:":
                    return state["app"]
                if selector == b"bundleIdentifier":
                    return 0x3000 if state["bundle"] is not None else None
                if selector == b"UTF8String":
                    return state["bundle"]
                if selector == b"terminate":
                    return state["terminate_ok"]
                raise AssertionError(f"Unexpected selector: {selector!r}")

            return call

        return factory

    monkeypatch.setattr(attach.ctypes, "CDLL", fake_cdll)
    monkeypatch.setattr(attach.ctypes, "CFUNCTYPE", fake_cfunctype)

    assert attach.request_appkit_quit(7777) is True
    assert state["pool_popped"] is True
    assert [sel for sel, _ in sent] == [
        b"runningApplicationWithProcessIdentifier:",
        b"bundleIdentifier",
        b"UTF8String",
        b"terminate",
    ]
    assert sent[0][1] == (0x1000, 7777)

    # Negative: terminate returns False -> fails closed.
    sent.clear()
    state["terminate_ok"] = False
    assert attach.request_appkit_quit(7777) is False
    assert b"terminate" in [sel for sel, _ in sent]

    # Negative: bundle mismatch -> must NEVER invoke terminate.
    sent.clear()
    state["terminate_ok"] = True
    state["bundle"] = b"com.apple.Finder"
    assert attach.request_appkit_quit(7777) is False
    assert b"terminate" not in [sel for sel, _ in sent]

    # Negative: PID not found -> must NEVER invoke terminate.
    sent.clear()
    state["bundle"] = b"bot.avibe.desktop"
    state["app"] = None
    assert attach.request_appkit_quit(7777) is False
    assert b"terminate" not in [sel for sel, _ in sent]


@pytest.mark.skipif(platform.system() != "Darwin", reason="Darwin libobjc smoke")
def test_request_appkit_quit_real_darwin_returns_false_for_missing_pid():
    assert attach.request_appkit_quit(99999999) is False


def test_quit_app_gracefully_requires_terminate_call_exit_zero_and_empty_group(monkeypatch):
    quit_calls: list[tuple[int, str]] = []
    group_entries: list[dict[int, str]] = [{}]

    class FakeProc:
        def __init__(self, *, pid: int = 7777, poll_result: int | None = None, wait_result: int | Exception = 0) -> None:
            self.pid = pid
            self._poll_result = poll_result
            self._wait_result = wait_result

        def poll(self) -> int | None:
            return self._poll_result

        def wait(self, timeout: float | None = None) -> int:
            if isinstance(self._wait_result, Exception):
                raise self._wait_result
            self._poll_result = self._wait_result
            return self._wait_result

    def fake_request(pid: int, *, expected_bundle_id: str = attach.DESKTOP_BUNDLE_ID) -> bool:
        quit_calls.append((pid, expected_bundle_id))
        return True

    monkeypatch.setattr(attach, "request_appkit_quit", fake_request)
    monkeypatch.setattr(attach, "pgid_member_entries", lambda _pgid: dict(group_entries[0]))

    known = {7777: "Sun Dec 20 12:00:00 2026"}
    attach.quit_app_gracefully(FakeProc(pid=7777, wait_result=0), 7777, known)  # type: ignore[arg-type]
    assert quit_calls == [(7777, "bot.avibe.desktop")]

    # Abrupt SIGTERM termination must NOT pass the graceful-quit gate.
    with pytest.raises(attach.AttachAssertionError) as sig_exc:
        attach.quit_app_gracefully(FakeProc(wait_result=-signal.SIGTERM), 7777, dict(known))  # type: ignore[arg-type]
    assert sig_exc.value.reason == f"app_quit_exit_{-signal.SIGTERM}"

    # Non-zero exit must fail.
    with pytest.raises(attach.AttachAssertionError) as exit_exc:
        attach.quit_app_gracefully(FakeProc(wait_result=1), 7777, dict(known))  # type: ignore[arg-type]
    assert exit_exc.value.reason == "app_quit_exit_1"

    # Hanging on a modal quit dialog must fail on timeout.
    with pytest.raises(attach.AttachAssertionError) as timeout_exc:
        attach.quit_app_gracefully(
            FakeProc(wait_result=subprocess.TimeoutExpired(cmd="avibe", timeout=30)),  # type: ignore[arg-type]
            7777,
            dict(known),
        )
    assert timeout_exc.value.reason == "app_quit_timeout"

    # Surviving descendant in the app process group must fail.
    group_entries[0] = {7778: "Sun Dec 20 12:00:01 2026"}
    clock = iter([0.0, 5.0, 11.0])
    monkeypatch.setattr(attach.time, "monotonic", lambda: next(clock, 12.0))
    monkeypatch.setattr(attach.time, "sleep", lambda _s: None)
    with pytest.raises(attach.AttachAssertionError) as desc_exc:
        attach.quit_app_gracefully(FakeProc(wait_result=0), 7777, dict(known))  # type: ignore[arg-type]
    assert desc_exc.value.reason == "app_descendants_remain"

    # Refused quit request (or missing terminate call) must fail before waiting.
    group_entries[0] = {}
    monkeypatch.setattr(attach, "request_appkit_quit", lambda _pid, **_kw: False)
    with pytest.raises(attach.AttachAssertionError) as req_exc:
        attach.quit_app_gracefully(FakeProc(wait_result=0), 7777, dict(known))  # type: ignore[arg-type]
    assert req_exc.value.reason == "app_quit_request_failed"


def test_process_group_parsing_and_cleanup_kills_descendants_and_refuses_reused_pgid(monkeypatch):
    ps_out = (
        "  100   100 Sun Dec 20 11:00:00 2026\n"
        " 7777  7777 Sun Dec 20 12:00:00 2026\n"
        " 7778  7777 Sun Dec 20 12:00:01 2026\n"
        " 7779  8888 Sun Dec 20 12:00:02 2026\n"
    )
    assert attach.parse_ps_pgid_entries(ps_out, 7777) == {
        7777: "Sun Dec 20 12:00:00 2026",
        7778: "Sun Dec 20 12:00:01 2026",
    }
    assert attach.parse_ps_pgid_entries(ps_out, 9999) == {}

    signals_sent: list[tuple[int, int]] = []
    known = {7777: "Sun Dec 20 12:00:00 2026", 7778: "Sun Dec 20 12:00:01 2026"}

    def fake_killpg(pgid: int, sig: int) -> None:
        signals_sent.append((pgid, sig))

    def fake_members(_pgid: int) -> dict[int, str]:
        if any(sig == signal.SIGKILL for _, sig in signals_sent):
            return {}
        return dict(known)

    class FakeProc:
        def __init__(self, *, alive: bool = True, pid: int = 7777) -> None:
            self.alive = alive
            self.pid = pid

        def poll(self):
            return None if self.alive else -signal.SIGKILL

        def wait(self, timeout=None):
            if any(sig == signal.SIGKILL for _, sig in signals_sent):
                self.alive = False
                return -signal.SIGKILL
            raise subprocess.TimeoutExpired(cmd="avibe", timeout=timeout or 1)

    monkeypatch.setattr(attach.os, "killpg", fake_killpg)
    monkeypatch.setattr(attach, "pgid_member_entries", fake_members)
    monkeypatch.setattr(attach.time, "sleep", lambda _s: None)

    attach.cleanup_app_process_group(FakeProc(), 7777, dict(known), timeout=0.01)  # type: ignore[arg-type]
    assert signals_sent == [(7777, signal.SIGTERM), (7777, signal.SIGKILL)]

    # If a verified descendant stubbornly remains even after SIGKILL, cleanup must fail closed.
    monkeypatch.setattr(attach, "pgid_member_entries", lambda _pgid: {7778: "Sun Dec 20 12:00:01 2026"})
    with pytest.raises(attach.AttachAssertionError) as exc_info:
        attach.cleanup_app_process_group(FakeProc(alive=False), 7777, dict(known), timeout=0.01)  # type: ignore[arg-type]
    assert exc_info.value.reason == "app_descendants_remain"

    # Negative (PID/PGID reuse): app exited and an unrelated process with a different
    # lstart now holds pgid 7777 -> MUST refuse to signal and report reuse.
    signals_sent.clear()
    monkeypatch.setattr(attach, "pgid_member_entries", lambda _pgid: {7777: "Sun Dec 20 12:30:00 2026"})
    with pytest.raises(attach.AttachAssertionError) as reuse_exc:
        attach.cleanup_app_process_group(FakeProc(alive=False), 7777, dict(known), timeout=0.01)  # type: ignore[arg-type]
    assert reuse_exc.value.reason == "app_pgid_reused_refused_signal"
    assert signals_sent == []


def test_missing_dmg_signature_fails_before_dmg_download_or_install(monkeypatch, tmp_path: Path):
    wheel_bytes = b"wheel-bytes"
    wheel_digest = hashlib.sha256(wheel_bytes).hexdigest()
    release_doc = {
        "tag_name": "gh-v3.2.15rc4",
        "draft": False,
        "assets": [
            {
                "name": "avibe_os-3.2.15rc4-py3-none-any.whl",
                "digest": f"sha256:{wheel_digest}",
                "size": len(wheel_bytes),
            }
        ],
    }
    monkeypatch.setattr(attach.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(attach.platform, "machine", lambda: "arm64")
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("RUNNER_ENVIRONMENT", "github-hosted")
    monkeypatch.setenv("GITHUB_REPOSITORY", attach.REPO)
    monkeypatch.setenv("GITHUB_EVENT_NAME", "workflow_dispatch")
    monkeypatch.setenv("RELEASE_TAG", "gh-v3.2.15rc4")
    monkeypatch.setenv("GITHUB_TOKEN", "ghs_must_be_popped_from_os_environ")
    monkeypatch.setenv("GH_TOKEN", "ghp_must_be_popped_from_os_environ")
    orig_stat = Path.stat

    def fake_stat(self: Path, *args, **kwargs):
        if self == Path("/dev/console"):
            return type("St", (), {"st_uid": 501})()
        return orig_stat(self, *args, **kwargs)

    seen_cmd_envs: list[tuple[bool, bool]] = []

    def fake_command(*_argv, **_kw):
        seen_cmd_envs.append(("GITHUB_TOKEN" in attach.os.environ, "GH_TOKEN" in attach.os.environ))
        return b"ok"

    monkeypatch.setattr(attach.os, "getuid", lambda: 501)
    monkeypatch.setattr(attach, "real_user_launch_agents_dir", lambda: tmp_path / "real-la")
    monkeypatch.setattr(Path, "stat", fake_stat)
    monkeypatch.setattr(intel_smoke, "command", fake_command)
    monkeypatch.setattr(intel_smoke, "occupied", lambda: False)
    monkeypatch.setattr(attach, "github_tag_commit", lambda _tag, _root, **_kw: "1" * 40)
    monkeypatch.setattr(attach, "github_api_json", lambda _path, _root, **_kw: release_doc)

    downloaded: list[str] = []

    def fake_download(_url: str, dest: Path, _limit: int) -> None:
        assert "GITHUB_TOKEN" not in attach.os.environ
        assert "GH_TOKEN" not in attach.os.environ
        downloaded.append(dest.name)
        if dest.name.endswith(".SHA256SUMS.sig"):
            raise intel_smoke.MissingAsset(dest.name)
        dest.write_bytes(wheel_bytes if dest.name.endswith(".whl") else b"unauthenticated sums")

    monkeypatch.setattr(intel_smoke, "download", fake_download)
    evidence = attach.Evidence()
    with pytest.raises(intel_smoke.MissingAsset):
        attach.run(evidence, tmp_path)

    assert "GITHUB_TOKEN" not in attach.os.environ
    assert "GH_TOKEN" not in attach.os.environ
    assert all(entry == (False, False) for entry in seen_cmd_envs)

    assert evidence.data["verdicts"]["wheel_verify"] == "pass"
    assert evidence.data["verdicts"]["signed_checksums"] == "missing_asset"
    assert evidence.data["failure_reason"] == "signed_checksums_missing_asset"
    assert evidence.data["verdicts"]["dmg_checksum"] == "not_run"
    assert evidence.data["verdicts"]["script_install"] == "not_run"
    assert evidence.data["verdicts"]["app_launch"] == "not_run"
    assert downloaded == [
        "avibe_os-3.2.15rc4-py3-none-any.whl",
        "Avibe_3.2.15-rc.4_aarch64-apple-darwin.SHA256SUMS",
        "Avibe_3.2.15-rc.4_aarch64-apple-darwin.SHA256SUMS.sig",
    ]


def test_isolated_envs_never_leak_github_tokens(monkeypatch, tmp_path: Path):
    monkeypatch.setenv("GITHUB_TOKEN", "ghs_secret_token_should_not_leak")
    monkeypatch.setenv("GH_TOKEN", "ghp_secret_token_should_not_leak")
    _, _, _, _, service_env, desktop_env = attach._isolated_envs(tmp_path)
    assert "GITHUB_TOKEN" not in service_env
    assert "GH_TOKEN" not in service_env
    assert "GITHUB_TOKEN" not in desktop_env
    assert "GH_TOKEN" not in desktop_env


def test_github_api_json_auth_redirect_stripping_and_closed_failure_reasons(monkeypatch, tmp_path: Path):
    captured_requests: list[urllib.request.Request] = []

    class FakeResponse(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            self.close()

    class FakeOpener:
        def __init__(self, behavior):
            self.behavior = behavior

        def open(self, req: urllib.request.Request, timeout: int = 30):
            captured_requests.append(req)
            return self.behavior(req)

    monkeypatch.setenv("GITHUB_TOKEN", "ghs_example_token")
    monkeypatch.setattr(
        urllib.request,
        "build_opener",
        lambda *_h: FakeOpener(lambda _r: FakeResponse(b'{"tag_name":"gh-v3.2.15rc5"}')),
    )
    data = attach.github_api_json("releases/tags/gh-v3.2.15rc5", tmp_path)
    assert data == {"tag_name": "gh-v3.2.15rc5"}
    assert captured_requests[0].get_header("Authorization") == "Bearer ghs_example_token"
    assert "Authorization" in captured_requests[0].unredirected_hdrs

    # Redirect handler strips Authorization on HTTPS redirects and blocks HTTP redirects.
    handler = attach._HttpsOnlyApiRedirectHandler()
    redirected = handler.redirect_request(
        captured_requests[0],
        None,
        302,
        "Found",
        Message(),
        "https://objects.githubusercontent.com/some/path",
    )
    assert redirected is not None
    assert redirected.get_header("Authorization") is None
    with pytest.raises(attach.AttachAssertionError) as http_redir:
        handler.redirect_request(
            captured_requests[0],
            None,
            302,
            "Found",
            Message(),
            "http://example.com/downgrade",
        )
    assert http_redir.value.reason == "github_api_non_https_redirect"

    # Rate-limited 403 -> github_api_rate_limited.
    rate_hdrs = Message()
    rate_hdrs["X-RateLimit-Remaining"] = "0"

    def raise_rate_limit(req):
        raise urllib.error.HTTPError(req.full_url, 403, "rate limit", rate_hdrs, io.BytesIO(b""))

    monkeypatch.setattr(urllib.request, "build_opener", lambda *_h: FakeOpener(raise_rate_limit))
    with pytest.raises(attach.AttachAssertionError) as rl_exc:
        attach.github_api_json("releases/tags/gh-v3.2.15rc5", tmp_path)
    assert rl_exc.value.reason == "github_api_rate_limited"

    # 404 -> MissingAsset.
    def raise_404(req):
        raise urllib.error.HTTPError(req.full_url, 404, "not found", Message(), io.BytesIO(b""))

    monkeypatch.setattr(urllib.request, "build_opener", lambda *_h: FakeOpener(raise_404))
    with pytest.raises(intel_smoke.MissingAsset):
        attach.github_api_json("releases/tags/gh-v3.2.15rc5", tmp_path)

    # 502 -> github_api_http_502.
    def raise_502(req):
        raise urllib.error.HTTPError(req.full_url, 502, "bad gateway", Message(), io.BytesIO(b""))

    monkeypatch.setattr(urllib.request, "build_opener", lambda *_h: FakeOpener(raise_502))
    with pytest.raises(attach.AttachAssertionError) as e502:
        attach.github_api_json("releases/tags/gh-v3.2.15rc5", tmp_path)
    assert e502.value.reason == "github_api_http_502"

    # Network error -> github_api_network_error.
    def raise_net(_req):
        raise urllib.error.URLError("offline")

    monkeypatch.setattr(urllib.request, "build_opener", lambda *_h: FakeOpener(raise_net))
    with pytest.raises(attach.AttachAssertionError) as net_exc:
        attach.github_api_json("releases/tags/gh-v3.2.15rc5", tmp_path)
    assert net_exc.value.reason == "github_api_network_error"


@pytest.mark.parametrize(
    ("exc_to_raise", "expected_reason"),
    [
        (intel_smoke.DownloadError("403"), "wheel_verify_download_error"),
        (TimeoutError("timed out"), "wheel_verify_timeout"),
        (subprocess.CalledProcessError(7, ["cmd"]), "wheel_verify_cmd_exit_7"),
        (ValueError("bad digest"), "wheel_verify_ValueError"),
    ],
)
def test_evidence_stage_never_leaves_failure_reason_null(exc_to_raise: Exception, expected_reason: str):
    ev = attach.Evidence()
    with pytest.raises(type(exc_to_raise)):
        with ev.stage("wheel_verify"):
            raise exc_to_raise
    assert ev.data["verdicts"]["wheel_verify"] == "fail"
    assert ev.data["failure_reason"] == expected_reason


def test_main_prints_and_summarizes_non_null_failure_reason(monkeypatch, tmp_path: Path, capsys):
    summary_file = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("RUNNER_TEMP", str(tmp_path))
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary_file))

    def fake_run(evidence: attach.Evidence, _root: Path) -> None:
        with evidence.stage("wheel_verify"):
            raise attach.AttachAssertionError("github_api_rate_limited")

    monkeypatch.setattr(attach, "run", fake_run)
    rc = attach.main()
    assert rc == 1
    out = capsys.readouterr().out
    assert "FAILURE_REASON=github_api_rate_limited" in out
    assert "FAILURE_REASON=github_api_rate_limited" in summary_file.read_text(encoding="utf-8")
    payload = json.loads((tmp_path / attach.RESULT_FILENAME).read_text(encoding="utf-8"))
    assert payload["verdicts"]["wheel_verify"] == "fail"
    assert payload["failure_reason"] == "github_api_rate_limited"


def test_real_launch_agents_allows_only_exact_runner_ambient_hca_plist():
    hca_before = attach.FileEntry(kind="file", mode=0o644, sha256="1" * 64)
    hca_after = attach.FileEntry(kind="file", mode=0o644, sha256="2" * 64)
    before = replace(_base_snapshot(), real_launch_agents={"hca.plist": hca_before})
    after_hca = replace(before, real_launch_agents={"hca.plist": hca_after})

    # Exact hca.plist modified in real user's LaunchAgents passes and is recorded as runner_ambient.
    summary = attach.assert_attach_invariants(
        before,
        after_hca,
        VALID_READY,
        VALID_HEALTH,
        VALID_BOOTSTRAP_LOG,
        service_alive=True,
        ui_alive=True,
    )
    assert summary["modified_launch_agents"] == []
    assert summary["runner_ambient"] == ["modified:hca.plist"]

    # Any Avibe plist or other plist (e.g. com.example.helper.plist) added or modified still fails.
    for other_name in ("bot.avibe.autostart.plist", "com.example.helper.plist", "sub/hca.plist", "hca.plist.bak"):
        after_other = replace(
            before,
            real_launch_agents={
                "hca.plist": hca_after,
                other_name: attach.FileEntry(kind="file", mode=0o644, sha256="3" * 64),
            },
        )
        with pytest.raises(attach.AttachAssertionError) as other_exc:
            attach.assert_attach_invariants(
                before,
                after_other,
                VALID_READY,
                VALID_HEALTH,
                VALID_BOOTSTRAP_LOG,
                service_alive=True,
                ui_alive=True,
            )
        assert other_exc.value.reason == "launch_agents_changed"
        assert other_name in other_exc.value.details["added_launch_agents"]

    # Modifying com.example.helper.plist in real LaunchAgents still fails.
    before_helper = replace(
        _base_snapshot(),
        real_launch_agents={"com.example.helper.plist": hca_before},
    )
    after_helper = replace(
        before_helper,
        real_launch_agents={"com.example.helper.plist": hca_after},
    )
    with pytest.raises(attach.AttachAssertionError) as mod_exc:
        attach.assert_attach_invariants(
            before_helper,
            after_helper,
            VALID_READY,
            VALID_HEALTH,
            VALID_BOOTSTRAP_LOG,
            service_alive=True,
            ui_alive=True,
        )
    assert mod_exc.value.reason == "launch_agents_changed"
    assert mod_exc.value.details["modified_launch_agents"] == ["com.example.helper.plist"]

    # Isolated $HOME/Library/LaunchAgents stays 100% strict even for a file named hca.plist.
    after_iso = replace(before, launch_agents={"hca.plist": hca_after})
    with pytest.raises(attach.AttachAssertionError) as iso_exc:
        attach.assert_attach_invariants(
            before,
            after_iso,
            VALID_READY,
            VALID_HEALTH,
            VALID_BOOTSTRAP_LOG,
            service_alive=True,
            ui_alive=True,
        )
    assert iso_exc.value.reason == "launch_agents_changed"

    # launchctl labels remain strict even when hca.plist changed.
    after_label = replace(after_hca, launchctl_labels=(*before.launchctl_labels, "com.example.helper"))
    with pytest.raises(attach.AttachAssertionError) as lbl_exc:
        attach.assert_attach_invariants(
            before,
            after_label,
            VALID_READY,
            VALID_HEALTH,
            VALID_BOOTSTRAP_LOG,
            service_alive=True,
            ui_alive=True,
        )
    assert lbl_exc.value.reason == "launchctl_labels_changed"
