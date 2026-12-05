"""Populate the private side of a release-guard seed with that release's writer."""
from __future__ import annotations

from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import sys


def main() -> None:
    tree, home = (Path(value).resolve(strict=True) for value in sys.argv[1:3])
    action = sys.argv[3]
    assert Path.cwd() == home == Path(os.environ['AVIBE_HOME']).resolve() and tree.parent == home
    sys.path.insert(0, str(tree))

    def local_only(event, _args):
        if event in {'socket.connect', 'socket.getaddrinfo', 'subprocess.Popen', 'os.system'}:
            raise PermissionError('release fixture cannot reach other services')

    sys.addaudithook(local_only)
    if action == 'build-paired':
        from config import paths
        from storage import migrations

        db = home / 'state/vibe.sqlite'
        assert paths.get_sqlite_state_path() == db and not db.exists()
        assert migrations.alembic_dir().resolve() == tree / 'storage/alembic'
        # Use the released service's entry: it owns the lock, binds the exact
        # registry, runs the shipped graph and finishes the genuine empty cut.
        migrations.run_migrations(db, move_empty=True)
        return
    if action == 'initialize':
        from config import paths
        from storage import importer

        assert Path(importer.__file__).resolve().is_relative_to(tree)
        assert paths.get_sqlite_state_path() == home / 'state/vibe.sqlite'
        importer.ensure_sqlite_state()
        return
    if action != 'enroll':
        raise ValueError('Unexpected released-fixture action')
    from storage import mobile_store

    assert Path(mobile_store.__file__).resolve().is_relative_to(tree)
    path = home / 'state/mobile/mobile.sqlite3'
    assert mobile_store.mobile_store_path() == path and not path.exists()
    # Only the notification is external to this isolated fixture; the release
    # owns its schema, request, pairing, revocation and credential generation.
    mobile_store.publish_mobile_schedule_changed = lambda: None
    store = mobile_store.MobileStore()
    ids = json.load(sys.stdin)
    identity = dict(id='seed-instance', name='Seed', owner='owner@test.invalid', owner_subject='owner')
    previous = None
    for mobile_id in ids:
        if previous is not None:
            store.revoke(device_id=previous)
        request, _ = store.create_request('health.connect', identity, names=['steps'])
        issue = store.issue_pairing(request['id'], identity)
        paired = store.pair(dict(pairing_code=issue['pairing_code'], device_name='Seed', platform='ios',
                                 app_version='1', metrics=['steps']), identity, reserved_device_id=mobile_id)
        if paired['device_id'] != mobile_id:
            raise RuntimeError('Released enrollment did not use the reserved link id')
        previous = mobile_id
    # Verify committed rows in the file the released writer opened, without
    # depending on the transaction API of any particular release.
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as db:
        if sorted(ids) != sorted(row[0] for row in db.execute('SELECT id FROM devices')):
            raise RuntimeError('Released enrollment identities do not match the planned main links')


if __name__ == '__main__':
    main()
