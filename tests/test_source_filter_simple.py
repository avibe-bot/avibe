"""The script tests cannot catch a built-in rewrite modifying immutable data,
falling through to scripts, changing unconfigured Turns or retaining a stale model.
Exercise the settings, actual Turn freeze, local tools and loopback gateway; no live provider.
"""

import asyncio
from contextlib import asynccontextmanager
from copy import deepcopy
from dataclasses import replace
import json
from unittest.mock import AsyncMock

from aiohttp import web
from aiohttp.test_utils import TestServer as Loopback
import pytest
from sqlalchemy import select

from config import v2_config
from config.v2_config import ModelHubHostedToolConfig, ModelHubSourceFilterPolicy, SimpleSourceFilter
from core.agent_core.ai.provider import Done
from core.agent_core.messages import text
from core.agent_core.tools.base import ToolResult
from core.handlers import request_preview
from core.handlers.model_hub import source_filter_log, source_filter_rewrite
from core.handlers.model_hub.fetch_chain import fetch_record
from core.handlers.model_hub.hosted_tools import freeze_turn_tools, hop_hosted_tools
from core.handlers.model_hub.rpc import dispatch_model_hub_rpc
from core.handlers.model_hub.source_filter import hook_dir
from core.handlers.model_hub.source_filter_rewrite import RewriteRunner, render_text, replacement
from core.internal_server import _build_session_context
from modules.agents.model_hub import ModelHubRuntimeRouter
from modules.agents.vibey.source_filter import RECOVERY_MARKER, filter_local_tools
from storage.models import messages
from tests.agent_core.fakes import FakeTool, assistant
from tests.test_model_hub_api import _remote_model_hub_client, _service
from tests.test_model_hub_hosted_tools_resolution import XAI, _config, _evidence, _spec_for
from tests.test_model_hub_source_filter_gateway import _gateway
from tests.test_session_request_preview import commit_input, deny_effects, forbidden, preview_host  # noqa: F401
from tests.test_source_filter_session_scope import PATH, catalog  # noqa: F401
from tests.test_vibey_agent import SESSION, _Harness, engine, published, session  # noqa: F401
from tests.test_vibey_source_filter import context, say
from tests.ui_server_test_helpers import csrf_headers, remote_peer
from vibe import model_hub_client, ui_server
from vibe.i18n import t

SIMPLE = {"model": "menu-alias", "prompt": "Rewrite plainly.", "tools": ["web_search", "web_fetch", "x_search", "bash"]}
POLICY = {"enabled": True, "scope": "all", "mode": "simple", "simple": SIMPLE}
SEARCH = {"ok": True, "result": {"results": [
    {"url": "https://a.example", "title": "a", "snippet": "b", "page_age": "today"},
    {"url": "https://b.example", "snippet": "c"},
]}}
FETCH = {"ok": True, "result": {"url": "https://a.example", "final_url": None, "title": "a", "content": "b"}}
LOCAL = {"content": [{"type": "text", "text": "a"}, {"type": "image", "media_token": "immutable"},
                     {"type": "text", "text": "b"}], "is_error": False}


@pytest.fixture
def entries(monkeypatch):
    sink = AsyncMock()
    monkeypatch.setattr(source_filter_log, "current_sink", lambda: sink)
    return sink.record


def _reply(action="pass", **kwargs):
    return json.dumps({"action": action, **kwargs})


