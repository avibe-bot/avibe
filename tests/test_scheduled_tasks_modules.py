"""Contract tests for the extracted ``core.scheduled_tasks`` modules.

Protects three invariants across the Wave C PR-3 modularization:
1. Standalone importability with zero circular imports and zero reverse
   dependency on ``core.scheduled_tasks`` (both at import time and while
   exercising the extracted models and stores).
2. Exact ``core.scheduled_tasks`` symbol and class identity parity for every
   pre-existing export used across the codebase and tests.
3. Direct owner-module behavior across ``ScheduledTaskStore``,
   ``TaskExecutionStore``, and ``scheduled_tasks_models`` resolvers.
"""

from __future__ import annotations

import importlib
import os
import subprocess
import sys
from pathlib import Path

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


def test_extracted_stores_operate_without_importing_scheduled_tasks_facade(tmp_path: Path) -> None:
    env = {**os.environ, "PYTHONPATH": str(_repo_root())}
    script = (
        "import sys\n"
        "from pathlib import Path\n"
        "from core.scheduled_tasks_models import ScheduledTask, TaskExecutionRequest, parse_session_key\n"
        "from core.scheduled_tasks_store import ScheduledTaskStore\n"
        "from core.task_execution_store import TaskExecutionStore\n"
        f"root = Path({str(tmp_path)!r})\n"
        "parsed = parse_session_key('slack::channel::C1::thread::1.2')\n"
        "assert parsed.thread_id == '1.2'\n"
        "task_store = ScheduledTaskStore(root / 'scheduled_tasks.json')\n"
        "task = ScheduledTask(id='t1', name='n', session_key='slack::channel::C1', prompt='hi', schedule_type='cron', cron='0 * * * *')\n"
        "task_store.upsert_task(task)\n"
        "assert task_store.get_task('t1') is not None\n"
        "exec_store = TaskExecutionStore(root / 'task_requests')\n"
        "req = exec_store.enqueue(TaskExecutionRequest(id='r1', request_type='scheduled', task_id='t1'))\n"
        "claimed = exec_store.claim(req.id)\n"
        "assert claimed is not None\n"
        "assert exec_store.complete(claimed, ok=True) == 'succeeded'\n"
        "assert 'core.scheduled_tasks' not in sys.modules\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(_repo_root()),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"standalone store exercise failed:\n{proc.stderr}"


def test_scheduled_tasks_reexports_preserve_exact_identity() -> None:
    for symbol in REEXPORTED_MODEL_SYMBOLS:
        assert hasattr(scheduled_tasks, symbol), f"missing {symbol} on core.scheduled_tasks"
        assert getattr(scheduled_tasks, symbol) is getattr(scheduled_tasks_models, symbol), (
            f"core.scheduled_tasks.{symbol} diverged from core.scheduled_tasks_models.{symbol}"
        )

    assert scheduled_tasks.ScheduledTaskStore is scheduled_tasks_store.ScheduledTaskStore
    assert scheduled_tasks.TaskExecutionStore is task_execution_store.TaskExecutionStore
    assert importlib.import_module("core.scheduled_tasks").ScheduledTaskService is scheduled_tasks.ScheduledTaskService


def test_owner_module_callback_and_store_roundtrip(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    fake_target = scheduled_tasks_models.ResolvedSessionIdTarget(
        session_id="ses_target",
        session_key=scheduled_tasks_models.ParsedSessionKey(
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
    monkeypatch.setattr(
        scheduled_tasks_models,
        "resolve_session_id_target",
        lambda _session_id, **_kwargs: fake_target,
    )

    exec_store = task_execution_store.TaskExecutionStore(tmp_path / "task_requests")
    queued = scheduled_tasks_models.enqueue_session_callback(
        exec_store,
        session_id="ses_target",
        message="callback body",
        source_actor="test",
    )
    assert queued is not None
    assert queued.session_id == "ses_target"
    assert queued.agent_name == "vibey"
    assert queued.source_kind == "callback"
