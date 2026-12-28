"""Config consumers must not obstruct publication while holding an old snapshot.

The existing load/save race test does not force the OS handles to overlap.
These handshakes pin that interleaving, through real consumers and OS calls;
the ordinary-reader/legacy-replace controls expose either half of the Windows
protocol regression. All state and children belong to the test home.
"""

from __future__ import annotations

import io
import json
import multiprocessing
import os
import stat
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

import pytest

from config import paths, v2_config
from config.atomic_io import read_snapshot, write_atomic
from config.v2_config import V2Config, update_config_fields


_OLD_RUNTIME_PID = 4_194_305
_NEW_RUNTIME_PID = 4_194_307


def _consume(path: Path, consumer: str):
    if consumer == "config":
        config = V2Config.load(path)
        return config.language, config.runtime.log_level, config.update.prereleases
    if consumer == "prerelease":
        from vibe.upgrade import prerelease_updates_enabled

        return prerelease_updates_enabled()
    if consumer == "service_pid_recorded":
        from vibe import runtime

        return runtime.service_pid_recorded(_OLD_RUNTIME_PID)
    if consumer == "read_pid_file":
        from vibe import runtime

        return runtime._read_pid_file(path)
    if consumer == "restart_pid":
        from vibe import restart_supervisor

        return restart_supervisor._read_recorded_pid()
    if consumer == "restart_ui_pid":
        from vibe import restart_supervisor

        return restart_supervisor._read_recorded_ui_pid()
    if consumer == "ui_pid_live":
        from vibe import ui_server

        return ui_server._runtime_pid_file_points_to_live_process(path)
    if consumer == "cli_ui_pid_live":
        from vibe import cli

        return cli._pid_file_points_to_live_process(path)
    if consumer == "install_generations":
        from vibe import install_generations

        return sorted(str(item) for item in install_generations._runtime_paths())
    if consumer == "runtime_json":
        from vibe import runtime

        return runtime.read_json(path)
    if consumer == "ordinary":
        return path.read_bytes()
    if consumer == "snapshot":
        return read_snapshot(path)
    raise AssertionError(consumer)


def _held_consumer(path_text: str, consumer: str, ready, release, result) -> None:
    path = Path(path_text)
    os.environ["AVIBE_HOME"] = str(path.parent.parent)
    identity = path.stat()
    original_open = io.open
    paused = False

    def pause_after_open(*args, **kwargs):
        nonlocal paused
        handle = original_open(*args, **kwargs)
        actual = os.fstat(handle.fileno())
        if not paused and (actual.st_dev, actual.st_ino) == (identity.st_dev, identity.st_ino) and handle.readable():
            # Intercept only scheduling, AFTER the real consumer selected and
            # acquired its real OS handle. This also catches the pre-fix
            # Path.read_bytes/read_text, so the regression fails on old code.
            paused = True
            ready.put("open")
            if not release.wait(30):
                handle.close()
                raise TimeoutError("publication did not release its reader")
        return handle

    try:
        with patch("io.open", pause_after_open):
            result.put(("ok", _consume(path, consumer)))
    except BaseException as exc:
        result.put(("error", repr(exc)))
        raise


@contextmanager
def _holding(path: Path, consumer: str):
    context = multiprocessing.get_context("spawn")
    ready, result = context.Queue(), context.Queue()
    release = context.Event()
    child = context.Process(
        target=_held_consumer, args=(str(path), consumer, ready, release, result),
    )
    observed = []
    child.start()
    try:
        assert ready.get(timeout=30) == "open"
        yield observed
    finally:
        release.set()
        try:
            # Drain before join: a child's queue feeder can otherwise wait for
            # the parent when the snapshot exceeds the OS pipe buffer.
            observed.append(result.get(timeout=30))
        finally:
            child.join(timeout=30)
            if child.is_alive():
                child.terminate()
                child.join(timeout=10)
            ready.close()
            result.close()
        assert child.exitcode == 0, f"reader failed: {child.exitcode}"


@pytest.fixture(params=["plain", "config-\U0001f30f"])
def config_path(request, tmp_path, monkeypatch):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path / request.param))
    config = V2Config.default()
    config.language = "en"
    config.runtime.log_level = "INFO"
    config.update.prereleases = False
    config.save()
    return paths.get_config_path()


