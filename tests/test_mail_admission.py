"""Signed content, writer identity and admission at the storing boundary."""

from dataclasses import replace
from uuid import uuid4

import pytest
from sqlalchemy import event, select

from core import mail_failures, mail_names
from core.mail import Address, MailError
from core.mail_content import build_content, parse_content
from core.mail_peer import Decision
from storage.models import mail_addresses, mail_decisions, mail_friends, mail_names as names, mail_outbox, mail_pins
from tests.test_mail import _read_letters
from tests.test_mail_peer import (
    BOB, HEADER, REQUEST, ROTATED, _frame, _friend, _opened, _owner, _receive, client as client, clients as clients,
)


def test_only_v2_closed_frames_with_the_corresponding_payload():
    # These frames come from the content contract, not a round trip through our writer.
    request = HEADER | {"type": "request", "receipt": None, "subject": "名" * 64}
    receipt = HEADER | {"type": "receipt", "letter": str(uuid4()), "subject": ""}
    for header, body in ((request, "界" * 100), (receipt, ""), (HEADER, "text")):
        parsed = parse_content(_frame(header, body.encode()), letter_id=REQUEST)
        assert parsed.body == body and parsed.type == header["type"]
        assert parse_content(build_content(parsed), letter_id=REQUEST) == parsed
    for header, body in ((request, "a\t"), (request, "x" * 101), (request | {"subject": "a" * 65}, ""),
                         (request | {"request": str(uuid4())}, ""), (request | {"receipt": "A" * 43}, ""),
                         (receipt, "x"), (receipt | {"letter": None}, ""), (receipt | {"subject": "x"}, ""),
                         (receipt | {"thread_id": "reply"}, ""), (request | {"hops": 1}, ""),
                         (HEADER | {"v": 1}, ""), (HEADER | {"from_bot": "bob"}, "")):
        with pytest.raises(ValueError):
            parse_content(_frame(header, body.encode()), letter_id=REQUEST)


def test_reply_uses_the_addressed_name_not_the_handle_or_current_writer(client):
    alias = "7" + "-" * 30 + "9"
    with client.store.engine.begin() as conn:
        mail_names.edit(conn, "add", {"bot": "alice", "name": alias})
        mail_names.edit(conn, "add", {"bot": "alice", "name": "desk", "writes_from": True})
    parent = _receive(client, to=alias, from_avibe="elsewhere", **{"from": "other-desk"})
    assert parent.arrival.to_bot == "alice" and parent.arrival.to_addr == alias + "@here.avibe.email"
    assert parent.arrival.from_addr == "other-desk@there.avibe.email"
    with pytest.raises(MailError, match="reply_address") as wrong:
        client.queue("ses_alice", BOB, "different", "", "letter", reply_to=parent.row_id)
    assert wrong.value.details == {"to": "different@there.avibe.email"}
    with pytest.raises(MailError, match="unread_answer"):
        client.queue("ses_alice", BOB, "other-desk", "", "letter", reply_to=parent.row_id)
    _read_letters(client.store, "alice", parent.row_id)
    new = client.queue("ses_alice", BOB, "other-desk", "", "letter")
    answer = client.queue("ses_alice", BOB, "other-desk", "", "letter", reply_to=parent.row_id)
    receipts = set()
    for item, name in ((new, "desk"), (answer, alias)):
        data = client.prepare(item.letter_id, BOB)
        assert data == client.prepare(item.letter_id, BOB) and b"alice" not in data
        value = parse_content(data, letter_id=item.letter_id)
        assert (value.from_name, value.to_name, value.from_avibe) == (name, "other-desk", "here")
        assert value.request == REQUEST and len(value.receipt) == 43
        receipts.add(value.receipt)
    assert len(receipts) == 2
    with client.store.engine.begin() as conn:
        mail_names.edit(conn, "close", {"bot": "alice", "name": alias})
    with pytest.raises(MailError, match="reply_name_closed") as exc:
        client.preflight("ses_alice", None, "", "letter", reply_to=parent.row_id)
    assert exc.value.details == {"name": alias}
    assert not client.save_seal(answer.letter_id, BOB, b"reply")
    assert client.attempting(answer.letter_id, b"reply") is None
    assert client.status(answer.letter_id).reason == "withdrawn"
    assert client.save_seal(new.letter_id, BOB, b"fresh")
    assert client.attempting(new.letter_id, b"fresh") is not None
    for name in (alias, "never-here"):
        assert _receive(client, to=name) == Decision("refused", "refused")
    with client.store.engine.begin() as conn:
        conn.execute(names.update().filter_by(name=alias).values(bot="bob", closed_at=None))
    with pytest.raises(MailError, match="reply_name_closed"):
        client.queue("ses_alice", BOB, "other-desk", "", "letter", reply_to=parent.row_id)


