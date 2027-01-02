"""Prospective Bot reply heads. Mutations run inside the caller's SQLite writer."""
from __future__ import annotations

from contextlib import contextmanager
import json
import logging
from types import SimpleNamespace
from typing import Iterator

from sqlalchemy.engine import Connection

from storage import archive_reads
from storage.archive_writes import rehydrate
from storage.agent_session_rows import is_bot_session, is_partner_topic
from storage.context_boundary import latest

from storage import topic_list_setting, turn_speech


def setting_column():
    """Piggyback the switch on the Web owner's locked Bot Session read."""
    from sqlalchemy import select
    from storage.models import state_meta

    return select(state_meta.c.value_json).where(state_meta.c.key == topic_list_setting.KEY).scalar_subquery().label('_revision_setting')


def web_generation(raw: str | None) -> str | None:
    return _generation(topic_list_setting.decode(raw))


def _generation(data: dict) -> str | None:
    if data.get('enabled') is False:
        return None
    generation = data.get('generation', 'initial')
    return generation if isinstance(generation, str) and generation else 'initial'


def writer_generation(conn: Connection) -> str | None:
    # UI writes the setting, controller records the receipt. Never cache a negative across writers.
    return _generation(topic_list_setting.settings(conn))


def author_session(conn: Connection, sid: str) -> str | None:
    """The Session whose words stand in this chat as its own: they are its to change, whatever Agent it had when it said
    them (Product, 2026-12-27). None where nothing may be changed."""
    from storage.rooms import person_of

    topic = is_partner_topic(sid)
    if (not topic and (turn_speech.held_back(conn, sid) or not turn_speech.in_web_chat(conn, sid))
            or not conn.exec_driver_sql("SELECT 1 FROM agent_sessions WHERE id=? AND status='active'", (sid,)).first()):
        return None
    return person_of(conn, sid) if topic else sid


def rollback_guard(conn: Connection):
    # SQLite can lose the outer write while SQLAlchemy still reports it
    # active. Check the same driver before another statement can start one.
    driver = conn.connection.driver_connection
    had_transaction = driver.in_transaction
    return lambda: had_transaction and not driver.in_transaction


@contextmanager
def optional(conn: Connection, *, invalidate: str | None = None):
    """A nonessential index must not undo the authoritative message write."""
    lost_write = rollback_guard(conn)
    effects = {}
    try:
        with conn.begin_nested():
            yield effects
    except Exception as exc:
        effects.clear()  # Never publish a projection from a rolled-back savepoint.
        if lost_write():
            raise
        # SQLite exceptions can contain the message text and model payload.
        log = logging.getLogger(__name__)
        log.warning('Optional revision bookkeeping failed: %s', type(exc).__name__)
        if invalidate:
            try:
                with conn.begin_nested():
                    conn.exec_driver_sql('''UPDATE message_revision_heads SET state='unsupported',
                        revision=NULL, reason=NULL WHERE session_id=?''',
                        (invalidate,))
            except Exception as fault:
                if lost_write():
                    raise
                log.warning('Revision invalidation failed: %s', type(fault).__name__)


def guard_replay(conn: Connection, sid: str) -> bool:
    """Optional switch/author lookup never licenses a cross-Session promotion.

    On a lookup fault keep the conservative duplicate check, not edit authority.
    """
    if turn_speech.held_back(conn, sid):
        return False
    with optional(conn):
        return bool(writer_generation(conn) and author_session(conn, sid))
    return True


def clear_head(conn: Connection, sid: str, *, notice: bool = False) -> None:
    """Forget edit authority, not history. Lifecycle cuts survive a disabled switch."""
    with optional(conn, invalidate=sid):
        if not notice or writer_generation(conn):
            conn.exec_driver_sql('DELETE FROM message_revision_heads WHERE session_id=?', (sid,))


def _input_route(facts):
    spec = (facts.get('scheduled_provenance') or {}).get('platform_specific') or {}
    # A merged input may carry im_origin only on a non-leading source, after snapshots are dropped.
    return spec, bool(spec.get('im_origin') or any(
        item.get('im_origin') for item in facts.get('merged_harness_sources') or []))


def _person_row(author, name, metadata):
    from core.show_session_events import SHOW_TRIGGER_KIND

    return author == 'user' or (author == 'harness' and (
        name in SHOW_TRIGGER_KIND.values() or _input_route(json.loads(metadata))[1]))


