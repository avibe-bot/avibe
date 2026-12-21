"""Read-only Session board. Own words are display data, never instructions."""
from __future__ import annotations

from datetime import datetime, time, timezone
from itertools import chain

from sqlalchemy.engine import Connection

from core.bots import bot_display_name, list_bots_by_recent_use
from core.services import who_digest
from core.services.who import COUNT_WINDOW, Roster, _chunks, _instant, _placeholders
from storage import envelopes
from storage.background import _sqlite_read_snapshot
from vibe.authorization import AuthorizationContext, require_instance_role

LIMIT = 200


def _candidates(roster, midnight):
    # Do not use last_active_at: a Turn begun yesterday may finish today.
    live = roster.conn.exec_driver_sql(
        "SELECT session_id FROM session_turns WHERE state in ('starting', 'active') AND session_id>'' LIMIT ?",
        (COUNT_WINDOW,),
    ).scalars()
    # Walk only today's covering range. DISTINCT remembers at most COUNT_WINDOW
    # keys, so a single busy Session cannot crowd all the others out of the day.
    ended = roster.conn.exec_driver_sql(
        'SELECT DISTINCT session_id FROM session_turns WHERE terminal_at>=? ORDER BY terminal_at DESC LIMIT ?',
        (midnight.strftime('%Y-%m-%dT%H:%M:%S'), COUNT_WINDOW),
    ).scalars()
    windows = [live.all(), ended.all(), *roster.pending_candidate_windows()]
    ids = dict.fromkeys(sid for sid in chain.from_iterable(windows) if sid)
    return list(ids), any(len(window) == COUNT_WINDOW for window in windows)


def _facts(roster, ids):
    # One live-only probe and one latest-Turn seek per Session. A waiting
    # replacement can be newer than the Turn that is still running.
    return roster.query(f"""
        SELECT s.id, s.title, s.agent_backend, coalesce(s.last_active_at,s.created_at) AS activity,
               coalesce(l.started_at,l.created_at) AS running_since, t.terminal_at,
               ((t.terminal_outcome='failed' AND coalesce(t.settled_by,'') NOT IN ('restarted','stopped'))
                OR (t.terminal_outcome='not_written' AND t.terminal_evidence_kind='definitive_prewrite_failure'
                    AND CASE WHEN json_valid(t.terminal_evidence_json) THEN
                        json_type(t.terminal_evidence_json,'$.retire_input')='true' OR
                        json_type(t.terminal_evidence_json,'$.requires_explicit_retry')='true' END)) AS failed
        FROM agent_sessions s
        LEFT JOIN session_turns l ON l.session_id=s.id AND l.state in ('starting', 'active')
        LEFT JOIN session_turns t ON t.id=(SELECT id FROM session_turns WHERE session_id=s.id
                                          AND state='terminal' AND start_attempt_id IS NOT NULL
                                          ORDER BY created_at DESC,id DESC LIMIT 1)
        WHERE s.id IN ({_placeholders(len(ids))}) AND s.status='active'
    """, *ids)


def _state(row, pending, digest, today):
    if row['running_since']:
        return 'go', 'system', False
    if pending.blocked:
        return 'wait', 'system', True
    ended = _instant(row['terminal_at'])
    if not pending.waiting and (not ended or ended.astimezone().date() != today):
        return None
    if row['failed']:
        return 'stuck', 'system', False
    if digest['currency'] == 'fresh' and digest['tags'].get('state') == 'stuck':
        return 'stuck', 'digest', False
    return ('wait' if pending.waiting else 'done'), 'system', False


def _priority(card):
    # A failed idle Session can arrive only in the terminal window. Rank
    # visible cards, never raw seeds, before cutting any column.
    rank = 1 if card['blocked'] else {'stuck': 0, 'go': 2, 'wait': 3, 'done': 4}[card['state']]
    at = _instant(card['state_at'])
    return rank, -at.timestamp() if at else float('inf'), card['session_id']


