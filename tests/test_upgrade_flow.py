from __future__ import annotations

import config.v2_config as v2_config
import core.install_integrity as install_integrity
import vibe.restart_supervisor
import vibe.runtime
import vibe.upgrade


from contextlib import nullcontext
import io
import json
import os
import shlex
import stat
import subprocess
import sys
import time
from types import SimpleNamespace
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from vibe import api, cli, runtime
from vibe import upgrade as vibe_upgrade
from vibe.runtime import ServiceLauncher
from vibe.upgrade import (
    AtomicActivation,
    UpgradePlan,
    build_upgrade_plan,
    has_newer_version,
    get_current_vibe_bin_dir,
    get_current_uv_tool_dir,
    get_latest_version_info,
    get_restart_command,
    get_restart_environment,
    get_restart_invocation_command,
    get_restart_shell_command,
    defer_upgrade_activation,
    get_running_vibe_path,
    get_safe_cwd,
    pinned_package_spec,
    execute_upgrade_plan,
    restart_is_pending,
)


pytestmark = pytest.mark.usefixtures("package_install_disk_capacity")


@pytest.fixture(autouse=True)
def _tree_is_not_an_installed_distribution(monkeypatch):
    """Every test here describes a machine, not the machine running the tests.

    Installed provider metadata differs between a source checkout and CI. Empty
    provider metadata keeps forward-plan tests deterministic; tests for a mixed
    provider state replace it explicitly.
    """

    monkeypatch.setattr("vibe.upgrade._distributions_providing_this_package", lambda: [])


_read_version_info = api.get_version_info


@pytest.fixture(autouse=True)
def _no_latest_release_lookup(monkeypatch):
    """``do_upgrade`` installs exactly the offer a version read shows.

    The tests here drive the upgrade, not that lookup, so they see one offer
    and install it by the package name; a test that needs a target names one,
    and the lookup's own tests call ``get_latest_version_info`` directly.
    """

    monkeypatch.setattr(
        api, "get_version_info", lambda: {"current": "1.0", "latest": "99.0", "has_update": True, "error": None}
    )
    monkeypatch.setattr(api, "exact_release_spec", lambda _version: vibe_upgrade.PACKAGE_NAME)


def test_build_upgrade_plan_stages_custom_legacy_uv_launcher(monkeypatch):
    monkeypatch.setattr("vibe.upgrade.os.path.exists", lambda path: True)
    monkeypatch.setattr("vibe.upgrade.os.access", lambda path, mode: True)

    plan = build_upgrade_plan(
        python_executable="/tmp/.local/share/uv/tools/avibe-os/bin/python",
        uv_path="/usr/local/bin/uv",
        vibe_path="/custom/bin/vibe",
        base_env={"PATH": "/usr/bin"},
    )

    assert plan.method == "uv"
    assert plan.command == ["/usr/local/bin/uv", "tool", "install", "avibe-os", "--python", ">=3.10", "--upgrade"]
    assert plan.env is not None
    assert "UV_TOOL_DIR" in plan.env
    assert "UV_TOOL_BIN_DIR" in plan.env
    assert plan.env["PATH"] == "/usr/bin"
    assert plan.preflight_error is None
    assert plan.activation is not None
    assert plan.activation.launcher == Path("/custom/bin/vibe")


def test_build_upgrade_plan_forces_legacy_uv_tool_install(monkeypatch):
    monkeypatch.setattr("vibe.upgrade.os.path.exists", lambda path: True)
    monkeypatch.setattr("vibe.upgrade.os.access", lambda path, mode: True)

    plan = build_upgrade_plan(
        python_executable="/tmp/.local/share/uv/tools/vibe-remote/bin/python",
        uv_path="/usr/local/bin/uv",
        vibe_path="/custom/bin/vibe",
        base_env={"PATH": "/usr/bin"},
    )

    assert plan.method == "uv"
    assert plan.command == ["/usr/local/bin/uv", "tool", "install", "avibe-os", "--python", ">=3.10", "--upgrade", "--force"]


def test_build_upgrade_plan_uses_pip_for_non_uv_install(monkeypatch):
    monkeypatch.setattr("vibe.release_dependencies.prepare_release", lambda spec, *_: (spec, None))
    plan = build_upgrade_plan(
        python_executable="/usr/bin/python3",
        uv_path="/usr/local/bin/uv",
        vibe_path="/custom/bin/vibe",
        base_env={"PATH": "/usr/bin"},
    )

    assert plan.method == "pip"
    assert plan.command == ["/usr/bin/python3", "-m", "pip", "install", "--upgrade", "avibe-os"]
    assert plan.env == {"PATH": "/usr/bin"}
    assert plan.preflight_command is None
    assert plan.preflight_fallback_command is None
    run = Mock(return_value=subprocess.CompletedProcess(plan.command, 17, "", "install failed"))
    result = execute_upgrade_plan(plan, run=run)
    assert result.returncode == 17
    assert run.call_count == 1
    assert run.call_args.args[0] == plan.command


def test_build_upgrade_plan_stages_uv_install_for_a_stable_launcher(monkeypatch, tmp_path):
    launcher = tmp_path / "bin" / "vibe"
    target = tmp_path / "old" / "vibe"
    target.parent.mkdir(parents=True)
    target.write_text("#!/bin/sh\n", encoding="utf-8")
    launcher.parent.mkdir(parents=True)
    launcher.symlink_to(target)
    monkeypatch.setattr("vibe.upgrade.config_paths.get_vibe_remote_dir", lambda: tmp_path / "home")
    monkeypatch.setattr("vibe.upgrade.os.path.exists", lambda path: True)
    monkeypatch.setattr("vibe.upgrade.os.access", lambda path, mode: True)

    plan = build_upgrade_plan(
        python_executable="/tmp/.local/share/uv/tools/avibe-os/bin/python",
        uv_path="/usr/local/bin/uv",
        vibe_path=str(launcher),
        base_env={"PATH": "/usr/bin"},
    )

    assert plan.activation is not None
    assert plan.activation.launcher == launcher
    assert plan.env is not None
    tool_dir = Path(plan.env["UV_TOOL_DIR"])
    bin_dir = Path(plan.env["UV_TOOL_BIN_DIR"])
    assert tool_dir == bin_dir.parent / "uv" / "tools"
    assert bin_dir.parent.parent == tmp_path / "home" / "runtime" / "install-generations"


@pytest.mark.parametrize("on_arm", [False, True])
def test_build_upgrade_plan_keeps_windows_on_arm_on_x64_python(monkeypatch, tmp_path, on_arm):
    """A staged uv upgrade picks its interpreter afresh; on Arm64 that must stay x64."""
    launcher = tmp_path / "bin" / "vibe"
    target = tmp_path / "old" / "vibe"
    target.parent.mkdir(parents=True)
    target.write_text("#!/bin/sh\n", encoding="utf-8")
    launcher.parent.mkdir(parents=True)
    launcher.symlink_to(target)
    monkeypatch.setattr("vibe.upgrade.config_paths.get_vibe_remote_dir", lambda: tmp_path / "home")
    monkeypatch.setattr("vibe.upgrade.os.path.exists", lambda path: True)
    monkeypatch.setattr("vibe.upgrade.os.access", lambda path, mode: True)
    monkeypatch.setattr("vibe.upgrade.windows_native_arm64", lambda: on_arm)

    plan = build_upgrade_plan(
        python_executable="/tmp/.local/share/uv/tools/avibe-os/bin/python",
        uv_path="/usr/local/bin/uv",
        vibe_path=str(launcher),
        base_env={"PATH": "/usr/bin"},
    )

    pinned = ["--python", "cpython-3.12-windows-x86_64-none"]
    assert (plan.command[4:6] == pinned) is on_arm, plan.command
    # The patch upgrade targets the interpreter the staged install will use.
    upgraded = (plan.python_upgrade_command or [])[-1:]
    assert upgraded == (["cpython-3.12-windows-x86_64-none"] if on_arm else [])


@pytest.mark.parametrize(
    ("home", "expected"),
    [
        # Created before uv's minor-version links, as on a long-lived install.
        ("{uv}/cpython-3.12.12-macos-aarch64-none/bin", "cpython-3.12-macos-aarch64-none"),
        ("{uv}/cpython-3.12-linux-x86_64-gnu/bin", "cpython-3.12-linux-x86_64-gnu"),
        ("{uv}/cpython-3.14.0rc2-linux-aarch64-musl/bin", "cpython-3.14-linux-aarch64-musl"),
        # Windows records the install directory itself, not its bin.
        ("{uv}/cpython-3.13.5-windows-x86_64-none", "cpython-3.13-windows-x86_64-none"),
        # Interpreters uv does not own, even one named like uv's, or builds a
        # plain minor request would replace.
        ("/usr/bin", None),
        ("/opt/homebrew/opt/python@3.12/Frameworks/Python.framework/Versions/3.12/bin", None),
        ("{other}/cpython-3.12-linux-x86_64-gnu/bin", None),
        ("{uv}/cpython-3.13.5+freethreaded-linux-x86_64-gnu/bin", None),
        # uv cannot say where its Pythons are.
        ("{uv}/cpython-3.12.12-macos-aarch64-none/bin", "uv-fails"),
    ],
)
def test_uv_upgrade_moves_only_a_uv_managed_interpreter_to_its_newest_patch(
    monkeypatch, tmp_path, home, expected,
):
    launcher = tmp_path / "bin" / "vibe"
    target = tmp_path / "old" / "vibe"
    target.parent.mkdir(parents=True)
    target.write_text("#!/bin/sh\n", encoding="utf-8")
    launcher.parent.mkdir(parents=True)
    launcher.symlink_to(target)
    uv_python_dir = tmp_path / "uv" / "python"
    uv = tmp_path / "uv-bin" / "uv"
    uv.parent.mkdir()
    uv.write_text(
        "#!/bin/sh\nexit 2\n" if expected == "uv-fails"
        else f'#!/bin/sh\n[ "$1 $2" = "python dir" ] && echo {shlex.quote(str(uv_python_dir))}\n',
        encoding="utf-8",
    )
    uv.chmod(0o755)
    tool_python = tmp_path / "uv" / "tools" / "avibe-os" / "bin" / "python"
    tool_python.parent.mkdir(parents=True)
    (tool_python.parent.parent / "pyvenv.cfg").write_text(
        f"home = {home.format(uv=uv_python_dir, other=tmp_path / 'opt')}\nversion_info = 3.12.12\n",
        encoding="utf-8",
    )
    monkeypatch.setattr("vibe.upgrade.config_paths.get_vibe_remote_dir", lambda: tmp_path / "home")
    monkeypatch.setattr("vibe.upgrade.windows_native_arm64", lambda: False)

    plan = build_upgrade_plan(
        python_executable=str(tool_python),
        uv_path=str(uv),
        vibe_path=str(launcher),
        base_env={"PATH": "/usr/bin"},
    )

    assert plan.method == "uv"
    assert plan.python_upgrade_command == (
        None
        if expected in (None, "uv-fails")
        else [str(uv), "python", "install", "--upgrade", "--no-bin", "--no-registry", expected]
    )
    # uv keeps choosing the staged interpreter, so a release that drops this
    # minor version can still move the install to a supported one.
    assert plan.command[plan.command.index("--python") + 1] == ">=3.10"


@pytest.mark.parametrize("outcome", ["upgraded", "old-uv", "offline", "timeout", "uv-missing"])
def test_python_patch_upgrade_runs_first_and_never_blocks_the_staged_install(caplog, outcome):
    python_upgrade = [
        "/usr/local/bin/uv", "python", "install", "--upgrade", "--no-bin", "--no-registry",
        "cpython-3.12-macos-aarch64-none",
    ]
    plan = UpgradePlan(
        command=["/usr/local/bin/uv", "tool", "install", "avibe-os", "--upgrade"],
        env={"PATH": "/usr/bin", "UV_TOOL_DIR": "/staged/uv/tools"},
        method="uv",
        python_upgrade_command=python_upgrade,
    )
    calls = []

    def run(command, **kwargs):
        calls.append((command, kwargs))
        if command != python_upgrade:
            return subprocess.CompletedProcess(command, 0, "", "")
        if outcome == "timeout":
            raise subprocess.TimeoutExpired(command, kwargs["timeout"])
        if outcome == "uv-missing":
            raise FileNotFoundError(command[0])
        returncode, stderr = {
            "upgraded": (0, "Installed Python 3.12.15"),
            "old-uv": (2, "error: unexpected argument '--upgrade' found"),
            "offline": (1, "error: Failed to install cpython-3.12.15-macos-aarch64-none"),
        }[outcome]
        return subprocess.CompletedProcess(command, returncode, "", stderr)

    with caplog.at_level("INFO", logger="vibe.upgrade"):
        result = execute_upgrade_plan(
            plan, run=run, capture_output=True, text=True,
            timeout=vibe_upgrade.UPGRADE_INSTALL_TIMEOUT_SECONDS,
        )

    assert result.returncode == 0
    # The staged install runs after the patch upgrade so it can select it.
    assert [command for command, _ in calls] == [python_upgrade, plan.command]
    patch_kwargs, install_kwargs = calls[0][1], calls[1][1]
    assert patch_kwargs["env"] == plan.env
    assert patch_kwargs["timeout"] == vibe_upgrade.PYTHON_PATCH_UPGRADE_TIMEOUT_SECONDS
    assert install_kwargs["timeout"] == vibe_upgrade.UPGRADE_INSTALL_TIMEOUT_SECONDS
    assert ("Keeping the installed Python patch" in caplog.text) is (outcome != "upgraded")


def test_build_upgrade_plan_refuses_uv_install_without_activation_point(monkeypatch):
    monkeypatch.setattr("vibe.upgrade.os.path.exists", lambda path: True)
    monkeypatch.setattr("vibe.upgrade.os.access", lambda path, mode: True)

    plan = build_upgrade_plan(
        python_executable="/tmp/.local/share/uv/tools/avibe-os/bin/python",
        uv_path="/usr/local/bin/uv",
        vibe_path="/tmp/.local/share/uv/tools/avibe-os/bin/vibe",
        base_env={"PATH": "/usr/bin"},
    )

    assert plan.activation is None
    assert plan.preflight_error is not None


def test_activate_upgrade_candidate_replaces_launcher_only_after_verification(monkeypatch, tmp_path):
    from vibe import upgrade

    launcher = tmp_path / "bin" / "vibe"
    old = tmp_path / "old" / "vibe"
    candidate = tmp_path / "generation" / "bin" / "vibe"
    old.parent.mkdir(parents=True)
    candidate.parent.mkdir(parents=True)
    old.write_text("old\n", encoding="utf-8")
    candidate.write_text("new\n", encoding="utf-8")
    candidate.chmod(0o755)
    launcher.parent.mkdir(parents=True)
    launcher.symlink_to(old)
    activation = upgrade.AtomicActivation(launcher=launcher, candidate_launcher=candidate)
    monkeypatch.setattr(upgrade, "verify_upgrade_candidate", lambda _activation: upgrade.IntegrityResult(True, 1))

    upgrade.activate_upgrade_candidate(activation)

    assert launcher.is_symlink()
    assert launcher.resolve() == candidate.resolve()
    assert old.read_text(encoding="utf-8") == "old\n"


def test_activate_upgrade_candidate_replaces_windows_hardlink_launcher(monkeypatch, tmp_path):
    from vibe import upgrade

    launcher = tmp_path / ".local" / "bin" / "vibe.exe"
    old_generation = tmp_path / "home" / "runtime" / "install-generations" / "old"
    candidate = tmp_path / "home" / "runtime" / "install-generations" / "new" / "bin" / "vibe.exe"
    launcher.parent.mkdir(parents=True)
    old_launcher = old_generation / "bin" / "vibe.exe"
    old_launcher.parent.mkdir(parents=True)
    candidate.parent.mkdir(parents=True)
    old_launcher.write_text("old\n", encoding="utf-8")
    os.link(old_launcher, launcher)
    os.utime(old_generation, (0, 0))
    candidate.write_text("new\n", encoding="utf-8")
    candidate.chmod(0o755)
    activation = upgrade.AtomicActivation(launcher=launcher, candidate_launcher=candidate)
    monkeypatch.setattr(upgrade, "atomic_uv_install_root", lambda: tmp_path / "home" / "runtime" / "install-generations")
    monkeypatch.setattr(upgrade, "verify_upgrade_candidate", lambda _activation: upgrade.IntegrityResult(True, 1))

    upgrade.activate_upgrade_candidate(activation)

    assert launcher.is_symlink()
    assert launcher.resolve() == candidate.resolve()


def test_activation_retains_unidentified_directories_without_uv_artifacts(monkeypatch, tmp_path):
    from vibe import upgrade

    root = tmp_path / "generations"
    launcher = tmp_path / "bin" / "vibe"
    previous = root / "previous" / "bin" / "vibe"
    candidate = root / "candidate" / "bin" / "vibe"
    unrelated = root / "unrelated" / "bin" / "vibe"
    for path in (previous, candidate, unrelated):
        path.parent.mkdir(parents=True)
        path.write_text(path.parent.parent.name, encoding="utf-8")
        path.chmod(0o755)
    launcher.parent.mkdir(parents=True)
    launcher.symlink_to(previous)
    monkeypatch.setattr(upgrade, "atomic_uv_install_root", lambda: root)
    monkeypatch.setattr(upgrade, "verify_upgrade_candidate", lambda _activation: upgrade.IntegrityResult(True, 1))

    upgrade.activate_upgrade_candidate(upgrade.AtomicActivation(launcher, candidate, root / "previous"))

    assert launcher.resolve() == candidate.resolve()
    assert previous.exists()
    assert unrelated.exists()


def test_activation_compares_source_generation_by_filesystem_identity(monkeypatch, tmp_path):
    from vibe import upgrade

    physical_home = tmp_path / "physical-home"
    logical_home = tmp_path / "logical-home"
    logical_home.symlink_to(physical_home, target_is_directory=True)
    root = physical_home / "runtime" / "install-generations"
    source = root / "source" / "bin" / "vibe"
    launcher = tmp_path / "bin" / "vibe"
    source.parent.mkdir(parents=True)
    launcher.parent.mkdir()
    source.write_text("source", encoding="utf-8")
    launcher.symlink_to(source)
    monkeypatch.setattr(upgrade, "atomic_uv_install_root", lambda: root)

    activation = upgrade.AtomicActivation(
        launcher,
        root / "candidate" / "bin" / "vibe",
        logical_home / "runtime" / "install-generations" / "source" / "bin" / "vibe",
    )

    assert upgrade.atomic_activation_source_is_current(activation)


def test_activation_compares_a_conventional_launcher_snapshot(monkeypatch, tmp_path):
    from vibe import upgrade

    root = tmp_path / "runtime" / "install-generations"
    old = tmp_path / "legacy" / "old-vibe"
    new = tmp_path / "legacy" / "new-vibe"
    launcher = tmp_path / "bin" / "vibe"
    for path in (old, new):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(path.name, encoding="utf-8")
        path.chmod(0o755)
    launcher.parent.mkdir()
    launcher.symlink_to(old)
    monkeypatch.setattr(upgrade, "atomic_uv_install_root", lambda: root)
    activation = upgrade.AtomicActivation(launcher, root / "candidate" / "bin" / "vibe", old)

    assert upgrade.atomic_activation_source_is_current(activation)
    launcher.unlink()
    launcher.symlink_to(new)
    assert not upgrade.atomic_activation_source_is_current(activation)


def test_installer_activation_uses_the_shared_locked_boundary(monkeypatch, tmp_path):
    from vibe import upgrade

    events: list[str] = []

    class Lock:
        def __enter__(self):
            events.append("lock-enter")

        def __exit__(self, *_args):
            events.append("lock-exit")

    activation = upgrade.AtomicActivation(tmp_path / "vibe", tmp_path / "candidate")
    monkeypatch.setattr(upgrade, "atomic_upgrade_lock", Lock)
    monkeypatch.setattr(upgrade, "activation_block_reason", lambda _activation: None)
    monkeypatch.setattr(upgrade, "activate_upgrade_candidate", lambda _activation: events.append("activate"))

    upgrade.activate_installer_candidate(activation)

    assert events == ["lock-enter", "activate", "lock-exit"]


