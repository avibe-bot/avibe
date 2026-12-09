"""PERMISSIONS-023: reservation and fork preflight follow the caller's own authority.

A remote caller's ``vibe agent run`` is deferred work: the CLI resolves that
caller's signed snapshot and the reservation/fork writers apply it before any
Session row, workspace directory or native-fork metadata exists. Only the
external backend fork is out of scope here — the snapshot serializer and parser,
scope resolution, Project ACL, Agent ACL and persistence are all real.

Instance roles are Owner, Member and Viewer; verified legacy wire ``editor``
snapshots alias Member, while a Viewer (even when matched by an ``editor``
Project binding) is capped at Viewer and refused before any write. A local
caller keeps historical Owner semantics (no context, no change).
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from sqlalchemy import func, select

from core.caller_context import CallerContext, caller_resource_user_context
from core.services import sessions as sessions_service
from core.services.session_fork import SessionForkError, reserve_forked_session
from core.vibe_agents import VibeAgentStore
from config import paths
from storage import project_access_service, projects_service, resource_access_service
from storage.db import create_sqlite_engine
from storage.importer import ensure_sqlite_state
from storage.models import agent_sessions, resource_access_policies
from storage.resource_access_service import (
    RESOURCE_USER_CONTEXT_METADATA_KEY,
    metadata_with_resource_user_context,
)
from storage.workbench_sessions_service import create_session
from tests.ui_server_test_helpers import _save_config
from vibe.authorization import AuthorizationContext, InstanceAuthorizationError

BOUND_VIEWER_EMAIL = "viewer@example.com"


@pytest.fixture(params=["personal", "organization"])
def reservations(request, tmp_path):
    config = _save_config(tmp_path, paired=True, instance_kind=request.param)
    ensure_sqlite_state()
    store = VibeAgentStore()
    store.ensure_builtin_default_agent(backend="codex")
    agent = store.require("codex")
    engine = create_sqlite_engine()
    open_folder = tmp_path / "open"
    closed_folder = tmp_path / "closed"
    open_folder.mkdir()
    closed_folder.mkdir()
    with engine.begin() as conn:
        open_project = projects_service.create_project(conn, str(open_folder), display_name="开放项目")
        project_access_service.apply_project_access_intent(
            conn,
            {
                "project_id": open_project["id"],
                "revision": 1,
                "mode": "restricted",
                "organization_id": "org-1",
                # An editor Project binding matching the Viewer's email proves
                # Project bindings remain unchanged while capping an Instance
                # Viewer at Viewer.
                "bindings": [
                    {
                        "principal_kind": "email",
                        "principal_value": BOUND_VIEWER_EMAIL,
                        "access_role": "editor",
                    }
                ],
            },
        )
        closed_project = projects_service.create_project(conn, str(closed_folder), display_name="受限项目")
        project_access_service.apply_project_access_intent(
            conn,
            {
                "project_id": closed_project["id"],
                "revision": 1,
                "mode": "restricted",
                "organization_id": "foreign-org",
                "bindings": [
                    {
                        "principal_kind": "organization_group",
                        "principal_value": "other-group",
                        "access_role": "viewer",
                    }
                ],
            },
        )
        sources = {
            name: create_session(
                conn,
                scope_id=scope,
                agent_backend=agent.backend,
                agent_name=agent.name,
                title=f"源会话 {name}",
            )
            for name, scope in (
                ("open", open_project["scope_id"]),
                ("closed", closed_project["scope_id"]),
                ("standalone", None),
            )
        }
        for session in sources.values():
            conn.execute(
                agent_sessions.update()
                .where(agent_sessions.c.id == session["id"])
                .values(native_session_id="native-test")
            )

    def usable_agent():
        """Give the Agent an explicit public ACL."""

        with engine.begin() as conn:
            resource_access_service.ensure_resource_policy(
                conn,
                resource_kind="agent",
                resource_id=agent.id,
                owner_user_id="someone-else",
                organization_id="org-1",
                access_level="public",
                group_ids=[],
            )

    def unusable_agent():
        """Leave the Agent policy-less."""

        with engine.begin() as conn:
            conn.execute(
                resource_access_policies.delete().where(resource_access_policies.c.resource_id == agent.id)
            )

    def authorization(role="member", subject=None, drop_email=False):
        resolved_subject = subject or role
        context = AuthorizationContext(
            instance_role=role,
            subject=resolved_subject,
            email=f"{resolved_subject}@example.com",
            instance_id=config.remote_access.vibe_cloud.instance_id,
            instance_kind=request.param,
            instance_access_source="email",
            organization_id="org-1",
            organization_member_id="org-member",
            organization_role="member",
            is_remote=True,
        )
        snapshot = dict(
            metadata_with_resource_user_context({}, context)[RESOURCE_USER_CONTEXT_METADATA_KEY]
        )
        if drop_email:
            snapshot.pop("email", None)
        # Exactly the CLI hop: the host writes the snapshot into the caller env
        # and the command reads its own authority back out of it.
        return caller_resource_user_context(
            CallerContext(session_id="ses-caller", is_remote=True, resource_user_context=snapshot)
        )

    def session_count():
        with engine.connect() as conn:
            return conn.execute(select(func.count()).select_from(agent_sessions)).scalar_one()

    def native_session_ids():
        with engine.connect() as conn:
            return dict(
                conn.execute(select(agent_sessions.c.id, agent_sessions.c.native_session_id)).all()
            )

    unusable_agent()
    yield SimpleNamespace(
        kind=request.param,
        agent=agent,
        open_project=open_project,
        closed_project=closed_project,
        sources=sources,
        authorization=authorization,
        usable_agent=usable_agent,
        unusable_agent=unusable_agent,
        session_count=session_count,
        native_session_ids=native_session_ids,
        tmp_path=tmp_path,
    )
    store.close()
    engine.dispose()


def _reserve(state, *, scope_key, authorization_context, workdir=None, anchor_suffix="test"):
    return sessions_service.reserve_agent_session(
        scope_key=scope_key,
        agent_backend=state.agent.backend,
        session_anchor=f"{scope_key}:run_{anchor_suffix}",
        agent_id=state.agent.id,
        agent_name=state.agent.name,
        workdir=workdir,
        visibility="background",
        authorization_context=authorization_context,
    )


@pytest.mark.parametrize("wire_role", ["member", "editor"])
def test_permissions_023_member_and_legacy_editor_reserve_projects_and_agents(reservations, wire_role):
    """PERMISSIONS-023: Member and verified legacy wire editor reserve across projects and agents."""
    state = reservations
    state.unusable_agent()
    caller = state.authorization(role=wire_role)
    before = state.session_count()

    assert _reserve(
        state,
        scope_key=state.open_project["scope_id"],
        authorization_context=caller,
        anchor_suffix=f"open_{wire_role}",
    )
    assert _reserve(
        state,
        scope_key=state.closed_project["scope_id"],
        authorization_context=caller,
        anchor_suffix=f"closed_{wire_role}",
    )
    assert state.session_count() == before + 2


@pytest.mark.parametrize("caller", ["viewer", "viewer_with_editor_binding", "malformed"])
def test_permissions_023_unauthorized_callers_never_reserve(reservations, caller):
    """PERMISSIONS-023: Viewer (even with an editor project binding) and malformed remote snapshots fail closed."""
    state = reservations
    state.usable_agent()
    before = state.session_count()
    if caller == "viewer":
        context = state.authorization(role="viewer", subject="outsider")
    elif caller == "viewer_with_editor_binding":
        context = state.authorization(role="viewer", subject="viewer")
    else:
        # A remote caller with unusable provenance is anonymous remote, never local.
        context = {}

    with pytest.raises(InstanceAuthorizationError):
        _reserve(state, scope_key=state.open_project["scope_id"], authorization_context=context)
    assert state.session_count() == before


def test_permissions_023_standalone_reservation_keeps_member_boundary(reservations):
    """PERMISSIONS-023: a refused standalone reservation leaves no row and no workspace."""
    state = reservations
    state.usable_agent()
    workspace = state.tmp_path / "standalone-workspace"
    before = state.session_count()

    for refused_context in (state.authorization(role="viewer", subject="viewer"), {}):
        with pytest.raises(InstanceAuthorizationError):
            sessions_service.reserve_standalone_agent_session(
                agent_backend=state.agent.backend,
                session_anchor="standalone_test",
                agent_id=state.agent.id,
                agent_name=state.agent.name,
                workdir=str(workspace),
                authorization_context=refused_context,
            )
        assert state.session_count() == before
        assert not workspace.exists()

    allowed = sessions_service.reserve_standalone_agent_session(
        agent_backend=state.agent.backend,
        session_anchor="standalone_test",
        agent_id=state.agent.id,
        agent_name=state.agent.name,
        workdir=str(workspace),
        authorization_context=state.authorization(role="member"),
    )
    assert allowed
    assert workspace.exists()

    legacy_workspace = state.tmp_path / "standalone-legacy-workspace"
    legacy_allowed = sessions_service.reserve_standalone_agent_session(
        agent_backend=state.agent.backend,
        session_anchor="standalone_legacy_test",
        agent_id=state.agent.id,
        agent_name=state.agent.name,
        workdir=str(legacy_workspace),
        authorization_context=state.authorization(role="editor"),
    )
    assert legacy_allowed
    assert legacy_workspace.exists()


def test_permissions_023_local_callers_keep_owner_reservation_semantics(reservations):
    """PERMISSIONS-023: no context is still the local Owner path, unchanged."""
    state = reservations
    state.unusable_agent()
    before = state.session_count()
    assert _reserve(state, scope_key=state.closed_project["scope_id"], authorization_context=None)
    assert sessions_service.reserve_standalone_agent_session(
        agent_backend=state.agent.backend,
        session_anchor="standalone_local",
        agent_id=state.agent.id,
        agent_name=state.agent.name,
        workdir=str(state.tmp_path / "local-workspace"),
    )
    assert state.session_count() == before + 2


@pytest.mark.parametrize("wire_role", ["member", "editor"])
def test_permissions_023_fork_of_member_and_legacy_editor_succeeds(reservations, wire_role):
    """PERMISSIONS-023: Member and verified legacy wire editor fork across projects, standalone and agents."""
    state = reservations
    state.unusable_agent()
    caller = state.authorization(role=wire_role)
    # ``--fork-self`` resolves to the caller's own session id, so it reaches this
    # same source-authority check rather than a separate path.
    result = reserve_forked_session(
        source_session_id=state.sources["open"]["id"],
        db_path=paths.get_sqlite_state_path(),
        authorization_context=caller,
    )
    assert result.session_id
    placed = reserve_forked_session(
        source_session_id=state.sources["closed"]["id"],
        scope_id=state.open_project["scope_id"],
        agent_name=state.agent.name,
        db_path=paths.get_sqlite_state_path(),
        authorization_context=caller,
    )
    assert placed.session_id != result.session_id
    standalone = reserve_forked_session(
        source_session_id=state.sources["standalone"]["id"],
        db_path=paths.get_sqlite_state_path(),
        authorization_context=caller,
    )
    assert standalone.session_id not in {result.session_id, placed.session_id}


def test_permissions_023_fork_refuses_viewer_even_with_editor_project_binding(reservations):
    """PERMISSIONS-023: Viewer (including one matched by an editor project binding) cannot fork."""
    state = reservations
    state.usable_agent()
    viewer = state.authorization(role="viewer", subject="viewer")
    before, natives = state.session_count(), state.native_session_ids()

    for context in (viewer, {}):
        with pytest.raises(InstanceAuthorizationError):
            reserve_forked_session(
                source_session_id=state.sources["open"]["id"],
                scope_id=state.open_project["scope_id"],
                agent_name=state.agent.name,
                db_path=paths.get_sqlite_state_path(),
                authorization_context=context,
            )
    assert state.session_count() == before
    assert state.native_session_ids() == natives


@pytest.mark.parametrize("source", ["missing", "archived"])
def test_permissions_023_fork_preserves_existing_source_answers(reservations, source):
    """PERMISSIONS-023: real resource checks keep their existing meaning."""
    state = reservations
    state.usable_agent()
    engine = create_sqlite_engine()
    source_session_id = "missing-session"
    if source == "archived":
        source_session_id = state.sources["open"]["id"]
        with engine.begin() as conn:
            conn.execute(
                agent_sessions.update()
                .where(agent_sessions.c.id == source_session_id)
                .values(status="archived")
            )
    engine.dispose()
    before = state.session_count()
    for context in (state.authorization(role="member"), None):
        with pytest.raises(SessionForkError) as denied:
            reserve_forked_session(
                source_session_id=source_session_id,
                db_path=paths.get_sqlite_state_path(),
                authorization_context=context,
            )
        if context is None:
            # The local Owner path reaches the real resource checks, so their
            # existing wording is what a caller still gets.
            assert source_session_id in str(denied.value)
    assert state.session_count() == before
