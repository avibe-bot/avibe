"""PERMISSIONS-013: local entry IDs, proposal authority and the direct-owner API."""
from argparse import Namespace
from dataclasses import replace
from datetime import datetime
from math import nextafter
from time import monotonic
import json

import pytest
from sqlalchemy import event, select

from config.v2_config import V2Config
from core import inbox_events, mail_lines, mail_names
from core.handlers.mail import execute_mail
from core.mail_friends import Friends
from core.runtime_work import RuntimeWorkLane, _EVENT_LANES
from storage import models
from storage.db import get_cached_sqlite_engine
from tests.mail_relay_double import stopped
from tests.test_mail_exchange import homes as homes
from tests.test_mail_friends import _ask, _came, _next, _only, _request, _rows, _two, older_asks
from tests.test_member_management_parity import management_http  # noqa: F401
from tests.ui_server_test_helpers import csrf_headers
from vibe import internal_client, ui_server
from vibe.authorization import AuthorizationContext, can_receive_workbench_event, instance_owner_context
from vibe.mail_friends import request_friends

ROOT = "/api/mail/friends"
VERBS = ("add", "answer", "remove", "edit", "find", "block", "unblock", "own", "report")


def _api(homes, home, action="list", status=200, **kwargs):
    engine = homes.use(home).engine
    value, code = request_friends(lambda: engine, instance_owner_context(), action, kwargs)
    assert code == status, value
    return value


def _propose(homes, address="bob@two", note="a reason", session="ses_alice", **extra):
    args = Namespace(mail_command="propose", address=address, note=note, **extra)
    return execute_mail(homes.use("One").engine, session, args)


def _pause(book):
    with book.store.engine.begin() as conn:
        conn.execute(models.state_meta.update().filter_by(key="letters.preview").values(value_json="false"))


def _lines(book, bot):
    with book.store.engine.connect() as conn:
        c = models.mail_friend_work
        return [json.loads(line) for line in conn.scalars(select(c.c.payload_json).filter_by(
            backend_origin="", local_instance_id=bot, kind="notice").order_by(c.c.due_at))]


def test_only_who_manages_the_instance_release_guard_and_no_store_on_both_reads_and_all_writes(management_http, monkeypatch):
    # Viewer and delegated remote owner stay 403; a Member on an organization Avibe reaches the
    # organization not_offered guard (matching the owner on an organization Avibe).
    for role, source in (("viewer", None), ("owner", "organization_group")):
        call = management_http(role, access_source=source)
        for path in (ROOT, ROOT + "/count", "/api/mail/quiet", "/api/mail/quiet/letter?id=local",
                     "/api/mail/strangers", "/api/mail/strangers/stranger?id=local"):
            assert call("GET", path).status_code == 403
        assert call("POST", "/api/mail/quiet/hand_over", payload={"id": "local"}).status_code == 403
        for verb in VERBS:
            assert call("POST", ROOT + "/" + verb, payload={}).status_code == 403
    member = management_http("member")
    for path in (ROOT, ROOT + "/count", "/api/mail/quiet", "/api/mail/quiet/letter?id=local",
                 "/api/mail/strangers", "/api/mail/strangers/stranger?id=local"):
        assert member("GET", path).get_json().get("available") is not True, path
    assert member("POST", "/api/mail/quiet/hand_over", payload={"id": "local"}).status_code == 409
    for verb in VERBS:
        # POST /api/mail/friends/own stays Owner-only (OWNER_ONLY); other friend verbs reach not_offered (409).
        assert member("POST", ROOT + "/" + verb, payload={}).status_code == (403 if verb == "own" else 409)
    stopped(get_cached_sqlite_engine(), "letters.preview")
    client = ui_server.app.test_client()
    headers = csrf_headers(client)
    for path in (ROOT, ROOT + "/count"):
        response = client.get(path)
        assert response.status_code == 200 and response.get_json() == dict(available=False, reason="not_offered")
        assert response.headers["Cache-Control"] == "private, no-store"
        assert client.get(path + "?session=ses_main").status_code == 403
        assert client.request("GET", path, headers={"X-Avibe-Session-Id": "ses_main"}).status_code == 403
    for verb in VERBS:
        path = ROOT + "/" + verb
        response = client.request("POST", path, headers=headers, json={})
        assert response.status_code == 409 and response.get_json() == {"error": "not_offered"}
        assert client.request("POST", path, headers=headers, json={"session": "ses_main"}).status_code == 403
    config = V2Config.load()
    config.remote_access.vibe_cloud.instance_kind = "personal"
    config.save()
    stopped(get_cached_sqlite_engine(), "letters.strangers", "letters.outside")
    assert client.get(ROOT + "/count").get_json() == {"waiting": 0}
    assert client.get("/api/mail/quiet").get_json() == {"count": 0, "senders": []}
    assert client.get("/api/mail/quiet/letter?id=a&id=b").status_code == 403
    assert client.get("/api/mail/quiet/letter?id=missing").status_code == 409
    assert client.get("/api/mail/strangers").get_json() == {"available": False, "reason": "not_offered"}
    assert client.get("/api/mail/strangers/stranger?id=a&id=b").status_code == 403
    assert client.request("POST", "/api/mail/quiet/hand_over", headers=headers, json={"id": "missing"}).status_code == 409
    assert client.get(ROOT).get_json() == dict(cannot_check=False, friends=[], proposals=[], blocked=[])
    for data, error in [({"address": "x"}, "invalid_address"), ({"address": "bob@two", "name": "n\nx"}, "invalid_request"),
                        ({"address": "bob@two", "confirmed": 1}, "invalid_request"),
                        ({"address": "bob@two", "name": "x" * 65}, "invalid_request"), ({"address": "bob@two", "note": "a"}, "invalid_request")]:
        response = client.request("POST", ROOT + "/add", headers=headers, json=data)
        assert response.status_code == 422 and response.get_json() == {"error": error}


