"""Owner replies. The send owns the freeze; the actual user row owns publication.

Only opaque Delivery keys travel with Messages. Both version references and any
button binding stay in the private split row, including after snapshot disposal.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import json
import logging

from sqlalchemy.engine import Connection, Engine

from storage import message_revisions
from storage.rooms import room_of, shown_id
from storage.agent_session_rows import reserve_write_lock
from storage.context_boundary import latest, stamp_message

FACTS = '_revision_replies'
#: Of the messages above the one he answers: which of them his page showed in an older version.
OLDER = '_revision_older'
_MOST = 20


class ReservationFailed(RuntimeError):
    """No owner Delivery may commit without its required freeze."""


def admission(session_id: str, authority, held: object, others: object = None) -> Admission | None:
    from vibe.authorization import manages

    if not manages(authority):
        return None
    return Admission(session_id, held, others)


def _one(result):
    if result.rowcount != 1:
        raise ReservationFailed('Lost revision write')


def _hint(value):
    """A message and the version a page held of it. Never trusted, only looked up."""
    mid, number = (value.get('message_id'), value.get('revision')) if isinstance(value, dict) else (None, None)
    known = isinstance(mid, str) and 0 < len(mid) <= 256 and type(number) is int and 0 < number < 2 ** 63
    return (mid, number) if known else (None, None)


def _snapshot(conn, sid, mid, number):
    value = conn.exec_driver_sql('''
        SELECT r.display_json FROM message_revisions r JOIN messages m ON m.id=r.message_id
        WHERE r.message_id=? AND r.revision=? AND r.author_session_id=? AND m.session_id=r.author_session_id
    ''', (mid, number, sid)).scalar()
    return json.loads(value) if value else None


def _origin(display):
    # Restores always record the resolved origin, never a chain of references.
    ref = display.get('frozen_from')
    return int(ref.rsplit('@', 1)[1]) if ref else display['revision']


def wordings(conn: Connection, sid: str, mid: str, revision: int, limit: int):
    """Seek past the whole suffix of holds and retries, which are not partner edits."""
    with message_revisions.optional(conn):
        current = _snapshot(conn, sid, mid, revision)
        if not current:
            return [], 0
        origin = _origin(current)
        if not 1 < origin <= revision:
            return [], 0
        # A freeze precludes further edits. Seek from its resolved origin and use the small
        # command receipts to exclude withdrawals without decoding old message bodies.
        authored = ''' FROM message_revisions WHERE message_id=? AND author_session_id=? AND revision<=?
            AND (revision=1 OR (op_key IS NOT NULL AND json_extract(receipt_json,'$.withdrawn')=0))'''
        rows = conn.exec_driver_sql('SELECT revision, at, display_json' + authored + ' ORDER BY revision DESC LIMIT ?',
                                    (mid, sid, origin, limit)).all()
        if rows and rows[0].revision == origin:
            earlier = 0
            if len(rows) == limit and rows[-1].revision > 1:
                earlier = conn.exec_driver_sql('SELECT count(*)' + authored, (mid, sid, rows[-1].revision - 1)).scalar_one()
            return rows, len(rows) + earlier
    return [], 0


def _visible(conn, sid, mid, cut, *, pending=False):
    return message_revisions.visible_revision(message_revisions.display_target(conn, sid, mid), cut, pending=pending)


@dataclass
class Admission:
    sid: str
    hint: object
    others: object = None
    generation: str | None = None
    head: dict | None = None
    target: str | None = None
    held: dict | None = None
    current: dict | None = None
    unverified: bool = False
    loaded: bool = False
    older: list = field(default_factory=list)

    def load(self, conn: Connection, answer_id: str | None = None) -> None:
        try:
            self._load(conn, answer_id)
        except Exception as exc:
            raise ReservationFailed('Cannot establish freeze boundary') from exc

    def _load(self, conn: Connection, answer_id: str | None) -> None:
        if self.loaded or not self.generation:
            return
        self.loaded = True
        if not message_revisions.author_session(conn, self.sid):
            return
        cut = latest(conn, [(self.sid, None)])
        head = conn.exec_driver_sql('''
            SELECT * FROM message_revision_heads WHERE session_id=? AND generation=?
              AND root_event_id IS ? AND state IN ('live','withdrawn','pending')
        ''', (self.sid, self.generation, cut.event_id if cut else None)).mappings().first()
        if head:
            target = message_revisions.display_target(conn, self.sid, head['message_id'])
            high = message_revisions.visible_revision(target, cut, pending=head['state'] == 'pending')
            if high is not None:
                if high != (head['revision'] or 0):
                    raise ReservationFailed('Inconsistent revision head')
                self.head = dict(head)
        mid, number = _hint(self.hint)
        if mid and (not answer_id or mid == answer_id):
            high = (self.head['revision'] if self.head and self.head['message_id'] == mid
                    else _visible(conn, self.sid, mid, cut))
            if high and number <= high:
                display = _snapshot(conn, self.sid, mid, number)
                current = display if number == high else _snapshot(conn, self.sid, mid, high)
                if display and current:
                    self.held, self.current, self.target = display, current, mid
        if self.current is None and self.head and self.head['revision']:
            self.current = _snapshot(conn, self.sid, self.head['message_id'], self.head['revision'])
        for mid, number in dict(map(_hint, self.others[:_MOST] if isinstance(self.others, list) else ())).items():
            high = mid and mid != self.target and _visible(conn, self.sid, mid, cut)
            if high and number < high:
                seen, newest = (_snapshot(conn, self.sid, mid, each) for each in (number, high))
                if seen and newest and _origin(seen) < _origin(newest):
                    self.older.append([mid, _origin(seen), _origin(newest)])

    def answer_display(self, mid):
        if self.target == mid:
            return self.held
        if self.head and self.head['message_id'] == mid:
            return self.current
        return None

    def held_of(self, mid) -> int | None:
        """Which version of this message he had before him, where the page said so."""
        return self.held['revision'] if self.target == mid and self.held else None

    def freeze(self, conn: Connection, row: dict, answer) -> None:
        if not self.head and not self.target:
            return
        did = row['id']
        mid = self.head['message_id'] if self.head else self.target
        frozen = self.head['revision'] if self.head else None
        r = _origin(self.held) if self.held else None
        k = _origin(self.current) if self.current else None
        if self.held and self.current.get('frozen_from'):
            # A restore covers its predecessor. Suspend and re-pin alternate
            # the same two origins, even after this message loses the head.
            previous = _snapshot(conn, self.sid, self.target, self.current['revision'] - 1)
            if previous:
                k = max(k, _origin(previous))
        split = False
        if self.head and not self.head['freeze_delivery_id']:
            _one(conn.exec_driver_sql('''
                UPDATE message_revision_heads SET freeze_delivery_id=?
                WHERE session_id=? AND message_id=? AND freeze_delivery_id IS NULL AND generation=? AND revision IS ?
            ''', (did, self.sid, mid, self.generation, frozen)))
            if self.target == mid and r < k:
                split = True
                frozen = _restore(conn, self.sid, mid, self.held, did, held=True)
        elif self.head and self.head['freeze_delivery_id'] != did and self.head['reason'] is None:
            # Another reply now relies on this display. Even if it retires,
            # the original Delivery can no longer undo or re-pin the split.
            _one(conn.exec_driver_sql('''
                UPDATE message_revision_heads SET reason='shared'
                WHERE session_id=? AND message_id=? AND freeze_delivery_id=? AND reason IS NULL
            ''', (self.sid, mid, self.head['freeze_delivery_id'])))
        kind = 'choice_unverified' if self.unverified else ('choice' if answer.quick else 'text') if answer else None
        _one(conn.exec_driver_sql('''
            INSERT INTO message_revision_splits(delivery_id,session_id,message_id,answered_message_id,answered_revision,
                newer_revision,frozen_revision,choice,answer_kind,state) VALUES (?,?,?,?,?,?,?,?,?,?)
        ''', (did, self.sid, mid, self.target, r, k if r and k > r else None, frozen,
              answer.choice if kind == 'choice' else None, kind, 'pending' if split else 'witness')))


def _restore(conn, sid, mid, source, did, *, held=False):
    if not source:
        return None
    display = {**source, 'frozen_from': f'{mid}@{_origin(source)}'}
    if held:
        display['revision_restored'] = True
    else:  # Suspending a rejected send puts the partner's newer words back.
        display.pop('revision_restored', None)
    return message_revisions.change_display(conn, sid, mid, display, freeze=did)


def _split(conn, sid, did):
    """Never use a split as evidence for a different Delivery, room, Bot, or branch."""
    row = conn.exec_driver_sql('''
        SELECT s.*,d.submitted_at,d.message_id AS user_id,d.state AS delivery_state
        FROM message_revision_splits s JOIN message_deliveries d ON d.id=s.delivery_id
          AND coalesce(d.room_id,d.session_id)=s.session_id
        WHERE s.delivery_id=? AND s.session_id=?
    ''', (did, sid)).mappings().first()
    if not row:
        return None
    if not message_revisions.author_session(conn, sid):
        return None
    cut = latest(conn, [(sid, None)])
    target = row['answered_message_id'] or row['message_id']
    for mid in {row['message_id'], target}:
        number = _visible(conn, sid, mid, cut, pending=not row['frozen_revision'] and mid != row['answered_message_id'])
        if number is None:
            return None
        if mid == target:
            target_revision = number
    return dict(row, target_revision=target_revision)


def member_keys(rows):
    """Use only the host admission event. Null slots keep the real batch ordinals."""
    from storage.message_deliveries import delivery_admission_context

    if not any(FACTS in (row.get('delivery_history_json') or '') for row in rows):
        return []
    return [row['id'] if delivery_admission_context(row).get(FACTS) is True else None for row in rows]


def execution_facts(conn, sid, members, *, user_id=None):
    """Join only the admitted members, not a Session's changing latest reply."""
    from storage.room_numbers import number_for
    from storage.shown_words import shown_words

    result = []
    for i, did in enumerate(members, 1):
        try:
            if not isinstance(did, str):
                continue
            result += _older(conn, sid, did, user_id, i=i, n=len(members))
            row = _split(conn, sid, did)
            if not row or row['user_id'] != user_id or not (row['answered_revision'] or row['frozen_revision']):
                continue
            mid = row['answered_message_id'] or row['message_id']
            r, k = row['answered_revision'], row['newer_revision']
            fact = dict(id=str(number_for(conn, sid, mid) or mid), sent=row['submitted_at'], i=i, n=len(members), revised=(row['frozen_revision'] or 0) > 1)
            if r:
                held = _snapshot(conn, sid, mid, r)
                if not held:
                    continue
                fact.update(r=r, first_line=shown_words(held.get('text') or '').strip())
            if k:
                newer = _snapshot(conn, sid, mid, k)
                if not newer:
                    continue
                fact.update(k=k, split=row['state'] in ('pending', 'materialized'), tap=row['answer_kind'] == 'choice',
                            withdrawn=bool(newer.get('withdrawn')))
                if fact['withdrawn']:
                    display = _snapshot(conn, sid, mid, row['target_revision'])
                    fact['frozen_on_held'] = bool(display and display.get('frozen_from') and _origin(display) == r)
            result.append(fact)
        except Exception as exc:
            logging.getLogger(__name__).warning('Optional reply context unavailable: %s', type(exc).__name__)
    return result


