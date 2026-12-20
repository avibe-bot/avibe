#!/usr/bin/env python3
"""Read-only measurement report for the Session whiteboard experiment."""
from __future__ import annotations

import argparse
from collections import Counter
from datetime import date, datetime, timedelta, timezone
import json
import os
from pathlib import Path
import sqlite3
import sys
from typing import Any

if __name__ == '__main__':
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from core.agent_input import ANSWER_INPUT_LINE  # noqa: E402

PROMPT_PATH = Path(__file__).resolve().parents[1] / "core/prompts/message-envelope.md"
ANSWER_LINE = ANSWER_INPUT_LINE.format(time='MM-DD HH:MM', separator=',', quote='...')


def token_count(text: str) -> int:
    try:
        import tiktoken  # type: ignore
    except Exception:
        return max(0, round(len(text) / 4))
    return len(tiktoken.get_encoding("cl100k_base").encode(text))


def parse_day(value: str) -> date:
    return date.fromisoformat(value)


def local_day(value: str | None) -> date | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone().date()


def parse_instant(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def open_db(home: str | None) -> sqlite3.Connection:
    path = Path(home or os.environ.get("AVIBE_HOME", "~/.avibe")).expanduser()
    if path.is_dir():
        path = path / "state" / "vibe.sqlite"
    path = path.resolve()
    conn = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)
    # These are connection-local diagnostic views, not persistent tables.
    if not has_table(conn, 'cache_requests') and has_table(conn, 'agent_events'):
        from storage.cache_metrics import CACHE_VIEWS, cache_observation

        def valuation(model, usage, writes, basis):
            from core.handlers.cache_metrics import cached_prices, valuation as price
            return json.dumps(price(model, usage, writes, cached_prices(path.parent), basis))

        conn.create_function('cache_observation', 8, cache_observation, deterministic=True)
        conn.create_function('cache_valuation', 4, valuation)
        for name in ('_cache_rows', 'cache_requests'):
            conn.execute(f'CREATE TEMP VIEW {name} AS {CACHE_VIEWS[name]}')
    conn.execute('PRAGMA query_only=ON')
    return conn


def rows(conn: sqlite3.Connection, sql: str, args=()) -> list[sqlite3.Row]:
    conn.row_factory = sqlite3.Row
    try:
        return conn.execute(sql, args).fetchall()
    except sqlite3.Error:
        return []


def has_table(conn: sqlite3.Connection, name: str) -> bool:
    return bool(rows(conn, "SELECT 1 FROM sqlite_master WHERE name=? UNION ALL "
                           "SELECT 1 FROM sqlite_temp_master WHERE name=?", (name, name)))


def columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {row[1] for row in rows(conn, f"PRAGMA table_info({table})")}


def day_in(value: str | None, start: date, end: date) -> bool:
    day = local_day(value)
    return day is not None and start <= day <= end


def _bounds(start: date, end: date) -> tuple[str, str]:
    # Coarse ISO range admits UTC and offset timestamps across local midnight;
    # day_in applies the exact instance-local calendar (including DST).
    lo = date.fromordinal(max(1, start.toordinal() - 1))
    hi = date.fromordinal(min(date.max.toordinal(), end.toordinal() + 2))
    return lo.isoformat(), hi.isoformat() if hi != date.max else '9999-12-32'


