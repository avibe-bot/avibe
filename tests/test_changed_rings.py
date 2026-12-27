"""A message he had read says something else: it is a new message again. One he had not read only changes its words."""
import asyncio
import threading
import time
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from core import revision_events, web_push_notifications as push
from storage import message_quotes  # noqa: F401
from tests.test_partner_topic_talk import create, end, start, talk  # noqa: F401
from tests.test_partner_topics import management_http, partner  # noqa: F401
from tests.test_quotes_both_ways import _read, _say
from tests.test_room_revisions import _call
from tests.test_rooms import PERSON, here, page  # noqa: F401
from tests.two_rooms import begin, step

WORDS = ("One", "Two", "Three")
SENDS = push._send_to_enabled_subscriptions  # The fixtures put a list in its place.


@pytest.fixture
def rung(monkeypatch):
    """The wait is over when a test says so; what then goes to the phones."""
    waiting, sent, quiet = [], Mock(), []
    monkeypatch.setattr(push, "WEB_PUSH_NOTIFICATION_DELAY_SECONDS", 0)
    monkeypatch.setattr(push, "ring_again", lambda *what: waiting.append(what))
    monkeypatch.setattr(push, "new_words", lambda *what: quiet.append(what))
    monkeypatch.setattr(push, "_send_to_enabled_subscriptions", sent)

    def over():
        while waiting:
            push._ring_again(*waiting.pop(0), lambda: True)
        calls = [(call.args[0]["message_id"], call.args[0]["body"]) for call in sent.call_args_list]
        sent.reset_mock()
        return calls

    over.waiting, over.sent, over.told, over.quiet = waiting, sent, [], quiet
    monkeypatch.setattr(revision_events, "_emit", lambda name, data: over.told.append((name, data)))
    return over


async def _said(talk, room, rung, *, read=True):
    """He asks, the partner says three things and its Turn goes on. Their rows, as the page has them."""
    engine, owner, wakes = talk
    _say(owner, room, "How far are you?", "ask")
    turn = await begin(engine, wakes[-1], "turn_said")
    for words in WORDS:
        await step(engine, turn, words, address=room, words=words)
    if read:
        _open(owner, room)
    rung.sent.reset_mock()
    return [row for row in page(owner, room)["messages"] if row["author"] == "agent"]


def _open(owner, room):
    assert owner("POST", f"/api/sessions/{room}/mark-read", payload={}).status_code == 200


def _ref(row, room):
    return f"{'main' if room == PERSON else room}/{row['number']}"


def _texts(owner, room):
    return [row["text"] for row in page(owner, room)["messages"] if row["author"] == "agent"]


def _row(owner, room, mid):
    return next(row for row in page(owner, room)["messages"] if row["id"] == mid)


async def test_a_read_one_becomes_unread_then_goes_to_the_end_and_rings(talk, here, rung):  # noqa: F811
    engine, owner, _ = talk
    first, *_ = await _said(talk, here, rung)
    changed = _call(engine, _ref(first, here), "One, corrected")
    assert changed["ok"] and changed["unread"]
    assert _texts(owner, here) == ["One, corrected", "Two", "Three"] and not _row(owner, here, first["id"])["read_at"]
    assert ("inbox.unread.changed", {"session_id": here, "scope_id": None, "delta": 1}) in rung.told
    assert rung() == [(first["id"], "One, corrected")]

    moved = _row(owner, here, first["id"])
    assert _texts(owner, here) == ["Two", "Three", "One, corrected"]
    assert moved["number"] == first["number"] and moved["revision"] == 2 and moved["delivered_at"] > first["created_at"]
    assert [data["delivered_at"] for name, data in rung.told if name == "message.updated"] == [None, moved["delivered_at"]]
    versions = owner("GET", f"/api/sessions/{here}/messages/{first['id']}/versions").get_json()
    assert "One" in [version["text"] for version in versions["versions"]]
    # It is unread now, so the next change is only new words.
    assert "unread" not in _call(engine, _ref(first, here), "One, corrected twice") and not rung.waiting
    assert _texts(owner, here) == ["Two", "Three", "One, corrected twice"]


