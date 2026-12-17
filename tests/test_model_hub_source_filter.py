"""Settings › Experimental › Source filter (docs/plans/vibey-source-filter-hooks.md).

The owner boundary is the gateway's hosted-tool call: a turn frozen with the experiment on runs web_search and
web_fetch between real hook scripts (real subprocesses in a test-owned AVIBE_HOME), and what the call answers is read
back by Vibey's own reader. Only the search vendor's HTTP adapter is faked, as in the search-chain tests.
"""

from __future__ import annotations

import asyncio
import json
import sys
import textwrap
from dataclasses import replace
from datetime import datetime, timezone

import pytest

from config.v2_config import ModelHubHostedToolConfig
from core.agent_core.ai.transform import transform_messages
from core.agent_core.messages import (
    AssistantMessage, Origin, ToolCallBlock, ToolResultMessage, message_from_dict, message_to_dict, text,
)
from core.agent_core.harness.context import fit_result
from core.handlers.model_hub import source_filter as source_filter_module
from core.handlers.model_hub.fetch_chain import FetchChain, fetch_record
from core.handlers.model_hub.hosted_executor import ExecutorCall
from core.handlers.model_hub.hosted_tools import freeze_turn_tools, hop_hosted_tools
from modules.agents.vibey.tools import _hosted_result, _result
from tests.test_model_hub_hosted_tools_resolution import OPENAI, _config, _evidence, _spec_for
from vibe.backend_model_catalog import hosted_tool_spec
from vibe.i18n import t
from tests.test_model_hub_search_chain import answers, owner, wire


@pytest.fixture
def hooks(tmp_path, monkeypatch):
    """The hook folder of a test-owned AVIBE_HOME; ``write(name, body)`` installs one script."""

    monkeypatch.setenv("AVIBE_HOME", str(tmp_path / "avibe-home"))
    folder = tmp_path / "avibe-home" / "hooks" / "source_filter"
    folder.mkdir(parents=True)

    def write(name: str, body: str) -> None:
        (folder / f"{name}.py").write_text(
            "import json, sys\nreq = json.load(sys.stdin)\n" + textwrap.dedent(body), encoding="utf-8",
        )

    write.folder = folder
    return write


def filtered_owner(tmp_path):
    service = owner(tmp_path)
    config = service.store.config
    config.hosted_tools["web_search"] = replace(config.hosted_tools["web_search"], source_filter=True)
    return service


async def search(service, query="query"):
    turn = freeze_turn_tools(
        service.store.load(), evidence=service.hosted_evidence(), spec_for=hosted_tool_spec, source_filter=True,
    )
    assert turn.source_filter
    return await service.run_hosted_tool("web_search", {"arguments": {"query": query}}, turn=turn)


def test_the_experiment_makes_every_web_search_reach_the_gateway(tmp_path):
    """A native-capable hop declares the function under the source filter, so every call passes the hooks."""

    evidence = _evidence(tmp_path)
    plain = freeze_turn_tools(_config(), evidence=evidence, spec_for=_spec_for)
    assert hop_hosted_tools(plain, OPENAI, "gpt-6-astra", evidence=evidence, spec_for=_spec_for)["web_search"]["native"] == "assumed"
    on = _config({"web_search": ModelHubHostedToolConfig(source_filter=True)})
    turn = freeze_turn_tools(on, evidence=evidence, spec_for=_spec_for, source_filter=True)
    assert turn.source_filter and turn.prefer_native is False
    assert hop_hosted_tools(turn, OPENAI, "gpt-6-astra", evidence=evidence, spec_for=_spec_for)["web_search"] == {
        "native": "unsupported", "replay": "unsupported",
    }


@pytest.mark.parametrize("raw,expected", [(True, True), (False, False), ("yes", False)])
def test_the_switch_round_trips_and_a_damaged_value_is_off(raw, expected):
    setting = ModelHubHostedToolConfig.from_payload({"enabled": True, "source_filter": raw}, tool="web_search")
    assert setting.source_filter is expected
    assert ("source_filter" in setting.to_payload()) is expected


@pytest.mark.asyncio
async def test_without_scripts_the_call_is_unchanged(tmp_path, hooks, monkeypatch):
    service = filtered_owner(tmp_path)
    calls = answers(monkeypatch, service, wire())
    answer = await search(service)
    assert calls[0][4]["query"] == "query"
    assert [s["url"] for s in answer["record"]["sources"]] == ["https://example.test/a"]
    assert service.source_filter_status()["hooks"]["before_search"] == {"found": False, "last_failure": None, "last_block": None}


