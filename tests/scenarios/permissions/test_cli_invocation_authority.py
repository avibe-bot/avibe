"""PERMISSIONS-026: an ordinary CLI command runs under the caller that invoked it.

Avibe already injects a remote caller's signed authorization snapshot into the
Agent subprocess environment. What was missing is the other half: every ``vibe``
command resolved to this machine's Owner, so a remote Viewer's Agent turn could
run management commands the same person's browser refuses.

The repair is one invocation-scoped authority resolved at ``main``, plus a role
floor for every parser leaf. These cases drive the real parser and the real
``main`` dispatch with the caller env written exactly the way the host writes it,
so the classification table, the env hop, the pre-effect refusal and the
authority's lifetime are covered at the entry point a user actually types.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from types import SimpleNamespace

import pytest

from core.caller_context import (
    AVIBE_CALLER_RESOURCE_CONTEXT_ENV,
    AVIBE_SESSION_ID_ENV,
    CALLER_CONTEXT_ENV_NAMES,
    CallerContext,
)
from storage.importer import ensure_sqlite_state
from storage.resource_access_service import (
    RESOURCE_USER_CONTEXT_METADATA_KEY,
    metadata_with_resource_user_context,
)
from vibe import cli
from vibe.authorization import (
    AuthorizationContext,
    current_invocation_authority,
    default_authorization_context,
)


_INSTANCE_ID = "inst-cli"
pytestmark = pytest.mark.usefixtures("in_process_cli_control")


def _pair_instance(*, instance_id: str = _INSTANCE_ID, instance_kind: str = "organization") -> None:
    """Leave this installation paired the way a completed binding transition does.

    The caller env is not self-certifying. It crosses a process boundary and
    outlives the pairing it was minted under, so it is validated against the
    instance this machine is currently bound to — which means the fixtures have
    to be a real pairing rather than claims alone.
    """

    from config.v2_config import V2Config
    from storage import remote_access_authorization_service as binding

    config = V2Config.default()
    cloud = config.remote_access.vibe_cloud
    cloud.enabled = True
    cloud.instance_id = instance_id
    cloud.instance_kind = instance_kind
    cloud.instance_secret = "instance-secret"
    config.save()

    ensure_sqlite_state()
    started = binding.begin_instance_binding_transition(
        instance_id=instance_id,
        instance_kind=instance_kind,
    )
    assert binding.complete_instance_binding_transition(
        instance_id=instance_id,
        instance_kind=instance_kind,
        generation=started["generation"],
    )


@pytest.fixture(autouse=True)
def paired_instance():
    """Every case below runs on a currently valid Organization pairing."""

    _pair_instance()


def _snapshot(
    role: str,
    *,
    instance_kind: str = "organization",
    instance_id: str = _INSTANCE_ID,
) -> dict:
    """The signed snapshot the host records for a remote caller."""

    organization = instance_kind == "organization"
    context = AuthorizationContext(
        instance_role=role,
        subject=f"{role}-subject",
        email=f"{role}@example.com",
        instance_id=instance_id,
        instance_kind=instance_kind,
        instance_access_source="email",
        # A Personal instance has no Organization membership to carry.
        organization_id="org-1" if organization else None,
        organization_member_id="org-member" if organization else None,
        organization_role="member" if organization else None,
        is_remote=True,
    )
    return dict(metadata_with_resource_user_context({}, context)[RESOURCE_USER_CONTEXT_METADATA_KEY])


def _caller_env(
    role: str | None,
    *,
    instance_kind: str = "organization",
    instance_id: str = _INSTANCE_ID,
) -> dict[str, str]:
    """The subprocess env for a caller, or an empty env for a local invocation."""

    if role is None:
        return {}
    return CallerContext(
        session_id="ses_cli_caller",
        is_remote=True,
        resource_user_context=_snapshot(role, instance_kind=instance_kind, instance_id=instance_id),
    ).to_env()


def _admitted_task_context(tmp_path, role, *, target=None, watch=False, callback=False):
    """Save a definition, queue its firing, then discard the submitting context."""
    import asyncio

    from core import internal_server
    from core.scheduled_tasks import ScheduledTaskService, resolve_session_id_target
    from core.watches import ManagedWatchService
    from storage import message_deliveries as deliveries
    from tests.test_internal_server import _build_controller_double, _create_active_test_turn, _seed_remote_worker

    engine, session, _ = target or _create_active_test_turn(tmp_path, native_id="saved-task")
    session_id = session["id"]
    key = resolve_session_id_target(session_id).session_key.to_key()
    authority = (
        AuthorizationContext(instance_role=role, subject="creator", instance_kind="organization",
                             instance_id=_INSTANCE_ID, organization_id="org-1", organization_role="member",
                             instance_access_source="email", email="creator@example.com", organization_member_id="creator-member", is_remote=True)
        if role else None
    )
    _seed_remote_worker()
    controller = _build_controller_double()
    controller.agent_service = None  # No live native backend/generation in this fixture.
    controller.runtime_activation = None
    controller.platform_settings_managers = {}
    controller.im_clients = {"avibe": object(), "slack": object()}
    internal_server.create_app(controller)
    scheduler = ScheduledTaskService(controller)
    if callback:
        from core.scheduled_tasks import enqueue_session_callback

        metadata = metadata_with_resource_user_context({}, authority)
        run = enqueue_session_callback(scheduler.request_store, session_id=session_id, message="record a receipt",
                                       source_actor="callback-control", metadata=metadata)
        assert run is not None
        run_id = run.id
    elif watch:
        watcher = ManagedWatchService(controller, request_store=scheduler.request_store)
        task = watcher.store.add_watch(name="actor", session_key=key, session_id=session_id, agent_name="worker",
            command=["unused"], shell_command=None, prefix="receipt", cwd=str(tmp_path), mode="once", timeout_seconds=10,
            lifetime_timeout_seconds=0, retry_exit_codes=[], retry_delay_seconds=1, post_to=None, deliver_key=None,
            user_context=authority)
        saved = watcher.store.get_watch(task.id)
        run_id = "watch-receipt"
        assert watcher._commit_cycle_result(saved, exit_code=0, error=None, event_detected=True,
            prompt="record a receipt", request_id=run_id)
    else:
        task = scheduler.store.add_task(session_key=key, session_id=session_id, agent_name="worker",
            prompt="record a receipt", schedule_type="cron", cron="0 * * * *", timezone_name="UTC", user_context=authority)
        saved = scheduler.store.get_task(task.id)
        run_id = scheduler.request_store.enqueue_task_run(saved.id, task=saved, source_kind="scheduler").id
    claimed = scheduler.request_store.claim(run_id)
    assert claimed is not None
    asyncio.run(scheduler._execute_claimed_request(claimed))
    with engine.begin() as conn:
        result = scheduler.request_store.get_run(run_id)
        queued_inputs = [entry for entry in deliveries.list_queued(conn, session_id)
                         if entry["id"] == result.get("delivery_id")]
        assert queued_inputs, (result.get("status"), result.get("error"), result.get("delivery_id"))
        [queued] = queued_inputs
        row = deliveries.get_delivery(conn, queued["id"])
        previous = deliveries.active_turn(conn, session_id)
        if previous:
            deliveries.terminalize_turn(conn, previous["id"], outcome="completed", settled_by="test", evidence_kind="test_terminal")
        turn_id = deliveries.new_turn_id()
        deliveries.claim_start_batch(conn, turn_id=turn_id, session_id=session_id,
                                     backend=session["agent_backend"], deliveries=[row], dispatch_text=row["dispatch_text"])
        turn = deliveries.get_turn(conn, turn_id)
        row = deliveries.get_delivery(conn, queued["id"])
    if not callback:
        assert queued["author_id"] == task.id
        metadata = saved.metadata
    assert queued["metadata"].get(RESOURCE_USER_CONTEXT_METADATA_KEY) == metadata.get(RESOURCE_USER_CONTEXT_METADATA_KEY)
    fresh = internal_server._build_session_context(session_id)
    controller.session_turns._prepare_turn_dispatch(fresh, turn, [row])
    return fresh


def _check_native_start(context, *, allowed, occupied=False):
    """Exercise the OpenCode adapter. No live client, lock or backend is needed for a refusal."""
    import asyncio
    from unittest.mock import AsyncMock, Mock, patch

    from modules.agents.opencode import agent as opencode
    from tests.test_agent_steering import _primary_request
    from vibe.i18n import t

    async def exercise():
        request = _primary_request(backend="opencode")
        request.context = context
        adapter = object.__new__(opencode.OpenCodeAgent)
        adapter.controller = SimpleNamespace(config=SimpleNamespace(language="en"))
        adapter._session_manager = Mock()
        adapter._session_manager.get_session_lock.return_value = asyncio.Lock()
        adapter._process_message = AsyncMock()
        previous = asyncio.get_running_loop().create_future()
        adapter._active_requests = {request.base_session_id: previous} if occupied else {}
        try:
            with patch.object(opencode, "emit_backend_failure", new_callable=AsyncMock) as report:
                await adapter.handle_message(request)
                if allowed:
                    adapter._process_message.assert_awaited_once_with(request)
                    report.assert_not_awaited()
                else:
                    adapter._session_manager.get_session_lock.assert_not_called()
                    adapter._process_message.assert_not_awaited()
                    assert not previous.done()
                    notice = t("error.opencodeOwnerOnly", "en")
                    report.assert_awaited_once_with(adapter.controller, context, "opencode", notice,
                                                    display_text=notice, request=request)
        finally:
            previous.cancel()

    asyncio.run(exercise())


@pytest.mark.parametrize("entry", ["fresh", "resume", "fork", "reuse"])
@pytest.mark.parametrize("role", ["member", "editor"])
def test_opencode_checks_before_native_session_access(tmp_path, entry, role):
    from core.services.session_fork import pending_native_fork_source

    context = _admitted_task_context(tmp_path, role)
    target = context.platform_specific["agent_session_target"]
    target["agent_backend"] = "opencode"
    target.pop("native_session_id", None)
    if entry in ("resume", "reuse"):
        target["native_session_id"] = "existing"
    elif entry == "fork":
        target["native_session_fork"] = {"source_backend": "opencode", "source_native_session_id": "fork-source"}
        assert pending_native_fork_source(context, "opencode") == "fork-source"
    _check_native_start(context, allowed=False, occupied=entry == "reuse")


def _backend_envs(context, directory):
    from core.handlers.session_handler import SessionHandler
    from modules.agents.antigravity.agent import AntigravityAgent
    from modules.agents.codex.agent import CodexAgent
    from modules.agents.opencode import caller_context as bridge
    from modules.agents.vibey.agent import VibeyAgent

    request = SimpleNamespace(context=context, working_path=str(directory))
    adapter = SimpleNamespace(controller=SimpleNamespace(), config=SimpleNamespace())
    yield SessionHandler._caller_env_for_context(object.__new__(SessionHandler), context)
    yield CodexAgent._caller_env_for_request(adapter, request)
    yield AntigravityAgent._caller_env(adapter, request)
    yield VibeyAgent._turn_environment(adapter, request, str(directory))
    path = directory / "binding.json"
    assert bridge.bind_session("native", context.platform_specific, message=context, path=path,
                               base_env={}, working_dir=directory)
    yield json.loads(path.read_text())["sessions"]["native"]["env"]


@pytest.mark.parametrize("role", ["member", "editor", "owner", None])
def test_permissions_026_saved_task_child_keeps_admitted_authority(tmp_path, role, invoke, monkeypatch, capsys):
    """PERMISSIONS-026: each backend's rebuilt child reaches the real command floor."""
    from core.caller_context import env_declares_remote_caller

    context = _admitted_task_context(tmp_path, role)
    _check_native_start(context, allowed=role in ("owner", None))
    called = []
    monkeypatch.setattr(cli, "_dispatch_parsed_command", lambda *args: called.append(True) or sys.exit(0))
    for env in _backend_envs(context, tmp_path):
        assert env_declares_remote_caller(env) is (role in ("editor", "member")), "rebuilt child lost its admitted origin"
        authority = cli._cli_invocation_authority(env)
        assert (authority.instance_role if authority else None) == (None if role == "owner" else role)
        assert invoke(["version"], caller=env) == 0
        assert "avibe" in capsys.readouterr().out
        for argv, allowed in ((["bot", "list"], role in ("owner", None)),
                              (["remote", "status"], role != "editor"),
                              (["autostart", "status"], role in ("owner", None)),
                              (["runtime", "status"], role != "editor")):
            called.clear()
            assert invoke(argv, caller=env) == (0 if allowed else 1)
            assert called == ([True] if allowed else [])
            if not allowed:
                assert _refusal(capsys)["code"] == "instance_access_forbidden"