def test_only_the_named_request_from_the_asked_pair_can_accept_and_store(client):
    engine = client.store.engine
    peer = mail_friends.c.instance_id == BOB.instance_id
    with engine.begin() as conn:
        conn.execute(mail_friends.update().where(peer).values(state="asked"))
    with pytest.raises(MailError, match="asked"):
        client.preflight("ses_alice", Address("bob", "there"), "", "letter")
    assert _receive(client, ROTATED) == Decision("refused", "unreadable")
    assert _receive(client, request=str(uuid4())) == Decision("refused", "refused")
    assert _receive(client, to="absent") == Decision("refused", "refused")
    opened = _opened()

    def interrupt(conn, cursor, stmt, *args):
        if stmt.startswith("INSERT INTO mail_decisions"):
            raise RuntimeError("interrupted")

    event.listen(engine, "before_cursor_execute", interrupt)
    try:
        with pytest.raises(RuntimeError, match="interrupted"):
            _receive(client, opened=opened)
    finally:
        event.remove(engine, "before_cursor_execute", interrupt)
    with engine.connect() as conn:
        assert conn.scalar(select(mail_friends.c.state).where(peer)) == "asked"
    assert not client.store.log()
    saved = _receive(client, opened=opened)
    assert saved.arrival and saved.receipt == HEADER["receipt"]
    with engine.begin() as conn:
        assert conn.scalar(select(mail_friends.c.state).where(peer)) == "friend"
        conn.execute(mail_friends.delete().where(peer))
    replay = _receive(client, opened=replace(opened, recipient_key_id="next"), receipt="B" * 42 + "A")
    assert replay == saved and not replay.arrival and len(client.store.log()) == 1
    assert _receive(client) == Decision("refused", "refused")


def test_only_the_pinned_pair_can_record_a_decision_for_a_letter(client):
    actual = _opened()
    with client.store.engine.begin() as conn:
        conn.execute(mail_friends.delete().filter_by(instance_id=BOB.instance_id))
    assert _receive(client, opened=actual) == Decision("refused", "refused")
    with client.store.engine.begin() as conn:
        _friend(conn, BOB)
    assert _receive(client, opened=_opened(ROTATED, actual.letter_id)) == Decision("refused", "unreadable")
    with client.store.engine.connect() as conn:
        assert not conn.execute(select(mail_decisions)).first()
    saved = _receive(client, opened=actual)
    assert saved.arrival and saved.receipt == HEADER["receipt"]
    assert _receive(client, opened=replace(actual, recipient_key_id="other")) == saved


def test_matching_answer_after_readding_a_changed_friend_replaces_the_old_pin(client):
    assert _receive(client).arrival
    with client.store.engine.begin() as conn:
        conn.execute(mail_friends.delete().filter_by(instance_id=BOB.instance_id))
        _friend(conn, ROTATED, state="asked")
    answer = _receive(client, ROTATED)
    assert answer.arrival and answer.receipt == HEADER["receipt"] and not _owner(client).questions()
    with client.store.engine.connect() as conn:
        assert conn.scalar(select(mail_friends.c.state).filter_by(instance_id=BOB.instance_id)) == "friend"
        assert conn.scalar(select(mail_pins.c.key_id).filter_by(instance_id=BOB.instance_id)) == ROTATED.key_id
    assert len(client.store.log()) == 2


@pytest.mark.parametrize("closed", ["name", "friend"])
def test_withdrawn_sender_cannot_open_a_key_question(client, closed):
    key = client.queue("ses_alice", BOB, "bob", "", "letter").letter_id
    with client.store.engine.begin() as conn:
        if closed == "name":
            mail_names.edit(conn, "close", {"bot": "alice"})
        else:
            conn.execute(mail_friends.delete().filter_by(instance_id=BOB.instance_id))
    assert client.prepare(key, ROTATED) is None
    assert client.status(key).reason == "withdrawn" and not _owner(client).questions()


