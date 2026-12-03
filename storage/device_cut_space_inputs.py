"""Bounded observations of the work of the device cut, *before* either seal.

Inputs are dedicated, already admitted read transactions. These counts are
never witnesses or proof that a cut is authorized. Exceeding the work budget
is an unknown plan, not an estimate from the rows visited so far.
"""
from __future__ import annotations

from contextlib import closing, ExitStack
from dataclasses import dataclass
import sqlite3
from time import monotonic

from storage import device_evidence_domains as fmt
from storage.device_evidence_slice import Text, _bind
from storage.mobile_store import install_mobile_schema


class UnknownPlan(ValueError):
    pass


@dataclass(frozen=True)
class Footprint:
    main_schema: int
    private_schema: int
    evidence_payload: int
    evidence_rows: int
    stage_payload: int
    stage_rows: int
    index_payload: int
    index_rows: int
    main_page: int
    private_page: int


def _released(sql):
    return sql.replace('device_sealed_system_schedule_', 'system_schedule_').replace('device_private_', '')


def _width(columns):
    return '+'.join(f'coalesce(length(CAST({col} AS BLOB)),0)' for col in columns)


def _index_observations(private, measure):
    # Derive missing key layouts from the same schema installer as the seal;
    # refuse unfamiliar expression indexes rather than guess their sort cost.
    size = rows = 0
    with closing(sqlite3.connect(':memory:')) as template:
        install_mobile_schema(template)
        actual = {r[0] for r in private.execute("SELECT name FROM sqlite_schema WHERE type='index'")}
        for table, name in template.execute("SELECT tbl_name,name FROM sqlite_schema WHERE type='index' AND sql IS NOT NULL"):
            if name in actual:
                continue
            if table not in ('devices','requests','pairings'):
                raise UnknownPlan('unrecognized index work')
            cols = {r[1] for r in private.execute(f'PRAGMA table_info({table})')}
            fields = []
            for _, _, col in template.execute(f'PRAGMA index_info({name})'):
                if col in cols:
                    fields.append(col)
                elif col in ('owner_subject','consent_device_id'):
                    fields.append('NULL')  # appended NULL before index creation
                else:
                    raise UnknownPlan('unknown index column')
            n, b = measure(private, f'SELECT {_width(fields)} FROM {table}')
            rows += n
            size += b
    return rows, size


def observe(main, private, *, max_steps: int, seconds: float, max_key_bytes: int) -> Footprint:
    """The caller supplies a finite planning budget, not capacity coefficients."""
    if not (type(max_steps) is int and 0 < max_steps and type(max_key_bytes) is int and 0 < max_key_bytes
            and 0 < seconds < float('inf')):
        raise UnknownPlan('missing planning limits')
    deadline = monotonic() + seconds
    def tick(cost):
        nonlocal max_steps
        max_steps -= cost
        return max_steps < 0 or monotonic() >= deadline
    def charge():
        if tick(1):
            raise UnknownPlan('planning budget exhausted')
    def measure(db, sql, params=()):
        count = total = 0
        charge()
        for (width,) in db.execute(sql, params):
            charge()
            count += 1
            total += width
        return count, total
    def schema(db):
        return measure(db, 'SELECT coalesce(length(CAST(sql AS BLOB)),0) FROM sqlite_schema')[1]
    def keys(spec):
        if not spec.keys:
            yield ()
        elif private is not None:
            # Refuse oversized cross-store parameters before Python materializes
            # them. The extraction itself has no truncation or row cap.
            sql = _released(spec.keys)
            cols = sql.partition(' FROM ')[0].removeprefix('SELECT ').split(',')
            names = ','.join('c'+str(i) for i in range(len(cols)))
            width = _width(names.split(','))
            query = f'WITH k({names}) AS ({sql}) SELECT {width},' + ','.join(
                f'CASE WHEN {width}<=? THEN {c} END' for c in names.split(',')) + ' FROM k'
            original = private.text_factory
            try:
                private.text_factory = Text
                for row in private.execute(query, (max_key_bytes,)*len(cols)):
                    charge()
                    if row[0] > max_key_bytes:
                        raise UnknownPlan('cross-store key exceeds planning budget')
                    yield row[1:]
            finally:
                private.text_factory = original

    with ExitStack() as stack:
        for db in (main,private):
            if db is not None:
                if not db.in_transaction:
                    raise UnknownPlan('unbound preflight snapshot')
                if db.execute('PRAGMA encoding').fetchone()[0] != 'UTF-8':
                    raise UnknownPlan('unrecognized source text encoding')
                stack.callback(db.set_progress_handler, None, 0)
                db.set_progress_handler(lambda: int(tick(256)), 256)
        if main.execute("SELECT 1 FROM state_meta WHERE key='device.storage.cut.v1'").fetchone():
            raise UnknownPlan('cut already started')
        if private is not None and private.execute('PRAGMA user_version').fetchone()[0] not in (1,2):
            raise UnknownPlan('not a released private store')
        evidence_rows = evidence_payload = 0
        for db, specs in ((main,fmt.MAIN),(private,fmt.PRIVATE)):
            if db is None:
                continue
            for spec in specs:
                sql = _released(spec.query).replace(fmt.READABLE, '1')
                sql = f'WITH x({spec.columns}) AS ({sql}) SELECT {_width(spec.columns.split(","))} FROM x'
                for key in keys(spec):
                    n,b = measure(db, _bind(sql,key), key)
                    evidence_rows += n
                    evidence_payload += b
        # Disposition, debt and notice writes can include a title, identifier or
        # receipt whose width isn't in the evidence itself. Never size them from
        # a sampled average or include unrelated messages or Health days.
        stage_rows = stage_payload = 0
        for table in ('system_schedule_operations','system_schedule_attempts'):
            cols = [r[1] for r in main.execute(f'PRAGMA table_info({table})')]
            if not cols or not all(c.isidentifier() for c in cols):
                raise UnknownPlan('unknown schedule input')
            n,b = measure(main, f'SELECT {_width(cols)} FROM {table}')
            stage_rows += n
            stage_payload += b
        rows,size = _index_observations(private,measure) if private is not None else (0,0)
        return Footprint(schema(main),schema(private) if private is not None else 0, evidence_payload,evidence_rows,
                         stage_payload,stage_rows,size,rows,main.execute('PRAGMA page_size').fetchone()[0],
                         private.execute('PRAGMA page_size').fetchone()[0] if private is not None else 0)