async def test_an_unread_one_changes_where_it_stands_and_is_silent(talk, here, rung):  # noqa: F811
    engine, owner, _ = talk
    first, *_ = await _said(talk, here, rung, read=False)
    assert "unread" not in _call(engine, _ref(first, here), "One, corrected")
    assert not rung.waiting and _texts(owner, here) == ["One, corrected", "Two", "Three"]
    assert [what[1:] for what in rung.quiet] == [(here, first["id"])]
    push._new_words(*rung.quiet[0], lambda: True)
    (sent,), kept = rung.sent.call_args.args, rung.sent.call_args.kwargs
    assert (sent["message_id"], sent["body"], sent["quiet"], kept) == (first["id"], "One, corrected", True, {"delay": 0.0})
    with engine.connect() as conn:
        rows = [row for row in page(owner, here)["messages"] if row["author"] == "agent"]
        assert [push._is_newest(conn, here, row["id"]) for row in rows] == [False, False, True]


@pytest.mark.parametrize("meanwhile", ["reads", "writes", "emoji", "withdrawn"])
async def test_what_happens_in_the_wait_leaves_it_where_it_stood(talk, here, rung, meanwhile):  # noqa: F811
    engine, owner, _ = talk
    first, *_ = await _said(talk, here, rung)
    assert _call(engine, _ref(first, here), "One, corrected")["unread"]
    if meanwhile == "reads":
        _open(owner, here)
    elif meanwhile == "writes":
        _say(owner, here, "And now?", "next")
    elif meanwhile == "emoji":
        assert owner("PUT", f"/api/sessions/{here}/messages/{first['id']}/reaction", payload={"emoji": "👍"}).status_code == 200
    else:
        assert _call(engine, _ref(first, here))["withdrawn"]
    assert rung() == []
    assert _row(owner, here, first["id"])["id"] == next(row["id"] for row in page(owner, here)["messages"] if row["author"] == "agent")


async def test_taking_a_read_one_back_rings_nobody(talk, here, rung):  # noqa: F811
    engine, owner, _ = talk
    first, *_ = await _said(talk, here, rung)
    assert _call(engine, _ref(first, here))["withdrawn"] and not rung.waiting
    assert _row(owner, here, first["id"])["withdrawn"]


async def test_every_word_since_his_last_may_be_changed_and_none_before(talk, here, rung):  # noqa: F811
    engine, owner, _ = talk
    rows = await _said(talk, here, rung)
    for row, words in zip(rows, ("1", "2", "3")):
        assert _call(engine, _ref(row, here), words)["ok"]
    assert _call(engine, _ref(rows[1], here), "2 again")["ok"]
    assert _texts(owner, here) == ["1", "2 again", "3"]
    _say(owner, here, "Thanks", "thanks")
    assert [_call(engine, _ref(row, here), "late")["code"] for row in rows] == ["frozen"] * 3


class Waits:
    """Each wait of the push begins as in life and is over when the test says so, however slow the machine is."""

    def __init__(self):
        self.all = []  # (thread, seconds, gate) in the order they began.

    def sleep(self, seconds):
        if seconds > 0:
            gate = threading.Event()
            self.all.append((threading.current_thread(), seconds, gate))
            assert gate.wait(60)

    @staticmethod
    async def until(test):
        for _ in range(1000):
            if test():
                return
            await asyncio.sleep(0.02)
        raise AssertionError("it did not come to that")

    async def begun(self, n):
        """The nth has begun, and none after it. How long it is to be."""
        await self.until(lambda: len(self.all) >= n)
        assert len(self.all) == n
        return self.all[n - 1][1]

    def end(self, n):
        self.all[n - 1][2].set()

    async def over(self, n):
        """What waited rings, or gives up, or waits again."""
        thread, so_far = self.all[n - 1][0], len(self.all)
        self.end(n)
        await self.until(lambda: not thread.is_alive() or any(each[0] is thread for each in self.all[so_far:]))