def test_a_contact_who_is_blocked_reads_the_same_as_before(homes):
    """What the page promises, "the other side is not told": his letter is taken, and he hears that it arrived."""
    homes.start()
    with homes.services["Two"].engine.begin() as conn:
        conn.execute(models.mail_friends.update().values(entry_id="entry", name="alice"))
    before = homes.send()
    homes.tick("Two"), homes.tick("One")
    assert _api(homes, "Two", "block", id="entry") == {}
    after = homes.send()
    homes.tick("Two"), homes.tick("One")
    assert homes.outcome("One", before.letter_id) == homes.outcome("One", after.letter_id) == "taken"
    assert _api(homes, "Two", "quiet")["count"] == 1


def test_proposal_is_local_bound_to_the_actual_bot_and_does_not_grant_mail(homes):
    one, _ = _two(homes)
    calls = homes.relay.calls.copy()
    for session in ("", "ses_disabled", "ses_missing"):
        assert _propose(homes, session=session)["code"] == "not_a_bot"
    assert _propose(homes, from_bot="bob")["code"] == "invalid_arguments"
    assert _propose(homes, address="bob@one")["code"] == "self"
    assert _propose(homes, address="main")["code"] == "invalid_address"
    assert _propose(homes, note="why\nnot")["code"] == "too_long"
    assert _propose(homes, note="x" * 101)["code"] == "too_long"
    assert _propose(homes, address="Bob@TWO.avibe.email") == dict(schema_version=1, ok=True, kind="mail.propose", to="bob@two")
    assert _propose(homes, address="else@two", session="ses_bob")["code"] == "already_asked"
    assert _api(homes, "One", "count") == {"waiting": 1}
    proposal, = _api(homes, "One")["proposals"]
    assert proposal == dict(id=proposal["id"], bot="alice", name="alice", session="ses_alice", address="bob@two",
                            reason="a reason", at=homes.relay.now.isoformat())
    assert not one.current().dirty
    for i in range(19):
        assert _propose(homes, address=f"desk@other{i}")["ok"]
    assert _propose(homes, address="desk@extra")["code"] == "limit"
    assert _api(homes, "One", "count") == {"waiting": 20} and homes.relay.calls == calls
    assert _api(homes, "One", "answer", id=proposal["id"], answer="decline") == {}
    assert _lines(one, "alice") == ["Your user did not add bob@two."] and not _lines(one, "bob")
    assert _api(homes, "One", "answer", 409, id=proposal["id"], answer="agree") == {"error": "changed"}
    homes.relay.advance(30 * 86400)
    assert _api(homes, "One", "count") == {"waiting": 0}
    Friends(homes.store("One")).expire()
    one.expire()
    assert len(_lines(one, "alice")) == 20 and homes.relay.calls == calls
    with one.store.engine.begin() as conn:
        mail_names.close_mailbox(conn, "alice", homes.relay.now)
    assert _propose(homes)["code"] == "no_own_mailbox"
    _pause(one)
    assert _propose(homes)["code"] == "mailbox_disabled"


def test_his_yes_to_a_proposal_adds_at_once_tells_the_partner_and_nobody_there(homes, monkeypatch):
    one, two = _two(homes)
    events = []
    monkeypatch.setattr(internal_client, "publish_event_sync", lambda topic, data, **kw: events.append((topic, data)))
    assert _propose(homes)["ok"]
    proposal, = _api(homes, "One")["proposals"]
    sends = homes.relay.calls["send"]
    friend = _api(homes, "One", "answer", id=proposal["id"], answer="agree")
    assert friend["added_by"] == dict(kind="bot", bot="alice", name="alice") and (friend["address"], friend["name"], friend["state"]) == ("bob@two", None, "friend")
    assert proposal["id"] != friend["id"] != _only(one).request
    listed, = _api(homes, "One")["friends"]
    assert (listed["id"], listed["added_by"]) == (friend["id"], friend["added_by"]) and not _api(homes, "One")["proposals"]
    assert _lines(one, "alice") == ["New in your user's contacts: bob@two."]
    for name in ("One", "Two"):
        _next(homes, name)
    assert homes.relay.calls["send"] == sends and not _api(homes, "Two")["friends"] and _api(homes, "Two", "count") == {"waiting": 0} and not two.store.log()
    topic = "mail.friends.updated"
    assert len(events) == 2 and all(name == topic and set(data) == {"_event_id"} for name, data in events)
    assert set(_EVENT_LANES[topic]) == {RuntimeWorkLane.MAIL_EXCHANGE, RuntimeWorkLane.MAIL_NOTICES, RuntimeWorkLane.MAIL_JUNK,
                                       RuntimeWorkLane.MAIL_FILES, RuntimeWorkLane.MAIL_FILES_UP, RuntimeWorkLane.MAIL_FILES_DOWN,
                                       RuntimeWorkLane.MAIL_SENDING}
    assert can_receive_workbench_event(instance_owner_context(), topic)
    assert can_receive_workbench_event(AuthorizationContext(is_remote=True, instance_role="member", subject="member-1", instance_access_source="email"), topic)
    assert not can_receive_workbench_event(AuthorizationContext(is_remote=True, instance_role="member"), topic)
    assert not can_receive_workbench_event(AuthorizationContext(is_remote=True, instance_role="viewer", subject="viewer-1", instance_access_source="email"), topic)
    assert not can_receive_workbench_event(AuthorizationContext(is_remote=True, instance_role="owner", subject="support-1", instance_access_source="organization_group"), topic)


