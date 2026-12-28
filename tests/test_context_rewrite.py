"""Owner context reads must be narrower than request export and never dispatch.

A wire or point test cannot detect public part indexing into thinking, search
leaks, ordering by result commit time, stale paging, or charging a cached prefix.
"""
from __future__ import annotations

import asyncio
from dataclasses import replace
import json
from unittest.mock import AsyncMock

import httpx
import pytest

from config import paths
from core.agent_core.harness.context import compaction_payload, memo_item
from core.agent_core.harness.projection import context_view
from core.agent_core.messages import ImageBlock, ThinkingBlock, ToolCallBlock, ToolResultMessage, UserMessage, text
from core.handlers import context_rewrite as api, restore_points as points_api
from core.handlers.model_hub.pricing import PRICE_OVERRIDE_FILENAME
from modules.agents.vibey.context_edit import conversation, plan
from storage import context_rewrite as store, restore_points
from storage.agent_transcript import SQLiteTranscriptStore
from storage.context_versions import PointError
from storage.models import agent_sessions
from tests.agent_core.fakes import assistant
from tests.test_restore_points import _capture, _input, _save
from tests.test_session_request_preview import commit_input, preview_host, deny_effects  # noqa: F401
from tests.test_source_filter_log import _client
from tests.test_vibey_agent import _owner_settled, engine, session  # noqa: F401
from vibe import internal_client

SETTING = "/api/settings/experimental/context-rewrite"


@pytest.fixture
def editor(preview_host, engine, session):
    preview_host.controller.session_turns._engine = engine
    with engine.begin() as conn:
        store.set_enabled(conn, True)
    return preview_host


async def request(host, sid, action="list", **payload):
    return await api.handle(host.controller.session_turns, {
        "caller": {"kind": "local"}, "session_id": sid, "action": action, "payload": payload, "language": "en",
    })


@pytest.mark.parametrize("role", ["viewer", "member", "owner"])
def test_owner_only_web_and_ipc_default_off(preview_host, session, engine, tmp_path, monkeypatch, role):
    client, options = _client(tmp_path, role)
    base = f"/api/sessions/{session}/context-rewrite/"
    routes = [base + action for action in ("list", "detail", "preview-edit", "save")]
    ipc = AsyncMock(side_effect=AssertionError("must not contact the controller"))
    monkeypatch.setattr(internal_client, "context_rewrite", ipc)
    if role == "viewer":
        for method, path in [(client.get, SETTING), (client.put, SETTING), *((client.post, route) for route in routes)]:
            denied = method(path, **options)
            assert denied.status_code == 403 and denied.get_json() == {
                "ok": False, "error": "instance_access_forbidden", "required_role": "member",
                "code": "not_owner", "message": "Only the instance owner can do this.",
            }
        boot = client.get(f"/api/sessions/{session}/bootstrap", **options).get_json()
        assert "context_rewrite" not in boot
        ipc.assert_not_called()
        return
    assert client.get(SETTING, **options).get_json() == {"enabled": False}
    assert client.get(f"/api/sessions/{session}/bootstrap", **options).get_json()["context_rewrite"] == {
        "enabled": False,
    }
    assert client.put(SETTING, json={"enabled": 1}, **options).status_code == 400
    for route in routes:
        refused = client.post(route, json={}, **options)
        assert refused.status_code == 409 and refused.get_json() == {
            "ok": False, "code": "feature_off", "switch": "context-rewrite",
            "message": "Context rewrite is off. It is turned on in Settings › Experimental › Context rewrite. "
                       "Do not turn it on unless the user asked.",
        }
    ipc.assert_not_called()
    assert client.put(SETTING, json={"enabled": True}, **options).get_json() == {"enabled": True}
    assert client.get(f"/api/sessions/{session}/bootstrap", **options).get_json()["context_rewrite"] == {
        "enabled": True,
    }
    preview_host.controller.session_turns._engine = engine

    async def send(data):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=preview_host.app), base_url="http://test") as remote:
            return (await remote.post("/internal/context-rewrite", json=data)).json()

    monkeypatch.setattr(internal_client, "context_rewrite", send)
    assert asyncio.run(send({}))["code"] == "not_owner"
    monkeypatch.setattr(points_api, "RESTORE_POINT_RETURN_ENABLED", True)
    response = client.post(routes[0], json={"limit": 1}, **options)
    assert response.status_code == 200, response.get_json()
    assert "no-store" in response.headers["Cache-Control"]
    item = response.get_json()["blocks"][0]
    assert item["id"] == "agent-identity" and item["locked"] and "text" not in item
    assert client.post(routes[1], json={"id": item["id"]}, **options).get_json()["text"].startswith(item["preview"])
    body = {"changes": [{"op": "delete", "id": item["id"]}]}
    assert client.post(routes[2], json=body, **options).get_json()["code"] == "locked_block"
    assert response.get_json()["save_enabled"] is False
    assert client.post(routes[3], json=body, **options).get_json()["code"] == "invalid_payload"
    build = AsyncMock(side_effect=AssertionError("save without restore points must not assemble a prompt"))
    monkeypatch.setattr(preview_host.harness.agent, "list_system_blocks", build)
    proposal = {"base_head": response.get_json()["base_head"],
                "changes": [{"op": "insert", "before": None, "role": "user", "text": "new"}]}
    refused = client.post(routes[3], json=proposal, **options)
    assert refused.status_code == 409 and refused.get_json() == {
        "ok": False, "code": "needs_restore_points", "switch": "restore-points",
        "message": "Saving a rewrite needs Restore points on (Settings › Experimental › Restore points): "
                   "it saves one first.",
    }
    build.assert_not_called()
    with monkeypatch.context() as dormant:
        dormant.setattr(api, "CONTEXT_EDIT_ENABLED", False)
        assert client.post(routes[3], json=body, **options).get_json()["code"] == "feature_off"
    assert client.put(SETTING, json={"enabled": False}, **options).get_json() == {"enabled": False}
    assert asyncio.run(request(preview_host, session))["code"] == "feature_off"