@pytest.mark.parametrize("consumer", ["config", "prerelease"])
@pytest.mark.parametrize("publication", ["transaction", "migration"])
def test_config_publication_keeps_held_consumers_on_the_old_snapshot(config_path, consumer, publication):
    """A config load and a raw consumer both allow save AND migration publication."""
    before = config_path.read_bytes()

    def change(config):
        config.language = "zh"
        config.runtime.log_level = "DEBUG"
        config.update.prereleases = True

    with _holding(config_path, consumer) as result:
        if publication == "transaction":
            update_config_fields(change)
        else:
            payload = json.loads(before)
            payload["language"] = "zh"
            payload["runtime"]["log_level"] = "DEBUG"
            payload["update"]["prereleases"] = True
            backup, warning = v2_config._persist_migrated_config_payload(
                config_path, before.decode("utf-8"), payload,
            )
            assert warning is None
            assert backup.read_bytes() == before
            committed = config_path.read_bytes()
            # A stale migration still refuses to overwrite the new snapshot.
            backup, warning = v2_config._persist_migrated_config_payload(
                config_path, before.decode("utf-8"), json.loads(before),
            )
            assert backup is None and "file changed" in warning
            assert config_path.read_bytes() == committed
        assert _consume(config_path, "config") == ("zh", "DEBUG", True)
        assert _consume(config_path, "prerelease") is True
        assert not list(config_path.parent.glob("*.tmp"))
    assert result == [("ok", ("en", "INFO", False) if consumer == "config" else False)]


@pytest.mark.parametrize(
    ("consumer", "publication"),
    [("ordinary", "atomic"), ("snapshot", "legacy")],
)
def test_windows_requires_both_cooperating_reader_and_publisher(config_path, consumer, publication):
    """The old reader OR old rename still denies publication on native Windows."""
    before = config_path.read_bytes()
    source = config_path.with_name("next.json")
    source.write_bytes(b'{"new": true}')

    def publish():
        if publication == "atomic":
            write_atomic(config_path, b'{"new": true}')
        else:
            os.replace(source, config_path)

    with _holding(config_path, consumer) as result:
        if os.name == "nt":
            with pytest.raises(PermissionError) as raised:
                publish()
            assert raised.value.winerror in {5, 32}
            assert config_path.read_bytes() == before
        else:
            publish()
            assert config_path.read_bytes() == b'{"new": true}'
        assert not list(config_path.parent.glob(".config.json.*.tmp"))
    assert result == [("ok", before)]
    # The controlled blocking handle was the only obstruction.
    write_atomic(config_path, b'{"after_close": true}')
    assert config_path.read_bytes() == b'{"after_close": true}'


@pytest.mark.skipif(os.name != "nt", reason="Windows read-only replacement policy")
def test_read_only_config_still_refuses_publication_and_preserves_files(config_path):
    """POSIX rename flags must not become IGNORE_READONLY or an unlink fallback."""
    before = config_path.read_bytes()
    config_path.chmod(stat.S_IREAD)
    try:
        with pytest.raises(PermissionError) as raised:
            update_config_fields(lambda config: setattr(config, "language", "zh"))
        assert raised.value.winerror == 5
        assert config_path.read_bytes() == before
        assert not config_path.stat().st_mode & stat.S_IWRITE
        assert not list(config_path.parent.glob(".config.json.*.tmp"))
    finally:
        config_path.chmod(stat.S_IREAD | stat.S_IWRITE)


@pytest.mark.parametrize('publication', ['in_place', 'atomic'])
def test_hot_config_revision_observes_equal_size_equal_mtime_edit(config_path, publication):
    """Real OS file identity, including native Windows ChangeTime (not CRT birth time)."""
    before = config_path.stat()
    old = V2Config.read_network()
    with patch.object(v2_config, 'open_snapshot', wraps=v2_config.open_snapshot) as opens, patch.object(
        V2Config, '_recover_payload', wraps=V2Config._recover_payload,
    ) as parses:
        for _ in range(3):
            assert V2Config.read_network() is old
        assert opens.call_count == (3 if os.name == 'nt' else 0)
        assert parses.call_count == 0
    raw = config_path.read_bytes()
    replacement = raw.replace(b'"setup_port": 5123', b'"setup_port": 7654')
    assert raw != replacement and len(raw) == len(replacement)
    target = config_path if publication == 'in_place' else config_path.with_suffix('.next')
    target.write_bytes(replacement)
    os.utime(target, ns=(before.st_atime_ns, before.st_mtime_ns))
    if publication == 'atomic':
        target.replace(config_path)
    after = config_path.stat()
    assert (after.st_mtime_ns, after.st_size) == (before.st_mtime_ns, before.st_size)
    assert (after.st_ino == before.st_ino) is (publication == 'in_place')
    assert V2Config.read_network().ui.setup_port == 7654
    update_config_fields(lambda cfg: setattr(cfg, 'language', 'zh'))
    assert V2Config.load().ui.setup_port == 7654


