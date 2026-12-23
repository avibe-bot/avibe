"""Owner card transitions at the store and across a real web click."""
from __future__ import annotations

import asyncio
from dataclasses import asdict, replace
from datetime import timedelta
import threading
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from sqlalchemy import event, select

from config.v2_config import V2Config
from core import internal_server, mail, mail_peer, mail_relay
from core.mail_exchange import State
from core.mail_exchange_work import ExchangeWork
from core.bots import BotService
from core.inbox_events import bus
from core.mail import MailError
from core.mail_checks import Answer, Shown
from core.mail_peer import PeerMailStore
from core.mail_pins import Binding
from storage import models
from tests.test_mail import NOW, _at
from tests.test_mail_exchange import _hold_after_rotation, homes as homes
from tests.test_mail_holds import NEXT
from tests.test_mail_peer import (
    BOB, HEADER, OTHER, ROTATED, _frame, _opened, _owner, _receive, client as client, clients as clients,
)
from tests.test_member_management_parity import management_http as management_http
from vibe import internal_client, mail_checks as web, ui_server
from vibe.authorization import InstanceAuthorizationError, instance_owner_context, invocation_authority
from vibe.sse_broker import broker


def _cards(client):
    with client.store._connection() as conn:
        return _owner(client).checks(conn)


def _answer(client, shown, directory, answer="yes"):
    request = Answer(Shown(shown.instance_id, shown.key_id, shown.address, shown.cause), answer)
    with client.store._connection(write=True) as conn:
        return _owner(client).answer(conn, request, directory)


def test_next_changed_letter_places_a_predecessor_question_without_backfilling_history(client):
    # A downgraded test guest may create a hold with only the old fields.
    # No card on migration; the next ask must not keep a NULL placement.
    _receive(client)
    _receive(client, ROTATED)
    with client.store.engine.begin() as conn:
        conn.execute(models.mail_changes.update().values(placed_at=None, bot_handle=None))
    assert not _cards(client)
    _receive(client, ROTATED)
    card, = _cards(client)
    assert (card.placed_at, card.letters) == (NOW.isoformat(), 2)
    assert _answer(client, card, ROTATED).card.letters == 2
    # A predecessor reopening a kept row updates only the original fields.
    with client.store.engine.begin() as conn:
        conn.execute(models.mail_changes.update().values(state="pending"))
    assert _cards(client)[0].answered_at is None


def test_question_chat_and_order_are_frozen_until_answer_and_refusal_moves_at_most_hourly(client, monkeypatch):
    original = _receive(client, to_bot="alice")
    _at(monkeypatch, minutes=1)
    client.queue("ses_bob", BOB, "alice", "", "")
    _at(monkeypatch, minutes=2)
    _receive(client, ROTATED, to_bot="carol")
    card, = _cards(client)
    assert (card.placed_at, card.bot.handle, card.bot.session_id) == (
        (NOW + timedelta(minutes=2)).isoformat(), "bob", "ses_bob")
    _at(monkeypatch, minutes=3)
    client.queue("ses_carol", ROTATED, "alice", "", "")
    assert _cards(client) == [replace(card, letters=2)]
    blocked = _answer(client, card, None, "no").card
    assert blocked.placed_at == card.placed_at and blocked.letters == 1
    events = []
    token = bus.subscribe_callback(lambda name, data: events.append((name, data, _cards(client))))
    try:
        for minutes, sender in [(4, "dave"), (63, "alice")]:
            _at(monkeypatch, minutes=minutes)
            with monkeypatch.context() as patch:
                if minutes == 63:
                    patch.setattr(mail, "reserve_write_lock", lambda *args: pytest.fail("reminder took writer twice"))
                with pytest.raises(MailError, match="blocked"):
                    client.queue("ses_" + sender, ROTATED, "alice", "", "")
        moved, = _cards(client)
        assert moved.bot.handle == "dave" and moved.placed_at == (NOW + timedelta(minutes=4)).isoformat()
        assert events == [("mail.checks.updated", {}, [moved])]
        _at(monkeypatch, minutes=64)
        with pytest.raises(MailError, match="blocked"):
            client.preflight("ses_alice", None, "", "", reply_to=original.row_id)
        last, = _cards(client)
        assert last.bot.handle == "alice" and last.answered_at == blocked.answered_at
        assert events[-1] == ("mail.checks.updated", {}, [last])
        with client.store.engine.begin() as conn:
            conn.execute(models.agents.update().filter_by(id="alice").values(enabled=False))
        assert _cards(client)[0].bot.handle == "main"
    finally:
        bus.unsubscribe(token)


