"""A 管理者 does what the Owner does. What is the Owner's alone stands in ``vibe.authorization.OWNER_ONLY``, and only there.

An address or a command that nobody classified asks for the Owner, so that nothing opens by mistake. Then this is red:
either somebody who manages the instance may do it, or it is a new matter for that list, which is the owner's word.
"""
import re

import pytest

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
    assert {"POST /api/vault/sources/challenge", "POST /api/vault/sources/connect",
            "DELETE /api/vault/sources/example"} <= asked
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
    # Organization Members are excluded from mail SSE events and first_letters.
    assert not can_receive_workbench_event(org_member, MAILBOXES_UPDATED_EVENT)
    assert not can_receive_workbench_event(org_member, MAIL_FRIENDS_UPDATED_EVENT)
    assert web_push_notifications.first_letters(None, org_member) == 0
    for bad in bad_contexts[1:]:
        assert web_push_notifications.first_letters(None, bad) == 0


def test_step2_indirect_reads_org_and_agent_headers_refused(tmp_path, monkeypatch):
    """P1 & P2 regression: Agent/delegated headers and Organization config never leak
    letters flag, first_letters, or mail SSE admission."""
    from config.v2_settings import SettingsStore
    from core import mail_key_notices, mail_names, web_push_notifications
    from storage.db import dispose_cached_sqlite_engines, get_cached_sqlite_engine
    from storage.importer import ensure_sqlite_state
    from tests.test_bot_instance_access import BASE, call as signed_call, remote_peer, signed_client
    from tests.test_member_management_parity import _save_config

    monkeypatch.setattr(ui_server, "_ensure_remote_access_monitoring", lambda *args: None)
    monkeypatch.setattr(mail_names, "letters_released", lambda conn: True)
    fake_first = [{"id": "fl1", "letter": "L1", "address": "stranger@other", "partner": "main", "name": "Main", "at": "2026-12-31T00:00:00Z", "rang_at": "2026-12-31T00:00:00Z", "text": "secret preview"}]
    monkeypatch.setattr(mail_key_notices, "rows", lambda conn: list(fake_first))

    # 1. Organization instance: neither Owner nor Member gets letters flag or first_letters; local Owner gets 0.
    org_home = tmp_path / "org"
    org_home.mkdir()
    monkeypatch.setenv("AVIBE_HOME", str(org_home))
    dispose_cached_sqlite_engines()
    org_cfg = _save_config(org_home, paired=True, instance_kind="organization")
    ensure_sqlite_state()
    SettingsStore.reset_instance()
    for role in ("owner", "member"):
        client = signed_client(org_cfg, role)
        assert not signed_call(client, "GET", "/api/session").get_json().get("letters")
        assert "first_letters" not in signed_call(client, "GET", "/api/inbox?counts_only=1").get_json()
    with get_cached_sqlite_engine().connect() as conn:
        assert web_push_notifications.first_letters(conn, None) == 0

    # 2. Personal instance: human Member sees letters + first_letters; Agent headers and Viewer do NOT.
    personal_home = tmp_path / "personal"
    personal_home.mkdir()
    monkeypatch.setenv("AVIBE_HOME", str(personal_home))
    dispose_cached_sqlite_engines()
    personal_cfg = _save_config(personal_home, paired=True, instance_kind="personal")
    ensure_sqlite_state()
    SettingsStore.reset_instance()
    member_client = signed_client(personal_cfg, "member")
    viewer_client = signed_client(personal_cfg, "viewer")
    assert signed_call(member_client, "GET", "/api/session").get_json().get("letters") is True
    assert signed_call(member_client, "GET", "/api/inbox?counts_only=1").get_json().get("first_letters") == fake_first
    for hdr in ({"X-Avibe-Session-Id": "ses_main"}, {"X-Avibe-Delegated-Caller": "1"}):
        assert not member_client.get("/api/session", headers=hdr, base_url=BASE, environ_base=remote_peer()).get_json().get("letters")
        assert "first_letters" not in member_client.get("/api/inbox?counts_only=1", headers=hdr, base_url=BASE, environ_base=remote_peer()).get_json()
    assert not signed_call(viewer_client, "GET", "/api/session").get_json().get("letters")
    assert "first_letters" not in signed_call(viewer_client, "GET", "/api/inbox?counts_only=1").get_json()
    dispose_cached_sqlite_engines()


