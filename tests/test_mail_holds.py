"""Service-only decisions at trust changes, retry, retention and rollback boundaries."""

from dataclasses import replace
from datetime import timedelta
from random import Random

import pytest
from sqlalchemy import create_engine, func, select

from core import mail, mail_holds, mail_notice, mail_peer
from core.mail import MailError
from core.mail_holds import MailOwner
from core.mail_peer import Decision, PeerMailStore, Wait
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
    owner.block(question.instance_id)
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
    assert owner.questions() == [replace(question, blocked=True, held_count=2)]
    assert client.has_held(HOME.key_id) and not client.has_held("different")
    _at(monkeypatch, days=3)
    with pytest.raises(MailError, match="stale_change"):
        owner.unblock(question.instance_id, question.key_id, question.change.current.label, NEXT)
    current, = owner.questions()
    assert current.key_id == NEXT.key_id and not current.blocked
    only, = owner.approve(current.instance_id, current.key_id, current.change.current.label, NEXT)
    assert only.sender == NEXT and only.sealed == b"opaque" and only.letter_id == opened.letter_id
    assert client.ready_holds(BOB.instance_id) == [only] and not client.pending()
    assert client.release(opened, _frame(HEADER), sealed=b"different") is None
    result = client.release(opened, _frame(HEADER), sealed=only.sealed)
    assert result.arrival.date == (NOW + timedelta(days=3)).isoformat()
    assert _receive(client, NEXT, opened=opened) == result
    assert client.release(opened, _frame(HEADER), sealed=only.sealed) is None
    assert not owner.questions() and client.has_held(HOME.key_id)
    _at(monkeypatch, days=14)
    assert client.expire_holds() == 1 and not client.has_held(HOME.key_id)
    assert _receive(client, NEXT).action == "stored"


def test_instance_block_leaves_the_former_owner_and_a_third_claimant_independent(client):
    original = client.queue("ses_alice", BOB, "bob", "", "")
    renamed = replace(BOB, label="renamed")
    assert _receive(client, renamed).action == "stored"
    new = replace(OTHER, label=BOB.label)
    assert _receive(client, new).action == "held"
    owner = _owner(client)
    question, = owner.questions()
    assert question.change.previous_address_owner == renamed
    owner.block(question.instance_id)
    assert client.prepare(original.letter_id, renamed)
    assert _receive(client, renamed).action == "stored"
    assert _receive(client, BOB).action == "stored"  # Known former owner returns.
    assert client.queue("ses_alice", BOB, "bob", "", "").state == "waiting"
    assert _receive(client, OTHER).action == "held"  # blocked instance, different label
    third = replace(new, instance_id="third")
    assert _receive(client, third).action == "held"
    assert {q.instance_id: q.blocked for q in owner.questions()} == {OTHER.instance_id: True, "third": False}
    with pytest.raises(MailError, match="stale_change"):
        owner.unblock(question.instance_id, question.key_id, question.change.current.label, renamed)
    assert [h.sender for h in owner.unblock(question.instance_id, question.key_id, question.change.current.label, OTHER)] == [OTHER, OTHER]
    assert len(owner.approve(third.instance_id, third.key_id, third.label, third)) == 1


def test_former_local_label_is_not_first_contact(client):
    client.remember_address()
    after = PeerMailStore(client.store, BINDING, "new")
    stranger = replace(BOB, label=HOME.label)
    assert _receive(after, stranger).action == "held"
    assert after.queue("ses_alice", stranger, "bob", "", "").state == "held"
    owner = _owner(after)
    question, = owner.questions()
    assert question.change.former_local
    assert len(owner.approve(question.instance_id, question.key_id, question.change.current.label, stranger)) == 1
    assert after.pending() and _receive(after, stranger).action == "stored"