def test_snapshot_text_retains_newlines_and_bytes_contract(tmp_path):
    """Migration comparisons used read_text; loads used exact decoded bytes."""
    path = tmp_path / "config.json"
    path.write_bytes(b'{\r\n"language": "en"\r}\n')
    assert read_snapshot(path) == b'{\r\n"language": "en"\r}\n'
    assert read_snapshot(path, encoding="utf-8") == '{\n"language": "en"\n}\n'


def test_consent_rejection_after_fsync_keeps_external_snapshot(config_path, monkeypatch):
    """The native publisher must retain the existing flushed-mode/consent boundary."""
    from config import atomic_io

    flushed = []
    fsync = os.fsync

    def record_sync(descriptor):
        info = os.fstat(descriptor)
        flushed.append((info.st_dev, info.st_ino))
        fsync(descriptor)

    def reject():
        [temporary] = config_path.parent.glob(".config.json.*.tmp")
        info = temporary.stat()
        assert (info.st_dev, info.st_ino) in flushed
        assert info.st_mode & stat.S_IWRITE
        assert temporary.read_bytes() == b"proposed"
        write_atomic(config_path, "external")
        raise RuntimeError("consent changed")

    monkeypatch.setattr(atomic_io.os, "fsync", record_sync)
    with pytest.raises(RuntimeError, match="consent changed"):
        write_atomic(config_path, "proposed", before_replace=reject)
    assert config_path.read_bytes() == b"external"
    assert not list(config_path.parent.glob(".config.json.*.tmp"))


@pytest.mark.parametrize(
    ("consumer", "role", "expected_old"),
    [
        ("service_pid_recorded", "service", False),
        ("read_pid_file", "service", _OLD_RUNTIME_PID),
        ("restart_pid", "service", _OLD_RUNTIME_PID),
        ("restart_ui_pid", "ui", _OLD_RUNTIME_PID),
        ("ui_pid_live", "ui", False),
        ("cli_ui_pid_live", "ui", False),
        ("install_generations", "service", []),
    ],
)
def test_runtime_pid_publication_allows_held_readers(tmp_path, monkeypatch, consumer, role, expected_old):
    """Runtime PID readers must not obstruct _write_runtime_pid replacement on Windows."""
    from vibe import runtime

    monkeypatch.setenv("AVIBE_HOME", str(tmp_path / "home"))
    pid_path = paths.get_runtime_pid_path() if role == "service" else paths.get_runtime_ui_pid_path()
    runtime._write_runtime_pid(pid_path, _OLD_RUNTIME_PID)

    with _holding(pid_path, consumer) as result:
        runtime._write_runtime_pid(pid_path, _NEW_RUNTIME_PID)
        assert runtime._read_pid_file(pid_path) == _NEW_RUNTIME_PID
        assert not pid_path.with_suffix(".pid.next").exists()
    assert result == [("ok", expected_old)]


def test_runtime_json_publication_allows_held_reader(tmp_path, monkeypatch):
    """runtime.read_json must not obstruct runtime.write_json replacement on Windows."""
    from vibe import runtime

    monkeypatch.setenv("AVIBE_HOME", str(tmp_path / "home"))
    status_path = paths.get_runtime_status_path()
    initial = {"state": "starting", "service_pid": _OLD_RUNTIME_PID}
    updated = {"state": "running", "service_pid": _NEW_RUNTIME_PID}
    runtime.write_json(status_path, initial)

    with _holding(status_path, "runtime_json") as result:
        runtime.write_json(status_path, updated)
        assert runtime.read_json(status_path) == updated
    assert result == [("ok", initial)]


def _call_lifecycle_items_isolated(cli, runtime):
    with patch.object(runtime, "resolve_service_owner_pid", return_value=None), patch.object(
        runtime, "service_lock_holder_pid", return_value=None,
    ):
        return cli._service_lifecycle_items(detect_extra_processes=False)