# A tuple comparison on this expression index can start at the beginning
# of the Session or timestamp. Seek the two disjoint ranges instead. One
# LIMIT covers both, before even the branch and transcript filters.
_LATER = '''SELECT m.type, m.author, m.author_name, m.metadata_json, m.context_seq, e.event_id, m.id
    FROM messages m INDEXED BY ix_messages_session_transcript_id
    LEFT JOIN context_message_epochs e ON e.message_id=m.id
    WHERE m.session_id=? AND coalesce(m.delivered_at,m.created_at)'''
_WALK = f'''SELECT * FROM ({_LATER}=? AND m.id>? ORDER BY m.id)
    UNION ALL SELECT * FROM ({_LATER}>? ORDER BY coalesce(m.delivered_at,m.created_at),m.id)
    LIMIT 501'''


def closed_by(conn: Connection, sid: str, target, cut) -> str | None:
    """A person's word below it, a line that says the partner forgot it, for such words are not its own to change, or more
    rows than are looked at: 500, and row 501 only signals overflow."""
    from storage.message_deliveries import TOPIC_INPUT
    from storage.messages_service import TRANSCRIPT_TYPES, canonical_message_timestamp

    with conn.exec_driver_sql(_WALK, (sid, target.displayed_at, target.id, sid, target.displayed_at)) as rows:
        for n, (kind, author, name, metadata, seq, epoch, mid) in enumerate(rows):
            if n == 500:
                return 'superseded'
            if mid.startswith(TOPIC_INPUT):
                continue
            if cut and (seq or 0) <= cut.seq and epoch != cut.event_id:
                continue
            if author == 'system' and kind == 'notify':  # Once the partner remembers again, the line is of another kind.
                facts = json.loads(metadata or '{}')
                if facts.get('event') == 'conversation_reset' or (
                        facts.get('event') == 'context_returned'
                        and canonical_message_timestamp(facts['point_at']) < target.displayed_at):
                    return 'superseded'
            if kind in TRANSCRIPT_TYPES and _person_row(author, name, metadata):
                return 'frozen'
    return None


def pending_person(conn: Connection, sid: str, topic: str | None, after: str) -> bool:
    """A person's words, or a Show action, can still be waiting for their first transcript row in this room."""
    from sqlalchemy import select
    from storage.delivery_states import DELIVERY_STATE_MATRIX
    from storage.models import message_deliveries as d

    waiting = [state for state, policy in DELIVERY_STATE_MATRIX.items() if policy.ordering != 'terminal']
    query = select(d.c.id, d.c.snapshot_json).where(
        d.c.session_id == sid, d.c.room_id.is_(topic), d.c.state.in_(waiting), d.c.submitted_at >= after).limit(501)
    with conn.execute(query) as rows:
        for n, (_, snapshot) in enumerate(rows):
            if n == 500:
                return True
            row = json.loads(snapshot)
            if json.loads(row['metadata_json'] or '{}').get('reaction') is True:
                continue  # An emoji on a message is not a word below this one.
            if _person_row(row['author'], row.get('author_name'), row['metadata_json']):
                return True
    return False


def web_only(conn: Connection, sid: str, turn: str, *, require_input: bool = False) -> bool:
    """A continuation speaks for its inputs, not for the Harness fact that woke it.

    Follow all cuts (even if multiple waits joined one owner) and the sources
    of Retry and carried work. Bound total work, not just depth. An ordinary
    Turn needs only its existing indexed Delivery read. The legacy mirror can
    have a runtime token rather than a durable Turn; commands never can.
    """
    from storage import message_deliveries as store

    try:
        pending = {turn}
        visited = set()
        while pending:
            current = pending.pop()
            if len(visited) >= 9 or not isinstance(current, str) or not current:
                return False
            visited.add(current)
            inputs = conn.exec_driver_sql('''
                SELECT d.id, d.session_id, m.platform, m.metadata_json, d.snapshot_json, d.delivery_history_json
                FROM message_deliveries d LEFT JOIN messages m ON m.id=d.message_id AND m.session_id=d.session_id
                WHERE d.turn_id=? OR d.current_target_turn_id=?
            ''', (current, current)).all()
            if not inputs and (require_input or current != turn):
                return False
            for did, session, platform, metadata, snapshot, history in inputs:
                if snapshot is not None:
                    candidate = json.loads(snapshot)
                    platform, metadata = candidate['platform'], candidate['metadata_json']
                if session != sid or platform != 'avibe':
                    return False
                facts = json.loads(metadata)
                spec, im = _input_route(facts)
                if im:
                    return False
                # The quota key is cleared on acceptance. Its immutable history
                # outlives both that key and the individual dispatch snapshots.
                parents = _input_parents(did, history, spec, facts)
                # Several cuts may share a predecessor. Every reachable Turn
                # is checked once, regardless of traversal order.
                pending.update(parents - visited)
        return True
    except (AttributeError, KeyError, TypeError, ValueError) as exc:
        logging.getLogger(__name__).warning('Cannot establish revision route: %s', type(exc).__name__)
        return False


