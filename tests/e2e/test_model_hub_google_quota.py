"""Google's "quota used up" answer through the pinned engine, and a real chat that waits for its reset.

The Google endpoints are loopback stand-ins that send the subscription's own 429 body. Only the
engine can show what it leaves of that body, and only the service that the chat goes on by itself.
"""

from __future__ import annotations

import json
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from core.handlers.model_hub.classification import classify_outcome
from core.handlers.model_hub.retry import quota_reset_evidence
from tests.e2e.test_model_hub_engine_contract import _antigravity_grant, _await
from tests.e2e.test_model_hub_refused_key import _ok
from tests.e2e.test_model_hub_runtime import _engine_app, _install_engine, _isolated_engine_adapter
from tests.test_model_hub_google import GOOGLE_RESPONSE, _sse
from vibe.model_hub_runtime.client import EngineClient
from vibe.model_hub_runtime.state import SourceRecord

pytestmark = pytest.mark.e2e_model_hub

MODEL = "gemini-3-flash"
# Longer than the shortest rest of a used-up Source (300 s), so Google's own time decides.
RESET_SECONDS = 320


def _used_up(delay: str) -> dict:
    rpc = "type.googleapis.com/google.rpc."
    return {"error": {
        "code": 429, "status": "RESOURCE_EXHAUSTED",
        "message": "Individual quota reached. Please upgrade your subscription to increase your limits.",
        "details": [
            {"@type": rpc + "ErrorInfo", "reason": "QUOTA_EXHAUSTED", "domain": "cloudcode-pa.googleapis.com"},
            {"@type": rpc + "RetryInfo", "retryDelay": delay},
        ],
    }}


@contextmanager
def _google(answer):
    """Google on loopback. ``answer()`` gives the status, type and body of one generation."""
    asked: list[tuple[float, str]] = []  # When, and with which key.

    class Handler(BaseHTTPRequestHandler):
        def _send(self, status, kind, body):
            self.send_response(status)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):  # noqa: N802 - http.server API
            if not self.headers.get("x-goog-api-key"):
                # Only a listing that asks for a key proves one, and a Source is saved on that proof.
                self._send(403, "application/json", b'{"error":{"code":403,"status":"PERMISSION_DENIED","message":"key"}}')
                return
            self._send(200, "application/json", json.dumps({"models": [
                {"name": f"models/{MODEL}", "supportedGenerationMethods": ["generateContent"]},
            ]}).encode())

        def do_POST(self):  # noqa: N802 - http.server API
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            if "fetchAvailableModels" in self.path:
                self._send(200, "application/json", json.dumps({"models": {MODEL: {}}}).encode())
                return
            asked.append((time.time(), self.headers.get("x-goog-api-key") or self.path))
            self._send(*answer())

        def log_message(self, *args):
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}", asked
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


@pytest.mark.parametrize("frontend, reason, reset", [
    ("google", "quota_exhausted", 8765),
    ("openai_chat", "quota_exhausted", 8765),
    ("openai_responses", "quota_exhausted", 8765),
    # The engine rebuilds a Claude error from type and message, so nothing machine-readable is left.
    ("anthropic", "rate_limited", None),
])
async def test_the_engine_hands_on_a_used_up_subscription(tmp_path, monkeypatch, frontend, reason, reset):
    prefix, name = "avibe-" + "a" * 24, "antigravity-quota-fixture.json"
    body = json.dumps(_used_up("8765s")).encode()
    with (
        _google(lambda: (429, "application/json", body)) as (root, asked),
        _isolated_engine_adapter(
            tmp_path, monkeypatch, extra_engine_env={"ANTIGRAVITY_MODEL_ENDPOINT_URL": root},
        ) as adapter,
    ):
        adapter.state_store.write_oauth_auth_file(name, _antigravity_grant(root, prefix=prefix))
        client = EngineClient(adapter.supervisor.ensure_running())
        _await(
            lambda: any(item.get("name") == name
                        for item in client.management_request("GET", "/auth-files").get("files") or []),
            what="antigravity grant listed",
        )
        source = SourceRecord(
            source_id="src_gemini0001", vendor="gemini", protocol="google", base_url=None,
            credential_ref="cred_gemini0001", allowed_origins=(), model_ids=(MODEL,), prefix=prefix,
        )
        words = {
            "google": {"contents": [{"role": "user", "parts": [{"text": "hello"}]}]},
            "openai_responses": {"input": "hello"},
            "openai_chat": {"messages": [{"role": "user", "content": "hello"}]},
            "anthropic": {"max_tokens": 64, "messages": [{"role": "user", "content": "hello"}]},
        }[frontend]
        handle = await client.invoke(source, MODEL, words, stream=True, request_protocol=frontend)
        outcome = await handle.outcome()
        await handle.close_stream()
    assert asked and outcome.http_status == 429, outcome
    decision = classify_outcome(outcome)
    proved = quota_reset_evidence(decision, outcome)
    seconds = proved and round((proved - outcome.response_received_at).total_seconds())
    assert (decision.reason, seconds) == (reason, reset), outcome