def test_installer_activation_reports_its_protocol_version(capsys):
    from vibe import cli

    assert cli._dispatch_installer_activation(["--protocol-version"]) == 0
    assert capsys.readouterr().out == "2\n"


def test_installer_activation_snapshot_comes_from_shared_launcher_identity(monkeypatch, tmp_path, capsys):
    from vibe import cli, upgrade

    root = tmp_path / "generations"
    generation = root / "active"
    target = generation / "bin" / "vibe"
    launcher = tmp_path / "bin" / "vibe"
    target.parent.mkdir(parents=True)
    launcher.parent.mkdir(parents=True)
    target.write_text("active\n", encoding="utf-8")
    launcher.symlink_to(target)
    monkeypatch.setattr(upgrade, "atomic_uv_install_root", lambda: root)
    monkeypatch.setattr(vibe.upgrade, "atomic_uv_install_root", lambda: root)

    assert cli._dispatch_installer_activation(["--snapshot", "--launcher", str(launcher)]) == 0
    assert capsys.readouterr().out == f"{generation.resolve()}\n"


def test_installer_rejects_a_snapshot_superseded_by_runtime_activation(monkeypatch, tmp_path):
    from vibe import upgrade

    root = tmp_path / "generations"
    launcher = tmp_path / "bin" / "vibe"
    old = root / "old" / "bin" / "vibe"
    runtime_candidate = root / "runtime" / "bin" / "vibe"
    installer_candidate = root / "installer" / "bin" / "vibe"
    for path in (old, runtime_candidate, installer_candidate):
        path.parent.mkdir(parents=True)
        path.write_text(path.parent.parent.name, encoding="utf-8")
        path.chmod(0o755)
    launcher.parent.mkdir(parents=True)
    launcher.symlink_to(old)
    installer_activation = upgrade.AtomicActivation(launcher, installer_candidate, root / "old")
    monkeypatch.setattr(upgrade, "atomic_uv_install_root", lambda: root)
    monkeypatch.setattr(upgrade, "restart_is_pending", lambda: False)
    monkeypatch.setattr(upgrade, "verify_upgrade_candidate", lambda _activation: upgrade.IntegrityResult(True, 1))

    upgrade.activate_upgrade_candidate(upgrade.AtomicActivation(launcher, runtime_candidate, root / "old"))

    with pytest.raises(RuntimeError, match="changed while the installer was staging"):
        upgrade.activate_installer_candidate(installer_activation)
    assert launcher.resolve() == runtime_candidate.resolve()


def test_verify_upgrade_candidate_follows_uv_launcher_to_tool_environment(monkeypatch, tmp_path):
    from vibe import upgrade

    launcher = tmp_path / "bin" / "vibe"
    tool_bin = tmp_path / "tools" / "avibe-os" / "bin"
    tool_bin.mkdir(parents=True)
    launcher.parent.mkdir(parents=True)
    launcher.symlink_to(tool_bin / "vibe")
    (tool_bin / "vibe").write_text("#!/bin/sh\n", encoding="utf-8")
    (tool_bin / "python3").write_text("#!/bin/sh\n", encoding="utf-8")
    (tool_bin / "vibe").chmod(0o755)
    (tool_bin / "python3").chmod(0o755)
    activation = upgrade.AtomicActivation(launcher=launcher, candidate_launcher=launcher)
    monkeypatch.setattr(upgrade, "verify_python_environment", lambda python: upgrade.IntegrityResult(True, 2))

    result = upgrade.verify_upgrade_candidate(activation)

    assert result.ok is True
    assert result.checked_files == 2


def test_verify_upgrade_candidate_searches_staged_tools_for_windows_python(monkeypatch, tmp_path):
    from vibe import upgrade

    root = tmp_path / "generations"
    candidate = root / "generation" / "bin" / "vibe.exe"
    python = root / "generation" / "tools" / "avibe-os" / "Scripts" / "python.exe"
    candidate.parent.mkdir(parents=True)
    python.parent.mkdir(parents=True)
    candidate.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    python.write_text("python\n", encoding="utf-8")
    candidate.chmod(0o755)
    python.chmod(0o755)
    monkeypatch.setattr(upgrade.os, "name", "nt")
    monkeypatch.setattr(upgrade, "atomic_uv_install_root", lambda: root)
    observed = {}

    def verify(path):
        observed["path"] = path
        return upgrade.IntegrityResult(True, 3)

    monkeypatch.setattr(upgrade, "verify_python_environment", verify)

    result = upgrade.verify_upgrade_candidate(upgrade.AtomicActivation(candidate, candidate))

    assert result.ok is True
    assert observed["path"] == python


def test_verify_upgrade_candidate_rejects_launcher_that_fails_startup_probe(monkeypatch, tmp_path):
    from vibe import upgrade

    candidate = tmp_path / "bin" / "vibe"
    candidate.parent.mkdir(parents=True)
    candidate.write_text("#!/bin/sh\nexit 9\n", encoding="utf-8")
    candidate.chmod(0o755)
    python = candidate.parent / "python3"
    python.write_text("#!/bin/sh\n", encoding="utf-8")
    python.chmod(0o755)
    monkeypatch.setattr(upgrade, "verify_python_environment", lambda _python: upgrade.IntegrityResult(True, 3))

    result = upgrade.verify_upgrade_candidate(upgrade.AtomicActivation(candidate, candidate))

    assert result.ok is False
    assert "launcher probe failed" in result.failures[0]


def test_atomic_activation_source_must_still_be_active_under_lock(monkeypatch, tmp_path):
    from vibe import upgrade

    root = tmp_path / "home" / "runtime" / "install-generations"
    old = root / "old" / "bin" / "vibe"
    new = root / "new" / "bin" / "vibe"
    launcher = tmp_path / ".local" / "bin" / "vibe"
    for path in (old, new):
        path.parent.mkdir(parents=True)
        path.write_text(path.parent.parent.name, encoding="utf-8")
        path.chmod(0o755)
    launcher.parent.mkdir(parents=True)
    launcher.symlink_to(old)
    monkeypatch.setattr(upgrade, "atomic_uv_install_root", lambda: root)
    activation = upgrade.AtomicActivation(launcher, root / "candidate" / "bin" / "vibe", root / "old")

    assert upgrade.atomic_activation_source_is_current(activation)
    launcher.unlink()
    launcher.symlink_to(new)
    assert not upgrade.atomic_activation_source_is_current(activation)


def test_launcher_generation_recognizes_windows_hardlink(monkeypatch, tmp_path):
    from vibe import upgrade

    root = tmp_path / "home" / "runtime" / "install-generations"
    generation = root / "old"
    source = generation / "bin" / "vibe.exe"
    launcher = tmp_path / ".local" / "bin" / "vibe.exe"
    source.parent.mkdir(parents=True)
    launcher.parent.mkdir(parents=True)
    source.write_text("old\n", encoding="utf-8")
    os.link(source, launcher)
    monkeypatch.setattr(upgrade, "atomic_uv_install_root", lambda: root)

    assert upgrade._launcher_generation(launcher, root) == generation


def test_launcher_generation_does_not_match_hardlink_inode_on_another_device(monkeypatch, tmp_path):
    from vibe import upgrade

    root = tmp_path / "home" / "runtime" / "install-generations"
    generation = root / "old"
    source = generation / "bin" / "vibe.exe"
    launcher = tmp_path / ".local" / "bin" / "vibe.exe"
    source.parent.mkdir(parents=True)
    launcher.parent.mkdir(parents=True)
    source.write_text("old\n", encoding="utf-8")
    launcher.write_text("old\n", encoding="utf-8")
    original_stat = Path.stat

    def fake_stat(path, *args, **kwargs):
        if path == launcher:
            return SimpleNamespace(st_dev=1, st_ino=7, st_mode=stat.S_IFREG)
        if path == source:
            return SimpleNamespace(st_dev=2, st_ino=7, st_mode=stat.S_IFREG)
        return original_stat(path, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", fake_stat)
    monkeypatch.setattr(upgrade, "atomic_uv_install_root", lambda: root)

    assert upgrade._generation_for_hardlink(launcher, root) is None


def test_hardlink_generation_lookup_degrades_when_root_cannot_be_enumerated(monkeypatch, tmp_path):
    from vibe import upgrade

    root = tmp_path / "home" / "runtime" / "install-generations"
    launcher = tmp_path / ".local" / "bin" / "vibe.exe"
    root.mkdir(parents=True)
    launcher.parent.mkdir(parents=True)
    launcher.write_text("launcher\n", encoding="utf-8")
    original_iterdir = Path.iterdir

    def denied(path):
        if path == root.resolve():
            raise PermissionError("denied")
        return original_iterdir(path)

    monkeypatch.setattr(Path, "iterdir", denied)
    monkeypatch.setattr(upgrade, "atomic_uv_install_root", lambda: root)

    assert upgrade._generation_for_hardlink(launcher, root) is None


def test_copy_marker_must_match_the_live_launcher(monkeypatch, tmp_path):
    from vibe import upgrade

    root = tmp_path / "home" / "runtime" / "install-generations"
    old = root / "old"
    current = root / "current"
    launcher = tmp_path / ".local" / "bin" / "vibe.exe"
    marker = launcher.parent / ".vibe.exe.avibe-generation"
    for generation, content in ((old, "old\n"), (current, "current\n")):
        candidate = generation / "bin" / "vibe.exe"
        candidate.parent.mkdir(parents=True)
        candidate.write_text(content, encoding="utf-8")
    launcher.parent.mkdir(parents=True)
    launcher.write_text("current\n", encoding="utf-8")
    monkeypatch.setattr(upgrade, "atomic_uv_install_root", lambda: root)

    marker.write_text(str(old), encoding="utf-8")
    assert upgrade._launcher_generation(launcher, root) is None

    marker.write_text(str(current), encoding="utf-8")
    assert upgrade._launcher_generation(launcher, root) == current.resolve()


def test_copy_marker_validation_reads_fresh_bytes_after_same_stat_replacement(
    monkeypatch, tmp_path,
):
    from vibe import upgrade

    root = tmp_path / "home" / "runtime" / "install-generations"
    generation = root / "current"
    launcher = tmp_path / ".local" / "bin" / "vibe.exe"
    marker = launcher.parent / ".vibe.exe.avibe-generation"
    candidate = generation / "bin" / "vibe.exe"
    candidate.parent.mkdir(parents=True)
    candidate.write_text("current\n", encoding="utf-8")
    launcher.parent.mkdir(parents=True)
    launcher.write_text("current\n", encoding="utf-8")
    marker.write_text(str(generation), encoding="utf-8")
    monkeypatch.setattr(upgrade, "atomic_uv_install_root", lambda: root)

    assert upgrade._launcher_generation(launcher, root) == generation.resolve()
    original_stat = launcher.stat()
    launcher.write_text("altered\n", encoding="utf-8")
    os.utime(launcher, ns=(original_stat.st_atime_ns, original_stat.st_mtime_ns))
    assert launcher.stat().st_size == original_stat.st_size
    assert launcher.stat().st_mtime_ns == original_stat.st_mtime_ns

    assert upgrade._launcher_generation(launcher, root) is None


@pytest.mark.parametrize("extensionless", [False, True])
def test_launcher_is_current_process_only_matches_windows_launcher(monkeypatch, tmp_path, extensionless):
    from vibe import upgrade

    launcher = tmp_path / "bin" / "vibe.exe"
    launcher.parent.mkdir()
    launcher.write_text("launcher\n", encoding="utf-8")
    monkeypatch.setattr(upgrade.os, "name", "nt")
    monkeypatch.setattr(upgrade.sys, "argv", [str(launcher.with_suffix("") if extensionless else launcher)])

    assert upgrade.launcher_is_current_process(launcher)
    assert not upgrade.launcher_is_current_process(tmp_path / "bin" / "other.exe")


@pytest.mark.parametrize("argv", [[], [""], ["service_main.py"], ["__main__.py"], ["python.exe"]])
def test_launcher_is_current_process_ignores_inherited_launcher_hint(monkeypatch, tmp_path, argv):
    from vibe import upgrade

    launcher = tmp_path / "bin" / "vibe.exe"
    launcher.parent.mkdir()
    launcher.write_text("launcher\n", encoding="utf-8")
    monkeypatch.setattr(upgrade.os, "name", "nt")
    monkeypatch.setattr(upgrade.sys, "argv", argv)
    monkeypatch.setenv("VIBE_CURRENT_EXECUTABLE", str(launcher))

    assert not upgrade.launcher_is_current_process(launcher)


def test_launcher_identity_resolves_executable_before_comparing_case_and_short_paths(monkeypatch):
    from vibe import upgrade
    import ntpath

    target = r"C:\Users\Long User Name\bin\vibe.EXE"
    short = r"C:\Users\LONGUS~1\bin\vibe"
    calls = []

    def realpath(path):
        calls.append(path)
        # Like Windows realpath, the short alias expands only for an existing
        # file. A synthetic extensionless path is not the loaded executable.
        return target if path == short + ".exe" else path

    monkeypatch.setattr(upgrade, "os", SimpleNamespace(name="nt", path=SimpleNamespace(
        expanduser=ntpath.expanduser, splitext=ntpath.splitext,
        normcase=ntpath.normcase, realpath=realpath,
    )))
    monkeypatch.setattr(upgrade.sys, "argv", [short])
    assert upgrade.launcher_is_current_process(target.lower())
    assert calls == [target.lower(), short + ".exe"]


def test_launcher_identity_is_windows_only(monkeypatch, tmp_path):
    from vibe import upgrade

    launcher = tmp_path / "vibe"
    monkeypatch.setattr(upgrade, "os", SimpleNamespace(name="posix"))
    monkeypatch.setattr(upgrade.sys, "argv", [str(launcher)])
    assert not upgrade.launcher_is_current_process(launcher)


@pytest.mark.parametrize("parent_kind", ["launcher", "python", "missing", "inaccessible"])
def test_deferred_wait_owns_the_matching_console_trampoline_only(monkeypatch, tmp_path, parent_kind):
    import psutil
    from vibe import upgrade

    launcher = tmp_path / "vibe.exe"
    parent = SimpleNamespace(pid=123, exe=lambda: str(launcher if parent_kind == "launcher" else tmp_path / "python.exe"))

    def process(pid):
        assert pid == 456
        if parent_kind == "inaccessible":
            raise psutil.AccessDenied(pid)
        return SimpleNamespace(parent=lambda: None if parent_kind == "missing" else parent)

    monkeypatch.setattr(psutil, "Process", process)
    monkeypatch.setattr(upgrade, "os", SimpleNamespace(name="nt", path=os.path))
    assert upgrade._launcher_wait_pid(launcher, 456) == (123 if parent_kind == "launcher" else 456)


def test_deferred_activation_dispatch_activates_then_schedules_restart(monkeypatch, tmp_path):
    from vibe import cli

    launcher = tmp_path / "bin" / "vibe.exe"
    candidate = tmp_path / "generation" / "bin" / "vibe.exe"
    calls: list[str] = []
    monkeypatch.setattr(vibe.runtime, "pid_alive", lambda _pid: False)
    monkeypatch.setattr(vibe.upgrade, "atomic_upgrade_lock", lambda: nullcontext())
    monkeypatch.setattr(vibe.upgrade, "activation_block_reason", lambda _activation: None)
    monkeypatch.setattr(
        vibe.upgrade,
        "activate_upgrade_candidate",
        lambda _activation: calls.append("activate") or vibe_upgrade.ActivationOutcome(launcher),
    )
    monkeypatch.setattr(vibe.restart_supervisor, "schedule_restart", lambda **_kwargs: calls.append("restart"))

    result = cli._dispatch_deferred_upgrade_activation(
        [
            "--parent-pid",
            "123",
            "--launcher",
            str(launcher),
            "--candidate",
            str(candidate),
            "--restart",
        ]
    )

    assert result == 0
    assert calls == ["activate", "restart"]


def test_deferred_activation_seeds_restart_before_releasing_install_lock(monkeypatch, tmp_path):
    from vibe import cli

    events: list[str] = []

    class Lock:
        def __enter__(self):
            events.append("lock-enter")

        def __exit__(self, *_args):
            events.append("lock-exit")

    monkeypatch.setattr(vibe.runtime, "pid_alive", lambda _pid: False)
    monkeypatch.setattr(vibe.upgrade, "atomic_upgrade_lock", Lock)
    monkeypatch.setattr(vibe.upgrade, "activation_block_reason", lambda _activation: None)
    monkeypatch.setattr(
        vibe.upgrade,
        "activate_upgrade_candidate",
        lambda _activation: events.append("activate") or vibe_upgrade.ActivationOutcome(tmp_path / "vibe.exe"),
    )
    monkeypatch.setattr(vibe.restart_supervisor, "schedule_restart", lambda **_kwargs: events.append("restart"))

    result = cli._dispatch_deferred_upgrade_activation(
        [
            "--parent-pid",
            "123",
            "--launcher",
            str(tmp_path / "vibe.exe"),
            "--candidate",
            str(tmp_path / "candidate.exe"),
            "--restart",
        ]
    )

    assert result == 0
    assert events == ["lock-enter", "activate", "restart", "lock-exit"]


def test_deferred_activation_notice_failure_does_not_skip_restart(monkeypatch, tmp_path):
    from vibe import cli

    events: list[str] = []
    launcher = tmp_path / "vibe.exe"

    monkeypatch.setattr(vibe.runtime, "pid_alive", lambda _pid: False)
    monkeypatch.setattr(vibe.upgrade, "atomic_upgrade_lock", lambda: nullcontext())
    monkeypatch.setattr(vibe.upgrade, "activation_block_reason", lambda _activation: None)
    monkeypatch.setattr(
        vibe.upgrade,
        "activate_upgrade_candidate",
        lambda _activation: events.append("activate") or vibe_upgrade.ActivationOutcome(launcher),
    )
    monkeypatch.setattr(vibe.restart_supervisor, "schedule_restart", lambda **_kwargs: events.append("restart"))
    monkeypatch.setattr(
        vibe.upgrade,
        "format_activation_failures",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("notice failed")),
    )

    result = cli._dispatch_deferred_upgrade_activation(
        [
            "--parent-pid",
            "123",
            "--launcher",
            str(launcher),
            "--candidate",
            str(tmp_path / "candidate.exe"),
            "--restart",
        ]
    )

    assert result == 0
    assert events == ["activate", "restart"]


def test_deferred_offline_activation_prepares_show_runtime_after_releasing_lock(
    monkeypatch, tmp_path,
):
    from vibe import cli

    events: list[str] = []
    launcher = tmp_path / "vibe.exe"

    class Lock:
        def __enter__(self):
            events.append("lock-enter")

        def __exit__(self, *_args):
            events.append("lock-exit")

    monkeypatch.setattr(vibe.runtime, "pid_alive", lambda _pid: False)
    monkeypatch.setattr(vibe.upgrade, "atomic_upgrade_lock", Lock)
    monkeypatch.setattr(vibe.upgrade, "activation_block_reason", lambda _activation: None)
    monkeypatch.setattr(
        vibe.upgrade,
        "activate_upgrade_candidate",
        lambda _activation: events.append("activate") or vibe_upgrade.ActivationOutcome(launcher),
    )
    monkeypatch.setattr(
        cli,
        "_prepare_show_runtime_after_install",
        lambda path: events.append(f"prepare:{path}"),
    )
    monkeypatch.setattr(
        vibe.upgrade,
        "format_activation_failures",
        lambda *_args, **_kwargs: events.append("notice") or None,
    )

    result = cli._dispatch_deferred_upgrade_activation(
        [
            "--parent-pid",
            "123",
            "--launcher",
            str(launcher),
            "--candidate",
            str(tmp_path / "candidate.exe"),
            "--prepare-show-runtime",
        ]
    )

    assert result == 0
    assert events == ["lock-enter", "activate", "lock-exit", f"prepare:{launcher}", "notice"]


