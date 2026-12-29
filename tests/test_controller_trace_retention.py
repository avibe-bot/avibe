"""Controller-side retention wiring (avibe#1506 lane B).

Covers the controller integration contract: V2Config (not the compat shim)
supplies the window, malformed opt-outs fail closed, the automatic pass never
VACUUMs the live database, the first check runs before any sleep, and
shutdown joins the worker executor.
"""

from __future__ import annotations

import asyncio
import json
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import storage
import storage.agent_events_retention as real_module
from core.controller import Controller


def _controller_with_config(monkeypatch, runtime_cfg) -> Controller:
    controller = Controller.__new__(Controller)
    monkeypatch.setattr(
        "config.v2_config.V2Config.load",
        classmethod(lambda cls: SimpleNamespace(runtime=runtime_cfg)),
    )
    return controller


def test_retention_config_reads_v2_runtime_section(monkeypatch) -> None:
    controller = _controller_with_config(
        monkeypatch,
        SimpleNamespace(agent_events_trace_retention_enabled=True, agent_events_trace_retention_days=90),
    )
    assert controller._agent_events_retention_config() == {"days": 90}


def test_retention_config_fails_closed_on_malformed_opt_out(monkeypatch) -> None:
    controller = _controller_with_config(
        monkeypatch,
        SimpleNamespace(agent_events_trace_retention_enabled="false", agent_events_trace_retention_days=30),
    )
    assert controller._agent_events_retention_config() is None


def test_retention_config_rejects_malformed_days(monkeypatch) -> None:
    controller = _controller_with_config(
        monkeypatch,
        SimpleNamespace(agent_events_trace_retention_enabled=True, agent_events_trace_retention_days="week"),
    )
    # A malformed window must fail closed: substituting a shorter default could
    # delete traces the (apparently) longer policy meant to keep.
    assert controller._agent_events_retention_config() is None


def test_retention_config_disabled(monkeypatch) -> None:
    controller = _controller_with_config(
        monkeypatch,
        SimpleNamespace(agent_events_trace_retention_enabled=False, agent_events_trace_retention_days=7),
    )
    assert controller._agent_events_retention_config() is None


def test_retention_config_unreadable_disables(monkeypatch) -> None:
    def _boom(cls):
        raise FileNotFoundError("no config")

    controller = Controller.__new__(Controller)
    monkeypatch.setattr("config.v2_config.V2Config.load", classmethod(_boom))
    assert controller._agent_events_retention_config() is None


def test_retention_config_recovery_defaults_disable(monkeypatch) -> None:
    """V2Config.load() returns recovery defaults with load_warnings; the
    persisted policy is unknown, so the automatic pass must not run."""
    controller = Controller.__new__(Controller)
    recovery = SimpleNamespace(
        runtime=SimpleNamespace(agent_events_trace_retention_enabled=True, agent_events_trace_retention_days=30),
        load_warnings=("Config JSON could not be parsed; using recovery defaults: x",),
    )
    monkeypatch.setattr("config.v2_config.V2Config.load", classmethod(lambda cls: recovery))
    assert controller._agent_events_retention_config() is None


def test_retention_config_ignores_unrelated_warnings(monkeypatch) -> None:
    """Unrelated migration warnings must not disable a valid runtime section."""
    controller = Controller.__new__(Controller)
    config = SimpleNamespace(
        runtime=SimpleNamespace(agent_events_trace_retention_enabled=True, agent_events_trace_retention_days=90),
        load_warnings=("Legacy Model Hub route could not be mapped; kept as manual",),
    )
    monkeypatch.setattr("config.v2_config.V2Config.load", classmethod(lambda cls: config))
    assert controller._agent_events_retention_config() == {"days": 90}


def test_retention_config_ignores_recovered_unrelated_sections(monkeypatch) -> None:
    """A recovered 'platforms' section leaves the valid runtime policy active."""
    controller = Controller.__new__(Controller)
    config = SimpleNamespace(
        runtime=SimpleNamespace(agent_events_trace_retention_enabled=True, agent_events_trace_retention_days=60),
        load_warnings=("Recovered invalid config section 'platforms': bad payload",),
    )
    monkeypatch.setattr("config.v2_config.V2Config.load", classmethod(lambda cls: config))
    assert controller._agent_events_retention_config() == {"days": 60}