def goes_on_from(conn: Connection, turn: str) -> set[str]:
    """The Turns whose work this one carries on: after a wait for the quota, a Retry, or a failure it was told to go on from.
    Not the Turn in which a letter was only left unread, by a Stop for instance: that letter begins work of its own."""
    from storage import message_deliveries as store

    found = set()
    for row in conn.exec_driver_sql('''
            SELECT d.id, d.state, d.turn_id, m.metadata_json, d.snapshot_json, d.delivery_history_json
            FROM message_deliveries d LEFT JOIN messages m ON m.id=d.message_id AND m.session_id=d.session_id
            WHERE d.turn_id=? OR d.current_target_turn_id=?''', (turn, turn)).mappings():
        snapshot = row['snapshot_json']
        facts = json.loads((json.loads(snapshot)['metadata_json'] if snapshot is not None else row['metadata_json']) or '{}')
        found |= _input_parents(row['id'], row['delivery_history_json'], _input_route(facts)[0], facts,
                                carried=store.continues_context(row))
    return found


def work_of(conn: Connection, turn: str) -> Iterator[str]:
    """This Turn and those whose work it carries on, the newest first: where more than one was cut, what he said last counts.
    A record that cannot be read ends the walk: who asks is looking for a room or a question, and has work of its own to do."""
    seen, waiting = [], {turn}
    while waiting and len(seen) < 50:
        turn = conn.exec_driver_sql(
            'SELECT id FROM session_turns WHERE id IN (SELECT value FROM json_each(?)) ORDER BY created_at DESC, id DESC LIMIT 1',
            (json.dumps(sorted(waiting)),)).scalar()
        if turn is None:
            return
        yield turn
        seen.append(turn)
        try:
            waiting = (waiting | goes_on_from(conn, turn)) - set(seen)
        except (AttributeError, KeyError, TypeError, ValueError) as exc:
            logging.getLogger(__name__).warning('Cannot tell what Turn=%s carries on: %s', turn, type(exc).__name__)
            return


def a_person_wrote(conn: Connection, turn: str) -> bool:
    """Whether anybody but an Agent or the Harness wrote in this work: the user, who comments on a page, or whoever writes in a room
    of a chat app, also merged behind another input. Whom an answer is owed is another question (``core.closing_slip``)."""
    return any(_person_row(*row) for each in work_of(conn, turn) for row in conn.exec_driver_sql(
        "SELECT m.author, m.author_name, coalesce(m.metadata_json, '{}') FROM message_deliveries d JOIN messages m ON m.id = d.message_id "
        "WHERE d.turn_id = ? AND +d.state = 'accepted'", (each,)).all())


def _input_parents(did, history, spec, facts, *, carried=True):
    from storage import message_deliveries as store

    quota = 'quota_continuation'
    expected = spec.get('task_trigger_kind') == quota or did.startswith('~quota_')
    parents = set()
    if expected or quota in history or store.FAILURE_RETRY_HISTORY_KIND in history or store.TURN_CARRY_HISTORY_KIND in history:
        events = json.loads(history)['events']
        for event in events:
            kind = event.get('kind')
            if kind == quota:
                parents.add(event['cut_turn_id'])
                expected = False
            elif kind == store.TURN_CARRY_HISTORY_KIND:
                # Parking before the first start has no source. Empty quota
                # group members point to their leader's cut, not a new input.
                if event.get('quota_leader'):
                    parents.add(event['source_turn_id'])
                    expected = False
                elif carried and event.get('source_turn_id'):
                    parents.add(event['source_turn_id'])
            elif kind == store.FAILURE_RETRY_HISTORY_KIND:
                parents.add(event['source_turn_id'])
    if expected:
        raise ValueError('missing quota cut')
    if facts.get(store.VIBEY_RESUME_METADATA_KEY) or facts.get('retry_notice_id'):
        parents.add(facts[store.VIBEY_SOURCE_TURN_METADATA_KEY])
    return parents


