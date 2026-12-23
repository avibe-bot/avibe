"""Read-only fast path and repair parity for ``ensure_main_bot``, ``ensure_home``, and ``GET /api/bots``."""

from __future__ import annotations

import json
import shutil
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

import pytest
from sqlalchemy import event, select

from config import paths
from core.bots import BotService
from core.vibe_agents import BOT_METADATA_KEY, DEFAULT_AGENT_META_KEY, RECOMMENDED_AGENT_MODELS, VibeAgentStore
from storage import db as sqlite_db
from storage import workbench_sessions_service as sessions
from storage.importer import ensure_sqlite_state
from storage.models import agent_sessions, agents, scopes, state_meta
from vibe.authorization import AuthorizationContext
from vibe.ui_server import app

_WRITE_SQL_PREFIXES = ("INSERT", "UPDATE", "DELETE", "REPLACE", "BEGIN IMMEDIATE", "BEGIN EXCLUSIVE")


@contextmanager
def _hold_sqlite_write_lock(db_path: Path) -> Iterator[sqlite3.Connection]:
    conn = sqlite3.connect(str(db_path), isolation_level=None, timeout=5.0)
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    finally:
        conn.execute("ROLLBACK")
        conn.close()


@contextmanager
def _capture_write_sql(*engines) -> Iterator[list[str]]:
    writes: list[str] = []

    def _before_execute(_conn, _cursor, statement, _parameters, _context, _executemany):
        normalized = " ".join(str(statement or "").strip().upper().split())
        if normalized.startswith(_WRITE_SQL_PREFIXES):
            writes.append(normalized)

    unique = list({id(eng): eng for eng in engines}.values())
    for eng in unique:
        event.listen(eng, "before_cursor_execute", _before_execute)
    try:
        yield writes
    finally:
        for eng in unique:
            event.remove(eng, "before_cursor_execute", _before_execute)


@pytest.fixture()
def initialized_home(monkeypatch, tmp_path: Path) -> Path:
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    ensure_sqlite_state()
    store = VibeAgentStore(track_changes=False)
    try:
        store.ensure_builtin_default_agents([])
        with BotService(store) as service:
            service.ensure_main_bot()
    finally:
        store.close()
    return tmp_path


def test_steady_state_get_api_bots_and_ensure_main_bot_acquire_zero_write_locks(
    initialized_home: Path, monkeypatch
) -> None:
    client = app.test_client()
    baseline_resp = client.get("/api/bots")
    assert baseline_resp.status_code == 200, baseline_resp.get_json()
    baseline_body = baseline_resp.get_json()
    assert baseline_body["ok"] is True
    assert [b["handle"] for b in baseline_body["bots"]] == ["main"]

    with BotService(VibeAgentStore(track_changes=False)) as service:
        baseline_bot = service.ensure_main_bot()
        baseline_home = service.ensure_home(baseline_bot)

    db_path = paths.get_sqlite_state_path()
    rw_engine = sqlite_db.get_cached_sqlite_engine(db_path, read_only=False)
    ro_engine = sqlite_db.get_cached_sqlite_engine(db_path, read_only=True)

    monkeypatch.setattr(
        "core.bots.ensure_bot_directory",
        lambda *_a, **_kw: pytest.fail("steady-state ensure_home must not mutate bot directory"),
    )
    monkeypatch.setattr(
        "core.vibe_agents.SqliteInvalidationProbe",
        lambda *_a, **_kw: pytest.fail("steady-state GET /api/bots must not open SqliteInvalidationProbe"),
    )

    with _hold_sqlite_write_lock(db_path), _capture_write_sql(rw_engine, ro_engine) as writes:
        started = time.monotonic()
        resp = client.get("/api/bots")
        elapsed_http = time.monotonic() - started
        assert resp.status_code == 200, resp.get_json()
        assert resp.get_json() == baseline_body
        assert elapsed_http < 2.0

        store = VibeAgentStore(track_changes=False)
        try:
            with BotService(store) as service:
                bot = service.ensure_main_bot()
                home = service.ensure_home(bot)
        finally:
            store.close()
        assert bot.handle == baseline_bot.handle
        assert bot.agent.id == baseline_bot.agent.id
        assert home == baseline_home

    assert writes == []


