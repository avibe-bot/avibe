"""Additive payload_blobs migration, codec/verification, and transparent tool_result hydration."""

from __future__ import annotations

from contextlib import closing
import hashlib
import json
from pathlib import Path
import sqlite3
import threading
import types
import zlib

from alembic import command
import pytest
from sqlalchemy import event as sqlalchemy_event, select, text

from core.agent_core.messages import (
    AssistantMessage,
    HostedResult,
    Origin,
    ProxyExecution,
    ToolCallBlock,
    ToolResultMessage,
    UserMessage,
    WebFetchRecord,
    text as text_block,
)
from core.agent_core.web_fetch import frame_fetch_record
from tests.agent_core.fakes import assistant as fake_assistant
from tests.test_agent_transcript import COMPACTION
from modules.agents.vibey.agent import VibeyAgent
from storage import (
    agent_events_service,
    agent_runtime_transcript,
    context_versions,
    messages_service,
    migrations,
    payload_blobs as pb,
    tool_activity_service,
    tool_result_compaction,
)
from storage.agent_transcript import (
    SQLiteTranscriptStore,
    _settled_result,
    call_instance_result,
    recovered_watch_ids,
)
from storage.db import create_sqlite_engine, dispose_cached_sqlite_engines
from storage.migration_policy import classify_migration, declared_migration_epoch
from storage.models import agent_events, agent_sessions, payload_blobs, scopes
from storage.payload_blobs import (
    MAX_DECOMPRESSED_BYTES,
    PayloadBlobError,
    compact_tool_result,
    has_blob_ref,
    hydrate_tool_result,
    hydrate_tool_result_batch,
)
from storage.read_only_query import ReadOnlyQueryError, run_read_only_query
from vibe.authorization import AuthorizationContext, instance_owner_context

pytestmark = pytest.mark.no_sqlite_template

PARENT_REVISION = "20261209_0109"
TARGET_REVISION = "20261209_0110"
MIGRATION_FILE = (
    Path(__file__).resolve().parents[1]
    / "storage"
    / "alembic"
    / "versions"
    / "20261209_0110_payload_blobs.py"
)
NOW = "2026-12-09T06:00:00.000000Z"


def _make_engine(tmp_path: Path, name: str = "state.sqlite"):
    db_path = tmp_path / name
    migrations.run_migrations(db_path, revision=TARGET_REVISION)
    engine = create_sqlite_engine(db_path)
    return db_path, engine


def _seed_session(engine, *, session_id: str = "ses_pb", scope_id: str = "scp_pb") -> None:
    with engine.begin() as conn:
        conn.execute(
            scopes.insert().values(
                id=scope_id,
                platform="avibe",
                scope_type="channel",
                native_id=session_id,
                display_name="Payload Blobs Test",
                is_private=0,
                supports_threads=1,
                metadata_json="{}",
                first_seen_at=NOW,
                last_seen_at=NOW,
                updated_at=NOW,
            )
        )
        conn.execute(
            agent_sessions.insert().values(
                id=session_id,
                scope_id=scope_id,
                agent_name="vibey",
                agent_backend="vibey",
                agent_variant="vibey",
                session_anchor=f"anchor-{session_id}",
                native_session_id=f"native-{session_id}",
                status="active",
                metadata_json="{}",
                created_at=NOW,
                updated_at=NOW,
                last_active_at=NOW,
            )
        )


def _compact_event_row(conn, event_id: str) -> tuple[str, str, int]:
    """Intern one event directly for tests of individual reader paths."""
    raw = conn.execute(select(agent_events.c.content_json).where(agent_events.c.id == event_id)).scalar_one()
    compacted = compact_tool_result(conn, raw, created_at=NOW)
    assert compacted is not None, "expected test payload to shrink under zlib"
    skeleton, digest, saved = compacted
    conn.execute(agent_events.update().where(agent_events.c.id == event_id).values(content_json=skeleton))
    return skeleton, digest, saved


def _assistant_with_calls(*calls: ToolCallBlock) -> AssistantMessage:
    return fake_assistant("", calls=calls)


def _tool_projection_meta(turn_id: str | None = None) -> dict:
    meta = {
        "tool_projection": {
            "version": 1,
            "backend": "vibey",
            "platform": "avibe",
            "cwd": "/work",
            "language": "en",
        }
    }
    if turn_id is not None:
        meta["turn_id"] = turn_id
    return meta


def _big_text(label: str, repeat: int = 80) -> str:
    return f"[{label}] " + ("The quick brown fox jumps over the lazy dog.\n" * repeat)


def _sample_tool_result_payload(
    *,
    tool_call_id: str = "call_1",
    tool_name: str = "bash",
    content_text: str | None = None,
    is_error: bool = False,
    details: dict | None = None,
    hosted: dict | None = None,
) -> dict:
    msg: dict = {
        "role": "tool_result",
        "tool_call_id": tool_call_id,
        "tool_name": tool_name,
        "content": [{"type": "text", "text": content_text if content_text is not None else _big_text(tool_name)}],
        "is_error": is_error,
    }
    if hosted is not None:
        msg["hosted"] = hosted
    payload: dict = {"version": 1, "message": msg}
    if details is not None:
        payload["details"] = details
    return payload


# ---------------------------------------------------------------------------
# 1. Migration 20261209_0110: additive, epoch 4, no-copy, downgrade/re-upgrade
# ---------------------------------------------------------------------------


