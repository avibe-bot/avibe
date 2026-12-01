"""Write and recognize device evidence v1. Never open a live store or historical image here.

A published image proves answers only in its role's declared domain. The
issuer supplies already pinned post-seal snapshots. Source-side receipts are
computed as the source cursors are exhausted; independently reread the output
in insertion order (rowid), including on verification of a recovered image.
"""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import struct

from storage import device_evidence_domains as fmt


LIMIT = 16384
SCHEMAS = {'main': fmt.MAIN, 'private': fmt.PRIVATE}


def check(ok):
    if not ok:
        raise ValueError('invalid device evidence')


class Text(bytes):
    """SQLite TEXT, including invalid UTF-8; bytes without this tag are BLOB."""


def valid_utf8(raw):
    if raw is None:
        return True
    try:
        raw.decode('utf-8')
    except UnicodeDecodeError:
        return False
    return True


def _bind(query, params):
    # Python binds arbitrary bytes as BLOB. Restore the source storage class
    # explicitly, including when a private key becomes a main query parameter.
    parts = query.split('?')
    check(len(parts) == len(params) + 1)
    return parts[0] + ''.join(('CAST(? AS TEXT)' if isinstance(v, Text) else '?') + tail
                              for v, tail in zip(params, parts[1:]))


def _source_rows(spec, role, main, private):
    db = main if role == 'main' else private
    keys = ([()] if not spec.keys else () if private is None else private.execute(spec.keys))
    check_fields = fmt.readability(spec, db)
    for key in keys:
        sql = _bind(spec.query,key).replace(fmt.READABLE,check_fields)
        yield from db.execute(sql, tuple(key))


class Stream:
    def __init__(self):
        self.hash = hashlib.sha256()
        self.count = 0

    def add(self, row):
        self.count += 1
        for v in row:
            if v is None:
                tag, data = b'n', b''
            elif isinstance(v, int):
                tag, data = b'i', struct.pack('>q', v)
            elif isinstance(v, float):
                tag, data = b'f', struct.pack('>d', v)
            else:
                check(isinstance(v, bytes))
                tag, data = (b't' if isinstance(v, Text) else b'b'), v
            self.hash.update(tag + struct.pack('>Q', len(data)))
            self.hash.update(data)

    def receipt(self):
        return [self.count, self.hash.hexdigest()]


def _ddl(spec):
    # No column affinity: don't coerce a value already classified by SQLite.
    return (f'CREATE TABLE {spec.name}({spec.columns})',
            f'CREATE INDEX idx_{spec.name} ON {spec.name}({spec.index})')


def domain(role):
    # Bind the actual v1 predicate and private key derivation as well as the
    # projected schema. A later change cannot silently reinterpret old bytes.
    return {s.name: {'columns': s.columns, 'index': s.index, 'domain_sha256': hashlib.sha256(
        json.dumps([s.query,s.keys], separators=(',', ':')).encode()).hexdigest()} for s in SCHEMAS[role]}


def extract(role, main, private, out):
    """Caller owns all connections. Only the empty, registered stage is writable."""
    check(main.in_transaction and (private is None or private.in_transaction))
    # Preserve original TEXT bytes, not a transcode through Python's SQLite
    # interface. The released constructors create UTF-8 databases.
    check(all(db.execute('PRAGMA encoding').fetchone()[0] == 'UTF-8' for db in (main,private) if db is not None))
    main.create_function('device_utf8', 1, valid_utf8, deterministic=True)
    factories = [(db, db.text_factory) for db in (main, private) if db is not None]
    try:
        for db, _ in factories:
            db.text_factory = Text
        receipts = {}
        out.execute('BEGIN')
        for spec in SCHEMAS[role]:
            table, index = _ddl(spec)
            out.execute(table)
            # Maintain the index incrementally; no full-section sort scratch.
            out.execute(index)
            insert = f'INSERT INTO {spec.name} VALUES (' + ','.join('?' for _ in spec.columns.split(',')) + ')'
            stream = Stream()
            for row in _source_rows(spec, role, main, private):
                stream.add(row)
                out.execute(_bind(insert, row), tuple(row))
            receipts[spec.name] = stream.receipt()
        out.commit()
    finally:
        for db, factory in factories:
            db.text_factory = factory
    verify(out, role, receipts)
    return receipts


def verify(db: sqlite3.Connection, role: str, receipts: dict):
    expected = {sql for spec in SCHEMAS[role] for sql in _ddl(spec)}
    check({r[0] for r in db.execute('SELECT sql FROM sqlite_schema')} == expected)
    check([r[0] for r in db.execute('PRAGMA integrity_check(1)')] == ['ok'])  # this image only
    check(receipts.keys() == domain(role).keys())
    original = db.text_factory
    try:
        db.text_factory = Text
        for spec in SCHEMAS[role]:
            stream = Stream()
            for row in db.execute(f'SELECT {spec.columns} FROM {spec.name} ORDER BY rowid'):
                stream.add(row)
            check(stream.receipt() == receipts[spec.name])
    finally:
        db.text_factory = original


def manifest(raw, cut, present, *, sealed_epoch):
    check(len(raw) <= LIMIT)
    value = json.loads(raw)
    check(isinstance(value, dict) and set(value) == {'version','cut','layout','source','images'}
          and type(value['version']) is int and value['version'] == fmt.VERSION and value['cut'] == cut
          and value['layout'] == ('present' if present else 'witnessed-empty'))
    source = value['source']
    check(isinstance(source, dict) and set(source) == {'main','private','epoch','revisions','private_version'})
    for role in ('main', 'private') if present else ('main',):
        ident = source[role]
        check(isinstance(ident,list) and len(ident)==2 and all(type(n) is int and n>=0 for n in ident))
    from storage.device_private_namespace import VERSION as private_version
    check(type(source['epoch']) is int and source['epoch']==sealed_epoch and isinstance(source['revisions'],list)
          and bool(source['revisions']) and all(isinstance(v,str) and v for v in source['revisions']))
    check((type(source['private_version']) is int and source['private_version']==private_version) if present
          else source['private'] is None and source['private_version'] is None)
    images = value['images']
    check(isinstance(images, dict) and set(images) == ({'main','private'} if present else {'main'}))
    for role, image in images.items():
        check(isinstance(image, dict) and set(image) == {'sha256','domain','sections'} and image['domain'] == domain(role)
              and isinstance(image['sha256'], str) and re.fullmatch('[0-9a-f]{64}', image['sha256']))
        sections = image['sections']
        check(isinstance(sections, dict) and sections.keys() == domain(role).keys())
        for receipt in sections.values():
            check(isinstance(receipt,list) and len(receipt)==2 and type(receipt[0]) is int and receipt[0]>=0
                  and isinstance(receipt[1],str) and re.fullmatch('[0-9a-f]{64}',receipt[1]))
    return value, hashlib.sha256(raw).hexdigest()
