import asyncio
import logging
import os
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from config.v2_config import DEFAULT_AGENT_IDLE_TIMEOUT_SECONDS
from core.controller import Controller


def test_idle_cleanup_timeouts_disable_codex_when_backend_config_absent() -> None:
    controller = object.__new__(Controller)
    controller.config = SimpleNamespace(
        claude=SimpleNamespace(idle_timeout_seconds=0),
        codex=None,
    )

    claude_timeout, codex_timeout = Controller._get_idle_cleanup_timeouts(controller)

    assert claude_timeout == 0
    assert codex_timeout == 0


def test_idle_cleanup_timeouts_preserve_explicit_codex_timeout() -> None:
    controller = object.__new__(Controller)
    controller.config = SimpleNamespace(
        claude=SimpleNamespace(idle_timeout_seconds=300),
        codex=SimpleNamespace(idle_timeout_seconds=900),
    )

    claude_timeout, codex_timeout = Controller._get_idle_cleanup_timeouts(controller)

    assert claude_timeout == 300
    assert codex_timeout == 900


def test_idle_cleanup_timeouts_fall_back_to_shared_default_when_backend_config_omits_value() -> None:
    controller = object.__new__(Controller)
    controller.config = SimpleNamespace(
        claude=SimpleNamespace(),
        codex=SimpleNamespace(),
    )

    claude_timeout, codex_timeout = Controller._get_idle_cleanup_timeouts(controller)

    assert claude_timeout == DEFAULT_AGENT_IDLE_TIMEOUT_SECONDS
    assert codex_timeout == DEFAULT_AGENT_IDLE_TIMEOUT_SECONDS


def test_a_saved_idle_timeout_applies_without_a_backend_restart(monkeypatch) -> None:
    """RUNTIME-GEN-005: the idle sweep reads timeouts live and always sweeps generations.

    Saving an idle timeout renews the backend in place rather than restarting
    it, so the sweep must not keep the value, or an interval derived from the
    value, it started with.
    """
    from core.agent_core.ai import image_limits

    # No later image request should be necessary to release an idle payload.
    now = 0.0
    cache = image_limits._Downscales(1024, clock=lambda: now)
    cache.put(b"idle", image_limits.LoadedImage("image", "image/webp"))
    monkeypatch.setattr(image_limits, "_DOWNSCALES", cache)
    now = 900.0

    controller = object.__new__(Controller)
    controller.config = SimpleNamespace(claude=SimpleNamespace(idle_timeout_seconds=86400), codex=None)
    controller.session_handler = SimpleNamespace(
        evict_idle_sessions=AsyncMock(),
        reap_orphaned_claude_sessions=AsyncMock(),
    )
    reap = AsyncMock()
    sent = Mock()
    controller.agent_service = SimpleNamespace(agents={
        "codex": SimpleNamespace(name="codex", reap_runtime_generations=reap),
        "vibey": SimpleNamespace(digests=SimpleNamespace(sent=sent)),
    })
    controller._maybe_cleanup_vault_wal = AsyncMock()
    sweeps = []

    async def sleep(_seconds):
        sweeps.append(_seconds)
        if len(sweeps) == 2:
            controller.config.claude.idle_timeout_seconds = 600
        if len(sweeps) == 3:
            raise asyncio.CancelledError

    monkeypatch.setattr("core.controller.asyncio.sleep", sleep)

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(Controller.periodic_cleanup(controller))

    assert [call.args for call in controller.session_handler.evict_idle_sessions.await_args_list] == [
        (86400,),
        (600,),
    ]
    assert reap.await_count == 2
    assert sent.prune_expired.call_count == 2
    assert cache._size == 0
    # A one-day timeout must not stretch the interval before the new value is read.
    assert sweeps == [60, 60, 60]


