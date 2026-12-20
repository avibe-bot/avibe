"""Unit checks for the Desktop first-open attach workflow and assertion logic."""
from __future__ import annotations

from dataclasses import replace
import hashlib
from pathlib import Path
import re
import signal
import subprocess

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


def _base_snapshot() -> attach.AttachSnapshot:
    return attach.AttachSnapshot(
        service_pid=4201,
        ui_pid=4202,
        avibe_files=(
            "config/",
            "config/config.json",
            "logs/",
            "logs/vibe_remote.log",
            "runtime/",
            "runtime/service.lock",
            "runtime/vibe-ui.pid",
            "runtime/vibe.pid",
            "state/",
            "state/vibe.sqlite",
        ),
        config_sha256=VALID_CONFIG_HASH,
        launch_agents=(),
    )


def test_workflow_is_dispatch_only_pinned_minimal_and_actionlint_guarded():
    assert "desktop-first-open-attach.yml" in ci_manifest_guard.WORKFLOW_NAMES

    raw = WORKFLOW.read_text(encoding="utf-8")
    wf = yaml.safe_load(raw)
    triggers = wf.get("on", wf.get(True))
    assert set(triggers) == {"workflow_dispatch"}
    inputs = triggers["workflow_dispatch"]["inputs"]
    assert set(inputs) == {"release_tag"}
    assert inputs["release_tag"]["required"] is True
    assert inputs["release_tag"]["type"] == "string"

    assert wf["permissions"] == {"contents": "read"}
    assert "secrets." not in raw

    assert list(wf["jobs"]) == ["attach"]
    job = wf["jobs"]["attach"]
    assert job["runs-on"] == "macos-26"
    assert job["if"] == "github.repository == 'avibe-bot/avibe'"
    assert "environment" not in job

    intel_wf = yaml.safe_load((ROOT / ".github/workflows/desktop-published-intel-smoke.yml").read_text(encoding="utf-8"))
    intel_pins = {
        step["uses"].split("@", 1)[0]: step["uses"]
        for step in intel_wf["jobs"]["smoke"]["steps"]
        if "uses" in step
    }
    for step in job["steps"]:
        if "uses" in step:
            assert SHA_PIN_RE.fullmatch(step["uses"]), step["uses"]
            action = step["uses"].split("@", 1)[0]
            assert step["uses"] == intel_pins[action], (action, step["uses"], intel_pins[action])
        run_cmd = step.get("run", "")
        assert "inputs." not in run_cmd, "release_tag must pass through env, not shell interpolation"

    checkout = next(step for step in job["steps"] if step.get("uses", "").startswith("actions/checkout@"))
    assert checkout["with"] == {"ref": "${{ github.sha }}", "persist-credentials": False}

    run_step = next(step for step in job["steps"] if "smoke_desktop_first_open_attach.py" in step.get("run", ""))
    assert run_step["env"] == {"RELEASE_TAG": "${{ inputs.release_tag }}"}

    upload = next(step for step in job["steps"] if step.get("uses", "").startswith("actions/upload-artifact@"))
    assert upload["if"] == "always()"
    assert upload["with"]["path"] == "${{ runner.temp }}/desktop-first-open-attach.json"
    assert upload["with"]["if-no-files-found"] == "error"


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

    monkeypatch.setattr(intel_smoke, "api_json", lambda _path, _root: release_doc)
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
    monkeypatch.setattr(intel_smoke, "api_json", lambda _path, _root: {**release_doc, "assets": []})
    with pytest.raises(intel_smoke.MissingAsset):
        attach.verified_wheel("gh-v3.2.15rc4", "3.2.15rc4", tmp_path)

    # Missing or malformed published digest fails closed.
    bad_digest_doc = {
        **release_doc,
        "assets": [{"name": "avibe_os-3.2.15rc4-py3-none-any.whl", "digest": "md5:1234", "size": len(payload)}],
    }
    monkeypatch.setattr(intel_smoke, "api_json", lambda _path, _root: bad_digest_doc)
    with pytest.raises(ValueError):
        attach.verified_wheel("gh-v3.2.15rc4", "3.2.15rc4", tmp_path)

    # Draft release fails closed.
    monkeypatch.setattr(intel_smoke, "api_json", lambda _path, _root: {**release_doc, "draft": True})
    with pytest.raises(ValueError):
        attach.verified_wheel("gh-v3.2.15rc4", "3.2.15rc4", tmp_path)


