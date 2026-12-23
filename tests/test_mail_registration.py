"""Owner's key recovery. The helper and relay survive; the exchange process does not."""
from __future__ import annotations

import asyncio
import multiprocessing
import os
import random
import threading
from dataclasses import asdict
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from sqlalchemy import select

from config.v2_config import V2Config
from core import internal_server, mail, mail_state
from core.mail_exchange_work import ExchangeWork
from core.mail_exchange import Outcome, State
from core.mail_peer import Wait
from core.mail_registration import Registration
from core.mail_relay import Relay
from storage import models
from storage.db import get_cached_sqlite_engine
from tests.mail_relay_double import RelayDouble, uid
from tests.test_mail_checks import _answer, _cards, endpoint as endpoint
from tests.test_mail_exchange import MailExchange, _hold_after_rotation, homes as homes
from tests.test_mail_peer import _owner
from tests.test_member_management_parity import management_http as management_http
from vibe import internal_client, mail_custody as custody, mail_identity as identity, runtime
from vibe.authorization import instance_owner_context
from vibe.mailbox_settings import request_mailbox
from vibe.sse_broker import broker

ROOT = "/api/settings/experimental/mailbox"
POST = ROOT + "/new-key"


@pytest.fixture
def owner(homes, monkeypatch):
    async def snapshot():
        return asdict(homes.services["Two"].observation)

    async def request(**kwargs):
        return await request_mailbox(homes.use("Two").engine, instance_owner_context(), **kwargs)

    monkeypatch.setattr(internal_client, "mail_state", snapshot)
    monkeypatch.setattr(internal_client, "wake_mail_exchange", lambda: None)
    return request


def _backup_and_change_directory(homes):
    # A second installation presented its own pair. This computer still
    # has the former slot and can read the holds addressed to it.
    homes.use("Two")
    path = identity.mail_key_path()
    original = path.read_bytes()
    pair = identity.create_candidate()
    proof = identity.attest_snapshot(pair)
    relay = Relay(("https://backend.test", "Two", homes.relay.devices["Two"]), lambda: None)
    relay.put(homes.relay.state["Two"], pair.candidate, proof)
    other = identity.install_candidate(pair)
    working = path.read_bytes()
    path.write_bytes(original)
    assert homes.tick("Two", restart=True) == State.OWNER
    assert homes.relay.keys["Two"].key_id == other.current.key_id
    return working


def _held(homes):
    with homes.use("Two").engine.connect() as conn:
        return conn.execute(select(models.mail_held.c.recipient_key_id, models.mail_held.c.state)).all()


async def _ask(owner):
    view, status = await owner()
    assert status == 200 and view["line"] in ("key_gone", "letters_left") and not view["working"]
    seen = view["seen"]
    assert seen and await owner(seen=seen) == ({}, 202)
    return seen


def _crash_at(pipe, now, boundary):
    """Spawn, never fork the parent's SQLite handles. No real network or helper."""
    patch = pytest.MonkeyPatch()
    server = RelayDouble(patch)
    patch.setattr(mail, "_now", lambda: now)

    def remote(kind, *args):
        pipe.send((kind, args))
        return pipe.recv()

    def relay(*args):
        answer = remote("relay", *args)
        if boundary == 4 and args[1] == "put" and answer[0] == 200:
            os._exit(84)  # the relay has committed; even the response is lost
        return answer

    patch.setattr(server, "dispatch", relay)
    server.devices["Two"] = V2Config.load().remote_access.vibe_cloud.instance_secret
    patch.setattr(custody, "_call", lambda *args: remote("helper", *args))

    def stop_after(method, phase=None):
        actual = getattr(Registration, method)

        def wrapped(self, *args, **kwargs):
            result = actual(self, *args, **kwargs)
            if phase is None or args[0] == phase:
                os._exit(80 + boundary)
            return result
        patch.setattr(Registration, method, wrapped)

    if boundary == 1:
        stop_after("_move", "drain")
    elif boundary == 2:
        stop_after("_drain")
    elif boundary == 3:
        stop_after("_publish", "stage")
    elif boundary == 5:
        stop_after("_publish", "install")
    elif boundary == 6:
        stop_after("_cleanup")
    service = MailExchange(get_cached_sqlite_engine())
    service.tick()
    raise AssertionError((boundary, service.state))