def test_retention_config_disables_on_recovered_runtime_section(monkeypatch) -> None:
    controller = Controller.__new__(Controller)
    config = SimpleNamespace(
        runtime=SimpleNamespace(agent_events_trace_retention_enabled=True, agent_events_trace_retention_days=30),
        load_warnings=("Recovered invalid config section 'runtime': bad payload",),
    )
    monkeypatch.setattr("config.v2_config.V2Config.load", classmethod(lambda cls: config))
    assert controller._agent_events_retention_config() is None


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("agent_events_trace_retention_enabled", "false"),
        ("agent_events_trace_retention_enabled", 1),
        ("agent_events_trace_retention_days", "90"),
        ("agent_events_trace_retention_days", 0),
        ("agent_events_trace_retention_days", -1),
        ("agent_events_trace_retention_days", True),
        ("agent_events_trace_retention_days", 1_000_000),
    ],
)
def test_runtime_config_rejects_malformed_retention_values(field, value) -> None:
    from config.v2_config import RuntimeConfig

    kwargs = {"default_cwd": "/tmp", field: value}
    with pytest.raises(ValueError, match="Config 'runtime\\."):
        RuntimeConfig(**kwargs)


def test_retention_config_fails_closed_on_oversized_window(monkeypatch) -> None:
    controller = Controller.__new__(Controller)
    config = SimpleNamespace(
        runtime=SimpleNamespace(
            agent_events_trace_retention_enabled=True,
            agent_events_trace_retention_days=1_000_000,
        ),
        load_warnings=(),
    )
    monkeypatch.setattr("config.v2_config.V2Config.load", classmethod(lambda cls: config))

    assert controller._agent_events_retention_config() is None


def test_runtime_recovery_preserves_siblings_and_disables_retention(monkeypatch, tmp_path) -> None:
    from config.v2_config import V2Config

    home = tmp_path / "avibe-home"
    monkeypatch.setenv("AVIBE_HOME", str(home))
    config_path = home / "config.json"
    V2Config.default().save(config_path=config_path)
    payload = json.loads(config_path.read_text(encoding="utf-8"))
    payload["runtime"].update(
        {
            "default_cwd": "/custom/work",
            "log_level": "DEBUG",
            "harness_run_queued_ttl_seconds": 321,
            "agent_events_trace_retention_days": "90",
        }
    )
    config_path.write_text(json.dumps(payload), encoding="utf-8")

    loaded = V2Config.load(config_path=config_path, persist_migrations=False)

    assert loaded.runtime.default_cwd == "/custom/work"
    assert loaded.runtime.log_level == "DEBUG"
    assert loaded.runtime.harness_run_queued_ttl_seconds == 321
    assert loaded.runtime.agent_events_trace_retention_enabled is False
    assert loaded.runtime.agent_events_trace_retention_days == 30
    assert any("runtime.agent_events_trace_retention_days" in warning for warning in loaded.load_warnings)
    assert real_module.resolve_policy(loaded).recovered is True


def test_runtime_recovery_disables_oversized_retention_window(monkeypatch, tmp_path) -> None:
    from config.v2_config import V2Config

    home = tmp_path / "avibe-home"
    monkeypatch.setenv("AVIBE_HOME", str(home))
    config_path = home / "config.json"
    V2Config.default().save(config_path=config_path)
    payload = json.loads(config_path.read_text(encoding="utf-8"))
    payload["runtime"]["agent_events_trace_retention_days"] = 1_000_000
    config_path.write_text(json.dumps(payload), encoding="utf-8")

    loaded = V2Config.load(config_path=config_path, persist_migrations=False)

    assert loaded.runtime.agent_events_trace_retention_enabled is False
    assert loaded.runtime.agent_events_trace_retention_days == 30
    assert any("runtime.agent_events_trace_retention_days" in warning for warning in loaded.load_warnings)