def test_taken_out_and_added_again_it_has_his_name_and_remark(homes):
    _, two = _two(homes)
    friend = _api(homes, "Two", "add", address="alice@one")
    calls = homes.relay.calls.copy()
    edited = _api(homes, "Two", "edit", id=friend["id"], name="Mine", remark="private")
    assert edited["name"] == "Mine" and edited["remark"] == "private" and edited["named"]
    assert edited["id"] == friend["id"]
    assert _api(homes, "Two", "remove", id=friend["id"]) == {}
    ended = _only(two)
    assert ended.state == "ended" and not any((ended.request, ended.key_id, ended.seal_key, ended.sign_key, ended.label))
    assert not _api(homes, "Two")["friends"] and homes.relay.calls == calls
    homes.relay.advance(86400)
    added = _api(homes, "Two", "add", address="alice@one")
    assert (added["state"], added["named"], added["name"], added["remark"]) == ("friend", True, "Mine", "private")
    assert added["id"] != friend["id"]
    assert _api(homes, "Two", "remove", 409, id=friend["id"]) == {"error": "changed"}
    with two.store.engine.connect() as conn:
        assert conn.scalar(select(models.mail_pins.c.key_since)) == friend["key_since"]
    _api(homes, "Two", "remove", id=added["id"])
    homes.relay.advance(30 * 86400)
    two.expire()
    with two.store.engine.connect() as conn:
        assert not conn.scalar(select(models.mail_friends.c.instance_id))


def test_a_note_written_while_adding_is_the_note_of_the_card(homes):
    _two(homes)
    friend = _api(homes, "Two", "add", address="alice@one", name="Mine", remark="Release sign-off partner")
    assert (friend["name"], friend["remark"]) == ("Mine", "Release sign-off partner")
    _api(homes, "Two", "remove", id=friend["id"])
    assert _api(homes, "Two", "add", 422, address="alice@one", remark="x" * 201)["error"] == "invalid_request"
    friend = _api(homes, "Two", "add", address="alice@one", remark="x" * 200)  # What he writes now goes before what he had written then.
    assert (friend["name"], friend["remark"]) == ("Mine", "x" * 200)


def test_whoever_asked_with_an_older_version_is_blocked_from_its_letter(homes):
    _, two = _ask(homes)
    calls = homes.relay.calls.copy()
    letter, = _came(two)
    assert _api(homes, "Two", "block", id=letter.id) == {}
    blocked, = _api(homes, "Two")["blocked"]
    assert blocked["address"] == "alice@one" and not _rows(two, "yes")
    assert _api(homes, "Two", "unblock", id=blocked["id"]) == {}
    assert not _api(homes, "Two")["friends"] and homes.relay.calls == calls
    assert _api(homes, "Two", "unblock", 409, id=blocked["id"]) == {"error": "changed"}


def test_original_alias_wins_before_lookup(homes):
    _, two = _two(homes)
    peer = replace(homes.relay.keys["One"], instance_id="First")
    two.add(peer, "desk")
    with two.store.engine.begin() as conn:
        conn.execute(models.mail_friends.update().filter_by(instance_id="First").values(label="prior"))
    calls = homes.relay.calls.copy()
    assert _api(homes, "Two", "add", 409, address="alice@one")["error"] == "already_friend"
    assert calls == homes.relay.calls


def test_a_name_that_went_to_somebody_else_is_said_after_its_friend_was_removed(homes):
    _, two = _two(homes)
    first = replace(homes.relay.keys["One"], instance_id="First")
    two.add(first, "desk")
    old, = _api(homes, "Two")["friends"]
    assert _api(homes, "Two", "remove", id=old["id"]) == {}
    # Long after, when nothing else is left of that friendship.
    with two.store.engine.begin() as conn:
        conn.execute(models.mail_friends.delete())
    found = _api(homes, "Two", "find", address="alice@one")
    assert found["result"] == "found" and found["former"] is True
    # Adding it takes a second yes, and only then the name is this one's.
    assert _api(homes, "Two", "add", 409, address="alice@one") == {"error": "confirm", "other_avibe": "one"}
    assert not _api(homes, "Two")["friends"]
    added = _api(homes, "Two", "add", address="alice@one", confirmed=True)
    assert added["state"] == "friend"
    assert _api(homes, "Two", "remove", id=added["id"]) == {}
    assert "former" not in _api(homes, "Two", "find", address="alice@one")