@pytest.mark.asyncio
async def test_step2_sessionless_mail_log_and_purge_fail_closed_without_deleting(tmp_path, monkeypatch):
    """P1 regression: sessionless mail.log and mail.purge enforce manager + personal + binding checks
    and never delete letters for refused callers or Agent sessions."""
    from datetime import timedelta
    from types import SimpleNamespace
    from config.v2_config import V2Config
    from core import mail
    from core.control_requests import ControlRequest
    from core.handlers import cli_requests
    from storage.db import get_cached_sqlite_engine
    from storage.models import mail_letters, metadata
    from tests.test_mail import NOW
    from vibe import cli
    import time

    engine = get_cached_sqlite_engine(tmp_path / "mail-purge-guard.db")
    metadata.create_all(engine)
    old_date = (NOW - timedelta(days=10)).isoformat()
    with engine.begin() as conn:
        conn.execute(mail_letters.insert().values(
            id="01JOLD0001", message_id="01JOLD0001", thread_id="01JOLD0001",
            from_addr="alice@local", to_addr="bob@local",
            from_bot="alice", to_bot="bob", subject="", hops=0, size_bytes=7,
            content_type="text/plain", headers_json="{}", verified="", route="local",
            date=old_date, body="keep me", created_at=old_date,
        ))
    monkeypatch.setattr(mail, "_now", lambda: NOW)
    cfg = SimpleNamespace(remote_access=SimpleNamespace(vibe_cloud=SimpleNamespace(
        instance_id="inst-personal", instance_kind="personal",
    )))
    monkeypatch.setattr(V2Config, "load", classmethod(lambda cls, **kw: cfg))
    stores = SimpleNamespace(
        session_engine=engine, bind_loop=lambda loop: None,
        mail_exchange=None, acquire_mail_send_executor=lambda: None,
    )
    controller = SimpleNamespace(cli_control_stores=stores)

    def req(op, args, sid=""):
        env = {"AVIBE_SESSION_ID": sid} if sid else {}
        return ControlRequest(op, args, env, "/", time.time() + 60).to_payload()

    purge_args = {"older_than": 1, "yes": True}
    log_args = {"bot": None, "limit": 20, "full": False}
    refused_actors = (
        AuthorizationContext(is_remote=True, instance_role="viewer", subject="v1", instance_id="inst-personal", instance_kind="personal", instance_access_source="email"),
        AuthorizationContext(is_remote=True, instance_role="member", subject=None, instance_id="inst-personal", instance_kind="personal", instance_access_source="email"),
        AuthorizationContext(is_remote=True, instance_role="member", subject="p1", instance_id="inst-personal", instance_kind="personal", instance_access_source="public_instance"),
        AuthorizationContext(is_remote=True, instance_role="owner", subject="s1", instance_id="inst-personal", instance_kind="personal", instance_access_source="organization_group"),
        AuthorizationContext(is_remote=True, instance_role="member", subject="o1", instance_id="inst-personal", instance_kind="organization", instance_access_source="organization_group"),
        AuthorizationContext(is_remote=True, instance_role="member", subject="w1", instance_id="wrong-inst", instance_kind="personal", instance_access_source="email"),
    )
    for actor in refused_actors:
        monkeypatch.setattr(cli, "_cli_invocation_authority", lambda env, a=actor: a)
        for op, args in (("mail.log", log_args), ("mail.purge", purge_args)):
            res = await cli_requests.handle_control_request(controller, req(op, args))
            assert res["payload"].get("ok") is not True, (actor, op, res)
    # Agent session with valid Personal Member authority is still refused.
    personal_member = AuthorizationContext(
        is_remote=True, instance_role="member", subject="m1",
        instance_id="inst-personal", instance_kind="personal", instance_access_source="email",
    )
    monkeypatch.setattr(cli, "_cli_invocation_authority", lambda env: personal_member)
    agent_purge = await cli_requests.handle_control_request(controller, req("mail.purge", purge_args, sid="ses_main"))
    assert agent_purge["payload"].get("ok") is not True
    # Assert zero rows deleted by any refused caller or Agent session.
    with engine.connect() as conn:
        assert conn.exec_driver_sql("SELECT count(*) FROM mail_letters").scalar() == 1
    # Sessionless Personal Member CAN read log and purge.
    ok_log = await cli_requests.handle_control_request(controller, req("mail.log", log_args))
    assert ok_log["payload"].get("ok") is True and len(ok_log["payload"]["letters"]) == 1
    # Unreadable/corrupt config (not FileNotFoundError) fails closed without deleting, even locally.
    monkeypatch.setattr(V2Config, "load", classmethod(lambda cls, **kw: (_ for _ in ()).throw(OSError("corrupt"))))
    for actor in (AuthorizationContext(instance_role="owner"), personal_member):
        monkeypatch.setattr(cli, "_cli_invocation_authority", lambda env, a=actor: a)
        corrupt_res = await cli_requests.handle_control_request(controller, req("mail.purge", purge_args))
        assert corrupt_res["payload"].get("ok") is not True
    with engine.connect() as conn:
        assert conn.exec_driver_sql("SELECT count(*) FROM mail_letters").scalar() == 1
    # Organization Avibe: Owner CAN still read/purge pre-org letters; Member is refused (zero deletion).
    org_cfg = SimpleNamespace(remote_access=SimpleNamespace(vibe_cloud=SimpleNamespace(
        instance_id="inst-org", instance_kind="organization",
    )))
    monkeypatch.setattr(V2Config, "load", classmethod(lambda cls, **kw: org_cfg))
    org_member = AuthorizationContext(
        is_remote=True, instance_role="member", subject="om1",
        instance_id="inst-org", instance_kind="organization", instance_access_source="organization_group",
    )
    monkeypatch.setattr(cli, "_cli_invocation_authority", lambda env: org_member)
    assert (await cli_requests.handle_control_request(controller, req("mail.purge", purge_args)))["payload"].get("ok") is not True
    with engine.connect() as conn:
        assert conn.exec_driver_sql("SELECT count(*) FROM mail_letters").scalar() == 1
    org_owner = AuthorizationContext(
        is_remote=True, instance_role="owner", subject="oo1",
        instance_id="inst-org", instance_kind="organization", instance_access_source="owner",
    )
    monkeypatch.setattr(cli, "_cli_invocation_authority", lambda env: org_owner)
    assert (await cli_requests.handle_control_request(controller, req("mail.log", log_args)))["payload"].get("ok") is True
    # Restore Personal config and verify Personal Member purge succeeds.
    monkeypatch.setattr(V2Config, "load", classmethod(lambda cls, **kw: cfg))
    monkeypatch.setattr(cli, "_cli_invocation_authority", lambda env: personal_member)
    ok_purge = await cli_requests.handle_control_request(controller, req("mail.purge", purge_args))
    assert ok_purge["payload"].get("ok") is True and ok_purge["payload"]["deleted"] == 1
    with engine.connect() as conn:
        assert conn.exec_driver_sql("SELECT count(*) FROM mail_letters").scalar() == 0