@pytest.fixture
def idle_sweeps(tmp_path, monkeypatch, caplog):
    if os.name != "posix":
        pytest.skip("The retired runtime shipped only on macOS and Linux")
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    monkeypatch.delenv("AVIBE_RC_PERF_PROBE", raising=False)
    monkeypatch.setattr("core.controller.current_process_owns_service_instance", lambda: True)
    monkeypatch.setattr("core.controller._INSTALL_GENERATION_SWEEP_SECONDS", 0)
    collect = Mock()
    monkeypatch.setattr("vibe.install_generations.collect_install_generations", collect)
    caplog.set_level(logging.INFO, logger="core.controller")

    def run(before_tick=lambda: None):
        owner = object.__new__(Controller)
        owner.agent_service = SimpleNamespace(agents={}, retry_pending=AsyncMock())
        owner.session_handler = SimpleNamespace(evict_idle_sessions=AsyncMock())
        owner._get_idle_cleanup_timeouts = lambda: (0, 0)
        owner._recover_platform_credentials = AsyncMock()
        owner._maybe_cleanup_vault_wal = AsyncMock()
        owner._maybe_checkpoint_sqlite_wal = AsyncMock()
        owner._maybe_prune_agent_core_disk = AsyncMock()
        collect.reset_mock()
        ticks = 0

        async def tick(seconds):
            nonlocal ticks
            assert seconds == 60
            if ticks == 0:
                before_tick()
            if ticks == 2:
                raise asyncio.CancelledError
            ticks += 1

        monkeypatch.setattr(asyncio, "sleep", tick)
        with pytest.raises(asyncio.CancelledError):
            asyncio.run(owner.periodic_cleanup())
        assert collect.call_count == 2

    return run


def test_retired_runtime_removed_after_first_idle_interval_only(tmp_path, idle_sweeps, monkeypatch, caplog):
    data = tmp_path / "memory" / "everos-root" / "opaque"
    data.parent.mkdir(parents=True)
    data.write_bytes(b"\x00\xffunchanged")
    identity = data.stat()
    old = tmp_path / "runtime" / "memory"
    for name in ("current.json", "versions/old/bin/python", "downloads/bundle"):
        path = old / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"abcd")
    (old / "versions" / "link").symlink_to(data.parent, target_is_directory=True)
    sibling = old.parent / "git"
    sibling.mkdir()
    unlink = os.unlink
    workers = []

    def record(*args, **kwargs):
        workers.append(threading.get_ident())
        unlink(*args, **kwargs)

    monkeypatch.setattr(os, "unlink", record)
    idle_sweeps(lambda: old.stat())
    assert not old.exists() and sibling.is_dir()
    assert workers and threading.get_ident() not in workers
    assert data.read_bytes() == b"\x00\xffunchanged" and data.stat().st_ino == identity.st_ino
    assert [m for m in caplog.messages if "retired Memory runtime" in m] == [
        "Removed retired Memory runtime: freed_bytes=12"
    ]


@pytest.mark.parametrize("case", ["absent", "runtime_link", "memory_link", "measured", "non_owner"])
def test_retired_runtime_skips_unsafe_or_ineligible_cleanup(case, tmp_path, idle_sweeps, monkeypatch, caplog):
    data = tmp_path / "memory"
    data.mkdir()
    (data / "sentinel").write_bytes(b"keep")
    runtime = tmp_path / "runtime"
    if case == "runtime_link":
        runtime.symlink_to(tmp_path, target_is_directory=True)
    else:
        runtime.mkdir()
    old = runtime / "memory"
    if case == "memory_link":
        old.symlink_to(data, target_is_directory=True)
    if case in ("measured", "non_owner"):
        old.mkdir()
        if case == "measured":
            monkeypatch.setenv("AVIBE_RC_PERF_PROBE", "1")
        else:
            monkeypatch.setattr("core.controller.current_process_owns_service_instance", lambda: False)
    idle_sweeps()
    assert (data / "sentinel").read_bytes() == b"keep"
    assert old.exists() == (case != "absent")
    assert not any("retired Memory runtime" in m for m in caplog.messages)


def test_retired_runtime_permission_error_waits_for_next_start(tmp_path, idle_sweeps, monkeypatch, caplog):
    old = tmp_path / "runtime" / "memory"
    old.mkdir(parents=True)
    (old / "current.json").touch()
    with monkeypatch.context() as patch:
        denied = Mock(side_effect=PermissionError)
        patch.setattr(os, "unlink", denied)
        idle_sweeps()
        denied.assert_called_once()
    assert old.exists() and "PermissionError" in caplog.text
    idle_sweeps()
    assert not old.exists()