def test_deferred_offline_activation_prepare_failure_is_truthful(
    monkeypatch, tmp_path, capsys,
):
    from vibe import cli

    events: list[str] = []
    launcher = tmp_path / "vibe.exe"
    monkeypatch.setattr(vibe.runtime, "pid_alive", lambda _pid: False)
    monkeypatch.setattr(vibe.upgrade, "atomic_upgrade_lock", lambda: nullcontext())
    monkeypatch.setattr(vibe.upgrade, "activation_block_reason", lambda _activation: None)
    monkeypatch.setattr(
        vibe.upgrade,
        "activate_upgrade_candidate",
        lambda _activation: events.append("activate") or vibe_upgrade.ActivationOutcome(launcher),
    )
    monkeypatch.setattr(
        cli,
        "_prepare_show_runtime_after_install",
        lambda _path: (_ for _ in ()).throw(RuntimeError("runtime unavailable")),
    )
    monkeypatch.setattr(cli, "_emit_activation_notice", lambda _outcome: events.append("notice"))

    result = cli._dispatch_deferred_upgrade_activation(
        [
            "--parent-pid",
            "123",
            "--launcher",
            str(launcher),
            "--candidate",
            str(tmp_path / "candidate.exe"),
            "--prepare-show-runtime",
        ]
    )

    assert result == 1
    assert events == ["activate"]
    assert "Show Runtime preparation failed: runtime unavailable" in capsys.readouterr().err


def test_deferred_upgrade_activation_uses_candidate_python(monkeypatch, tmp_path):
    from vibe import upgrade

    launcher = tmp_path / ".local" / "bin" / "vibe.exe"
    candidate = tmp_path / "generation" / "bin" / "vibe.exe"
    candidate_python = tmp_path / "generation" / "tools" / "avibe-os" / "Scripts" / "python.exe"
    candidate.parent.mkdir(parents=True)
    candidate_python.parent.mkdir(parents=True)
    candidate.write_text("candidate\n", encoding="utf-8")
    candidate_python.write_text("python\n", encoding="utf-8")
    base = tmp_path / '基础 Python' / 'python.exe'
    base.parent.mkdir()
    base.touch()
    (candidate_python.parent.parent / 'pyvenv.cfg').write_text(f'home = {base.parent}\n', encoding='utf-8')
    monkeypatch.setattr(upgrade.runtime_mod, 'sys', SimpleNamespace(platform='win32', executable='other'))
    monkeypatch.setattr(upgrade.runtime_mod, 'isolated_subprocess_kwargs', lambda *, console: {'creationflags': 0x8000200} if not console else {})
    activation = AtomicActivation(launcher, candidate, tmp_path / "generation")
    calls = {}

    monkeypatch.setattr(upgrade, "atomic_uv_install_root", lambda: tmp_path)
    monkeypatch.setattr(upgrade, "_candidate_python", lambda _candidate: candidate_python)
    monkeypatch.setattr(upgrade.runtime_mod, "process_create_time", lambda _pid: 123.0)
    monkeypatch.setattr(upgrade, "get_safe_cwd", lambda: str(tmp_path))
    monkeypatch.setattr(upgrade, "isolated_probe_environment", lambda: {"PATH": "clean"})
    monkeypatch.setattr(upgrade.config_paths, "get_logs_dir", lambda: tmp_path / "logs")

    class Process:
        pid = 456

    def fake_popen(command, **kwargs):
        calls["command"] = command
        calls["kwargs"] = kwargs
        return Process()

    monkeypatch.setattr(upgrade.subprocess, "Popen", fake_popen)

    process = defer_upgrade_activation(
        activation,
        parent_pid=123,
        restart_required=True,
        prepare_show_runtime=True,
    )

    assert process.pid == 456
    assert calls["command"][:4] == [str(candidate_python), "-c", "from vibe.cli import main; main()", "__activate-upgrade"]
    assert "--parent-pid" in calls["command"]
    assert "--restart" in calls["command"]
    assert "--prepare-show-runtime" in calls["command"]
    assert calls["kwargs"]["env"] == {"PATH": "clean", '__PYVENV_LAUNCHER__': str(candidate_python)}
    assert calls['kwargs']['executable'] == str(base)
    assert calls['kwargs']['creationflags'] == 0x8000200
    assert process.activation_log_path.parent == tmp_path / "logs"
    assert (candidate.parent.parent / ".avibe-installing").read_text() == "456"


def test_deferred_activation_rejects_missing_source_when_launcher_changed(monkeypatch, tmp_path):
    from vibe import cli

    calls: list[str] = []
    monkeypatch.setattr(vibe.runtime, "pid_alive", lambda _pid: False)
    monkeypatch.setattr(vibe.upgrade, "atomic_upgrade_lock", lambda: nullcontext())
    monkeypatch.setattr(vibe.upgrade, "activation_block_reason", lambda _activation: "superseded")
    monkeypatch.setattr(vibe.upgrade, "discard_atomic_uv_install_generation", lambda _path: calls.append("discard"))
    monkeypatch.setattr(vibe.upgrade, "activate_upgrade_candidate", lambda _activation: calls.append("activate"))

    result = cli._dispatch_deferred_upgrade_activation(
        ["--parent-pid", "123", "--launcher", str(tmp_path / "vibe.exe"), "--candidate", str(tmp_path / "candidate")]
    )

    assert result == 1
    assert calls == ["discard"]


def test_cli_launcher_path_uses_hardlinked_generation(monkeypatch, tmp_path):
    from vibe import upgrade

    root = tmp_path / "home" / "runtime" / "install-generations"
    generation = root / "old"
    source = generation / "bin" / "vibe.exe"
    launcher = tmp_path / ".local" / "bin" / "vibe.exe"
    source.parent.mkdir(parents=True)
    launcher.parent.mkdir(parents=True)
    source.write_text("old\n", encoding="utf-8")
    source.chmod(0o755)
    os.link(source, launcher)
    monkeypatch.setattr(upgrade, "atomic_uv_install_root", lambda: root)

    saved = ServiceLauncher(python=str(launcher), main="service_main.py")

    assert upgrade.get_cli_launcher_path(saved) == source


def test_activate_upgrade_candidate_falls_back_to_hardlink(monkeypatch, tmp_path):
    from vibe import upgrade

    launcher = tmp_path / ".local" / "bin" / "vibe"
    candidate = tmp_path / "generation" / "bin" / "vibe"
    launcher.parent.mkdir(parents=True)
    candidate.parent.mkdir(parents=True)
    launcher.write_text("old\n", encoding="utf-8")
    candidate.write_text("new\n", encoding="utf-8")
    candidate.chmod(0o755)
    activation = upgrade.AtomicActivation(launcher=launcher, candidate_launcher=candidate)
    monkeypatch.setattr(upgrade, "verify_upgrade_candidate", lambda _activation: upgrade.IntegrityResult(True, 1))
    monkeypatch.setattr(Path, "symlink_to", lambda self, _target: (_ for _ in ()).throw(OSError("symlink denied")))

    upgrade.activate_upgrade_candidate(activation)

    assert not launcher.is_symlink()
    assert launcher.read_text(encoding="utf-8") == "new\n"


def test_activate_upgrade_candidate_falls_back_to_copy_when_links_fail(monkeypatch, tmp_path):
    from vibe import upgrade

    launcher = tmp_path / ".local" / "bin" / "vibe"
    root = tmp_path / "home" / "runtime" / "install-generations"
    candidate = root / "generation" / "bin" / "vibe"
    launcher.parent.mkdir(parents=True)
    candidate.parent.mkdir(parents=True)
    launcher.write_text("old\n", encoding="utf-8")
    candidate.write_text("new\n", encoding="utf-8")
    candidate.chmod(0o755)
    activation = upgrade.AtomicActivation(launcher=launcher, candidate_launcher=candidate)
    monkeypatch.setattr(upgrade, "atomic_uv_install_root", lambda: root)
    monkeypatch.setattr(upgrade, "verify_upgrade_candidate", lambda _activation: upgrade.IntegrityResult(True, 1))
    monkeypatch.setattr(Path, "symlink_to", lambda self, _target: (_ for _ in ()).throw(OSError("symlink denied")))
    monkeypatch.setattr(upgrade.os, "link", lambda _target, _replacement: (_ for _ in ()).throw(OSError("cross-device link")))

    upgrade.activate_upgrade_candidate(activation)

    assert not launcher.is_symlink()
    assert launcher.read_text(encoding="utf-8") == "new\n"
    assert upgrade._launcher_generation(launcher, root) == root / "generation"


def test_is_uv_tool_install_uses_logical_atomic_generation_path(monkeypatch, tmp_path):
    from vibe import upgrade

    root = tmp_path / "home" / "runtime" / "install-generations"
    executable = root / "generation" / "tools" / "avibe-os" / "bin" / "python3"
    executable.parent.mkdir(parents=True)
    executable.write_text("#!/bin/sh\n", encoding="utf-8")
    executable.chmod(0o755)
    monkeypatch.setattr(upgrade, "atomic_uv_install_root", lambda: root)

    assert upgrade.is_uv_tool_install(str(executable))


def test_custom_legacy_bin_is_a_stable_launcher_without_uv_environment(monkeypatch, tmp_path):
    from vibe import upgrade

    launcher = tmp_path / "custom-tools" / "vibe.exe"
    launcher.parent.mkdir(parents=True)
    launcher.write_text("launcher\n", encoding="utf-8")
    launcher.chmod(0o755)
    monkeypatch.delenv("UV_TOOL_BIN_DIR", raising=False)

    assert upgrade._is_stable_launcher_path(launcher)


def test_uv_environment_entry_point_is_not_a_stable_launcher(monkeypatch, tmp_path):
    from vibe import upgrade

    root = tmp_path / "home" / "runtime" / "install-generations"
    launcher = root / "generation" / "tools" / "avibe-os" / "bin" / "vibe.exe"
    monkeypatch.setattr(upgrade, "atomic_uv_install_root", lambda: root)

    assert not upgrade._is_stable_launcher_path(launcher)


def test_restart_is_pending_until_the_seed_marker_is_terminal(monkeypatch, tmp_path):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    status = runtime.get_restart_status_path()
    status.parent.mkdir(parents=True)
    runtime.write_json(status, {"state": "scheduled", "supervisor_pid": None})

    assert restart_is_pending()

    runtime.write_json(status, {"state": "succeeded", "supervisor_pid": None})
    assert not restart_is_pending()


def test_legacy_restart_record_expires_even_when_its_pid_was_reused(monkeypatch, tmp_path):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    status = runtime.get_restart_status_path()
    status.parent.mkdir(parents=True)
    runtime.write_json(status, {"state": "scheduled", "supervisor_pid": 456})
    os.utime(status, (0, 0))
    monkeypatch.setattr(runtime, "pid_alive", lambda pid: pid == 456)

    assert not restart_is_pending()


def test_restart_state_with_a_non_object_shape_is_not_pending(monkeypatch, tmp_path):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    status = runtime.get_restart_status_path()
    status.parent.mkdir(parents=True)
    status.write_text("[]", encoding="utf-8")

    assert not restart_is_pending()


@pytest.mark.parametrize("tools_path", [Path("uv/tools"), Path("tools")], ids=["bridged", "legacy"])
def test_doctor_resolves_hardlinked_atomic_generation(monkeypatch, tmp_path, tools_path):
    from vibe import upgrade

    root = tmp_path / "home" / "runtime" / "install-generations"
    generation = root / "old"
    launcher_source = generation / "bin" / "vibe.exe"
    launcher = tmp_path / ".local" / "bin" / "vibe.exe"
    site_packages = generation / tools_path / "avibe-os" / "lib" / "python3.12" / "site-packages"
    launcher_source.parent.mkdir(parents=True)
    site_packages.mkdir(parents=True)
    launcher.parent.mkdir(parents=True)
    launcher_source.write_text("launcher\n", encoding="utf-8")
    os.link(launcher_source, launcher)
    monkeypatch.setattr(upgrade, "atomic_uv_install_root", lambda: root)
    monkeypatch.setattr(vibe.upgrade, "atomic_uv_install_root", lambda: root)

    assert site_packages in cli._uv_tool_site_packages_for_vibe(launcher)


@pytest.mark.parametrize("method,split_cache,low_cache,eligible", [
    ("pip", False, False, False), ("uv", False, False, True),
    ("uv", True, False, False), ("uv", True, True, True),
])
def test_low_space_cli_advice_is_local_to_upgrade_and_status(monkeypatch, tmp_path, capsys, method, split_cache, low_cache, eligible):
    from core.update_checker import PackageFailure, UpdateState

    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    monkeypatch.setattr(cli, "__version__", "1.0")
    monkeypatch.setattr(cli, "get_latest_version", lambda: {"latest": "2.0", "has_update": True, "error": None})
    plan = UpgradePlan([method, "install"], {}, method)
    monkeypatch.setattr(vibe_upgrade, "build_upgrade_plan", lambda **_: plan)
    cache = tmp_path / "cache"
    cache.mkdir()
    monkeypatch.setattr(vibe_upgrade, "_uv_cache_path", lambda *_: cache)
    monkeypatch.setattr(vibe_upgrade.tempfile, "tempdir", str(tmp_path))
    monkeypatch.setattr(vibe_upgrade.sys, "prefix", str(tmp_path))
    if split_cache:
        original_stat = Path.stat

        def stat_on_test_devices(path, *args, **kwargs):
            result = original_stat(path, *args, **kwargs)
            if path == cache:
                fields = list(result)
                fields[stat.ST_DEV] = result.st_dev + 1
                return os.stat_result(fields)
            return result

        monkeypatch.setattr(Path, "stat", stat_on_test_devices)
    monkeypatch.setattr(vibe_upgrade, "disk_usage", lambda path: SimpleNamespace(free=1 if (path == cache) == low_cache else 8 * 1024**3))
    monkeypatch.setattr(cli, "_runtime_process_was_running", lambda: False)
    assert cli.cmd_upgrade() == 1
    output = capsys.readouterr().out
    hint = "Old package files may be taking the space: uv cache prune frees them."
    assert "the update didn't start; nothing was changed" in output
    assert (hint in output) is eligible
    state = UpdateState(package_failure=PackageFailure("2.0", 3, "insufficient_free_space", None, 200_000_000, 100_000_000, "/Data", cache_hint_eligible=eligible))
    state.save()
    monkeypatch.setattr(cli, "_render_status", lambda: "{}")
    assert cli.cmd_status() == 0
    status = json.loads(capsys.readouterr().out)["auto_update_status"]
    assert status["state"] == "paused" and status["cache_hint_eligible"] is eligible
    if eligible:
        assert status["hint"] == hint
    else:
        assert "hint" not in status
    assert "Free at least 0.1 GB on the disk that holds /Data" in status["message"]
    assert "hint" not in UpdateState.load().package_status("1.0")  # Only the CLI recommends pruning.


@pytest.mark.parametrize(("diagnostic", "reason"), [
    ("uv: No space left on device (os error 28)", "enospc"),
    ("ThreadPoolBuildError { kind: IOError(Os { code: 11, kind: WouldBlock, "
     'message: "Resource temporarily unavailable" }) }\nFailed to read package.whl', "process_limit"),
    ("fork: retry: Resource temporarily unavailable", "process_limit"),
    ("pthread_create failed: EAGAIN", "process_limit"),
    ("RuntimeError: can't start new thread", "process_limit"),
    (None, "process_limit"),  # installer itself could not be spawned
    ("lock: Resource temporarily unavailable (os error 11)", "install_failed"),
    ("ThreadPoolBuildError: permission denied", "permission_denied"),
    ("connection reset: Resource temporarily unavailable", "network_unreachable"),
])
def test_do_upgrade_keeps_active_launcher_when_staged_install_fails(monkeypatch, tmp_path, diagnostic, reason):
    launcher = tmp_path / "bin" / "vibe"
    old = tmp_path / "old" / "vibe"
    root = tmp_path / "generations"
    monkeypatch.setattr(vibe_upgrade, "atomic_uv_install_root", lambda: root)
    candidate = root / "generation" / "bin" / "vibe"
    old.parent.mkdir(parents=True)
    candidate.parent.mkdir(parents=True)
    old.write_text("old\n", encoding="utf-8")
    candidate.write_text("partial\n", encoding="utf-8")
    candidate.chmod(0o755)
    launcher.parent.mkdir(parents=True)
    launcher.symlink_to(old)
    plan = UpgradePlan(
        command=["uv", "tool", "install", "avibe-os", "--upgrade"],
        env={},
        method="uv",
        activation=AtomicActivation(launcher, candidate),
    )
    monkeypatch.setattr(api, "build_upgrade_plan", lambda **kwargs: plan)
    monkeypatch.setattr(api, "get_running_vibe_path", lambda: str(launcher))
    monkeypatch.setattr(api, "_runtime_process_was_running", lambda: False)
    def fail_install(*args, **kwargs):
        if diagnostic is None:
            import errno

            raise BlockingIOError(errno.EAGAIN, "Resource temporarily unavailable")
        return subprocess.CompletedProcess(plan.command, 1, stdout="", stderr=diagnostic)

    monkeypatch.setattr(api.subprocess, "run", fail_install)
    result = api.do_upgrade(auto_restart=False)

    assert result["install_failure"] == reason
    assert not candidate.parent.parent.exists()
    assert result["ok"] is False
    assert result["upgrade_result"] == {
        "state": "install_failed", "installed_version": None, "running_version": vibe.__version__,
    }
    assert not result["restarting"] and result["output"]
    assert launcher.resolve() == old.resolve()


def test_cmd_upgrade_reports_peer_activation_failures(monkeypatch, tmp_path, capsys):
    expected = "Update activated the new version"
    launcher = tmp_path / "activated home 空格" / "vibe"
    peer = tmp_path / "peer home 空格" / "稳定-vibe"
    outcome = vibe_upgrade.ActivationOutcome(
        activated_launcher=launcher,
        peer_failures=(
            vibe_upgrade.LauncherActivationFailure(peer, "permission denied", "permission_denied"),
        ),
    )
    plan = UpgradePlan(
        command=["uv", "tool", "install", "avibe-os", "--upgrade"],
        env={},
        method="uv",
        activation=AtomicActivation(launcher, tmp_path / "candidate" / "vibe"),
    )
    monkeypatch.setattr(cli, "get_latest_version", lambda: {
        "error": None, "has_update": True, "latest": "2.2.0",
    })
    monkeypatch.setattr(cli, "cache_running_vibe_path", lambda: str(launcher))
    monkeypatch.setattr(vibe.upgrade, "build_upgrade_plan", lambda **_kwargs: plan)
    monkeypatch.setattr(cli, "_runtime_process_was_running", lambda: False)
    monkeypatch.setattr(vibe.upgrade, "activate_upgrade_candidate", lambda _activation: outcome)
    monkeypatch.setattr(
        vibe.upgrade,
        "execute_upgrade_plan",
        lambda *_args, **_kwargs: subprocess.CompletedProcess(plan.command, 0, stdout="done", stderr=""),
    )
    monkeypatch.setattr(cli, "_prepare_show_runtime_after_install", lambda *_args: None)
    monkeypatch.setattr(
        cli.subprocess,
        "run",
        lambda cmd, **kwargs: subprocess.CompletedProcess(cmd, 0, stdout="done", stderr=""),
    )

    assert cli.cmd_upgrade() == 0
    output = capsys.readouterr().out
    assert expected in output
    assert str(peer) in output
    assert "permission denied" in output
    assert "doctor repair stable-launchers" in output
    assert str(launcher) in output