def _older(conn, sid, did, user_id, **place):
    """What he had not seen of the messages above, told by their numbers."""
    from storage.message_deliveries import delivery_admission_context
    from storage.room_numbers import number_for
    from storage.shown_words import shown_words

    row = conn.exec_driver_sql('''SELECT delivery_history_json, submitted_at FROM message_deliveries
        WHERE id=? AND coalesce(room_id,session_id)=? AND message_id IS ?''', (did, sid, user_id)).mappings().first()
    return [dict(place, id=str(number_for(conn, sid, mid) or mid), sent=row['submitted_at'], revised=True, r=r, k=k,
                 first_line=shown_words((_snapshot(conn, sid, mid, r) or {}).get('text') or '').strip())
            for mid, r, k in delivery_admission_context(row).get(OLDER) or ()] if row else []


def answer_projection(conn, row, mid):
    """A late ACK may mark only the version that owned the choice."""
    if FACTS not in (row.get('delivery_history_json') or ''):
        return True
    sid = room_of(row)
    split = _split(conn, sid, row['id'])
    if not split or split['answer_kind'] == 'choice_unverified':
        return False
    if not split['answered_revision']:
        return split['message_id'] == mid
    if mid != split['answered_message_id']:
        return False
    display = _snapshot(conn, sid, mid, split['target_revision'])
    return bool(display and _origin(display) == split['answered_revision'])


