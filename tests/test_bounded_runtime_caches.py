"""Focused unit tests for bounded LRU runtime caches in scheduler and dispatcher.

Contracts protected:
- ``ScheduledTaskService._session_lock_cache`` stays bounded at
  ``_MAX_SESSION_LOCK_CACHE_ENTRIES``, promotes read hits to MRU, evicts the
  coldest key on overflow, transparently re-resolves evicted session IDs from
  SQLite, and remains safe under concurrent loop + scanner access.
- ``ConsolidatedMessageDispatcher._thread_current_message_id`` stays bounded at
  ``_MAX_THREAD_CURRENT_MESSAGE_IDS``, promotes read hits and writes to MRU,
  evicts the coldest thread on overflow, and falls back cleanly to
  ``context.message_id or ""`` for evicted keys.
- ``ConsolidatedMessageDispatcher._session_token_total`` stays bounded at
  ``_MAX_SESSION_TOKEN_TOTALS``, promotes read hits (including cached zero) and
  writes to MRU, evicts the coldest session on overflow, and falls back cleanly
  to ``""`` (0 tokens) for evicted keys.
"""

from __future__ import annotations

import threading
from collections import OrderedDict
from pathlib import Path
from types import SimpleNamespace

import pytest

from config import paths
from core import message_dispatcher, scheduled_tasks
from core.message_dispatcher import ConsolidatedMessageDispatcher
from core.scheduled_tasks import ScheduledTaskService
from core.scheduled_tasks_store import ScheduledTaskStore
from core.task_execution_store import TaskExecutionStore
from modules.im import MessageContext
from storage.agent_session_rows import create_agent_session_row
from storage.db import create_sqlite_engine
from storage.settings_service import upsert_scope


class _MinimalController:
    def __init__(self) -> None:
        self.config = SimpleNamespace(language="en")

    def _get_session_key(self, context: MessageContext) -> str:
        return f"{context.platform}::{context.channel_id}"

    def get_im_client_for_context(self, context: MessageContext):
        return SimpleNamespace(should_use_thread_for_reply=lambda: False)


def _make_scheduler_service(tmp_path: Path) -> ScheduledTaskService:
    controller = SimpleNamespace(config=SimpleNamespace(language="en"))
    return ScheduledTaskService(
        controller=controller,
        store=ScheduledTaskStore(tmp_path / "scheduled_tasks.json"),
        request_store=TaskExecutionStore(tmp_path / "task_requests"),
    )


def _ctx(*, channel_id: str = "C1", thread_id: str, message_id: str | None = None) -> MessageContext:
    return MessageContext(
        user_id="U1",
        channel_id=channel_id,
        platform="slack",
        thread_id=thread_id,
        message_id=message_id,
    )


def test_default_cache_caps_are_bounded() -> None:
    assert scheduled_tasks._MAX_SESSION_LOCK_CACHE_ENTRIES == 2048
    assert message_dispatcher._MAX_THREAD_CURRENT_MESSAGE_IDS == 2048
    assert message_dispatcher._MAX_SESSION_TOKEN_TOTALS == 2048


def test_canonical_session_lock_lru_cap_promotion_and_re_resolution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = _make_scheduler_service(tmp_path)
    assert isinstance(service._session_lock_cache, dict)
    assert isinstance(service._session_lock_cache, OrderedDict)

    monkeypatch.setattr(scheduled_tasks, "_MAX_SESSION_LOCK_CACHE_ENTRIES", 3)

    resolve_calls: dict[str, int] = {}

    def _fake_resolve(session_id: str):
        resolve_calls[session_id] = resolve_calls.get(session_id, 0) + 1
        return SimpleNamespace(
            session_key=SimpleNamespace(
                platform="slack",
                scope_type="channel",
                to_key=lambda sid=session_id: f"slack::channel::{sid}",
            )
        )

    monkeypatch.setattr(scheduled_tasks, "resolve_session_id_target", _fake_resolve)

    # Fill up to the cap.
    assert service._canonical_session_lock("s1", None) == "key:slack::channel::s1"
    assert service._canonical_session_lock("s2", None) == "key:slack::channel::s2"
    assert service._canonical_session_lock("s3", None) == "key:slack::channel::s3"
    assert list(service._session_lock_cache.keys()) == ["s1", "s2", "s3"]
    assert resolve_calls == {"s1": 1, "s2": 1, "s3": 1}

    # Read hit promotes s1 to MRU without hitting the resolver again; s2 becomes coldest.
    assert service._canonical_session_lock("s1", None) == "key:slack::channel::s1"
    assert list(service._session_lock_cache.keys()) == ["s2", "s3", "s1"]
    assert resolve_calls["s1"] == 1

    # Inserting s4 evicts coldest key s2 while retaining s3 and hot s1.
    assert service._canonical_session_lock("s4", None) == "key:slack::channel::s4"
    assert len(service._session_lock_cache) == 3
    assert list(service._session_lock_cache.keys()) == ["s3", "s1", "s4"]
    assert "s2" not in service._session_lock_cache

    # Re-resolving evicted s2 queries the resolver transparently and re-caches it at MRU.
    assert service._canonical_session_lock("s2", None) == "key:slack::channel::s2"
    assert resolve_calls["s2"] == 2
    assert len(service._session_lock_cache) == 3
    assert list(service._session_lock_cache.keys()) == ["s1", "s4", "s2"]


