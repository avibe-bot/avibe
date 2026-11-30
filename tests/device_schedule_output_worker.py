"""Isolated schedule-command writer for commit-order and IPC tests."""
import json
import os
from pathlib import Path
import sqlite3
import sys
from types import SimpleNamespace


def run():
    expected_private, expected_main, entry, boundary, rid = sys.argv[1:]
    from config import paths
    from core import device_channel_release
    from core.handlers import devices, device_schedule as service
    from storage.mobile_store import MobileStore, mobile_store_path

    # Refuse to open any writer unless BOTH paths are the parent's fixture DBs.
    assert mobile_store_path().resolve() == Path(expected_private).resolve()
    assert paths.get_sqlite_state_path().resolve() == Path(expected_main).resolve()
    assert os.environ['AVIBE_SESSION_ID'] == 'source'
    device_channel_release.SHIPS_V1 = True
    service.V2Config = SimpleNamespace(load=lambda: None)
    devices._scope = lambda config: ('instance', 'binding', 'epoch')
    proof = SimpleNamespace(instance_id='instance', binding='binding', pairing_epoch='epoch', owner_subject='person',
                            age_seconds=1, decision_wall=lambda *, wall, elapsed: wall())
    service.mobile_read_proof = SimpleNamespace(prepare_schedule_proof=lambda: True,
                                                validate_schedule_proof_locked=lambda config, db: proof)
    if entry == 'enqueue':
        from datetime import datetime, timedelta, timezone
        args = {'title': 'IPC wake', 'at': (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()}
        print(json.dumps(devices.create_request(devices.invocation(), 'alarm.create', args)), flush=True)
        return
    service._schedule_changed = lambda: None
    service.present = lambda *args: True  # Presence/proof aren't the boundary under test.

    def expire_reserved(_):
        with MobileStore(existing_only=True).transaction() as db:
            assert db.execute('UPDATE channel_requests SET deadline=0 WHERE waiter IS NOT NULL').rowcount == 1
    service._wait_sleep = expire_reserved
    original = sqlite3.connect
    class CrashAtCommit(sqlite3.Connection):
        consume = False
        def execute(self, sql, *args, **kwargs):
            cursor = super().execute(sql, *args, **kwargs)
            if sql.startswith("UPDATE channel_requests SET continuation='consumed',waiter=NULL"):
                assert cursor.rowcount == 1
                self.consume = True
            return cursor

        def commit(self):
            if self.consume and boundary == 'precommit':
                os._exit(72)
            super().commit()
            if self.consume and boundary == 'postcommit':
                os._exit(73)

    def connect(database, *args, **kwargs):
        if database == Path(expected_private).absolute().as_uri() + '?mode=rw':
            kwargs['factory'] = CrashAtCommit
        return original(database, *args, **kwargs)
    sqlite3.connect = connect

    def write(response):
        assert response['request']['state'] == 'expired'
        if boundary == 'prewrite':
            os._exit(70)
        print(json.dumps(response), flush=True)
        if boundary == 'postwrite':
            os._exit(71)
    ctx = devices.invocation()
    if entry == 'inline':
        from datetime import datetime, timezone, timedelta
        args = {'title':'Crash order', 'at':(datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()}
        devices.run_with_output(write, devices.create_request, ctx, 'alarm.create', args, wait=12)
    else:
        devices.run_with_output(write, devices.wait_request, ctx, rid, 12)


if __name__ == '__main__':
    run()
