"""Tests for CLI-to-Desktop migration PR 2 (macOS-only take-over in 3.2.15):

1. POSIX default-home ownership verification in
   ``vibe.runtime._process_home_matches_current`` matching
   ``config.paths.get_vibe_remote_dir()`` precedence unambiguously.
2. Cross-platform managed-mode ``vibe stop`` refusal (Option b, English CLI
   stderr regardless of ``config.language``, macOS + Windows strings locked in
   ``tests/fixtures/desktop_i18n_locked_copy.json``), target-provenance
   enforcement (script CLI vs managed target and trampoline vs script target),
   and distinct Desktop-only ``vibe desktop stop-home --expect-runtime-id``.
3. ``install.sh`` recognition of Desktop's ``AVIBE_DESKTOP_TRAMPOLINE_V1``
   trampoline on reinstall/uninstall, including end-to-end reinstall over a
   trampoline and TOCTOU refusal when replaced during staging.
4. ``vibe start`` and ``vibe restart`` behavior in managed mode through the
   trampoline.
"""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
from pathlib import Path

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


class _FakeProcess:
    def __init__(self, pid: int, env: dict[str, str]):
        self.pid = pid
        self._env = env

    def environ(self) -> dict[str, str]:
        return dict(self._env)


# ---------------------------------------------------------------------------
# 1. POSIX default-home ownership precedence (`_process_home_matches_current`)
# ---------------------------------------------------------------------------


@pytest.mark.skipif(os.name == "nt", reason="POSIX HOME path test")
def test_process_home_matches_current_enforces_avibe_precedence_and_absolute_paths(
    monkeypatch, tmp_path
):
    user_home = tmp_path / "Users" / "Alice"
    avibe_home = user_home / ".avibe"
    legacy_home = user_home / ".vibe_remote"
    avibe_home.mkdir(parents=True)
    legacy_home.mkdir(parents=True)

    proc = _FakeProcess(1001, {"HOME": str(user_home)})

    # When both `.avibe` and `.vibe_remote` exist as distinct real directories,
    # `.avibe` wins unconditionally (matching config.paths.get_vibe_remote_dir).
    monkeypatch.setattr(paths, "get_vibe_remote_dir", lambda: avibe_home)
    assert runtime._process_home_matches_current(proc, require_marker=False) is True

    monkeypatch.setattr(paths, "get_vibe_remote_dir", lambda: legacy_home)
    assert runtime._process_home_matches_current(proc, require_marker=False) is False

    # Only when `.avibe` does not exist does default resolution fall back to `.vibe_remote`.
    avibe_home.rmdir()
    assert runtime._process_home_matches_current(proc, require_marker=False) is True

    # Relative HOME or relative AVIBE_HOME is ambiguous and must return None (fail closed).
    rel_home_proc = _FakeProcess(1002, {"HOME": "relative/home"})
    assert runtime._process_home_matches_current(rel_home_proc, require_marker=False) is None

    rel_avibe_proc = _FakeProcess(1003, {"AVIBE_HOME": "relative/.avibe", "HOME": str(user_home)})
    assert runtime._process_home_matches_current(rel_avibe_proc, require_marker=False) is None


# ---------------------------------------------------------------------------
# 2. Managed-mode `vibe stop` refusal (Option b, English CLI) + target
#    provenance + distinct `vibe desktop stop-home`
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "platform_name,locked_key",
    [
        ("darwin", "desktopRuntime.stopRefused"),
        ("win32", "desktopRuntime.stopRefusedWindows"),
    ],
)
@pytest.mark.parametrize("surface", ["plain_terminal", "agent_shell"])
@pytest.mark.parametrize("language", ["en", "zh"])
def test_managed_mode_vibe_stop_prints_english_refusal_regardless_of_config_language(
    monkeypatch, tmp_path, capsys, platform_name, locked_key, surface, language
):
    locked = load_locked_copy()
    expected_en = locked[f"{locked_key}.en"]
    # Both en and zh stay locked in the catalog/fixture even though CLI prints English.
    assert locked[f"{locked_key}.zh"]
    monkeypatch.setattr(cli.sys, "platform", platform_name)

    config_path = tmp_path / "config" / "config.json"
    config_path.parent.mkdir(parents=True)
    config_path.write_text(json.dumps({"language": language}), encoding="utf-8")
    monkeypatch.setattr(paths, "get_config_path", lambda: config_path)

    monkeypatch.setenv("AVIBE_DESKTOP_MANAGED_RUNTIME", "1")
    monkeypatch.setenv("AVIBE_DESKTOP_RUNTIME_ID", RUNTIME_ID)
    if surface == "agent_shell":
        monkeypatch.setenv("AVIBE_SESSION_ID", "ses123")
        monkeypatch.setenv("AVIBE_BUILTIN_SKILLS_ROOT", str(paths.get_vibe_remote_dir() / "builtin-skills"))
        monkeypatch.setenv("AVIBE_DESKTOP_SHELL", "1")
    else:
        monkeypatch.delenv("AVIBE_DESKTOP_SHELL", raising=False)

    monkeypatch.setattr(runtime, "desktop_provenance_refusal", lambda **_kw: None)
    monkeypatch.setattr(runtime, "desktop_managed_target_state", lambda **_kw: "managed")

    stop_calls: list[str] = []
    monkeypatch.setattr(runtime, "stop_service", lambda **kw: stop_calls.append("service") or True)
    monkeypatch.setattr(runtime, "stop_ui", lambda **kw: stop_calls.append("ui") or True)

    rc = cli.cmd_stop()

    assert rc == 3
    assert stop_calls == [], "managed-mode refusal must never stop service or UI"
    err_lines = [line for line in capsys.readouterr().err.splitlines() if line.strip()]
    assert err_lines == [expected_en]


