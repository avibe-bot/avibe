"""Two real stores and identities, deterministic lost answers at the HTTP boundary."""

import asyncio
import os
import shutil
import subprocess
import sys
from dataclasses import asdict
from pathlib import Path

import pytest

from config.v2_config import V2Config
from core import mail
from core.mail import Address, MailStore
from core.mail_exchange import MailExchange, Outcome, State
from core.mail_exchange_work import ExchangeWork
from core.mail_peer import PeerMailStore
from core.mail_pins import Binding
from core.mail_relay import Failure, Receipt, Relay, RelayError
from core.runtime_work import RuntimeWorkLane, RuntimeWorkSupervisor
from storage import models
from storage.db import get_cached_sqlite_engine
from tests.mail_relay_double import Pipes, RelayDouble, uid
from tests.test_mail import _seed
from tests.test_mail_peer import _owner
from vibe import mail_custody as custody, mail_identity as identity


class Homes:
    def __init__(self, root, monkeypatch, *, binary=None):
        self.root = root
        self.patch = monkeypatch
        self.relay = RelayDouble(monkeypatch)
        self.pipes = Pipes()
        if binary:
            from core import avault_verification as verifier
            from vibe import api
            monkeypatch.setattr(verifier, "_os_staging_fallback_candidates", lambda: [])
            monkeypatch.setattr(api, "_avault_store_args", lambda: ["--store", "file"])
        else:
            monkeypatch.setattr(custody, "_call", self.pipes)
        monkeypatch.setattr(mail, "_now", lambda: self.relay.now)
        self.services = {}
        for name in ("One", "Two"):
            self.use(name)
            config = V2Config.default()
            cloud = config.remote_access.vibe_cloud
            cloud.enabled, cloud.instance_id = True, name
            cloud.instance_secret = self.relay.devices[name] = uid()
            cloud.session_secret = uid()
            cloud.backend_url, cloud.public_url = "https://backend.test", f"https://{name.lower()}-app.example.test"
            if binary:
                config.agents.avault.cli_path = str(binary)
            config.save()
            engine = get_cached_sqlite_engine()
            tables = [t for t in models.metadata.tables.values() if t.name.startswith("mail_")]
            models.metadata.create_all(engine, tables=[models.state_meta, models.agents, models.scopes, models.agent_sessions,
                                                       models.runtime_records, *tables])
            with engine.begin() as conn:
                _seed(conn)
            self.services[name] = MailExchange(engine)

    def use(self, name):
        home = self.root / name
        home.mkdir(exist_ok=True)
        for key in ("HOME", "AVIBE_HOME", "USERPROFILE", "TMP", "TEMP"):
            self.patch.setenv(key, str(home))
        self.patch.setenv("AVAULT_HOME", str(home / "vault"))
        self.patch.setenv("AVAULT_STORE", "file")
        assert identity.mail_key_path() == home / "state/mail-key.json"
        return self.services.get(name)

    def tick(self, name, *, restart=False):
        service = self.use(name)
        if restart:
            service = self.services[name] = MailExchange(service.engine)
        service.tick(wake=True)
        return service.state

    def start(self):
        for name in self.services:
            assert self.tick(name) == State.READY

    def send(self, bot="bob"):
        return self.use("One").send("ses_alice", Address(bot, "two"), "subject", "private message")

    def received(self):
        return MailStore(self.use("Two").engine).log(bot="bob", full=True)

    def switch_off(self, name):
        with self.services[name].engine.begin() as conn:
            conn.execute(models.state_meta.delete().filter_by(key="experimental.mailbox"))


@pytest.fixture
def homes(tmp_path, monkeypatch):
    return Homes(tmp_path, monkeypatch)