def test_step2_unreadable_config_fails_closed_without_500(tmp_path, monkeypatch):
    """Mailbox lead #1 & GPT P2 regression: an unforeseen config error never 500s ordinary pages
    or /api/*, fails closed on mail flags/first_letters, and can_read_letters(None) is False."""
    from config.v2_config import V2Config
    from config.v2_settings import SettingsStore
    from core import mail_key_notices, mail_names, web_push_notifications
    from storage.db import dispose_cached_sqlite_engines, get_cached_sqlite_engine
    from storage.importer import ensure_sqlite_state
    from tests.test_member_management_parity import _save_config
    from vibe import mailboxes

    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    dispose_cached_sqlite_engines()
    _save_config(tmp_path, paired=True, instance_kind="personal")
    ensure_sqlite_state()
    SettingsStore.reset_instance()
    monkeypatch.setattr(ui_server, "_ensure_remote_access_monitoring", lambda *args: None)
    monkeypatch.setattr(mail_names, "letters_released", lambda conn: True)
    fake_first = [{"id": "fl1", "letter": "L1", "address": "a@b", "partner": "main", "name": "Main", "at": "2026-12-31T00:00:00Z", "rang_at": "2026-12-31T00:00:00Z", "text": "secret"}]
    monkeypatch.setattr(mail_key_notices, "rows", lambda conn: list(fake_first))

    # Contextless quote read NEVER admits letters even on Personal.
    assert mailboxes.can_read_letters(None) is False

    # Unforeseen settings error fails closed with 200 (never 500) and zero mail exposure.
    monkeypatch.setattr(V2Config, "read_network", classmethod(lambda cls, **kw: (_ for _ in ()).throw(RuntimeError("unexpected settings failure"))))
    client = ui_server.app.test_client()
    assert client.get("/health").status_code == 200
    sess = client.get("/api/session")
    assert sess.status_code == 200 and not sess.get_json().get("letters")
    inbox = client.get("/api/inbox?counts_only=1")
    assert inbox.status_code == 200 and "first_letters" not in inbox.get_json()
    with get_cached_sqlite_engine().connect() as conn:
        assert web_push_notifications.first_letters(conn, None) == 0
    dispose_cached_sqlite_engines()