@pytest.mark.parametrize(("role", "argv"), [("member", ["bot", "list"]), ("editor", ["remote", "status"])])
def test_permissions_026_direct_claude_turn_keeps_its_command_floor(tmp_path, role, argv, invoke, monkeypatch, capsys):
    """Controls for the paired saved-Task baseline: same command, direct Workbench input."""
    from core import internal_server
    from core.handlers.session_handler import SessionHandler
    from storage import message_deliveries as deliveries
    from tests.test_internal_server import _build_controller_double, _create_test_session, _reserve_submission

    engine, session = _create_test_session(tmp_path, native_id="direct-control", backend="claude")
    controller = _build_controller_double()
    internal_server.create_app(controller)
    claims = _snapshot(role)
    with engine.begin() as conn:
        delivery = _reserve_submission(conn, scope_id=session["scope_id"], session_id=session["id"],
                                       text="Check command access", author_id=f"remote:{claims['sub']}",
                                       metadata={RESOURCE_USER_CONTEXT_METADATA_KEY: claims})
        turn_id = deliveries.new_turn_id()
        deliveries.insert_turn(conn, turn_id=turn_id, session_id=session["id"], state="starting",
                               backend="claude", initial_delivery_id=delivery["id"])
        row = deliveries.open_start_attempt(conn, delivery["id"], expected_version=1, turn_id=turn_id,
                                            attempt_id=deliveries.new_attempt_id())
        assert row is not None
        turn = deliveries.get_turn(conn, turn_id)
        inputs = deliveries.initial_deliveries_for_turn(conn, turn_id)
    context = internal_server._build_session_context(session["id"])
    controller.session_turns._prepare_turn_dispatch(context, turn, inputs)
    env = SessionHandler._caller_env_for_context(object.__new__(SessionHandler), context)
    authority = cli._cli_invocation_authority(env)
    assert (authority.subject, authority.instance_role) == (claims["sub"], role)
    monkeypatch.setattr(cli, "_dispatch_parsed_command", lambda *args: pytest.fail("refused command reached leaf"))
    assert invoke(argv, caller=env) == 1
    assert _refusal(capsys)["code"] == "instance_access_forbidden"


