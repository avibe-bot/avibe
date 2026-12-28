"""Quiet opened/ended lines in a partner's main chat (who opened/ended, Undo vs reopen, per-reader projection)."""
from __future__ import annotations

import json

import pytest

from core.bots import BotService
from storage import messages_service, project_access_service, projects_service
from storage.background import run_update_event_transaction
from storage.models import remote_access_authorizations
from storage.workbench_sessions_service import set_partner_topic_archived
from tests.test_partner_topic_talk import create, send, talk  # noqa: F401
from tests.test_partner_topics import management_http, partner  # noqa: F401
from tests.test_topic_commands import published, speaking, vibe  # noqa: F401
from vibe import ui_server
from vibe.authorization import AuthorizationContext, instance_owner_context


def _seed_paired_people(engine, monkeypatch, *, instance_id="inst_123"):
    monkeypatch.setattr("storage.sender_identity.paired_instance_id", lambda organization_only=False: instance_id)
    with engine.begin() as conn:
        for idx, (sub, email, source) in enumerate(
            (
                ("owner", "owner@example.com", "owner"),
                ("member", "member@example.com", "email"),
                ("mgr-sam", "sam@example.com", "email"),
                ("viewer", "viewer@example.com", "invitation"),
            ),
            start=1,
        ):
            conn.execute(
                remote_access_authorizations.insert().values(
                    id=f"auth_{idx}",
                    instance_id=instance_id,
                    subject=sub,
                    email=email,
                    scope_kind="instance",
                    authorization_state="current",
                    claims_json=json.dumps({"vibe_instance_access_source": source}),
                    created_at=1000 + idx,
                    updated_at=1000 + idx,
                )
            )


def _lifecycle_lines(conn, *, context):
    rows = messages_service.list_session_messages(
        conn, session_id="ses_main", authorization_context=context,
    )["messages"]
    return [r for r in rows if (r.get("metadata") or {}).get("event") in ("topic_opened", "topic_ended")]


@pytest.fixture
def broker_events(monkeypatch):
    """Capture UI-process browser SSE publishes (real is_controller_process() == False)."""
    from core import inbox_events
    from vibe.sse_broker import broker

    events: list[tuple[str, dict]] = []
    monkeypatch.setattr(inbox_events, "is_controller_process", lambda: False)
    monkeypatch.setattr(broker, "publish", lambda event_type, data: events.append((event_type, data)))
    return events