def test_step2_sse_stream_carries_human_admission_after_dispatch(tmp_path, monkeypatch):
    """GPT P1 regression: real /api/events stream iteration delivers mail events + quote.letter +
    first_letters badge to human Personal Members, and drops/redacts all three for Agent headers
    and Organization Members even after request _g_var resets."""
    import json
    from config.v2_settings import SettingsStore
    from core import mail_key_notices, mail_list, mail_names
    from core.inbox_events import MAILBOXES_UPDATED_EVENT, MAIL_FRIENDS_UPDATED_EVENT
    from storage.db import dispose_cached_sqlite_engines, get_cached_sqlite_engine
    from storage.importer import ensure_sqlite_state
    from storage.models import agent_sessions, messages
    from tests.test_bot_instance_access import BASE, remote_session_cookie
    from tests.test_member_management_parity import _save_config
    from vibe import remote_access
    from vibe.sse_broker import broker
    from vibe.ui_compat import TEST_REMOTE_ADDR_HEADER

    monkeypatch.setattr(ui_server, "_ensure_remote_access_monitoring", lambda *args: None)
    monkeypatch.setattr(mail_names, "letters_released", lambda conn: True)
    fake_first = [{"id": "fl1", "letter": "L1", "address": "stranger@other", "partner": "main", "name": "Main", "at": "2026-12-31T00:00:00Z", "rang_at": "2026-12-31T00:00:00Z", "text": "secret preview"}]
    monkeypatch.setattr(mail_key_notices, "rows", lambda conn: list(fake_first))
    secret_title = "TOP-SECRET-LETTER-TITLE"
    monkeypatch.setattr(
        mail_list,
        "quoted",
        lambda conn, refs, reader=None: {"L1": {"id": "L1", "title": secret_title, "sender": "alice@other", "preview": "secret words"}},
    )

    personal_home = tmp_path / "personal-sse"
    personal_home.mkdir()
    monkeypatch.setenv("AVIBE_HOME", str(personal_home))
    dispose_cached_sqlite_engines()
    cfg = _save_config(personal_home, paired=True, instance_kind="personal")
    ensure_sqlite_state()
    SettingsStore.reset_instance()

    engine = get_cached_sqlite_engine()
    with engine.begin() as conn:
        conn.execute(agent_sessions.insert().values(
            id="ses_chat1", agent_backend="vibey", agent_variant="default",
            session_anchor="ses_chat1", native_session_id="ses_chat1",
            title="Chat", status="active", metadata_json="{}",
            created_at="2026-12-31T00:00:00Z", updated_at="2026-12-31T00:00:00Z",
            last_active_at="2026-12-31T00:00:00Z",
        ))
        conn.execute(messages.insert().values(
            id="m1", session_id="ses_chat1", platform="avibe", author="user", type="user",
            content_text="see letter",
            content_json=json.dumps({
                "_chat_quote": {
                    "message_id": "letter:L1", "author": "letter",
                    "at": "2026-12-31T00:00:00Z", "version": None, "span": None, "form": 2,
                    "letter": {"id": "L1"},
                }
            }),
            metadata_json="{}",
            created_at="2026-12-31T00:00:00Z", updated_at="2026-12-31T00:00:00Z",
        ))

    def _ws_headers(role: str, extra: dict[str, str] | None = None):
        cookie_val = remote_session_cookie(
            cfg, f"{role}@example.com", role, role=role,
            access_source="owner" if role == "owner" else "email",
        )
        hdrs = {
            "Origin": BASE,
            "Cookie": f"{remote_access.SESSION_COOKIE_NAME}={cookie_val}",
            TEST_REMOTE_ADDR_HEADER: "203.0.113.10",
        }
        if extra:
            hdrs.update(extra)
        return hdrs

    ws_url = BASE.replace("https://", "wss://") + "/api/events"
    msg_payload = {
        "id": "m1", "session_id": "ses_chat1", "type": "user",
        "text": "see letter", "quote": {"kind": "letter", "message_id": "L1", "at": "2026-12-31T00:00:00Z", "letter": {"id": "L1"}},
    }

    # 1. Human Personal Member receives mail refetch events, full quote.letter, and first_letters badge.
    with ui_server.app.test_client().websocket_connect(ws_url, headers=_ws_headers("member")) as sock:
        for _ in range(3):
            sock.receive_text()
        broker.publish(MAILBOXES_UPDATED_EVENT, {})
        broker.publish(MAIL_FRIENDS_UPDATED_EVENT, {})
        broker.publish("message.new", msg_payload)
        broker.publish("inbox.unread.changed", {})
        frames = [sock.receive_text() for _ in range(4)]
    assert any(f"event: {MAILBOXES_UPDATED_EVENT}" in f for f in frames)
    assert any(f"event: {MAIL_FRIENDS_UPDATED_EVENT}" in f for f in frames)
    msg_frame = next(f for f in frames if "event: message.new" in f)
    assert secret_title in msg_frame
    unread_frame = next(f for f in frames if "event: inbox.unread.changed" in f)
    unread_data = json.loads(unread_frame.split("data: ", 1)[1])["data"]
    assert unread_data["badge_total"] >= 1

    # 2. Signed Personal Member carrying X-Avibe-Session-Id or X-Avibe-Delegated-Caller:
    #    drops mail.* refetch events, redacts quote.letter, and excludes first_letters from badge_total.
    for extra in ({"X-Avibe-Session-Id": "ses_main"}, {"X-Avibe-Delegated-Caller": "1"}):
        with ui_server.app.test_client().websocket_connect(ws_url, headers=_ws_headers("member", extra)) as sock:
            for _ in range(3):
                sock.receive_text()
            broker.publish(MAILBOXES_UPDATED_EVENT, {})
            broker.publish(MAIL_FRIENDS_UPDATED_EVENT, {})
            broker.publish("message.new", msg_payload)
            broker.publish("inbox.unread.changed", {})
            got = [sock.receive_text(), sock.receive_text()]
        assert all(MAILBOXES_UPDATED_EVENT not in f and MAIL_FRIENDS_UPDATED_EVENT not in f for f in got)
        msg_frame = next(f for f in got if "event: message.new" in f)
        msg_data = json.loads(msg_frame.split("data: ", 1)[1])["data"]
        assert msg_data["quote"]["kind"] == "letter" and msg_data["quote"]["state"] == "ok"
        assert "letter" not in msg_data["quote"] and secret_title not in msg_frame
        unread_frame = next(f for f in got if "event: inbox.unread.changed" in f)
        assert json.loads(unread_frame.split("data: ", 1)[1])["data"]["badge_total"] == 0
    dispose_cached_sqlite_engines()


