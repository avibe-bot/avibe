"""A provider refuses its only key: what each real program makes of the gateway's refusal.

The service, the pinned engine and the programs are real; the provider is the loopback mock.
A program that repeats a refused request keeps the person waiting for a sentence that is ready.
"""

from __future__ import annotations

import json
import os
import shutil
import time
from dataclasses import dataclass
from pathlib import Path

import pytest

from config.v2_config import model_hub_fixed_menu_ids
from tests.e2e.test_model_hub_runtime import _engine_app, _install_engine
from tests.e2e.test_model_hub_sources import _configure_protocol, _create_source, _require_key

pytestmark = pytest.mark.e2e_model_hub

SOURCE = "Refused account"
RIGHT_KEY = "sk-model-hub-e2e-put-right"
# Bounds of the person's wait, from sending a message to the stored sentence.
SENTENCE_SECONDS = 10
GATEWAY_REQUESTS = 3
QUIET_SECONDS = 3
OVER = {"idle", "failed"}  # What the chat shows once a Turn has ended.


@dataclass(frozen=True)
class Program:
    backend: str
    model: str
    upstream: str
    native: str | None = None

    def cli_path(self) -> str | None:
        if self.backend == "vibey":
            return None
        if self.backend == "claude":
            import claude_agent_sdk

            return str(Path(claude_agent_sdk.__file__).parent / "_bundled" / "claude")
        binary = shutil.which(self.backend)
        if binary is None:
            pytest.skip(f"{self.backend} executable is unavailable")
        return binary


# OpenCode speaks Responses or Messages to the gateway, never Chat Completions; there it is the provider's protocol.
PROGRAMS = {
    "vibey": Program("vibey", "refused-chat", "openai_chat"),
    "claude": Program("claude", "claude-opus-5", "anthropic"),
    "codex": Program("codex", model_hub_fixed_menu_ids("codex")[0], "openai_responses"),
    "opencode-responses": Program("opencode", "refused-responses", "openai_chat", "openai_responses"),
    "opencode-messages": Program("opencode", "refused-messages", "anthropic", "anthropic"),
}


def _ok(response, status=200):
    assert response.status == status, response.json()
    return response.json()


class _Chat:
    """One chat with one program, whose only provider is the mock."""

    def __init__(self, app, upstream, program: Program, gateway_log: Path):
        self.client, self.log, self.program = app.client, gateway_log, program
        cli_path = program.cli_path()
        if cli_path is not None:
            _ok(self.client.post("/api/config", {"agents": {program.backend: {"enabled": True, "cli_path": cli_path}}}))
        _install_engine(app)
        _configure_protocol(upstream, program.upstream, models=[{"id": "mock-model"}])
        self.source, _ = _create_source(
            app, upstream, protocol=program.upstream, display_name=SOURCE,
            extra=None if program.upstream == "anthropic" else {"base_url": f"{upstream.url}/v1"},
        )
        agents = f"/api/models/agents/{program.backend}"
        if program.backend in {"vibey", "opencode"}:
            baseline = _ok(self.client.get(f"{agents}/models"))["agent"].get("catalog_models") or []
            row = {"id": program.model, "origin": "manual"}
            if program.native:
                row["native_protocol"] = program.native
            _ok(self.client.put(f"{agents}/models", {"baseline": baseline, "models": [*baseline, row]}))
        if program.backend != "vibey":
            _ok(self.client.patch(f"{agents}/mode", {"mode": "hub"}))
        _ok(self.client.put(f"{agents}/chain?model={program.model}",
                            {"hops": [{"source_id": self.source["id"], "model_id": "mock-model"}]}))
        _ok(self.client.post("/api/agents", {
            "name": "refused-key-e2e", "backend": program.backend, "model": program.model, "system_prompt": "Reply."}))
        project = _ok(self.client.post("/api/projects", {
            "folder_path": str(app.runtime_root), "display_name": "Refused key E2E"}), 201)
        self.id = _ok(self.client.post("/api/sessions", {
            "project_id": project["id"], "agent_name": "refused-key-e2e", "model": program.model}), 201)["id"]

    def _new_rows(self, seen):
        rows = _ok(self.client.get(f"/api/sessions/{self.id}/messages?tail=1"))["messages"]
        return [row for row in rows if row["id"] not in seen and row["type"] in {"result", "notify"}]

    def say(self, text, *, within=60):
        """Send a message, wait for its end, and return what the person got and what it cost."""
        seen = {row["id"] for row in self._new_rows(())}
        asked = len(self.requests())
        sent = time.time()
        _ok(self.client.post(f"/api/sessions/{self.id}/messages", {"text": text}), 202)
        told = None
        while time.time() < sent + within:
            if told is None and self._new_rows(seen):
                told = time.time()
            if told is not None and _ok(self.client.get(f"/api/sessions/{self.id}"))["agent_status"] in OVER:
                break
            time.sleep(0.05)
        over = time.time()
        time.sleep(QUIET_SECONDS)  # A second sentence or a late repeat still counts.
        requests = [row for row in self.requests()[asked:] if not row["title"]]
        assert {row["backend"] for row in requests} <= {self.program.backend}, requests
        rows = self._new_rows(seen)
        return {
            "rows": [(row["type"], row["text"]) for row in rows],
            "steps": [row["metadata"].get("failure_next_step") for row in rows],
            "statuses": [row["status"] for row in requests],
            "sentence_after": round(told - sent, 1) if told else None,
            "first_request_after": round(requests[0]["at"] - sent, 1) if requests else None,
            "over_after": round(over - sent, 1),
            "status": _ok(self.client.get(f"/api/sessions/{self.id}"))["agent_status"],
        }

    def requests(self):
        return [json.loads(line) for line in self.log.read_text().splitlines()] if self.log.exists() else []


