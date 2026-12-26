"""The desktop mini's legacy and stable main-session contracts."""

from __future__ import annotations

from pathlib import Path

import pytest

from storage.importer import ensure_sqlite_state
from tests.ui_server_test_helpers import csrf_headers
from vibe.ui_server import app


@pytest.fixture()
def state(monkeypatch, tmp_path):
    from core.vibe_agents import VibeAgentStore

    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    ensure_sqlite_state()
    store = VibeAgentStore()
    try:
        store.ensure_builtin_default_agents([])
        vibey = store.get_builtin_default_agent_for_backend("vibey")
    finally:
        store.close()
    assert vibey is not None
    yield tmp_path, vibey


def _project(tmp_path, name: str):
    from storage.db import create_sqlite_engine
    from storage.projects_service import create_project

    folder = tmp_path / name
    folder.mkdir()
    with create_sqlite_engine().begin() as conn:
        return create_project(conn, str(folder), display_name=name)


def _context(principal: str):
    from vibe.authorization import AuthorizationContext, instance_owner_context

    if principal == "local":
        return instance_owner_context()
    return AuthorizationContext(instance_role="owner", is_remote=True, subject=principal.removeprefix("remote:"))


def _ensure(principal: str, agent_name: str):
    from storage.db import create_sqlite_engine
    from storage.workbench_sessions_service import ensure_desktop_mini_session

    with create_sqlite_engine().begin() as conn:
        return ensure_desktop_mini_session(
            conn,
            agent_name=agent_name,
            title="Vibey",
            authorization_context=_context(principal),
        )


def _ensure_main(principal: str):
    """The main Bot's ``ses_main``, through the one path every surface uses (``core.bots``)."""
    from core.bots import BotService
    from storage.db import create_sqlite_engine
    from storage.workbench_sessions_service import MAIN_SESSION_ID, get_session

    with BotService() as service:
        service.ensure_main_bot(authorization_context=_context(principal))
    with create_sqlite_engine().connect() as conn:
        return get_session(conn, MAIN_SESSION_ID, authorization_context=_context(principal))


def _main_agent():
    from core.vibe_agents import VibeAgentStore

    store = VibeAgentStore()
    try:
        agent = store.get_main_bot_agent()
    finally:
        store.close()
    assert agent is not None
    return agent


def _touch(project_id: str, when: str) -> None:
    from sqlalchemy import update

    from storage.db import create_sqlite_engine
    from storage.models import scopes

    with create_sqlite_engine().begin() as conn:
        conn.execute(update(scopes).where(scopes.c.native_id == project_id).values(last_seen_at=when))


def test_first_use_creates_a_vibey_session_in_the_most_recent_project_then_reuses_it(state):
    tmp_path, vibey = state
    older = _project(tmp_path, "older")
    recent = _project(tmp_path, "recent")
    _touch(older["id"], "2026-01-01T00:00:00Z")
    _touch(recent["id"], "2026-10-01T00:00:00Z")

    first = _ensure("local", vibey.name)
    assert first["project_id"] == recent["id"]
    assert first["agent_name"] == vibey.name
    assert first["agent_backend"] == "vibey"
    assert first["visibility"] == "foreground"

    # Recency moving later does not move the conversation.
    _touch(older["id"], "2026-12-01T00:00:00Z")
    assert _ensure("local", vibey.name)["id"] == first["id"]


def test_each_principal_gets_its_own_session(state):
    tmp_path, vibey = state
    _project(tmp_path, "p")
    mine = _ensure("local", vibey.name)
    theirs = _ensure("remote:someone", vibey.name)
    assert mine["id"] != theirs["id"]
    assert _ensure("remote:someone", vibey.name)["id"] == theirs["id"]


def test_an_archived_session_is_replaced(state):
    from storage.db import create_sqlite_engine
    from storage.workbench_sessions_service import archive_session

    tmp_path, vibey = state
    _project(tmp_path, "p")
    first = _ensure("local", vibey.name)
    with create_sqlite_engine().begin() as conn:
        archive_session(conn, first["id"])
    second = _ensure("local", vibey.name)
    assert second["id"] != first["id"]
    assert second["status"] == "active"


def test_without_a_chat_project_there_is_no_session(state):
    from storage.workbench_sessions_service import NoChatProjectError

    _tmp_path, vibey = state
    with pytest.raises(NoChatProjectError):
        _ensure("local", vibey.name)


