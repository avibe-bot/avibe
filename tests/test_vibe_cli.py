
import config.v2_config as v2_config
import core.scheduled_tasks
import vibe.api
import vibe.restart_supervisor
import vibe.runtime
import vibe.upgrade

import asyncio
import builtins
import contextlib
import errno
import hashlib
import io
import json
import os
import pytest
import re
import signal
import shlex
import socket
import sqlite3
import subprocess
import sys
import textwrap
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from config import paths
from vibe import runtime
from vibe import cli
from vibe import internal_client
from vibe import remote_access, remote_rebind
from vibe import upgrade
from storage.lock import MigrationLockTimeout
from tests.fake_pid_helpers import fake_pid
from tests.fixtures.ready_child import SLEEPER_ARGS, ready_child


def _make_fake_uv_tool(
    tmp_path: Path,
    *,
    editable: bool = False,
    revisions: list[str] | None = None,
    copied_executable: bool = False,
    windows_site_packages: bool = False,
) -> Path:
    tool_root = tmp_path / ".local" / "share" / "uv" / "tools" / "vibe-remote"
    bin_dir = tool_root / "bin"
    bin_dir.mkdir(parents=True)
    vibe_bin = bin_dir / "vibe"
    vibe_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    vibe_bin.chmod(0o755)

    shim_dir = tmp_path / ".local" / "bin"
    shim_dir.mkdir(parents=True)
    if copied_executable:
        (shim_dir / "vibe.exe").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        (shim_dir / "vibe.exe").chmod(0o755)
    else:
        (shim_dir / "vibe").symlink_to(vibe_bin)

    if windows_site_packages:
        site_packages = tool_root / "Lib" / "site-packages"
    else:
        site_packages = tool_root / "lib" / "python3.13" / "site-packages"
    site_packages.mkdir(parents=True)
    if editable:
        (site_packages / "_editable_impl_vibe_remote.pth").write_text("/repo\n", encoding="utf-8")

    if revisions is not None:
        versions_dir = site_packages / "storage" / "alembic" / "versions"
        versions_dir.mkdir(parents=True)
        (versions_dir.parent / "__init__.py").write_text("", encoding="utf-8")
        (versions_dir / "__init__.py").write_text("", encoding="utf-8")
        for revision in revisions:
            (versions_dir / f"{revision}_example.py").write_text(f'revision = "{revision}"\n', encoding="utf-8")

    return site_packages


def _write_alembic_revision(db_path: Path, revision: str) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(db_path) as conn:
        conn.execute("create table alembic_version (version_num varchar(32) not null)")
        conn.execute("insert into alembic_version values (?)", (revision,))


def _parser_leaves(parser, path=()):
    import argparse

    yield path, parser
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            for name, child in action.choices.items():
                yield from _parser_leaves(child, (*path, name))


def test_cli_text_is_english_whatever_the_ui_language(monkeypatch, tmp_path, capsys):
    """Agents read CLI help and errors; they stay English when the Web UI is set to Chinese."""

    config_path = tmp_path / "config.json"
    config_path.write_text(json.dumps({"language": "zh"}), encoding="utf-8")
    monkeypatch.setattr(cli.paths, "get_config_path", lambda: config_path)
    monkeypatch.setattr(v2_config.V2Config, "load", lambda *_args, **_kwargs: SimpleNamespace(language="zh"))
    han = re.compile(r"[\u4e00-\u9fff]")

    for path, parser in _parser_leaves(cli.build_parser()):
        help_text = parser.format_help()
        assert not han.search(help_text), f"vibe {' '.join(path)} --help is not English"

    with pytest.raises(SystemExit):
        cli.build_parser().parse_args(["skill", "load"])
    assert not han.search(capsys.readouterr().err)


def test_every_help_fits_its_budget_and_its_examples_parse(monkeypatch):
    """Agents read --help before a first call, pay for every byte, and copy its examples."""

    monkeypatch.setenv("COLUMNS", "80")  # what a non-TTY Agent shell renders
    for path, parser in _parser_leaves(cli.build_parser()):
        command = " ".join(("vibe", *path))
        size = len(parser.format_help().encode())
        assert size <= 2560, f"{command} --help is {size} bytes; keep it within 2.5 KiB"
        for line in (parser.epilog or "").splitlines():
            example = line.strip()
            if not example.startswith("vibe "):
                continue
            example = re.sub(r"\s*<<'MSG_END'$", "", example)  # a heredoc's text is not an argument
            try:
                cli.build_parser().parse_args(shlex.split(example, comments=True)[1:])
            except SystemExit as exc:
                raise AssertionError(f"{command} --help teaches an unparseable example: {example!r}") from exc


def test_top_level_help_lists_only_public_commands(capsys):
    parser = cli.build_parser()

    with pytest.raises(SystemExit):
        parser.parse_args(["--help"])

    help_text = capsys.readouterr().out
    assert "==SUPPRESS==" not in help_text
    assert not re.search(r"[{,]desktop[,}]|^\s+desktop\s", help_text, re.MULTILINE)
    # The desktop shell's own entry point still runs.
    assert parser.parse_args(["desktop", "endpoint", "--json"]).desktop_command == "endpoint"


@pytest.mark.parametrize(
    "argv",
    [
        ["hook", "send", "--session-id", "ses1", "--message", "hi"],
        ["task", "ls"],
        ["watch", "rm", "watch1"],
        ["vault", "rm", "OLD_TOKEN"],
        ["agent", "run", "--agent", "a", "--async", "--message", "hi"],
        ["agent", "run", "--session-id", "ses1", "--send-now", "--message", "hi"],
        ["agent", "run", "--agent", "a", "--create-session", "--message", "hi"],
        ["agent", "run", "--agent", "a", "--visibility", "foreground", "--message", "hi"],
        ["agent", "run", "--agent", "a", "--prompt", "hi"],
        ["agent", "create", "a", "--backend", "codex", "--effort", "high"],
        ["task", "add", "--session-key", "slack::channel::C1", "--cron", "0 * * * *", "--message", "hi"],
        ["watch", "add", "--session-id", "ses1", "--prefix", "hi", "--shell", "true"],
        ["session", "get", "ses1"],
        ["session", "update", "--session-id", "ses1", "--visibility", "background"],
        ["show", "mark", "--target", "t", "--body", "hi"],
    ],
)
def test_removed_spellings_are_unknown(argv, capsys):
    """One spelling per concept: a removed alias, flag, or command is an argument error."""

    with pytest.raises(SystemExit) as exc_info:
        cli.build_parser().parse_args(argv)

    assert exc_info.value.code == 2
    assert json.loads(capsys.readouterr().err)["code"] == "invalid_arguments"


def test_retention_help_reads_raw_config_without_loading_or_migrating(monkeypatch, tmp_path):
    config_path = tmp_path / "config.json"
    config_path.write_text(
        json.dumps({"runtime": {"agent_events_trace_retention_days": 90}}),
        encoding="utf-8",
    )
    monkeypatch.setattr(cli.paths, "get_config_path", lambda: config_path)

    def _load_should_not_run(*_args, **_kwargs):
        raise AssertionError("help construction must not load or migrate V2Config")

    monkeypatch.setattr(v2_config.V2Config, "load", _load_should_not_run)
    assert cli._configured_trace_retention_days() == 90
    cli.build_parser()


def test_retention_help_ignores_oversized_configured_window(monkeypatch, tmp_path):
    config_path = tmp_path / "config.json"
    config_path.write_text(
        json.dumps({"runtime": {"agent_events_trace_retention_days": 1_000_000}}),
        encoding="utf-8",
    )
    monkeypatch.setattr(cli.paths, "get_config_path", lambda: config_path)

    assert cli._configured_trace_retention_days() == 30


@pytest.mark.parametrize(
    ("language", "resume_hint", "replacement_hint"),
    [
        (
            "en",
            "Without a key, the CLI resumes a recoverable local pairing",
            "To replace an uncertain pending attempt",
        ),
        (
            "zh",
            "Without a key, the CLI resumes a recoverable local pairing",
            "To replace an uncertain pending attempt",
        ),
    ],
)
def test_remote_pair_help_is_english_whatever_the_ui_language(
    monkeypatch, tmp_path, capsys, language, resume_hint, replacement_hint,
):
    monkeypatch.setenv("COLUMNS", "240")
    config_path = tmp_path / "config.json"
    config_path.write_text(json.dumps({"language": language}), encoding="utf-8")
    monkeypatch.setattr(cli.paths, "get_config_path", lambda: config_path)
    parser = cli.build_parser()

    with pytest.raises(SystemExit) as exc_info:
        parser.parse_args(["remote", "pair", "--help"])

    assert exc_info.value.code == 0
    output = capsys.readouterr().out
    assert resume_hint in output
    assert replacement_hint in output
    assert "vibe remote login" in output


