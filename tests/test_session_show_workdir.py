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
from storage.settings_service import upsert_scope
from storage.workbench_sessions_service import create_session, update_session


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


@pytest.mark.parametrize("state", ["missing", "file", "redirect", "show_link", "id_link"])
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
    elif state in ("show_link", "id_link"):
        (workspace / "src/part").mkdir(parents=True)
        link = workspace.parent if state == "show_link" else workspace
        outside = tmp_path / "outside"
        link.rename(outside)
        link.symlink_to(outside, target_is_directory=True)
        assert (workspace / "src/part").is_dir()  # The target exists, but is outside the home.
    set_workdir(engine, sid, old)
    before = snapshot(engine, sid)
    with pytest.raises(RuntimeError, match="workdir is not usable"):
        resolve(engine, sid)
    assert snapshot(engine, sid) == before and not (tmp_path / "former").exists()


@pytest.mark.parametrize("counterpart", [True, False], ids=["present", "absent"])
@pytest.mark.parametrize("obstruction", ["permission", "file_parent"])
def test_unreachable_former_home_checks_the_counterpart(engine, tmp_path, obstruction, counterpart):
    sid = reserve(engine)
    workspace = paths.get_show_page_dir(sid)
    if not counterpart:
        workspace.rmdir()
    former = tmp_path / "former"
    old = former / "show" / sid
    set_workdir(engine, sid, old)
    before = snapshot(engine, sid)
    if obstruction == "permission":
        old.mkdir(parents=True)
        mode = former.stat().st_mode
        former.chmod(0)
    else:
        former.write_bytes(b"not a directory")
    try:
        if obstruction == "permission":
            try:
                old.stat()
            except PermissionError:
                pass
            else:
                pytest.skip("Host permits traversal despite chmod(0); file-parent cases run independently")
        if counterpart:
            assert resolve(engine, sid) == str(workspace)
            assert snapshot(engine, sid) == {**before, "workdir": str(workspace)}
        else:
            with pytest.raises(RuntimeError, match="workdir is not usable"):
                resolve(engine, sid)
            assert snapshot(engine, sid) == before and not workspace.exists()
    finally:
        if obstruction == "permission":
            former.chmod(mode)
    if obstruction == "permission":
        assert old.is_dir() and not list(old.iterdir())
    else:
        assert former.read_bytes() == b"not a directory"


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


@pytest.mark.parametrize("winner", ["archive", "different_workdir"])
def test_writer_winning_before_reservation_is_not_overwritten(engine, tmp_path, winner):
    sid = reserve(engine)
    old = tmp_path / "former" / "show" / sid
    set_workdir(engine, sid, old)
    before = snapshot(engine, sid)
    chosen = tmp_path / "chosen"
    change = {"status": "archived"} if winner == "archive" else {"workdir": str(chosen)}

    def commit_winner(conn, cur, sql, *args):
        if sql == "BEGIN IMMEDIATE":  # The reader has selected the old row but does not yet own the writer.
            with engine.begin() as other:
                other.execute(agent_sessions.update().where(agent_sessions.c.id == sid).values(**change))

    event.listen(engine, "before_cursor_execute", commit_winner)
    try:
        if winner == "archive":
            with pytest.raises(LookupError, match="target does not exist"):
                resolve(engine, sid)
        else:
            with pytest.raises(RuntimeError, match="workdir is not usable"):
                resolve(engine, sid)
    finally:
        event.remove(engine, "before_cursor_execute", commit_winner)
    assert snapshot(engine, sid) == {**before, **change} and not old.exists()
    if winner == "different_workdir":
        assert not chosen.exists()
        assert resolve(engine, sid) == str(chosen)  # A fresh turn follows the winning row.


def test_scope_and_anchor_lookup_follows_the_existing_sessions_show_directory(engine, tmp_path):
    sid = reserve(engine)
    with engine.begin() as conn:
        scope = upsert_scope(conn, "slack", "channel", "C123", now="2026-06-04T05:00:00Z")
        update_session(conn, sid, scope_id=scope)
    old = tmp_path / "former" / "show" / sid
    set_workdir(engine, sid, old)
    before = snapshot(engine, sid)
    context = MessageContext(platform="slack", channel_id="C123", user_id="U1")  # No explicit Session ID.
    target = resolve_agent_run_target(context, controller=SimpleNamespace(sqlite_engine=engine),
                                      base_session_id=before["session_anchor"])
    assert target.agent_session_id == sid and target.workdir == str(paths.get_show_page_dir(sid))
    assert snapshot(engine, sid) == {**before, "workdir": target.workdir} and not old.exists()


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


def test_stale_snapshot_does_not_hide_an_applicable_scope(tmp_path):
    import json
    from core.services.agent_run_target import session_project_base_from_row
    from storage.agent_session_rows import SESSION_PROJECT_BASE_METADATA_KEY

    row = {"metadata_json": json.dumps({SESSION_PROJECT_BASE_METADATA_KEY: str(tmp_path / "old")}),
           "_scope_workdir": str(tmp_path / "new")}
    assert session_project_base_from_row(row, str(tmp_path / "new" / "sub")) == str(tmp_path / "new")
    assert session_project_base_from_row(row, str(tmp_path / "alias")) == str(tmp_path / "old")
