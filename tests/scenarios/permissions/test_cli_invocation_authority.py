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
from core.control_requests import OPERATIONS
from core.handlers import devices
from core.mobile_health_contract import MobileError
from tests.fixtures.control_files import wait_for_file
from tests.test_mobile_health import channel_owner, upload_days, upload_payload  # noqa: F401 (fixture)
from vibe.authorization import invocation_authority
from vibe import cli
from vibe.authorization import (
    INSTANCE_ROLES,
    AuthorizationContext,
    current_invocation_authority,
    default_authorization_context,
    required_instance_role,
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
    subject: str | None = None,
    access_source: str = "email",
) -> dict:
    """The signed snapshot the host records for a remote caller."""

    organization = instance_kind == "organization"
    context = AuthorizationContext(
        instance_role=role,
        subject=subject or f"{role}-subject",
        email=f"{role}@example.com",
        instance_id=instance_id,
        instance_kind=instance_kind,
        instance_access_source=access_source,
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
    subject: str | None = None,
    access_source: str = "email",
) -> dict[str, str]:
    """The subprocess env for a caller, or an empty env for a local invocation."""

    if role is None:
        return {}
    return CallerContext(
        session_id="ses_cli_caller",
        is_remote=True,
        resource_user_context=_snapshot(role, instance_kind=instance_kind, instance_id=instance_id, subject=subject,
                                        access_source=access_source),
    ).to_env()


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


_HEALTH_REFUSAL = {
    "schema_version": 1, "ok": False, "kind": "error", "code": "health_sign_in_required",
    "error": "Sign in to this Avibe again to use Health.",
    "next": "Health was not used. Tell the user to sign in to this Avibe again to use Health.",
}


@pytest.fixture
def enrolled_health(channel_owner):
    from datetime import datetime, timezone
    from tests.test_device_health_service import connect

    phone, ctx, config, source = channel_owner(kind='personal')
    names = ['steps', 'sleep']
    grant = connect(phone, ctx, names)
    day = datetime.now(timezone.utc).date().isoformat()
    upload_days(phone, ctx, grant, upload_payload(seq=2, names=names, day=day))
    return config.remote_access.vibe_cloud.instance_id, day, source


def _as_caller(env, operation, *args, **kwargs):
    with invocation_authority(cli._cli_invocation_authority(env)):
        return operation(devices.invocation(), *args, **kwargs)


@pytest.mark.parametrize("role", ["member", "editor", "viewer"])
def test_permissions_026_personal_health_authority_preserves_read_roles_without_sharing_requests(role, enrolled_health):
    """PERMISSIONS-026: instance Health reads and account-scoped requests have distinct authority."""
    from core.caller_context import background_command_env

    instance, day, _ = enrolled_health
    owner = _caller_env('owner', instance_id=instance, instance_kind='personal', subject='owner', access_source='owner')
    caller = _caller_env(role, instance_id=instance, instance_kind='personal')

    if role == 'viewer':
        for operation, args in [(devices.health_people, ()), (devices.health_status, ()), (devices.health_read, (['steps'],))]:
            with pytest.raises(MobileError, match='health_read_forbidden'):
                _as_caller(caller, operation, *args)
        return
    assert not _as_caller(caller, devices.health_status)['connected']
    who, = _as_caller(caller, devices.health_people)['people']

    def compare(operation, *args, **kwargs):
        expected = _as_caller(owner, operation, *args, **kwargs)
        actual = _as_caller(caller, operation, *args, person=who['id'], **kwargs)
        assert expected['person']['self'] and not actual['person']['self']
        assert actual == {**expected, 'person': {**expected['person'], 'self': False}}
        return actual

    assert compare(devices.health_status)['connected']
    assert compare(devices.health_read, ['steps', 'sleep'], start=day, end=day)['metrics']['sleep']['items'][0]['value']
    compare(devices.health_read, ['steps'], period='last30d')
    for op, args, refusal in [('health.refresh', {'metrics': ['steps']}, 'not_connected'),
                              ('health.connect', {}, 'device_unavailable')]:  # he has no iPhone here
        req = _as_caller(owner, devices.create_request, op, args)['request']
        assert req['operation'] == op and req['state'] == 'waiting_for_device'
        assert _as_caller(owner, devices.show_request, req['id'])['request'] == req
        assert _as_caller(owner, devices.wait_request, req['id'], 0)['request'] == req
        with pytest.raises(MobileError, match=refusal):
            _as_caller(caller, devices.create_request, op, args)
        for fn, tail in [(devices.show_request, ()), (devices.wait_request, (0,)), (devices.cancel_request, ())]:
            with pytest.raises(MobileError, match='request_not_found'):
                _as_caller(caller, fn, req['id'], *tail)
    for env in (owner, caller):
        with pytest.raises(MobileError, match='invalid_window'):
            _as_caller(env, devices.health_read, ['steps'], period='not-a-period', person=who['id'])
    data = compare(devices.health_read, ['steps'], period='today')
    watch = background_command_env(session_id=None, source='watch', metadata={
        'resource_user_context': _snapshot(role, instance_id=instance, instance_kind='personal')})
    expected_role = 'member' if role == 'editor' else role
    assert cli._cli_invocation_authority(watch).instance_role == expected_role
    assert _as_caller(watch, devices.health_read, ['steps'], period='today', person=who['id']) == data
    assert data['metrics']['steps']['items'][0]['value']['count'] == 987654321