def test_person_plus_topic_emits_opened_line_on_first_words_only_and_not_when_empty(talk, management_http, broker_events):  # noqa: F811
    engine, owner, _ = talk

    # 1. Open empty with + -> NO line in ses_main, and discarding empty leaves NOTHING.
    r_empty = owner("POST", "/api/sessions", payload={"partner": "main", "reuse_empty": True})
    assert r_empty.status_code == 201
    empty_sid = r_empty.get_json()["id"]
    with engine.connect() as conn:
        assert _lifecycle_lines(conn, context=instance_owner_context()) == []
    assert owner("DELETE", f"/api/sessions/{empty_sid}/empty").status_code == 200
    with engine.connect() as conn:
        assert _lifecycle_lines(conn, context=instance_owner_context()) == []

    # 1b. Open empty with +, rename WITHOUT ever sending words, then end -> NO orphan topic_ended line.
    r_renamed_empty = owner("POST", "/api/sessions", payload={"partner": "main", "reuse_empty": True})
    assert r_renamed_empty.status_code == 201
    renamed_empty_sid = r_renamed_empty.get_json()["id"]
    assert owner("PATCH", f"/api/sessions/{renamed_empty_sid}", payload={"title": "Never spoken"}).status_code == 200
    assert owner("DELETE", f"/api/sessions/{renamed_empty_sid}").status_code == 200
    with engine.connect() as conn:
        assert _lifecycle_lines(conn, context=instance_owner_context()) == []

    # 2. Open empty with +, rename title WITHOUT sending words -> STILL no line yet.
    r_topic = owner("POST", "/api/sessions", payload={"partner": "main", "reuse_empty": True})
    assert r_topic.status_code == 201
    sid = r_topic.get_json()["id"]
    assert owner("PATCH", f"/api/sessions/{sid}", payload={"title": "Launch plan"}).status_code == 200
    with engine.connect() as conn:
        assert _lifecycle_lines(conn, context=instance_owner_context()) == []

    # 3. First user words -> emits ONE quiet topic_opened line in ses_main (0 unread, no inbox preview change).
    broker_events.clear()
    send(owner, sid, "First real words", key="k1")
    with engine.connect() as conn:
        lines = _lifecycle_lines(conn, context=instance_owner_context())
        assert len(lines) == 1
        line = lines[0]
        assert line["id"].startswith(messages_service.BOT_PROFILE_ID_PREFIX)
        assert line["metadata"]["event"] == "topic_opened"
        assert line["topic_actor"] == {"kind": "you"}
        assert line["content"]["references"] == [
            {"kind": "session", "session_id": sid, "title": "Launch plan", "openable": True}
        ]
        # Quiet: no unread, never becomes inbox preview, excluded from in-chat find.
        assert messages_service.session_unread_summary(conn, "ses_main")["unread_count"] == 0
        inbox = messages_service.get_inbox_session(conn, "ses_main")
        assert inbox is None or (inbox.get("preview_text") or "") != line["text"]
        assert messages_service.find_in_session(conn, session_id="ses_main", query="Opened")["matches"] == []

    # Live browser SSE broker received message.new without agent_activity or inbox preview.
    assert any(name == "message.new" and data["id"] == line["id"] for name, data in broker_events)
    assert not any(name == "session.activity" and data.get("event") == "agent_activity" for name, data in broker_events)

    # 4. Second message in the same topic emits NO second topic_opened line.
    send(owner, sid, "Second words", key="k2")
    with engine.connect() as conn:
        assert len(_lifecycle_lines(conn, context=instance_owner_context())) == 1

    # 5. Pre-existing topic from before this PR (already has messages, no opened_line_emitted)
    #    must NOT emit a retroactive topic_opened line on its next message.
    legacy_sid = create(owner, "main")
    with engine.begin() as conn:
        messages_service.append(
            conn, scope_id=None, session_id=legacy_sid, platform="avibe",
            author="user", source="web", message_type="user", text="Pre-upgrade words",
        )
    send(owner, legacy_sid, "Follow-up after upgrade", key="k3")
    with engine.connect() as conn:
        assert len(_lifecycle_lines(conn, context=instance_owner_context())) == 1