def prompt_part(conn: sqlite3.Connection, start: date, end: date, enabled_at: str | None) -> dict[str, Any]:
    prompt_tokens = token_count(PROMPT_PATH.read_text(encoding="utf-8"))
    out: dict[str, Any] = {
        "prompt_tokens": prompt_tokens,
        "requests": 0,
        "cached_tokens": 0,
        "uncached_tokens": 0,
        "estimated_tokens": 0,
        "by_day": {},
        "by_session": {},
    }
    if (not enabled_at and enabled_at != "baseline") or not has_table(conn, "cache_requests"):
        return out
    enabled = datetime.min.replace(tzinfo=timezone.utc) if enabled_at == "baseline" else parse_instant(enabled_at)
    if enabled is None:
        return out
    # The diagnostic view uses Unix seconds. Legacy rows can carry ISO text.
    lo, hi = _bounds(start, end)
    epoch = date(1970, 1, 1).toordinal()
    seconds = (max(1, start.toordinal() - 1) - epoch) * 86400, (end.toordinal() + 2 - epoch) * 86400
    sql = '''SELECT session_id, started_at, at, cache_read_tokens FROM cache_requests
             WHERE CASE WHEN typeof(started_at) IN ('integer','real')
                        THEN started_at >= ? AND started_at < ?
                        ELSE coalesce(nullif(started_at,''), at) >= ? AND coalesce(nullif(started_at,''), at) < ? END'''
    if 'purpose' in columns(conn, 'cache_requests'):
        sql += " AND purpose='conversation'"
    for row in conn.execute(sql, (*seconds, lo, hi)):
        if not row['session_id']:
            continue
        at = row['started_at'] or row['at']
        instant = datetime.fromtimestamp(at, timezone.utc) if isinstance(at, (int, float)) else parse_instant(at)
        if instant is None or instant < enabled or not start <= instant.astimezone().date() <= end:
            continue
        cached = min(prompt_tokens, max(0, int(row["cache_read_tokens"] or 0)))
        uncached = prompt_tokens - cached
        day = instant.astimezone().date().isoformat()
        session = str(row["session_id"])
        out["requests"] += 1
        out["cached_tokens"] += cached
        out["uncached_tokens"] += uncached
        out["estimated_tokens"] += prompt_tokens
        for key, value in ((day, out["by_day"]), (session, out["by_session"])):
            item = value.setdefault(key, {"requests": 0, "cached_tokens": 0, "uncached_tokens": 0, "estimated_tokens": 0})
            item["requests"] += 1
            item["cached_tokens"] += cached
            item["uncached_tokens"] += uncached
            item["estimated_tokens"] += prompt_tokens
    return out


def envelope_rows(conn: sqlite3.Connection, start: date, end: date):
    if not has_table(conn, 'session_envelopes'):
        return ()
    bounds = _bounds(start, end)
    return conn.execute('''SELECT * FROM session_envelopes
                           WHERE (created_at >= ? AND created_at < ?) OR (closed_at >= ? AND closed_at < ?)''',
                        bounds + bounds)


def _silent_closes(metadata_json: str | None):
    # Tool receipts are JSON strings keyed per call on the committed response.
    try:
        metadata = json.loads(metadata_json or '{}')
    except (ValueError, TypeError):
        return
    if not isinstance(metadata, dict):
        return
    for key, saved in metadata.items():
        if not key.startswith('im_send_') or not isinstance(saved, str):
            continue
        try:
            receipt = json.loads(saved)
        except ValueError:
            continue
        if isinstance(receipt, dict) and receipt.get('ok') is True:
            observation = receipt.get('silent_envelope')
            if isinstance(observation, dict):
                yield observation


def message_envelope(conn: sqlite3.Connection, message_id: str | None, *, closed_at: str | None = None) -> dict[str, Any]:
    if not message_id or not has_table(conn, "messages"):
        return {}
    result = rows(conn, "SELECT content_json, metadata_json FROM messages WHERE id=?", (message_id,))
    if not result:
        return {}
    row = result[0]
    if closed_at:
        for observation in _silent_closes(row['metadata_json']):
            if observation.get('created_at') == closed_at and observation.get('closes_matched') is True:
                return observation
    try:
        content = json.loads(row["content_json"] or "{}")
    except (TypeError, ValueError):
        content = {}
    envelope = content.get("envelope") if isinstance(content, dict) else {}
    return envelope if isinstance(envelope, dict) else {}


def closure_kind(conn: sqlite3.Connection, row: sqlite3.Row, end: date) -> str:
    if not row["closed_at"] or (local_day(row['closed_at']) or end) > end:
        created = local_day(row["created_at"])
        return "still_open_after_7_days" if created and end - created >= timedelta(days=7) else "still_open"
    if row["closed_by"] == "owner":
        return "owner"
    if row["closed_by"] != "author":
        return str(row["closed_by"] or "unknown")
    closer = message_envelope(conn, row["closed_by_message_id"], closed_at=row['closed_at'])
    old_key = str(row["subject"] or "").strip().casefold()
    if str(closer.get("closes") or "").strip().casefold() == old_key:
        return "author_via_closes"
    if str(closer.get("subject") or "").strip().casefold() == old_key:
        return "author_same_subject"
    return "author"


