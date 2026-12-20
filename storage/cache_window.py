"""Creation-clock cache report SQL. No persisted schema or per-request write cost."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from storage.cache_metrics import CACHE_VIEWS, _FIELDS, _HISTORY, _STARTED, _TOTAL_INPUT

DEFAULT_LOOKBACK_HOURS = 1


def _literal(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _before(column: str, boundary: datetime) -> str:
    """UTC rows have Z or +00:00 and optional fractions; compare without rounding."""
    utc = boundary.astimezone(timezone.utc).replace(tzinfo=None)
    second = _literal(utc.isoformat(timespec="seconds"))
    if not utc.microsecond:
        return f"{column} < {second}"
    # Within this second a whole-second 'Z' sorts *after* fractional times.
    digits = f"substr(replace(rtrim(substr({column}, 21), 'Z'), '+00:00', '') || '000000', 1, 6)"
    return (f"({column} < {second} OR (substr({column}, 1, 19) = {second} AND "
            f"(substr({column}, 20, 1) != '.' OR {digits} < '{utc.microsecond:06}')))")


def _range(column: str, since: datetime, until: datetime) -> str:
    # Keep both raw column bounds visible to the planner even for fractional cutoffs.
    low = since.astimezone(timezone.utc).replace(tzinfo=None)
    high = until.astimezone(timezone.utc).replace(tzinfo=None)
    ceiling = high + (timedelta(seconds=1) if high.microsecond else timedelta())
    parts = [f"{column} >= {_literal(low.isoformat(timespec='seconds'))}",
             f"{column} < {_literal(ceiling.isoformat(timespec='seconds'))}"]
    if low.microsecond:
        parts.append(f"NOT ({_before(column, since)})")
    if high.microsecond:
        parts.append(_before(column, until))
    return " AND ".join(parts)


def _events(since: datetime, until: datetime, session_id: str | None) -> str:
    # There is no all-event created_at index. Drive the compound index from the
    # Session catalog (and its nullable FK bucket), NOT a DISTINCT pass over events.
    keys = "SELECT id FROM agent_sessions UNION ALL SELECT NULL" if session_id is None else f"SELECT {_literal(session_id)} AS id"
    return (f"SELECT e.* FROM ({keys}) AS k CROSS JOIN main.agent_events AS e "
            f"INDEXED BY ix_agent_events_session_type_created_id WHERE e.session_id IS k.id "
            f"AND {_range('e.created_at', since, until)}")


def freshness_sql(since: datetime, until: datetime, session_id: str | None) -> str:
    return (f"SELECT session_id, event_type, created_at, content_json FROM ({_events(since, until, session_id)}) "
            "WHERE event_type = 'prompt.applied'")  # summarize() consumes applied components only


def cache_window_sql(since: datetime, until: datetime, *, lookback_hours: int = DEFAULT_LOOKBACK_HOURS,
                     session_id: str | None = None, model: str | None = None) -> str:
    """Selectable request facts for [since, until); only the bounded candidates feed lag()."""
    if lookback_hours < 0 or until <= since:
        raise ValueError("Expected a nonnegative lookback and an end later than the start")
    lower = since - timedelta(hours=lookback_hours)
    message_session = f" AND session_id = {_literal(session_id)}" if session_id is not None else ""
    message_index = 'ix_messages_author_created' if session_id is None else 'ix_messages_session_created_id'
    model_filter = f" AND model = {_literal(model)}" if model is not None else ""
    # Reuse the three-arm source projection, substituting only its input relations.
    # Keep raw message/event bodies out of the bounded window sort. Normalize once,
    # after applying the output boundary, even if many fact columns are requested.
    fields = []
    for field in _FIELDS:
        expr = f"json_extract(facts, '$.{field}')"
        if field in ('classification', 'expected_read_basis'):
            unknown = 'unknown' if field == 'classification' else 'unknown_baseline'
            expr = f"CASE WHEN missing_baseline THEN '{unknown}' ELSE {expr} END"
        elif field in ('previous_input_tokens', 'missed_prefix_tokens', 'expected_read', 'reusable_tokens'):
            expr = f"CASE WHEN NOT missing_baseline THEN {expr} END"
        fields.append(f"{expr} AS {field}")
    return f"""WITH messages AS NOT MATERIALIZED (
        SELECT * FROM main.messages INDEXED BY {message_index}
        WHERE {_range('created_at', lower, until)}{message_session}
    ), agent_events AS NOT MATERIALIZED ({_events(lower, until, session_id)}),
    raw AS MATERIALIZED ({CACHE_VIEWS['_cache_rows']}), timed AS (
        SELECT *, {_STARTED} AS started_at, {_TOTAL_INPUT} AS total_input
        FROM raw WHERE purpose NOT IN ('bot_handle', 'receipt_only'){model_filter}
    ), compared AS (
        SELECT *, lag(started_at) OVER history AS previous_started,
               lag(total_input) OVER history AS previous_input, lag(turn_id) OVER history AS previous_turn_id
        FROM timed WINDOW history AS ({_HISTORY})
    ), normalized AS MATERIALIZED (
        SELECT request_id, session_id, turn_id, at, started_at, provider, protocol, model, purpose,
               json_extract(cache, '$.source_id') AS source_id, previous_started, previous_turn_id,
               cache_observation(cache, usage, provider, protocol, model, started_at, previous_started, previous_input) AS facts
        FROM compared WHERE NOT ({_before('at', since)})
    ), labeled AS (
        SELECT *, previous_started IS NULL AND json_extract(facts, '$.data_basis') = 'timestamp_inferred' AS missing_baseline
        FROM normalized
    ) SELECT request_id, session_id, turn_id, at, started_at, provider, protocol, model, purpose, source_id,
             previous_started, previous_turn_id, {', '.join(fields)} FROM labeled"""