@pytest.mark.parametrize("populated", [False, True])
def test_permissions_026_health_commands_refuse_an_unproven_caller_before_health_work(populated, request, monkeypatch):
    """PERMISSIONS-026: Refusal must precede lookup, upload discovery, private I/O and argument validation."""
    from core.caller_context import background_command_env
    from storage import mobile_read_proof, mobile_store, remote_access_authorization_service as binding

    if populated:
        instance, _, source = request.getfixturevalue('enrolled_health')
        with source.mobile_store().transaction(read_only=True) as db:
            request_id, = db.execute("SELECT id FROM channel_requests WHERE operation='health.connect'").fetchone()
        private = source.mobile_store().path
    else:
        instance, private, request_id = _INSTANCE_ID, mobile_store.mobile_store_path(), 'missing'
    kind = 'personal' if populated else 'organization'
    assert private.exists() is populated

    def unexpected(*args, **kwargs):
        pytest.fail('A refused invocation reached private state or owner discovery')

    monkeypatch.setattr(mobile_store.MobileStore, '__init__', unexpected)
    monkeypatch.setattr(devices, 'live_owner', unexpected)
    monkeypatch.setattr(mobile_read_proof, '_slot', unexpected)
    monkeypatch.setattr(devices, '_preflight_read', unexpected)
    missing = {'AVIBE_CALLER_REMOTE': '1'}
    malformed = {**missing, AVIBE_CALLER_RESOURCE_CONTEXT_ENV: '{not json'}
    invalid_kind = _caller_env('viewer', instance_id=instance,
                               instance_kind='organization' if populated else 'personal')
    stale = _caller_env('owner', instance_id='previous')
    roleless = _snapshot('member', instance_id=instance)
    del roleless['vibe_instance_role']
    watch = background_command_env(session_id=None, source='watch', metadata={'resource_user_context': roleless})
    unknown = {**missing, AVIBE_CALLER_RESOURCE_CONTEXT_ENV: json.dumps({**roleless, 'vibe_instance_role': 'admin'})}

    def refused(env, operation, *args, **kw):
        with pytest.raises(MobileError) as error:
            _as_caller(env, operation, *args, **kw)
        assert (error.value.code, error.value.status, error.value.details) == ('health_sign_in_required', 403, None)

    refused(missing, devices.health_status)
    refused(missing, devices.erase_health)
    refused(malformed, devices.health_read, ['steps'], start='bad', end='bad')
    refused(stale, devices.create_request, 'health.refresh', {'metrics': ['steps']})
    refused(stale, devices.show_request, request_id)
    refused(invalid_kind, devices.create_request, 'health.connect', {'unexpected': True})
    refused(invalid_kind, devices.wait_request, request_id, 0)
    refused(watch, devices.health_read, ['steps'], period='not-a-period')
    refused(unknown, devices.health_status)

    def unreadable(**kwargs):
        raise OSError('binding unavailable')

    # Resolve the two callers while the binding is readable. Even an already-restored
    # invocation has to pass the handler's independent binding check before Health I/O.
    contexts = [cli._cli_invocation_authority(_caller_env(role, instance_id=instance, instance_kind=kind))
                for role in ('owner', 'member')]
    monkeypatch.setattr(binding, 'load_instance_binding_state', unreadable)
    for ctx in contexts:
        with invocation_authority(ctx), pytest.raises(MobileError) as denied:
            devices.health_status(devices.invocation())
        assert (denied.value.code, denied.value.status, denied.value.details) == ('health_sign_in_required', 403, None)
    # The shared Health command resolver also contains an unreadable binding before dispatch.
    from core.mobile_health_authority import resolve_health_command_context
    for name, value in _caller_env('member', instance_id=instance, instance_kind=kind).items():
        monkeypatch.setenv(name, value)
    with pytest.raises(MobileError) as denied:
        resolve_health_command_context()
    assert (denied.value.code, denied.value.status, denied.value.details) == ('health_sign_in_required', 403, None)
    assert private.exists() is populated


