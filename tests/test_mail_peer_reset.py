"""The sealed reset retires exchange state while retaining the local mailbox."""

import pytest
from sqlalchemy import select

from config.v2_config import config_file_lock
from core.bots import ensure_bot_directory, list_bots_in
from core.mail import MailStore
from core.mail_exchange import MailExchange, Outcome
from core.mail_peer import PeerMailStore
from storage.db import get_cached_sqlite_engine
from storage.importer import ensure_sqlite_state
from storage.models import mail_decisions, mail_outbox, state_meta
from storage.workbench_sessions_service import ensure_bot_session
from tests.test_binding_reset import paired_reset_base as paired_reset_base, pairing_host as pairing_host
from tests.test_mail_peer import BINDING, BOB, HOME, OTHER, PRIVATE, ROTATED, _owner, _receive
from vibe import binding_admission as gate, binding_reset as reset
from vibe.mail_identity import mail_key_path


def test_reset_retires_mail_key_and_decisions_together_but_keeps_local_history(paired_reset_base, monkeypatch):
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
    queued = client.queue("ses_main", OTHER, "bob", "", "pending")
    assert _receive(client, ROTATED, to_bot="main").action == "held"
    owner = _owner(client)
    owner.approve(BOB.instance_id, ROTATED.key_id, ROTATED.label, ROTATED)
    assert _receive(client, BOB, to_bot="main").action == "held"
    owner.block(BOB.instance_id)
    with engine.connect() as conn:
        for table in PRIVATE:
            assert conn.execute(select(table)).first(), table.name
    slot = mail_key_path()
    slot.write_bytes(b"synthetic")
    with engine.begin() as conn:
        conn.execute(state_meta.insert().values(key="mail.exchange", value_json='{"withdraw":true}', updated_at="t"))
    with gate.admitted("reset"), config_file_lock():
        reset._seal(cfg)
    # A failed unlink must not erase replay protection. A restart resumes
    # the same sealed step, without reopening exchange or pairing admission.
    unlink = type(slot).unlink

    def interrupted(path, **kwargs):
        if path == slot:
            raise OSError("slot busy")
        return unlink(path, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(type(slot), "unlink", interrupted)
        with pytest.raises(OSError, match="slot busy"):
            reset.resume()
    assert gate.reset_in_progress() and slot.exists()
    with engine.connect() as conn:
        assert conn.execute(select(mail_decisions)).first()
    assert reset.resume() == {"state": "unpaired"}
    assert not slot.exists()
    with engine.connect() as conn:
        assert not conn.execute(select(state_meta).filter_by(key="mail.exchange")).first()
        assert not conn.execute(select(mail_decisions)).first()
        for table in PRIVATE:
            if table is not mail_outbox:
                assert not conn.execute(select(table)).first(), table.name
        receipt = conn.execute(select(mail_outbox)).one()
        assert receipt.backend_origin is receipt.local_instance_id is receipt.peer_json is receipt.target_id is None
    assert not client.pending() and not owner.questions()
    status = client.status(queued.letter_id, session_id="ses_main")
    assert status.state == "failed" and status.reason == "pairing_reset"
    assert MailExchange(engine).status("ses_main", queued.letter_id).outcome == Outcome.PAIRING_RESET
    assert client.store.list_for("main", sent=True)[0].outgoing == status
    assert client.store.read("main", [stored.row_id], "ses_main")[0].body == "hello"
