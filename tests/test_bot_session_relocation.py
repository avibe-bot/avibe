"""A restored home keeps Bot identity and history, not the former machine's cwd."""
from __future__ import annotations

import json
from pathlib import Path
from threading import Event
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
    monkeypatch.setattr(maintenance, "current_process_owns_service_instance", lambda: True)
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


def test_old_chat_wins_even_after_interrupted_maintenance_and_downgrade(bots, monkeypatch):
    from storage.session_reclaim import SESSION_SETTINGS_OVERRIDE_KEY

    main = bots.ensure_main_bot()
    bots.store.update(main.agent.name, model="old", reasoning_effort="low")
    second = bots.create_bot(display_name="Peer", model="peer", reasoning_effort="high")
    # A previous release left a removed model, an intentional null effort, and an inheriting chat.
    change(bots, main, model="gone", reasoning_effort=None, metadata_json=json.dumps({
        "kind": "main", "speed": "fast", SESSION_SETTINGS_OVERRIDE_KEY: ["reasoning_effort"], "keep": 1,
    }))
    change(bots, second, model=None, reasoning_effort=None, metadata_json='{"kind":"bot"}')
    cancel = Event()
    repair = maintenance._repair_one

    def stop_after_one(*args):
        repair(*args)
        cancel.set()

    with bots.engine.connect() as conn:
        assert sessions.get_session(conn, main.session_id)["model"] == "gone"
    with monkeypatch.context() as patch:
        patch.setattr(maintenance, "_repair_one", stop_after_one)
        maintenance.repair_existing_bot_sessions(cancel)
    agent = bots.store.get_main_bot_agent()
    assert (agent.model, agent.reasoning_effort) == ("gone", None)
    assert row(bots, second.session_id)["model"] is None
    maintenance.repair_existing_bot_sessions(Event())
    merged = row(bots, second.session_id)
    assert (merged["model"], merged["reasoning_effort"]) == ("peer", "high")
    with bots.engine.connect() as conn:
        session = sessions.get_session(conn, main.session_id)
        assert (session["model"], session["reasoning_effort"], session["speed"], session["metadata"]["keep"]) == (
            "gone", None, "fast", 1,
        )
    with monkeypatch.context() as patch:
        patch.setattr(maintenance, "try_admitted_sqlite_writer", lambda: pytest.fail("second pass wrote"))
        maintenance.repair_existing_bot_sessions(Event())
    change(bots, second, model="older-binary")
    maintenance.repair_existing_bot_sessions(Event())
    assert bots.store.get_by_id(second.agent.id).model == "older-binary"
    # A settings-only edit on the older version did not change what chat ran on.
    with bots.engine.begin() as conn:
        conn.exec_driver_sql("UPDATE agents SET model='old-settings', reasoning_effort='high' WHERE id=?", (main.agent.id,))
    maintenance.repair_existing_bot_sessions(Event())
    agent = bots.store.get_main_bot_agent()
    assert (agent.model, agent.reasoning_effort) == ("gone", None)


def test_seed_cannot_replace_a_chat_choice_before_the_first_maintenance_pass(bots):
    main = bots.ensure_main_bot()
    change(bots, main, model="  chat  ", reasoning_effort="   ")
    agent = bots.store.update(main.agent.name, model="seed", reasoning_effort="high", only_if_model_unset=True)
    assert (agent.model, agent.reasoning_effort) == ("chat", None)
    assert row(bots, main.session_id)["model"] == "chat"