@pytest.mark.parametrize("name", PROGRAMS)
def test_a_refused_key_is_said_once_and_soon_and_the_chat_goes_on(
    tmp_path, model_hub_app_factory, mock_llm_upstream, record_property, name,
):
    """MH-REFUSED-KEY-002: found out by the first message, known before the second, put right for the third."""
    program = PROGRAMS[name]
    gateway_log = tmp_path / "gateway.jsonl"

    def log_requests(app):
        app.env["AVIBE_E2E_GATEWAY_LOG"] = str(gateway_log)
        Path(app.env["CODEX_HOME"]).mkdir(parents=True, exist_ok=True)  # Codex starts in no home that is missing.
        if node := shutil.which("node"):  # The Codex that npm installs is a Node script.
            app.env["PATH"] = os.pathsep.join((app.env["PATH"], str(Path(node).parent)))

    with _engine_app(model_hub_app_factory, before_start=log_requests) as app:
        chat = _Chat(app, mock_llm_upstream, program, gateway_log)
        scene = {}

        def say(act):
            scene[act] = chat.say(act)
            record_property(act, json.dumps(scene[act]))
            print("SCENE", name, act, json.dumps(scene[act]))
            return scene[act]

        healthy = say("healthy")
        assert [kind for kind, _ in healthy["rows"]] == ["result"], app.diagnostics()

        _require_key(mock_llm_upstream, RIGHT_KEY)
        found_out, known = say("found_out"), say("known")

        _ok(app.client.put(f"/api/models/sources/{chat.source['id']}/credential", {"key": RIGHT_KEY}))
        put_right = say("put_right")
        if program.backend == "opencode":  # Its title request must be told apart, or it would count as a repeat.
            assert any(row["title"] for row in chat.requests()), chat.requests()

        sentence = (
            f"Model {program.model} is unavailable: {SOURCE}: credential invalid or lacks permission. "
            "Open Models to resolve it."
        )
        # What the provider said is there once: when it said it.
        providers_words = f" Last provider error ({SOURCE}, HTTP 401): invalid API key"
        for act, heard in ((found_out, sentence + providers_words), (known, sentence)):
            assert act["rows"] == [("notify", heard)], scene
            assert act["status"] in OVER and act["steps"] == ["models"], scene
            assert 1 <= len(act["statuses"]) <= GATEWAY_REQUESTS, scene
            assert act["sentence_after"] <= SENTENCE_SECONDS, scene
        assert [kind for kind, _ in put_right["rows"]] == ["result"], scene
        assert put_right["rows"][0][1] == "mock response", scene