def test_question_chat_uses_last_exchange_including_previous_owner_with_bounded_seeks(client, monkeypatch):
    _receive(client, OTHER, to_bot="dave")
    _at(monkeypatch, minutes=1)
    _receive(client, BOB, to_bot="carol")
    _at(monkeypatch, minutes=2)
    statements = []
    event.listen(client.store.engine, "before_cursor_execute", lambda c, cur, sql, params, *a: statements.append((sql, params)))
    both = replace(ROTATED, instance_id=OTHER.instance_id)
    _receive(client, both, to_bot="alice")
    first, = _cards(client)
    assert first.bot.handle == "carol" and first.cause == "moved"
    with client.store.engine.connect() as conn:
        plans = [r[3] for sql, params in statements.copy() if "ORDER BY mail_" in sql and "LIMIT" in sql
                 and ("FROM mail_peer_refs" in sql or "FROM mail_outbox" in sql)
                 for r in conn.exec_driver_sql("EXPLAIN QUERY PLAN " + sql, params)]
    assert sum("ix_mail_peer_refs_recent" in p for p in plans) == 2
    assert sum("ix_mail_outbox_recent" in p for p in plans) == 2
    assert not any("SCAN" in p or "TEMP B-TREE" in p for p in plans), plans
    _at(monkeypatch, minutes=3)
    client.queue("ses_dave", NEXT, "alice", "", "")
    newest, previous = _cards(client)
    assert previous == first and newest.bot.handle == "dave"


def test_cause_change_same_key_and_address_requires_new_consent_then_free_rename_is_idempotent(client):
    _receive(client)
    _receive(client, ROTATED)
    first, = _cards(client)
    claimant = replace(OTHER, label=BOB.label)
    _receive(client, claimant)
    other = next(c for c in _cards(client) if c.instance_id == OTHER.instance_id)
    assert _answer(client, other, claimant).status == 200
    conflict = _answer(client, first, ROTATED)
    assert conflict.status == 409 and conflict.card == replace(first, cause="moved")
    assert _answer(client, first, ROTATED).status == 409 and not client.ready_holds(BOB.instance_id)
    renamed = replace(ROTATED, label="free")
    yes = _answer(client, conflict.card, renamed)
    assert yes.status == 200 and yes.card.address == "free.avibe.email" and yes.card.cause == "moved"
    repeated = _answer(client, conflict.card, renamed)
    assert repeated.status == 200 and repeated.card == yes.card and not repeated.changed
    assert _answer(client, first, renamed).status == 409
    assert not _owner(client).questions() and _receive(client, renamed).action == "stored"


@pytest.mark.parametrize("answer", ["yes", "no"])
def test_counts_distinguish_dropped_superseded_and_newly_released(client, monkeypatch, answer):
    monkeypatch.setattr(mail_peer, "PEER_HOURLY", 200)
    _receive(client)
    _receive(client, ROTATED)
    for _ in range(99):
        assert _receive(client, NEXT).action == "held"
    assert _receive(client, NEXT).action == "dropped"
    assert _cards(client)[0].letters == 100
    outgoing = client.queue("ses_bob", NEXT, "carol", "", "")
    for _ in range(2):
        client.queue("ses_bob", NEXT, "carol", "", "")
    card, = _cards(client)
    assert card.letters == 101 and card.state == "open"
    result = _answer(client, card, NEXT if answer == "yes" else None, answer)
    assert result.status == 200 and result.card.letters == (102 if answer == "yes" else 100)
    assert _cards(client)[0].letters == result.card.letters
    if answer == "yes":
        assert len(client.ready_holds()) == 99 and client.status(outgoing.letter_id).state == "waiting"
    else:
        assert not client.ready_holds() and client.status(outgoing.letter_id).reason == "blocked"
        assert _answer(client, result.card, NEXT, "allow_again").card.letters == 99
    assert _owner(client).dropped(BOB.instance_id) == 1
    _at(monkeypatch, hours=1)
    client.queue("ses_dave", BOB, "carol", "", "")
    reopened, = _cards(client)
    assert (reopened.state, reopened.answered_at, reopened.can_confirm) == ("open", None, False)
    assert reopened.placed_at != card.placed_at and reopened.bot.handle == "dave"
    assert _answer(client, reopened, BOB).status == 409


