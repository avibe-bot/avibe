from __future__ import annotations

import difflib
import functools
import json
import math
import re
import sqlite3
import time
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import quote

from config import paths
from storage.cache_metrics import CACHE_VIEWS, cache_observation, upload_receipts
from storage.context_recall import Recall
from storage.importer import ensure_sqlite_state, resolve_primary_platform_from_config
from storage.agent_session_rows import BOT_SESSION_ID_PREFIX, PARTNER_TOPIC_GLOB
from storage.message_search_words import READY_SQL
from storage.models import MESSAGE_TURN_ID_SQL, messages
from storage.rooms import IS_COPY_SQL, MAIN_CHATS_SQL, REMEMBERED_SQL, TOPICS_SQL
from storage.skill_catalogs import SKILL_EVENTS_VIEW, events_view, hydrate_content
from storage.tool_calls_query import TOOL_CALLS_VIEW, TOOL_CALL_FUNCTIONS, tool_calls_view, tool_results_view
from storage import archive_query, session_archive
from storage.query_policy import SCHEMA_PRAGMAS
from storage.pagination import PageRequest, PageResult, page_result_from_limit_plus_one

DEFAULT_QUERY_STEP_LIMIT = 250_000
DEFAULT_QUERY_TIMEOUT_SECONDS = 30.0

# Tables whose rows must never be readable through ``vibe data query``. Vault secret
# ciphertext is encrypted anyway, but there's no reason to expose it (or let backups
# of a query result carry it); names/policy live behind the proper Vaults API/CLI.
# Sibling vault tables (requests/links/grants/audit) stay queryable for inspection.
# Normalized historical ACL evidence is internal to the authorized audit reader.
# Configured assistant commands are settings-only, not Agent-visible query data.
# The retired 0113 table stays private until the next related migration drops it.
# IM bind codes belong to the Owner's access administration, not query results.
# Mail is read through recipient-scoped reads or the owner's explicit log.
# Topics are owner-only, including titles and previews.
# state_meta carries Protected Vault root metadata and daemon binding key material;
# SQLite's authorizer operates per table/column, so closing the table closes all reads.
_DENIED_TABLES = frozenset({"agent_messages", "message_search_words", "message_search_words_state", "agent_message_bodies", "session_message_when", "session_envelopes",
                            # Keep marks private even when a newer binary has created the tables.
                            "message_todos", "message_keeps",
                            "topics", "topic_messages", "mail_letters", "auth_codes", "configured_assistants",
                            "mail_numbers", "mail_names", "mail_friends", "mail_friend_work", "mail_pins", "mail_addresses", "mail_retired_keys", "mail_peer_refs",
                            "mail_outbox", "mail_held", "mail_open_limits", "mail_decisions", "mail_changes", "mail_known", "mail_sending",
                            "message_revision_heads", "message_revisions", "message_revision_splits",
                            "state_meta", "vault_secrets", "vault_auth_factors", "vault_standard_upgrade_staged",
                            "vault_audit_access_snapshots", "remote_account_refs", "remote_device_proofs",
                            "remote_account_revocations", "remote_account_pairings", "device_health_owner_checks",
                            "remote_signout_receipts", "remote_signout_items",
                            "restore_points", "context_versions", "restore_point_budget", "context_roots",
                            "context_message_epochs", "context_display_heads", "session_prompt_overrides",
                            "remote_signout_receipt_roles",
                            "instance_address_clearings", "instance_address_clearing_receipts"})

# Harness concepts whose table name shares nothing a fuzzy match could find.
_CONCEPT_TABLES = {
    "task": "run_definitions",
    "tasks": "run_definitions",
    "scheduled_tasks": "run_definitions",
    "watch": "run_definitions",
    "watches": "run_definitions",
}

_NO_SUCH_TABLE = re.compile(r"no such table: (?:main\.)?(\S+)")
_NO_SUCH_COLUMN = re.compile(r"no such column: (\S+)")
_TABLE_REFERENCE = re.compile(
    r"\b(?:from|join)\s+(?:main\.)?[\"`\[]?(\w+)[\"`\]]?(?:\s+(?:as\s+)?(\w+))?", re.IGNORECASE
)
_SQL_KEYWORDS = frozenset(
    {
        "as", "cross", "except", "full", "group", "having", "inner", "intersect", "join", "left",
        "limit", "natural", "on", "order", "outer", "right", "union", "using", "where", "window",
    }
)
_COLUMNS_HINT = "Read a table's columns with PRAGMA table_info(<table>)."

# Views every query can read, for recalling earlier work. Agents kept guessing these
# names (a ``sessions`` table, a ``role`` column) and missing the shape of the real
# tables: an Agent's reply is a ``result`` row, not ``type='agent'``, and a Turn's
# input lives on ``session_turns``. They are TEMP views of this connection only, so
# they add nothing to the database. Returned conversations shadow physical
# rows through context_recall before any of these views bind their sources.
#
# ``turns`` compares the indexed turn id with ``+t.id``: a TEXT-affinity column on
# the right would apply its affinity to the indexed expression and turn every
# lookup into a scan of ``ix_messages_turn_id``.
#
# ``digests`` says what each Session is about and where it stands, for an Agent to
# recognize a Session before it reads the transcript: a Vibey Session's latest
# checkpoint memory (``session_digests``: its mind, memo, and now, together in
# ``text``), otherwise the Session's first input and latest reply. Every
# lookup is by Session id through an index, so a search over all of them stays a
# pass over one row per Session. Keep the inner SELECT flattenable (no
# ``MATERIALIZED`` CTE, ``OFFSET 0``, or window barrier) so callers' predicates
# such as ``WHERE session_id = ?`` and ``WHERE agent_name = ?`` push down to
# ``agent_sessions`` before touching ``messages``.
_GAP = "char(10) || char(10)"

