"""A restored home keeps Bot identity and history, not the former machine's cwd."""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from config import paths
from core.bots import BotService
from core.services.agent_run_target import resolve_agent_run_target
from modules.im import MessageContext
from storage import bot_session_maintenance as maintenance
from storage import workbench_sessions_service as sessions
from storage.bot_session_paths import under_former_home
from storage.db import get_cached_sqlite_engine
from storage.importer import ensure_sqlite_state
from storage.models import agent_sessions, run_definitions, runtime_records


@pytest.fixture
def bots(tmp_path, monkeypatch):
    home = tmp_path / "current-user" / "sample" / "home"
    monkeypatch.setenv("AVIBE_HOME", str(home))
    ensure_sqlite_state()
    get_cached_sqlite_engine()  # The service has already admitted the database before readiness.
    with BotService() as service:
        service.store.ensure_builtin_default_agents([])
        yield service


def row(bots, session_id):
    with bots.engine.connect() as conn:
        return dict(conn.execute(select(agent_sessions).where(agent_sessions.c.id == session_id)).mappings().one())


def change(bots, bot, **fields):
    with bots.engine.begin() as conn:
        conn.execute(agent_sessions.update().where(agent_sessions.c.id == bot.session_id).values(**fields))


def old_dir(bot):
    return f"/Users/former-user/sample/home/bots/{bot.handle}"


def test_start_repairs_every_bot_and_next_turn_uses_current_home(bots, monkeypatch, capsys, in_process_cli_control):
    from core.runtime_activation import RuntimeActivationRegistry
    from core.scheduled_tasks import ScheduledTaskService
    from core.session_turns import SessionTurnManager
    from modules.agents.service import AgentService
    from modules.agents.vibey.agent import VibeyAgent
    from storage.sessions_service import SQLiteSessionsService
    from tests.test_bot_cli import _agent_run

    main = bots.ensure_main_bot()
    custom = [bots.create_bot(display_name=name) for name in ("Writer", "Reader")]
    for bot in [main, *custom]:
        change(bots, bot, workdir=old_dir(bot))
    # The released main row: real catalog id rather than the original opaque id, synthetic users.
    before = row(bots, main.session_id)
    assert [before[k] for k in ("id", "scope_id", "agent_id", "agent_name", "agent_backend", "agent_variant",
                                "session_anchor", "status", "visibility")] == [
        "ses_main", None, main.agent.id, "main", "vibey", "vibey", "ses_main", "active", "foreground"]
    assert json.loads(before["metadata_json"])["kind"] == "main"
    assert set(json.loads(before["metadata_json"])) == {"created_via", "kind"}
    stamp = before["updated_at"]
    with bots.engine.begin() as conn:
        conn.execute(runtime_records.insert().values(id="older", record_type="active_thread", record_key="old",
                     session_anchor=main.session_id, workdir=old_dir(main), payload_json="{}", created_at=stamp, updated_at=stamp))
        conn.execute(run_definitions.insert().values(id="older", definition_type="task", session_id=main.session_id,
                     enabled=1, cwd=old_dir(main), metadata_json=json.dumps({"session_workdir": old_dir(main)}),
                     created_at=stamp, updated_at=stamp))
    monkeypatch.setattr(maintenance, "PAGE_SIZE", 2)  # exercise the second catalog page
    maintenance.repair_existing_bot_sessions()
    controller = SimpleNamespace(sqlite_engine=bots.engine, config=SimpleNamespace(platform="avibe"),
                                 settings_manager=SimpleNamespace(), runtime_activation=RuntimeActivationRegistry(), im_client=None)
    controller.agent_service = AgentService(controller)
    controller.agent_service.agents["vibey"] = VibeyAgent(controller, engine=bots.engine)
    turns = SessionTurnManager(controller)
    for bot in [main, *custom]:
        # Direct reads and runtime ownership succeed before making any ensuring request.
        assert row(bots, bot.session_id)["workdir"] == str(bot.directory)
        context = MessageContext("owner", "home", platform="avibe", platform_specific={"agent_session_id": bot.session_id})
        target = resolve_agent_run_target(context, controller=controller)
        assert (target.agent_session_id, target.workdir) == (bot.session_id, str(bot.directory))
        with turns._runtime_start_owner(bot.session_id, "vibey") as owner:
            assert owner.admitted and owner.workdir == target.workdir
        assert controller.agent_service.agents["vibey"]._session_workdir(bot.session_id) == target.workdir
        assert bots.ensure_home(bot)["id"] == bot.session_id
    bindings = SQLiteSessionsService(paths.get_sqlite_state_path())
    try:
        assert bindings.bind_agent_session_by_id(session_id=main.session_id, native_session_id=main.session_id,
                                                workdir=old_dir(main), vibe_agent_backend="vibey") == main.session_id
    finally:
        bindings.close()
    assert row(bots, main.session_id)["workdir"] == str(main.directory)
    assert ScheduledTaskService._bound_session_workdir(None, SimpleNamespace(session_id=main.session_id)) == str(main.directory)
    monkeypatch.setenv("AVIBE_SESSION_ID", custom[0].session_id)
    result, payload, store = _agent_run(paths.get_vibe_remote_dir(), capsys, ["--bot", "main", "--message", "hello"])
    assert result == 0, payload
    assert store.get_run(payload["run"]["id"])["session_id"] == main.session_id
    with bots.engine.connect() as conn:
        assert conn.scalar(select(runtime_records.c.workdir).where(runtime_records.c.id == "older")) == old_dir(main)
        definition = conn.execute(select(run_definitions).where(run_definitions.c.id == "older")).mappings().one()
        assert definition["cwd"] == json.loads(definition["metadata_json"])["session_workdir"] == old_dir(main)


