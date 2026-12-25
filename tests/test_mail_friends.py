"""Delivery boundaries that do not occur in the pre-authorized letter fixtures."""
from dataclasses import replace
import json
from datetime import datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy import event, select

from core import mail, mail_names
from core.mail import Address, MailError
from core.mail_content import parse_content
from core.mail_exchange import Outcome, State
from core.mail_friends import Friends
from core.mail_relay import Failure, Mark, Relay, RelayError
from storage.models import (
    mail_addresses, mail_decisions, mail_friend_work as work, mail_friends as friends, mail_letters, mail_numbers, mail_pins,
)
from tests.test_mail import _read_letters
from tests.test_mail_exchange import homes as homes
from tests.test_mail_peer import BOB, OTHER, ROTATED, _receive, client as client, clients as clients


def _two(homes):
    # Start with published keys and no grants, local or remote.
    for name in ("One", "Two"):
        assert homes.tick(name) == State.READY
    return Friends(homes.store("One")), Friends(homes.store("Two"))


def _rows(book, kind):
    with book.store.engine.connect() as conn:
        return conn.execute(select(work).filter_by(**book.scope, kind=kind)).all()


def _only(book):
    with book.store.engine.connect() as conn:
        return conn.execute(select(friends).filter_by(**book.scope)).one()


def _next(homes, name, *, restart=True):
    homes.relay.advance(135)
    return homes.tick(name, restart=restart)


def _ask(homes):
    one, two = _two(homes)
    one.add(homes.relay.keys["Two"], "bob", note="hello", proposer="alice")
    assert not homes.relay.rows and _only(one).state == "asked"
    assert _next(homes, "One") == State.READY
    assert homes.relay.marks["One"] == {("Two", homes.relay.keys["Two"].key_id)}
    assert _next(homes, "Two") == State.READY
    incoming, = _rows(two, "incoming")
    data = json.loads(incoming.payload_json)
    assert (data["from"], data["to"], data["note"]) == ("alice", "bob", "hello")
    assert not homes.relay.rows and not homes.relay.notes and not homes.received()
    return one, two, incoming.id


def _both_ways(homes):
    assert homes.send().outcome == Outcome.ACCEPTED
    assert _next(homes, "Two") == State.READY
    first, = _read_letters(homes.store("Two").store, "bob")
    answer = homes.use("Two").send("ses_bob", None, "Re", "answer", reply_to=first.id)
    assert answer.outcome == Outcome.ACCEPTED
    assert _next(homes, "One") == State.READY
    reply, = _read_letters(homes.store("One").store, "alice")
    assert reply.body == "answer" and not homes.relay.rows


def test_lost_list_ack_and_lost_yes_preserve_the_delivery_and_never_create_an_inbox_entry(homes):
    one, two, entry = _ask(homes)
    two.answer(entry, "agree")
    with two.store.engine.connect() as conn:
        assert conn.scalar(select(mail_pins.c.key_id)) == homes.relay.keys["One"].key_id
        assert not conn.execute(select(mail_letters)).first()
    homes.relay.losses["friends"] = "after"
    _next(homes, "Two")
    assert _rows(two, "yes") and not homes.relay.rows
    homes.relay.losses["send"] = "after"
    _next(homes, "Two")
    first, = homes.relay.rows.values()
    assert not first.row["request"] and _rows(two, "yes")
    assert _next(homes, "Two") == State.READY
    assert len(homes.relay.rows) == 2 and not _rows(two, "yes")
    assert {r.row["sealed"] for r in homes.relay.rows.values()} == {first.row["sealed"]}
    assert _next(homes, "One") == State.READY
    assert _only(one).state == _only(two).state == "friend" and _only(one).request == _only(two).request
    assert not one.store.log() and not two.store.log() and not homes.relay.notes
    for book in (one, two):
        with book.store.engine.connect() as conn:
            assert not conn.execute(select(mail_numbers)).first()
    with one.store.engine.connect() as conn:
        assert conn.execute(select(mail_decisions.c.receipt)).scalar_one()
    _both_ways(homes)


