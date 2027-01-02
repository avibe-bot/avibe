"""Session-owned envelopes. Held text never enters the Run or delivery machinery."""

from collections import namedtuple
from datetime import datetime, timedelta
from fnmatch import fnmatchcase
import json

from sqlalchemy.engine import Connection
from sqlalchemy.exc import SQLAlchemyError

from config.json_time import utc_now
from storage import background_turn_runs as runs, message_deliveries as deliveries
from storage.agent_session_rows import reserve_write_lock
from storage.delivery_states import policy_for
from storage.message_deliveries import _utc_instant

READ_BUDGET = 16 * 1024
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
        if row and row.held_state == 'waiting' and row.body_until and row.body_until > now.isoformat():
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
    from storage.agent_messages import speech_stamp
    speech_stamp(conn, sender, number)
    try:
        conn.exec_driver_sql('INSERT INTO agent_message_bodies(number,body) VALUES (?,?)', (number, body))
    except SQLAlchemyError:
        raise RuntimeError('message_body_write_failed') from None  # never log SQL parameters
    return dict(ok=True, number=number, kept=True)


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
    if not conn.exec_driver_sql('SELECT 1 FROM agent_messages WHERE body_until<=? LIMIT 1', (now.isoformat(),)).first():
        return 0
    return _erase(conn, 'number IN (SELECT number FROM agent_messages WHERE body_until<=? ORDER BY body_until LIMIT 100)',
                  (now.isoformat(),), now)


def archive_mailbox(conn: Connection, sid: str, now: datetime) -> None:
    # An outgoing report belongs to its receiver even if the reporting Session is gone.
    conn.exec_driver_sql('DELETE FROM session_message_when WHERE session_id=?', (sid,))
    _erase(conn, "receiver_session_id=? AND held_state IN ('waiting','read')", (sid,), now)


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


def _push(row, *, incoming):
    if row.status == 'succeeded' or 'accepted' in (row.delivery, row.start_receipt_outcome, row.current_receipt_outcome):
        return 'delivered'
    if evidence := _attempt_evidence(row):
        return evidence
    if (row.delivery in (None, 'reserved', 'queued', 'pending_steer', 'interrupt_waiting', 'retired')
            and row.start_receipt_outcome in (None, 'not_written') and row.current_receipt_outcome is None):
        if (row.status in ('failed', 'canceled') or row.cancel_requested
                or not incoming and row.peer_status != 'active'):
            return 'not_delivered'
        if row.status in ('pending', 'queued', 'running', 'processing'):
            return 'waiting'
    return 'not_certain'


#: Whether an answer (``a``, with its Run ``ar`` and its Delivery ``ad``) has reached whoever asked: not one on its way, nor one that failed.
HAS_COME = """(a.held_state IS NULL AND (ar.status='succeeded' OR ad.state='accepted' OR ad.current_receipt_outcome='accepted') OR a.held_state='read')"""


def _query(sid, incoming, where, now, *, number=None, body=False, target=None, content=True):
    peer, owner = ('sender', 'receiver') if incoming else ('receiver', 'sender')
    # For explicit number sets drive the join by rowid, not the caller's entire history.
    access = 'NOT INDEXED' if where.startswith('m.number') else ''
    sql = f"""
        SELECT m.*, m.{peer}_session_id AS peer, s.status AS peer_status,
            r.delivery_id, r.cancel_requested, r.session_id AS target, r.source_actor, r.source_kind, r.run_type,
            d.session_id AS session_id, d.dedupe_key, d.message_id,
            CASE WHEN s.id='ses_main' THEN 'main'
              WHEN s.id=coalesce(nullif(json_extract(g.metadata_json,'$.bot.session_id'),''),
                'ses_'||json_extract(g.metadata_json,'$.bot.handle'))
              AND json_extract(g.metadata_json,'$.bot.removed_at') IS NULL
              THEN json_extract(g.metadata_json,'$.bot.handle') END AS handle,
            EXISTS(SELECT 1 FROM agent_sessions WHERE id=coalesce(
              CASE WHEN s.id=coalesce(nullif(json_extract(g.metadata_json,'$.bot.session_id'),''),
                'ses_'||json_extract(g.metadata_json,'$.bot.handle'))
              THEN json_extract(g.metadata_json,'$.bot.handle') END,
              substr(m.{peer}_session_id,5))) AS shadowed,
            EXISTS(SELECT 1 FROM agent_messages a LEFT JOIN agent_runs ar ON ar.id=a.run_id
              LEFT JOIN message_deliveries ad ON ad.id=ar.delivery_id WHERE a.answers=m.number AND
              ({HAS_COME}
                OR (:incoming AND a.held_state='waiting' AND a.body_until>:now))) AS answered,
            r.status, r.completed_at, d.state AS delivery, d.delivery_history_json, d.current_receipt_outcome,
            t.start_attempt_id, d.current_attempt_id, t.start_receipt_outcome,
            CASE WHEN NOT :content THEN NULL WHEN m.run_id IS NOT NULL AND m.held_state IS NULL THEN r.prompt
              WHEN m.body_until>:now AND (m.held_state='read' OR :body) THEN b.body END AS content
        FROM agent_messages m {access} LEFT JOIN agent_sessions s ON s.id=m.{peer}_session_id
        LEFT JOIN agents g ON g.id=s.agent_id
        LEFT JOIN agent_runs r ON r.id=m.run_id LEFT JOIN message_deliveries d ON d.id=r.delivery_id
        LEFT JOIN session_turns t ON t.id=d.turn_id LEFT JOIN agent_message_bodies b ON b.number=m.number
        WHERE m.{owner}_session_id=:sid AND m.held_state IS NOT 'room' AND {where}
    """
    params = dict(sid=sid, incoming=incoming, body=body, content=content, now=now.isoformat(), number=number, target=target,
                  month=(now-_MONTH).isoformat(), week=(now-_WEEK).isoformat(), earliest=(now-_MONTH-_WEEK).isoformat())
    return sql, params