def _round_trip(homes):
    homes.start()
    sent = homes.send()
    assert sent.outcome == Outcome.ACCEPTED
    assert homes.tick("One") == State.READY
    one = homes.use("One")
    assert one.status("ses_alice", sent.letter_id).outcome == Outcome.ACCEPTED
    with pytest.raises(mail.MailError, match="not_found"):
        one.status("ses_bob", sent.letter_id)
    assert homes.tick("Two") == State.READY
    incoming, = homes.received()
    assert incoming.body == "private message" and incoming.from_addr == "alice@one.avibe.email"
    answer = homes.use("Two").send("ses_bob", Address("alice", "one"), "Re", "acknowledged", reply_to=incoming.id)
    assert answer.outcome == Outcome.ACCEPTED
    assert homes.tick("Two") == homes.tick("One") == State.READY
    store = MailStore(homes.use("One").engine)
    original, = store.list_for("alice", sent=True)
    reply, = store.read_unread("alice", 1, "ses_alice")
    assert reply.body == "acknowledged" and reply.in_reply_to == original.message_id
    assert not homes.relay.rows and not homes.relay.notes


def test_two_way(homes):
    _round_trip(homes)
    assert homes.pipes.calls["seal"] == 3  # One trial before first pin. Receipt already pinned the reply target.


def test_verified_interop(tmp_path, monkeypatch):
    path = os.environ.get("AVIBE_TEST_MAIL_AVAULT")
    if not path:
        pytest.skip("Requires the verified avault mail interop binary")
    binary = tmp_path / Path(path).name
    shutil.copy2(Path(path).resolve(strict=True), binary)
    _round_trip(Homes(tmp_path, monkeypatch, binary=binary))


@pytest.mark.parametrize("side", ["before", "after"])
def test_lost_answers_and_restarts(homes, side):
    server = homes.relay
    server.losses.update(get=side, put=side)
    assert homes.tick("One") == State.RETRY
    assert homes.tick("One", restart=True) == State.RETRY
    candidate = identity.read_snapshot().candidate
    assert candidate and homes.tick("One", restart=True) == State.READY
    assert identity.read_snapshot().current == candidate and homes.pipes.calls["provision"] == 1
    assert homes.tick("Two") == State.READY
    server.losses["send"] = side
    good, refused = homes.send(), homes.send("absent")
    assert good.letter_id and refused.letter_id and good.outcome == Outcome.WAITING
    server.losses["lookup"] = side
    assert homes.tick("One", restart=True) == State.READY
    assert homes.tick("One", restart=True) == State.READY
    assert {r.row["letter_id"] for r in server.rows.values()} == {good.letter_id, refused.letter_id}
    server.losses.update(pull=side, ack=side, refuse=side)
    for _ in range(4):
        server.advance(600)
        homes.tick("Two", restart=True)
    assert not server.rows and len(homes.received()) == 1
    assert server.notes and {n[1]["letter_id"] for n in server.notes.values()} == {refused.letter_id}
    assert server.calls["ack"] >= 1
    server.losses.update(notes=side, kept=side)
    for _ in range(3):
        homes.tick("One", restart=True)
    one = homes.use("One")
    assert one.status("ses_alice", good.letter_id).outcome == Outcome.ACCEPTED
    assert one.status("ses_alice", refused.letter_id).outcome == Outcome.NO_SUCH_BOT
    assert not server.notes
    homes.switch_off("One")
    server.losses["delete"] = side
    assert homes.tick("One") == State.RETRY
    assert homes.tick("One", restart=True) == State.OFF
    assert not server.live("One") and not server.losses
    before = server.calls.copy()
    homes.tick("One", restart=True)
    assert server.calls == before


def test_unusable_slot_and_directory_outage_never_dispose(homes):
    homes.start()
    homes.send()
    homes.tick("One")
    server = homes.relay
    pulls = server.calls["pull"]
    homes.pipes.locked = True
    assert homes.tick("Two") == State.KEYCHAIN
    homes.pipes.locked = False
    server.advance(310)
    server.override["self"] = (503, {"error": "unavailable"})
    assert homes.tick("Two") == State.RETRY and server.calls["pull"] == pulls
    del server.override["self"]
    server.advance()
    server.override["lookup"] = (503, {"error": "unavailable"})
    assert homes.tick("Two", restart=True) == State.RETRY
    assert not homes.received() and not server.calls["refuse"] and not server.calls["ack"]
    del server.override["lookup"]
    server.advance(61)  # Still inside the first lease. Do not await re-delivery.
    assert homes.tick("Two") == State.READY and len(homes.received()) == 1
    assert not server.rows