def _kill_exchange(homes, step):
    ctx = multiprocessing.get_context("spawn")
    frontend, child = ctx.Pipe()
    process = ctx.Process(target=_crash_at, args=(child, homes.relay.now, step))
    process.start()
    child.close()
    try:
        while frontend.poll(30):
            try:
                kind, args = frontend.recv()
            except EOFError:
                break
            frontend.send((homes.relay.dispatch if kind == "relay" else homes.pipes)(*args))
        process.join(5)
        assert process.exitcode == 80 + step
    finally:
        frontend.close()
        if process.is_alive():
            process.kill()
            process.join(5)


@pytest.mark.parametrize("step", range(1, 7))
async def test_process_death_at_every_cutover_boundary(homes, owner, step):
    store = _hold_after_rotation(homes)
    # Leave both a superseded and an approved hold. One must disappear and
    # the other must become a real received letter, exactly once.
    homes.use("One")
    identity.install_candidate(identity.create_candidate())
    del homes.relay.keys["One"], homes.relay.registered["One"]
    assert homes.tick("One", restart=True) == State.READY
    assert homes.send().outcome == Outcome.ACCEPTED
    assert homes.tick("Two") == State.READY
    peer = homes.relay.keys["One"]
    _owner(store).approve(peer.instance_id, peer.key_id, peer.label, peer)
    assert len(_held(homes)) == 2 and len(store.ready_holds()) == 1
    _backup_and_change_directory(homes)
    before = homes.pipes.calls["provision"]
    retired = set(homes.relay.retired["Two"])
    other = homes.relay.keys["Two"]
    seen = await _ask(owner)
    _kill_exchange(homes, step)
    assert len(homes.received()) == (1 if step == 1 else 2)
    assert len(_held(homes)) == (2 if step == 1 else int(step < 6))
    homes.relay.advance(900)  # the deadline limits starting, not recovery
    assert await owner(seen=seen) == ({}, 202)
    assert homes.tick("Two", restart=True) == State.READY
    assert homes.tick("Two", restart=True) == State.READY
    saved = identity.read_snapshot()
    assert not saved.candidate and saved.current.key_id == homes.relay.keys["Two"].key_id
    assert homes.pipes.calls["provision"] == before + 1
    assert homes.relay.retired["Two"] == retired.union(other.keys()[:2])
    assert not _held(homes) and len(homes.received()) == 2
    assert await owner(seen=seen) == ({}, 202)
    assert not (await owner())[0]["working"]


async def test_saved_pair_named_by_directory_wins_even_without_decision(homes, owner):
    _hold_after_rotation(homes)
    pair = identity.create_candidate()
    relay = Relay(("https://backend.test", "Two", homes.relay.devices["Two"]), lambda: None)
    relay.put(homes.relay.state["Two"], pair.candidate, identity.attest_snapshot(pair))
    with homes.use("Two").engine.begin() as conn:
        conn.execute(models.state_meta.delete().filter_by(key=mail_state.JOURNAL))
    provisioned = homes.pipes.calls["provision"]
    assert homes.tick("Two", restart=True) == State.READY
    assert identity.read_snapshot().current == pair.candidate and not _held(homes)
    assert homes.pipes.calls["provision"] == provisioned and (await owner())[0]["line"] is None


