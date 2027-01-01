"""CoreS3 recovery over the original Surface reservation and committed output.

Call inside the verified binding transaction (Store flock, then SQLite).
Writers require the caller's explicit BEGIN IMMEDIATE. Only the active envelope
owner can supply a drain. A live notification independently
proves a fresh completion on a live connection.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import hashlib
import json
import logging
import sqlite3

from sqlalchemy import select
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.exc import OperationalError, SQLAlchemyError

from config.json_time import utc_now
from core.surface_v1 import SurfaceError
from storage import compatibility, message_deliveries, surface_text, voice_hardware_setting as setting
from storage.models import session_turns, state_meta

logger = logging.getLogger(__name__)
MAX_PENDING = 128
RETENTION = timedelta(hours=24)
RECENT = timedelta(seconds=180)
OutputKey = tuple[str, str]


@dataclass(frozen=True)
class Projection:
    """The speech owner must classify every unreceived revision in page order.

    Only empty spoken_text may be skipped. A complete, attributable result
    beyond the playback budget can signal news, but has no speech parts.
    Missing coverage, incomplete pages and invalid output withhold news too.
    """
    parts: tuple[str, ...]
    covered: tuple[OutputKey, ...]
    skipped: tuple[OutputKey, ...]
    over_budget: bool = False


@dataclass(frozen=True)
class Result:
    scope: tuple
    request_id: str
    delivery_id: str
    turn_id: str
    outputs: tuple[OutputKey, ...]
    skipped: tuple[OutputKey, ...]
    # Transient projection, never saved or compared for receipt identity.
    parts: tuple[str, ...] = field(compare=False, repr=False)
    over_budget: bool
    # The attributed immutable admission instant. Its age is checked only
    # before audio starts; a matching drain must survive the passage of time.
    requested_at: datetime | None
    expires_at: datetime

    @property
    def rendered_revision(self) -> str:
        return _rendered_revision(self.turn_id, self.outputs, self.skipped, self.parts)

    def recent_at(self, now: datetime) -> bool:
        return self.requested_at is not None and timedelta(0) <= now - self.requested_at <= RECENT


@dataclass(frozen=True)
class _OutputFacts:
    delivery_id: str
    turn_id: str
    keys: tuple[OutputKey, ...]
    rows: list[dict]
    requested_at: datetime | None
    expires_at: datetime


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
                or any(not isinstance(rev, str) for rev in entry['settled'].values())
                or ('audio_too_long' in entry and (not isinstance(entry['audio_too_long'], str)
                                                  or len(entry['audio_too_long']) != 64))):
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


def _instant(value):
    if not isinstance(value, str):
        return None
    try:
        instant = datetime.fromisoformat(value.replace('Z', '+00:00'))
        return instant if instant.utcoffset() is not None else None
    except (ValueError, OverflowError):
        return None


def _eligible_until(terminal_at: str | None) -> datetime | None:
    """Derive the refresh deadline from the original terminal instant."""
    completed = _instant(terminal_at)
    if completed is not None:
        try:
            now = utc_now()
            expires = completed + RETENTION
            if completed <= now < expires:
                return expires
        except (ValueError, TypeError, OverflowError):
            pass
    return None


def _output_facts(conn, binding, scope, rid, entry):
    state = surface_text._status(conn, binding, rid)
    delivery_id = entry['delivery']
    if (state['original_delivery_id'] != delivery_id or not state['completed']
            or state['outcome'] != 'completed' or state['state'] != 'accepted'):
        return None
    # Surface status intentionally exposes no terminal timestamp on the wire.
    # Read just the accepted Turn's timestamp in the caller's same snapshot.
    terminal_at = conn.scalar(select(session_turns.c.terminal_at).where(session_turns.c.id == state['turn_id']))
    expires = _eligible_until(terminal_at)
    if expires is None:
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
    requested_at = _instant(event.get('at'))
    if requested_at is not None and requested_at > expires - RETENTION:
        requested_at = None
    return _OutputFacts(delivery_id, state['turn_id'], tuple(keys), outputs,
                        requested_at, expires)


def _complete_partition(keys, covered, skipped):
    # Preserve page order and account for every current revision exactly once.
    skipped_keys = set(skipped)
    return (bool(covered) and skipped == tuple(key for key in keys if key in skipped_keys)
            and covered == tuple(key for key in keys if key not in skipped_keys))


def _rendered_revision(turn_id, covered, skipped, parts):
    """One receipt-free fingerprint for the whole rendered envelope, never its text."""
    encoded = json.dumps((turn_id, covered, skipped, parts), separators=(',', ':'))
    return hashlib.sha256(encoded.encode()).hexdigest()


def _result(conn, binding, scope, rid, entry, playable):
    facts = _output_facts(conn, binding, scope, rid, entry)
    if facts is None:
        return None
    projection = playable(facts.rows)
    if (not isinstance(projection, Projection) or type(projection.over_budget) is not bool
            or bool(projection.parts) == projection.over_budget
            or not _complete_partition(facts.keys, projection.covered, projection.skipped)):
        return None
    oversized = projection.over_budget or ('audio_too_long' in entry and entry['audio_too_long'] ==
        _rendered_revision(facts.turn_id, projection.covered, projection.skipped, projection.parts))
    return Result(scope, rid, facts.delivery_id, facts.turn_id, projection.covered, projection.skipped,
                  () if oversized else projection.parts, oversized, facts.requested_at, facts.expires_at)


def _safe_read(read, *args):
    try:
        return read(*args)
    except (SurfaceError, ValueError, TypeError, KeyError, AttributeError, RecursionError):
        return None
    except OperationalError as error:
        # JSON extraction can discover a corrupt persisted optional fact before
        # Python sees its shape. Recognize that read failure alone; never hide
        # a busy database, IO error or a failed receipt write.
        if isinstance(error.orig, sqlite3.OperationalError) and str(error.orig) == "malformed JSON":
            return None
        raise


def _window(conn, store, binding):
    try:
        scope = _scope(conn, store, binding)
        if scope:
            return scope, _load(conn, scope)
    except (ValueError, TypeError, KeyError, AttributeError, RecursionError, OSError):
        pass
    return None, {}


def awaiting_wake(conn, store, binding, playable, *, include_news=False):
    """Recover complete speech, or include attributable over-budget news.

    Every durable entry defaults to awaiting wake. A live opportunity is never
    reconstructed from a timestamp, badge ack, restart or notification tick.
    """
    scope, entries = _window(conn, store, binding)
    results = []
    for rid, entry in entries.items():
        result = _safe_read(_result, conn, binding, scope, rid, entry, playable)
        if result and (include_news or not result.over_budget):
            results.append(result)
    return tuple(results)


def current_result(conn, store, binding, request_id, playable):
    """Revalidate one offered revision rather than scanning the entire badge."""
    scope, entries = _window(conn, store, binding)
    entry = entries.get(request_id)
    return _safe_read(_result, conn, binding, scope, request_id, entry, playable) if entry else None


def mark_audio_too_long(conn, store, binding, prepared, playable):
    """Mark one measured over-budget rendering in its existing request entry."""
    scope, entries = _window(conn, store, binding)
    entry = entries.get(prepared.request_id)
    if scope != prepared.scope or not entry or not prepared.parts or prepared.over_budget:
        return False
    current = _safe_read(_result, conn, binding, scope, prepared.request_id, entry, playable)
    if current != prepared or current.parts != prepared.parts:
        return False
    entry['audio_too_long'] = prepared.rendered_revision
    _save(conn, scope, entries)
    return True


def settle(conn, store, binding, active, receipt, *, phase):
    """Only the current owner's full drain can advance these exact revisions."""
    if (phase != 'drained' or active is None or active != receipt or not active.segments
            or active.result.over_budget):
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
    # Admission proved the spoken partition. Recheck its original durable
    # revisions and lifetime, not how current display names would render them.
    facts = _safe_read(_output_facts, conn, binding, scope, result.request_id, entry)
    if (facts is None or facts.delivery_id != result.delivery_id or facts.turn_id != result.turn_id
            or facts.expires_at != result.expires_at or facts.requested_at != result.requested_at
            or not _complete_partition(facts.keys, result.outputs, result.skipped)):
        return False
    entry['settled'].update(result.outputs)
    _save(conn, scope, entries)
    return True
