from __future__ import annotations

import asyncio
import threading
from unittest.mock import Mock

import httpx
import pytest

from config.v2_config import V2Config
from core import web_push_notifications
from storage import message_deliveries, messages_service, project_access_service, web_push_service
from storage.db import create_sqlite_engine
from storage.importer import ensure_sqlite_state
from storage.models import agent_sessions, messages
from storage.settings_service import upsert_scope
from tests.test_folder_monitor import start as start_monitor, until
from vibe import remote_access
from vibe.authorization import AuthorizationContext, context_from_session_payload

# These tests call the sender synchronously and stub `threading.Thread` wherever
# they schedule it, so no delayed thread outlives them.
pytestmark = pytest.mark.real_web_push_sender


@pytest.fixture(autouse=True)
def _clear_recent_delivery_dispositions():
    web_push_notifications._RECENT_DELIVERY_DISPOSITIONS.clear()
    web_push_notifications._RECENT_BADGE_DISPOSITIONS.clear()
    with web_push_notifications._BADGE_RECONCILIATION_LOCK:
        web_push_notifications._BADGE_RECONCILIATIONS.clear()
    yield
    with web_push_notifications._BADGE_RECONCILIATION_LOCK:
        web_push_notifications._BADGE_RECONCILIATIONS.clear()


def _guard_push_pool(monkeypatch):
    """Fail a synchronous send's second checkout, even in best-effort writes/recounts."""
    from contextlib import contextmanager
    from storage.db import get_cached_sqlite_engine

    pool = get_cached_sqlite_engine().pool
    connect = pool.connect

    def checkout():
        if pool.checkedout():
            pytest.fail("nested push pool checkout")
        return connect()

    lock = web_push_notifications._owner_delivery_lock

    @contextmanager
    def delivery_lock(owner):
        if pool.checkedout():
            pytest.fail("waiting for an owner lock with a push connection")
        with lock(owner):
            yield

    monkeypatch.setattr(pool, "connect", checkout)
    monkeypatch.setattr(web_push_notifications, "_owner_delivery_lock", delivery_lock)
    return pool


def _remote_authorization_record(
    user_key: str,
    *,
    claims_age_seconds: int = 0,
    authorization_revision: int | None = None,
    instance_role: str = "member",
    instance_access_source: str = "email",
    organization: bool = False,
    instance_kind: str | None = None,
    instance_id: str | None = "inst-push",
) -> dict:
    subject = user_key.removeprefix("remote:")
    record = web_push_notifications.web_push_authorization_context_record(
        user_key,
        AuthorizationContext(
            instance_role=instance_role,
            subject=subject,
            email=f"{subject}@example.com",
            instance_access_source=instance_access_source,
            claims_issued_at=int(web_push_notifications.time.time()) - claims_age_seconds,
            authorization_revision=authorization_revision,
            organization_id="org_1" if organization else None,
            organization_member_id="member_1" if organization else None,
            organization_role="member" if organization else None,
            instance_id=instance_id,
            instance_kind=instance_kind,
            is_remote=True,
        ),
    )
    assert record is not None
    return record


def _owner_record(user_key: str, **kwargs) -> dict:
    return _remote_authorization_record(user_key, instance_role="owner", instance_access_source="owner", **kwargs)


def test_web_push_authorization_snapshot_preserves_instance_kind() -> None:
    record = _remote_authorization_record(
        "remote:personal-user",
        instance_kind="personal",
    )

    assert record["vibe_instance_kind"] == "personal"
    assert context_from_session_payload(record).is_personal_instance


@pytest.mark.parametrize("role", ["owner", "editor"])
def test_kindless_web_push_snapshot_adopts_current_personal_pairing_kind(
    monkeypatch,
    tmp_path,
    role,
) -> None:
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    config = _paired_revision_config(41, instance_kind="personal")
    if role == "owner":
        record = _owner_record("remote:personal-user")
    else:
        record = _remote_authorization_record("remote:personal-user", authorization_revision=41)
        record["vibe_instance_role"] = "editor"  # Released persisted snapshot.

    decision = web_push_notifications._evaluate_record_authorization(
        config,
        "remote:personal-user",
        record,
    )

    assert decision.authorized
    assert decision.context is not None
    assert decision.context.instance_role == ("member" if role == "editor" else "owner")
    assert decision.context.is_personal_instance


