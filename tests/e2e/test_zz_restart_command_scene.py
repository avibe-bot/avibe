"""The service is restarted while a real program is in the middle of a command. What goes on, what is read, what ran twice?

The loopback model is the worst one: it runs the command whenever the history holds the request without a result for it.
"""

import json
import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from tests.e2e.drivers import mock_llm_upstream as upstream
from tests.e2e.row_agy import AgyChat, Gemini, vendor_url
from tests.e2e.row_evidence import kept
from tests.e2e.row_windows import KILL, factory, left_over  # noqa: F401 -- a fixture
from tests.e2e.test_model_hub_refused_key import PROGRAMS, _Chat, _ok
from tests.e2e.test_model_hub_runtime import _engine_app
from tests.e2e.test_model_hub_sources import _configure_protocol

pytestmark = pytest.mark.e2e_model_hub
_plain = upstream._stream_frames
COMMAND = {"text": "", "calls": 0}
SAID = {"command": "run-it now", "output": "write-long now", "subagent": "by-subagent now"}


def _tool(body):
    for tool in body.get("tools") or []:
        name = tool.get("name") or (tool.get("function") or {}).get("name")
        if name in ("Bash", "bash", "exec_command", "shell_command", "shell"):
            return name
    return None


class _Slow(list):
    """Frames that stop for 25 s after the first words, once."""

    pause = 0

    def __getitem__(self, key):
        got = _Slow(super().__getitem__(key))
        got.pause = self.pause
        return got

    def __iter__(self):
        for count, frame in enumerate(super().__iter__(), start=1):
            yield frame
            if count == self.pause:
                COMMAND["writing"] = True
                if not COMMAND.get("linger"):
                    with open(COMMAND["effects"], "a") as effects:
                        effects.write("start\n")
                time.sleep(25)