def test_route_returns_the_session_with_its_chat_grant(state):
    tmp_path, _vibey = state
    _project(tmp_path, "p")
    client = app.test_client()
    first = client.post("/api/desktop-mini/session", json={}, headers=csrf_headers(client))
    assert first.status_code == 200, first.get_json()
    body = first.get_json()
    assert body["agent_backend"] == "vibey"
    assert body["capabilities"] == {"can_chat": True}
    again = client.post("/api/desktop-mini/session", json={}, headers=csrf_headers(client))
    assert again.get_json()["id"] == body["id"]


def test_route_explains_a_missing_project(state):
    client = app.test_client()
    response = client.post("/api/desktop-mini/session", json={}, headers=csrf_headers(client))
    assert response.status_code == 409
    assert response.get_json()["error"]["code"] == "no_chat_project"


def test_main_session_is_created_reused_and_recreated_without_a_project(state):
    from sqlalchemy import delete

    from config import paths
    from storage.db import create_sqlite_engine
    from storage.models import agent_sessions
    from storage.workbench_sessions_service import MAIN_SESSION_ID

    tmp_path, _vibey = state
    first = _ensure_main("local")
    main = _main_agent()
    assert first["id"] == MAIN_SESSION_ID
    assert first["scope_id"] is None
    assert (first["agent_id"], first["agent_name"]) == (main.id, main.name)
    assert first["agent_backend"] == "vibey"
    assert first["metadata"]["kind"] == "main"
    expected_workdir = str(paths.get_vibe_remote_dir() / "bots" / "main")
    assert first["workdir"] == expected_workdir
    assert (tmp_path / "bots" / "main" / ".git").is_dir()
    assert _ensure_main("local")["id"] == first["id"]
    remote = _ensure_main("remote:3c6111ab")
    assert remote["id"] == first["id"]
    assert remote["workdir"] == expected_workdir

    with create_sqlite_engine().begin() as conn:
        conn.execute(delete(agent_sessions).where(agent_sessions.c.id == MAIN_SESSION_ID))
    rebuilt = _ensure_main("local")
    assert rebuilt["id"] == MAIN_SESSION_ID
    assert rebuilt["workdir"] == first["workdir"]


@pytest.mark.parametrize("archived", [False, True])
@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("scope_id", "existing-project"),
        ("agent_backend", "claude"), ("agent_backend", ""),
        ("agent_variant", "claude"), ("agent_variant", ""),
        ("session_anchor", "ses_other"), ("session_anchor", "archived:ses_other"),
        ("session_anchor", "ses_main:superseded:ses_main"),
        ("workdir", "/tmp/not-the-main-workdir"),
        ("metadata_json", "[]"), ("metadata_json", "not-json"),
    ],
)
def test_existing_main_session_refuses_without_partial_repairs(state, field, value, archived):
    from sqlalchemy import select, update

    from storage.db import create_sqlite_engine
    from storage.models import agent_sessions
    from storage.workbench_sessions_service import MainSessionArchivedError, MainSessionInvariantError

    tmp_path, _vibey = state
    first = _ensure_main("local")
    if field == "scope_id":
        value = _project(tmp_path, "invariant-scope")["scope_id"]
    engine = create_sqlite_engine()
    target = agent_sessions.c.id == first["id"]
    with engine.begin() as conn:
        conn.execute(update(agent_sessions).where(target).values(
            status="archived" if archived else "active", visibility="background", **{field: value}))
        before = conn.execute(select(agent_sessions).where(target)).one()

    with pytest.raises(MainSessionArchivedError if archived else MainSessionInvariantError) as exc:
        _ensure_main("local")
    assert exc.value.code == ("main_session_archived" if archived else "main_session_invalid")
    with engine.connect() as conn:
        assert conn.execute(select(agent_sessions).where(target)).one() == before
    response = app.test_client().get("/api/sessions/main")
    assert response.status_code == 409
    assert response.get_json()["error"]["code"] == exc.value.code