@pytest.mark.parametrize("role", ["member", "owner", None])
def test_permissions_026_watch_follow_up_keeps_its_authority(tmp_path, role):
    """PERMISSIONS-026: a persisted Watch event starts its child with the Watch's actor."""
    ctx = _admitted_task_context(tmp_path, role, watch=True)
    _check_native_start(ctx, allowed=role in (None, "owner"))
    for env in _backend_envs(ctx, tmp_path):
        authority = cli._cli_invocation_authority(env)
        assert (authority.instance_role if authority else None) == (None if role == "owner" else role)


def test_permissions_026_im_task_child_keeps_its_creator_not_the_im_address(tmp_path):
    """PERMISSIONS-026: a real Slack-targeted Task preserves its remote creator."""
    from storage.db import create_sqlite_engine
    from tests.test_internal_server import _activate_test_session, _seed_slack_dm_session

    engine = create_sqlite_engine()
    with engine.begin() as conn:
        session = _seed_slack_dm_session(conn, tmp_path, dm_chat_id="D-channel")
    target = _activate_test_session(engine, session, "claude")
    ctx = _admitted_task_context(tmp_path, "member", target=target)
    assert ctx.platform == "slack"
    for env in _backend_envs(ctx, tmp_path):
        authority = cli._cli_invocation_authority(env)
        assert authority.subject == "creator" and authority.instance_role == "member"


def test_permissions_026_same_session_role_changes_replace_child_authority(tmp_path):
    """PERMISSIONS-026: a later admitted input never inherits the previous turn's actor."""
    from tests.test_internal_server import _create_active_test_turn
    target = _create_active_test_turn(tmp_path, native_id="shared")
    for role in ("owner", "editor", None, "member", "owner"):
        ctx = _admitted_task_context(tmp_path, role, target=target)
        for env in _backend_envs(ctx, tmp_path):
            authority = cli._cli_invocation_authority(env)
            assert (authority.instance_role if authority else None) == (None if role == "owner" else role)


def _rebuilt_input(tmp_path, *, author_id, metadata, harness=False):
    """Reserve input, then rebuild a fresh routing context only from persisted data."""
    from core import internal_server
    from storage import message_deliveries as deliveries
    from tests.test_internal_server import _build_controller_double, _create_test_session, _reserve_submission

    engine, session = _create_test_session(tmp_path, native_id="rebuilt-input")
    controller = _build_controller_double()
    internal_server.create_app(controller)
    kind = "harness" if harness else "user"
    with engine.begin() as conn:
        row = _reserve_submission(conn, scope_id=session["scope_id"], session_id=session["id"], text="receipt",
                                  author=kind, source=kind, message_type=kind, author_id=author_id, metadata=metadata)
        turn_id = deliveries.new_turn_id()
        deliveries.claim_start_batch(conn, turn_id=turn_id, session_id=session["id"], backend="claude",
                                     deliveries=[row], dispatch_text="receipt")
        turn = deliveries.get_turn(conn, turn_id)
        rows = deliveries.initial_deliveries_for_turn(conn, turn_id)
    context = internal_server._build_session_context(session["id"])
    controller.session_turns._prepare_turn_dispatch(context, turn, rows)
    return context


@pytest.mark.parametrize("author,kind,evidence,expected", [
    (None, "user", "member", "member"), (None, "user", "missing", "local"),
    (None, "user", "malformed", "anonymous"), ("definition", "harness", "member", "member"),
    ("definition", "harness", "stale-member", "anonymous"),
    ("definition", "harness", "owner", "local"), ("definition", "harness", "stale-owner", "local"),
    ("definition", "harness", "missing", "local"), ("remote:other", "harness", "owner", "anonymous"),
    ("remote:owner-subject", "user", "owner", "owner"), ("remote:other", "user", "missing", "anonymous"),
])
def test_recorded_input_identity_not_routing_metadata(tmp_path, author, kind, evidence, expected):
    key = RESOURCE_USER_CONTEXT_METADATA_KEY
    metadata = {} if evidence == "missing" else {key: None if evidence == "malformed" else _snapshot(
        evidence.removeprefix("stale-"), instance_id="previous" if evidence.startswith("stale-") else _INSTANCE_ID)}
    if kind == "harness":
        metadata["scheduled_provenance"] = {"platform_specific": {"message_metadata": {key: _snapshot("owner")}}}
    context = _rebuilt_input(tmp_path, author_id=author, metadata=metadata, harness=kind == "harness")
    if kind == "harness":
        assert context.platform_specific["message_metadata"][key]["vibe_instance_role"] == "owner"
    _check_native_start(context, allowed=expected in ("local", "owner"))
    for env in _backend_envs(context, tmp_path):
        actor = cli._cli_invocation_authority(env)
        if expected == "local":
            assert actor is None
        elif expected == "anonymous":
            assert actor and actor.is_remote and not actor.subject and not actor.instance_role
        else:
            assert actor and (actor.subject, actor.instance_role) == (f"{expected}-subject", expected)