def test_cmd_upgrade_prepares_show_runtime_before_activation_notice(monkeypatch, tmp_path):
    launcher = tmp_path / "activated-vibe"
    outcome = vibe_upgrade.ActivationOutcome(activated_launcher=launcher)
    plan = UpgradePlan(
        command=["uv", "tool", "install", "avibe-os", "--upgrade"],
        env={},
        method="uv",
        activation=AtomicActivation(launcher, tmp_path / "candidate" / "vibe"),
    )
    events: list[str] = []
    monkeypatch.setattr(cli, "get_latest_version", lambda: {
        "error": None, "has_update": True, "latest": "2.2.0",
    })
    monkeypatch.setattr(cli, "cache_running_vibe_path", lambda: str(launcher))
    monkeypatch.setattr(vibe.upgrade, "build_upgrade_plan", lambda **_kwargs: plan)
    monkeypatch.setattr(cli, "_runtime_process_was_running", lambda: False)
    monkeypatch.setattr(vibe.upgrade, "activate_upgrade_candidate", lambda _activation: events.append("activate") or outcome)
    monkeypatch.setattr(
        vibe.upgrade,
        "execute_upgrade_plan",
        lambda *_args, **_kwargs: subprocess.CompletedProcess(plan.command, 0, stdout="done", stderr=""),
    )
    monkeypatch.setattr(cli, "_prepare_show_runtime_after_install", lambda _path: events.append("prepare"))
    monkeypatch.setattr(
        vibe.upgrade,
        "format_activation_failures",
        lambda *_args, **_kwargs: events.append("notice") or None,
    )

    assert cli.cmd_upgrade() == 0
    assert events == ["activate", "prepare", "notice"]


NOT_READY = ["not all of its tools are ready", "no space left", "vibe runtime prepare"]


@pytest.mark.parametrize("tools,hints", [
    ((0, ""), []),
    ((0, "a warning of some library"), []),
    # The exit code is that of the Show Runtime and Git alone.
    ((0, "a warning of some library\naskill not ready: no space left"), NOT_READY),
    ((1, "git runtime not ready: no space left"), NOT_READY),
    (subprocess.TimeoutExpired("vibe", 600), ["preparing its tools did not finish", "longer than 10 minutes", "vibe runtime prepare"]),
    (OSError("no such program"), ["preparing its tools did not finish", "no such program", "vibe runtime prepare"]),
])
def test_cmd_upgrade_says_first_that_it_is_done_and_then_what_is_not_ready(monkeypatch, tmp_path, capsys, tools, hints):
    """Avibe does not run: the update, its tools, and one sentence about the next start. In that order, and each only if it holds."""
    _upgrade_while_stopped(monkeypatch, tmp_path, tools)
    assert cli.cmd_upgrade() == 0
    said = capsys.readouterr().out
    order = ["This can take a few minutes", "Update successful!", "Preparing the tools", *hints, "Avibe was not running"]
    assert [said.index(each) for each in order] == sorted(said.index(each) for each in order)
    assert "failed" not in said and "a warning of some library" not in said and ("Avibe is updated, but" in said) is bool(hints)


def _upgrade_while_stopped(monkeypatch, tmp_path, tools):
    monkeypatch.delenv("VIBE_INSTALL_SKIP_SHOW_RUNTIME", raising=False)
    plan = UpgradePlan(command=["pip", "install"], env=None, method="pip")
    monkeypatch.setattr(cli, "get_latest_version", lambda: {"error": None, "has_update": True, "latest": "2.2.0"})
    monkeypatch.setattr(cli, "cache_running_vibe_path", lambda: "/custom/bin/vibe")
    monkeypatch.setattr(vibe.upgrade, "build_upgrade_plan", lambda **_kwargs: plan)
    monkeypatch.setattr(vibe.upgrade, "get_safe_cwd", lambda: str(tmp_path))
    monkeypatch.setattr(cli, "_runtime_process_was_running", lambda: False)
    monkeypatch.setattr("core.install_integrity.verify_python_environment", lambda _python: SimpleNamespace(ok=True, detail=""))

    def run(command, **_kwargs):
        if "prepare" not in command:
            return subprocess.CompletedProcess(command, 0, stdout="", stderr="")
        if isinstance(tools, Exception):
            raise tools
        return subprocess.CompletedProcess(command, tools[0], stdout="", stderr=tools[1])

    monkeypatch.setattr(cli.subprocess, "run", run)


def test_cmd_upgrade_never_takes_back_that_it_is_done(monkeypatch, tmp_path, capsys):
    _upgrade_while_stopped(monkeypatch, tmp_path, (0, ""))

    def breaks(_path):
        raise UnicodeEncodeError("ascii", "é", 0, 1, "ordinal not in range")

    monkeypatch.setattr(cli, "_prepare_show_runtime_after_install", breaks)
    assert cli.cmd_upgrade() == 0
    said = capsys.readouterr()
    assert "Update successful!" in said.out and "Update failed" not in said.out + said.err


def test_cmd_upgrade_does_not_say_that_it_updates_where_it_refuses(monkeypatch, tmp_path, capsys):
    _upgrade_while_stopped(monkeypatch, tmp_path, (0, ""))
    monkeypatch.setattr(vibe.upgrade, "restart_is_pending", lambda: True)
    assert cli.cmd_upgrade() == 1
    assert "Updating." not in capsys.readouterr().out


def test_a_long_wait_says_that_it_goes_on_and_then_falls_silent(capsys):
    with cli._say_that_it_goes_on("Still updating.", every=0.02):
        time.sleep(0.15)
    said = capsys.readouterr().out.splitlines()
    assert len(said) >= 2 and all(each.startswith("Still updating. ") and each.endswith(" seconds so far.") for each in said)
    time.sleep(0.06)
    assert capsys.readouterr().out == ""


def test_a_long_wait_ends_with_what_went_wrong_in_it(capsys):
    with pytest.raises(subprocess.TimeoutExpired), cli._say_that_it_goes_on("Still updating."):
        raise subprocess.TimeoutExpired("pip", 1)
    assert capsys.readouterr().out == ""


PACKAGE_UNDER_TEST = "2.0.0"


def test_package_build_refuses_an_offer_that_is_not_newer(monkeypatch):
    # The path a stable release build takes: a package build at 3.2.8 offered an older release.
    monkeypatch.setattr("vibe.__version__", "3.2.8")
    monkeypatch.setattr(api, "get_build_identity", lambda: SimpleNamespace(kind="package"))
    monkeypatch.setattr(api, "is_desktop_managed_runtime", lambda: False)
    monkeypatch.setattr(api, "get_running_vibe_path", lambda: "/custom/bin/vibe")
    monkeypatch.setattr(api, "get_version_info", lambda **_kwargs: {"latest": "3.0.15rc1", "has_update": True})

    result = api.do_upgrade(auto_restart=False)

    assert result["ok"] is False
    assert result["code"] == "no_update"


def test_do_upgrade_includes_peer_activation_failures_in_output(monkeypatch, tmp_path):
    # The package under test is older than every release these tests offer, whatever version this
    # checkout carries: a stable release build stamps its real version before these run.
    monkeypatch.setattr("vibe.__version__", PACKAGE_UNDER_TEST)
    launcher = tmp_path / "activated-vibe"
    peer = tmp_path / "peer-vibe"
    outcome = vibe_upgrade.ActivationOutcome(
        activated_launcher=launcher,
        peer_failures=(vibe_upgrade.LauncherActivationFailure(peer, "transient I/O failure"),),
    )
    plan = UpgradePlan(
        command=["uv", "tool", "install", "avibe-os", "--upgrade"],
        env={},
        method="uv",
        activation=AtomicActivation(launcher, tmp_path / "candidate" / "vibe"),
    )
    monkeypatch.setattr(api, "get_version_info", lambda: {"latest": "2.2.0", "has_update": True})
    monkeypatch.setattr(api, "get_running_vibe_path", lambda: str(launcher))
    monkeypatch.setattr(api, "build_upgrade_plan", lambda **_kwargs: plan)
    monkeypatch.setattr(api, "_runtime_process_was_running", lambda: False)
    monkeypatch.setattr(api, "_configured_backend_language", lambda: "zh")
    monkeypatch.setattr(api, "activate_upgrade_candidate", lambda _activation: outcome)
    monkeypatch.setattr(
        api,
        "execute_upgrade_plan",
        lambda *_args, **_kwargs: subprocess.CompletedProcess(plan.command, 0, stdout="done", stderr=""),
    )
    monkeypatch.setattr(api, "_prepare_show_runtime_after_upgrade", lambda *_args: None)
    monkeypatch.setattr(
        api.subprocess,
        "run",
        lambda cmd, **kwargs: subprocess.CompletedProcess(cmd, 0, stdout="done", stderr=""),
    )

    result = api.do_upgrade(auto_restart=False)

    assert result["ok"] is True
    assert "更新已激活新版本" in result["output"]
    assert str(peer) in result["output"]
    assert "transient I/O failure" in result["output"]
    assert "doctor repair stable-launchers" in result["output"]
    assert str(launcher) in result["output"]
    assert "请先处理所报告的原因" in result["output"]
    assert "其余仍受管理的稳定启动器" in result["output"]
    assert result["activation_notice"] == result["output"].split("\n\n", 1)[1]


def test_activation_repair_command_quotes_full_launcher_path(tmp_path):
    launcher = tmp_path / "activated home 空格" / "vibe"

    command = vibe_upgrade.activation_repair_command(launcher)

    assert command == shlex.join([
        str(launcher.absolute()),
        "doctor",
        "repair",
        "stable-launchers",
    ])


def test_activation_repair_command_is_power_shell_invocable(monkeypatch, tmp_path):
    launcher = tmp_path / "用户's home 空格" / "vibe.exe"

    class WindowsOsProxy:
        name = "nt"
        path = os.path

    monkeypatch.setattr(vibe_upgrade, "os", WindowsOsProxy())

    command = vibe_upgrade.activation_repair_command(launcher)

    escaped = str(launcher.absolute()).replace("'", "''")
    assert command == f"& '{escaped}' doctor repair stable-launchers"


@pytest.mark.parametrize(
    "reason_code",
    ["permission_denied", "launcher_changed_after_discovery", "move_failed"],
)
@pytest.mark.parametrize("language", ["en", "zh"])
def test_windows_activation_notices_label_powershell_for_each_failure(
    monkeypatch, tmp_path, reason_code, language,
):
    launcher = tmp_path / "用户's activated home 空格" / "vibe.exe"
    peer = tmp_path / "peer home 空格" / "稳定-vibe.exe"

    class WindowsOsProxy:
        name = "nt"
        path = os.path

    monkeypatch.setattr(vibe_upgrade, "os", WindowsOsProxy())
    outcome = vibe_upgrade.ActivationOutcome(
        activated_launcher=launcher,
        peer_failures=(
            vibe_upgrade.LauncherActivationFailure(
                peer,
                "the launcher changed after discovery"
                if reason_code == "launcher_changed_after_discovery"
                else "move failed",
                reason_code,
            ),
        ),
    )

    notice = vibe_upgrade.format_activation_failures(outcome, language)

    assert notice is not None
    assert "PowerShell" in notice
    if language == "en":
        assert "in PowerShell, run" in notice
        assert "In PowerShell, run" not in notice
    assert str(launcher.absolute()).replace("'", "''") in notice
    assert "doctor repair stable-launchers" in notice


@pytest.mark.parametrize('lookup_fails', [False, True])
def test_do_upgrade_surfaces_deferred_activation_log(monkeypatch, tmp_path, lookup_fails):
    # The package under test is older than every release these tests offer, whatever version this
    # checkout carries: a stable release build stamps its real version before these run.
    monkeypatch.setattr("vibe.__version__", PACKAGE_UNDER_TEST)
    launcher = tmp_path / "bin" / "vibe.exe"
    candidate = tmp_path / "generation" / "bin" / "vibe.exe"
    log_path = tmp_path / "logs" / "upgrade-activation-test.log"
    plan = UpgradePlan(
        command=["uv", "tool", "install", "avibe-os", "--upgrade"],
        env=None,
        method="uv",
        activation=AtomicActivation(launcher, candidate),
    )

    class WindowsOsProxy:
        name = "nt"

        def __getattr__(self, name):
            return getattr(os, name)

    monkeypatch.setattr(api, "os", WindowsOsProxy())
    monkeypatch.setattr(api, "build_upgrade_plan", lambda **_kwargs: plan)
    monkeypatch.setattr(api, "get_version_info", lambda: {"latest": "2.2.0", "has_update": True})
    monkeypatch.setattr(api, "get_running_vibe_path", lambda: str(launcher))
    monkeypatch.setattr(api, "_runtime_process_was_running", lambda: False)
    monkeypatch.setattr(api, "_configured_backend_language", lambda: "en")
    monkeypatch.setattr(api, "activation_block_reason", lambda _activation: None)
    monkeypatch.setattr(api, "launcher_is_current_process", lambda _launcher: True)
    monkeypatch.setattr(api, "verify_upgrade_candidate", lambda _activation: vibe_upgrade.IntegrityResult(True))
    monkeypatch.setattr(api, "defer_upgrade_activation", lambda *_args, **_kwargs: SimpleNamespace(
        activation_log_path=log_path,
    ))
    monkeypatch.setattr(
        api,
        "execute_upgrade_plan",
        lambda *_args, **_kwargs: subprocess.CompletedProcess(plan.command, 0, stdout="done", stderr=""),
    )
    monkeypatch.setattr(
        api.subprocess,
        "run",
        lambda cmd, **kwargs: subprocess.CompletedProcess(cmd, 0, stdout="done", stderr=""),
    )

    if lookup_fails:
        def fail_lookup(*args, **kwargs):
            raise OSError('base Python unavailable')
        monkeypatch.setattr(api, 'defer_upgrade_activation', fail_lookup)
    result = api.do_upgrade(auto_restart=False)
    if lookup_fails:
        assert result['ok'] is False
        assert result['message'] == 'base Python unavailable'
        return

    assert result["ok"] is True
    assert str(log_path) in result["output"]
    assert "deferred activation helper" in result["output"]
    assert result["activation_notice"] == "The deferred activation helper will record its result in " + str(log_path) + "."


def test_build_upgrade_plan_uses_env_package_spec(monkeypatch):
    monkeypatch.setenv("VIBE_UPGRADE_PACKAGE_SPEC", "/tmp/vibe_remote-9999.0.0-py3-none-any.whl")
    monkeypatch.setattr("vibe.upgrade.os.path.exists", lambda path: True)
    monkeypatch.setattr("vibe.upgrade.os.access", lambda path, mode: True)

    plan = build_upgrade_plan(
        python_executable="/tmp/.local/share/uv/tools/vibe-remote/bin/python",
        uv_path="/usr/local/bin/uv",
        vibe_path="/custom/bin/vibe",
        base_env={"PATH": "/usr/bin"},
    )

    assert plan.command == [
        "/usr/local/bin/uv",
        "tool",
        "install",
        "/tmp/vibe_remote-9999.0.0-py3-none-any.whl",
        "--python",
        ">=3.10",
        "--upgrade",
        "--force",
    ]


#: How each installer spells "do it even though you believe it is already done".
#: Written as a mapping rather than as two assertions so that an installer added
#: to `build_upgrade_plan` later fails this test until someone decides what its
#: word is, instead of silently shipping an exact install that can no-op.
FORCES_THE_INSTALL = {"uv": "--force", "pip": "--force-reinstall"}


def test_an_exact_plan_never_asks_for_an_upgrade_and_always_forces_the_install(monkeypatch):
    # Exact repairs must apply the requested version even when already installed.
    monkeypatch.setattr("vibe.upgrade.os.path.exists", lambda path: True)
    monkeypatch.setattr("vibe.upgrade.os.access", lambda path, mode: True)

    uv_plan = build_upgrade_plan(
        python_executable="/tmp/.local/share/uv/tools/avibe-os/bin/python",
        uv_path="/usr/local/bin/uv",
        vibe_path="/custom/bin/vibe",
        base_env={"PATH": "/usr/bin"},
        version="3.0.10",
        package_name="avibe-os",
    )
    assert uv_plan.method == "uv"
    assert uv_plan.command == [
        "/usr/local/bin/uv",
        "tool",
        "install",
        "avibe-os==3.0.10",
        "--python",
        ">=3.10",
        # Unconditional here: the version already installed is the newer one, so
        # without it uv reports the tool as satisfied and installs nothing.
        "--force",
    ]
    assert "--upgrade" not in uv_plan.command
    assert uv_plan.env["UV_TOOL_DIR"] != "/tmp/.local/share/uv/tools"
    assert uv_plan.activation is not None
    assert uv_plan.activation.launcher == Path("/custom/bin/vibe")
    assert Path(uv_plan.env["UV_TOOL_DIR"]).is_relative_to(vibe_upgrade.atomic_uv_install_root())

    pip_plan = build_upgrade_plan(
        python_executable="/usr/bin/python3",
        uv_path=None,
        base_env={"PATH": "/usr/bin"},
        version="3.0.10",
        package_name="avibe-os",
    )
    assert pip_plan.method == "pip"
    assert pip_plan.command == [
        "/usr/bin/python3",
        "-m",
        "pip",
        "install",
        "--force-reinstall",
        "avibe-os==3.0.10",
    ]

    for plan in (uv_plan, pip_plan):
        assert "--upgrade" not in plan.command
        assert FORCES_THE_INSTALL[plan.method] in plan.command


def test_do_upgrade_uses_upgrade_plan_env_and_restarts(monkeypatch):
    # The package under test is older than every release these tests offer, whatever version this
    # checkout carries: a stable release build stamps its real version before these run.
    monkeypatch.setattr("vibe.__version__", PACKAGE_UNDER_TEST)
    plan = UpgradePlan(
        command=["/usr/local/bin/uv", "tool", "install", "avibe-os", "--upgrade"],
        env={"UV_TOOL_BIN_DIR": "/custom/bin"},
        method="uv",
    )
    calls: dict[str, Any] = {}

    rc_spec = "avibe-os @ https://dl.avibe.bot/releases/gh-v3.0.15rc1/avibe_os-3.0.15rc1-py3-none-any.whl#sha256=" + "a" * 64
    monkeypatch.setattr(api, "get_version_info", lambda: {"latest": "3.0.15rc1", "has_update": True})
    # A release candidate installs its own mirrored wheel.
    monkeypatch.setattr(api, "exact_release_spec", lambda version: rc_spec if version == "3.0.15rc1" else None)
    monkeypatch.setattr(
        api,
        "build_upgrade_plan",
        lambda **kwargs: calls.setdefault("plan_kwargs", kwargs) and plan,
    )
    monkeypatch.setattr(api, "get_running_vibe_path", lambda: "/custom/bin/vibe")
    monkeypatch.setattr(api, "_runtime_process_was_running", lambda: True)
    monkeypatch.setattr(api, "schedule_restart", lambda **kwargs: calls.setdefault("restart_kwargs", kwargs))

    def fake_run(cmd, **kwargs):
        if cmd == plan.command:
            calls["run_cmd"] = cmd
            calls["run_kwargs"] = kwargs
        else:
            raise AssertionError(f"unexpected subprocess command: {cmd}")
        return subprocess.CompletedProcess(cmd, 0, stdout="done", stderr="")

    monkeypatch.setattr(api.subprocess, "run", fake_run)
    result = api.do_upgrade(auto_restart=True)

    assert result["ok"] is True
    assert result["restarting"] is True
    assert calls["run_cmd"] == plan.command
    assert calls["run_kwargs"]["capture_output"] is True
    assert calls["run_kwargs"]["text"] is True
    assert calls["run_kwargs"]["timeout"] == 7200
    assert calls["run_kwargs"]["env"] == plan.env
    # Only the install subprocess gets 2 hours; atomic_upgrade_lock stays at 30 minutes.
    import inspect
    assert vibe_upgrade.UPGRADE_LOCK_WAIT_SECONDS == 1800
    assert inspect.signature(vibe_upgrade.atomic_upgrade_lock).parameters["timeout_seconds"].default == 1800
    # The offered release candidate installs from its own wheel, through the same plan.
    assert calls["plan_kwargs"]["target_version"] == "3.0.15rc1"
    assert calls["plan_kwargs"]["package_spec"] == rc_spec
    safe_cwd = calls["run_kwargs"].get("cwd")
    assert safe_cwd and os.path.isabs(safe_cwd), f"subprocess.run cwd must be an absolute path, got {safe_cwd!r}"
    assert calls["restart_kwargs"] == {
        "delay_seconds": 2.0,
        "vibe_path": "/custom/bin/vibe",
        "trigger": "upgrade",
        "prepare_show_runtime": True,
    }