@pytest.mark.parametrize("race", ["restore", "repaired", "off_on", "relay", "expired"])
async def test_old_window_cannot_extend_or_retarget_an_unstarted_decision(homes, owner, race):
    homes.start()
    good = _backup_and_change_directory(homes)
    before = homes.relay.keys["Two"]
    seen = await _ask(owner)
    homes.relay.advance(590)
    assert await owner(seen=seen) == ({}, 202)
    if race == "restore":
        identity.mail_key_path().write_bytes(good)
    elif race == "repaired":
        config = V2Config.load()
        config.remote_access.vibe_cloud.session_secret = uid()
        config.remote_access.vibe_cloud.instance_secret = homes.relay.devices["Two"] = uid()
        config.save()
    elif race == "off_on":
        await owner(enabled=False)
        await owner(enabled=True)
        assert await owner(seen=seen) == ({}, 409)
    elif race == "relay":
        homes.relay.state["Two"] = uid().replace("-", "")
    else:
        homes.relay.advance(11)
    homes.tick("Two", restart=True)
    assert homes.relay.keys["Two"] == before and not identity.read_snapshot().candidate
    if race in ("restore", "expired", "relay"):
        assert (await owner())[0]["result"] == "unchanged"
        assert (await owner())[0]["result"] is None


@pytest.mark.parametrize("seed", [11, 192, 352, 671, 1400, 6827])
async def test_one_click_under_generated_orders_of_restores_windows_repairs_and_switch(homes, owner, seed):
    store = _hold_after_rotation(homes)
    peer = homes.relay.keys["One"]
    _owner(store).approve(peer.instance_id, peer.key_id, peer.label, peer)
    good = _backup_and_change_directory(homes)
    first = homes.relay.keys["Two"]
    original = identity.mail_key_path().read_bytes()
    token = (await owner())[0]["seen"]
    accepted = False
    invalidated = False
    enabled = True
    prior = None
    order = ["restore", "pair", "off", "on", "loss", "click", "click", "click", "tick", "tick", "tick", "restart"]
    random.Random(seed).shuffle(order)
    for index, action in enumerate(order):
        if action == "restore":
            invalidated = True
            identity.mail_key_path().write_bytes(good)
        elif action == "pair":
            invalidated = True
            config = V2Config.load()
            config.remote_access.vibe_cloud.instance_secret = homes.relay.devices["Two"] = uid()
            config.remote_access.vibe_cloud.session_secret = uid()
            config.save()
        elif action in ("off", "on"):
            enabled = action == "on"
            invalidated |= not enabled
            await owner(enabled=enabled)
        elif action == "loss":
            homes.relay.losses["put"] = "after"
        elif action == "click":
            _, status = await owner(seen=token)
            if not accepted:
                assert status == (409 if invalidated else 202), order
            accepted |= status == 202
        else:
            homes.tick("Two", restart=action == "restart")
        key = homes.relay.keys["Two"]
        if key != first:
            if prior is None:
                assert accepted and not invalidated and enabled, order
            prior = prior or key
            assert prior == key and not _held(homes), order
            if enabled:
                assert len(homes.received()) == 2, order
        elif enabled:
            # Restoring the other installation's working file removes the
            # only old slot. Ordinary registration then removes its stranded
            # holds. Until that restore, every approved letter must survive.
            total = len(homes.received()) + len(store.ready_holds())
            if "restore" not in order[:index + 1]:
                assert total == 2, order
            elif total != 2:
                assert identity.mail_key_path().read_bytes() == good and not _held(homes), order
        homes.relay.advance(10)
    # Return to the readable old backup if nothing was published. Never
    # simulate recovery by accepting another destructive decision.
    if not prior:
        identity.mail_key_path().write_bytes(original)
    await owner(enabled=True)
    homes.tick("Two", restart=True)
    assert homes.relay.keys["Two"] == (prior or first), order