def test_locked_after_pull_resumes_sealed_in_memory_and_acks_late(homes):
    homes.start()
    homes.send()
    server = homes.relay
    server.after["pull"] = lambda: setattr(homes.pipes, "locked", True)
    assert homes.tick("Two") == State.KEYCHAIN and not server.calls["refuse"]
    row, = server.rows.values()
    token = row.row["lease_token"]
    server.advance(301)
    homes.pipes.locked = False
    assert homes.tick("Two") == State.READY and len(homes.received()) == 1
    assert row.row["lease_token"] == token and not server.rows


def test_unmatched_restore_never_replaces_or_refuses(homes):
    homes.start()
    homes.send()
    homes.tick("One")
    homes.use("Two")
    original = identity.mail_key_path().read_bytes()
    identity.mail_key_path().unlink()
    pulls = homes.relay.calls["pull"]
    assert homes.tick("Two") == State.OWNER
    identity.install_candidate(identity.create_candidate())  # Restored a different, working pair for this same name.
    assert homes.tick("Two", restart=True) == State.OWNER
    assert homes.relay.calls["pull"] == pulls and not homes.pipes.calls["open"]
    identity.mail_key_path().write_bytes(original)
    assert homes.tick("Two", restart=True) == State.READY
    assert len(homes.received()) == 1 and not homes.relay.calls["refuse"]


def test_off_unpaired_and_missing_relay_are_helper_free(homes):
    server = homes.relay
    homes.switch_off("One")
    one = homes.use("One")
    assert ExchangeWork(one.engine, None).scan(limit=1, occupied=set(), cursor=None) == ([], False)
    assert homes.tick("One") == State.OFF
    homes.use("Two")
    config = V2Config.load()
    config.remote_access.vibe_cloud.enabled = False
    config.save()
    assert homes.tick("Two") == State.UNPAIRED
    assert not homes.pipes.calls and not server.calls
    config.remote_access.vibe_cloud.enabled = True
    config.save()
    server.override["get"] = 404, b"not deployed"
    assert homes.tick("Two") == State.ABSENT
    server.advance(3599)
    assert homes.tick("Two", restart=True) == State.ABSENT
    assert server.calls == {"get": 1} and not homes.pipes.calls
    server.advance(1)
    assert homes.tick("Two") == State.ABSENT and server.calls == {"get": 2}


def test_a3_malformed_inner_fields_are_not_ambiguous_leases(homes):
    homes.start()
    server = homes.relay
    key = server.keys["Two"].key_id
    server.override["pull"] = 200, (f'{{"letters":[{{"id":"{uid()}","key_id":"{key}","lease_token":"{uid()}",'
        f'"sealed":"x","sealed":"y","letter_id":"{uid()}"}}],"poll_after_seconds":30}}').encode()
    homes.tick("Two")
    assert homes.pipes.calls["open"] == server.calls["refuse"] == 1
    base = dict(id=uid(), lease_token=uid(), key_id=key, sealed="x", letter_id=uid())
    for rows in ([base, base], [dict(base, key_id=server.keys["One"].key_id)], [dict(base, lease_token=None)]):
        server.override["pull"] = 200, dict(letters=rows, poll_after_seconds=30)
        assert homes.tick("Two", restart=True) == State.RETRY
    assert homes.pipes.calls["open"] == server.calls["refuse"] == 1 and not server.calls["ack"]