def _replace(conn: Connection, sid: str, mid: str, agent: str | None, generation: str, root: str | None,
             state: str, reason: str | None = None) -> None:
    """``agent``: who said it, on record for older versions, which ask for it. A Session can be without one."""
    conn.exec_driver_sql('''
        INSERT INTO message_revision_heads(session_id,message_id,author_agent_id,generation,root_event_id,state,reason,revision)
        VALUES (?,?,?,?,?,?,?,?) ON CONFLICT(session_id) DO UPDATE SET
          message_id=excluded.message_id,author_agent_id=excluded.author_agent_id,generation=excluded.generation,
          root_event_id=excluded.root_event_id,state=excluded.state,reason=excluded.reason,revision=excluded.revision,
          freeze_delivery_id=CASE WHEN message_id=excluded.message_id THEN freeze_delivery_id END
    ''', (sid, mid, agent or sid, generation, root, state, reason, 1 if state == 'live' else None))


def pending(conn: Connection, row: dict) -> None:
    """Vibey can already be read between transcript commit and the display receipt."""
    from storage.room_numbers import of_web_chat

    sid = row['session_id']
    if (not of_web_chat(row) or row['author'] != 'agent' or row['source'] != 'agent' or row['type'] not in ('result', 'error')
            or not is_bot_session(conn, sid)):
        return
    with optional(conn, invalidate=sid):
        generation = writer_generation(conn)
        if generation and author_session(conn, sid):
            cut = latest(conn, [(sid, None)])
            _replace(conn, sid, row['id'], _agent_of(row), generation, cut.event_id if cut else None, 'pending')


def _agent_of(row: dict) -> str | None:
    metadata = row.get('metadata') or json.loads(row.get('metadata_json') or '{}')
    return metadata.get('author_agent_id')


def held_in(text: str) -> set[str]:
    """What a text holds beside words. Those decide who send it and show it, so the syntax as an example is nothing."""
    from core.reply_enhancer import references
    from storage.shown_words import shown_links

    files, secrets = references(text)
    links = shown_links(text)
    return {name for name, there in (
        ('attachment', files),
        ('media', any(picture or address.startswith('/api/media/') for picture, address in links)),
        ('vault_marker', secrets or any(address.startswith('avibe-secret:') for _, address in links)),
    ) if there}


def _unsupported(row: dict, *, files: bool, secrets: bool) -> str | None:
    """Why it cannot be changed. A card or a request for a secret comes first: beside one, a file cannot be taken back either."""
    content, metadata, held = row['content'], row['metadata'], held_in(row['text'])
    if any(key in content or key in metadata for key in ('card', 'cards', 'hosted')):
        return 'card'
    if secrets or metadata.get('vault_request_type') or content.get('secret_requests') or 'vault_marker' in held:
        return 'vault_marker'
    if files or content.get('attachments') or metadata.get('attachments') or 'attachment' in held:
        return 'attachment'
    if content.get('media') or content.get('images') or metadata.get('hosted_media') or 'media' in held:
        return 'media'
    return None


def stays(conn: Connection, sid: str, mid: str, target, cut, reason: str) -> str | None:
    """Why a message that cannot be changed for this reason cannot be taken back either. None: it can.

    A file or a picture alone does not hold it. It never got a version, so what ``_receipt`` would have asked is asked now.
    """
    text, content, metadata = conn.exec_driver_sql(
        'SELECT content_text, content_json, metadata_json FROM messages WHERE id=?', (mid,)).one()
    row = dict(session_id=sid, text=text or '', content=json.loads(content or '{}'), metadata=json.loads(metadata or '{}'))
    if {reason, _unsupported(row, files=False, secrets=False)} - {'attachment', 'media', None}:
        return 'holds_a_card'
    turn = row['metadata'].get('turn_id')
    if visible_revision(target, cut, pending=True) is None or not isinstance(turn, str) or not _was_sent(conn, row):
        return 'superseded'
    return None if is_partner_topic(sid) or web_only(conn, sid, turn, require_input=True) else 'in_chat_app'