def test_an_earlier_release_cannot_be_counted_again_or_reopened_after_block(client):
    _receive(client)
    first = _opened(ROTATED)
    _receive(client, ROTATED, opened=first)
    _answer(client, _cards(client)[0], ROTATED)
    second = _opened(NEXT)
    _receive(client, NEXT, opened=second)
    assert _answer(client, _cards(client)[0], NEXT).card.letters == 1
    assert client.release(first, _frame(HEADER), sealed=b"opaque").action == "stored"
    _receive(client, BOB)
    blocked = _answer(client, _cards(client)[0], None, "no")
    assert blocked.card.letters == 2 and client.release(second, _frame(HEADER), sealed=b"opaque") is None
    assert _cards(client) == [blocked.card]


def test_no_does_not_recount_or_extend_previous_refusals(client, monkeypatch):
    _receive(client)
    _receive(client, ROTATED)
    first = _answer(client, _cards(client)[0], None, "no")
    _answer(client, first.card, None, "allow_again")
    _at(monkeypatch, days=2)
    _receive(client, NEXT)
    assert _answer(client, _cards(client)[0], None, "no").card.letters == 1
    _at(monkeypatch, days=14)
    assert client.expire_holds() == 1


ROOT = "/api/mail/checks"
POST = ROOT + "/answer"


@pytest.fixture
def endpoint(management_http, monkeypatch):
    with BotService() as bots:
        bots.ensure_main_bot()
    db = ui_server._projects_engine()
    with db.begin() as conn:
        conn.execute(models.state_meta.insert().values(key="experimental.mailbox", value_json='{"enabled":true}', updated_at="1"))
    cfg = V2Config.load()
    cloud = cfg.remote_access.vibe_cloud
    store = PeerMailStore(mail.MailStore(db), Binding(cloud.backend_url.rstrip("/"), cloud.instance_id), mail.instance_label(cfg))
    assert _receive(store, BOB, to_bot="main").action == "stored"
    assert _receive(store, ROTATED, to_bot="main").action == "held"
    lookup = AsyncMock(return_value=asdict(ROTATED))
    monkeypatch.setattr(internal_client, "mail_lookup", lookup)
    return management_http("owner"), store, lookup


def _request(card, answer="yes"):
    return {key: card[key] for key in ("instance_id", "key_id", "address", "cause")} | {"answer": answer}


def test_http_owner_no_is_local_even_if_key_changes_and_undo_may_be_offline(endpoint, monkeypatch):
    call, store, lookup = endpoint
    response = call("GET", ROOT)
    assert response.status_code == 200 and response.headers["Cache-Control"] == "private, no-store"
    original, = response.get_json()["checks"]
    assert set(original) == {"instance_id", "key_id", "address", "cause", "state", "can_confirm", "letters",
                             "placed_at", "answered_at", "bot"}
    assert original["bot"]["session_id"] == "ses_main" and original["address"] == "there.avibe.email"
    lookup.side_effect = TimeoutError
    retry = call("POST", POST, payload=_request(original))
    assert retry.status_code == 503 and retry.get_json() == {"error": "later"}
    lookup.assert_awaited_once_with(BOB.instance_id)
    _receive(store, NEXT, to_bot="main")
    events = []
    monkeypatch.setattr(broker, "publish", lambda event, data: events.append((event, data, _cards(store))))
    for _ in range(2):
        response = call("POST", POST, payload=_request(original, "no"))
        assert response.status_code == 200
        blocked = response.get_json()["card"]
        assert (blocked["state"], blocked["letters"], blocked["key_id"]) == ("blocked", 2, NEXT.key_id)
    assert lookup.await_count == 1 and events == [("mail.checks.updated", {}, _cards(store))]
    for _ in range(2):
        response = call("POST", POST, payload=_request(blocked, "allow_again"))
        assert response.status_code == 200 and response.get_json() == {"card": None}
    assert lookup.await_count == 2 and not _cards(store) and not store.ready_holds()
    assert _receive(store, NEXT, to_bot="main").action == "held"


