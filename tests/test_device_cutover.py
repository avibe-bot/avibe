"""Two independent storage commits, not a feature switch or a downgrade test hook."""
from contextlib import closing
import sqlite3

import pytest

from config import paths
from storage import device_cutover as cut
from storage.db import get_cached_sqlite_engine
from storage.importer import ensure_sqlite_state
from storage.mobile_store import MobileStore, mobile_store_path
from vibe import runtime


@pytest.fixture
def service():
    ensure_sqlite_state()
    runtime.acquire_service_instance_lock()
    try:
        yield
    finally:
        runtime.release_service_instance_lock()


def main_seal():
    # No registered revision or epoch-4 reader. The future Alembic revision
    # calls the same body under its ordinary preflight/backup and transaction.
    with get_cached_sqlite_engine().begin() as db:
        db.exec_driver_sql('BEGIN IMMEDIATE')
        cut.seal_schedule(db)
        db.exec_driver_sql("UPDATE alembic_version SET version_num='fixture_cut'")


@pytest.fixture
def sealed_source(service):
    """Real seals over an isolated home for the subsequent classification contract."""
    MobileStore()
    main_seal()
    return cut.verify_sealed_source()


def test_postseal_baseline_and_channel_writer(sealed_source):
    from storage import device_request_store as queue
    from tests.test_mobile_health import pair_device, upload_payload, device_for
    s = sealed_source
    dest = s.mobile_store()
    paired, _ = pair_device(dest, names=['steps'])
    device = device_for(dest, paired)
    assert dest.upload(device, upload_payload(seq=11, names=('steps',)))['accepted_seq'] == 11
    assert queue.install(dest)
    with closing(sqlite3.connect(s.baseline / 'private.sqlite3')) as db:
        assert db.execute('SELECT count(*) FROM device_private_health_days').fetchone() == (0,)
    with dest.transaction() as db:
        assert db.execute('SELECT device_seq FROM devices').fetchone()[0] == 11
    assert cut.verify_sealed_source() == s
    (s.baseline / 'manifest').write_text('{}')
    with pytest.raises(cut.CutoverNotReady):
        cut.verify_sealed_source()


def test_no_service_or_busy_before_seals(service):
    old = MobileStore()
    with old.transaction(), pytest.raises(sqlite3.OperationalError, match='locked'):
        main_seal()
    runtime.release_service_instance_lock()
    with pytest.raises(cut.CutoverNotReady):
        main_seal()
    with closing(sqlite3.connect(paths.get_sqlite_state_path())) as db:
        assert db.execute('SELECT count(*) FROM system_schedule_attempts').fetchone() == (0,)
        assert db.execute("SELECT value_json FROM state_meta WHERE key='compatibility_epoch'").fetchone() == ('3',)


@pytest.mark.parametrize('late_private', [False, True])
def test_restart_after_main_observes_actual_private_root(service, late_private):
    main_seal()
    assert not mobile_store_path().exists()
    if late_private:
        MobileStore()
    s = cut.verify_sealed_source()
    assert (s.private is not None) == late_private
    if late_private:
        assert s.private == mobile_store_path()
    else:
        assert mobile_store_path().is_dir()
        assert not (s.baseline / 'private.sqlite3').exists()
        with pytest.raises(cut.CutoverNotReady):
            s.mobile_store()
        new = s.mobile_store(create=True)
        assert new.path.name == 'device-v1.sqlite3'
        assert s.mobile_store().path == new.path
    assert cut.verify_sealed_source() == s


@pytest.mark.parametrize('present', [True, False])
def test_interrupted_after_private_commit_reopens_forward_only(service, monkeypatch, present):
    if present:
        MobileStore()
    main_seal()
    name = '_seal_private' if present else '_absent'
    original = getattr(cut, name)
    def interrupt(*args):
        original(*args)
        raise InterruptedError
    with monkeypatch.context() as m:
        m.setattr(cut, name, interrupt)
        with pytest.raises(InterruptedError):
            cut.verify_sealed_source()
    from core.mobile_health_contract import MobileError
    with pytest.raises(MobileError):
        MobileStore()
    assert bool(cut.verify_sealed_source().private) == present