def test_reject_crossed_and_unbounded_answers(homes):
    homes.start()
    server = homes.relay
    relay = Relay(("https://backend.test", "One", server.devices["One"]), lambda: None)
    key = server.keys["One"].key_id
    receipts = [Receipt(uid(), uid(), None), Receipt(uid(), uid(), None)]
    server.override["ack"] = 200, dict(results=[dict(id=r.id, status=200) for r in reversed(receipts)])
    with pytest.raises(RelayError, match="malformed"):
        relay.settle(key, receipts)
    for status, answer in [(200, b" " * 1_572_865), (302, {}), (200, b'{"letters":[],"letters":[],"poll_after_seconds":30}'),
                           (200, {"letters": [], "poll_after_seconds": True})]:
        server.override["pull"] = status, answer
        with pytest.raises(RelayError, match="malformed"):
            relay.pull(key)
    server.override["lookup"] = 200, asdict(server.keys["One"])
    with pytest.raises(RelayError, match="malformed"):
        relay.lookup(label="two")
    server.override["send"] = 429, {"error": "rate_limited"}
    with pytest.raises(RelayError) as failure:
        relay.send(key, server.keys["Two"], uid(), "x")
    assert failure.value.code == Failure.LIMIT and failure.value.retry_after == 73


def test_update_overlap_owns_both_registration_and_disposition(homes):
    # A separate interpreter must miss the cross-process try-lock before it
    # could provision another candidate, or answer a shared lease a second time.
    code = """
import sys
from storage.db import get_cached_sqlite_engine
from core.mail_exchange import MailExchange
from vibe import remote_access
remote_access._normalize_pairing_backend_url = lambda _: sys.exit(3)
assert MailExchange(get_cached_sqlite_engine()).tick() == 2
"""
    attempts = []

    def overlap():
        child = subprocess.run([sys.executable, "-c", code], timeout=25, check=True)
        attempts.append(child.returncode)

    homes.relay.after.update(get=overlap, ack=overlap)
    homes.start()
    homes.send()
    homes.tick("Two")
    homes.tick("Two", restart=True)
    assert attempts == [0, 0] and homes.pipes.calls["provision"] == 2
    assert homes.relay.calls["ack"] == 1 and len(homes.received()) == 1


def test_boundaries_recheck_pairing_and_switch_before_release(homes):
    homes.start()
    homes.send()
    server = homes.relay

    def repair():
        config = V2Config.load()
        config.remote_access.vibe_cloud.instance_secret = server.devices["Two"] = uid()
        config.save()

    prior = server.keys["Two"]
    server.after["lookup"] = repair  # The open has returned but admission is no longer valid.
    assert homes.tick("Two") == State.UNPAIRED
    assert not homes.received() and not server.calls["ack"] and not server.calls["refuse"]
    server.advance(121)
    assert homes.tick("Two") == State.READY
    assert server.live("Two") and server.keys["Two"] == prior and len(homes.received()) == 1
    assert homes.pipes.calls["provision"] == 2
    homes.send()
    server.after["pull"] = lambda: homes.switch_off("Two")
    opens = homes.pipes.calls["open"]
    homes.tick("Two")
    assert homes.pipes.calls["open"] == opens and len(server.rows) == 1
    assert homes.tick("Two") == State.OFF and not server.live("Two")


def test_off_settles_pending_batch_before_withdrawal(homes):
    homes.start()
    homes.send()
    homes.send("absent")
    server = homes.relay
    server.losses["ack"] = "before"
    assert homes.tick("Two") == State.RETRY and len(server.rows) == 2
    homes.switch_off("Two")
    assert homes.tick("Two") == State.OFF
    assert not server.rows and not server.live("Two") and len(server.notes) == 1
    assert server.calls["ack"] == 2 and server.calls["refuse"] == server.calls["delete"] == 1