def test_script_cli_plain_stop_refuses_desktop_managed_target_service(
    monkeypatch, tmp_path, capsys
):
    """After reinstall restores the script launcher while a managed kernel is
    still running, a plain script CLI (no Desktop env) must refuse to stop it."""
    locked = load_locked_copy()
    monkeypatch.setattr(cli.sys, "platform", "darwin")
    monkeypatch.delenv("AVIBE_DESKTOP_MANAGED_RUNTIME", raising=False)
    monkeypatch.delenv("AVIBE_DESKTOP_RUNTIME_ID", raising=False)
    monkeypatch.delenv("AVIBE_DESKTOP_SHELL", raising=False)
    monkeypatch.setattr("vibe.desktop_runtime.desktop_caller_provenance", lambda: frozenset())

    app_bundle_dir = tmp_path / "Avibe.app" / "Contents" / "Resources" / "runtime"
    app_bundle_dir.mkdir(parents=True)
    runtime_root = tmp_path / "Application Support" / "bot.avibe.desktop" / "runtime" / "3.2.15"
    runtime_root.mkdir(parents=True)
    (runtime_root / ".avibe-runtime.json").write_text("{}\n", encoding="utf-8")

    managed_pid = 42420
    monkeypatch.setattr(runtime, "resolve_service_owner_pid", lambda include_starting=False: managed_pid)
    monkeypatch.setattr(runtime, "extra_service_process_pids", lambda owner_pid=None: [])
    monkeypatch.setattr(paths, "get_runtime_ui_pid_path", lambda: tmp_path / "ui.pid")
    monkeypatch.setattr(
        runtime.psutil,
        "Process",
        lambda pid: _FakeProcess(
            pid,
            {
                "AVIBE_DESKTOP_MANAGED_RUNTIME": "1",
                "AVIBE_DESKTOP_RUNTIME_ID": RUNTIME_ID,
                "AVIBE_DESKTOP_APP_BUNDLE_DIR": str(app_bundle_dir),
                "AVIBE_DESKTOP_RUNTIME_ROOT": str(runtime_root),
            },
        ),
    )

    stop_calls: list[str] = []
    monkeypatch.setattr(runtime, "stop_service", lambda **kw: stop_calls.append("service") or True)
    monkeypatch.setattr(runtime, "stop_ui", lambda **kw: stop_calls.append("ui") or True)

    rc = cli.cmd_stop()

    assert rc == 3
    assert stop_calls == [], "script CLI must never stop a Desktop-managed service"
    err_lines = [line for line in capsys.readouterr().err.splitlines() if line.strip()]
    assert err_lines[-1] == locked["desktopRuntime.stopRefused.en"]