def test_stale_no_is_safe_and_unblock_without_a_directory_record_never_pins(client):
    _receive(client)
    first = replace(OTHER, label=BOB.label)
    second = replace(NEXT, instance_id="third")
    _receive(client, first)
    _receive(client, second)
    owner = _owner(client)
    owner.approve(first.instance_id, first.key_id, first.label, first)
    owner.block(second.instance_id)  # Previous owner is no longer the one in the question.
    assert owner.unblock(second.instance_id, second.key_id, second.label, None) == []
    assert not owner.questions() and not client.ready_holds(second.instance_id)
    assert _receive(client, second).action == "held"
    assert owner.questions()[0].change.previous_address_owner == first


@pytest.mark.parametrize("undo", [False, True])
def test_answer_never_approves_an_unseen_reassigned_label(client, undo):
    _receive(client, OTHER)
    _receive(client, BOB)
    _receive(client, ROTATED)
    owner = _owner(client)
    shown, = owner.questions()
    if undo:
        owner.block(shown.instance_id)
    moved = replace(ROTATED, label=OTHER.label)
    answer = owner.unblock if undo else owner.approve
    with pytest.raises(MailError, match="stale_change"):
        answer(shown.instance_id, shown.key_id, shown.change.current.label, moved)
    assert not client.ready_holds()
    current, = owner.questions()
    assert not current.blocked and current.change.previous_address_owner == OTHER
    hold, = owner.approve(current.instance_id, current.key_id, current.change.current.label, moved)
    assert hold.sender == moved


def test_ordinary_delivery_after_offline_undo_recovers_only_matching_unexpired_holds(client, monkeypatch):
    _receive(client, BOB)
    old = replace(OTHER, label=BOB.label)
    _receive(client, old)
    owner = _owner(client)
    owner.block(old.instance_id)
    _at(monkeypatch, days=1)
    matching = _opened(old)
    _receive(client, old, opened=matching)
    _receive(client, replace(NEXT, instance_id=old.instance_id))
    owner.unblock(old.instance_id, old.key_id, old.label, None)
    assert not client.ready_holds()
    _at(monkeypatch, days=14)
    assert _receive(client, OTHER).action == "stored"
    hold, = client.ready_holds()
    assert hold.letter_id == matching.letter_id and hold.sender == OTHER
    assert client.release(matching, _frame(HEADER), sealed=hold.sealed).action == "stored"


def test_no_starts_fourteen_days_for_old_holds_and_new_arrivals_get_their_own_clock(client, monkeypatch):
    owner = _owner(client)
    _receive(client)
    _receive(client, ROTATED)
    _at(monkeypatch, days=20)
    owner.block(BOB.instance_id)
    _at(monkeypatch, days=25)
    _receive(client, NEXT)
    _at(monkeypatch, days=33)
    assert not client.expire_holds() and owner.questions()[0].held_count == 2
    _at(monkeypatch, days=34)
    assert client.expire_holds() == 1 and owner.questions()[0].held_count == 1
    _at(monkeypatch, days=39)
    assert client.expire_holds() == 1 and not client.has_held(HOME.key_id)


def test_recover_approved_holds_after_newer_pin_or_bot_disappears(client):
    owner = _owner(client)
    _receive(client)
    first, second = _opened(ROTATED), _opened(ROTATED)
    _receive(client, ROTATED, opened=first)
    _receive(client, ROTATED, opened=second, to_bot="bob")
    owner.approve(BOB.instance_id, ROTATED.key_id, ROTATED.label, ROTATED)
    pending = client.queue("ses_alice", NEXT, "bob", "", "")
    owner.approve(BOB.instance_id, NEXT.key_id, NEXT.label, replace(NEXT, label="present"))
    assert client.status(pending.letter_id).state == "waiting"
    restarted = PeerMailStore(client.store, BINDING, HOME.label)
    ready = {h.letter_id: h for h in restarted.ready_holds()}
    assert list(ready) == [first.letter_id, second.letter_id]
    assert {h.sender for h in ready.values()} == {replace(ROTATED, label="present")}
    result = restarted.release(first, _frame(HEADER), sealed=ready[first.letter_id].sealed)
    assert result.arrival.from_addr == "bob@present.avibe.email"
    with client.store.engine.begin() as conn:
        conn.execute(models.agents.update().where(models.agents.c.id == "bob").values(enabled=False))
    outcome = restarted.release(second, _frame(HEADER | {"to_bot": "bob"}), sealed=ready[second.letter_id].sealed)
    assert outcome == Decision("discarded") and not restarted.has_held(HOME.key_id)
    assert _receive(restarted, ROTATED, opened=second) == outcome and not client.store.list_for("bob")


