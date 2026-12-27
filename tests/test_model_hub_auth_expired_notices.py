"""One owner-only workspace notice when a Hub subscription's sign-in expires."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json
import logging
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from sqlalchemy import event, literal_column, select

from config.v2_config import (
    ModelHubModelConfig,
    ModelHubSourceConfig,
    ModelHubSourceStateConfig,
    V2Config,
)
from core import web_push_notifications
from core.chat_discovery import get_state_meta
from core.handlers.model_hub import auth_expired_notices
from core.handlers.model_hub.capability_evidence import identity_digest
from core.handlers.model_hub.service import ModelHubError
from storage import (
    messages_service,
    models,
    web_push_service,
    workbench_sessions_service,
)
from storage.agent_session_rows import WORKSPACE_NOTICE_SESSION_ID, resolve_workspace_notice_session
from storage.db import get_cached_sqlite_engine
from storage.importer import ensure_sqlite_state
from tests.test_model_hub_api import _set_claude_route_fixture, _v8_renewal_fixture
from tests.test_web_push_notifications import workspace_push  # noqa: F401
from vibe.authorization import AuthorizationContext
from vibe.model_hub_runtime.adapter import CLIProxyEngineAdapter

T0 = datetime(2026, 12, 28, 3, 0, tzinfo=timezone.utc)
OAUTH_EXPIRED = "models.source.needs_action.oauth_expired"


def _sub(
    source_id: str,
    display_name: str,
    *,
    expired: bool = True,
    blocked_at: datetime | None = T0,
    generation: str | None = None,
    kind: str = "subscription",
    supply_channel: str = "hub",
    detail_key: str = OAUTH_EXPIRED,
) -> ModelHubSourceConfig:
    state = (
        ModelHubSourceStateConfig(status="needs_action", detail_key=detail_key)
        if expired
        else ModelHubSourceStateConfig(status="standby")
    )
    times = {"blocked_at": blocked_at.isoformat()} if expired and blocked_at is not None else {}
    return ModelHubSourceConfig(
        id=source_id,
        display_name=display_name,
        kind=kind,
        vendor="claude",
        protocol="anthropic",
        billing="subscription" if kind == "subscription" else "api_key",
        supply_channel=supply_channel,
        credential_ref=f"ref-{source_id}",
        credential_generation=generation,
        state=state,
        subscription_times=times,
        models=[ModelHubModelConfig(id="claude-sonnet-4-5", provenance="manual")],
    )


def _notice_rows():
    with get_cached_sqlite_engine().connect() as conn:
        return conn.execute(
            select(models.messages)
            .where(models.messages.c.session_id == WORKSPACE_NOTICE_SESSION_ID)
            .order_by(literal_column("messages.rowid").asc())
        ).mappings().all()


@pytest.fixture
def isolated_env(monkeypatch, tmp_path):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    ensure_sqlite_state()
    config = V2Config.default()
    config.language = "zh"
    config.save()
    return tmp_path


@pytest.mark.parametrize(
    ("lang", "names", "expected"),
    [
        ("zh", ["Claude"], "Claude 的登录过期了，重新登录后才能用。"),
        ("zh", ["Claude", "Codex"], "Claude、Codex 的登录过期了，重新登录后才能用。"),
        ("zh", ["Claude", "Codex", "Gemini"], "Claude、Codex、Gemini 的登录过期了，重新登录后才能用。"),
        ("zh", ["Claude", "Claude"], "Claude 的登录过期了，重新登录后才能用。"),
        ("en", ["Claude"], "The sign-in for Claude has expired. Sign in again to use it."),
        ("en", ["Claude", "Codex"], "The sign-ins for Claude and Codex have expired. Sign in again to use them."),
        ("en", ["Claude", "Codex", "Gemini"], "The sign-ins for Claude, Codex and Gemini have expired. Sign in again to use them."),
        ("en", ["Claude", "Claude", "Codex"], "The sign-ins for Claude and Codex have expired. Sign in again to use them."),
    ],
)
def test_exact_copy_both_languages_letter_by_letter(lang, names, expected):
    assert auth_expired_notices.format_notice_text(names, lang) == expected


async def test_one_pass_one_source_and_three_sources_including_spares(isolated_env, _no_background_web_push):
    # Single spare source (not in any route), zh.
    one = _sub("src-one", "Claude Pro")
    # Non-qualifying sources must be ignored.
    ignored = [
        _sub("src-no-mark", "Old Mark", blocked_at=None),
        _sub("src-native", "Native", supply_channel="native_cli"),
        _sub("src-apikey", "Key", kind="api_key"),
        _sub("src-other-err", "Other", detail_key="models.source.needs_action.invalid_api_key"),
    ]
    assert await auth_expired_notices.deliver_expired_subscription_notices([one, *ignored], now=T0)
    rows = _notice_rows()
    assert len(rows) == 1
    assert len(_no_background_web_push) == 1
    assert _no_background_web_push[0]["message_id"] == rows[0]["id"]
    assert _no_background_web_push[0]["session_id"] == WORKSPACE_NOTICE_SESSION_ID
    assert rows[0]["type"] == "notify"
    assert rows[0]["content_text"] == "Claude Pro 的登录过期了，重新登录后才能用。"
    meta = json.loads(rows[0]["metadata_json"])
    assert meta["event"] == "model_auth_expired"
    assert meta["failure_next_step"] == "models"
    assert meta["failure_source_id"] == "src-one"
    assert meta["workspace_unread"] is True
    assert "turn_id" not in meta and "failure_id" not in meta

    # Verify _message_exists uses the unscoped unique partial index rather than scanning messages.
    engine = get_cached_sqlite_engine()
    plans: list[str] = []

    def capture(_conn, cursor, sql, args, *_rest):
        plans.extend(row[3] for row in cursor.connection.execute("EXPLAIN QUERY PLAN " + sql, args))

    event.listen(engine, "before_cursor_execute", capture)
    try:
        assert auth_expired_notices._message_exists(rows[0]["native_message_id"]) is True
    finally:
        event.remove(engine, "before_cursor_execute", capture)
    assert plans and any("uq_messages_platform_native_unscoped" in step for step in plans), plans

    # Three sources in one pass after the hour, en.
    s1, s2, s3 = _sub("src-a", "Claude"), _sub("src-b", "Codex"), _sub("src-c", "Gemini")
    assert await auth_expired_notices.deliver_expired_subscription_notices(
        [one, s1, s2, s3], now=T0 + timedelta(hours=1), language="en",
    )
    rows = _notice_rows()
    assert len(rows) == 2
    assert rows[1]["content_text"] == "The sign-ins for Claude, Codex and Gemini have expired. Sign in again to use them."
    meta2 = json.loads(rows[1]["metadata_json"])
    assert meta2["event"] == "model_auth_expired"
    assert meta2["failure_next_step"] == "models"
    assert "failure_source_id" not in meta2

    # Two distinct sources sharing the same display_name: name once, no failure_source_id.
    dup1, dup2 = _sub("src-d1", "Same"), _sub("src-d2", "Same")
    assert await auth_expired_notices.deliver_expired_subscription_notices(
        [dup1, dup2], now=T0 + timedelta(hours=2), language="zh",
    )
    rows = _notice_rows()
    assert len(rows) == 3
    assert rows[2]["content_text"] == "Same 的登录过期了，重新登录后才能用。"
    assert "failure_source_id" not in json.loads(rows[2]["metadata_json"])


async def test_one_hour_throttle_coalescing_and_sign_in_before_told(isolated_env):
    a, b, c = _sub("src-a", "Claude"), _sub("src-b", "Codex"), _sub("src-c", "Gemini")

    assert await auth_expired_notices.deliver_expired_subscription_notices([a], now=T0, language="zh")
    assert len(_notice_rows()) == 1

    # Within the hour: B and C wait.
    assert not await auth_expired_notices.deliver_expired_subscription_notices(
        [a, b, c], now=T0 + timedelta(minutes=30), language="zh",
    )
    assert len(_notice_rows()) == 1

    # B signs in again before the hour is over -> only C is told at T0 + 1h.
    b_reauthed = _sub("src-b", "Codex", expired=False, generation="gen-2")
    assert await auth_expired_notices.deliver_expired_subscription_notices(
        [a, b_reauthed, c], now=T0 + timedelta(hours=1), language="zh",
    )
    rows = _notice_rows()
    assert len(rows) == 2
    assert rows[1]["content_text"] == "Gemini 的登录过期了，重新登录后才能用。"
    assert json.loads(rows[1]["metadata_json"])["failure_source_id"] == "src-c"

    # Two newly expired sources waiting through the hour stand together once the hour passes.
    d, e = _sub("src-d", "Alpha"), _sub("src-e", "Beta")
    assert not await auth_expired_notices.deliver_expired_subscription_notices(
        [d, e], now=T0 + timedelta(hours=1, minutes=45), language="en",
    )
    assert await auth_expired_notices.deliver_expired_subscription_notices(
        [d, e], now=T0 + timedelta(hours=2), language="en",
    )
    rows = _notice_rows()
    assert len(rows) == 3
    assert rows[2]["content_text"] == "The sign-ins for Alpha and Beta have expired. Sign in again to use them."
    assert "failure_source_id" not in json.loads(rows[2]["metadata_json"])


async def test_restart_between_message_and_memory_never_notifies_twice(isolated_env, monkeypatch):
    a, b = _sub("src-a", "Claude"), _sub("src-b", "Codex")

    # Crash right after persisting the message, before state_meta commits notified.
    real_confirm = auth_expired_notices._confirm
    monkeypatch.setattr(auth_expired_notices, "_confirm", lambda *args: (_ for _ in ()).throw(RuntimeError("crash")))
    with pytest.raises(RuntimeError, match="crash"):
        await auth_expired_notices.deliver_expired_subscription_notices([a], now=T0, language="zh")
    assert len(_notice_rows()) == 1
    saved = get_state_meta(auth_expired_notices.STATE_META_KEY)
    assert identity_digest(a) not in saved["notified"]
    assert saved["inflight"]["digests"] == [identity_digest(a)]

    # Restart with B also expired 10 minutes later: A is promoted (not retold), B waits out the hour.
    monkeypatch.setattr(auth_expired_notices, "_confirm", real_confirm)
    assert not await auth_expired_notices.deliver_expired_subscription_notices(
        [a, b], now=T0 + timedelta(minutes=10), language="zh",
    )
    assert len(_notice_rows()) == 1
    saved = get_state_meta(auth_expired_notices.STATE_META_KEY)
    assert identity_digest(a) in saved["notified"]
    assert saved["inflight"] is None

    # After the hour, only B is told.
    assert await auth_expired_notices.deliver_expired_subscription_notices(
        [a, b], now=T0 + timedelta(hours=1), language="zh",
    )
    rows = _notice_rows()
    assert len(rows) == 2
    assert rows[1]["content_text"] == "Codex 的登录过期了，重新登录后才能用。"


async def test_recover_and_fall_again_vs_new_sign_in_and_fall_again(isolated_env):
    login1 = _sub("src-a", "Claude", generation="gen-1")
    assert await auth_expired_notices.deliver_expired_subscription_notices([login1], now=T0, language="zh")
    assert len(_notice_rows()) == 1

    # Same login recovers, then falls again > 1 hour later: NOT told twice.
    recovered = replace(login1, state=ModelHubSourceStateConfig(status="standby"), subscription_times={})
    assert not await auth_expired_notices.deliver_expired_subscription_notices(
        [recovered], now=T0 + timedelta(minutes=20), language="zh",
    )
    fell_again = replace(
        recovered,
        state=ModelHubSourceStateConfig(status="needs_action", detail_key=OAUTH_EXPIRED),
        subscription_times={"blocked_at": (T0 + timedelta(hours=2)).isoformat()},
    )
    assert identity_digest(fell_again) == identity_digest(login1)
    assert not await auth_expired_notices.deliver_expired_subscription_notices(
        [fell_again], now=T0 + timedelta(hours=2), language="zh",
    )
    assert len(_notice_rows()) == 1

    # New sign-in (new credential_generation -> new identity_digest) falls again: IS told.
    login2 = _sub("src-a", "Claude", generation="gen-2", blocked_at=T0 + timedelta(hours=3))
    assert identity_digest(login2) != identity_digest(login1)
    assert await auth_expired_notices.deliver_expired_subscription_notices(
        [login2], now=T0 + timedelta(hours=3), language="zh",
    )
    assert len(_notice_rows()) == 2


async def test_background_discovery_loop_notifies_after_subscription_check(isolated_env, monkeypatch, tmp_path):
    from core.handlers.model_hub import service as hub_service_mod

    service, store, adapter, source = _v8_renewal_fixture(tmp_path)
    grants = adapter.subscription_renewal_mark.__self__.state_store
    grants.write_oauth_auth_file("fixture.json", {
        "type": "claude",
        "prefix": grants.credential_metadata(source.credential_ref)["prefix"],
    })
    store.config.sources[0] = replace(source, display_name="Claude Sub")
    service.now = lambda: T0
    row = dict(
        provider="claude",
        name="fixture.json",
        requires_sign_in=True,
        renewal_state="expired_sign_in_required",
        renewal_event={"occurred_at": (T0 - timedelta(minutes=1)).isoformat()},
    )
    client = Mock()
    client.credential_inventory_v8.return_value = {"files": [row]}
    runtime = CLIProxyEngineAdapter(supervisor=SimpleNamespace(state_store=grants, client_if_running=lambda: client), state_store=grants)
    adapter.subscription_sign_in_required = runtime.subscription_sign_in_required
    monkeypatch.setattr(hub_service_mod, "_BACKGROUND_DISCOVERY_TICK", timedelta(milliseconds=10))

    ticks = 0
    done = asyncio.Event()
    stopping = asyncio.Event()

    async def fake_refresh(*_a, **_kw):
        nonlocal ticks
        ticks += 1
        if ticks >= 2:
            stopping.set()
            done.set()

    monkeypatch.setattr(service, "_refresh_due_sources_logged", fake_refresh)
    loop_task = asyncio.create_task(service._background_discovery_loop(stopping))
    await asyncio.wait_for(done.wait(), timeout=5)
    await loop_task

    assert store.load().sources[0].state.detail_key == OAUTH_EXPIRED
    assert "blocked_at" in store.load().sources[0].subscription_times
    rows = _notice_rows()
    assert len(rows) == 1
    assert rows[0]["content_text"] == "Claude Sub 的登录过期了，重新登录后才能用。"


@pytest.mark.parametrize(
    "step",
    ["load", "read_meta", "write_inflight", "workspace_session", "persist_raise", "persist_sink", "confirm"],
)
async def test_fault_at_every_step_leaves_mark_and_route_untouched(isolated_env, monkeypatch, tmp_path, caplog, step):
    service, store, _adapter, source = _v8_renewal_fixture(tmp_path)
    model = source.models[0].id
    _set_claude_route_fixture(store, (source.id,), model)
    marked = replace(
        source,
        display_name="SecretSourceName",
        state=ModelHubSourceStateConfig(status="needs_action", detail_key=OAUTH_EXPIRED),
        subscription_times={"blocked_at": T0.isoformat()},
    )
    store.config.sources[0] = marked
    service.now = lambda: T0
    before = store.load().to_payload()

    def boom(*_args, **_kwargs):
        raise RuntimeError("sensitive-payload-token-xyz")

    with monkeypatch.context() as fault:
        if step == "load":
            fault.setattr(store, "load", boom)
        elif step == "read_meta":
            fault.setattr(auth_expired_notices, "get_state_meta", boom)
        elif step == "write_inflight":
            fault.setattr(auth_expired_notices, "set_state_meta", boom)
        elif step == "workspace_session":
            fault.setattr("core.storage_notices._workspace_session", boom)
        elif step == "persist_raise":
            async def fail_persist(*_a, **_kw):
                raise RuntimeError("sensitive-payload-token-xyz")
            fault.setattr("core.message_mirror.persist_agent_message_async", fail_persist)
        elif step == "persist_sink":
            async def sink_persist(*_a, error_sink=None, **_kw):
                if error_sink is not None:
                    error_sink.append(RuntimeError("sensitive-payload-token-xyz"))
                return None
            fault.setattr("core.message_mirror.persist_agent_message_async", sink_persist)
        elif step == "confirm":
            fault.setattr(auth_expired_notices, "_confirm", boom)

        with caplog.at_level(logging.WARNING, logger="core.handlers.model_hub.service"):
            await service._notify_expired_subscriptions_logged()

    # One payload-free log line; no source name or error text leaked.
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert "RuntimeError" in warnings[0]
    assert "sensitive-payload-token-xyz" not in warnings[0]
    assert "SecretSourceName" not in warnings[0]

    # Mark and route remain completely untouched.
    assert store.load().to_payload() == before
    with pytest.raises(ModelHubError) as error:
        await service.resolve(backend="claude", model_id=model, request={})
    assert error.value.status == 409

    # Once the fault clears, the next pass completes cleanly with exactly one notice.
    await service._notify_expired_subscriptions_logged()
    assert len(_notice_rows()) == 1


@pytest.mark.real_web_push_sender
@pytest.mark.parametrize("workspace_push", ["personal", "organization"], indirect=True)
def test_push_goes_once_to_owner_only_and_member_gets_neither_push_nor_message(workspace_push):
    w = workspace_push
    with w.engine.begin() as conn:
        msg = messages_service.append(
            conn,
            scope_id=None,
            session_id=w.sid,
            platform="avibe",
            author="agent",
            source="agent",
            message_type="notify",
            text="Claude 的登录过期了，重新登录后才能用。",
            metadata={"event": "model_auth_expired", "failure_next_step": "models", "failure_source_id": "src-1"},
        )
        # Other workspace messages must still NOT pass the push gate.
        other_plain = messages_service.append(
            conn,
            scope_id=None,
            session_id=w.sid,
            platform="avibe",
            author="agent",
            source="agent",
            message_type="notify",
            text="Mail key changed",
            metadata={},
        )
        unmarked_failure = messages_service.append(
            conn,
            scope_id=None,
            session_id=w.sid,
            platform="avibe",
            author="agent",
            source="agent",
            message_type="notify",
            text="Unmarked failure",
            metadata={"event": "backend_failure"},
        )

    assert web_push_notifications._is_notifiable_message("notify", {"event": "model_auth_expired"}) is True
    assert web_push_notifications._is_notifiable_message("notify", {}) is False

    # Other workspace messages send nothing.
    w.send({"message_id": other_plain["id"], "session_id": w.sid, "title": "工作区通知"})
    w.send({"message_id": unmarked_failure["id"], "session_id": w.sid, "title": "工作区通知"})
    assert not w.sent

    # The expired-auth notice sends exactly ONE push, to the instance owner (remote:alice), never remote:bob.
    w.send({"message_id": msg["id"], "session_id": w.sid, "title": "工作区通知"})
    assert len(w.sent) == 1
    assert w.sent[0]["subscription"]["user_key"] == "remote:alice"
    assert w.sent[0]["payload"]["body"] == "Claude 的登录过期了，重新登录后才能用。"

    # A member or viewer gets no push; a non-managing viewer also cannot read the workspace Session.
    for non_owner_role in ("member", "viewer"):
        w.grant(vibe_instance_role=non_owner_role)
        w.send({"message_id": msg["id"], "session_id": w.sid, "title": "工作区通知"})
    assert len(w.sent) == 1

    viewer_ctx = AuthorizationContext(
        is_remote=True,
        subject="bob",
        instance_role="viewer",
        instance_access_source="organization_group",
        instance_kind="organization",
        instance_id="inst-push",
    )
    owner_ctx = AuthorizationContext(
        is_remote=True,
        subject="alice",
        instance_role="owner",
        instance_access_source="owner",
        instance_kind="organization",
        instance_id="inst-push",
    )
    with w.engine.connect() as conn:
        with pytest.raises(LookupError):
            workbench_sessions_service.get_session(conn, w.sid, authorization_context=viewer_ctx)
        viewer_inbox = messages_service.list_inbox_sessions(
            conn, scope_ids=["project:other"], include_visible_bots=False, authorization_context=viewer_ctx,
        )
        assert all(row["session_id"] != w.sid for row in viewer_inbox["sessions"])

        owner_session = workbench_sessions_service.get_session(conn, w.sid, authorization_context=owner_ctx)
        assert owner_session["id"] == w.sid
        owner_inbox = messages_service.list_inbox_sessions(
            conn, scope_ids=None, include_visible_bots=True, authorization_context=owner_ctx,
        )
        assert any(row["session_id"] == w.sid for row in owner_inbox["sessions"])


@pytest.mark.real_web_push_sender
def test_local_unbound_install_sends_one_push_to_local_owner(isolated_env, monkeypatch):
    sent: list[dict] = []
    monkeypatch.setattr(web_push_notifications, "WEB_PUSH_NOTIFICATION_DELAY_SECONDS", 0)
    monkeypatch.setattr("core.web_push.send_web_push", lambda **kwargs: sent.append(kwargs))
    engine = get_cached_sqlite_engine()
    with engine.begin() as conn:
        sid = resolve_workspace_notice_session(conn)
        web_push_service.upsert_subscription(
            conn, user_key="local", payload={"endpoint": "https://push.example.test/local", "keys": {"auth": "a", "p256dh": "p"}},
        )
        msg = messages_service.append(
            conn,
            scope_id=None,
            session_id=sid,
            platform="avibe",
            author="agent",
            source="agent",
            message_type="notify",
            text="The sign-in for Claude has expired. Sign in again to use it.",
            metadata={"event": "model_auth_expired", "failure_next_step": "models", "failure_source_id": "src-1"},
        )
    assert web_push_notifications._send_to_enabled_subscriptions({"message_id": msg["id"], "session_id": sid, "title": "Workspace"}) is True
    assert len(sent) == 1
    assert sent[0]["subscription"]["user_key"] == "local"
    assert sent[0]["payload"]["body"] == "The sign-in for Claude has expired. Sign in again to use it."
