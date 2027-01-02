"""The archive wait is independent of credentials and survives an ordinary restart."""
import json
import time

import pytest

from config import paths
from tests.test_remote_access_move_waits import _make_the_database
from vibe import runtime

pytestmark = pytest.mark.waits_to_move


@pytest.fixture(autouse=True)
def stop():
    yield
    runtime.release_service_instance_lock()


def _note():
    return paths.get_state_dir() / 'archive-move.json'


def _start():
    runtime.acquire_service_instance_lock()
    runtime.mark_service_instance_started()
    assert runtime.read_service_instance_lock_record().get('reads_session_archive') is True


def test_only_confirmed_start_counts_and_return_to_an_older_reader_restarts_the_wait(monkeypatch):
    _start()
    from storage import archive_wait

    now = int(time.time())
    monkeypatch.setattr(time, 'time', lambda: now)
    with monkeypatch.context() as patch:
        patch.setattr(runtime, 'service_restart_confirmed', lambda pid: False)
        assert not archive_wait.confirm() and not _note().exists()
    assert archive_wait.confirm()
    deadline = now + 604800
    assert json.loads(_note().read_text()) == {'archive_move_after': deadline}
    runtime.release_service_instance_lock()
    lock = runtime.get_service_lock_path()
    assert json.loads(lock.read_text())['reads_session_archive'] is True
    now += 1000
    _start()
    assert archive_wait.confirm() and json.loads(_note().read_text())['archive_move_after'] == deadline
    runtime.release_service_instance_lock()
    lock.write_text('{"reads_moved_remote_access":true}')
    _start()
    assert archive_wait.confirm() and json.loads(_note().read_text())['archive_move_after'] == now + 604800


@pytest.mark.parametrize('by_service', [True, False])
def test_only_a_new_registry_skips_the_wait_once(by_service):
    if by_service:
        _start()
    _make_the_database()
    assert _note().exists() and json.loads(_note().read_text())['archive_move_after'] == 0
    if not by_service:
        _start()
    from storage import archive_wait

    assert archive_wait.confirm() and json.loads(_note().read_text()) == {'archive_move_after': 0}
    runtime.release_service_instance_lock()
    runtime.get_service_lock_path().write_text('')
    _start()
    assert archive_wait.confirm() and json.loads(_note().read_text())['archive_move_after'] > time.time()


@pytest.mark.parametrize('bad', [False, -1, '0', 10**14])
def test_malformed_deadline_cannot_skip_the_wait(bad):
    _start()
    from storage import archive_wait

    _note().write_text(json.dumps({'archive_move_after': bad}))
    assert archive_wait.confirm() and json.loads(_note().read_text())['archive_move_after'] > time.time()


def test_failed_reset_never_certifies_the_stale_deadline(monkeypatch):
    from storage import archive_wait

    _note().parent.mkdir(exist_ok=True, parents=True)
    _note().write_text('{"archive_move_after":0}')
    with monkeypatch.context() as patch:
        def failed(*args, **kwargs):
            raise OSError('full')
        patch.setattr(archive_wait, 'write_atomic', failed)
        runtime.acquire_service_instance_lock()
        runtime.mark_service_instance_started()
        assert not archive_wait.confirm()
        runtime.release_service_instance_lock()
    _start()
    assert archive_wait.confirm() and json.loads(_note().read_text())['archive_move_after'] > time.time()