def test_accepted_send_in_flight_outlives_block_and_foreign_binding_work_is_retired(client):
    active, waiting = [client.queue("ses_alice", BOB, "bob", "", "") for _ in range(2)]
    client.prepare(active.letter_id, BOB)
    _receive(client, ROTATED)
    owner = _owner(client)
    owner.block(BOB.instance_id)
    client.finish(active.letter_id)
    client.finish(waiting.letter_id)
    assert client.status(active.letter_id).state == "accepted"
    assert client.status(waiting.letter_id).reason == "blocked"
    abandoned = client.queue("ses_alice", OTHER, "bob", "", "")
    fresh = PeerMailStore(client.store, replace(BINDING, local_instance_id="different"), "new")
    fresh.remember_address()
    assert not client.pending() and fresh.status(abandoned.letter_id).reason == "pairing_reset"


def test_rejected_reopen_only_ends_the_exact_approved_hold(client):
    _receive(client)
    first, second = _opened(ROTATED), _opened(ROTATED)
    for opened in (first, second):
        _receive(client, ROTATED, opened=opened)
    hold, other = _owner(client).approve(BOB.instance_id, ROTATED.key_id, ROTATED.label, ROTATED)
    for stale in (replace(hold, sealed=b"other"), replace(hold, binding=replace(BINDING, local_instance_id="else")),
                  replace(hold, sender=NEXT), replace(hold, letter_id=second.letter_id)):
        client.reject_hold(stale)
    assert client.ready_holds() == [hold, other]
    client.reject_hold(other)
    assert client.ready_holds() == [hold]
    assert _receive(client, ROTATED, opened=second) == Decision("discarded")
    assert client.release(first, _frame(HEADER), sealed=hold.sealed).action == "stored"
    client.reject_hold(hold)
    assert _receive(client, ROTATED, opened=first).action == "stored"


def test_owner_release_restarts_wait_but_never_erases_a_prior_relay_attempt(client, monkeypatch):
    queued = client.queue("ses_alice", BOB, "bob", "", "")
    key = queued.letter_id
    assert client.prepare(key, BOB)
    assert client.status(key) == queued.envelope.outgoing
    assert client.status(key).waiting_since == NOW.isoformat() and client.status(key).attempted_at is None
    _at(monkeypatch, minutes=1)
    client.attempting(key)
    assert client.prepare(key, ROTATED) is None
    _at(monkeypatch, days=2)
    _owner(client).approve(BOB.instance_id, ROTATED.key_id, ROTATED.label, ROTATED)
    assert client.prepare(key, ROTATED)
    client.attempting(key)
    status = client.status(key, session_id="ses_alice")
    assert status.state == "waiting" and status.queued_at == NOW.isoformat()
    assert status.waiting_since == (NOW + timedelta(days=2)).isoformat()
    assert status.attempted_at == (NOW + timedelta(minutes=1)).isoformat()
    assert client.store.log(full=True)[0].outgoing == status