@pytest.fixture
def waits(monkeypatch):
    """Three seconds before it rings, an hour while it stands before somebody."""
    waits = Waits()
    waits.sent = sent = Mock()
    monkeypatch.setattr(push, "time", SimpleNamespace(monotonic=time.monotonic, sleep=waits.sleep))
    monkeypatch.setattr(push, "WEB_PUSH_NOTIFICATION_DELAY_SECONDS", 3.0)
    monkeypatch.setattr(push, "_ON_SCREEN_DELAY", 3600.0)
    monkeypatch.setattr(push, "_send_to_enabled_subscriptions", sent)
    monkeypatch.setattr(revision_events, "_emit", lambda *_: None)
    waits.rang = lambda: [(call.args[0]["body"], bool(call.args[0].get("quiet"))) for call in sent.call_args_list]
    yield waits
    left = [each for each in waits.all if not each[2].is_set()]
    for *_, gate in left:
        gate.set()
    assert not left and not push._changed_waiting


@pytest.fixture
def phone(talk, waits, monkeypatch):  # noqa: F811
    """One device, and what arrives there: (words, silent). The push itself is the real one."""
    from core import web_push
    from storage import web_push_service

    arrived = []

    def on(endpoint="https://push.example.test/local"):
        for name, value in (("_send_to_enabled_subscriptions", SENDS), ("may_dispatch", lambda *_: True), ("_metadata_user_keys", lambda _: ["local"])):
            monkeypatch.setattr(push, name, value)
        monkeypatch.setattr(web_push, "send_web_push", lambda *, payload, **_: arrived.append((payload["body"], bool(payload.get("quiet")))))
        with talk[0].begin() as conn:
            web_push_service.upsert_subscription(conn, user_key="local", payload={"endpoint": endpoint, "keys": {"p256dh": "key", "auth": "auth"}})
        return arrived

    return on


def _before_him(owner, room, mid):
    assert owner("POST", f"/api/sessions/{room}/mark-read", payload={"mark_read": False, "on_screen": [mid]}).status_code == 200


async def test_each_change_waits_for_itself_and_rings_once(talk, here, waits):  # noqa: F811
    """He reads a change within its wait, and the partner changes it again: that one has a wait of its own."""
    engine, owner, _ = talk
    first, *_ = await _said(talk, here, waits)
    for n in (1, 2, 3):
        assert _call(engine, _ref(first, here), f"Change {n}")["unread"]
        assert await waits.begun(n) == 3
        if n > 1:
            await waits.over(n - 1)  # The wait of the change before, which he has read.
        assert waits.rang() == []
        if n < 3:
            _open(owner, here)
    await waits.over(3)
    assert waits.rang() == [("Change 3", False)] and _texts(owner, here)[-1] == "Change 3"


async def test_what_is_changed_while_it_waits_to_ring_rings_with_the_last_words(talk, here, waits):  # noqa: F811
    engine, owner, _ = talk
    first, *_ = await _said(talk, here, waits)
    assert _call(engine, _ref(first, here), "Change 1")["unread"]
    for n in (2, 3):
        assert "unread" not in _call(engine, _ref(first, here), f"Change {n}")
    await waits.begun(1)
    await waits.over(1)
    assert waits.rang() == [("Change 3", False)]
    for n in (4, 5):
        _call(engine, _ref(first, here), f"Change {n}")
    await waits.begun(2)
    await waits.over(2)
    assert waits.rang() == [("Change 3", False), ("Change 5", True)]


