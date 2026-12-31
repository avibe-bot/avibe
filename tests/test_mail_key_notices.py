"""A friend's changed key stops the letters: the person hears of it, once."""
import asyncio
from dataclasses import asdict
from datetime import timedelta
import json
from types import SimpleNamespace

import pytest
from sqlalchemy import event, select

from core import mail, mail_friends, mail_key_notices, mail_pages, mail_quiet
from core.mail import MailError, MailStore
from core.mail_exchange import MailExchange
from core.mail_exchange_work import ExchangeWork
from core.mail_friends import Friends
from core.mail_peer import PeerMailStore
from storage import models
from storage.db import get_cached_sqlite_engine
from storage.agent_session_rows import WORKSPACE_NOTICE_SESSION_ID
from storage.importer import ensure_sqlite_state
from tests.test_mail_peer import BINDING, BOB, HOME, NOW, OTHER, ROTATED
from tests.test_mail_peer import client as client, clients as clients  # noqa: F401
from tests.test_mail_exchange import homes as homes  # noqa: F401
from tests.test_mail_friend_settings import _api, _propose
from tests.test_mail_friends import _ask, _came
from tests.test_mail_peer import _friend
from vibe.i18n import t


def _stop(store):
    with pytest.raises(MailError, match="key_changed"):
        store.queue("ses_alice", ROTATED, "bob", "", "a letter")


def _observe(store, peer):
    with store.store.engine.begin() as conn:
        friend = mail_friends._friend(conn, Friends(store).scope, peer.instance_id)
        mail_friends.observed(conn, store.binding, peer, friend, mail._now())


def test_the_debt_is_written_with_the_stop_and_goes_with_its_reason(client):
    engine = client.store.engine
    assert mail_key_notices.owed(engine, client.binding) is None
    _stop(client)
    owed = mail_key_notices.owed(engine, client.binding)
    assert BOB.label in owed.said["address"]
    with pytest.raises(MailError):  # Stopped already: nothing new to tell.
        client.queue("ses_alice", ROTATED, "bob", "", "another")
    assert mail_key_notices.owed(engine, client.binding) == owed
    _observe(client, BOB)  # The known key is back before anybody was told.
    assert mail_key_notices.owed(engine, client.binding) is None

    _stop(client)
    with engine.connect() as conn:
        friend = mail_friends._friend(conn, Friends(client).scope, BOB.instance_id)
    Friends(client).remove(BOB.instance_id, friend.request)
    assert mail_key_notices.owed(engine, client.binding) is None

    changed = mail_friends.replace(OTHER, seal_key="x9", sign_key="a9", key_id="k9")
    _observe(client, changed)
    assert mail_key_notices.owed(engine, client.binding)
    with engine.begin() as conn:
        conn.execute(models.mail_friends.update().filter_by(instance_id=OTHER.instance_id).values(entry_id="other"))
        mail_quiet.change(conn, Friends(client), "block", "other")
    assert mail_key_notices.owed(engine, client.binding) is None  # Blocked before the notice went out.
    with engine.begin() as conn:
        conn.execute(models.mail_friends.update().filter_by(instance_id=OTHER.instance_id).values(state="friend"))
    _observe(client, changed)
    assert mail_key_notices.owed(engine, client.binding) is None


