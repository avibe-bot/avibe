"""Contract tests for the extracted ``core.scheduled_tasks`` modules.

Protects three invariants across the Wave C PR-3 modularization:
1. Standalone importability with zero circular imports, without forcing
   standalone importers of the models/store modules to import ``core.scheduled_tasks``.
2. Exact ``core.scheduled_tasks`` symbol and class identity parity for every
   pre-existing export used across the codebase and tests.
3. Dynamic monkeypatch seam compatibility when callers patch attributes on
   ``core.scheduled_tasks`` (``datetime``, ``_utc_now_iso``, ``_path_signature``,
   ``resolve_session_id_target``, ``paths``) and invoke functions or methods
   living in the extracted modules.
"""

from __future__ import annotations

import importlib
import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from core import (
    scheduled_tasks,
    scheduled_tasks_models,
    scheduled_tasks_store,
    task_execution_store,
)


EXTRACTED_MODULES = (
    "core.scheduled_tasks_models",
    "core.scheduled_tasks_store",
    "core.task_execution_store",
)

REEXPORTED_MODEL_SYMBOLS = (
    "ACK_EVIDENCE_BY_ACK_SOURCE",
    "ACK_SOURCE_NATIVE_DELIVERY_ID",
    "ACK_SOURCE_PERSISTED_RECEIPT",
    "AGENT_RUN_CALLBACK_FAILURE_ONLY",
    "AGENT_RUN_CALLBACK_MODE_METADATA_KEY",
    "AGENT_RUN_CLOSE_AFTER_METADATA_KEY",
    "AGENT_RUN_DELIVERY_INTENT_METADATA_KEY",
    "AGENT_RUN_DELIVERY_INTENTS",
    "AGENT_RUN_DELIVERY_OUTCOME_METADATA_KEY",
    "AGENT_RUN_DELIVERY_QUEUE",
    "AGENT_RUN_DELIVERY_STEER",
    "AGENT_RUN_NO_REPLY_METADATA_KEY",
    "AgentRunExecutionResult",
    "BINDING_FOLLOWS_SESSION_METADATA_KEY",
    "BINDING_RECOVERY_METADATA_KEY",
    "COMMAND_TASK_DEFAULT_TIMEOUT_SECONDS",
    "COMMAND_TASK_OUTPUT_CAP_BYTES",
    "FAILURE_CODE_SESSION_TURN_GATE_UNAVAILABLE",
    "FAILURE_CODE_UNRESOLVABLE_TARGET",
    "LADDER_ACK_SOURCES",
    "LADDER_PLATFORM_KIND_UNREGISTERED",
    "LADDER_SCOPE_TYPES",
    "LEGACY_AGENT_RUN_DELIVERY_SEND_NOW",
    "ONE_SHOT_MISFIRE_GRACE_SECONDS",
    "ORPHANED_RESERVATIONS_METADATA_KEY",
    "ParsedSessionKey",
    "ResolvedSessionIdTarget",
    "SCOPE_ID_SCOPE_TYPES",
    "SESSION_KEY_SCOPE_TYPES",
    "SESSION_TURN_GATE_UNAVAILABLE_I18N_KEY",
    "ScheduledTask",
    "SessionBindingChange",
    "TERMINAL_RUN_STATUSES",
    "TaskDispatchResult",
    "TaskExecutionRequest",
    "TaskExecutionResult",
    "TurnInputsPending",
    "TurnResultPrivacy",
    "UNDECLARED_LADDER_ACK_SOURCE",
    "UNRESOLVABLE_TARGET_AUTO_PAUSE_FAILURES",
    "UnresolvableSessionTarget",
    "_TASK_RESULT_NOT_RECORDED_I18N_KEY",
    "_agent_run_message_for_request",
    "_path_signature",
    "_utc_now_iso",
    "build_session_key_for_context",
    "classify_turn_result",
    "command_snapshot",
    "command_snapshot_of_run",
    "enqueue_session_callback",
    "failure_notice_ack_source",
    "failure_notice_target_class",
    "normalize_agent_run_delivery_intent",
    "parse_scope_id",
    "parse_session_key",
    "private_turn_result_message",
    "resolve_session_id_target",
    "session_anchor_for_target",
)


def _repo_root() -> Path:
    return Path(__file__).resolve().parent.parent


