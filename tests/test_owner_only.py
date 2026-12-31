"""A 管理者 does what the Owner does. What is the Owner's alone stands in ``vibe.authorization.OWNER_ONLY``, and only there.

An address or a command that nobody classified asks for the Owner, so that nothing opens by mistake. Then this is red:
either somebody who manages the instance may do it, or it is a new matter for that list, which is the owner's word.
"""
import re

from tests.test_member_management_parity import management_http  # noqa: F401
from vibe import ui_server
from vibe.authorization import (
    _OWNER_ONLY_HTTP,
    OWNER_ONLY,
    AuthorizationContext,
    InstanceAuthorizationError,
    http_authorization_policy,
    invocation_authority,
)
from vibe.cli import _CLI_COMMAND_FLOORS

#: Nothing remains out of master; any new owner-only route or command must stand in ``OWNER_ONLY``.
WAITING: dict[str, tuple[tuple[str, ...], ...]] = {}


def owners_addresses():
    for route in ui_server.app.routes:
        raw = getattr(route, "path", None) or ""
        if raw.startswith("/api/"):
            path = re.sub(r"\{[^}]+\}", "example", raw.replace("{backend}", "assistant-0123456789abcdef"))
            for method in set(getattr(route, "methods", None) or ()) - {"HEAD", "OPTIONS"}:
                if http_authorization_policy(method, path).minimum_role == "owner":
                    yield f"{method} {path}"


def test_an_address_asks_for_the_owner_only_for_what_is_his():
    asked = set(owners_addresses())
    stray = {one for one in asked if not _OWNER_ONLY_HTTP.fullmatch(one)}
    assert not {one for one in stray if not any(re.fullmatch(wait, one) for wait in WAITING)}
    assert not [wait for wait in WAITING if not any(re.fullmatch(wait, one) for one in stray)]
    # Each matter of the list has something behind it, or it is a name and no rule.
    assert not [matter for matter, (requests, _) in OWNER_ONLY.items() if not any(re.fullmatch(requests, one) for one in asked)]


def test_a_command_asks_for_the_owner_only_for_what_is_his():
    asked = {command for command, floor in _CLI_COMMAND_FLOORS.items() if floor == "owner"}
    his = {command for _, commands in OWNER_ONLY.values() for command in commands}
    assert his <= asked and asked - his == {command for commands in WAITING.values() for command in commands}


def test_step3_doors_admit_member_refuse_viewer_and_stranger(management_http):  # noqa: F811
    """Every Step 3 surface admits a Member past the role check, refuses a Viewer (403) and a stranger (401)."""
    member = management_http("member")
    viewer = management_http("viewer")
    stranger = management_http(None, authenticated=False)

    opened = (
        ("GET", "/api/settings/experimental/restore-points", None),
        ("PUT", "/api/settings/experimental/restore-points", {"enabled": True}),
        ("GET", "/api/settings/experimental/context-rewrite", None),
        ("PUT", "/api/settings/experimental/context-rewrite", {"enabled": True}),
        ("GET", "/api/settings/experimental/session-whiteboard", None),
        ("GET", "/api/settings/experimental/source-filter", None),
        ("GET", "/api/settings/experimental/source-filter/sessions", None),
        ("GET", "/api/settings/experimental/source-filter/log", None),
        ("GET", "/api/devices/connection", None),
        ("GET", "/api/sessions/ses_main/restore-points", None),
        ("POST", "/api/sessions/ses_main/context-rewrite/list", {}),
    )
    for method, path, payload in opened:
        assert stranger(method, path, payload=payload).status_code == 401, (method, path)
        assert viewer(method, path, payload=payload).status_code == 403, (method, path)
        res = member(method, path, payload=payload)
        assert res.status_code != 403, (method, path, res.status_code, res.get_json())

    # Bootstrap exposes restore_points and context_rewrite to Member, never to Viewer.
    assert member("GET", "/api/sessions/main").status_code == 200
    assert member("GET", "/api/sessions/ses_main/bootstrap").get_json()["restore_points"] is not None
    assert member("GET", "/api/sessions/ses_main/bootstrap").get_json()["context_rewrite"] is not None
    assert viewer("GET", "/api/sessions/ses_main/bootstrap").get_json().get("restore_points") is None
    assert viewer("GET", "/api/sessions/ses_main/bootstrap").get_json().get("context_rewrite") is None


