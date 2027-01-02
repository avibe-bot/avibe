"""Connection-local SQL diagnostics for canonical calls and physical legacy traces.

The SQL supplies canonical facts to the same pure projection as Activity. It does
not create persisted objects, register media, or bypass the query authorizer:
reading this view still reads ``agent_events`` and requires its existing access.
"""
from __future__ import annotations

import json

from core.tool_activity import (
    apply_open_call_start_fallback,
    capability,
    is_open_turn,
    linked_step,
    object_value,
    project_response,
)
from storage.agent_transcript import RESPONSE_TYPES
from storage.models import agent_events
from storage.payload_blobs import hydrate_tool_result_from_blob


# Both bounds seek the session/context-sequence index. A result belongs to the
# response interval, never merely to a provider id reused by a later response.
_RESPONSE_TYPES_SQL = ", ".join(f"'{kind}'" for kind in RESPONSE_TYPES)
_BLOB_JOIN = (
    " LEFT JOIN payload_blobs b ON b.sha256 = "
    "CASE WHEN json_valid(e.content_json) THEN json_extract(e.content_json, '$.content_blob_ref') END"
)


def tool_results_view(*, blobs_available: bool = True) -> str:
    """Keep the event columns, with the original body, for every admitted context result."""
    blob_args = "b.codec, b.raw_bytes, b.data" if blobs_available else "NULL, NULL, NULL"
    columns = ", ".join(
        f"tool_result_payload(e.content_json, {blob_args}) AS content_json"
        if column.name == "content_json" else f"e.{column.name}"
        for column in agent_events.columns
    )
    # Unqualified agent_events binds to the guarded TEMP view after a return.
    return (
        f"SELECT {columns} FROM agent_events e{_BLOB_JOIN if blobs_available else ''} "
        "WHERE e.event_type = 'tool_result' AND e.visibility = 'context'"
    )


def _result_input(*, blobs_available: bool = True) -> str:
    blob_columns = (
        ", b.codec AS blob_codec, b.raw_bytes AS blob_raw_bytes, b.data AS blob_data"
        if blobs_available
        else ", NULL AS blob_codec, NULL AS blob_raw_bytes, NULL AS blob_data"
    )
    blob_join = _BLOB_JOIN if blobs_available else ""
    return f"""
    SELECT json_group_array(json_object(
        'id', r.id, 'context_seq', r.context_seq,
        'content_json', tool_result_payload(r.content_json, r.blob_codec, r.blob_raw_bytes, r.blob_data),
        'metadata_json', r.metadata_json, 'created_at', r.created_at))
    FROM (SELECT e.id, e.context_seq, e.content_json, e.metadata_json, e.created_at{blob_columns}
          FROM agent_events e{blob_join}
          WHERE e.session_id = m.session_id AND e.context_seq > m.context_seq
            AND e.context_seq < coalesce((
                SELECT n.context_seq FROM messages n
                WHERE n.session_id = m.session_id AND n.context_seq > m.context_seq
                  AND n.author = 'agent' AND n.type IN ({_RESPONSE_TYPES_SQL})
                ORDER BY n.context_seq LIMIT 1), 9223372036854775807)
            AND e.event_type = 'tool_result' AND e.visibility = 'context'
          ORDER BY e.context_seq) r
"""


def tool_calls_view(*, blobs_available: bool = True) -> str:
    """Also read an explicitly supplied pre-migration database without modifying it."""
    return f"""
SELECT m.session_id, 'canonical' AS source, m.id AS source_id,
       m.id AS response_id, json_extract(p.value, '$.call_id') AS call_id,
       m.context_seq, json_extract(p.value, '$.id') AS id,
       json_extract(p.value, '$.order_micros') AS order_micros,
       json_extract(p.value, '$.order_index') AS order_index,
       json_extract(p.value, '$.name') AS name,
       json_extract(p.value, '$.arguments') AS arguments_json,
       json_extract(p.value, '$.status') AS status,
       json_extract(p.value, '$.started_at') AS started_at,
       json_extract(p.value, '$.ended_at') AS ended_at,
       json_extract(p.value, '$.duration_ms') AS duration_ms,
       json_extract(p.value, '$.turn_id') AS turn_id,
       json_extract(p.value, '$.text') AS text
FROM messages m
LEFT JOIN session_turns t ON t.id = json_extract(m.metadata_json, '$.turn_id') AND t.session_id = m.session_id,
json_each(tool_response_steps(json_object(
    'id', m.id, 'session_id', m.session_id, 'context_seq', m.context_seq,
    'platform', m.platform, 'created_at', m.created_at,
    'content_json', m.content_json, 'metadata_json', m.metadata_json),
    ({_result_input(blobs_available=blobs_available)}), json_object('state', t.state))) p
WHERE m.context_seq IS NOT NULL AND tool_projection_capable(m.metadata_json)
UNION ALL
SELECT e.session_id, 'trace', e.id, NULL, NULL, NULL, e.id, NULL, NULL,
       json_extract(e.content_json, '$.hosted.tool'), NULL,
       coalesce(json_extract(e.content_json, '$.hosted.status'), 'unknown'),
       NULL, NULL, json_extract(e.content_json, '$.hosted.duration_ms'), e.turn_id,
       coalesce(e.content_text, json_extract(e.content_json, '$.text'))
FROM agent_events e
WHERE e.event_type = 'tool_call' AND e.visibility = 'trace'
  AND NOT EXISTS (
      SELECT 1 FROM messages m
      WHERE m.id = json_extract(e.metadata_json, '$.tool_call_source.response_id')
        AND m.session_id = e.session_id
        AND tool_trace_owned(m.id, m.content_json, m.metadata_json, m.context_seq, e.metadata_json))
"""


TOOL_CALLS_VIEW = tool_calls_view()


def sql_response_steps(row, results, turn):
    turn_obj = object_value(turn)
    open_turn = is_open_turn(turn_obj)
    steps = project_response(object_value(row), json.loads(results or "[]"), turn_obj)
    return json.dumps(
        [apply_open_call_start_fallback(step, open_turn=open_turn) for step in steps],
        ensure_ascii=False,
    )


def sql_trace_owned(response_id, content, metadata, context_seq, trace_metadata):
    linked = linked_step(trace_metadata)
    if linked is None:
        return False
    return any(event["id"] == linked for event in project_response({
        "id": response_id, "content_json": content, "metadata_json": metadata, "context_seq": context_seq,
    }, []))


# Only the private Recall views may hydrate archived tool data. The functions
# are registered on their connection, not exposed as archive query endpoints.
TOOL_CALL_FUNCTIONS = (
    ("tool_projection_capable", 1, lambda value: capability(value) is not None),
    ("tool_response_steps", 3, sql_response_steps),
    ("tool_trace_owned", 5, sql_trace_owned),
    ("tool_result_payload", 4, hydrate_tool_result_from_blob),
)
TOOL_PROJECTION_NAMES = frozenset(name for name, _, _ in TOOL_CALL_FUNCTIONS)