def _was_sent(conn: Connection, row: dict) -> bool:
    """A partner may change its final messages too. Any other Session only what it sent: who asked on the command line has
    read its final message already, and an Agent of another backend has no way to change one."""
    sid, turn = row['session_id'], row['metadata'].get('turn_id')
    return is_partner_topic(sid) or is_bot_session(conn, sid) or bool(isinstance(turn, str) and turn_speech.marked(conn, turn))


def receipt(conn: Connection, row: dict, **facts) -> dict | None:
    sid = row['session_id']
    if turn_speech.held_back(conn, sid) or not _was_sent(conn, row):
        return None
    with optional(conn, invalidate=sid):
        return _receipt(conn, row, **facts)


def _receipt(conn: Connection, row: dict, *, final: bool, committed: bool, files: bool, secrets: bool,
            turn_token: str | None = None) -> dict | None:
    """Only a new outward Web receipt, never a retry or a model-only insert."""
    from storage.room_numbers import of_web_chat

    sid, mid = row['session_id'], row['id']
    generation = writer_generation(conn)
    if not generation or not author_session(conn, sid):
        return
    agent = _agent_of(row)
    if (row['author'] != 'agent' or row['source'] != 'agent' or not of_web_chat(row)
            or row['metadata'].get('delivery_suppressed')):
        return
    cut = latest(conn, [(sid, None)])
    root = cut.event_id if cut else None
    if committed:
        # A late receipt must not displace later speech, cross a return, or
        # revive an old result delivered before enablement. Only the suffix
        # belongs to this branch; never load a saved history under the lock.
        pending_row = conn.exec_driver_sql('''
            SELECT m.context_seq FROM message_revision_heads h JOIN messages m ON m.id=h.message_id
            WHERE h.session_id=? AND h.message_id=? AND h.state='pending' AND h.generation=?
              AND h.root_event_id IS ? AND m.session_id=h.session_id
        ''', (sid, mid, generation, root)).first()
        if not pending_row:
            # A silent assistant row has no pending slot. A post-commit
            # failure can promote it to visible speech; it may close an
            # earlier head but cannot grant authority or displace a newer one.
            if (not final or row['type'] != 'result') and conn.exec_driver_sql('''
                SELECT 1 FROM message_revision_heads h JOIN messages old ON old.id=h.message_id
                JOIN messages m ON m.id=? AND m.session_id=h.session_id
                WHERE h.session_id=? AND old.session_id=h.session_id AND h.generation=?
                  AND h.root_event_id IS ? AND m.context_seq>?
                  AND CASE WHEN old.context_seq IS NOT NULL THEN m.context_seq>old.context_seq
                      ELSE (coalesce(m.delivered_at,m.created_at), m.id) >
                           (coalesce(old.delivered_at,old.created_at), old.id) END
            ''', (mid, sid, generation, root, cut.seq if cut else 0)).first():
                _replace(conn, sid, mid, agent, generation, root, 'unsupported')
            return
        if cut and (pending_row[0] or 0) <= cut.seq:
            return
    elif root and not conn.exec_driver_sql(
        'SELECT 1 FROM context_message_epochs WHERE message_id=? AND event_id=?', (mid, root),
    ).first():
        return
    reason = _unsupported(row, files=files, secrets=secrets) if final else None
    turn = row['metadata'].get('turn_id') or turn_token
    if (not final or row['type'] != 'result' or reason
            # A topic stands on the Web alone. A main chat's word can also stand in a chat app.
            or (turn and not is_partner_topic(sid) and (not isinstance(turn, str) or not web_only(conn, sid, turn)))):
        _replace(conn, sid, mid, agent, generation, root, 'unsupported', reason)
        return
    display = _first_version(conn, sid, mid, agent, row['updated_at'], row['content'])
    _replace(conn, sid, mid, agent, generation, root, 'live')
    return display