def test_trampoline_plain_stop_against_unmanaged_script_target_refuses_by_provenance_not_false_managed_copy(
    monkeypatch, tmp_path, capsys
):
    """When the Desktop trampoline is pointed at a script-only AVIBE_HOME,
    plain `vibe stop` must refuse via provenance mismatch (and NOT falsely
    claim that the script-only service is managed by the Avibe desktop app)."""
    locked = load_locked_copy()
    monkeypatch.setattr(cli.sys, "platform", "darwin")
    monkeypatch.setenv("AVIBE_DESKTOP_MANAGED_RUNTIME", "1")
    monkeypatch.setenv("AVIBE_DESKTOP_RUNTIME_ID", RUNTIME_ID)
    monkeypatch.delenv("AVIBE_DESKTOP_SHELL", raising=False)

    script_pid = 43430
    monkeypatch.setattr(runtime, "resolve_service_owner_pid", lambda include_starting=False: script_pid)
    monkeypatch.setattr(runtime, "extra_service_process_pids", lambda owner_pid=None: [])
    monkeypatch.setattr(paths, "get_runtime_ui_pid_path", lambda: tmp_path / "ui.pid")
    monkeypatch.setattr(
        runtime.psutil,
        "Process",
        lambda pid: _FakeProcess(pid, {"AVIBE_HOME": str(tmp_path)}),
    )

    stop_calls: list[str] = []
    monkeypatch.setattr(runtime, "stop_service", lambda **kw: stop_calls.append("service") or True)
    monkeypatch.setattr(runtime, "stop_ui", lambda **kw: stop_calls.append("ui") or True)

    rc = cli.cmd_stop()

    assert rc == 3
    assert stop_calls == []
    err = capsys.readouterr().err
    assert "runtime_id_mismatch" in err
    assert locked["desktopRuntime.stopRefused.en"] not in err


def test_desktop_tray_stop_and_distinct_desktop_stop_home_command(
    monkeypatch, tmp_path, capsys
):
    monkeypatch.setenv("AVIBE_DESKTOP_MANAGED_RUNTIME", "1")
    monkeypatch.setenv("AVIBE_DESKTOP_RUNTIME_ID", RUNTIME_ID)
    monkeypatch.setattr(paths, "get_runtime_pid_path", lambda: tmp_path / "vibe.pid")
    monkeypatch.setattr(paths, "get_runtime_ui_pid_path", lambda: tmp_path / "vibe-ui.pid")
    monkeypatch.setattr(cli, "_write_status", lambda *_a, **_kw: None)
    monkeypatch.setattr(cli, "_stop_opencode_server", lambda *_a, **_kw: False)

    # 1. Desktop tray stop (`vibe stop --expect-runtime-id <id>`) routes to `_stop_expected_desktop_runtime`.
    tray_called: list[str] = []
    monkeypatch.setattr(cli, "_stop_expected_desktop_runtime", lambda rid: tray_called.append(rid) or 0)
    assert cli.cmd_stop(expect_runtime_id=RUNTIME_ID) == 0
    assert tray_called == [RUNTIME_ID]

    # 2. `vibe desktop stop-home` REFUSES without `AVIBE_DESKTOP_SHELL=1`.
    monkeypatch.delenv("AVIBE_DESKTOP_SHELL", raising=False)
    assert cli.cmd_desktop_stop_home(RUNTIME_ID) == 3
    assert json.loads(capsys.readouterr().err.strip()) == {"reason": "desktop_shell_required"}

    # 3. With `AVIBE_DESKTOP_SHELL=1` + matching runtime id, `cmd_desktop_stop_home`
    #    stops ONLY this home's managed service/UI (never calling bundle-wide tray stop).
    tray_called.clear()
    monkeypatch.setenv("AVIBE_DESKTOP_SHELL", "1")
    seen_calls: list[tuple[frozenset[str], bool]] = []
    monkeypatch.setattr(runtime, "desktop_provenance_refusal", lambda **_kw: None)
    monkeypatch.setattr(
        runtime,
        "stop_service",
        lambda *, runtime_ids=frozenset(), refuse_desktop_managed=True, **_kw: (
            seen_calls.append((runtime_ids, refuse_desktop_managed)) or True
        ),
    )
    monkeypatch.setattr(
        runtime,
        "stop_ui",
        lambda *, runtime_ids=frozenset(), refuse_desktop_managed=True, **_kw: (
            seen_calls.append((runtime_ids, refuse_desktop_managed)) or True
        ),
    )
    monkeypatch.setattr(runtime, "desktop_service_lock_presence", lambda **_kw: runtime.DesktopRuntimePresence.ABSENT)
    monkeypatch.setattr("vibe.desktop_backends.reap_abandoned_desktop_backend_installs", lambda *_a: True)

    assert cli.cmd_desktop_stop_home(RUNTIME_ID) == 0
    assert tray_called == []
    assert seen_calls == [(frozenset({RUNTIME_ID}), False), (frozenset({RUNTIME_ID}), False)]

    # 4. Mismatched `expect_runtime_id` refuses with exit 3 and stops nothing.
    seen_calls.clear()
    assert cli.cmd_desktop_stop_home(OTHER_ID) == 3
    assert seen_calls == []