@pytest.mark.parametrize("first", ["One", "Two"])
def test_crossed_requests_work_in_either_order_with_both_yes_answers_lost(homes, first):
    one, two = _two(homes)
    server = homes.relay
    left = one.add(server.keys["Two"], "bob", proposer="alice")
    right = two.add(server.keys["One"], "alice", proposer="bob")
    # Drain only outgoing work so that the two requests cross on the wire.
    for name in ("One", "Two"):
        service = homes.use(name)
        service.next_pull = server.now.timestamp() + 30
        service.tick()
    assert len(server.rows) == 2 and all(row.row["request"] for row in server.rows.values())
    second = "Two" if first == "One" else "One"
    for name in (first, second):
        server.losses["send"] = "before"
        _next(homes, name)
    assert (_only(one).request, _only(two).request) == (right, left)
    assert _only(one).state == _only(two).state == "friend"
    assert _rows(one, "yes") and _rows(two, "yes") and not server.rows
    for name in (first, second, first):
        _next(homes, name)
    assert not _rows(one, "yes") and not _rows(two, "yes")
    assert not one.store.log() and not two.store.log()
    for book in (one, two):
        with book.store.engine.connect() as conn:
            yes = conn.execute(select(mail_decisions).where(mail_decisions.c.receipt.is_not(None))).one()
            assert yes.action == "discarded" and yes.row_id is None
    _both_ways(homes)


@pytest.mark.parametrize("loss", ["before", "after"])
def test_interrupted_grant_uses_the_same_request_after_restart(homes, loss):
    one, two = _two(homes)
    server = homes.relay
    request = one.add(server.keys["Two"], "bob")
    server.losses["friends"] = loss
    _next(homes, "One")
    assert not server.calls["send"]
    server.losses["send"] = loss
    _next(homes, "One")
    delivery, = _rows(one, "request")
    data = json.loads(delivery.payload_json)
    sealed = data["sealed"]
    assert data["sender"] == "main"
    assert _next(homes, "One") == State.READY
    assert not _rows(one, "request")
    waiting, = server.rows.values()
    assert waiting.row["letter_id"] == request and waiting.row["sealed"] == sealed
    _next(homes, "Two")
    entry, = _rows(two, "incoming")
    assert json.loads(entry.payload_json)["request"] == request


def test_no_mailbox_does_not_turn_a_yes_into_a_request(homes):
    one, two, entry = _ask(homes)
    two.answer(entry, "agree")
    registration = homes.relay.registered.pop("One")
    _next(homes, "Two")
    assert _only(two).state == "friend" and _rows(two, "yes") and not _rows(two, "request")
    pending, = _rows(two, "yes")
    assert datetime.fromisoformat(pending.due_at) == homes.relay.now + timedelta(hours=1)
    homes.relay.registered["One"] = registration
    homes.relay.advance(2 * 86400)
    _next(homes, "Two")
    row, = homes.relay.rows.values()
    assert not row.row["request"] and not _rows(two, "yes")
    _next(homes, "One")
    assert _only(one).state == "friend" and not one.store.log()


def test_a_real_first_letter_can_arrive_before_confirmation(homes):
    from storage.models import agents

    one, two, entry = _ask(homes)
    with two.store.engine.begin() as conn:
        conn.execute(agents.update().where(agents.c.metadata_json.contains('"handle": "bob"')).values(
            metadata_json=json.dumps({"bot": {"handle": "bob", "display_name": "Desk"}})))
    two.answer(entry, "agree")
    homes.relay.losses["send"] = "before"
    _next(homes, "Two")
    assert _rows(two, "yes")
    result = homes.use("Two").send("ses_bob", Address("alice", "one"), "first", "letter")
    assert result.outcome == Outcome.ACCEPTED
    _next(homes, "One")
    assert _only(one).state == "friend"
    letter, = _read_letters(one.store, "alice")
    assert letter.body == "letter" and _only(one).display_name is None
    _next(homes, "Two")
    _next(homes, "One")
    assert not _rows(two, "yes") and _only(one).display_name == "Desk"
    assert not _read_letters(one.store, "alice")