def test_first_turn_materialization_and_retired_route_notify_after_commit(bots, monkeypatch):
    from storage import sessions_service

    bot = bots.create_bot(display_name="Writer")
    service = sessions_service.SQLiteSessionsService(paths.get_sqlite_state_path())
    changes = []

    def capture(handle):
        changes.append((handle, bots.store.require(bot.agent.name).model, row(bots, bot.session_id)["model"]))

    monkeypatch.setattr(sessions_service, "publish_bots_changed", capture)
    try:
        assert service.materialize_agent_session_route(bot.session_id, model="one", reasoning_effort="high")
        assert service.succeed_retired_session_route(bot.session_id, expected_route={"model": "one"},
                                                     model=("one", "two"), reasoning_effort=("high", "low"))
        assert not service.succeed_retired_session_route(bot.session_id, expected_route={"model": "one"},
                                                         model=("one", "stale"))
    finally:
        service.close()
    assert changes == [(bot.handle, "one", "one"), (bot.handle, "two", "two")]
    assert bots.store.require(bot.agent.name).reasoning_effort == "low"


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
    maintenance.repair_existing_bot_sessions(Event())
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
    maintenance.repair_existing_bot_sessions(Event())
    maintenance.repair_existing_bot_sessions(Event())
    assert row(bots, main.session_id) == fresh
    with bots.engine.connect() as conn:
        assert conn.exec_driver_sql("SELECT id FROM test_writes").scalars().all() == [main.session_id]


def test_genuine_legacy_row_without_dedicated_agent_waits_for_owner(tmp_path, monkeypatch):
    from storage.agent_session_rows import create_agent_session_row

    monkeypatch.setenv("AVIBE_HOME", str(tmp_path / "restored"))
    monkeypatch.setattr(maintenance, "current_process_owns_service_instance", lambda: True)
    ensure_sqlite_state()
    get_cached_sqlite_engine()
    with BotService() as bots:
        old = bots.store.ensure_builtin_default_agent(backend="vibey")
        assert bots.store.get_main_bot_agent() is None
        with bots.engine.begin() as conn:
            create_agent_session_row(conn, scope_id=None, session_id="ses_main", session_anchor="ses_main",
                                     agent_id=old.id, agent_name=old.name, agent_backend="vibey", agent_variant="vibey",
                                     workdir="/former/main/owner", metadata={"kind": "main"})
        before = row(bots, "ses_main")
        maintenance.repair_existing_bot_sessions(Event())
        assert bots.store.get_main_bot_agent() is None and row(bots, "ses_main") == before
        main = bots.ensure_main_bot()
        corrected = row(bots, "ses_main")
        assert main.agent.id != old.id
        assert (corrected["agent_id"], corrected["agent_name"], corrected["workdir"]) == (
            main.agent.id, main.agent.name, str(main.directory))


def test_oldest_layout_requires_the_actual_builtin_agent(bots):
    main = bots.ensure_main_bot()
    old = bots.store.get_builtin_default_agent_for_backend("vibey")
    change(bots, main, agent_id=old.id, agent_name=old.name, workdir="/former/main/owner")
    maintenance.repair_existing_bot_sessions(Event())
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
    fields = {"workdir": old_dir(main), "metadata_json": '{"kind":"main","keep":[7]}'}
    from storage import messages_service
    from storage.models import messages
    with bots.engine.begin() as conn:
        message = messages_service.append(conn, scope_id=None, session_id=main.session_id,
                                          platform="avibe", author="user", text="from the former home")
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
        fields["metadata_json"] = '{"keep":[7]}'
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
    maintenance.repair_existing_bot_sessions(Event())
    assert row(bots, good.session_id)["workdir"] == str(good.directory)
    assert any("maintenance skipped a row" in rec.message and str(home) not in rec.message for rec in caplog.records)
    assert row(bots, main.session_id) == before  # Startup remains relocation-only.
    if damage in {"archived", "metadata"}:
        checked = bots.ensure_home(main)
        assert checked["id"] == main.session_id and checked["workdir"] == str(main.directory)
        assert (checked["status"], checked["visibility"], checked["metadata"]) == ("active", "foreground", {"kind": "main", "keep": [7]})
        with bots.engine.connect() as conn:
            assert conn.execute(select(messages.c.id, messages.c.content_text).where(messages.c.session_id == main.session_id)).all() == [
                (message["id"], "from the former home")]
    else:
        with pytest.raises(expected):
            bots.ensure_home(main)
        assert row(bots, main.session_id) == before