async def test_refusal_preserves_current_and_approval_is_fenced_in_the_writer(homes, owner):
    store = _hold_after_rotation(homes)
    _backup_and_change_directory(homes)
    old = identity.read_snapshot().current
    await _ask(owner)
    assert _answer(store, _cards(store)[0], homes.relay.keys["One"]).status == 503
    homes.relay.override["put"] = 409, {"error": "new_key_required"}
    homes.tick("Two")
    assert identity.read_snapshot().current == old and not identity.read_snapshot().candidate
    assert (await owner())[0]["result"] == "unchanged"
    assert _answer(store, _cards(store)[0], homes.relay.keys["One"]).status == 200


async def test_keychain_and_explicit_wakes_interrupt_the_durable_absence_pause(homes, owner):
    homes.start()
    server = homes.relay
    server.override["get"] = 404, b"missing"
    assert homes.tick("Two", restart=True) == State.ABSENT
    assert (await owner())[0]["line"] == "not_offered"
    del server.override["get"]
    homes.pipes.locked = True
    service = homes.use("Two")
    service.tick(recheck=True)
    assert (await owner())[0]["line"] == "allow"
    homes.pipes.locked = False
    service.tick(recheck=True)
    assert service.state == State.READY
    assert (await owner())[0]["line"] is None
    _backup_and_change_directory(homes)
    seen = await _ask(owner)
    assert (await owner())[0]["working"]
    server.override["get"] = 404, b"missing"
    assert homes.tick("Two") == State.ABSENT
    assert (await owner())[0]["working"]
    del server.override["get"]
    assert await owner(seen=seen) == ({}, 202)
    assert homes.tick("Two", restart=True) == State.READY


async def test_open_limit_and_unavailable_helper_never_authorize_loss(homes, owner, monkeypatch):
    store = _hold_after_rotation(homes)
    peer = homes.relay.keys["One"]
    _owner(store).approve(peer.instance_id, peer.key_id, peer.label, peer)
    _backup_and_change_directory(homes)
    before = homes.relay.keys["Two"]
    await _ask(owner)
    with monkeypatch.context() as patch:
        patch.setattr(type(store), "open_budget", lambda self: Wait(homes.relay.now + timedelta(minutes=1)))
        homes.tick("Two")
    assert store.ready_holds() and homes.relay.keys["Two"] == before
    with monkeypatch.context() as patch:
        patch.setattr(identity, "open_letter", lambda *a, **k: custody.MailOpenUnavailable())
        homes.tick("Two", restart=True)
    assert store.ready_holds() and homes.relay.keys["Two"] == before
    homes.relay.advance(180)
    assert homes.tick("Two", restart=True) == State.READY
    assert len(homes.received()) == 2 and not _held(homes)


async def test_unreadable_requires_continuity_and_proved_new_custody(homes, owner, monkeypatch):
    store = _hold_after_rotation(homes)
    peer = homes.relay.keys["One"]
    _owner(store).approve(peer.instance_id, peer.key_id, peer.label, peer)
    old = identity.read_snapshot().current
    actual = custody.attest

    def unavailable(path, slot):
        if slot == old:
            raise custody.SlotUnavailable()
        return actual(path, slot)

    real_open = identity.open_letter

    def failed_open(snapshot, **kw):
        if snapshot.current == old:
            return custody.MailOpenUnavailable(failed_slot=True)
        return real_open(snapshot, **kw)

    monkeypatch.setattr(identity, "open_letter", failed_open)
    monkeypatch.setattr(custody, "attest", unavailable)
    assert homes.tick("Two", restart=True) == State.CUSTODY
    assert (await owner())[0]["line"] is None
    homes.relay.advance(601)
    homes.relay.override["get"] = 503, {"error": "unavailable"}
    assert homes.tick("Two", restart=True) == State.RETRY
    del homes.relay.override["get"]
    homes.tick("Two", restart=True)
    assert (await owner())[0]["line"] == "unreadable"
    homes.relay.advance(86400)
    homes.tick("Two", restart=True)
    await _ask(owner)
    homes.pipes.locked = True
    assert homes.tick("Two") == State.KEYCHAIN
    assert (await owner())[0]["line"] == "allow" and store.ready_holds()
    homes.pipes.locked = False
    assert homes.tick("Two", restart=True) == State.READY
    assert not _held(homes) and identity.read_snapshot().current != old