def test_a_chat_with_every_google_source_used_up_goes_on_by_itself(tmp_path, model_hub_app_factory):
    """MH-RETRY-ADVICE-006: one waiting line with Google's time, no request until then, and then the answer."""
    reset_at: list[float] = []

    def answer():
        if not reset_at:
            reset_at.append(time.time() + RESET_SECONDS)
        left = reset_at[0] - time.time()
        if left > 0:
            return 429, "application/json", json.dumps(_used_up(f"{left:.3f}s")).encode()
        return 200, "text/event-stream", _sse(GOOGLE_RESPONSE)

    with _google(answer) as (root, asked), _engine_app(model_hub_app_factory) as app:
        client = app.client
        _install_engine(app)
        hops = []
        for number in (1, 2):
            source = _ok(client.post("/api/models/sources", {
                "kind": "api_key", "vendor": "custom", "protocol": "google", "display_name": f"Google {number}",
                "base_url": root, "key": f"synthetic-google-{number}", "client_nonce": f"scn_01j5w8z7p4n6q2r{number}",
            }), 201)["source"]
            hops.append({"source_id": source["id"], "model_id": MODEL})
        agents = "/api/models/agents/vibey"
        baseline = _ok(client.get(f"{agents}/models"))["agent"].get("catalog_models") or []
        _ok(client.put(f"{agents}/models", {
            "baseline": baseline, "models": [*baseline, {"id": "quota-chat", "origin": "manual"}],
        }))
        _ok(client.put(f"{agents}/chain?model=quota-chat", {"hops": hops}))
        _ok(client.post("/api/agents", {
            "name": "quota-e2e", "backend": "vibey", "model": "quota-chat", "system_prompt": "Reply."}))
        project = _ok(client.post("/api/projects", {
            "folder_path": str(app.runtime_root), "display_name": "Google quota E2E"}), 201)
        chat = _ok(client.post("/api/sessions", {
            "project_id": project["id"], "agent_name": "quota-e2e", "model": "quota-chat"}), 201)["id"]
        asked.clear()
        reset_at.clear()

        def rows(kind):
            found = _ok(client.get(f"/api/sessions/{chat}/messages?tail=1"))["messages"]
            return [row for row in found if row["type"] == kind]

        def waiting():
            session = _ok(client.get(f"/api/sessions/{chat}"))
            return session["agent_status"] == "waiting_for_quota" and session["waiting_for_quota"]

        _ok(client.post(f"/api/sessions/{chat}/messages", {"text": "hello"}), 202)
        wait = _await(waiting, what="the chat to wait for its quota", seconds=60)
        named = datetime.fromisoformat(wait["reset_at"].replace("Z", "+00:00")).astimezone(timezone.utc).timestamp()
        assert abs(named - reset_at[0]) < 5, wait
        assert len(rows("notify")) == 1 and not rows("result"), app.diagnostics()
        # Each Source was asked, and rests with Google's time on the Models page.
        states = [source["state"] for source in _ok(client.get("/api/models/sources"))["sources"]]
        assert [state["detail_key"] for state in states] == ["models.source.cooldown.quota_exhausted"] * 2, states
        assert all(abs(datetime.fromisoformat(state["retry_at"]).timestamp() - reset_at[0]) < 5 for state in states)

        _await(lambda: rows("result"), what="the chat to go on by itself", seconds=RESET_SECONDS + 120)
        # Each key was refused once. Only a title request already on its way may still follow at once.
        first = {}
        for at, key in asked:
            first.setdefault(key, at)
        assert len(first) == 2, asked
        assert all(at < first[key] + 2 or at >= reset_at[0] - 1 for at, key in asked), asked
        assert [row["text"] for row in rows("result")] == ["Answer: 上海"], app.diagnostics()
        assert len(rows("notify")) == 1, app.diagnostics()