@pytest.mark.parametrize("status,code,expected", [
    (409, "rebind_required", State.REBIND), (401, "invalid_device_secret", State.AUTH),
    (503, "unavailable", State.RETRY), (404, "not_found", State.ABSENT),
])
def test_unavailable_before_registration_keeps_local_mail(homes, status, code, expected):
    server = homes.relay
    server.override["get"] = status, {"error": code}
    assert homes.tick("One") == expected
    assert homes.send().outcome == Outcome.UNAVAILABLE
    assert server.calls == {"get": 1} and not homes.pipes.calls
    local = MailStore(homes.use("One").engine)
    assert local.create("ses_alice", "bob", "local", "works").route == "local"
    assert local.read_unread("bob", 1, "ses_bob")[0].body == "works"


def test_existing_slot_and_empty_directory_are_not_permission_to_rotate(homes):
    homes.start()
    server = homes.relay
    original = server.keys["Two"]
    del server.keys["Two"], server.registered["Two"]
    assert homes.tick("Two", restart=True) == State.READY and server.keys["Two"] == original
    del server.keys["Two"], server.registered["Two"]
    server.override["put"] = 409, {"error": "new_key_required"}
    assert homes.tick("Two", restart=True) == State.OWNER
    puts = server.calls["put"]
    server.advance(3600)
    assert homes.tick("Two", restart=True) == State.OWNER and server.calls["put"] == puts
    assert homes.pipes.calls["provision"] == 2 and not identity.read_snapshot().candidate


def test_send_backoff_does_not_delay_incoming_or_extend_deadline(homes):
    homes.start()
    server = homes.relay
    server.override["send"] = 429, {"error": "rate_limited"}
    pending = homes.send()
    assert pending.outcome == Outcome.WAITING and pending.letter_id
    server.advance(72)
    homes.tick("One")
    assert server.calls["send"] == 1 and server.calls["pull"] == 3
    server.advance(1)
    homes.tick("One")
    assert server.calls["send"] == 2
    server.advance(86400)
    server.override["get"] = 503, {"error": "unavailable"}
    homes.tick("One", restart=True)
    assert homes.use("One").status("ses_alice", pending.letter_id).outcome == Outcome.GIVEN_UP
    assert server.calls["send"] == 2


def test_state_notes_and_key_change_relookup(homes):
    homes.start()
    server = homes.relay
    server.registered["One"] = "earlier"
    assert homes.send().outcome == Outcome.ACCEPTED and server.live("One")
    assert server.calls["send"] == 2 and server.calls["put"] == 3
    for _ in range(500):
        key = uid()
        server.notes[key] = ("One", dict(id=key, letter_id=uid(), reason="expired"))
    assert homes.send().outcome == Outcome.ACCEPTED and not server.notes
    assert server.calls["kept"] == 8
    homes.use("Two")
    candidate = identity.create_candidate()
    rotated = candidate.candidate
    server.after["lookup"] = lambda: server.keys.update(Two=type(server.keys["Two"])(
        "Two", "two", rotated.seal_key, rotated.sign_key, rotated.key_id))
    calls = server.calls["send"]
    assert homes.send().outcome == Outcome.HELD and server.calls["send"] == calls
    assert len(server.rows) == 2


def test_sender_checked_once_per_pull_and_first_note_wins(homes):
    homes.start()
    server = homes.relay
    sent = homes.send()
    homes.send()
    lookups = server.calls["lookup"]
    homes.tick("Two")
    assert len(homes.received()) == 2 and server.calls["lookup"] == lookups + 1
    homes.send()
    homes.tick("Two")
    assert server.calls["lookup"] == lookups + 4
    for reason in ("expired", "key_replaced"):
        key = uid()
        server.notes[key] = ("One", dict(id=key, letter_id=sent.letter_id, reason=reason))
    homes.tick("One")
    assert not server.notes and homes.use("One").status("ses_alice", sent.letter_id).outcome == Outcome.EXPIRED


@pytest.mark.parametrize("code,outcome", [("no_mailbox", Outcome.NO_MAILBOX), ("mailbox_full", Outcome.MAILBOX_FULL)])
def test_terminal_send_reasons(homes, code, outcome):
    homes.start()
    homes.relay.override["send"] = (404 if code == "no_mailbox" else 409), {"error": code}
    result = homes.send()
    assert result.outcome == outcome and result.letter_id
    homes.tick("One")
    assert homes.relay.calls["send"] == 1 and not homes.relay.rows