def _successor(conn, split, at, user_id=None, ordinal=0):
    from storage.messages_service import canonical_message_timestamp

    at = canonical_message_timestamp(at)
    sid, mid, did = split['session_id'], split['message_id'], split['delivery_id']
    display = _snapshot(conn, sid, mid, split['newer_revision'])
    if not display:
        return
    body = {key: value for key, value in display.items()
            if key not in ('revision', 'revised_at', 'revision_restored', 'frozen_from', 'model', 'revising', 'revising_until', 'seen_revision')}
    text = body.pop('text', '') or ''
    body['kind'] = 'output'
    body['revision_successor'] = True
    if body.get('withdrawn') and display.get('revised_at'):
        body['revised_at'] = display['revised_at']
    # Binary ID tiebreaker, even on recovery long after the original acceptance.
    successor_id = f'{user_id}~r{ordinal:08d}' if user_id else f'{did}~retired'
    _one(conn.exec_driver_sql('''
        INSERT INTO messages(id,session_id,platform,author,type,source,content_text,content_json,metadata_json,
            created_at,updated_at,delivered_at,read_at) VALUES(?,?,'avibe','agent','output','agent',?,?,'{}',?,?,?,?)
    ''', (successor_id, sid, text, json.dumps(body), at, at, at, at)))
    stamp_message(conn, sid, successor_id)
    from storage import room_numbers, todo_telling

    room_numbers.promoted(conn, successor_id)
    # The partner's question follows its newer wording. A reader's marks stay where they were put.
    from storage.optional_step import StepFailed, optional_step

    try:
        with optional_step(conn):
            if conn.exec_driver_sql('''UPDATE message_todos SET message_id=?, answered_delivery_id=NULL, earlier_answers_json=NULL
                    WHERE message_id=? AND n=0 AND struck_at IS NULL''', (successor_id, mid)).rowcount:
                todo_telling.follow(conn, mid, successor_id)
    except StepFailed:
        logging.getLogger(__name__).warning('Could not move a to-do to its newer question', exc_info=True)
    _one(conn.exec_driver_sql("UPDATE message_revision_splits SET state=?,successor_id=? WHERE delivery_id=? AND state='pending'",
                              ('materialized' if user_id else 'retired', successor_id, did)))
    return successor_id


