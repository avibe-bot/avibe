"""Session-owned envelopes. Held text never enters the Run or delivery machinery."""

from datetime import datetime, timedelta
from fnmatch import fnmatchcase
import json

from sqlalchemy.engine import Connection
from sqlalchemy.exc import SQLAlchemyError

from config.json_time import utc_now
from storage.agent_session_rows import reserve_write_lock
from storage.message_deliveries import _utc_instant
from storage.message_when import message_when

_MONTH = timedelta(days=30)
_WEEK = timedelta(days=7)


def answer_error(conn, sender, receiver, number, now):
    """Both admission paths must check under the writer, before creating any side effect."""
    if number is None:
        return None
    if type(number) is int and 0 < number < 2**63:
        row = conn.exec_driver_sql("""
            SELECT held_state, body_until FROM agent_messages
            WHERE number=? AND sender_session_id=? AND receiver_session_id=?
        """, (number, receiver, sender)).first()
        if row and row.held_state in (None, 'read'):
            return None
        if row and row.held_state == 'waiting' and row.body_until > now.isoformat():
            return 'unread_answer'
    return 'wrong_answer'


def keep_message(conn: Connection, sender: str, receiver: str, body: str, *, answers=None, no_reply=False) -> dict:
    """After the same target and Agent admission as a push. Caller owns commit."""
    if not sender:
        return dict(ok=False, code='needs_session')
    if not body.strip():
        raise ValueError('empty_message')
    reserve_write_lock(conn)
    now = utc_now()
    if conn.exec_driver_sql("SELECT count(*) FROM agent_sessions WHERE id IN (?,?) AND status='active'",
                            (sender, receiver)).scalar() != len({sender, receiver}):
        return dict(ok=False, code='unknown_address')
    if error := answer_error(conn, sender, receiver, answers, now):
        return dict(ok=False, code=error, number=answers)
    if conn.exec_driver_sql("SELECT 1 FROM session_delegations WHERE sender_session_id=? "
                            "AND recipient_session_id=? AND state='open'", (receiver, sender)).first():
        return dict(ok=False, code='waiting_for_answer')
    number = conn.exec_driver_sql("""
        INSERT INTO agent_messages(sender_session_id,receiver_session_id,wished,reply_wanted,answers,
                                   created_at,held_state,body_until) VALUES (?,?,'later',?,?,?,'waiting',?)
    """, (sender, receiver, not no_reply, answers, now.isoformat(), (now + _MONTH).isoformat())).lastrowid
    try:
        conn.exec_driver_sql('INSERT INTO agent_message_bodies(number,body) VALUES (?,?)', (number, body))
    except SQLAlchemyError:
        raise RuntimeError('message_body_write_failed') from None  # never log SQL parameters
    result = dict(ok=True, number=number, kept=True)
    if line := message_when(conn, number):
        result['when'] = line
    return result


def _erase(conn, where, params, now, state='not_delivered'):
    # A read envelope survives erasure. A delayed sweep must not restart the failure clock.
    ids = conn.exec_driver_sql(f"""
        UPDATE agent_messages SET body_until=NULL,
          settled_at=CASE WHEN held_state='waiting' THEN min(body_until,?) ELSE settled_at END,
          held_state=CASE WHEN held_state='waiting' THEN ? ELSE held_state END
        WHERE body_until IS NOT NULL AND ({where}) RETURNING number
    """, (now.isoformat(), state, *params)).scalars().all()
    if ids:
        conn.exec_driver_sql('DELETE FROM agent_message_bodies WHERE number IN (SELECT value FROM json_each(?))',
                             (json.dumps(ids),))
    return len(ids)


def expire_messages(conn: Connection, now: datetime) -> int:
    return _erase(conn, 'number IN (SELECT number FROM agent_messages WHERE body_until<=? ORDER BY body_until LIMIT 100)',
                  (now.isoformat(),), now)


def archive_mailbox(conn: Connection, sid: str, now: datetime) -> None:
    # An outgoing report belongs to its receiver even if the reporting Session is gone.
    _erase(conn, "receiver_session_id=? AND held_state IN ('waiting','read')", (sid,), now)
    conn.exec_driver_sql('DELETE FROM session_message_when WHERE session_id=?', (sid,))


# The same receiver/state/date index serves the unread badge and both kinds of history.
_HISTORY = """m.number IN (
    SELECT number FROM agent_messages WHERE receiver_session_id=:sid AND held_state IS NULL AND created_at>=:month
    UNION ALL SELECT number FROM agent_messages WHERE receiver_session_id=:sid
        AND held_state IN ('waiting','read') AND created_at>=:month
)"""
# Only kept mail can expire at day 30 and still need seven days in the default outbox.
_OPEN = """m.created_at>=:earliest AND (m.held_state IN ('waiting','not_delivered')
    OR (m.created_at>=:month AND r.status!='succeeded' AND (r.completed_at IS NULL OR r.completed_at>=:week)))"""