# Keep a single row when multiple letters became one prompt. The forward
# seek picks the first numbered delivery. The reverse equality lets a
# number predicate start at the ledger PK and seek one visible Message.
# Unary + keeps SQLite from seeking all deliveries of a long Session.
_NUMBER_JOIN = """LEFT JOIN main.agent_messages n ON n.number = CASE WHEN m.type='harness' THEN (
        SELECT a.number FROM message_deliveries d
        CROSS JOIN agent_runs r ON r.delivery_id=d.id
        CROSS JOIN main.agent_messages a ON a.run_id=r.id
        WHERE d.message_id=m.id AND +d.session_id=m.session_id AND a.receiver_session_id=m.session_id
        ORDER BY d.turn_position,a.number LIMIT 1
    ) ELSE (SELECT a.number FROM main.agent_messages a
            WHERE a.room_message_id=m.id AND a.receiver_session_id=m.session_id) END
    AND m.id=coalesce(n.room_message_id, (SELECT d.message_id FROM agent_runs r
        JOIN message_deliveries d ON d.id=r.delivery_id WHERE r.id=n.run_id))"""
_TOPIC_ID = re.compile(r"'(top[a-z0-9]{10})'")
#: ``topic`` compared with something, not only read.
_TOPIC_TESTED = re.compile(
    r"""\btopic["`\]]?\s*(?:[=<>!]|\b(?:is|in|like|glob|not|between|regexp)\b)|=\s*(?:\w+\s*\.\s*)?["`\[]?topic\b""", re.IGNORECASE)
#: The ids written out that a ``session_id`` is compared with, on either side, and whose ``session_id`` it is.
_ASKED_SESSIONS = re.compile(
    r"""(?:\b(\w+)\s*\.\s*)?["`\[]?\bsession_id["`\]]?\s*(?:==?|\bis\b|\bin\b)\s*(\(\s*'[^']*'(?:\s*,\s*'[^']*')*\s*\)|'[^']*')"""
    r"""|('[^']*')\s*==?\s*(?:(\w+)\s*\.\s*)?["`\[]?session_id\b""", re.IGNORECASE)


def _asked_ids(statement: str) -> list[str]:
    """The Sessions and topics ``transcript`` itself is asked for. Other tables have a ``session_id`` too: where no name says
    whose it is, the statement must read nothing else."""
    names = {}
    for table, alias in _TABLE_REFERENCE.findall(statement):
        names[table.lower()] = names[alias.lower() or table.lower()] = table.lower()
    alone = set(names.values()) == {"transcript"}
    return [sid for owner, right, left, other in _ASKED_SESSIONS.findall(statement)
            if (names.get((owner or other).lower()) == "transcript" if owner or other else alone)
            for sid in re.findall(r"'([A-Za-z0-9_-]+)'", right or left)]


def _each_session(step: str) -> str:
    """The Sessions that have a message, out of the index, one step each; ``step`` names it. The first is none, since a
    message can stand in no Session: join with ``IS``."""
    return f"""WITH RECURSIVE {step}(id) AS (
            SELECT NULL UNION ALL SELECT min(session_id) FROM main.messages
            UNION ALL SELECT (SELECT min(session_id) FROM main.messages WHERE session_id > i.id) FROM {step} i WHERE i.id IS NOT NULL
        ) SELECT DISTINCT id FROM {step}"""


def transcript_view(*, numbered: bool = True, returned: bool = False, asked: Iterable[str] = (), by_words: bool = False,
                    by_time: str | None = None) -> str:
    """Everything said, each word once. The one place that knows how a partner's words are kept.

    What is said in a topic stands in the topic; the partner remembers its user's words in a copy of its own. Here all of it is
    the partner's: ``session_id`` is who heard and said it, ``topic`` where, by the address its messages have. The
    copy is left out. A topic ``asked`` for by its own id, as the ``sessions`` view lists it, has its words under that id
    in this statement, unless its partner is asked for as well. They stand there INSTEAD of under the partner's: whatever the
    statement does with that id, it meets each word once. ``returned``: a partner back at a save point forgot what came
    after it, also what its topics still show, by whichever id they are asked for. ``by_words``: read the compact copy of the words first and only then the messages that have them.
    ``by_time``: go from Session to Session, whose index knows the time; its value names that step. The rows are the same; without these two a
    search for a word, or for a time in all Sessions, reads every message.
    """
    turn = MESSAGE_TURN_ID_SQL
    ids = ", ".join(f"'{sid}'" for sid in dict.fromkeys(asked))
    listed = "r.person" if not _TOPIC_ID.search(ids) else (
        f"CAST(CASE WHEN r.topic IN ({ids}) AND r.person NOT IN ({ids}) THEN r.topic ELSE r.person END AS TEXT)")
    remembered = f"FROM messages h WHERE {REMEMBERED_SQL}"
    forgotten = f"""AND (r.topic = r.person OR NOT returned(r.person) OR CASE m.author
            WHEN 'agent' THEN EXISTS (SELECT 1 FROM session_turns t WHERE t.id = {turn})
            WHEN 'system' THEN TRUE ELSE EXISTS (SELECT 1 {remembered}) END)""" if returned else ""

    def words(who, topic, context_seq, source, which):
        # Equal types in every arm, or SQLite reads them one after the other instead of merging them by time. A cast
        # of ``m.session_id`` would cost its index.
        return f"""
            SELECT {who} AS session_id, coalesce(m.delivered_at,m.created_at) AS at,
                   CAST({topic} AS TEXT) AS topic, m.author AS role, m.type AS kind, {"w.text" if by_words else "m.content_text"} AS text,
                   {turn} AS turn_id, m.id AS message_id, {"n.number" if numbered else "CAST(NULL AS INTEGER)"} AS number,
                   CAST({context_seq} AS INTEGER) AS context_seq
            FROM {source} {_NUMBER_JOIN if numbered else ""}
            WHERE m.type != 'topic_removed' AND {"" if by_words else "m.content_text IS NOT NULL AND m.content_text != '' AND "}{which}"""

    # What a partner says with ``vibe send`` is no row of its context. Its place there is the step that said it.
    step = "CASE WHEN m.author = 'agent' THEN n.call_seq END" if numbered else "NULL"
    main_chat = f"(m.session_id IN ({MAIN_CHATS_SQL}))"
    main_handle = (
        "coalesce("
        "(SELECT json_extract(a.metadata_json, '$.bot.handle') "
        "FROM agent_sessions b JOIN agents a ON a.id = b.agent_id "
        "WHERE b.id = m.session_id AND json_valid(a.metadata_json) = 1), "
        f"CASE WHEN m.session_id GLOB '{BOT_SESSION_ID_PREFIX}*' "
        f"THEN substr(m.session_id, {len(BOT_SESSION_ID_PREFIX) + 1}) END)"
    )
    # CROSS JOIN keeps the order: the words, the message that says them, the topic it stands in. What the message says decides.
    said = ("main.message_search_words w CROSS JOIN messages m ON m.id = w.message_id AND m.content_text = w.text"
            if by_words else "messages m")
    in_topic = (f"{said} CROSS JOIN ({TOPICS_SQL}) r ON r.topic = m.session_id" if by_words
                else f"({TOPICS_SQL}) r CROSS JOIN messages m ON m.session_id = r.topic")
    if by_time and not by_words:
        everywhere = f"({_each_session(by_time)}) s CROSS JOIN messages m ON m.session_id IS s.id"
        in_main = f"({MAIN_CHATS_SQL}) r CROSS JOIN messages m ON m.session_id IS r.person"
        main_where = f"NOT {IS_COPY_SQL}"
    else:
        everywhere = in_main = said
        main_where = f"{main_chat} AND NOT {IS_COPY_SQL}"
    return " UNION ALL ".join((
        words("m.session_id", "NULL", "m.context_seq", everywhere,
              f"({main_chat} OR m.session_id GLOB '{PARTNER_TOPIC_GLOB}') IS NOT TRUE"),
        words("m.session_id", main_handle, f"coalesce(m.context_seq, {step})", in_main, main_where),
        words(listed, "r.topic", f"coalesce((SELECT h.context_seq {remembered}), {step})",
              in_topic, f"TRUE {forgotten}"),
    ))