def test_newest_acceptance_excludes_failed_letters_and_other_bindings(client, monkeypatch):
    other = PeerMailStore(client.store, replace(BINDING, backend_origin="another"), HOME.label)
    first, last = [client.queue("ses_alice", BOB, "bob", "", "") for _ in range(2)]
    assert client.last_accepted() is None
    client.finish(first.letter_id)
    _at(monkeypatch, minutes=1)
    client.finish(last.letter_id)
    _at(monkeypatch, minutes=2)
    other.finish(other.queue("ses_alice", BOB, "bob", "", "").letter_id)
    assert client.last_accepted() == NOW + timedelta(minutes=1)
    client.finish(last.letter_id, reason="expired")
    assert client.last_accepted() == NOW
    client.finish(first.letter_id, reason="expired")
    assert client.last_accepted() is None


def test_only_refusals_expire_and_never_admit_a_replay_twice(client, monkeypatch):
    rejected, unknown = _opened(), _opened()
    assert _receive(client, opened=rejected, content=b"?").action == "refused"
    assert client.receive(unknown, b"?", relay_row_id="unknown", sealed=b"?", directory=None).reason == "unverified_sender"
    client.reject_unreadable(recipient_key_id=HOME.key_id, relay_row_id="unauthenticated")
    stored, discarded, held, dropped = _opened(), _opened(ROTATED), _opened(NEXT), _opened(NEXT)
    saved = _receive(client, opened=stored)
    assert saved.action == "stored"
    assert _receive(client, ROTATED, opened=discarded).action == "held"
    hold, = _owner(client).approve(ROTATED.instance_id, ROTATED.key_id, ROTATED.label, ROTATED)
    client.reject_hold(hold)
    assert _receive(client, NEXT, opened=held).action == "held"
    monkeypatch.setattr(mail_holds, "MAX_HELD", 1)
    assert _receive(client, NEXT, opened=dropped).action == "dropped"

    def refusals():
        table = models.mail_decisions
        with client.store.engine.connect() as conn:
            return set(conn.scalars(select(table.c.letter_id).filter_by(action="refused")))

    _at(monkeypatch, days=20)
    client.expire_holds()
    assert refusals() == {"unauthenticated", rejected.letter_id, unknown.letter_id}
    assert not _receive(client, opened=rejected).arrival
    for day in (22, 365):
        _at(monkeypatch, days=day)
        client.expire_holds()
        assert not refusals()
        assert _receive(client, opened=stored) == Decision("stored", row_id=saved.row_id)
        assert _receive(client, ROTATED, opened=discarded) == Decision("discarded")
        assert _receive(client, NEXT, opened=held) == Decision("held")
        assert _receive(client, NEXT, opened=dropped) == Decision("dropped")
        # A refusal had no arrival. After the refusal expires a now-valid
        # retry can be admitted once, and that admission outlives all trims.
        admitted = _receive(client, ROTATED, opened=replace(rejected, sender_seal_key=ROTATED.seal_key,
            sender_sign_key=ROTATED.sign_key, sender_key_id=ROTATED.key_id))
        assert admitted.action == "stored" and bool(admitted.arrival) == (day == 22)
    assert len(client.store.log(full=True)) == 2


def _other_work(client, excluded):
    with client.store.engine.connect() as conn:
        return [set(conn.execute(query)) for query in (
            select(models.mail_addresses), select(models.mail_pins),
            select(models.mail_changes).where(models.mail_changes.c.instance_id != excluded),
            select(models.mail_held).where(models.mail_held.c.sender_id != excluded),
            select(models.mail_outbox).where(models.mail_outbox.c.target_id != excluded),
        )]


def _stale(client, question, peer):
    # A different correspondent can claim the label between letters. The
    # directory key alone no longer determines whether approval may proceed.
    if question.key_id != peer.key_id:
        return True
    with client.store.engine.connect() as conn:
        owner = conn.scalar(select(models.mail_addresses.c.instance_id).filter_by(
            backend_origin=BINDING.backend_origin, local_instance_id=BINDING.local_instance_id, label=peer.label))
    claimed = owner not in (None, peer.instance_id)
    if peer.label != question.change.current.label:
        return claimed  # a free rename is harmless
    return claimed != question.change.moved


