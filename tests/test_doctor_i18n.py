"""Structural and behavioral guards for the complete ``vibe doctor`` surface."""

from __future__ import annotations

import config.v2_config as v2_config
import core.install_integrity as install_integrity
import vibe.api
import vibe.runtime


import ast
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from core.install_integrity import IntegrityResult
from core.tmux_runtime import TmuxRuntimeManager
from vibe import cli, system_secrets
from vibe.i18n import get_supported_languages, t
from vibe.restart_supervisor import RestartState


REPO_ROOT = Path(__file__).resolve().parents[1]
I18N_DIR = REPO_ROOT / "vibe" / "i18n"
DOCTOR_SOURCE = REPO_ROOT / "vibe" / "cli.py"
RESTART_SOURCE = REPO_ROOT / "vibe" / "restart_supervisor.py"


def _flatten(value: object, prefix: str = "") -> dict[str, str]:
    if not isinstance(value, dict):
        return {prefix: str(value)}
    flattened: dict[str, str] = {}
    for key, child in value.items():
        path = f"{prefix}.{key}" if prefix else str(key)
        flattened.update(_flatten(child, path))
    return flattened


def _doctor_bundle(language: str) -> dict[str, str]:
    payload = json.loads((I18N_DIR / f"{language}.json").read_text(encoding="utf-8"))
    return _flatten(payload["doctor"], "doctor")


def _is_i18n_expression(node: ast.AST, *, allow_none: bool = False) -> bool:
    if isinstance(node, ast.Call):
        return isinstance(node.func, ast.Name) and node.func.id == "i18n_t"
    if isinstance(node, ast.IfExp):
        return _is_i18n_expression(node.body) and _is_i18n_expression(
            node.orelse,
            allow_none=allow_none,
        )
    return allow_none and isinstance(node, ast.Constant) and node.value is None


def _assert_doctor_namespace(node: ast.AST) -> None:
    if isinstance(node, ast.IfExp):
        _assert_doctor_namespace(node.body)
        _assert_doctor_namespace(node.orelse)
        return
    if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Name):
        return
    if node.func.id != "i18n_t" or not node.args:
        return
    key = node.args[0]
    if isinstance(key, ast.Constant) and isinstance(key.value, str):
        assert key.value.startswith("doctor."), f"Doctor copy escaped its namespace: {key.value}"


def test_doctor_calls_route_every_user_visible_argument_through_i18n() -> None:
    """The rule is structural so a new call cannot silently add English copy."""

    source = DOCTOR_SOURCE.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(DOCTOR_SOURCE))
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Name):
            continue
        if node.func.id == "_add_doctor_item":
            assert len(node.args) >= 3
            assert _is_i18n_expression(node.args[2]), f"message at line {node.lineno} is not i18n_t"
            _assert_doctor_namespace(node.args[2])
            if len(node.args) >= 4:
                assert _is_i18n_expression(node.args[3], allow_none=True), (
                    f"action at line {node.lineno} is not i18n_t"
                )
                _assert_doctor_namespace(node.args[3])
        elif node.func.id == "_doctor_repair_result":
            assert len(node.args) >= 3
            assert _is_i18n_expression(node.args[2]), (
                f"repair message at line {node.lineno} is not i18n_t"
            )
            _assert_doctor_namespace(node.args[2])


def test_doctor_bundles_have_identical_keys_and_interpolation() -> None:
    en = _doctor_bundle("en")
    zh = _doctor_bundle("zh")
    assert set(en) == set(zh)

    placeholder = re.compile(r"\{([a-zA-Z_][a-zA-Z0-9_]*)\}")
    for key, english in en.items():
        names = set(placeholder.findall(english))
        for language in get_supported_languages():
            rendered = t(key, language, **{name: f"sample-{name}" for name in names})
            assert rendered != key
            assert not placeholder.search(rendered), f"unresolved placeholder in {language}:{key}"


@pytest.mark.parametrize("language", ["en", "zh"])
def test_desktop_terminal_path_uses_the_user_launcher_not_the_private_bin(monkeypatch, tmp_path, language):
    root = tmp_path / "runtime"
    private = root / "bin" / "vibe"
    entry = tmp_path / ".local" / "bin" / "vibe"
    for path in (private, entry):
        path.parent.mkdir(parents=True)
        path.write_text("#!/bin/sh\nexit 0\n")
        path.chmod(0o755)
    entry.write_text("#!/bin/sh\n# AVIBE_DESKTOP_TRAMPOLINE_V1\n# Avibe Desktop standalone launcher\nexit 0\n")
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(cli.sys, "platform", "darwin")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("AVIBE_DESKTOP_RUNTIME_ROOT", str(root))
    monkeypatch.setenv("PATH", str(private.parent))
    items = cli._local_cli_installation_items(language=language)
    assert [item.get("action") for item in items] == ['export PATH="$PATH:$HOME/.local/bin"']
    assert items[0]["status"] == "warn"
    assert items[0]["copy_action"] is True
    monkeypatch.setenv("PATH", f"{private.parent}:{entry.parent}")
    items = cli._local_cli_installation_items(language=language)
    assert [item["status"] for item in items] == ["pass"]
    assert str(entry) in items[0]["message"]
    entry.write_text("#!/bin/sh\nexit 0\n")
    assert not any(item.get("copy_action") for item in cli._local_cli_installation_items(language=language))