def test_cli_routes_desktop_stop_home_and_rejects_removed_current_home_flag(monkeypatch):
    calls: list[str] = []
    monkeypatch.setattr(cli.sys, "argv", ["vibe", "desktop", "stop-home", "--expect-runtime-id", RUNTIME_ID])
    monkeypatch.setattr(cli, "cache_running_vibe_path", lambda: None)
    monkeypatch.setattr(cli, "cmd_desktop_stop_home", lambda rid: calls.append(rid) or 0)

    with pytest.raises(SystemExit) as exited:
        cli.main()
    assert exited.value.code == 0
    assert calls == [RUNTIME_ID]

    # User-facing `vibe stop` no longer accepts `--current-home`.
    monkeypatch.setattr(cli.sys, "argv", ["vibe", "stop", "--expect-runtime-id", RUNTIME_ID, "--current-home"])
    with pytest.raises(SystemExit) as bad_exit:
        cli.main()
    assert bad_exit.value.code == 2


# ---------------------------------------------------------------------------
# 3. install.sh Desktop trampoline recognition, end-to-end reinstall, and
#    concurrent-swap TOCTOU guard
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

    # A symlink to the trampoline must NOT be treated as a desktop trampoline.
    link_dir = tmp_path / "link-bin"
    link_dir.mkdir()
    link_vibe = link_dir / "vibe"
    link_vibe.symlink_to(trampoline)

    # An unrecognized foreign script must NOT be treated as reusable.
    other_dir = tmp_path / "other-bin"
    other_dir.mkdir()
    other_vibe = other_dir / "vibe"
    other_vibe.write_text("#!/bin/sh\necho other-tool\n", encoding="utf-8")
    other_vibe.chmod(other_vibe.stat().st_mode | stat.S_IXUSR)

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
        + "report_remaining_vibe\n",
        encoding="utf-8",
    )

    res = subprocess.run(["bash", str(probe)], capture_output=True, text=True, check=False)
    assert res.returncode == 0, f"rc={res.returncode} stdout={res.stdout!r} stderr={res.stderr!r}"
    assert "Avibe Desktop's vibe launcher remains" in res.stdout