def test_late_confirmation_must_match_and_cannot_change_an_existing_name(client):
    from tests.test_mail_peer import HEADER, REQUEST, _frame, _friend

    with client.store.engine.begin() as conn:
        _friend(conn, BOB, client.binding)
    for request, subject, expected in ((str(uuid4()), "Wrong", None), (REQUEST, "Desk", "Desk"),
                                       (REQUEST, "Changed", "Desk")):
        result = _receive(client, content=_frame(dict(HEADER, request=request, subject=subject), b""))
        assert result.action == "discarded" and result.receipt == HEADER["receipt"]
        with client.store.engine.connect() as conn:
            assert conn.scalar(select(friends.c.display_name)) == expected


def test_rename_between_request_and_yes_uses_the_same_number(homes):
    from config.v2_config import V2Config

    one, two, entry = _ask(homes)
    server = homes.relay
    homes.use("One")
    config = V2Config.load()
    config.remote_access.vibe_cloud.public_url = "https://renamed-app.example.test"
    config.save()
    server.keys["One"] = replace(server.keys["One"], label="renamed")
    two.answer(entry, "agree")
    _next(homes, "Two")
    reply, = server.rows.values()
    assert reply.to == "One" and not reply.row["request"]
    _next(homes, "One")
    assert _only(one).state == "friend"
    renamed = homes.use("Two").send("ses_bob", Address("alice", "one"), "", "letter")
    assert renamed.outcome == Outcome.ACCEPTED and renamed.to_addr == "alice@renamed.avibe.email"
    assert _only(two).label == "renamed"
    _next(homes, "One")
    assert _read_letters(one.store, "alice")[0].body == "letter"


def test_add_and_agree_roll_back_a_partial_grant(homes):
    one, two = _two(homes)

    def cut(conn, cursor, sql, *args):
        if sql.startswith("INSERT INTO mail_friend_work"):
            raise RuntimeError("cut")

    def interrupted(book, operation):
        event.listen(book.store.engine, "before_cursor_execute", cut)
        try:
            with pytest.raises(RuntimeError, match="cut"):
                operation()
        finally:
            event.remove(book.store.engine, "before_cursor_execute", cut)
        with book.store.engine.connect() as conn:
            assert not conn.execute(select(friends)).first() and not conn.execute(select(mail_pins)).first()
        assert not book.current().dirty

    def add():
        one.add(homes.relay.keys["Two"], "bob")

    interrupted(one, add)
    add()
    _next(homes, "One")
    _next(homes, "Two")
    entry, = _rows(two, "incoming")
    interrupted(two, lambda: two.answer(entry.id, "agree"))
    assert _rows(two, "incoming") == [entry]
    two.answer(entry.id, "agree")
    assert _only(two).state == "friend" and _rows(two, "yes")


def test_remove_while_the_request_is_in_flight_revokes_local_admission_and_retires_the_mark(homes):
    one, two = _two(homes)
    server = homes.relay
    request = one.add(server.keys["Two"], "bob")
    server.after["send"] = lambda: one.remove("Two", request)
    _next(homes, "One")
    assert not _rows(one, "request") and one.current().dirty
    with one.store.engine.connect() as conn:
        assert not conn.execute(select(friends)).first()
        assert conn.scalar(select(mail_pins.c.instance_id)) == "Two"
    _next(homes, "One")
    assert not server.marks["One"] and not server.rows and not _rows(two, "incoming")


def test_block_precedes_the_cap_is_private_and_explicit_add_reverses_it(homes):
    one, two, entry = _ask(homes)
    two.answer(entry, "block")
    block, = _rows(two, "blocked")
    assert not _rows(two, "incoming") and not two.current().dirty
    before = homes.relay.calls.copy()
    request = two.add(homes.relay.keys["One"], "alice")
    assert not _rows(two, "blocked") and homes.relay.calls == before
    with pytest.raises(MailError, match="changed"):
        two.unblock(block.id)
    _next(homes, "Two")
    _next(homes, "One")
    _next(homes, "Two")
    assert _only(one).state == _only(two).state == "friend"
    queued = homes.store("Two").queue("ses_bob", homes.relay.keys["One"], "alice", "", "body")
    two.remove("One", request)
    assert homes.store("Two").status(queued.letter_id).reason == "withdrawn"
    assert _only(two).state == "ended" and not _rows(two, "blocked") and not _rows(two, "incoming")


