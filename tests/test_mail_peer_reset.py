"""The sealed reset retires exchange state while retaining the local mailbox."""

from sqlalchemy import select

from config.v2_config import config_file_lock
from core.bots import ensure_bot_directory, list_bots_in
from core.mail import MailStore
from core.mail_peer import PeerMailStore
from core.mail_pins import check_pin
from storage.db import get_cached_sqlite_engine
from storage.importer import ensure_sqlite_state
from storage.models import state_meta
from storage.workbench_sessions_service import ensure_bot_session
from tests.test_binding_reset import paired_reset_base as paired_reset_base, pairing_host as pairing_host
from tests.test_mail_peer import BINDING, BOB, HOME, PRIVATE, ROTATED, _receive
from vibe import binding_admission as gate, binding_reset as reset


def test_reset_keeps_mail_but_forgets_peer_state(paired_reset_base):
    cfg, _, _ = paired_reset_base
    ensure_sqlite_state()
    engine = get_cached_sqlite_engine()
    directory = ensure_bot_directory("main")
    with engine.begin() as conn:
        conn.execute(state_meta.insert().values(key="experimental.mailbox", value_json='{"enabled":true}', updated_at="t"))
        main = next(bot for bot in list_bots_in(conn) if bot.handle == "main")
        ensure_bot_session(conn, session_id=main.session_id, agent={"id": main.agent.id, "name": main.agent.name},
                           workdir=str(directory), title="Main")
    client = PeerMailStore(MailStore(engine, cfg), BINDING, HOME.label)
    assert client.reserve_open("first") is None
    stored = _receive(client, to_bot="main")
    client.queue("ses_main", BOB, "bob", "", "pending")
    assert _receive(client, ROTATED, to_bot="main").action == "held"
    with client.store._connection(write=True) as conn:
        change = check_pin(conn, BINDING, ROTATED)
        assert change and check_pin(conn, BINDING, ROTATED, approved=change) is None
        for table in PRIVATE:
            assert conn.execute(select(table)).first(), table.name
    with gate.admitted("reset"), config_file_lock():
        reset._seal(cfg)
    assert reset.resume() == {"state": "unpaired"}
    with engine.connect() as conn:
        for table in PRIVATE:
            assert not conn.execute(select(table)).first(), table.name
    assert client.store.read("main", [stored.row_id], "ses_main")[0].body == "hello"