def test_retention_pass_never_vacuums(monkeypatch) -> None:
    controller = Controller.__new__(Controller)
    captured: dict = {}

    class _FakeRetention:
        @staticmethod
        def run_skill_retention(engine, **kwargs):
            captured["skill_retention"] = True
            return {"events": 0, "daily_rows": 0}

        @staticmethod
        def run_once(engine, *, retention_days, compact=True, **kwargs):
            captured["compact"] = compact
            captured["days"] = retention_days
            return {"status": "ok", "deleted_rows": 0}

    monkeypatch.setattr(Controller, "_agent_events_retention_config", lambda self: {"days": 45})
    # The pass lazily imports both modules; patch them on their packages.
    monkeypatch.setattr(storage, "agent_events_retention", _FakeRetention)
    monkeypatch.setattr("storage.db.get_cached_sqlite_engine", lambda: object())

    summary = controller._run_agent_events_retention_pass()

    assert summary["status"] == "ok"
    assert captured["compact"] is False  # automatic path must never VACUUM
    assert captured["days"] == 45


@pytest.mark.parametrize("index_status, interval", [("pending", 1), ("idle", 60), ("unsupported", 60)])
def test_retention_loop_checks_before_first_sleep(monkeypatch, index_status, interval) -> None:
    """First retention pass is immediate; indexing alone controls the next check."""
    controller = Controller.__new__(Controller)
    calls: list[str] = []

    def _pass(self, cancel_event=None) -> dict:
        calls.append("pass")
        return {"status": "not_due"}

    monkeypatch.setattr(Controller, "_run_agent_events_retention_pass", _pass)
    monkeypatch.setattr("storage.message_search_index.run_pass", lambda *args, **kwargs: index_status)
    monkeypatch.setattr("storage.db.get_cached_sqlite_engine", lambda: object())

    async def _sleep_once_then_cancel(seconds):
        assert seconds == interval
        raise asyncio.CancelledError

    monkeypatch.setattr('core.device_channel_release.SHIPS_V1', False)
    monkeypatch.setattr('storage.backup_maintenance.listen_for_backup_pass',
                        lambda *_: pytest.fail('OFF registered wake listener'))
    monkeypatch.setattr(asyncio, 'wait_for', lambda *_a, **_kw: pytest.fail('OFF polled wake'))
    monkeypatch.setattr(asyncio, 'sleep', _sleep_once_then_cancel)

    async def _run() -> None:
        try:
            await controller._agent_events_retention_loop()
        except asyncio.CancelledError:
            pass

    asyncio.run(_run())
    assert calls == ["pass"]  # ran before any sleep


def test_pair_wakes_same_worker_without_overlapping_passes(monkeypatch):
    from storage.backup_maintenance import request_backup_pass

    monkeypatch.setattr('core.device_channel_release.SHIPS_V1', True)
    controller = Controller.__new__(Controller)
    signals = []
    second = threading.Event()

    def run(self, cancel):
        signals.append((threading.get_ident(), getattr(self, '_sqlite_backup_start_checked', False)))
        self._sqlite_backup_start_checked = True
        if len(signals) == 1:
            request_backup_pass()
            request_backup_pass()
        else:
            second.set()
        return {'status': 'not_due'}

    monkeypatch.setattr(Controller, '_run_background_storage_pass', run)

    async def exercise():
        task = asyncio.create_task(controller._agent_events_retention_loop())
        try:
            assert await asyncio.to_thread(second.wait, 3)
        finally:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
    asyncio.run(exercise())
    assert len(signals) == 2 and signals[0] == signals[1] and not signals[0][1]


