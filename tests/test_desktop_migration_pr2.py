"""Tests for CLI-to-Desktop migration PR 2:

1. Limit #10 Windows default-home ownership verification in
   ``vibe.runtime._process_home_matches_current`` and the Rust verifier script.
2. Managed-mode ``vibe stop`` refusal (option b) in plain terminals and Agent
   shells, with en/zh strings locked in ``tests/fixtures/desktop_i18n_locked_copy.json``,
   while Desktop's own ``--expect-runtime-id`` (tray) and
   ``--expect-runtime-id --current-home`` (rollback) stops keep working.
3. ``install.sh`` and ``install.ps1`` recognition of Desktop's
   ``AVIBE_DESKTOP_TRAMPOLINE_V1`` trampoline on reinstall and uninstall.
4. ``vibe start`` and ``vibe restart`` behavior in managed mode through the
   trampoline.
"""

from __future__ import annotations

import json
import os
import re
import stat
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from config import paths  # noqa: E402
from vibe import cli, runtime  # noqa: E402

RUNTIME_ID = "a" * 64
OTHER_ID = "b" * 64


def load_locked_copy() -> dict[str, str]:
    manifest = json.loads((REPO_ROOT / "tests/fixtures/desktop_i18n_locked_copy.json").read_text(encoding="utf-8"))
    return {entry["id"]: entry["expected"] for entry in manifest["entries"]}


def _extract_verify_origin_owner_script() -> str:
    launcher_rs = (REPO_ROOT / "desktop/runtime-host/src/launcher.rs").read_text(encoding="utf-8")
    match = re.search(
        r"pub\(crate\) const VERIFY_ORIGIN_OWNER_SCRIPT: &str = concat!\((.*?)\n\);",
        launcher_rs,
        re.DOTALL,
    )
    assert match is not None, "VERIFY_ORIGIN_OWNER_SCRIPT not found in launcher.rs"
    parts = re.findall(r'"((?:\\.|[^"\\])*)"', match.group(1))
    return "".join(json.loads(f'"{part}"') for part in parts)


class _FakeProcess:
    def __init__(self, pid: int, env: dict[str, str]):
        self.pid = pid
        self._env = env

    def environ(self) -> dict[str, str]:
        return dict(self._env)


# ---------------------------------------------------------------------------
# 1. Windows default-home ownership verification (Limit #10)
# ---------------------------------------------------------------------------


def test_process_home_matches_current_recognizes_windows_userprofile_without_home_or_avibe_home(
    monkeypatch, tmp_path
):
    """PowerShell/cmd services carry USERPROFILE without HOME or AVIBE_HOME."""
    user_profile = tmp_path / "Users" / "Alice"
    avibe_home = user_profile / ".avibe"
    avibe_home.mkdir(parents=True)
    other_profile = tmp_path / "Users" / "Bob"
    (other_profile / ".avibe").mkdir(parents=True)

    monkeypatch.setattr(paths, "get_vibe_remote_dir", lambda: avibe_home)

    # Matching Windows process with USERPROFILE only (no HOME, no AVIBE_HOME)
    win_proc = _FakeProcess(1001, {"USERPROFILE": str(user_profile)})
    assert runtime._process_home_matches_current(win_proc, require_marker=False, is_windows=True) is True

    # Case-insensitive Windows env key (`userprofile`)
    lower_proc = _FakeProcess(1002, {"userprofile": str(user_profile)})
    assert runtime._process_home_matches_current(lower_proc, require_marker=False, is_windows=True) is True

    # Legacy `.vibe_remote` under USERPROFILE also matches when current_home points there
    legacy_home = user_profile / ".vibe_remote"
    legacy_home.mkdir()
    monkeypatch.setattr(paths, "get_vibe_remote_dir", lambda: legacy_home)
    assert runtime._process_home_matches_current(win_proc, require_marker=False, is_windows=True) is True

    # Reset current_home to `.avibe` and verify HOMEDRIVE + HOMEPATH fallback
    monkeypatch.setattr(paths, "get_vibe_remote_dir", lambda: avibe_home)
    drive_proc = _FakeProcess(1003, {"HOMEDRIVE": "", "HOMEPATH": str(user_profile)})
    assert runtime._process_home_matches_current(drive_proc, require_marker=False, is_windows=True) is True

    # Different Windows user profile -> False
    other_proc = _FakeProcess(1004, {"USERPROFILE": str(other_profile)})
    assert runtime._process_home_matches_current(other_proc, require_marker=False, is_windows=True) is False

    # POSIX must NOT fall back to USERPROFILE
    assert runtime._process_home_matches_current(win_proc, require_marker=False, is_windows=False) is None