def test_end_undo_removes_line_while_later_reopen_keeps_it(talk, broker_events):  # noqa: F811
    engine, owner, _ = talk
    sid = create(owner, "main")
    send(owner, sid, "Topic words", key="w1")

    # End via HTTP DELETE (same door as swipe and menu) -> browser broker receives message.new.
    broker_events.clear()
    end1_res = owner("DELETE", f"/api/sessions/{sid}")
    assert end1_res.status_code == 200
    end1_token = end1_res.get_json()["metadata"]["archived"]["token"]
    assert isinstance(end1_token, str) and end1_token
    with engine.connect() as conn:
        lines = _lifecycle_lines(conn, context=instance_owner_context())
        assert [row["metadata"]["event"] for row in lines] == ["topic_opened", "topic_ended"]
        ended_line = lines[1]
        assert ended_line["id"].startswith(messages_service.BOT_PROFILE_ID_PREFIX)
        assert ended_line["topic_actor"] == {"kind": "you"}
        assert ended_line["content"]["references"][0]["session_id"] == sid
        assert messages_service.session_unread_summary(conn, "ses_main")["unread_count"] == 0
        assert messages_service.find_in_session(conn, session_id="ses_main", query="Ended")["matches"] == []
    assert any(name == "message.new" and data["id"] == ended_line["id"] for name, data in broker_events)

    # Ending again while already archived writes NO second ended line.
    assert owner("DELETE", f"/api/sessions/{sid}").status_code == 200
    with engine.connect() as conn:
        assert len(_lifecycle_lines(conn, context=instance_owner_context())) == 2

    # Immediate Undo (POST /restore {"undo": true, "undo_token": end1_token}) deletes the ended line
    # and publishes message.updated with type="notify" & removed=True straight to browser SSE broker
    # so both Managers and Viewers receive the live removal.
    broker_events.clear()
    res_undo = owner("POST", f"/api/sessions/{sid}/restore", payload={"undo": True, "undo_token": end1_token})
    assert res_undo.status_code == 200
    with engine.connect() as conn:
        lines = _lifecycle_lines(conn, context=instance_owner_context())
        assert [row["metadata"]["event"] for row in lines] == ["topic_opened"]
    removal = next(
        data for name, data in broker_events
        if name == "message.updated"
        and data.get("id") == ended_line["id"]
        and data.get("session_id") == "ses_main"
    )
    assert removal["type"] == "notify" and removal["removed"] is True
    viewer_ctx = AuthorizationContext(
        is_remote=True, subject="viewer", email="viewer@example.com",
        instance_role="viewer", instance_access_source="invitation",
    )
    assert ui_server._workbench_event_visible_to_context(
        viewer_ctx, "message.updated", json.dumps({"type": "message.updated", "data": removal}),
    ) is True
    # Regression guard: omitting type='notify' would drop the removal event for Viewers.
    without_type = {k: v for k, v in removal.items() if k != "type"}
    assert ui_server._workbench_event_visible_to_context(
        viewer_ctx, "message.updated", json.dumps({"type": "message.updated", "data": without_type}),
    ) is False

    # End again via direct set_partner_topic_archived inside run_update_event_transaction (#6831 button press door).
    broker_events.clear()
    with run_update_event_transaction(engine) as conn:
        set_partner_topic_archived(conn, sid, True, authorization_context=instance_owner_context())
    with engine.connect() as conn:
        lines = _lifecycle_lines(conn, context=instance_owner_context())
        assert [row["metadata"]["event"] for row in lines] == ["topic_opened", "topic_ended"]
        first_real_end_id = lines[1]["id"]
    assert any(name == "message.new" and data["id"] == first_real_end_id for name, data in broker_events)

    # Brought back later by speaking in the ended topic -> ended line STAYS, no third kind of line.
    send(owner, sid, "Bringing it back by speaking", key="w2")
    with engine.connect() as conn:
        lines = _lifecycle_lines(conn, context=instance_owner_context())
        assert [row["metadata"]["event"] for row in lines] == ["topic_opened", "topic_ended"]
        assert lines[1]["id"] == first_real_end_id

    # End a second time -> stale Undo toast (wrong/old token) must NOT restore or delete the newer ended line;
    # Undo with the matching token removes ONLY the second ended line while the first historical one stays.
    end2_res = owner("DELETE", f"/api/sessions/{sid}")
    assert end2_res.status_code == 200
    end2_token = end2_res.get_json()["metadata"]["archived"]["token"]
    assert end2_token != end1_token
    with engine.connect() as conn:
        lines = _lifecycle_lines(conn, context=instance_owner_context())
        assert [row["metadata"]["event"] for row in lines] == ["topic_opened", "topic_ended", "topic_ended"]
        second_end_id = lines[2]["id"]
        assert second_end_id != first_real_end_id

    broker_events.clear()
    stale_res = owner("POST", f"/api/sessions/{sid}/restore", payload={"undo": True, "undo_token": end1_token})
    assert stale_res.status_code == 200
    assert stale_res.get_json()["session"]["status"] == "archived"
    assert not any(name == "session.activity" and data.get("event") == "restored" for name, data in broker_events)
    with engine.connect() as conn:
        lines = _lifecycle_lines(conn, context=instance_owner_context())
        assert [row["id"] for row in lines][1:] == [first_real_end_id, second_end_id]

    assert owner("POST", f"/api/sessions/{sid}/restore", payload={"undo": True, "undo_token": end2_token}).status_code == 200
    with engine.connect() as conn:
        lines = _lifecycle_lines(conn, context=instance_owner_context())
        assert [row["metadata"]["event"] for row in lines] == ["topic_opened", "topic_ended"]
        assert lines[1]["id"] == first_real_end_id

    # Restoring later WITHOUT undo (e.g. from Archived Chats page) also keeps the ended line.
    assert owner("DELETE", f"/api/sessions/{sid}").status_code == 200
    assert owner("POST", f"/api/sessions/{sid}/restore", payload={}).status_code == 200
    with engine.connect() as conn:
        assert [row["metadata"]["event"] for row in _lifecycle_lines(conn, context=instance_owner_context())] == [
            "topic_opened", "topic_ended", "topic_ended",
        ]


