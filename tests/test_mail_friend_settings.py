"""PERMISSIONS-013: local entry IDs, proposal authority and the direct-owner API."""
from argparse import Namespace
from dataclasses import replace
import json

import pytest
from sqlalchemy import event, select

from config.v2_config import V2Config
from core import inbox_events, mail_lines, mail_names
from core.handlers.mail import execute_mail
from core.mail_friends import Friends
from core.runtime_work import RuntimeWorkLane, _EVENT_LANES
from storage import models
from tests.test_mail_exchange import homes as homes
from tests.test_mail_friends import _ask, _next, _only, _rows, _two
from tests.test_member_management_parity import management_http  # noqa: F401
from tests.ui_server_test_helpers import csrf_headers
from vibe import internal_client, ui_server
from vibe.authorization import AuthorizationContext, can_receive_workbench_event, instance_owner_context
from vibe.mail_friends import request_friends

ROOT = "/api/mail/friends"
VERBS = ("add", "answer", "withdraw", "again", "remove", "block", "unblock")


def _api(homes, name, action="list", status=200, **kwargs):
    engine = homes.use(name).engine
    value, code = request_friends(lambda: engine, instance_owner_context(), action, kwargs)
    assert code == status, value
    return value


def _propose(homes, address="bob@two", note="a reason", session="ses_alice", **extra):
    args = Namespace(mail_command="propose", address=address, note=note, **extra)
    return execute_mail(homes.use("One").engine, session, args)


def _pause(book):
    with book.store.engine.begin() as conn:
        conn.execute(models.state_meta.delete().filter_by(key="letters.preview"))


def _lines(book, bot):
    with book.store.engine.connect() as conn:
        c = models.mail_friend_work
        return [json.loads(line) for line in conn.scalars(select(c.c.payload_json).filter_by(
            backend_origin="", local_instance_id=bot, kind="notice").order_by(c.c.due_at))]


def test_direct_owner_only_release_guard_and_no_store_on_both_reads_and_all_writes(management_http, monkeypatch):
    for role, source in (("viewer", None), ("member", None), ("owner", "organization_group")):
        call = management_http(role, access_source=source)
        for path in (ROOT, ROOT + "/count"):
            assert call("GET", path).status_code == 403
        for verb in VERBS:
            assert call("POST", ROOT + "/" + verb, payload={}).status_code == 403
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
    monkeypatch.setattr(mail_names, "LETTERS_RELEASED", True)
    assert client.get(ROOT + "/count").get_json() == {"waiting": 0}
    assert client.get(ROOT).get_json() == dict(cannot_check=False, friends=[], requests=[], proposals=[], sent=[], blocked=[])
    for data, error in [({"address": "x"}, "invalid_address"), ({"address": "bob@two", "note": "n\nx"}, "invalid_request"),
                        ({"address": "bob@two", "confirmed": 1}, "invalid_request"),
                        ({"address": "bob@two", "note": "x" * 101}, "invalid_request")]:
        response = client.request("POST", ROOT + "/add", headers=headers, json=data)
        assert response.status_code == 422 and response.get_json() == {"error": error}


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
    assert proposal == dict(id=proposal["id"], bot="alice", session="ses_alice", address="bob@two",
                            reason="a reason", at=homes.relay.now.isoformat())
    assert not one.current().dirty and not _rows(one, "request")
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


def test_owner_approval_and_promotion_notify_once_then_private_block_and_explicit_readd(homes, monkeypatch):
    one, two = _two(homes)
    events = []
    monkeypatch.setattr(inbox_events, "is_controller_process", lambda: False)
    monkeypatch.setattr(internal_client, "publish_event_sync", lambda topic, data, **kw: events.append((topic, data)))
    assert _propose(homes)["ok"]
    proposal, = _api(homes, "One")["proposals"]
    sent = _api(homes, "One", "answer", id=proposal["id"], answer="agree")
    assert sent == dict(id=sent["id"], address="bob@two", avibe="two", by=dict(kind="bot", bot="alice"),
                        at=homes.relay.now.isoformat(), note="a reason", state="waiting")
    assert proposal["id"] != sent["id"] != _only(one).request
    assert _api(homes, "One")["sent"] == [sent] and not _api(homes, "One")["proposals"]
    assert not _lines(one, "alice")
    _next(homes, "One")
    _next(homes, "Two")
    req, = _api(homes, "Two")["requests"]
    assert req["id"] != _only(one).request and req["address"] == "alice@one" and req["wants"] == "bob"
    assert req["note"] == "a reason" and req["warning"] is None and req["key_changed_on"] is None
    assert _api(homes, "Two", "count") == {"waiting": 1}
    friend = _api(homes, "Two", "answer", id=req["id"], answer="agree")
    assert friend["added_by"] == dict(kind="owner", bot=None) and friend["name"] is None
    assert friend["state"] == "friend" and friend["id"] != req["id"]
    assert _lines(two, "bob") == ["New friend: alice@one. You can write to each other."]
    _next(homes, "Two")
    _next(homes, "One")
    assert _lines(one, "alice") == ["New friend: bob@two. You can write to each other."]
    assert _api(homes, "One", "withdraw", 409, id=sent["id"]) == {"error": "changed"}
    assert len(events) == 5
    topic = "mail.friends.updated"
    assert all(name == topic and set(data) == {"_event_id"} for name, data in events)
    assert set(_EVENT_LANES[topic]) == {RuntimeWorkLane.MAIL_EXCHANGE, RuntimeWorkLane.MAIL_NOTICES}
    assert can_receive_workbench_event(instance_owner_context(), topic)
    assert not can_receive_workbench_event(AuthorizationContext(is_remote=True, instance_role="member"), topic)
    calls = homes.relay.calls.copy()
    assert _api(homes, "Two", "block", id=friend["id"]) == {}
    block, = _api(homes, "Two")["blocked"]
    assert block["address"] == "alice@one" and block["id"] != friend["id"]
    assert not _api(homes, "Two")["friends"] and homes.relay.calls == calls
    assert _api(homes, "Two", "add", address="alice@one")["state"] == "waiting"
    assert not _api(homes, "Two")["blocked"]