def test_verify_origin_owner_script_end_to_end_with_real_runtime_windows_userprofile(tmp_path):
    """Runs the real VERIFY_ORIGIN_OWNER_SCRIPT against vibe.runtime under Windows USERPROFILE."""
    script = _extract_verify_origin_owner_script()
    user_a = tmp_path / "Users" / "Alice"
    home_a = user_a / ".avibe"
    home_a.mkdir(parents=True)
    user_b = tmp_path / "Users" / "Bob"
    (user_b / ".avibe").mkdir(parents=True)

    harness = (
        "import os, sys, types\n"
        f"sys.path.insert(0, {str(REPO_ROOT)!r})\n"
        "from config import paths\n"
        "from vibe import runtime\n"
        "import psutil\n"
        "target_home = os.environ['TEST_TARGET_HOME']\n"
        "proc_profile = os.environ['TEST_PROC_USERPROFILE']\n"
        "runtime._is_windows_env = lambda: True\n"
        "paths.get_vibe_remote_dir = lambda: __import__('pathlib').Path(target_home)\n"
        "runtime.service_instance_lock_available = lambda: (False, 4242)\n"
        "runtime.pid_alive = lambda pid: pid == 4242\n"
        "runtime._read_pid_file = lambda _p: None\n"
        "class _Addr:\n"
        "    def __init__(self, ip, port): self.ip, self.port = ip, port\n"
        "class _Conn:\n"
        "    def __init__(self, ip, port, pid):\n"
        "        self.status = psutil.CONN_LISTEN\n"
        "        self.laddr = _Addr(ip, port)\n"
        "        self.pid = pid\n"
        "class _Proc:\n"
        "    def __init__(self, pid):\n"
        "        if pid != 4242: raise psutil.NoSuchProcess(pid)\n"
        "        self.pid = pid\n"
        "    def ppid(self): return 1\n"
        "    def environ(self): return {'USERPROFILE': proc_profile}\n"
        "    def net_connections(self, kind='tcp'): return [_Conn('127.0.0.1', 5123, 4242)]\n"
        "psutil.Process = _Proc\n"
        "psutil.net_connections = lambda kind='tcp': [_Conn('127.0.0.1', 5123, 4242)]\n"
        + script
    )

    # Matching USERPROFILE (no HOME, no AVIBE_HOME in process env) -> exits 0!
    ok = subprocess.run(
        [sys.executable, "-c", harness],
        env={
            **os.environ,
            "AVIBE_VERIFY_HOST": "127.0.0.1",
            "AVIBE_VERIFY_PORT": "5123",
            "TEST_TARGET_HOME": str(home_a),
            "TEST_PROC_USERPROFILE": str(user_a),
        },
        capture_output=True,
        text=True,
        check=False,
    )
    assert ok.returncode == 0, f"stderr={ok.stderr}"

    # Different USERPROFILE -> exits non-zero (fail closed)!
    mismatch = subprocess.run(
        [sys.executable, "-c", harness],
        env={
            **os.environ,
            "AVIBE_VERIFY_HOST": "127.0.0.1",
            "AVIBE_VERIFY_PORT": "5123",
            "TEST_TARGET_HOME": str(home_a),
            "TEST_PROC_USERPROFILE": str(user_b),
        },
        capture_output=True,
        text=True,
        check=False,
    )
    assert mismatch.returncode != 0