async def test_each_change_that_stands_before_him_has_the_full_time(talk, here, waits):  # noqa: F811
    engine, owner, _ = talk
    first, *_ = await _said(talk, here, waits)
    for n in (1, 2, 3):
        assert _call(engine, _ref(first, here), f"Change {n}")["unread"]
        _before_him(owner, here, first["id"])
        await waits.begun(2 * n - 1)
        await waits.over(2 * n - 1)
        assert await waits.begun(2 * n) > 3000
        if n > 1:
            await waits.over(2 * n - 2)
        assert waits.rang() == [], n
        if n < 3:
            _open(owner, here)
    await waits.over(6)
    assert waits.rang() == [("Change 3", False)]


@pytest.mark.parametrize("order", [(0, 1), (1, 0)])
async def test_a_second_change_that_overtakes_the_first_does_not_take_its_ring(talk, here, waits, monkeypatch, order):  # noqa: F811
    """Two commands run side by side: both have changed it before the first one tells of it."""
    engine, owner, _ = talk
    first, *_ = await _said(talk, here, waits)
    publish, later = revision_events.publish, []
    monkeypatch.setattr(revision_events, "publish", lambda *what, **how: later.append((what, how)))
    assert _call(engine, _ref(first, here), "Change 1")["unread"] and "unread" not in _call(engine, _ref(first, here), "Change 2")
    monkeypatch.setattr(revision_events, "publish", publish)
    for n in order:
        publish(*later[n][0], **later[n][1])
    begun = 1 + order[0]  # New words that come first begin a wait, and give it up to the one that rings.
    await waits.begun(begun)
    for n in range(1, begun + 1):
        await waits.over(n)
    assert waits.rang() == [("Change 2", False)] and _texts(owner, here)[-1] == "Change 2"


@pytest.mark.parametrize("reads", [True, False])
async def test_one_that_stands_before_him_does_not_jump_away(talk, here, waits, reads):  # noqa: F811
    """The chat is open and he does not touch it: the page says so, and the push waits for a sign of life."""
    engine, owner, _ = talk
    first, *_ = await _said(talk, here, waits)
    assert _call(engine, _ref(first, here), "One, corrected")["unread"]
    _before_him(owner, here, first["id"])
    await waits.begun(1)
    await waits.over(1)
    await waits.begun(2)
    assert _texts(owner, here)[0] == "One, corrected" and waits.rang() == []
    if reads:
        _open(owner, here)
    await waits.over(2)
    assert waits.rang() == ([] if reads else [("One, corrected", False)])
    assert _texts(owner, here).index("One, corrected") == (0 if reads else 2)


async def test_a_change_before_him_does_not_put_off_the_ring_of_the_first(talk, here, waits, phone):  # noqa: F811
    """The wait counts from becoming unread. Once it has moved, words that came late in that wait do not start another."""
    engine, *_ = talk
    first, *_ = await _said(talk, here, waits)
    rang = phone()
    for n in (1, 2):
        _call(engine, _ref(first, here), f"Change {n}")
        with engine.begin() as conn:
            push.record_on_screen(conn, here, "local", [first["id"]])
        if n == 1:
            await waits.begun(1)
            await waits.over(1)
        await waits.begun(2)
        assert rang == []
    await waits.over(2)
    assert rang == [("Change 2", False)] and len(waits.all) == 2


async def test_a_word_from_before_topics_were_off_is_not_changed_because_a_new_one_came(talk, here, rung):  # noqa: F811
    engine, owner, _ = talk
    first, *_ = await _said(talk, here, rung)
    for enabled in (False, True):
        assert owner("PUT", "/api/settings/experimental/topic-list", payload={"enabled": enabled}).status_code == 200
    assert _call(engine, _ref(first, here), "late")["code"] == "superseded"
    await step(engine, "turn_said", "Four", address=here, words="Four")
    fourth = [row for row in page(owner, here)["messages"] if row["author"] == "agent"][-1]
    assert _call(engine, _ref(first, here), "late")["code"] == "superseded"
    assert _call(engine, _ref(fourth, here), "Four, corrected")["ok"]