def test_adding_gives_the_name_to_the_one_who_has_it_now(homes):
    from core.mail_friends import resolve

    _, two = _two(homes)
    first = replace(homes.relay.keys["One"], instance_id="First")
    two.add(first, "desk")
    two.remove("First", _request(two, "First"))
    friend = _api(homes, "Two", "add", address="alice@one", confirmed=True)
    with two.store.engine.connect() as conn:
        assert resolve(conn, two.binding, "one").instance_id == "One"  # A partner can write to it.
    assert _api(homes, "Two", "remove", id=friend["id"]) == {}
    # Now the first one is the stranger, and says so in turn.
    homes.relay.keys["One"] = first
    assert _api(homes, "Two", "add", 409, address="alice@one") == {"error": "confirm", "other_avibe": "one"}


def test_one_yes_answers_both_warnings_so_both_are_given(homes):
    _, two = _two(homes)
    peer = homes.relay.keys["One"]
    other = replace(peer, label="elsewhere", seal_key=homes.relay.keys["Two"].seal_key)
    two.add(other, "alice")  # Known by another name and another key.
    two.remove("One", _request(two, "One"))
    two.add(replace(peer, instance_id="First"), "desk")
    two.remove("First", _request(two, "First"))
    answer = _api(homes, "Two", "add", 409, address="alice@one")
    assert answer == {"error": "confirm", "other_avibe": "one", "key_changed_on": homes.relay.now.date().isoformat()}


def test_release_removed_during_directory_call_cannot_create_a_friend_or_publish(homes, monkeypatch):
    one, _ = _two(homes)
    events = []
    monkeypatch.setattr(inbox_events, "publish_mail_friends_updated", lambda: events.append(1))
    homes.relay.after["lookup"] = lambda: _pause(one)
    assert _api(homes, "One", "add", 409, address="bob@two") == {"error": "not_offered"}
    assert _api(homes, "One") == _api(homes, "One", "count") == dict(available=False, reason="not_offered")
    assert not events


def test_rollback_never_announces_a_friend_or_leaves_a_line(homes, monkeypatch):
    one, _ = _two(homes)
    _propose(homes)
    proposal, = _api(homes, "One")["proposals"]
    events = []
    monkeypatch.setattr(inbox_events, "publish_mail_friends_updated", lambda: events.append(1))
    original = mail_lines.enqueue

    def interrupted(*args, **kwargs):
        original(*args, **kwargs)
        raise RuntimeError("interrupted")

    monkeypatch.setattr(mail_lines, "enqueue", interrupted)
    with pytest.raises(RuntimeError, match="interrupted"):
        _api(homes, "One", "answer", id=proposal["id"], answer="agree")
    assert not events and not _lines(one, "alice")
    assert _api(homes, "One", "count")["waiting"] == 1 and not _api(homes, "One")["friends"]


def test_count_and_used_are_two_bounded_indexed_reads_not_one_per_name(homes):
    homes.start()
    for _ in range(2):
        homes.send()
        _next(homes, "Two")
    engine = homes.use("Two").engine
    plans = []

    def capture(conn, cursor, sql, args, *rest):
        if sql.startswith("SELECT") and ("mail_friend_work" in sql or "mail_letters" in sql):
            plans.append([r[3] for r in cursor.connection.execute("EXPLAIN QUERY PLAN " + sql, args)])

    event.listen(engine, "before_cursor_execute", capture)
    try:
        assert _api(homes, "Two", "count") == {"waiting": 0}
        with engine.connect() as conn:
            boxes = mail_names.list_mailboxes(conn, "https://backend.test", "Two")
    finally:
        event.remove(engine, "before_cursor_execute", capture)
    count, sent, used = plans
    assert any("SEARCH mail_outbox" in s for s in sent), sent
    assert any("SEARCH mail_friend_work" in s and "ix_mail_friend_work_due" in s for s in count), count
    assert any("SEARCH mail_letters" in s and "to_bot=" in s for s in used), used
    assert not any("SCAN mail_" in s for s in count + used)
    counts = {name["name"]: name["used"] for bot in boxes for name in bot["names"]}
    assert counts["bob"] == 1 and counts["alice"] == 0
    plans.clear()
    event.listen(engine, "before_cursor_execute", capture)
    try:
        friend, = _api(homes, "Two")["friends"]
    finally:
        event.remove(engine, "before_cursor_execute", capture)
    late, history = [plan for plan in plans if any("mail_letters" in step for step in plan)]
    # Only open receipts for late counts, and only the letters of this pairing for history.
    assert all(any(f"SEARCH {table}" in s for s in late) for table in ("mail_outbox", "mail_letters"))
    assert all(any(f"SEARCH {table}" in s for s in history) for table in ("mail_letters", "mail_peer_refs", "mail_outbox"))
    assert not any("SCAN mail_" in s for s in late + history)
    assert friend["with"] == [dict(bot="bob", name="bob", letters=2, last=friend["last"])] and friend["last"]


