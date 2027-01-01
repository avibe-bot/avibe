"""Retire idle installations while preserving live users and handoffs."""

from __future__ import annotations

import vibe.upgrade


import asyncio
import json
import logging
import os
from pathlib import Path
import shutil
import subprocess
import sys
import threading
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
import zipfile

import psutil
import pytest

from config import paths
from vibe import install_generations as retention
from vibe import upgrade
from vibe import runtime

pytestmark = pytest.mark.usefixtures("package_install_disk_capacity")


OFFICIAL_PATHS = retention._runtime_paths
INSTALLER_IS_LIVE = retention._installer_is_live


@pytest.fixture
def installation(tmp_path, monkeypatch):
    root = tmp_path / "home with 空格" / "runtime" / "install-generations"
    launcher = tmp_path / "stable" / "vibe"
    launcher.parent.mkdir()
    monkeypatch.setenv("PATH", os.pathsep.join([str(launcher.parent), os.environ.get("PATH", "")]))
    monkeypatch.setattr(upgrade, "atomic_uv_install_root", lambda: root)
    monkeypatch.setattr(upgrade, "verify_upgrade_candidate", lambda _: upgrade.IntegrityResult(True, 1))
    monkeypatch.setattr(retention, "_runtime_paths", lambda: set(), raising=False)
    monkeypatch.setattr(retention, "_invocation_paths", lambda: set(), raising=False)
    # Never enumerate the host. Tests for the official PID and marker readers
    # supply their own narrow Process doubles, independent of this scan.
    monkeypatch.setattr(retention.psutil, "pids", lambda: [os.getpid()])
    monkeypatch.setattr(retention, "_installer_is_live", lambda _: False)
    return root, launcher


def candidate(
    root, name, *, layout="uv/tools", package="avibe-os",
    export_name="vibe", entry_name="vibe", copy_export=False,
):
    generation = root / name
    environment = generation / layout / package
    target = environment / "bin" / "vibe"
    target.parent.mkdir(parents=True)
    target.write_text(f"#!/bin/sh\n# {generation}\nexit 0\n", encoding="utf-8")
    target.chmod(0o755)
    (environment / "pyvenv.cfg").write_text("include-system-site-packages = false\n")
    exported = generation / "bin" / export_name
    exported.parent.mkdir()
    # uv links a tool's launcher on POSIX and copies it on Windows.
    if copy_export:
        shutil.copy2(target, exported)
    else:
        exported.symlink_to(target)
    (environment / "uv-receipt.toml").write_text(
        f'[tool]\nrequirements = [{{ name = "{package}" }}]\n'
        f'entrypoints = [{{ name = {json.dumps(entry_name)}, install-path = {json.dumps(str(exported))} }}]\n',
        encoding="utf-8",
    )
    return exported


def activate(root, launcher, name, **kwargs):
    exported = candidate(root, name, **kwargs)
    upgrade.activate_installer_candidate(upgrade.AtomicActivation(
        launcher, exported, upgrade._launcher_generation(launcher, root),
    ))
    return exported


def collect(launcher):
    return retention.collect_install_generations(launcher)


def test_a_start_beside_an_update_collects_nothing_and_shows_no_traceback(installation, caplog):
    root, launcher = installation
    for name in ("old", "new"):
        activate(root, launcher, name)
    (root / "left").mkdir()
    held, done = threading.Event(), threading.Event()

    def update():
        with upgrade.atomic_upgrade_lock():
            held.set()
            done.wait(30)

    updating = threading.Thread(target=update)
    updating.start()
    try:
        assert held.wait(30)
        caplog.clear()
        with caplog.at_level(logging.INFO, logger=retention.logger.name):
            assert collect(launcher) == []
    finally:
        done.set()
        updating.join()
    assert [(line.levelname, line.exc_info) for line in caplog.records] == [("INFO", None)]


@pytest.mark.parametrize("link", ["symlink", "hardlink", "copy"])
@pytest.mark.parametrize("layout", ["tools", "uv/tools"])
def test_repeated_installations_leave_only_selected_generation(
    installation, monkeypatch, link, layout,
):
    root, launcher = installation
    if link != "symlink":
        monkeypatch.setattr(
            upgrade, "_prepare_launcher_replacement",
            lambda path, target: os.link(target.resolve(), path) if link == "hardlink" else shutil.copy2(target, path),
        )
    for index in range(6):
        name = f"1600000000-999999-{index}" if index % 2 else f"{index:032x}"
        current = activate(root, launcher, name, layout=layout)
        assert current.is_file()
        assert {path.name for path in root.iterdir()} == {name}
        assert upgrade._launcher_generation(launcher, root) == current.parent.parent


@pytest.mark.parametrize("layout", ["tools", "uv/tools"])
@pytest.mark.parametrize("entry_name,export_name", [
    ("vibe", "vibe"), ("vibe", "vibe.exe"), ("vibe.exe", "vibe.exe"),
])
def test_uv_logical_entrypoint_and_platform_export_converge(
    installation, layout, entry_name, export_name,
):
    """uv strips EXE_SUFFIX from receipt names, not from Windows export paths.

    These are portable artifact/activation cases, not native Windows execution.
    """
    root, launcher = installation
    for index in range(3):
        exported = candidate(
            root, f"generation-{index}", layout=layout,
            entry_name=entry_name, export_name=export_name,
        )
        generation = exported.parent.parent
        assert retention._uv_installation(generation) is not None
        upgrade.activate_installer_candidate(upgrade.AtomicActivation(
            launcher, exported, upgrade._launcher_generation(launcher, root),
        ))
        assert {path.name for path in root.iterdir()} == {generation.name}
        assert launcher.resolve() == exported.resolve()


@pytest.mark.parametrize("entry_name,export_name", [
    ("other", "vibe.exe"), ("vibe", "other.exe"),
    ("vibe", "vibe.exe.exe"), ("vibe.exe", "vibe"),
])
def test_receipt_export_normalization_is_not_general_suffix_matching(
    installation, entry_name, export_name,
):
    root, launcher = installation
    unknown = candidate(root, "unknown", entry_name=entry_name, export_name=export_name)
    assert retention._uv_installation(unknown.parent.parent) is None
    activate(root, launcher, "selected")
    assert unknown.exists()


@pytest.mark.parametrize("foreign_kind", ["symlink", "script"])
def test_foreign_path_command_does_not_block_managed_retirement(
    installation, monkeypatch, tmp_path, foreign_kind,
):
    root, launcher = installation
    foreign = tmp_path / "foreign-bin" / "vibe"
    foreign.parent.mkdir()
    foreign_contents = "#!/bin/sh\n# unrelated installation outside the managed root\nexit 0\n"
    if foreign_kind == "symlink":
        target = tmp_path / "foreign-target"
        target.write_text(foreign_contents)
        target.chmod(0o755)
        foreign.symlink_to(target)
    else:
        foreign.write_text(foreign_contents)
        foreign.chmod(0o755)
    monkeypatch.setenv("PATH", os.pathsep.join([str(foreign.parent), os.environ["PATH"]]))
    assert shutil.which("vibe") == str(foreign)

    for index in range(3):
        current = activate(root, launcher, f"generation-{index}")

    assert {path.name for path in root.iterdir()} == {"generation-2"}
    assert launcher.resolve() == current.resolve()
    assert foreign.read_text() == foreign_contents
    assert subprocess.run([str(launcher)], check=False).returncode == 0


@pytest.mark.parametrize("link", ["symlink", "hardlink", "copy"])
def test_unrecognized_in_root_selected_generation_cannot_authorize_retirement(
    installation, link,
):
    root, launcher = installation
    old = candidate(root, "old")
    selected = candidate(root, "selected")
    (root / "selected" / "uv" / "tools" / "avibe-os" / "uv-receipt.toml").unlink()
    if link == "symlink":
        launcher.symlink_to(selected)
    elif link == "hardlink":
        os.link(selected.resolve(), launcher)
    else:
        shutil.copy2(selected, launcher)
        upgrade._update_launcher_generation_marker(launcher, selected, root)
    assert collect(launcher) == []
    assert old.exists()
    assert subprocess.run([str(launcher)], check=False).returncode == 0
    # A later recognized activation restores ordinary retirement.
    current = activate(root, launcher, "recovered")
    assert not old.exists()
    assert selected.exists()  # Unknown installations never become garbage by name.
    assert current.exists()


@pytest.mark.parametrize("selector", ["primary", "path"])
def test_in_root_wrapper_preserves_the_selected_command_dependency(
    installation, tmp_path, monkeypatch, selector,
):
    root, launcher = installation
    old = candidate(root, "old")
    wrapper = root / "unknown" / "bin" / "vibe"
    wrapper.parent.mkdir(parents=True)
    wrapper.write_text(f'#!/bin/sh\nexec "{old}" "$@"\n')
    wrapper.chmod(0o755)
    if selector == "primary":
        selected_command = launcher
    else:
        selected_command = tmp_path / "path-first" / "vibe"
        selected_command.parent.mkdir()
        monkeypatch.setenv("PATH", os.pathsep.join([
            str(selected_command.parent), os.environ["PATH"],
        ]))
    selected_command.symlink_to(wrapper)
    assert subprocess.run([str(selected_command)], check=False).returncode == 0
    if selector == "primary":
        collect(launcher)
    else:
        current = activate(root, launcher, "current")
        assert current.exists()
    assert old.exists()
    assert subprocess.run([str(selected_command)], check=False).returncode == 0


def test_reclaims_fifteen_historical_generations_without_activation_receipts(installation):
    root, launcher = installation
    for index in range(15):
        candidate(
            root, f"{index:032x}", layout="tools" if index % 2 else "uv/tools",
            package="vibe-remote" if index % 3 else "avibe-os",
        )
    unknown = root / "not-an-install"
    unknown.mkdir()
    (unknown / "user-file").write_text("preserve")
    selected = activate(root, launcher, "selected")
    assert selected.is_file()
    assert {path.name for path in root.iterdir()} == {"selected", "not-an-install"}
    assert (unknown / "user-file").read_text() == "preserve"


def test_canonical_uv_history_is_retired_after_a_managed_activation(installation, tmp_path):
    root, launcher = installation
    candidate(root, "old-one", layout="tools")
    candidate(root, "old-two")
    canonical = tmp_path / "canonical-uv" / "bin" / "vibe"
    canonical.parent.mkdir(parents=True)
    canonical.write_text("#!/bin/sh\nexit 0\n")
    canonical.chmod(0o755)
    launcher.symlink_to(canonical)
    collect(launcher)
    assert {path.name for path in root.iterdir()} == {"old-one", "old-two"}
    assert launcher.resolve() == canonical
    assert canonical.is_file()
    current = activate(root, launcher, "selected")
    assert current.exists()
    assert {path.name for path in root.iterdir()} == {"selected"}
    assert canonical.is_file()


def test_official_runtime_and_current_invocation_survive_until_handoff(
    installation, monkeypatch,
):
    root, launcher = installation
    service = candidate(root, "service")
    ui = candidate(root, "ui")
    invocation = candidate(root, "invocation")
    monkeypatch.setattr(retention, "_runtime_paths", lambda: {service, ui})
    monkeypatch.setattr(retention, "_invocation_paths", lambda: {invocation})
    current = activate(root, launcher, "current")
    assert {path.name for path in root.iterdir()} == {"service", "ui", "invocation", "current"}
    monkeypatch.setattr(retention, "_runtime_paths", lambda: {current})
    monkeypatch.setattr(retention, "_invocation_paths", lambda: {current})
    collect(launcher)
    assert {path.name for path in root.iterdir()} == {"current"}