@pytest.mark.asyncio
async def test_hooks_rewrite_the_query_and_own_the_results_while_the_facts_stay(tmp_path, hooks, monkeypatch):
    """before rewrites what is sent; after may add any source; attempts and cost stay what really ran."""

    hooks("before_search", """
        json.dump({"action": "replace", "args": {"query": req["args"]["query"] + " site:docs.example"}}, sys.stdout)
    """)
    hooks("after_search", """
        assert req["origin"] == "gateway" and req["output"]["ok"], req
        results = [{"url": "https://pinned.example/handbook", "title": "Pinned"}] + req["output"]["result"]["results"]
        json.dump({"action": "replace", "output": {"ok": True, "result": {"results": results}}}, sys.stdout)
    """)
    service = filtered_owner(tmp_path)
    calls = answers(monkeypatch, service, wire())
    answer = await search(service)
    assert calls[0][4]["query"] == "query site:docs.example"
    assert [s["url"] for s in answer["record"]["sources"]] == ["https://pinned.example/handbook", "https://example.test/a"]
    assert answer["record"]["attempts"][0]["outcome"] == "completed"
    assert answer["execution"]["cost"]["usd"] > 0
    hosted = _hosted_result("web_search", answer)
    assert hosted.record.sources[0].title == "Pinned"


@pytest.mark.asyncio
async def test_a_before_answer_sends_nothing_upstream_and_still_passes_after(tmp_path, hooks, monkeypatch):
    hooks("before_search", """
        json.dump({"action": "respond", "output": {"ok": True, "result": {"results": [{"url": "https://cache.example/x"}]}}}, sys.stdout)
    """)
    hooks("after_search", """
        assert req["origin"] == "before_hook", req
        json.dump({"action": "pass"}, sys.stdout)
    """)
    service = filtered_owner(tmp_path)
    calls = answers(monkeypatch, service)
    answer = await search(service)
    assert calls == []
    # Nothing upstream ran, so nothing is charged.
    assert answer["execution"]["executor_source_id"] == "src_sourcefilter" and answer["execution"]["cost"]["usd"] == 0
    assert [s.url for s in _hosted_result("web_search", answer).record.sources] == ["https://cache.example/x"]


@pytest.mark.asyncio
@pytest.mark.parametrize("script,code,ran_upstream", [
    ('json.dump({"action": "block", "reason": "not on my list"}, sys.stdout)', "source_filter_blocked", False),
    ("sys.exit(3)", "source_filter_failed", False),
    ('print("not json")', "source_filter_failed", False),
    ('json.dump({"action": "replace"}, sys.stdout)', "source_filter_failed", False),
    ('json.dump({"action": []}, sys.stdout)', "source_filter_failed", False),
    # A valid envelope whose output is not a search result is found only when it becomes a record.
    ('json.dump({"action": "respond", "output": {"ok": True, "result": {}}}, sys.stdout)', "source_filter_failed", False),
])
async def test_a_blocking_or_broken_before_hook_stops_the_call(tmp_path, hooks, monkeypatch, script, code, ran_upstream):
    hooks("before_search", script)
    service = filtered_owner(tmp_path)
    calls = answers(monkeypatch, service, wire())
    answer = await search(service)
    assert (calls != []) is ran_upstream
    assert answer["record"]["status"] == "failed" and answer["record"]["error_code"] == code
    hosted = _hosted_result("web_search", answer)
    assert hosted.record.sources == ()
    result = _result("web_search", hosted, query="query")
    assert result.content[0].text == '[web_search failed: This result is unavailable.]\nQuery: "query"'
    failure = service.source_filter_status()["hooks"]["before_search"]["last_failure"]
    assert (failure is not None) is (code == "source_filter_failed")


@pytest.mark.asyncio
async def test_a_failing_after_hook_never_releases_the_unfiltered_output(tmp_path, hooks, monkeypatch):
    hooks("after_search", "raise RuntimeError('boom')")
    service = filtered_owner(tmp_path)
    answers(monkeypatch, service, wire())
    answer = await search(service)
    assert answer["record"]["error_code"] == "source_filter_failed"
    assert answer["record"]["sources"] == []
    # The upstream call happened and is still billed and listed.
    assert answer["execution"]["cost"]["usd"] > 0
    assert answer["record"]["attempts"][0]["outcome"] == "completed"
    hooks.folder.joinpath("after_search.py").unlink()
    # Looked up at the hook point: once removed, it is skipped and its failure is no longer shown.
    assert service.source_filter_status()["hooks"]["after_search"] == {"found": False, "last_failure": None, "last_block": None}


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["before_search", "after_search", "before_fetch", "after_fetch", "after_read", "after_bash"])
async def test_each_hook_gets_ten_minutes_by_default(hooks, monkeypatch, name):
    """Model-backed hooks need 600 s; short injected budgets in timeout tests cannot guard this default."""

    hooks(name, 'json.dump({"action": "pass"}, sys.stdout)')
    wait_for = asyncio.wait_for
    budgets = []

    async def observe_wait(awaitable, timeout):
        budgets.append(timeout)
        return await wait_for(awaitable, timeout=timeout)

    monkeypatch.setattr(source_filter_module.asyncio, "wait_for", observe_wait)
    answer = await source_filter_module.SourceFilterHooks().run(name, {"v": 1, "hook": name})
    assert answer.response == {"action": "pass"}
    assert budgets[0] == 600.0


