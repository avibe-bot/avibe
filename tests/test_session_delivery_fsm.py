from __future__ import annotations

import asyncio
import gc
import json
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager, closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest
from sqlalchemy import select, update

from core.services.agent_steering import SteerOutcome, result as steer_result
from core.services.dispatch import TurnDispatchOutcome
from core.native_dispatch_phase import (
    DISPATCH_PHASE_ATTEMPTING,
    DISPATCH_PHASE_PREWRITE,
    claim_prewrite_stop_receipt,
    mark_prewrite_input_retired,
    mark_prewrite_recovery_required,
    prewrite_user_stop_requested,
    set_dispatch_phase,
)
from core.run_settlement import (
    SETTLED_BY_BACKEND_REFRESH,
    SETTLED_BY_NO_TERMINAL_RESULT,
    SETTLED_BY_RESTARTED,
    SETTLED_BY_STOPPED,
    SETTLED_BY_TERMINAL_RESULT,
)
from core.processing_indicator import INTERRUPTED_REACTION_EMOJI
from core.runtime_activation import (
    RuntimeActivationRegistry,
    RuntimeActivationResolution,
)
from core.session_turns import (
    SCHEDULED_PROVENANCE_KEY,
    SOURCE_SCHEDULED,
    DeliveryRequest,
    DeliveryResult,
    SessionTurnManager,
    Turn,
    _collect_delivery_segment,
    _scheduled_merge_key,
    _segment_dispatch_text,
)
from core.agent_input import AgentInputMetadata, RoomInputEntry, harness_source
from core.handlers.message_handler import MessageHandler
from core.message_context import TERMINAL_COMMIT_KEY, resolve_turn_sink_key
from modules.agents.service import AgentService
from modules.im import MessageContext
from modules.im.base import FileAttachment
from storage import message_deliveries as delivery_store
from storage import messages_service
from storage import workbench_sessions_service
from storage.db import create_sqlite_engine
from storage.models import (
    agent_events,
    agent_runs,
    agent_sessions,
    media_objects,
    message_deliveries,
    messages,
    metadata,
    session_turns,
    show_session_events,
)


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


class _Controller:
    def __init__(self) -> None:
        self.command_handler = SimpleNamespace(handle_stop=AsyncMock(return_value=True))
        self.agent_service = SimpleNamespace(agents={}, _turn_gates={})
        self.config = SimpleNamespace(language="en")
        self.statuses: list[tuple[str, str]] = []

    @staticmethod
    def _session_id_from_context(context: MessageContext) -> str | None:
        return str((context.platform_specific or {}).get("workbench_session_id") or "") or None

    @staticmethod
    def resolve_agent_for_context(_context: MessageContext) -> str:
        return "codex"

    def set_agent_status(self, session_id: str, status: str) -> None:
        self.statuses.append((session_id, status))

    @staticmethod
    def _get_session_key(context: MessageContext) -> str:
        return f"avibe::{(context.platform_specific or {}).get('agent_session_id')}"


def _context(session_id: str = "ses_fsm") -> MessageContext:
    return MessageContext(
        user_id="user",
        channel_id=session_id,
        platform="avibe",
        platform_specific={
            "workbench_session_id": session_id,
            "agent_session_id": session_id,
            "agent_session_target": {
                "id": session_id,
                "agent_backend": "codex",
            },
        },
    )


def _complete_capture_admission(context: MessageContext) -> None:
    """Guard that durable dispatch carries no lifecycle state in its JSON bag."""

    payload = context.platform_specific or {}
    assert "_turn_lifecycle_admission" not in payload
    assert "_turn_lifecycle_snapshot" not in payload
    # Whose words these are and in which room, for the line above them.
    json.dumps(payload, default=lambda o: vars(o) if isinstance(o, RoomInputEntry) else json.JSONEncoder().default(o))


def _agentless_context(session_id: str = "ses_fsm") -> MessageContext:
    return MessageContext(
        user_id="user",
        channel_id=session_id,
        platform="avibe",
        platform_specific={
            "workbench_session_id": session_id,
            "agent_session_id": session_id,
            "agent_session_target": {
                "id": session_id,
                "agent_id": None,
                "agent_name": None,
                "agent_backend": "",
                "agent_variant": "default",
            },
        },
    )


def _seed_session(engine, session_id: str = "ses_fsm") -> None:
    now = "2026-08-01T00:00:00+00:00"
    with engine.begin() as conn:
        conn.execute(
            agent_sessions.insert().values(
                id=session_id,
                scope_id=None,
                agent_id=None,
                agent_name="codex",
                agent_backend="codex",
                agent_variant="codex",
                model=None,
                reasoning_effort=None,
                session_anchor=session_id,
                workdir="/tmp",
                native_session_id="",
                title=None,
                status="active",
                visibility="foreground",
                pinned=0,
                agent_status="idle",
                metadata_json="{}",
                created_at=now,
                updated_at=now,
                last_active_at=now,
            )
        )


@pytest.fixture(scope="module")
def _fsm_schema_template(tmp_path_factory):
    path = tmp_path_factory.mktemp("fsm-schema") / "empty.sqlite"
    engine = create_sqlite_engine(path)
    try:
        metadata.create_all(engine)
    finally:
        engine.dispose()
    with closing(sqlite3.connect(path)) as connection:
        connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    return path


@pytest.fixture
def managers(tmp_path: Path, sqlite_db_factory, _fsm_schema_template):
    db_path = sqlite_db_factory(tmp_path / "fsm.sqlite", template=_fsm_schema_template)
    engine_a = create_sqlite_engine(db_path)
    engine_b = create_sqlite_engine(db_path)
    _seed_session(engine_a)

    controller_a = _Controller()
    controller_b = _Controller()
    manager_a = SessionTurnManager(controller_a, build_context=_context)
    manager_b = SessionTurnManager(controller_b, build_context=_context)
    manager_a._engine = engine_a
    manager_b._engine = engine_b
    starts: list[tuple[str, str]] = []
    starts_lock = threading.Lock()

    async def fake_run(_session_id, _context_value, text, **kwargs):
        with starts_lock:
            starts.append((str(kwargs.get("logical_turn_id") or ""), text))
        _complete_capture_admission(_context_value)

    manager_a._run = fake_run
    manager_b._run = fake_run
    yield manager_a, manager_b, engine_a, engine_b, starts
    engine_a.dispose()
    engine_b.dispose()


def test_close_after_successor_probe_reads_durable_queue_and_owner(managers) -> None:
    manager, _other, engine, _engine_b, _starts = managers
    assert manager.has_close_after_successor("ses_fsm", "completed-turn") is False

    timestamp = "2026-08-01T00:00:01+00:00"
    with engine.begin() as conn:
        conn.execute(
            message_deliveries.insert().values(
                id="queued-delivery",
                session_id="ses_fsm",
                priority="p3",
                state="queued",
                snapshot_sha256="snapshot",
                dispatch_sha256="dispatch",
                submitted_at=timestamp,
                updated_at=timestamp,
            )
        )
    assert manager.has_close_after_successor("ses_fsm", "completed-turn") is True

    with engine.begin() as conn:
        conn.execute(
            update(message_deliveries)
            .where(message_deliveries.c.id == "queued-delivery")
            .values(state="claimed", turn_id="successor-turn", turn_role="initial", turn_position=0)
        )
        conn.execute(
            session_turns.insert().values(
                id="successor-turn",
                session_id="ses_fsm",
                initial_delivery_id="queued-delivery",
                state="starting",
                backend="codex",
                start_attempt_id="attempt-1",
                dispatch_text="next",
                dispatch_sha256="dispatch",
                created_at=timestamp,
                updated_at=timestamp,
            )
        )
    assert manager.has_close_after_successor("ses_fsm", "completed-turn") is True
    assert manager.has_close_after_successor("ses_fsm", "successor-turn") is False


def test_fsm_template_matches_real_empty_metadata(tmp_path, _fsm_schema_template, sqlite_db_factory):
    reference = tmp_path / "reference.sqlite"
    engine = create_sqlite_engine(reference)
    try:
        metadata.create_all(engine)
        with engine.connect() as connection:
            assert all(connection.execute(select(table)).first() is None for table in metadata.tables.values())
    finally:
        engine.dispose()
    copied = sqlite_db_factory(tmp_path / "copied.sqlite", template=_fsm_schema_template)
    with closing(sqlite3.connect(reference)) as fresh, closing(sqlite3.connect(copied)) as clone:
        assert list(fresh.iterdump()) == list(clone.iterdump())
        for pragma in ("journal_mode", "user_version", "application_id"):
            assert fresh.execute(f"PRAGMA {pragma}").fetchall() == clone.execute(f"PRAGMA {pragma}").fetchall()
        assert clone.execute("PRAGMA integrity_check").fetchone() == ("ok",)


def test_durable_binding_refresh_drops_a_native_the_session_switched_away_from() -> None:
    """A Delivery admitted before a backend switch carries the replaced native in its
    projections; the durable refresh must replace it with the row's, or the new
    backend's resume helpers would try to resume the old backend's conversation."""
    context = _context()
    context.platform_specific["agent_session_target"].update(
        {"agent_backend": "codex", "native_session_id": "claude-native"}
    )
    context.platform_specific["agent_run_target"] = {
        "agent_session_id": "ses_fsm",
        "agent_backend": "codex",
        "native_session_id": "claude-native",
    }
    binding = {"id": "ses_fsm", "agent_backend": "codex", "agent_variant": "codex", "native_session_id": ""}

    assert SessionTurnManager._binding_projection_is_stale(context, binding)
    SessionTurnManager._apply_session_binding_to_context(context, binding)
    assert context.platform_specific["agent_session_target"]["native_session_id"] == ""
    assert context.platform_specific["agent_run_target"]["native_session_id"] == ""


@pytest.mark.anyio
async def test_native_start_receipt_accepts_the_handoff_its_turn_carried(managers) -> None:
    """A backend switch's handoff is accepted in the native-start receipt transaction of
    the turn that carried it; the rest of the session metadata is kept. The row is
    not bound yet (Claude reports acceptance before its init binds the id), so the
    marker stays, flagged accepted, for the bind to spend."""
    from core.session_handoff import BACKEND_HANDOFF_TURN_KEY
    from storage.agent_session_rows import pending_backend_handoff

    manager, _other, engine, _engine_b, _starts = managers
    with engine.begin() as conn:
        conn.execute(
            update(agent_sessions)
            .where(agent_sessions.c.id == "ses_fsm")
            .values(metadata_json=json.dumps({"keep": 1, "backend_handoff": {"id": "switch-1"}}))
        )

    def metadata() -> dict:
        with engine.connect() as conn:
            return json.loads(
                conn.execute(
                    select(agent_sessions.c.metadata_json).where(agent_sessions.c.id == "ses_fsm")
                ).scalar_one()
            )

    context = _context()
    admitted = await manager.deliver(
        DeliveryRequest(session_id="ses_fsm", priority="p3", content="next"),
        context=context,
    )
    assert admitted.turn_id
    assert pending_backend_handoff(metadata()) is not None
    context.platform_specific["turn_token"] = admitted.turn_id
    context.platform_specific[BACKEND_HANDOFF_TURN_KEY] = "switch-1"
    manager._active_identity = lambda _backend, _session_id, logical_id: (logical_id, f"native-{logical_id}")
    manager.on_native_start(
        context,
        backend="codex",
        runtime_key=f"runtime-key-{admitted.turn_id}",
        runtime_turn_id=f"runtime-{admitted.turn_id}",
    )
    assert metadata() == {"keep": 1, "backend_handoff": {"id": "switch-1", "accepted": True}}


@pytest.mark.anyio
async def test_session_lifecycle_invalidates_snapshot_after_operation(managers) -> None:
    manager, _other, _engine, _engine_b, _starts = managers
    snapshot = manager.snapshot_session_lifecycle("ses_fsm")

    async def lifecycle_operation() -> str:
        assert manager.session_lifecycle_snapshot_matches("ses_fsm", snapshot)
        return "reset"

    assert await manager.run_session_lifecycle(
        "ses_fsm",
        lifecycle_operation,
    ) == "reset"
    assert not manager.session_lifecycle_snapshot_matches("ses_fsm", snapshot)


@pytest.mark.anyio
async def _activate(
    manager: SessionTurnManager,
    *,
    text: str = "primary",
    priority: str = "p3",
) -> tuple[str, MessageContext]:
    context = _context()
    admitted = await manager.deliver(
        DeliveryRequest(session_id="ses_fsm", priority=priority, content=text),
        context=context,
    )
    assert admitted.turn_id
    turn_id = admitted.turn_id
    context.platform_specific["turn_token"] = turn_id
    context.platform_specific["agent_runtime_turn_token"] = f"runtime-{turn_id}"
    manager._active_identity = lambda _backend, _session_id, logical_id: (
        logical_id,
        f"native-{logical_id}",
    )
    manager.on_native_start(
        context,
        backend="codex",
        runtime_key=f"runtime-key-{turn_id}",
        runtime_turn_id=f"runtime-{turn_id}",
    )
    return turn_id, context


def _written_evidence(turn) -> dict:
    """A Turn's terminal evidence, without the receipt-eligibility mark every end carries."""
    evidence = json.loads(turn["terminal_evidence_json"])
    assert evidence.pop("delegation_receipt_eligible") is True
    return evidence


def _rows(engine) -> list[dict]:
    with engine.connect() as conn:
        return [
            dict(row)
            for row in conn.execute(
                select(message_deliveries).order_by(
                    message_deliveries.c.submitted_at,
                    message_deliveries.c.id,
                )
            ).mappings()
        ]


def _row(engine, delivery_id: str) -> dict:
    with engine.connect() as conn:
        row = delivery_store.get_delivery(conn, delivery_id)
    assert row is not None
    return row


def _configure_activation_owner(
    manager: SessionTurnManager,
    registry: RuntimeActivationRegistry,
    identity,
) -> None:
    manager.controller.runtime_activation = registry
    manager.controller.agent_service.activation_registry = registry
    manager.controller.agent_service.runtime_activation_identity_for_session_binding = (
        lambda _backend, **_binding: RuntimeActivationResolution(
            authoritative=True,
            identity=identity,
        )
    )


def test_hfr_137_opencode_turn_claim_that_loses_to_cleanup_during_write_is_compensated(
    managers,
    monkeypatch,
) -> None:
    """HFR-137, #2655: an off-loop Turn claim never holds the activation boundary
    across SQLite I/O, so a shared-server cleanup that starts meanwhile retires
    the generation immediately instead of blocking the loop. When the claim lands,
    its post-commit confirm observes retirement, compensates the Turn back to
    queued, and starts nothing on the retired generation."""

    manager, _other, engine, engine_b, starts = managers
    with engine.begin() as conn:
        conn.execute(
            update(agent_sessions)
            .where(agent_sessions.c.id == "ses_fsm")
            .values(agent_backend="opencode", agent_variant="opencode")
        )
    registry = RuntimeActivationRegistry()
    identity = registry.attach("opencode", "http://127.0.0.1:4096")
    _configure_activation_owner(manager, registry, identity)
    claim_entered = threading.Event()
    allow_claim = threading.Event()
    retired: list[bool] = []
    delivered: list = []
    original_claim = delivery_store.claim_start_batch

    def claim_with_barrier(*args, **kwargs):
        result = original_claim(*args, **kwargs)
        claim_entered.set()
        assert allow_claim.wait(timeout=2)
        return result

    monkeypatch.setattr(delivery_store, "claim_start_batch", claim_with_barrier)

    def admit() -> None:
        delivered.append(
            asyncio.run(
                manager.deliver(
                    DeliveryRequest(
                        session_id="ses_fsm",
                        priority="p3",
                        content="OpenCode prompt",
                    ),
                    context=_context(),
                )
            )
        )

    def retire() -> None:
        def final_predicate() -> bool:
            with engine_b.connect() as conn:
                return delivery_store.active_turn(conn, "ses_fsm") is None

        retired.append(registry.retire_if_current(identity, final_predicate))

    admission_thread = threading.Thread(target=admit)
    retirement_thread = threading.Thread(target=retire)
    admission_thread.start()
    assert claim_entered.wait(timeout=2)
    retirement_thread.start()
    # Cleanup retires immediately without waiting for the off-loop write.
    retirement_thread.join(timeout=2)
    assert not retirement_thread.is_alive()
    assert retired == [True]

    allow_claim.set()
    admission_thread.join(timeout=2)
    assert not admission_thread.is_alive()

    assert delivered[0].state == "queued"
    assert delivered[0].turn_id is None
    assert starts == []
    with engine.connect() as conn:
        assert delivery_store.active_turn(conn, "ses_fsm") is None
    rows = _rows(engine)
    assert len(rows) == 1
    assert rows[0]["state"] == "queued"
    assert rows[0]["turn_id"] is None


def test_hfr_137_opencode_turn_claim_that_loses_to_idle_cleanup_wakes_on_fresh_generation(
    managers,
    monkeypatch,
) -> None:
    """HFR-137: when idle cleanup retires AND evicts the shared-server generation during
    an off-loop commit, the losing claim compensates off the retired generation and
    immediately wakes via drain_delivery_queue on a fresh generation instead of staying queued."""

    manager, _other, engine, engine_b, starts = managers
    with engine.begin() as conn:
        conn.execute(
            update(agent_sessions)
            .where(agent_sessions.c.id == "ses_fsm")
            .values(agent_backend="opencode", agent_variant="opencode")
        )
    registry = RuntimeActivationRegistry()
    identity = registry.attach("opencode", "http://127.0.0.1:4096")
    current_identity = [identity]
    manager.controller.runtime_activation = registry
    manager.controller.agent_service.activation_registry = registry
    manager.controller.agent_service.runtime_activation_identity_for_session_binding = (
        lambda _backend, **_binding: RuntimeActivationResolution(
            authoritative=True,
            identity=current_identity[0],
        )
    )
    claim_entered = threading.Event()
    allow_claim = threading.Event()
    retired: list[bool] = []
    delivered: list = []
    claimed_turn_ids: list[str] = []
    original_claim = delivery_store.claim_start_batch
    paused_once = False

    def claim_with_barrier(*args, **kwargs):
        nonlocal paused_once
        result = original_claim(*args, **kwargs)
        if result is not None and "turn" in result:
            claimed_turn_ids.append(str(result["turn"]["id"]))
        if not paused_once:
            paused_once = True
            claim_entered.set()
            assert allow_claim.wait(timeout=2)
        return result

    monkeypatch.setattr(delivery_store, "claim_start_batch", claim_with_barrier)

    def admit() -> None:
        delivered.append(
            asyncio.run(
                manager.deliver(
                    DeliveryRequest(
                        session_id="ses_fsm",
                        priority="p3",
                        content="OpenCode prompt",
                    ),
                    context=_context(),
                )
            )
        )

    def retire() -> None:
        def final_predicate() -> bool:
            with engine_b.connect() as conn:
                return delivery_store.active_turn(conn, "ses_fsm") is None

        if registry.retire_if_current(identity, final_predicate):
            current_identity[0] = None
            retired.append(True)
        else:
            retired.append(False)

    admission_thread = threading.Thread(target=admit)
    retirement_thread = threading.Thread(target=retire)
    admission_thread.start()
    assert claim_entered.wait(timeout=2)
    retirement_thread.start()
    retirement_thread.join(timeout=2)
    assert not retirement_thread.is_alive()
    assert retired == [True]

    allow_claim.set()
    admission_thread.join(timeout=2)
    assert not admission_thread.is_alive()

    assert len(claimed_turn_ids) == 2
    retired_turn_id, fresh_turn_id = claimed_turn_ids
    assert retired_turn_id != fresh_turn_id
    assert delivered[0].state == "claimed"
    assert delivered[0].turn_id == fresh_turn_id
    assert starts == [(fresh_turn_id, "OpenCode prompt")]
    with engine.connect() as conn:
        retired_turn = delivery_store.get_turn(conn, retired_turn_id)
        active = delivery_store.active_turn(conn, "ses_fsm")
    assert retired_turn is not None and retired_turn["state"] == "terminal"
    assert active is not None and active["id"] == fresh_turn_id


def test_hfr_137_opencode_turn_claim_confirmed_before_cleanup_blocks_retirement(
    managers,
) -> None:
    """HFR-137, #2655: a Turn claim confirmed while its generation is live stands,
    so a subsequent graceful shared-server cleanup sees the active Turn and declines."""

    manager, _other, engine, engine_b, starts = managers
    with engine.begin() as conn:
        conn.execute(
            update(agent_sessions)
            .where(agent_sessions.c.id == "ses_fsm")
            .values(agent_backend="opencode", agent_variant="opencode")
        )
    registry = RuntimeActivationRegistry()
    identity = registry.attach("opencode", "http://127.0.0.1:4096")
    _configure_activation_owner(manager, registry, identity)

    delivered = asyncio.run(
        manager.deliver(
            DeliveryRequest(
                session_id="ses_fsm",
                priority="p3",
                content="OpenCode prompt",
            ),
            context=_context(),
        )
    )

    def final_predicate() -> bool:
        with engine_b.connect() as conn:
            return delivery_store.active_turn(conn, "ses_fsm") is None

    assert registry.retire_if_current(identity, final_predicate) is False
    assert delivered.state == "claimed"
    assert starts == [(delivered.turn_id, "OpenCode prompt")]


def test_hfr_137_opencode_cleanup_first_preserves_queued_turn_owner(
    managers,
) -> None:
    """HFR-137: a retired shared server cannot consume a queued Turn owner."""

    manager, _other, engine, _engine_b, starts = managers
    with engine.begin() as conn:
        conn.execute(
            update(agent_sessions)
            .where(agent_sessions.c.id == "ses_fsm")
            .values(agent_backend="opencode", agent_variant="opencode")
        )
    registry = RuntimeActivationRegistry()
    identity = registry.attach("opencode", "http://127.0.0.1:4096")
    _configure_activation_owner(manager, registry, identity)
    predicate_entered = threading.Event()
    allow_cleanup = threading.Event()
    delivery_started = threading.Event()
    retired: list[bool] = []
    delivered: list = []

    def retire() -> None:
        def final_predicate() -> bool:
            predicate_entered.set()
            assert allow_cleanup.wait(timeout=2)
            return True

        retired.append(registry.retire_if_current(identity, final_predicate))

    def admit() -> None:
        delivery_started.set()
        delivered.append(
            asyncio.run(
                manager.deliver(
                    DeliveryRequest(
                        session_id="ses_fsm",
                        priority="p3",
                        content="queued after cleanup",
                    ),
                    context=_context(),
                )
            )
        )

    retirement_thread = threading.Thread(target=retire)
    admission_thread = threading.Thread(target=admit)
    retirement_thread.start()
    assert predicate_entered.wait(timeout=2)
    admission_thread.start()
    assert delivery_started.wait(timeout=2)
    allow_cleanup.set()
    retirement_thread.join(timeout=2)
    admission_thread.join(timeout=2)

    assert not retirement_thread.is_alive()
    assert not admission_thread.is_alive()
    assert retired == [True]
    assert delivered[0].state == "queued"
    assert delivered[0].turn_id is None
    assert starts == []
    rows = _rows(engine)
    assert len(rows) == 1
    assert rows[0]["state"] == "queued"
    assert rows[0]["turn_id"] is None


def test_hfr_137_turn_claim_rechecks_exact_durable_binding(managers) -> None:
    """HFR-137: rebind between observation and commit keeps input queued."""

    manager, _other, engine, engine_b, starts = managers
    registry = RuntimeActivationRegistry()
    identity = registry.attach("codex", "/tmp")
    manager.controller.runtime_activation = registry
    manager.controller.agent_service.activation_registry = registry

    def rebind_before_boundary(_backend, **_binding):
        with engine_b.begin() as conn:
            conn.execute(
                update(agent_sessions)
                .where(agent_sessions.c.id == "ses_fsm")
                .values(session_anchor="ses_rebound")
            )
        return RuntimeActivationResolution(authoritative=True, identity=identity)

    manager.controller.agent_service.runtime_activation_identity_for_session_binding = (
        rebind_before_boundary
    )

    delivered = asyncio.run(
        manager.deliver(
            DeliveryRequest(
                session_id="ses_fsm",
                priority="p3",
                content="must follow the rebound Session",
            ),
            context=_context(),
        )
    )

    assert delivered.state == "queued"
    assert delivered.turn_id is None
    assert starts == []
    assert _rows(engine)[0]["state"] == "queued"


def test_hfr_137_cleanup_first_preserves_waiting_replacement_owner(managers) -> None:
    """HFR-137: waiting -> starting also rejects a retired exact generation."""

    manager, _other, engine, _engine_b, _starts = managers
    registry = RuntimeActivationRegistry()
    identity = registry.attach("codex", "/tmp")
    _configure_activation_owner(manager, registry, identity)
    active_turn_id, _context_value = asyncio.run(_activate(manager))
    replacement = asyncio.run(
        manager.deliver(
            DeliveryRequest(
                session_id="ses_fsm",
                priority="p0",
                content="replacement",
            ),
            context=_context(),
        )
    )
    assert replacement.delivery_id
    with engine.begin() as conn:
        active = delivery_store.get_turn(conn, active_turn_id)
        successor_id = str(active["control_successor_turn_id"])
        settled = manager._write_terminal_snapshot(
            conn,
            active_turn_id,
            outcome="completed",
            settled_by="native_terminal",
            evidence_kind="native_terminal",
        )
        assert settled["changed"]
    assert registry.retire_if_current(identity, lambda: True)

    resumed = asyncio.run(
        manager._resume_linked_control_successor("ses_fsm", active_turn_id)
    )

    assert resumed is None
    with engine.connect() as conn:
        successor = delivery_store.get_turn(conn, successor_id)
        delivery = delivery_store.get_delivery(conn, str(replacement.delivery_id))
        predecessor = delivery_store.get_turn(conn, active_turn_id)
    assert successor is not None and successor["state"] == "waiting"
    assert delivery is not None and delivery["state"] == "interrupt_waiting"
    assert predecessor is not None and predecessor["control_state"] != "settled"


def test_fifo_segment_starts_one_turn_and_materializes_one_merged_message(managers) -> None:
    manager, _other, engine, _engine_b, starts = managers
    active_turn_id, _ = asyncio.run(_activate(manager, text="active"))
    queued = [
        asyncio.run(
            manager.deliver(
                DeliveryRequest(
                    session_id="ses_fsm",
                    priority="p3",
                    content=text,
                    metadata={"_web_push_user_key": user_key},
                ),
                context=_context(),
            )
        )
        for text, user_key in (
            ("queued A", "remote:user-a"),
            ("queued B", "remote:user-b"),
        )
    ]

    assert asyncio.run(manager.terminalize_turn(active_turn_id))
    queued_starts = [(turn_id, text) for turn_id, text in starts if turn_id != active_turn_id]
    assert len(queued_starts) == 1
    turn_id, dispatch_text = queued_starts[0]
    assert dispatch_text == "queued A\nqueued B"

    claimed = [_row(engine, str(item.delivery_id)) for item in queued]
    assert [row["turn_id"] for row in claimed] == [turn_id, turn_id]
    assert [row["turn_role"] for row in claimed] == ["initial", "initial"]
    assert [row["turn_position"] for row in claimed] == [0, 1]
    assert [row["state"] for row in claimed] == ["claimed", "claimed"]
    assert all(row["current_attempt_id"] is None for row in claimed)

    context = _context()
    context.platform_specific["turn_token"] = turn_id
    context.platform_specific["agent_runtime_turn_token"] = f"runtime-{turn_id}"
    manager._active_identity = lambda _backend, _session_id, logical_id: (
        logical_id,
        f"native-{logical_id}",
    )
    manager.on_native_start(
        context,
        backend="codex",
        runtime_key=f"runtime-key-{turn_id}",
        runtime_turn_id=f"runtime-{turn_id}",
    )

    accepted = [_row(engine, str(item.delivery_id)) for item in queued]
    assert accepted[0]["message_id"] == accepted[1]["message_id"]
    assert accepted[0]["message_id"] is not None
    with engine.connect() as conn:
        stored = conn.execute(
            select(messages).where(messages.c.id == accepted[0]["message_id"])
        ).mappings().one()
        merged_rows = conn.execute(
            select(messages.c.id).where(
                messages.c.session_id == "ses_fsm",
                messages.c.content_text.in_(("queued A", "queued B", "queued A\nqueued B")),
            )
        ).all()
        assert merged_rows == [(accepted[0]["message_id"],)]
    assert stored["content_text"] == "queued A\nqueued B"
    assert json.loads(stored["metadata_json"])["_web_push_user_keys"] == [
        "remote:user-a",
        "remote:user-b",
    ]
    assert stored["created_at"] == messages_service.canonical_message_timestamp(
        accepted[0]["submitted_at"]
    )
    assert stored["delivered_at"] == accepted[0]["materialized_at"]


@pytest.mark.usefixtures("the_old_way")
def test_fifo_segment_never_mixes_dictated_and_typed_inputs(managers) -> None:
    """A batch is dictated or typed, never both: each Turn's input says how its words were entered, and a
    merged Message keeps the voice mark only for words that were spoken."""
    from core.agent_input import VOICE_HOW
    from core.handlers.message_handler import MessageHandler

    manager, _other, engine, _engine_b, starts = managers
    active_turn_id, _ = asyncio.run(_activate(manager, text="active"))
    queued = [
        asyncio.run(
            manager.deliver(
                DeliveryRequest(
                    session_id="ses_fsm", priority="p3", content=text, author_id="remote:alice",
                    message_kind="original", metadata=metadata,
                ),
                context=_context(),
            )
        )
        for text, metadata in (
            ("spoken one", {"input": "voice"}),
            ("spoken two", {"input": "voice"}),
            ("typed three", None),
            ("typed four", {}),
            ("spoken five", {"input": "voice"}),
        )
    ]
    handler = SimpleNamespace(_input_user_name=AsyncMock(return_value="Alice"))
    config = SimpleNamespace(include_time_info=False, include_user_info=True)

    rendered_inputs: list[str] = []

    def rendered(turn_id: str) -> str:
        """The Turn's input as a backend renders it, from its claimed Deliveries, as its start hydrates them."""
        rows = [_row(engine, str(item.delivery_id)) for item in queued]
        batch = [row for row in rows if row["turn_id"] == turn_id]
        context = _context()
        manager._hydrate_delivery_batch_context(context, batch)
        metadata = asyncio.run(MessageHandler.prepare_input_metadata(handler, context, human=True))
        text = next(text for started, text in starts if started == turn_id)
        rendered_inputs.append(metadata.render(text, config))
        return rendered_inputs[-1]

    manager._active_identity = lambda _backend, _session_id, logical_id: (logical_id, f"native-{logical_id}")

    def native_start(turn_id: str) -> None:
        context = _context()
        context.platform_specific["turn_token"] = turn_id
        context.platform_specific["agent_runtime_turn_token"] = f"runtime-{turn_id}"
        manager.on_native_start(
            context, backend="codex", runtime_key=f"runtime-key-{turn_id}", runtime_turn_id=f"runtime-{turn_id}",
        )

    turns: list[str] = []
    previous = active_turn_id
    for _ in range(3):
        assert asyncio.run(manager.terminalize_turn(previous))
        previous = next(turn_id for turn_id, _text in starts if turn_id not in {active_turn_id, *turns})
        turns.append(previous)
        assert rendered(previous)
        native_start(previous)

    assert [next(text for started, text in starts if started == turn_id) for turn_id in turns] == [
        "spoken one\nspoken two", "typed three\ntyped four", "spoken five",
    ]
    assert rendered_inputs == [
        f"[Input: voice, from \"Alice\" <remote:alice>]\n{VOICE_HOW}\nspoken one\nspoken two",
        "[Input: from \"Alice\" <remote:alice>]\ntyped three\ntyped four",
        f"[Input: voice, from \"Alice\" <remote:alice>]\n{VOICE_HOW}\nspoken five",
    ]

    with engine.connect() as conn:
        merged = conn.execute(
            select(messages).where(messages.c.id == _row(engine, str(queued[0].delivery_id))["message_id"])
        ).mappings().one()
    assert merged["content_text"] == "spoken one\nspoken two"
    assert json.loads(merged["metadata_json"])["input"] == "voice"


def test_fifo_segment_merges_only_one_authenticated_author(managers) -> None:
    manager, _other, engine, _engine_b, starts = managers
    active_turn_id, _ = asyncio.run(_activate(manager, text="active"))
    queued = [
        asyncio.run(
            manager.deliver(
                DeliveryRequest(
                    session_id="ses_fsm",
                    priority="p3",
                    content=text,
                    author_id=user_id,
                    message_kind="original",
                ),
                context=_context(),
            )
        )
        for text, user_id in (
            ("alice one", "remote:alice"),
            ("alice two", "remote:alice"),
            ("bob one", "remote:bob"),
        )
    ]

    assert asyncio.run(manager.terminalize_turn(active_turn_id))
    queued_starts = [(turn_id, text) for turn_id, text in starts if turn_id != active_turn_id]
    assert len(queued_starts) == 1
    alice_turn_id, dispatch_text = queued_starts[0]
    assert dispatch_text == "alice one\nalice two"

    first, second, third = [_row(engine, str(item.delivery_id)) for item in queued]
    assert first["turn_id"] == alice_turn_id
    assert second["turn_id"] == alice_turn_id
    assert third["turn_id"] is None
    assert third["state"] == "queued"


def test_fifo_segment_does_not_merge_different_message_authors(managers) -> None:
    manager, _other, engine, _engine_b, starts = managers
    active_turn_id, _ = asyncio.run(_activate(manager, text="active"))
    queued = [
        asyncio.run(
            manager.deliver(
                DeliveryRequest(
                    session_id="ses_fsm",
                    priority="p3",
                    content=text,
                    author_id=author_id,
                    author_name=author_name,
                ),
                context=_context(),
            )
        )
        for text, author_id, author_name in (
            ("from Alice", "remote:alice", "Alice"),
            ("from Bob", "remote:bob", "Bob"),
        )
    ]

    assert asyncio.run(manager.terminalize_turn(active_turn_id))
    queued_starts = [(turn_id, text) for turn_id, text in starts if turn_id != active_turn_id]
    assert len(queued_starts) == 1
    alice_turn_id, dispatch_text = queued_starts[0]
    assert dispatch_text == "from Alice"

    alice = _row(engine, str(queued[0].delivery_id))
    bob = _row(engine, str(queued[1].delivery_id))
    assert alice["turn_id"] == alice_turn_id
    assert alice["state"] == "claimed"
    assert bob["turn_id"] is None
    assert bob["state"] == "queued"


def test_core_message_kind_separates_original_and_quick_reply_segments() -> None:
    common = {
        "scope_id": "scope",
        "platform": "avibe",
        "author": "user",
        "type": "user",
        "source": "user",
        "author_id": "remote:alice",
        "author_name": "Alice",
        "parent_native_message_id": None,
        "metadata": {},
    }
    original = {**common, "message_kind": "original"}
    quick_reply = {**common, "message_kind": "quick_reply"}

    assert _collect_delivery_segment([original, quick_reply]) == [original]


def test_scheduled_segment_key_keeps_source_sessions_separate() -> None:
    def row(source_session_id: str) -> dict:
        return {
            "source": "harness",
            "metadata": {
                SCHEDULED_PROVENANCE_KEY: {
                    "platform_specific": {
                        "task_trigger_kind": "agent_run",
                        "source_session_id": source_session_id,
                    }
                }
            }
        }

    assert _scheduled_merge_key(row("source-a")) != _scheduled_merge_key(row("source-b"))
    assert _scheduled_merge_key(row("source-a")) == _scheduled_merge_key(row("source-a"))

    agent_row = row("")
    agent_row["metadata"][SCHEDULED_PROVENANCE_KEY]["platform_specific"].update(
        {"source_kind": "agent", "source_actor": "source-agent-a"}
    )
    other_agent_row = row("")
    other_agent_row["metadata"][SCHEDULED_PROVENANCE_KEY]["platform_specific"].update(
        {"source_kind": "agent", "source_actor": "source-agent-b"}
    )
    assert _scheduled_merge_key(agent_row) != _scheduled_merge_key(other_agent_row)


@pytest.mark.parametrize("scheduled", [False, True])
def test_segment_dispatch_format_is_independent_of_delivery_projection(managers, scheduled):
    manager, _other, engine, _engine_b, _starts = managers
    asyncio.run(_activate(manager))
    deliveries = []
    for text in ("first", "second"):
        request = DeliveryRequest(
            session_id="ses_fsm", priority="p3", content=text,
            source="harness" if scheduled else "user",
            metadata={SCHEDULED_PROVENANCE_KEY: {"platform_specific": {
                "task_trigger_kind": "agent_run", "source_session_id": "source-session",
            }}} if scheduled else {},
        )
        result = asyncio.run(manager.deliver(request, context=_context()))
        deliveries.append(_row(engine, result.delivery_id))
    expected = "first\n\n---\n\nsecond" if scheduled else "first\nsecond"
    assert _segment_dispatch_text(deliveries) == expected
    assert _segment_dispatch_text([delivery_store.delivery_payload(row) for row in deliveries]) == expected


def test_fifo_scheduled_segment_does_not_merge_different_source_sessions(managers) -> None:
    manager, _other, engine, _engine_b, starts = managers
    active_turn_id, _ = asyncio.run(_activate(manager, text="active"))

    def scheduled_request(text: str, source_session_id: str) -> DeliveryRequest:
        return DeliveryRequest(
            session_id="ses_fsm",
            priority="p3",
            content=text,
            source="harness",
            author="harness",
            message_type="harness",
            metadata={
                SCHEDULED_PROVENANCE_KEY: {
                    "platform_specific": {
                        "task_trigger_kind": "agent_run",
                        "source_session_id": source_session_id,
                    }
                }
            },
        )

    queued = [
        asyncio.run(manager.deliver(scheduled_request(text, source), context=_context()))
        for text, source in (("callback A", "source-a"), ("callback B", "source-b"))
    ]

    assert asyncio.run(manager.terminalize_turn(active_turn_id))
    queued_starts = [(turn_id, text) for turn_id, text in starts if turn_id != active_turn_id]
    assert len(queued_starts) == 1
    first_turn_id, dispatch_text = queued_starts[0]
    assert dispatch_text == "callback A"
    assert _row(engine, str(queued[0].delivery_id))["turn_id"] == first_turn_id
    assert _row(engine, str(queued[1].delivery_id))["turn_id"] is None


@pytest.mark.parametrize("first_is_report", [False, True])
def test_queued_owner_report_and_ordinary_prompt_start_separate_turns(managers, first_is_report):
    manager, _other, engine, _engine_b, starts = managers
    active, _ = asyncio.run(_activate(manager, text="active"))
    inputs = []
    for report in (first_is_report, not first_is_report):
        text = "private diagnostic" if report else "ordinary request"
        request = DeliveryRequest(
            session_id="ses_fsm", priority="p3", content=text,
            source="harness", author="harness", message_type="harness",
            metadata={SCHEDULED_PROVENANCE_KEY: {"platform_specific": {
                "task_trigger_kind": "agent_run", "source_kind": "harness_failure_report" if report else "cli",
            }}},
        )
        result = asyncio.run(manager.deliver(request, context=_context()))
        inputs.append((text, result.delivery_id))

    assert asyncio.run(manager.terminalize_turn(active))
    assert [text for turn, text in starts if turn != active] == [inputs[0][0]]
    assert _row(engine, inputs[1][1])["state"] == "queued"
    first_turn = _row(engine, inputs[0][1])["turn_id"]
    context = _context()
    context.platform_specific.update(turn_token=first_turn, agent_runtime_turn_token=f"runtime-{first_turn}")
    manager.on_native_start(context, backend="codex", runtime_key=f"key-{first_turn}", runtime_turn_id=f"runtime-{first_turn}")
    assert asyncio.run(manager.terminalize_turn(first_turn))
    assert [text for turn, text in starts if turn != active] == [text for text, _ in inputs]
    assert _row(engine, inputs[1][1])["turn_id"] != first_turn


def _record_read_threads(monkeypatch, owner, name):
    read = getattr(owner, name)
    threads = []

    def record(*args, **kwargs):
        threads.append(threading.get_ident())
        return read(*args, **kwargs)

    monkeypatch.setattr(owner, name, record)
    return threads


@pytest.mark.anyio
async def test_submit_and_named_receipt_reads_leave_the_controller_loop(managers, monkeypatch):
    from dataclasses import replace

    manager, _, engine, _, _ = managers
    loop = threading.get_ident()
    active = _record_read_threads(monkeypatch, delivery_store, "active_turn")
    reloads = _record_read_threads(monkeypatch, manager, "_committed_delivery_result")
    manager._start_persisted_turn = AsyncMock(return_value=False)
    result = await manager.submit("ses_fsm", _context(), "first", delivery_intent="steer")
    assert not result.target_was_busy
    assert active and loop not in active
    assert reloads and loop not in reloads

    delivery, = _rows(engine)
    reads = _record_read_threads(monkeypatch, delivery_store, "get_delivery")
    named = DeliveryRequest(session_id="ses_fsm", priority="p1", delivery_id=delivery["id"])
    receipt = await manager.deliver(named, context=_context())
    assert receipt.state == "claimed"
    with pytest.raises(ValueError, match="P3 requires content"):
        await manager.deliver(replace(named, priority="p3"), context=_context())
    assert len(reads) == 2 and loop not in reads


@pytest.mark.anyio
async def test_scheduled_submit_passes_metadata_separately_to_native_steering(managers, monkeypatch) -> None:
    manager, _other, engine, _engine_b, _starts = managers
    metadata = AgentInputMetadata(harness_source="agent run run-1 from #source-session")
    prepare = AsyncMock(return_value=metadata)
    manager.controller.message_handler = SimpleNamespace(
        prepare_input_metadata=prepare,
    )
    await _activate(manager, text="active")
    manager._steer = AsyncMock(return_value=steer_result(SteerOutcome.ACCEPTED))

    context = _context()
    context.platform_specific.update(
        {
            "task_trigger_kind": "agent_run",
            "source_session_id": "source-session",
        }
    )
    payload_reads = _record_read_threads(monkeypatch, delivery_store, "execution_delivery_payload")
    result = await manager.deliver(
        DeliveryRequest(
            session_id="ses_fsm",
            priority="p1",
            content="callback result",
            source="harness",
            author="harness",
            message_type="harness",
            metadata={
                SCHEDULED_PROVENANCE_KEY: {
                    "platform_specific": {
                        "task_trigger_kind": "agent_run",
                        "source_session_id": "source-session",
                    }
                }
            },
        ),
        context=context,
    )

    assert result.state == "accepted"
    prepare.assert_awaited_once()
    assert payload_reads and threading.get_ident() not in payload_reads
    assert prepare.await_args.kwargs == {"human": False}
    assert prepare.await_args.args[0].platform_specific["source_session_id"] == "source-session"
    manager._steer.assert_awaited_once()
    assert manager._steer.await_args.args[1].text == "callback result"
    assert manager._steer.await_args.args[1].input_metadata == metadata


@pytest.mark.anyio
@pytest.mark.parametrize("platform", ["avibe", "slack"])
@pytest.mark.parametrize("mode", ["immediate", "promote", "pending"])
async def test_steering_restores_incoming_sender_and_preserves_message_content(managers, platform, mode):
    """Scenario: MESSAGE-DELIVERY-317."""
    manager, _other, engine, _engine_b, _starts = managers
    turn_id, _ = await _activate(manager, text="active")
    prepare = AsyncMock(side_effect=lambda context, **kwargs: AgentInputMetadata(
        user_id=context.user_id,
        user_name=context.platform_specific["author_name"],
    ))
    manager.controller.message_handler = SimpleNamespace(prepare_input_metadata=prepare)
    manager._steer = AsyncMock(return_value=steer_result(SteerOutcome.ACCEPTED))
    original = "incoming user text\n[Now: literal example]"
    result = await manager.deliver(
        DeliveryRequest(
            session_id="ses_fsm", priority="p1" if mode == "immediate" else "p3",
            content=original, display_text=original, platform=platform,
            author_id="incoming", author_name="Incoming Sender", message_kind="original",
        ), context=_context(),
    )
    if mode == "promote":
        assert _row(engine, result.delivery_id)["dispatch_text"] == original
        await manager.send_now("ses_fsm")
    elif mode == "pending":
        with engine.begin() as conn:
            pending = delivery_store.open_pending_steer_batch(
                conn, deliveries=[delivery_store.get_delivery(conn, result.delivery_id)],
                turn_id=turn_id, attempt_id=delivery_store.new_attempt_id(),
            )
            assert pending[0]["state"] == "pending_steer"
        await manager._run_pending_steers("ses_fsm", turn_id, _context())
    manager._steer.assert_awaited_once()
    request = manager._steer.await_args.args[1]
    assert request.text == original
    assert request.input_metadata == AgentInputMetadata(user_id="incoming", user_name="Incoming Sender")
    assert prepare.await_args.kwargs == {"human": True}
    with engine.connect() as conn:
        delivery = delivery_store.get_delivery(conn, result.delivery_id)
        message = delivery_store.message_for_delivery(conn, delivery)
    assert message["content_text"] == original


@pytest.mark.parametrize("subagent", [False, True])
@pytest.mark.parametrize("mode", ["start", "promote", "pending"])
@pytest.mark.parametrize("legacy_identity", [False, True])
def test_legacy_queued_metadata_is_removed_only_from_dispatch_copy(managers, subagent, mode, legacy_identity):
    manager, _other, engine, _engine_b, starts = managers
    active_turn_id, _ = asyncio.run(_activate(manager, text="active"))
    manager._steer = AsyncMock(return_value=steer_result(SteerOutcome.ACCEPTED))
    original = "[Alex<U1>]\nhello\n[Now: literal user example]"
    display_text = "reviewer: " + original if subagent else original
    identity = "[Alex<U1>]\n" if legacy_identity else ""
    old_text = "[Current Time: 2026-08-02 11:00:00 UTC+08:00]\n" + identity + original
    result = asyncio.run(manager.deliver(DeliveryRequest(
        session_id="ses_fsm", priority="p3",
        platform="slack", content=old_text,
        display_text=display_text, author_id="U1",
        admission_context={"message_handler_route": {"subagent_key": "reviewer" if subagent else None}},
    ), context=_context()))
    stored = _row(engine, result.delivery_id)
    assert stored["dispatch_text"] == old_text
    assert delivery_store.delivery_payload(stored)["text"] == display_text
    if mode == "start":
        asyncio.run(manager.terminalize_turn(active_turn_id))
        assert starts[-1][1] == original
        assert delivery_store.delivery_payload(_row(engine, result.delivery_id))["text"] == display_text
    else:
        if mode == "promote":
            asyncio.run(manager.send_now("ses_fsm"))
        else:
            with engine.begin() as conn:
                pending = delivery_store.open_pending_steer_batch(
                    conn, deliveries=[delivery_store.get_delivery(conn, result.delivery_id)],
                    turn_id=active_turn_id, attempt_id=delivery_store.new_attempt_id(),
                )
                assert pending[0]["state"] == "pending_steer"
            asyncio.run(manager._run_pending_steers("ses_fsm", active_turn_id, _context()))
        manager._steer.assert_awaited_once()
        assert manager._steer.await_args.args[1].text == original
        with engine.connect() as conn:
            message = delivery_store.message_for_delivery(conn, _row(engine, result.delivery_id))
        assert message["content_text"] == display_text


@pytest.mark.anyio
@pytest.mark.parametrize("mode", ["immediate", "promote", "pending"])
@pytest.mark.parametrize("cancelled", [False, True])
async def test_steering_preparation_failure_preserves_a_definitively_unwritten_batch(managers, mode, cancelled):
    """Scenario: MESSAGE-DELIVERY-319."""
    manager, _other, engine, _engine_b, _starts = managers
    turn_id, _ = await _activate(manager, text="active")
    manager._steer = AsyncMock(return_value=steer_result(SteerOutcome.ACCEPTED))
    deliveries = []
    if mode != "immediate":
        for text in ("first incoming", "second incoming"):
            result = await manager.deliver(DeliveryRequest(
                session_id="ses_fsm", priority="p3", content=text,
            ), context=_context())
            deliveries.append(_row(engine, result.delivery_id))
        if mode == "pending":
            with engine.begin() as conn:
                pending = delivery_store.open_pending_steer_batch(
                    conn, deliveries=deliveries, turn_id=turn_id,
                    attempt_id=delivery_store.new_attempt_id(),
                )
                assert all(row["state"] == "pending_steer" for row in pending)
    error = asyncio.CancelledError() if cancelled else RuntimeError("context preparation unavailable")
    manager._steer_input_metadata = AsyncMock(side_effect=error)

    async def dispatch():
        if mode == "immediate":
            return await manager.deliver(DeliveryRequest(
                session_id="ses_fsm", priority="p1", content="first incoming",
            ), context=_context())
        if mode == "promote":
            return await manager.send_now("ses_fsm")
        return await manager._run_pending_steers("ses_fsm", turn_id, _context())

    if cancelled:
        with pytest.raises(asyncio.CancelledError):
            await dispatch()
    else:
        await dispatch()
    manager._steer.assert_not_awaited()
    queued = [row for row in _rows(engine) if row["state"] == "queued"]
    assert len(queued) == (1 if mode == "immediate" else 2)
    for row in queued:
        assert row["priority"] == "p3"
        assert row["current_attempt_id"] is None
        assert row["message_id"] is None
        events = json.loads(row["delivery_history_json"])["events"]
        receipts = [event for event in events if event["kind"] == "steer"]
        assert receipts[-1]["outcome"] == "refused"
        assert receipts[-1]["receipt"]["reason"] == (
            "preparation_cancelled" if cancelled else "preparation_failed"
        )

    manager._steer_input_metadata = AsyncMock(return_value=AgentInputMetadata(user_id="sender"))
    retry = await manager.send_now("ses_fsm")
    assert retry["status"] == "accepted"
    manager._steer.assert_awaited_once()
    assert manager._steer.await_args.args[1].text == "\n".join(row["dispatch_text"] for row in queued)
    assert all(_row(engine, row["id"])["state"] == "accepted" for row in queued)


@pytest.mark.anyio
@pytest.mark.parametrize("restore_failure", [False, True])
async def test_recovery_leaves_a_live_steer_in_preparation_alone(managers, restore_failure):
    """MESSAGE-DELIVERY-202: the adapter cannot see a steer still preparing its input."""
    manager, _, engine, _, _ = managers
    turn_id, _ = await _activate(manager)
    preparing, resume = asyncio.Event(), asyncio.Event()

    async def prepare(rows):
        preparing.set()
        await resume.wait()

    manager._steer_input_metadata = prepare
    manager._steer = AsyncMock(return_value=steer_result(SteerOutcome.ACCEPTED))
    manager._reconcile_steer_attempt = AsyncMock(return_value=steer_result(SteerOutcome.NOT_ACTIVE, reason="no_live_call"))
    dispatch = asyncio.create_task(manager.deliver(
        DeliveryRequest(session_id="ses_fsm", priority="p1", content="another detail"), context=_context(),
    ))
    try:
        await asyncio.wait_for(preparing.wait(), timeout=5)
        [observation], _ = manager.scan_runtime_delivery_recovery(limit=10, occupied=frozenset())
        assert observation.delivery_state == "steering"
        manager._steer.assert_not_awaited()
        assert not await manager.recover_runtime_delivery_observation(observation)
        assert not await manager._recover_steer_attempts("ses_fsm")
        manager._reconcile_steer_attempt.assert_not_awaited()
        if restore_failure:
            await manager.fail_restored_backend_turn_async(turn_id, backend="codex", reason="registration_failed")
        assert _row(engine, observation.delivery_id)["state"] == "steering"
    finally:
        resume.set()
        result = await dispatch
    manager._steer.assert_awaited_once()
    assert result.state == "accepted" and result.turn_id == turn_id
    assert _row(engine, result.delivery_id)["message_id"] == result.delivery_id


@pytest.mark.anyio
async def test_recovery_does_not_rotate_a_start_before_projection(managers):
    manager, _, engine, _, _ = managers
    entered, resume = asyncio.Event(), asyncio.Event()

    async def launch(*args, **kwargs):
        entered.set()
        await resume.wait()

    manager._run = launch
    dispatch = asyncio.create_task(manager.deliver(
        DeliveryRequest(session_id="ses_fsm", priority="p3", content="start"), context=_context(),
    ))
    try:
        await asyncio.wait_for(entered.wait(), timeout=5)
        [observation], _ = manager.scan_runtime_delivery_recovery(limit=10, occupied=frozenset())
        assert observation.turn_state == "starting"
        await asyncio.wait_for(manager.recover_durable_delivery_state("ses_fsm"), timeout=2)
        with engine.connect() as conn:
            turn = delivery_store.get_turn(conn, observation.turn_id)
        assert turn["start_attempt_id"] == observation.start_attempt_id
        assert turn["start_receipt_outcome"] is None
        assert not await asyncio.wait_for(manager.recover_runtime_delivery_observation(observation), timeout=2)
        # A deferred native binding is positive evidence even while launch is live.
        manager._active_identity = lambda _backend, _session, logical: (logical, "native-deferred")
        await manager.recover_durable_delivery_state("ses_fsm")
        with engine.connect() as conn:
            turn = delivery_store.get_turn(conn, observation.turn_id)
        assert turn["state"] == "active" and turn["native_turn_id"] == "native-deferred"
        assert _row(engine, turn["initial_delivery_id"])["state"] == "accepted"
    finally:
        resume.set()
        await dispatch


def test_persisted_start_attempt_reaches_dispatch_context(managers) -> None:
    manager, _other, engine, _engine_b, _starts = managers
    captured: dict[str, object] = {}

    async def capture_run(_session_id, context, _text, **_kwargs):
        captured.update(context.platform_specific or {})
        _complete_capture_admission(context)

    manager._run = capture_run
    admitted = asyncio.run(
        manager.deliver(
            DeliveryRequest(session_id="ses_fsm", priority="p3", content="start"),
            context=_context(),
        )
    )
    assert admitted.turn_id is not None
    with engine.connect() as conn:
        turn = delivery_store.get_turn(conn, admitted.turn_id)
    assert turn is not None
    assert captured["delivery_start_attempt_id"] == turn["start_attempt_id"]


@pytest.mark.anyio
async def test_persisted_scheduled_start_preserves_raw_text_for_handler_routing(managers) -> None:
    manager, _other, engine, _engine_b, _starts = managers
    captured: dict[str, object] = {}

    async def capture_run(_session_id, context, text, **_kwargs):
        captured["context"] = context
        captured["text"] = text

    manager._run = capture_run
    context = _context()
    context.platform_specific.update(
        {
            "task_trigger_kind": "agent_run",
            "source_kind": "agent",
            "source_actor": "source-session",
        }
    )

    admitted = await manager.deliver(
        DeliveryRequest(
            session_id="ses_fsm",
            priority="p3",
            content="callback result",
            source="harness",
            author="harness",
            message_type="harness",
            metadata={
                SCHEDULED_PROVENANCE_KEY: {
                    "platform_specific": {
                        "task_trigger_kind": "agent_run",
                        "source_kind": "agent",
                        "source_actor": "source-session",
                    }
                }
            },
        ),
        context=context,
    )

    assert admitted.state == "claimed"
    assert captured["text"] == "callback result"
    assert captured["context"].platform_specific["source_actor"] == "source-session"


def test_a_session_bound_to_an_unregistered_backend_starts_rather_than_refusing_forever(managers) -> None:
    """A Session whose backend has no registered agent (a disabled backend, or an
    Agent created for one while the service ran) starts its Turn: there is no
    runtime resource to hold, and dispatch ends the Turn with the backend's
    not-configured notice. Read as an inconclusive lookup, it was refused and left
    queued, and the runtime-work lane retried it every second without end."""

    manager, _other, _engine, _engine_b, starts = managers
    registry = RuntimeActivationRegistry()
    service = SimpleNamespace(agents={}, _turn_gates={}, activation_registry=registry)
    service.runtime_activation_identity_for_session_binding = (
        AgentService.runtime_activation_identity_for_session_binding.__get__(service)
    )
    manager.controller.agent_service = service
    manager.controller.runtime_activation = registry

    result = asyncio.run(
        manager.deliver(
            DeliveryRequest(session_id="ses_fsm", priority="p3", content="Reply with one word"),
            context=_context(),
        )
    )

    assert result.state == "claimed"
    assert [text for _turn_id, text in starts] == ["Reply with one word"]


def test_first_delivery_binds_agentless_session_before_runtime_start(managers) -> None:
    manager, _other, engine, _engine_b, starts = managers
    with engine.begin() as conn:
        conn.execute(
            update(agent_sessions)
            .where(agent_sessions.c.id == "ses_fsm")
            .values(
                agent_id=None,
                agent_name=None,
                agent_backend="",
                agent_variant="default",
            )
        )
    manager.controller.resolve_vibe_agent_for_context = lambda *_args, **_kwargs: SimpleNamespace(
        id="agent-codex",
        name="reviewer",
        backend="codex",
    )

    result = asyncio.run(
        manager.deliver(
            DeliveryRequest(
                session_id="ses_fsm",
                priority="p3",
                content="bind the default Agent",
            ),
            context=_agentless_context(),
        )
    )

    assert result.state == "claimed"
    assert [text for _turn_id, text in starts] == ["bind the default Agent"]
    with engine.connect() as conn:
        binding = conn.execute(
            select(
                agent_sessions.c.agent_id,
                agent_sessions.c.agent_name,
                agent_sessions.c.agent_backend,
                agent_sessions.c.agent_variant,
            ).where(agent_sessions.c.id == "ses_fsm")
        ).one()
    assert binding == ("agent-codex", "reviewer", "codex", "codex")


def test_first_delivery_keeps_concurrent_session_binding_winner(managers) -> None:
    manager, _other, engine, engine_b, _starts = managers
    with engine.begin() as conn:
        conn.execute(
            update(agent_sessions)
            .where(agent_sessions.c.id == "ses_fsm")
            .values(
                agent_id=None,
                agent_name=None,
                agent_backend="",
                agent_variant="default",
            )
        )

    def resolve_after_user_edit(*_args, **_kwargs):
        with engine_b.begin() as conn:
            conn.execute(
                update(agent_sessions)
                .where(agent_sessions.c.id == "ses_fsm")
                .values(
                    agent_id="agent-claude",
                    agent_name="writer",
                    agent_backend="claude",
                    agent_variant="claude",
                )
            )
        return SimpleNamespace(id="agent-codex", name="reviewer", backend="codex")

    manager.controller.resolve_vibe_agent_for_context = resolve_after_user_edit

    result = asyncio.run(
        manager.deliver(
            DeliveryRequest(
                session_id="ses_fsm",
                priority="p3",
                content="keep the user's route",
            ),
            context=_agentless_context(),
        )
    )

    assert result.state == "claimed"
    with engine.connect() as conn:
        binding = conn.execute(
            select(
                agent_sessions.c.agent_id,
                agent_sessions.c.agent_name,
                agent_sessions.c.agent_backend,
            ).where(agent_sessions.c.id == "ses_fsm")
        ).one()
        turn = delivery_store.get_turn(conn, str(result.turn_id))
    assert binding == ("agent-claude", "writer", "claude")
    assert turn is not None and turn["backend"] == "claude"


def test_first_delivery_honors_context_agent_override_when_binding(managers) -> None:
    manager, _other, engine, _engine_b, _starts = managers
    with engine.begin() as conn:
        conn.execute(
            update(agent_sessions)
            .where(agent_sessions.c.id == "ses_fsm")
            .values(
                agent_id=None,
                agent_name=None,
                agent_backend="",
                agent_variant="default",
            )
        )
    context = _agentless_context()
    context.platform_specific.update(
        {"vibe_agent_id": "agent-selected", "vibe_agent_name": "selected"}
    )
    resolved_kwargs: dict[str, object] = {}

    def resolve(_context, **kwargs):
        resolved_kwargs.update(kwargs)
        return SimpleNamespace(
            id="agent-selected",
            name="selected",
            backend="claude",
        )

    manager.controller.resolve_vibe_agent_for_context = resolve

    result = asyncio.run(
        manager.deliver(
            DeliveryRequest(session_id="ses_fsm", priority="p3", content="use selected"),
            context=context,
        )
    )

    assert result.state == "claimed"
    assert resolved_kwargs["override_agent_id"] == "agent-selected"
    assert resolved_kwargs["override_agent_name"] == "selected"
    with engine.connect() as conn:
        binding = conn.execute(
            select(
                agent_sessions.c.agent_id,
                agent_sessions.c.agent_name,
                agent_sessions.c.agent_backend,
            ).where(agent_sessions.c.id == "ses_fsm")
        ).one()
    assert binding == ("agent-selected", "selected", "claude")


def test_first_delivery_rejects_unresolvable_context_agent_override(managers) -> None:
    manager, _other, engine, _engine_b, _starts = managers
    with engine.begin() as conn:
        conn.execute(
            update(agent_sessions)
            .where(agent_sessions.c.id == "ses_fsm")
            .values(
                agent_id=None,
                agent_name=None,
                agent_backend="",
                agent_variant="default",
            )
        )
    context = _agentless_context()
    context.platform_specific["vibe_agent_name"] = "archived-agent"
    resolved_kwargs: dict[str, object] = {}

    def resolve(_context, **kwargs):
        resolved_kwargs.update(kwargs)
        return None

    manager.controller.resolve_vibe_agent_for_context = resolve

    with pytest.raises(RuntimeError, match="Explicit Vibe Agent override"):
        asyncio.run(
            manager.deliver(
                DeliveryRequest(session_id="ses_fsm", priority="p3", content="reject"),
                context=context,
            )
        )
    assert resolved_kwargs["required"] is True
    with engine.connect() as conn:
        binding = conn.execute(
            select(
                agent_sessions.c.agent_name,
                agent_sessions.c.agent_backend,
            ).where(agent_sessions.c.id == "ses_fsm")
        ).one()
    assert binding == (None, "")


def test_binding_refreshes_all_cached_route_projections(managers) -> None:
    manager, _other, _engine, _engine_b, _starts = managers
    context = _agentless_context()
    context.platform_specific.update(
        {
            "vibe_agent_id": "stale-agent",
            "vibe_agent_name": "stale",
            "agent_run_target": {
                "agent_session_id": "ses_fsm",
                "agent_id": "stale-agent",
                "agent_name": "stale",
                "agent_backend": "claude",
                "agent_variant": "claude",
                "model": "old-model",
                "reasoning_effort": "low",
                "workdir": "/tmp",
            },
            "resolved_vibe_agent": {
                "id": "stale-agent",
                "name": "stale",
                "backend": "claude",
            },
        }
    )

    manager._apply_session_binding_to_context(
        context,
        {
            "id": "ses_fsm",
            "agent_id": None,
            "agent_name": None,
            "agent_backend": "codex",
            "agent_variant": "codex",
            "model": None,
            "reasoning_effort": None,
            "metadata_json": '{"explicit_setting_overrides":["model"]}',
        },
    )

    spec = context.platform_specific
    assert spec["vibe_agent_id"] is None
    assert spec["vibe_agent_name"] is None
    assert spec["agent_session_target"]["agent_backend"] == "codex"
    assert spec["agent_run_target"]["agent_backend"] == "codex"
    assert spec["agent_run_target"]["agent_name"] is None
    assert spec["agent_run_target"]["model"] is None
    assert spec["agent_session_target"]["metadata"] == {"explicit_setting_overrides": ["model"]}
    assert "resolved_vibe_agent" not in spec


def test_name_only_scheduled_projection_refreshes_same_durable_agent(managers) -> None:
    manager, _other, _engine, _engine_b, _starts = managers
    context = _context()
    context.platform_specific.update(
        {
            "turn_source": SOURCE_SCHEDULED,
            "vibe_agent_name": "reviewer",
            "agent_session_target": {
                "id": "ses_fsm",
                "agent_id": "agent-reviewer",
                "agent_name": "reviewer",
                "agent_backend": "claude",
                "agent_variant": "claude",
                "model": "old-model",
                "reasoning_effort": "low",
                "metadata": {},
            },
        }
    )

    assert manager._binding_projection_is_stale(
        context,
        {
            "id": "ses_fsm",
            "agent_id": "agent-reviewer",
            "agent_name": "reviewer",
            "agent_backend": "codex",
            "agent_variant": "codex",
            "model": "new-model",
            "reasoning_effort": "high",
            "metadata_json": '{"explicit_setting_overrides":["model"]}',
        },
    )


def test_projection_refresh_preserves_explicit_run_target(managers) -> None:
    manager, _other, _engine, _engine_b, _starts = managers
    context = _context()
    context.platform_specific.update(
        {
            "agent_run_target": {
                "agent_session_id": "ses_scheduled_run",
                "agent_id": "agent-writer",
                "agent_name": "writer",
                "agent_backend": "claude",
            },
            "resolved_vibe_agent": {
                "id": "agent-writer",
                "name": "writer",
                "backend": "claude",
            },
        }
    )

    assert not manager._binding_projection_is_stale(
        context,
        {
            "id": "ses_fsm",
            "agent_id": "agent-reviewer",
            "agent_name": "reviewer",
            "agent_backend": "codex",
            "metadata_json": "{}",
        },
    )


def test_fifo_head_mismatch_does_not_bind_session_route(managers) -> None:
    manager, _other, engine, _engine_b, starts = managers
    delivery_id = delivery_store.new_delivery_id()
    with engine.begin() as conn:
        conn.execute(
            update(agent_sessions)
            .where(agent_sessions.c.id == "ses_fsm")
            .values(
                agent_id=None,
                agent_name=None,
                agent_backend="",
                agent_variant="default",
            )
        )
        delivery_store.insert_delivery(
            conn,
            delivery_id=delivery_id,
            session_id="ses_fsm",
            priority="p3",
            state="queued",
            snapshot=delivery_store.message_snapshot(
                scope_id=None,
                session_id="ses_fsm",
                platform="avibe",
                author="user",
                source="scheduled",
                text="exact head",
                metadata={
                    SCHEDULED_PROVENANCE_KEY: {
                        "platform_specific": {
                            "vibe_agent_name": "reviewer",
                        }
                    }
                },
            ),
            dispatch_text="exact head",
            now="2026-08-01T00:00:01Z",
        )
        head = delivery_store.get_delivery(conn, delivery_id)
    assert head is not None

    assert not asyncio.run(
        manager.drain_delivery_queue(
            "ses_fsm",
            expected_head_id="different-head",
            expected_head_version=int(head["version"]),
        )
    )
    with engine.connect() as conn:
        binding = conn.execute(
            select(
                agent_sessions.c.agent_id,
                agent_sessions.c.agent_name,
                agent_sessions.c.agent_backend,
            ).where(agent_sessions.c.id == "ses_fsm")
        ).one()
    assert binding == (None, None, "")
    assert starts == []


def test_im_p1_materializes_only_after_exact_native_acceptance(managers) -> None:
    """MESSAGE-DELIVERY-202: Ordinary IM input remains outside transcript until exact P1 acceptance."""

    manager, _other, engine, _engine_b, _starts = managers

    async def run() -> tuple[str, str]:
        active_turn_id, _ = await _activate(manager, text="active")
        entered = asyncio.Event()
        release = asyncio.Event()

        async def accept(_backend, request):
            assert request.text == "steer this exact text"
            entered.set()
            await release.wait()
            return steer_result(SteerOutcome.ACCEPTED)

        manager._steer = accept
        pending = asyncio.create_task(
            manager.deliver(
                DeliveryRequest(
                    session_id="ses_fsm",
                    priority="p1",
                    content="steer this exact text",
                    platform="slack",
                    source="user",
                    author="user",
                    message_type="user",
                    author_id="U42",
                    author_name="Ada",
                    native_message_id="slack-msg-42",
                ),
                context=_context(),
            )
        )
        await entered.wait()
        with engine.connect() as conn:
            delivery = conn.execute(
                select(message_deliveries).where(
                    message_deliveries.c.dedupe_key == "slack:slack-msg-42"
                )
            ).mappings().one()
            materialized = conn.execute(
                select(messages.c.id).where(
                    messages.c.native_message_id == "slack-msg-42"
                )
            ).first()
        assert delivery["state"] == "steering"
        assert delivery["message_id"] is None
        assert materialized is None

        release.set()
        accepted = await pending
        assert accepted.state == "accepted"
        return active_turn_id, str(accepted.delivery_id)

    turn_id, delivery_id = asyncio.run(run())
    with engine.connect() as conn:
        delivery = delivery_store.get_delivery(conn, delivery_id)
        message = conn.execute(
            select(messages).where(messages.c.id == delivery_id)
        ).mappings().one()
    assert delivery is not None
    assert delivery["turn_id"] == turn_id
    assert delivery["message_id"] == delivery_id
    assert message["platform"] == "slack"
    assert message["native_message_id"] == "slack-msg-42"
    assert message["content_text"] == "steer this exact text"
    assert message["author_id"] == "U42"


def _record_admission_acks(manager: SessionTurnManager) -> list[tuple[str, str, str, str]]:
    """Capture every admission receipt as (platform, reaction target, state, admission)."""

    acks: list[tuple[str, str, str, str]] = []

    async def record_ack(context, *, state, admission=""):
        spec = context.platform_specific or {}
        target = spec.get("processing_indicator_message_id") or context.message_id
        acks.append((str(context.platform), str(target), state, admission))
        return None

    manager.controller.processing_indicator = SimpleNamespace(
        ack_delivery_state=record_ack
    )
    return acks


def test_late_steer_acceptance_upgrades_the_queued_admission_receipt(managers) -> None:
    """MESSAGE-DELIVERY-303.

    An input admitted as ``pending_steer`` already told its sender it was queued.
    The attempt that actually accepts it runs in ``_run_pending_steers``, whose
    result no ingress caller ever sees, so this loop is the only place that can
    correct the receipt.
    """

    manager, _other, engine, _engine_b, _starts = managers
    acks = _record_admission_acks(manager)

    async def run() -> None:
        turn_id, _ = await _activate(manager, text="active")
        delivery_id = delivery_store.new_delivery_id()
        with engine.begin() as conn:
            row = delivery_store.insert_delivery(
                conn,
                delivery_id=delivery_id,
                session_id="ses_fsm",
                priority="p1",
                state="reserved",
                snapshot=delivery_store.message_snapshot(
                    scope_id=None,
                    session_id="ses_fsm",
                    platform="slack",
                    author="user",
                    source="user",
                    message_type="user",
                    text="late steer",
                    native_message_id="slack-msg-99",
                ),
                dispatch_text="late steer",
            )
            pending = delivery_store.open_pending_steer_batch(
                conn,
                deliveries=[row],
                turn_id=turn_id,
                attempt_id=delivery_store.new_attempt_id(),
            )
            assert len(pending) == 1
            assert pending[0]["state"] == "pending_steer"

        manager._steer = AsyncMock(return_value=steer_result(SteerOutcome.ACCEPTED))
        await manager._run_pending_steers("ses_fsm", turn_id, _context())

        with engine.connect() as conn:
            settled = delivery_store.get_delivery(conn, delivery_id)
        assert settled is not None
        assert settled["state"] == "accepted"

    asyncio.run(run())

    assert acks == [("slack", "slack-msg-99", "accepted", "steered")]


@pytest.mark.anyio
async def test_pending_scheduled_batches_each_get_dispatch_metadata(managers) -> None:
    manager, _other, _engine, _engine_b, _starts = managers
    prepare = AsyncMock(side_effect=lambda context, **_kwargs: AgentInputMetadata(
        harness_source=harness_source(context.platform_specific)
    ))
    manager.controller.message_handler = SimpleNamespace(
        prepare_input_metadata=prepare,
    )
    deliveries = []
    for index, text in enumerate(("first callback", "second callback")):
        deliveries.append(
            {
                "id": f"delivery-{index}",
                "session_id": "ses_fsm",
                "dispatch_text": text,
                "snapshot_json": json.dumps(
                    delivery_store.message_snapshot(
                        scope_id=None,
                        session_id="ses_fsm",
                        platform="avibe",
                        author="harness",
                        source="harness",
                        message_type="harness",
                        text=text,
                        metadata={
                            SCHEDULED_PROVENANCE_KEY: {
                                "platform_specific": {
                                    "task_trigger_kind": "agent_run",
                                    "source_session_id": f"source-{index}",
                                }
                            }
                        },
                    )
                ),
            }
        )

    first = await manager._steer_input_metadata([deliveries[0]])
    second = await manager._steer_input_metadata([deliveries[1]])
    assert first.harness_source == "agent run from #<source-0>"
    assert second.harness_source == "agent run from #<source-1>"
    assert prepare.await_count == 2


def test_workbench_delivery_reports_no_reaction_receipt(managers) -> None:
    """Only an IM input has a native message to react on."""

    manager, _other, engine, _engine_b, _starts = managers
    delivery_id = delivery_store.new_delivery_id()
    with engine.begin() as conn:
        row = delivery_store.insert_delivery(
            conn,
            delivery_id=delivery_id,
            session_id="ses_fsm",
            priority="p1",
            state="reserved",
            snapshot=delivery_store.message_snapshot(
                scope_id=None,
                session_id="ses_fsm",
                platform="avibe",
                author="user",
                source="user",
                message_type="user",
                text="composer input",
            ),
            dispatch_text="composer input",
        )

    assert manager._delivery_receipt_context("ses_fsm", row) is None


def test_quick_reply_receipt_uses_its_persisted_echo_target(managers) -> None:
    """MESSAGE-DELIVERY-306.

    A quick-reply callback is dispatched with ``message_id=None`` on purpose, so
    its Delivery snapshot carries no native message id and the persisted echo id
    is the only reaction target it will ever have.
    """

    manager, _other, engine, _engine_b, _starts = managers
    acks = _record_admission_acks(manager)

    async def run() -> None:
        turn_id, _ = await _activate(manager, text="active")
        delivery_id = delivery_store.new_delivery_id()
        with engine.begin() as conn:
            row = delivery_store.insert_delivery(
                conn,
                delivery_id=delivery_id,
                session_id="ses_fsm",
                priority="p1",
                state="reserved",
                snapshot=delivery_store.message_snapshot(
                    scope_id=None,
                    session_id="ses_fsm",
                    platform="telegram",
                    author="user",
                    source="user",
                    message_type="user",
                    text="quick reply",
                ),
                dispatch_text="quick reply",
                history_event={
                    "kind": "admission",
                    "context": {"processing_indicator_message_id": "echo-7"},
                },
            )
            delivery_store.open_pending_steer_batch(
                conn,
                deliveries=[row],
                turn_id=turn_id,
                attempt_id=delivery_store.new_attempt_id(),
            )

        manager._steer = AsyncMock(return_value=steer_result(SteerOutcome.ACCEPTED))
        await manager._run_pending_steers("ses_fsm", turn_id, _context())

    asyncio.run(run())

    assert acks == [("telegram", "echo-7", "accepted", "steered")]


def test_definitive_steer_refusal_after_archive_reports_the_retired_receipt(
    managers,
) -> None:
    """MESSAGE-DELIVERY-307.

    A Delivery refused after its Session went inactive is retired, never starts a
    Turn of its own, and would otherwise keep the 👌 that promised it would run.
    """

    manager, _other, engine, _engine_b, _starts = managers
    acks = _record_admission_acks(manager)

    async def run() -> None:
        turn_id, _ = await _activate(manager, text="active")
        delivery_id = delivery_store.new_delivery_id()
        with engine.begin() as conn:
            row = delivery_store.insert_delivery(
                conn,
                delivery_id=delivery_id,
                session_id="ses_fsm",
                priority="p1",
                state="reserved",
                snapshot=delivery_store.message_snapshot(
                    scope_id=None,
                    session_id="ses_fsm",
                    platform="slack",
                    author="user",
                    source="user",
                    message_type="user",
                    text="refused steer",
                    native_message_id="slack-msg-77",
                ),
                dispatch_text="refused steer",
            )
            delivery_store.open_pending_steer_batch(
                conn,
                deliveries=[row],
                turn_id=turn_id,
                attempt_id=delivery_store.new_attempt_id(),
            )
            conn.execute(
                update(agent_sessions)
                .where(agent_sessions.c.id == "ses_fsm")
                .values(status="archived")
            )

        manager._steer = AsyncMock(return_value=steer_result(SteerOutcome.REFUSED))
        await manager._run_pending_steers("ses_fsm", turn_id, _context())

        with engine.connect() as conn:
            settled = delivery_store.get_delivery(conn, delivery_id)
        assert settled is not None
        assert settled["state"] == "retired"

    asyncio.run(run())

    assert acks == [("slack", "slack-msg-77", "retired", "")]


def test_merged_batch_exposes_every_reaction_target(managers) -> None:
    """MESSAGE-DELIVERY-309.

    Only the first Delivery of a merged Turn hydrates the dispatch context, so
    the Turn has to carry the reaction targets of the others for the processing
    indicator to clear their receipts.
    """

    manager, _other, engine, _engine_b, _starts = managers
    rows = []
    with engine.begin() as conn:
        for index, echo in enumerate(("echo-1", "echo-2")):
            rows.append(
                delivery_store.insert_delivery(
                    conn,
                    delivery_id=delivery_store.new_delivery_id(),
                    session_id="ses_fsm",
                    priority="p3",
                    state="queued",
                    snapshot=delivery_store.message_snapshot(
                        scope_id=None,
                        session_id="ses_fsm",
                        platform="telegram",
                        author="user",
                        source="user",
                        message_type="user",
                        text=f"quick reply {index}",
                    ),
                    dispatch_text=f"quick reply {index}",
                    history_event={
                        "kind": "admission",
                        "context": {"processing_indicator_message_id": echo},
                    },
                )
            )

    context = _context()
    manager._hydrate_delivery_batch_context(context, rows)

    assert context.platform_specific["delivery_ack_targets"] == ["echo-1", "echo-2"]


def test_recovered_reservation_reports_its_admission_receipt(managers) -> None:
    """MESSAGE-DELIVERY-308.

    A reservation committed before the service stopped is re-entered by recovery,
    not by the ingress handler, so recovery is the only reporter of its outcome.
    """

    manager, _other, engine, _engine_b, _starts = managers
    acks = _record_admission_acks(manager)

    async def run() -> None:
        await _activate(manager, text="active")
        delivery_id = delivery_store.new_delivery_id()
        with engine.begin() as conn:
            delivery_store.insert_delivery(
                conn,
                delivery_id=delivery_id,
                session_id="ses_fsm",
                priority="p3",
                state="reserved",
                snapshot=delivery_store.message_snapshot(
                    scope_id=None,
                    session_id="ses_fsm",
                    platform="slack",
                    author="user",
                    source="user",
                    message_type="user",
                    text="recovered input",
                    native_message_id="slack-msg-55",
                ),
                dispatch_text="recovered input",
            )

        await manager.recover_durable_delivery_state("ses_fsm")

        with engine.connect() as conn:
            settled = delivery_store.get_delivery(conn, delivery_id)
        assert settled is not None
        assert settled["state"] == "queued"

    asyncio.run(run())

    assert acks == [("slack", "slack-msg-55", "queued", "")]


def test_duplicate_im_p1_reuses_one_delivery_and_one_native_steer(managers) -> None:
    manager, _other, engine, _engine_b, _starts = managers

    async def run() -> tuple[str, str]:
        await _activate(manager, text="active")
        manager._steer = AsyncMock(
            return_value=steer_result(SteerOutcome.ACCEPTED)
        )
        request = DeliveryRequest(
            session_id="ses_fsm",
            priority="p1",
            content="deliver once",
            platform="slack",
            source="user",
            author="user",
            message_type="user",
            native_message_id="slack-duplicate-1",
        )

        first = await manager.deliver(request, context=_context())
        duplicate = await manager.deliver(request, context=_context())

        manager._steer.assert_awaited_once()
        return first.delivery_id, duplicate.delivery_id

    first_id, duplicate_id = asyncio.run(run())
    assert duplicate_id == first_id
    with engine.connect() as conn:
        rows = conn.execute(
            select(message_deliveries).where(
                message_deliveries.c.dedupe_key == "slack:slack-duplicate-1"
            )
        ).mappings().all()
    assert len(rows) == 1
    assert rows[0]["state"] == "accepted"


@pytest.mark.parametrize("user", ["local", "remote:old-user", "  old-user  "])
def test_legacy_delivery_hydration_preserves_admitted_author(managers, user):
    manager, _other, _engine, _engine_b, _starts = managers
    snapshot = delivery_store.message_snapshot(
        scope_id=None, session_id="ses_fsm", platform="avibe", author="user",
        source="user", message_type="user", text="queued before upgrade",
    )
    # Released rows predate the current ingress filter. Construct their stored
    # shape directly instead of asking today's writer to mint obsolete identity.
    snapshot["metadata_json"] = json.dumps({
        "_memory_user_id": user, "_memory_ordinary_text": True,
        "delegated_memory_owner": {"user_id": "must-not-delegate"},
    })
    snapshot.pop("message_kind", None)
    delivery = {"id": "legacy-delivery", "session_id": "ses_fsm", "message_id": None,
                "snapshot_json": json.dumps(snapshot)}
    before = delivery["snapshot_json"]
    context = _context()
    manager._hydrate_delivery_context(context, delivery)
    assert context.user_id == user.strip()
    assert context.platform_specific["author_id"] == user.strip()
    assert "delegated_memory_owner" not in context.platform_specific["message_metadata"]
    assert delivery["snapshot_json"] == before


def test_public_metadata_recursively_redacts_legacy_identity_without_mutating_rows():
    private = {"delegated_memory_owner": {"user_id": "private"}, "_memory_user_id": "private",
               "_memory_arbitrary": True, "_web_push_user_key": "private",
               "local_error_detail": "[Errno 28] No space left on device",
               "resource_user_context": {"sub": "private"}, "visible": "keep"}
    metadata = {**private, "scheduled_provenance": {"platform_specific": {
        "message_metadata": private}}, "items": [{"nested": private}]}
    before = json.dumps(metadata)
    projected = delivery_store.public_message_metadata(metadata)
    assert projected == {"visible": "keep", "scheduled_provenance": {"platform_specific": {
        "message_metadata": {"visible": "keep"}}}, "items": [{"nested": {"visible": "keep"}}]}
    assert json.dumps(metadata) == before
    assert delivery_store.public_delivery_payload({"content": {}, "metadata": metadata})["metadata"] == projected


def test_delivery_admission_context_restores_route_without_message_metadata(
    managers,
) -> None:
    manager, _other, engine, _engine_b, _starts = managers
    admitted = asyncio.run(
        manager.deliver(
            DeliveryRequest(
                session_id="ses_fsm",
                priority="p3",
                content="route me",
                metadata={"visible": "record metadata"},
                admission_context={
                    "message_handler_route": {
                        "base_session_id": "slack_C1:reviewer",
                        "subagent_name": "reviewer",
                        "routing_subagent": True,
                    }
                },
            ),
            context=_context(),
        )
    )
    delivery = _row(engine, str(admitted.delivery_id))
    context = _context()

    payload = manager._hydrate_delivery_context(context, delivery)

    assert payload["metadata"] == {"visible": "record metadata"}
    assert context.user_id == "user"
    assert context.platform_specific["delivery_admission_context"] == {
        "message_handler_route": {
            "base_session_id": "slack_C1:reviewer",
            "subagent_name": "reviewer",
            "routing_subagent": True,
        }
    }


@pytest.mark.parametrize(
    "message_kind",
    [
        "quick_reply",
        "forwarded",
        "edited",
        "system",
        "unknown",
    ],
)
def test_non_original_message_kinds_do_not_merge_or_expand_admission(
    managers,
    message_kind: str,
) -> None:
    manager, _other, engine, _engine_b, _starts = managers
    common = {
        "platform": "avibe",
        "source": "user",
        "author": "user",
        "author_id": "remote:alice",
    }
    rows = [
        {**common, "message_kind": "original"},
        {**common, "message_kind": message_kind},
    ]
    assert _collect_delivery_segment(rows) == [rows[0]]

    delivery_id = delivery_store.new_delivery_id()
    with engine.begin() as conn:
        delivery_store.insert_delivery(
            conn,
            delivery_id=delivery_id,
            session_id="ses_fsm",
            priority="p3",
            state="queued",
            snapshot=delivery_store.message_snapshot(
                scope_id=None,
                session_id="ses_fsm",
                platform="avibe",
                author="user",
                source="user",
                text="not original",
                author_id="remote:alice",
                message_kind=message_kind,
            ),
            dispatch_text="not original",
        )
    context = _context()
    manager._hydrate_delivery_context(context, _row(engine, delivery_id))
    assert context.message_kind == message_kind
    assert context.is_original_human_text is False


def test_dispatch_uses_current_session_route_without_mutating_delivery_provenance(
    managers,
) -> None:
    manager, _other, engine, _engine_b, _starts = managers
    captured: dict[str, object] = {}
    current = _context()
    current.platform_specific.update(
        {
            "vibe_agent_id": "agent-stable",
            "vibe_agent_name": "_pm-archived",
            "agent_session_target": {
                "id": "ses_fsm",
                "agent_id": "agent-stable",
                "agent_name": "_pm-archived",
                "agent_backend": "codex",
            },
        }
    )
    manager._build_context = lambda _session_id: current

    async def capture_run(_session_id, context, _text, **_kwargs):
        captured.update(context.platform_specific or {})
        _complete_capture_admission(context)

    manager._run = capture_run
    admitted = asyncio.run(
        manager.deliver(
            DeliveryRequest(
                session_id="ses_fsm",
                priority="p3",
                content="scheduled",
                source="harness",
                metadata={
                    SCHEDULED_PROVENANCE_KEY: {
                        "message_id": "scheduled:old",
                        "platform_specific": {
                            "vibe_agent_id": "agent-stable",
                            "vibe_agent_name": "pm",
                            "scheduled_target_agent_name": "pm",
                            "agent_session_target": {
                                "agent_id": "agent-stable",
                                "agent_name": "pm",
                            },
                            "task_trigger_kind": "agent_run",
                            "task_definition_id": "run-definition",
                        },
                    }
                },
            ),
            context=_context(),
        )
    )

    assert admitted.turn_id is not None
    assert captured["vibe_agent_id"] == "agent-stable"
    assert captured["vibe_agent_name"] == "_pm-archived"
    assert captured["agent_session_target"]["agent_name"] == "_pm-archived"
    with engine.connect() as conn:
        delivery = delivery_store.get_delivery(conn, str(admitted.delivery_id))
    assert delivery is not None
    provenance = json.loads(delivery["snapshot_json"])["metadata_json"]
    persisted = json.loads(provenance)[SCHEDULED_PROVENANCE_KEY]["platform_specific"]
    assert persisted["vibe_agent_name"] == "pm"


def test_terminal_evidence_cannot_accept_an_unproven_native_start(managers) -> None:
    manager, _other, engine, _engine_b, _starts = managers
    first = asyncio.run(
        manager.deliver(
            DeliveryRequest(session_id="ses_fsm", priority="p3", content="unproven"),
            context=_context(),
        )
    )
    second = asyncio.run(
        manager.deliver(
            DeliveryRequest(session_id="ses_fsm", priority="p3", content="queued"),
            context=_context(),
        )
    )
    assert first.turn_id is not None
    with engine.begin() as conn:
        conn.execute(
            update(agent_sessions)
            .where(agent_sessions.c.id == "ses_fsm")
            .values(agent_status="running")
        )

    terminal = manager._terminalize_durable_turn(
        first.turn_id,
        "failed",
        settled_by="terminal_result",
        evidence_kind="terminal_result_without_start_receipt",
    )

    with engine.connect() as conn:
        turn = delivery_store.get_turn(conn, first.turn_id)
        first_delivery = delivery_store.get_delivery(conn, str(first.delivery_id))
        second_delivery = delivery_store.get_delivery(conn, str(second.delivery_id))
        message_ids = list(conn.execute(select(messages.c.id)).scalars())
        status = conn.execute(
            select(agent_sessions.c.agent_status).where(
                agent_sessions.c.id == "ses_fsm"
            )
        ).scalar_one()
    assert terminal["changed"] is False
    assert terminal["reason"] == "start_acceptance_unproven"
    assert turn is not None and turn["state"] == "starting"
    assert first_delivery is not None and first_delivery["state"] == "claimed"
    assert second_delivery is not None and second_delivery["state"] == "queued"
    assert message_ids == []
    assert status == "running"


def test_terminal_transaction_claims_fifo_and_projects_running_atomically(managers) -> None:
    manager, _other, engine, _engine_b, _starts = managers
    turn_id, _ = asyncio.run(_activate(manager, text="active"))
    queued = asyncio.run(
        manager.deliver(
            DeliveryRequest(session_id="ses_fsm", priority="p3", content="next"),
            context=_context(),
        )
    )
    with engine.begin() as conn:
        conn.execute(
            update(agent_sessions)
            .where(agent_sessions.c.id == "ses_fsm")
            .values(agent_status="running")
        )

    terminal = manager._terminalize_durable_turn(
        turn_id,
        "completed",
        settled_by="test",
        evidence_kind="test_terminal",
    )

    assert terminal["successor_turn_id"]
    with engine.connect() as conn:
        successor = delivery_store.active_turn(conn, "ses_fsm")
        queued_row = delivery_store.get_delivery(conn, str(queued.delivery_id))
        status = conn.execute(
            select(agent_sessions.c.agent_status).where(
                agent_sessions.c.id == "ses_fsm"
            )
        ).scalar_one()
    assert successor is not None
    assert successor["id"] == terminal["successor_turn_id"]
    assert queued_row is not None and queued_row["turn_id"] == successor["id"]
    assert status == "running"


@pytest.mark.usefixtures("the_old_way")
@pytest.mark.parametrize("successor_kind", ["linked_p0", "start_replay", "fifo"])
def test_terminal_successor_selection_excludes_a_competing_admission(
    managers, monkeypatch, successor_kind,
) -> None:
    """#2706 B2: no connection can admit into a terminal/selection gap.

    The existing atomic projection test checks only the final state. Here a
    second manager actually requests SQLite's writer after the predecessor CAS,
    before selection of its intended successor. Splitting those writes into
    separate transactions would let that admission steal the next owner.
    """
    from sqlalchemy import event

    manager, contender, engine, contender_engine, _starts = managers

    async def prepare():
        if successor_kind == "start_replay":
            initial = await manager.deliver(
                DeliveryRequest(session_id="ses_fsm", priority="p3", content="replay"),
                context=_context(),
            )
            turn_id = str(initial.turn_id)
            with engine.begin() as conn:
                turn = delivery_store.get_turn(conn, turn_id)
                assert delivery_store.mark_start_unknown(
                    conn, turn_id, expected_version=int(turn["version"]),
                    receipt={"reason": "test_unknown_start"},
                ) is not None
            expected_delivery = str(initial.delivery_id)
        else:
            turn_id, context = await _activate(manager)
            expected_delivery = None
            if successor_kind == "linked_p0":
                holder = asyncio.create_task(asyncio.Event().wait())
                manager.in_flight["ses_fsm"] = Turn(
                    task=holder, context=context, logical_turn_id=turn_id,
                )
                try:
                    replacement = await manager.deliver(
                        DeliveryRequest(session_id="ses_fsm", priority="p0", content="replacement"),
                        context=_context(),
                    )
                    assert replacement.state == "waiting_terminal"
                    expected_delivery = str(replacement.delivery_id)
                finally:
                    manager.in_flight.pop("ses_fsm")
                    holder.cancel()
                    await asyncio.gather(holder, return_exceptions=True)
        # Give the later admission something it could claim incorrectly when a
        # linked P0/replay is not yet selected. Different authors keep the FIFO
        # and challenger from coalescing into the same start batch.
        queued = await manager.deliver(
            DeliveryRequest(session_id="ses_fsm", priority="p3", content="older FIFO", author_id="older"),
            context=_context(),
        )
        return turn_id, expected_delivery or str(queued.delivery_id)

    turn_id, expected_delivery = asyncio.run(prepare())
    snapshot_written = threading.Event()
    contender_at_writer = threading.Event()
    original_snapshot = manager._write_terminal_snapshot

    def snapshot_then_contend(conn, candidate, **kwargs):
        result = original_snapshot(conn, candidate, **kwargs)
        if candidate == turn_id and result.get("changed"):
            snapshot_written.set()
            assert contender_at_writer.wait(5), "competing admission never requested the writer"
        return result

    def observe_writer(_conn, _cursor, statement, _parameters, _context, _many):
        if statement.lstrip().upper().startswith("BEGIN IMMEDIATE"):
            contender_at_writer.set()

    def admit():
        assert snapshot_written.wait(5), "terminal snapshot never reached its transaction"
        return asyncio.run(contender.deliver(
            DeliveryRequest(session_id="ses_fsm", priority="p1", content="new admission", author_id="new"),
            context=_context(),
        ))

    monkeypatch.setattr(manager, "_write_terminal_snapshot", snapshot_then_contend)
    event.listen(contender_engine, "before_cursor_execute", observe_writer)
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            competing = pool.submit(admit)
            terminal = manager._terminalize_durable_turn(
                turn_id,
                "failed" if successor_kind == "start_replay" else "completed",
                settled_by=SETTLED_BY_TERMINAL_RESULT,
                evidence_kind="terminal_result",
                evidence={"result_text": "immutable result", "settles_run": True},
                replay_unknown_start=successor_kind == "start_replay",
            )
            admitted = competing.result(timeout=5)
    finally:
        event.remove(contender_engine, "before_cursor_execute", observe_writer)

    assert terminal["changed"] is True
    assert terminal["successor_turn_id"]
    assert admitted.state == "queued"
    with engine.connect() as conn:
        predecessor = delivery_store.get_turn(conn, turn_id)
        successor = delivery_store.active_turn(conn, "ses_fsm")
        selected = delivery_store.get_delivery(conn, expected_delivery)
        challenger = delivery_store.get_delivery(conn, str(admitted.delivery_id))
    assert predecessor["state"] == "terminal"
    assert json.loads(predecessor["terminal_evidence_json"])["result_text"] == "immutable result"
    assert successor["id"] == terminal["successor_turn_id"]
    assert selected["turn_id"] == successor["id"]
    assert selected["state"] == "claimed"
    assert challenger["state"] == "queued" and challenger["turn_id"] is None


def test_post_native_terminal_storage_failure_retains_owner_and_running_projection(
    managers,
    monkeypatch,
) -> None:
    manager, _other, engine, _engine_b, _starts = managers
    turn_id, context = asyncio.run(_activate(manager, text="active"))
    with engine.begin() as conn:
        conn.execute(
            update(agent_sessions)
            .where(agent_sessions.c.id == "ses_fsm")
            .values(agent_status="running")
        )

    def fail_terminal_write(*_args, **_kwargs):
        raise RuntimeError("injected terminal storage failure")

    monkeypatch.setattr(manager, "_write_terminal_snapshot", fail_terminal_write)
    manager.on_terminal_result(context, is_error=False)
    manager.on_terminal_delivery_complete(context)

    with engine.connect() as conn:
        turn = delivery_store.get_turn(conn, turn_id)
        status = conn.execute(
            select(agent_sessions.c.agent_status).where(agent_sessions.c.id == "ses_fsm")
        ).scalar_one()
    assert turn is not None and turn["state"] == "active"
    assert status == "running"


def test_terminal_output_persistence_failure_does_not_emit_empty_fallback(
    managers,
    monkeypatch,
) -> None:
    manager, _other, engine, _engine_b, _starts = managers
    turn_id, context = asyncio.run(_activate(manager, text="visible native result"))
    with engine.begin() as conn:
        conn.execute(
            update(agent_sessions)
            .where(agent_sessions.c.id == "ses_fsm")
            .values(agent_status="running")
        )
        initial = delivery_store.initial_deliveries_for_turn(conn, turn_id)[0]

    manager._run = SessionTurnManager._run.__get__(manager, SessionTurnManager)

    async def terminal_persistence_failure(_controller, dispatch_context, *_args, **_kwargs):
        set_dispatch_phase(dispatch_context, DISPATCH_PHASE_ATTEMPTING)
        manager.on_terminal_result(
            dispatch_context,
            is_error=False,
            terminal_evidence={"kind": "native_result"},
        )
        raise OSError("terminal output persistence failed")

    async def empty_fallback(_context, _message_type, _text, **_kwargs):
        manager.on_terminal_result(_context, is_error=True)
        manager.on_terminal_delivery_complete(_context)

    monkeypatch.setattr(
        "core.session_turns.dispatch_turn_with_outcome",
        terminal_persistence_failure,
    )
    manager.controller.emit_agent_message = AsyncMock(side_effect=empty_fallback)

    async def run() -> None:
        await manager._run(
            "ses_fsm",
            context,
            "visible native result",
            logical_turn_id=turn_id,
            delivery_id=str(initial["id"]),
            durable_preallocated=True,
        )
        await manager.in_flight["ses_fsm"].task

    asyncio.run(run())

    manager.controller.emit_agent_message.assert_not_awaited()
    with engine.connect() as conn:
        turn = delivery_store.get_turn(conn, turn_id)
        status = conn.execute(
            select(agent_sessions.c.agent_status).where(
                agent_sessions.c.id == "ses_fsm"
            )
        ).scalar_one()
    assert turn is not None and turn["state"] == "active"
    assert status == "running"


def test_model_hub_finalization_fences_native_start_after_durable_terminal(managers, monkeypatch, tmp_path):
    from core.handlers.model_hub.adapter import RawOutcomeKind
    from core.handlers.model_hub.turn_gateway import ModelHubTurnGateway
    from modules.agents.model_hub import ModelHubRuntimeRouter, bind_turn_mode
    from tests.test_model_hub_l3 import (
        FakeStreamResponse, LiveInvokeHandle, _canonicalize_fixed_test_routes,
        _outcome, _prepared_gateway_request, _service, _source,
    )
    from tests.test_model_hub_retention import HeldTerminalHandle, TERMINAL

    manager, _other, engine, _engine_b, _starts = managers
    manager._run = SessionTurnManager._run.__get__(manager, SessionTurnManager)
    _seed_session(engine, "ses_independent")
    source = _source("src_fencedturn", "Fenced finalization")
    held = HeldTerminalHandle(source.id)
    service = _service(tmp_path, sources=[source])
    model = _canonicalize_fixed_test_routes(service)["codex"]
    gateway = ModelHubTurnGateway(service)
    runtime = ModelHubRuntimeRouter(service=service, turn_gateway=gateway, overlay_path=tmp_path / "overlay.json")
    manager.controller.model_hub_runtime = runtime
    monkeypatch.setattr("core.handlers.model_hub.service.get_cached_sqlite_engine", lambda: engine)
    dispatched = []
    requests = []
    runners = []
    finalization_started = asyncio.Event()
    independent_done = asyncio.Event()
    original_settle = runtime.settle_turn

    def settle(*args, **kwargs):
        result = original_settle(*args, **kwargs)
        if result is not None:
            finalization_started.set()
        return result

    runtime.settle_turn = settle

    async def dispatch(_controller, context, text, **_kwargs):
        session_id = context.platform_specific["workbench_session_id"]
        turn_id = context.platform_specific["turn_token"]
        dispatched.append((text, turn_id))
        set_dispatch_phase(context, DISPATCH_PHASE_ATTEMPTING)
        context.platform_specific["agent_runtime_turn_token"] = f"runtime-{turn_id}"
        manager.on_native_start(context, backend="codex", runtime_key=f"key-{session_id}", runtime_turn_id=f"runtime-{turn_id}")
        if text == "first":
            bind_turn_mode(context, "hub")
            service.adapter.live_handles.append(held)
            request = _prepared_gateway_request(gateway, turn_id=turn_id, requested_model=model, source_id=source.id, stream=True)
            requests.append(asyncio.create_task(gateway._handle_request(request)))
            await held.at_end.wait()
        elif text == "second":
            assert service.provenance.latest_for_model("codex", model)["turn_id"] == dispatched[0][1]
            bind_turn_mode(context, "hub")
            service.adapter.live_handles.append(LiveInvokeHandle(
                _outcome(RawOutcomeKind.SUCCESS, status=200, source_id=source.id), (TERMINAL,)
            ))
            request = _prepared_gateway_request(gateway, turn_id=turn_id, requested_model=model, source_id=source.id, stream=True)
            await gateway._handle_request(request)
        manager.on_terminal_result(context, is_error=False)
        manager.on_terminal_delivery_complete(context)
        if text == "independent":
            independent_done.set()
        return TurnDispatchOutcome(error=None, settled_by=SETTLED_BY_TERMINAL_RESULT, backend_dispatch_attempted=True)

    monkeypatch.setattr("core.session_turns.dispatch_turn_with_outcome", dispatch)

    async def exercise():
        try:
            with patch("core.handlers.model_hub.turn_gateway.web.StreamResponse", side_effect=lambda **_kwargs: FakeStreamResponse()):
                first = await manager.deliver(DeliveryRequest(session_id="ses_fsm", priority="p3", content="first"), context=_context())
                old_runner = manager.in_flight["ses_fsm"].task
                runners.append(old_runner)
                await asyncio.wait_for(finalization_started.wait(), 5)
                with engine.connect() as conn:
                    assert delivery_store.get_turn(conn, first.turn_id)["state"] == "terminal"
                second = await manager.deliver(DeliveryRequest(session_id="ses_fsm", priority="p3", content="second"), context=_context())
                assert second.turn_id != first.turn_id
                assert manager.in_flight["ses_fsm"].task is old_runner
                assert [text for text, _ in dispatched] == ["first"]
                # A durable successor can be claimed, but cannot launch while
                # the departing Session runner still owns its Hub finalizer.
                assert not await manager._start_persisted_turn(second.turn_id)
                await manager.deliver(DeliveryRequest(session_id="ses_independent", priority="p3", content="independent"), context=_context("ses_independent"))
                independent = manager.in_flight["ses_independent"].task
                runners.append(independent)
                await asyncio.wait_for(independent_done.wait(), 5)
                await independent
                assert not old_runner.done()
                held.release.set()
                await asyncio.wait_for(old_runner, 5)
                successor = manager.in_flight.get("ses_fsm")
                if successor is not None:
                    runners.append(successor.task)
                    await asyncio.wait_for(successor.task, 5)
            assert [text for text, _ in dispatched] == ["first", "independent", "second"]
            assert service.provenance.latest_for_model("codex", model)["turn_id"] == second.turn_id
        finally:
            held.release.set()
            for runner in runners:
                if not runner.done():
                    runner.cancel()
            await asyncio.gather(*requests, *runners, return_exceptions=True)
            await gateway.close()

    asyncio.run(exercise())


def test_idle_turn_state_uses_one_read_connection(managers) -> None:
    manager, _, engine, _, _ = managers
    with (
        patch.object(engine, "connect", wraps=engine.connect) as connect,
        patch.object(engine, "begin", wraps=engine.begin) as begin,
        patch.object(manager, "_repair_ownerless_running_projection") as repair,
    ):
        assert manager.turn_state("ses_fsm")["foreground"] == "idle"
    connect.assert_called_once_with()
    begin.assert_not_called()
    repair.assert_not_called()


def test_count_queued_matches_operational_queue_without_decoding_snapshots(managers) -> None:
    _, _, engine, _, _ = managers
    with engine.begin() as conn:
        assert delivery_store.count_queued(conn, "ses_fsm") == 0
        for i, (key, priority, state, snapshot) in enumerate([
            (None, "p1", "queued", None),
            ("quota:ses_fsm", "p3", "queued", "{}"),
            ("quota-member:wait", "p3", "queued", "{}"),
            ("Quota-member:wait", "p3", "queued", "broken"),
            ("quota:other", "p3", "queued", "[]"),
            (None, "p3", "retired", None),
        ]):
            conn.execute(message_deliveries.insert().values(
                id=f"d{i}", session_id="ses_fsm", dedupe_key=key, priority=priority, state=state,
                snapshot_json=snapshot, snapshot_sha256="snapshot", dispatch_sha256="dispatch",
                submitted_at="2026-08-01", updated_at="2026-08-01",
            ))
        queued = delivery_store.list_queued(conn, "ses_fsm")
        assert [row["id"] for row in queued] == ["d0", "d3", "d4"]
        with patch.object(delivery_store, "delivery_payload", side_effect=AssertionError):
            assert delivery_store.count_queued(conn, "ses_fsm") == len(queued)
            assert delivery_store.count_queued(conn, "other") == 0


def test_turn_state_repairs_only_an_exact_ownerless_running_projection(managers) -> None:
    manager, _other, engine, _engine_b, _starts = managers
    with engine.begin() as conn:
        conn.execute(
            update(agent_sessions)
            .where(agent_sessions.c.id == "ses_fsm")
            .values(agent_status="running")
        )

    state = manager.turn_state("ses_fsm")

    assert state["in_flight"] is False
    assert state["recovered_agent_status"] is True
    with engine.connect() as conn:
        assert conn.execute(
            select(agent_sessions.c.agent_status).where(
                agent_sessions.c.id == "ses_fsm"
            )
        ).scalar_one() == "idle"


def test_older_reserved_submission_fences_later_queue_drain(managers) -> None:
    manager, _other, engine, _engine_b, starts = managers
    with engine.begin() as conn:
        for delivery_id, state, submitted_at in (
            ("msg_reserved_first", "reserved", "2026-08-01T00:00:01Z"),
            ("msg_queued_second", "queued", "2026-08-01T00:00:02Z"),
        ):
            delivery_store.insert_delivery(
                conn,
                delivery_id=delivery_id,
                session_id="ses_fsm",
                priority="p3",
                state=state,
                snapshot=delivery_store.message_snapshot(
                    scope_id=None,
                    session_id="ses_fsm",
                    platform="avibe",
                    author="user",
                    source="user",
                    message_type="user",
                    text=delivery_id,
                ),
                dispatch_text=delivery_id,
                now=submitted_at,
            )

    assert not asyncio.run(manager.drain_delivery_queue("ses_fsm"))
    assert starts == []
    assert _row(engine, "msg_reserved_first")["state"] == "reserved"
    assert _row(engine, "msg_queued_second")["state"] == "queued"


def test_idle_admission_still_respects_an_unresolved_reservation_fence(managers) -> None:
    manager, _other, engine, _engine_b, starts = managers
    with engine.begin() as conn:
        for delivery_id, state, submitted_at in (
            ("msg_older_backlog", "queued", "2026-08-01T00:00:01Z"),
            ("msg_reserved_fence", "reserved", "2026-08-01T00:00:02Z"),
        ):
            delivery_store.insert_delivery(
                conn,
                delivery_id=delivery_id,
                session_id="ses_fsm",
                priority="p3",
                state=state,
                snapshot=delivery_store.message_snapshot(
                    scope_id=None,
                    session_id="ses_fsm",
                    platform="avibe",
                    author="user",
                    source="user",
                    message_type="user",
                    text=delivery_id,
                ),
                dispatch_text=delivery_id,
                now=submitted_at,
            )
    admitted = asyncio.run(
        manager.deliver(
            DeliveryRequest(
                session_id="ses_fsm",
                priority="p3",
                content="new idle admission",
            ),
            context=_context(),
        )
    )

    assert admitted.state == "queued"
    assert [text for _turn, text in starts] == ["msg_older_backlog"]
    with engine.connect() as conn:
        active = delivery_store.active_turn(conn, "ses_fsm")
    assert active is not None
    assert active["initial_delivery_id"] == "msg_older_backlog"
    assert _row(engine, "msg_reserved_fence")["state"] == "reserved"


def test_terminal_between_p1_observation_and_claim_starts_same_submission_once(managers) -> None:
    """MESSAGE-DELIVERY-009: a stale active observation cannot steer or duplicate."""

    manager, terminal_manager, engine, _engine_b, starts = managers
    turn_id, _ = asyncio.run(_activate(manager))
    observed = threading.Event()
    release = threading.Event()
    steer_calls: list[str] = []

    def blocked_identity(_backend, _session_id, logical_id):
        observed.set()
        assert release.wait(5)
        return logical_id, f"native-{logical_id}"

    async def unexpected_steer(_backend, request):
        steer_calls.append(request.text)
        return steer_result(SteerOutcome.ACCEPTED)

    manager._active_identity = blocked_identity
    manager._steer = unexpected_steer
    with ThreadPoolExecutor(max_workers=2) as pool:
        future = pool.submit(
            asyncio.run,
            manager.deliver(
                DeliveryRequest(session_id="ses_fsm", priority="p1", content="follow-up"),
                context=_context(),
            ),
        )
        assert observed.wait(5)
        assert asyncio.run(terminal_manager.terminalize_turn(turn_id))
        release.set()
        outcome = future.result(timeout=5)

    delivery = _row(engine, str(outcome.delivery_id))
    assert outcome.state == "claimed"
    assert delivery["turn_id"] == outcome.turn_id
    assert steer_calls == []
    assert [text for started_turn, text in starts if started_turn == outcome.turn_id] == [
        "follow-up"
    ]
    with engine.connect() as conn:
        assert conn.execute(select(messages.c.id).where(messages.c.id == outcome.delivery_id)).first() is None


def test_p1_stale_observed_turn_does_not_retarget_replacement(managers) -> None:
    manager, replacement_manager, engine, _engine_b, starts = managers
    old_turn_id, _ = asyncio.run(_activate(manager))
    observed = threading.Event()
    release = threading.Event()
    steer_calls: list[tuple[str, str]] = []

    def blocked_identity(_backend, _session_id, logical_id):
        observed.set()
        assert release.wait(5)
        return logical_id, f"native-{logical_id}"

    async def unexpected_steer(_backend, request):
        steer_calls.append((request.expected_logical_turn_id, request.text))
        return steer_result(SteerOutcome.ACCEPTED)

    manager._active_identity = blocked_identity
    manager._steer = unexpected_steer
    with ThreadPoolExecutor(max_workers=2) as pool:
        future = pool.submit(
            asyncio.run,
            manager.deliver(
                DeliveryRequest(session_id="ses_fsm", priority="p1", content="stale-p1"),
                context=_context(),
            ),
        )
        assert observed.wait(5)
        assert asyncio.run(replacement_manager.terminalize_turn(old_turn_id))
        replacement_turn_id, _ = asyncio.run(
            _activate(replacement_manager, text="replacement-owner")
        )
        release.set()
        outcome = future.result(timeout=5)

    delivery = _row(engine, str(outcome.delivery_id))
    assert outcome.state == "queued"
    assert delivery["current_target_turn_id"] is None
    assert steer_calls == []
    assert [text for turn_id, text in starts if turn_id == replacement_turn_id] == [
        "replacement-owner"
    ]
    assert [text for _, text in starts].count("stale-p1") == 0


def test_two_empty_p1_requests_claim_exact_same_head_only(managers) -> None:
    """MESSAGE-DELIVERY-010: the losing head CAS cannot select head two."""

    first, second, engine, _engine_b, _starts = managers
    turn_id, _ = asyncio.run(_activate(first))
    for text in ("head-one", "head-two"):
        asyncio.run(
            first.deliver(
                DeliveryRequest(session_id="ses_fsm", priority="p3", content=text),
                context=_context(),
            )
        )
    barrier = threading.Barrier(2)
    steer_calls: list[str] = []

    def identity(_backend, _session, logical_id):
        barrier.wait(timeout=5)
        return logical_id, f"native-{logical_id}"

    async def accepted(_backend, request):
        steer_calls.append(request.text)
        return steer_result(SteerOutcome.ACCEPTED)

    for manager in (first, second):
        manager._active_identity = identity
        manager._steer = accepted
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = [
            future.result(timeout=5)
            for future in [
                pool.submit(
                    asyncio.run,
                    manager.deliver(
                        DeliveryRequest(session_id="ses_fsm", priority="p1", content=None),
                        context=_context(),
                    ),
                )
                for manager in (first, second)
            ]
        ]

    assert sorted(result.state for result in results) == ["accepted", "refused"]
    assert steer_calls == ["head-one\nhead-two"]
    queued = [row for row in _rows(engine) if row["state"] == "queued"]
    assert queued == []
    assert _row(engine, str(results[0].delivery_id))["turn_id"] in {None, turn_id}


def test_empty_p1_refuses_a_requested_delivery_that_is_not_the_head(managers) -> None:
    manager, _other, engine, _engine_b, _starts = managers
    asyncio.run(_activate(manager))
    queued = [
        asyncio.run(
            manager.deliver(
                DeliveryRequest(session_id="ses_fsm", priority="p3", content=text),
                context=_context(),
            )
        )
        for text in ("head-one", "head-two")
    ]
    manager._steer = AsyncMock(return_value=steer_result(SteerOutcome.ACCEPTED))

    result = asyncio.run(
        manager.deliver(
            DeliveryRequest(
                session_id="ses_fsm",
                priority="p1",
                content=None,
                expected_delivery_id=str(queued[1].delivery_id),
            ),
            context=_context(),
        )
    )

    assert result.state == "refused"
    assert result.reason == "stale_head"
    assert result.delivery_id == queued[1].delivery_id
    manager._steer.assert_not_awaited()
    assert [row["state"] for row in _rows(engine) if row["id"] in {
        queued[0].delivery_id,
        queued[1].delivery_id,
    }] == ["queued", "queued"]


def test_run_cancellation_retires_every_pre_write_delivery_state(managers) -> None:
    manager, _other, engine, _engine_b, _starts = managers
    turn_id, _ = asyncio.run(_activate(manager))
    delivery_ids = [delivery_store.new_delivery_id() for _ in range(2)]
    with engine.begin() as conn:
        rows = []
        for index, delivery_id in enumerate(delivery_ids):
            rows.append(
                delivery_store.insert_delivery(
                    conn,
                    delivery_id=delivery_id,
                    session_id="ses_fsm",
                    priority="p1",
                    state="reserved",
                    snapshot=delivery_store.message_snapshot(
                        scope_id=None,
                        session_id="ses_fsm",
                        platform="avibe",
                        author="harness",
                        source="harness",
                        message_type="harness",
                        text=f"cancel-{index}",
                    ),
                    dispatch_text=f"cancel-{index}",
                )
            )
        pending = delivery_store.open_pending_steer_batch(
            conn,
            deliveries=[rows[1]],
            turn_id=turn_id,
            attempt_id=delivery_store.new_attempt_id(),
        )
        assert len(pending) == 1
        assert delivery_store.retire_for_run_cancellation(
            conn, "ses_fsm", delivery_ids[0]
        )
        assert delivery_store.retire_for_run_cancellation(
            conn, "ses_fsm", delivery_ids[1]
        )

    with engine.connect() as conn:
        retired = [delivery_store.get_delivery(conn, delivery_id) for delivery_id in delivery_ids]
    assert [row["state"] for row in retired] == ["retired", "retired"]
    assert all(row["current_attempt_id"] is None for row in retired)
    assert all(row["current_target_turn_id"] is None for row in retired)


@pytest.mark.anyio
async def test_empty_p1_accepted_agent_run_joins_active_turn_ownership(managers) -> None:
    manager, _other, engine, _engine_b, _starts = managers
    turn_id, active_context = await _activate(manager)
    holder = asyncio.Event()
    holder_task = asyncio.create_task(holder.wait())
    manager.in_flight["ses_fsm"] = Turn(
        task=holder_task,
        context=active_context,
        logical_turn_id=turn_id,
    )
    sink_done = asyncio.Event()
    manager.register_turn_sink(
        "avibe::ses_fsm",
        on_chunk=AsyncMock(),
        done_event=sink_done,
        turn_token=turn_id,
        context=active_context,
    )
    run_id = "run-steered-fifo-head"
    now = "2026-08-01T00:00:00Z"
    with engine.begin() as conn:
        conn.execute(
            agent_runs.insert().values(
                id=run_id,
                definition_id=None,
                run_type="agent_run",
                status="running",
                cancel_requested=0,
                session_id="ses_fsm",
                created_at=now,
                updated_at=now,
                metadata_json="{}",
            )
        )

    queued = await manager.deliver(
        DeliveryRequest(
            session_id="ses_fsm",
            priority="p3",
            content="queued Agent Run prompt",
            source="harness",
            author="harness",
            message_type="harness",
            native_message_id=f"agent_run:{run_id}",
            metadata={
                "scheduled_provenance": {
                    "task_execution_id": run_id,
                    "platform_specific": {
                        "task_trigger_kind": "agent_run",
                        "task_execution_id": run_id,
                    },
                }
            },
        ),
        context=_context(),
    )
    assert queued.state == "queued"
    with engine.begin() as conn:
        conn.execute(
            update(agent_runs)
            .where(agent_runs.c.id == run_id)
            .values(delivery_id=queued.delivery_id)
        )
    manager._steer = AsyncMock(return_value=steer_result(SteerOutcome.ACCEPTED))

    accepted = await manager.deliver(
        DeliveryRequest(session_id="ses_fsm", priority="p1", content=None),
        context=_context(),
    )

    assert accepted.state == "accepted"
    with engine.connect() as conn:
        run = conn.execute(select(agent_runs).where(agent_runs.c.id == run_id)).mappings().one()
    assert run["status"] == "running"
    assert run["delivery_id"] == queued.delivery_id
    assert active_context.platform_specific["accepted_agent_run_ids"] == [run_id]
    assert manager.get_turn_sink("avibe::ses_fsm")["accepted_agent_run_ids"] == [run_id]

    manager.in_flight.pop("ses_fsm", None)
    manager.pop_turn_sink("avibe::ses_fsm", sink_done)
    holder_task.cancel()
    await asyncio.gather(holder_task, return_exceptions=True)


def test_empty_p1_refuses_when_exact_turn_changes_before_head_claim(managers) -> None:
    manager, replacement_manager, engine, _engine_b, _starts = managers
    old_turn_id, _ = asyncio.run(_activate(manager))
    queued = asyncio.run(
        manager.deliver(
            DeliveryRequest(session_id="ses_fsm", priority="p3", content="exact-head"),
            context=_context(),
        )
    )
    observed = threading.Event()
    release = threading.Event()
    steer_calls: list[str] = []

    def blocked_identity(_backend, _session_id, logical_id):
        observed.set()
        assert release.wait(5)
        return logical_id, f"native-{logical_id}"

    async def unexpected_steer(_backend, request):
        steer_calls.append(request.text)
        return steer_result(SteerOutcome.ACCEPTED)

    manager._active_identity = blocked_identity
    manager._steer = unexpected_steer
    with ThreadPoolExecutor(max_workers=2) as pool:
        future = pool.submit(
            asyncio.run,
            manager.deliver(
                DeliveryRequest(session_id="ses_fsm", priority="p1", content=None),
                context=_context(),
            ),
        )
        assert observed.wait(5)
        assert asyncio.run(replacement_manager.terminalize_turn(old_turn_id))
        asyncio.run(
            _activate(
                replacement_manager,
                text="replacement-owner",
                priority="p1",
            )
        )
        release.set()
        outcome = future.result(timeout=5)

    assert outcome.state == "refused"
    assert outcome.reason == "stale_head"
    assert _row(engine, str(queued.delivery_id))["state"] == "accepted"
    assert steer_calls == []


def test_p1_steer_uses_persisted_dispatch_text(managers, monkeypatch) -> None:
    manager, _other, engine, _engine_b, _starts = managers
    turn_id, _ = asyncio.run(_activate(manager))
    delivery_id = delivery_store.new_delivery_id()
    with engine.begin() as conn:
        delivery_store.insert_delivery(
            conn,
            delivery_id=delivery_id,
            session_id="ses_fsm",
            priority="p1",
            state="reserved",
            snapshot=delivery_store.message_snapshot(
                scope_id=None,
                session_id="ses_fsm",
                platform="avibe",
                author="user",
                source="user",
                text="display content",
            ),
            dispatch_text="canonical agent prompt",
        )
    manager._active_identity = lambda _b, _s, logical: (logical, f"native-{logical}")
    steer_calls: list[str] = []

    async def accepted(_backend, request):
        steer_calls.append(request.text)
        return steer_result(SteerOutcome.ACCEPTED)

    published: list[tuple[str, dict]] = []
    monkeypatch.setattr(
        "core.inbox_events.bus.publish",
        lambda event, payload: published.append((event, payload)),
    )
    manager._steer = accepted
    result = asyncio.run(
        manager.deliver(
            DeliveryRequest(
                session_id="ses_fsm",
                priority="p1",
                content="noncanonical retry payload",
                delivery_id=delivery_id,
            ),
            context=_context(),
        )
    )

    assert result.state == "accepted"
    assert steer_calls == ["canonical agent prompt"]
    row = _row(engine, delivery_id)
    assert row["turn_id"] == turn_id
    assert ("queue.updated", {"session_id": "ses_fsm"}) in published
    with engine.connect() as conn:
        materialized = conn.execute(
            select(messages.c.content_text).where(messages.c.id == delivery_id)
        ).scalar_one()
    assert materialized == "display content"


def test_steer_acceptance_materializes_message_before_show_event_link(managers) -> None:
    """MESSAGE-DELIVERY-310: acceptance satisfies the Show event Message FK."""

    manager, _other, engine, _engine_b, _starts = managers
    turn_id, _ = asyncio.run(_activate(manager))
    delivery_id = delivery_store.new_delivery_id()
    with engine.begin() as conn:
        delivery_store.insert_delivery(
            conn,
            delivery_id=delivery_id,
            session_id="ses_fsm",
            priority="p1",
            state="reserved",
            snapshot=delivery_store.message_snapshot(
                scope_id=None,
                session_id="ses_fsm",
                platform="avibe",
                author="user",
                source="show_annotation",
                text="accepted annotation",
            ),
            dispatch_text="accepted annotation",
        )
        conn.execute(
            show_session_events.insert().values(
                id="show_evt_steer_acceptance",
                session_id="ses_fsm",
                event_type="human.annotation.created",
                actor="human",
                scope="page",
                anchor_json="{}",
                payload_json="{}",
                transcript_text="accepted annotation",
                message_id=None,
                delivery_id=delivery_id,
                created_at="2026-08-07T00:00:00+00:00",
            )
        )

    manager._active_identity = lambda _b, _s, logical: (logical, f"native-{logical}")

    async def accepted(_backend, _request):
        return steer_result(SteerOutcome.ACCEPTED)

    manager._steer = accepted
    result = asyncio.run(
        manager.deliver(
            DeliveryRequest(
                session_id="ses_fsm",
                priority="p1",
                content="ignored retry payload",
                delivery_id=delivery_id,
            ),
            context=_context(),
        )
    )

    assert result.state == "accepted"
    assert result.turn_id == turn_id
    with engine.connect() as conn:
        assert conn.execute(
            select(show_session_events.c.message_id).where(
                show_session_events.c.id == "show_evt_steer_acceptance"
            )
        ).scalar_one() == delivery_id
        assert conn.execute(
            select(messages.c.id).where(messages.c.id == delivery_id)
        ).scalar_one() == delivery_id


def test_lost_accepted_receipt_materializes_from_exact_restart_evidence(
    managers,
    monkeypatch,
) -> None:
    """MESSAGE-DELIVERY-011: accepted evidence recovers without adapter reconciliation."""

    first, restarted, engine, _engine_b, _starts = managers
    turn_id, _ = asyncio.run(_activate(first))
    first._active_identity = lambda _b, _s, logical: (logical, f"native-{logical}")
    calls = 0

    async def accepted(_backend, _request):
        nonlocal calls
        calls += 1
        return steer_result(SteerOutcome.ACCEPTED)

    first._steer = accepted
    original = delivery_store.materialize_steer_acceptance

    def lose_receipt(*args, **kwargs):
        raise OSError("simulated receipt fsync loss")

    monkeypatch.setattr(delivery_store, "materialize_steer_acceptance", lose_receipt)
    outcome = asyncio.run(
        first.deliver(
            DeliveryRequest(session_id="ses_fsm", priority="p1", content="accepted once"),
            context=_context(),
        )
    )
    monkeypatch.setattr(delivery_store, "materialize_steer_acceptance", original)
    persisted = _row(engine, str(outcome.delivery_id))
    assert persisted["state"] == "reconciling_steer"
    assert persisted["current_receipt_outcome"] == "accepted"
    restarted._active_identity = lambda _b, _s, logical: (logical, f"native-{logical}")
    restarted._reconcile_steer_attempt = AsyncMock(
        side_effect=AssertionError("accepted evidence must not reconcile")
    )
    asyncio.run(restarted.recover_durable_delivery_state())

    row = _row(engine, str(outcome.delivery_id))
    assert calls == 1
    restarted._reconcile_steer_attempt.assert_not_awaited()
    assert row["state"] == "accepted"
    assert row["turn_id"] == turn_id
    assert row["current_attempt_id"] is None
    with engine.connect() as conn:
        message = conn.execute(
            select(messages).where(messages.c.id == row["message_id"])
        ).mappings().one()
    assert message["content_text"] == "accepted once"


def test_observation_recovery_materializes_persisted_accepted_receipt_without_reconcile(
    managers,
    monkeypatch,
) -> None:
    """MESSAGE-DELIVERY-311: observation recovery consumes accepted evidence directly."""

    first, restarted, engine, _engine_b, _starts = managers
    turn_id, _ = asyncio.run(_activate(first))
    first._active_identity = lambda _b, _s, logical: (logical, f"native-{logical}")
    first._steer = AsyncMock(return_value=steer_result(SteerOutcome.ACCEPTED))
    original = delivery_store.materialize_steer_acceptance

    def lose_receipt(*_args, **_kwargs):
        raise OSError("simulated receipt fsync loss")

    monkeypatch.setattr(
        delivery_store,
        "materialize_steer_acceptance",
        lose_receipt,
    )
    outcome = asyncio.run(
        first.deliver(
            DeliveryRequest(session_id="ses_fsm", priority="p1", content="observed"),
            context=_context(),
        )
    )
    monkeypatch.setattr(delivery_store, "materialize_steer_acceptance", original)
    observations, _ = restarted.scan_runtime_delivery_recovery(
        limit=10,
        occupied=frozenset(),
    )
    observation = next(
        item for item in observations if item.delivery_id == str(outcome.delivery_id)
    )
    restarted._reconcile_steer_attempt = AsyncMock(
        side_effect=AssertionError("accepted evidence must not reconcile")
    )

    assert asyncio.run(restarted.recover_runtime_delivery_observation(observation))
    restarted._reconcile_steer_attempt.assert_not_awaited()
    row = _row(engine, str(outcome.delivery_id))
    assert row["state"] == "accepted"
    assert row["turn_id"] == turn_id


def test_accepted_receipt_recovery_preserves_attempt_batch_and_run_attachment(
    managers,
    monkeypatch,
) -> None:
    """MESSAGE-DELIVERY-313: accepted batch recovery retains Turn participants."""

    first, restarted, engine, _engine_b, _starts = managers
    original = delivery_store.materialize_steer_acceptance
    run_id = "run-accepted-receipt-batch"

    async def run() -> tuple[str, list[str], MessageContext]:
        turn_id, active_context = await _activate(first)
        queued = [
            await first.deliver(
                DeliveryRequest(
                    session_id="ses_fsm",
                    priority="p3",
                    content=text,
                    source="harness",
                    author="harness",
                    message_type="harness",
                ),
                context=_context(),
            )
            for text in ("batch one", "batch two")
        ]
        now = "2026-08-11T00:00:00Z"
        with engine.begin() as conn:
            conn.execute(
                agent_runs.insert().values(
                    id=run_id,
                    definition_id=None,
                    run_type="agent_run",
                    status="running",
                    cancel_requested=0,
                    session_id="ses_fsm",
                    delivery_id=queued[1].delivery_id,
                    created_at=now,
                    updated_at=now,
                    metadata_json="{}",
                )
            )
        first._steer = AsyncMock(return_value=steer_result(SteerOutcome.ACCEPTED))

        def lose_receipt(*_args, **_kwargs):
            raise OSError("simulated receipt fsync loss")

        monkeypatch.setattr(
            delivery_store,
            "materialize_steer_acceptance",
            lose_receipt,
        )
        await first.deliver(
            DeliveryRequest(session_id="ses_fsm", priority="p1", content=None),
            context=_context(),
        )
        monkeypatch.setattr(
            delivery_store,
            "materialize_steer_acceptance",
            original,
        )
        delivery_ids = [str(item.delivery_id) for item in queued]
        persisted = [_row(engine, delivery_id) for delivery_id in delivery_ids]
        assert {row["state"] for row in persisted} == {"reconciling_steer"}
        assert {row["current_receipt_outcome"] for row in persisted} == {
            "accepted"
        }
        assert len({row["current_attempt_id"] for row in persisted}) == 1

        holder = asyncio.create_task(asyncio.Event().wait())
        restarted.in_flight["ses_fsm"] = Turn(
            task=holder,
            context=active_context,
            logical_turn_id=turn_id,
        )
        restarted._reconcile_steer_attempt = AsyncMock(
            side_effect=AssertionError("accepted evidence must not reconcile")
        )
        await restarted.recover_durable_delivery_state()
        holder.cancel()
        await asyncio.gather(holder, return_exceptions=True)
        return turn_id, delivery_ids, active_context

    turn_id, delivery_ids, active_context = asyncio.run(run())
    restarted._reconcile_steer_attempt.assert_not_awaited()
    accepted = [_row(engine, delivery_id) for delivery_id in delivery_ids]
    assert {row["state"] for row in accepted} == {"accepted"}
    assert {row["turn_id"] for row in accepted} == {turn_id}
    assert len({row["message_id"] for row in accepted}) == 1
    assert [row["turn_position"] for row in accepted] == [1, 2]
    assert active_context.platform_specific["accepted_agent_run_ids"] == [run_id]


def test_missing_restart_evidence_keeps_unknown_without_resteer(
    managers,
) -> None:
    """MESSAGE-DELIVERY-312: Unknown steer evidence remains unreplayed while reconciliation stays conservative."""

    first, restarted, engine, _engine_b, _starts = managers
    turn_id, _ = asyncio.run(_activate(first))
    first._active_identity = lambda _b, _s, logical: (logical, f"native-{logical}")
    steer_calls = 0
    reconciliation_calls = 0

    async def unknown(_backend, _request):
        nonlocal steer_calls
        steer_calls += 1
        return steer_result(SteerOutcome.UNKNOWN, reason="evidence_unavailable")

    first._steer = unknown
    outcome = asyncio.run(
        first.deliver(
            DeliveryRequest(session_id="ses_fsm", priority="p1", content="still unknown"),
            context=_context(),
        )
    )
    restarted._active_identity = lambda _b, _s, logical: (logical, f"native-{logical}")

    async def reconcile(_backend, request):
        nonlocal reconciliation_calls
        reconciliation_calls += 1
        assert request.expected_logical_turn_id == turn_id
        return steer_result(SteerOutcome.UNKNOWN, reason="evidence_unavailable")

    restarted._reconcile_steer_attempt = reconcile
    asyncio.run(restarted.recover_durable_delivery_state())

    row = _row(engine, str(outcome.delivery_id))
    assert steer_calls == 1
    assert reconciliation_calls == 1
    assert row["state"] == "reconciling_steer"
    assert row["current_target_turn_id"] == turn_id
    assert row["current_receipt_outcome"] == "unknown"
    with engine.connect() as conn:
        assert conn.execute(select(messages.c.id).where(messages.c.id == row["id"])).first() is None


def test_definitive_refusal_racing_idle_drain_starts_same_delivery_once(managers) -> None:
    """MESSAGE-DELIVERY-012: refusal fallback and drain share one writer claim."""

    manager, drainer, engine, _engine_b, starts = managers
    turn_id, _ = asyncio.run(_activate(manager))
    manager._active_identity = lambda _b, _s, logical: (logical, f"native-{logical}")
    adapter_called = threading.Event()
    release_adapter = threading.Event()

    async def refused(_backend, _request):
        adapter_called.set()
        await asyncio.to_thread(release_adapter.wait, 5)
        return steer_result(SteerOutcome.REFUSED, reason="not_steerable")

    manager._steer = refused

    async def race():
        task = asyncio.create_task(
            manager.deliver(
                DeliveryRequest(session_id="ses_fsm", priority="p1", content="fallback"),
                context=_context(),
            )
        )
        assert await asyncio.to_thread(adapter_called.wait, 5)
        assert await drainer.terminalize_turn(turn_id)
        concurrent_drain = asyncio.create_task(drainer.drain_delivery_queue("ses_fsm"))
        release_adapter.set()
        return await task, await concurrent_drain

    outcome, _ = asyncio.run(race())
    row = _row(engine, str(outcome.delivery_id))
    assert row["state"] == "claimed"
    matching_starts = [item for item in starts if item[1] == "fallback"]
    assert len(matching_starts) == 1
    assert matching_starts[0][0] == row["turn_id"]


def test_definitive_p1_refusal_stays_behind_the_started_fifo_head(managers) -> None:
    manager, _other, engine, _engine_b, starts = managers
    turn_id, _ = asyncio.run(_activate(manager))
    older = asyncio.run(
        manager.deliver(
            DeliveryRequest(session_id="ses_fsm", priority="p3", content="older backlog"),
            context=_context(),
        )
    )
    entered = threading.Event()
    release = threading.Event()

    async def refused(_backend, _request):
        entered.set()
        await asyncio.to_thread(release.wait, 5)
        return steer_result(SteerOutcome.REFUSED, reason="not_steerable")

    manager._steer = refused

    async def race():
        pending = asyncio.create_task(
            manager.deliver(
                DeliveryRequest(session_id="ses_fsm", priority="p1", content="fallback"),
                context=_context(),
            )
        )
        assert await asyncio.to_thread(entered.wait, 5)
        assert await manager.terminalize_turn(turn_id)
        release.set()
        return await pending

    fallback = asyncio.run(race())
    older_row = _row(engine, str(older.delivery_id))
    fallback_row = _row(engine, str(fallback.delivery_id))
    assert older_row["state"] == "claimed"
    assert fallback_row["state"] == "queued"
    assert [text for _turn, text in starts].count("older backlog") == 1


def test_p0_successor_persistence_failure_never_calls_stop(managers, monkeypatch) -> None:
    """MESSAGE-DELIVERY-013: successor Delivery and Turn commit before Stop."""

    manager, _other, engine, _engine_b, _starts = managers

    async def run() -> None:
        turn_id, context = await _activate(manager)
        holder = asyncio.create_task(asyncio.Event().wait())
        manager.in_flight["ses_fsm"] = Turn(
            task=holder,
            context=context,
            logical_turn_id=turn_id,
        )
        original = delivery_store.insert_turn

        def fail_waiting(conn, **kwargs):
            if kwargs.get("state") == "waiting":
                raise OSError("simulated successor persistence failure")
            return original(conn, **kwargs)

        monkeypatch.setattr(delivery_store, "insert_turn", fail_waiting)
        try:
            with pytest.raises(OSError, match="successor persistence"):
                await manager.deliver(
                    DeliveryRequest(session_id="ses_fsm", priority="p0", content="replacement"),
                    context=_context(),
                )
        finally:
            holder.cancel()
            await asyncio.gather(holder, return_exceptions=True)

    asyncio.run(run())
    assert manager.controller.command_handler.handle_stop.await_count == 0
    assert all(row["dispatch_text"] != "replacement" for row in _rows(engine))


def test_definitive_p0_refusal_leaves_backlog_behind_the_active_turn(managers) -> None:
    manager, _other, engine, _engine_b, _starts = managers

    async def run() -> None:
        turn_id, context = await _activate(manager)
        queued = await manager.deliver(
            DeliveryRequest(session_id="ses_fsm", priority="p3", content="backlog"),
            context=_context(),
        )
        holder = asyncio.create_task(asyncio.Event().wait())
        manager.in_flight["ses_fsm"] = Turn(
            task=holder,
            context=context,
            logical_turn_id=turn_id,
        )

        async def refused(stop_context):
            stop_context.platform_specific["stop_failure_reason"] = "refused"
            return False

        manager.controller.command_handler.handle_stop = AsyncMock(side_effect=refused)
        try:
            result = await manager.deliver(
                DeliveryRequest(session_id="ses_fsm", priority="p0", content=None),
                context=context,
            )
        finally:
            holder.cancel()
            await asyncio.gather(holder, return_exceptions=True)
        assert result.state == "refused"
        return str(queued.delivery_id), turn_id

    queued_id, turn_id = asyncio.run(run())
    with engine.connect() as conn:
        active = delivery_store.active_turn(conn, "ses_fsm")
    assert active is not None and active["id"] == turn_id
    assert _row(engine, queued_id)["state"] == "queued"


def test_refused_replacement_releases_its_control_ownership(managers) -> None:
    manager, _other, engine, _engine_b, _starts = managers

    async def run() -> tuple[str, str]:
        turn_id, context = await _activate(manager)
        holder = asyncio.create_task(asyncio.Event().wait())
        manager.in_flight["ses_fsm"] = Turn(
            task=holder,
            context=context,
            logical_turn_id=turn_id,
        )

        async def refused(stop_context):
            stop_context.platform_specific["stop_failure_reason"] = "refused"
            return False

        manager.controller.command_handler.handle_stop = AsyncMock(side_effect=refused)
        try:
            result = await manager.deliver(
                DeliveryRequest(
                    session_id="ses_fsm",
                    priority="p0",
                    content="replacement",
                ),
                context=_context(),
            )
        finally:
            holder.cancel()
            await asyncio.gather(holder, return_exceptions=True)
        assert result.state == "queued"
        return turn_id, str(result.delivery_id)

    turn_id, replacement_delivery_id = asyncio.run(run())
    with engine.connect() as conn:
        active = delivery_store.get_turn(conn, turn_id)
    assert active is not None
    assert active["state"] == "active"
    assert active["control_state"] == "refused"
    assert active["control_mode"] is None
    assert active["control_successor_turn_id"] is None
    assert active["control_successor_delivery_id"] is None
    assert _row(engine, replacement_delivery_id)["state"] == "queued"


def test_empty_p0_uses_the_control_slot_without_creating_a_message_delivery(managers) -> None:
    manager, _other, engine, _engine_b, _starts = managers

    async def run() -> None:
        turn_id, context = await _activate(manager)
        holder = asyncio.create_task(asyncio.Event().wait())
        manager.in_flight["ses_fsm"] = Turn(
            task=holder,
            context=context,
            logical_turn_id=turn_id,
        )
        before = {row["id"] for row in _rows(engine)}
        try:
            result = await manager.deliver(
                DeliveryRequest(session_id="ses_fsm", priority="p0", content=None),
                context=context,
            )
            assert result.state == "waiting_terminal"
            with engine.connect() as conn:
                controlled = delivery_store.get_turn(conn, turn_id)
            assert controlled is not None
            assert controlled["control_mode"] == "stop_only"
            assert {row["id"] for row in _rows(engine)} == before
        finally:
            holder.cancel()
            await asyncio.gather(holder, return_exceptions=True)

    asyncio.run(run())


@pytest.mark.anyio
@pytest.mark.parametrize("person_stop", [True, False])
async def test_cancel_without_runtime_resumes_only_eligible_input(managers, person_stop):
    """MESSAGE-DELIVERY-022: Stop skips this input and starts the next, not a Session pause."""
    manager, _, engine, _, starts = managers
    first = await manager.deliver(DeliveryRequest(session_id="ses_fsm", priority="p3", content="please check"), context=_context())
    if person_stop:
        later = await manager.deliver(DeliveryRequest(
            session_id="ses_fsm", priority="p3", content="next question",
        ), context=_context())
        assert _row(engine, later.delivery_id)["state"] == "queued"
    manager._active_identity = lambda *_: None
    assert (await manager.cancel("ses_fsm", person_stop=person_stop))["reason"] == "runtime_gone"
    row = _row(engine, first.delivery_id)
    if person_stop:
        assert row["state"] == "retired"
        successor = _row(engine, later.delivery_id)
        assert successor["state"] == "claimed"
        assert starts == [(first.turn_id, "please check"), (successor["turn_id"], "next question")]
        return
    assert (row["state"], row["priority"]) == ("claimed", "p1")
    assert row["turn_id"] != first.turn_id
    assert starts == [(first.turn_id, "please check"), (row["turn_id"], "please check")]


@pytest.mark.anyio
@pytest.mark.parametrize("order", ["receipt_first", "terminal_first", "recovery", "intervening_fence"])
async def test_refused_bot_input_starts_before_older_harness_work(managers, monkeypatch, order):
    """MESSAGE-DELIVERY-339: a Turn ending during the steer can't give the next slot away."""
    manager, _, engine, _, starts = managers
    _seed_session(engine, "ses_main")
    context = _context("ses_main")
    first = await manager.deliver(DeliveryRequest(session_id="ses_main", priority="p1", content="first"), context=context)
    context.platform_specific["turn_token"] = first.turn_id
    context.platform_specific["agent_runtime_turn_token"] = "runtime"
    manager._active_identity = lambda backend, session, logical: (logical, f"native-{logical}")
    manager.on_native_start(context, backend="codex", runtime_key="key", runtime_turn_id="runtime")
    older = await manager.deliver(DeliveryRequest(
        session_id="ses_main", priority="p3", source="harness", author="harness", content="scheduled",
    ), context=_context("ses_main"))

    if order == "intervening_fence":
        manager._steer = AsyncMock(return_value=steer_result(SteerOutcome.UNKNOWN))
        fence = await manager.deliver(DeliveryRequest(
            session_id="ses_main", priority="p1", source="harness", content="uncertain",
        ), context=_context("ses_main"))
        assert fence.state == "reconciling_steer"

    async def refuse(backend, request):
        if order == "terminal_first":
            assert await manager.terminalize_turn(first.turn_id)
        return steer_result(SteerOutcome.REFUSED, reason="run_closed")

    manager._steer = refuse
    person = await manager.deliver(DeliveryRequest(
        session_id="ses_main", priority="p1", content="please check",
    ), context=_context("ses_main"))
    if order == "intervening_fence":
        assert await manager.terminalize_turn(first.turn_id)
        with engine.connect() as conn:  # The next Turn cannot begin yet: it waits, and the page says so.
            assert not delivery_store.starts_next_turn(conn, delivery_store.get_delivery(conn, person.delivery_id))
        assert starts == [(first.turn_id, "first")]
        await manager._finish_steer(fence.delivery_id, steer_result(SteerOutcome.REFUSED), context=None)
    elif order != "terminal_first":
        with engine.connect() as conn:
            assert delivery_store.ordering_head(conn, "ses_main")["id"] == person.delivery_id
            assert delivery_store.list_queued(conn, "ses_main")[0]["id"] == person.delivery_id
            # The page is told that the next Turn begins with it, so it is not shown as undelivered. What waits is.
            shown = {row["id"]: row for row in delivery_store.list_queued(conn, "ses_main", include_steering=True)}
            assert (shown[person.delivery_id]["state"], shown[person.delivery_id].get("next_turn")) == ("queued", True)
            assert "next_turn" not in shown[older.delivery_id]
            row = delivery_store.get_delivery(conn, person.delivery_id)
            assert delivery_store.public_delivery_payload(row, conn)["next_turn"] is True
            # A later Turn that began without it is one it waits for.
            passed_over = {**row, "delivery_history_json": row["delivery_history_json"].replace(first.turn_id, "trn_before")}
            assert not delivery_store.starts_next_turn(conn, passed_over)
        if order == "recovery":
            await manager._terminalize_durable_turn_async(
                first.turn_id, "completed", settled_by="terminal_result", evidence_kind="terminal_result",
                resume_successors=False,
            )
            with engine.connect() as conn:
                row = delivery_store.get_delivery(conn, person.delivery_id)
                assert delivery_store.starts_next_turn(conn, row)
                with monkeypatch.context() as held:  # Held until its owner retries it: that is waiting.
                    held.setattr(delivery_store, "explicit_start_retry_receipt", lambda _head: {"reason": "model_supply_refusal"})
                    assert not delivery_store.starts_next_turn(conn, row)
            [observation], _ = manager.scan_runtime_delivery_recovery(limit=10, occupied=frozenset())
            assert observation.delivery_id == person.delivery_id
            assert await manager.recover_runtime_delivery_observation(observation)
            assert not await manager.recover_runtime_delivery_observation(observation)
        else:
            assert await manager.terminalize_turn(first.turn_id)
    row = _row(engine, person.delivery_id)
    assert (row["state"], row["priority"]) == ("claimed", "p1")
    assert starts == [(first.turn_id, "first"), (row["turn_id"], "please check")]
    assert _row(engine, older.delivery_id)["state"] == "queued"


@pytest.mark.parametrize("over", [False, True])
@pytest.mark.parametrize("met", [
    ("refused", "run_closed"), ("refused", "runtime_closing"), ("not_active", "no_matching_active_turn"),
    ("refused", "unsupported"),  # The program takes nothing while it works: that is waiting, until the Turn is over.
])
@pytest.mark.parametrize("rows, begins", [
    ([("a", {}), ("b", {})], ["a", "b"]),  # Both sent while it ended: one batch.
    ([("older", None), ("a", {})], []),  # An older input goes first, as a Turn of its own.
    ([("a", {}), ("other_room", {"room_id": "topk7m2x9qf4c"})], ["a"]),
    ([("a", {"native_message_id": "im-1"}), ("b", {"native_message_id": "im-2"})], ["a"]),
])
def test_only_what_the_next_turn_takes_is_told_to_begin_it(managers, rows, begins, met, over):
    """MESSAGE-DELIVERY-339: the page's answer is the batch the next Turn claims, whether or not the last one is over."""
    from core.session_turns import _collect_delivery_segment

    manager, _, engine, _, _ = managers
    turn, _ = asyncio.run(_activate(manager))
    with engine.begin() as conn:
        for index, (key, given) in enumerate(rows):
            person = given is not None
            delivery_store.insert_delivery(
                conn, delivery_id=key, session_id="ses_fsm", priority="p3", state="queued", dispatch_text=key,
                now=f"2026-12-30T04:22:{index:02d}Z", snapshot=delivery_store.message_snapshot(
                    scope_id=None, session_id="ses_fsm", platform="avibe", author="user" if person else "harness",
                    source="user" if person else "harness", message_type="user" if person else "harness", text=key, **(given or {}),
                ),
                history_event={"kind": "steer", "outcome": met[0], "turn_id": turn, "receipt": {"reason": met[1]}} if person else None,
            )
        if over:
            conn.execute(update(session_turns).where(session_turns.c.id == turn).values(
                state="terminal", terminal_outcome="completed", terminal_at="2026-12-30T04:22:31Z",
            ))
    with engine.connect() as conn:
        told = [row["id"] for row in delivery_store.list_queued(conn, "ses_fsm", include_steering=True) if row.get("next_turn")]
        claimed = [row["id"] for row in _collect_delivery_segment(delivery_store.claimable_fifo_prefix(conn, "ses_fsm"))]
    assert begins == [key for key in claimed if key != "older"]
    assert told == ([] if met[1] == "unsupported" and not over else begins)


@pytest.mark.parametrize("source,person_stop", [("user", True), ("user", False), ("harness", True)])
def test_stop_cancels_a_starting_turn_before_native_write(managers, monkeypatch, source, person_stop) -> None:
    """MESSAGE-DELIVERY-022: a person's Stop never replays the unwritten input."""

    manager, _other, engine, _engine_b, starts = managers
    capture_successor = manager._run
    manager._run = SessionTurnManager._run.__get__(manager, SessionTurnManager)
    manager.controller.emit_agent_message = AsyncMock()
    settle_calls: list[tuple[list[str], str]] = []

    def settle_runs(run_ids, *, settled_by):
        settle_calls.append((run_ids, settled_by))

    manager.controller.scheduled_task_service = SimpleNamespace(
        settle_agent_runs_without_result=settle_runs,
    )
    dispatch_entered = asyncio.Event()
    stop_intent_seen: list[tuple[bool, bool | None]] = []

    async def blocked_prewrite_dispatch(_controller, dispatch_context, *_args, **_kwargs):
        dispatch_evidence = set_dispatch_phase(
            dispatch_context,
            DISPATCH_PHASE_PREWRITE,
        )
        dispatch_entered.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            stop_intent_seen.append((
                prewrite_user_stop_requested(dispatch_context), claim_prewrite_stop_receipt(dispatch_context),
            ))
            # OpenCode absorbs cancellation after cleaning up its inner request
            # task, so lock that adapter behavior into the shared Stop contract.
            return TurnDispatchOutcome(
                error=None,
                settled_by=None,
                backend_dispatch_attempted=False,
            )

    monkeypatch.setattr(
        "core.session_turns.dispatch_turn_with_outcome",
        blocked_prewrite_dispatch,
    )

    async def run() -> tuple[dict, str, str]:
        context = _context()
        admitted = await manager.deliver(
            DeliveryRequest(
                session_id="ses_fsm",
                priority="p3",
                content="stop before native write",
                source=source,
            ),
            context=context,
        )
        assert admitted.turn_id and admitted.delivery_id
        await asyncio.wait_for(dispatch_entered.wait(), timeout=1.0)
        manager._run = capture_successor
        if source == "harness":
            manager.in_flight["ses_fsm"].context.platform_specific["task_execution_id"] = "run-stop-prewrite"
        stopped = await manager.cancel("ses_fsm", person_stop=person_stop)
        return stopped, str(admitted.turn_id), str(admitted.delivery_id)

    stopped, turn_id, delivery_id = asyncio.run(run())

    assert stopped == {
        "ok": True,
        "session_id": "ses_fsm",
        "status": "stale_released",
        "reason": "prewrite_canceled",
    }
    assert "ses_fsm" not in manager.in_flight
    manager.controller.command_handler.handle_stop.assert_not_awaited()
    manager.controller.emit_agent_message.assert_not_awaited()
    assert stop_intent_seen == [(True, person_stop)]
    assert settle_calls == ([(["run-stop-prewrite"], SETTLED_BY_STOPPED)] if source == "harness" else [])
    with engine.connect() as conn:
        turn = delivery_store.get_turn(conn, turn_id)
    assert turn is not None
    assert turn["state"] == "terminal"
    assert turn["terminal_outcome"] == "not_written"
    assert turn["settled_by"] == SETTLED_BY_STOPPED
    if source == "user" and not person_stop:
        successor = _row(engine, delivery_id)
        assert (successor["state"], successor["priority"]) == ("claimed", "p1")
        assert starts == [(successor["turn_id"], "stop before native write")]
        return
    assert not starts
    retired = _row(engine, delivery_id)
    assert retired["state"] == "retired"
    history = json.loads(retired["delivery_history_json"])["events"]
    assert history[-1]["outcome"] == "canceled"


def test_prewrite_replacement_returns_the_successor_delivery_state(
    managers,
    monkeypatch,
) -> None:
    """A prewrite P0 replacement reports the state of its own successor."""

    manager, _other, engine, _engine_b, _starts = managers
    manager._run = SessionTurnManager._run.__get__(manager, SessionTurnManager)
    manager.controller.emit_agent_message = AsyncMock()
    dispatch_entered = asyncio.Event()

    async def blocked_prewrite_dispatch(_controller, dispatch_context, *_args, **_kwargs):
        set_dispatch_phase(dispatch_context, DISPATCH_PHASE_PREWRITE)
        dispatch_entered.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            return TurnDispatchOutcome(
                error=None,
                settled_by=None,
                backend_dispatch_attempted=False,
            )

    monkeypatch.setattr(
        "core.session_turns.dispatch_turn_with_outcome",
        blocked_prewrite_dispatch,
    )

    async def run() -> DeliveryResult:
        admitted = await manager.deliver(
            DeliveryRequest(
                session_id="ses_fsm",
                priority="p3",
                content="replace before native write",
            ),
            context=_context(),
        )
        assert admitted.turn_id
        await asyncio.wait_for(dispatch_entered.wait(), timeout=1.0)
        manager._start_persisted_turn = AsyncMock(return_value=True)
        return await manager.deliver(
            DeliveryRequest(
                session_id="ses_fsm",
                priority="p0",
                content="replacement",
            ),
            context=_context(),
        )

    replacement = asyncio.run(run())

    assert replacement.delivery_id is not None
    assert replacement.state == "claimed"
    assert replacement.admission == "started"
    with engine.connect() as conn:
        row = delivery_store.get_delivery(conn, replacement.delivery_id)
    assert row is not None
    assert row["state"] == replacement.state
    assert row["turn_id"] == replacement.turn_id


def test_empty_p0_terminal_race_still_resumes_the_queued_head(
    managers,
    monkeypatch,
) -> None:
    manager, _other, engine, _engine_b, starts = managers
    turn_id, _context_value = asyncio.run(_activate(manager))
    queued = asyncio.run(
        manager.deliver(
            DeliveryRequest(session_id="ses_fsm", priority="p3", content="backlog"),
            context=_context(),
        )
    )
    original_deliver = manager.deliver

    async def terminal_race(request, *, context=None):
        if request.priority == "p0" and request.content is None:
            terminal = manager._terminalize_durable_turn(
                turn_id,
                "failed",
                settled_by="terminal_result",
                evidence_kind="terminal_before_stop_claim",
            )
            assert terminal["changed"] is True
        return await original_deliver(request, context=context)

    monkeypatch.setattr(manager, "deliver", terminal_race)
    result = asyncio.run(manager.cancel("ses_fsm"))

    assert result["ok"] is True
    assert result["status"] == "stale_released"
    asyncio.run(manager._resume_post_terminal("ses_fsm"))
    assert _row(engine, str(queued.delivery_id))["state"] == "claimed"
    assert [text for _turn, text in starts].count("backlog") == 1


def test_content_p0_preserves_open_hold_and_claims_successor_once(managers) -> None:
    """MESSAGE-DELIVERY-014: control, terminal, and restart converge once."""

    manager, restarted, engine, _engine_b, starts = managers

    async def run() -> tuple[str, str, str]:
        turn_id, context = await _activate(manager)
        holder = asyncio.create_task(asyncio.Event().wait())
        manager.in_flight["ses_fsm"] = Turn(
            task=holder,
            context=context,
            logical_turn_id=turn_id,
        )
        admitted = await manager.deliver(
            DeliveryRequest(session_id="ses_fsm", priority="p0", content="successor"),
            context=_context(),
        )
        assert admitted.state == "waiting_terminal"
        with engine.connect() as conn:
            old = delivery_store.get_turn(conn, turn_id)
        successor_id = str(old["control_successor_turn_id"])
        assert successor_id not in [started for started, _ in starts]
        await restarted.recover_durable_delivery_state()
        terminal_resume = restarted.on_native_terminal(context, outcome="completed")
        assert terminal_resume is not None
        await terminal_resume
        holder.cancel()
        await asyncio.gather(holder, return_exceptions=True)
        return successor_id, str(admitted.delivery_id)

    successor_id, delivery_id = asyncio.run(run())
    assert [turn for turn, text in starts if text == "successor"] == [successor_id]
    assert manager.controller.command_handler.handle_stop.await_count == 1
    delivery = _row(engine, delivery_id)
    assert delivery["state"] == "claimed"


def test_stopped_runner_starts_successor_already_activated_by_terminal_result(
    managers, monkeypatch
) -> None:
    manager, _restarted, engine, _engine_b, _starts = managers

    async def run() -> tuple[str, list[str]]:
        turn_id, context = await _activate(manager)
        dispatch_started = asyncio.Event()
        dispatch_blocked = asyncio.Event()

        async def blocked_dispatch(*_args, **_kwargs):
            dispatch_started.set()
            await dispatch_blocked.wait()
            return TurnDispatchOutcome(
                error=None,
                settled_by=SETTLED_BY_STOPPED,
                backend_dispatch_attempted=True,
            )

        monkeypatch.setattr(
            "core.session_turns.dispatch_turn_with_outcome",
            blocked_dispatch,
        )
        await SessionTurnManager._run(
            manager,
            "ses_fsm",
            context,
            "primary",
            logical_turn_id=turn_id,
            durable_preallocated=True,
        )
        await dispatch_started.wait()

        admitted = await manager.deliver(
            DeliveryRequest(session_id="ses_fsm", priority="p0", content="successor"),
            context=_context(),
        )
        assert admitted.state == "waiting_terminal"
        with engine.connect() as conn:
            old = delivery_store.get_turn(conn, turn_id)
        assert old is not None
        successor_id = str(old["control_successor_turn_id"])

        manager._finish_durable_terminal_result(
            "ses_fsm",
            turn_id,
            is_error=False,
            settled_by=SETTLED_BY_STOPPED,
        )
        with engine.connect() as conn:
            successor = delivery_store.get_turn(conn, successor_id)
        assert successor is not None and successor["state"] == "starting"

        started: list[str] = []

        async def record_start(candidate: str, **_kwargs) -> bool:
            started.append(candidate)
            return True

        monkeypatch.setattr(manager, "_start_persisted_turn", record_start)
        current = manager.in_flight["ses_fsm"]
        dispatch_blocked.set()
        await current.task
        return successor_id, started

    successor_id, started = asyncio.run(run())
    assert started == [successor_id]


@pytest.mark.parametrize("cancel_holder", [False, True])
def test_stopped_agent_initiated_holder_starts_already_activated_successor(
    managers, monkeypatch, cancel_holder
) -> None:
    manager, _restarted, engine, _engine_b, _starts = managers

    async def run() -> tuple[str, list[str]]:
        context = _context()
        assert manager.register_agent_initiated_turn(context) is True
        await asyncio.sleep(0)
        turn_id = str(context.platform_specific["turn_token"])

        admitted = await manager.deliver(
            DeliveryRequest(session_id="ses_fsm", priority="p0", content="successor"),
            context=_context(),
        )
        assert admitted.state == "waiting_terminal"
        with engine.connect() as conn:
            old = delivery_store.get_turn(conn, turn_id)
        assert old is not None
        successor_id = str(old["control_successor_turn_id"])

        manager._finish_durable_terminal_result(
            "ses_fsm",
            turn_id,
            is_error=False,
            settled_by=SETTLED_BY_STOPPED,
        )
        with engine.connect() as conn:
            successor = delivery_store.get_turn(conn, successor_id)
        assert successor is not None and successor["state"] == "starting"

        started: list[str] = []

        async def record_start(candidate: str, **_kwargs) -> bool:
            started.append(candidate)
            return True

        monkeypatch.setattr(manager, "_start_persisted_turn", record_start)
        holder = manager.in_flight["ses_fsm"].task
        sink = manager.get_turn_sink(resolve_turn_sink_key(manager.controller, context))
        assert sink is not None
        if cancel_holder:
            holder.cancel()
        else:
            sink["settled_by"] = SETTLED_BY_STOPPED
            sink["done_event"].set()
        await asyncio.gather(holder, return_exceptions=True)
        return successor_id, started

    successor_id, started = asyncio.run(run())
    assert started == [successor_id]


def test_unrelated_runner_cancellation_does_not_drain_queued_work(
    managers, monkeypatch
) -> None:
    manager, _restarted, engine, _engine_b, starts = managers

    async def run() -> str:
        turn_id, context = await _activate(manager)
        dispatch_started = asyncio.Event()

        async def blocked_dispatch(*_args, **_kwargs):
            dispatch_started.set()
            await asyncio.Event().wait()

        monkeypatch.setattr(
            "core.session_turns.dispatch_turn_with_outcome",
            blocked_dispatch,
        )
        await SessionTurnManager._run(
            manager,
            "ses_fsm",
            context,
            "primary",
            logical_turn_id=turn_id,
            durable_preallocated=True,
        )
        await dispatch_started.wait()

        queued = await manager.deliver(
            DeliveryRequest(session_id="ses_fsm", priority="p3", content="backlog"),
            context=_context(),
        )
        current = manager.in_flight["ses_fsm"]
        current.task.cancel()
        await asyncio.gather(current.task, return_exceptions=True)
        return str(queued.delivery_id)

    delivery_id = asyncio.run(run())
    assert _row(engine, delivery_id)["state"] == "queued"
    assert [text for _turn, text in starts].count("backlog") == 0


def test_adapter_not_active_race_resumes_exact_linked_successor(
    managers, monkeypatch
) -> None:
    manager, _restarted, engine, _engine_b, _starts = managers

    async def run() -> tuple[str, list[str], str]:
        turn_id, context = await _activate(manager)
        holder = asyncio.create_task(asyncio.Event().wait())
        manager.in_flight["ses_fsm"] = Turn(
            task=holder,
            context=context,
            logical_turn_id=turn_id,
        )

        async def not_active(stop_context):
            stop_context.platform_specific["stop_failure_reason"] = "not_active"
            return False

        manager.controller.command_handler.handle_stop = not_active
        original_terminalize = manager._terminalize_durable_turn_async
        competing_terminal_written = False

        async def terminalize_with_competing_result(candidate, outcome, **kwargs):
            nonlocal competing_terminal_written
            if kwargs.get("settled_by") == "adapter_not_active":
                assert competing_terminal_written is False
                competing_terminal_written = True
                won = await original_terminalize(
                    candidate,
                    "canceled",
                    settled_by=SETTLED_BY_STOPPED,
                    evidence_kind="competing_terminal_result",
                )
                assert won["successor_turn_id"]
            return await original_terminalize(candidate, outcome, **kwargs)

        monkeypatch.setattr(
            manager,
            "_terminalize_durable_turn_async",
            terminalize_with_competing_result,
        )
        started: list[str] = []

        async def record_start(candidate: str, **_kwargs) -> bool:
            started.append(candidate)
            return True

        monkeypatch.setattr(manager, "_start_persisted_turn", record_start)
        admitted = await manager.deliver(
            DeliveryRequest(session_id="ses_fsm", priority="p0", content="successor"),
            context=_context(),
        )
        with engine.connect() as conn:
            old = delivery_store.get_turn(conn, turn_id)
        assert old is not None
        return str(old["control_successor_turn_id"]), started, admitted.state

    successor_id, started, state = asyncio.run(run())
    assert state == "claimed"
    assert started == [successor_id]


def test_adapter_not_active_runner_cleanup_starts_linked_successor_once(
    managers, monkeypatch
) -> None:
    manager, _restarted, engine, _engine_b, _starts = managers

    async def run() -> tuple[str, list[str]]:
        turn_id, context = await _activate(manager)
        dispatch_started = asyncio.Event()

        async def blocked_dispatch(*_args, **_kwargs):
            dispatch_started.set()
            await asyncio.Event().wait()

        monkeypatch.setattr(
            "core.session_turns.dispatch_turn_with_outcome",
            blocked_dispatch,
        )
        await SessionTurnManager._run(
            manager,
            "ses_fsm",
            context,
            "primary",
            logical_turn_id=turn_id,
            durable_preallocated=True,
        )
        await dispatch_started.wait()

        async def not_active(stop_context):
            stop_context.platform_specific["stop_failure_reason"] = "not_active"
            return False

        manager.controller.command_handler.handle_stop = not_active
        original_terminalize = manager._terminalize_durable_turn_async
        competing_terminal_written = False

        async def terminalize_with_competing_result(candidate, outcome, **kwargs):
            nonlocal competing_terminal_written
            if kwargs.get("settled_by") == "adapter_not_active":
                assert competing_terminal_written is False
                competing_terminal_written = True
                won = await original_terminalize(
                    candidate,
                    "canceled",
                    settled_by=SETTLED_BY_STOPPED,
                    evidence_kind="competing_terminal_result",
                )
                assert won["successor_turn_id"]
            return await original_terminalize(candidate, outcome, **kwargs)

        monkeypatch.setattr(
            manager,
            "_terminalize_durable_turn_async",
            terminalize_with_competing_result,
        )
        started: list[str] = []
        successor_holder: asyncio.Task | None = None

        async def record_successor_start(
            session_id, start_context, _text, *, logical_turn_id=None, **_kwargs
        ):
            nonlocal successor_holder
            assert logical_turn_id is not None
            started.append(logical_turn_id)
            successor_holder = asyncio.create_task(asyncio.Event().wait())
            manager.in_flight[session_id] = Turn(
                task=successor_holder,
                context=start_context,
                logical_turn_id=logical_turn_id,
            )
            _complete_capture_admission(start_context)

        manager._run = record_successor_start
        admitted = await manager.deliver(
            DeliveryRequest(session_id="ses_fsm", priority="p0", content="successor"),
            context=_context(),
        )
        with engine.connect() as conn:
            old = delivery_store.get_turn(conn, turn_id)
        assert old is not None
        successor_id = str(old["control_successor_turn_id"])
        assert admitted.state == "claimed"
        if successor_holder is not None:
            successor_holder.cancel()
            await asyncio.gather(successor_holder, return_exceptions=True)
        return successor_id, started

    successor_id, started = asyncio.run(run())
    assert started == [successor_id]


def test_empty_p0_supersedes_in_flight_content_replacement(managers) -> None:
    manager, _other, engine, _engine_b, _starts = managers

    async def run() -> tuple[str, str, str, str]:
        turn_id, context = await _activate(manager)
        holder = asyncio.create_task(asyncio.Event().wait())
        manager.in_flight["ses_fsm"] = Turn(
            task=holder,
            context=context,
            logical_turn_id=turn_id,
        )
        entered = asyncio.Event()
        release = asyncio.Event()

        async def delayed_stop(_stop_context):
            entered.set()
            await release.wait()
            return True

        manager.controller.command_handler.handle_stop = AsyncMock(side_effect=delayed_stop)
        replacement_task = asyncio.create_task(
            manager.deliver(
                DeliveryRequest(session_id="ses_fsm", priority="p0", content="replacement"),
                context=_context(),
            )
        )
        await entered.wait()
        with engine.connect() as conn:
            replacement_control = delivery_store.get_turn(conn, turn_id)
        assert replacement_control is not None
        successor_turn_id = str(replacement_control["control_successor_turn_id"] or "")
        replacement_delivery_id = str(
            replacement_control["control_successor_delivery_id"] or ""
        )
        run_id = "run-replacement-superseded-by-stop"
        now = "2026-08-01T00:00:00Z"
        with engine.begin() as conn:
            conn.execute(
                agent_runs.insert().values(
                    id=run_id,
                    definition_id=None,
                    run_type="agent_run",
                    status="running",
                    cancel_requested=0,
                    session_id="ses_fsm",
                    delivery_id=replacement_delivery_id,
                    created_at=now,
                    updated_at=now,
                    metadata_json="{}",
                )
            )
        stopped = await manager.deliver(
            DeliveryRequest(session_id="ses_fsm", priority="p0", content=None),
            context=context,
        )
        release.set()
        await replacement_task
        holder.cancel()
        await asyncio.gather(holder, return_exceptions=True)
        assert stopped.reason == "joined_existing_interrupt"
        return turn_id, successor_turn_id, replacement_delivery_id, run_id

    turn_id, successor_turn_id, replacement_delivery_id, run_id = asyncio.run(run())
    with engine.connect() as conn:
        target = delivery_store.get_turn(conn, turn_id)
        successor = delivery_store.get_turn(conn, successor_turn_id)
        run_row = conn.execute(
            select(agent_runs.c.status, agent_runs.c.cancel_requested).where(
                agent_runs.c.id == run_id
            )
        ).one()
    assert target is not None and target["control_mode"] == "stop_only"
    assert target["control_successor_turn_id"] is None
    assert target["control_successor_delivery_id"] is None
    assert successor is not None and successor["terminal_outcome"] == "not_written"
    assert _row(engine, replacement_delivery_id)["state"] == "retired"
    assert run_row == ("canceled", 1)
    assert manager.controller.command_handler.handle_stop.await_count == 1


def test_recovery_consumes_persisted_not_active_stop_receipt(managers) -> None:
    manager, restarted, engine, _engine_b, starts = managers

    async def run() -> tuple[str, str]:
        turn_id, context = await _activate(manager)
        holder = asyncio.create_task(asyncio.Event().wait())
        manager.in_flight["ses_fsm"] = Turn(
            task=holder,
            context=context,
            logical_turn_id=turn_id,
        )

        async def not_active(stop_context):
            stop_context.platform_specific["stop_failure_reason"] = "not_active"
            return False

        manager.controller.command_handler.handle_stop = AsyncMock(
            side_effect=not_active
        )
        original_terminalize = manager._terminalize_durable_turn_async

        async def crash_after_receipt(*args, **kwargs):
            if kwargs.get("evidence_kind") == "stop_not_active":
                raise OSError("crash after Stop receipt commit")
            return await original_terminalize(*args, **kwargs)

        manager._terminalize_durable_turn_async = crash_after_receipt
        with pytest.raises(OSError, match="Stop receipt"):
            await manager.deliver(
                DeliveryRequest(
                    session_id="ses_fsm",
                    priority="p0",
                    content="restart successor",
                ),
                context=_context(),
            )
        with engine.connect() as conn:
            old = delivery_store.get_turn(conn, turn_id)
        assert old is not None
        successor_turn_id = str(old["control_successor_turn_id"])
        assert old["control_receipt_outcome"] == "not_active"

        restarted._active_identity = lambda *_args: None
        await restarted.recover_durable_delivery_state()
        holder.cancel()
        await asyncio.gather(holder, return_exceptions=True)
        return turn_id, successor_turn_id

    old_turn_id, successor_turn_id = asyncio.run(run())
    with engine.connect() as conn:
        old = delivery_store.get_turn(conn, old_turn_id)
        successor = delivery_store.get_turn(conn, successor_turn_id)
    assert old is not None and old["state"] == "terminal"
    assert old["terminal_outcome"] == "canceled"
    assert successor is not None and successor["state"] == "starting"
    assert [turn for turn, text in starts if text == "restart successor"] == [
        successor_turn_id
    ]


def test_two_idle_p3_admissions_leave_one_fifo_loser(managers) -> None:
    """MESSAGE-DELIVERY-015: two connections cannot own two live Turns."""

    first, second, engine, _engine_b, starts = managers
    barrier = threading.Barrier(2)
    original_a = first._delivery_backend
    original_b = second._delivery_backend

    def synchronized(original):
        def wrapped(session_id, context):
            barrier.wait(timeout=5)
            return original(session_id, context)

        return wrapped

    first._delivery_backend = synchronized(original_a)
    second._delivery_backend = synchronized(original_b)
    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = [
            future.result(timeout=5)
            for future in [
                pool.submit(
                    asyncio.run,
                    manager.deliver(
                        DeliveryRequest(session_id="ses_fsm", priority="p3", content=text),
                        context=_context(),
                    ),
                )
                for manager, text in ((first, "first"), (second, "second"))
            ]
        ]

    assert sorted(result.state for result in outcomes) == ["claimed", "queued"]
    assert len(starts) == 1
    with engine.connect() as conn:
        live = conn.execute(
            select(session_turns.c.id).where(session_turns.c.state.in_(("starting", "active")))
        ).all()
    assert len(live) == 1


def test_late_t1_terminal_cannot_clear_active_t2(managers) -> None:
    """MESSAGE-DELIVERY-016: terminal identity is exact and versioned."""

    manager, other, engine, _engine_b, _starts = managers
    t1, context1 = asyncio.run(_activate(manager, text="t1"))
    asyncio.run(
        manager.deliver(
            DeliveryRequest(session_id="ses_fsm", priority="p3", content="t2"),
            context=_context(),
        )
    )
    assert asyncio.run(other.terminalize_turn(t1))
    assert asyncio.run(other.drain_delivery_queue("ses_fsm")) is False
    with engine.connect() as conn:
        t2 = delivery_store.active_turn(conn, "ses_fsm")
    assert t2 is not None and t2["id"] != t1
    context2 = _context()
    context2.platform_specific.update(
        {
            "turn_token": t2["id"],
            "agent_runtime_turn_token": f"runtime-{t2['id']}",
        }
    )
    other._active_identity = lambda _b, _s, logical: (logical, f"native-{logical}")
    other.on_native_start(
        context2,
        backend="codex",
        runtime_key=f"key-{t2['id']}",
        runtime_turn_id=f"runtime-{t2['id']}",
    )
    assert other.on_native_terminal(context1, outcome="completed") is None
    with engine.connect() as conn:
        still_active = delivery_store.active_turn(conn, "ses_fsm")
    assert still_active is not None and still_active["id"] == t2["id"]


@pytest.mark.anyio
async def test_pass_cannot_spend_the_replay_it_saw_born(managers, monkeypatch):
    """MESSAGE-DELIVERY-017: the one automatic replay must actually reach dispatch."""
    first, manager, engine, _, starts = managers

    async def ambiguous(*args, **kwargs):
        raise OSError("first process lost native receipt")

    first._run = ambiguous
    request = await first.deliver(DeliveryRequest("ses_fsm", "p3", "keep me"), context=_context())
    manager._active_identity = lambda *_: None
    terminal = manager._run_terminalize_transaction
    born, resume = threading.Event(), threading.Event()
    replay, exhausted = [], []
    run = manager._run
    holder = asyncio.create_task(asyncio.Event().wait())

    async def live(session_id, context, text, **kwargs):
        await run(session_id, context, text, **kwargs)
        # The capture fixture records calls only. Publish the live projection
        # a real dispatch owns before a waiter can scan the new Turn.
        manager.in_flight[session_id] = Turn(holder, context, logical_turn_id=kwargs["logical_turn_id"])

    manager._run = live

    def after_commit(**kwargs):
        tx = terminal(**kwargs)
        if tx.result.get("successor_turn_id"):
            replay.append(tx.result["successor_turn_id"])
            born.set()
            assert resume.wait(5)
        if tx.result.get("unknown_start_exhausted"):
            exhausted.append(kwargs["turn_id"])
        return tx

    monkeypatch.setattr(manager, "_run_terminalize_transaction", after_commit)
    # Browser reconciliation can yield before terminalization. Check the
    # launch fence at the actual committed-but-undispatched handoff.
    recover = manager.recover_durable_delivery_state
    earlier = asyncio.create_task(recover(service_restart=True))
    assert await asyncio.to_thread(born.wait, 5)
    assert manager._inflight_terminals
    later = asyncio.create_task(recover("ses_fsm", service_restart=True))
    try:
        await asyncio.sleep(0)
        assert not later.done() and not starts
    finally:
        resume.set()
        try:
            await asyncio.gather(earlier, later)
        finally:
            holder.cancel()
            await asyncio.gather(holder, return_exceptions=True)
    assert len(replay) == 1
    assert (_row(engine, request.delivery_id)["state"], len(starts), exhausted) == ("claimed", 1, [])
    assert starts[0][0] == replay[0] and starts[0][1].endswith("keep me")


@pytest.mark.anyio
async def test_recovery_does_not_signal_an_interrupt_awaiting_its_receipt(managers):
    manager, _, engine, _, _ = managers
    tid, _ = await _activate(manager)
    entered, answer = asyncio.Event(), asyncio.Event()
    calls = []

    async def interrupt(ctx):
        calls.append(ctx.platform_specific["turn_token"])
        if len(calls) == 1:
            entered.set()
            await answer.wait()
        return True

    manager.controller.command_handler.handle_stop = interrupt
    stop = asyncio.create_task(manager.cancel("ses_fsm", person_stop=True))
    try:
        await asyncio.wait_for(entered.wait(), 5)
        with engine.connect() as conn:
            assert delivery_store.get_turn(conn, tid)["control_state"] == "interrupting"
        assert not await asyncio.wait_for(manager._run_pending_interrupt("ses_fsm", tid), 5)
    finally:
        answer.set()
        assert (await stop)["ok"]
    assert calls == [tid]


def test_start_write_ambiguity_replays_once_after_restart(managers) -> None:
    """MESSAGE-DELIVERY-017: availability wins after an unresolvable start."""

    first, restarted, engine, _engine_b, starts = managers

    async def ambiguous(_session_id, _context_value, text, **kwargs):
        starts.append((str(kwargs.get("logical_turn_id") or ""), text))
        raise OSError("connection lost after native write")

    first._run = ambiguous
    outcome = asyncio.run(
        first.deliver(
            DeliveryRequest(session_id="ses_fsm", priority="p3", content="once"),
            context=_context(),
        )
    )
    restarted._active_identity = lambda *_args: None
    asyncio.run(restarted.recover_durable_delivery_state())

    row = _row(engine, str(outcome.delivery_id))
    assert row["state"] == "claimed"
    assert len(starts) == 2
    assert starts[0][1] == "once"
    assert starts[1][1].endswith("once")
    assert "may have been delivered before restart" in starts[1][1]
    with engine.connect() as conn:
        assert conn.execute(select(messages.c.id)).all() == []
        turns = conn.execute(
            select(session_turns)
            .where(session_turns.c.initial_delivery_id == outcome.delivery_id)
            .order_by(session_turns.c.created_at, session_turns.c.id)
        ).mappings().all()
    assert len(turns) == 2
    assert turns[0]["state"] == "terminal"
    assert turns[0]["terminal_outcome"] == "failed"
    assert turns[0]["start_receipt_outcome"] == "unknown"
    assert turns[1]["state"] == "starting"


@pytest.mark.parametrize("backend", ["codex", "vibey"])
def test_accepted_turn_of_a_process_bound_backend_without_runtime_settles_and_releases_queue(
    managers, backend: str
) -> None:
    # The Avibe Agent's loop runs inside the controller process, so after a
    # restart its accepted Turn can only be settled as interrupted (recovery.md T4).
    first, restarted, engine, _engine_b, starts = managers
    turn_id, _context_value = asyncio.run(_activate(first, text="accepted before restart"))
    with engine.begin() as conn:
        conn.execute(update(session_turns).where(session_turns.c.id == turn_id).values(backend=backend))
    queued = asyncio.run(
        first.deliver(
            DeliveryRequest(
                session_id="ses_fsm",
                priority="p3",
                content="continue after restart",
            ),
            context=_context(),
        )
    )
    starts.clear()
    restarted._active_identity = lambda *_args: None

    asyncio.run(
        restarted.recover_durable_delivery_state(
            "ses_fsm",
            service_restart=True,
        )
    )

    with engine.connect() as conn:
        settled = delivery_store.get_turn(conn, turn_id)
        accepted = delivery_store.delivery_for_turn(conn, turn_id)
    assert settled is not None and settled["state"] == "terminal"
    assert settled["terminal_outcome"] == "failed"
    assert settled["terminal_evidence_kind"] == "restart_runtime_missing"
    assert accepted is not None and accepted["state"] == "accepted"
    assert _row(engine, str(queued.delivery_id))["state"] == "claimed"
    assert [text for _started_turn, text in starts] == ["continue after restart"]


def test_a_late_negative_steer_receipt_never_moves_a_delivery_its_attempt_no_longer_owns(managers) -> None:
    # A refusal re-queued the steer and the queue claimed it into a new Turn; a second, late
    # negative receipt for the same attempt must not pull it back out of that Turn.
    manager, _restarted, engine, _engine_b, starts = managers
    turn_id, _context_value = asyncio.run(_activate(manager))
    with engine.begin() as conn:
        delivery = delivery_store.insert_delivery(
            conn,
            delivery_id="dlv_late_negative",
            session_id="ses_fsm",
            priority="p1",
            state="reserved",
            snapshot=delivery_store.message_snapshot(
                scope_id=None, session_id="ses_fsm", platform="avibe", author="user",
                source="user", message_type="user", text="also this",
            ),
            dispatch_text="also this",
            now="2026-10-04T00:00:00.000000Z",
        )
        assert delivery_store.open_steer_attempt(
            conn, delivery["id"], expected_version=int(delivery["version"]), turn_id=turn_id,
            attempt_id="att_late_negative", expected_native_turn_id=f"native-{turn_id}",
        )
        conn.execute(
            update(session_turns).where(session_turns.c.id == turn_id).values(
                state="terminal", terminal_outcome="completed", terminal_at="2026-10-04T00:00:01.000000Z"
            )
        )
    asyncio.run(manager._finish_steer(
        "dlv_late_negative", steer_result(SteerOutcome.REFUSED, reason="run_closed"), context=None
    ))
    with engine.connect() as conn:
        claimed = delivery_store.get_delivery(conn, "dlv_late_negative")
    assert claimed["state"] == "claimed" and claimed["turn_id"]

    asyncio.run(manager._finish_steer(
        "dlv_late_negative", steer_result(SteerOutcome.NOT_ACTIVE, reason="not_active"), context=None
    ))

    with engine.connect() as conn:
        after = delivery_store.get_delivery(conn, "dlv_late_negative")
    assert (after["state"], after["turn_id"]) == ("claimed", claimed["turn_id"])


def _capture_lost_turn_report(manager: SessionTurnManager) -> tuple[list, list]:
    """Record what a lost turn reports outward, without a real IM client."""

    emitted: list[tuple[str, str]] = []
    stamped: list[tuple[str, str]] = []

    async def _emit(_context, kind, text, **_kwargs):
        emitted.append((kind, text))
        # The dispatcher answers with the delivered message id; a falsy answer
        # means the send failed, which the report path must not read as success.
        return f"msg-{len(emitted)}"

    async def _stamp(_context, message_id, emoji):
        stamped.append((message_id, emoji))
        return True

    manager.controller.emit_agent_message = _emit
    manager.controller.processing_indicator = SimpleNamespace(
        stamp_orphaned_terminal_reaction=_stamp
    )
    return emitted, stamped


def test_restart_commits_the_browser_wait_and_prompt_before_projection(managers, monkeypatch):
    import subprocess
    import sys

    from core import device_channel_release
    from storage import browser_handover_grants
    from vibe.i18n import t

    monkeypatch.setattr(device_channel_release, "SHIPS_BROWSER_ACCOUNT_CHANNEL", True)
    manager, _, engine, _, _ = managers
    turn_id, _ = asyncio.run(_activate(manager))
    with engine.begin() as conn:
        browser_handover_grants.create(conn, {
            "id": "restart-hold", "request_id": "restart-offer", "device_id": "synthetic-browser",
            "link_epoch": "test-epoch", "account_id": "test-account", "account_session_id": "test-login",
            "binding_id": "test-binding", "instance_id": "test-instance", "pairing_epoch": "test-pairing",
            "key_fingerprint": "synthetic-fingerprint", "nonce_digest": "synthetic-digest",
            "session_id": "ses_fsm", "root_turn_id": turn_id, "owner_turn_id": turn_id,
        })
    # Lose the process after the transaction commits but before the browser
    # notice can be projected live. The next startup must not append it again.
    script = """
import asyncio, os, sys
from pathlib import Path
from core import device_channel_release
from core.inbox_events import bus
from core.session_turns import SessionTurnManager
from storage.db import create_sqlite_engine
from tests.test_session_delivery_fsm import _Controller, _context
from vibe.i18n import t

device_channel_release.SHIPS_BROWSER_ACCOUNT_CHANNEL = True
manager = SessionTurnManager(_Controller(), build_context=_context)
manager._engine = create_sqlite_engine(Path(sys.argv[1]))
manager._active_identity = lambda *_: None
if sys.argv[2] == "crash":
    original = bus.publish
    def publish(kind, data):
        if kind == "message.new" and data.get("text") == t("turn.interrupted.browserWait", "en"):
            os._exit(73)
        original(kind, data)
    bus.publish = publish
asyncio.run(manager.recover_durable_delivery_state("ses_fsm", service_restart=True))
"""
    for mode, expected in (("crash", 73), ("restart", 0)):
        process = subprocess.run(
            [sys.executable, "-c", script, str(engine.url.database), mode],
            capture_output=True, text=True, timeout=15,
        )
        assert process.returncode == expected, process.stderr
        with engine.connect() as conn:
            grant = browser_handover_grants.find(conn, hold_id="restart-hold")
            turn = delivery_store.get_turn(conn, turn_id)
            assert turn["terminal_evidence_kind"] == "restart_runtime_missing"
            assert grant["wait_started_at"] == turn["terminal_at"]
            assert grant["owner_turn_id"] == turn_id and grant["ended_reason"] is None
            notices = conn.execute(select(messages.c.session_id).where(
                messages.c.content_text == t("turn.interrupted.browserWait", "en"),
            )).scalars().all()
            assert notices == ["ses_fsm"]


def test_lost_im_turn_without_run_reports_interruption(managers) -> None:
    # An IM turn owns no agent_runs row, so the Harness interruption lane cannot
    # reach it: without this report the thread just stops, which is
    # indistinguishable from an agent choosing to stay quiet.
    first, restarted, engine, _engine_b, _starts = managers
    context = _context()
    admitted = asyncio.run(
        first.deliver(
            DeliveryRequest(
                session_id="ses_fsm",
                priority="p3",
                content="im turn killed by restart",
                native_message_id="m-origin",
            ),
            context=context,
        )
    )
    turn_id = str(admitted.turn_id)
    context.platform_specific["turn_token"] = turn_id
    context.platform_specific["agent_runtime_turn_token"] = f"runtime-{turn_id}"
    first._active_identity = lambda _backend, _session_id, logical_id: (
        logical_id,
        f"native-{logical_id}",
    )
    first.on_native_start(
        context,
        backend="codex",
        runtime_key=f"runtime-key-{turn_id}",
        runtime_turn_id=f"runtime-{turn_id}",
    )
    emitted, stamped = _capture_lost_turn_report(restarted)
    restarted._active_identity = lambda *_args: None

    asyncio.run(restarted.recover_durable_delivery_state("ses_fsm", service_restart=True))

    with engine.connect() as conn:
        settled = delivery_store.get_turn(conn, turn_id)
    assert settled is not None and settled["terminal_evidence_kind"] == "restart_runtime_missing"
    assert [kind for kind, _text in emitted] == ["notify"]
    assert "interrupted" in emitted[0][1].lower()
    # The dead process could not clear its own 👀; recovery retires it in place.
    assert stamped == [("m-origin", INTERRUPTED_REACTION_EMOJI)]


def test_lost_quick_reply_turn_stamps_the_echo_it_reacted_on(managers) -> None:
    """A quick-reply turn wears its 👀 on the bot echo, not on a user message.

    The callback is admitted with ``native_message_id=None`` on purpose (it would
    collide with platform event dedup) and the echo id survives only in the
    durable admission context. Reading the native id alone yields ``""`` here, so
    the ⚠️ is skipped and the echo keeps claiming the turn is still running —
    exactly the stuck indicator the report exists to retire.
    """

    first, restarted, _engine, _engine_b, _starts = managers
    context = _context()
    admitted = asyncio.run(
        first.deliver(
            DeliveryRequest(
                session_id="ses_fsm",
                priority="p3",
                content="quick reply killed by restart",
                admission_context={"processing_indicator_message_id": "echo-9"},
            ),
            context=context,
        )
    )
    turn_id = str(admitted.turn_id)
    context.platform_specific["turn_token"] = turn_id
    context.platform_specific["agent_runtime_turn_token"] = f"runtime-{turn_id}"
    first._active_identity = lambda _backend, _session_id, logical_id: (
        logical_id,
        f"native-{logical_id}",
    )
    first.on_native_start(
        context,
        backend="codex",
        runtime_key=f"runtime-key-{turn_id}",
        runtime_turn_id=f"runtime-{turn_id}",
    )
    emitted, stamped = _capture_lost_turn_report(restarted)
    restarted._active_identity = lambda *_args: None

    asyncio.run(restarted.recover_durable_delivery_state("ses_fsm", service_restart=True))

    assert [kind for kind, _text in emitted] == ["notify"]
    assert stamped == [("echo-9", INTERRUPTED_REACTION_EMOJI)]


def test_lost_im_turn_report_waits_for_its_transport(managers) -> None:
    # Recovery runs at startup, BEFORE the IM transports finish connecting.
    # Emitting then would drop the notice into a client that cannot send, so the
    # report is held and flushed from the transport-ready hook instead.
    first, restarted, _engine, _engine_b, _starts = managers
    context = _context()
    admitted = asyncio.run(
        first.deliver(
            DeliveryRequest(
                session_id="ses_fsm",
                priority="p3",
                content="im turn killed before the transport came up",
                native_message_id="m-origin",
            ),
            context=context,
        )
    )
    turn_id = str(admitted.turn_id)
    context.platform_specific["turn_token"] = turn_id
    context.platform_specific["agent_runtime_turn_token"] = f"runtime-{turn_id}"
    first._active_identity = lambda _backend, _session_id, logical_id: (
        logical_id,
        f"native-{logical_id}",
    )
    first.on_native_start(
        context,
        backend="codex",
        runtime_key=f"runtime-key-{turn_id}",
        runtime_turn_id=f"runtime-{turn_id}",
    )
    emitted, stamped = _capture_lost_turn_report(restarted)
    restarted._active_identity = lambda *_args: None
    ready: set[str] = set()
    restarted._transport_can_deliver = lambda platform: platform in ready

    asyncio.run(restarted.recover_durable_delivery_state("ses_fsm", service_restart=True))

    assert emitted == [] and stamped == []

    ready.add("avibe")
    reported = asyncio.run(restarted.notify_transport_ready("avibe"))

    assert reported == 1
    assert [kind for kind, _text in emitted] == ["notify"]
    assert stamped == [("m-origin", INTERRUPTED_REACTION_EMOJI)]
    # The queue is drained, not replayed: a second hook fires nothing.
    assert asyncio.run(restarted.notify_transport_ready("avibe")) == 0
    assert len(emitted) == 1


def test_lost_im_turn_report_survives_a_failed_send(managers) -> None:
    # "Transport ready" is the transport's claim, not a delivered message. The
    # dispatcher swallows a send failure and answers None, and the turn is
    # already terminal, so treating that as done would discard the only account
    # of the interruption the user will ever get.
    first, restarted, engine, _engine_b, _starts = managers
    context = _context()
    admitted = asyncio.run(
        first.deliver(
            DeliveryRequest(
                session_id="ses_fsm",
                priority="p3",
                content="im turn killed by restart",
                native_message_id="m-origin",
            ),
            context=context,
        )
    )
    turn_id = str(admitted.turn_id)
    context.platform_specific["turn_token"] = turn_id
    context.platform_specific["agent_runtime_turn_token"] = f"runtime-{turn_id}"
    first._active_identity = lambda _backend, _session_id, logical_id: (
        logical_id,
        f"native-{logical_id}",
    )
    first.on_native_start(
        context,
        backend="codex",
        runtime_key=f"runtime-key-{turn_id}",
        runtime_turn_id=f"runtime-{turn_id}",
    )
    emitted, stamped = _capture_lost_turn_report(restarted)
    restarted._active_identity = lambda *_args: None
    delivers = False
    outputs = []

    async def _emit(_context, kind, text, **kwargs):
        emitted.append((kind, text))
        outputs.append(kwargs["output"])
        return "msg-1" if delivers else None

    restarted.controller.emit_agent_message = _emit

    asyncio.run(restarted.recover_durable_delivery_state("ses_fsm", service_restart=True))

    # It was attempted and it failed: no ⚠️ next to a notice nobody received.
    assert [kind for kind, _text in emitted] == ["notify"]
    assert stamped == []

    # The old notice may arrive after another task starts. Retain the original
    # failed Turn identity instead of borrowing the current live context.
    newer_turn, newer_context = asyncio.run(_activate(restarted, text="new work"))
    restarted._delivery_context = lambda _session_id: newer_context
    with engine.connect() as conn:
        before = delivery_store.get_turn(conn, newer_turn)
    delivers = True
    assert asyncio.run(restarted.notify_transport_ready("avibe")) == 1
    assert len(emitted) == 2
    assert stamped == [("m-origin", INTERRUPTED_REACTION_EMOJI)]
    assert outputs[0] == outputs[1]
    assert outputs[1].provenance(newer_context)["turn_id"] == turn_id
    assert outputs[1].metadata["failure_id"] == f"turn:{turn_id}"
    assert outputs[1].metadata["replayed"] is True
    assert outputs[1].completes_turn is False
    assert outputs[1].settles_run is False
    with engine.connect() as conn:
        assert delivery_store.get_turn(conn, newer_turn) == before


def test_retained_lost_turn_report_is_retried_on_its_own_clock(managers) -> None:
    # notify_transport_ready has exactly one caller (_on_im_ready) and the IM
    # client suppresses repeat ready callbacks until the platform goes unready,
    # so a connected transport that merely hit one API error would hold the
    # notice forever. The retry has to come from the manager itself.
    _first, restarted, _engine, _engine_b, _starts = managers
    emitted, _stamped = _capture_lost_turn_report(restarted)
    restarted.LOST_TURN_RETRY_DELAYS = (0.0, 0.0)
    restarted._pending_lost_turn_reports["slack"] = [("ses_fsm", "m-origin", "trn-origin", "codex", "turn.interrupted.serviceRestart", None, None)]
    failures = 1

    async def _emit(_context, kind, text, **_kwargs):
        nonlocal failures
        emitted.append((kind, text))
        if failures:
            failures -= 1
            return None
        return "msg-late"

    restarted.controller.emit_agent_message = _emit
    restarted._delivery_context = lambda _session_id: _context()

    async def _flush_then_settle():
        assert await restarted.notify_transport_ready("slack") == 0
        assert restarted._pending_lost_turn_reports["slack"]
        # Nothing else will call in; the scheduled retry is the only hope.
        task = restarted._lost_turn_retry_tasks["slack"]
        await asyncio.wait_for(task, timeout=5)

    asyncio.run(_flush_then_settle())

    assert len(emitted) == 2
    assert not restarted._pending_lost_turn_reports.get("slack")
    assert not restarted._lost_turn_retry_tasks


def test_lost_turn_retry_gives_up_instead_of_spinning(managers) -> None:
    # A hard outage must not turn into an unbounded resend loop; the next real
    # reconnect flushes whatever is still owed.
    _first, restarted, _engine, _engine_b, _starts = managers
    emitted, _stamped = _capture_lost_turn_report(restarted)
    restarted.LOST_TURN_RETRY_DELAYS = (0.0, 0.0)
    restarted._pending_lost_turn_reports["slack"] = [("ses_fsm", "m-origin", "trn-origin", "codex", "turn.interrupted.serviceRestart", None, None)]

    async def _emit(_context, kind, text, **_kwargs):
        emitted.append((kind, text))
        return None

    restarted.controller.emit_agent_message = _emit
    restarted._delivery_context = lambda _session_id: _context()

    async def _flush_and_exhaust():
        await restarted.notify_transport_ready("slack")
        await asyncio.wait_for(restarted._lost_turn_retry_tasks["slack"], timeout=5)

    asyncio.run(_flush_and_exhaust())

    # One initial attempt plus one per configured delay, then it stops.
    assert len(emitted) == 3
    assert restarted._pending_lost_turn_reports["slack"] == [("ses_fsm", "m-origin", "trn-origin", "codex", "turn.interrupted.serviceRestart", None, None)]


def test_lost_turn_owning_a_run_leaves_the_notice_to_the_harness_lane(managers) -> None:
    # A Harness turn already gets harness.run.interrupted.* stamped on its Run.
    # Reporting again here would double-notify the same interruption.
    first, restarted, engine, _engine_b, _starts = managers
    turn_id, _context_value = asyncio.run(_activate(first, text="harness turn"))
    with engine.begin() as conn:
        accepted = delivery_store.delivery_for_turn(conn, turn_id)
        assert accepted is not None
        conn.execute(
            agent_runs.insert().values(
                id="run-lost-turn",
                definition_id=None,
                run_type="scheduled",
                status="running",
                cancel_requested=0,
                session_id="ses_fsm",
                delivery_id=str(accepted["id"]),
                created_at="2026-08-01T00:00:00Z",
                updated_at="2026-08-01T00:00:00Z",
                metadata_json="{}",
            )
        )
    assert first.accepted_agent_run_ids_for_turn(turn_id) == ["run-lost-turn"]
    emitted, stamped = _capture_lost_turn_report(restarted)
    restarted._active_identity = lambda *_args: None

    asyncio.run(restarted.recover_durable_delivery_state("ses_fsm", service_restart=True))

    with engine.connect() as conn:
        settled = delivery_store.get_turn(conn, turn_id)
    assert settled is not None and settled["terminal_evidence_kind"] == "restart_runtime_missing"
    assert emitted == []
    assert stamped == []


def test_accepted_opencode_turn_without_restored_identity_stays_live(managers) -> None:
    first, restarted, engine, _engine_b, starts = managers
    turn_id, _context_value = asyncio.run(_activate(first, text="restorable runtime"))
    queued = asyncio.run(
        first.deliver(
            DeliveryRequest(session_id="ses_fsm", priority="p3", content="wait"),
            context=_context(),
        )
    )
    with engine.begin() as conn:
        conn.execute(
            update(agent_sessions)
            .where(agent_sessions.c.id == "ses_fsm")
            .values(agent_backend="opencode", agent_name="opencode")
        )
        conn.execute(
            update(session_turns)
            .where(session_turns.c.id == turn_id)
            .values(backend="opencode")
        )
    starts.clear()
    restarted._active_identity = lambda *_args: None

    asyncio.run(
        restarted.recover_durable_delivery_state(
            "ses_fsm",
            service_restart=True,
        )
    )

    with engine.connect() as conn:
        retained = delivery_store.get_turn(conn, turn_id)
    assert retained is not None and retained["state"] == "active"
    assert _row(engine, str(queued.delivery_id))["state"] == "queued"
    assert starts == []


@pytest.mark.parametrize("recovery_trial", [False, True], ids=["ordinary", "held-trial"])
def test_second_unknown_start_retires_delivery_and_unblocks_fifo(managers, recovery_trial) -> None:
    """HFR-492: a held trial must not inherit the ordinary unknown-start replay policy."""
    first, restarted, engine, _engine_b, starts = managers
    settlements: list[tuple[list[str], str]] = []
    settlement_service = SimpleNamespace(
        settle_agent_runs_without_result=lambda run_ids, *, settled_by: settlements.append(
            (list(run_ids), settled_by)
        )
    )
    first.controller.scheduled_task_service = settlement_service
    restarted.controller.scheduled_task_service = settlement_service

    async def ambiguous(_session_id, _context_value, text, **kwargs):
        starts.append((str(kwargs.get("logical_turn_id") or ""), text))
        raise OSError("connection lost after native write")

    first._run = ambiguous
    restarted._run = ambiguous
    outcome = asyncio.run(
        first.deliver(
            DeliveryRequest(session_id="ses_fsm", priority="p3", content="retry once"),
            context=_context(),
        )
    )
    run_id = "run-unknown-start-retry"
    if recovery_trial:
        _seed_session(engine, "ses_caller")
    now = "2026-08-01T00:00:00Z"
    with engine.begin() as conn:
        conn.execute(
            agent_runs.insert().values(
                id=run_id,
                definition_id=None,
                run_type="agent",
                status="running",
                cancel_requested=0,
                session_id="ses_fsm",
                callback_session_id="ses_caller" if recovery_trial else None,
                delivery_id=str(outcome.delivery_id),
                created_at=now,
                started_at=now,
                updated_at=now,
                metadata_json="{}",
            )
        )
    if recovery_trial:
        # Reproduce the durable handoff at the crash cut independently of the
        # half-open scheduler: native got the prompt, but its receipt is lost.
        with engine.begin() as conn:
            row = delivery_store.get_delivery(conn, str(outcome.delivery_id))
            assert row is not None and row["state"] == "claimed"
            assert delivery_store.cas_delivery(
                conn, row["id"], expected_version=row["version"], expected_states=("claimed",), values={},
                history_event={"kind": "outage_trial", "turn_id": str(outcome.turn_id)},
            )
    restarted._active_identity = lambda *_args: None
    asyncio.run(restarted.recover_durable_delivery_state())
    if recovery_trial:
        assert len(starts) == 1, "a lost receipt cannot prove that resending would be safe"
        held = _row(engine, str(outcome.delivery_id))
        assert held["state"] == "retired" and held["dispatch_text"] == "retry once"
        with engine.connect() as conn:
            assert conn.execute(select(agent_runs.c.delivery_id).where(agent_runs.c.id == run_id)).scalar_one() == held["id"]
        asyncio.run(restarted.recover_durable_delivery_state())
        assert len(starts) == 1
        assert restarted.flush_outage_action_summaries()
        assert not restarted.flush_outage_action_summaries()
        with engine.connect() as conn:
            assert conn.scalars(select(agent_runs.c.prompt).where(agent_runs.c.session_id == "ses_caller")).all() == [
                "These runs couldn't finish; retry them if you still need the results: run-unknown-start-retry",
            ]
        return
    assert len(starts) == 2

    with engine.begin() as conn:
        following = delivery_store.enqueue_queued(
            conn,
            scope_id=None,
            session_id="ses_fsm",
            text="continue queue",
        )

    async def succeeds(_session_id, _context_value, text, **kwargs):
        starts.append((str(kwargs.get("logical_turn_id") or ""), text))
        _complete_capture_admission(_context_value)

    first._run = succeeds
    first._active_identity = lambda *_args: None
    asyncio.run(first.recover_durable_delivery_state())

    retired = _row(engine, str(outcome.delivery_id))
    assert retired["state"] == "retired"
    history = json.loads(retired["delivery_history_json"])["events"]
    assert [
        event["outcome"]
        for event in history
        if event["kind"] == "start" and event["outcome"].startswith("restart_")
    ] == [
        "restart_replayed",
        "restart_retry_exhausted",
    ]
    assert _row(engine, str(following["id"]))["state"] == "claimed"
    assert starts[-1][1] == "continue queue"
    assert settlements == [([run_id], "no_terminal_result")]


@pytest.mark.parametrize(('kind', 'recovery'), [
    ('waiter_failure', 'restart'), ('failure_retry', 'restart'),
    ('failure_retry', SETTLED_BY_BACKEND_REFRESH), ('failure_retry', SETTLED_BY_STOPPED),
])
def test_watch_notice_unknown_start_owes_one_fallback_without_replay(managers, kind, recovery):
    """HFR-506: Automatic retirement is not an owner cancellation. An unknown write must not replay the prompt."""
    first, restarted, engine, _, starts = managers

    async def ambiguous(_sid, _ctx, text, **kwargs):
        starts.append(text)
        raise OSError('lost native receipt')

    first._run = restarted._run = ambiguous
    _insert_queued_delivery_with_run(engine, delivery_id='notice', text='owner notice',
        now='2026-12-10T07:18:00Z', run_id='watch-report', run_status='running', trigger='watch')
    with engine.begin() as conn:
        conn.execute(update(agent_runs).where(agent_runs.c.id == 'watch-report').values(
            run_type='watch', source_kind='watch', metadata_json=json.dumps({'watch_hook_outcome': kind}),
        ))
    asyncio.run(first.drain_delivery_queue('ses_fsm'))
    restarted._active_identity = lambda *_args: None
    if recovery == SETTLED_BY_STOPPED:
        assert asyncio.run(restarted.cancel('ses_fsm'))['ok']
    elif recovery == SETTLED_BY_BACKEND_REFRESH:
        restarted.begin_backend_drain('codex')
        assert asyncio.run(restarted.release_for_backend_refresh(
            backend='codex', base_session_ids={'ses_fsm'}, settled_by=recovery,
        )) == 1
    for _ in range(2):
        asyncio.run(restarted.recover_durable_delivery_state())
    assert len(starts) == 1
    assert _row(engine, 'notice')['state'] == 'retired'
    with engine.connect() as conn:
        report = conn.execute(select(agent_runs).where(agent_runs.c.id == 'watch-report')).mappings().one()
        if recovery == SETTLED_BY_STOPPED:
            assert report['status'] == 'canceled'
            assert 'owed_failure_notice' not in json.loads(report['metadata_json'])
            return
        assert report['status'] == 'failed' and not report['cancel_requested']
        assert json.loads(report['metadata_json'])['owed_failure_notice']['state'] == 'pending'


@pytest.mark.parametrize('failure', ['invalid', 'archive', 'exhausted'])
@pytest.mark.asyncio
async def test_watch_report_unwritten_retires_with_one_obligation(managers, failure):
    """The no-write budget belongs to an automatic report, not a user who can press Retry."""
    manager, _, engine, _, starts = managers
    _insert_queued_delivery_with_run(engine, delivery_id='notice', text='owner notice',
        now='2026-12-10T07:18:00Z', run_id='watch-report', run_status='running', trigger='watch')
    with engine.begin() as conn:
        conn.execute(update(agent_runs).where(agent_runs.c.id == 'watch-report').values(
            run_type='watch', source_kind='watch', metadata_json=json.dumps({'watch_hook_outcome': 'failure_retry'}),
        ))
    for attempt in range(3 if failure == 'exhausted' else 1):
        await manager.drain_delivery_queue('ses_fsm')
        assert len(starts) == attempt + 1
        if failure == 'archive':
            with engine.begin() as conn:
                workbench_sessions_service.archive_session(conn, 'ses_fsm')
        manager._settle_durable_prewrite_failure(starts[-1][0], outcome=SETTLED_BY_NO_TERMINAL_RESULT,
            failure_evidence={'retire_input': True} if failure == 'invalid' else None)
    assert _row(engine, 'notice')['state'] == 'retired'
    with engine.connect() as conn:
        row = conn.execute(select(agent_runs).where(agent_runs.c.id == 'watch-report')).mappings().one()
        assert row['status'] == 'failed' and not row['cancel_requested']
        assert json.loads(row['metadata_json'])['owed_failure_notice']['state'] == 'pending'


@pytest.mark.anyio
async def test_exact_missing_start_attempt_requeues_only_its_own_delivery(managers) -> None:
    manager, _other, engine, _engine_b, _starts = managers
    admitted = await manager.deliver(
        DeliveryRequest(session_id="ses_fsm", priority="p3", content="retry exact"),
        context=_context(),
    )
    with engine.connect() as conn:
        turn = delivery_store.get_turn(conn, str(admitted.turn_id))
    assert turn is not None
    attempt_id = str(turn["start_attempt_id"])

    assert not await manager.reconcile_start_attempt_not_written(
        str(admitted.turn_id),
        "different-attempt",
        backend="opencode",
    )
    with engine.connect() as conn:
        still_starting = delivery_store.get_turn(conn, str(admitted.turn_id))
    assert still_starting is not None and still_starting["state"] == "starting"

    assert await manager.reconcile_start_attempt_not_written(
        str(admitted.turn_id),
        attempt_id,
        backend="opencode",
    )
    assert _row(engine, str(admitted.delivery_id))["state"] == "queued"
    with engine.connect() as conn:
        terminal = delivery_store.get_turn(conn, str(admitted.turn_id))
    assert terminal is not None
    assert terminal["terminal_outcome"] == "not_written"


@pytest.mark.anyio
async def test_permanent_start_rejection_retires_delivery_without_retry(managers) -> None:
    """MESSAGE-DELIVERY-020: Permanent native start rejection retires one Delivery and unblocks FIFO."""

    manager, _other, engine, engine_b, starts = managers
    admitted = await manager.deliver(
        DeliveryRequest(session_id="ses_fsm", priority="p3", content="invalid payload"),
        context=_context(),
    )
    following = await manager.deliver(
        DeliveryRequest(session_id="ses_fsm", priority="p3", content="continue FIFO"),
        context=_context(),
    )
    with engine.connect() as conn:
        turn = delivery_store.get_turn(conn, str(admitted.turn_id))
    assert turn is not None
    attempt_id = str(turn["start_attempt_id"])

    # The terminal writer may resume FIFO before its async caller wakes. Check
    # the actual ordering boundary: no dispatch while the commit is blocked.
    with engine_b.connect() as blocker:
        blocker.exec_driver_sql("BEGIN IMMEDIATE")
        rejection = asyncio.create_task(manager.reconcile_start_attempt_not_written(
            str(admitted.turn_id), attempt_id, backend="opencode", invalid_input=True,
        ))

        async def pending_commit():
            while str(admitted.turn_id) not in manager._pending_terminals:
                await asyncio.sleep(0.01)

        await asyncio.wait_for(pending_commit(), timeout=2)
        assert len(starts) == 1
        assert _row(engine, str(following.delivery_id))["state"] == "queued"
        blocker.rollback()
    assert await rejection
    delivery = _row(engine, str(admitted.delivery_id))
    assert delivery["state"] == "retired"
    history = json.loads(delivery["delivery_history_json"])["events"]
    assert history[-1]["outcome"] == "invalid_input"
    assert _row(engine, str(following.delivery_id))["state"] == "claimed"
    with engine.connect() as conn:
        terminal = delivery_store.get_turn(conn, str(admitted.turn_id))
        assert delivery_store.claimable_fifo_head(conn, "ses_fsm") is None
    assert terminal is not None
    assert terminal["terminal_outcome"] == "not_written"

    await asyncio.sleep(0)
    assert _row(engine, str(following.delivery_id))["state"] == "claimed"
    assert [text for _, text in starts] == ["invalid payload", "continue FIFO"]


def test_pre_dispatch_hydration_failure_is_definitively_recoverable(managers) -> None:
    first, restarted, engine, _engine_b, starts = managers

    def fail_before_dispatch(*_args, **_kwargs):
        raise OSError("attachment lookup failed before dispatch")

    first._hydrate_delivery_context = fail_before_dispatch
    admitted = asyncio.run(
        first.deliver(
            DeliveryRequest(session_id="ses_fsm", priority="p3", content="retry safely"),
            context=_context(),
        )
    )

    row = _row(engine, str(admitted.delivery_id))
    assert row["state"] == "queued"
    with engine.connect() as conn:
        failed_turn = delivery_store.get_turn(conn, str(admitted.turn_id))
    assert failed_turn is not None
    assert failed_turn["terminal_outcome"] == "not_written"
    assert starts == []

    asyncio.run(restarted.recover_durable_delivery_state("ses_fsm"))

    assert [text for _turn_id, text in starts] == ["retry safely"]
    assert _row(engine, str(admitted.delivery_id))["state"] == "claimed"


@pytest.mark.parametrize(
    ("trigger_kind", "definition_id"),
    [
        ("scheduled", "task_123"),
        ("watch", "watch_123"),
        ("webhook", "webhook_123"),
        ("hook", None),
        ("agent_run", None),
        ("activity_recovery", None),
    ],
)
def test_scheduled_submit_preserves_trigger_provenance_after_prewrite_failure(
    managers,
    monkeypatch,
    trigger_kind,
    definition_id,
) -> None:
    manager, _other, engine, _engine_b, starts = managers
    published: list[tuple[str, dict]] = []

    def fail_before_dispatch(*_args, **_kwargs):
        raise OSError("attachment lookup failed before dispatch")

    manager._hydrate_delivery_context = fail_before_dispatch
    monkeypatch.setattr(
        "core.inbox_events.bus.publish",
        lambda event, payload: published.append((event, payload)),
    )

    context = _context()
    context.platform_specific.update(
        {
            "task_trigger_kind": trigger_kind,
            "task_definition_id": definition_id,
        }
    )
    result = asyncio.run(
        manager.submit(
            "ses_fsm",
            context,
            "retry exact scheduled work",
            source=SOURCE_SCHEDULED,
        )
    )

    assert result.route == "enqueued"
    assert result.queue_persisted is True
    assert result.delivery_state == "queued" and result.message_id is None
    assert starts == []
    rows = _rows(engine)
    assert len(rows) == 1
    assert rows[0]["state"] == "queued"
    payload = delivery_store.delivery_payload(rows[0])
    assert payload["author_name"] == trigger_kind
    assert payload["author_id"] == definition_id
    assert ("queue.updated", {"session_id": "ses_fsm"}) in published


@pytest.mark.parametrize("status", ["running", "canceled", "failed"])
def test_terminal_agent_run_wins_after_start_claim_before_native_dispatch(managers, status) -> None:
    """MESSAGE-DELIVERY-344: an unwritten cancellation releases only its own batch input."""
    manager, _other, engine, _engine_b, starts = managers
    delivery_id = delivery_store.new_delivery_id()
    surviving_delivery_id = delivery_store.new_delivery_id()
    turn_id = delivery_store.new_turn_id()
    attempt_id = delivery_store.new_attempt_id()
    run_id = "run-canceled-after-start-claim"
    now = "2026-08-01T00:00:00Z"
    with manager._runtime_start_owner("ses_fsm", "codex") as owner, engine.begin() as conn:
        conn.execute(
            agent_runs.insert().values(
                id=run_id,
                definition_id=None,
                run_type="agent",
                status="queued",
                delivery_id=delivery_id,
                session_id="ses_fsm",
                created_at=now,
                updated_at=now,
                metadata_json="{}",
            )
        )
        delivery = delivery_store.insert_delivery(
            conn,
            delivery_id=delivery_id,
            session_id="ses_fsm",
            priority="p3",
            state="queued",
            snapshot=delivery_store.message_snapshot(
                scope_id=None,
                session_id="ses_fsm",
                platform="avibe",
                author="harness",
                source="harness",
                message_type="harness",
                text="must not run",
                native_message_id=f"agent_run:{run_id}",
            ),
            dispatch_text="must not run",
        )
        surviving = delivery_store.insert_delivery(
            conn,
            delivery_id=surviving_delivery_id,
            session_id="ses_fsm",
            priority="p3",
            state="queued",
            snapshot=delivery_store.message_snapshot(
                scope_id=None,
                session_id="ses_fsm",
                platform="avibe",
                author="harness",
                source="harness",
                message_type="harness",
                text="surviving batch input",
            ),
            dispatch_text="surviving batch input",
        )
        assert manager._claim_start_batch(
            conn,
            owner=owner,
            turn_id=turn_id,
            session_id="ses_fsm",
            backend="codex",
            deliveries=[delivery, surviving],
            dispatch_text="must not run\n\nsurviving batch input",
            attempt_id=attempt_id,
        )
        assert conn.execute(select(agent_runs.c.started_at).where(agent_runs.c.id == run_id)).scalar_one()
        conn.execute(update(agent_runs).where(agent_runs.c.id == run_id).values(
            status=status, cancel_requested=int(status == "running"),
        ))

    assert asyncio.run(manager._start_persisted_turn(turn_id, context=_context())) is False
    assert [text for _turn_id, text in starts] == ["surviving batch input"]
    assert _row(engine, delivery_id)["state"] == "retired"
    surviving_after = _row(engine, surviving_delivery_id)
    assert surviving_after["state"] == "claimed"
    assert surviving_after["turn_id"] != turn_id
    with engine.connect() as conn:
        turn = delivery_store.get_turn(conn, turn_id)
    assert turn is not None and turn["terminal_outcome"] == "not_written"
    assert turn["terminal_evidence_kind"] == "agent_run_terminal_before_native_dispatch"


@pytest.mark.asyncio
@pytest.mark.parametrize("restart", [False, True])
@pytest.mark.parametrize(("status", "proof", "expected"), [
    ("succeeded", "tool_call", "completed"),
    ("failed", "tool_call", "failed"),
    ("failed", "tool_result", "failed"),
    ("failed", "assistant", "failed"),
    ("canceled", "silent_terminal", "canceled"),
    ("canceled", "reply", "canceled"),
    ("succeeded", "run_only", "completed"),
    ("failed", "output", "failed"),
    ("failed", "other_turn", None),
])
async def test_terminal_run_recovery_after_busy_native_bind(managers, monkeypatch, status, proof, expected, restart):
    """MESSAGE-DELIVERY-344: terminal Run recovery cannot undo a native execution."""
    manager, recovery, engine, _engine_b, starts = managers
    now = "2026-08-01T00:00:01Z"
    delivery_id = delivery_store.new_delivery_id()
    _insert_queued_delivery_with_run(
        engine, delivery_id=delivery_id, text="do this once", now=now, run_id="run", trigger="agent_run",
    )
    backend = "vibey" if proof in {"tool_result", "silent_terminal", "assistant"} else "codex"
    with engine.begin() as conn:
        conn.execute(update(agent_sessions).values(agent_backend=backend))
    await _run_with_busy_bind(manager, monkeypatch, starts, backend=backend)
    [(turn_id, _)] = starts
    with engine.begin() as conn:
        turn = delivery_store.get_turn(conn, turn_id)
        assert turn["state"] == "starting" and turn["start_receipt_outcome"] != "accepted"
        if proof in {"tool_call", "tool_result", "silent_terminal", "other_turn"}:
            conn.execute(agent_events.insert().values(
                id="tool", session_id="ses_fsm", turn_id=turn_id if proof != "other_turn" else "other",
                platform="avibe", event_type="tool_call" if proof == "other_turn" else proof,
                visibility="context" if proof == "tool_result" else "trace", content_json="{}", metadata_json="{}",
                created_at=now, updated_at=now,
            ))
        if proof == "assistant":
            response = messages_service.append(
                conn, scope_id=None, session_id="ses_fsm", platform="avibe", author="agent", source="agent",
                message_type="assistant", text="response", metadata={"turn_id": turn_id},
            )
            conn.execute(update(messages).where(messages.c.id == response["id"]).values(context_seq=1))
        if proof == "reply":
            assert delivery_store.record_turn_reply(conn, turn_id, "done")
        conn.execute(update(agent_runs).where(agent_runs.c.id == "run").values(
            status=status, completed_at=now, result_text="response" if proof == "output" else None,
        ))

    if restart:
        await recovery.recover_durable_delivery_state("ses_fsm", service_restart=True)
    for _ in range(2):
        await recovery._resume_durable_session("ses_fsm")
    assert starts == [(turn_id, "do this once")]
    with engine.connect() as conn:
        recovered = delivery_store.get_turn(conn, turn_id)
        delivery = delivery_store.get_delivery(conn, delivery_id)
        if expected is None and restart:
            assert recovered["terminal_outcome"] == "failed" and recovered["start_receipt_outcome"] == "unknown"
            assert delivery["state"] == "retired" and delivery["message_id"] is None
            return
        assert recovered["terminal_outcome"] == expected
        assert delivery["turn_id"] == turn_id
        if expected is None:
            assert recovered["state"] == "starting" and delivery["state"] == "claimed"
            assert delivery["message_id"] is None
        else:
            assert recovered["terminal_evidence_kind"] == "agent_run_terminal_after_native_dispatch"
            assert recovered["start_receipt_outcome"] == "accepted"
            assert delivery["state"] == "accepted" and delivery["message_id"] == delivery_id
            assert delivery_store.message_for_delivery(conn, delivery) is not None


async def _run_with_busy_bind(manager, monkeypatch, starts, *, backend="codex", cancel_run=None):
    busy = Mock(side_effect=sqlite3.OperationalError("database is locked"))

    async def dispatch(_controller, context, text, **kwargs):
        set_dispatch_phase(context, DISPATCH_PHASE_ATTEMPTING)
        starts.append((context.platform_specific["turn_token"], text))
        with monkeypatch.context() as patch:
            patch.setattr("core.session_turns.reserve_write_lock", busy)
            await manager.schedule_native_start(context, backend=backend, runtime_key="key", runtime_turn_id="runtime")
        if cancel_run:
            await manager.cancel("ses_fsm", agent_run_id=cancel_run)
        return TurnDispatchOutcome(error=None, settled_by=SETTLED_BY_TERMINAL_RESULT, backend_dispatch_attempted=True)

    with monkeypatch.context() as patch:
        patch.setattr("core.session_turns.dispatch_turn_with_outcome", dispatch)
        patch.setattr(manager, "_run", SessionTurnManager._run.__get__(manager))
        assert await manager.drain_delivery_queue("ses_fsm")
        await manager.in_flight["ses_fsm"].task
    busy.assert_called_once()


@pytest.fixture
def linked_batch(managers):
    from core.scheduled_tasks import ScheduledTaskService, ScheduledTaskStore, TaskExecutionStore
    from storage.background import SQLiteBackgroundTaskStore

    manager, recovery, engine, _engine_b, starts = managers
    path = Path(str(engine.url.database))
    store = SQLiteBackgroundTaskStore(path)
    requests = TaskExecutionStore(root=path.parent / "unused")
    definitions = ScheduledTaskStore(path=path.parent / "unused.json")
    requests._sqlite = definitions._sqlite = store
    service = ScheduledTaskService(controller=manager.controller, store=definitions, request_store=requests)
    manager.controller.scheduled_task_service = recovery.controller.scheduled_task_service = service
    for index, name in enumerate(("first", "second")):
        _insert_queued_delivery_with_run(
            engine, delivery_id=delivery_store.new_delivery_id(), text=name, now=f"2026-08-01T00:00:0{index}Z",
            run_id=name, trigger="agent_run",
        )
    yield manager, recovery, engine, starts
    store.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("persistent", [False, True])
async def test_busy_run_dispatch_fence_preserves_batch(linked_batch, monkeypatch, persistent):
    """MESSAGE-DELIVERY-344: a rolled-back guard is not a failed native launch."""
    manager, _, engine, starts = linked_batch
    original = delivery_store.mark_start_unknown
    attempts = []
    loop_thread = threading.get_ident()

    def busy(conn, turn_id, **kwargs):
        marked = original(conn, turn_id, **kwargs)
        if kwargs["receipt"].get("reason") == "run_dispatch_attempted":
            attempts.append(threading.get_ident())
            if persistent or len(attempts) == 1:
                raise sqlite3.OperationalError("database is locked")  # roll back even the receipt
        return marked

    async def dispatch(_controller, context, text, **kwargs):
        starts.append((context.platform_specific["turn_token"], text))
        await manager.schedule_native_start(context, backend="codex", runtime_key="key", runtime_turn_id="runtime")
        return TurnDispatchOutcome(error=None, settled_by=SETTLED_BY_TERMINAL_RESULT, backend_dispatch_attempted=True)

    monkeypatch.setattr(manager, "_run", SessionTurnManager._run.__get__(manager))
    monkeypatch.setattr("core.session_turns.dispatch_turn_with_outcome", dispatch)
    with monkeypatch.context() as patch:
        patch.setattr(delivery_store, "mark_start_unknown", busy)
        assert await manager.drain_delivery_queue("ses_fsm")
        await manager.in_flight["ses_fsm"].task
    with engine.connect() as conn:
        assert conn.execute(select(agent_runs.c.status)).scalars().all() == ["running", "running"]
    assert loop_thread not in attempts and len(attempts) == (3 if persistent else 2)
    if persistent:
        assert not starts and not manager.in_flight
        with engine.connect() as conn:
            turn = delivery_store.active_turn(conn, "ses_fsm")
            assert turn["state"] == "starting" and turn["start_receipt_outcome"] is None
            assert turn["settled_by"] is None
        assert [row["state"] for row in _rows(engine)] == ["claimed", "claimed"]
        observations, _ = manager.scan_runtime_delivery_recovery(limit=10, occupied=frozenset())
        [owner] = observations
        assert owner.turn_id == turn["id"] and await manager.recover_runtime_delivery_observation(owner)
        await manager.in_flight["ses_fsm"].task
    [(turn_id, text)] = starts
    assert "first" in text and "second" in text
    assert [(row["turn_id"], row["state"]) for row in _rows(engine)] == [(turn_id, "accepted")] * 2


@pytest.mark.asyncio
async def test_busy_run_refusal_keeps_unlaunched_sibling(linked_batch, monkeypatch):
    """MESSAGE-DELIVERY-344: the guard's refusal transaction can also lose the writer."""
    manager, recovery, engine, starts = linked_batch
    dispatch = AsyncMock()
    with monkeypatch.context() as patch:
        patch.setattr(manager, "_run", SessionTurnManager._run.__get__(manager))
        patch.setattr("core.session_turns.dispatch_turn_with_outcome", dispatch)
        busy = Mock(side_effect=sqlite3.OperationalError("database is locked"))
        patch.setattr(manager, "_terminal_run_start_outcome", busy)
        assert await manager.drain_delivery_queue("ses_fsm")
        with engine.begin() as conn:
            conn.execute(update(agent_runs).where(agent_runs.c.id == "first").values(status="canceled"))
        await manager.in_flight["ses_fsm"].task
    busy.assert_called_once()
    dispatch.assert_not_awaited()
    with engine.connect() as conn:
        assert delivery_store.active_turn(conn, "ses_fsm")["start_receipt_outcome"] is None
        assert conn.scalar(select(agent_runs.c.status).where(agent_runs.c.id == "second")) == "running"
    await recovery._resume_durable_session("ses_fsm")
    assert [text for _, text in starts] == ["second"]


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["stop", "mixed", "running"])
async def test_restart_with_proven_batch_after_busy_bind(linked_batch, monkeypatch, case):
    """MESSAGE-DELIVERY-344: a missing unanimous result does not negate acceptance."""
    manager, recovery, engine, starts = linked_batch
    await _run_with_busy_bind(manager, monkeypatch, starts, cancel_run="first" if case == "stop" else None)
    [(turn_id, _)] = starts
    with engine.begin() as conn:
        assert delivery_store.record_turn_reply(conn, turn_id, "native output")
        if case == "stop":
            conn.execute(update(agent_runs).values(cancel_requested=1))
        if case == "mixed":
            conn.execute(update(agent_runs).where(agent_runs.c.id == "first").values(status="succeeded"))
    await recovery.recover_durable_delivery_state("ses_fsm", service_restart=True)
    await recovery._resume_durable_session("ses_fsm")
    assert len(starts) == 1 and len(_rows(engine)) == 2
    with engine.connect() as conn:
        turn = delivery_store.get_turn(conn, turn_id)
        assert turn["start_receipt_outcome"] == "accepted"
        assert turn["terminal_outcome"] == ("canceled" if case == "stop" else "failed")
        rows = delivery_store.initial_deliveries_for_turn(conn, turn_id)
        assert len(rows) == 2
        assert {row["message_id"] for row in rows} == {turn["initial_delivery_id"]}
        assert all(row["state"] == "accepted" for row in rows)
        assert delivery_store.message_for_delivery(conn, rows[0])["content_text"] == "first\nsecond"
        statuses = conn.execute(select(agent_runs.c.status).order_by(agent_runs.c.id)).scalars().all()
        assert statuses == {"stop": ["canceled"] * 2, "mixed": ["succeeded", "failed"], "running": ["failed"] * 2}[case]


@pytest.mark.asyncio
async def test_pending_stop_after_busy_native_bind_cannot_replay_batch(managers, monkeypatch):
    manager, recovery, engine, _engine_b, starts = managers
    for name in ("first", "second"):
        _insert_queued_delivery_with_run(
            engine, delivery_id=delivery_store.new_delivery_id(), text=name, now="2026-08-01T00:00:01Z", run_id=name,
        )
    await _run_with_busy_bind(manager, monkeypatch, starts, cancel_run="first")
    [(turn_id, _)] = starts
    with engine.connect() as conn:
        assert delivery_store.get_turn(conn, turn_id)["control_state"] == "pending"
        assert len(delivery_store.initial_deliveries_for_turn(conn, turn_id)) == 2
    await recovery._resume_durable_session("ses_fsm")
    assert len(starts) == 1
    assert [row["state"] for row in _rows(engine)] == ["claimed", "claimed"]


@pytest.mark.parametrize("claimed", [False, True])
def test_terminal_run_wins_after_turn_launch_before_runner_dispatch(
    managers,
    monkeypatch,
    claimed,
) -> None:
    manager, _other, engine, _engine_b, starts = managers
    run = SessionTurnManager._run.__get__(manager)
    native_dispatch = AsyncMock()
    monkeypatch.setattr("core.session_turns.dispatch_turn_with_outcome", native_dispatch)
    delivery_id = delivery_store.new_delivery_id()
    turn_id = delivery_store.new_turn_id()
    run_id = "run-failed-after-turn-launch"
    now = "2026-08-01T00:00:00Z"
    with engine.begin() as conn:
        delivery = delivery_store.insert_delivery(
            conn,
            delivery_id=delivery_id,
            session_id="ses_fsm",
            priority="p3",
            state="queued",
            snapshot=delivery_store.message_snapshot(
                scope_id=None,
                session_id="ses_fsm",
                platform="avibe",
                author="harness",
                source="harness",
                message_type="harness",
                text="must still not run",
            ),
            dispatch_text="must still not run",
        )
        delivery_store.claim_start_batch(
            conn,
            turn_id=turn_id,
            session_id="ses_fsm",
            backend="codex",
            deliveries=[delivery],
            dispatch_text="must still not run",
        )
        conn.execute(
            agent_runs.insert().values(
                id=run_id,
                run_type="task_run",
                status="failed",
                started_at=now if claimed else None,
                session_id="ses_fsm",
                delivery_id=delivery_id,
                cancel_requested=0,
                error="task result was not recorded",
                created_at=now,
                completed_at=now,
                updated_at=now,
                metadata_json="{}",
            )
        )

    _insert_queued_delivery_with_run(
        engine, delivery_id=delivery_store.new_delivery_id(), text="next", now=now,
    )

    async def launch() -> None:
        await run(
            "ses_fsm",
            _context(),
            "must still not run",
            source="scheduled",
            logical_turn_id=turn_id,
            delivery_id=delivery_id,
            durable_preallocated=True,
        )
        await manager.in_flight["ses_fsm"].task

    asyncio.run(launch())

    native_dispatch.assert_not_awaited()
    with engine.connect() as conn:
        turn = delivery_store.get_turn(conn, turn_id)
    assert turn is not None
    assert _row(engine, delivery_id)["state"] == "retired"
    assert [text for _, text in starts] == ["next"]
    assert turn["terminal_outcome"] == "not_written"
    assert turn["settled_by"] == "terminal_run"


def test_definite_handler_prewrite_exit_requeues_through_terminal_boundary(
    managers,
    monkeypatch,
) -> None:
    manager, _other, engine, _engine_b, _starts = managers
    manager._run = SessionTurnManager._run.__get__(manager, SessionTurnManager)
    delivery_id = delivery_store.new_delivery_id()
    turn_id = delivery_store.new_turn_id()
    with engine.begin() as conn:
        delivery = delivery_store.insert_delivery(
            conn,
            delivery_id=delivery_id,
            session_id="ses_fsm",
            priority="p3",
            state="queued",
            snapshot=delivery_store.message_snapshot(
                scope_id=None,
                session_id="ses_fsm",
                platform="avibe",
                author="user",
                source="user",
                message_type="user",
                text="retry after backend is enabled",
            ),
            dispatch_text="retry after backend is enabled",
        )
        delivery_store.claim_start_batch(
            conn,
            turn_id=turn_id,
            session_id="ses_fsm",
            backend="opencode",
            deliveries=[delivery],
            dispatch_text="retry after backend is enabled",
        )

    async def definite_prewrite_exit(*_args, **_kwargs):
        return TurnDispatchOutcome(
            error="agent 'opencode' is not available",
            settled_by=SETTLED_BY_TERMINAL_RESULT,
            backend_dispatch_attempted=False,
        )

    monkeypatch.setattr(
        "core.session_turns.dispatch_turn_with_outcome",
        definite_prewrite_exit,
    )

    async def run() -> None:
        await manager._run(
            "ses_fsm",
            _context(),
            "retry after backend is enabled",
            logical_turn_id=turn_id,
            delivery_id=delivery_id,
            durable_preallocated=True,
        )
        await manager.in_flight["ses_fsm"].task

    asyncio.run(run())

    assert _row(engine, delivery_id)["state"] == "queued"
    with engine.connect() as conn:
        turn = delivery_store.get_turn(conn, turn_id)
    assert turn is not None
    assert turn["terminal_outcome"] == "not_written"
    assert turn["settled_by"] == "no_terminal_result"


@pytest.mark.parametrize("contended", [False, True])
@pytest.mark.parametrize("input_fate", ["held", "requeued", "retired"])
def test_a_prewrite_failure_notice_settles_its_turn_as_unwritten(
    managers,
    monkeypatch,
    input_fate,
    contended,
) -> None:
    """A failure reported before the backend was reached (its Agent is disabled) ends
    with a failure notice, whose terminal write cannot land on a start never accepted.
    The Turn still settles as unwritten: left open, it showed the session running and
    re-ran the input on every recovery pass. An input that needs its owner's decision
    is held for an explicit retry rather than retried on its own; one whose surface
    cannot retry it (a chat app) is retired, so it holds no later input behind it."""
    manager, _other, engine, _engine_b, _starts = managers
    manager._run = SessionTurnManager._run.__get__(manager, SessionTurnManager)
    delivery_id = delivery_store.new_delivery_id()
    turn_id = delivery_store.new_turn_id()
    with engine.begin() as conn:
        delivery = delivery_store.insert_delivery(
            conn,
            delivery_id=delivery_id,
            session_id="ses_fsm",
            priority="p3",
            state="queued",
            snapshot=delivery_store.message_snapshot(
                scope_id=None,
                session_id="ses_fsm",
                platform="avibe",
                author="user",
                source="user",
                message_type="user",
                text="hello",
            ),
            dispatch_text="hello",
        )
        delivery_store.claim_start_batch(
            conn,
            turn_id=turn_id,
            session_id="ses_fsm",
            backend="codex",
            deliveries=[delivery],
            dispatch_text="hello",
        )

    manager.controller.emit_agent_message = AsyncMock()
    if contended:
        terminalize = manager._run_terminalize_transaction
        attempts = []

        def contend_once(**kwargs):
            if kwargs["evidence_kind"] != "terminal_result":
                return terminalize(**kwargs)
            if not attempts:
                # Hold a real writer just for the runner's first terminal write.
                with engine.connect() as blocker:
                    blocker.exec_driver_sql("BEGIN IMMEDIATE")
                    tx = terminalize(**kwargs)
            else:
                tx = terminalize(**kwargs)
            attempts.append((tx.contended, tx.start_acceptance_unproven))
            return tx

        monkeypatch.setattr(manager, "_run_terminalize_transaction", contend_once)

    async def failure_notice_before_backend(_controller, context, *_args, **_kwargs):
        set_dispatch_phase(context, DISPATCH_PHASE_PREWRITE)
        if input_fate == "held":
            mark_prewrite_recovery_required(context, "agent_unavailable")
        elif input_fate == "retired":
            mark_prewrite_input_retired(context, "agent_unavailable")
        # What the notice's terminal emit hands its runner.
        context.platform_specific[TERMINAL_COMMIT_KEY] = {
            "settled_by": SETTLED_BY_TERMINAL_RESULT,
            "evidence": {"result_text": "", "terminal_error": "agent 'codex' is disabled"},
        }
        return TurnDispatchOutcome(
            error="agent 'codex' is disabled",
            settled_by=SETTLED_BY_TERMINAL_RESULT,
            backend_dispatch_attempted=False,
        )

    monkeypatch.setattr(
        "core.session_turns.dispatch_turn_with_outcome",
        failure_notice_before_backend,
    )
    queue_updates: list[str] = []
    monkeypatch.setattr(SessionTurnManager, "_publish_queue_update", staticmethod(queue_updates.append))

    async def run() -> None:
        await manager._run(
            "ses_fsm",
            _context(),
            "hello",
            logical_turn_id=turn_id,
            delivery_id=delivery_id,
            durable_preallocated=True,
        )
        await manager.in_flight["ses_fsm"].task

    asyncio.run(run())

    if contended:
        assert attempts == [(True, False), (False, True)]
    assert "ses_fsm" not in manager.in_flight
    assert turn_id not in manager._pending_terminals
    with engine.connect() as conn:
        turn = delivery_store.get_turn(conn, turn_id)
    assert turn is not None
    assert (turn["state"], turn["terminal_outcome"]) == ("terminal", "not_written")
    assert turn["start_receipt_outcome"] == "not_written"
    row = _row(engine, delivery_id)
    assert row["state"] == ("retired" if input_fate == "retired" else "queued")
    # An open Workbench view drops a retired input from its queue strip.
    if input_fate == "retired":
        assert "ses_fsm" in queue_updates
    assert delivery_store.requires_explicit_start_retry(row) is (input_fate == "held")


@pytest.mark.parametrize("with_terminal_commit, stopped", [(True, False), (False, False), (False, True)])
def test_an_input_the_user_was_told_to_resend_is_retired_when_its_runner_is_cancelled(
    managers,
    monkeypatch,
    with_terminal_commit,
    stopped,
) -> None:
    """A chat app's notice told the user to send the message again, then the runner was
    cancelled (Stop or shutdown) before the Turn settled. The input is retired all the same:
    left for restart to replay, it could run twice."""
    manager, _other, engine, _engine_b, _starts = managers
    manager._run = SessionTurnManager._run.__get__(manager, SessionTurnManager)
    delivery_id = delivery_store.new_delivery_id()
    turn_id = delivery_store.new_turn_id()
    with engine.begin() as conn:
        delivery = delivery_store.insert_delivery(
            conn,
            delivery_id=delivery_id,
            session_id="ses_fsm",
            priority="p3",
            state="queued",
            snapshot=delivery_store.message_snapshot(
                scope_id=None,
                session_id="ses_fsm",
                platform="slack",
                author="user",
                source="user",
                message_type="user",
                text="hello",
            ),
            dispatch_text="hello",
        )
        delivery_store.claim_start_batch(
            conn,
            turn_id=turn_id,
            session_id="ses_fsm",
            backend="codex",
            deliveries=[delivery],
            dispatch_text="hello",
        )

    capture_successor = _other._run

    async def told_then_cancelled(_controller, context, *_args, **_kwargs):
        if stopped:
            manager.in_flight["ses_fsm"].cancel_settled_by = SETTLED_BY_STOPPED
            manager._run = capture_successor
        set_dispatch_phase(context, DISPATCH_PHASE_PREWRITE)
        mark_prewrite_input_retired(context, "agent_unavailable")
        if with_terminal_commit:
            context.platform_specific[TERMINAL_COMMIT_KEY] = {
                "settled_by": SETTLED_BY_TERMINAL_RESULT,
                "evidence": {"result_text": "", "terminal_error": "agent 'codex' is disabled"},
            }
        raise asyncio.CancelledError

    monkeypatch.setattr("core.session_turns.dispatch_turn_with_outcome", told_then_cancelled)

    async def run() -> None:
        await manager._run(
            "ses_fsm",
            _context(),
            "hello",
            logical_turn_id=turn_id,
            delivery_id=delivery_id,
            durable_preallocated=True,
        )
        with pytest.raises(asyncio.CancelledError):
            await manager.in_flight["ses_fsm"].task

    asyncio.run(run())

    assert _row(engine, delivery_id)["state"] == "retired"
    with engine.connect() as conn:
        turn = delivery_store.get_turn(conn, turn_id)
    assert turn is not None
    assert (turn["state"], turn["terminal_outcome"]) == ("terminal", "not_written")


@pytest.mark.anyio
@pytest.mark.parametrize("retry", ["failure_notice", "send_now"])
async def test_prewrite_retry_budget_survives_restart_and_preserves_original_input(managers, retry, monkeypatch):
    """MESSAGE-DELIVERY-031: bounded failures retain FIFO input until explicit retry."""
    from tests.backend_failure_retry_helpers import reserve_failure_retry

    manager, restarted, engine, engine_b, starts = managers
    admitted = await manager.deliver(
        DeliveryRequest(
            session_id="ses_fsm", priority="p3", content="请继续检查附件 🧪",
            content_json={"attachments": [{"name": "报告.pdf", "url": "fixture://report"}]},
        ),
        context=_context(),
    )
    original = _row(engine, admitted.delivery_id)["snapshot_json"]
    queue_events = []

    def observe_committed_queue(event, payload):
        if event == "queue.updated":
            assert payload == {"session_id": "ses_fsm"}
            # A second connection proves the notification follows commit.
            with engine_b.connect() as conn:
                row = delivery_store.get_delivery(conn, admitted.delivery_id)
            queue_events.append(delivery_store.public_delivery_payload(row))

    monkeypatch.setattr("core.inbox_events.bus.publish", observe_committed_queue)
    for attempt in range(1, 4):
        assert len(starts) == attempt
        queue_events.clear()
        manager._settle_durable_prewrite_failure(starts[-1][0], outcome=SETTLED_BY_NO_TERMINAL_RESULT)
        retained = _row(engine, admitted.delivery_id)
        assert retained["state"] == "queued"
        assert retained["snapshot_json"] == original
        assert delivery_store.requires_explicit_start_retry(retained) is (attempt == 3)
        public = delivery_store.public_delivery_payload(retained)
        assert public["requires_explicit_retry"] is (attempt == 3)
        assert public["retry_reason"] == (SETTLED_BY_NO_TERMINAL_RESULT if attempt == 3 else None)
        assert queue_events[-1]["state"] == "queued"
        assert queue_events[-1]["requires_explicit_retry"] is (attempt == 3)
        before_duplicate_settle = len(queue_events)
        manager._settle_durable_prewrite_failure(starts[-1][0], outcome=SETTLED_BY_NO_TERMINAL_RESULT)
        assert len(queue_events) == before_duplicate_settle
        await restarted.recover_durable_delivery_state("ses_fsm")
    for _ in range(3):
        assert not await manager.drain_delivery_queue("ses_fsm")
        await restarted.recover_durable_delivery_state("ses_fsm")
    assert len(starts) == 3
    assert _row(engine, admitted.delivery_id) == retained

    if retry == "failure_notice":
        with engine.begin() as conn:
            notice = messages_service.append(
                conn, session_id="ses_fsm", scope_id=None, platform="avibe",
                author="agent", source="agent", message_type="notify", text="Startup failed",
                metadata={
                    "event": "backend_failure", "backend": "codex",
                    "turn_id": starts[-1][0], "failure_id": f"turn:{starts[-1][0]}",
                },
            )
            reserved = reserve_failure_retry(conn, notice)
        assert reserved["id"] == admitted.delivery_id
        result = await restarted.deliver(
            DeliveryRequest(
                session_id="ses_fsm", priority="p3", content="must not replace original",
                delivery_id=admitted.delivery_id,
            ),
            context=_context(),
        )
        assert result.state == "claimed"
    else:
        result = await restarted.send_now("ses_fsm", expected_delivery_id=admitted.delivery_id)
        assert result["status"] == "claimed"
    assert len(starts) == 4
    assert starts[-1][1] == starts[0][1]
    assert _row(engine, admitted.delivery_id)["snapshot_json"] == original
    assert not delivery_store.public_delivery_payload(_row(engine, admitted.delivery_id))["requires_explicit_retry"]

    # Retry replenishes the budget; Send now grants only one extra attempt.
    for attempt in range(3 if retry == "failure_notice" else 1):
        manager._settle_durable_prewrite_failure(starts[-1][0], outcome=SETTLED_BY_NO_TERMINAL_RESULT)
        await restarted.recover_durable_delivery_state("ses_fsm")
    assert len(starts) == (6 if retry == "failure_notice" else 4)
    assert delivery_store.requires_explicit_start_retry(_row(engine, admitted.delivery_id))
    successor = await manager.deliver(
        DeliveryRequest(session_id="ses_fsm", priority="p3", content="后续输入"),
        context=_context(),
    )
    assert successor.state == "queued"
    assert not await restarted.drain_delivery_queue("ses_fsm")
    assert _row(engine, admitted.delivery_id)["snapshot_json"] == original


@pytest.mark.anyio
async def test_concurrent_start_refusal_does_not_spend_or_reset_prewrite_budget(managers):
    manager, restarted, engine, _other, starts = managers
    admitted = await manager.deliver(
        DeliveryRequest(session_id="ses_fsm", priority="p3", content="keep waiting"),
        context=_context(),
    )
    for outcome in (
        SETTLED_BY_NO_TERMINAL_RESULT,
        *["refused_concurrent_turn"] * 4,
        SETTLED_BY_NO_TERMINAL_RESULT,
        SETTLED_BY_NO_TERMINAL_RESULT,
    ):
        manager._settle_durable_prewrite_failure(starts[-1][0], outcome=outcome)
        await restarted.recover_durable_delivery_state("ses_fsm")
    assert len(starts) == 7
    retained = _row(engine, admitted.delivery_id)
    assert delivery_store.consecutive_prewrite_start_failures(retained) == 3
    assert delivery_store.requires_explicit_start_retry(retained)


@pytest.mark.anyio
async def test_a_held_input_does_not_block_a_new_message(managers):
    """MESSAGE-DELIVERY-031: a hold keeps its input for an explicit retry; an IM person, who
    has no Retry control, still gets a new message through."""
    manager, restarted, engine, _other, starts = managers
    held = await manager.deliver(
        DeliveryRequest(session_id="ses_fsm", priority="p1", content="first"), context=_context(),
    )
    manager._settle_durable_prewrite_failure(
        starts[-1][0], outcome=SETTLED_BY_NO_TERMINAL_RESULT,
        failure_evidence={"reason": "model_supply_refusal", "requires_explicit_retry": True},
    )
    await restarted.recover_durable_delivery_state("ses_fsm")
    assert delivery_store.requires_explicit_start_retry(_row(engine, held.delivery_id))
    count = len(starts)

    follow_up = await manager.deliver(
        DeliveryRequest(session_id="ses_fsm", priority="p1", content="second"), context=_context(),
    )

    assert follow_up.state == "claimed"
    assert [text for _, text in starts[count:]] == ["second"]
    assert delivery_store.requires_explicit_start_retry(_row(engine, held.delivery_id))


@pytest.mark.anyio
async def test_prewrite_batched_retry_budget_is_per_input(managers):
    manager, restarted, engine, _other, starts = managers
    older = await manager.deliver(
        DeliveryRequest(session_id="ses_fsm", priority="p3", content="older"),
        context=_context(),
    )
    manager._settle_durable_prewrite_failure(starts[-1][0], outcome=SETTLED_BY_NO_TERMINAL_RESULT)
    await restarted.recover_durable_delivery_state("ses_fsm")
    newer = await manager.deliver(
        DeliveryRequest(session_id="ses_fsm", priority="p3", content="新输入"),
        context=_context(),
    )
    snapshot = _row(engine, newer.delivery_id)["snapshot_json"]
    manager._settle_durable_prewrite_failure(starts[-1][0], outcome=SETTLED_BY_NO_TERMINAL_RESULT)
    await restarted.recover_durable_delivery_state("ses_fsm")
    assert len(starts) == 3
    assert _row(engine, older.delivery_id)["turn_id"] == _row(engine, newer.delivery_id)["turn_id"]
    manager._settle_durable_prewrite_failure(starts[-1][0], outcome=SETTLED_BY_NO_TERMINAL_RESULT)
    assert delivery_store.requires_explicit_start_retry(_row(engine, older.delivery_id))
    assert not delivery_store.requires_explicit_start_retry(_row(engine, newer.delivery_id))
    assert delivery_store.consecutive_prewrite_start_failures(_row(engine, newer.delivery_id)) == 1
    assert not await restarted.drain_delivery_queue("ses_fsm")
    with engine.begin() as conn:
        assert delivery_store.retire_queued(conn, "ses_fsm", older.delivery_id)
    assert await restarted.drain_delivery_queue("ses_fsm")
    assert len(starts) == 4
    assert starts[-1][1] == "新输入"
    assert _row(engine, newer.delivery_id)["snapshot_json"] == snapshot


@pytest.mark.anyio
@pytest.mark.parametrize("permanent", [False, True])
@pytest.mark.parametrize(
    "outcome",
    [
        "refused_concurrent_turn",
        SETTLED_BY_NO_TERMINAL_RESULT,
        "transient_start_failure",
        "native_start_attempt_absent",
    ],
)
async def test_send_now_no_write_preserves_existing_retry_hold(managers, permanent, outcome):
    """MESSAGE-DELIVERY-031: changing failure classes never resets a one-shot hold."""
    from tests.backend_failure_retry_helpers import reserve_failure_retry

    manager, restarted, engine, _other, starts = managers
    admitted = await manager.deliver(
        DeliveryRequest(
            session_id="ses_fsm", priority="p3", content="仍然保留",
            content_json={"attachments": [{"name": "报告.pdf", "url": "fixture://report"}]},
        ),
        context=_context(),
    )
    original = _row(engine, admitted.delivery_id)["snapshot_json"]
    reason = "codex_resume_unavailable" if permanent else SETTLED_BY_NO_TERMINAL_RESULT
    for _ in range(1 if permanent else 3):
        manager._settle_durable_prewrite_failure(
            starts[-1][0], outcome=SETTLED_BY_NO_TERMINAL_RESULT,
            failure_evidence={"reason": reason, "requires_explicit_retry": True} if permanent else None,
        )
        await restarted.recover_durable_delivery_state("ses_fsm")
    for _ in range(2):
        assert delivery_store.requires_explicit_start_retry(_row(engine, admitted.delivery_id))
        result = await manager.send_now("ses_fsm", expected_delivery_id=admitted.delivery_id)
        assert result["status"] == "claimed"
        assert not delivery_store.requires_explicit_start_retry(_row(engine, admitted.delivery_id))
        if outcome == "native_start_attempt_absent":
            with engine.connect() as conn:
                turn = delivery_store.get_turn(conn, starts[-1][0])
            assert await manager.reconcile_start_attempt_not_written(
                turn["id"], turn["start_attempt_id"], backend="codex",
            )
        else:
            manager._settle_durable_prewrite_failure(starts[-1][0], outcome=outcome)
        retained = _row(engine, admitted.delivery_id)
        assert retained["state"] == "queued"
        assert retained["snapshot_json"] == original
        held = delivery_store.public_delivery_payload(retained)
        assert held["requires_explicit_retry"] is True
        assert held["retry_reason"] == reason
        count = len(starts)
        assert not await manager.drain_delivery_queue("ses_fsm")
        await restarted.recover_durable_delivery_state("ses_fsm")
        assert len(starts) == count
        assert _row(engine, admitted.delivery_id) == retained

    # Only the validated failure-notice action releases the retained hold.
    with engine.begin() as conn:
        notice = messages_service.append(
            conn, session_id="ses_fsm", scope_id=None, platform="avibe",
            author="agent", source="agent", message_type="notify", text="Startup failed",
            metadata={
                "event": "backend_failure", "backend": "codex",
                "turn_id": starts[-1][0], "failure_id": f"turn:{starts[-1][0]}",
            },
        )
        reserved = reserve_failure_retry(conn, notice)
    assert reserved["id"] == admitted.delivery_id
    assert not delivery_store.requires_explicit_start_retry(reserved)
    assert delivery_store.consecutive_prewrite_start_failures(reserved) == 0
    count = len(starts)
    assert await restarted.drain_delivery_queue("ses_fsm")
    for attempt in range(1, 4):
        assert len(starts) == count + attempt
        manager._settle_durable_prewrite_failure(starts[-1][0], outcome=SETTLED_BY_NO_TERMINAL_RESULT)
        assert delivery_store.requires_explicit_start_retry(_row(engine, admitted.delivery_id)) is (attempt == 3)
        await restarted.recover_durable_delivery_state("ses_fsm")
    assert len(starts) == count + 3
    assert _row(engine, admitted.delivery_id)["snapshot_json"] == original
    assert all(text == starts[0][1] for _, text in starts)


@pytest.mark.anyio
@pytest.mark.parametrize("outcome", ["accepted", "unknown"])
async def test_send_now_written_or_ambiguous_attempt_does_not_restore_prewrite_hold(managers, outcome):
    manager, _restarted, engine, _other, starts = managers
    admitted = await manager.deliver(
        DeliveryRequest(session_id="ses_fsm", priority="p3", content="只执行一次"),
        context=_context(),
    )
    manager._settle_durable_prewrite_failure(
        admitted.turn_id, outcome=SETTLED_BY_NO_TERMINAL_RESULT,
        failure_evidence={"reason": "codex_resume_unavailable", "requires_explicit_retry": True},
    )
    result = await manager.send_now("ses_fsm", expected_delivery_id=admitted.delivery_id)
    assert result["status"] == "claimed"
    turn_id = starts[-1][0]
    if outcome == "accepted":
        context = _context()
        context.platform_specific["turn_token"] = turn_id
        context.platform_specific["agent_runtime_turn_token"] = f"runtime-{turn_id}"
        manager.on_native_start(
            context, backend="codex", runtime_key=f"runtime-key-{turn_id}",
            runtime_turn_id=f"runtime-{turn_id}",
        )
        assert not manager._settle_durable_prewrite_failure(
            turn_id, outcome=SETTLED_BY_NO_TERMINAL_RESULT,
        )["changed"]
    else:
        released = manager._reconcile_durable_runner_release(
            turn_id, cancelled=False, failed=True, prewrite_refused=False,
            definitive_prewrite_exit=False, settled_by=None, terminal_is_error=True,
        )
        assert released["defer_queue_resume"] is True
    with engine.connect() as conn:
        turn = delivery_store.get_turn(conn, turn_id)
    assert turn["start_receipt_outcome"] == outcome
    row = _row(engine, admitted.delivery_id)
    assert row["state"] == ("accepted" if outcome == "accepted" else "claimed")
    assert not delivery_store.requires_explicit_start_retry(row)
    assert not delivery_store.public_delivery_payload(row)["requires_explicit_retry"]
    assert not await manager.drain_delivery_queue("ses_fsm")
    assert len(starts) == 2


def test_definite_handler_prewrite_exception_requeues_through_terminal_boundary(
    managers,
    monkeypatch,
) -> None:
    manager, _other, engine, _engine_b, _starts = managers
    manager._run = SessionTurnManager._run.__get__(manager, SessionTurnManager)
    delivery_id = delivery_store.new_delivery_id()
    turn_id = delivery_store.new_turn_id()
    with engine.begin() as conn:
        delivery = delivery_store.insert_delivery(
            conn,
            delivery_id=delivery_id,
            session_id="ses_fsm",
            priority="p3",
            state="queued",
            snapshot=delivery_store.message_snapshot(
                scope_id=None,
                session_id="ses_fsm",
                platform="avibe",
                author="user",
                source="user",
                message_type="user",
                text="retry after terminal persistence failure",
            ),
            dispatch_text="retry after terminal persistence failure",
        )
        delivery_store.claim_start_batch(
            conn,
            turn_id=turn_id,
            session_id="ses_fsm",
            backend="opencode",
            deliveries=[delivery],
            dispatch_text="retry after terminal persistence failure",
        )

    async def definite_prewrite_exception(_controller, context, *_args, **_kwargs):
        set_dispatch_phase(context, DISPATCH_PHASE_PREWRITE)
        raise OSError("terminal error persistence failed")

    monkeypatch.setattr(
        "core.session_turns.dispatch_turn_with_outcome",
        definite_prewrite_exception,
    )

    async def run() -> None:
        await manager._run(
            "ses_fsm",
            _context(),
            "retry after terminal persistence failure",
            logical_turn_id=turn_id,
            delivery_id=delivery_id,
            durable_preallocated=True,
        )
        await manager.in_flight["ses_fsm"].task

    asyncio.run(run())

    assert _row(engine, delivery_id)["state"] == "queued"
    with engine.connect() as conn:
        turn = delivery_store.get_turn(conn, turn_id)
    assert turn is not None
    assert turn["terminal_outcome"] == "not_written"
    assert turn["start_receipt_outcome"] == "not_written"


@pytest.mark.parametrize("first_send_delivers", [True, False], ids=["delivered", "held-then-retried"])
def test_forced_refresh_tells_a_restored_conversation_turn_why_it_stopped(managers, first_send_delivers) -> None:
    """MH-MIG-012: a Turn restored across a service restart has no in-flight task,
    yet a forced refresh still terminalizes it. Its conversation gets the same
    notice as a live Turn, on the message that started it; without one the
    thread simply stops. A send that fails is held and retried as that same
    refresh notice, since it is the only account the user will get."""
    first, restarted, engine, _engine_b, _starts = managers
    context = _context()
    admitted = asyncio.run(
        first.deliver(
            DeliveryRequest(
                session_id="ses_fsm",
                priority="p3",
                content="restored turn interrupted by a switch",
                native_message_id="m-origin",
            ),
            context=context,
        )
    )
    turn_id = str(admitted.turn_id)
    context.platform_specific["turn_token"] = turn_id
    context.platform_specific["agent_runtime_turn_token"] = f"runtime-{turn_id}"
    first._active_identity = lambda _backend, _session_id, logical_id: (
        logical_id,
        f"native-{logical_id}",
    )
    first.on_native_start(
        context,
        backend="codex",
        runtime_key=f"runtime-key-{turn_id}",
        runtime_turn_id=f"runtime-{turn_id}",
    )
    emitted, stamped = _capture_lost_turn_report(restarted)
    delivered = []

    async def _emit(_context, kind, text, **_kwargs):
        emitted.append((kind, text))
        if first_send_delivers or delivered:
            return "msg-1"
        delivered.append(False)
        return None

    restarted.controller.emit_agent_message = _emit
    restarted.begin_backend_drain("codex")

    async def _go() -> int:
        released = await restarted.release_for_backend_refresh(
            backend="codex",
            base_session_ids={"ses_fsm"},
        )
        for _ in range(5):
            await asyncio.sleep(0)
        return released

    assert asyncio.run(_go()) == 1
    with engine.connect() as conn:
        settled = delivery_store.get_turn(conn, turn_id)
    assert settled is not None and settled["terminal_evidence_kind"] == "backend_refresh"
    if not first_send_delivers:
        assert stamped == []
        assert asyncio.run(restarted.notify_transport_ready("avibe")) == 1
    assert [kind for kind, _text in emitted] == ["notify"] * (1 if first_send_delivers else 2)
    assert all(
        text.startswith("⚠️ This turn was interrupted — its Agent runtime had to be replaced")
        for _kind, text in emitted
    )
    assert stamped == [("m-origin", INTERRUPTED_REACTION_EMOJI)]


@pytest.mark.parametrize(('removed', 'language', 'expected'), [
    (False, 'en', '⏹ This turn was stopped because Walk Qwen was turned off. Turn it on again in Settings, then send the request again if the work still needs doing.'),
    (False, 'zh', '⏹ 本轮执行已停止，因为 Walk Qwen 已被关闭。请在设置中重新开启它；如果这项工作仍需完成，再重新发送请求。'),
    (True, 'en', '⏹ This turn was stopped because Walk Qwen was removed. Start a new session with another assistant, then send the request again if the work still needs doing.'),
    (True, 'zh', '⏹ 本轮执行已停止，因为 Walk Qwen 已被移除。可以新开一个会话，换一个助手；如果这项工作仍需完成，再重新发送请求。'),
])
def test_configured_turn_stop_notice(managers, removed, language, expected):
    from storage import configured_assistants as registry

    manager, _, engine, _, _ = managers
    with engine.begin() as conn:
        backend = registry.create(conn, name='First name', verified=registry.CheckedCommand('private-peer', False, []))
        registry.change(conn, backend, name='Walk Qwen', enabled=not removed)
        if removed:
            registry.remove(conn, backend)
        else:
            registry.change(conn, backend, enabled=False)
    manager.controller._get_lang = lambda: language
    emitted, _ = _capture_lost_turn_report(manager)

    async def deliver():
        manager._notify_backend_refresh('ses_fsm', '', '', backend, context=_context(), settled_by='backend_disabled')
        pending = [task for task in asyncio.all_tasks() if task.get_name() == 'backend-refresh-notice:ses_fsm']
        assert len(pending) == 1
        await pending[0]

    asyncio.run(deliver())
    assert emitted == [('notify', expected)]


@pytest.mark.parametrize(
    ("settled_by", "outcome", "session_status", "notice"),
    [
        ("backend_refresh", "failed", "failed", "⚠️ This turn was interrupted — its Agent runtime had to be replaced"),
        ("backend_disabled", "canceled", "idle", "⏹ This turn was stopped because Codex was turned off."),
        # Running Agents End: the user's own stop, which needs no explanation.
        ("stopped", "canceled", "idle", None),
    ],
    ids=["refresh", "disable", "end"],
)
def test_forced_backend_refresh_fails_unresolved_start_instead_of_blocking(
    managers, settled_by, outcome, session_status, notice,
) -> None:
    """A forced refresh fails an unresolved start, while a disable (RUNTIME-GEN-006)
    or an End cancels it, since the user chose it. None leaves the start blocking."""
    manager, _other, engine, _engine_b, _starts = managers
    delivery_id = delivery_store.new_delivery_id()
    turn_id = delivery_store.new_turn_id()
    with engine.begin() as conn:
        delivery = delivery_store.insert_delivery(
            conn,
            delivery_id=delivery_id,
            session_id="ses_fsm",
            priority="p3",
            state="queued",
            snapshot=delivery_store.message_snapshot(
                scope_id=None,
                session_id="ses_fsm",
                platform="avibe",
                author="user",
                source="user",
                message_type="user",
                text="ambiguous during forced refresh",
            ),
            dispatch_text="ambiguous during forced refresh",
        )
        delivery_store.claim_start_batch(
            conn,
            turn_id=turn_id,
            session_id="ses_fsm",
            backend="codex",
            deliveries=[delivery],
            dispatch_text="ambiguous during forced refresh",
        )
    manager.begin_backend_drain("codex")
    emitted, _stamped = _capture_lost_turn_report(manager)

    async def _go() -> int:
        released = await manager.release_for_backend_refresh(
            backend="codex",
            base_session_ids={"ses_fsm"},
            settled_by=settled_by,
        )
        for _ in range(5):
            await asyncio.sleep(0)
        return released

    released = asyncio.run(_go())

    assert released == 1
    assert _row(engine, delivery_id)["state"] == "retired"
    # MH-MIG-012: the refresh retired this conversation's input, so it says so.
    assert [kind for kind, _text in emitted] == (["notify"] if notice else [])
    if notice:
        assert emitted[0][1].startswith(notice)
    with engine.connect() as conn:
        turn = delivery_store.get_turn(conn, turn_id)
        status = conn.execute(
            select(agent_sessions.c.agent_status).where(
                agent_sessions.c.id == "ses_fsm"
            )
        ).scalar_one()
    assert turn is not None
    assert turn["state"] == "terminal"
    assert turn["terminal_outcome"] == outcome
    assert turn["terminal_evidence_kind"] == "backend_refresh_start_failed"
    assert status == session_status


def test_backend_refresh_defers_successor_activated_by_old_turn_cancellation(
    managers,
    monkeypatch,
) -> None:
    manager, _other, engine, _engine_b, _starts = managers
    manager._run = SessionTurnManager._run.__get__(manager, SessionTurnManager)
    native_started = asyncio.Event()

    async def long_native_turn(_controller, context, *_args, **_kwargs):
        logical_turn_id = str(context.platform_specific["turn_token"])
        context.platform_specific["agent_runtime_turn_token"] = (
            f"runtime-{logical_turn_id}"
        )
        manager._active_identity = lambda _backend, _session_id, logical_id: (
            logical_id,
            f"native-{logical_id}",
        )
        manager.on_native_start(
            context,
            backend="codex",
            runtime_key=f"runtime-key-{logical_turn_id}",
            runtime_turn_id=f"runtime-{logical_turn_id}",
        )
        native_started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(
        "core.session_turns.dispatch_turn_with_outcome",
        long_native_turn,
    )

    async def run() -> tuple[str, str, str]:
        admitted = await manager.deliver(
            DeliveryRequest(
                session_id="ses_fsm",
                priority="p3",
                content="old backend work",
            ),
            context=_context(),
        )
        assert admitted.turn_id
        await asyncio.wait_for(native_started.wait(), timeout=3)
        replacement = await manager.deliver(
            DeliveryRequest(
                session_id="ses_fsm",
                priority="p0",
                content="replacement after refresh",
            ),
            context=_context(),
        )
        assert replacement.state == "waiting_terminal"
        with engine.connect() as conn:
            old_turn = delivery_store.get_turn(conn, str(admitted.turn_id))
        assert old_turn is not None and old_turn["control_successor_turn_id"]
        successor_turn_id = str(old_turn["control_successor_turn_id"])

        manager.begin_backend_drain("codex")
        released = await manager.release_for_backend_refresh(
            backend="codex",
            base_session_ids={"ses_fsm"},
        )
        assert released == 1
        return str(admitted.turn_id), successor_turn_id, str(replacement.delivery_id)

    old_turn_id, successor_turn_id, replacement_delivery_id = asyncio.run(run())

    with engine.connect() as conn:
        old_turn = delivery_store.get_turn(conn, old_turn_id)
        successor = delivery_store.get_turn(conn, successor_turn_id)
        replacement = delivery_store.get_delivery(conn, replacement_delivery_id)
    assert old_turn is not None and old_turn["state"] == "terminal"
    assert successor is not None and successor["state"] == "terminal"
    assert replacement is not None and replacement["state"] == "queued"
    assert manager._deferred_restart_sessions == {"codex": {"ses_fsm"}}


def test_restore_registration_failure_terminalizes_exact_start(managers) -> None:
    manager, _other, engine, _engine_b, _starts = managers
    delivery_id = delivery_store.new_delivery_id()
    turn_id = delivery_store.new_turn_id()
    with engine.begin() as conn:
        delivery = delivery_store.insert_delivery(
            conn,
            delivery_id=delivery_id,
            session_id="ses_fsm",
            priority="p3",
            state="queued",
            snapshot=delivery_store.message_snapshot(
                scope_id=None,
                session_id="ses_fsm",
                platform="avibe",
                author="user",
                source="user",
                message_type="user",
                text="restore registration failure",
            ),
            dispatch_text="restore registration failure",
        )
        delivery_store.claim_start_batch(
            conn,
            turn_id=turn_id,
            session_id="ses_fsm",
            backend="opencode",
            deliveries=[delivery],
            dispatch_text="restore registration failure",
        )

    assert manager.fail_restored_backend_turn(
        turn_id,
        backend="opencode",
        reason="poll_registration_failed",
    )

    assert _row(engine, delivery_id)["state"] == "retired"
    with engine.connect() as conn:
        turn = delivery_store.get_turn(conn, turn_id)
        status = conn.execute(
            select(agent_sessions.c.agent_status).where(
                agent_sessions.c.id == "ses_fsm"
            )
        ).scalar_one()
    assert turn is not None
    assert turn["state"] == "terminal"
    assert turn["terminal_outcome"] == "failed"
    assert turn["terminal_evidence_kind"] == "backend_restore_failed"
    assert status == "failed"


def test_materialized_message_preserves_submission_and_acceptance_times(managers) -> None:
    manager, _other, engine, _engine_b, _starts = managers
    turn_id, _context_value = asyncio.run(_activate(manager, text="ordered input"))
    with engine.connect() as conn:
        turn = delivery_store.get_turn(conn, turn_id)
        assert turn is not None
        delivery = conn.execute(
            select(message_deliveries).where(
                message_deliveries.c.id == turn["initial_delivery_id"]
            )
        ).mappings().one()
        message = conn.execute(
            select(messages).where(messages.c.id == delivery["id"])
        ).mappings().one()
    assert message["created_at"] == messages_service.canonical_message_timestamp(
        delivery["submitted_at"]
    )
    assert message["delivered_at"] == delivery["materialized_at"]


def test_two_restart_recoveries_claim_reserved_submission_once(managers) -> None:
    first, second, engine, _engine_b, starts = managers
    delivery_id = delivery_store.new_delivery_id()
    with engine.begin() as conn:
        delivery_store.insert_delivery(
            conn,
            delivery_id=delivery_id,
            session_id="ses_fsm",
            priority="p3",
            state="reserved",
            snapshot=delivery_store.message_snapshot(
                scope_id=None,
                session_id="ses_fsm",
                platform="avibe",
                author="user",
                source="user",
                text="recover once",
            ),
            dispatch_text="recover once",
        )
    barrier = threading.Barrier(2)
    original_first = first._delivery_backend
    original_second = second._delivery_backend

    def synchronized(original):
        def wrapped(session_id, context):
            barrier.wait(timeout=5)
            return original(session_id, context)

        return wrapped

    first._delivery_backend = synchronized(original_first)
    second._delivery_backend = synchronized(original_second)
    with ThreadPoolExecutor(max_workers=2) as pool:
        _results = [
            future.result(timeout=5)
            for future in (
                pool.submit(asyncio.run, first.recover_durable_delivery_state()),
                pool.submit(asyncio.run, second.recover_durable_delivery_state()),
            )
        ]

    assert [text for _, text in starts] == ["recover once"]
    assert _row(engine, delivery_id)["state"] == "claimed"


@pytest.mark.anyio
async def test_concurrent_im_attachment_retry_keeps_one_reserved_owner(
    managers,
    tmp_path: Path,
    monkeypatch,
) -> None:
    manager, _other, engine, _engine_b, _starts = managers
    first_path = tmp_path / "first.txt"
    retry_path = tmp_path / "retry.txt"
    first_path.write_text("first", encoding="utf-8")
    retry_path.write_text("retry", encoding="utf-8")
    controller = SimpleNamespace(
        config=SimpleNamespace(language="en"),
        im_client=SimpleNamespace(formatter=None),
        settings_manager=SimpleNamespace(sessions=SimpleNamespace()),
        session_manager=SimpleNamespace(),
        receiver_tasks={},
    )
    handler = MessageHandler(controller)
    handler.set_session_handler(
        SimpleNamespace(ensure_agent_session_id=lambda *_args, **_kwargs: "ses_fsm")
    )
    monkeypatch.setattr("storage.db.get_cached_sqlite_engine", lambda: engine)

    def context() -> MessageContext:
        return MessageContext(
            user_id="U1",
            channel_id="C1",
            message_id="native-attachment-1",
            platform="slack",
        )

    async def admit(path: Path) -> None:
        await handler._admit_human_delivery(
            manager=manager,
            context=context(),
            dispatch_text="review attachment",
            display_text="review attachment",
            processed_files=[
                FileAttachment(
                    name=path.name,
                    mimetype="text/plain",
                    local_path=str(path),
                    size=path.stat().st_size,
                )
            ],
            session_key="slack::C1",
            agent_name="codex",
            session_anchor="base-session",
            working_path="/tmp",
            vibe_agent=None,
            explicit_subagent=None,
            downloaded_attachment_paths=[str(path)],
            admission_context={},
        )

    from storage import agent_session_rows, media_service

    probes = []
    unlinks = []
    fingerprint, unlink = media_service._fingerprint, Path.unlink
    lock = agent_session_rows.reserve_write_lock
    writer_started = False

    def observe_lock(conn):
        nonlocal writer_started
        writer_started = True
        return lock(conn)

    def observe_probe(path):
        if path == str(first_path):
            assert not writer_started
        probes.append(threading.get_ident())
        return fingerprint(path)

    def observe_unlink(path, **kwargs):
        if path == retry_path:
            unlinks.append(threading.get_ident())
        return unlink(path, **kwargs)

    monkeypatch.setattr(agent_session_rows, "reserve_write_lock", observe_lock)
    monkeypatch.setattr(media_service, "_fingerprint", observe_probe)
    monkeypatch.setattr(Path, "unlink", observe_unlink)
    await admit(first_path)
    assert writer_started
    await admit(retry_path)
    assert probes and unlinks and threading.get_ident() not in probes + unlinks

    with engine.connect() as conn:
        deliveries = conn.execute(select(message_deliveries)).mappings().all()
        media = conn.execute(select(media_objects)).mappings().all()
    assert len(deliveries) == 1
    assert len(media) == 1
    assert media[0]["local_path"] == str(first_path)
    assert first_path.exists()
    assert not retry_path.exists()


@pytest.mark.anyio
@pytest.mark.parametrize("reply_text", ["yes", "好的"], ids=["en-yes", "zh-hao-de"])
async def test_im_short_affirmative_replies_are_admitted_as_ordinary_messages(
    managers,
    monkeypatch,
    reply_text: str,
) -> None:
    """Short affirmative IM replies during a running Turn are ordinary queued messages."""
    manager, _other, engine, _engine_b, starts = managers
    await _activate(manager, text="run the script")
    starts_before = list(starts)
    acks = _record_admission_acks(manager)

    handler = MessageHandler(
        SimpleNamespace(
            config=SimpleNamespace(language="en"),
            im_client=SimpleNamespace(formatter=None),
            settings_manager=SimpleNamespace(sessions=SimpleNamespace()),
            session_manager=SimpleNamespace(),
            receiver_tasks={},
            processing_indicator=manager.controller.processing_indicator,
        )
    )
    handler.set_session_handler(
        SimpleNamespace(ensure_agent_session_id=lambda *_args, **_kwargs: "ses_fsm")
    )
    monkeypatch.setattr("storage.db.get_cached_sqlite_engine", lambda: engine)
    reply_context = MessageContext(
        user_id="U_OWNER",
        channel_id="C1",
        thread_id="T1",
        message_id="native-reply-1",
        platform="slack",
        is_original_human_text=True,
    )
    await handler._admit_human_delivery(
        manager=manager,
        context=reply_context,
        dispatch_text=reply_text,
        display_text=reply_text,
        processed_files=[],
        session_key="slack::C1",
        # An explicit OpenCode subagent is the IM input the policy queues.
        agent_name="opencode",
        session_anchor="base-session",
        working_path="/tmp",
        vibe_agent=None,
        explicit_subagent="reviewer",
        downloaded_attachment_paths=[],
        admission_context={},
    )
    delivery = _row(engine, reply_context.platform_specific["delivery_id"])
    assert starts == starts_before
    assert delivery["state"] == "queued"
    assert [ack[2] for ack in acks] == ["queued"]


def test_reserved_attachment_only_submission_recovers_exact_dispatch_inputs(
    managers,
    tmp_path: Path,
) -> None:
    from storage import media_service

    manager, _other, engine, _engine_b, _starts = managers
    attachment = tmp_path / "input.txt"
    attachment.write_text("durable attachment", encoding="utf-8")
    delivery_id = delivery_store.new_delivery_id()
    with engine.begin() as conn:
        token = media_service.register(
            conn,
            scope_id=None,
            session_id="ses_fsm",
            kind="file",
            source="user_upload",
            local_path=str(attachment),
            file_name="input.txt",
            content_type="text/plain",
        )
        delivery_store.insert_delivery(
            conn,
            delivery_id=delivery_id,
            session_id="ses_fsm",
            priority="p3",
            state="reserved",
            snapshot=delivery_store.message_snapshot(
                scope_id=None,
                session_id="ses_fsm",
                platform="avibe",
                author="user",
                source="user",
                text="",
                content={"attachments": [{"token": token}]},
                message_kind="original",
            ),
            dispatch_text="",
        )
    dispatched: list[tuple[str, list[str], str, bool, bool]] = []

    async def capture(_session_id, context, text, **_kwargs):
        dispatched.append(
            (
                text,
                [str(item.local_path) for item in (context.files or [])],
                context.message_kind,
                context.is_original_human_text is True,
                context.is_original_human_attachment is True,
            )
        )
        _complete_capture_admission(context)

    manager._run = capture
    asyncio.run(manager.recover_durable_delivery_state())

    assert dispatched == [("", [str(attachment)], "original", True, True)]
    assert _row(engine, delivery_id)["state"] == "claimed"


@pytest.mark.parametrize("invalid_reference", ["missing", "revoked", "wrong_session"])
def test_reserved_attachment_only_submission_requires_a_resolvable_reference(
    managers,
    tmp_path: Path,
    invalid_reference: str,
) -> None:
    from storage import media_service

    manager, _other, engine, _engine_b, starts = managers
    delivery_id = delivery_store.new_delivery_id()
    token = "missing-attachment-token"
    if invalid_reference == "wrong_session":
        _seed_session(engine, "ses_other")
    with engine.begin() as conn:
        if invalid_reference != "missing":
            attachment = tmp_path / f"{invalid_reference}.txt"
            attachment.write_text("invalid durable attachment", encoding="utf-8")
            attachment_session_id = "ses_fsm"
            if invalid_reference == "wrong_session":
                attachment_session_id = "ses_other"
            token = media_service.register(
                conn,
                scope_id=None,
                session_id=attachment_session_id,
                kind="file",
                source="user_upload",
                local_path=str(attachment),
                file_name=attachment.name,
                content_type="text/plain",
            )
            if invalid_reference == "revoked":
                conn.execute(
                    update(media_objects)
                    .where(media_objects.c.token == token)
                    .values(revoked_at="2026-08-01T00:00:01Z")
                )
        delivery_store.insert_delivery(
            conn,
            delivery_id=delivery_id,
            session_id="ses_fsm",
            priority="p3",
            state="reserved",
            snapshot=delivery_store.message_snapshot(
                scope_id=None,
                session_id="ses_fsm",
                platform="avibe",
                author="user",
                source="user",
                text="",
                content={"attachments": [{"token": token}]},
            ),
            dispatch_text="",
        )
        conn.execute(
            agent_runs.insert().values(
                id=f"run_invalid_attachment_{invalid_reference}",
                run_type="agent",
                status="queued",
                session_id="ses_fsm",
                delivery_id=delivery_id,
                cancel_requested=0,
                created_at="2026-08-01T00:00:00Z",
                updated_at="2026-08-01T00:00:00Z",
                metadata_json="{}",
            )
        )

    assert asyncio.run(manager.recover_durable_delivery_state()) == ["ses_fsm"]

    assert starts == []
    assert _row(engine, delivery_id)["state"] == "retired"
    with engine.connect() as conn:
        run = conn.execute(
            select(agent_runs).where(
                agent_runs.c.id == f"run_invalid_attachment_{invalid_reference}"
            )
        ).mappings().one()
    assert run["status"] == "canceled"
    assert run["cancel_requested"] == 1


def test_fifo_claim_retires_invalid_attachment_head_and_starts_next(
    managers,
) -> None:
    manager, _other, engine, _engine_b, starts = managers
    invalid_id = delivery_store.new_delivery_id()
    valid_id = delivery_store.new_delivery_id()
    with engine.begin() as conn:
        delivery_store.insert_delivery(
            conn,
            delivery_id=invalid_id,
            session_id="ses_fsm",
            priority="p3",
            state="queued",
            snapshot=delivery_store.message_snapshot(
                scope_id=None,
                session_id="ses_fsm",
                platform="avibe",
                author="user",
                source="user",
                text="",
                content={"attachments": [{"token": "deleted-token"}]},
            ),
            dispatch_text="",
            now="2026-08-01T00:00:01Z",
        )
        delivery_store.insert_delivery(
            conn,
            delivery_id=valid_id,
            session_id="ses_fsm",
            priority="p3",
            state="queued",
            snapshot=delivery_store.message_snapshot(
                scope_id=None,
                session_id="ses_fsm",
                platform="avibe",
                author="user",
                source="user",
                text="valid following input",
            ),
            dispatch_text="valid following input",
            now="2026-08-01T00:00:02Z",
        )

    assert asyncio.run(manager.drain_delivery_queue("ses_fsm"))

    assert _row(engine, invalid_id)["state"] == "retired"
    assert _row(engine, valid_id)["state"] == "claimed"
    assert [text for _turn_id, text in starts] == ["valid following input"]


def _insert_queued_delivery_with_run(
    engine,
    *,
    delivery_id: str,
    text: str,
    now: str,
    run_id: str | None = None,
    run_status: str = "queued",
    cancel_requested: int = 0,
    trigger: str | None = None,
) -> None:
    with engine.begin() as conn:
        delivery_store.insert_delivery(
            conn,
            delivery_id=delivery_id,
            session_id="ses_fsm",
            priority="p3",
            state="queued",
            snapshot=delivery_store.message_snapshot(
                scope_id=None,
                session_id="ses_fsm",
                platform="avibe",
                author="harness" if trigger else "user",
                source="harness" if trigger else "user",
                message_type="harness" if trigger else "user",
                metadata={SCHEDULED_PROVENANCE_KEY: {"platform_specific": {
                    "task_trigger_kind": trigger, "task_execution_id": run_id,
                }}} if trigger else {},
                text=text,
            ),
            dispatch_text=text,
            now=now,
        )
        if run_id is not None:
            conn.execute(
                agent_runs.insert().values(
                    id=run_id,
                    run_type="agent",
                    status=run_status,
                    session_id="ses_fsm",
                    delivery_id=delivery_id,
                    cancel_requested=cancel_requested,
                    created_at=now,
                    updated_at=now,
                    metadata_json="{}",
                )
            )


@pytest.mark.parametrize("release", ["cancelled", "send_now", "stale", "manual"])
def test_hfr_513_restart_fences_only_clock_fires_already_in_delivery_fifo(managers, tmp_path, monkeypatch, release):
    """HFR-513: a request-only gate misses the scheduled successor released at Turn end."""
    from vibe import runtime

    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    manager, _other, engine, _engine_b, starts = managers
    path = runtime.get_restart_status_path()
    path.parent.mkdir(exist_ok=True, parents=True)
    runtime.write_json(path, {"state": "scheduled", "job_id": "restart"})
    delivery_id = delivery_store.new_delivery_id()
    _insert_queued_delivery_with_run(
        engine, delivery_id=delivery_id, text="digest", now="2026-08-01T00:00:01Z", run_id="digest", trigger="scheduled",
    )
    source = "cli" if release == "manual" else "scheduler"
    with engine.begin() as conn:
        conn.execute(update(agent_runs).where(agent_runs.c.id == "digest").values(run_type="scheduled", source_kind=source))
    from sqlalchemy import event

    plans = []

    def explain(_conn, cursor, statement, parameters, *_):
        if "agent_runs.source_kind =" in statement and "agent_runs.run_type =" in statement:
            plans.extend(row[3] for row in cursor.execute("EXPLAIN QUERY PLAN " + statement, parameters))

    event.listen(engine, "before_cursor_execute", explain)
    try:
        asyncio.run(manager.drain_delivery_queue("ses_fsm"))
    finally:
        event.remove(engine, "before_cursor_execute", explain)
    assert any("SEARCH agent_runs" in plan and "(id=?)" in plan for plan in plans), plans
    if source == "scheduler":
        assert not starts and _row(engine, delivery_id)["state"] == "queued"
        if release == "send_now":
            asyncio.run(manager.send_now("ses_fsm", expected_delivery_id=delivery_id))
        else:
            if release == "stale":
                import os

                os.utime(path, (1, 1))
            else:
                runtime.write_json(path, {"state": "cancelled"})
            asyncio.run(manager.drain_delivery_queue("ses_fsm"))
    assert [text for _, text in starts] == ["digest"]


def test_hfr_513_restart_delay_is_not_idle_time(managers, tmp_path, monkeypatch):
    """HFR-513: an idle Session must not retire a held Task on the five-minute sweep."""
    from storage.background import SQLiteBackgroundTaskStore
    from vibe import runtime

    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    _, _, engine, *_ = managers
    path = runtime.get_restart_status_path()
    path.parent.mkdir(exist_ok=True, parents=True)
    runtime.write_json(path, {"state": "scheduled", "job_id": "restart"})
    _insert_queued_delivery_with_run(
        engine, delivery_id="held", text="digest", now="2100-01-01T12:00:00Z",
        run_id="digest", run_status="running", trigger="scheduled",
    )
    with engine.begin() as conn:
        conn.execute(update(agent_runs).where(agent_runs.c.id == "digest").values(run_type="scheduled", source_kind="scheduler"))
    store = SQLiteBackgroundTaskStore(Path(engine.url.database))
    for minute in (0, 6, 7, 13):
        if minute == 7:
            runtime.write_json(path, {"state": "cancelled"})
        store.sweep_stale_runs(owned_run_ids={"digest"}, error_texts={}, now=f"2100-01-01T12:{minute:02d}:00Z")
        assert _row(engine, "held")["state"] == ("retired" if minute == 13 else "queued")


def test_hfr_513_an_ambiguous_start_keeps_its_replay_warning_during_a_restart(managers, tmp_path, monkeypatch):
    """HFR-513: requeueing an unknown start as ordinary FIFO would drop the warning."""
    from vibe import runtime

    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    first, restarted, engine, _, starts = managers
    _insert_queued_delivery_with_run(
        engine, delivery_id="digest", text="once", now="2026-08-01T00:00:01Z", run_id="task", trigger="scheduled",
    )
    with engine.begin() as conn:
        conn.execute(update(agent_runs).where(agent_runs.c.id == "task").values(run_type="scheduled", source_kind="scheduler"))

    async def ambiguous(*args, **kwargs):
        raise OSError("connection lost after native write")

    first._run = ambiguous
    asyncio.run(first.drain_delivery_queue("ses_fsm"))
    path = runtime.get_restart_status_path()
    path.parent.mkdir(exist_ok=True, parents=True)
    runtime.write_json(path, {"state": "running", "job_id": "restart"})
    restarted._active_identity = lambda *_args: None
    asyncio.run(restarted.recover_durable_delivery_state())
    (_, replay), = starts
    assert "may have been delivered before restart" in replay and replay.endswith("once")


@pytest.mark.parametrize(("denied_when", "cancel_requested"), [("fifo_claim", 0), ("native_start", 0), ("fifo_claim", 1)])
def test_access_refused_report_handoff_owes_failure_instead_of_silent_cancellation(
    managers, monkeypatch, denied_when: str, cancel_requested: int,
) -> None:
    """An ACL change can refuse a report before or after claim; neither starts a Turn."""
    manager, _other, engine, _engine_b, starts = managers
    delivery_id = delivery_store.new_delivery_id()
    _insert_queued_delivery_with_run(
        engine, delivery_id=delivery_id, text="triage", now="2026-08-01T00:00:01Z", run_id="report",
        cancel_requested=cancel_requested,
    )
    with engine.begin() as conn:
        conn.execute(update(agent_runs).where(agent_runs.c.id == "report").values(
            run_type="agent_run", source_kind="harness_failure_report",
        ))
    if denied_when == "native_start":
        with manager._runtime_start_owner("ses_fsm", "codex") as owner, engine.begin() as conn:
            turn_id = manager._claim_fifo_batch_in_transaction(conn, owner=owner, session_id="ses_fsm", backend="codex")
            assert turn_id
    def deny_remote_delivery(_conn, _delivery, *, web_bot_grant=None):
        return "remote_project_access_forbidden"

    monkeypatch.setattr(type(manager), "_remote_delivery_execution_denial", staticmethod(deny_remote_delivery))
    if denied_when == "native_start":
        assert not asyncio.run(manager._start_persisted_turn(turn_id))
    else:
        asyncio.run(manager.drain_delivery_queue("ses_fsm"))
    assert starts == []
    assert _row(engine, delivery_id)["state"] == "retired"
    with engine.connect() as conn:
        run = conn.execute(select(agent_runs).where(agent_runs.c.id == "report")).mappings().one()
    if cancel_requested:
        assert run["status"] == "canceled"
        assert "owed_failure_notice" not in json.loads(run["metadata_json"])
    else:
        assert run["status"] == "failed"
        assert run["error"] == "remote_project_access_forbidden"
        assert json.loads(run["metadata_json"])["owed_failure_notice"]["state"] == "pending"


@pytest.mark.parametrize(
    ("run_status", "cancel_requested"),
    [("failed", 0), ("completed", 0), ("canceled", 0), ("queued", 1)],
)
def test_fifo_claim_retires_head_whose_agent_run_can_no_longer_start(
    managers,
    run_status: str,
    cancel_requested: int,
) -> None:
    """A settled Agent Run must not brick its Session's queue (crash loop)."""

    manager, _other, engine, _engine_b, starts = managers
    poisoned_id = delivery_store.new_delivery_id()
    valid_id = delivery_store.new_delivery_id()
    _insert_queued_delivery_with_run(
        engine,
        delivery_id=poisoned_id,
        text="unexecutable head",
        now="2026-08-01T00:00:01Z",
        run_id="run_settled_before_claim",
        run_status=run_status,
        cancel_requested=cancel_requested,
    )
    _insert_queued_delivery_with_run(
        engine,
        delivery_id=valid_id,
        text="valid following input",
        now="2026-08-01T00:00:02Z",
    )

    assert asyncio.run(manager.drain_delivery_queue("ses_fsm"))

    assert _row(engine, poisoned_id)["state"] == "retired"
    assert _row(engine, valid_id)["state"] == "claimed"
    assert [text for _turn_id, text in starts] == ["valid following input"]


def test_recovery_survives_queued_delivery_whose_agent_run_settled(
    managers,
) -> None:
    """Startup recovery must not raise on a Delivery its Run already abandoned."""

    manager, _other, engine, _engine_b, starts = managers
    poisoned_id = delivery_store.new_delivery_id()
    _insert_queued_delivery_with_run(
        engine,
        delivery_id=poisoned_id,
        text="watch fire whose run failed",
        now="2026-08-01T00:00:01Z",
        run_id="run_failed_before_restart",
        run_status="failed",
    )

    assert asyncio.run(manager.recover_durable_delivery_state(service_restart=True)) == []

    assert _row(engine, poisoned_id)["state"] == "retired"
    assert starts == []


def test_recovery_binds_agentless_session_before_draining_queue(managers) -> None:
    """Startup repairs the pre-fix queue state instead of crashing again."""

    manager, _other, engine, _engine_b, starts = managers
    delivery_id = delivery_store.new_delivery_id()
    with engine.begin() as conn:
        conn.execute(
            update(agent_sessions)
            .where(agent_sessions.c.id == "ses_fsm")
            .values(
                agent_id=None,
                agent_name=None,
                agent_backend="",
                agent_variant="default",
            )
        )
        delivery_store.insert_delivery(
            conn,
            delivery_id=delivery_id,
            session_id="ses_fsm",
            priority="p3",
            state="queued",
            snapshot=delivery_store.message_snapshot(
                scope_id=None,
                session_id="ses_fsm",
                platform="avibe",
                author="user",
                source="user",
                text="recover the queued turn",
            ),
            dispatch_text="recover the queued turn",
        )
    manager.bind_context(_agentless_context)
    manager.controller.resolve_vibe_agent_for_context = lambda *_args, **_kwargs: SimpleNamespace(
        id="agent-codex",
        name="reviewer",
        backend="codex",
    )

    assert asyncio.run(
        manager.recover_durable_delivery_state(service_restart=True)
    ) == []

    assert _row(engine, delivery_id)["state"] == "claimed"
    assert [text for _turn_id, text in starts] == ["recover the queued turn"]
    with engine.connect() as conn:
        binding = conn.execute(
            select(
                agent_sessions.c.agent_id,
                agent_sessions.c.agent_name,
                agent_sessions.c.agent_backend,
            ).where(agent_sessions.c.id == "ses_fsm")
        ).one()
    assert binding == ("agent-codex", "reviewer", "codex")


def test_recovery_binds_scheduled_head_from_delivery_provenance(managers) -> None:
    manager, _other, engine, _engine_b, starts = managers
    delivery_id = delivery_store.new_delivery_id()
    with engine.begin() as conn:
        conn.execute(
            update(agent_sessions)
            .where(agent_sessions.c.id == "ses_fsm")
            .values(
                agent_id=None,
                agent_name=None,
                agent_backend="",
                agent_variant="default",
            )
        )
        delivery_store.insert_delivery(
            conn,
            delivery_id=delivery_id,
            session_id="ses_fsm",
            priority="p3",
            state="queued",
            snapshot=delivery_store.message_snapshot(
                scope_id=None,
                session_id="ses_fsm",
                platform="avibe",
                author="harness",
                source="harness",
                text="recover scheduled turn",
                metadata={
                    SCHEDULED_PROVENANCE_KEY: {
                        "platform_specific": {
                            "task_trigger_kind": "agent_run",
                            "vibe_agent_id": "agent-scheduled",
                            "vibe_agent_name": "scheduled",
                        }
                    }
                },
            ),
            dispatch_text="recover scheduled turn",
        )
    manager.bind_context(_agentless_context)
    manager.controller.resolve_vibe_agent_for_context = lambda _context, **kwargs: (
        SimpleNamespace(
            id="agent-scheduled",
            name="scheduled",
            backend="claude",
        )
        if kwargs.get("override_agent_name") == "scheduled"
        else None
    )

    assert asyncio.run(manager.recover_durable_delivery_state(service_restart=True)) == []

    assert _row(engine, delivery_id)["state"] == "claimed"
    assert [text for _turn_id, text in starts] == ["recover scheduled turn"]
    with engine.connect() as conn:
        binding = conn.execute(
            select(
                agent_sessions.c.agent_id,
                agent_sessions.c.agent_name,
                agent_sessions.c.agent_backend,
            ).where(agent_sessions.c.id == "ses_fsm")
        ).one()
    assert binding == ("agent-scheduled", "scheduled", "claude")


@pytest.mark.parametrize("backend", ["vibey", "codex"])
def test_run_route_follows_the_accepted_turn_including_a_later_steer(managers, backend):
    from sqlalchemy import event

    manager, _, engine, _, starts = managers
    now = "2026-08-01T00:00:01Z"
    plans = []

    @event.listens_for(engine, "before_cursor_execute")
    def explain(_conn, cursor, statement, params, *_):
        if statement.startswith("UPDATE agent_runs SET model="):
            plans.extend(r[3] for r in cursor.execute("EXPLAIN QUERY PLAN " + statement, params))

    with engine.begin() as conn:
        conn.execute(update(agent_sessions).values(agent_backend=backend, agent_variant=backend))
    for rid in ("first", "second", "later"):
        _insert_queued_delivery_with_run(engine, delivery_id=delivery_store.new_delivery_id(), text=rid,
                                         now=now, run_id=rid, trigger="agent_run")
    with engine.begin() as conn:
        conn.execute(update(agent_runs).values(model="old", reasoning_effort="high"))
    assert asyncio.run(manager.drain_delivery_queue("ses_fsm"))
    turn_id = starts[0][0]
    context = _context()
    effort = "medium" if backend == "vibey" else None
    route = {"model": "chosen", "reasoning_effort": effort}
    context.platform_specific["turn_token"] = turn_id
    context.platform_specific["vibey_execution" if backend == "vibey" else "run_route"] = route
    plans.clear()
    manager.on_native_start(context, backend=backend, runtime_key="key", runtime_turn_id="runtime")
    assert any("SEARCH agent_runs USING INDEX uq_agent_runs_delivery" in plan for plan in plans), plans
    with engine.begin() as conn:
        assert conn.execute(select(agent_runs.c.model, agent_runs.c.reasoning_effort)).all() == [("chosen", effort)] * 3
        conn.execute(update(agent_sessions).values(model="next", reasoning_effort="medium"))
    did = delivery_store.new_delivery_id()
    _insert_queued_delivery_with_run(engine, delivery_id=did, text="steer", now=now, run_id="steer", trigger="agent_run")
    with engine.begin() as conn:
        row = delivery_store.get_delivery(conn, did)
        delivery_store.open_steer_attempt_batch(conn, deliveries=[row], turn_id=turn_id,
                                                expected_native_turn_id="native", attempt_id="steer-attempt")
        assert delivery_store.materialize_steer_acceptance(conn, leader_delivery_id=did,
            expected_attempt_id="steer-attempt", turn_id=turn_id, evidence={})
        assert conn.execute(select(agent_runs.c.model, agent_runs.c.reasoning_effort).where(
            agent_runs.c.id == "steer")).one() == ("chosen", effort)


def test_optional_run_route_write_cannot_lose_a_task_input(managers):
    manager, _, engine, _, starts = managers
    did = delivery_store.new_delivery_id()
    _insert_queued_delivery_with_run(engine, delivery_id=did, text="task", now="2026-08-01T00:00:01Z",
                                     run_id="task", trigger="scheduled")
    assert asyncio.run(manager.drain_delivery_queue("ses_fsm"))
    with engine.begin() as conn:
        conn.exec_driver_sql("CREATE TRIGGER no_stamp BEFORE UPDATE OF model ON agent_runs "
                             "BEGIN SELECT RAISE(ABORT, 'failed attribution'); END")
    context = _context()
    context.platform_specific.update(turn_token=starts[0][0], run_route={"model": "chosen"})
    manager.on_native_start(context, backend="codex", runtime_key="key", runtime_turn_id="runtime")
    assert _row(engine, did)["state"] == "accepted"
    with engine.connect() as conn:
        assert conn.scalar(select(messages.c.content_text).where(messages.c.id == did)) == "task"


def test_fifo_claim_starts_head_whose_agent_run_is_still_queued(
    managers,
) -> None:
    manager, _other, engine, _engine_b, starts = managers
    delivery_id = delivery_store.new_delivery_id()
    _insert_queued_delivery_with_run(
        engine,
        delivery_id=delivery_id,
        text="claimable input",
        now="2026-08-01T00:00:01Z",
        run_id="run_claimable",
    )

    assert asyncio.run(manager.drain_delivery_queue("ses_fsm"))

    assert _row(engine, delivery_id)["state"] == "claimed"
    assert [text for _turn_id, text in starts] == ["claimable input"]
    with engine.connect() as conn:
        run = conn.execute(
            select(agent_runs).where(agent_runs.c.id == "run_claimable")
        ).mappings().one()
    assert run["status"] == "running"


def test_send_now_retires_head_whose_agent_run_can_no_longer_start(
    managers,
) -> None:
    """Explicit promotion must not raise on the same poisoned row startup drain retires."""

    manager, _other, engine, _engine_b, starts = managers
    poisoned_id = delivery_store.new_delivery_id()
    _insert_queued_delivery_with_run(
        engine,
        delivery_id=poisoned_id,
        text="head whose run failed",
        now="2026-08-01T00:00:01Z",
        run_id="run_settled_at_head",
        run_status="failed",
    )

    promoted = asyncio.run(
        manager.deliver(
            DeliveryRequest(
                session_id="ses_fsm",
                priority="p1",
                content=None,
                expected_delivery_id=poisoned_id,
            ),
            context=_context(),
        )
    )

    assert promoted.state == "refused"
    assert promoted.reason == "stale_head"
    assert _row(engine, poisoned_id)["state"] == "retired"
    assert starts == []


def test_p3_admission_retires_poisoned_backlog_and_still_starts(
    managers,
) -> None:
    """Immediate admission drains past a settled Run instead of raising on it."""

    manager, _other, engine, _engine_b, starts = managers
    poisoned_id = delivery_store.new_delivery_id()
    _insert_queued_delivery_with_run(
        engine,
        delivery_id=poisoned_id,
        text="backlog whose run failed",
        now="2026-08-01T00:00:01Z",
        run_id="run_settled_before_admission",
        run_status="failed",
    )

    admitted = asyncio.run(
        manager.deliver(
            DeliveryRequest(session_id="ses_fsm", priority="p3", content="fresh input"),
            context=_context(),
        )
    )

    assert _row(engine, poisoned_id)["state"] == "retired"
    assert admitted.turn_id
    assert _row(engine, str(admitted.delivery_id))["state"] == "claimed"
    assert [text for _turn_id, text in starts] == ["fresh input"]


def test_final_dispatch_gate_retires_batch_when_attachment_expires_after_claim(
    managers,
    tmp_path: Path,
    monkeypatch,
) -> None:
    from core.inbox_events import bus
    from storage import media_service

    manager, _other, engine, _engine_b, starts = managers
    published: list[tuple[str, dict]] = []
    monkeypatch.setattr(bus, "publish", lambda event, payload: published.append((event, payload)))
    attachment = tmp_path / "expires-after-claim.txt"
    attachment.write_text("expires after claim", encoding="utf-8")
    delivery_id = delivery_store.new_delivery_id()
    with manager._runtime_start_owner("ses_fsm", "codex") as start_owner, engine.begin() as conn:
        token = media_service.register(
            conn,
            scope_id=None,
            session_id="ses_fsm",
            kind="file",
            source="user_upload",
            local_path=str(attachment),
            file_name=attachment.name,
            content_type="text/plain",
        )
        delivery_store.insert_delivery(
            conn,
            delivery_id=delivery_id,
            session_id="ses_fsm",
            priority="p3",
            state="queued",
            snapshot=delivery_store.message_snapshot(
                scope_id=None,
                session_id="ses_fsm",
                platform="avibe",
                author="user",
                source="user",
                text="",
                content={"attachments": [{"token": token}]},
            ),
            dispatch_text="",
        )
        turn_id = manager._claim_fifo_batch_in_transaction(
            conn,
            owner=start_owner,
            session_id="ses_fsm",
            backend="codex",
        )
        assert turn_id is not None
    with engine.begin() as conn:
        conn.execute(
            update(media_objects)
            .where(media_objects.c.token == token)
            .values(revoked_at="2026-08-01T00:00:01Z")
        )

    assert not asyncio.run(manager._start_persisted_turn(turn_id))

    assert starts == []
    assert _row(engine, delivery_id)["state"] == "retired"
    with engine.connect() as conn:
        turn = delivery_store.get_turn(conn, turn_id)
    assert turn is not None
    assert turn["state"] == "terminal"
    assert turn["terminal_evidence_kind"] == "invalid_input_before_native_dispatch"
    assert ("queue.updated", {"session_id": "ses_fsm"}) in published


def test_final_dispatch_gate_preserves_valid_batch_members(
    managers,
    tmp_path: Path,
) -> None:
    from storage import media_service

    manager, _other, engine, _engine_b, starts = managers
    attachment = tmp_path / "expired-batch-member.txt"
    attachment.write_text("expires after claim", encoding="utf-8")
    valid_id = delivery_store.new_delivery_id()
    invalid_id = delivery_store.new_delivery_id()
    with engine.begin() as conn:
        token = media_service.register(
            conn,
            scope_id=None,
            session_id="ses_fsm",
            kind="file",
            source="user_upload",
            local_path=str(attachment),
            file_name=attachment.name,
            content_type="text/plain",
        )
        valid = delivery_store.insert_delivery(
            conn,
            delivery_id=valid_id,
            session_id="ses_fsm",
            priority="p3",
            state="queued",
            snapshot=delivery_store.message_snapshot(
                scope_id=None,
                session_id="ses_fsm",
                platform="avibe",
                author="user",
                source="user",
                text="surviving text",
            ),
            dispatch_text="surviving text",
        )
        invalid = delivery_store.insert_delivery(
            conn,
            delivery_id=invalid_id,
            session_id="ses_fsm",
            priority="p3",
            state="queued",
            snapshot=delivery_store.message_snapshot(
                scope_id=None,
                session_id="ses_fsm",
                platform="avibe",
                author="user",
                source="user",
                text="",
                content={"attachments": [{"token": token}]},
            ),
            dispatch_text="",
        )
        turn_id = delivery_store.new_turn_id()
        delivery_store.claim_start_batch(
            conn,
            turn_id=turn_id,
            session_id="ses_fsm",
            backend="codex",
            deliveries=[valid, invalid],
            dispatch_text="surviving text",
        )
        conn.execute(
            update(media_objects)
            .where(media_objects.c.token == token)
            .values(revoked_at="2026-08-01T00:00:01Z")
        )

    assert not asyncio.run(manager._start_persisted_turn(turn_id))

    assert _row(engine, invalid_id)["state"] == "retired"
    valid_after = _row(engine, valid_id)
    assert valid_after["state"] == "claimed"
    assert valid_after["turn_id"] != turn_id
    assert [text for _turn_id, text in starts] == ["surviving text"]


def test_empty_reserved_submission_is_retired_without_native_dispatch(managers) -> None:
    manager, _other, engine, _engine_b, starts = managers
    delivery_id = delivery_store.new_delivery_id()
    with engine.begin() as conn:
        delivery_store.insert_delivery(
            conn,
            delivery_id=delivery_id,
            session_id="ses_fsm",
            priority="p3",
            state="reserved",
            snapshot=delivery_store.message_snapshot(
                scope_id=None,
                session_id="ses_fsm",
                platform="avibe",
                author="user",
                source="user",
                text="   ",
                content={"attachments": []},
            ),
            dispatch_text="   ",
        )

    assert asyncio.run(manager.recover_durable_delivery_state()) == ["ses_fsm"]

    assert starts == []
    assert _row(engine, delivery_id)["state"] == "retired"


def test_terminal_run_retires_its_exact_prewrite_delivery(managers) -> None:
    manager, _other, engine, _engine_b, starts = managers
    delivery_id = delivery_store.new_delivery_id()
    now = "2026-08-01T00:00:00Z"
    with engine.begin() as conn:
        delivery_store.insert_delivery(
            conn,
            delivery_id=delivery_id,
            session_id="ses_fsm",
            priority="p1",
            state="reserved",
            snapshot=delivery_store.message_snapshot(
                scope_id=None,
                session_id="ses_fsm",
                platform="avibe",
                author="harness",
                source="harness",
                message_type="harness",
                text="scheduled input",
            ),
            dispatch_text="scheduled input",
        )
        conn.execute(
            agent_runs.insert().values(
                id="run_terminal_stamp_refused",
                run_type="task_run",
                status="failed",
                session_id="ses_fsm",
                delivery_id=delivery_id,
                cancel_requested=0,
                error="task result was not recorded",
                created_at=now,
                completed_at=now,
                updated_at=now,
                metadata_json="{}",
            )
        )

    result = asyncio.run(
        manager.reconcile_terminal_run_delivery(
            "run_terminal_stamp_refused",
            session_id="ses_fsm",
        )
    )

    assert result == {"changed": True, "state": "retired"}
    assert starts == []
    assert _row(engine, delivery_id)["state"] == "retired"


def test_outage_barrier_splits_automatic_fifo_but_not_explicit_promotion(managers) -> None:
    """HFR-496: a pre-existing runnable prefix must not absorb automation across a hold."""
    manager, _, engine, _, starts = managers
    with engine.begin() as conn:
        def queue(text, second):
            return delivery_store.enqueue_queued(
                conn, scope_id=None, session_id="ses_fsm", text=text, author="harness", source="harness",
                now=f"2026-10-01T00:00:0{second}Z",
            )

        earlier = queue("earlier", 1)
        held = queue("retained", 2)
        later = queue("later", 3)
        assert delivery_store.cas_delivery(
            conn, held["id"], expected_version=held["version"], expected_states=("queued",), values={},
            history_event={"kind": "turn_carry", "wait_for_input": True, "outage_route": ["codex", "model"]},
        )
        assert [r["id"] for r in delivery_store.claimable_fifo_prefix(conn, "ses_fsm")] == [earlier["id"]]
        assert delivery_store.retire_queued(conn, "ses_fsm", earlier["id"])
        assert delivery_store.claimable_fifo_head(conn, "ses_fsm") is None
    result = asyncio.run(manager.send_now("ses_fsm", expected_delivery_id=later["id"]))
    assert result["ok"] and [text for _, text in starts] == ["later"]
    assert _row(engine, held["id"])["state"] == "queued"


def test_unresolved_p1_fence_blocks_later_but_not_older_fifo(managers) -> None:
    """MESSAGE-DELIVERY-101: fallback-capable unknown preserves submission order."""

    manager, other, engine, _engine_b, starts = managers
    t1, _ = asyncio.run(_activate(manager))
    asyncio.run(
        manager.deliver(
            DeliveryRequest(session_id="ses_fsm", priority="p3", content="older"),
            context=_context(),
        )
    )
    manager._steer = AsyncMock(return_value=steer_result(SteerOutcome.UNKNOWN))
    unknown = asyncio.run(
        manager.deliver(
            DeliveryRequest(session_id="ses_fsm", priority="p1", content="unknown"),
            context=_context(),
        )
    )
    asyncio.run(
        manager.deliver(
            DeliveryRequest(session_id="ses_fsm", priority="p3", content="later"),
            context=_context(),
        )
    )
    assert asyncio.run(other.terminalize_turn(t1))
    assert asyncio.run(other.drain_delivery_queue("ses_fsm")) is False
    older_turn = _row(engine, next(row["id"] for row in _rows(engine) if row["dispatch_text"] == "older"))[
        "turn_id"
    ]
    assert older_turn
    older_context = _context()
    older_context.platform_specific["turn_token"] = str(older_turn)
    older_context.platform_specific["agent_runtime_turn_token"] = f"runtime-{older_turn}"
    other._active_identity = lambda _backend, _session_id, logical_id: (
        logical_id,
        f"native-{logical_id}",
    )
    other.on_native_start(
        older_context,
        backend="codex",
        runtime_key=f"runtime-key-{older_turn}",
        runtime_turn_id=f"runtime-{older_turn}",
    )
    assert asyncio.run(other.terminalize_turn(str(older_turn)))
    assert asyncio.run(other.drain_delivery_queue("ses_fsm")) is False

    assert _row(engine, str(unknown.delivery_id))["state"] == "reconciling_steer"
    assert [text for _, text in starts].count("older") == 1
    assert [text for _, text in starts].count("later") == 0


def test_terminal_harness_fences_release_carry_then_late_task_without_replay(managers) -> None:
    """MESSAGE-DELIVERY-101: two lost Watch receipts must not outlive restart forever."""
    first, restarted, engine, _, starts = managers
    first._steer = AsyncMock(return_value=steer_result(SteerOutcome.UNKNOWN))
    restarted._reconcile_steer_attempt = AsyncMock(return_value=steer_result(SteerOutcome.UNKNOWN))
    ids = []
    for n in (1, 3):
        turn, _ = asyncio.run(_activate(first, priority="p1"))
        item = asyncio.run(first.deliver(DeliveryRequest(
            session_id="ses_fsm", priority="p1", content=f"watch {n}", source="harness", author="harness",
        ), context=_context()))
        ids.append(item.delivery_id)
        with engine.begin() as conn:
            at = f"2020-01-0{n}T01:00:00Z"
            conn.execute(update(message_deliveries).where(message_deliveries.c.id == item.delivery_id).values(
                submitted_at=at, current_attempt_opened_at=at,
            ))
            conn.execute(agent_runs.insert().values(
                id=f"watch{n}", run_type="watch", status="running", session_id="ses_fsm",
                delivery_id=item.delivery_id, created_at=at, updated_at=at, metadata_json="{}",
            ))
        assert asyncio.run(first.terminalize_turn(turn))
    _insert_queued_delivery_with_run(engine, delivery_id="assignment~carry", text="assignment",
                                     now="2020-01-02T01:00:00Z", run_id="assignment", trigger="agent_run")
    _insert_queued_delivery_with_run(engine, delivery_id="task", text="check status",
                                     now="2020-01-04T00:30:00Z", run_id="scheduled", run_status="running", trigger="scheduled")
    with engine.begin() as conn:
        conn.execute(update(message_deliveries).where(message_deliveries.c.id == "assignment~carry").values(
            delivery_history_json=json.dumps({"events": [{"kind": "turn_carry", "reason": "failed"}]}),
        ))
        conn.execute(update(agent_runs).where(agent_runs.c.id == "scheduled").values(
            run_type="scheduled", source_kind="scheduler", metadata_json=json.dumps({"task_schedule_consumed": {
                "run_at": "2020-01-04T08:30:00+08:00", "timezone": "Asia/Shanghai", "updated_at": "2020-01-01T00:00:00Z",
                "retired_at": "2020-01-04T00:30:00Z", "job_id": "job",
            }}),
        ))
    # A fresh terminal is still fenced. Only the later scan sees elapsed grace.
    obs = restarted.scan_runtime_delivery_recovery(limit=10, occupied=frozenset())[0][0]
    assert not asyncio.run(restarted.recover_runtime_delivery_observation(obs))
    with engine.begin() as conn:
        conn.execute(update(session_turns).values(terminal_at="2020-01-03T01:00:10Z"))
    hints = []
    capture = restarted._run

    async def record_header(session_id, context, text, **kwargs):
        hints.extend(late for _, _, late in context.platform_specific["harness_members"])
        await capture(session_id, context, text, **kwargs)

    restarted._run = record_header
    starts.clear()
    asyncio.run(restarted.recover_durable_delivery_state("ses_fsm", service_restart=True))
    assert [_row(engine, item)["state"] for item in ids] == ["retired", "retired"]
    assert not asyncio.run(restarted.recover_runtime_delivery_observation(obs))
    with engine.connect() as conn:
        rows = conn.execute(select(agent_runs).where(agent_runs.c.run_type == "watch")).mappings().all()
        assert len(rows) == 2
        for row in rows:
            assert row["status"] == "failed"
            assert json.loads(row["metadata_json"])["owed_failure_notice"]["state"] == "pending"
    assert len(starts) == 1 and "assignment" in starts[0][1] and "check status" not in starts[0][1]
    carry_id = starts[0][0]
    ctx = _context()
    ctx.platform_specific.update(turn_token=carry_id, agent_runtime_turn_token=f"runtime-{carry_id}")
    restarted._active_identity = lambda _b, _s, logical: (logical, f"native-{logical}")
    restarted.on_native_start(ctx, backend="codex", runtime_key="carry-key", runtime_turn_id=f"runtime-{carry_id}")
    assert asyncio.run(restarted.terminalize_turn(carry_id))
    assert len(starts) == 2 and "check status" in starts[1][1]
    assert any(hint.startswith("due 01-04 ") and hint.endswith(" late") for hint in hints)
    assert all("watch" not in text for _, text in starts)


def test_unconfirmed_typed_steer_releases_scheduled_input_and_survives_restart(managers, tmp_path, monkeypatch):
    """MESSAGE-DELIVERY-101: release FIFO without replaying or losing the person's input."""
    from storage import media_service

    first, restarted, engine, fresh_engine, starts = managers
    turn, _ = asyncio.run(_activate(first))
    file = tmp_path / "notes.txt"
    file.write_text("keep me", encoding="utf-8")
    with engine.begin() as conn:
        token = media_service.register(conn, scope_id=None, session_id="ses_fsm", kind="file", source="user_upload",
                                       local_path=str(file), file_name=file.name, content_type="text/plain")
    attachments = [{"token": token, "name": file.name}]
    first._steer = AsyncMock(return_value=steer_result(SteerOutcome.UNKNOWN))
    first._reconcile_steer_attempt = AsyncMock(return_value=steer_result(SteerOutcome.UNKNOWN))
    typed = asyncio.run(first.deliver(DeliveryRequest(
        session_id="ses_fsm", priority="p1", content="read these notes", content_json={"attachments": attachments},
        metadata={"client_message_id": "notes-id"},
    ), context=_context()))
    original = _row(engine, typed.delivery_id)
    _insert_queued_delivery_with_run(engine, delivery_id="task", text="scheduled check", now="2100-01-01T12:00:00Z",
                                     run_id="task", run_status="running", trigger="scheduled")
    with engine.begin() as conn:
        conn.execute(update(agent_runs).where(agent_runs.c.id == "task").values(run_type="scheduled", source_kind="scheduler"))
    assert asyncio.run(first.terminalize_turn(turn))
    obs = first.scan_runtime_delivery_recovery(limit=1, occupied=frozenset())[0][0]
    assert not asyncio.run(first.recover_runtime_delivery_observation(obs))
    assert _row(engine, typed.delivery_id)["state"] == "reconciling_steer"
    assert _row(engine, "task")["state"] == "queued"
    with engine.begin() as conn:
        conn.execute(update(session_turns).where(session_turns.c.id == turn).values(terminal_at="2020-01-01T00:00:00Z"))
    published = []
    monkeypatch.setattr("storage.background._publish_queue_updated", published.append)
    assert asyncio.run(first.recover_runtime_delivery_observation(obs))
    assert first._reconcile_steer_attempt.await_args.args[1].attempt_id == original["current_attempt_id"]
    assert "ses_fsm" in published
    assert [text for _, text in starts] == ["primary", "scheduled check"]
    first._steer.assert_awaited_once()
    with fresh_engine.connect() as conn:
        assert delivery_store.list_queued(conn, "ses_fsm") == []
        row, = delivery_store.list_queued(conn, "ses_fsm", include_steering=True)
        assert row["id"] == typed.delivery_id and row["state"] == "retired" and row["unconfirmed"] is True
        assert row["text"] == "read these notes" and row["content"]["attachments"] == attachments
        assert row["metadata"]["client_message_id"] == "notes-id" and row["created_at"] == original["submitted_at"]
    assert restarted.turn_state("ses_fsm")["pending_input_count"] == 0


def test_mixed_unknown_steer_retires_together_only_with_harness_owner(managers):
    first, other, engine, _, starts = managers
    turn, _ = asyncio.run(_activate(first))
    other._reconcile_steer_attempt = AsyncMock(return_value=steer_result(SteerOutcome.UNKNOWN))
    at = "2020-01-01T00:00:00Z"
    _insert_queued_delivery_with_run(engine, delivery_id="typed-2", text="also keep", now=at)
    _insert_queued_delivery_with_run(engine, delivery_id="typed", text="keep me", now=at)
    _insert_queued_delivery_with_run(engine, delivery_id="watch", text="watch event", now=at, trigger="watch")
    with engine.begin() as conn:
        delivery_store.open_steer_attempt_batch(
            conn, deliveries=delivery_store.claimable_fifo_prefix(conn, "ses_fsm"), turn_id=turn,
            attempt_id="shared", expected_native_turn_id=f"native-{turn}",
        )
        assert len(delivery_store.mark_attempt_receipt_batch(
            conn, leader_delivery_id="typed", outcome="unknown", receipt={},
        )) == 3
    assert asyncio.run(first.terminalize_turn(turn))
    with engine.begin() as conn:
        conn.execute(update(session_turns).values(terminal_at=at))
    obs = other.scan_runtime_delivery_recovery(limit=1, occupied=frozenset())[0][0]
    assert not asyncio.run(other.recover_runtime_delivery_observation(obs))
    batch = ("typed", "typed-2", "watch")
    assert all(_row(engine, key)["state"] == "reconciling_steer" for key in batch)
    with engine.begin() as conn:
        conn.execute(agent_runs.insert().values(id="run", run_type="watch", status="running", session_id="ses_fsm",
                                                delivery_id="watch", created_at=at, updated_at=at, metadata_json="{}"))
    assert asyncio.run(other.recover_runtime_delivery_observation(obs))
    assert all(_row(engine, key)["state"] == "retired" for key in batch)
    _insert_queued_delivery_with_run(engine, delivery_id="live", text="next", now="2020-01-02T00:00:00Z")
    with engine.connect() as conn:
        rows = delivery_store.list_queued(conn, "ses_fsm", include_steering=True)
        assert [r["id"] for r in rows] == ["live", "typed", "typed-2"]
        run = conn.execute(select(agent_runs)).mappings().one()
        assert run["status"] == "failed"
        assert json.loads(run["metadata_json"])["owed_failure_notice"]["state"] == "pending"
    assert len(starts) == 1


@pytest.mark.parametrize("restart", [False, True])
@pytest.mark.parametrize("typed_first", [True, False])
def test_harness_steer_recovery_behind_typed_fence(managers, restart, typed_first):
    """One observation must recover both terminal attempts, in either FIFO order."""
    first, other, engine, _, starts = managers
    first._steer = AsyncMock(return_value=steer_result(SteerOutcome.UNKNOWN))
    other._reconcile_steer_attempt = AsyncMock(return_value=steer_result(
        SteerOutcome.UNKNOWN, reason="reconciliation_target_unavailable",
    ))
    turn, _ = asyncio.run(_activate(first))
    typed = asyncio.run(first.deliver(DeliveryRequest(
        session_id="ses_fsm", priority="p1", content="typed",
    ), context=_context()))
    assert asyncio.run(first.terminalize_turn(turn))
    turn, _ = asyncio.run(_activate(first, priority="p1"))
    watch = asyncio.run(first.deliver(DeliveryRequest(
        session_id="ses_fsm", priority="p1", content="event", source="harness", author="harness",
    ), context=_context()))
    assert asyncio.run(first.terminalize_turn(turn))
    with engine.begin() as conn:
        at = "2020-01-01T01:00:00Z"
        head = typed if typed_first else watch
        conn.execute(update(message_deliveries).where(message_deliveries.c.id == head.delivery_id).values(submitted_at=at))
        conn.execute(update(session_turns).where(session_turns.c.id != turn).values(terminal_at=at))
        conn.execute(agent_runs.insert().values(
            id="watch", run_type="watch", status="running", session_id="ses_fsm",
            delivery_id=watch.delivery_id, created_at=at, updated_at=at, metadata_json="{}",
        ))
        if restart:
            # Crash after opening the write but before persisting the receipt.
            conn.execute(update(session_turns).where(session_turns.c.id == turn).values(backend="antigravity"))
            conn.execute(update(message_deliveries).where(message_deliveries.c.id == watch.delivery_id).values(
                state="steering", current_receipt_outcome=None, current_receipt_json="{}",
            ))
        else:
            conn.execute(update(session_turns).values(terminal_at=at))
    if restart:
        asyncio.run(other.recover_durable_delivery_state("ses_fsm", service_restart=True))
    else:
        obs = other.scan_runtime_delivery_recovery(limit=1, occupied=frozenset())[0][0]
        asyncio.run(other.recover_runtime_delivery_observation(obs))
    assert _row(engine, typed.delivery_id)["state"] == "retired"
    assert _row(engine, watch.delivery_id)["state"] == "retired"
    assert len(starts) == 2


def test_idle_task_deadline_with_unresolved_typed_fence(managers) -> None:
    """An unclaimed Task cannot hide behind durable ownership, or start after the notice."""
    from storage.background import SQLiteBackgroundTaskStore

    first, _, engine, _, starts = managers
    turn, _ = asyncio.run(_activate(first))
    first._steer = AsyncMock(return_value=steer_result(SteerOutcome.UNKNOWN))
    typed = asyncio.run(first.deliver(DeliveryRequest(
        session_id="ses_fsm", priority="p1", content="typed",
    ), context=_context()))
    _insert_queued_delivery_with_run(engine, delivery_id="later", text="queued task", now="2100-01-01T12:00:00Z",
                                     run_id="task", run_status="running", trigger="scheduled")
    with engine.begin() as conn:
        conn.execute(update(agent_runs).where(agent_runs.c.id == "task").values(
            run_type="scheduled", source_kind="scheduler",
        ))
    store = SQLiteBackgroundTaskStore(Path(engine.url.database))

    def sweep(at="12:06"):
        store.sweep_stale_runs(owned_run_ids={"task"}, error_texts={}, now=f"2100-01-01T{at}:00Z")

    sweep()
    assert _row(engine, "later")["state"] == "queued"
    assert asyncio.run(first.terminalize_turn(turn))
    # A newer replacement can finish before its predecessor. Creation order
    # cannot prove how long the Session has been idle.
    with engine.begin() as conn:
        delivery_store.insert_turn(conn, turn_id="successor", session_id="ses_fsm", initial_delivery_id="later",
                                   state="waiting", backend="codex")
        conn.execute(update(session_turns).where(session_turns.c.id == turn).values(terminal_at="2100-01-01T12:06:00Z"))
    sweep()
    assert _row(engine, "later")["state"] == "queued"
    with engine.begin() as conn:
        delivery_store.terminalize_turn(conn, "successor", outcome="not_written", settled_by="test", evidence_kind="test")
    sweep()
    assert _row(engine, "later")["state"] == "queued"
    sweep("12:11")
    sweep("12:11")
    assert _row(engine, "later")["state"] == "retired"
    # No receipt scan ran during the idle sweep. Its eventual recovery may
    # release the fence, but must never start the already-expired Task.
    with engine.begin() as conn:
        conn.execute(update(session_turns).where(session_turns.c.id == turn).values(terminal_at="2020-01-01T00:00:00Z"))
    first._reconcile_steer_attempt = AsyncMock(return_value=steer_result(SteerOutcome.UNKNOWN))
    asyncio.run(first.recover_durable_delivery_state("ses_fsm", service_restart=True))
    assert _row(engine, typed.delivery_id)["state"] == "retired"
    with engine.connect() as conn:
        row = conn.execute(select(agent_runs).where(agent_runs.c.id == "task")).mappings().one()
        assert row["status"] == "failed"
        assert json.loads(row["metadata_json"])["owed_failure_notice"]["state"] == "pending"
    assert not asyncio.run(first.drain_delivery_queue("ses_fsm"))
    assert len(starts) == 1


def test_stop_terminalization_resumes_oldest_queued_segment(managers) -> None:
    """MESSAGE-DELIVERY-102: an idle Session cannot retain claimable backlog."""

    manager, other, engine, _engine_b, starts = managers

    async def run() -> None:
        turn_id, context = await _activate(manager)
        await manager.deliver(
            DeliveryRequest(session_id="ses_fsm", priority="p3", content="queued-after-stop"),
            context=_context(),
        )
        holder = asyncio.create_task(asyncio.Event().wait())
        manager.in_flight["ses_fsm"] = Turn(
            task=holder,
            context=context,
            logical_turn_id=turn_id,
        )
        stopped = await manager.deliver(
            DeliveryRequest(session_id="ses_fsm", priority="p0", content=None),
            context=context,
        )
        assert stopped.state == "waiting_terminal"
        assert await other.terminalize_turn(turn_id)
        holder.cancel()
        await asyncio.gather(holder, return_exceptions=True)

    asyncio.run(run())
    rows = _rows(engine)
    queued = next(row for row in rows if row["dispatch_text"] == "queued-after-stop")
    assert queued["state"] == "claimed"
    assert [text for _, text in starts].count("queued-after-stop") == 1


@pytest.mark.parametrize(
    "settled_by",
    [SETTLED_BY_RESTARTED, SETTLED_BY_STOPPED],
)
def test_canceled_shutdown_runner_preserves_deferred_queue(
    managers,
    settled_by: str,
) -> None:
    manager, _other, engine, _engine_b, _starts = managers
    turn_id, _context_value = asyncio.run(_activate(manager))
    queued = asyncio.run(
        manager.deliver(
            DeliveryRequest(
                session_id="ses_fsm",
                priority="p3",
                content="resume after service restart",
            ),
            context=_context(),
        )
    )
    terminal = manager._terminalize_durable_turn(
        turn_id,
        "canceled" if settled_by == SETTLED_BY_STOPPED else "failed",
        settled_by=settled_by,
        evidence_kind=(
            "service_shutdown_after_user_stop"
            if settled_by == SETTLED_BY_STOPPED
            else "service_shutdown"
        ),
        resume_successors=False,
    )
    assert terminal["changed"] is True

    released = manager._reconcile_durable_runner_release(
        turn_id,
        cancelled=True,
        failed=False,
        prewrite_refused=False,
        definitive_prewrite_exit=False,
        settled_by=settled_by,
        terminal_is_error=True,
        cancel_defers_queue_resume=True,
    )

    assert released["defer_queue_resume"] is True
    assert _row(engine, str(queued.delivery_id))["state"] == "queued"


@pytest.mark.parametrize(
    ("settled_by", "expected_outcome"),
    [
        (SETTLED_BY_BACKEND_REFRESH, "canceled"),
        (SETTLED_BY_RESTARTED, "failed"),
        (SETTLED_BY_NO_TERMINAL_RESULT, "failed"),
    ],
)
def test_cancelled_runner_release_writes_the_settlement_outcome(
    managers,
    settled_by: str,
    expected_outcome: str,
) -> None:
    """The cancellation branch reads the shared Turn-outcome map.

    ``release_for_backend_refresh`` cancels this runner AND terminalizes the
    durable Turns it can reach directly as ``canceled``. When the branch
    hardcoded ``stopped`` as the only non-failure, one rolling refresh landed two
    different outcomes depending on which writer won. ``restarted`` stays
    ``failed`` -- a service shutdown is not a cancellation -- as does the
    pessimistic default a releaser writes when it can name nothing.
    """

    manager, _other, engine, _engine_b, _starts = managers
    turn_id, _context_value = asyncio.run(_activate(manager))

    released = manager._reconcile_durable_runner_release(
        turn_id,
        cancelled=True,
        failed=False,
        prewrite_refused=False,
        definitive_prewrite_exit=False,
        settled_by=settled_by,
        terminal_is_error=True,
        cancel_defers_queue_resume=True,
    )

    assert released["changed"] is True
    with engine.connect() as conn:
        turn = delivery_store.get_turn(conn, turn_id)
    assert turn is not None
    assert turn["terminal_outcome"] == expected_outcome
    # Only a user stop releases the queue here; a refresh still defers it to the
    # post-refresh generation, so the outcome word must not move that lever.
    assert released["defer_queue_resume"] is True


def test_ambiguous_start_failure_defers_runner_queue_resume(managers) -> None:
    manager, _other, engine, _engine_b, starts = managers
    admitted = asyncio.run(
        manager.deliver(
            DeliveryRequest(
                session_id="ses_fsm",
                priority="p3",
                content="start exactly once",
            ),
            context=_context(),
        )
    )
    assert admitted.turn_id

    released = manager._reconcile_durable_runner_release(
        admitted.turn_id,
        cancelled=False,
        failed=True,
        prewrite_refused=False,
        definitive_prewrite_exit=False,
        settled_by=None,
        terminal_is_error=True,
    )

    with engine.connect() as conn:
        turn = delivery_store.get_turn(conn, admitted.turn_id)
    assert released["defer_queue_resume"] is True
    assert turn is not None
    assert turn["state"] == "starting"
    assert turn["start_receipt_outcome"] == "unknown"
    assert [text for _turn_id, text in starts] == ["start exactly once"]


def test_open_backlog_starts_oldest_before_new_idle_p3(managers) -> None:
    """An open compatible FIFO segment is claimed as one native Turn."""

    manager, _other, engine, _engine_b, starts = managers
    started_contexts: list[dict[str, object]] = []

    async def capture_start(_session_id, context, text, **kwargs):
        starts.append((str(kwargs.get("logical_turn_id") or ""), text))
        started_contexts.append(dict(context.platform_specific or {}))
        _complete_capture_admission(context)

    manager._run = capture_start
    with engine.begin() as conn:
        older = delivery_store.enqueue_queued(
            conn,
            scope_id=None,
            session_id="ses_fsm",
            text="older-drain-head",
            now="2026-07-31T23:59:00+00:00",
        )

    new_context = _context()
    new_context.platform_specific["new_submission_only"] = True
    admitted = asyncio.run(
        manager.deliver(
            DeliveryRequest(
                session_id="ses_fsm",
                priority="p3",
                content="new-after-drain",
            ),
            context=new_context,
        )
    )

    assert admitted.state == "claimed"
    assert [text for _, text in starts] == ["older-drain-head\nnew-after-drain"]
    assert "new_submission_only" not in started_contexts[0]
    older_after = _row(engine, older["id"])
    new_after = _row(engine, str(admitted.delivery_id))
    assert older_after["state"] == "claimed"
    assert new_after["state"] == "claimed"
    assert new_after["turn_id"] == older_after["turn_id"]


def test_accepted_steer_after_target_terminal_attaches_exact_terminal_turn(managers) -> None:
    manager, terminal_manager, engine, _engine_b, _starts = managers

    async def run():
        turn_id, _ = await _activate(manager)
        entered = asyncio.Event()
        release = asyncio.Event()

        async def accepted(_backend, _request):
            entered.set()
            await release.wait()
            return steer_result(SteerOutcome.ACCEPTED)

        manager._steer = accepted
        pending = asyncio.create_task(
            manager.deliver(
                DeliveryRequest(session_id="ses_fsm", priority="p1", content="late receipt"),
                context=_context(),
            )
        )
        await entered.wait()
        assert await terminal_manager.terminalize_turn(turn_id)
        release.set()
        return turn_id, await pending

    turn_id, result = asyncio.run(run())
    row = _row(engine, str(result.delivery_id))
    assert result.state == "accepted"
    assert row["turn_id"] == turn_id
    with engine.connect() as conn:
        turn = delivery_store.get_turn(conn, turn_id)
        message = conn.execute(select(messages).where(messages.c.id == row["id"])).mappings().one()
    assert turn["state"] == "terminal"
    assert message["content_text"] == "late receipt"


@pytest.mark.usefixtures("the_old_way")
@pytest.mark.parametrize("activity_blocks_settlement", [False, True])
@pytest.mark.parametrize("terminal_contended", [False, True, "expired", "expired_unknown"])
def test_late_accepted_agent_run_settles_from_terminal_turn_snapshot(
    managers,
    monkeypatch,
    activity_blocks_settlement: bool,
    terminal_contended: bool | str,
) -> None:
    from core.scheduled_tasks import ScheduledTaskService, TaskExecutionStore
    from storage.background import SQLiteBackgroundTaskStore

    manager, _terminal_manager, engine, _engine_b, _starts = managers
    db_path = Path(str(engine.url.database))
    run_store = SQLiteBackgroundTaskStore(db_path)
    request_store = TaskExecutionStore(root=db_path.parent / "unused-file-store")
    request_store._sqlite = run_store
    scheduled = ScheduledTaskService.__new__(ScheduledTaskService)
    scheduled.controller = manager.controller
    scheduled.request_store = request_store
    scheduled._drain_dirty = False
    manager.controller.scheduled_task_service = scheduled
    manager.controller.agent_service.activities = SimpleNamespace(
        has_blocking_run_activity=lambda _run_id: activity_blocks_settlement,
    )

    async def run() -> tuple[str, str, str]:
        expires = isinstance(terminal_contended, str)
        if expires:
            monkeypatch.setattr(manager, "TERMINAL_WRITE_RETRY_SECONDS", 0)
        turn_id, active_context = await _activate(manager)
        run_id = "run-late-terminal-steer"
        now = "2026-08-01T00:00:00Z"
        with engine.begin() as conn:
            conn.execute(
                agent_runs.insert().values(
                    id=run_id,
                    definition_id=None,
                    run_type="agent_run",
                        status="running",
                    cancel_requested=0,
                    session_id="ses_fsm",
                    callback_session_id="ses_callback",
                    callback_status="pending",
                    created_at=now,
                    updated_at=now,
                        metadata_json="{}",
                )
            )
        queued = await manager.deliver(
            DeliveryRequest(
                session_id="ses_fsm",
                priority="p3",
                content="queued Agent Run prompt",
                source="harness",
                author="harness",
                message_type="harness",
                native_message_id=f"agent_run:{run_id}",
                metadata={
                    "scheduled_provenance": {
                        "task_execution_id": run_id,
                        "platform_specific": {
                            "task_trigger_kind": "agent_run",
                            "task_execution_id": run_id,
                        },
                    }
                },
            ),
            context=_context(),
        )
        assert queued.state == "queued"
        with engine.begin() as conn:
            conn.execute(
                update(agent_runs)
                .where(agent_runs.c.id == run_id)
                .values(delivery_id=queued.delivery_id)
            )
        entered = asyncio.Event()
        release = asyncio.Event()

        async def accepted(_backend, _request):
            entered.set()
            await release.wait()
            return steer_result(SteerOutcome.ACCEPTED)

        manager._steer = accepted
        promoted = asyncio.create_task(
            manager.deliver(
                DeliveryRequest(session_id="ses_fsm", priority="p1", content=None),
                context=_context(),
            )
        )
        await entered.wait()
        manager.on_terminal_result(
            active_context,
            is_error=False,
            terminal_evidence={
                "result_text": "immutable terminal body",
                "settles_run": True,
            },
        )
        receipt_arrived = asyncio.Event()
        original_finish = manager._finish_steer

        async def finish(*args, **kwargs):
            receipt_arrived.set()
            return await original_finish(*args, **kwargs)

        monkeypatch.setattr(manager, "_finish_steer", finish)
        with _engine_b.connect() as blocker:
            if terminal_contended:
                blocker.exec_driver_sql("BEGIN IMMEDIATE")
            manager.on_terminal_delivery_complete(active_context)
            release.set()
            if terminal_contended:
                await asyncio.wait_for(receipt_arrived.wait(), 5)
                with engine.connect() as conn:
                    assert delivery_store.get_turn(conn, turn_id)["state"] == "active"
                if expires:
                    deferred = await asyncio.wait_for(promoted, 5)
                    assert deferred.state == "reconciling_steer"
                    assert deferred.reason == "terminal_commit_pending"
                else:
                    assert not promoted.done()
                blocker.rollback()
            if expires:
                if terminal_contended == "expired_unknown":
                    # Recovery can have saved UNKNOWN before the authoritative
                    # acceptance lands. Definitive proof must upgrade that fence.
                    with engine.begin() as conn:
                        assert delivery_store.mark_attempt_receipt_batch(
                            conn, leader_delivery_id=str(queued.delivery_id), outcome="unknown",
                            receipt={"reason": "backend_has_no_durable_reconciliation"},
                        )
                await manager._join_session_terminal("ses_fsm")
                with engine.connect() as conn:
                    fenced = delivery_store.get_delivery(conn, str(queued.delivery_id))
                assert fenced["current_receipt_outcome"] == "accepted"
                assert fenced["state"] == "reconciling_steer"
                # A fresh manager needs neither the in-memory latch nor the
                # backend's receipt cache to materialize and settle this Run.
                _terminal_manager.controller.scheduled_task_service = scheduled
                _terminal_manager._reconcile_steer_attempt = AsyncMock(
                    side_effect=AssertionError("accepted proof must not ask the backend"),
                )
                observations, _ = _terminal_manager.scan_runtime_delivery_recovery(limit=10, occupied=frozenset())
                observation = next(item for item in observations if item.delivery_id == str(queued.delivery_id))
                assert await _terminal_manager.recover_runtime_delivery_observation(observation)
                _terminal_manager._reconcile_steer_attempt.assert_not_awaited()
            else:
                accepted_delivery = await promoted
                assert accepted_delivery.state == "accepted"
        return turn_id, run_id, str(queued.delivery_id)

    try:
        turn_id, run_id, delivery_id = asyncio.run(run())
        with engine.connect() as conn:
            run_row = conn.execute(
                select(agent_runs).where(agent_runs.c.id == run_id)
            ).mappings().one()
            delivery = conn.execute(
                select(message_deliveries).where(
                    message_deliveries.c.id == delivery_id
                )
            ).mappings().one()
        assert delivery["turn_id"] == turn_id
        if activity_blocks_settlement:
            assert run_row["status"] == "running"
            payload = json.loads(run_row["result_payload_json"])
            assert payload["deferred_terminal_status"] == "succeeded"
            assert payload["deferred_terminal_result_text"] == "immutable terminal body"
            manager.controller.agent_service.activities.has_blocking_run_activity = (
                lambda _run_id: False
            )
            scheduled._recover_activity_lifecycle()
            assert request_store.get_run(run_id)["status"] == "succeeded"
        else:
            assert run_row["status"] == "succeeded"
            assert run_row["result_text"] == "immutable terminal body"
        assert run_row["callback_status"] == "pending"
        assert scheduled._drain_dirty is True
    finally:
        run_store.close()


@pytest.mark.usefixtures("the_old_way")
def test_restart_settles_agent_run_after_late_acceptance_commit(managers) -> None:
    from core.scheduled_tasks import ScheduledTaskService, TaskExecutionStore
    from storage.background import SQLiteBackgroundTaskStore

    manager, restarted, engine, _engine_b, _starts = managers

    async def settle_turn() -> str:
        turn_id, active_context = await _activate(manager)
        manager.on_terminal_result(
            active_context,
            is_error=False,
            terminal_evidence={
                "result_text": "recovered immutable terminal body",
                "settles_run": True,
            },
        )
        manager.on_terminal_delivery_complete(active_context)
        return turn_id

    turn_id = asyncio.run(settle_turn())
    run_id = "run-recovered-late-terminal-steer"
    delivery_id = delivery_store.new_delivery_id()
    attempt_id = delivery_store.new_attempt_id()
    now = "2026-08-01T00:00:00Z"
    with engine.begin() as conn:
        conn.execute(
            agent_runs.insert().values(
                id=run_id,
                definition_id=None,
                run_type="agent_run",
                status="running",
                cancel_requested=0,
                session_id="ses_fsm",
                callback_session_id="ses_callback",
                callback_status="pending",
                created_at=now,
                started_at=now,
                updated_at=now,
                metadata_json="{}",
            )
        )
        delivery_store.insert_delivery(
            conn,
            delivery_id=delivery_id,
            session_id="ses_fsm",
            priority="p1",
            state="reserved",
            snapshot=delivery_store.message_snapshot(
                scope_id=None,
                session_id="ses_fsm",
                platform="avibe",
                author="harness",
                source="harness",
                message_type="harness",
                text="accepted before settlement crashed",
                native_message_id=f"agent_run:{run_id}",
                metadata={
                    "scheduled_provenance": {
                        "task_execution_id": run_id,
                        "platform_specific": {
                            "task_trigger_kind": "agent_run",
                            "task_execution_id": run_id,
                        },
                    }
                },
            ),
            dispatch_text="accepted before settlement crashed",
        )
        conn.execute(
            update(agent_runs)
            .where(agent_runs.c.id == run_id)
            .values(delivery_id=delivery_id)
        )
        delivery = delivery_store.get_delivery(conn, delivery_id)
        assert delivery is not None
        steering = delivery_store.open_steer_attempt(
            conn,
            delivery_id,
            expected_version=int(delivery["version"]),
            turn_id=turn_id,
            attempt_id=attempt_id,
            expected_native_turn_id=f"native-{turn_id}",
        )
        assert steering is not None
        assert delivery_store.materialize_acceptance(
            conn,
            delivery_id=delivery_id,
            expected_attempt_id=attempt_id,
            turn_id=turn_id,
            evidence={"kind": "steer_receipt", "receipt": {"outcome": "accepted"}},
        ) is not None

    db_path = Path(str(engine.url.database))
    run_store = SQLiteBackgroundTaskStore(db_path)
    request_store = TaskExecutionStore(root=db_path.parent / "unused-recovery-store")
    request_store._sqlite = run_store
    scheduled = ScheduledTaskService.__new__(ScheduledTaskService)
    scheduled.request_store = request_store
    scheduled._drain_dirty = False
    restarted.controller.scheduled_task_service = scheduled
    try:
        asyncio.run(restarted.recover_durable_delivery_state())
        with engine.connect() as conn:
            run_row = conn.execute(
                select(agent_runs).where(agent_runs.c.id == run_id)
            ).mappings().one()
        assert run_row["status"] == "succeeded"
        assert run_row["result_text"] == "recovered immutable terminal body"
        assert run_row["callback_status"] == "pending"
        assert scheduled._drain_dirty is True
    finally:
        run_store.close()


def test_terminal_turn_without_positive_result_evidence_keeps_late_run_unsettled(
    managers,
) -> None:
    from core.scheduled_tasks import ScheduledTaskService, TaskExecutionStore
    from storage.background import SQLiteBackgroundTaskStore

    manager, _restarted, engine, _engine_b, _starts = managers
    run_id = "run-missing-terminal-result-evidence"
    now = "2026-08-01T00:00:00Z"
    with engine.begin() as conn:
        conn.execute(
            agent_runs.insert().values(
                id=run_id,
                definition_id=None,
                run_type="agent_run",
                status="running",
                cancel_requested=0,
                session_id="ses_fsm",
                callback_session_id="ses_callback",
                callback_status="pending",
                created_at=now,
                started_at=now,
                updated_at=now,
                metadata_json="{}",
            )
        )

    db_path = Path(str(engine.url.database))
    run_store = SQLiteBackgroundTaskStore(db_path)
    request_store = TaskExecutionStore(root=db_path.parent / "unused-no-evidence-store")
    request_store._sqlite = run_store
    scheduled = ScheduledTaskService.__new__(ScheduledTaskService)
    scheduled.controller = manager.controller
    scheduled.request_store = request_store
    scheduled._drain_dirty = False
    try:
        scheduled.settle_agent_runs_from_terminal_turn(
            [run_id],
            turn_id="turn-without-result-evidence",
            outcome="completed",
            settled_by="terminal_result",
            evidence_kind="agent_initiated_terminal",
            evidence={},
        )
        stored = request_store.get_run(run_id)
        assert stored is not None
        assert stored["status"] == "running"
        assert stored["result_text"] in {None, ""}
        assert scheduled._drain_dirty is False
    finally:
        run_store.close()


def test_owned_run_sweep_retries_terminal_turn_settlement_before_orphaning(
    managers,
) -> None:
    manager, _restarted, engine, _engine_b, _starts = managers
    turn_id, _context_value = asyncio.run(_activate(manager))
    run_id = "run-terminal-settlement-retry"
    now = "2026-08-01T00:00:00Z"
    with engine.begin() as conn:
        initial = delivery_store.initial_deliveries_for_turn(conn, turn_id)[0]
        conn.execute(
            agent_runs.insert().values(
                id=run_id,
                definition_id=None,
                run_type="agent_run",
                status="running",
                cancel_requested=0,
                session_id="ses_fsm",
                callback_session_id="ses_callback",
                callback_status="pending",
                delivery_id=initial["id"],
                created_at=now,
                started_at=now,
                updated_at=now,
                metadata_json="{}",
            )
        )

    terminal = manager._terminalize_durable_turn(
        turn_id,
        "completed",
        settled_by="terminal_result",
        evidence_kind="terminal_result",
        evidence={"settles_run": True, "result_text": "done"},
    )
    assert terminal["changed"] is True
    with engine.connect() as conn:
        terminal_turn = delivery_store.get_turn(conn, turn_id)
    assert terminal_turn is not None

    class _FlakyTerminalSettlement:
        calls = 0

        def settle_agent_runs_from_terminal_turn(self, execution_ids, **_kwargs):
            self.calls += 1
            if self.calls == 1:
                raise OSError("transient settlement failure")
            with engine.begin() as conn:
                conn.execute(
                    update(agent_runs)
                    .where(agent_runs.c.id.in_(list(execution_ids)))
                    .values(status="succeeded", completed_at=now, updated_at=now)
                )

    settlement = _FlakyTerminalSettlement()
    manager.controller.scheduled_task_service = settlement
    manager._settle_agent_run_ids_from_terminal_turn([run_id], terminal_turn)
    with engine.connect() as conn:
        assert conn.execute(
            select(agent_runs.c.status).where(agent_runs.c.id == run_id)
        ).scalar_one() == "running"

    assert run_id not in manager.snapshot_owned_agent_run_ids({run_id})
    assert settlement.calls == 1
    assert run_id not in manager.owned_agent_run_ids()
    assert settlement.calls == 2
    with engine.connect() as conn:
        assert conn.execute(
            select(agent_runs.c.status).where(agent_runs.c.id == run_id)
        ).scalar_one() == "succeeded"


def test_snapshot_retains_pre_turn_delivery_ownership(managers) -> None:
    manager, _restarted, engine, _engine_b, _starts = managers
    run_id = "run-queued-delivery-owner"
    delivery_id = delivery_store.new_delivery_id()
    now = "2026-08-01T00:00:00Z"
    with engine.begin() as conn:
        delivery_store.insert_delivery(
            conn,
            delivery_id=delivery_id,
            session_id="ses_fsm",
            priority="p3",
            state="queued",
            snapshot=delivery_store.message_snapshot(
                scope_id=None,
                session_id="ses_fsm",
                platform="avibe",
                author="harness",
                source="harness",
                message_type="harness",
                text="queued owner",
            ),
            dispatch_text="queued owner",
            now=now,
        )
        conn.execute(
            agent_runs.insert().values(
                id=run_id,
                definition_id=None,
                run_type="agent_run",
                status="running",
                cancel_requested=0,
                session_id="ses_fsm",
                callback_session_id="ses_callback",
                callback_status="pending",
                delivery_id=delivery_id,
                created_at=now,
                started_at=now,
                updated_at=now,
                metadata_json="{}",
            )
        )

    assert manager.snapshot_owned_agent_run_ids({run_id}) == {run_id}


@pytest.mark.parametrize("sent_before_recovery", [False, True])
def test_hfr_474_startup_collapses_legacy_restart_notices_by_durable_turn(
    managers,
    tmp_path: Path,
    sent_before_recovery: bool,
) -> None:
    """HFR-474: Upgrade recovery uses exact Delivery ownership before notices can drain."""

    from core import failure_notices
    from core.scheduled_tasks import ScheduledTaskService, TaskExecutionStore
    from storage.background import SQLiteBackgroundTaskStore

    manager, _restarted, engine, _engine_b, _starts = managers
    turn_id, _context_value = asyncio.run(_activate(manager))
    run_ids = [f"run-legacy-restart-{index}" for index in range(3)]
    now = "2026-08-01T00:00:00Z"
    with engine.begin() as conn:
        initial = delivery_store.initial_deliveries_for_turn(conn, turn_id)[0]
        assert initial["state"] == "accepted"
        initial_row = delivery_store.get_delivery(conn, str(initial["id"]))
        assert initial_row is not None
        delivery_ids = [str(initial["id"])]
        for index in range(1, len(run_ids)):
            delivery_id = delivery_store.new_delivery_id()
            values = dict(initial_row)
            values.update(
                id=delivery_id,
                priority="p1",
                dedupe_key=None,
                turn_role="steer",
                turn_position=index,
                submitted_at=now,
                updated_at=now,
                version=1,
            )
            conn.execute(message_deliveries.insert().values(**values))
            delivery_ids.append(delivery_id)
        for run_id, delivery_id in zip(run_ids, delivery_ids, strict=True):
            conn.execute(
                agent_runs.insert().values(
                    id=run_id,
                    definition_id=None,
                    run_type="agent_run",
                    status="running",
                    cancel_requested=0,
                    session_id="ses_fsm",
                    callback_status="pending",
                    delivery_id=delivery_id,
                    created_at=now,
                    started_at=now,
                    updated_at=now,
                    metadata_json="{}",
                )
            )

    db_path = Path(str(engine.url.database))
    run_store = SQLiteBackgroundTaskStore(db_path)
    request_store = TaskExecutionStore(root=tmp_path / "legacy-restart-requests")
    request_store._sqlite = run_store
    scheduled = ScheduledTaskService.__new__(ScheduledTaskService)
    scheduled.controller = manager.controller
    scheduled.request_store = request_store
    scheduled._drain_dirty = False
    manager.controller.scheduled_task_service = scheduled
    try:
        # Reproduce the old release: each failed Run independently receives a
        # restart notice although all rows retain the same exact durable Turn.
        for run_id in run_ids:
            assert run_store.settle_run_terminal(
                run_id,
                terminal_status="failed",
                error="service restarted",
                metadata={"interrupt_reason": SETTLED_BY_RESTARTED},
                updated_at=now,
            ) == "failed"
        sent_id = run_ids[0]
        if sent_before_recovery:
            run_store.update_owed_failure_notice(
                sent_id,
                state="sent",
                ack_evidence="receipt",
            )

        # Match an upgrade: the old process wrote the terminal Turn and per-Run
        # notices; the new process owns startup reconciliation.
        with engine.begin() as conn:
            terminal = manager._write_terminal_snapshot(
                conn,
                turn_id,
                outcome="failed",
                settled_by=SETTLED_BY_RESTARTED,
                evidence_kind="service_shutdown",
                evidence={"reason": "scheduled_service_shutdown"},
            )
        assert terminal["changed"] is True

        asyncio.run(manager.recover_durable_delivery_state(service_restart=True))

        notices = {
            run_id: run_store.owed_failure_notice(run_id) for run_id in run_ids
        }
        assert all(notice is not None for notice in notices.values())
        assert {
            notice["turn_id"] for notice in notices.values() if notice is not None
        } == {turn_id}
        assert {
            notice["turn_fallback_run_id"]
            for notice in notices.values()
            if notice is not None
        } == {sent_id}
        assert {
            tuple(notice["turn_participant_run_ids"])
            for notice in notices.values()
            if notice is not None
        } == {tuple(run_ids)}

        deliverable = [
            run_id
            for run_id, notice in notices.items()
            if notice is not None
            and notice["state"] == "pending"
            and failure_notices.decide(
                run_id=run_id,
                definition_id=None,
                notice=notice,
                streak_facts=None,
                earlier_unsettled=None,
            ).action
            == failure_notices.ACTION_DELIVER
        ]
        assert deliverable == ([] if sent_before_recovery else [sent_id])
        if sent_before_recovery:
            assert notices[sent_id]["state"] == "sent"
            assert all(
                notice["turn_notification_delivered"] is True
                for notice in notices.values()
                if notice is not None
            )
    finally:
        run_store.close()


def test_restored_opencode_generation_rebinds_turn_control_and_steer(
    managers,
) -> None:
    manager, _restarted, engine, _engine_b, _starts = managers
    old_native_id = "opencode:native-session:old-generation"
    new_native_id = "opencode:native-session:new-generation"
    with engine.begin() as conn:
        conn.execute(
            update(agent_sessions)
            .where(agent_sessions.c.id == "ses_fsm")
            .values(agent_backend="opencode")
        )

    context = _context()
    context.platform_specific["agent_session_target"]["agent_backend"] = "opencode"
    admitted = asyncio.run(
        manager.deliver(
            DeliveryRequest(session_id="ses_fsm", priority="p3", content="active"),
            context=context,
        )
    )
    assert admitted.turn_id is not None
    turn_id = admitted.turn_id
    context.platform_specific["turn_token"] = turn_id
    context.platform_specific["agent_runtime_turn_token"] = f"runtime-{turn_id}"
    manager._active_identity = lambda _backend, _session, logical: (
        logical,
        old_native_id,
    )
    manager.on_native_start(
        context,
        backend="opencode",
        runtime_key="opencode:native-session",
        runtime_turn_id=f"runtime-{turn_id}",
    )

    steer_delivery_id = delivery_store.new_delivery_id()
    steer_attempt_id = delivery_store.new_attempt_id()
    with engine.begin() as conn:
        delivery_store.insert_delivery(
            conn,
            delivery_id=steer_delivery_id,
            session_id="ses_fsm",
            priority="p1",
            state="reserved",
            snapshot=delivery_store.message_snapshot(
                scope_id=None,
                session_id="ses_fsm",
                platform="avibe",
                author="user",
                source="user",
                message_type="user",
                text="steer after restart",
            ),
            dispatch_text="steer after restart",
        )
        delivery = delivery_store.get_delivery(conn, steer_delivery_id)
        assert delivery is not None
        steering = delivery_store.open_steer_attempt(
            conn,
            steer_delivery_id,
            expected_version=int(delivery["version"]),
            turn_id=turn_id,
            attempt_id=steer_attempt_id,
            expected_native_turn_id=old_native_id,
        )
        assert steering is not None
        assert delivery_store.mark_attempt_unknown(
            conn,
            steer_delivery_id,
            expected_version=int(steering["version"]),
            receipt={"reason": "restart"},
        ) is not None
        turn = delivery_store.get_turn(conn, turn_id)
        assert turn is not None
        assert delivery_store.cas_turn(
            conn,
            turn_id,
            expected_version=int(turn["version"]),
            expected_states=("active",),
            values={
                "control_state": "pending",
                "control_mode": "stop_only",
                "control_attempt_id": delivery_store.new_attempt_id(),
                "control_expected_native_turn_id": old_native_id,
            },
        ) is not None

    reconciled_native_ids: list[str] = []

    async def reconcile(_backend, request):
        reconciled_native_ids.append(request.expected_native_turn_id)
        return steer_result(SteerOutcome.UNKNOWN, reason="still_unknown")

    manager._active_identity = lambda _backend, _session, logical: (
        logical,
        new_native_id,
    )
    manager._reconcile_steer_attempt = reconcile
    manager._run_pending_interrupt = AsyncMock(return_value={"state": "waiting_terminal"})

    asyncio.run(manager.recover_durable_delivery_state())

    with engine.connect() as conn:
        turn = delivery_store.get_turn(conn, turn_id)
        steer = delivery_store.get_delivery(conn, steer_delivery_id)
    assert turn is not None
    assert turn["native_turn_id"] == new_native_id
    assert turn["control_expected_native_turn_id"] == new_native_id
    assert steer is not None
    assert steer["current_expected_native_turn_id"] == new_native_id
    assert reconciled_native_ids == [new_native_id]
    manager._run_pending_interrupt.assert_awaited_once_with("ses_fsm", turn_id)


def test_repeated_refusal_then_acceptance_preserves_attempt_history(managers) -> None:
    manager, other, engine, _engine_b, _starts = managers
    t1, _ = asyncio.run(_activate(manager, text="t1"))
    manager._steer = AsyncMock(
        return_value=steer_result(SteerOutcome.REFUSED, reason="not_steerable")
    )
    first_attempt = asyncio.run(
        manager.deliver(
            DeliveryRequest(session_id="ses_fsm", priority="p1", content="retry me"),
            context=_context(),
        )
    )
    assert _row(engine, str(first_attempt.delivery_id))["state"] == "queued"
    terminal = other._terminalize_durable_turn(
        t1,
        "completed",
        settled_by="service_shutdown",
        evidence_kind="test_deferred_resume",
        resume_successors=False,
    )
    assert terminal["changed"] is True
    t2, context2 = asyncio.run(
        _activate(other, text="new priority work", priority="p1")
    )
    other._steer = AsyncMock(return_value=steer_result(SteerOutcome.ACCEPTED))
    promoted = asyncio.run(
        other.deliver(
            DeliveryRequest(session_id="ses_fsm", priority="p1", content=None),
            context=context2,
        )
    )
    assert promoted.delivery_id == first_attempt.delivery_id
    row = _row(engine, str(promoted.delivery_id))
    history = json.loads(row["delivery_history_json"])
    steer_events = [event for event in history["events"] if event["kind"] == "steer"]
    assert [event["outcome"] for event in steer_events if event["outcome"] != "opened"] == [
        "refused",
        "accepted",
    ]
    assert row["turn_id"] == t2
    assert row["current_attempt_id"] is None


def test_stale_send_now_does_not_mutate_the_deferred_queue(managers) -> None:
    manager, _other, engine, _engine_b, _starts = managers
    old_turn_id, _ = asyncio.run(_activate(manager, text="old turn"))
    queued = asyncio.run(
        manager.deliver(
            DeliveryRequest(session_id="ses_fsm", priority="p3", content="deferred backlog"),
            context=_context(),
        )
    )
    with engine.connect() as conn:
        old_turn = delivery_store.get_turn(conn, old_turn_id)
    assert old_turn is not None
    terminal = manager._terminalize_durable_turn(
        old_turn_id,
        "completed",
        settled_by="service_shutdown",
        evidence_kind="test_deferred_resume",
        resume_successors=False,
    )
    assert terminal["changed"] is True
    replacement_turn_id, replacement_context = asyncio.run(
        _activate(manager, text="replacement turn", priority="p1")
    )
    async def _observe_stale_turn(_session_id: str):
        return (
            old_turn,
            (old_turn_id, f"native-{old_turn_id}"),
        )

    manager._observe_active_delivery_turn_async = _observe_stale_turn

    result = asyncio.run(
        manager.deliver(
            DeliveryRequest(
                session_id="ses_fsm",
                priority="p1",
                content=None,
                expected_delivery_id=str(queued.delivery_id),
            ),
            context=replacement_context,
        )
    )

    assert result.state == "refused"
    assert result.reason == "stale_turn"
    with engine.connect() as conn:
        current = delivery_store.active_turn(conn, "ses_fsm")
    assert current is not None and current["id"] == replacement_turn_id
    assert _row(engine, str(queued.delivery_id))["state"] == "queued"


@pytest.mark.parametrize("text", ["", "看看这张图片"])
def test_send_now_steers_attachment_head_into_the_active_turn(
    managers,
    tmp_path: Path,
    text: str,
) -> None:
    from storage import media_service

    manager, _other, engine, _engine_b, _starts = managers
    turn_id, _ = asyncio.run(_activate(manager, text="active turn"))
    attachment = tmp_path / "队列图片.png"
    attachment.write_bytes(b"queued image bytes")
    with engine.begin() as conn:
        token = media_service.register(
            conn,
            scope_id=None,
            session_id="ses_fsm",
            kind="image",
            source="user_upload",
            local_path=str(attachment),
            file_name=attachment.name,
            content_type="image/png",
        )
    queued = asyncio.run(
        manager.deliver(
            DeliveryRequest(
                session_id="ses_fsm",
                priority="p3",
                content=text,
                has_content=True,
                content_json={"attachments": [{"token": token}]},
            ),
            context=_context(),
        )
    )
    manager._steer = AsyncMock(return_value=steer_result(SteerOutcome.ACCEPTED))

    promoted = asyncio.run(
        manager.deliver(
            DeliveryRequest(
                session_id="ses_fsm",
                priority="p1",
                content=None,
                expected_delivery_id=str(queued.delivery_id),
            ),
            context=_context(),
        )
    )

    assert promoted.state == "accepted"
    assert promoted.turn_id == turn_id
    request = manager._steer.await_args.args[1]
    assert request.text == text
    assert request.files[0].local_path == str(attachment)
    assert request.files[0].mimetype == "image/png"
    assert request.files[0].name == "队列图片.png"
    assert _row(engine, str(queued.delivery_id))["state"] == "accepted"
    manager.controller.command_handler.handle_stop.assert_not_awaited()


@pytest.fixture
def browser_wait(managers, monkeypatch):
    from core import device_channel_release
    from core.browser_tab_holds import BrowserLink
    from core.handlers import browser_channel
    from storage.device_channel_registry import Owner

    manager, _other, engine, _writer, _starts = managers
    monkeypatch.setattr(device_channel_release, "SHIPS_BROWSER_CONNECTION", True)
    monkeypatch.setattr(browser_channel.devices, "get_cached_sqlite_engine", lambda: engine)
    link = BrowserLink("owner", "browser", "link-epoch", 1)
    owner = Owner("binding", "instance", "owner", "pairing-epoch")

    async def connect(active_turn_id, session_id="ses_fsm"):
        # The ingress suite exercises ticket, attach and click. Start here at
        # their established hold to exercise real delivery and hold ownership.
        channel = manager.browser_channel = browser_channel.BrowserChannel(manager.browser_receiving_turn_live)
        channel._loop = asyncio.get_running_loop()
        connection = browser_channel.Connection("browser-connection", browser_channel.Admission(owner, link, "digest"))
        channel._by_device[link.device_id] = connection
        connection.hold = channel.holds.acquire_direct(link, session_id=session_id, run_chain_id=active_turn_id)
        connection.member = active_turn_id
        return channel, connection

    return connect


@pytest.mark.parametrize("offset_us,expected", [(-1, False), (0, True), (1, True)])
def test_review_reply_order_is_stamp_not_commit(managers, browser_wait, monkeypatch, offset_us, expected):
    from datetime import datetime, timedelta, timezone

    from core.caller_context import CallerContext
    from core.handlers import browser_channel

    manager, _other, _engine, writer, _starts = managers
    started = datetime.now(timezone.utc).replace(microsecond=500_000)

    class TestClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return started

    async def run():
        session_id = "ses_fsm"
        turn_id, context = await _activate(manager)
        channel, connection = await browser_wait(turn_id)
        hold_id = connection.hold.id
        live = asyncio.create_task(asyncio.Event().wait())
        manager.in_flight[session_id] = Turn(live, context, logical_turn_id=turn_id)
        try:
            result = await manager.deliver(DeliveryRequest(
                session_id=session_id, priority="p3", content="done", author_id="local",
            ), context=_context())
            assert result.state == "queued"
            # Commit before the wait in all cases to isolate the recorded time.
            with writer.begin() as conn:
                conn.execute(update(message_deliveries).where(message_deliveries.c.id == result.delivery_id).values(
                    submitted_at=(started + timedelta(microseconds=offset_us)).isoformat(),
                ))
            monkeypatch.setattr(browser_channel, "datetime", TestClock)
            await channel.wait_for_user(CallerContext(session_id, turn_id=turn_id), hold_id)
            assert connection.frames.get_nowait()["type"] == "hold.waiting_for_user"
            wait = connection.wait
            manager._steer = AsyncMock(return_value=steer_result(SteerOutcome.ACCEPTED))
            steered = await manager.deliver(DeliveryRequest(
                session_id=session_id, priority="p1", expected_delivery_id=result.delivery_id,
            ), context=_context())
            assert steered.state == "accepted" and steered.turn_id == turn_id
            assert connection.hold.id == hold_id
            if expected:
                assert connection.frames.get_nowait() == {"type": "hold.resumed", "hold_id": hold_id}
                assert connection.wait is None
            else:
                assert connection.wait is wait
            assert connection.frames.empty()
        finally:
            channel.holds.shutdown()
            live.cancel()
            await asyncio.gather(live, return_exceptions=True)

    asyncio.run(run())


@pytest.mark.parametrize("case", [
    "live-member", "different-live-turn", "accepted-before-hook", "terminal-commit-pending",
    "unknown-without-receipt", "unknown-then-accepted", "unknown-then-late-accepted", "pre-wait",
    "refused-then-withdrawn", "stale-hook-after-rewait", "batch", "at-wait-start", "hours-later",
    "steer-hook-error", "read-completes-after-rewait", "cancel-requested", "cancel-during-hook",
    "non-user", "other-account", "wrong-instance", "wrong-session", "withdrawn", "wrong-delivery",
])
def test_browser_wait_uses_exact_live_steer_receipt(managers, browser_wait, monkeypatch, case):
    from datetime import timedelta

    from core.browser_tab_holds import BrowserHoldError
    from core.caller_context import CallerContext
    from core.handlers import browser_channel

    manager, _other, engine, writer, _starts = managers

    async def run():
        turn_id, context = await _activate(manager, text="active turn")
        origin_id = "previous-turn" if case == "different-live-turn" else turn_id
        channel, connection = await browser_wait(origin_id)
        hold_id = connection.hold.id
        caller = CallerContext("ses_fsm", turn_id=origin_id)
        live = asyncio.create_task(asyncio.Event().wait())
        manager.in_flight["ses_fsm"] = Turn(live, context, logical_turn_id=turn_id)

        async def queue(text, **sender):
            result = await manager.deliver(DeliveryRequest(
                session_id="ses_fsm", priority="p3", content=text, **({"author_id": "local"} | sender),
            ), context=_context())
            assert result.state == "queued"
            return result.delivery_id

        async def send_now(delivery_id):
            return await manager.deliver(DeliveryRequest(
                session_id="ses_fsm", priority="p1", expected_delivery_id=delivery_id,
            ), context=_context())

        async def next_frame(expected_type):
            frame = await asyncio.wait_for(connection.frames.get(), 3)
            assert frame["type"] == expected_type and frame["hold_id"] == hold_id
            return frame

        def assert_adopted():
            assert connection.wait is None
            assert channel.holds.authorize(
                hold_id, connection.admission.link, session_id="ses_fsm", run_chain_id=turn_id,
            ).id == hold_id
            if origin_id != turn_id:
                with pytest.raises(BrowserHoldError, match="run_chain_mismatch"):
                    channel.holds.authorize(
                        hold_id, connection.admission.link, session_id="ses_fsm", run_chain_id=origin_id,
                    )

        pending = None
        allow_hook = asyncio.Event()
        release_read = threading.Event()
        if case in {"pre-wait", "batch"}:
            reply = await queue("previous input")
        await channel.wait_for_user(caller, hold_id)
        await next_frame("hold.waiting_for_user")
        try:
            if case == "non-user":
                reply = await queue("done", author="harness", source="harness")
            elif case in {"other-account", "wrong-instance"}:
                subject = "other" if case == "other-account" else "owner"
                instance = "other-instance" if case == "wrong-instance" else "instance"
                reply = await queue("done", author_id=f"remote:{subject}", metadata={
                    "resource_user_context": {"sub": subject, "vibe_instance_id": instance},
                })
            elif case not in {"pre-wait", "batch"}:
                reply = await queue("done")
            if case == "batch":
                second_reply = await queue("done during this wait")
            if case in {"at-wait-start", "hours-later"}:
                wait = connection.wait
                timestamp = wait.started_at if case == "at-wait-start" else wait.started_at + timedelta(hours=4)
                with writer.begin() as conn:
                    conn.execute(update(message_deliveries).where(message_deliveries.c.id == reply).values(
                        submitted_at=timestamp.isoformat(),
                    ))
            if case == "wrong-session":
                assert _row(engine, reply)["state"] == "queued"
                await channel.resume_reply("ses_other", turn_id, role="steer", delivery_ids=(reply,))
            elif case == "withdrawn":
                with writer.begin() as conn:
                    assert delivery_store.retire_queued_with_run(conn, "ses_fsm", reply)
                await channel.resume_reply("ses_fsm", turn_id, role="steer", delivery_ids=(reply,))
            elif case == "wrong-delivery":
                wrong = await queue("not the receipt")
                await channel.resume_reply("ses_fsm", turn_id, role="steer", delivery_ids=(wrong,))
            elif case.startswith("unknown-") or case == "refused-then-withdrawn":
                manager._steer = AsyncMock(return_value=steer_result(SteerOutcome.UNKNOWN))
                result = await send_now(reply)
                row = _row(engine, reply)
                assert result.state == row["state"] == "reconciling_steer"
                attempt_id = row["current_attempt_id"]
                assert connection.wait is not None and connection.frames.empty()
                if case != "unknown-without-receipt":
                    if case == "unknown-then-late-accepted":
                        with writer.begin() as conn:
                            conn.execute(update(message_deliveries).where(message_deliveries.c.id == reply).values(
                                submitted_at=(connection.wait.started_at + timedelta(hours=4)).isoformat(),
                            ))
                    outcome = SteerOutcome.REFUSED if case == "refused-then-withdrawn" else SteerOutcome.ACCEPTED
                    result = await manager._finish_steer(
                        reply, steer_result(outcome), context=context, expected_attempt_id=attempt_id,
                    )
                    if outcome is SteerOutcome.REFUSED:
                        assert result.state == "queued"
                        with writer.begin() as conn:
                            assert delivery_store.retire_queued_with_run(conn, "ses_fsm", reply)
                    else:
                        assert result.state == "accepted"
            elif case == "terminal-commit-pending":
                entered = asyncio.Event()
                release = asyncio.Event()

                async def accepted(*_args):
                    entered.set()
                    await release.wait()
                    return steer_result(SteerOutcome.ACCEPTED)

                manager._steer = accepted
                monkeypatch.setattr(manager, "TERMINAL_WRITE_RETRY_SECONDS", 0)
                pending = asyncio.create_task(send_now(reply))
                await asyncio.wait_for(entered.wait(), 3)
                manager.on_terminal_result(context, is_error=False, terminal_evidence={"result_text": "complete"})
                with writer.connect() as blocker:
                    blocker.exec_driver_sql("BEGIN IMMEDIATE")
                    manager.on_terminal_delivery_complete(context)
                    release.set()
                    result = await asyncio.wait_for(pending, 3)
                    assert result.reason == "terminal_commit_pending"
                    blocker.rollback()
                await manager._join_session_terminal("ses_fsm")
                await manager._finish_steer(reply, steer_result(SteerOutcome.ACCEPTED), context=context)
                assert _row(engine, reply)["state"] == "accepted"
            elif case == "read-completes-after-rewait":
                original_read = browser_channel._has_accepted_reply
                sampled = asyncio.Event()
                loop = asyncio.get_running_loop()

                def pause_first_steer_read(*args, **kwargs):
                    result = original_read(*args, **kwargs)
                    if kwargs.get("delivery_ids") == (reply,):
                        loop.call_soon_threadsafe(sampled.set)
                        assert release_read.wait(3)
                    return result

                monkeypatch.setattr(browser_channel, "_has_accepted_reply", pause_first_steer_read)
                manager._steer = AsyncMock(return_value=steer_result(SteerOutcome.ACCEPTED))
                pending = asyncio.create_task(send_now(reply))
                await asyncio.wait_for(sampled.wait(), 3)
                second_reply = await queue("another reply to the first wait")
                assert (await send_now(second_reply)).state == "accepted"
                await next_frame("hold.resumed")
                await channel.wait_for_user(caller, hold_id)
                await next_frame("hold.waiting_for_user")
                release_read.set()
                assert (await asyncio.wait_for(pending, 3)).state == "accepted"
                assert connection.wait is not None
            elif case in {"accepted-before-hook", "cancel-during-hook"}:
                hook_entered = asyncio.Event()
                original_hook = channel.resume_reply

                async def delay_hook(*args, **kwargs):
                    hook_entered.set()
                    await allow_hook.wait()
                    await original_hook(*args, **kwargs)

                monkeypatch.setattr(channel, "resume_reply", delay_hook)
                if case == "cancel-during-hook":
                    from core.inbox_events import bus

                    run_id = "accepted-run"
                    with writer.begin() as conn:
                        now = delivery_store.utc_now_iso()
                        conn.execute(agent_runs.insert().values(
                            id=run_id, run_type="agent_run", status="running", session_id="ses_fsm",
                            delivery_id=reply, created_at=now, updated_at=now, metadata_json="{}",
                        ))
                    publish = Mock(wraps=bus.publish)
                    monkeypatch.setattr(bus, "publish", publish)
                manager._steer = AsyncMock(return_value=steer_result(SteerOutcome.ACCEPTED))
                pending = asyncio.create_task(send_now(reply))
                await asyncio.wait_for(hook_entered.wait(), 3)
                row = _row(engine, reply)
                assert row["state"] == "accepted"
                if case == "cancel-during-hook":
                    pending.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await pending
                    attached_runs = context.platform_specific.get("accepted_agent_run_ids", [])
                    published_message_ids = [
                        args[1]["id"] for args, _kwargs in publish.call_args_list if args[0] == "message.new"
                    ]
                    assert (attached_runs, published_message_ids) == ([run_id], [row["message_id"]])
                    manager.in_flight.pop("ses_fsm")
                else:
                    assert connection.hold is not None and connection.wait is not None
                    allow_hook.set()
                    assert (await asyncio.wait_for(pending, 3)).state == "accepted"
            else:
                if case == "steer-hook-error":
                    monkeypatch.setattr(channel, "resume_reply", AsyncMock(side_effect=RuntimeError("hook test")))
                if case == "cancel-requested":
                    manager.in_flight["ses_fsm"].cancel_settled_by = SETTLED_BY_STOPPED
                manager._steer = AsyncMock(return_value=steer_result(SteerOutcome.ACCEPTED))
                result = await send_now(reply)
                if case in {"other-account", "wrong-instance"}:  # Another person's words do not join this Turn at all.
                    assert (result.state, result.reason) == ("refused", "ordering_fence")
                    manager._steer.assert_not_awaited()
                else:
                    assert result.admission == "steered"
                if case == "batch":
                    assert _row(engine, second_reply)["state"] == "accepted"

            if case in {
                "live-member", "different-live-turn", "accepted-before-hook",
                "unknown-then-accepted", "unknown-then-late-accepted", "stale-hook-after-rewait",
                "batch", "at-wait-start", "hours-later",
            }:
                await next_frame("hold.resumed")
                assert_adopted()
                continuation = CallerContext("ses_fsm", turn_id=turn_id)
                if case == "stale-hook-after-rewait":
                    await channel.wait_for_user(continuation, hold_id)
                    await next_frame("hold.waiting_for_user")
                    await channel.resume_reply("ses_fsm", turn_id, role="steer", delivery_ids=(reply,))
                    assert connection.wait is not None
                else:
                    await channel.finish_turn(continuation)
                    assert (await next_frame("hold.ended"))["reason"] == "round_finished"
            else:
                assert connection.wait is not None
            assert connection.frames.empty()
        finally:
            allow_hook.set()
            release_read.set()
            live.cancel()
            if pending is not None and not pending.done():
                pending.cancel()
            channel.holds.shutdown()
            await asyncio.gather(live, *(task for task in (pending,) if task), return_exceptions=True)

    asyncio.run(run())


@pytest.mark.parametrize("finish", ["terminal", "cancel"])
def test_browser_hold_adopted_by_agent_initiated_turn_ends_with_holder(managers, browser_wait, finish):
    from core.caller_context import CallerContext

    manager, _other, engine, _writer, _starts = managers

    async def run():
        session_id = "ses_fsm"
        origin_id = "waiting-origin"
        channel, connection = await browser_wait(origin_id)
        hold_id = connection.hold.id
        origin = CallerContext(session_id, turn_id=origin_id)
        await channel.wait_for_user(origin, hold_id)
        assert connection.frames.get_nowait()["type"] == "hold.waiting_for_user"
        holder = None
        try:
            context = _context()
            assert manager.register_agent_initiated_turn(context)
            entry = manager.in_flight[session_id]
            turn_id = entry.logical_turn_id
            holder = entry.task
            manager._active_identity = lambda _backend, _session, logical_id: (logical_id, f"native-{logical_id}")
            manager._steer = AsyncMock(return_value=steer_result(SteerOutcome.ACCEPTED))
            await asyncio.sleep(0)  # Let the real holder reach its sink wait.
            result = await manager.deliver(DeliveryRequest(
                session_id=session_id, priority="p1", content="done", author_id="local",
            ), context=_context())
            assert result.state == "accepted" and result.turn_id == turn_id
            assert connection.frames.get_nowait() == {"type": "hold.resumed", "hold_id": hold_id}
            assert connection.member == turn_id and connection.wait is None
            if finish == "cancel":
                holder.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await asyncio.wait_for(holder, 3)
            else:
                sink = manager.get_turn_sink(resolve_turn_sink_key(manager.controller, context))
                sink["settled_by"] = SETTLED_BY_TERMINAL_RESULT
                sink["done_event"].set()
                await asyncio.wait_for(holder, 3)
            assert session_id not in manager.in_flight
            with engine.connect() as conn:
                assert delivery_store.get_turn(conn, turn_id)["state"] == "terminal"
            assert connection.frames.get_nowait() == {
                "type": "hold.ended", "hold_id": hold_id, "reason": "round_finished",
            }
            assert connection.hold is None and connection.frames.empty()
        finally:
            channel.holds.shutdown()
            if holder is not None and not holder.done():
                holder.cancel()
            if holder is not None:
                await asyncio.gather(holder, return_exceptions=True)

    asyncio.run(run())


@pytest.mark.parametrize("case", [
    "drained-after-31-minutes", "drained-after-hours", "start-hook-error", "finish-hook-error", "feature-off", "prewrite-requeues",
    "account-channel-only",
])
def test_browser_wait_at_real_runner_boundary(managers, browser_wait, monkeypatch, case):
    from dataclasses import replace
    from datetime import datetime, timedelta, timezone

    from core import device_channel_release
    from core.caller_context import CallerContext
    from core.handlers import browser_account_channel, browser_channel
    from vibe.authorization import instance_owner_context

    manager, _other, engine, _writer, _starts = managers

    async def run():
        old_turn, _ = await _activate(manager)
        caller = CallerContext("ses_fsm", turn_id=old_turn)
        if case == "feature-off":
            monkeypatch.setattr(device_channel_release, "SHIPS_BROWSER_CONNECTION", False)
            assert not hasattr(manager, "browser_channel")
        else:
            if case == "account-channel-only":
                monkeypatch.setattr(device_channel_release, "SHIPS_BROWSER_CONNECTION", False)
                monkeypatch.setattr(device_channel_release, "SHIPS_BROWSER_ACCOUNT_CHANNEL", True)
            channel, connection = await browser_wait(old_turn)
            if case == "account-channel-only":
                monkeypatch.setattr(browser_channel.registry, "get_cached_sqlite_engine", lambda **_: engine)
                monkeypatch.setattr(browser_channel, "_grant_authority", lambda *_: ("owner", "personal"))
                monkeypatch.setattr(browser_channel.receipts, "_owner_subject", lambda *_: "owner")
                link = connection.admission.link
                hold = connection.hold
                account = browser_channel.AccountGrant(
                    binding_id="binding", key_version=1, receipt_id="fixture-receipt", session_id="identity",
                    authority=instance_owner_context(), checked_at=browser_channel.account_checked_at(),
                    key_fingerprint="fixture-fingerprint",
                )
                connection.admission = replace(connection.admission, account=account)
                channel._connections[connection.id] = connection

                def require_fixture_admission(_db, *, admission, scope, **_evidence):
                    # This delivery fixture starts after account authentication.
                    # The browser continuity matrix exercises the real evidence.
                    assert admission is connection.admission and scope == admission.scope

                monkeypatch.setattr(browser_account_channel, "require_admission_current", require_fixture_admission)
                with engine.begin() as conn:
                    browser_channel.grants.create(conn, {
                        "id": hold.id, "request_id": "fixture-request", "device_id": link.device_id,
                        "link_epoch": link.link_epoch, "account_id": link.account_id, "account_session_id": "identity",
                        "binding_id": "binding", "instance_id": "instance", "pairing_epoch": "pairing-epoch",
                        "key_fingerprint": "fixture-fingerprint", "nonce_digest": "fixture-digest",
                        "session_id": hold.session_id, "root_turn_id": old_turn, "owner_turn_id": old_turn,
                    })
                connection.retained_hold_id = connection.verified_hold_id = connection.recovered_hold_id = hold.id
            started = datetime.now(timezone.utc).replace(microsecond=100000)

            class TestClock(datetime):
                @classmethod
                def now(cls, tz=None):
                    return started

            elapsed = {
                "drained-after-31-minutes": timedelta(minutes=31), "drained-after-hours": timedelta(hours=4),
            }.get(case, timedelta(microseconds=100000))
            monkeypatch.setattr(browser_channel, "datetime", TestClock)
            monkeypatch.setattr(delivery_store, "turn_now_iso", lambda: (
                started + elapsed
            ).strftime("%Y-%m-%dT%H:%M:%S.%fZ"))
            hold_id = connection.hold.id
            await channel.wait_for_user(caller, hold_id)
            assert connection.frames.get_nowait()["type"] == "hold.waiting_for_user"
            if case == "account-channel-only":
                connection.hold = None
            await channel.finish_turn(caller)

        first_ready = asyncio.Event()
        finish_first = asyncio.Event()
        next_ready = asyncio.Event()
        before_prewrite_exit = asyncio.Event()
        allow_prewrite_exit = asyncio.Event()
        failed_turns = []
        dispatched = []
        actual_runner = SessionTurnManager._run.__get__(manager, SessionTurnManager)
        manager._run = actual_runner

        async def dispatch(_controller, context, text, **_kwargs):
            turn_id = context.platform_specific["turn_token"]
            if case == "prewrite-requeues" and not failed_turns:
                failed_turns.append(turn_id)
                before_prewrite_exit.set()
                await allow_prewrite_exit.wait()
                return TurnDispatchOutcome(
                    error="backend unavailable", settled_by=SETTLED_BY_TERMINAL_RESULT,
                    backend_dispatch_attempted=False,
                )
            await manager.schedule_native_start(
                context, backend="codex", runtime_key=f"runtime-key-{turn_id}", runtime_turn_id=f"runtime-{turn_id}",
            )
            dispatched.append((turn_id, text))
            if text == "done":
                first_ready.set()
                await finish_first.wait()
            else:
                next_ready.set()
            manager.on_terminal_result(context, is_error=False, terminal_evidence={"result_text": "complete"})
            manager.on_terminal_delivery_complete(context)
            return TurnDispatchOutcome(error=None, settled_by=SETTLED_BY_TERMINAL_RESULT, backend_dispatch_attempted=True)

        monkeypatch.setattr("core.session_turns.dispatch_turn_with_outcome", dispatch)

        async def queue(text):
            result = await manager.deliver(DeliveryRequest(
                session_id="ses_fsm", priority="p3", content=text, author_id="local",
            ), context=_context())
            assert result.state == "queued"
            return result.delivery_id

        try:
            reply = await queue("done")
            submitted_at = _row(engine, reply)["submitted_at"]
            if case == "feature-off":
                assert "." not in submitted_at
            else:
                assert submitted_at.endswith("Z") and "." in submitted_at
                submitted = datetime.fromisoformat(submitted_at[:-1] + "+00:00")
                assert submitted == started + elapsed
                if case == "account-channel-only":
                    assert submitted.replace(microsecond=0) == started.replace(microsecond=0)
            if case == "start-hook-error":
                monkeypatch.setattr(channel, "resume_reply", AsyncMock(side_effect=RuntimeError("start hook test")))
            assert await manager.terminalize_turn(old_turn)
            if case == "prewrite-requeues":
                await asyncio.wait_for(before_prewrite_exit.wait(), 3)
                assert _row(engine, reply)["state"] == "claimed"
                assert connection.member == old_turn and connection.frames.empty()
                failed_runner = manager.in_flight["ses_fsm"].task
                allow_prewrite_exit.set()
                await asyncio.wait_for(failed_runner, 3)
                assert _row(engine, reply)["state"] == "queued"
                with engine.connect() as conn:
                    assert delivery_store.get_turn(conn, failed_turns[0])["terminal_outcome"] == "not_written"
                assert connection.hold.id == hold_id and connection.wait is not None
                assert connection.frames.empty()
                retried = await manager.deliver(DeliveryRequest(
                    session_id="ses_fsm", priority="p1", expected_delivery_id=reply,
                ), context=_context())
                assert retried.turn_id and retried.turn_id != failed_turns[0]
            await asyncio.wait_for(first_ready.wait(), 3)
            receiving_turn, _text = dispatched[0]
            runner = manager.in_flight["ses_fsm"].task
            assert receiving_turn != old_turn
            assert _row(engine, reply)["state"] == "accepted"
            if case not in {"feature-off", "start-hook-error"}:
                assert connection.frames.get_nowait() == {"type": "hold.resumed", "hold_id": hold_id}
                if case == "account-channel-only":
                    with engine.connect() as conn:
                        row = browser_channel.grants.find(conn, hold_id=hold_id)
                        assert row["owner_turn_id"] == receiving_turn and row["wait_started_at"] is None
                else:
                    assert channel.holds.authorize(
                        hold_id, connection.admission.link, session_id="ses_fsm", run_chain_id=receiving_turn,
                    ).id == hold_id
            if case == "finish-hook-error":
                monkeypatch.setattr(channel.holds, "finish_run_chain_member", Mock(side_effect=RuntimeError("finish cleanup test")))
            backlog = await queue("next request")
            finish_first.set()
            await asyncio.wait_for(runner, 3)
            await asyncio.wait_for(next_ready.wait(), 3)
            assert [text for _turn, text in dispatched] == ["done", "next request"]
            assert _row(engine, backlog)["state"] == "accepted"
            if case == "start-hook-error":
                assert connection.wait is not None and connection.frames.empty()
            elif case != "feature-off":
                ended = {"type": "hold.ended", "hold_id": hold_id, "reason": "round_finished"}
                if case == "account-channel-only":
                    with engine.connect() as conn:
                        ended["request_id"] = browser_channel.grants.find(conn, hold_id=hold_id)["request_id"]
                assert await asyncio.wait_for(connection.frames.get(), 3) == ended
                assert connection.hold is None and connection.frames.empty()
        finally:
            allow_prewrite_exit.set()
            finish_first.set()
            if case != "feature-off":
                channel.holds.shutdown()
            if (entry := manager.in_flight.get("ses_fsm")) is not None:
                await asyncio.wait_for(entry.task, 3)

    asyncio.run(run())


def test_browser_hold_and_wait_do_not_survive_controller_restart(managers, browser_wait):
    from core.caller_context import CallerContext
    from core.handlers.browser_channel import BrowserChannel, Connection

    manager, restarted, engine, _writer, _starts = managers

    async def run():
        turn_id, _ = await _activate(manager)
        channel, connection = await browser_wait(turn_id)
        hold_id = connection.hold.id
        caller = CallerContext("ses_fsm", turn_id=turn_id)
        await channel.wait_for_user(caller, hold_id)
        try:
            result = await manager.deliver(DeliveryRequest(
                session_id="ses_fsm", priority="p3", content="done", author_id="local",
            ), context=_context())
            assert result.state == "queued"
            channel.holds.shutdown()
            assert connection.wait is None
            fresh = restarted.browser_channel = BrowserChannel(restarted.browser_receiving_turn_live)
            new_connection = Connection("reconnected", connection.admission)
            fresh._by_device[connection.admission.link.device_id] = new_connection
            await fresh.resume_reply("ses_fsm", turn_id, role="initial", delivery_ids=(result.delivery_id,))
            await fresh.finish_turn(caller)
            assert new_connection.hold is None and new_connection.frames.empty()
            assert _row(engine, result.delivery_id)["state"] == "queued"
        finally:
            channel.holds.shutdown()

    asyncio.run(run())


@pytest.mark.parametrize("with_reply", [False, True])
def test_browser_wait_across_session_reset(managers, browser_wait, monkeypatch, with_reply):
    from core.caller_context import CallerContext
    from modules.agents.vibey.agent import VibeyAgent

    manager, _other, engine, _writer, _starts = managers
    session_id = "ses_main"
    _seed_session(engine, session_id)
    with engine.begin() as conn:
        conn.execute(update(agent_sessions).where(agent_sessions.c.id == session_id).values(
            agent_backend="vibey", agent_name="vibey", agent_variant="vibey",
        ))
    adapter = VibeyAgent.__new__(VibeyAgent)
    manager.controller.agent_service.agents["vibey"] = adapter

    async def run():
        channel, connection = await browser_wait("finished-turn", session_id)
        hold_id = connection.hold.id
        caller = CallerContext(session_id, turn_id="finished-turn")
        await channel.wait_for_user(caller, hold_id)
        assert connection.frames.get_nowait()["type"] == "hold.waiting_for_user"
        await channel.finish_turn(caller)
        entered = asyncio.Event()
        release = asyncio.Event()
        started = asyncio.Event()
        finish = asyncio.Event()
        received = []

        async def reset_context(*_args, **_kwargs):
            entered.set()
            await release.wait()
            # Stand in for the backend's context cut. The real manager owns
            # admission, queue resumption and launch around that cut.
            return {"ok": True, "changed": False, "message": {"id": "existing-cut", "created_at": ""}}

        adapter.reset_conversation = reset_context
        manager._run = SessionTurnManager._run.__get__(manager, SessionTurnManager)

        async def dispatch(_controller, context, text, **_kwargs):
            received.append(text)
            turn_id = context.platform_specific["turn_token"]
            await manager.schedule_native_start(context, backend="vibey", runtime_key="runtime", runtime_turn_id=turn_id)
            started.set()
            await finish.wait()
            manager.on_terminal_result(context, is_error=False, terminal_evidence={"result_text": "complete"})
            manager.on_terminal_delivery_complete(context)
            return TurnDispatchOutcome(error=None, settled_by=SETTLED_BY_TERMINAL_RESULT, backend_dispatch_attempted=True)

        monkeypatch.setattr("core.session_turns.dispatch_turn_with_outcome", dispatch)
        reset = asyncio.create_task(manager.reset_bot_conversation(session_id, notice="Conversation reset"))
        try:
            await asyncio.wait_for(entered.wait(), 3)
            if with_reply:
                result = await manager.deliver(DeliveryRequest(
                    session_id=session_id, priority="p3", content="done", author_id="local",
                ), context=_context(session_id))
                assert result.state == "queued" and connection.hold is not None
            release.set()
            assert (await asyncio.wait_for(reset, 3))["ok"]
            if with_reply:
                await asyncio.wait_for(started.wait(), 3)
                assert received == ["done"]
                assert _row(engine, result.delivery_id)["state"] == "accepted"
                assert connection.frames.get_nowait() == {"type": "hold.resumed", "hold_id": hold_id}
            finish.set()
            if with_reply:
                assert await asyncio.wait_for(connection.frames.get(), 3) == {
                    "type": "hold.ended", "hold_id": hold_id, "reason": "round_finished",
                }
            else:
                assert connection.wait is not None and connection.frames.empty()
        finally:
            release.set()
            finish.set()
            if (entry := manager.in_flight.get(session_id)) is not None:
                await asyncio.wait_for(entry.task, 3)
            channel.holds.shutdown()
            await asyncio.gather(reset, return_exceptions=True)

    asyncio.run(run())


def test_content_p1_with_attachment_steers_the_active_turn(
    managers,
    tmp_path: Path,
    monkeypatch,
) -> None:
    from core import workbench_media
    from storage import media_service

    manager, _other, engine, _engine_b, _starts = managers
    turn_id, _ = asyncio.run(_activate(manager, text="active turn"))
    attachment = tmp_path / "priority-input.txt"
    attachment.write_text("priority attachment", encoding="utf-8")
    with engine.begin() as conn:
        token = media_service.register(
            conn,
            scope_id=None,
            session_id="ses_fsm",
            kind="file",
            source="user_upload",
            local_path=str(attachment),
            file_name=attachment.name,
            content_type="text/plain",
        )
    manager._steer = AsyncMock(return_value=steer_result(SteerOutcome.ACCEPTED))

    attachments = _record_read_threads(monkeypatch, workbench_media, "resolve_delivery_attachments")
    admitted = asyncio.run(
        manager.deliver(
            DeliveryRequest(
                session_id="ses_fsm",
                priority="p1",
                content="review this first",
                content_json={"attachments": [{"token": token}]},
            ),
            context=_context(),
        )
    )

    assert admitted.state == "accepted"
    assert admitted.turn_id == turn_id
    request = manager._steer.await_args.args[1]
    assert attachments and threading.get_ident() not in attachments
    assert request.text == "review this first"
    assert request.files[0].local_path == str(attachment)
    row = _row(engine, str(admitted.delivery_id))
    assert row["priority"] == "p1"
    assert row["state"] == "accepted"
    manager.controller.command_handler.handle_stop.assert_not_awaited()


@pytest.mark.parametrize("invalid", ["foreign_session", "revoked", "missing_file", "missing_token"])
def test_send_now_does_not_partially_steer_unavailable_attachments(managers, tmp_path, invalid):
    from storage import media_service

    manager, _other, engine, _engine_b, _starts = managers
    asyncio.run(_activate(manager))
    attachment = tmp_path / "图片.png"
    attachment.write_bytes(b"image bytes")
    with engine.begin() as conn:
        if invalid == "foreign_session":
            _seed_session(engine, "ses_foreign")
        token = media_service.register(
            conn,
            scope_id=None,
            session_id="ses_foreign" if invalid == "foreign_session" else "ses_fsm",
            kind="image",
            source="user_upload",
            local_path=str(attachment),
            file_name=attachment.name,
            content_type="image/png",
        )
        if invalid == "revoked":
            conn.execute(update(media_objects).where(media_objects.c.token == token).values(revoked_at="now"))
    if invalid == "missing_file":
        attachment.unlink()
    queued = asyncio.run(manager.deliver(
        DeliveryRequest(
            session_id="ses_fsm", priority="p3", content="must keep my image",
            content_json={"attachments": [{"token": "missing" if invalid == "missing_token" else token}]},
        ),
        context=_context(),
    ))
    manager._steer = AsyncMock(return_value=steer_result(SteerOutcome.ACCEPTED))

    result = asyncio.run(manager.send_now("ses_fsm", expected_delivery_id=queued.delivery_id))

    assert result["status"] == "queued"
    assert result["reason"] == "attachments_unavailable"
    manager._steer.assert_not_awaited()
    assert _row(engine, str(queued.delivery_id))["state"] == "queued"
    manager.controller.command_handler.handle_stop.assert_not_awaited()


@pytest.mark.parametrize('poll,settle_error,live', [(True, False, False), (False, False, False),
                                                    (False, True, False), (False, False, True)])
async def test_restart_settles_archived_opencode_start_only_without_poll(managers, poll, settle_error, live, caplog):
    """A crash between archive commit and Stop must not strand a lost start."""
    from core.controller import Controller
    from storage.models import runtime_records

    first, restarted, engine, _, starts = managers
    with engine.begin() as conn:
        conn.execute(agent_sessions.update().where(agent_sessions.c.id == 'ses_fsm').values(
            agent_backend='opencode', agent_name='opencode', agent_variant='opencode', native_session_id='oc-old',
        ))
    admitted = await first.deliver(DeliveryRequest(session_id='ses_fsm', priority='p3', content='old'), context=_context())
    with engine.begin() as conn:
        turn = delivery_store.get_turn(conn, admitted.turn_id)
        assert turn['backend'] == 'opencode'
        workbench_sessions_service.archive_session(conn, 'ses_fsm')
        if poll:
            conn.execute(runtime_records.insert().values(
                id='poll', record_type='active_poll', record_key='oc-old', payload_json='{}', created_at='2026', updated_at='2026',
            ))
    controller = Controller.__new__(Controller)
    controller.session_turns = restarted
    controller._recover_vibey_agent_runtime_state = AsyncMock()
    controller.scheduled_task_service = SimpleNamespace(recover_processing_requests=lambda: None)
    controller.runtime_work_supervisor = SimpleNamespace(activate=AsyncMock())
    controller._delivery_recovery_complete = asyncio.Event()
    if live:
        restarted._active_identity = lambda backend, sid, turn_id: (turn_id, 'runtime-id')
    if settle_error:
        restarted.fail_restored_backend_turn_async = AsyncMock(side_effect=RuntimeError('settle failed'))
    await controller._recover_runtime_owners()
    assert controller._delivery_recovery_complete.is_set()
    if settle_error:
        assert 'settle failed' in caplog.text
    with engine.begin() as conn:
        if poll or settle_error or live:
            with pytest.raises(workbench_sessions_service.RestoreError, match='archive_unfinished'):
                workbench_sessions_service.restore_session(conn, 'ses_fsm')
        else:
            assert workbench_sessions_service.restore_session(conn, 'ses_fsm')['status'] == 'active'
            assert delivery_store.get_delivery(conn, admitted.delivery_id)['state'] == 'retired'
    assert [text for _, text in starts] == ['old']


_DURABLE_RECOVERY_BACKENDS = {"vibey", "claude", "codex", "antigravity"}


@pytest.mark.parametrize("backend", sorted(_DURABLE_RECOVERY_BACKENDS))
async def test_archive_orphan_scan_leaves_durable_recovery_owners_alone(managers, backend):
    from core.controller import Controller
    from core.session_turns import _NON_RESTORABLE_RUNTIME_BACKENDS

    assert _NON_RESTORABLE_RUNTIME_BACKENDS == _DURABLE_RECOVERY_BACKENDS
    first, restarted, engine, _, _ = managers
    turn_id, _ = await _activate(first)
    with engine.begin() as conn:
        conn.execute(session_turns.update().where(session_turns.c.id == turn_id).values(backend=backend))
        workbench_sessions_service.archive_session(conn, 'ses_fsm')
    controller = Controller.__new__(Controller)
    controller.session_turns = restarted
    await controller._settle_archived_orphans()
    with engine.connect() as conn:
        assert delivery_store.get_turn(conn, turn_id)['state'] == 'active'


async def test_terminal_turn_with_uncertain_steer_still_blocks_restore(managers):
    manager, _, engine, _, _ = managers
    turn, _ = await _activate(manager)
    manager._steer = AsyncMock(return_value=steer_result(SteerOutcome.UNKNOWN, reason='evidence_unavailable'))
    result = await manager.deliver(DeliveryRequest(session_id='ses_fsm', priority='p1', content='unknown'), context=_context())
    with engine.begin() as conn:
        workbench_sessions_service.archive_session(conn, 'ses_fsm')
    manager._terminalize_durable_turn(turn, 'canceled', settled_by='stopped')
    with engine.begin() as conn:
        assert delivery_store.active_turn(conn, 'ses_fsm') is None
        assert delivery_store.get_delivery(conn, result.delivery_id)['state'] == 'reconciling_steer'
        with pytest.raises(workbench_sessions_service.RestoreError, match='archive_unfinished'):
            workbench_sessions_service.restore_session(conn, 'ses_fsm')


async def test_late_completion_cannot_stop_the_restored_chat(managers):
    manager, _, engine, _, starts = managers
    old, old_context = await _activate(manager)
    queued = await manager.deliver(DeliveryRequest(session_id="ses_fsm", priority="p3", content="obsolete"), context=_context())
    with engine.begin() as conn:
        archived = workbench_sessions_service.archive_session(conn, "ses_fsm")
        with pytest.raises(workbench_sessions_service.RestoreError, match="archive_unfinished"):
            workbench_sessions_service.restore_session(conn, "ses_fsm")
    assert archived["archive_turn_id"] == old
    assert _row(engine, queued.delivery_id)["state"] == "retired"
    manager._terminalize_durable_turn(old, "canceled", settled_by="stopped")
    with engine.begin() as conn:
        workbench_sessions_service.restore_session(conn, "ses_fsm")
    new, _ = await _activate(manager, text="new request")
    assert manager.on_native_terminal(old_context, outcome="completed") is None
    with engine.connect() as conn:
        assert delivery_store.active_turn(conn, "ses_fsm")["id"] == new
    manager.controller.command_handler.handle_stop.assert_not_awaited()
    assert [text for _, text in starts] == ["primary", "new request"]


def test_archive_keeps_unknown_and_materializes_late_positive_evidence(managers) -> None:
    first, restarted, engine, _engine_b, starts = managers

    async def ambiguous(_session_id, _context_value, text, **kwargs):
        starts.append((str(kwargs.get("logical_turn_id") or ""), text))
        raise OSError("unknown native start")

    first._run = ambiguous
    admitted = asyncio.run(
        first.deliver(
            DeliveryRequest(session_id="ses_fsm", priority="p3", content="may be written"),
            context=_context(),
        )
    )
    with engine.begin() as conn:
        workbench_sessions_service.archive_session(conn, "ses_fsm")
        with pytest.raises(workbench_sessions_service.RestoreError, match="archive_unfinished"):
            workbench_sessions_service.restore_session(conn, "ses_fsm")
    assert _row(engine, str(admitted.delivery_id))["state"] == "claimed"
    restarted._active_identity = lambda _b, _s, logical: (logical, f"native-{logical}")
    asyncio.run(restarted.recover_durable_delivery_state())

    row = _row(engine, str(admitted.delivery_id))
    assert row["state"] == "accepted"
    with engine.connect() as conn:
        message = conn.execute(select(messages).where(messages.c.id == row["id"])).mappings().one()
        session_status = conn.execute(
            select(agent_sessions.c.status, agent_sessions.c.agent_status).where(
                agent_sessions.c.id == "ses_fsm"
            )
        ).one()
    assert message["content_text"] == "may be written"
    assert session_status == ("archived", "idle")
    assert [text for _, text in starts] == ["may be written"]


@pytest.mark.parametrize('watch_report', [False, True])
def test_definitive_steer_refusal_after_archive_retires_without_start(managers, watch_report) -> None:
    manager, _other, engine, _engine_b, starts = managers
    delivery_id = delivery_store.new_delivery_id()
    run_id = "run-archived-steer-refused"

    async def run():
        turn_id, _ = await _activate(manager)
        entered = asyncio.Event()
        release = asyncio.Event()

        async def refused(_backend, _request):
            entered.set()
            await release.wait()
            return steer_result(SteerOutcome.REFUSED, reason="not_steerable")

        manager._steer = refused
        pending = asyncio.create_task(
            manager.deliver(
                DeliveryRequest(
                    session_id="ses_fsm",
                    priority="p1",
                    content="archived",
                    delivery_id=delivery_id,
                ),
                context=_context(),
            )
        )
        await entered.wait()
        with engine.begin() as conn:
            now = "2026-08-01T00:00:00Z"
            conn.execute(
                agent_runs.insert().values(
                    id=run_id,
                    definition_id=None,
                    run_type="agent_run",
                    status="running",
                    cancel_requested=0,
                    session_id="ses_fsm",
                    delivery_id=delivery_id,
                    created_at=now,
                    updated_at=now,
                    metadata_json=json.dumps({'watch_hook_outcome': 'failure_retry'}) if watch_report else '{}',
                )
            )
            if watch_report:
                conn.execute(update(agent_runs).where(agent_runs.c.id == run_id).values(run_type='watch'))
            workbench_sessions_service.archive_session(conn, "ses_fsm")
        release.set()
        return turn_id, await pending

    turn_id, result = asyncio.run(run())
    row = _row(engine, str(result.delivery_id))
    assert result.state == "retired"
    assert row["state"] == "retired"
    assert row["current_attempt_id"] is None
    assert [started for started, _ in starts] == [turn_id]
    with engine.connect() as conn:
        assert conn.execute(
            select(messages.c.id).where(messages.c.id == result.delivery_id)
        ).first() is None
        run_row = conn.execute(
            select(agent_runs.c.status, agent_runs.c.cancel_requested).where(
                agent_runs.c.id == run_id
            )
        ).one()
    assert run_row == (("failed", 0) if watch_report else ("canceled", 1))


def test_archive_retires_unstarted_successor_without_creating_message(managers) -> None:
    manager, _other, engine, _engine_b, _starts = managers

    async def run() -> tuple[str, str]:
        turn_id, context = await _activate(manager)
        holder = asyncio.create_task(asyncio.Event().wait())
        manager.in_flight["ses_fsm"] = Turn(
            task=holder,
            context=context,
            logical_turn_id=turn_id,
        )
        admitted = await manager.deliver(
            DeliveryRequest(session_id="ses_fsm", priority="p0", content="unstarted"),
            context=_context(),
        )
        holder.cancel()
        await asyncio.gather(holder, return_exceptions=True)
        return turn_id, str(admitted.delivery_id)

    turn_id, delivery_id = asyncio.run(run())
    with engine.begin() as conn:
        workbench_sessions_service.archive_session(conn, "ses_fsm")
    assert asyncio.run(manager.terminalize_turn(turn_id, outcome="canceled"))
    row = _row(engine, delivery_id)
    with engine.connect() as conn:
        successor = conn.execute(
            select(session_turns).where(session_turns.c.initial_delivery_id == delivery_id)
        ).mappings().one()
        message = conn.execute(select(messages.c.id).where(messages.c.id == delivery_id)).first()
    assert row["state"] == "retired"
    assert successor["terminal_outcome"] == "not_written"
    assert message is None


@pytest.mark.anyio
async def test_terminal_commit_publishes_replyless_inbox_settlement(
    managers,
    monkeypatch,
) -> None:
    manager, _other, engine, _engine_b, _starts = managers
    with engine.begin() as conn:
        conn.execute(
            messages.insert().values(
                id="msg_prior_result",
                scope_id=None,
                session_id="ses_fsm",
                platform="avibe",
                author="agent",
                type="result",
                source="agent",
                content_text="prior answer",
                content_json="{}",
                metadata_json="{}",
                created_at="2026-07-31T23:59:00Z",
                updated_at="2026-07-31T23:59:00Z",
            )
        )
    turn_id, context = await _activate(manager, text="silent request")
    done = asyncio.Event()
    manager.register_turn_sink(
        manager.controller._get_session_key(context),
        on_chunk=manager._noop_chunk,
        done_event=done,
        turn_token=turn_id,
        context=context,
    )
    published: list[tuple[str, dict]] = []
    monkeypatch.setattr(
        "core.inbox_events.bus.publish",
        lambda event, payload: published.append((event, payload)),
    )

    manager.on_terminal_result(context, is_error=False)
    done.set()
    manager.on_terminal_delivery_complete(context)
    for _ in range(4):
        await asyncio.sleep(0)

    updates = [payload for event, payload in published if event == "inbox.session.updated"]
    assert updates
    assert updates[-1]["session_id"] == "ses_fsm"
    assert updates[-1]["preview_text"] == "prior answer"
    with engine.connect() as conn:
        assert delivery_store.get_turn(conn, turn_id)["state"] == "terminal"


@pytest.mark.anyio
async def test_agent_initiated_continuation_materializes_as_hidden_turn_input(
    managers,
) -> None:
    """HFR-461: backend continuation keeps a hidden lifecycle input."""

    manager, _other, engine, _engine_b, _starts = managers
    manager.controller.config.language = "zh"
    context = _context()

    assert manager.register_agent_initiated_turn(context) is True
    with engine.connect() as conn:
        row = messages_service.get_message(conn, str(context.message_id))
        transcript = messages_service.list_session_messages(
            conn,
            session_id="ses_fsm",
            types=messages_service.TRANSCRIPT_TYPES,
        )
    assert row is not None
    assert row["type"] == "agent_initiated"
    assert row["text"] == "Agent 主动发起的续接"
    assert transcript["messages"] == []

    sink = manager.get_turn_sink(resolve_turn_sink_key(manager.controller, context))
    assert sink is not None
    manager.on_terminal_result(
        context,
        is_error=False,
        terminal_evidence={
            "result_text": "agent-initiated terminal body",
            "settles_run": True,
        },
    )
    holder = manager.in_flight["ses_fsm"].task
    sink["done_event"].set()
    await asyncio.wait_for(asyncio.gather(holder, return_exceptions=True), 5)
    with engine.connect() as conn:
        turn = delivery_store.get_turn(
            conn,
            str((context.platform_specific or {})["turn_token"]),
        )
    assert turn is not None
    assert _written_evidence(turn) == {
        "result_text": "agent-initiated terminal body",
        "settles_run": True,
    }


@pytest.mark.anyio
@pytest.mark.parametrize("backend", ["vibey", "claude", "codex", "opencode"])
@pytest.mark.parametrize("boundary", ["admission", "fifo", "admission_fifo", "dispatch"])
async def test_vibey_resume_delivery_is_retired_if_the_resolved_backend_changes(
    managers, monkeypatch, backend, boundary,
) -> None:
    """A hidden control Delivery may execute only on the resolved Vibey backend.

    Admission-only coverage missed later FIFO claims (including a new input
    driving the old queue) and routing rebuilt between claim and dispatch.
    At admission the request omits trusted fields: only the stored row owns them.
    """
    manager, _other, engine, _engine_b, starts = managers
    delivery_id = delivery_store.new_delivery_id()
    metadata = {
        delivery_store.VIBEY_RESUME_METADATA_KEY: True,
        delivery_store.VIBEY_SOURCE_TURN_METADATA_KEY: "source-turn",
    }

    def context(session_id):
        value = _context(session_id)
        with engine.connect() as conn:
            value.platform_specific["agent_session_target"]["agent_backend"] = conn.execute(
                select(agent_sessions.c.agent_backend).where(agent_sessions.c.id == session_id)
            ).scalar_one()
        return value

    manager.bind_context(context)
    with engine.begin() as conn:
        conn.execute(update(agent_sessions).where(agent_sessions.c.id == "ses_fsm").values(agent_backend="vibey"))
        delivery_store.insert_delivery(
            conn,
            delivery_id=delivery_id,
            session_id="ses_fsm",
            priority="p3",
            state="reserved",
            snapshot=delivery_store.message_snapshot(
                scope_id=None,
                session_id="ses_fsm",
                platform="avibe",
                author="harness",
                source="harness",
                message_type="agent_initiated",
                text="",
                metadata=metadata,
            ),
            dispatch_text="",
        )

    request = DeliveryRequest(
        session_id="ses_fsm", priority="p3", content="", has_content=False,
        delivery_id=delivery_id, admission_only=boundary in {"fifo", "admission_fifo"},
        **({"author": "harness", "source": "harness", "message_type": "agent_initiated", "metadata": metadata}
           if boundary != "admission" else {}),
    )
    start_persisted_turn = manager._start_persisted_turn
    if boundary == "dispatch":
        monkeypatch.setattr(manager, "_start_persisted_turn", AsyncMock(return_value=False))
    if boundary != "admission":
        queued = await manager.deliver(request, context=context("ses_fsm"))
        assert queued.state == ("claimed" if boundary == "dispatch" else "queued")
        assert starts == []
    with engine.begin() as conn:
        conn.execute(update(agent_sessions).where(agent_sessions.c.id == "ses_fsm").values(agent_backend=backend))
    if boundary == "admission":
        result = await manager.deliver(request, context=context("ses_fsm"))
        if backend != "vibey":
            assert result.reason == "backend_changed"
    elif boundary == "fifo":
        await manager.drain_delivery_queue("ses_fsm")
    elif boundary == "admission_fifo":
        await manager.deliver(DeliveryRequest(session_id="ses_fsm", priority="p3", content="新的用户任务"))
    else:
        monkeypatch.setattr(manager, "_start_persisted_turn", start_persisted_turn)
        await manager._start_persisted_turn(queued.turn_id)

    with engine.connect() as conn:
        stored = delivery_store.get_delivery(conn, delivery_id)
        assert stored["state"] == ("claimed" if backend == "vibey" else "retired")
    expected = [""] if backend == "vibey" else ["新的用户任务"] if boundary == "admission_fifo" else []
    assert [text for _turn, text in starts] == expected


@pytest.mark.anyio
async def test_failed_session_lifecycle_preserves_sampled_epoch(managers) -> None:

    manager, _other, _engine, _engine_b, _starts = managers
    sampled_snapshot = manager.snapshot_session_lifecycle("ses_fsm")

    async def lifecycle_operation() -> str:
        raise RuntimeError("reset failed")

    with pytest.raises(RuntimeError, match="reset failed"):
        await manager.run_session_lifecycle("ses_fsm", lifecycle_operation)

    admission = await manager.acquire_lifecycle_admission("ses_fsm")
    try:
        assert manager.session_lifecycle_snapshot_matches(
            "ses_fsm",
            sampled_snapshot,
        )
    finally:
        admission.release()


def test_hydrate_delivery_context_preserves_im_author_as_routing_identity(
    managers,
) -> None:
    """Hydrating an IM delivery keeps the outbound recipient on author_id.

    This is the guardrail that would have caught avibe-bot/avibe#1584: Memory
    identity must not replace MessageContext.user_id.
    """

    manager, _other, engine, _engine_b, _starts = managers
    author_id = "wxid_real_user"
    admitted = asyncio.run(
        manager.deliver(
            DeliveryRequest(
                session_id="ses_fsm",
                priority="p3",
                content="hello from wechat",
                platform="wechat",
                source="user",
                author="user",
                message_type="user",
                author_id=author_id,
                author_name="Ada",
                native_message_id="wc-msg-1",
                metadata={"_memory_user_id": "local"},
            ),
            context=_context(),
        )
    )
    delivery = _row(engine, str(admitted.delivery_id))
    context = MessageContext(
        user_id="workbench",
        channel_id=author_id,
        platform="wechat",
    )

    manager._hydrate_delivery_context(context, delivery)

    assert context.user_id == author_id
    assert context.platform_specific["message_metadata"] == {}


def test_wechat_outbound_send_uses_hydrated_author_id(managers) -> None:
    """Scenario: MESSAGE-DELIVERY-316.

    WeChat reply addresses the real platform user, never a Memory principal.
    """

    from modules.im.wechat import WeChatBot, WeChatConfig

    manager, _other, engine, _engine_b, _starts = managers
    author_id = "wxid_real_user"
    admitted = asyncio.run(
        manager.deliver(
            DeliveryRequest(
                session_id="ses_fsm",
                priority="p3",
                content="hello from wechat",
                platform="wechat",
                source="user",
                author="user",
                message_type="user",
                author_id=author_id,
                native_message_id="wc-msg-2",
            ),
            context=_context(),
        )
    )
    delivery = _row(engine, str(admitted.delivery_id))
    context = MessageContext(
        user_id=None,
        channel_id=author_id,
        platform="wechat",
        platform_specific={"context_token": "ctx-1"},
    )
    manager._hydrate_delivery_context(context, delivery)
    bot = WeChatBot(
        WeChatConfig(bot_token="token", base_url="https://ilinkai.weixin.qq.com")
    )

    with patch(
        "modules.im.wechat.wechat_api.send_message",
        new=AsyncMock(return_value={}),
    ) as mock_send:
        message_id = asyncio.run(bot.send_message(context, "reply"))

    to_user_id = mock_send.await_args.args[2]
    assert to_user_id == author_id
    assert to_user_id
    assert message_id


def test_persisted_start_does_not_acquire_lifecycle_admission(
    managers,
    monkeypatch,
) -> None:
    """Dispatch does not wait on lifecycle admission."""

    manager, _other, _engine, _engine_b, _starts = managers
    acquired = False
    original_acquire = manager.acquire_lifecycle_admission

    async def track_acquire(raw_session_id):
        nonlocal acquired
        acquired = True
        return await original_acquire(raw_session_id)

    monkeypatch.setattr(manager, "acquire_lifecycle_admission", track_acquire)
    asyncio.run(
        manager.deliver(
            DeliveryRequest(
                session_id="ses_fsm",
                priority="p3",
                content="do not fence dispatch",
            ),
            context=_context(),
        )
    )

    assert acquired is False
    assert "ses_fsm" not in manager._session_lifecycle_states


@pytest.mark.parametrize("marker,expected", [
    (None, "unknown"), (False, "unknown"), ("true", "unknown"),
    (1, "unknown"), ({}, "unknown"), (True, "original"),
])
def test_legacy_delivery_kind_requires_positive_original_evidence(managers, marker, expected):
    manager, _other, _engine, _engine_b, _starts = managers
    metadata = {} if marker is None else {"_memory_ordinary_text": marker}
    snapshot = delivery_store.message_snapshot(
        scope_id=None, session_id="ses_fsm", platform="avibe", author="user",
        source="user", text="legacy input", author_id="local",
    )
    snapshot.pop("message_kind")
    snapshot["metadata_json"] = json.dumps(metadata)
    delivery = {"id": "legacy-kind", "session_id": "ses_fsm", "message_id": None,
                "snapshot_json": json.dumps(snapshot)}
    assert delivery_store.delivery_payload(delivery)["message_kind"] == expected
    context = _context()
    manager._hydrate_delivery_context(context, delivery)
    assert context.is_original_human_text is (expected == "original")
    original = {**snapshot, "message_kind": "original", "metadata_json": "{}"}
    if expected == "unknown":
        assert delivery_store.message_merge_identity(snapshot) != delivery_store.message_merge_identity(original)


@pytest.mark.parametrize("legacy_users,authors,resources,expected_size,expected_user", [
    (("alice", "bob"), (None, None), (None, None), 1, "alice"),
    (("alice", " alice "), (None, None), (None, None), 2, "alice"),
    (("old-a", "old-b"), ("current", "current"), (None, None), 2, "current"),
    (("old", "old"), ("alice", "bob"), (None, None), 1, "alice"),
    (("old", "old"), ("current", "current"), ({"sub": "a"}, {"sub": "b"}), 1, "current"),
])
def test_legacy_effective_author_survives_queue_collect_merge_hydrate(
    managers, legacy_users, authors, resources, expected_size, expected_user,
):
    manager, _other, engine, _engine_b, _starts = managers
    ids = []
    with engine.begin() as conn:
        for index, (legacy_user, author, resource) in enumerate(zip(legacy_users, authors, resources)):
            snapshot = delivery_store.message_snapshot(
                scope_id=None, session_id="ses_fsm", platform="avibe", author="user",
                source="user", author_id=author, text=f"原始 input {index}",
            )
            snapshot.pop("message_kind")
            snapshot["metadata_json"] = json.dumps({
                "_memory_user_id": legacy_user, "_memory_ordinary_text": True,
                **({"resource_user_context": resource} if resource else {}),
            })
            delivery_id = delivery_store.new_delivery_id()
            ids.append(delivery_id)
            delivery_store.insert_delivery(
                conn, delivery_id=delivery_id, session_id="ses_fsm", priority="p3",
                state="queued", snapshot=snapshot, dispatch_text=f"原始 input {index}",
                now=f"2026-09-22T00:00:0{index}+00:00",
            )
        projected = delivery_store.list_queued(conn, "ses_fsm")
    raw = [_row(engine, delivery_id) for delivery_id in ids]
    before = [row["snapshot_json"] for row in raw]
    segment = _collect_delivery_segment(projected)
    assert len(segment) == expected_size
    merged = delivery_store._merged_initial_snapshot(raw[:expected_size])
    if expected_size == 1:
        with pytest.raises(RuntimeError, match="incompatible Message identities"):
            delivery_store._merged_initial_snapshot(raw)
    assert merged["content_text"] == "\n".join(f"原始 input {i}" for i in range(expected_size))
    context = _context()
    manager._hydrate_delivery_context(context, {**raw[0], "snapshot_json": json.dumps(merged)})
    assert context.user_id == expected_user
    assert context.platform_specific["author_id"] == expected_user
    if expected_size == 1:
        second = _context()
        manager._hydrate_delivery_context(second, raw[1])
        assert second.user_id == (authors[1] or legacy_users[1].strip())
    assert [row["snapshot_json"] for row in raw] == before
    assert [_row(engine, delivery_id)["snapshot_json"] for delivery_id in ids] == before
    for row in projected:
        public = delivery_store.public_delivery_payload(row)
        assert "_memory_user_id" not in public["metadata"]
        assert "resource_user_context" not in public["metadata"]


def test_startup_recovery_reads_growing_tables_only_through_index_seeks(tmp_path: Path, sqlite_db_factory) -> None:
    """#2706: durable-delivery recovery runs on the controller loop at every start, before producers are admitted.
    ``agent_runs``, ``session_turns`` and ``message_deliveries`` grow with every Turn ever run, and ``agent_sessions``
    with every Session kept; a read of their history held the loop at start. Every statement recovery issues must reach them by an index seek, or by walking a
    partial index that holds only live rows -- never by scanning the table or a full index."""

    from sqlalchemy import event

    db_path = sqlite_db_factory(tmp_path / "recovery.sqlite")
    engine = create_sqlite_engine(db_path)
    _seed_session(engine)
    manager = SessionTurnManager(_Controller(), build_context=_context)
    manager._engine = engine
    # Include the terminal-Run proof probes, not just discovery on an empty queue.
    delivery_id = delivery_store.new_delivery_id()
    _insert_queued_delivery_with_run(
        engine, delivery_id=delivery_id, text="recover", now="2026-08-01T00:00:01Z", run_id="run", run_status="failed",
    )
    with engine.begin() as conn:
        delivery_store.claim_start_batch(
            conn, turn_id=delivery_store.new_turn_id(), session_id="ses_fsm", backend="codex",
            deliveries=[delivery_store.get_delivery(conn, delivery_id)], dispatch_text="recover",
        )
    statements: list[tuple[str, object]] = []

    def capture(_conn, _cursor, statement, parameters, _context, _executemany):
        if statement.lstrip().upper().startswith(("SELECT", "UPDATE", "WITH")):
            statements.append((statement, parameters))

    event.listen(engine, "before_cursor_execute", capture)
    try:
        asyncio.run(manager.recover_durable_delivery_state())
    finally:
        event.remove(engine, "before_cursor_execute", capture)
        engine.dispose()

    growing = ("agent_runs", "session_turns", "message_deliveries", "agent_sessions", "agent_events", "session_turn_replies", "messages")
    live_only_indexes = {
        "uq_session_turns_live_session",
        "uq_session_turns_waiting_successor",
        "ix_message_deliveries_session_order",
    }
    scans: list[str] = []
    with closing(sqlite3.connect(db_path)) as raw:
        for statement, parameters in statements:
            for row in raw.execute("EXPLAIN QUERY PLAN " + statement, parameters):
                detail = str(row[-1])
                words = detail.split()
                if detail.startswith("SCAN ") and words[1] in growing and words[-1] not in live_only_indexes:
                    scans.append(f"{detail}  <-  {' '.join(statement.split())}")
    assert any("FROM agent_events" in statement for statement, _ in statements), "missing execution evidence probe"
    assert not scans, "startup recovery scans a growing table:\n" + "\n".join(scans)


@pytest.mark.anyio
async def test_unlinked_turn_end_never_enters_successor_write_transaction(managers, monkeypatch):
    manager, *_ = managers
    turn_id, _ = await _activate(manager)
    monkeypatch.setattr(manager, "_runtime_start_owner", Mock(side_effect=AssertionError("looked for a replacement")))
    assert await manager._resume_linked_control_successor("ses_fsm", turn_id) is None


def test_outage_summary_probe_seeks_pending_keys(managers):
    """A quiet scheduler tick must not scan the history of completed episodes."""
    from sqlalchemy import event

    manager, _, engine, *_ = managers
    plans = []

    def explain(_conn, cursor, statement, parameters, *_):
        plans.extend(row[3] for row in cursor.execute("EXPLAIN QUERY PLAN " + statement, parameters))

    event.listen(engine, "before_cursor_execute", explain)
    try:
        assert not manager.has_pending_outage_action_summaries()
    finally:
        event.remove(engine, "before_cursor_execute", explain)
    assert any("SEARCH state_meta" in plan and "key>? AND key<?" in plan for plan in plans), plans


def test_outage_trial_scan_releases_pooled_wal_snapshot(managers):
    """HFR-501: overlapping trials must not poison the next unrelated writer."""
    from storage.agent_session_rows import reserve_write_lock

    _, _, pool, other, _ = managers
    _seed_session(pool, "ses_peer")
    with pool.begin() as conn:
        assert conn.exec_driver_sql("PRAGMA journal_mode").scalar_one() == "wal"
        for session in ("ses_fsm", "ses_peer"):
            turn = f"trial-{session}"
            row = delivery_store.enqueue_queued(conn, scope_id=None, session_id=session, text="trial")
            row = delivery_store.cas_delivery(
                conn, row["id"], expected_version=row["version"], expected_states=("queued",), values={},
                history_event={"kind": "outage_trial", "turn_id": turn, "episode": "episode"},
            )
            delivery_store.claim_start_batch(
                conn, turn_id=turn, session_id=session, backend="codex", deliveries=[row], dispatch_text="trial",
            )

    # Hold the window before cyclic GC can rescue an unfinished MappingResult.
    was_enabled = gc.isenabled()
    gc.disable()
    try:
        with pool.connect() as reader:
            raw = reader.connection.driver_connection
            assert delivery_store.outage_episode_has_live_trial(reader, "episode")
        with other.begin() as writer:
            assert writer.connection.driver_connection is not raw
            writer.execute(agent_sessions.update().values(title="changed"))
        with pool.begin() as borrower:
            assert borrower.connection.driver_connection is raw
            reserve_write_lock(borrower)  # Would fail immediately with SQLITE_BUSY_SNAPSHOT (517).
    finally:
        if was_enabled:
            gc.enable()


def test_outage_episode_reads_only_live_turns(managers):
    """Terminal closure must seek the episode outbox and inspect only live work, without sorting it."""
    from sqlalchemy import event

    manager, _, engine, *_ = managers
    plans = []

    def explain(_conn, cursor, statement, parameters, *_):
        plans.extend(r[3] for r in cursor.execute("EXPLAIN QUERY PLAN " + statement, parameters))

    with engine.connect() as conn:
        event.listen(conn, "before_cursor_execute", explain)
        manager._close_recovered_outage(conn, {"episode": "closed-episode", "route": ["codex", "model"]})

    assert any("SEARCH state_meta" in detail and "key>? AND key<?" in detail for detail in plans), plans
    assert any("SEARCH message_deliveries" in detail and "state=?" in detail for detail in plans), plans
    assert not any("TEMP B-TREE" in detail for detail in plans), plans

    assert any("session_turns" in detail and "uq_session_turns_live_session" in detail for detail in plans), plans
    assert any("SEARCH message_deliveries" in detail and "id=?" in detail for detail in plans), plans
    assert not any(detail in {"SCAN session_turns", "SCAN message_deliveries"} for detail in plans), plans


def test_turn_end_probes_seek_only_live_rows_in_fifo_order(managers):
    """A negative head/owner check must not read a Session's terminal history."""
    from sqlalchemy import event

    _, _, engine, *_ = managers
    plans = []

    def explain(_conn, cursor, statement, parameters, *_):
        if "sqlite_schema" not in statement:  # the FIFO index check is not a probe
            plans.append([r[3] for r in cursor.execute("EXPLAIN QUERY PLAN " + statement, parameters)])

    with engine.connect() as conn:
        event.listen(conn, "before_cursor_execute", explain)
        for probe in (
            delivery_store.ordering_head,
            lambda c, s: delivery_store.ordering_head(c, s, include_claimable=False),
            delivery_store.claimable_fifo_head,
            delivery_store.claimable_fifo_prefix,
            delivery_store.active_turn,
        ):
            assert not probe(conn, "ses_fsm")

    assert len(plans) == 5
    for details, index in zip(plans, ["ix_message_deliveries_session_order"] * 4 + ["uq_session_turns_live_session"]):
        assert any("SEARCH" in d and f"{index} (session_id=?)" in d for d in details), details
        assert not any("TEMP B-TREE" in d for d in details), details


@pytest.mark.parametrize(
    "released_ddl",
    [
        None,  # the model's spelling, from create_all
        "CREATE INDEX ix_message_deliveries_session_order ON message_deliveries (session_id, submitted_at, id) "
        "WHERE state in ('reserved','queued','claimed','pending_steer','steering','reconciling_steer')",
    ],
    ids=["model_ddl", "migration_0044_ddl"],
)
def test_fifo_probes_keep_the_ordered_index_when_statistics_favor_session_state(managers, released_ddl):
    """Planner statistics must not turn a FIFO head probe into a sort of every live row."""
    from sqlalchemy import event

    _, _, engine, *_ = managers
    with engine.begin() as conn:
        if released_ddl:
            conn.exec_driver_sql("DROP INDEX ix_message_deliveries_session_order")
            conn.exec_driver_sql(released_ddl)
        conn.exec_driver_sql("ANALYZE")
        conn.exec_driver_sql("DELETE FROM sqlite_stat1 WHERE tbl = 'message_deliveries'")
        conn.exec_driver_sql(
            "INSERT INTO sqlite_stat1 (tbl, idx, stat) VALUES "
            "('message_deliveries', 'ix_message_deliveries_session_state', '1000000 100000 2 1 1'), "
            "('message_deliveries', 'ix_message_deliveries_session_order', '1000000 100000 1 1')"
        )
    engine.dispose()  # reconnect so the planner loads the statistics
    plans = []

    def explain(_conn, cursor, statement, parameters, *_):
        if "sqlite_schema" not in statement:  # the FIFO index check is not a probe
            plans.append([r[3] for r in cursor.execute("EXPLAIN QUERY PLAN " + statement, parameters)])

    with engine.connect() as conn:
        event.listen(conn, "before_cursor_execute", explain)
        for probe in (
            delivery_store.ordering_head,
            lambda c, s: delivery_store.ordering_head(c, s, include_claimable=False),
            delivery_store.claimable_fifo_prefix,
        ):
            assert not probe(conn, "ses_fsm")

    assert len(plans) == 3
    for details in plans:
        assert any("ix_message_deliveries_session_order (session_id=?)" in d for d in details), details
        assert not any("TEMP B-TREE" in d for d in details), details


@pytest.mark.parametrize(
    "replacement",
    [
        None,
        "CREATE INDEX ix_message_deliveries_session_order ON message_deliveries "
        "(session_id, submitted_at, id) WHERE state = 'reserved'",
        "CREATE INDEX ix_message_deliveries_session_order ON message_deliveries (session_id, submitted_at, id) "
        "WHERE state in ('reserved', 'Queued', 'claimed', 'pending_steer', 'steering', 'reconciling_steer')",
        "CREATE INDEX ix_message_deliveries_session_order ON message_deliveries (submitted_at, id)",
        "CREATE INDEX ix_message_deliveries_session_order ON message_deliveries (session_id, submitted_at, id)",
    ],
    ids=["dropped", "same_name_other_predicate", "same_name_other_literal", "same_name_other_keys", "same_name_full"],
)
def test_fifo_probes_read_an_admitted_layout_without_the_released_fifo_index(managers, replacement):
    """A newer schema may drop or redefine the optional index; the probe must still answer."""
    _, _, engine, *_ = managers
    first, second = delivery_store.new_delivery_id(), delivery_store.new_delivery_id()
    _insert_queued_delivery_with_run(engine, delivery_id=first, text="one", now="2026-11-28T00:00:00+00:00")
    _insert_queued_delivery_with_run(engine, delivery_id=second, text="two", now="2026-11-28T00:00:01+00:00")
    with engine.begin() as conn:
        conn.exec_driver_sql("DROP INDEX ix_message_deliveries_session_order")
        if replacement:
            conn.exec_driver_sql(replacement)
    from sqlalchemy import event

    plans = []

    def explain(_conn, cursor, statement, parameters, *_):
        if "FROM message_deliveries" in statement:
            plans.append((" ".join(r[3] for r in cursor.execute("EXPLAIN QUERY PLAN " + statement, parameters)), statement))

    with engine.connect() as conn:
        event.listen(conn, "before_cursor_execute", explain)
        assert delivery_store.ordering_head(conn, "ses_fsm")["id"] == first
        assert delivery_store.claimable_fifo_head(conn, "ses_fsm")["id"] == first
        assert [row["id"] for row in delivery_store.claimable_fifo_prefix(conn, "ses_fsm")] == [first, second]
    # Unpinned on every layout: a session seek, never a scan. Two indexes hold state and session as equals.
    assert plans and all("SCAN " not in plan and ("(session_id=?" in plan or "(state=? AND session_id=?" in plan)
                         and "INDEXED BY" not in statement for plan, statement in plans), plans
    # The refused pinned statement leaves an open write transaction usable.
    with engine.begin() as conn:
        conn.exec_driver_sql("UPDATE message_deliveries SET dispatch_text = 'edited' WHERE id = ?", (second,))
        assert delivery_store.ordering_head(conn, "ses_fsm")["id"] == first
        conn.exec_driver_sql("UPDATE message_deliveries SET dispatch_text = 'after' WHERE id = ?", (first,))
    with engine.connect() as conn:
        texts = dict(conn.exec_driver_sql("SELECT id, dispatch_text FROM message_deliveries").all())
    assert (texts[first], texts[second]) == ("after", "edited")


def test_control_predecessor_lookup_seeks_both_link_ids(managers):
    _, _, engine, *_ = managers
    with engine.connect() as conn:
        plan = conn.exec_driver_sql(
            "EXPLAIN QUERY PLAN SELECT id FROM session_turns WHERE control_successor_turn_id=? "
            "AND control_successor_delivery_id=? LIMIT 2", ("turn", "delivery"),
        ).all()
    assert any("SEARCH" in row[-1] and "control_successor_turn_id=? AND control_successor_delivery_id=?" in row[-1] for row in plan)


@pytest.mark.anyio
async def test_resultless_terminal_run_settlement_lands_off_loop_before_completion(
    managers, monkeypatch,
):
    """The resultless B tail is a second writer, not covered by its zero-wait BEGIN."""
    from core.scheduled_tasks import ScheduledTaskService, ScheduledTaskStore, TaskExecutionStore
    from storage.background import SQLiteBackgroundTaskStore

    manager, _other, engine, engine_b, _starts = managers
    run_store = SQLiteBackgroundTaskStore(Path(str(engine.url.database)))
    requests = TaskExecutionStore(root=Path(str(engine.url.database)).parent / "unused")
    requests._sqlite = run_store
    definitions = ScheduledTaskStore(path=Path(str(engine.url.database)).parent / "unused.json")
    definitions._sqlite = run_store
    service = ScheduledTaskService(controller=manager.controller, store=definitions, request_store=requests)
    manager.controller.scheduled_task_service = service
    definition = definitions.add_task(
        session_id="ses_fsm", session_key="", prompt="primary", schedule_type="at",
        run_at="2030-08-01T00:00:00+00:00", timezone_name="UTC",
    )
    request = requests.enqueue_task_run(
        definition.id, source_kind="scheduler", task=definition,
        expected_run_at=definition.run_at, expected_timezone=definition.timezone,
        expected_job_id="resultless-job",
    )
    assert request is not None
    definitions.load()
    service.scheduler.add_job(lambda: None, "date", run_date=definition.run_at, id="resultless-job")
    service._job_ids[definition.id] = "resultless-job"
    turn_id, _context_value = await _activate(manager)
    with engine.begin() as conn:
        initial = delivery_store.initial_deliveries_for_turn(conn, turn_id)[0]
        conn.execute(update(agent_sessions).where(agent_sessions.c.id == "ses_fsm").values(agent_status="running"))
        conn.execute(update(agent_runs).where(agent_runs.c.id == request.id).values(
            status="running", delivery_id=initial["id"],
        ))
    worker_entered = asyncio.Event()
    loop = asyncio.get_running_loop()
    loop_thread = threading.get_ident()
    original_settle = manager._settle_agent_run_ids_from_terminal_turn
    original_retire = service._retire_one_shot_job
    retirement_threads = []
    events = []

    def retire(task_id):
        retirement_threads.append(threading.get_ident())
        return original_retire(task_id)

    monkeypatch.setattr(service, "_retire_one_shot_job", retire)

    def settle(*args, **kwargs):
        assert threading.get_ident() != loop_thread
        loop.call_soon_threadsafe(worker_entered.set)
        return original_settle(*args, **kwargs)

    monkeypatch.setattr(manager, "_settle_agent_run_ids_from_terminal_turn", settle)
    monkeypatch.setattr("core.inbox_events.bus.publish", lambda event, _payload: events.append(event))
    try:
        manager._finish_durable_terminal_result(
            "ses_fsm", turn_id, is_error=True, settled_by=SETTLED_BY_STOPPED,
            terminal_evidence={"settles_run": False, "result_text": ""},
        )
        pending = manager._pending_terminals[turn_id]
        with engine_b.connect() as blocker:
            blocker.exec_driver_sql("BEGIN IMMEDIATE")
            await asyncio.wait_for(worker_entered.wait(), 5)
            assert not pending.task.done()
            assert "session.status" not in events
            with engine.connect() as conn:
                assert conn.execute(select(agent_runs.c.status).where(agent_runs.c.id == request.id)).scalar_one() == "running"
            pending.task.cancel()  # An owned store step still has to land.
            blocker.rollback()
            await asyncio.wait_for(pending.task, 5)
        with engine.connect() as conn:
            assert conn.execute(select(agent_runs.c.status).where(agent_runs.c.id == request.id)).scalar_one() == "canceled"
            assert delivery_store.get_turn(conn, turn_id)["terminal_outcome"] == "canceled"
        assert events.count("session.status") == 1
        assert retirement_threads == [loop_thread]
        assert service.scheduler.get_job("resultless-job") is None
        assert definition.id not in service._job_ids
        assert not manager._pending_terminals
    finally:
        run_store.close()


@pytest.mark.anyio
@pytest.mark.parametrize("gate", ["start", "drain", "linked"])
async def test_recovery_redrives_a_failed_post_commit_terminal_tail(managers, monkeypatch, gate):
    """A retained committed tail must recover without a new user admission.

    Existing contention cases never fail after the transaction has selected a
    successor; a failed executor admission used to leave that successor fenced forever.
    """
    manager, _other, engine, _engine_b, starts = managers
    turn_id, context = await _activate(manager)
    queued = await manager.deliver(
        DeliveryRequest(session_id="ses_fsm", priority="p3", content="next"), context=_context(),
    )
    with engine.begin() as conn:
        initial = delivery_store.initial_deliveries_for_turn(conn, turn_id)[0]
        conn.execute(agent_runs.insert().values(
            id="tail-run", run_type="agent_run", status="running", cancel_requested=0,
            session_id="ses_fsm", delivery_id=initial["id"], metadata_json="{}",
            created_at="2026-08-01T00:00:00Z", updated_at="2026-08-01T00:00:00Z",
        ))
    original = manager._run_off_loop
    attempts = []

    async def worker(operation):
        attempts.append(operation)
        if len(attempts) == 1:
            raise RuntimeError("executor temporarily unavailable")
        return await original(operation)

    publication_attempts = []
    publish_terminal = manager._publish_terminal_inbox_update

    def publish(session_id):
        publication_attempts.append(session_id)
        return publish_terminal(session_id)

    monkeypatch.setattr(manager, "_run_off_loop", worker)
    monkeypatch.setattr(manager, "_publish_terminal_inbox_update", publish)
    manager._finish_durable_terminal_result(
        "ses_fsm", turn_id, is_error=True, settled_by=SETTLED_BY_STOPPED,
        terminal_evidence={"settles_run": False, "result_text": ""},
    )
    pending = manager._pending_terminals[turn_id]
    first = pending.task
    assert (await first)["defer_queue_resume"]
    assert pending.result["changed"] and not publication_attempts
    with engine.connect() as conn:
        successor = delivery_store.get_delivery(conn, str(queued.delivery_id))["turn_id"]
    if gate == "start":
        assert not await manager._start_persisted_turn(successor)
    elif gate == "drain":
        assert not await manager.drain_delivery_queue("ses_fsm")
    else:
        assert not await manager._resume_linked_control_successor("ses_fsm", turn_id)
    assert pending.task is not first, "recovery left a failed completion permanently fenced"
    await asyncio.wait_for(pending.task, 5)
    # The completion owns the resume; yield to that real continuation once.
    await asyncio.sleep(0)
    assert not manager._pending_terminals
    assert len(attempts) == 2
    assert publication_attempts == ["ses_fsm"]
    assert [text for _, text in starts] == ["primary", "next"]


@pytest.mark.anyio
@pytest.mark.parametrize("admission", ["p1", "stop"])
async def test_admission_joins_delivered_terminal_instead_of_the_ended_native(
    managers, monkeypatch, admission,
):
    """An asynchronously pending B must not expose the ended native to P1/P0."""
    manager, _other, engine, engine_b, starts = managers
    turn_id, context = await _activate(manager)
    manager._steer = AsyncMock(side_effect=AssertionError("steered into ended native"))
    joining = asyncio.Event()
    original_join = manager._join_session_terminal

    async def join(session_id):
        joining.set()
        await original_join(session_id)

    monkeypatch.setattr(manager, "_join_session_terminal", join)
    manager.on_terminal_result(context, is_error=False, terminal_evidence={"result_text": "answer", "settles_run": True})
    with engine_b.connect() as blocker:
        blocker.exec_driver_sql("BEGIN IMMEDIATE")
        manager.on_terminal_delivery_complete(context)
        operation = asyncio.create_task(
            manager.deliver(DeliveryRequest(session_id="ses_fsm", priority="p1", content="new input"), context=_context())
            if admission == "p1" else manager.cancel("ses_fsm")
        )
        await asyncio.wait_for(joining.wait(), 5)
        assert not operation.done()
        manager._steer.assert_not_awaited()
        manager.controller.command_handler.handle_stop.assert_not_awaited()
        blocker.rollback()
        result = await asyncio.wait_for(operation, 5)
    with engine.connect() as conn:
        assert delivery_store.get_turn(conn, turn_id)["state"] == "terminal"
    if admission == "p1":
        assert result.state == "claimed" and result.turn_id != turn_id
        assert [text for _, text in starts] == ["primary", "new input"]
    else:
        assert result["code"] == "not_in_flight"
        assert [text for _, text in starts] == ["primary"]


@pytest.mark.usefixtures("the_old_way")
@pytest.mark.anyio
@pytest.mark.parametrize("competitor", ["native", "absent_start", "refresh", "shutdown"])
async def test_pending_terminal_evidence_survives_timeout_and_competing_terminalizer(
    managers, monkeypatch, competitor,
):
    """The retry deadline bounds waiting, not ownership of the delivered evidence."""
    manager, _other, engine, engine_b, _starts = managers
    turn_id, context = await _activate(manager)
    queued = await manager.deliver(
        DeliveryRequest(session_id="ses_fsm", priority="p3", content="next"), context=_context(),
    )
    monkeypatch.setattr(manager, "TERMINAL_WRITE_RETRY_SECONDS", 0)
    evidence = {"result_text": "first evidence", "settles_run": True}
    manager.on_terminal_result(context, is_error=False, terminal_evidence=evidence)
    with engine_b.connect() as blocker:
        blocker.exec_driver_sql("BEGIN IMMEDIATE")
        manager.on_terminal_delivery_complete(context)
        pending = manager._pending_terminals[turn_id]
        assert (await pending.task)["defer_queue_resume"] is True
        assert manager._pending_terminals[turn_id] is pending
        blocker.rollback()
    if competitor == "native":
        resume = manager.on_native_terminal(context, outcome="failed")
        if resume is not None:
            await resume
    elif competitor == "absent_start":
        with engine.connect() as conn:
            attempt_id = delivery_store.get_turn(conn, turn_id)["start_attempt_id"]
        assert attempt_id
        assert not await manager.reconcile_start_attempt_not_written(turn_id, attempt_id, backend="codex")
    elif competitor == "refresh":
        await manager.release_for_backend_refresh(backend="codex", base_session_ids={"ses_fsm"})
    else:
        await manager.release_for_service_shutdown()
    if turn_id in manager._pending_terminals:
        await manager._pending_terminals[turn_id].task
    with engine.connect() as conn:
        turn = delivery_store.get_turn(conn, turn_id)
        successor = delivery_store.get_delivery(conn, str(queued.delivery_id))
    assert turn["state"] == "terminal" and turn["terminal_outcome"] == "completed"
    assert turn["terminal_evidence_kind"] == "terminal_result"
    assert _written_evidence(turn) == evidence
    assert successor["state"] == ("queued" if competitor == "shutdown" else "claimed")
    assert not manager._pending_terminals


@pytest.mark.anyio
async def test_refresh_does_not_relabel_delivered_evidence_after_retry_expiry(managers, monkeypatch):
    """An expired pending write still decides the projected Turn's outcome.

    Existing refresh cases release SQLite before the join finishes, so they cannot
    catch a spurious refresh notice when the sink is gone but B is still pending.
    """
    from core.session_turns import Turn

    manager, _other, engine, engine_b, _starts = managers
    turn_id, context = await _activate(manager)
    monkeypatch.setattr(manager, "TERMINAL_WRITE_RETRY_SECONDS", 0)
    notices = Mock()
    monkeypatch.setattr(manager, "_notify_backend_refresh", notices)
    entered = asyncio.Event()
    with engine_b.connect() as blocker:
        async def projected_runner():
            entered.set()
            try:
                await asyncio.Event().wait()
            finally:
                # Release only after refresh has chosen whether it owns the
                # outcome, not during its bounded pending-completion join.
                blocker.rollback()

        task = asyncio.create_task(projected_runner())
        projected = Turn(task=task, context=context, started_at="2026-08-01T00:00:00Z", logical_turn_id=turn_id)
        manager.in_flight["ses_fsm"] = projected
        await entered.wait()
        blocker.exec_driver_sql("BEGIN IMMEDIATE")
        manager.on_terminal_result(context, is_error=False, terminal_evidence={"result_text": "delivered"})
        manager.on_terminal_delivery_complete(context)
        pending = manager._pending_terminals[turn_id]
        assert (await pending.task)["defer_queue_resume"]
        assert not manager._turn_outcome_decided(projected)
        try:
            await manager.release_for_backend_refresh(backend="codex", base_session_ids={"ses_fsm"})
            await pending.task
        finally:
            blocker.rollback()
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            manager.in_flight.pop("ses_fsm", None)
    assert projected.cancel_settled_by is None
    notices.assert_not_called()
    with engine.connect() as conn:
        assert delivery_store.get_turn(conn, turn_id)["terminal_evidence_kind"] == "terminal_result"
    assert not manager._pending_terminals


@pytest.mark.anyio
async def test_terminal_retry_rechecks_retired_generation_without_holding_its_boundary(
    managers, caplog,
):
    """Retirement between zero-wait attempts leaves the successor unpromoted."""
    manager, _other, engine, engine_b, starts = managers
    turn_id, context = await _activate(manager)
    queued = await manager.deliver(
        DeliveryRequest(session_id="ses_fsm", priority="p3", content="next"), context=_context(),
    )
    registry = RuntimeActivationRegistry()
    registry.bind_loop_thread()
    identity = registry.attach("codex", "exact-generation")
    manager.controller.agent_service.activation_registry = registry
    manager.controller.agent_service.runtime_activation_identity_for_session_binding = (
        lambda *_args, **_kwargs: RuntimeActivationResolution(authoritative=True, identity=identity)
    )
    manager.on_terminal_result(context, is_error=False, terminal_evidence={"result_text": "answer"})
    with engine_b.connect() as blocker:
        blocker.exec_driver_sql("BEGIN IMMEDIATE")
        manager.on_terminal_delivery_complete(context)
        pending = manager._pending_terminals[turn_id]
        assert registry.retire_if_current(identity, lambda: True)
        blocker.rollback()
        await asyncio.wait_for(pending.task, 5)
    with engine.connect() as conn:
        assert delivery_store.get_turn(conn, turn_id)["terminal_evidence_kind"] == "terminal_result"
        assert delivery_store.get_delivery(conn, str(queued.delivery_id))["state"] == "queued"
    assert [text for _, text in starts] == ["primary"]
    assert "off the controller loop" not in caplog.text
    assert not manager._pending_terminals


def _hold_terminal_probe_writer(db_path, channel) -> None:
    """An independent process releases its writer after a loop tick or watchdog."""
    try:
        with closing(sqlite3.connect(db_path)) as connection:
            connection.execute("BEGIN IMMEDIATE")
            channel.send("writer_held")
            # This is only a deadlock escape on the unfixed baseline, not a
            # sleep used to arrange a race. The parent cannot request the tick
            # before receiving writer_held.
            tick_before_release = channel.poll(2) and channel.recv() == "loop_tick"
            connection.rollback()
            channel.send(bool(tick_before_release))
            # Keep the pipe open for the late tick on the unfixed baseline.
            # The parent acknowledges the observation before joining us.
            while channel.poll(10):
                if channel.recv() == "probe_complete":
                    break
            else:
                raise RuntimeError("parent never acknowledged the writer probe")
    finally:
        channel.close()


@pytest.mark.usefixtures("the_old_way")
@pytest.mark.anyio
async def test_terminal_evidence_writer_keeps_controller_loop_responsive(managers, monkeypatch):
    """A separate process holds the writer until a queued loop callback runs.

    The watchdog only bounds a regression; evidence/setup/teardown must also pass.
    """
    import inspect
    import multiprocessing

    manager, _other, engine, _engine_b, _starts = managers
    turn_id, context = await _activate(manager, text="contended terminal")
    manager.on_terminal_result(
        context, is_error=False,
        terminal_evidence={"result_text": "durable result", "settles_run": True},
    )
    complete = asyncio.Event()
    publish = manager._publish_terminal_inbox_update

    def publish_and_signal(session_id):
        publish(session_id)
        complete.set()

    monkeypatch.setattr(manager, "_publish_terminal_inbox_update", publish_and_signal)
    spawn = multiprocessing.get_context("spawn")
    parent, child = spawn.Pipe()
    writer = spawn.Process(
        target=_hold_terminal_probe_writer,
        args=(str(engine.url.database), child),
    )
    writer.start()
    child.close()
    tick = None
    try:
        assert await asyncio.to_thread(parent.poll, 10), "writer process did not start"
        assert parent.recv() == "writer_held"
        tick = asyncio.get_running_loop().call_soon(parent.send, "loop_tick")
        result = manager.on_terminal_delivery_complete(context)
        if inspect.isawaitable(result):
            await result
        await asyncio.wait_for(complete.wait(), 10)
        assert await asyncio.to_thread(parent.poll, 10), "writer process did not finish"
        tick_before_release = parent.recv()
        with engine.connect() as conn:
            turn = delivery_store.get_turn(conn, turn_id)
        assert turn["state"] == "terminal"
        assert turn["terminal_evidence_kind"] == "terminal_result"
        assert _written_evidence(turn) == {
            "result_text": "durable result", "settles_run": True,
        }
        assert tick_before_release, (
            "the controller callback ran only after the separate writer's watchdog released SQLite"
        )
    finally:
        if tick is not None:
            tick.cancel()
        if writer.is_alive():
            parent.send("probe_complete")
        await asyncio.to_thread(writer.join, 5)
        if writer.is_alive():
            writer.terminate()  # Only this test-owned process, never a pattern kill.
            await asyncio.to_thread(writer.join, 5)
        parent.close()
        assert writer.exitcode == 0, "writer process failed or required forced teardown"


@pytest.mark.anyio
async def test_a_turn_end_after_its_terminal_write_takes_no_writer(managers) -> None:
    """#2706: a Turn end reaches SQLite's writer from several owners on the controller loop: the evidence-carrying
    terminal write, then the runner's release, the post-terminal resume and the queue drain. Once the Turn is
    terminal and nothing is queued, the later three change nothing, and they answer from a read instead of waiting for
    the writer another process may hold."""

    from sqlalchemy import event

    manager, _other, engine, _engine_b, _starts = managers
    turn_id, context = await _activate(manager, text="request")
    manager.on_terminal_result(context, is_error=False)
    manager.on_terminal_delivery_complete(context)
    with engine.connect() as conn:
        assert delivery_store.get_turn(conn, turn_id)["state"] == "terminal"
    writers: list[str] = []

    def capture(_conn, _cursor, statement, _parameters, _context, _executemany):
        if statement.lstrip().upper().startswith(("BEGIN IMMEDIATE", "UPDATE AGENT_SESSIONS SET ID = ID")):
            writers.append(statement)

    event.listen(engine, "before_cursor_execute", capture)
    try:
        released = manager._terminalize_durable_turn(turn_id, "completed", evidence_kind="runner_release")
        await manager._resume_post_terminal("ses_fsm")
        drained = await manager.drain_delivery_queue("ses_fsm")
    finally:
        event.remove(engine, "before_cursor_execute", capture)

    assert released["changed"] is False and drained is False
    assert writers == [], f"a Turn end took SQLite's writer {len(writers)} more time(s) to change nothing"


def test_runtime_recovery_reads_a_starting_turns_owner_off_the_controller_loop(managers, monkeypatch) -> None:
    """#2706: the runtime-work lane's re-entry of a ``starting`` Turn reads its owner off the loop.

    On a slow state disk that read held the controller loop for 3 s, and every
    Session with it. The Turn still starts exactly as before.
    """

    first, restarted, engine, _engine_b, starts = managers
    admitted = asyncio.run(
        first.deliver(
            DeliveryRequest(session_id="ses_fsm", priority="p3", content="recover me"),
            context=_context(),
        )
    )
    turn_id = str(admitted.turn_id)
    with engine.connect() as conn:
        assert delivery_store.get_turn(conn, turn_id)["state"] == "starting"
    observations, _ = restarted.scan_runtime_delivery_recovery(limit=10, occupied=frozenset())
    observation = next(item for item in observations if item.turn_id == turn_id)

    reading = threading.Event()
    loop_answered = threading.Event()
    answered_during_read: list[bool] = []
    real_initial_deliveries = delivery_store.initial_deliveries_for_turn

    def slow_initial_deliveries(conn, requested_turn_id):
        if requested_turn_id == turn_id and not reading.is_set():
            reading.set()
            answered_during_read.append(loop_answered.wait(2))
        return real_initial_deliveries(conn, requested_turn_id)

    monkeypatch.setattr(delivery_store, "initial_deliveries_for_turn", slow_initial_deliveries)

    async def scenario() -> bool:
        recovery = asyncio.create_task(restarted.recover_runtime_delivery_observation(observation))
        while not reading.is_set():
            await asyncio.sleep(0.01)
        # The loop serves other work while the read waits on the disk.
        loop_answered.set()
        return await recovery

    assert asyncio.run(asyncio.wait_for(scenario(), 10))
    assert answered_during_read == [True]
    assert [started for started, _text in starts] == [turn_id, turn_id]


@pytest.mark.usefixtures("the_old_way")
def test_queue_preserves_each_inputs_terminal_at_the_consumer(managers):
    """MESSAGE-DELIVERY-341: queued messages retain their own source at consumption."""
    from core.handlers.message_handler import MessageHandler

    manager, _other, engine, _engine_b, starts = managers
    active, _ = asyncio.run(_activate(manager, text="active"))
    queued = [asyncio.run(manager.deliver(
        DeliveryRequest(session_id="ses_fsm", priority="p3", content=text, author_id="alice",
                        message_kind="original", metadata={"terminal_source": {"type": terminal, "surface": surface}}),
        context=_context(),
    )) for text, terminal, surface in (
        ("from main", "mac_app", "main"), ("from mini", "mac_app", "mini"),
        ("from phone", "iphone_app", "main"),
    )]
    handler = SimpleNamespace(_input_user_name=AsyncMock(return_value="Alice"))
    seen = []
    previous = active
    for item in queued:
        assert asyncio.run(manager.terminalize_turn(previous))
        row = _row(engine, str(item.delivery_id))
        previous = row["turn_id"]
        context = _context()
        manager._hydrate_delivery_batch_context(context, [row])
        facts = asyncio.run(MessageHandler.prepare_input_metadata(handler, context, human=True))
        text = next(text for turn, text in starts if turn == previous)
        seen.append(facts.render(text, SimpleNamespace(include_user_info=False, include_time_info=False)))
        context.platform_specific["turn_token"] = previous
        context.platform_specific["agent_runtime_turn_token"] = f"runtime-{previous}"
        manager.on_native_start(context, backend="codex", runtime_key=f"runtime-key-{previous}",
                                runtime_turn_id=f"runtime-{previous}")
    assert seen == [
        "[Input: mac_app]\nfrom main",
        "[Input: mac_app, surface=mini]\nfrom mini",
        "[Input: iphone_app]\nfrom phone",
    ]
