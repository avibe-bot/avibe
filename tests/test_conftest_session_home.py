"""Tests for pytest session-home placement, stale cleanup, and forked-child teardown."""

from __future__ import annotations

import json
import os
import signal
import sys
from pathlib import Path

import psutil
import pytest

from core import control_ipc
from tests import session_home
from vibe import avault_agent, voicebox_settings

_NOW = 1_800_000_000.0
_OLD = _NOW - session_home.MIN_AGE_SECONDS - 120.0
_FRESH = _NOW - session_home.MIN_AGE_SECONDS + 60.0
_START = _OLD - 10.0


def _seed(root: Path, name: str, *, marker: dict | str | None, mtime: float = _OLD) -> Path:
    directory = root / name
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "data.txt").write_text("x", encoding="utf-8")
    if marker is not None:
        marker_path = directory / session_home.MARKER
        marker_path.write_text(json.dumps(marker) if isinstance(marker, dict) else marker, encoding="utf-8")
        os.utime(marker_path, (mtime, mtime))
    os.utime(directory, (mtime, mtime))
    return directory


def test_longest_home_socket_covers_product_sockets(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("VIBE_INTERNAL_DISPATCH_SOCKET", raising=False)
    home = Path.home().resolve()
    sockets = (
        (voicebox_settings.state_dir() / "control.sock").resolve().relative_to(home),
        control_ipc.default_unix_socket_path().resolve().relative_to(home),
        avault_agent.default_agent_socket_path().resolve().relative_to(home),
        Path(".avibe-device") / "control.sock",
    )
    longest = max(sockets, key=lambda rel: len(os.fsencode(os.sep + rel.as_posix())))
    assert longest.parts == session_home.LONGEST_HOME_SOCKET_PARTS
    assert len(os.fsencode(os.sep + longest.as_posix())) == 35


def test_select_dir_length_platform_ci_and_symlinks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert session_home.darwin_root_fits("/" + "a" * 54) is True
    assert session_home.darwin_root_fits("/" + "a" * 55) is False
    assert session_home.darwin_root_fits("/" + "测" * 20) is False

    short, long_dir = tmp_path / "a", tmp_path / "longer-target"
    short.mkdir()
    long_dir.mkdir()
    resolved_short = os.path.realpath(short)
    exact_limit = len(os.fsencode(resolved_short)) + 1 + len(session_home.PREFIX) + session_home.MKDTEMP_RANDOM_LEN + 35
    monkeypatch.setattr(session_home, "DARWIN_SOCKET_MAX_BYTES", exact_limit)
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)

    for platform in ("linux", "win32"):
        monkeypatch.setattr(sys, "platform", platform)
        monkeypatch.setenv("TMPDIR", str(short))
        assert session_home.select_dir() is None

    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setenv("TMPDIR", str(short))
    assert session_home.select_dir() == resolved_short
    monkeypatch.setenv("CI", "true")
    assert session_home.select_dir() == "/tmp"
    monkeypatch.delenv("CI")
    monkeypatch.setenv("TMPDIR", str(long_dir))
    assert session_home.select_dir() == "/tmp"
    monkeypatch.delenv("TMPDIR")
    assert session_home.select_dir() == "/tmp"

    if hasattr(os, "symlink"):
        short_link = tmp_path / "l"
        short_link.symlink_to(long_dir, target_is_directory=True)
        monkeypatch.setenv("TMPDIR", str(short_link))
        assert session_home.select_dir() == "/tmp"
        long_link = tmp_path / "long-symlink-to-short-dir"
        long_link.symlink_to(short, target_is_directory=True)
        monkeypatch.setenv("TMPDIR", str(long_link))
        assert session_home.select_dir() == resolved_short


@pytest.mark.skipif(os.name == "nt" or not hasattr(os, "getuid"), reason="POSIX sweep")
def test_sweep_dead_and_reused_go_while_live_fresh_unmarked_symlink_foreign_stay(tmp_path: Path) -> None:
    root = tmp_path / "fake-tmp"
    root.mkdir()
    dead = _seed(root, "avt-dead0001", marker={"pid": 10001, "create_time": _START})
    reused = _seed(root, "avt-reused01", marker={"pid": 10002, "create_time": _START})

    kept = [
        _seed(root, "avt-live0001", marker={"pid": 20001, "create_time": _START}),
        _seed(root, "avt-drift001", marker={"pid": 20002, "create_time": _START}),
        _seed(root, "avt-early001", marker={"pid": 20003, "create_time": _START}),
        _seed(root, "avt-unrd0001", marker={"pid": 20004, "create_time": _START}),
        _seed(root, "avt-fresh001", marker={"pid": 10001, "create_time": _START}, mtime=_FRESH),
        _seed(root, "avt-nomarker", marker=None),
        _seed(root, "avt-badjson1", marker="{bad"),
        _seed(root, "other-dir001", marker={"pid": 10001, "create_time": _START}),
    ]
    own = _seed(root, "avt-current1", marker={"pid": 10001, "create_time": _START})
    target = _seed(tmp_path, "symlink-target", marker={"pid": 10001, "create_time": _START})
    symlink = root / "avt-symlink1"
    symlink.symlink_to(target, target_is_directory=True)
    kept.extend((own, target))

    def lookup(pid: int) -> float | None:
        if pid == 10001:
            raise psutil.NoSuchProcess(pid)
        if pid == 10002:
            return _START + 300.0
        if pid in (20001, 20002, 20003):
            return _START + {20001: 0.0, 20002: 299.0, 20003: -600.0}[pid]
        raise psutil.AccessDenied(pid)

    removed = session_home.sweep([root], current_home=own, now=_NOW, process_create_time=lookup)
    assert set(removed) == {dead, reused}
    assert not dead.exists() and not reused.exists()
    assert all(path.exists() for path in kept) and symlink.is_symlink()


@pytest.mark.skipif(os.name == "nt" or not hasattr(os, "getuid"), reason="POSIX sweep")
def test_sweep_leaves_foreign_uid_and_caps_removals(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "fake-tmp"
    root.mkdir()
    homes = [_seed(root, f"avt-dead000{i}", marker={"pid": 10100 + i, "create_time": _START}) for i in range(7)]
    real_uid = os.getuid()
    monkeypatch.setattr(os, "getuid", lambda: real_uid + 1)
    assert session_home.sweep([root], now=_NOW, process_create_time=lambda _pid: None) == []
    assert all(home.exists() for home in homes)

    monkeypatch.setattr(os, "getuid", lambda: real_uid)
    assert len(session_home.sweep([root], now=_NOW, process_create_time=lambda _pid: None)) == session_home.MAX_REMOVALS
    assert sum(home.exists() for home in homes) == 2


def test_remove_runs_only_in_creator_process_and_sigterm_stays_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home, owner_pid = tmp_path / "avt-owned", os.getpid()
    home.mkdir()
    monkeypatch.setattr(os, "getpid", lambda: owner_pid + 1)
    session_home.remove(home, owner_pid)
    assert home.exists()
    monkeypatch.setattr(os, "getpid", lambda: owner_pid)
    session_home.remove(home, owner_pid)
    assert not home.exists()
    if sys.platform != "win32":
        assert signal.getsignal(signal.SIGTERM) == signal.SIG_DFL