def test_request_repair_matches_fresh_released_shape_and_second_start_never_writes(bots, monkeypatch):
    main = bots.ensure_main_bot()
    fresh = row(bots, main.session_id)  # Unmodified creation path, including private metadata and the opaque ID.
    monkeypatch.setattr(sessions, "_utc_now_iso", lambda: fresh["updated_at"])
    change(bots, main, workdir=old_dir(main), agent_name="former-name")
    assert bots.ensure_main_bot().session_id == main.session_id
    assert row(bots, main.session_id) == fresh  # Full row, not just the compared fields.
    change(bots, main, workdir=old_dir(main))
    with bots.engine.begin() as conn:
        conn.exec_driver_sql("CREATE TABLE test_writes(id TEXT)")
        conn.exec_driver_sql("CREATE TRIGGER count_updates AFTER UPDATE ON agent_sessions BEGIN INSERT INTO test_writes VALUES (new.id); END")
    maintenance.repair_existing_bot_sessions()
    maintenance.repair_existing_bot_sessions()
    assert row(bots, main.session_id) == fresh
    with bots.engine.connect() as conn:
        assert conn.exec_driver_sql("SELECT id FROM test_writes").scalars().all() == [main.session_id]


def test_oldest_layout_requires_the_actual_builtin_agent(bots):
    main = bots.ensure_main_bot()
    old = bots.store.get_builtin_default_agent_for_backend("vibey")
    change(bots, main, agent_id=old.id, agent_name=old.name, workdir="/former/main/owner")
    maintenance.repair_existing_bot_sessions()
    result = row(bots, main.session_id)
    assert (result["agent_id"], result["agent_name"], result["workdir"]) == (main.agent.id, main.agent.name, str(main.directory))
    unrelated = bots.store.create(name="unrelated", backend="vibey")
    change(bots, main, agent_id=unrelated.id, workdir="/former/main/owner")
    with pytest.raises(sessions.MainSessionInvariantError):
        bots.ensure_main_bot()
    assert row(bots, main.session_id)["agent_id"] == unrelated.id


@pytest.mark.parametrize("damage", ["external", "nested", "same_home_alias", "other_identity", "archived", "metadata", "destination_link"])
def test_refused_row_is_untouched_and_does_not_stop_the_next_bot(bots, damage, caplog, monkeypatch, tmp_path):
    main = bots.ensure_main_bot()
    good = bots.create_bot(display_name="Good")
    fields = {"workdir": old_dir(main)}
    expected = sessions.MainSessionInvariantError
    home = paths.get_vibe_remote_dir()
    if damage == "external":
        fields["workdir"] = str(tmp_path / "elsewhere")
    elif damage == "nested":
        fields["workdir"] = str(home / "extra" / "bots" / "main")
    elif damage == "same_home_alias":
        alias = tmp_path / "alias"
        alias.symlink_to(home, target_is_directory=True)
        monkeypatch.setenv("AVIBE_HOME", str(alias))
        fields["workdir"] = str(alias / "extra" / "bots" / "main")
    elif damage == "other_identity":
        fields["agent_id"] = good.agent.id
    elif damage == "metadata":
        fields["metadata_json"] = '{}'
    elif damage == "archived":
        fields["status"] = "archived"
        expected = sessions.MainSessionArchivedError
    elif damage == "destination_link":
        target = tmp_path / "elsewhere"
        main.directory.rename(target)
        main.directory.symlink_to(target, target_is_directory=True)
    change(bots, main, **fields)
    before = row(bots, main.session_id)
    change(bots, good, workdir=old_dir(good))
    maintenance.repair_existing_bot_sessions()
    assert row(bots, good.session_id)["workdir"] == str(good.directory)
    assert any("maintenance skipped a row" in rec.message and str(home) not in rec.message for rec in caplog.records)
    with pytest.raises(expected):
        bots.ensure_home(main)
    assert row(bots, main.session_id) == before