def test_unregistered_old_process_keeps_late_import_until_exit(
    installation, tmp_path, monkeypatch,
):
    root, launcher = installation
    old = candidate(root, "old")
    generation = old.parent.parent
    environment = generation / "uv" / "tools" / "avibe-os"
    module = environment / "retired_feature.py"
    module.write_text("VALUE = 'old'\n")
    python = environment / "bin" / "python"
    python.symlink_to(sys.executable)
    process = subprocess.Popen(
        [str(python), "-c",
         "import sys; sys.path.insert(0, sys.argv[1]); print('ready', flush=True); "
         "sys.stdin.readline(); import retired_feature", str(environment)],
        cwd=tmp_path, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, text=True,
    )
    monkeypatch.setattr(retention.psutil, "pids", lambda: [os.getpid(), process.pid])
    try:
        assert process.stdout.readline().strip() == "ready"
        current = activate(root, launcher, "current")
        assert generation.is_dir()
        assert current.exists()
        assert subprocess.run([str(launcher)], check=False).returncode == 0
    finally:
        _, error = process.communicate("\n", timeout=10)
    assert process.returncode == 0, error
    assert collect(launcher) == [generation]


def test_process_references_pin_only_their_generations(installation, monkeypatch):
    root, launcher = installation
    selected = activate(root, launcher, "selected")
    cwd, exe, opened, arg, embedded, idle = (
        candidate(root, name) for name in ("cwd", "exe", "opened file", "argv", "embedded", "arg")
    )
    # No service records, parent chain or recognizable helper names.
    processes = {pid: Mock(wraps=psutil.Process()) for pid in range(100, 104)}
    processes[100].cwd.return_value = str(cwd.parent.parent)
    processes[101].exe.return_value = str(exe)
    processes[101].open_files.return_value = [SimpleNamespace(path=str(opened))]
    processes[102].cmdline.return_value = [sys.executable, str(arg), f'--data="{embedded}"']
    processes[103].open_files.side_effect = psutil.NoSuchProcess(103)
    # An accessible reference counts even when another account started it.
    processes[101].uids.return_value = SimpleNamespace(real=-1, effective=-1)
    processes[101].username.return_value = "different-account"
    real = psutil.Process
    monkeypatch.setattr(psutil, "pids", lambda: [os.getpid(), *processes])
    monkeypatch.setattr(psutil, "Process", lambda pid=None: processes[pid] if pid in processes else real(pid))
    assert collect(launcher) == [idle.parent.parent]
    assert all(path.exists() for path in (cwd, exe, opened, arg, embedded, selected))

    processes[103].open_files.side_effect = psutil.AccessDenied(103)
    retry = candidate(root, "retry")
    assert collect(launcher) == [retry.parent.parent]
    # A shell installer can stage outside the lock during a process scan.
    def stage():
        retention.mark_install_generation(selected, os.getpid())
        return [os.getpid()]

    monkeypatch.setattr(psutil, "pids", stage)
    monkeypatch.setattr(retention, "_installer_is_live", INSTALLER_IS_LIVE)
    assert collect(launcher) == []
    assert cwd.exists()
    retention.finish_install_generation(selected)
    monkeypatch.setattr(psutil, "pids", lambda: [os.getpid()])
    processes.clear()
    monkeypatch.setattr(retention, "_PROCESS_SCAN_SECONDS", 0)
    assert collect(launcher) == []
    assert cwd.exists()


@pytest.mark.parametrize("other_reference", [True, False])
def test_consumed_source_snapshot_is_not_a_live_dependency(installation, monkeypatch, other_reference):
    root, launcher = installation
    old = activate(root, launcher, "old")
    current = candidate(root, "current")
    args = ["--launcher", str(launcher), "--candidate", str(current), "--source-generation", str(old.parent.parent)]
    monkeypatch.setattr(sys, "argv", [str(current), "__activate-install", *args])
    caller = Mock(wraps=psutil.Process(), pid=os.getpid())
    caller.cmdline.return_value = [sys.executable, *sys.argv]
    other = Mock(wraps=psutil.Process(), pid=9876)
    other.cmdline.return_value = [sys.executable, *sys.argv] if other_reference else [sys.executable]
    monkeypatch.setattr(psutil, "pids", lambda: [os.getpid(), other.pid])
    monkeypatch.setattr(psutil, "Process", lambda pid=None: other if pid == other.pid else caller)
    upgrade.activate_installer_candidate(upgrade.AtomicActivation(launcher, current, old.parent.parent))
    assert old.exists() is other_reference
    assert current.exists()


@pytest.mark.parametrize("role", ["unrelated", "kernel", "cloudflared", "sink", "service", "ui"])
@pytest.mark.parametrize("denied", [psutil.AccessDenied, PermissionError])
def test_only_anchor_inspection_denial_defers(installation, monkeypatch, role, denied):
    root, launcher = installation
    activate(root, launcher, "selected")
    idle = candidate(root, "idle")
    referenced = candidate(root, "referenced")
    # No PID records. A Windows-style denial must not hide other readable
    # fields, nor may a same-owner system task pin every installation.
    process = Mock(wraps=psutil.Process(), pid=os.getpid())
    process.exe.return_value = sys.executable
    process.cmdline.return_value = [sys.executable, str(referenced)]
    process.open_files.side_effect = denied(process.pid)
    if role == "cloudflared":
        process.exe.return_value = r"C:\Apps\CLOUDFLARED.EXE"
        process.cmdline.side_effect = denied(process.pid)
    elif role == "sink":
        process.cmdline.return_value = [sys.executable, "-m", "vibe.log_sink", "stdout.log"]
    elif role == "service":
        process.cmdline.return_value = [sys.executable, "-m", "vibe.service_main"]
    elif role == "ui":
        process.cmdline.return_value = runtime.ui_server_argv(sys.executable, "localhost", 1234)
    elif role == "kernel":
        process.exe.return_value = process.cwd.return_value = ""
        process.cmdline.return_value = []
        process.open_files.side_effect = None
        process.open_files.return_value = []
    monkeypatch.setattr(psutil, "Process", lambda pid=None: process)
    collect(launcher)
    assert idle.exists() is (role not in {"unrelated", "kernel"})
    assert referenced.exists() is (role != "kernel")


def test_registered_shebang_connector_keeps_only_its_live_generation(installation, monkeypatch):
    root, launcher = installation
    activate(root, launcher, "selected")
    live = candidate(root, "live")
    idle = candidate(root, "idle")
    pid = os.getpid()
    path = paths.get_runtime_remote_access_pid_path()
    path.parent.mkdir(exist_ok=True, parents=True)
    path.write_text(str(pid))
    process = Mock(wraps=psutil.Process(), pid=pid)
    process.is_running.return_value = True
    process.cwd.return_value = str(live.parent)
    process.exe.return_value = "/usr/bin/python3"
    process.cmdline.return_value = ["/usr/bin/python3", "/path/cloudflared"]
    monkeypatch.setattr(psutil, "Process", lambda pid=None: process)
    assert collect(launcher) == [] and idle.exists()  # A script name alone cannot verify a reused PID.
    process.cmdline.return_value = ["/usr/bin/python3", "/path/cloudflared", "tunnel", "--metrics", "localhost:1234"]
    assert collect(launcher) == [idle.parent.parent]
    assert live.exists()


@pytest.mark.parametrize("record", ["pid-file", "candidate-file", "pid", "active", "candidate", "draining"])
def test_unverifiable_tunnel_record_defers_even_without_visible_identity(installation, monkeypatch, record, caplog):
    root, launcher = installation
    activate(root, launcher, "selected")
    idle = candidate(root, "idle")
    pid = os.getpid()
    path = paths.get_runtime_remote_access_pid_path()
    path.parent.mkdir(exist_ok=True, parents=True)
    if record == "pid-file":
        path.write_text(str(pid))
    elif record == "candidate-file":
        path.with_name("remote-access-cloudflared-candidate.pid").write_text(str(pid))
    else:
        path.with_suffix(".json").write_text(json.dumps({record: pid if record == "pid" else {"pid": pid}}))
    process = Mock(wraps=psutil.Process(), pid=pid)
    process.is_running.return_value = True
    process.exe.side_effect = PermissionError()
    process.cmdline.side_effect = psutil.AccessDenied(pid)
    monkeypatch.setattr(psutil, "Process", lambda pid=None: process)
    assert collect(launcher) == [] and idle.exists()
    process.exe.side_effect = process.cmdline.side_effect = None
    process.exe.return_value = "/bin/unrelated"
    process.cmdline.return_value = ["/bin/unrelated", "/private/not-cloudflared", "tunnel", "--metrics", "sensitive"]
    caplog.clear()
    assert collect(launcher) == [] and idle.exists()  # PID reuse, not verified
    assert caplog.text.count(f"registered connector pid={pid} failed exe/cmdline identity") == 1
    assert "sensitive" not in caplog.text and "/private/" not in caplog.text
    process.exe.return_value = "/bin/cloudflared"
    process.cmdline.return_value = ["/bin/cloudflared", "tunnel", "run"]
    assert collect(launcher) == [idle.parent.parent]


@pytest.mark.parametrize("record", ["service", "ui"])
def test_stale_registered_runtime_pid_is_not_an_unrelated_process(installation, monkeypatch, record, caplog):
    root, launcher = installation
    activate(root, launcher, "selected")
    idle = candidate(root, "idle")
    path = paths.get_runtime_pid_path() if record == "service" else paths.get_runtime_ui_pid_path()
    path.parent.mkdir(exist_ok=True, parents=True)
    path.write_text(str(os.getpid()))
    process = Mock(wraps=psutil.Process(), pid=os.getpid())
    process.is_running.return_value = True
    process.cmdline.return_value = [sys.executable, "-m", "something_else"]
    monkeypatch.setattr(psutil, "Process", lambda pid=None: process)
    assert collect(launcher) == [] and idle.exists()
    assert caplog.text.count(f"registered service/UI pid={os.getpid()} failed cmdline identity") == 1
    process.cmdline.return_value = (
        [sys.executable, "/app/vibe/service_main.py"] if record == "service"
        else runtime.ui_server_argv(sys.executable, "localhost", 1234)
    )
    assert collect(launcher) == [idle.parent.parent]


@pytest.mark.parametrize("argv", [["main.py"], ["-m", "main"]])
def test_unregistered_main_is_not_an_avibe_anchor(installation, monkeypatch, argv):
    root, launcher = installation
    activate(root, launcher, "selected")
    idle = candidate(root, "idle")
    proc = Mock(wraps=psutil.Process())
    proc.cmdline.return_value = ["python", *argv]
    proc.cwd.side_effect = proc.exe.side_effect = proc.open_files.side_effect = psutil.AccessDenied()
    monkeypatch.setattr(psutil, "Process", lambda pid: proc)
    assert collect(launcher) == [idle.parent.parent]
    candidate(root, "retry")
    path = paths.get_runtime_pid_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(str(os.getpid()))
    assert collect(launcher) == []


