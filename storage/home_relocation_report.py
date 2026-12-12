"""Inspect a checkpointed, static database copy against the selected home, without writing."""
from __future__ import annotations

import argparse
from collections import Counter
import json
import math
import os
from pathlib import Path
import sqlite3
from time import monotonic

from sqlalchemy import create_engine
from sqlalchemy.pool import NullPool

from config import paths
from config.atomic_io import read_snapshot
from config.home_record import HomePathMapper, service_home_snapshot
from storage import home_relocation as relocation


_CONFIG = 'runtime.default_cwd'
_SCALARS = ('scope_settings.workdir', 'media_objects.local_path')
_METADATA = {
    'agent_sessions': ('workdir', relocation._SESSION_KEYS),
    'run_definitions': ('cwd', (*relocation._TASK_KEYS, relocation._JOB_KEY)),
}
_CATEGORIES = ('present', 'former', 'other_absolute', 'relative_or_empty', 'unparseable_json')


def _elsewhere_root(path: Path) -> str | None:
    """Diagnostic suffixes only. Never promote one to a relocation root."""
    from core.bots import is_valid_handle
    from core.show_pages import _SESSION_ID_PATTERN

    parts = path.parts
    for i in range(1, len(parts) - 1):
        parent, child = parts[i:i + 2]
        if ((parent == 'bots' and is_valid_handle(child))
                or (parent == 'show' and _SESSION_ID_PATTERN.fullmatch(child))
                or (parent, child) in (('main', 'owner'), ('attachments', 'avibe'), ('state', 'agent_core'))):
            return str(Path(*parts[:i]))
    return None


class _Report:
    def __init__(self):
        self.roots = set()
        self.stores = {key: Counter() for key in _SCALARS}
        for table, (plain, keys) in _METADATA.items():
            self.stores[f'{table}.{plain}'] = Counter()
            for key in keys:
                self.stores[f"{table}.metadata_json.{'.'.join(key)}"] = Counter()
        self.stores[_CONFIG] = Counter()
        self.shaped = Counter()
        self.other = Counter()

    def count(self, store, value, mapper):
        counts = self.stores[store]
        if not isinstance(value, str) or not os.path.isabs(value):
            counts['relative_or_empty'] += 1
            return
        path = Path(os.path.normpath(value))
        former = mapper.translate(value) is not None
        if not former and any(path.is_relative_to(root) for root in mapper.present):
            counts['present'] += 1
            return
        counts['former' if former else 'other_absolute'] += 1
        root = _elsewhere_root(path)
        if root is not None:
            self.shaped[root] += 1
        elif not former:
            self.other[str(Path(*path.parts[:4]))] += 1  # anchor plus three components

    def scan(self, conn, deadline):
        record, _ = service_home_snapshot()
        current = record['current']
        home = Path(current['physical'])
        self.roots.update(entry['path'] for entry in record['former'])
        # Deliberately run the one-time proof even for a previously checked home.
        for root in relocation._discover(conn, home, current['selected'], deadline):
            if root not in self.roots:
                record['former'].append({'path': root, 'spelling': 'both', 'stores_done': False})
                self.roots.add(root)
        mapper = HomePathMapper(record, Path(current['selected']))
        config = paths.get_config_path()
        if not config.resolve().is_relative_to(home):
            raise ValueError('config outside home')
        try:
            doc = json.loads(read_snapshot(config), parse_constant=relocation._reject_constant)
        except FileNotFoundError:
            pass
        except (ValueError, RecursionError):
            self.stores[_CONFIG]['unparseable_json'] += 1
        else:
            runtime = doc.get('runtime') if isinstance(doc, dict) else None
            if isinstance(runtime, dict) and 'default_cwd' in runtime:
                self.count(_CONFIG, runtime['default_cwd'], mapper)
        for table, (plain, keys) in _METADATA.items():
            rows = relocation._metadata_rows(conn, deadline, tasks=table == 'run_definitions')
            for _, directory, fields, invalid in rows:
                self.count(f'{table}.{plain}', directory, mapper)
                if invalid:
                    for key in keys:
                        self.stores[f"{table}.metadata_json.{'.'.join(key)}"]['unparseable_json'] += 1
                for key, value in fields.items():
                    self.count(f'{table}.metadata_json.{key}', value, mapper)
        for store in _SCALARS:
            table, column = store.split('.')
            for value, in conn.exec_driver_sql(f'SELECT {column} FROM {table}'):
                relocation._check(deadline)
                self.count(store, value, mapper)
        relocation._check(deadline)

    def emit(self, failure):
        if failure:
            print(f'INCOMPLETE ({failure}); counts are partial')
        print(f'former_roots={len(self.roots)}')
        for root in sorted(self.roots):
            print('former_root', json.dumps(root))
        total = 0
        for key, counts in self.stores.items():
            changes = counts['former']
            total += changes
            summary = ' '.join(f'{c}={counts[c]}' for c in _CATEGORIES)
            suffix = (' would change: ' + ('yes' if changes else 'no')) if key == _CONFIG else ''
            print(f'{key} would_rewrite={changes} {summary}{suffix}')
        for root, count in self.shaped.most_common():
            print('home_shaped_elsewhere', count, json.dumps(root))
        for prefix, count in self.other.most_common(30):
            print('other_absolute', count, json.dumps(prefix))
        # Never let an expired or unreadable scan look like a successful zero.
        marker = 'home-relocation-incomplete' if failure else 'home-relocation-report'
        print(f'{marker}: former_roots={len(self.roots)} would_rewrite={total} home_shaped_elsewhere={sum(self.shaped.values())}')


def _inspect(database: Path, report: _Report, deadline: float) -> None:
    path = database.resolve(strict=True)
    if not path.is_file():
        raise ValueError('not a regular file')
    # Immutable SQLite ignores uncheckpointed pages. Never certify a partial copy.
    for suffix in ('-wal', '-journal'):
        try:
            if path.with_name(path.name + suffix).stat().st_size:
                raise ValueError('uncheckpointed copy')
        except FileNotFoundError:
            pass
    engine = create_engine('sqlite://', poolclass=NullPool, creator=lambda: sqlite3.connect(
        path.as_uri() + '?mode=ro&immutable=1', uri=True, timeout=0))
    with engine.connect() as conn:
        db = conn.connection.driver_connection
        db.execute('PRAGMA query_only=ON')
        db.execute('PRAGMA temp_store=MEMORY')
        db.set_progress_handler(lambda: int(monotonic() >= deadline), 256)
        try:
            report.scan(conn, deadline)
        finally:
            db.set_progress_handler(None, 0)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--database', type=Path, required=True, help='Checkpointed, static SQLite copy only; never a live file.')
    parser.add_argument('--budget', type=float, default=120, help='Scan budget in seconds (default: 120).')
    args = parser.parse_args(argv)
    if not math.isfinite(args.budget) or args.budget <= 0:
        parser.error('budget must be finite and positive')
    report = _Report()
    deadline = monotonic() + args.budget
    failure = None
    try:
        _inspect(args.database, report, deadline)
    except Exception as exc:
        # Exception messages may contain SQL, parameters or document contents.
        failure = 'budget expired' if monotonic() >= deadline else type(exc).__name__
    report.emit(failure)
    return int(failure is not None)


if __name__ == '__main__':
    raise SystemExit(main())