def _name(row):
    return row.peer if row.shadowed or row.handle == 'read' else row.handle or row.peer


def _rows(conn, *args, **kwargs):
    sql, params = _query(*args, **kwargs)
    with conn.exec_driver_sql(sql, params) as rows:
        for row in rows:
            yield row, _name(row)


def unread_senders(engine, sid: str, turn: str, attempt: str) -> tuple[tuple[tuple[str, int], ...], int]:
    """One indexed snapshot. Resolve only the five most recent senders, as in inbox."""
    where = 'm.number IN (SELECT latest FROM counts) ORDER BY m.number DESC LIMIT 5'
    sql, params = _query(sid, True, where, utc_now(), content=False)
    statement = f"""WITH counts AS MATERIALIZED (
        SELECT max(number) AS latest, count(*) AS n FROM agent_messages
        WHERE receiver_session_id=:sid AND held_state='waiting' AND body_until>:now
          AND sender_session_id IS NOT NULL AND EXISTS (
              SELECT 1 FROM session_turns WHERE id=:turn AND session_id=:sid AND start_attempt_id=:attempt)
        GROUP BY sender_session_id
    ) SELECT peer, handle, shadowed, (SELECT n FROM counts WHERE latest=page.number) AS n,
             (SELECT sum(n) FROM counts) AS total FROM ({sql}) AS page"""
    with engine.connect() as conn:
        rows = conn.exec_driver_sql(statement, dict(params, turn=turn, attempt=attempt)).all()
    named = tuple((_name(row), row.n) for row in rows)
    return named, rows[0].total - sum(n for _, n in named) if rows else 0


def _state(row, now, *, incoming):
    if row.held_state == 'waiting' and (row.body_until <= now.isoformat() or not incoming and row.peer_status != 'active'):
        return 'not_delivered'
    state = row.held_state or _push(row, incoming=incoming)
    return 'delivered' if incoming and state == 'not_certain' else state


def _matches(row, name, address):
    return not address or address in (row.peer, name) or ('*' in address and fnmatchcase(name or '', address))


_Candidate = namedtuple('Candidate', '''number run_id sender_session_id held_state settled_at body_until created_at
    peer peer_status delivery_id cancel_requested target source_actor source_kind run_type session_id dedupe_key
    message_id handle shadowed status completed_at delivery delivery_history_json current_receipt_outcome
    start_attempt_id current_attempt_id start_receipt_outcome content''')


def _page(conn, query, match, *, summary=False, limit=50):
    # Filter before LIMIT, including native attempt evidence and Python's Unicode casefold.
    # Materialize only keys; newest = highest admission number, not a client's clock.
    sql, params = query
    fields = ','.join(_Candidate._fields)
    group = ('SELECT max(number) AS number,count(*) AS n,min(created_at) AS since FROM candidates '
             'WHERE hit=1 GROUP BY peer' if summary else
             'SELECT number,1 AS n,created_at AS since FROM candidates WHERE hit=1')
    page = f'''WITH candidates AS MATERIALIZED (
        SELECT number,peer,created_at,box_match({fields}) AS hit FROM ({sql})
    ), hits AS MATERIALIZED ({group}), newest AS (
        SELECT number FROM agent_messages NOT INDEXED WHERE number IN (SELECT number FROM hits)
        ORDER BY number DESC LIMIT :limit
    ) SELECT count(*),coalesce(sum(n),0),
        (SELECT count(*) FROM candidates WHERE hit=2),
        json_group_object(number,json_array(n,since)) FILTER (WHERE number IN (SELECT number FROM newest))
      FROM hits'''
    db = conn.connection.driver_connection
    db.create_function('box_match', len(_Candidate._fields), lambda *args: match(_Candidate(*args)))
    try:
        total, unread, skipped, selected = conn.exec_driver_sql(page, dict(params, limit=limit)).one()
    finally:
        db.create_function('box_match', len(_Candidate._fields), None)
    keys = {int(k): v for k, v in json.loads(selected).items()}
    return keys, total-len(keys), unread, skipped