# ---------------------------------------------------------------------------
# 2. Managed-mode `vibe stop` refusal (Option b) + Desktop stops unchanged
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("surface", ["plain_terminal", "agent_shell"])
@pytest.mark.parametrize("language", ["en", "zh"])
def test_managed_mode_vibe_stop_refuses_plain_terminal_and_agent_shell(
    monkeypatch, tmp_path, capsys, surface, language
):
    locked = load_locked_copy()
    expected = locked[f"desktopRuntime.stopRefused.{language}"]

    config_path = tmp_path / "config" / "config.json"
    config_path.parent.mkdir(parents=True)
    config_path.write_text(json.dumps({"language": language}), encoding="utf-8")
    monkeypatch.setattr(paths, "get_config_path", lambda: config_path)

    monkeypatch.setenv("AVIBE_DESKTOP_MANAGED_RUNTIME", "1")
    monkeypatch.setenv("AVIBE_DESKTOP_RUNTIME_ID", RUNTIME_ID)
    if surface == "agent_shell":
        monkeypatch.setenv("AVIBE_DESKTOP_SHELL", "1")
    else:
        monkeypatch.delenv("AVIBE_DESKTOP_SHELL", raising=False)

    stop_calls: list[str] = []
    monkeypatch.setattr(runtime, "stop_service", lambda **kw: stop_calls.append("service") or True)
    monkeypatch.setattr(runtime, "stop_ui", lambda **kw: stop_calls.append("ui") or True)

    rc = cli.cmd_stop()

    assert rc != 0
    assert rc == 3
    assert stop_calls == [], "managed-mode refusal must never stop service or UI"
    err_lines = [line for line in capsys.readouterr().err.splitlines() if line.strip()]
    assert err_lines[-1] == expected


def test_desktop_tray_stop_and_home_scoped_rollback_stop_still_work_in_managed_mode(
    monkeypatch, tmp_path
):
    monkeypatch.setenv("AVIBE_DESKTOP_MANAGED_RUNTIME", "1")
    monkeypatch.setenv("AVIBE_DESKTOP_RUNTIME_ID", RUNTIME_ID)
    monkeypatch.setattr(paths, "get_runtime_pid_path", lambda: tmp_path / "vibe.pid")
    monkeypatch.setattr(paths, "get_runtime_ui_pid_path", lambda: tmp_path / "vibe-ui.pid")
    monkeypatch.setattr(cli, "_write_status", lambda *_a, **_kw: None)
    monkeypatch.setattr(cli, "_stop_opencode_server", lambda *_a, **_kw: False)

    # 1. Desktop tray stop (`--expect-runtime-id <id>`) routes to `_stop_expected_desktop_runtime`
    tray_called: list[str] = []
    monkeypatch.setattr(cli, "_stop_expected_desktop_runtime", lambda rid: tray_called.append(rid) or 0)
    assert cli.cmd_stop(expect_runtime_id=RUNTIME_ID) == 0
    assert tray_called == [RUNTIME_ID]

    # 2. Desktop home-scoped rollback stop (`--expect-runtime-id <id> --current-home`)
    #    bypasses managed-mode refusal and calls home-scoped `stop_service` + `stop_ui`
    #    with provenance pinned to `{RUNTIME_ID}` (never calling bundle-wide `_stop_expected_desktop_runtime`).
    tray_called.clear()
    seen_provenance: list[frozenset[str]] = []
    monkeypatch.setattr(runtime, "desktop_provenance_refusal", lambda **_kw: None)
    monkeypatch.setattr(
        runtime,
        "stop_service",
        lambda *, runtime_ids=frozenset(), **_kw: seen_provenance.append(runtime_ids) or True,
    )
    monkeypatch.setattr(
        runtime,
        "stop_ui",
        lambda *, runtime_ids=frozenset(), **_kw: seen_provenance.append(runtime_ids) or True,
    )
    monkeypatch.setattr(runtime, "desktop_service_lock_presence", lambda **_kw: runtime.DesktopRuntimePresence.ABSENT)
    monkeypatch.setattr("vibe.desktop_backends.reap_abandoned_desktop_backend_installs", lambda *_a: True)

    assert cli.cmd_stop(expect_runtime_id=RUNTIME_ID, current_home=True) == 0
    assert tray_called == [], "home-scoped stop must never call bundle-wide _stop_expected_desktop_runtime"
    assert seen_provenance == [frozenset({RUNTIME_ID}), frozenset({RUNTIME_ID})]

    # 3. Mismatched `expect_runtime_id` under `--current-home` refuses with exit 3 and stops nothing.
    seen_provenance.clear()
    assert cli.cmd_stop(expect_runtime_id=OTHER_ID, current_home=True) == 3
    assert seen_provenance == []