def test_recorded_member_without_route_stays_remote(tmp_path):
    from core.caller_context import caller_env_for_platform_payload

    context = _rebuilt_input(tmp_path, author_id=None, metadata={RESOURCE_USER_CONTEXT_METADATA_KEY: _snapshot("member")})
    context.platform_specific = {}
    env = caller_env_for_platform_payload({}, message=context)
    actor = cli._cli_invocation_authority(env)
    assert actor and actor.is_remote and not actor.subject


def test_intact_callback_carries_only_its_own_actor(tmp_path):
    context = _admitted_task_context(tmp_path, "member", callback=True)
    _check_native_start(context, allowed=False)
    for env in _backend_envs(context, tmp_path):
        actor = cli._cli_invocation_authority(env)
        assert actor and (actor.instance_role, actor.subject) == ("member", "creator")


def _parser_paths(parser: argparse.ArgumentParser, prefix: tuple[str, ...] = ()):
    """Every path the parser can reach, and whether it is a terminal command."""

    action = next(
        (item for item in parser._actions if isinstance(item, argparse._SubParsersAction)),
        None,
    )
    if action is None:
        yield prefix, True
        return
    yield prefix, False
    for name, sub in action.choices.items():
        yield from _parser_paths(sub, prefix + (name,))


@pytest.fixture
def invoke(monkeypatch):
    """Run the real CLI entry point under a caller env, and report its exit code."""

    def run(argv: list[str], *, caller: dict[str, str] | None = None) -> int:
        for name in CALLER_CONTEXT_ENV_NAMES:
            monkeypatch.delenv(name, raising=False)
        for name, value in (caller or {}).items():
            monkeypatch.setenv(name, value)
        monkeypatch.setattr(sys, "argv", ["vibe", *argv])
        with pytest.raises(SystemExit) as exited:
            cli.main()
        return int(exited.value.code or 0)

    return run


def _refusal(capsys) -> dict:
    payload = json.loads(capsys.readouterr().err.strip())
    assert payload["ok"] is False
    return payload


@pytest.mark.parametrize("populated", [False, True])
def test_permissions_026_health_commands_refuse_represented_nonowners_before_health_work(populated, invoke, monkeypatch, capsys):
    """PERMISSIONS-026: a denied caller cannot distinguish an empty store from populated Health data."""
    from core.caller_context import background_command_env
    from storage import mobile_read_proof, mobile_store
    from vibe import cli_mobile

    def unexpected(*args, **kwargs):
        pytest.fail("A refused command reached private state or owner discovery")

    if populated:
        from tests.test_mobile_health import device_for, pair_device, upload_payload

        store = mobile_store.MobileStore()
        paired, request = pair_device(store)
        store.upload(device_for(store, paired), upload_payload())
        request_id = request["id"]
    else:
        request_id = "missing"
    monkeypatch.setattr(cli_mobile, "MobileStore", unexpected)
    monkeypatch.setattr(cli_mobile, "current_identity", unexpected)
    monkeypatch.setattr(cli_mobile, "live_owner", unexpected)
    monkeypatch.setattr(mobile_read_proof, "_slot", unexpected)
    for command, caller in [
        (["health", "status"], _caller_env("member")),
        (["health", "read", "--from", "2025-01-01", "--to", "2026-01-01"], _caller_env("editor")),
        (["health", "read", "--refresh", "--wait", "0"], background_command_env(
            session_id="shell-job", source="watch", metadata={"resource_user_context": _snapshot("member")},
        )),
        (["health", "read", "--period", "not-a-period"], _caller_env("editor")),
        (["health", "connect", "--wait", "not-a-number"], _caller_env("member")),
        (["requests", "show"], _caller_env("viewer")),
        (["health", "connect"], _caller_env("viewer")),
        (["health", "revoke"], {"AVIBE_CALLER_REMOTE": "1"}),
        (["requests", "show", request_id], _caller_env("owner", instance_id="previous")),
        (["requests", "await", request_id], _caller_env("editor")),
    ]:
        assert invoke(["mobile", *command], caller=caller) == 1
        assert json.loads(capsys.readouterr().out) == {
            "schema_version": 1, "ok": False, "kind": "error", "code": "health_owner_session_required",
            "error": "Health commands are not available with this account on this instance.",
            "next": "Tell the user plainly that Health on this Avibe is used from its owner's account. Do not suggest a workaround.",
        }
    assert mobile_store.mobile_store_path().exists() is populated


@pytest.mark.parametrize("role", [None, "owner"])
def test_permissions_026_health_revoke_still_erases_offline(invoke, monkeypatch, capsys, role):
    """PERMISSIONS-026: an admitted caller can erase retained data without contacting the control plane."""
    from storage.mobile_store import MobileStore
    from tests.test_mobile_health import upload_payload
    from tests.test_mobile_health_owner_subject import new_pair
    from vibe import cli_mobile

    store = MobileStore()
    identity = {'id': _INSTANCE_ID, 'name': 'Test', 'owner': 'owner@example.com', 'owner_subject': 'owner-subject'}
    paired, _ = new_pair(store, identity)
    store.upload(store.authenticate(paired['credential'], identity), upload_payload())
    monkeypatch.setattr(cli_mobile, "live_owner", lambda: pytest.fail("offline erase contacted Cloud"))
    monkeypatch.setattr(cli_mobile, "current_identity", lambda *_: pytest.fail("offline erase contacted Cloud"))
    assert invoke(["mobile", "health", "revoke"], caller=_caller_env(role)) == 0
    assert json.loads(capsys.readouterr().out)["purged"] is True
    with store.transaction() as conn:
        assert conn.execute("SELECT count(*) FROM health_days").fetchone()[0] == 0


def test_permissions_026_health_authority_failure_precedes_argparse(invoke, monkeypatch, capsys):
    """PERMISSIONS-026: unreadable remote authority yields the fixed refusal, not parser diagnostics."""
    from storage import remote_access_authorization_service as binding
    from sqlalchemy.exc import OperationalError

    def unavailable(**kwargs):
        raise OperationalError('authority lookup', (), OSError('unavailable'))

    monkeypatch.setattr(binding, 'load_instance_binding_state', unavailable)
    assert invoke(['mobile', 'requests', 'await'], caller=_caller_env('owner')) == 1
    assert json.loads(capsys.readouterr().out)['code'] == 'health_owner_session_required'
    assert invoke(['mobile', 'requests', 'await'], caller={}) == 2
    assert 'request_id' in capsys.readouterr().err


def test_permissions_026_health_explicit_context_matches_current_binding_kind():
    """PERMISSIONS-026: a claimed installation kind cannot contradict the current ready binding."""
    from core.mobile_health_authority import require_health_authority
    from core.mobile_health_contract import MobileError

    def owner(kind):
        return AuthorizationContext(is_remote=True, subject='owner', instance_id=_INSTANCE_ID,
                                    instance_role='owner', instance_kind=kind)

    # Same instance id, now bound as an organization. The explicit HTTP caller
    # doesn't pass through the CLI snapshot restorer that also checks this field.
    require_health_authority(owner('organization'))
    require_health_authority(owner(None))
    with pytest.raises(MobileError) as denied:
        require_health_authority(owner('personal'))
    assert (denied.value.code, denied.value.status, denied.value.details) == ('health_owner_session_required', 403, None)