def test_preview_bound_to_the_avibe_not_the_mailbox_and_add_reuses_only_a_recent_lookup(homes, monkeypatch):
    from vibe import mail_friends

    one, _ = _two(homes)
    from types import SimpleNamespace
    from core import mail_relay

    # The relay compares the lookup deadline to its own clock. Keep the two
    # on one time base without patching the process-wide clock.
    clock = [1000.0]
    monkeypatch.setattr(mail_friends, "monotonic", lambda: clock[0])
    monkeypatch.setattr(mail_relay, "time", SimpleNamespace(monotonic=mail_friends.monotonic))
    server = homes.relay
    before = server.calls["lookup"]
    assert _api(homes, "One", "find", address="bob@one") == {"result": "self"}
    assert _api(homes, "One", "find", address="absent@two") == dict(result="found", avibe="two", same_owner=None)
    clock[0] = 1059.0
    assert _api(homes, "One", "find", address="bob@two")["result"] == "found"
    assert server.calls["lookup"] == before + 1
    clock[0] = 1061.0
    server.override["lookup"] = 200, dict(**vars(server.keys["Two"]), same_owner=False)
    assert _api(homes, "One", "find", address="desk@two")["same_owner"] is False
    sent = _api(homes, "One", "add", address="bob@two", name="Mine")
    assert sent["named"] and sent["name"] == "Mine" and _only(one).same_owner is False
    assert _api(homes, "One", "find", address="desk@two") == dict(result="found", avibe="two", same_owner=False)  # Another one there.
    assert _api(homes, "One", "find", address="bob@two") == dict(result="known", kind="friend", id=sent["id"], name="Mine")
    assert server.calls["lookup"] == before + 2
    assert _api(homes, "One", "edit", 422, id=sent["id"], remark="a" * 201) == {"error": "invalid_request"}
    assert _api(homes, "One", "edit", id=sent["id"], name="")["name"] is None


def test_no_letters_at_avibe_bot_is_not_an_avibe_nobody_has(homes):
    _two(homes)
    server = homes.relay
    server.override["lookup"] = 404, {"error": "not_found"}  # Off there, or not for this Avibe or version.
    for action in ("find", "add"):
        assert _api(homes, "One", action, 503, address="bob@two") == {"error": "later"}
    server.override["lookup"] = 404, {"error": "no_mailbox"}
    assert _api(homes, "One", "find", 409, address="bob@two") == {"error": "unknown_avibe"}


def test_owner_preview_budget_cannot_spend_a_letter_bucket_and_rejects_non_boolean_claim(homes, monkeypatch):
    from vibe import mail_friends

    _two(homes)
    # Adding 60 crosses a precision boundary and rounds up before subtraction.
    now = nextafter(2**32 - 30, 0)
    monkeypatch.setattr(mail_friends, "monotonic", lambda: now)
    server = homes.relay
    server.override["lookup"] = 200, dict(**vars(server.keys["Two"]), same_owner=1)
    assert _api(homes, "One", "find", 503, address="bob@two") == {"error": "later"}
    del server.override["lookup"]
    for i in range(19):
        assert _api(homes, "One", "find", 409, address=f"desk@missing{i}") == {"error": "unknown_avibe"}
    assert _api(homes, "One", "find", 409, address="bob@two") == {"error": "limit", "retry_after": 60}
    assert "lookup" not in homes.use("One").limits
    assert _api(homes, "One", "add", address="bob@two")["state"] == "friend"


def test_confirmation_supplies_display_name_once_and_private_name_wins(homes):
    one, two = _two(homes)
    with two.store.engine.begin() as conn:
        table = models.agents
        conn.execute(table.update().where(table.c.metadata_json.contains('"handle": "bob"')).values(
            metadata_json=json.dumps({"bot": {"handle": "bob", "display_name": "Bob Desk"}})))
    _api(homes, "One", "add", address="bob@two", name="My desk")
    older_asks(homes)
    _next(homes, "Two")
    _api(homes, "Two", "add", address="alice@one")
    _next(homes, "Two")
    _next(homes, "One")
    friend, = _api(homes, "One")["friends"]
    assert friend["name"] == "My desk" and _only(one).display_name == "Bob Desk"
    assert _api(homes, "One", "edit", id=friend["id"], name="")["name"] == "Bob Desk"
    assert not one.store.log()


def test_his_own_adding_settles_the_proposal_and_the_partner_hears_of_it_once(homes):
    one, _ = _two(homes)
    assert _propose(homes)["ok"]
    proposal, = _api(homes, "One")["proposals"]
    added = _api(homes, "One", "add", address="bob@two")
    assert added["added_by"]["kind"] == "owner"
    assert not _api(homes, "One")["proposals"] and _lines(one, "alice") == ["New in your user's contacts: bob@two."]
    assert _api(homes, "One", "answer", 409, id=proposal["id"], answer="decline") == {"error": "changed"}
    homes.relay.advance(30 * 86400)
    one.expire()
    assert _lines(one, "alice") == ["New in your user's contacts: bob@two."] and not _lines(one, "main")
    one.remove("Two", _only(one).request)
    assert not _lines(one, "alice")  # It has not read it yet, and it is not true any more.