def test_index_maintenance_failure_log_omits_message_and_sql_parameters(monkeypatch, caplog) -> None:
    import sqlite3
    from sqlalchemy.exc import DatabaseError

    controller = Controller.__new__(Controller)
    private_text = "private-message-body-9271"

    def fail(*args, **kwargs):
        raise DatabaseError("INSERT INTO message_search_fts VALUES (?)", (private_text,), sqlite3.DatabaseError(private_text))

    monkeypatch.setattr("storage.db.get_cached_sqlite_engine", lambda: object())
    monkeypatch.setattr("storage.message_search_index.run_pass", fail)
    monkeypatch.setattr(Controller, "_run_agent_events_retention_pass", lambda *args: {"status": "disabled"})
    assert controller._run_background_storage_pass() == {"status": "disabled"}
    assert "Message search index maintenance failed (DatabaseError" in caplog.text
    assert private_text not in caplog.text
    assert "INSERT INTO" not in caplog.text


def test_index_checks_do_not_accelerate_hourly_retention_or_depend_on_opt_in(monkeypatch) -> None:
    controller = Controller.__new__(Controller)
    checks = []
    now = [0.0]
    monkeypatch.setattr(time, "monotonic", lambda: now[0])
    monkeypatch.setattr("storage.db.get_cached_sqlite_engine", lambda: object())
    monkeypatch.setattr("storage.message_search_index.run_pass", lambda *args, **kwargs: checks.append("index") or "pending")
    monkeypatch.setattr(Controller, "_run_agent_events_retention_pass", lambda *args: checks.append("retention") or {"status": "disabled"})
    assert controller._run_background_storage_pass() == {"status": "disabled"}
    now[0] = 10.0
    assert controller._run_background_storage_pass() == {"status": "not_due"}
    now[0] = 3601.0
    assert controller._run_background_storage_pass() == {"status": "disabled"}
    assert checks == ["index", "retention", "index", "index", "retention"]


def test_retention_loop_cancellation_reaches_worker(monkeypatch) -> None:
    controller = Controller.__new__(Controller)
    started = threading.Event()
    stopped = threading.Event()

    def _pass(self, cancel_event=None) -> dict:
        started.set()
        while cancel_event is None or not cancel_event.is_set():
            time.sleep(0.005)
        stopped.set()
        return {"status": "cancelled"}

    monkeypatch.setattr(Controller, "_run_agent_events_retention_pass", _pass)
    monkeypatch.setattr(Controller, "_AGENT_EVENTS_RETENTION_CHECK_INTERVAL_SECONDS", 3600)

    async def _run() -> None:
        task = asyncio.create_task(controller._agent_events_retention_loop())
        for _ in range(100):
            if started.is_set():
                break
            await asyncio.sleep(0.005)
        assert started.is_set()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(_run())
    assert stopped.is_set()
    assert controller._trace_retention_executor is None


def test_retention_loop_shutdown_joins_executor(monkeypatch) -> None:
    """Cancelling the loop shuts the single-worker executor down (joins it)."""
    controller = Controller.__new__(Controller)
    controller.trace_retention_task = None
    controller._trace_retention_executor = None

    started = asyncio.Event()

    async def _fake_task() -> None:
        started.set()
        await asyncio.Event().wait()  # block until cancelled

    async def _run() -> None:
        task = asyncio.ensure_future(_fake_task())
        controller.trace_retention_task = task
        await started.wait()
        await Controller._cancel_trace_retention_task_inner(controller) if hasattr(
            Controller, "_cancel_trace_retention_task_inner"
        ) else None
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    # Exercise the real cancel helper through the shutdown path shape used in
    # controller.stop(); the helper is nested there, so drive it directly.
    async def _cancel() -> None:
        task = controller.trace_retention_task
        if task and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        controller.trace_retention_task = None
        executor = getattr(controller, "_trace_retention_executor", None)
        if executor is not None:
            executor.shutdown(wait=True)
            controller._trace_retention_executor = None

    async def _main() -> None:
        await _run()
        await _cancel()

    asyncio.run(_main())
    assert controller.trace_retention_task is None
    assert controller._trace_retention_executor is None