@pytest.mark.parametrize('role', [None, 'owner', 'member', 'viewer'])
def test_permissions_026_health_revoke_still_erases_offline(enrolled_health, monkeypatch, role):
    """PERMISSIONS-026: The owner, and nobody else, can erase retained data without contacting the issuer."""
    from config.v2_config import V2Config
    from storage.remote_access_authorization_service import reconcile_instance_binding
    from vibe import permissions, remote_access

    instance, _, source = enrolled_health
    store = source.mobile_store()
    with store.transaction(read_only=True) as conn:
        assert conn.execute('SELECT count(*) FROM health_days').fetchone()[0] > 0
    config = V2Config.load()
    config.remote_access.vibe_cloud.instance_kind = 'organization'
    config.save()
    assert reconcile_instance_binding(instance_id=instance, instance_kind='organization')['ready']

    def offline(*args, **kwargs):
        pytest.fail('offline erase contacted the issuer')

    monkeypatch.setattr(devices, 'live_owner', offline)
    monkeypatch.setattr(permissions, '_get_current_permissions', offline)
    monkeypatch.setattr(remote_access, '_device_json_request', offline)
    caller = _caller_env(role, instance_id=instance, access_source='owner' if role == 'owner' else 'email')
    if role in ('member', 'viewer'):
        assert _as_caller(caller, devices.erase_health)['purged'] is True
        with store.transaction(read_only=True) as conn:
            assert conn.execute('SELECT count(*) FROM health_days').fetchone()[0] > 0
        return
    assert _as_caller(caller, devices.erase_health)['purged'] is True
    with store.transaction(read_only=True) as conn:
        assert conn.execute('SELECT count(*) FROM health_days').fetchone()[0] == 0


@pytest.mark.parametrize("populated", [False, True])
def test_permissions_026_health_cli_refuses_an_unproven_caller_before_health_work(
    populated, request, invoke, monkeypatch, capsys,
):
    """PERMISSIONS-026: through `vibe device health`, a caller not proven to belong to this installation gets one fixed answer."""
    from core.caller_context import background_command_env
    from storage import mobile_read_proof, mobile_store
    from storage import remote_access_authorization_service as binding
    from vibe import cli_device_channel as cli_device

    def unexpected(*args, **kwargs):
        pytest.fail("A refused command reached private state or the device service")

    if populated:
        instance, _, source = request.getfixturevalue("enrolled_health")
        private = source.mobile_store().path
    else:
        instance, private = _INSTANCE_ID, mobile_store.mobile_store_path()
    kind = 'personal' if populated else 'organization'
    assert private.exists() is populated
    monkeypatch.setattr(cli_device, "_service", unexpected)
    monkeypatch.setattr(mobile_read_proof, "_slot", unexpected)
    malformed = {**_caller_env("owner"), AVIBE_CALLER_RESOURCE_CONTEXT_ENV: "{not json"}
    roleless = {key: value for key, value in _snapshot("member").items() if key != "vibe_instance_role"}
    unknown_role = {**_snapshot("member"), "vibe_instance_role": "admin"}
    outputs = []
    for command, caller in [
        (["health", "status"], {"AVIBE_CALLER_REMOTE": "1"}),
        (["health", "disconnect", "--erase"], {"AVIBE_CALLER_REMOTE": "1"}),
        (["health", "read", "--from", "2025-01-01", "--to", "2026-01-01"], malformed),
        (["health", "read", "--refresh", "--wait", "0"], _caller_env("member", instance_id="previous")),
        (["health", "connect", "--wait", "not-a-number"], _caller_env(
            "viewer", instance_id=instance, instance_kind='organization' if populated else 'personal',
        )),
        (["health", "read", "--period", "not-a-period"], background_command_env(
            session_id=None, source="watch", metadata={"resource_user_context": roleless},
        )),
        (["health", "status"], {"AVIBE_CALLER_REMOTE": "1", AVIBE_CALLER_RESOURCE_CONTEXT_ENV: json.dumps(unknown_role)}),
    ]:
        assert invoke(["device", *command], caller=caller) == 1
        outputs.append(capsys.readouterr().err)

    def unreadable(**kwargs):
        raise OSError("binding unavailable")

    # A binding that cannot be read is an unverified remote caller, never a local one.
    with monkeypatch.context() as m:
        m.setattr(binding, "load_instance_binding_state", unreadable)
        for command, role in [(["health", "status"], "owner"), (["health", "read"], "member")]:
            assert invoke(["device", *command], caller=_caller_env(role, instance_id=instance, instance_kind=kind)) == 1
            outputs.append(capsys.readouterr().err)
    assert set(outputs) == {outputs[0]} and json.loads(outputs[0]) == _HEALTH_REFUSAL
    assert private.exists() is populated