def test_cooperating_runtime_pid_and_json_readers_use_open_snapshot(tmp_path, monkeypatch):
    """Every cooperating PID/JSON reader opens through config.atomic_io.open_snapshot."""
    from config import atomic_io
    from vibe import cli, install_generations, restart_supervisor, runtime, ui_server

    monkeypatch.setenv("AVIBE_HOME", str(tmp_path / "home"))
    monkeypatch.delenv("AVIBE_DESKTOP_RUNTIME_ID", raising=False)
    pid_path = paths.get_runtime_pid_path()
    ui_pid_path = paths.get_runtime_ui_pid_path()
    status_path = paths.get_runtime_status_path()
    restart_path = runtime.get_restart_status_path()
    pending_path = paths.get_runtime_dir() / "pending_restart.json"
    installer_marker = tmp_path / "gen" / install_generations.INSTALLER_PID

    runtime._write_runtime_pid(pid_path, _OLD_RUNTIME_PID)
    runtime._write_runtime_pid(ui_pid_path, _OLD_RUNTIME_PID)
    runtime.write_json(status_path, {"state": "running", "service_pid": _OLD_RUNTIME_PID})
    runtime.write_json(restart_path, {"state": "succeeded", "job_id": "job-1"})
    runtime.write_json(pending_path, {"restart_job_id": "job-2"})
    write_atomic(installer_marker, str(_OLD_RUNTIME_PID))

    opened: list[Path] = []
    real_open = atomic_io.open_snapshot

    def record_open(path: Path):
        opened.append(Path(path))
        return real_open(path)

    with patch.object(atomic_io, "open_snapshot", side_effect=record_open), patch.object(
        runtime, "open_snapshot", side_effect=record_open,
    ):
        cases = [
            ("service_pid_recorded", lambda: runtime.service_pid_recorded(_OLD_RUNTIME_PID), {pid_path}),
            ("_read_pid_file", lambda: runtime._read_pid_file(pid_path), {pid_path}),
            (
                "_RuntimePidRecord.read",
                lambda: runtime._RuntimePidRecord.read(pid_path),
                {pid_path, pid_path.with_suffix(".pid.json")},
            ),
            ("read_json", lambda: runtime.read_json(status_path), {status_path}),
            ("restart_supervisor._read_recorded_pid", restart_supervisor._read_recorded_pid, {pid_path}),
            ("restart_supervisor._read_recorded_ui_pid", restart_supervisor._read_recorded_ui_pid, {ui_pid_path}),
            (
                "ui_server._runtime_pid_file_points_to_live_process",
                lambda: ui_server._runtime_pid_file_points_to_live_process(ui_pid_path),
                {ui_pid_path},
            ),
            (
                "cli._service_lifecycle_items",
                lambda: _call_lifecycle_items_isolated(cli, runtime),
                {pid_path, status_path},
            ),
            (
                "cli._pid_file_points_to_live_process",
                lambda: cli._pid_file_points_to_live_process(ui_pid_path),
                {ui_pid_path},
            ),
            ("install_generations._runtime_paths", install_generations._runtime_paths, {pid_path, ui_pid_path, status_path}),
            ("install_generations._restart_is_unsettled", install_generations._restart_is_unsettled, {restart_path, pending_path}),
            ("install_generations._installer_is_live", lambda: install_generations._installer_is_live(installer_marker.parent), {installer_marker}),
        ]
        for label, call, expected in cases:
            opened.clear()
            call()
            assert expected.issubset(set(opened)), (label, expected, opened)

        # _resolve_service_pid's direct pid_path read when the recorded PID is alive.
        opened.clear()
        with patch.object(runtime, "pid_alive", return_value=True), patch.object(
            runtime, "_pid_mismatches_service", return_value=False,
        ), patch.object(runtime, "service_pid_recorded", return_value=True):
            assert runtime._resolve_service_pid(
                wait_for_ready=False,
                initial_ready_timeout=0,
                launcher=None,
                start_info=None,
            ) == _OLD_RUNTIME_PID
        assert pid_path in opened


@pytest.mark.skipif(os.name != "nt", reason="Native Windows sharing-violation retry behavior")
@pytest.mark.parametrize("held_target", ["destination", "source"])
def test_hot_config_revision_windows_replace_retries_transient_lock(tmp_path: Path, held_target: str) -> None:
    """Off an event loop, windows_files.replace waits out a brief scanner-like handle without share-delete."""
    import threading
    import time

    from core.agent_core.tools import windows_files

    dst = tmp_path / "config.json"
    src = tmp_path / "config.json.tmp"
    dst.write_text('{"version": "old"}\n', encoding="utf-8")
    src.write_text('{"version": "new"}\n', encoding="utf-8")

    held_path = dst if held_target == "destination" else src
    opened = threading.Event()

    def hold_briefly() -> None:
        with open(held_path, "rb"):
            opened.set()
            time.sleep(0.2)

    holder = threading.Thread(target=hold_briefly, daemon=True)
    holder.start()
    assert opened.wait(timeout=5)
    windows_files.replace(str(src), str(dst))
    holder.join(timeout=5)
    assert dst.read_text(encoding="utf-8") == '{"version": "new"}\n'
    assert not src.exists()