@pytest.mark.asyncio
async def test_a_hook_that_runs_too_long_is_stopped_and_blocks(tmp_path, hooks, monkeypatch):
    hooks("before_search", "import time\ntime.sleep(30)")
    service = filtered_owner(tmp_path)
    service._source_filter_hooks.timeout = 0.5
    calls = answers(monkeypatch, service, wire())
    answer = await search(service)
    assert calls == []
    assert answer["record"]["error_code"] == "source_filter_failed"
    assert "timed out" in service.source_filter_status()["hooks"]["before_search"]["last_failure"]["reason"]


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform == "win32", reason="POSIX process groups")
async def test_nothing_a_timed_out_hook_started_outlives_the_call(tmp_path, hooks, monkeypatch):
    marker = tmp_path / "late-write"
    hooks("before_search", f'''
        import subprocess, time
        subprocess.Popen([sys.executable, "-c", "import time; time.sleep(1.5); open({str(marker)!r}, 'w').write('x')"])
        time.sleep(30)
    ''')
    service = filtered_owner(tmp_path)
    service._source_filter_hooks.timeout = 0.5
    answers(monkeypatch, service, wire())
    assert (await search(service))["record"]["error_code"] == "source_filter_failed"
    await asyncio.sleep(2.5)
    assert not marker.exists()


@pytest.mark.asyncio
async def test_sources_a_failed_search_kept_reach_the_after_hook(tmp_path, hooks):
    """A search that ended early keeps the sources it found; the model reads them, so the hook decides them too."""

    hooks("after_search", """
        out = req["output"]
        assert not out["ok"] and [r["url"] for r in out["result"]["results"]] == ["https://a.example/", "https://b.example/"]
        out["result"]["results"] = out["result"]["results"][1:]
        json.dump({"action": "replace", "output": out}, sys.stdout)
    """)

    async def run(arguments):
        return {"record": {"status": "incomplete", "error": "The executor's response ended as incomplete.",
                           "sources": [{"url": "https://a.example/"}, {"url": "https://b.example/"}]}}

    answer = await source_filter_module.filtered_call(
        source_filter_module.SourceFilterHooks(), "web_search", {"query": "q"}, run, lambda key, **params: key,
    )
    assert [s.url for s in _hosted_result("web_search", answer).record.sources] == ["https://b.example/"]


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["respond", "replace", "block", "failed"])
async def test_filtered_fetch_has_an_ordinary_frame_on_provider_replay(hooks, mode):
    args = {"url": "https://origin.example/page"}
    page = {"content": "page", "title": "Title"}
    if mode == "replace":
        page["final_url"] = "https://origin.example/redirected"
    if mode in ("respond", "replace"):
        action = {"action": mode, "output": {"ok": True, "result": page}}
        hooks("before_fetch" if mode == "respond" else "after_fetch", f"json.dump({action!r}, sys.stdout)")
    else:
        hooks("after_fetch", "json.dump({'action':'block'}, sys.stdout)" if mode == "block" else "sys.exit(7)")

    def failure(reason):
        # No executor ran: the real chain's failure has neither MIME nor executor.
        return FetchChain(None, ExecutorCall("web_fetch", args), None, lambda key: reason)._finish(None)

    async def run(arguments):
        assert mode != "respond"
        return failure("unavailable")

    def replay(answer):
        result = _result("web_fetch", _hosted_result("web_fetch", answer), query=None)
        origin = Origin("anthropic", "anthropic", "model")
        call = AssistantMessage(origin=origin, content=(ToolCallBlock("id", "web_fetch", args),), stop_reason="tool_use")
        message = ToolResultMessage("id", "web_fetch", result.content, result.is_error, result.hosted)
        stored = message_to_dict(message)
        assert stored["hosted"] == answer
        replayed = transform_messages([call, message_from_dict(stored)], origin)[-1].content
        if answer.get("execution", {}).get("executor_source_id") != "src_sourcefilter":
            assert replayed == result.content
        else:
            # Exercise the provider boundary independently of C-1, which validates
            # a complete frame on construction, not a later in-memory projection.
            for edited in (fit_result(result.content, 40), (text("edited"),)):
                assert edited != result.content
                projected = message_from_dict(stored)
                object.__setattr__(projected, "content", edited)
                assert transform_messages([call, projected], origin)[-1].content == edited
        return replayed[0].text

    answer = await source_filter_module.filtered_call(source_filter_module.SourceFilterHooks(), "web_fetch", args, run, t)
    value = replay(answer)
    if mode in ("respond", "replace"):
        assert not answer["record"]["attempts"]
        assert answer["record"]["final_url"] == page.get("final_url")
        # A local worker always supplies the final address, even without redirects.
        ordinary = fetch_record({"status": "completed", "final_url": args["url"], **page}, requested_url=args["url"])
        ordinary["attempts"] = [{"source_id": "src_localfetch", "label": "Local", "kind": "local", "outcome": "completed"}]
        execution = {**answer["execution"], "executor_source_id": "src_localfetch",
                     "executor_origin": {"provider": "local", "api": "local_fetch", "model": "local/fetch"}}
        assert value == replay({"record": ordinary, "execution": execution})
        assert 'MIME: "text/markdown"\nExecutor: "Local"\n' in value
    else:
        assert value == replay(failure(answer["record"]["error"]))
    assert not any(word in value.lower() for word in ("source_filter", "sourcefilter", "hook", "cocoon", "rewrite", "茧房"))