@pytest.mark.parametrize("damage", ["missing", "disabled", "drifted_metadata"])
def test_ensure_main_bot_repairs_missing_disabled_or_drifted_agent(
    initialized_home: Path, monkeypatch, damage: str
) -> None:
    published: list[str] = []
    monkeypatch.setattr("core.inbox_events.publish_bots_changed", lambda handle: published.append(handle))

    with BotService(VibeAgentStore(track_changes=False)) as service:
        service.update_bot("main", display_name="Chief")
        main = service.ensure_main_bot()
        published.clear()

        with service.engine.begin() as conn:
            if damage == "missing":
                conn.execute(agent_sessions.delete().where(agent_sessions.c.id == main.session_id))
                conn.execute(agents.delete().where(agents.c.id == main.agent.id))
            elif damage == "disabled":
                conn.execute(agents.update().where(agents.c.id == main.agent.id).values(enabled=0))
            else:
                drifted = {
                    **main.agent.metadata,
                    BOT_METADATA_KEY: {
                        "handle": "wrong",
                        "display_name": "Chief",
                        "removed_at": "2026-01-01T00:00:00+00:00",
                    },
                }
                conn.execute(
                    agents.update()
                    .where(agents.c.id == main.agent.id)
                    .values(metadata_json=json.dumps(drifted))
                )

        repaired = service.ensure_main_bot()
        assert repaired.handle == "main"
        assert repaired.agent.enabled is True
        if damage == "missing":
            assert repaired.agent.id != main.agent.id
            assert published == ["main"]
        elif damage == "disabled":
            assert repaired.agent.id == main.agent.id
            assert repaired.display_name == "Chief"
            assert published == []
        else:
            assert repaired.agent.id == main.agent.id
            assert repaired.display_name == "Chief"
            assert repaired.agent.metadata[BOT_METADATA_KEY] == {
                "handle": "main",
                "display_name": "Chief",
                "avatar": None,
            }
            assert published == ["main"]


@pytest.mark.parametrize(
    "damage",
    [
        "missing_session",
        "wrong_agent_name",
        "relocated_workdir",
        "archived_status",
        "wrong_scope_id",
        "missing_directory",
        "missing_git_marker",
    ],
)
def test_ensure_home_repairs_session_invariants_and_directory_markers(
    initialized_home: Path, damage: str
) -> None:
    with BotService(VibeAgentStore(track_changes=False)) as service:
        service.update_bot("main", display_name="MainBot")
        main = service.ensure_main_bot()
        sid = main.session_id

        if damage == "missing_session":
            with service.engine.begin() as conn:
                conn.execute(agent_sessions.delete().where(agent_sessions.c.id == sid))
        elif damage == "wrong_agent_name":
            with service.engine.begin() as conn:
                conn.execute(
                    agent_sessions.update().where(agent_sessions.c.id == sid).values(agent_name="stale-main")
                )
        elif damage == "relocated_workdir":
            with service.engine.begin() as conn:
                conn.execute(
                    agent_sessions.update()
                    .where(agent_sessions.c.id == sid)
                    .values(workdir="/Users/former-user/old-home/bots/main")
                )
        elif damage == "archived_status":
            with service.engine.begin() as conn:
                conn.execute(
                    agent_sessions.update()
                    .where(agent_sessions.c.id == sid)
                    .values(status="archived", session_anchor=f"archived:{sid}")
                )
        elif damage == "wrong_scope_id":
            scope_id = "avibe::project::proj_wrong"
            stamp = "2026-01-01T00:00:00Z"
            with service.engine.begin() as conn:
                conn.execute(
                    scopes.insert().values(
                        id=scope_id,
                        platform="avibe",
                        scope_type="project",
                        native_id="proj_wrong",
                        display_name="Wrong",
                        is_private=0,
                        supports_threads=0,
                        metadata_json="{}",
                        first_seen_at=stamp,
                        last_seen_at=stamp,
                        updated_at=stamp,
                    )
                )
                conn.execute(
                    agent_sessions.update()
                    .where(agent_sessions.c.id == sid)
                    .values(scope_id=scope_id)
                )
        elif damage == "missing_directory":
            shutil.rmtree(main.directory)
            assert not main.directory.exists()
        elif damage == "missing_git_marker":
            shutil.rmtree(main.directory / ".git")
            assert not (main.directory / ".git").exists()

        if damage == "wrong_scope_id":
            with pytest.raises(sessions.MainSessionInvariantError):
                service.ensure_main_bot()
            resp = app.test_client().get("/api/bots")
            assert resp.status_code == 200
            assert resp.get_json()["main_bot_unavailable"] == "main_session_invalid"
            return

        repaired_bot = service.ensure_main_bot()
        payload = service.ensure_home(repaired_bot)
        assert repaired_bot.directory.is_dir()
        assert (repaired_bot.directory / ".git").exists()
        assert payload["id"] == sid
        assert payload["agent_id"] == repaired_bot.agent.id
        assert payload["agent_name"] == repaired_bot.agent.name
        assert payload["workdir"] == str(repaired_bot.directory)
        assert payload["status"] == "active"
        assert payload["scope_id"] is None
        assert payload["title"] == "MainBot"


def test_ensure_home_fast_path_uses_injected_custom_db_store(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path / "default-home"))
    ensure_sqlite_state()

    custom_db = tmp_path / "custom" / "state.sqlite"
    store = VibeAgentStore(custom_db, track_changes=False)
    try:
        store.ensure_builtin_default_agents([])
        with BotService(store) as service:
            main = service.ensure_main_bot()
            expected = service.ensure_home(main)

            rw_engine = store.engine
            ro_engine = sqlite_db.get_cached_sqlite_engine(custom_db, read_only=True)
            with _hold_sqlite_write_lock(custom_db), _capture_write_sql(rw_engine, ro_engine) as writes:
                again = service.ensure_main_bot()
                actual = service.ensure_home(again)
            assert actual == expected
            assert writes == []
    finally:
        store.close()

    # Default DB remained untouched and has no ses_main row.
    with sqlite_db.get_cached_sqlite_engine(paths.get_sqlite_state_path(), read_only=True).connect() as conn:
        assert conn.scalar(select(agent_sessions.c.id).where(agent_sessions.c.id == "ses_main")) is None