@pytest.mark.parametrize("stable", [True, False])
def test_do_upgrade_reports_pip_python_requirement_without_restart(monkeypatch, stable):
    monkeypatch.setattr("vibe.__version__", PACKAGE_UNDER_TEST)
    monkeypatch.setattr(api, "get_build_identity", lambda: SimpleNamespace(kind="package"))
    monkeypatch.setattr(api, "is_desktop_managed_runtime", lambda: False)
    monkeypatch.setattr(api, "self_update_refusal", lambda: None)
    monkeypatch.setattr(api, "get_running_vibe_path", lambda: "/custom/bin/vibe")
    monkeypatch.setattr(api, "_runtime_process_was_running", lambda: True)
    monkeypatch.setattr(api, "restart_is_pending", lambda: False)
    monkeypatch.setattr(api, "build_upgrade_plan", lambda **_: UpgradePlan(["python", "-m", "pip"], {}, "pip"))
    monkeypatch.setattr(api, "schedule_restart", lambda **_: pytest.fail("an incompatible update must not restart"))

    def refuse(*args, **kwargs):
        raise vibe_upgrade.UpgradePythonError("3.10", "3.12", stable=stable)

    monkeypatch.setattr(api, "execute_upgrade_plan", refuse)
    result = api.do_upgrade(target_version="3.3.1" if stable else "3.3.1rc1")
    assert result["ok"] is False and result["restarting"] is False
    assert result["upgrade_result"]["state"] == "install_failed"
    assert result["install_failure"] == "python_version" and result["output"] is None
    assert result["python_requirement"] == {
        "current": "3.10", "minimum": "3.12",
        "installer": ("powershell" if os.name == "nt" else "posix") if stable else None,
    }


def test_do_upgrade_rejects_desktop_managed_runtime(monkeypatch):
    monkeypatch.setenv("AVIBE_DESKTOP_MANAGED_RUNTIME", "true")
    monkeypatch.setattr(api.V2Config, "load", lambda: SimpleNamespace(language="en"))
    monkeypatch.setattr(
        api,
        "build_upgrade_plan",
        lambda **_kwargs: (_ for _ in ()).throw(AssertionError("must not build an upgrade plan")),
    )

    assert api.do_upgrade() == {
        "ok": False,
        "message": "This Runtime is managed by the Avibe desktop app.",
        "output": None,
        "activation_notice": None,
        "restarting": False,
        "code": "desktop_managed_runtime",
    }


def test_do_upgrade_auto_restart_does_not_block_on_runtime_prepare(monkeypatch):
    plan = UpgradePlan(
        command=["/usr/local/bin/uv", "tool", "install", "avibe-os", "--upgrade"],
        env=None,
        method="uv",
    )
    events: list[str] = []

    monkeypatch.setattr(api, "build_upgrade_plan", lambda **kwargs: plan)
    monkeypatch.setattr(api, "get_running_vibe_path", lambda: "/custom/bin/vibe")
    monkeypatch.setattr(api, "_runtime_process_was_running", lambda: True)
    monkeypatch.setattr(api, "schedule_restart", lambda **kwargs: events.append("restart") or {"job_id": "restart"})

    def fake_run(cmd, **kwargs):
        if cmd == plan.command:
            events.append("upgrade")
        else:
            raise AssertionError(f"unexpected subprocess command: {cmd}")
        return subprocess.CompletedProcess(cmd, 0, stdout="done", stderr="")

    monkeypatch.setattr(api.subprocess, "run", fake_run)

    result = api.do_upgrade(auto_restart=True)

    assert result["ok"] is True
    assert events == ["upgrade", "restart"]


def test_do_upgrade_running_runtime_honors_show_runtime_skip_for_restart(monkeypatch):
    plan = UpgradePlan(
        command=["/usr/local/bin/uv", "tool", "install", "avibe-os", "--upgrade"],
        env=None,
        method="uv",
    )
    calls: dict[str, Any] = {}

    monkeypatch.setenv("VIBE_INSTALL_SKIP_SHOW_RUNTIME", "1")
    monkeypatch.setattr(api, "build_upgrade_plan", lambda **kwargs: plan)
    monkeypatch.setattr(api, "get_running_vibe_path", lambda: "/custom/bin/vibe")
    monkeypatch.setattr(api, "_runtime_process_was_running", lambda: True)
    monkeypatch.setattr(api, "schedule_restart", lambda **kwargs: calls.setdefault("restart_kwargs", kwargs))
    monkeypatch.setattr(
        api.subprocess,
        "run",
        lambda cmd, **kwargs: subprocess.CompletedProcess(cmd, 0, stdout="done", stderr=""),
    )

    result = api.do_upgrade(auto_restart=True)

    assert result["ok"] is True
    assert result["restarting"] is True
    assert calls["restart_kwargs"]["prepare_show_runtime"] is False


def test_do_upgrade_reports_restart_scheduling_failure_as_partial_success(monkeypatch):
    plan = UpgradePlan(
        command=["/usr/local/bin/uv", "tool", "install", "avibe-os", "--upgrade"],
        env=None,
        method="uv",
    )

    monkeypatch.setattr(api, "build_upgrade_plan", lambda **kwargs: plan)
    monkeypatch.setattr(api, "get_running_vibe_path", lambda: "/custom/bin/vibe")
    monkeypatch.setattr(api, "_runtime_process_was_running", lambda: True)

    def fail_restart(**kwargs):
        raise RuntimeError("bad launcher")

    monkeypatch.setattr(api, "schedule_restart", fail_restart)
    monkeypatch.setattr(
        api.subprocess,
        "run",
        lambda cmd, **kwargs: subprocess.CompletedProcess(cmd, 0, stdout="done", stderr=""),
    )

    result = api.do_upgrade(auto_restart=True)

    assert result["ok"] is True
    assert result["restarting"] is False
    assert result["upgrade_result"] == {
        "state": "installed_restart_blocked", "installed_version": "99.0", "running_version": vibe.__version__,
    }
    assert result["message"] == "Upgrade successful, but restart scheduling failed. Please restart vibe."
    assert "Restart scheduling failed" in result["output"]
    assert "bad launcher" in result["output"]


def test_do_upgrade_without_auto_restart_prepares_runtime(monkeypatch):
    plan = UpgradePlan(
        command=["/usr/local/bin/uv", "tool", "install", "avibe-os", "--upgrade"],
        env=None,
        method="uv",
    )
    calls: dict[str, Any] = {}

    monkeypatch.setattr(api, "build_upgrade_plan", lambda **kwargs: plan)
    monkeypatch.setattr(api, "get_running_vibe_path", lambda: "/custom/bin/vibe")
    monkeypatch.setattr(api, "_runtime_process_was_running", lambda: True)

    def fail_restart(**kwargs):
        raise AssertionError("schedule_restart should not run when auto_restart is disabled")

    monkeypatch.setattr(api, "schedule_restart", fail_restart)

    def fake_run(cmd, **kwargs):
        if cmd == plan.command:
            calls["upgrade_cmd"] = cmd
            calls["upgrade_kwargs"] = kwargs
            return subprocess.CompletedProcess(cmd, 0, stdout="done", stderr="")
        if cmd == ["/custom/bin/vibe", "runtime", "prepare", "--strict"]:
            calls["runtime_prepare_cmd"] = cmd
            calls["runtime_prepare_kwargs"] = kwargs
            return subprocess.CompletedProcess(cmd, 0, stdout="runtime ready", stderr="")
        raise AssertionError(f"unexpected subprocess command: {cmd}")

    monkeypatch.setattr(api.subprocess, "run", fake_run)

    result = api.do_upgrade(auto_restart=False)

    assert result["ok"] is True
    assert result["restarting"] is False
    assert result["output"] == "done\n\nruntime ready"
    assert calls["runtime_prepare_cmd"] == ["/custom/bin/vibe", "runtime", "prepare", "--strict"]
    assert calls["runtime_prepare_kwargs"]["capture_output"] is True
    assert calls["runtime_prepare_kwargs"]["text"] is True
    assert calls["runtime_prepare_kwargs"]["timeout"] == 600  # prepare now budgets for Show Runtime + askill
    assert calls["runtime_prepare_kwargs"]["cwd"] == calls["upgrade_kwargs"]["cwd"]


def test_do_upgrade_keeps_runtime_stopped_when_it_was_not_running(monkeypatch):
    plan = UpgradePlan(
        command=["/usr/local/bin/uv", "tool", "install", "avibe-os", "--upgrade"],
        env=None,
        method="uv",
    )
    calls: dict[str, Any] = {}

    monkeypatch.setattr(api, "build_upgrade_plan", lambda **kwargs: plan)
    monkeypatch.setattr(api, "get_running_vibe_path", lambda: "/custom/bin/vibe")
    monkeypatch.setattr(api, "_runtime_process_was_running", lambda: False)

    def fail_restart(**kwargs):
        raise AssertionError("schedule_restart should not run when Avibe was not running")

    monkeypatch.setattr(api, "schedule_restart", fail_restart)

    def fake_run(cmd, **kwargs):
        if cmd == plan.command:
            calls["upgrade_cmd"] = cmd
            calls["upgrade_kwargs"] = kwargs
            return subprocess.CompletedProcess(cmd, 0, stdout="done", stderr="")
        if cmd == ["/custom/bin/vibe", "runtime", "prepare", "--strict"]:
            calls["runtime_prepare_cmd"] = cmd
            calls["runtime_prepare_kwargs"] = kwargs
            return subprocess.CompletedProcess(cmd, 0, stdout="runtime ready", stderr="")
        raise AssertionError(f"unexpected subprocess command: {cmd}")

    monkeypatch.setattr(api.subprocess, "run", fake_run)

    result = api.do_upgrade(auto_restart=True)

    assert result["ok"] is True
    assert result["restarting"] is False
    assert result["message"] == "Upgrade successful. Please restart vibe."
    assert calls["runtime_prepare_cmd"] == ["/custom/bin/vibe", "runtime", "prepare", "--strict"]


@pytest.mark.parametrize("refused", [False, True])
def test_cmd_upgrade_uses_upgrade_plan_env(monkeypatch, capsys, refused):
    plan = UpgradePlan(
        command=["/usr/local/bin/uv", "tool", "install", "avibe-os", "--upgrade"],
        env={"UV_TOOL_BIN_DIR": "/custom/bin"},
        method="uv",
    )
    calls: dict[str, Any] = {}

    monkeypatch.setattr(cli, "get_latest_version", lambda: {"error": None, "has_update": True, "latest": "2.2.0"})
    monkeypatch.setattr(cli, "cache_running_vibe_path", lambda: "/custom/bin/vibe")
    monkeypatch.setattr(
        vibe.upgrade,
        "build_upgrade_plan",
        lambda **kwargs: calls.setdefault("plan_kwargs", kwargs) and plan,
    )
    monkeypatch.setattr(cli, "_runtime_process_was_running", lambda: True)

    def fake_schedule_restart(**kwargs):
        calls["restart_kwargs"] = kwargs
        if refused:
            vibe.restart_supervisor._write_status({
                "ok": False, "job_id": "restart", "state": "failed",
                "error": "Not enough free disk space. Free at least 2.2 GB on the disk that holds /database, then retry.",
            })
        return {"job_id": "restart"}

    monkeypatch.setattr(vibe.restart_supervisor, "schedule_restart", fake_schedule_restart)

    def fake_run(cmd, **kwargs):
        if cmd == plan.command:
            calls["cmd"] = cmd
            calls["kwargs"] = kwargs
        else:
            raise AssertionError(f"unexpected subprocess command: {cmd}")
        return subprocess.CompletedProcess(cmd, 0, stdout="done", stderr="")

    monkeypatch.setattr(cli.subprocess, "run", fake_run)

    result = cli.cmd_upgrade()

    assert result == (2 if refused else 0)
    output = capsys.readouterr().out
    assert 'successful' not in output.lower()  # neither a pending nor a refused start is success
    if refused:
        assert 'installed but not started' in output
        assert 'Free at least 2.2 GB on the disk that holds /database' in output
    assert calls["cmd"] == plan.command
    assert calls["kwargs"]["capture_output"] is True
    assert calls["kwargs"]["text"] is True
    assert calls["kwargs"]["env"] == plan.env
    assert calls["plan_kwargs"]["target_version"] == "2.2.0"
    assert "cwd" in calls["kwargs"], "subprocess.run must specify cwd to avoid stale venv cwd"
    assert os.path.isabs(calls["kwargs"]["cwd"]), f"cwd must be absolute, got {calls['kwargs']['cwd']!r}"
    assert calls["restart_kwargs"] == {
        "delay_seconds": 0.0,
        "vibe_path": "/custom/bin/vibe",
        "trigger": "upgrade",
        "prepare_show_runtime": True,
    }


@pytest.mark.parametrize("stable", [True, False])
def test_cmd_upgrade_explains_python_floor_and_only_offers_stable_installer(monkeypatch, capsys, stable):
    version = "3.3.1" if stable else "3.3.1rc1"
    monkeypatch.setattr(cli, "get_latest_version", lambda: {"error": None, "has_update": True, "latest": version})
    monkeypatch.setattr(cli, "cache_running_vibe_path", lambda: "/custom/bin/vibe")
    monkeypatch.setattr(cli, "_runtime_process_was_running", lambda: True)
    monkeypatch.setattr(vibe_upgrade, "build_upgrade_plan", lambda **_: UpgradePlan(["python", "-m", "pip"], {}, "pip"))
    monkeypatch.setattr(vibe.restart_supervisor, "schedule_restart", lambda **_: pytest.fail("unexpected restart"))

    def refuse(*args, **kwargs):
        raise vibe_upgrade.UpgradePythonError("3.10", "3.12", stable=stable)

    monkeypatch.setattr(vibe_upgrade, "execute_upgrade_plan", refuse)
    assert cli.cmd_upgrade() == 1
    output = capsys.readouterr().out
    assert "Python 3.12" in output and "Python 3.10" in output
    assert ("https://avibe.bot/install." in output) is stable
    if stable and os.name != "nt":
        assert "briefly interrupting" in output
        assert "bash -o pipefail -c 'curl -fsSL https://avibe.bot/install.sh | bash -s -- --restart'" in output


def test_cmd_upgrade_rejects_desktop_managed_runtime(monkeypatch, capsys):
    monkeypatch.setenv("AVIBE_DESKTOP_MANAGED_RUNTIME", "yes")
    monkeypatch.setattr(v2_config.V2Config, "load", lambda: SimpleNamespace(language="en"))
    monkeypatch.setattr(
        cli,
        "get_latest_version",
        lambda: (_ for _ in ()).throw(AssertionError("must not check PyPI")),
    )

    assert cli.cmd_upgrade() == 0
    assert "Update the app to update Avibe." in capsys.readouterr().out


def test_cmd_check_update_reports_desktop_managed_runtime(monkeypatch, capsys):
    monkeypatch.setenv("AVIBE_DESKTOP_MANAGED_RUNTIME", "on")
    monkeypatch.setattr(v2_config.V2Config, "load", lambda: SimpleNamespace(language="en"))
    monkeypatch.setattr(
        cli,
        "get_latest_version",
        lambda: (_ for _ in ()).throw(AssertionError("must not check PyPI")),
    )

    assert cli.cmd_check_update() == 0
    assert "Updates are delivered with the Avibe desktop app." in capsys.readouterr().out


def test_cmd_check_update_json_reports_the_desktop_check(monkeypatch, tmp_path, capsys):
    """An agent on a desktop-managed host reads the check ``/api/version`` relays (desktop_update_snapshot)."""
    monkeypatch.setenv("AVIBE_DESKTOP_MANAGED_RUNTIME", "on")
    monkeypatch.setenv("AVIBE_COMPUTER_USE_STATE_DIR", str(tmp_path))
    monkeypatch.setattr(cli, "get_latest_version", lambda: (_ for _ in ()).throw(AssertionError("must not check PyPI")))
    status = tmp_path / "update-status.json"
    record = {
        "schema_version": 1,
        "phase": "available",
        "current": "3.2.5",
        "latest": "3.2.6",
        "channel": "stable",
        "has_update": True,
        "checked_at": "2026-11-13T06:34:00Z",
    }
    status.write_text(json.dumps(record), encoding="utf-8")

    assert cli.cmd_check_update(SimpleNamespace(json=True)) == 0
    payload = json.loads(capsys.readouterr().out)
    assert {key: payload[key] for key in ("latest", "has_update", "error", "phase", "desktop_version", "prereleases", "checked_at", "desktop_managed")} == {
        "latest": "3.2.6",
        "has_update": True,
        "error": None,
        "phase": "available",
        "desktop_version": "3.2.5",
        "prereleases": False,
        "checked_at": "2026-11-13T06:34:00Z",
        "desktop_managed": True,
    }

    status.write_text(json.dumps({**record, "phase": "error", "latest": None, "has_update": False}), encoding="utf-8")
    assert cli.cmd_check_update(SimpleNamespace(json=True)) == 1
    failure = json.loads(capsys.readouterr().err or "{}")
    assert failure["code"] == "update_check_failed"
    assert failure["details"]["phase"] == "error"
    assert failure["details"]["checked_at"] == "2026-11-13T06:34:00Z"


def test_desktop_managed_runtime_messages_are_english_in_the_cli_and_localized_on_the_web(monkeypatch, capsys):
    monkeypatch.setenv("AVIBE_DESKTOP_MANAGED_RUNTIME", "1")
    monkeypatch.setattr(v2_config.V2Config, "load", lambda: SimpleNamespace(language="zh"))
    monkeypatch.setattr(api.V2Config, "load", lambda: SimpleNamespace(language="zh"))

    assert cli.cmd_check_update() == 0
    assert "Updates are delivered with the Avibe desktop app." in capsys.readouterr().out
    assert api.do_upgrade()["message"] == "此 Runtime 由 Avibe 桌面应用管理。"


def test_cmd_upgrade_running_runtime_honors_show_runtime_skip_for_restart(monkeypatch):
    plan = UpgradePlan(
        command=["/usr/local/bin/uv", "tool", "install", "avibe-os", "--upgrade"],
        env=None,
        method="uv",
    )
    calls: dict[str, Any] = {}

    monkeypatch.setenv("VIBE_INSTALL_SKIP_SHOW_RUNTIME", "true")
    monkeypatch.setattr(cli, "get_latest_version", lambda: {"error": None, "has_update": True, "latest": "2.2.0"})
    monkeypatch.setattr(cli, "cache_running_vibe_path", lambda: "/custom/bin/vibe")
    monkeypatch.setattr(vibe.upgrade, "build_upgrade_plan", lambda **kwargs: plan)
    monkeypatch.setattr(cli, "_runtime_process_was_running", lambda: True)

    def fake_schedule_restart(**kwargs):
        calls["restart_kwargs"] = kwargs
        return {"job_id": "restart"}

    monkeypatch.setattr(vibe.restart_supervisor, "schedule_restart", fake_schedule_restart)
    monkeypatch.setattr(
        cli.subprocess,
        "run",
        lambda cmd, **kwargs: subprocess.CompletedProcess(cmd, 0, stdout="done", stderr=""),
    )

    assert cli.cmd_upgrade() == 0
    assert calls["restart_kwargs"]["prepare_show_runtime"] is False


