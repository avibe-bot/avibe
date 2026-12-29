"""A friend's changed key stops the letters: the person hears of it, once."""
import asyncio
from dataclasses import asdict
from datetime import timedelta
import json
from types import SimpleNamespace

import pytest
from sqlalchemy import event, select

from core import mail, mail_friends, mail_key_notices, mail_quiet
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
    assert f"{BOB.label} 的钥匙换了，和它的信停了。" in text and "「移出通讯录」" in text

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
        date="now", hops=0, size_bytes=1, content_type="text/plain", body="A word", headers_json="{}", route="incoming", verified="", created_at="now", peer_instance_id=instance, stranger="avibe"))


def _writes(engine, *who):
    """An Avibe that nobody here knows has written, as `mail_strangers` tells it."""
    now, made = mail._now(), []
    with engine.begin() as conn:
        for each in who:
            made.append(f"{each}-{now.isoformat()}")
            _letter(conn, each, made[-1])
            mail_key_notices.first(conn, asdict(BINDING), each, made[-1], f"vibey@{each}", now)
    return made[-1]


def _proposes(engine, *who, **more):
    now = mail._now()
    with engine.begin() as conn:
        for each in who:
            uid = mail_friends._put(conn, asdict(BINDING), "proposal", each, {}, now, due=now + mail_friends.LIFETIME)
            mail_key_notices.ask(conn, asdict(BINDING), "propose:", each, uid, f"vibey@{each}", now, again=mail_friends.LIFETIME, **more)
    return uid


@pytest.fixture
def notices(monkeypatch, tmp_path):
    """What stands in his Inbox, in his words, and a clock."""
    ensure_sqlite_state()
    engine, at = get_cached_sqlite_engine(), SimpleNamespace(now=NOW)
    monkeypatch.setattr(mail, "_now", lambda: at.now)

    def told():
        while row := mail_key_notices.owed(engine, BINDING):
            asyncio.run(mail_key_notices.deliver(engine, row, lambda key, **values: t(key, at.language, **values)))
        with engine.connect() as conn:
            rows = conn.execute(select(models.messages.c.content_text, models.messages.c.metadata_json).filter_by(session_id=WORKSPACE_NOTICE_SESSION_ID).order_by(models.messages.c.created_at, models.messages.c.id)).all()
        at.data, seen = [json.loads(row.metadata_json) for row in rows], getattr(at, "seen", 0)
        at.seen = len(rows)
        return [row.content_text for row in rows][seen:]

    def later(**time):
        at.now += timedelta(**time)

    at.language = "zh"
    return SimpleNamespace(engine=engine, told=told, later=later, at=at)


def test_the_first_letter_of_an_avibe_rings_once_for_good_and_leads_to_it(notices):
    """The owner, 12-29: whoever is not in Contacts writes in silence, only the first time he hears of it."""
    uid = _writes(notices.engine, "rk")
    assert notices.told() == ["vibey@rk 第一次写信给你。"]
    assert {key: notices.at.data[-1][key] for key in ("event", "letter", "address")} == dict(event="first_letter", letter=uid, address="vibey@rk")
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
    _proposes(notices.engine, "harbor", name="Desk")  # What a partner of his proposes does not wait behind strangers.
    assert notices.told() == ["Desk想把 vibey@harbor 加进通讯录，等你点头。"]
    notices.later(minutes=25)
    assert notices.told() == ["16 位第一次写信给你。"] and notices.at.data[-1]["letter"] == "" and "address" not in notices.at.data[-1]
    notices.later(hours=2)
    assert notices.told() == []
    _writes(notices.engine, "late")
    assert notices.told() == ["vibey@late 第一次写信给你。"]
    _proposes(notices.engine, "x1", "x2", name=None)
    notices.at.language = "en"
    assert notices.told() == ["Your partners want to add 2 addresses to Contacts. They wait for your yes."]


