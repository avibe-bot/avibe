"""Owner-authorized read repair, and the storage doors which must never retire a reserved Bot."""
import json

import pytest
from sqlalchemy import select

from config import paths
from core.bots import BotService, list_visible_bots_in
from storage import messages_service, workbench_sessions_service as sessions
from storage.importer import ensure_sqlite_state
from storage.models import agent_sessions, agents, messages
from storage.sessions_service import SQLiteSessionsService


@pytest.fixture
def bots(tmp_path, monkeypatch):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    ensure_sqlite_state()
    with BotService() as service:
        service.store.ensure_builtin_default_agents([])
        yield service


def row(bots, sid):
    with bots.engine.connect() as conn:
        return dict(conn.execute(select(agent_sessions).where(agent_sessions.c.id == sid)).mappings().one())


def change(bots, sid, **fields):
    with bots.engine.begin() as conn:
        conn.execute(agent_sessions.update().where(agent_sessions.c.id == sid).values(**fields))


def message(bots, sid, text):
    with bots.engine.begin() as conn:
        return messages_service.append(conn, scope_id=None, session_id=sid, platform="avibe", author="user", text=text)["id"]


@pytest.mark.parametrize("damage", [
    {"status": "archived"}, {"status": "unknown"}, {"visibility": "background"},
    {"session_anchor": "archived:ses_writer"}, {"agent_id": None}, {"agent_name": "former"},
    {"metadata_json": '{"keep":[1]}'}, {"metadata_json": '{"kind":"main","keep":[1]}'},
])
def test_each_catalogue_substitution_returns_the_same_complete_row(bots, damage, monkeypatch):
    bot = bots.create_bot(display_name="Writer")
    # The current creator writes the released row shape. Hold the normal edit clock
    # fixed so the comparison detects differences in *every* persisted column.
    change(bots, bot.session_id, metadata_json='{"keep":[1],"kind":"bot"}')
    expected = row(bots, bot.session_id)
    monkeypatch.setattr(sessions, "_utc_now_iso", lambda: expected["updated_at"])
    change(bots, bot.session_id, **damage)
    bots.ensure_home(bot)
    actual = row(bots, bot.session_id)
    assert json.loads(actual.pop("metadata_json")) == json.loads(expected.pop("metadata_json"))
    assert actual == expected


def test_moved_archived_main_restores_the_full_released_shape_only_with_its_stored_agent(bots, monkeypatch):
    main = bots.ensure_main_bot()
    sid = main.session_id
    fresh = row(bots, sid)
    monkeypatch.setattr(sessions, "_utc_now_iso", lambda: fresh["updated_at"])
    change(bots, sid, workdir="/old/home/bots/main", agent_id="wrong", status="archived",
           visibility="background", session_anchor=f"archived:{sid}")
    before = row(bots, sid)
    with pytest.raises(sessions.MainSessionArchivedError):
        bots.ensure_main_bot()
    assert row(bots, sid) == before
    change(bots, sid, agent_id=main.agent.id)
    bots.ensure_main_bot()
    assert row(bots, sid) == fresh


def test_live_custom_by_name_removed_then_deleted_agent_cannot_give_away_its_transcript(bots, capsys, in_process_cli_control):
    from tests.test_bot_cli import _agent_run

    bot = bots.create_bot(display_name="Writer")
    sid = bot.session_id
    mid = message(bots, sid, "only the original Writer's")
    change(bots, sid, status="archived", session_anchor=f"archived:{sid}")
    code, payload, store = _agent_run(paths.get_vibe_remote_dir(), capsys, ["--bot", bot.handle, "--message", "hello"])
    assert code == 0, payload
    assert store.get_run(payload["run"]["id"])["session_id"] == sid
    assert row(bots, sid)["status"] == "active"
    bots.remove_bot(bot.handle)
    change(bots, sid, status="archived", visibility="background")
    for deleted in (False, True):
        if deleted:
            bots.store.archive(bot.agent.name)
            replacement = bots.store.create(name=bot.agent.name, backend="vibey")
            fresh = bots.set_bot(replacement.name, display_name="Writer")
            assert fresh.agent.name == bot.agent.name and fresh.agent.id != bot.agent.id and fresh.session_id != sid
        before = row(bots, sid)
        with pytest.raises(sessions.MainSessionArchivedError):
            bots.ensure_home(bot)  # Stale object, including the old ID/name.
        code, payload, _ = _agent_run(paths.get_vibe_remote_dir(), capsys, ["--bot", "writer", "--message", "no"])
        assert (code, payload["code"]) == (1, "bot_not_found")
        with bots.engine.connect() as conn:
            assert sid not in [b.session_id for b in list_visible_bots_in(conn)]
            assert conn.execute(select(messages.c.session_id, messages.c.content_text).where(messages.c.id == mid)).one() == (
                sid, "only the original Writer's")
        assert row(bots, sid) == before


