"""Service-only decisions at trust changes, retry, retention and rollback boundaries."""

from dataclasses import replace
from datetime import timedelta

import pytest
from sqlalchemy import func, select

from core import mail, mail_notice, mail_peer
from core.mail import MailError
from core.mail_holds import MailOwner
from core.mail_peer import Decision, PeerMailStore, Wait
from core.mail_pins import PinChange
from storage import models
from tests.test_mail import NOW, _at
from tests.test_mail_peer import (
    BINDING, BOB, HEADER, HOME, OTHER, ROTATED, _frame, _opened, _owner, _receive, client as client, clients as clients,
)
from vibe.authorization import AuthorizationContext, instance_owner_context, invocation_authority

NEXT = replace(BOB, seal_key="x4", sign_key="a4", key_id="k4")


def test_block_fails_queued_work_survives_rotation_and_undo_releases_only_matching_key(client, monkeypatch):
    owner = _owner(client)
    waiting = client.queue("ses_alice", BOB, "bob", "", "")
    changed = client.queue("ses_alice", ROTATED, "bob", "", "")
    first = _receive(client, ROTATED)
    question, = owner.questions()
    owner.block(question.id)
    for queued in (waiting, changed):
        status = client.status(queued.letter_id, session_id="ses_alice")
        assert (status.state, status.reason) == ("failed", "blocked")
        assert client.status(queued.letter_id, session_id="ses_bob") is None
    with pytest.raises(MailError, match="blocked"):
        client.queue("ses_alice", NEXT, "bob", "", "")
    assert _receive(client, NEXT, to_bot="missing").reason == "no_such_bot"
    assert _receive(client, NEXT, hops=True).reason == "unreadable"
    opened = _opened(NEXT)
    second = _receive(client, NEXT, opened=opened)
    assert first.reason is second.reason is None and not client.store.list_for("alice")
    assert owner.questions() == [replace(question, blocked=True)]
    assert client.has_held(HOME.key_id) and not client.has_held("different")
    _at(monkeypatch, days=3)
    only, = owner.unblock(question.id, NEXT)
    assert only.sender == NEXT and only.sealed == b"opaque" and only.letter_id == opened.letter_id
    assert client.ready_holds(BOB.instance_id) == [only] and not client.pending()
    assert client.release(opened, _frame(HEADER), sealed=b"different", directory=NEXT) is None
    result = client.release(opened, _frame(HEADER), sealed=only.sealed, directory=NEXT)
    assert result.arrival.date == (NOW + timedelta(days=3)).isoformat()
    assert _receive(client, NEXT, opened=opened) == result
    assert client.release(opened, _frame(HEADER), sealed=only.sealed, directory=NEXT) is None
    assert not owner.questions() and client.has_held(HOME.key_id)
    _at(monkeypatch, days=14)
    assert client.expire_holds() == 1 and not client.has_held(HOME.key_id)
    assert _receive(client, NEXT).action == "stored"


def test_old_address_block_does_not_follow_the_former_owner(client):
    original = client.queue("ses_alice", BOB, "bob", "", "")
    renamed = replace(BOB, label="renamed")
    assert _receive(client, renamed).action == "stored"
    new = replace(OTHER, label=BOB.label)
    assert _receive(client, new).action == "held"
    owner = _owner(client)
    question, = owner.questions()
    assert question.change.previous_address_owner == renamed
    owner.block(question.id)
    assert client.prepare(original.letter_id, renamed)
    assert _receive(client, renamed).action == "stored"
    assert _receive(client, OTHER).action == "held"  # blocked instance, different label
    assert _receive(client, replace(new, instance_id="third")).action == "held"  # blocked label
    assert len(owner.questions()) == 1
    with pytest.raises(MailError, match="stale_change"):
        owner.unblock(question.id, renamed)
    assert len(owner.unblock(question.id, new)) == 2


