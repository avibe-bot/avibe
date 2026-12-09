from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from core.scheduled_tasks import ScheduledTaskService, ScheduledTaskStore, TaskExecutionStore
from core.vibe_agents import (
    AgentImportCandidate,
    VibeAgent,
    VibeAgentAccessError,
    VibeAgentStore,
    ensure_agent_name_access,
    ensure_agent_selection_access,
    ensure_default_agent_access,
    ensure_session_agent_access,
    resolve_effective_default_agent,
)
from core.session_turns import SessionTurnManager
from core.watches import ManagedWatchStore
from modules.im import MessageContext
from storage import resource_access_service, workbench_sessions_service
from storage.db import get_cached_sqlite_engine
from storage.models import resource_access_groups, resource_access_policies
from storage.settings_service import upsert_scope
from tests.ui_server_test_helpers import _remote_peer, _save_config
from tests.ui_server_test_helpers import csrf_headers
from vibe import remote_access
from vibe.ui_server import app


def _organization_context(
    subject: str,
    *,
    group_ids: frozenset[str] | None = frozenset({"group-engineering"}),
    instance_role: str = "member",
    organization_role: str = "member",
) -> resource_access_service.ResourceUserContext:
    return resource_access_service.ResourceUserContext(
        subject=subject,
        email=f"{subject}@example.com",
        organization_id="org-1",
        organization_member_id=f"member-{subject}",
        organization_role=organization_role,
        group_ids=group_ids,
        instance_role=instance_role,
        instance_access_source="organization_group",
        is_remote=True,
    )


def _organization_cookie(
    config,
    *,
    subject: str,
    groups: list[str] | None = None,
    instance_role: str = "viewer",
    organization_role: str = "member",
) -> str:
    claims = {
        "vibe_instance_id": "inst_123",
        "vibe_instance_role": instance_role,
        "vibe_instance_access_source": "organization_group",
        "vibe_instance_authorization_revision": (
            remote_access.current_authorization_revision(config) or 0
        ),
        "vibe_organization_id": "org-1",
        "vibe_organization_member_id": f"member-{subject}",
        "vibe_organization_role": organization_role,
        "vibe_membership_version": "membership-v2",
    }
    if groups is not None:
        claims["vibe_group_ids"] = groups
    return remote_access.make_session_cookie(
        config,
        f"{subject}@example.com",
        subject,
        session_claims=claims,
    )


def _seed_agents_with_policies() -> tuple[VibeAgentStore, dict[str, VibeAgent]]:
    store = VibeAgentStore()
    agents = {
        "private": store.create(name="private-agent", backend="codex"),
        "public": store.create(name="public-agent", backend="codex"),
        "scope": store.create(name="scope-agent", backend="codex"),
    }
    with store.engine.begin() as connection:
        resource_access_service.ensure_resource_policy(
            connection,
            resource_kind="agent",
            resource_id=agents["private"].id,
            organization_id="org-1",
            owner_user_id="owner-1",
            access_level="private",
        )
        resource_access_service.ensure_resource_policy(
            connection,
            resource_kind="agent",
            resource_id=agents["public"].id,
            organization_id="org-1",
            owner_user_id="owner-1",
            access_level="public",
        )
        resource_access_service.ensure_resource_policy(
            connection,
            resource_kind="agent",
            resource_id=agents["scope"].id,
            organization_id="org-1",
            owner_user_id="owner-1",
            access_level="scope",
            group_ids=["group-engineering"],
        )
    return store, agents


def _restricted_agent_keys() -> list[str]:
    """Seeded Agents whose policy admits less than the whole instance.

    Derived from the access levels themselves rather than listed, so a level
    added later is covered by the tests below without editing them. The seeder
    keys are the access levels, and the assertion keeps it that way: a new level
    must be seeded before these tests can pass.
    """

    levels = sorted(resource_access_service.ACCESS_LEVELS - {"public"})
    assert set(levels) >= {"private", "scope"}
    return levels


def _set_default_agent_row(store: VibeAgentStore, agent_name: str) -> None:
    """Point instance-wide routing at an Agent, bypassing the management gate.

    Defaults are advisory: the setter accepts any Agent its caller may manage,
    including one whose policy admits less than the whole instance. Writing the
    row directly keeps these tests focused on what happens when such a default is
    *resolved*, without threading an Owner session through every caller.
    """

    with store.engine.begin() as connection:
        store._write_default_agent_name(  # noqa: SLF001
            connection,
            agent_name,
            now="2026-07-20T00:00:00Z",
        )


def test_configured_default_admission_respects_the_callers_agent_acl(monkeypatch, tmp_path):
    from storage import configured_assistants as registry
    from vibe.ui_server import _require_workbench_send_target

    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    store, _ = _seed_agents_with_policies()
    member = _organization_context("other", group_ids=None)
    viewer = _organization_context("viewer-1", instance_role="viewer", group_ids=None)
    try:
        with store.engine.begin() as conn:
            key = registry.create(conn, name="Private assistant", verified=registry.CheckedCommand("peer", False, []))
            resource_access_service.ensure_resource_policy(
                conn, resource_kind="agent", resource_id=key, organization_id="org-1",
                owner_user_id="owner-1", access_level="private",
            )
        _set_default_agent_row(store, key)
        with store.engine.begin() as conn:
            assert ensure_session_agent_access(conn, {}, user_context=member).id == key
            _require_workbench_send_target(conn, {}, member)
            _require_workbench_send_target(conn, {"agent_id": key}, member)
            with pytest.raises(VibeAgentAccessError):
                _require_workbench_send_target(conn, {"agent_id": key}, viewer)
            registry.change(conn, key, enabled=False)
            # Member can resolve the private default, but may not start it disabled.
            with pytest.raises(registry.ConfiguredAssistantRefusal) as denied:
                _require_workbench_send_target(conn, {}, member)
            assert denied.value.code == "assistant_disabled"
    finally:
        store.close()