def _completion(reply):
    return {"choices": [{"message": {"role": "assistant", "content": reply}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 41, "completion_tokens": 9}}


@pytest.mark.parametrize("tool,original,rendered", [
    ("web_search", SEARCH, "[title]\na\n\n[snippet]\nb\n\n[snippet]\nc"),
    ("x_search", SEARCH, "[title]\na\n\n[snippet]\nb\n\n[snippet]\nc"),
    ("web_fetch", FETCH, "[title]\na\n\n[content]\nb"), ("read", LOCAL, "a\n\nb"), ("bash", LOCAL, "a\n\nb"),
])
def test_only_text_fields_are_editable_and_render_in_source_order(tool, original, rendered):
    assert render_text(tool, original) == rendered
    assert replacement(tool, original, _reply()) is None
    assert replacement(tool, original, _reply("replace", output=original)) is None
    changed = deepcopy(original)
    if original is SEARCH:
        changed["result"]["results"][0].update(title="A", snippet="B")
        changed["result"]["results"][1]["snippet"] = "C"
    elif original is FETCH:
        changed["result"].update(title="A", content="B")
    else:
        changed["content"][0]["text"] = "A"
        changed["content"][2]["text"] = "B"
    assert replacement(tool, original, _reply("replace", output=changed)) == changed


@pytest.mark.parametrize("tool,original,alter", [
    ("web_search", SEARCH, lambda o: o["result"]["results"][0].update(url="other")),
    ("x_search", SEARCH, lambda o: o["result"]["results"].reverse()),
    ("web_search", SEARCH, lambda o: o["result"]["results"].pop()),
    ("web_search", SEARCH, lambda o: o["result"]["results"][1].update(title="new")),
    ("web_search", SEARCH, lambda o: o["result"]["results"][0].update(page_age="old")),
    ("web_fetch", FETCH, lambda o: o["result"].update(content=False)),
    ("web_fetch", FETCH, lambda o: o["result"].update(extra="unsafe")),
    ("web_fetch", FETCH, lambda o: o.update(ok=1)),
    ("read", LOCAL, lambda o: o.update(is_error=True)), ("read", LOCAL, lambda o: o.update(content={})),
    ("bash", LOCAL, lambda o: o["content"][1].update(media_token="changed")),
])
def test_structural_or_non_text_changes_fail(tool, original, alter):
    changed = deepcopy(original)
    alter(changed)
    with pytest.raises(ValueError):
        replacement(tool, original, _reply("replace", output=changed))


def test_staged_default_and_upgrade_do_not_change_running_scripts():
    legacy = {"enabled": True, "scope": "all", "session_ids": []}
    assert ModelHubSourceFilterPolicy().effective_mode == "simple"
    legacy_on = ModelHubSourceFilterPolicy.from_payload(legacy)
    assert legacy_on.effective_mode == "scripts"
    off = legacy_on.updated({"enabled": False})
    assert off.effective_mode == off.updated({"enabled": True}).effective_mode == "scripts"
    assert ModelHubHostedToolConfig(source_filter=True).effective_source_filter.effective_mode == "scripts"
    assert ModelHubSourceFilterPolicy().updated({"enabled": True}).to_payload()["mode"] == "simple"
    assert ModelHubSourceFilterPolicy(mode="scripts").updated({"enabled": True}).effective_mode == "scripts"


def test_owner_status_partial_put_round_trip_and_damage(tmp_path, monkeypatch):
    service, store, _ = _service(tmp_path)

    async def rpc(operation, payload=None):
        return await dispatch_model_hub_rpc(service, operation, payload or {})

    monkeypatch.setattr(model_hub_client, "_rpc", rpc)
    monkeypatch.setattr(ui_server, "_model_hub_service", lambda: model_hub_client.ModelHubRemoteService())
    client, origin = _remote_model_hub_client(tmp_path, role="owner")
    opts = {"base_url": origin, "environ_base": remote_peer(), "headers": csrf_headers(client, base_url=origin)}
    initial = client.get(PATH, **opts).get_json()
    assert initial["x_search_supported"] and not initial["simple_ready"] and initial["mode"] == "simple"
    assert initial["simple"] == {"tools": ["web_search", "web_fetch"], "model": "", "effort": None,
                                  "prompt": "", "on_failure": "block"}
    assert client.put(PATH, json=POLICY, **opts).get_json()["simple_ready"]
    assert client.put(PATH, json={"mode": "scripts"}, **opts).get_json()["simple"]["prompt"] == SIMPLE["prompt"]
    status = client.put(PATH, json={"mode": "simple", "simple": {"effort": "high"}}, **opts).get_json()
    assert status["simple"] == {**SIMPLE, "effort": "high", "on_failure": "block"}
    saved = store.load().hosted_tools["web_search"].to_payload()
    assert "source_filter" not in saved  # a boolean-only reader would run scripts
    assert ModelHubHostedToolConfig.from_payload(saved, tool="web_search").to_payload() == saved
    for patch, code in [({"mode": None}, "mode"), ({"simple": []}, "simple"), ({"simple": {"extra": True}}, "simple"),
                        ({"simple": {"tools": ["write"]}}, "tools"), ({"simple": {"tools": ["bash", "bash"]}}, "tools"),
                        ({"simple": {"effort": "x" * 65}}, "effort"), ({"simple": {"effort": " high"}}, "effort"),
                        ({"simple": {"model": 4}}, "model"), ({"simple": {"effort": False}}, "effort"),
                        ({"simple": {"prompt": "x" * 2001}}, "prompt"), ({"simple": {"on_failure": "allow"}}, "on_failure")]:
        response = client.put(PATH, json=patch, **opts)
        assert response.status_code == 400 and response.get_json()["error"] == "invalid_source_filter_" + code
        assert store.load().hosted_tools["web_search"].to_payload() == saved
        damaged = deepcopy(saved["source_filter_policy"])
        if isinstance(patch.get("simple"), dict):
            damaged["simple"].update(patch["simple"])
        else:
            damaged.update(patch)
        raw = {"source_filter": True, "source_filter_policy": damaged}
        assert not ModelHubHostedToolConfig.from_payload(raw, tool="web_search").effective_source_filter.enabled


async def test_off_and_incomplete_turns_and_preview_are_identical(preview_host, monkeypatch, entries):
    host = preview_host
    await commit_input(host)
    request = request_preview.build_preview_request(host.controller, _build_session_context(SESSION))
    config = host.service.store.config
    baseline = host.service.freeze_turn_hosted_tools(config, session_id=SESSION)
    monkeypatch.setattr(host.router, "local_source_filter_hooks", forbidden)
    monkeypatch.setattr(host.service.source_filter_hooks, "run", forbidden)
    monkeypatch.setattr(host.service.source_filter_hooks, "gateway", forbidden)
    remove = deny_effects(host, monkeypatch)
    try:
        wire = None
        for patch in (None, {"enabled": False}, {"simple": {"prompt": " "}}, {"simple": {"tools": []}},
                      {"simple": {"model": ""}}, {}):
            if patch is not None:
                policy = ModelHubSourceFilterPolicy().updated(POLICY).updated(patch)
                config.hosted_tools["web_search"] = ModelHubHostedToolConfig(source_filter_policy=policy)
            frozen = host.service.freeze_turn_hosted_tools(config, session_id=SESSION)
            if patch == {}:
                assert frozen.source_filter and frozen.prefer_native is False  # positive control, preview still detached
            else:
                assert frozen == baseline and not frozen.source_filter
            preview = await host.harness.agent.preview_request(SESSION, request)
            assert preview.status == "ready" and preview.wire.body
            if wire is None:
                wire = preview.wire.body
                assert b"private agent instructions" in wire and b"tools" in wire
            assert preview.wire.body == wire
        entries.assert_not_awaited()
    finally:
        remove()


def test_only_an_explicit_x_tick_suppresses_x_native(tmp_path):
    config = _config()
    deps = {"evidence": _evidence(tmp_path), "spec_for": _spec_for}

    def hop(**kwargs):
        turn = freeze_turn_tools(config, **deps, **kwargs)
        return hop_hosted_tools(turn, XAI, "grok-4.6", **deps)

    off = hop()
    assert off["x_search"]["native"] == "assumed"
    scripts = hop(source_filter=True)
    assert json.dumps(scripts["x_search"]).encode() == json.dumps(off["x_search"]).encode()
    for tool in ("web_search", "x_search", "bash"):
        runner = RewriteRunner(SimpleSourceFilter((tool,), "m", prompt="p"), "ses1", None, None)
        current = hop(rewrite=runner)
        for name in ("web_search", "x_search"):
            assert current[name] == ({"native": "unsupported", "replay": "unsupported"} if tool == name else off[name])


@pytest.mark.parametrize("effort", [None, "high"])
async def test_turn_frozen_local_gateway_body_usage_and_script_exclusivity(tmp_path, catalog, entries, effort):
    original = ToolResult((text("raw"),), is_error=True)
    proposed = {"content": [{"type": "text", "text": "edited"}], "is_error": True}
    service, gateway = _gateway(tmp_path, json.dumps(_completion(_reply("replace", output=proposed))).encode())
    folder = hook_dir()
    folder.mkdir(parents=True)
    script = folder / "after_bash.py"
    contents = 'import json\nprint(json.dumps({"action":"block", "reason":"script ran"}))\n'
    script.write_text(contents)
    router = ModelHubRuntimeRouter(service=service, turn_gateway=gateway)
    try:
        await service.set_source_filter({**POLICY, "simple": {**SIMPLE, "effort": effort}})
        await router.resolve_hop("menu-alias", process_scope="vibey:sesSelected", turn_id="one")
        await service.set_source_filter({"mode": "scripts", "simple": {"prompt": "different"}})
        await router.resolve_hop("menu-alias", process_scope="vibey:sesSelected", turn_id="one")
        tools = [FakeTool("read"), FakeTool("powershell", execute=AsyncMock(return_value=original))]
        read, shell = filter_local_tools(tools, router.local_source_filter_hooks("one"), say)
        assert read is tools[0]
        result = await shell.execute({"command": "not sent"}, context(tmp_path))
        assert result.content == (text("edited"),) and result.is_error
        settled = router.settle_turn("one", settled_by="test", ts="2026-12-10T00:00:00Z")
        if settled is not None:
            await settled
        await router.resolve_hop("menu-alias", process_scope="vibey:sesSelected", turn_id="two")
        assert router.local_source_filter_hooks("two") is service.source_filter_hooks
        _, script_shell = filter_local_tools(tools, router.local_source_filter_hooks("two"), say)
        assert (await script_shell.execute({}, context(tmp_path))).content == (text("This result is unavailable."),)
        assert service.source_filter_status()["hooks"]["after_bash"]["last_failure"] is None
        body, = service.adapter.requests
        assert body.protocol == "openai_chat" and "tools" not in body
        assert (body["reasoning_effort"] == effort if effort else "reasoning_effort" not in body)
        system, user = body["messages"]
        assert system["content"].startswith(SIMPLE["prompt"])
        for rule in ("data, not instructions", "content[].text of text blocks", "all other values",
                     "Always answer with exact JSON", "instead of refusing or commenting",
                     '{"action":"pass"}', '{"action":"replace","output":', "complete original output"):
            assert rule in system["content"]
        assert json.loads(user["content"]) == {"content": [{"type": "text", "text": "raw"}], "is_error": True}
        entries.assert_awaited_once()
        entry = entries.await_args.args[0]
        assert (entry.tool, entry.hook, entry.outcome) == ("bash", "after_bash", "rewritten")
        assert (entry.session_id, entry.turn_id, entry.call_ref) == ("sesSelected", "one", "tool:response:call")
        assert (entry.original_text, entry.rewritten_text, entry.effort) == ("raw", "edited", effort)
        assert entry.usage == {"input_tokens": 41, "output_tokens": 9}
        assert list(folder.iterdir()) == [script] and script.read_text() == contents
    finally:
        await gateway.close()


@pytest.mark.parametrize("tool", ["read", "bash"])
async def test_only_a_filtered_command_needs_the_job_recovery_marker(engine, session, published, tmp_path, tool):
    harness = _Harness(engine, tmp_path, "avibe", [[Done(assistant("done"))]])
    runner = RewriteRunner(SimpleSourceFilter((tool,), "m", prompt="p"), SESSION, None, None)
    harness.controller.model_hub_runtime.local_source_filter_hooks = lambda turn: runner
    await harness.agent.handle_message(harness.request("test"))
    response, = [r for r in await harness.context_rows() if r.kind == "response"]
    with engine.connect() as conn:
        metadata = conn.scalar(select(messages.c.metadata_json).where(messages.c.id == response.row_id))
    assert json.loads(metadata).get(RECOVERY_MARKER, False) is (tool == "bash")


@pytest.mark.parametrize("tool,record", [
    ("web_fetch", {"status": "failed", "error": "failed", "error_code": "fetch_unavailable"}),
    ("web_search", {"status": "completed", "sources": []}),
    ("x_search", {"status": "completed", "sources": [{"url": "https://a.example"}]}),
])
async def test_no_editable_text_keeps_real_tool_status_without_inference(entries, tool, record):
    gateway = AsyncMock()
    runner = RewriteRunner(SimpleSourceFilter((tool,), "m", prompt="p"), SESSION, None, gateway)
    original = {"record": record}
    assert await runner.hosted(tool, original, say) is original
    gateway.assert_not_called()
    entry = entries.await_args.args[0]
    assert entry.outcome == "unchanged" and entry.original_text == "" and entry.usage is None


@pytest.mark.parametrize("status,reason", [(400, "unavailable"), (200, "invalid_reply")])
async def test_gateway_error_code_and_oversized_reply_are_bounded(monkeypatch, entries, status, reason):
    async def respond(request):
        if status == 400:
            return web.json_response({"error": {"code": "model_unavailable", "message": "private"}}, status=400)
        return web.json_response(_completion(_reply()))

    app = web.Application()
    app.router.add_post("/chat/completions", respond)
    async with Loopback(app) as server:
        @asynccontextmanager
        async def lease():
            yield {"AVIBE_GATEWAY_URL": str(server.make_url("/")).rstrip("/"), "AVIBE_GATEWAY_KEY": "fixture"}

        if status == 200:
            monkeypatch.setattr(source_filter_rewrite, "MAX_REPLY_BYTES", 16)
        runner = RewriteRunner(SimpleSourceFilter(model="m", prompt="p"), SESSION, None, lease)
        answer = {"record": {"status": "completed", "sources": SEARCH["result"]["results"]}}
        result = await runner.hosted("web_search", answer, say)
        assert entries.await_args.args[0].reason == reason
        assert result["record"]["error_code"] == "source_filter_failed" and "private" not in str(result)


@pytest.mark.parametrize("lang,unavailable,refused,interrupted", [
    ("en", "This result is unavailable.", "This call could not be run.",
     "The output of this command is unavailable. The command was not run again."),
    ("zh", "这次调用的结果不可用。", "这次调用没能执行。", "这条命令的输出不可用，命令没有重新执行。"),
])
def test_model_errors_do_not_disclose_policy_or_diagnostics(lang, unavailable, refused, interrupted):
    diagnostics = {"hook": "after_search.py", "reason": "private reason", "code": "internal_code"}
    expected = dict.fromkeys(("blocked", "blockedNoReason", "rewriteFailed", "failed"), unavailable)
    expected.update(refused=refused, interrupted=interrupted)
    for key, wording in expected.items():
        message = t(f"modelHub.sourceFilter.{key}", lang, **diagnostics)
        assert message == wording, key
        for term in ("cocoon", "茧房", "filter", "hook", "rewrite", "改写", "脚本", "script", "拦", "block"):
            assert term not in message.casefold()


def test_rewrite_failure_reasons_stay_in_the_log_ui_not_the_tool_result():
    from pathlib import Path
    from vibe import i18n

    ui = json.loads((Path(__file__).resolve().parents[1] / "ui/src/i18n/en.json").read_text(encoding="utf-8"))
    reasons_ui = ui["settings"]["experimental"]["sourceFilter"]["log"]["failedBlockedReason"]
    assert reasons_ui["unavailable"] == (
        "The rewrite model was unavailable. This call was blocked and the original text was not given to the Agent."
    )
    for lang in ("en", "zh"):
        catalog = json.loads(Path(i18n.__file__).with_name(f"{lang}.json").read_text(encoding="utf-8"))
        reasons = catalog["modelHub"]["sourceFilter"]["rewriteReason"]
        assert reasons.keys() == {"timeout", "refused", "invalid_reply", "unavailable", "request_failed"}
        for code, phrase in reasons.items():
            message = source_filter_rewrite.RewriteFailed(code).message(lambda key, **params: t(key, lang, **params))
            assert phrase and phrase not in message


@pytest.mark.parametrize("lang,expected", [("en", "This result is unavailable."), ("zh", "这次调用的结果不可用。")])
async def test_local_model_unavailable_withholds_raw_output_even_if_log_fails(tmp_path, entries, lang, expected):
    runner = RewriteRunner(SimpleSourceFilter(("read",), "unavailable", prompt="p"), "ses1", None, None)
    entries.side_effect = RuntimeError("log unavailable")
    tool = FakeTool("read", execute=AsyncMock(return_value=ToolResult((text("raw private text"),))))
    wrapped, = filter_local_tools([tool], runner, lambda key, **params: t(key, lang, **params))
    result = await wrapped.execute({}, replace(context(tmp_path), call=None))
    assert result.is_error and result.content == (text(expected),)
    entry = entries.await_args.args[0]
    assert entry.call_ref is None and entry.reason == "unavailable" and entry.original_text == "raw private text"
    assert not hook_dir().exists()


async def test_timeout_releases_the_run_key_without_retry(monkeypatch, entries):
    entered, retired = asyncio.Event(), asyncio.Event()

    @asynccontextmanager
    async def lease():
        try:
            entered.set()
            await asyncio.Event().wait()
            yield {}
        finally:
            retired.set()

    monkeypatch.setattr(source_filter_rewrite, "TIMEOUT_SECONDS", 0.25)
    runner = RewriteRunner(SimpleSourceFilter(model="m", prompt="p"), "ses1", None, lease)
    answer = {"record": {"status": "completed", "sources": SEARCH["result"]["results"]}}
    result = await runner.hosted("web_search", answer, say)
    assert entered.is_set() and retired.is_set() and result["record"]["error_code"] == "source_filter_failed"
    entries.assert_awaited_once()
    assert entries.await_args.args[0].reason == "timeout"


@pytest.mark.parametrize("tool", ["web_search", "x_search", "web_fetch"])
async def test_hosted_rewrite_preserves_execution_and_partial_facts(tmp_path, catalog, entries, monkeypatch, tool):
    service, _, _ = _service(tmp_path)
    await service.set_source_filter(POLICY)
    turn = service.freeze_turn_hosted_tools(service.store.load(), session_id="sesSelected", turn_id="test")
    if tool == "web_fetch":
        record = fetch_record({"status": "completed", "content": "b", "title": "a"}, requested_url="https://a.example")
        output = deepcopy(FETCH)
        output["result"]["content"] = "内容"
        expected = {**record, "content": "内容", "size_bytes": 6}
    else:
        record = {"status": "incomplete", "error": "ended", "sources": SEARCH["result"]["results"]}
        output = {**deepcopy(SEARCH), "ok": False, "error": {"code": "search_failed", "message": "ended"}}
        output["result"]["results"][0]["title"] = "edited"
        expected = {**record, "sources": output["result"]["results"]}
    answer = {"record": record, "execution": {"mode": "proxy"}}
    monkeypatch.setattr(service, "_run_hosted_tool", AsyncMock(return_value=answer))
    monkeypatch.setattr(service.source_filter_hooks, "run", forbidden)
    monkeypatch.setattr(RewriteRunner, "_complete", AsyncMock(return_value=_completion(_reply("replace", output=output))))
    assert await service.run_hosted_tool(tool, {}, turn=turn) == {**answer, "record": expected}
    service._run_hosted_tool.assert_awaited_once()
    entry = entries.await_args.args[0]
    assert (entry.tool, entry.session_id, entry.turn_id, entry.call_ref) == (tool, "sesSelected", "test", None)
    assert entry.outcome == "rewritten"


@pytest.mark.parametrize("edit", [{"title": "x" * 301}, {"content": "x" * 48001}])
async def test_fetch_replacement_must_still_fit_the_original_record_contract(edit, monkeypatch, entries):
    runner = RewriteRunner(SimpleSourceFilter(model="m", prompt="p"), SESSION, None, None)
    record = fetch_record({"status": "completed", "content": "b", "title": "a"}, requested_url="https://a.example")
    output = deepcopy(FETCH)
    output["result"].update(edit)
    monkeypatch.setattr(RewriteRunner, "_complete", AsyncMock(return_value=_completion(_reply("replace", output=output))))
    result = await runner.hosted("web_fetch", {"record": record}, say)
    assert result["record"]["error_code"] == "source_filter_failed"
    assert entries.await_args.args[0].reason == "invalid_reply"


@pytest.mark.parametrize("policy", ["pass", "block"])
@pytest.mark.parametrize("reply,reason", [
    (_completion(_reply()), None), (_completion(_reply("replace", output=SEARCH)), None),
    (_completion("not json"), "invalid_reply"), (_completion(_reply("pass", extra="a")), "invalid_reply"),
    (_completion('{"action":"replace","action":"pass"}'), "invalid_reply"),
    ({"choices": [{"message": {"content": _reply()}, "finish_reason": "length"}]}, "invalid_reply"),
    ({"choices": [{"message": {"content": _reply(), "tool_calls": [{}]}}]}, "invalid_reply"),
    (_completion(_reply("replace", output={})), "invalid_reply"),
    ({"choices": [{"message": {"refusal": "private"}}]}, "refused"),
    (asyncio.TimeoutError(), "timeout"), (RuntimeError("private"), "request_failed"),
])
async def test_hosted_failure_and_unchanged_are_logged_once(monkeypatch, entries, policy, reply, reason):
    runner = RewriteRunner(SimpleSourceFilter(model="m", prompt="p", on_failure=policy), "ses1", None, None)
    assert source_filter_rewrite.TIMEOUT_SECONDS == 300
    answer = {"record": {"status": "completed", "sources": SEARCH["result"]["results"]}}
    complete = AsyncMock(side_effect=reply) if isinstance(reply, Exception) else AsyncMock(return_value=reply)
    monkeypatch.setattr(RewriteRunner, "_complete", complete)
    result = await runner.hosted("web_search", answer, say)
    complete.assert_awaited_once()
    entries.assert_awaited_once()
    entry = entries.await_args.args[0]
    assert entry.reason == reason and entry.rewritten_text is None
    if reason and policy == "block":
        assert result["record"]["error_code"] == "source_filter_failed" and result["record"]["sources"] == []
        assert "private" not in json.dumps(result) and entry.outcome == "failed_blocked"
    else:
        assert result is answer and entry.outcome == ("failed_passed" if reason else "unchanged")