@pytest.mark.parametrize("winner", ["removed", "row_changed", "duplicate", "disabled", "not_builtin"])
def test_winner_between_check_and_reservation_is_the_authority(bots, winner, monkeypatch):
    bot = bots.ensure_main_bot() if winner == "not_builtin" else bots.create_bot(display_name="Writer")
    other = bots.create_bot(display_name="Other")
    sid = bot.session_id
    change(bots, sid, status="archived")
    before = row(bots, sid)
    reserve = sessions.reserve_write_lock
    wins = []

    def intervene(conn):
        assert not wins
        if winner == "removed":
            bots.remove_bot(bot.handle)
        elif winner == "row_changed":
            change(bots, sid, session_anchor="owned-elsewhere")
            before["session_anchor"] = "owned-elsewhere"
        else:
            with bots.engine.begin() as writer:
                if winner == "duplicate":
                    metadata = writer.scalar(select(agents.c.metadata_json).where(agents.c.id == bot.agent.id))
                    writer.execute(agents.update().where(agents.c.id == other.agent.id).values(metadata_json=metadata))
                elif winner == "disabled":
                    writer.execute(agents.update().where(agents.c.id == bot.agent.id).values(enabled=0))
                else:
                    writer.execute(agents.update().where(agents.c.id == bot.agent.id).values(source="user"))
        wins.append(winner)
        reserve(conn)

    monkeypatch.setattr(sessions, "reserve_write_lock", intervene)
    with pytest.raises(sessions.MainSessionArchivedError):
        bots.ensure_home(bot)
    assert wins == [winner] and row(bots, sid) == before


@pytest.mark.parametrize("door", ["scope", "failed_reservation"])
def test_teardown_refuses_reserved_bot_but_retains_ordinary_history(bots, door):
    bot = bots.create_bot(display_name="Writer")
    sid = bot.session_id
    service = SQLiteSessionsService(paths.get_sqlite_state_path())
    try:
        key = "slack::channel::C123"
        ordinary = service.reserve_agent_session(scope_key=key, agent_backend="vibey", session_anchor="thread")
        before = row(bots, ordinary)
        for target in (sid, ordinary):
            message(bots, target, "history")
        if door == "scope":
            change(bots, sid, scope_id=before["scope_id"])
        damaged = row(bots, sid)
        with pytest.raises(sessions.ReservedSessionError) as exc:
            if door == "scope":
                service.delete_agent_sessions(scope_key=key)
            else:
                service.release_reserved_agent_session(sid, reason="failed reservation")
        assert exc.value.code == "reserved_session" and row(bots, sid) == damaged
        assert row(bots, ordinary)["status"] == "active"
        if door == "scope":
            assert service.delete_agent_sessions(scope_key=key, session_anchor_prefix="thread") == 1
        else:
            assert service.release_reserved_agent_session(ordinary, reason="failed reservation")
        assert row(bots, ordinary)["status"] == "archived"
        with bots.engine.connect() as conn:
            assert set(conn.execute(select(messages.c.session_id, messages.c.content_text)
                                    .where(messages.c.session_id.in_([sid, ordinary])))) == {(sid, "history"), (ordinary, "history")}
    finally:
        service.close()