@pytest.mark.parametrize("family,action", [("context-rewrite", "save"), ("restore-points", "return")])
def test_editor_web_refusals_from_controller(engine, session, tmp_path, monkeypatch, family, action):
    client, options = _client(tmp_path, "owner")
    assert client.put(f"/api/settings/experimental/{family}", json={"enabled": True}, **options).status_code == 200
    ipc = AsyncMock()
    monkeypatch.setattr(internal_client, family.replace("-", "_"), ipc)
    for code, status, fields in [
        ("busy", 409, {"message": "This conversation is running a Turn. Edits wait until it is idle; "
                                  "you cannot change the conversation you are running in."}),
        ("stale_head", 409, {"message": "The conversation changed since you listed it. List it again and redo the change."}),
        ("not_owner", 403, {"message": "Only the instance owner can do this."}),
        ("not_found", 404, {}),
    ]:
        ipc.return_value = {"ok": False, "code": code, "message": "private controller detail"}
        response = client.post(f"/api/sessions/{session}/{family}/{action}", json={}, **options)
        assert response.status_code == status and response.get_json() == {"ok": False, "code": code, **fields}


async def test_detached_public_order_private_search_and_parallel_pair(editor, engine, session, monkeypatch):
    transcript = SQLiteTranscriptStore(engine)
    mid = _input(engine, session, "user")
    await transcript.consume_input(session, mid, UserMessage((text("user"), ImageBlock("image/png", "PRIVATE-token"))))
    hidden = await transcript.append_response(session, replace(assistant(), content=(ThinkingBlock("PRIVATE-idea"),)), final=False)
    calls = (ToolCallBlock("PRIVATE-a", "read", {"path": "file"}, "PRIVATE-native", "PRIVATE-signature"),
             ToolCallBlock("PRIVATE-b", "echo"))
    response = replace(assistant("", calls=calls), content=(ThinkingBlock("PRIVATE-thought", "PRIVATE-proof"),
                       text("checking"), ThinkingBlock("", "PRIVATE-redacted", redacted=True), *calls))
    reply = await transcript.append_response(session, response, final=False)
    last = await transcript.append_tool_result(session, ToolResultMessage("PRIVATE-b", "echo", (text("PRIVATE-old"),)),
                                               details={"private": "PRIVATE-details"})
    assert (await request(editor, session))["code"] == "busy"
    await transcript.append_tool_result(session, ToolResultMessage("PRIVATE-a", "read", (text("a" * 200 + "Néédle"),)), details={})
    await transcript.append_payload(session, "context_edit", {"version": 1, "target_event_id": last.row_id,
                                    "replacement": {"text": "new"}, "reason": "fit_tool_result"})
    await transcript.append_payload(session, "agent_state", {"version": 1, "state": {"hook": "PRIVATE-state"}})
    _input(engine, session, "PRIVATE-queue")
    remove = deny_effects(editor, monkeypatch)
    try:
        page = await request(editor, session)
        assert page["ok"], page
        assert page["version_id"] is None and not page["restore_points_enabled"]
        assert [(b["kind"], b["id"]) for b in page["blocks"] if b["kind"] != "system"] == [("user", mid), ("tool", reply.row_id)]
        assert "PRIVATE-" not in json.dumps(page)
        assert (await request(editor, session, query="PRIVATE-"))["count"] == 0
        assert (await request(editor, session, "detail", id=hidden.row_id))["code"] == "not_found"
        assert (await request(editor, session, "detail", id=last.row_id))["code"] == "not_found"
        found = await request(editor, session, query="néÉdle", base_head=page["base_head"])
        assert found["count"] == 1 and found["blocks"][0]["id"] == reply.row_id
        assert len(found["blocks"][0]["preview"]) == 160
        for key in (mid, reply.row_id):
            detail = await request(editor, session, "detail", id=key)
            assert "PRIVATE-" not in json.dumps(detail)
        parts = detail["parts"]
        assert [p["type"] for p in parts] == ["text", "call", "call", "text", "result_end", "text", "result_end"]
        assert parts[1]["arguments"] == {"path": "file"} and parts[3]["text"].endswith("Néédle") and parts[5]["text"] == "new"
        second = await request(editor, session, offset=1, limit=2)
        assert second["next_offset"] == 3 and second["blocks"] == page["blocks"][1:3]
        for part in (0, 3, 5):
            change = {"op": "replace", "id": reply.row_id, "part": part, "text": "revised"}
            result = await request(editor, session, "preview-edit", changes=[change])
            assert result["ok"] and result["tokens"] > 0
            assert ("assistant_reasoning_dropped" in {w["code"] for w in result["warnings"]}) == (part == 0)
        assert not editor.harness.provider.requests and not editor.harness.agent._runtimes
        assert editor.harness.agent.prompt_snapshots.load(session) is None
    finally:
        remove()
    await transcript.append_response(session, assistant("next"), final=True)
    assert (await request(editor, session, base_head=page["base_head"]))["code"] == "stale_head"