def test_on_windows_doctor_names_the_command_a_terminal_finds(monkeypatch, tmp_path):
    root, commands = tmp_path / "runtime", tmp_path / "WindowsApps"
    for folder in (root / "bin", commands):
        folder.mkdir(parents=True)
        (folder / "vibe.cmd").write_text("@echo off\nrem AVIBE_DESKTOP_TRAMPOLINE_V1\nrem Avibe Desktop standalone launcher\n")
        (folder / "vibe.cmd").chmod(0o755)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(cli.sys, "platform", "win32")
    monkeypatch.setenv("AVIBE_DESKTOP_RUNTIME_ROOT", str(root))
    monkeypatch.setattr(cli.os, "get_exec_path", lambda: [str(root / "bin"), str(commands)])
    items = cli._local_cli_installation_items()
    assert [item["status"] for item in items] == ["pass"]
    assert str(commands / "vibe.cmd") in items[0]["message"]


def test_doctor_finite_vocabulary_has_one_projection_owner() -> None:
    assert set(cli.DOCTOR_DISPLAY_PROJECTIONS) == {
        "tunnel_state",
        "tunnel_grade",
        "tunnel_protocol",
        "download_kind",
        "repair_reason",
        "repair_suffix",
        "restart_state",
        "show_runtime_provider",
    }
    for projection in cli.DOCTOR_DISPLAY_PROJECTIONS.values():
        assert projection
        assert all(key.startswith("doctor.") for key in projection.values())

    assert cli._doctor_display_value("future-state", "tunnel_state", "zh") == "未知"
    assert cli._doctor_display_value("future-kind", "download_kind", "zh") == "未知"


def test_restart_state_owner_drives_producer_retention_display_and_tests(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    projection = cli.DOCTOR_DISPLAY_PROJECTIONS["restart_state"]
    assert set(projection) == {state.value for state in RestartState}

    status_path = tmp_path / "restart.json"
    status_path.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(cli.time, "time", lambda: status_path.stat().st_mtime + 3600)
    for state in RestartState:
        expected_stale = state.retention is not None
        assert cli._restart_status_is_stale({"state": state.value}, status_path) is expected_stale
        for language in ("en", "zh"):
            assert cli._doctor_display_value(state.value, "restart_state", language) == t(
                projection[state.value], language
            )


def test_restart_producer_cannot_bypass_owned_state_vocabulary() -> None:
    tree = ast.parse(RESTART_SOURCE.read_text(encoding="utf-8"), filename=str(RESTART_SOURCE))
    bypasses: list[int] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Dict):
            for key, value in zip(node.keys, node.values):
                if (
                    isinstance(key, ast.Constant)
                    and key.value == "state"
                    and isinstance(value, ast.Constant)
                    and isinstance(value.value, str)
                ):
                    bypasses.append(value.lineno)
        elif isinstance(node, ast.keyword) and node.arg == "state":
            if isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
                bypasses.append(node.value.lineno)
        elif isinstance(node, ast.Assign) and isinstance(node.value, ast.Constant):
            for target in node.targets:
                if (
                    isinstance(target, ast.Subscript)
                    and isinstance(target.slice, ast.Constant)
                    and target.slice.value == "state"
                    and isinstance(node.value.value, str)
                ):
                    bypasses.append(node.value.lineno)
    assert not bypasses, f"restart state literal bypassed RestartState at lines {bypasses}"


def test_tmux_failure_reasons_are_producer_owned_and_doctor_projected(tmp_path: Path) -> None:
    manager = TmuxRuntimeManager(runtime_dir=tmp_path / "tmux")
    reasons = manager.install_failure_reasons()
    assert "tmux_install_missing_binary" in reasons
    assert "xattr_failed" in reasons

    for reason in reasons:
        key = cli._doctor_managed_reason_key(reason)
        assert key is not None, f"Doctor has no display projection for {reason}"
        for language in ("en", "zh"):
            detail = cli._doctor_managed_failure_detail("tmux", {"reason": reason}, language)
            assert detail
            assert reason not in detail


