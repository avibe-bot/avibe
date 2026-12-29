"""CoreS3 recovery over the original Surface reservation and committed output.

Call inside the verified binding transaction (Store flock, then SQLite).
Writers require the caller's explicit BEGIN IMMEDIATE. Only the active envelope
owner can supply a drain. This slice grants recovery on wake only. A later live
notification must independently prove a fresh completion on a live connection.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import hashlib
import json
import logging

from sqlalchemy import select
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.exc import SQLAlchemyError

from config.json_time import utc_now
from core.surface_v1 import SurfaceError
from storage import compatibility, message_deliveries, surface_text, voice_hardware_setting as setting
from storage.models import session_turns, state_meta

logger = logging.getLogger(__name__)
MAX_PENDING = 128
RETENTION = timedelta(hours=24)
OutputKey = tuple[str, str]


@dataclass(frozen=True)
class Projection:
    """The speech owner must classify every unreceived revision in page order.

    Only empty spoken_text may be skipped. A budget failure, incomplete page
    or temporarily unavailable output withholds the whole projection.
    """
    parts: tuple[str, ...]
    covered: tuple[OutputKey, ...]
    skipped: tuple[OutputKey, ...]


@dataclass(frozen=True)
class Result:
    scope: tuple
    request_id: str
    delivery_id: str
    outputs: tuple[OutputKey, ...]
    skipped: tuple[OutputKey, ...]
    # Transient projection, never saved or compared for receipt identity.
    parts: tuple[str, ...] = field(compare=False, repr=False)


@dataclass(frozen=True)
class Envelope:
    result: Result
    connection_epoch: str
    notify_id: str
    playback_id: str
    request_id: str
    segments: tuple[str, ...]


def _scope(conn, store, binding):
    from avibe_device.continuity import verified_revision

    # Official restore refuses post-cut images. The same boundary must gate
    # both the creation and consumption of a recovery window.
    epoch = compatibility.read_compatibility_epoch(conn.connection.driver_connection)
    if not compatibility._served_post_cut_epoch(epoch):
        return None
    row = store._read()
    current = row['binding']
    revision = verified_revision(store.path, row)
    stamp = setting.enabled_stamp(conn)
    if (not revision or not stamp or not current or current.get('confirmed_at') is None
            or binding.binding_id != current['binding_id'] or binding.generation != row['generation']
            or binding.bot != current['bot'] or binding.surface_id != 'hardware:' + binding.binding_id):
        return None
    return (binding.binding_id, binding.generation, revision, binding.bot, binding.bot_agent_id, stamp)


def _load(conn, scope):
    raw = conn.scalar(select(state_meta.c.value_json).where(state_meta.c.key == setting.PENDING_KEY))
    if raw is None:
        return {}
    record = json.loads(raw)
    if record['scope'] != list(scope):
        return {}
    entries = record['requests']
    if not isinstance(entries, dict) or len(entries) > MAX_PENDING:
        raise ValueError('invalid recovery window')
    for entry in entries.values():
        if (not isinstance(entry['delivery'], str) or not isinstance(entry['settled'], dict)
                or any(not isinstance(rev, str) for rev in entry['settled'].values())):
            raise ValueError('invalid recovery entry')
    return entries


def _save(conn, scope, entries):
    stmt = insert(state_meta).values(key=setting.PENDING_KEY,
        value_json=json.dumps({'scope': scope, 'requests': entries}),
        updated_at=datetime.now(timezone.utc).isoformat())
    conn.execute(stmt.on_conflict_do_update(index_elements=[state_meta.c.key],
        set_={'value_json': stmt.excluded.value_json, 'updated_at': stmt.excluded.updated_at}))


def reserve(conn, store, binding, request_id, text, *, protected=None):
    """Reserve work first. An optional savepoint shares the outer commit and rollback."""
    origin = {'origin': 'voice_hardware', 'policy': 'can_act', 'launch_id': binding.launch.launch_id}
    try:
        scope = _scope(conn, store, binding)
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        scope = None
    if scope:
        origin['target_revision'] = scope[2]
    state, created = surface_text.reserve_in(conn, binding, request_id, text, origin=origin)
    if created and scope:
        try:
            with conn.begin_nested():
                entries = _load(conn, scope)
                if len(entries) == MAX_PENDING:
                    oldest = next(key for key in entries if key != protected)
                    del entries[oldest]
                entries[request_id] = {'delivery': state['original_delivery_id'], 'settled': {}}
                _save(conn, scope, entries)
        except SQLAlchemyError as error:
            # The savepoint must have rolled back and the physical outer writer
            # must still exist. Never claim admission after a lost transaction.
            if conn.invalidated or not conn.in_transaction() or not conn.connection.driver_connection.in_transaction:
                raise
            logger.warning("Optional device recovery write refused: %s", type(error).__name__)
        except (ValueError, TypeError, KeyError, AttributeError, RecursionError):
            logger.warning("Invalid optional device recovery window")
    return state, created


def contains(conn, store, binding, request_id):
    """Used only for an exact retry; new work never depends on the window."""
    try:
        scope = _scope(conn, store, binding)
        return bool(scope and request_id in _load(conn, scope))
    except (ValueError, TypeError, KeyError, AttributeError, RecursionError, OSError):
        return False


def _within_retention(terminal_at: str | None) -> bool:
    """Use the original completion instant on every read, including at drain."""
    if not isinstance(terminal_at, str):
        return False
    try:
        completed = datetime.fromisoformat(terminal_at.replace('Z', '+00:00'))
        if completed.tzinfo is None:
            return False
        age = utc_now() - completed
    except (ValueError, OverflowError):
        return False
    return timedelta(0) <= age < RETENTION


def _result(conn, binding, scope, rid, entry, playable):
    state = surface_text._status(conn, binding, rid)
    delivery_id = entry['delivery']
    if (state['original_delivery_id'] != delivery_id or not state['completed']
            or state['outcome'] != 'completed' or state['state'] != 'accepted'):
        return None
    # Surface status intentionally exposes no terminal timestamp on the wire.
    # Read just the accepted Turn's timestamp in the caller's same snapshot.
    terminal_at = conn.scalar(select(session_turns.c.terminal_at).where(session_turns.c.id == state['turn_id']))
    if not _within_retention(terminal_at):
        return None
    original = message_deliveries.get_delivery(conn, delivery_id)
    event = message_deliveries.initial_delivery_event(original)
    context = event.get('context')
    fact = context.get(surface_text.FACT) if isinstance(context, dict) else None
    if (event.get('kind') != 'admission' or not isinstance(fact, dict) or fact.get('origin') != 'voice_hardware' or fact.get('kind') != 'voice_hardware'
            or fact.get('policy') != 'can_act' or fact.get('surface_id') != binding.surface_id
            or fact.get('request_id') != rid or fact.get('target_revision') != scope[2]):
        return None
    page = surface_text._output_page(conn, binding, state, 0)
    if not page['outputs_complete']:
        return None
    keys = []
    outputs = []
    for output in page['outputs']:
        oid, text = output['output_id'], output['text']
        revision = hashlib.sha256(text.encode()).hexdigest()
        if entry['settled'].get(oid) != revision:
            keys.append((oid, revision))
            outputs.append(output)
    if not outputs:
        return None
    projection = playable(outputs)
    if not projection or not projection.parts or not projection.covered:
        return None
    # Check an exact ordered partition of the current page. A duplicate, stale
    # revision, omission or extra key cannot become a partial receipt.
    skipped = set(projection.skipped)
    if (projection.skipped != tuple(key for key in keys if key in skipped)
            or projection.covered != tuple(key for key in keys if key not in skipped)):
        return None
    return Result(scope, rid, delivery_id, projection.covered, projection.skipped, projection.parts)


def awaiting_wake(conn, store, binding, playable):
    """Count and recover the same set. The projector returns a complete Projection.

    Every durable entry defaults to awaiting wake. A live opportunity is never
    reconstructed from a timestamp, badge ack, restart or notification tick.
    """
    try:
        scope = _scope(conn, store, binding)
        if not scope:
            return ()
        entries = _load(conn, scope)
    except (ValueError, TypeError, KeyError, AttributeError, RecursionError, OSError):
        return ()
    results = []
    for rid, entry in entries.items():
        try:
            result = _result(conn, binding, scope, rid, entry, playable)
        except (SurfaceError, ValueError, TypeError, KeyError, AttributeError, RecursionError):
            continue
        if result:
            results.append(result)
    return tuple(results)


def settle(conn, store, binding, active, receipt, *, phase, playable):
    """Only the current owner's full drain can advance these exact revisions."""
    if phase != 'drained' or active is None or active != receipt or not active.segments:
        return False
    result = active.result
    try:
        scope = _scope(conn, store, binding)
        if not scope or scope != result.scope:
            return False
        entries = _load(conn, scope)
    except (ValueError, TypeError, KeyError, AttributeError, RecursionError, OSError):
        return False
    entry = entries.get(result.request_id)
    if not entry:
        return False
    try:
        current = _result(conn, binding, scope, result.request_id, entry, playable)
    except (SurfaceError, ValueError, TypeError, KeyError, AttributeError, RecursionError):
        # The original request or its attested carry can disappear mid-playback.
        return False
    if current != result:
        return False
    entry['settled'].update(result.outputs)
    _save(conn, scope, entries)
    return True