def test_cmd_upgrade_reports_restart_scheduling_failure_as_partial_success(monkeypatch, capsys):
    plan = UpgradePlan(
        command=["/usr/local/bin/uv", "tool", "install", "avibe-os", "--upgrade"],
        env=None,
        method="uv",
    )

    monkeypatch.setattr(cli, "get_latest_version", lambda: {"error": None, "has_update": True, "latest": "2.2.0"})
    monkeypatch.setattr(cli, "cache_running_vibe_path", lambda: "/custom/bin/vibe")
    monkeypatch.setattr(vibe.upgrade, "build_upgrade_plan", lambda **kwargs: plan)
    monkeypatch.setattr(cli, "_runtime_process_was_running", lambda: True)

    def fail_restart(**kwargs):
        raise RuntimeError("bad launcher")

    monkeypatch.setattr(vibe.restart_supervisor, "schedule_restart", fail_restart)
    prepared: list[str] = []
    monkeypatch.setattr(cli, "_prepare_show_runtime_after_install", lambda path: prepared.append(path))
    monkeypatch.setattr(
        cli.subprocess,
        "run",
        lambda cmd, **kwargs: subprocess.CompletedProcess(cmd, 0, stdout="done", stderr=""),
    )

    assert cli.cmd_upgrade() == 2
    captured = capsys.readouterr()
    output = captured.out
    assert (
        "The new version is installed, but Avibe couldn't restart by itself. "
        "Restart Avibe to finish the update."
    ) in output
    assert "Upgrade successful!" not in output
    assert "Upgrade failed" not in output
    assert "Traceback" not in output
    assert "Traceback" not in captured.err
    assert captured.err == ""
    assert prepared == []


def test_cmd_upgrade_reports_prior_blocked_restart_with_approved_sentence(monkeypatch, capsys):
    monkeypatch.setattr(vibe.upgrade, "is_desktop_managed_runtime", lambda: False)
    monkeypatch.setattr(
        vibe.upgrade,
        "blocked_upgrade_for_cli",
        lambda version: {
            "state": "installed_restart_blocked",
            "installed_version": version,
            "running_version": "3.2.10",
        },
    )

    assert cli.cmd_upgrade() == 2
    captured = capsys.readouterr()
    assert (
        "The new version is installed, but Avibe couldn't restart by itself. "
        "Restart Avibe to finish the update."
    ) in captured.out
    assert "Traceback" not in captured.out
    assert "Traceback" not in captured.err


def test_cmd_start_and_restart_report_maintenance_lock_refusal_without_traceback(monkeypatch, capsys):
    from vibe import runtime

    expected = (
        "Avibe can't start yet: a maintenance operation (restore or compaction) "
        "is using its data. It starts normally once that has finished."
    )
    monkeypatch.setattr(cli, "_guard_cli_default_state_migration", lambda: None)
    monkeypatch.setattr(runtime, "offline_maintenance_holds_service_lock", lambda: True)

    assert cli.cmd_start() == 1
    captured = capsys.readouterr()
    assert captured.err.strip() == expected
    assert "Traceback" not in captured.err

    assert cli._cmd_restart_with_delay(0.0) == 1
    captured = capsys.readouterr()
    assert captured.err.strip() == expected
    assert "Traceback" not in captured.err

    # Also cover the ServiceAlreadyRunningError race during start.
    calls = iter([False, True])
    monkeypatch.setattr(runtime, "offline_maintenance_holds_service_lock", lambda: next(calls))
    monkeypatch.setattr(cli.paths, "ensure_data_dirs", lambda: None)
    monkeypatch.setattr(cli, "_ensure_config", lambda: SimpleNamespace(has_configured_platform_credentials=lambda: True))
    monkeypatch.setattr(cli, "_handover_superseded_desktop_runtime", lambda **kwargs: 0)
    monkeypatch.setattr(runtime, "claim_desktop_runtime_start", lambda: None)
    monkeypatch.setattr(cli, "_write_status", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        runtime,
        "start_service",
        lambda **kwargs: (_ for _ in ()).throw(runtime.ServiceAlreadyRunningError(lock_path=Path("/tmp/service.lock"))),
    )

    assert cli.cmd_start() == 1
    captured = capsys.readouterr()
    assert captured.err.strip() == expected
    assert "Traceback" not in captured.err


@pytest.mark.parametrize("sink", ["cp1252", "closed-pipe"])
def test_cmd_upgrade_preserves_restart_failure_when_advisory_output_fails(
    monkeypatch, sink,
):
    plan = UpgradePlan(
        command=["/usr/local/bin/uv", "tool", "install", "avibe-os", "--upgrade"],
        env=None,
        method="uv",
    )

    monkeypatch.setattr(cli, "get_latest_version", lambda: {"error": None, "has_update": True, "latest": "2.2.0"})
    monkeypatch.setattr(cli, "cache_running_vibe_path", lambda: "/custom/bin/vibe")
    monkeypatch.setattr(vibe.upgrade, "build_upgrade_plan", lambda **kwargs: plan)
    monkeypatch.setattr(cli, "_runtime_process_was_running", lambda: True)
    monkeypatch.setattr(
        vibe.upgrade,
        "execute_upgrade_plan",
        lambda _plan, **kwargs: subprocess.CompletedProcess(plan.command, 0, stdout="done", stderr=""),
    )
    monkeypatch.setattr(
        vibe.restart_supervisor,
        "schedule_restart",
        lambda **kwargs: (_ for _ in ()).throw(
            PermissionError("权限不足") if sink == "cp1252" else RuntimeError("closed pipe")
        ),
    )

    if sink == "cp1252":
        class Cp1252Stream(io.StringIO):
            @property
            def encoding(self):
                return "cp1252"

            def write(self, text):
                text.encode(self.encoding)
                return super().write(text)

        stream = Cp1252Stream()
    else:
        class ClosedReportStream:
            encoding = "utf-8"

            def __init__(self):
                self.parts: list[str] = []

            def write(self, text):
                if "Restart Avibe to finish the update." in text:
                    raise BrokenPipeError("closed pipe")
                self.parts.append(text)
                return len(text)

            def flush(self):
                return None

        stream = ClosedReportStream()

    monkeypatch.setattr(cli.sys, "stdout", stream)

    assert cli.cmd_upgrade() == 2
    if sink == "cp1252":
        assert (
            "The new version is installed, but Avibe couldn't restart by itself. "
            "Restart Avibe to finish the update."
        ) in stream.getvalue()


def test_cmd_upgrade_keeps_runtime_stopped_when_it_was_not_running(monkeypatch):
    plan = UpgradePlan(
        command=["/usr/local/bin/uv", "tool", "install", "avibe-os", "--upgrade"],
        env=None,
        method="uv",
    )
    calls: dict[str, Any] = {}

    monkeypatch.setattr(cli, "get_latest_version", lambda: {"error": None, "has_update": True, "latest": "2.2.0"})
    monkeypatch.setattr(cli, "cache_running_vibe_path", lambda: "/custom/bin/vibe")
    monkeypatch.setattr(vibe.upgrade, "build_upgrade_plan", lambda **kwargs: plan)
    monkeypatch.setattr(cli, "_runtime_process_was_running", lambda: False)

    def fail_restart(**kwargs):
        raise AssertionError("schedule_restart should not run when Avibe was not running")

    monkeypatch.setattr(vibe.restart_supervisor, "schedule_restart", fail_restart)

    def fake_run(cmd, **kwargs):
        if cmd == plan.command:
            calls["cmd"] = cmd
            calls["kwargs"] = kwargs
            return subprocess.CompletedProcess(cmd, 0, stdout="done", stderr="")
        if cmd == ["/custom/bin/vibe", "runtime", "prepare", "--strict"]:
            calls["runtime_prepare_cmd"] = cmd
            calls["runtime_prepare_kwargs"] = kwargs
            return subprocess.CompletedProcess(cmd, 0, stdout="runtime ready", stderr="")
        raise AssertionError(f"unexpected subprocess command: {cmd}")

    monkeypatch.setattr(cli.subprocess, "run", fake_run)

    assert cli.cmd_upgrade() == 0
    assert calls["cmd"] == plan.command
    assert calls["runtime_prepare_cmd"] == ["/custom/bin/vibe", "runtime", "prepare", "--strict"]


def test_cmd_upgrade_metadata_failure_keeps_core_only_fallback(monkeypatch, capsys):
    calls: dict[str, Any] = {}

    monkeypatch.setenv("VIBE_UPGRADE_PACKAGE_SPEC", "avibe-os")
    monkeypatch.setattr(
        cli,
        "get_latest_version",
        lambda: {"error": "metadata unavailable", "has_update": False, "latest": None},
    )
    monkeypatch.setattr(cli, "cache_running_vibe_path", lambda: "/custom/bin/vibe")
    monkeypatch.setattr(cli, "_runtime_process_was_running", lambda: True)
    monkeypatch.setattr(vibe.restart_supervisor, "schedule_restart", lambda **kwargs: {"job_id": "restart"})
    monkeypatch.setattr(install_integrity, "verify_python_environment", lambda _python: SimpleNamespace(ok=True))
    monkeypatch.setattr("vibe.upgrade.find_uv_binary", lambda **kwargs: None)

    def execute(plan, **kwargs):
        calls["plan"] = plan
        return subprocess.CompletedProcess(plan.command, 0, stdout="done", stderr="")

    monkeypatch.setattr(vibe.upgrade, "execute_upgrade_plan", execute)

    assert cli.cmd_upgrade() == 0
    assert "Attempting update anyway..." in capsys.readouterr().out
    assert calls["plan"].command[-1] == "avibe-os"


PREVIEW_VERSION = "3.0.16rc1"
PREVIEW_CORE_URL = (
    "https://github.com/avibe-bot/avibe/releases/download/gh-v3.0.16rc1/avibe_os-3.0.16rc1-py3-none-any.whl"
)


def _metadata_records(monkeypatch, distribution: str, version: str) -> None:
    """One distribution provides `vibe`, and its metadata records `version`."""

    monkeypatch.setattr("vibe.upgrade._distributions_providing_this_package", lambda: [distribution])
    monkeypatch.setattr("importlib.metadata.version", lambda name: version if name == distribution else "0")


def test_a_forward_upgrade_forces_the_install_once_metadata_stops_describing_the_code(monkeypatch):
    """A forward install cannot trust stale metadata over the running files."""

    monkeypatch.setattr("vibe.upgrade.os.path.exists", lambda path: True)
    monkeypatch.setattr("vibe.upgrade.os.access", lambda path, mode: True)
    _metadata_records(monkeypatch, "avibe-os", "3.0.11")
    monkeypatch.setattr("vibe.__version__", "3.0.10")

    plan = build_upgrade_plan(
        python_executable="/usr/bin/python3",
        uv_path=None,
        base_env={"PATH": "/usr/bin"},
    )

    assert plan.method == "pip"
    # Still an upgrade: the version being asked for is whatever the index has
    # newest. Forced as well, because the metadata pip would consult to decide is
    # describing a release that is not what is running.
    assert "--upgrade" in plan.command
    assert "--force-reinstall" in plan.command


def test_a_stale_rename_pair_forces_the_next_install(monkeypatch):
    """Two disagreeing distribution records cannot make an upgrade a no-op."""

    monkeypatch.setattr("vibe.upgrade.os.path.exists", lambda path: True)
    monkeypatch.setattr("vibe.upgrade.os.access", lambda path, mode: True)
    monkeypatch.setattr(
        "vibe.upgrade._distributions_providing_this_package",
        lambda: ["avibe-os", "vibe-remote"],
    )
    recorded = {"avibe-os": "3.0.11", "vibe-remote": "3.0.10"}
    monkeypatch.setattr("importlib.metadata.version", lambda name: recorded[name])
    monkeypatch.setattr("vibe.__version__", "3.0.10")

    plan = build_upgrade_plan(
        python_executable="/usr/bin/python3",
        uv_path=None,
        base_env={"PATH": "/usr/bin"},
    )

    assert "--force-reinstall" in plan.command


def test_a_forward_upgrade_on_an_undamaged_install_is_left_to_the_installer(monkeypatch):
    """Forcing is the exception, and has to stay one.

    `--force-reinstall` makes pip rebuild and rewrite every dependency in the
    tree, so making it unconditional turns each routine upgrade into a much longer
    and much wider write on a machine nobody is watching. The ordinary case is an
    install whose metadata and files agree, and there the installer's own
    already-satisfied judgement is correct and cheaper.
    """

    monkeypatch.setattr("vibe.upgrade.os.path.exists", lambda path: True)
    monkeypatch.setattr("vibe.upgrade.os.access", lambda path, mode: True)
    _metadata_records(monkeypatch, "avibe-os", "3.0.11")
    monkeypatch.setattr("vibe.__version__", "3.0.11")

    plan = build_upgrade_plan(
        python_executable="/usr/bin/python3",
        uv_path=None,
        base_env={"PATH": "/usr/bin"},
    )

    assert "--upgrade" in plan.command
    assert "--force-reinstall" not in plan.command


@pytest.mark.parametrize(
    ("case", "distributions", "recorded", "running"),
    [
        # A source checkout or an editable install: nothing published to compare.
        ("no distribution provides the package", [], "3.0.11", "3.0.11"),
        # Mid-rename, or a vendored environment. Both are asked, and here both
        # agree with the code, so there is nothing to force -- the count of
        # distributions is not by itself a disagreement.
        ("two distributions provide it and both agree", ["avibe-os", "vibe-remote"], "3.0.11", "3.0.11"),
        ("public dev metadata agrees", ["avibe-os"], "3.2.0.dev1", "3.2.0.dev1"),
        # A regression build. Its version describes a tree, not a release, so a
        # disagreement with published metadata is expected rather than evidence.
        ("the running version names no release", ["avibe-os"], "3.0.11", "0.0.0.dev0+abc1234"),
        ("the recorded version names no release", ["avibe-os"], "0.0.0.dev0+abc1234", "3.0.11"),
    ],
)
def test_an_unknown_install_shape_is_never_forced_on_a_guess(monkeypatch, case, distributions, recorded, running):
    """Only a disagreement between two published releases is evidence.

    Every other answer is an environment this measurement cannot read, and the
    honest response to one is to leave the installer alone rather than to force a
    full reinstall on a machine whose shape we guessed at. Stated as the property
    -- unknown means unforced -- so a shape nobody has met yet inherits it.
    """

    monkeypatch.setattr("vibe.upgrade.os.path.exists", lambda path: True)
    monkeypatch.setattr("vibe.upgrade.os.access", lambda path, mode: True)
    monkeypatch.setattr("vibe.upgrade._distributions_providing_this_package", lambda: distributions)
    monkeypatch.setattr("importlib.metadata.version", lambda name: recorded)
    monkeypatch.setattr("vibe.__version__", running)

    plan = build_upgrade_plan(
        python_executable="/usr/bin/python3",
        uv_path=None,
        base_env={"PATH": "/usr/bin"},
    )

    assert "--force-reinstall" not in plan.command, case


def test_exact_package_spec_uses_the_explicit_distribution() -> None:
    assert pinned_package_spec("3.0.10", package_name="avibe-os") == "avibe-os==3.0.10"


@pytest.mark.parametrize(
    "package_name",
    [
        "https://username:secret@example.invalid/avibe-os.whl",
        "../avibe-os.whl",
        "avibe-os[extra]",
        "avibe-os==3.0.10",
    ],
)
def test_exact_package_spec_rejects_non_bare_package_names(package_name: str) -> None:
    with pytest.raises(ValueError, match="configured upgrade package spec cannot carry a version pin") as exc:
        pinned_package_spec("3.0.10", package_name=package_name)
    assert package_name not in str(exc.value)


def test_unpinned_package_spec_preserves_explicit_name() -> None:
    assert pinned_package_spec(None, package_name="https://example.invalid/avibe-os.whl") == (
        "https://example.invalid/avibe-os.whl"
    )


def test_build_upgrade_plan_finds_uv_outside_current_path(monkeypatch):
    monkeypatch.setattr(
        "vibe.upgrade.shutil.which",
        lambda command, path=None: None if command == "uv" else "/custom/bin/vibe",
    )
    monkeypatch.setattr(
        "vibe.upgrade.os.path.exists",
        lambda path: path in {"/home/test/.local/bin/uv", "/custom/bin/vibe"},
    )
    monkeypatch.setattr(
        "vibe.upgrade.os.access",
        lambda path, mode: path in {"/home/test/.local/bin/uv", "/custom/bin/vibe"},
    )

    plan = build_upgrade_plan(
        python_executable="/tmp/.local/share/uv/tools/avibe-os/bin/python",
        vibe_path="/custom/bin/vibe",
        base_env={"PATH": "/usr/local/bin:/usr/bin:/bin", "HOME": "/home/test"},
    )

    assert plan.method == "uv"
    assert plan.command == ["/home/test/.local/bin/uv", "tool", "install", "avibe-os", "--python", ">=3.10", "--upgrade"]


def test_get_current_vibe_bin_dir_resolves_launcher_target(monkeypatch):
    monkeypatch.setattr("vibe.upgrade.os.path.exists", lambda path: True)
    monkeypatch.setattr("vibe.upgrade.os.access", lambda path, mode: True)
    monkeypatch.setattr(
        "vibe.upgrade.os.path.islink",
        lambda path: path in {"/usr/local/bin/vibe", "/home/test/.local/bin/vibe"},
    )
    monkeypatch.setattr(
        "vibe.upgrade.os.readlink",
        lambda path: {
            "/usr/local/bin/vibe": "/home/test/.local/bin/vibe",
            "/home/test/.local/bin/vibe": "/home/test/.local/share/uv/tools/vibe-remote/bin/vibe",
        }[path],
    )

    bin_dir = get_current_vibe_bin_dir(vibe_path="/usr/local/bin/vibe")

    assert bin_dir == "/home/test/.local/bin"


@pytest.mark.parametrize(
    "executable",
    (
        "/home/test/.local/share/uv/tools/avibe-os/bin/python",
        "/home/test/.avibe/runtime/install-generations/abc/uv/tools/avibe-os/bin/python",
    ),
)
def test_get_current_uv_tool_dir_preserves_the_logical_running_generation(executable):
    assert get_current_uv_tool_dir(executable) == str(Path(executable).parents[2])


def test_get_latest_version_info_uses_override_metadata_url(monkeypatch, tmp_path):
    metadata_path = tmp_path / "metadata.json"
    metadata_path.write_text('{"info": {"version": "9999.0.0"}}', encoding="utf-8")
    monkeypatch.setenv("VIBE_UPDATE_METADATA_URL", metadata_path.as_uri())

    info = get_latest_version_info("2.2.0")

    assert info == {"current": "2.2.0", "latest": "9999.0.0", "has_update": True, "error": None}


_RC_SHA = "c" * 64