@pytest.mark.parametrize(
    ("reason", "english_marker", "chinese_marker"),
    [
        (
            "tmux_install_missing_binary",
            "archive did not contain its binary",
            "归档不包含其二进制文件",
        ),
        (
            "xattr_failed",
            "metadata could not be updated",
            "无法更新 tmux 二进制元数据",
        ),
    ],
)
def test_tmux_actual_failure_spellings_render_in_both_languages(
    reason: str,
    english_marker: str,
    chinese_marker: str,
) -> None:
    result = {"ok": False, "reason": reason}

    english = cli._doctor_managed_failure_detail("tmux", result, "en")
    chinese = cli._doctor_managed_failure_detail("tmux", result, "zh")

    assert english_marker in english
    assert chinese_marker in chinese
    assert reason not in english
    assert reason not in chinese
    assert result["reason"] == reason


@pytest.mark.parametrize(
    ("language", "integrity", "message_marker", "action_marker"),
    [
        ("en", IntegrityResult(ok=True, checked_files=7), "files are intact (7 checked)", None),
        ("zh", IntegrityResult(ok=True, checked_files=7), "文件完整（已检查 7 个）", None),
        (
            "en",
            IntegrityResult(ok=False, checked_files=7, failures=("bad/path.py",)),
            "integrity check failed: bad/path.py",
            "Rerun the Avibe installer",
        ),
        (
            "zh",
            IntegrityResult(ok=False, checked_files=7, failures=("bad/path.py",)),
            "完整性检查失败：bad/path.py",
            "重新运行 Avibe 安装器",
        ),
    ],
)
def test_package_integrity_doctor_items_are_localized(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    language: str,
    integrity: IntegrityResult,
    message_marker: str,
    action_marker: str | None,
) -> None:
    site_packages = tmp_path / "site-packages"
    (site_packages / "avibe_os-1.0.dist-info").mkdir(parents=True)
    active_vibe = (Path.home() / ".local" / "bin" / "vibe").resolve()
    monkeypatch.setattr(cli, "_path_entries_for_executable", lambda _name: [active_vibe])
    monkeypatch.setattr(cli, "_uv_tool_site_packages_for_vibe", lambda _path: [site_packages])
    monkeypatch.setattr(cli, "_is_uv_tool_editable", lambda _path: False)
    monkeypatch.setattr(cli, "_current_sqlite_revision", lambda: None)
    monkeypatch.setattr(install_integrity, "verify_site_packages", lambda _path: integrity)

    item = next(
        item
        for item in cli._local_cli_installation_items(language=language)
        if item.get("code") == "installation.package_integrity"
    )

    assert item["status"] == ("pass" if integrity.ok else "fail")
    assert message_marker in item["message"]
    if action_marker is None:
        assert "action" not in item
    else:
        assert action_marker in item["action"]


@pytest.mark.parametrize(
    ("language", "state_marker", "field_markers"),
    [
        ("en", "state=error", ("error=disk full", "trigger=upgrade", "job_id=job-1", "log=/tmp/restart.log")),
        ("zh", "状态=错误", ("错误=disk full", "触发来源=upgrade", "任务 ID=job-1", "日志=/tmp/restart.log")),
    ],
)
def test_restart_failure_summary_localizes_labels_and_preserves_raw_payload(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    language: str,
    state_marker: str,
    field_markers: tuple[str, ...],
) -> None:
    payload = {
        "ok": False,
        "state": RestartState.ERROR.value,
        "error": "disk\nfull",
        "trigger": "upgrade",
        "job_id": "job-1",
        "log_path": "/tmp/restart.log",
    }
    original = dict(payload)
    status_path = tmp_path / "restart.json"
    status_path.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(vibe.runtime, "get_restart_status_path", lambda: status_path)
    monkeypatch.setattr(vibe.runtime, "read_json", lambda _path: payload)
    monkeypatch.setattr(vibe.runtime, "verified_service_running", lambda: False)

    item = cli._restart_state_items(language=language)[0]

    assert item["code"] == "runtime.restart_failed"
    assert state_marker in item["message"]
    assert all(marker in item["message"] for marker in field_markers)
    assert payload == original
    if language == "zh":
        assert "state=error" not in item["message"]