def test_explicit_approval_can_reassign_a_retired_alias(homes):
    from core.mail_friends import resolve

    one, _ = _two(homes)
    former = replace(homes.relay.keys["Two"], instance_id="Former")
    one.add(former, "desk")
    one.remove(former.instance_id, _request(one, "Former"))
    assert _propose(homes)["ok"]
    proposal, = _api(homes, "One")["proposals"]
    answer = dict(id=proposal["id"], answer="agree")
    assert _api(homes, "One", "answer", 409, **answer) == {"error": "confirm", "other_avibe": "two"}
    _api(homes, "One", "answer", **answer, confirmed=True)
    with one.store.engine.connect() as conn:
        assert resolve(conn, one.binding, "two").instance_id == "Two"


def test_web_lookup_slots_are_nonblocking_separate_from_ring_and_deadline_bound(homes, monkeypatch):
    from core import mail_relay
    from vibe import mail_friends

    _two(homes)
    seen = []
    connect = mail_relay._connection

    def observe(origin, deadline, stop, **kwargs):
        seen.append((deadline - monotonic(), kwargs.get("slots")))
        return connect(origin, deadline, stop, **kwargs)

    monkeypatch.setattr(mail_relay, "_connection", observe)
    with mail_relay._CONNECTING, mail_friends._lookups:
        with mail_friends._lookups:
            for action in ("find", "add"):
                assert _api(homes, "One", action, 503, address="bob@two") == {"error": "later"}
            assert not seen
        assert _api(homes, "One", "find", address="bob@two")["result"] == "found"
    (seconds, slots), = seen
    assert 0 < seconds <= 5 and slots is not mail_relay._CONNECTING
    with slots, slots:
        # The ordinary resolver used to fetch the ring key is still free.
        conn, _ = connect("https://backend.test", monotonic() + 5, mail_relay.RelayStop())
        conn.close()


def test_history_outside_config_lock_and_writes_commit_before_publication(homes, monkeypatch):
    from contextlib import contextmanager
    from vibe import mail_friends, mailboxes

    _, two = _two(homes)
    two.add(homes.relay.keys["One"], "alice")
    engine = homes.use("Two").engine
    held, log, checkouts = False, [], set()

    @contextmanager
    def lock():
        nonlocal held
        assert not held and not checkouts
        held = True
        try:
            yield
        finally:
            held = False

    def checkout(db, *args):
        checkouts.add(id(db))

    def checkin(db, *args):
        checkouts.remove(id(db))

    def sql(conn, cursor, statement, *args):
        if "mail_letters" in statement:
            log.append(("history", held))

    def commit(conn):
        log.append(("commit", held))

    for module in (mail_friends, mailboxes):
        monkeypatch.setattr(module, "config_file_lock", lock)
    monkeypatch.setattr(inbox_events, "publish_mail_friends_updated", lambda: log.append(("event", held)))
    event.listen(engine, "before_cursor_execute", sql)
    event.listen(engine, "commit", commit)
    event.listen(engine, "checkout", checkout)
    event.listen(engine, "checkin", checkin)
    try:
        friend, = _api(homes, "Two")["friends"]
        assert ("history", False) in log and ("history", True) not in log
        log.clear()
        mailboxes.request_mailbox(lambda: engine, instance_owner_context(), "list", {})
        assert ("history", False) in log and ("history", True) not in log
        log.clear()
        _api(homes, "Two", "edit", id=friend["id"], name="Desk")
        assert log[-2:] == [("commit", True), ("event", False)] and ("history", True) not in log
    finally:
        event.remove(engine, "before_cursor_execute", sql)
        event.remove(engine, "commit", commit)
        event.remove(engine, "checkout", checkout)
        event.remove(engine, "checkin", checkin)


def test_friend_event_bypasses_the_exchange_deadline(homes, monkeypatch):
    from unittest.mock import Mock
    from core import mail_exchange_work
    from core.runtime_work import RuntimeWorkSupervisor

    supervisor = RuntimeWorkSupervisor()
    work = mail_exchange_work.ExchangeWork(homes.use("One").engine, supervisor)
    supervisor.register(RuntimeWorkLane.MAIL_EXCHANGE, work)
    supervisor._active = True
    supervisor._loop = Mock()
    supervisor._loop.is_closed.return_value = False
    supervisor._loop.call_soon_threadsafe.side_effect = lambda fn, *args: fn(*args)
    monkeypatch.setattr(mail_exchange_work, "_links", lambda: None)
    work.service = Mock(lane_busy=False)
    work.service.friends_dirty.return_value = True
    work.service.tick.return_value = 30
    work._due = homes.elapsed + 30
    work._tick()
    work.service.tick.assert_not_called()
    supervisor._on_bus_event("mail.friends.updated", {})
    work._tick()
    work.service.tick.assert_called_once_with(wake=True, links_back=False)