def test_legacy_decisions_prefer_the_stored_letter_across_receiving_keys(client):
    actual = _opened()
    with client.store.engine.begin() as conn:
        for key, action in (("a", "refused"), ("b", "stored"), ("c", "refused")):
            conn.execute(mail_decisions.insert().values(
                backend_origin=client.binding.backend_origin, local_instance_id=client.binding.local_instance_id,
                recipient_key_id=key, sender_id=BOB.instance_id, sender_key_id=BOB.key_id, kind=1,
                letter_id=actual.letter_id, action=action, row_id="original" if action == "stored" else None,
            ))
    assert _receive(client, opened=actual) == Decision("stored", row_id="original")
    assert not client.store.log()


def test_confirmation_name_is_bounded_and_bots_cannot_send_one(client):
    assert _receive(client, content=_frame(HEADER | {"subject": "x" * 65}, b"")) == Decision("refused", "unreadable")
    assert _receive(client, content=_frame(HEADER, b"")) == Decision("discarded", receipt=HEADER["receipt"])
    for body in ("", " \n\t "):
        with pytest.raises(MailError, match="no_text"):
            client.preflight("ses_alice", Address("bob", BOB.label), "subject", body)
        with pytest.raises(MailError, match="no_text"):
            client.queue("ses_alice", BOB, "bob", "", body)
    assert not client.store.log()


def test_dispatch_rechecks_the_friend_in_the_writer_transaction(client):
    for state in ("paused", "ended", "stopped"):
        key = client.queue("ses_alice", BOB, "bob", "", "letter").letter_id
        assert client.prepare(key, BOB)
        with client.store.engine.begin() as conn:
            conn.execute(mail_friends.update().filter_by(instance_id=BOB.instance_id).values(state=state))
        assert client.save_seal(key, BOB, b"sealed")
        assert client.attempting(key, b"sealed") is None
        assert client.status(key).reason == ("key_changed" if state == "stopped" else "withdrawn")
        assert _receive(client) == Decision("refused", "refused")
        with client.store.engine.begin() as conn:
            conn.execute(mail_friends.update().filter_by(instance_id=BOB.instance_id).values(state="friend"))


def test_key_change_ends_attempts_once_and_requires_a_new_letter(client):
    old = client.queue("ses_alice", BOB, "bob", "", "old").letter_id
    lost = client.queue("ses_alice", BOB, "bob", "", "lost").letter_id
    assert client.save_seal(lost, BOB, b"lost") and client.attempting(lost, b"lost")
    for key, reason in ((lost, "not_confirmed"), (old, "key_changed")):
        assert client.prepare(key, ROTATED) is None and client.status(key).reason == reason
        assert client.prepare(key, ROTATED) is None
    with pytest.raises(MailError, match="key_changed"):
        client.queue("ses_alice", ROTATED, "bob", "", "new")
    assert len(client.store.log()) == 2 and not _owner(client).questions()
    with client.store.engine.begin() as conn:
        assert mail_failures.count(conn, "alice") == 2
        conn.execute(mail_friends.delete().filter_by(instance_id=BOB.instance_id))
        _friend(conn, ROTATED)
        conn.execute(mail_friends.update().filter_by(instance_id=BOB.instance_id).values(request=str(uuid4())))
    fresh = client.queue("ses_alice", ROTATED, "bob", "", "fresh").letter_id
    assert client.prepare(fresh, ROTATED) and client.save_seal(fresh, ROTATED, b"fresh")
    assert client.attempting(fresh, b"fresh", peer=ROTATED)
    assert client.status(old).reason == "key_changed"


def test_closing_the_mailbox_ends_only_outstanding_letters_from_its_writer(client):
    pending, accepted = [client.queue("ses_alice", BOB, "bob", "", "body").letter_id for _ in range(2)]
    other = client.queue("ses_carol", BOB, "bob", "", "body").letter_id
    client.finish(accepted)
    # Withdrawal must seek outstanding work, not visit every stored letter.
    plans = []

    def explain(conn, cursor, statement, parameters, context, many):
        if "mail_outbox" in statement and "EXISTS" in statement:
            plans.extend(row[3] for row in cursor.connection.execute("EXPLAIN QUERY PLAN " + statement, parameters))

    with client.store.engine.begin() as conn:
        event.listen(conn, "before_cursor_execute", explain)
        mail_names.edit(conn, "close", {"bot": "alice"})
        mail_names.edit(conn, "open", {"bot": "alice"})
    assert any("SEARCH mail_outbox USING" in step and "ix_mail_outbox_state" in step for step in plans), plans
    assert not any("SCAN mail_" in step for step in plans), plans
    assert client.status(pending).reason == "withdrawn"
    assert client.status(accepted).state == "accepted" and client.status(other).state == "waiting"