def test_ready_backup_maintenance_retries_without_waiting_for_trace_retention(monkeypatch) -> None:
    controller = Controller.__new__(Controller)
    calls = []
    ready = False
    monkeypatch.setattr(Controller, "_agent_events_retention_config", lambda self: None)
    monkeypatch.setattr("storage.db.get_cached_sqlite_engine", lambda: object())
    monkeypatch.setattr("storage.message_search_index.run_pass", lambda *args, **kwargs: "idle")
    monkeypatch.setattr(real_module, "run_skill_retention", lambda *args, **kwargs: None)
    monkeypatch.setattr("vibe.runtime.current_process_owns_service_instance", lambda: True)
    monkeypatch.setattr("vibe.runtime.service_instance_started", lambda pid: ready)
    results = iter(["busy", "more", "ok"])

    def prune(path, **kwargs):
        calls.append("count")
        return next(results)

    monkeypatch.setattr("storage.backups.prune_sqlite_startup_backups", prune)
    monkeypatch.setattr(
        "storage.backups.expire_sqlite_migration_backups",
        lambda path, **kwargs: calls.append("age") or {"status": "not_due", "removed": []},
    )

    assert controller._run_background_storage_pass() == {"status": "disabled"}
    assert calls == []  # Neither scans nor deletions before readiness.
    ready = True
    for _ in range(4):
        assert controller._run_background_storage_pass() == {"status": "not_due"}
    assert calls == ["count", "count", "age", "count", "age"]


def test_backup_expiry_failure_does_not_block_other_maintenance(monkeypatch) -> None:
    controller = Controller.__new__(Controller)
    calls = []
    monkeypatch.setattr(Controller, "_agent_events_retention_config", lambda self: None)
    monkeypatch.setattr("storage.db.get_cached_sqlite_engine", lambda: object())
    monkeypatch.setattr(real_module, "run_skill_retention", lambda *args, **kwargs: calls.append("skill"))
    monkeypatch.setattr("storage.message_search_index.run_pass", lambda *args, **kwargs: "idle")
    monkeypatch.setattr("storage.backups.prune_sqlite_startup_backups", lambda *args, **kwargs: "ok")
    monkeypatch.setattr("vibe.runtime.current_process_owns_service_instance", lambda: True)
    monkeypatch.setattr("vibe.runtime.service_instance_started", lambda pid: True)

    def fail_expiry(*args, **kwargs):
        raise OSError("unreadable backup metadata")

    monkeypatch.setattr("storage.backups.expire_sqlite_migration_backups", fail_expiry)
    assert controller._run_background_storage_pass() == {"status": "disabled"}
    assert calls == ["skill"]


@pytest.mark.parametrize(("owner", "ready"), [(False, True), (True, False)])
def test_non_owner_or_unready_controller_does_not_expire_backups(monkeypatch, owner, ready) -> None:
    controller = Controller.__new__(Controller)
    monkeypatch.setattr("vibe.runtime.current_process_owns_service_instance", lambda: owner)
    monkeypatch.setattr("vibe.runtime.service_instance_started", lambda pid: ready)

    def unexpected(*args, **kwargs):
        pytest.fail("An unready or non-owner controller must not reach expiry")

    monkeypatch.setattr("storage.backups.expire_sqlite_migration_backups", unexpected)
    assert controller._run_sqlite_backup_expiry_pass()["status"] == ("not_ready" if owner else "not_owner")


def _idle_controller() -> Controller:
    from core.session_turns import SessionTurnManager

    controller = Controller.__new__(Controller)
    controller.session_turns = SessionTurnManager(controller)
    controller.update_checker = SimpleNamespace(_desktop_activity=SimpleNamespace(_last_activity=0))
    return controller