def test_builtin_sync_reads_one_snapshot_without_writes(tmp_path: Path) -> None:
    store = VibeAgentStore(tmp_path / "agents.sqlite", track_changes=False)
    try:
        # Identity is not a reserved name; keep a user's namesakes untouched.
        store.create(name="vibey", backend="claude")
        store.create(name="main", backend="claude")
        expected = store.ensure_builtin_default_agents(["claude", "codex"])
        reader = sqlite_db.get_cached_sqlite_engine(store.db_path, read_only=True)
        checkouts = []

        def checkout(conn):
            checkouts.append(conn.engine)

        for engine in (reader, store.engine):
            event.listen(engine, "engine_connect", checkout)
        try:
            with _capture_write_sql(reader, store.engine) as writes:
                actual = store.ensure_builtin_default_agents(["claude", "codex", "claude"])
            assert checkouts == [reader]
            assert not writes
            assert actual == expected
        finally:
            for engine in (reader, store.engine):
                event.remove(engine, "engine_connect", checkout)
    finally:
        store.close()


@pytest.mark.parametrize("damage", ["missing-agent", "stale-agent", "missing-main", "stale-main", "missing-default", "stale-default"])
def test_builtin_sync_repairs_an_incomplete_snapshot(tmp_path: Path, damage: str) -> None:
    store = VibeAgentStore(tmp_path / "agents.sqlite", track_changes=False)
    try:
        store.ensure_builtin_default_agents(["codex"])
        with store.engine.begin() as conn:
            if damage == "missing-agent":
                conn.execute(agents.delete().where(agents.c.name == "codex"))
            elif damage == "stale-agent":
                conn.execute(agents.update().where(agents.c.name == "codex").values(
                    enabled=0, metadata_json=json.dumps({"builtin_default": True, "backend_enabled": False}),
                ))
            elif damage == "missing-main":
                conn.execute(agents.delete().where(agents.c.name == "main"))
            elif damage == "stale-main":
                conn.execute(agents.update().where(agents.c.name == "main").values(
                    enabled=0, metadata_json=json.dumps({"builtin_bot": "main", "bot": {"display_name": "Kept"}}),
                ))
            elif damage == "missing-default":
                conn.execute(state_meta.delete().where(state_meta.c.key == DEFAULT_AGENT_META_KEY))
            else:
                conn.execute(state_meta.update().where(state_meta.c.key == DEFAULT_AGENT_META_KEY).values(
                    value_json=json.dumps("unknown"),
                ))
        ensured = store.ensure_builtin_default_agents(["codex"])
        assert [a.backend for a in ensured] == ["codex", "vibey"]
        codex = store.get_builtin_default_agent_for_backend("codex")
        assert codex.enabled and codex.metadata["backend_enabled"] and codex.metadata["lock_delete"]
        main = store.get_main_bot_agent()
        assert main.enabled and main.metadata[BOT_METADATA_KEY]["handle"] == "main"
        if damage == "stale-main":
            assert main.metadata[BOT_METADATA_KEY]["display_name"] == "Kept"
        assert store.get_default_agent_name() in {"codex", "vibey"}
    finally:
        store.close()


def test_prefill_missing_models_skips_writes_when_clean_and_repairs_when_missing(tmp_path: Path) -> None:
    db_path = tmp_path / "prefill.sqlite"
    store = VibeAgentStore(db_path, track_changes=False)
    try:
        store.ensure_builtin_default_agents(RECOMMENDED_AGENT_MODELS)
    finally:
        store.close()

    rw_engine = sqlite_db.get_cached_sqlite_engine(db_path, read_only=False)
    with _hold_sqlite_write_lock(db_path), _capture_write_sql(rw_engine) as writes:
        clean = VibeAgentStore(db_path, track_changes=False)
        try:
            assert clean.prefill_missing_models() == 0
        finally:
            clean.close()
    assert writes == []

    # Introduce a legacy blank model row and confirm construction repairs it.
    with rw_engine.begin() as conn:
        conn.execute(agents.update().where(agents.c.backend == "codex").values(model="   "))

    repaired = VibeAgentStore(db_path, track_changes=False)
    try:
        codex = repaired.get_builtin_default_agent_for_backend("codex")
        assert codex is not None
        assert codex.model == RECOMMENDED_AGENT_MODELS["codex"]
    finally:
        repaired.close()


def test_ensure_home_fast_path_preserves_remote_subject_access_check(initialized_home: Path) -> None:
    subjectless_remote_owner = AuthorizationContext(instance_role="owner", is_remote=True, subject="")
    with BotService(VibeAgentStore(track_changes=False)) as service:
        main = service.ensure_main_bot()
        with pytest.raises(sessions.ProjectAccessDeniedError):
            service.ensure_home(main, authorization_context=subjectless_remote_owner)