def test_canonical_session_lock_re_resolves_from_sqlite_after_eviction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = _make_scheduler_service(tmp_path)
    monkeypatch.setattr(scheduled_tasks, "_MAX_SESSION_LOCK_CACHE_ENTRIES", 2)

    engine = create_sqlite_engine(paths.get_sqlite_state_path())
    try:
        with engine.begin() as conn:
            now = "2026-12-15T00:00:00+00:00"
            scope_c1 = upsert_scope(conn, "slack", "channel", "C1", now=now)
            scope_c2 = upsert_scope(conn, "slack", "channel", "C2", now=now)
            s1 = create_agent_session_row(
                conn,
                scope_id=scope_c1,
                session_anchor="slack_t1",
                agent_backend="codex",
                agent_variant="codex",
                model="gpt-5.5-codex",
                native_session_id="native-1",
                workdir=str(tmp_path),
                require_workdir=False,
            )
            s2 = create_agent_session_row(
                conn,
                scope_id=scope_c2,
                session_anchor="slack_t2",
                agent_backend="codex",
                agent_variant="codex",
                model="gpt-5.5-codex",
                native_session_id="native-2",
                workdir=str(tmp_path),
                require_workdir=False,
            )
            s3 = create_agent_session_row(
                conn,
                scope_id=None,
                session_anchor="avibe_t3",
                agent_backend="codex",
                agent_variant="codex",
                model="gpt-5.5-codex",
                native_session_id="native-3",
                workdir=str(tmp_path),
                require_workdir=False,
            )
    finally:
        engine.dispose()

    lock1 = service._canonical_session_lock(s1, None)
    lock2 = service._canonical_session_lock(s2, None)
    lock3 = service._canonical_session_lock(s3, None)
    assert lock1 == "key:slack::channel::C1::thread::t1"
    assert lock2 == "key:slack::channel::C2::thread::t2"
    assert lock3 == f"sid:{s3}"
    assert s1 not in service._session_lock_cache
    assert len(service._session_lock_cache) == 2

    # Evicted s1 resolves identically from SQLite.
    assert service._canonical_session_lock(s1, None) == lock1
    assert s1 in service._session_lock_cache
    assert len(service._session_lock_cache) == 2