def _attempt_evidence(row):
    # Only a definitive negative settles an attempt. Start close events have
    # no attempt id (the Turn, not the Delivery, owns it); steers retain theirs.
    unresolved, start = {}, None
    for event in json.loads(row.delivery_history_json or '{}').get('events', []):
        if not isinstance(event, dict):
            return 'not_certain'
        kind, outcome = event.get('kind'), event.get('outcome')
        if kind == 'turn_carry' or outcome == 'accepted':
            return 'delivered'
        if kind == 'admission' or not outcome and kind not in ('start', 'steer'):
            continue
        attempt = event.get('attempt_id')
        if kind == 'start':
            if attempt:
                start = attempt
            else:
                attempt, start = start, None
        elif kind == 'steer' and outcome in ('pending_native_identity', 'target_changed_before_claim'):
            continue  # no native write attempted
        elif kind == 'interrupt_join' and outcome in ('coalesced_to_queue', 'control_slot_claimed',
                                                       'refused_to_p3', 'service_shutdown_deferred', 'scheduled_input_expired'):
            continue
        if (outcome == 'not_written' or kind == 'start' and outcome in ('canceled', 'invalid_input')
                or kind == 'steer' and outcome in ('refused', 'not_active')):
            unresolved.pop((kind, attempt), None)
        else:
            unresolved[kind, attempt] = outcome
    # A live write is in flight only if it accounts for ALL outstanding evidence.
    if (len(unresolved) == 1 and row.status in ('pending', 'queued', 'running', 'processing')
            and row.start_receipt_outcome is None and row.current_receipt_outcome is None):
        if row.delivery == 'claimed' and row.start_attempt_id and unresolved.get(('start', row.start_attempt_id)) in (
                'claimed', 'claimed_after_interrupt', 'opened'):
            return 'waiting'
        if row.delivery == 'steering' and row.current_attempt_id and unresolved.get(('steer', row.current_attempt_id)) == 'opened':
            return 'waiting'
    return 'not_certain' if unresolved else None


def _push(row):
    if row.status == 'succeeded' or 'accepted' in (row.delivery, row.start_receipt_outcome, row.current_receipt_outcome):
        return 'delivered'
    if evidence := _attempt_evidence(row):
        return evidence
    if (row.delivery in (None, 'reserved', 'queued', 'pending_steer', 'interrupt_waiting', 'retired')
            and row.start_receipt_outcome in (None, 'not_written') and row.current_receipt_outcome is None):
        if row.status in ('failed', 'canceled'):
            return 'not_delivered'
        if row.status in ('pending', 'queued', 'running', 'processing'):
            return 'waiting'
    return 'not_certain'


def _rows(conn, sid, incoming, where, now, *, number=None, body=False):
    peer, owner = ('sender', 'receiver') if incoming else ('receiver', 'sender')
    # For explicit number sets drive the join by rowid, not the caller's entire history.
    access = 'NOT INDEXED' if where.startswith('m.number') else ''
    sql = f"""
        SELECT m.*, m.{peer}_session_id AS peer, s.status AS peer_status,
            CASE WHEN s.id='ses_main' THEN 'main' WHEN s.id='ses_'||json_extract(g.metadata_json,'$.bot.handle')
              AND json_extract(g.metadata_json,'$.bot.removed_at') IS NULL
              THEN json_extract(g.metadata_json,'$.bot.handle') END AS handle,
            EXISTS(SELECT 1 FROM agent_sessions WHERE id=substr(m.{peer}_session_id,5)) AS shadowed,
            EXISTS(SELECT 1 FROM agent_messages a LEFT JOIN agent_runs ar ON ar.id=a.run_id
              LEFT JOIN message_deliveries ad ON ad.id=ar.delivery_id WHERE a.answers=m.number AND
              (ar.status='succeeded' OR ad.state='accepted' OR ad.current_receipt_outcome='accepted' OR a.held_state='read'
                OR (:incoming AND a.held_state='waiting' AND a.body_until>:now))) AS answered,
            r.status, r.completed_at, d.state AS delivery, d.delivery_history_json, d.current_receipt_outcome,
            t.start_attempt_id, d.current_attempt_id, t.start_receipt_outcome, CASE WHEN m.run_id IS NOT NULL THEN r.prompt
              WHEN m.body_until>:now AND (m.held_state='read' OR :body) THEN b.body END AS content
        FROM agent_messages m {access} LEFT JOIN agent_sessions s ON s.id=m.{peer}_session_id
        LEFT JOIN agents g ON g.id=s.agent_id
        LEFT JOIN agent_runs r ON r.id=m.run_id LEFT JOIN message_deliveries d ON d.id=r.delivery_id
        LEFT JOIN session_turns t ON t.id=d.turn_id LEFT JOIN agent_message_bodies b ON b.number=m.number
        WHERE m.{owner}_session_id=:sid AND {where}
    """
    params = dict(sid=sid, incoming=incoming, body=body, now=now.isoformat(), number=number,
                  month=(now-_MONTH).isoformat(), week=(now-_WEEK).isoformat(), earliest=(now-_MONTH-_WEEK).isoformat())
    for row in conn.exec_driver_sql(sql, params):
        yield row, row.peer if row.shadowed or row.handle == 'read' else row.handle or row.peer