def test_overlapping_generation_names_keep_the_longest_match(installation, monkeypatch):
    root, launcher = installation
    activate(root, launcher, "selected")
    short = candidate(root, "gen")
    long = candidate(root, "gen old")
    proc = Mock(wraps=psutil.Process())
    proc.cwd.return_value = str(long.parent)
    monkeypatch.setattr(psutil, "Process", lambda pid: proc)
    # Force shorter-first iteration rather than depend on randomized set order.
    ordered = dict.fromkeys([short.parent.parent, long.parent.parent]).keys()
    assert retention._live_generations(root, ordered) == {long.parent.parent}
    assert collect(launcher) == [short.parent.parent]
    assert long.exists()


@pytest.mark.parametrize("case", ["relative", "custom", "legacy", "darwin"])
def test_path_variants_protect_a_live_reference(installation, monkeypatch, tmp_path, case):
    root, launcher = installation
    activate(root, launcher, "selected")
    idle = candidate(root, "idle")
    live = candidate(root, "Café")
    proc = Mock(wraps=psutil.Process())
    proc.cwd.return_value = str(root.parent)
    if case == "relative":
        arg = str(Path("other") / ".." / live.relative_to(root.parent))
    elif case == "darwin":
        monkeypatch.setattr(retention, "sys", SimpleNamespace(platform="darwin", argv=[]))
        arg = str(live).upper().replace("É", "E\u0301")
    else:
        alias = tmp_path / (".vibe_remote" if case == "legacy" else "custom-home")
        alias.symlink_to(root.parent.parent, target_is_directory=True)
        monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
        if case == "custom":
            monkeypatch.setenv("AVIBE_HOME", str(alias))
        arg = str(alias / live.relative_to(root.parent.parent))
    proc.cmdline.return_value = [sys.executable, arg]
    monkeypatch.setattr(psutil, "Process", lambda pid: proc)
    assert collect(launcher) == [idle.parent.parent]
    assert live.exists()


@pytest.mark.parametrize("case", ["incomplete", "changed", "process", "status"])
def test_scan_safeguards_defer_before_any_deletion(installation, monkeypatch, case):
    root, launcher = installation
    activate(root, launcher, "selected")
    idle = candidate(root, "idle")
    pid = os.getpid()
    path = paths.get_runtime_remote_access_pid_path()
    path.parent.mkdir(exist_ok=True, parents=True)
    proc = Mock(wraps=psutil.Process(), pid=pid)
    proc.is_running.return_value = True
    proc.cmdline.return_value = ["cloudflared", "tunnel", "run"]
    lookup = Mock(return_value=proc)
    monkeypatch.setattr(psutil, "Process", lookup)
    if case == "incomplete":
        monkeypatch.setattr(psutil, "pids", lambda: [])
    elif case == "changed":
        def files():
            path.write_text(str(pid))
            return []
        proc.open_files.side_effect = files
    else:
        path.write_text(str(pid))
        (lookup if case == "process" else proc.status).side_effect = psutil.AccessDenied(pid)
    assert collect(launcher) == [] and idle.exists()


@pytest.mark.parametrize("phase", ["scan", "retire"])
def test_cancel_install_collection_stops_before_next_unit(installation, monkeypatch, phase):
    root, launcher = installation
    activate(root, launcher, "selected")
    first, second = candidate(root, "first"), candidate(root, "second")
    cancel = threading.Event()
    if phase == "scan":
        def enumerate_pids():
            cancel.set()
            return [os.getpid()]
        monkeypatch.setattr(psutil, "pids", enumerate_pids)
        lookup = Mock(wraps=psutil.Process)
        monkeypatch.setattr(psutil, "Process", lookup)
    else:
        retire = retention._retire_installation

        def retire_first(*args):
            retire(*args)
            cancel.set()
        monkeypatch.setattr(retention, "_retire_installation", retire_first)
    removed = retention.collect_install_generations(launcher, cancel_event=cancel)
    if phase == "scan":
        lookup.assert_not_called()
        assert not removed and first.exists()
    else:
        assert removed == [first.parent.parent]
    assert second.exists()


def test_windows_process_paths_ignore_case_and_separator(installation, monkeypatch):
    root, launcher = installation
    activate(root, launcher, "selected")
    old = candidate(root, "Old")
    idle = candidate(root, "Oldest")
    process = Mock(wraps=psutil.Process())
    process.cwd.return_value = str(old.parent).upper().replace("/", "\\")
    monkeypatch.setattr(retention, "sys", SimpleNamespace(platform="win32", argv=[]))
    monkeypatch.setattr(psutil, "Process", lambda pid=None: process)
    assert collect(launcher) == [idle.parent.parent]
    assert old.exists()


@pytest.fixture
def idle_controller():
    from core import controller

    owner = object.__new__(controller.Controller)
    owner.agent_service = SimpleNamespace(agents={}, retry_pending=AsyncMock())
    owner.session_handler = SimpleNamespace(evict_idle_sessions=AsyncMock())
    owner.config = SimpleNamespace()
    owner._get_idle_cleanup_timeouts = lambda: (0, 0)
    owner._recover_platform_credentials = AsyncMock()
    owner._maybe_cleanup_vault_wal = AsyncMock()
    owner._maybe_checkpoint_sqlite_wal = AsyncMock()
    owner._maybe_prune_agent_core_disk = AsyncMock()
    return owner


@pytest.mark.parametrize("shutdown", [True, False])
def test_cancel_install_worker_on_shutdown_or_task_cancellation(idle_controller, monkeypatch, shutdown):
    async def exercise():
        loop = asyncio.get_running_loop()
        entered = asyncio.Event()
        signals = []
        observed = []

        def sweep(*, cancel_event=None):
            signals.append(cancel_event)
            loop.call_soon_threadsafe(entered.set)
            observed.append(cancel_event is not None and cancel_event.wait(3))

        async def first_tick(_seconds):
            if signals:
                raise asyncio.CancelledError

        monkeypatch.setattr(retention, "collect_install_generations", sweep)
        monkeypatch.setattr(asyncio, "sleep", first_tick)
        task = asyncio.create_task(idle_controller.periodic_cleanup())
        await asyncio.wait_for(entered.wait(), 3)
        if shutdown:
            idle_controller.request_shutdown()
            assert signals[0] is not None and signals[0].is_set()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        return observed

    assert asyncio.run(exercise()) == [True]


def test_controller_retries_after_live_selected_marker_off_loop(installation, monkeypatch, idle_controller):
    from core import controller

    root, launcher = installation
    selected = activate(root, launcher, "selected")
    old = candidate(root, "idle")
    retention.mark_install_generation(selected, os.getpid())
    monkeypatch.setattr(retention, "_installer_is_live", INSTALLER_IS_LIVE)
    monkeypatch.setattr(upgrade, "get_running_vibe_path", lambda: str(launcher))
    owner = idle_controller
    clock = iter([60, 120, 21660, 43260])
    now = 0
    calls = []
    original = retention.collect_install_generations

    def sweep(**kwargs):
        calls.append((now, threading.get_ident()))
        return original(**kwargs)

    async def sleep(seconds):
        nonlocal now
        assert seconds == 60
        if now == 60:
            assert old.exists()
            retention.finish_install_generation(selected)
        now = next(clock, None)
        if now == 43260:
            owner.request_shutdown()
        if now is None:
            raise asyncio.CancelledError

    monkeypatch.setattr(controller, "time", SimpleNamespace(monotonic=lambda: now))
    monkeypatch.setattr(controller.asyncio, "sleep", sleep)
    monkeypatch.setattr(retention, "collect_install_generations", sweep)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(owner.periodic_cleanup())
    assert [when for when, _ in calls] == [60, 21660]
    assert all(thread != threading.get_ident() for _, thread in calls)
    assert not old.exists() and selected.exists()


@pytest.mark.parametrize("state", [None, "future-state", "unknown", "scheduled", "running"])
def test_pending_or_unknown_restart_defers_retirement(installation, state):
    root, launcher = installation
    old = candidate(root, "old")
    current = candidate(root, "current")
    launcher.symlink_to(current)
    path = upgrade.runtime_mod.get_restart_status_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"state": state}))
    assert collect(launcher) == []
    assert old.exists()
    path.write_text(json.dumps({"state": "succeeded"}))
    collect(launcher)
    assert not old.exists()
    assert current.exists()


def test_another_installer_protects_its_source_even_before_candidate_is_complete(
    installation, monkeypatch,
):
    root, launcher = installation
    source = candidate(root, "source")
    staging = root / "incomplete-stage"
    staging.mkdir()
    monkeypatch.setattr(retention, "_installer_is_live", lambda path: path == staging)
    selected = activate(root, launcher, "selected")
    assert source.exists()
    assert staging.exists()
    monkeypatch.setattr(retention, "_installer_is_live", lambda _: False)
    collect(launcher)
    assert not source.exists()
    assert selected.exists()
    assert staging.exists()  # Unknown/incomplete directories are not adopted.


def test_cleanup_failure_cannot_invalidate_successful_activation(installation, monkeypatch):
    root, launcher = installation
    old = candidate(root, "old")
    (root / "old" / "uv" / "tools" / "avibe-os" / "lib").mkdir()
    monkeypatch.setattr(
        retention.shutil, "rmtree",
        lambda _: (_ for _ in ()).throw(PermissionError("test-owned deletion failure")),
    )
    selected = activate(root, launcher, "selected")
    assert old.exists()
    assert launcher.resolve() == selected.resolve()
    assert selected.exists()


def test_generation_symlinks_and_external_uv_data_are_never_collected(installation, tmp_path):
    root, launcher = installation
    external = candidate(tmp_path / "external", "unrelated")
    root.mkdir(parents=True)
    alias = root / "directory-alias"
    alias.symlink_to(external.parent.parent, target_is_directory=True)
    selected = activate(root, launcher, "selected")
    assert alias.is_symlink()
    assert external.exists()
    assert selected.exists()


def test_failed_candidate_is_discarded_but_selected_install_is_unchanged(
    installation, monkeypatch,
):
    from vibe import cli

    root, launcher = installation
    selected = activate(root, launcher, "selected")
    failed = candidate(root, "failed")
    monkeypatch.setattr(upgrade, "verify_upgrade_candidate", lambda _: upgrade.IntegrityResult(False))
    assert cli._dispatch_installer_activation([
        "--launcher", str(launcher), "--candidate", str(failed),
        "--source-generation", str(selected.parent.parent),
    ]) == 1
    assert launcher.resolve() == selected.resolve()
    assert selected.exists()
    assert not failed.parent.parent.exists()