@pytest.mark.skipif(os.name == "nt", reason="POSIX shell test")
def test_install_sh_reinstalls_over_trampoline_and_refuses_mid_staging_swap(tmp_path):
    """Exercises real `uv_tool_install` from `install.sh`:
    1. Reinstalling over an unchanged Desktop trampoline replaces it cleanly.
    2. If a foreign regular `vibe` replaces the trampoline while `uv` stages,
       `uv_tool_install` refuses to clobber the newer file and cleans up the
       staged generation (GPT #7)."""
    install_sh = REPO_ROOT / "install.sh"
    script_lines = install_sh.read_text(encoding="utf-8").splitlines()
    trimmed = "\n".join(line for line in script_lines if line.strip() != 'main "$@"')

    # --- Case 1: unchanged Desktop trampoline -> replaced by candidate ---
    home1 = tmp_path / "home1"
    bin1 = tmp_path / "bin1"
    home1.mkdir()
    bin1.mkdir()
    vibe1 = bin1 / "vibe"
    vibe1.write_text(
        "#!/bin/sh\n# AVIBE_DESKTOP_TRAMPOLINE_V1\nexit 0\n",
        encoding="utf-8",
    )
    vibe1.chmod(0o755)

    # Exercise the REAL Python activation owner (`_dispatch_installer_activation` ->
    # `activate_installer_candidate` -> `os.replace` + generation marker), stubbing
    # only wheel/package integrity (`verify_upgrade_candidate`) as in test_install_script.py.
    activation_driver = tmp_path / "real_activation_driver.py"
    activation_driver.write_text(
        f"""import sys
sys.path.insert(0, {str(REPO_ROOT)!r})
from vibe import cli, upgrade
upgrade.verify_upgrade_candidate = lambda activation: upgrade.IntegrityResult(True, 1)
sys.exit(cli._dispatch_installer_activation(sys.argv[1:]))
""",
        encoding="utf-8",
    )
    fake_uv_bin1 = tmp_path / "fake-uv-1"
    fake_uv_bin1.mkdir()
    fake_uv1 = fake_uv_bin1 / "uv"
    fake_uv1.write_text(
        f"""#!/bin/sh
mkdir -p "$UV_TOOL_BIN_DIR"
cat > "$UV_TOOL_BIN_DIR/vibe" <<'STUB'
#!/bin/sh
if [ "$1" = "__activate-install" ]; then
  shift
  exec "{sys.executable}" "{activation_driver}" "$@"
fi
exit 0
STUB
chmod +x "$UV_TOOL_BIN_DIR/vibe"
exit 0
""",
        encoding="utf-8",
    )
    fake_uv1.chmod(0o755)

    run1 = tmp_path / "reinstall_ok.sh"
    run1.write_text(
        trimmed
        + "\n"
        + f'export PATH="{fake_uv_bin1}:$PATH"\n'
        + f'AVIBE_RUNTIME_HOME="{home1}"\n'
        + f'VIBE_TOOL_BIN_DIR="{bin1}"\n'
        + "uv_tool_install avibe-os\n",
        encoding="utf-8",
    )
    res1 = subprocess.run(["bash", str(run1)], capture_output=True, text=True, check=False)
    assert res1.returncode == 0, f"stdout={res1.stdout!r} stderr={res1.stderr!r}"
    assert vibe1.is_symlink(), "real activation owner must replace unchanged trampoline with generation symlink"
    assert (bin1 / ".vibe.avibe-generation").is_file(), "real activation owner must write generation marker"

    # --- Case 2: foreign tool replaces trampoline DURING uv staging -> REFUSED! ---
    home2 = tmp_path / "home2"
    bin2 = tmp_path / "bin2"
    home2.mkdir()
    bin2.mkdir()
    vibe2 = bin2 / "vibe"
    vibe2.write_text(
        "#!/bin/sh\n# AVIBE_DESKTOP_TRAMPOLINE_V1\nexit 0\n",
        encoding="utf-8",
    )
    vibe2.chmod(0o755)

    fake_uv_bin2 = tmp_path / "fake-uv-2"
    fake_uv_bin2.mkdir()
    fake_uv2 = fake_uv_bin2 / "uv"
    fake_uv2.write_text(
        f"""#!/bin/sh
mkdir -p "$UV_TOOL_BIN_DIR"
cat > "$UV_TOOL_BIN_DIR/vibe" <<'STUB'
#!/bin/sh
if [ "$1" = "__activate-install" ] && [ "$2" = "--protocol-version" ]; then
  echo 2
  exit 0
fi
echo "ACTIVATION_MUST_NOT_RUN" >&2
exit 99
STUB
chmod +x "$UV_TOOL_BIN_DIR/vibe"
# Simulate another tool installing a regular `vibe` during staging!
printf '#!/bin/sh\necho foreign-newer-tool\n' > "{vibe2}"
chmod +x "{vibe2}"
exit 0
""",
        encoding="utf-8",
    )
    fake_uv2.chmod(0o755)

    run2 = tmp_path / "reinstall_swap.sh"
    run2.write_text(
        trimmed
        + "\n"
        + f'export PATH="{fake_uv_bin2}:$PATH"\n'
        + f'AVIBE_RUNTIME_HOME="{home2}"\n'
        + f'VIBE_TOOL_BIN_DIR="{bin2}"\n'
        + "uv_tool_install avibe-os\n",
        encoding="utf-8",
    )
    res2 = subprocess.run(["bash", str(run2)], capture_output=True, text=True, check=False)
    assert res2.returncode != 0
    assert "Refusing to replace a changed vibe entrypoint" in (res2.stdout + res2.stderr)
    assert "ACTIVATION_MUST_NOT_RUN" not in res2.stderr
    assert not vibe2.is_symlink()
    assert "foreign-newer-tool" in vibe2.read_text(encoding="utf-8")
    gen_root2 = home2 / "runtime" / "install-generations"
    assert not gen_root2.exists() or list(gen_root2.iterdir()) == [], "staged generation must be cleaned up"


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


# ---------------------------------------------------------------------------
# 5. Round-2 regression guards: P0 smoke argv parser, B-unknown fail-closed,
#    B-caller AVIBE_DESKTOP_SHELL scrub & provenance, install.sh --uninstall
# ---------------------------------------------------------------------------


def test_trampoline_smoke_argv_parses_with_real_cli_and_flag_version_is_no_json(capsys):
    """P0 regression guard: HostTakeoverOps::verify_installed_trampoline runs
    `vibe version --json` through the trampoline; prove the real CLI parser
    accepts `version --json` and emits JSON with `"version"`. `--version` is the
    plain line for a person: no JSON, so it cannot take that place."""
    import vibe

    parser = cli.build_parser()
    args = parser.parse_args(["version", "--json"])
    assert args.command == "version"
    assert args.json is True
    assert cli.cmd_version(args) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["version"] == vibe.__version__

    with pytest.raises(SystemExit) as exited:
        parser.parse_args(["--version"])
    assert exited.value.code == 0
    assert capsys.readouterr().out == f"avibe-os {vibe.__version__}\n"