@pytest.mark.parametrize("module_name", (*EXTRACTED_MODULES, "core.scheduled_tasks"))
def test_cold_standalone_import_has_no_circular_import(module_name: str) -> None:
    env = {**os.environ, "PYTHONPATH": str(_repo_root())}
    check = (
        f"import importlib, sys; "
        f"mod = importlib.import_module({module_name!r}); "
        f"assert mod is not None; "
        f"print('core.scheduled_tasks' in sys.modules)"
    )
    proc = subprocess.run(
        [sys.executable, "-c", check],
        cwd=str(_repo_root()),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"cold import of {module_name} failed:\n{proc.stderr}"
    if module_name != "core.scheduled_tasks":
        assert proc.stdout.strip() == "False", (
            f"standalone import of {module_name} eagerly imported core.scheduled_tasks"
        )


def test_scheduled_tasks_reexports_preserve_exact_identity() -> None:
    for symbol in REEXPORTED_MODEL_SYMBOLS:
        assert hasattr(scheduled_tasks, symbol), f"missing {symbol} on core.scheduled_tasks"
        assert getattr(scheduled_tasks, symbol) is getattr(scheduled_tasks_models, symbol), (
            f"core.scheduled_tasks.{symbol} diverged from core.scheduled_tasks_models.{symbol}"
        )

    assert scheduled_tasks.ScheduledTaskStore is scheduled_tasks_store.ScheduledTaskStore
    assert scheduled_tasks.TaskExecutionStore is task_execution_store.TaskExecutionStore
    assert importlib.import_module("core.scheduled_tasks").ScheduledTaskService is scheduled_tasks.ScheduledTaskService


def test_datetime_and_utc_now_monkeypatches_on_scheduled_tasks_propagate_to_extracted_modules(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    frozen = datetime(2026, 12, 13, 4, 30, 0, tzinfo=timezone.utc)

    class _FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return frozen if tz is not None else frozen.replace(tzinfo=None)

    monkeypatch.setattr(scheduled_tasks, "datetime", _FrozenDatetime)

    assert scheduled_tasks._utc_now_iso() == frozen.isoformat()
    assert scheduled_tasks_models._utc_now_iso() == frozen.isoformat()

    task = scheduled_tasks.ScheduledTask(
        id="t1",
        name="n",
        session_key="slack::channel::C1",
        prompt="hi",
        schedule_type="cron",
        cron="0 * * * *",
    )
    assert task.created_at == frozen.isoformat()
    assert task.updated_at == frozen.isoformat()

    req = scheduled_tasks.TaskExecutionRequest(id="r1", request_type="scheduled")
    assert req.created_at == frozen.isoformat()

    # Patching _utc_now_iso directly on core.scheduled_tasks also reaches both stores.
    override_ts = "2026-12-13T05:00:00+00:00"
    monkeypatch.setattr(scheduled_tasks, "_utc_now_iso", lambda: override_ts)

    task_store = scheduled_tasks.ScheduledTaskStore(tmp_path / "scheduled_tasks.json")
    stored_task = task_store.upsert_task(task)
    assert stored_task.updated_at == override_ts

    exec_store = scheduled_tasks.TaskExecutionStore(tmp_path / "task_requests")
    queued = exec_store.enqueue(req)
    claimed = exec_store.claim(queued.id)
    assert claimed is not None
    assert exec_store.mark_execution_started(claimed.id) is True
    run = exec_store.get_run(claimed.id)
    assert run is not None
    assert run["started_at"] == override_ts


def test_path_signature_monkeypatch_on_scheduled_tasks_reaches_both_stores(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    task_file = tmp_path / "scheduled_tasks.json"
    task_store = scheduled_tasks.ScheduledTaskStore(task_file)
    task_store.upsert_task(
        scheduled_tasks.ScheduledTask(
            id="t1",
            name=None,
            session_key="slack::channel::C1",
            prompt="hello",
            schedule_type="cron",
            cron="0 * * * *",
        )
    )

    sig_calls: list[Path] = []

    def _fake_sig(path: Path):
        sig_calls.append(path)
        return (123, 456, 789)

    monkeypatch.setattr(scheduled_tasks, "_path_signature", _fake_sig)

    assert task_store.maybe_reload() is True
    assert task_file in sig_calls

    sig_calls.clear()
    exec_store = scheduled_tasks.TaskExecutionStore(tmp_path / "task_requests")
    exec_store.enqueue(scheduled_tasks.TaskExecutionRequest(id="r1", request_type="scheduled"))
    assert exec_store.maybe_reload() is True
    assert any(path.name == "r1.json" for path in sig_calls)


def test_resolve_session_id_target_monkeypatch_reaches_enqueue_session_callback(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    fake_target = scheduled_tasks.ResolvedSessionIdTarget(
        session_id="ses_target",
        session_key=scheduled_tasks.ParsedSessionKey(
            platform="avibe",
            scope_type="project",
            scope_id="proj_1",
        ),
        agent_backend="vibey",
        agent_variant="vibey",
        native_session_id="native_1",
        agent_name="vibey",
        agent_id="agent_1",
    )
    resolved_ids: list[str] = []

    def _fake_resolve(session_id: str, **_kwargs):
        resolved_ids.append(session_id)
        return fake_target

    monkeypatch.setattr(scheduled_tasks, "resolve_session_id_target", _fake_resolve)

    exec_store = scheduled_tasks.TaskExecutionStore(tmp_path / "task_requests")
    queued = scheduled_tasks.enqueue_session_callback(
        exec_store,
        session_id="ses_target",
        message="callback body",
        source_actor="test",
    )
    assert queued is not None
    assert resolved_ids == ["ses_target"]
    assert queued.session_id == "ses_target"
    assert queued.agent_name == "vibey"


def test_paths_monkeypatch_on_scheduled_tasks_reaches_resolve_session_id_target(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    seen_db_paths: list[Path] = []
    sentinel_db = tmp_path / "custom.sqlite"

    monkeypatch.setattr(
        scheduled_tasks,
        "paths",
        SimpleNamespace(get_sqlite_state_path=lambda: sentinel_db),
    )

    def _fake_create_engine(db_path: Path, **_kwargs):
        seen_db_paths.append(db_path)
        raise RuntimeError("sentinel reached")

    monkeypatch.setattr(scheduled_tasks, "create_sqlite_engine", _fake_create_engine)

    with pytest.raises(RuntimeError, match="sentinel reached"):
        scheduled_tasks.resolve_session_id_target("ses_any")

    assert seen_db_paths == [sentinel_db]