def test_cli_stop_parser_routes_current_home_flag(monkeypatch):
    calls: list[dict[str, object]] = []
    monkeypatch.setattr(cli.sys, "argv", ["vibe", "stop", "--expect-runtime-id", RUNTIME_ID, "--current-home"])
    monkeypatch.setattr(cli, "cache_running_vibe_path", lambda: None)
    monkeypatch.setattr(cli, "cmd_stop", lambda **kwargs: calls.append(kwargs) or 0)

    with pytest.raises(SystemExit) as exited:
        cli.main()

    assert exited.value.code == 0
    assert calls == [{"expect_runtime_id": RUNTIME_ID, "current_home": True}]


# ---------------------------------------------------------------------------
# 3. install.sh & install.ps1 Desktop trampoline recognition
# ---------------------------------------------------------------------------


@pytest.mark.skipif(os.name == "nt", reason="POSIX shell test")
def test_install_sh_recognizes_desktop_trampoline_on_reinstall_and_uninstall(tmp_path):
    install_sh = REPO_ROOT / "install.sh"
    trampoline_dir = tmp_path / "bin"
    trampoline_dir.mkdir()
    trampoline = trampoline_dir / "vibe"
    trampoline.write_text(
        "#!/bin/sh\n# AVIBE_DESKTOP_TRAMPOLINE_V1\n# Managed by Avibe Desktop.\nexit 0\n",
        encoding="utf-8",
    )
    trampoline.chmod(trampoline.stat().st_mode | stat.S_IXUSR)

    # A symlink to the trampoline must NOT be treated as a desktop trampoline
    link_dir = tmp_path / "link-bin"
    link_dir.mkdir()
    link_vibe = link_dir / "vibe"
    link_vibe.symlink_to(trampoline)

    # An unrecognized foreign script must NOT be treated as reusable
    other_dir = tmp_path / "other-bin"
    other_dir.mkdir()
    other_vibe = other_dir / "vibe"
    other_vibe.write_text("#!/bin/sh\necho other-tool\n", encoding="utf-8")
    other_vibe.chmod(other_vibe.stat().st_mode | stat.S_IXUSR)

    # Load only the function definitions from install.sh (stopping before `main "$@"`)
    script_lines = install_sh.read_text(encoding="utf-8").splitlines()
    trimmed = "\n".join(line for line in script_lines if line.strip() != 'main "$@"')
    probe = tmp_path / "probe.sh"
    probe.write_text(
        trimmed
        + "\n"
        + f'AVIBE_RUNTIME_HOME="{tmp_path / ".avibe"}"\n'
        + f'is_desktop_trampoline "{trampoline}" || exit 11\n'
        + f'is_reusable_launcher "{trampoline}" || exit 12\n'
        + f'launcher_destination_is_available "{trampoline_dir}" || exit 13\n'
        + f'if is_desktop_trampoline "{link_vibe}"; then exit 14; fi\n'
        + f'if is_desktop_trampoline "{other_vibe}"; then exit 15; fi\n'
        + f'if launcher_destination_is_available "{other_dir}"; then exit 16; fi\n'
        + f'ORIGINAL_PATH="{trampoline_dir}"\n'
        + 'report_remaining_vibe\n',
        encoding="utf-8",
    )

    res = subprocess.run(["bash", str(probe)], capture_output=True, text=True, check=False)
    assert res.returncode == 0, f"rc={res.returncode} stdout={res.stdout!r} stderr={res.stderr!r}"
    assert "Avibe Desktop's vibe launcher remains" in res.stdout