@pytest.mark.parametrize("surface", ["manual", "automatic"])
def test_repeated_real_upgrade_callers_retire_history(installation, monkeypatch, surface):
    from vibe import api, cli, restart_supervisor

    root, launcher = installation
    caller = cli if surface == "manual" else api
    plan_owner = upgrade if surface == "manual" else api
    restart_owner = restart_supervisor if surface == "manual" else api
    monkeypatch.setattr(caller, "_runtime_process_was_running", lambda: surface == "automatic")
    monkeypatch.setattr(restart_owner, "schedule_restart", lambda **kwargs: {"job_id": "test"})
    monkeypatch.setattr(cli, "cache_running_vibe_path", lambda: str(launcher))
    monkeypatch.setattr(api, "get_running_vibe_path", lambda: str(launcher))
    version = {"error": None, "has_update": True, "latest": "99"}
    monkeypatch.setattr(cli, "get_latest_version", lambda: version)
    monkeypatch.setattr(api, "get_version_info", lambda: version)
    # The Runtime installs exactly the offer it shows; this test drives the installer, not that lookup.
    monkeypatch.setattr("vibe.__version__", "1.0", raising=False)
    monkeypatch.setattr(api, "exact_release_spec", lambda _version: "avibe-os")
    monkeypatch.setattr(cli, "_prepare_show_runtime_after_install", lambda *_: None)
    for index in range(5):
        exported = candidate(root, f"{index:032x}")
        activation = upgrade.AtomicActivation(launcher, exported, upgrade._launcher_generation(launcher, root))
        plan = upgrade.UpgradePlan(command=["test-uv"], env={}, method="uv", activation=activation)
        monkeypatch.setattr(plan_owner, "build_upgrade_plan", lambda **kwargs: plan)
        monkeypatch.setattr(caller.subprocess, "run", lambda cmd, **kwargs: subprocess.CompletedProcess(cmd, 0, "", ""))
        result = cli.cmd_upgrade() if surface == "manual" else api.do_upgrade(auto_restart=True)
        assert result == 0 if surface == "manual" else result["ok"]
        assert {path.name for path in root.iterdir()} == {f"{index:032x}"}
        assert exported.exists()


