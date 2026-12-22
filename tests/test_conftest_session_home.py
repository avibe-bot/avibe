"""Contracts for pytest session-home placement, stale cleanup, and cheap teardown.

All filesystem fixtures live under ``tmp_path`` fake roots; these tests never
write to or sweep the host's real ``/tmp``.
"""

from __future__ import annotations

import json
import os
import signal
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

import psutil
import pytest

from core import control_ipc
from tests import conftest as root_conftest
from vibe import avault_agent, voicebox_settings

_BASE_NOW = 1_800_000_000.0
_OLD_AGE = root_conftest._STALE_SESSION_HOME_MIN_AGE_SECONDS + 120.0
_MARKER_START = _BASE_NOW - _OLD_AGE - 10.0


def _seed_session_home(
    root: Path,
    name: str,
    *,
    marker: dict[str, object] | str | None = None,
    dir_mtime: float | None = None,
    marker_mtime: float | None = None,
    extra_file: bool = True,
) -> Path:
    directory = root / name
    directory.mkdir(parents=True, exist_ok=True)
    if extra_file:
        (directory / "payload.txt").write_text("scratch", encoding="utf-8")
    marker_path = directory / root_conftest._SESSION_HOME_MARKER
    if isinstance(marker, dict):
        marker_path.write_text(json.dumps(marker), encoding="utf-8")
    elif isinstance(marker, str):
        marker_path.write_text(marker, encoding="utf-8")
    if marker_mtime is not None and marker_path.exists() and not marker_path.is_symlink():
        os.utime(marker_path, (marker_mtime, marker_mtime))
    if dir_mtime is not None:
        os.utime(directory, (dir_mtime, dir_mtime))
    return directory


def _valid_marker(*, pid: int, create_time: float = _MARKER_START, created_at: float = _BASE_NOW - _OLD_AGE) -> dict[str, object]:
    return {
        "schema": root_conftest._SESSION_HOME_MARKER_SCHEMA,
        "kind": root_conftest._SESSION_HOME_MARKER_KIND,
        "pid": pid,
        "create_time": create_time,
        "created_at": created_at,
    }


def test_longest_home_socket_parts_covers_all_product_home_sockets(monkeypatch) -> None:
    monkeypatch.delenv("VIBE_INTERNAL_DISPATCH_SOCKET", raising=False)
    home = Path.home().resolve()
    product_sockets = (
        (voicebox_settings.state_dir() / "control.sock").resolve().relative_to(home),
        control_ipc.default_unix_socket_path().resolve().relative_to(home),
        avault_agent.default_agent_socket_path().resolve().relative_to(home),
        Path(".avibe-device") / "control.sock",
    )
    longest = max(product_sockets, key=lambda rel: len(os.fsencode(os.sep + rel.as_posix())))
    assert longest.parts == root_conftest._LONGEST_HOME_SOCKET_PARTS
    assert len(os.fsencode(os.sep + longest.as_posix())) == 35


@pytest.mark.parametrize("platform", ["linux", "win32"])
def test_non_darwin_platforms_keep_stdlib_default_dir(platform: str, tmp_path: Path) -> None:
    assert root_conftest._select_session_home_dir(platform=platform, env={"TMPDIR": str(tmp_path)}) is None
    assert root_conftest._select_session_home_dir(platform=platform, env={}) is None