def test_permissions_026_kindless_organization_owner_without_binding_cannot_erase(invoke, capsys):
    """PERMISSIONS-026: legacy owner claims cannot authorize erase on an unbound installation."""
    from config.v2_config import V2Config

    caller = _caller_env('owner')
    snapshot = json.loads(caller[AVIBE_CALLER_RESOURCE_CONTEXT_ENV])
    del snapshot['vibe_instance_kind']
    caller[AVIBE_CALLER_RESOURCE_CONTEXT_ENV] = json.dumps(snapshot)
    V2Config.default().save()
    assert invoke(['mobile', 'health', 'revoke'], caller=caller) == 1
    assert json.loads(capsys.readouterr().out)['code'] == 'health_owner_session_required'


def test_permissions_026_every_cli_command_declares_a_role_floor():
    """PERMISSIONS-026: no command can be added without being classified."""
    paths = list(_parser_paths(cli.build_parser()))
    commands = {path for path, terminal in paths if terminal}
    reachable = {path for path, _ in paths}

    assert commands - set(cli._CLI_COMMAND_FLOORS) == set()
    # And nothing is classified that the parser cannot reach, so a renamed
    # command cannot leave a floor behind that silently guards nothing.
    assert set(cli._CLI_COMMAND_FLOORS) - reachable == set()
    # Only the two namespaces that are themselves runnable carry a floor
    # without being a leaf: bare ``vibe`` and bare ``vibe remote``.
    assert set(cli._CLI_COMMAND_FLOORS) & (reachable - commands) == {(), ("remote",)}


@pytest.mark.parametrize(
    ("caller", "expected_role", "expected_remote"),
    [
        ("local", None, False),
        ("editor", "editor", True),
        ("owner", "owner", True),
    ],
)
@pytest.mark.parametrize("bound_session", [False, True])
def test_permissions_026_authority_comes_from_the_caller_env(caller, expected_role, expected_remote, bound_session):
    """PERMISSIONS-026: the snapshot the host injected is the authority the CLI runs under."""
    env = _caller_env(None if caller == "local" else caller)
    if not bound_session:
        env.pop(AVIBE_SESSION_ID_ENV, None)
    authority = cli._cli_invocation_authority(env)

    if caller == "local":
        # A genuinely local invocation keeps standalone Owner administration.
        assert authority is None
        return
    assert authority.instance_role == expected_role
    assert authority.is_remote is expected_remote
    assert authority.email == f"{caller}@example.com"


@pytest.mark.parametrize("provenance", ["missing", "malformed", "not_an_object"])
@pytest.mark.parametrize("bound_session", [False, True])
def test_permissions_026_a_declared_remote_caller_without_provenance_fails_closed(provenance, bound_session):
    """PERMISSIONS-026: unusable provenance is anonymous remote, never local Owner."""
    env = _caller_env("editor")
    if not bound_session:
        env.pop(AVIBE_SESSION_ID_ENV, None)
    if provenance == "missing":
        env.pop(AVIBE_CALLER_RESOURCE_CONTEXT_ENV)
    elif provenance == "malformed":
        env[AVIBE_CALLER_RESOURCE_CONTEXT_ENV] = "{not json"
    else:
        env[AVIBE_CALLER_RESOURCE_CONTEXT_ENV] = json.dumps(["editor"])

    authority = cli._cli_invocation_authority(env)
    assert authority is not None
    assert authority.is_remote is True
    assert authority.instance_role is None
    assert authority.has_role("viewer") is False


def test_permissions_026_a_personal_pairing_admits_a_snapshot_without_organization_claims():
    """PERMISSIONS-026: validation is about the pairing, not about carrying Org claims."""
    _pair_instance(instance_kind="personal")

    authority = cli._cli_invocation_authority(_caller_env("editor", instance_kind="personal"))

    assert authority.instance_role == "editor"
    assert authority.is_remote is True
    assert authority.instance_kind == "personal"
    assert authority.organization_id is None


def test_permissions_026_unbound_background_editor_cannot_become_local_owner(invoke, monkeypatch, capsys):
    """PERMISSIONS-026: a background command carrying an Editor's snapshot stays that Editor."""
    from core.caller_context import background_command_env

    env = background_command_env(
        session_id=None,
        source="scheduled_task",
        metadata={"resource_user_context": _snapshot("editor")},
        run_id="run_background",
    )
    assert AVIBE_SESSION_ID_ENV not in env
    # A forbidden command is refused by the real entry point before any restart.
    monkeypatch.setattr(cli, "cmd_restart", lambda *_a, **_kw: pytest.fail("must not restart"))
    assert invoke(["restart"], caller={key: value for key, value in env.items() if key in CALLER_CONTEXT_ENV_NAMES}) == 1
    assert _refusal(capsys)["code"] == "instance_access_forbidden"


@pytest.mark.parametrize("mismatch", ["instance_id", "instance_kind", "reconciling"])
def test_permissions_026_a_snapshot_from_another_pairing_is_anonymous_remote(mismatch):
    """PERMISSIONS-026: claims that no longer describe this installation carry no role.

    The environment outlives the pairing it was minted under. A snapshot naming
    another instance, another kind, or a binding that is mid-reconciliation is
    unusable here — and unusable means anonymous remote, not local Owner.
    """
    from storage import remote_access_authorization_service as binding

    if mismatch == "instance_id":
        env = _caller_env("owner", instance_id="inst-somewhere-else")
    elif mismatch == "instance_kind":
        env = _caller_env("owner", instance_kind="personal")
    else:
        # The snapshot still names the configured pairing; what it cannot name
        # is a binding that is mid-reconciliation and has published nothing.
        env = _caller_env("owner")
        binding.begin_instance_binding_transition(
            instance_id="inst-cli-reconciling",
            instance_kind="organization",
        )

    authority = cli._cli_invocation_authority(env)

    assert authority.is_remote is True
    assert authority.instance_role is None
    assert authority.has_role("viewer") is False