def test_the_person_is_told_once_even_if_the_service_stops_in_between(monkeypatch, tmp_path):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    monkeypatch.setattr(mail, "_now", lambda: NOW + timedelta(days=1))
    ensure_sqlite_state()
    engine = get_cached_sqlite_engine()
    store = PeerMailStore(MailStore(engine), BINDING, HOME.label)
    with engine.begin() as conn:
        _friend(conn, BOB, BINDING)
    _observe(store, ROTATED)

    def translate(key, **values):
        return t(key, "zh", **values)

    def told():
        with engine.connect() as conn:
            return conn.scalars(select(models.messages.c.content_text).filter_by(
                session_id=WORKSPACE_NOTICE_SESSION_ID)).all()

    row = mail_key_notices.owed(engine, BINDING)
    assert mail_key_notices.owed(engine, mail_friends.replace(BINDING, local_instance_id="later pairing")) is None
    paid = mail_key_notices._paid
    monkeypatch.setattr(mail_key_notices, "_paid", lambda *args: (_ for _ in ()).throw(RuntimeError("stopped here")))
    asyncio.run(mail_key_notices.deliver(engine, row, translate))
    assert len(told()) == 1 and mail_key_notices.owed(engine, BINDING) == row
    monkeypatch.setattr(mail_key_notices, "_paid", paid)

    class Supervisor:
        notify_lane_after = staticmethod(lambda *args: None)

        async def run_sync(self, step):
            return step()

    work = ExchangeWork(engine, Supervisor(), translate)
    monkeypatch.setattr(work, "_tick", lambda: setattr(work, "_key_notice", mail_key_notices.owed(engine, BINDING)))
    asyncio.run(work.process(None))
    text, = told()
    assert mail_key_notices.owed(engine, BINDING) is work._key_notice is None
    assert f"{BOB.label} 换了钥匙。" in text and "就把这个地址再加一次。" in text and "「陌生人」" in text

    # The main partner goes by its name in his language, as long as nobody has given it another.
    now = mail._now()
    with engine.begin() as conn:
        mail_key_notices.tell(conn, asdict(BINDING), "day:main", "mail.notice.dayFull", "qa@harbor", now, name=None, count=60, until=now.isoformat())
    asyncio.run(work.process(None))
    assert told()[-1].startswith("歪比今天给 qa@harbor 写满了 60 封信，要到 ")


def test_a_round_neither_scans_for_the_debt_nor_fails_over_it(client, monkeypatch):
    engine = client.store.engine
    service = MailExchange(engine)
    assert service.key_notice() is None  # No round yet.
    service._scope = (SimpleNamespace(backend_origin=BINDING.backend_origin, instance_id=BINDING.local_instance_id),)
    _stop(client)
    assert service.key_notice().id
    plans = []

    def capture(conn, cursor, sql, args, *rest):
        plans.extend(r[3] for r in cursor.connection.execute("EXPLAIN QUERY PLAN " + sql, args))

    event.listen(engine, "before_cursor_execute", capture)
    try:
        mail_key_notices.owed(engine, BINDING)
    finally:
        event.remove(engine, "before_cursor_execute", capture)
    assert plans and all("ix_mail_friend_work_due" in step for step in plans), plans
    monkeypatch.setattr(mail_key_notices, "owed", lambda *args: (_ for _ in ()).throw(RuntimeError("database is locked")))
    assert service.key_notice() is None


def _letter(conn, instance, uid):
    conn.execute(models.mail_letters.insert().values(
        id=uid, message_id=uid, thread_id=uid, from_addr=f"vibey@{instance}.avibe.email", to_addr="main@alex.avibe.email", from_bot=f"vibey@{instance}", to_bot="main", subject="",
        date=mail._now().isoformat(), hops=0, size_bytes=1, content_type="text/plain", body="A word", headers_json="{}", route="incoming", verified="", created_at="now", peer_instance_id=instance, stranger="avibe"))


def _writes(engine, *who):
    """An Avibe that nobody here knows has written, as `mail_strangers` tells it."""
    now, made = mail._now(), []
    with engine.begin() as conn:
        for each in who:
            made.append(f"{each}-{now.isoformat()}")
            _letter(conn, each, made[-1])
            mail_key_notices.first(conn, asdict(BINDING), each, made[-1], f"vibey@{each}", now)
    return made[-1]


def _proposes(engine, *who, bot="desk", topic=None):
    now = mail._now()
    with engine.begin() as conn:
        for each in who:
            uid = mail_friends._put(conn, asdict(BINDING), "proposal", each, dict(bot=bot, address=f"vibey@{each}"), now, due=now + mail_friends.LIFETIME)
            mail_key_notices.proposed(conn, asdict(BINDING), each, uid, bot, f"vibey@{each}", topic, now)
    return uid