def _check_transitions(client, directory, opened, scratch):
    # Branch both ways from the same committed state, without changing the
    # generated history. Every branch uses the real store and transactions.
    def branch():
        with client.store.engine.connect() as src, scratch.connect() as dst:
            src.connection.driver_connection.backup(dst.connection.driver_connection)
        return PeerMailStore(mail.MailStore(scratch), BINDING, HOME.label)

    questions = _owner(client).questions()
    pending = {q.instance_id: q for q in questions if not q.blocked}
    assert len({q.instance_id for q in questions}) == len(questions)
    with client.store.engine.connect() as conn:
        for row in conn.execute(select(models.mail_outbox).filter_by(state="held")):
            assert row.target_id in pending
        for row in conn.execute(select(models.mail_held)):
            if row.state == "pending":
                assert row.sender_id in pending and not row.expires_at
            elif row.state == "aging":  # Includes superseded keys and undone blocks.
                assert row.expires_at
            else:
                assert row.state == "ready" and not row.expires_at
    for instance_id, q in pending.items():
        no = branch()
        before = _other_work(no, instance_id)
        _owner(no).block(instance_id)
        assert _other_work(no, instance_id) == before
        assert any(x.blocked and x.instance_id == instance_id for x in _owner(no).questions())
        with scratch.connect() as conn:
            assert not conn.execute(select(models.mail_outbox).filter_by(target_id=instance_id, state="held")).first()
            for row in conn.execute(select(models.mail_held).filter_by(sender_id=instance_id)):
                assert row.state == "aging" and row.expires_at
        yes = branch()
        peer = directory[instance_id]
        owner = _owner(yes)
        if _stale(yes, q, peer):
            with pytest.raises(MailError, match="stale_change"):
                owner.approve(instance_id, q.key_id, q.change.current.label, peer)
            refreshed = next(x for x in owner.questions() if x.instance_id == instance_id)
            assert refreshed.change != q.change and not _stale(yes, refreshed, peer)
            q = refreshed
        owner.approve(instance_id, q.key_id, q.change.current.label, peer)
        assert not any(x.instance_id == instance_id for x in owner.questions())
        with scratch.connect() as conn:
            assert not conn.execute(select(models.mail_outbox).filter_by(target_id=instance_id, state="held")).first()
            for row in conn.execute(select(models.mail_held).filter_by(sender_id=instance_id)):
                assert row.state == "ready" or (row.expires_at and opened[row.letter_id].sender_key_id != peer.key_id)