def test_sent_open_counts_only_live_acceptances_across_writers_in_one_seek(client, monkeypatch):
    from tests.test_mail import _at

    def send(session="ses_alice"):
        key = client.queue(session, BOB, "bob", "", "letter").letter_id
        client.finish(key)
        return key

    send()  # Still marked accepted when the relay window ends while offline.
    _at(monkeypatch, days=14)
    send()
    send()
    send("ses_carol")
    client.queue("ses_carol", BOB, "bob", "", "not sent")
    refused, taken, retired = send(), send(), send()
    client.finish(refused, reason="refused")
    binding = client.binding
    with client.store.engine.begin() as conn:
        value = conn.scalar(select(mail_outbox.c.receipt).filter_by(letter_id=taken))
        conn.execute(mail_outbox.update().filter_by(letter_id=retired).values(local_instance_id="previous"))
    client.confirm(taken, value)
    plans = []

    def inspect(conn, cursor, sql, params, *args):
        if "mail_outbox" in sql:
            assert "sealed" not in sql
            plans.append([r[3] for r in cursor.connection.execute("EXPLAIN QUERY PLAN " + sql, params)])

    with client.store.engine.begin() as conn:
        mail_names.edit(conn, "close", {"bot": "alice"})
        event.listen(conn, "before_cursor_execute", inspect)
        boxes = mail_names.list_mailboxes(conn, binding.backend_origin, binding.local_instance_id)
    counts = {box["bot"]: box["sent_open"] for box in boxes}
    assert counts["alice"] == 2 and counts["carol"] == 1
    plan, = plans
    assert any("SEARCH mail_outbox" in step and "ix_mail_outbox_accepted" in step for step in plan), plan
    assert not any("SCAN mail_" in step for step in plan), plan


def test_certain_refusal_after_a_close_is_not_an_owner_block(client):
    key = client.queue("ses_alice", BOB, "bob", "", "letter").letter_id
    assert client.save_seal(key, BOB, b"sealed")
    dispatch = client.attempting(key, b"sealed")
    with client.store.engine.begin() as conn:
        mail_names.edit(conn, "close", {"bot": "alice"})
    assert client.status(key).reason == "not_confirmed"
    client.declined(key, dispatch)
    status = client.status(key)
    assert status.reason == "withdrawn" and status.attempted_at is None
    with client.store.engine.connect() as conn:
        assert mail_failures.count(conn, "alice") == 1


def test_retired_pair_and_local_label_can_never_replace_the_current_pin(client):
    assert _receive(client).arrival
    with client.store.engine.begin() as conn:
        _friend(conn, replace(ROTATED, label=client.local_label))
    assert _receive(client, ROTATED).arrival
    with client.store.engine.begin() as conn:
        assert conn.scalar(select(mail_addresses.c.instance_id).filter_by(label=client.local_label)) == client.binding.local_instance_id
        _friend(conn, BOB)
    assert _receive(client) == Decision("refused", "unreadable")
    with pytest.raises(MailError, match="key_changed"):
        client.queue("ses_alice", BOB, "bob", "", "body")
    assert len(client.store.log()) == 2


@pytest.mark.parametrize("boundary", ["activation", "prepare", "attempting"])
def test_legacy_material_never_becomes_a_submission_or_a_timeout(client, boundary):
    for missing in ("request", "receipt"):
        for attempted in (False, True):
            key = client.queue("ses_alice", BOB, "bob", "", "letter").letter_id
            assert client.save_seal(key, BOB, b"sealed")
            if attempted:
                assert client.attempting(key, b"sealed")
            with client.store.engine.begin() as conn:
                conn.execute(mail_outbox.update().filter_by(letter_id=key).values({missing: None}))
            if boundary == "activation":
                client.remember_address("epoch")
            elif boundary == "prepare":
                assert client.prepare(key, BOB) is None
            else:
                assert client.attempting(key, b"sealed") is None
            assert client.status(key).reason == ("not_confirmed" if attempted else "failed")