def _state(row, now, *, incoming):
    if row.held_state == 'waiting' and (row.body_until <= now.isoformat() or not incoming and row.peer_status != 'active'):
        return 'not_delivered'
    state = row.held_state or _push(row)
    return 'delivered' if incoming and state == 'not_certain' else state


def _matches(row, name, address):
    return not address or address in (row.peer, name) or ('*' in address and fnmatchcase(name or '', address))


def list_box(conn, sid, *, incoming, address, q, all_rows, now) -> dict:
    words = (q or '').casefold().split()
    search = incoming and bool(words)
    all_rows = all_rows or bool(words)
    summary = incoming and not all_rows
    if incoming:
        where = "m.held_state='waiting'" if summary else _HISTORY
    else:
        where = 'm.created_at>=:month' if all_rows else _OPEN
    groups, items, unsearched = {}, [], 0
    for row, name in _rows(conn, sid, incoming, where, now, body=not incoming):
        if not _matches(row, name, address):
            continue
        state = _state(row, now, incoming=incoming)
        if incoming:
            if state in ('not_delivered', 'withdrawn') or (state == 'waiting' and row.run_id):
                continue
            if search and state == 'waiting':
                unsearched += 1
                continue
            state = 'unread' if state == 'waiting' else 'read'
        elif not all_rows and state != 'waiting':
            end = row.completed_at or row.settled_at or row.body_until or row.created_at
            if state not in ('not_delivered', 'not_certain') or _utc_instant(end) <= now-_WEEK:
                continue
        content = row.content if incoming or row.run_id or row.peer_status == 'active' else None
        if words:
            folded = (content or '').casefold()
            if not any(word in folded for word in words):
                continue
        if summary:
            group = groups.setdefault(name, dict(address=name, count=0, since=row.created_at))
            group['count'] += 1
            group['since'] = min(group['since'], row.created_at)
            continue
        if state in ('read', 'delivered') and row.answered:
            state = 'answered'
        if not incoming and state == 'read':
            state = 'delivered'
        item = dict(number=row.number, address=name, at=row.created_at, state=state)
        if content:
            item['text'] = next((line.strip()[:80] for line in content.splitlines() if line.strip()), '')
        items.append(item)
    if summary:
        return dict(ok=True, unread=sum(g['count'] for g in groups.values()), senders=list(groups.values()))
    items.sort(key=lambda i: (i['at'], i['number']))
    result = dict(ok=True, items=items, remaining=0)
    if search:
        result['unsearched'] = unsearched
    return result


def read_box(conn, sid, *, address, number, now) -> dict:
    """Writer reserved before authorization. Fetch only selected bodies in number order."""
    where = 'm.number=:number' if number else "m.held_state='waiting' ORDER BY m.created_at,m.number"
    items, changed, total, size = [], [], 0, 0
    matches = {}
    for row, name in _rows(conn, sid, True, where, now, number=number):
        if not _matches(row, name, address):
            continue
        state = _state(row, now, incoming=True)
        if state == 'waiting' and not row.run_id:
            total += 1
            if len(matches) < 100:
                matches[row.number] = (name, row.created_at)
        elif state in ('read', 'delivered') and row.content:
            items.append(dict(number=row.number, address=name, at=row.created_at, state='read', text=row.content))
    if matches:
        bodies = conn.exec_driver_sql('SELECT number,body FROM agent_message_bodies WHERE number IN '
                                      '(SELECT value FROM json_each(?)) ORDER BY number', (json.dumps(list(matches)),))
        for key, content in bodies:
            size += len(content.encode())
            if items and size > 16384:
                break
            name, at = matches[key]
            items.append(dict(number=key, address=name, at=at, state='read', text=content))
            changed.append(key)
        bodies.close()
    if number and not items:
        return dict(ok=False, code='not_to_you', number=number)
    if changed:
        count = conn.exec_driver_sql("""
            UPDATE agent_messages SET held_state='read',settled_at=?,body_until=?
            WHERE receiver_session_id=? AND held_state='waiting' AND body_until>?
              AND number IN (SELECT value FROM json_each(?))
        """, (now.isoformat(), (now+_MONTH).isoformat(), sid, now.isoformat(), json.dumps(changed))).rowcount
        if count != len(changed):
            raise RuntimeError('mailbox_changed')
    return dict(ok=True, items=items, remaining=total-len(changed))


def withdraw(conn, sid, *, number, now) -> dict:
    for row, name in _rows(conn, sid, False, 'm.number=:number', now, number=number):
        state = _state(row, now, incoming=False)
        if not row.held_state or state in ('read', 'not_delivered'):
            code = 'not_later' if not row.held_state else 'already_read' if state == 'read' else state
            return dict(ok=False, code=code, number=number, address=name)
        if state == 'waiting':
            if not _erase(conn, "number=? AND sender_session_id=? AND held_state='waiting'", (number, sid), now, 'withdrawn'):
                raise RuntimeError('mailbox_changed')
        return dict(ok=True, number=number, address=name, already=state == 'withdrawn')
    return dict(ok=False, code='not_yours', number=number)
