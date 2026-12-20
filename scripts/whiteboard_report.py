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

PROMPT_PATH = Path(__file__).resolve().parents[1] / "core/prompts/message-envelope.md"
ANSWER_LINE = "[Answers: ...]"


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


def blank_part() -> dict[str, Any]:
    return {"count": 0, "estimated_tokens": 0}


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
    sql = 'SELECT session_id, started_at, at, cache_read_tokens FROM cache_requests'
    if 'purpose' in columns(conn, 'cache_requests'):
        sql += " WHERE purpose='conversation'"
    conn.row_factory = sqlite3.Row
    for row in conn.execute(sql):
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


def envelope_rows(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    if not has_table(conn, "session_envelopes"):
        return []
    return rows(conn, "SELECT * FROM session_envelopes ORDER BY created_at, message_id")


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
    if not row["closed_at"]:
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


def envelope_interactions(conn: sqlite3.Connection, targets: set[tuple[str, str]], out: dict[str, Any]) -> None:
    # Only accepted messages carry these links. Refused operations and queued
    # deliveries are not interactions; a tap can carry both links.
    if not targets or not has_table(conn, 'messages'):
        return
    for row in rows(conn, """
        SELECT session_id, metadata_json FROM messages
        WHERE author='user' AND json_valid(metadata_json)
          AND (json_type(metadata_json, '$.quick_reply_for')='text'
               OR json_type(metadata_json, '$.answers_message')='text')
    """):
        metadata = json.loads(row['metadata_json'])
        tap = metadata.get('quick_reply_for')
        target = tap or metadata.get('answers_message')
        if isinstance(target, str) and (row['session_id'], target) in targets:
            out['rows']['tapped' if tap else 'answered'] += 1
            out['input_surface'][_surface(metadata)] += 1


def unmatched_closes(conn: sqlite3.Connection, start: date, end: date) -> dict[str, int]:
    # A closes-only message has no session_envelopes row of its own.
    counts: Counter[str] = Counter()
    if has_table(conn, "messages"):
        for row in rows(conn, """
            SELECT created_at FROM messages
            WHERE author='agent' AND json_valid(content_json)
              AND json_type(content_json, '$.envelope.closes_matched')='false'
        """):
            day = local_day(row["created_at"])
            if day is not None and start <= day <= end:
                counts[day.isoformat()] += 1
        for row in rows(conn, """
            SELECT metadata_json FROM messages WHERE author='agent' AND instr(metadata_json, 'silent_envelope') > 0
        """):
            for observation in _silent_closes(row['metadata_json']):
                day = local_day(observation.get('created_at'))
                if observation.get('closes_matched') is False and day is not None and start <= day <= end:
                    counts[day.isoformat()] += 1
    return dict(counts)


def envelope_part(conn: sqlite3.Connection, start: date, end: date) -> dict[str, Any]:
    unmatched = unmatched_closes(conn, start, end)
    out: dict[str, Any] = {
        "count": 0, "subject_characters": 0, "closes_characters": 0, "estimated_tokens": 0,
        "closes_matched_false": sum(unmatched.values()), "closes_matched_false_by_day": unmatched,
        "long_subjects": 0, "by_expects": {}, "by_when": {}, "closed_by": {},
        "by_day": {}, "by_session": {}, "rows": {"opened": 0, "tapped": 0, "answered": 0, "dismissed": 0},
        "input_surface": {"board": 0, "chat": 0, "unknown": 0},
    }
    targets = set()
    after_answer = []
    for row in envelope_rows(conn):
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
        estimated = token_count(subject + closes)
        day = local_day(row["created_at"]).isoformat()
        session = str(row["session_id"] or "unknown")
        for bucket in (out, out["by_day"].setdefault(day, {"count": 0, "estimated_tokens": 0}),
                       out["by_session"].setdefault(session, {"count": 0, "estimated_tokens": 0})):
            bucket["count"] += 1
            bucket["estimated_tokens"] += estimated
        out["subject_characters"] += len(subject)
        out["closes_characters"] += len(closes)
        out["by_expects"][row["expects"]] = out["by_expects"].get(row["expects"], 0) + 1
        out["by_when"][row["when_"]] = out["by_when"].get(row["when_"], 0) + 1
        kind = closure_kind(conn, row, end)
        out["closed_by"][kind] = out["closed_by"].get(kind, 0) + 1
        cjk = sum("\u3400" <= char <= "\u9fff" for char in subject)
        if cjk > 30 or (not cjk and len(subject) > 60):
            out["long_subjects"] += 1
        targets.add((row['session_id'], row['message_id']))
        if row["closed_by"] == "owner":
            out["rows"]["dismissed"] += 1
            if row["expects"] == "read":
                out["rows"]["opened"] += 1
            out["input_surface"]["board"] += 1
    envelope_interactions(conn, targets, out)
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
    for row in rows(conn, "SELECT id, session_id, created_at, metadata_json, content_json FROM messages"):
        if not day_in(row["created_at"], start, end):
            continue
        try:
            metadata = json.loads(row["metadata_json"] or "{}")
        except (TypeError, ValueError):
            metadata = {}
        content = {}
        try:
            content = json.loads(row["content_json"] or "{}")
        except (TypeError, ValueError):
            pass
        has_answer = bool((metadata or {}).get("answers_message")) or bool((content or {}).get("answers_message"))
        if not has_answer:
            continue
        day = local_day(row["created_at"]).isoformat()
        session = str(row["session_id"] or "unknown")
        out["count"] += 1
        out["estimated_tokens"] += token_count(ANSWER_LINE)
        for key, value in ((day, out["by_day"]), (session, out["by_session"])):
            item = value.setdefault(key, {"count": 0, "estimated_tokens": 0})
            item["count"] += 1
            item["estimated_tokens"] += token_count(ANSWER_LINE)
    if has_table(conn, "message_answer_operations"):
        # Refusal receipts have no timestamp. Attribute each operation to its
        # question's local creation day, not a guessed refusal time.
        for row in rows(conn, """
            SELECT o.session_id, m.created_at
            FROM message_answer_operations o
            JOIN messages m ON m.id=o.request_id AND m.session_id=o.session_id
            WHERE o.delivery_id IS NULL
              AND json_valid(o.receipt_json)
              AND json_extract(o.receipt_json, '$.outcome')='stale'
              AND json_extract(o.receipt_json, '$.answer_kind')='text'
        """):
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
    for row in rows(conn, "SELECT * FROM session_digest_runs"):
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