def test_owner_edit_reserves_only_when_released(homes, monkeypatch):
    from vibe import mailboxes

    one, _ = _two(homes)
    engine = one.store.engine
    reservations = []
    reserve = mailboxes.reserve_write_lock

    def counted(conn):
        reservations.append(True)
        reserve(conn)

    monkeypatch.setattr(mailboxes, "reserve_write_lock", counted)
    homes.use("One")
    _pause(one)
    with pytest.raises(mail_names.Refused) as exc:
        with mailboxes.owner_access(engine, instance_owner_context(), write=True):
            pytest.fail("disabled edit admitted")
    assert exc.value.body["error"] == "not_offered" and not reservations
    stopped(engine)
    with mailboxes.owner_access(engine, instance_owner_context(), write=True):
        assert len(reservations) == 1


def test_card_identity_survives_a_name_and_stopped_key_recovery(homes):
    from core import mail, mail_friends

    one, _ = _two(homes)
    added = _api(homes, "One", "add", address="bob@two")
    uid, since = added["id"], added["since"]
    homes.relay.advance(86400)
    assert _api(homes, "One", "edit", id=uid, name="Desk")["id"] == uid
    saved = homes.relay.keys["Two"]
    other = homes.relay.keys["One"]
    for peer, state in ((replace(other, instance_id=saved.instance_id), "stopped"), (saved, "friend")):
        with one.store.engine.begin() as conn:
            prior = mail_friends._friend(conn, one.scope, saved.instance_id)
            mail_friends.observed(conn, one.binding, peer, prior, mail._now())
        row, = _api(homes, "One")["friends"]
        assert (row["id"], row["name"], row["state"], row["since"]) == (uid, "Desk", state, since)


def test_find_without_own_mailbox_reports_setup_not_an_outage(homes):
    _two(homes)
    homes.switch_off("One")
    before = homes.relay.calls.copy()
    assert _api(homes, "One", "find", 409, address="bob@two") == {"error": "no_own_mailbox"}
    assert homes.relay.calls == before