@pytest.mark.parametrize(
    "ci_env",
    [
        {"CI": "true"},
        {"CI": "1"},
        {"GITHUB_ACTIONS": "true"},
    ],
)
def test_darwin_ci_stays_on_slash_tmp(ci_env: dict[str, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    short = tmp_path / "t"
    short.mkdir()
    resolved = os.path.realpath(short)
    # Even when TMPDIR fits comfortably, CI keeps the existing /tmp behavior.
    monkeypatch.setattr(root_conftest, "_DARWIN_UNIX_SOCKET_MAX_BYTES", len(os.fsencode(resolved)) + 80)
    assert root_conftest._select_session_home_dir(platform="darwin", env={"TMPDIR": str(short), **ci_env}) == "/tmp"


def test_darwin_length_budget_uses_exact_103_byte_resolved_limit() -> None:
    # 103 - 35 (/.avibe/state/voicebox/control.sock) - 13 (/avt-xxxxxxxx) = 55 bytes max resolved TMPDIR.
    fit_55 = "/" + "a" * 54
    over_56 = "/" + "a" * 55
    # 20 CJK characters = 60 UTF-8 bytes even though len(str) is 21.
    utf8_over = "/" + "测" * 20
    stock_macos_tmpdir = "/private/var/folders/90/p3qykhm95bj70qwqlmhbxnbh0000gn/T"

    assert len(os.fsencode(fit_55)) == 55
    assert len(os.fsencode(over_56)) == 56
    assert len(os.fsencode(stock_macos_tmpdir)) == 56
    assert root_conftest._darwin_root_fits_unix_socket(fit_55) is True
    assert root_conftest._darwin_root_fits_unix_socket(over_56) is False
    assert root_conftest._darwin_root_fits_unix_socket(utf8_over) is False
    assert root_conftest._darwin_root_fits_unix_socket(stock_macos_tmpdir) is False


def test_darwin_tmpdir_selection_uses_resolved_length_and_falls_back_when_unsafe(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    short_dir = tmp_path / "a"
    short_dir.mkdir()
    long_dir = tmp_path / "a-longer-target"
    long_dir.mkdir()
    resolved_short = os.path.realpath(short_dir)
    # Calibrate the budget so resolved_short fits with 0 bytes to spare, and any longer target overflows.
    exact_limit = (
        len(os.fsencode(resolved_short))
        + 1
        + len(root_conftest._SESSION_HOME_PREFIX)
        + root_conftest._MKDTEMP_RANDOM_LEN
        + len(os.fsencode(os.sep + os.path.join(*root_conftest._LONGEST_HOME_SOCKET_PARTS)))
    )
    monkeypatch.setattr(root_conftest, "_DARWIN_UNIX_SOCKET_MAX_BYTES", exact_limit)

    assert root_conftest._select_session_home_dir(platform="darwin", env={"TMPDIR": str(short_dir)}) == resolved_short
    # CI="0" / "false" does not suppress local TMPDIR selection.
    assert (
        root_conftest._select_session_home_dir(
            platform="darwin",
            env={"TMPDIR": str(short_dir), "CI": "0", "GITHUB_ACTIONS": "false"},
        )
        == resolved_short
    )
    assert root_conftest._select_session_home_dir(platform="darwin", env={"TMPDIR": str(long_dir)}) == "/tmp"

    if hasattr(os, "symlink"):
        # A short symlink pointing to a too-long real directory must be rejected by resolved length.
        short_link_to_long = tmp_path / "l"
        short_link_to_long.symlink_to(long_dir, target_is_directory=True)
        assert (
            root_conftest._select_session_home_dir(platform="darwin", env={"TMPDIR": str(short_link_to_long)})
            == "/tmp"
        )
        # A long symlink pointing to a short real directory resolves to the short target and is accepted.
        long_link_to_short = tmp_path / "very-long-symlink-name-pointing-to-short-dir"
        long_link_to_short.symlink_to(short_dir, target_is_directory=True)
        assert (
            root_conftest._select_session_home_dir(platform="darwin", env={"TMPDIR": str(long_link_to_short)})
            == resolved_short
        )

    # Missing, empty, nonexistent, or non-directory TMPDIR falls back to /tmp.
    assert root_conftest._select_session_home_dir(platform="darwin", env={}) == "/tmp"
    assert root_conftest._select_session_home_dir(platform="darwin", env={"TMPDIR": ""}) == "/tmp"
    assert root_conftest._select_session_home_dir(platform="darwin", env={"TMPDIR": str(tmp_path / "missing")}) == "/tmp"
    regular_file = tmp_path / "f"
    regular_file.write_text("x", encoding="utf-8")
    assert root_conftest._select_session_home_dir(platform="darwin", env={"TMPDIR": str(regular_file)}) == "/tmp"


def test_create_session_home_writes_marker_and_falls_back_on_oversized_created_path(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    chosen_root = tmp_path / "chosen"
    fallback_root = tmp_path / "fallback"
    chosen_root.mkdir()
    fallback_root.mkdir()

    monkeypatch.setattr(root_conftest, "_select_session_home_dir", lambda **_kw: str(chosen_root))
    real_mkdtemp = tempfile.mkdtemp
    created_calls: list[str | None] = []

    def fake_mkdtemp(*, prefix: str = "", dir: str | None = None) -> str:
        created_calls.append(dir)
        actual_dir = str(fallback_root) if dir == "/tmp" else dir
        if dir == str(chosen_root):
            return real_mkdtemp(prefix=prefix + "extra-long-suffix-", dir=actual_dir)
        return real_mkdtemp(prefix=prefix, dir=actual_dir)

    monkeypatch.setattr(root_conftest.tempfile, "mkdtemp", fake_mkdtemp)
    # Allow chosen_root's normal name length, but reject the oversized created directory so fallback triggers.
    monkeypatch.setattr(
        root_conftest,
        "_DARWIN_UNIX_SOCKET_MAX_BYTES",
        len(os.fsencode(os.path.realpath(chosen_root))) + 13 + 35,
    )

    home = root_conftest._create_session_home(
        platform="darwin",
        env={"TMPDIR": str(chosen_root)},
        pid=424242,
        create_time=123456.5,
        now=200000.0,
    )
    assert created_calls == [str(chosen_root), "/tmp"]
    assert home.parent == fallback_root.resolve()
    assert list(chosen_root.iterdir()) == []
    marker = json.loads((home / root_conftest._SESSION_HOME_MARKER).read_text(encoding="utf-8"))
    assert marker == {
        "schema": root_conftest._SESSION_HOME_MARKER_SCHEMA,
        "kind": root_conftest._SESSION_HOME_MARKER_KIND,
        "pid": 424242,
        "create_time": 123456.5,
        "created_at": 200000.0,
    }


@pytest.mark.skipif(os.name == "nt" or not hasattr(os, "getuid"), reason="POSIX UID ownership and dir_fd checks")
def test_sweep_stale_session_homes_removes_only_verified_dead_and_reused_homes(tmp_path: Path) -> None:
    fake_root = tmp_path / "fake-tmp"
    fake_root.mkdir()
    old_ts = _BASE_NOW - _OLD_AGE
    fresh_ts = _BASE_NOW - (root_conftest._STALE_SESSION_HOME_MIN_AGE_SECONDS - 60.0)

    # Should be removed:
    dead_home = _seed_session_home(
        fake_root,
        "avt-dead0001",
        marker=_valid_marker(pid=10001),
        dir_mtime=old_ts,
        marker_mtime=old_ts,
    )
    reused_exact_5m = _seed_session_home(
        fake_root,
        "avt-reused01",
        marker=_valid_marker(pid=10002),
        dir_mtime=old_ts,
        marker_mtime=old_ts,
    )
    reused_much_later = _seed_session_home(
        fake_root,
        "avt-reused02",
        marker=_valid_marker(pid=10003),
        dir_mtime=old_ts,
        marker_mtime=old_ts,
    )

    # Should stay:
    live_home = _seed_session_home(
        fake_root,
        "avt-live0001",
        marker=_valid_marker(pid=20001),
        dir_mtime=old_ts,
        marker_mtime=old_ts,
    )
    within_5m_home = _seed_session_home(
        fake_root,
        "avt-drift001",
        marker=_valid_marker(pid=20002),
        dir_mtime=old_ts,
        marker_mtime=old_ts,
    )
    earlier_start_home = _seed_session_home(
        fake_root,
        "avt-early001",
        marker=_valid_marker(pid=20003),
        dir_mtime=old_ts,
        marker_mtime=old_ts,
    )
    unreadable_start_home = _seed_session_home(
        fake_root,
        "avt-unrd0001",
        marker=_valid_marker(pid=20004),
        dir_mtime=old_ts,
        marker_mtime=old_ts,
    )
    probe_error_home = _seed_session_home(
        fake_root,
        "avt-perr0001",
        marker=_valid_marker(pid=20005),
        dir_mtime=old_ts,
        marker_mtime=old_ts,
    )
    self_pid_home = _seed_session_home(
        fake_root,
        "avt-self0001",
        marker=_valid_marker(pid=99999),
        dir_mtime=old_ts,
        marker_mtime=old_ts,
    )
    foreign_name_dir = _seed_session_home(
        fake_root,
        "other-dead01",
        marker=_valid_marker(pid=10001),
        dir_mtime=old_ts,
        marker_mtime=old_ts,
    )
    no_marker_home = _seed_session_home(
        fake_root,
        "avt-nomarker",
        marker=None,
        dir_mtime=old_ts,
    )
    bad_json_home = _seed_session_home(
        fake_root,
        "avt-badjson1",
        marker="{not-json",
        dir_mtime=old_ts,
        marker_mtime=old_ts,
    )
    wrong_kind_home = _seed_session_home(
        fake_root,
        "avt-badkind1",
        marker={**_valid_marker(pid=10001), "kind": "something-else"},
        dir_mtime=old_ts,
        marker_mtime=old_ts,
    )
    fresh_home = _seed_session_home(
        fake_root,
        "avt-fresh001",
        marker=_valid_marker(pid=10001, created_at=fresh_ts),
        dir_mtime=fresh_ts,
        marker_mtime=fresh_ts,
    )
    fresh_dir_mtime_home = _seed_session_home(
        fake_root,
        "avt-fresh002",
        marker=_valid_marker(pid=10001, created_at=old_ts),
        dir_mtime=fresh_ts,
        marker_mtime=old_ts,
    )
    fresh_marker_created_at = _seed_session_home(
        fake_root,
        "avt-fresh003",
        marker=_valid_marker(pid=10001, created_at=fresh_ts),
        dir_mtime=old_ts,
        marker_mtime=old_ts,
    )

    # Symlink entry pointing to an external dead-marked directory must leave both symlink and target alone.
    symlink_target = tmp_path / "external-target"
    _seed_session_home(
        tmp_path,
        "external-target",
        marker=_valid_marker(pid=10001),
        dir_mtime=old_ts,
        marker_mtime=old_ts,
    )
    symlink_entry = fake_root / "avt-symlink1"
    symlink_entry.symlink_to(symlink_target, target_is_directory=True)

    # Directory whose marker itself is a symlink must stay.
    symlink_marker_home = _seed_session_home(fake_root, "avt-symmark1", marker=None)
    external_marker = tmp_path / "external-marker.json"
    external_marker.write_text(json.dumps(_valid_marker(pid=10001)), encoding="utf-8")
    os.utime(external_marker, (old_ts, old_ts))
    (symlink_marker_home / root_conftest._SESSION_HOME_MARKER).symlink_to(external_marker)
    os.utime(symlink_marker_home, (old_ts, old_ts))

    def fake_probe(pid: int) -> tuple[str, float | None]:
        if pid == 10001:
            return ("gone", None)
        if pid == 10002:
            return ("live", _MARKER_START + 300.0)
        if pid == 10003:
            return ("live", _MARKER_START + 900.0)
        if pid == 20001:
            return ("live", _MARKER_START)
        if pid == 20002:
            return ("live", _MARKER_START + 299.0)
        if pid == 20003:
            return ("live", _MARKER_START - 600.0)
        if pid == 20004:
            return ("unclear", None)
        if pid == 20005:
            raise RuntimeError("boom")
        return ("gone", None)

    removed = root_conftest._sweep_stale_session_homes(
        [fake_root],
        current_home=None,
        current_pid=99999,
        now=_BASE_NOW,
        max_removals=10,
        process_probe=fake_probe,
    )

    assert set(removed) == {dead_home, reused_exact_5m, reused_much_later}
    assert not dead_home.exists()
    assert not reused_exact_5m.exists()
    assert not reused_much_later.exists()

    for preserved in (
        live_home,
        within_5m_home,
        earlier_start_home,
        unreadable_start_home,
        probe_error_home,
        self_pid_home,
        foreign_name_dir,
        no_marker_home,
        bad_json_home,
        wrong_kind_home,
        fresh_home,
        fresh_dir_mtime_home,
        fresh_marker_created_at,
        symlink_target,
        symlink_marker_home,
    ):
        assert preserved.exists(), f"{preserved.name} should have been preserved"
    assert symlink_entry.is_symlink()


@pytest.mark.skipif(os.name == "nt" or not hasattr(os, "getuid"), reason="POSIX UID ownership check")
def test_sweep_leaves_foreign_uid_and_current_home_untouched(tmp_path: Path) -> None:
    fake_root = tmp_path / "fake-tmp"
    fake_root.mkdir()
    old_ts = _BASE_NOW - _OLD_AGE
    home = _seed_session_home(
        fake_root,
        "avt-dead0001",
        marker=_valid_marker(pid=10001),
        dir_mtime=old_ts,
        marker_mtime=old_ts,
    )

    # Different user UID -> stays.
    removed = root_conftest._sweep_stale_session_homes(
        [fake_root],
        current_pid=99999,
        current_uid=os.getuid() + 1,
        now=_BASE_NOW,
        process_probe=lambda _pid: ("gone", None),
    )
    assert removed == []
    assert home.exists()

    # Current session home -> stays even if marker says another dead pid.
    removed = root_conftest._sweep_stale_session_homes(
        [fake_root],
        current_home=home,
        current_pid=99999,
        now=_BASE_NOW,
        process_probe=lambda _pid: ("gone", None),
    )
    assert removed == []
    assert home.exists()


@pytest.mark.skipif(os.name == "nt" or not hasattr(os, "getuid"), reason="POSIX sweep cap and error handling")
def test_sweep_respects_removal_cap_and_ignores_rmtree_failures(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_root = tmp_path / "fake-tmp"
    fake_root.mkdir()
    old_ts = _BASE_NOW - _OLD_AGE
    homes = [
        _seed_session_home(
            fake_root,
            f"avt-dead000{index}",
            marker=_valid_marker(pid=10010 + index),
            dir_mtime=old_ts,
            marker_mtime=old_ts,
        )
        for index in range(6)
    ]

    removed = root_conftest._sweep_stale_session_homes(
        [fake_root],
        current_pid=99999,
        now=_BASE_NOW,
        max_removals=2,
        process_probe=lambda _pid: ("gone", None),
    )
    assert len(removed) == 2
    assert sum(1 for home in homes if home.exists()) == 4

    def fail_rmtree(_path: Path) -> None:
        raise PermissionError("simulated failure")

    monkeypatch.setattr(root_conftest.shutil, "rmtree", fail_rmtree)
    # Failures never propagate out of the sweep and still respect the attempt cap.
    assert (
        root_conftest._sweep_stale_session_homes(
            [fake_root],
            current_pid=99999,
            now=_BASE_NOW,
            max_removals=2,
            process_probe=lambda _pid: ("gone", None),
        )
        == []
    )
    assert sum(1 for home in homes if home.exists()) == 4


def test_probe_process_create_time_classifies_gone_live_and_unclear(monkeypatch: pytest.MonkeyPatch) -> None:
    class _FakeProc:
        def __init__(self, *, status: str = psutil.STATUS_RUNNING, ct: float = 1000.0, exc: Exception | None = None):
            self._status = status
            self._ct = ct
            self._exc = exc

        def status(self) -> str:
            if self._exc is not None:
                raise self._exc
            return self._status

        def create_time(self) -> float:
            return self._ct

    monkeypatch.setattr(root_conftest, "_REAL_PSUTIL_PROCESS", lambda _pid: _FakeProc(exc=psutil.NoSuchProcess(1)))
    assert root_conftest._probe_process_create_time(1) == ("gone", None)

    monkeypatch.setattr(root_conftest, "_REAL_PSUTIL_PROCESS", lambda _pid: _FakeProc(exc=psutil.ZombieProcess(1)))
    assert root_conftest._probe_process_create_time(1) == ("unclear", None)

    monkeypatch.setattr(root_conftest, "_REAL_PSUTIL_PROCESS", lambda _pid: _FakeProc(status=psutil.STATUS_ZOMBIE))
    assert root_conftest._probe_process_create_time(1) == ("unclear", None)

    monkeypatch.setattr(root_conftest, "_REAL_PSUTIL_PROCESS", lambda _pid: _FakeProc(exc=psutil.AccessDenied(1)))
    assert root_conftest._probe_process_create_time(1) == ("unclear", None)

    monkeypatch.setattr(root_conftest, "_REAL_PSUTIL_PROCESS", lambda _pid: _FakeProc(ct=1234.5))
    assert root_conftest._probe_process_create_time(1) == ("live", 1234.5)


def test_xdist_worker_detection_skips_workers_only() -> None:
    assert root_conftest._is_xdist_worker(config=None, env={}) is False
    assert root_conftest._is_xdist_worker(config=None, env={"PYTEST_XDIST_WORKER": "gw0"}) is True
    assert root_conftest._is_xdist_worker(config=SimpleNamespace(workerinput={"workerid": "gw1"}), env={}) is True


def test_pytest_configure_sweeps_only_for_non_ci_main_process_and_swallows_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[tuple[Path, ...], Path | None]] = []

    def fake_sweep(roots, *, current_home=None, **_kw):
        calls.append((tuple(roots), current_home))
        raise OSError("boom")

    monkeypatch.setattr(root_conftest, "_sweep_stale_session_homes", fake_sweep)
    monkeypatch.setattr(root_conftest, "_IS_CI_STARTUP", False)
    monkeypatch.delenv("PYTEST_XDIST_WORKER", raising=False)

    main_config = SimpleNamespace(option=SimpleNamespace(basetemp=None, xmlpath="keep"))
    root_conftest.pytest_configure(main_config)
    assert len(calls) == 1
    assert calls[0][1] == root_conftest._SESSION_HOME

    # xdist worker (via config.workerinput or env) must not sweep.
    worker_config = SimpleNamespace(option=SimpleNamespace(basetemp=None, xmlpath="keep"), workerinput={"workerid": "gw0"})
    root_conftest.pytest_configure(worker_config)
    assert len(calls) == 1

    monkeypatch.setenv("PYTEST_XDIST_WORKER", "gw1")
    root_conftest.pytest_configure(main_config)
    assert len(calls) == 1

    # CI runs stay unchanged and skip the startup sweep.
    monkeypatch.delenv("PYTEST_XDIST_WORKER", raising=False)
    monkeypatch.setattr(root_conftest, "_IS_CI_STARTUP", True)
    root_conftest.pytest_configure(main_config)
    assert len(calls) == 1


def test_remove_session_home_is_idempotent_and_sigterm_stays_default(tmp_path: Path) -> None:
    home = tmp_path / "avt-cleanup"
    (home / "nested").mkdir(parents=True)
    (home / "nested" / "file.txt").write_text("x", encoding="utf-8")

    root_conftest._remove_session_home(home)
    assert not home.exists()
    # Second call (e.g. atexit after pytest_unconfigure) is a safe no-op.
    root_conftest._remove_session_home(home)

    if sys.platform != "win32":
        # No SIGTERM signal handler was added that could change how tests end.
        assert signal.getsignal(signal.SIGTERM) == signal.SIG_DFL