def _surface(metadata: Any) -> str:
    terminal = metadata.get('terminal_source')
    value = metadata.get('input_surface') or (terminal.get('surface') if isinstance(terminal, dict) else '')
    value = str(value or '').lower()
    if "board" in value or "inbox" in value:
        return "board"
    if value in {"chat", "im", "room", "composer", "main", "mini", "notification_reply", "ask_vibey"} or "chat" in value:
        return "chat"
    return "unknown"


def envelope_interactions(conn: sqlite3.Connection, start: date, end: date, out: dict[str, Any]) -> None:
    # A tap can carry both links. Attribute it once, on the input day, even if
    # the target was opened before this window.
    if not has_table(conn, 'messages') or not has_table(conn, 'session_envelopes'):
        return
    for row in conn.execute('''
        SELECT m.created_at, m.metadata_json FROM messages m
        WHERE m.author='user' AND m.created_at >= ? AND m.created_at < ? AND json_valid(m.metadata_json)
          AND (json_type(m.metadata_json, '$.quick_reply_for')='text'
               OR json_type(m.metadata_json, '$.answers_message')='text')
          AND EXISTS (SELECT 1 FROM session_envelopes e WHERE e.session_id=m.session_id
                      AND e.message_id=coalesce(nullif(json_extract(m.metadata_json,'$.quick_reply_for'),''),
                                               json_extract(m.metadata_json,'$.answers_message')))
    ''', _bounds(start, end)):
        if day_in(row['created_at'], start, end):
            metadata = json.loads(row['metadata_json'])
            out['rows']['tapped' if metadata.get('quick_reply_for') else 'answered'] += 1
            out['input_surface'][_surface(metadata)] += 1


def _close_observations(conn: sqlite3.Connection, start: date, end: date):
    if not has_table(conn, 'messages'):
        return
    for row in conn.execute('''
        SELECT session_id, created_at, json_extract(content_json,'$.envelope') AS declaration
        FROM messages WHERE author='agent' AND created_at >= ? AND created_at < ?
          AND json_valid(content_json) AND json_type(content_json,'$.envelope.closes')='text'
    ''', _bounds(start, end)):
        if day_in(row['created_at'], start, end):
            yield row['session_id'], row['created_at'], json.loads(row['declaration'])
    for row in conn.execute('''
        SELECT session_id, metadata_json FROM messages WHERE author='agent' AND created_at >= ? AND created_at < ?
          AND instr(metadata_json, 'silent_envelope') > 0
    ''', _bounds(start, end)):
        for observation in _silent_closes(row['metadata_json']):
            if day_in(observation.get('created_at'), start, end):
                yield row['session_id'], observation['created_at'], observation