def test_contact_card_counts_only_late_undelivered_outgoing_letters(homes, monkeypatch):
    from datetime import timedelta
    from core import mail, mail_friend_settings
    from core.mail import Address
    from core.mail_exchange import Outcome

    monkeypatch.setattr(mail, "PAIR_HOURLY", 50)
    monkeypatch.setattr(mail, "SENDER_HOURLY", 50)

    homes.start()
    engine = homes.services["One"].engine
    with engine.begin() as conn:
        conn.execute(models.mail_friends.update().values(name="bob"))
    _api(homes, "One", "add", address="carol@two")

    def dealing(address="bob@two", bot="alice"):
        card = next(each for each in _api(homes, "One")["friends"] if each["address"] == address)
        return next(each for each in card["with"] if each["bot"] == bot)

    # 1. Accepted on avibe.bot (other computer off): not late at 9m, late at 10m, gone once taken,
    #    and receipt confirmation announces mail.friends.updated so an open card clears immediately.
    events = []
    monkeypatch.setattr(inbox_events, "publish_mail_friends_updated", lambda: events.append(1))
    first = homes.send("bob")
    homes.relay.advance(9 * 60)
    assert "late" not in dealing()
    homes.relay.advance(60)
    assert dealing()["late"] == 1
    events.clear()
    homes.tick("Two"), homes.tick("One")
    assert homes.outcome("One", first.letter_id) == "taken"
    assert events
    assert "late" not in dealing()

    # 2. All other receipt states, clock threshold, and contact/partner isolation.
    # Send every letter before rewriting receipts so later sends never drain earlier "waiting" rows back to "accepted".
    def send_accepted(to="bob", by="alice"):
        homes.relay.advance(2)
        sent = homes.use("One").send("ses_" + by, Address(to, "two"), "subject", "private message")
        assert sent.outcome == Outcome.ACCEPTED and sent.letter_id
        return sent.letter_id

    def set_receipt(letter_id, **values):
        with engine.begin() as conn:
            conn.execute(models.mail_outbox.update().filter_by(letter_id=letter_id).values(**values))

    late_waiting = send_accepted("bob")
    late_files = send_accepted("bob")
    late_held = send_accepted("bob")
    other_road_waiting = send_accepted("bob")
    pure_stranger_waiting = send_accepted("bob")
    fresh_waiting = send_accepted("bob")
    fresh_files = send_accepted("bob")
    asks_state = send_accepted("bob")
    asks_reason = send_accepted("bob")
    uncertain = send_accepted("bob")
    failed_refused = send_accepted("bob")
    failed_taken_back = send_accepted("bob")
    other_road_accepted = send_accepted("bob")
    expired_accepted = send_accepted("bob")
    to_carol = send_accepted("carol")
    from_bob = send_accepted("bob", by="bob")

    now = homes.relay.now
    late_at = (now - mail_friend_settings.LATE_AFTER - timedelta(minutes=1)).isoformat()
    fresh_at = (now - mail_friend_settings.LATE_AFTER + timedelta(minutes=1)).isoformat()
    expired_at = (now - timedelta(days=14, minutes=1)).isoformat()

    # Counted on bob@two for alice: late waiting, late files, late held, and late waiting on other_road (4 total).
    set_receipt(late_waiting, state="waiting", queued_at=late_at, waiting_since=late_at, attempted_at=None, accepted_at=None, reason=None)
    set_receipt(late_files, state="files", queued_at=late_at, waiting_since=late_at, attempted_at=None, accepted_at=None, reason=None)
    set_receipt(late_held, state="held", queued_at=late_at, waiting_since=late_at, attempted_at=None, accepted_at=None, reason=None)
    set_receipt(other_road_waiting, state="waiting", queued_at=late_at, waiting_since=late_at, attempted_at=None, accepted_at=None, reason=None, stranger=True)
    # Not counted: pure stranger waiting (stranger=True and NOT in_his_threads).
    set_receipt(pure_stranger_waiting, state="waiting", queued_at=late_at, waiting_since=late_at, attempted_at=None, accepted_at=None, reason=None, stranger=True)
    with engine.begin() as conn:
        row_id = conn.scalar(select(models.mail_outbox.c.row_id).filter_by(letter_id=pure_stranger_waiting))
        conn.execute(models.mail_peer_refs.delete().filter_by(row_id=row_id))
    # Not counted: fresh waiting & fresh files (< 10m).
    set_receipt(fresh_waiting, state="waiting", queued_at=fresh_at, waiting_since=fresh_at, attempted_at=None, accepted_at=None, reason=None)
    set_receipt(fresh_files, state="files", queued_at=fresh_at, waiting_since=fresh_at, attempted_at=None, accepted_at=None, reason=None)
    # Not counted: waits for user press on Send (state="asks" or reason="asks_*").
    set_receipt(asks_state, state="asks", queued_at=late_at, waiting_since=late_at, attempted_at=None, accepted_at=None, reason="asks_stranger")
    set_receipt(asks_reason, state="waiting", queued_at=late_at, waiting_since=late_at, attempted_at=None, accepted_at=None, reason="asks_stranger")
    # Not counted: tried and got no answer (uncertain — may already have arrived).
    set_receipt(uncertain, state="waiting", queued_at=late_at, waiting_since=late_at, attempted_at=late_at, accepted_at=None, reason=None)
    # Not counted: ended (refused, taken_back).
    set_receipt(failed_refused, state="failed", queued_at=late_at, waiting_since=late_at, attempted_at=None, accepted_at=None, reason="refused")
    set_receipt(failed_taken_back, state="failed", queued_at=late_at, waiting_since=late_at, attempted_at=None, accepted_at=None, reason="taken_back")
    # Not counted: stranger receipt accepted on relay (even when in_his_threads, arrival is never told) and expired accepted (>= 14d).
    set_receipt(other_road_accepted, state="accepted", queued_at=late_at, waiting_since=late_at, attempted_at=None, accepted_at=late_at, stranger=True)
    set_receipt(expired_accepted, state="accepted", queued_at=expired_at, waiting_since=expired_at, attempted_at=None, accepted_at=expired_at, stranger=None)
    # Another contact on the same Avibe (carol@two): must not leak onto bob@two.
    set_receipt(to_carol, state="waiting", queued_at=late_at, waiting_since=late_at, attempted_at=None, accepted_at=None, reason=None)
    # Another local partner (bob) writing to bob@two: counted on bob's row alone.
    set_receipt(from_bob, state="accepted", queued_at=late_at, waiting_since=late_at, attempted_at=None, accepted_at=late_at, stranger=None)

    assert dealing("bob@two", "alice")["late"] == 4
    assert dealing("bob@two", "bob")["late"] == 1
    assert dealing("carol@two", "alice")["late"] == 1

    # Once a tried letter is confirmed accepted by avibe.bot (and >10m old), it counts as late.
    homes.store("One").finish(uncertain)
    assert dealing("bob@two", "alice")["late"] == 5

    # 3. Query plan reads open receipts via outbox state/accepted indexes, never scanning mail_letters.
    book = Friends(homes.store("One"))
    with engine.connect() as conn:
        compiled = mail_friend_settings._late_query(book, ["Two"], mail._now()).compile(dialect=engine.dialect, compile_kwargs={"literal_binds": True})
        plan = "\n".join(str(row[-1]) for row in conn.exec_driver_sql(f"EXPLAIN QUERY PLAN {compiled}").all())
    assert "SEARCH mail_outbox USING INDEX" in plan
    assert "SCAN mail_outbox" not in plan
    assert "SCAN mail_letters" not in plan

    # 4. Legacy pre-12-24 friendships sum late counts cleanly and omit zero.
    summed = mail_friend_settings._whoever({
        ("Two", "bob"): [dict(bot="alice", name="Alice", letters=2, last="2026-12-31T10:00:00+00:00", late=1),
                         dict(bot="bob", name="Bob", letters=1, last="2026-12-31T09:00:00+00:00")],
        ("Two", "carol"): [dict(bot="alice", name="Alice", letters=3, last="2026-12-31T11:00:00+00:00", late=2)],
    }, "Two")
    assert summed == [
        dict(bot="alice", name="Alice", letters=5, last="2026-12-31T11:00:00+00:00", late=3),
        dict(bot="bob", name="Bob", letters=1, last="2026-12-31T09:00:00+00:00"),
    ]