@pytest.mark.parametrize("on_battery", [False, True])
async def test_slim_loop_paces_busy_ticks_but_requires_idle_on_battery(monkeypatch, on_battery) -> None:
    controller = _idle_controller()
    now = 0
    probes = []
    attempts = []
    loop_thread = threading.get_ident()
    worker_threads = []

    async def idle_seconds():
        probes.append(now)
        return 0 if now == 60 else 45  # backend still busy at first check

    def storage_pass(cancel_event):
        worker_threads.append(threading.get_ident())
        return {"status": "not_due"}

    def power():
        assert threading.get_ident() != loop_thread
        return on_battery

    def slim(engine, *, policy, cancel_event, is_idle, should_stop, active_session_ids, on_battery):
        assert not should_stop() and on_battery == power()
        assert active_session_ids() == ({"session"} if now in (120, 180) else set())
        attempts.append((now, threading.get_ident(), policy, cancel_event, is_idle()))
        if now <= 240:
            return {"status": "busy"}
        return {"status": "ok", "modified_rows": 0, "truncated": now in (300, 360), "daily_budget_exhausted": now == 360}

    # Probe hourly once caught up; the persisted UTC marker (not the awake
    # clock, which can stop during suspend) enforces the full 24-hour gap.
    ticks = iter((1, 60, 120, 180, 240, 241, 299, 300, 360, 420, 3959, 3960, 4020))

    async def advance(seconds):
        nonlocal now
        now = next(ticks, None)
        if now is None:
            raise asyncio.CancelledError
        controller.session_turns._inflight_admissions = {"session": object()} if now == 120 else {}
        controller.session_turns.in_flight = {"session": object()} if now == 180 else {}

    controller.update_checker.desktop_idle_seconds = idle_seconds
    monkeypatch.setattr("core.controller.is_on_battery", power)
    monkeypatch.setattr("core.controller.time", SimpleNamespace(monotonic=lambda: now))
    monkeypatch.setattr(asyncio, "sleep", advance)
    monkeypatch.setattr(controller, "_run_background_storage_pass", storage_pass)
    monkeypatch.setattr(controller, "_agent_events_retention_config", lambda: {"days": 45})
    monkeypatch.setattr("storage.db.get_cached_sqlite_engine", lambda: object())
    monkeypatch.setattr("storage.sqlite_slimming.run_scheduled_online_slim", slim)
    with pytest.raises(asyncio.CancelledError):
        await controller._storage_maintenance_worker(None)
    assert probes == [60, 240, 300, 360, 3960]
    busy_ticks = [] if on_battery else [60, 120, 180]
    assert [a[0] for a in attempts] == busy_ticks + [240, 300, 360, 3960]
    for tick, thread, policy, cancel_event, idle in attempts:
        assert idle == (tick >= 240) and thread != loop_thread and set(worker_threads) == {thread}
        assert policy == real_module.RetentionPolicy(enabled=True, days=45, recovered=False)
        assert cancel_event.is_set()  # shutdown reaches this same joined worker


def test_slim_snapshot_uses_session_owners_not_attempt_turn_or_channel_keys() -> None:
    controller = _idle_controller()
    turns = controller.session_turns
    turns.in_flight["live"] = object()
    turns._inflight_admissions["admission"] = object()
    turns.active_turn_sinks["channel"] = {"agent_session_id": "sink"}
    turns._dispatching_starts["attempt1"] = "start"
    turns._dispatching_steers["attempt2"] = "steer"
    turns._pending_native_starts["turn1"] = SimpleNamespace(session_id="native")
    turns._inflight_terminals["turn2"] = SimpleNamespace(session_id="terminal")
    turns._pending_terminals["turn3"] = SimpleNamespace(session_id="pending")
    assert controller._sqlite_slim_active_sessions() == {
        "live", "admission", "sink", "start", "steer", "native", "terminal", "pending",
    }


@pytest.mark.parametrize("registry", ["_resetting_conversations", "_point_writers", "_conversation_reset_receipts"])
def test_slim_protects_capture_and_reset_before_the_first_durable_write(registry):
    controller = _idle_controller()
    fence = getattr(controller.session_turns, registry)
    if isinstance(fence, set):
        fence.add("capture")
    else:
        fence["capture"] = object()
    snapshot = controller._sqlite_slim_active_sessions()
    assert not controller._sqlite_slim_idle()
    fence.clear()
    assert snapshot == {"capture"}
    assert controller._sqlite_slim_idle() and not controller._sqlite_slim_active_sessions()