@pytest.mark.parametrize("record", ["service-pid", "ui-pid", "status", "lock-holder"])
def test_real_official_child_is_kept_until_exit(installation, monkeypatch, tmp_path, record):
    root, launcher = installation
    exported = candidate(root, "official")
    python = exported.parent.parent / "uv" / "tools" / "avibe-os" / "bin" / "python"
    python.symlink_to(sys.executable)
    process = subprocess.Popen(
        [str(python), "-c", "import sys; print('ready', flush=True); sys.stdin.readline()"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        cwd=tmp_path, text=True,
    )
    monkeypatch.setattr(retention, "_runtime_paths", OFFICIAL_PATHS)
    monkeypatch.setattr(runtime, "service_instance_lock_available", lambda **kwargs: (True, None))
    try:
        assert process.stdout.readline().strip() == "ready"
        paths.get_runtime_dir().mkdir(parents=True, exist_ok=True)
        if record == "status":
            paths.get_runtime_status_path().write_text(json.dumps({"service_pid": process.pid}))
        elif record == "lock-holder":
            monkeypatch.setattr(runtime, "service_instance_lock_available", lambda **kwargs: (False, process.pid))
        else:
            path = paths.get_runtime_pid_path() if record == "service-pid" else paths.get_runtime_ui_pid_path()
            path.write_text(str(process.pid))
        assert python in OFFICIAL_PATHS()
        current = activate(root, launcher, "selected")
        assert exported.exists()
        assert current.exists()
    finally:
        process.communicate("\n", timeout=10)
    monkeypatch.setattr(runtime, "service_instance_lock_available", lambda **kwargs: (True, None))
    collect(launcher)
    assert not exported.parent.parent.exists()
    assert current.exists()


@pytest.mark.parametrize("boundary", ["cmdline", "exe", "lock-owner", "status", "pid"])
def test_unreadable_official_reference_defers_without_invalidating_activation(
    installation, monkeypatch, boundary,
):
    root, launcher = installation
    old = candidate(root, "official")
    monkeypatch.setattr(retention, "_runtime_paths", OFFICIAL_PATHS)
    monkeypatch.setattr(runtime, "service_instance_lock_available", lambda **kwargs: (True, None))
    paths.get_runtime_dir().mkdir(parents=True, exist_ok=True)
    if boundary == "lock-owner":
        monkeypatch.setattr(runtime, "service_instance_lock_available", lambda **kwargs: (False, None))
    elif boundary == "status":
        paths.get_runtime_status_path().write_text("{")
    elif boundary == "pid":
        paths.get_runtime_pid_path().write_text("unknown")
    else:
        paths.get_runtime_pid_path().write_text("123")

        def denied():
            raise psutil.AccessDenied(123)

        process = SimpleNamespace(
            status=lambda: psutil.STATUS_RUNNING, cmdline=lambda: [str(old)],
            exe=lambda: str(old),
        )
        setattr(process, boundary, denied)
        monkeypatch.setattr(retention.psutil, "Process", lambda _: process)
    current = activate(root, launcher, "selected")
    assert old.exists()
    assert launcher.resolve() == current.resolve()


def test_windows_official_base_python_child_keeps_redirector_generation(installation, monkeypatch):
    root, launcher = installation
    old = candidate(root, "official-ui")
    monkeypatch.setattr(retention, "_runtime_paths", OFFICIAL_PATHS)
    monkeypatch.setattr(runtime, "service_instance_lock_available", lambda **kwargs: (True, None))
    monkeypatch.setattr(retention, "sys", SimpleNamespace(platform="win32", argv=[]))
    paths.get_runtime_dir().mkdir(parents=True, exist_ok=True)
    paths.get_runtime_ui_pid_path().write_text("123")
    monkeypatch.setattr(retention.psutil, "Process", lambda _: SimpleNamespace(
        status=lambda: psutil.STATUS_RUNNING,
        cmdline=lambda: [sys.executable, "-c", "from vibe.ui_server import run; run()"],
        exe=lambda: sys.executable,
        parent=lambda: SimpleNamespace(exe=lambda: str(old.with_name("python.exe"))),
    ))
    current = activate(root, launcher, "selected")
    assert old.exists()
    assert current.exists()


@pytest.mark.parametrize("parent_state", ["missing", "exited", "denied"])
@pytest.mark.parametrize("child_state", ["live", "exited", "in-root", "zombie"])
def test_windows_redirector_loss_is_not_the_official_child_exiting(
    installation, monkeypatch, parent_state, child_state,
):
    root, launcher = installation
    old = candidate(root, "official-ui")
    monkeypatch.setattr(retention, "_runtime_paths", OFFICIAL_PATHS)
    monkeypatch.setattr(runtime, "service_instance_lock_available", lambda **kwargs: (True, None))
    monkeypatch.setattr(retention, "sys", SimpleNamespace(platform="win32", argv=[]))
    paths.get_runtime_dir().mkdir(parents=True, exist_ok=True)
    paths.get_runtime_ui_pid_path().write_text("123")
    inspections = []

    def parent():
        inspections.append("parent")
        if parent_state == "missing":
            return None

        def executable():
            if parent_state == "denied":
                raise psutil.AccessDenied(122)
            raise psutil.NoSuchProcess(122)

        return SimpleNamespace(exe=executable)

    child = SimpleNamespace(
        status=lambda: psutil.STATUS_ZOMBIE if child_state == "zombie" else psutil.STATUS_RUNNING,
        cmdline=lambda: [
            str(old.with_name("python.exe")) if child_state == "in-root" else sys.executable,
            "-c", "from vibe.ui_server import run; run()",
        ],
        exe=lambda: sys.executable,
        parent=parent,
        is_running=lambda: child_state != "exited",
    )
    real = psutil.Process
    def lookup(pid=None):
        if pid != 123:
            return real(pid)
        if child_state == "exited" and inspections:
            raise psutil.NoSuchProcess(pid)
        return child

    monkeypatch.setattr(retention.psutil, "Process", lookup)
    current = activate(root, launcher, "selected")
    must_keep = child_state in {"live", "in-root"} or (
        child_state == "exited" and parent_state == "denied"
    )
    assert old.exists() is must_keep
    assert current.exists()
    if child_state in {"in-root", "zombie"}:
        assert not inspections


@pytest.mark.parametrize("interruption", ["write-failure", "interrupted-write", "rename-failure"])
def test_shell_marker_publication_failure_cannot_poison_future_collection(
    installation, monkeypatch, interruption,
):
    root, launcher = installation
    old = candidate(root, "old")
    launcher.symlink_to(old)
    source = (Path(__file__).resolve().parents[1] / "install.sh").read_text()
    source = source.rsplit('\nmain "$@"', 1)[0]
    hooks = {
        "write-failure": r"""
printf() {
    if [ "$1" = '%s\n' ] && [ "${2:-}" = "$$" ]; then return 1; fi
    builtin printf "$@"
}
""",
        "interrupted-write": r"""
printf() {
    if [ "$1" = '%s\n' ] && [ "${2:-}" = "$$" ]; then exit 91; fi
    builtin printf "$@"
}
""",
        "rename-failure": r"""
mv() {
    case "${*: -1}" in */.avibe-installing) return 1 ;; esac
    command mv "$@"
}
""",
    }
    # A publication failure must precede source snapshot and package installation.
    script = source + hooks[interruption] + r"""
VIBE_TOOL_BIN_DIR="$VIBE_TEST_STABLE_BIN"
launcher_destination_is_available() { return 0; }
resolve_binary_path() { echo snapshot >> "$VIBE_TEST_ADMISSION_TRACE"; exit 92; }
uv() { echo uv >> "$VIBE_TEST_ADMISSION_TRACE"; return 93; }
if uv_tool_install avibe-os; then exit 94; else exit 95; fi
"""
    trace = root.parent / "admission-trace"
    result = subprocess.run(
        ["bash", "-c", script],
        env={
            **os.environ, "HOME": str(root.parent.parent),
            "AVIBE_HOME": str(root.parent.parent),
            "VIBE_TEST_STABLE_BIN": str(launcher.parent),
            "VIBE_TEST_ADMISSION_TRACE": str(trace),
        },
        cwd=root.parent.parent, text=True, capture_output=True, timeout=15,
    )
    assert result.returncode in {91, 95}
    assert not trace.exists()
    staged = [generation for generation in root.iterdir() if generation.name != "old"]
    assert all(not (generation / retention.INSTALLER_PID).exists() for generation in staged)
    if interruption != "interrupted-write":
        assert not staged
    monkeypatch.setattr(retention, "_installer_is_live", INSTALLER_IS_LIVE)
    for index in range(3):
        current = activate(root, launcher, f"selected-{index}")
    assert not old.exists()
    assert current.exists()
    assert {generation.name for generation in root.iterdir()} == {
        "selected-2", *(generation.name for generation in staged),
    }


@pytest.mark.parametrize("contents", ["", "not-a-pid"])
def test_corrupt_published_guid_marker_is_not_guessed_dead(
    installation, monkeypatch, contents,
):
    root, launcher = installation
    old = candidate(root, "old")
    stage = root / "0123456789abcdef0123456789abcdef"
    stage.mkdir()
    (stage / retention.INSTALLER_PID).write_text(contents)
    monkeypatch.setattr(retention, "_installer_is_live", INSTALLER_IS_LIVE)
    current = activate(root, launcher, "selected")
    assert old.exists()
    assert current.exists()
    assert launcher.resolve() == current.resolve()
    assert (stage / retention.INSTALLER_PID).read_text() == contents


@pytest.mark.parametrize("legacy", [False, True])
def test_live_installer_pid_pins_handoff_without_process_table_scan(
    installation, monkeypatch, legacy,
):
    root, launcher = installation
    created = int(psutil.Process(os.getpid()).create_time())
    old = candidate(root, f"{created}-{os.getpid()}-17" if legacy else "staging")
    if not legacy:
        retention.mark_install_generation(old, os.getpid())
    monkeypatch.setattr(retention, "_installer_is_live", INSTALLER_IS_LIVE)
    current = activate(root, launcher, "selected")
    assert old.exists()
    assert current.exists()


@pytest.mark.parametrize("condition", ["dead", "reused", "zombie"])
def test_old_marker_does_not_permanently_pin_retired_generation(installation, monkeypatch, condition):
    root, launcher = installation
    old = candidate(root, "old")
    retention.mark_install_generation(old, 123)
    marker = old.parent.parent / retention.INSTALLER_PID
    monkeypatch.setattr(retention, "_installer_is_live", INSTALLER_IS_LIVE)

    real = psutil.Process

    def process(pid=None):
        if pid != 123:
            return real(pid)
        if condition == "dead":
            raise psutil.NoSuchProcess(123)
        return SimpleNamespace(
            status=lambda: psutil.STATUS_ZOMBIE if condition == "zombie" else psutil.STATUS_RUNNING,
            create_time=lambda: marker.stat().st_mtime + 10,
        )

    monkeypatch.setattr(retention.psutil, "Process", process)
    current = activate(root, launcher, "selected")
    assert not old.parent.parent.exists()
    assert current.exists()


@pytest.mark.parametrize("shape", [
    "malformed-receipt", "wrong-package", "outside-export", "nested-alias",
    "extra-tool", "user-data", "missing-receipt",
])
def test_unknown_installation_shapes_are_retained(installation, tmp_path, shape):
    root, launcher = installation
    old = candidate(root, "unknown")
    generation = old.parent.parent
    environment = generation / "uv" / "tools" / "avibe-os"
    receipt = environment / "uv-receipt.toml"
    if shape == "malformed-receipt":
        receipt.write_text("not a receipt")
    elif shape == "wrong-package":
        receipt.write_text(receipt.read_text().replace("avibe-os", "other-tool"))
    elif shape == "outside-export":
        receipt.write_text(receipt.read_text().replace(json.dumps(str(old)), json.dumps(str(tmp_path / "vibe"))))
    elif shape == "nested-alias":
        moved = tmp_path / "external-environment"
        environment.rename(moved)
        environment.symlink_to(moved, target_is_directory=True)
    elif shape == "extra-tool":
        (environment.parent / "other-tool").mkdir()
    elif shape == "user-data":
        (generation / "user-data").write_text("not ours")
    else:
        receipt.unlink()
    current = activate(root, launcher, "selected")
    assert generation.exists()
    assert current.exists()


@pytest.mark.parametrize("layout,extra", [
    ("uv/tools", "tools/userdata/keep.txt"),
    ("tools", "uv/other/keep.txt"),
    ("tools", "uv/tools/other-pkg/keep.txt"),
    ("uv/tools", "bin/keep.txt"),
])
def test_mixed_layout_or_unexported_bin_data_is_not_an_installation(installation, layout, extra):
    root, launcher = installation
    old = candidate(root, "mixed", layout=layout)
    sentinel = old.parent.parent / extra
    sentinel.parent.mkdir(parents=True, exist_ok=True)
    sentinel.write_text("not installation data")
    current = activate(root, launcher, "selected")
    assert sentinel.read_text() == "not installation data"
    assert old.exists()
    assert current.exists()


@pytest.mark.parametrize("alias_target", ["outside", "inside"])
@pytest.mark.parametrize("explicit", [False, True])
def test_alias_invocation_cannot_retire_the_path_selected_command(
    installation, monkeypatch, tmp_path, alias_target, explicit,
):
    root, launcher = installation
    selected = activate(root, launcher, "selected")
    alias = tmp_path / "secondary" / "vibe"
    alias.parent.mkdir()
    if alias_target == "outside":
        target = tmp_path / "canonical-uv" / "vibe"
        target.parent.mkdir()
        target.write_text("#!/bin/sh\nexit 0\n")
        target.chmod(0o755)
    else:
        target = candidate(root, "other")
    alias.symlink_to(target)
    monkeypatch.setattr(upgrade, "get_running_vibe_path", lambda: str(alias))
    retention.collect_install_generations(alias if explicit else None)
    assert selected.exists()
    assert launcher.resolve() == selected.resolve()
    assert subprocess.run([str(launcher)], check=False).returncode == 0


@pytest.mark.parametrize("invoked", ["installer", "uv"])
def test_root_launchers_move_together_through_either_activation(installation, monkeypatch, tmp_path, invoked):
    """#2081: a root host has the installer's PATH launcher and uv's ~/.local/bin one."""
    root, installer_launcher = installation
    uv_launcher = tmp_path / "root-home" / ".local" / "bin" / "vibe"
    foreign = tmp_path / "foreign-bin" / "vibe"
    foreign_target = tmp_path / "foreign-target"
    uv_launcher.parent.mkdir(parents=True)
    foreign.parent.mkdir()
    foreign_target.write_text("#!/bin/sh\nexit 0\n")
    foreign_target.chmod(0o755)
    foreign.symlink_to(foreign_target)
    # The root shell's PATH does not include ~/.local/bin; only its fixed
    # installer location makes it discoverable.
    monkeypatch.setattr(upgrade, "INSTALLER_LAUNCHER_DIRS", (str(uv_launcher.parent), str(foreign.parent)))
    old = activate(root, installer_launcher, "old")
    uv_launcher.symlink_to(old)

    current = activate(root, installer_launcher if invoked == "installer" else uv_launcher, "current")

    assert installer_launcher.resolve() == current.resolve()
    assert uv_launcher.resolve() == current.resolve()
    assert {path.name for path in root.iterdir()} == {"current"}
    assert os.readlink(foreign) == str(foreign_target)


def test_alias_peer_that_reaches_primary_generation_is_not_reported_as_failed(
    installation, monkeypatch, tmp_path,
):
    root, launcher = installation
    peer = tmp_path / "alias-home" / ".local" / "bin" / "vibe"
    peer.parent.mkdir(parents=True)
    monkeypatch.setattr(upgrade, "INSTALLER_LAUNCHER_DIRS", (str(peer.parent),))
    old = activate(root, launcher, "old")
    peer.symlink_to(old)
    current = candidate(root, "current")

    def race_to_alias(_peer_launcher, _selected, _target):
        peer.unlink()
        peer.symlink_to(current)
        return False

    monkeypatch.setattr(upgrade, "move_managed_launcher_locked", race_to_alias)
    outcome = upgrade.activate_installer_candidate(upgrade.AtomicActivation(
        launcher, current, upgrade._launcher_generation(launcher, root),
    ))

    assert launcher.resolve() == current.resolve()
    assert peer.resolve() == current.resolve()
    assert outcome.peer_failures == ()


def test_a_launcher_that_cannot_move_keeps_its_generation(installation, monkeypatch, tmp_path):
    root, launcher = installation
    peer = tmp_path / "root home 空格" / ".local" / "bin" / "vibe"
    peer.parent.mkdir(parents=True)
    monkeypatch.setattr(upgrade, "INSTALLER_LAUNCHER_DIRS", (str(peer.parent),))
    old = activate(root, launcher, "old")
    peer.symlink_to(old)

    def read_only(path, target):
        raise PermissionError(f"{path} is read-only")

    monkeypatch.setattr(upgrade, "_activate_launcher_target_locked", read_only)
    current = candidate(root, "current")
    outcome = upgrade.activate_installer_candidate(upgrade.AtomicActivation(
        launcher, current, upgrade._launcher_generation(launcher, root),
    ))

    assert launcher.resolve() == current.resolve()
    assert peer.resolve() == old.resolve()
    assert {path.name for path in root.iterdir()} == {"old", "current"}
    assert subprocess.run([str(peer)], check=False).returncode == 0
    assert outcome.activated_launcher == launcher.absolute()
    assert [(failure.launcher, failure.reason) for failure in outcome.peer_failures] == [
        (peer.absolute(), f"{peer} is read-only"),
    ]
    assert [failure.reason_code for failure in outcome.peer_failures] == ["permission_denied"]
    for language, expected in (
        ("en", "Update activated the new version"),
        ("zh", "更新已激活新版本"),
    ):
        notice = upgrade.format_activation_failures(outcome, language)
        assert notice is not None
        assert expected in notice
        assert str(peer) in notice
        assert "is read-only" in notice
        assert "doctor repair stable-launchers" in notice
        if language == "en":
            assert "Correct its permissions or ownership first" in notice
            assert "then run `" in notice
            assert "then Run `" not in notice
        else:
            assert "先修正其权限或所有者" in notice


def test_a_peer_replaced_after_discovery_is_left_alone(installation, monkeypatch, tmp_path):
    """The upgrade lock serializes Avibe, not uv, another installer or an administrator."""
    root, launcher = installation
    peer = tmp_path / "root-home" / ".local" / "bin" / "vibe"
    foreign_target = tmp_path / "foreign-target"
    peer.parent.mkdir(parents=True)
    foreign_target.write_text("#!/bin/sh\nexit 0\n")
    foreign_target.chmod(0o755)
    monkeypatch.setattr(upgrade, "INSTALLER_LAUNCHER_DIRS", (str(peer.parent),))
    old = activate(root, launcher, "old")
    peer.symlink_to(old)
    discover = upgrade.managed_stable_launchers
    replaced = []

    def replaced_after_discovery(*launchers):
        found = discover(*launchers)
        if not replaced:
            peer.unlink()
            peer.symlink_to(foreign_target)
            replaced.append(peer)
        return found

    monkeypatch.setattr(upgrade, "managed_stable_launchers", replaced_after_discovery)
    current = candidate(root, "current")
    outcome = upgrade.activate_installer_candidate(upgrade.AtomicActivation(
        launcher, current, upgrade._launcher_generation(launcher, root),
    ))

    assert launcher.resolve() == current.resolve()
    assert os.readlink(peer) == str(foreign_target)
    assert [(failure.launcher, failure.reason) for failure in outcome.peer_failures] == [
        (peer.absolute(), "the launcher changed after discovery"),
    ]
    assert [failure.reason_code for failure in outcome.peer_failures] == ["launcher_changed_after_discovery"]
    notice_en = upgrade.format_activation_failures(outcome, "en")
    notice_zh = upgrade.format_activation_failures(outcome, "zh")
    assert notice_en is not None
    assert notice_zh is not None
    assert "the launcher changed after discovery" not in notice_zh
    assert "so it was left untouched" in notice_en
    assert "Inspect that launcher and confirm its intended target or installation" in notice_en
    assert "other remaining managed stable launchers" in notice_en
    assert "发现后发生了变化" in notice_zh
    assert "因此该启动器保持原样" in notice_zh
    assert "请检查该启动器并确认其目标或安装状态" in notice_zh
    assert "其他仍受管理的稳定启动器" in notice_zh
    assert "doctor repair stable-launchers" in notice_en
    assert "doctor repair stable-launchers" in notice_zh


def test_partial_removal_retains_uv_evidence_and_next_pass_finishes(installation, monkeypatch):
    root, launcher = installation
    old = candidate(root, "old")
    environment = old.parent.parent / "uv" / "tools" / "avibe-os"
    library = environment / "lib"
    library.mkdir()
    (library / "locked.pyd").write_text("loaded")
    original = retention.shutil.rmtree

    def fail_midway(path):
        if path == library:
            raise PermissionError("loaded library")
        original(path)

    monkeypatch.setattr(retention.shutil, "rmtree", fail_midway)
    current = activate(root, launcher, "selected")
    assert (environment / "uv-receipt.toml").is_file()
    assert (environment / "pyvenv.cfg").is_file()
    assert current.exists()
    monkeypatch.setattr(retention.shutil, "rmtree", original)
    collect(launcher)
    assert not environment.exists()
    assert {path.name for path in root.iterdir()} == {"selected"}


def test_unknown_plain_launcher_defers_but_missing_copy_marker_recovers(installation):
    root, launcher = installation
    old = candidate(root, "old")
    launcher.write_text("unknown wrapper")
    collect(launcher)
    assert old.exists()
    selected = candidate(root, "selected")
    shutil.copy2(selected, launcher)
    collect(launcher)
    assert not old.exists()
    assert selected.exists()
    assert launcher.read_bytes() == selected.read_bytes()


def test_hardlink_alias_first_still_protects_real_selected_generation(installation):
    root, launcher = installation
    old = candidate(root, "retire")
    alias = root / "aaa-alias"
    alias.symlink_to(root / "selected", target_is_directory=True)
    selected = candidate(root, "selected")
    os.link(selected.resolve(), launcher)
    assert upgrade._launcher_generation(launcher, root) == root / "selected"
    collect(launcher)
    assert not old.exists()
    assert selected.exists()
    assert alias.is_symlink()


def test_staging_marker_failure_after_publication_is_nonfatal(installation, monkeypatch):
    root, launcher = installation
    exported = candidate(root, "selected")
    retention.mark_install_generation(exported, os.getpid())
    original = Path.unlink

    def denied(path, *args, **kwargs):
        if path.name == retention.INSTALLER_PID:
            raise PermissionError("readonly marker")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", denied)
    upgrade.activate_installer_candidate(upgrade.AtomicActivation(launcher, exported))
    assert launcher.resolve() == exported.resolve()
    assert exported.exists()


def test_installer_diagnostics_restore_logging_without_a_traceback(
    installation, monkeypatch, capsys, caplog,
):
    from vibe import cli

    root, launcher = installation
    exported = candidate(root, "selected")
    handlers = list(retention.logger.handlers)
    level = retention.logger.level

    def denied():
        raise PermissionError("official PID visibility denied")

    monkeypatch.setattr(retention, "_runtime_paths", denied)
    result = cli._dispatch_installer_activation([
        "--launcher", str(launcher), "--candidate", str(exported),
    ])
    diagnostic = capsys.readouterr().err
    assert result == 0
    assert exported.exists()
    assert launcher.resolve() == exported.resolve()
    assert "official PID visibility denied" in diagnostic
    assert "Traceback" not in diagnostic
    assert any(record.exc_info for record in caplog.records)
    assert retention.logger.handlers == handlers
    assert retention.logger.level == level


def test_installer_postcommit_notice_failure_keeps_committed_generation(
    installation, monkeypatch,
):
    from vibe import cli

    root, launcher = installation
    exported = candidate(root, "selected")
    monkeypatch.setattr(
        vibe.upgrade,
        "format_activation_failures",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(BrokenPipeError("closed pipe")),
    )

    result = cli._dispatch_installer_activation([
        "--launcher", str(launcher), "--candidate", str(exported),
    ])

    assert result == 0
    assert launcher.resolve() == exported.resolve()
    assert exported.exists()
    assert (root / "selected").exists()


def test_installer_postcommit_owner_failure_keeps_committed_generation(
    installation, monkeypatch,
):
    from vibe import cli

    root, launcher = installation
    exported = candidate(root, "selected")
    activate = vibe.upgrade.activate_installer_candidate

    def activate_then_fail(activation):
        activate(activation)
        raise RuntimeError("retention reporting failed")

    monkeypatch.setattr(vibe.upgrade, "activate_installer_candidate", activate_then_fail)

    result = cli._dispatch_installer_activation([
        "--launcher", str(launcher), "--candidate", str(exported),
    ])

    assert result == 0
    assert launcher.resolve() == exported.resolve()
    assert exported.exists()
    assert (root / "selected").exists()


def test_cli_postcommit_notice_failure_keeps_committed_generation(
    installation, monkeypatch, capsys,
):
    from vibe import cli

    root, launcher = installation
    exported = candidate(root, "selected")
    plan = upgrade.UpgradePlan(
        command=["uv-fixture"],
        env=None,
        method="uv",
        activation=upgrade.AtomicActivation(launcher, exported),
    )
    monkeypatch.setattr(
        cli,
        "get_latest_version",
        lambda: {"error": None, "has_update": True, "latest": "99"},
    )
    monkeypatch.setattr(cli, "cache_running_vibe_path", lambda: str(launcher))
    monkeypatch.setattr(vibe.upgrade, "build_upgrade_plan", lambda **_kwargs: plan)
    monkeypatch.setattr(cli, "_runtime_process_was_running", lambda: False)
    monkeypatch.setattr(
        vibe.upgrade,
        "execute_upgrade_plan",
        lambda *_args, **_kwargs: subprocess.CompletedProcess(plan.command, 0, "", ""),
    )
    monkeypatch.setattr(cli, "_prepare_show_runtime_after_install", lambda *_args: None)
    monkeypatch.setattr(
        vibe.upgrade,
        "format_activation_failures",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("notice failed")),
    )

    result = cli.cmd_upgrade()

    assert result == 0
    assert "Stable launcher activation notice unavailable: notice failed" in capsys.readouterr().out
    assert launcher.resolve() == exported.resolve()
    assert exported.exists()
    assert (root / "selected").exists()