def test_bootstrap_log_parser_requires_ordered_real_records():
    ok, events = attach.bootstrap_attach_complete(VALID_BOOTSTRAP_LOG)
    assert ok is True
    assert events == ["runtime.prepare", "endpoint.fast_path.adopted", "runtime.start.navigation"]

    # Forged event tokens inside another event's quoted stderr field must not match.
    forged = (
        '2026-12-20T03:00:01.000Z endpoint.query app="3.2.15-rc.4" '
        'stderr="endpoint.fast_path.adopted runtime.start.navigation outcome=\\"success\\""\n'
    )
    assert attach.bootstrap_attach_complete(forged)[0] is False

    # Wrong order (navigation before adoption) must not pass.
    reversed_order = (
        '2026-12-20T03:00:01.100Z runtime.start.navigation app="3.2.15-rc.4" outcome="success"\n'
        '2026-12-20T03:00:01.400Z endpoint.fast_path.adopted app="3.2.15-rc.4"\n'
    )
    assert attach.bootstrap_attach_complete(reversed_order)[0] is False

    # Navigation without outcome="success" must not pass.
    failed_nav = (
        '2026-12-20T03:00:01.100Z endpoint.fast_path.adopted app="3.2.15-rc.4"\n'
        '2026-12-20T03:00:01.400Z runtime.start.navigation app="3.2.15-rc.4" outcome="error"\n'
    )
    assert attach.bootstrap_attach_complete(failed_nav)[0] is False


def test_assert_attach_invariants_passes_on_matching_snapshots():
    before = _base_snapshot()
    after = _base_snapshot()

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
    assert summary["added_launch_agents"] == []