@pytest.fixture
def notices(monkeypatch, tmp_path):
    """What stands in his Inbox, in his words, and a clock."""
    ensure_sqlite_state()
    engine, at = get_cached_sqlite_engine(), SimpleNamespace(now=NOW, pushed=[], cards=[], taken=True)
    monkeypatch.setattr(mail, "_now", lambda: at.now)
    monkeypatch.setattr(mail_pages, "SINCE", "")

    async def card(engine, uid, bot, address, topic, translate):
        at.cards.append((uid, bot, address, topic))
        if bot == "gone":
            raise LookupError("a partner that was removed")
        return at.taken

    monkeypatch.setattr("core.mail_send_cards.propose", card)
    monkeypatch.setattr("core.web_push_notifications.push_first_letter", lambda text, letter, pending: at.pushed.append((text, letter, pending())))

    def told():
        while row := mail_key_notices.owed(engine, BINDING):
            asyncio.run(mail_key_notices.deliver(engine, row, lambda key, **values: t(key, at.language, **values)))
        with engine.connect() as conn:
            rows = conn.execute(select(models.messages.c.content_text, models.messages.c.metadata_json).filter_by(session_id=WORKSPACE_NOTICE_SESSION_ID).order_by(models.messages.c.created_at, models.messages.c.id)).all()
        at.data, seen = [json.loads(row.metadata_json) for row in rows], getattr(at, "seen", 0)
        at.seen, pushed, at.pushed = len(rows), at.pushed, []
        at.last = pushed
        assert all(waits for *_, waits in pushed)
        return [row.content_text for row in rows][seen:] + [text for text, *_ in pushed]

    def later(**time):
        at.now += timedelta(**time)

    at.language = "zh"
    return SimpleNamespace(engine=engine, told=told, later=later, at=at)


def test_the_first_letter_of_an_avibe_rings_once_for_good_and_leads_to_it(notices):
    """The owner, 12-29: whoever is not in Contacts writes in silence, only the first time he hears of it."""
    uid = _writes(notices.engine, "rk")
    assert notices.told() == ["vibey@rk 第一次写信给歪比。"]
    assert notices.at.last == [("vibey@rk 第一次写信给歪比。", uid, True)] and not notices.at.data  # No message among the notices of what went wrong.
    for days in (3, 400):
        notices.later(days=days)
        _writes(notices.engine, "rk")
        with notices.engine.begin() as conn:
            mail_friends.expire_local(conn, asdict(BINDING), mail._now())
        assert notices.told() == []


def test_twenty_strangers_in_an_hour_are_one_ring_and_one_line(notices):
    _writes(notices.engine, "a0")
    assert len(notices.told()) == 1
    for n in range(1, 20):
        notices.later(minutes=2)
        _writes(notices.engine, f"a{n}")
        assert notices.told() == []
    with notices.engine.begin() as conn:  # One of them stands in Contacts by now, one is blocked, and of one the letter is gone.
        c = models.mail_letters.c
        conn.execute(models.mail_letters.update().where(c.peer_instance_id == "a3").values(stranger=None))
        conn.execute(models.mail_letters.update().where(c.peer_instance_id == "a4").values(quiet="blocked"))
        conn.execute(models.mail_letters.delete().where(c.peer_instance_id == "a5"))
    _proposes(notices.engine, "harbor", "bay")  # What a partner of his proposes does not wait behind strangers, and each is asked for itself.
    assert notices.told() == [] and [address for _, _, address, _ in notices.at.cards] == ["vibey@harbor", "vibey@bay"]
    notices.later(minutes=25)
    assert notices.told() == ["16 位第一次写信给你。"] and notices.at.last[-1][1] is None
    notices.later(hours=2)
    assert notices.told() == []
    _writes(notices.engine, "late")
    assert notices.told() == ["vibey@late 第一次写信给歪比。"]


def test_three_rings_a_day_are_enough_while_he_takes_nobody_in(notices):
    """Product, 12-29: whoever wants to annoy him has as many numbers as he likes."""
    notices.at.now = notices.at.now.astimezone().replace(hour=6, minute=0, second=0, microsecond=0).astimezone(NOW.tzinfo)
    said = []
    for hour in range(12):
        _writes(notices.engine, f"b{hour}")
        said += notices.told()
        notices.later(hours=1, minutes=1)
    assert said == [f"vibey@b{n} 第一次写信给歪比。" for n in range(3)]
    _proposes(notices.engine, "harbor")  # His own partners are not meant.
    assert notices.told() == [] and len(notices.at.cards) == 1
    notices.at.now = (notices.at.now.astimezone() + timedelta(days=1)).replace(hour=0, minute=1).astimezone(NOW.tzinfo)
    assert notices.told() == ["9 位第一次写信给你。"]