def envelope_part(conn: sqlite3.Connection, start: date, end: date) -> dict[str, Any]:
    unmatched: Counter[str] = Counter()
    out: dict[str, Any] = {
        "count": 0, "subject_characters": 0, "closes_characters": 0, "estimated_tokens": 0,
        "closes_matched_false": 0, "closes_matched_false_by_day": unmatched,
        "long_subjects": 0, "by_expects": {}, "by_when": {}, "closed_by": {},
        "by_day": {}, "by_session": {}, "rows": {"opened": 0, "tapped": 0, "answered": 0, "dismissed": 0},
        "input_surface": {"board": 0, "chat": 0, "unknown": 0},
    }
    def declaration(session, stamp, subject, closes):
        estimated = token_count(subject + closes)
        day = local_day(stamp).isoformat()
        for bucket in (out, out['by_day'].setdefault(day, {'count': 0, 'estimated_tokens': 0}),
                       out['by_session'].setdefault(session or 'unknown', {'count': 0, 'estimated_tokens': 0})):
            bucket['count'] += 1
            bucket['estimated_tokens'] += estimated
        out['subject_characters'] += len(subject)
        out['closes_characters'] += len(closes)

    for session, stamp, env in _close_observations(conn, start, end):
        if env.get('closes_matched') is False:
            unmatched[local_day(stamp).isoformat()] += 1
        if not env.get('subject'):
            declaration(session, stamp, '', str(env.get('closes') or ''))
    out['closes_matched_false'] = sum(unmatched.values())
    after_answer = []
    for row in envelope_rows(conn, start, end):
        if row['closed_by'] == 'owner' and day_in(row['closed_at'], start, end):
            out['rows']['dismissed'] += 1
            if row['expects'] == 'read':
                out['rows']['opened'] += 1
            out['input_surface']['board'] += 1
        # The close, not the original question or its answer, belongs to this window.
        if row["closed_by"] == "author" and "answered_at" in row.keys() and day_in(row["closed_at"], start, end):
            answered = parse_instant(row["answered_at"])
            closed = parse_instant(row["closed_at"])
            if answered and closed and answered < closed:
                after_answer.append((closed, row))
        if not day_in(row["created_at"], start, end):
            continue
        env = message_envelope(conn, row["message_id"])
        subject = str(row["subject"] or env.get("subject") or "")
        closes = str(env.get("closes") or "")
        declaration(row['session_id'], row['created_at'], subject, closes)
        out["by_expects"][row["expects"]] = out["by_expects"].get(row["expects"], 0) + 1
        out["by_when"][row["when_"]] = out["by_when"].get(row["when_"], 0) + 1
        kind = closure_kind(conn, row, end)
        out["closed_by"][kind] = out["closed_by"].get(kind, 0) + 1
        cjk = sum("\u3400" <= char <= "\u9fff" for char in subject)
        if cjk > 30 or len(subject) + cjk > 60:
            out["long_subjects"] += 1
    envelope_interactions(conn, start, end, out)
    out["author_closes_after_answer"] = len(after_answer)
    after_answer.sort(key=lambda item: item[0], reverse=True)
    out["recent_author_closes_after_answer"] = [
        {key: row[key] for key in ("subject", "answered_at", "closed_at")} for _, row in after_answer[:20]
    ]
    return out


def answer_part(conn: sqlite3.Connection, start: date, end: date) -> dict[str, Any]:
    out = {
        "count": 0, "estimated_tokens": 0, "line": ANSWER_LINE, "by_day": {}, "by_session": {},
        "stale_bound_replies": 0, "stale_by_day": {}, "stale_by_session": {},
        "stale_day_basis": "request_message_created_at",
    }
    if not has_table(conn, "messages"):
        return out
    answer_tokens = token_count(ANSWER_LINE)
    for row in conn.execute('''
        SELECT session_id, created_at FROM messages
        WHERE author='user' AND created_at >= ? AND created_at < ?
          AND json_valid(metadata_json) AND json_type(metadata_json,'$.answers_message')='text'
          AND json_extract(metadata_json,'$.answers_message') != ''
    ''', _bounds(start, end)):
        if not day_in(row['created_at'], start, end):
            continue
        day = local_day(row["created_at"]).isoformat()
        session = str(row["session_id"] or "unknown")
        out["count"] += 1
        out["estimated_tokens"] += answer_tokens
        for key, value in ((day, out["by_day"]), (session, out["by_session"])):
            item = value.setdefault(key, {"count": 0, "estimated_tokens": 0})
            item["count"] += 1
            item["estimated_tokens"] += answer_tokens
    if has_table(conn, "message_answer_operations"):
        # Refusal receipts have no timestamp. Attribute each operation to its
        # question's local creation day, not a guessed refusal time.
        for row in conn.execute("""
            SELECT o.session_id, m.created_at
            FROM message_answer_operations o
            JOIN messages m ON m.id=o.request_id AND m.session_id=o.session_id
            WHERE o.delivery_id IS NULL
              AND json_valid(o.receipt_json)
              AND json_extract(o.receipt_json, '$.outcome')='stale'
              AND json_extract(o.receipt_json, '$.answer_kind')='text'
              AND m.created_at >= ? AND m.created_at < ?
        """, _bounds(start, end)):
            request_day = local_day(row["created_at"])
            if request_day is None or not start <= request_day <= end:
                continue
            day = request_day.isoformat()
            session = str(row["session_id"] or "unknown")
            out["stale_bound_replies"] += 1
            out["stale_by_day"][day] = out["stale_by_day"].get(day, 0) + 1
            out["stale_by_session"][session] = out["stale_by_session"].get(session, 0) + 1
    return out