@pytest.mark.parametrize("race", ["another_no", "another_yes", "twice", "reset", "new_pairing", "off", "off_on", "receive"])
async def test_answer_fences_changes_after_lookup_started(homes, monkeypatch, race):
    store = _hold_after_rotation(homes)
    db = store.store.engine
    before, = _cards(store)
    request = web.parse_answer(_request(asdict(before)))
    owner = instance_owner_context()
    peer = homes.relay.keys["One"]
    entered, resume = asyncio.Event(), asyncio.Event()

    async def delayed(instance_id):
        assert instance_id == "One"
        entered.set()
        await resume.wait()
        return asdict(peer)

    monkeypatch.setattr(internal_client, "mail_lookup", delayed)
    click = asyncio.create_task(web.request_checks(db, owner, request))
    await asyncio.wait_for(entered.wait(), 3)
    if race == "another_no":
        assert _answer(store, before, None, "no").status == 200
    elif race == "another_yes":
        assert _answer(store, before, peer).status == 200
    elif race == "twice":
        _receive(store, replace(NEXT, instance_id="One", label="one"))
    elif race == "receive":
        _receive(store, peer, opened=_opened(peer, recipient=homes.relay.keys["Two"]))
    elif race == "new_pairing":
        cfg = V2Config.load()
        cfg.remote_access.vibe_cloud.instance_secret = "different-generation"
        cfg.save()
    elif race == "reset":
        from vibe.binding_admission import reset_intent_path
        reset_intent_path().write_text("{}")
    else:
        with db.begin() as conn:
            switch = models.state_meta.update().filter_by(key="experimental.mailbox")
            conn.execute(switch.values(value_json="false", updated_at="off"))
            if race == "off_on":
                conn.execute(switch.values(value_json='{"enabled":true}', updated_at="on"))
    resume.set()
    result, status = await click
    if race in ("another_yes", "receive"):
        assert status == 200 and result["card"]["state"] == "kept"
        assert result["card"]["letters"] == (2 if race == "receive" else 1)
    else:
        assert status == 409
        if race == "another_no":
            assert result["card"]["state"] == "blocked"
        elif race in ("new_pairing", "off_on"):
            assert result["card"] == asdict(before) and result["card"]["state"] == "open"
        elif race == "twice":
            assert result["card"]["key_id"] == NEXT.key_id and result["card"]["state"] == "open"
        else:
            assert result == {"card": None}
        with db.connect() as conn:
            assert not conn.execute(select(models.mail_held).filter_by(state="ready")).first()
            assert conn.scalar(select(models.mail_pins.c.key_id).filter_by(instance_id="One")) != peer.key_id


def test_http_authority_session_flags_and_switch(endpoint, management_http, monkeypatch):
    call, store, lookup = endpoint
    assert call("GET", "/api/session").get_json()["mailbox"] is True
    body = _request(asdict(_cards(store)[0]))
    for role, source in [("member", None), ("viewer", None), ("owner", "organization_group")]:
        other = management_http(role, access_source=source)
        assert not other("GET", "/api/session").get_json().get("mailbox")
        assert other("GET", ROOT).status_code == other("POST", POST, payload=body).status_code == 403
    assert call("GET", ROOT + "?session_id=ses_main").status_code == 403
    assert call("POST", POST, payload=body | {"session_id": "ses_main"}).status_code == 403
    assert call("POST", POST, payload=body, csrf=False).status_code == 403
    with invocation_authority(instance_owner_context()), pytest.raises(InstanceAuthorizationError):
        web.authorize(instance_owner_context(), True, {})
    with pytest.raises(InstanceAuthorizationError):
        web.authorize(instance_owner_context(), True, {"X-Avibe-Session-Id": "ses_main"})
    from vibe.authorization import AuthorizationContext
    remote = AuthorizationContext(is_remote=True, instance_role="owner", subject="owner", instance_access_source="owner",
                                  instance_id="not-here")
    monkeypatch.setattr(ui_server, "_request_authorization_context", lambda *args: remote)
    assert call("GET", ROOT).status_code == call("POST", POST, payload=body).status_code == 403
    monkeypatch.setattr(ui_server, "_request_authorization_context", lambda *args: replace(remote, instance_id="inst_123"))
    with store.store.engine.begin() as conn:
        conn.execute(models.state_meta.delete().filter_by(key="experimental.mailbox"))
    assert not call("GET", "/api/session").get_json().get("mailbox")
    statements = []
    event.listen(store.store.engine, "before_cursor_execute", lambda c, cur, sql, *a: statements.append(sql))
    assert call("GET", ROOT).get_json() == {"checks": []}
    assert call("POST", POST, payload=body).status_code == 409
    assert not any("mail_changes" in sql for sql in statements)
    lookup.assert_not_awaited()


