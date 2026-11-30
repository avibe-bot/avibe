"""Device poll timing: a cross-process hint, a missed hint, and durable deadlines."""
import asyncio
import json
from pathlib import Path
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest

from core.handlers import device_schedule as service
from storage.db import get_cached_sqlite_engine
from storage.mobile_store import MobileStore, mobile_store_path
from tests.test_bot_events import _live_bridge
from tests.test_device_channel_schedule_flow import create, flow as flow
from tests.test_device_channel_service import enrollment as enrollment
from vibe.ui_device_channel_routes import CLAIM_PATH

POLL = {'wait_seconds': 25, 'allow_create': True, 'exclude': []}


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform == 'win32', reason='Unix-domain controller event bridge')
async def test_command_in_another_process_wakes_an_empty_scan(flow, tmp_path, monkeypatch):
    post = flow[3]
    private = mobile_store_path().resolve()
    main = Path(get_cached_sqlite_engine().url.database).resolve()
    assert private.is_relative_to(tmp_path.resolve()) and main.is_relative_to(tmp_path.resolve())
    received = asyncio.Event()
    loop = asyncio.get_running_loop()
    real_wait = service.device_poll_wake.wait
    enqueued = []

    def enqueue_between_scan_and_wait(previous, attachment, timeout):
        assert not enqueued
        child = subprocess.run([sys.executable, '-m', 'tests.device_schedule_output_worker',
                                str(private), str(main), 'enqueue', '', ''],
                               capture_output=True, text=True, timeout=15)
        assert child.returncode == 0, child.stderr
        enqueued.append(json.loads(child.stdout)['request']['id'])
        # Even delivery before wait() must not be lost. The timer must not
        # be what makes this pass, and the controller cannot share UI memory.
        asyncio.run_coroutine_threadsafe(received.wait(), loop).result(timeout=5)
        start = time.monotonic()
        real_wait(previous, attachment, timeout)
        assert time.monotonic() - start < 2

    from vibe import inbox_bridge
    publish = inbox_bridge.broker.publish
    def observe(event, data):
        if event == 'definitions.updated' and data == {'definition_type': 'device-channel'}:
            received.set()
        return publish(event, data)
    monkeypatch.setattr(inbox_bridge.broker, 'publish', observe)
    monkeypatch.setattr(service.device_poll_wake, 'wait', enqueue_between_scan_and_wait)
    async with _live_bridge(monkeypatch):
        response = await asyncio.to_thread(post, CLAIM_PATH, POLL)
    assert [r['id'] for r in response.json()['requests']] == enqueued and enqueued


@pytest.mark.parametrize('reason', ['lost_hint', 'expiry'])
def test_silent_poll_scans_only_at_its_deadlines(flow, monkeypatch, reason):
    ctx, _, _, post = flow
    start = time.time()
    elapsed = 0.0
    monkeypatch.setattr(service, 'time', SimpleNamespace(time=lambda: start + elapsed, monotonic=lambda: elapsed))
    scans, enqueued = [], []
    original = service.queue.claim
    def count(*args, **kwargs):
        scans.append(elapsed)
        return original(*args, **kwargs)
    monkeypatch.setattr(service.queue, 'claim', count)

    # No IPC receiver here. Only the wait's clock advances; the real claim,
    # expiry, admission, and HTTP response still use the isolated fixture DBs.
    real_wait = service.device_poll_wake.wait
    def advance(previous, attachment, timeout):
        nonlocal elapsed
        assert timeout > 0 and len(scans) <= 5
        if reason == 'lost_hint' and not enqueued:
            enqueued.append(create(ctx)['id'])
            started = time.monotonic()
            real_wait(previous, attachment, timeout)
            assert time.monotonic() - started >= timeout
        elapsed += timeout
    monkeypatch.setattr(service.device_poll_wake, 'wait', advance)
    if reason == 'lost_hint':
        monkeypatch.setattr(service, '_POLL_FALLBACK_SECONDS', .25)
    else:
        rid = create(ctx)['id']
        with MobileStore(existing_only=True).transaction() as db:
            db.execute('UPDATE channel_requests SET deadline=? WHERE id=?', (start + 6, rid))
    response = post(CLAIM_PATH, {**POLL, 'allow_create': reason == 'lost_hint', 'wait_seconds': 12})
    if reason == 'lost_hint':
        assert [r['id'] for r in response.json()['requests']] == enqueued
        assert scans == [0, .25]
    else:
        assert response.json() == {'requests': []}
        assert scans == [0, 5, 6, 11, 12]
        with MobileStore(existing_only=True).transaction(read_only=True) as db:
            row = db.execute('SELECT state,continuation FROM channel_requests WHERE id=?', (rid,)).fetchone()
            assert tuple(row) == ('expired', 'pending')