def test_former_local_label_is_not_first_contact(client):
    client.remember_address()
    after = PeerMailStore(client.store, BINDING, "new")
    stranger = replace(BOB, label=HOME.label)
    assert _receive(after, stranger).action == "held"
    assert after.queue("ses_alice", stranger, "bob", "", "").state == "held"
    owner = _owner(after)
    question, = owner.questions()
    assert question.change.former_local
    assert len(owner.approve(question.id, stranger)) == 1
    assert after.pending() and _receive(after, stranger).action == "stored"


def test_decisions_require_an_explicit_owner_outside_sessions(client):
    _receive(client)
    _receive(client, ROTATED)
    question, = _owner(client).questions()
    for sid in ("ses_alice", "ordinary"):
        caller = MailOwner(client.store, BINDING, HOME.label, authority=instance_owner_context(), session_id=sid)
        with pytest.raises(MailError, match="owner_only"):
            caller.block(question.id)
    for authority in (None, AuthorizationContext(instance_role="member")):
        with pytest.raises(PermissionError):
            MailOwner(client.store, BINDING, HOME.label, authority=authority, session_id="").approve(question.id, ROTATED)
    with invocation_authority(instance_owner_context()), pytest.raises(MailError, match="owner_only"):
        _owner(client).questions()
    assert _owner(client).questions() == [question]