async def test_system_rows_are_sources_not_edit_targets(editor, session, tmp_path):
    global_path = paths.get_vibe_remote_dir() / "AGENTS.md"
    global_path.write_text("global rules")
    global_key = "file:" + str(global_path)
    path = tmp_path / "AGENTS.md"
    path.write_text("active rules")
    key = "file:" + str(path)
    page = await request(editor, session)
    assert page["ok"] and "overrides" not in page
    rows = {row["id"]: row for row in page["blocks"]}
    assert all(row["locked"] and not row["editable"] and row["kind"] == "system" for row in rows.values())
    assert rows["agent-identity"]["origin"] == "builtin" and rows["agent-identity"]["source_kind"] is None
    assert rows[global_key]["origin"] == "person" and rows[global_key]["source_kind"] == "instruction_file"
    assert rows[global_key].get("global_file") is True
    assert rows[key]["origin"] == "person" and rows[key]["source_kind"] == "instruction_file"
    assert not rows[key].get("global_file")
    assert rows[key]["source_path"] == str(path)
    assert rows["agent-instructions"]["source_kind"] == "agent_instructions"
    assert (await request(editor, session, query=str(path)))["blocks"] == [rows[key]]
    detail = await request(editor, session, "detail", id=key)
    assert "active rules" in detail["text"] and "edit_text" not in detail
    insert = {"op": "insert", "role": "assistant", "text": "first", "before": None}
    for change in ({"id": key, "op": "replace", "text": "new"}, {"id": key, "op": "delete"},
                   {"id": key, "op": "clear"}, {"id": key, "op": "remove"}, {**insert, "before": key},
                   {"id": "agent-instructions", "op": "replace", "part": 0, "text": "new"}):
        refused = await request(editor, session, "preview-edit", changes=[change])
        assert refused == {"ok": False, "code": "locked_block"}
    assert (await request(editor, session, "preview-edit", changes=[insert]))["code"] == "invalid_change"
    assert (await request(editor, session, "preview-edit", changes=[{**insert, "role": "user"}]))["ok"]