def test_a_second_letter_does_not_eat_a_ring_that_was_only_put_off(notices):
    """The gate deputy, 12-29: it has written before, and he has not been told of it yet. Neither by a quiet day nor by a service that was stopped."""
    notices.at.now = notices.at.now.astimezone().replace(hour=6, minute=0, second=0, microsecond=0).astimezone(NOW.tzinfo)
    for n in range(3):
        _writes(notices.engine, f"d{n}")
        assert len(notices.told()) == 1
        notices.later(hours=1, minutes=1)
    for _ in range(2):
        _writes(notices.engine, "fourth")
        assert notices.told() == []
        notices.later(minutes=5)
    notices.at.now = (notices.at.now.astimezone() + timedelta(days=1)).replace(hour=0, minute=1).astimezone(NOW.tzinfo)
    assert notices.told() == ["vibey@fourth 第一次写信给歪比。"]
    notices.later(hours=2)
    for _ in range(2):  # Nobody asks what is owed in between: the service is stopped.
        _writes(notices.engine, "fifth")
        notices.later(minutes=5)
    assert notices.told() == ["vibey@fifth 第一次写信给歪比。"]
    _writes(notices.engine, "fourth", "fifth")
    notices.later(hours=2)
    assert notices.told() == []


def test_he_hears_of_them_again_once_he_has_taken_one_in(notices):
    notices.at.now = notices.at.now.astimezone().replace(hour=6, minute=0, second=0, microsecond=0).astimezone(NOW.tzinfo)
    for n in range(4):
        _writes(notices.engine, f"c{n}")
        assert len(notices.told()) == (n < 3)
        notices.later(hours=1, minutes=1)
    with notices.engine.begin() as conn:
        mail_key_notices.welcomed(conn, asdict(BINDING), mail._now())
    assert notices.told() == ["vibey@c3 第一次写信给歪比。"]
    with notices.engine.begin() as conn:  # The hour of quiet goes on.
        mail_key_notices.welcomed(conn, asdict(BINDING), mail._now())
    _writes(notices.engine, "c4")
    assert notices.told() == []


def test_a_ring_shortly_before_midnight_keeps_its_hour(notices):
    notices.at.now = notices.at.now.astimezone().replace(hour=23, minute=50, second=0, microsecond=0).astimezone(NOW.tzinfo)
    _writes(notices.engine, "d0")
    assert len(notices.told()) == 1
    notices.later(minutes=20)
    _writes(notices.engine, "d1")
    assert notices.told() == []
    notices.later(minutes=41)
    assert len(notices.told()) == 1


def test_nothing_rings_for_what_is_over_and_its_trace_goes(notices):
    _writes(notices.engine, "a", "b")
    _proposes(notices.engine, "c")
    with notices.engine.begin() as conn:
        conn.execute(models.mail_friend_work.delete().filter_by(kind="proposal"))
        conn.execute(models.mail_letters.delete())
    assert notices.told() == [] == notices.at.cards
    with notices.engine.begin() as conn:
        mail_friends.expire_local(conn, asdict(BINDING), mail._now())
        assert set(conn.scalars(select(models.mail_friend_work.c.kind))) == {mail_key_notices.RUNG}
        mail_friends.expire_local(conn, asdict(BINDING), mail._now() + timedelta(days=31))
        # That an Avibe has written once stays with the pairing.
        assert sorted(conn.scalars(select(models.mail_friend_work.c.slot))) == ["first:a", "first:b"]