def test_actor_name_is_resolved_per_reader_over_http_and_sse_and_private_topic_is_stripped(
    talk, management_http, broker_events, monkeypatch, tmp_path,  # noqa: F811
):
    engine, owner, _ = talk
    _seed_paired_people(engine, monkeypatch)

    with engine.begin() as conn:
        proj_dir = tmp_path / "shared"
        proj_dir.mkdir()
        proj = projects_service.create_project(conn, str(proj_dir), display_name="Shared")
        project_access_service.apply_project_access_intent(conn, {
            "project_id": proj["id"],
            "mode": "restricted",
            "revision": 1,
            "bindings": [{"principal_kind": "email", "principal_value": "viewer@example.com", "access_role": "viewer"}],
        })

    alex_http = management_http("member")
    alex_ctx = AuthorizationContext(is_remote=True, subject="member", email="alex@example.com", instance_role="member", instance_access_source="email")
    sam_ctx = AuthorizationContext(is_remote=True, subject="mgr-sam", email="sam@example.com", instance_role="member", instance_access_source="email")
    owner_remote_ctx = AuthorizationContext(is_remote=True, subject="owner", email="boss@example.com", instance_role="owner", instance_access_source="owner")
    viewer_ctx = AuthorizationContext(is_remote=True, subject="viewer", email="viewer@example.com", instance_role="viewer", instance_access_source="invitation")

    # Alex opens a ROOT topic (Viewer may NOT open root topics) and sends first words, then Owner ends it locally.
    r_root = alex_http("POST", "/api/sessions", payload={"partner": "main", "reuse_empty": True})
    assert r_root.status_code == 201
    root_sid = r_root.get_json()["id"]
    broker_events.clear()
    send(alex_http, root_sid, "Alex secret root words", key="a1")
    live_opened = next(data for name, data in broker_events if name == "message.new" and (data.get("metadata") or {}).get("event") == "topic_opened")

    broker_events.clear()
    assert owner("DELETE", f"/api/sessions/{root_sid}").status_code == 200
    live_ended = next(data for name, data in broker_events if name == "message.new" and (data.get("metadata") or {}).get("event") == "topic_ended")

    # HTTP reads: "you" is decided per reader, never stored; other managers see display names; Viewer gets no topic ref!
    with engine.connect() as conn:
        for ctx, exp_open, exp_end, viewer_stripped in (
            (alex_ctx, {"kind": "you"}, {"kind": "person", "name": "owner"}, False),
            (sam_ctx, {"kind": "person", "name": "member"}, {"kind": "person", "name": "owner"}, False),
            (instance_owner_context(), {"kind": "person", "name": "member"}, {"kind": "you"}, False),
            (owner_remote_ctx, {"kind": "person", "name": "member"}, {"kind": "you"}, False),
            (viewer_ctx, {"kind": "person", "name": "member"}, {"kind": "person", "name": "owner"}, True),
        ):
            lines = _lifecycle_lines(conn, context=ctx)
            assert len(lines) == 2
            assert lines[0]["topic_actor"] == exp_open
            assert lines[1]["topic_actor"] == exp_end
            if viewer_stripped:
                assert lines[0]["content"]["references"] == []
                assert lines[1]["content"]["references"] == []
                assert root_sid not in json.dumps(lines)
            else:
                assert lines[0]["content"]["references"][0]["openable"] is True
                assert lines[1]["content"]["references"][0]["openable"] is True

    # Live SSE projection: same raw event projects per subscriber!
    for raw_evt, checks in (
        (live_opened, ((alex_ctx, {"kind": "you"}, False), (sam_ctx, {"kind": "person", "name": "member"}, False), (viewer_ctx, {"kind": "person", "name": "member"}, True))),
        (live_ended, ((instance_owner_context(), {"kind": "you"}, False), (owner_remote_ctx, {"kind": "you"}, False), (alex_ctx, {"kind": "person", "name": "owner"}, False), (viewer_ctx, {"kind": "person", "name": "owner"}, True))),
    ):
        frame_in = json.dumps({"type": "message.new", "data": raw_evt})
        for ctx, expected_actor, stripped in checks:
            out = ui_server._workbench_payload_for_delivery(ctx, "message.new", frame_in)
            assert out is not None
            data = json.loads(out)["data"]
            assert data["topic_actor"] == expected_actor
            if stripped:
                assert data["content"]["references"] == []
                assert root_sid not in out
            else:
                assert data["content"]["references"][0]["openable"] is True

    # Topic inside Shared project IS openable for Viewer (both opened and ended lines link to it).
    r_shared = alex_http("POST", "/api/sessions", payload={"partner": "main", "project_id": proj["id"], "reuse_empty": True})
    assert r_shared.status_code == 201
    shared_sid = r_shared.get_json()["id"]
    send(alex_http, shared_sid, "Shared project words", key="s1")
    with engine.connect() as conn:
        viewer_lines = _lifecycle_lines(conn, context=viewer_ctx)
        shared_line = next(l for l in viewer_lines if any(r.get("session_id") == shared_sid for r in l["content"]["references"]))
        assert shared_line["content"]["references"][0]["openable"] is True
        assert shared_line["topic_actor"] == {"kind": "person", "name": "member"}


