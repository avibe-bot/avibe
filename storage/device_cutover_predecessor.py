"""Recognize released private formats before either irreversible seal.

Compare SQLite's own DDL for the additive release family. Never execute input
DDL, copy owner rows, or use a version header alone as evidence of a store.
"""
from contextlib import closing
from functools import lru_cache
import hashlib
import json
import sqlite3

from storage.device_private_namespace import BASE, HISTORY
from storage.mobile_store import _SCHEMA, install_mobile_schema


def _objects(db):
    return {name: (kind, ' '.join(sql.split())) for name, kind, sql in db.execute(
        'SELECT name,type,sql FROM sqlite_schema WHERE sql IS NOT NULL')}


@lru_cache(maxsize=1)
def _templates():
    with closing(sqlite3.connect(':memory:')) as db:
        db.executescript(_SCHEMA)
        base = _objects(db)
    with closing(sqlite3.connect(':memory:')) as db:
        install_mobile_schema(db)
        return base, _objects(db)


def committed_preimage(db):
    """Hash the opened released snapshot, independent of its pages and journal mode."""
    if not db.in_transaction:
        raise ValueError('preimage requires a pinned SQLite transaction')
    digest = hashlib.sha256(b'avibe:released-health-snapshot:1\n')

    def emit(record):
        # JSON escapes text (including NUL/newlines); only SQL BLOBs produce an object.
        line = json.dumps(record, ensure_ascii=True, separators=(',', ':'), default=lambda b: {'blob': b.hex()})
        digest.update(line.encode('ascii') + b'\n')

    emit([db.execute('PRAGMA user_version').fetchone()[0], db.execute('PRAGMA application_id').fetchone()[0]])
    for kind, name, table, sql in db.execute('SELECT type,name,tbl_name,sql FROM sqlite_schema ORDER BY type,name'):
        emit(['schema', kind, name, table, sql])
        if kind == 'table':  # All admitted release profiles have ordinary rowid tables.
            quoted = '"' + name.replace('"', '""') + '"'
            for row in db.execute(f'SELECT rowid,* FROM {quoted} ORDER BY rowid'):
                emit(['row', *row])
    return digest.hexdigest()


def released_shape(db):
    version = db.execute('PRAGMA user_version').fetchone()[0]
    if version not in (1, 2):
        return False
    base, current = _templates()
    actual = _objects(db)
    # Each release installed its complete group in one transaction. A lone
    # version header, partial history group, or missing required index is not
    # a supported predecessor. Accept the original v1 audit extension too.
    history = (HISTORY - {'history_owner'}) | {'retire_health_history', 'devices_health_read',
                                                'requests_pending_legacy_expiry'}
    stable = current.keys() - history - {'history_owner'}
    profiles = (base.keys(),) if version == 1 else (stable, stable | {'history_owner'}, current.keys())
    if actual.keys() not in profiles:
        return False
    # These columns were appended by ALTER TABLE, not in one fixed order
    # across all upgrade paths. The original constraints must still match.
    expected = {t: set() for t in BASE}
    if version == 2:
        for t in ('devices', 'pairings', 'requests'):
            expected[t].add('owner_subject TEXT')
        expected['requests'].add('consent_device_id TEXT')
    if version == 2:
        expected['accesses'].add('device_id TEXT')
    if 'health_history' in actual:
        expected['accesses'].add('grouping TEXT')
    optional = {'accesses': {'device_id TEXT'}, 'requests': {'consent_device_id TEXT'}} if version == 1 else {}
    for name, (kind, sql) in actual.items():
        if name not in BASE:
            if (kind, sql) != current[name] or (version == 1 and name in HISTORY):
                return False
            continue
        root = base[name][1][:-1].rstrip()
        if kind != 'table' or not sql.startswith(root) or not sql.endswith(')'):
            return False
        tail = sql[len(root):-1].strip()
        if tail and not tail.startswith(','):
            return False
        extra = {s.strip() for s in tail.split(',') if s.strip()}
        if not expected[name] <= extra <= expected[name] | optional.get(name, set()):
            return False
    return db.execute('PRAGMA quick_check(1)').fetchone() == ('ok',)
