"""Isolated historical Health actor. All product and helper imports come from one checkout."""
import json
import os
from pathlib import Path
import sys


def main(tree, home, phase):
    assert Path.cwd() == Path.home() == home
    assert Path(os.environ['AVIBE_HOME']) == home / 'instance'
    sys.path.insert(0, str(tree))

    def isolate(event, args):
        if event in {'socket.connect', 'socket.getaddrinfo', 'subprocess.Popen', 'os.system'}:
            raise PermissionError('external effects disabled in history fixture')

    sys.addaudithook(isolate)
    from core.mobile_health_contract import MobileError
    from storage import mobile_store
    from tests.test_mobile_health import device_for, pair_device, upload_payload

    assert Path(mobile_store.__file__).resolve().is_relative_to(tree)
    assert mobile_store.mobile_store_path().resolve().is_relative_to(home / 'instance')
    mobile_store.publish_mobile_schedule_changed = lambda: None
    if phase == 'refused':
        try:
            mobile_store.MobileStore(existing_only=True)
        except MobileError as exc:
            assert (exc.code, exc.status) == ('contract_unsupported', 426)
            return
        raise AssertionError('released writer opened the sealed store')

    store = mobile_store.MobileStore()
    if phase == 'sql-rollback':
        from tests.test_mobile_health_history import test_released_store_upgrade_completion_only_and_rollback_retire_cursor
        test_released_store_upgrade_completion_only_and_rollback_retire_cursor(store)
        return

    receipt = home / 'synthetic-phone.json'
    if phase == 'pair':
        paired, _ = pair_device(store)
        phone = device_for(store, paired)
        day = '2025-W52-3' if sys.version_info >= (3, 11) else '2025-12-24'
        store.upload(phone, upload_payload(day=day))
        with receipt.open('x') as out:
            os.chmod(receipt, 0o600)
            json.dump(paired, out)
        return

    if phase == 'verify-erased':
        assert not store.holds_health()
        with store.transaction(read_only=True) as db:
            assert not db.execute('SELECT 1 FROM health_history').fetchone()
        return
    phone = device_for(store, json.loads(receipt.read_text()))
    args = (['steps'], '2025-12-31', '2026-01-01')
    if phase == 'backfill':
        from tests.test_mobile_health_history import window
        from config.v2_config import V2Config
        from storage.importer import ensure_sqlite_state
        V2Config.default().save()
        ensure_sqlite_state()
        store.upload(phone, window('2026-01-02', seq=2, stream='recent'))
        store.upload(phone, window('2026-01-01', stream='history', complete=True))
        (home / 'metrics.json').write_text(json.dumps(store.read(*args, caller='test')['metrics']))
    elif phase == 'old-update':
        assert store.read(*args, caller='test')['metrics'] == json.loads((home / 'metrics.json').read_text())
        store.upload(phone, upload_payload(seq=3, day='2026-01-01', empty=True))
    elif phase == 'verify-update':
        assert store.read(*args, caller='test')['metrics']['steps']['items'][-1]['availability'] == 'empty'
    elif phase == 'old-erase':
        assert store.revoke()['purged']
    else:
        raise AssertionError(phase)


if __name__ == '__main__':
    main(Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3])