@pytest.mark.skipif(os.name != "nt", reason="Native Windows sharing-violation retry behavior")
def test_hot_config_revision_windows_replace_exhaustion_and_on_loop_no_pause(tmp_path: Path) -> None:
    """Never-released handle fails after ~1s off-loop, and immediately with zero pause on an event loop."""
    import asyncio
    import time

    from core.agent_core.tools import windows_files

    dst = tmp_path / "config.json"
    src = tmp_path / "config.json.tmp"
    old_payload = '{"version": "old-whole"}\n'
    new_payload = '{"version": "new-whole"}\n'
    dst.write_text(old_payload, encoding="utf-8")
    src.write_text(new_payload, encoding="utf-8")

    # Off an event loop: retries up to ~1s then raises PermissionError, keeping old content intact.
    with open(dst, "rb"):
        t0 = time.monotonic()
        with pytest.raises(PermissionError):
            windows_files.replace(str(src), str(dst))
        elapsed_off_loop = time.monotonic() - t0
    assert elapsed_off_loop >= 0.85
    assert dst.read_text(encoding="utf-8") == old_payload

    # On a running asyncio event loop: one try, zero pause, raises PermissionError immediately.
    async def on_loop_call() -> float:
        with open(dst, "rb"):
            t1 = time.monotonic()
            with pytest.raises(PermissionError):
                windows_files.replace(str(src), str(dst))
            return time.monotonic() - t1

    elapsed_on_loop = asyncio.run(on_loop_call())
    assert elapsed_on_loop < 0.2
    assert dst.read_text(encoding="utf-8") == old_payload


def test_hot_config_revision_windows_replace_retry_policy_unit(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Cross-platform unit check: retries 32/5 on open, rename, and 87/50 fallback; skips retry on other codes and on-loop."""
    import asyncio
    import ctypes
    import ctypes.wintypes  # noqa: F401

    from core.agent_core.tools import windows_files

    invalid_handle = ctypes.c_void_p(-1).value
    src = str(tmp_path / "src.tmp")
    dst = str(tmp_path / "dst.json")
    sleeps: list[float] = []
    monkeypatch.setattr(windows_files.time, "sleep", lambda s: sleeps.append(s))

    # 1. Fallback (87 -> os.replace) retries sharing violation (32) and succeeds.
    last_err = [0]
    monkeypatch.setattr(windows_files.ctypes, "get_last_error", lambda: last_err[0], raising=False)
    monkeypatch.setattr(windows_files, "_error", lambda p: PermissionError(13, f"winerr {last_err[0]}", p))
    closed: list[int] = []

    class FakeKernel:
        def CreateFileW(self, *_a):
            return 42

        def SetFileInformationByHandle(self, *_a):
            last_err[0] = windows_files._ERROR_INVALID_PARAMETER
            return 0

        def CloseHandle(self, h):
            closed.append(h)

    monkeypatch.setattr(windows_files, "_kernel32", lambda: FakeKernel())
    replace_calls = [0]

    def fake_os_replace(_s, _d):
        replace_calls[0] += 1
        if replace_calls[0] < 3:
            err = PermissionError("busy")
            err.winerror = windows_files._ERROR_SHARING_VIOLATION
            raise err

    monkeypatch.setattr(windows_files.os, "replace", fake_os_replace)
    windows_files.replace(src, dst)
    assert replace_calls[0] == 3
    assert sleeps == list(windows_files._REPLACE_RETRY_PAUSES[:2])
    assert len(closed) == 3

    # 2. Non-transient error (e.g. code 2) fails immediately with zero sleeps.
    sleeps.clear()

    class FailFastKernel:
        def CreateFileW(self, *_a):
            last_err[0] = 2
            return invalid_handle

    monkeypatch.setattr(windows_files, "_kernel32", lambda: FailFastKernel())
    with pytest.raises(PermissionError):
        windows_files.replace(src, dst)
    assert sleeps == []

    # 3. On a running event loop, transient code 32 still does one try with zero sleeps.
    sleeps.clear()
    attempts = [0]

    class TransientKernel:
        def CreateFileW(self, *_a):
            attempts[0] += 1
            last_err[0] = windows_files._ERROR_SHARING_VIOLATION
            return invalid_handle

    monkeypatch.setattr(windows_files, "_kernel32", lambda: TransientKernel())

    async def run_on_loop() -> None:
        with pytest.raises(PermissionError):
            windows_files.replace(src, dst)

    asyncio.run(run_on_loop())
    assert attempts[0] == 1
    assert sleeps == []