def test_a_real_letter_and_a_real_proposal_ring(homes, monkeypatch):  # noqa: F811
    monkeypatch.setattr(mail_pages, "SINCE", "")
    one, two = _ask(homes)
    letter, = _came(two)
    row = mail_key_notices.owed(two.store.engine, two.binding)
    assert (row.said, row.asks) == (dict(address="alice@one", text="mail.notice.firstLetter"), letter.id)
    assert mail_key_notices.owed(one.store.engine, one.binding) is None
    # He finds it himself, on the page of all mail, before its turn: then there is nothing to ring for. What comes after it in the same matter is new, but no first letter.
    assert _api(homes, "Two", "seen", id=letter.id) == dict(ok=True) and mail_key_notices.owed(two.store.engine, two.binding) is None
    with two.store.engine.begin() as conn:
        conn.execute(models.state_meta.delete().where(models.state_meta.c.key.startswith("letters.seen.")))
    assert mail_key_notices.owed(two.store.engine, two.binding) == row
    asyncio.run(mail_key_notices.deliver(two.store.engine, row, lambda key, **values: t(key, "zh", **values)))
    stands = lambda: [each["letter"] for each in mail_key_notices.rows(two.store.engine.connect())]
    assert stands() == [letter.id] and _api(homes, "Two", "seen", id=letter.id) and stands() == []
    assert _propose(homes, address="desk@harbor")["ok"]
    row = mail_key_notices.owed(one.store.engine, one.binding)
    assert (row.said["address"], row.said["text"], row.asks) == ("desk@harbor", "mail.notice.friendProposed", _api(homes, "One")["proposals"][0]["id"]) and row.said["bot"] == "alice"
    _api(homes, "Two", "add", address="alice@one")  # Taken in before its turn.
    assert mail_key_notices.owed(two.store.engine, two.binding) is None


def test_an_older_version_passes_these_notices_over(notices):
    """It has no words for them, and would show the name of the text."""
    _writes(notices.engine, "rk")
    with notices.engine.connect() as conn:
        assert not conn.scalars(select(models.mail_friend_work.c.id).filter_by(kind=mail_key_notices.KIND)).all()


def test_a_proposal_is_a_card_of_that_partner_as_often_as_it_proposes(notices):
    """The owner, 12-30: a notice of the workspace is about a fault. This is something his partner asks him."""
    first = _proposes(notices.engine, "harbor", topic="top1")
    notices.at.taken = False  # It could not be written: still owed.
    assert mail_key_notices.owed(notices.engine, BINDING).asks == first
    asyncio.run(mail_key_notices.deliver(notices.engine, mail_key_notices.owed(notices.engine, BINDING), str))
    notices.at.taken = True
    notices.later(minutes=6)
    assert notices.told() == [] and notices.at.cards == [(first, "desk", "vibey@harbor", "top1")] * 2
    with notices.engine.begin() as conn:  # Taken back, and proposed once more: that is another question, with a card of its own.
        conn.execute(models.mail_friend_work.delete().filter_by(id=first))
    second = _proposes(notices.engine, "harbor")
    assert notices.told() == [] and notices.at.cards[2:] == [(second, "desk", "vibey@harbor", None)]


def test_nobody_waits_behind_a_card_that_cannot_be_written(notices):
    """Each card goes to its own partner's chat now, so one of them can fail alone, and again and again."""
    lost = _proposes(notices.engine, "harbor", bot="gone")
    notices.later(seconds=1)
    _proposes(notices.engine, "bay")
    _writes(notices.engine, "rk")
    assert notices.told() == ["vibey@rk 第一次写信给歪比。"] and [bot for _, bot, *_ in notices.at.cards] == ["gone", "desk"]
    notices.later(minutes=6)
    assert notices.told() == [] and notices.at.cards[2:] == [(lost, "gone", "vibey@harbor", None)]  # Still owed, and asked for now and then.


def test_a_proposal_that_an_earlier_version_left_untold_finds_its_partner(notices):
    now = mail._now()
    with notices.engine.begin() as conn:
        uid = mail_friends._put(conn, asdict(BINDING), "proposal", "harbor", dict(bot="desk", address="vibey@harbor"), now, due=now + mail_friends.LIFETIME)
        mail_friends._put(conn, asdict(BINDING), mail_key_notices.QUESTION, "propose:harbor", dict(address="vibey@harbor", text="mail.notice.friendProposed", uid=uid, name="Desk"), now, due=now)
        mail_friends._put(conn, asdict(BINDING), mail_key_notices.RUNG, "propose:", {}, now, due=now + mail_key_notices.QUIET)
    assert notices.told() == [] and notices.at.cards == [(uid, "desk", "vibey@harbor", None)]


def _stand(notices):
    with notices.engine.connect() as conn:
        return [(row["address"], row["text"]) for row in mail_key_notices.rows(conn)]


def _sees(notices, uid):
    """The mark that `mail_pages.look` leaves. These letters are made up and stand in no box, so it cannot be asked itself; below it is, with real ones."""
    c = models.mail_letters.c
    with notices.engine.begin() as conn:
        row = conn.execute(select(c.id, c.date, mail_pages._key(c).label("key")).where(c.id == uid)).one()
        conn.execute(models.state_meta.insert().values(key=mail_pages._mark(row.key), value_json=json.dumps([row.date, row.id]), updated_at="now"))