#: ``text`` tested for a word, and an address that finds the rows without one.
_WORD_TESTED = re.compile(r"""\btext["`\]]?\s*(?:not\s+)?(?:like|glob|regexp)\b|\b(?:instr|lower|upper|excerpt)\s*\(\s*(?:\w+\s*\.\s*)?text\b""", re.IGNORECASE)
_ADDRESSED = re.compile(r"""\b(?:session_id|message_id|topic|number|turn_id)["`\]]?\s*(?:==?|\bin\b\s*\()\s*(?:'|\d)""", re.IGNORECASE)


def _looks_for_words(statement: str) -> bool:
    """Whether ``transcript`` is searched by a word alone. A wrong answer costs time, never a row."""
    bare = re.sub(r"'[^']*'", "''", statement)
    return bool(_WORD_TESTED.search(bare)) and not _ADDRESSED.search(bare)


#: ``at`` from a time on, and that time where it is written out.
_SINCE = re.compile(r"""\bat["`\]]?\s*(?:>=?|\bbetween\b)\s*('[^']*'|\S)|('[^']*')\s*<=?\s*(?:\w+\s*\.\s*)?["`\[]?at\b""", re.IGNORECASE)
_ORDERED = re.compile(r"\b(?:order|group)\s+by\b", re.IGNORECASE)


def _says_its_order(bare: str) -> bool:
    """Whether the rows of a statement cannot depend on the order they are read in: its outer part sorts, groups or only
    counts, and no inner part is cut by a limit without an order of its own. In doubt they can."""
    while inner := re.findall(r"\(([^()]*)\)", bare):
        if any(re.search(r"\blimit\b", part, re.IGNORECASE) and not _ORDERED.search(part) for part in inner):
            return False
        bare = re.sub(r"\([^()]*\)", " ", bare)
    return bool(_ORDERED.search(bare) or re.search(r"\bcount\b", bare, re.IGNORECASE) and not re.search(r"\bover\b", bare, re.IGNORECASE))


#: What was said since long ago is much, and reading the whole table in its own order becomes the shorter way. On a
#: database of 21 GB: 28 minutes 1.4 s instead of 82, two weeks 41 s, a month as long as all.
_LONG_AGO = timedelta(days=14)

# With the compact copy available, only a much smaller slice beats scanning the words.
_SHORT_WINDOW = timedelta(days=2)
_FROM_NOW = re.compile(
    r"(?:datetime\s*\(|strftime\s*\(\s*'(?-i:%Y-%m-%d(?:[T ]%H:%M:(?:%S|%f)Z?)?)'\s*,)"
    r"\s*'now'\s*,\s*'-(\d{1,6})\s+(second|minute|hour|day)s?'\s*\)", re.IGNORECASE | re.ASCII)


def _short_time_window(statement: str) -> bool:
    """Break a tie between the two plans. Never assume an unknown expression means 'recent'."""
    # Mask search strings but keep offsets so we can read the bound from the original SQL.
    bare = re.sub(r"'(?:[^']|'')*'", lambda m: "'" + " " * (len(m[0]) - 2) + "'", statement)
    # Only a direct WHERE constraint, not a projection, a branch of an OR or another SELECT.
    if re.search(r"--|/\*|\b(?:or|not|case|join)\b", bare, re.IGNORECASE):
        return False
    if len(re.findall(r"\bselect\b", bare, re.IGNORECASE)) != 1:
        return False
    for match in _SINCE.finditer(bare):
        if not re.search(r'''\b(?:where|and)\b[\s(]*(?:\w+\s*\.\s*)?["`\[]?\Z''', bare[:match.start()], re.IGNORECASE):
            continue
        start, end = match.span(1 if match[1] else 2)
        if relative := _FROM_NOW.match(statement, start):
            count, unit = relative.groups()
            window = timedelta(**{unit.lower() + "s": int(count)})
            end = relative.end()
        else:
            try:
                window = date.today() - date.fromisoformat(statement[start + 1:end - 1][:10])
            except ValueError:
                continue
            end = match.end()  # Includes the column for a reversed comparison.
        # A literal or function followed by arithmetic is not itself the bound.
        if window <= _SHORT_WINDOW and re.match(r"[\s)]*(?:;|\Z|\b(?:and|order|group|limit)\b)", bare[end:], re.IGNORECASE):
            return True
    return False