def test_the_released_main_session_shape_is_rewritten_in_place(state):
    """``bots.md`` D9: ``ses_main`` on the built-in Vibey Agent in ``~/.avibe/main/owner`` moves to the main Bot.

    The row keeps its id, history, and settings; only its Agent and workdir change. No data moves with it.
    """
    from sqlalchemy import select

    from config import paths
    from storage.db import create_sqlite_engine
    from storage.models import agent_sessions, messages
    from storage import messages_service
    from storage.workbench_sessions_service import MAIN_SESSION_ID, create_session

    tmp_path, vibey = state
    legacy_workdir = paths.get_vibe_remote_dir() / "main" / "owner"
    legacy_workdir.mkdir(parents=True)
    (legacy_workdir / "notes.md").write_text("kept where it is\n")
    with create_sqlite_engine().begin() as conn:
        create_session(
            conn,
            scope_id=None,
            session_id=MAIN_SESSION_ID,
            agent_backend="",
            agent_name=vibey.name,
            title="Vibey · Desktop mini",
            model="legacy-model",
            workdir=str(legacy_workdir),
            metadata={"kind": "main"},
            workdir_prepared=True,
        )
        messages_service.append(
            conn, scope_id=None, session_id=MAIN_SESSION_ID, platform="avibe", author="user", text="hello"
        )

    session = _ensure_main("local")
    main = _main_agent()
    assert (session["agent_id"], session["agent_name"]) == (main.id, main.name)
    assert session["workdir"] == str(tmp_path / "bots" / "main")
    assert (session["title"], session["model"]) == ("Vibey · Desktop mini", "legacy-model")
    with create_sqlite_engine().connect() as conn:
        assert conn.execute(select(messages.c.content_text).where(messages.c.session_id == MAIN_SESSION_ID)).scalars().all() == ["hello"]
        assert conn.execute(select(agent_sessions.c.id).where(agent_sessions.c.id == MAIN_SESSION_ID)).scalar_one()
    assert (legacy_workdir / "notes.md").read_text() == "kept where it is\n"
    assert not (tmp_path / "bots" / "main" / "notes.md").exists()


def test_a_renamed_agent_name_on_the_main_session_follows_the_agent(state):
    from sqlalchemy import update

    from storage.db import create_sqlite_engine
    from storage.models import agent_sessions

    first = _ensure_main("local")
    with create_sqlite_engine().begin() as conn:
        conn.execute(update(agent_sessions).where(agent_sessions.c.id == first["id"]).values(agent_name="stale"))
    assert _ensure_main("local")["agent_name"] == _main_agent().name


def test_archived_main_reopens_in_place_without_replaying_work(state):
    import json
    from decimal import Decimal
    from sqlalchemy import select, update

    from core.services import sessions as workbench_sessions_service
    from storage import message_deliveries as deliveries, messages_service
    from storage.db import create_sqlite_engine
    from storage.models import agent_sessions, messages, run_definitions

    first = _ensure_main("local")
    sid = first["id"]
    engine = create_sqlite_engine()
    with engine.begin() as conn:
        with pytest.raises(workbench_sessions_service.ReservedSessionError):
            workbench_sessions_service.update_session(conn, sid, visibility="background")
        workbench_sessions_service.update_session(conn, sid, model="pinned-model")
        ids = [messages_service.append(conn, scope_id=None, session_id=sid, platform="avibe", author=author,
                                       text=text)["id"] for author, text in (("user", "first"), ("agent", "second"))]
        deliveries.set_draft(conn, sid, "unfinished reply")
        deliveries.insert_delivery(conn, delivery_id="cancelled", session_id=sid, priority="p1", state="queued",
                                   snapshot={}, dispatch_text="do not send")
        assert deliveries.retire_queued(conn, sid, "cancelled")
        cancelled = deliveries.get_delivery(conn, "cancelled")
        conn.execute(run_definitions.insert().values(id="disabled", definition_type="task", session_id=sid,
                     enabled=0, metadata_json="{}", created_at=first["created_at"], updated_at=first["updated_at"]))
        target = agent_sessions.c.id == sid
        raw = conn.scalar(select(agent_sessions.c.metadata_json).where(target))
        raw = raw.rstrip()[:-1] + ', "extra": [0.12345678901234567890123456789, "kept"]}'
        metadata = json.loads(raw, parse_float=Decimal)
        conn.execute(update(agent_sessions).where(target).values(status="archived", visibility="background",
                     session_anchor="archived:ses_main", agent_id="stale", agent_name="wrong",
                     metadata_json=raw.replace('"main"', '"wrong"')))
        conn.exec_driver_sql("CREATE TABLE changes(id TEXT)")
        conn.exec_driver_sql("CREATE TRIGGER counted AFTER UPDATE ON agent_sessions BEGIN INSERT INTO changes VALUES (new.id); END")

    client = app.test_client()
    for _ in range(2):
        response = client.get("/api/sessions/main")
        assert response.status_code == 200, response.get_json()
        assert response.get_json()["session"]["id"] == sid
    assert [bot["session_id"] for bot in client.get("/api/bots").get_json()["bots"]] == [sid]
    with engine.begin() as conn:
        result = conn.execute(select(agent_sessions).where(target)).mappings().one()
        assert (result["status"], result["visibility"], result["session_anchor"]) == ("active", "foreground", sid)
        assert (result["agent_id"], result["agent_name"]) == (first["agent_id"], first["agent_name"])
        assert result["model"] == "pinned-model" and result["composer_draft_text"] == "unfinished reply"
        assert json.loads(result["metadata_json"], parse_float=Decimal) == metadata
        assert conn.execute(select(messages.c.id, messages.c.content_text).where(messages.c.session_id == sid)
                            .order_by(messages.c.created_at, messages.c.id)).all() == [(ids[0], "first"), (ids[1], "second")]
        assert deliveries.get_delivery(conn, "cancelled") == cancelled
        assert conn.scalar(select(run_definitions.c.enabled).where(run_definitions.c.id == "disabled")) == 0
        assert conn.exec_driver_sql("SELECT id FROM changes").scalars().all() == [sid]
        with pytest.raises(workbench_sessions_service.ReservedSessionError):
            workbench_sessions_service.archive_session(conn, sid)