def test_no_wait_on_real_writer_and_request_repairs_afterwards(bots):
    main = bots.ensure_main_bot()
    change(bots, main, workdir=old_dir(main))
    from time import monotonic

    with bots.engine.begin() as conn:
        conn.exec_driver_sql("BEGIN IMMEDIATE")
        start = monotonic()
        maintenance.repair_existing_bot_sessions()
        assert monotonic() - start < maintenance.PASS_SECONDS
    assert row(bots, main.session_id)["workdir"] == old_dir(main)
    bots.ensure_home(main)
    assert row(bots, main.session_id)["workdir"] == str(main.directory)


def test_empty_catalog_never_visits_a_row_and_deadline_skips_unstarted_work(bots, monkeypatch):
    def unexpected(*args):
        pytest.fail("no row may be visited")

    monkeypatch.setattr(maintenance, "_repair_one", unexpected)
    maintenance.repair_existing_bot_sessions()  # Main Agent exists, but no Session. Never create it.
    with bots.engine.connect() as conn:
        assert conn.execute(select(agent_sessions.c.id)).first() is None
    main = bots.ensure_main_bot()
    change(bots, main, workdir=old_dir(main))
    clock = iter((0.0, 0.0))
    monkeypatch.setattr(maintenance, "monotonic", lambda: next(clock, maintenance.PASS_SECONDS))
    maintenance.repair_existing_bot_sessions()
    assert row(bots, main.session_id)["workdir"] == old_dir(main)


@pytest.mark.parametrize(("stored", "home", "repair"), [
    (r"D:\old\bots\main", "/new", True), (r"\\host\share\bots\main", "/new", True),
    ("//host/share/bots/main", "/new", True), ("/old/bots/main/", r"C:\new", True),
    ("/oldish/bots/main", "/old", True), ("/old/Bots/main", "/new", False),
    (r"C:\new.\nested\bots\main", r"C:\new", False),
    (r"D:\old\bots\Main", "/new", False), (r"c:\NEW\nested\bots\main", r"C:\new", False),
    ("//new/nested/bots/main", "/new", False), ("/NEW/nested/bots/main", "/new", False),
    ("/old/../foreign/bots/main", "/new", False), (r"C:old\bots\main", "/new", False),
    ("relative/bots/main", "/new", False), (r"\\?\D:\old\bots\main", "/new", False),
    ("/old/bots/other", "/new", False), ("/new/bots/main/", "/new", False),
])
def test_parse_the_stored_syntax_without_accessing_the_former_directory(stored, home, repair):
    assert under_former_home(stored, ("bots", "main"), (home,)) is repair


def test_service_schedules_one_pass_off_loop_and_cannot_fail_start(monkeypatch, caplog):
    import asyncio
    import threading

    from core.controller import Controller

    controller = Controller.__new__(Controller)
    started, release = threading.Event(), threading.Event()
    calls = []

    def maintenance_fault():
        calls.append(threading.current_thread())
        started.set()
        # Simulate a slow filesystem, then an exception containing a private path.
        if not release.wait(2):
            raise AssertionError("start waited on its worker")
        raise OSError("private/path")

    monkeypatch.setattr("vibe.runtime.service_instance_lock_attached_to_process", lambda: True)
    monkeypatch.setattr("core.controller.current_process_owns_service_instance", lambda: True)
    monkeypatch.setattr(maintenance, "repair_existing_bot_sessions", maintenance_fault)

    async def schedule():
        controller._schedule_bot_session_maintenance()
        first = controller._bot_session_maintenance
        try:
            assert await asyncio.to_thread(started.wait, 1)
            controller._schedule_bot_session_maintenance()
            assert controller._bot_session_maintenance is first and not first.done()
        finally:
            release.set()
        await first

    asyncio.run(schedule())
    assert len(calls) == 1 and calls[0] is not threading.current_thread()
    assert "Bot Session maintenance unavailable (OSError)" in caplog.text and "private/path" not in caplog.text


def test_present_home_can_be_a_symlink(bots, tmp_path, monkeypatch):
    main = bots.ensure_main_bot()
    present = main.directory
    alias = tmp_path / "linked-home"
    alias.symlink_to(paths.get_vibe_remote_dir(), target_is_directory=True)
    monkeypatch.setenv("AVIBE_HOME", str(alias))
    change(bots, main, workdir=r"D:\old\bots\main" + "\\")
    assert bots.ensure_home(main)["id"] == main.session_id
    assert Path(row(bots, main.session_id)["workdir"]) == present