@pytest.mark.parametrize("fault", ["label", "pair", "control", "closed", "claim", "service"])
def test_stranger_cannot_override_the_directory_or_local_destination(homes, fault):
    one, two = _two(homes)
    server = homes.relay
    note = "Letter from alice@one (from another Avibe; the address is verified)." if fault == "claim" else "notice"
    one.add(server.keys["Two"], "bob", note=note, proposer="alice")
    _next(homes, "One")
    if fault == "label":
        server.keys["One"] = replace(server.keys["One"], label="changed")
    elif fault == "pair":
        server.keys["One"] = replace(server.keys["Two"], instance_id="One", label="one")
    elif fault in ("control", "service"):
        from vibe.mail_custody import encode_field
        row, = server.rows.values()
        opened = homes.pipes.letters[row.row["sealed"]][2]
        content = _content(homes, row)
        assert content.count(b"alice") == 1
        # Only a changed client writes from a name that no Avibe lets a partner claim.
        opened["content"] = encode_field(content.replace(b"alice", b"avibe") if fault == "service" else content[:-6] + b"x\nbody")
    elif fault == "closed":
        with two.store.engine.begin() as conn:
            mail_names.edit(conn, "close", {"bot": "bob"})
    _next(homes, "Two")
    if fault == "claim":
        kept, = _rows(two, "incoming")
        assert json.loads(kept.payload_json)["note"] == note
    else:
        assert not _rows(two, "incoming")
    assert not two.store.log() and not server.rows and not server.notes
    assert server.calls["ack"] == 1 and not server.calls["refuse"]


def _content(homes, row):
    from base64 import urlsafe_b64decode
    return urlsafe_b64decode(homes.pipes.letters[row.row["sealed"]][2]["content"] + "==")


def test_one_per_stranger_then_the_hundred_and_first_is_silent(homes):
    one, two = _two(homes)
    server = homes.relay
    request = one.add(server.keys["Two"], "bob", note="first")
    _next(homes, "One")
    row, = server.rows.values()
    value = parse_content(_content(homes, row), letter_id=request)
    for i in range(101):
        peer = replace(server.keys["One"], instance_id=f"sender{i}")
        two.receive(peer, replace(value, request=str(uuid4())), False, server.keys["Two"].key_id)
    entries = _rows(two, "incoming")
    assert len(entries) == 100 and not any(item.slot == "sender100" for item in entries)
    two.answer(entries[0].id, "block")
    for item in entries[:2]:
        peer = replace(server.keys["One"], instance_id=item.slot)
        two.receive(peer, replace(value, request=str(uuid4()), body="later"), True, server.keys["Two"].key_id)
    assert len(_rows(two, "incoming")) == 99
    server.advance(30 * 86400)
    two.expire()
    one.expire()
    assert not _rows(two, "incoming") and _only(one).state == "no_answer" and one.current().dirty


def test_changed_pair_survives_a_rejected_queue_and_only_a_fresh_lookup_reopens(client):
    with pytest.raises(MailError, match="key_changed"):
        client.queue("ses_alice", ROTATED, "bob", "", "first")
    book = Friends(client)
    with book.store.engine.connect() as conn:
        row = conn.execute(select(friends).filter_by(instance_id=BOB.instance_id)).one()
        assert row.state == "stopped" and row.key_changed == mail._now().date().isoformat()
    assert not client.store.log() and _receive(client).reason == "refused"
    with pytest.raises(MailError, match="directory_unusable"):
        client.queue("ses_alice", BOB, "bob", "", "second", from_pin=True)
    assert client.preflight("ses_alice", Address("bob", BOB.label), "", "letter")[1] == BOB.instance_id
    assert client.queue("ses_alice", BOB, "bob", "", "third").state == "waiting"
    assert _receive(client).arrival