def test_migration_is_mechanically_additive_no_copy_and_epoch_four(tmp_path: Path) -> None:
    source = MIGRATION_FILE.read_text(encoding="utf-8")
    assert declared_migration_epoch(source, strict=True) is None

    classification = classify_migration(MIGRATION_FILE)
    assert classification.declared == "additive"
    assert classification.permitted == "additive", classification.reason

    db_path = tmp_path / "state" / "vibe.sqlite"
    migrations.run_migrations(db_path, revision=PARENT_REVISION)
    dispose_cached_sqlite_engines(db_path)

    # Pre-migration database without payload_blobs still works with read-only TOOL_CALLS_VIEW.
    pre_rows = run_read_only_query(
        "SELECT * FROM tool_calls",
        page_request=None,
        db_path=db_path,
        user_context=instance_owner_context(),
    ).rows
    assert pre_rows == []
    with closing(sqlite3.connect(db_path)) as conn:
        assert conn.execute("SELECT 1 FROM sqlite_master WHERE name='payload_blobs'").fetchone() is None
        raw = json.dumps(_sample_tool_result_payload())
        conn.execute(
            "INSERT INTO agent_events(id, platform, event_type, visibility, context_seq, content_json, "
            "metadata_json, created_at, updated_at) VALUES ('old', 'avibe', 'tool_result', 'context', 1, ?, '{}', ?, ?)",
            (raw, NOW, NOW),
        )
        conn.commit()
    assert run_read_only_query(
        "SELECT id, content_json FROM tool_results", page_request=None, db_path=db_path,
        user_context=instance_owner_context(),
    ).rows == [{"id": "old", "content_json": raw}]

    decision = migrations.preflight_database(db_path, revision=TARGET_REVISION)
    assert decision.backup_omitted is True
    assert decision.compatibility_epoch == 4

    migrations.run_migrations(db_path, revision=TARGET_REVISION)
    assert not (db_path.parent / "backups").exists()
    with closing(sqlite3.connect(db_path)) as conn:
        assert conn.execute("SELECT version_num FROM alembic_version").fetchall() == [(TARGET_REVISION,)]
        assert conn.execute("SELECT value_json FROM state_meta WHERE key = 'compatibility_epoch'").fetchone() == ("4",)
        cols = [(r[1], r[2], r[3], r[5]) for r in conn.execute("PRAGMA table_info(payload_blobs)")]
        assert cols == [
            ("sha256", "VARCHAR(64)", 1, 1),
            ("codec", "VARCHAR(16)", 1, 0),
            ("raw_bytes", "INTEGER", 1, 0),
            ("data", "BLOB", 1, 0),
            ("created_at", "VARCHAR(64)", 1, 0),
        ]

    # Downgrade and re-upgrade cleanly drop and recreate payload_blobs.
    cfg = migrations.alembic_config(db_path)
    command.downgrade(cfg, PARENT_REVISION)
    with closing(sqlite3.connect(db_path)) as conn:
        assert conn.execute("SELECT 1 FROM sqlite_master WHERE name='payload_blobs'").fetchone() is None
    command.upgrade(cfg, TARGET_REVISION)
    with closing(sqlite3.connect(db_path)) as conn:
        assert conn.execute("SELECT 1 FROM sqlite_master WHERE name='payload_blobs'").fetchone() == (1,)


# ---------------------------------------------------------------------------
# 2. Round-trip compaction, deduplication, edge cases, and reader-first writer
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "case_name,payload",
    [
        ("bash", _sample_tool_result_payload(tool_call_id="c_bash", tool_name="bash")),
        (
            "read_with_literal_marker",
            _sample_tool_result_payload(
                tool_call_id="c_read",
                tool_name="read",
                content_text='{"content_blob_ref": "literal text inside file"}\n' + _big_text("read"),
            ),
        ),
        (
            "edit",
            _sample_tool_result_payload(
                tool_call_id="c_edit",
                tool_name="edit",
                details={"diff_lines": 42, "path": "/work/app.py"},
            ),
        ),
        (
            "web_fetch_hosted",
            _sample_tool_result_payload(
                tool_call_id="c_fetch",
                tool_name="web_fetch",
                hosted={
                    "record": {
                        "kind": "web_fetch",
                        "url": "https://example.com/docs",
                        "final_url": "https://example.com/docs",
                        "title": "Example Docs",
                        "status": "ok",
                        "body": _big_text("html"),
                    }
                },
                details={"hosted_route_switch": "native_interrupted"},
            ),
        ),
        (
            "reply_sent",
            _sample_tool_result_payload(
                tool_call_id="c_reply",
                tool_name="reply",
                details={"reply_sent": True, "extra": _big_text("reply_meta")},
            ),
        ),
        (
            "error_recovered_watch",
            _sample_tool_result_payload(
                tool_call_id="c_err",
                tool_name="bash",
                is_error=True,
                details={"recovered": True, "watch_id": "watch_99", "stderr": _big_text("err")},
            ),
        ),
        (
            "unicode",
            _sample_tool_result_payload(
                tool_call_id="c_uni",
                tool_name="read",
                content_text=("你好世界 🚀 café naïve — 日本語テスト\n" * 60),
            ),
        ),
    ],
)
def test_compact_and_hydrate_round_trip_exact_json(tmp_path: Path, case_name: str, payload: dict) -> None:
    _, engine = _make_engine(tmp_path, f"rt_{case_name}.sqlite")
    try:
        raw_json = json.dumps(payload, ensure_ascii=False)
        with engine.begin() as conn:
            assert has_blob_ref(raw_json) is False
            result = compact_tool_result(conn, raw_json, created_at=NOW)
            assert result is not None
            skeleton, digest, saved = result
            assert saved > 0
            assert len(digest) == 64
            assert has_blob_ref(skeleton) is True
            assert has_blob_ref(json.loads(skeleton)) is True

            # Single and batch hydration return exact JSON equality.
            hydrated = hydrate_tool_result(conn, skeleton)
            assert hydrated.encode() == raw_json.encode()
            assert hydrate_tool_result_batch(conn, [skeleton]) == [hydrated]

            # Compacting an already-compacted skeleton is a no-op.
            assert compact_tool_result(conn, skeleton, created_at=NOW) is None
    finally:
        engine.dispose()


