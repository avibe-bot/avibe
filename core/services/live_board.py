"""Read-only Session board. Own words are display data, never instructions."""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, time, timezone
from functools import cache
from itertools import chain, islice, repeat

from sqlalchemy.engine import Connection

from core.bots import bot_display_name, bot_handle_for_session_id, list_bots_by_recent_use
from core.services import who_digest
from core.services.who import COUNT_WINDOW, Roster, _chunks, _DetailBatch, _instant, _placeholders
from storage import context_visibility, envelopes, inbox_questions
from storage.background import _sqlite_read_snapshot
from storage.workbench_sessions_service import DELIBERATE_TITLE_SOURCES
from vibe.authorization import AuthorizationContext, require_instance_role

LIMIT = 200
_DEPTH = 8
_DOTS = 60
_FINISHED = 30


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
        SELECT s.id, s.title, s.agent_backend, s.visibility, s.pinned, w.line who_line, w.set_at who_set_at,
               CASE WHEN json_valid(s.metadata_json) THEN json_extract(s.metadata_json,'$.title_source') END title_source,
               coalesce(s.last_active_at,s.created_at) AS activity,
               coalesce(l.started_at,l.created_at) AS running_since, t.terminal_at,
               ((t.terminal_outcome='failed' AND coalesce(t.settled_by,'') NOT IN ('restarted','stopped'))
                OR (t.terminal_outcome='not_written' AND t.terminal_evidence_kind='definitive_prewrite_failure'
                    AND CASE WHEN json_valid(t.terminal_evidence_json) THEN
                        json_type(t.terminal_evidence_json,'$.retire_input')='true' OR
                        json_type(t.terminal_evidence_json,'$.requires_explicit_retry')='true' END)) AS failed
        FROM agent_sessions s
        LEFT JOIN session_who_lines w ON w.session_id=s.id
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


def _line(roster, row, digest, batch=None):
    if digest['currency'] == 'fresh' and digest['tags'].get('doing'):
        return digest['tags']['doing'], digest['finished_at']
    own = roster.own(row, _batch=batch)
    return (own['text'], own['set_at']) if own and not own['possibly_stale'] else (None, None)


def _titles(roster, rows, batch):
    titles = {sid: (row['title'].strip(), 'deliberate') for sid, row in rows.items()
              if row['title_source'] in DELIBERATE_TITLE_SOURCES and (row['title'] or '').strip()}
    missing = [sid for sid in rows if sid not in titles and sid not in roster.bots]
    if missing:
        with context_visibility.scope(roster.conn) as mask:
            for sid, goal in roster.goal_lines(missing, batch, mask=mask).items():
                if goal:
                    titles[sid] = goal, 'goal'
    return titles