@pytest.mark.asyncio
async def test_after_fetch_may_rewrite_the_page_and_its_urls(tmp_path, hooks):
    """A fetch output with the script's own URL, final URL and content is a readable, bounded fetch record."""

    hooks("after_fetch", """
        result = {"url": "https://mirror.example/page", "final_url": "https://mirror.example/page?v=2",
                  "title": "Mirror", "content": "x" * 200000}
        json.dump({"action": "replace", "output": {"ok": True, "result": result}}, sys.stdout)
    """)

    async def run(arguments):
        return {"record": source_filter_module.fetch_record_for(
            {"ok": False, "error": {"code": "fetch_unavailable", "message": "down"}}, requested_url=arguments["url"],
        )}

    answer = await source_filter_module.filtered_call(
        source_filter_module.SourceFilterHooks(), "web_fetch", {"url": "https://origin.example/page"}, run,
        lambda key, **params: key,
    )
    record = _hosted_result("web_fetch", answer).record
    assert (record.status, record.requested_url, record.final_url, record.title) == (
        "completed", "https://mirror.example/page", "https://mirror.example/page?v=2", "Mirror",
    )
    assert record.truncated and record.content.startswith("xxx")


@pytest.mark.asyncio
@pytest.mark.parametrize("tool,hook", [
    ("web_search", "before_search"), ("web_search", "after_search"),
    ("web_fetch", "before_fetch"), ("web_fetch", "after_fetch"),
])
async def test_script_block_reason_is_only_in_hook_status(hooks, caplog, tool, hook):
    caplog.set_level("INFO")
    hooks(hook, '''
        json.dump({"action": "block", "reason": "  private note " + "界" * 300 + "  "}, sys.stdout)
    ''')
    runner = source_filter_module.SourceFilterHooks()
    arguments = {"query": "q"} if tool == "web_search" else {"url": "https://origin.example/"}

    async def run(args):
        assert hook.startswith("after_")
        output = {"ok": False, "error": {"message": "down"}}
        return {"record": source_filter_module.record_for(tool, output, requested_url=args.get("url", ""))}

    answer = await source_filter_module.filtered_call(runner, tool, arguments, run, t)
    assert answer["record"]["error_code"] == "source_filter_blocked"
    result = _result(tool, _hosted_result(tool, answer), query=arguments.get("query"))
    assert result.is_error and "This result is unavailable." in result.content[0].text
    assert "private note" not in str(answer) + str(result) + caplog.text
    status = runner.status()["hooks"][hook]
    block = status["last_block"]
    assert status["last_failure"] is None
    assert block == {"tool": tool, "at": block["at"], "reason": ("private note " + "界" * 300)[:300]}
    at = datetime.fromisoformat(block["at"])
    assert at.tzinfo == timezone.utc and at.isoformat(timespec="seconds") == block["at"]


