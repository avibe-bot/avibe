"""Recovery across releases, worker handoffs and failed or late registrations."""
from dataclasses import asdict
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from sqlalchemy import select

from core import mail_state
from core.mail_exchange import Address, MigrationLockTimeout, State
from core.mail_exchange_work import ExchangeWork
from storage import models
from tests.test_mail_exchange import _hold_after_rotation, homes as homes
from tests.test_mail_peer import _owner
from tests.test_mail_recovery_histories import Stop, _interrupt, _pair, _previous_build
from tests.test_mail_registration import _ask, _backup_and_change_directory, owner as owner
from vibe import mail_custody as custody, mail_identity as identity


def _delay_first_put(server):
    late = []
    dispatch = server.dispatch

    def lose(name, action, body):
        if action == "put" and not late:
            late.append((name, action, dict(body)))
            raise OSError
        return dispatch(name, action, body)

    server.dispatch = lose
    return late


async def test_refused_pair_stays_until_a_delayed_put_can_no_longer_name_it(homes, owner):
    homes.start()
    _backup_and_change_directory(homes)
    await _ask(owner)
    server = homes.relay
    late = _delay_first_put(server)
    assert homes.tick("Two") == State.RETRY
    pair = identity.read_snapshot().candidate
    server.override["put"] = 403, {"error": "forbidden"}
    server.advance(130)
    homes.tick("Two", restart=True)
    del server.override["put"]
    assert identity.read_snapshot().candidate == pair
    server.apply(*late[0])
    assert server.keys["Two"].key_id == pair.key_id
    server.advance(700)
    assert homes.tick("Two", restart=True) == State.READY
    assert identity.read_snapshot().current == pair and (await owner())[0]["line"] is None


async def test_decision_does_not_begin_for_another_old_file(homes, owner):
    # Both files are wrong for the directory, but only one was confirmed.
    homes.start()
    homes.use("Two")
    path = identity.mail_key_path()
    earlier = path.read_bytes()
    identity.install_candidate(identity.create_candidate())
    del homes.relay.keys["Two"], homes.relay.registered["Two"]
    assert homes.tick("Two", restart=True) == State.READY
    _backup_and_change_directory(homes)
    before = homes.relay.keys["Two"]
    await _ask(owner)
    path.write_bytes(earlier)
    homes.tick("Two")
    assert homes.relay.keys["Two"] == before and path.read_bytes() == earlier
    assert (await owner())[0]["result"] == "unchanged"


@pytest.mark.parametrize("cause", ["rights", "replaced"])
async def test_the_clock_of_an_earlier_fault_never_condemns_a_working_key(homes, owner, monkeypatch, cause):
    homes.start()
    homes.use("Two")
    lost, stumble = set(), []

    def helper(path, op, request):
        key = (request.get("slot") or {}).get("key_id")
        if key in lost or (key and stumble and stumble.pop()):
            raise custody.SlotUnavailable()
        return homes.pipes(path, op, request)

    monkeypatch.setattr(custody, "_call", helper)
    if cause == "rights":
        path = identity.mail_key_path()
        path.chmod(0o644)
        homes.relay.advance(40)
        assert homes.tick("Two") == State.CUSTODY
        path.chmod(0o600)
        homes.relay.advance(130)
        assert homes.tick("Two") == State.READY
        homes.relay.advance(30 * 3600)
        stumble.extend([True, True])
    else:
        lost.add(identity.read_snapshot().current.key_id)
        homes.tick("Two", restart=True)
        homes.relay.advance(86500)
        homes.tick("Two", restart=True)
        await _ask(owner)
        homes.relay.losses["put"] = "after"
        homes.tick("Two")
        homes.relay.advance(200)
        stumble.append(True)
    for _ in range(2):
        homes.tick("Two")
        assert (await owner())[0]["line"] is None
        homes.relay.advance(130)
    assert homes.tick("Two") == State.READY


@pytest.mark.parametrize("raw", ['{"phase":"done","pairing":"","revision":"","remote":"","cause":"","later":1}',
                                 '{"phase":"later"}', '[]', 'x'])
async def test_a_receipt_of_a_later_version_never_stops_mail(homes, owner, raw):
    homes.start()
    with homes.use("Two").engine.begin() as conn:
        assert conn.execute(models.state_meta.update().filter_by(key=mail_state.JOURNAL).values(value_json=raw)).rowcount == 1
    homes.relay.advance(40)
    assert homes.tick("Two", restart=True) == State.READY
    assert (await owner())[1] == 200
    assert (await owner(enabled=False))[0]["enabled"] is False


