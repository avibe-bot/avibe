"""Device poll timing: a cross-process hint, a missed hint, and durable deadlines."""
import asyncio
from contextlib import asynccontextmanager, suppress
import json
from pathlib import Path
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest

from core.handlers import device_schedule as service
from storage.db import get_cached_sqlite_engine
from tests.fixtures.device_fresh_paired import fresh_paired_home  # noqa: F401
from tests.test_device_channel_schedule_flow import create, paired_store, started_flow as started_flow
from tests.test_device_channel_service import enrollment as enrollment
from vibe.ui_device_channel_routes import CLAIM_PATH

pytestmark = pytest.mark.no_sqlite_template

POLL = {'wait_seconds': 25, 'allow_create': True, 'exclude': []}


@asynccontextmanager
async def _attached_bridge(monkeypatch):
    # The proved fixture already owns the controller endpoint. Subscribe to it;
    # starting a second controller would redirect the readiness recheck too.
    from vibe import inbox_bridge
    monkeypatch.setattr(inbox_bridge, '_bridge_connected', False)
    bridge = asyncio.create_task(inbox_bridge.run_inbox_bridge())
    try:
        async def connected():
            while not inbox_bridge.is_bridge_connected():
                await asyncio.sleep(.02)
        await asyncio.wait_for(connected(), 15)
        yield
    finally:
        bridge.cancel()
        with suppress(asyncio.CancelledError):
            await bridge


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform == 'win32', reason='Unix-domain controller event bridge')
@pytest.mark.parametrize('ordering', ['before_wait', 'parked'])
async def test_command_in_another_process_wakes_an_empty_scan(started_flow, tmp_path, monkeypatch, ordering):
    post = started_flow[3]
    main = Path(get_cached_sqlite_engine().url.database).resolve()
    private = main.parent / 'mobile' / 'device-v1.sqlite3'
    assert not private.exists()
    assert private.is_relative_to(tmp_path.resolve()) and main.is_relative_to(tmp_path.resolve())
    received = asyncio.Event()
    loop = asyncio.get_running_loop()
    real_wait = service.device_poll_wake.wait
    enqueued = []

    def enqueue():
        assert not enqueued
        child = subprocess.run([sys.executable, '-m', 'tests.device_schedule_output_worker',
                                str(private), str(main), 'enqueue', '', ''],
                               capture_output=True, text=True, timeout=15)
        assert child.returncode == 0, child.stderr
        enqueued.append(json.loads(child.stdout)['request']['id'])

    def enqueue_between_scan_and_wait(previous, attachment, timeout):
        enqueue()
        # Even delivery before wait() must not be lost. The timer must not
        # be what makes this pass, and the controller cannot share UI memory.
        asyncio.run_coroutine_threadsafe(received.wait(), loop).result(timeout=5)
        start = time.monotonic()
        real_wait(previous, attachment, timeout)
        assert time.monotonic() - start < service._POLL_FALLBACK_SECONDS

    from vibe import inbox_bridge
    publish = inbox_bridge.broker.publish
    def observe(event, data):
        if event == 'definitions.updated' and data == {'definition_type': 'device-channel'}:
            received.set()
        return publish(event, data)
    monkeypatch.setattr(inbox_bridge.broker, 'publish', observe)
    async with _attached_bridge(monkeypatch):
        if ordering == 'before_wait':
            monkeypatch.setattr(service.device_poll_wake, 'wait', enqueue_between_scan_and_wait)
            response = await asyncio.to_thread(post, CLAIM_PATH, POLL)
        else:
            parked = asyncio.Event()
            condition = service.device_poll_wake._condition
            wait = condition.wait
            def park(timeout):
                # Still holding the condition lock: the bridge cannot notify
                # until wait() has installed the sleeper and released that lock.
                loop.call_soon_threadsafe(parked.set)
                assert wait(timeout), 'parked poll timed out instead of being notified'
                return True
            monkeypatch.setattr(condition, 'wait', park)
            poll = asyncio.create_task(asyncio.to_thread(post, CLAIM_PATH, POLL))
            await asyncio.wait_for(parked.wait(), timeout=10)
            async def enqueue_and_receive():
                await asyncio.to_thread(enqueue)
                return await poll
            response = await asyncio.wait_for(enqueue_and_receive(), service._POLL_FALLBACK_SECONDS)
    assert received.is_set()
    assert response.status_code == 200, response.text
    lease, = response.json()['requests']
    assert [lease['id']] == enqueued and lease['lease_token']
    with paired_store().transaction(read_only=True) as db:
        assert db.execute('SELECT lease_token FROM channel_requests WHERE id=?', (lease['id'],)).fetchone()[0] == lease['lease_token']


@pytest.mark.parametrize('reason', ['lost_hint', 'expiry'])
def test_silent_poll_scans_only_at_its_deadlines(started_flow, monkeypatch, reason):
    ctx, _, _, post = started_flow
    start = time.time()
    elapsed = 0.0
    monkeypatch.setattr(service, 'time', SimpleNamespace(time=lambda: start + elapsed, monotonic=lambda: elapsed))
    scans, enqueued = [], []
    # Count poll decisions, including a verified-empty first scan. No queue
    # exists on that scan, so queue.claim correctly does not run yet.
    original = service._claim_scan
    def count(*args, **kwargs):
        scans.append(elapsed)
        return original(*args, **kwargs)
    monkeypatch.setattr(service, '_claim_scan', count)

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
        with paired_store().transaction() as db:
            db.execute('UPDATE channel_requests SET deadline=? WHERE id=?', (start + 6, rid))
    response = post(CLAIM_PATH, {**POLL, 'allow_create': reason == 'lost_hint', 'wait_seconds': 12})
    if reason == 'lost_hint':
        assert [r['id'] for r in response.json()['requests']] == enqueued
        assert scans == [0, .25]
    else:
        assert response.json() == {'device_channel': 1, 'requests': []}
        assert scans == [0, 5, 6, 11, 12]
        with paired_store().transaction(read_only=True) as db:
            row = db.execute('SELECT state,continuation FROM channel_requests WHERE id=?', (rid,)).fetchone()
            assert tuple(row) == ('expired', 'pending')