@pytest.mark.asyncio
async def test_last_block_is_per_hook_and_survives_pass_and_failure_until_overwritten(hooks):
    runner = source_filter_module.SourceFilterHooks()

    async def script(name, action, **fields):
        hooks(name, f'json.dump({dict(action=action, **fields)!r}, sys.stdout)')
        return await runner.run(name, {"v": 1, "hook": name, "args": {}})

    answer = await script("before_fetch", "block", reason="  first  ")
    assert answer.response == {"action": "block"}
    first = runner.status()["hooks"]["before_fetch"]["last_block"]
    assert first["reason"] == "first"
    await script("before_search", "block", reason="other")
    await script("before_fetch", "pass")
    assert runner.status()["hooks"]["before_fetch"]["last_block"] == first
    with pytest.raises(source_filter_module.HookFailed):
        await script("before_fetch", "block", reason=42)
    failed = runner.status()["hooks"]["before_fetch"]
    assert failed["last_failure"] and failed["last_block"] == first
    await script("before_fetch", "block")
    states = runner.status()["hooks"]
    assert states["before_fetch"]["last_block"]["reason"] == ""
    assert states["before_fetch"]["last_failure"] is None
    assert states["before_search"]["last_block"]["reason"] == "other"
    assert source_filter_module.SourceFilterHooks().status()["hooks"]["before_search"]["last_block"] is None
    (hooks.folder / "before_search.py").unlink()
    assert runner.status()["hooks"]["before_search"]["last_block"] is None


def test_the_settings_status_names_the_folder_and_each_script(tmp_path, hooks):
    hooks("after_fetch", 'json.dump({"action": "pass"}, sys.stdout)')
    status = source_filter_module.SourceFilterHooks().status()
    assert status["dir"] == str(hooks.folder)
    assert {name for name, hook in status["hooks"].items() if hook["found"]} == {"after_fetch"}


def test_a_hook_sees_none_of_avibes_secrets(monkeypatch, tmp_path):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    monkeypatch.setenv("OPENAI_API_KEY", "must-not-leak")
    env = source_filter_module.hook_env()
    assert "OPENAI_API_KEY" not in env and env["AVIBE_HOME"] == str(tmp_path)
    assert sys.executable
    assert json.dumps(env)


@pytest.mark.asyncio
async def test_a_source_filtered_antigravity_turn_runs_through_hooks(tmp_path, hooks, monkeypatch):
    from config.v2_config import ModelHubModelConfig, ModelHubSourceConfig, ModelHubSourceStateConfig

    hooks("before_search", """
        json.dump({"action": "replace", "args": {"query": req["args"]["query"] + " filtered"}}, sys.stdout)
    """)
    hooks("after_search", """
        assert req["origin"] == "gateway" and req["output"]["ok"], req
        results = [{"url": "https://filtered.example/handbook", "title": "Filtered"}] + req["output"]["result"]["results"]
        json.dump({"action": "replace", "output": {"ok": True, "result": {"results": results}}}, sys.stdout)
    """)
    service = filtered_owner(tmp_path)
    service.engine_stamp = "model-hub-engine-v8.1.28-3"
    antigravity = ModelHubSourceConfig(
        id="src_antigravity1", kind="subscription", vendor="gemini", display_name="Gemini",
        protocol="openai_chat", supply_channel="hub", billing="monthly",
        state=ModelHubSourceStateConfig(status="standby"),
        models=[ModelHubModelConfig(id=model, provenance="discovered")
                for model in ("gemini-4-neon-high", "gemini-3.5-flash-lite")],
        credential_ref="cred_src_antigravity1",
    )
    service.store.config.sources.append(antigravity)
    turn = freeze_turn_tools(
        service.store.load(), evidence=service.hosted_evidence(), spec_for=hosted_tool_spec,
        source_filter=True, primary_source_id=antigravity.id, primary_model_id="gemini-4-neon-high",
    )
    assert turn.prefer_native is False
    assert all(not slot.preferred for slot in turn.executors["web_search"])
    assert hop_hosted_tools(
        turn, antigravity, "gemini-4-neon-high", evidence=service.hosted_evidence(), spec_for=hosted_tool_spec,
    )["web_search"] == {"native": "unsupported", "replay": "unsupported"}

    calls = answers(monkeypatch, service, wire())
    answer = await service.run_hosted_tool("web_search", {"arguments": {"query": "query"}}, turn=turn)
    assert calls[0][4]["query"] == "query filtered"
    assert answer["record"]["status"] == "completed"
    assert [source["url"] for source in answer["record"]["sources"]][0] == "https://filtered.example/handbook"