def digest_part(conn: sqlite3.Connection, start: date, end: date) -> dict[str, Any]:
    keys = ("fresh_tokens", "cache_read_tokens", "cache_write_tokens", "output_tokens", "seconds", "open_rows_handed_in")
    out: dict[str, Any] = {"runs": 0, **{key: 0 for key in keys}, "by_day": {}, "by_session": {}}
    if not has_table(conn, "session_digest_runs"):
        return out
    for row in conn.execute('SELECT * FROM session_digest_runs WHERE started_at >= ? AND started_at < ?',
                            _bounds(start, end)):
        if not day_in(row["started_at"], start, end):
            continue
        day = local_day(row["started_at"]).isoformat()
        session = str(row["session_id"] or "unknown")
        out["runs"] += 1
        for key in keys:
            out[key] += float(row[key] or 0) if key == "seconds" else int(row[key] or 0)
        for key, value in ((day, out["by_day"]), (session, out["by_session"])):
            item = value.setdefault(key, {"runs": 0, **{name: 0 for name in keys}})
            item["runs"] += 1
            for name in keys:
                item[name] += float(row[name] or 0) if name == "seconds" else int(row[name] or 0)
    return out


def report_window(conn: sqlite3.Connection, start: date, end: date, enabled_at: str | None) -> dict[str, Any]:
    prompt = prompt_part(conn, start, end, enabled_at)
    envelopes = envelope_part(conn, start, end)
    answers = answer_part(conn, start, end)
    digest = digest_part(conn, start, end)
    parts = {
        "prompt": prompt["estimated_tokens"],
        "envelopes": envelopes["estimated_tokens"],
        "answers": answers["estimated_tokens"],
        "digest_runs": digest["fresh_tokens"] + digest["cache_read_tokens"] + digest["cache_write_tokens"] + digest["output_tokens"],
        "vibe_who": 0,
    }
    total = sum(parts.values())
    return {
        "prompt": prompt, "envelopes": envelopes, "answers": answers, "digest_runs": digest,
        "vibe_who": {"counted": False, "estimated_tokens": 0},
        "parts": parts,
        "share": {key: (value / total if total else 0.0) for key, value in parts.items()},
        "total_estimated_tokens": total,
    }


def enabled_at(conn: sqlite3.Connection) -> str | None:
    if not has_table(conn, "state_meta"):
        return None
    found = rows(conn, "SELECT value_json FROM state_meta WHERE key='experimental.session-whiteboard'")
    if not found:
        return None
    try:
        value = json.loads(found[0][0] or "{}")
    except (TypeError, ValueError):
        return None
    return value.get("enabled_at") if isinstance(value, dict) else None


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--since", required=True, type=parse_day, help="first instance-local day, inclusive")
    parser.add_argument("--until", required=True, type=parse_day, help="last instance-local day, inclusive")
    parser.add_argument("--home", help="instance home or SQLite state database path")
    args = parser.parse_args()
    if args.until < args.since:
        parser.error("--until must not precede --since")
    with open_db(args.home) as conn:
        switch_on = enabled_at(conn)
        enabled_instant = parse_instant(switch_on)
        baseline = None
        if enabled_instant:
            baseline_end = enabled_instant.astimezone().date() - timedelta(days=1)
            baseline = report_window(conn, baseline_end - timedelta(days=6), baseline_end, "baseline")
        result = {
            "range": {"since": args.since.isoformat(), "until": args.until.isoformat()},
            "enabled_at": switch_on,
            "after": report_window(conn, args.since, args.until, switch_on),
            "baseline_7d_before_enabled_at": baseline,
        }
        print(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