def _first_version(conn: Connection, sid: str, mid: str, agent: str | None, at: str, content: dict) -> dict:
    display = {**content, 'revision': 1, 'revised_at': None, 'withdrawn': False}
    display.pop('quick_reply_revision', None)  # derived from the labels on each read
    conn.exec_driver_sql('''
        INSERT INTO message_revisions(message_id,revision,author_session_id,author_agent_id,at,display_json)
        VALUES (?,1,?,?,?,?)
    ''', (mid, sid, agent or sid, at, json.dumps(display)))
    # Tag the stored display without serializing a public projection over the model.
    conn.exec_driver_sql('''
        UPDATE messages SET content_json=json_set(content_json,'$.revision',1,'$.revised_at',NULL,'$.withdrawn',json('false'))
        WHERE id=? AND session_id=?
    ''', (mid, sid))
    return display


def begin_versions(conn: Connection, sid: str, mid: str) -> None:
    """A message that ``stays`` let go gets its first version, only to lose it."""
    rehydrate(conn, sid)
    text, content, agent, at = conn.exec_driver_sql('''SELECT content_text, content_json, json_extract(metadata_json,'$.author_agent_id'),
        updated_at FROM messages WHERE id=? AND session_id=?''', (mid, sid)).one()
    _first_version(conn, sid, mid, agent, at, {**json.loads(content or '{}'), 'text': text or ''})
    conn.exec_driver_sql('''UPDATE message_revision_heads SET state='live',reason=NULL,revision=1
        WHERE session_id=? AND message_id=?''', (sid, mid))


@archive_reads.session
def display_target(conn: Connection, sid: str, mid: str):
    """The same author, branch and visible-row facts for admission and commands."""
    return conn.exec_driver_sql('''
        SELECT m.id, coalesce(m.delivered_at,m.created_at) AS displayed_at,
               m.context_seq, e.event_id, json_extract(m.content_json,'$.revision') AS revision, m.type
        FROM messages m LEFT JOIN context_message_epochs e ON e.message_id=m.id
        WHERE m.id=? AND m.session_id=? AND m.author='agent' AND m.source='agent'
          AND m.platform='avibe' AND coalesce(m.scope_id,'avibe::') LIKE 'avibe::%' AND m.type IN ('result','error')
          AND json_extract(m.metadata_json,'$.delivery_suppressed') IS NOT 1
    ''', (mid, sid)).first()


def visible_revision(row, cut, *, pending=False):
    if not row or (cut and (row.context_seq or 0) <= cut.seq and row.event_id != cut.event_id):
        return None
    # A list-visible transcript result does not yet have an outward author stamp.
    if pending:
        return 0
    if row.type == 'result' and type(row.revision) is int:
        return row.revision
    return None


def standing(conn: Connection, sid: str, mid: str, generation: str, root: str | None, number: int | None):
    """What stands in the way of changing this message, as its head would say it. None: nothing gives the right to.

    Every word of the partner's since the person's last one may be changed. The chat keeps a head for the latest of
    them; the others tell the same facts by their own row, under the freeze of that head. One from before topics were
    last turned on has none.
    """
    from storage.messages_service import canonical_message_timestamp

    head = conn.exec_driver_sql('''SELECT message_id, state, revision, freeze_delivery_id, reason FROM message_revision_heads
        WHERE session_id=? AND generation=? AND root_event_id IS ?''',
        (sid, generation, root)).first()
    if not head or head.message_id == mid:
        return head
    row = conn.exec_driver_sql('SELECT content_text, content_json, metadata_json, created_at FROM messages WHERE id=?', (mid,)).one()
    since = topic_list_setting.settings(conn).get('since')
    if since and canonical_message_timestamp(row.created_at) < canonical_message_timestamp(since):
        return None
    content = json.loads(row.content_json or '{}')
    reason = None if number else _unsupported(
        dict(text=row.content_text or '', content=content, metadata=json.loads(row.metadata_json or '{}')), files=False, secrets=False)
    return SimpleNamespace(
        message_id=mid, state='unsupported' if not number else 'withdrawn' if content.get('withdrawn') else 'live',
        revision=number, freeze_delivery_id=head.freeze_delivery_id, reason=reason)


def change_receipt(mid: str, revision: int, withdrawn: bool, unread: bool = False) -> dict:
    return dict(ok=True, changed=True, ref=f'{mid}@{revision}', withdrawn=withdrawn, **({'unread': True} if unread else {}))