def test_retry_by_identity_not_reallocated_name(homes):
    from dataclasses import replace

    homes.start()
    server = homes.relay
    server.losses["send"] = "before"
    sent = homes.send()
    assert sent.outcome == Outcome.WAITING
    server.keys["Two"] = replace(server.keys["Two"], label="renamed")
    server.advance()
    assert homes.tick("One") == State.READY
    assert homes.use("One").status("ses_alice", sent.letter_id).outcome == Outcome.ACCEPTED
    row, = server.rows.values()
    assert row.to == "Two" and row.row["letter_id"] == sent.letter_id


def _hold_after_rotation(homes):
    homes.start()
    homes.send()
    homes.tick("Two")
    homes.use("One")
    identity.install_candidate(identity.create_candidate())
    del homes.relay.keys["One"], homes.relay.registered["One"]
    assert homes.tick("One", restart=True) == State.READY
    assert homes.send().outcome == Outcome.ACCEPTED
    assert homes.tick("Two") == State.READY and len(homes.received()) == 1
    binding = Binding("https://backend.test", "Two")
    return PeerMailStore(MailStore(homes.use("Two").engine), binding, "two")


def test_approved_hold_survives_restart_without_second_disposition(homes):
    store = _hold_after_rotation(homes)
    owner = _owner(store)
    question, = owner.questions()
    owner.approve(question.id, homes.relay.keys["One"])
    before = homes.relay.calls["ack"]
    assert homes.tick("Two", restart=True) == State.READY
    assert not store.ready_holds() and len(homes.received()) == 2
    assert homes.relay.calls["ack"] == before


@pytest.mark.parametrize("held", [False, True])
def test_foreign_slot_needs_owner_only_if_it_would_strand_held_mail(homes, held):
    if held:
        _hold_after_rotation(homes)
    else:
        homes.start()
    homes.use("Two")
    previous = identity.mail_key_path().read_bytes()
    config = V2Config.load()
    cloud = config.remote_access.vibe_cloud
    cloud.instance_id = "Third"
    cloud.instance_secret = homes.relay.devices["Third"] = uid()
    cloud.public_url = "https://third-app.example.test"
    config.save()
    if held:
        assert homes.tick("Two") == State.OWNER and identity.mail_key_path().read_bytes() == previous
        assert not homes.relay.live("Third")
    else:
        assert homes.tick("Two") == State.READY and homes.relay.live("Third")
        assert identity.read_snapshot().current.instance_id == "Third"


@pytest.mark.asyncio
async def test_runtime_lane_wake_and_stop(homes):
    service = homes.use("One")
    supervisor = RuntimeWorkSupervisor(reconcile_interval=3600)
    work = ExchangeWork(service.engine, supervisor)
    token = supervisor.register(RuntimeWorkLane.MAIL_EXCHANGE, work)
    loop = asyncio.get_running_loop()
    pulled = asyncio.Event()
    signal = lambda: loop.call_soon_threadsafe(pulled.set)
    homes.relay.after["pull"] = signal
    try:
        await supervisor.activate()
        await asyncio.wait_for(pulled.wait(), 5)
        for _ in range(100):
            if work._timer:
                break
            await asyncio.sleep(0.01)
        assert work._timer and work.service.state == State.READY
        work._timer.cancel()
        pulled.clear()
        homes.relay.after["pull"] = signal
        work._watch_sleep(0)  # Wall time advanced, but the poll timer has not.
        await asyncio.wait_for(pulled.wait(), 5)
        assert homes.relay.calls["pull"] == 2
    finally:
        work.stop()
        await supervisor.unregister(token)
        await supervisor.stop()
    assert work.service.stop.is_set() and work._timer.cancelled()
