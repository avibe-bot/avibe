"""Recovery properties with real slot files, SQLite, service, and owner decisions.

A step-by-step crash test cannot expose two-helper interleavings or tell what a
predecessor did between two writes. Generate those histories separately. The
oracle observes the directory, received letters and remaining ciphertext, not
phase names or the service's count of what it thinks it opened.
"""
from __future__ import annotations

import random
import sqlite3
from contextlib import closing

import pytest
from sqlalchemy import event, select
from sqlalchemy.engine import Engine
from sqlalchemy.exc import OperationalError

from config.v2_config import V2Config
from core import mail_state
from core.mail_exchange import State, _Round
from core.mail_registration import Registration
from core.mail_relay import Relay, RelayError
from storage import models
from tests.mail_relay_double import uid
from tests.test_mail_exchange import Outcome, _hold_after_rotation, homes as homes
from tests.test_mail_peer import _owner
from tests.test_mail_registration import _ask, _backup_and_change_directory, _held, owner as owner
from vibe import mail_custody as custody, mail_identity as identity


class Stop(BaseException):
    """Leave the durable effects of all preceding operations in place."""


def _approve(homes, store):
    peer = homes.relay.keys["One"]
    _owner(store).approve(peer.instance_id, peer.key_id, peer.label, peer)
    return len(store.ready_holds())


def _fault(homes, patch, start, length):
    calls = []

    def helper(path, op, request):
        calls.append(op)
        if start <= len(calls) < start + length:
            raise custody.SlotUnavailable()
        return homes.pipes(path, op, request)

    patch.setattr(custody, "_call", helper)
    return calls


@pytest.mark.parametrize("already_committed", [False, True])
async def test_every_contiguous_helper_failure_preserves_all_approved_plaintext(homes, owner, monkeypatch, already_committed):
    store = _hold_after_rotation(homes)
    assert homes.send().outcome == Outcome.ACCEPTED
    homes.tick("Two")
    assert _approve(homes, store) == 2
    _backup_and_change_directory(homes)
    pending = identity.create_candidate()
    if already_committed:
        relay = Relay(("https://backend.test", "Two", homes.relay.devices["Two"]), lambda: None)
        relay.put(homes.relay.state["Two"], pending.candidate, identity.attest_snapshot(pending))
    else:
        assert homes.tick("Two", restart=True) == State.OWNER
        await _ask(owner)
    home = homes.use("Two")
    path = identity.mail_key_path()
    before = path.read_bytes()
    # Snapshot only the fixture DB. Stop immediately before the irreversible
    # operation, so every run sees the same directory, slots and approvals.
    with closing(sqlite3.connect(":memory:")) as fixture:
        with home.engine.connect() as conn:
            conn.connection.driver_connection.backup(fixture)
        reached = False

        def irreversible(*args, **kwargs):
            nonlocal reached
            reached = True
            raise Stop

        if already_committed:
            monkeypatch.setattr(identity, "_publish", irreversible)
        else:
            monkeypatch.setattr(Relay, "put", irreversible)
        # A longer outage than the final helper call of a failed attempt has
        # exactly the same trace. Enumerate all distinct intervals, including
        # the no-fault trace and cases where failing adds new calls.
        start = 1
        while True:
            length = 1
            while True:
                with home.engine.connect() as conn:
                    fixture.backup(conn.connection.driver_connection)
                # Replay the same instant and fresh relay quota for every
                # interval. Do not let the ten-minute decision expire.
                homes.relay.buckets.clear()
                reached = False
                with monkeypatch.context() as patch:
                    calls = _fault(homes, patch, start, length)
                    try:
                        homes.tick("Two", restart=True)
                    except Stop:
                        pass
                assert path.read_bytes() == before
                if reached:
                    assert not store.ready_holds() and len(homes.received()) == 3, (start, length, calls)
                assert len(homes.received()) + len(store.ready_holds()) == 3, (start, length, calls)
                if len(calls) < start + length:
                    break
                length += 1
                assert length < 32
            if len(calls) < start:
                assert reached, (start, length, calls)
                break
            start += 1
            assert start < 32


def _interrupt(patch, target, method, occurrence):
    original = getattr(target, method)
    attempts = 0

    def after(*args, **kwargs):
        nonlocal attempts
        result = original(*args, **kwargs)
        attempts += 1
        if attempts == occurrence:
            raise Stop
        return result

    patch.setattr(target, method, after)