def test_permissions_026_health_authority_failure_precedes_argparse(invoke, monkeypatch, capsys):
    """PERMISSIONS-026: unreadable remote authority yields the fixed refusal, not parser diagnostics."""
    from storage import remote_access_authorization_service as binding
    from sqlalchemy.exc import OperationalError

    def unavailable(**kwargs):
        raise OperationalError('authority lookup', (), OSError('unavailable'))

    monkeypatch.setattr(binding, 'load_instance_binding_state', unavailable)
    assert invoke(['device', 'health', 'read', '--period', 'nope'], caller=_caller_env('owner')) == 1
    assert json.loads(capsys.readouterr().err) == _HEALTH_REFUSAL
    assert invoke(['device', 'health', 'read', '--period', 'nope'], caller={}) == 2
    assert '--period' in capsys.readouterr().err


def test_permissions_026_health_explicit_context_matches_current_binding_kind():
    """PERMISSIONS-026: a claimed installation kind cannot contradict the current ready binding."""
    from core.mobile_health_authority import require_health_authority
    from core.mobile_health_contract import MobileError

    for role in sorted(INSTANCE_ROLES):
        def account(kind):
            return AuthorizationContext(is_remote=True, subject=role, instance_id=_INSTANCE_ID,
                                        instance_role=role, instance_kind=kind)

        # Same instance id, now bound as an organization. The explicit HTTP caller
        # doesn't pass through the CLI snapshot restorer that also checks this field.
        require_health_authority(account('organization'))
        require_health_authority(account(None))
        with pytest.raises(MobileError) as denied:
            require_health_authority(account('personal'))
        assert (denied.value.code, denied.value.status, denied.value.details) == ('health_sign_in_required', 403, None)


def test_permissions_026_health_admits_only_a_context_with_a_recognized_role(prepare_moved_device):
    """PERMISSIONS-026: A blank or role-less context is not an admitted account, even with an already-open store."""
    from config.v2_config import V2Config
    from core.mobile_health_authority import require_health_authority
    from vibe.authorization import instance_owner_context

    def configure():
        cfg = V2Config.default()
        cfg.save()
        return cfg

    require_health_authority(instance_owner_context())
    store = prepare_moved_device('empty-file', configure=configure).mobile_store()
    _pair_instance()
    for context in (
        AuthorizationContext(),
        AuthorizationContext(instance_role='admin'),
        AuthorizationContext(is_remote=True, subject='member', instance_id=_INSTANCE_ID, instance_kind='organization'),
        AuthorizationContext(is_remote=True, subject='member', instance_id=_INSTANCE_ID, instance_kind='organization',
                             instance_role='admin'),
    ):
        with pytest.raises(MobileError) as denied:
            require_health_authority(context)
        assert (denied.value.code, denied.value.status, denied.value.details) == ('health_sign_in_required', 403, None)
        # The store guards apply the same rule to an already constructed invocation context.
        with invocation_authority(context), pytest.raises(MobileError) as guarded:
            store.status()
        assert guarded.value.code == 'health_sign_in_required'