@pytest.mark.parametrize(
    ("mutation", "expected_reason"),
    [
        ("service_pid_changed", "service_pid_changed"),
        ("ui_pid_changed", "ui_pid_changed"),
        ("service_dead", "service_not_alive"),
        ("ui_dead", "ui_not_alive"),
        ("avibe_file_appeared", "avibe_files_changed"),
        ("avibe_file_removed", "avibe_files_changed"),
        ("config_hash_changed", "config_sha256_changed"),
        ("launch_agent_appeared", "launch_agents_changed"),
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
    after = _base_snapshot()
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
        after = replace(after, avibe_files=tuple(sorted((*before.avibe_files, "state/unexpected.json"))))
    elif mutation == "avibe_file_removed":
        after = replace(after, avibe_files=tuple(p for p in before.avibe_files if p != "state/vibe.sqlite"))
    elif mutation == "config_hash_changed":
        after = replace(after, config_sha256="b" * 64)
    elif mutation == "launch_agent_appeared":
        after = replace(after, launch_agents=("bot.avibe.autostart.plist",))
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
    if mutation == "launch_agent_appeared":
        assert exc_info.value.details["added_launch_agents"] == ["bot.avibe.autostart.plist"]


def test_take_snapshot_detects_real_filesystem_mutations(tmp_path: Path):
    avibe_home = tmp_path / ".avibe"
    launch_agents = tmp_path / "LaunchAgents"
    (avibe_home / "runtime").mkdir(parents=True)
    (avibe_home / "config").mkdir(parents=True)
    launch_agents.mkdir(parents=True)

    (avibe_home / "runtime" / "vibe.pid").write_text("1001\n", encoding="utf-8")
    (avibe_home / "runtime" / "vibe-ui.pid").write_text("1002\n", encoding="utf-8")
    (avibe_home / "config" / "config.json").write_text('{"ui": {"setup_port": 5123}}\n', encoding="utf-8")

    before = attach.take_snapshot(avibe_home, launch_agents)
    after_unchanged = attach.take_snapshot(avibe_home, launch_agents)
    attach.assert_attach_invariants(before, after_unchanged, VALID_READY, VALID_HEALTH, VALID_BOOTSTRAP_LOG)

    # A new file appearing inside ~/.avibe fails the checker.
    extra = avibe_home / "state" / "leaked.txt"
    extra.parent.mkdir(parents=True)
    extra.write_text("x", encoding="utf-8")
    after_extra = attach.take_snapshot(avibe_home, launch_agents)
    with pytest.raises(attach.AttachAssertionError) as exc_info:
        attach.assert_attach_invariants(before, after_extra, VALID_READY, VALID_HEALTH, VALID_BOOTSTRAP_LOG)
    assert exc_info.value.reason == "avibe_files_changed"
    assert "state/leaked.txt" in exc_info.value.details["added_avibe_files"]

    # Clean up extra file; a new LaunchAgent plist must fail.
    extra.unlink()
    extra.parent.rmdir()
    plist = launch_agents / "bot.avibe.autostart.plist"
    plist.write_text("<plist/>", encoding="utf-8")
    after_plist = attach.take_snapshot(avibe_home, launch_agents)
    with pytest.raises(attach.AttachAssertionError) as exc_info:
        attach.assert_attach_invariants(before, after_plist, VALID_READY, VALID_HEALTH, VALID_BOOTSTRAP_LOG)
    assert exc_info.value.reason == "launch_agents_changed"
    assert exc_info.value.details["added_launch_agents"] == ["bot.avibe.autostart.plist"]

    # Clean up plist; changing vibe.pid must fail.
    plist.unlink()
    (avibe_home / "runtime" / "vibe.pid").write_text("9999\n", encoding="utf-8")
    after_pid = attach.take_snapshot(avibe_home, launch_agents)
    with pytest.raises(attach.AttachAssertionError) as exc_info:
        attach.assert_attach_invariants(before, after_pid, VALID_READY, VALID_HEALTH, VALID_BOOTSTRAP_LOG)
    assert exc_info.value.reason == "service_pid_changed"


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


def test_quit_app_gracefully_requires_normal_appkit_exit_zero(monkeypatch):
    calls: list[list[str]] = []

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
            return self._wait_result

    def fake_run(cmd: list[str], **_kwargs):
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(attach.subprocess, "run", fake_run)
    attach.quit_app_gracefully(FakeProc(pid=7777, wait_result=0))  # type: ignore[arg-type]
    assert len(calls) == 1
    assert calls[0][:4] == ["/usr/bin/osascript", "-l", "JavaScript", "-e"]
    assert calls[0][-2:] == ["--", "7777"]
    assert "runningApplicationWithProcessIdentifier" in calls[0][4]
    assert "bot.avibe.desktop" in calls[0][4]
    assert "if (!app.terminate)" in calls[0][4]
    assert "app.terminate()" not in calls[0][4]

    # Abrupt SIGTERM termination must NOT pass the graceful-quit gate.
    with pytest.raises(attach.AttachAssertionError) as sig_exc:
        attach.quit_app_gracefully(FakeProc(wait_result=-signal.SIGTERM))  # type: ignore[arg-type]
    assert sig_exc.value.reason == f"app_quit_exit_{-signal.SIGTERM}"

    # Non-zero exit must fail.
    with pytest.raises(attach.AttachAssertionError) as exit_exc:
        attach.quit_app_gracefully(FakeProc(wait_result=1))  # type: ignore[arg-type]
    assert exit_exc.value.reason == "app_quit_exit_1"

    # Hanging on a modal quit dialog must fail on timeout.
    with pytest.raises(attach.AttachAssertionError) as timeout_exc:
        attach.quit_app_gracefully(
            FakeProc(wait_result=subprocess.TimeoutExpired(cmd="avibe", timeout=30))  # type: ignore[arg-type]
        )
    assert timeout_exc.value.reason == "app_quit_timeout"

    # Refused quit request must fail before waiting.
    monkeypatch.setattr(attach.subprocess, "run", lambda cmd, **_kw: subprocess.CompletedProcess(cmd, 1))
    with pytest.raises(attach.AttachAssertionError) as req_exc:
        attach.quit_app_gracefully(FakeProc(wait_result=0))  # type: ignore[arg-type]
    assert req_exc.value.reason == "app_quit_request_failed"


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
    orig_stat = Path.stat

    def fake_stat(self: Path, *args, **kwargs):
        if self == Path("/dev/console"):
            return type("St", (), {"st_uid": 501})()
        return orig_stat(self, *args, **kwargs)

    monkeypatch.setattr(attach.os, "getuid", lambda: 501)
    monkeypatch.setattr(Path, "stat", fake_stat)
    monkeypatch.setattr(intel_smoke, "command", lambda *argv, timeout=30: b"ok")
    monkeypatch.setattr(intel_smoke, "occupied", lambda: False)
    monkeypatch.setattr(intel_smoke, "tag_commit", lambda _tag, _root: "1" * 40)
    monkeypatch.setattr(intel_smoke, "api_json", lambda _path, _root: release_doc)

    downloaded: list[str] = []

    def fake_download(_url: str, dest: Path, _limit: int) -> None:
        downloaded.append(dest.name)
        if dest.name.endswith(".SHA256SUMS.sig"):
            raise intel_smoke.MissingAsset(dest.name)
        dest.write_bytes(wheel_bytes if dest.name.endswith(".whl") else b"unauthenticated sums")

    monkeypatch.setattr(intel_smoke, "download", fake_download)
    evidence = attach.Evidence()
    with pytest.raises(intel_smoke.MissingAsset):
        attach.run(evidence, tmp_path)

    assert evidence.data["verdicts"]["wheel_verify"] == "pass"
    assert evidence.data["verdicts"]["signed_checksums"] == "missing_asset"
    assert evidence.data["verdicts"]["dmg_checksum"] == "not_run"
    assert evidence.data["verdicts"]["script_install"] == "not_run"
    assert evidence.data["verdicts"]["app_launch"] == "not_run"
    assert downloaded == [
        "avibe_os-3.2.15rc4-py3-none-any.whl",
        "Avibe_3.2.15-rc.4_aarch64-apple-darwin.SHA256SUMS",
        "Avibe_3.2.15-rc.4_aarch64-apple-darwin.SHA256SUMS.sig",
    ]