def _looks_for_a_time(statement: str, since: re.Pattern = _SINCE, addressed: re.Pattern = _ADDRESSED) -> bool:
    """Whether ``transcript`` is asked what was said since some recent time, in all Sessions. A wrong answer costs time, never a row.

    The statement must say its order: without that it had the rows as they were written, and a limit cut them there.
    """
    bare = re.sub(r"'[^']*'", "''", statement)
    if addressed.search(bare) or not _says_its_order(bare):
        return False
    for right, left in since.findall(re.sub(r"'(?!\d{4}-\d\d)[^']*'", "''", statement)):  # Of what is quoted only the times.
        try:
            begin = date.fromisoformat((right or left).strip("'")[:10])
        except ValueError:
            return True  # Reckoned from now, as a rule.
        if begin >= date.today() - _LONG_AGO:
            return True
    return False


#: The same of ``messages`` itself, which many ask out of habit. Its two times each stand in an index behind the Session.
_WRITTEN = r"""(?:coalesce\s*\(\s*(?:\w+\s*\.\s*)?delivered_at\s*,\s*(?:\w+\s*\.\s*)?created_at\s*\)|\bcreated_at\b["`\]]?)"""
_WRITTEN_SINCE = re.compile(rf"""{_WRITTEN}\s*(?:>=?|\bbetween\b)\s*('[^']*'|\S)|('[^']*')\s*<=?\s*(?:\w+\s*\.\s*)?{_WRITTEN}""", re.IGNORECASE)
#: A plain question to that one table: no second source, by a join, a comma or inside.
_ONE_TABLE = re.compile(
    r"""\s*select\b(?:(?!\b(?:from|join)\b).)*\bfrom\s+["`\[]?messages["`\]]?(?:\s+(?:as\s+)?["`\[]?\w+["`\]]?)?\s+where\b(?:(?!\b(?:from|join)\b).)*""",
    re.IGNORECASE | re.DOTALL)
#: What finds its rows by an index of its own.
_HAS_AN_INDEX = re.compile(r"""\b(?:session_id|id|author|scope_id|native_message_id)["`\]]?\s*(?:==?|\bis\b|\bin\b\s*\()""", re.IGNORECASE)
#: What only a table has, however it is quoted.
_OF_A_TABLE = re.compile(r"\b_?(?:rowid|oid)_?\b|\bindexed\b", re.IGNORECASE)
#: One index holds these four. A statement that needs no other column is answered out of it alone, whatever its time is.
_IN_ONE_INDEX = {"author", "type", "created_at", "context_seq"}
_NEEDS_THE_ROW = re.compile(rf"\b(?:{'|'.join(column for column in messages.c.keys() if column not in _IN_ONE_INDEX)})\b|\*", re.IGNORECASE)


def _messages_by_time(statement: str) -> bool:
    """Whether a statement on ``messages`` alone is served better from Session to Session. A wrong answer costs time only."""
    bare = re.sub(r"'[^']*'|\(\s*\*\s*\)", "''", statement)
    return bool(_ONE_TABLE.fullmatch(bare) and _NEEDS_THE_ROW.search(bare) and not _OF_A_TABLE.search(statement)
                and _looks_for_a_time(statement, _WRITTEN_SINCE, _HAS_AN_INDEX))


def _words_are_ready(conn: sqlite3.Connection) -> bool:
    try:
        return conn.execute(READY_SQL).fetchone() is not None
    except sqlite3.DatabaseError:
        return False  # A database from before the copy.


def _where_words_stand(conn: sqlite3.Connection, statement: str) -> tuple[str | None, str | None]:
    """Said beside the rows of a query that looks for a partner's words where only a part of them, or none, can be.

    The second line is for a query without rows: it compared a ``session_id`` with a topic's, and not in a way that
    ``transcript`` answers for certain."""
    tables = {match.group(1).lower() for match in _TABLE_REFERENCE.finditer(statement)}
    if "agent_events" in tables and "tool_result" in statement and "tool_results" not in tables:
        return ("agent_events keeps only a few fields of an older tool result. tool_results has the same columns, and each "
                "result in full."), None
    by_id, asked = set(_TOPIC_ID.findall(statement)), set(_asked_ids(statement))
    # Asked beside its partner, a topic's words come under the partner's id alone. Turns are always the partner's.
    found = "turns" not in tables and by_id & asked and not any(sid.startswith(BOT_SESSION_ID_PREFIX) for sid in asked)
    listed = (tables & {"sessions", "digests"} or by_id) and not found
    by_topic = _TOPIC_TESTED.search(re.sub(r"'[^']*'", "''", statement))
    try:
        if "messages" in tables:
            for person in dict.fromkeys(re.findall(r"'(ses_[A-Za-z0-9_-]+)'", statement)):
                if conn.execute(f"SELECT 1 FROM ({TOPICS_SQL}) WHERE person = ? LIMIT 1", (person,)).fetchone():
                    return (f"messages keeps what {person} says in a topic under the topic's id. "
                            f"transcript(at, topic, role, text) has all of it under session_id = '{person}'."), None
        if (tables & {"transcript", "turns"}
                and conn.execute("SELECT 1 FROM agent_sessions WHERE visibility = 'topic' LIMIT 1").fetchone()):
            line = ("sessions and digests list a topic by its own id. Its words stand in transcript under its partner's "
                    "session_id: join a topic on transcript.topic. Turns are the partner's too.")
            compared = any(_TOPIC_ID.search(right or left) for _, right, left, _ in _ASKED_SESSIONS.findall(statement))
            return line if listed and not by_topic else None, line if compared and not (found and tables == {"transcript"}) else None
    except sqlite3.DatabaseError:
        pass  # Beside the point where the tables of a partner are not there.
    return None, None


