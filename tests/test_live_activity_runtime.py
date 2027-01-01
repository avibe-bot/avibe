"""I5: real SQLite tracking and public HTTP lifecycle, with only relay IO replaced."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone

import pytest
from sqlalchemy import select

from storage import message_deliveries, web_push_service
from storage.db import create_sqlite_engine
from storage.importer import ensure_sqlite_state
from storage.models import session_turns, web_push_subscriptions
from tests.test_turn_last_reply_store import _seed, SESSION, TURN
from tests.ui_server_test_helpers import csrf_headers

REGISTRATION = "r" * 43
TOKEN = "ab" * 32
BODY = {
    "session_id": SESSION, "turn_id": TURN, "push_registration_id": REGISTRATION, "activity_token": TOKEN,
    "requested_at": int(datetime.now(timezone.utc).timestamp()),
}


@pytest.fixture
def state():
    from config.v2_config import V2Config

    V2Config.default().save()
    ensure_sqlite_state()
    engine = create_sqlite_engine()
    with engine.begin() as conn:
        starting = _seed(conn)
        message_deliveries.bind_native_start(
            conn,
            TURN,
            expected_version=starting["version"],
            runtime_key="runtime",
            runtime_turn_id=TURN,
            native_turn_id=TURN,
        )
        web_push_service.upsert_subscription(
            conn,
            user_key="local",
            payload={
                "endpoint": f"https://avibe.bot/api/push/apns/{REGISTRATION}",
                "keys": {"p256dh": "test", "auth": "test"},
            },
        )
    yield engine
    engine.dispose()


def service_for(engine):
    from core.live_activities import LiveActivityService

    now = [int(datetime.now(timezone.utc).timestamp())]
    sent = []
    service = LiveActivityService(engine=engine, clock=lambda: now[0], sender=lambda **kw: sent.append(kw["body"]))
    return service, now, sent


@pytest.mark.parametrize("stop_reason", ["instance_switch", "replaced"])
def test_public_http_register_rotate_end_and_owner_isolation(state, monkeypatch, stop_reason):
    from vibe import internal_client, ui_server

    service, now, sent = service_for(state)
    monkeypatch.setattr(internal_client, "live_activity_request", service.handle)
    client = ui_server.app.test_client()
    headers = csrf_headers(client)
    base = "/api/web-push/live-activities"
    response = client.get(f"{base}/turn?session_id={SESSION}")
    assert response.status_code == 200
    assert response.get_json()["turn"]["turn_id"] == TURN
    response = client.put(f"{base}/activity-1", json=BODY, headers=headers)
    assert response.status_code == 200
    assert response.get_json()["activity"]["phase"] == "working"
    assert sent == []
    response = client.put(f"{base}/activity-1", json={**BODY, "activity_token": "cd" * 32}, headers=headers)
    assert response.status_code == 200
    monkeypatch.setattr(ui_server, "_web_push_user_key", lambda: "remote:other")
    assert client.get(f"{base}/activity-1").status_code == 404
    assert client.put(f"{base}/activity-2", json=BODY, headers=headers).status_code == 403
    monkeypatch.setattr(ui_server, "_web_push_user_key", lambda: "local")
    response = client.delete(f"{base}/activity-1", json={"reason": stop_reason}, headers=headers)
    assert response.status_code == 200
    assert response.get_json()["stopped"] is True
    assert client.get(f"{base}/activity-1").get_json()["activity"]["status"] == "stopped"
    from storage.live_activity_service import get
    with state.connect() as conn:
        assert get(conn, "activity-1")["stop_reason"] == stop_reason
    assert client.delete(
        f"{base}/activity-1", json={"reason": stop_reason}, headers=headers
    ).get_json()["stopped"] is False
    assert client.put(f"{base}/activity-1", json=BODY, headers=headers).get_json()["activity"]["status"] == "stopped"
    assert client.put(
        f"{base}/activity-1", json={**BODY, "activity_token": "ef" * 32}, headers=headers
    ).get_json()["activity"]["status"] == "stopped"


@pytest.mark.asyncio
@pytest.mark.parametrize('outcome', ['update', 'end', 'retry', 'gone_before_retirement'])
async def test_retirement_wins_over_live_activity_result(state, monkeypatch, outcome):
    from types import SimpleNamespace
    import httpx
    from core import web_push_notifications as notifications
    from storage import device_registry

    owner = 'remote:reader'
    with state.begin() as conn:
        conn.execute(web_push_subscriptions.update().values(user_key=owner))
    monkeypatch.setattr(notifications, '_resolve_owner_authorization_decisions', lambda *a, **kw: {
        owner: SimpleNamespace(authorized=True, context=None)
    })
    service, now, sent = service_for(state)
    assert (await service.handle('put', owner, 'old', BODY))['body']['activity']['status'] == 'tracking'
    service.pending_question = lambda _: True
    if outcome == 'end':
        with state.begin() as conn:
            message_deliveries.terminalize_turn(conn, TURN, outcome='completed', settled_by='terminal_result',
                                              evidence_kind='test')

    def retire():
        device_registry.retire_binding('old-registry', now=now[0])
        with state.begin() as conn:
            web_push_service.upsert_subscription(conn, user_key=owner, payload={
                'endpoint': f'https://avibe.bot/api/push/apns/{REGISTRATION}',
                'keys': {'p256dh': 'test', 'auth': 'test'}})

    def send(**kw):
        sent.append(kw['body'])
        if outcome == 'gone_before_retirement':
            response = httpx.Response(410, json={'error': 'activity_token_gone'},
                                      request=httpx.Request('POST', 'https://relay.invalid'))
            raise httpx.HTTPStatusError('gone', request=response.request, response=response)
        # The relay completed its IO. A separate connection publishes retirement
        # before the controller can write this result, then the phone enrolls again.
        retire()
        if outcome == 'retry':
            raise TimeoutError

    service.sender = send
    await service.tick()
    if outcome == 'gone_before_retirement':
        assert service._read('old')['stop_reason'] == 'token_gone'
        retire()
    row = service._read('old')
    assert (row['status'], row['stop_reason'], row['retry_count']) == ('stopped', 'registration_unavailable', 0)
    assert row['pending_state'] is None
    rotated = await service.handle('put', owner, 'old', {**BODY, 'activity_token': 'cd' * 32})
    assert rotated['body']['activity']['status'] == 'stopped'
    now[0] += 1000
    await service.tick()
    assert len(sent) == 1


@pytest.mark.asyncio
async def test_publisher_phase_heartbeat_terminal_and_restart(state):
    service, now, sent = service_for(state)
    await service.handle("put", "local", "activity-1", BODY)
    await service.tick()
    assert sent == []
    now[0] += 900
    await service.tick()
    assert sent[-1]["priority"] == 5
    assert sent[-1]["stale_at"] == now[0] + 2400
    service.pending_question = lambda sid: sid == SESSION
    await service.tick()
    assert sent[-1]["phase"] == "needsYou"
    assert sent[-1]["alert"] == "needsYou"
    assert sent[-1]["timestamp"] > sent[-2]["timestamp"]
    restarted, _, _ = service_for(state)
    restarted.clock = service.clock
    restarted.sender = service.sender
    restarted.pending_question = service.pending_question
    await restarted.tick()
    assert len(sent) == 2
    with state.begin() as conn:
        message_deliveries.terminalize_turn(
            conn, TURN, outcome="completed", settled_by="terminal_result", evidence_kind="test"
        )
    await restarted.tick()
    assert sent[-1]["event"] == "end"
    assert sent[-1]["dismiss_at"] == sent[-1]["ended_at"] + 3600
    await restarted.tick()
    assert len(sent) == 3
    result = await restarted.handle("get", "local", "activity-1", {})
    assert result["body"]["activity"]["status"] == "ended"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "outcome,phase", [("completed", "done"), ("failed", "failed"), ("canceled", "stopped"), ("not_written", "failed")]
)
async def test_terminal_race_has_ended_state_and_no_start_push(state, outcome, phase):
    service, _, sent = service_for(state)
    with state.begin() as conn:
        # not_written is a pre-acceptance terminal; use its real state transition.
        if outcome == "not_written":
            conn.execute(
                session_turns.update()
                .where(session_turns.c.id == TURN)
                .values(
                    state="starting",
                    start_receipt_outcome=None,
                )
            )
        message_deliveries.terminalize_turn(
            conn, TURN, outcome=outcome, settled_by="terminal_result", evidence_kind="test"
        )
    result = await service.handle("put", "local", "activity-raced", BODY)
    assert result["status_code"] == 409
    assert result["body"]["activity"]["phase"] == phase
    assert result["body"]["activity"]["status"] == "ended"
    await service.tick()
    assert sent == []


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["vault_requester", "vault_delivery", "question"])
async def test_every_owner_request_source_uses_the_same_phase_projection(state, source):
    import json
    from types import SimpleNamespace
    from core.live_activities import controller_pending_question
    from modules.agents.question_ui import QuestionUIHandler, PendingQuestion
    from storage.models import vault_requests
    from tests.test_session_delivery_fsm import _context

    service, _, sent = service_for(state)
    await service.handle("put", "local", "activity-1", BODY)
    controller = SimpleNamespace(
        agent_service=SimpleNamespace(agents={}, _turn_gates={})
    )
    clear = lambda: None
    if source.startswith("vault_"):
        with state.begin() as conn:
            conn.execute(
                vault_requests.insert().values(
                    id="request-1",
                    request_type="access",
                    status="pending",
                    created_at="2026-11-20T00:00:00Z",
                    **{source.removeprefix("vault_"): json.dumps({"session_id": SESSION})},
                )
            )

        def clear():
            with state.begin() as conn:
                conn.execute(vault_requests.update().values(status="approved"))
    else:
        # The backend's key differs from the durable Session id.
        handler = QuestionUIHandler(controller, None, None, "test")
        handler.set_pending(
            "backend-key",
            PendingQuestion(questions=[], prompt_text="Continue?", option_labels=[], base_session_id="backend-key"),
        )
        agent = SimpleNamespace(_question_handler=handler)
        controller.agent_service.agents = {"claude": agent}
        controller.agent_service._turn_gates = {
            "runtime": SimpleNamespace(
                token="active-token",
                agent=agent,
                backend="claude",
                request=SimpleNamespace(base_session_id="backend-key", context=_context(SESSION)),
            )
        }
        clear = lambda: handler.pop_pending("backend-key")
    service.pending_question = lambda sid: controller_pending_question(controller, sid)
    await service.tick()
    assert sent[-1]["phase"] == "needsYou"
    assert sent[-1]["alert"] == "needsYou"
    clear()
    await service.tick()
    assert sent[-1]["phase"] == "working"
    assert "alert" not in sent[-1]


@pytest.mark.asyncio
async def test_expiration_replacement_conflict_and_device_token_survives_410(state):
    import httpx

    service, now, sent = service_for(state)
    assert (await service.handle("put", "local", "activity-1", BODY))["status_code"] == 200
    assert (await service.handle("put", "local", "activity-1", {**BODY, "turn_id": "other"}))["status_code"] == 409
    await service.handle("put", "local", "activity-2", BODY)
    assert (await service.handle("get", "local", "activity-1", {}))["body"]["activity"]["status"] == "stopped"

    def gone(**kwargs):
        response = httpx.Response(410, request=httpx.Request("POST", "https://avibe.bot"))
        raise httpx.HTTPStatusError("gone", request=response.request, response=response)

    service.sender = gone
    service.pending_question = lambda sid: True
    await service.tick()
    assert (await service.handle("get", "local", "activity-2", {}))["body"]["activity"]["status"] == "stopped"
    with state.connect() as conn:
        assert conn.execute(select(web_push_subscriptions.c.enabled)).scalar_one() == 1
    await service.handle("put", "local", "activity-3", BODY)
    now[0] += 28800
    service.sender = lambda **kwargs: sent.append(kwargs)
    await service.tick()
    assert sent == []
    assert (await service.handle("get", "local", "activity-3", {}))["body"]["activity"]["status"] == "stopped"


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [429, 503, 400])
async def test_phase_retry_is_bounded_and_honors_retry_after_across_restart(state, status):
    import httpx

    service, now, _ = service_for(state)
    await service.handle("put", "local", "activity-1", BODY)
    sent = []

    def failed(**kwargs):
        sent.append(kwargs["body"])
        response = httpx.Response(
            status, headers={"Retry-After": "30"}, request=httpx.Request("POST", "https://avibe.bot")
        )
        raise httpx.HTTPStatusError("retry", request=response.request, response=response)

    service.sender = failed
    service.pending_question = lambda sid: True
    await service.tick()
    await service.tick()
    assert len(sent) == 1
    # A fresh service reads retry bounds and time from SQLite.
    restarted, _, _ = service_for(state)
    restarted.clock, restarted.sender, restarted.pending_question = service.clock, failed, service.pending_question
    for _ in range(6):
        now[0] += 30
        await restarted.tick()
    assert len(sent) == (4 if status in {429, 503} else 1)
    assert len({body["timestamp"] for body in sent}) == len(sent)


@pytest.mark.asyncio
async def test_failed_heartbeat_is_pending_and_retried_at_low_priority(state):
    import httpx

    service, now, _ = service_for(state)
    await service.handle("put", "local", "activity-1", BODY)
    sent = []

    def failed(**kwargs):
        sent.append(kwargs["body"])
        response = httpx.Response(503, request=httpx.Request("POST", "https://avibe.bot"))
        raise httpx.HTTPStatusError("unavailable", request=response.request, response=response)

    service.sender = failed
    now[0] += 900
    await service.tick()
    now[0] += 30
    await service.tick()
    assert len(sent) == 2 and all(body["priority"] == 5 and "alert" not in body for body in sent)


@pytest.mark.asyncio
async def test_delete_joins_an_inflight_send_then_no_push_follows(state):
    import threading

    service, now, sent = service_for(state)
    await service.handle("put", "local", "activity-1", BODY)
    entered, release = threading.Event(), threading.Event()

    def send(**kwargs):
        entered.set()
        assert release.wait(3)
        sent.append(kwargs["body"])

    service.sender = send
    service.pending_question = lambda sid: True
    publishing = asyncio.create_task(service.tick())
    assert await asyncio.to_thread(entered.wait, 3)
    stopping = asyncio.create_task(service.handle("delete", "local", "activity-1", {"reason": "dismissed"}))
    await asyncio.sleep(0)
    assert not stopping.done()
    release.set()
    await publishing
    assert (await stopping)["body"]["stopped"] is True
    now[0] += 1800
    await service.tick()
    assert len(sent) == 1


def test_public_http_validates_inputs_and_session_visibility(state, monkeypatch):
    from vibe import internal_client, ui_server

    service, _, _ = service_for(state)
    monkeypatch.setattr(internal_client, "live_activity_request", service.handle)
    client = ui_server.app.test_client()
    headers = csrf_headers(client)
    base = "/api/web-push/live-activities"
    assert client.get(f"{base}/turn?session_id=missing").status_code == 404
    assert client.get(f"{base}/turn").status_code == 400
    for payload in [
        [],
        {},
        {**BODY, "extra": "name"},
        {**BODY, "activity_token": "UPPERCASE"},
        {**BODY, "push_registration_id": []},
    ]:
        assert client.put(f"{base}/valid", json=payload, headers=headers).status_code == 400
    assert client.delete(f"{base}/valid", json={"reason": []}, headers=headers).status_code == 400
    assert client.put(f"{base}/valid", json=BODY).status_code == 403

    async def unavailable(*args, **kwargs):
        raise internal_client.InternalServerUnavailable("offline")

    monkeypatch.setattr(internal_client, "live_activity_request", unavailable)
    assert client.get(f"{base}/turn?session_id={SESSION}").status_code == 503


def test_relay_requests_use_frozen_vectors_and_do_not_expose_registration(caplog):
    import json
    import logging
    from pathlib import Path
    import httpx
    from core.web_push import send_live_activity_update
    from tests.test_web_push_service import _test_badge_vapid_keys

    vectors = json.loads((Path(__file__).parent / "fixtures/live_activity/contract_vectors.json").read_text())
    caplog.set_level(logging.INFO, logger="httpx")
    seen = []

    def relay(request):
        seen.append(request)
        return httpx.Response(201, json={"ok": True, "registration_id": REGISTRATION, "apns_status": 200})

    with httpx.Client(transport=httpx.MockTransport(relay)) as client:
        for case in vectors["relay_cases"]:
            send_live_activity_update(
                subscription={"endpoint": f"https://avibe.bot/api/push/apns/{REGISTRATION}"},
                body=case["request"],
                vapid_keys=_test_badge_vapid_keys(),
                client=client,
            )
            assert json.loads(seen[-1].content) == case["request"]
            assert seen[-1].headers["authorization"].startswith("vapid t=")
    assert REGISTRATION not in caplog.text
    assert TOKEN not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("role, source, updates, status", [
    ("owner", "owner", 2, "tracking"),
    ("member", "email", 1, "stopped"),
])
async def test_personal_activity_after_revision_change(state, role, source, updates, status):
    from tests.test_web_push_notifications import _paired_revision_config, _remote_authorization_record
    from vibe import remote_access

    config = _paired_revision_config(41, instance_kind="personal")
    service, _, sent = service_for(state)
    key = "remote:reader"
    record = _remote_authorization_record(
        key, instance_kind="personal", instance_role=role, instance_access_source=source, authorization_revision=41,
    )
    with state.begin() as conn:
        conn.execute(web_push_subscriptions.update().values(user_key=key))
    await service.handle("put", key, "activity-1", BODY, authorization=record)
    service.pending_question = lambda sid: True
    await service.tick()
    assert len(sent) == 1

    remote_access._replace_authorization_revision(config, 42)
    service.pending_question = lambda sid: False
    await service.tick()
    activity = (await service.handle("get", key, "activity-1", {}))["body"]["activity"]
    assert len(sent) == updates
    assert activity["status"] == status


@pytest.mark.asyncio
async def test_member_activity_cut_after_preparation_defers_until_release(state, monkeypatch):
    from storage import web_push_cutover
    from tests.test_web_push_notifications import _paired_revision_config, _remote_authorization_record
    from vibe import binding_cut, binding_health

    config = _paired_revision_config(41, instance_kind='personal')
    monkeypatch.setattr(binding_cut, 'latest', None)
    service, _, sent = service_for(state)
    key = 'remote:reader'
    record = _remote_authorization_record(key, instance_kind='personal', instance_role='member',
                                          instance_access_source='email', authorization_revision=41)
    with state.begin() as conn:
        conn.execute(web_push_subscriptions.update().values(user_key=key))
    await service.handle('put', key, 'activity-1', BODY, authorization=record)
    service.pending_question = lambda _: True
    dispatch = web_push_cutover.may_dispatch

    def during_dispatch(*args):
        binding_health.observe_answer(config, binding_health.before_question(), ending=True)
        return dispatch(*args)

    with monkeypatch.context() as mp:
        mp.setattr(web_push_cutover, 'may_dispatch', during_dispatch)
        await service.tick()
    assert binding_health.member_push_held(config) and not sent
    binding_health.observe_answer(config, binding_health.before_question(), ending=False)
    await service.tick()
    assert len(sent) == 1


@pytest.mark.asyncio
async def test_current_project_and_remote_authority_are_rechecked_before_sending(state, monkeypatch):
    from core import web_push_notifications
    from storage import project_access_service
    from tests.test_web_push_notifications import _paired_revision_config
    from vibe.authorization import AuthorizationContext

    _paired_revision_config(41, instance_kind="organization")
    service, now, sent = service_for(state)
    owner = "remote:reader"
    context = AuthorizationContext(
        instance_role="viewer",
        subject="reader",
        email="member@example.com",
        instance_access_source="email",
        organization_id="org_1",
        organization_member_id="member_1",
        organization_role="member",
        instance_kind="organization",
        authorization_revision=41,
        claims_issued_at=now[0],
        is_remote=True,
    )
    with state.begin() as conn:
        conn.execute(web_push_subscriptions.update().values(user_key=owner))
        assert (
            project_access_service.apply_project_access_intent(
                conn,
                {
                    "project_id": "proj_last_reply",
                    "revision": 1,
                    "mode": "restricted",
                    "bindings": [
                        {"principal_kind": "email", "principal_value": "member@example.com", "access_role": "viewer"}
                    ],
                },
            ).outcome
            == "applied"
        )
    record = web_push_notifications.web_push_authorization_context_record(owner, context)
    await service.handle("put", owner, "activity-1", BODY, authorization=record)
    service.pending_question = lambda sid: True
    await service.tick()
    assert len(sent) == 1
    with state.begin() as conn:
        assert (
            project_access_service.apply_project_access_intent(
                conn,
                {
                    "project_id": "proj_last_reply",
                    "revision": 2,
                    "mode": "restricted",
                    "bindings": [],
                },
            ).outcome
            == "applied"
        )
    service.pending_question = lambda sid: False
    await service.tick()
    assert len(sent) == 1
    assert (await service.handle("get", owner, "activity-1", {}))["body"]["activity"]["status"] == "stopped"


@pytest.mark.asyncio
async def test_internal_http_reaches_the_controller_owner_with_real_storage(state):
    import httpx
    from core import internal_server
    from tests.test_internal_server import _build_controller_double

    controller = _build_controller_double()
    service, _, sent = service_for(state)
    controller.live_activity_service = service
    app = internal_server.create_app(controller, instance_id="test-instance", bearer_token="test-bearer")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        body = {"operation": "put", "owner": "local", "activity_id": "activity-1", "payload": BODY}
        assert (await client.post("/internal/live-activities", json=body)).status_code == 401
        response = await client.post(
            "/internal/live-activities", json=body, headers={"Authorization": "Bearer test-bearer"}
        )
        assert response.status_code == 200
        assert response.json()["body"]["activity"]["status"] == "tracking"
        assert sent == []


def test_public_http_session_access_is_404_for_a_viewer_outside_the_project(state, monkeypatch):
    from storage import project_access_service
    from vibe import internal_client, ui_server
    from vibe.authorization import AuthorizationContext
    from vibe.ui_compat import g

    service, _, _ = service_for(state)
    monkeypatch.setattr(internal_client, "live_activity_request", service.handle)
    with state.begin() as conn:
        assert (
            project_access_service.apply_project_access_intent(
                conn,
                {
                    "project_id": "proj_last_reply",
                    "revision": 1,
                    "mode": "restricted",
                    "bindings": [],
                },
            ).outcome
            == "applied"
        )
    context = AuthorizationContext(instance_role="viewer", subject="reader", is_remote=True)
    # The HTTP auth layer has already resolved the caller; test its session-read boundary.
    original = ui_server._live_activity_http

    async def as_viewer(*args, **kwargs):
        g.authorization_context = context
        return await original(*args, **kwargs)

    monkeypatch.setattr(ui_server, "_live_activity_http", as_viewer)
    client = ui_server.app.test_client()
    headers = csrf_headers(client)
    assert client.get(f"/api/web-push/live-activities/turn?session_id={SESSION}").status_code == 404
    assert client.put("/api/web-push/live-activities/activity-1", json=BODY, headers=headers).status_code == 404


@pytest.mark.asyncio
async def test_a_terminal_outage_keeps_one_pending_end_until_a_later_heartbeat_accepts_it(state):
    import httpx
    from storage import live_activity_service as tracking_store

    service, now, sent = service_for(state)
    await service.handle("put", "local", "activity-1", BODY)
    with state.begin() as conn:
        message_deliveries.terminalize_turn(
            conn, TURN, outcome="completed", settled_by="terminal_result", evidence_kind="test"
        )

    def unavailable(**kwargs):
        sent.append(kwargs["body"])
        raise httpx.ReadTimeout("no answer")

    service.sender = unavailable
    for _ in range(4):
        await service.tick()
        now[0] += 5
    with state.connect() as conn:
        row = tracking_store.get(conn, "activity-1")
        assert row["pending_state"] is not None
        assert row["status"] == "tracking"
    assert len(sent) == 4
    await service.tick()
    assert len(sent) == 4
    now[0] += 900
    service.sender = lambda **kwargs: sent.append(kwargs["body"])
    await service.tick()
    assert len(sent) == 5
    assert all(body["event"] == "end" for body in sent)
    # Lost responses permit duplicate wire delivery, but never a second terminal state.
    assert len({(body["phase"], body["started_at"], body["ended_at"]) for body in sent}) == 1
    assert all(left["timestamp"] < right["timestamp"] for left, right in zip(sent, sent[1:]))
    assert sent[-1]["confirmed_at"] == now[0]
    with state.connect() as conn:
        row = tracking_store.get(conn, "activity-1")
        assert row["pending_state"] is None
        assert row["status"] == "ended"
    await service.tick()
    assert len(sent) == 5


@pytest.mark.asyncio
@pytest.mark.parametrize("source_gone", [True, False])
async def test_a_new_phase_replaces_pending_work_and_terminal_pending_survives_restart(state, monkeypatch, source_gone):
    import httpx
    import json
    from storage import live_activity_service as tracking_store

    service, now, sent = service_for(state)
    await service.handle("put", "local", "activity-1", BODY)

    def unavailable(**kwargs):
        sent.append(kwargs["body"])
        raise httpx.ReadTimeout("no answer")

    service.sender = unavailable
    service.pending_question = lambda sid: True
    await service.tick()
    service.pending_question = lambda sid: False
    await service.tick()
    with state.connect() as conn:
        row = tracking_store.get(conn, "activity-1")
        assert json.loads(row["pending_state"])["phase"] == "working"
    with state.begin() as conn:
        message_deliveries.terminalize_turn(
            conn, TURN, outcome="completed", settled_by="terminal_result", evidence_kind="test"
        )
    await service.tick()
    result = await service.handle("get", "local", "activity-1", {})
    assert result["body"]["activity"]["phase"] == "done"
    assert result["body"]["activity"]["status"] == "tracking"
    saved_end = dict(sent[-1])
    restarted, _, _ = service_for(state)
    restarted.clock = service.clock
    restarted.sender = lambda **kwargs: sent.append(kwargs["body"])
    now[0] += 5
    # Source deletion is a stop rule, even with an end pending.
    if source_gone:
        from storage.models import message_deliveries as deliveries
        with state.begin() as conn:
            conn.execute(deliveries.delete().where(deliveries.c.turn_id == TURN))
            conn.execute(session_turns.delete().where(session_turns.c.id == TURN))
        count = len(sent)
        await restarted.tick()
        assert len(sent) == count
        with state.connect() as conn:
            row = tracking_store.get(conn, "activity-1")
            assert row["status"] == "stopped" and row["stop_reason"] == "turn_unavailable"
            assert row["pending_state"] is None
        return
    # A changed source cannot overwrite a terminal state already attempted.
    next_state = {
        "phase": "failed", "started_at": saved_end["started_at"] + 1,
        "ended_at": saved_end["ended_at"] + 1, "confirmed_at": now[0], "turn_id": TURN,
    }
    monkeypatch.setattr(tracking_store, "snapshot", lambda *args, **kwargs: next_state)
    await restarted.tick()
    assert sent[-1]["event"] == "end"
    assert all(sent[-1][key] == saved_end[key] for key in ("phase", "started_at", "ended_at"))
    assert sent[-1]["timestamp"] > saved_end["timestamp"]
    assert (await restarted.handle("get", "local", "activity-1", {}))["body"]["activity"]["status"] == "ended"


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [400, 401, 403, 404, 413, 502])
async def test_relay_rejection_stops_tracking_without_affecting_device_notifications(state, status):
    import httpx
    from storage import live_activity_service as tracking_store

    service, now, _ = service_for(state)
    await service.handle("put", "local", "activity-1", BODY)

    def rejected(**kwargs):
        response = httpx.Response(status, request=httpx.Request("POST", "https://avibe.bot"))
        raise httpx.HTTPStatusError("rejected", request=response.request, response=response)

    service.sender = rejected
    service.pending_question = lambda sid: True
    await service.tick()
    with state.connect() as conn:
        row = tracking_store.get(conn, "activity-1")
        assert row["status"] == "stopped"
        assert row["stop_reason"] == "relay_rejected"
        assert row["pending_state"] is None
        assert conn.execute(select(web_push_subscriptions.c.enabled)).scalar_one() == 1


@pytest.mark.asyncio
async def test_restart_without_pending_state_waits_for_a_new_heartbeat_period(state):
    service, now, sent = service_for(state)
    await service.handle("put", "local", "activity-1", BODY)
    now[0] += 1800
    from core.live_activities import LiveActivityService

    restarted = LiveActivityService(engine=state, clock=service.clock, sender=service.sender)
    await restarted.tick()
    assert sent == []
    now[0] += 900
    await restarted.tick()
    assert len(sent) == 1 and sent[0]["priority"] == 5


def test_public_http_requested_time_anchors_expiry_and_is_immutable(state, monkeypatch):
    from vibe import internal_client, ui_server
    from storage import live_activity_service as tracking_store

    service, now, _ = service_for(state)
    monkeypatch.setattr(internal_client, "live_activity_request", service.handle)
    client = ui_server.app.test_client()
    headers = csrf_headers(client)
    url = "/api/web-push/live-activities/delayed"
    body = {**BODY, "requested_at": now[0] - 7200}
    assert client.put(url, json=body, headers=headers).status_code == 200
    with state.connect() as conn:
        row = tracking_store.get(conn, "delayed")
        assert row["created_at"] == now[0]
        assert row["requested_at"] == body["requested_at"]
        assert row["expires_at"] == body["requested_at"] + 28800
    conflict = client.put(url, json={**body, "requested_at": body["requested_at"] + 1}, headers=headers)
    assert conflict.status_code == 409 and conflict.get_json()["error"] == "activity_conflict"
    for invalid in [True, 1.5, "1795000031", None, now[0] + 301]:
        response = client.put(url, json={**body, "requested_at": invalid}, headers=headers)
        assert response.status_code == 400
    now[0] = body["requested_at"] + 28800
    for target in [url, "/api/web-push/live-activities/expired-new"]:
        response = client.put(target, json=body, headers=headers)
        assert response.status_code == 409 and response.get_json()["error"] == "activity_expired"
    with state.connect() as conn:
        assert tracking_store.get(conn, "delayed")["stop_reason"] == "expired"
        assert tracking_store.get(conn, "expired-new") is None


@pytest.mark.asyncio
@pytest.mark.parametrize("error", ["activity_token_gone", "registration_gone", None])
@pytest.mark.parametrize("terminal", [False, True])
async def test_only_a_new_token_can_revive_token_gone_with_its_pending_state(state, error, terminal):
    import httpx
    from storage import live_activity_service as tracking_store

    service, now, sent = service_for(state)
    await service.handle("put", "local", "activity-1", BODY)
    service.pending_question = lambda sid: True

    def gone(**kwargs):
        response = httpx.Response(410, json={"error": error}, request=httpx.Request("POST", "https://avibe.bot"))
        raise httpx.HTTPStatusError("gone", request=response.request, response=response)

    service.sender = gone
    await service.tick()
    with state.connect() as conn:
        row = tracking_store.get(conn, "activity-1")
        assert row["stop_reason"] == ("token_gone" if error == "activity_token_gone" else "registration_gone")
        assert row["status"] == "stopped"
        pending_state = row["pending_state"]
        assert bool(pending_state) is (error == "activity_token_gone")
    same = await service.handle("put", "local", "activity-1", BODY)
    assert same["body"]["activity"]["status"] == "stopped"
    if terminal:
        with state.begin() as conn:
            message_deliveries.terminalize_turn(
                conn, TURN, outcome="completed", settled_by="terminal_result", evidence_kind="test"
            )
    fresh = await service.handle("put", "local", "activity-1", {**BODY, "activity_token": "cd" * 32})
    revived = error == "activity_token_gone" and not terminal
    assert fresh["body"]["activity"]["status"] == ("tracking" if revived else "stopped")
    with state.connect() as conn:
        row = tracking_store.get(conn, "activity-1")
        assert row["pending_state"] == pending_state
        assert row["expires_at"] == BODY["requested_at"] + 28800
        if revived:
            assert row["stop_reason"] is None
    service.sender = lambda **kwargs: sent.append(kwargs["body"])
    await service.tick()
    assert len(sent) == int(revived)
    if revived:
        assert sent[0]["activity_token"] == "cd" * 32
        assert sent[0]["phase"] == "needsYou"


@pytest.mark.asyncio
async def test_terminal_put_settles_pending_end_locally_without_another_push(state):
    import httpx
    from storage import live_activity_service as tracking_store

    service, now, sent = service_for(state)
    await service.handle("put", "local", "activity-1", BODY)
    with state.begin() as conn:
        message_deliveries.terminalize_turn(
            conn, TURN, outcome="completed", settled_by="terminal_result", evidence_kind="test"
        )

    def unavailable(**kwargs):
        sent.append(kwargs["body"])
        raise httpx.ReadTimeout("no answer")

    service.sender = unavailable
    await service.tick()
    response = await service.handle("put", "local", "activity-1", BODY)
    assert response["status_code"] == 409 and response["body"]["error"] == "turn_not_active"
    assert response["body"]["activity"]["status"] == "ended"
    with state.connect() as conn:
        row = tracking_store.get(conn, "activity-1")
        assert row["status"] == "ended" and row["pending_state"] is None
    now[0] += 900
    await service.tick()
    assert len(sent) == 1


@pytest.mark.asyncio
async def test_pause_keeps_enrollment_and_resumes_terminal_delivery(state, monkeypatch):
    from core import web_push_notifications as notifications
    from storage.models import device_function_settings as settings, remote_device_push_links as links
    from types import SimpleNamespace

    owner = "remote:reader"
    device = dict(binding="test", subject="reader", device_id="phone")
    with state.begin() as conn:
        conn.execute(web_push_subscriptions.update().values(user_key=owner, device_id="push"))
        sub_id = conn.scalar(select(web_push_subscriptions.c.id))
        conn.execute(links.insert().values(**device, subscription_id=sub_id, email="test@example.invalid",
                                           login_role="viewer", push_id="push", session_id="signed-in"))
        conn.execute(settings.insert().values(**device, notifications_on=1))
    monkeypatch.setattr(notifications, "_resolve_owner_authorization_decisions", lambda *a, **kw: {
        owner: SimpleNamespace(authorized=True, context=None)
    })
    service, _, sent = service_for(state)
    result = await service.handle("put", owner, "activity-1", BODY)
    assert result["body"]["activity"]["status"] == "tracking"
    with state.begin() as conn:
        conn.execute(settings.update().values(notifications_on=0))
    service.pending_question = lambda sid: True
    await service.tick()
    assert sent == []
    assert service._read("activity-1")["status"] == "tracking"
    with state.begin() as conn:
        message_deliveries.terminalize_turn(conn, TURN, outcome="completed", settled_by="terminal_result", evidence_kind="test")
    await service.tick()
    assert sent == []
    with state.begin() as conn:
        conn.execute(settings.update().values(notifications_on=1))
    await service.tick()
    await service.tick()
    assert [body["event"] for body in sent] == ["end"]
    assert service._read("activity-1")["status"] == "ended"


@pytest.mark.asyncio
@pytest.mark.parametrize("revoked", [True, False])
async def test_confirmed_owner_revocation_stops_but_authority_outage_only_defers(state, monkeypatch, revoked):
    from core import web_push_notifications as notifications
    from storage import live_activity_service as tracking_store

    service, _, sent = service_for(state)
    owner = "remote:reader"
    with state.begin() as conn:
        conn.execute(web_push_subscriptions.update().values(user_key=owner))
    await service.handle("put", owner, "activity-1", BODY)
    decision = notifications.OwnerAuthorizationDecision(
        user_key=owner, policy="organization", context=None, authorized=False,
        disposition=notifications.WEB_PUSH_DISPOSITION_REVOKED if revoked
        else notifications.WEB_PUSH_DISPOSITION_CONFIG_UNAVAILABLE,
        reason="test",
    )
    monkeypatch.setattr(notifications, "_resolve_owner_authorization_decisions", lambda *args, **kwargs: {owner: decision})
    service.pending_question = lambda sid: True
    await service.tick()
    assert sent == []
    with state.connect() as conn:
        row = tracking_store.get(conn, "activity-1")
        assert row["status"] == ("stopped" if revoked else "tracking")
        assert row["stop_reason"] == ("session_unavailable" if revoked else None)


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["registration", "session"])
async def test_missing_local_source_permanently_stops_delivery(state, source):
    from storage import live_activity_service as tracking_store
    from storage.models import agent_sessions, message_deliveries as deliveries

    service, _, sent = service_for(state)
    await service.handle("put", "local", "activity-1", BODY)
    with state.begin() as conn:
        if source == "registration":
            web_push_service.disable_subscription(conn, endpoint=f"https://avibe.bot/api/push/apns/{REGISTRATION}")
        else:
            conn.execute(deliveries.delete().where(deliveries.c.turn_id == TURN))
            conn.execute(session_turns.delete().where(session_turns.c.id == TURN))
            conn.execute(agent_sessions.delete().where(agent_sessions.c.id == SESSION))
    service.pending_question = lambda sid: True
    await service.tick()
    assert sent == []
    with state.connect() as conn:
        row = tracking_store.get(conn, "activity-1")
        assert row["status"] == "stopped"
        assert row["stop_reason"] == f"{source}_unavailable"


def _ensure_main_partner():
    from core.bots import BotService

    with BotService() as bots:
        bots.ensure_main_bot()


def _seed_partner_turn(conn, *, person: str = "ses_main", turn_id: str, delivery_id: str, created_at: str, active: bool = True):
    from storage.models import agent_sessions

    row = conn.execute(select(agent_sessions.c.scope_id).where(agent_sessions.c.id == person)).first()
    if row is None:
        raise AssertionError(f"partner session {person} missing")
    scope_id = row[0]
    delivery = message_deliveries.insert_delivery(
        conn,
        delivery_id=delivery_id,
        session_id=person,
        priority="p1",
        state="reserved",
        snapshot=message_deliveries.message_snapshot(
            scope_id=scope_id,
            session_id=person,
            platform="avibe",
            author="user",
            source="user",
            message_type="user",
            text="check partner status",
        ),
        dispatch_text="check partner status",
        now=created_at,
    )
    claimed = message_deliveries.claim_start_batch(
        conn,
        turn_id=turn_id,
        session_id=person,
        backend="vibey",
        deliveries=[delivery],
        dispatch_text="check partner status",
    )
    if active:
        message_deliveries.bind_native_start(
            conn,
            turn_id,
            expected_version=claimed["turn"]["version"],
            runtime_key="runtime",
            runtime_turn_id=turn_id,
            native_turn_id=turn_id,
        )
    conn.execute(
        session_turns.update()
        .where(session_turns.c.id == turn_id)
        .values(created_at=created_at, started_at=created_at if active else None, updated_at=created_at)
    )


def _seed_queued_delivery(conn, *, person: str, delivery_id: str, submitted_at: str):
    from storage.models import agent_sessions

    scope_id = conn.execute(select(agent_sessions.c.scope_id).where(agent_sessions.c.id == person)).scalar_one()
    message_deliveries.insert_delivery(
        conn,
        delivery_id=delivery_id,
        session_id=person,
        priority="p1",
        state="queued",
        snapshot=message_deliveries.message_snapshot(
            scope_id=scope_id,
            session_id=person,
            platform="avibe",
            author="user",
            source="user",
            message_type="user",
            text="next task",
        ),
        dispatch_text="next task",
        now=submitted_at,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("room_kind", ["main", "topic"])
async def test_partner_card_busy_by_turn_queue_short_work_quiet_19_20_and_restart(state, room_kind):
    """Compact table: busy by Turn (including materialized accepted delivery), busy by queue,
    short work between ticks, quiet 19 s vs 20 s, restart in quiet time, immediate-dismiss done."""
    from storage import live_activity_service as tracking_store
    from storage.models import agent_sessions, message_deliveries as deliveries, messages
    from tests.test_live_activity_contract import validate_relay_request
    from tests.two_rooms import open_topic

    service, now, sent = service_for(state)
    t0 = now[0]
    iso = lambda ts: datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    _ensure_main_partner()
    with state.begin() as conn:
        _seed_partner_turn(conn, person="ses_main", turn_id="pturn-1", delivery_id="pdel-1", created_at=iso(t0 - 10), active=True)
        # Materialize delivery to accepted (production active Turn state).
        scope_id = conn.execute(select(agent_sessions.c.scope_id).where(agent_sessions.c.id == "ses_main")).scalar_one()
        conn.execute(
            messages.insert().values(
                id=f"msg-mat-{room_kind}",
                scope_id=scope_id,
                session_id="ses_main",
                platform="avibe",
                author="user",
                source="user",
                type="user",
                content_text="hello partner",
                content_json="{}",
                metadata_json="{}",
                created_at=iso(t0 - 10),
                updated_at=iso(t0 - 10),
            )
        )
        conn.execute(
            deliveries.update()
            .where(deliveries.c.id == "pdel-1")
            .values(state="accepted", message_id=f"msg-mat-{room_kind}", materialized_at=iso(t0 - 9), snapshot_json=None, dispatch_text=None)
        )
    room_id = "ses_main" if room_kind == "main" else open_topic("ses_main", title="安全审计")

    turn_resp = await service.handle("turn", "local", "", {"session_id": room_id, "scope": "partner"})
    assert turn_resp["status_code"] == 200
    assert turn_resp["body"]["turn"]["turn_id"] == "partner:ses_main"
    assert turn_resp["body"]["turn"]["partner"] is True
    assert turn_resp["body"]["turn"]["phase"] == "working"

    put_resp = await service.handle("put", "local", "activity-partner", {
        "session_id": room_id,
        "turn_id": "partner:ses_main",
        "push_registration_id": REGISTRATION,
        "activity_token": TOKEN,
        "requested_at": t0,
        "scope": "partner",
    })
    assert put_resp["status_code"] == 200
    assert put_resp["body"]["activity"]["scope"] == "partner"

    # Pending questions resolve on the partner's person Session even when tracking a topic.
    asked: list[str] = []
    service.pending_question = lambda sid: (asked.append(sid) or sid == "ses_main")
    await service.tick()
    assert asked[-1] == "ses_main"
    assert sent[-1]["phase"] == "needsYou"
    assert validate_relay_request(sent[-1])
    service.pending_question = lambda _sid: False
    await service.tick()
    assert sent[-1]["phase"] == "working"
    before_quiet = len(sent)

    # Turn 1 completes at t0 + 10; tick at t0 + 10 sets last_busy_at (still busy at t0, ends at t0 + 10).
    now[0] = t0 + 10
    with state.begin() as conn:
        message_deliveries.terminalize_turn(
            conn, "pturn-1", outcome="completed", settled_by="terminal_result", evidence_kind="test"
        )
        conn.execute(session_turns.update().where(session_turns.c.id == "pturn-1").values(terminal_at=iso(now[0])))
    await service.tick()
    assert len(sent) == before_quiet

    # Short Turn 2 runs AND finishes completely between ticks (t0 + 25 .. t0 + 28),
    # and the service restarts in the quiet window!
    with state.begin() as conn:
        _seed_partner_turn(conn, person="ses_main", turn_id="pturn-short", delivery_id="pdel-short", created_at=iso(t0 + 25), active=True)
        message_deliveries.terminalize_turn(
            conn, "pturn-short", outcome="completed", settled_by="terminal_result", evidence_kind="test"
        )
        conn.execute(session_turns.update().where(session_turns.c.id == "pturn-short").values(terminal_at=iso(t0 + 28)))
    restarted, _, _ = service_for(state)
    restarted.clock = service.clock
    restarted.sender = service.sender

    # At t0 + 30 (20 s after Turn 1, only 2 s after Turn 2): folds Turn 2's end into last_busy_at -> stays working!
    now[0] = t0 + 30
    await restarted.tick()
    assert len(sent) == before_quiet
    with state.connect() as conn:
        assert tracking_store.get(conn, "activity-partner")["last_busy_at"] == t0 + 28

    # Queued delivery keeps it busy past 20 s; when retired, quiet waits 19 s -> working, 20 s -> done!
    with state.begin() as conn:
        _seed_queued_delivery(conn, person="ses_main", delivery_id="pdel-q", submitted_at=iso(t0 + 40))
    now[0] = t0 + 55
    await restarted.tick()
    assert len(sent) == before_quiet
    with state.connect() as conn:
        assert tracking_store.get(conn, "activity-partner")["last_busy_at"] == t0 + 55
    with state.begin() as conn:
        conn.execute(deliveries.update().where(deliveries.c.id == "pdel-q").values(state="retired"))
    now[0] = t0 + 74  # 19 s after last_busy_at=t0+55
    await restarted.tick()
    assert len(sent) == before_quiet
    now[0] = t0 + 75  # 20 s quiet -> immediate-dismiss done push!
    await restarted.tick()
    assert len(sent) == before_quiet + 1
    end_push = sent[-1]
    assert end_push["event"] == "end" and end_push["phase"] == "done"
    assert end_push["dismiss_at"] == end_push["ended_at"]
    assert validate_relay_request(end_push)
    with state.connect() as conn:
        assert tracking_store.get(conn, "activity-partner")["status"] == "ended"


@pytest.mark.asyncio
async def test_partner_failed_explicit_retry_hold_and_person_stop_with_and_without_queue(state):
    """Compact table: failed (including explicit-Retry hold), person_stop with queue (stays busy)
    and without queue (ends immediately without 20 s wait), plus 8-hour ceiling and avibe.bot outage."""
    import httpx
    import json
    from storage.models import message_deliveries as deliveries
    from tests.test_live_activity_contract import validate_relay_request

    service, now, sent = service_for(state)
    t0 = now[0]
    iso = lambda ts: datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    _ensure_main_partner()

    # 1. Failed + explicit-Retry hold on same delivery -> NOT busy, waits 20 s, ends failed (1 h).
    with state.begin() as conn:
        _seed_partner_turn(conn, person="ses_main", turn_id="pt-fail", delivery_id="pd-fail", created_at=iso(t0 - 3), active=False)
    assert (await service.handle("put", "local", "act-fail", {
        "session_id": "ses_main", "turn_id": "partner:ses_main",
        "push_registration_id": REGISTRATION, "activity_token": TOKEN, "requested_at": t0, "scope": "partner",
    }))["status_code"] == 200
    now[0] = t0 + 4
    with state.begin() as conn:
        message_deliveries.terminalize_turn(
            conn, "pt-fail", outcome="not_written", settled_by="terminal_result", evidence_kind="test"
        )
        conn.execute(session_turns.update().where(session_turns.c.id == "pt-fail").values(terminal_at=iso(now[0])))
        conn.execute(
            deliveries.update()
            .where(deliveries.c.id == "pd-fail")
            .values(
                state="queued", turn_id=None, turn_role=None, turn_position=None, updated_at=iso(now[0]),
                delivery_history_json=json.dumps({
                    "version": 1,
                    "events": [{"kind": "start", "outcome": "not_written", "receipt": {"requires_explicit_retry": True}}],
                }),
            )
        )
    assert (await service.handle("turn", "local", "", {"session_id": "ses_main", "scope": "partner"}))["status_code"] == 409
    now[0] = t0 + 23  # 19 s after terminal_at=t0+4
    await service.tick()
    assert sent == []
    now[0] = t0 + 24  # 20 s -> failed (1 h)
    await service.tick()
    assert sent[-1]["event"] == "end" and sent[-1]["phase"] == "failed"
    assert sent[-1]["dismiss_at"] == sent[-1]["ended_at"] + 3600
    assert validate_relay_request(sent[-1])

    # 2. person_stop WITH something queued waiting -> stays busy! When queue drains -> stops immediately (no 20 s wait).
    now[0] = t0 + 30
    with state.begin() as conn:
        _seed_partner_turn(conn, person="ses_main", turn_id="pt-stop", delivery_id="pd-stop", created_at=iso(now[0]), active=True)
    assert (await service.handle("put", "local", "act-stop", {
        "session_id": "ses_main", "turn_id": "partner:ses_main",
        "push_registration_id": REGISTRATION, "activity_token": TOKEN, "requested_at": now[0], "scope": "partner",
    }))["status_code"] == 200
    now[0] = t0 + 35
    with state.begin() as conn:
        message_deliveries.terminalize_turn(
            conn, "pt-stop", outcome="canceled", settled_by="stopped", evidence_kind="test"
        )
        conn.execute(
            session_turns.update()
            .where(session_turns.c.id == "pt-stop")
            .values(
                terminal_at=iso(now[0]),
                terminal_evidence_json=json.dumps({"ending": {"cause": "person_stop", "at": iso(now[0]), "turn_id": "pt-stop"}}),
            )
        )
        _seed_queued_delivery(conn, person="ses_main", delivery_id="pd-behind", submitted_at=iso(now[0] - 1))
    before_stop = len(sent)
    await service.tick()
    assert len(sent) == before_stop  # still busy because pd-behind is waiting!
    with state.begin() as conn:
        conn.execute(deliveries.update().where(deliveries.c.id == "pd-behind").values(state="retired"))
    await service.tick()  # nothing else waiting -> ends immediately without 20 s wait!
    assert len(sent) == before_stop + 1
    assert sent[-1]["event"] == "end" and sent[-1]["phase"] == "stopped"
    assert sent[-1]["dismiss_at"] == sent[-1]["ended_at"] + 3600
    assert validate_relay_request(sent[-1])

    # 3. 8-hour ceiling + avibe.bot temporary outage retries and still delivers end push.
    now[0] = t0 + 50
    with state.begin() as conn:
        _seed_partner_turn(conn, person="ses_main", turn_id="pt-8h", delivery_id="pd-8h", created_at=iso(now[0]), active=True)
    assert (await service.handle("put", "local", "act-8h", {
        "session_id": "ses_main", "turn_id": "partner:ses_main",
        "push_registration_id": REGISTRATION, "activity_token": TOKEN, "requested_at": now[0], "scope": "partner",
    }))["status_code"] == 200
    now[0] += 28800 - 30
    service.sender = lambda **kw: (_ for _ in ()).throw(httpx.ReadTimeout("avibe.bot down"))
    await service.tick()  # queued pending end, retryable failure
    service.sender = lambda **kw: sent.append(kw["body"])
    now[0] += 6  # past 5 s retry delay, still before expires_at
    await service.tick()
    assert sent[-1]["event"] == "end" and sent[-1]["phase"] == "done"
    assert sent[-1]["dismiss_at"] == sent[-1]["ended_at"]
    assert validate_relay_request(sent[-1])


@pytest.mark.asyncio
async def test_partner_two_phones_late_put_clock_back_and_old_app_compatibility(state):
    """Compact table: two phones (main + topic), late PUT (accepted <20s, refused >=20s,
    older requested_at never replaces newer card), backward clock step, old App 5-key PUT."""
    from storage import live_activity_service as tracking_store
    from tests.test_live_activity_contract import validate_relay_request
    from tests.two_rooms import open_topic

    service, now, sent = service_for(state)
    t0 = now[0]
    iso = lambda ts: datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    _ensure_main_partner()
    reg2 = "q" * 43
    with state.begin() as conn:
        web_push_service.upsert_subscription(
            conn,
            user_key="local",
            payload={"endpoint": f"https://avibe.bot/api/push/apns/{reg2}", "keys": {"p256dh": "t2", "auth": "t2"}},
        )
        _seed_partner_turn(conn, person="ses_main", turn_id="pt-two", delivery_id="pd-two", created_at=iso(t0 - 5), active=True)
    topic_id = open_topic("ses_main", title="第二台手机")

    # Phone 1 (main chat) and Phone 2 (topic) track simultaneously.
    assert (await service.handle("put", "local", "act-p1", {
        "session_id": "ses_main", "turn_id": "partner:ses_main",
        "push_registration_id": REGISTRATION, "activity_token": TOKEN, "requested_at": t0, "scope": "partner",
    }))["status_code"] == 200
    assert (await service.handle("put", "local", "act-p2", {
        "session_id": topic_id, "turn_id": "partner:ses_main",
        "push_registration_id": reg2, "activity_token": "cd" * 32, "requested_at": t0, "scope": "partner",
    }))["status_code"] == 200

    # Older requested_at on Phone 1 NEVER replaces newer act-p1!
    older = await service.handle("put", "local", "act-p1-older", {
        "session_id": "ses_main", "turn_id": "partner:ses_main",
        "push_registration_id": REGISTRATION, "activity_token": TOKEN, "requested_at": t0 - 10, "scope": "partner",
    })
    assert older["status_code"] == 409
    with state.connect() as conn:
        assert tracking_store.get(conn, "act-p1")["status"] == "tracking"

    # Turn completes at t0 + 10. Late PUT within 20 s (t0 + 25) is ACCEPTED; past 20 s (t0 + 31) is REFUSED.
    now[0] = t0 + 10
    with state.begin() as conn:
        message_deliveries.terminalize_turn(
            conn, "pt-two", outcome="completed", settled_by="terminal_result", evidence_kind="test"
        )
        conn.execute(session_turns.update().where(session_turns.c.id == "pt-two").values(terminal_at=iso(t0 + 10)))
    now[0] = t0 + 25
    assert (await service.handle("put", "local", "act-late-ok", {
        "session_id": "ses_main", "turn_id": "partner:ses_main",
        "push_registration_id": REGISTRATION, "activity_token": TOKEN, "requested_at": t0 + 25, "scope": "partner",
    }))["status_code"] == 200
    now[0] = t0 + 31
    assert (await service.handle("put", "local", "act-late-no", {
        "session_id": "ses_main", "turn_id": "partner:ses_main",
        "push_registration_id": REGISTRATION, "activity_token": TOKEN, "requested_at": t0 + 31, "scope": "partner",
    }))["status_code"] == 409

    # Clock steps backwards 1 hour with a future terminal_at (reader's exact probe):
    # Turn starts 00:55 (t_base + 3300), ends 02:00 (t_base + 7200); clock falls to 01:00 (t_base + 3600).
    # Future terminal_at is counted ONCE via last_turn_id so last_busy_at stays at 01:00 and card ends at +20!
    t_base = t0 + 10000
    t_start = t_base + 3300   # 00:55
    t_fall = t_base + 3600    # 01:00
    t_future = t_base + 7200  # 02:00
    with state.begin() as conn:
        _seed_partner_turn(conn, person="ses_main", turn_id="pt-future", delivery_id="pd-future", created_at=iso(t_start), active=True)
    now[0] = t_start
    future_token = "fe" * 32
    assert (await service.handle("put", "local", "act-clock-future", {
        "session_id": "ses_main", "turn_id": "partner:ses_main",
        "push_registration_id": REGISTRATION, "activity_token": future_token, "requested_at": t_start, "scope": "partner",
    }))["status_code"] == 200
    with state.begin() as conn:
        message_deliveries.terminalize_turn(
            conn, "pt-future", outcome="completed", settled_by="terminal_result", evidence_kind="test"
        )
        conn.execute(session_turns.update().where(session_turns.c.id == "pt-future").values(terminal_at=iso(t_future)))
    # Direct partner_snapshot probe at +0, +5, +19, +20:
    with state.connect() as conn:
        s0 = tracking_store.partner_snapshot(conn, "ses_main", "ses_main", t_fall, False, mode="track", started_at=t_start, last_busy_at=t_future - 10, last_turn_id=None)
        assert s0["phase"] == "working" and s0["ended_at"] is None and s0["last_busy_at"] == t_fall and s0["last_turn_id"] == "pt-future"
        s5 = tracking_store.partner_snapshot(conn, "ses_main", "ses_main", t_fall + 5, False, mode="track", started_at=t_start, last_busy_at=s0["last_busy_at"], last_turn_id=s0["last_turn_id"])
        assert s5["phase"] == "working" and s5["ended_at"] is None and s5["last_busy_at"] == t_fall and s5["last_turn_id"] == "pt-future"
        s19 = tracking_store.partner_snapshot(conn, "ses_main", "ses_main", t_fall + 19, False, mode="track", started_at=t_start, last_busy_at=s5["last_busy_at"], last_turn_id=s5["last_turn_id"])
        assert s19["phase"] == "working" and s19["ended_at"] is None and s19["last_busy_at"] == t_fall
        s20 = tracking_store.partner_snapshot(conn, "ses_main", "ses_main", t_fall + 20, False, mode="track", started_at=t_start, last_busy_at=s19["last_busy_at"], last_turn_id=s19["last_turn_id"])
        assert s20["phase"] == "done" and s20["ended_at"] == t_fall

    # End-to-end publisher tick probe on act-clock-future:
    sent.clear()
    for offset in (0, 5, 19):
        now[0] = t_fall + offset
        await service.tick()
        assert [p for p in sent if p["activity_token"] == future_token and p["event"] == "end"] == []
        with state.connect() as conn:
            row = tracking_store.get(conn, "act-clock-future")
            assert row["last_busy_at"] == t_fall and row["last_turn_id"] == "pt-future"
    now[0] = t_fall + 20
    await service.tick()
    future_ends = [p for p in sent if p["activity_token"] == future_token and p["event"] == "end"]
    assert len(future_ends) == 1
    assert future_ends[0]["phase"] == "done"
    assert future_ends[0]["dismiss_at"] == future_ends[0]["ended_at"]
    assert validate_relay_request(future_ends[0])

    # Clock steps backwards BEFORE terminal_at (started at 02:00, Turn fails or person-stops at 01:00 < started):
    # terminal outcome MUST still be preserved (failed -> failed 1h, person_stop -> immediate stopped),
    # with outgoing relay timestamps clamped to started <= ended <= dismiss.
    with state.begin() as conn:
        _seed_partner_turn(conn, person="ses_main", turn_id="pt-back-fail", delivery_id="pd-back-fail", created_at=iso(t_future), active=True)
    now[0] = t_future
    back_fail_token = "bf" * 32
    assert (await service.handle("put", "local", "act-back-fail", {
        "session_id": "ses_main", "turn_id": "partner:ses_main",
        "push_registration_id": REGISTRATION, "activity_token": back_fail_token, "requested_at": t_future, "scope": "partner",
    }))["status_code"] == 200
    with state.begin() as conn:
        message_deliveries.terminalize_turn(
            conn, "pt-back-fail", outcome="failed", settled_by="terminal_result", evidence_kind="test"
        )
        conn.execute(session_turns.update().where(session_turns.c.id == "pt-back-fail").values(terminal_at=iso(t_fall)))
    sent.clear()
    now[0] = t_fall
    await service.tick()
    now[0] = t_fall + 20
    await service.tick()
    bf_ends = [p for p in sent if p["activity_token"] == back_fail_token and p["event"] == "end"]
    assert len(bf_ends) == 1
    assert bf_ends[0]["phase"] == "failed"
    assert bf_ends[0]["dismiss_at"] == bf_ends[0]["ended_at"] + 3600
    assert validate_relay_request(bf_ends[0])

    # Same backward clock step for person_stop: immediate stopped (no 20s wait).
    with state.begin() as conn:
        _seed_partner_turn(conn, person="ses_main", turn_id="pt-back-stop", delivery_id="pd-back-stop", created_at=iso(t_future + 10), active=True)
    now[0] = t_future + 10
    back_stop_token = "b5" * 32
    assert (await service.handle("put", "local", "act-back-stop", {
        "session_id": "ses_main", "turn_id": "partner:ses_main",
        "push_registration_id": REGISTRATION, "activity_token": back_stop_token, "requested_at": t_future + 10, "scope": "partner",
    }))["status_code"] == 200
    with state.begin() as conn:
        message_deliveries.terminalize_turn(
            conn, "pt-back-stop", outcome="canceled", settled_by="user_stop", evidence_kind="test",
            evidence={"ending": {"cause": "person_stop"}},
        )
        conn.execute(session_turns.update().where(session_turns.c.id == "pt-back-stop").values(terminal_at=iso(t_fall + 5)))
    sent.clear()
    now[0] = t_fall + 5
    await service.tick()
    bs_ends = [p for p in sent if p["activity_token"] == back_stop_token and p["event"] == "end"]
    assert len(bs_ends) == 1
    assert bs_ends[0]["phase"] == "stopped"
    assert bs_ends[0]["dismiss_at"] == bs_ends[0]["ended_at"] + 3600
    assert validate_relay_request(bs_ends[0])

    # Non-partner Session rejects scope="partner"; legacy 5-key PUT keeps turn scope & 1 h done;
    # temporary Agent starting Turn stays 409 before native acceptance.
    assert (await service.handle("put", "local", "act-bad", {**BODY, "scope": "partner"}))["status_code"] == 400
    with state.begin() as conn:
        conn.execute(
            session_turns.update()
            .where(session_turns.c.id == TURN)
            .values(state="starting", started_at=None, start_receipt_outcome=None, runtime_key=None, runtime_turn_id=None, native_turn_id=None)
        )
    assert (await service.handle("turn", "local", "", {"session_id": SESSION}))["status_code"] == 409


@pytest.mark.asyncio
async def test_partner_who_sees_it_and_ends_on_viewer_demotion_or_removal(state, monkeypatch, tmp_path):
    """Gate deputy item 1: only readers of partner's MAIN CHAT see a card; Viewer denied on
    readable Project topic; Member lowered to Viewer, revoked sign-out, or partner removed
    OVERRIDES even an unsent failed/stopped end (and its retry delay) with an immediate-dismiss
    END push carrying that card's own distinct token."""
    import httpx
    import json
    from core import web_push_notifications as notifications
    from core.bots import BotService
    from storage import live_activity_service as tracking_store, projects_service
    from tests.test_live_activity_contract import validate_relay_request
    from tests.two_rooms import open_topic
    from vibe import internal_client, ui_server
    from vibe.authorization import AuthorizationContext
    from vibe.ui_compat import g

    service, now, sent = service_for(state)
    t0 = now[0]
    iso = lambda ts: datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    _ensure_main_partner()
    project_dir = tmp_path / "shared-partner-auth"
    project_dir.mkdir()
    with state.begin() as conn:
        project = projects_service.create_project(conn, str(project_dir), display_name="Shared Project")
        project_id = project["id"]
        _seed_partner_turn(conn, person="ses_main", turn_id="pturn-auth", delivery_id="pdel-auth", created_at=iso(t0 - 5), active=True)
    topic_id = open_topic("ses_main", title="项目话题", project_id=project_id)

    viewer_ctx = AuthorizationContext(subject="user:viewer", instance_role="viewer", is_remote=True)
    member_ctx = AuthorizationContext(subject="user:member", instance_role="member", is_remote=True)
    from storage.workbench_sessions_service import get_session
    with state.connect() as conn:
        assert get_session(conn, topic_id, authorization_context=viewer_ctx)["id"] == topic_id
        with pytest.raises(LookupError):
            tracking_store.authorize_session(conn, topic_id, authorization_context=viewer_ctx)
        assert tracking_store.authorize_session(conn, topic_id, authorization_context=member_ctx)["id"] == topic_id

    # HTTP route rejects Viewer on GET /turn and PUT for the readable Project topic.
    monkeypatch.setattr(internal_client, "live_activity_request", service.handle)
    monkeypatch.setattr(ui_server, "_web_push_user_key", lambda: "remote:user:viewer")
    original_http = ui_server._live_activity_http

    async def as_viewer(*args, **kwargs):
        g.authorization_context = viewer_ctx
        return await original_http(*args, **kwargs)

    monkeypatch.setattr(ui_server, "_live_activity_http", as_viewer)
    client = ui_server.app.test_client()
    headers = csrf_headers(client)
    assert client.get(f"/api/web-push/live-activities/turn?session_id={topic_id}&scope=partner").status_code == 404
    assert client.put(
        "/api/web-push/live-activities/act-viewer",
        json={
            "session_id": topic_id, "turn_id": "partner:ses_main", "push_registration_id": REGISTRATION,
            "activity_token": TOKEN, "requested_at": t0, "scope": "partner",
        },
        headers=headers,
    ).status_code == 404

    # 1. Member starts tracking, Turn is stopped while relay is OUT (leaving pending `stopped`
    # end with a future retry_at), then Member is lowered to Viewer BEFORE retry_at ->
    # MUST override the pending `stopped` end and send immediate-dismiss `done` NOW!
    owner_key = "remote:user:member"
    demote_token = "d1" * 32
    with state.begin() as conn:
        web_push_service.upsert_subscription(
            conn, user_key=owner_key,
            payload={"endpoint": f"https://avibe.bot/api/push/apns/{REGISTRATION}", "keys": {"p256dh": "t", "auth": "t"}},
        )
    current_decision = [notifications.OwnerAuthorizationDecision(
        user_key=owner_key, policy="organization", context=member_ctx,
        authorized=True, disposition="authorized", reason="ok",
    )]
    monkeypatch.setattr(
        notifications,
        "_resolve_owner_authorization_decisions",
        lambda *args, **kwargs: {owner_key: current_decision[0]},
    )
    assert (await service.handle("put", owner_key, "act-demote", {
        "session_id": topic_id, "turn_id": "partner:ses_main", "push_registration_id": REGISTRATION,
        "activity_token": demote_token, "requested_at": t0, "scope": "partner",
    }, authorization={"user_key": owner_key}))["status_code"] == 200
    with state.begin() as conn:
        message_deliveries.terminalize_turn(
            conn, "pturn-auth", outcome="canceled", settled_by="user_stop", evidence_kind="test",
            evidence={"ending": {"cause": "person_stop"}},
        )
        conn.execute(session_turns.update().where(session_turns.c.id == "pturn-auth").values(terminal_at=iso(t0 + 2)))
    now[0] = t0 + 3
    service.sender = lambda **kw: (_ for _ in ()).throw(httpx.ReadTimeout("relay out"))
    await service.tick()
    with state.connect() as conn:
        pending_row = tracking_store.get(conn, "act-demote")
        assert json.loads(pending_row["pending_state"])["phase"] == "stopped"
        assert pending_row["retry_at"] > now[0]
    # Lower Member -> Viewer BEFORE retry_at!
    current_decision[0] = notifications.OwnerAuthorizationDecision(
        user_key=owner_key, policy="organization", context=viewer_ctx,
        authorized=True, disposition="authorized", reason="ok",
    )
    sent.clear()
    service.sender = lambda **kw: sent.append(kw["body"])
    now[0] = t0 + 4  # still strictly before retry_at!
    await service.tick()
    assert len(sent) == 1
    assert sent[0]["activity_token"] == demote_token
    assert sent[0]["event"] == "end" and sent[0]["phase"] == "done"
    assert sent[0]["dismiss_at"] == sent[0]["ended_at"]
    assert validate_relay_request(sent[0])
    with state.connect() as conn:
        assert tracking_store.get(conn, "act-demote")["status"] == "ended"

    # 2. Revoked remote sign-out overrides a pending `failed` end with immediate-dismiss `done`.
    revoke_token = "d2" * 32
    current_decision[0] = notifications.OwnerAuthorizationDecision(
        user_key=owner_key, policy="organization", context=member_ctx,
        authorized=True, disposition="authorized", reason="ok",
    )
    with state.begin() as conn:
        _seed_partner_turn(conn, person="ses_main", turn_id="pturn-rev", delivery_id="pdel-rev", created_at=iso(now[0]), active=True)
    assert (await service.handle("put", owner_key, "act-revoke", {
        "session_id": topic_id, "turn_id": "partner:ses_main", "push_registration_id": REGISTRATION,
        "activity_token": revoke_token, "requested_at": now[0], "scope": "partner",
    }, authorization={"user_key": owner_key}))["status_code"] == 200
    with state.begin() as conn:
        message_deliveries.terminalize_turn(
            conn, "pturn-rev", outcome="failed", settled_by="terminal_result", evidence_kind="test"
        )
        conn.execute(session_turns.update().where(session_turns.c.id == "pturn-rev").values(terminal_at=iso(now[0] + 1)))
    now[0] += 25
    service.sender = lambda **kw: (_ for _ in ()).throw(httpx.ReadTimeout("relay out"))
    await service.tick()
    current_decision[0] = notifications.OwnerAuthorizationDecision(
        user_key=owner_key, policy="organization", context=None,
        authorized=False, disposition=notifications.WEB_PUSH_DISPOSITION_REVOKED, reason="revoked",
    )
    sent.clear()
    service.sender = lambda **kw: sent.append(kw["body"])
    now[0] += 1  # before retry_at
    await service.tick()
    assert len(sent) == 1
    assert sent[0]["activity_token"] == revoke_token
    assert sent[0]["event"] == "end" and sent[0]["phase"] == "done"
    assert sent[0]["dismiss_at"] == sent[0]["ended_at"]
    assert validate_relay_request(sent[0])

    # 3. Partner removed while a `failed` end is waiting unsent with relay out (future retry_at) ->
    # MUST override pending `failed` end and send a NEW immediate-dismiss push with its OWN distinct token!
    local_reg = "l" * 43
    rem_token = "ee" * 32
    with BotService() as bots:
        helper = bots.create_bot(handle="helper", display_name="Helper", role="help")
    with state.begin() as conn:
        web_push_service.upsert_subscription(
            conn, user_key="local",
            payload={"endpoint": f"https://avibe.bot/api/push/apns/{local_reg}", "keys": {"p256dh": "tl", "auth": "tl"}},
        )
        _seed_partner_turn(conn, person=helper.session_id, turn_id="pt-rem", delivery_id="pd-rem", created_at=iso(now[0]), active=True)
    assert (await service.handle("put", "local", "act-rem", {
        "session_id": helper.session_id, "turn_id": f"partner:{helper.session_id}",
        "push_registration_id": local_reg, "activity_token": rem_token, "requested_at": now[0], "scope": "partner",
    }))["status_code"] == 200
    with state.begin() as conn:
        message_deliveries.terminalize_turn(
            conn, "pt-rem", outcome="failed", settled_by="terminal_result", evidence_kind="test"
        )
        conn.execute(session_turns.update().where(session_turns.c.id == "pt-rem").values(terminal_at=iso(now[0] + 1)))
    now[0] += 25
    service.sender = lambda **kw: (_ for _ in ()).throw(httpx.ReadTimeout("relay out"))
    await service.tick()
    with state.connect() as conn:
        rem_row = tracking_store.get(conn, "act-rem")
        assert json.loads(rem_row["pending_state"])["phase"] == "failed"
        assert rem_row["retry_at"] > now[0]
    with BotService() as bots:
        bots.remove_bot("helper")
    sent.clear()
    service.sender = lambda **kw: sent.append(kw["body"])
    now[0] += 1  # still strictly before retry_at!
    await service.tick()
    assert len(sent) == 1
    assert sent[0]["activity_token"] == rem_token
    assert sent[0]["event"] == "end" and sent[0]["phase"] == "done"
    assert sent[0]["dismiss_at"] == sent[0]["ended_at"]
    assert validate_relay_request(sent[0])
    with state.connect() as conn:
        assert tracking_store.get(conn, "act-rem")["status"] == "ended"