def test_permissions_026_kindless_organization_owner_without_binding_cannot_erase(invoke, capsys):
    """PERMISSIONS-026: legacy claims of any role cannot authorize erase on an unbound installation."""
    from config.v2_config import V2Config

    V2Config.default().save()
    for role in ('owner', 'member'):
        caller = _caller_env(role)
        snapshot = json.loads(caller[AVIBE_CALLER_RESOURCE_CONTEXT_ENV])
        del snapshot['vibe_instance_kind']
        caller[AVIBE_CALLER_RESOURCE_CONTEXT_ENV] = json.dumps(snapshot)
        assert invoke(['device', 'health', 'disconnect', '--erase'], caller=caller) == 1
        assert json.loads(capsys.readouterr().err) == _HEALTH_REFUSAL


def test_permissions_026_every_cli_command_declares_a_role_floor():
    """PERMISSIONS-026: no command can be added without being classified."""
    default_paths = dict(_parser_paths(cli.build_parser()))
    paths = list(_parser_paths(cli.build_parser(account_browser=True)))
    commands = {path for path, terminal in paths if terminal}
    reachable = {path for path, _ in paths}

    assert {path for path, terminal in default_paths.items() if terminal} <= commands
    optional_paths = reachable - default_paths.keys()
    assert optional_paths and all(path[:2] == ("device", "tab") for path in optional_paths)
    assert not any(path[:2] == ("device", "tab") for path in default_paths)
    assert all(cli._CLI_COMMAND_FLOORS.get(path) == "member" for path in optional_paths & commands)
    surface_commands = {path for path in commands if path[:1] == ("surface",)}
    assert surface_commands == {("surface", action) for action in ("invite", "rotate", "revoke")}
    assert all(cli._CLI_COMMAND_FLOORS[path] == "owner" for path in surface_commands)
    assert commands - set(cli._CLI_COMMAND_FLOORS) == set()
    # And nothing is classified that the parser cannot reach, so a renamed
    # command cannot leave a floor behind that silently guards nothing.
    # These are no commands of their own: `vibe send` asks the service for them (`--edit`, `--withdraw`, `--react`, `--done`),
    # and `vibe who ADDRESS` (`--label`, `--unlabel`).
    asked_by_option = {("room", verb) for verb in ("rewrite", "withdraw", "react", "strike", "line")} | {("who", "label")}
    assert set(cli._CLI_COMMAND_FLOORS) - reachable == asked_by_option <= set(OPERATIONS.values())
    # These namespaces are themselves runnable without selecting a leaf. `device` is one: its own words are the
    # phone-device leaves, and the Owner floor on the bare path is the optional LAN voice device's.
    assert set(cli._CLI_COMMAND_FLOORS) & (reachable - commands) == {(), ("device",), ("remote",), ("topic",), ("who",)}


@pytest.mark.parametrize("role", ["member", "viewer"])
def test_permissions_026_browser_tab_command_keeps_member_floor(role, invoke, monkeypatch, capsys):
    from types import SimpleNamespace

    from config.v2_config import V2Config
    from vibe import browser_channel_setting, cli_device_channel

    config = V2Config.load()
    cloud = config.remote_access.vibe_cloud
    cloud.backend_url = "https://backend.test"
    cloud.session_secret = "browser-fixture-binding"
    config.save()
    monkeypatch.setattr(browser_channel_setting, "release_ready", lambda: True)
    browser_channel_setting.save_choice(True, SimpleNamespace(can_change_owner_machine_settings=True, is_remote=False))
    calls = []

    def run_tab(args, _write):
        calls.append((args.device_verb, args.target))
        return 0

    monkeypatch.setattr(cli_device_channel, "_execute_tab", run_tab)
    status = invoke(["device", "tab", "snapshot", "hold_test"], caller=_caller_env(role))
    if role == "member":
        assert status == 0 and calls == [("snapshot", "hold_test")]
    else:
        assert status == 1 and not calls
        assert _refusal(capsys)["details"]["minimum_role"] == "member"


