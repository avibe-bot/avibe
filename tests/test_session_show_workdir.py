"""An existing Session follows only the Show workspace named for its own generated id."""
from types import SimpleNamespace

import pytest
from sqlalchemy import event, select

from config import paths
from core.services.agent_run_target import resolve_agent_run_target, resolve_default_agent_workdir
from modules.im import MessageContext
from storage.db import create_sqlite_engine
from storage.importer import ensure_sqlite_state
from storage.models import agent_sessions
from storage.workbench_sessions_service import create_session


@pytest.fixture
def engine(tmp_path, monkeypatch):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path / "current"))
    ensure_sqlite_state()
    engine = create_sqlite_engine()
    yield engine
    engine.dispose()


def reserve(engine, **kwargs):
    with engine.begin() as conn:
        return create_session(conn, scope_id=None, agent_backend="codex", **kwargs)["id"]


def snapshot(engine, sid):
    with engine.connect() as conn:
        return dict(conn.execute(select(agent_sessions).where(agent_sessions.c.id == sid)).mappings().one())


def set_workdir(engine, sid, path):
    with engine.begin() as conn:
        conn.execute(agent_sessions.update().where(agent_sessions.c.id == sid).values(workdir=str(path)))


def resolve(engine, sid):
    context = MessageContext(platform="avibe", channel_id=sid, user_id="workbench",
                             platform_specific={"agent_session_id": sid})
    return resolve_agent_run_target(context, controller=SimpleNamespace(sqlite_engine=engine)).workdir


@pytest.mark.parametrize("remainder", [(), ("src", "example")])
def test_moved_session_follows_its_own_existing_show_directory(engine, tmp_path, remainder):
    sid = reserve(engine, metadata={"unrelated": [1, 2]})
    workspace = paths.get_show_page_dir(sid)
    assert snapshot(engine, sid)["workdir"] == str(workspace)
    destination = workspace.joinpath(*remainder)
    destination.mkdir(parents=True, exist_ok=True)
    former = tmp_path / "former" / "show" / sid
    set_workdir(engine, sid, former.joinpath(*remainder))
    before = snapshot(engine, sid)
    assert resolve(engine, sid) == str(destination)
    assert snapshot(engine, sid) == {**before, "workdir": str(destination)}
    assert not former.parent.exists()

    # A fresh Turn (not a cached target) must do no writer work the second time.
    statements = []
    event.listen(engine, "before_cursor_execute", lambda c, cur, sql, *args: statements.append(sql.upper().strip()))
    assert resolve(engine, sid) == str(destination)
    assert not any(sql.startswith(("BEGIN IMMEDIATE", "UPDATE", "INSERT", "DELETE")) for sql in statements)


@pytest.mark.parametrize("state", ["missing", "file", "redirect"])
def test_unusable_counterpart_does_not_recreate_former_path(engine, tmp_path, state):
    sid = reserve(engine)
    workspace = paths.get_show_page_dir(sid)
    old = tmp_path / "former" / "show" / sid / "src" / "part"
    if state == "file":
        (workspace / "src").touch()
    elif state == "redirect":
        outside = tmp_path / "outside"
        (outside / "part").mkdir(parents=True)
        (workspace / "src").symlink_to(outside, target_is_directory=True)
    set_workdir(engine, sid, old)
    before = snapshot(engine, sid)
    with pytest.raises(RuntimeError, match="workdir is not usable"):
        resolve(engine, sid)
    assert snapshot(engine, sid) == before and not (tmp_path / "former").exists()


def test_existing_former_directory_wins(engine, tmp_path):
    sid = reserve(engine)
    old = tmp_path / "former" / "show" / sid
    old.mkdir(parents=True)
    set_workdir(engine, sid, old)
    before = snapshot(engine, sid)
    assert resolve(engine, sid) == str(old) and snapshot(engine, sid) == before


def test_busy_writer_cannot_hold_up_a_turn_or_persist_a_partial_correction(engine, tmp_path):
    sid = reserve(engine)
    old = tmp_path / "former" / "show" / sid
    set_workdir(engine, sid, old)
    before = snapshot(engine, sid)
    destination = str(paths.get_show_page_dir(sid))
    observed = []

    def record_reservation(conn, cur, sql, *args):
        if sql == "BEGIN IMMEDIATE":
            observed.append(cur.connection.execute("PRAGMA busy_timeout").fetchone()[0])

    with engine.begin() as holder:
        holder.exec_driver_sql("BEGIN IMMEDIATE")
        event.listen(engine, "before_cursor_execute", record_reservation)
        assert resolve(engine, sid) == destination
        event.remove(engine, "before_cursor_execute", record_reservation)
        assert observed == [0] and snapshot(engine, sid) == before
    assert resolve(engine, sid) == destination and not old.exists()
    assert snapshot(engine, sid) == {**before, "workdir": destination}


def test_fork_in_its_sources_show_directory_keeps_the_source_path(engine, tmp_path):
    source = reserve(engine)
    old = tmp_path / "former" / "show" / source
    fork = reserve(engine, workdir=str(old), metadata={"created_via": "session_fork", "fork_source_session_id": source})
    old.rmdir()
    assert fork != source and paths.get_show_page_dir(source).is_dir()
    before = snapshot(engine, fork)
    assert resolve(engine, fork) == str(old) and old.is_dir()
    assert snapshot(engine, fork) == before


@pytest.mark.parametrize("caller", [None, "ses_writer"])
def test_external_bot_shaped_project_remains_the_selected_workspace(engine, tmp_path, caller, monkeypatch):
    from core.bots import BotService

    # A catalogue entry and a real counterpart cannot establish workspace ownership.
    monkeypatch.setattr("core.bots.publish_bots_changed", lambda *_: None)
    monkeypatch.setattr("core.bots.init_bot_repository", lambda *_: False)
    with BotService() as bots:
        bot = bots.create_bot(display_name="Writer")
        assert bot.session_id == "ses_writer"
    (paths.get_vibe_remote_dir() / "bots/writer/work").mkdir()
    project = tmp_path / "my-projects/bots/writer/work"
    controller = SimpleNamespace(config=SimpleNamespace(claude=SimpleNamespace(cwd=str(project))))
    assert resolve_default_agent_workdir(controller, platform="avibe", settings_key="test", session_key="test") == str(project)
    assert project.is_dir()
    metadata = {"created_by": {"kind": "caller_context", "caller": {"session_id": caller}}} if caller else {}
    sid = reserve(engine, workdir=str(project), metadata=metadata)
    project.rmdir()
    before = snapshot(engine, sid)
    assert resolve(engine, sid) == str(project) and project.is_dir()
    assert snapshot(engine, sid) == before