def test_compare_and_change_do_not_overwrite_a_newer_local_grant(homes, monkeypatch):
    one, _ = _two(homes)
    server = homes.relay
    old = server.keys["Two"]
    third = replace(old, label="third", instance_id="Third")
    first = one.add(old, "bob")
    _next(homes, "One")
    assert not one.current().dirty
    one.remove(old.instance_id, first)
    # The owner adds the other instance while the exchange has a comparison
    # in hand. No mutation from that stale comparison may reach the relay.
    sent = []
    dispatch = server.dispatch

    def observe(name, action, body):
        if action == "friends" and "remove" in body:
            sent.append(body)
        return dispatch(name, action, body)

    monkeypatch.setattr(server, "dispatch", observe)
    server.after["friends"] = lambda: one.add(third, "bob")
    _next(homes, "One")
    assert all(("Third", third.key_id) in {(m["instance_id"], m["key_id"]) for m in change["add"]} for change in sent)
    _next(homes, "One")
    assert server.marks["One"] == {("Third", third.key_id)} and not one.current().dirty
    # This time the change has left, but an answer to an older choice cannot
    # discard a new intention. Reconcile both grants on the next turn.
    sent.clear()
    one.add(old, "bob")
    fourth = replace(old, label="fourth", instance_id="Fourth")
    added = []

    def late(name, action, body):
        result = observe(name, action, body)
        if action == "friends" and "add" in body and not added:
            added.append(one.add(fourth, "bob"))
        return result

    monkeypatch.setattr(server, "dispatch", late)
    _next(homes, "One")
    _next(homes, "One")
    assert added and not one.current().dirty
    assert server.marks["One"] == {(p.instance_id, p.key_id) for p in (old, third, fourth)}
    assert all(mark["instance_id"] != "Fourth" for change in sent for mark in change["remove"])


def test_replaced_pair_is_one_list_change_and_reset_state_is_rebuilt(homes, monkeypatch):
    one, _ = _two(homes)
    server = homes.relay
    old = server.keys["Two"]
    previous = one.add(old, "bob")
    _next(homes, "One")
    one.remove(old.instance_id, previous)
    from vibe import mail_identity as identity
    homes.use("Two")
    slot = identity.install_candidate(identity.create_candidate()).current
    new = replace(old, seal_key=slot.seal_key, sign_key=slot.sign_key, key_id=slot.key_id)
    server.keys["Two"] = new
    with pytest.raises(MailError, match="confirm"):
        one.add(new, "bob")
    one.add(new, "bob", confirmed=True)
    changes = []
    dispatch = server.dispatch

    def record(name, action, body):
        if action == "friends" and "add" in body:
            changes.append(body)
        return dispatch(name, action, body)

    monkeypatch.setattr(server, "dispatch", record)
    _next(homes, "One")
    change, = changes
    assert change["add"] == [dict(instance_id="Two", key_id=new.key_id)]
    assert change["remove"] == [dict(instance_id="Two", key_id=old.key_id)]
    server.marks.clear()
    server.friends_state.clear()
    _next(homes, "One")
    assert server.marks["One"] == {("Two", new.key_id)}
    assert server.friends_state["One"] == one.current().state


def test_no_idle_writer_or_history_scan_for_due_work(homes):
    one, _ = _two(homes)
    plans = []
    engine = one.store.engine

    def explain(conn, cursor, sql, args, *rest):
        if "mail_friend" in sql:
            assert sql.startswith("SELECT")
            plans.extend(row[3] for row in cursor.connection.execute("EXPLAIN QUERY PLAN " + sql, args))

    event.listen(engine, "before_cursor_execute", explain)
    try:
        one.expire()
        assert not one.due() and not one.current().dirty
    finally:
        event.remove(engine, "before_cursor_execute", explain)
    assert any("ix_mail_friend_work_due" in step for step in plans), plans
    assert any("ix_mail_friends_state" in step for step in plans), plans
    assert not any("SCAN mail_" in step or "TEMP B-TREE" in step for step in plans), plans