@pytest.mark.parametrize(
    ("caller", "expected_role", "expected_remote"),
    [
        ("local", None, False),
        ("viewer", "viewer", True),
        ("member", "member", True),
        ("editor", "member", True),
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
    env = _caller_env("member")
    if not bound_session:
        env.pop(AVIBE_SESSION_ID_ENV, None)
    if provenance == "missing":
        env.pop(AVIBE_CALLER_RESOURCE_CONTEXT_ENV)
    elif provenance == "malformed":
        env[AVIBE_CALLER_RESOURCE_CONTEXT_ENV] = "{not json"
    else:
        env[AVIBE_CALLER_RESOURCE_CONTEXT_ENV] = json.dumps(["member"])

    authority = cli._cli_invocation_authority(env)
    assert authority is not None
    assert authority.is_remote is True
    assert authority.instance_role is None
    assert authority.has_role("viewer") is False


def test_permissions_026_a_personal_pairing_admits_a_snapshot_without_organization_claims():
    """PERMISSIONS-026: validation is about the pairing, not about carrying Org claims."""
    _pair_instance(instance_kind="personal")

    for wire_role in ("member", "editor"):
        authority = cli._cli_invocation_authority(_caller_env(wire_role, instance_kind="personal"))
        assert authority.instance_role == "member"
        assert authority.is_remote is True
        assert authority.instance_kind == "personal"
        assert authority.organization_id is None


def test_permissions_026_unbound_background_viewer_cannot_become_local_owner(invoke, monkeypatch, capsys):
    """PERMISSIONS-026: a background command carrying a remote snapshot stays that caller."""
    from core.caller_context import background_command_env

    viewer_env = background_command_env(
        session_id=None,
        source="scheduled_task",
        metadata={"resource_user_context": _snapshot("viewer")},
        run_id="run_background",
    )
    assert AVIBE_SESSION_ID_ENV not in viewer_env
    # A forbidden command is refused by the real entry point before any restart.
    monkeypatch.setattr(cli, "cmd_restart", lambda *_a, **_kw: pytest.fail("must not restart"))
    assert (
        invoke(
            ["restart"],
            caller={key: value for key, value in viewer_env.items() if key in CALLER_CONTEXT_ENV_NAMES},
        )
        == 1
    )
    assert _refusal(capsys)["code"] == "instance_access_forbidden"

    member_env = background_command_env(
        session_id=None,
        source="scheduled_task",
        metadata={"resource_user_context": _snapshot("member")},
        run_id="run_background_member",
    )
    assert AVIBE_SESSION_ID_ENV not in member_env
    assert (
        invoke(
            ["vault", "key", "export"],
            caller={key: value for key, value in member_env.items() if key in CALLER_CONTEXT_ENV_NAMES},
        )
        == 1
    )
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

    caller = _caller_env("member")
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
        argv = ["agent", "run", "--message", "hi"]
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
        ("viewer", ["session", "reset", "--session-id", "ses_main", "--yes"], ("session", "reset"), False),
        ("member", ["who", "--bot", "main"], ("who",), True),
        ("viewer", ["who"], ("who",), False),
        ("viewer", ["who", "--all"], ("who",), False),
        ("member", ["who"], ("who",), True),
        ("viewer", ["who", "--session-id", "probe", "--json"], ("who",), False),
        ("owner", ["who"], ("who",), True),
        ("member", ["who", "set", "working"], ("who", "set"), True),
        ("member", ["who", "set", "--clear"], ("who", "set"), True),
        ("editor", ["who", "set", "working"], ("who", "set"), True),
        ("viewer", ["who", "set", "--clear"], ("who", "set"), False),
        ("viewer", ["models", "list", "--type", "image"], ("models", "list"), False),
        ("member", ["models", "list"], ("models", "list"), True),
        *[
            (role, ["models", name, *flags], ("models", name), admitted)
            for name, flags in (
                ("image", ["--prompt", "a lighthouse"]),
                ("sources", []), ("routes", ["--agent", "probe"]), ("tools", []), ("quota", []),
                ("quota", ["--refresh"]), ("usage", []), ("status", []),
            )
            for role, admitted in (("viewer", False), ("member", True))
        ],
        ("viewer", ["agent", "list"], ("agent", "list"), False),
        ("member", ["agent", "list"], ("agent", "list"), True),
        ("editor", ["agent", "list"], ("agent", "list"), True),
        ("viewer", _CREATE_AGENT, ("agent", "create"), False),
        ("viewer", ["data", "retention"], ("data", "retention"), False),
        ("member", ["data", "retention"], ("data", "retention"), True),
        ("viewer", ["data", "slim"], ("data", "slim"), False),
        ("member", ["data", "slim"], ("data", "slim"), True),
        ("member", _CREATE_AGENT, ("agent", "create"), True),
        ("editor", _CREATE_AGENT, ("agent", "create"), True),
        ("member", ["vault", "key", "export"], ("vault", "key", "export"), False),
        ("editor", ["vault", "key", "export"], ("vault", "key", "export"), False),
        ("owner", ["vault", "key", "export"], ("vault", "key", "export"), True),
        ("viewer", ["remote", "direct", "status"], ("remote", "direct", "status"), False),
        ("member", ["remote", "direct", "status"], ("remote", "direct", "status"), True),
        ("viewer", ["remote", "direct", "on"], ("remote", "direct", "on"), False),
        ("viewer", ["remote", "direct", "off"], ("remote", "direct", "off"), False),
        ("member", ["remote", "direct", "on"], ("remote", "direct", "on"), True),
        ("member", ["remote", "direct", "off"], ("remote", "direct", "off"), True),
        ("owner", ["remote", "direct", "on"], ("remote", "direct", "on"), True),
        ("owner", ["remote", "direct", "off"], ("remote", "direct", "off"), True),
        ("viewer", ["computer", "observe", "session"], ("computer", "observe", "session"), False),
        ("member", ["computer", "observe", "session"], ("computer", "observe", "session"), True),
        ("viewer", ["computer", "cursor", "theme"], ("computer", "cursor", "theme"), False),
        ("member", ["computer", "cursor", "theme"], ("computer", "cursor", "theme"), True),
        ("viewer", ["remote", "direct", "install"], ("remote", "direct", "install"), False),
        ("member", ["remote", "direct", "install"], ("remote", "direct", "install"), True),
        ("owner", ["remote", "direct", "install", "--offline"], ("remote", "direct", "install"), True),
    ],
)
def test_permissions_026_each_namespace_admits_at_its_own_floor(
    monkeypatch, invoke, capsys, role, argv, path, admitted
):
    """PERMISSIONS-026: the floor decides admission, and a refusal never dispatches."""
    dispatched: list[tuple[str, ...]] = []
    # Named mutations reach the service before admission. Observe dispatch there,
    # not the thin client's handoff to the real in-process control handler.
    operation = ".".join(path)
    if operation in cli._SERVICE_COMMANDS:
        monkeypatch.setitem(
            cli._SERVICE_COMMANDS, operation, lambda args, invocation: dispatched.append(path) or {"ok": True},
        )
    else:
        monkeypatch.setattr(cli, "_dispatch_parsed_command", lambda parser, args: dispatched.append(path) or sys.exit(0))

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