@pytest.mark.parametrize("extra", [{"later": 7}, {"schema": 2}, {"schema": True}, {"phase": []},
                                   {"phase": "later"}, {"cause": "later"}, {"started_at": "never"}])
async def test_rollback_only_acts_on_a_compatible_decision(homes, owner, extra):
    homes.start()
    _backup_and_change_directory(homes)
    before = homes.relay.keys["Two"]
    await _ask(owner)
    with homes.use("Two").engine.begin() as conn:
        job = mail_state.read(conn)
        mail_state.save(conn, mail_state.JOURNAL, {**asdict(job), **extra})
    state = homes.tick("Two", restart=True)
    if "later" in extra:
        assert state == State.READY and homes.relay.keys["Two"] != before
    else:
        assert state == State.OWNER and homes.relay.keys["Two"] == before
        assert (await owner())[0]["seen"]


async def test_busy_exchange_does_not_consume_an_allow_hint(homes, owner, monkeypatch):
    homes.start()
    homes.pipes.locked = True
    assert homes.tick("Two", restart=True) == State.KEYCHAIN
    service = homes.use("Two")
    worker = ExchangeWork(service.engine, SimpleNamespace(notify=lambda lane: None))
    worker.service = service
    homes.pipes.locked = False
    worker.recheck()
    with monkeypatch.context() as patch:
        patch.setattr("core.mail_exchange.MigrationFileLock", Mock(side_effect=MigrationLockTimeout("busy")))
        assert worker._tick() == 2
    assert (await owner())[0]["line"] == "allow"
    homes.relay.advance(2)
    worker._tick()
    assert service.state == State.READY and (await owner())[0]["line"] is None


async def test_submission_first_observes_loss_before_the_ordinary_tick(homes, owner):
    homes.start()
    service = homes.use("Two")
    identity.mail_key_path().unlink()
    service.send("ses_bob", Address("alice", "one"), "subject", "message")
    assert service.state == State.OWNER
    assert (await owner())[0]["line"] == "key_gone"


async def test_first_registration_never_discards_an_earlier_pairings_letters(homes, owner):
    _hold_after_rotation(homes)
    engine = homes.use("Two").engine
    with engine.connect() as conn:
        before = conn.execute(select(models.mail_held)).all()
    assert len(before) == 1 and before[0].local_instance_id == "Two" and before[0].sealed
    identity.mail_key_path().unlink()
    _pair(homes, "Third")
    homes.relay.losses["put"] = "before"
    assert homes.tick("Two") == State.RETRY
    homes.relay.advance(130)
    assert homes.tick("Two") == State.READY
    assert identity.read_snapshot().current.key_id == homes.relay.keys["Third"].key_id
    assert homes.tick("Two", restart=True) == State.READY
    view, _ = await owner()
    assert view["line"] is None and not view["seen"] and not view["working"]
    with engine.connect() as conn:
        assert conn.execute(select(models.mail_held)).all() == before


async def test_missing_helper_during_replacement_is_visible_while_working(homes, owner, monkeypatch):
    homes.start()
    identity.mail_key_path().unlink()
    assert homes.tick("Two") == State.OWNER
    await _ask(owner)
    with monkeypatch.context() as patch:
        patch.setattr(custody, "_call", Mock(side_effect=custody.MailCustodyError()))
        assert homes.tick("Two") == State.CUSTODY
        homes.relay.advance(601)
        assert homes.tick("Two", restart=True) == State.CUSTODY
        view, _ = await owner()
        assert view["line"] == "unreadable" and view["working"] and not view["seen"]
    homes.relay.advance(130)
    assert homes.tick("Two") == State.READY
    assert (await owner())[0]["line"] is None


async def test_retained_candidate_does_not_restart_the_old_keys_clock(homes, owner, monkeypatch):
    homes.start()
    lost = identity.read_snapshot().current.key_id

    def helper(path, op, request):
        if request.get("slot", {}).get("key_id") == lost:
            raise custody.SlotUnavailable()
        return homes.pipes(path, op, request)

    monkeypatch.setattr(custody, "_call", helper)
    assert homes.tick("Two", restart=True) == State.CUSTODY
    homes.relay.advance(86401)
    assert homes.tick("Two", restart=True) == State.OWNER
    seen = await _ask(owner)
    homes.relay.override["put"] = 403, {"error": "forbidden"}
    homes.tick("Two")
    del homes.relay.override["put"]
    assert identity.read_snapshot().candidate and (await owner())[0]["result"] == "unchanged"
    homes.relay.advance(901)
    assert homes.tick("Two", restart=True) == State.OWNER
    view, _ = await owner()
    assert view["line"] == "key_gone" and view["seen"] and view["seen"] != seen