def _classify(roster, context, today, ids, *, synthesize=False):
    # The caller has already checked readability for every id.
    for chunk in _chunks(ids, LIMIT):
        rows = {r['id']: r for r in _facts(roster, chunk)}
        batch = _DetailBatch()
        titles = _titles(roster, rows, batch)
        roster._prefetch_own(rows.values(), batch)
        pending = roster.pending_for_sessions(rows, context=context, _batch=batch)
        digests = roster.digest_source.read_many([sid for sid, r in rows.items() if r['agent_backend'] == 'vibey'])
        for sid in chunk:
            if sid not in rows:
                continue
            row, waits = rows[sid], pending[sid]
            since = row['running_since'] or row['terminal_at'] or row['activity']
            digest = who_digest.view(digests.get(sid), now=roster.now, state_since=since,
                                     session_state='running' if row['running_since'] else 'idle')
            state = _state(row, waits, digest, today)
            if state is None and not synthesize:
                continue
            state = state or ('done', 'system', False)
            title, source = titles.get(sid, (None, None))
            line, line_at = _line(roster, row, digest, batch)
            yield dict(
                session_id=sid, title=title, title_source=source,
                surfaced=row['visibility'] == 'foreground' or bool(row['pinned']),
                dispatched_by_session_id=None, dispatched_by_title=None, risen=False, synthesized=synthesize,
                state=state[0], state_source=state[1],
                state_at=since, blocked=state[2], asks_open=waits.asks_open,
                line=line, line_at=line_at,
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
        yield sid, dict(handle=bot.handle, name=bot_display_name(bot.agent, language) or bot.handle,
                        sentence=_line(roster, row, digest)[0])


def _tree(conn, chat, candidates, bots):
    # Use the Session's creation parent, not a later run on a reused Session.
    # Resolve only today's paths. A missing or unreadable chat ends the path.
    paths, children, tops = {}, defaultdict(set), {}
    with context_visibility.scope(conn) as mask:
        edge = inbox_questions.dispatch_edge(conn, mask)
        for sid, card in candidates.items():
            path = [sid]
            gone = False
            while len(path) <= _DEPTH and path[-1] not in bots:
                link = edge(path[-1], None)
                if not link or not (parent := link[0]) or parent in path:
                    break
                if not chat(parent):
                    # Never distinguish an unreadable dispatcher from an absent one.
                    gone = len(path) == 1 and card['state'] == 'stuck'
                    break
                path.append(parent)
            # Keep every readable hop, including quiet bridges and the Bot's
            # direct dispatches. Shared paths must not duplicate panel rows.
            for child, parent in zip(path, path[1:]):
                children[parent].add(child)
            bot = bots.get(path[-1])
            if bot and len(path) > 1:
                path.pop()  # A Bot's own card has no dots and never inherits work.
            paths[sid] = path
            # A path that stops at the depth limit knows less than a shorter
            # path to the same top. Never erase a resolved lane.
            if bot or path[-1] not in tops:
                tops[path[-1]] = bot['handle'] if bot else None
            surfaced = card.pop('surfaced')
            if gone or (len(path) > 1 and (card['asks_open'] or surfaced or
                                           next(inbox_questions._humans(conn, mask, sid), False))):
                card['risen'] = True
                if len(path) > 1:
                    card['dispatched_by_session_id'] = path[1]
    for sid, path in paths.items():
        candidates[sid]['lane_bot_handle'] = tops[path[-1]]
    return paths, children, tops


def _fold(cards, paths):
    # Count each descendant's own state once, before deriving any tree states.
    counts = {sid: dict(s=0, g=0, b=0, w=0, d=0) for sid in cards}
    starts = defaultdict(list)
    for sid, path in paths.items():
        own = cards[sid]
        if own['state'] == 'go':
            for node in path:  # Include the lead's own Turn in "working since".
                starts[node].append(own['state_at'])
        dot = 'b' if own['blocked'] else own['state'][0]
        for ancestor in path[1:]:
            if ancestor in counts:
                counts[ancestor][dot] += 1
    for sid, card in cards.items():
        under = counts[sid]
        dots = chain.from_iterable(repeat(key, n) for key, n in under.items())
        card.update(under_counts=under, under_total=sum(under.values()), under=list(islice(dots, _DOTS)))
        if under['g']:
            since = min(starts[sid], key=lambda stamp: _instant(stamp) or datetime.max.replace(tzinfo=timezone.utc))
            card.update(state='go', state_source='system', blocked=False, state_at=since)


@dataclass
class Snapshot:
    feed: dict
    cards: dict
    children: dict
    window_full: bool


def _dispatch_priority(card):
    return ('stuck', 'go', 'wait', 'done').index(card['state']), *_priority(card)[1:]


def dispatches(conn, context, snapshot: Snapshot, sid: str) -> dict | None:
    context = require_instance_role(context, 'member')
    if not snapshot.feed['enabled']:
        return dict(enabled=False)
    lane = envelopes.lanes_for_sessions(conn, [sid], context=context).get(sid)
    if not lane:
        return None
    names = {bot['handle']: bot['name'] for bot in snapshot.feed['bots']}
    parent = lane['dispatched_by_session_id']
    missing = [key for key in (sid, parent) if key and key not in snapshot.cards]
    extra = {}
    if missing:
        # A readable Session or its dispatcher can be outside today's tree.
        roster = Roster(conn, None, datetime.now(timezone.utc), digests=who_digest.StoreDigests(conn))
        extra = {c['session_id']: c for c in _classify(roster, context, roster.now.astimezone().date(), missing,
                                                        synthesize=True)}
    target = snapshot.cards.get(sid) or extra.get(sid)
    if not target:
        return None
    fields = ('session_id', 'title', 'title_source', 'state', 'state_at', 'blocked', 'line', 'line_at')
    head = {k: target[k] for k in fields}
    if lane['bot_handle'] in names:
        head.update(title=names[lane['bot_handle']], title_source=None)
    head['dispatched_by_session_id'] = parent
    dispatcher = snapshot.cards.get(parent) or extra.get(parent)
    head['dispatched_by_title'] = names.get(bot_handle_for_session_id(parent), dispatcher['title'] if dispatcher else None)
    if head['state'] != 'go' and not conn.exec_driver_sql(
        'SELECT 1 FROM session_turns WHERE session_id=? LIMIT 1', (sid,),
    ).first():
        head['state_at'] = None
    direct = sorted((snapshot.cards[child] for child in snapshot.children.get(sid, ()) if child in snapshot.cards),
                    key=_dispatch_priority)
    more = max(0, sum(c['state'] == 'done' for c in direct) - _FINISHED)
    fields += ('asks_open', 'under', 'under_total', 'under_counts')
    rows = [{k: c[k] for k in fields} for c in direct[:len(direct) - more]]
    return dict(enabled=True, self=head, line=head['line'], rows=rows,
                finished_more=more, truncated=snapshot.window_full)


def read_snapshot(conn: Connection, context: AuthorizationContext, language: str, *, now: datetime | None = None) -> Snapshot:
    context = require_instance_role(context, 'member')
    with _sqlite_read_snapshot(conn):
        source = who_digest.StoreDigests(conn)
        counts = dict(stuck=0, go=0, b=0, wait=0, done=0)
        if not source.enabled():
            off = dict(enabled=False, bots=[], sessions=[], truncated=False, omitted=0, omitted_by_state=counts)
            return Snapshot(off, {}, {}, False)
        roster = Roster(conn, None, now or datetime.now(timezone.utc), digests=source)
        today = roster.now.astimezone().date()
        # Resolve local midnight independently of the current DST offset.
        midnight = datetime.combine(today, time.min).astimezone(timezone.utc)
        ids, window_full = _candidates(roster, midnight)
        bots = dict(_bots(roster, context, language))

        @cache
        def chat(sid):
            return inbox_questions._chat(conn, context, sid)

        readable = [sid for sid in ids if chat(sid)]
        cards = {c['session_id']: c for c in _classify(roster, context, today, readable)}
        total = len(cards)
        paths, children, tops = _tree(conn, chat, cards, bots)
        # Quiet leads and intermediates provide navigation but add no dots
        # or Sessions to the day's count. Only the tops become board cards.
        quiet = set(chain.from_iterable(paths.values())) - cards.keys()
        for card in _classify(roster, context, today, list(quiet), synthesize=True):
            sid = card['session_id']
            card.pop('surfaced')
            card['lane_bot_handle'] = tops.get(sid)
            cards[sid] = card
        _fold(cards, paths)
        for sid, bot in bots.items():
            if sid in cards:
                cards[sid].update(title=bot['name'], title_source=None)
        for card in cards.values():
            if parent := cards.get(card['dispatched_by_session_id']):
                card['dispatched_by_title'] = parent['title']
        ranked = sorted((c for sid, c in cards.items() if (sid in tops or c['risen'])
                         and not (sid in bots and c['state'] == 'done')), key=_priority)
        for card in ranked[LIMIT:]:
            counts['b' if card['blocked'] else card['state']] += 1
        omitted = max(0, len(ranked) - LIMIT)
        feed = dict(enabled=True, bots=list(bots.values()), sessions=ranked[:LIMIT], total=total,
                    truncated=window_full or omitted > 0, omitted=omitted, omitted_by_state=counts)
        return Snapshot(feed, cards, children, window_full)


def read_board(conn: Connection, context: AuthorizationContext, language: str, *, now: datetime | None = None) -> dict:
    return read_snapshot(conn, context, language, now=now).feed