def test_deduplication_batching_and_non_shrinking_guards(tmp_path: Path) -> None:
    _, engine = _make_engine(tmp_path, "dedup.sqlite")
    try:
        payload = _sample_tool_result_payload(tool_call_id="c_dup", tool_name="bash")
        raw_json = json.dumps(payload, ensure_ascii=False)
        tiny_json = json.dumps(
            {
                "version": 1,
                "message": {
                    "role": "tool_result",
                    "tool_call_id": "c_tiny",
                    "tool_name": "bash",
                    "content": [{"type": "text", "text": "ok"}],
                    "is_error": False,
                },
            }
        )
        with engine.begin() as conn:
            # Tiny payload does not shrink -> None and 0 rows written.
            assert compact_tool_result(conn, tiny_json, created_at=NOW) is None
            assert conn.execute(select(payload_blobs)).all() == []

            # Two identical payloads deduplicate to a single payload_blobs row.
            r1 = compact_tool_result(conn, raw_json, created_at=NOW)
            r2 = compact_tool_result(conn, raw_json, created_at="2026-12-09T07:00:00.000000Z")
            assert r1 is not None and r2 is not None
            assert r1[0] == r2[0] and r1[1] == r2[1]
            assert len(conn.execute(select(payload_blobs)).all()) == 1

            # Oversized payload (> MAX_DECOMPRESSED_BYTES) refuses to compact.
            monkey_limit_payload = json.dumps(
                _sample_tool_result_payload(content_text="x" * 2048), ensure_ascii=False
            )
            orig_max = pb.MAX_DECOMPRESSED_BYTES
            try:
                pb.MAX_DECOMPRESSED_BYTES = 512
                assert compact_tool_result(conn, monkey_limit_payload, created_at=NOW) is None
            finally:
                pb.MAX_DECOMPRESSED_BYTES = orig_max

            # Batch hydration of multiple refs executes exactly 1 query against payload_blobs.
            blob_queries: list[str] = []

            def _count_queries(_conn, _cursor, statement, _params, _ctx, _many):
                if "payload_blobs" in statement:
                    blob_queries.append(statement)

            sqlalchemy_event.listen(conn, "before_cursor_execute", _count_queries)
            try:
                hydrated = hydrate_tool_result_batch(conn, [r1[0], tiny_json, r2[0]])
            finally:
                sqlalchemy_event.remove(conn, "before_cursor_execute", _count_queries)

            assert len(blob_queries) == 1
            assert json.loads(hydrated[0]) == payload
            assert hydrated[1] == tiny_json
            assert json.loads(hydrated[2]) == payload
    finally:
        engine.dispose()


def test_blob_overhead_margin_includes_exactly_256_bytes(tmp_path: Path) -> None:
    # Build both boundary cases independently of the writer. Compression
    # lengths can vary between zlib implementations.
    assert pb.MIN_SAVINGS_BYTES == 256
    skeleton = json.dumps({
        "version": 1, "content_blob_ref": "0" * 64,
        "message": {"role": "tool_result", "tool_call_id": "call_1", "tool_name": "bash", "is_error": False},
    }, separators=(",", ":"))
    cases = {}
    for n in range(300, 800):
        raw = json.dumps(_sample_tool_result_payload(content_text="x" * n))
        saved = len(raw.encode()) - len(skeleton.encode()) - len(zlib.compress(raw.encode(), 6))
        if saved in (255, 256):
            cases[saved] = raw
        if len(cases) == 2:
            break
    _, engine = _make_engine(tmp_path, "margin.sqlite")
    try:
        with engine.begin() as conn:
            assert compact_tool_result(conn, cases[255], created_at=NOW) is None
            assert not conn.execute(select(payload_blobs)).first()
            result = compact_tool_result(conn, cases[256], created_at=NOW)
            assert result is not None and result[2] == 256
            assert hydrate_tool_result(conn, result[0]) == cases[256]
    finally:
        engine.dispose()


async def test_production_writer_stays_inline_with_zero_payload_blobs(tmp_path: Path) -> None:
    """Reader-first contract: production append_tool_result MUST NOT write payload_blobs."""
    _, engine = _make_engine(tmp_path, "reader_first.sqlite")
    try:
        _seed_session(engine)
        store = SQLiteTranscriptStore(engine)
        with engine.begin() as conn:
            msg = messages_service.append(
                conn, session_id="ses_pb", scope_id="scp_pb", platform="avibe",
                author="user", message_type="user", text="run big command",
            )
        await store.consume_input("ses_pb", msg["id"], UserMessage((text_block("run big command"),)))
        await store.append_response("ses_pb", _assistant_with_calls(ToolCallBlock("call_big", "bash", {"cmd": "ls"})), final=False)
        entry = await store.append_tool_result(
            "ses_pb",
            ToolResultMessage("call_big", "bash", (text_block(_big_text("stdout", 120)),), is_error=False),
            details={"exit_code": 0},
        )
        with engine.connect() as conn:
            raw = conn.execute(select(agent_events.c.content_json).where(agent_events.c.id == entry.row_id)).scalar_one()
            assert has_blob_ref(raw) is False
            assert conn.execute(select(payload_blobs)).all() == []
    finally:
        engine.dispose()


# ---------------------------------------------------------------------------
# 3. SQL skeleton preservation (json_extract / json_type parity)
# ---------------------------------------------------------------------------


