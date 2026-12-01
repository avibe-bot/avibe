"""Post-seal classification. No caller at startup; never acquires a seal or sends work.

The service holding the cutover lock passes the capability returned by its paired
verifier. Schedule rows cannot change after their seal, but registration, sign-out
and Session state can. Only the verified post-seal baseline is a historic witness.
"""
from __future__ import annotations

from contextlib import closing, contextmanager
from dataclasses import dataclass
import json
from pathlib import Path
import sqlite3
from typing import TYPE_CHECKING, Iterator

from core.mobile_health_contract import MobileError
from storage import device_legacy_schedule_evidence as evidence

OPS = 'device_sealed_system_schedule_operations'
ATTEMPTS = 'device_sealed_system_schedule_attempts'


if TYPE_CHECKING:
    from storage.device_cutover import SealedSource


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


def classify(db, witnesses, op) -> Classification:
    """Bad values are an item-local disposition. SQL, schema and I/O errors still escape."""
    try:
        return _classify(db, witnesses, evidence.decoded(op))
    except evidence.BAD_VALUE:
        return Classification('quarantine')


def _classify(db, witnesses, op):
    key = op['operation_id']
    for name in ('operation_id', 'session_id', 'instance_id'):
        evidence.identifier(op[name], name)
    evidence.released._kind(op['kind'])
    args = {k: op[k] for k in ('title', 'fire_at', 'time_zone')}
    evidence.schedule_args(args)
    attempts = evidence.timeline(db, ATTEMPTS, op)
    create, receipt = next(pair for pair in attempts if pair[0]['action'] == 'create')
    removes = [(a, r) for a, r in attempts if a['action'] == 'cancel']
    effects = [evidence.removal_effect(a, r) for a, r in removes]
    removed = 'removed' in effects
    uncertain = (create['lease_token'] and not receipt) or 'uncertain' in effects
    raw = next(evidence.raw_rows(witnesses, 'SELECT * FROM device_schedule_links WHERE operation_id=?', (key,)), None)
    proof = evidence.decoded(raw) if raw is not None else None
    if uncertain or (receipt and receipt['state'] == 'scheduled' and create['terminal_state'] == 'cancelled'):
        return Classification('quarantine')
    if not create['lease_token']:
        return Classification('quarantine' if proof and proof['schedule_probe_binding'] else 'unissued')
    if removed:
        return Classification('removed')
    if not receipt or receipt['state'] != 'scheduled':
        # Some failed native outcomes still carry an OS identifier; never claim absence.
        return Classification('quarantine' if not receipt or receipt['systemIdentifier'] else 'not_set')
    evidence.expect(create['terminal_state'] == 'scheduled' and receipt['fireAt'] == op['fire_at'] and
            receipt['timeZone'] == op['time_zone'])
    if not proof or proof['schedule_probe_binding'] or not proof['registry_activity_id']:
        return Classification('quarantine')
    scope = (proof['registry_binding'], proof['registry_subject'], proof['registry_device'])
    witness = witnesses.execute("SELECT 1 FROM remote_device_sessions WHERE binding=? AND subject=? AND device_id=? "
                                "AND identity_source='installation' AND kind='iphone_app' AND schedule_alias=? LIMIT 1",
                                (*scope, op['bound_device_id'])).fetchone()
    if not witness:
        return Classification('quarantine')
    # Releases promote the first claim to this installation. The pruned activity feed
    # is neither a detach ledger nor evidence that the OS still has the item.
    since = evidence.released._parse_instant(create['created_at'], field='created_at')
    return Classification('staged', Item(key, op['kind'], json.dumps(args),
                                        op['session_id'], create['request_id'], op['instance_id'], *scope,
                                        op['bound_device_id'], receipt['systemIdentifier'],
                                        max((a['generation'] for a, _ in removes), default=0), int(since.timestamp())))


_SCHEMA = '''CREATE TABLE IF NOT EXISTS channel_legacy_items (
 cut TEXT NOT NULL, id TEXT PRIMARY KEY, outcome TEXT NOT NULL,
 kind TEXT, args TEXT, session TEXT, request TEXT, instance TEXT, binding TEXT, subject TEXT,
 device TEXT, alias TEXT, identifier TEXT, removal INTEGER, since INTEGER, publication TEXT
)'''


def stage_items(source: SealedSource) -> bool:
    """Record dispositions in the private destination, keeping sealed evidence intact.

    Recovery may enumerate again; a committed disposition is never overwritten.
    Empty schedule roots do not materialize a private store.
    """
    with readonly(source.main) as db, readonly(source.baseline / 'main.sqlite3', immutable=True) as witnesses:
        ops = evidence.raw_rows(db, f'SELECT rowid AS source_rowid,* FROM {OPS} ORDER BY operation_id')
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
                key = evidence.item_key(op)
                existing = private.execute('SELECT cut FROM channel_legacy_items WHERE id=?', (key,)).fetchone()
                if existing:
                    require(existing[0] == source.cut)
                    continue
                result = classify(db, witnesses, op)
                values = dict(cut=source.cut, id=key, outcome=result.outcome)
                if result.item:
                    values.update(vars(result.item))
                private.execute(f"INSERT INTO channel_legacy_items ({','.join(values)}) "
                                f"VALUES ({','.join(':'+k for k in values)})", values)
        return store is not None