@pytest.mark.asyncio
async def test_partner_opened_and_legacy_lines_and_ordinary_session_has_none(talk, vibe, speaking, tmp_path):  # noqa: F811
    engine, owner, _ = talk

    # Partner opens topic via `vibe topic new` -> actor is live partner name (updates when renamed).
    said = await vibe("topic", "new", "--title", "Design review", words="First partner words")
    assert "Design review" in said
    with engine.connect() as conn:
        partner_line = [
            l for l in _lifecycle_lines(conn, context=instance_owner_context())
            if l["metadata"]["event"] == "topic_opened" and l["metadata"].get("actor_kind") == "partner"
        ][-1]
        assert partner_line["topic_actor"]["kind"] == "partner"
        assert partner_line["topic_actor"]["handle"] == "main"

    with BotService() as bots:
        bots.update_bot("main", display_name="产品伙伴")
    with engine.connect() as conn:
        renamed_line = messages_service.get_message(conn, partner_line["id"], authorization_context=instance_owner_context())
        assert renamed_line["topic_actor"] == {"kind": "partner", "handle": "main", "name": "产品伙伴"}

    # Legacy pre-PR topic_opened line (no actor_kind) keeps no topic_actor.
    with engine.begin() as conn:
        legacy = messages_service.append(
            conn, scope_id=None, session_id="ses_main", platform="avibe", author="system", message_type="notify",
            text="Opened a new topic", content={"references": []}, read_on_insert=True,
            metadata={"event": messages_service.TOPIC_OPENED_EVENT},
        )
    with engine.connect() as conn:
        loaded_legacy = messages_service.get_message(conn, legacy["id"], authorization_context=instance_owner_context())
        assert "topic_actor" not in loaded_legacy

    # Ordinary session has no main chat beside itself -> creating/messaging/archiving emits NO lifecycle line.
    with engine.connect() as conn:
        before_count = len(_lifecycle_lines(conn, context=instance_owner_context()))
    proj_dir = tmp_path / "ord"
    proj_dir.mkdir()
    with engine.begin() as conn:
        pid = projects_service.create_project(conn, str(proj_dir), display_name="Ord")["id"]
    ord_sid = owner("POST", "/api/sessions", payload={"project_id": pid, "title": "Ordinary"}).get_json()["id"]
    send(owner, ord_sid, "Ordinary hello", key="o1")
    with engine.connect() as conn:
        assert len(_lifecycle_lines(conn, context=instance_owner_context())) == before_count


