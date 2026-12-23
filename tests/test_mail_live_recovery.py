"""Generated long-lived histories: check what the owner sees *before* retries hide defects."""
from __future__ import annotations

import random
from datetime import timedelta

import pytest

from core import mail_state
from core.mail_exchange import State
from core.mail_peer import Wait
from core.mail_relay import Relay
from tests.test_mail_exchange import Outcome, _hold_after_rotation, homes as homes
from tests.test_mail_recovery_histories import _approve, _pair, _previous_build
from tests.test_mail_registration import _ask, _backup_and_change_directory, _held, owner as owner
from vibe import mail_custody as custody, mail_identity as identity


_LIVE = ("lost-proof", "split-fault", "foreign", "predecessor", "limit", "approval", "asleep", "helper",
         "beside", "orphan", "locked", "absent", "restore", "unreadable", "quota", "rebind")


@pytest.mark.parametrize("seed", range(len(_LIVE) * 2), ids=lambda n: f"{_LIVE[n % len(_LIVE)]}-{n}")
async def test_generated_live_recovery(homes, owner, monkeypatch, seed):
    """Constrain the incident, vary time, count and fault placement. Never force a final restart."""
    case = _LIVE[seed % len(_LIVE)]
    rng = random.Random(5309 + seed)
    store = _hold_after_rotation(homes)
    n = rng.randint(2, 4)
    for _ in range(n - 1):
        assert homes.send().outcome == Outcome.ACCEPTED
    homes.tick("Two")
    assert _approve(homes, store) == n
    path = identity.mail_key_path()
    old = path.read_bytes()
    old_slot = identity.read_snapshot().current
    server = homes.relay
    name = "Two"
    readable = True
    history = []

    async def step(seconds=0, *, line=None, working=False, result=None):
        server.advance(seconds)
        homes.tick("Two")
        view, status = await owner()
        history.append((seconds, view["line"], view["working"], view["result"]))
        assert status == 200 and view["enabled"], (case, history)
        assert history[-1][1:] == (line, working, result), (case, history)
        assert bool(view["seen"]) == (not working and line in ("key_gone", "letters_left")), (case, history)
        if readable:
            assert len(homes.received()) + len(store.ready_holds()) == n + 1, (case, history)
        return view

    if case in ("lost-proof", "split-fault", "approval", "predecessor"):
        # The directory accepted the pair. Exercise both sides of promotion.
        pending = identity.create_candidate()
        relay = Relay(("https://backend.test", name, server.devices[name]), lambda: None)
        relay.put(server.state[name], pending.candidate, identity.attest_snapshot(pending))
        if case == "predecessor":
            # A restored working file without a replacement receipt is not
            # authority to discard even the approvals it cannot open.
            before = store.ready_holds()
            _previous_build(homes)
            await step()
            assert store.ready_holds() == before
        elif case == "approval":
            await step()
            assert len(homes.received()) == n + 1
        else:
            # Either all opens fail in one interval ending before the final
            # proof, or an open succeeds between otherwise failing calls.
            attempts = 0
            good = rng.randrange(2, n + 1)

            def intermittent(path, operation, request):
                nonlocal attempts
                if request.get("slot", {}).get("key_id") == old_slot.key_id:
                    attempts += 1
                    if case == "lost-proof" and attempts <= n + 1:
                        raise custody.SlotUnavailable()
                    if case == "split-fault" and attempts != good + 1:
                        raise custody.SlotUnavailable()
                return homes.pipes(path, operation, request)

            with monkeypatch.context() as patch:
                patch.setattr(custody, "_call", intermittent)
                await step()
            assert attempts >= 2 and identity.read_snapshot().current == old_slot
    elif case == "beside":
        pending = identity.create_candidate()
        await step()
        before = server.calls.copy()
        for _ in range(rng.randint(3, 7)):
            await step(rng.randint(30, 55))
        assert (server.calls["get"], server.calls["put"]) == (before["get"], before["put"])
        assert identity.read_snapshot().candidate == pending.candidate
        if seed < len(_LIVE):
            await step(3601)
            assert server.calls["get"] == before["get"] + 1
        else:
            # A delayed PUT landed. The next pull reports the conflict;
            # the following tick must reconcile without waiting an hour.
            relay = Relay(("https://backend.test", name, server.devices[name]), lambda: None)
            relay.put(server.state[name], pending.candidate, identity.attest_snapshot(pending))
            await step(35)
            await step(35)
            assert identity.read_snapshot().current == pending.candidate
    elif case in ("helper", "unreadable", "locked"):
        def missing(*args):
            if case == "locked":
                raise custody.MailCustodyError(authorization_required=True)
            if case == "helper":
                raise custody.MailCustodyError()
            raise custody.SlotUnavailable()

        with monkeypatch.context() as patch:
            patch.setattr(custody, "_call", missing)
            label = "allow" if case == "locked" else None
            await step(30, line=label)
            await step(35, line=label)
            await step(650, line=label or "unreadable")
            if case == "unreadable":
                await step(86401, line="key_gone")
                await _ask(owner)
        if case == "unreadable":
            await step(1, result="unchanged")
    elif case in ("foreign", "orphan"):
        readable = False
        if case == "foreign":
            name = "Third"
            _pair(homes, name)
            await step(line="letters_left")
        else:
            server.retire(name)
            path.unlink()
            await step(line="key_gone")
        await _ask(owner)
        if case == "foreign":
            with monkeypatch.context() as patch:
                patch.setitem(server.override, "put", (403, {"error": "forbidden"}) if seed < 16 else
                              (400, {"error": "invalid_request"}))
                await step(1)
            assert not _held(homes)
            with homes.use("Two").engine.connect() as conn:
                assert not mail_state.approvals_paused(conn)
    else:
        good = _backup_and_change_directory(homes)
        seen = await _ask(owner)
        delay = rng.randint(601, 810)
        if case == "asleep":
            view = await step(delay, line="key_gone", result="unchanged")
            assert view["seen"] and view["seen"] != seen
        elif case == "restore":
            path.write_bytes(good)
            await step(1, result="unchanged")
            path.write_bytes(old)
            await step(960, line="key_gone")
        elif case in ("absent", "rebind"):
            line = "not_offered" if case == "absent" else "pair_again"
            with monkeypatch.context() as patch:
                patch.setitem(server.override, "get", (404, b"missing") if case == "absent" else
                              (409, {"error": "rebind_required"}))
                await step(1, line=line, working=True)
                await step(delay, line=line, result="unchanged")
        elif case in ("limit", "quota"):
            with monkeypatch.context() as patch:
                if case == "limit":
                    patch.setitem(server.override, "put", (429, {"error": "rate_limited"}))
                else:
                    patch.setattr(type(store), "open_budget", lambda self: Wait(server.now + timedelta(minutes=1)))
                await step(1, line="key_gone", working=True)
            assert not (await owner())[0]["result"]

    # Only an expired or superseded request needs another decision. Check
    # the live offer first; never let a second click mask a rejected retry.
    if case in ("asleep", "restore", "absent", "rebind"):
        view = await step(3601, line="key_gone")
        assert view["seen"] and view["seen"] != seen
        assert await owner(seen=view["seen"]) == ({}, 202)
    server.advance(1 if case in ("asleep", "restore", "absent", "rebind", "orphan") else 3601)
    state = homes.tick("Two")
    view, status = await owner()
    assert status == 200 and view["result"] is None, (case, history)
    assert state == State.READY and view["line"] is None and not view["working"], (case, history)
    saved = identity.read_snapshot()
    assert server.live(name) and saved.current.key_id == server.keys[name].key_id
    if case == "predecessor":
        assert store.ready_holds() == before
    else:
        assert not _held(homes)
        if readable:
            assert len(homes.received()) == n + 1, (case, history)