async def test_what_it_forgot_in_a_reset_is_not_its_own_to_change(talk, here, rung):  # noqa: F811
    """A word it says there afterwards, asked from another chat, opens none of those before."""
    from storage.agent_transcript import SQLiteTranscriptStore

    engine, owner, wakes = talk
    first, *_ = await _said(talk, here, rung)
    assert end(engine, "turn_said")
    assert (await SQLiteTranscriptStore(engine).reset_conversation(PERSON, notice="Reset"))["changed"]
    _say(owner, create(owner, "main"), "Go on there", "go")
    await step(engine, await begin(engine, wakes[-1], "turn_after"), "new", address=here, words="Four")
    fourth = [row for row in page(owner, here)["messages"] if row["author"] == "agent"][-1]
    assert fourth["text"] == "Four" and _call(engine, _ref(first, here), "late")["code"] == "superseded"
    assert _call(engine, _ref(fourth, here), "Four, corrected")["ok"]


@pytest.mark.parametrize("between", ["word", "reset"])
async def test_a_return_to_a_point_leaves_it_what_it_knew_there(talk, rung, between):  # noqa: F811
    """In a topic what was said after the point stays, forgotten. A reset after the point is undone with it."""
    from core.handlers import restore_points as handler
    from storage import context_return, restore_points
    from storage.agent_transcript import SQLiteTranscriptStore

    engine, owner, wakes = talk
    there, other = create(owner, "main"), create(owner, "main")
    turns = iter(range(9))

    async def says(words, asked_in):
        n = next(turns)
        _say(owner, asked_in, f"Go on, {n}", f"go{n}")
        await step(engine, await begin(engine, wakes[-1], f"turn_{n}"), words, address=there, words=words)
        return n, [row for row in page(owner, there)["messages"] if row["author"] == "agent"][-1]

    n, known = await says("One", there)
    assert end(engine, f"turn_{n}")
    with engine.begin() as conn:
        restore_points.set_enabled(conn, True)
        point = restore_points.save(conn, PERSON, handler.capture(conn, PERSON), kind="manual", label=None)
    if between == "word":
        n, after = await says("Two", other)
        assert end(engine, f"turn_{n}")
    else:
        assert (await SQLiteTranscriptStore(engine).reset_conversation(PERSON, notice="Reset"))["changed"]
    context_return.switch(engine, PERSON, point, save_present=False)
    lines = [row["metadata"].get("event") for row in page(owner, there)["messages"] if row["author"] == "system"]
    assert lines == (["context_returned"] if between == "word" else [])
    _, new = await says("Three", other)
    if between == "word":
        assert _call(engine, _ref(after, there), "late")["code"] == "superseded"
    assert _call(engine, _ref(known, there), "One, corrected")["ok"] and _call(engine, _ref(new, there), "Three, corrected")["ok"]


@pytest.mark.parametrize("before_him", [False, True])
async def test_the_ring_of_the_first_time_does_not_ring_for_a_later_one(talk, here, waits, phone, before_him):  # noqa: F811
    """He reads a new message before it rings, and the partner changes it before that wait is over."""
    from storage import messages_service

    engine, owner, wakes = talk
    _say(owner, here, "How far are you?", "ask")
    await step(engine, await begin(engine, wakes[-1], "turn_said"), "One", address=here, words="One")
    row = next(row for row in page(owner, here)["messages"] if row["author"] == "agent")
    rang = phone()
    with engine.connect() as conn:
        card = messages_service.get_inbox_session(conn, here)
    first = asyncio.create_task(asyncio.to_thread(push._send_to_enabled_subscriptions, push._inbox_payload(row, card)))
    await waits.begun(1)
    if before_him:  # It stands before him and he does not move: that ring waits longer.
        with engine.begin() as conn:
            push.record_on_screen(conn, here, "local", [row["id"]])
        waits.end(1)
        assert await waits.begun(2) > 3000
    ring = len(waits.all)
    _open(owner, here)
    assert _call(engine, _ref(row, here), "One, corrected")["unread"]
    await waits.begun(ring + 1)
    waits.end(ring)
    assert not await first and rang == []
    await waits.over(ring + 1)
    assert rang == [("One, corrected", False)]


