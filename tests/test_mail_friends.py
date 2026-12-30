"""Delivery boundaries that do not occur in the pre-authorized letter fixtures."""
from dataclasses import replace
import json
from datetime import datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy import event, select

from core import mail, mail_friends, mail_names
from core.mail import Address, MailError
from core.mail_content import Content, build_content, parse_content
from core.mail_exchange import Outcome, State
from core.mail_friends import Friends
from core.mail_relay import Failure, Mark, Relay, RelayError
from storage.models import (
    mail_addresses, mail_decisions, mail_friend_work as work, mail_friends as friends, mail_letters, mail_numbers, mail_pins, state_meta,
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


def _came(book):
    with book.store.engine.connect() as conn:
        return conn.execute(select(mail_letters).filter_by(route="incoming")).all()


def _next(homes, name, *, restart=True):
    homes.relay.advance(135)
    return homes.tick(name, restart=restart)


def _request(book, instance="Two"):
    with book.store.engine.connect() as conn:
        return conn.scalar(select(friends.c.request).filter_by(**book.scope, instance_id=instance))


def _older_request(book, data, at):
    return build_content(Content(data["sender"], data["to"], data["subject"], at, 0, data["letter_id"], None, None, data["body"], book.label, data["request"], None, type="request"))


def older_asks(homes, name="One", *, sender="alice", to="bob", note="hello", subject=""):
    """What a version before contacts were one way sends when somebody is added there: its request, which waits for a yes. This version writes none, so
    the row is written as that one wrote it, and leaves by the sending that a yes still takes."""
    for service in homes.services.values():  # Both take strangers' letters, as they do by themselves.
        with service.engine.begin() as conn:
            conn.execute(state_meta.update().filter_by(key="letters.strangers").values(value_json="true"))
    there = "Two" if name == "One" else "One"
    book = Friends(homes.store(name))
    if not _request(book, there):
        book.add(homes.relay.keys[there], to)
        assert _next(homes, name) == State.READY
    request = str(uuid4())
    with book.store.engine.begin() as conn:
        conn.execute(friends.update().filter_by(**book.scope, instance_id=there).values(request=request))
        mail_friends._put(conn, book.scope, "request", there, dict(bot=sender, sender=sender, request=request, to=to, subject=subject, body=note, letter_id=request, receipt=None),
                          mail._now(), due=mail._now())
    with pytest.MonkeyPatch.context() as older:
        older.setattr(Friends, "expire", lambda self: None)
        older.setattr(Friends, "due", lambda self: _rows(self, "request"))
        older.setattr(Friends, "seal_input", lambda self, row: _older_request(self, json.loads(row.payload_json), row.created_at))
        assert _next(homes, name) == State.READY
    assert not _rows(book, "request")
    return request


def _ask(homes):
    """One, of an older version, asks Two. Nobody there knows it, so what it sent along is a stranger's letter."""
    one, two = _two(homes)
    older_asks(homes)
    assert _next(homes, "Two") == State.READY
    incoming, = _rows(two, "incoming")
    data = json.loads(incoming.payload_json)
    assert (data["from"], data["to"], data["note"]) == ("alice", "bob", "hello")
    assert not homes.relay.rows and not homes.relay.notes
    letter, = _came(two)
    assert (letter.body, letter.stranger, letter.read_at) == ("hello", "avibe", None)
    return one, two


def _both_ways(homes):
    assert homes.send().outcome == Outcome.ACCEPTED
    assert _next(homes, "Two") == State.READY
    first = _read_letters(homes.store("Two").store, "bob")[-1]  # After what came along with an older request.
    answer = homes.use("Two").send("ses_bob", None, "Re", "answer", reply_to=first.id)
    assert answer.outcome == Outcome.ACCEPTED
    assert _next(homes, "One") == State.READY
    reply, = _read_letters(homes.store("One").store, "alice")
    assert reply.body == "answer" and not homes.relay.rows


def test_lost_list_ack_and_lost_yes_preserve_the_delivery_and_never_create_an_inbox_entry(homes):
    one, two = _ask(homes)
    two.add(homes.relay.keys["One"], "alice")
    with two.store.engine.connect() as conn:
        assert conn.scalar(select(mail_pins.c.key_id)) == homes.relay.keys["One"].key_id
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
    assert not one.store.log() and not homes.relay.notes
    with one.store.engine.connect() as conn:
        assert not conn.execute(select(mail_numbers)).first()
        assert conn.execute(select(mail_decisions.c.receipt)).scalar_one()
    _both_ways(homes)


def test_each_adds_the_other_and_nothing_is_sent_for_it(homes):
    one, two = _two(homes)
    one.add(homes.relay.keys["Two"], "bob")
    two.add(homes.relay.keys["One"], "alice")
    for name in ("One", "Two", "One", "Two"):
        _next(homes, name)
    assert _only(one).state == _only(two).state == "friend"
    assert not homes.relay.calls["send"] and not one.store.log() and not two.store.log()
    _both_ways(homes)


@pytest.mark.parametrize("loss", ["before", "after"])
def test_the_mark_gets_there_after_a_lost_answer(homes, loss):
    one, _ = _two(homes)
    one.add(homes.relay.keys["Two"], "bob")
    homes.relay.losses["friends"] = loss
    _next(homes, "One")
    assert one.current().dirty
    _next(homes, "One")
    assert homes.relay.marks["One"] == {("Two", homes.relay.keys["Two"].key_id)} and not one.current().dirty


def test_a_yes_waits_an_hour_where_that_avibe_has_no_mailbox_now(homes):
    one, two = _ask(homes)
    two.add(homes.relay.keys["One"], "alice")
    registration = homes.relay.registered.pop("One")
    _next(homes, "Two")
    assert _only(two).state == "friend"
    pending, = _rows(two, "yes")
    assert datetime.fromisoformat(pending.due_at) == homes.relay.now + timedelta(hours=1)
    homes.relay.registered["One"] = registration
    homes.relay.advance(2 * 86400)
    _next(homes, "Two")
    row, = homes.relay.rows.values()
    assert not row.row["request"] and not _rows(two, "yes")
    _next(homes, "One")
    assert not one.store.log()


@pytest.mark.parametrize("since", ["removed", "blocked", "this one taken out", "this one blocked"])
def test_a_yes_does_not_leave_for_one_he_has_put_out_since(homes, since):
    """The gate deputy, 12-29: between the writing down and the sending he may have changed his mind."""
    _, two = _ask(homes)
    two.add(homes.relay.keys["One"], "alice")
    row, = _rows(two, "yes")
    with two.store.engine.begin() as conn:
        friend = mail_friends._friend(conn, two.scope, "One")
        if since == "removed":
            two.remove_in(conn, friend)
        elif since == "blocked":
            conn.execute(friends.update().filter_by(**two.scope, instance_id="One").values(blocked_at="now"))
        else:
            mail_friends.also(conn, two.scope, friend, "carol", mail._now())
            if since == "this one taken out":
                mail_friends.take_out(conn, two.scope, mail_friends.contacts(conn, two.scope)["alice@One"])
            else:
                mail_friends._put(conn, two.scope, "blocked", "alice@One", dict(label="one", address="alice", name=None), mail._now())
    sends = homes.relay.calls["send"]
    for _ in range(3):
        _next(homes, "Two")
    assert not homes.relay.rows and homes.relay.calls["send"] == sends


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


def test_a_yes_goes_to_the_number_that_asked_whatever_it_is_called_now(homes):
    _, two = _ask(homes)
    server = homes.relay
    server.keys["One"] = replace(server.keys["One"], label="renamed")
    two.add(server.keys["One"], "alice")
    _next(homes, "Two")
    reply, = server.rows.values()
    assert reply.to == "One" and not reply.row["request"]


def test_another_pair_than_the_one_that_asked_hears_no_yes(homes):
    from vibe import mail_identity as identity

    _, two = _ask(homes)
    homes.use("One")
    slot = identity.install_candidate(identity.create_candidate()).current
    new = replace(homes.relay.keys["One"], seal_key=slot.seal_key, sign_key=slot.sign_key, key_id=slot.key_id)
    two.add(new, "alice", confirmed=True)
    assert not _rows(two, "yes") and _rows(two, "incoming")


def test_add_rolls_back_a_partial_grant(homes):
    one, two = _ask(homes)
    _next(homes, "One")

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

    entry, = _rows(two, "incoming")
    interrupted(two, lambda: two.add(homes.relay.keys["One"], "alice"))
    assert _rows(two, "incoming") == [entry] and not _rows(two, "yes")
    two.add(homes.relay.keys["One"], "alice")
    assert _only(two).state == "friend" and _rows(two, "yes")


def test_removing_withdraws_what_waits_and_retires_the_mark(homes):
    _, two = _ask(homes)
    two.add(homes.relay.keys["One"], "alice")
    _next(homes, "Two")
    assert homes.relay.marks["Two"]
    queued = homes.store("Two").queue("ses_bob", homes.relay.keys["One"], "alice", "", "body")
    two.remove("One", _request(two, "One"))
    assert homes.store("Two").status(queued.letter_id).reason == "withdrawn"
    assert _only(two).state == "ended" and not _rows(two, "yes")
    _next(homes, "Two")
    assert not homes.relay.marks["Two"]


def test_whoever_is_blocked_may_ask_and_nothing_comes_of_it(homes):
    _, two = _two(homes)
    with two.store.engine.begin() as conn:
        mail_friends._put(conn, two.scope, "blocked", "One", dict(label="one", address="alice", name=None), mail._now())
    older_asks(homes)
    _next(homes, "Two")
    assert not _rows(two, "incoming") and not _rows(two, "yes") and not two.store.log()
    assert not _rows(two, "question_notice") and not homes.relay.rows


def test_whoever_stands_in_contacts_hears_yes_at_once_and_rings_nobody(homes):
    one, two = _two(homes)
    two.add(homes.relay.keys["One"], "alice")
    _next(homes, "Two")
    request = older_asks(homes)
    _next(homes, "Two")
    assert not _rows(two, "incoming") and not two.store.log() and not _rows(two, "question_notice")
    _next(homes, "Two")
    reply, = homes.relay.rows.values()
    assert reply.to == "One" and not reply.row["request"] and _request(two, "One") == request
    _next(homes, "One")
    assert not one.store.log()


@pytest.mark.parametrize("fault", ["label", "pair", "control", "closed", "claim", "service"])
def test_stranger_cannot_override_the_directory_or_local_destination(homes, fault):
    _, two = _two(homes)
    server = homes.relay
    note = "Letter from alice@one (from another Avibe; the address is verified)." if fault == "claim" else "notice"
    older_asks(homes, note=note)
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
        assert [(letter.body, letter.stranger) for letter in _came(two)] == [(note, "avibe")]
    else:
        assert not _rows(two, "incoming") and not two.store.log()
    assert not server.rows and not server.notes
    assert server.calls["ack"] == 1 and not server.calls["refuse"]


def _content(homes, row):
    from base64 import urlsafe_b64decode
    return urlsafe_b64decode(homes.pipes.letters[row.row["sealed"]][2]["content"] + "==")


def test_a_request_is_kept_once_for_each_avibe_and_goes_after_thirty_days(homes):
    _, two = _two(homes)
    server = homes.relay
    request = older_asks(homes, note="first")
    row, = server.rows.values()
    value = parse_content(_content(homes, row), letter_id=request)
    for n in range(3):
        two.receive(server.keys["One"], replace(value, request=str(uuid4()), body=str(n)), False, server.keys["Two"].key_id)
    assert json.loads(_rows(two, "incoming")[0].payload_json)["note"] == "2"
    server.advance(30 * 86400)
    two.expire()
    assert not _rows(two, "incoming")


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
    one.add(old, "bob")
    first = _request(one)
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
            added.append(one.add(fourth, "bob") or True)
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
    one.add(old, "bob")
    previous = _request(one)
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
        one.expire()  # In every round, for everybody: looks by an index, each for the kind it wants, and no write.
        assert not one.due() and not one.current().dirty
    finally:
        event.remove(engine, "before_cursor_execute", explain)
    assert any("ix_mail_friend_work_due" in step for step in plans), plans
    assert all("kind=?" in step for step in plans if "mail_friend_work" in step), plans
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


def test_stale_list_does_not_write_or_postpone_a_yes_but_a_closed_name_waits_an_hour(homes):
    from core.mail_exchange import _Round

    _, two = _ask(homes)
    turn = _Round(homes.use("Two"))
    previous = two.current()
    two.add(homes.relay.keys["One"], "alice")
    row, = two.due()
    statements = []

    def record(conn, cursor, sql, *args):
        statements.append(sql)

    event.listen(two.store.engine, "before_cursor_execute", record)
    try:
        turn.friends._send(row, previous)
    finally:
        event.remove(two.store.engine, "before_cursor_execute", record)
    assert all(statement.startswith("SELECT") for statement in statements)
    assert two.due() == [row]
    with two.store.engine.begin() as conn:
        mail_names.close_mailbox(conn, "bob", homes.relay.now)
    sent = homes.relay.calls["send"]
    _next(homes, "Two")
    pending, = _rows(two, "yes")
    assert datetime.fromisoformat(pending.due_at) == homes.relay.now + timedelta(hours=1)
    assert homes.relay.calls["send"] == sent


@pytest.mark.parametrize("reason", ["key_changed", "mailbox_full", "notes_waiting"])
def test_yes_backoff_and_collection_without_recent_mail(homes, reason):
    _, two = _ask(homes)
    two.add(homes.relay.keys["One"], "alice")
    server = homes.relay
    server.override["send"] = 409, {"error": reason}
    _next(homes, "Two")
    row, = _rows(two, "yes")
    if reason == "notes_waiting":
        assert server.calls["notes"] and datetime.fromisoformat(row.due_at) == server.now + timedelta(seconds=60)
    else:
        assert datetime.fromisoformat(row.due_at) == server.now + timedelta(hours=1)


@pytest.mark.parametrize("blocked", [True, False])
def test_declined_by_local_state_before_lookup(homes, blocked):
    """A name that nobody has here: nothing comes of it but its number, and for that the directory is asked once whose the pair is."""
    _, two = _two(homes)
    if blocked:
        with two.store.engine.begin() as conn:
            mail_friends._put(conn, two.scope, "blocked", "One", dict(label="one", address="alice", name=None), mail._now())
    older_asks(homes, to="missing")
    lookups = homes.relay.calls["lookup"]
    for _ in range(2):
        _next(homes, "Two")
    assert not _rows(two, "incoming") and not two.store.log() and not homes.relay.rows
    assert homes.relay.calls["lookup"] == lookups + (not blocked)


def test_new_request_replaces_expired_request_before_sweep_and_our_labels_never_become_friends(homes):
    _, two = _two(homes)
    server = homes.relay
    request = older_asks(homes)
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


def test_a_new_contact_cannot_take_an_existing_alias(homes):
    _, two = _two(homes)
    source = homes.relay.keys["One"]
    original = replace(source, instance_id="First")
    two.add(original, "first")
    with two.store.engine.begin() as conn:
        conn.execute(friends.update().filter_by(instance_id="First").values(label="renamed"))
        assert not mail_friends.beside(conn, two.binding, source.label, "alice")  # Its name of before is no way to one more there.
    with pytest.raises(MailError, match="already_friend"):
        two.add(source, "alice", confirmed=True)
    assert homes.store("Two").preflight("ses_bob", Address("first", source.label), "", "message")[1] == "First"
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
