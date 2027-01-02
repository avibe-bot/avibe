"""Verified frames -> private SQLite rows. No SQL identifiers come from a frame."""
from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path
import logging
import secrets
import sqlite3
import zlib

from storage import session_archive as archive


KINDS = frozenset(archive._TIMES)
REFERENCES = {'payload_blobs', 'skill_catalogs'}


def registry(db):
    return Path(next(path for _, name, path in db.execute('PRAGMA database_list') if name == 'main'))


@contextmanager
def affected(sessions):
    try:
        yield
    except (OSError, sqlite3.Error, ValueError, KeyError, IndexError, TypeError, RecursionError, OverflowError, zlib.error) as exc:
        if isinstance(exc, archive.ArchiveUnavailable) and exc.session_id:
            raise
        raise archive.ArchiveUnavailable(sessions=sessions) from exc


def dependencies(refs):
    archive._require(refs.keys() <= REFERENCES)
    for digest, cells in refs.get('payload_blobs', {}).items():
        codec, size, data, created = cells
        yield 'payload_blobs', dict(sha256=digest, codec=codec, raw_bytes=size, data=archive._cell(data), created_at=created)
    for digest, entries in refs.get('skill_catalogs', {}).items():
        yield 'skill_catalogs', dict(digest=digest, entries_json=entries)


class Rows:
    """Stage only the requested frames. The PK index also rejects duplicate witnesses.

    The main registry defines column names, SQLite affinities and primary keys.
    Never use SQLAlchemy result processors to round-trip an opaque cell.
    """
    def __init__(self, db):
        self.db = db
        self.prefix = 'cold_' + secrets.token_hex(16) + '_'
        self.columns = {}
        self.keys = {}
        self.views = {}

    def table(self, kind):
        return f'temp.{self.prefix}{kind}'

    def prepare(self, kind):
        if kind in self.columns:
            return
        archive._require(kind in KINDS | REFERENCES)
        info = self.db.execute(f'PRAGMA main.table_info({kind})').fetchall()
        self.columns[kind] = tuple(row[1] for row in info)
        self.keys[kind] = tuple(row[1] for row in info if row[5])
        archive._require(self.keys[kind])
        self.db.execute(f'CREATE TEMP TABLE {self.table(kind)} AS SELECT * FROM main.{kind} LIMIT 0')
        self.db.execute(f'CREATE UNIQUE INDEX {self.table(kind)}_pk ON {self.prefix}{kind}({",".join(self.keys[kind])})')
        if 'session_id' in self.columns[kind]:
            self.db.execute(f'CREATE INDEX {self.table(kind)}_sid ON {self.prefix}{kind}(session_id)')

    def add(self, kind, rows):
        self.prepare(kind)
        cols = self.columns[kind]
        for row in rows:
            archive._require(row.keys() == set(cols) and all(row[k] is not None for k in self.keys[kind]))
        conflict = ' ON CONFLICT DO NOTHING' if kind in REFERENCES else ''
        self.db.executemany(f'INSERT INTO {self.table(kind)} VALUES ({",".join("?" for _ in cols)}){conflict}',
                            (tuple(row[c] for c in cols) for row in rows))

    def load(self, cold, live, *, select=None, attached=False):
        for sid, pointer in live.items():
            with affected([sid]):
                choose = None if select is None else lambda *args: select(sid, *args)
                for kind, rows, refs in archive.chunks(cold, sid, pointer, select_chunk=choose, attached=attached):
                    for dep, row in dependencies(refs):
                        self.add(dep, [row])
                    self.add(kind, rows)

    def union(self, kind, *, by_words=False):
        self.prepare(kind)
        name = self.prefix + 'all_' + kind
        same = ' AND '.join(f'h."{k}"=c."{k}"' for k in self.keys[kind])
        hot = f'SELECT * FROM main.{kind}'
        if by_words:
            # Expose the narrow column as content_text so SQLite pushes the
            # original LIKE into the words scan before the PK seek.
            columns = ','.join('w.text AS content_text' if c == 'content_text' else f'm."{c}"' for c in self.columns[kind])
            hot = f'''SELECT {columns} FROM main.message_search_words w CROSS JOIN main.messages m
                      ON m.id=w.message_id AND m.content_text=w.text'''
        self.db.execute(f'''CREATE TEMP VIEW {name} AS {hot}
            UNION ALL SELECT * FROM {self.table(kind)} c WHERE NOT EXISTS (
                SELECT 1 FROM main.{kind} h WHERE {same})''')
        self.views[kind] = name
        return f'temp.{name}'

    def _release_duplicate_keys(self, kind):
        """A retry admitted during an outage owns the receipt, not the older words."""
        if kind == 'messages':
            column = 'native_message_id'
            # Separate seeks imply the two partial UNIQUE indexes; a single
            # null-safe comparison can otherwise walk all hot messages.
            matches = ('h.platform=c.platform AND h.scope_id=c.scope_id AND h.native_message_id=c.native_message_id',
                       'h.platform=c.platform AND h.scope_id IS NULL AND c.scope_id IS NULL AND h.native_message_id=c.native_message_id')
        elif kind == 'message_deliveries':
            column = 'dedupe_key'
            matches = ('h.dedupe_key=c.dedupe_key',)
        else:
            return
        table = self.table(kind)
        conflicts = self.db.execute(' UNION ALL '.join(f'''SELECT c.id,h.id FROM {table} c CROSS JOIN main.{kind} h ON {match}
            WHERE c.{column} IS NOT NULL AND h.session_id IS NOT c.session_id AND h.id<>c.id''' for match in matches)).fetchall()
        for restored, current in conflicts:
            logging.getLogger(__name__).warning('Restoring %s %s without %s; hot row %s owns it',
                                                kind, restored, column, current)
            self.db.execute(f'UPDATE {table} SET {column}=NULL WHERE id=?', (restored,))

    def replay(self):
        # Deferred, bidirectional Turn/Delivery FKs are checked at the outer
        # commit. Only the matching PK may be skipped, never a UNIQUE collision.
        for kind in ('payload_blobs', 'skill_catalogs', 'messages', 'session_turns', 'message_deliveries',
                     'session_turn_replies', 'agent_events', 'agent_runs', 'message_revisions'):
            if kind not in self.columns:
                continue
            names = ','.join('"' + c.replace('"', '""') + '"' for c in self.columns[kind])
            self._release_duplicate_keys(kind)
            keys = ','.join(self.keys[kind])
            self.db.execute(f'''INSERT INTO main.{kind} ({names}) SELECT {names} FROM {self.table(kind)}
                WHERE true ORDER BY rowid ASC ON CONFLICT ({keys}) DO NOTHING''')
            self.db.execute(f'DROP TABLE {self.table(kind)}')