@pytest.mark.parametrize("endpoint, quiet", [("https://web.push.apple.com/made-up", 0), ("https://fcm.googleapis.com/fcm/send/made-up", 1)])
async def test_the_record_goes_on_saying_that_it_rang(talk, here, waits, phone, monkeypatch, endpoint, quiet):  # noqa: F811
    """New words follow the ring, and Apple's browser cannot take them silently: that is no failed delivery."""
    from storage import messages_service

    engine, *_ = talk
    first, *_ = await _said(talk, here, waits, read=False)
    monkeypatch.setattr(push, "_is_newest", lambda *_: True)
    sent = phone(endpoint)
    with engine.connect() as conn:
        card = messages_service.get_inbox_session(conn, here)
    ring = asyncio.create_task(asyncio.to_thread(push._send_to_enabled_subscriptions, push._inbox_payload(first, card)))
    await waits.begun(1)
    waits.end(1)
    assert await ring
    assert "unread" not in _call(engine, _ref(first, here), "One, corrected")
    await waits.begun(2)
    await waits.over(2)
    assert [silent for _, silent in sent] == [False] + [True] * quiet
    assert {each["disposition"] for each in push.recent_delivery_dispositions("local") if each["message_id"] == first["id"]} == {"sent"}


@pytest.mark.parametrize("newest", [True, False])
async def test_the_partner_hears_which_of_them_he_had_seen_older(talk, here, rung, newest):  # noqa: F811
    engine, owner, wakes = talk
    rows = await _said(talk, here, rung)
    held = [{"message_id": row["id"], "revision": 1} for row in rows]
    assert _call(engine, _ref(rows[0], here), "One, corrected")["ok"]
    assert end(engine, "turn_said")
    response = owner("POST", f"/api/sessions/{here}/messages", payload={
        "text": "All right", "metadata": {"client_message_id": "all", "held_revisions": [*held[:2], {"message_id": 7}, None],
                                          **({"held_revision": held[-1]} if newest else {})}})
    assert response.status_code in (200, 202), response.text
    told = [line for line in await asyncio.to_thread(_read, engine, [wakes[-1]]) if "revision" in line]
    assert len(told) == 1 and f"revision 1 of your message {rows[0]['number']} (\"One\"). Revision 2 is newer." in told[0]


def test_only_new_words_are_quiet_and_each_message_has_its_own_notification(monkeypatch):
    from core import web_push

    calls = []
    monkeypatch.setattr("pywebpush.webpush", lambda **kwargs: calls.append(kwargs))
    phone = {"endpoint": f"{web_push.NATIVE_PUSH_RELAY_ORIGIN}/api/push/apns/{'A' * 43}", "p256dh": "p", "auth": "a"}
    browser = {"endpoint": "https://fcm.googleapis.com/fcm/send/x", "p256dh": "p", "auth": "a"}
    keys = web_push._generate_vapid_keys()
    for subscription, payload in ((phone, {"message_id": "m1"}), (phone, {"message_id": "m1", "quiet": True}),
                                  (phone, {"message_id": "m2"}), (browser, {"message_id": "m1", "quiet": True})):
        web_push.send_web_push(subscription=subscription, payload=payload, vapid_keys=keys)
    first, again, other, web = (call["headers"] for call in calls)
    assert first["Topic"] == again["Topic"] != other["Topic"] and "m1" not in first["Topic"] and len(first["Topic"]) == 32
    assert "Urgency" not in first and again["Urgency"] == "very-low" and web == {}
    # A phone or a browser that is off keeps the one that rings, not the quiet one that came after it.
    assert [call["ttl"] == 0 for call in calls] == [False, True, False, True]