@pytest.mark.asyncio
async def test_partner_writer_transaction_bounds_query_plans_and_push_outside_db_lock(state, monkeypatch, caplog):
    """Gate deputy item 4: exact production queries use bounded indexes (cold & warm, no SCAN/TEMP B-TREE),
    keyset pagination steps past 60 excluded held rows to find runnable work (with NO active Turn),
    stops at PARTNER_DELIVERY_SCAN_LIMIT (1,000) with one warning log line, remote PUT runs config-backed
    authority OUTSIDE BEGIN IMMEDIATE, and push HTTP never holds SQLite's writer lock."""
    import json
    import logging
    import time
    from core import web_push_notifications as notifications
    from storage import live_activity_service as tracking_store
    from storage.models import message_deliveries as md_table
    from vibe.authorization import AuthorizationContext

    _ensure_main_partner()
    held_history = json.dumps({
        "version": 1,
        "events": [{
            "kind": "start",
            "at": "2026-12-31T00:00:01Z",
            "outcome": "not_written",
            "receipt": {
                "kind": "definitive_prewrite_failure",
                "reason": "permanent_error",
                "requires_explicit_retry": True,
            },
        }],
    })
    # 1. Seed 60 excluded explicit-Retry held rows in front of 1 runnable delivery (NO active Turn!).
    with state.begin() as conn:
        for i in range(60):
            ts = f"2026-12-31T00:{i // 60:02d}:{i % 60:02d}Z"
            conn.execute(md_table.insert().values(
                id=f"held-{i:04d}", session_id="ses_main", message_id=None,
                priority="p1", state="queued", snapshot_sha256="s", dispatch_sha256="d",
                submitted_at=ts, updated_at=ts, materialized_at=None, delivery_history_json=held_history,
            ))
        conn.execute(md_table.insert().values(
            id="runnable-after-held", session_id="ses_main", message_id=None,
            priority="p1", state="queued", snapshot_sha256="s", dispatch_sha256="d",
            submitted_at="2026-12-31T02:00:00Z", updated_at="2026-12-31T02:00:00Z",
            materialized_at=None,
        ))

    # EXPLAIN QUERY PLAN on ALL exact production statements including keyset page 2+ (fresh conn = cold, 2nd = warm).
    active_sql = str(
        tracking_store._partner_active_turn_stmt("ses_main").compile(compile_kwargs={"literal_binds": True})
    )
    delivery_p1_sql = str(
        tracking_store._PARTNER_DELIVERY_SQL.bindparams(
            session_id="ses_main", page_size=tracking_store.PARTNER_DELIVERY_PAGE_SIZE
        ).compile(compile_kwargs={"literal_binds": True})
    )
    delivery_p2_sql = str(
        tracking_store._PARTNER_DELIVERY_PAGE_SQL.bindparams(
            session_id="ses_main",
            after_at="2026-12-31T00:00:49Z",
            after_id="held-0049",
            page_size=tracking_store.PARTNER_DELIVERY_PAGE_SIZE,
        ).compile(compile_kwargs={"literal_binds": True})
    )
    latest_sql = str(
        tracking_store._latest_partner_turn_stmt("ses_main").compile(compile_kwargs={"literal_binds": True})
    )
    for _ in range(2):
        with state.connect() as conn:
            active_plan = [r[3] for r in conn.exec_driver_sql(f"EXPLAIN QUERY PLAN {active_sql}").fetchall()]
            assert any("uq_session_turns_live_session" in line for line in active_plan), active_plan
            assert not any("SCAN session_turns" in line or "TEMP B-TREE" in line for line in active_plan), active_plan

            for d_sql in (delivery_p1_sql, delivery_p2_sql):
                delivery_plan = [r[3] for r in conn.exec_driver_sql(f"EXPLAIN QUERY PLAN {d_sql}").fetchall()]
                assert any("ix_message_deliveries_session_order" in line for line in delivery_plan), delivery_plan
                assert not any("SCAN message_deliveries" in line or "TEMP B-TREE" in line for line in delivery_plan), delivery_plan

            latest_plan = [r[3] for r in conn.exec_driver_sql(f"EXPLAIN QUERY PLAN {latest_sql}").fetchall()]
            assert any("ix_session_turns_session_created" in line for line in latest_plan), latest_plan
            assert not any("SCAN session_turns" in line or "TEMP B-TREE" in line for line in latest_plan), latest_plan

    # With 60 held rows ahead and NO active Turn, keyset paging finds the runnable delivery cleanly!
    service, now, sent = service_for(state)
    with state.connect() as conn:
        assert tracking_store._partner_active_turn(conn, "ses_main") is None
        found = tracking_store._next_runnable_delivery(conn, "ses_main")
        assert found is not None and found["id"] == "runnable-after-held"
    offer_60 = await service.handle("turn", "local", "", {"session_id": "ses_main", "scope": "partner"})
    assert offer_60["status_code"] == 200
    assert offer_60["body"]["turn"]["turn_id"] == "partner:ses_main"

    # 2. Seed up to 1,005 excluded held rows in front of the runnable delivery (still NO active Turn):
    # scan stops at PARTNER_DELIVERY_SCAN_LIMIT (1,000), logs one warning, and returns None ("busy unknown").
    with state.begin() as conn:
        rows_extra = [
            {
                "id": f"held-{i:04d}", "session_id": "ses_main", "message_id": None,
                "priority": "p1", "state": "queued", "snapshot_sha256": "s", "dispatch_sha256": "d",
                "submitted_at": f"2026-12-31T{i // 3600:02d}:{(i // 60) % 60:02d}:{i % 60:02d}Z",
                "updated_at": f"2026-12-31T{i // 3600:02d}:{(i // 60) % 60:02d}:{i % 60:02d}Z",
                "materialized_at": None, "delivery_history_json": held_history,
            }
            for i in range(60, 1005)
        ]
        conn.execute(md_table.insert(), rows_extra)
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="storage.live_activity_service"):
        for _ in range(2):
            with state.connect() as conn:
                t0_q = time.monotonic()
                assert tracking_store._partner_active_turn(conn, "ses_main") is None
                assert tracking_store._next_runnable_delivery(conn, "ses_main") is None
                _ = tracking_store._latest_partner_turn(conn, "ses_main")
                assert (time.monotonic() - t0_q) < 0.5
    cap_warnings = [r for r in caplog.records if "reached 1000 excluded rows" in r.getMessage()]
    assert len(cap_warnings) == 2

    # Clean up the 1,005 synthetic held rows before testing PUT lock separation below.
    with state.begin() as conn:
        conn.execute(md_table.delete().where(md_table.c.session_id == "ses_main"))

    # Prove remote partner PUT runs config-backed authority resolution AND authorize_session
    # OUTSIDE SQLite's BEGIN IMMEDIATE writer lock (concurrent BEGIN IMMEDIATE succeeds during both!).
    t0 = now[0]
    iso = lambda ts: datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    owner_key = "remote:user:lockcheck"
    member_ctx = AuthorizationContext(subject="user:lockcheck", instance_role="member", is_remote=True)
    with state.begin() as conn:
        web_push_service.upsert_subscription(
            conn, user_key=owner_key,
            payload={"endpoint": f"https://avibe.bot/api/push/apns/{REGISTRATION}", "keys": {"p256dh": "t", "auth": "t"}},
        )
        _seed_partner_turn(conn, person="ses_main", turn_id="pt-lock", delivery_id="pd-lock", created_at=iso(t0 - 2), active=True)

    auth_unlocked = []
    real_authorize = tracking_store.authorize_session

    def checked_resolve(*args, **kwargs):
        with state.begin() as probe:
            probe.exec_driver_sql("BEGIN IMMEDIATE")
            auth_unlocked.append("resolve")
        return {
            owner_key: notifications.OwnerAuthorizationDecision(
                user_key=owner_key, policy="organization", context=member_ctx,
                authorized=True, disposition="authorized", reason="ok",
            )
        }

    def checked_authorize(conn, session_id, *, authorization_context=None):
        with state.begin() as probe:
            probe.exec_driver_sql("BEGIN IMMEDIATE")
            auth_unlocked.append("authorize_session")
        return real_authorize(conn, session_id, authorization_context=authorization_context)

    monkeypatch.setattr(notifications, "_resolve_owner_authorization_decisions", checked_resolve)
    monkeypatch.setattr(tracking_store, "authorize_session", checked_authorize)

    assert (await service.handle("put", owner_key, "act-lock", {
        "session_id": "ses_main", "turn_id": "partner:ses_main",
        "push_registration_id": REGISTRATION, "activity_token": TOKEN, "requested_at": t0, "scope": "partner",
    }, authorization={"user_key": owner_key}))["status_code"] == 200
    assert auth_unlocked == ["resolve", "authorize_session"]

    # Prove push HTTP runs outside any SQLite writer lock by opening a concurrent BEGIN IMMEDIATE inside sender().
    writer_ok = []

    def sender_checks_unlocked(**kw):
        with state.begin() as probe:
            probe.exec_driver_sql("BEGIN IMMEDIATE")
            writer_ok.append(True)
        sent.append(kw["body"])

    service.sender = sender_checks_unlocked
    service.pending_question = lambda _sid: True
    await service.tick()
    assert writer_ok == [True] and len(sent) == 1