def test_main_session_is_for_who_manages_the_instance(state):
    from vibe.authorization import AuthorizationContext, InstanceAuthorizationError
    from storage.db import create_sqlite_engine
    from storage.workbench_sessions_service import MAIN_SESSION_ID, ensure_main_session, get_session

    first = _ensure_main("local")
    other, member = (AuthorizationContext(instance_role=role, is_remote=True, subject=role) for role in ("viewer", "member"))
    with create_sqlite_engine().begin() as conn:
        with pytest.raises(InstanceAuthorizationError):
            ensure_main_session(
                conn,
                agent={"id": first["agent_id"], "name": first["agent_name"]},
                authorization_context=other,
            )
        with pytest.raises(LookupError):
            get_session(conn, MAIN_SESSION_ID, authorization_context=other)
        assert get_session(conn, MAIN_SESSION_ID, authorization_context=member)["id"] == first["id"]


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("model", "vibey-model"),
        ("reasoning_effort", "high"),
        ("pinned", True),
    ],
)
def test_main_session_allows_user_settings_updates(state, field, value):
    from storage.workbench_sessions_service import MAIN_SESSION_ID

    _ensure_main("local")
    client = app.test_client()
    response = client.patch(
        f"/api/sessions/{MAIN_SESSION_ID}",
        json={field: value},
        headers=csrf_headers(client),
    )
    assert response.status_code == 200, response.get_json()
    assert response.get_json()[field] == value


@pytest.mark.parametrize("payload", [{"visibility": "background"}, {"title": "Renamed main"}])
def test_main_session_rejects_protected_patch_fields_with_403(state, payload):
    """Its title follows the main Bot's display name, so it is not a Session edit either."""
    from storage.workbench_sessions_service import MAIN_SESSION_ID

    _ensure_main("local")
    client = app.test_client()
    response = client.patch(
        f"/api/sessions/{MAIN_SESSION_ID}",
        json=payload,
        headers=csrf_headers(client),
    )
    assert response.status_code == 403
    assert response.get_json()["error"]["code"] == "reserved_session"


def test_main_workdir_is_prepared_before_writer_lock(state, monkeypatch):
    from storage import workbench_sessions_service

    lock_acquired = False
    original_reserve = workbench_sessions_service.reserve_write_lock
    original_mkdir = Path.mkdir

    def reserve(conn):
        nonlocal lock_acquired
        original_reserve(conn)
        lock_acquired = True

    def mkdir(path, *args, **kwargs):
        assert not lock_acquired
        return original_mkdir(path, *args, **kwargs)

    from core.bots import BotService

    with BotService() as service:
        monkeypatch.setattr(workbench_sessions_service, "reserve_write_lock", reserve)
        monkeypatch.setattr(Path, "mkdir", mkdir)
        service.ensure_main_bot(authorization_context=_context("local"))
    assert lock_acquired