def test_comparison_rejects_unknown_marks_and_ambiguous_revisions(homes):
    _two(homes)
    server = homes.relay
    relay = Relay(("https://backend.test", "One", server.devices["One"]), lambda: None)
    mark = Mark("Two", server.keys["Two"].key_id)
    for answer in [dict(state="none", unknown=[], unsent=[vars(mark)]),
                   dict(state="none", unknown=[], unsent=[vars(Mark("One", server.keys["One"].key_id))]),
                   dict(state="none", unknown=[vars(mark)] * 2, unsent=[]),
                   dict(state="none", unknown=[], unsent=[], extra=False),
                   dict(state="0" * 32, unknown=[], unsent=[])]:
        server.override["friends"] = 200, answer
        with pytest.raises(RelayError) as invalid:
            relay.compare_friends("none", {mark})
        assert invalid.value.code == Failure.PROTOCOL
    for state in ("none", "a" * 32):
        server.override["friends"] = 200, dict(state=state)
        with pytest.raises(RelayError) as invalid:
            relay.change_friends("a" * 32, {mark}, set(), before_write=lambda _: None)
        assert invalid.value.code == Failure.PROTOCOL
    server.override["pull"] = 409, dict(error="friends_changed", friends_state="later")
    with pytest.raises(RelayError) as invalid:
        relay.pull(server.keys["One"].key_id)
    assert invalid.value.code == Failure.PROTOCOL


def test_stale_list_does_not_write_or_postpone_request_but_closed_name_waits_an_hour(homes):
    from core.mail_exchange import _Round

    one, _ = _two(homes)
    turn = _Round(homes.use("One"))
    previous = one.current()
    one.add(homes.relay.keys["Two"], "bob", proposer="alice")
    row, = one.due()
    statements = []

    def record(conn, cursor, sql, *args):
        statements.append(sql)

    event.listen(one.store.engine, "before_cursor_execute", record)
    try:
        turn.friends._send(row, previous)
    finally:
        event.remove(one.store.engine, "before_cursor_execute", record)
    assert all(statement.startswith("SELECT") for statement in statements)
    assert one.due() == [row]
    with one.store.engine.begin() as conn:
        mail_names.close_mailbox(conn, "alice", homes.relay.now)
    _next(homes, "One")
    pending, = _rows(one, "request")
    assert datetime.fromisoformat(pending.due_at) == homes.relay.now + timedelta(hours=1)
    assert not homes.relay.calls["send"]


def test_request_throttling_leaves_letters_available(homes):
    one, _ = _two(homes)
    server = homes.relay
    server.override["send"] = 429, {"error": "rate_limited"}
    server.retry = 86400
    one.add(server.keys["Two"], "bob")
    _next(homes, "One")
    limits = homes.use("One").limits
    assert limits.get("request", 0) > server.now.timestamp() and "send" not in limits


@pytest.mark.parametrize("reason", ["key_changed", "mailbox_full", "notes_waiting"])
def test_yes_backoff_and_collection_without_recent_mail(homes, reason):
    _, two, entry = _ask(homes)
    two.answer(entry, "agree")
    server = homes.relay
    server.override["send"] = 409, {"error": reason}
    _next(homes, "Two")
    row, = _rows(two, "yes")
    if reason == "notes_waiting":
        assert server.calls["notes"] and datetime.fromisoformat(row.due_at) == server.now + timedelta(seconds=60)
    else:
        assert datetime.fromisoformat(row.due_at) == server.now + timedelta(hours=1)


def test_declined_by_local_state_before_lookup(homes):
    one, two = _two(homes)
    one.add(homes.relay.keys["Two"], "missing")
    _next(homes, "One")
    lookups = homes.relay.calls["lookup"]
    _next(homes, "Two")
    assert not _rows(two, "incoming") and not homes.relay.rows
    assert homes.relay.calls["lookup"] == lookups


def test_new_request_replaces_expired_request_before_sweep_and_our_labels_never_become_friends(homes):
    one, two = _two(homes)
    server = homes.relay
    request = one.add(server.keys["Two"], "bob")
    _next(homes, "One")
    row, = server.rows.values()
    value = parse_content(_content(homes, row), letter_id=request)
    peer = server.keys["One"]
    key = server.keys["Two"].key_id
    two.receive(peer, value, False, key)
    server.advance(30 * 86400)
    two.receive(peer, replace(value, request=str(uuid4()), body="new"), False, key)
    assert json.loads(_rows(two, "incoming")[0].payload_json)["note"] == "new"
    with two.store.engine.begin() as conn:
        conn.execute(mail_addresses.insert().values(**two.scope, label="old", instance_id="Two"))
    for label in (two.label, "old"):
        two.receive(replace(peer, label=label, instance_id="Third"),
                    replace(value, from_avibe=label, request=str(uuid4())), False, key)
        assert len(_rows(two, "incoming")) == 1