@pytest.mark.parametrize("kind", ["foreign", "retired", "damaged", "absent"])
async def test_inaccessible_holds_wait_for_explicit_consent(homes, owner, kind):
    _hold_after_rotation(homes)
    path = identity.mail_key_path()
    instance = "Two"
    expected = "letters_left"
    if kind == "foreign":
        cfg = V2Config.load()
        cloud = cfg.remote_access.vibe_cloud
        instance = cloud.instance_id = "Third"
        cloud.instance_secret = homes.relay.devices[instance] = uid()
        cloud.public_url = "https://third-app.example.test"
        cfg.save()
    elif kind == "retired":
        homes.relay.retire(instance)
    else:
        expected = "key_gone"
        if kind == "damaged":
            path.write_bytes(b"\xff-not-a-slot")
        else:
            path.unlink()
    before = path.read_bytes() if path.exists() else None
    assert homes.tick("Two", restart=True) == State.OWNER
    assert (await owner())[0]["line"] == expected and _held(homes)
    assert (path.read_bytes() if path.exists() else None) == before
    await _ask(owner)
    assert homes.tick("Two") == State.READY
    assert not _held(homes) and identity.read_snapshot().current.key_id == homes.relay.keys[instance].key_id


@pytest.mark.parametrize("device,expected", [("invalid_device_secret", "pair_again"), ("rebind_required", "pair_again"),
                                              ("forbidden", None)])
async def test_pairing_advice_does_not_guess_from_an_ordinary_auth_failure(homes, owner, device, expected):
    service = homes.use("Two")
    server = homes.relay
    status = {"invalid_device_secret": 401, "rebind_required": 409, "forbidden": 403}[device]
    server.override["get"] = status, {"error": device}
    service.tick()
    assert (await owner())[0]["line"] == expected
    config = V2Config.load()
    cloud = config.remote_access.vibe_cloud
    cloud.instance_kind = "organization"
    config.save()
    service.tick(recheck=True)
    assert (await owner())[0]["line"] == ("not_offered" if expected else None)
    cloud.instance_kind = "personal"
    cloud.enabled = False
    config.save()
    assert (await owner())[0]["line"] == "pair"


async def test_new_pairing_does_not_inherit_a_durable_absence_pause(homes, owner):
    homes.relay.override["get"] = 404, b"not deployed"
    assert homes.tick("Two") == State.ABSENT
    config = V2Config.load()
    config.remote_access.vibe_cloud.instance_secret = homes.relay.devices["Two"] = uid()
    config.remote_access.vibe_cloud.session_secret = uid()
    config.save()
    del homes.relay.override["get"]
    assert homes.tick("Two", restart=True) == State.READY
    assert (await owner())[0]["line"] is None


async def test_two_second_snapshot_deadline_never_writes_consent(homes, owner, monkeypatch):
    homes.start()
    _backup_and_change_directory(homes)
    seen = (await owner())[0]["seen"]
    stuck = asyncio.Event()
    monkeypatch.setattr(internal_client, "mail_state", stuck.wait)
    status, decision = await asyncio.wait_for(asyncio.gather(owner(), owner(seen=seen)), 4)
    assert status[0]["line"] is None and decision == ({"error": "later"}, 503)
    with homes.use("Two").engine.connect() as conn:
        assert not mail_state.approvals_paused(conn)


@pytest.mark.parametrize("problem", ["missing_helper", "unsafe_file"])
async def test_unsafe_inputs_start_a_durable_clock_but_never_supply_consent(homes, owner, monkeypatch, problem):
    homes.start()
    homes.use("Two")
    if problem == "unsafe_file":
        path = identity.mail_key_path()
        path.rename(path.with_suffix(".away"))
        path.symlink_to(path.with_suffix(".away"))
    else:
        def missing(*args, **kwargs):
            raise custody.MailCustodyError()
        monkeypatch.setattr(custody, "attest", missing)
    assert homes.tick("Two", restart=True) == State.CUSTODY
    homes.relay.advance(86401)
    assert homes.tick("Two", restart=True) == State.CUSTODY
    view, _ = await owner()
    assert view["line"] == "unreadable" and not view["seen"]