def _selected(conn, sid, incoming, keys, now):
    if keys:
        yield from _rows(conn, sid, incoming, 'm.number IN (SELECT value FROM json_each(:number))', now,
                         number=json.dumps(list(keys)), body=not incoming)


def list_box(conn, sid, *, incoming, address, q, all_rows, now, budget: int) -> tuple[dict, int]:
    """Lists cost no body bytes; only reading consumes the shared budget."""
    words = (q or '').casefold().split()
    search = incoming and bool(words)
    all_rows = all_rows or bool(words)
    summary = incoming and not all_rows
    if incoming:
        where = "m.held_state='waiting'" if summary else _HISTORY
    else:
        where = 'm.created_at>=:month' if all_rows else _OPEN

    def match(row):
        if not _matches(row, _name(row), address):
            return 0
        state = _state(row, now, incoming=incoming)
        if incoming:
            if state in ('not_delivered', 'withdrawn') or (state == 'waiting' and row.run_id):
                return 0
            if search and state == 'waiting':
                return 2
        elif not all_rows and state != 'waiting':
            end = row.completed_at or row.settled_at or row.body_until or row.created_at
            if state not in ('not_delivered', 'not_certain') or _utc_instant(end) <= now-_WEEK:
                return 0
        if words:
            folded = (content_of(row) or '').casefold()
            return any(word in folded for word in words)
        return 1

    def content_of(row):
        return row.content if incoming or row.run_id or row.peer_status == 'active' else None

    query = _query(sid, incoming, where, now, body=not incoming, content=bool(words))
    keys, remaining, unread, unsearched = _page(conn, query, match, summary=summary)
    items = []
    for row, name in _selected(conn, sid, incoming, keys, now):
        if summary:
            count, since = keys[row.number]
            items.append(dict(address=name, count=count, since=since))
            continue
        content = content_of(row)
        state = _state(row, now, incoming=incoming)
        if incoming:
            state = 'unread' if state == 'waiting' else 'read'
        if state in ('read', 'delivered') and row.answered:
            state = 'answered'
        if not incoming and state == 'read':
            state = 'delivered'
        item = dict(number=row.number, address=name, at=row.created_at, state=state)
        if content:
            item['text'] = next((line.strip()[:80] for line in content.splitlines() if line.strip()), '')
        items.append(item)
    if summary:
        return dict(ok=True, unread=unread, senders=items, remaining=remaining), budget
    items.sort(key=lambda i: (i['at'], i['number']))
    result = dict(ok=True, items=items, remaining=remaining)
    if search:
        result['unsearched'] = unsearched
    return result, budget


def read_box(conn, sid, *, address, number, now, budget: int) -> tuple[dict, int]:
    """Writer reserved before authorization. Only a fresh budget guarantees one oversized body."""
    where = 'm.number=:number' if number else "m.held_state='waiting' ORDER BY m.created_at,m.number"
    items, changed, total = [], [], 0
    matches, senders, erased = {}, {}, False
    for row, name in _rows(conn, sid, True, where, now, number=number):
        if not _matches(row, name, address):
            continue
        state = _state(row, now, incoming=True)
        item = dict(number=row.number, address=name, at=row.created_at, state='read',
                    answers=row.answers, reply_wanted=bool(row.reply_wanted))
        if state == 'waiting' and not row.run_id:
            total += 1
            if len(matches) < 100:
                matches[row.number] = item
                senders[row.number] = row.peer
        elif state == 'read' and not row.content:
            erased = True
        elif state in ('read', 'delivered') and row.content:
            total += 1
            size = len(row.content.encode())
            if size <= budget or budget == READ_BUDGET:
                items.append(dict(item, text=row.content))
                budget = max(0, budget-size)
    if matches and budget:
        sql = 'SELECT number,body FROM json_each(?) JOIN agent_message_bodies ON number=value ORDER BY key'
        with conn.exec_driver_sql(sql, (json.dumps(list(matches)),)) as bodies:
            for key, content in bodies:
                size = len(content.encode())
                if size > budget and budget != READ_BUDGET:
                    break
                budget = max(0, budget-size)
                items.append(dict(matches[key], text=content))
                changed.append(key)
    if number and not total:
        return dict(ok=False, code='text_erased' if erased else 'not_to_you', number=number), budget
    if changed:
        count = conn.exec_driver_sql("""
            UPDATE agent_messages SET held_state='read',settled_at=?,body_until=?
            WHERE receiver_session_id=? AND held_state='waiting' AND body_until>?
              AND number IN (SELECT value FROM json_each(?))
        """, (now.isoformat(), (now+_MONTH).isoformat(), sid, now.isoformat(), json.dumps(changed))).rowcount
        if count != len(changed):
            raise RuntimeError('mailbox_changed')
        from storage import matters

        for item in items:
            if item['number'] in senders:
                with matters.aside(conn, sid):  # The letter is what counts.
                    if notes := matters.read_in_the_inbox(conn, sid, senders[item['number']], item['number'], item['answers']):
                        item['next'] = notes
    return dict(ok=True, items=items, remaining=total-len(items)), budget