@pytest.mark.parametrize(("name", "paths"), [
    ("sources", ["/api/models/sources"]),
    ("routes", ["/api/models/agents/vibey/sources", "/api/models/agents/vibey/chains"]),
    ("tools", ["/api/models/hosted-tools"]),
    ("quota", ["/api/models/quota", "/api/models/quota/refresh", "/api/models/balance", "/api/models/balance/refresh"]),
    ("usage", ["/api/models/usage"]),
    ("status", ["/api/dependencies", "/api/models/runtime/status", "/api/models/events"]),
])
def test_permissions_026_model_hub_reads_match_web_authority(name, paths):
    """PERMISSIONS-026: a Web policy tightening must not leave a less restrictive CLI read."""
    for path in paths:
        method = "POST" if path.endswith("/refresh") else "GET"
        assert cli._CLI_COMMAND_FLOORS["models", name] == required_instance_role(method, path) == "member"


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

    assert invoke(["agent", "update", "codex", "--description", "rewritten"], caller=_caller_env("viewer")) == 1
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


@pytest.mark.parametrize("caller", ["viewer", "member", "local"])
def test_permissions_026_an_existing_resource_guard_now_sees_the_invocation_caller(caller):
    """PERMISSIONS-026: namespace admission is not the answer; the resource's own policy still is.

    The secret's own management policy decides whether metadata edits are
    permitted, and now sees the invocation caller rather than defaulting to
    standalone Owner.
    """
    from storage import vault_service as vs
    from storage.db import create_sqlite_engine
    from storage.vault_crypto import Sealed
    from vibe.authorization import invocation_authority

    ensure_sqlite_state()
    engine = create_sqlite_engine()
    with engine.begin() as conn:
        vs.create_secret(conn, name="EDIT_KEY", sealed=Sealed(ciphertext="ct", nonce="n", wrap_meta="wm"))

    authority = None if caller == "local" else cli._cli_invocation_authority(_caller_env(caller))
    with invocation_authority(authority):
        with engine.begin() as conn:
            if caller == "viewer":
                with pytest.raises(vs.VaultSecretAccessError):
                    vs.update_secret_metadata(conn, "EDIT_KEY", description="rewritten")
            else:
                assert vs.update_secret_metadata(conn, "EDIT_KEY", description="rewritten")

    with engine.connect() as conn:
        stored = vs.get_secret_meta(conn, "EDIT_KEY")
    assert (stored.get("description") == "rewritten") is (caller != "viewer")