def test_canonical_session_lock_concurrent_eviction_and_promotion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Simultaneous loop and scanner calls must not raise KeyError on eviction/move_to_end."""
    service = _make_scheduler_service(tmp_path)
    monkeypatch.setattr(scheduled_tasks, "_MAX_SESSION_LOCK_CACHE_ENTRIES", 8)
    monkeypatch.setattr(
        scheduled_tasks,
        "resolve_session_id_target",
        lambda sid: SimpleNamespace(
            session_key=SimpleNamespace(
                platform="slack",
                scope_type="channel",
                to_key=lambda s=sid: f"slack::channel::{s}",
            )
        ),
    )

    errors: list[BaseException] = []
    barrier = threading.Barrier(4)

    def _worker(worker_idx: int) -> None:
        try:
            barrier.wait()
            for step in range(200):
                sid = f"s{(worker_idx * 7 + step) % 32}"
                key = service._canonical_session_lock(sid, None)
                assert key == f"key:slack::channel::{sid}"
        except BaseException as exc:  # pragma: no cover - assertion target
            errors.append(exc)

    threads = [threading.Thread(target=_worker, args=(i,)) for i in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert not errors
    assert len(service._session_lock_cache) <= 8


def test_thread_current_message_id_lru_cap_promotion_and_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dispatcher = ConsolidatedMessageDispatcher(_MinimalController())
    assert isinstance(dispatcher._thread_current_message_id, dict)
    assert isinstance(dispatcher._thread_current_message_id, OrderedDict)

    monkeypatch.setattr(message_dispatcher, "_MAX_THREAD_CURRENT_MESSAGE_IDS", 3)

    c1 = _ctx(thread_id="T1", message_id="m1")
    c2 = _ctx(thread_id="T2", message_id="m2")
    c3 = _ctx(thread_id="T3", message_id="m3")
    c4 = _ctx(thread_id="T4", message_id="m4")
    c5 = _ctx(thread_id="T5", message_id="m5")

    dispatcher.update_thread_message_id(c1)
    dispatcher.update_thread_message_id(c2)
    dispatcher.update_thread_message_id(c3)
    assert list(dispatcher._thread_current_message_id.values()) == ["m1", "m2", "m3"]

    # Read hit promotes T1 to MRU; T2 becomes coldest.
    assert dispatcher._get_consolidated_message_key(_ctx(thread_id="T1")).endswith(":T1:m1")
    assert list(dispatcher._thread_current_message_id.values()) == ["m2", "m3", "m1"]

    # Adding T4 evicts coldest T2 while keeping T3 and hot T1.
    dispatcher.update_thread_message_id(c4)
    assert len(dispatcher._thread_current_message_id) == 3
    assert list(dispatcher._thread_current_message_id.values()) == ["m3", "m1", "m4"]

    # Updating existing T3 promotes it to MRU; T1 becomes coldest and is evicted by T5.
    dispatcher.update_thread_message_id(_ctx(thread_id="T3", message_id="m3-v2"))
    assert list(dispatcher._thread_current_message_id.values()) == ["m1", "m4", "m3-v2"]
    dispatcher.update_thread_message_id(c5)
    assert len(dispatcher._thread_current_message_id) == 3
    assert list(dispatcher._thread_current_message_id.values()) == ["m4", "m3-v2", "m5"]

    # Evicted T2 falls back cleanly to context.message_id or "" without mutating the cache.
    assert dispatcher._get_consolidated_message_key(_ctx(thread_id="T2", message_id="fresh-2")).endswith(
        ":T2:fresh-2"
    )
    assert dispatcher._get_consolidated_message_key(_ctx(thread_id="T2", message_id=None)).endswith(":T2:")
    assert len(dispatcher._thread_current_message_id) == 3


def test_session_token_total_lru_cap_promotion_and_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dispatcher = ConsolidatedMessageDispatcher(_MinimalController())
    assert isinstance(dispatcher._session_token_total, dict)
    assert isinstance(dispatcher._session_token_total, OrderedDict)

    monkeypatch.setattr(message_dispatcher, "_MAX_SESSION_TOKEN_TOTALS", 3)

    c1 = _ctx(thread_id="S1")
    c2 = _ctx(thread_id="S2")
    c3 = _ctx(thread_id="S3")
    c4 = _ctx(thread_id="S4")
    c5 = _ctx(thread_id="S5")
    c6 = _ctx(thread_id="S6")

    dispatcher.note_session_tokens(c1, total=12000)
    dispatcher.note_session_tokens(c2, total=24000)
    dispatcher.note_session_tokens(c3, total=0)
    k1 = dispatcher._token_session_key(c1)
    k2 = dispatcher._token_session_key(c2)
    k3 = dispatcher._token_session_key(c3)
    k4 = dispatcher._token_session_key(c4)
    k5 = dispatcher._token_session_key(c5)
    k6 = dispatcher._token_session_key(c6)
    assert list(dispatcher._session_token_total.keys()) == [k1, k2, k3]

    # Read hit via session_token_field promotes S1 to MRU; S2 becomes coldest.
    assert dispatcher.session_token_field(c1) == "12.0k tok"
    assert list(dispatcher._session_token_total.keys()) == [k2, k3, k1]

    # Inserting S4 evicts coldest S2 while keeping S3 and hot S1.
    dispatcher.note_session_tokens(c4, total=48000)
    assert len(dispatcher._session_token_total) == 3
    assert list(dispatcher._session_token_total.keys()) == [k3, k1, k4]
    assert k2 not in dispatcher._session_token_total

    # Read hit on cached 0-token entry S3 still promotes S3 to MRU (making S1 coldest).
    assert dispatcher.session_token_field(c3) == ""
    assert list(dispatcher._session_token_total.keys()) == [k1, k4, k3]
    dispatcher.note_session_tokens(c5, total=64000)
    assert list(dispatcher._session_token_total.keys()) == [k4, k3, k5]

    # Write update on existing S4 promotes it to MRU (making S3 coldest).
    dispatcher.note_session_tokens(c4, total=96000)
    assert list(dispatcher._session_token_total.keys()) == [k3, k5, k4]
    dispatcher.note_session_tokens(c6, total=1000)
    assert len(dispatcher._session_token_total) == 3
    assert list(dispatcher._session_token_total.keys()) == [k5, k4, k6]
    assert dispatcher.session_token_field(c4) == "96.0k tok"

    # Evicted S2 falls back cleanly to "" (0 tokens) without re-populating the cache.
    assert dispatcher.session_token_field(c2) == ""
    assert k2 not in dispatcher._session_token_total
    assert len(dispatcher._session_token_total) == 3
