"""Post-seal classification. No caller at startup; never acquires a seal or sends work.

The service holding the cutover lock passes the capability returned by its paired
verifier. Schedule rows cannot change after their seal, but registration, sign-out
and Session state can. Only the verified post-seal baseline is a historic witness.
"""
from __future__ import annotations

from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import datetime
import json
from pathlib import Path
import sqlite3
from typing import Iterator, Protocol

from core.mobile_health_contract import MobileError
from storage.mobile_store import MobileStore
from storage.system_schedule_service import _canonical_receipt, SystemScheduleServiceError

OPS = 'device_sealed_system_schedule_operations'
ATTEMPTS = 'device_sealed_system_schedule_attempts'


class VerifiedSource(Protocol):
    cut: str
    main: Path
    private: Path | None
    baseline: Path

    def existing_store(self) -> MobileStore | None: ...
    def mobile_store(self, *, create: bool = False) -> MobileStore: ...


@contextmanager
def readonly(path: Path, *, immutable: bool = False) -> Iterator[sqlite3.Connection]:
    uri = path.as_uri() + '?mode=ro' + ('&immutable=1' if immutable else '')
    with closing(sqlite3.connect(uri, uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute('BEGIN')
        yield conn


def require(condition):
    if not condition:
        raise MobileError('private_storage_unavailable', 503)


@dataclass(frozen=True)
class Item:
    id: str
    kind: str
    args: str
    session: str
    request: str
    instance: str
    binding: str
    subject: str
    device: str
    alias: str
    identifier: str
    removal: int
    since: int


@dataclass(frozen=True)
class Classification:
    outcome: str
    item: Item | None = None


def _receipt(row, op):
    if row['receipt_json'] is None:
        return None
    try:
        value = _canonical_receipt(json.loads(row['receipt_json'])).payload
    except (TypeError, ValueError, SystemScheduleServiceError) as exc:
        raise MobileError('private_storage_unavailable', 503) from exc
    require(row['lease_token'] and row['claim_state'] == 'settled' and
            (value['requestId'], value['operationId'], value['kind']) ==
            (row['request_id'], op['operation_id'], op['kind']) and
            row['device_id'] == op['bound_device_id'])
    return value


def classify(db, witnesses, op) -> Classification:
    """A readable lack of proof is a decision, not a failed scan. Do not advance clocks."""
    key = op['operation_id']
    attempts = list(db.execute(f'SELECT * FROM {ATTEMPTS} WHERE operation_id=? ORDER BY action,generation', (key,)))
    create = [a for a in attempts if a['action'] == 'create']
    removes = [a for a in attempts if a['action'] == 'cancel']
    require(len(create) == 1 and len(removes) + 1 == len(attempts) and create[0]['generation'] == 1)
    create, = create
    uncertain = False
    removed = False
    for a in attempts:
        require(a['instance_id'] == op['instance_id'] and type(a['generation']) is int and a['generation'] >= 1 and
                a['claim_state'] in ('pending', 'claimed', 'settled') and
                (a['claim_state'] != 'claimed' or a['lease_token']))
        receipt = _receipt(a, op)
        if a['lease_token'] and not receipt:
            uncertain = True
        if a['action'] == 'cancel' and receipt and receipt['state'] == 'cancelled':
            removed = True
    proof = witnesses.execute('SELECT * FROM device_schedule_links WHERE operation_id=?', (key,)).fetchone()
    receipt = _receipt(create, op)
    if uncertain or (receipt and receipt['state'] == 'scheduled' and create['terminal_state'] == 'cancelled'):
        return Classification('quarantine')
    if not create['lease_token']:
        return Classification('quarantine' if proof and proof['schedule_probe_binding'] else 'unissued')
    if removed:
        return Classification('removed')
    if not receipt or receipt['state'] != 'scheduled':
        # Some failed native outcomes still carry an OS identifier; never claim absence.
        return Classification('quarantine' if not receipt or receipt['systemIdentifier'] else 'not_set')
    require(create['terminal_state'] == 'scheduled' and receipt['fireAt'] == op['fire_at'] and
            receipt['timeZone'] == op['time_zone'])
    if not proof or proof['schedule_probe_binding'] or not proof['registry_activity_id']:
        return Classification('quarantine')
    scope = (proof['registry_binding'], proof['registry_subject'], proof['registry_device'])
    witness = witnesses.execute("SELECT 1 FROM remote_device_sessions WHERE binding=? AND subject=? AND device_id=? "
                                "AND identity_source='installation' AND kind='iphone_app' AND schedule_alias=? LIMIT 1",
                                (*scope, op['bound_device_id'])).fetchone()
    detached = witnesses.execute("SELECT 1 FROM device_activity_events WHERE binding=? AND subject=? AND device_id=? "
                                 "AND kind='signedOut' AND at>=? LIMIT 1",
                                 (*scope, int(datetime.fromisoformat(create['created_at']).timestamp()))).fetchone()
    if not witness or detached:
        return Classification('quarantine')
    return Classification('staged', Item(key, op['kind'], json.dumps({k: op[k] for k in ('title','fire_at','time_zone')}),
                                        op['session_id'], create['request_id'], op['instance_id'], *scope,
                                        op['bound_device_id'], receipt['systemIdentifier'],
                                        max((a['generation'] for a in removes), default=0),
                                        int(datetime.fromisoformat(create['created_at']).timestamp())))


_SCHEMA = '''CREATE TABLE IF NOT EXISTS channel_legacy_items (
 cut TEXT NOT NULL, id TEXT PRIMARY KEY, outcome TEXT NOT NULL,
 kind TEXT, args TEXT, session TEXT, request TEXT, instance TEXT, binding TEXT, subject TEXT,
 device TEXT, alias TEXT, identifier TEXT, removal INTEGER, since INTEGER
)'''


def stage_items(source: VerifiedSource) -> bool:
    """Record dispositions in the private destination, keeping sealed evidence intact.

    Recovery may enumerate again; a committed disposition is never overwritten.
    Empty schedule roots do not materialize a private store.
    """
    with readonly(source.main) as db, readonly(source.baseline / 'main.sqlite3', immutable=True) as witnesses:
        ops = db.execute(f'SELECT * FROM {OPS} ORDER BY operation_id')
        store = None
        for op in ops:
            if store is None:
                store = source.mobile_store(create=True)
                with store.transaction() as private:
                    private.execute(_SCHEMA)
                    private.execute('CREATE TABLE IF NOT EXISTS channel_legacy_publications(epoch TEXT PRIMARY KEY,cut TEXT NOT NULL)')
                    private.execute('CREATE INDEX IF NOT EXISTS chl_target ON channel_legacy_items'
                                    '(cut,binding,instance,subject,device,outcome)')
            with store.transaction() as private:
                existing = private.execute('SELECT cut FROM channel_legacy_items WHERE id=?', (op['operation_id'],)).fetchone()
                if existing:
                    require(existing[0] == source.cut)
                    continue
                result = classify(db, witnesses, op)
                values = dict(cut=source.cut, id=op['operation_id'], outcome=result.outcome)
                if result.item:
                    values.update(vars(result.item))
                private.execute(f"INSERT INTO channel_legacy_items ({','.join(values)}) "
                                f"VALUES ({','.join(':'+k for k in values)})", values)
        return store is not None
