"""Google's "quota used up" answer through the pinned engine, and a real chat that waits for its reset.

The Google endpoints are loopback stand-ins that send the subscription's own 429 body. Only the
engine can show what it leaves of that body, and only the service that the chat goes on by itself.
"""

from __future__ import annotations

import json
import threading
import time
from contextlib import contextmanager
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from core.handlers.model_hub.classification import classify_outcome
from core.handlers.model_hub.retry import quota_reset_evidence
from core.speaking_texts import UNHEARD_LINE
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
CUT_FACT = "ran out before it finished"  # The continuation's own sentence (storage/quota_continuations.py).
NOT_SAID = UNHEARD_LINE.partition("{")[0]  # What a Turn is asked once more that only wrote its answer (core/closing_slip.py).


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
    asked: list[tuple[float, str, str]] = []  # When, with which key, and the whole request.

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
            body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            if "fetchAvailableModels" in self.path:
                self._send(200, "application/json", json.dumps({"models": {MODEL: {}}}).encode())
                return
            asked.append((time.time(), self.headers.get("x-goog-api-key") or self.path, body.decode()))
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


class _GoogleChat:
    """One Vibey chat in a real service whose only Sources are the stand-in Google."""

    def __init__(self, app, root, sources):
        self.client = client = app.client
        _install_engine(app)
        hops = []
        for number in range(1, sources + 1):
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
        self.id = _ok(client.post("/api/sessions", {
            "project_id": project["id"], "agent_name": "quota-e2e", "model": "quota-chat"}), 201)["id"]

    def say(self, text):
        _ok(self.client.post(f"/api/sessions/{self.id}/messages", {"text": text}), 202)

    def rows(self, kind):
        found = _ok(self.client.get(f"/api/sessions/{self.id}/messages?tail=1"))["messages"]
        return [row for row in found if row["type"] == kind]

    def session(self):
        return _ok(self.client.get(f"/api/sessions/{self.id}"))

    def waits_until(self, moment):
        """Whether it waits for its quota, with this time."""
        session = self.session()
        if session["agent_status"] != "waiting_for_quota" or not session["waiting_for_quota"].get("reset_at"):
            return False
        return abs(_moment(session["waiting_for_quota"]["reset_at"]) - moment) < 5

    def sources(self):
        return [source["state"] for source in _ok(self.client.get("/api/models/sources"))["sources"]]


def _asked_to_say_it(body):
    """Whether this request is that second one. The line stays in the memory, so only the newest input tells."""
    return NOT_SAID in json.dumps(json.loads(body)["contents"][-1], ensure_ascii=False)


def _moment(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()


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
        chat = _GoogleChat(app, root, sources=2)
        asked.clear()
        reset_at.clear()
        chat.say("hello")
        _await(lambda: reset_at and chat.waits_until(reset_at[0]), what="the chat to wait for its quota", seconds=60)
        assert len(chat.rows("notify")) == 1 and not chat.rows("result"), app.diagnostics()
        # Each Source was asked, and rests with Google's time on the Models page.
        states = chat.sources()
        assert [state["detail_key"] for state in states] == ["models.source.cooldown.quota_exhausted"] * 2, states
        assert all(abs(_moment(state["retry_at"]) - reset_at[0]) < 5 for state in states)

        _await(lambda: chat.rows("result"), what="the chat to go on by itself", seconds=RESET_SECONDS + 120)
        # Each key was refused once. Only a title request already on its way may still follow at once.
        first = {}
        for at, key, _body in asked:
            first.setdefault(key, at)
        assert len(first) == 2, asked
        assert all(at < first[key] + 2 or at >= reset_at[0] - 1 for at, key, _body in asked), asked
        assert [row["text"] for row in chat.rows("result")] == ["Answer: 上海"], app.diagnostics()
        assert len(chat.rows("notify")) == 1, app.diagnostics()


def test_a_person_who_writes_in_the_waiting_chat_asks_google_once(tmp_path, model_hub_app_factory):
    """MH-PERSON-ASKS-008: refused, he hears the new time and the wait stands; answered, the cut work goes on after it."""
    reset_at = [time.time() + 5 * 86400]

    def answer():
        if reset_at:
            return 429, "application/json", json.dumps(_used_up(f"{reset_at[0] - time.time():.3f}s")).encode()
        return 200, "text/event-stream", _sse(GOOGLE_RESPONSE)

    with _google(answer) as (root, asked), _engine_app(model_hub_app_factory) as app:
        chat = _GoogleChat(app, root, sources=1)

        def questions():
            return [body for _at, _key, body in asked if "You are a title generator" not in body]

        chat.say("the long work")
        _await(lambda: chat.waits_until(reset_at[0]), what="the chat to wait for its quota", seconds=60)
        assert len(chat.rows("notify")) == 1 and not chat.rows("result"), app.diagnostics()

        asked.clear()
        reset_at[0] = time.time() + 3 * 86400
        chat.say("are you there")
        _await(lambda: chat.waits_until(reset_at[0]), what="the wait to stand with the new time", seconds=60)
        time.sleep(3)  # A repeat or a second line would still count.
        assert len(questions()) == 1 and not chat.rows("result"), app.diagnostics()
        assert len(chat.rows("notify")) == 2 and chat.waits_until(reset_at[0]), app.diagnostics()
        assert abs(_moment(chat.sources()[0]["retry_at"]) - reset_at[0]) < 5

        asked.clear()
        reset_at.clear()
        chat.say("and now")
        # His own answer, and after it the cut work, by itself and long before the time Google had named.
        _await(lambda: len(chat.rows("result")) == 2, what="his answer and the cut work", seconds=120)
        time.sleep(5)
        # The stand-in only writes its answers, so behind each comes the request to say it. Nothing else is asked twice.
        assert [_asked_to_say_it(body) for body in questions()] == [False, True, False, True], app.diagnostics()
        assert len(chat.rows("result")) == 2, app.diagnostics()
        his, _, cut_work, _ = questions()
        assert "and now" in his and CUT_FACT not in his and CUT_FACT in cut_work, app.diagnostics()
        assert chat.session()["agent_status"] == "idle" and len(chat.rows("notify")) == 2, app.diagnostics()