def test_healthy_pass_under_writer_lock_never_requests_a_writer(bots, monkeypatch, caplog):
    main = bots.ensure_main_bot()
    other = bots.create_bot(display_name="Other")
    before = [row(bots, bot.session_id) for bot in (main, other)]
    monkeypatch.setattr(maintenance, "try_admitted_sqlite_writer", lambda: pytest.fail("healthy row requested a writer"))
    with bots.engine.begin() as writer:
        writer.exec_driver_sql("BEGIN IMMEDIATE")
        maintenance.repair_existing_bot_sessions(Event())
    assert [row(bots, bot.session_id) for bot in (main, other)] == before
    assert not [r for r in caplog.records if r.name == maintenance.__name__]


@pytest.mark.parametrize("when", ["before", "between", "lease_lost"])
def test_no_new_row_after_cancellation_or_lease_loss(bots, monkeypatch, when):
    main, other = bots.ensure_main_bot(), bots.create_bot(display_name="Other")
    for bot in (main, other):
        change(bots, bot, workdir=old_dir(bot))
    cancel = Event()
    if when == "before":
        cancel.set()
        monkeypatch.setattr(maintenance, "get_cached_sqlite_engine", lambda **_: pytest.fail("cancelled pass opened DB"))
    original = maintenance._apply_bot_session_repairs
    applied = []

    def apply(conn, session_id, repairs):
        original(conn, session_id, repairs)
        applied.append(session_id)
        if when == "between":
            cancel.set()

    monkeypatch.setattr(maintenance, "_apply_bot_session_repairs", apply)
    monkeypatch.setattr(maintenance, "current_process_owns_service_instance", lambda: when != "lease_lost" or not applied)
    maintenance.repair_existing_bot_sessions(cancel)
    assert applied == ([] if when == "before" else [main.session_id])
    assert row(bots, main.session_id)["workdir"] == (old_dir(main) if when == "before" else str(main.directory))
    assert row(bots, other.session_id)["workdir"] == old_dir(other)


@pytest.mark.parametrize("read_fails", [False, True])
def test_shared_reader_progress_handler_is_removed_even_on_failure(bots, monkeypatch, caplog, read_fails):
    from sqlalchemy import event

    bots.ensure_main_bot()
    engine = get_cached_sqlite_engine(read_only=True)
    handles = []
    cancel = Event()
    if read_fails:
        def bad_read(conn, _after):
            conn.exec_driver_sql("SELECT * FROM no_such_fixture_table")
        monkeypatch.setattr(maintenance, "_candidates", bad_read)

    def checkout(connection, *_):
        handles.append(connection)

    event.listen(engine, "checkout", checkout)
    try:
        maintenance.repair_existing_bot_sessions(cancel)
        cancel.set()  # A leaked handler would now interrupt the next borrower's long SELECT.
        with engine.connect() as conn:
            assert conn.exec_driver_sql("WITH RECURSIVE n(x) AS (VALUES(1) UNION ALL SELECT x+1 FROM n WHERE x<512) "
                                        "SELECT max(x) FROM n").scalar_one() == 512
        assert len(handles) == 2 and handles[0] is handles[1]
    finally:
        event.remove(engine, "checkout", checkout)
    assert len([r for r in caplog.records if r.name == maintenance.__name__]) == int(read_fails)


def test_writer_rechecks_authority_without_resolving_paths(bots, monkeypatch):
    from contextlib import contextmanager

    main = bots.ensure_main_bot()
    change(bots, main, workdir=old_dir(main))
    writer = maintenance.try_admitted_sqlite_writer
    entered = []

    @contextmanager
    def raced_writer():
        # The owner moved this row elsewhere after screening. The writer must refuse it.
        change(bots, main, workdir="/another/project")
        with writer() as conn, monkeypatch.context() as guard:
            def unexpected(*args, **kwargs):
                pytest.fail("path or service-lease lookup inside Bot repair transaction")
            guard.setattr(maintenance, "current_process_owns_service_instance", unexpected)
            guard.setattr(Path, "lstat", unexpected)
            guard.setattr("os.path.realpath", unexpected)
            entered.append(True)
            yield conn

    monkeypatch.setattr(maintenance, "try_admitted_sqlite_writer", raced_writer)
    maintenance.repair_existing_bot_sessions(Event())
    assert entered == [True] and row(bots, main.session_id)["workdir"] == "/another/project"