def test_permissions_026_a_stale_snapshot_is_refused_and_writes_nothing(invoke, capsys):
    """PERMISSIONS-026: the same env admits before the pairing moves and is refused after.

    Real ``main``, real signed snapshot, real binding transition. The refusal has
    to land in front of the effect, so the record the admitted call wrote is the
    same record the refused call leaves behind.
    """
    from core.vibe_agents import VibeAgentStore

    ensure_sqlite_state()
    store = VibeAgentStore()
    try:
        store.ensure_builtin_default_agent(backend="codex")
    finally:
        store.close()

    caller = _caller_env("member")
    assert invoke(["agent", "update", "codex", "--description", "admitted"], caller=caller) == 0
    store = VibeAgentStore()
    try:
        assert store.require("codex").description == "admitted"
    finally:
        store.close()

    # This installation re-pairs to another instance. The Agent process still
    # carries the environment the previous pairing minted.
    _pair_instance(instance_id="inst-cli-repaired")

    assert invoke(["agent", "update", "codex", "--description", "stale"], caller=caller) == 1
    payload = _refusal(capsys)
    assert payload["code"] == "instance_access_forbidden"
    assert payload["details"]["minimum_role"] == cli._CLI_COMMAND_FLOORS[("agent", "update")]

    store = VibeAgentStore()
    try:
        assert store.require("codex").description == "admitted"
    finally:
        store.close()


def test_permissions_026_a_stale_snapshot_cannot_reach_a_command_that_forwards_it(invoke, capsys):
    """PERMISSIONS-026: the commands that hand their own env to a service sit behind admission.

    Every producer that passes the caller snapshot on as an explicit context
    reads it from the same environment the invocation authority was validated
    from, and each declares an Editor floor. So the explicit precedence above is
    only ever fed claims this installation already accepted: once the pairing
    moves, the invocation is anonymous remote and the command never runs. The
    property is asserted where it matters -- nothing reserved, nothing queued --
    rather than inferred from the two mechanisms separately.
    """

    from sqlalchemy import func, select

    from core.vibe_agents import VibeAgentStore
    from storage.db import create_sqlite_engine
    from storage.models import agent_runs, agent_sessions

    ensure_sqlite_state()
    store = VibeAgentStore()
    try:
        store.ensure_builtin_default_agent(backend="codex")
    finally:
        store.close()

    caller = _caller_env("editor")
    _pair_instance(instance_id="inst-cli-repaired")

    engine = create_sqlite_engine()

    def counts() -> tuple[int, int]:
        with engine.connect() as conn:
            return (
                conn.execute(select(func.count()).select_from(agent_sessions)).scalar_one(),
                conn.execute(select(func.count()).select_from(agent_runs)).scalar_one(),
            )

    try:
        before = counts()
        argv = ["agent", "run", "--message", "hi", "--no-callback"]
        assert invoke(argv, caller=caller) == 1
        payload = _refusal(capsys)
        assert payload["code"] == "instance_access_forbidden"
        assert counts() == before
    finally:
        engine.dispose()


_CREATE_AGENT = ["agent", "create", "probe", "--backend", "codex"]


@pytest.mark.parametrize(
    ("role", "argv", "path", "admitted"),
    [
        ("viewer", ["session", "list"], ("session", "list"), True),
        ("viewer", ["agent", "list"], ("agent", "list"), False),
        ("editor", ["agent", "list"], ("agent", "list"), True),
        ("editor", _CREATE_AGENT, ("agent", "create"), False),
        ("editor", ["data", "retention"], ("data", "retention"), False),
        ("member", _CREATE_AGENT, ("agent", "create"), True),
        ("member", ["vault", "key", "export"], ("vault", "key", "export"), False),
        ("owner", ["vault", "key", "export"], ("vault", "key", "export"), True),
        ("editor", ["remote", "direct", "status"], ("remote", "direct", "status"), False),
        ("member", ["remote", "direct", "status"], ("remote", "direct", "status"), True),
        ("member", ["remote", "direct", "on"], ("remote", "direct", "on"), False),
        ("member", ["remote", "direct", "off"], ("remote", "direct", "off"), False),
        ("owner", ["remote", "direct", "on"], ("remote", "direct", "on"), True),
        ("owner", ["remote", "direct", "off"], ("remote", "direct", "off"), True),
        ("member", ["remote", "direct", "install"], ("remote", "direct", "install"), False),
        ("owner", ["remote", "direct", "install", "--offline"], ("remote", "direct", "install"), True),
    ],
)
def test_permissions_026_each_namespace_admits_at_its_own_floor(
    monkeypatch, invoke, capsys, role, argv, path, admitted
):
    """PERMISSIONS-026: the floor decides admission, and a refusal never dispatches."""
    dispatched: list[tuple[str, ...]] = []
    monkeypatch.setattr(
        cli,
        "_dispatch_parsed_command",
        lambda parser, args: dispatched.append(path) or sys.exit(0),
    )

    exit_code = invoke(argv, caller=_caller_env(role))

    if admitted:
        assert exit_code == 0
        assert dispatched == [path]
        return
    assert exit_code == 1
    assert dispatched == []
    payload = _refusal(capsys)
    assert payload["code"] == "instance_access_forbidden"
    assert payload["details"]["command"] == " ".join(("vibe", *path))
    assert payload["details"]["minimum_role"] == cli._CLI_COMMAND_FLOORS[path]


def test_permissions_026_a_refused_command_leaves_the_record_it_would_have_written(invoke, capsys):
    """PERMISSIONS-026: the refusal happens before the product effect, not after it."""
    from core.vibe_agents import VibeAgentStore

    ensure_sqlite_state()
    store = VibeAgentStore()
    try:
        store.ensure_builtin_default_agent(backend="codex")
        before = store.require("codex").description
    finally:
        store.close()

    assert invoke(["agent", "update", "codex", "--description", "rewritten"], caller=_caller_env("editor")) == 1
    assert _refusal(capsys)["code"] == "instance_access_forbidden"

    store = VibeAgentStore()
    try:
        assert store.require("codex").description == before
    finally:
        store.close()

    assert invoke(["agent", "update", "codex", "--description", "rewritten"], caller=_caller_env("member")) == 0
    store = VibeAgentStore()
    try:
        assert store.require("codex").description == "rewritten"
    finally:
        store.close()


@pytest.mark.parametrize("caller", ["editor", "member", "local"])
def test_permissions_026_an_existing_resource_guard_now_sees_the_invocation_caller(caller):
    """PERMISSIONS-026: namespace admission is not the answer; the resource's own policy still is.

    ``vibe vault edit`` is Editor work as a namespace, exactly as it is over HTTP,
    and the secret's own management policy decides the rest. That policy always
    existed — it simply never saw a CLI caller, because an omitted context
    resolved to Owner. Now it sees the invocation.
    """
    from storage import vault_service as vs
    from storage.db import create_sqlite_engine
    from storage.models import metadata as sqlite_metadata
    from storage.vault_crypto import Sealed
    from vibe.authorization import invocation_authority

    ensure_sqlite_state()
    engine = create_sqlite_engine()
    sqlite_metadata.create_all(engine)
    with engine.begin() as conn:
        vs.create_secret(conn, name="EDIT_KEY", sealed=Sealed(ciphertext="ct", nonce="n", wrap_meta="wm"))

    authority = None if caller == "local" else cli._cli_invocation_authority(_caller_env(caller))
    with invocation_authority(authority):
        with engine.begin() as conn:
            if caller == "editor":
                with pytest.raises(vs.VaultSecretAccessError):
                    vs.update_secret_metadata(conn, "EDIT_KEY", description="rewritten")
            else:
                assert vs.update_secret_metadata(conn, "EDIT_KEY", description="rewritten")

    with engine.connect() as conn:
        stored = vs.get_secret_meta(conn, "EDIT_KEY")
    assert (stored.get("description") == "rewritten") is (caller != "editor")