def test_step3_exceptions_remain_refused_for_member(management_http):  # noqa: F811
    """Voicebox, WeChat QR auto-bind, Agent ACL onboarding and local pairing locks stay Owner-only."""
    member = management_http("member")
    viewer = management_http("viewer")
    owner_only = (
        ("GET", "/api/settings/experimental/voicebox", None),
        ("PUT", "/api/settings/experimental/voicebox/enabled", {"enabled": True}),
        ("POST", "/api/wechat/qr_login/start", {}),
        ("POST", "/api/wechat/qr_login/poll", {"session_key": "k"}),
        ("GET", "/api/agent-onboarding", None),
        ("POST", "/api/agent-onboarding", {}),
        ("POST", "/api/remote-access/direct/suspend", {}),
        ("POST", "/api/remote-access/direct/release", {"token": "0" * 32}),
    )
    for method, path, payload in owner_only:
        assert member(method, path, payload=payload).status_code == 403, (method, path)
        assert viewer(method, path, payload=payload).status_code == 403, (method, path)


def test_step3_ipc_and_cli_doors_admit_member_refuse_viewer(management_http):  # noqa: F811
    from config.v2_config import V2Config
    from core.handlers.request_preview import preview_caller, require_preview_owner
    from vibe import mcp_cli

    assert management_http("member")("GET", "/api/session").status_code == 200
    cloud = V2Config.load().remote_access.vibe_cloud
    member_ctx = AuthorizationContext(
        instance_role="member", subject="sub-m", email="m@example.test",
        instance_id=cloud.instance_id, instance_kind=cloud.instance_kind,
        instance_access_source="organization_group",
        organization_id="org-1", organization_member_id="membership-member", organization_role="member",
        is_remote=True,
    )
    viewer_ctx = AuthorizationContext(
        instance_role="viewer", subject="sub-v", email="v@example.test",
        instance_id=cloud.instance_id, instance_kind=cloud.instance_kind,
        instance_access_source="organization_group",
        organization_id="org-1", organization_member_id="membership-viewer", organization_role="member",
        is_remote=True,
    )

    caller = preview_caller(member_ctx)
    assert require_preview_owner(caller).can_manage_instance
    incomplete_no_sub = {
        "kind": "remote",
        "resource_user_context": {**caller["resource_user_context"], "sub": None},
    }
    incomplete_no_inst = {
        "kind": "remote",
        "resource_user_context": {**caller["resource_user_context"], "vibe_instance_id": None},
    }
    for check in (
        lambda: preview_caller(viewer_ctx),
        lambda: require_preview_owner(None),
        lambda: require_preview_owner({}),
        lambda: require_preview_owner(incomplete_no_sub),
        lambda: require_preview_owner(incomplete_no_inst),
    ):
        try:
            check()
        except InstanceAuthorizationError:
            pass
        else:
            raise AssertionError("expected refusal")

    # A legacy PARTIAL pairing (instance_id present, instance_kind not yet backfilled) still admits a matching Owner.
    import storage.resource_access_service as ras

    orig_state = ras._configured_resource_state
    try:
        ras._configured_resource_state = lambda **_: ras.ConfiguredResourceState(
            status=ras.RESOURCE_BINDING_STATE_PARTIAL,
            instance_id="inst-legacy",
            instance_kind=None,
            runtime_ready=True,
        )
        legacy_owner = {
            "kind": "remote",
            "resource_user_context": {
                "sub": "owner-sub",
                "vibe_instance_role": "owner",
                "vibe_instance_id": "inst-legacy",
                "vibe_instance_access_source": "owner",
            },
        }
        assert require_preview_owner(legacy_owner).is_instance_owner
        wrong_legacy = {
            "kind": "remote",
            "resource_user_context": {**legacy_owner["resource_user_context"], "vibe_instance_id": "inst-other"},
        }
        try:
            require_preview_owner(wrong_legacy)
        except InstanceAuthorizationError:
            pass
        else:
            raise AssertionError("Mismatched instance_id on PARTIAL pairing must fail closed")
    finally:
        ras._configured_resource_state = orig_state
    with invocation_authority(viewer_ctx):
        try:
            preview_caller(None)
        except InstanceAuthorizationError:
            pass
        else:
            raise AssertionError("expected ambient viewer refusal")

    with invocation_authority(member_ctx):
        assert mcp_cli._admit("member") is None
    with invocation_authority(viewer_ctx):
        assert mcp_cli._admit("member") == 1