@pytest.mark.parametrize("release", [True, False])
async def test_busy_no_retries_the_writer_or_returns_later_without_mutation(homes, monkeypatch, release):
    # Real SQLite contention; shorten only the busy timeout, not the number of attempts.
    store = _hold_after_rotation(homes)
    db = store.store.engine
    card, = _cards(store)
    request = web.parse_answer(_request(asdict(card), "no"))
    lookup = AsyncMock()
    monkeypatch.setattr(internal_client, "mail_lookup", lookup)
    busy = []
    with db.connect() as holder:
        holder.exec_driver_sql("BEGIN IMMEDIATE")

        @event.listens_for(db, "checkout")
        def shorten(raw, *args):
            raw.execute("PRAGMA busy_timeout=10")

        @event.listens_for(db, "handle_error")
        def contention(context):
            busy.append(context.original_exception)
            if release:
                holder.rollback()

        result, code = await web.request_checks(db, instance_owner_context(), request)
    assert len(busy) == (1 if release else 3)
    lookup.assert_not_awaited()
    if release:
        assert code == 200 and result["card"]["state"] == "blocked"
    else:
        assert (code, result) == (503, {"error": "later"}) and _cards(store) == [card]


@pytest.mark.parametrize("binding_locked", [False, True])
async def test_local_no_without_relay_secret_never_hides_a_live_question(homes, binding_locked):
    store = _hold_after_rotation(homes)
    card, = _cards(store)
    cfg = V2Config.load()
    cfg.remote_access.vibe_cloud.instance_secret = ""
    if binding_locked:
        cfg.remote_access.vibe_cloud.session_secret = ""
    cfg.save()
    request = web.parse_answer(_request(asdict(card), "no"))
    result = await web.request_checks(store.store.engine, instance_owner_context(), request)
    if binding_locked:
        assert result == ({"error": "later"}, 503)
        assert await web.request_checks(store.store.engine, instance_owner_context(), None) == ({"error": "later"}, 503)
        assert _cards(store) == [card]
    else:
        assert result[1] == 200 and result[0]["card"]["state"] == "blocked"


async def test_retrying_exchange_waits_for_connect_slot_and_stops_a_stalled_lookup(homes, monkeypatch):
    store = _hold_after_rotation(homes)
    work = ExchangeWork(store.store.engine, None)
    work.service = service = homes.use("Two")
    service.state = State.RETRY
    entered, waiting = threading.Event(), threading.Event()
    original = mail_relay._CONNECTING.acquire

    def observe(*args, **kwargs):
        waiting.set()
        return original(*args, **kwargs)

    monkeypatch.setattr(mail_relay._CONNECTING, "acquire", observe)
    homes.relay.stall = True
    homes.relay.after["lookup"] = entered.set
    assert original(timeout=1)
    try:
        lookup = asyncio.create_task(asyncio.to_thread(service.lookup, "One", time.monotonic() + 20))
        assert await asyncio.to_thread(waiting.wait, 2)
    finally:
        mail_relay._CONNECTING.release()
    assert await asyncio.to_thread(entered.wait, 2)
    await asyncio.to_thread(work.stop)
    assert await asyncio.wait_for(lookup, 1) is None and homes.relay.interrupted


@pytest.mark.parametrize("lookup", [False, True], ids=["off", "lookup"])
def test_shutdown_interrupts_mail_before_a_shared_worker_is_free(homes, lookup):
    from concurrent.futures import ThreadPoolExecutor

    from core.controller import Controller

    if lookup:
        _hold_after_rotation(homes)
    else:
        homes.switch_off("Two")
    service = homes.use("Two")
    work = ExchangeWork(service.engine, None)
    if lookup:
        work.service = service
        homes.relay.stall = True

    async def exercise():
        loop = asyncio.get_running_loop()
        loop.set_default_executor(ThreadPoolExecutor(max_workers=1))
        release, entered = threading.Event(), asyncio.Event()
        quiesced = []

        def started():
            loop.call_soon_threadsafe(entered.set)

        def occupy():
            if lookup:
                homes.relay.after["lookup"] = started
                return service.lookup("One", time.monotonic() + 20)
            started()
            release.wait(5)

        controller = Controller.__new__(Controller)
        controller.runtime_work_supervisor = SimpleNamespace(
            quiesce=lambda: quiesced.append(not work.stopped), stop=AsyncMock())
        controller.mail_exchange = work
        busy = loop.run_in_executor(None, occupy)
        try:
            await asyncio.wait_for(entered.wait(), 2)
            assert not busy.done()
            await asyncio.wait_for(controller._stop_runtime_work_stack(), 1)
            assert quiesced == [True] and work.stopped
            if lookup:
                assert await asyncio.wait_for(asyncio.shield(busy), 1) is None and homes.relay.interrupted
            else:
                assert not busy.done()
        finally:
            release.set()
            work.stop()
            await busy

    asyncio.run(exercise())