def test_approved_new_friend_cannot_take_an_existing_alias(homes):
    one, two = _two(homes)
    source = homes.relay.keys["One"]
    original = replace(source, instance_id="First")
    two.add(original, "first")
    with two.store.engine.begin() as conn:
        conn.execute(friends.update().filter_by(instance_id="First").values(state="friend", label="renamed"))
    request = one.add(homes.relay.keys["Two"], "bob")
    _next(homes, "One")
    row, = homes.relay.rows.values()
    two.receive(source, parse_content(_content(homes, row), letter_id=request), False, homes.relay.keys["Two"].key_id)
    two.answer(_rows(two, "incoming")[0].id, "agree")
    assert homes.store("Two").preflight("ses_bob", Address("alice", source.label), "", "message")[1] == "First"
    with two.store.engine.connect() as conn:
        assert conn.scalar(select(mail_addresses.c.instance_id).filter_by(label=source.label)) == "First"

    # The second number is reachable by reply, never by silently inheriting
    # an old label, even after removal and a fresh authenticated observation.
    first = homes.store("Two")
    with first.store.engine.connect() as conn:
        original_request = conn.scalar(select(friends.c.request).filter_by(instance_id="First"))
    two.remove("First", original_request)
    for _ in range(2):
        with pytest.raises(MailError, match="not_a_friend"):
            first.preflight("ses_bob", Address("alice", source.label), "", "message")
        with first.store.engine.begin() as conn:
            assert first._follow(conn, source)
            assert conn.scalar(select(mail_addresses.c.instance_id).filter_by(label=source.label)) == "First"


def test_only_explicit_add_can_take_over_a_removed_friends_address(client):
    book = Friends(client)
    client.queue("ses_alice", BOB, "bob", "", "first")
    with client.store.engine.connect() as conn:
        request = conn.scalar(select(friends.c.request).filter_by(instance_id=BOB.instance_id))
    book.remove(BOB.instance_id, request)
    moved = client.queue("ses_alice", replace(OTHER, label=BOB.label), "bob", "", "second")
    assert moved.envelope.to_addr == f"bob@{OTHER.label}.avibe.email"
    with pytest.raises(MailError, match="not_a_friend"):
        client.preflight("ses_alice", Address("bob", BOB.label), "", "third")
    with pytest.raises(MailError, match="confirm"):
        book.add(replace(BOB, instance_id="New"), "bob")
    book.add(replace(BOB, instance_id="New"), "bob", confirmed=True)
    with client.store.engine.connect() as conn:
        assert conn.scalar(select(mail_addresses.c.instance_id).filter_by(label=BOB.label)) == "New"


def test_rename_keeps_the_alias_and_cannot_reassign_another_friends_name(client):
    def owner(label):
        return client.preflight("ses_alice", Address("bob", label), "", "body")[1]

    assert owner(OTHER.label) == OTHER.instance_id
    renamed = replace(BOB, label="renamed")
    client.queue("ses_alice", renamed, "bob", "", "first")
    assert owner(BOB.label) == owner(renamed.label) == BOB.instance_id
    conflict = client.queue("ses_alice", replace(BOB, label=OTHER.label), "bob", "", "second")
    assert conflict.envelope.to_addr == "bob@renamed.avibe.email" and owner(OTHER.label) == OTHER.instance_id
    moved = replace(OTHER, label="moved")
    client.queue("ses_alice", moved, "bob", "", "third")
    client.queue("ses_alice", replace(BOB, label=OTHER.label), "bob", "", "fourth")
    assert owner(moved.label) == owner(OTHER.label) == OTHER.instance_id
    with client.store.engine.connect() as conn:
        assert conn.scalar(select(mail_addresses.c.instance_id).filter_by(label=OTHER.label)) == OTHER.instance_id
        assert conn.scalar(select(friends.c.label).filter_by(instance_id=BOB.instance_id)) == "renamed"