async def test_failed_responses_are_not_replayed_or_charged(editor, session, engine):
    # The raw projection retains failed attempts, but no provider replays them.
    # These must neither be editable nor interfere with the first-user rule.
    transcript = SQLiteTranscriptStore(engine)
    first = _input(engine, session, "first")
    await transcript.consume_input(session, first, UserMessage((text("first"),)))
    await transcript.append_response(session, assistant("", stop_reason="error"), final=False)
    failed = await transcript.append_response(session, assistant("partial", stop_reason="aborted"), final=False)
    last = _input(engine, session, "last")
    await transcript.consume_input(session, last, UserMessage((text("last"),)))
    assert (await request(editor, session, "detail", id=failed.row_id))["code"] == "not_found"
    result = await request(editor, session, "preview-edit", changes=[{"op": "delete", "id": first}])
    assert result["ok"] and result["tokens"] == 1
    assert (await request(editor, session, "preview-edit", changes=[
        {"op": "delete", "id": first}, {"op": "delete", "id": last},
    ]))["code"] == "invalid_change"


async def test_preview_cost_evaluates_edited_suffix_and_full_request_tier(editor, session, engine, tmp_path):
    transcript = SQLiteTranscriptStore(engine)
    mid = _input(engine, session, "hello")
    await transcript.consume_input(session, mid, UserMessage((text("hello"),)))
    aid = (await transcript.append_response(session, assistant("ending"), final=True)).row_id
    (paths.get_state_dir() / PRICE_OVERRIDE_FILENAME).write_text(json.dumps({"models": {
        "menu-alias": {"input": 5, "output": 4, "cache_read": 1},
    }}))
    path = tmp_path / "AGENTS.md"
    path.write_text("source")
    key = "file:" + str(path)
    base = (await request(editor, session))["base_head"]

    async def check(*changes):
        return await request(editor, session, "preview-edit", changes=list(changes), base_head=base)

    first = {"op": "replace", "id": mid, "part": 0, "text": "界界"}
    last = {"op": "replace", "id": aid, "part": 0, "text": "end"}
    new = {"op": "insert", "role": "user", "before": mid, "text": "start"}
    assert (await check(last))["tokens"] == 1
    assert (await check(last, first))["tokens"] == 3
    assert (await check(first, last))["cost_usd"] == pytest.approx(12 / 1_000_000)
    # One changed token, but the whole request exceeds the tier. The higher
    # tier has no listed cache rate, so the full input price is the estimate.
    (paths.get_state_dir() / PRICE_OVERRIDE_FILENAME).write_text(json.dumps({"models": {
        "menu-alias": {"input": 5, "output": 4, "cache_read": 1, "tiers": [
            {"input": 9, "output": 4, "tier": {"type": "context", "size": 1000}},
        ]},
    }}))
    assert (await check(last))["cost_usd"] == pytest.approx(9 / 1_000_000)
    assert (await check({"op": "delete", "id": aid}))["tokens"] == 0
    assert (await check(new))["warnings"] == [{"code": "adjacent_role", "index": 1, "role": "user"}]
    assert (await check({**new, "before": aid}))["tokens"] == 4
    assert (await check({**new, "before": None}))["tokens"] == 2
    system = {"op": "replace", "id": key, "text": "Session only"}
    assert (await check(first, system))["code"] == "locked_block"
    assert path.read_text() == "source"
    path.write_text("new source")
    with engine.begin() as conn:
        restore_points.set_enabled(conn, True)
    assert (await check(last))["code"] == "stale_head"
    assert (await request(editor, session))["restore_points_enabled"]


