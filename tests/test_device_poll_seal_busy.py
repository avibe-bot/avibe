"""A parked phone and a post-enqueue writer using the same sealed store."""
from concurrent.futures import ThreadPoolExecutor
import sqlite3
from threading import Event
from types import SimpleNamespace

import pytest

from core.handlers import device_schedule as service
from core.mobile_health_contract import MobileError
from storage import device_health_retirement
from storage.device_cutover_admission import CutoverBusy
from tests.fixtures.device_fresh_paired import fresh_paired_home  # noqa: F401
from tests.test_device_channel_schedule_flow import create, paired_store, started_flow as started_flow
from tests.test_device_channel_service import enrollment as enrollment
from vibe.ui_device_channel_routes import CLAIM_PATH, PROGRESS_PATH

pytestmark = pytest.mark.no_sqlite_template


@pytest.mark.parametrize('writer', ['brief', 'still_locked'])
def test_parked_claim_overlaps_private_writer(started_flow, monkeypatch, writer):
    ctx, _, _, post = started_flow
    parked, collision = Event(), Event()
    wait = service.device_poll_wake._condition.wait
    def park(timeout):
        parked.set()  # condition lock still held: changed() cannot pass wait()
        return wait(timeout)
    monkeypatch.setattr(service.device_poll_wake._condition, 'wait', park)
    monkeypatch.setattr(service, '_schedule_changed', lambda: None)  # deliver once the writer owns the lock

    errors = []
    paired = device_health_retirement.paired
    snapshots = []
    def observe(reg, opener):
        assert all(previous.closed for previous in snapshots)
        try:
            return paired(reg, opener)
        except MobileError as error:
            snapshots.append(reg)
            busy = error.__context__
            errors.append((error.code, type(busy), type(busy.__cause__), str(busy.__cause__)))
            collision.set()
            raise
    monkeypatch.setattr(device_health_retirement, 'paired', observe)

    with ThreadPoolExecutor(1) as executor:
        poll = executor.submit(post, CLAIM_PATH, {'allow_create': True, 'exclude': [], 'wait_seconds': 25})
        assert parked.wait(10)
        request_id = create(ctx)['id']
        # Same store and BEGIN EXCLUSIVE as the enqueue's post-commit delivery check.
        with paired_store().transaction(exclusive=True):
            service.device_poll_wake.changed()
            assert collision.wait(5), 'seal read did not collide with the exclusive writer'
            if writer == 'still_locked':
                response = poll.result(timeout=5)  # writer has not released the store
                attempts = len(errors)
                immediate = post(CLAIM_PATH, {'allow_create': True, 'exclude': [], 'wait_seconds': 0})
                assert immediate.status_code == 503 and 'Retry-After' not in immediate.headers
                assert len(errors) == attempts + 1  # no retry on an ordinary claim
        response = poll.result(timeout=10)
    assert errors[0] == ('private_storage_unavailable', CutoverBusy, sqlite3.OperationalError, 'database is locked')
    if writer == 'still_locked':
        assert response.status_code == 503 and response.headers['Retry-After'] == '1'
        assert response.json() == {'ok': False, 'code': 'private_storage_unavailable', 'device_channel': 1}
        assert attempts >= 2
        with paired_store().transaction(read_only=True) as db:
            assert db.execute('SELECT lease_token FROM channel_requests WHERE id=?', (request_id,)).fetchone()[0] is None
        return
    assert response.status_code == 200, (response.text, errors)
    claim, = response.json()['requests']
    assert claim['id'] == request_id and claim['lease_token']


@pytest.mark.parametrize('writer', ['brief', 'still_locked'])
def test_exact_reclaim_after_later_during_seal_contention(started_flow, monkeypatch, writer):
    from core.mobile_health_contract import PairedSourceLocked

    ctx, _, _, post = started_flow
    rid = create(ctx)['id']
    immediate = {'allow_create': True, 'exclude': [], 'wait_seconds': 0}
    held, = post(CLAIM_PATH, {**immediate, 'wait_seconds': 25}).json()['requests']
    assert held['id'] == rid
    progress = {'id': rid, 'lease_token': held['lease_token'], 'phase': 'waiting_for_user'}
    assert post(PROGRESS_PATH, progress).json()['state'] == 'waiting_for_user'
    # Later sends no result. A poll excludes the token; the explicit tap does not.
    assert post(CLAIM_PATH, {**immediate, 'exclude': [held['lease_token']]}).json()['requests'] == []
    exact = {**immediate, 'request_id': rid}
    collision = Event()
    paired = device_health_retirement.paired

    def observe(reg, opener):
        try:
            return paired(reg, opener)
        except PairedSourceLocked:
            collision.set()
            raise

    monkeypatch.setattr(device_health_retirement, 'paired', observe)
    with ThreadPoolExecutor(1) as executor:
        with paired_store().transaction(exclusive=True):
            tap = executor.submit(post, CLAIM_PATH, exact)
            assert collision.wait(5), 'exact claim did not reach the busy seal'
            if writer == 'still_locked':
                tap.result(timeout=5)  # hold the writer until the retry budget runs out
        response = tap.result(timeout=10)
    # Control: unchanged server state still permits the identical request.
    assert post(CLAIM_PATH, exact).json()['requests'] == [held]
    if writer == 'brief':
        assert response.status_code == 200, response.text
        assert response.json()['requests'] == [held]
    else:
        assert response.status_code == 503 and response.headers.get('Retry-After') == '1'
        assert response.json() == {'ok': False, 'code': 'private_storage_unavailable', 'device_channel': 1}


def test_permanent_seal_failure_is_not_retried(started_flow, monkeypatch):
    from storage import device_cutover
    ctx, _, _, post = started_flow
    create(ctx)
    with paired_store().transaction() as db:
        db.execute(f'UPDATE {device_cutover.PRIVATE_SEAL} SET cut=?', ('wrong',))
    reads = []
    paired = device_health_retirement.paired
    def observe(*args):
        reads.append(None)
        return paired(*args)
    monkeypatch.setattr(device_health_retirement, 'paired', observe)
    response = post(CLAIM_PATH, {'allow_create': True, 'exclude': [], 'wait_seconds': 25})
    assert response.status_code == 503 and 'Retry-After' not in response.headers
    assert response.json() == {'ok': False, 'code': 'private_storage_unavailable', 'device_channel': 1}
    assert len(reads) == 1


@pytest.mark.parametrize('until, budget', [(25, 1), (.07, .07)])
def test_contention_allowance_belongs_to_the_poll(monkeypatch, until, budget):
    from core.handlers import device_native_delivery as native
    from core.mobile_health_contract import HeldPollStillLocked, PairedSourceLocked
    clock = 0.0
    def wait(delay):
        nonlocal clock
        assert 0 < delay <= .05
        clock += delay
    def busy(*args, **kwargs):
        raise PairedSourceLocked()
    monkeypatch.setattr(native, 'hint', busy)
    monkeypatch.setattr(service, 'time', SimpleNamespace(monotonic=lambda: clock))
    attachment = SimpleNamespace(detached=SimpleNamespace(wait=wait))
    poll = service._HeldPoll('poll', 'epoch', None)
    with pytest.raises(HeldPollStillLocked):
        service._claim_hint(None, {}, open_source=None, detached=attachment, poll=poll, until=until, recheck=None)
    assert clock == pytest.approx(budget)