def test_step2_first_letter_badge_reconciliation_fans_out_between_personal_managers(monkeypatch):
    """P2 regression: clearing a shared first letter reconciles native badges across Personal Owner and Members."""
    from types import SimpleNamespace
    from core import web_push, web_push_notifications
    from storage import web_push_service
    from vibe.network_position import BindingState

    cfg = SimpleNamespace(remote_access=SimpleNamespace(vibe_cloud=SimpleNamespace(
        instance_id="inst-p", instance_kind="personal", enabled=True, has_credential=lambda name: True,
    )))
    monkeypatch.setattr(web_push_notifications, "_load_notification_config", lambda: (cfg, None))
    monkeypatch.setattr(web_push_notifications, "_paired_instance_id", lambda c: "inst-p")
    monkeypatch.setattr("vibe.network_position.binding_state", lambda c: BindingState.BOUND)

    owner_ctx = AuthorizationContext(is_remote=True, instance_role="owner", subject="owner-1", instance_id="inst-p", instance_kind="personal", instance_access_source="owner")
    member_ctx = AuthorizationContext(is_remote=True, instance_role="member", subject="member-1", instance_id="inst-p", instance_kind="personal", instance_access_source="email")
    subs = [
        {"user_key": "local", "endpoint": "https://apns.test/1"},
        {"user_key": "remote:owner-1", "endpoint": "https://apns.test/2"},
        {"user_key": "remote:member-1", "endpoint": "https://apns.test/3"},
        {"user_key": "remote:viewer-1", "endpoint": "https://apns.test/4"},
    ]
    monkeypatch.setattr(web_push, "is_native_relay_subscription", lambda sub: True)
    monkeypatch.setattr(web_push_service, "list_enabled", lambda conn: subs)

    def fake_verify(conn, config, key):
        if key == "remote:owner-1":
            return owner_ctx
        if key == "remote:member-1":
            return member_ctx
        raise web_push_notifications._WorkspaceSkip("not_manager")

    monkeypatch.setattr(web_push_notifications, "_stored_remote_personal_manager", fake_verify)
    # Member clearing first letter reconciles Owner (remote + local), skipping Viewer.
    targets_from_member = web_push_notifications._other_personal_manager_badges("remote:member-1")
    assert set(targets_from_member) == {"local", "remote:owner-1"}
    # Owner clearing first letter reconciles Member (and local), skipping Viewer.
    targets_from_owner = web_push_notifications._other_personal_manager_badges("remote:owner-1")
    assert set(targets_from_owner) == {"local", "remote:member-1"}
    # Organization Avibe fans out to nobody.
    cfg.remote_access.vibe_cloud.instance_kind = "organization"
    assert web_push_notifications._other_personal_manager_badges("remote:owner-1") == {}