def test_local_cli_installation_items_pass_for_normal_uv_tool(monkeypatch, tmp_path):
    _make_fake_uv_tool(tmp_path, revisions=["20260606_0018"])
    db_path = tmp_path / "state" / "vibe.sqlite"
    _write_alembic_revision(db_path, "20260606_0018")

    monkeypatch.setattr(cli.Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setattr(cli.os, "get_exec_path", lambda: [str(tmp_path / ".local" / "bin")])
    monkeypatch.setattr(paths, "get_sqlite_state_path", lambda: db_path)

    items = cli._local_cli_installation_items()

    assert [item["status"] for item in items] == ["pass", "pass", "pass", "pass"]
    assert any("SQLite schema revision is recognized" in item["message"] for item in items)


def test_local_cli_installation_items_pass_for_copied_uv_tool_executable(monkeypatch, tmp_path):
    _make_fake_uv_tool(
        tmp_path,
        revisions=["20260606_0018"],
        copied_executable=True,
        windows_site_packages=True,
    )
    db_path = tmp_path / "state" / "vibe.sqlite"
    _write_alembic_revision(db_path, "20260606_0018")

    monkeypatch.setattr(cli.sys, "platform", "win32")
    monkeypatch.setattr(cli.Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setattr(cli.os, "get_exec_path", lambda: [str(tmp_path / ".local" / "bin")])
    monkeypatch.setattr(
        cli,
        "_uv_tool_dir",
        lambda *, bin_dir: tmp_path / ".local" / "bin"
        if bin_dir
        else tmp_path / ".local" / "share" / "uv" / "tools",
    )
    monkeypatch.setattr(paths, "get_sqlite_state_path", lambda: db_path)

    items = cli._local_cli_installation_items()

    assert [item["status"] for item in items] == ["pass", "pass", "pass", "pass"]
    assert any("SQLite schema revision is recognized" in item["message"] for item in items)


def test_local_cli_installation_items_skips_inactive_stale_uv_tool(monkeypatch, tmp_path):
    _make_fake_uv_tool(tmp_path, editable=True, revisions=None)
    active_bin = tmp_path / "venv" / "bin"
    active_bin.mkdir(parents=True)
    active_vibe = active_bin / "vibe"
    active_vibe.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    active_vibe.chmod(0o755)

    monkeypatch.setattr(cli.Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setattr(cli.os, "get_exec_path", lambda: [str(active_bin), str(tmp_path / ".local" / "bin")])
    monkeypatch.setattr(paths, "get_sqlite_state_path", lambda: tmp_path / "missing.sqlite")

    items = cli._local_cli_installation_items()

    assert not any(item["status"] == "fail" for item in items)
    assert any("Active vibe executable is not the uv tool installation" in item["message"] for item in items)


def test_local_cli_installation_items_fails_for_editable_uv_tool(monkeypatch, tmp_path):
    _make_fake_uv_tool(tmp_path, editable=True, revisions=["20260606_0018"])

    monkeypatch.setattr(cli.Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setattr(cli.os, "get_exec_path", lambda: [str(tmp_path / ".local" / "bin")])
    monkeypatch.setattr(paths, "get_sqlite_state_path", lambda: tmp_path / "missing.sqlite")

    items = cli._local_cli_installation_items()

    assert any(item["status"] == "fail" and "uv tool installation is editable" in item["message"] for item in items)


def test_local_cli_installation_items_fails_when_alembic_scripts_missing(monkeypatch, tmp_path):
    _make_fake_uv_tool(tmp_path, revisions=None)

    monkeypatch.setattr(cli.Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setattr(cli.os, "get_exec_path", lambda: [str(tmp_path / ".local" / "bin")])
    monkeypatch.setattr(paths, "get_sqlite_state_path", lambda: tmp_path / "missing.sqlite")

    items = cli._local_cli_installation_items()

    assert any(item["status"] == "fail" and "Packaged Alembic scripts are missing" in item["message"] for item in items)


def test_local_cli_installation_items_fails_for_unknown_sqlite_revision(monkeypatch, tmp_path):
    _make_fake_uv_tool(tmp_path, revisions=["20260604_0017"])
    db_path = tmp_path / "state" / "vibe.sqlite"
    _write_alembic_revision(db_path, "20260606_0018")

    monkeypatch.setattr(cli.Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setattr(cli.os, "get_exec_path", lambda: [str(tmp_path / ".local" / "bin")])
    monkeypatch.setattr(paths, "get_sqlite_state_path", lambda: db_path)

    items = cli._local_cli_installation_items()

    assert any(
        item["status"] == "fail" and "SQLite schema revision is newer than or unknown to this CLI" in item["message"]
        for item in items
    )


@pytest.mark.parametrize("epoch, expected", [("1", "pass"), ("2", "pass"), ("3", "pass")])
def test_doctor_uses_epoch_preflight_for_a_future_revision(monkeypatch, tmp_path, sqlite_db_factory, epoch, expected):
    # Filename inventory used to report every newer revision as a failed
    # installation, even when the shared opener safely admitted its epoch.
    _make_fake_uv_tool(tmp_path, revisions=["20261108_0076"])
    db_path = sqlite_db_factory(tmp_path / "state" / "vibe.sqlite")
    with sqlite3.connect(db_path) as conn:
        conn.execute("UPDATE alembic_version SET version_num = '20990101_9999'")
        conn.execute("UPDATE state_meta SET value_json = ? WHERE key = 'compatibility_epoch'", (epoch,))
    monkeypatch.setattr(cli.Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setattr(cli.os, "get_exec_path", lambda: [str(tmp_path / ".local" / "bin")])
    monkeypatch.setattr(paths, "get_sqlite_state_path", lambda: db_path)
    items = cli._local_cli_installation_items()
    item = next(item for item in items if "SQLite schema revision" in item["message"])
    assert item["status"] == expected
    if expected == "pass":
        assert "compatible with this CLI" in item["message"]


def _managed_generation(name: str, version: str, export: str = "vibe") -> Path:
    """Build one uv-shaped install generation that reports ``version``."""

    generation = upgrade.atomic_uv_install_root() / name
    environment = generation / "uv" / "tools" / "avibe-os"
    target = environment / "bin" / "vibe"
    target.parent.mkdir(parents=True)
    target.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    target.chmod(0o755)
    (environment / "pyvenv.cfg").write_text("include-system-site-packages = false\n", encoding="utf-8")
    metadata = environment / "lib" / "python3.12" / "site-packages" / f"avibe_os-{version}.dist-info" / "METADATA"
    metadata.parent.mkdir(parents=True)
    metadata.write_text(f"Metadata-Version: 2.1\nName: avibe-os\nVersion: {version}\n", encoding="utf-8")
    exported = generation / "bin" / export
    exported.parent.mkdir()
    exported.symlink_to(target)
    (environment / "uv-receipt.toml").write_text(
        '[tool]\nrequirements = [{ name = "avibe-os" }]\n'
        f'entrypoints = [{{ name = "vibe", install-path = {json.dumps(str(exported))} }}]\n',
        encoding="utf-8",
    )
    return generation


@pytest.fixture
def split_launchers(monkeypatch, tmp_path):
    """A PATH launcher left on 1.4.0 beside an installer launcher on 1.5.0."""

    old = _managed_generation("old", "1.4.0")
    new = _managed_generation("new", "1.5.0")
    path_launcher = tmp_path / "usr-local-bin" / "vibe"
    installer_launcher = tmp_path / "home" / ".local" / "bin" / "vibe"
    for launcher, generation in ((path_launcher, old), (installer_launcher, new)):
        launcher.parent.mkdir(parents=True)
        launcher.symlink_to(generation / "bin" / "vibe")
    monkeypatch.setenv("PATH", str(path_launcher.parent))
    monkeypatch.delenv("UV_TOOL_BIN_DIR", raising=False)
    monkeypatch.delenv(upgrade.DESKTOP_MANAGED_RUNTIME_ENV, raising=False)
    monkeypatch.setattr(upgrade, "INSTALLER_LAUNCHER_DIRS", (str(installer_launcher.parent),))
    return SimpleNamespace(old=old, new=new, path_launcher=path_launcher, installer_launcher=installer_launcher)


def _reinstall_same_version(split) -> str:
    """Make the stale install an earlier install of the activated version."""

    metadata = next(split.old.glob("uv/tools/avibe-os/lib/*/site-packages/*.dist-info/METADATA"))
    metadata.write_text("Metadata-Version: 2.1\nName: avibe-os\nVersion: 1.5.0\n", encoding="utf-8")
    for generation, installed_at in ((split.old, 1_000_000), (split.new, 2_000_000)):
        os.utime(generation / "uv" / "tools" / "avibe-os" / "uv-receipt.toml", (installed_at, installed_at))
    return "1.5.0"


@pytest.mark.parametrize("newer", ["installer-location", "invoking-launcher", "same-version-reinstall"])
def test_doctor_names_split_stable_launchers_and_repair_moves_the_stale_one(split_launchers, monkeypatch, newer):
    split = split_launchers
    old_version = "1.4.0"
    if newer == "invoking-launcher":
        # Activated through a launcher outside PATH and every fixed location.
        monkeypatch.setattr(upgrade, "INSTALLER_LAUNCHER_DIRS", ())
        monkeypatch.setenv(upgrade.CURRENT_VIBE_EXECUTABLE_ENV, str(split.installer_launcher))
    if newer == "same-version-reinstall":
        # A reinstall of the same version whose PATH peer, found first, stayed behind.
        old_version = _reinstall_same_version(split)

    items = cli._stable_launcher_items()

    assert [item["status"] for item in items] == ["fail"]
    item = items[0]
    assert f"{split.path_launcher} -> {old_version} ({split.old})" in item["message"]
    assert f"{split.installer_launcher} -> 1.5.0 ({split.new})" in item["message"]
    assert f"{split.installer_launcher} doctor repair stable-launchers" in item["action"]
    assert item["repair"]["command"] == "vibe doctor repair stable-launchers"

    result = cli._repair_stable_launchers()

    assert result["status"] == "repaired"
    assert result["launchers"] == [str(split.path_launcher)]
    assert split.path_launcher.resolve() == (split.new / "bin" / "vibe").resolve()
    assert split.installer_launcher.resolve() == (split.new / "bin" / "vibe").resolve()
    assert [item["status"] for item in cli._stable_launcher_items()] == ["pass"]


def test_a_launcher_is_managed_only_under_a_name_its_install_exports(split_launchers, monkeypatch):
    """Copy-marker validation and every move use ``generation/bin/<launcher name>``."""

    from vibe.install_generations import _uv_installation

    split = split_launchers
    exe = _managed_generation("exe", "1.6.0", export="vibe.exe")
    exe_launcher = split.installer_launcher.with_name("vibe.exe")
    exe_launcher.symlink_to(exe / "bin" / "vibe.exe")
    # An alias whose name the install it selects does not export.
    alias = split.path_launcher.parent.parent / "alias" / "vibe.exe"
    alias.parent.mkdir()
    alias.symlink_to(split.old / "bin" / "vibe")
    monkeypatch.setenv(upgrade.CURRENT_VIBE_EXECUTABLE_ENV, str(alias))

    managed = upgrade.managed_stable_launchers(exe_launcher)

    assert [launcher for launcher, _generation in managed] == [
        exe_launcher, split.path_launcher, split.installer_launcher,
    ]
    for launcher, generation in managed:
        assert launcher.name in {export.name for export in _uv_installation(generation)[1]}

    result = cli._repair_stable_launchers()

    assert result["status"] == "repaired"
    assert alias.resolve() == (split.old / "bin" / "vibe").resolve()


def test_tied_installs_are_never_ranked_by_discovery_order(split_launchers, monkeypatch):
    """Two installs of one version with identical receipt times tie as the last activation."""

    split = split_launchers
    _reinstall_same_version(split)
    for generation in (split.old, split.new):
        os.utime(generation / "uv" / "tools" / "avibe-os" / "uv-receipt.toml", (1_500_000, 1_500_000))

    item, = cli._stable_launcher_items(language="zh")

    assert item["status"] == "fail"
    for launcher, generation in ((split.path_launcher, split.old), (split.installer_launcher, split.new)):
        assert f"{launcher} -> 1.5.0 ({generation})" in item["message"]
        assert f"{launcher} -> 1.5.0 ({generation})" in item["action"]
    assert "repair" not in item
    assert "Avibe 安装程序" in item["action"]

    result = cli._repair_stable_launchers()

    assert result["status"] == "failed"
    assert result["reason"] == "stable_launchers_tied"
    assert "No launcher was changed" in result["message"]
    assert split.path_launcher.resolve() == (split.old / "bin" / "vibe").resolve()
    assert split.installer_launcher.resolve() == (split.new / "bin" / "vibe").resolve()

    ran = []
    monkeypatch.setattr(cli, "cmd_start", lambda **_kwargs: ran.append("start") or 0)
    parser = cli.build_parser()
    for generation in (split.old, split.new):
        monkeypatch.setattr(vibe.upgrade, "current_generation", lambda generation=generation: generation)
        with pytest.raises(SystemExit) as exc_info:
            cli._dispatch_parsed_command(parser, parser.parse_args(["start"]))
        assert exc_info.value.code == 0
    assert ran == ["start", "start"]


@pytest.mark.parametrize("failure", ["unwritable-launcher", "missing-export", "lock-busy"])
def test_stable_launcher_repair_failures_name_the_cause_without_exception_text(split_launchers, monkeypatch, failure):
    """No exception text reaches the repair message."""

    split = split_launchers
    reason, fragment = {
        "unwritable-launcher": ("stable_launcher_move_failed", "Make sure you can write to it"),
        "missing-export": ("stable_launcher_move_failed", "Make sure you can write to it"),
        "lock-busy": ("upgrade_lock_busy", "Another Avibe install, upgrade or repair is running"),
    }[failure]
    if failure == "unwritable-launcher":
        if os.name != "posix" or os.geteuid() == 0:
            pytest.skip("requires POSIX non-root permissions")
        split.path_launcher.parent.chmod(0o555)
    elif failure == "missing-export":
        (split.new / "bin" / "vibe").unlink()
    else:
        @contextlib.contextmanager
        def busy(**_kwargs):
            raise MigrationLockTimeout("Timed out waiting for migration lock")
            yield

        monkeypatch.setattr(vibe.upgrade, "atomic_upgrade_lock", busy)

    try:
        result = cli._repair_stable_launchers()
    finally:
        split.path_launcher.parent.chmod(0o755)

    assert result["status"] == "failed"
    assert result["reason"] == reason
    assert fragment in result["message"]
    assert not any(text in result["message"] for text in ("Permission", "not executable", "Timed out"))
    assert split.path_launcher.resolve() == (split.old / "bin" / "vibe").resolve()


def test_windows_repair_leaves_the_launcher_it_runs_from_and_names_the_target(split_launchers, monkeypatch):
    """Windows cannot replace a running image, so the repair names a launcher that can."""

    split = split_launchers
    peer = split.path_launcher.parent.parent / "home-bin" / "vibe"
    peer.parent.mkdir()
    peer.symlink_to(split.old / "bin" / "vibe")
    monkeypatch.setattr(upgrade, "INSTALLER_LAUNCHER_DIRS", (str(split.installer_launcher.parent), str(peer.parent)))
    # Stand-in for Windows holding the stale PATH launcher's image open.
    monkeypatch.setattr(vibe.upgrade, "launcher_is_current_process", lambda launcher: Path(launcher) == split.path_launcher)

    result = cli._repair_stable_launchers()

    assert result["status"] == "failed"
    assert result["reason"] == "stable_launcher_running"
    assert result["launchers"] == [str(peer)]
    assert str(split.path_launcher) in result["message"] and "Windows cannot replace" in result["message"]
    commands = [shlex.split(command) for command in re.findall(r"`([^`]+)`", result["message"])]
    assert [str(split.installer_launcher), "doctor", "repair", "stable-launchers"] in commands
    assert peer.resolve() == (split.new / "bin" / "vibe").resolve()
    assert split.path_launcher.resolve() == (split.old / "bin" / "vibe").resolve()


def test_recovery_commands_stay_pasteable_from_a_launcher_path_with_spaces(split_launchers, monkeypatch, capsys):
    split = split_launchers
    spaced = split.installer_launcher.parent.parent / "Program Files" / "vibe"
    spaced.parent.mkdir()
    split.installer_launcher.rename(spaced)
    monkeypatch.setattr(upgrade, "INSTALLER_LAUNCHER_DIRS", (str(spaced.parent),))
    monkeypatch.setattr(vibe.upgrade, "current_generation", lambda: split.old)
    monkeypatch.setattr(cli, "cmd_vibe", lambda: 0)
    monkeypatch.setattr(runtime, "resolve_service_owner_pid", lambda **_kwargs: 4242)
    monkeypatch.setattr(vibe.upgrade, "process_generation", lambda pid: split.old if pid == 4242 else None)
    parser = cli.build_parser()

    def commands(text: str) -> list[list[str]]:
        return [shlex.split(command) for command in re.findall(r"`([^`]+)`", text)]

    repair = [str(spaced), "doctor", "repair", "stable-launchers"]
    assert repair in commands(cli._stable_launcher_items()[0]["action"])
    assert [str(spaced), "restart"] in commands(cli._service_generation_items()[0]["action"])
    for argv, expected in ((["start"], [[str(spaced), "start"]]), ([], [[str(spaced)], repair])):
        with pytest.raises(SystemExit):
            cli._dispatch_parsed_command(parser, parser.parse_args(argv))
        error_commands = commands(capsys.readouterr().err)
        assert all(command in error_commands for command in expected), (argv, error_commands)


def test_stable_launcher_repair_fails_unless_the_launchers_converge(split_launchers, monkeypatch):
    """The upgrade lock does not stop another installer moving a launcher mid-repair."""

    split = split_launchers
    other = _managed_generation("other", "1.3.0")
    move = vibe.upgrade.move_managed_launcher_locked

    def raced(launcher, selected, target):
        launcher.unlink()
        launcher.symlink_to(other / "bin" / "vibe")
        return move(launcher, selected, target)

    monkeypatch.setattr(vibe.upgrade, "move_managed_launcher_locked", raced)

    result = cli._repair_stable_launchers()

    assert result["status"] == "failed"
    assert f"{split.path_launcher} -> 1.3.0 ({other})" in result["message"]
    assert split.path_launcher.resolve() == (other / "bin" / "vibe").resolve()


def test_unreadable_version_metadata_is_unknown_and_never_blocks_start(split_launchers, monkeypatch):
    split = split_launchers
    metadata = next(split.old.glob("uv/tools/avibe-os/lib/*/site-packages/*.dist-info/METADATA"))
    metadata.write_bytes(b"Metadata-Version: 2.1\nName: avibe-os\nVersion: 1.4.0\nSummary: \xff\xfe\n")
    ran = []
    monkeypatch.setattr(vibe.upgrade, "current_generation", lambda: split.old)
    monkeypatch.setattr(cli, "cmd_start", lambda **_kwargs: ran.append("start") or 0)
    parser = cli.build_parser()

    with pytest.raises(SystemExit) as exc_info:
        cli._dispatch_parsed_command(parser, parser.parse_args(["start"]))

    assert exc_info.value.code == 0
    assert ran == ["start"]
    assert f"{split.path_launcher} -> unknown ({split.old})" in cli._stable_launcher_items()[0]["message"]


@pytest.mark.parametrize("same_version", [False, True], ids=["older-version", "same-version-reinstall"])
@pytest.mark.parametrize("command", ["start", "restart"])
def test_an_older_install_refuses_start_and_restart_unless_downgrade_is_explicit(
    split_launchers, monkeypatch, capsys, command, same_version,
):
    split = split_launchers
    old_version = _reinstall_same_version(split) if same_version else "1.4.0"
    ran = []
    monkeypatch.setattr(vibe.upgrade, "current_generation", lambda: split.old)
    monkeypatch.setattr(cli, "cmd_start", lambda **_kwargs: ran.append("start") or 0)
    monkeypatch.setattr(cli, "_cmd_restart_with_delay", lambda _delay: ran.append("restart") or 0)
    parser = cli.build_parser()

    with pytest.raises(SystemExit) as refused:
        cli._dispatch_parsed_command(parser, parser.parse_args([command]))

    assert refused.value.code == 1
    assert ran == []
    error = capsys.readouterr().err
    for fragment in (old_version, str(split.old), "1.5.0", str(split.new), f"{split.installer_launcher} {command}"):
        assert fragment in error
    assert "--allow-downgrade" in error

    with pytest.raises(SystemExit) as allowed:
        cli._dispatch_parsed_command(parser, parser.parse_args([command, "--allow-downgrade"]))

    assert allowed.value.code == 0
    assert ran == [command]
    assert "1.5.0" in capsys.readouterr().err


@pytest.mark.parametrize("argv,desktop", [([], False), (["start"], True)])
def test_a_supervisor_launch_of_an_older_install_is_warned_not_refused(
    split_launchers, monkeypatch, capsys, argv, desktop,
):
    split = split_launchers
    ran = []
    monkeypatch.setattr(vibe.upgrade, "current_generation", lambda: split.old)
    monkeypatch.setattr(cli, "cmd_vibe", lambda: ran.append("vibe") or 0)
    monkeypatch.setattr(cli, "cmd_start", lambda **_kwargs: ran.append("start") or 0)
    if desktop:
        monkeypatch.setenv(upgrade.DESKTOP_MANAGED_RUNTIME_ENV, "1")
    parser = cli.build_parser()

    with pytest.raises(SystemExit) as exc_info:
        cli._dispatch_parsed_command(parser, parser.parse_args(argv))

    assert exc_info.value.code == 0
    assert ran == [argv[0] if argv else "vibe"]
    error = capsys.readouterr().err
    assert "1.4.0" in error and "1.5.0" in error
    assert f"{split.installer_launcher} doctor repair stable-launchers" in error


def _record_status_generation(monkeypatch, old_launcher):
    """Observe the status decision once, without another process-table or filesystem read."""
    import psutil

    lookup, decide = upgrade.process_generation, upgrade.generation_downgrade
    cmdline, exe = psutil.Process.cmdline, psutil.Process.exe
    version, newest = upgrade.generation_version, upgrade.newest_launcher_selection
    seen = {
        "owner_pid": None, "cmdline": "not read", "old_path_matched": None, "generation": None,
        "process_version": "not read", "newest_version": "not read", "reason": "no generation decision",
    }

    def process_generation(pid):
        seen["owner_pid"] = pid

        def read_cmdline(process):
            if process.pid != pid:
                return cmdline(process)
            try:
                args = cmdline(process)
            except (psutil.Error, OSError) as exc:
                seen["cmdline"] = type(exc).__name__
                raise
            seen.update(cmdline="read", old_path_matched=any(arg.strip('"') == str(old_launcher) for arg in args))
            return args

        def read_exe(process):
            if process.pid != pid:
                return exe(process)
            try:
                return exe(process)
            except (psutil.Error, OSError) as exc:
                seen["exe_error"] = type(exc).__name__
                raise

        with patch.object(psutil.Process, "cmdline", read_cmdline), patch.object(psutil.Process, "exe", read_exe):
            generation = lookup(pid)
        seen["generation"] = generation.name if generation else None
        return generation

    def generation_downgrade(generation):
        def read_version(path):
            value = version(path)
            if path == generation and seen["process_version"] == "not read":
                seen["process_version"] = value
            return value

        def select(launchers):
            selection = newest(launchers)
            seen["newest_version"] = selection.version if selection else None
            seen["reason"] = "no unique newest" if selection is None else (
                "same generation" if selection.generation == generation else "newest did not outrank process"
            )
            return selection

        seen["reason"] = "no managed process generation" if generation is None else "unknown process version"
        with patch.object(upgrade, "generation_version", read_version), patch.object(upgrade, "newest_launcher_selection", select):
            result = decide(generation)
        if result is not None:
            seen["reason"] = "downgrade returned"
        return result

    monkeypatch.setattr(upgrade, "process_generation", process_generation)
    monkeypatch.setattr(upgrade, "generation_downgrade", generation_downgrade)
    return seen


def test_status_and_doctor_report_a_service_older_than_the_last_activation(split_launchers, monkeypatch):
    split = split_launchers
    old_launcher = split.old / "uv" / "tools" / "avibe-os" / "bin" / "vibe"
    with ready_child([*SLEEPER_ARGS, str(old_launcher)]) as service:
        monkeypatch.setattr(runtime, "service_instance_lock_available", lambda **kwargs: (False, service.pid))
        expected = {
            "generation": str(split.old),
            "version": "1.4.0",
            "activated_generation": str(split.new),
            "activated_version": "1.5.0",
            "launcher": str(split.installer_launcher),
        }

        with monkeypatch.context() as status_patch:
            decision = _record_status_generation(status_patch, old_launcher)
            status = json.loads(runtime.render_status(detect_extra_processes=False))
        items = cli._service_generation_items()

    assert status["service_owner_pid"] == service.pid
    if "generation_downgrade" not in status:
        pytest.fail(f"status omitted generation_downgrade: {decision}")
    assert status["generation_downgrade"] == expected
    assert [item["status"] for item in items] == ["warn"]
    assert "1.4.0" in items[0]["message"] and "1.5.0" in items[0]["message"]
    assert str(split.new) in items[0]["message"]
    assert f"{split.installer_launcher} restart" in items[0]["action"]
    assert items[0]["generation_downgrade"] == expected


def test_default_config_written(tmp_path, monkeypatch):
    monkeypatch.setattr(paths, "get_vibe_remote_dir", lambda: tmp_path / ".vibe_remote")
    runtime.ensure_dirs()
    config = runtime.ensure_config()
    assert config.mode == "self_host"
    assert (tmp_path / ".vibe_remote" / "config" / "config.json").exists()
    # A service or UI that starts before the CLI seeds the first-run config the
    # CLI would: no setup done and no IM platform enabled, not a phantom Slack.
    assert config.setup_completed is False
    assert config.platforms.enabled == []
    assert config.platforms.primary == "avibe"


def test_status_written(tmp_path, monkeypatch):
    monkeypatch.setattr(paths, "get_vibe_remote_dir", lambda: tmp_path / ".vibe_remote")
    runtime.ensure_dirs()
    runtime.write_status("running", detail="pid=123")
    payload = json.loads(paths.get_runtime_status_path().read_text(encoding="utf-8"))
    assert payload["state"] == "running"
    assert payload["detail"] == "pid=123"


@pytest.mark.parametrize("state", ["running", "starting", "stopped", "error", "degraded"])
@pytest.mark.parametrize("ok", [False, None, True], ids=["failed", "in-flight", "succeeded"])
def test_a_restart_record_survives_every_status_write(tmp_path, monkeypatch, state, ok):
    """Nothing about writing runtime status touches the restart record.

    The record is the restart subsystem's own account of its last job, and doctor
    reads it against live facts rather than against anything a status write
    remembered. Seeded across every outcome and every state a caller can write, so
    a status path added later inherits the assertion instead of needing its own.
    """

    monkeypatch.setattr(paths, "get_vibe_remote_dir", lambda: tmp_path / ".vibe_remote")
    runtime.ensure_dirs()
    restart_path = runtime.get_restart_status_path()
    payload = {"ok": ok, "state": "failed" if ok is False else "succeeded", "job_id": "job-1"}
    runtime.write_json(restart_path, payload)

    runtime.write_status(state, detail="pid=123")

    assert runtime.read_status()["state"] == state
    assert runtime.read_json(restart_path) == payload


def test_render_status_includes_restart_status(tmp_path, monkeypatch):
    monkeypatch.setattr(paths, "get_vibe_remote_dir", lambda: tmp_path / ".vibe_remote")
    runtime.ensure_dirs()
    runtime.write_status("running", detail="pid=123")
    runtime.write_json(
        runtime.get_restart_status_path(),
        {
            "ok": False,
            "state": "failed",
            "job_id": "job-1",
            "error": "start command timed out after 30 seconds",
        },
    )

    payload = json.loads(cli._render_status())

    assert payload["restart"]["ok"] is False
    assert payload["restart"]["state"] == "failed"
    assert payload["restart"]["job_id"] == "job-1"
    assert payload["restart"]["error"] == "start command timed out after 30 seconds"


def test_render_status_includes_internal_server_failure(tmp_path, monkeypatch):
    monkeypatch.setattr(paths, "get_vibe_remote_dir", lambda: tmp_path / ".vibe_remote")
    runtime.ensure_dirs()
    runtime.write_json(
        paths.get_internal_server_status_path(),
        {
            "state": "error",
            "error": "internal_server_unavailable",
            "detail": "internal dispatch socket owner mismatch",
        },
    )

    payload = json.loads(runtime.render_status(detect_extra_processes=False))

    assert payload["internal_server"] == {
        "state": "error",
        "error": "internal_server_unavailable",
        "detail": "internal dispatch socket owner mismatch",
    }


def test_render_status_does_not_report_a_ready_internal_server_without_a_service(tmp_path, monkeypatch):
    """A live "ready" with no service owner is stale, not a report.

    The internal server runs on the service process's loop and owns a socket
    that dies with it, so it cannot outlive its owner. A SIGKILL leaves no
    shutdown path to correct the file, which would otherwise make `vibe status`
    claim a ready internal server against a stopped service.
    """

    monkeypatch.setattr(paths, "get_vibe_remote_dir", lambda: tmp_path / ".vibe_remote")
    runtime.ensure_dirs()
    runtime.write_json(paths.get_internal_server_status_path(), {"state": "ready"})
    monkeypatch.setattr(runtime, "resolve_service_owner_pid", lambda include_starting=False: None)

    payload = json.loads(runtime.render_status(detect_extra_processes=False))

    assert payload["running"] is False
    assert payload["internal_server"] == {"state": "stopped", "stale": True}


def test_render_status_keeps_a_recorded_error_when_the_service_is_stopped(tmp_path, monkeypatch):
    monkeypatch.setattr(paths, "get_vibe_remote_dir", lambda: tmp_path / ".vibe_remote")
    runtime.ensure_dirs()
    runtime.write_json(
        paths.get_internal_server_status_path(),
        {"state": "error", "error": "internal_server_unavailable"},
    )
    monkeypatch.setattr(runtime, "resolve_service_owner_pid", lambda include_starting=False: None)

    payload = json.loads(runtime.render_status(detect_extra_processes=False))

    # A terminal state is why the service is gone; do not overwrite it.
    assert payload["internal_server"]["state"] == "error"
    assert "stale" not in payload["internal_server"]


def _age_status_record(seconds: float) -> None:
    """Backdate the persisted status by `seconds`, leaving everything else alone."""

    path = paths.get_runtime_status_path()
    status = runtime.read_json(path) or {}
    status["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - seconds))
    runtime.write_json(path, status)


def test_render_status_keeps_a_recent_starting_record_over_a_stopped_service(tmp_path, monkeypatch):
    """The window `starting` exists to cover, and it must still be covered.

    Between the spawn and the moment the child takes the instance lock nothing
    resolves as running. Reporting that window as `stopped` would make every
    healthy start look like a failure, so a resolved `stopped` does not overwrite
    a fresh `starting`.
    """

    monkeypatch.setattr(paths, "get_vibe_remote_dir", lambda: tmp_path / ".vibe_remote")
    runtime.ensure_dirs()
    runtime.write_status("starting", detail="waiting for service process", service_pid=4242)
    monkeypatch.setattr(runtime, "resolve_service_owner_pid", lambda include_starting=False: None)

    payload = json.loads(runtime.render_status(detect_extra_processes=False))

    assert payload["state"] == "starting"


def test_render_status_stops_believing_a_starting_record_that_outlived_its_start(tmp_path, monkeypatch):
    """`starting` is a claim about a process expected to arrive, so it expires.

    Unlike `setup` and `error`, which describe a machine deliberately not
    running, `starting` describes one in flight -- and a release that dies inside
    its own startup leaves that record behind with nothing coming to replace it.
    Believing it forever is how an instance with no service reports that it is
    coming up, for eight days. The deadline is `wait_for_service_ready`'s own:
    past the point where the waiter gives up, the record no longer describes a
    machine coming up.
    """

    monkeypatch.setattr(paths, "get_vibe_remote_dir", lambda: tmp_path / ".vibe_remote")
    runtime.ensure_dirs()
    runtime.write_status("starting", detail="waiting for service process", service_pid=4242)
    _age_status_record(runtime.SERVICE_SLOW_START_TIMEOUT_SECONDS + 30)
    monkeypatch.setattr(runtime, "resolve_service_owner_pid", lambda include_starting=False: None)

    payload = json.loads(runtime.render_status(detect_extra_processes=False))

    assert payload["state"] == "stopped"
    assert payload["running"] is False


def test_render_status_treats_an_undatable_starting_record_as_expired(tmp_path, monkeypatch):
    """An undatable `starting` that is believed lasts forever.

    Every status write stamps `updated_at`, so a record without a readable one
    cannot be dated at all -- and the whole point of the deadline is that this
    state must not be permanent. Defaulting the other way would restore the
    original bug through the one input the deadline cannot measure.
    """

    monkeypatch.setattr(paths, "get_vibe_remote_dir", lambda: tmp_path / ".vibe_remote")
    runtime.ensure_dirs()
    runtime.write_status("starting", detail="waiting for service process", service_pid=4242)
    status_path = paths.get_runtime_status_path()
    runtime.write_json(status_path, {**(runtime.read_json(status_path) or {}), "updated_at": "not a timestamp"})
    monkeypatch.setattr(runtime, "resolve_service_owner_pid", lambda include_starting=False: None)

    payload = json.loads(runtime.render_status(detect_extra_processes=False))

    assert payload["state"] == "stopped"


def test_render_status_reports_degraded_show_checkpoints_without_git(monkeypatch):
    monkeypatch.setattr("core.git_binary.resolve_git", lambda: None)

    payload = json.loads(runtime.render_status(detect_extra_processes=False))

    assert payload["show_git_checkpoints"] == "degraded: Git checkpoint service unavailable"


def test_doctor_reports_degraded_show_checkpoints_without_git(monkeypatch):
    monkeypatch.setattr("core.git_binary.resolve_git", lambda: None)

    assert cli._show_git_checkpoint_items() == [
        {
            "status": "warn",
            "message": "Show Page checkpointing is degraded because Git is unavailable",
            "code": "runtime.show_git_unavailable",
        }
    ]


def test_doctor_lists_stored_cron_tasks_with_numeric_weekdays(monkeypatch):
    """Tasks written before numeric weekdays were refused still fire a day off intent."""
    assert cli._scheduled_task_weekday_items() == []

    store = core.scheduled_tasks.ScheduledTaskStore()
    for cron in ("0 7 * * 6", "0 9 * * mon-fri", "0 * * * *"):
        store.add_task(
            session_key="slack::channel::C123",
            prompt="hello",
            schedule_type="cron",
            cron=cron,
            timezone_name="UTC",
        )

    [item] = cli._scheduled_task_weekday_items()

    assert item["status"] == "warn"
    assert item["code"] == "runtime.cron_numeric_weekday"
    assert [task["cron"] for task in item["tasks"]] == ["0 7 * * 6"]
    assert "0 7 * * 6" in item["message"]


def test_doctor_surfaces_configuration_recovery_warnings(monkeypatch, tmp_path):
    config_path = tmp_path / "config.json"
    config_path.write_text("{}", encoding="utf-8")
    doctor_path = tmp_path / "doctor.json"
    warning = "Recovered invalid config section 'platforms': sk-leaked-platform-token"
    config = v2_config.V2Config.default()
    config.language = "zh"
    config.load_warnings = (warning,)

    monkeypatch.setattr(paths, "get_config_path", lambda: config_path)
    monkeypatch.setattr(paths, "get_runtime_doctor_path", lambda: doctor_path)
    monkeypatch.setattr(v2_config.V2Config, "load", lambda _path: config)
    monkeypatch.setattr(cli, "_home_migration_items", lambda **_kwargs: [])
    monkeypatch.setattr(cli, "_service_lifecycle_items", lambda **_kwargs: [])
    monkeypatch.setattr(cli, "_service_install_family_items", lambda **_kwargs: [])
    monkeypatch.setattr(cli, "_restart_state_items", lambda **_kwargs: [])
    monkeypatch.setattr(cli, "_runtime_architecture_items", lambda **_kwargs: [])
    monkeypatch.setattr(cli, "_show_git_checkpoint_items", lambda **_kwargs: [])
    monkeypatch.setattr(cli, "_managed_dependencies_doctor_items", lambda **_kwargs: [])
    monkeypatch.setattr(cli, "_show_runtime_doctor_items", lambda **_kwargs: [])
    monkeypatch.setattr(cli, "_local_cli_installation_items", lambda **_kwargs: [])
    monkeypatch.setattr(vibe.api, "detect_cli", lambda _path, _backend: {"found": False, "path": None, "status": "missing"})

    result = cli._doctor(language="zh")

    recovery_item = next(
        item for group in result["groups"] for item in group["items"] if item.get("code") == "config.recovery"
    )
    assert recovery_item["status"] == "warn"
    assert recovery_item["code"] == "config.recovery"
    assert recovery_item["message"] != warning
    assert recovery_item["action"] == cli.i18n_t("error.configRecovery.action", "zh")
    assert "sk-leaked-platform-token" not in json.dumps(result)
    assert result["summary"]["warn"] >= 1


def test_status_and_doctor_use_running_checkpoint_service_state(monkeypatch):
    monkeypatch.setattr(runtime, "resolve_service_owner_pid", lambda **_kwargs: fake_pid())
    monkeypatch.setattr("core.show_git.show_git_checkpointing_active", lambda: False)
    monkeypatch.setattr("core.git_binary.resolve_git", lambda: object())

    payload = json.loads(runtime.render_status(detect_extra_processes=False))

    assert payload["show_git_checkpoints"] == "degraded: Git checkpoint service unavailable"
    assert cli._show_git_checkpoint_items()[0]["code"] == "runtime.show_git_unavailable"


def test_stop_process_handles_missing_pid(tmp_path, monkeypatch):
    monkeypatch.setattr(paths, "get_vibe_remote_dir", lambda: tmp_path / ".vibe_remote")
    runtime.ensure_dirs()
    assert runtime.stop_process(paths.get_runtime_pid_path()) is False


def test_pid_alive_returns_true_on_permission_error(monkeypatch):
    monkeypatch.setattr(runtime.os, "name", "posix", raising=False)

    def _raise_permission(_pid, _sig):
        raise PermissionError()

    monkeypatch.setattr(runtime.os, "kill", _raise_permission)

    assert runtime.pid_alive(12345) is True


def test_pid_alive_returns_false_for_zombie_process(monkeypatch):
    monkeypatch.setattr(runtime.os, "name", "posix", raising=False)
    monkeypatch.setattr(runtime.os, "kill", lambda _pid, _sig: None)

    class ZombieProcess:
        def __init__(self, pid):
            self.pid = pid

        def status(self):
            return runtime.psutil.STATUS_ZOMBIE

    monkeypatch.setattr(runtime.psutil, "Process", ZombieProcess)

    assert runtime.pid_alive(12345) is False


def test_write_json_is_atomic_and_concurrency_safe(tmp_path):
    # write_json must use a unique temp per call so concurrent in-process writers
    # (e.g. overlapping threadpool-dispatched control requests) never collide on a
    # shared temp file, and must never leave the target half-written or temps behind.
    target = tmp_path / "status.json"
    errors: list[Exception] = []

    def hammer(worker: int) -> None:
        try:
            for i in range(50):
                runtime.write_json(target, {"worker": worker, "i": i})
        except Exception as exc:  # noqa: BLE001 - surface any write race to the assert
            errors.append(exc)

    threads = [threading.Thread(target=hammer, args=(w,)) for w in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert not errors
    # Target is always a complete JSON document, never a partial write.
    assert isinstance(json.loads(target.read_text(encoding="utf-8")), dict)
    # No leftover temp files in the directory.
    assert list(tmp_path.glob(".status.json.*.tmp")) == []
    assert [p for p in tmp_path.iterdir() if p.name != "status.json"] == []


def test_pid_alive_delegates_to_windows_probe(monkeypatch):
    monkeypatch.setattr(runtime.os, "name", "nt", raising=False)
    monkeypatch.setattr(runtime, "_pid_alive_windows", lambda pid: pid == 4321)

    assert runtime.pid_alive(4321) is True
    assert runtime.pid_alive(1234) is False


def test_cli_pid_alive_reuses_runtime_impl(monkeypatch):
    monkeypatch.setattr(runtime, "pid_alive", lambda pid: pid == 99)

    assert cli._pid_alive(99) is True
    assert cli._pid_alive(100) is False


def test_stop_process_delegates_to_windows_terminator(tmp_path, monkeypatch):
    pid_path = tmp_path / "service.pid"
    pid_path.write_text("4321", encoding="utf-8")

    # Only the runtime's termination dispatch is Windows here. The temporary
    # pid files and their advisory lock still use the host filesystem.
    monkeypatch.setattr(runtime, "os", SimpleNamespace(name="nt", fstat=os.fstat))
    monkeypatch.setattr(runtime, "pid_alive", lambda pid: pid == 4321)
    monkeypatch.setattr(runtime, "_runtime_stop_target", lambda *_: object())
    monkeypatch.setattr(runtime, "_terminate_process_windows", lambda pid, **kwargs: pid == 4321)

    assert runtime.stop_process(pid_path, part="service") is True
    assert not pid_path.exists()


def test_stop_process_preserves_pidfile_when_stop_fails(tmp_path, monkeypatch):
    pid_path = tmp_path / "service.pid"
    pid_path.write_text("12345", encoding="utf-8")

    monkeypatch.setattr(runtime, "pid_alive", lambda pid: pid == 12345)
    monkeypatch.setattr(runtime, "_runtime_stop_target", lambda *_: object())
    monkeypatch.setattr(runtime, "stop_pid", lambda pid, **kwargs: False)

    assert runtime.stop_process(pid_path) is False
    assert pid_path.exists()
    assert pid_path.read_text(encoding="utf-8") == "12345"


def test_stop_pid_reports_failure_when_sigkill_does_not_terminate(monkeypatch):
    # stop_pid logs its target's command line, which a literal pid reads off a real process.
    pid = fake_pid()
    monkeypatch.setattr(runtime.os, "name", "posix", raising=False)
    monkeypatch.setattr(runtime, "pid_alive", lambda pid: True)
    monkeypatch.setattr(runtime, "write_shutdown_intent", lambda *args, **kwargs: None)
    monkeypatch.setattr(runtime.time, "sleep", lambda _seconds: None)
    calls = []

    def _kill(pid, sig):
        calls.append((pid, sig))

    monkeypatch.setattr(runtime.os, "kill", _kill)

    assert runtime.stop_pid(pid, timeout=0) is False
    assert calls == [(pid, signal.SIGTERM), (pid, signal.SIGKILL)]


def test_cli_stop_process_reuses_runtime_impl(tmp_path, monkeypatch):
    pid_path = tmp_path / "service.pid"
    pid_path.write_text("123", encoding="utf-8")
    monkeypatch.setattr(runtime, "stop_process", lambda path: path == pid_path)

    assert cli._stop_process(pid_path) is True


def test_cli_stop_opencode_server_stops_every_recorded_generation(tmp_path, monkeypatch):
    from modules.agents.opencode import server as opencode_server

    records = tmp_path / "generations"
    records.mkdir()
    monkeypatch.setattr(opencode_server, "generation_records_dir", lambda: records)
    monkeypatch.setattr(paths, "get_logs_dir", lambda: tmp_path)
    first, second, legacy_pid = fake_pid(1), fake_pid(2), fake_pid(3)
    for generation_id, pid, port in (("ocg_a", first, 50001), ("ocg_b", second, 50002)):
        (records / f"{generation_id}.json").write_text(
            json.dumps({"generation_id": generation_id, "pid": pid, "port": port, "process_created_at": 7.0}),
            encoding="utf-8",
        )
    # A server a release before generations recorded, in its released shape.
    legacy = tmp_path / "opencode_server.json"
    legacy.write_text(json.dumps({"pid": legacy_pid, "port": 4096}), encoding="utf-8")
    ports = {first: 50001, second: 50002, legacy_pid: 4096}
    monkeypatch.setattr(runtime, "pid_alive", lambda pid: pid in ports)
    monkeypatch.setattr(runtime, "process_create_time", lambda pid: 7.0)
    monkeypatch.setattr(
        runtime, "get_process_command", lambda pid: f"C:\\opencode.exe serve --port={ports[pid]}"
    )
    stopped: list[int] = []
    monkeypatch.setattr(
        opencode_server, "terminate_pid_tree_sync", lambda pid, timeout=5: stopped.append(pid) or True
    )

    assert cli._stop_opencode_server() is True
    assert sorted(stopped) == [first, second, legacy_pid]
    assert list(records.iterdir()) == []
    assert not legacy.exists()


# A server that starts its tool the way OpenCode's shell tool does (detached, so
# setsid): the tool leads its own session, out of reach of a signal to the server.
# The tool names the test's tmp_path, which keeps the orphan it becomes on master
# signalable for cleanup under the test signal guard.
_SERVER_WITH_DETACHED_TOOL = """
import subprocess, sys
tool = subprocess.Popen(["/bin/sh", "-c", "while :; do sleep 1; done", "tool", sys.argv[1]], start_new_session=True)
print(tool.pid, flush=True)
tool.wait()
"""


@pytest.mark.skipif(os.name == "nt", reason="POSIX sessions and process groups")
def test_cli_stop_fallback_stops_tool_commands_with_the_opencode_server(tmp_path, monkeypatch):
    # `vibe stop` and /api/control fall back to this path when the service's
    # own teardown did not stop OpenCode. Stopping only the server pid left the
    # running tool command behind, still executing after the stop.
    import psutil

    server = subprocess.Popen(
        [sys.executable, "-c", _SERVER_WITH_DETACHED_TOOL, str(tmp_path)],
        stdout=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    tool_pid = None
    try:
        tool_pid = int(server.stdout.readline())
        tool = psutil.Process(tool_pid)
        assert os.getsid(tool_pid) == tool_pid != os.getsid(server.pid)
        # Reap the server when it exits, as its real parent would.
        threading.Thread(target=server.wait, daemon=True).start()
        pid_file = tmp_path / "opencode_server.json"
        pid_file.write_text(json.dumps({"pid": server.pid}), encoding="utf-8")
        monkeypatch.setattr(paths, "get_logs_dir", lambda: tmp_path)
        monkeypatch.setattr(
            runtime,
            "get_process_command",
            lambda pid: "opencode serve --hostname=127.0.0.1 --port=4096" if pid == server.pid else "",
        )

        assert cli._stop_opencode_server() is True

        assert not pid_file.exists()
        try:
            assert not tool.is_running() or tool.status() == psutil.STATUS_ZOMBIE
        except psutil.NoSuchProcess:
            pass
    finally:
        if tool_pid is not None:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(tool_pid, signal.SIGKILL)
        if server.poll() is None:
            server.kill()
        server.wait(timeout=5)
        server.stdout.close()


@pytest.mark.parametrize("handed_over", [False, True])
def test_cmd_restart_schedules_delayed_restart(monkeypatch, capsys, handed_over):
    scheduled = {}
    stop_called = []
    start_called = []
    # What the scheduler returns when the running service seeded the job.
    job = {"job_id": "job123", **({"handed_over": True} if handed_over else {})}

    monkeypatch.setattr(cli, "cache_running_vibe_path", lambda: "/usr/local/bin/vibe")
    monkeypatch.setattr(
        vibe.api,
        "schedule_restart",
        lambda **kwargs: scheduled.update(kwargs) or job,
        raising=False,
    )
    monkeypatch.setattr(vibe.restart_supervisor, "schedule_restart", lambda **kwargs: scheduled.update(kwargs) or job)
    monkeypatch.setattr(cli, "cmd_stop", lambda: stop_called.append(True))
    monkeypatch.setattr(cli, "cmd_vibe", lambda: start_called.append(True))

    assert cli._cmd_restart_with_delay(60) == 0
    assert scheduled == {
        "delay_seconds": 60,
        "vibe_path": "/usr/local/bin/vibe",
        "trigger": "cli",
    }
    assert stop_called == []
    assert start_called == []

    output = capsys.readouterr().out
    assert "Restart scheduled in 1 minute." in output
    assert "Job ID: job123" in output
    assert ("The running Avibe, which is in this Mac's desktop session, performs the restart." in output) is handed_over
    assert "restart supervisor will run in the background" in output


def test_cmd_restart_schedules_delayed_restart_without_cached_vibe(monkeypatch):
    scheduled = {}

    monkeypatch.setattr(cli, "cache_running_vibe_path", lambda: None)
    monkeypatch.setattr(vibe.restart_supervisor, "schedule_restart", lambda **kwargs: scheduled.update(kwargs) or {"job_id": "job456"})

    assert cli._cmd_restart_with_delay(5) == 0
    assert scheduled == {
        "delay_seconds": 5,
        "vibe_path": None,
        "trigger": "cli",
    }


def test_cmd_restart_schedules_supervisor_by_default(monkeypatch):
    calls = []

    monkeypatch.setattr(cli, "cache_running_vibe_path", lambda: "/usr/local/bin/vibe")
    monkeypatch.setattr(vibe.restart_supervisor, "schedule_restart", lambda **kwargs: calls.append(kwargs) or {"job_id": "job789"})

    assert cli._cmd_restart_with_delay(0) == 0
    assert calls == [{"delay_seconds": 0.0, "vibe_path": "/usr/local/bin/vibe", "trigger": "cli"}]


@pytest.mark.skipif(os.name == "nt", reason="POSIX command substitution")
@pytest.mark.parametrize("catalog_available", [True, False])
def test_agent_message_backticks_cannot_stop_its_own_home(tmp_path, monkeypatch, configured_service_lock, catalog_available):
    from core.caller_context import caller_env_for_platform_payload
    from core.managed_skills import managed_skill_environment

    if not catalog_available:
        monkeypatch.setenv("AVIBE_BUILTIN_SKILLS_ROOT", "")
    caller = caller_env_for_platform_payload({"agent_session_target": {"id": "ses123", "agent_backend": "vibey"}})
    # No installed CLI on PATH. Dispatch the real command, replacing the entire destructive step.
    script = """
from pathlib import Path
from vibe import cli
def record_stop(**kwargs):
    Path('stopped').touch()
    return 0
cli._execute_home_stop = record_stop
cli.main()
"""
    result = subprocess.run(
        ["/bin/sh", "-c", 'vibe() { "$PYTHON" -c "$SCRIPT" "$@"; }; message="Mention `vibe stop` here"'],
        cwd=tmp_path,
        env={
            **os.environ, **caller, **managed_skill_environment(tmp_path),
            "PATH": str(tmp_path), "PYTHON": sys.executable, "SCRIPT": script,
            "PYTHONPATH": str(Path(__file__).resolve().parents[1]),
        },
        capture_output=True, text=True, timeout=30,
    )
    assert not (tmp_path / "stopped").exists()
    assert result.returncode == 3, result.stderr
    assert result.stdout == ""
    assert result.stderr == (
        "Not stopped: this shell belongs to an Agent Session (ses123). "
        "Avibe is stopped by its user, from their own terminal, the tray or the app.\n"
    )


def test_stop_targets_the_agent_home_not_a_shared_session_name(tmp_path, monkeypatch, sqlite_db_factory, capsys):
    from storage.agent_session_rows import create_agent_session_row
    from storage.db import sqlite_engine_scope

    monkeypatch.setenv("AVIBE_HOME", str(tmp_path / "target"))
    home = paths.get_vibe_remote_dir()
    # Explicit fixture path: a default SQLite lookup opts this entire module into eager home seeding.
    db = sqlite_db_factory(home / "state" / "vibe.sqlite")
    with sqlite_engine_scope(db) as engine, engine.begin() as conn:
        create_agent_session_row(
            conn, session_id="ses_main", scope_id=None, session_anchor=None,
            agent_backend="vibey", workdir=str(tmp_path),
        )

    stops = []
    monkeypatch.setattr(cli, "_execute_home_stop", lambda **kw: stops.append(paths.get_vibe_remote_dir()) or 0)
    monkeypatch.setenv("AVIBE_BUILTIN_SKILLS_ROOT", str(home / "builtin-skills"))
    assert cli.cmd_stop() == 0  # A terminal with no caller Session.
    monkeypatch.setenv("AVIBE_SESSION_ID", "ses_main")
    assert cli.cmd_stop() == 3
    assert "Agent Session (ses_main)" in capsys.readouterr().err

    # Even a guest with its own ses_main is not this caller's instance.
    monkeypatch.setenv("AVIBE_BUILTIN_SKILLS_ROOT", str(tmp_path / "source" / "builtin-skills"))
    assert cli.cmd_stop() == 0
    monkeypatch.setenv("AVIBE_BUILTIN_SKILLS_ROOT", "")  # No catalog: a copied row alone proves nothing.
    assert cli.cmd_stop() == 0
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path / "empty"))
    # Isolate the new check: Desktop's own target probe can initialize runtime directories.
    monkeypatch.setattr(runtime, "desktop_managed_target_state", lambda **kw: "absent")
    assert cli.cmd_stop() == 0
    assert not paths.get_vibe_remote_dir().exists()
    assert stops == [home, home, home, paths.get_vibe_remote_dir()]


def test_cmd_stop_ignores_absent_services(monkeypatch):
    status = []

    monkeypatch.setattr(cli, "_pid_file_points_to_live_process", lambda path: False)
    monkeypatch.setattr(runtime, "stop_service", lambda **kwargs: False)
    monkeypatch.setattr(runtime, "stop_ui", lambda **kwargs: False)
    monkeypatch.setattr(cli, "_stop_opencode_server", lambda *args: False)
    monkeypatch.setattr(cli, "_write_status", lambda state, detail=None: status.append((state, detail)))

    assert cli.cmd_stop() == 0
    assert status == [("stopped", None)]


def test_cmd_stop_fails_when_live_service_survives(monkeypatch, capsys):
    status = []
    service_pid = paths.get_runtime_pid_path()

    monkeypatch.setattr(cli, "_pid_file_points_to_live_process", lambda path: path == service_pid)
    monkeypatch.setattr(runtime, "stop_service", lambda **kwargs: False)
    monkeypatch.setattr(runtime, "stop_ui", lambda **kwargs: False)
    monkeypatch.setattr(cli, "_stop_opencode_server", lambda *args: False)
    monkeypatch.setattr(cli, "_write_status", lambda state, detail=None: status.append((state, detail)))

    assert cli.cmd_stop() == 2
    assert status == [("error", "service stop failed")]
    assert "Avibe service did not stop" in capsys.readouterr().err


def test_cmd_stop_fails_when_lock_owner_survives_without_pidfile(monkeypatch, capsys):
    status = []

    monkeypatch.setattr(vibe.runtime, "resolve_service_owner_pid", lambda include_starting=False: fake_pid())
    monkeypatch.setattr(vibe.runtime, "ui_pid_file_points_to_running_ui", lambda: False)
    monkeypatch.setattr(runtime, "stop_service", lambda **kwargs: False)
    monkeypatch.setattr(runtime, "stop_ui", lambda **kwargs: False)
    monkeypatch.setattr(cli, "_stop_opencode_server", lambda *args: False)
    monkeypatch.setattr(cli, "_write_status", lambda state, detail=None: status.append((state, detail)))

    assert cli.cmd_stop() == 2
    assert status == [("error", "service stop failed")]
    assert "Avibe service did not stop" in capsys.readouterr().err


def test_cmd_vibe_uses_start_compatibility_default(monkeypatch):
    calls = []

    monkeypatch.setattr(cli, "cmd_start", lambda: calls.append("start") or 0)

    assert cli.cmd_vibe() == 0

    assert calls == ["start"]


@pytest.fixture
def uv_architecture_check(monkeypatch, tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    uv = Path.home() / ".local" / "bin" / "uv"
    uv.parent.mkdir(parents=True, exist_ok=True)
    uv.touch()
    uv.chmod(0o755)
    monkeypatch.setenv("PATH", str(bin_dir))
    monkeypatch.delenv("AVIBE_DESKTOP_MANAGED_RUNTIME", raising=False)
    monkeypatch.setattr(sys, "executable", str(tmp_path / "uv/tools/avibe-os/bin/python"))
    monkeypatch.setattr(cli, "_is_apple_silicon_host", lambda: True)
    monkeypatch.setattr(cli.platform, "machine", lambda: "arm64")
    return str(uv)


def test_runtime_architecture_items_warn_for_x86_uv_on_apple_silicon(monkeypatch, uv_architecture_check):
    calls = []

    monkeypatch.setattr(
        cli,
        "_binary_architecture",
        lambda path: calls.append(path) or "Mach-O 64-bit executable x86_64",
    )

    items = cli._runtime_architecture_items()

    assert calls == [uv_architecture_check]
    assert any(item["status"] == "warn" and "uv architecture: x86_64" in item["message"] for item in items)
    assert any(item["status"] == "pass" and "Python runtime architecture: arm64" in item["message"] for item in items)


def test_runtime_architecture_items_warn_for_x86_python_on_apple_silicon(monkeypatch):
    monkeypatch.setattr(cli, "_is_apple_silicon_host", lambda: True)
    monkeypatch.setattr(cli.platform, "machine", lambda: "x86_64")
    monkeypatch.setattr(cli.shutil, "which", lambda binary: None)

    items = cli._runtime_architecture_items()

    assert any(
        item["status"] == "warn" and item.get("action") == "Reinstall Avibe with native arm64 uv/Python"
        for item in items
    )


def test_runtime_architecture_items_warn_for_unknown_uv_on_apple_silicon(monkeypatch, uv_architecture_check):
    monkeypatch.setattr(cli, "_binary_architecture", lambda path: "POSIX shell script")

    items = cli._runtime_architecture_items()

    assert any(
        item["status"] == "warn"
        and "uv architecture: unknown" in item["message"]
        and item.get("action") == "Check whether this uv wrapper launches native arm64 uv"
        for item in items
    )


def test_runtime_architecture_items_pass_for_arm64e_universal_uv_on_apple_silicon(monkeypatch, uv_architecture_check):
    monkeypatch.setattr(
        cli,
        "_binary_architecture",
        lambda path: "Mach-O universal binary with 2 architectures: [x86_64] [arm64e]",
    )

    items = cli._runtime_architecture_items()

    assert any(item["status"] == "pass" and "uv architecture: arm64" in item["message"] for item in items)


def test_binary_architecture_follows_uv_symlink(tmp_path, monkeypatch):
    uv_target = tmp_path / "Cellar" / "uv" / "bin" / "uv"
    uv_target.parent.mkdir(parents=True)
    uv_target.write_text("#!/bin/sh\n", encoding="utf-8")
    uv_link = tmp_path / "bin" / "uv"
    uv_link.parent.mkdir()
    uv_link.symlink_to(uv_target)
    calls = []

    def fake_run(command, **kwargs):
        calls.append(command)
        return SimpleNamespace(stdout=f"{uv_target}: Mach-O 64-bit executable arm64\n", stderr="")

    monkeypatch.setattr(cli.subprocess, "run", fake_run)

    output = cli._binary_architecture(str(uv_link))

    assert output and "arm64" in output
    assert calls == [["file", "-b", str(uv_target)]]


def test_binary_architecture_omits_path_prefix_before_token_parsing(tmp_path, monkeypatch):
    uv_path = tmp_path / "arm64-prefix" / "uv"
    uv_path.parent.mkdir(parents=True)
    uv_path.write_text("#!/bin/sh\n", encoding="utf-8")

    def fake_run(command, **kwargs):
        return SimpleNamespace(stdout="Mach-O 64-bit executable x86_64\n", stderr="")

    monkeypatch.setattr(cli.subprocess, "run", fake_run)

    output = cli._binary_architecture(str(uv_path))

    assert cli._architecture_token(output) == "x86_64"


def _no_live_runtime_processes(monkeypatch):
    """Keep cmd_start's process-reuse probes off the developer's real state."""

    monkeypatch.setattr(vibe.runtime, "resolve_service_owner_pid", lambda **kwargs: None)


#: Captured at import, before any test replaces it, for the tests that drive
#: the real UI start underneath an otherwise stubbed `cmd_start`.
_REAL_START_UI = runtime.start_ui
_REAL_HAS_SCREEN, _REAL_PLATFORM = cli._has_screen, sys.platform
_REAL_STOP_UI = runtime.stop_ui
_REAL_START_SERVICE = runtime.start_service


def _fake_start_result(pid, kwargs, *, reused=False):
    start_info = kwargs.get("start_info")
    if start_info is not None:
        start_info.pid = pid
        start_info.reused = reused
    return pid


@pytest.fixture
def start_runtime(monkeypatch):
    service_path = paths.get_runtime_pid_path()
    ui_path = paths.get_runtime_ui_pid_path()
    service_path.parent.mkdir(parents=True, exist_ok=True)
    process_times = {1234: 1789010100.1235, 5678: 1789010100.4565, 9012: 1789010100.7895}
    spawned = []
    opened = []
    stopped = []

    def fake_process(pid):
        return SimpleNamespace(create_time=lambda: process_times[pid])

    # Both stand in for the spawn primitives, so both honour their contract:
    # the child is recorded and captured before it is returned.
    def spawn_service(*args, hand_over, **kwargs):
        spawned.append("service")
        process = SimpleNamespace(pid=1234, poll=lambda: None)
        hand_over(process)
        return process

    def spawn_ui(args, pid_path, *logs, start_info=None, env=None, **kwargs):
        spawned.append("ui")
        pid_path.write_text("5678", encoding="utf-8")
        if start_info is not None:
            start_info.capture(5678, reused=False)
        if env and (result_path := env.get("AVIBE_UI_BIND_RESULT_PATH")):
            Path(result_path).write_text("listening", encoding="ascii")
        return 5678

    monkeypatch.setattr(cli, "_guard_cli_default_state_migration", lambda: None)
    monkeypatch.setattr(cli, "_handover_superseded_desktop_runtime", lambda **kwargs: 0)
    monkeypatch.setattr(cli, "_ensure_config", lambda: SimpleNamespace(
        has_configured_platform_credentials=lambda: True,
        ui=SimpleNamespace(setup_host="127.0.0.1", setup_port=5123, open_browser=True),
    ))
    monkeypatch.setattr(cli, "_write_status", lambda *args: None)
    monkeypatch.setattr(cli, "_has_screen", lambda: True)
    monkeypatch.setattr(cli, "_open_browser", lambda url: opened.append(url) or True)
    monkeypatch.setattr(runtime, "write_status", lambda *args: None)
    monkeypatch.setattr(runtime, "effective_ui_bind_host", lambda config: "127.0.0.1")
    monkeypatch.setattr(runtime, "_SERVICE_START_PROCESSES", {})
    monkeypatch.setattr(runtime, "pid_alive", lambda pid: pid in process_times)
    monkeypatch.setattr(runtime.psutil, "Process", fake_process)
    monkeypatch.setattr(runtime, "_pid_mismatches_service", lambda pid: False)
    monkeypatch.setattr(runtime, "_pid_matches_ui_server", lambda pid: True)
    monkeypatch.setattr(runtime, "ui_server_compatible", lambda host, port: True)
    monkeypatch.setattr(runtime, "service_pid_recorded", lambda pid: True)
    monkeypatch.setattr(runtime, "wait_for_service_ready", lambda pid, timeout: pid)
    monkeypatch.setattr(runtime, "service_instance_lock_available", lambda **kwargs: (True, None))
    monkeypatch.setattr(runtime, "extra_service_process_pids", lambda **kwargs: [])
    monkeypatch.setattr(runtime, "maybe_systemd_scope_prefix", lambda: [])
    monkeypatch.setattr(runtime, "wait_for_service_pid", lambda pid, timeout: True)
    monkeypatch.setattr(runtime, "wait_for_ui_server", lambda host, port: True)
    monkeypatch.setattr(runtime, "_wait_for_ui_and_service", lambda *_a: True)
    monkeypatch.setattr(runtime, "spawn_service_background_process", spawn_service)
    monkeypatch.setattr(runtime, "spawn_background", spawn_ui)
    # A failed start rolls back the UI and then the service it spawned. The
    # real stops act on the process table, where the fake pids above can name
    # someone else's live process: the real stop_ui() would signal pid 5678.
    # Record both calls instead of making them.
    monkeypatch.setattr(runtime, "stop_ui", lambda **kwargs: stopped.append("stop_ui") or True)
    monkeypatch.setattr(runtime, "stop_service", lambda **kwargs: stopped.append("stop_service") or True)
    return SimpleNamespace(
        service_path=service_path, ui_path=ui_path, spawned=spawned, opened=opened, stopped=stopped,
    )


@pytest.mark.parametrize("reused", [False, True])
@pytest.mark.parametrize("open_browser", [None, False])
def test_cmd_start_reports_the_web_ui_whether_it_spawned_or_reused_the_runtime(
    monkeypatch, capsys, start_runtime, reused, open_browser,
):
    from core import program_layer

    ready = []
    monkeypatch.setattr(program_layer.ProgramLayers, "started", lambda self: ready.append(True))
    if reused:
        start_runtime.service_path.write_text("1234", encoding="utf-8")
        start_runtime.ui_path.write_text("5678", encoding="utf-8")
    monkeypatch.setattr(runtime, "resolve_service_owner_pid", lambda **kwargs: None if reused else 1234)

    assert cli.cmd_start(open_browser=open_browser) == 0
    assert ready == [True]  # The loader counted this start of a layer, whoever started the service.

    output = capsys.readouterr().out
    assert start_runtime.spawned == ([] if reused else ["service", "ui"])
    assert bool(start_runtime.opened) == (open_browser is None)
    assert output == (
        "Web UI:\n  http://127.0.0.1:5123\n\n"
        "Want to open this Web UI from another device?\n"
        "  Run: vibe remote login\n"
        "  It prints a link. Sign in there and choose a name.\n\n"
    )


@pytest.mark.parametrize("answers,ready,page,said", [
    ([True], True, None, None), ([False, True], True, None, None), ([False, False], True, "not_answering", "not_answering"),
    ([False, False], True, "not_running", "not_running"), ([False, False], True, "running", "still starting"),
    ([False], False, None, "still starting"), ([None], False, None, "still starting")])
@pytest.mark.parametrize("migrating", [True, False])
def test_cmd_start_says_what_does_not_answer(monkeypatch, capsys, start_runtime, answers, ready, page, said, migrating):
    left, waited = list(answers), []
    monkeypatch.setattr(runtime, "resolve_service_owner_pid", lambda **kwargs: 1234)
    monkeypatch.setattr(runtime, "wait_for_service_ready", lambda pid, timeout: pid if ready else None)
    monkeypatch.setattr(runtime, "service_instance_migrating", lambda _pid: migrating)
    monkeypatch.setattr(runtime, "_wait_for_ui_and_service", lambda *how, **_limit: waited.append(how) or left.pop(0))
    monkeypatch.setattr(remote_access, "avibe_state", lambda **_how: page)

    assert cli.cmd_start(open_browser=False) == 0

    assert waited == [(5678, 1234, "127.0.0.1", 5123)] * len(answers) and not left  # The page is ready only with the service.
    shown = capsys.readouterr()
    still = {"still starting": "Avibe: still starting. If this lasts, run: vibe restart"}
    assert shown.err == ({**cli._AVIBE_BEHIND, **still}[said] + "\n" if said else "")
    assert ("updating its database" in shown.out) is (migrating and answers[0] is False)


@pytest.mark.parametrize("ends", ["it answers", "the page", "the service", "neither"])
def test_a_page_and_its_service_are_waited_for_while_both_live(monkeypatch, ends):
    asked, alive = [], {1: ends != "the page", 2: ends != "the service"}
    monkeypatch.setattr(runtime, "ui_server_healthy", lambda *_how: asked.append(1) or (ends == "it answers" and len(asked) == 3))
    monkeypatch.setattr(runtime, "pid_alive", alive.get)

    assert runtime._wait_for_ui_and_service(1, 2, "127.0.0.1", 5123, timeout=0.5) is (ends == "it answers")
    assert len(asked) == {"it answers": 3, "the page": 1, "the service": 1}.get(ends, len(asked)) and (ends != "neither" or len(asked) > 3)


@pytest.mark.parametrize("platform,environment,screen", [
    ("linux", {}, False), ("linux", {"DISPLAY": ":0"}, True), ("linux", {"WAYLAND_DISPLAY": "wayland-0"}, True),
    ("linux", {"WSL_DISTRO_NAME": "Ubuntu"}, True), ("linux", {"BROWSER": "/vscode/browser.sh"}, True), ("linux", {"DISPLAY": ":10", "SSH_CONNECTION": "a b"}, False),
    ("darwin", {}, True), ("darwin", {"SSH_TTY": "/dev/ttys1"}, False), ("win32", {}, True)])
def test_a_browser_is_opened_only_where_one_can_open(monkeypatch, capsys, start_runtime, platform, environment, screen):
    for name in ("DISPLAY", "WAYLAND_DISPLAY", "WSL_DISTRO_NAME", "BROWSER", "SSH_CONNECTION", "SSH_CLIENT", "SSH_TTY"):
        monkeypatch.delenv(name, raising=False)
    for name, value in environment.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(cli, "_has_screen", _REAL_HAS_SCREEN)
    monkeypatch.setattr(cli.sys, "platform", platform)
    assert cli._has_screen() is screen

    monkeypatch.setattr(cli, "_has_screen", lambda: screen)
    monkeypatch.setattr(cli, "_open_browser", lambda _url: False)
    monkeypatch.setattr(runtime, "resolve_service_owner_pid", lambda **kwargs: 1234)
    monkeypatch.setattr(cli.sys, "platform", _REAL_PLATFORM)
    assert cli.cmd_start(show_local_address=screen) == 0
    said = capsys.readouterr().out
    assert ("Could not auto-open a browser" in said, "http://127.0.0.1:5123" in said) == (screen, screen)


def test_prepare_asks_for_no_connector_on_a_computer_without_settings(monkeypatch, tmp_path):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path / "new"))

    assert cli._ensure_cloudflared_during_prepare() == {"ok": True, "skipped": True, "reason": "remote_access_disabled"}


def test_cmd_start_does_not_send_a_bound_computer_to_bind_again(monkeypatch, capsys, start_runtime):
    from config.v2_config import RemoteAccessConfig

    config = cli._ensure_config()
    config.remote_access = RemoteAccessConfig()
    config.remote_access.vibe_cloud.instance_id = "inst_A"
    monkeypatch.setattr(cli, "_ensure_config", lambda: config)
    monkeypatch.setattr(runtime, "resolve_service_owner_pid", lambda **kwargs: 1234)

    assert cli.cmd_start(open_browser=False) == 0

    output = capsys.readouterr().out
    assert "http://127.0.0.1:5123" in output and "vibe remote" not in output


def test_cmd_start_refuses_occupied_ui_port_even_if_health_probe_would_succeed(
    monkeypatch, capsys, start_runtime,
):
    from core.services import settings
    from vibe import ui_server

    def stop_service():
        start_runtime.stopped.append("stop_service")
        start_runtime.service_path.unlink()
        return True

    def stop_ui(*, stop_remote_access):
        assert not stop_remote_access
        start_runtime.stopped.append("stop_ui")
        start_runtime.ui_path.unlink()
        return True

    def spawn_ui(args, pid_path, *logs, start_info, env, **kwargs):
        pid_path.write_text("5678", encoding="utf-8")
        start_info.capture(5678, reused=False)
        # Run only the child entry's socket setup, synchronously in this
        # test-owned home. No real service, workers, or ASGI server may start.
        with monkeypatch.context() as child, contextlib.redirect_stdout(io.StringIO()):
            if result_path := env.get("AVIBE_UI_BIND_RESULT_PATH"):
                child.setenv("AVIBE_UI_BIND_RESULT_PATH", result_path)
            child.setattr(time, "sleep", lambda _: None)
            with pytest.raises(OSError) as bind_failure:
                ui_server.run_ui_server(args[3], int(args[4]))
            assert bind_failure.value.errno == errno.EADDRINUSE or (
                getattr(bind_failure.value, "winerror", None) == 10048
            )
        return 5678

    def no_server(*args):
        pytest.fail("the occupied port must never reach the ASGI server")

    statuses = []
    monkeypatch.setattr(runtime, "resolve_service_owner_pid", lambda **kwargs: 1234)
    monkeypatch.setattr(runtime, "write_status", lambda state, *args: statuses.append(state))
    monkeypatch.setattr(runtime, "spawn_background", spawn_ui)
    monkeypatch.setattr(runtime, "stop_ui", stop_ui)
    monkeypatch.setattr(runtime, "stop_service", stop_service)
    monkeypatch.setattr(runtime, "register_ui_start", lambda: None)
    monkeypatch.setattr(ui_server, "_configure_ui_logging", lambda _: None)
    monkeypatch.setattr(ui_server, "shutdown_service_logging", lambda: None)
    monkeypatch.setattr(ui_server, "_start_remote_monitors", lambda *args, **kwargs: None)
    monkeypatch.setattr(ui_server, "_start_instance_address", lambda: None)
    monkeypatch.setattr(ui_server, "_create_ui_server", no_server)
    monkeypatch.setattr("vibe.process_limits.raise_open_file_limit", lambda: None)
    monkeypatch.setattr(vibe.restart_supervisor, "outside_desktop_session", lambda: False)
    with socket.socket() as first_home:
        first_home.bind(("127.0.0.1", 0))
        first_home.listen()
        port = first_home.getsockname()[1]
        config = SimpleNamespace(
            has_configured_platform_credentials=lambda: True,
            ui=SimpleNamespace(setup_host="127.0.0.1", setup_port=port, open_browser=True),
        )
        monkeypatch.setattr(cli, "_ensure_config", lambda: config)
        monkeypatch.setattr(settings, "load_config", lambda: config)
        assert cli.cmd_start() == 1
        # A failed second start never closes the other home's listener.
        with socket.create_connection(("127.0.0.1", port), timeout=1):
            pass

    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == (
        f"Avibe didn't start: port {port} is already used by another program or another Avibe instance. "
        f"Open {paths.get_config_path()}, set ui.setup_port to a free port, then start again.\n"
    )
    assert not start_runtime.opened
    assert "running" not in statuses
    assert start_runtime.stopped == ["stop_ui", "stop_service"]
    assert not start_runtime.ui_path.exists()
    assert not start_runtime.service_path.exists()


@pytest.mark.parametrize("reused", [False, True])
def test_cmd_start_warns_when_it_starts_the_service_outside_the_desktop_session(
    monkeypatch, capsys, start_runtime, reused,
):
    if reused:
        start_runtime.service_path.write_text("1234", encoding="utf-8")
        start_runtime.ui_path.write_text("5678", encoding="utf-8")
    monkeypatch.setattr(runtime, "resolve_service_owner_pid", lambda **kwargs: None if reused else 1234)
    monkeypatch.setattr(vibe.restart_supervisor, "outside_desktop_session", lambda: True)

    assert cli.cmd_start(open_browser=False) == 0

    # A service that was already running stays in the session it started in.
    warning = capsys.readouterr().err
    assert warning.count("outside this Mac's desktop session") == (0 if reused else 1)
    assert ("`vibe restart` is run from a terminal on this Mac's desktop" in warning) is not reused


@pytest.mark.parametrize("reused", [False, True])
def test_start_ui_records_whether_it_reused_the_ui(start_runtime, reused):
    if reused:
        start_runtime.ui_path.write_text("5678", encoding="utf-8")
    info = runtime.ProcessStartInfo()

    assert runtime.start_ui("127.0.0.1", 5123, start_info=info) == 5678

    assert info.pid == 5678
    assert info.reused is reused
    assert start_runtime.spawned == ([] if reused else ["ui"])


@pytest.mark.parametrize("branch", ["recorded", "starting", "ready_owner", "mismatched_command", "lock_owner"])
def test_start_service_marks_every_existing_return_as_reused(monkeypatch, start_runtime, branch):
    start_runtime.service_path.write_text("1234", encoding="utf-8")
    alive_checks = iter([False, True]) if branch == "lock_owner" else None
    if alive_checks is not None:
        monkeypatch.setattr(runtime, "pid_alive", lambda pid: next(alive_checks))
    monkeypatch.setattr(runtime, "service_pid_recorded", lambda pid: branch == "recorded")
    monkeypatch.setattr(runtime, "_pid_reservation_is_fresh", lambda *args: True)
    monkeypatch.setattr(runtime, "wait_for_service_ready", lambda pid, timeout: 9012)
    monkeypatch.setattr(runtime, "_pid_mismatches_service", lambda pid: branch == "mismatched_command")
    monkeypatch.setattr(runtime, "service_instance_lock_available", lambda **kwargs: (False, 1234))
    info = runtime.ProcessStartInfo()
    expected_pid = 1234 if branch == "starting" else 9012

    assert runtime.start_service(wait_for_ready=branch != "starting", start_info=info) == expected_pid

    assert info.reused is True
    assert info.pid == expected_pid
    assert start_runtime.spawned == []


@pytest.mark.parametrize("home", ["other", "same", "unknown"])
def test_fresh_service_reservation_in_a_copy(monkeypatch, start_runtime, tmp_path, home):
    """The same live service command and a fresh file, but no lock here."""
    original = tmp_path / "original"
    original.mkdir()
    start_runtime.service_path.write_text("9012", encoding="utf-8")
    monkeypatch.setattr(runtime, "service_pid_recorded", lambda pid: False)
    proc = runtime.psutil.Process(9012)
    if home != "unknown":
        directory = original if home == "other" else paths.get_vibe_remote_dir()
        proc.environ = lambda: {"AVIBE_HOME": str(directory)}
    process = runtime.psutil.Process
    monkeypatch.setattr(runtime.psutil, "Process", lambda pid: proc if pid == 9012 else process(pid))
    info = runtime.ProcessStartInfo()

    pid = runtime.start_service(wait_for_ready=False, start_info=info)

    assert pid == (1234 if home == "other" else 9012)
    assert int(start_runtime.service_path.read_text()) == pid
    assert info.reused is (home != "other")
    assert start_runtime.spawned == (["service"] if home == "other" else [])
    assert not start_runtime.stopped


@pytest.mark.parametrize("owner", [None, 9012])
def test_reused_service_timeout_needs_a_local_owner(monkeypatch, start_runtime, owner):
    start_runtime.service_path.write_text("9012", encoding="utf-8")
    monkeypatch.setattr(runtime, "service_pid_recorded", lambda pid: False)
    monkeypatch.setattr(runtime, "wait_for_service_ready", lambda pid, timeout: None)
    monkeypatch.setattr(runtime, "resolve_service_owner_pid", lambda **kwargs: owner)

    assert cli._start_from_cli(open_browser=False) == (1 if owner is None else 0)
    assert start_runtime.spawned == ["ui"]
    assert start_runtime.stopped == (["stop_ui"] if owner is None else [])


def test_start_service_adopts_scoped_owner(monkeypatch, start_runtime):
    monkeypatch.setattr(runtime, "maybe_systemd_scope_prefix", lambda: ["systemd-run", "--scope"])
    monkeypatch.setattr(runtime, "_start_scoped_service_result", lambda *args, **kwargs: 9012)
    info = runtime.ProcessStartInfo()

    assert runtime.start_service(start_info=info) == 9012

    assert info.pid == 9012
    assert info.reused is False
    assert start_runtime.spawned == ["service"]


def test_cmd_start_ensures_services_without_stopping(monkeypatch):
    calls = []
    config = SimpleNamespace(
        has_configured_platform_credentials=lambda: True,
        ui=SimpleNamespace(setup_host="127.0.0.1", setup_port=5123, open_browser=False),
    )

    _no_live_runtime_processes(monkeypatch)
    monkeypatch.setattr(cli.paths, "ensure_data_dirs", lambda: None)
    monkeypatch.setattr(cli, "_ensure_config", lambda: config)
    monkeypatch.setattr(
        cli,
        "_handover_superseded_desktop_runtime",
        lambda **kwargs: calls.append(("handover", kwargs)) or 0,
    )
    monkeypatch.setattr(cli, "_write_status", lambda *args, **kwargs: calls.append(("status", args)))
    monkeypatch.setattr(vibe.runtime, "start_service", lambda **kwargs: calls.append(("start_service", kwargs)) or _fake_start_result(1234, kwargs))
    monkeypatch.setattr(vibe.runtime, "effective_ui_bind_host", lambda cfg: "127.0.0.1")
    monkeypatch.setattr(
        vibe.runtime,
        "start_ui",
        lambda host, port, **kwargs: calls.append(("start_ui", host, port, kwargs)) or _fake_start_result(5678, kwargs),
    )
    monkeypatch.setattr(vibe.runtime, "wait_for_service_ready", lambda pid, timeout: pid)
    monkeypatch.setattr(vibe.runtime, "write_status", lambda *args: calls.append(("runtime_status", args)))

    assert cli.cmd_start() == 0

    service_call = next(call for call in calls if call[0] == "start_service")
    ui_call = next(call for call in calls if call[0] == "start_ui")
    assert calls.index(("handover", {"allowed": False})) < calls.index(service_call)
    assert service_call[1]["wait_for_ready"] is False
    assert ui_call[1:3] == ("127.0.0.1", 5123)
    assert not any(call == "stop" for call in calls)


def _superseded_controller(monkeypatch, result):
    calls = []
    monkeypatch.setenv("AVIBE_DESKTOP_RUNTIME_ID", "b" * 64)
    monkeypatch.setattr(
        internal_client,
        "health_identity_sync",
        lambda: {"desktop_runtime_id": "a" * 64},
    )
    monkeypatch.setattr(
        vibe.runtime,
        "stop_desktop_runtime",
        lambda runtime_id, **kwargs: calls.append((runtime_id, kwargs)) or result,
    )
    return calls


def test_desktop_start_hands_over_a_superseded_controller(monkeypatch):
    calls = _superseded_controller(monkeypatch, vibe.runtime.DesktopRuntimeStopResult())

    assert cli._handover_superseded_desktop_runtime(allowed=True) == 0

    # The Runtime health named is the one stopped, through the scoped stop.
    assert calls == [("a" * 64, {})]


def test_a_start_not_asked_to_hand_over_leaves_the_superseded_controller_running(monkeypatch):
    # Only the desktop host, for a user's launch or retry, may replace another
    # desktop Runtime; a recovery launch or a terminal start refuses instead.
    calls = _superseded_controller(monkeypatch, vibe.runtime.DesktopRuntimeStopResult())
    monkeypatch.setattr(cli.paths, "ensure_data_dirs", lambda: None)
    monkeypatch.setattr(cli, "_guard_cli_default_state_migration", lambda: None)
    monkeypatch.setattr(cli, "_ensure_config", lambda: SimpleNamespace())
    monkeypatch.setattr(cli, "_write_status", lambda *args: pytest.fail("the start must not begin"))

    assert cli.cmd_start(open_browser=False) == 3
    assert calls == []


@pytest.mark.parametrize(
    ("roles", "presence", "ui_gone", "status"),
    [
        (("service",), "ABSENT", True, 2),
        (("unknown", "ui"), "ABSENT", True, 2),
        (("installer",), "ABSENT", True, 0),
        (("opencode",), "ABSENT", True, 0),
        (("unknown",), "ABSENT", True, 0),
        (("unknown",), "MISMATCH", True, 2),
        (("unknown",), "UNKNOWN", True, 2),
        (("unknown",), "ABSENT", False, 2),
    ],
)
def test_desktop_handover_with_survivors(monkeypatch, capsys, roles, presence, ui_gone, status):
    remaining = tuple(runtime.DesktopRuntimeProcess(pid=4242 + i, role=role, name="python") for i, role in enumerate(roles))
    result = runtime.DesktopRuntimeStopResult(remaining=remaining)
    _superseded_controller(monkeypatch, result)
    monkeypatch.setattr(runtime, "desktop_service_lock_presence", lambda: runtime.DesktopRuntimePresence[presence])
    monkeypatch.setattr(runtime, "recorded_ui_is_gone", lambda **_: ui_gone)

    assert cli._handover_superseded_desktop_runtime(allowed=True) == status
    assert result.outcome is runtime.DesktopRuntimeStopOutcome.FAILED  # A scoped stop is still strict.
    # The desktop host throws stderr away, so what was left has to stand in a file as well.
    kept = json.loads((paths.get_runtime_dir() / "desktop-handover.json").read_text(encoding="utf-8"))
    assert kept["went_on"] is (status == 0) and [item["role"] for item in kept["survivors"]] == list(roles)
    if status == 0:
        diagnostic = capsys.readouterr().err
        assert "4242" in diagnostic and "python" in diagnostic and roles[0] in diagnostic


@pytest.mark.parametrize("record", ["corrupt", "unreadable"])
def test_desktop_handover_does_not_assume_a_bad_ui_record_means_absent(tmp_path, monkeypatch, record):
    survivor = runtime.DesktopRuntimeProcess(pid=fake_pid(), role="unknown", name="python")
    _superseded_controller(monkeypatch, runtime.DesktopRuntimeStopResult(remaining=(survivor,)))
    monkeypatch.setattr(runtime, "desktop_service_lock_presence", lambda: runtime.DesktopRuntimePresence.ABSENT)
    path = tmp_path / "ui.pid"
    monkeypatch.setattr(paths, "get_runtime_ui_pid_path", lambda: path)
    assert cli._handover_superseded_desktop_runtime(allowed=True) == 0
    if record == "corrupt":
        path.write_text("invalid", encoding="utf-8")
    else:
        path.mkdir()  # reading it as a file raises OSError even as root
    assert cli._handover_superseded_desktop_runtime(allowed=True) == 2


def test_desktop_start_does_not_take_over_on_a_stop_refusal(monkeypatch):
    _superseded_controller(monkeypatch, runtime.DesktopRuntimeStopResult(refusal="service_runtime_id_mismatch"))
    assert cli._handover_superseded_desktop_runtime(allowed=True) == 3


@pytest.mark.parametrize(
    ("lifetime", "readable_at", "failure"),
    [
        (0, None, None), (0.5, None, None), (1, None, None), (10, None, "unknown"),
        (10, 0.5, "service"), (10, "reused", None),
    ],
)
def test_desktop_stop_waits_only_for_surviving_handles(monkeypatch, lifetime, readable_at, failure):
    from vibe import desktop_backends

    elapsed = 0.0
    scans = 0

    def sleep(seconds):
        nonlocal elapsed
        elapsed += seconds
        assert elapsed <= 2.01

    reused = False

    def cmdline():
        nonlocal reused
        if readable_at == "reused" and elapsed:
            reused = True  # pid changed hands during the first retry
            return ["another-program"]
        if readable_at is None or readable_at == "reused" or elapsed < readable_at:
            raise runtime.psutil.AccessDenied()
        return ["python", "/old/vibe/service_main.py"]

    child = SimpleNamespace(
        pid=fake_pid(), environ=lambda: {}, name=lambda: "python", cmdline=cmdline, cwd=lambda: "/old",
        is_running=lambda: not reused and elapsed < lifetime, status=lambda: runtime.psutil.STATUS_RUNNING,
    )

    def scan(*args, **kwargs):
        nonlocal scans
        scans += 1
        return [child] if child.is_running() else []

    monkeypatch.setattr(runtime, "time", SimpleNamespace(monotonic=lambda: elapsed, sleep=sleep))
    monkeypatch.setattr(runtime, "processes_carrying_marker", scan)
    monkeypatch.setattr(runtime, "desktop_service_lock_presence", lambda: runtime.DesktopRuntimePresence.ABSENT)
    monkeypatch.setattr(desktop_backends, "reap_abandoned_desktop_backend_installs", lambda _: True)
    result = runtime.stop_desktop_runtime("a" * 64)
    assert result.failure == failure
    if readable_at == "reused":
        assert reused and not result.left_running and elapsed <= 0.11
    elif lifetime == 0:
        assert elapsed == 0
    else:
        assert min(lifetime, 2) <= elapsed <= min(lifetime + 0.11, 2)
    assert scans == 2  # Poll the handles, not the machine.


@pytest.mark.parametrize("role", ["service", "ui"])
def test_handover_does_not_downgrade_a_known_survivor_to_unknown(monkeypatch, role):
    from vibe import desktop_backends

    argv = ["python", "/old/vibe/service_main.py"] if role == "service" else runtime.ui_server_argv("python", "localhost", 5123)
    child = SimpleNamespace(
        pid=fake_pid(), environ=lambda: {}, name=lambda: "python", cwd=lambda: "/old", cmdline=lambda: argv,
        is_running=lambda: True, status=lambda: runtime.psutil.STATUS_RUNNING,
    )

    def stop(targets):
        if targets:
            assert targets == [child]
            child.cmdline = lambda: []

    monkeypatch.setattr(runtime, "processes_carrying_marker", lambda *a, **kw: [child])
    monkeypatch.setattr(runtime, "_stop_desktop_processes", stop)
    monkeypatch.setattr(desktop_backends, "reap_abandoned_desktop_backend_installs", lambda _: True)
    clock = iter(range(100))
    monkeypatch.setattr(runtime, "time", SimpleNamespace(monotonic=lambda: next(clock), sleep=lambda _: None))
    assert runtime.stop_desktop_runtime("a" * 64).failure == role


@pytest.mark.parametrize("controller_runtime_id", [None, "b" * 64])
def test_desktop_start_preserves_external_or_matching_controllers(
    monkeypatch,
    controller_runtime_id,
):
    monkeypatch.setenv("AVIBE_DESKTOP_RUNTIME_ID", "b" * 64)
    monkeypatch.setattr(
        internal_client,
        "health_identity_sync",
        lambda: {"desktop_runtime_id": controller_runtime_id}
        if controller_runtime_id is not None
        else {"ok": True},
    )
    monkeypatch.setattr(
        vibe.runtime,
        "stop_desktop_runtime",
        lambda *_args, **_kwargs: pytest.fail("controller must be preserved"),
    )

    # Nothing to hand over, so a start the desktop did not ask to hand over still proceeds.
    assert cli._handover_superseded_desktop_runtime(allowed=False) == 0


def test_cmd_start_can_suppress_configured_browser_open(monkeypatch):
    config = SimpleNamespace(
        has_configured_platform_credentials=lambda: True,
        ui=SimpleNamespace(setup_host="127.0.0.1", setup_port=5123, open_browser=True),
    )
    opened = []

    _no_live_runtime_processes(monkeypatch)
    monkeypatch.setattr(cli.paths, "ensure_data_dirs", lambda: None)
    monkeypatch.setattr(cli, "_ensure_config", lambda: config)
    monkeypatch.setattr(cli, "_write_status", lambda *args, **kwargs: None)
    monkeypatch.setattr(vibe.runtime, "start_service", lambda **kwargs: _fake_start_result(1234, kwargs))
    monkeypatch.setattr(vibe.runtime, "effective_ui_bind_host", lambda cfg: "127.0.0.1")
    monkeypatch.setattr(vibe.runtime, "start_ui", lambda host, port, **kwargs: _fake_start_result(5678, kwargs))
    monkeypatch.setattr(vibe.runtime, "wait_for_service_ready", lambda pid, timeout: pid)
    monkeypatch.setattr(vibe.runtime, "write_status", lambda *args: None)
    monkeypatch.setattr(cli, "_open_browser", lambda url: opened.append(url) or True)

    assert cli.cmd_start(open_browser=False) == 0

    assert opened == []
@pytest.mark.parametrize("reused_service", [False, True])
@pytest.mark.parametrize("ui_state", ["healthy", "absent", "stale"])
def test_cmd_start_reuses_independent_ui_or_recovers_only_unhealthy_ui(monkeypatch, ui_state, reused_service):
    paths.ensure_data_dirs()
    pid_path = paths.get_runtime_ui_pid_path()
    if ui_state != "absent":
        pid_path.write_text("111")
    config = SimpleNamespace(
        has_configured_platform_credentials=lambda: True,
        ui=SimpleNamespace(setup_host="127.0.0.1", setup_port=5123, open_browser=False),
    )
    stopped, spawned = [], []
    monkeypatch.setattr(cli, "_ensure_config", lambda: config)
    monkeypatch.setattr(runtime, "resolve_service_owner_pid", lambda **kwargs: 222 if reused_service else None)
    monkeypatch.setattr(
        runtime,
        "start_service",
        lambda **kwargs: _fake_start_result(222, kwargs, reused=reused_service),
    )
    monkeypatch.setattr(runtime, "wait_for_service_ready", lambda pid, timeout: pid)
    monkeypatch.setattr(runtime, "effective_ui_bind_host", lambda cfg: "127.0.0.1")
    monkeypatch.setattr(runtime, "pid_alive", lambda pid: pid in {111, 222})
    monkeypatch.setattr(runtime, "_pid_matches_ui_server", lambda pid: pid == 111)
    monkeypatch.setattr(runtime, "ui_server_healthy", lambda *args: ui_state == "healthy")
    # This tree adopts a UI through its identity-checked readiness probe; stub it
    # like the health probe so no real loopback listener is consulted.
    monkeypatch.setattr(runtime, "ui_server_compatible", lambda *args, **kwargs: ui_state == "healthy")
    monkeypatch.setattr(runtime, "process_create_time", lambda pid: 1789010100.0 + pid)
    monkeypatch.setattr(runtime, "wait_for_ui_server", lambda *args: True)
    monkeypatch.setattr(runtime, "_wait_for_ui_and_service", lambda *_a: True)
    monkeypatch.setattr(runtime, "current_service_launcher", lambda: SimpleNamespace(python="test-owned-python"))
    monkeypatch.setattr(runtime, "_stop_runtime_pid", lambda pid, *_: stopped.append(pid) or True)

    def spawn(command, path, *args, start_info=None, env=None, **kwargs):
        spawned.append(command)
        path.write_text("333")
        if start_info is not None:
            start_info.capture(333, reused=False)
        if env and (result_path := env.get("AVIBE_UI_BIND_RESULT_PATH")):
            Path(result_path).write_text("listening", encoding="ascii")
        return 333

    def no_full_stop(*args, **kwargs):
        raise AssertionError("service start must not stop UI or remote access")

    monkeypatch.setattr(runtime, "spawn_background", spawn)
    monkeypatch.setattr(runtime, "stop_ui", no_full_stop)
    monkeypatch.setattr("vibe.remote_access.stop_connector", no_full_stop)
    monkeypatch.setattr("vibe.remote_access.stop", no_full_stop)
    assert cli.cmd_start() == 0
    expected_ui = 111 if ui_state == "healthy" else 333
    assert int(pid_path.read_text()) == expected_ui
    assert len(spawned) == (0 if ui_state == "healthy" else 1)
    assert stopped == ([111] if ui_state == "stale" else [])
    assert runtime.read_status()["ui_pid"] == expected_ui
    assert runtime.read_status()["state"] == "running"


@pytest.mark.parametrize("ui_pid", [None, 111])
@pytest.mark.parametrize("service_fails", [False, True])
def test_service_repair_preserves_independent_ui_status_and_never_touches_process(monkeypatch, ui_pid, service_fails):
    paths.ensure_data_dirs()
    if ui_pid:
        paths.get_runtime_ui_pid_path().write_text(str(ui_pid))
    runtime.write_status("error", "service failed", None, ui_pid)
    def start_service(**kwargs):
        if service_fails:
            raise RuntimeError("service startup failed")
        return 222

    monkeypatch.setattr(runtime, "start_service", start_service)
    monkeypatch.setattr(runtime, "resolve_service_state", lambda: SimpleNamespace(
        state="error", detail="service startup failed", service_pid=None,
    ))

    def forbidden(*args, **kwargs):
        raise AssertionError("service-only repair must not manipulate UI/remote processes")

    for name in ("start_ui", "stop_ui", "stop_pid", "spawn_background"):
        monkeypatch.setattr(runtime, name, forbidden)
    monkeypatch.setattr("vibe.remote_access.stop_connector", forbidden)
    monkeypatch.setattr("vibe.remote_access.stop", forbidden)
    result = cli._start_service_after_repair("service", "ok", "failed", stopped_pids=[])
    assert result["status"] == ("failed" if service_fails else "repaired")
    assert runtime.read_status()["service_pid"] == (None if service_fails else 222)
    assert runtime.read_status()["state"] == ("error" if service_fails else "running")
    assert runtime.read_status()["ui_pid"] == ui_pid
    if ui_pid:
        assert paths.get_runtime_ui_pid_path().read_text() == str(ui_pid)


def test_cmd_start_keeps_ui_up_while_service_lock_is_slow(monkeypatch):
    calls = []
    config = SimpleNamespace(
        has_configured_platform_credentials=lambda: True,
        ui=SimpleNamespace(setup_host="127.0.0.1", setup_port=5123, open_browser=False),
    )

    _no_live_runtime_processes(monkeypatch)
    monkeypatch.setattr(cli.paths, "ensure_data_dirs", lambda: None)
    monkeypatch.setattr(cli, "_ensure_config", lambda: config)
    monkeypatch.setattr(cli, "_write_status", lambda *args, **kwargs: calls.append(("status", args)))
    monkeypatch.setattr(vibe.runtime, "start_service", lambda **kwargs: calls.append(("start_service", kwargs)) or _fake_start_result(1234, kwargs))
    monkeypatch.setattr(vibe.runtime, "effective_ui_bind_host", lambda cfg: "127.0.0.1")
    monkeypatch.setattr(
        vibe.runtime,
        "start_ui",
        lambda host, port, **kwargs: calls.append(("start_ui", host, port, kwargs)) or _fake_start_result(5678, kwargs),
    )
    monkeypatch.setattr(vibe.runtime, "wait_for_service_ready", lambda pid, timeout: None)
    monkeypatch.setattr(vibe.runtime, "pid_alive", lambda pid: pid == 1234)
    monkeypatch.setattr(vibe.runtime, "write_status", lambda *args: calls.append(("runtime_status", args)))

    assert cli.cmd_start() == 0

    service_index = next(i for i, call in enumerate(calls) if call[0] == "start_service")
    ui_index = next(i for i, call in enumerate(calls) if call[0] == "start_ui")
    assert service_index < ui_index
    assert ("runtime_status", ("starting", "waiting for service process", 1234, 5678)) in calls
    assert ("runtime_status", ("starting", "service process is still starting", 1234, 5678)) in calls


def test_cmd_start_against_a_live_service_neither_resets_its_uptime_nor_skips_the_wait(monkeypatch):
    """`vibe start` is idempotent, and has to be observably idempotent.

    `write_status` carries `started_at` forward only across consecutive `running`
    writes, so announcing a `starting` transition for a service this command did
    not start resets the recorded uptime to now -- every status consumer, the
    dashboard included, then reads a service that has been up for weeks as one
    that just began starting.

    The wait is the other half, and it is the half that was broken the other way:
    the predicate that used to guard it was the service lock, taken before the
    database is migrated, so it read true for a process that had not finished
    starting and skipped the wait in exactly the case the wait exists for. So
    only the provisional write is conditional; the wait is always asked, and a
    service that is already up answers it on the first probe.
    """

    calls = []
    config = SimpleNamespace(
        has_configured_platform_credentials=lambda: True,
        ui=SimpleNamespace(setup_host="127.0.0.1", setup_port=5123, open_browser=False),
    )

    monkeypatch.setattr(cli.paths, "ensure_data_dirs", lambda: None)
    monkeypatch.setattr(cli, "_ensure_config", lambda: config)
    monkeypatch.setattr(cli, "_write_status", lambda *args, **kwargs: None)
    # The live pair: `start_service` hands back the pid that already holds the
    # lock, which is what makes this a reuse rather than a start.
    monkeypatch.setattr(vibe.runtime, "resolve_service_owner_pid", lambda **kwargs: 1234)
    monkeypatch.setattr(
        vibe.runtime,
        "start_service",
        lambda **kwargs: _fake_start_result(1234, kwargs, reused=True),
    )
    monkeypatch.setattr(vibe.runtime, "effective_ui_bind_host", lambda cfg: "127.0.0.1")
    monkeypatch.setattr(
        vibe.runtime,
        "start_ui",
        lambda host, port, **kwargs: _fake_start_result(5678, kwargs, reused=True),
    )
    monkeypatch.setattr(
        vibe.runtime,
        "wait_for_service_ready",
        lambda pid, timeout=None: calls.append(("wait", pid)) or pid,
    )
    monkeypatch.setattr(vibe.runtime, "write_status", lambda *args: calls.append(("runtime_status", args)))

    assert cli.cmd_start() == 0

    assert ("wait", 1234) in calls, "the readiness wait must be asked even for a service already up"
    announced = [args[0] for kind, args in calls if kind == "runtime_status"]
    assert "starting" not in announced, f"a reused service was announced as starting: {announced}"


def _service_recorded_failure(pid: int, code: str, **fields) -> None:
    """What a service writes on its way out when the database update could not go ahead."""

    vibe.runtime.write_json(
        cli.paths.get_runtime_dir() / "service-start-failure.json",
        {"pid": pid, "code": code, "recorded_at": time.time(), **fields},
    )


@pytest.mark.parametrize("recorded,argv", [(True, None), (False, ["start", "--no-open-browser"]), (False, [])])
def test_cmd_start_fails_only_when_slow_service_exits(monkeypatch, recorded, argv, capsys):
    config = SimpleNamespace(
        has_configured_platform_credentials=lambda: True,
        ui=SimpleNamespace(setup_host="127.0.0.1", setup_port=5123, open_browser=False),
    )
    statuses = []

    _no_live_runtime_processes(monkeypatch)
    monkeypatch.setattr(cli.paths, "ensure_data_dirs", lambda: None)
    monkeypatch.setattr(cli, "_ensure_config", lambda: config)
    monkeypatch.setattr(cli, "_write_status", lambda *args, **kwargs: None)
    monkeypatch.setattr(vibe.runtime, "start_service", lambda **kwargs: _fake_start_result(1234, kwargs))
    monkeypatch.setattr(vibe.runtime, "effective_ui_bind_host", lambda cfg: "127.0.0.1")
    monkeypatch.setattr(vibe.runtime, "start_ui", lambda host, port, **kwargs: _fake_start_result(5678, kwargs))
    monkeypatch.setattr(vibe.runtime, "service_pid_recorded", lambda pid: False)
    monkeypatch.setattr(vibe.runtime, "wait_for_service_ready", lambda pid, timeout: None)
    monkeypatch.setattr(vibe.runtime, "pid_alive", lambda pid: False)
    monkeypatch.setattr(vibe.runtime, "write_status", lambda *args: statuses.append(args))

    if recorded:
        _service_recorded_failure(1234, "database_disk_full", rollback_confirmed=True)
    expected = vibe.runtime.DATABASE_DISK_FULL_DETAIL if recorded else "service process exited before startup completed"
    if recorded:
        with pytest.raises(RuntimeError, match=".") as raised:
            cli.cmd_start()
        assert str(raised.value) == expected
    else:
        rolled_back = []
        monkeypatch.setattr(vibe.runtime, "roll_back_start", lambda *args: rolled_back.append(args))
        monkeypatch.setattr(sys, "argv", ["vibe", *argv])
        with pytest.raises(SystemExit) as exited:
            cli.main()
        assert exited.value.code == 1 and len(rolled_back) == 1
        assert capsys.readouterr().err.strip() == expected
    assert ("error", expected, 1234, 5678) in statuses


def _ui_refuses_to_start(
    monkeypatch,
    *,
    reused: bool,
    ui_outcome=None,
    on_wait=None,
    ui_reused: bool = False,
):
    """Wire cmd_start for a start that cannot finish, with every stop recorded.

    ``ui_outcome`` decides how ``runtime.start_ui`` ends. ``None`` is the refusal
    it returns when the recorded UI process is alive, is a UI server, is
    incompatible with the requested host and port, and will not stop: it
    deliberately starts no replacement -- one would only die on bind while the
    stale process kept serving -- and keeps the pid record naming the process
    that has to be stopped. An exception instance is raised instead, which is
    what an unwritable or malformed ``vibe-ui.pid`` or a failing process spawn
    does. ``on_wait`` fails later still, once the UI is already up.

    ``ui_reused`` is the other half of the picture: ``start_ui`` returns a pid
    both when it spawns one and when it adopts a live, compatible UI, and only
    the provenance it records tells the two apart.

    ``runtime.stop_ui`` is stubbed for every caller, not only the ones that
    assert on it: a rollback reaching the real one would stop the developer's
    own UI and its remote access from a unit test.
    """

    calls: list[str] = []
    statuses: list[tuple] = []
    stop_ui_kwargs: list[dict] = []
    config = SimpleNamespace(
        has_configured_platform_credentials=lambda: True,
        ui=SimpleNamespace(setup_host="127.0.0.1", setup_port=5123, open_browser=False),
    )

    def start_service(**kwargs):
        calls.append("start_service")
        return _fake_start_result(1234, kwargs, reused=reused)

    def refuse_ui(host, port, **kwargs):
        calls.append("start_ui")
        if isinstance(ui_outcome, BaseException):
            raise ui_outcome
        return _fake_start_result(ui_outcome, kwargs, reused=ui_reused) if ui_outcome else None

    def stop_service(**kwargs):
        calls.append("stop_service")
        return True

    def stop_ui(**kwargs):
        calls.append("stop_ui")
        stop_ui_kwargs.append(kwargs)
        return True

    def wait_for_service_ready(pid, timeout):
        calls.append("wait_for_service_ready")
        if on_wait is not None:
            raise on_wait
        return pid

    monkeypatch.setattr(cli.paths, "ensure_data_dirs", lambda: None)
    monkeypatch.setattr(cli, "_ensure_config", lambda: config)
    monkeypatch.setattr(cli, "_write_status", lambda *args, **kwargs: None)
    monkeypatch.setattr(vibe.runtime, "resolve_service_owner_pid", lambda **kwargs: 1234 if reused else None)
    monkeypatch.setattr(vibe.runtime, "start_service", start_service)
    monkeypatch.setattr(vibe.runtime, "effective_ui_bind_host", lambda cfg: "127.0.0.1")
    monkeypatch.setattr(vibe.runtime, "start_ui", refuse_ui)
    monkeypatch.setattr(vibe.runtime, "stop_service", stop_service)
    monkeypatch.setattr(vibe.runtime, "stop_ui", stop_ui)
    monkeypatch.setattr(vibe.runtime, "wait_for_service_ready", wait_for_service_ready)
    monkeypatch.setattr(vibe.runtime, "write_status", lambda *args: statuses.append(args))
    return SimpleNamespace(calls=calls, statuses=statuses, stop_ui_kwargs=stop_ui_kwargs)


def test_cmd_start_does_not_leave_its_own_service_running_when_the_ui_refuses(monkeypatch):
    """A start that cannot finish must not leave a service nobody can stop.

    No UI pid ends the start: the status writes carry that pid. Carrying on
    regardless left the service this command had just started alive after a
    start that failed -- and a service left behind is adopted as ``reused`` on
    the next attempt, so nothing ever undoes it.

    Deliberately fix-agnostic: rolling the service back and refusing to start it
    at all both satisfy the invariant below.
    """

    started = _ui_refuses_to_start(monkeypatch, reused=False)

    failure = None
    try:
        cli.cmd_start()
    except Exception as error:  # noqa: BLE001 - the shape of the failure is asserted below
        failure = error

    assert failure is not None, "cmd_start reported success after the UI refused to start"
    assert "start_service" not in started.calls or "stop_service" in started.calls, (
        f"cmd_start left the service it started running after a failed start: {started.calls}"
    )
    assert started.calls.count("stop_service") <= 1, (
        f"cmd_start rolled the same failed start back more than once: {started.calls}"
    )
    assert "running" not in [entry[0] for entry in started.statuses], (
        f"cmd_start announced a running pair for a start that could not finish: {started.statuses}"
    )


def test_cmd_start_never_stops_a_service_it_did_not_start_when_the_ui_refuses(monkeypatch):
    """The rollback is scoped to this command's own start, and nothing else.

    A reused service belongs to whoever started it. The UI refusing still fails
    the command, because the start cannot finish without a UI, but it must not touch the
    service and must not restate the pair's status -- the stale UI is still
    running with its pid record preserved, so a write naming no UI pid would
    contradict it.
    """

    started = _ui_refuses_to_start(monkeypatch, reused=True)

    with pytest.raises(RuntimeError):
        cli.cmd_start()

    assert "stop_service" not in started.calls, "cmd_start stopped a service it did not start"
    assert started.statuses == [], f"cmd_start restated the status of a reused pair: {started.statuses}"


@pytest.mark.parametrize("reused", [False, True])
def test_cmd_start_rolls_its_own_service_back_when_the_ui_start_raises(monkeypatch, reused):
    """The refusal is not the only way the UI start ends without a pid.

    ``start_ui`` also raises -- an unwritable or malformed ``vibe-ui.pid`` fails
    while it cleans or writes that record, and the process spawn itself can fail.
    The orphan is identical either way, so the rollback cannot belong to the
    ``None`` branch; it belongs to the whole start region. And it stays
    scoped: a reused service belongs to whoever started it.
    """

    started = _ui_refuses_to_start(
        monkeypatch, reused=reused, ui_outcome=OSError("vibe-ui.pid is not writable")
    )

    with pytest.raises(OSError, match="vibe-ui.pid"):
        cli.cmd_start()

    assert started.calls.count("stop_service") == (0 if reused else 1), (
        f"a raising UI start left the wrong service state behind (reused={reused}): {started.calls}"
    )


def test_cmd_start_rolls_back_when_an_interrupt_arrives_before_the_start_finishes(monkeypatch):
    """Ctrl-C during the readiness wait orphans both processes, not just one.

    The wait is the longest thing in the region -- it runs to
    ``SERVICE_SLOW_START_TIMEOUT_SECONDS`` against a service that is still
    migrating its database -- so it is the likeliest moment for a user to give
    up. ``KeyboardInterrupt`` is not an ``Exception``, which is why the guard
    catches ``BaseException``: an interrupted start that leaves a running
    service behind is adopted as ``reused`` next time just the same, and a
    UI left behind keeps its pid file, its listener and the port that the next
    attempt then has to fight.

    The order is the reverse of creation, because a UI stopped after the service
    beneath it has already spent that window serving a backend that is gone.
    """

    started = _ui_refuses_to_start(
        monkeypatch, reused=False, ui_outcome=5678, on_wait=KeyboardInterrupt()
    )

    with pytest.raises(KeyboardInterrupt):
        cli.cmd_start()

    assert started.calls.count("stop_service") == 1, (
        f"an interrupted start left its own service running: {started.calls}"
    )
    assert started.calls.count("stop_ui") == 1, (
        f"an interrupted start left the UI it had just spawned running: {started.calls}"
    )
    assert started.calls.index("stop_ui") < started.calls.index("stop_service"), (
        f"the rollback stopped the service before the UI pointed at it: {started.calls}"
    )
    # A tunnel is never brought up by `vibe start`, so one alive here predates
    # the command and is not this rollback's to tear down.
    assert started.stop_ui_kwargs == [{"stop_remote_access": False}], (
        f"the rollback destroyed a remote URL it did not create: {started.stop_ui_kwargs}"
    )


def test_cmd_start_leaves_a_ui_and_service_it_only_adopted_alone(monkeypatch):
    """Adoption is not creation, and the same failure must undo nothing.

    ``start_ui`` returns a pid both when it spawns a UI and when it finds a live,
    compatible one and adopts it; only ``reused`` on the start record tells the
    two apart. Scoping the rollback to the pid instead of to the provenance would
    make a failed ``vibe start`` kill the UI and service a user already had --
    the command would become destructive precisely when it achieved nothing.
    """

    started = _ui_refuses_to_start(
        monkeypatch,
        reused=True,
        ui_outcome=5678,
        ui_reused=True,
        on_wait=KeyboardInterrupt(),
    )

    with pytest.raises(KeyboardInterrupt):
        cli.cmd_start()

    assert "stop_ui" not in started.calls, f"cmd_start stopped a UI it did not start: {started.calls}"
    assert "stop_service" not in started.calls, (
        f"cmd_start stopped a service it did not start: {started.calls}"
    )


def test_cmd_start_rolls_both_back_when_opening_the_browser_is_interrupted(monkeypatch):
    """The last statement of the region can fail too, and it orphans the most.

    By this point both processes are up and the status says ``running``; only
    the browser is still opening. A Ctrl-C there ends a start that never
    finished, so it must undo both processes like any earlier failure.
    """

    started = _ui_refuses_to_start(monkeypatch, reused=False, ui_outcome=5678)
    monkeypatch.setattr(cli, "_has_screen", lambda: True)

    def interrupted_open(url):
        raise KeyboardInterrupt

    monkeypatch.setattr(cli, "_open_browser", interrupted_open)

    with pytest.raises(KeyboardInterrupt):
        cli.cmd_start(open_browser=True)

    assert ("running", "pid=1234", 1234, 5678) in started.statuses, started.statuses
    assert started.calls.count("stop_ui") == 1, (
        f"an interrupted browser open left the UI this command started running: {started.calls}"
    )
    assert started.calls.count("stop_service") == 1, (
        f"an interrupted browser open left the service this command started running: {started.calls}"
    )


@pytest.mark.parametrize(
    ("captured", "reused", "expected"),
    [
        # Spawned and reserved, then interrupted while waiting for the lock.
        (True, False, ["start_service", "stop_service"]),
        # Adopted from a previous launch, then interrupted: not ours to stop.
        (True, True, ["start_service"]),
        # Refused before it identified any process, e.g. another holder.
        (False, False, ["start_service"]),
    ],
)
def test_cmd_start_undoes_a_service_it_created_even_when_start_service_itself_raises(
    monkeypatch, captured, reused, expected
):
    """`start_service` spawns and then waits, and the wait can be interrupted.

    The call used to sit in front of the region the rollback guards, so a Ctrl-C
    during the lock wait left a live, reserved service that the next `vibe
    start` adopted as `reused` -- the orphan the region exists to prevent.
    """

    started = _ui_refuses_to_start(monkeypatch, reused=reused)

    def interrupted_start(**kwargs):
        started.calls.append("start_service")
        if captured:
            _fake_start_result(1234, kwargs, reused=reused)
        raise KeyboardInterrupt

    monkeypatch.setattr(vibe.runtime, "start_service", interrupted_start)

    with pytest.raises(KeyboardInterrupt):
        cli.cmd_start()

    assert started.calls == expected


def test_cmd_start_leaves_no_ui_running_when_the_ui_pid_record_cannot_be_written(monkeypatch, tmp_path):
    """The reviewed failure, end to end, with a real UI child.

    `spawn_background` started the UI and then failed writing `vibe-ui.pid`, so
    `start_ui` never captured it and the rollback -- which only undoes what it
    was told it created -- had nothing to undo. The orphan kept the listener.
    Here the real `start_ui` and the real spawn run against a stand-in
    interpreter that just sleeps, and a file stands where the pid record's
    directory would be.
    """

    started = _ui_refuses_to_start(monkeypatch, reused=False)
    (tmp_path / "not-a-directory").write_text("", encoding="utf-8")
    children = _real_ui_children(monkeypatch, tmp_path, tmp_path / "not-a-directory" / "vibe-ui.pid")

    try:
        with pytest.raises(OSError):
            cli.cmd_start()

        assert len(children) == 1, children
        assert children[0].returncode is not None, "the UI this start spawned was left running"
        assert not runtime.pid_alive(children[0].pid)
        # The service this start created is still undone.
        assert started.calls.count("stop_service") == 1, started.calls
    finally:
        _kill_children(children)


def _real_ui_children(monkeypatch, tmp_path, ui_pid_path):
    """Let cmd_start's real `start_ui` spawn a child that reports readiness and sleeps.

    Everything else stays as `_ui_refuses_to_start` wired it. The returned list
    fills with every UI child spawned, so a test can check the process itself.
    """

    # macOS may hide the environment of platform binaries such as /bin/sleep.
    sleeper = tmp_path / "ui_sleep.py"
    sleeper.write_text(
        "import os, time\n"
        "with open(os.environ['AVIBE_UI_BIND_RESULT_PATH'], 'x', encoding='ascii') as result:\n"
        "    result.write('listening')\n"
        "time.sleep(60)\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(vibe.runtime, "start_ui", _REAL_START_UI)
    monkeypatch.setattr(runtime, "ui_server_argv", lambda *args: [sys.executable, str(sleeper)])
    monkeypatch.setattr(runtime.paths, "get_runtime_ui_pid_path", lambda: ui_pid_path)
    children = []
    real_popen = runtime.subprocess.Popen

    class SpyPopen(real_popen):
        def __init__(self, args, *rest, **kwargs):
            super().__init__(args, *rest, **kwargs)
            if args == [sys.executable, str(sleeper)]:
                children.append(self)

    monkeypatch.setattr(runtime.subprocess, "Popen", SpyPopen)
    return children


def _kill_children(children) -> None:
    for child in children:
        if child.poll() is None:
            child.kill()
            child.wait(timeout=5)


def test_cmd_start_leaves_no_ui_running_when_interrupted_between_the_ui_record_and_its_capture(
    monkeypatch, tmp_path
):
    """The last gap in the UI handover, end to end, with a real UI child.

    `start_ui` used to capture the child only after `spawn_background` had
    returned it with its pid record written. A Ctrl-C in between left a live UI
    that `start_info` did not name, so the rollback -- which undoes only what it
    was told it created -- never stopped it. The capture now runs inside the
    spawn's guarded region; here a signal lands after the record and before the
    capture.
    """

    started = _ui_refuses_to_start(monkeypatch, reused=False)
    ui_pid_path = tmp_path / "vibe-ui.pid"
    children = _real_ui_children(monkeypatch, tmp_path, ui_pid_path)
    records_at_intrusion = []

    def interrupted_capture(self, pid, *, reused):
        records_at_intrusion.append(ui_pid_path.read_text(encoding="utf-8"))
        raise KeyboardInterrupt

    monkeypatch.setattr(runtime.ProcessStartInfo, "capture", interrupted_capture)

    try:
        with pytest.raises(KeyboardInterrupt):
            cli.cmd_start()

        assert len(children) == 1, children
        # The signal landed where it was aimed: the record already named the child.
        assert records_at_intrusion == [str(children[0].pid)]
        assert children[0].returncode is not None, "the UI this start spawned was left running"
        assert not runtime.pid_alive(children[0].pid)
        assert not ui_pid_path.exists(), "the record of a discarded UI was left behind"
        # The service this start created is still undone, and nothing claims success.
        assert started.calls.count("stop_service") == 1, started.calls
        assert "running" not in [entry[0] for entry in started.statuses], started.statuses
    finally:
        _kill_children(children)


def test_cmd_start_leaves_no_service_running_when_interrupted_between_its_reservation_and_its_capture(
    monkeypatch, tmp_path
):
    """The service side of the same boundary, through the real `start_service`.

    The reservation is what `stop_service()` finds, and the capture is what tells
    the rollback it created the service. A signal between the two used to leave
    a reserved service no rollback was asked about.
    """

    started = _ui_refuses_to_start(monkeypatch, reused=False)
    script = tmp_path / "avibe-service-probe.py"
    script.write_text("import time\ntime.sleep(60)\n", encoding="utf-8")
    monkeypatch.setattr(vibe.runtime, "start_service", _REAL_START_SERVICE)
    monkeypatch.setattr(
        runtime,
        "current_service_launcher",
        lambda: runtime.ServiceLauncher(python=sys.executable, main=str(script)),
    )
    # The real service a developer has running must not be seen as the holder.
    monkeypatch.setattr(runtime, "extra_service_process_pids", lambda **kwargs: [])
    monkeypatch.setattr(runtime, "maybe_systemd_scope_prefix", lambda: [])
    reservation = paths.get_runtime_pid_path()
    children = []
    real_popen = runtime.subprocess.Popen

    class SpyPopen(real_popen):
        def __init__(self, args, *rest, **kwargs):
            super().__init__(args, *rest, **kwargs)
            if str(script) in args:
                children.append(self)

    monkeypatch.setattr(runtime.subprocess, "Popen", SpyPopen)
    reservations_at_intrusion = []

    def interrupted_capture(self, pid, *, reused):
        reservations_at_intrusion.append(reservation.read_text(encoding="utf-8"))
        raise KeyboardInterrupt

    monkeypatch.setattr(runtime.ProcessStartInfo, "capture", interrupted_capture)

    try:
        with pytest.raises(KeyboardInterrupt):
            cli.cmd_start()

        assert len(children) == 1, children
        assert reservations_at_intrusion == [str(children[0].pid)]
        assert children[0].returncode is not None, "the service this start spawned was left running"
        assert not runtime.pid_alive(children[0].pid)
        assert not reservation.exists(), "the reservation of a discarded service was left behind"
        # Nothing was captured, so nothing is left for the rollback, and the UI
        # was never reached.
        assert started.calls == [], started.calls
    finally:
        _kill_children(children)


def test_cmd_start_rolls_back_a_real_ui_it_captured_through_its_record(monkeypatch, tmp_path):
    """Once captured, the UI is the rollback's to stop, and the rollback finds it.

    The other side of the handover boundary: a Ctrl-C after `start_ui` returned
    is `cmd_start`'s to undo, through the pid record the spawn wrote. The real
    `stop_ui` runs against the real child; it is only guarded so that a rollback
    asking for remote access to stop fails here instead of reaching it.
    """

    started = _ui_refuses_to_start(monkeypatch, reused=False, on_wait=KeyboardInterrupt())
    ui_pid_path = tmp_path / "vibe-ui.pid"
    children = _real_ui_children(monkeypatch, tmp_path, ui_pid_path)
    # Keep the real bind wait: a PID record alone doesn't mean the child has
    # reached its entry point when rollback checks its home. Stub only HTTP.
    monkeypatch.setattr(runtime, "SERVICE_SLOW_START_TIMEOUT_SECONDS", 5)
    monkeypatch.setattr(runtime, "wait_for_ui_server", lambda host, port: True)
    monkeypatch.setattr(runtime, "_wait_for_ui_and_service", lambda *_a: True)

    def stop_ui(**kwargs):
        started.calls.append("stop_ui")
        assert kwargs == {"stop_remote_access": False}, kwargs
        return _REAL_STOP_UI(**kwargs)

    monkeypatch.setattr(vibe.runtime, "stop_ui", stop_ui)

    try:
        with pytest.raises(KeyboardInterrupt):
            cli.cmd_start()

        assert len(children) == 1, children
        assert "wait_for_service_ready" in started.calls, started.calls
        # Stopped by the rollback's managed SIGTERM, not by this test's cleanup.
        assert children[0].wait(timeout=5) == -signal.SIGTERM
        assert not ui_pid_path.exists()
        assert started.calls.index("stop_ui") < started.calls.index("stop_service"), started.calls
    finally:
        _kill_children(children)


def test_cmd_start_keeps_the_service_it_started_once_the_start_finished(monkeypatch):
    """The region ends with the start, and a finished start is never undone.

    This is the boundary the guard must not overrun: a start that returned has
    handed its Runtime over to whoever asked for it -- both processes stay up.
    """

    started = _ui_refuses_to_start(monkeypatch, reused=False, ui_outcome=5678)
    from vibe import install_generations

    collected = []
    monkeypatch.setattr(
        install_generations, "collect_install_generations",
        lambda launcher: collected.append(launcher),
    )

    assert cli.cmd_start() == 0

    assert "stop_service" not in started.calls, (
        f"cmd_start rolled back a start that had already succeeded: {started.calls}"
    )
    assert "stop_ui" not in started.calls, (
        f"cmd_start stopped the UI of a start that had already succeeded: {started.calls}"
    )
    assert len(collected) == 1


def test_ui_pid_probe_accepts_only_a_verified_ui_process(monkeypatch, tmp_path):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    cli.paths.get_runtime_ui_pid_path().parent.mkdir(parents=True, exist_ok=True)
    cli.paths.get_runtime_ui_pid_path().write_text("4321\n", encoding="utf-8")

    monkeypatch.setattr(vibe.runtime, "pid_alive", lambda pid: pid == 4321)
    monkeypatch.setattr(vibe.runtime, "_pid_matches_ui_server", lambda pid: True)
    assert vibe.runtime.ui_pid_file_points_to_running_ui() is True

    monkeypatch.setattr(vibe.runtime, "_pid_matches_ui_server", lambda pid: False)
    assert vibe.runtime.ui_pid_file_points_to_running_ui() is False


def test_service_lifecycle_doctor_warns_when_pidfile_missing_but_lock_owner_exists(monkeypatch, tmp_path):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    cli.paths.ensure_data_dirs()
    vibe.runtime.write_status("running", "pid missing", None, None)
    monkeypatch.setattr(vibe.runtime, "resolve_service_owner_pid", lambda include_starting=False: 1234)
    monkeypatch.setattr(vibe.runtime, "service_lock_holder_pid", lambda: 1234)
    monkeypatch.setattr(vibe.runtime, "extra_service_process_pids", lambda owner_pid=None, include_unverified=False: [])

    items = cli._service_lifecycle_items()

    messages = [item["message"] for item in items if item["status"] == "warn"]
    assert any("pid file does not match" in message for message in messages)
    assert any("Runtime status service_pid does not match" in message for message in messages)


def test_service_lifecycle_doctor_warns_when_extra_service_process_exists(monkeypatch, tmp_path):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    cli.paths.ensure_data_dirs()
    vibe.runtime.write_status("running", "healthy", 1234, None)
    monkeypatch.setattr(vibe.runtime, "resolve_service_owner_pid", lambda include_starting=False: 1234)
    monkeypatch.setattr(vibe.runtime, "service_lock_holder_pid", lambda: 1234)
    monkeypatch.setattr(
        vibe.runtime,
        "extra_service_process_pids",
        lambda owner_pid=None, include_unverified=False: [2222] if not include_unverified else [2222],
    )

    items = cli._service_lifecycle_items()

    messages = [item["message"] for item in items if item["status"] == "warn"]
    assert any("Extra Avibe service process detected" in message and "2222" in message for message in messages)
    warning = next(item for item in items if item.get("code") == "runtime.extra_service_process")
    assert warning["repair"]["target"] == "duplicate-service-processes"


def test_fast_service_lifecycle_doctor_skips_extra_process_scan(monkeypatch, tmp_path):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    cli.paths.ensure_data_dirs()
    vibe.runtime.write_status("running", "healthy", 1234, None)
    monkeypatch.setattr(vibe.runtime, "resolve_service_owner_pid", lambda include_starting=False: 1234)
    monkeypatch.setattr(vibe.runtime, "service_lock_holder_pid", lambda: 1234)

    def fail_process_scan(*args, **kwargs):
        raise AssertionError("fast diagnostics must not scan service processes")

    monkeypatch.setattr(vibe.runtime, "extra_service_process_pids", fail_process_scan)

    items = cli._service_lifecycle_items(detect_extra_processes=False)

    skipped = next(item for item in items if item.get("code") == "runtime.deep_service_process_scan_skipped")
    assert skipped["status"] == "pass"


def test_home_migration_doctor_warns_when_legacy_home_is_unmigrated(monkeypatch, tmp_path):
    home = tmp_path / "home"
    legacy_home = home / ".vibe_remote"
    legacy_home.mkdir(parents=True)
    monkeypatch.delenv("AVIBE_HOME", raising=False)
    monkeypatch.setattr(Path, "home", lambda: home)
    monkeypatch.setenv("HOME", str(home))

    items = cli._home_migration_items()

    warning = next(item for item in items if item.get("code") == "runtime.legacy_home_unmigrated")
    assert warning["status"] == "warn"
    assert warning["repair"]["target"] == "home-migration"


def test_service_install_doctor_warns_when_service_uses_legacy_package(monkeypatch):
    monkeypatch.setattr(cli, "_current_cli_install_family", lambda: cli.PACKAGE_NAME)
    monkeypatch.setattr(vibe.runtime, "resolve_service_owner_pid", lambda include_starting=False: 1234)
    monkeypatch.setattr(vibe.runtime, "extra_service_process_pids", lambda owner_pid=None: [])
    monkeypatch.setattr(
        vibe.runtime,
        "get_process_command",
        lambda pid: "/home/test/.local/share/uv/tools/vibe-remote/bin/python "
        "/home/test/.local/share/uv/tools/vibe-remote/lib/python3.13/site-packages/vibe/service_main.py",
    )

    items = cli._service_install_family_items()

    warning = next(item for item in items if item.get("code") == "runtime.stale_install_process")
    assert warning["repair"]["target"] == "stale-install-runtime"


def test_fast_service_install_doctor_skips_extra_process_scan(monkeypatch):
    monkeypatch.setattr(cli, "_current_cli_install_family", lambda: cli.PACKAGE_NAME)
    monkeypatch.setattr(vibe.runtime, "resolve_service_owner_pid", lambda include_starting=False: None)

    def fail_process_scan(*args, **kwargs):
        raise AssertionError("fast diagnostics must not scan service processes")

    monkeypatch.setattr(vibe.runtime, "extra_service_process_pids", fail_process_scan)

    items = cli._service_install_family_items(detect_extra_processes=False)

    assert any(item["status"] == "pass" for item in items)


def test_tool_family_detection_resolves_uv_tool_launcher_symlink(tmp_path):
    tool_root = tmp_path / ".local" / "share" / "uv" / "tools" / "avibe-os"
    bin_dir = tool_root / "bin"
    bin_dir.mkdir(parents=True)
    vibe_bin = bin_dir / "vibe"
    vibe_bin.write_text("#!/bin/sh\n", encoding="utf-8")
    vibe_bin.chmod(0o755)
    shim = tmp_path / ".local" / "bin" / "vibe"
    shim.parent.mkdir(parents=True)
    shim.symlink_to(vibe_bin)

    assert cli._tool_family_from_text(str(shim)) == cli.PACKAGE_NAME


def test_current_cli_install_family_resolves_cached_launcher_symlink(monkeypatch, tmp_path):
    tool_root = tmp_path / ".local" / "share" / "uv" / "tools" / "avibe-os"
    bin_dir = tool_root / "bin"
    bin_dir.mkdir(parents=True)
    vibe_bin = bin_dir / "vibe"
    vibe_bin.write_text("#!/bin/sh\n", encoding="utf-8")
    vibe_bin.chmod(0o755)
    shim = tmp_path / ".local" / "bin" / "vibe"
    shim.parent.mkdir(parents=True)
    shim.symlink_to(vibe_bin)
    monkeypatch.setattr(cli.sys, "executable", "/usr/bin/python3")
    monkeypatch.setenv(cli.CURRENT_VIBE_EXECUTABLE_ENV, str(shim))
    monkeypatch.setattr(cli, "_path_entries_for_executable", lambda name: [])

    assert cli._current_cli_install_family() == cli.PACKAGE_NAME


def test_repair_duplicate_service_processes_stops_only_extra_process(monkeypatch):
    stopped = []
    paths.ensure_data_dirs()
    monkeypatch.setattr(vibe.runtime, "service_instance_lock_attached_to_process", lambda: False)
    monkeypatch.setattr(vibe.runtime, "resolve_service_owner_pid", lambda include_starting=False: 1234)
    monkeypatch.setattr(vibe.runtime, "extra_service_process_pids", lambda owner_pid=None: [2222])
    monkeypatch.setattr(vibe.runtime, "stop_pid", lambda pid, timeout=5: stopped.append(pid) or True)
    monkeypatch.setattr(cli, "_write_refreshed_runtime_status", lambda: None)

    result = cli._repair_duplicate_service_processes()

    assert result["status"] == "repaired"
    assert stopped == [2222]
    assert result["stopped_pids"] == [2222]


def _stub_repair_service_restart(monkeypatch, *, live_ui_pid):
    """Wire _start_service_after_repair onto fakes and record what each side got."""

    calls = {"started_service": [], "started_ui": [], "stopped_ui": 0}
    monkeypatch.setattr(
        vibe.runtime,
        "start_service",
        lambda *args, **kwargs: calls["started_service"].append((args, kwargs)) or 4321,
    )
    monkeypatch.setattr(vibe.runtime, "read_status", lambda: {"ui_pid": live_ui_pid})
    monkeypatch.setattr(vibe.runtime, "write_status", lambda *args, **kwargs: None)

    def _stop_ui(*args, **kwargs):
        calls["stopped_ui"] += 1

    monkeypatch.setattr(vibe.runtime, "stop_ui", _stop_ui)
    monkeypatch.setattr(vibe.runtime, "effective_ui_bind_host", lambda config: "127.0.0.1")
    monkeypatch.setattr(
        cli,
        "_ensure_config",
        lambda: SimpleNamespace(ui=SimpleNamespace(setup_port=5123)),
    )
    monkeypatch.setattr(
        vibe.runtime,
        "start_ui",
        lambda *args, **kwargs: calls["started_ui"].append((args, kwargs)) or 5432,
    )
    return calls


def test_repair_leaves_the_ui_alone_when_none_is_running(monkeypatch):
    calls = _stub_repair_service_restart(monkeypatch, live_ui_pid=None)

    result = cli._start_service_after_repair("duplicate-service-processes", "ok", "failed", stopped_pids=[2222])

    assert result["status"] == "repaired"
    assert calls["stopped_ui"] == 0
    assert calls["started_ui"] == []


def test_repair_does_not_attempt_an_unrelated_ui_restart(monkeypatch):
    calls = _stub_repair_service_restart(monkeypatch, live_ui_pid=9999)
    monkeypatch.setattr(
        vibe.runtime,
        "start_ui",
        lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("port busy")),
    )

    result = cli._start_service_after_repair("duplicate-service-processes", "ok", "failed", stopped_pids=[2222])

    # A UI launcher failure is irrelevant: service repair never invokes it.
    assert result["status"] == "repaired"
    assert calls["started_service"]
    assert calls["stopped_ui"] == 0


def test_repair_stale_install_runtime_stops_only_legacy_extra_process(monkeypatch):
    stopped = []
    refreshed = []
    paths.ensure_data_dirs()
    monkeypatch.setattr(vibe.runtime, "service_instance_lock_attached_to_process", lambda: False)
    monkeypatch.setattr(cli, "_current_cli_install_family", lambda: cli.PACKAGE_NAME)
    monkeypatch.setattr(vibe.runtime, "resolve_service_owner_pid", lambda include_starting=False: 1111)
    monkeypatch.setattr(vibe.runtime, "extra_service_process_pids", lambda owner_pid=None: [2222])
    monkeypatch.setattr(
        vibe.runtime,
        "get_process_command",
        lambda pid: {
            1111: "/home/test/.local/share/uv/tools/avibe-os/bin/python service_main.py",
            2222: "/home/test/.local/share/uv/tools/vibe-remote/bin/python service_main.py",
        }[pid],
    )
    monkeypatch.setattr(vibe.runtime, "stop_pid", lambda pid, timeout=5: stopped.append(pid) or True)
    monkeypatch.setattr(vibe.runtime, "start_service", lambda: (_ for _ in ()).throw(AssertionError("must not restart current owner")))
    monkeypatch.setattr(cli, "_write_refreshed_runtime_status", lambda: refreshed.append(True))

    result = cli._repair_stale_install_runtime()

    assert result["status"] == "repaired"
    assert stopped == [2222]
    assert refreshed == [True]


def test_repair_stale_install_runtime_restarts_when_legacy_owner_is_stopped(monkeypatch):
    stopped = []
    statuses = []
    paths.ensure_data_dirs()
    monkeypatch.setattr(vibe.runtime, "service_instance_lock_attached_to_process", lambda: False)
    monkeypatch.setattr(cli, "_current_cli_install_family", lambda: cli.PACKAGE_NAME)
    monkeypatch.setattr(vibe.runtime, "resolve_service_owner_pid", lambda include_starting=False: 1111)
    monkeypatch.setattr(vibe.runtime, "extra_service_process_pids", lambda owner_pid=None: [])
    monkeypatch.setattr(
        vibe.runtime,
        "get_process_command",
        lambda pid: "/home/test/.local/share/uv/tools/vibe-remote/bin/python service_main.py",
    )
    monkeypatch.setattr(vibe.runtime, "stop_pid", lambda pid, timeout=5: stopped.append(pid) or True)
    monkeypatch.setattr(vibe.runtime, "start_service", lambda **kwargs: 3333)
    monkeypatch.setattr(vibe.runtime, "read_status", lambda: {"ui_pid": 4444})
    monkeypatch.setattr(vibe.runtime, "write_status", lambda *args: statuses.append(args))

    result = cli._repair_stale_install_runtime()

    assert result["status"] == "repaired"
    assert stopped == [1111]
    assert result["service_pid"] == 3333
    assert statuses == [("running", "pid=3333", 3333, 4444)]


def test_repair_stale_install_runtime_restarts_after_lockless_legacy_stopped(monkeypatch):
    stopped = []
    statuses = []
    paths.ensure_data_dirs()
    monkeypatch.setattr(vibe.runtime, "service_instance_lock_attached_to_process", lambda: False)
    monkeypatch.setattr(cli, "_current_cli_install_family", lambda: cli.PACKAGE_NAME)
    monkeypatch.setattr(vibe.runtime, "resolve_service_owner_pid", lambda include_starting=False: None)
    monkeypatch.setattr(vibe.runtime, "extra_service_process_pids", lambda owner_pid=None: [2222])
    monkeypatch.setattr(
        vibe.runtime,
        "get_process_command",
        lambda pid: "/home/test/.local/share/uv/tools/vibe-remote/bin/python service_main.py",
    )
    monkeypatch.setattr(vibe.runtime, "stop_pid", lambda pid, timeout=5: stopped.append(pid) or True)
    monkeypatch.setattr(vibe.runtime, "start_service", lambda **kwargs: 3333)
    monkeypatch.setattr(vibe.runtime, "read_status", lambda: {"ui_pid": 4444})
    monkeypatch.setattr(vibe.runtime, "write_status", lambda *args: statuses.append(args))

    result = cli._repair_stale_install_runtime()

    assert result["status"] == "repaired"
    assert stopped == [2222]
    assert result["service_pid"] == 3333
    assert statuses == [("running", "pid=3333", 3333, 4444)]


def test_repair_stale_install_runtime_reports_failed_when_restart_fails(monkeypatch):
    stopped = []
    refreshed = []
    paths.ensure_data_dirs()
    monkeypatch.setattr(vibe.runtime, "service_instance_lock_attached_to_process", lambda: False)
    monkeypatch.setattr(cli, "_current_cli_install_family", lambda: cli.PACKAGE_NAME)
    monkeypatch.setattr(vibe.runtime, "resolve_service_owner_pid", lambda include_starting=False: 1111)
    monkeypatch.setattr(vibe.runtime, "extra_service_process_pids", lambda owner_pid=None: [])
    monkeypatch.setattr(
        vibe.runtime,
        "get_process_command",
        lambda pid: "/home/test/.local/share/uv/tools/vibe-remote/bin/python service_main.py",
    )
    monkeypatch.setattr(vibe.runtime, "stop_pid", lambda pid, timeout=5: stopped.append(pid) or True)
    monkeypatch.setattr(vibe.runtime, "start_service", lambda: (_ for _ in ()).throw(RuntimeError("boom")))
    monkeypatch.setattr(cli, "_write_refreshed_runtime_status", lambda: refreshed.append(True))

    result = cli._repair_stale_install_runtime()

    assert result["status"] == "failed"
    assert "failed to start" in result["message"]
    assert stopped == [1111]
    assert result["stopped_pids"] == [1111]
    assert refreshed == [True]


def test_repair_home_migration_skips_empty_home_without_initializing(monkeypatch, tmp_path):
    home = tmp_path / "home"
    monkeypatch.delenv("AVIBE_HOME", raising=False)
    monkeypatch.setattr(Path, "home", lambda: home)
    monkeypatch.setenv("HOME", str(home))

    result = cli._repair_home_migration()

    assert result["status"] == "skipped"
    assert not (home / ".avibe").exists()
    assert not (home / ".vibe_remote").exists()


def test_repair_doctor_targets_skips_empty_home_without_post_doctor(monkeypatch, tmp_path):
    home = tmp_path / "home"
    monkeypatch.delenv("AVIBE_HOME", raising=False)
    monkeypatch.setattr(Path, "home", lambda: home)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(cli, "_doctor", lambda: (_ for _ in ()).throw(AssertionError("skipped repair must not run doctor")))

    result = cli._repair_doctor_targets(["home-migration"], dry_run=False)

    assert result["ok"] is True
    assert result["results"][0]["status"] == "skipped"
    assert "doctor" not in result
    assert not (home / ".avibe").exists()
    assert not (home / ".vibe_remote").exists()


def test_repair_all_targets_skips_empty_home_without_initializing(monkeypatch, tmp_path):
    home = tmp_path / "home"
    monkeypatch.delenv("AVIBE_HOME", raising=False)
    monkeypatch.setattr(Path, "home", lambda: home)
    monkeypatch.setenv("HOME", str(home))

    def fail_probe(*args, **kwargs):
        raise AssertionError("empty-home repair must not probe runtime state")

    monkeypatch.setattr(vibe.runtime, "resolve_service_owner_pid", fail_probe)
    monkeypatch.setattr(vibe.runtime, "extra_service_process_pids", fail_probe)
    monkeypatch.setattr(cli, "_current_cli_install_family", fail_probe)
    monkeypatch.setattr(cli, "_doctor", fail_probe)

    result = cli._repair_doctor_targets([], dry_run=False)

    assert result["ok"] is True
    assert {item["status"] for item in result["results"]} == {"skipped"}
    assert "doctor" not in result
    assert not (home / ".avibe").exists()
    assert not (home / ".vibe_remote").exists()


def test_repair_home_migration_fails_when_compatibility_symlink_is_missing(monkeypatch, tmp_path):
    home = tmp_path / "home"
    avibe_home = home / ".avibe"
    legacy_home = home / ".vibe_remote"
    legacy_home.mkdir(parents=True)
    monkeypatch.delenv("AVIBE_HOME", raising=False)
    monkeypatch.setattr(Path, "home", lambda: home)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(cli.paths, "migrate_default_home", lambda: legacy_home.rename(avibe_home) or avibe_home)
    monkeypatch.setattr(
        cli.paths,
        "ensure_data_dirs",
        lambda: (_ for _ in ()).throw(AssertionError("failed migration must not declare data dirs ready")),
    )

    result = cli._repair_home_migration()

    assert result["status"] == "failed"
    assert "compatibility symlink" in result["message"]
    assert avibe_home.exists()
    assert not legacy_home.exists()


def test_repair_stale_restart_state_removes_marker(monkeypatch):
    paths.ensure_data_dirs()
    restart_path = runtime.get_restart_status_path()
    runtime.write_json(restart_path, {"state": "running", "supervisor_pid": 4242})
    old_timestamp = time.time() - 120
    os.utime(restart_path, (old_timestamp, old_timestamp))
    monkeypatch.setattr(vibe.runtime, "pid_alive", lambda pid: False)
    refreshed = []
    monkeypatch.setattr(cli, "_write_refreshed_runtime_status", lambda: refreshed.append(True))

    result = cli._repair_stale_restart_state()

    assert result["status"] == "repaired"
    assert not restart_path.exists()
    assert refreshed == [True]


def test_repair_stale_restart_state_removes_old_marker_without_start_time(monkeypatch):
    paths.ensure_data_dirs()
    restart_path = runtime.get_restart_status_path()
    runtime.write_json(restart_path, {"state": "running", "supervisor_pid": 4242})
    old_timestamp = time.time() - 120
    os.utime(restart_path, (old_timestamp, old_timestamp))
    monkeypatch.setattr(vibe.runtime, "pid_alive", lambda pid: True)
    monkeypatch.setattr(
        vibe.runtime,
        "process_create_time",
        lambda pid: (_ for _ in ()).throw(AssertionError("missing start time should use marker age")),
    )
    refreshed = []
    monkeypatch.setattr(cli, "_write_refreshed_runtime_status", lambda: refreshed.append(True))

    result = cli._repair_stale_restart_state()

    assert result["status"] == "repaired"
    assert not restart_path.exists()
    assert refreshed == [True]


def _restart_status_payload(**overrides) -> dict:
    """Return the status the restart supervisor writes, defaulted to a failure."""

    payload = {
        "ok": False,
        "job_id": "0d1f2e3a4b5c",
        "supervisor_pid": 4242,
        "supervisor_start_token": "1.0",
        "state": "failed",
        "trigger": "auto-update",
        "delay_seconds": 0.0,
        "scope": "all",
        "old_pid": 111,
        "new_pid": None,
        "log_path": "/tmp/vibe-restart-0d1f2e3a4b5c.log",
        "error": "start runtime failed: Config 'model_hub'\n  contains unknown fields",
        "created_at": "2026-08-11T04:50:31Z",
        "stage_durations": {"restart_total_seconds": 1.5},
    }
    payload.update(overrides)
    return payload


def _seed_restart_status(payload: dict, *, age_seconds: float = 0.0) -> Path:
    paths.ensure_data_dirs()
    restart_path = runtime.get_restart_status_path()
    runtime.write_json(restart_path, payload)
    if age_seconds:
        stamp = time.time() - age_seconds
        os.utime(restart_path, (stamp, stamp))
    return restart_path


def _stub_service_liveness(
    monkeypatch,
    *,
    owner_pid=None,
    starting_pid=None,
    extra_pids=(),
    lock_held=None,
    holder_finished_starting=True,
):
    """Describe a machine state, and let the real predicates read it.

    Stubbing ``verified_service_running`` itself would only assert which helper
    doctor calls. These are the sources underneath it and underneath the broader
    ``service_process_running``, so a test can name a machine state -- a lock
    owner, a pid that only reserved itself, a stray process -- and assert the
    verdict the real predicates produce for it.

    ``lock_held`` defaults to whether a lock owner was named, which is the usual
    case. Pass it True with no ``owner_pid`` for the state where the two come
    apart: the lock is held but its record answers no pid, either because the
    service has not written it yet or because it was corrupted.

    ``holder_finished_starting`` is the holder's own report, and it is a separate
    axis from the lock because the lock is taken before the database is migrated:
    a holder can occupy the instance for days without ever having finished
    starting. Describing a lock owner without it would describe only half a
    machine state.
    """

    reserved = owner_pid if starting_pid is None else starting_pid
    holds_lock = owner_pid is not None if lock_held is None else lock_held

    def resolve_owner(*, include_starting=False, **_kwargs):
        return reserved if include_starting else owner_pid

    monkeypatch.setattr(vibe.runtime, "resolve_service_owner_pid", resolve_owner)
    monkeypatch.setattr(vibe.runtime, "extra_service_process_pids", lambda *_a, **_kw: list(extra_pids))
    monkeypatch.setattr(vibe.runtime, "service_instance_lock_available", lambda **kwargs: (not holds_lock, owner_pid))
    monkeypatch.setattr(
        vibe.runtime,
        "service_instance_started",
        lambda pid: holder_finished_starting and pid == owner_pid,
    )


@pytest.mark.parametrize(
    "age_seconds",
    [0.0, cli.DOCTOR_RESTART_RESULT_RETENTION_SECONDS + 60],
    ids=["fresh", "past-retention"],
)
def test_recorded_restart_failure_with_no_service_is_a_doctor_failure(monkeypatch, age_seconds):
    """A restart that failed and left nothing running is a failure at any age.

    Age is what used to decide the verdict, so both sides of the retention
    boundary are exercised against the same recorded failure: while the instance
    is down, neither side may call it healthy nor offer to delete the one record
    of why it is down.
    """

    _seed_restart_status(_restart_status_payload(), age_seconds=age_seconds)
    _stub_service_liveness(monkeypatch)

    items = cli._restart_state_items()

    assert [item["status"] for item in items] == ["fail"]
    item = items[0]
    assert item["code"] == "runtime.restart_failed"
    assert "model_hub" in item["message"]
    assert "\n" not in item["message"]
    assert "vibe-restart-0d1f2e3a4b5c.log" in item["message"]
    assert not item.get("repairable")
    assert "stale-restart-state" not in item.get("action", "")


def test_the_failure_action_only_tells_the_reader_to_run_real_commands(monkeypatch):
    """Every command the action names is one the reader can actually run.

    An action is actionable on its own or not at all. An earlier revision of this
    told the reader to "apply the extra-service-process repair listed in this
    report", which is a dependency on what else got rendered: that item is behind
    `--deep`, and the default run is exactly where a reader of this item lands, so
    the instruction resolved to nothing. Naming the command instead is the fix, and
    parsing it here is what keeps the name honest -- a renamed or misspelled repair
    target fails against the real parser rather than against a user who is already
    down. Extracted rather than asserted literally, so a command added to this text
    later is checked too.
    """

    _seed_restart_status(_restart_status_payload())
    _stub_service_liveness(monkeypatch)

    action = cli._restart_state_items()[0]["action"]
    commands = [text for text in re.findall(r"`([^`]+)`", action) if text.startswith("vibe ")]
    assert commands, f"the action names no runnable command: {action}"

    parser = cli.build_parser()
    for command in commands:
        parser.parse_args(shlex.split(command)[1:])

    assert "vibe doctor repair duplicate-service-processes" in commands

    # No command twice. `duplicate-service-processes` starts a clean service on
    # the no-owner path it is prescribed for, so a trailing "then start again"
    # earns `ServiceAlreadyRunningError` and reads as a recovery that failed --
    # which is why this asserts the shape rather than that one wording: any
    # repair that already does what a later step repeats fails here.
    assert len(commands) == len(set(commands)), f"the action asks for a command twice: {commands}"


@pytest.mark.parametrize(
    ("liveness", "expected"),
    [
        ({}, "fail"),
        ({"starting_pid": 5555}, "fail"),
        ({"extra_pids": (7777,)}, "fail"),
        ({"starting_pid": 5555, "extra_pids": (5555,)}, "fail"),
        ({"owner_pid": 4321, "holder_finished_starting": False}, "fail"),
        ({"lock_held": True}, "fail"),
        ({"owner_pid": 4321}, "warn"),
        ({"owner_pid": 4321, "extra_pids": (7777,)}, "warn"),
    ],
    ids=[
        "nothing-running",
        "pid-reserved-but-never-locked",
        "stray-process-holding-no-lock",
        "half-started-child-both-reserved-and-scanned",
        "lock-owner-still-starting",
        "lock-held-but-its-record-answers-no-pid",
        "lock-owner-that-finished-starting",
        "that-owner-beside-a-stray-process",
    ],
)
def test_a_restart_failure_is_downtime_until_a_started_service_says_otherwise(monkeypatch, liveness, expected):
    """One record against every liveness shape: only a service that finished starting ends downtime.

    The shapes that hold no lock are the wreckage a failed restart leaves: a pid
    that reserved itself and never acquired the lock, a stray process the scan can
    see, or one child that is both. Reading any of them as a running service would
    suppress the very failure that produced it.

    The two lock-holding failures are the ones this PR exists for. A holder is not
    a service by virtue of holding the lock, because the lock is taken before the
    database is migrated: the fifth shape is a process that took it and hung in a
    migration, which is #1567's eight-day outage, and the sixth is a holder whose
    record answers no pid, so nothing it did can be verified at all. Both occupy
    the instance without serving it, and calling either one recovery is how the
    outage stayed invisible behind a green health check.

    Only a holder that published its own start ends the failure -- with or without
    a stray process beside it, which is a separate item's problem.
    """

    _seed_restart_status(
        _restart_status_payload(),
        age_seconds=cli.DOCTOR_RESTART_RESULT_RETENTION_SECONDS + 60,
    )
    _stub_service_liveness(monkeypatch, **liveness)

    items = cli._restart_state_items()

    assert [item["status"] for item in items] == [expected]
    if expected == "warn":
        assert items[0]["repair"]["target"] == "stale-restart-state"


@pytest.mark.parametrize(
    "extra",
    [{}, {"service_alive": True}, {"service_alive": False}, {"whatever_a_future_writer_adds": True}],
    ids=["bare", "claims-a-service-survived", "claims-nothing-survived", "an-unknown-field"],
)
def test_only_live_facts_decide_downtime_not_what_the_record_claims(monkeypatch, extra):
    """No field in the record can talk doctor out of a verdict about right now.

    A record is written at failure time and read arbitrarily later, so anything it
    says about what was alive is a snapshot that may since have been falsified --
    by a child that took the lock after the supervisor gave up, or by any later
    start. The rule reads the record for the outcome and the machine for liveness,
    and nothing else. Seeded with the field a previous revision of this PR wrote,
    both ways round, so a record produced by any version reaches the same verdict.
    """

    _seed_restart_status(
        {**_restart_status_payload(), **extra},
        age_seconds=cli.DOCTOR_RESTART_RESULT_RETENTION_SECONDS + 60,
    )
    _stub_service_liveness(monkeypatch)

    assert [item["status"] for item in cli._restart_state_items()] == ["fail"]


def test_restart_state_items_classify_non_failures_without_probing_the_service(monkeypatch):
    """A record the supervisor did not fail keeps the classification it always had.

    The probes raise instead of returning a pid so this also pins the
    short-circuit: only a recorded failure may cost doctor a process probe.
    """

    def fail_probe(*args, **kwargs):
        raise AssertionError("classifying a non-failure must not probe the service")

    monkeypatch.setattr(vibe.runtime, "resolve_service_owner_pid", fail_probe)
    monkeypatch.setattr(vibe.runtime, "extra_service_process_pids", fail_probe)
    succeeded = _restart_status_payload(ok=True, state="succeeded", error=None, new_pid=222)

    _seed_restart_status(succeeded)
    assert [item["status"] for item in cli._restart_state_items()] == ["pass"]

    _seed_restart_status(succeeded, age_seconds=cli.DOCTOR_RESTART_RESULT_RETENTION_SECONDS + 60)
    stale = cli._restart_state_items()
    assert [item["status"] for item in stale] == ["warn"]
    assert stale[0]["repair"]["target"] == "stale-restart-state"


def test_doctor_repair_dry_run_does_not_probe_runtime(monkeypatch):
    def fail_runtime_probe(*args, **kwargs):
        raise AssertionError("dry-run must not touch runtime probes")

    monkeypatch.setattr(vibe.runtime, "resolve_service_owner_pid", fail_runtime_probe)

    result = cli._repair_doctor_targets(["duplicate-service-processes"], dry_run=True)

    assert result["ok"] is True
    assert result["results"][0]["status"] == "planned"


def test_show_runtime_doctor_fast_mode_reports_local_state_without_network(monkeypatch):
    status = {
        "provider": "manifest-cache",
        "platform": "linux-x64",
        "explicit_command": None,
        "node_available": True,
        "node_version": "22.14.0",
        "node_supported": True,
        "manifest": {"runtime_version": "runtime-ref"},
        "archive": {
            "name": "vibe-show-runtime-node-linux-x64.tgz",
            "url": "https://github.com/avibe-bot/avibe/releases/download/v3.0.5/vibe-show-runtime-node-linux-x64.tgz",
        },
        "install": {"state": "absent", "install_dir": None},
    }
    manager = SimpleNamespace(
        status=lambda: status,
        probe_archive_reachability=lambda: (_ for _ in ()).throw(AssertionError("fast Doctor must not probe network")),
    )
    monkeypatch.setattr("core.show_runtime.ShowRuntimeManager", lambda **_kwargs: manager)

    items = cli._show_runtime_doctor_items(deep=False)

    assert next(item for item in items if item.get("code") == "show_runtime.not_ready")["repair"]["target"] == "show-runtime"
    assert next(item for item in items if item.get("code") == "show_runtime.archive_probe_skipped")["status"] == "pass"


@pytest.mark.parametrize("language", ["en", "zh"])
def test_show_runtime_doctor_retires_legacy_source_with_actionable_replacement(
    monkeypatch,
    language,
):
    manager = SimpleNamespace(
        status=lambda: {
            "provider": "github",
            "platform": "linux-x64",
            "explicit_command": None,
            "node_available": True,
            "node_supported": True,
            "install": {"state": "absent", "install_dir": None},
        },
        archive_cache_status=lambda: {"candidate_count": 0, "candidate_bytes": 0, "skipped_reason": None},
    )
    monkeypatch.setattr("core.show_runtime.ShowRuntimeManager", lambda **_kwargs: manager)

    items = cli._show_runtime_doctor_items(language=language, deep=False)

    failure = next(item for item in items if item.get("code") == "show_runtime.provider_unsupported")
    assert failure["status"] == "fail"
    assert failure["action"] == cli.i18n_t("runtime.doctor.providerUnsupportedAction", language)


def test_show_runtime_doctor_reports_skipped_archive_inspection_as_warn(monkeypatch):
    status = {
        "provider": "manifest-cache",
        "platform": "linux-x64",
        "explicit_command": None,
        "node_available": True,
        "node_version": "22.14.0",
        "node_supported": True,
        "manifest": {"runtime_version": "runtime-ref"},
        "archive": {
            "name": "vibe-show-runtime-node-linux-x64.tgz",
            "url": "https://github.com/avibe-bot/avibe/releases/download/v3.0.5/vibe-show-runtime-node-linux-x64.tgz",
        },
        "installed": True,
    }
    manager = SimpleNamespace(
        status=lambda: status,
        probe_archive_reachability=lambda: (_ for _ in ()).throw(AssertionError("fast Doctor must not probe network")),
        archive_cache_status=lambda: {
            "candidate_count": 0,
            "candidate_bytes": 0,
            "skipped_reason": "runtime_install_already_running",
        },
    )
    monkeypatch.setattr("core.show_runtime.ShowRuntimeManager", lambda **_kwargs: manager)

    items = cli._show_runtime_doctor_items(deep=False)

    skipped = next(item for item in items if item.get("code") == "show_runtime.archive_cache_skipped")
    assert skipped["status"] == "warn"
    clean = [item for item in items if item.get("code") == "show_runtime.archive_cache_clean"]
    assert not clean  # an uninspected cache must not be reported as clean


def test_managed_dependencies_doctor_uses_one_status_contract(monkeypatch):
    offline_calls: list[bool] = []

    def status(*, offline=False):
        offline_calls.append(offline)
        return {
            "deps": [
                {"id": "askill", "required": True, "installed": False, "status": "missing"},
                {"id": "avault", "required": True, "installed": True, "status": "ready", "version": "0.1.6"},
                {
                    "id": "model-hub-engine",
                    "required": True,
                    "installed": False,
                    "status": "upgrade_required",
                    "version": "v7.2.105",
                },
                {"id": "show-runtime", "required": True, "installed": False, "status": "missing"},
                {"id": "tmux", "required": False, "installed": False, "status": "missing"},
                {"id": "git-runtime", "required": False, "installed": True, "status": "ready"},
                {"id": "node", "required": True, "installed": False, "status": "missing"},
            ]
        }

    monkeypatch.setattr(vibe.api, "dependencies_status", status)
    monkeypatch.setattr(vibe.api, "askill_auto_install_supported", lambda: True)

    items = cli._managed_dependencies_doctor_items(deep=False)

    assert offline_calls == [True]
    assert next(item for item in items if item.get("code") == "dependencies.askill.not_ready")["repair"]["target"] == "askill"
    assert next(item for item in items if item.get("code") == "dependencies.avault.ready")["status"] == "pass"
    assert next(
        item for item in items if item.get("code") == "dependencies.model-hub-engine.not_ready"
    )["repair"]["target"] == "model-hub-engine"
    assert next(item for item in items if item.get("code") == "dependencies.git-runtime.ready")["status"] == "pass"
    assert next(item for item in items if item.get("code") == "dependencies.tmux.not_ready")["status"] == "warn"
    assert next(item for item in items if item.get("code") == "dependencies.node.not_ready")["status"] == "fail"


@pytest.mark.parametrize(
    ("node_dep", "expected_code", "status_override", "expect_not_ready", "expect_repair"),
    [
        ({"id": "node", "required": False, "installed": False, "status": "not_required"}, None, {"node_managed_available": True}, False, False),
        ({"id": "node", "required": False, "installed": False, "status": "not_required"}, None, {"node_managed_available": True, "install": {"state": "failed", "reason": "runtime_archive_download_failed"}, "reason": "runtime_archive_download_failed"}, True, True),
        ({"id": "node", "required": True, "installed": False, "status": "unsupported", "reason": "runtime_platform_unsupported"}, "dependencies.node.platform_unsupported", {"node_managed_available": False, "reason": "runtime_platform_unsupported"}, True, False),
    ],
)
def test_doctor_handles_managed_node_and_unsupported_linux(monkeypatch, node_dep, expected_code, status_override, expect_not_ready, expect_repair):
    monkeypatch.setattr(vibe.api, "dependencies_status", lambda **_kw: {"deps": [node_dep, {"id": "git-runtime", "required": False, "installed": True, "status": "ready"}]})
    dep_codes = [i.get("code") for i in cli._managed_dependencies_doctor_items(deep=False) if str(i.get("code") or "").startswith("dependencies.node.")]
    assert dep_codes == ([] if expected_code is None else [expected_code])
    status = {"provider": "manifest-cache", "platform": "linux-x64", "explicit_command": None, "node_available": False, "node_supported": False, "manifest": {"runtime_version": "r"}, "archive": {"name": "r.tgz", "url": "https://example.test/r.tgz"}, "install": {"state": "absent", "install_dir": None}, **status_override}
    monkeypatch.setattr("core.show_runtime.ShowRuntimeManager", lambda **_kw: SimpleNamespace(status=lambda: status, archive_cache_status=lambda: None))
    items = cli._show_runtime_doctor_items(deep=False)
    not_ready = next((i for i in items if i.get("code") == "show_runtime.not_ready"), None)
    if not expect_not_ready:
        assert not_ready is None and all(i["status"] == "pass" for i in items)
    else:
        assert not_ready is not None and not_ready["status"] == "fail"
        assert (not_ready.get("repair", {}).get("target") == "show-runtime") is expect_repair
        assert ("Node.js" not in not_ready["action"]) is expect_repair


@pytest.mark.parametrize(
    ("automatic_env", "force", "status_override", "expect_deferred"),
    [("1", False, {}, True), (None, False, {}, False), ("1", True, {}, False), ("1", False, {"node_available": True, "node_supported": True}, False), ("1", False, {"node_managed_available": False}, False), ("1", False, {"explicit_command": "/custom/show"}, False)],
)
def test_runtime_prepare_automatic_deferral_matrix(monkeypatch, capsys, automatic_env, force, status_override, expect_deferred):
    dep_calls, prepared = [], []
    base = {"provider": "manifest-cache", "platform": "linux-x64", "explicit_command": None, "node_available": False, "node_supported": False, "node_managed_available": True, "install": {"state": "absent", "reason": None}, **status_override}
    mgr = SimpleNamespace(status=lambda *, offline=None: base, prepare=lambda **kw: prepared.append(kw) or {"ok": True, "policy": {"state": "allowed", "reason": None}, "install": {"state": "installed", "reason": None}, "runtime": {"state": "unchecked", "reason": None}, "status": {"install": {"state": "installed", "install_dir": "/r"}}})
    monkeypatch.delenv("VIBE_RUNTIME_PREPARE_AUTOMATIC", raising=False) if automatic_env is None else monkeypatch.setenv("VIBE_RUNTIME_PREPARE_AUTOMATIC", automatic_env)
    monkeypatch.setattr(cli, "_show_runtime_manager_from_args", lambda _a: mgr)
    for name in ("askill", "tmux", "git", "ripgrep", "cloudflared", "avault", "model_hub_engine"):
        monkeypatch.setattr(cli, f"_ensure_{name}_during_prepare", lambda _n=name, **_kw: dep_calls.append(_n) or {"ok": True, "skipped": _n == "cloudflared"})
    assert cli.cmd_runtime(SimpleNamespace(runtime_command="prepare", offline=False, force=force, json=False, strict=True)) == 0
    out = capsys.readouterr()
    assert dep_calls == ["askill", "tmux", "git", "ripgrep", "cloudflared", "avault", "model_hub_engine"] and prepared == ([] if expect_deferred else [{"force": force, "offline": None}])
    if expect_deferred:
        assert "Show Runtime" not in out.out and out.err == ""


def test_prepare_after_install_marker_and_runtime_status_managed(monkeypatch, tmp_path, capsys):
    recorded = {}
    monkeypatch.delenv("VIBE_INSTALL_SKIP_SHOW_RUNTIME", raising=False)
    monkeypatch.setattr(cli.subprocess, "run", lambda cmd, **kw: recorded.update(cmd=cmd, env=kw.get("env") or {}) or SimpleNamespace(returncode=0, stdout="", stderr=""))
    monkeypatch.setattr("vibe.upgrade.get_safe_cwd", lambda: str(tmp_path))
    cli._prepare_show_runtime_after_install("/bin/vibe")
    assert recorded["cmd"] == ["/bin/vibe", "runtime", "prepare", "--strict"] and recorded["env"].get("VIBE_RUNTIME_PREPARE_AUTOMATIC") == "1"
    cli._print_runtime_status({"provider": "manifest-cache", "platform": "linux-x64", "node_available": False, "node_supported": False, "node_managed_available": True, "install": {"state": "absent"}})
    assert "Node: managed" in capsys.readouterr().out


def test_managed_dependencies_doctor_probes_model_hub_engine_archive(monkeypatch):
    monkeypatch.setattr(
        vibe.api,
        "dependencies_status",
        lambda **_kwargs: {
            "deps": [
                {
                    "id": "model-hub-engine",
                    "required": True,
                    "installed": False,
                    "status": "missing",
                },
                {
                    "id": "git-runtime",
                    "required": False,
                    "installed": True,
                    "status": "ready",
                },
            ]
        },
    )
    probes = []
    monkeypatch.setattr(
        "vibe.model_hub_runtime.installer.EngineRuntimeManager",
        lambda: SimpleNamespace(
            probe_archive_reachability=lambda: probes.append(True)
            or {"ok": True, "checked": True}
        ),
    )

    items = cli._managed_dependencies_doctor_items(deep=True)

    missing = next(
        item
        for item in items
        if item.get("code") == "dependencies.model-hub-engine.not_ready"
    )
    assert missing["repair"]["target"] == "model-hub-engine"
    assert probes == [True]


@pytest.mark.parametrize(
    ("language", "expected_label"),
    [("en", "Model Hub engine (CPA)"), ("zh", "Model Hub 引擎（CPA）")],
)
@pytest.mark.parametrize(
    ("status", "installed", "code"),
    [("ready", True, "ready"), ("missing", False, "not_ready")],
)
def test_managed_dependencies_doctor_localizes_model_hub_engine_label(
    monkeypatch,
    language,
    expected_label,
    status,
    installed,
    code,
):
    monkeypatch.setattr(
        vibe.api,
        "dependencies_status",
        lambda **_kwargs: {
            "deps": [
                {
                    "id": "model-hub-engine",
                    "required": True,
                    "installed": installed,
                    "status": status,
                },
                {
                    "id": "git-runtime",
                    "required": False,
                    "installed": True,
                    "status": "ready",
                },
            ]
        },
    )

    items = cli._managed_dependencies_doctor_items(language=language)

    item = next(
        item
        for item in items
        if item.get("code") == f"dependencies.model-hub-engine.{code}"
    )
    assert expected_label in item["message"]
    if language == "zh":
        assert "Model Hub engine (CPA)" not in item["message"]


def test_managed_dependencies_doctor_suppresses_unsupported_askill_repair(monkeypatch):
    monkeypatch.setattr(
        vibe.api,
        "dependencies_status",
        lambda **_kwargs: {
            "deps": [
                {"id": "askill", "required": True, "installed": False, "status": "missing"},
                {"id": "git-runtime", "required": False, "installed": True, "status": "ready"},
            ]
        },
    )
    monkeypatch.setattr(vibe.api, "askill_auto_install_supported", lambda: False)

    items = cli._managed_dependencies_doctor_items(deep=False)

    missing = next(item for item in items if item.get("code") == "dependencies.askill.not_ready")
    assert "repair" not in missing
    assert "askill.sh" in missing["action"]


def test_managed_dependencies_doctor_does_not_offer_unsupported_platform_repair(monkeypatch):
    monkeypatch.setattr(
        vibe.api,
        "dependencies_status",
        lambda **_kwargs: {
            "deps": [
                {
                    "id": "tmux",
                    "required": False,
                    "installed": False,
                    "status": "missing",
                    "reason": "tmux_platform_unsupported",
                },
                {"id": "git-runtime", "required": False, "installed": True, "status": "ready"},
            ]
        },
    )

    items = cli._managed_dependencies_doctor_items(deep=False)

    unsupported = next(
        item for item in items if item.get("code") == "dependencies.tmux.platform_unsupported"
    )
    assert unsupported["status"] == "warn"
    assert "repair" not in unsupported
    assert not any(item.get("code") == "dependencies.tmux.not_ready" for item in items)


def test_managed_dependencies_doctor_treats_unsupported_cpa_as_nonfatal(monkeypatch):
    monkeypatch.setattr(
        vibe.api,
        "dependencies_status",
        lambda **_kwargs: {
            "deps": [
                {
                    "id": "model-hub-engine",
                    "required": False,
                    "installed": False,
                    "status": "unsupported",
                    "reason": "model_hub_engine_platform_unsupported",
                },
                {
                    "id": "git-runtime",
                    "required": False,
                    "installed": True,
                    "status": "ready",
                },
            ]
        },
    )

    items = cli._managed_dependencies_doctor_items(deep=False)

    unsupported = next(
        item
        for item in items
        if item.get("code") == "dependencies.model-hub-engine.platform_unsupported"
    )
    assert unsupported["status"] == "warn"
    assert "repair" not in unsupported
    assert not any(
        item.get("code") == "dependencies.model-hub-engine.not_ready"
        for item in items
    )


def test_managed_dependencies_doctor_accepts_usable_system_git(monkeypatch):
    monkeypatch.setattr(vibe.api, "dependencies_status", lambda **_kwargs: {"deps": []})
    monkeypatch.setattr(
        "core.git_runtime.git_runtime_status",
        lambda: {
            "resolution": "system",
            "path": "/usr/bin/git",
            "version": None,
            "managed": {
                "installed": False,
                "status": "missing",
                "reason": "git_platform_unsupported",
            },
        },
    )

    items = cli._managed_dependencies_doctor_items(deep=False)

    system_git = next(
        item for item in items if item.get("code") == "dependencies.git-runtime.system_ready"
    )
    assert system_git["status"] == "pass"
    assert not any(item.get("code") == "dependencies.git-runtime.not_ready" for item in items)


def test_managed_dependencies_doctor_does_not_offer_unsupported_git_runtime_repair(monkeypatch):
    monkeypatch.setattr(vibe.api, "dependencies_status", lambda **_kwargs: {"deps": []})
    monkeypatch.setattr(
        "core.git_runtime.git_runtime_status",
        lambda: {
            "resolution": "none",
            "path": None,
            "version": None,
            "managed": {
                "installed": False,
                "status": "missing",
                "reason": "git_platform_unsupported",
            },
        },
    )

    items = cli._managed_dependencies_doctor_items(deep=False)

    unsupported = next(
        item
        for item in items
        if item.get("code") == "dependencies.git-runtime.platform_unsupported"
    )
    assert unsupported["status"] == "warn"
    assert "repair" not in unsupported


def test_managed_dependencies_doctor_rejects_unsupported_archive_url_without_repair(monkeypatch):
    monkeypatch.setattr(
        vibe.api,
        "dependencies_status",
        lambda **_kwargs: {
            "deps": [
                {"id": "git-runtime", "required": False, "installed": False, "status": "missing"},
            ]
        },
    )
    manager = SimpleNamespace(
        probe_archive_reachability=lambda: {
            "ok": False,
            "checked": False,
            "reason": "git_archive_url_unsupported",
            "url": "http://example.test/git.tar.gz",
        }
    )
    monkeypatch.setattr("core.git_runtime.GitRuntimeManager", lambda **_kwargs: manager)

    items = cli._managed_dependencies_doctor_items(deep=True)

    unsupported = next(
        item
        for item in items
        if item.get("code") == "dependencies.git-runtime.archive_url_unsupported"
    )
    assert unsupported["status"] == "warn"
    assert "repair" not in unsupported
    assert not any(item.get("code") == "dependencies.git-runtime.not_ready" for item in items)


def test_managed_dependencies_doctor_deep_reports_retry_exhaustion(monkeypatch):
    monkeypatch.setattr(
        vibe.api,
        "dependencies_status",
        lambda **_kwargs: {
            "deps": [
                {"id": "askill", "required": True, "installed": False, "status": "missing"},
                {"id": "git-runtime", "required": False, "installed": True, "status": "ready"},
            ]
        },
    )
    monkeypatch.setattr(
        "core.dependency_network.probe_url",
        lambda *_args, **_kwargs: {
            "ok": False,
            "checked": True,
            "download_error": {
                "kind": "timeout",
                "url": "https://askill.sh",
                "attempts": 2,
                "retryable": True,
            },
        },
    )

    items = cli._managed_dependencies_doctor_items(deep=True)

    failure = next(item for item in items if item.get("code") == "dependencies.askill.download_timeout_failed")
    assert "after 2 attempts" in failure["message"]


def test_repair_managed_dependency_preserves_structured_download_error():
    error = {"kind": "dns", "attempts": 3, "retryable": True}

    result = cli._repair_managed_dependency(
        "avault",
        lambda force: {
            "ok": False,
            "reason": "avault_download_failed",
            "message": "download failed",
            "download_error": error,
        },
    )

    assert result["status"] == "failed"
    assert result["download_error"] == error


def test_show_runtime_doctor_deep_mode_distinguishes_missing_release_asset(monkeypatch):
    archive_url = (
        "https://github.com/avibe-bot/avibe/releases/download/"
        "v3.0.5/vibe-show-runtime-node-linux-x64.tgz"
    )
    status = {
        "provider": "manifest-cache",
        "platform": "linux-x64",
        "explicit_command": None,
        "node_available": True,
        "node_version": "22.14.0",
        "node_supported": True,
        "manifest": {"runtime_version": "runtime-ref"},
        "archive": {"name": "vibe-show-runtime-node-linux-x64.tgz", "url": archive_url},
        "installed": False,
    }
    manager = SimpleNamespace(
        status=lambda: status,
        probe_archive_reachability=lambda: {
            "ok": False,
            "checked": True,
            "reason": "runtime_archive_download_failed",
            "download_error": {
                "kind": "http",
                "message": "HTTP 404 Not Found",
                "url": archive_url,
                "host": "github.com",
                "http_status": 404,
            },
        },
    )
    monkeypatch.setattr("core.show_runtime.ShowRuntimeManager", lambda **_kwargs: manager)

    items = cli._show_runtime_doctor_items(deep=True)

    failure = next(item for item in items if item.get("code") == "show_runtime.archive_http_404")
    assert failure["status"] == "fail"
    assert "proxy or security gateway" in failure["action"]


def test_show_runtime_doctor_reports_unchecked_manifest_download_failure(monkeypatch):
    archive_url = "https://example.test/runtime.tgz"
    status = {
        "provider": "manifest-cache",
        "platform": "linux-x64",
        "explicit_command": None,
        "node_available": True,
        "node_version": "22.14.0",
        "node_supported": True,
        "manifest": {"runtime_version": "runtime-ref"},
        "archive": {"name": "runtime.tgz", "url": archive_url},
        "installed": False,
    }
    manager = SimpleNamespace(
        status=lambda: status,
        probe_archive_reachability=lambda: {
            "ok": False,
            "checked": False,
            "reason": "runtime_manifest_download_failed",
            "download_error": {
                "kind": "timeout",
                "message": "Connection timed out",
                "url": "https://example.test/manifest.json",
                "attempts": 2,
            },
        },
    )
    monkeypatch.setattr("core.show_runtime.ShowRuntimeManager", lambda **_kwargs: manager)

    items = cli._show_runtime_doctor_items(deep=True)

    failure = next(item for item in items if item.get("code") == "show_runtime.manifest_timeout_failed")
    assert failure["status"] == "fail"
    assert "after 2 attempts" in failure["message"]
    assert not any(item.get("code") == "show_runtime.archive_probe_unsupported" for item in items)


def test_show_runtime_doctor_reports_unsupported_archive_url(monkeypatch):
    archive_url = "http://example.test/runtime.tgz"
    status = {
        "provider": "manifest-cache",
        "platform": "linux-x64",
        "explicit_command": None,
        "node_available": True,
        "node_version": "22.14.0",
        "node_supported": True,
        "manifest": {"runtime_version": "runtime-ref"},
        "archive": {"name": "runtime.tgz", "url": archive_url},
        "installed": False,
    }
    manager = SimpleNamespace(
        status=lambda: status,
        probe_archive_reachability=lambda: {
            "ok": False,
            "checked": False,
            "reason": "runtime_archive_url_unsupported",
            "url": archive_url,
        },
    )
    monkeypatch.setattr("core.show_runtime.ShowRuntimeManager", lambda **_kwargs: manager)

    items = cli._show_runtime_doctor_items(deep=True)

    failure = next(item for item in items if item.get("code") == "show_runtime.archive_url_unsupported")
    assert failure["status"] == "fail"
    assert "HTTPS or file URL" in failure["action"]
    not_ready = next(item for item in items if item.get("code") == "show_runtime.not_ready")
    assert "repair" not in not_ready
    assert "doctor repair" not in not_ready["action"]


def test_show_runtime_doctor_only_treats_explicit_head_failure_as_probe_unsupported(monkeypatch):
    archive_url = "https://example.test/runtime.tgz"
    status = {
        "provider": "manifest-cache",
        "platform": "linux-x64",
        "explicit_command": None,
        "node_available": True,
        "node_version": "22.14.0",
        "node_supported": True,
        "manifest": {"runtime_version": "runtime-ref"},
        "archive": {"name": "runtime.tgz", "url": archive_url},
        "installed": False,
    }
    manager = SimpleNamespace(
        status=lambda: status,
        probe_archive_reachability=lambda: {
            "ok": False,
            "checked": False,
            "reason": "runtime_archive_probe_unsupported",
            "download_error": {
                "kind": "http",
                "message": "HTTP 405 Method Not Allowed",
                "url": archive_url,
                "http_status": 405,
            },
        },
    )
    monkeypatch.setattr("core.show_runtime.ShowRuntimeManager", lambda **_kwargs: manager)

    items = cli._show_runtime_doctor_items(deep=True)

    warning = next(item for item in items if item.get("code") == "show_runtime.archive_probe_unsupported")
    assert warning["status"] == "warn"
    assert not any(item.get("code") == "show_runtime.archive_http_error" for item in items)


def test_show_runtime_doctor_identifies_legacy_upstream_fallback(monkeypatch):
    status = {
        "provider": "archive",
        "platform": "darwin-arm64",
        "explicit_command": None,
        "node_available": True,
        "node_version": "22.14.0",
        "node_supported": True,
        "manifest": None,
        "archive": {
            "name": "vibe-show-runtime-node-darwin-arm64.tgz",
            "url": "https://github.com/avibe-bot/vibe-show-runtime/releases/latest/download/"
            "vibe-show-runtime-node-darwin-arm64.tgz",
        },
        "installed": False,
    }
    manager = SimpleNamespace(status=lambda: status)
    monkeypatch.setattr("core.show_runtime.ShowRuntimeManager", lambda **_kwargs: manager)

    items = cli._show_runtime_doctor_items(deep=False)

    failure = next(item for item in items if item.get("code") == "show_runtime.legacy_archive_provider")
    assert failure["status"] == "fail"
    assert "does not publish release assets" in failure["action"]
    assert "repair" not in next(item for item in items if item.get("code") == "show_runtime.not_ready")


@pytest.mark.parametrize(
    ("owner_result", "expected_status", "message_fragment"),
    [
        (
            {
                "ok": True,
                "outcome": "healthy",
                "provider": "manifest-cache",
                "platform": "linux-x64",
                "install_dir": "/runtime/old",
            },
            "skipped",
            "no repair is needed",
        ),
        (
            {
                "ok": True,
                "outcome": "repaired",
                "was_installed": True,
                "provider": "manifest-cache",
                "platform": "linux-x64",
                "install_dir": "/runtime/new",
            },
            "repaired",
            "Reinstalled and started",
        ),
        (
            {
                "ok": False,
                "outcome": "failed",
                "reason": "runtime_start_verification_failed",
                "verification": {"state": "undetermined", "detail": "probe failed"},
                "verification_phase": "before",
                "installed": True,
            },
            "failed",
            "no reinstall was attempted",
        ),
        (
            {
                "ok": False,
                "outcome": "failed",
                "reason": "runtime_start_health_timeout",
                "verification": {
                    "state": "not_startable",
                    "reason": "runtime_start_health_timeout",
                },
                "verification_phase": "after",
                "was_installed": True,
                "installed": True,
            },
            "failed",
            "reinstalled but could not start",
        ),
    ],
)
def test_repair_show_runtime_renders_manager_owned_outcomes(
    monkeypatch,
    owner_result,
    expected_status,
    message_fragment,
):
    manager = SimpleNamespace(repair=lambda: owner_result)
    monkeypatch.setattr("core.show_runtime.ShowRuntimeManager", lambda: manager)

    result = cli._repair_show_runtime()

    assert result["status"] == expected_status
    assert message_fragment in result["message"]


def test_repair_show_runtime_returns_structured_download_failure(monkeypatch):
    archive_url = "https://github.com/avibe-bot/avibe/releases/download/v-test/runtime.tgz"
    manager = SimpleNamespace(
        repair=lambda: {
            "ok": False,
            "outcome": "failed",
            "reason": "runtime_archive_download_failed",
            "provider": "manifest-cache",
            "platform": "linux-x64",
            "download_error": {
                "kind": "timeout",
                "message": "Connection timed out",
                "url": archive_url,
            },
        }
    )
    monkeypatch.setattr("core.show_runtime.ShowRuntimeManager", lambda: manager)

    result = cli._repair_show_runtime()

    assert result["status"] == "failed"
    assert result["reason"] == "runtime_archive_download_failed"
    assert result["download_error"]["kind"] == "timeout"
    assert archive_url in result["message"]


def test_repair_show_runtime_renders_explicit_command_failure(monkeypatch):
    manager = SimpleNamespace(
        repair=lambda: {
            "ok": False,
            "outcome": "failed",
            "reason": "runtime_start_health_timeout",
            "explicit_command": "/custom/runtime",
            "installed": True,
        }
    )
    monkeypatch.setattr("core.show_runtime.ShowRuntimeManager", lambda: manager)

    result = cli._repair_show_runtime()

    assert result["status"] == "failed"
    assert result["explicit_command"] == "/custom/runtime"
    assert "Fix or remove" in result["message"]


def test_runtime_prepare_strict_does_not_report_policy_skip_as_ready(monkeypatch, capsys):
    manager = SimpleNamespace(
        prepare=lambda **_kwargs: {
            "policy": {
                "state": "skipped",
                "reason": "VIBE_INSTALL_SKIP_SHOW_RUNTIME",
            },
            "install": {"state": "absent", "reason": None},
            "runtime": {"state": "unchecked", "reason": None},
            "status": {},
        }
    )
    monkeypatch.setattr(cli, "_show_runtime_manager_from_args", lambda _args: manager)
    monkeypatch.setattr(cli, "_ensure_askill_during_prepare", lambda **_kwargs: {"ok": True})
    monkeypatch.setattr(cli, "_ensure_tmux_during_prepare", lambda **_kwargs: {"ok": True})
    monkeypatch.setattr(cli, "_ensure_git_during_prepare", lambda **_kwargs: {"ok": True, "mode": "system"})
    monkeypatch.setattr(cli, "_ensure_ripgrep_during_prepare", lambda **_kwargs: {"ok": True})
    monkeypatch.setattr(cli, "_ensure_avault_during_prepare", lambda **_kwargs: {"ok": True})
    monkeypatch.setattr(cli, "_ensure_model_hub_engine_during_prepare", lambda **_kwargs: {"ok": True})

    exit_code = cli.cmd_runtime(
        SimpleNamespace(
            runtime_command="prepare",
            offline=False,
            force=False,
            json=False,
            strict=True,
        )
    )

    captured = capsys.readouterr()
    assert exit_code == 1
    assert "Show Runtime ready" not in captured.out
    assert "VIBE_INSTALL_SKIP_SHOW_RUNTIME" in captured.err


def test_runtime_prepare_reports_cpa_failure_without_blocking_avibe_upgrade(
    monkeypatch,
    capsys,
):
    manager = SimpleNamespace(
        prepare=lambda **_kwargs: {
            "ok": True,
            "policy": {"state": "allowed", "reason": None},
            "install": {"state": "installed", "reason": None},
            "runtime": {"state": "unchecked", "reason": None},
            "status": {
                "install": {
                    "state": "installed",
                    "install_dir": "/runtime/show",
                }
            },
        }
    )
    monkeypatch.setattr(cli, "_show_runtime_manager_from_args", lambda _args: manager)
    monkeypatch.setattr(cli, "_ensure_askill_during_prepare", lambda **_kwargs: {"ok": True})
    monkeypatch.setattr(cli, "_ensure_tmux_during_prepare", lambda **_kwargs: {"ok": True})
    monkeypatch.setattr(cli, "_ensure_git_during_prepare", lambda **_kwargs: {"ok": True, "mode": "system"})
    monkeypatch.setattr(cli, "_ensure_ripgrep_during_prepare", lambda **_kwargs: {"ok": True})
    monkeypatch.setattr(cli, "_ensure_avault_during_prepare", lambda **_kwargs: {"ok": True})
    monkeypatch.setattr(
        cli,
        "_ensure_model_hub_engine_during_prepare",
        lambda **_kwargs: {
            "ok": False,
            "reason": "model_hub_engine_archive_download_failed",
        },
    )

    exit_code = cli.cmd_runtime(
        SimpleNamespace(
            runtime_command="prepare",
            offline=False,
            force=False,
            json=True,
            strict=True,
        )
    )

    payload = json.loads(capsys.readouterr().out)
    assert exit_code == 0
    assert payload["model_hub_engine"] == {
        "ok": False,
        "reason": "model_hub_engine_archive_download_failed",
    }


@pytest.mark.parametrize(
    ("cpa_result", "expected", "stream"),
    (
        ({"ok": True, "changed": True}, "Model Hub engine installed.", "out"),
        ({"ok": True, "changed": False}, "Model Hub engine ready.", "out"),
        (
            {"ok": False, "skipped": True, "reason": "offline"},
            "Model Hub engine: skipped (offline).",
            "out",
        ),
        (
            {"ok": False, "reason": "download_failed"},
            "Model Hub engine not ready: download_failed",
            "err",
        ),
    ),
)
def test_runtime_prepare_reports_cpa_output(
    monkeypatch,
    capsys,
    cpa_result,
    expected,
    stream,
):
    manager = SimpleNamespace(
        prepare=lambda **_kwargs: {
            "ok": True,
            "policy": {"state": "allowed", "reason": None},
            "install": {"state": "installed", "reason": None},
            "runtime": {"state": "unchecked", "reason": None},
            "status": {"install": {"state": "installed", "install_dir": None}},
        }
    )
    monkeypatch.setattr(cli, "_show_runtime_manager_from_args", lambda _args: manager)
    monkeypatch.setattr(cli, "_ensure_askill_during_prepare", lambda **_kwargs: {"ok": True})
    monkeypatch.setattr(cli, "_ensure_tmux_during_prepare", lambda **_kwargs: {"ok": True})
    monkeypatch.setattr(cli, "_ensure_git_during_prepare", lambda **_kwargs: {"ok": True, "mode": "system"})
    monkeypatch.setattr(cli, "_ensure_ripgrep_during_prepare", lambda **_kwargs: {"ok": True})
    monkeypatch.setattr(cli, "_ensure_avault_during_prepare", lambda **_kwargs: {"ok": True})
    monkeypatch.setattr(
        cli,
        "_ensure_model_hub_engine_during_prepare",
        lambda **_kwargs: cpa_result,
    )

    assert (
        cli.cmd_runtime(
            SimpleNamespace(
                runtime_command="prepare",
                offline=False,
                force=False,
                json=False,
                strict=False,
            )
        )
        == 0
    )

    captured = capsys.readouterr()
    assert expected in getattr(captured, stream)


@pytest.mark.parametrize(
    ("ripgrep_result", "expected", "stream"),
    (
        ({"ok": True, "changed": True}, "ripgrep installed.", "out"),
        ({"ok": True, "changed": False}, "ripgrep ready.", "out"),
        (
            {"ok": False, "reason": "ripgrep_platform_unsupported"},
            "ripgrep not ready: ripgrep_platform_unsupported",
            "err",
        ),
    ),
)
def test_strict_runtime_prepare_reports_ripgrep_without_requiring_it(
    monkeypatch,
    capsys,
    ripgrep_result,
    expected,
    stream,
):
    manager = SimpleNamespace(
        prepare=lambda **_kwargs: {
            "ok": True,
            "policy": {"state": "allowed", "reason": None},
            "install": {"state": "installed", "reason": None},
            "runtime": {"state": "unchecked", "reason": None},
            "status": {"install": {"state": "installed", "install_dir": None}},
        }
    )
    monkeypatch.setattr(cli, "_show_runtime_manager_from_args", lambda _args: manager)
    monkeypatch.setattr(cli, "_ensure_askill_during_prepare", lambda **_kwargs: {"ok": True})
    monkeypatch.setattr(cli, "_ensure_tmux_during_prepare", lambda **_kwargs: {"ok": True})
    monkeypatch.setattr(cli, "_ensure_git_during_prepare", lambda **_kwargs: {"ok": True, "mode": "system"})
    monkeypatch.setattr(cli, "_ensure_ripgrep_during_prepare", lambda **_kwargs: ripgrep_result)
    monkeypatch.setattr(cli, "_ensure_avault_during_prepare", lambda **_kwargs: {"ok": True})
    monkeypatch.setattr(cli, "_ensure_model_hub_engine_during_prepare", lambda **_kwargs: {"ok": True})

    # Agents fall back to grep without it, so it never fails an install or upgrade.
    assert (
        cli.cmd_runtime(
            SimpleNamespace(runtime_command="prepare", offline=False, force=False, json=False, strict=True)
        )
        == 0
    )

    captured = capsys.readouterr()
    assert expected in getattr(captured, stream)


def test_runtime_prepare_force_does_not_report_explicit_command_as_replaced(monkeypatch, capsys):
    manager = SimpleNamespace(
        prepare=lambda **_kwargs: {
            "ok": False,
            "reason": "VIBE_SHOW_RUNTIME_BIN",
            "policy": {
                "state": "skipped",
                "reason": "VIBE_SHOW_RUNTIME_BIN",
            },
            "install": {"state": "installed", "reason": None},
            "runtime": {"state": "unchecked", "reason": None},
            "status": {"install": {"state": "installed", "install_dir": None}},
        }
    )
    monkeypatch.setattr(cli, "_show_runtime_manager_from_args", lambda _args: manager)
    monkeypatch.setattr(cli, "_ensure_askill_during_prepare", lambda **_kwargs: {"ok": True})
    monkeypatch.setattr(cli, "_ensure_tmux_during_prepare", lambda **_kwargs: {"ok": True})
    monkeypatch.setattr(cli, "_ensure_git_during_prepare", lambda **_kwargs: {"ok": True, "mode": "system"})
    monkeypatch.setattr(cli, "_ensure_ripgrep_during_prepare", lambda **_kwargs: {"ok": True})
    monkeypatch.setattr(cli, "_ensure_avault_during_prepare", lambda **_kwargs: {"ok": True})
    monkeypatch.setattr(cli, "_ensure_model_hub_engine_during_prepare", lambda **_kwargs: {"ok": True})

    exit_code = cli.cmd_runtime(
        SimpleNamespace(
            runtime_command="prepare",
            offline=False,
            force=True,
            json=False,
            strict=True,
        )
    )

    captured = capsys.readouterr()
    assert exit_code == 1
    assert "Show Runtime ready" not in captured.out
    assert "VIBE_SHOW_RUNTIME_BIN" in captured.err


def test_runtime_clean_returns_nonzero_and_reports_git_exception_reason(monkeypatch, capsys):
    from core import git_runtime

    class FakeShowRuntimeManager:
        def clean(self, *, keep_previous=1, dry_run=False):
            return {"ok": True, "removed": [], "archives": {"removed_count": 0}}

    def fail_git_manager():
        raise OSError("git runtime directory unreadable")

    monkeypatch.setattr(cli, "_show_runtime_manager_from_args", lambda _args: FakeShowRuntimeManager())
    monkeypatch.setattr(git_runtime, "get_git_runtime_manager", fail_git_manager)
    monkeypatch.setattr(cli, "_managed_runtime_cleaners", lambda: (("git", cli._clean_git_runtime),))
    args = cli.build_parser().parse_args(["runtime", "clean"])

    assert cli.cmd_runtime(args) == 1
    captured = capsys.readouterr()
    assert "git_clean_failed" in captured.err
    assert "Git Runtime" in captured.err


def test_runtime_clean_returns_nonzero_for_show_failure_without_false_archive_success(monkeypatch, capsys):
    class FailingShowRuntimeManager:
        def clean(self, *, keep_previous=1, dry_run=False):
            return {
                "ok": False,
                "removed": [],
                "archives": {
                    "outcome": "skipped",
                    "skipped_reason": "archive_inspection_failed",
                },
            }

    monkeypatch.setattr(cli, "_show_runtime_manager_from_args", lambda _args: FailingShowRuntimeManager())
    monkeypatch.setattr(cli, "_managed_runtime_cleaners", lambda: ())
    args = cli.build_parser().parse_args(["runtime", "clean"])

    assert cli.cmd_runtime(args) == 1
    captured = capsys.readouterr()
    assert "archive_inspection_failed" in captured.err
    assert "unknown" not in captured.err
    assert "downloaded Show Runtime archive" not in captured.out


@pytest.mark.parametrize(
    ("archives", "expected_reason", "prints_partial_summary"),
    [
        (
            {
                "outcome": "skipped",
                "skipped_reason": "archive_inspection_failed",
                "failed_count": 0,
            },
            "archive_inspection_failed",
            False,
        ),
        ({"outcome": "skipped", "failed_count": 1}, "archive_removal_failed", False),
        ({"outcome": "partial", "failed_count": 0}, "archive_removal_failed", True),
    ],
)
def test_runtime_clean_nested_show_archive_failure_controls_output_and_exit(
    monkeypatch,
    capsys,
    archives,
    expected_reason,
    prints_partial_summary,
):
    class ShowRuntimeManager:
        def clean(self, *, keep_previous=1, dry_run=False):
            return {"ok": True, "removed": [], "archives": archives}

    monkeypatch.setattr(cli, "_show_runtime_manager_from_args", lambda _args: ShowRuntimeManager())
    monkeypatch.setattr(cli, "_managed_runtime_cleaners", lambda: ())
    args = cli.build_parser().parse_args(["runtime", "clean"])

    assert cli.cmd_runtime(args) == 1
    captured = capsys.readouterr()
    assert expected_reason in captured.err
    if prints_partial_summary:
        assert "archive(s) could not be removed" in captured.err
    else:
        assert "downloaded Show Runtime archive(s) (0 B)" not in captured.out


def test_runtime_clean_dry_run_partial_archive_preview_is_success(monkeypatch, capsys):
    class ShowRuntimeManager:
        def clean(self, *, keep_previous=1, dry_run=False):
            return {
                "ok": True,
                "removed": [],
                "archives": {
                    "outcome": "partial",
                    "candidate_count": 1,
                    "candidate_bytes": 1024,
                    "failed_count": 0,
                },
            }

    monkeypatch.setattr(cli, "_show_runtime_manager_from_args", lambda _args: ShowRuntimeManager())
    monkeypatch.setattr(cli, "_managed_runtime_cleaners", lambda: ())
    args = cli.build_parser().parse_args(["runtime", "clean", "--dry-run"])

    assert cli.cmd_runtime(args) == 0
    captured = capsys.readouterr()
    assert "Would remove 1 downloaded Show Runtime archive(s) (1.0 KiB)." in captured.out
    assert captured.err == ""


def test_runtime_clean_json_keeps_nested_failure_payload_and_exits_nonzero(monkeypatch, capsys):
    archives = {
        "outcome": "skipped",
        "skipped_reason": "archive_inspection_failed",
        "failed_count": 0,
    }

    class ShowRuntimeManager:
        def clean(self, *, keep_previous=1, dry_run=False):
            return {"ok": True, "removed": [], "archives": archives}

    monkeypatch.setattr(cli, "_show_runtime_manager_from_args", lambda _args: ShowRuntimeManager())
    monkeypatch.setattr(cli, "_managed_runtime_cleaners", lambda: ())
    args = cli.build_parser().parse_args(["runtime", "clean", "--json"])

    assert cli.cmd_runtime(args) == 1
    captured = capsys.readouterr()
    assert json.loads(captured.out)["archives"] == archives
    assert captured.err == ""


@pytest.mark.parametrize("help_args", [("runtime", "--help"), ("runtime", "clean", "--help")])
def test_runtime_clean_help_names_consumers_and_failure_exit(monkeypatch, capsys, help_args):
    monkeypatch.setenv("COLUMNS", "240")
    parser = cli.build_parser()

    with pytest.raises(SystemExit) as exc_info:
        parser.parse_args(help_args)

    assert exc_info.value.code == 0
    output = capsys.readouterr().out
    assert "Show, Git, Model Hub, tmux, ripgrep, and cloudflared" in output
    assert "Memory" not in output
    assert "exit nonzero if any cleanup fails" in output


@pytest.mark.parametrize("legacy_source", ["github", "github-source", "GitHub-Source"])
def test_runtime_manager_migrates_legacy_source_to_packaged_manifest(
    monkeypatch,
    caplog,
    tmp_path,
    legacy_source,
):
    from core import show_runtime

    monkeypatch.setenv("VIBE_SHOW_RUNTIME_SOURCE", legacy_source)
    monkeypatch.setattr(show_runtime, "_WARNED_RETIRED_RUNTIME_SOURCES", set())
    with caplog.at_level("WARNING", logger="core.show_runtime"):
        manager = show_runtime.ShowRuntimeManager(
            workspace_root=tmp_path / "show",
            runtime_dir=tmp_path / "runtime",
        )
        second_manager = show_runtime.ShowRuntimeManager(
            workspace_root=tmp_path / "show-2",
            runtime_dir=tmp_path / "runtime-2",
        )

    assert manager.runtime_source == "manifest-cache"
    assert second_manager.runtime_source == "manifest-cache"
    warnings = [record.message for record in caplog.records if "is retired" in record.message]
    assert warnings == [
        f"VIBE_SHOW_RUNTIME_SOURCE={legacy_source.lower()} is retired; using manifest-cache instead"
    ]


def test_doctor_repair_refreshes_diagnostics_after_repair(monkeypatch):
    paths.ensure_data_dirs()
    restart_path = runtime.get_restart_status_path()
    runtime.write_json(restart_path, {"state": "running", "supervisor_pid": 4242})
    old_timestamp = time.time() - 120
    os.utime(restart_path, (old_timestamp, old_timestamp))
    monkeypatch.setattr(vibe.runtime, "pid_alive", lambda pid: False)
    refreshed = []
    doctor_calls = []
    monkeypatch.setattr(cli, "_write_refreshed_runtime_status", lambda: refreshed.append(True))
    monkeypatch.setattr(cli, "_doctor", lambda *, deep=False: doctor_calls.append(deep) or {"ok": True, "groups": []})

    result = cli._repair_doctor_targets(["stale-restart-state"], dry_run=False)

    assert result["ok"] is True
    assert result["results"][0]["status"] == "repaired"
    assert refreshed == [True]
    assert doctor_calls == [False]
    assert result["doctor"] == {"ok": True, "groups": []}


def test_bare_doctor_repair_keeps_post_repair_refresh_local(monkeypatch):
    handlers = {
        "_repair_home_migration": "repaired",
        "_repair_stale_install_runtime": "skipped",
        "_repair_duplicate_service_processes": "skipped",
        "_repair_stale_restart_state": "skipped",
    }
    for name, status in handlers.items():
        target = name.removeprefix("_repair_").replace("_", "-")
        monkeypatch.setattr(
            cli,
            name,
            lambda *, dry_run=False, target=target, status=status: {
                "target": target,
                "status": status,
                "message": status,
            },
        )
    doctor_calls = []
    monkeypatch.setattr(cli, "_doctor", lambda *, deep=False: doctor_calls.append(deep) or {"ok": True})

    result = cli._repair_doctor_targets([], dry_run=False)

    assert result["ok"] is True
    assert doctor_calls == [False]


def test_dependency_or_deep_repair_requests_deep_post_repair_refresh(monkeypatch):
    monkeypatch.setattr(
        cli,
        "_repair_askill",
        lambda *, dry_run=False: {"target": "askill", "status": "repaired", "message": "done"},
    )
    monkeypatch.setattr(
        cli,
        "_repair_stale_restart_state",
        lambda *, dry_run=False: {
            "target": "stale-restart-state",
            "status": "repaired",
            "message": "done",
        },
    )
    doctor_calls = []
    monkeypatch.setattr(cli, "_doctor", lambda *, deep=False: doctor_calls.append(deep) or {"ok": True})

    cli._repair_doctor_targets(["askill"], dry_run=False)
    cli._repair_doctor_targets(["stale-restart-state"], dry_run=False, deep=True)

    assert doctor_calls == [True, True]


def test_restart_parser_accepts_delay_seconds():
    parser = cli.build_parser()
    args = parser.parse_args(["restart", "--delay-seconds", "60"])

    assert args.command == "restart"
    assert args.delay_seconds == 60


def test_start_parser_accepts_start_command():
    parser = cli.build_parser()
    args = parser.parse_args(["start"])

    assert args.command == "start"
    assert args.open_browser is None


def test_start_parser_accepts_no_open_browser():
    parser = cli.build_parser()
    args = parser.parse_args(["start", "--no-open-browser"])

    assert args.command == "start"
    assert args.open_browser is False


def test_start_parser_accepts_hidden_desktop_receipt():
    parser = cli.build_parser()
    args = parser.parse_args(["start", "--desktop-receipt"])

    assert args.command == "start"
    assert args.desktop_receipt is True


def test_desktop_receipt_frame_has_bounded_utf8_schema():
    from vibe.desktop_startup import desktop_start_receipt_line

    frame = desktop_start_receipt_line(
        origin="http://127.0.0.1:5123",
        outcome="failed",
        reason="startup_failed",
    )

    assert frame.startswith("@avibe-desktop-start:")
    assert frame.endswith("\n")
    assert len(frame.encode("utf-8")) <= 4096
    assert json.loads(frame.removeprefix("@avibe-desktop-start:")) == {
        "schema_version": 1,
        "outcome": "failed",
        "origin": "http://127.0.0.1:5123",
        "reason": "startup_failed",
    }


def test_desktop_start_waits_out_a_database_update_longer_than_its_budget(monkeypatch, capsys):
    """The Desktop start path must not kill a service that is updating its database.

    Desktop's own 120-second budget, and a copy that takes five minutes. The
    readiness wait's clock runs fast (two seconds per reading) so the test takes
    a few real seconds. The real wait runs against a real /ready endpoint. The
    start must report ready and roll nothing back. Before this fix, the wait gave
    up at 120 s and the rollback stopped the service mid-update.
    """
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    real_time = time

    class FastClock:
        offset = 0.0

        def now(self) -> float:
            return real_time.monotonic() + self.offset

        def monotonic(self) -> float:
            self.offset += 2.0
            return self.now()

        def __getattr__(self, name):
            return getattr(real_time, name)

    clock = FastClock()
    update_seconds = 300.0
    began = clock.now()

    def updating() -> bool:
        return clock.now() - began < update_seconds

    class Ready(BaseHTTPRequestHandler):
        def do_GET(self):
            ready = not updating()
            body = json.dumps({"schema_version": 1, "product": "avibe", "ready": ready}
                              | ({} if ready else {"code": "service_starting"})).encode()
            self.send_response(200 if ready else 503)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args):
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Ready)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    config = SimpleNamespace(
        has_configured_platform_credentials=lambda: True,
        ui=SimpleNamespace(setup_host="127.0.0.1", setup_port=server.server_address[1], open_browser=False),
    )
    rolled_back = []
    monkeypatch.setattr(cli.paths, "ensure_data_dirs", lambda: None)
    monkeypatch.setattr(cli, "_guard_cli_default_state_migration", lambda: None)
    monkeypatch.setattr(cli, "_ensure_config", lambda: config)
    monkeypatch.setattr(cli, "_handover_superseded_desktop_runtime", lambda **kwargs: 0)
    monkeypatch.setattr(vibe.runtime, "claim_desktop_runtime_start", lambda: None)
    monkeypatch.setattr(cli, "_write_status", lambda *args: None)
    monkeypatch.setattr(vibe.runtime, "write_status", lambda *args: None)
    monkeypatch.setattr(vibe.runtime, "effective_ui_bind_host", lambda _config: "127.0.0.1")
    monkeypatch.setattr(cli, "_has_screen", lambda: True)
    monkeypatch.setattr(cli, "_open_browser", lambda _url: pytest.fail("desktop mode must not open a browser"))
    monkeypatch.setattr(vibe.runtime, "claim_ready_service", lambda *args, **kwargs: None)
    monkeypatch.setattr("vibe.install_generations.collect_install_generations", lambda *_args: None)
    monkeypatch.setattr(vibe.runtime, "roll_back_start", lambda *args: rolled_back.append(args))
    monkeypatch.setattr(vibe.runtime, "start_service", lambda **kwargs: _fake_start_result(1234, kwargs))
    monkeypatch.setattr(vibe.runtime, "start_ui", lambda host, port, **kwargs: _fake_start_result(5678, kwargs))
    # The service holds the lock while it updates the database, then owns it running.
    monkeypatch.setattr(
        vibe.runtime, "resolve_service_owner_pid",
        lambda *, include_starting=True: 1234 if include_starting or not updating() else None,
    )
    monkeypatch.setattr(vibe.runtime, "service_instance_migrating", lambda pid: pid == 1234 and updating())
    monkeypatch.setattr(vibe.runtime, "service_instance_started", lambda pid: not updating())
    monkeypatch.setattr(vibe.runtime, "pid_alive", lambda _pid: True)
    monkeypatch.setattr(vibe.runtime, "time", clock)
    try:
        # Desktop's default budget: the launcher passes 120 seconds.
        assert cli.cmd_start(open_browser=False, desktop_receipt=True, desktop_ready_timeout=120.0) == 0
    finally:
        server.shutdown()
        server.server_close()

    assert clock.now() - began >= update_seconds
    assert rolled_back == []
    output = capsys.readouterr().out
    assert '"outcome":"ready"' in output and '"outcome":"failed"' not in output


@pytest.mark.parametrize("ready_timeout", [None, 1.0, 600.0])
def test_desktop_receipt_start_shares_readiness_and_does_not_wait_twice(monkeypatch, capsys, ready_timeout):
    config = SimpleNamespace(
        has_configured_platform_credentials=lambda: True,
        ui=SimpleNamespace(setup_host="127.0.0.1", setup_port=5123, open_browser=False),
    )
    calls = []

    monkeypatch.setattr(cli.paths, "ensure_data_dirs", lambda: None)
    monkeypatch.setattr(cli, "_guard_cli_default_state_migration", lambda: None)
    monkeypatch.setattr(cli, "_ensure_config", lambda: config)
    monkeypatch.setattr(cli, "_handover_superseded_desktop_runtime", lambda **kwargs: 0)
    monkeypatch.setattr(vibe.runtime, "claim_desktop_runtime_start", lambda: None)
    monkeypatch.setattr(cli, "_write_status", lambda *args: None)
    monkeypatch.setattr(vibe.runtime, "write_status", lambda *args: None)
    monkeypatch.setattr(vibe.runtime, "effective_ui_bind_host", lambda _config: "127.0.0.1")
    monkeypatch.setattr(cli, "_has_screen", lambda: True)
    monkeypatch.setattr(cli, "_open_browser", lambda _url: pytest.fail("desktop mode must not open a browser"))
    monkeypatch.setattr(vibe.runtime, "claim_ready_service", lambda *args, **kwargs: None)
    monkeypatch.setattr("vibe.install_generations.collect_install_generations", lambda *_args: None)

    def start_service(**kwargs):
        calls.append(("service", kwargs))
        kwargs["start_info"].capture(1234, reused=False)
        return 1234

    def start_ui(host, port, **kwargs):
        calls.append(("ui", host, port, kwargs))
        kwargs["start_info"].capture(5678, reused=False)
        return 5678

    def wait_ready(pid, host, port, *, timeout):
        calls.append(("ready", pid, host, port, timeout))
        return 1234

    monkeypatch.setattr(vibe.runtime, "start_service", start_service)
    monkeypatch.setattr(vibe.runtime, "start_ui", start_ui)
    monkeypatch.setattr(vibe.runtime, "wait_for_desktop_startup_ready", wait_ready)

    assert cli.cmd_start(open_browser=False, desktop_receipt=True, desktop_ready_timeout=ready_timeout) == 0

    service_call = calls[0][1]
    ui_call = calls[1][3]
    ready_call = calls[2]
    assert service_call["wait_for_ready"] is False
    assert service_call["initial_ready_timeout"] == 0
    assert ui_call["wait_for_ready"] is False
    assert ready_call[:4] == ("ready", 1234, "127.0.0.1", 5123)
    expected_budget = 120.0 if ready_timeout is None else ready_timeout
    assert expected_budget - 0.5 < ready_call[4] <= expected_budget
    assert "@avibe-desktop-start:" in capsys.readouterr().out


def test_desktop_receipt_budget_starts_after_configuration(monkeypatch):
    """Startup setup is outside the receipt budget; both launches share the remainder."""
    config = SimpleNamespace(
        has_configured_platform_credentials=lambda: True,
        ui=SimpleNamespace(setup_host="127.0.0.1", setup_port=5123, open_browser=False),
    )
    now = [100.0]
    observed_timeout = []

    monkeypatch.setattr(cli.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(cli.paths, "ensure_data_dirs", lambda: None)
    monkeypatch.setattr(cli, "_guard_cli_default_state_migration", lambda: None)
    monkeypatch.setattr(cli, "_ensure_config", lambda: config)
    monkeypatch.setattr(cli, "_handover_superseded_desktop_runtime", lambda **kwargs: 0)
    monkeypatch.setattr(vibe.runtime, "claim_desktop_runtime_start", lambda: None)
    monkeypatch.setattr(cli, "_write_status", lambda *args: None)
    monkeypatch.setattr(vibe.runtime, "write_status", lambda *args: None)
    monkeypatch.setattr(vibe.runtime, "effective_ui_bind_host", lambda _config: "127.0.0.1")
    monkeypatch.setattr(cli, "_has_screen", lambda: True)
    monkeypatch.setattr(cli, "_open_browser", lambda _url: pytest.fail("desktop mode must not open a browser"))
    monkeypatch.setattr(vibe.runtime, "claim_ready_service", lambda *args, **kwargs: None)
    monkeypatch.setattr("vibe.install_generations.collect_install_generations", lambda *_args: None)

    def slow_configuration():
        now[0] += 0.5
        return config

    def start_service(**kwargs):
        now[0] += 0.25
        kwargs["start_info"].capture(1234, reused=True)
        return 1234

    def start_ui(host, port, **kwargs):
        kwargs["start_info"].capture(5678, reused=True)
        return 5678

    def wait_ready(pid, host, port, *, timeout):
        observed_timeout.append(timeout)
        return pid

    monkeypatch.setattr(cli, "_ensure_config", slow_configuration)
    monkeypatch.setattr(vibe.runtime, "start_service", start_service)
    monkeypatch.setattr(vibe.runtime, "start_ui", start_ui)
    monkeypatch.setattr(vibe.runtime, "wait_for_desktop_startup_ready", wait_ready)

    assert cli.cmd_start(open_browser=False, desktop_receipt=True, desktop_ready_timeout=1.0) == 0
    assert observed_timeout == [0.75]


@pytest.mark.parametrize("service_reused", [False, True])
@pytest.mark.parametrize("ui_reused", [False, True])
def test_desktop_receipt_requires_combined_readiness_even_when_service_is_alive(
    monkeypatch, capsys, service_reused, ui_reused,
):
    """A live timeout must fail; actual rollback stops only created children."""
    state = _ui_refuses_to_start(
        monkeypatch, reused=service_reused, ui_outcome=5678, ui_reused=ui_reused,
    )
    monkeypatch.setattr(vibe.runtime, "pid_alive", lambda pid: True)
    monkeypatch.setattr(vibe.runtime, "wait_for_desktop_startup_ready", lambda *args, **kwargs: None)
    with pytest.raises(RuntimeError, match="did not become ready"):
        cli.cmd_start(open_browser=False, desktop_receipt=True)
    output = capsys.readouterr().out
    assert '"outcome":"ready"' not in output
    assert '"reason":"runtime_not_ready"' in output
    assert ("stop_ui" in state.calls) is (not ui_reused)
    assert ("stop_service" in state.calls) is (not service_reused)
    if not ui_reused:
        assert state.stop_ui_kwargs == [{"stop_remote_access": False}]


def test_desktop_receipt_failure_is_emitted_after_rollback(monkeypatch, capsys):
    config = SimpleNamespace(
        has_configured_platform_credentials=lambda: True,
        ui=SimpleNamespace(setup_host="127.0.0.1", setup_port=5123, open_browser=False),
    )
    stopped = []

    monkeypatch.setattr(cli.paths, "ensure_data_dirs", lambda: None)
    monkeypatch.setattr(cli, "_guard_cli_default_state_migration", lambda: None)
    monkeypatch.setattr(cli, "_ensure_config", lambda: config)
    monkeypatch.setattr(cli, "_handover_superseded_desktop_runtime", lambda **kwargs: 0)
    monkeypatch.setattr(vibe.runtime, "claim_desktop_runtime_start", lambda: None)
    monkeypatch.setattr(cli, "_write_status", lambda *args: None)
    monkeypatch.setattr(vibe.runtime, "effective_ui_bind_host", lambda _config: "127.0.0.1")
    monkeypatch.setattr(vibe.runtime, "start_service", lambda **kwargs: 1234)
    monkeypatch.setattr(
        vibe.runtime,
        "start_ui",
        lambda host, port, **kwargs: (_ for _ in ()).throw(RuntimeError("ui failed")),
    )
    monkeypatch.setattr(
        vibe.runtime,
        "roll_back_start",
        lambda service, ui: stopped.append((service, ui)),
    )

    with pytest.raises(RuntimeError, match="ui failed"):
        cli.cmd_start(open_browser=False, desktop_receipt=True)

    output = capsys.readouterr().out
    assert '"outcome":"failed"' in output
    assert '"reason":"runtime_not_ready"' in output
    assert len(stopped) == 1


@pytest.mark.parametrize(
    ("code", "fields", "reason"),
    [
        ("database_disk_full", {"rollback_confirmed": True}, "database_disk_full"),
        ("database_disk_full", {"rollback_confirmed": False}, "database_disk_full_unconfirmed"),
    ],
)
def test_desktop_receipt_names_why_the_database_update_stopped(monkeypatch, capsys, code, fields, reason):
    _ui_refuses_to_start(monkeypatch, reused=False, ui_outcome=5678)
    monkeypatch.setattr(vibe.runtime, "pid_alive", lambda pid: False)

    def service_died(*args, **kwargs):
        _service_recorded_failure(1234, code, **fields)
        return None

    monkeypatch.setattr(vibe.runtime, "wait_for_desktop_startup_ready", service_died)
    with pytest.raises(RuntimeError):
        cli.cmd_start(open_browser=False, desktop_receipt=True)
    output = capsys.readouterr().out
    assert f'"reason":"{reason}"' in output


def test_an_earlier_starts_recorded_failure_is_not_this_ones(monkeypatch, capsys):
    _ui_refuses_to_start(monkeypatch, reused=False, ui_outcome=5678)
    monkeypatch.setattr(vibe.runtime, "pid_alive", lambda pid: False)
    monkeypatch.setattr(vibe.runtime, "wait_for_desktop_startup_ready", lambda *args, **kwargs: None)
    vibe.runtime.write_json(
        cli.paths.get_runtime_dir() / "service-start-failure.json",
        {"pid": 1234, "code": "database_disk_full", "rollback_confirmed": True, "recorded_at": time.time() - 3600},
    )
    with pytest.raises(RuntimeError):
        cli.cmd_start(open_browser=False, desktop_receipt=True)
    assert '"reason":"runtime_not_ready"' in capsys.readouterr().out


@pytest.mark.parametrize("failure", ["transport", "housekeeping"])
def test_desktop_receipt_failure_after_commit_keeps_runtime(monkeypatch, capsys, failure):
    config = SimpleNamespace(
        has_configured_platform_credentials=lambda: True,
        ui=SimpleNamespace(setup_host="127.0.0.1", setup_port=5123, open_browser=False),
    )
    rolled_back = []

    monkeypatch.setattr(cli.paths, "ensure_data_dirs", lambda: None)
    monkeypatch.setattr(cli, "_guard_cli_default_state_migration", lambda: None)
    monkeypatch.setattr(cli, "_ensure_config", lambda: config)
    monkeypatch.setattr(cli, "_handover_superseded_desktop_runtime", lambda **kwargs: 0)
    monkeypatch.setattr(vibe.runtime, "claim_desktop_runtime_start", lambda: None)
    monkeypatch.setattr(cli, "_write_status", lambda *args: None)
    monkeypatch.setattr(vibe.runtime, "write_status", lambda *args: None)
    monkeypatch.setattr(vibe.runtime, "effective_ui_bind_host", lambda _config: "127.0.0.1")
    monkeypatch.setattr(cli, "_has_screen", lambda: False)
    monkeypatch.setattr(vibe.runtime, "start_service", lambda **kwargs: 1234)
    monkeypatch.setattr(vibe.runtime, "start_ui", lambda host, port, **kwargs: 5678)
    monkeypatch.setattr(vibe.runtime, "wait_for_desktop_startup_ready", lambda *args, **kwargs: 1234)
    monkeypatch.setattr(vibe.runtime, "claim_ready_service", lambda *args, **kwargs: None)
    monkeypatch.setattr("vibe.install_generations.collect_install_generations", lambda *_args: None)
    monkeypatch.setattr(vibe.runtime, "roll_back_start", lambda *args: rolled_back.append(args))
    if failure == "transport":
        monkeypatch.setattr(
            "vibe.desktop_startup.emit_desktop_start_receipt",
            lambda **kwargs: (_ for _ in ()).throw(BrokenPipeError()),
        )
        with pytest.raises(BrokenPipeError):
            cli.cmd_start(open_browser=False, desktop_receipt=True)
    else:
        def fail_housekeeping(*_args):
            assert '"outcome":"ready"' in capsys.readouterr().out
            raise RuntimeError("housekeeping failed after publication")

        monkeypatch.setattr("vibe.install_generations.collect_install_generations", fail_housekeeping)
        assert cli.cmd_start(open_browser=False, desktop_receipt=True) == 0
    assert '"outcome":"failed"' not in capsys.readouterr().out
    assert rolled_back == []


def test_desktop_receipt_pre_resolution_failure_has_no_receipt(monkeypatch, capsys):
    monkeypatch.setattr(cli.paths, "ensure_data_dirs", lambda: None)
    monkeypatch.setattr(cli, "_guard_cli_default_state_migration", lambda: None)
    monkeypatch.setattr(cli, "_ensure_config", lambda: (_ for _ in ()).throw(RuntimeError("config failed")))

    with pytest.raises(RuntimeError, match="config failed"):
        cli.cmd_start(open_browser=False, desktop_receipt=True)

    assert "@avibe-desktop-start:" not in capsys.readouterr().out


@pytest.mark.parametrize(
    ("arguments", "expected"),
    [
        (["stop"], {}),
        (["stop", "--expect-runtime-id", "a" * 64], {"expect_runtime_id": "a" * 64}),
    ],
)
def test_stop_parser_and_main_route_each_stop_mode(monkeypatch, arguments, expected):
    calls = []
    monkeypatch.setattr(cli.sys, "argv", ["vibe", *arguments])
    monkeypatch.setattr(cli, "cache_running_vibe_path", lambda: None)
    monkeypatch.setattr(cli, "cmd_stop", lambda **kwargs: calls.append(kwargs) or 3)

    with pytest.raises(SystemExit) as exited:
        cli.main()

    assert exited.value.code == 3
    assert calls == [expected]


@pytest.mark.parametrize(
    ("arguments", "expected"),
    [
        (["start"], {"open_browser": None, "hand_over": False}),
        (["start", "--hand-over"], {"open_browser": None, "hand_over": True}),
        (
            ["start", "--desktop-receipt"],
            {"open_browser": None, "hand_over": False, "desktop_receipt": True},
        ),
        (
            ["start", "--no-open-browser", "--desktop-receipt", "--desktop-ready-timeout", "600"],
            {"open_browser": False, "hand_over": False, "desktop_receipt": True, "desktop_ready_timeout": 600.0},
        ),
    ],
)
def test_start_parser_and_main_route_desktop_modes(monkeypatch, arguments, expected):
    calls = []
    monkeypatch.setattr(cli.sys, "argv", ["vibe", *arguments])
    monkeypatch.setattr(cli, "cache_running_vibe_path", lambda: None)
    monkeypatch.setattr(cli, "_generation_downgrade_blocks", lambda *args, **kwargs: False)
    monkeypatch.setattr(cli, "cmd_start", lambda **kwargs: calls.append(kwargs) or 0)

    with pytest.raises(SystemExit) as exited:
        cli.main()

    assert exited.value.code == 0
    assert calls == [expected]


def test_remote_parser_accepts_pairing_command():
    parser = cli.build_parser()
    args = parser.parse_args(["remote", "pair", "vrp_test", "--device-name", "Mac Studio"])

    assert args.command == "remote"
    assert args.remote_command == "pair"
    assert args.pairing_key == "vrp_test"
    assert args.device_name == "Mac Studio"


def test_remote_parser_allows_guided_setup_without_subcommand():
    parser = cli.build_parser()
    args = parser.parse_args(["remote"])

    assert args.command == "remote"
    assert args.remote_command is None


def test_remote_parser_accepts_direct_toggle_json():
    parser = cli.build_parser()
    args = parser.parse_args(["remote", "direct", "on", "--json"])

    assert args.command == "remote"
    assert args.remote_command == "direct"
    assert args.direct_command == "on"
    assert args.json is True


@pytest.mark.parametrize("ok", [False, True])
@pytest.mark.parametrize("offline", [False, True])
def test_remote_direct_install_is_explicit_and_never_loads_or_changes_pairing(monkeypatch, capsys, ok, offline):
    from core.direct_transport_runtime import DirectTransportRuntimeManager

    installed = []
    def install(manager):
        installed.append(manager.offline)
        return {"ok": ok, "changed": ok, "reason": None if ok else "direct-transport_runtime_unpublished"}
    def forbidden(*args, **kwargs):
        pytest.fail("Installing the optional binary must not read/change pairing or contact the service")
    monkeypatch.setattr(DirectTransportRuntimeManager, "ensure", install)
    monkeypatch.setattr(v2_config.V2Config, "load", forbidden)
    monkeypatch.setattr(remote_access, "status", forbidden)
    monkeypatch.setattr(remote_access, "_report_runtime_status_async", forbidden)
    args = cli.build_parser().parse_args(
        ["remote", "direct", "install", "--json", *(["--offline"] if offline else [])],
    )
    assert cli.cmd_remote_direct(args) == (0 if ok else 1)
    assert installed == [offline]
    result = json.loads(capsys.readouterr().out)
    assert result["kind"] == "remote_direct_install"
    assert result["ok"] is ok
    assert "direct_setting_changed" not in result


def test_remote_direct_status_loads_persisted_choice(monkeypatch, capsys):
    config = v2_config.V2Config.default()
    config.remote_access.vibe_cloud.set_path_choice("direct", False)
    config.save()
    loaded = []
    def status(config):
        loaded.append(config.remote_access.vibe_cloud.direct)
        return {"ok": True, "direct": {"enabled": loaded[-1], "state": "disabled"}}
    monkeypatch.setattr(remote_access, "status", status)
    monkeypatch.setattr(remote_access, "live_direct_status", lambda *args, **kwargs: None)
    assert cli.cmd_remote_direct(SimpleNamespace(direct_command="status", json=True)) == 0
    assert loaded == [False]
    assert json.loads(capsys.readouterr().out)["direct"]["enabled"] is False


@pytest.mark.parametrize("owner_available", [True, False])
@pytest.mark.parametrize("json_output", [True, False])
def test_remote_status_reports_direct_owner_when_available(monkeypatch, capsys, owner_available, json_output):
    from vibe import direct_lifecycle, remote_rebind

    config = v2_config.V2Config.default()
    cloud = config.remote_access.vibe_cloud
    cloud.set_path_choice("direct", True)
    cloud.enabled, cloud.instance_id, cloud.instance_secret = True, "fixture", "fixture-only"
    cloud.public_url = "https://fixture-app.avibe.bot"
    config.save()
    monkeypatch.setattr(remote_rebind, "read_state", lambda: ("bound", True, None))
    monkeypatch.setattr(remote_access, "_read_pid", lambda: None)
    monkeypatch.setattr(remote_access, "_resolve_binary", lambda config: None)
    monkeypatch.setattr(remote_access, "tunnel_quality_snapshot", lambda: None)
    monkeypatch.setattr(direct_lifecycle, "resolve_direct_transport_binary", lambda config: "/fixture/direct")
    monkeypatch.setattr(runtime, "recorded_ui_is_gone", lambda: not owner_available)
    direct = {"enabled": True, "state": "running", "reason": "published", "transport_running": True,
              "certificate_not_after": "2030-01-01T00:00:00Z"}
    requests = []

    def get(client, url, **kwargs):
        requests.append(url)
        return SimpleNamespace(status_code=200, json=lambda: {"direct": direct, "running": True})

    monkeypatch.setattr(remote_access.requests.Session, "get", get)
    assert cli.cmd_remote_status(SimpleNamespace(json=json_output)) == 0
    output = capsys.readouterr().out
    if json_output:
        payload = json.loads(output)
        assert payload["running"] is False  # The owner response supplies only the direct block.
        if owner_available:
            assert payload["direct"] == direct
        else:
            assert payload["direct"]["reason"] == "owner_not_running"
    else:
        assert "Tunnel: stopped" in output
        if owner_available:
            assert "Direct state: running (published)" in output and "Direct transport: running" in output
            assert direct["certificate_not_after"] in output
        else:
            assert "owner_not_running" in output and "Direct transport: stopped" in output
    assert len(requests) == int(owner_available)


@pytest.mark.parametrize("failure", ["request_error", "not_ok", "not_json", "other_setting", "probe_raises", "config_unreadable"])
def test_remote_status_keeps_its_own_direct_block_when_the_owner_gives_no_usable_answer(monkeypatch, capsys, failure):
    from vibe import direct_lifecycle, remote_rebind

    config = v2_config.V2Config.default()
    cloud = config.remote_access.vibe_cloud
    cloud.set_path_choice("direct", True)
    cloud.enabled, cloud.instance_id, cloud.instance_secret = True, "fixture", "fixture-only"
    cloud.public_url = "https://fixture-app.avibe.bot"
    config.save()
    monkeypatch.setattr(remote_rebind, "read_state", lambda: ("bound", True, None))
    monkeypatch.setattr(remote_access, "_read_pid", lambda: None)
    monkeypatch.setattr(remote_access, "_resolve_binary", lambda config: None)
    monkeypatch.setattr(remote_access, "tunnel_quality_snapshot", lambda: None)
    monkeypatch.setattr(direct_lifecycle, "resolve_direct_transport_binary", lambda config: "/fixture/direct")
    monkeypatch.setattr(runtime, "recorded_ui_is_gone", lambda: False)
    requests = []

    def get(client, url, **kwargs):
        requests.append(kwargs)
        if failure == "request_error":
            raise remote_access.requests.ConnectionError("refused")
        if failure == "not_ok":
            return SimpleNamespace(status_code=503, json=lambda: {"direct": {"enabled": True, "state": "running"}})
        if failure == "not_json":
            def no_json():
                raise ValueError("not json")
            return SimpleNamespace(status_code=200, json=no_json)
        # The owner still answers for the other value of the setting.
        return SimpleNamespace(status_code=200, json=lambda: {"direct": {"enabled": False, "state": "disabled"}})

    monkeypatch.setattr(remote_access.requests.Session, "get", get)
    if failure == "probe_raises":
        def broken():
            raise OSError("state unreadable")
        monkeypatch.setattr(runtime, "recorded_ui_is_gone", broken)
    if failure == "config_unreadable":
        def unreadable():
            raise ValueError("config does not load")
        monkeypatch.setattr(v2_config.V2Config, "load", unreadable)
    assert cli.cmd_remote_status(SimpleNamespace(json=True)) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["running"] is False and "state" in payload["direct"]
    assert payload["direct"].get("transport_running") is not True and payload["direct"]["state"] != "running"
    if failure == "config_unreadable":
        # Nothing names the owner's address without a config: it is not asked.
        assert requests == [] and payload["enabled"] is False
    elif failure == "probe_raises":
        assert requests == []
    else:
        # One read, bounded, of this machine only.
        assert len(requests) == 1 and requests[0]["timeout"] == (0.5, 1.0) and requests[0]["allow_redirects"] is False
    if failure != "config_unreadable":
        assert payload["direct"]["enabled"] is True and payload["direct"]["reason"] == "owner_not_running"


def test_remote_parser_accepts_status_json():
    parser = cli.build_parser()
    args = parser.parse_args(["remote", "status", "--json"])

    assert args.command == "remote"
    assert args.remote_command == "status"
    assert args.json is True


@pytest.mark.parametrize("json_output", [False, True])
def test_cmd_remote_direct_on_writes_setting_without_restart(monkeypatch, capsys, json_output):
    import config.v2_config as v2_config

    saved = []
    config = v2_config.V2Config.default()
    config.remote_access.vibe_cloud.set_path_choice("direct", False)

    def fake_update(mutator):
        mutator(config)
        saved.append(config.remote_access.vibe_cloud.direct)
        return config

    monkeypatch.setattr(v2_config, "update_config_fields", fake_update)
    monkeypatch.setattr(remote_access, "live_direct_status", lambda *args, **kw: None)
    monkeypatch.setattr(remote_access, "_report_runtime_status_async", lambda *args, **kw: None)
    monkeypatch.setattr(
        remote_access,
        "status",
        lambda config=None: {
            "ok": True,
            "public_url": "https://private-name-app.avibe.bot",
            "cloudflared_path": "/private/transport/path",
            "direct": {
                "enabled": True,
                "state": "transport-not-installed",
                "reason": "transport_not_installed",
                "certificate_not_after": None,
                "transport_running": False,
            },
        },
    )

    result = cli.cmd_remote_direct(SimpleNamespace(direct_command="on", json=json_output))

    assert result == 0
    assert saved == [True]
    output = capsys.readouterr().out
    assert "private-name" not in output and "/private/transport/path" not in output
    if json_output:
        payload = json.loads(output)
        assert payload["direct"]["state"] == "transport-not-installed"
        assert payload["direct_setting_changed"] is True
        assert "public_url" not in payload and "cloudflared_path" not in payload
    else:
        assert "Direct paths enabled." in output


@pytest.mark.parametrize("avibe,connected,closed,opens", [
    ("running", True, None, "Open:"), ("running", True, "address_soon", "Open:"),
    ("running", False, "tunnel_not_connected", "Once it is connected, open:"),
    ("not_running", True, "avibe_not_running", "Once Avibe runs, open:"),
    ("not_answering", True, "avibe_not_answering", "Once Avibe answers, open:")])
def test_cmd_remote_pair_prompts_and_reports_success(monkeypatch, capsys, avibe, connected, closed, opens):
    captured = {}

    monkeypatch.setattr(cli.getpass, "getpass", lambda prompt: "vrp_prompt")
    monkeypatch.setattr(remote_access, "connector_connects", lambda **_how: connected)
    monkeypatch.setattr(remote_access, "address_opens", lambda **_how: closed is None)
    monkeypatch.setattr(remote_access, "avibe_state", lambda **_how: avibe)
    monkeypatch.setattr(remote_rebind, "read_state", lambda: ("bound", True, None))

    def fake_pair(pairing_key: str, backend_url: str, device_name: str):
        captured.update(
            {
                "pairing_key": pairing_key,
                "backend_url": backend_url,
                "device_name": device_name,
            }
        )
        return {
            "ok": True,
            "public_url": "https://alex.avibe.bot",
            "running": True,
            "start": {"ok": True},
        }

    monkeypatch.setattr(remote_access, "pair", fake_pair)

    result = cli.cmd_remote_pair(
        SimpleNamespace(
            pairing_key=None,
            backend_url="https://backend.test",
            device_name="Mac Studio",
            json=False,
        )
    )

    assert result == 0
    assert captured == {
        "pairing_key": "vrp_prompt",
        "backend_url": "https://backend.test",
        "device_name": "Mac Studio",
    }
    output = capsys.readouterr().out
    # The connector's process runs in all of them. The address opens only once Avibe answers behind it, Cloudflare has
    # registered a connection, and its entrances know the way to it.
    assert ("Remote access is ready" in output) is (closed is None)
    assert ("Tunnel: connected" in output) is (closed in (None, "address_soon"))
    assert [key for key in ("tunnel_not_connected", "avibe_not_running", "avibe_not_answering", "address_soon")
            if remote_rebind.TEXT[key] in output] == ([closed] if closed else [])
    assert f"\n{opens}\n" in output
    assert "https://alex.avibe.bot" in output
    assert "vibe remote status" in output


@pytest.mark.parametrize("command", ["status", "again"])
@pytest.mark.parametrize("connections", [0, 1, None])
def test_a_running_tunnel_is_not_called_connected_before_it_is(monkeypatch, capsys, connections, command):
    bound = {"ok": True, "paired": True, "enabled": True, "running": True, "pid": 7, "public_url": "https://alex.avibe.bot"}
    monkeypatch.setattr(remote_access, "status", lambda config: bound)
    monkeypatch.setattr(remote_access, "_state_connector", lambda name: {"pid": 7, "metrics_url": "http://127.0.0.1:1"})
    monkeypatch.setattr(remote_access, "_running_connector_has_metrics", lambda pid: pid == 7)
    monkeypatch.setattr(remote_access, "_is_cloudflared_pid", lambda pid: pid == 7)

    def scrape(_url):
        if connections is None:
            raise remote_access.requests.ConnectionError("not listening yet")
        return SimpleNamespace(registered_connections=connections)

    monkeypatch.setattr(remote_access.tunnel_quality, "scrape_metrics", scrape)
    monkeypatch.setattr(remote_access, "avibe_state", lambda **_how: "running")
    if command == "status":
        assert cli.cmd_remote_status(SimpleNamespace(json=False)) == 0
    else:
        cli._print_remote_already_configured(bound)
    out = capsys.readouterr().out
    assert ("Tunnel: running, not connected to Cloudflare" in out, "Tunnel: connected" in out) == (connections != 1, connections == 1)
    assert ("Once it is connected, open:" in out) is (command == "again" and connections != 1)


@pytest.mark.parametrize("state", ["running", "not_answering", "not_running"])
@pytest.mark.parametrize("tunnel", [True, False])
def test_every_remote_command_says_when_avibe_itself_keeps_the_address_closed(monkeypatch, capsys, state, tunnel):
    bound = {"ok": True, "paired": True, "enabled": True, "running": tunnel, "public_url": "https://alex.avibe.bot"}
    monkeypatch.setattr(remote_access, "status", lambda config: dict(bound))
    monkeypatch.setattr(remote_access, "start", lambda: dict(bound))
    monkeypatch.setattr(remote_access, "live_direct_status", lambda config: None)
    monkeypatch.setattr(remote_access, "avibe_state", lambda **_how: state)

    for command in (lambda: cli.cmd_remote_status(SimpleNamespace(json=False)), lambda: cli._print_remote_already_configured(bound),
                    lambda: cli.cmd_remote_start(SimpleNamespace(json=False))):
        assert not command()
        out = capsys.readouterr().out
        assert [key for key, line in cli._AVIBE_BEHIND.items() if line in out] == ([state] if state != "running" else [])
    cli._print_remote_already_configured(bound)
    assert ("\nOpen:\n" in capsys.readouterr().out) is (state == "running" and tunnel)
    assert cli.cmd_remote_status(SimpleNamespace(json=True)) == 0
    assert json.loads(capsys.readouterr().out)["avibe"] == state


@pytest.mark.parametrize("missing", ["paired", "enabled"])
def test_the_status_asks_for_avibe_only_where_an_address_hangs_on_it(monkeypatch, capsys, missing):
    status = {"ok": True, "paired": True, "enabled": True, "running": False, missing: False}
    monkeypatch.setattr(remote_access, "status", lambda config: dict(status))
    monkeypatch.setattr(remote_access, "avibe_state", lambda **_how: pytest.fail("asked"))

    assert cli.cmd_remote_status(SimpleNamespace(json=False)) == 0
    assert "Avibe:" not in capsys.readouterr().out


def test_the_connector_is_asked_directly_although_the_network_has_a_proxy(monkeypatch):
    import http.server
    import threading

    class Connector(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            body = b'{"readyConnections": 1}' if self.path == "/ready" else b""
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Connector)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        for name in ("no_proxy", "NO_PROXY"):
            monkeypatch.delenv(name, raising=False)
        for name in ("http_proxy", "HTTP_PROXY", "all_proxy", "ALL_PROXY"):
            monkeypatch.setenv(name, "http://127.0.0.1:9")
        connector = {"pid": 7, "metrics_url": f"http://127.0.0.1:{server.server_address[1]}"}
        monkeypatch.setattr(remote_access, "_state_connector", lambda name: connector if name == "active" else None)
        monkeypatch.setattr(remote_access, "_is_cloudflared_pid", lambda pid: pid == 7)
        assert remote_access.connector_connects(within=2)
    finally:
        server.shutdown()
        server.server_close()


def test_a_connector_that_replaces_another_is_waited_for(monkeypatch):
    # `start` ends a connector that did not connect in time and starts a second one: between the two there is none.
    records = iter([None, {"pid": 7, "metrics_url": "http://127.0.0.1:1"}, {"pid": 8, "metrics_url": "http://127.0.0.1:2"}])
    monkeypatch.setattr(remote_access, "_state_connector", lambda name: next(records) if name == "active" else None)
    monkeypatch.setattr(remote_access, "_is_cloudflared_pid", lambda pid: pid in {7, 8})
    monkeypatch.setattr(remote_access.tunnel_quality, "scrape_metrics",
                        lambda url: SimpleNamespace(registered_connections=int(url.endswith("2"))))
    monkeypatch.setattr(remote_access.time, "sleep", lambda _seconds: None)
    assert remote_access.connector_connects()


def test_cmd_remote_pair_fails_when_tunnel_does_not_start(monkeypatch, capsys):
    monkeypatch.setattr(cli.getpass, "getpass", lambda prompt: "vrp_prompt")

    def fake_pair(pairing_key: str, backend_url: str, device_name: str):
        return {
            "ok": True,
            "public_url": "https://alex.avibe.bot",
            "running": False,
            "start": {"ok": False, "error": "cloudflared_spawn_failed", "detail": "spawn failed"},
        }

    monkeypatch.setattr(remote_access, "pair", fake_pair)

    result = cli.cmd_remote_pair(
        SimpleNamespace(
            pairing_key=None,
            backend_url="https://backend.test",
            device_name="Mac Studio",
            json=False,
        )
    )

    assert result == 1
    output = capsys.readouterr()
    assert "Step 3: Binding saved" in output.out
    assert "This computer is bound, but the tunnel did not start." in output.err
    assert "vibe remote start" in output.err


def test_cmd_remote_pair_json_marks_start_failure_as_not_ok(monkeypatch, capsys):
    monkeypatch.setattr(cli.getpass, "getpass", lambda prompt: "vrp_prompt")

    def fake_pair(pairing_key: str, backend_url: str, device_name: str):
        return {
            "ok": True,
            "pairing": {"ok": True},
            "public_url": "https://alex.avibe.bot",
            "running": False,
            "start": {"ok": False, "error": "cloudflared_spawn_failed"},
        }

    monkeypatch.setattr(remote_access, "pair", fake_pair)

    result = cli.cmd_remote_pair(
        SimpleNamespace(
            pairing_key="vrp_test",
            backend_url="https://backend.test",
            device_name="Mac Studio",
            json=True,
        )
    )

    assert result == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is False
    assert payload["pairing"] == {"ok": True}
    assert payload["start"]["ok"] is False
    assert payload["error"] == "cloudflared_spawn_failed"


def test_cmd_remote_pair_maps_invalid_key_to_user_action(monkeypatch, capsys):
    monkeypatch.setattr(
        remote_access,
        "pair",
        lambda *args, **kwargs: {"ok": False, "error": "invalid_pairing_key", "status": 400},
    )

    result = cli.cmd_remote_pair(
        SimpleNamespace(
            pairing_key="vrp_bad",
            backend_url="https://backend.test",
            device_name="Mac Studio",
            json=False,
        )
    )

    assert result == 1
    error_output = capsys.readouterr().err
    assert "it was used or replaced, or it has expired" in error_output
    assert "vibe remote login" in error_output


def test_cmd_remote_pair_missing_key_fails_without_request(monkeypatch, capsys):
    pair_calls = []

    monkeypatch.setattr(cli.getpass, "getpass", lambda prompt: "")
    monkeypatch.setattr(remote_access, "pair", lambda *args, **kwargs: pair_calls.append(args))

    result = cli.cmd_remote_pair(
        SimpleNamespace(
            pairing_key=None,
            backend_url="https://backend.test",
            device_name="Mac Studio",
            json=False,
        )
    )

    assert result == 1
    assert pair_calls == []
    assert "vibe remote login" in capsys.readouterr().err


@pytest.mark.parametrize("piped", ["vrp_piped", ""])
def test_cmd_remote_pair_json_takes_the_key_from_a_pipe(tmp_path, piped):
    """`echo KEY | vibe remote pair --json` in a script: no key in the command line, and stdout holds the answer alone."""
    script = (
        "import json, sys\n"
        "from types import SimpleNamespace\n"
        "from vibe import cli, remote_access\n"
        "remote_access.pair_for_cli = lambda key, *_a, **_k: {'ok': True, 'took': key, 'start': {'ok': True}}\n"
        "sys.exit(cli.cmd_remote_pair(SimpleNamespace(pairing_key=None, backend_url='https://backend.test', device_name='x', json=True)))\n"
    )
    done = subprocess.run([sys.executable, "-c", script], input=piped + "\n", capture_output=True, text=True, timeout=60,
                          cwd=Path(cli.__file__).resolve().parents[1], env={**os.environ, "AVIBE_HOME": str(tmp_path)},
                          start_new_session=True)  # As under cron or in a container: no terminal to ask.
    answer = json.loads(done.stdout)
    if piped:
        assert (done.returncode, answer["ok"], answer["took"]) == (0, True, piped), done.stderr
    else:
        assert (done.returncode, answer["ok"], answer["error"]) == (1, False, "missing_pairing_key"), done.stderr


@pytest.mark.parametrize("raw_value", ["nan", "inf", "-inf"])
def test_restart_parser_rejects_non_finite_delay_seconds(raw_value):
    parser = cli.build_parser()

    with pytest.raises(SystemExit):
        parser.parse_args(["restart", "--delay-seconds", raw_value])


def test_stop_pid_handles_process_lookup_race(monkeypatch):
    # stop_pid logs its target's command line, which a literal pid reads off a real process.
    pid = fake_pid()
    monkeypatch.setattr(runtime.os, "name", "posix", raising=False)
    monkeypatch.setattr(runtime, "pid_alive", lambda pid: True)
    monkeypatch.setattr(runtime, "write_shutdown_intent", lambda *args, **kwargs: None)

    def _kill(pid, sig):
        raise ProcessLookupError()

    monkeypatch.setattr(runtime.os, "kill", _kill)

    assert runtime.stop_pid(pid) is False


def test_stop_pid_handles_permission_error(monkeypatch):
    # stop_pid logs its target's command line, which a literal pid reads off a real process.
    pid = fake_pid()
    monkeypatch.setattr(runtime.os, "name", "posix", raising=False)
    monkeypatch.setattr(runtime, "pid_alive", lambda pid: True)
    monkeypatch.setattr(runtime, "write_shutdown_intent", lambda *args, **kwargs: None)

    def _kill(pid, sig):
        raise PermissionError()

    monkeypatch.setattr(runtime.os, "kill", _kill)

    assert runtime.stop_pid(pid) is False


def test_stop_pid_writes_shutdown_intent_before_sigterm(monkeypatch):
    # stop_pid logs its target's command line, which a literal pid reads off a real process.
    pid = fake_pid()
    monkeypatch.setattr(runtime.os, "name", "posix", raising=False)
    alive_results = iter([True, False])
    monkeypatch.setattr(runtime, "pid_alive", lambda pid: next(alive_results))
    calls = []

    def _kill(pid, sig):
        calls.append((pid, sig))

    monkeypatch.setattr(runtime.os, "kill", _kill)
    monkeypatch.setattr(runtime.time, "sleep", lambda _seconds: None)
    monkeypatch.setattr(runtime, "write_shutdown_intent", lambda *args, **kwargs: calls.append(("intent", args, kwargs)))

    assert runtime.stop_pid(pid) is True
    assert calls[0][0] == "intent"
    assert calls[0][1] == (pid,)
    assert calls[0][2]["signum"] == signal.SIGTERM
    assert calls[1] == (pid, signal.SIGTERM)


def test_start_ui_reuses_existing_live_pid(tmp_path, monkeypatch):
    monkeypatch.setattr(paths, "get_vibe_remote_dir", lambda: tmp_path / ".vibe_remote")
    runtime.ensure_dirs()
    paths.get_runtime_ui_pid_path().write_text("12345", encoding="utf-8")

    monkeypatch.setattr(runtime, "pid_alive", lambda pid: pid == 12345)
    monkeypatch.setattr(
        runtime,
        "ui_server_compatible",
        lambda host, port: host == "127.0.0.1" and port == 5123,
    )
    monkeypatch.setattr(
        runtime,
        "get_process_command",
        lambda pid: (
            f"{sys.executable} -c "
            "\"from vibe.ui_server import run_ui_server; run_ui_server('127.0.0.1', 5123)\""
            if pid == 12345
            else None
        ),
    )

    def fail_spawn(*_args, **_kwargs):
        raise AssertionError("start_ui should not spawn when an existing UI process is healthy")

    monkeypatch.setattr(runtime, "spawn_background", fail_spawn)

    assert runtime.start_ui("127.0.0.1", 5123) == 12345


# A UI server as far as `ui_server_compatible` can tell -- every path answers
# the readiness the real one gives -- whose command line names the real one.
_STUB_UI_SERVER = """# stands in for vibe.ui_server's run_ui_server
import http.server, json
class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        body = json.dumps({"schema_version": 1, "product": "avibe", "ready": True}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
    def log_message(self, *args):
        pass
server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
print(server.server_address[1], flush=True)
server.serve_forever()
"""


def test_a_start_identifies_a_serving_ui_without_an_external_lookup_so_a_stop_ends_it(tmp_path, monkeypatch):
    """The UI a hard-killed service left serving is still stopped by the next stop.

    After the service is killed outright the next start finds the recorded UI
    serving. Its command line came from ``ps`` or PowerShell, and where that
    could not run -- a setuid ``ps`` barred by a macOS sandbox, a PowerShell
    lookup that failed or timed out -- the start took the UI for another
    program, dropped its record and started a replacement, which died on the
    port. The old UI kept serving with nothing pointing at it, and ``vibe
    stop`` left it running.
    """

    # The recorded UI and its stopper must actually share the same home.
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path / ".vibe_remote"))
    runtime.ensure_dirs()
    stub = tmp_path / "vibe"
    stub.mkdir()
    (stub / "__init__.py").touch()
    (stub / "ui_server.py").write_text("def run_ui_server(*args):\n" + textwrap.indent(_STUB_UI_SERVER, "    "))
    ui = subprocess.Popen(
        runtime.ui_server_argv(sys.executable, "127.0.0.1", 0), cwd=tmp_path, stdout=subprocess.PIPE, text=True
    )
    try:
        port = int(ui.stdout.readline())
        paths.get_runtime_ui_pid_path().write_text(str(ui.pid), encoding="utf-8")

        def no_external_lookup(command, **kwargs):
            raise OSError(f"no external process can run here: {command[0]}")

        monkeypatch.setattr(runtime.subprocess, "run", no_external_lookup)
        replacements = []

        def die_on_the_port(args, pid_path, *_args, **_kwargs):
            replacements.append(args)
            pid_path.write_text(str(fake_pid()), encoding="utf-8")
            return fake_pid()

        monkeypatch.setattr(runtime, "spawn_background", die_on_the_port)
        info = runtime.ProcessStartInfo()

        started = runtime.start_ui("127.0.0.1", port, wait_for_ready=False, start_info=info)
        runtime.stop_ui(stop_remote_access=False)

        try:
            ui.wait(timeout=15)
        except subprocess.TimeoutExpired:
            pytest.fail("the stop left the recorded UI serving")
        assert replacements == []
        assert started == ui.pid
        assert (info.pid, info.reused) == (ui.pid, True)
    finally:
        if ui.poll() is None:
            ui.kill()
        ui.wait(timeout=10)
        ui.stdout.close()


@pytest.mark.parametrize("ui_answers", [False, True])
def test_start_ui_never_adopts_a_recorded_pid_it_cannot_identify(tmp_path, monkeypatch, ui_answers):
    """A UI answering on the port is not shown to be the recorded pid.

    A pid whose command line cannot be read -- one psutil may not read, so not
    a process this user started -- is replaced whether or not some UI answers:
    adopting it would hand the next stop a process that may not be the UI.
    """

    monkeypatch.setattr(paths, "get_vibe_remote_dir", lambda: tmp_path / ".vibe_remote")
    runtime.ensure_dirs()
    paths.get_runtime_ui_pid_path().write_text("12345", encoding="utf-8")

    monkeypatch.setattr(runtime, "pid_alive", lambda pid: pid == 12345)
    monkeypatch.setattr(runtime, "ui_server_compatible", lambda host, port: ui_answers)
    monkeypatch.setattr(runtime, "get_process_command", lambda pid: None)
    monkeypatch.setattr(runtime, "wait_for_ui_server", lambda host, port: True)
    monkeypatch.setattr(runtime, "_wait_for_ui_and_service", lambda *_a: True)

    def fail_stop(pid, timeout=5):
        raise AssertionError(f"a pid that cannot be identified should not be stopped: {pid}")

    def fake_spawn(args, pid_path, stdout_name, stderr_name, env=None):
        pid_path.write_text("67890", encoding="utf-8")
        return 67890

    monkeypatch.setattr(runtime, "stop_pid", fail_stop)
    monkeypatch.setattr(runtime, "spawn_background", fake_spawn)

    assert runtime.start_ui("127.0.0.1", 5123) == 67890
    assert paths.get_runtime_ui_pid_path().read_text(encoding="utf-8") == "67890"


def test_start_ui_does_not_reuse_unrelated_pid_with_healthy_endpoint(tmp_path, monkeypatch):
    monkeypatch.setattr(paths, "get_vibe_remote_dir", lambda: tmp_path / ".vibe_remote")
    runtime.ensure_dirs()
    paths.get_runtime_ui_pid_path().write_text("12345", encoding="utf-8")

    monkeypatch.setattr(runtime, "pid_alive", lambda pid: pid == 12345)
    monkeypatch.setattr(runtime, "ui_server_healthy", lambda host, port: True)
    monkeypatch.setattr(runtime, "get_process_command", lambda pid: "/usr/bin/unrelated --work" if pid == 12345 else None)
    monkeypatch.setattr(runtime, "wait_for_ui_server", lambda host, port: True)
    monkeypatch.setattr(runtime, "_wait_for_ui_and_service", lambda *_a: True)

    def fail_stop(pid, timeout=5):
        raise AssertionError(f"unrelated pid should not be stopped: {pid}")

    def fake_spawn(args, pid_path, stdout_name, stderr_name, env=None):
        pid_path.write_text("67890", encoding="utf-8")
        return 67890

    monkeypatch.setattr(runtime, "stop_pid", fail_stop)
    monkeypatch.setattr(runtime, "spawn_background", fake_spawn)

    assert runtime.start_ui("127.0.0.1", 5123) == 67890
    assert paths.get_runtime_ui_pid_path().read_text(encoding="utf-8") == "67890"


@pytest.mark.parametrize('case', ['binds', 'replaced', 'orphan', 'expired', 'timeout'])
def test_second_start_waits_only_for_a_young_ui_with_its_starter(start_runtime, monkeypatch, case):
    env = {}
    stopped = []
    probes = []
    now = [0.0]
    spawn = runtime.spawn_background

    def record(*args, **kwargs):
        env.update(kwargs['env'])
        return spawn(*args, **kwargs)

    monkeypatch.setattr(runtime, 'spawn_background', record)
    assert runtime.start_ui('127.0.0.1', 5123, wait_for_ready=False) == 5678
    monkeypatch.setattr(runtime, 'process_start_token', lambda pid: f'start-{pid}')
    runtime._write_runtime_pid(start_runtime.ui_path, 5678)
    starter = SimpleNamespace(pid=os.getpid())
    child = SimpleNamespace(environ=lambda: env, parent=lambda: None if case == 'orphan' else starter)
    monkeypatch.setattr(runtime.psutil, 'Process', lambda pid: child)
    monkeypatch.setattr(runtime, 'pid_alive', lambda pid: pid in (5678, 9012, starter.pid))
    monkeypatch.setattr(runtime, '_stop_runtime_pid', lambda pid, *_: stopped.append(pid) or True)
    monkeypatch.setattr(runtime, 'process_age_seconds', lambda pid: {'expired': 121, 'timeout': 119.95}.get(case, 1))

    def pause(seconds):
        now[0] += seconds
        if case == 'replaced':
            start_runtime.ui_path.write_text('9012', encoding='utf-8')
        assert now[0] < 1

    def compatible(host, port, **kwargs):
        probes.append(port)
        return case in ('binds', 'replaced') and len(probes) > 1

    monkeypatch.setattr(runtime, 'time', SimpleNamespace(monotonic=lambda: now[0], sleep=pause))
    monkeypatch.setattr(runtime, 'ui_server_compatible', compatible)
    info = runtime.ProcessStartInfo()
    pid = runtime.start_ui('127.0.0.1', 5123, start_info=info)
    if case in ('binds', 'replaced'):
        assert pid == info.pid == (9012 if case == 'replaced' else 5678)
        assert info.reused and not stopped and start_runtime.spawned == ['ui']
    else:
        assert not info.reused and stopped == [5678]
        assert now[0] == pytest.approx(.05 if case == 'timeout' else 0)


@pytest.mark.parametrize("stale_because", ["health check fails", "another program"])
def test_start_ui_replaces_stale_live_pid(tmp_path, monkeypatch, stale_because):
    monkeypatch.setattr(paths, "get_vibe_remote_dir", lambda: tmp_path / ".vibe_remote")
    runtime.ensure_dirs()
    paths.get_runtime_ui_pid_path().write_text("12345", encoding="utf-8")
    stopped = []

    monkeypatch.setattr(runtime, "pid_alive", lambda pid: pid == 12345)
    # Adoption is decided by `ui_server_compatible`, which probes the real
    # listener. Stubbing only `ui_server_healthy` let this test reach whatever
    # answers on 127.0.0.1:5123 -- a developer's own running UI -- and adopt it.
    monkeypatch.setattr(runtime, "ui_server_compatible", lambda host, port: stale_because != "health check fails")
    monkeypatch.setattr(runtime, "_ui_of_another_program", lambda pid: stale_because == "another program")
    monkeypatch.setattr(
        runtime,
        "get_process_command",
        lambda pid: (
            f"{sys.executable} -c "
            "\"from vibe.ui_server import run_ui_server; run_ui_server('127.0.0.1', 5123)\""
            if pid == 12345
            else None
        ),
    )
    monkeypatch.setattr(runtime, "_stop_runtime_pid", lambda pid, *_: stopped.append(pid) or True)
    monkeypatch.setattr(runtime, "wait_for_ui_server", lambda host, port: True)
    monkeypatch.setattr(runtime, "_wait_for_ui_and_service", lambda *_a: True)

    def fake_spawn(args, pid_path, stdout_name, stderr_name, env=None):
        assert args[3:] == ['127.0.0.1', '5123'] and runtime._is_ui_server_argv(args)
        assert '127.0.0.1' not in args[2]
        pid_path.write_text("67890", encoding="utf-8")
        return 67890

    monkeypatch.setattr(runtime, "spawn_background", fake_spawn)

    assert runtime.start_ui("127.0.0.1", 5123) == 67890
    assert stopped == [12345]
    assert paths.get_runtime_ui_pid_path().read_text(encoding="utf-8") == "67890"


def test_start_ui_does_not_stop_unrelated_reused_pid(tmp_path, monkeypatch):
    monkeypatch.setattr(paths, "get_vibe_remote_dir", lambda: tmp_path / ".vibe_remote")
    runtime.ensure_dirs()
    paths.get_runtime_ui_pid_path().write_text("12345", encoding="utf-8")

    monkeypatch.setattr(runtime, "pid_alive", lambda pid: pid == 12345)
    monkeypatch.setattr(runtime, "ui_server_healthy", lambda host, port: False)
    monkeypatch.setattr(runtime, "get_process_command", lambda pid: "/usr/bin/unrelated --work" if pid == 12345 else None)
    monkeypatch.setattr(runtime, "wait_for_ui_server", lambda host, port: True)
    monkeypatch.setattr(runtime, "_wait_for_ui_and_service", lambda *_a: True)

    def fail_stop(pid, timeout=5):
        raise AssertionError(f"unrelated pid should not be stopped: {pid}")

    def fake_spawn(args, pid_path, stdout_name, stderr_name, env=None):
        pid_path.write_text("67890", encoding="utf-8")
        return 67890

    monkeypatch.setattr(runtime, "stop_pid", fail_stop)
    monkeypatch.setattr(runtime, "spawn_background", fake_spawn)

    assert runtime.start_ui("127.0.0.1", 5123) == 67890
    assert paths.get_runtime_ui_pid_path().read_text(encoding="utf-8") == "67890"


def test_start_ui_waits_for_replacement_health(tmp_path, monkeypatch):
    monkeypatch.setattr(paths, "get_vibe_remote_dir", lambda: tmp_path / ".vibe_remote")
    runtime.ensure_dirs()
    waited = []

    monkeypatch.setattr(runtime, "wait_for_ui_server", lambda host, port: waited.append((host, port)) or True)
    monkeypatch.setattr(runtime, "spawn_background", lambda *args, **kwargs: 67890)

    assert runtime.start_ui("127.0.0.1", 5123) == 67890
    assert waited == [("127.0.0.1", 5123)]


def test_start_ui_can_skip_replacement_health_wait(tmp_path, monkeypatch):
    monkeypatch.setattr(paths, "get_vibe_remote_dir", lambda: tmp_path / ".vibe_remote")
    runtime.ensure_dirs()

    def fail_wait(host, port):
        raise AssertionError(f"start_ui should not wait for health: {host}:{port}")

    monkeypatch.setattr(runtime, "wait_for_ui_server", fail_wait)
    monkeypatch.setattr(runtime, "spawn_background", lambda *args, **kwargs: 67890)

    assert runtime.start_ui("127.0.0.1", 5123, wait_for_ready=False) == 67890


def test_ui_health_url_uses_loopback_for_wildcard_bind():
    assert runtime._ui_health_url("0.0.0.0", 5100) == "http://127.0.0.1:5100/health"
    assert runtime._ui_health_url("::", 5100) == "http://[::1]:5100/health"


def test_shutdown_intent_round_trip(tmp_path, monkeypatch):
    monkeypatch.setattr(paths, "get_vibe_remote_dir", lambda: tmp_path / ".vibe_remote")
    runtime.ensure_dirs()
    monkeypatch.setattr(runtime.time, "time", lambda: 1000.0)
    monkeypatch.setattr(runtime, "get_process_command", lambda pid: f"cmd-{pid}")

    runtime.write_shutdown_intent(12345, reason="test")
    payload = runtime.consume_shutdown_intent(12345, signal.SIGTERM)

    assert payload is not None
    assert payload["target_pid"] == 12345
    assert payload["sender_pid"] == os.getpid()
    assert not runtime.get_shutdown_intent_path().exists()


def test_shutdown_intent_rejects_stale_payload(tmp_path, monkeypatch):
    monkeypatch.setattr(paths, "get_vibe_remote_dir", lambda: tmp_path / ".vibe_remote")
    runtime.ensure_dirs()
    monkeypatch.setattr(runtime.time, "time", lambda: 1000.0)
    runtime.write_json(
        runtime.get_shutdown_intent_path(),
        {
            "target_pid": 12345,
            "signum": signal.SIGTERM,
            "created_at": 900.0,
        },
    )

    assert runtime.consume_shutdown_intent(12345, signal.SIGTERM) is None


@pytest.mark.parametrize("consumer", ["model-hub", "tmux", "ripgrep"])
def test_runtime_clean_reclaims_each_shared_consumer_in_preview_and_real_run(
    monkeypatch,
    capsys,
    tmp_path,
    consumer,
):
    if consumer == "model-hub":
        from vibe.model_hub_runtime.installer import EngineRuntimeManager

        manager = EngineRuntimeManager(
            runtime_dir=tmp_path / "model-hub-runtime",
            manifest_path=tmp_path / "fixture-manifest-override.json",
            offline=True,
        )
    elif consumer == "tmux":
        from core.tmux_runtime import TmuxRuntimeManager

        manager = TmuxRuntimeManager(
            runtime_dir=tmp_path / "tmux-runtime",
            offline=True,
        )
    else:
        from core.ripgrep_runtime import RipgrepRuntimeManager

        manager = RipgrepRuntimeManager(
            runtime_dir=tmp_path / "ripgrep-runtime",
            offline=True,
        )

    from core.managed_runtime import runtime_platform_tag

    versions_dir = manager.runtime_dir / "versions"
    current_install = versions_dir / "current"
    stale_install = versions_dir / "stale"
    current_install.mkdir(parents=True)
    stale_install.mkdir()
    manifest_sha = "a" * 64
    current_archive_sha = "b" * 64
    stale_archive_sha = "c" * 64
    binary_sha = hashlib.sha256(b"fixture").hexdigest()
    for install_dir, version, archive_sha in (
        (current_install, "current", current_archive_sha),
        (stale_install, "stale", stale_archive_sha),
    ):
        binary = install_dir / manager.spec.default_bin_path
        binary.parent.mkdir(parents=True, exist_ok=True)
        binary.write_text("fixture", encoding="utf-8")
        binary.chmod(0o755)
        (install_dir / manager.spec.metadata_filename).write_text(
            json.dumps(
                {
                    "provider": "manifest",
                    "runtime_id": manager.spec.runtime_id,
                    "runtime_version": version,
                    "platform": runtime_platform_tag(),
                    "manifest_sha256": manifest_sha,
                    "manifest_source": "package:tests/runtime-manifest.json",
                    "archive_name": f"fixture-{version}.tar.gz",
                    "archive_sha256": archive_sha,
                    "binary_sha256": binary_sha,
                    "bin_path": manager.spec.default_bin_path,
                }
            ),
            encoding="utf-8",
        )
    (manager.runtime_dir / "current.json").write_text(
        json.dumps(
            {
                "provider": "manifest",
                "runtime_id": manager.spec.runtime_id,
                "runtime_version": "current",
                "platform": runtime_platform_tag(),
                "install_dir": str(current_install),
                "manifest_sha256": manifest_sha,
                "archive_sha256": current_archive_sha,
                "bin_path": manager.spec.default_bin_path,
            }
        ),
        encoding="utf-8",
    )

    class FakeShowRuntimeManager:
        def clean(self, *, keep_previous=1, dry_run=False):
            return {
                "ok": True,
                "removed": [],
                "archives": {"removed_count": 0, "candidate_count": 0},
            }

    def clean_consumer(*, keep_previous, dry_run):
        assert keep_previous == 0
        return manager.clean(keep_previous=keep_previous, dry_run=dry_run)

    monkeypatch.setattr(cli, "_show_runtime_manager_from_args", lambda _args: FakeShowRuntimeManager())
    monkeypatch.setattr(
        cli,
        "_managed_runtime_cleaners",
        lambda: ((manager.spec.runtime_id, clean_consumer),),
    )
    parser = cli.build_parser()

    preview_args = parser.parse_args(
        ["runtime", "clean", "--keep-previous", "0", "--dry-run", "--json"]
    )
    assert cli.cmd_runtime(preview_args) == 0
    preview = json.loads(capsys.readouterr().out)
    assert str(stale_install) in preview[manager.spec.runtime_id]["removed"]
    assert current_install.is_dir()
    assert stale_install.is_dir()

    real_args = parser.parse_args(
        ["runtime", "clean", "--keep-previous", "0", "--json"]
    )
    assert cli.cmd_runtime(real_args) == 0
    cleaned = json.loads(capsys.readouterr().out)
    assert str(stale_install) in cleaned[manager.spec.runtime_id]["removed"]
    assert current_install.is_dir()
    assert not stale_install.exists()


def test_runtime_clean_registry_invokes_every_current_shared_consumer(monkeypatch):
    from core import cloudflared_runtime, ripgrep_runtime, tmux_runtime
    from vibe.model_hub_runtime import installer as model_hub_installer

    calls = []

    def clean_git(*, keep_previous, dry_run):
        calls.append(("git", keep_previous, dry_run))
        return {"ok": True, "removed": []}

    class FakeManager:
        def __init__(self, runtime_id):
            self.runtime_id = runtime_id

        def clean(self, *, keep_previous, dry_run):
            calls.append((self.runtime_id, keep_previous, dry_run))
            return {"ok": True, "removed": []}

    monkeypatch.setattr(cli, "_clean_git_runtime", clean_git)
    monkeypatch.setattr(
        model_hub_installer,
        "EngineRuntimeManager",
        lambda: FakeManager("model_hub_engine"),
    )
    monkeypatch.setattr(
        tmux_runtime,
        "get_tmux_runtime_manager",
        lambda: FakeManager("tmux"),
    )
    monkeypatch.setattr(ripgrep_runtime, "RipgrepRuntimeManager", lambda: FakeManager("ripgrep"))
    monkeypatch.setattr(cloudflared_runtime, "CloudflaredRuntimeManager", lambda: FakeManager("cloudflared"))

    results = cli._clean_managed_runtime_consumers(keep_previous=2, dry_run=True)

    assert list(results) == [
        "git",
        "model_hub_engine",
        "tmux",
        "ripgrep",
        "cloudflared",
    ]
    assert calls == [
        ("git", 2, True),
        ("model_hub_engine", 2, True),
        ("tmux", 2, True),
        ("ripgrep", 2, True),
        ("cloudflared", 2, True),
    ]


def test_runtime_clean_success_reports_every_consumer_and_exits_zero(monkeypatch, capsys):
    class FakeShowRuntimeManager:
        def clean(self, *, keep_previous=1, dry_run=False):
            return {"ok": True, "removed": ["show-old"], "archives": {"removed_count": 0}}

    def cleaner(count):
        return lambda **_kwargs: {"ok": True, "removed": [f"old-{index}" for index in range(count)]}

    monkeypatch.setattr(cli, "_show_runtime_manager_from_args", lambda _args: FakeShowRuntimeManager())
    monkeypatch.setattr(
        cli,
        "_managed_runtime_cleaners",
        lambda: (
            ("git", cleaner(1)),
            ("model_hub_engine", cleaner(3)),
            ("tmux", cleaner(4)),
        ),
    )
    args = cli.build_parser().parse_args(["runtime", "clean"])

    assert cli.cmd_runtime(args) == 0
    captured = capsys.readouterr()
    assert "Removed 1 Git Runtime cache item(s)." in captured.out
    assert "Removed 3 Model Hub Runtime cache item(s)." in captured.out
    assert "Removed 4 tmux Runtime cache item(s)." in captured.out
    assert captured.err == ""


def test_runtime_clean_previews_shared_consumer_archive_candidates(monkeypatch, capsys):
    class FakeShowRuntimeManager:
        def clean(self, *, keep_previous=1, dry_run=False):
            return {"ok": True, "removed": [], "archives": {"candidate_count": 0}}

    def clean_model_hub(**_kwargs):
        return {
            "ok": True,
            "removed": [],
            "archives": {
                "candidate_count": 2,
                "candidate_bytes": 2048,
            },
        }

    monkeypatch.setattr(cli, "_show_runtime_manager_from_args", lambda _args: FakeShowRuntimeManager())
    monkeypatch.setattr(
        cli,
        "_managed_runtime_cleaners",
        lambda: (("model_hub_engine", clean_model_hub),),
    )
    args = cli.build_parser().parse_args(["runtime", "clean", "--dry-run"])

    assert cli.cmd_runtime(args) == 0
    captured = capsys.readouterr()
    assert "Would remove 2 downloaded Model Hub Runtime archive(s) (2.0 KiB)." in captured.out
    assert captured.err == ""


def test_runtime_clean_does_not_render_shared_archive_failure_as_zero_success(monkeypatch, capsys):
    class FakeShowRuntimeManager:
        def clean(self, *, keep_previous=1, dry_run=False):
            return {"ok": True, "removed": [], "archives": {"removed_count": 0}}

    def clean_model_hub(**_kwargs):
        return {
            "ok": True,
            "removed": [],
            "archives": {
                "outcome": "skipped",
                "skipped_reason": "archive_inspection_failed",
            },
        }

    monkeypatch.setattr(cli, "_show_runtime_manager_from_args", lambda _args: FakeShowRuntimeManager())
    monkeypatch.setattr(
        cli,
        "_managed_runtime_cleaners",
        lambda: (("model_hub_engine", clean_model_hub),),
    )
    args = cli.build_parser().parse_args(["runtime", "clean"])

    assert cli.cmd_runtime(args) == 1
    captured = capsys.readouterr()
    assert "Model Hub Runtime cleanup failed (archive_inspection_failed)" in captured.err
    assert "archive_inspection_failed" in captured.err
    assert "downloaded Model Hub Runtime archive" not in captured.out


def test_doctor_parser_accepts_repair_target_and_dry_run():
    parser = cli.build_parser()
    args = parser.parse_args(["doctor", "repair", "duplicate-service-processes", "--dry-run"])

    assert args.command == "doctor"
    assert args.doctor_action == "repair"
    assert args.doctor_repair_targets == ["duplicate-service-processes"]
    assert args.dry_run is True


def test_doctor_parser_accepts_show_runtime_repair_target():
    parser = cli.build_parser()
    args = parser.parse_args(["doctor", "repair", "show-runtime", "--yes"])

    assert args.doctor_repair_targets == ["show-runtime"]


def test_doctor_parser_accepts_managed_dependency_repair_targets():
    parser = cli.build_parser()

    for target in ("askill", "avault", "git-runtime", "tmux"):
        args = parser.parse_args(["doctor", "repair", target, "--yes"])
        assert args.doctor_repair_targets == [target]
    assert args.yes is True


def test_doctor_parser_rejects_unknown_repair_targets(capsys):
    parser = cli.build_parser()

    with pytest.raises(SystemExit) as error:
        parser.parse_args(["doctor", "repair", "not-a-repair-target"])

    assert error.value.code == 2
    assert "invalid choice" in capsys.readouterr().err


def test_doctor_parser_accepts_fast_and_deep_modes():
    parser = cli.build_parser()

    default_args = parser.parse_args(["doctor"])
    fast_args = parser.parse_args(["doctor", "--fast"])
    deep_args = parser.parse_args(["doctor", "--deep"])

    assert default_args.doctor_deep is False
    assert fast_args.doctor_deep is False
    assert deep_args.doctor_deep is True


def test_cmd_doctor_passes_default_fast_mode_to_diagnostics(monkeypatch, capsys):
    parser = cli.build_parser()
    args = parser.parse_args(["doctor"])
    calls = []

    monkeypatch.setattr(
        cli,
        "_doctor",
        lambda *, deep=True: calls.append(deep)
        or {"mode": "fast", "groups": [], "summary": {"pass": 0, "warn": 0, "fail": 0}, "ok": True},
    )

    assert cli.cmd_doctor(args) == 0
    assert calls == [False]
    capsys.readouterr()


def test_cmd_doctor_passes_deep_mode_to_diagnostics(monkeypatch, capsys):
    parser = cli.build_parser()
    args = parser.parse_args(["doctor", "--deep"])
    calls = []

    monkeypatch.setattr(
        cli,
        "_doctor",
        lambda *, deep=False: calls.append(deep)
        or {"mode": "deep", "groups": [], "summary": {"pass": 0, "warn": 0, "fail": 0}, "ok": True},
    )

    assert cli.cmd_doctor(args) == 0
    assert calls == [True]
    capsys.readouterr()


def test_cmd_doctor_json_repair_emits_a_single_payload_kind(capsys):
    parser = cli.build_parser()
    # Exercise the real result producer without changing installed runtimes.
    args = parser.parse_args(["doctor", "repair", "model-hub-engine", "--dry-run", "--json"])

    assert cli.cmd_doctor(args) == 0

    payload = json.loads(capsys.readouterr().out)
    assert payload["schema_version"] == 1
    assert payload["kind"] == "doctor_repair"
    assert payload["ok"] is True
    assert payload["dry_run"] is True
    assert payload["results"][0]["target"] == "model-hub-engine"
    assert payload["results"][0]["status"] == "planned"


def test_doctor_bare_dry_run_does_not_request_repair():
    parser = cli.build_parser()
    args = parser.parse_args(["doctor", "--dry-run"])

    assert args.command == "doctor"
    assert args.doctor_action is None
    assert cli._doctor_repair_requested(args) is False


def test_cli_stop_reports_a_surviving_generation_and_drops_stopped_overlays(tmp_path, monkeypatch):
    from modules.agents.opencode import server as opencode_server

    records = tmp_path / "generations"
    records.mkdir()
    monkeypatch.setattr(opencode_server, "generation_records_dir", lambda: records)
    monkeypatch.setattr(paths, "get_logs_dir", lambda: tmp_path)
    first, second = fake_pid(1), fake_pid(2)
    for generation_id, pid, port in (("ocg_a", first, 50031), ("ocg_b", second, 50032)):
        (records / f"{generation_id}.json").write_text(
            json.dumps({"generation_id": generation_id, "pid": pid, "port": port}), encoding="utf-8"
        )
        # A Hub generation's overlay carries the gateway credential.
        (records / f"{generation_id}.overlay.json").write_text("{}", encoding="utf-8")
    ports = {first: 50031, second: 50032}
    monkeypatch.setattr(runtime, "pid_alive", lambda pid: pid in ports)
    monkeypatch.setattr(runtime, "get_process_command", lambda pid: f"opencode serve --port={ports[pid]}")
    monkeypatch.setattr(opencode_server, "terminate_pid_tree_sync", lambda pid, timeout=5: pid == first)

    assert cli._stop_opencode_server() is False
    assert sorted(path.name for path in records.iterdir()) == ["ocg_b.json", "ocg_b.overlay.json"]


def test_cli_stop_forgets_the_record_of_an_opencode_server_that_already_exited(tmp_path, monkeypatch):
    from modules.agents.opencode import server as opencode_server

    records = tmp_path / "generations"
    records.mkdir()
    monkeypatch.setattr(opencode_server, "generation_records_dir", lambda: records)
    monkeypatch.setattr(paths, "get_logs_dir", lambda: tmp_path)
    (records / "ocg_exited.json").write_text(
        json.dumps({"generation_id": "ocg_exited", "pid": 341, "port": 50041}), encoding="utf-8"
    )
    # A Hub generation's overlay carries the gateway credential.
    (records / "ocg_exited.overlay.json").write_text("{}", encoding="utf-8")
    monkeypatch.setattr(runtime, "pid_alive", lambda pid: False)
    def nothing_to_signal(pid, timeout=5):
        raise AssertionError(f"signalled pid {pid}")

    monkeypatch.setattr(opencode_server, "terminate_pid_tree_sync", nothing_to_signal)

    # Nothing was running, so the stop reports no OpenCode stop.
    assert cli._stop_opencode_server() is False
    assert list(records.iterdir()) == []


@pytest.mark.parametrize("ensured,fetched", [({"ok": True}, 1), ({"ok": False, "reason": "busy"}, 0)])
def test_prepare_has_the_new_engine_here_before_the_installer_starts_the_new_version(monkeypatch, ensured, fetched):
    """The older Avibe that still runs answers for its own engine only."""
    from vibe import api
    from vibe.model_hub_runtime.installer import EngineRuntimeManager

    calls = []

    def fetch(manager):
        calls.append(manager)
        raise OSError("disk full")  # Never a failure of the installation.

    monkeypatch.setattr(api, "ensure_model_hub_engine_installed", lambda **_kwargs: ensured)
    monkeypatch.setattr(EngineRuntimeManager, "fetch_packaged_archive", fetch)
    assert cli._ensure_model_hub_engine_during_prepare() == ensured
    assert len(calls) == fetched