def test_emit_person_topic_opened_line_queries_stay_indexed_with_historical_deliveries(talk):  # noqa: F811
    """First-message check must stay index-bounded even with thousands of historical partner deliveries."""
    from sqlalchemy import select, text
    from storage.models import (
        DELIVERY_SESSION_ORDER_PREDICATE,
        message_deliveries,
        messages as messages_table,
        session_turns,
    )
    from storage.workbench_sessions_service import emit_person_topic_opened_line

    engine, owner, _ = talk
    sid = owner("POST", "/api/sessions", payload={"partner": "main", "reuse_empty": True}).get_json()["id"]
    sid_inflight = owner("POST", "/api/sessions", payload={"partner": "main"}).get_json()["id"]

    with engine.begin() as conn:
        conn.exec_driver_sql("PRAGMA foreign_keys = OFF")
        rows = [
            (
                f"dlv_hist_{i}",
                "ses_main",
                f"ses_other_{i % 20}",
                "p1",
                "accepted",
                f"msg_hist_{i}",
                f"turn_hist_{i}",
                "initial",
                0,
                "a" * 64,
                "b" * 64,
                "2026-12-28T00:00:00Z",
                "2026-12-28T00:00:00Z",
                "2026-12-28T00:00:00Z",
            )
            for i in range(5_000)
        ]
        conn.exec_driver_sql(
            "INSERT INTO message_deliveries (id, session_id, room_id, priority, state, message_id, turn_id, "
            "turn_role, turn_position, snapshot_sha256, dispatch_sha256, submitted_at, materialized_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            rows,
        )
        conn.exec_driver_sql("ANALYZE")

        queries = [
            (
                "ix_messages_session_created",
                select(1).select_from(messages_table).where(messages_table.c.session_id == sid).limit(1),
            ),
            (
                "ix_message_deliveries_session_order",
                select(1)
                .select_from(message_deliveries)
                .where(
                    message_deliveries.c.session_id == "ses_main",
                    text(DELIVERY_SESSION_ORDER_PREDICATE),
                    message_deliveries.c.room_id == sid,
                )
                .order_by(message_deliveries.c.submitted_at, message_deliveries.c.id)
                .limit(1),
            ),
            (
                "uq_session_turns_waiting_successor",
                select(1)
                .select_from(
                    session_turns.join(
                        message_deliveries,
                        message_deliveries.c.id == session_turns.c.initial_delivery_id,
                    )
                )
                .where(
                    session_turns.c.session_id == "ses_main",
                    text("session_turns.state = 'waiting'"),
                    message_deliveries.c.room_id == sid,
                )
                .limit(1),
            ),
        ]
        for expected_index, stmt in queries:
            compiled = stmt.compile(dialect=engine.dialect, compile_kwargs={"literal_binds": True})
            details = [row[-1] for row in conn.exec_driver_sql(f"EXPLAIN QUERY PLAN {compiled}").fetchall()]
            assert all("SCAN " not in d and "USE TEMP B-TREE" not in d for d in details), details
            assert any(expected_index in d for d in details), (expected_index, details)

        # Unrelated historical deliveries never block emitting the first-words opened line.
        emitted = emit_person_topic_opened_line(conn, sid, authorization_context=instance_owner_context())
        assert emitted is not None and emitted["metadata"]["event"] == messages_service.TOPIC_OPENED_EVENT

        # An in-flight queued delivery for a pre-existing topic suppresses duplicate emission.
        conn.exec_driver_sql(
            "INSERT INTO message_deliveries (id, session_id, room_id, priority, state, snapshot_sha256, "
            "dispatch_sha256, submitted_at, updated_at) VALUES (?, ?, ?, 'p1', 'queued', ?, ?, "
            "'2026-12-28T00:00:00Z', '2026-12-28T00:00:00Z')",
            ("dlv_live_1", "ses_main", sid_inflight, "a" * 64, "b" * 64),
        )
        assert emit_person_topic_opened_line(conn, sid_inflight, authorization_context=instance_owner_context()) is None


@pytest.mark.asyncio
async def test_partner_cli_archive_publishes_ended_line_live(talk, vibe, speaking, published):  # noqa: F811
    engine, owner, _ = talk
    await vibe("topic", "new", "--title", "CLI end", words="Opening words")
    with engine.connect() as conn:
        opened = [
            l for l in _lifecycle_lines(conn, context=instance_owner_context())
            if l["metadata"]["event"] == "topic_opened"
        ][-1]
    sid = opened["content"]["references"][0]["session_id"]

    published.clear()
    await vibe("topic", "archive", sid)
    ended_events = [
        payload for kind, payload in published
        if kind == "message.new"
        and payload.get("session_id") == "ses_main"
        and (payload.get("metadata") or {}).get("event") == "topic_ended"
    ]
    assert len(ended_events) == 1
    assert ended_events[0]["metadata"]["actor_kind"] == "partner"
    assert ended_events[0]["content"]["references"][0]["session_id"] == sid