async def test_successful_use_of_the_same_key_resets_the_clock(homes, owner, monkeypatch):
    homes.start()
    failing = True

    def helper(path, op, request):
        if failing and request.get("slot"):
            raise custody.SlotUnavailable()
        return homes.pipes(path, op, request)

    monkeypatch.setattr(custody, "_call", helper)
    assert homes.tick("Two", restart=True) == State.CUSTODY
    failing = False
    homes.relay.advance(130)
    assert homes.tick("Two") == State.READY
    homes.relay.advance(86401)
    failing = True
    for _ in range(3):
        assert homes.tick("Two", restart=True) == State.CUSTODY
        assert (await owner())[0]["line"] is None
        homes.relay.advance(130)


@pytest.mark.parametrize("reply,line", [((404, b"missing"), "not_offered"),
                                        ((409, {"error": "rebind_required"}), "pair_again")])
async def test_definite_refusal_after_foreign_disposal_ends_the_pause(homes, owner, reply, line):
    _hold_after_rotation(homes)
    _pair(homes, "Third")
    assert homes.tick("Two") == State.OWNER
    await _ask(owner)
    homes.relay.override["put"] = reply
    homes.tick("Two")
    view, _ = await owner()
    assert view["line"] == line and not view["working"] and view["result"] is None
    with homes.use("Two").engine.connect() as conn:
        assert not mail_state.approvals_paused(conn) and not conn.scalar(select(models.mail_held.c.sequence))


async def test_authorized_staged_install_can_finish_cleanup_after_predecessor(homes, owner, monkeypatch):
    _hold_after_rotation(homes)
    identity.mail_key_path().unlink()
    homes.relay.retire("Two")
    assert homes.tick("Two") == State.OWNER
    await _ask(owner)
    with monkeypatch.context() as patch:
        _interrupt(patch, identity, "_publish", 1)
        with pytest.raises(Stop):
            homes.tick("Two")
    candidate = identity.read_snapshot().candidate
    _previous_build(homes)
    assert candidate and identity.read_snapshot().current == candidate
    with homes.use("Two").engine.connect() as conn:
        assert conn.scalar(select(models.mail_held.c.sequence))
    assert homes.tick("Two", restart=True) == State.READY
    with homes.use("Two").engine.connect() as conn:
        assert not conn.scalar(select(models.mail_held.c.sequence)) and not mail_state.approvals_paused(conn)


@pytest.mark.parametrize("stuck", [0, 99, 100])
def test_older_key_holds_cannot_fill_the_release_page(homes, stuck):
    store = _hold_after_rotation(homes)
    engine, held = homes.use("Two").engine, models.mail_held
    with engine.begin() as conn:
        pending = dict(conn.execute(select(held)).mappings().one())
        del pending["sequence"]
        conn.execute(held.delete())
        if stuck:
            conn.execute(held.insert(), [dict(pending, letter_id=f"stuck-{i}", recipient_key_id="x" * 43,
                                               state="ready", sender_id=f"peer-{i // 50}") for i in range(stuck)])
        conn.execute(held.insert().values(**pending))
    peer = homes.relay.keys["One"]
    _owner(store).approve(peer.instance_id, peer.key_id, peer.label, peer)
    before = len(homes.received())
    assert homes.tick("Two") == State.READY
    assert len(homes.received()) == before + 1
    with engine.connect() as conn:
        assert conn.scalars(select(held.c.recipient_key_id)).all() == ["x" * 43] * stuck


def test_one_failed_attest_cannot_lose_the_first_put(homes, monkeypatch):
    server = homes.relay
    late = _delay_first_put(server)
    assert homes.tick("Two") == State.RETRY
    pair = identity.read_snapshot().candidate
    failures = [True]

    def helper(path, op, request):
        if op == "attest" and failures:
            failures.pop()
            raise custody.SlotUnavailable()
        return homes.pipes(path, op, request)

    monkeypatch.setattr(custody, "_call", helper)
    server.advance(130)
    homes.tick("Two")
    assert not failures and identity.read_snapshot().candidate == pair
    server.apply(*late[0])
    server.advance(130)
    assert homes.tick("Two") == State.READY
    assert identity.read_snapshot().current == pair