def _owns_unanswered_head(conn, split):
    from storage.message_deliveries import TOPIC_INPUT
    from storage.messages_service import BOT_PROFILE_ID_PREFIX, TRANSCRIPT_TYPES

    # Accepted input from any route protects the display. A queued owner
    # reply shares the fence; disabled taps still need the choice/ACK guards.
    return conn.exec_driver_sql(f'''
        SELECT 1 FROM message_revision_heads h JOIN messages m ON m.id=h.message_id AND m.session_id=h.session_id
        WHERE h.session_id=? AND h.message_id=? AND h.freeze_delivery_id=? AND h.state IN ('live','withdrawn')
          AND h.reason IS NULL AND json_extract(m.content_json,'$.quick_reply_chosen') IS NULL
          AND NOT EXISTS (
              SELECT 1 FROM message_answer_operations a JOIN message_deliveries d ON d.id=a.delivery_id
              WHERE a.session_id=h.session_id AND a.request_id=h.message_id AND a.delivery_id IS NOT NULL
                AND d.state!='retired'
          )
          AND NOT EXISTS (
              SELECT 1 FROM messages later WHERE later.session_id=h.session_id
                AND coalesce(later.delivered_at,later.created_at) >= coalesce(m.delivered_at,m.created_at)
                AND (coalesce(later.delivered_at,later.created_at),later.id) > (coalesce(m.delivered_at,m.created_at),m.id)
                AND later.id NOT GLOB ? AND later.type IN ({','.join('?' for _ in TRANSCRIPT_TYPES)})
                AND later.id NOT LIKE ?
          )
    ''', (split['session_id'], split['message_id'], split['delivery_id'], TOPIC_INPUT + '*', *TRANSCRIPT_TYPES,
          BOT_PROFILE_ID_PREFIX + '%')).first() is not None


def _resume(conn, split):
    sid, mid, did = split['session_id'], split['message_id'], split['delivery_id']
    if not _owns_unanswered_head(conn, split):
        # The newer words are already on the original row. The retry still
        # refers to the same held version, but must not post those words again.
        _one(conn.exec_driver_sql("UPDATE message_revision_splits SET state='witness' WHERE delivery_id=? AND state='suspended'",
                                  (did,)))
        return
    source = _snapshot(conn, sid, mid, split['answered_revision'])
    revision = _restore(conn, sid, mid, source, did, held=True)
    if revision is not None:
        _one(conn.exec_driver_sql("UPDATE message_revision_splits SET state='pending', frozen_revision=? WHERE delivery_id=?",
                                  (revision, did)))