def test_no_wait_on_real_writer_and_request_repairs_afterwards(bots, monkeypatch, caplog):
    main = bots.ensure_main_bot()
    change(bots, main, workdir=old_dir(main))
    from time import monotonic

    with bots.engine.begin() as conn:
        conn.exec_driver_sql("BEGIN IMMEDIATE")
        cancel = Event()
        monkeypatch.setattr(cancel, "wait", lambda seconds: True)  # Stop at the first pause.
        caplog.set_level("INFO", logger=maintenance.__name__)
        start = monotonic()
        maintenance.repair_existing_bot_sessions(cancel)
        assert monotonic() - start < maintenance.PASS_SECONDS
        assert "aligned=0 left=1" in caplog.text
    assert row(bots, main.session_id)["workdir"] == old_dir(main)
    bots.ensure_home(main)
    assert row(bots, main.session_id)["workdir"] == str(main.directory)


def test_empty_catalog_never_visits_a_row_and_deadline_skips_unstarted_work(bots, monkeypatch):
    def unexpected(*args):
        pytest.fail("no row may be visited")

    monkeypatch.setattr(maintenance, "_repair_one", unexpected)
    maintenance.repair_existing_bot_sessions(Event())  # Main Agent exists, but no Session. Never create it.
    with bots.engine.connect() as conn:
        assert conn.execute(select(agent_sessions.c.id)).first() is None
    main = bots.ensure_main_bot()
    change(bots, main, workdir=old_dir(main))
    clock = iter((0.0, 0.0))
    monkeypatch.setattr(maintenance, "monotonic", lambda: next(clock, maintenance.RETRY_SECONDS))
    maintenance.repair_existing_bot_sessions(Event())
    assert row(bots, main.session_id)["workdir"] == old_dir(main)


def test_busy_writer_is_retried_after_release(bots, monkeypatch, caplog):
    main = bots.ensure_main_bot()
    change(bots, main, model="chat")
    cancel = Event()
    caplog.set_level("INFO", logger=maintenance.__name__)
    with bots.engine.connect() as writer:
        writer.exec_driver_sql("BEGIN IMMEDIATE")
        monkeypatch.setattr(cancel, "wait", lambda seconds: writer.rollback())
        maintenance.repair_existing_bot_sessions(cancel)
    assert bots.store.get_main_bot_agent().model == "chat"
    assert "aligned=1 left=0" in caplog.text
    maintenance.repair_existing_bot_sessions(Event())
    assert "aligned=0 left=0" in caplog.text


def test_ready_worker_survives_a_slow_first_read_and_a_busy_writer_after_two_pairs(bots, monkeypatch, caplog):
    from core.controller import Controller

    roster = [bots.ensure_main_bot()] + [bots.create_bot(display_name=f"Peer {i}") for i in range(5)]
    for bot in roster:
        change(bots, bot, model="chat")
    controller = Controller.__new__(Controller)
    controller._bot_session_maintenance = None
    controller._bot_session_cancel = Event()
    monkeypatch.setattr("vibe.runtime.service_instance_lock_attached_to_process", lambda: True)
    monkeypatch.setattr("core.controller.current_process_owns_service_instance", lambda: True)
    changes, pauses, reads = [], [], []
    candidates, writer = maintenance._candidates, maintenance.try_admitted_sqlite_writer

    def slow_list(conn, after):
        reads.append(after)  # The first read alone takes longer than a write's entire budget.
        return candidates(conn, after)

    def busy_after_two():
        if len(changes) == 2 and not pauses:
            raise TimeoutError
        return writer()

    monkeypatch.setattr(maintenance, "_candidates", slow_list)
    monkeypatch.setattr(maintenance, "try_admitted_sqlite_writer", busy_after_two)
    monkeypatch.setattr(maintenance, "publish_bots_changed", changes.append)
    monkeypatch.setattr(maintenance, "monotonic", lambda: float(len(reads) + len(pauses)))
    monkeypatch.setattr(controller._bot_session_cancel, "wait", lambda seconds: pauses.append(len(changes)) or len(pauses) > 1)
    caplog.set_level("INFO", logger=maintenance.__name__)
    controller._schedule_bot_session_maintenance()
    controller._bot_session_maintenance.join(5)
    assert not controller._bot_session_maintenance.is_alive() and reads == [None] and pauses == [2]
    assert [bots.store.get_by_id(bot.agent.id).model for bot in roster] == ["chat"] * 6
    assert caplog.text.count("aligned=6 left=0") == 1