@pytest.mark.parametrize("seed", [6093, 138])
def test_generated_correspondence_remains_answerable_after_each_restart(client, monkeypatch, seed):
    rng = Random(seed)
    directory = {p.instance_id: p for p in (BOB, OTHER)}
    for peer in directory.values():
        _receive(client, peer)
    opened = {}
    scratch = create_engine("sqlite://")
    actions = ["rename", "take", "return", "rotate", "in", "out", "yes", "no", "undo"]
    try:
        # First contact at a taken label, then a free rename before the owner
        # answers. Rotate silently so the next yes has to refresh the question.
        third = replace(NEXT, instance_id="third", label=BOB.label)
        for peer in (third, replace(third, label="third")):
            directory[peer.instance_id] = peer
            facts = _opened(peer)
            opened[facts.letter_id] = facts
            assert _receive(client, peer, opened=facts).action == "held"
            _check_transitions(client, directory, opened, scratch)
        directory["third"] = replace(directory["third"], seal_key="seal", sign_key="sign", key_id="changed")
        _check_transitions(client, directory, opened, scratch)
        for step in range(5 * len(actions)):
            if step % len(actions) == 0:
                rng.shuffle(actions)
            _at(monkeypatch, hours=step)
            action = actions[step % len(actions)]
            owner = _owner(client)
            choices = [q for q in owner.questions() if q.blocked == (action == "undo")]
            if action in ("yes", "no", "undo") and choices:
                q = rng.choice(choices)
                peer = directory[q.instance_id]
                if action == "no":
                    owner.block(q.instance_id)
                else:
                    answer = owner.approve if action == "yes" else owner.unblock
                    record = peer if action == "yes" or rng.randrange(2) else None
                    if record and _stale(client, q, record):
                        with pytest.raises(MailError, match="stale_change"):
                            answer(q.instance_id, q.key_id, q.change.current.label, record)
                    else:
                        answer(q.instance_id, q.key_id, q.change.current.label, record)
            else:
                peer = rng.choice(list(directory.values()))
                if action == "rotate":
                    peer = replace(peer, seal_key=f"seal{step}", sign_key=f"sign{step}", key_id=f"key{step}")
                elif action == "rename":
                    peer = replace(peer, label=f"new{step}")
                elif action in ("take", "return"):
                    target = rng.choice([OTHER.instance_id, "third"]) if action == "take" else BOB.instance_id
                    peer = replace(directory[target], label=BOB.label)
                directory[peer.instance_id] = peer
                if action == "rotate" and rng.randrange(2):
                    pass  # Only the directory changed; the card still shows the old key.
                elif action == "out":
                    if any(q.blocked and q.instance_id == peer.instance_id for q in owner.questions()):
                        with pytest.raises(MailError, match="blocked"):
                            client.queue("ses_alice", peer, "bob", "", "")
                    else:
                        client.queue("ses_alice", peer, "bob", "", "")
                else:
                    facts = _opened(peer)
                    opened[facts.letter_id] = facts
                    assert _receive(client, peer, opened=facts).reason is None
            client.store.engine.dispose()
            client = PeerMailStore(mail.MailStore(client.store.engine), BINDING, HOME.label)
            _check_transitions(client, directory, opened, scratch)
            for hold in client.ready_holds():
                assert client.release(opened[hold.letter_id], _frame(HEADER), sealed=hold.sealed).action == "stored"
            assert not client.ready_holds()
    finally:
        scratch.dispose()


def test_decisions_require_an_explicit_owner_outside_sessions(client):
    _receive(client)
    _receive(client, ROTATED)
    question, = _owner(client).questions()
    for sid in ("ses_alice", "ordinary"):
        caller = MailOwner(client.store, BINDING, HOME.label, authority=instance_owner_context(), session_id=sid)
        with pytest.raises(MailError, match="owner_only"):
            caller.block(question.instance_id)
    for authority in (None, AuthorizationContext(instance_role="member")):
        with pytest.raises(PermissionError):
            caller = MailOwner(client.store, BINDING, HOME.label, authority=authority, session_id="")
            caller.approve(question.instance_id, question.key_id, question.change.current.label, ROTATED)
    with pytest.raises(MailError, match="owner_only"):
        foreign = AuthorizationContext(instance_role="owner", instance_access_source="owner", subject="owner",
                                       is_remote=True, instance_id="foreign")
        MailOwner(client.store, BINDING, HOME.label, authority=foreign, session_id="").block(question.instance_id)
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
    assert question.held_count == count + 1
    assert len(owner.approve(question.instance_id, question.key_id, question.change.current.label, ROTATED)) == count
    client.store.purge(1)
    assert _receive(client, ROTATED, opened=opened) == Decision("dropped")
    assert owner.dropped(BOB.instance_id) == 1


def test_prepare_observes_an_approved_rotation_and_joins_replies_before_send_result(client):
    waiting = client.queue("ses_alice", BOB, "bob", "", "")
    _receive(client, ROTATED)
    owner = _owner(client)
    question, = owner.questions()
    owner.approve(question.instance_id, question.key_id, question.change.current.label, ROTATED)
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
    assert client.status(live.letter_id).state == "held"
    assert _owner(client).questions()[0].instance_id == BOB.instance_id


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
