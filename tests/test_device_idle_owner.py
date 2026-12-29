"""Modern owner publication and receipts over the real pairing/SQLite writers."""
import asyncio
import threading
from contextlib import contextmanager
from uuid import uuid4

import pytest

from tests.test_device_idle_owner_store import signed
from tests.test_device_session_receipts import receipt_owner  # noqa: F401

pytestmark = pytest.mark.asyncio


async def modern_open(h, admitted, epoch=None):
    return await h.open(epoch=epoch or str(uuid4()), counter=admitted["counter"], idle=True)


async def test_cancel_during_staged_epoch_write_preserves_current_owner(receipt_owner, monkeypatch):
    from avibe_device import continuity

    h = receipt_owner
    old = await modern_open(h, signed(h.store, h.board))
    await h.owner.idle_connected(h.peer, old.id)
    with h.store._locked():
        revision = continuity.verified_revision(h.store.path, h.store._read())
    admitted = signed(h.store, h.board)
    reached = asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()
    actual = continuity.stage

    def staged(*args):
        slot = actual(*args)
        loop.call_soon_threadsafe(reached.set)
        assert release.wait(5)
        return slot

    monkeypatch.setattr(continuity, "stage", staged)
    opening = asyncio.create_task(modern_open(h, admitted))
    try:
        await asyncio.wait_for(reached.wait(), 4)
        opening.cancel()
        await asyncio.sleep(0)  # Let the cancellation fence reach the owner worker.
        assert not opening.done()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(opening, 4)
    finally:
        release.set()
        await asyncio.gather(opening, return_exceptions=True)
    assert h.owner.conversations == {old.id: old} and old.online and not old.closed
    assert h.store.active(old.binding.binding_id, old.binding.generation, old.epoch)
    with h.store._locked():
        assert continuity.verified_revision(h.store.path, h.store._read()) == revision


async def test_cancel_after_modern_publish_does_not_revoke_more_recent_owner(receipt_owner, monkeypatch):
    h = receipt_owner
    prior = await modern_open(h, signed(h.store, h.board))
    published, exited = asyncio.Event(), asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()
    bound = h.owner._bound
    first = True

    @contextmanager
    def pause(*args, **kwargs):
        nonlocal first
        with bound(*args, **kwargs) as value:
            yield value
        if first and kwargs.get("binding_id"):
            first = False
            loop.call_soon_threadsafe(published.set)
            try:
                assert release.wait(5)
            finally:
                loop.call_soon_threadsafe(exited.set)

    monkeypatch.setattr(h.owner, "_bound", pause)
    opening = asyncio.create_task(modern_open(h, signed(h.store, h.board)))
    try:
        await asyncio.wait_for(published.wait(), 4)
        [candidate] = h.owner.conversations.values()
        assert prior.closed and candidate is not prior
        newer = await modern_open(h, signed(h.store, h.board))
        opening.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(opening, 4)
        assert candidate.closed and not newer.closed
        assert h.owner.conversations == {newer.id: newer}
        assert h.store.active(newer.binding.binding_id, newer.binding.generation, newer.epoch)
    finally:
        release.set()
        await asyncio.gather(opening, return_exceptions=True)
        await asyncio.wait_for(exited.wait(), 4)


async def test_modern_wrong_playback_and_old_epoch_receipts_cannot_settle(receipt_owner):
    h = receipt_owner
    old = await modern_open(h, signed(h.store, h.board))
    old_rid = await h.reserve()
    h.complete(old_rid, "A waiting result.")
    await h.answer()
    envelope = old.envelope
    first_playback = str(uuid4())
    await h.owner.playback(h.peer, old.id, envelope.request_id, envelope.segments, phase="started", playback_id=first_playback)
    new = await modern_open(h, signed(h.store, h.board))
    with pytest.raises(ValueError, match="device_session_unavailable"):
        await h.owner.playback(h.peer, old.id, envelope.request_id, envelope.segments, playback_id=first_playback)
    assert not h.pending_entries[old_rid]["settled"]
    await h.answer()
    current = new.envelope
    second_playback = str(uuid4())
    await h.owner.playback(h.peer, new.id, current.request_id, current.segments, phase="started", playback_id=second_playback)
    with pytest.raises(ValueError, match="device_playback_mismatch"):
        await h.owner.playback(h.peer, new.id, current.request_id, current.segments, playback_id=first_playback)
    assert not h.pending_entries[old_rid]["settled"]
    await h.owner.playback(h.peer, new.id, current.request_id, current.segments, playback_id=second_playback)
    assert h.pending_entries[old_rid]["settled"]
    with pytest.raises(ValueError, match="device_playback_mismatch"):
        await h.owner.playback(h.peer, new.id, current.request_id, current.segments, playback_id=second_playback)


