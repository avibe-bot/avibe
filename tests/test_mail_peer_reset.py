"""The sealed reset retires exchange state while retaining the local mailbox."""

from dataclasses import asdict, replace

import pytest
from sqlalchemy import select

from config.v2_config import config_file_lock
from core import mail, mail_failures, mail_names, mail_quiet
from core.bots import ensure_bot_directory, list_bots_in
from core.mail import MailStore
from core.mail_peer import PeerMailStore
from storage.db import get_cached_sqlite_engine
from storage.importer import ensure_sqlite_state
from storage.models import mail_decisions, mail_friend_work, mail_friends, mail_known, mail_letters, mail_outbox, mail_sending, state_meta
from storage.workbench_sessions_service import ensure_bot_session
from tests.test_mail import _history, _read_letters, _unread
from tests.test_binding_reset import paired_reset_base as paired_reset_base, pairing_host as pairing_host
from tests.test_mail_identity import synthetic_slots as synthetic_slots
from tests.test_mail_peer import BINDING, BOB, HOME, OTHER, PRIVATE, ROTATED, _friend, _legacy_hold, _owner, _from_friend as _receive
from vibe import binding_admission as gate, binding_reset as reset
from vibe.mail_identity import mail_key_path


def test_same_instance_repair_preserves_open_names_friends_and_key(pairing_host, synthetic_slots):
    from config.v2_config import V2Config
    from core.mail_pins import Binding
    from storage.models import mail_names as names
    from vibe import mail_identity, remote_access

    origin = "https://backend.test"
    assert remote_access.pair("key_A", origin)["ok"]
    config = V2Config.load()
    binding = Binding(origin, config.remote_access.vibe_cloud.instance_id)
    installed = mail_identity.install_candidate(mail_identity.create_candidate())
    key_file = mail_key_path().read_bytes()
    ensure_sqlite_state()
    engine = get_cached_sqlite_engine()
    with engine.begin() as conn:
        mail_names.edit(conn, "open", {"bot": "main", "name": "desk"})
        _friend(conn, BOB, binding)
        before = conn.execute(select(names)).one(), conn.execute(select(mail_friends)).one()
    assert remote_access.pair("rotate-in-place", origin)["ok"]
    updated = V2Config.load()
    assert updated.remote_access.vibe_cloud.instance_id == binding.local_instance_id
    assert remote_access.device_binding(updated) != remote_access.device_binding(config)
    assert mail_identity.read_snapshot().current == installed.current and mail_key_path().read_bytes() == key_file
    with engine.connect() as conn:
        assert (conn.execute(select(names)).one(), conn.execute(select(mail_friends)).one()) == before
        assert mail_names.writer(conn, "main") == "desk"