# Keep sessions flattenable on the right of a LEFT JOIN. Joining agents in the
# view materializes every Session even for a lookup of a single Turn.
_PARTNER = "json_extract(CASE WHEN json_valid(s.metadata_json) THEN s.metadata_json END, '$.partner_agent_id')"
RECALL_VIEWS = {
    "transcript": transcript_view(),
    "sessions": (
        "SELECT s.id AS session_id, s.title, "
        f"CASE WHEN s.visibility='topic' THEN (SELECT name FROM agents WHERE id={_PARTNER}) "
        "ELSE s.agent_name END AS agent_name, "
        f"CASE WHEN s.visibility='topic' THEN (SELECT backend FROM agents WHERE id={_PARTNER}) "
        "ELSE s.agent_backend END AS backend, s.model, "
        "s.status, s.workdir, s.created_at, s.last_active_at, "
        "(SELECT r.source_actor FROM main.agent_runs r WHERE r.session_id = s.id AND r.source_kind = 'agent' "
        "AND r.session_policy IN ('none', 'create', 'fork') ORDER BY r.created_at, r.id LIMIT 1) "
        "AS parent_session_id "
        "FROM agent_sessions s"
    ),
    "turns": (
        "SELECT t.session_id, t.id AS turn_id, t.started_at, t.terminal_at AS ended_at, "
        "t.terminal_outcome AS outcome, t.dispatch_text AS input, "
        f"(SELECT content_text FROM messages WHERE {MESSAGE_TURN_ID_SQL} = +t.id AND type = 'result' "
        "ORDER BY coalesce(delivered_at, created_at) DESC, id DESC LIMIT 1) AS reply "
        "FROM session_turns t"
    ),
    "digests": (
        "SELECT * FROM (SELECT s.session_id, s.title, s.agent_name, s.last_active_at, s.parent_session_id, "
        "d.updated_at AS digest_at, d.mind, d.memo, d.now, "
        "CASE WHEN d.session_id IS NOT NULL THEN ltrim("
        f"coalesce({_GAP} || d.mind, '') || coalesce({_GAP} || d.memo, '') || coalesce({_GAP} || d.now, ''), "
        "char(10)) ELSE nullif(ltrim("
        f"coalesce({_GAP} || '# First input' || char(10) || (SELECT m.content_text FROM messages m "
        "WHERE m.session_id = s.session_id AND m.type IN ('user', 'harness', 'agent_initiated') "
        "AND m.content_text != '' ORDER BY m.created_at, m.id LIMIT 1), '') "
        f"|| coalesce({_GAP} || '# Latest reply' || char(10) || (SELECT m.content_text FROM messages m "
        "WHERE m.session_id = s.session_id AND m.type = 'result' AND m.content_text != '' "
        "ORDER BY m.created_at DESC, m.id DESC LIMIT 1), ''), "
        "char(10)), '') END AS text, s.backend "
        "FROM sessions s LEFT JOIN session_digests d ON d.session_id = s.session_id) "
        "WHERE text IS NOT NULL"
    ),
}
RECALL_VIEWS.update(CACHE_VIEWS)
RECALL_VIEWS["tool_calls"] = TOOL_CALLS_VIEW
RECALL_VIEWS["tool_results"] = tool_results_view()
RECALL_VIEWS["skill_events"] = SKILL_EVENTS_VIEW

EXCERPT_DEFAULT_WIDTH = 300