def test_plain_stop_proceeds_when_target_process_env_is_unreadable(monkeypatch, tmp_path):
    """Product ruling (1): plain `vibe stop` refuses ONLY when it positively knows
    the target is managed by a still-installed Avibe Desktop app. When the target
    process environment is unreadable (AccessDenied/OSError), plain `vibe stop`
    proceeds as on master (exit 0, signalled) so plain CLI users are never blocked."""
    import psutil

    monkeypatch.setattr(cli.sys, "platform", "darwin")
    monkeypatch.delenv("AVIBE_DESKTOP_MANAGED_RUNTIME", raising=False)
    monkeypatch.delenv("AVIBE_DESKTOP_RUNTIME_ID", raising=False)
    monkeypatch.delenv("AVIBE_DESKTOP_SHELL", raising=False)
    monkeypatch.setattr("vibe.desktop_runtime.desktop_caller_provenance", lambda: frozenset())
    monkeypatch.setattr(paths, "get_runtime_pid_path", lambda: tmp_path / "vibe.pid")
    monkeypatch.setattr(paths, "get_runtime_ui_pid_path", lambda: tmp_path / "ui.pid")
    monkeypatch.setattr(cli, "_write_status", lambda *_a, **_kw: None)
    monkeypatch.setattr(cli, "_stop_opencode_server", lambda *_a, **_kw: False)
    monkeypatch.setattr(runtime, "desktop_service_lock_presence", lambda **_kw: runtime.DesktopRuntimePresence.ABSENT)
    monkeypatch.setattr("vibe.desktop_backends.reap_abandoned_desktop_backend_installs", lambda *_a: True)

    class _UnreadableProc:
        def __init__(self, pid: int):
            self.pid = pid

        def environ(self) -> dict[str, str]:
            raise psutil.AccessDenied(self.pid)

    monkeypatch.setattr(runtime, "resolve_service_owner_pid", lambda include_starting=False: 44440)
    monkeypatch.setattr(runtime, "extra_service_process_pids", lambda owner_pid=None: [])
    monkeypatch.setattr(runtime.psutil, "Process", _UnreadableProc)

    # Pre-signal plain guard must NOT refuse on AccessDenied (proceeds as on master).
    runtime.refuse_desktop_managed_process(44440, "service")

    stop_calls: list[str] = []
    monkeypatch.setattr(runtime, "stop_service", lambda **kw: stop_calls.append("service") or True)
    monkeypatch.setattr(runtime, "stop_ui", lambda **kw: stop_calls.append("ui") or True)

    assert cli.cmd_stop() == 0
    assert stop_calls == ["service", "ui"]


@pytest.mark.parametrize("caller_kind", ["script_cli", "trampoline"])
@pytest.mark.parametrize("removal_kind", ["app_bundle_deleted", "runtime_root_deleted"])
def test_plain_stop_stops_managed_service_when_desktop_app_is_gone(
    monkeypatch, tmp_path, caller_kind, removal_kind
):
    """Product ruling (2): if the managing Desktop app is no longer installed
    (e.g. `Avibe.app` dragged to Trash so `AVIBE_DESKTOP_APP_BUNDLE_DIR` is gone,
    or private runtime removed so `AVIBE_DESKTOP_RUNTIME_ROOT` directory is gone), plain `vibe stop` STOPS the orphaned service instead of sending the
    user to a menu-bar icon that no longer exists."""
    import shutil

    app_bundle_dir = tmp_path / "Avibe.app" / "Contents" / "Resources" / "runtime"
    app_bundle_dir.mkdir(parents=True)
    runtime_root = tmp_path / "Application Support" / "bot.avibe.desktop" / "runtime" / "3.2.15"
    runtime_root.mkdir(parents=True)
    (runtime_root / ".avibe-runtime.json").write_text("{}\n", encoding="utf-8")

    if removal_kind == "app_bundle_deleted":
        shutil.rmtree(tmp_path / "Avibe.app")
    else:
        shutil.rmtree(runtime_root)

    managed_env = {
        "AVIBE_DESKTOP_MANAGED_RUNTIME": "1",
        "AVIBE_DESKTOP_RUNTIME_ID": RUNTIME_ID,
        "AVIBE_DESKTOP_APP_BUNDLE_DIR": str(app_bundle_dir),
        "AVIBE_DESKTOP_RUNTIME_ROOT": str(runtime_root),
    }

    monkeypatch.setattr(cli.sys, "platform", "darwin")
    monkeypatch.delenv("AVIBE_DESKTOP_SHELL", raising=False)
    if caller_kind == "trampoline":
        monkeypatch.setenv("AVIBE_DESKTOP_MANAGED_RUNTIME", "1")
        monkeypatch.setenv("AVIBE_DESKTOP_RUNTIME_ID", RUNTIME_ID)
        monkeypatch.setenv("AVIBE_DESKTOP_APP_BUNDLE_DIR", str(app_bundle_dir))
        monkeypatch.setenv("AVIBE_DESKTOP_RUNTIME_ROOT", str(runtime_root))
    else:
        monkeypatch.delenv("AVIBE_DESKTOP_MANAGED_RUNTIME", raising=False)
        monkeypatch.delenv("AVIBE_DESKTOP_RUNTIME_ID", raising=False)
        monkeypatch.delenv("AVIBE_DESKTOP_APP_BUNDLE_DIR", raising=False)
        monkeypatch.delenv("AVIBE_DESKTOP_RUNTIME_ROOT", raising=False)
        monkeypatch.setattr("vibe.desktop_runtime.desktop_caller_provenance", lambda: frozenset())

    managed_pid = 45450
    monkeypatch.setattr(paths, "get_runtime_pid_path", lambda: tmp_path / "vibe.pid")
    monkeypatch.setattr(paths, "get_runtime_ui_pid_path", lambda: tmp_path / "ui.pid")
    monkeypatch.setattr(cli, "_write_status", lambda *_a, **_kw: None)
    monkeypatch.setattr(cli, "_stop_opencode_server", lambda *_a, **_kw: False)
    monkeypatch.setattr(runtime, "resolve_service_owner_pid", lambda include_starting=False: managed_pid)
    monkeypatch.setattr(runtime, "extra_service_process_pids", lambda owner_pid=None: [])
    monkeypatch.setattr(runtime, "desktop_service_lock_presence", lambda **_kw: runtime.DesktopRuntimePresence.ABSENT)
    monkeypatch.setattr("vibe.desktop_backends.reap_abandoned_desktop_backend_installs", lambda *_a: True)
    monkeypatch.setattr(runtime.psutil, "Process", lambda pid: _FakeProcess(pid, managed_env))

    # Pre-signal plain guard must NOT refuse once the Desktop app is gone.
    runtime.refuse_desktop_managed_process(managed_pid, "service")

    stop_calls: list[str] = []
    monkeypatch.setattr(runtime, "stop_service", lambda **kw: stop_calls.append("service") or True)
    monkeypatch.setattr(runtime, "stop_ui", lambda **kw: stop_calls.append("ui") or True)

    assert cli.cmd_stop() == 0
    assert stop_calls == ["service", "ui"]