@pytest.mark.parametrize(("language", "missing_marker"), [("en", "missing"), ("zh", "缺失")])
def test_service_pid_sentinel_is_localized_only_at_rendering_boundary(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    language: str,
    missing_marker: str,
) -> None:
    monkeypatch.setattr(cli.paths, "get_runtime_pid_path", lambda: tmp_path / "absent.pid")
    monkeypatch.setattr(vibe.runtime, "resolve_service_owner_pid", lambda **_kwargs: 4242)
    monkeypatch.setattr(vibe.runtime, "service_lock_holder_pid", lambda: 4242)
    monkeypatch.setattr(vibe.runtime, "read_status", lambda: {"service_pid": None})

    items = cli._service_lifecycle_items(language=language, detect_extra_processes=False)

    mismatch_codes = {
        "runtime.service_pidfile_mismatch",
        "runtime.status_pid_mismatch",
    }
    mismatches = [item for item in items if item.get("code") in mismatch_codes]
    assert {item["code"] for item in mismatches} == mismatch_codes
    assert all(missing_marker in item["message"] for item in mismatches)
    if language == "zh":
        assert all("missing" not in item["message"] for item in mismatches)


@pytest.mark.parametrize(
    ("language", "attempt_marker"),
    [("en", "after 3 attempts"), ("zh", "经过 3 次尝试")],
)
def test_dependency_attempt_copy_reports_total_attempts(language: str, attempt_marker: str) -> None:
    item = t(
        "doctor.item.dependencyHttpErrorRetried",
        language,
        label="tmux",
        status=503,
        attempts=3,
        url="https://example.test/tmux.tgz",
    )
    repair = t("doctor.repair.dependencyDownloadNetwork", language, attempts=3)

    assert attempt_marker in item
    assert ("3 attempts" if language == "en" else "3 次尝试") in repair
    if language == "zh":
        assert "重试 3 次" not in item
        assert "已重试 3 次" not in repair


def test_restart_recovery_action_preserves_branch_semantics_in_both_languages() -> None:
    english = t("doctor.action.restartFailed", "en")
    chinese = t("doctor.action.restartFailed", "zh")

    assert "stops a process holding no lock and brings the service up" in english
    assert "if the failed process holds the lock itself, and then repeat the start above" in english
    assert "停止未持有锁的进程并启动服务" in chinese
    assert "若失败进程持有锁，则运行 `vibe stop`，然后重试上述启动命令" in chinese


def test_doctor_dependency_status_stays_machine_data_and_out_of_sentence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        vibe.api,
        "dependencies_status",
        lambda **_kwargs: {
            "deps": [
                {"id": "askill", "required": True, "installed": False, "status": "missing"},
                {"id": "avault", "required": True, "installed": False, "status": "error"},
                {
                    "id": "tmux",
                    "required": False,
                    "installed": False,
                    "status": "upgrade_required",
                },
            ]
        },
    )
    monkeypatch.setattr(vibe.api, "askill_auto_install_supported", lambda: True)

    items = cli._managed_dependencies_doctor_items(language="zh", deep=False)

    expected = {
        "dependencies.askill.not_ready": "missing",
        "dependencies.avault.not_ready": "error",
        "dependencies.tmux.not_ready": "upgrade_required",
    }
    for code, raw_status in expected.items():
        item = next(item for item in items if item.get("code") == code)
        assert item["dependency_status"] == raw_status
        assert raw_status not in item["message"]
    assert all("尚未就绪" in item["message"] for item in items if item.get("code") in expected)


def test_doctor_ready_and_unsupported_dependencies_keep_stable_codes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        vibe.api,
        "dependencies_status",
        lambda **_kwargs: {
            "deps": [
                {"id": "askill", "required": True, "installed": True, "status": "ready", "version": "1.0"},
                {"id": "avault", "required": False, "installed": False, "status": "unsupported"},
            ]
        },
    )
    items = cli._managed_dependencies_doctor_items(language="en", deep=False)

    ready = next(item for item in items if item.get("code") == "dependencies.askill.ready")
    unsupported = next(item for item in items if item.get("code") == "dependencies.avault.platform_unsupported")
    assert ready["status"] == "pass"
    assert unsupported["status"] == "warn"
    assert "dependency_reason" not in ready
    assert "dependency_required" not in unsupported


@pytest.mark.parametrize(
    ("probe_reason", "label_marker", "english_label"),
    [
        ("runtime_manifest_download_failed", "Show Runtime 清单", "Show Runtime manifest"),
        ("runtime_archive_download_failed", "Show Runtime 归档", "Show Runtime archive"),
    ],
)
def test_show_runtime_download_labels_are_localized(
    monkeypatch: pytest.MonkeyPatch,
    probe_reason: str,
    label_marker: str,
    english_label: str,
) -> None:
    from types import SimpleNamespace

    manager = SimpleNamespace(
        status=lambda: {
            "provider": "manifest-cache",
            "platform": "darwin-arm64",
            "manifest": {"runtime_version": "test"},
            "archive": {"name": "show-runtime.tgz"},
            "explicit_command": None,
            "node_available": True,
        },
        probe_archive_reachability=lambda: {
            "ok": False,
            "checked": True,
            "reason": probe_reason,
            "download_error": {"kind": "http", "http_status": 503, "attempts": 2},
        },
        archive_cache_status=lambda: None,
    )
    monkeypatch.setattr("core.show_runtime.ShowRuntimeManager", lambda **kwargs: manager)

    items = cli._show_runtime_doctor_items(language="zh", deep=True)
    message = "\n".join(item["message"] for item in items)
    assert label_marker in message
    assert english_label not in message