async def test_cancelled_recovery_worker_cannot_publish_late_or_replace_current_owner(receipt_owner, monkeypatch):
    from storage import device_pending
    import time

    h = receipt_owner
    old = await modern_open(h, signed(h.store, h.board))
    rid = await h.reserve()
    h.complete(rid, "Waiting result.")
    admitted = signed(h.store, h.board)  # Authenticate before the real read owns flock.
    loop = asyncio.get_running_loop()
    entered, exited = asyncio.Event(), asyncio.Event()
    release = threading.Event()
    actual = device_pending.awaiting_wake

    def blocked(*args, **kwargs):
        loop.call_soon_threadsafe(entered.set)
        try:
            assert release.wait(5)
            return actual(*args, **kwargs)
        finally:
            loop.call_soon_threadsafe(exited.set)

    monkeypatch.setattr(device_pending, "awaiting_wake", blocked)
    recovering = asyncio.create_task(h.owner.answer(h.peer, old.id, str(uuid4()), "", h.emit,
                                                    deadline=time.time() - 3.65))
    opening = None
    try:
        await asyncio.wait_for(entered.wait(), 2)
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(recovering, 2)
        assert not exited.is_set() and old.envelope is None and not h.speech
        opening = asyncio.create_task(modern_open(h, admitted))
        await asyncio.sleep(.05)
        assert not opening.done()  # The still-running reader really holds flock.
        opening.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(opening, 2)
        assert h.owner.conversations == {old.id: old}
    finally:
        release.set()
        await asyncio.gather(*[t for t in (recovering, opening) if t is not None], return_exceptions=True)
        await asyncio.wait_for(exited.wait(), 4)
    newer = await modern_open(h, signed(h.store, h.board))
    assert old.closed and old.envelope is None and not h.speech
    assert h.owner.conversations == {newer.id: newer}
    assert not h.pending_entries[rid]["settled"]


async def test_cancelled_open_cleanup_waits_reader_flock_but_cannot_remove_newer_owner(receipt_owner, monkeypatch):
    from storage import device_pending

    h = receipt_owner
    await modern_open(h, signed(h.store, h.board))
    rid = await h.reserve()
    h.complete(rid, "Waiting result.")
    lower, higher = signed(h.store, h.board), signed(h.store, h.board)
    loop = asyncio.get_running_loop()
    published, reading = asyncio.Event(), asyncio.Event()
    release_open = threading.Event()
    release_read = threading.Event()
    bound, actual = h.owner._bound, device_pending.awaiting_wake
    first = True

    @contextmanager
    def pause(*args, **kwargs):
        nonlocal first
        with bound(*args, **kwargs) as value:
            yield value
        if first and kwargs.get("binding_id"):
            first = False
            loop.call_soon_threadsafe(published.set)
            assert release_open.wait(5)

    def blocked(*args, **kwargs):
        loop.call_soon_threadsafe(reading.set)
        assert release_read.wait(5)
        return actual(*args, **kwargs)

    monkeypatch.setattr(h.owner, "_bound", pause)
    monkeypatch.setattr(device_pending, "awaiting_wake", blocked)
    opening = asyncio.create_task(modern_open(h, lower))
    scanning = newer_task = None
    try:
        await asyncio.wait_for(published.wait(), 4)
        [candidate] = h.owner.conversations.values()
        scanning = asyncio.create_task(h.owner.recovery_results(h.peer, candidate))
        await asyncio.wait_for(reading.wait(), 4)
        opening.cancel()
        newer_task = asyncio.create_task(modern_open(h, higher))
        await asyncio.sleep(.05)
        assert not opening.done() and not newer_task.done()  # Real cleanup and acquire wait, loop remains free.
        release_read.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(opening, 4)
        newer = await asyncio.wait_for(newer_task, 4)
        assert candidate.closed and not newer.closed
        assert h.owner.conversations == {newer.id: newer}
        assert h.store.active(newer.binding.binding_id, newer.binding.generation, newer.epoch)
    finally:
        release_read.set()
        release_open.set()
        await asyncio.gather(*[t for t in (opening, scanning, newer_task) if t is not None], return_exceptions=True)
    assert not h.pending_entries[rid]["settled"]


async def test_close_of_unpublished_epoch_fences_late_open_reply(receipt_owner, monkeypatch):
    h = receipt_owner
    old = await modern_open(h, signed(h.store, h.board))
    admitted = signed(h.store, h.board)
    epoch = str(uuid4())
    entered = asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()
    original = h.owner._display_name

    def blocked(*args):
        loop.call_soon_threadsafe(entered.set)
        assert release.wait(5)
        return original(*args)

    monkeypatch.setattr(h.owner, "_display_name", blocked)
    opening = asyncio.create_task(modern_open(h, admitted, epoch))
    try:
        await asyncio.wait_for(entered.wait(), 4)
        # The listener has lost this open response and closes its exact epoch
        # before the Controller's separate disconnect observer runs.
        await h.owner.close_epoch(h.peer, admitted["binding_id"], epoch)
        release.set()
        try:
            await asyncio.wait_for(opening, 4)
        except ValueError:
            pass
        assert h.owner.conversations == {old.id: old} and not old.closed
        assert h.store.active(old.binding.binding_id, old.binding.generation, old.epoch)
    finally:
        release.set()
        await asyncio.gather(opening, return_exceptions=True)