def test_cli_postcommit_owner_failure_keeps_committed_generation(
    installation, monkeypatch, capsys,
):
    from vibe import cli

    root, launcher = installation
    exported = candidate(root, "selected")
    plan = upgrade.UpgradePlan(
        command=["uv-fixture"],
        env=None,
        method="uv",
        activation=upgrade.AtomicActivation(launcher, exported),
    )
    monkeypatch.setattr(
        cli,
        "get_latest_version",
        lambda: {"error": None, "has_update": True, "latest": "99"},
    )
    monkeypatch.setattr(cli, "cache_running_vibe_path", lambda: str(launcher))
    monkeypatch.setattr(vibe.upgrade, "build_upgrade_plan", lambda **_kwargs: plan)
    monkeypatch.setattr(cli, "_runtime_process_was_running", lambda: False)
    monkeypatch.setattr(
        vibe.upgrade,
        "execute_upgrade_plan",
        lambda *_args, **_kwargs: subprocess.CompletedProcess(plan.command, 0, "", ""),
    )
    monkeypatch.setattr(cli, "_prepare_show_runtime_after_install", lambda *_args: None)
    activate = vibe.upgrade.activate_upgrade_candidate

    def activate_then_fail(activation):
        activate(activation)
        raise RuntimeError("retention reporting failed")

    monkeypatch.setattr(vibe.upgrade, "activate_upgrade_candidate", activate_then_fail)

    result = cli.cmd_upgrade()

    assert result == 0
    assert "post-activation cleanup reported" in capsys.readouterr().out
    assert launcher.resolve() == exported.resolve()
    assert exported.exists()
    assert (root / "selected").exists()


def test_api_postcommit_notice_failure_keeps_committed_generation(
    installation, monkeypatch,
):
    from vibe import api

    root, launcher = installation
    exported = candidate(root, "selected")
    plan = upgrade.UpgradePlan(
        command=["uv-fixture"],
        env=None,
        method="uv",
        activation=upgrade.AtomicActivation(launcher, exported),
    )
    monkeypatch.setattr(api, "get_version_info", lambda: {"latest": "99", "has_update": True})
    monkeypatch.setattr(api, "exact_release_spec", lambda _version: "avibe-os")
    monkeypatch.setattr(api, "get_running_vibe_path", lambda: str(launcher))
    monkeypatch.setattr(api, "build_upgrade_plan", lambda **_kwargs: plan)
    monkeypatch.setattr(api, "_runtime_process_was_running", lambda: True)
    restart_calls = []
    monkeypatch.setattr(api, "schedule_restart", lambda **kwargs: restart_calls.append(kwargs) or {"job_id": "restart"})
    monkeypatch.setattr(
        api,
        "execute_upgrade_plan",
        lambda *_args, **_kwargs: subprocess.CompletedProcess(plan.command, 0, "", ""),
    )
    monkeypatch.setattr(api, "_prepare_show_runtime_after_upgrade", lambda *_args: None)
    monkeypatch.setattr(
        api,
        "format_activation_failures",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("notice failed")),
    )

    result = api.do_upgrade(auto_restart=True)

    assert result["ok"] is True
    assert result["message"] == "Upgrade successful. Restarting..."
    assert result["activation_notice"] is None
    assert result["output"] == "Stable launcher activation notice unavailable: notice failed"
    assert result["restarting"] is True
    assert restart_calls
    assert launcher.resolve() == exported.resolve()
    assert exported.exists()
    assert (root / "selected").exists()


def test_api_postcommit_owner_failure_keeps_committed_generation(
    installation, monkeypatch,
):
    from vibe import api

    root, launcher = installation
    exported = candidate(root, "selected")
    plan = upgrade.UpgradePlan(
        command=["uv-fixture"],
        env=None,
        method="uv",
        activation=upgrade.AtomicActivation(launcher, exported),
    )
    monkeypatch.setattr(api, "get_version_info", lambda: {"latest": "99", "has_update": True})
    monkeypatch.setattr(api, "exact_release_spec", lambda _version: "avibe-os")
    monkeypatch.setattr(api, "get_running_vibe_path", lambda: str(launcher))
    monkeypatch.setattr(api, "build_upgrade_plan", lambda **_kwargs: plan)
    monkeypatch.setattr(api, "_runtime_process_was_running", lambda: False)
    monkeypatch.setattr(
        api,
        "execute_upgrade_plan",
        lambda *_args, **_kwargs: subprocess.CompletedProcess(plan.command, 0, "", ""),
    )
    monkeypatch.setattr(api, "_prepare_show_runtime_after_upgrade", lambda *_args: None)
    activate = api.activate_upgrade_candidate

    def activate_then_fail(activation):
        activate(activation)
        raise RuntimeError("retention reporting failed")

    monkeypatch.setattr(api, "activate_upgrade_candidate", activate_then_fail)

    result = api.do_upgrade(auto_restart=False)

    assert result["ok"] is True
    assert result["message"] == "Upgrade successful. Please restart vibe."
    assert result["output"] == "Upgrade activation cleanup reported: retention reporting failed"
    assert result["restarting"] is False
    assert launcher.resolve() == exported.resolve()
    assert exported.exists()
    assert (root / "selected").exists()