def _excerpt(*args: Any) -> str | None:
    """``excerpt(text, term[, width])``: ``width`` characters of ``text`` around its first ``term``.

    Agents bounded long text with ``substr(text, 1, n)``, which keeps the opening
    and, for a third to a half of keyword hits, loses the match itself. Matching is
    case-insensitive like ``LIKE``; text without the term yields its opening.
    """

    if len(args) not in (2, 3):
        raise ValueError("excerpt takes (text, term) or (text, term, width)")
    text, term = args[0], args[1]
    if text is None:
        return None
    text = str(text)
    try:
        width = int(args[2]) if len(args) == 3 else EXCERPT_DEFAULT_WIDTH
    except (TypeError, ValueError) as exc:
        raise ValueError("excerpt width must be a whole number of characters") from exc
    if width < 1:
        raise ValueError("excerpt width must be at least 1")
    if len(text) <= width:
        return text
    match = re.search(re.escape(str(term)), text, re.IGNORECASE) if term not in (None, "") else None
    start = max(0, (match.start() + match.end()) // 2 - width // 2) if match else 0
    end = min(len(text), start + width)
    start = max(0, end - width)
    return ("…" if start else "") + text[start:end] + ("…" if end < len(text) else "")


@functools.lru_cache(maxsize=64)
def _compiled_pattern(pattern: str) -> re.Pattern[str]:
    try:
        return re.compile(pattern)
    except re.error as exc:
        raise ValueError(f"invalid regular expression {pattern!r}: {exc}") from exc


def _regexp(pattern: Any, value: Any) -> int | None:
    """``value REGEXP pattern``, with Python regular expression syntax."""

    if pattern is None or value is None:
        return None
    return 1 if _compiled_pattern(str(pattern)).search(str(value)) else 0


_FUNCTION_HINTS = {
    "excerpt": "Call excerpt(text, 'term') or excerpt(text, 'term', width).",
    "regexp": "REGEXP takes a Python regular expression; add (?i) to ignore case.",
    "skill_catalog_content": "Query skill_events for hydrated Skill observations; a missing or damaged snapshot requires forward repair.",
    "tool_result_payload": "A stored tool result is missing or damaged. Narrow the tool_results query, for example by session_id or id, to read the others.",
    "cache_observation": "The cache diagnostic views own this function; query cache_requests rather than calling it directly.",
    "cache_valuation": "The cache diagnostic views own this function; query cache_requests rather than calling it directly.",
}


class ReadOnlyQueryError(ValueError):
    def __init__(self, message: str, *, code: str = "query_failed", hint: str | None = None):
        super().__init__(message)
        self.code = code
        self.hint = hint


@dataclass(frozen=True)
class QueryResult:
    columns: list[str]
    rows: list[dict[str, Any]]
    pagination: PageResult[dict[str, Any]]
    note: str | None = None


def run_read_only_query(
    sql: str,
    *,
    page_request: PageRequest | None,
    db_path: Path | None = None,
    step_limit: int = DEFAULT_QUERY_STEP_LIMIT,
    timeout_seconds: float | None = DEFAULT_QUERY_TIMEOUT_SECONDS,
    user_context=None,
) -> QueryResult:
    return _query(sql, page_request=page_request, db_path=db_path, step_limit=step_limit,
                  timeout_seconds=timeout_seconds, user_context=user_context, conversation=True)


def _query(sql: str, *, page_request, db_path, user_context, conversation: bool,
           step_limit: int = DEFAULT_QUERY_STEP_LIMIT,
           timeout_seconds: float | None = DEFAULT_QUERY_TIMEOUT_SECONDS) -> QueryResult:
    from storage.resource_access_service import resolve_resource_access_context
    from vibe.authorization import require_instance_role

    if timeout_seconds is not None and (
        isinstance(timeout_seconds, bool)
        or not isinstance(timeout_seconds, (int, float))
        or not math.isfinite(timeout_seconds)
        or timeout_seconds <= 0
    ):
        raise ValueError("timeout_seconds must be a positive finite number or None")

    # Who manages the instance reads what its Owner reads. SQL has no filter for anybody else.
    require_instance_role(resolve_resource_access_context(user_context), "member")
    statement = _validate_single_statement(sql)
    resolved_db_path = db_path or paths.get_sqlite_state_path()
    if db_path is None:
        ensure_sqlite_state(primary_platform=resolve_primary_platform_from_config(paths.get_state_dir()))
    uri = f"file:{quote(str(resolved_db_path), safe='/')}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, cached_statements=0)
    conn.row_factory = sqlite3.Row
    recall = None
    steps = 0
    timed_out = False
    deadline: float | None = None
    denials: list[tuple[int, str | None]] = []
    function_errors: list[tuple[str, str]] = []

    def reporting(name, function):
        # sqlite3 reports any exception from a Python function as "user-defined
        # function raised exception"; keep the real reason for the error.
        def call(*args):
            try:
                return function(*args)
            except Exception as exc:
                function_errors.append((name, str(exc)))
                raise

        return call

    def progress() -> int:
        nonlocal steps, timed_out
        steps += 1
        if deadline is not None and time.monotonic() >= deadline:
            timed_out = True
            return 1
        return 1 if steps > step_limit else 0

    try:
        conn.create_function("skill_catalog_content", 4, reporting("skill_catalog_content", hydrate_content), deterministic=True)
        for name, arity, function in TOOL_CALL_FUNCTIONS:
            conn.create_function(name, arity, reporting(name, function), deterministic=True)
        conn.create_function("excerpt", -1, reporting("excerpt", _excerpt), deterministic=True)
        conn.create_function("regexp", 2, reporting("regexp", _regexp), deterministic=True)
        conn.create_function("cache_observation", 8, reporting("cache_observation", cache_observation), deterministic=True)
        conn.create_function("upload_receipts", 1, reporting("upload_receipts", upload_receipts), deterministic=True)
        price_table = None

        def cache_valuation(model, usage, writes, write_basis):
            nonlocal price_table
            from core.handlers.cache_metrics import cached_prices, valuation

            if price_table is None:
                price_table = cached_prices(resolved_db_path.parent)
            return json.dumps(valuation(model, usage, writes, price_table, str(write_basis or "unknown")), separators=(",", ":"))

        conn.create_function("cache_valuation", 4, reporting("cache_valuation", cache_valuation))
        # TEMP objects live in this connection only, so a read-only database still
        # takes them; they must exist before query_only and the authorizer forbid it.
        # Pin the presence check, membership lookups and results to one WAL snapshot.
        conn.execute('BEGIN')
        cold = archive_query.prepare(conn, statement)
        recall = Recall(conn, conversation=conversation, archive=cold)
        if not cold and recall.mask is None and _messages_by_time(statement):
            conn.execute("CREATE TEMP VIEW messages AS SELECT m.* FROM "
                         f"({_each_session(recall.private('sessions_there_are'))}) s CROSS JOIN main.messages m ON m.session_id IS s.id")
        blobs_available = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'payload_blobs'"
        ).fetchone()
        for name, select in RECALL_VIEWS.items():
            if name == "transcript":
                by_time = not cold and _looks_for_a_time(statement)
                by_words = _looks_for_words(statement) and not (by_time and _short_time_window(statement)) and _words_are_ready(conn)
                select = transcript_view(
                    numbered=bool(conn.execute(
                        "SELECT 1 FROM pragma_table_info('agent_messages') WHERE name='room_message_id'").fetchone()),
                    returned=recall.mask is not None,
                    asked=_asked_ids(statement),
                    by_words=by_words,
                    by_time=recall.private("sessions_there_are") if by_time and not by_words else None,
                )
            elif name == "skill_events" and not conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'skill_catalogs'"
            ).fetchone():
                select = events_view(catalogs_available=False)
            elif not blobs_available and name == "tool_calls":
                select = tool_calls_view(blobs_available=False)
            elif not blobs_available and name == "tool_results":
                select = tool_results_view(blobs_available=False)
            recall.view(name, select)
        note, if_none = _where_words_stand(conn, statement)

        def authorize(action, arg1, arg2, db_name, source):
            if action == sqlite3.SQLITE_READ and recall.lookup(arg1, db_name, source):
                # Only the mask's fixed, bound main-table seeks, never user SQL.
                return sqlite3.SQLITE_OK
            if action == sqlite3.SQLITE_FUNCTION and recall.denies_function(arg2, source):
                verdict = sqlite3.SQLITE_DENY
            elif action == sqlite3.SQLITE_READ and recall.denies(arg1, arg2, db_name, source):
                verdict = sqlite3.SQLITE_DENY
            else:
                verdict = _authorizer(action, arg1, arg2, db_name, source)
            if verdict == sqlite3.SQLITE_DENY:
                denials.append((action, arg1))
            return verdict

        if cold:
            # Prepare without executing. SQLite, rather than a table-name regex,
            # discovers every dependency through views, aliases and subqueries.
            conn.set_authorizer(authorize)
            if not re.match(r'EXPLAIN\b', statement, re.IGNORECASE):
                conn.execute('EXPLAIN ' + statement).close()
            conn.set_authorizer(None)
            cold.populate(returned=recall.mask is not None)
        conn.execute('PRAGMA query_only=ON')
        conn.set_authorizer(authorize)
        deadline = (time.monotonic() + float(timeout_seconds)) if timeout_seconds is not None else None
        conn.set_progress_handler(progress, 1000)
        cursor = conn.execute(statement)
        columns = [item[0] for item in cursor.description or []]
        if page_request is None:
            raw_rows = cursor.fetchall()
        else:
            skip = page_request.offset
            while skip > 0:
                chunk = cursor.fetchmany(min(skip, 1000))
                if not chunk:
                    break
                skip -= len(chunk)
            raw_rows = cursor.fetchmany(page_request.limit + 1)
        rows = [dict(row) for row in raw_rows]
        page = page_result_from_limit_plus_one(rows, page_request)
        return QueryResult(columns=columns, rows=page.items, pagination=page, note=note or (None if rows else if_none))
    except session_archive.ArchiveUnavailable as exc:
        error = ReadOnlyQueryError(exc.code, code=exc.code)
        error.session_id = exc.session_id
        error.affected_session_ids = exc.affected_session_ids
        error.recovery_action = exc.recovery_action
        raise error from exc
    # Multiple statements raise Warning on 3.10, ProgrammingError on 3.11+.
    except (sqlite3.DatabaseError, sqlite3.Warning) as exc:
        message = str(exc)
        conn.set_progress_handler(None, 0)
        if timed_out and "interrupted" in message.lower():
            secs = (
                int(timeout_seconds)
                if timeout_seconds is not None and float(timeout_seconds).is_integer()
                else timeout_seconds
            )
            raise ReadOnlyQueryError(
                f"Query timed out after {secs}s.",
                code="query_timeout",
                hint=_interrupted_hint(statement),
            ) from exc
        code = "query_interrupted" if "interrupted" in message.lower() else "query_failed"
        if function_errors:
            name, reason = function_errors[0]
            raise ReadOnlyQueryError(f"{name}: {reason}", code=code, hint=_FUNCTION_HINTS.get(name, "Query the tool_calls view rather than calling its projection functions directly.")) from exc
        hint = _error_hint(conn, statement, message, denials)
        if code == "query_interrupted" and not hint:
            hint = _interrupted_hint(statement)
        raise ReadOnlyQueryError(message, code=code, hint=hint) from exc
    finally:
        conn.set_progress_handler(None, 0)
        if recall and recall.mask:
            recall.mask.close()
        conn.close()