def test_unbound_kindless_web_push_snapshot_is_rejected(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    config = _paired_revision_config(41, instance_kind="personal")
    record = _owner_record(
        "remote:personal-user",
        instance_id=None,
    )

    decision = web_push_notifications._evaluate_record_authorization(
        config,
        "remote:personal-user",
        record,
    )

    assert not decision.authorized
    assert decision.disposition == web_push_notifications.WEB_PUSH_DISPOSITION_REVOKED
    assert decision.reason == (
        "persisted snapshot lacks a binding to the current paired instance"
    )


def test_unrecognized_web_push_snapshot_kind_is_rejected(tmp_path) -> None:
    """Regression PR #1606 r4: a present-but-unrecognized kind is not a
    no-kind legacy snapshot and must not fall through to Personal policy.
    """

    config = _paired_revision_config(41, instance_kind="personal")
    record = _owner_record(
        "remote:personal-user",
        instance_id="inst-push",
    )
    record["vibe_instance_kind"] = "something-else"

    decision = web_push_notifications._evaluate_record_authorization(
        config,
        "remote:personal-user",
        record,
    )

    assert not decision.authorized
    assert decision.disposition == web_push_notifications.WEB_PUSH_DISPOSITION_REVOKED
    assert decision.reason == "persisted snapshot instance kind is unrecognized"


def test_kind_specific_web_push_snapshot_requires_known_current_pairing_kind(tmp_path) -> None:
    config = _paired_revision_config(41, instance_kind="")
    record = _owner_record(
        "remote:personal-user",
        instance_kind="personal",
    )

    decision = web_push_notifications._evaluate_record_authorization(
        config,
        "remote:personal-user",
        record,
    )

    assert not decision.authorized
    assert decision.disposition == web_push_notifications.WEB_PUSH_DISPOSITION_CONFIG_UNAVAILABLE
    assert decision.reason == "current pairing instance kind is unavailable"


def test_web_push_rejects_remote_snapshot_when_pairing_config_is_absent() -> None:
    record = _owner_record(
        "remote:personal-user",
        instance_kind="personal",
    )

    decision = web_push_notifications._evaluate_record_authorization(
        None,
        "remote:personal-user",
        record,
    )

    assert not decision.authorized
    assert decision.disposition == web_push_notifications.WEB_PUSH_DISPOSITION_CONFIG_UNAVAILABLE
    assert decision.reason == (
        "paired configuration is unavailable; instance binding cannot be validated"
    )


def test_personal_web_push_requires_runtime_valid_pairing(tmp_path) -> None:
    config = _paired_revision_config(41, instance_kind="personal")
    config.remote_access.vibe_cloud.instance_secret = ""
    record = _owner_record(
        "remote:personal-user",
        instance_kind="personal",
    )

    decision = web_push_notifications._evaluate_record_authorization(
        config,
        "remote:personal-user",
        record,
    )

    assert not decision.authorized
    assert decision.disposition == web_push_notifications.WEB_PUSH_DISPOSITION_CONFIG_UNAVAILABLE
    assert decision.reason == "current pairing lacks complete runtime credentials"


def test_web_push_does_not_use_personal_bypass_while_binding_is_reconciling(tmp_path) -> None:
    config = _paired_revision_config(41, instance_kind="personal")
    from storage import remote_access_authorization_service

    remote_access_authorization_service.begin_instance_binding_transition(
        instance_id="inst-push",
        instance_kind="personal",
    )
    record = _owner_record(
        "remote:personal-user",
        instance_kind="personal",
    )

    decision = web_push_notifications._evaluate_record_authorization(
        config,
        "remote:personal-user",
        record,
    )

    assert not decision.authorized
    assert decision.disposition == web_push_notifications.WEB_PUSH_DISPOSITION_CONFIG_UNAVAILABLE
    assert "not ready" in (decision.reason or "")


def test_web_push_snapshot_with_stale_instance_kind_is_rejected(tmp_path) -> None:
    config = _paired_revision_config(41, instance_kind="organization")
    record = _owner_record(
        "remote:personal-user",
        instance_kind="personal",
    )

    decision = web_push_notifications._evaluate_record_authorization(
        config,
        "remote:personal-user",
        record,
    )

    assert not decision.authorized
    assert decision.disposition == web_push_notifications.WEB_PUSH_DISPOSITION_REVOKED
    assert decision.reason == (
        "persisted snapshot instance kind differs from the current pairing"
    )


def _paired_revision_config(revision: int, *, instance_kind: str = ""):
    from core.services.settings import default_config

    config = default_config()
    cloud = config.remote_access.vibe_cloud
    cloud.enabled = True
    cloud.instance_id = "inst-push"
    cloud.instance_secret = "device-secret"
    cloud.backend_url = "https://backend.test"
    cloud.instance_kind = instance_kind
    config.save()
    remote_access._clear_authorization_revision_cache()
    remote_access._replace_authorization_revision(config, revision)
    return config


def test_badge_reconciliation_coalesces_owner_wakes_and_keeps_latest_context(monkeypatch):
    threads = []
    reconciliations = []

    class _Thread:
        def __init__(self, *, target, args, daemon):
            assert daemon is True
            self.target = target
            self.args = args

        def start(self):
            threads.append(self)

    first_context = AuthorizationContext(
        instance_role="member",
        subject="user-a",
        email="old@example.com",
        is_remote=True,
    )
    latest_context = AuthorizationContext(
        instance_role="member",
        subject="user-a",
        email="new@example.com",
        is_remote=True,
    )
    monkeypatch.setattr(web_push_notifications.threading, "Thread", _Thread)
    monkeypatch.setattr(
        web_push_notifications,
        "_reconcile_badge_for_owner",
        lambda user_key, context: reconciliations.append((user_key, context)),
    )

    web_push_notifications.schedule_badge_reconciliation(
        "remote:user-a",
        first_context,
    )
    web_push_notifications.schedule_badge_reconciliation(
        "remote:user-a",
        latest_context,
    )

    assert len(threads) == 1
    web_push_notifications._BADGE_RECONCILIATIONS[
        "remote:user-a"
    ].delay_seconds = 0
    threads[0].target(*threads[0].args)
    assert reconciliations == [("remote:user-a", latest_context)]
    assert web_push_notifications._BADGE_RECONCILIATIONS == {}


def test_badge_reconciliation_records_browser_only_owner_without_sending(
    monkeypatch,
    tmp_path,
):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    ensure_sqlite_state()
    engine = create_sqlite_engine()
    with engine.begin() as conn:
        web_push_service.upsert_subscription(
            conn,
            user_key="local",
            payload={
                "endpoint": "https://push.example.test/sub/browser-only",
                "keys": {"p256dh": "browser-key", "auth": "browser-auth"},
            },
        )
    monkeypatch.setattr(
        web_push_notifications,
        "_badge_count_for_user_key",
        lambda *_args, **_kwargs: 0,
    )
    sends = []
    monkeypatch.setattr(
        "core.web_push.send_badge_update",
        lambda **kwargs: sends.append(kwargs),
    )

    web_push_notifications._reconcile_badge_for_owner("local", None)

    assert sends == []
    assert (
        web_push_notifications.recent_badge_dispositions()[0]["disposition"]
        == web_push_notifications.BADGE_DISPOSITION_NO_NATIVE_SUBSCRIPTION
    )
    engine.dispose()


def test_badge_reconciliation_targets_only_native_and_suppresses_same_success(
    monkeypatch,
    tmp_path,
):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    V2Config.default().save()
    ensure_sqlite_state()
    engine = create_sqlite_engine()
    native_endpoint = f"https://avibe.bot/api/push/apns/{'A' * 43}"
    browser_endpoint = "https://push.example.test/sub/browser"
    with engine.begin() as conn:
        web_push_service.upsert_subscription(
            conn,
            user_key="local",
            payload={
                "endpoint": native_endpoint,
                "keys": {"p256dh": "native-key", "auth": "native-auth"},
            },
        )
        web_push_service.upsert_subscription(
            conn,
            user_key="local",
            payload={
                "endpoint": browser_endpoint,
                "keys": {"p256dh": "browser-key", "auth": "browser-auth"},
            },
        )
    sends = []
    monkeypatch.setattr(
        web_push_notifications,
        "_badge_count_for_user_key",
        lambda *_args, **_kwargs: 0,
    )
    monkeypatch.setattr(
        "core.web_push.send_badge_update",
        lambda *, subscription, badge, **_kwargs: sends.append(
            (subscription["endpoint"], badge)
        ),
    )

    web_push_notifications._reconcile_badge_for_owner("local", None)
    assert sends == [(native_endpoint, 0)]
    with engine.connect() as conn:
        assert web_push_service.get_last_successful_badge(
            conn,
            endpoint=native_endpoint,
        ) == 0
        assert web_push_service.get_last_successful_badge(
            conn,
            endpoint=browser_endpoint,
        ) is None

    web_push_notifications._reconcile_badge_for_owner("local", None)
    assert sends == [(native_endpoint, 0)]
    recent = web_push_notifications.recent_badge_dispositions()
    assert recent[0]["disposition"] == web_push_notifications.BADGE_DISPOSITION_SUPPRESSED_SAME
    assert recent[1]["disposition"] == web_push_notifications.BADGE_DISPOSITION_SENT
    engine.dispose()


@pytest.mark.parametrize(
    ("status_code", "disabled"),
    [(410, True), (429, False), (503, False)],
)
def test_badge_reconciliation_reuses_provider_invalidation_without_advancing_baseline(
    monkeypatch,
    tmp_path,
    status_code,
    disabled,
):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    V2Config.default().save()
    ensure_sqlite_state()
    engine = create_sqlite_engine()
    endpoint = f"https://avibe.bot/api/push/apns/{'B' * 43}"
    with engine.begin() as conn:
        web_push_service.upsert_subscription(
            conn,
            user_key="local",
            payload={
                "endpoint": endpoint,
                "keys": {"p256dh": "native-key", "auth": "native-auth"},
            },
        )
    monkeypatch.setattr(
        web_push_notifications,
        "_badge_count_for_user_key",
        lambda *_args, **_kwargs: 0,
    )

    def fail(**_kwargs):
        request = httpx.Request("POST", endpoint + "/badge")
        response = httpx.Response(status_code, request=request)
        raise httpx.HTTPStatusError(
            "fixture relay failure",
            request=request,
            response=response,
        )

    monkeypatch.setattr("core.web_push.send_badge_update", fail)

    retry_after = web_push_notifications._reconcile_badge_for_owner("local", None)

    assert retry_after == (
        web_push_notifications.BADGE_RETRY_DEFAULT_SECONDS
        if status_code in {429, 503}
        else None
    )
    with engine.connect() as conn:
        row = web_push_service.get_by_endpoint(
            conn,
            endpoint=endpoint,
            user_key="local",
        )
        assert row is not None
        assert row["enabled"] is (not disabled)
        assert bool(row["provider_invalidated_at"]) is disabled
        assert row["failure_count"] == 1
        assert web_push_service.get_last_successful_badge(
            conn,
            endpoint=endpoint,
        ) is None
    assert (
        web_push_notifications.recent_badge_dispositions()[0]["disposition"]
        == web_push_notifications.BADGE_DISPOSITION_FAILED
    )
    engine.dispose()


def test_badge_reconciliation_retries_transient_relay_failure(
    monkeypatch,
    tmp_path,
):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    V2Config.default().save()
    ensure_sqlite_state()
    engine = create_sqlite_engine()
    endpoint = f"https://avibe.bot/api/push/apns/{'C' * 43}"
    with engine.begin() as conn:
        web_push_service.upsert_subscription(
            conn,
            user_key="local",
            payload={
                "endpoint": endpoint,
                "keys": {"p256dh": "native-key", "auth": "native-auth"},
            },
        )
    monkeypatch.setattr(
        web_push_notifications,
        "_badge_count_for_user_key",
        lambda *_args, **_kwargs: 0,
    )
    threads = []

    class _Thread:
        def __init__(self, *, target, args, daemon):
            assert daemon is True
            self.target = target
            self.args = args

        def start(self):
            threads.append(self)

    monkeypatch.setattr(web_push_notifications.threading, "Thread", _Thread)
    monkeypatch.setattr(
        web_push_notifications.threading.Event,
        "wait",
        lambda _self, _timeout: False,
    )
    attempts = []

    def send(**_kwargs):
        attempts.append(1)
        if len(attempts) == 1:
            request = httpx.Request("POST", endpoint + "/badge")
            response = httpx.Response(
                503,
                request=request,
                headers={"Retry-After": "1"},
            )
            raise httpx.HTTPStatusError(
                "fixture relay failure",
                request=request,
                response=response,
            )

    monkeypatch.setattr("core.web_push.send_badge_update", send)

    web_push_notifications.schedule_badge_reconciliation("local", None)
    assert len(threads) == 1
    threads[0].target(*threads[0].args)

    assert len(attempts) == 2
    assert web_push_notifications._BADGE_RECONCILIATIONS == {}
    with engine.connect() as conn:
        assert web_push_service.get_last_successful_badge(
            conn,
            endpoint=endpoint,
        ) == 0
        row = web_push_service.get_by_endpoint(
            conn,
            endpoint=endpoint,
            user_key="local",
        )
        assert row is not None
        assert row["enabled"] is True
    engine.dispose()


def test_maybe_notify_inbox_message_schedules_agent_result(monkeypatch):
    calls = []

    class _Thread:
        def __init__(self, *, target, args, daemon):
            assert daemon is True
            self.target = target
            self.args = args

        def start(self):
            calls.append(self.args[0])

    monkeypatch.setattr(web_push_notifications.threading, "Thread", _Thread)

    web_push_notifications.maybe_notify_inbox_message(
        {
            "id": "msg_1",
            "platform": "avibe",
            "author": "agent",
            "type": "result",
            "session_id": "ses_1",
            "text": "Done",
        },
        {
            "title": "Build fix",
            "project_name": "Vibe Remote",
            "preview_text": "Done",
            "unread_count": 2,
        },
    )

    # badge_count is intentionally NOT set at schedule time. It is computed for
    # each subscription owner after the debounce delay. A tap opens the chat at
    # this message, marked so that a vanished chat falls back to the Inbox.
    assert calls == [
        {
            "title": "Build fix",
            "body": "Done",
            "url": "/chat/ses_1?msg=msg_1&from=notification",
            "tag": "session:ses_1",
            "message_id": "msg_1",
            "session_id": "ses_1",
        }
    ]


def test_maybe_notify_inbox_message_schedules_backend_failure_notify(monkeypatch):
    calls = []

    class _Thread:
        def __init__(self, *, target, args, daemon):
            assert daemon is True
            self.args = args

        def start(self):
            calls.append(self.args[0])

    monkeypatch.setattr(web_push_notifications.threading, "Thread", _Thread)

    web_push_notifications.maybe_notify_inbox_message(
        {
            "id": "msg_failure",
            "platform": "avibe",
            "author": "agent",
            "type": "notify",
            "session_id": "ses_1",
            "text": "Codex backend failed",
            "metadata": {"event": "backend_failure", "failure_id": "failure_1"},
        },
        {"title": "Build fix"},
    )

    assert [call["message_id"] for call in calls] == ["msg_failure"]


def test_maybe_notify_inbox_message_skips_non_notifiable(monkeypatch):
    calls = []
    monkeypatch.setattr(
        web_push_notifications.threading,
        "Thread",
        lambda *args, **kwargs: calls.append((args, kwargs)),
    )

    web_push_notifications.maybe_notify_inbox_message(
        {
            "id": "msg_1",
            "platform": "avibe",
            "author": "agent",
            "type": "assistant",
            "session_id": "ses_1",
            "text": "thinking",
        },
        {"title": "Build fix"},
    )

    assert calls == []

    web_push_notifications.maybe_notify_inbox_message(
        {
            "id": "msg_2",
            "platform": "avibe",
            "author": "agent",
            "type": "notify",
            "session_id": "ses_1",
            "text": "process log",
        },
        {"title": "Build fix"},
    )

    assert calls == []


@pytest.fixture
def workspace_push(monkeypatch, tmp_path, request):
    from types import SimpleNamespace
    from storage import device_push_registry, remote_access_authorization_service as grants
    from storage.agent_session_rows import resolve_workspace_notice_session
    from vibe import permissions

    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    kind = getattr(request, "param", "personal")
    config = _paired_revision_config(41, instance_kind=kind)
    config.remote_access.vibe_cloud.session_secret = "test-registry-key"
    config.save()
    ensure_sqlite_state()
    assert remote_access.binding_is_ready(config)
    engine = create_sqlite_engine()
    user_key = "remote:alice"
    sent = []
    projection = {"instance": {"id": "inst-push"}, "access": {"owner": {"user_id": "alice", "role": "owner"}}}
    issuer = SimpleNamespace(source="live", projection=projection)
    monkeypatch.setattr(permissions, "get_current_permissions", lambda config: issuer)
    monkeypatch.setattr(web_push_notifications, "WEB_PUSH_NOTIFICATION_DELAY_SECONDS", 0)
    monkeypatch.setattr("core.web_push.send_web_push", lambda **kwargs: sent.append(kwargs))
    claims = dict(vibe_instance_role="owner", vibe_instance_access_source="owner",
                  vibe_instance_id="inst-push", vibe_instance_kind=kind,
                  vibe_instance_authorization_revision=41, claims_issued_at=1700000000)

    def grant(subject="alice", **changes):
        grants.upsert_scoped(reference=None, instance_id="inst-push", subject=subject, email=f"{subject}@example.test",
                             scope_kind="instance", scope_ref="inst-push", authorization_state="current",
                             claims={**claims, **changes}, last_checked_at=1700000000, updated_at=1700000000)

    grant()
    with engine.begin() as conn:
        sid = resolve_workspace_notice_session(conn)
        _upsert_subscriptions(conn, "local", "remote:bob")
        sub = web_push_service.upsert_subscription(conn, user_key=user_key, payload={
            "endpoint": "https://push.example.test/a", "keys": {"auth": "test", "p256dh": "key"},
        })
        device_push_registry.attest(conn, sub, "s", remote_access.device_binding(config), "alice", "phone",
                                    "alice@example.test", "owner")

    def notice(*, session=sid, scope=None, marked=True, **extra):
        metadata = {"event": "backend_failure", "replayed": True}
        if marked:
            metadata["workspace_creator_session_id"] = ""
        with engine.begin() as conn:
            msg = messages_service.append(conn, scope_id=scope, session_id=session, platform="avibe", author="agent",
                                          source="agent", message_type="notify", text="x" * 260,
                                          metadata={**metadata, **extra})
        return {"message_id": msg["id"], "session_id": session, "title": "title"}

    yield SimpleNamespace(config=config, issuer=issuer, engine=engine, sent=sent, grant=grant, notice=notice, claims=claims,
                          sub=sub, sid=sid, send=web_push_notifications._send_to_enabled_subscriptions)
    engine.dispose()


@pytest.fixture
def owner_badges(workspace_push, monkeypatch):
    """Run real badge workers deterministically, with a current local receipt and fake relay."""
    from types import SimpleNamespace

    w = workspace_push
    w.workers, w.badges = [], []
    w.owner = context_from_session_payload({**w.claims, "sub": "alice", "email": "alice@example.test"})
    with w.engine.begin() as conn:
        for key, token in [("local", "L"), ("remote:alice", "A"), ("remote:bob", "B")]:
            endpoint = f"https://avibe.bot/api/push/apns/{token * 43}"
            web_push_service.upsert_subscription(conn, user_key=key, payload={
                "endpoint": endpoint, "keys": {"auth": "test", "p256dh": "key"},
            })
            web_push_service.mark_send_success(conn, endpoint=endpoint, badge_count=2)

    def defer(*, target, args, daemon):
        return SimpleNamespace(start=lambda: w.workers.append((target, args)))

    def drain():
        keys = []
        with monkeypatch.context() as patch:
            _guard_push_pool(patch)
            while w.workers:
                target, (key,) = w.workers.pop(0)
                assert key not in keys, "A badge follow-up must not fan out again"
                keys.append(key)
                web_push_notifications._BADGE_RECONCILIATIONS[key].delay_seconds = 0
                target(key)
        assert not w.sent and not web_push_notifications._BADGE_RECONCILIATIONS
        return set(keys)

    w.drain = drain
    monkeypatch.setattr(web_push_notifications, "_BADGE_RECONCILIATIONS", {})
    monkeypatch.setattr("storage.web_push_cutover.receipt_current", lambda *_: True)
    monkeypatch.setattr(web_push_notifications, "threading", SimpleNamespace(Thread=defer))
    monkeypatch.setattr("core.handlers.mobile_health.live_owner", lambda *_: pytest.fail("must not ask the issuer"))
    monkeypatch.setattr("core.web_push.send_badge_update", lambda *, subscription, badge, **kw:
                        w.badges.append((subscription["user_key"], badge)))
    return w


def test_owner_badges_local_read_uses_phone_switches(owner_badges):
    from core.notification_preferences import set_notification_preferences
    from tests.ui_server_test_helpers import csrf_headers
    from vibe.ui_server import app

    w = owner_badges
    with w.engine.begin() as conn:
        scope = _push_session_fixture(conn, scope_native_id="proj", session_id="chat", title="test",
                                      now="2026-07-11T00:00:00Z")
        first = _append_result(conn, scope_id=scope, session_id="chat")
        _append_result(conn, scope_id=scope, session_id="chat")
    set_notification_preferences("local", {"sessions": False})
    client = app.test_client()
    # During the six-second Undo hold the client only reads, never posting mark-read.
    assert client.get("/api/inbox").get_json()["unread_by_session"] == {"chat": 2}
    assert not w.workers
    response = client.post("/api/sessions/chat/mark-read", headers=csrf_headers(client),
                           json={"until_message_id": first["id"]})
    assert response.get_json()["updated"] == 1 and response.get_json()["badge_total"] == 0
    assert len(w.workers) == 1 and not w.badges
    assert w.drain() == {"local", "remote:alice"}
    assert sorted(w.badges) == [("local", 0), ("remote:alice", 1)]
    for _ in range(30):
        web_push_notifications.schedule_badge_reconciliation("local", None)
    assert w.drain() == {"local", "remote:alice"}
    assert len(w.badges) == 2


def test_owner_badges_first_letter_seen_locally(owner_badges, monkeypatch):
    from core import mail, mail_key_notices, mail_pages, mail_quiet
    from storage.models import mail_peer_refs
    from tests.test_mail_key_notices import BINDING, _writes
    from vibe import ui_server
    from vibe.authorization import instance_owner_context

    w = owner_badges
    w.config.remote_access.vibe_cloud.public_url = "https://alex-app.example.test"
    w.config.save()
    monkeypatch.setattr(mail_pages, "SINCE", "")
    monkeypatch.setattr(web_push_notifications, "push_first_letter", lambda *_: None)
    letter = _writes(w.engine, "rk")
    with w.engine.begin() as conn:
        mail_quiet.keep(conn, letter, mail._now())
        conn.execute(mail_peer_refs.insert().values(row_id=letter, wire_id=letter, peer_instance_id="rk",
                                                    backend_origin="https://backend.test", local_instance_id="inst-push"))
    mail_key_notices._ring_first(w.engine, mail_key_notices.owed(w.engine, BINDING), lambda key, **kw: key)
    with w.engine.connect() as conn:
        assert web_push_notifications.first_letters(conn, w.owner) == 1
    result, status = ui_server._mail_friends(instance_owner_context(), "seen", {"id": letter}, acts=True)
    assert status == 200, result
    w.drain()
    assert ("remote:alice", 0) in w.badges


def test_owner_badges_phone_read_reaches_other_owner_keys_only(owner_badges):
    w = owner_badges
    member = dict(vibe_instance_role="member", vibe_instance_access_source="email")
    w.grant(**member)
    w.grant(subject="bob")
    reader = context_from_session_payload({**w.claims, **member, "sub": "alice", "email": "alice@example.test"})
    web_push_notifications.schedule_badge_reconciliation("remote:alice", reader)
    assert w.drain() == {"remote:alice"}
    assert w.badges == [("remote:alice", 0)]
    w.grant()
    web_push_notifications.schedule_badge_reconciliation("remote:alice", w.owner)
    assert w.drain() == {"local", "remote:alice", "remote:bob"}
    assert sorted(w.badges) == [("local", 0), ("remote:alice", 0), ("remote:bob", 0)]


@pytest.mark.parametrize("case", ["member", "viewer", "delegate", "retired", "unpaired", "failure"])
def test_owner_badges_only_current_grants_at_worker_time(owner_badges, monkeypatch, case):
    from storage import device_registry, remote_access_authorization_service as grants

    w = owner_badges
    web_push_notifications.schedule_badge_reconciliation("local", None)
    with monkeypatch.context() as patch:
        if case == "retired":
            patch.setattr(device_registry, "binding_retired", lambda *_: True)
        elif case == "unpaired":
            patch.setattr(web_push_notifications, "_load_notification_config", lambda: (V2Config.default(), False))
        elif case == "failure":
            patch.setattr(grants, "load_scoped_in_transaction", Mock(side_effect=OSError("busy")))
        else:
            w.grant(vibe_instance_role="owner" if case == "delegate" else case, vibe_instance_access_source="email")
        assert w.drain() == {"local"}
        assert w.badges == [("local", 0)]
        # Even an old owner request must not wake local devices after losing the grant.
        web_push_notifications.schedule_badge_reconciliation("remote:alice", w.owner)
        assert w.drain() == {"remote:alice"}
    w.grant()
    web_push_notifications.schedule_badge_reconciliation("local", None)
    assert w.drain() == {"local", "remote:alice"}


def test_folder_alert_all_stale_uses_backoff_not_sent(workspace_push):
    from storage.models import remote_device_push_links

    with workspace_push.engine.begin() as conn:
        conn.execute(remote_device_push_links.delete())
    assert web_push_notifications.push_folder_alert('folder', lambda: True) is None
    assert not workspace_push.sent


@pytest.mark.asyncio
async def test_silent_folder_warns_the_owner_while_the_mac_is_still_waiting(
    workspace_push, start_monitor, tmp_path, monkeypatch,
):
    """A confirmed outage must reach the phone transport before the disk answers."""
    from types import SimpleNamespace
    from core import folder_health, folder_monitor

    project = tmp_path / 'project'
    project.mkdir()
    mac = SimpleNamespace(platform='darwin', executable=folder_monitor.sys.executable)
    monkeypatch.setattr(folder_monitor, 'sys', mac)
    monkeypatch.setattr(folder_health, 'sys', mac)
    killed = asyncio.Event()
    child = SimpleNamespace(communicate=asyncio.Event().wait, kill=killed.set, returncode=None)

    async def launch(*args, **kwargs):
        return child

    monkeypatch.setattr(folder_monitor.asyncio, 'create_subprocess_exec', launch)
    async with start_monitor(project) as monitor:
        await asyncio.wait_for(killed.wait(), 5)
        await until(lambda: monitor.snapshot)
        assert not workspace_push.sent
        since = monitor.snapshot[0]['since']
        monkeypatch.setattr(folder_monitor, 'time', SimpleNamespace(time=lambda: since + 11))
        monitor.wake.set()
        await until(lambda: str(project) in monitor.alerted)
        [delivery] = workspace_push.sent
        assert delivery['subscription']['user_key'] == 'remote:alice'
        body = delivery['payload']['body']
        assert 'project' in body and "Check your Mac's screen: macOS may be waiting for an answer." in body
        assert folder_health.folder_silence(project).reason == 'hang' and child.returncode is None


def test_folder_alert_goes_only_to_the_live_owner(workspace_push, monkeypatch):
    w = workspace_push
    _guard_push_pool(monkeypatch)
    push = web_push_notifications.push_folder_alert
    assert not push('folder', lambda: False)
    # A stale subscription cannot turn the linked phone's success into a retry.
    with w.engine.begin() as conn:
        web_push_service.upsert_subscription(conn, user_key='remote:alice', payload={
            'endpoint': 'https://push.example.test/stale', 'keys': {'auth': 'test', 'p256dh': 'key'},
        })
    assert push('folder', lambda: True)
    with monkeypatch.context() as muted:
        muted.setattr('core.notification_preferences.category_is_loud', lambda *args: False)
        assert push('folder', lambda: True) is None
    w.grant(vibe_instance_access_source='email')
    assert not push('folder', lambda: True)
    assert [(item['subscription']['user_key'], item['payload']['body']) for item in w.sent] == [('remote:alice', 'folder')]


@pytest.mark.parametrize("workspace_push", ["personal", "organization"], indirect=True)
def test_workspace_last_resort_push(workspace_push, monkeypatch):
    """HFR-515: only the marked last resort, never a general missing-owner fallback."""
    w = workspace_push
    pool = _guard_push_pool(monkeypatch)
    resolve = web_push_notifications._resolve_owner_authorization_decisions

    def check_authorization(*args, **kwargs):
        # Even the no-retry recheck can need a binding bootstrap write.
        assert pool.checkedout() == 0
        return resolve(*args, **kwargs)

    monkeypatch.setattr(web_push_notifications, "_resolve_owner_authorization_decisions", check_authorization)
    with w.engine.begin() as conn:
        scope = _push_session_fixture(conn, scope_native_id="proj", session_id="ordinary", title="test",
                                      now="2026-07-11T00:00:00Z")
    w.send(w.notice(session="ordinary", scope=scope))
    w.send(w.notice(replayed=False))
    w.send(w.notice(marked=False))
    assert not w.sent
    # Exercise the existing per-endpoint dedupe with overlapping selection.
    select_enabled = web_push_service.list_enabled
    monkeypatch.setattr(web_push_service, "list_enabled", lambda *a, **kw: select_enabled(*a, **kw) * 2)
    for creator in ("", "ses-creator"):
        w.send(w.notice(workspace_creator_session_id=creator))
    assert [x["subscription"]["user_key"] for x in w.sent] == ["remote:alice"] * 2
    assert w.sent[0]["payload"]["body"] == "x" * 240


def test_what_waits_in_his_contacts_rings_for_the_owner_and_opens_that_very_thing(workspace_push):
    w = workspace_push
    w.send(w.notice(event="contact_request", contact_request="req-7"))
    w.send(w.notice(event="contact_request", contact_request=""))  # Several at once: the list.
    w.send(w.notice(event="something_else"))
    assert [each["subscription"]["user_key"] for each in w.sent] == ["remote:alice"] * 2
    opens = lambda event, **more: web_push_notifications._inbox_payload(  # noqa: E731
        dict(id="m 1", session_id=w.sid, type="notify", text="x", metadata=dict(event=event, **more)), {})["url"]
    assert opens("contact_request", contact_request="req-7") == "/contacts?ask=req-7&msg=m+1" and opens("contact_request", contact_request="") == "/contacts?msg=m+1"
    assert opens("something_else", contact_request="req-7").startswith("/chat/")


def test_a_first_letter_rings_for_the_owner_without_a_message_and_not_once_he_has_seen_it(workspace_push, monkeypatch):
    from types import SimpleNamespace

    from core import mail_key_notices
    from storage.db import get_cached_sqlite_engine

    w = workspace_push
    _guard_push_pool(monkeypatch)
    engine = get_cached_sqlite_engine()
    monkeypatch.setattr(web_push_notifications.threading, "Thread", lambda target, args, daemon: SimpleNamespace(start=lambda: target(*args)))
    monkeypatch.setattr(web_push_notifications, "WEB_PUSH_NOTIFICATION_DELAY_SECONDS", 0)
    # Like _ring_first, check the real Inbox again at each gate, including under the lock.
    monkeypatch.setattr(mail_key_notices, "rows", lambda conn: [{"letter": "l-3"}])
    web_push_notifications.push_first_letter("vibey@rk 第一次写信给歪比。", "l-3", lambda: mail_key_notices._waits(engine, "l-3"))
    web_push_notifications.push_first_letter("3 位第一次写信给你。", None, lambda: mail_key_notices._waits(engine, None))
    web_push_notifications.push_first_letter("seen meanwhile", "l-4", lambda: mail_key_notices._waits(engine, "l-4"))
    assert [(each["subscription"]["user_key"], each["payload"]["body"], each["payload"]["url"]) for each in w.sent] == [
        ("remote:alice", "vibey@rk 第一次写信给歪比。", "/contacts?view=mail&tab=strangers&open=l-3&from=inbox"),
        ("remote:alice", "3 位第一次写信给你。", "/contacts?view=mail&tab=strangers")]


@pytest.mark.parametrize("case", ["member", "viewer", "delegate", "revoked", "cache", "down", "email_only",
                                  "wrong_instance", "wrong_subject", "unlinked", "wrong_binding", "wrong_device",
                                  "no_subscription", "muted", "read", "disabled_cloud"])
def test_workspace_push_requires_current_owner(workspace_push, case, monkeypatch):
    from storage.models import remote_access_authorizations as grants, remote_device_push_links as links
    from vibe import permissions

    w = workspace_push
    payload = w.notice()
    if case in {"member", "viewer"}:
        w.grant(vibe_instance_role=case)
    elif case == "delegate":
        w.grant(vibe_instance_access_source="email")
    elif case == "cache":
        w.issuer.source = "cache"
    elif case == "down":
        def offline(config):
            raise OSError("unreachable")
        monkeypatch.setattr(permissions, "get_current_permissions", offline)
    elif case == "email_only":
        w.issuer.projection["access"]["owner"] = {"email": "alice@example.test"}
    elif case == "wrong_instance":
        w.issuer.projection["instance"]["id"] = "other"
    elif case == "wrong_subject":
        w.issuer.projection["access"]["owner"]["user_id"] = "bob"
    elif case == "disabled_cloud":
        w.config.remote_access.vibe_cloud.enabled = False
        w.config.save()
    elif case == "muted":
        monkeypatch.setattr("core.notification_preferences.category_is_loud", lambda *args: False)
    else:
        with w.engine.begin() as conn:
            if case == "revoked":
                conn.execute(grants.update().values(authorization_state="revoked"))
            elif case == "unlinked":
                conn.execute(links.delete())
            elif case == "wrong_binding":
                conn.execute(links.update().values(binding="old"))
            elif case == "wrong_device":
                conn.execute(links.update().values(push_id="other"))
            elif case == "no_subscription":
                web_push_service.disable_subscription(conn, endpoint=w.sub["endpoint"])
            else:
                assert case == "read"
                conn.execute(messages.update().where(messages.c.id == payload["message_id"]).values(read_at="now"))
    _guard_push_pool(monkeypatch)
    w.send(payload)
    assert not w.sent
    reasons = {"disabled_cloud": "workspace_remote_disabled", "down": "workspace_issuer_unavailable",
               "revoked": "workspace_grant_unavailable", "delegate": "workspace_not_owner",
               "unlinked": "workspace_device_unlinked", "email_only": "workspace_owner_subject_missing"}
    attempt = web_push_notifications.recent_delivery_dispositions()[0]
    if case in reasons:
        assert attempt["reason"] == reasons[case]
    elif case in {"no_subscription", "muted", "read"}:
        assert attempt["disposition"] == ("suppressed_read" if case == "read" else case)


@pytest.mark.parametrize("workspace_push", ["organization"], indirect=True)
@pytest.mark.parametrize("change", ["binding", "claims", "revision", "subscription", "device", "pause", "read"])
def test_workspace_push_rechecks_under_delivery_lock(workspace_push, monkeypatch, change):
    from contextlib import contextmanager
    from storage.models import remote_device_push_links as links

    w = workspace_push
    _guard_push_pool(monkeypatch)
    locked = []
    lock = web_push_notifications._owner_delivery_lock

    @contextmanager
    def changed(key):
        with lock(key):
            locked.append(key)
            if change == "binding":
                w.config.remote_access.vibe_cloud.session_secret = "different-test-key"
                w.config.save()
            elif change == "claims":
                w.grant(vibe_instance_access_source="email")
            elif change == "revision":
                remote_access._replace_authorization_revision(w.config, 42)
            else:
                with w.engine.begin() as conn:
                    if change == "read":
                        conn.execute(messages.update().where(messages.c.id == payload["message_id"]).values(read_at="now"))
                    elif change == "pause":
                        from storage.device_functions import preference
                        preference(conn, remote_access.device_binding(w.config), "alice", "phone", notifications_on=0)
                    elif change == "device":
                        conn.execute(links.update().values(device_id="replacement"))
                    else:
                        web_push_service.disable_subscription(conn, endpoint=w.sub["endpoint"])
            yield

    monkeypatch.setattr(web_push_notifications, "_owner_delivery_lock", changed)
    payload = w.notice()
    w.send(payload)
    assert locked == ["remote:alice"]
    assert not w.sent
    attempt = web_push_notifications.recent_delivery_dispositions()[0]
    if change == "read":
        assert attempt["disposition"] == "suppressed_read"
        return
    assert attempt["disposition"] == "authorization_refresh_required"
    if change == "revision":
        assert attempt["reason"] == "workspace_authorization_changed"
    if change == "pause":
        assert attempt["reason"] == "workspace_device_changed"


@pytest.mark.parametrize("fail_at", [1, 2])
def test_workspace_link_error_is_recorded(workspace_push, monkeypatch, fail_at):
    original = web_push_notifications.linked_push_device
    calls = 0

    def busy(*args):
        nonlocal calls
        calls += 1
        if calls == fail_at:
            raise RuntimeError("unavailable")
        return original(*args)

    monkeypatch.setattr(web_push_notifications, "linked_push_device", busy)
    workspace_push.send(workspace_push.notice())
    assert not workspace_push.sent
    attempt = web_push_notifications.recent_delivery_dispositions()[0]
    assert attempt["reason"] == ("workspace_link_lookup_failed" if fail_at == 1 else "workspace_recheck_failed")
    assert attempt["disposition"] != "no_subscription"


@pytest.mark.parametrize("burst,devices,offline", [(1, 1, True), (5, 3, False)])
def test_stalled_workspace_issuer_never_holds_up_an_ordinary_push(workspace_push, monkeypatch, burst, devices, offline):
    """A five-notice cloud stall must leave the same owner's normal sender free."""
    from concurrent.futures import ThreadPoolExecutor
    from contextlib import contextmanager
    from time import monotonic
    from storage import device_push_registry
    from vibe import permissions

    w = workspace_push
    key = "remote:alice"
    with w.engine.begin() as conn:
        for index in range(1, devices):
            sub = web_push_service.upsert_subscription(conn, user_key=key, payload={
                "endpoint": f"https://push.example.test/{index}", "keys": {"auth": "test", "p256dh": "key"},
            })
            device_push_registry.attest(conn, sub, "s", remote_access.device_binding(w.config), "alice",
                                        f"phone-{index}", "alice@example.test", "owner")
        scope = _push_session_fixture(conn, scope_native_id="proj", session_id="ordinary", title="test",
                                      now="2026-07-11T00:00:00Z")
        _append_user_prompt(conn, scope_id=scope, session_id="ordinary", user_keys=[key],
                            records=[{**w.claims, "user_key": key, "sub": "alice"}])
        ordinary = _append_result(conn, scope_id=scope, session_id="ordinary")
    ready = threading.Event()
    release = threading.Event()
    calls, held = [], []
    lock = web_push_notifications._owner_delivery_lock
    main = threading.get_ident()

    def stalled(config):
        calls.append(1)
        if len(calls) == burst:
            ready.set()
        release.wait(10)
        if offline:
            raise OSError("issuer down")
        return w.issuer

    @contextmanager
    def measured(owner):
        with lock(owner):
            start = monotonic()
            try:
                yield
            finally:
                if threading.get_ident() != main:
                    held.append(monotonic() - start)

    monkeypatch.setattr(permissions, "get_current_permissions", stalled)
    monkeypatch.setattr(web_push_notifications, "_owner_delivery_lock", measured)
    payloads = [w.notice() for _ in range(burst)]
    with ThreadPoolExecutor(max_workers=burst) as workers:
        notices = [workers.submit(w.send, payload) for payload in payloads]
        try:
            assert ready.wait(5)
            start = monotonic()
            w.send({"message_id": ordinary["id"], "session_id": "ordinary"})
            elapsed = monotonic() - start
            assert elapsed < 3
            assert not held and len(w.sent) == devices
        finally:
            release.set()
        for pending in notices:
            pending.result(timeout=10)
    assert len(calls) == burst
    assert len(held) == (0 if offline else devices * burst)
    assert len(w.sent) == devices * (1 if offline else 1 + burst)
    assert sum(held) < 3
    print(f"notices={burst} devices={devices} ordinary={elapsed:.4f}s max_hold={max(held, default=0):.4f}s total={sum(held):.4f}s")


@pytest.mark.parametrize("slots", [3, 1])
def test_workspace_waiters_leave_pool_free_for_ordinary_completion(workspace_push, monkeypatch, slots):
    """HFR-515: a stalled ordinary send must still be able to record its success."""
    from concurrent.futures import ThreadPoolExecutor
    from contextlib import nullcontext
    from sqlalchemy.pool import QueuePool
    from storage.db import get_cached_sqlite_engine

    w = workspace_push
    key = "remote:alice"
    with w.engine.begin() as conn:
        scope = _push_session_fixture(conn, scope_native_id="proj", session_id="ordinary", title="test",
                                      now="2026-07-11T00:00:00Z")
        _append_user_prompt(conn, scope_id=scope, session_id="ordinary", user_keys=[key],
                            records=[{**w.claims, "user_key": key, "sub": "alice"}])
        ordinary = _append_result(conn, scope_id=scope, session_id="ordinary")
    notices = [w.notice(), w.notice()]
    engine = get_cached_sqlite_engine()
    pool = QueuePool(engine.pool._creator, pool_size=slots, max_overflow=0, timeout=0.5)
    monkeypatch.setattr(engine, "pool", pool)
    started, release = threading.Event(), threading.Event()
    waiting = threading.Barrier(3, timeout=5)
    lock = web_push_notifications._owner_delivery_lock

    def observe(owner):
        if started.is_set():
            waiting.wait()  # Both workspace workers have reached the real lock.
        return lock(owner)

    def send(*, payload, subscription):
        w.sent.append(payload["message_id"])
        if payload["session_id"] == "ordinary":
            started.set()
            assert release.wait(10)

    monkeypatch.setattr(web_push_notifications, "_owner_delivery_lock", observe)
    monkeypatch.setattr("core.web_push.send_web_push", send)
    try:
        with ThreadPoolExecutor(max_workers=3) as workers:
            first = workers.submit(w.send, {"session_id": "ordinary", "message_id": ordinary["id"]})
            try:
                if not started.wait(5):
                    first.result(timeout=1)  # Surface an early checkout failure.
                    pytest.fail("ordinary push never reached the provider")
                pending = [workers.submit(w.send, notice) for notice in notices]
                waiting.wait()
                # Two waiters plus an unrelated reader used to pin all three slots.
                # With just one slot even a nested preferences read would time out.
                with engine.connect() if slots == 3 else nullcontext():
                    release.set()
                    first.result(timeout=4)
            finally:
                release.set()
            for future in pending:
                future.result(timeout=5)
        assert w.sent[0] == ordinary["id"]
        assert sorted(w.sent[1:]) == sorted(notice["message_id"] for notice in notices)
        attempts = web_push_notifications.recent_delivery_dispositions()
        assert {a["message_id"] for a in attempts if a["disposition"] == "sent"} >= set(w.sent)
        assert pool.checkedout() == 0
    finally:
        pool.dispose()


def test_workspace_local_grant_does_not_follow_pairing(workspace_push, monkeypatch):
    """Local cutover can independently allow host delivery; this route still requires UNBOUND."""
    from contextlib import contextmanager
    from core.services.settings import default_config

    w = workspace_push
    default_config().save()
    lock = web_push_notifications._owner_delivery_lock

    @contextmanager
    def pair(key):
        with lock(key):
            w.config.save()
            yield

    monkeypatch.setattr(web_push_notifications, "_owner_delivery_lock", pair)
    monkeypatch.setattr(web_push_notifications, "may_dispatch", lambda *_: True)
    w.send(w.notice())
    assert not w.sent
    assert web_push_notifications.recent_delivery_dispositions()[0]["reason"] == "workspace_binding_changed"


def test_workspace_expired_issuer_answer_skips_late_device(workspace_push, monkeypatch):
    """A slow earlier endpoint must not extend a single issuer answer indefinitely."""
    from types import SimpleNamespace
    from storage import device_push_registry

    w = workspace_push
    with w.engine.begin() as conn:
        other = web_push_service.upsert_subscription(conn, user_key="remote:alice", payload={
            "endpoint": "https://push.example.test/other", "keys": {"auth": "test", "p256dh": "key"},
        })
        device_push_registry.attest(conn, other, "s", remote_access.device_binding(w.config), "alice", "other",
                                    "alice@example.test", "owner")
    monkeypatch.setattr(web_push_notifications, "time", SimpleNamespace(monotonic=lambda: 16.0 * len(w.sent)))
    w.send(w.notice())
    assert len(w.sent) == 1
    assert web_push_notifications.recent_delivery_dispositions()[0]["reason"] == "workspace_issuer_expired"


def test_workspace_native_delivery_does_not_schedule_a_blocking_badge(workspace_push, monkeypatch):
    """The issuer-stall case misses a second relay trip after a native badge changes."""
    from concurrent.futures import ThreadPoolExecutor
    from time import monotonic
    from storage.models import web_push_subscriptions

    w = workspace_push
    endpoint = f"https://avibe.bot/api/push/apns/{'D' * 43}"
    with w.engine.begin() as conn:
        conn.execute(web_push_subscriptions.update().where(web_push_subscriptions.c.id == w.sub["id"]).values(
            endpoint=endpoint))
        scope = _push_session_fixture(conn, scope_native_id="proj", session_id="ordinary", title="test",
                                      now="2026-07-11T00:00:00Z")
        _append_user_prompt(conn, scope_id=scope, session_id="ordinary", user_keys=["remote:alice"],
                            records=[{**w.claims, "user_key": "remote:alice", "sub": "alice"}])
    workspace = w.notice()
    ready, release, badge_started = threading.Event(), threading.Event(), threading.Event()
    ordinary = {}

    def notify(*, subscription, payload):
        assert subscription["endpoint"] == endpoint
        w.sent.append(payload)
        if payload["session_id"] == w.sid:
            # Change the badge while the native push is in flight, so a
            # follow-up reconciliation would actually hit the relay.
            with w.engine.begin() as conn:
                reply = _append_result(conn, scope_id=scope, session_id="ordinary")
                ordinary.update(session_id="ordinary", message_id=reply["id"])

    def stalled_badge(**kwargs):
        badge_started.set()
        ready.set()
        release.wait(9)

    # Run any scheduled reconciliation immediately; its real sender takes the
    # same lock as the ordinary push. No timing race with a debounce timer.
    monkeypatch.setattr(web_push_notifications, "schedule_badge_reconciliation",
                        web_push_notifications._reconcile_badge_for_owner)
    monkeypatch.setattr("core.web_push.send_badge_update", stalled_badge)
    monkeypatch.setattr("core.web_push.send_web_push", notify)
    with ThreadPoolExecutor(max_workers=2) as workers:
        first = workers.submit(w.send, workspace)
        first.add_done_callback(lambda _: ready.set())
        try:
            assert ready.wait(5) and ordinary
            start = monotonic()
            workers.submit(w.send, ordinary).result(timeout=3)
            elapsed = monotonic() - start
        finally:
            release.set()
        first.result(timeout=5)
    assert len(w.sent) == 2 and w.sent[1]["badge_count"] != w.sent[0]["badge_count"]
    assert elapsed < 3 and not badge_started.is_set()
    print(f"native ordinary={elapsed:.4f}s")


def test_workspace_push_local_only_when_unbound(workspace_push):
    from core.services.settings import default_config

    w = workspace_push
    default_config().save()
    w.send(w.notice(marked=False))
    w.send(w.notice())
    assert [x["subscription"]["user_key"] for x in w.sent] == ["local", "local"]


def test_backend_failure_notify_passes_durable_web_push_gates(monkeypatch, tmp_path):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    ensure_sqlite_state()
    engine = create_sqlite_engine()
    now = "2026-07-11T00:00:00Z"
    with engine.begin() as conn:
        scope_id = upsert_scope(conn, platform="avibe", scope_type="project", native_id="proj_failure", now=now)
        conn.execute(
            agent_sessions.insert().values(
                id="ses_failure",
                scope_id=scope_id,
                agent_backend="codex",
                agent_variant="default",
                session_anchor="ses_failure",
                native_session_id="",
                title="Failure",
                status="active",
                metadata_json="{}",
                created_at=now,
                updated_at=now,
                last_active_at=now,
            )
        )
        messages_service.append(
            conn,
            scope_id=scope_id,
            session_id="ses_failure",
            platform="avibe",
            author="user",
            source="user",
            metadata={"_web_push_user_key": "remote:user-a"},
            message_type="user",
            text="Please finish",
        )
        failure = messages_service.append(
            conn,
            scope_id=scope_id,
            session_id="ses_failure",
            platform="avibe",
            author="agent",
            source="agent",
            metadata={"event": "backend_failure", "failure_id": "failure_1"},
            message_type="notify",
            text="Codex backend failed",
        )
        ordinary_notify = messages_service.append(
            conn,
            scope_id=scope_id,
            session_id="ses_failure",
            platform="avibe",
            author="agent",
            source="agent",
            message_type="notify",
            text="Still working",
        )

        # A new workspace notice counts as unread, so it is gated on being read like a reply.
        from storage.agent_session_rows import resolve_workspace_notice_session

        notice_session = resolve_workspace_notice_session(conn)
        workspace_notice = messages_service.append(
            conn,
            scope_id=None,
            session_id=notice_session,
            platform="avibe",
            author="agent",
            source="agent",
            metadata={"event": "backend_failure", "failure_id": "failure_2"},
            message_type="notify",
            text="A background task failed",
        )

    with engine.connect() as conn:
        assert web_push_notifications._message_still_unread(conn, failure["id"]) is True
        assert web_push_notifications._web_push_user_keys_for_message(conn, failure["id"]) == ["remote:user-a"]
        assert web_push_notifications._message_still_unread(conn, ordinary_notify["id"]) is False
        assert web_push_notifications._web_push_user_keys_for_message(conn, ordinary_notify["id"]) == []
        assert web_push_notifications._message_still_unread(conn, workspace_notice["id"]) is True
    with engine.begin() as conn:
        messages_service.mark_session_read(conn, notice_session)
        # Read before the push delay ran out: not pushed, as a read reply would not be.
        assert web_push_notifications._message_still_unread(conn, workspace_notice["id"]) is False
        # An ordinary Session's failure notice stays ungated, read or not.
        messages_service.mark_session_read(conn, "ses_failure")
        assert web_push_notifications._message_still_unread(conn, failure["id"]) is True
    engine.dispose()


@pytest.mark.parametrize("maintenance", ["none", "vacuum", "batch-rebuild"])
@pytest.mark.parametrize(
    "later_prompt_at",
    ["2026-08-04T00:00:04.000000Z", "2026-08-04T00:00:02.500000Z"],
    ids=["forward-clock", "backdated-later-prompt"],
)
def test_web_push_owner_uses_transcript_acceptance_order(monkeypatch, tmp_path, later_prompt_at, maintenance):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    message_ids = iter(["msg_z_before", "msg_m_result", "msg_a_after"])
    monkeypatch.setattr(messages_service, "_new_message_id", lambda: next(message_ids))
    ensure_sqlite_state()
    engine = create_sqlite_engine()
    with engine.begin() as conn:
        scope_id = upsert_scope(
            conn,
            platform="avibe",
            scope_type="project",
            native_id="proj_acceptance_owner",
            now="2026-08-04T00:00:00.000000Z",
        )
        conn.execute(
            agent_sessions.insert().values(
                id="ses_acceptance_owner",
                scope_id=scope_id,
                agent_backend="codex",
                agent_variant="default",
                session_anchor="ses_acceptance_owner",
                native_session_id="",
                title="Acceptance owner",
                status="active",
                metadata_json="{}",
                created_at="2026-08-04T00:00:00.000000Z",
                updated_at="2026-08-04T00:00:00.000000Z",
                last_active_at="2026-08-04T00:00:00.000000Z",
            )
        )
        before = messages_service.append(
            conn,
            scope_id=scope_id,
            session_id="ses_acceptance_owner",
            platform="avibe",
            author="user",
            source="user",
            metadata={"_web_push_user_key": "remote:before"},
            message_type="user",
            text="accepted before result",
        )
        result = messages_service.append(
            conn,
            scope_id=scope_id,
            session_id="ses_acceptance_owner",
            platform="avibe",
            author="agent",
            source="agent",
            message_type="result",
            text="done",
        )
        # Deferred inputs are materialized in messages only on acceptance, so
        # this later prompt must be inserted after the result even if its
        # submission timestamp (or a stepped wall clock) precedes the result.
        after = messages_service.append(
            conn,
            scope_id=scope_id,
            session_id="ses_acceptance_owner",
            platform="avibe",
            author="user",
            source="user",
            metadata={"_web_push_user_key": "remote:after"},
            message_type="user",
            text="accepted after result",
        )
        conn.execute(
            messages.update()
            .where(messages.c.id == before["id"])
            .values(
                created_at="2026-08-04T00:00:01.000000Z",
                delivered_at="2026-08-04T00:00:02.000000Z",
            )
        )
        conn.execute(
            messages.update()
            .where(messages.c.id == after["id"])
            .values(
                created_at="2026-08-04T00:00:02.000000Z",
                delivered_at=later_prompt_at,
            )
        )
        conn.execute(
            messages.update()
            .where(messages.c.id == result["id"])
            .values(created_at="2026-08-04T00:00:03.000000Z")
        )

    # The rowid is private to this query, not a persisted reference. Check its
    # relative order through the maintenance operations that can renumber it,
    # using message IDs whose lexical order is opposite to insertion order.
    if maintenance == "vacuum":
        with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
            conn.exec_driver_sql("VACUUM")
    elif maintenance == "batch-rebuild":
        from alembic.migration import MigrationContext
        from alembic.operations import Operations
        from sqlalchemy import Column, Integer

        with engine.begin() as conn:
            operations = Operations(MigrationContext.configure(conn))
            with operations.batch_alter_table("messages", recreate="always") as batch:
                batch.add_column(Column("test_copy_marker", Integer, nullable=True))

    with engine.connect() as conn:
        assert web_push_notifications._web_push_user_keys_for_message(
            conn,
            result["id"],
        ) == ["remote:before"]
    engine.dispose()


def test_send_to_enabled_subscriptions_waits_then_sends_to_owner_devices(monkeypatch, tmp_path):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    _paired_revision_config(41, instance_kind="personal")
    ensure_sqlite_state()
    engine = create_sqlite_engine()
    now = "2026-06-04T00:00:00Z"
    with engine.begin() as conn:
        scope_id = upsert_scope(conn, platform="avibe", scope_type="project", native_id="proj_x", now=now)
        conn.execute(
            agent_sessions.insert().values(
                id="ses_push",
                scope_id=scope_id,
                agent_backend="claude",
                agent_variant="default",
                session_anchor="ses_push",
                native_session_id="",
                title="Push",
                status="active",
                metadata_json="{}",
                created_at=now,
                updated_at=now,
                last_active_at=now,
            )
        )
        message = messages_service.append(
            conn,
            scope_id=scope_id,
            session_id="ses_push",
            platform="avibe",
            author="user",
            source="user",
            author_id="remote:user-a",
            metadata={
                "_web_push_user_key": "remote:user-a",
                "_web_push_authorization_contexts": [
                    _owner_record("remote:user-a")
                ],
            },
            message_type="user",
            text="Please finish",
        )
        message = messages_service.append(
            conn,
            scope_id=scope_id,
            session_id="ses_push",
            platform="avibe",
            author="agent",
            source="agent",
            message_type="result",
            text="Done",
        )
        web_push_service.upsert_subscription(
            conn,
            user_key="remote:user-a",
            payload={
                "endpoint": "https://push.example.test/a",
                "keys": {"p256dh": "a-key", "auth": "a-auth"},
            },
        )
        web_push_service.upsert_subscription(
            conn,
            user_key="remote:user-b",
            payload={
                "endpoint": "https://push.example.test/b",
                "keys": {"p256dh": "b-key", "auth": "b-auth"},
            },
        )

    sleeps = []
    sends = []
    monkeypatch.setattr(web_push_notifications.time, "sleep", lambda seconds: sleeps.append(seconds))
    monkeypatch.setattr(
        "core.web_push.send_web_push",
        lambda *, subscription, payload: sends.append((subscription, payload)),
    )

    web_push_notifications._send_to_enabled_subscriptions(
        {"title": "Push", "body": "Done", "session_id": "ses_push", "message_id": message["id"]}
    )

    assert sleeps == [3.0]
    assert [send[0]["endpoint"] for send in sends] == [
        "https://push.example.test/a",
    ]

    with engine.begin() as conn:
        expired_message = messages_service.append(
            conn,
            scope_id=scope_id,
            session_id="ses_push",
            platform="avibe",
            author="agent",
            source="agent",
            message_type="result",
            text="Done later",
        )
    issued_at = int(web_push_notifications.time.time())
    monkeypatch.setattr(
        web_push_notifications.time,
        "time",
        lambda: issued_at + remote_access.SESSION_AUTHORIZATION_REFRESH_SECONDS,
    )
    web_push_notifications._send_to_enabled_subscriptions(
        {
            "title": "Push",
            "body": "Done later",
            "session_id": "ses_push",
            "message_id": expired_message["id"],
        }
    )
    # The persisted Personal prompt snapshot aging past the interactive
    # authorization refresh cutoff must not silently drop the recipient: the
    # PWA subscription is durable state (#1434).
    assert [send[0]["endpoint"] for send in sends] == [
        "https://push.example.test/a",
        "https://push.example.test/a",
    ]
    with engine.connect() as conn:
        assert web_push_service.get_last_successful_badge(
            conn,
            endpoint="https://push.example.test/a",
        ) == sends[-1][1]["badge_count"]
    recent = web_push_notifications.recent_delivery_dispositions()
    assert [entry["disposition"] for entry in recent] == [
        web_push_notifications.WEB_PUSH_DISPOSITION_SENT,
        web_push_notifications.WEB_PUSH_DISPOSITION_SENT,
    ]


def test_send_to_enabled_subscriptions_rejects_stale_instance_authorization_revision(
    monkeypatch,
    tmp_path,
):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    config = _paired_revision_config(41, instance_kind="organization")
    ensure_sqlite_state()
    engine = create_sqlite_engine()
    now = "2026-08-04T00:00:00Z"
    authorization_record = web_push_notifications.web_push_authorization_context_record(
        "remote:user-a",
        AuthorizationContext(
            instance_role="member",
            subject="user-a",
            email="member@example.com",
            instance_access_source="email",
            # Claims issued well before the interactive refresh cutoff: claim
            # age alone must not drop the recipient on an Organization instance
            # either; only a confirmed revision change may.
            claims_issued_at=int(web_push_notifications.time.time())
            - remote_access.SESSION_AUTHORIZATION_REFRESH_SECONDS
            - 3600,
            authorization_revision=41,
            instance_id="inst-push",
            is_remote=True,
        ),
    )
    assert authorization_record is not None
    assert authorization_record["vibe_instance_authorization_revision"] == 41

    with engine.begin() as conn:
        scope_id = upsert_scope(
            conn,
            platform="avibe",
            scope_type="project",
            native_id="proj_push_revision",
            now=now,
        )
        conn.execute(
            agent_sessions.insert().values(
                id="ses_push_revision",
                scope_id=scope_id,
                agent_backend="codex",
                agent_variant="default",
                session_anchor="ses_push_revision",
                native_session_id="",
                title="Revision Push",
                status="active",
                metadata_json="{}",
                created_at=now,
                updated_at=now,
                last_active_at=now,
            )
        )
        messages_service.append(
            conn,
            scope_id=scope_id,
            session_id="ses_push_revision",
            platform="avibe",
            author="user",
            source="user",
            author_id="remote:user-a",
            metadata={
                "_web_push_user_key": "remote:user-a",
                "_web_push_authorization_contexts": [authorization_record],
            },
            message_type="user",
            text="Please finish",
        )
        first_result = messages_service.append(
            conn,
            scope_id=scope_id,
            session_id="ses_push_revision",
            platform="avibe",
            author="agent",
            source="agent",
            message_type="result",
            text="Done before revocation",
        )
        web_push_service.upsert_subscription(
            conn,
            user_key="remote:user-a",
            payload={
                "endpoint": "https://push.example.test/revision",
                "keys": {"p256dh": "revision-key", "auth": "revision-auth"},
            },
        )

    sends = []
    monkeypatch.setattr(web_push_notifications.time, "sleep", lambda _seconds: None)
    monkeypatch.setattr(
        "core.web_push.send_web_push",
        lambda *, subscription, payload: sends.append((subscription, payload)),
    )
    web_push_notifications._send_to_enabled_subscriptions(
        {
            "title": "Revision Push",
            "body": "Done before revocation",
            "session_id": "ses_push_revision",
            "message_id": first_result["id"],
        }
    )
    assert len(sends) == 1

    remote_access._replace_authorization_revision(config, 42)
    with engine.begin() as conn:
        stale_result = messages_service.append(
            conn,
            scope_id=scope_id,
            session_id="ses_push_revision",
            platform="avibe",
            author="agent",
            source="agent",
            message_type="result",
            text="Done after revocation",
        )
    web_push_notifications._send_to_enabled_subscriptions(
        {
            "title": "Revision Push",
            "body": "Done after revocation",
            "session_id": "ses_push_revision",
            "message_id": stale_result["id"],
        }
    )

    # A confirmed authorization change (fresh revision differs from the signed
    # one) stops protected delivery for the Organization policy.
    assert len(sends) == 1
    recent = web_push_notifications.recent_delivery_dispositions()
    assert recent[0]["disposition"] == web_push_notifications.WEB_PUSH_DISPOSITION_REVOKED
    assert recent[0]["owners"]["remote:user-a"]["policy"] == "organization"
    engine.dispose()


@pytest.mark.parametrize(
    "second_result_at",
    [
        "2026-08-04T00:00:00.020000Z",
        "2026-08-04T00:00:00.000000Z",
        "2026-08-03T23:59:59.900000Z",
    ],
    ids=["forward-clock", "tied-clock", "backward-clock"],
)
def test_personal_policy_ignores_revision_state_and_refresh_cutoff(monkeypatch, tmp_path, second_result_at):
    """The Personal instance owner does not depend on revision freshness."""

    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    config = _paired_revision_config(41, instance_kind="personal")
    ensure_sqlite_state()
    engine = create_sqlite_engine()
    now = "2026-08-04T00:00:00Z"
    authorization_record = _owner_record(
        "remote:user-a",
        claims_age_seconds=remote_access.SESSION_AUTHORIZATION_REFRESH_SECONDS + 3600,
        authorization_revision=41,
        instance_kind="personal",
    )
    message_times = iter([now, "2026-08-04T00:00:00.010000Z", second_result_at])
    monkeypatch.setattr(messages_service, "_utc_now_iso", lambda: next(message_times))

    with engine.begin() as conn:
        scope_id = upsert_scope(
            conn,
            platform="avibe",
            scope_type="project",
            native_id="proj_push_personal",
            now=now,
        )
        conn.execute(
            agent_sessions.insert().values(
                id="ses_push_personal",
                scope_id=scope_id,
                agent_backend="codex",
                agent_variant="default",
                session_anchor="ses_push_personal",
                native_session_id="",
                title="Personal Push",
                status="active",
                metadata_json="{}",
                created_at=now,
                updated_at=now,
                last_active_at=now,
            )
        )
        messages_service.append(
            conn,
            scope_id=scope_id,
            session_id="ses_push_personal",
            platform="avibe",
            author="user",
            source="user",
            author_id="remote:user-a",
            metadata={
                "_web_push_user_key": "remote:user-a",
                "_web_push_authorization_contexts": [authorization_record],
            },
            message_type="user",
            text="Please finish",
        )
        web_push_service.upsert_subscription(
            conn,
            user_key="remote:user-a",
            payload={
                "endpoint": "https://push.example.test/personal",
                "keys": {"p256dh": "personal-key", "auth": "personal-auth"},
            },
        )

    sends = []
    monkeypatch.setattr(web_push_notifications.time, "sleep", lambda _seconds: None)
    monkeypatch.setattr(
        "core.web_push.send_web_push",
        lambda *, subscription, payload: sends.append((subscription, payload)),
    )

    def _result_message() -> str:
        with engine.begin() as conn:
            row = messages_service.append(
                conn,
                scope_id=scope_id,
                session_id="ses_push_personal",
                platform="avibe",
                author="agent",
                source="agent",
                message_type="result",
                text="Done",
            )
        return row["id"]

    first_message = _result_message()
    web_push_notifications._send_to_enabled_subscriptions(
        {"title": "Personal Push", "body": "Done", "session_id": "ses_push_personal", "message_id": first_message}
    )
    assert len(sends) == 1

    # An instance-wide revision bump must not strand the Personal instance owner.
    remote_access._replace_authorization_revision(config, 42)
    second_message = _result_message()
    web_push_notifications._send_to_enabled_subscriptions(
        {"title": "Personal Push", "body": "Done again", "session_id": "ses_push_personal", "message_id": second_message}
    )
    assert len(sends) == 2, web_push_notifications.recent_delivery_dispositions()
    recent = web_push_notifications.recent_delivery_dispositions()
    assert all(
        entry["disposition"] == web_push_notifications.WEB_PUSH_DISPOSITION_SENT
        for entry in recent
    )
    assert all(
        entry["owners"]["remote:user-a"]["policy"] == "personal" for entry in recent
    )
    engine.dispose()


def test_unknown_instance_kind_selects_policy_from_record_claim_shape(monkeypatch, tmp_path):
    """Legacy pairings without a known kind fall back to the record's claims."""

    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    config = _paired_revision_config(41)
    ensure_sqlite_state()
    engine = create_sqlite_engine()
    now = "2026-08-04T00:00:00Z"
    personal_record = _owner_record("remote:user-personal", authorization_revision=41)
    organization_record = _remote_authorization_record(
        "remote:user-org",
        authorization_revision=41,
        instance_access_source="organization_group",
        organization=True,
    )

    with engine.begin() as conn:
        scope_id = upsert_scope(
            conn,
            platform="avibe",
            scope_type="project",
            native_id="proj_push_unknown_kind",
            now=now,
        )
        for session_id, user_key, record in (
            ("ses_push_unknown_personal", "remote:user-personal", personal_record),
            ("ses_push_unknown_org", "remote:user-org", organization_record),
        ):
            conn.execute(
                agent_sessions.insert().values(
                    id=session_id,
                    scope_id=scope_id,
                    agent_backend="codex",
                    agent_variant="default",
                    session_anchor=session_id,
                    native_session_id="",
                    title=session_id,
                    status="active",
                    metadata_json="{}",
                    created_at=now,
                    updated_at=now,
                    last_active_at=now,
                )
            )
            messages_service.append(
                conn,
                scope_id=scope_id,
                session_id=session_id,
                platform="avibe",
                author="user",
                source="user",
                author_id=user_key,
                metadata={
                    "_web_push_user_key": user_key,
                    "_web_push_authorization_contexts": [record],
                },
                message_type="user",
                text="Please finish",
            )
            web_push_service.upsert_subscription(
                conn,
                user_key=user_key,
                payload={
                    "endpoint": f"https://push.example.test/{user_key}",
                    "keys": {"p256dh": f"{user_key}-p256dh", "auth": f"{user_key}-auth"},
                },
            )

    sends = []
    monkeypatch.setattr(web_push_notifications.time, "sleep", lambda _seconds: None)
    monkeypatch.setattr(
        "core.web_push.send_web_push",
        lambda *, subscription, payload: sends.append((subscription, payload)),
    )

    def _result_message(session_id: str) -> str:
        with engine.begin() as conn:
            row = messages_service.append(
                conn,
                scope_id=scope_id,
                session_id=session_id,
                platform="avibe",
                author="agent",
                source="agent",
                message_type="result",
                text="Done",
            )
        return row["id"]

    personal_message = _result_message("ses_push_unknown_personal")
    web_push_notifications._send_to_enabled_subscriptions(
        {"title": "Unknown kind", "body": "Done", "session_id": "ses_push_unknown_personal", "message_id": personal_message}
    )
    assert len(sends) == 1

    remote_access._replace_authorization_revision(config, 42)

    personal_after = _result_message("ses_push_unknown_personal")
    web_push_notifications._send_to_enabled_subscriptions(
        {"title": "Unknown kind", "body": "Done again", "session_id": "ses_push_unknown_personal", "message_id": personal_after}
    )
    org_after = _result_message("ses_push_unknown_org")
    web_push_notifications._send_to_enabled_subscriptions(
        {"title": "Unknown kind", "body": "Done org", "session_id": "ses_push_unknown_org", "message_id": org_after}
    )

    # The instance owner keeps receiving; the organization-group recipient is
    # blocked by the confirmed revision change.
    assert [send[0]["endpoint"] for send in sends] == [
        "https://push.example.test/remote:user-personal",
        "https://push.example.test/remote:user-personal",
    ]
    recent = web_push_notifications.recent_delivery_dispositions()
    org_entry = next(
        entry
        for entry in recent
        if "remote:user-org" in entry["owners"]
    )
    assert org_entry["disposition"] == web_push_notifications.WEB_PUSH_DISPOSITION_REVOKED
    assert org_entry["owners"]["remote:user-org"]["policy"] == "organization"
    engine.dispose()


def test_member_push_observes_another_process_cut_without_losing_the_owner(workspace_push, monkeypatch):
    import subprocess
    import sys
    from vibe import binding_health

    w = workspace_push
    with w.engine.begin() as conn:
        scope = _push_session_fixture(conn, scope_native_id='proj', session_id='outside', title='test',
                                      now='2026-07-11T00:00:00Z')
        keys = ['remote:alice', 'remote:bob']
        records = [_remote_authorization_record(key, instance_role=role, instance_access_source=source,
                                                instance_kind='personal', authorization_revision=41)
                   for key, role, source in zip(keys, ['owner', 'member'], ['owner', 'email'])]
        _append_user_prompt(conn, scope_id=scope, session_id='outside', user_keys=keys, records=records)

    def reply():
        with w.engine.begin() as conn:
            result = _append_result(conn, scope_id=scope, session_id='outside')
        w.sent.clear()
        w.send({'session_id': 'outside', 'message_id': result['id']})
        return {item['subscription']['user_key'] for item in w.sent}

    assert reply() == set(keys)  # Warm the controller's revision cache.
    before = binding_health.before_question()
    subprocess.run([sys.executable, '-c', '''
from config.v2_config import V2Config
from vibe import binding_health as health
health.observe_answer(V2Config.load(), health.before_question(), ending=True)
'''], check=True, timeout=15)
    assert reply() == {'remote:alice'}
    # A retry, ACL mutation, sign-in/refresh and late scheduled 200 all leave the cut intact.
    monkeypatch.setattr(remote_access, '_device_json_request', lambda *_: {'authorization_revision': 41})
    assert remote_access.sync_authorization_revision_once(w.config)['ok']
    remote_access.acknowledge_authorization_revision(w.config, 41)
    remote_access._replace_authorization_revision(w.config, 41)
    binding_health.observe_answer(w.config, before, ending=False)
    assert remote_access.current_authorization_revision(w.config) == 41
    assert reply() == {'remote:alice'}
    binding_health.observe_answer(w.config, binding_health.before_question(), ending=False)
    assert reply() == set(keys)

    # Selection can precede delivery by a slow endpoint or registry check.
    dispatch = web_push_notifications.may_dispatch

    def cut_before_handoff(engine, subscription):
        allowed = dispatch(engine, subscription)
        if subscription['user_key'] == 'remote:bob':
            binding_health.observe_answer(w.config, binding_health.before_question(), ending=True)
        return allowed

    from vibe import binding_cut
    monkeypatch.setattr(binding_cut, 'latest', None)
    monkeypatch.setattr(web_push_notifications, 'may_dispatch', cut_before_handoff)
    assert reply() == {'remote:alice'}
    assert binding_health.member_push_held(w.config)


def _push_session_fixture(conn, *, scope_native_id: str, session_id: str, title: str, now: str):
    from storage.settings_service import upsert_scope as _upsert_scope

    scope_id = _upsert_scope(
        conn,
        platform="avibe",
        scope_type="project",
        native_id=scope_native_id,
        now=now,
    )
    conn.execute(
        agent_sessions.insert().values(
            id=session_id,
            scope_id=scope_id,
            agent_backend="codex",
            agent_variant="default",
            session_anchor=session_id,
            native_session_id="",
            title=title,
            status="active",
            metadata_json="{}",
            created_at=now,
            updated_at=now,
            last_active_at=now,
        )
    )
    return scope_id


def _append_user_prompt(conn, *, scope_id: str, session_id: str, user_keys, records, now=None):
    metadata: dict = {}
    if len(user_keys) == 1:
        metadata["_web_push_user_key"] = user_keys[0]
    else:
        metadata["_web_push_user_keys"] = list(user_keys)
    metadata["_web_push_authorization_contexts"] = records
    return messages_service.append(
        conn,
        scope_id=scope_id,
        session_id=session_id,
        platform="avibe",
        author="user",
        source="user",
        author_id=user_keys[0],
        metadata=metadata,
        message_type="user",
        text="Please finish",
    )


def _append_result(conn, *, scope_id: str, session_id: str, text: str = "Done"):
    return messages_service.append(
        conn,
        scope_id=scope_id,
        session_id=session_id,
        platform="avibe",
        author="agent",
        source="agent",
        message_type="result",
        text=text,
    )


def _upsert_subscriptions(conn, *user_keys: str):
    for user_key in user_keys:
        web_push_service.upsert_subscription(
            conn,
            user_key=user_key,
            payload={
                "endpoint": f"https://push.example.test/{user_key}",
                "keys": {"p256dh": f"{user_key}-p256dh", "auth": f"{user_key}-auth"},
            },
        )


@pytest.mark.parametrize("signed", [True, False])
def test_personal_owner_push_offline_never_consults_revision(workspace_push, monkeypatch, signed):
    """An old prompt must still reach both owner devices without even a watermark lookup."""
    w = workspace_push
    key = "remote:alice"
    native = f"https://avibe.bot/api/push/apns/{'A' * 43}"
    record = _owner_record(
        key, instance_kind="personal", claims_age_seconds=13 * 3600, authorization_revision=41 if signed else None,
    )
    with w.engine.begin() as conn:
        web_push_service.upsert_subscription(conn, user_key=key, payload={
            "endpoint": native, "keys": {"auth": "test", "p256dh": "key"},
        })
        scope = _push_session_fixture(conn, scope_native_id="proj", session_id="ordinary", title="test",
                                      now="2026-07-11T00:00:00Z")
        _append_user_prompt(conn, scope_id=scope, session_id="ordinary", user_keys=[key], records=[record])
        reply = _append_result(conn, scope_id=scope, session_id="ordinary")

    watermark = Mock(return_value=None)
    sync = Mock(side_effect=OSError("offline"))
    monkeypatch.setattr(remote_access, "current_authorization_revision", watermark)
    monkeypatch.setattr(remote_access, "sync_authorization_revision_once", sync)
    assert w.send({"session_id": "ordinary", "message_id": reply["id"]})
    assert {item["subscription"]["endpoint"] for item in w.sent} == {w.sub["endpoint"], native}
    status = web_push_notifications.evaluate_delivery_authorization_for_context(key, context_from_session_payload(record))
    assert status["authorized"] and "revision_state" not in status
    sync.assert_not_called()
    watermark.assert_not_called()


@pytest.mark.parametrize(
    "role, source",
    [
        ("member", "email"),
        ("viewer", "email"),
        ("member", "email_domain"),
        ("viewer", "public_instance"),
        ("owner", "email"),
        ("member", "owner"),
    ],
)
def test_personal_guest_push_requires_current_revision(workspace_push, monkeypatch, role, source):
    """A different prompt can restore delivery; a newer revision cannot restore an old prompt."""
    w = workspace_push
    key = "remote:bob"
    with w.engine.begin() as conn:
        scope = _push_session_fixture(conn, scope_native_id="proj", session_id="ordinary", title="test",
                                      now="2026-07-11T00:00:00Z")
        (subscription,) = web_push_service.list_enabled(conn, user_key=key)

    def prompt(revision):
        record = _remote_authorization_record(
            key, instance_role=role, instance_access_source=source, instance_kind="personal",
            authorization_revision=revision,
        )
        with w.engine.begin() as conn:
            _append_user_prompt(conn, scope_id=scope, session_id="ordinary", user_keys=[key], records=[record])
        return context_from_session_payload(record)

    def reply(disposition):
        with w.engine.begin() as conn:
            result = _append_result(conn, scope_id=scope, session_id="ordinary")
        w.send({"session_id": "ordinary", "message_id": result["id"]})
        attempt = web_push_notifications.recent_delivery_dispositions(key)[0]
        assert attempt["message_id"] == result["id"]
        assert attempt["owners"][key]["disposition"] == disposition
        assert attempt["owners"][key]["policy"] == "personal"
        with w.engine.connect() as conn:
            (enabled,) = web_push_service.list_enabled(conn, user_key=key)
            assert enabled["id"] == subscription["id"]
        return result["id"]

    original = prompt(41)
    first = reply("sent")
    remote_access._replace_authorization_revision(w.config, 42)
    skipped = reply("revoked")
    status = web_push_notifications.evaluate_delivery_authorization_for_context(key, original)
    assert status["policy"] == "personal" and status["revision_state"] == "mismatch"
    assert status["disposition"] == "revoked"

    with monkeypatch.context() as offline:
        sync = Mock(side_effect=OSError("offline"))
        offline.setattr(remote_access, "current_authorization_revision", lambda *a, **kw: None)
        offline.setattr(remote_access, "sync_authorization_revision_once", sync)
        reply("revision_unavailable")
        sync.assert_called_once()
        status = web_push_notifications.evaluate_delivery_authorization_for_context(key, original)
        assert status["revision_state"] == "unavailable" and not status["authorized"]
        sync.assert_called_once()

    prompt(None)
    reply("authorization_refresh_required")
    remote_access._replace_authorization_revision(w.config, 43)
    prompt(43)
    last = reply("sent")
    assert not w.send({"session_id": "ordinary", "message_id": skipped})
    assert [(item["subscription"]["id"], item["payload"]["message_id"]) for item in w.sent] == [
        (subscription["id"], first), (subscription["id"], last),
    ]


def test_snapshot_from_previous_paired_instance_is_rejected(monkeypatch, tmp_path):
    """Re-pairing must not let the previous instance's snapshots deliver here."""

    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    # Paired as a Personal instance "inst-push"; the persisted snapshot was
    # minted by a DIFFERENT instance ("inst-previous").
    _paired_revision_config(41, instance_kind="personal")
    ensure_sqlite_state()
    engine = create_sqlite_engine()
    now = "2026-08-14T00:00:00Z"
    stale_instance_record = _owner_record("remote:user-a", instance_id="inst-previous")
    assert stale_instance_record["vibe_instance_id"] == "inst-previous"

    with engine.begin() as conn:
        scope_id = _push_session_fixture(
            conn,
            scope_native_id="proj_push_repaired",
            session_id="ses_push_repaired",
            title="Re-paired Push",
            now=now,
        )
        _append_user_prompt(
            conn,
            scope_id=scope_id,
            session_id="ses_push_repaired",
            user_keys=["remote:user-a"],
            records=[stale_instance_record],
        )
        message = _append_result(conn, scope_id=scope_id, session_id="ses_push_repaired")
        _upsert_subscriptions(conn, "remote:user-a")

    sends = []
    monkeypatch.setattr(web_push_notifications.time, "sleep", lambda _seconds: None)
    monkeypatch.setattr(
        "core.web_push.send_web_push",
        lambda *, subscription, payload: sends.append((subscription, payload)),
    )

    web_push_notifications._send_to_enabled_subscriptions(
        {
            "title": "Re-paired Push",
            "body": "Done",
            "session_id": "ses_push_repaired",
            "message_id": message["id"],
        }
    )

    assert sends == []
    recent = web_push_notifications.recent_delivery_dispositions()
    assert recent[0]["disposition"] == web_push_notifications.WEB_PUSH_DISPOSITION_REVOKED
    assert recent[0]["owners"]["remote:user-a"]["reason"] == (
        "persisted snapshot was issued for a different paired instance"
    )
    engine.dispose()


def test_in_flight_authorization_sync_wait_recovers_watermark(monkeypatch, tmp_path):
    """An in-flight poller sync is awaited instead of failing the delivery."""

    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    _paired_revision_config(41, instance_kind="organization")
    ensure_sqlite_state()
    engine = create_sqlite_engine()
    now = "2026-08-14T00:00:00Z"
    authorization_record = _remote_authorization_record(
        "remote:user-a",
        authorization_revision=41,
    )

    with engine.begin() as conn:
        scope_id = _push_session_fixture(
            conn,
            scope_native_id="proj_push_inflight_sync",
            session_id="ses_push_inflight_sync",
            title="In-flight Sync",
            now=now,
        )
        _append_user_prompt(
            conn,
            scope_id=scope_id,
            session_id="ses_push_inflight_sync",
            user_keys=["remote:user-a"],
            records=[authorization_record],
        )
        message = _append_result(conn, scope_id=scope_id, session_id="ses_push_inflight_sync")
        _upsert_subscriptions(conn, "remote:user-a")

    watermark_reads = []

    def _current_revision(config, *, now=None):
        watermark_reads.append(now)
        # First read (resolver pre-check) sees the stale watermark; the
        # in-flight poller refresh lands right after.
        return 41 if len(watermark_reads) > 1 else None

    monkeypatch.setattr(remote_access, "current_authorization_revision", _current_revision)
    sync_calls = []
    monkeypatch.setattr(
        remote_access,
        "sync_authorization_revision_once",
        lambda config=None, **kwargs: sync_calls.append(config)
        or {"ok": False, "error": "authorization_revision_sync_in_progress"},
    )

    sends = []
    monkeypatch.setattr(web_push_notifications.time, "sleep", lambda _seconds: None)
    monkeypatch.setattr(
        "core.web_push.send_web_push",
        lambda *, subscription, payload: sends.append((subscription, payload)),
    )

    web_push_notifications._send_to_enabled_subscriptions(
        {
            "title": "In-flight Sync",
            "body": "Done",
            "session_id": "ses_push_inflight_sync",
            "message_id": message["id"],
        }
    )

    assert len(sync_calls) == 1
    assert [send[0]["endpoint"] for send in sends] == ["https://push.example.test/remote:user-a"]
    recent = web_push_notifications.recent_delivery_dispositions()
    assert recent[0]["disposition"] == web_push_notifications.WEB_PUSH_DISPOSITION_SENT
    engine.dispose()


def test_merged_delivery_reports_provider_failure_per_owner(monkeypatch, tmp_path):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    _paired_revision_config(41, instance_kind="personal")
    ensure_sqlite_state()
    engine = create_sqlite_engine()
    now = "2026-08-14T00:00:00Z"

    with engine.begin() as conn:
        scope_id = _push_session_fixture(
            conn,
            scope_native_id="proj_push_partial_failure",
            session_id="ses_push_partial_failure",
            title="Partial Failure",
            now=now,
        )
        _append_user_prompt(
            conn,
            scope_id=scope_id,
            session_id="ses_push_partial_failure",
            user_keys=["remote:user-a", "remote:user-b"],
            records=[
                _owner_record("remote:user-a"),
                _remote_authorization_record("remote:user-b", authorization_revision=41),
            ],
        )
        message = _append_result(conn, scope_id=scope_id, session_id="ses_push_partial_failure")
        _upsert_subscriptions(conn, "remote:user-a", "remote:user-b")

    pool = _guard_push_pool(monkeypatch)

    def _send(*, subscription, payload):
        if pool.checkedout():
            pytest.fail("provider called with a push connection")
        if subscription["endpoint"].endswith("remote:user-b"):
            raise RuntimeError("push provider rejected endpoint")

    monkeypatch.setattr(web_push_notifications.time, "sleep", lambda _seconds: None)
    monkeypatch.setattr("core.web_push.send_web_push", _send)

    web_push_notifications._send_to_enabled_subscriptions(
        {
            "title": "Partial Failure",
            "body": "Done",
            "session_id": "ses_push_partial_failure",
            "message_id": message["id"],
        }
    )

    recent = web_push_notifications.recent_delivery_dispositions()
    assert recent[0]["disposition"] == web_push_notifications.WEB_PUSH_DISPOSITION_SENT
    owners = recent[0]["owners"]
    assert owners["remote:user-a"]["disposition"] == web_push_notifications.WEB_PUSH_DISPOSITION_SENT
    assert owners["remote:user-b"]["disposition"] == web_push_notifications.WEB_PUSH_DISPOSITION_PROVIDER_FAILURE
    engine.dispose()


def test_persisted_ring_survives_delivery_process_restart(monkeypatch, tmp_path):
    """A fresh delivery process hydrates the stored ring instead of truncating it."""

    from core.chat_discovery import get_state_meta, set_state_meta

    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    ensure_sqlite_state()
    engine = create_sqlite_engine()
    now = "2026-08-15T00:00:00Z"
    pre_restart_entry = {
        "at": "2026-08-15T00:00:00Z",
        "message_id": "msg_before_restart",
        "session_id": "ses_push_hydrate",
        "owners": {
            "remote:user-a": {"policy": "personal", "disposition": "sent", "reason": ""}
        },
        "disposition": "sent",
    }
    set_state_meta(
        web_push_notifications._DELIVERY_DISPOSITIONS_STATE_KEY,
        [pre_restart_entry],
    )

    with engine.begin() as conn:
        scope_id = _push_session_fixture(
            conn,
            scope_native_id="proj_push_hydrate",
            session_id="ses_push_hydrate",
            title="Hydrate Push",
            now=now,
        )
        _append_user_prompt(
            conn,
            scope_id=scope_id,
            session_id="ses_push_hydrate",
            user_keys=["remote:user-a"],
            records=[_remote_authorization_record("remote:user-a")],
        )
        message = _append_result(conn, scope_id=scope_id, session_id="ses_push_hydrate")
        _upsert_subscriptions(conn, "remote:user-a")

    sends = []
    monkeypatch.setattr(web_push_notifications.time, "sleep", lambda _seconds: None)
    monkeypatch.setattr(
        "core.web_push.send_web_push",
        lambda *, subscription, payload: sends.append((subscription, payload)),
    )

    web_push_notifications._send_to_enabled_subscriptions(
        {
            "title": "Hydrate Push",
            "body": "Done",
            "session_id": "ses_push_hydrate",
            "message_id": message["id"],
        }
    )

    stored = get_state_meta(web_push_notifications._DELIVERY_DISPOSITIONS_STATE_KEY)
    assert [entry["message_id"] for entry in stored] == [
        "msg_before_restart",
        message["id"],
    ]
    engine.dispose()


def test_merged_owner_without_endpoint_reports_no_subscription(monkeypatch, tmp_path):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    _paired_revision_config(41, instance_kind="personal")
    ensure_sqlite_state()
    engine = create_sqlite_engine()
    now = "2026-08-15T00:00:00Z"

    with engine.begin() as conn:
        scope_id = _push_session_fixture(
            conn,
            scope_native_id="proj_push_owner_no_endpoint",
            session_id="ses_push_owner_no_endpoint",
            title="Owner No Endpoint",
            now=now,
        )
        _append_user_prompt(
            conn,
            scope_id=scope_id,
            session_id="ses_push_owner_no_endpoint",
            user_keys=["remote:user-a", "remote:user-b"],
            records=[
                _owner_record("remote:user-a"),
                _remote_authorization_record("remote:user-b", authorization_revision=41),
            ],
        )
        message = _append_result(conn, scope_id=scope_id, session_id="ses_push_owner_no_endpoint")
        # Only user-a has an enabled subscription.
        _upsert_subscriptions(conn, "remote:user-a")

    sends = []
    monkeypatch.setattr(web_push_notifications.time, "sleep", lambda _seconds: None)
    monkeypatch.setattr(
        "core.web_push.send_web_push",
        lambda *, subscription, payload: sends.append((subscription, payload)),
    )

    web_push_notifications._send_to_enabled_subscriptions(
        {
            "title": "Owner No Endpoint",
            "body": "Done",
            "session_id": "ses_push_owner_no_endpoint",
            "message_id": message["id"],
        }
    )

    assert len(sends) == 1
    recent = web_push_notifications.recent_delivery_dispositions()
    assert recent[0]["disposition"] == web_push_notifications.WEB_PUSH_DISPOSITION_SENT
    owners = recent[0]["owners"]
    assert owners["remote:user-a"]["disposition"] == web_push_notifications.WEB_PUSH_DISPOSITION_SENT
    assert (
        owners["remote:user-b"]["disposition"]
        == web_push_notifications.WEB_PUSH_DISPOSITION_NO_SUBSCRIPTION
    )
    engine.dispose()


def test_read_suppressed_attempt_is_attributed_to_its_owners(monkeypatch, tmp_path):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    ensure_sqlite_state()
    engine = create_sqlite_engine()
    now = "2026-08-15T00:00:00Z"

    with engine.begin() as conn:
        scope_id = _push_session_fixture(
            conn,
            scope_native_id="proj_push_suppressed",
            session_id="ses_push_suppressed",
            title="Suppressed Push",
            now=now,
        )
        _append_user_prompt(
            conn,
            scope_id=scope_id,
            session_id="ses_push_suppressed",
            user_keys=["remote:user-a"],
            records=[_remote_authorization_record("remote:user-a")],
        )
        message = _append_result(conn, scope_id=scope_id, session_id="ses_push_suppressed")
        messages_service.mark_session_read(conn, "ses_push_suppressed", until_message_id=message["id"])
        _upsert_subscriptions(conn, "remote:user-a")

    sends = []
    monkeypatch.setattr(web_push_notifications.time, "sleep", lambda _seconds: None)
    monkeypatch.setattr(
        "core.web_push.send_web_push",
        lambda *, subscription, payload: sends.append((subscription, payload)),
    )

    _guard_push_pool(monkeypatch)
    web_push_notifications._send_to_enabled_subscriptions(
        {
            "title": "Suppressed Push",
            "body": "Done",
            "session_id": "ses_push_suppressed",
            "message_id": message["id"],
        }
    )

    assert sends == []
    scoped = web_push_notifications.recent_delivery_dispositions(user_key="remote:user-a")
    assert len(scoped) == 1
    assert scoped[0]["disposition"] == web_push_notifications.WEB_PUSH_DISPOSITION_SUPPRESSED_READ
    assert (
        scoped[0]["owners"]["remote:user-a"]["disposition"]
        == web_push_notifications.WEB_PUSH_DISPOSITION_SUPPRESSED_READ
    )
    engine.dispose()


def test_unsigned_organization_snapshot_without_config_is_rejected(monkeypatch, tmp_path):
    """Organization delivery needs a signed revision even with no paired config."""

    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    # No `_paired_revision_config`: this AVIBE_HOME has no paired config at all.
    ensure_sqlite_state()
    engine = create_sqlite_engine()
    now = "2026-08-15T00:00:00Z"
    unsigned_record = _remote_authorization_record(
        "remote:user-a",
        instance_access_source="organization_group",
        organization=True,
    )
    assert "vibe_instance_authorization_revision" not in unsigned_record

    with engine.begin() as conn:
        scope_id = _push_session_fixture(
            conn,
            scope_native_id="proj_push_unsigned_no_config",
            session_id="ses_push_unsigned_no_config",
            title="Unsigned No Config",
            now=now,
        )
        _append_user_prompt(
            conn,
            scope_id=scope_id,
            session_id="ses_push_unsigned_no_config",
            user_keys=["remote:user-a"],
            records=[unsigned_record],
        )
        message = _append_result(conn, scope_id=scope_id, session_id="ses_push_unsigned_no_config")
        _upsert_subscriptions(conn, "remote:user-a")

    sends = []
    monkeypatch.setattr(web_push_notifications.time, "sleep", lambda _seconds: None)
    monkeypatch.setattr(
        "core.web_push.send_web_push",
        lambda *, subscription, payload: sends.append((subscription, payload)),
    )

    web_push_notifications._send_to_enabled_subscriptions(
        {
            "title": "Unsigned No Config",
            "body": "Done",
            "session_id": "ses_push_unsigned_no_config",
            "message_id": message["id"],
        }
    )

    assert sends == []
    recent = web_push_notifications.recent_delivery_dispositions()
    assert recent[0]["disposition"] == web_push_notifications.WEB_PUSH_DISPOSITION_CONFIG_UNAVAILABLE
    assert recent[0]["owners"]["remote:user-a"]["policy"] == "organization"
    engine.dispose()


def test_config_read_failure_fails_closed_for_remote_owners(monkeypatch, tmp_path):
    """An unreadable paired config must not authorize any remote snapshot."""

    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    ensure_sqlite_state()
    engine = create_sqlite_engine()
    now = "2026-08-15T00:00:00Z"

    def _broken_load_config():
        raise RuntimeError("config read failed")

    monkeypatch.setattr("core.services.settings.load_config", _broken_load_config)

    with engine.begin() as conn:
        scope_id = _push_session_fixture(
            conn,
            scope_native_id="proj_push_config_failure",
            session_id="ses_push_config_failure",
            title="Config Failure",
            now=now,
        )
        _append_user_prompt(
            conn,
            scope_id=scope_id,
            session_id="ses_push_config_failure",
            user_keys=["remote:user-a"],
            records=[_owner_record("remote:user-a")],
        )
        message = _append_result(conn, scope_id=scope_id, session_id="ses_push_config_failure")
        _upsert_subscriptions(conn, "remote:user-a")

    sends = []
    monkeypatch.setattr(web_push_notifications.time, "sleep", lambda _seconds: None)
    monkeypatch.setattr(
        "core.web_push.send_web_push",
        lambda *, subscription, payload: sends.append((subscription, payload)),
    )

    web_push_notifications._send_to_enabled_subscriptions(
        {
            "title": "Config Failure",
            "body": "Done",
            "session_id": "ses_push_config_failure",
            "message_id": message["id"],
        }
    )

    assert sends == []
    recent = web_push_notifications.recent_delivery_dispositions()
    assert recent[0]["disposition"] == web_push_notifications.WEB_PUSH_DISPOSITION_CONFIG_UNAVAILABLE
    owner = recent[0]["owners"]["remote:user-a"]
    assert owner["disposition"] == web_push_notifications.WEB_PUSH_DISPOSITION_CONFIG_UNAVAILABLE
    engine.dispose()


def test_message_read_during_authorization_retry_is_not_sent(monkeypatch, tmp_path):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    _paired_revision_config(41, instance_kind="organization")
    ensure_sqlite_state()
    engine = create_sqlite_engine()
    now = "2026-08-15T00:00:00Z"

    with engine.begin() as conn:
        scope_id = _push_session_fixture(
            conn,
            scope_native_id="proj_push_read_during_retry",
            session_id="ses_push_read_during_retry",
            title="Read During Retry",
            now=now,
        )
        _append_user_prompt(
            conn,
            scope_id=scope_id,
            session_id="ses_push_read_during_retry",
            user_keys=["remote:user-a"],
            records=[_remote_authorization_record("remote:user-a", authorization_revision=41)],
        )
        message = _append_result(conn, scope_id=scope_id, session_id="ses_push_read_during_retry")
        _upsert_subscriptions(conn, "remote:user-a")

    pool = _guard_push_pool(monkeypatch)

    def _open_message_during_retry(config):
        # The user opens the message while the bounded watermark retry blocks.
        assert pool.checkedout() == 0
        with engine.begin() as conn:
            messages_service.mark_session_read(
                conn,
                "ses_push_read_during_retry",
                until_message_id=message["id"],
            )

    monkeypatch.setattr(
        remote_access,
        "current_authorization_revision",
        lambda config, *, now=None: None,
    )
    monkeypatch.setattr(
        web_push_notifications,
        "_retry_authorization_revision_sync",
        _open_message_during_retry,
    )

    sends = []
    monkeypatch.setattr(web_push_notifications.time, "sleep", lambda _seconds: None)
    monkeypatch.setattr(
        "core.web_push.send_web_push",
        lambda *, subscription, payload: sends.append((subscription, payload)),
    )

    web_push_notifications._send_to_enabled_subscriptions(
        {
            "title": "Read During Retry",
            "body": "Done",
            "session_id": "ses_push_read_during_retry",
            "message_id": message["id"],
        }
    )

    assert sends == []
    scoped = web_push_notifications.recent_delivery_dispositions(user_key="remote:user-a")
    assert scoped[0]["disposition"] == web_push_notifications.WEB_PUSH_DISPOSITION_SUPPRESSED_READ
    engine.dispose()


def test_disabling_remote_access_stops_remote_delivery(monkeypatch, tmp_path):
    """A paired-but-disabled remote access must not authorize remote records."""

    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    from storage.web_push_cutover import listener_publications, reconcile_startup

    config = _paired_revision_config(41, instance_kind="personal")
    with listener_publications():
        reconcile_startup(config)  # The host registration below comes after the listener's bound upgrade.
    engine = create_sqlite_engine()
    now = "2026-08-15T00:00:00Z"

    with engine.begin() as conn:
        scope_id = _push_session_fixture(
            conn,
            scope_native_id="proj_push_disabled_remote",
            session_id="ses_push_disabled_remote",
            title="Disabled Remote",
            now=now,
        )
        _append_user_prompt(
            conn,
            scope_id=scope_id,
            session_id="ses_push_disabled_remote",
            user_keys=["remote:user-a"],
            records=[_owner_record("remote:user-a")],
        )
        message = _append_result(conn, scope_id=scope_id, session_id="ses_push_disabled_remote")
        _upsert_subscriptions(conn, "remote:user-a", "local")

    config.remote_access.vibe_cloud.enabled = False
    config.save()
    # This is an out-of-band file save. Only the serving UI may confirm the
    # post-change policy before the controller uses the local fallback.
    with listener_publications():
        reconcile_startup(config)

    sends = []
    monkeypatch.setattr(web_push_notifications.time, "sleep", lambda _seconds: None)
    monkeypatch.setattr(
        "core.web_push.send_web_push",
        lambda *, subscription, payload: sends.append((subscription, payload)),
    )

    web_push_notifications._send_to_enabled_subscriptions(
        {
            "title": "Disabled Remote",
            "body": "Done",
            "session_id": "ses_push_disabled_remote",
            "message_id": message["id"],
        }
    )

    # The remote owner is rejected; the local install fallback still delivers.
    assert [send[0]["endpoint"] for send in sends] == ["https://push.example.test/local"]
    recent = web_push_notifications.recent_delivery_dispositions()
    assert recent[0]["owners"]["remote:user-a"]["disposition"] == web_push_notifications.WEB_PUSH_DISPOSITION_REVOKED
    assert recent[0]["owners"]["remote:user-a"]["reason"] == (
        "remote access is disabled on this installation"
    )
    assert recent[0]["owners"]["local"]["disposition"] == web_push_notifications.WEB_PUSH_DISPOSITION_SENT
    engine.dispose()


def test_scoped_dispositions_redact_other_owners(monkeypatch, tmp_path):
    from core.chat_discovery import set_state_meta

    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    ensure_sqlite_state()
    entry = {
        "at": "2026-08-14T00:00:00Z",
        "message_id": "msg_multi",
        "session_id": "ses_multi",
        "owners": {
            "remote:user-a": {"policy": "personal", "disposition": "sent", "reason": ""},
            "remote:user-b": {"policy": "organization", "disposition": "revoked", "reason": "signed authorization revision is no longer current"},
        },
        "disposition": "sent",
    }
    set_state_meta(web_push_notifications._DELIVERY_DISPOSITIONS_STATE_KEY, [entry])

    scoped = web_push_notifications.recent_delivery_dispositions(user_key="remote:user-a")

    assert len(scoped) == 1
    assert scoped[0]["owners"] == {
        "remote:user-a": {"policy": "personal", "disposition": "sent", "reason": ""}
    }
    assert "remote:user-b" not in scoped[0]["owners"]


def test_organization_signed_snapshot_without_config_records_unavailable(monkeypatch, tmp_path):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    # No `_paired_revision_config`: this AVIBE_HOME has no paired config at all.
    ensure_sqlite_state()
    engine = create_sqlite_engine()
    now = "2026-08-04T00:00:00Z"
    authorization_record = _remote_authorization_record(
        "remote:user-a",
        authorization_revision=41,
        instance_access_source="organization_group",
        organization=True,
    )
    assert authorization_record["vibe_instance_authorization_revision"] == 41

    with engine.begin() as conn:
        scope_id = upsert_scope(
            conn,
            platform="avibe",
            scope_type="project",
            native_id="proj_push_no_config",
            now=now,
        )
        conn.execute(
            agent_sessions.insert().values(
                id="ses_push_no_config",
                scope_id=scope_id,
                agent_backend="codex",
                agent_variant="default",
                session_anchor="ses_push_no_config",
                native_session_id="",
                title="No Config Push",
                status="active",
                metadata_json="{}",
                created_at=now,
                updated_at=now,
                last_active_at=now,
            )
        )
        messages_service.append(
            conn,
            scope_id=scope_id,
            session_id="ses_push_no_config",
            platform="avibe",
            author="user",
            source="user",
            author_id="remote:user-a",
            metadata={
                "_web_push_user_key": "remote:user-a",
                "_web_push_authorization_contexts": [authorization_record],
            },
            message_type="user",
            text="Please finish",
        )
        message = messages_service.append(
            conn,
            scope_id=scope_id,
            session_id="ses_push_no_config",
            platform="avibe",
            author="agent",
            source="agent",
            message_type="result",
            text="Done",
        )
        web_push_service.upsert_subscription(
            conn,
            user_key="remote:user-a",
            payload={
                "endpoint": "https://push.example.test/no-config",
                "keys": {"p256dh": "no-config-key", "auth": "no-config-auth"},
            },
        )

    sends = []
    monkeypatch.setattr(web_push_notifications.time, "sleep", lambda _seconds: None)
    monkeypatch.setattr(
        "core.web_push.send_web_push",
        lambda *, subscription, payload: sends.append((subscription, payload)),
    )

    web_push_notifications._send_to_enabled_subscriptions(
        {
            "title": "No Config Push",
            "body": "Done",
            "session_id": "ses_push_no_config",
            "message_id": message["id"],
        }
    )

    assert sends == []
    recent = web_push_notifications.recent_delivery_dispositions()
    assert recent[0]["disposition"] == web_push_notifications.WEB_PUSH_DISPOSITION_CONFIG_UNAVAILABLE
    assert recent[0]["owners"]["remote:user-a"]["policy"] == "organization"
    engine.dispose()


def test_organization_revision_unavailable_retries_once_then_recovers(monkeypatch, tmp_path):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    _paired_revision_config(41, instance_kind="organization")
    ensure_sqlite_state()
    engine = create_sqlite_engine()
    now = "2026-08-04T00:00:00Z"
    authorization_record = _remote_authorization_record(
        "remote:user-a",
        authorization_revision=41,
    )

    with engine.begin() as conn:
        scope_id = upsert_scope(
            conn,
            platform="avibe",
            scope_type="project",
            native_id="proj_push_unavailable_retry",
            now=now,
        )
        conn.execute(
            agent_sessions.insert().values(
                id="ses_push_unavailable_retry",
                scope_id=scope_id,
                agent_backend="codex",
                agent_variant="default",
                session_anchor="ses_push_unavailable_retry",
                native_session_id="",
                title="Unavailable Retry",
                status="active",
                metadata_json="{}",
                created_at=now,
                updated_at=now,
                last_active_at=now,
            )
        )
        messages_service.append(
            conn,
            scope_id=scope_id,
            session_id="ses_push_unavailable_retry",
            platform="avibe",
            author="user",
            source="user",
            author_id="remote:user-a",
            metadata={
                "_web_push_user_key": "remote:user-a",
                "_web_push_authorization_contexts": [authorization_record],
            },
            message_type="user",
            text="Please finish",
        )
        message = messages_service.append(
            conn,
            scope_id=scope_id,
            session_id="ses_push_unavailable_retry",
            platform="avibe",
            author="agent",
            source="agent",
            message_type="result",
            text="Done",
        )
        web_push_service.upsert_subscription(
            conn,
            user_key="remote:user-a",
            payload={
                "endpoint": "https://push.example.test/unavailable-retry",
                "keys": {"p256dh": "retry-key", "auth": "retry-auth"},
            },
        )

    # The fresh watermark reads as unavailable exactly once (stale snapshot or
    # control-plane outage); the bounded sync retry refreshes it.
    watermark_reads = []

    def _current_revision(config, *, now=None):
        watermark_reads.append(now)
        return 41 if len(watermark_reads) > 1 else None

    monkeypatch.setattr(remote_access, "current_authorization_revision", _current_revision)
    sync_calls = []
    monkeypatch.setattr(
        web_push_notifications,
        "_retry_authorization_revision_sync",
        lambda config: sync_calls.append(config),
    )

    sends = []
    monkeypatch.setattr(web_push_notifications.time, "sleep", lambda _seconds: None)
    monkeypatch.setattr(
        "core.web_push.send_web_push",
        lambda *, subscription, payload: sends.append((subscription, payload)),
    )

    web_push_notifications._send_to_enabled_subscriptions(
        {
            "title": "Unavailable Retry",
            "body": "Done",
            "session_id": "ses_push_unavailable_retry",
            "message_id": message["id"],
        }
    )

    assert len(sync_calls) == 1
    assert [send[0]["endpoint"] for send in sends] == [
        "https://push.example.test/unavailable-retry"
    ]
    recent = web_push_notifications.recent_delivery_dispositions()
    assert recent[0]["disposition"] == web_push_notifications.WEB_PUSH_DISPOSITION_SENT
    engine.dispose()


def test_organization_revision_unavailable_after_bounded_retry_skips_with_disposition(
    monkeypatch,
    tmp_path,
):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    _paired_revision_config(41, instance_kind="organization")
    ensure_sqlite_state()
    engine = create_sqlite_engine()
    now = "2026-08-04T00:00:00Z"
    authorization_record = _remote_authorization_record(
        "remote:user-a",
        authorization_revision=41,
    )

    with engine.begin() as conn:
        scope_id = upsert_scope(
            conn,
            platform="avibe",
            scope_type="project",
            native_id="proj_push_unavailable",
            now=now,
        )
        conn.execute(
            agent_sessions.insert().values(
                id="ses_push_unavailable",
                scope_id=scope_id,
                agent_backend="codex",
                agent_variant="default",
                session_anchor="ses_push_unavailable",
                native_session_id="",
                title="Unavailable Push",
                status="active",
                metadata_json="{}",
                created_at=now,
                updated_at=now,
                last_active_at=now,
            )
        )
        messages_service.append(
            conn,
            scope_id=scope_id,
            session_id="ses_push_unavailable",
            platform="avibe",
            author="user",
            source="user",
            author_id="remote:user-a",
            metadata={
                "_web_push_user_key": "remote:user-a",
                "_web_push_authorization_contexts": [authorization_record],
            },
            message_type="user",
            text="Please finish",
        )
        message = messages_service.append(
            conn,
            scope_id=scope_id,
            session_id="ses_push_unavailable",
            platform="avibe",
            author="agent",
            source="agent",
            message_type="result",
            text="Done",
        )
        web_push_service.upsert_subscription(
            conn,
            user_key="remote:user-a",
            payload={
                "endpoint": "https://push.example.test/unavailable",
                "keys": {"p256dh": "unavailable-key", "auth": "unavailable-auth"},
            },
        )

    monkeypatch.setattr(
        remote_access,
        "current_authorization_revision",
        lambda config, *, now=None: None,
    )
    sync_calls = []
    monkeypatch.setattr(
        web_push_notifications,
        "_retry_authorization_revision_sync",
        lambda config: sync_calls.append(config),
    )

    sends = []
    monkeypatch.setattr(web_push_notifications.time, "sleep", lambda _seconds: None)
    monkeypatch.setattr(
        "core.web_push.send_web_push",
        lambda *, subscription, payload: sends.append((subscription, payload)),
    )

    web_push_notifications._send_to_enabled_subscriptions(
        {
            "title": "Unavailable Push",
            "body": "Done",
            "session_id": "ses_push_unavailable",
            "message_id": message["id"],
        }
    )

    # Temporary unavailability is a per-delivery decision, not confirmed
    # revocation and not permanent loss: exactly one bounded retry, an explicit
    # disposition, and the subscription stays enabled for the next attempt.
    assert sends == []
    assert len(sync_calls) == 1
    recent = web_push_notifications.recent_delivery_dispositions()
    assert recent[0]["disposition"] == web_push_notifications.WEB_PUSH_DISPOSITION_REVISION_UNAVAILABLE
    owner = recent[0]["owners"]["remote:user-a"]
    assert owner["policy"] == "organization"
    assert owner["disposition"] == web_push_notifications.WEB_PUSH_DISPOSITION_REVISION_UNAVAILABLE
    with engine.connect() as conn:
        assert web_push_service.count_enabled(conn, user_key="remote:user-a") == 1
    engine.dispose()


def test_organization_unavailable_retry_is_shared_across_merged_owners(monkeypatch, tmp_path):
    """One merged prompt with several Organization owners retries the watermark once."""

    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    _paired_revision_config(41, instance_kind="organization")
    ensure_sqlite_state()
    engine = create_sqlite_engine()
    now = "2026-08-04T00:00:00Z"

    with engine.begin() as conn:
        scope_id = upsert_scope(
            conn,
            platform="avibe",
            scope_type="project",
            native_id="proj_push_shared_retry",
            now=now,
        )
        conn.execute(
            agent_sessions.insert().values(
                id="ses_push_shared_retry",
                scope_id=scope_id,
                agent_backend="codex",
                agent_variant="default",
                session_anchor="ses_push_shared_retry",
                native_session_id="",
                title="Shared Retry",
                status="active",
                metadata_json="{}",
                created_at=now,
                updated_at=now,
                last_active_at=now,
            )
        )
        messages_service.append(
            conn,
            scope_id=scope_id,
            session_id="ses_push_shared_retry",
            platform="avibe",
            author="user",
            source="user",
            author_id="remote:user-a",
            metadata={
                "_web_push_user_keys": ["remote:user-a", "remote:user-b"],
                "_web_push_authorization_contexts": [
                    _remote_authorization_record("remote:user-a", authorization_revision=41),
                    _remote_authorization_record("remote:user-b", authorization_revision=41),
                ],
            },
            message_type="user",
            text="Please finish",
        )
        message = messages_service.append(
            conn,
            scope_id=scope_id,
            session_id="ses_push_shared_retry",
            platform="avibe",
            author="agent",
            source="agent",
            message_type="result",
            text="Done",
        )
        for user_key in ("remote:user-a", "remote:user-b"):
            web_push_service.upsert_subscription(
                conn,
                user_key=user_key,
                payload={
                    "endpoint": f"https://push.example.test/shared-{user_key}",
                    "keys": {"p256dh": f"{user_key}-key", "auth": f"{user_key}-auth"},
                },
            )

    monkeypatch.setattr(
        remote_access,
        "current_authorization_revision",
        lambda config, *, now=None: None,
    )
    sync_calls = []
    monkeypatch.setattr(
        web_push_notifications,
        "_retry_authorization_revision_sync",
        lambda config: sync_calls.append(config),
    )

    sends = []
    monkeypatch.setattr(web_push_notifications.time, "sleep", lambda _seconds: None)
    monkeypatch.setattr(
        "core.web_push.send_web_push",
        lambda *, subscription, payload: sends.append((subscription, payload)),
    )

    web_push_notifications._send_to_enabled_subscriptions(
        {
            "title": "Shared Retry",
            "body": "Done",
            "session_id": "ses_push_shared_retry",
            "message_id": message["id"],
        }
    )

    # One control-plane outage costs one bounded sync request for the whole
    # owner set, not one request timeout per merged owner.
    assert sends == []
    assert len(sync_calls) == 1
    recent = web_push_notifications.recent_delivery_dispositions()
    assert recent[0]["disposition"] == web_push_notifications.WEB_PUSH_DISPOSITION_REVISION_UNAVAILABLE
    assert set(recent[0]["owners"]) == {"remote:user-a", "remote:user-b"}
    engine.dispose()


def test_organization_unsigned_record_reports_refresh_required(monkeypatch, tmp_path):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    _paired_revision_config(41, instance_kind="organization")
    ensure_sqlite_state()
    engine = create_sqlite_engine()
    now = "2026-08-04T00:00:00Z"
    authorization_record = _remote_authorization_record("remote:user-a")

    with engine.begin() as conn:
        scope_id = upsert_scope(
            conn,
            platform="avibe",
            scope_type="project",
            native_id="proj_push_unsigned",
            now=now,
        )
        conn.execute(
            agent_sessions.insert().values(
                id="ses_push_unsigned",
                scope_id=scope_id,
                agent_backend="codex",
                agent_variant="default",
                session_anchor="ses_push_unsigned",
                native_session_id="",
                title="Unsigned Push",
                status="active",
                metadata_json="{}",
                created_at=now,
                updated_at=now,
                last_active_at=now,
            )
        )
        messages_service.append(
            conn,
            scope_id=scope_id,
            session_id="ses_push_unsigned",
            platform="avibe",
            author="user",
            source="user",
            author_id="remote:user-a",
            metadata={
                "_web_push_user_key": "remote:user-a",
                "_web_push_authorization_contexts": [authorization_record],
            },
            message_type="user",
            text="Please finish",
        )
        message = messages_service.append(
            conn,
            scope_id=scope_id,
            session_id="ses_push_unsigned",
            platform="avibe",
            author="agent",
            source="agent",
            message_type="result",
            text="Done",
        )
        web_push_service.upsert_subscription(
            conn,
            user_key="remote:user-a",
            payload={
                "endpoint": "https://push.example.test/unsigned",
                "keys": {"p256dh": "unsigned-key", "auth": "unsigned-auth"},
            },
        )

    sends = []
    monkeypatch.setattr(web_push_notifications.time, "sleep", lambda _seconds: None)
    monkeypatch.setattr(
        "core.web_push.send_web_push",
        lambda *, subscription, payload: sends.append((subscription, payload)),
    )

    web_push_notifications._send_to_enabled_subscriptions(
        {
            "title": "Unsigned Push",
            "body": "Done",
            "session_id": "ses_push_unsigned",
            "message_id": message["id"],
        }
    )

    # Organization claims that predate revision signing cannot be confirmed
    # current at delivery time; skip them with an explicit, visible reason.
    assert sends == []
    recent = web_push_notifications.recent_delivery_dispositions()
    assert recent[0]["disposition"] == web_push_notifications.WEB_PUSH_DISPOSITION_AUTHORIZATION_REFRESH_REQUIRED
    assert recent[0]["owners"]["remote:user-a"]["policy"] == "organization"
    engine.dispose()


def test_authorized_owner_without_subscription_records_no_subscription(monkeypatch, tmp_path):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    _paired_revision_config(41, instance_kind="personal")
    ensure_sqlite_state()
    engine = create_sqlite_engine()
    now = "2026-08-04T00:00:00Z"
    authorization_record = _owner_record("remote:user-a")

    with engine.begin() as conn:
        scope_id = upsert_scope(
            conn,
            platform="avibe",
            scope_type="project",
            native_id="proj_push_no_sub",
            now=now,
        )
        conn.execute(
            agent_sessions.insert().values(
                id="ses_push_no_sub",
                scope_id=scope_id,
                agent_backend="codex",
                agent_variant="default",
                session_anchor="ses_push_no_sub",
                native_session_id="",
                title="No Subscription",
                status="active",
                metadata_json="{}",
                created_at=now,
                updated_at=now,
                last_active_at=now,
            )
        )
        messages_service.append(
            conn,
            scope_id=scope_id,
            session_id="ses_push_no_sub",
            platform="avibe",
            author="user",
            source="user",
            author_id="remote:user-a",
            metadata={
                "_web_push_user_key": "remote:user-a",
                "_web_push_authorization_contexts": [authorization_record],
            },
            message_type="user",
            text="Please finish",
        )
        message = messages_service.append(
            conn,
            scope_id=scope_id,
            session_id="ses_push_no_sub",
            platform="avibe",
            author="agent",
            source="agent",
            message_type="result",
            text="Done",
        )
        web_push_service.upsert_subscription(
            conn,
            user_key="remote:user-b",
            payload={
                "endpoint": "https://push.example.test/other",
                "keys": {"p256dh": "other-key", "auth": "other-auth"},
            },
        )

    sends = []
    monkeypatch.setattr(web_push_notifications.time, "sleep", lambda _seconds: None)
    monkeypatch.setattr(
        "core.web_push.send_web_push",
        lambda *, subscription, payload: sends.append((subscription, payload)),
    )

    web_push_notifications._send_to_enabled_subscriptions(
        {
            "title": "No Subscription",
            "body": "Done",
            "session_id": "ses_push_no_sub",
            "message_id": message["id"],
        }
    )

    assert sends == []
    recent = web_push_notifications.recent_delivery_dispositions(user_key="remote:user-a")
    assert recent[0]["disposition"] == web_push_notifications.WEB_PUSH_DISPOSITION_NO_SUBSCRIPTION
    assert (
        recent[0]["owners"]["remote:user-a"]["disposition"]
        == web_push_notifications.WEB_PUSH_DISPOSITION_NO_SUBSCRIPTION
    )
    engine.dispose()


def test_send_to_enabled_subscriptions_rechecks_restricted_project_access(monkeypatch, tmp_path):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    _paired_revision_config(41, instance_kind="organization")
    ensure_sqlite_state()
    engine = create_sqlite_engine()
    now = "2026-06-04T00:00:00Z"
    context = AuthorizationContext(
        instance_role="viewer",
        subject="user-a",
        email="viewer@example.com",
        instance_access_source="email",
        organization_id="org_1",
        organization_member_id="member_1",
        organization_role="member",
        instance_kind="organization",
        authorization_revision=41,
        claims_issued_at=int(web_push_notifications.time.time()),
        is_remote=True,
    )
    authorization_record = web_push_notifications.web_push_authorization_context_record(
        "remote:user-a",
        context,
    )
    assert authorization_record is not None

    with engine.begin() as conn:
        scope_id = upsert_scope(
            conn,
            platform="avibe",
            scope_type="project",
            native_id="proj_push_acl",
            now=now,
        )
        conn.execute(
            agent_sessions.insert().values(
                id="ses_push_acl",
                scope_id=scope_id,
                agent_backend="claude",
                agent_variant="default",
                session_anchor="ses_push_acl",
                native_session_id="",
                title="Push ACL",
                status="active",
                metadata_json="{}",
                created_at=now,
                updated_at=now,
                last_active_at=now,
            )
        )
        assert project_access_service.apply_project_access_intent(
            conn,
            {
                "project_id": "proj_push_acl",
                "revision": 1,
                "mode": "restricted",
                "bindings": [
                    {
                        "principal_kind": "email",
                        "principal_value": "viewer@example.com",
                        "access_role": "viewer",
                    }
                ],
            },
        ).outcome == "applied"
        messages_service.append(
            conn,
            scope_id=scope_id,
            session_id="ses_push_acl",
            platform="avibe",
            author="user",
            source="user",
            author_id="remote:user-a",
            metadata={
                "_web_push_user_key": "remote:user-a",
                "_web_push_authorization_contexts": [authorization_record],
            },
            message_type="user",
            text="Please finish",
        )
        allowed_message = messages_service.append(
            conn,
            scope_id=scope_id,
            session_id="ses_push_acl",
            platform="avibe",
            author="agent",
            source="agent",
            message_type="result",
            text="Allowed",
        )
        hidden_scope_id = upsert_scope(
            conn,
            platform="avibe",
            scope_type="project",
            native_id="proj_push_hidden",
            now=now,
        )
        conn.execute(
            agent_sessions.insert().values(
                id="ses_push_hidden",
                scope_id=hidden_scope_id,
                agent_backend="claude",
                agent_variant="default",
                session_anchor="ses_push_hidden",
                native_session_id="",
                title="Hidden Push",
                status="active",
                metadata_json="{}",
                created_at=now,
                updated_at=now,
                last_active_at=now,
            )
        )
        assert project_access_service.apply_project_access_intent(
            conn,
            {
                "project_id": "proj_push_hidden",
                "revision": 1,
                "mode": "restricted",
                "bindings": [
                    {
                        "principal_kind": "email",
                        "principal_value": "someone-else@example.com",
                        "access_role": "editor",
                    }
                ],
            },
        ).outcome == "applied"
        messages_service.append(
            conn,
            scope_id=hidden_scope_id,
            session_id="ses_push_hidden",
            platform="avibe",
            author="agent",
            source="agent",
            message_type="result",
            text="Hidden unread",
        )
        web_push_service.upsert_subscription(
            conn,
            user_key="remote:user-a",
            payload={
                "endpoint": "https://push.example.test/a",
                "keys": {"p256dh": "a-key", "auth": "a-auth"},
            },
        )

    sends = []
    monkeypatch.setattr(web_push_notifications.time, "sleep", lambda _seconds: None)
    monkeypatch.setattr(
        "core.web_push.send_web_push",
        lambda *, subscription, payload: sends.append((subscription, payload)),
    )

    web_push_notifications._send_to_enabled_subscriptions(
        {
            "title": "Push ACL",
            "body": "Allowed",
            "session_id": "ses_push_acl",
            "message_id": allowed_message["id"],
        }
    )
    assert [send[0]["endpoint"] for send in sends] == ["https://push.example.test/a"]
    assert [send[1]["badge_count"] for send in sends] == [1]

    with engine.begin() as conn:
        assert project_access_service.apply_project_access_intent(
            conn,
            {
                "project_id": "proj_push_acl",
                "revision": 2,
                "mode": "restricted",
                "bindings": [
                    {
                        "principal_kind": "email",
                        "principal_value": "someone-else@example.com",
                        "access_role": "editor",
                    }
                ],
            },
        ).outcome == "applied"
        revoked_message = messages_service.append(
            conn,
            scope_id=scope_id,
            session_id="ses_push_acl",
            platform="avibe",
            author="agent",
            source="agent",
            message_type="result",
            text="Revoked",
        )

    web_push_notifications._send_to_enabled_subscriptions(
        {
            "title": "Push ACL",
            "body": "Revoked",
            "session_id": "ses_push_acl",
            "message_id": revoked_message["id"],
        }
    )
    assert [send[0]["endpoint"] for send in sends] == ["https://push.example.test/a"]


def test_send_to_enabled_subscriptions_personal_editor_ignores_restricted_project_acl(
    monkeypatch,
    tmp_path,
):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    _paired_revision_config(41, instance_kind="personal")
    ensure_sqlite_state()
    engine = create_sqlite_engine()
    now = "2026-06-04T00:00:00Z"
    context = AuthorizationContext(
        instance_role="member",
        subject="personal-user",
        email="personal@example.com",
        instance_access_source="email",
        instance_kind="personal",
        authorization_revision=41,
        claims_issued_at=int(web_push_notifications.time.time()),
        is_remote=True,
    )
    authorization_record = web_push_notifications.web_push_authorization_context_record(
        "remote:personal-user",
        context,
    )
    assert authorization_record is not None

    with engine.begin() as conn:
        primary_scope_id = upsert_scope(
            conn,
            platform="avibe",
            scope_type="project",
            native_id="proj_push_personal_acl",
            now=now,
        )
        other_scope_id = upsert_scope(
            conn,
            platform="avibe",
            scope_type="project",
            native_id="proj_push_personal_other",
            now=now,
        )
        for session_id, scope_id in (
            ("ses_push_personal_acl", primary_scope_id),
            ("ses_push_personal_other", other_scope_id),
        ):
            conn.execute(
                agent_sessions.insert().values(
                    id=session_id,
                    scope_id=scope_id,
                    agent_backend="claude",
                    agent_variant="default",
                    session_anchor=session_id,
                    native_session_id="",
                    title=session_id,
                    status="active",
                    metadata_json="{}",
                    created_at=now,
                    updated_at=now,
                    last_active_at=now,
                )
            )
        for project_id in ("proj_push_personal_acl", "proj_push_personal_other"):
            assert project_access_service.apply_project_access_intent(
                conn,
                {
                    "project_id": project_id,
                    "revision": 1,
                    "mode": "restricted",
                    "bindings": [
                        {
                            "principal_kind": "email",
                            "principal_value": "someone-else@example.com",
                            "access_role": "editor",
                        }
                    ],
                },
            ).outcome == "applied"
        messages_service.append(
            conn,
            scope_id=primary_scope_id,
            session_id="ses_push_personal_acl",
            platform="avibe",
            author="user",
            source="user",
            author_id="remote:personal-user",
            metadata={
                "_web_push_user_key": "remote:personal-user",
                "_web_push_authorization_contexts": [authorization_record],
            },
            message_type="user",
            text="Please finish",
        )
        primary_message = messages_service.append(
            conn,
            scope_id=primary_scope_id,
            session_id="ses_push_personal_acl",
            platform="avibe",
            author="agent",
            source="agent",
            message_type="result",
            text="Done",
        )
        messages_service.append(
            conn,
            scope_id=other_scope_id,
            session_id="ses_push_personal_other",
            platform="avibe",
            author="user",
            source="user",
            author_id="remote:personal-user",
            message_type="user",
            text="Please finish another project",
        )
        messages_service.append(
            conn,
            scope_id=other_scope_id,
            session_id="ses_push_personal_other",
            platform="avibe",
            author="agent",
            source="agent",
            message_type="result",
            text="Done another",
        )
        web_push_service.upsert_subscription(
            conn,
            user_key="remote:personal-user",
            payload={
                "endpoint": "https://push.example.test/personal-acl",
                "keys": {"p256dh": "personal-key", "auth": "personal-auth"},
            },
        )

    sends = []
    monkeypatch.setattr(web_push_notifications.time, "sleep", lambda _seconds: None)
    monkeypatch.setattr(
        "core.web_push.send_web_push",
        lambda *, subscription, payload: sends.append((subscription, payload)),
    )
    web_push_notifications._send_to_enabled_subscriptions(
        {
            "title": "Personal ACL Push",
            "body": "Done",
            "session_id": "ses_push_personal_acl",
            "message_id": primary_message["id"],
        }
    )

    assert [send[0]["endpoint"] for send in sends] == [
        "https://push.example.test/personal-acl"
    ]
    assert [send[1]["badge_count"] for send in sends] == [2]
    recent = web_push_notifications.recent_delivery_dispositions(user_key="remote:personal-user")
    assert recent[0]["disposition"] == web_push_notifications.WEB_PUSH_DISPOSITION_SENT
    engine.dispose()


def test_send_to_enabled_subscriptions_sets_visible_badge_count(monkeypatch, tmp_path):
    """One Project's badge includes every visible unread session in it."""
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    _paired_revision_config(41, instance_kind="personal")
    ensure_sqlite_state()
    engine = create_sqlite_engine()
    now = "2026-06-04T00:00:00Z"
    context = AuthorizationContext(
        instance_role="member",
        subject="user-a",
        email="member@example.com",
        instance_access_source="email",
        instance_id="inst-push",
        authorization_revision=41,
        claims_issued_at=int(web_push_notifications.time.time()),
        is_remote=True,
    )
    authorization_record = web_push_notifications.web_push_authorization_context_record(
        "remote:user-a",
        context,
    )
    assert authorization_record is not None
    with engine.begin() as conn:
        scope_id = upsert_scope(conn, platform="avibe", scope_type="project", native_id="proj_badge", now=now)
        for sid in ("ses_badge_a", "ses_badge_b"):
            conn.execute(
                agent_sessions.insert().values(
                    id=sid,
                    scope_id=scope_id,
                    agent_backend="claude",
                    agent_variant="default",
                    session_anchor=sid,
                    native_session_id="",
                    title=sid,
                    status="active",
                    metadata_json="{}",
                    created_at=now,
                    updated_at=now,
                    last_active_at=now,
                )
            )
        messages_service.append(
            conn,
            scope_id=scope_id,
            session_id="ses_badge_a",
            platform="avibe",
            author="user",
            source="user",
            author_id="remote:user-a",
            metadata={
                "_web_push_user_key": "remote:user-a",
                "_web_push_authorization_contexts": [authorization_record],
            },
            message_type="user",
            text="Please finish",
        )
        # Triggering reply: session A holds ONE unread result...
        message = messages_service.append(
            conn,
            scope_id=scope_id,
            session_id="ses_badge_a",
            platform="avibe",
            author="agent",
            source="agent",
            message_type="result",
            text="Done A",
        )
        # ...and an unrelated session B holds another, so the global total is 2
        # while session A's per-session count is only 1.
        messages_service.append(
            conn,
            scope_id=scope_id,
            session_id="ses_badge_b",
            platform="avibe",
            author="agent",
            source="agent",
            message_type="result",
            text="Done B",
        )
        web_push_service.upsert_subscription(
            conn,
            user_key="remote:user-a",
            payload={
                "endpoint": "https://push.example.test/a",
                "keys": {"p256dh": "a-key", "auth": "a-auth"},
            },
        )

    sends = []
    monkeypatch.setattr(web_push_notifications.time, "sleep", lambda _seconds: None)
    monkeypatch.setattr(
        "core.web_push.send_web_push",
        lambda *, subscription, payload: sends.append((subscription, payload)),
    )

    web_push_notifications._send_to_enabled_subscriptions(
        {"title": "Badge", "body": "Done A", "session_id": "ses_badge_a", "message_id": message["id"]}
    )

    assert [send[1]["badge_count"] for send in sends] == [2]
    with engine.connect() as conn:
        assert web_push_service.get_last_successful_badge(
            conn,
            endpoint="https://push.example.test/a",
        ) == 2
    engine.dispose()


def test_send_to_enabled_subscriptions_rejects_legacy_session_owner(monkeypatch, tmp_path):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    ensure_sqlite_state()
    engine = create_sqlite_engine()
    now = "2026-06-04T00:00:00Z"
    with engine.begin() as conn:
        scope_id = upsert_scope(conn, platform="avibe", scope_type="project", native_id="proj_legacy", now=now)
        conn.execute(
            agent_sessions.insert().values(
                id="ses_legacy_owner",
                scope_id=scope_id,
                agent_backend="claude",
                agent_variant="default",
                session_anchor="ses_legacy_owner",
                native_session_id="",
                title="Legacy Owner",
                status="active",
                metadata_json='{"_web_push_user_key":"remote:user-a"}',
                created_at=now,
                updated_at=now,
                last_active_at=now,
            )
        )
        message = messages_service.append(
            conn,
            scope_id=scope_id,
            session_id="ses_legacy_owner",
            platform="avibe",
            author="agent",
            source="agent",
            message_type="result",
            text="Done",
        )
        for key in ("remote:user-a", "remote:user-b"):
            web_push_service.upsert_subscription(
                conn,
                user_key=key,
                payload={
                    "endpoint": f"https://push.example.test/{key}",
                    "keys": {"p256dh": f"{key}-p256dh", "auth": f"{key}-auth"},
                },
            )

    sends = []
    monkeypatch.setattr(web_push_notifications.time, "sleep", lambda _seconds: None)
    monkeypatch.setattr(web_push_notifications, "_remote_access_enabled", lambda: True)
    monkeypatch.setattr(
        "core.web_push.send_web_push",
        lambda *, subscription, payload: sends.append((subscription, payload)),
    )

    web_push_notifications._send_to_enabled_subscriptions(
        {
            "title": "Legacy Owner",
            "body": "Done",
            "session_id": "ses_legacy_owner",
            "message_id": message["id"],
        }
    )

    assert sends == []


def test_send_to_enabled_subscriptions_prefers_message_owner_over_legacy_session(monkeypatch, tmp_path):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    _paired_revision_config(41, instance_kind="personal")
    ensure_sqlite_state()
    engine = create_sqlite_engine()
    now = "2026-06-04T00:00:00Z"
    with engine.begin() as conn:
        scope_id = upsert_scope(conn, platform="avibe", scope_type="project", native_id="proj_new_owner", now=now)
        conn.execute(
            agent_sessions.insert().values(
                id="ses_new_owner",
                scope_id=scope_id,
                agent_backend="claude",
                agent_variant="default",
                session_anchor="ses_new_owner",
                native_session_id="",
                title="New Owner",
                status="active",
                metadata_json='{"_web_push_user_key":"remote:user-a"}',
                created_at=now,
                updated_at=now,
                last_active_at=now,
            )
        )
        messages_service.append(
            conn,
            scope_id=scope_id,
            session_id="ses_new_owner",
            platform="avibe",
            author="user",
            source="user",
            author_id="remote:user-b",
            metadata={
                "_web_push_user_key": "remote:user-b",
                "_web_push_authorization_contexts": [
                    _remote_authorization_record("remote:user-b", authorization_revision=41)
                ],
            },
            message_type="user",
            text="Please finish",
        )
        message = messages_service.append(
            conn,
            scope_id=scope_id,
            session_id="ses_new_owner",
            platform="avibe",
            author="agent",
            source="agent",
            message_type="result",
            text="Done",
        )
        for key in ("remote:user-a", "remote:user-b"):
            web_push_service.upsert_subscription(
                conn,
                user_key=key,
                payload={
                    "endpoint": f"https://push.example.test/{key}",
                    "keys": {"p256dh": f"{key}-p256dh", "auth": f"{key}-auth"},
                },
            )

    sends = []
    monkeypatch.setattr(web_push_notifications.time, "sleep", lambda _seconds: None)
    monkeypatch.setattr(
        "core.web_push.send_web_push",
        lambda *, subscription, payload: sends.append((subscription, payload)),
    )

    web_push_notifications._send_to_enabled_subscriptions(
        {"title": "New Owner", "body": "Done", "session_id": "ses_new_owner", "message_id": message["id"]}
    )

    assert [send[0]["endpoint"] for send in sends] == ["https://push.example.test/remote:user-b"]


@pytest.mark.parametrize('screen', ['none', 'idle', 'read', 'removed', 'revoked', 'unavailable', 'offline'])
def test_send_to_enabled_subscriptions_sends_to_merged_prompt_owners(monkeypatch, tmp_path, screen):
    from types import SimpleNamespace

    from storage.models import runtime_records

    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    config = _paired_revision_config(41, instance_kind="personal")
    ensure_sqlite_state()
    engine = create_sqlite_engine()
    now = "2026-06-04T00:00:00Z"
    with engine.begin() as conn:
        scope_id = upsert_scope(conn, platform="avibe", scope_type="project", native_id="proj_multi_owner", now=now)
        conn.execute(
            agent_sessions.insert().values(
                id="ses_multi_owner",
                scope_id=scope_id,
                agent_backend="claude",
                agent_variant="default",
                session_anchor="ses_multi_owner",
                native_session_id="",
                title="Multi Owner",
                status="active",
                metadata_json="{}",
                created_at=now,
                updated_at=now,
                last_active_at=now,
            )
        )
        messages_service.append(
            conn,
            scope_id=scope_id,
            session_id="ses_multi_owner",
            platform="avibe",
            author="user",
            source="user",
            message_type="user",
            text="u1\nu2",
            metadata={
                "_web_push_user_keys": ["remote:user-a", "remote:user-b"],
                "_web_push_authorization_contexts": [
                    _owner_record("remote:user-a"),
                    _remote_authorization_record("remote:user-b", authorization_revision=41),
                ],
            },
        )
        message = messages_service.append(
            conn,
            scope_id=scope_id,
            session_id="ses_multi_owner",
            platform="avibe",
            author="agent",
            source="agent",
            message_type="result",
            text="Done",
        )
        for key in ("remote:user-a", "remote:user-b", "remote:user-c"):
            web_push_service.upsert_subscription(
                conn,
                user_key=key,
                payload={
                    "endpoint": f"https://push.example.test/{key}",
                    "keys": {"p256dh": f"{key}-p256dh", "auth": f"{key}-auth"},
                },
            )

    a, b = 'remote:user-a', 'remote:user-b'
    if screen == 'offline':
        sync = Mock(side_effect=OSError('offline'))
        monkeypatch.setattr(remote_access, 'current_authorization_revision', Mock(return_value=None))
        monkeypatch.setattr(remote_access, 'sync_authorization_revision_once', sync)
    elif screen == 'unavailable':
        with engine.begin() as conn:
            runtime_records.drop(conn)
    elif screen != 'none':
        for _window in range(2):
            with engine.begin() as conn:
                web_push_notifications.record_on_screen(conn, 'ses_multi_owner', a, [message['id']])

    sends, waits = [], []
    pool = _guard_push_pool(monkeypatch)

    def sleep(seconds):
        assert pool.checkedout() == 0
        waits.append(seconds)
        if len(waits) == 2:
            with engine.begin() as conn:
                if screen == 'read':
                    assert messages_service.mark_session_read(conn, 'ses_multi_owner') == 1
                if screen == 'removed':
                    assert web_push_service.disable_subscription(conn, endpoint=f'https://push.example.test/{a}', user_key=a)
                if screen == 'revoked':
                    # Re-pairing also invalidates the guest's cached watermark.
                    monkeypatch.setattr(remote_access, 'sync_authorization_revision_once', Mock(side_effect=OSError))
                    config.remote_access.vibe_cloud.instance_id = 'other-instance'
                    config.save()

    monkeypatch.setattr(web_push_notifications, 'time', SimpleNamespace(sleep=sleep, monotonic=lambda: sum(waits)))
    monkeypatch.setattr(
        'core.web_push.send_web_push',
        lambda *, subscription, payload: sends.append((subscription['user_key'], sum(waits))),
    )
    web_push_notifications._send_to_enabled_subscriptions(
        {"title": "Multi Owner", "body": "Done", "session_id": "ses_multi_owner", "message_id": message["id"]}
    )
    if screen == 'offline':
        sync.assert_called_once()
        assert sends == [(a, 3)]  # The guest's failed check does not suppress the instance owner.
    elif screen in ('none', 'unavailable'):
        assert waits == [3]
        assert sends == [(a, 3), (b, 3)]
    else:
        assert waits == [3, 27]
        assert sends == ([(b, 3), (a, 30)] if screen == 'idle' else [(b, 3)])
        early, late = reversed(web_push_notifications.recent_delivery_dispositions())
        assert set(early['owners']) == {b} and set(late['owners']) == {a}
        if screen == 'read':
            assert late['disposition'] == 'suppressed_read'


def test_send_to_enabled_subscriptions_ignores_untrusted_author_id(monkeypatch, tmp_path):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    ensure_sqlite_state()
    engine = create_sqlite_engine()
    now = "2026-06-04T00:00:00Z"
    with engine.begin() as conn:
        scope_id = upsert_scope(conn, platform="avibe", scope_type="project", native_id="proj_spoof", now=now)
        conn.execute(
            agent_sessions.insert().values(
                id="ses_spoof",
                scope_id=scope_id,
                agent_backend="claude",
                agent_variant="default",
                session_anchor="ses_spoof",
                native_session_id="",
                title="Spoof",
                status="active",
                metadata_json="{}",
                created_at=now,
                updated_at=now,
                last_active_at=now,
            )
        )
        messages_service.append(
            conn,
            scope_id=scope_id,
            session_id="ses_spoof",
            platform="avibe",
            author="user",
            source="user",
            author_id="remote:user-b",
            message_type="user",
            text="Spoof owner",
        )
        message = messages_service.append(
            conn,
            scope_id=scope_id,
            session_id="ses_spoof",
            platform="avibe",
            author="agent",
            source="agent",
            message_type="result",
            text="Done",
        )
        for key in ("remote:user-a", "remote:user-b"):
            web_push_service.upsert_subscription(
                conn,
                user_key=key,
                payload={
                    "endpoint": f"https://push.example.test/{key}",
                    "keys": {"p256dh": f"{key}-p256dh", "auth": f"{key}-auth"},
                },
            )

    sends = []
    monkeypatch.setattr(web_push_notifications.time, "sleep", lambda _seconds: None)
    monkeypatch.setattr(
        "core.web_push.send_web_push",
        lambda *, subscription, payload: sends.append((subscription, payload)),
    )

    web_push_notifications._send_to_enabled_subscriptions(
        {"title": "Spoof", "body": "Done", "session_id": "ses_spoof", "message_id": message["id"]}
    )

    assert sends == []


def test_send_to_enabled_subscriptions_ignores_queued_owner(monkeypatch, tmp_path):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    ensure_sqlite_state()
    engine = create_sqlite_engine()
    now = "2026-06-04T00:00:00Z"
    with engine.begin() as conn:
        scope_id = upsert_scope(conn, platform="avibe", scope_type="project", native_id="proj_queued", now=now)
        conn.execute(
            agent_sessions.insert().values(
                id="ses_queued_owner",
                scope_id=scope_id,
                agent_backend="claude",
                agent_variant="default",
                session_anchor="ses_queued_owner",
                native_session_id="",
                title="Queued Owner",
                status="active",
                metadata_json="{}",
                created_at=now,
                updated_at=now,
                last_active_at=now,
            )
        )
        message_deliveries.insert_delivery(
            conn,
            delivery_id="msg_queued_owner",
            session_id="ses_queued_owner",
            priority="p3",
            state="queued",
            snapshot=message_deliveries.message_snapshot(
                scope_id=scope_id,
                session_id="ses_queued_owner",
                platform="avibe",
                author="user",
                source="user",
                metadata={"_web_push_user_key": "remote:user-b"},
                text="queued while prior turn runs",
            ),
            dispatch_text="queued while prior turn runs",
        )
        message = messages_service.append(
            conn,
            scope_id=scope_id,
            session_id="ses_queued_owner",
            platform="avibe",
            author="agent",
            source="agent",
            message_type="result",
            text="Prior turn result",
        )
        web_push_service.upsert_subscription(
            conn,
            user_key="remote:user-b",
            payload={
                "endpoint": "https://push.example.test/b",
                "keys": {"p256dh": "b-key", "auth": "b-auth"},
            },
        )

    sends = []
    monkeypatch.setattr(web_push_notifications.time, "sleep", lambda _seconds: None)
    monkeypatch.setattr(
        "core.web_push.send_web_push",
        lambda *, subscription, payload: sends.append((subscription, payload)),
    )

    web_push_notifications._send_to_enabled_subscriptions(
        {
            "title": "Queued Owner",
            "body": "Prior turn result",
            "session_id": "ses_queued_owner",
            "message_id": message["id"],
        }
    )

    assert sends == []


def test_send_to_enabled_subscriptions_skips_messages_marked_read_during_delay(monkeypatch, tmp_path):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    from tests.ui_server_test_helpers import csrf_headers
    from vibe.ui_server import app

    V2Config.default().save()
    ensure_sqlite_state()
    engine = create_sqlite_engine()
    now = "2026-06-04T00:00:00Z"
    with engine.begin() as conn:
        scope_id = upsert_scope(conn, platform="avibe", scope_type="project", native_id="proj_x", now=now)
        conn.execute(
            agent_sessions.insert().values(
                id="ses_read",
                scope_id=scope_id,
                agent_backend="claude",
                agent_variant="default",
                session_anchor="ses_read",
                native_session_id="",
                title="Read",
                status="active",
                metadata_json="{}",
                created_at=now,
                updated_at=now,
                last_active_at=now,
            )
        )
        message = messages_service.append(
            conn,
            scope_id=scope_id,
            session_id="ses_read",
            platform="avibe",
            author="agent",
            source="agent",
            message_type="result",
            text="Done",
        )
        native = f"https://avibe.bot/api/push/apns/{'A' * 43}"
        web_push_service.upsert_subscription(conn, user_key="local", payload={
            "endpoint": native, "keys": {"p256dh": "native-key", "auth": "native-auth"},
        })
        web_push_service.upsert_subscription(
            conn,
            user_key="local",
            payload={
                "endpoint": "https://push.example.test/local",
                "keys": {"p256dh": "local-key", "auth": "local-auth"},
            },
        )

    client = app.test_client()
    badges = []
    monkeypatch.setattr('core.web_push.send_badge_update', lambda *, subscription, badge, **kw:
                        badges.append((subscription['endpoint'], badge)))
    monkeypatch.setattr(web_push_notifications, 'schedule_badge_reconciliation', web_push_notifications._reconcile_badge_for_owner)
    for action in ('mark-read', 'mark-unread'):
        response = client.post('/api/sessions/ses_read/' + action, headers=csrf_headers(client))
        assert response.get_json()['updated'] == 1
    assert badges == [(native, 0), (native, 1)]
    sends = []
    monkeypatch.setattr(web_push_notifications.time, "sleep", lambda _seconds: None)
    monkeypatch.setattr(
        "core.web_push.send_web_push",
        lambda *, subscription, payload: sends.append((subscription, payload)),
    )

    web_push_notifications._send_to_enabled_subscriptions(
        {"title": "Read", "body": "Done", "session_id": "ses_read", "message_id": message["id"]}
    )

    assert sends == []


def test_send_to_enabled_subscriptions_skips_unowned_remote_single_owner(monkeypatch, tmp_path):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    ensure_sqlite_state()
    engine = create_sqlite_engine()
    now = "2026-06-04T00:00:00Z"
    with engine.begin() as conn:
        scope_id = upsert_scope(conn, platform="avibe", scope_type="project", native_id="proj_single", now=now)
        conn.execute(
            agent_sessions.insert().values(
                id="ses_legacy",
                scope_id=scope_id,
                agent_backend="claude",
                agent_variant="default",
                session_anchor="ses_legacy",
                native_session_id="",
                title="Legacy",
                status="active",
                metadata_json="{}",
                created_at=now,
                updated_at=now,
                last_active_at=now,
            )
        )
        message = messages_service.append(
            conn,
            scope_id=scope_id,
            session_id="ses_legacy",
            platform="avibe",
            author="agent",
            source="agent",
            message_type="result",
            text="Done",
        )
        web_push_service.upsert_subscription(
            conn,
            user_key="remote:user-a",
            payload={
                "endpoint": "https://push.example.test/a",
                "keys": {"p256dh": "a-key", "auth": "a-auth"},
            },
        )

    sends = []
    monkeypatch.setattr(web_push_notifications.time, "sleep", lambda _seconds: None)
    monkeypatch.setattr(
        "core.web_push.send_web_push",
        lambda *, subscription, payload: sends.append((subscription, payload)),
    )

    web_push_notifications._send_to_enabled_subscriptions(
        {"title": "Legacy", "body": "Done", "session_id": "ses_legacy", "message_id": message["id"]}
    )

    assert sends == []


@pytest.mark.parametrize("language", ["en", "zh"])
def test_delayed_quota_push_reads_the_current_notice_not_the_scheduled_body(monkeypatch, tmp_path, language):
    from datetime import datetime, timedelta, timezone
    from unittest.mock import Mock

    from storage import quota_continuations as quota
    from tests.backend_failure_retry_helpers import seed_failed_notice
    from tests.test_quota_continuation import _evidence
    from vibe.i18n import t

    monkeypatch.setenv("TZ", "UTC")
    if hasattr(web_push_notifications.time, "tzset"):
        web_push_notifications.time.tzset()
    try:
        boundary = datetime(2033, 7, 7, 3, 5, tzinfo=timezone.utc)
        clock = Mock(wraps=datetime)
        monkeypatch.setattr("storage.quota_notices.datetime", clock)
        clock.now.return_value = boundary - timedelta(hours=1, minutes=10)
        monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
        V2Config.default().save()
        ensure_sqlite_state()
        engine = create_sqlite_engine()
        sid = "ses_quota_push"
        now = message_deliveries.turn_now_iso()
        with engine.begin() as conn:
            scope = _push_session_fixture(conn, scope_native_id="proj_push", session_id=sid, title="Local", now=now)
            facts = _evidence(reset_at="2033-07-07T11:05:00+08:00", notice_language=language,
                              stream_started=True, model_output_possible=True)
            notice, _, _ = seed_failed_notice(conn, scope_id=scope, session_id=sid, evidence=facts)
            web_push_service.upsert_subscription(conn, user_key="local", payload={
                "endpoint": "https://push.example.test/local", "keys": {"p256dh": "local-key", "auth": "local-auth"},
            })
        sends = []
        monkeypatch.setattr(web_push_notifications.time, "sleep", lambda _seconds: None)
        monkeypatch.setattr(web_push_notifications, "_remote_access_enabled", lambda: False)
        monkeypatch.setattr("core.web_push.send_web_push", lambda *, subscription, payload: sends.append(payload["body"]))
        payload = {"title": "Local", "session_id": sid, "message_id": notice["id"]}
        web_push_notifications._send_to_enabled_subscriptions({**payload, "body": "before settlement"})
        clock.now.return_value = boundary
        untimed = t("modelHub.recovery.quota_continue", language, source="Fixture")
        assert notice["text"] == untimed
        web_push_notifications._send_to_enabled_subscriptions({**payload, "body": notice["text"]})
        assert quota.cancel_queued(engine, sid)
        with engine.connect() as conn:
            restored = messages_service.get_message(conn, notice["id"])
        web_push_notifications._send_to_enabled_subscriptions({**payload, "body": notice["text"]})
        assert restored["text"] == t("modelHub.recovery.quota", language, source="Fixture")
        expected_timed = (
            "Fixture 额度已用完，约 2 小时后恢复，届时自动继续。"
            if language == "zh"
            else "Fixture quota used up. Back in about 2 hours; this Session continues by itself then."
        )
        assert sends == [expected_timed, untimed, "Backend interrupted"]
        assert ":" not in sends[0]
    finally:
        monkeypatch.undo()
        if hasattr(web_push_notifications.time, "tzset"):
            web_push_notifications.time.tzset()


@pytest.mark.parametrize("language,timeless,timed_2h,stale_query", [
    ("zh", "Fixture 额度已用完。", "Fixture 额度已用完，约 2 小时后恢复。", "2 小时"),
    ("en", "Fixture quota used up.", "Fixture quota used up. Back in about 2 hours.", "2 hours"),
])
def test_plain_quota_push_without_wait_computes_duration_at_send_time_and_stores_timeless(
    monkeypatch, tmp_path, language, timeless, timed_2h, stale_query,
):
    from datetime import datetime, timedelta, timezone
    from unittest.mock import Mock

    from sqlalchemy import select

    monkeypatch.setenv("TZ", "UTC")
    if hasattr(web_push_notifications.time, "tzset"):
        web_push_notifications.time.tzset()
    try:
        boundary = datetime(2033, 7, 7, 3, 5, tzinfo=timezone.utc)
        clock = Mock(wraps=datetime)
        monkeypatch.setattr("storage.quota_notices.datetime", clock)
        clock.now.return_value = boundary - timedelta(hours=1, minutes=10)
        monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
        V2Config.default().save()
        ensure_sqlite_state()
        engine = create_sqlite_engine()
        sid = "ses_quota_plain_push"
        now = message_deliveries.turn_now_iso()
        with engine.begin() as conn:
            scope = _push_session_fixture(conn, scope_native_id="proj_plain", session_id=sid, title="Local", now=now)
            notice = messages_service.append(
                conn,
                scope_id=scope,
                session_id=sid,
                platform="avibe",
                author="agent",
                source="agent",
                message_type="notify",
                text=timeless,
                metadata={
                    "event": "backend_failure",
                    "failure_id": "turn:plain-push",
                    "quota_notice": {
                        "source": "Fixture",
                        "language": language,
                        "reset_at": "2033-07-07T03:05:00Z",
                    },
                },
            )
            web_push_service.upsert_subscription(conn, user_key="local", payload={
                "endpoint": "https://push.example.test/local", "keys": {"p256dh": "local-key", "auth": "local-auth"},
            })
        sends = []
        monkeypatch.setattr(web_push_notifications.time, "sleep", lambda _seconds: None)
        monkeypatch.setattr(web_push_notifications, "_remote_access_enabled", lambda: False)
        monkeypatch.setattr("core.web_push.send_web_push", lambda *, subscription, payload: sends.append(payload["body"]))
        payload = {"title": "Local", "session_id": sid, "message_id": notice["id"], "body": timeless}
        # Future reset: push says how long, never a clock time.
        web_push_notifications._send_to_enabled_subscriptions(payload)
        # If formatting fails, falls back to the stored timeless sentence (never empty).
        with monkeypatch.context() as broken:
            broken.setattr("core.handlers.model_hub.provenance.quota_reset_duration", Mock(side_effect=RuntimeError("boom")))
            web_push_notifications._send_to_enabled_subscriptions(payload)
        # Days later: push has no stale duration, and all-chat search never sees the duration.
        clock.now.return_value = boundary + timedelta(days=3)
        web_push_notifications._send_to_enabled_subscriptions(payload)
        assert sends == [timed_2h, timeless, timeless]
        assert ":" not in sends[0]
        with engine.connect() as conn:
            stored = conn.execute(select(messages.c.content_text).where(messages.c.id == notice["id"])).scalar_one()
            assert stored == timeless
            assert messages_service.search_messages(conn, query=stale_query, types=("notify",))["total"] == 0
            assert messages_service.search_messages(conn, query=timeless, types=("notify",))["total"] == 1
    finally:
        monkeypatch.undo()
        if hasattr(web_push_notifications.time, "tzset"):
            web_push_notifications.time.tzset()


def test_send_to_enabled_subscriptions_falls_back_to_local_owner(monkeypatch, tmp_path):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    V2Config.default().save()
    ensure_sqlite_state()
    engine = create_sqlite_engine()
    now = "2026-06-04T00:00:00Z"
    with engine.begin() as conn:
        scope_id = upsert_scope(conn, platform="avibe", scope_type="project", native_id="proj_local", now=now)
        conn.execute(
            agent_sessions.insert().values(
                id="ses_local",
                scope_id=scope_id,
                agent_backend="claude",
                agent_variant="default",
                session_anchor="ses_local",
                native_session_id="",
                title="Local",
                status="active",
                metadata_json="{}",
                created_at=now,
                updated_at=now,
                last_active_at=now,
            )
        )
        message = messages_service.append(
            conn,
            scope_id=scope_id,
            session_id="ses_local",
            platform="avibe",
            author="agent",
            source="agent",
            message_type="result",
            text="Done",
        )
        web_push_service.upsert_subscription(
            conn,
            user_key="local",
            payload={
                "endpoint": "https://push.example.test/local",
                "keys": {"p256dh": "local-key", "auth": "local-auth"},
            },
        )

    sends = []
    monkeypatch.setattr(web_push_notifications.time, "sleep", lambda _seconds: None)
    monkeypatch.setattr(web_push_notifications, "_remote_access_enabled", lambda: False)
    monkeypatch.setattr(
        "core.web_push.send_web_push",
        lambda *, subscription, payload: sends.append((subscription, payload)),
    )

    web_push_notifications._send_to_enabled_subscriptions(
        {"title": "Local", "body": "Done", "session_id": "ses_local", "message_id": message["id"]}
    )

    assert [send[0]["endpoint"] for send in sends] == ["https://push.example.test/local"]
    recent = web_push_notifications.recent_delivery_dispositions()
    assert recent[0]["disposition"] == web_push_notifications.WEB_PUSH_DISPOSITION_SENT
    # A local owner is locally authorized — never labeled as needing a remote
    # authorization refresh — and reports its own provider outcome.
    assert recent[0]["owners"]["local"] == {
        "policy": "local",
        "disposition": web_push_notifications.WEB_PUSH_DISPOSITION_SENT,
        "reason": "local fallback with remote access disabled",
    }


def test_owner_delivery_lock_orders_ordinary_notification_before_read_clear(
    monkeypatch,
    tmp_path,
):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    V2Config.default().save()
    ensure_sqlite_state()
    engine = create_sqlite_engine()
    now = "2026-11-11T00:00:00Z"
    endpoint = f"https://avibe.bot/api/push/apns/{'D' * 43}"
    with engine.begin() as conn:
        scope_id = upsert_scope(
            conn,
            platform="avibe",
            scope_type="project",
            native_id="proj_badge_order",
            now=now,
        )
        conn.execute(
            agent_sessions.insert().values(
                id="ses_badge_order",
                scope_id=scope_id,
                agent_backend="claude",
                agent_variant="default",
                session_anchor="ses_badge_order",
                native_session_id="",
                title="Badge order",
                status="active",
                metadata_json="{}",
                created_at=now,
                updated_at=now,
                last_active_at=now,
            )
        )
        message = messages_service.append(
            conn,
            scope_id=scope_id,
            session_id="ses_badge_order",
            platform="avibe",
            author="agent",
            source="agent",
            message_type="result",
            text="Done",
        )
        web_push_service.upsert_subscription(
            conn,
            user_key="local",
            payload={
                "endpoint": endpoint,
                "keys": {"p256dh": "native-key", "auth": "native-auth"},
            },
        )

    ordinary_started = threading.Event()
    release_ordinary = threading.Event()
    deliveries = []

    def send_ordinary(*, subscription, payload):
        ordinary_started.set()
        assert release_ordinary.wait(5)
        deliveries.append(("ordinary", payload["badge_count"]))

    def send_badge(*, subscription, badge, **_kwargs):
        deliveries.append(("badge", badge))

    monkeypatch.setattr(web_push_notifications.time, "sleep", lambda _seconds: None)
    monkeypatch.setattr(web_push_notifications, "_remote_access_enabled", lambda: False)
    monkeypatch.setattr("core.web_push.send_web_push", send_ordinary)
    monkeypatch.setattr("core.web_push.send_badge_update", send_badge)

    ordinary_thread = threading.Thread(
        target=web_push_notifications._send_to_enabled_subscriptions,
        args=(
            {
                "title": "Badge order",
                "body": "Done",
                "session_id": "ses_badge_order",
                "message_id": message["id"],
            },
        ),
    )
    ordinary_thread.start()
    assert ordinary_started.wait(5)
    # Probe the real gate from another thread while provider I/O is in
    # flight. Scheduling the badge thread second alone does not prove order.
    from storage.lock import MigrationFileLock, MigrationLockTimeout

    path = web_push_notifications._owner_delivery_lock("local").lock_path
    with pytest.raises(MigrationLockTimeout):
        with MigrationFileLock(path, timeout_seconds=0):
            pass

    with engine.begin() as conn:
        assert messages_service.mark_session_read(conn, "ses_badge_order") == 1
    badge_thread = threading.Thread(
        target=web_push_notifications._reconcile_badge_for_owner,
        args=("local", None),
    )
    badge_thread.start()
    release_ordinary.set()
    ordinary_thread.join(5)
    badge_thread.join(5)

    assert not ordinary_thread.is_alive()
    assert not badge_thread.is_alive()
    assert deliveries == [("ordinary", 1), ("badge", 0)]
    with engine.connect() as conn:
        assert web_push_service.get_last_successful_badge(
            conn,
            endpoint=endpoint,
        ) == 0
    engine.dispose()


@pytest.fixture
def local_badge(monkeypatch, tmp_path):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    V2Config.default().save()
    ensure_sqlite_state()
    engine = create_sqlite_engine()
    endpoint = f"https://avibe.bot/api/push/apns/{'D' * 43}"
    with engine.begin() as conn:
        scope = _push_session_fixture(conn, scope_native_id="proj", session_id="ordinary", title="test",
                                      now="2026-07-11T00:00:00Z")
        sub = web_push_service.upsert_subscription(conn, user_key="local", payload={
            "endpoint": endpoint, "keys": {"p256dh": "native-key", "auth": "native-auth"},
        })
        web_push_service.mark_send_success(conn, subscription=sub, endpoint=endpoint, badge_count=1)
    yield engine, endpoint, scope
    engine.dispose()


def test_clear_record_waiting_for_ordinary_push_repairs_already_read_badge(local_badge, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from contextlib import contextmanager

    engine, endpoint, scope = local_badge
    started, release, recording = threading.Event(), threading.Event(), threading.Event()
    phone = []
    lock = web_push_notifications._owner_delivery_lock

    @contextmanager
    def delivery(owner):
        # The clear has returned and is about to wait for the ordinary sender.
        if phone == [0]:
            recording.set()
        with lock(owner):
            is_push = started.is_set() and not release.is_set()
            yield
            if is_push:
                with engine.begin() as conn:
                    assert web_push_service.get_last_successful_badge(conn, endpoint=endpoint) == 1
                    assert messages_service.mark_session_read(conn, "ordinary") == 1

    def clear(*, badge, **kwargs):
        started.set()
        assert release.wait(5)
        phone.append(badge)

    def ordinary(*, payload, **kwargs):
        release.set()
        assert recording.wait(5)
        phone.append(payload["badge_count"])

    monkeypatch.setattr(web_push_notifications, "WEB_PUSH_NOTIFICATION_DELAY_SECONDS", 0)
    monkeypatch.setattr(web_push_notifications, "_remote_access_enabled", lambda: False)
    monkeypatch.setattr(web_push_notifications, "_owner_delivery_lock", delivery)
    monkeypatch.setattr("core.web_push.send_badge_update", clear)
    monkeypatch.setattr("core.web_push.send_web_push", ordinary)
    with ThreadPoolExecutor(max_workers=1) as workers:
        pending = workers.submit(web_push_notifications._reconcile_badge_for_owner, "local", None)
        try:
            assert started.wait(5)
            with engine.begin() as conn:
                msg = _append_result(conn, scope_id=scope, session_id="ordinary")
            web_push_notifications._send_to_enabled_subscriptions({"message_id": msg["id"], "session_id": "ordinary"})
        finally:
            release.set()
        pending.result(timeout=5)
    assert phone == [0, 1, 0]
    with engine.connect() as conn:
        assert web_push_service.get_last_successful_badge(conn, endpoint=endpoint) == 0


def test_web_push_test_route_releases_pool_before_provider_send(local_badge, monkeypatch):
    from tests.ui_server_test_helpers import csrf_headers
    from vibe.ui_server import app

    _, endpoint, _ = local_badge
    client = app.test_client()
    headers = csrf_headers(client)
    pool = _guard_push_pool(monkeypatch)
    sent = []

    def send(*, subscription, payload):
        assert pool.checkedout() == 0
        sent.append(payload["badge_count"])

    monkeypatch.setattr("core.web_push.send_web_push", send)
    response = client.post("/api/web-push/test", json={"endpoint": endpoint}, headers=headers)
    assert response.status_code == 200
    assert sent == [0]


def test_badge_recount_reads_fresh_preferences_without_nested_checkout(local_badge, monkeypatch):
    from core.notification_preferences import set_notification_preferences

    engine, _, scope = local_badge
    with engine.begin() as conn:
        _append_result(conn, scope_id=scope, session_id="ordinary")
    set_notification_preferences("local", {"enabled": False})
    sent = []

    def relay(*, badge, **kwargs):
        sent.append(badge)
        if len(sent) == 1:
            set_notification_preferences("local", {"enabled": True})

    _guard_push_pool(monkeypatch)
    monkeypatch.setattr("core.web_push.send_badge_update", relay)
    web_push_notifications._reconcile_badge_for_owner("local", None)
    assert sent == [0, 1]


def test_badge_recount_error_preserves_committed_success(local_badge, monkeypatch):
    engine, endpoint, _ = local_badge
    sent, recorded = [], []
    count = web_push_notifications._badge_count_for_user_key

    def recount(conn, **kwargs):
        if sent:
            with engine.connect() as reader:
                recorded.append(web_push_service.get_last_successful_badge(reader, endpoint=endpoint))
            raise RuntimeError("local recount unavailable")
        return count(conn, **kwargs)

    monkeypatch.setattr(web_push_notifications, "_badge_count_for_user_key", recount)
    monkeypatch.setattr("core.web_push.send_badge_update", lambda **kw: sent.append(kw["badge"]))
    web_push_notifications._reconcile_badge_for_owner("local", None)
    assert sent == [0]
    assert recorded == [0]
    with engine.connect() as conn:
        assert web_push_service.get_last_successful_badge(conn, endpoint=endpoint) == 0
        assert web_push_service.get_by_endpoint(conn, endpoint=endpoint)["failure_count"] == 0


@pytest.mark.parametrize("workspace_push, guest", [
    ("personal", False), ("personal", True), ("organization", False), ("", False),
], indirect=["workspace_push"])
@pytest.mark.parametrize("revoke", [False, True])
def test_badge_followup_requires_current_instance_grant(workspace_push, monkeypatch, revoke, guest):
    from storage.models import remote_access_authorizations as grants, web_push_subscriptions

    w = workspace_push
    if guest:
        w.claims.update(vibe_instance_role="member", vibe_instance_access_source="email")
        w.grant()
    endpoint = f"https://avibe.bot/api/push/apns/{'E' * 43}"
    context = context_from_session_payload({**w.claims, "sub": "alice", "email": "alice@example.test"})
    with w.engine.begin() as conn:
        conn.execute(web_push_subscriptions.update().where(web_push_subscriptions.c.id == w.sub["id"]).values(
            endpoint=endpoint))
        scope = _push_session_fixture(conn, scope_native_id="proj", session_id="ordinary", title="test",
                                      now="2026-07-11T00:00:00Z")
    sent = []

    def relay(*, badge, **kwargs):
        sent.append(badge)
        if len(sent) == 1:
            if w.config.remote_access.vibe_cloud.instance_kind == "personal":
                remote_access._replace_authorization_revision(w.config, 42)
            with w.engine.begin() as conn:
                _append_result(conn, scope_id=scope, session_id="ordinary")
                if revoke:
                    conn.execute(grants.update().values(authorization_state="revoked"))

    monkeypatch.setattr("core.web_push.send_badge_update", relay)
    web_push_notifications._reconcile_badge_for_owner("remote:alice", context)
    assert sent == ([0] if revoke or guest else [0, 1])


@pytest.mark.parametrize('guest', [False, True])
def test_badge_hold_preserves_personal_owner_and_recovers(workspace_push, monkeypatch, guest):
    from storage.models import web_push_subscriptions
    from vibe import binding_cut, binding_health

    w = workspace_push
    if guest:
        w.claims.update(vibe_instance_role='member', vibe_instance_access_source='email')
        w.grant()
    context = context_from_session_payload({**w.claims, 'sub': 'alice', 'email': 'alice@example.test'})
    with w.engine.begin() as conn:
        conn.execute(web_push_subscriptions.update().where(web_push_subscriptions.c.id == w.sub['id']).values(
            endpoint='https://avibe.bot/api/push/apns/' + 'E' * 43))
    sent = []
    monkeypatch.setattr(binding_cut, 'latest', None)
    monkeypatch.setattr('core.web_push.send_badge_update', lambda **kw: sent.append(kw['badge']))
    binding_health.observe_answer(w.config, binding_health.before_question(), ending=True)
    web_push_notifications._reconcile_badge_for_owner('remote:alice', context)
    assert sent == ([] if guest else [0])
    binding_health.observe_answer(w.config, binding_health.before_question(), ending=False)
    web_push_notifications._reconcile_badge_for_owner('remote:alice', context)
    assert sent == [0]


def test_slow_read_clear_badge_relay_does_not_block_ordinary_push_and_preserves_newer_badge(
    monkeypatch,
    tmp_path,
):
    from time import monotonic

    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    V2Config.default().save()
    ensure_sqlite_state()
    engine = create_sqlite_engine()
    now = "2026-12-22T00:00:00Z"
    endpoint = f"https://avibe.bot/api/push/apns/{'D' * 43}"
    with engine.begin() as conn:
        scope_id = upsert_scope(
            conn,
            platform="avibe",
            scope_type="project",
            native_id="proj_badge_nonblock",
            now=now,
        )
        for sid in ("ses_read_clear", "ses_new_unread"):
            conn.execute(
                agent_sessions.insert().values(
                    id=sid,
                    scope_id=scope_id,
                    agent_backend="claude",
                    agent_variant="default",
                    session_anchor=sid,
                    native_session_id="",
                    title=sid,
                    status="active",
                    metadata_json="{}",
                    created_at=now,
                    updated_at=now,
                    last_active_at=now,
                )
            )
        messages_service.append(
            conn,
            scope_id=scope_id,
            session_id="ses_read_clear",
            platform="avibe",
            author="agent",
            source="agent",
            message_type="result",
            text="Old",
        )
        subscription = web_push_service.upsert_subscription(
            conn,
            user_key="local",
            payload={
                "endpoint": endpoint,
                "keys": {"p256dh": "native-key", "auth": "native-auth"},
            },
        )
        web_push_service.mark_send_success(
            conn,
            subscription=subscription,
            endpoint=endpoint,
            badge_count=1,
        )
        assert messages_service.mark_session_read(conn, "ses_read_clear") == 1

    badge_in_flight = threading.Event()
    release_badge = threading.Event()
    badge_calls = []
    ordinary_calls = []

    def stalled_badge(*, subscription, badge, **_kwargs):
        if not badge_in_flight.is_set():
            badge_in_flight.set()
            assert release_badge.wait(5)
        badge_calls.append(badge)

    def send_ordinary(*, subscription, payload):
        ordinary_calls.append(payload["badge_count"])

    monkeypatch.setattr(web_push_notifications.time, "sleep", lambda _seconds: None)
    monkeypatch.setattr(web_push_notifications, "_remote_access_enabled", lambda: False)
    monkeypatch.setattr("core.web_push.send_badge_update", stalled_badge)
    monkeypatch.setattr("core.web_push.send_web_push", send_ordinary)

    badge_thread = threading.Thread(
        target=web_push_notifications._reconcile_badge_for_owner,
        args=("local", None),
    )
    badge_thread.start()
    try:
        assert badge_in_flight.wait(5)
        with engine.begin() as conn:
            new_msg = messages_service.append(
                conn,
                scope_id=scope_id,
                session_id="ses_new_unread",
                platform="avibe",
                author="agent",
                source="agent",
                message_type="result",
                text="New",
            )
        start = monotonic()
        web_push_notifications._send_to_enabled_subscriptions(
            {
                "title": "New",
                "body": "New",
                "session_id": "ses_new_unread",
                "message_id": new_msg["id"],
            }
        )
        elapsed = monotonic() - start
        # Ordinary push finished while the slow read-clear relay was still stalled.
        assert not release_badge.is_set()
        assert elapsed < 2.0
        assert ordinary_calls == [1]
    finally:
        release_badge.set()
    badge_thread.join(5)

    assert not badge_thread.is_alive()
    # The late clear (0) must trigger a follow-up reconciliation back to 1.
    assert badge_calls == [0, 1]
    with engine.connect() as conn:
        assert web_push_service.get_last_successful_badge(conn, endpoint=endpoint) == 1


def test_slow_read_clear_badge_relay_preserves_ordinary_push_ordering(
    monkeypatch,
    tmp_path,
):
    from storage.lock import MigrationFileLock, MigrationLockTimeout

    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    V2Config.default().save()
    ensure_sqlite_state()
    engine = create_sqlite_engine()
    now = "2026-12-22T00:00:00Z"
    endpoint = f"https://avibe.bot/api/push/apns/{'D' * 43}"
    with engine.begin() as conn:
        scope_id = upsert_scope(
            conn,
            platform="avibe",
            scope_type="project",
            native_id="proj_badge_ord_serial",
            now=now,
        )
        for sid in ("ses_rc", "ses_o1", "ses_o2"):
            conn.execute(
                agent_sessions.insert().values(
                    id=sid,
                    scope_id=scope_id,
                    agent_backend="claude",
                    agent_variant="default",
                    session_anchor=sid,
                    native_session_id="",
                    title=sid,
                    status="active",
                    metadata_json="{}",
                    created_at=now,
                    updated_at=now,
                    last_active_at=now,
                )
            )
        messages_service.append(
            conn,
            scope_id=scope_id,
            session_id="ses_rc",
            platform="avibe",
            author="agent",
            source="agent",
            message_type="result",
            text="Old",
        )
        subscription = web_push_service.upsert_subscription(
            conn,
            user_key="local",
            payload={
                "endpoint": endpoint,
                "keys": {"p256dh": "native-key", "auth": "native-auth"},
            },
        )
        web_push_service.mark_send_success(
            conn,
            subscription=subscription,
            endpoint=endpoint,
            badge_count=1,
        )
        assert messages_service.mark_session_read(conn, "ses_rc") == 1
        m1 = messages_service.append(
            conn,
            scope_id=scope_id,
            session_id="ses_o1",
            platform="avibe",
            author="agent",
            source="agent",
            message_type="result",
            text="First",
        )
        m2 = messages_service.append(
            conn,
            scope_id=scope_id,
            session_id="ses_o2",
            platform="avibe",
            author="agent",
            source="agent",
            message_type="result",
            text="Second",
        )

    badge_in_flight = threading.Event()
    release_badge = threading.Event()
    first_in_flight = threading.Event()
    release_first = threading.Event()
    events = []

    def stalled_badge(*, subscription, badge, **_kwargs):
        if not badge_in_flight.is_set():
            badge_in_flight.set()
            assert release_badge.wait(5)
        events.append(("badge", badge))

    def send_ordinary(*, subscription, payload):
        events.append(("ordinary_start", payload["session_id"]))
        if payload["session_id"] == "ses_o1":
            first_in_flight.set()
            assert release_first.wait(5)
        events.append(("ordinary_done", payload["session_id"]))

    monkeypatch.setattr(web_push_notifications.time, "sleep", lambda _seconds: None)
    monkeypatch.setattr(web_push_notifications, "_remote_access_enabled", lambda: False)
    monkeypatch.setattr("core.web_push.send_badge_update", stalled_badge)
    monkeypatch.setattr("core.web_push.send_web_push", send_ordinary)

    badge_thread = threading.Thread(
        target=web_push_notifications._reconcile_badge_for_owner,
        args=("local", None),
    )
    badge_thread.start()
    try:
        assert badge_in_flight.wait(5)
        t1 = threading.Thread(
            target=web_push_notifications._send_to_enabled_subscriptions,
            args=({"title": "1", "body": "1", "session_id": "ses_o1", "message_id": m1["id"]},),
        )
        t2 = threading.Thread(
            target=web_push_notifications._send_to_enabled_subscriptions,
            args=({"title": "2", "body": "2", "session_id": "ses_o2", "message_id": m2["id"]},),
        )
        t1.start()
        assert first_in_flight.wait(5)
        # While t1 is in flight (and badge relay is stalled), the owner lock
        # still serializes t2 behind t1.
        lock_path = web_push_notifications._owner_delivery_lock("local").lock_path
        with pytest.raises(MigrationLockTimeout):
            with MigrationFileLock(lock_path, timeout_seconds=0):
                pass
        t2.start()
        release_first.set()
        t1.join(5)
        t2.join(5)
        assert not t1.is_alive() and not t2.is_alive()
    finally:
        release_first.set()
        release_badge.set()
    badge_thread.join(5)

    assert not badge_thread.is_alive()
    assert events[:4] == [
        ("ordinary_start", "ses_o1"),
        ("ordinary_done", "ses_o1"),
        ("ordinary_start", "ses_o2"),
        ("ordinary_done", "ses_o2"),
    ]
    with engine.connect() as conn:
        assert web_push_service.get_last_successful_badge(
            conn,
            endpoint=endpoint,
        ) == 2
    engine.dispose()


def test_send_to_enabled_subscriptions_skips_local_fallback_when_remote_access_enabled(monkeypatch, tmp_path):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    ensure_sqlite_state()
    engine = create_sqlite_engine()
    now = "2026-06-04T00:00:00Z"
    with engine.begin() as conn:
        scope_id = upsert_scope(conn, platform="avibe", scope_type="project", native_id="proj_remote", now=now)
        conn.execute(
            agent_sessions.insert().values(
                id="ses_remote_unowned",
                scope_id=scope_id,
                agent_backend="claude",
                agent_variant="default",
                session_anchor="ses_remote_unowned",
                native_session_id="",
                title="Remote",
                status="active",
                metadata_json="{}",
                created_at=now,
                updated_at=now,
                last_active_at=now,
            )
        )
        message = messages_service.append(
            conn,
            scope_id=scope_id,
            session_id="ses_remote_unowned",
            platform="avibe",
            author="agent",
            source="agent",
            message_type="result",
            text="Done",
        )
        web_push_service.upsert_subscription(
            conn,
            user_key="local",
            payload={
                "endpoint": "https://push.example.test/local",
                "keys": {"p256dh": "local-key", "auth": "local-auth"},
            },
        )

    sends = []
    monkeypatch.setattr(web_push_notifications.time, "sleep", lambda _seconds: None)
    monkeypatch.setattr(web_push_notifications, "_remote_access_enabled", lambda: True)
    monkeypatch.setattr(
        "core.web_push.send_web_push",
        lambda *, subscription, payload: sends.append((subscription, payload)),
    )

    web_push_notifications._send_to_enabled_subscriptions(
        {"title": "Remote", "body": "Done", "session_id": "ses_remote_unowned", "message_id": message["id"]}
    )

    assert sends == []


def test_send_to_enabled_subscriptions_sends_terminal_error_with_owner(monkeypatch, tmp_path):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    _paired_revision_config(41, instance_kind="personal")
    ensure_sqlite_state()
    engine = create_sqlite_engine()
    now = "2026-06-04T00:00:00Z"
    with engine.begin() as conn:
        scope_id = upsert_scope(conn, platform="avibe", scope_type="project", native_id="proj_error", now=now)
        conn.execute(
            agent_sessions.insert().values(
                id="ses_error",
                scope_id=scope_id,
                agent_backend="claude",
                agent_variant="default",
                session_anchor="ses_error",
                native_session_id="",
                title="Error",
                status="active",
                metadata_json="{}",
                created_at=now,
                updated_at=now,
                last_active_at=now,
            )
        )
        messages_service.append(
            conn,
            scope_id=scope_id,
            session_id="ses_error",
            platform="avibe",
            author="user",
            source="user",
            message_type="user",
            text="Run it",
            metadata={
                "_web_push_user_key": "remote:user-a",
                "_web_push_authorization_contexts": [
                    _owner_record("remote:user-a")
                ],
            },
        )
        message = messages_service.append(
            conn,
            scope_id=scope_id,
            session_id="ses_error",
            platform="avibe",
            author="agent",
            source="agent",
            message_type="error",
            text="Failed",
            read_at=now,
        )
        web_push_service.upsert_subscription(
            conn,
            user_key="remote:user-a",
            payload={
                "endpoint": "https://push.example.test/a",
                "keys": {"p256dh": "a-key", "auth": "a-auth"},
            },
        )

    sends = []
    monkeypatch.setattr(web_push_notifications.time, "sleep", lambda _seconds: None)
    monkeypatch.setattr(
        "core.web_push.send_web_push",
        lambda *, subscription, payload: sends.append((subscription, payload)),
    )

    web_push_notifications._send_to_enabled_subscriptions(
        {"title": "Error", "body": "Failed", "session_id": "ses_error", "message_id": message["id"]}
    )

    assert [send[0]["endpoint"] for send in sends] == ["https://push.example.test/a"]


def test_send_to_enabled_subscriptions_skips_ambiguous_legacy_owner(monkeypatch, tmp_path):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    ensure_sqlite_state()
    engine = create_sqlite_engine()
    now = "2026-06-04T00:00:00Z"
    with engine.begin() as conn:
        scope_id = upsert_scope(conn, platform="avibe", scope_type="project", native_id="proj_ambiguous", now=now)
        conn.execute(
            agent_sessions.insert().values(
                id="ses_ambiguous",
                scope_id=scope_id,
                agent_backend="claude",
                agent_variant="default",
                session_anchor="ses_ambiguous",
                native_session_id="",
                title="Ambiguous",
                status="active",
                metadata_json="{}",
                created_at=now,
                updated_at=now,
                last_active_at=now,
            )
        )
        message = messages_service.append(
            conn,
            scope_id=scope_id,
            session_id="ses_ambiguous",
            platform="avibe",
            author="agent",
            source="agent",
            message_type="result",
            text="Done",
        )
        for key in ("remote:user-a", "remote:user-b"):
            web_push_service.upsert_subscription(
                conn,
                user_key=key,
                payload={
                    "endpoint": f"https://push.example.test/{key}",
                    "keys": {"p256dh": f"{key}-p256dh", "auth": f"{key}-auth"},
                },
            )

    sends = []
    monkeypatch.setattr(web_push_notifications.time, "sleep", lambda _seconds: None)
    monkeypatch.setattr(
        "core.web_push.send_web_push",
        lambda *, subscription, payload: sends.append((subscription, payload)),
    )

    web_push_notifications._send_to_enabled_subscriptions(
        {"title": "Ambiguous", "body": "Done", "session_id": "ses_ambiguous", "message_id": message["id"]}
    )

    assert sends == []


def test_web_push_does_not_mix_reconciling_personal_policy_with_ready_org_binding(
    tmp_path,
) -> None:
    """Class 2: one evaluation, one snapshot of (ready, kind, generation)."""

    config = _paired_revision_config(41, instance_kind="organization")
    record = _owner_record(
        "remote:personal-user",
        instance_id="inst-push",
    )
    # Kindless released snapshot: policy would infer Personal if the first
    # gate saw reconciling. Evaluation must not mix that with a later-ready
    # Org binding.
    from storage import remote_access_authorization_service

    started = remote_access_authorization_service.begin_instance_binding_transition(
        instance_id="inst-push",
        instance_kind="organization",
    )
    remote_access_authorization_service.complete_instance_binding_transition(
        instance_id="inst-push",
        instance_kind="organization",
        generation=started["generation"],
    )
    remote_access_authorization_service.begin_instance_binding_transition(
        instance_id="inst-push",
        instance_kind="organization",
    )
    decision = web_push_notifications._evaluate_record_authorization(
        config,
        "remote:personal-user",
        record,
    )
    # Evaluation captured reconciling: must not authorize under Personal
    # against an Org-configured pairing.
    assert not decision.authorized
    assert decision.policy != "personal" or not decision.authorized
    assert decision.disposition in {
        web_push_notifications.WEB_PUSH_DISPOSITION_CONFIG_UNAVAILABLE,
        web_push_notifications.WEB_PUSH_DISPOSITION_AUTHORIZATION_REFRESH_REQUIRED,
        web_push_notifications.WEB_PUSH_DISPOSITION_REVOKED,
    }