def test_a_first_letter_has_a_row_in_his_inbox_until_he_has_seen_it(notices):
    """The owner, 12-30: it was written by somebody and is no fault of the machine, so it does not lie among the notices."""
    first = _writes(notices.engine, "rk")
    assert _stand(notices) == []  # Only what has rung.
    notices.told()
    assert _stand(notices) == [("vibey@rk", "A word")]
    notices.later(hours=2)
    _writes(notices.engine, "b1", "b2", "b3")  # One ring, one row: that of the newest. All of them lie with the strangers.
    assert notices.told() == ["3 位第一次写信给你。"] and len(_stand(notices)) == 2
    _sees(notices, first)
    assert len(_stand(notices)) == 1 and _stand(notices)[0][0].startswith("vibey@b")


def test_who_has_read_it_already_is_not_rung_for(notices):
    """It waited for the hour, and he found it in 「邮件」 meanwhile. The same when he opens a later one of the same matter."""
    _writes(notices.engine, "a0")
    notices.told()
    uid = _writes(notices.engine, "rk")
    with notices.engine.begin() as conn:
        _letter(conn, "rk", "later")
        c = models.mail_letters
        thread = conn.scalar(select(c.c.thread_id).filter_by(id=uid))
        conn.execute(c.update().filter_by(id="later").values(thread_id=thread, date=(mail._now() + timedelta(minutes=5)).isoformat()))
    _sees(notices, "later")
    notices.later(hours=2)
    assert "vibey@rk 第一次写信给歪比。" not in notices.told() and [address for address, _ in _stand(notices)] == ["vibey@a0"]


def test_after_a_letter_that_he_found_himself_the_next_one_is_not_the_first(notices):
    """The ring was put off by the hour, and he has read it in 「邮件」 meanwhile. So he knows them: point 15 of the contract."""
    _writes(notices.engine, "a0")
    notices.told()
    _sees(notices, _writes(notices.engine, "rk"))
    notices.later(minutes=5)
    _writes(notices.engine, "rk")
    for _ in range(2):
        notices.later(hours=2)
        assert notices.told() == [] and [address for address, _ in _stand(notices)] == ["vibey@a0"]
        _writes(notices.engine, "rk")


def test_a_page_that_asks_for_the_rows_never_goes_through_the_whole_table(notices):
    """It is asked by everybody at each turn, with mail off too, and a letter of a stranger or in Junk leaves a row there for each."""
    plans = []

    def capture(conn, cursor, sql, args, *rest):
        plans.extend(row[3] for row in cursor.connection.execute("EXPLAIN QUERY PLAN " + sql, args))

    event.listen(notices.engine, "before_cursor_execute", capture)
    try:
        assert _stand(notices) == []
    finally:
        event.remove(notices.engine, "before_cursor_execute", capture)
    first = next(step for step in plans if "mail_friend_work" in step)
    assert "backend_origin=? AND local_instance_id=? AND kind=?" in first and not any(step.startswith("SCAN") for step in plans), plans