def change_display(conn: Connection, sid: str, mid: str, source: dict, *, freeze: str | None = None,
                   base: int | None = None, op_key: str | None = None) -> int | None:
    """One locked display replacement. Only the owning Delivery may restore a frozen row."""
    rehydrate(conn, sid)
    from core import revision_events
    from storage import media_service
    from storage.message_deliveries import turn_now_iso
    from storage.shown_words import shown_files

    def checked(result):
        if result.rowcount != 1:
            raise RuntimeError('Lost display change')

    row = conn.exec_driver_sql('''SELECT content_json,json_extract(metadata_json,'$.author_agent_id'),read_at,content_text
        FROM messages WHERE id=? AND session_id=?''', (mid, sid)).first()
    if not row or not source:
        return None
    previous = json.loads(row[0])
    current = previous['revision']
    if freeze is None and (not op_key or current != base):
        raise ValueError('invalid revision base')
    n, now = current + 1, turn_now_iso()
    withdrawn = bool(source.get('withdrawn'))
    display = {**source, 'revision': n, 'revised_at': now, 'withdrawn': withdrawn}
    for key in ('model', 'seen_revision'):
        display.pop(key, None)
    # New words in place of read ones are unread, as a new message is. ``move_down`` does the rest.
    unread = bool(op_key and not withdrawn and row[2] is not None)
    receipt = change_receipt(mid, n, withdrawn, unread) if op_key else None
    checked(conn.exec_driver_sql('''INSERT INTO message_revisions
        (message_id,revision,author_session_id,author_agent_id,at,display_json,op_key,receipt_json)
        VALUES(?,?,?,?,?,?,?,?)''', (mid, n, sid, row[1] or sid, now, json.dumps(display), op_key,
                                     json.dumps(receipt) if op_key else None)))
    body = {**display, **{key: previous[key] for key in ('model', 'seen_revision') if key in previous}}
    body.pop('frozen_from', None)
    text = body.pop('text', '') or ''
    consumed = withdrawn and row[2] is None
    checked(conn.exec_driver_sql('''UPDATE messages SET content_text=?,content_json=?,updated_at=?,
            read_at=CASE WHEN ? THEN ? WHEN ? THEN NULL ELSE read_at END
        WHERE id=? AND session_id=? AND json_extract(content_json,'$.revision')=?''',
        (text, json.dumps(body), now, consumed, now, unread, mid, sid, current)))
    if freeze is not None or conn.exec_driver_sql(
            'SELECT 1 FROM message_revision_heads WHERE session_id=? AND message_id=?', (sid, mid)).first():
        checked(conn.exec_driver_sql('''UPDATE message_revision_heads SET revision=?,state=?
            WHERE session_id=? AND message_id=? AND freeze_delivery_id IS ? AND revision=?''',
            (n, 'withdrawn' if withdrawn else 'live', sid, mid, freeze, current)))
    if withdrawn:
        conn.exec_driver_sql('DELETE FROM message_keeps WHERE message_id=?', (mid,))
        conn.exec_driver_sql('DELETE FROM message_todos WHERE message_id=?', (mid,))
        media_service.close_links(conn, sid, shown_files(row[3] or ''))
    revision_events.defer(conn, sid, mid, revision=n, consumed_unread=consumed, unread=unread,
                          words=bool(op_key and not withdrawn and row[2] is None))
    return n


def move_down(conn: Connection, sid: str, mid: str) -> bool:
    """A changed message nobody has read again goes to the end, as a new one stands there. Never over a person's word."""
    rehydrate(conn, sid)
    from storage.message_deliveries import turn_now_iso
    from storage.message_reactions import of_a_person

    cut = latest(conn, [(sid, None)])
    target = display_target(conn, sid, mid)
    if (not author_session(conn, sid) or visible_revision(target, cut) is None or of_a_person(conn, mid)
            or pending_person(conn, *_whose(conn, sid), target.displayed_at) or closed_by(conn, sid, target, cut)):
        return False
    now = turn_now_iso()
    return conn.exec_driver_sql('''UPDATE messages SET delivered_at=?, updated_at=? WHERE id=? AND session_id=?
        AND read_at IS NULL AND json_extract(content_json,'$.withdrawn') IS NOT 1''', (now, now, mid, sid)).rowcount == 1


def _whose(conn: Connection, sid: str) -> tuple[str, str | None]:
    """The Session that takes a person's words in this room, and the room where it is not its main chat."""
    from storage.rooms import person_of

    return (person_of(conn, sid) or sid, sid) if is_partner_topic(sid) else (sid, None)