def _write_release_feeds(
    tmp_path,
    monkeypatch,
    *,
    stable: list[str],
    candidates: list[str],
    silent: tuple[str, ...] = (),
    indexed: tuple[str, ...] = (),
) -> None:
    """PyPI metadata with the stable releases, and the mirror index with the GitHub-only candidates.

    The index marks every version in ``silent`` ``update_notification: "none"``,
    and also lists the stable releases in ``indexed`` as announced.
    """

    pypi = tmp_path / "pypi.json"
    pypi.write_text(json.dumps({"releases": {version: [{}] for version in stable}}), encoding="utf-8")
    monkeypatch.setenv("VIBE_UPDATE_METADATA_URL", pypi.as_uri())
    index_dir = tmp_path / "index"
    index_dir.mkdir()
    releases = [
        {
            "tag": f"gh-v{version}",
            "prerelease": True,
            "commit": "0" * 40,
            "assets": [
                {"name": f"avibe_memory-{version}-py3-none-any.whl", "sha256": "d" * 64},
                {"name": f"avibe_os-{version}-py3-none-any.whl", "sha256": _RC_SHA},
            ],
            **({"update_notification": "none"} if version in silent else {}),
        }
        for version in candidates
    ]
    releases += [
        {"tag": f"v{version}", "prerelease": False, "commit": "0" * 40, "assets": [], "update_notification": "none"}
        for version in stable
        if version in silent
    ]
    releases += [
        {"tag": f"v{version}", "prerelease": False, "commit": "0" * 40, "assets": []}
        for version in indexed
    ]
    # Neither a candidate without its core wheel digest nor a full release under a gh-v tag is offered.
    releases += [
        {"tag": "gh-v9.0.0rc1", "prerelease": True, "commit": "0" * 40, "assets": [{"name": "avibe_os-9.0.0rc1-py3-none-any.whl"}]},
        {"tag": "gh-v9.0.1rc1", "prerelease": False, "commit": "0" * 40, "assets": []},
    ]
    index = index_dir / "releases.json"
    index.write_text(
        json.dumps({"schema_version": 1, "repository": "avibe-bot/avibe", "releases": releases}), encoding="utf-8"
    )
    monkeypatch.setenv("AVIBE_RELEASE_INDEX_URL", index.as_uri())


@pytest.mark.parametrize(
    ("current", "stable", "candidates", "prereleases", "latest", "has_update", "offers_wheel"),
    [
        # Off: stable releases only, as before.
        ("3.2.5", ["3.2.5"], ["3.2.6rc1", "3.2.6rc2"], False, "3.2.5", False, False),
        # On: the newest candidate is newer than every stable release.
        ("3.2.5", ["3.2.5"], ["3.2.6rc1", "3.2.6rc2"], True, "3.2.6rc2", True, True),
        # On: 3.2.6rc2 < 3.2.6, so the stable release that supersedes it wins.
        ("3.2.6rc2", ["3.2.5", "3.2.6"], ["3.2.6rc2"], True, "3.2.6", True, False),
        # Turned off on a candidate: an older stable release is never offered as a downgrade...
        ("3.2.6rc2", ["3.2.5"], ["3.2.6rc2"], False, "3.2.5", False, False),
        # ...and the next stable release newer than it is.
        ("3.2.6rc2", ["3.2.5", "3.2.6"], ["3.2.6rc2"], False, "3.2.6", True, False),
    ],
)
def test_get_latest_version_info_offers_release_candidates_only_when_opted_in(
    monkeypatch, tmp_path, current, stable, candidates, prereleases, latest, has_update, offers_wheel
):
    _write_release_feeds(tmp_path, monkeypatch, stable=stable, candidates=candidates)

    info = get_latest_version_info(current, prereleases=prereleases)

    assert (info["latest"], info["has_update"], info["error"]) == (latest, has_update, None)
    if offers_wheel:
        wheel = (tmp_path / "releases" / f"gh-v{latest}" / f"avibe_os-{latest}-py3-none-any.whl").as_uri()
        assert info["package_spec"] == f"avibe-os @ {wheel}#sha256={_RC_SHA}"
    else:
        assert "package_spec" not in info


@pytest.mark.parametrize(
    ("announced_only", "stable", "candidates", "silent", "latest", "announced"),
    [
        # Automatic discovery skips a silent candidate and offers the announced one below it...
        (True, ["3.2.7"], ["3.2.8rc1", "3.2.8rc2"], ("3.2.8rc2",), "3.2.8rc1", True),
        # ...or the stable release when every newer candidate is silent. The index does not
        # list 3.2.7 yet, so it is not known to be announced: the caller reads its notes.
        (True, ["3.2.7"], ["3.2.8rc1"], ("3.2.8rc1",), "3.2.7", False),
        # A silent stable release: the one below it.
        (True, ["3.2.6", "3.2.7"], [], ("3.2.7",), "3.2.6", False),
        # No marker: the newest, as before.
        (True, ["3.2.6", "3.2.7"], ["3.2.8rc1"], (), "3.2.8rc1", True),
        # Explicit discovery sees every release and does not classify.
        (False, ["3.2.7"], ["3.2.8rc1"], ("3.2.8rc1",), "3.2.8rc1", None),
        (False, ["3.2.6", "3.2.7"], [], ("3.2.7",), "3.2.7", None),
    ],
)
def test_get_latest_version_info_offers_silent_releases_only_to_explicit_discovery(
    monkeypatch, tmp_path, announced_only, stable, candidates, silent, latest, announced
):
    _write_release_feeds(tmp_path, monkeypatch, stable=stable, candidates=candidates, silent=silent)

    info = get_latest_version_info("3.2.5", prereleases=True, announced_only=announced_only)

    assert (info["latest"], info["has_update"], info["error"]) == (latest, True, None)
    assert info.get("announced") == announced


@pytest.mark.parametrize(
    ("indexed", "silent", "index_available", "latest"),
    [
        # An unprompted read offers only what the release index lists as announced:
        # 3.2.7 is on the package index but not listed yet (it may still turn out silent)...
        (("3.2.6",), (), True, "3.2.6"),
        (("3.2.6",), ("3.2.7",), True, "3.2.6"),
        # ...and is offered once listed.
        (("3.2.6", "3.2.7"), (), True, "3.2.7"),
        # With the release index unreachable nothing is offered unprompted; a check still finds it.
        ((), (), False, ""),
    ],
)
def test_unprompted_version_read_offers_only_releases_the_index_announces(
    monkeypatch, tmp_path, indexed, silent, index_available, latest
):
    _write_release_feeds(tmp_path, monkeypatch, stable=["3.2.6", "3.2.7"], candidates=[], silent=silent, indexed=indexed)
    if not index_available:
        monkeypatch.setenv("AVIBE_RELEASE_INDEX_URL", (tmp_path / "missing.json").as_uri())

    info = get_latest_version_info("3.2.5", announced_only=True, listed_only=True)

    assert (info["latest"], info["has_update"], info["error"]) == (latest, bool(latest), None)


@pytest.mark.parametrize(
    ("target", "index_available", "spec", "code"),
    [
        # Exactly the named stable release, pinned below a newer silent one.
        ("3.2.6", True, "avibe-os==3.2.6", None),
        # The pin needs no index, so a transient index miss cannot let the newest through.
        ("3.2.6", False, "avibe-os==3.2.6", None),
        # A candidate installs its own mirrored wheel.
        ("3.2.8rc1", True, "wheel", None),
        ("3.2.8rc1", False, None, "update_check_failed"),
        # Not newer than the running release: nothing is installed.
        ("3.2.5", True, None, "no_update"),
        # Yanked, unpublished, or not a version: a pin would install it anyway, so nothing is.
        ("3.2.9", True, None, "no_update"),
        ("3.3.0", True, None, "no_update"),
        ("9.9.9 ; python_version<'3'", True, None, "no_update"),
    ],
)
def test_do_upgrade_installs_exactly_the_named_release(monkeypatch, tmp_path, target, index_available, spec, code):
    monkeypatch.setattr(api, "exact_release_spec", vibe_upgrade.exact_release_spec)
    _write_release_feeds(tmp_path, monkeypatch, stable=["3.2.6", "3.2.7"], candidates=["3.2.8rc1"], silent=("3.2.7",))
    pypi = tmp_path / "pypi.json"
    metadata = json.loads(pypi.read_text(encoding="utf-8"))
    metadata["releases"]["3.2.9"] = [{"yanked": True}]
    pypi.write_text(json.dumps(metadata), encoding="utf-8")
    if not index_available:
        monkeypatch.setenv("AVIBE_RELEASE_INDEX_URL", (tmp_path / "missing.json").as_uri())
    monkeypatch.setattr("vibe.__version__", "3.2.5", raising=False)
    monkeypatch.setattr(api, "get_build_identity", lambda: SimpleNamespace(kind="package"))
    monkeypatch.setattr(api, "is_desktop_managed_runtime", lambda: False)
    monkeypatch.setattr(api, "get_running_vibe_path", lambda: "/tmp/vibe")
    monkeypatch.delenv("AVIBE_UPGRADE_PACKAGE_SPEC", raising=False)
    monkeypatch.delenv("VIBE_UPGRADE_PACKAGE_SPEC", raising=False)
    plans = []

    def capture_plan(**kwargs):
        plans.append(kwargs)
        raise ValueError("stop after planning")

    monkeypatch.setattr(api, "build_upgrade_plan", capture_plan)

    result = api.do_upgrade(auto_restart=False, target_version=target)

    assert result["ok"] is False
    assert result.get("code") == code
    if spec == "wheel":
        wheel = (tmp_path / "releases" / f"gh-v{target}" / f"avibe_os-{target}-py3-none-any.whl").as_uri()
        spec = f"avibe-os @ {wheel}#sha256={_RC_SHA}"
    assert [plan["package_spec"] for plan in plans] == ([spec] if spec else [])


@pytest.mark.parametrize(
    ("read", "plans_expected", "code"),
    [
        ({"current": "3.2.5", "latest": "3.2.6", "has_update": True, "error": None}, [("3.2.6", "avibe-os==3.2.6")], None),
        # No unprompted offer (only a silent release is newer): an unpinned upgrade would take it, so nothing runs.
        ({"current": "3.2.5", "latest": None, "has_update": False, "error": None}, [], "no_update"),
        ({"current": "3.2.5", "latest": None, "has_update": False, "error": "offline"}, [], "update_check_failed"),
    ],
)
def test_do_upgrade_without_a_version_installs_exactly_the_unprompted_offer(
    monkeypatch, tmp_path, read, plans_expected, code
):
    """An older page or Desktop names no version: it gets the offer it was shown, never a newer silent one."""
    monkeypatch.setattr(api, "exact_release_spec", vibe_upgrade.exact_release_spec)
    _write_release_feeds(tmp_path, monkeypatch, stable=["3.2.6", "3.2.7"], candidates=[], silent=("3.2.7",))
    monkeypatch.setattr("vibe.__version__", "3.2.5", raising=False)
    monkeypatch.setattr(api, "get_build_identity", lambda: SimpleNamespace(kind="package"))
    monkeypatch.setattr(api, "is_desktop_managed_runtime", lambda: False)
    monkeypatch.setattr(api, "get_running_vibe_path", lambda: "/tmp/vibe")
    monkeypatch.setattr(api, "get_version_info", lambda: read)
    monkeypatch.delenv("AVIBE_UPGRADE_PACKAGE_SPEC", raising=False)
    monkeypatch.delenv("VIBE_UPGRADE_PACKAGE_SPEC", raising=False)
    plans = []

    def capture_plan(**kwargs):
        plans.append(kwargs)
        raise ValueError("stop after planning")

    monkeypatch.setattr(api, "build_upgrade_plan", capture_plan)

    result = api.do_upgrade(auto_restart=False)

    assert result.get("code") == code
    assert [(plan["target_version"], plan["package_spec"]) for plan in plans] == plans_expected


def test_source_build_upgrade_ignores_a_named_version(monkeypatch):
    """A source checkout has no published release to pin; a named one must not break it."""
    monkeypatch.setattr(api, "get_build_identity", lambda: SimpleNamespace(kind="source"))
    monkeypatch.setattr(api, "is_desktop_managed_runtime", lambda: False)
    monkeypatch.setattr(api, "get_running_vibe_path", lambda: "/tmp/vibe")
    plans = []

    def capture_plan(**kwargs):
        plans.append(kwargs)
        raise ValueError("stop after planning")

    monkeypatch.setattr(api, "build_upgrade_plan", capture_plan)

    assert api.do_upgrade(auto_restart=False, target_version="3.2.6")["ok"] is False
    assert len(plans) == 1


def test_pinned_stable_release_plans_keep_the_pin(monkeypatch):
    """The pin reaches both installers, so neither can drift to a newer (silent) release."""
    monkeypatch.setattr("vibe.upgrade.os.path.exists", lambda path: True)
    monkeypatch.setattr("vibe.upgrade.os.access", lambda path, mode: True)
    monkeypatch.setattr("vibe.upgrade.installed_metadata_describes_running_code", lambda: True, raising=False)

    uv = build_upgrade_plan(
        python_executable="/tmp/.local/share/uv/tools/avibe-os/bin/python",
        uv_path="/usr/local/bin/uv",
        vibe_path="/custom/bin/vibe",
        base_env={"PATH": "/usr/bin"},
        package_spec="avibe-os==3.2.6",
    )
    pip = build_upgrade_plan(python_executable="/usr/bin/python3", uv_path="", package_spec="avibe-os==3.2.6")

    assert uv.command[3] == "avibe-os==3.2.6"
    assert "avibe-os" not in uv.command[4:]
    assert pip.command[-1] == "avibe-os==3.2.6"


def test_get_latest_version_info_keeps_stable_offer_when_prerelease_index_fails(monkeypatch, tmp_path):
    _write_release_feeds(tmp_path, monkeypatch, stable=["3.2.5", "3.2.6"], candidates=[])
    monkeypatch.setenv("AVIBE_RELEASE_INDEX_URL", (tmp_path / "missing.json").as_uri())

    info = get_latest_version_info("3.2.5", prereleases=True)

    assert info == {"current": "3.2.5", "latest": "3.2.6", "has_update": True, "error": None}


@pytest.mark.parametrize(
    ("config", "enabled"),
    [
        (None, False),
        ({"update": {"auto_update": True}}, False),
        ({"update": {"prereleases": True}}, True),
        ({"update": {"prereleases": "yes"}}, False),
    ],
)
def test_prerelease_updates_follow_the_instance_setting(monkeypatch, tmp_path, config, enabled):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    if config is not None:
        (tmp_path / "config").mkdir()
        (tmp_path / "config" / "config.json").write_text(json.dumps(config), encoding="utf-8")

    assert vibe_upgrade.prerelease_updates_enabled() is enabled


def test_get_latest_version_info_ignores_prerelease_for_stable_current(monkeypatch, tmp_path):
    metadata_path = tmp_path / "metadata.json"
    metadata_path.write_text(
        """
        {
          "info": {"version": "2.2.8rc1"},
          "releases": {
            "2.2.7": [{}],
            "2.2.8rc1": [{}]
          }
        }
        """,
        encoding="utf-8",
    )
    monkeypatch.setenv("VIBE_UPDATE_METADATA_URL", metadata_path.as_uri())

    info = get_latest_version_info("2.2.7")

    assert info == {"current": "2.2.7", "latest": "2.2.7", "has_update": False, "error": None}


def test_get_latest_version_info_allows_newer_prerelease_for_prerelease_current(monkeypatch, tmp_path):
    metadata_path = tmp_path / "metadata.json"
    metadata_path.write_text(
        """
        {
          "info": {"version": "2.2.8rc2"},
          "releases": {
            "2.2.7": [{}],
            "2.2.8rc1": [{}],
            "2.2.8rc2": [{}]
          }
        }
        """,
        encoding="utf-8",
    )
    monkeypatch.setenv("VIBE_UPDATE_METADATA_URL", metadata_path.as_uri())

    info = get_latest_version_info("2.2.8rc1")

    assert info == {"current": "2.2.8rc1", "latest": "2.2.8rc2", "has_update": True, "error": None}


def test_get_latest_version_info_allows_newer_dotted_dev_for_prerelease_current(monkeypatch, tmp_path):
    metadata_path = tmp_path / "metadata.json"
    metadata_path.write_text(
        """
        {
          "info": {"version": "2.2.9.dev2"},
          "releases": {
            "2.2.8": [{}],
            "2.2.9.dev1": [{}],
            "2.2.9.dev2": [{}]
          }
        }
        """,
        encoding="utf-8",
    )
    monkeypatch.setenv("VIBE_UPDATE_METADATA_URL", metadata_path.as_uri())

    info = get_latest_version_info("2.2.9.dev1")

    assert info == {"current": "2.2.9.dev1", "latest": "2.2.9.dev2", "has_update": True, "error": None}


def test_get_latest_version_info_detects_post_release_for_stable_current(monkeypatch, tmp_path):
    metadata_path = tmp_path / "metadata.json"
    metadata_path.write_text(
        """
        {
          "info": {"version": "2.2.8.post1"},
          "releases": {
            "2.2.8": [{}],
            "2.2.8.post1": [{}]
          }
        }
        """,
        encoding="utf-8",
    )
    monkeypatch.setenv("VIBE_UPDATE_METADATA_URL", metadata_path.as_uri())

    info = get_latest_version_info("2.2.8")

    assert info == {"current": "2.2.8", "latest": "2.2.8.post1", "has_update": True, "error": None}


def test_has_newer_version_handles_prerelease_without_packaging():
    assert has_newer_version("2.2.8rc2", "2.2.8rc1") is True
    assert has_newer_version("2.2.8", "2.2.8rc2") is True
    assert has_newer_version("2.2.8.post1", "2.2.8") is True
    assert has_newer_version("2.2.8rc1", "2.2.8") is False
    assert has_newer_version("2.2.9.dev2", "2.2.9.dev1") is True


def test_has_newer_version_ignores_local_build_segment():
    # Regression: a source/dev install reports a setuptools-scm local version
    # such as "3.0.4rc4.dev0+gf6ca08af6.d20260624". The old parser could not
    # parse it and fell back to comparing only pure-digit components, so it
    # ranked the build below the latest stable on PyPI ("3.0.3"). That made the
    # updater "upgrade" on every cycle, restart, and DM "updated to 3.0.3" once
    # a minute forever. The local segment must be ignored and the dev/rc build
    # must sort correctly.
    local_build = "3.0.4rc4.dev0+gf6ca08af6.d20260624"
    assert has_newer_version("3.0.3", local_build) is False
    assert has_newer_version(local_build, "3.0.3") is True
    assert has_newer_version("3.0.4rc4", local_build) is True
    assert has_newer_version(local_build, "3.0.4rc4") is False
    assert has_newer_version("3.0.4+meta", "3.0.4") is False
    assert has_newer_version("3.0.4", "3.0.4+meta") is False
    assert has_newer_version("2.2.9rc1.dev2", "2.2.9rc1.dev1") is True
    # Two local builds of the same release are incomparable -> treated equal.
    assert has_newer_version("3.0.4+build2", "3.0.4+build1") is False
    assert has_newer_version("3.0.4+build1", "3.0.4+build2") is False


def test_has_newer_version_orders_dev_before_prerelease():
    # A dev release of a final sorts before that release's alphas/betas/rcs.
    assert has_newer_version("2.2.9a1", "2.2.9.dev1") is True
    assert has_newer_version("2.2.9.dev1", "2.2.9a1") is False


def test_get_latest_version_info_no_update_for_local_dev_build(monkeypatch, tmp_path):
    # Integration-level guard for the notification/restart loop: a local dev
    # build whose release is ahead of everything on PyPI must report no update.
    metadata_path = tmp_path / "metadata.json"
    metadata_path.write_text(
        """
        {
          "info": {"version": "3.0.3"},
          "releases": {
            "3.0.2": [{}],
            "3.0.3": [{}]
          }
        }
        """,
        encoding="utf-8",
    )
    monkeypatch.setenv("VIBE_UPDATE_METADATA_URL", metadata_path.as_uri())

    info = get_latest_version_info("3.0.4rc4.dev0+gf6ca08af6.d20260624")

    assert info["has_update"] is False