@pytest.mark.parametrize("endpoint, newest, takes", [
    ("https://fcm.googleapis.com/fcm/send/x", True, True), ("https://fcm.googleapis.com/fcm/send/x", False, False),
    ("https://web.push.apple.com/Qx", True, False), ("relay", False, True),
])
def test_who_can_take_new_words_without_a_sound(endpoint, newest, takes):
    from core import web_push

    endpoint = f"{web_push.NATIVE_PUSH_RELAY_ORIGIN}/api/push/apns/{'A' * 43}" if endpoint == "relay" else endpoint
    assert web_push.takes_quiet_words({"endpoint": endpoint}, newest) is takes


def _shows(owner, room):
    """What the page sends along for what it shows (``heldRevisionMetadata`` in ui/src/lib/messageRevision.ts)."""
    rows = page(owner, room)["messages"]
    since = rows[max((at for at, row in enumerate(rows) if row["author"] == "user"), default=-1) + 1:]
    newest = next((row for row in reversed(rows) if row["author"] == "agent"), None)
    held = [{"message_id": row["id"], "revision": row["revision"]} for row in since if row["author"] == "agent" and row.get("revision")]
    return {"held_revision": next((each for each in held if each["message_id"] == newest["id"]), None),
            "held_revisions": [each for each in held if each["message_id"] != newest["id"]]}


@pytest.mark.parametrize("answered", [True, False], ids=["the one he answers", "one above it"])
@pytest.mark.parametrize("changes, shown, k", [
    ((), 1, None),  # Never changed.
    (("a",), 2, None),  # He has the newest.
    (("a",), 1, 2),  # An older one, also when it changed in the second he sent.
    (("a", "b", "c"), 1, 4),  # Three times while he was away: one line, of the newest.
    (("a", "b", "c"), 4, None),
    ((None,), 1, 2),  # Taken back, and he still had the words.
    ((None,), 2, None),  # Taken back, and he saw that.
    (("a",), None, None),  # An App that does not say what it shows.
    (("a",), 7, None),  # Or says what never was.
])
@pytest.mark.parametrize("how", ["typed", "spoken"])
async def test_the_line_comes_only_when_his_device_showed_an_older_one(talk, here, rung, answered, changes, shown, k, how):  # noqa: F811
    """Decided by the numbers and never by a time. And it is said once: the next message brings no line."""
    engine, owner, wakes = talk
    rows = await _said(talk, here, rung)
    row = rows[-1 if answered else 0]
    shows = _shows(owner, here)
    for words in changes:
        assert _call(engine, _ref(row, here), *filter(None, (words,)))["ok"]
    for each in [shows["held_revision"], *shows["held_revisions"]]:
        if each["message_id"] == row["id"]:
            each["revision"] = shown
    if shown is None:
        shows = {}
    assert end(engine, "turn_said")

    async def told(key, sent):
        """He sends, and the partner takes it. The lines about versions it reads."""
        assert owner("POST", f"/api/sessions/{here}/messages", payload={"text": "All right", "metadata": {
            "client_message_id": key, **({"input": "voice"} if how == "spoken" else {}), **sent}}).status_code in (200, 202)
        lines = await asyncio.to_thread(_read, engine, [wakes[-1]])
        await begin(engine, wakes[-1], f"turn_{key}")
        assert end(engine, f"turn_{key}")
        return [line for line in lines if "evision" in line]

    first = await told("first", shows)
    assert len(first) == (1 if k else 0), first
    if k:
        assert f"revision {shown} of your message {row['number']} " in first[0] and f"evision {k}" in first[0] or f"(revision {k})" in first[0]
    assert await told("second", _shows(owner, here)) == []