@pytest.mark.parametrize(("stored", "home", "repair"), [
    (r"D:\old\bots\main", "/new", True), (r"\\host\share\bots\main", "/new", True),
    ("//host/share/bots/main", "/new", True), ("/old/bots/main/", r"C:\new", True),
    ("/oldish/bots/main", "/old", True), ("/old/Bots/main", "/new", False),
    (r"C:\new.\nested\bots\main", r"C:\new", False),
    (r"D:\old\bots\Main", "/new", False), (r"c:\NEW\nested\bots\main", r"C:\new", False),
    ("//new/nested/bots/main", "/new", False), ("/NEW/nested/bots/main", "/new", False),
    ("/old/../foreign/bots/main", "/new", False), (r"C:old\bots\main", "/new", False),
    ("relative/bots/main", "/new", False), (r"\\?\D:\old\bots\main", "/new", False),
    ("/Users/Jos\u00e9/home/nested/bots/main", "/Users/Jose\u0301/home", False),
    (r"C:\new\nested\bots\main", r"\\?\C:\new", False),
    ("/old/bots/other", "/new", False), ("/new/bots/main/", "/new", False),
])
def test_parse_the_stored_syntax_without_accessing_the_former_directory(stored, home, repair):
    assert under_former_home(stored, ("bots", "main"), (home,)) is repair


def test_service_schedules_one_pass_off_loop_and_cannot_fail_start(monkeypatch, caplog):
    import asyncio
    import threading

    from core.controller import Controller

    controller = Controller.__new__(Controller)
    controller._bot_session_maintenance = None
    controller._bot_session_cancel = Event()
    started, release = threading.Event(), threading.Event()
    calls = []

    def maintenance_fault(cancel):
        assert cancel is controller._bot_session_cancel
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
            assert controller._bot_session_maintenance is first and first.is_alive() and first.daemon
            controller.request_shutdown()
            assert controller._bot_session_cancel.is_set() and first.is_alive()
        finally:
            release.set()
        await asyncio.to_thread(first.join, 1)  # Only the test joins its worker.
        assert not first.is_alive()

    asyncio.run(schedule())
    assert len(calls) == 1 and calls[0] is not threading.current_thread()
    assert "Bot Session maintenance unavailable (OSError)" in caplog.text and "private/path" not in caplog.text


def test_sync_cleanup_signals_bot_worker_before_other_cleanup():
    from core.controller import Controller

    controller = Controller.__new__(Controller)
    controller._bot_session_cancel = Event()

    class StopAtNextCleanupStep(Exception):
        pass

    def stop():
        assert controller._bot_session_cancel.is_set()
        raise StopAtNextCleanupStep

    controller.mcp_runtime = SimpleNamespace(stop=stop)
    with pytest.raises(StopAtNextCleanupStep):
        controller.cleanup_sync()


def test_present_home_can_be_a_symlink(bots, tmp_path, monkeypatch):
    main = bots.ensure_main_bot()
    present = main.directory
    alias = tmp_path / "linked-home"
    alias.symlink_to(paths.get_vibe_remote_dir(), target_is_directory=True)
    monkeypatch.setenv("AVIBE_HOME", str(alias))
    change(bots, main, workdir=r"D:\old\bots\main" + "\\")
    assert bots.ensure_home(main)["id"] == main.session_id
    assert Path(row(bots, main.session_id)["workdir"]) == present