def test_permissions_026_an_explicit_context_still_outranks_the_invocation():
    """PERMISSIONS-026: validating the env changed who the ambient caller is, not the precedence.

    A stale snapshot leaves an anonymous remote invocation, which cannot manage
    a secret. A context the caller passes explicitly is still the one that
    answers, exactly as it did before the env was validated.
    """
    from storage import vault_service as vs
    from storage.db import create_sqlite_engine
    from storage.models import metadata as sqlite_metadata
    from storage.vault_crypto import Sealed
    from vibe.authorization import instance_owner_context, invocation_authority

    ensure_sqlite_state()
    engine = create_sqlite_engine()
    sqlite_metadata.create_all(engine)
    with engine.begin() as conn:
        vs.create_secret(conn, name="EXPLICIT_KEY", sealed=Sealed(ciphertext="ct", nonce="n", wrap_meta="wm"))

    stale = cli._cli_invocation_authority(_caller_env("owner", instance_id="inst-somewhere-else"))
    assert stale.instance_role is None

    with invocation_authority(stale):
        with engine.begin() as conn:
            with pytest.raises(vs.VaultSecretAccessError):
                vs.update_secret_metadata(conn, "EXPLICIT_KEY", description="ambient")
        with engine.begin() as conn:
            assert vs.update_secret_metadata(
                conn,
                "EXPLICIT_KEY",
                description="explicit",
                user_context=instance_owner_context(),
            )

    with engine.connect() as conn:
        assert vs.get_secret_meta(conn, "EXPLICIT_KEY").get("description") == "explicit"


def test_permissions_026_authority_lasts_exactly_one_invocation(monkeypatch, invoke):
    """PERMISSIONS-026: the authority is entered and reset around each dispatch, including on exit."""
    seen: list[object] = []
    monkeypatch.setattr(
        cli,
        "_dispatch_parsed_command",
        lambda parser, args: seen.append(current_invocation_authority()) or sys.exit(0),
    )

    assert current_invocation_authority() is None
    assert invoke(["agent", "list"], caller=_caller_env("editor")) == 0
    assert seen[-1].instance_role == "editor"
    # ``sys.exit`` unwinds through the context manager, so nothing survives it.
    assert current_invocation_authority() is None
    assert default_authorization_context().instance_role == "owner"

    # A later local invocation in the same process is local, not the previous caller.
    assert invoke(["agent", "list"], caller=None) == 0
    assert seen[-1] is None
    assert current_invocation_authority() is None


def test_permissions_026_a_below_floor_command_is_refused_while_a_remote_owner_is_not(monkeypatch, invoke):
    """PERMISSIONS-026: a remote caller is refused by role, not by being remote."""
    dispatched: list[str] = []
    monkeypatch.setattr(
        cli,
        "_dispatch_parsed_command",
        lambda parser, args: dispatched.append(args.command) or sys.exit(0),
    )

    assert invoke(["restart"], caller=_caller_env("editor")) == 1
    assert dispatched == []
    assert invoke(["restart"], caller=_caller_env("member")) == 0
    assert dispatched == ["restart"]


@pytest.mark.parametrize(
    ("command", "tail", "handler"),
    [
        ("__restart-supervisor", [], "_dispatch_restart_supervisor"),
        ("__restart-supervisor", ["--help"], "_dispatch_restart_supervisor"),
        ("__activate-upgrade", ["--help"], "_dispatch_deferred_upgrade_activation"),
        ("__activate-install", ["--protocol-version"], "_dispatch_installer_activation"),
        ("__login-start", [], "_dispatch_login_start"),
    ],
)
def test_permissions_026_internal_activation_entry_points_stay_owner_work(
    monkeypatch, invoke, capsys, command, tail, handler,
):
    """PERMISSIONS-026: a static-looking raw tail must not bypass existing admission."""
    activated: list[str] = []
    monkeypatch.setattr(cli, handler, lambda argv: activated.append(command) or 0)

    assert invoke([command, *tail], caller=_caller_env("member")) == 1
    assert activated == []
    assert f"{command}: Instance role 'owner' is required" in capsys.readouterr().err

    assert invoke([command, *tail], caller=None) == 0
    assert activated == [command]


@pytest.mark.parametrize(
    ("role", "argv", "floor"),
    [
        ("viewer", ["mcp", "--help"], "editor"),
        ("viewer", ["mcp", "--unknown-option"], "editor"),
        ("editor", ["mcp", "server", "--remove", "extra"], "owner"),
    ],
)
def test_permissions_026_raw_mcp_admission_precedes_help_and_usage(invoke, capsys, role, argv, floor):
    """PERMISSIONS-026: parse-first public entry must not change raw MCP's refusal precedence.

    Ordinary parser and role-floor tests cannot reach this separate raw dispatcher.
    These tails have no external effect; real admission must refuse before help or
    the tool's usage failure can replace its authorization failure.
    """
    assert invoke(argv, caller=_caller_env(role)) == 1
    output = capsys.readouterr()
    assert output.out == ""
    assert output.err == f"error: Instance role '{floor}' is required\n"


def test_permissions_026_guided_remote_setup_refuses_before_a_pairing_key_is_solicited(
    monkeypatch, invoke, capsys
):
    """PERMISSIONS-026: ``vibe remote`` reads status at the management floor but pairs only as Owner."""
    from vibe import remote_access

    solicited: list[str] = []
    paired: list[str] = []
    monkeypatch.setattr(remote_access, "status", lambda: {"ok": True, "paired": False})
    monkeypatch.setattr(remote_access, "pair", lambda *a, **k: paired.append("pair") or {"ok": True})
    monkeypatch.setattr(cli, "_wait_for_pairing_key_ready", lambda: solicited.append("key") or False)

    assert invoke(["remote"], caller=_caller_env("member")) == 1
    payload = _refusal(capsys)
    assert payload["code"] == "instance_access_forbidden"
    assert payload["details"]["command"] == "vibe remote pair"
    # Nothing was solicited and nothing was spent: the refusal is in front of both.
    assert solicited == []
    assert paired == []

    # The status branch a Member is admitted for still answers.
    monkeypatch.setattr(remote_access, "status", lambda: {"ok": True, "paired": True, "device_name": "avibe"})
    assert invoke(["remote"], caller=_caller_env("member")) == 0
    assert paired == []