def _previous_build(homes):
    # A predecessor knows the original two-slot format but neither the
    # decision nor the cleanup. Only simulate what it can actually publish.
    try:
        saved = identity.read_snapshot()
    except (identity.MailIdentityUnavailableError, ValueError):
        return
    candidate = saved.candidate
    if not candidate:
        return
    name = saved.scope.instance_id
    remote = homes.relay.keys.get(name)
    if remote and remote.key_id == candidate.key_id:
        identity.install_candidate(saved)
    elif not remote and not saved.current:
        relay = Relay(("https://backend.test", name, homes.relay.devices[name]), lambda: None)
        try:
            relay.put(homes.relay.state.get(name, "none"), candidate, identity.attest_snapshot(saved))
        except RelayError:
            return  # The next installation must ask what actually happened.
        identity.install_candidate(saved)


def _pair(homes, name):
    config = V2Config.load()
    cloud = config.remote_access.vibe_cloud
    cloud.instance_id = name
    cloud.public_url = f"https://{name.lower()}-app.example.test"
    cloud.instance_secret = homes.relay.devices[name] = uid()
    cloud.session_secret = uid()
    config.save()


# The six process kills exercise whole steps. Also interrupt each durable
# journal transition, publication, hold release, remote commit and cleanup.
_WRITES = [(Registration, "_save", i) for i in range(1, 6)] + [
    (identity, "_publish", 1), (identity, "_publish", 2), (_Round, "release", 1),
    (Relay, "put", 1), (Registration, "_cleanup", 1), (Registration, "_finish", 1),
]


@pytest.mark.parametrize("operation,nth", [("COMMIT", 1), ("COMMIT", 3), ("COMMIT", 5),
                                           ("DELETE FROM mail_held", 1), ("INSERT INTO mail_letters", 2)])
async def test_one_sql_failure_during_replacement_never_loses_an_approval(homes, owner, operation, nth):
    # Sample the full SQL sweep at transactions and both letter boundaries.
    # A process cut after a successful operation cannot exercise a rollback.
    store = _hold_after_rotation(homes)
    assert homes.send().outcome == Outcome.ACCEPTED
    homes.tick("Two")
    assert _approve(homes, store) == 2
    _backup_and_change_directory(homes)
    await _ask(owner)
    count = 0

    def fail(sql):
        nonlocal count
        if sql.startswith(operation):
            count += 1
            if count == nth:
                raise OperationalError(operation, None, sqlite3.OperationalError("disk I/O error"))

    def statement(conn, cursor, sql, params, context, many):
        fail(sql)

    def commit(conn):
        fail("COMMIT")

    event.listen(Engine, "before_cursor_execute", statement)
    event.listen(Engine, "commit", commit)
    try:
        homes.tick("Two", restart=True)
    finally:
        event.remove(Engine, "before_cursor_execute", statement)
        event.remove(Engine, "commit", commit)
    assert count >= nth
    assert len(homes.received()) + len(store.ready_holds()) == 3
    for delay in (130, 130, 130, 700, 1000):
        homes.relay.advance(delay)
        if homes.tick("Two", restart=True) == State.READY:
            break
    assert len(homes.received()) == 3 and not _held(homes)
    assert (await owner())[0]["line"] is None and not identity.read_snapshot().candidate