async def test_internal_lookup_slot_outlives_request_deadline(monkeypatch):
    # A request timeout cancels a waiter, not a Python thread. The live-pull
    # test alone cannot detect pool exhaustion after a string of timeouts.
    started, release, exited = threading.Event(), threading.Event(), threading.Event()
    calls = []

    def lookup(peer, deadline):
        calls.append(peer)
        started.set()
        release.wait(5)
        exited.set()
        return None

    lane = SimpleNamespace(service=SimpleNamespace(lookup=lookup), stopped=False)
    app = internal_server.create_app(SimpleNamespace(mail_exchange=lane))
    monkeypatch.setattr(internal_server, "_MAIL_LOOKUP_TIMEOUT", 0.5)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as sock:
        def check(peer):
            return sock.post("/internal/mail/lookup", json={"instance_id": peer})

        first = asyncio.create_task(check("first"))
        try:
            assert await asyncio.to_thread(started.wait, 2)
            assert (await check("busy")).json() == {"peer": None}
            assert not first.done()
            assert (await first).json() == {"peer": None}
            assert (await check("still-busy")).json() == {"peer": None}
            assert calls == ["first"]
        finally:
            release.set()
            await first
        assert await asyncio.to_thread(exited.wait, 2)
        for _ in range(20):
            await check("next")
            if len(calls) > 1:
                break
            await asyncio.sleep(0.01)
        assert calls == ["first", "next"]


async def test_internal_socket_validates_one_peer_off_loop_while_pull_is_live(homes, monkeypatch):
    store = _hold_after_rotation(homes)
    service = homes.use("Two")
    app = internal_server.create_app(SimpleNamespace(mail_exchange=SimpleNamespace(service=service, stopped=False)))
    main = threading.get_ident()
    sql_threads, checks = [], []
    event.listen(service.engine, "before_cursor_execute", lambda *a: sql_threads.append(threading.get_ident()))
    original = homes.relay.dispatch

    def record(name, action, data):
        if action == "lookup" and data.get("instance_id") == "One":
            checks.append((threading.get_ident(), data))
        return original(name, action, data)

    monkeypatch.setattr(homes.relay, "dispatch", record)
    entered, finish = threading.Event(), threading.Event()

    def pause():
        entered.set()
        finish.wait(8)

    homes.relay.after["pull"] = pause
    pull = asyncio.create_task(asyncio.to_thread(service.tick, wake=True))
    try:
        assert await asyncio.to_thread(entered.wait, 3)
        abort = service.stop._abort
        assert abort is not None
        old = homes.pipes.calls["seal"]
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as sock:
            assert (await sock.get("/internal/mail/checks")).status_code == 404
            assert (await sock.post("/internal/mail/checks/answer", json={})).status_code == 404
            path = "/internal/mail/lookup"
            for rejected in ({"label": "one"}, {"instance_id": "One", "answer": "yes"}):
                assert (await sock.post(path, json=rejected)).status_code == 400
            reply = await asyncio.wait_for(sock.post(path, json={"instance_id": "One"}), 3)
        assert reply.json() == {"peer": asdict(homes.relay.keys["One"])}
        assert sql_threads and main not in sql_threads and len(checks) == 1
        assert checks[0][0] != main and checks[0][1] == {"instance_id": "One"}
        assert homes.pipes.calls["seal"] == old + 1
        assert not pull.done() and not service.stop.is_set() and service.stop._abort is abort
    finally:
        finish.set()
        await pull
    assert _cards(store)[0].state == "open"
    homes.switch_off("Two")
    assert await asyncio.to_thread(service.lookup, "One", time.monotonic() + 20) is None
    assert len(checks) == 1