def test_reset_retires_mail_key_and_decisions_together_but_keeps_local_history(paired_reset_base, monkeypatch):
    cfg, _, _ = paired_reset_base
    ensure_sqlite_state()
    engine = get_cached_sqlite_engine()
    directory = ensure_bot_directory("main")
    with engine.begin() as conn:
        mail_names.edit(conn, "open", {"bot": "main", "name": "desk"})
        mail_names.edit(conn, "add", {"bot": "main", "name": "side"})
        mail_names.edit(conn, "close", {"bot": "main", "name": "side"})
        _friend(conn, OTHER)
        conn.execute(mail_known.insert().values(**asdict(BINDING), bot="main", who="three", key_id="k", since="now"))
        main = next(bot for bot in list_bots_in(conn) if bot.handle == "main")
        ensure_bot_session(conn, session_id=main.session_id, agent={"id": main.agent.id, "name": main.agent.name},
                           workdir=str(directory), title="Main")
    client = PeerMailStore(MailStore(engine, cfg), BINDING, HOME.label)
    assert client.reserve_open("first") is None
    stored = _receive(client, to_bot="desk")
    queued = client.queue("ses_main", OTHER, "bob", "", "pending")

    asks = client.queue("ses_main", OTHER, "bob", "", "waits for his yes").letter_id

    def attempted(peer=OTHER):
        key = client.queue("ses_main", peer, "bob", "", "maybe").letter_id
        assert client.prepare(key, peer)
        assert client.save_seal(key, peer, b"sealed")
        assert client.attempting(key, b"sealed")
        return key

    # The same uncertain dispatch ended by each local authority. The control
    # above never left the machine, so only that one can say pairing_reset.
    reset_key = attempted()
    by_block = attempted(BOB)
    rotated = attempted(BOB)
    assert client.prepare(rotated, ROTATED) is None and client.status(rotated).reason == "not_confirmed"
    by_change = attempted()
    assert client.prepare(by_change, BOB) is None
    by_expiry = attempted()
    client.finish(by_expiry, reason="given_up")
    by_note = attempted()
    client.finish(by_note, reason="no_mailbox")
    client.finish(by_note, reason="expired")
    client.finish(by_note, reason="unreadable")
    assert client.status(by_note).reason == "unreadable"
    # A previous binding is retired on activation, independently of reset.
    previous = PeerMailStore(client.store, replace(BINDING, local_instance_id="previous"), HOME.label)
    with engine.begin() as conn:
        _friend(conn, OTHER, previous.binding)
    old = previous.queue("ses_main", OTHER, "bob", "", "old").letter_id
    assert previous.save_seal(old, OTHER, b"sealed")
    assert previous.attempting(old, b"sealed")
    client.remember_address("epoch")
    assert client.status(old).reason == "not_confirmed"
    assert _legacy_hold(client, ROTATED).action == "held"
    owner = _owner(client)
    owner.approve(BOB.instance_id, ROTATED.key_id, ROTATED.label, ROTATED)
    assert _legacy_hold(client, BOB).action == "held"
    owner.block(BOB.instance_id)
    for key in (by_block, rotated, by_change, by_expiry):
        assert client.status(key).reason == "not_confirmed"
    with engine.connect() as conn:
        # Owner block, another pairing, deadline and failure note all use the same unseen set.
        assert mail_failures.count(conn, "main") == 6
        for table in [*PRIVATE, mail_friends]:
            assert table is mail_sending or conn.execute(select(table)).first(), table.name
    slot = mail_key_path()
    slot.write_bytes(b"synthetic")
    with engine.begin() as conn:
        conn.execute(mail_friend_work.insert(), [dict(id=kind, kind=kind, slot="other", backend_origin="origin",
                                                      local_instance_id="home", created_at="t", payload_json="{}")
                                                 for kind in ("yes", "blocked", "incoming", "proposal", "list")])
        conn.execute(mail_outbox.update().filter_by(letter_id=asks).values(state="asks"))
        row = conn.execute(select(mail_outbox).filter_by(letter_id=reset_key)).one()
        assert row.receipt and row.request
        conn.execute(state_meta.insert().values(key="mail.exchange", value_json='{"withdraw":true}', updated_at="t"))
        conn.execute(state_meta.insert().values(key="letters.outside_word", value_json='"open"', updated_at="t"))
        conn.execute(state_meta.insert().values(key="letters.sending_word", value_json='{"ask_until":null,"after":3}', updated_at="t"))
        conn.execute(mail_sending.insert().values(row_id=stored.row_id, letter_id="ordinary", **asdict(BINDING), pairing_epoch="epoch", name="desk", label="home", display="", refs_json="[]",
                                                  files_json="[]", digest="", state="ready", tries=0, due_at="t", until="t"))
        # A quiet letter is local history, but its pairing reference is not.
        then = mail._now()
        conn.execute(mail_letters.update().filter_by(id=stored.row_id).values(quiet="blocked"))
        mail_quiet.keep(conn, stored.row_id, then)
        conn.execute(mail_friend_work.insert().values(id="scoped", kind="quiet", slot="scoped", backend_origin="",
                                                       local_instance_id="old", created_at="t", payload_json="{}"))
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
        box = mail_names.mailbox(conn, "main")
        assert not box["open"] and not conn.execute(select(mail_friends)).first()
        assert {n["name"]: n["returns"] for n in box["names"]} == {"desk": True, "side": False}
    assert reset.resume() == {"state": "unpaired"}
    assert not slot.exists()
    with engine.connect() as conn:
        assert mail_failures.count(conn, "main") == 9  # Three more by reset; replay adds none.
        assert not conn.execute(select(state_meta).where(state_meta.c.key.in_(("mail.exchange", "letters.outside_word")))).first()
        assert not conn.execute(select(mail_decisions)).first()
        remaining, = conn.execute(select(mail_friend_work)).all()
        assert (remaining.kind, remaining.slot, remaining.backend_origin, remaining.local_instance_id) == (
            "quiet", stored.row_id, "", "")
        for table in [*PRIVATE, mail_friends]:
            if table is not mail_outbox:
                assert not conn.execute(select(table)).first(), table.name
        assert mail_names.mailbox(conn, "main") == box
        for receipt in conn.execute(select(mail_outbox)):
            assert receipt.request is receipt.receipt is None
            assert receipt.sealed is receipt.sealed_at is receipt.sealed_for is None
            assert receipt.backend_origin is receipt.local_instance_id is receipt.peer_json is receipt.target_id is None
    assert client.status(reset_key, session_id="ses_main").reason == "not_confirmed"
    assert client.status(asks, session_id="ses_main").reason == "pairing_reset"
    with pytest.raises(ValueError, match="no_own_mailbox"):
        client.pending()
    status = client.status(queued.letter_id, session_id="ses_main")
    assert status.state == "failed" and status.reason == "pairing_reset"
    assert status in [letter.outgoing for letter in _history(client.store, "main", "outgoing")]
    assert _read_letters(client.store, "main", stored.row_id)[0].body == "hello"
    from core.mail_exchange_work import ExchangeWork
    from core.mail_friends import Friends

    # Even if the same number pairs again, it has no reference to this row.
    with engine.begin() as conn:
        assert mail_quiet.read(conn, Friends(client), {}) == {"count": 0, "senders": []}
        with pytest.raises(mail.MailError, match="changed"):
            mail_quiet.change(conn, Friends(client), "hand_over", stored.row_id)
    assert next(r for r in client.store.log(bot="main") if r.id == stored.row_id).quiet == "blocked"
    assert not _unread(client.store, "main")
    monkeypatch.setattr(mail, "_now", lambda: then + mail_quiet.KEEP)
    lane = ExchangeWork(engine, None)
    assert lane.scan(limit=1, occupied=set(), cursor=None) == ([], False) and lane.service is None
    assert all(r.id != stored.row_id for r in client.store.log(bot="main"))