def _classify(roster, context, today, ids):
    for chunk in _chunks(ids, LIMIT):
        lanes = envelopes.lanes_for_sessions(roster.conn, chunk, context=context)
        if not lanes:
            continue
        rows = {r['id']: r for r in _facts(roster, list(lanes))}
        pending = roster.pending_for_sessions(rows, context=context)
        digests = roster.digest_source.read_many([sid for sid, r in rows.items() if r['agent_backend'] == 'vibey'])
        for sid in chunk:
            if sid not in rows:
                continue
            row, lane, waits = rows[sid], lanes[sid], pending[sid]
            since = row['running_since'] or row['terminal_at'] or row['activity']
            digest = who_digest.view(digests.get(sid), now=roster.now, state_since=since,
                                     session_state='running' if row['running_since'] else 'idle')
            state = _state(row, waits, digest, today)
            if state is None:
                continue
            yield dict(
                session_id=sid, title=row['title'] or sid, lane_bot_handle=lane['lane_bot_handle'],
                dispatched_by_title=lane['dispatched_by_title'], state=state[0], state_source=state[1],
                state_at=since, blocked=state[2], asks_open=waits.asks_open,
                line=digest['tags'].get('doing') or None,
                waits_on=next((ref['text'] for ref in digest['refs']
                               if ref['relation'] in ('waits-on', 'blocked-on') and ref['text']), None),
            )


def _bots(roster, context, language):
    lanes = envelopes.lanes_for_sessions(roster.conn, roster.bots, context=context)
    if not lanes:
        return
    digests = roster.digest_source.read_many(list(lanes))
    facts = {r['id']: r for r in _facts(roster, list(lanes))}
    for bot in list_bots_by_recent_use(roster.conn, visible_only=True):
        sid = bot.session_id
        if sid not in facts or lanes[sid]['bot_handle'] != bot.handle:
            continue
        row = facts[sid]
        state, since = roster.live_state(sid) or ('idle', row['terminal_at'] or row['activity'])
        digest = who_digest.view(digests.get(sid), now=roster.now, session_state=state, state_since=since)
        sentence = digest['tags'].get('doing') if digest['currency'] == 'fresh' else None
        if not sentence:
            own = roster.own(roster.session(sid))
            sentence = own['text'] if own and not own['possibly_stale'] else None
        yield sid, dict(handle=bot.handle, name=bot_display_name(bot.agent, language) or bot.handle, sentence=sentence)


def read_board(conn: Connection, context: AuthorizationContext, language: str, *, now: datetime | None = None) -> dict:
    context = require_instance_role(context, 'member')
    with _sqlite_read_snapshot(conn):
        source = who_digest.StoreDigests(conn)
        counts = dict(stuck=0, go=0, wait=0, done=0)
        if not source.enabled():
            return dict(enabled=False, bots=[], sessions=[], truncated=False, omitted=0, omitted_by_state=counts)
        roster = Roster(conn, None, now or datetime.now(timezone.utc), digests=source)
        today = roster.now.astimezone().date()
        # Resolve local midnight independently of the current DST offset.
        midnight = datetime.combine(today, time.min).astimezone(timezone.utc)
        ids, window_full = _candidates(roster, midnight)
        ranked = sorted(_classify(roster, context, today, ids), key=_priority)
        for card in ranked[LIMIT:]:
            counts[card['state']] += 1
        cards = ranked[:LIMIT]
        omitted = len(ranked) - len(cards)
        bots = dict(_bots(roster, context, language))
        for card in cards:
            # A dispatched Session shares the lane, not the permanent Session's title.
            if bot := bots.get(card['session_id']):
                card['title'] = bot['name']
        return dict(enabled=True, bots=list(bots.values()), sessions=cards,
                    truncated=window_full or omitted > 0, omitted=omitted, omitted_by_state=counts)