def test_install_ps1_recognizes_desktop_trampoline_on_reinstall_and_uninstall():
    ps1 = (REPO_ROOT / "install.ps1").read_text(encoding="utf-8")
    assert "function Test-DesktopTrampoline" in ps1
    assert "rem AVIBE_DESKTOP_TRAMPOLINE_V1" in ps1
    assert "if ($item.LinkType)" in ps1
    assert 'if (Test-DesktopTrampoline $desktopTrampoline)' in ps1
    assert "Avibe Desktop's vibe launcher remains" in ps1


# ---------------------------------------------------------------------------
# 4. Managed-mode `vibe start` and `vibe restart` behavior through trampoline
# ---------------------------------------------------------------------------


def test_managed_mode_vibe_restart_schedules_restart_and_refuses_foreign_runtime(monkeypatch, capsys):
    monkeypatch.setenv("AVIBE_DESKTOP_MANAGED_RUNTIME", "1")
    monkeypatch.setenv("AVIBE_DESKTOP_RUNTIME_ID", RUNTIME_ID)
    monkeypatch.setattr(runtime, "offline_maintenance_holds_service_lock", lambda: False)

    # Matching Desktop Runtime -> schedules restart cleanly (exit 0)
    monkeypatch.setattr(cli, "_desktop_provenance_refused", lambda *_a, **_kw: False)
    monkeypatch.setattr(cli, "cache_running_vibe_path", lambda: "/tmp/runtime/bin/vibe")
    monkeypatch.setattr(
        "vibe.restart_supervisor.schedule_restart",
        lambda **kw: {"job_id": "job123456789", "handed_over": False, **kw},
    )
    assert cli.cmd_restart() == 0
    out = capsys.readouterr().out
    assert "Restart scheduled." in out
    assert "Job ID: job123456789" in out

    # Foreign Desktop Runtime -> refuses cleanly (exit 3)
    monkeypatch.setattr(cli, "_desktop_provenance_refused", lambda *_a, **_kw: True)
    assert cli.cmd_restart() == 3


def test_managed_mode_vibe_start_reuses_own_runtime_and_refuses_foreign_runtime(monkeypatch, capsys):
    monkeypatch.setenv("AVIBE_DESKTOP_MANAGED_RUNTIME", "1")
    monkeypatch.setenv("AVIBE_DESKTOP_RUNTIME_ID", RUNTIME_ID)

    # Own Runtime serving -> `_handover_superseded_desktop_runtime(allowed=False)` returns 0 (reuse!)
    monkeypatch.setattr(
        "vibe.internal_client.health_identity_sync",
        lambda: {"desktop_runtime_id": RUNTIME_ID},
    )
    assert cli._handover_superseded_desktop_runtime(allowed=False) == 0

    # Foreign Desktop Runtime serving -> refuses with exit 3 without stopping anything!
    monkeypatch.setattr(
        "vibe.internal_client.health_identity_sync",
        lambda: {"desktop_runtime_id": OTHER_ID},
    )
    assert cli._handover_superseded_desktop_runtime(allowed=False) == 3
    err = capsys.readouterr().err
    assert "Another desktop-managed Avibe Runtime is running here" in err