def _retire(conn, row, split, event):
    from storage.message_deliveries import retryable_composer_rejection, turn_now_iso

    if row.get('dedupe_key') and retryable_composer_rejection(event) and _owns_unanswered_head(conn, split):
        sid, mid, did = split['session_id'], split['message_id'], split['delivery_id']
        if _restore(conn, sid, mid, _snapshot(conn, sid, mid, split['newer_revision']), did):
            _one(conn.exec_driver_sql("UPDATE message_revision_splits SET state='suspended' WHERE delivery_id=?", (did,)))
    else:
        from core import revision_events
        mid = _successor(conn, split, row.get('retired_at') or turn_now_iso())
        if mid:
            revision_events.defer(conn, split['session_id'], mid, new=True)


def transition(conn, row, state, event):
    if state == 'reserved':
        # Like first admission, a reclaim has no ordinary Message to preserve.
        # A failed re-pin must leave the same retirement retryable.
        if row['state'] == 'retired':
            try:
                split = _split(conn, room_of(row), row['id'])
                if split and split['state'] == 'suspended':
                    _resume(conn, split)
            except Exception as exc:
                raise ReservationFailed('Cannot re-pin suspended split') from exc
        return
    with message_revisions.optional(conn):
        split = _split(conn, room_of(row), row['id'])
        if split and split['state'] == 'pending':
            _retire(conn, row, split, event)


def materialize(conn, sid, members, user_id, at):
    """``sid`` and ``user_id`` name the room and the row shown there, not what the partner remembers."""
    # Only the actual insert returns an effect, never replay of its Delivery.
    if not isinstance(members, list):
        return ()
    created = []
    for ordinal, did in enumerate(members):
        if not isinstance(did, str):
            continue
        with message_revisions.optional(conn):
            split = _split(conn, sid, did)
            if split and split['state'] == 'pending' and (not split['user_id'] or shown_id(split['user_id']) == user_id):
                if mid := _successor(conn, split, at, user_id, ordinal):
                    created.append(mid)
    return tuple(created)


_PENDING = '''SELECT delivery_id,session_id FROM message_revision_splits
              WHERE state='pending' AND delivery_id>? ORDER BY delivery_id LIMIT 32'''


def maintain(engine: Engine, cursor: str = '') -> str:
    """Retry failed optional writes on the existing maintenance worker, even after disable.

    Never redispatch. Keyset pagination keeps a queued or missing source from
    starving later receipts; no writer lock for an empty page or a waiting send.
    """
    from storage import message_deliveries as deliveries
    from storage.background import run_update_event_transaction
    from core import revision_events

    with engine.connect() as conn:
        page = conn.exec_driver_sql(_PENDING, (cursor,)).all()
    for did, sid in page:
        with run_update_event_transaction(engine) as conn:
            row = deliveries.get_delivery(conn, did)
            if not row or row['state'] not in ('accepted', 'retired'):
                continue
            reserve_write_lock(conn)
            row = deliveries.get_delivery(conn, did)
            if not row or room_of(row) != sid or row['state'] not in ('accepted', 'retired'):
                continue
            with message_revisions.optional(conn):
                split = _split(conn, sid, did)
                if split:
                    if split['state'] != 'pending':
                        continue
                    if row['state'] == 'retired':
                        _retire(conn, row, split, deliveries.last_history_event(row))
                        continue
                    user_id = shown_id(row['message_id'])
                    user = conn.exec_driver_sql('''SELECT delivered_at,metadata_json FROM messages
                        WHERE id=? AND session_id=? AND author='user' ''', (user_id, sid)).first()
                    if user:
                        members = json.loads(user.metadata_json).get(FACTS, [])
                        if did in members:
                            mid = _successor(conn, split, user.delivered_at, user_id, members.index(did))
                            if mid:
                                revision_events.defer(conn, sid, mid, new=True)
                            continue
                # Only a successful terminal lookup can prove the source,
                # branch or accepted user is gone. Errors leave the key pending.
                conn.exec_driver_sql("UPDATE message_revision_splits SET state='discarded' "
                                     "WHERE delivery_id=? AND session_id=? AND state='pending'", (did, sid))
    return page[-1][0] if len(page) == 32 else ''