def _interrupted_hint(statement: str) -> str:
    """Tell the caller how to narrow a query when it times out or hits the step cap."""
    tables = {match.group(1).lower() for match in _TABLE_REFERENCE.finditer(statement)}
    hints: list[str] = []
    if "digests" in tables:
        hints.append("Narrow digests by agent_name = '...' or session_id = '...' (and add LIMIT).")
    if "transcript" in tables:
        hints.append(
            "Find the session_id by keyword in digests first, then query transcript with session_id = '...' "
            "(a topic's id goes in session_id too). If searching by time alone, use a shorter window such as "
            "at >= strftime('%Y-%m-%dT%H:%M:%S', 'now', '-1 hour') with ORDER BY at."
        )
    if "messages" in tables:
        hints.append(
            "messages has no standalone index on created_at. Find the session_id in digests first, then filter by "
            "session_id = '...', or use author IN ('user','agent','system','harness') AND created_at >= '...' "
            "(or a single author = '...' to narrow further), or scope_id = '...' AND created_at >= '...' (and add LIMIT)."
        )
    if "tool_calls" in tables:
        hints.append("Filter tool_calls by session_id = '...' (and add LIMIT).")
    if tables & {"tool_results", "agent_events"}:
        hints.append(
            "Filter agent_events and tool_results by session_id = '...' or a leading created_at >= '...' range (and add LIMIT)."
        )
    if "turns" in tables:
        hints.append("Filter turns by session_id = '...' or turn_id = '...' and add LIMIT.")
    if "session_turns" in tables:
        hints.append("Filter session_turns by session_id = '...' or id = '...' and add LIMIT.")
    if "agent_runs" in tables:
        hints.append("Filter agent_runs by session_id = '...', definition_id = '...', or status = '...' and add LIMIT.")
    if not hints:
        hints.append(
            "Start from digests to find a session_id, or add a leading indexed filter (such as session_id = '...' "
            "or id = '...') and narrow the time range or LIMIT."
        )
    return " ".join(hints)


def _error_hint(
    conn: sqlite3.Connection,
    statement: str,
    message: str,
    denials: list[tuple[int, str | None]],
) -> str | None:
    """What to change so the next attempt can succeed, when the error alone does not say."""

    if denials:
        action, name = denials[0]
        if action == sqlite3.SQLITE_PRAGMA:
            return (
                "Only schema PRAGMAs are allowed: " + ", ".join(sorted(SCHEMA_PRAGMAS)) + ". "
                + _COLUMNS_HINT
            )
        if action == sqlite3.SQLITE_READ:
            return f"Rows of '{name}' are not readable through vibe data query."
        return "vibe data query is read-only: run one SELECT or WITH statement, or a schema PRAGMA."
    table = _NO_SUCH_TABLE.search(message)
    column = _NO_SUCH_COLUMN.search(message)
    if not (table or column):
        return None
    try:
        schema = _schema_columns(conn)
    except sqlite3.DatabaseError:
        # The hint is advice; the query's own error is the answer and must survive.
        return None
    if table:
        return _unknown_table_hint(schema, table.group(1))
    return _unknown_column_hint(schema, statement, column.group(1))