def test_sql_skeleton_preserves_all_queried_json_extract_paths(tmp_path: Path) -> None:
    _, engine = _make_engine(tmp_path, "sql_skeleton.sqlite")
    try:
        _seed_session(engine)
        reply_payload = _sample_tool_result_payload(
            tool_call_id="call_reply",
            tool_name="reply",
            is_error=False,
            details={"reply_sent": True, "note": _big_text("reply")},
        )
        recovered_payload = _sample_tool_result_payload(
            tool_call_id="call_rec",
            tool_name="bash",
            is_error=True,
            details={"recovered": True, "watch_id": "w_42", "log": _big_text("rec")},
        )
        with engine.begin() as conn:
            ev_reply = agent_events_service.append(
                conn, scope_id="scp_pb", session_id="ses_pb", platform="avibe",
                event_type="tool_result", visibility="context", turn_id="turn_1",
                context_seq=10, content=reply_payload,
            )
            ev_rec = agent_events_service.append(
                conn, scope_id="scp_pb", session_id="ses_pb", platform="avibe",
                event_type="tool_result", visibility="context", turn_id="turn_1",
                context_seq=11, content=recovered_payload,
            )

            def _sql_snapshot():
                rows = conn.execute(
                    text(
                        "SELECT id, "
                        "json_extract(content_json, '$.message.tool_call_id'), "
                        "json_extract(content_json, '$.message.tool_name'), "
                        "json_extract(content_json, '$.message.is_error'), "
                        "json_type(content_json, '$.message.is_error'), "
                        "json_extract(content_json, '$.details.recovered'), "
                        "json_extract(content_json, '$.details.watch_id') "
                        "FROM agent_events ORDER BY context_seq"
                    )
                ).all()
                return (
                    [tuple(r) for r in rows],
                    recovered_watch_ids(conn, "ses_pb", "turn_1"),
                )

            before = _sql_snapshot()
            assert before[1] == ["w_42"]

            _compact_event_row(conn, ev_reply["id"])
            _compact_event_row(conn, ev_rec["id"])

            after = _sql_snapshot()
            assert after == before
    finally:
        engine.dispose()


# ---------------------------------------------------------------------------
# 4. End-to-end reader hydration across every storage & agent reader
# ---------------------------------------------------------------------------