def _retractable(row, now):
    if row.peer_status != 'active' or _state(row, now, incoming=False) != 'waiting':
        return False
    if row.held_state == 'waiting':
        return True
    if (row.cancel_requested or row.target != row.peer or row.run_type != 'agent_run'
            or row.source_kind != 'agent' or row.source_actor != row.sender_session_id):
        return False
    binding = {'session_id': row.session_id, 'dedupe_key': row.dedupe_key}
    return row.delivery_id is None or (row.session_id == row.peer and not row.message_id
        and policy_for(row.delivery).run_cancel == 'retire' and not deliveries.is_quota_row(binding))


def older_waiting(conn, sender, receiver, number) -> dict | None:
    """One non-authoritative snapshot after send. Never scan a pair's delivered history."""
    now = utc_now()
    where = """m.number IN (
        SELECT number FROM agent_runs r INDEXED BY ix_who_runs_outgoing
          CROSS JOIN agent_messages a ON a.run_id=r.id
        WHERE r.source_kind='agent' AND r.source_actor=:sid AND r.run_type='agent_run'
          AND r.status IN ('pending','queued','running','processing') AND r.session_id=:target
        UNION ALL SELECT number FROM agent_messages INDEXED BY ix_agent_messages_in
        WHERE receiver_session_id=:target AND held_state='waiting' AND sender_session_id=:sid AND body_until>:now
    ) AND m.number<:number AND m.receiver_session_id=:target"""
    query = _query(sender, False, where, now, number=number, target=receiver, content=False)
    keys, remaining, _, _ = _page(conn, query, lambda row: _retractable(row, now), limit=5)
    if not keys:
        return None
    return dict(waiting=[dict(number=n, at=keys[n][1]) for n in sorted(keys)], waiting_remaining=remaining)


def _withdraw_push(conn, row, now):
    if not runs.cancel_bound_run(conn, row.run_id, row.peer, row.delivery_id, withdraw=True):
        raise RuntimeError('mailbox_changed')
    if row.delivery_id:
        if not deliveries.retire_not_written(conn, row.peer, row.delivery_id, reason='withdrawn', withdrawn=True):
            raise RuntimeError('mailbox_changed')
        runs._defer_queue_updated_from_connection(conn, row.peer)
    if not conn.exec_driver_sql("UPDATE agent_messages SET held_state='withdrawn',settled_at=? "
                                "WHERE number=? AND held_state IS NULL", (now.isoformat(), row.number)).rowcount:
        raise RuntimeError('mailbox_changed')


def withdraw(conn, sid, *, number, now, address=None) -> dict:
    for row, name in list(_rows(conn, sid, False, 'm.number=:number', now, number=number)):
        if not _matches(row, name, address):
            break
        if row.held_state == 'withdrawn':
            return dict(ok=True, number=number, address=name, already=True)
        if not _retractable(row, now):
            state = _state(row, now, incoming=False)
            code = {'waiting': 'handing_over', 'read': 'already_read', 'delivered': 'already_read'}.get(state, state)
            return dict(ok=False, code=code, number=number, address=name)
        if row.run_id:
            _withdraw_push(conn, row, now)
        elif not _erase(conn, "number=? AND sender_session_id=? AND held_state='waiting'", (number, sid), now, 'withdrawn'):
            raise RuntimeError('mailbox_changed')
        return dict(ok=True, number=number, address=name, already=False)
    return dict(ok=False, code='not_yours', number=number)
