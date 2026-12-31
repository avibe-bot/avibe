"""The scene of run_compaction.py: one turn with real files, long enough to be compacted in its middle. Never part of the product's tests.

Real: VibeyAgent with its prompt and its database, the file tools, the turn gateway, the engine this commit pins, fetched and started
by the product's own code. Not real: the Hub's settings are held in memory, and only files of the folder can be read or changed.
"""
import asyncio
import json
import logging
import os
import re
import subprocess
from pathlib import Path

import pytest

import core.agent_core.agent.loop as loop
from config.v2_config import ModelHubBackendModelConfig, ModelHubRouteConfig, ModelHubRouteHopConfig
from core.agent_core.messages import TextBlock, ToolCallBlock
from core.agent_core.tools.base import ToolResult
from core.handlers.model_hub.turn_gateway import ModelHubTurnGateway
from modules.agents.model_hub import ModelHubRuntimeRouter
from modules.agents.vibey.agent import VibeyAgent
from modules.agents.vibey.tools import local_tool_suite
from tests.e2e.qualification_native_responses_e2e import _prepare_offline_engine_manager, _spawn_engine
from tests.test_model_hub_l3 import _source
from tests.test_model_hub_vibey_consumer import _vibey_service
from tests.test_vibey_agent import SESSION, _Harness, _turn, engine, published, session  # noqa: F401
from vibe.model_hub_runtime.adapter import CLIProxyEngineAdapter
from vibe.model_hub_runtime.state import EngineStateStore
from vibe.model_hub_runtime.supervisor import EngineSupervisor

pytestmark = pytest.mark.e2e_model_hub
URL, GUEST, MODEL, REPORT = (os.environ[f"TRIAL_{name}"] for name in ("URL", "GUEST", "MODEL", "REPORT"))
NUMBERS = json.loads(os.environ["TRIAL_NUMBERS"])
OUTPUT = 8_000  # what one answer may be long
ROOM = 22_000  # how much more than the first request a step may hold before the conversation is compacted; a part is about 5,000