def test_step2_own_avibe_decisions_stay_owner_only(tmp_path, monkeypatch):
    """Product Option A (product/52209) + Gate Deputy Round 4 invariant:
    - POST /api/mail/friends/own, unblocking, adding, or approving a proposal for an Owner-repudiated
      own Avibe (mail_own.NO + whole-instance blocked row) stay Owner-only (403, block survives,
      zero active friendship created).
    - GET /api/mail/friends/count excludes own_asks for Managers while counting them for Owner.
    - Opposite direction: Managers CAN add ordinary contacts and add/unblock address-only blocks,
      and the Owner CAN take his 'not mine' back and have it hold."""
    from datetime import datetime, timedelta, timezone
    from config.v2_settings import SettingsStore
    from core import mail_friends as grants, mail_names, mail_own
    from core.mail import MailStore
    from core.mail_pins import Peer
    from storage.db import dispose_cached_sqlite_engines, get_cached_sqlite_engine
    from storage.importer import ensure_sqlite_state
    from tests.test_bot_instance_access import call as signed_call, signed_client
    from tests.test_member_management_parity import _save_config
    from vibe import mail_friends as mail_friends_api
    from vibe.authorization import HttpAuthorizationPolicy, http_authorization_policy
    from vibe.mail_friends import _book

    assert http_authorization_policy("POST", "/api/mail/friends/own") == HttpAuthorizationPolicy("owner")

    home = tmp_path / "own-opt-a"
    home.mkdir()
    monkeypatch.setenv("AVIBE_HOME", str(home))
    dispose_cached_sqlite_engines()
    cfg = _save_config(home, paired=True, instance_kind="personal")
    ensure_sqlite_state()
    SettingsStore.reset_instance()
    monkeypatch.setattr(ui_server, "_ensure_remote_access_monitoring", lambda *args: None)
    monkeypatch.setattr(mail_names, "letters_released", lambda conn: True)
    monkeypatch.setattr(mail_names, "open_generation", lambda conn: "gen-1")

    now = datetime(2026, 12, 31, tzinfo=timezone.utc)
    future = now + timedelta(days=7)
    monkeypatch.setattr("core.mail._now", lambda: now)

    repudiated_peer = Peer("inst-repudiated", "loft", "seal-rep", "sign-rep", "key-rep")
    ordinary_peer = Peer("inst-ordinary", "harbor", "seal-ord", "sign-ord", "key-ord")
    peers_by_label = {"loft": (repudiated_peer, True), "harbor": (ordinary_peer, False)}
    monkeypatch.setattr(
        mail_friends_api,
        "_directory",
        lambda engine, identity, action, target, creds, fence: peers_by_label[target.label],
    )

    engine = get_cached_sqlite_engine()
    with engine.begin() as conn:
        book = _book(conn, MailStore(engine, cfg), cfg)
        grants._put(conn, book.scope, mail_own.ASK, "inst-other", {"label": "attic", "at": now.isoformat()}, now)
        grants._put(conn, book.scope, mail_own.NO, "inst-repudiated", {"label": "loft", "key_id": "key-rep", "wary": True}, now)
        repudiated_block_id = grants._put(
            conn, book.scope, "blocked", "inst-repudiated",
            {"label": "loft", "address": "main", "name": None}, now,
        )
        repudiated_proposal_id = grants._put(
            conn, book.scope, "proposal", "loft",
            {"bot": "main", "address": "main@loft", "reason": "let us write"}, now, due=future,
        )
        addr_only_block_id = grants._put(
            conn, book.scope, "blocked", "bob@inst-ordinary",
            {"label": "harbor", "address": "bob", "name": "Bob"}, now,
        )

    member = signed_client(cfg, "member")
    owner = signed_client(cfg, "owner")

    # 1. GET /api/mail/friends/count excludes own_asks for Manager (1 proposal only), includes both for Owner (2).
    assert signed_call(member, "GET", "/api/mail/friends/count").get_json() == {"waiting": 1}
    assert signed_call(owner, "GET", "/api/mail/friends/count").get_json() == {"waiting": 2}

    # 2. Manager is refused (403) on own, unblock, add, and proposal approval for the repudiated own Avibe.
    assert signed_call(member, "POST", "/api/mail/friends/own", json={"id": repudiated_block_id, "answer": "mine"}).status_code == 403
    assert signed_call(member, "POST", "/api/mail/friends/unblock", json={"id": repudiated_block_id}).status_code == 403
    assert signed_call(member, "POST", "/api/mail/friends/add", json={"address": "main@loft"}).status_code == 403
    assert signed_call(
        member, "POST", "/api/mail/friends/answer",
        json={"id": repudiated_proposal_id, "answer": "agree"},
    ).status_code == 403

    # Assert repudiated block + mail_own.NO survived every Manager attempt and zero active friendship exists.
    with engine.connect() as conn:
        book = _book(conn, MailStore(engine, cfg), cfg)
        assert grants._entry(conn, book.scope, "blocked", "inst-repudiated") is not None
        assert grants._entry(conn, book.scope, mail_own.NO, "inst-repudiated") is not None
        assert grants._friend(conn, book.scope, "inst-repudiated") is None

    # 3. Opposite direction (Manager): CAN unblock an address-only block and add an ordinary contact.
    assert signed_call(member, "POST", "/api/mail/friends/unblock", json={"id": addr_only_block_id}).status_code == 200
    assert signed_call(member, "POST", "/api/mail/friends/add", json={"address": "alice@harbor"}).status_code == 200
    with engine.connect() as conn:
        book = _book(conn, MailStore(engine, cfg), cfg)
        assert grants._entry(conn, book.scope, "blocked", "bob@inst-ordinary") is None
        ord_friend = grants._friend(conn, book.scope, "inst-ordinary")
        assert ord_friend is not None and ord_friend.state == "friend"
        # Also verify Manager can add a contact that has an address-only block (no mail_own.NO whole-instance block).
        grants._put(conn, book.scope, "blocked", "carol@inst-ordinary", {"label": "harbor", "address": "carol", "name": None}, now)
        conn.commit()
    assert signed_call(member, "POST", "/api/mail/friends/add", json={"address": "carol@harbor"}).status_code == 200
    with engine.connect() as conn:
        book = _book(conn, MailStore(engine, cfg), cfg)
        assert grants._entry(conn, book.scope, "blocked", "carol@inst-ordinary") is None

    # 4. Opposite direction (Owner): Owner CAN take his 'not mine' back and it holds.
    assert signed_call(owner, "POST", "/api/mail/friends/own", json={"id": repudiated_block_id, "answer": "mine"}).status_code == 200
    with engine.connect() as conn:
        book = _book(conn, MailStore(engine, cfg), cfg)
        assert grants._entry(conn, book.scope, "blocked", "inst-repudiated") is None
        assert grants._entry(conn, book.scope, mail_own.NO, "inst-repudiated") is None
        ask_row = grants._entry(conn, book.scope, mail_own.ASK, "inst-repudiated")
        assert ask_row is not None
    dispose_cached_sqlite_engines()