def test_step2_managers_letters_admits_personal_member_and_fails_closed():
    """Step 2 (letters): Personal Member with subject is admitted; Viewer, missing subject,
    public_instance, delegated remote owner, and Organization fail closed."""
    from core import web_push_notifications
    from vibe.authorization import can_receive_workbench_event, require_manager
    from core.inbox_events import MAILBOXES_UPDATED_EVENT, MAIL_FRIENDS_UPDATED_EVENT

    personal_member = AuthorizationContext(
        instance_role="member", subject="sub-m", email="m@example.test",
        instance_id="inst-1", instance_kind="personal",
        instance_access_source="email", is_remote=True,
    )
    personal_owner = AuthorizationContext(
        instance_role="owner", subject="sub-o", email="o@example.test",
        instance_id="inst-1", instance_kind="personal",
        instance_access_source="owner", is_remote=True,
    )
    for ok_ctx in (AuthorizationContext(instance_role="owner"), personal_owner, personal_member):
        require_manager(ok_ctx)
        assert can_receive_workbench_event(ok_ctx, MAILBOXES_UPDATED_EVENT)
        assert can_receive_workbench_event(ok_ctx, MAIL_FRIENDS_UPDATED_EVENT)

    bad_contexts = (
        None,
        AuthorizationContext(instance_role="viewer", subject="sub-v", instance_kind="personal", instance_access_source="email", is_remote=True),
        AuthorizationContext(instance_role="member", subject=None, instance_kind="personal", instance_access_source="email", is_remote=True),
        AuthorizationContext(instance_role="member", subject="", instance_kind="personal", instance_access_source="email", is_remote=True),
        AuthorizationContext(instance_role="member", subject="sub-p", instance_kind="personal", instance_access_source="public_instance", is_remote=True),
        AuthorizationContext(instance_role="owner", subject="sub-s", instance_kind="personal", instance_access_source="organization_group", is_remote=True),
        AuthorizationContext(instance_role="owner", subject="sub-s", instance_kind="personal", instance_access_source="email", is_remote=True),
    )
    for bad in bad_contexts:
        try:
            require_manager(bad)
        except InstanceAuthorizationError:
            pass
        else:
            raise AssertionError(f"expected require_manager refusal for {bad!r}")
        assert not can_receive_workbench_event(bad, MAILBOXES_UPDATED_EVENT)
        assert not can_receive_workbench_event(bad, MAIL_FRIENDS_UPDATED_EVENT)

    org_member = AuthorizationContext(
        instance_role="member", subject="sub-om", instance_id="inst-org",
        instance_kind="organization", instance_access_source="organization_group", is_remote=True,
    )
    # first_letters returns 0 on organization and for refused callers without even touching the DB.
    assert web_push_notifications.first_letters(None, org_member) == 0
    for bad in bad_contexts[1:]:
        assert web_push_notifications.first_letters(None, bad) == 0
