"""A friend's changed key stops the letters: the person hears of it, once."""
import asyncio
from dataclasses import asdict
from datetime import timedelta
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
    assert f"{BOB.label} 的钥匙换了，和它的信停了。" in text and "「不再是好友」" in text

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