@pytest.mark.parametrize("count,size", [(100, 4144), (64, 65536)])
def test_hold_caps_are_private_per_peer_and_replay_never_double_counts(client, monkeypatch, count, size):
    owner = _owner(client)
    assert _receive(client).reason is None
    for index in range(count):
        _at(monkeypatch, hours=index // 20)
        result = client.receive(_opened(ROTATED), _frame(HEADER), relay_row_id=str(index), directory=ROTATED,
                                sealed=b"a" * size)
        assert result.action == "held" and result.reason is None
    opened = _opened(ROTATED)
    for _ in range(2):
        assert _receive(client, ROTATED, opened=opened) == Decision("dropped")
    assert owner.dropped(BOB.instance_id) == 1 and not owner.dropped(OTHER.instance_id)
    assert _receive(client, replace(OTHER, label=BOB.label)).action == "held"
    _at(monkeypatch, days=30)
    assert not client.expire_holds()  # Unanswered, so no clock yet.
    question = next(q for q in owner.questions() if q.change.current == ROTATED)
    assert len(owner.approve(question.id, ROTATED)) == count
    client.store.purge(1)
    assert _receive(client, ROTATED, opened=opened) == Decision("dropped")
    assert owner.dropped(BOB.instance_id) == 1


def test_prepare_observes_an_approved_rotation_and_joins_replies_before_send_result(client):
    waiting = client.queue("ses_alice", BOB, "bob", "", "")
    _receive(client, ROTATED)
    owner = _owner(client)
    question, = owner.questions()
    owner.approve(question.id, ROTATED)
    assert client.prepare(waiting.letter_id, ROTATED)
    assert not owner.questions()
    reply = _receive(client, ROTATED, in_reply_to=waiting.envelope.message_id)
    assert reply.arrival.in_reply_to == waiting.envelope.message_id
    with client.store.engine.connect() as conn:
        assert mail_notice._owed(conn, "alice")


def test_purge_keeps_pending_and_recent_acceptance_then_reaps_receipts(client, monkeypatch):
    waiting, accepted, noted = [client.queue("ses_alice", BOB, "bob", "", "") for _ in range(3)]
    changed = client.queue("ses_alice", ROTATED, "bob", "", "")
    _at(monkeypatch, days=30)
    client.finish(accepted.letter_id)
    client.finish(noted.letter_id)
    assert not client.store.purge(1)
    assert {r.outgoing.state for r in client.store.log(full=True)} == {"held", "waiting", "accepted"}
    _at(monkeypatch, days=50)
    assert not client.store.purge(1)
    client.finish(noted.letter_id, reason="expired")
    assert client.store.purge(1) == 1
    _at(monkeypatch, days=51)
    assert client.store.purge(1) == 1
    assert client.status(accepted.letter_id) is None and client.status(noted.letter_id) is None
    assert client.status(waiting.letter_id).state == "waiting"
    client.finish(changed.letter_id, reason="expired")
    assert client.status(changed.letter_id).reason == "expired"


def test_missing_predecessor_rows_do_not_wedge_outbox_or_hide_live_references(client):
    missing, lost, live = [client.queue("ses_alice", BOB, "bob", "", "") for _ in range(3)]
    client.prepare(missing.letter_id, BOB)
    client.prepare(lost.letter_id, BOB)
    client.prepare(live.letter_id, BOB)
    with client.store.engine.begin() as conn:
        conn.execute(models.mail_letters.delete().where(models.mail_letters.c.id.in_([missing.envelope.id, lost.envelope.id])))
        conn.execute(models.mail_peer_refs.update().values(wire_id=live.envelope.message_id))
    assert client.prepare(missing.letter_id, BOB) is None
    client.finish(lost.letter_id)
    assert all(client.status(q.letter_id).reason == "missing_letter" for q in (missing, lost))
    assert client.pending() == [(live.letter_id, BOB)]
    assert _receive(client, in_reply_to=live.envelope.message_id).arrival.in_reply_to == live.envelope.message_id
    assert client.prepare(live.letter_id, ROTATED) is None
    with client.store.engine.connect() as conn:
        encoded = conn.scalar(select(models.mail_outbox.c.change_json).filter_by(letter_id=live.letter_id))
    assert PinChange.decode(encoded) == _owner(client).questions()[0].change


def test_unusable_directory_answer_retries_without_pin_or_disposition(client):
    msg = client.queue("ses_alice", BOB, "bob", "", "")
    for bad in (replace(BOB, label="-bad"), replace(BOB, label="local"), replace(BOB, label=HOME.label), HOME):
        with pytest.raises(MailError, match="directory_unusable"):
            _receive(client, bad)
        with pytest.raises(MailError, match="directory_unusable"):
            client.prepare(msg.letter_id, bad)
        with pytest.raises(MailError, match="directory_unusable"):
            client.queue("ses_alice", bad, "bob", "", "")
    assert client.status(msg.letter_id).state == "waiting" and not _owner(client).questions()
    with client.store.engine.connect() as conn:
        assert not conn.execute(select(models.mail_decisions)).first()
    for subject, body in (("\n", ""), ("x" * 201, ""), ("", "x" * 32769)):
        with pytest.raises(MailError, match="too_large"):
            client.queue("ses_alice", BOB, "bob", subject, body)


def test_unopened_rows_and_slot_changes_have_disjoint_replay_keys(client):
    opened = _opened()
    for _ in range(2):
        assert client.reject_unreadable(recipient_key_id=HOME.key_id, relay_row_id=opened.letter_id) == Decision(
            "refused", "unreadable")
    one = _receive(client, opened=opened)
    two = _receive(client, opened=replace(opened, recipient_key_id="next"))
    assert one.row_id and two.row_id and one.row_id != two.row_id
    with client.store.engine.connect() as conn:
        assert conn.scalar(select(func.count()).select_from(models.mail_decisions)) == 3


def test_budget_is_per_verified_key_and_later_wait_wins(client, monkeypatch):
    monkeypatch.setattr(mail_peer, "PEER_HOURLY", 1)
    assert _receive(client).action == "stored"
    assert _receive(client) == Wait(NOW + timedelta(hours=1))
    _at(monkeypatch, minutes=20)
    assert _receive(client, ROTATED, to_bot="missing").reason == "no_such_bot"
    assert _receive(client, ROTATED) == Wait(NOW + timedelta(minutes=80))
    _at(monkeypatch, minutes=60)
    assert client.reserve_open("row") == Wait(NOW + timedelta(minutes=80))


def test_bad_future_clock_cannot_permanently_block_opens_or_arrivals(client, monkeypatch):
    monkeypatch.setattr(mail_peer, "PEER_HOURLY", 1)
    monkeypatch.setattr(mail_peer, "OPENS_PER_MINUTE", 1)
    for days in (365, 0):
        _at(monkeypatch, days=days)
        assert client.reserve_open("row") is None
        assert _receive(client).action == "stored"
        assert _receive(client) == Wait(NOW + timedelta(days=days, hours=1))