def test_three_rings_a_day_are_enough_while_he_takes_nobody_in(notices):
    """Product, 12-29: whoever wants to annoy him has as many numbers as he likes."""
    notices.at.now = notices.at.now.astimezone().replace(hour=6, minute=0, second=0, microsecond=0).astimezone(NOW.tzinfo)
    said = []
    for hour in range(12):
        _writes(notices.engine, f"b{hour}")
        said += notices.told()
        notices.later(hours=1, minutes=1)
    assert said == [f"vibey@b{n} 第一次写信给你。" for n in range(3)]
    _proposes(notices.engine, "harbor", name="Desk")  # His own partners are not meant.
    assert len(notices.told()) == 1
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
    assert notices.told() == ["vibey@fourth 第一次写信给你。"]
    notices.later(hours=2)
    for _ in range(2):  # Nobody asks what is owed in between: the service is stopped.
        _writes(notices.engine, "fifth")
        notices.later(minutes=5)
    assert notices.told() == ["vibey@fifth 第一次写信给你。"]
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
    assert notices.told() == ["vibey@c3 第一次写信给你。"]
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
    assert notices.told() == []
    with notices.engine.begin() as conn:
        mail_friends.expire_local(conn, asdict(BINDING), mail._now())
        assert set(conn.scalars(select(models.mail_friend_work.c.kind))) == {mail_key_notices.RUNG}
        mail_friends.expire_local(conn, asdict(BINDING), mail._now() + timedelta(days=31))
        # That an Avibe has written once stays with the pairing.
        assert sorted(conn.scalars(select(models.mail_friend_work.c.slot))) == ["first:a", "first:b"]


def test_a_real_letter_and_a_real_proposal_ring(homes):  # noqa: F811
    one, two = _ask(homes)
    letter, = _came(two)
    row = mail_key_notices.owed(two.store.engine, two.binding)
    assert (row.said, row.asks) == (dict(address="alice@one", text="mail.notice.firstLetter"), letter.id)
    assert mail_key_notices.owed(one.store.engine, one.binding) is None
    assert _propose(homes, address="desk@harbor")["ok"]
    row = mail_key_notices.owed(one.store.engine, one.binding)
    assert (row.said["address"], row.said["text"], row.asks) == ("desk@harbor", "mail.notice.friendProposed", _api(homes, "One")["proposals"][0]["id"]) and "name" in row.said
    _api(homes, "Two", "add", address="alice@one")  # Taken in before its turn.
    assert mail_key_notices.owed(two.store.engine, two.binding) is None


def test_an_older_version_passes_these_notices_over(notices):
    """It has no words for them, and would show the name of the text."""
    _writes(notices.engine, "rk")
    with notices.engine.connect() as conn:
        assert not conn.scalars(select(models.mail_friend_work.c.id).filter_by(kind=mail_key_notices.KIND)).all()


def test_what_an_older_version_has_written_of_its_hour_is_kept(notices):
    with notices.engine.begin() as conn:
        mail_friends._put(conn, asdict(BINDING), mail_key_notices.RUNG, "propose:", {}, mail._now(), due=mail._now() + mail_key_notices.QUIET)
    _proposes(notices.engine, "harbor", name="Desk")
    assert notices.told() == []
    notices.later(hours=1, minutes=1)
    assert len(notices.told()) == 1


def test_who_comes_between_a_message_and_its_receipt_is_told_of_too(notices, monkeypatch):
    """The message stands in his Inbox and the service ends before it is written off."""
    _writes(notices.engine, "a0")
    with monkeypatch.context() as patch:
        patch.setattr(mail_key_notices, "_paid", lambda *args: (_ for _ in ()).throw(OSError("made up")))
        row = mail_key_notices.owed(notices.engine, BINDING)
        asyncio.run(mail_key_notices.deliver(notices.engine, row, lambda key, **values: t(key, "zh", **values)))
    _writes(notices.engine, "a1")
    assert notices.told() == ["vibey@a0 第一次写信给你。", "2 位第一次写信给你。"]
    notices.later(hours=2)
    assert notices.told() == []
