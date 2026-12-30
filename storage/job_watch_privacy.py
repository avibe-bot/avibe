"""Read a marked command only from its committed call, never a Watch or Run copy."""
import json
import logging

from storage.agent_session_rows import is_bot_session, is_bot_session_id, may_be_bot_session
from storage.background_failure_notices import WATCH_TARGET_METADATA_KEY, watch_job_target


def without_command(metadata):
    target = watch_job_target(metadata)
    if not target or not target.get('speaks_by_send'):
        return metadata
    public = {k: target[k] for k in ('kind', 'job_id', 'speaks_by_send')}
    return {**metadata, WATCH_TARGET_METADATA_KEY: public}


def only_that_it_ended(run_values, watch_id):
    """The chat was a partner when this command began, and whoever reads it now may not read the command. It must still hear the end:
    it waits for it."""
    metadata = json.loads(run_values.get('metadata_json') or '{}')
    metadata.pop('watch_failure_detail', None)
    return {**run_values, 'message': None, 'message_payload_json': None, 'metadata_json': json.dumps(metadata, ensure_ascii=False),
            'prompt': f'A command that you started while you were a Bot has ended. `vibe watch show {watch_id}` says how.'}


def _owner(context):
    from storage.project_access_service import manages
    from vibe.authorization import default_authorization_context
    from vibe.ui_request_context import has_request_context

    if context is None:
        if has_request_context():  # Never substitute local CLI authority for a missing HTTP caller.
            return False
        context = default_authorization_context()
    return manages(context)


def origin_turn_is_partner_private(conn, session_id, target) -> bool:
    """Whether the committed response Turn that spawned ``target`` is marked ``partner_private``."""
    response_id = target.get('response_id') if isinstance(target, dict) else None
    if not session_id or not isinstance(response_id, str) or not response_id:
        return False
    try:
        flag = conn.exec_driver_sql(
            """SELECT json_type(
                   CASE WHEN json_valid(t.terminal_evidence_json) THEN t.terminal_evidence_json END,
                   '$.partner_private'
               )
               FROM messages m
               JOIN session_turns t
                 ON t.id = json_extract(
                        CASE WHEN json_valid(m.metadata_json) THEN m.metadata_json END,
                        '$.turn_id'
                    )
               WHERE m.id = ? AND m.session_id = ? AND t.session_id = ?
               LIMIT 1""",
            (response_id, session_id, session_id),
        ).scalar()
        return flag == 'true'
    except Exception:
        return True


def _watch_is_partner_private(sid, target, *, conn=None) -> bool:
    if conn is not None:
        return is_bot_session(conn, sid) or origin_turn_is_partner_private(conn, sid, target)
    try:
        from config import paths
        from storage.db import get_cached_sqlite_engine

        db_path = paths.get_sqlite_state_path()
        if not db_path.is_file():
            return False
        engine = get_cached_sqlite_engine(db_path, read_only=True)
        has_response = isinstance(target, dict) and isinstance(target.get('response_id'), str) and bool(target.get('response_id'))
        if not may_be_bot_session(engine, sid) and not has_response:
            return False
        with engine.connect() as ro:
            return is_bot_session(ro, sid) or origin_turn_is_partner_private(ro, sid, target)
    except Exception:
        return True


def project(row, context=None, *, conn=None):
    """A partner's command can hold what it says in a room somebody else may not read. An ordinary Session says all of it in its own
    chat, which who sees this row may read. A row that names no Session is a partner's, for all we know;
    a topic runs nothing, and its jobs stand under its partner's id."""
    meta, sid = row.get('metadata'), row.get('session_id')
    target = watch_job_target(meta)
    if (
        target
        and target.get('speaks_by_send')
        and not _owner(context)
        and (
            not sid
            or is_bot_session_id(sid)
            or target.get('partner_private') is True
            or _watch_is_partner_private(sid, target, conn=conn)
        )
    ):
        return {**row, 'shell_command': None, 'metadata': without_command(meta)}
    return row


def owner_command(conn, rows, context):
    """Project only the page being returned. One PK seek per distinct marked response."""
    pending = {}
    for row in rows:
        target = watch_job_target(row.get('metadata'))
        if not target or not target.get('speaks_by_send'):
            continue
        projected = project(row, context, conn=conn)
        if projected is not row:
            row.update(projected)
            continue
        row['shell_command'] = 'command not kept'
        from core.agent_core.tools.jobs import _call_job_id, call_instance

        call = call_instance({**target, 'session_id': row.get('session_id')})
        if call and _call_job_id(call) == target['job_id']:
            pending.setdefault(call.response_id, []).append((call, row))
    if not pending:
        return
    from storage.agent_transcript import RESPONSE_TYPES, _message_entry

    try:
        responses = conn.exec_driver_sql('''SELECT m.id,m.session_id,m.context_seq,m.type,m.content_json,m.created_at
            FROM json_each(?) ids CROSS JOIN messages m ON m.id=ids.value''', (json.dumps(list(pending)),))
        for response in responses.mappings():
            if response['type'] not in RESPONSE_TYPES:
                continue
            for call, row in pending[response['id']]:
                if response['session_id'] != call.session_id or response['context_seq'] != call.response_seq:
                    continue
                message = _message_entry(call.session_id, response).message
                for block in message.tool_calls:
                    if block.id == call.tool_call_id and block.name in ('bash', 'powershell'):
                        command = block.arguments.get('command')
                        if isinstance(command, str) and command:
                            row['shell_command'] = command
                        break
    except Exception:
        # The exception itself can contain the invocation. Do not log it.
        logging.getLogger(__name__).warning('Could not read a job command from its committed call')
