"""Custody and counts when a saved key or the database is restored independently."""
import sqlite3
from contextlib import closing
from datetime import timedelta

import pytest
from sqlalchemy import select

from core import mail_state
from core.mail_exchange import State
from core.mail_relay import Relay
from storage.models import mail_held as held
from tests.test_mail_checks import _answer, _cards
from tests.test_mail_exchange import _hold_after_rotation, homes as homes
from tests.test_mail_peer import _opened, _owner, _receive
from tests.test_mail_registration import _ask, _backup_and_change_directory, owner as owner
from vibe import mail_identity as identity


def _rows(homes):
    with homes.use("Two").engine.connect() as conn:
        return conn.execute(select(held).order_by(held.c.sequence)).all()


@pytest.mark.parametrize("approved", [True, False])
def test_named_first_pair_is_not_permission_to_clear_old_holds(homes, approved):
    store = _hold_after_rotation(homes)
    if approved:
        peer = homes.relay.keys["One"]
        _owner(store).approve(peer.instance_id, peer.key_id, peer.label, peer)
    identity.mail_key_path().unlink()
    homes.relay.retire("Two")
    pair = identity.create_candidate()
    relay = Relay(("https://backend.test", "Two", homes.relay.devices["Two"]), lambda: None)
    relay.put(homes.relay.state["Two"], pair.candidate, identity.attest_snapshot(pair))
    with homes.use("Two").engine.connect() as conn:
        job = mail_state.read(conn)
    assert not (job and (job.working or job.seen))
    before = _rows(homes)
    assert before and homes.tick("Two", restart=True) == State.READY
    assert identity.read_snapshot().current == pair.candidate and _rows(homes) == before
    assert homes.tick("Two", restart=True) == State.READY and _rows(homes) == before


@pytest.mark.parametrize("clicked", [False, True])
async def test_older_database_after_lost_registration_reply_keeps_its_letters(homes, owner, clicked):
    store = _hold_after_rotation(homes)
    engine = homes.use("Two").engine
    old = identity.read_snapshot().current
    before = _rows(homes)
    assert len(before) == 1 and before[0].state == "pending"
    with closing(sqlite3.connect(":memory:")) as backup:
        with engine.connect() as conn:
            conn.connection.driver_connection.backup(backup)
        if clicked:
            _backup_and_change_directory(homes)
            await _ask(owner)
        else:
            # Read the letter first. Retirement now needs no replacement decision.
            _answer(store, _cards(store)[0], homes.relay.keys["One"])
            assert homes.tick("Two") == State.READY and not _rows(homes)
            homes.relay.retire("Two")
        dispatch = homes.relay.dispatch
        lost = False

        def lose(name, action, body):
            nonlocal lost
            answer = dispatch(name, action, body)
            if action == "put" and body["seal_key"] != old.seal_key and answer[0] == 200 and not lost:
                lost = True
                raise OSError
            return answer

        homes.relay.dispatch = lose
        homes.relay.advance(130)
        assert homes.tick("Two", restart=True) == State.RETRY and lost
        pair = identity.read_snapshot()
        assert pair.current == old and pair.candidate.key_id == homes.relay.keys["Two"].key_id
        with engine.connect() as conn:
            backup.backup(conn.connection.driver_connection)
    assert _rows(homes) == before
    homes.relay.advance(130)
    assert homes.tick("Two", restart=True) == State.READY
    assert identity.read_snapshot().current == pair.candidate
    assert _rows(homes) == before


@pytest.mark.parametrize("file", ["current", "candidate", "missing", "damaged", "unsafe", "empty", "foreign"])
def test_matching_or_unknown_recipient_keeps_the_approval(homes, file):
    store = _hold_after_rotation(homes)
    path = identity.mail_key_path()
    original = path.read_bytes()
    saved = identity.read_snapshot()
    if file == "candidate":
        path.write_bytes(identity._encode(saved.scope, None, saved.current))
    elif file == "missing":
        path.unlink()
    elif file == "damaged":
        path.write_bytes(b"broken")
    elif file == "unsafe":
        path.chmod(0o644)
    elif file == "empty":
        path.write_bytes(identity._encode(saved.scope, None, None))
    elif file == "foreign":
        path.write_bytes((homes.root / "One/state/mail-key.json").read_bytes())
    before = homes.pipes.calls.copy()
    card, = _cards(store)
    assert card.letters == 1
    result = _answer(store, card, homes.relay.keys["One"])
    assert result.card.letters == 1 and homes.pipes.calls == before
    row, = _rows(homes)
    assert row.state == "ready" and row.expires_at is None
    path.write_bytes(original)
    path.chmod(0o600)
    assert homes.tick("Two", restart=True) == State.READY
    assert len(homes.received()) == 2 and not _rows(homes)


def test_stale_recipient_ages_once_and_only_a_matching_delivery_releases_it(homes):
    store = _hold_after_rotation(homes)
    peer = homes.relay.keys["One"]
    old = identity.read_snapshot().current
    path = identity.mail_key_path()
    original = path.read_bytes()
    card, = _cards(store)
    assert card.letters == 1
    path.write_bytes(_backup_and_change_directory(homes))
    current = identity.read_snapshot().current
    assert current != old and _cards(store)[0].letters == 0
    # A window can still submit the answer it saw before the restore.
    result = _answer(store, card, peer)
    assert result.card.letters == 0
    row, = _rows(homes)
    assert row.state == "aging" and row.expires_at == (homes.relay.now + timedelta(days=14)).isoformat()
    homes.relay.advance(600)
    assert _receive(store, peer, opened=_opened(peer, recipient=current), message_id="other").action == "stored"
    assert _rows(homes) == [row]
    path.write_bytes(original)
    assert _rows(homes) == [row]
    assert _receive(store, peer, opened=_opened(peer, recipient=old), message_id="again").action == "stored"
    restored, = _rows(homes)
    assert restored.state == "ready" and not restored.expires_at


def test_no_slot_read_for_empty_or_settled_checks(homes, monkeypatch):
    store = _hold_after_rotation(homes)
    _answer(store, _cards(store)[0], homes.relay.keys["One"])
    monkeypatch.setattr(identity, "_read_file", lambda **kw: pytest.fail("no open question"))
    assert _cards(store)[0].state == "kept"
    assert not _cards(homes.store("One"))