def test_plain_stop_still_refuses_when_only_runtime_audit_marker_is_missing(
    monkeypatch, tmp_path, capsys
):
    """Background audits in `private_runtime.rs` can withdraw `.avibe-runtime.json`
    while a healthy Desktop-managed daemon keeps running: removing ONLY the marker
    while `AVIBE_DESKTOP_APP_BUNDLE_DIR` and `AVIBE_DESKTOP_RUNTIME_ROOT` directories
    remain intact must NOT cause plain `vibe stop` to treat Desktop as gone."""
    locked = load_locked_copy()
    app_bundle_dir = tmp_path / "Avibe.app" / "Contents" / "Resources" / "runtime"
    app_bundle_dir.mkdir(parents=True)
    runtime_root = tmp_path / "Application Support" / "bot.avibe.desktop" / "runtime" / "3.2.15"
    runtime_root.mkdir(parents=True)
    marker = runtime_root / ".avibe-runtime.json"
    marker.write_text("{}\n", encoding="utf-8")
    marker.unlink()

    managed_env = {
        "AVIBE_DESKTOP_MANAGED_RUNTIME": "1",
        "AVIBE_DESKTOP_RUNTIME_ID": RUNTIME_ID,
        "AVIBE_DESKTOP_APP_BUNDLE_DIR": str(app_bundle_dir),
        "AVIBE_DESKTOP_RUNTIME_ROOT": str(runtime_root),
    }

    monkeypatch.setattr(cli.sys, "platform", "darwin")
    monkeypatch.delenv("AVIBE_DESKTOP_MANAGED_RUNTIME", raising=False)
    monkeypatch.delenv("AVIBE_DESKTOP_RUNTIME_ID", raising=False)
    monkeypatch.delenv("AVIBE_DESKTOP_SHELL", raising=False)
    monkeypatch.setattr("vibe.desktop_runtime.desktop_caller_provenance", lambda: frozenset())

    managed_pid = 46460
    monkeypatch.setattr(runtime, "resolve_service_owner_pid", lambda include_starting=False: managed_pid)
    monkeypatch.setattr(runtime, "extra_service_process_pids", lambda owner_pid=None: [])
    monkeypatch.setattr(paths, "get_runtime_ui_pid_path", lambda: tmp_path / "ui.pid")
    monkeypatch.setattr(runtime.psutil, "Process", lambda pid: _FakeProcess(pid, managed_env))

    stop_calls: list[str] = []
    monkeypatch.setattr(runtime, "stop_service", lambda **kw: stop_calls.append("service") or True)
    monkeypatch.setattr(runtime, "stop_ui", lambda **kw: stop_calls.append("ui") or True)

    assert cli.cmd_stop() == 3
    assert stop_calls == []
    err_lines = [line for line in capsys.readouterr().err.splitlines() if line.strip()]
    assert err_lines[-1] == locked["desktopRuntime.stopRefused.en"]