@pytest.mark.parametrize("reason", ["stopping", "lost_lease"])
async def test_retired_worker_must_not_expire_consent(homes, owner, monkeypatch, reason):
    _hold_after_rotation(homes)
    _backup_and_change_directory(homes)
    seen = await _ask(owner)
    homes.relay.advance(601)
    service = homes.use("Two")
    if reason == "stopping":
        service.stop.set()
    else:
        service.requires_lease = True
        monkeypatch.setattr(runtime, "current_process_owns_service_instance", lambda: False)
    assert homes.tick("Two") == State.OFF
    with service.engine.connect() as conn:
        job = mail_state.read(conn)
        assert job.phase == "asked" and job.seen == seen


async def test_full_sync_uses_the_exchange_database_not_the_default(homes, owner, tmp_path):
    _hold_after_rotation(homes)
    _backup_and_change_directory(homes)
    default = homes.use("Two").engine
    explicit = get_cached_sqlite_engine(tmp_path / "exchange.sqlite")
    with default.connect() as src, explicit.connect() as dest:
        src.connection.driver_connection.backup(dest.connection.driver_connection)
    homes.services["Two"] = MailExchange(explicit)
    assert homes.tick("Two") == State.OWNER
    await _ask(owner)
    assert homes.tick("Two") == State.READY
    assert identity.read_snapshot().current.key_id == homes.relay.keys["Two"].key_id
    with explicit.connect() as conn:
        assert mail_state.read(conn).phase == "done"
    with default.connect() as conn:
        assert mail_state.read(conn).seen is None


async def test_unstarted_consent_expires_even_during_an_hour_without_a_relay(homes, owner, monkeypatch):
    store = _hold_after_rotation(homes)
    _backup_and_change_directory(homes)
    await _ask(owner)
    with monkeypatch.context() as patch:
        patch.setattr(internal_client, "mail_state", AsyncMock(side_effect=OSError))
        assert (await owner())[0]["working"]
    homes.relay.override["get"] = 404, b"missing"
    assert homes.tick("Two") == State.ABSENT
    before = homes.relay.calls.copy()
    homes.relay.advance(600)
    homes.tick("Two")
    view, _ = await owner()
    assert not view["working"] and view["line"] == "not_offered" and view["result"] == "unchanged"
    assert homes.relay.calls == before
    assert _answer(store, _cards(store)[0], homes.relay.keys["One"]).status == 200


async def test_keychain_prompt_during_pull_stays_visible_across_paused_ticks(homes, owner):
    homes.start()
    homes.pipes.locked = True
    for _ in range(10):
        homes.relay.advance(30)
        assert homes.tick("Two") == State.KEYCHAIN
        assert (await owner())[0]["line"] == "allow"


async def test_limit_and_repair_keep_the_only_pair_a_delayed_put_may_name(homes, owner):
    _hold_after_rotation(homes)
    _backup_and_change_directory(homes)
    await _ask(owner)
    homes.relay.losses["put"] = "before"
    assert homes.tick("Two") == State.RETRY
    candidate = identity.read_snapshot().candidate
    homes.relay.override["put"] = 429, {"error": "rate_limited"}
    homes.relay.advance(120)
    assert homes.tick("Two", restart=True) == State.RETRY
    assert (await owner())[0]["working"] and identity.read_snapshot().candidate == candidate
    del homes.relay.override["put"]
    homes.relay.advance(120)
    homes.relay.losses["put"] = "after"
    homes.tick("Two", restart=True)
    identity.install_candidate(identity.read_snapshot())  # a predecessor did only step 5
    config = V2Config.load()
    config.remote_access.vibe_cloud.instance_secret = homes.relay.devices["Two"] = uid()
    config.save()
    assert homes.tick("Two", restart=True) == State.READY
    assert not _held(homes) and (await owner())[0]["result"] is None
    assert identity.read_snapshot().current == candidate