@pytest.fixture
def caller_environment(monkeypatch):
    """Put a real caller env on this process, the way an Agent subprocess has it."""

    def apply(role: str) -> dict[str, str]:
        env = _caller_env(role)
        for name in CALLER_CONTEXT_ENV_NAMES:
            monkeypatch.delenv(name, raising=False)
        for name, value in env.items():
            monkeypatch.setenv(name, value)
        return env

    return apply


def test_permissions_026_an_admitted_restart_hands_the_supervisor_no_caller(
    monkeypatch, invoke, tmp_path, caller_environment
):
    """PERMISSIONS-026: the caller's authority ends at the process Avibe owns.

    A Member may restart, and the restart is admitted on that. What a Member may
    not do is enter ``__restart-supervisor``, which is Owner work — so the
    detached job cannot be handed the Member's provenance, or it would fail its
    own entry and leave the restart stuck at ``scheduled``. The job is created
    after the parent operation has already been admitted, so dropping the caller
    there costs the parent nothing.
    """
    from vibe import restart_supervisor

    caller = caller_environment("member")
    assert cli._cli_invocation_authority().instance_role == "member"

    monkeypatch.setattr(restart_supervisor, "get_restart_environment", lambda vibe_path=None: None)
    monkeypatch.setattr(restart_supervisor, "get_safe_cwd", lambda: str(tmp_path))
    monkeypatch.setattr(restart_supervisor, "_prune_restart_logs", lambda: None)
    spawned: dict = {}

    def fake_popen(command, **kwargs):
        spawned["command"] = command
        spawned["env"] = kwargs["env"]

        class Proc:
            pid = 45678

        return Proc()

    monkeypatch.setattr(restart_supervisor.subprocess, "Popen", fake_popen)

    result = restart_supervisor.schedule_restart(delay_seconds=0, vibe_path="/bin/vibe", trigger="agent")

    assert result["state"] == "scheduled"
    assert "__restart-supervisor" in spawned["command"]
    # ``None`` would have inherited this process silently, caller and all.
    assert spawned["env"] is not None
    assert set(spawned["env"]) & CALLER_CONTEXT_ENV_NAMES == set()
    assert spawned["env"]["PATH"] == os.environ["PATH"]
    # The parent kept its own authority; only the child's environment lost it.
    assert cli._cli_invocation_authority().instance_role == "member"
    assert os.environ[AVIBE_CALLER_RESOURCE_CONTEXT_ENV] == caller[AVIBE_CALLER_RESOURCE_CONTEXT_ENV]

    # The real child entry point, over the environment it was actually given.
    activated: list[str] = []
    monkeypatch.setattr(cli, "_dispatch_restart_supervisor", lambda argv: activated.append("ran") or 0)
    assert invoke(["__restart-supervisor"], caller=spawned["env"]) == 0
    assert activated == ["ran"]

    # And with the caller still attached it is refused, so the strip is what
    # admits the child rather than a floor that stopped guarding the door.
    assert invoke(["__restart-supervisor"], caller=caller) == 1
    assert activated == ["ran"]


def test_permissions_026_a_deferred_activation_runs_as_the_installation(
    monkeypatch, tmp_path, caller_environment
):
    """PERMISSIONS-026: the deferred activation spawn is the same boundary as the restart.

    It is the Windows path: activation happens after this process releases the
    launcher, so it is Avibe's own work by construction. The interpreter
    isolation this spawn already needs is unchanged — only the caller hop ends.
    """
    from vibe import install_generations, upgrade

    caller_environment("member")
    monkeypatch.setenv("PYTHONPATH", str(tmp_path / "checkout"))
    root = tmp_path / "install-generations"
    monkeypatch.setattr(upgrade, "atomic_uv_install_root", lambda: root)
    generation = root / "generation"
    candidate = generation / "bin" / "python"
    candidate.parent.mkdir(parents=True, exist_ok=True)
    candidate.touch()
    monkeypatch.setattr(upgrade, "_candidate_python", lambda launcher: candidate)
    spawned: dict = {}

    def fake_popen(command, **kwargs):
        spawned["command"] = command
        spawned["env"] = kwargs["env"]

        class Proc:
            pid = 99001

            def terminate(self):
                pytest.fail("a valid installation handoff must not terminate its helper")

        return Proc()

    monkeypatch.setattr(upgrade.subprocess, "Popen", fake_popen)

    upgrade.defer_upgrade_activation(
        SimpleNamespace(
            launcher=tmp_path / "stable" / "vibe",
            candidate_launcher=generation / "bin" / "vibe",
            source_generation=None,
        ),
        parent_pid=os.getpid(),
    )

    assert "__activate-upgrade" in spawned["command"]
    assert (generation / install_generations.INSTALLER_PID).read_text() == "99001"
    assert set(spawned["env"]) & CALLER_CONTEXT_ENV_NAMES == set()
    # The isolation this spawn already had is still what it was.
    assert "PYTHONPATH" not in spawned["env"]
    assert "PYTHONHOME" not in spawned["env"]
    assert spawned["env"]["PATH"] == os.environ["PATH"]


def test_permissions_026_a_runtime_owned_process_starts_without_the_caller(
    monkeypatch, tmp_path, caller_environment
):
    """PERMISSIONS-026: the service and UI processes Avibe starts are its own.

    A real child reports the environment it actually received, so this covers
    the ``env=None`` case too: the spawn materializes the environment instead of
    letting the child inherit this process — caller included.
    """
    from vibe import runtime

    monkeypatch.setattr(runtime.paths, "get_runtime_dir", lambda: tmp_path)
    caller_environment("editor")
    assert os.environ[AVIBE_CALLER_RESOURCE_CONTEXT_ENV]

    probe = "import json, os; print(json.dumps(sorted(k for k in os.environ if k.startswith('AVIBE_'))))"
    process = runtime.spawn_service_background_process(
        [sys.executable, "-c", probe],
        "service_stdout.log",
        "service_stderr.log",
    )
    assert process.wait(timeout=30) == 0

    stdout_path = tmp_path / "service_stdout.log"
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline and not stdout_path.exists():
        time.sleep(0.05)
    inherited = set(json.loads(stdout_path.read_text(encoding="utf-8").strip()))

    assert inherited & CALLER_CONTEXT_ENV_NAMES == set()
    # Only the caller set was removed: the rest of the environment is intact.
    assert "AVIBE_HOME" in inherited
