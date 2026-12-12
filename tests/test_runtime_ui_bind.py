from __future__ import annotations

import errno
import tempfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from vibe import runtime


@pytest.mark.parametrize(
    ("platform", "winerror", "transient", "retries"),
    [
        pytest.param("win32", 32, True, 1, id="transient-sharing-violation"),
        pytest.param("win32", 32, False, 3, id="persistent-sharing-violation"),
        pytest.param("win32", 5, False, 0, id="access-denied"),
        pytest.param("darwin", 32, False, 0, id="non-windows"),
    ],
)
def test_start_ui_retries_only_transient_windows_bind_result_cleanup(
    monkeypatch, tmp_path, platform, winerror, transient, retries
):
    monkeypatch.setattr(runtime.paths, "get_runtime_ui_pid_path", lambda: tmp_path / "ui.pid")
    monkeypatch.setattr(runtime, "runtime_environment", dict)
    monkeypatch.setattr(runtime, "pid_alive", lambda pid: pid == 12345)
    monkeypatch.setattr(runtime, "sys", SimpleNamespace(platform=platform))
    sleeps = []
    monkeypatch.setattr(runtime, "time", SimpleNamespace(monotonic=lambda: 0, sleep=sleeps.append))
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))

    cleanup = tempfile.TemporaryDirectory.cleanup
    denied = PermissionError(errno.EACCES, "injected cleanup error")
    denied.winerror = winerror
    cleanup_attempts = 0

    def cleanup_result(directory):
        nonlocal cleanup_attempts
        cleanup_attempts += 1
        if cleanup_attempts == 1 or not transient:
            raise denied
        cleanup(directory)

    def spawn(*args, env, **kwargs):
        result = Path(env[runtime._UI_BIND_RESULT_ENV])
        result.write_text("listening", encoding="ascii")
        return 12345

    monkeypatch.setattr(tempfile.TemporaryDirectory, "cleanup", cleanup_result)
    monkeypatch.setattr(runtime, "spawn_background", spawn)
    launcher = runtime.ServiceLauncher(python="unused", main="unused")

    def start():
        return runtime.start_ui("127.0.0.1", 5123, wait_for_ready=False, require_bind=True, launcher=launcher)

    if transient:
        assert start() == 12345
        assert not list(tmp_path.glob("avibe-ui-bind-*"))
    else:
        with pytest.raises(PermissionError) as raised:
            start()
        assert raised.value is denied
    assert cleanup_attempts == 1 + retries
    assert len(sleeps) == retries
    assert sum(sleeps) <= 0.4