async def test_end_to_end_reader_hydration_across_all_readers(tmp_path: Path, monkeypatch) -> None:
    db_path = tmp_path / "e2e_readers.sqlite"
    migrations.run_migrations(db_path)
    engine = create_sqlite_engine(db_path)
    try:
        _seed_session(engine)
        store = SQLiteTranscriptStore(engine)
        with engine.begin() as conn:
            user_msg = messages_service.append(
                conn, session_id="ses_pb", scope_id="scp_pb", platform="avibe",
                author="user", message_type="user", text="inspect and fetch",
            )
        await store.consume_input("ses_pb", user_msg["id"], UserMessage((text_block("inspect and fetch"),)))

        call_bash = ToolCallBlock("call_bash", "bash", {"command": "echo hi"})
        call_fetch = ToolCallBlock("call_fetch", "web_fetch", {"url": "https://example.com"})
        resp = await store.append_response(
            "ses_pb",
            _assistant_with_calls(call_bash, call_fetch),
            final=False,
            metadata=_tool_projection_meta(),
        )

        bash_msg = ToolResultMessage("call_bash", "bash", (text_block(_big_text("bash_out")),), is_error=False)
        fetch_page = _big_text("fetch_page")
        fetch_record = WebFetchRecord(
            status="completed",
            requested_url="https://example.com",
            content=fetch_page,
            size_bytes=len(fetch_page.encode("utf-8")),
            retrieved_at=NOW,
            final_url="https://example.com/",
        )
        fetch_msg = ToolResultMessage(
            "call_fetch",
            "web_fetch",
            (text_block(frame_fetch_record(fetch_record)),),
            is_error=False,
            hosted=HostedResult(
                record=fetch_record,
                execution=ProxyExecution(
                    executor_origin=Origin("anthropic", "anthropic", "claude-sonnet-4-5"),
                    executor_source_id="src_0123456789ab",
                    executor_billing="metered",
                ),
            ),
        )
        ev_bash = await store.append_tool_result("ses_pb", bash_msg, details={"exit_code": 0})
        ev_fetch = await store.append_tool_result(
            "ses_pb", fetch_msg, details={"hosted_route_switch": "native_interrupted"}
        )

        # Add a compaction checkpoint after the tool results so we can also exercise
        # agent_runtime_transcript._cached (capsule) AND _range paths!
        await store.append_payload(
            "ses_pb",
            "compaction",
            {**COMPACTION, "first_kept_seq": 1, "summarized_to_seq": 0, "memo": []},
        )
        # Publish the runtime capsule while rows are still inline, then verify cached read after compaction.
        runtime_inline_1 = await store.load_for_run("ses_pb")
        runtime_inline_2 = await store.load_for_run("ses_pb")
        assert runtime_inline_1.entries == runtime_inline_2.entries

        # Also tag the tool_result rows with a turn_id so load_turn hydration is covered end-to-end.
        with engine.begin() as conn:
            conn.execute(
                agent_events.update()
                .where(agent_events.c.id.in_([ev_bash.row_id, ev_fetch.row_id]))
                .values(turn_id="turn_pb")
            )

        # Capture exact baselines across EVERY reader before compaction.
        entries_before = await store.load("ses_pb")
        turn_entries_before = await store.load_turn("ses_pb", "turn_pb")
        assert len(turn_entries_before) == 2
        preview_before = await store.load_for_preview("ses_pb", context_seq=ev_fetch.context_seq)
        with engine.connect() as conn:
            settled_before = _settled_result(conn, "ses_pb", "call_bash")
            call_res_before = call_instance_result(conn, "ses_pb", resp.context_seq, "call_fetch")
            events_before = agent_events_service.list_session_events(conn, session_id="ses_pb")
            events_newest_before = agent_events_service.list_session_events(
                conn, session_id="ses_pb", newest_first=True, limit=2
            )
            activity_steps_before = tool_activity_service.response_steps(
                conn, session_id="ses_pb", response_ids=(resp.row_id,)
            )
        tool_calls_before = run_read_only_query(
            "SELECT session_id, source, call_id, name, status, text FROM tool_calls ORDER BY order_index",
            page_request=None,
            db_path=db_path,
            user_context=instance_owner_context(),
        ).rows
        fake_agent = types.SimpleNamespace(_engine=engine)
        committed_before = VibeyAgent._committed_tool_result(fake_agent, ev_fetch.row_id)
        assert committed_before is not None and committed_before.hosted is not None
        assert committed_before.hosted.route_switch == "native_interrupted"

        # Use the actual idle pass, with both a live fork and an immutable
        # restore capture. Neither is allowed to lose the ancestor's results.
        _seed_session(engine, session_id="fork", scope_id="fork_scope")
        with engine.begin() as conn:
            conn.execute(agent_sessions.update().where(agent_sessions.c.id == "fork").values(
                metadata_json=json.dumps({"fork_source_session_id": "ses_pb",
                                          "fork_source_context_seq": ev_fetch.context_seq}),
            ))
            conn.execute(agent_sessions.update().where(agent_sessions.c.id == "ses_pb").values(
                last_active_at="2000-01-01T00:00:00Z",
            ))
            point = context_versions.capture(conn, "ses_pb")
        inherited = await store.load("fork")
        assert {ev_bash.row_id, ev_fetch.row_id} <= {row.row_id for row in inherited}
        monkeypatch.setattr(tool_result_compaction, "is_on_battery", lambda: False)
        tool_result_compaction.run_pass(engine, active_session_ids=set, cancel_event=threading.Event())
        with engine.begin() as conn:
            assert len(conn.execute(select(payload_blobs)).all()) == 2
            assert context_versions.capture(conn, "ses_pb").body == point.body
        assert await store.load("fork") == inherited

        # Verify EVERY reader returns byte-for-byte / structurally identical results!
        assert await store.load("ses_pb") == entries_before
        assert await store.load_turn("ses_pb", "turn_pb") == turn_entries_before
        assert await store.load_for_preview("ses_pb", context_seq=ev_fetch.context_seq) == preview_before
        # Cached capsule path in agent_runtime_transcript._cached:
        runtime_after_cached = await store.load_for_run("ses_pb")
        assert runtime_after_cached.entries == runtime_inline_1.entries
        # Uncached _range path in agent_runtime_transcript (strip capsule metadata first):
        with engine.begin() as conn:
            conn.execute(
                agent_events.update()
                .where(agent_events.c.event_type == "context_compaction")
                .values(metadata_json="{}")
            )
        runtime_after_uncached = await store.load_for_run("ses_pb")
        assert runtime_after_uncached.entries == runtime_inline_1.entries

        with engine.connect() as conn:
            assert _settled_result(conn, "ses_pb", "call_bash") == settled_before
            assert call_instance_result(conn, "ses_pb", resp.context_seq, "call_fetch") == call_res_before
            assert agent_events_service.list_session_events(conn, session_id="ses_pb") == events_before
            assert (
                agent_events_service.list_session_events(conn, session_id="ses_pb", newest_first=True, limit=2)
                == events_newest_before
            )
            assert (
                tool_activity_service.response_steps(conn, session_id="ses_pb", response_ids=(resp.row_id,))
                == activity_steps_before
            )

        tool_calls_after = run_read_only_query(
            "SELECT session_id, source, call_id, name, status, text FROM tool_calls ORDER BY order_index",
            page_request=None,
            db_path=db_path,
            user_context=instance_owner_context(),
        ).rows
        assert tool_calls_after == tool_calls_before
        assert len(tool_calls_after) == 2

        # Verify TOOL_CALLS_VIEW joins payload_blobs via primary-key index.
        plan_rows = run_read_only_query(
            "EXPLAIN QUERY PLAN SELECT * FROM tool_calls WHERE session_id = 'ses_pb'",
            page_request=None,
            db_path=db_path,
            user_context=instance_owner_context(),
        ).rows
        plan_text = " ".join(str(r["detail"]) for r in plan_rows)
        assert "SEARCH b USING INDEX sqlite_autoindex_payload_blobs_1" in plan_text, plan_text

        committed_after = VibeyAgent._committed_tool_result(fake_agent, ev_fetch.row_id)
        assert committed_after == committed_before
    finally:
        engine.dispose()


@pytest.mark.parametrize("role", ["owner", "member", "editor", "viewer", None])
def test_read_only_query_enforces_rbac_floor_on_payload_blobs(tmp_path: Path, role: str | None) -> None:
    db_path, engine = _make_engine(tmp_path, f"rbac_{role}.sqlite")
    try:
        payload = _sample_tool_result_payload()
        with engine.begin() as conn:
            assert compact_tool_result(conn, json.dumps(payload), created_at=NOW) is not None
        # Results of every tool in every chat, with nothing beside them that says whose: only a Turn of the Owner reads them raw.
        ctx = AuthorizationContext(is_remote=True, instance_role=role, subject="user", instance_access_source=role)
        if role == "owner":
            res = run_read_only_query("SELECT sha256, codec, raw_bytes FROM payload_blobs", page_request=None, db_path=db_path, user_context=ctx)
            assert len(res.rows) == 1
        else:
            with pytest.raises(ReadOnlyQueryError):
                run_read_only_query("SELECT sha256 FROM payload_blobs", page_request=None, db_path=db_path, user_context=ctx)
    finally:
        engine.dispose()