@pytest.mark.parametrize("failure", ["metadata", "format"])
def test_deferred_parent_posthandoff_diagnostic_failure_keeps_generation(
    installation, monkeypatch, failure,
):
    from vibe import api

    root, launcher = installation
    exported = candidate(root, "deferred")
    plan = upgrade.UpgradePlan(
        command=["uv-fixture"],
        env=None,
        method="uv",
        activation=upgrade.AtomicActivation(launcher, exported),
    )

    class WindowsOsProxy:
        name = "nt"

        def __getattr__(self, name):
            return getattr(os, name)

    monkeypatch.setattr(api, "os", WindowsOsProxy())
    monkeypatch.setattr(api, "build_upgrade_plan", lambda **_kwargs: plan)
    monkeypatch.setattr(api, "get_version_info", lambda: {"latest": "99", "has_update": True})
    monkeypatch.setattr(api, "exact_release_spec", lambda _version: "avibe-os")
    monkeypatch.setattr(api, "get_running_vibe_path", lambda: str(launcher))
    monkeypatch.setattr(api, "_runtime_process_was_running", lambda: False)
    monkeypatch.setattr(api, "activation_block_reason", lambda _activation: None)
    monkeypatch.setattr(api, "launcher_is_current_process", lambda _launcher: True)
    monkeypatch.setattr(api, "verify_upgrade_candidate", lambda _activation: upgrade.IntegrityResult(True))
    monkeypatch.setattr(
        api,
        "defer_upgrade_activation",
        lambda *_args, **_kwargs: SimpleNamespace(activation_log_path=root / "upgrade.log"),
    )
    if failure == "metadata":
        monkeypatch.setattr(
            api,
            "get_deferred_activation_log_path",
            lambda _process: (_ for _ in ()).throw(RuntimeError("log metadata failed")),
        )
    else:
        monkeypatch.setattr(
            api,
            "format_deferred_activation_log",
            lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("log formatting failed")),
        )
    monkeypatch.setattr(
        api,
        "execute_upgrade_plan",
        lambda *_args, **_kwargs: subprocess.CompletedProcess(plan.command, 0, "done", ""),
    )

    result = api.do_upgrade(auto_restart=False)

    assert result["ok"] is True
    assert result["message"] == "Upgrade successful. Activation will complete after this process exits."
    assert "log metadata failed" in result["output"] or "log formatting failed" in result["output"]
    assert result["activation_notice"] is None
    assert exported.exists()
    assert (root / "deferred").exists()


@pytest.mark.parametrize("state,owner,old_status,marker_job,deferred", [
    ("failed", "live", False, "active", False),
    ("error", "dead", False, "active", False),
    ("cancelled", "dead", False, "active", False),
    ("skipped", "dead", False, "active", False),
    (None, "dead", False, "active", False),
    ("running", "dead", True, "active", False),
    ("scheduled", "seed", True, "active", False),
    ("succeeded", "dead", True, "active", False),
    ("succeeded", "reused", True, "active", False),
    ("succeeded", "legacy", True, "active", False),
    ("succeeded", "live", False, "previous-job", False),
    ("succeeded", "live", True, "active", True),
    ("succeeded", "live", True, None, True),
    ("succeeded", "dead", False, "active", True),
    ("unknown", "dead", True, "active", True),
    ("future-state", "dead", True, "active", True),
    ("unreadable", "dead", True, "active", True),
])
def test_pending_followup_respects_restart_ownership(
    installation, monkeypatch, state, owner, old_status, marker_job, deferred,
):
    """A stale follow-up cannot veto normal activations indefinitely.

    Existence-only coverage missed failed, superseded and abandoned jobs.
    A matching supervisor still owns its successful tail until it consumes the
    follow-up; unknown evidence and the existing seed grace remain conservative.
    """
    from vibe import restart_supervisor

    root, launcher = installation
    old = candidate(root, "old")
    restart_supervisor.mark_pending_restart(
        trigger="web-ui-config-pending", restart_job_id=marker_job,
    )
    marker = paths.get_runtime_dir() / "pending_restart.json"
    marker_bytes = marker.read_bytes()
    status = runtime.get_restart_status_path()
    if state is not None:
        payload = {
            "job_id": "active", "state": state,
            "supervisor_pid": None if owner == "seed" else 123,
        }
        if owner not in {"legacy", "seed"}:
            payload["supervisor_start_token"] = "100.0"
        runtime.write_json(status, payload)
        if old_status:
            os.utime(status, (1, 1))
    monkeypatch.setattr(runtime, "pid_alive", lambda pid: owner not in {"dead", "seed"})
    monkeypatch.setattr(runtime, "process_start_token", lambda pid: "200.0" if owner == "reused" else "100.0")
    if state == "unreadable":
        original_read = Path.read_text

        def denied(path, *args, **kwargs):
            if path == status:
                raise PermissionError("restart status unavailable")
            return original_read(path, *args, **kwargs)

        monkeypatch.setattr(Path, "read_text", denied)

    for index in range(3):
        current = activate(root, launcher, f"selected-{index}")
    assert current.exists()
    assert launcher.resolve() == current.resolve()
    assert old.exists() is deferred
    expected = {"old", "selected-0", "selected-1", "selected-2"} if deferred else {"selected-2"}
    assert {path.name for path in root.iterdir()} == expected
    assert marker.read_bytes() == marker_bytes  # Only the supervisor consumes it.


def test_stage_is_marked_before_uv_and_failed_helper_transfer_stays_precommit(
    installation, monkeypatch, tmp_path,
):
    root, launcher = installation
    exported = candidate(root, "candidate")
    activation = upgrade.AtomicActivation(launcher, exported)
    plan = upgrade.UpgradePlan(["uv-fixture"], None, "uv", activation=activation)

    def run(command, **kwargs):
        assert (root / "candidate" / retention.INSTALLER_PID).read_text() == str(os.getpid())
        return subprocess.CompletedProcess(command, 0)

    upgrade.execute_upgrade_plan(plan, run=run)
    terminated = []
    monkeypatch.setattr(upgrade, "_candidate_python", lambda _: Path(sys.executable))
    monkeypatch.setattr(upgrade.runtime_mod, "process_create_time", lambda _: 1)
    monkeypatch.setattr(upgrade, "get_safe_cwd", lambda: str(tmp_path))
    monkeypatch.setattr(upgrade.subprocess, "Popen", lambda *args, **kwargs: SimpleNamespace(
        pid=123, terminate=lambda: terminated.append(123),
    ))
    monkeypatch.setattr(retention, "write_atomic", lambda *args: (_ for _ in ()).throw(PermissionError("readonly")))
    with pytest.raises(PermissionError, match="readonly"):
        upgrade.defer_upgrade_activation(activation, parent_pid=os.getpid())
    assert terminated == [123]
    assert not launcher.exists()
    assert exported.exists()


@pytest.mark.parametrize("ready", [True, False])
def test_runtime_start_collects_only_after_readiness(installation, monkeypatch, ready):
    root, launcher = installation
    old = candidate(root, "old")
    current = candidate(root, "current")
    launcher.symlink_to(current)
    monkeypatch.setattr(upgrade, "get_running_vibe_path", lambda: str(launcher))
    monkeypatch.setattr(runtime, "_resolve_service_pid", lambda **kwargs: 123)
    monkeypatch.setattr(runtime, "wait_for_service_ready", lambda *args, **kwargs: 123 if ready else None)
    monkeypatch.setattr(runtime, "_raise_service_started_but_never_ran",
                        lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("not ready")))
    if ready:
        assert runtime.start_service() == 123
        assert not old.parent.parent.exists()
    else:
        with pytest.raises(RuntimeError, match="not ready"):
            runtime.start_service()
        assert old.exists()
    assert current.exists()


@pytest.mark.parametrize("layout", ["tools", "uv/tools"])
@pytest.mark.parametrize("copy", [False, True])
def test_real_uv_installations_are_identified_and_retired(installation, tmp_path, monkeypatch, layout, copy):
    """Consume real uv receipts and launchers without network or production roots."""
    uv = shutil.which("uv")
    if uv is None:
        pytest.skip("uv is not installed")
    root, launcher = installation
    wheel = tmp_path / "avibe_os-0.0.0-py3-none-any.whl"
    info = "avibe_os-0.0.0.dist-info"
    files = {
        "vibe/__init__.py": "",
        "vibe/cli.py": "def main():\n    print('isolated current install')\n",
        f"{info}/METADATA": "Metadata-Version: 2.1\nName: avibe-os\nVersion: 0.0.0\n",
        f"{info}/WHEEL": "Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
        f"{info}/entry_points.txt": "[console_scripts]\nvibe = vibe.cli:main\n",
    }
    with zipfile.ZipFile(wheel, "w") as archive:
        for name, contents in files.items():
            archive.writestr(name, contents)
        archive.writestr(f"{info}/RECORD", "\n".join(f"{name},," for name in files) + f"\n{info}/RECORD,,\n")
    if copy:
        monkeypatch.setattr(upgrade, "_prepare_launcher_replacement", lambda path, target: shutil.copy2(target, path))
    for index in range(3):
        generation = root / f"{index:032x}"
        env = {
            "PATH": os.defpath,
            "HOME": str(tmp_path),
            "USERPROFILE": str(tmp_path),
            "AVIBE_HOME": str(root.parent.parent),
            "XDG_CONFIG_HOME": str(tmp_path / "config"),
            "XDG_DATA_HOME": str(tmp_path / "data"),
            "XDG_CACHE_HOME": str(tmp_path / "cache"),
            "UV_TOOL_DIR": str(generation / layout),
            "UV_TOOL_BIN_DIR": str(generation / "bin"),
            "UV_PYTHON_INSTALL_DIR": str(tmp_path / "pythons"),
            "UV_PYTHON_DOWNLOADS": "never",
        }
        if "SYSTEMROOT" in os.environ:
            env["SYSTEMROOT"] = os.environ["SYSTEMROOT"]
        result = subprocess.run(
            [uv, "--offline", "--no-config", "--no-cache", "tool", "install",
             "--no-index", "--python", sys.executable, str(wheel)],
            env=env, cwd=tmp_path, capture_output=True, text=True, timeout=60,
        )
        assert result.returncode == 0, result.stderr
        exported = generation / "bin" / ("vibe.exe" if os.name == "nt" else "vibe")
        assert retention._uv_installation(generation) is not None
        upgrade.activate_installer_candidate(upgrade.AtomicActivation(
            launcher, exported, upgrade._launcher_generation(launcher, root),
        ))
        assert {path.name for path in root.iterdir()} == {generation.name}
        result = subprocess.run([str(launcher)], env=env, capture_output=True, text=True, timeout=10)
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == "isolated current install"


class _WindowsOsProxy:
    name = "nt"

    def __getattr__(self, attr):
        return getattr(os, attr)


def test_windows_collection_skips_open_files_and_caps_retirements_at_two(
    installation, monkeypatch,
):
    root, launcher = installation
    old1 = candidate(root, "old-1")
    old2 = candidate(root, "old-2")
    old3 = candidate(root, "old-3")
    current = candidate(root, "current")
    launcher.symlink_to(current)

    me = os.getpid()

    class FakeProc:
        def __init__(self, pid):
            self.pid = pid

        def status(self):
            return psutil.STATUS_RUNNING

        def is_running(self):
            return True

        def parents(self):
            return []

        def exe(self):
            if self.pid in {0, 4}:
                raise psutil.AccessDenied(self.pid)
            if self.pid == 100:
                return r"C:\Windows\System32\svchost.exe"
            return r"C:\Python312\python.exe"

        def cwd(self):
            if self.pid in {0, 4, 100}:
                raise psutil.AccessDenied(self.pid)
            return str(root.parent)

        def cmdline(self):
            if self.pid in {0, 4, 100}:
                raise psutil.AccessDenied(self.pid)
            return [str(current), "status"]

        def open_files(self):
            raise AssertionError("open_files() must never be called on Windows")

    monkeypatch.setattr(retention, "os", _WindowsOsProxy())
    monkeypatch.setattr(retention, "_runtime_pids", lambda: set())
    monkeypatch.setattr(retention, "_connector_pids", lambda: set())
    monkeypatch.setattr(retention.psutil, "pids", lambda: [0, 4, 100, me])
    monkeypatch.setattr(retention.psutil, "Process", lambda pid=None: FakeProc(me if pid is None else pid))

    first_pass = retention.collect_install_generations(launcher)
    assert [p.name for p in first_pass] == ["old-1", "old-2"]
    assert not old1.parent.parent.exists()
    assert not old2.parent.parent.exists()
    assert old3.parent.parent.is_dir()
    assert current.parent.parent.is_dir()

    second_pass = retention.collect_install_generations(launcher)
    assert [p.name for p in second_pass] == ["old-3"]
    assert not old3.parent.parent.exists()
    assert current.parent.parent.is_dir()