def test_permissions_026_an_explicit_context_still_outranks_the_invocation():
    """PERMISSIONS-026: validating the env changed who the ambient caller is, not the precedence.

    A stale snapshot leaves an anonymous remote invocation, which cannot manage
    a secret. A context the caller passes explicitly is still the one that
    answers, exactly as it did before the env was validated.
    """
    from storage import vault_service as vs
    from storage.db import create_sqlite_engine
    from storage.vault_crypto import Sealed
    from vibe.authorization import instance_owner_context, invocation_authority

    ensure_sqlite_state()
    engine = create_sqlite_engine()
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
    assert invoke(["agent", "list"], caller=_caller_env("member")) == 0
    assert seen[-1].instance_role == "member"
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

    assert invoke(["restart"], caller=_caller_env("viewer")) == 1
    assert dispatched == []
    assert invoke(["restart"], caller=_caller_env("member")) == 0
    assert dispatched == ["restart"]
    assert invoke(["restart"], caller=_caller_env("owner")) == 0
    assert dispatched == ["restart", "restart"]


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
        ("viewer", ["mcp", "--help"], "member"),
        ("viewer", ["mcp", "--unknown-option"], "member"),
        ("viewer", ["mcp", "server", "--remove", "extra"], "member"),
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


def test_permissions_026_bare_remote_answers_a_member_but_binds_only_as_owner(
    monkeypatch, invoke, capsys
):
    """PERMISSIONS-026: ``vibe remote`` reads status at the management floor but binds only as Owner."""
    from vibe import personal_claims, remote_access, remote_rebind

    acted: list[str] = []
    state = ["unpaired"]
    monkeypatch.setattr(remote_rebind, "read_state", lambda: (state[0], False, None))
    monkeypatch.setattr(personal_claims, "run_link", lambda **k: acted.append("link") or {})
    monkeypatch.setattr(remote_access, "pair", lambda *a, **k: acted.append("pair") or {"ok": True})

    for state[0] in ("unpaired", "binding_rejected", "pairing_recovery_required"):
        assert invoke(["remote"], caller=_caller_env("member")) == 1
        payload = _refusal(capsys)
        assert payload["code"] == "instance_access_forbidden"
        assert payload["details"]["command"] == "vibe remote login"

    # The status branch a Member is admitted for still answers.
    state[0] = "bound"
    monkeypatch.setattr(remote_access, "status", lambda: {"ok": True, "paired": True, "device_name": "avibe"})
    assert invoke(["remote"], caller=_caller_env("member")) == 0
    assert acted == []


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
    caller_environment("member")
    assert os.environ[AVIBE_CALLER_RESOURCE_CONTEXT_ENV]

    probe = "import json, os; print(json.dumps(sorted(k for k in os.environ if k.startswith('AVIBE_'))))"
    process = runtime.spawn_service_background_process(
        [sys.executable, "-c", probe],
        "service_stdout.log",
        "service_stderr.log",
    )
    assert process.wait(timeout=30) == 0

    # The child has exited, but a separate log sink still owns the write.
    inherited = set(json.loads(wait_for_file(tmp_path / "service_stdout.log", timeout=10)))

    assert inherited & CALLER_CONTEXT_ENV_NAMES == set()
    # Only the caller set was removed: the rest of the environment is intact.
    assert "AVIBE_HOME" in inherited
