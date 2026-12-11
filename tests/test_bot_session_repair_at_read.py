"""Owner-authorized read repair, and the storage doors which must never retire a reserved Bot."""
from contextlib import closing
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


@pytest.mark.parametrize("sweep", ["mixed_batch", "startup_migration", "new_backend", "new_base"])
def test_scope_sweeps_skip_only_the_reserved_bot(bots, caplog, sweep):
    from config.v2_sessions import SessionsStore
    from storage import message_deliveries
    from storage.models import agent_runs, run_definitions

    bot = bots.create_bot(display_name="Writer")
    sid, key = bot.session_id, "slack::channel::C123"
    with closing(SQLiteSessionsService(paths.get_sqlite_state_path())) as service:
        kept, empty = [service.reserve_agent_session(scope_key=key, agent_backend="codex", session_anchor=f"thread:{n}")
                       for n in (1, 2)]
        mid = message(bots, kept, "before clear")
        bot_mid = message(bots, sid, "Bot history")
        change(bots, sid, scope_id=row(bots, kept)["scope_id"], agent_variant="codex", session_anchor="thread:bot")
        before = row(bots, sid)
        note = bot.directory / "notes.txt"
        note.write_text("keep")
        with bots.engine.begin() as conn:
            stamp = before["created_at"]
            conn.execute(run_definitions.insert().values(id="keep", definition_type="task", session_id=sid, enabled=1,
                                                        metadata_json="{}", created_at=stamp, updated_at=stamp))
            conn.execute(agent_runs.insert().values(id="keep", session_id=sid, run_type="task", status="queued",
                                                   metadata_json="{}", created_at=stamp, updated_at=stamp))
            message_deliveries.insert_delivery(conn, delivery_id="keep", session_id=sid, priority="p1", state="queued",
                                               snapshot={}, dispatch_text="still queued")
            owned = [conn.execute(select(t).where(t.c.id == "keep")).one() for t in (run_definitions, agent_runs)]
            delivery = message_deliveries.get_delivery(conn, "keep")
        if sweep == "mixed_batch":
            assert service.delete_agent_sessions(scope_key=key) == 2
        else:
            with closing(SessionsStore()) as mappings:
                if sweep == "startup_migration":
                    # An empty legacy mapping left in the loaded state names this scope for cleanup.
                    mappings.state.session_mappings = {key: {}}
                    mappings.migrate_session_mappings("slack")
                    assert key not in mappings.state.session_mappings
                elif sweep == "new_backend":
                    assert mappings.clear_agent_sessions(key, "codex") == 2
                else:
                    assert mappings.clear_session_base(key, "thread") == 2
        _assert_one_skip_warning(caplog, sid)
        assert row(bots, sid) == before and note.read_text() == "keep"
        assert service.get_agent_session_by_id(empty) is None
        archived = row(bots, kept)
        assert (archived["status"], archived["session_anchor"]) == ("archived", f"thread:1:superseded:{kept}")
        with bots.engine.connect() as conn:
            assert [conn.execute(select(t).where(t.c.id == "keep")).one() for t in (run_definitions, agent_runs)] == owned
            assert message_deliveries.get_delivery(conn, "keep") == delivery
            assert set(conn.execute(select(messages.c.id, messages.c.content_text).where(messages.c.id.in_([mid, bot_mid])))) == {
                (mid, "before clear"), (bot_mid, "Bot history")}
        caplog.clear()
        assert service.delete_agent_sessions(scope_key=key, session_anchor_prefix="thread:bot") == 0
        _assert_one_skip_warning(caplog, sid)


def _assert_one_skip_warning(caplog, sid):
    records = [r for r in caplog.records if r.name == "storage.sessions_service" and r.levelname == "WARNING"]
    assert len(records) == 1 and sid in records[0].message and records[0].exc_info is None


@pytest.mark.parametrize("action", ["classify", "release"])
def test_failed_reservation_cleanup_never_claims_the_bots_workspace(bots, caplog, action):
    from storage.sessions_service import RESERVATION_ADOPTED, RESERVATION_RESERVED

    bot = bots.create_bot(display_name="Writer")
    sid = bot.session_id
    workspace = paths.get_show_page_dir(sid)
    workspace.mkdir(parents=True, exist_ok=True)  # Empty and otherwise eligible for removal.
    change(bots, sid, workdir=str(workspace))
    before = row(bots, sid)
    assert not before["native_session_id"]
    with closing(SQLiteSessionsService(paths.get_sqlite_state_path())) as service:
        if action == "classify":
            assert service.classify_reserved_agent_session(sid) == RESERVATION_ADOPTED
        else:
            assert service.release_reserved_agent_session(sid, reason="failed reservation") is False
            _assert_one_skip_warning(caplog, sid)
        assert row(bots, sid) == before and workspace.is_dir()
        # Role removal still reserves the id. Deleting its Agent releases that reservation.
        bots.remove_bot(bot.handle)
        assert service.classify_reserved_agent_session(sid) == RESERVATION_ADOPTED
        bots.store.archive(bot.agent.name)
        assert service.classify_reserved_agent_session(sid) == RESERVATION_RESERVED
        mid = message(bots, sid, "retained history")
        assert service.release_reserved_agent_session(sid, reason="cleanup after Agent deletion")
        assert row(bots, sid)["status"] == "archived" and not workspace.exists()
        with bots.engine.connect() as conn:
            assert conn.scalar(select(messages.c.session_id).where(messages.c.id == mid)) == sid
        ordinary = service.reserve_standalone_agent_session(agent_backend="vibey", session_anchor="ordinary")
        assert service.classify_reserved_agent_session(ordinary) == RESERVATION_RESERVED
        assert service.release_reserved_agent_session(ordinary, reason="failed reservation")
        assert service.get_agent_session_by_id(ordinary) is None


def test_orphan_sweep_drops_recorded_bot_without_retrying_its_stamp(bots, tmp_path, monkeypatch):
    from core.scheduled_tasks import ScheduledTaskStore
    from storage.sessions_service import RESERVED_BY_DEFINITION_METADATA_KEY
    from tests.test_scheduled_tasks import _binding_service

    bot = bots.ensure_main_bot()
    store = ScheduledTaskStore()
    task = store.add_task(session_key="", session_policy="create_once", prompt="test", schedule_type="cron",
                          cron="0 * * * *", timezone_name="UTC", deliver_key="slack::channel::C123")
    sid = bot.session_id
    change(bots, sid, metadata_json=json.dumps({"kind": "main", RESERVED_BY_DEFINITION_METADATA_KEY: task.id}))
    before = row(bots, sid)
    assert store.record_orphaned_reservations(task.id, [{"session_id": sid}])
    service = _binding_service(tmp_path, store, [])
    monkeypatch.setattr(service, "_release_reserved_session", lambda *a, **k: pytest.fail("attempted release of a Bot"))
    service._retry_orphaned_reservations(store.get_task(task.id))
    assert ScheduledTaskStore().list_orphaned_reservations(task.id) == []
    # A corrupt stamp on the Bot must not rediscover the same id and rewrite
    # the already-empty definition metadata on every later fire.
    monkeypatch.setattr(store, "record_orphaned_reservations", lambda *a: pytest.fail("retried a resolved entry"))
    service._retry_orphaned_reservations(store.get_task(task.id))
    assert row(bots, sid) == before