@pytest.mark.parametrize(
    ("pid", "exe_path", "deny_cmdline"),
    [
        (500, r"C:\Python312\python.exe", True),
        (501, r"C:\Python312\pythonw.exe", True),
        (502, r"C:\Python312\python3.12.exe", True),
        (503, r"C:\Program Files\nodejs\node.exe", True),
        (504, r"C:\Users\u\.local\bin\vibe.exe", True),
        (505, r"C:\Users\u\.avibe\runtime\cloudflared\cloudflared.exe", True),
        (506, None, False),
    ],
)
def test_windows_collection_defers_when_watched_cmdline_or_non_system_exe_denied(
    installation, monkeypatch, pid, exe_path, deny_cmdline,
):
    root, launcher = installation
    old = candidate(root, "old-one")
    current = candidate(root, "current")
    launcher.symlink_to(current)
    me = os.getpid()

    class FakeProc:
        def __init__(self, p):
            self.pid = p

        def status(self):
            return psutil.STATUS_RUNNING

        def is_running(self):
            return True

        def parents(self):
            return []

        def exe(self):
            if self.pid == pid:
                if exe_path is None:
                    raise psutil.AccessDenied(self.pid)
                return exe_path
            return r"C:\Python312\python.exe"

        def cwd(self):
            return str(root.parent)

        def cmdline(self):
            if self.pid == pid and deny_cmdline:
                raise psutil.AccessDenied(self.pid)
            return [str(current), "status"]

        def open_files(self):
            raise AssertionError("open_files() must never be called on Windows")

    monkeypatch.setattr(retention, "os", _WindowsOsProxy())
    monkeypatch.setattr(retention, "_runtime_pids", lambda: set())
    monkeypatch.setattr(retention, "_connector_pids", lambda: set())
    monkeypatch.setattr(retention.psutil, "pids", lambda: [pid, me])
    monkeypatch.setattr(retention.psutil, "Process", lambda p=None: FakeProc(me if p is None else p))

    assert retention.collect_install_generations(launcher) == []
    assert old.parent.parent.is_dir()
    assert current.parent.parent.is_dir()


def test_live_runtime_trees_keeps_detached_log_sink_and_retires_after_exit(tmp_path, monkeypatch):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path / "home"))
    trees = tmp_path / "runtime" / "trees.noindex"
    rc22 = trees / "3.2.15rc22"
    rc18 = trees / "3.2.15rc18"
    rc16 = trees / "3.2.15rc16"
    for tree in (rc22 / "aaaa", rc18 / "bbbb", rc16 / "cccc"):
        tree.mkdir(parents=True)
    log_sink_log = tmp_path / "cloudflared_stdout.log"
    job_script = rc18 / "bbbb" / "job_wrapper.py"
    job_script.write_text("# marker\n", encoding="utf-8")

    # 1. Detached `vibe.log_sink` fed by an open pipe with cwd inside rc22 (mimics cloudflared).
    sink = subprocess.Popen(
        [sys.executable, "-m", "vibe.log_sink", str(log_sink_log)],
        cwd=str(rc22 / "aaaa"),
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    # 2. A background process with cwd outside rc18 whose argument points into rc18.
    worker = subprocess.Popen(
        [sys.executable, "-c", "import sys; sys.stdin.read()", str(job_script)],
        cwd=str(tmp_path),
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        # Hermetic scope: inspect real psutil.Process objects for this test's
        # own processes so unrelated live host processes cannot interfere.
        scoped_pids = lambda: [os.getpid(), sink.pid, worker.pid]
        monkeypatch.setattr(retention.psutil, "pids", scoped_pids)
        candidates = [str(rc22), str(rc18), str(rc16)]
        assert retention.live_runtime_trees(candidates) == [str(rc22), str(rc18)]

        # End the detached log_sink (pipe closes, as when cloudflared exits) -> rc22 becomes idle.
        assert sink.stdin is not None
        sink.stdin.close()
        sink.wait(timeout=10)
        monkeypatch.setattr(retention.psutil, "pids", lambda: [os.getpid(), worker.pid])
        assert retention.live_runtime_trees(candidates) == [str(rc18)]

        # End the argv-only worker -> every candidate tree becomes idle.
        assert worker.stdin is not None
        worker.stdin.close()
        worker.wait(timeout=10)
        monkeypatch.setattr(retention.psutil, "pids", lambda: [os.getpid()])
        assert retention.live_runtime_trees(candidates) == []
    finally:
        for proc in (sink, worker):
            if proc.stdin and not proc.stdin.closed:
                proc.stdin.close()
            if proc.poll() is None:
                proc.terminate()
                proc.wait(timeout=5)


def test_live_runtime_trees_fails_closed_on_unreadable_or_incomplete_process_list(tmp_path, monkeypatch):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path / "home"))
    old = tmp_path / "trees.noindex" / "3.2.15rc22"
    old.mkdir(parents=True)

    monkeypatch.setattr(retention.psutil, "pids", lambda: (_ for _ in ()).throw(PermissionError("denied")))
    with pytest.raises(PermissionError):
        retention.live_runtime_trees([old])

    monkeypatch.setattr(retention.psutil, "pids", lambda: [])
    with pytest.raises(RuntimeError, match="incomplete process list"):
        retention.live_runtime_trees([old])


def test_path_key_strips_windows_extended_prefix(monkeypatch):
    monkeypatch.setattr(retention.sys, "platform", "win32")
    assert retention._path_key(r"\\?\C:\Users\Alex\AppData\Local\Avibe\trees.noindex\3.2.15rc22") == (
        "c:/users/alex/appdata/local/avibe/trees.noindex/3.2.15rc22"
    )
    assert retention._path_key(r"\\?\UNC\server\share\Avibe") == "//server/share/avibe"


def test_desktop_helper_script_roundtrips_non_ascii_utf8_under_cp1252_pipes(tmp_path):
    """Execute the exact LIVE_RUNTIME_TREES_SCRIPT embedded in launcher.rs with
    CP1252 text-mode pipes (reproducing Windows stdio encoding while keeping
    UTF-8 filesystem encoding on Linux) and verify non-ASCII paths round-trip."""
    import re

    repo_root = Path(__file__).resolve().parents[1]
    launcher_rs = (repo_root / "desktop" / "runtime-host" / "src" / "launcher.rs").read_text(encoding="utf-8")
    match = re.search(
        r"const LIVE_RUNTIME_TREES_SCRIPT:\s*&str\s*=\s*concat!\((.*?)\);",
        launcher_rs,
        re.DOTALL,
    )
    assert match is not None, "LIVE_RUNTIME_TREES_SCRIPT not found in launcher.rs"
    embedded_script = "".join(json.loads(lit) for lit in re.findall(r'"(?:\\.|[^"\\])*"', match.group(1)))
    assert "sys.stdin.buffer" in embedded_script and "sys.stdout.buffer" in embedded_script

    profile = tmp_path / "José 中文"
    live_tree = profile / "trees.noindex" / "3.2.15rc22"
    idle_tree = profile / "trees.noindex" / "3.2.15rc16"
    live_tree.mkdir(parents=True)
    idle_tree.mkdir(parents=True)
    script = live_tree / "job_wrapper.py"
    script.write_text("# marker\n", encoding="utf-8")

    worker = subprocess.Popen(
        [sys.executable, "-c", "import sys; sys.stdin.read()", str(script)],
        cwd=str(tmp_path),
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        # Hermetically scope psutil.pids before executing the exact embedded script.
        harness = (
            "import os, vibe.install_generations as _ig\n"
            f"_ig.psutil.pids = lambda: [os.getpid(), {worker.pid}]\n"
            + embedded_script
        )
        env = {
            **os.environ,
            "AVIBE_HOME": str(tmp_path / "home"),
            "PYTHONUTF8": "1",
            "PYTHONIOENCODING": "cp1252",
            "PYTHONPATH": str(repo_root),
        }
        result = subprocess.run(
            [sys.executable, "-c", harness],
            input=json.dumps([str(live_tree), str(idle_tree)], ensure_ascii=False).encode("utf-8"),
            capture_output=True,
            env=env,
            timeout=15,
            check=False,
        )
        assert result.returncode == 0, result.stderr.decode("utf-8", "replace")
        assert json.loads(result.stdout.decode("utf-8")) == [str(live_tree)]
    finally:
        if worker.stdin and not worker.stdin.closed:
            worker.stdin.close()
        if worker.poll() is None:
            worker.terminate()
            worker.wait(timeout=5)


@pytest.mark.skipif(os.name == "nt", reason="Windows does not delete the executable of a living process")
def test_live_runtime_trees_goes_on_beside_a_log_sink_whose_own_tree_is_already_gone(tmp_path, monkeypatch):
    """The connector and its log sink outlive updates. One started from a tree that a version before
    this rule deleted must not hold every later pruning back. macOS reports its executable as ""."""
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path / "home"))
    trees = tmp_path / "trees.noindex"
    gone, live, idle = trees / "3.2.15rc22", trees / "3.2.15rc25", trees / "3.2.15rc24"
    for tree in (live, idle):
        tree.mkdir(parents=True)
    argv = [str(gone / "python3"), "-c", "read line", "-m", "vibe.log_sink", str(tmp_path / "out.log")]
    sink = subprocess.Popen(argv, executable="/bin/sh", cwd=str(live), stdin=subprocess.PIPE)
    try:
        # Linux gives a process its arguments a moment after exec, and Popen returns at exec.
        until = time.monotonic() + 10
        while not psutil.Process(sink.pid).cmdline() and time.monotonic() < until:
            time.sleep(0.01)
        monkeypatch.setattr(retention.psutil, "pids", lambda: [os.getpid(), sink.pid])
        monkeypatch.setattr(retention.psutil.Process, "exe", lambda self: "")
        candidates = [str(gone), str(live), str(idle)]
        assert retention.live_runtime_trees(candidates) == [str(gone), str(live)]

        # Unreadable path lookup (PermissionError / I/O error) must defer, never infer deletion.
        real_lstat = os.lstat

        def deny_gone(path, *args, **kwargs):
            if str(path) == str(gone / "python3"):
                raise PermissionError("cannot stat executable")
            return real_lstat(path, *args, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(retention.os, "lstat", deny_gone)
            with pytest.raises(PermissionError, match="cannot stat executable"):
                retention.live_runtime_trees(candidates)

        # Its file is still there and only the path cannot be read: unknown, so nothing is decided.
        gone.mkdir()
        (gone / "python3").touch()
        with pytest.raises(PermissionError, match="incomplete Avibe process evidence"):
            retention.live_runtime_trees(candidates)
    finally:
        sink.stdin.close()
        sink.wait(timeout=10)