def test_unanswered_resend_by_number_and_local_withdrawal(homes):
    one, _ = _two(homes)
    _propose(homes)
    proposal, = _api(homes, "One")["proposals"]
    sent = _api(homes, "One", "answer", id=proposal["id"], answer="agree")
    assert _api(homes, "One", "again", 409, id=sent["id"]) == {"error": "changed"}
    homes.relay.advance(30 * 86400)
    one.expire()
    assert _lines(one, "alice") == ["bob@two has not answered the request."]
    expired, = _api(homes, "One")["sent"]
    assert expired["state"] == "no_answer" and expired["id"] != sent["id"]
    homes.relay.keys["Two"] = replace(homes.relay.keys["Two"], label="renamed")
    again = _api(homes, "One", "again", id=expired["id"])
    assert again["state"] == "waiting" and again["address"] == "bob@renamed" and again["by"] == sent["by"]
    calls = homes.relay.calls.copy()
    assert _api(homes, "One", "withdraw", id=again["id"]) == {}
    assert not _api(homes, "One")["sent"] and homes.relay.calls == calls


def test_request_block_and_unblock_are_local_and_never_make_a_friend(homes):
    _, two, entry = _ask(homes)
    calls = homes.relay.calls.copy()
    assert _api(homes, "Two", "answer", id=entry, answer="block") == {}
    blocked, = _api(homes, "Two")["blocked"]
    assert blocked["address"] == "alice@one" and not _rows(two, "yes")
    assert _api(homes, "Two", "unblock", id=blocked["id"]) == {}
    assert not _api(homes, "Two")["friends"] and homes.relay.calls == calls
    assert _api(homes, "Two", "unblock", 409, id=blocked["id"]) == {"error": "changed"}


def test_original_alias_wins_before_lookup_and_warns_on_request(homes):
    one, two = _two(homes)
    peer = replace(homes.relay.keys["One"], instance_id="First")
    two.add(peer, "desk")
    with two.store.engine.begin() as conn:
        conn.execute(models.mail_friends.update().filter_by(instance_id="First").values(state="friend", label="prior"))
    calls = homes.relay.calls.copy()
    assert _api(homes, "Two", "add", 409, address="alice@one")["error"] == "already_friend"
    assert calls == homes.relay.calls
    one.add(homes.relay.keys["Two"], "bob", proposer="alice")
    _next(homes, "One")
    _next(homes, "Two")
    incoming, = _api(homes, "Two")["requests"]
    assert incoming["warning"] == dict(kind="other_avibe", friend="desk@prior")
    assert _api(homes, "Two", "answer", id=incoming["id"], answer="dismiss") == {}
    assert not _api(homes, "Two")["requests"] and not _lines(two, "bob")


def test_release_removed_during_directory_call_cannot_create_a_friend_or_publish(homes, monkeypatch):
    one, _ = _two(homes)
    events = []
    monkeypatch.setattr(inbox_events, "publish_mail_friends_updated", lambda: events.append(1))
    homes.relay.after["lookup"] = lambda: _pause(one)
    assert _api(homes, "One", "add", 409, address="bob@two") == {"error": "not_offered"}
    assert _api(homes, "One") == _api(homes, "One", "count") == dict(available=False, reason="not_offered")
    assert not _rows(one, "request") and not events


def test_rollback_never_announces_a_friend_or_leaves_a_line(homes, monkeypatch):
    _, two, entry = _ask(homes)
    events = []
    monkeypatch.setattr(inbox_events, "publish_mail_friends_updated", lambda: events.append(1))
    original = mail_lines.enqueue

    def interrupted(*args):
        original(*args)
        raise RuntimeError("interrupted")

    monkeypatch.setattr(mail_lines, "enqueue", interrupted)
    with pytest.raises(RuntimeError, match="interrupted"):
        _api(homes, "Two", "answer", id=entry, answer="agree")
    assert not events and not _lines(two, "bob")
    assert _api(homes, "Two", "count")["waiting"] == 1 and not _api(homes, "Two")["friends"]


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
            boxes = mail_names.list_mailboxes(conn)
    finally:
        event.remove(engine, "before_cursor_execute", capture)
    count, used = plans
    assert any("SEARCH mail_friend_work" in s and "ix_mail_friend_work_due" in s for s in count), count
    assert any("SEARCH mail_letters" in s and "to_bot=" in s for s in used), used
    assert not any("SCAN mail_" in s for s in count + used)
    counts = {name["name"]: name["used"] for bot in boxes for name in bot["names"]}
    assert counts["bob"] == 1 and counts["alice"] == 0