def _schema_columns(conn: sqlite3.Connection) -> dict[str, list[str]]:
    """Every queryable view's and table's columns, in declaration order, views first."""

    columns: dict[str, list[str]] = {}
    for view in RECALL_VIEWS:
        try:
            columns[view] = [row[1] for row in conn.execute(f"PRAGMA temp.table_info({view})")]
        except sqlite3.DatabaseError:
            continue  # a database without the tables a view reads has no such view to offer
    rows = conn.execute(
        "select m.name, p.name from sqlite_master m join pragma_table_info(m.name) p "
        "where m.type = 'table' and m.name not like 'sqlite_%' order by m.name, p.cid"
    )
    for table, column in rows:
        if table not in _DENIED_TABLES:
            columns.setdefault(table, []).append(column)
    return columns


def _similar(name: str, candidates: list[str]) -> list[str]:
    lowered = name.lower()
    matches = [candidate for candidate in candidates if lowered in candidate.lower()]
    matches += difflib.get_close_matches(name, candidates, n=3, cutoff=0.75)
    return list(dict.fromkeys(matches))[:3]


def _unknown_table_hint(schema: dict[str, list[str]], name: str) -> str:
    tables = list(schema)
    similar = _similar(name, tables)
    concept = _CONCEPT_TABLES.get(name.lower())
    if concept in schema and concept not in similar:
        similar.insert(0, concept)
    parts = [f"No table named '{name}'."]
    if similar:
        parts.append(f"Did you mean {', '.join(similar)}?")
    parts.append(f"Tables: {', '.join(tables)}.")
    parts.append(_COLUMNS_HINT)
    return " ".join(parts)


def _unknown_column_hint(schema: dict[str, list[str]], statement: str, reference: str) -> str:
    qualifier, _, column = reference.rpartition(".")
    aliases: dict[str, str] = {}
    referenced: list[str] = []
    for match in _TABLE_REFERENCE.finditer(statement):
        table, alias = match.group(1), match.group(2)
        if table not in schema:
            continue
        referenced.append(table)
        aliases[table] = table
        if alias and alias.lower() not in _SQL_KEYWORDS:
            aliases[alias] = table
    if qualifier in aliases:
        referenced = [aliases[qualifier]]
    referenced = list(dict.fromkeys(referenced))
    owners = [table for table, columns in schema.items() if column in columns]
    preferred = {name: index for index, name in enumerate(("transcript", "turns", "agent_events"))}
    owners.sort(key=lambda name: (preferred.get(name, len(preferred)), name))
    parts = []
    if referenced:
        parts.append(f"No column '{column}' on {', '.join(referenced)}.")
        similar = _similar(column, [name for table in referenced for name in schema[table]])
        if similar:
            parts.append(f"Did you mean {', '.join(similar)}?")
    else:
        parts.append(f"No column '{column}' on the tables this query reads.")
    if owners:
        parts.append(f"'{column}' is a column of {', '.join(owners)}.")
    for table in referenced:
        parts.append(f"{table} columns: {', '.join(schema[table])}.")
    if not referenced:
        parts.append(_COLUMNS_HINT)
    return " ".join(parts)


def _validate_single_statement(sql: str) -> str:
    statement = (sql or "").strip()
    if not statement:
        raise ReadOnlyQueryError("SQL statement is required.", code="missing_sql")
    return statement


def _authorizer(action: int, arg1: str | None, arg2: str | None, db_name: str | None, source: str | None) -> int:
    del arg2, db_name, source
    # SQLITE_READ fires per column access with the table name in ``arg1``; deny any
    # read touching a denylisted table so the whole statement fails with a clear error
    # rather than leaking the table or returning partial rows.
    if action == sqlite3.SQLITE_READ and arg1 in _DENIED_TABLES:
        return sqlite3.SQLITE_DENY
    denied_actions = {
        sqlite3.SQLITE_ALTER_TABLE,
        sqlite3.SQLITE_ATTACH,
        sqlite3.SQLITE_CREATE_INDEX,
        sqlite3.SQLITE_CREATE_TABLE,
        sqlite3.SQLITE_CREATE_TEMP_INDEX,
        sqlite3.SQLITE_CREATE_TEMP_TABLE,
        sqlite3.SQLITE_CREATE_TEMP_TRIGGER,
        sqlite3.SQLITE_CREATE_TEMP_VIEW,
        sqlite3.SQLITE_CREATE_TRIGGER,
        sqlite3.SQLITE_CREATE_VIEW,
        sqlite3.SQLITE_CREATE_VTABLE,
        sqlite3.SQLITE_DELETE,
        sqlite3.SQLITE_DETACH,
        sqlite3.SQLITE_DROP_INDEX,
        sqlite3.SQLITE_DROP_TABLE,
        sqlite3.SQLITE_DROP_TEMP_INDEX,
        sqlite3.SQLITE_DROP_TEMP_TABLE,
        sqlite3.SQLITE_DROP_TEMP_TRIGGER,
        sqlite3.SQLITE_DROP_TEMP_VIEW,
        sqlite3.SQLITE_DROP_TRIGGER,
        sqlite3.SQLITE_DROP_VIEW,
        sqlite3.SQLITE_DROP_VTABLE,
        sqlite3.SQLITE_INSERT,
        sqlite3.SQLITE_REINDEX,
        sqlite3.SQLITE_TRANSACTION,
        sqlite3.SQLITE_UPDATE,
    }
    if action in denied_actions:
        return sqlite3.SQLITE_DENY
    if action == sqlite3.SQLITE_PRAGMA:
        # ``arg1`` is the PRAGMA's name as typed, for both the statement and the
        # ``pragma_table_info(...)`` table-valued form.
        return sqlite3.SQLITE_OK if (arg1 or "").lower() in SCHEMA_PRAGMAS else sqlite3.SQLITE_DENY
    return sqlite3.SQLITE_OK