def test_desktop_shell_env_is_scrubbed_from_service_and_agent_envs_and_stop_home_requires_provenance(
    monkeypatch, capsys
):
    """B-caller: spawned service/UI daemons (`runtime_environment`) and Agent
    turns (`environment_without_caller_context`) must never inherit
    `AVIBE_DESKTOP_SHELL`, so an Agent-shell environment cannot call
    `vibe desktop stop-home`. Empty caller provenance is also refused."""
    from core.caller_context import environment_without_caller_context
    from vibe import login_path

    host_start_env = {
        "PATH": "/runtime/bin:/usr/bin",
        "AVIBE_DESKTOP_MANAGED_RUNTIME": "1",
        "AVIBE_DESKTOP_RUNTIME_ID": RUNTIME_ID,
        "AVIBE_DESKTOP_SHELL": "1",
    }
    service_env = login_path.runtime_environment(host_start_env)
    assert "AVIBE_DESKTOP_SHELL" not in service_env
    assert service_env["AVIBE_DESKTOP_MANAGED_RUNTIME"] == "1"
    assert service_env["AVIBE_DESKTOP_RUNTIME_ID"] == RUNTIME_ID

    agent_env = environment_without_caller_context(host_start_env)
    assert "AVIBE_DESKTOP_SHELL" not in agent_env
    assert agent_env["AVIBE_DESKTOP_RUNTIME_ID"] == RUNTIME_ID

    # Under the real service/Agent-shell environment, `cmd_desktop_stop_home` refuses!
    monkeypatch.delenv("AVIBE_DESKTOP_SHELL", raising=False)
    monkeypatch.setenv("AVIBE_DESKTOP_MANAGED_RUNTIME", "1")
    monkeypatch.setenv("AVIBE_DESKTOP_RUNTIME_ID", RUNTIME_ID)
    assert cli.cmd_desktop_stop_home(RUNTIME_ID) == 3
    assert json.loads(capsys.readouterr().err.strip()) == {"reason": "desktop_shell_required"}

    # Even with AVIBE_DESKTOP_SHELL=1, an EMPTY caller provenance (script CLI) is refused!
    monkeypatch.setenv("AVIBE_DESKTOP_SHELL", "1")
    monkeypatch.delenv("AVIBE_DESKTOP_RUNTIME_ID", raising=False)
    monkeypatch.setattr("vibe.desktop_runtime.desktop_caller_provenance", lambda: frozenset())
    assert cli.cmd_desktop_stop_home(RUNTIME_ID) == 3
    assert json.loads(capsys.readouterr().err.strip()) == {"reason": "runtime_id_mismatch"}


@pytest.mark.skipif(os.name == "nt", reason="POSIX shell test")
def test_install_sh_uninstall_leaves_desktop_trampoline_intact_and_reports_remaining(tmp_path):
    """End-to-end bash test (Opus S13/N6): `install.sh --uninstall` with a
    Desktop trampoline present on PATH leaves the trampoline intact and prints
    the remaining-Desktop-launcher notice."""
    install_sh = REPO_ROOT / "install.sh"
    home = tmp_path / "home"
    bin_dir = tmp_path / "bin"
    home.mkdir()
    bin_dir.mkdir()
    trampoline = bin_dir / "vibe"
    trampoline.write_text(
        "#!/bin/sh\n# AVIBE_DESKTOP_TRAMPOLINE_V1\n# Managed by Avibe Desktop.\nexit 0\n",
        encoding="utf-8",
    )
    trampoline.chmod(0o755)

    env = dict(os.environ)
    env["HOME"] = str(home)
    env["AVIBE_HOME"] = str(home / ".avibe")
    env["PATH"] = f"{bin_dir}:/usr/bin:/bin"
    res = subprocess.run(
        ["bash", str(install_sh), "--uninstall"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    combined = res.stdout + res.stderr
    assert trampoline.exists(), f"install.sh --uninstall must not delete Desktop trampoline: {combined}"
    assert "AVIBE_DESKTOP_TRAMPOLINE_V1" in trampoline.read_text(encoding="utf-8")
    assert "Avibe Desktop's vibe launcher remains" in combined, f"output={combined!r}"