async def test_socket_only_offers_cached_state_and_worker_wake(homes, owner):
    _hold_after_rotation(homes)
    _backup_and_change_directory(homes)
    view, _ = await owner()
    entered, release = threading.Event(), threading.Event()

    def notify(*lanes):
        entered.set()
        release.wait(5)

    service = homes.use("Two")
    lane = ExchangeWork(service.engine, SimpleNamespace(notify=notify))
    lane.service = service
    app = internal_server.create_app(SimpleNamespace(mail_exchange=lane))
    before = homes.relay.calls.copy()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        url = "/internal/mail/state"
        assert (await client.post(url, json={"seen": view["seen"]})).status_code == 400
        wake = asyncio.create_task(client.post(url, json={"wake": True}))
        try:
            assert await asyncio.to_thread(entered.wait, 2)
            answer = await asyncio.wait_for(client.post(url, json={}), 1)
            assert not wake.done() and answer.json()["seen"] == view["seen"]
        finally:
            release.set()
            await wake
    assert homes.relay.calls == before
    with service.engine.connect() as conn:
        assert not mail_state.approvals_paused(conn)


async def test_confirmed_replacement_resumes_after_off_and_lost_reply(homes, owner):
    _hold_after_rotation(homes)
    _backup_and_change_directory(homes)
    await _ask(owner)
    homes.relay.losses["put"] = "after"
    assert homes.tick("Two") == State.RETRY
    saved = identity.read_snapshot()
    assert saved.current and saved.candidate and saved.candidate.key_id == homes.relay.keys["Two"].key_id
    retired = set(homes.relay.retired["Two"])
    await owner(enabled=False)
    assert homes.tick("Two", restart=True) == State.OFF
    homes.relay.advance(3600)
    await owner(enabled=True)
    assert homes.tick("Two", restart=True) == State.READY
    assert identity.read_snapshot().current == saved.candidate and homes.relay.retired["Two"] == retired
    assert not _held(homes)


def test_owner_only_switch_offline_no_session_no_untrusted_verb(endpoint, management_http, monkeypatch):
    call, _, _ = endpoint
    snapshot = AsyncMock(side_effect=OSError)
    monkeypatch.setattr(internal_client, "mail_state", snapshot)
    monkeypatch.setattr(internal_client, "wake_mail_exchange", lambda: None)
    events = []
    monkeypatch.setattr(broker, "publish", lambda name, payload: events.append((name, payload)))
    for role, source in [("member", None), ("viewer", None), ("owner", "organization_group")]:
        other = management_http(role, access_source=source)
        assert other("GET", ROOT).status_code == 403
        assert other("PUT", ROOT, payload={"enabled": False}).status_code == 403
        assert other("POST", POST, payload={"seen": "stale"}).status_code == 403
    call = management_http("owner")
    assert call("GET", ROOT + "?session_id=ses_main").status_code == 403
    assert call("POST", POST, payload={"session_id": "ses_main", "seen": "stale"}).status_code == 403
    invalid = call("PUT", ROOT, payload={"enabled": 1})
    assert invalid.status_code == 400, invalid.get_json()
    assert call("PUT", ROOT, payload={"enabled": False}, csrf=False).status_code == 403
    assert call("PUT", ROOT, payload={"enabled": False}).get_json() == {
        "enabled": False, "line": None, "result": None, "seen": None, "working": False}
    snapshot.assert_not_called()
    assert events == [("mail.state.updated", {})]
    assert call("PUT", ROOT, payload={"enabled": True}).get_json()["enabled"]
    assert call("POST", POST, payload={"seen": "stale"}).status_code == 503