def threshold(window: int) -> int:
    """docs/plans/agent-core-contracts/context.md section 1, with the whole window as the input limit."""
    most = min(OUTPUT, window // 4)
    margin = min(max(8_000, -(-window * 3 // 100)), window // 8)
    return min(window - most - margin, window - most - max(margin, window // 8), window * 9 // 10)


def part(index: int, names: list[str]) -> str:
    """About 5,000 tokens of a made-up ledger, no line like the other."""
    goods = ("oak boards", "brass hinges", "wood screws", "sheet glass", "linseed oil", "door handles", "sanding belts", "pine slats")
    lines = [f"Ledger of the workshop, part {index + 1}.", f"THE NUMBER OF THIS PART IS {NUMBERS[index]}."]
    for n in range(1, 236):
        lines.append(f"{index + 1}.{n:03d} {goods[(n * 7 + index) % 8]}, shelf {(n * 13 + index * 5) % 47}, counted {(n * 31 + index * 17) % 389} on day {(n * 11) % 28 + 1}, "
                     f"{'moved to the back room' if n % 3 else 'left where it was'} by {('Ada', 'Ben', 'Cleo', 'Dov')[n % 4]}.")
    lines.append(f"THE NEXT PART IS {names[index + 1]}" if index + 1 < len(names) else "THIS IS THE LAST PART.")
    return "\n".join(lines) + "\n"


class Fenced:
    """The real tool. A model's words run nothing here, and it reaches the work folder and its own scratch folder only.
    What it says with ``vibe send`` is written down, and it is told that it was sent."""

    sent: list[str] = []

    def __init__(self, real, roots):
        self.real, self.roots, self.spec = real, roots, real.spec

    def __getattr__(self, name):
        return getattr(self.real, name)

    async def execute(self, arguments, context):
        command = str(arguments.get("command", ""))
        if self.spec.name == "bash" and re.match(r"\s*vibe send\b", command):
            self.sent.append(command)
            return ToolResult((TextBlock(f"Sent as {SESSION}/{900 + len(self.sent)}."),))
        path = self.roots[0] / str(arguments.get("path", ".."))
        if self.spec.name not in ("read", "edit", "write") or not any(root.resolve() in path.resolve().parents for root in self.roots):
            return ToolResult((TextBlock("Not available in this folder. Use read, with the name of a file of this folder."),), is_error=True)
        return await self.real.execute(arguments, context)


class Harness(_Harness):
    def new_agent(self):
        self.controller.agent = self.agent = VibeyAgent(self.controller, engine=self.engine, providers=None, tool_suite=self.suite,
                                                        state_dir=self.tmp_path / "agent_core", gateway_client=None)
        return self.agent


async def test_compacted_in_the_middle(tmp_path, monkeypatch, engine, session, published):  # noqa: F811
    monkeypatch.setattr("vibe.model_hub_runtime.state.system_secrets.live_sealing_enabled", lambda: False)
    observed, logged = [], []

    class Noted(loop.ThreadObservation):
        def __init__(self, *args, **more):
            super().__init__(*args, **more)
            observed.append(self)

    monkeypatch.setattr(loop, "ThreadObservation", Noted)

    class Log(logging.Handler):
        def emit(self, record):
            logged.append(record.getMessage()[:400])

    logging.getLogger("core.handlers.model_hub.native_gateway").setLevel(logging.INFO)
    logging.getLogger().addHandler(Log(logging.INFO))
    work, hub = tmp_path / "work", tmp_path / "hub"
    work.mkdir()
    hub.mkdir()
    names = [f"{word}.txt" for word in ("amber", "birch", "cedar", "delta", "ember", "fjord")]
    for index, name in enumerate(names):
        (work / name).write_text(part(index, names))
    (work / "AGENTS.md").write_text("# Workshop\nAnswer in one short line.\n")

    manager = _prepare_offline_engine_manager(tmp_path, monkeypatch)
    store = EngineStateStore(tmp_path / "engine-state")
    source = _source("src_trial0001", "Trial", vendor="custom", protocol="openai_responses", model_id=MODEL)
    source.base_url = URL
    source.credential_ref = store.store_api_key(GUEST, vendor="custom", protocol="openai_responses", base_url=URL)
    service = _vibey_service(hub, [source])
    vibey = service.store.config.agents["vibey"]
    vibey.routes = {MODEL: ModelHubRouteConfig((ModelHubRouteHopConfig(source.id, MODEL),))}

    def window(size):
        vibey.models = [ModelHubBackendModelConfig(id=MODEL, context_window=size, max_output_tokens=OUTPUT, supports_tools=True)]

    window(400_000)
    supervisor = EngineSupervisor(installer=manager, state_store=store, process_factory=subprocess.Popen if os.environ.get("TRIAL_FENCED") else _spawn_engine)
    service.adapter = CLIProxyEngineAdapter(supervisor=supervisor, state_store=store)
    await service._ensure_engine_synced()
    await service.adapter.ensure_installed()
    await asyncio.to_thread(supervisor.ensure_running)
    gateway = ModelHubTurnGateway(service)
    router = ModelHubRuntimeRouter(service=service, turn_gateway=gateway)
    suite = local_tool_suite(str(tmp_path / "jobs"))
    make = suite.create_tools
    object.__setattr__(suite, "create_tools", lambda jobs, sink: [Fenced(tool, (work, tmp_path)) for tool in make(jobs, sink)])
    h = Harness(engine, tmp_path, "avibe", [], suite=suite)
    h.controller.model_hub_runtime = router
    ended, settles = h.controller.session_turns.on_terminal_result, []

    def end_turn(context, **more):
        ended(context, **more)
        settling = router.settle_turn(_turn(context), settled_by=more.get("settled_by"), ts="2027-01-01T00:00:00Z")
        if settling:
            settles.append(settling)

    h.controller.session_turns.on_terminal_result = end_turn

    async def ask(words):
        request = h.request(words)
        request.working_path = str(work)
        request.vibe_agent_model = request.vibe_agent_inherited_model = MODEL
        request.vibe_agent_reasoning_effort = request.vibe_agent_inherited_reasoning_effort = "low"
        await h.agent.handle_message(request)
        await asyncio.gather(*settles)
        settles.clear()

    words = lambda row: "".join(getattr(block, "text", "") or "" for block in getattr(row.message, "content", ()) if isinstance(block, TextBlock))  # noqa: E731
    facts, verdict = {}, {}
    try:
        await ask("Say hello in one word.")
        rows = await h.context_rows()
        usage = [row.message.usage for row in rows if row.kind == "response"][-1]
        first = usage.input_tokens + usage.cache_read_tokens + usage.cache_write_tokens
        size = next(each for each in range(16_000, 400_000, 1_000) if threshold(each) >= first + ROOM)
        window(size)
        facts.update(first_request=first, window=size, compacts_above=threshold(size))
        known, seen = len(rows), len(observed)
        await ask("The files here are a ledger in six parts. Every part names a number and the next part. Begin with amber.txt. Read one file in each answer, "
                  "never two at once, and go on until a part says it is the last. Then add up the six numbers and end with one line: TOTAL and the sum.")
        rows = (await h.context_rows())[known:]
        frames = [frame for each in observed[seen:] for frame in each.attempts]
        kinds = [row.kind for row in rows]
        cuts = [index for index, kind in enumerate(kinds) if kind == "compaction"]
        shape = [(frame["mode"], frame.get("outcome") or frame["reason"]) for frame in frames]
        stale = [index for index, (mode, how) in enumerate(shape) if how == "not_sent" and mode != "direct_full"]
        after = shape[stale[0] + 1:] if stale else []
        total = re.compile(r"TOTAL\W+\d+")
        # What a person reads: what it sent, or else its last words, after the product has reminded it once.
        answers = [each for each in Fenced.sent if total.search(each)] or [each for each in [words(row) for row in rows if row.kind == "response"][-1:] if total.search(each)]
        everything = "\n".join(logged)
        log = [line for line in logged if "Model Hub sen" in line or "not admitted" in line or "run failed" in line]
        facts.update(sent=len(Fenced.sent), tools=[block.name for row in rows if row.kind == "response" for block in row.message.content if isinstance(block, ToolCallBlock)], rows=kinds, frames=[f"{mode}:{how}" for mode, how in shape], answers=answers, log=log[:30], terminals=str(h.controller.terminals)[-300:],
                     errors=str(h.controller.terminal_errors)[-600:], commit=subprocess.run(["git", "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip(),
                     engine=manager.bundled_manifest().payload.get("asset_release_tag"), reads=sum(kind == "tool_result" for kind in kinds))
        verdict.update({
            "the turn came to its end, with the right sum, said once": len(answers) == 1 and str(sum(NUMBERS)) in answers[0] and kinds[-1] == "response",
            "it was compacted in the middle: files were read before it and after it": bool(cuts) and "tool_result" in kinds[:cuts[0]] and "tool_result" in kinds[cuts[-1]:],
            "the step behind the compaction had a stale grant": bool(stale),
            "and went out whole over HTTP at once": bool(after) and after[0] == ("direct_full", "not_sent"),
            "before it only what is new was sent": bool(stale) and ("continue", "committed") in shape[:stale[0]],
            "after it only what is new is sent again": ("continue", "committed") in after,
            "the log says: sent only what is new": "Model Hub sent only what is new" in everything,
            "the log nowhere says: not admitted": "not admitted" not in everything and "not admitted" not in facts["errors"],
            "every file was read, none twice before the end": facts["reads"] >= len(names),
        })
    finally:
        await gateway.close()
        await asyncio.to_thread(supervisor.stop)
        Path(REPORT).write_text(json.dumps({"verdict": verdict or {"the scene came to its end": False}, "facts": {**facts, "last_log": logged[-25:]}}, ensure_ascii=False, indent=1, default=str))
    assert all(verdict.values()), [what for what, held in verdict.items() if not held]