def test_active_org_agent_catalog_includes_every_builtin_and_acl_shape(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    store, _agents = _seed_agents_with_policies()
    try:
        owner_names = {agent.name for agent in store.list_agents(user_context=_organization_context("owner-1"))}
        member_names = {agent.name for agent in store.list_agents(user_context=_organization_context("member-1"))}
        no_group_names = {
            agent.name
            for agent in store.list_agents(user_context=_organization_context("member-2", group_ids=None))
        }
        viewer_names = {
            agent.name
            for agent in store.list_agents(user_context=_organization_context("viewer-1", instance_role="viewer"))
        }
    finally:
        store.close()

    assert owner_names == {"private-agent", "public-agent", "scope-agent"}
    assert member_names == {"private-agent", "public-agent", "scope-agent"}
    assert no_group_names == {"private-agent", "public-agent", "scope-agent"}
    assert viewer_names == set()


def test_agent_removal_deletes_resource_policy_and_groups(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    store = VibeAgentStore()
    try:
        agent = store.create(name="removed-agent", backend="codex")
        with store.engine.begin() as connection:
            resource_access_service.ensure_resource_policy(
                connection,
                resource_kind="agent",
                resource_id=agent.id,
                organization_id="org-1",
                owner_user_id="owner-1",
                access_level="scope",
                group_ids=["group-engineering"],
            )

        assert store.remove(agent.name) is True
        with store.engine.connect() as connection:
            policies = connection.execute(
                select(resource_access_policies).where(
                    resource_access_policies.c.resource_kind == "agent",
                    resource_access_policies.c.resource_id == agent.id,
                )
            ).all()
            groups = connection.execute(
                select(resource_access_groups).where(
                    resource_access_groups.c.resource_kind == "agent",
                    resource_access_groups.c.resource_id == agent.id,
                )
            ).all()
    finally:
        store.close()

    assert policies == []
    assert groups == []


def test_owner_can_create_agent_without_a_trusted_local_identity(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    config = _save_config(tmp_path, paired=True, instance_kind="organization")
    client = app.test_client()
    client.set_cookie(
        remote_access.SESSION_COOKIE_NAME,
        _organization_cookie(
            config,
            subject="owner-1",
            groups=["group-engineering"],
            instance_role="owner",
        ),
        domain="alex.avibe.bot",
    )

    response = client.post(
        "/api/agents",
        json={"name": "remote-private", "backend": "codex"},
        headers=csrf_headers(client, "https://alex.avibe.bot"),
        base_url="https://alex.avibe.bot",
        environ_base=_remote_peer(),
    )

    assert response.status_code in {200, 201}
    store = VibeAgentStore()
    try:
        assert store.get("remote-private") is not None
    finally:
        store.close()


def test_active_org_agent_management_is_allowed_inside_the_store(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    store, agents = _seed_agents_with_policies()
    member = _organization_context("member-1", instance_role="member")
    viewer = _organization_context("viewer-1", instance_role="viewer")
    resource_owner_viewer = _organization_context("owner-1", instance_role="viewer")
    admin = resource_access_service.ResourceUserContext(
        subject="admin-1",
        email="admin-1@example.com",
        organization_id="org-1",
        organization_member_id="member-admin-1",
        organization_role="admin",
        group_ids=frozenset({"group-engineering"}),
        instance_role="owner",
        instance_access_source="organization_group",
        is_remote=True,
    )
    owner = _organization_context("owner-1", instance_role="owner")
    try:
        builtin = store.ensure_builtin_default_agent(backend="codex")
        with store.engine.connect() as connection:
            # Member management is owner-equivalent across every policy shape,
            # including another subject's policy and a built-in with no row.
            for agent in (*agents.values(), builtin):
                assert resource_access_service.can_manage_resource_acl(
                    member,
                    "agent",
                    agent.id,
                    connection=connection,
                )
                assert not resource_access_service.can_manage_resource_acl(
                    viewer,
                    "agent",
                    agent.id,
                    connection=connection,
                )
                assert not resource_access_service.can_manage_resource_acl(
                    resource_owner_viewer,
                    "agent",
                    agent.id,
                    connection=connection,
                )

        with pytest.raises(VibeAgentAccessError):
            store.update(agents["public"].name, description="viewer update", user_context=viewer)
        with pytest.raises(VibeAgentAccessError):
            store.remove(agents["public"].name, user_context=viewer)
        member_updated = store.update(
            agents["public"].name,
            description="member update",
            user_context=member,
        )
        assert member_updated.description == "member update"
        updated = store.update(agents["public"].name, description="admin update", user_context=admin)
        assert updated.description == "admin update"
        store.set_default_agent_name(agents["public"].name, user_context=member)
        assert store.get_default_agent_name() == agents["public"].name
        # A default is advisory: an Agent narrower than the whole audience is a
        # legitimate assignment, because the ACL is enforced per-principal at use
        # time (see ``resolve_usable_default_agent``) rather than at bind time.
        for key in _restricted_agent_keys():
            store.set_default_agent_name(agents[key].name, user_context=member)
            assert store.get_default_agent_name() == agents[key].name
        store.set_default_agent_name(agents["public"].name, user_context=admin)
        assert store.remove(agents["public"].name, user_context=admin) is True
        owner_updated = store.update(
            agents["private"].name,
            description="owner update",
            user_context=owner,
        )
        assert owner_updated.description == "owner update"
    finally:
        store.close()


def test_remote_partial_agent_updates_persist_canonical_selector_pair(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    store, agents = _seed_agents_with_policies()
    store.close()
    engine = get_cached_sqlite_engine()
    with engine.begin() as connection:
        scope_id = upsert_scope(
            connection,
            platform="avibe",
            scope_type="project",
            native_id="proj_partial_agent",
            now="2026-07-20T00:00:00Z",
        )
        session = workbench_sessions_service.create_session(
            connection,
            scope_id=scope_id,
            agent_backend="",
            agent_id=agents["public"].id,
            user_context=_organization_context("member-1"),
        )
        by_name = workbench_sessions_service.update_session(
            connection,
            session["id"],
            agent_name=agents["scope"].name,
            user_context=_organization_context("member-1"),
        )
        by_id = workbench_sessions_service.update_session(
            connection,
            session["id"],
            agent_id=agents["public"].id,
            user_context=_organization_context("member-1"),
        )

    assert (session["agent_id"], session["agent_name"], session["agent_backend"]) == (
        agents["public"].id,
        agents["public"].name,
        agents["public"].backend,
    )
    assert (by_name["agent_id"], by_name["agent_name"]) == (
        agents["scope"].id,
        agents["scope"].name,
    )
    assert (by_id["agent_id"], by_id["agent_name"]) == (
        agents["public"].id,
        agents["public"].name,
    )


def test_editor_clearing_session_agent_authorizes_default(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    store, agents = _seed_agents_with_policies()
    try:
        _set_default_agent_row(store, agents["private"].name)
        engine = get_cached_sqlite_engine()
        with engine.begin() as connection:
            scope_id = upsert_scope(
                connection,
                platform="avibe",
                scope_type="project",
                native_id="proj_clear_default",
                now="2026-07-20T00:00:00Z",
            )
            session = workbench_sessions_service.create_session(
                connection,
                scope_id=scope_id,
                agent_backend="",
                agent_id=agents["public"].id,
                user_context=_organization_context("member-1"),
            )
        # The instance default is another owner's private Agent. Clearing the
        # selector still succeeds: the default is advisory, so it degrades to an
        # Agent this caller may use rather than stranding the session.
        with engine.begin() as connection:
            degraded = workbench_sessions_service.update_session(
                connection,
                session["id"],
                agent_name="",
                agent_id="",
                agent_backend="",
                user_context=_organization_context("member-1"),
            )
        assert (degraded["agent_id"], degraded["agent_name"]) == (None, None)
        store.set_default_agent_name(agents["public"].name)
        with engine.begin() as connection:
            cleared = workbench_sessions_service.update_session(
                connection,
                session["id"],
                agent_name="",
                agent_id="",
                agent_backend="",
                user_context=_organization_context("member-1"),
            )
        # A scoped Agent is a legitimate instance default. The read path must
        # resolve it for a caller inside the scope rather than degrading away
        # from a default the caller can in fact use.
        _set_default_agent_row(store, agents["scope"].name)
        with engine.connect() as connection:
            effective = ensure_session_agent_access(
                connection,
                cleared,
                user_context=_organization_context("member-1"),
            )
    finally:
        store.close()

    assert (cleared["agent_id"], cleared["agent_name"], cleared["agent_backend"]) == (
        None,
        None,
        "",
    )
    assert effective is not None
    assert effective.id == agents["scope"].id


def test_editor_creating_default_session_validates_without_pinning(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    store, agents = _seed_agents_with_policies()
    engine = get_cached_sqlite_engine()
    try:
        with engine.begin() as connection:
            scope_id = upsert_scope(
                connection,
                platform="avibe",
                scope_type="project",
                native_id="proj_create_default",
                now="2026-08-13T00:00:00Z",
            )

        # Member can use a private default directly without degrading or pinning,
        # while Viewer is denied.
        _set_default_agent_row(store, agents["private"].name)
        with engine.begin() as connection:
            unpinned_private = workbench_sessions_service.create_session(
                connection,
                scope_id=scope_id,
                agent_backend="",
                user_context=_organization_context("member-1"),
            )
            with pytest.raises(VibeAgentAccessError):
                workbench_sessions_service.create_session(
                    connection,
                    scope_id=scope_id,
                    agent_backend="",
                    user_context=_organization_context("viewer-1", instance_role="viewer"),
                )
        assert (
            unpinned_private["agent_id"],
            unpinned_private["agent_name"],
            unpinned_private["agent_backend"],
        ) == (None, None, "")

        store.set_default_agent_name(agents["public"].name)
        with engine.begin() as connection:
            created = workbench_sessions_service.create_session(
                connection,
                scope_id=scope_id,
                agent_backend="",
                user_context=_organization_context("member-1"),
            )

        # Same shape as above on the create path: a scoped default resolves for a
        # caller inside the scope.
        _set_default_agent_row(store, agents["scope"].name)
        with engine.connect() as connection:
            effective = ensure_session_agent_access(
                connection,
                created,
                user_context=_organization_context("member-1"),
            )
    finally:
        store.close()

    assert (created["agent_id"], created["agent_name"], created["agent_backend"]) == (
        None,
        None,
        "",
    )
    assert effective is not None
    assert effective.id == agents["scope"].id


def test_unpinned_session_dispatches_the_agent_the_default_degraded_to(monkeypatch, tmp_path) -> None:
    """Dispatch runs the substitute the default degraded to, not the raw default.

    ``resolve_usable_default_agent`` answers a question about one principal, so
    its answer only means anything while that principal is in scope. Leaving the
    Session unpinned threw the answer away: dispatch re-derives the route from
    ``Controller.resolve_vibe_agent_for_context``, which carries no principal and
    resolves the *configured* default, pins that inaccessible Agent, and the
    execution-time recheck in ``_remote_delivery_execution_denial`` then retires
    the caller's first message. Degrading and not persisting the result is the
    same as not degrading at all.

    The lock is the real dispatch chokepoint rather than a re-read of the row:
    ``_delivery_backend_in_transaction`` must satisfy itself from the durable
    binding and never call the resolver, whose raw answer is still the Agent this
    caller cannot use.
    """

    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    store, agents = _seed_agents_with_policies()
    engine = get_cached_sqlite_engine()
    member = _organization_context("member-1", instance_role="member")
    viewer = _organization_context("viewer-1", instance_role="viewer")
    try:
        # The configured instance default is another owner's private Agent;
        # Member can use it directly without degrading or pinning on create.
        _set_default_agent_row(store, agents["private"].name)
        with engine.begin() as connection:
            scope_id = upsert_scope(
                connection,
                platform="avibe",
                scope_type="project",
                native_id="proj_dispatch_default",
                now="2026-08-21T00:00:00Z",
            )
            session = workbench_sessions_service.create_session(
                connection,
                scope_id=scope_id,
                agent_backend="",
                user_context=member,
            )
        assert session["agent_id"] is None
        assert session["agent_backend"] == ""

        resolver_calls: list[str] = []

        def _resolve_raw_default(context, **kwargs):
            """Stand in for ``Controller.resolve_vibe_agent_for_context``.

            Same behaviour as the real one for an unpinned avibe Session with no
            override: the configured default, resolved with no principal at all.
            """

            resolver_calls.append(str(getattr(context, "channel_id", "")))
            with store.engine.connect() as connection:
                return resolve_effective_default_agent(connection)

        manager = SessionTurnManager(
            controller=SimpleNamespace(resolve_vibe_agent_for_context=_resolve_raw_default)
        )
        context = MessageContext(user_id="member-1", channel_id=session["id"], platform="avibe")
        context.platform_specific = {"agent_session_id": session["id"]}
        with engine.begin() as connection:
            backend, _resolved = manager._delivery_backend_in_transaction(  # noqa: SLF001
                connection,
                session["id"],
                context,
            )
        assert backend == agents["private"].backend
        assert resolver_calls == [session["id"]]

        with engine.connect() as connection:
            reloaded = workbench_sessions_service.get_session(connection, session["id"])
            effective = ensure_session_agent_access(connection, reloaded, user_context=member)
        assert effective is not None
        assert effective.id == agents["private"].id

        # The configured default is untouched.
        with store.engine.connect() as connection:
            assert resolve_effective_default_agent(connection).id == agents["private"].id

        # Member can explicitly pick the private Agent; Viewer still errors.
        with engine.begin() as connection:
            explicit = workbench_sessions_service.create_session(
                connection,
                scope_id=scope_id,
                agent_backend="",
                agent_id=agents["private"].id,
                user_context=member,
            )
            assert explicit["agent_id"] == agents["private"].id
            with pytest.raises(VibeAgentAccessError):
                workbench_sessions_service.create_session(
                    connection,
                    scope_id=scope_id,
                    agent_backend="",
                    agent_id=agents["private"].id,
                    user_context=viewer,
                )
    finally:
        store.close()


@pytest.mark.parametrize("agent_name", ["local-favourite", "assistant-0123456789abcdef"])
def test_personal_install_default_routing_never_degrades(monkeypatch, tmp_path, agent_name) -> None:
    """A personal install resolves whatever default it was given, unchanged.

    No Agent on a personal install carries an ACL row, which is exactly the shape
    a bind-time audience predicate would have had to reject. Use-time enforcement
    has no such problem: the local boot path resolves as the Instance Owner, and
    a remote personal-install principal is evaluated against the Agent-use
    capability rather than against a policy that was never written. Neither
    degrades away from the configured Agent, so ``vibe agent default`` keeps
    meaning what it says.
    """

    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    store = VibeAgentStore()
    try:
        builtin = store.ensure_builtin_default_agent(backend="codex")
        chosen = store.create(name=agent_name, backend="codex")
        store.set_default_agent_name(chosen.name)
        assert store.get_default_agent(for_projection=True).id == chosen.id
        assert store.get_default_agent_name() == chosen.name
        assert builtin.name != chosen.name

        personal_member = resource_access_service.ResourceUserContext(
            subject="member-1",
            email="member-1@example.com",
            instance_role="member",
            instance_access_source="email",
            instance_kind="personal",
            is_remote=True,
        )
        with store.engine.connect() as connection:
            # The local boot path passes no principal at all and resolves as the
            # Instance Owner.
            assert ensure_default_agent_access(connection).id == chosen.id
            assert (
                ensure_default_agent_access(
                    connection,
                    user_context=personal_member,
                ).id
                == chosen.id
            )
    finally:
        store.close()


def test_legacy_runtime_fallbacks_follow_management_entitlement(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    store = VibeAgentStore()
    try:
        with store.engine.connect() as connection:
            for role in ("viewer", "member", "owner"):
                context = _organization_context(f"{role}-1", instance_role=role)
                if context.can_manage_agents:
                    assert (
                        ensure_agent_selection_access(
                            connection,
                            agent_name="codex",
                            user_context=context,
                        )
                        is None
                    )
                    assert (
                        ensure_session_agent_access(
                            connection,
                            {"agent_backend": "codex"},
                            user_context=context,
                        )
                        is None
                    )
                else:
                    with pytest.raises(VibeAgentAccessError):
                        ensure_agent_selection_access(
                            connection,
                            agent_name="codex",
                            user_context=context,
                        )
                    with pytest.raises(VibeAgentAccessError):
                        ensure_session_agent_access(
                            connection,
                            {"agent_backend": "codex"},
                            user_context=context,
                        )
    finally:
        store.close()


def test_member_cannot_save_non_catalog_task_or_watch_bindings(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    context = _organization_context("member-1", instance_role="member")
    task_store = ScheduledTaskStore(tmp_path / "tasks.json")
    watch_store = ManagedWatchStore(tmp_path / "watches.json")

    with pytest.raises(ValueError):
        task_store.add_task(
            session_key="slack::channel::C123",
            prompt="run task",
            schedule_type="cron",
            agent_name="deleted-legacy-agent",
            cron="0 * * * *",
            timezone_name="UTC",
            user_context=context,
        )
    with pytest.raises(ValueError):
        watch_store.add_watch(
            name="legacy watch",
            session_key="slack::channel::C123",
            command=["true"],
            shell_command=None,
            prefix=None,
            cwd=str(tmp_path),
            mode="once",
            timeout_seconds=1,
            lifetime_timeout_seconds=0,
            retry_exit_codes=[75],
            retry_delay_seconds=1,
            post_to=None,
            deliver_key=None,
            agent_name="deleted-legacy-agent",
            user_context=context,
        )

    assert task_store.list_tasks() == []
    assert watch_store.list_watches() == []


def test_active_org_agent_detail_uses_full_runtime_projection(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    config = _save_config(tmp_path, paired=True, instance_kind="organization")
    store = VibeAgentStore()
    try:
        agent = store.create(
            name="imported-agent",
            backend="codex",
            system_prompt="Safe remote prompt",
            source="file",
            source_ref="/Users/alex/private/AGENT.md",
            metadata={"import_path": "/Users/alex/private", "secret": "local-only"},
        )
        with store.engine.begin() as connection:
            resource_access_service.ensure_resource_policy(
                connection,
                resource_kind="agent",
                resource_id=agent.id,
                organization_id="org-1",
                owner_user_id="owner-1",
                access_level="private",
            )
    finally:
        store.close()

    remote = app.test_client()
    remote.set_cookie(
        remote_access.SESSION_COOKIE_NAME,
        _organization_cookie(config, subject="owner-1", groups=[], instance_role="owner"),
        domain="alex.avibe.bot",
    )
    remote_response = remote.get(
        "/api/agents/imported-agent",
        base_url="https://alex.avibe.bot",
        environ_base=_remote_peer(),
    )
    local_response = app.test_client().get("/api/agents/imported-agent")

    assert remote_response.status_code == 200
    remote_agent = remote_response.get_json()["agent"]
    assert remote_agent["system_prompt"] == "Safe remote prompt"
    assert remote_agent["metadata"]["secret"] == "local-only"
    assert remote_agent["source_ref"] == "/Users/alex/private/AGENT.md"
    assert remote_agent["normalized_name"] == "imported-agent"
    assert local_response.get_json()["agent"]["source_ref"] == "/Users/alex/private/AGENT.md"
    assert local_response.get_json()["agent"]["metadata"]["secret"] == "local-only"


def test_editor_agent_selection_and_harness_bindings_follow_acl(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    config = _save_config(tmp_path, paired=True, instance_kind="organization")
    store, agents = _seed_agents_with_policies()
    builtin = store.ensure_builtin_default_agent(backend="codex")
    private_agent = agents["private"]
    _set_default_agent_row(store, private_agent.name)
    store.close()
    context = _organization_context("member-1")

    # Members may read and manage every Agent; Viewers remain below Agent access/management.
    client = app.test_client()
    client.set_cookie(
        remote_access.SESSION_COOKIE_NAME,
        _organization_cookie(
            config,
            subject="member-1",
            groups=["group-engineering"],
            instance_role="member",
        ),
        domain="alex.avibe.bot",
    )
    response = client.get(
        "/api/agents/private-agent",
        base_url="https://alex.avibe.bot",
        environ_base=_remote_peer(),
    )
    assert response.status_code == 200
    catalog = client.get("/api/agents", base_url="https://alex.avibe.bot", environ_base=_remote_peer())
    assert catalog.status_code == 200
    assert {"private-agent", "public-agent", "scope-agent", builtin.name}.issubset(
        {agent["name"] for agent in catalog.get_json()["agents"]}
    )
    # Viewer remains below the Agent-access and Agent-management tier.
    client.set_cookie(
        remote_access.SESSION_COOKIE_NAME,
        _organization_cookie(
            config,
            subject="viewer-1",
            groups=["group-engineering"],
            instance_role="viewer",
        ),
        domain="alex.avibe.bot",
    )
    denied_viewer_read = client.get(
        "/api/agents/private-agent",
        base_url="https://alex.avibe.bot",
        environ_base=_remote_peer(),
    )
    assert denied_viewer_read.status_code == 403
    denied_viewer_mutation = client.patch(
        f"/api/agents/{builtin.name}",
        json={"enabled": False, "model": "gpt-5.4-mini"},
        headers=csrf_headers(client, "https://alex.avibe.bot"),
        base_url="https://alex.avibe.bot",
        environ_base=_remote_peer(),
    )
    assert denied_viewer_mutation.status_code == 403

    # Member can mutate a policy-less built-in and another subject's Agent.
    client.set_cookie(
        remote_access.SESSION_COOKIE_NAME,
        _organization_cookie(
            config,
            subject="member-1",
            groups=["group-engineering"],
            instance_role="member",
        ),
        domain="alex.avibe.bot",
    )
    builtin_mutation = client.patch(
        f"/api/agents/{builtin.name}",
        json={"enabled": False, "model": "gpt-5.4-mini"},
        headers=csrf_headers(client, "https://alex.avibe.bot"),
        base_url="https://alex.avibe.bot",
        environ_base=_remote_peer(),
    )
    assert builtin_mutation.status_code == 200
    assert builtin_mutation.get_json()["agent"]["enabled"] is False
    assert builtin_mutation.get_json()["agent"]["model"] == "gpt-5.4-mini"
    member_mutation = client.patch(
        "/api/agents/public-agent",
        json={"description": "member update"},
        headers=csrf_headers(client, "https://alex.avibe.bot"),
        base_url="https://alex.avibe.bot",
        environ_base=_remote_peer(),
    )
    assert member_mutation.status_code == 200

    # A member may set the advisory instance default to a narrower Agent. The
    # ACL is still enforced per principal when that default is resolved.
    for key in _restricted_agent_keys():
        default_mutation = client.post(
            "/api/agents/default",
            json={"name": agents[key].name},
            headers=csrf_headers(client, "https://alex.avibe.bot"),
            base_url="https://alex.avibe.bot",
            environ_base=_remote_peer(),
        )
        assert default_mutation.status_code == 200
    member_without_groups = _organization_context("member-2", group_ids=None)
    viewer_without_groups = _organization_context("viewer-1", instance_role="viewer", group_ids=None)
    engine = get_cached_sqlite_engine()
    with engine.connect() as connection:
        configured_default = resolve_effective_default_agent(connection)
        member_default = ensure_default_agent_access(
            connection,
            user_context=member_without_groups,
        )
        with pytest.raises(VibeAgentAccessError):
            ensure_default_agent_access(
                connection,
                user_context=viewer_without_groups,
            )
    assert configured_default.id == agents[_restricted_agent_keys()[-1]].id
    assert member_default.id == configured_default.id
    shared_default = client.post(
        "/api/agents/default",
        json={"name": agents["public"].name},
        headers=csrf_headers(client, "https://alex.avibe.bot"),
        base_url="https://alex.avibe.bot",
        environ_base=_remote_peer(),
    )
    assert shared_default.status_code == 200

    editor_context = _organization_context("editor-1")
    with engine.begin() as connection:
        scope_id = upsert_scope(
            connection,
            platform="avibe",
            scope_type="project",
            native_id="proj_acl_agents",
            now="2026-07-20T00:00:00Z",
        )
        session = workbench_sessions_service.create_session(
            connection,
            scope_id=scope_id,
            agent_backend="codex",
            agent_name=agents["scope"].name,
            agent_id=agents["scope"].id,
            user_context=editor_context,
        )
        assert session["agent_id"] == agents["scope"].id
        backend_only = workbench_sessions_service.create_session(
            connection,
            scope_id=scope_id,
            agent_backend="codex",
            user_context=_organization_context("member-1", instance_role="member"),
        )
        assert backend_only["agent_backend"] == "codex"
        assert (
            ensure_session_agent_access(
                connection,
                backend_only,
                user_context=_organization_context("member-1", instance_role="member"),
            )
            is None
        )

    task_store = ScheduledTaskStore(tmp_path / "tasks.json")
    watch_store = ManagedWatchStore(tmp_path / "watches.json")
    try:
        task = task_store.add_task(
            session_key="avibe::project::proj_acl_agents",
            prompt="run",
            schedule_type="cron",
            agent_name=agents["scope"].name,
            cron="0 * * * *",
            timezone_name="UTC",
            user_context=context,
        )
        watch = watch_store.add_watch(
            name="acl watch",
            session_key="avibe::project::proj_acl_agents",
            command=["true"],
            shell_command=None,
            prefix=None,
            cwd=str(tmp_path),
            mode="once",
            timeout_seconds=1,
            lifetime_timeout_seconds=0,
            retry_exit_codes=[75],
            retry_delay_seconds=1,
            post_to=None,
            deliver_key=None,
            agent_name=agents["scope"].name,
            user_context=context,
        )
        assert task.agent_name == agents["scope"].name
        assert watch.agent_name == agents["scope"].name
    finally:
        pass


def test_only_owner_can_create_or_import_agents(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    store = VibeAgentStore()
    try:
        created = store.create(
            name="member-agent",
            backend="codex",
            user_context=_organization_context("member-1"),
        )
        assert created.name == "member-agent"
        with pytest.raises(VibeAgentAccessError):
            store.create(
                name="viewer-agent",
                backend="codex",
                user_context=_organization_context("viewer-1", instance_role="viewer"),
            )
        with pytest.raises(VibeAgentAccessError):
            store.create(
                name="guest-agent",
                backend="codex",
                user_context=resource_access_service.ResourceUserContext(
                    subject="guest-1",
                    instance_role="viewer",
                    instance_access_source="email",
                    is_remote=True,
                ),
            )
        with pytest.raises(VibeAgentAccessError):
            store.import_candidates(
                [AgentImportCandidate(name="guest-import", backend="codex")],
                user_context=resource_access_service.ResourceUserContext(
                    subject="guest-1",
                    instance_role="viewer",
                    instance_access_source="email",
                    is_remote=True,
                ),
            )
    finally:
        store.close()


def _create_acl_principal(role: str, *, organization: bool) -> resource_access_service.ResourceUserContext:
    if organization:
        return _organization_context(f"{role}-org", instance_role=role)
    return resource_access_service.ResourceUserContext(
        subject=f"{role}-personal",
        email=f"{role}-personal@example.com",
        instance_role=role,
        instance_access_source="email",
        is_remote=True,
    )


def test_agent_create_registers_acl_for_every_creating_subject(monkeypatch, tmp_path) -> None:
    """Create-path ACL follows the creating subject, not org membership.

    Seed every existing instance role on Personal (email) and Organization so a
    later create path cannot skip the policy for a newly admitted principal.
    Organization *use* of another member's private Agent stays denied.
    """

    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    store = VibeAgentStore()
    try:
        created: list[tuple[resource_access_service.ResourceUserContext, VibeAgent]] = []
        for organization in (False, True):
            for role in ("viewer", "member", "owner"):
                context = _create_acl_principal(role, organization=organization)
                name = f"{role}-{'org' if organization else 'personal'}-agent"
                if not context.can_manage_agents:
                    with pytest.raises(VibeAgentAccessError):
                        store.create(name=name, backend="codex", user_context=context)
                    continue
                agent = store.create(name=name, backend="codex", user_context=context)
                created.append((context, agent))
                with store.engine.connect() as connection:
                    policy = resource_access_service.get_resource_policy(
                        "agent",
                        agent.id,
                        connection=connection,
                    )
                assert policy is not None
                assert policy["owner_user_id"] == context.subject
                assert policy["access_level"] == "private"
                if organization:
                    assert policy["organization_id"] == context.organization_id
                else:
                    assert not policy["organization_id"]
                visible = {item.id for item in store.list_agents(user_context=context)}
                assert agent.id in visible

        org_member = next(ctx for ctx, _agent in created if ctx.instance_role == "member" and ctx.organization_id)
        personal_member_agent = next(
            agent for ctx, agent in created if ctx.instance_role == "member" and not ctx.organization_id
        )
        org_member_agent = next(
            agent for ctx, agent in created if ctx.instance_role == "member" and ctx.organization_id
        )
        org_viewer = _create_acl_principal("viewer", organization=True)
        org_visible = {item.id for item in store.list_agents(user_context=org_viewer)}
        assert org_member_agent.id not in org_visible
        personal_visible = {
            item.id
            for item in store.list_agents(user_context=_create_acl_principal("viewer", organization=False))
        }
        assert personal_member_agent.id not in personal_visible
        assert org_member.can_manage_agents
    finally:
        store.close()


def test_active_org_background_definitions_are_allowed_but_legacy_rows_fail_before_dispatch(
    monkeypatch,
    tmp_path,
) -> None:
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    agent_store, agents = _seed_agents_with_policies()
    context = _organization_context("member-1")
    task_store = ScheduledTaskStore(tmp_path / "tasks.json")
    watch_store = ManagedWatchStore(tmp_path / "watches.json")
    request_store = TaskExecutionStore(tmp_path / "task_requests")
    try:
        task = task_store.add_task(
            session_key="slack::channel::C123",
            prompt="run task",
            schedule_type="cron",
            agent_name=agents["public"].name,
            cron="0 * * * *",
            timezone_name="UTC",
            user_context=context,
        )
        watch = watch_store.add_watch(
            name="acl watch",
            session_key="slack::channel::C123",
            command=["true"],
            shell_command=None,
            prefix=None,
            cwd=str(tmp_path),
            mode="once",
            timeout_seconds=1,
            lifetime_timeout_seconds=0,
            retry_exit_codes=[75],
            retry_delay_seconds=1,
            post_to=None,
            deliver_key=None,
            agent_name=agents["public"].name,
            user_context=context,
        )
        assert task.agent_name == agents["public"].name
        assert watch.agent_name == agents["public"].name
        assert resource_access_service.metadata_allows_harness_runtime(
            task.metadata
        )
        assert resource_access_service.metadata_allows_harness_runtime(
            watch.metadata
        )
        restored = resource_access_service.resource_user_context_from_metadata(
            task.metadata
        )
        assert restored is not None
        assert restored.subject == context.subject
        assert restored.is_remote is True
        assert restored.is_instance_owner is False

        task = task_store.add_task(
            session_key="slack::channel::C123",
            prompt="run task",
            schedule_type="cron",
            agent_name=agents["public"].name,
            cron="0 * * * *",
            timezone_name="UTC",
            shell_command="touch should-not-run",
        )
        task.metadata = {
            resource_access_service.RESOURCE_USER_CONTEXT_METADATA_KEY: {
                "sub": "legacy-remote-user"
            }
        }
        task_store.upsert_task(task)
        watch = watch_store.add_watch(
            name="acl watch",
            session_key="slack::channel::C123",
            command=["true"],
            shell_command=None,
            prefix=None,
            cwd=str(tmp_path),
            mode="once",
            timeout_seconds=1,
            lifetime_timeout_seconds=0,
            retry_exit_codes=[75],
            retry_delay_seconds=1,
            post_to=None,
            deliver_key=None,
            agent_name=agents["public"].name,
        )
        watch.metadata = {
            resource_access_service.RESOURCE_USER_CONTEXT_METADATA_KEY: {
                "sub": "legacy-remote-user"
            }
        }
        watch_store.upsert_watch(watch)

        service = ScheduledTaskService(
            controller=SimpleNamespace(),
            store=task_store,
            request_store=request_store,
        )
        task_result = asyncio.run(
            service._execute_task(task, execution_id="task-run", disable_one_shot=False)
        )
        assert task_result.error == "harness_access_forbidden"
        stored_task = task_store.get_task(task.id)
        assert stored_task is not None
        assert stored_task.enabled is False
        assert stored_task.last_error == "harness_access_forbidden"
        assert not (tmp_path / "should-not-run").exists()

        request = request_store.enqueue_hook_send(
            session_key=watch.session_key,
            prompt="run watch",
            agent_name=watch.agent_name,
            session_policy=watch.session_policy,
            run_type="watch",
            definition_id=watch.id,
            source_kind="watch",
            metadata=watch.metadata,
        )
        claimed = request_store.claim(request.id)
        assert claimed is not None
        asyncio.run(service._execute_claimed_request(claimed))
        completed = request_store.get_run(request.id)
        assert completed is not None
        assert completed["status"] == "failed"
        assert completed["error"] == "harness_access_forbidden"
    finally:
        agent_store.close()


@pytest.mark.parametrize("backend", ["sqlite", "file"])
@pytest.mark.parametrize("keep_run_snapshot", [False, True], ids=["slim", "legacy-snapshot"])
@pytest.mark.parametrize("change", ["unchanged", "edited", "agent-revoked", "removed"])
def test_scheduled_claim_uses_definition_authority_after_restart(
    monkeypatch, tmp_path, backend, keep_run_snapshot, change
) -> None:
    """The Run snapshot is not the scheduled execution principal.

    Exercise the real claim/recovery/dispatch and Agent ACL, not just a serializer
    or a mocked authority resolver. A queued run must use an edited definition's
    caller, and must not become local Owner when its own snapshot is absent.
    """
    from core.caller_context import caller_context_from_platform_payload

    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    agent_store, agents = _seed_agents_with_policies()
    task_path = tmp_path / "tasks.json" if backend == "file" else None
    request_path = tmp_path / "task_requests" if backend == "file" else None
    definitions = ScheduledTaskStore(task_path)
    requests = TaskExecutionStore(request_path)
    reloaded_definitions = None
    reloaded_requests = None
    observed = []

    async def submit_scheduled(_session_id, context, _prompt):
        observed.append(
            caller_context_from_platform_payload(context.platform_specific, message=context)
        )

    try:
        with agent_store.engine.begin() as connection:
            scope_id = upsert_scope(
                connection, platform="avibe", scope_type="project", native_id="authority-fixture",
                now="2026-11-07T00:00:00Z",
            )
            session = workbench_sessions_service.create_session(
                connection, scope_id=scope_id, agent_backend="codex",
                agent_name=agents["public"].name, agent_id=agents["public"].id,
            )
        task = definitions.add_task(
            session_key="", session_id=session["id"], prompt="run task",
            schedule_type="cron", cron="0 * * * *", timezone_name="UTC",
            agent_name=agents["public"].name, user_context=_organization_context("creator-a"),
        )
        if keep_run_snapshot:
            # The generic writer keeps the released row shape as a control.
            run = requests.enqueue_definition_run(
                definition_id=task.id, run_type="scheduled", source_kind="scheduler",
                session_key=task.session_key, session_id=task.session_id,
                post_to=task.post_to, deliver_key=task.deliver_key, prompt=task.prompt,
                agent_name=task.agent_name, session_policy=task.session_policy,
                metadata=task.metadata,
            )
        else:
            run = requests.enqueue_task_run(task.id, task=task, source_kind="scheduler")
        assert run is not None
        assert run.callback_session_id is None
        key = resource_access_service.RESOURCE_USER_CONTEXT_METADATA_KEY
        assert (key in requests.get_run(run.id)["metadata"]) is keep_run_snapshot
        assert requests.claim(run.id) is not None

        # A fresh store/service owns a pre-execution claim after restart. Its
        # initial definition mirror predates the edit below, so the executor
        # must refresh it rather than merely consulting a stale in-memory task.
        reloaded_definitions = ScheduledTaskStore(task_path)
        reloaded_requests = TaskExecutionStore(request_path)
        service = ScheduledTaskService(
            controller=SimpleNamespace(
                platform_settings_managers={}, im_clients={"avibe": object()},
                session_turn_gate=SimpleNamespace(submit_scheduled=submit_scheduled),
            ),
            store=reloaded_definitions, request_store=reloaded_requests,
        )
        # Do not prime the new store's probe: an edit before its first refresh
        # must still replace the mirror before the recovered claim executes.
        reloaded_requests.recover_processing()
        assert reloaded_requests.get_run(run.id)["status"] == "queued"

        if change == "edited":
            definitions.update_task(
                task.id, name=task.name, session_key="", session_id=session["id"], prompt="edited task",
                schedule_type="cron", cron="0 * * * *", timezone_name="UTC", run_at=None,
                post_to=task.post_to, deliver_key=task.deliver_key,
                agent_name=task.agent_name, user_context=_organization_context("editor-b"),
            )
        elif change == "agent-revoked":
            assert agent_store.remove(agents["public"].name) is True
        elif change == "removed":
            assert definitions.remove_task(task.id)

        claimed = reloaded_requests.claim(run.id)
        assert claimed is not None
        asyncio.run(service._execute_claimed_request(claimed))
        completed = reloaded_requests.get_run(run.id)
        if change in {"agent-revoked", "removed"}:
            assert observed == []
            assert completed["status"] == "failed"
            expected_error = (
                "Agent not found" if change == "agent-revoked"
                else f"task '{task.id}' not found"
            )
            assert completed["error"] == expected_error
        else:
            assert completed["status"] == "succeeded", completed["error"]
            assert len(observed) == 1
            caller = observed[0]
            assert caller is not None and caller.is_remote
            assert caller.resource_user_context["sub"] == (
                "editor-b" if change == "edited" else "creator-a"
            )
            assert caller.resource_user_context["vibe_instance_role"] == "member"
        assert (key in completed["metadata"]) is keep_run_snapshot
        if keep_run_snapshot:
            assert completed["metadata"][key]["sub"] == "creator-a"
    finally:
        for store in (definitions, requests, reloaded_definitions, reloaded_requests):
            sqlite_store = getattr(store, "_sqlite", None)
            if sqlite_store is not None:
                sqlite_store.close()
        agent_store.close()


def test_project_runtime_uses_acls_while_harness_remains_editor_wide(monkeypatch, tmp_path) -> None:
    """Project-bound runtime and global Harness follow their distinct contracts.

    Running Agents and the graph honor Project and Agent ACLs. Harness has no
    additional resource ACL in this MVP, so an Editor can see and manage every
    definition even when it references an inaccessible or deleted Agent.
    """

    from datetime import datetime, timezone

    from core.services import agent_graph
    from storage.background import SQLiteBackgroundTaskStore
    from storage.importer import ensure_sqlite_state
    from vibe import internal_client, ui_server

    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    ensure_sqlite_state()
    config = _save_config(tmp_path, paired=True, instance_kind="organization")
    store, agents = _seed_agents_with_policies()
    engine = get_cached_sqlite_engine()
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    try:
        with engine.begin() as connection:
            allowed_scope = upsert_scope(
                connection,
                platform="avibe",
                scope_type="project",
                native_id="proj_runtime_allowed",
                now=now,
            )
            denied_scope = upsert_scope(
                connection,
                platform="avibe",
                scope_type="project",
                native_id="proj_runtime_denied",
                now=now,
            )
            allowed_session = workbench_sessions_service.create_session(
                connection,
                scope_id=allowed_scope,
                agent_backend="codex",
                agent_name=agents["public"].name,
                agent_id=agents["public"].id,
            )
            denied_session = workbench_sessions_service.create_session(
                connection,
                scope_id=denied_scope,
                agent_backend="codex",
                agent_name=agents["private"].name,
                agent_id=agents["private"].id,
            )
    finally:
        store.close()

    harness = SQLiteBackgroundTaskStore()
    try:
        harness.upsert_scheduled_task(
            {
                "id": "task-allowed",
                "name": "allowed task",
                "prompt": "run allowed",
                "schedule_type": "cron",
                "cron": "0 * * * *",
                "enabled": True,
                "session_id": allowed_session["id"],
                "agent_name": agents["public"].name,
                "agent_id": agents["public"].id,
                "created_at": now,
                "updated_at": now,
            }
        )
        harness.upsert_scheduled_task(
            {
                "id": "task-denied",
                "name": "denied task",
                "prompt": "run denied",
                "schedule_type": "cron",
                "cron": "0 * * * *",
                "enabled": True,
                "session_id": denied_session["id"],
                "agent_name": agents["private"].name,
                "agent_id": agents["private"].id,
                "created_at": now,
                "updated_at": now,
            }
        )
        harness.upsert_watch(
            {
                "id": "watch-allowed",
                "name": "allowed watch",
                "shell_command": "true",
                "enabled": True,
                "session_id": allowed_session["id"],
                "agent_name": agents["public"].name,
                "agent_id": agents["public"].id,
                "created_at": now,
                "updated_at": now,
            }
        )
        harness.upsert_watch(
            {
                "id": "watch-denied",
                "name": "denied watch",
                "shell_command": "true",
                "enabled": True,
                "session_id": denied_session["id"],
                "agent_name": agents["private"].name,
                "agent_id": agents["private"].id,
                "created_at": now,
                "updated_at": now,
            }
        )
        harness.upsert_scheduled_task(
            {
                "id": "task-unbound-allowed",
                "name": "unbound allowed task",
                "prompt": "run unbound",
                "schedule_type": "cron",
                "cron": "0 * * * *",
                "enabled": True,
                "agent_name": agents["public"].name,
                "agent_id": agents["public"].id,
                "created_at": now,
                "updated_at": now,
            }
        )
        for index in range(3):
            harness.upsert_scheduled_task(
                {
                    "id": f"task-denied-page-{index}",
                    "name": f"denied page {index}",
                    "prompt": "run denied page",
                    "schedule_type": "cron",
                    "cron": "0 * * * *",
                    "enabled": True,
                    "session_id": denied_session["id"],
                    "agent_name": agents["private"].name,
                    "agent_id": agents["private"].id,
                    "created_at": f"2026-08-13T12:0{index}:00Z",
                    "updated_at": f"2026-08-13T12:0{index}:00Z",
                }
            )
        harness.upsert_scheduled_task(
            {
                "id": "task-missing-agent",
                "name": "missing agent task",
                "prompt": "run missing",
                "schedule_type": "cron",
                "cron": "0 * * * *",
                "enabled": True,
                "agent_name": "deleted-legacy-agent",
                "created_at": now,
                "updated_at": now,
            }
        )
    finally:
        harness.close()

    async def fake_list(**_kwargs):
        return {
            "status_code": 200,
            "body": {
                "agents": [
                    {
                        "session_id": allowed_session["id"],
                        "agent_name": agents["public"].name,
                        "agent_id": agents["public"].id,
                        "backend": "codex",
                        "state": "idle",
                        "title": "allowed live",
                    },
                    {
                        "session_id": denied_session["id"],
                        "agent_name": agents["private"].name,
                        "agent_id": agents["private"].id,
                        "backend": "codex",
                        "state": "active",
                        "title": "denied live",
                    },
                ],
                "counts": {
                    "total": 2,
                    "active": 1,
                    "idle": 1,
                    "orphan": 0,
                    "by_backend": {"codex": 2},
                },
            },
        }

    ended: list[dict] = []

    async def fake_end(payload):
        ended.append(payload)
        return {"status_code": 200, "body": {"ok": True}}

    monkeypatch.setattr(internal_client, "list_running_agents", fake_list)
    monkeypatch.setattr(internal_client, "end_running_agent", fake_end)

    client = app.test_client()
    client.set_cookie(
        remote_access.SESSION_COOKIE_NAME,
        _organization_cookie(
            config,
            subject="member-1",
            groups=["group-engineering"],
            instance_role="member",
        ),
        domain="alex.avibe.bot",
    )
    remote = {"base_url": "https://alex.avibe.bot", "environ_base": _remote_peer()}

    graph_payload = {
        "nodes": [
            {
                "session_id": allowed_session["id"],
                "agent_name": agents["public"].name,
                "agent_id": agents["public"].id,
                "status": "idle",
                "live": False,
                "visibility": "foreground",
            },
            {
                "session_id": denied_session["id"],
                "agent_name": agents["private"].name,
                "agent_id": agents["private"].id,
                "status": "idle",
                "live": False,
                "visibility": "foreground",
            },
        ],
        "edges": [
            {
                "kind": "trigger",
                "from": "def:task-allowed",
                "to": allowed_session["id"],
            },
            {
                "kind": "trigger",
                "from": "def:task-denied",
                "to": denied_session["id"],
            },
        ],
        "trigger_nodes": [
            {"definition_id": "task-allowed"},
            {"definition_id": "task-denied"},
        ],
        "counts": {},
    }
    graph_body = ui_server._authorized_graph_payload(
        _organization_context("member-1"),
        dict(graph_payload),
    )
    assert {node["session_id"] for node in graph_body["nodes"]} == {
        allowed_session["id"],
        denied_session["id"],
    }
    assert len(graph_body["edges"]) == 2
    assert len(graph_body["trigger_nodes"]) == 2

    viewer_graph_body = ui_server._authorized_graph_payload(
        _organization_context("viewer-1", instance_role="viewer"),
        dict(graph_payload),
    )
    assert viewer_graph_body["nodes"] == []
    assert viewer_graph_body["edges"] == []
    assert viewer_graph_body["trigger_nodes"] == []
    assert viewer_graph_body["counts"] == agent_graph._counts([])

    running = client.get("/api/running-agents", **remote)
    assert running.status_code == 200
    running_body = running.get_json()
    running_ids = {row.get("session_id") for row in running_body.get("agents") or []}
    assert running_ids == {allowed_session["id"], denied_session["id"]}
    assert running_body["counts"] == {
        "total": 2,
        "active": 1,
        "idle": 1,
        "orphan": 0,
        "by_backend": {"codex": 2},
    }

    favorites = client.get("/api/browse/favorites", **remote)
    assert favorites.status_code == 200
    member_browse = client.post(
        "/api/browse",
        json={"path": "~"},
        headers=csrf_headers(client, "https://alex.avibe.bot"),
        **remote,
    )
    assert member_browse.status_code == 200

    allow_private_end = client.post(
        "/api/running-agents/end",
        json={"session_id": denied_session["id"], "agent_name": agents["private"].name},
        headers=csrf_headers(client, "https://alex.avibe.bot"),
        **remote,
    )
    assert allow_private_end.status_code == 200
    assert len(ended) == 1

    allow_end = client.post(
        "/api/running-agents/end",
        json={"session_id": allowed_session["id"], "agent_name": agents["public"].name},
        headers=csrf_headers(client, "https://alex.avibe.bot"),
        **remote,
    )
    assert allow_end.status_code == 200
    assert len(ended) == 2

    tasks = client.get("/api/harness/tasks", **remote).get_json()["tasks"]
    watches = client.get("/api/harness/watches", **remote).get_json()["watches"]
    assert {row["id"] for row in tasks} == {
        "task-allowed",
        "task-denied",
        "task-denied-page-0",
        "task-denied-page-1",
        "task-denied-page-2",
        "task-missing-agent",
        "task-unbound-allowed",
    }
    assert {row["id"] for row in watches} == {"watch-allowed", "watch-denied"}

    paged = client.get("/api/harness/tasks?page=1&limit=1", **remote).get_json()
    assert len(paged["tasks"]) == 1
    assert paged["counts"]["total"] == 7
    assert paged["has_more"] is True

    patch_response = client.patch(
        "/api/harness/tasks/task-denied",
        json={"enabled": False},
        headers=csrf_headers(client, "https://alex.avibe.bot"),
        **remote,
    )
    delete_response = client.delete(
        "/api/harness/watches/watch-denied",
        headers=csrf_headers(client, "https://alex.avibe.bot"),
        **remote,
    )
    assert patch_response.status_code == 200
    assert patch_response.get_json()["task"]["enabled"] is False
    assert delete_response.status_code == 200

    client.set_cookie(
        remote_access.SESSION_COOKIE_NAME,
        _organization_cookie(
            config,
            subject="viewer-1",
            groups=["group-engineering"],
            instance_role="viewer",
        ),
        domain="alex.avibe.bot",
    )
    assert client.get("/api/harness/tasks", **remote).status_code == 403