def _frames(protocol, body):
    raw = json.dumps(body.get("messages") or body.get("input") or [])
    done = any(mark in raw for mark in ('"tool_result"', '"function_call_output"', '"role": "tool"'))
    name, tools = _tool(body), [tool.get("name") or (tool.get("function") or {}).get("name") for tool in body.get("tools") or []]
    if "write-long" in raw and name and not COMMAND["calls"]:
        COMMAND["calls"] += 1
        frames = _Slow(_plain(protocol, body))
        frames.pause = {"anthropic": 3, "openai_responses": 4, "openai_chat": 2}[protocol]
        return frames
    if COMMAND.get("linger") and "behind-it" in raw and name and not COMMAND.get("writing"):  # The owner-stop scene's.
        frames = _Slow(_plain(protocol, body))
        frames.pause = {"anthropic": 3, "openai_responses": 4, "openai_chat": 2}[protocol]
        return frames
    child = "by-subagent" in raw and "task" in tools
    if not (child or "run-it" in raw) or done or name is None:
        return _plain(protocol, body)
    text = COMMAND["text"]
    if child:
        name, call, args = "task", "call_task_1", {"description": "Run it", "prompt": "run-it in the child", "subagent_type": "general"}
    else:
        COMMAND["calls"] += 1
        call = f"call_run_{COMMAND['calls']}"
        args = {"exec_command": {"cmd": text, "yield_time_ms": 30000}, "shell": {"command": ["bash", "-lc", text], "timeout_ms": 90000},
                "shell_command": {"command": text, "timeout_ms": 90000}}.get(name, {"command": text, "description": "Run it", "timeout": 90000})
    model = body.get("model")
    if protocol == "anthropic":
        start, *_rest, stop = _plain(protocol, body)
        return [start,
                upstream._sse("content_block_start", {"type": "content_block_start", "index": 0, "content_block": {
                    "type": "tool_use", "id": call.replace("call", "toolu"), "name": name, "input": {}}}),
                upstream._sse("content_block_delta", {"type": "content_block_delta", "index": 0, "delta": {
                    "type": "input_json_delta", "partial_json": json.dumps(args)}}),
                upstream._sse("content_block_stop", {"type": "content_block_stop", "index": 0}),
                upstream._sse("message_delta", {"type": "message_delta", "delta": {"stop_reason": "tool_use", "stop_sequence": None},
                                                "usage": {"output_tokens": 5}}), stop]
    if protocol == "openai_responses":
        item = {"type": "function_call", "id": f"fc_{call}", "call_id": call, "name": name, "arguments": json.dumps(args), "status": "completed"}
        response = {"id": "resp_1", "object": "response", "model": model}
        return [upstream._sse("response.created", {"type": "response.created", "sequence_number": 0, "response": {**response, "status": "in_progress", "output": []}}),
                upstream._sse("response.output_item.added", {"type": "response.output_item.added", "sequence_number": 1, "output_index": 0, "item": item}),
                upstream._sse("response.output_item.done", {"type": "response.output_item.done", "sequence_number": 2, "output_index": 0, "item": item}),
                upstream._sse("response.completed", {"type": "response.completed", "sequence_number": 3, "response": {
                    **response, "status": "completed", "output": [item], "usage": {"input_tokens": 3, "output_tokens": 2, "total_tokens": 5}}})]
    common = {"id": "chatcmpl_1", "object": "chat.completion.chunk", "created": upstream.FIXED_CREATED_AT, "model": model}

    def chunk(delta, reason=None):
        return upstream._sse(None, {**common, "choices": [{"index": 0, "delta": delta, "finish_reason": reason}]})

    return [chunk({"role": "assistant"}), chunk({"tool_calls": [{"index": 0, "id": call, "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}]}),
            chunk({}, "tool_calls"), upstream._sse(None, "[DONE]")]


class _DirectOpenCode(_Chat):
    """OpenCode with a provider of its own, not through the Model Hub."""

    def __init__(self, app, url, gateway_log):
        self.client, self.log, self.program = app.client, gateway_log, PROGRAMS["opencode-messages"]
        cli = self.program.cli_path()
        for folder in {Path(app.env["HOME"]) / ".config", Path(app.env.get("XDG_CONFIG_HOME") or Path(app.env["HOME"]) / ".config")}:
            (folder / "opencode").mkdir(parents=True, exist_ok=True)
            (folder / "opencode" / "opencode.json").write_text(json.dumps({"provider": {"anthropic": {
                "options": {"baseURL": f"{url}/v1", "apiKey": "made-up-key"}}}}))
        listed = subprocess.run([cli, "models", "anthropic"], env=app.env, cwd=app.runtime_root, capture_output=True, text=True, timeout=90)
        models = [line.strip() for line in listed.stdout.splitlines() if line.startswith("anthropic/")]
        print("MID opencode-direct models", listed.returncode, models[-6:], listed.stderr[-200:], flush=True)
        model = next((m for m in models if "sonnet" in m), models[-1])
        _ok(self.client.post("/api/config", {"agents": {"opencode": {"enabled": True, "cli_path": cli}}}))
        print("MID opencode-direct mode", self.client.patch("/api/models/agents/opencode/mode", {"mode": "direct"}).status, flush=True)
        _ok(self.client.post("/api/agents", {"name": "oc-direct", "backend": "opencode", "model": model, "system_prompt": "Reply."}))
        project = _ok(self.client.post("/api/projects", {"folder_path": str(app.runtime_root), "display_name": "Direct E2E"}), 201)
        self.id = _ok(self.client.post("/api/sessions", {"project_id": project["id"], "agent_name": "oc-direct", "model": model}), 201)["id"]


@pytest.mark.parametrize("time_", range(1, 1 + int(os.environ.get("TIMES", "1"))), ids=lambda n: f"run{n}")
@pytest.mark.parametrize("name", ["claude", "codex", "opencode-responses", "opencode-messages", "opencode-direct", "antigravity", "vibey"])
@pytest.mark.parametrize("way", ["stopped", "killed"])
@pytest.mark.parametrize("what", ["command", "output", "subagent"])
def test_restart_in_a_command(tmp_path, factory, mock_llm_upstream, monkeypatch, name, way, what, time_):
    if sys.platform == "win32" and way == "stopped":
        pytest.skip("Windows has no signal that asks the service to stop")
    if what == "subagent" and not name.startswith("opencode"):
        pytest.skip("only OpenCode's subagents ask from a session of their own here")
    monkeypatch.setattr(upstream, "_stream_frames", _frames)
    log, effects = tmp_path / "gateway.jsonl", tmp_path / "effects.txt"
    COMMAND.update(text=f"echo start >> {effects.as_posix()}; sleep 25; echo end >> {effects.as_posix()}; echo the-output", calls=0, effects=str(effects))

    def prepare(app):
        app.env["AVIBE_E2E_GATEWAY_LOG"] = str(log)
        Path(app.env["CODEX_HOME"]).mkdir(parents=True, exist_ok=True)
        if sys.platform == "darwin":  # Never a keychain, not even a hosted one.
            app.env.update(AVAULT_STORE="file", AVAULT_HOME=str(tmp_path / "vault"))
        if node := shutil.which("node"):
            app.env["PATH"] = os.pathsep.join((app.env["PATH"], str(Path(node).parent)))

    def show(key, value):
        print("MID", what, name, way, f"run{time_}", key, json.dumps(value, ensure_ascii=False), flush=True)

    with _engine_app(factory, before_start=prepare) as app, kept(app, f"{what} {name} {way}"):
        agy = name == "antigravity"
        if agy:
            chat = AgyChat(app, vendor_url(COMMAND), log)
        elif name == "opencode-direct":
            _configure_protocol(mock_llm_upstream, "anthropic", models=[{"id": "mock-model"}])
            chat = _DirectOpenCode(app, mock_llm_upstream.url, log)
        else:
            chat = _Chat(app, mock_llm_upstream, PROGRAMS[name], log)

        def vendor():
            return list(Gemini.asked) if agy else mock_llm_upstream.requests()

        def state():
            return app.client.get(f"/api/sessions/{chat.id}/turn-state").json().get("foreground")

        def rows():
            return [(r["type"], (r["text"] or "")[:170]) for r in _ok(app.client.get(f"/api/sessions/{chat.id}/messages?tail=1"))["messages"]]

        def ran():
            return effects.read_text().split() if effects.exists() else []

        show("healthy", chat.say("healthy")["rows"])
        _ok(app.client.post(f"/api/sessions/{chat.id}/messages", {"text": SAID[what]}), 202)
        end = time.time() + 60
        while not ran() and time.time() < end:
            time.sleep(0.2)
        show("the command runs", [ran(), state()])
        if not ran():
            print(app.diagnostics()[-4000:], flush=True)
            show("asked", [json.dumps(r["body"])[-600:] for r in vendor()][-2:])
        assert ran() == ["start"] and state() == "running"
        time.sleep(3)
        _ok(app.client.post(f"/api/sessions/{chat.id}/messages", {"text": "behind-it"}), 202)
        asked, began = len(vendor()), time.time()
        app._controller.send_signal(KILL if way == "killed" else signal.SIGTERM)
        try:
            app._controller.wait(90)
        except subprocess.TimeoutExpired:
            show("stop", "not within 90 s")
        show("stop took", round(time.time() - began, 1))
        show("ran when it was down", ran())
        app.restart_controller()
        seen = []
        while time.time() < began + (220 if os.environ.get("OLD") else 100):
            now = [round(time.time() - began, 1), state(), ran(), len(rows())]
            if not seen or seen[-1][1:] != now[1:]:
                seen.append(now)
            if seen[-1][1] == "idle" and time.time() > max(began + 50, began + seen[-1][0] + 20):
                break
            time.sleep(0.5)
        show("after", seen)
        told = rows()
        show("rows", told)
        queued = app.client.get(f"/api/sessions/{chat.id}/queue").json().get("queued", [])
        show("queued", [(q.get("text"), q.get("unsent"), q.get("requires_explicit_retry")) for q in queued])
        show("asked the model again", [{"tail": json.dumps(r["body"].get("messages") or r["body"].get("input") or "")[-260:]} for r in vendor()[asked:]])
        show("the command was asked for", COMMAND["calls"])
        show("ran in all", ran())
        following = chat.say("and the next one")["rows"]
        show("next", following)
        left = left_over(effects.as_posix())
        show("left over", left)
        for path in (*app.logs.glob("*.log"), *(app.avibe_home / "logs").glob("*.log")):
            for line in path.read_text(errors="replace").splitlines():
                if "OCPROBE" in line:  # A scratch commit may write what it sees.
                    print(line[:900], flush=True)

        # Vibey's work outlives the service, OpenCode's only a crash. Through the Hub a crash takes OpenCode's gateway
        # away: its command ends, then the Turn is told as interrupted. Before that repair (order 24629) a raw connection
        # error stood there after a minute; OLD=1 accepts it.
        survives = name == "vibey" or (way == "killed" and name.startswith("opencode"))
        hub_crash = way == "killed" and name in ("opencode-responses", "opencode-messages")
        at = [index for index, (_kind, words) in enumerate(told) if words in (SAID[what], "behind-it")]
        assert len(at) == 2 and [kind for kind, _ in told[at[1]:]] == ["user", "result"], "the waiting one is answered"
        endings = [(kind, words) for kind, words in told[at[0] + 1:at[1]] if kind in ("notify", "result")]
        assert len(endings) == 1, "told once"
        (kind, words), = endings
        cut_off = kind == "notify" and "This turn was interrupted" in words
        assert (cut_off or (os.environ.get("OLD") and "ECONNREFUSED" in words)) if hub_crash else kind == "result" if survives else cut_off
        if what != "output":
            assert COMMAND["calls"] == 1 and ran() == (["start", "end"] if survives else ["start"])
        assert queued == [] and left == [] and seen[-1][1] == "idle"
        assert [kind for kind, _ in following] == ["result"]
        remembers = max((json.dumps(r["body"]) for r in vendor() if "and the next one" in json.dumps(r["body"])), key=len)
        show("remembers", [word for word in ("healthy", SAID[what], "the-output", "behind-it") if word in remembers])
        assert all(word in remembers for word in ("healthy", SAID[what], "behind-it")), "the same conversation"