def test_list_session_events_snapshot_survives_concurrent_blob_pruning(tmp_path: Path) -> None:
    _, engine = _make_engine(tmp_path, "snapshot.sqlite")
    try:
        _seed_session(engine)
        payload = _sample_tool_result_payload(tool_call_id="c_snap", tool_name="bash")
        with engine.begin() as conn:
            ev = agent_events_service.append(
                conn, scope_id="scp_pb", session_id="ses_pb", platform="avibe",
                event_type="tool_result", visibility="context", context_seq=1, content=payload,
            )
            _compact_event_row(conn, ev["id"])

        def _prune_after_select(_conn, _cursor, statement, _params, _ctx, _many):
            if "FROM agent_events" in statement:
                with engine.begin() as writer:
                    writer.execute(agent_events.delete())
                    writer.execute(payload_blobs.delete())

        with engine.connect() as reader:
            sqlalchemy_event.listen(reader, "after_cursor_execute", _prune_after_select)
            try:
                rows = agent_events_service.list_session_events(reader, session_id="ses_pb")
            finally:
                sqlalchemy_event.remove(reader, "after_cursor_execute", _prune_after_select)
            assert [r["content"] for r in rows] == [payload]
        with engine.connect() as conn:
            assert conn.execute(select(payload_blobs)).all() == []
    finally:
        engine.dispose()


@pytest.mark.parametrize("reader_kind", ["call_instance_result", "_settled_result"])
async def test_call_instance_result_and_settled_result_snapshot_survive_concurrent_pruning(
    tmp_path: Path, reader_kind: str
) -> None:
    """Bare engine.connect() callers must pin agent_events + payload_blobs in one read snapshot."""
    _, engine = _make_engine(tmp_path, f"snap_{reader_kind}.sqlite")
    try:
        _seed_session(engine)
        store = SQLiteTranscriptStore(engine)
        with engine.begin() as conn:
            user_msg = messages_service.append(
                conn, session_id="ses_pb", scope_id="scp_pb", platform="avibe",
                author="user", message_type="user", text="go",
            )
        await store.consume_input("ses_pb", user_msg["id"], UserMessage((text_block("go"),)))
        resp = await store.append_response(
            "ses_pb",
            _assistant_with_calls(ToolCallBlock("c_snap_call", "bash", {"cmd": "echo hi"})),
            final=False,
        )
        ev = await store.append_tool_result(
            "ses_pb",
            ToolResultMessage("c_snap_call", "bash", (text_block(_big_text("snap_call")),), is_error=False),
            details={"exit_code": 0},
        )
        with engine.begin() as conn:
            _compact_event_row(conn, ev.row_id)

        def _prune_after_event_select(_conn, _cursor, statement, _params, _ctx, _many):
            if "FROM agent_events" in statement:
                with engine.begin() as writer:
                    writer.execute(agent_events.delete())
                    writer.execute(payload_blobs.delete())

        with engine.connect() as reader:
            sqlalchemy_event.listen(reader, "after_cursor_execute", _prune_after_event_select)
            try:
                if reader_kind == "call_instance_result":
                    entry = call_instance_result(reader, "ses_pb", resp.context_seq, "c_snap_call")
                else:
                    entry = _settled_result(reader, "ses_pb", "c_snap_call")
            finally:
                sqlalchemy_event.remove(reader, "after_cursor_execute", _prune_after_event_select)
            assert entry is not None
            assert entry.message is not None
            assert entry.message.tool_call_id == "c_snap_call"
            assert "[snap_call]" in entry.message.content[0].text
        with engine.connect() as conn:
            assert conn.execute(select(payload_blobs)).all() == []
    finally:
        engine.dispose()


def test_compact_tool_result_skips_lone_surrogates_without_raising(tmp_path: Path) -> None:
    """Historical tool_result rows with lone UTF-16 surrogates must stay inline instead of crashing."""
    _, engine = _make_engine(tmp_path, "surrogate.sqlite")
    try:
        raw_with_surrogate = (
            r'{"version":1,"message":{"role":"tool_result","tool_call_id":"c_sur",'
            r'"tool_name":"bash","content":[{"type":"text","text":"\ud800'
            + ("surrogate payload " * 120)
            + r'"}],"is_error":false}}'
        )
        with engine.begin() as conn:
            assert compact_tool_result(conn, raw_with_surrogate, created_at=NOW) is None
            assert conn.execute(select(payload_blobs)).all() == []
    finally:
        engine.dispose()


def test_list_session_events_hydrates_compacted_rows_once(tmp_path: Path, monkeypatch) -> None:
    """list_session_events batch-hydrates once and skips redundant per-row hydrate_tool_result."""
    _, engine = _make_engine(tmp_path, "single_hydrate.sqlite")
    try:
        _seed_session(engine)
        payload = _sample_tool_result_payload(
            tool_call_id="c_once",
            tool_name="read",
            content_text='{"content_blob_ref": "literal"}\n' + _big_text("once"),
        )
        with engine.begin() as conn:
            ev = agent_events_service.append(
                conn, scope_id="scp_pb", session_id="ses_pb", platform="avibe",
                event_type="tool_result", visibility="context", context_seq=1, content=payload,
            )
            _compact_event_row(conn, ev["id"])

        def _forbid_second_pass(*_args, **_kwargs):
            raise AssertionError("list_session_events must not call per-row hydrate_tool_result")

        monkeypatch.setattr(agent_events_service, "hydrate_tool_result", _forbid_second_pass)
        with engine.connect() as conn:
            rows = agent_events_service.list_session_events(conn, session_id="ses_pb")
            assert [r["content"] for r in rows] == [payload]
    finally:
        engine.dispose()