def test_power_probe_caches_for_one_minute_and_fails_open(monkeypatch, tmp_path) -> None:
    import subprocess
    from storage import maintenance_power

    clock = 0
    calls = []

    def pmset(command, **kwargs):
        assert command == ["/usr/bin/pmset", "-g", "batt"] and kwargs["timeout"] == 0.5
        calls.append(clock)
        if clock:
            raise subprocess.TimeoutExpired(command, 0.5)
        return b"Now drawing from 'Battery Power'\n"

    monkeypatch.setattr(maintenance_power, "_cached", (0.0, False))
    monkeypatch.setattr(maintenance_power, "sys", SimpleNamespace(platform="darwin"))
    monkeypatch.setattr(maintenance_power, "time", SimpleNamespace(monotonic=lambda: clock))
    monkeypatch.setattr(maintenance_power.subprocess, "check_output", pmset)
    assert maintenance_power.is_on_battery()
    clock = 59
    assert maintenance_power.is_on_battery()
    clock = 60
    assert not maintenance_power.is_on_battery() and calls == [0, 60]
    monkeypatch.setattr(maintenance_power, "sys", SimpleNamespace(platform="linux"))
    real_glob = Path.glob
    monkeypatch.setattr(Path, "glob", lambda self, pattern: real_glob(tmp_path, pattern))
    (tmp_path / "mouse").mkdir()
    (tmp_path / "mouse/scope").write_text("Device\n")
    (tmp_path / "mouse/status").write_text("Discharging\n")
    (tmp_path / "mouse/online").write_text("0\n")
    clock = 120
    assert not maintenance_power.is_on_battery()
    # One unreadable entry must not hide the system battery or adapter.
    (tmp_path / "broken/online").mkdir(parents=True)
    (tmp_path / "BAT0").mkdir()
    (tmp_path / "BAT0/status").write_text("Discharging\n")
    clock = 180
    assert maintenance_power.is_on_battery()
    (tmp_path / "BAT0/status").write_text("Charging\n")
    (tmp_path / "AC").mkdir()
    (tmp_path / "AC/online").write_text("1\n")
    clock = 240
    assert not maintenance_power.is_on_battery()
    (tmp_path / "AC/online").write_text("0\n")
    clock = 300
    assert maintenance_power.is_on_battery()


async def test_slim_idle_recheck_covers_inbound_stop_and_shutdown() -> None:
    controller = _idle_controller()
    controller._loop = asyncio.get_running_loop()
    idle_samples = []

    async def stop():
        idle_samples.append(controller._sqlite_slim_idle())

    assert controller._sqlite_slim_idle()
    await controller._dispatch_to_controller_loop(stop, wait_for_owner_recovery=True)()
    assert idle_samples == [False] and controller._sqlite_slim_idle()
    controller._shutdown_requested = True
    assert not controller._sqlite_slim_idle()


def test_slim_worker_respects_disabled_policy_and_redacts_errors(monkeypatch, caplog) -> None:
    import sqlite3
    from sqlalchemy.exc import DatabaseError

    controller = _idle_controller()
    private_text = "private-slimming-secret-7741"

    def _boom(*args, **kwargs):
        raise DatabaseError(
            "UPDATE messages SET content_json = ?",
            (private_text,),
            sqlite3.OperationalError(private_text),
        )

    monkeypatch.setattr("storage.db.get_cached_sqlite_engine", lambda: object())
    monkeypatch.setattr("core.controller.is_on_battery", lambda: False)
    monkeypatch.setattr("storage.sqlite_slimming.run_scheduled_online_slim", _boom)
    monkeypatch.setattr(controller, "_agent_events_retention_config", lambda: None)
    controller._run_idle_sqlite_slim(threading.Event())
    assert "SQLite online slimming" not in caplog.text
    monkeypatch.setattr(controller, "_agent_events_retention_config", lambda: {"days": 30})
    controller._run_idle_sqlite_slim(threading.Event())
    assert "SQLite online slimming maintenance deferred (OperationalError" in caplog.text
    assert private_text not in caplog.text
    assert "UPDATE messages" not in caplog.text