@pytest.mark.parametrize("seed", range(2 * len(_WRITES) + 4))
async def test_recovery_converges_across_generated_histories(homes, owner, monkeypatch, seed):
    rng = random.Random(10831 + seed)
    store = _hold_after_rotation(homes)
    keys = homes.relay.keys
    shape = ("older", "whole", "missing", "damaged", "foreign")[seed % 5]
    if seed >= 2 * len(_WRITES):
        shape = "stranded" if seed < 2 * len(_WRITES) + 2 else "first-pair"
    approved = bool(seed % 2)
    count = 0
    if approved:
        for _ in range(rng.randint(1, 3)):
            assert homes.send().outcome == Outcome.ACCEPTED
        homes.tick("Two")
        count = _approve(homes, store)
        assert count >= 2
    def sealed():
        with homes.use("Two").engine.connect() as conn:
            return {row.letter_id: row for row in conn.execute(select(models.mail_held))}

    initial = remaining = sealed()
    assert initial
    path = identity.mail_key_path()
    original = path.read_bytes()
    name = "Two"
    if shape == "older":
        _backup_and_change_directory(homes)
    elif shape in ("foreign", "stranded"):
        if shape == "stranded":
            path.unlink()
        name = "Third"
        _pair(homes, name)
    elif shape == "first-pair":
        # A predecessor published a first pair despite holds in an older DB.
        # Its answer was lost before the file was promoted. Nobody consented.
        path.unlink()
        homes.relay.retire(name)
        pair = identity.create_candidate()
        relay = Relay(("https://backend.test", name, homes.relay.devices[name]), lambda: None)
        relay.put(homes.relay.state[name], pair.candidate, identity.attest_snapshot(pair))
    elif shape == "missing":
        path.unlink()
    elif shape == "damaged":
        path.write_bytes(b"not a slot")
    if shape != "first-pair" and name in keys and rng.randrange(2):
        homes.relay.retire(name)
    readable = approved and shape in ("older", "whole")
    enabled = True
    windows = []
    # Track externally observable losses independently of the local journal.
    # A stale click may fail; it must not report unchanged after a cutover.
    decision = None
    confirmed = set()
    actions = ["pair", "previous", "off", "on", "lost", "limit", "click", "second", "restart", "fault"]
    rng.shuffle(actions)
    # Bias toward crossing every cut, not merely exercising the happy path
    # after an initial fault. The suffix then races a restart/older build.
    actions = ["observe", "click", "cut"] + actions + ["cut", "previous", "restart"]
    history = []

    async def observe():
        nonlocal decision, remaining
        # A hold may go on an answer, on its own expiry, or by a replacement
        # decision. An unrelated first registration is none of those things.
        current = sealed()
        if decision and keys.get(name) and keys[name] != decision[0]:
            # The directory committed before the cut. Off hides working but
            # cannot undo that owner's decision or the subsequent cleanup.
            confirmed.update(remaining)
        for letter in remaining.keys() - current.keys():
            old = remaining[letter]
            expired = old.state == "aging" and old.expires_at <= homes.relay.now.isoformat()
            assert decision or letter in confirmed or expired or (approved and old.state == "ready"), history
        if shape in ("stranded", "first-pair"):
            assert current == initial, history
        remaining = current
        view, status = await owner()
        assert status == 200 and view["enabled"] == enabled, history
        if not enabled:
            assert view["line"] is None and not view["working"], history
        if view["seen"]:
            assert view["line"] in ("key_gone", "letters_left") and not view["working"], history
            windows.append(view["seen"])
        if view["result"] == "unchanged" and decision:
            old, waiting = decision
            assert keys.get(name) == old, history
            if shape == "foreign" and waiting:
                assert _held(homes), history
        if not view["working"]:
            decision = None
        return view

    async def click(token):
        nonlocal decision
        before = keys.get(name), bool(_held(homes))
        _, status = await owner(seen=token)
        assert status in (202, 409), history
        if status == 202 and not decision:
            decision = before

    for action in actions:
        history.append(action)
        homes.relay.advance(70)
        if action == "pair":
            _pair(homes, name)
        elif action in ("off", "on"):
            enabled = action == "on"
            await owner(enabled=enabled)
        elif action == "previous":
            if enabled:
                _previous_build(homes)
        elif action == "lost":
            homes.relay.losses["put"] = rng.choice(("before", "after"))
        elif action in ("click", "second"):
            if windows:
                await click(windows[0 if action == "second" else -1])
        else:
            with monkeypatch.context() as patch:
                if action == "fault":
                    _fault(homes, patch, rng.randint(1, 6), rng.randint(1, 7))
                elif action == "cut":
                    _interrupt(patch, *_WRITES[seed % len(_WRITES)])
                elif action == "limit":
                    patch.setitem(homes.relay.override, "put", (429, {"error": "rate_limited"}))
                try:
                    homes.tick("Two", restart=action == "restart")
                except Stop:
                    assert action == "cut"
        await observe()
        if enabled and readable:
            assert len(homes.received()) + len(store.ready_holds()) == count + 1, history

    # With faults gone, give consent only for fresh offers. Do not repair the
    # file, edit the journal or manufacture an acknowledgement for the worker.
    homes.relay.losses.clear()
    await owner(enabled=True)
    enabled = True
    delay = 1
    for _ in range(10):
        homes.relay.advance(delay)
        state = homes.tick("Two")
        view = await observe()
        delay = 1 if view["seen"] else 960
        if view["seen"]:
            await click(view["seen"])
        elif state == State.READY and not view["working"]:
            break
    saved = identity.read_snapshot()
    assert state == State.READY and view["line"] is None and not view["working"], history
    assert saved.current and saved.current.key_id == keys[name].key_id and homes.relay.live(name), history
    with homes.use("Two").engine.connect() as conn:
        assert not mail_state.approvals_paused(conn)
        for binding, key in conn.execute(select(models.mail_held.c.local_instance_id, models.mail_held.c.recipient_key_id)):
            if shape == "stranded":
                assert binding == "Two" and name == "Third", history
            elif shape == "first-pair":
                assert binding == name and key != saved.current.key_id, history
            else:
                assert (binding, key) == (name, saved.current.key_id), history
    if readable:
        assert len(homes.received()) == count + 1, history
    if shape == "whole" and not homes.relay.retired.get(name):
        assert path.read_bytes() == original, history