# ---------------------------------------------------------------------------
# 5. Fail-closed error handling (missing, tampered, unknown codec, zip-bomb)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "damage",
    [
        "missing",
        "bad_ref_format",
        "bad_ref_uppercase",
        "bad_ref_type",
        "wrong_sha256",
        "wrong_raw_bytes",
        "unknown_codec",
        "corrupt_zlib",
        "truncated_zlib",
        "trailing_zlib_garbage",
        "non_json_matching_sha",
        "non_object_json_matching_sha",
        "nested_blob_ref",
        "zip_bomb",
    ],
)
async def test_corrupt_or_missing_blobs_fail_closed_everywhere(tmp_path: Path, damage: str) -> None:
    db_path, engine = _make_engine(tmp_path, f"damage_{damage}.sqlite")
    try:
        _seed_session(engine)
        store = SQLiteTranscriptStore(engine)
        with engine.begin() as conn:
            user_msg = messages_service.append(
                conn, session_id="ses_pb", scope_id="scp_pb", platform="avibe",
                author="user", message_type="user", text="go",
            )
        await store.consume_input("ses_pb", user_msg["id"], UserMessage((text_block("go"),)))
        resp = await store.append_response(
            "ses_pb",
            _assistant_with_calls(ToolCallBlock("c_dmg", "bash", {"cmd": "x"})),
            final=False,
            metadata=_tool_projection_meta(),
        )
        ev = await store.append_tool_result(
            "ses_pb",
            ToolResultMessage("c_dmg", "bash", (text_block(_big_text("dmg")),), is_error=False),
            details={"exit_code": 0},
        )
        with engine.begin() as conn:
            skeleton, digest, _ = _compact_event_row(conn, ev.row_id)
            if damage == "missing":
                conn.execute(payload_blobs.delete())
            elif damage == "bad_ref_format":
                conn.exec_driver_sql(
                    "UPDATE agent_events SET content_json = json_set(content_json, '$.content_blob_ref', 'not-a-sha')"
                )
            elif damage == "bad_ref_uppercase":
                conn.exec_driver_sql(
                    "UPDATE agent_events SET content_json = json_set(content_json, '$.content_blob_ref', ?)",
                    (digest.upper(),),
                )
            elif damage == "bad_ref_type":
                conn.exec_driver_sql(
                    "UPDATE agent_events SET content_json = json_set(content_json, '$.content_blob_ref', 12345)"
                )
            elif damage == "wrong_sha256":
                orig_raw_bytes = conn.execute(
                    select(payload_blobs.c.raw_bytes).where(payload_blobs.c.sha256 == digest)
                ).scalar_one()
                tampered = b"x" * orig_raw_bytes
                conn.execute(
                    payload_blobs.update()
                    .where(payload_blobs.c.sha256 == digest)
                    .values(data=zlib.compress(tampered))
                )
            elif damage == "wrong_raw_bytes":
                conn.execute(
                    payload_blobs.update()
                    .where(payload_blobs.c.sha256 == digest)
                    .values(raw_bytes=12)
                )
            elif damage == "unknown_codec":
                conn.execute(
                    payload_blobs.update()
                    .where(payload_blobs.c.sha256 == digest)
                    .values(codec="zstd")
                )
            elif damage == "corrupt_zlib":
                conn.execute(
                    payload_blobs.update()
                    .where(payload_blobs.c.sha256 == digest)
                    .values(data=b"not-valid-zlib-stream")
                )
            elif damage == "truncated_zlib":
                orig_data = conn.execute(
                    select(payload_blobs.c.data).where(payload_blobs.c.sha256 == digest)
                ).scalar_one()
                conn.execute(
                    payload_blobs.update()
                    .where(payload_blobs.c.sha256 == digest)
                    .values(data=orig_data[: max(2, len(orig_data) // 2)])
                )
            elif damage == "trailing_zlib_garbage":
                orig_data = conn.execute(
                    select(payload_blobs.c.data).where(payload_blobs.c.sha256 == digest)
                ).scalar_one()
                conn.execute(
                    payload_blobs.update()
                    .where(payload_blobs.c.sha256 == digest)
                    .values(data=orig_data + b"TRAILING")
                )
            elif damage == "non_json_matching_sha":
                raw = b"not valid json at all"
                new_sha = hashlib.sha256(raw).hexdigest()
                conn.execute(
                    payload_blobs.insert().values(
                        sha256=new_sha, codec="zlib", raw_bytes=len(raw),
                        data=zlib.compress(raw), created_at=NOW,
                    )
                )
                conn.exec_driver_sql(
                    "UPDATE agent_events SET content_json = json_set(content_json, '$.content_blob_ref', ?)",
                    (new_sha,),
                )
            elif damage == "non_object_json_matching_sha":
                raw = b"[1,2,3]"
                new_sha = hashlib.sha256(raw).hexdigest()
                conn.execute(
                    payload_blobs.insert().values(
                        sha256=new_sha, codec="zlib", raw_bytes=len(raw),
                        data=zlib.compress(raw), created_at=NOW,
                    )
                )
                conn.exec_driver_sql(
                    "UPDATE agent_events SET content_json = json_set(content_json, '$.content_blob_ref', ?)",
                    (new_sha,),
                )
            elif damage == "nested_blob_ref":
                raw = json.dumps(
                    {
                        "version": 1,
                        "message": {"role": "tool_result", "tool_call_id": "c_dmg", "tool_name": "bash", "is_error": False},
                        "content_blob_ref": digest,
                    },
                    sort_keys=True,
                    separators=(",", ":"),
                ).encode("utf-8")
                new_sha = hashlib.sha256(raw).hexdigest()
                conn.execute(
                    payload_blobs.insert().values(
                        sha256=new_sha, codec="zlib", raw_bytes=len(raw),
                        data=zlib.compress(raw), created_at=NOW,
                    )
                )
                conn.exec_driver_sql(
                    "UPDATE agent_events SET content_json = json_set(content_json, '$.content_blob_ref', ?)",
                    (new_sha,),
                )
            elif damage == "zip_bomb":
                # 32 MiB + 1 byte of 'a' compresses to ~33 KiB and must be rejected without OOM.
                bomb_raw = b"a" * (MAX_DECOMPRESSED_BYTES + 1)
                bomb_data = zlib.compress(bomb_raw, level=1)
                conn.execute(
                    payload_blobs.update()
                    .where(payload_blobs.c.sha256 == digest)
                    .values(raw_bytes=len(bomb_raw) - 1, data=bomb_data)
                )

            damaged_json = conn.execute(
                select(agent_events.c.content_json).where(agent_events.c.id == ev.row_id)
            ).scalar_one()

        # Every single reader MUST fail closed!
        with engine.connect() as conn:
            with pytest.raises(PayloadBlobError):
                hydrate_tool_result(conn, damaged_json)
            with pytest.raises(PayloadBlobError):
                hydrate_tool_result_batch(conn, [damaged_json])
            with pytest.raises(PayloadBlobError):
                agent_events_service.list_session_events(conn, session_id="ses_pb")
            with pytest.raises(PayloadBlobError):
                tool_activity_service.response_steps(conn, session_id="ses_pb", response_ids=(resp.row_id,))
            with pytest.raises(PayloadBlobError):
                agent_runtime_transcript.read_runtime(conn, "ses_pb")
        with pytest.raises(PayloadBlobError):
            await store.load("ses_pb")
        fake_agent = types.SimpleNamespace(_engine=engine)
        with pytest.raises(PayloadBlobError):
            VibeyAgent._committed_tool_result(fake_agent, ev.row_id)
        for view in ("tool_calls", "tool_results"):
            with pytest.raises(ReadOnlyQueryError, match="tool_result_payload") as error:
                run_read_only_query(
                    f"SELECT * FROM {view}", page_request=None, db_path=db_path, user_context=instance_owner_context(),
                )
            assert "tool_results" in error.value.hint
    finally:
        engine.dispose()


# ---------------------------------------------------------------------------
# 6. Fast-path: zero payload_blobs queries on inline tool_result rows
# ---------------------------------------------------------------------------


async def test_inline_rows_incur_zero_payload_blobs_queries(tmp_path: Path) -> None:
    _, engine = _make_engine(tmp_path, "fast_path.sqlite")
    try:
        _seed_session(engine)
        store = SQLiteTranscriptStore(engine)
        with engine.begin() as conn:
            user_msg = messages_service.append(
                conn, session_id="ses_pb", scope_id="scp_pb", platform="avibe",
                author="user", message_type="user", text="read source",
            )
        await store.consume_input("ses_pb", user_msg["id"], UserMessage((text_block("read source"),)))
        resp = await store.append_response(
            "ses_pb",
            _assistant_with_calls(
                ToolCallBlock("c_plain", "bash", {"cmd": "echo ok"}),
                ToolCallBlock("c_mention", "read", {"path": "storage/payload_blobs.py"}),
            ),
            final=False,
            metadata=_tool_projection_meta(),
        )
        ev_plain = await store.append_tool_result(
            "ses_pb",
            ToolResultMessage("c_plain", "bash", (text_block("plain output"),), is_error=False),
            details={"exit_code": 0},
        )
        # Even an inline row whose output text literally contains `"content_blob_ref"` must NOT query payload_blobs!
        ev_mention = await store.append_tool_result(
            "ses_pb",
            ToolResultMessage(
                "c_mention",
                "read",
                (text_block('BLOB_REF_KEY = "content_blob_ref"'),),
                is_error=False,
            ),
            details={},
        )

        blob_queries: list[str] = []

        def _watch(_conn, _cursor, statement, _params, _ctx, _many):
            if "payload_blobs" in statement:
                blob_queries.append(statement)

        sqlalchemy_event.listen(engine, "before_cursor_execute", _watch)
        try:
            assert len(await store.load("ses_pb")) == 4
            assert len((await store.load_for_run("ses_pb")).entries) == 4
            with engine.connect() as conn:
                raw_plain = conn.execute(
                    select(agent_events.c.content_json).where(agent_events.c.id == ev_plain.row_id)
                ).scalar_one()
                raw_mention = conn.execute(
                    select(agent_events.c.content_json).where(agent_events.c.id == ev_mention.row_id)
                ).scalar_one()
                assert hydrate_tool_result(conn, raw_plain) == raw_plain
                assert hydrate_tool_result(conn, raw_mention) == raw_mention
                assert hydrate_tool_result_batch(conn, [raw_plain, raw_mention]) == [raw_plain, raw_mention]
                assert len(agent_events_service.list_session_events(conn, session_id="ses_pb")) == 2
                assert len(tool_activity_service.response_steps(conn, session_id="ses_pb", response_ids=(resp.row_id,))) == 2
                assert _settled_result(conn, "ses_pb", "c_mention") is not None
                assert call_instance_result(conn, "ses_pb", resp.context_seq, "c_plain") is not None
            fake_agent = types.SimpleNamespace(_engine=engine)
            assert VibeyAgent._committed_tool_result(fake_agent, ev_mention.row_id) is not None
        finally:
            sqlalchemy_event.remove(engine, "before_cursor_execute", _watch)

        assert blob_queries == []
    finally:
        engine.dispose()