async def test_unit_validation_memo_and_opaque_preservation(editor, session, engine):
    transcript = SQLiteTranscriptStore(engine)
    mid = _input(engine, session, "pinned")
    await transcript.consume_input(session, mid, UserMessage((text("pinned"), ImageBlock("image/png", "media"))))
    calls = (ToolCallBlock("a", "read", {"path": "immutable"}, "native", "signature"),)
    assistant_row = replace(assistant("", calls=calls), content=(ThinkingBlock("hidden", "proof"), text("checking"), *calls))
    aid = (await transcript.append_response(session, assistant_row, final=False)).row_id
    rid = (await transcript.append_tool_result(session, ToolResultMessage("a", "read", (text("result"),)), details={})).row_id
    checkpoint = compaction_payload(context_view(await transcript.load(session)), 1, mode="normal", reason="threshold",
                                    checkpoint="summary", state=["environment"], earlier_record=None, tokens_before=4000,
                                    threshold=1000, window=32000, summarizer=None, usage=None, mind="mind",
                                    memo=[memo_item(1, "pinned")], turn_inputs=[1])
    memo = (await transcript.append_payload(session, "compaction", checkpoint)).row_id
    page = await request(editor, session)
    assert [b["id"] for b in page["blocks"][-3:]] == [mid, memo, aid]
    system = await editor.harness.agent.list_system_blocks(session, language="en")
    history = conversation(context_view(await transcript.load(session)))
    edit = {"op": "replace", "id": aid, "part": 0, "text": "revised"}
    insert = {"op": "insert", "before": mid, "role": "assistant", "text": "new"}
    delete = {"op": "delete", "id": aid}
    for batch in ([], [insert], [{**insert, "before": rid}], [{**insert, "role": "tool_result"}],
                  [{**edit, "part": True}], [{**edit, "part": 1}], [{**edit, "part": -1}], [{**edit, "id": rid}],
                  [{**edit, "id": mid, "part": 1}], [{**edit, "id": memo, "part": 1}], [{**edit, "text": " "}],
                  [{**edit, "id": "file:/not/discovered"}], [{**edit, "signature": "fake"}], [edit, edit],
                  [edit, delete], [delete, edit], [delete, delete], [{**delete, "id": rid}],
                  [{**delete, "id": mid}, {**delete, "id": memo}], [{**delete, "id": "agent-identity"}]):
        with pytest.raises(PointError, match="invalid_change|locked_block"):
            plan(system, history, batch)
    proposed = plan(system, history, [{**edit, "id": mid}, {**edit, "id": memo}, {**edit, "part": 2}])
    user, summary, pair = proposed.conversation
    assert user.messages[0].content == (text("revised"), ImageBlock("image/png", "media"))
    assert summary.messages[0].content == (text("revised"), text("environment"))
    assert pair.messages[0].content == assistant_row.content and pair.messages[1].content == (text("revised"),)
    assert plan(system, history, [edit]).conversation[-1].messages[0].content == (text("revised"), *calls)
    assert plan(system, history, [delete]).conversation == history[:2]
    assert history[-1].messages[1].content == (text("result"),)


async def test_native_declaration_budget_and_leading_private_message(editor, session):
    # Snapshot JSON stores include as an array; the native provider route wants
    # a tuple. The read path must not disable previews on native search models.
    from modules.agents.vibey.context_edit import Block

    system = await editor.harness.agent.list_system_blocks(session)
    tools = system.selected.tools
    native = {tools[0].name: {"mode": "native", "include": ["sources"], "declaration": {"type": "web_search"}}}
    system = replace(system, selected=replace(system.selected, hosted=native))
    start = Block("start", "user", (UserMessage((text("old"),)),))
    hidden = Block("hidden", "assistant", (replace(assistant(), content=(ThinkingBlock("hidden"),)),))
    end = Block("end", "user", (UserMessage((text("end"),)),))
    assert plan(system, [start], [{"op": "insert", "role": "assistant", "text": "done", "before": None}]).tokens == 1
    with pytest.raises(PointError, match="invalid_change"):
        plan(system, [start, hidden, end], [{"op": "delete", "id": start.id}])