def test_get_latest_version_info_offers_rc_to_local_dev_build(monkeypatch, tmp_path):
    # A dev build is treated as a pre-release, so a matching-release rc on PyPI
    # is a legitimate upgrade and must be offered. Locks in the allow_prereleases
    # policy so a future change can't silently regress it.
    metadata_path = tmp_path / "metadata.json"
    metadata_path.write_text(
        """
        {
          "info": {"version": "3.0.4rc1"},
          "releases": {
            "3.0.3": [{}],
            "3.0.4rc1": [{}]
          }
        }
        """,
        encoding="utf-8",
    )
    monkeypatch.setenv("VIBE_UPDATE_METADATA_URL", metadata_path.as_uri())

    info = get_latest_version_info("3.0.4.dev0+gf6ca08af6.d20260624")

    assert info == {
        "current": "3.0.4.dev0+gf6ca08af6.d20260624",
        "latest": "3.0.4rc1",
        "has_update": True,
        "error": None,
    }


def test_get_running_vibe_path_prefers_cached_launcher(monkeypatch):
    monkeypatch.setenv("VIBE_CURRENT_EXECUTABLE", "/custom/bin/vibe")
    monkeypatch.setattr("vibe.upgrade.os.path.exists", lambda path: True)
    monkeypatch.setattr("vibe.upgrade.os.access", lambda path, mode: True)
    monkeypatch.setattr("vibe.upgrade.shutil.which", lambda *args, **kwargs: "/other/bin/vibe")

    resolved = get_running_vibe_path(argv0="vibe")

    assert resolved == "/custom/bin/vibe"


@pytest.mark.parametrize("platform, expected", [("win32", "selected"), ("linux", "on_path")])
def test_restart_caches_the_invoked_windows_uv_launcher_before_path(monkeypatch, tmp_path, platform, expected):
    from vibe import launcher_path

    selected = tmp_path / "tools ' $x" / "vibe.exe"
    on_path = tmp_path / "old" / "vibe.exe"
    for launcher in (selected, on_path):
        launcher.parent.mkdir()
        launcher.touch(mode=0o755)
    monkeypatch.delenv("VIBE_CURRENT_EXECUTABLE", raising=False)
    monkeypatch.setattr(launcher_path, "sys", SimpleNamespace(platform=platform, argv=[str(selected.with_suffix(""))]))
    monkeypatch.setattr(launcher_path.shutil, "which", lambda *args, **kwargs: str(on_path))

    target = selected if expected == "selected" else on_path
    assert launcher_path.cache_running_vibe_path() == str(target)
    assert os.environ["VIBE_CURRENT_EXECUTABLE"] == str(target)


def test_get_running_vibe_path_preserves_launcher_symlink(monkeypatch):
    monkeypatch.delenv("VIBE_CURRENT_EXECUTABLE", raising=False)
    monkeypatch.setattr("vibe.upgrade.os.path.exists", lambda path: True)
    monkeypatch.setattr("vibe.upgrade.os.access", lambda path, mode: True)
    monkeypatch.setattr(
        "vibe.upgrade.shutil.which",
        lambda *args, **kwargs: "/home/test/.local/bin/vibe",
    )

    resolved = get_running_vibe_path(argv0="vibe")

    assert resolved == "/home/test/.local/bin/vibe"


def test_get_running_vibe_path_skips_stale_cached_launcher(monkeypatch):
    monkeypatch.setenv("VIBE_CURRENT_EXECUTABLE", "/stale/bin/vibe")
    monkeypatch.setattr("vibe.upgrade.os.path.exists", lambda path: path != "/stale/bin/vibe")
    monkeypatch.setattr("vibe.upgrade.os.access", lambda path, mode: path != "/stale/bin/vibe")
    monkeypatch.setattr("vibe.upgrade.shutil.which", lambda *args, **kwargs: "/fresh/bin/vibe")

    resolved = get_running_vibe_path(argv0="vibe")

    assert resolved == "/fresh/bin/vibe"


def test_get_restart_command_falls_back_to_python_module(monkeypatch):
    monkeypatch.delenv("VIBE_CURRENT_EXECUTABLE", raising=False)
    monkeypatch.setattr("vibe.upgrade.shutil.which", lambda *args, **kwargs: None)

    command = get_restart_command(python_executable="/usr/bin/python3", argv0="python")

    assert command == ["/usr/bin/python3", "-c", "from vibe.cli import main; main()"]


def test_restart_invocation_command_adds_explicit_restart(monkeypatch, tmp_path):
    vibe_path = tmp_path / "bin" / "vibe"
    vibe_path.parent.mkdir()
    vibe_path.write_text("#!/bin/sh\n", encoding="utf-8")
    vibe_path.chmod(0o755)
    monkeypatch.setenv("VIBE_CURRENT_EXECUTABLE", str(vibe_path))

    command = get_restart_invocation_command()

    assert command == [str(vibe_path), "restart"]


def test_restart_shell_command_adds_explicit_restart(monkeypatch):
    monkeypatch.delenv("VIBE_CURRENT_EXECUTABLE", raising=False)
    monkeypatch.setattr("vibe.upgrade.shutil.which", lambda *args, **kwargs: None)

    command = get_restart_shell_command(python_executable="/usr/bin/python3", argv0="python")

    assert command == "/usr/bin/python3 -c 'from vibe.cli import main; main()' restart"


def test_get_restart_environment_adds_source_root_for_python_fallback(monkeypatch):
    monkeypatch.delenv("VIBE_CURRENT_EXECUTABLE", raising=False)
    monkeypatch.setattr("vibe.upgrade.shutil.which", lambda *args, **kwargs: None)

    env = get_restart_environment(argv0="python", base_env={"PYTHONPATH": "/existing/path"})

    source_root = str(Path(__file__).resolve().parents[1])
    assert env is not None
    assert env["PYTHONPATH"] == f"{source_root}{os.pathsep}/existing/path"


def test_get_restart_environment_normalizes_relative_pythonpath_entries(monkeypatch, tmp_path):
    monkeypatch.delenv("VIBE_CURRENT_EXECUTABLE", raising=False)
    monkeypatch.setattr("vibe.upgrade.shutil.which", lambda *args, **kwargs: None)
    monkeypatch.chdir(tmp_path)

    env = get_restart_environment(argv0="python", base_env={"PYTHONPATH": f".{os.pathsep}src"})

    source_root = str(Path(__file__).resolve().parents[1])
    assert env is not None
    assert env["PYTHONPATH"] == f"{source_root}{os.pathsep}{tmp_path}{os.pathsep}{tmp_path / 'src'}"


def test_api_runtime_process_was_running_checks_service_and_ui_pid_files(monkeypatch, tmp_path):
    service_pid_path = tmp_path / "service.pid"
    ui_pid_path = tmp_path / "ui.pid"
    service_pid_path.write_text("111", encoding="utf-8")
    ui_pid_path.write_text("222", encoding="utf-8")

    monkeypatch.setattr(api.paths, "get_runtime_pid_path", lambda: service_pid_path)
    monkeypatch.setattr(api.paths, "get_runtime_ui_pid_path", lambda: ui_pid_path)

    from vibe import runtime

    service_running = False
    ui_running = False

    def fake_ui_running(pid_path):
        return pid_path == ui_pid_path and ui_running

    monkeypatch.setattr(runtime, "service_process_running", lambda: service_running)
    monkeypatch.setattr(runtime, "ui_pid_file_points_to_running_ui", fake_ui_running)

    assert api._runtime_process_was_running() is False
    ui_running = True
    assert api._runtime_process_was_running() is True
    ui_running = False
    service_running = True
    assert api._runtime_process_was_running() is True


def test_cli_runtime_process_was_running_uses_service_process_state(monkeypatch):
    service_running = False

    monkeypatch.setattr(vibe.runtime, "service_process_running", lambda: service_running)
    monkeypatch.setattr(vibe.runtime, "ui_pid_file_points_to_running_ui", lambda: False)

    assert cli._runtime_process_was_running() is False
    service_running = True
    assert cli._runtime_process_was_running() is True


def test_cmd_upgrade_skips_install_when_already_latest(monkeypatch):
    monkeypatch.setattr(cli, "get_latest_version", lambda: {"error": None, "has_update": False, "latest": "2.2.0"})

    def fail_run(*args, **kwargs):
        raise AssertionError("subprocess.run should not be called when already latest")

    monkeypatch.setattr(cli.subprocess, "run", fail_run)

    assert cli.cmd_upgrade() == 0


def test_missing_first_run_config_does_not_block_package_plan(monkeypatch):
    monkeypatch.setattr(
        "config.v2_config.V2Config.load",
        lambda: (_ for _ in ()).throw(FileNotFoundError()),
    )


def test_get_safe_cwd_returns_absolute_existing_dir():
    cwd = get_safe_cwd()
    assert os.path.isabs(cwd)
    assert os.path.isdir(cwd)


def test_get_safe_cwd_falls_back_when_home_invalid(monkeypatch):
    monkeypatch.setenv("HOME", "/nonexistent_dir_for_test")
    cwd = get_safe_cwd()
    assert os.path.isabs(cwd)
    assert os.path.isdir(cwd)
    assert cwd != "/nonexistent_dir_for_test"


@pytest.mark.parametrize("launcher", (None, "/tmp/uv/tools/avibe-os/bin/vibe"))
def test_exact_uv_repair_without_a_stable_launcher_fails_before_mutation(monkeypatch, launcher):
    monkeypatch.setattr(vibe_upgrade, "find_uv_binary", lambda **_: "/usr/bin/uv")
    plan = build_upgrade_plan(
        python_executable="/tmp/uv/tools/avibe-os/bin/python",
        vibe_path=launcher, version="3.0.14",
        base_env={"PATH": "/usr/bin"},
    )
    assert plan.activation is None
    assert plan.preflight_error
    run = Mock()
    with pytest.raises(ValueError, match="stable vibe launcher"):
        execute_upgrade_plan(plan, run=run)
    run.assert_not_called()


@pytest.mark.parametrize("tag", [
    "v3.1.0", "v3.2.0a1", "v3.2.0b1", "v3.2.0rc1", "v3.2.0.dev0",
    "v3.2.0.dev1", "v3.2.0.post1",
])
@pytest.mark.parametrize("method", ["pip", "uv"])
@pytest.mark.parametrize("selection", ["exact", "forward-pin", "forward-latest"])
def test_official_index_release_reaches_every_install_command(
    monkeypatch, tmp_path, tag, method, selection,
):
    from scripts.release_package_version import package_version_from_release_tag

    version = package_version_from_release_tag(tag)
    # No PEP610 record is the normal index-install shape, including dev.
    monkeypatch.setattr(vibe_upgrade, "is_uv_tool_install", lambda _: method == "uv")
    monkeypatch.setattr(vibe_upgrade, "is_legacy_uv_tool_install", lambda _: False)
    monkeypatch.setattr(vibe_upgrade, "find_uv_binary", lambda **_: "/usr/bin/uv" if method == "uv" else None)
    monkeypatch.setattr(vibe_upgrade, "atomic_uv_install_root", lambda: tmp_path / "generations")
    core = "avibe-os" if selection == "forward-latest" else f"avibe-os=={version}"
    source = {"version": version} if selection == "exact" else {
        "package_spec": core, "target_version": version,
    }
    plan = build_upgrade_plan(
        python_executable="/fixture/bin/python",
        vibe_path=str(tmp_path / "bin" / "vibe"),
        base_env={"PATH": "/usr/bin"},
        **source,
    )
    assert plan.method == method
    assert plan.preflight_error is None
    assert (plan.activation is not None) is (method == "uv")
    commands = [c for c in (plan.command, plan.preflight_command, plan.preflight_fallback_command) if c]
    assert commands
    for command in commands:
        assert core in command
        assert not any("avibe-memory" in item for item in command)


@pytest.mark.parametrize("tag", [
    "gh-v3.2.0.dev1", "gh-v3.2.0-dev1", "gh-v03.02.00dev01", "v3.2.0.dev1",
])
@pytest.mark.parametrize("method", ["pip", "uv"])
@pytest.mark.parametrize("exact", [False, True], ids=["forward", "exact"])
@pytest.mark.parametrize("named", [False, True], ids=["raw-url", "named-url"])
def test_published_dev_origin_reaches_every_install_command(
    monkeypatch, tmp_path, tag, method, exact, named,
):
    from scripts.release_package_version import package_version_from_release_tag

    version = package_version_from_release_tag(tag)
    release_base = "https://github.com/avibe-bot/avibe/releases/download"
    directory = f"{release_base}/{tag}"
    core = f"{directory}/avibe_os-{version}-py3-none-any.whl"
    # A forward plan must use the selected target, not this older installed
    # origin. This exercises the artifact-version gate as well as URL selection.
    monkeypatch.setattr(vibe_upgrade, "is_uv_tool_install", lambda _: method == "uv")
    monkeypatch.setattr(vibe_upgrade, "is_legacy_uv_tool_install", lambda _: False)
    monkeypatch.setattr(vibe_upgrade, "find_uv_binary", lambda **_: "/usr/bin/uv" if method == "uv" else None)
    monkeypatch.setattr(vibe_upgrade, "atomic_uv_install_root", lambda: tmp_path / "generations")
    launcher = tmp_path / "bin" / "vibe"
    spec = f"avibe-os @ {core}" if named else core
    source = {"version": version, "core_spec": spec} if exact else {
        "package_spec": spec, "target_version": "9.0.0",
    }
    plan = build_upgrade_plan(
        python_executable="/fixture/bin/python",
        vibe_path=str(launcher),
        base_env={"PATH": "/usr/bin"},
        **source,
    )
    assert plan.method == method
    assert plan.preflight_error is None
    assert (plan.activation is not None) is (method == "uv")
    commands = [c for c in (plan.command, plan.preflight_command, plan.preflight_fallback_command) if c]
    assert commands
    for command in commands:
        assert spec in command
        assert not any("9.0.0" in item or "[memory]" in item for item in command)


def test_an_exact_plan_installs_the_named_sources_instead_of_index_pins(monkeypatch):
    monkeypatch.setattr("vibe.upgrade.os.path.exists", lambda path: True)
    monkeypatch.setattr("vibe.upgrade.os.access", lambda path, mode: True)

    shared = {
        "base_env": {"PATH": "/usr/bin"},
        "version": PREVIEW_VERSION,
        "package_name": "avibe-os",
        "core_spec": PREVIEW_CORE_URL,
    }
    uv_plan = build_upgrade_plan(
        python_executable="/tmp/.local/share/uv/tools/avibe-os/bin/python",
        uv_path="/usr/local/bin/uv",
        vibe_path="/custom/bin/vibe",
        **shared,
    )
    assert uv_plan.command == [
        "/usr/local/bin/uv",
        "tool",
        "install",
        PREVIEW_CORE_URL,
        "--python",
        ">=3.10",
        "--force",
    ]
    pip_plan = build_upgrade_plan(python_executable="/usr/bin/python3", uv_path=None, **shared)
    assert pip_plan.command == [
        "/usr/bin/python3",
        "-m",
        "pip",
        "install",
        "--force-reinstall",
        PREVIEW_CORE_URL,
    ]

    # Every command an installer runs has to reach the release. A pin left in
    # any one of them resolves against an index that never served this version,
    # which is the failure the sources exist to remove.
    for plan in (uv_plan, pip_plan):
        commands = [
            command
            for command in (plan.command, plan.preflight_command, plan.preflight_fallback_command)
            if command
        ]
        assert commands
        for command in commands:
            assert PREVIEW_CORE_URL in command
            assert f"avibe-os=={PREVIEW_VERSION}" not in command
        assert "--upgrade" not in plan.command
        assert FORCES_THE_INSTALL[plan.method] in plan.command


def test_the_release_index_is_signed_and_never_older_than_the_last_one_read(monkeypatch, tmp_path):
    from tests.test_program_layer_loader import Key
    from vibe import release_dependencies

    root, layer = Key("root"), Key("layer")
    monkeypatch.setattr(release_dependencies, "ROOTS", {"root": root.public.hex()})
    monkeypatch.setattr(vibe_upgrade.config_paths, "get_state_dir", lambda: tmp_path)
    monkeypatch.delenv("AVIBE_RELEASE_INDEX_URL", raising=False)

    def index(sequence, keys_version=1, key=layer):
        envelope = json.loads(key.seal("releases", {"repository": "avibe-bot/avibe", "sequence": sequence, "releases": []}))
        keys = json.loads(root.seal("keys", {"version": keys_version, "keys": [layer.entry()]}))
        return json.dumps({**envelope, "keys": keys}).encode()

    read = vibe_upgrade._read_release_index
    assert read(index(5))["releases"] == read(index(5))["releases"] == []
    assert read(index(7))["sequence"] == 7
    with pytest.raises(ValueError, match="older"):
        read(index(6))
    with pytest.raises(ValueError, match="does not match"):
        read(index(99, key=Key("layer")))
    assert read(index(8))["sequence"] == 8  # A list that was refused is not remembered.
    # After the root threw a key out, whatever that key had signed no longer counts.
    assert read(index(1, keys_version=2))["sequence"] == 1
    with pytest.raises(ValueError, match="older"):
        read(index(9))
    (tmp_path / "release-list.json").write_text("broken", encoding="utf-8")
    assert read(index(3))["sequence"] == 3
    # A developer's own index is taken as it is; the one from our mirror never is without a signature.
    plain = json.dumps({"schema_version": 1, "repository": "avibe-bot/avibe", "releases": []}).encode()
    with pytest.raises(ValueError):
        read(plain)
    monkeypatch.setenv("AVIBE_RELEASE_INDEX_URL", "http://127.0.0.1:1/index.json")
    assert read(plain)["releases"] == []


def test_a_list_of_previews_that_cannot_be_read_is_not_nothing_newer(monkeypatch, tmp_path, capsys):
    _write_release_feeds(tmp_path, monkeypatch, stable=["3.2.6"], candidates=["3.2.7rc1"])
    monkeypatch.setenv("AVIBE_RELEASE_INDEX_URL", (tmp_path / "missing.json").as_uri())
    read = vibe_upgrade.get_latest_version_info

    assert read("3.2.6", prereleases=True)["previews_unread"] is True
    assert "previews_unread" not in read("3.2.6")  # Nobody asked for previews.
    assert "previews_unread" not in read("3.2.5", prereleases=True)  # A newer stable release is there.

    monkeypatch.setattr("vibe.__version__", "3.2.6", raising=False)
    monkeypatch.setattr(api, "get_build_identity", lambda: SimpleNamespace(kind="package", as_dict=lambda: {"kind": "package"}))
    monkeypatch.setattr(api, "is_desktop_managed_runtime", lambda: False)
    monkeypatch.setattr(api, "prerelease_updates_enabled", lambda: True)
    asked, unasked = _read_version_info(explicit=True), _read_version_info()
    assert asked["error"] and not asked["has_update"]
    assert unasked["error"] is None and "previews_unread" not in {**asked, **unasked}

    monkeypatch.setattr(vibe_upgrade, "is_desktop_managed_runtime", lambda: False)
    monkeypatch.setattr(vibe_upgrade, "self_update_block", lambda **_: None)
    monkeypatch.setattr(vibe_upgrade, "blocked_upgrade_for_cli", lambda _version: None)
    monkeypatch.setattr(cli, "get_latest_version", lambda: read("3.2.6", prereleases=True))
    for command in (cli.cmd_upgrade, cli.cmd_check_update):
        assert command() == 1
        said = capsys.readouterr().out
        assert "could not be read" in said and "using the latest" not in said
    assert cli.cmd_check_update(SimpleNamespace(json=True)) == 0
    assert json.loads(capsys.readouterr().out)["previews_unread"] is True


def test_a_wrong_file_is_named_as_such_and_no_proxy_is_advised():
    from vibe.release_dependencies import WrongFile

    for language, words in (("en", "not the one this release names"), ("zh", "不一样")):
        text = vibe_upgrade.upgrade_failure_help(WrongFile("Avibe wheel SHA-256 mismatch"), "uv", language)
        assert words in text and "PROXY" not in text
    assert vibe_upgrade.upgrade_failure_help(OSError("unreachable"), "uv") == vibe_upgrade.upgrade_download_help("uv")