def test_main_route_returns_the_stable_session_and_can_chat_without_a_project(state):
    from storage.workbench_sessions_service import MAIN_SESSION_ID

    client = app.test_client()
    response = client.get("/api/sessions/main")
    assert response.status_code == 200, response.get_json()
    body = response.get_json()
    assert body["session"]["id"] == MAIN_SESSION_ID
    assert body["session"]["scope_id"] is None
    assert body["capabilities"] == {"can_chat": True}


def test_route_is_a_member_write():
    from vibe.authorization import required_instance_role

    assert required_instance_role("POST", "/api/desktop-mini/session") == "member"


def test_client_metadata_cannot_claim_someone_elses_conversation(state):
    """Ownership is server-owned: a session carrying a look-alike marker is never handed out."""
    from storage.db import create_sqlite_engine
    from storage.workbench_sessions_service import create_session

    tmp_path, vibey = state
    project = _project(tmp_path, "shared")
    with create_sqlite_engine().begin() as conn:
        planted = create_session(
            conn,
            scope_id=project["scope_id"],
            agent_backend="",
            agent_name=vibey.name,
            metadata={"desktop_mini_owner": "local", "desktop_mini_session": "local"},
        )
    assert _ensure("local", vibey.name)["id"] != planted["id"]


def test_unrelated_malformed_metadata_does_not_break_the_lookup(state):
    from sqlalchemy import update

    from storage.db import create_sqlite_engine
    from storage.models import agent_sessions
    from storage.workbench_sessions_service import create_session

    tmp_path, vibey = state
    project = _project(tmp_path, "p")
    with create_sqlite_engine().begin() as conn:
        junk = create_session(conn, scope_id=project["scope_id"], agent_backend="", agent_name=vibey.name)
        conn.execute(update(agent_sessions).where(agent_sessions.c.id == junk["id"]).values(metadata_json="{not json"))
    first = _ensure("local", vibey.name)
    assert _ensure("local", vibey.name)["id"] == first["id"]


def test_owner_comes_from_the_authorization_context():
    from vibe.authorization import AuthorizationContext, instance_owner_context
    from storage.workbench_sessions_service import desktop_mini_owner_key

    assert desktop_mini_owner_key(instance_owner_context()) == "local"
    assert desktop_mini_owner_key(AuthorizationContext(instance_role="member", is_remote=True, subject="u1")) == "remote:u1"
    # A remote caller without a subject is nobody, never the local owner.
    assert desktop_mini_owner_key(AuthorizationContext(instance_role="member", is_remote=True)) is None


def test_a_remote_caller_without_a_subject_is_refused(state):
    from storage.db import create_sqlite_engine
    from storage.workbench_sessions_service import ProjectAccessDeniedError, ensure_desktop_mini_session
    from vibe.authorization import AuthorizationContext

    tmp_path, vibey = state
    _project(tmp_path, "p")
    _ensure("local", vibey.name)
    with pytest.raises(ProjectAccessDeniedError), create_sqlite_engine().begin() as conn:
        ensure_desktop_mini_session(
            conn,
            agent_name=vibey.name,
            authorization_context=AuthorizationContext(instance_role="owner", is_remote=True),
        )


def test_a_recorded_session_whose_agent_the_caller_lost_is_not_reused(state, monkeypatch):
    from core import vibe_agents

    tmp_path, vibey = state
    _project(tmp_path, "p")
    _ensure("local", vibey.name)

    def refuse(*_args, **_kwargs):
        raise vibe_agents.VibeAgentAccessError("Agent access is not permitted.")

    monkeypatch.setattr(vibe_agents, "ensure_agent_selection_access", refuse)
    # Not reused; a new one is refused by the same check instead of being handed out.
    with pytest.raises(vibe_agents.VibeAgentAccessError):
        _ensure("local", vibey.name)


def test_a_session_moved_to_another_agent_is_not_reused(state):
    from core.vibe_agents import VibeAgentStore
    from storage.db import create_sqlite_engine
    from storage.workbench_sessions_service import update_session
    from vibe.authorization import instance_owner_context

    tmp_path, vibey = state
    _project(tmp_path, "p")
    first = _ensure("local", vibey.name)
    store = VibeAgentStore()
    try:
        store.create(name="reviewer", backend="vibey")
    finally:
        store.close()
    with create_sqlite_engine().begin() as conn:
        update_session(conn, first["id"], agent_name="reviewer", authorization_context=instance_owner_context())
    second = _ensure("local", vibey.name)
    assert second["id"] != first["id"]
    assert second["agent_name"] == vibey.name
    assert _ensure("local", vibey.name)["id"] == second["id"]