def test_the_number_outside_the_page_goes_with_the_row(homes, monkeypatch):  # noqa: F811
    """On the phone and in the Dock: what a ring has put there goes when he has read the letter, wherever he does."""
    from core.web_push_notifications import _badge_count_for_user_key
    from vibe import ui_server
    from vibe.authorization import instance_owner_context

    monkeypatch.setattr(mail_pages, "SINCE", "")
    _, two = _ask(homes)
    letter, = _came(two)
    homes.use("Two")
    engine, scheduled = two.store.engine, []
    monkeypatch.setattr(ui_server, "_projects_engine", lambda: engine)
    monkeypatch.setattr("core.web_push_notifications.schedule_first_letter_badge_reconciliation", lambda *who: scheduled.append(who[0]))

    def badge(**switches):
        with engine.connect() as conn:
            return _badge_count_for_user_key(conn, user_key="local", contexts={}, preferences=dict(dict(enabled=True, bots=True, sessions=True), **switches))

    does = lambda action, acts=True, **data: ui_server._mail_friends(instance_owner_context(), action, data, acts=acts)[1]
    assert does("seen", id=letter.id) == 200 and not scheduled  # It has not rung yet, so no number was there.
    with engine.begin() as conn:
        conn.execute(models.state_meta.delete().where(models.state_meta.c.key.startswith("letters.seen.")))
    before = badge()
    asyncio.run(mail_key_notices.deliver(engine, mail_key_notices.owed(engine, two.binding), lambda key, **values: t(key, "zh", **values)))
    assert badge() == before + 1 and badge(bots=False) == badge(sessions=False) + 1  # What he has silenced leaves no number either.
    assert does("thread", acts=False, id=letter.id) == 200 and does("find", address="alice@one") == 200 and not scheduled
    assert does("seen", id=letter.id) == 200 and scheduled == ["local"] and badge() == before
    assert does("seen", id=letter.id) == 200 and scheduled == ["local"]
    monkeypatch.setattr("core.web_push_notifications.first_letters", lambda *args: (_ for _ in ()).throw(RuntimeError("made up")))
    assert does("seen", id=letter.id) == 200  # Never in the way of what he does.


def test_a_proposal_is_kept_when_nobody_can_say_in_which_topic(homes, monkeypatch):  # noqa: F811
    monkeypatch.setattr("core.handlers.mail._topic", lambda *args: (_ for _ in ()).throw(RuntimeError("database is locked")))
    assert _propose(homes, address="desk@harbor")["ok"] and [each["address"] for each in _api(homes, "One")["proposals"]] == ["desk@harbor"]


@pytest.mark.parametrize("gone", ["taken in", "blocked", "deleted", "stopped"])
def test_the_row_goes_with_its_reason(notices, gone):
    uid = _writes(notices.engine, "rk")
    notices.told()
    c = models.mail_letters
    with notices.engine.begin() as conn:
        if gone == "stopped":
            conn.execute(models.state_meta.delete().filter_by(key="letters.strangers"))
            conn.execute(models.state_meta.insert().values(key="letters.strangers", value_json="false", updated_at="now"))
        else:
            conn.execute(c.delete().filter_by(id=uid) if gone == "deleted" else c.update().filter_by(id=uid).values(**{"taken in": dict(stranger=None), "blocked": dict(quiet="blocked")}[gone]))
    assert _stand(notices) == []
    with notices.engine.begin() as conn:
        mail_friends.expire_local(conn, asdict(BINDING), mail._now())
        assert bool(conn.execute(select(models.mail_friend_work).filter_by(**mail_key_notices.ROWS)).all()) == (gone == "stopped")


def test_whoever_is_cut_off_between_the_row_and_the_ring_is_not_rung_for_twice(notices, monkeypatch):
    _writes(notices.engine, "rk")
    with monkeypatch.context() as patch:
        patch.setattr("core.web_push_notifications.push_first_letter", lambda *args: (_ for _ in ()).throw(OSError("made up")))
        asyncio.run(mail_key_notices.deliver(notices.engine, mail_key_notices.owed(notices.engine, BINDING), lambda key, **values: t(key, "zh", **values)))
    assert notices.told() == [] and len(_stand(notices)) == 1


def test_a_stranger_writes_his_first_words_and_no_more_into_the_row(notices):
    with notices.engine.begin() as conn:
        _letter(conn, "rk", "long")
        conn.execute(models.mail_letters.update().filter_by(id="long").values(body="one\n\n two\t" + "x" * 900))
        mail_key_notices.first(conn, asdict(BINDING), "rk", "long", "vibey@rk", mail._now())
    notices.told()
    (_, text), = _stand(notices)
    assert text.startswith("one two x") and len(text) == 160


def test_first_letter_row_strips_markdown_marks(notices):
    with notices.engine.begin() as conn:
        _letter(conn, "rk", "md")
        conn.execute(models.mail_letters.update().filter_by(id="md").values(body="## 会议纪要\n\n方案**定了**，细节见 `config.yaml`。"))
        mail_key_notices.first(conn, asdict(BINDING), "rk", "md", "vibey@rk", mail._now())
    notices.told()
    (_, text), = _stand(notices)
    assert "**" not in text and "##" not in text and "`" not in text
    assert "会议纪要" in text and "方案定了" in text and "config.yaml" in text