def test_doctor_uses_real_chinese_path_and_stable_code(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(cli.paths.AVIBE_HOME_ENV, "/tmp/avibe-doctor-home")
    rendered: dict[str, list[dict]] = {}
    for language in ("en", "zh"):
        rendered[language] = cli._home_migration_items(language=language)

    items = rendered["zh"]

    assert items[0]["code"] == "runtime.explicit_home"
    assert "已显式设置" in items[0]["message"]
    assert "runtime.explicit_home" not in items[0]["message"]
    assert [item["code"] for item in rendered["en"]] == [item["code"] for item in rendered["zh"]]


def test_doctor_projects_nested_repair_details_and_missing_payload_values(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repaired = cli._repair_managed_dependency(
        "avault",
        lambda force: {
            "ok": True,
            "changed": True,
            "version": "0.1.6",
            "message": "English installer completed",
        },
    )
    assert "English installer completed" not in repaired["message"]
    assert "0.1.6" in repaired["message"]
    assert "avault repair completed" in repaired["message"]

    failures = [
        (
            "askill",
            {
                "ok": False,
                "reason": "askill_platform_unsupported",
                "platform": "Windows ARM64",
                "message": "no askill build for Windows ARM64",
            },
            "No askill build is published for this platform.",
        ),
        (
            "avault",
            {
                "ok": False,
                "reason": "avault_checksum_mismatch",
                "expected_sha256": "expected",
                "actual_sha256": "actual",
                "message": "checksum verification failed",
            },
            "checksum verification failed (expected expected, got actual)",
        ),
    ]
    for target, result, marker in failures:
        failed = cli._repair_managed_dependency(target, lambda force, result=result: result)
        assert marker in failed["message"]
        assert result["reason"] not in failed["message"]

    download = cli._repair_managed_dependency(
        "git-runtime",
        lambda force: {
            "ok": False,
            "reason": "git_archive_download_failed",
            "download_error": {"kind": "dns", "attempts": 3},
            "message": "raw download copy",
        },
    )
    assert "DNS lookup failed after 3 attempts" in download["message"]
    assert "dns" not in download["message"]
    unknown_download = cli._repair_managed_dependency(
        "tmux",
        lambda force: {
            "ok": False,
            "reason": "tmux_archive_download_failed",
            "download_error": {"kind": "future-kind", "attempts": 1},
        },
    )
    assert "future-kind" not in unknown_download["message"]

    items: list[dict] = []
    cli._add_dependency_download_failure(
        items,
        {"kind": "timeout", "attempts": 2},
        label="avault",
        code_prefix="dependencies.avault.download",
        repair_target=None,
        language="zh",
    )
    assert "the selected dependency URL" not in items[0]["message"]
    assert "所选依赖 URL" in items[0]["message"]
    assert items[0]["download_kind"] == "timeout"

    from types import SimpleNamespace

    manager = SimpleNamespace(
        status=lambda: {
            "provider": "manifest-cache",
            "platform": None,
            "manifest": {"runtime_version": "test"},
            "archive": None,
            "explicit_command": None,
            "node_available": False,
        },
        archive_cache_status=lambda: None,
    )
    monkeypatch.setattr("core.show_runtime.ShowRuntimeManager", lambda **kwargs: manager)
    runtime_items = cli._show_runtime_doctor_items(language="zh")
    messages = "\n".join(item["message"] for item in runtime_items)
    assert "this platform" not in messages
    assert "当前平台" in messages


@pytest.fixture
def doctor_config(monkeypatch, tmp_path):
    config = v2_config.V2Config.default()
    config_path = tmp_path / "config.json"
    config_path.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(cli.paths, "get_config_path", lambda: config_path)
    monkeypatch.setattr(cli.paths, "get_runtime_doctor_path", lambda: tmp_path / "doctor.json")
    monkeypatch.setattr(v2_config.V2Config, "load", lambda *_args, **_kwargs: config)
    monkeypatch.setattr(cli, "_home_migration_items", lambda **_kwargs: [])
    monkeypatch.setattr(cli, "_service_lifecycle_items", lambda **_kwargs: [])
    monkeypatch.setattr(cli, "_service_install_family_items", lambda **_kwargs: [])
    monkeypatch.setattr(cli, "_restart_state_items", lambda **_kwargs: [])
    monkeypatch.setattr(cli, "_runtime_architecture_items", lambda **_kwargs: [])
    monkeypatch.setattr(cli, "_show_git_checkpoint_items", lambda **_kwargs: [])
    monkeypatch.setattr(cli, "_managed_dependencies_doctor_items", lambda **_kwargs: [])
    monkeypatch.setattr(cli, "_show_runtime_doctor_items", lambda **_kwargs: [])
    monkeypatch.setattr(cli, "_local_cli_installation_items", lambda **_kwargs: [])
    monkeypatch.setattr(vibe.api, "detect_cli", lambda *_args, **_kwargs: {})
    monkeypatch.setattr(
        cli.paths,
        "get_logs_dir",
        lambda: tmp_path / "logs",
    )
    monkeypatch.setattr(vibe.api, "get_vault_agent_status", lambda: {"supported": True, "running": False})
    monkeypatch.setattr(cli, "_stable_launcher_items", lambda **_kwargs: [])
    monkeypatch.setattr(cli, "_service_generation_items", lambda **_kwargs: [])
    monkeypatch.setattr(cli, "_scheduled_task_weekday_items", lambda **_kwargs: [])
    monkeypatch.setattr(cli, "_macos_login_session_doctor_items", lambda **_kwargs: [])
    monkeypatch.setattr(cli, "_agent_store", lambda: Mock(get_default_agent=lambda: None))
    return config


@pytest.fixture
def passive_doctor(doctor_config, monkeypatch, tmp_path):
    """Only the normal report (redirected outside AVIBE_HOME) may be written."""
    home = tmp_path / "doctor-home"
    monkeypatch.setenv("AVIBE_HOME", str(home))

    def run(language="en"):
        def forbidden(*args, **kwargs):
            pytest.fail("Doctor must not start processes, open credentials or create state")

        before = set(home.rglob("*"))
        with monkeypatch.context() as guard:
            guard.setattr("vibe.avault_agent.AvaultAgentManager.ensure_running", forbidden)
            guard.setattr("subprocess.Popen", forbidden)
            guard.setattr("os.mkdir", forbidden)
            guard.setattr("os.open", forbidden)
            guard.setattr(system_secrets, "read_snapshot", forbidden)
            guard.setattr(vibe.api, "avault_system_unseal", forbidden)
            result = cli._doctor(language=language)
        assert set(home.rglob("*")) == before
        assert any(i.get("code") == "vault.agent.not_running" for g in result["groups"] for i in g["items"])
        return result

    return run


@pytest.mark.parametrize("opencode_enabled", [False, True])
@pytest.mark.parametrize("install_kind", ["pip", "uv", "desktop"])
def test_doctor_checks_only_dependencies_owned_by_the_backend_or_install(
    monkeypatch, tmp_path, capsys, opencode_enabled, install_kind
):
    from tests.ui_server_test_helpers import csrf_headers
    from vibe.ui_server import app

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    monkeypatch.setenv("PATH", str(bin_dir))
    monkeypatch.delenv("AVIBE_DESKTOP_MANAGED_RUNTIME", raising=False)
    if install_kind == "uv":
        monkeypatch.setattr(sys, "executable", str(tmp_path / "uv/tools/avibe-os/bin/python"))
    elif install_kind == "desktop":
        monkeypatch.setattr(sys, "executable", str(tmp_path / "desktop/runtime/python/bin/python3"))

    config = v2_config.V2Config.default()
    config.language = "zh"
    config.runtime.default_cwd = str(tmp_path)
    config.agents.opencode.enabled = opencode_enabled
    config.agents.opencode.cli_path = str(bin_dir / "opencode")
    config.save()

    cli.cmd_doctor(SimpleNamespace(json=True))
    terminal_report = json.loads(capsys.readouterr().out)
    if install_kind == "desktop":
        monkeypatch.setenv("AVIBE_DESKTOP_MANAGED_RUNTIME", "1")
    client = app.test_client()
    response = client.post("/api/doctor", json={}, headers=csrf_headers(client))
    assert response.status_code == 200

    opencode_key = "agentCliMissing" if opencode_enabled else "agentDisabled"
    for language, report in (("en", terminal_report), ("zh", response.json())):
        items = [item for group in report["groups"] for item in group["items"]]
        opencode_message = t(
            f"doctor.item.{opencode_key}", language, agent="OpenCode", path=config.agents.opencode.cli_path,
        )
        [opencode] = [item for item in items if item["message"] == opencode_message]
        assert opencode["status"] == ("warn" if opencode_enabled else "pass")
        uv_warnings = [item["status"] for item in items if item["message"] == t("doctor.item.uvMissing", language)]
        assert uv_warnings == (["warn"] if install_kind == "uv" else [])


@pytest.mark.parametrize("language", ["en", "zh"])
@pytest.mark.parametrize(
    ("bot", "app"),
    [
        ("inline", "inline"), ("stored", "stored"), ("absent", "stored"),
        ("stored", "absent"), ("missing", "missing"), ("inline", "stored"),
        ("invalid", "stored"), ("stored", "denied"),
    ],
)
def test_doctor_slack_tokens(doctor_config, passive_doctor, monkeypatch, caplog, capsys, language, bot, app):
    caplog.set_level("DEBUG")
    config = doctor_config
    config.platforms.enabled = ["slack"]
    store = system_secrets.SystemSecretStore()
    monkeypatch.setattr(system_secrets, "_verify", lambda key, value: {})
    stored = {}
    for field, state, token in (
        ("bot_token", bot, "xoxb-doctor-private-bot"),
        ("app_token", app, "xapp-doctor-private-app"),
    ):
        if state == "inline":
            setattr(config.slack, field, token)
        elif state != "missing":
            stored[f"sys.im.slack.default.{field}"] = token

    prepared = store.prepare(stored)
    with store.publishing(None, config, prepared):
        for field, state in (("bot_token", bot), ("app_token", app)):
            key = f"sys.im.slack.default.{field}"
            if state == "absent":
                store.path(key, prepared[key].generation).unlink()
            elif state == "invalid":
                config.slack.bot_token_ref = "sys.im.discord.default.bot_token"
            elif state == "denied":
                denied = store.path(key, prepared[key].generation)
                lstat = Path.lstat

                def restricted(path):
                    if path == denied:
                        raise PermissionError("doctor-private-error")
                    return lstat(path)

                monkeypatch.setattr(Path, "lstat", restricted)
        result = passive_doctor(language)
    items = next(group["items"] for group in result["groups"] if group["name"] == "Slack")
    expected = [{"status": "pass", "message": t("doctor.item.slackTokenValid", language)}]
    for name, state in (("Bot", bot), ("App", app)):
        if state in ("inline", "stored"):
            expected.append({"status": "pass", "message": t(f"doctor.item.slack{name}Configured", language)})
        else:
            reason = "Missing" if state == "missing" else "NotFound"
            expected.append({
                "status": "warn",
                "message": t(f"doctor.item.slack{name}{reason}", language),
                "action": t(f"doctor.action.slack{name}Missing", language),
            })
    assert items == expected
    assert "doctor." not in json.dumps(items)
    assert result["summary"]["warn"] == sum(i["status"] == "warn" for g in result["groups"] for i in g["items"])
    saved = cli.paths.get_runtime_doctor_path().read_text()
    assert json.loads(saved) == result
    assert "doctor-private" not in saved + caplog.text + str(capsys.readouterr())


def test_doctor_skips_disabled_slack(doctor_config, passive_doctor, monkeypatch):
    doctor_config.platforms.enabled = ["discord"]
    doctor_config.slack.bot_token_ref = "sys.im.slack.default.bot_token"
    doctor_config.slack.bot_token_generation = "b" * 32
    monkeypatch.setattr(system_secrets.SystemSecretStore, "path", lambda *_: pytest.fail("disabled Slack lookup"))
    assert all(group["name"] != "Slack" for group in passive_doctor()["groups"])


@pytest.mark.parametrize(
    ("platform", "owner", "field"),
    [
        ("discord", v2_config.DiscordConfig, "bot_token"),
        ("lark", v2_config.LarkConfig, "app_secret"),
        ("wechat", v2_config.WeChatConfig, "bot_token"),
        ("telegram", v2_config.TelegramConfig, "bot_token"),
    ],
)
def test_doctor_leaves_unchecked_platforms_alone(doctor_config, passive_doctor, monkeypatch, platform, owner, field):
    config = doctor_config
    config.platforms.enabled = ["slack", platform]
    section = owner()
    setattr(config, platform, section)
    config.slack.bot_token_ref = "sys.im.slack.default.bot_token"
    config.slack.bot_token_generation = "b" * 32
    reads = []

    path = system_secrets.SystemSecretStore.path

    def record_path(store, key, generation):
        reads.append(key)
        return path(store, key, generation)

    monkeypatch.setattr(system_secrets.SystemSecretStore, "path", record_path)
    baseline = passive_doctor()
    reads.clear()
    setattr(section, field + "_ref", f"sys.im.{platform}.default.{field}")
    setattr(section, field + "_generation", "a" * 32)
    assert passive_doctor() == baseline
    assert reads == ["sys.im.slack.default.bot_token"]


@pytest.mark.parametrize(
    ("shape", "expected_key"),
    [
        ("requests_unavailable", "tunnelQualityRequestsUnavailable"),
        ("latency", "tunnelQualityLatency"),
        ("rtt_unavailable", "tunnelQualityRttUnavailable"),
        ("rtt", "tunnelQualityRtt"),
    ],
)
def test_doctor_tunnel_quality_projects_every_finite_value(
    monkeypatch: pytest.MonkeyPatch,
    doctor_config: v2_config.V2Config,
    shape: str,
    expected_key: str,
) -> None:
    doctor_config.language = "zh"
    doctor_config.remote_access.vibe_cloud.enabled = True
    monkeypatch.setattr(
        "vibe.remote_access.status",
        lambda _config: {
            "running": True,
            "tunnel_quality": {
                "state": "degraded",
                "grade": "poor",
                "protocol": "quic",
                "sampled_at": datetime.now(timezone.utc).isoformat(),
                **(
                    {
                        "request_path": {
                            "status": "unavailable",
                            "confidence": "high",
                            "success_count": 0,
                            "sample_count": 4,
                        }
                    }
                    if shape == "requests_unavailable"
                    else {
                        "request_path": {
                            "status": "ok",
                            "confidence": "high",
                            "success_count": 4,
                            "sample_count": 4,
                            "latency_ms": {"p95": 100, "p99": 200},
                            "slow_request_rate": {"over_1000_ms": 0.25},
                        }
                    }
                    if shape == "latency"
                    else {"rtt_ms": {"median": 10, "max": 20}}
                    if shape == "rtt"
                    else {}
                ),
            },
        },
    )
    monkeypatch.setattr(
        "vibe.remote_access.tunnel_quality.request_path_has_usable_latency",
        lambda request_path: bool(request_path and request_path.get("latency_ms")),
    )
    result = cli._doctor(language="zh")
    remote_group = next(group for group in result["groups"] if group["name"] == t("doctor.group.remoteAccess", "zh"))
    shape_marker = {
        "tunnelQualityRequestsUnavailable": "远程请求不可用",
        "tunnelQualityLatency": "远程请求 P95",
        "tunnelQualityRttUnavailable": "没有边缘 RTT",
        "tunnelQualityRtt": "边缘 RTT 中位数",
    }[expected_key]
    item = next(item for item in remote_group["items"] if shape_marker in item["message"])
    assert "降级" in item["message"]
    assert item["tunnel_state"] == "degraded"
    assert item["tunnel_grade"] == "poor"
    assert item["tunnel_protocol"] == "quic"
    if expected_key != "tunnelQualityRttUnavailable":
        assert "较差" in item["message"]
    if expected_key != "tunnelQualityRtt":
        assert "QUIC" in item["message"]


@pytest.mark.parametrize(
    ("value_type", "values"),
    [
        ("state", ("healthy", "degraded", "recovering", "unknown")),
        ("grade", ("good", "fair", "poor", "critical", "unknown")),
        ("protocol", ("quic", "http2", "unknown")),
    ],
)
def test_doctor_tunnel_display_projection_covers_producer_enums(
    value_type: str,
    values: tuple[str, ...],
) -> None:
    expected = {
        "state": ("健康", "降级", "恢复中", "未知"),
        "grade": ("良好", "一般", "较差", "严重", "未知"),
        "protocol": ("QUIC", "HTTP/2", "未知"),
    }[value_type]
    for raw_value, localized_value in zip(values, expected):
        assert cli._doctor_tunnel_display_value(raw_value, value_type, "zh") == localized_value


def test_managed_repair_failure_contract_has_structured_identity(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(vibe.api, "resolve_cli_path", lambda _binary: None)
    monkeypatch.setattr(vibe.api, "_configured_avault_cli_path", lambda: "avault")
    monkeypatch.setattr("platform.system", lambda: "FreeBSD")
    monkeypatch.setattr("platform.machine", lambda: "riscv64")
    producer_failures = {
        "askill": vibe.api.install_askill(),
        "avault": vibe.api.install_avault(),
    }
    from core.git_runtime import GitRuntimeManager
    producer_failures.update(
        {
            "tmux": TmuxRuntimeManager(runtime_dir=tmp_path / "tmux")._failure(
                "tmux_archive_unavailable"
            ),
            "git-runtime": GitRuntimeManager(runtime_dir=tmp_path / "git")._failure("git_archive_unavailable"),
        }
    )
    for target, result in producer_failures.items():
        assert result.get("ok") is False
        assert result.get("reason") or result.get("download_error")
        repaired = cli._repair_managed_dependency(target, lambda force, result=result: result)
        assert repaired["status"] == "failed"
        assert repaired["reason"] == result["reason"]
        assert "message" in repaired and repaired["message"]