async def test_returned_context_only_and_attachment_protection(editor, session, engine):
    # Querying messages by Session instead of projecting would admit the abandoned
    # suffix. An edit to the remaining user text must preserve its file descriptor.
    from storage.context_return import switch

    await commit_input(editor)
    _owner_settled(engine, editor.request)
    transcript = SQLiteTranscriptStore(engine)
    suffix = "\n\n[User Attachments]\n- File: /fixture/doc (text/plain)"
    mid = _input(engine, session, "body")
    await transcript.consume_input(session, mid, UserMessage((text("body" + suffix),)))
    with engine.begin() as conn:
        restore_points.set_enabled(conn, True)
    version = _capture(engine, session)
    point = _save(engine, session, version=version)
    other = await transcript.append_response(session, assistant("abandoned fixture"), final=True)
    switch(engine, session, point, save_present=False)
    page = await request(editor, session, query="abandoned fixture")
    assert page["version_id"] == version.id and page["count"] == 0
    assert (await request(editor, session, "detail", id=other.row_id))["code"] == "not_found"
    change = {"op": "replace", "id": other.row_id, "part": 0, "text": "revised"}
    assert (await request(editor, session, "preview-edit", changes=[change]))["code"] == "invalid_change"
    detail = await request(editor, session, "detail", id=mid)
    assert detail["parts"][0]["edit_text"] == "body"
    system = await editor.harness.agent.list_system_blocks(session)
    history = conversation(context_view(await transcript.load(session)))
    revision = plan(system, history, [{**change, "id": mid}])
    assert revision.conversation[-1].messages[0].content == (text("revised" + suffix),)


async def test_invalid_head_and_archived_target_refused_before_assembly(editor, engine, session, monkeypatch):
    # Neither a malformed request nor an archived Session should read sources.
    build = AsyncMock(side_effect=AssertionError("unexpected prompt assembly"))
    monkeypatch.setattr(editor.harness.agent, "list_system_blocks", build)
    with engine.begin() as conn:
        conn.execute(agent_sessions.update().where(agent_sessions.c.id == session).values(status="archived"))
    assert (await request(editor, session))["code"] == "archived"
    for base in (None, 1, "", []):
        assert (await request(editor, session, base_head=base))["code"] == "invalid_payload"
    build.assert_not_called()


async def test_target_and_snapshot_race(editor, engine, session, monkeypatch):
    agent = editor.harness.agent
    original = agent.list_system_blocks

    async def race(*args, **kw):
        system = await original(*args, **kw)
        await SQLiteTranscriptStore(engine).consume_input(session, _input(engine, session, "race"), UserMessage((text("race"),)))
        return system

    monkeypatch.setattr(agent, "list_system_blocks", race)
    assert (await request(editor, session))["code"] == "stale_head"
    with engine.begin() as conn:
        conn.execute(agent_sessions.update().where(agent_sessions.c.id == session).values(agent_backend="codex"))
    assert (await request(editor, session))["code"] == "not_vibey"
    assert (await request(editor, "ses_unknown"))["code"] == "not_found"


async def test_remote_manager_context_rewrite_guard_stays_off_controller_event_loop(editor, session, monkeypatch):
    import asyncio
    import threading
    import time

    import storage.resource_access_service as ras
    from tests.scenarios.permissions.test_cli_invocation_authority import _pair_instance, _snapshot

    _pair_instance()
    real_state = ras._configured_resource_state
    lookup_lock = threading.Lock()
    held = threading.Event()
    entered = threading.Event()

    def hold_credential_lookup():
        with lookup_lock:
            held.set()
            time.sleep(2.0)

    def slow_state(*args, **kwargs):
        entered.set()
        with lookup_lock:
            return real_state(*args, **kwargs)

    monkeypatch.setattr(ras, "_configured_resource_state", slow_state)

    holder = threading.Thread(target=hold_credential_lookup, daemon=True)
    holder.start()
    assert held.wait(timeout=2.0)

    max_gap = 0.0
    ticks = 0
    started = asyncio.Event()
    stop = asyncio.Event()

    async def measure_loop_standstill():
        nonlocal max_gap, ticks
        last = time.monotonic()
        started.set()
        while not stop.is_set():
            await asyncio.sleep(0.02)
            now = time.monotonic()
            max_gap = max(max_gap, now - last)
            ticks += 1
            last = now

    caller = {"kind": "remote", "resource_user_context": _snapshot("member")}
    ticker = asyncio.create_task(measure_loop_standstill())
    await started.wait()
    try:
        result = await api.handle(
            editor.controller.session_turns,
            {"caller": caller, "session_id": session, "action": "list", "payload": {}, "language": "en"},
        )
    finally:
        stop.set()
        await ticker
        holder.join(timeout=5.0)

    assert entered.is_set()
    assert result["ok"] is True, result
    assert max_gap < 0.25, f"controller event loop stalled for {max_gap:.3f}s during credential lookup (ticks={ticks})"
    assert ticks >= 20, f"expected event loop to keep ticking during 2s lookup, saw {ticks} ticks"