@pytest.mark.asyncio
async def test_restore_point_keeps_quiet_topic_lifecycle_lines_and_reports_zero_removed(talk, monkeypatch):  # noqa: F811
    from types import SimpleNamespace
    from core.handlers import restore_points as handler
    from storage import context_visibility, restore_points

    engine, owner, wakes = talk
    with engine.begin() as conn:
        restore_points.set_enabled(conn, True)
        point = restore_points.save(conn, "ses_main", handler.capture(conn, "ses_main"), kind="manual", label=None)

    sid = owner("POST", "/api/sessions", payload={"partner": "main", "reuse_empty": True}).get_json()["id"]
    send(owner, sid, "Topic opened after point", key="rp1")

    with engine.connect() as conn:
        preview = handler._read(conn, "ses_main", point, None)
    assert preview["messages_removed"] == 0

    async def fenced(manager, adapter, target_sid, operation, **_):
        return operation()

    monkeypatch.setattr(handler, "_fenced", fenced)
    manager = SimpleNamespace(_sqlite_engine=lambda: engine, controller=None)
    await handler._return_to_point(manager, "ses_main", point, save_present=True, language="en")

    with engine.connect() as conn:
        after_lines = _lifecycle_lines(conn, context=instance_owner_context())
        opened = [
            l for l in after_lines
            if l["metadata"]["event"] == "topic_opened"
            and any(r.get("session_id") == sid for r in l["content"]["references"])
        ]
        assert len(opened) == 1
        with context_visibility.scope(conn, "ses_main") as mask:
            assert mask is not None
            assert mask.message("ses_main", opened[0]["id"], None, context=False) is True
            assert mask.message("ses_main", opened[0]["id"], None, context=True) is False


def test_activity_fallback_anchor_skips_long_bot_profile_notice_tail_in_bounded_queries(talk):  # noqa: F811
    """1,000 quiet bot-profile lifecycle notices after the last dialogue row must stay O(1) SQL queries."""
    from sqlalchemy import event
    from storage import messages_service as ms

    engine, _, _ = talk
    with engine.begin() as conn:
        spoken = ms.append(
            conn, scope_id=None, session_id="ses_main", platform="avibe",
            author="user", source="web", message_type="user", text="Last real dialogue line",
        )
        # Seed 1,000 quiet bot-profile lifecycle notices strictly newer than ``spoken``.
        rows = [
            (
                f"{ms.BOT_PROFILE_ID_PREFIX}msg_tail_{i:04d}",
                None,
                "ses_main",
                "avibe",
                "system",
                None,
                "notify",
                "Opened a new topic",
                json.dumps({"references": []}),
                json.dumps({"event": ms.TOPIC_OPENED_EVENT, "actor_kind": "person"}),
                f"2026-12-28T23:{i // 60:02d}:{i % 60:02d}Z",
                f"2026-12-28T23:{i // 60:02d}:{i % 60:02d}Z",
                f"2026-12-28T23:{i // 60:02d}:{i % 60:02d}Z",
            )
            for i in range(1_000)
        ]
        conn.exec_driver_sql(
            "INSERT INTO messages (id, scope_id, session_id, platform, author, source, type, content_text, "
            "content_json, metadata_json, created_at, updated_at, read_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            rows,
        )

    queries: list[str] = []

    def _count(conn, cursor, statement, parameters, context, executemany):
        queries.append(statement)

    event.listen(engine, "before_cursor_execute", _count)
    try:
        with engine.connect() as conn:
            found = ms.activity_rows(
                conn,
                "ses_main",
                ms.TRANSCRIPT_TYPES,
                1,
                None,
                projection=lambda table: ms.select(table.c.id),
                topics=False,
            )
    finally:
        event.remove(engine, "before_cursor_execute", _count)

    assert [row["id"] for row in found] == [spoken["id"]]
    # Before pushing bot-profile exclusion into _history_keys, 1,000 notices took >2,000 SQL queries.
    assert len(queries) <= 5, f"expected O(1) SQL queries, ran {len(queries)}"
