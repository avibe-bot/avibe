"""RC32 Row 3 hosted stand-in verification (#6616 one line of facts, #6645 Task line).

Runs one real Avibe service against two loopback MockLLMUpstream servers
(Anthropic /v1/messages and OpenAI Responses /v1/responses) with zero real keys
and zero egress. Exercises three chats:
  1. Vibey with a Claude model id (Anthropic /v1/messages)
  2. Vibey with a GPT model id (OpenAI Responses /v1/responses)
  3. Claude Code (real bundled claude CLI via Model Hub -> Anthropic /v1/messages)

In each chat, runs 5 inputs (the 4 required kinds + 2nd letter for Point 3):
  1. first_words       - first words of a new chat (+ page bubble & title check)
  2. letter_1          - letter from another Session wanting an answer (vibe send)
  3. letter_2          - second letter of the same kind (Point 3: once in Vibey, every time in Claude Code)
  4. emoji_then_words  - emoji reaction right before user words (+ page bubble check)
  5. self_task         - Task the Session set itself (vibe task add with AVIBE_SESSION_ID=<sid>)

Writes every captured raw HTTP request + structured assertions to ROW3_OUTPUT_PATH
and prints a Markdown summary table to stdout.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import importlib.util
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any

import requests

# Reuse the repo's own loopback MockLLMUpstream directly by file path (used for OpenAI Responses).
TARGET_REPO = Path(os.environ["ROW3_TARGET_REPO"]).resolve()
_upstream_path = TARGET_REPO / "tests/e2e/drivers/mock_llm_upstream.py"
_spec = importlib.util.spec_from_file_location("row3_mock_llm_upstream", _upstream_path)
assert _spec and _spec.loader, f"Cannot load {_upstream_path}"
_mod = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = _mod
_spec.loader.exec_module(_mod)
MockLLMUpstream = _mod.MockLLMUpstream

TOPIC_ADDR_RE = re.compile(r"^\[Topic ([A-Za-z0-9_-]+)/\d+", re.MULTILINE)


class PartnerAnthropicStandin:
    """Loopback Anthropic /v1/messages stand-in that records every raw request.

    - Ordinary chats, Claude Code, Harness letters/tasks, and bare CLI runs receive
      a plain-text SSE answer ("mock response").
    - Partner room turns (`[Topic <addr>/<N>...]`) that expose Vibey's `bash` tool
      emit one real `tool_use` (`printf ... | vibe send <addr>`) so the partner speaks
      into the exact room under `speaks_by_send`, then end the Turn on `tool_result`.
    """

    def __init__(self, *, model_id: str, api_key: str) -> None:
        self.model_id = model_id
        self.api_key = api_key
        self._lock = threading.Lock()
        self._requests: list[dict[str, Any]] = []
        self._seq = 0
        standin = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args: object) -> None:
                pass

            def _authed(self) -> bool:
                xk = self.headers.get("x-api-key") or ""
                auth = self.headers.get("Authorization") or ""
                return xk == standin.api_key or auth == f"Bearer {standin.api_key}"

            def _send_json(self, status: int, obj: dict[str, Any]) -> None:
                raw = json.dumps(obj).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def _send_sse(self, events: list[tuple[str, dict[str, Any]]]) -> None:
                chunks = "".join(
                    f"event: {ev}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"
                    for ev, data in events
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Content-Length", str(len(chunks)))
                self.end_headers()
                self.wfile.write(chunks)

            def do_GET(self) -> None:
                path = self.path.split("?", 1)[0]
                if path in ("/v1/models", "/models"):
                    if not self._authed():
                        self._send_json(401, {"type": "error", "error": {"type": "authentication_error", "message": "bad key"}})
                        return
                    self._send_json(200, {"data": [{"id": standin.model_id, "type": "model"}]})
                    return
                self._send_json(404, {"error": "not_found"})

            def do_POST(self) -> None:
                path = self.path.split("?", 1)[0]
                length = int(self.headers.get("Content-Length") or "0")
                raw_bytes = self.rfile.read(length)
                body = json.loads(raw_bytes.decode("utf-8")) if raw_bytes else {}
                if not self._authed():
                    self._send_json(401, {"type": "error", "error": {"type": "authentication_error", "message": "bad key"}})
                    return
                if path.endswith("/count_tokens"):
                    self._send_json(200, {"input_tokens": 16})
                    return
                if not path.endswith("/messages"):
                    self._send_json(404, {"error": "not_found"})
                    return

                rec = {
                    "path": "/v1/messages",
                    "raw_path": path,
                    "headers": {k: v for k, v in self.headers.items() if k.lower() not in ("x-api-key", "authorization")},
                    "body": body,
                }
                with standin._lock:
                    standin._seq += 1
                    seq = standin._seq
                    standin._requests.append(rec)

                req_model = str(body.get("model") or standin.model_id)
                msgs = body.get("messages") or []
                tools = body.get("tools") or []
                has_bash = any(isinstance(t, dict) and t.get("name") == "bash" for t in tools)
                last_msg = msgs[-1] if msgs and isinstance(msgs[-1], dict) else {}
                last_content = last_msg.get("content")
                is_tool_result = isinstance(last_content, list) and any(
                    isinstance(b, dict) and b.get("type") == "tool_result" for b in last_content
                )

                topic_addr: str | None = None
                if has_bash and not is_tool_result:
                    texts = extract_user_texts_from_request(rec)
                    for txt in reversed(texts):
                        m = TOPIC_ADDR_RE.search(txt)
                        if m:
                            topic_addr = m.group(1)
                            break

                msg_id = f"msg_row3_{seq}"
                stream = bool(body.get("stream", False))
                if topic_addr is not None:
                    tool_id = f"toolu_row3_{seq}"
                    cmd = f"printf 'partner reply to {topic_addr}' | vibe send {topic_addr}"
                    if not stream:
                        self._send_json(200, {
                            "id": msg_id,
                            "type": "message",
                            "role": "assistant",
                            "model": req_model,
                            "content": [{"type": "tool_use", "id": tool_id, "name": "bash", "input": {"command": cmd}}],
                            "stop_reason": "tool_use",
                            "stop_sequence": None,
                            "usage": {"input_tokens": 12, "output_tokens": 8},
                        })
                        return
                    input_json = json.dumps({"command": cmd}, ensure_ascii=False)
                    self._send_sse([
                        ("message_start", {"type": "message_start", "message": {"id": msg_id, "type": "message", "role": "assistant", "model": req_model, "content": [], "stop_reason": None, "stop_sequence": None, "usage": {"input_tokens": 12, "output_tokens": 1}}}),
                        ("content_block_start", {"type": "content_block_start", "index": 0, "content_block": {"type": "tool_use", "id": tool_id, "name": "bash", "input": {}}}),
                        ("content_block_delta", {"type": "content_block_delta", "index": 0, "delta": {"type": "input_json_delta", "partial_json": input_json}}),
                        ("content_block_stop", {"type": "content_block_stop", "index": 0}),
                        ("message_delta", {"type": "message_delta", "delta": {"stop_reason": "tool_use", "stop_sequence": None}, "usage": {"output_tokens": 8}}),
                        ("message_stop", {"type": "message_stop"}),
                    ])
                    return

                reply_text = "done" if is_tool_result else "mock response"
                if not stream:
                    self._send_json(200, {
                        "id": msg_id,
                        "type": "message",
                        "role": "assistant",
                        "model": req_model,
                        "content": [{"type": "text", "text": reply_text}],
                        "stop_reason": "end_turn",
                        "stop_sequence": None,
                        "usage": {"input_tokens": 12, "output_tokens": 4},
                    })
                    return
                self._send_sse([
                    ("message_start", {"type": "message_start", "message": {"id": msg_id, "type": "message", "role": "assistant", "model": req_model, "content": [], "stop_reason": None, "stop_sequence": None, "usage": {"input_tokens": 12, "output_tokens": 1}}}),
                    ("content_block_start", {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}}),
                    ("content_block_delta", {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": reply_text}}),
                    ("content_block_stop", {"type": "content_block_stop", "index": 0}),
                    ("message_delta", {"type": "message_delta", "delta": {"stop_reason": "end_turn", "stop_sequence": None}, "usage": {"output_tokens": 4}}),
                    ("message_stop", {"type": "message_stop"}),
                ])

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self._server.server_port}"

    def requests(self) -> list[dict[str, Any]]:
        with self._lock:
            return list(self._requests)

    def reset_requests(self) -> None:
        with self._lock:
            self._requests.clear()

    def __enter__(self) -> "PartnerAnthropicStandin":
        self._thread.start()
        return self

    def __exit__(self, *_exc: object) -> None:
        self._server.shutdown()
        self._server.server_close()

LOCAL = "http://127.0.0.1:5123"
ANTH_MODEL = "claude-sonnet-4-6"
GPT_MODEL = "gpt-5.4"
ANTH_KEY = "sk-standin-row3-anthropic"
RESP_KEY = "sk-standin-row3-responses"

WRITE_BACK_HOW = (
    "[write back when done: also when you need a decision or when a problem changes the plan; "
    "not for progress. vibe send with the address in its line.]"
)
SPEAKING_AGAIN_LINE = "From now on you speak with `vibe send`."
SPEAKING_TRANSITION_LINE = f"{SPEAKING_AGAIN_LINE} Your earlier final messages were shown."
TIME_RE = re.compile(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2} UTC[+-]\d{2}:\d{2}")


def log(msg: str) -> None:
    print(f"[row3 {datetime.now(timezone.utc).strftime('%H:%M:%S')}] {msg}", flush=True)


def wait_for(predicate, *, timeout: float = 90.0, interval: float = 0.25, label: str = "condition"):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        val = predicate()
        if val:
            return val
        time.sleep(interval)
    raise TimeoutError(f"Timed out waiting for {label} after {timeout}s")


def api(method: str, path: str, payload: dict[str, Any] | None = None, *, timeout: float = 45.0) -> Any:
    headers = {"Accept": "application/json"}
    cookies = {}
    if method != "GET":
        csrf_res = requests.get(LOCAL + "/api/csrf-token", timeout=15)
        csrf_res.raise_for_status()
        csrf = csrf_res.json()["csrf_token"]
        headers["Origin"] = LOCAL
        headers["X-Vibe-CSRF-Token"] = csrf
        cookies["vibe_csrf_token"] = csrf
    r = requests.request(method, LOCAL + path, headers=headers, cookies=cookies, json=payload, timeout=timeout)
    if not (200 <= r.status_code < 300):
        raise RuntimeError(f"HTTP {method} {path} -> {r.status_code}: {r.text[:500]}")
    return r.json()


def run_cli(
    cli_bin: Path,
    args: list[str],
    *,
    env: dict[str, str],
    cwd: Path,
    stdin_text: str | None = None,
    timeout: float = 60.0,
) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(
        [str(cli_bin), *args],
        input=stdin_text,
        capture_output=True,
        text=True,
        env=env,
        cwd=str(cwd),
        timeout=timeout,
    )
    if proc.returncode != 0:
        raise RuntimeError(
            f"CLI failed ({proc.returncode}): {' '.join(args)}\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
        )
    return proc


def extract_user_texts_from_request(req: dict[str, Any]) -> list[str]:
    """Return every text segment from the latest user message in a raw Anthropic or Responses request."""
    path = req.get("path") or ""
    body = req.get("body") or {}
    if not isinstance(body, dict):
        return []
    if path.endswith("/messages"):
        msgs = body.get("messages") or []
        user_msgs = [m for m in msgs if isinstance(m, dict) and m.get("role") == "user"]
        if not user_msgs:
            return []
        content = user_msgs[-1].get("content")
        if isinstance(content, str):
            return [content]
        if isinstance(content, list):
            out = []
            for block in content:
                if isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str):
                    out.append(block["text"])
            return out
        return []
    if path.endswith("/responses"):
        inp = body.get("input")
        if isinstance(inp, str):
            return [inp]
        if isinstance(inp, list):
            user_items = [m for m in inp if isinstance(m, dict) and m.get("role") == "user"]
            if not user_items:
                return []
            content = user_items[-1].get("content")
            if isinstance(content, str):
                return [content]
            if isinstance(content, list):
                out = []
                for block in content:
                    if isinstance(block, dict) and isinstance(block.get("text"), str):
                        out.append(block["text"])
                return out
        return []
    return []


def find_matching_request(requests_list: list[dict[str, Any]], expected_body: str) -> tuple[dict[str, Any], str]:
    """Find the captured raw request whose latest user text contains expected_body."""
    for req in reversed(requests_list):
        texts = extract_user_texts_from_request(req)
        for text in reversed(texts):
            if expected_body in text:
                return req, text
    raise AssertionError(
        f"No captured raw request contained expected body {expected_body!r}; "
        f"saw {len(requests_list)} requests: {[r.get('path') for r in requests_list]}"
    )


def wait_titled(session_id: str, label: str) -> dict[str, Any]:
    def _poll():
        row = api("GET", f"/api/sessions/{session_id}")
        return row if row.get("title") else None

    return wait_for(_poll, timeout=10, interval=0.2, label=label)


def list_messages(session_id: str) -> list[dict[str, Any]]:
    data = api("GET", f"/api/sessions/{session_id}/messages?limit=100&tail=1")
    return list(data.get("messages") or [])


def count_results(session_id: str) -> int:
    return sum(1 for m in list_messages(session_id) if m.get("type") == "result")


def latest_result_message(session_id: str) -> dict[str, Any]:
    results = [m for m in list_messages(session_id) if m.get("type") == "result"]
    assert results, f"No result messages found in {session_id}"
    return results[-1]


def check_input(
    *,
    chat_kind: str,
    input_kind: str,
    rendered_text: str,
    expected_words: str,
    sender_sid: str | None = None,
    letter_number: int | None = None,
    answers_number: int | None = None,
    answers_words_prefix: str | None = None,
    expected_mention_fragment: str | None = None,
    forbidden_mention_fragment: str | None = None,
    task_name: str | None = None,
    page_user_bubbles: list[str] | None = None,
    session_title: str | None = None,
    require_title: bool = True,
    expected_topic_addr: str | None = None,
    expected_project_place: str | None = None,
) -> dict[str, Any]:
    lines = rendered_text.splitlines()
    failures: list[str] = []

    if not lines:
        return {"ok": False, "failures": ["empty rendered input"], "fact_line": "", "lines": []}

    # Right after a bare CLI run on the final-message road, the next topic input
    # (`topic_words_2`) carries SPEAKING_AGAIN_LINE (#6674+) or SPEAKING_TRANSITION_LINE (rc32)
    # on line 0 above the fact line; anywhere else either line is RED.
    transition_line_present = False
    transition_line_text: str | None = None
    check_lines = lines
    if input_kind == "topic_words_2" and lines[0] in (SPEAKING_AGAIN_LINE, SPEAKING_TRANSITION_LINE):
        transition_line_present = True
        transition_line_text = lines[0]
        check_lines = lines[1:]
        if not check_lines:
            return {"ok": False, "failures": ["only transition line, missing fact line"], "fact_line": "", "lines": lines}
    elif lines[0] in (SPEAKING_AGAIN_LINE, SPEAKING_TRANSITION_LINE):
        failures.append(f"unexpected speaking transition line on {input_kind}: {lines[0]!r}")

    fact_line = check_lines[0]
    # Point 1: begins with exactly ONE line of facts, with its time, and behind it words unchanged.
    if not (fact_line.startswith("[") and fact_line.endswith("]")):
        failures.append(f"line 0 is not a bracketed fact line: {fact_line!r}")
    if not TIME_RE.search(fact_line):
        failures.append(f"fact line missing timestamp: {fact_line!r}")
    # Ensure no second fact line ([Now:...] or [Topic ...] or [Harness: ...]) follows.
    extra_fact_lines = [
        ln for ln in check_lines[1:]
        if ln.startswith(("[Now:", "[Topic ", "[Harness:"))
    ]
    if extra_fact_lines:
        failures.append(f"more than one fact line found: {extra_fact_lines!r}")
    if not rendered_text.endswith(expected_words):
        failures.append(f"rendered input does not end with exact unchanged words {expected_words!r}")
    if expected_topic_addr is not None:
        if not fact_line.startswith(f"[Topic {expected_topic_addr}/"):
            failures.append(f"expected fact line starting with '[Topic {expected_topic_addr}/', got {fact_line!r}")

    # #6620 (deputy 14270): first input of each Project chat/topic says `in Project "..." (/path)`,
    # second and every later one must NOT, and partner main chat NEVER does.
    if expected_project_place is not None:
        if expected_project_place not in fact_line:
            failures.append(f"expected Project place {expected_project_place!r} in fact line, got {fact_line!r}")
    else:
        if "in Project " in fact_line or "now in Project " in fact_line:
            failures.append(f"unexpected Project place repeated/leaked in fact line: {fact_line!r}")

    has_write_back_how = WRITE_BACK_HOW in check_lines[1:]

    if input_kind in ("first_words", "mention_topic", "topic_words_1", "topic_words_2"):
        # An untitled topic may carry a one-line bracketed title hint between fact line and words.
        tail = check_lines[1:]
        if expected_topic_addr is not None and len(tail) == 2 and tail[0].startswith("[") and tail[0].endswith("]"):
            tail = tail[1:]
        if tail != [expected_words]:
            failures.append(f"expected [fact_line, words], got lines={lines!r}")
        if input_kind == "mention_topic":
            if expected_mention_fragment and expected_mention_fragment not in fact_line:
                failures.append(
                    f"mention_topic fact line missing {expected_mention_fragment!r}: {fact_line!r}"
                )
            if forbidden_mention_fragment and forbidden_mention_fragment in fact_line:
                failures.append(
                    f"mention_topic fact line must not contain {forbidden_mention_fragment!r}: {fact_line!r}"
                )
        if page_user_bubbles is not None:
            if expected_words not in page_user_bubbles:
                failures.append(f"page user bubbles missing exact words: {page_user_bubbles!r}")
            for b in page_user_bubbles:
                if b.startswith(("[Now:", "[Topic ", "[Harness:")):
                    failures.append(f"page bubble leaked fact line: {b!r}")
        if require_title:
            if not session_title:
                failures.append(f"session title was empty/None: {session_title!r}")
            else:
                if session_title.startswith(("[Now:", "[Topic ", "[Harness:")):
                    failures.append(f"session title was built from fact line: {session_title!r}")
                if session_title not in expected_words and not expected_words.startswith(session_title.rstrip("…")):
                    failures.append(f"session title not made of user words: title={session_title!r}, words={expected_words!r}")

    elif input_kind == "cli_run":
        if not fact_line.startswith("[Harness: "):
            failures.append(f"CLI run fact line should start with '[Harness: ': {fact_line!r}")
        if "from the CLI" not in fact_line:
            failures.append(f"CLI run fact line missing 'from the CLI': {fact_line!r}")
        tail = [ln for ln in lines[1:] if not (ln.startswith("[") and ln.endswith("]"))]
        if tail != [expected_words]:
            failures.append(f"CLI run words mismatch: got {lines!r}")

    elif input_kind in ("letter_1", "letter_2"):
        expected_addr = f"message from {sender_sid}/{letter_number}"
        if expected_addr not in fact_line:
            failures.append(f"letter fact line missing {expected_addr!r}: {fact_line!r}")
        if "write back when done" not in fact_line:
            failures.append(f"letter fact line missing 'write back when done': {fact_line!r}")
        # Point 3: each explaining sentence once in Vibey; every time in Claude Code.
        expect_how = (input_kind == "letter_1") or (chat_kind == "claude_code")
        if has_write_back_how != expect_how:
            failures.append(
                f"Point 3 mismatch: chat={chat_kind} {input_kind} has_write_back_how={has_write_back_how}, expected={expect_how}"
            )
        expected_tail = ([WRITE_BACK_HOW, expected_words] if expect_how else [expected_words])
        if lines[1:] != expected_tail:
            failures.append(f"unexpected lines after fact_line: got {lines[1:]!r}, expected {expected_tail!r}")

    elif input_kind == "letter_answer":
        expected_addr = f"message from {sender_sid}/{letter_number}, answers your {answers_number} "
        if expected_addr not in fact_line:
            failures.append(f"letter_answer fact line missing {expected_addr!r}: {fact_line!r}")
        if answers_words_prefix and answers_words_prefix not in fact_line:
            failures.append(f"letter_answer fact line missing quoted opening words {answers_words_prefix!r}: {fact_line!r}")
        if "write back if something is asked or still open" not in fact_line:
            failures.append(
                f"letter_answer fact line missing 'write back if something is asked or still open': {fact_line!r}"
            )
        if "write back when done" in fact_line:
            failures.append(f"letter_answer must not say 'write back when done': {fact_line!r}")
        if has_write_back_how:
            failures.append(f"letter_answer must not carry WRITE_BACK_HOW: {lines!r}")
        if lines[1:] != [expected_words]:
            failures.append(f"letter_answer expected [fact_line, words], got {lines!r}")

    elif input_kind == "emoji_then_words":
        # Point 2: emoji on its own line just above his words.
        if len(lines) != 3:
            failures.append(f"expected exactly 3 lines [fact, emoji, words], got {len(lines)}: {lines!r}")
        else:
            emoji_line = lines[1]
            if "👍" not in emoji_line:
                failures.append(f"emoji line missing '👍': {emoji_line!r}")
            if lines[2] != expected_words:
                failures.append(f"words line mismatch: got {lines[2]!r}, expected {expected_words!r}")
        if page_user_bubbles is not None:
            if expected_words not in page_user_bubbles:
                failures.append(f"page user bubbles missing emoji follow-up words: {page_user_bubbles!r}")
            for b in page_user_bubbles:
                if "👍" in b or b.startswith(("[Now:", "[Topic ", "[Harness:", "The user reacted")):
                    failures.append(f"page bubble leaked fact/emoji line: {b!r}")

    elif input_kind == "self_task":
        if not fact_line.startswith("[Harness: Task "):
            failures.append(f"task fact line does not start with '[Harness: Task ': {fact_line!r}")
        if task_name and f'"{task_name}"' not in fact_line:
            failures.append(f"task fact line missing task name {task_name!r}: {fact_line!r}")
        if not re.search(r"written by you \d{2}-\d{2} \d{2}:\d{2}, not by the user", fact_line):
            failures.append(f"task fact line missing 'written by you <MM-DD HH:MM>, not by the user': {fact_line!r}")
        if lines[1:] != [expected_words]:
            failures.append(f"expected [fact_line, task_words], got {lines!r}")

    return {
        "ok": len(failures) == 0,
        "failures": failures,
        "fact_line": fact_line,
        "has_write_back_how": has_write_back_how,
        "transition_line_present": transition_line_present,
        "transition_line_text": transition_line_text,
        "lines": lines,
    }


def caller_env_for(base_env: dict[str, str], session_id: str) -> dict[str, str]:
    env = dict(base_env)
    env.update({
        "AVIBE_SESSION_ID": session_id,
        "AVIBE_CALLER_SOURCE": "agent_run",
        "AVIBE_CALLER_PLATFORM": "avibe",
        "AVIBE_CALLER_CHANNEL_ID": session_id,
        "AVIBE_CALLER_SESSION_KEY": f"avibe::channel::{session_id}",
    })
    return env


def parse_sent_number(stdout: str) -> int:
    m = re.search(r"(?:/|\bas\s+)(\d+)\b", stdout)
    if not m:
        raise RuntimeError(f"Could not parse message number from vibe send output: {stdout!r}")
    return int(m.group(1))


def main() -> int:
    output_path = Path(os.environ["ROW3_OUTPUT_PATH"]).resolve()
    output_path.parent.mkdir(parents=True, exist_ok=True)
    commit_sha = os.environ.get("ROW3_COMMIT_SHA", "unknown")
    run_id = os.environ.get("GITHUB_RUN_ID", "local")
    venv_bin = Path(sys.executable).parent
    cli_bin = venv_bin / "vibe"
    assert cli_bin.is_file(), f"vibe CLI not found at {cli_bin}"

    root = Path(tempfile.mkdtemp(prefix="row3-", dir=os.environ.get("RUNNER_TEMP", tempfile.gettempdir())))
    for sub in ("home", "state", "work", "tmp", "home/config", "home/cache", "home/data", "home/state"):
        (root / sub).mkdir(parents=True, exist_ok=True)

    env = dict(os.environ)
    env.update({
        "HOME": str(root / "home"),
        "AVIBE_HOME": str(root / "state"),
        "TMPDIR": str(root / "tmp"),
        "XDG_CONFIG_HOME": str(root / "home/config"),
        "XDG_CACHE_HOME": str(root / "home/cache"),
        "XDG_DATA_HOME": str(root / "home/data"),
        "XDG_STATE_HOME": str(root / "home/state"),
        "PATH": f"{venv_bin}:{env.get('PATH', '/usr/bin:/bin')}",
        "NO_PROXY": "127.0.0.1,localhost",
        "VIBE_STARTUP_DEPENDENCY_RECONCILE": "0",
        "VIBE_INSTALL_SKIP_ASKILL": "1",
        "VIBE_ASKILL_AUTO_UPDATE": "0",
        "VIBE_MODEL_HUB_ENABLED": "1",
        "VIBE_SHOW_RUNTIME_OFFLINE": "1",
        "VIBE_TMUX_OFFLINE": "1",
        "VIBE_GIT_OFFLINE": "1",
        "VIBE_RIPGREP_OFFLINE": "1",
        "VIBE_VOICE_CODEC_OFFLINE": "1",
        "VIBE_CLOUDFLARED_OFFLINE": "1",
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
    })
    # Apply to current process too so config/paths resolve to root/state.
    os.environ.update(env)

    import claude_agent_sdk
    from config import paths
    from config.v2_config import V2Config

    claude_bin = Path(claude_agent_sdk.__file__).parent / "_bundled" / "claude"
    assert claude_bin.is_file(), f"Bundled claude CLI missing at {claude_bin}"

    cfg = V2Config.default()
    cfg.setup_completed = True
    cfg.runtime.default_cwd = str(root / "work")
    cfg.platforms.enabled = []
    cfg.platforms.primary = cfg.platform = "avibe"
    cfg.ui.setup_host, cfg.ui.setup_port, cfg.ui.open_browser = "127.0.0.1", 5123, False
    cfg.update.auto_update = False
    cfg.update.notify_admins = False
    cfg.update.model_hub_engine_auto_update = False
    cfg.update.check_interval_minutes = 0
    cfg.agents.claude.enabled = True
    cfg.agents.claude.cli_path = str(claude_bin)
    paths.ensure_data_dirs()
    cfg.save(paths.get_config_path())
    log(f"Configured isolated AVIBE_HOME={root / 'state'} with bundled claude={claude_bin}")

    report: dict[str, Any] = {
        "commit_sha": commit_sha,
        "run_id": run_id,
        "started_at": datetime.now(timezone.utc).isoformat(),
        "chats": {},
        "all_raw_requests": {},
        "verdict": "FAIL",
    }

    with PartnerAnthropicStandin(model_id=ANTH_MODEL, api_key=ANTH_KEY) as anth, MockLLMUpstream() as resp:
        resp.configure(
            auth="ok",
            stream="healthy",
            protocol="openai_responses",
            models_endpoint="ok",
            model_errors={},
            models=[{"id": GPT_MODEL}],
            required_api_key=RESP_KEY,
            required_auth_scheme="either",
        )
        log(f"Stand-in upstreams ready: anthropic={anth.url}, responses={resp.url}")

        log("Starting real Avibe service...")
        run_cli(cli_bin, ["start", "--no-open-browser"], env=env, cwd=root / "work", timeout=90)
        try:
            wait_for(
                lambda: requests.get(LOCAL + "/status", timeout=3).json().get("running") is True,
                timeout=60,
                label="Avibe /status running",
            )
            log("Avibe service is running.")

            # Install & start pinned Model Hub engine offline from manifest.
            inst = api("POST", "/api/models/runtime/install", {})
            log(f"Model Hub install response: {inst.get('runtime', {}).get('status', {}).get('health')}")
            wait_for(
                lambda: api("GET", "/api/models/runtime/status")["runtime"]["status"].get("health") == "ok",
                timeout=90,
                label="Model Hub engine health=ok",
            )
            log("Model Hub engine health=ok.")

            # Register Anthropic + OpenAI Responses stand-in sources.
            src_anth = api("POST", "/api/models/sources", {
                "kind": "api_key",
                "vendor": "custom",
                "display_name": "Row3 Standin Anthropic",
                "base_url": anth.url,
                "key": ANTH_KEY,
                "protocol": "anthropic",
            })["source"]
            src_resp = api("POST", "/api/models/sources", {
                "kind": "api_key",
                "vendor": "custom",
                "display_name": "Row3 Standin Responses",
                "base_url": resp.url + "/v1",
                "key": RESP_KEY,
                "protocol": "openai_responses",
            })["source"]

            # Ensure Vibey has both models routed to the stand-ins.
            vibey_models = api("GET", "/api/models/agents/vibey/models")["agent"].get("catalog_models") or []
            vibey_ids = {m["id"] for m in vibey_models if isinstance(m, dict) and "id" in m}
            add_vibey = [
                {"id": mid, "origin": "manual"}
                for mid in (ANTH_MODEL, GPT_MODEL)
                if mid not in vibey_ids
            ]
            if add_vibey:
                api("PUT", "/api/models/agents/vibey/models", {
                    "baseline": vibey_models,
                    "models": [*vibey_models, *add_vibey],
                })
            api("PUT", f"/api/models/agents/vibey/chain?model={ANTH_MODEL}", {
                "hops": [{"source_id": src_anth["id"], "model_id": ANTH_MODEL}],
            })
            api("PUT", f"/api/models/agents/vibey/chain?model={GPT_MODEL}", {
                "hops": [{"source_id": src_resp["id"], "model_id": GPT_MODEL}],
            })

            # Route Claude Code through Model Hub -> Anthropic stand-in.
            api("PATCH", "/api/models/agents/claude/mode", {"mode": "hub"})
            claude_models = api("GET", "/api/models/agents/claude/models")["agent"].get("catalog_models") or []
            claude_ids = {m["id"] for m in claude_models if isinstance(m, dict) and "id" in m}
            if ANTH_MODEL not in claude_ids:
                api("PUT", "/api/models/agents/claude/models", {
                    "baseline": claude_models,
                    "models": [*claude_models, {"id": ANTH_MODEL, "origin": "manual"}],
                })
            api("PUT", f"/api/models/agents/claude/chain?model={ANTH_MODEL}", {
                "hops": [{"source_id": src_anth["id"], "model_id": ANTH_MODEL}],
            })
            log("Model Hub chains wired for vibey (Anthropic + Responses) and claude (Anthropic).")

            # Create one workspace project and 3 dedicated agents.
            proj = api("POST", "/api/projects", {
                "folder_path": str(root / "work"),
                "display_name": "Row3 Fact Line",
            })
            project_id = proj["id"]
            # Check if target commit includes #6620 (storage/topic_place.py).
            has_project_place = (TARGET_REPO / "storage/topic_place.py").is_file()
            project_place_str = f'in Project "Row3 Fact Line" ({root / "work"})' if has_project_place else None
            log(f"Project place check (#6620): enabled={has_project_place} expected={project_place_str!r}")

            for name, backend, model in (
                ("row3-vibey-claude", "vibey", ANTH_MODEL),
                ("row3-vibey-gpt", "vibey", GPT_MODEL),
                ("row3-claude-code", "claude", ANTH_MODEL),
            ):
                api("POST", "/api/agents", {
                    "name": name,
                    "backend": backend,
                    "model": model,
                    "system_prompt": "Reply with one short sentence.",
                })

            sender_sid = api("POST", "/api/sessions", {
                "project_id": project_id,
                "agent_name": "row3-vibey-claude",
                "model": ANTH_MODEL,
                "title": "Row3 Sender",
            })["id"]
            peer_sid = api("POST", "/api/sessions", {
                "project_id": project_id,
                "agent_name": "row3-vibey-claude",
                "model": ANTH_MODEL,
                "title": "Row3 Peer",
            })["id"]
            log(f"Created sender session {sender_sid} and peer session {peer_sid}")

            # Enable topic-list up front so `#<topic_id>` mention facts (#6688) resolve in all 4 chats,
            # materialize the main Bot via /api/bots, and create one titled partner topic ("Deploy Plan").
            api("PUT", "/api/settings/experimental/topic-list", {"enabled": True})
            bots_resp = api("GET", "/api/bots")
            main_bot = next((b for b in (bots_resp.get("bots") or []) if b.get("handle") == "main"), None)
            assert main_bot is not None, f"main Bot missing from /api/bots: {bots_resp}"
            ref_topic_sid = api("POST", "/api/sessions", {"partner": "main", "project_id": project_id})["id"]
            api("PATCH", f"/api/sessions/{ref_topic_sid}", {"title": "Deploy Plan"})
            log(f"Enabled topic-list and created reference topic {ref_topic_sid} ('Deploy Plan')")

            chat_specs = [
                ("vibey_claude", "row3-vibey-claude", ANTH_MODEL, anth),
                ("vibey_gpt", "row3-vibey-gpt", GPT_MODEL, resp),
                ("claude_code", "row3-claude-code", ANTH_MODEL, anth),
            ]

            all_ok = True
            for chat_kind, agent_name, model_id, upstream in chat_specs:
                log(f"=== Starting chat {chat_kind} (agent={agent_name}, model={model_id}) ===")
                sid = api("POST", "/api/sessions", {
                    "project_id": project_id,
                    "agent_name": agent_name,
                    "model": model_id,
                })["id"]
                chat_records: list[dict[str, Any]] = []

                def wait_next_result(before_count: int, label: str) -> dict[str, Any]:
                    wait_for(
                        lambda: count_results(sid) > before_count,
                        timeout=90,
                        interval=0.25,
                        label=f"{chat_kind} {label} result",
                    )
                    return latest_result_message(sid)

                # --- Input 1: first words of a new chat ---
                upstream.reset_requests()
                w1 = f"First words for {chat_kind}: keep alpha-β-42 exact!"
                before = count_results(sid)
                api("POST", f"/api/sessions/{sid}/messages", {"text": w1})
                wait_next_result(before, "first_words")
                raw1, text1 = find_matching_request(upstream.requests(), w1)
                sess_row = wait_titled(sid, f"{chat_kind} first_words title backfill")
                bubbles1 = [m.get("text", "") for m in list_messages(sid) if m.get("type") == "user"]
                res1 = check_input(
                    chat_kind=chat_kind,
                    input_kind="first_words",
                    rendered_text=text1,
                    expected_words=w1,
                    page_user_bubbles=bubbles1,
                    session_title=sess_row.get("title"),
                    expected_project_place=project_place_str,
                )
                chat_records.append({
                    "input_kind": "first_words",
                    "session_id": sid,
                    "expected_words": w1,
                    "session_title": sess_row.get("title"),
                    "page_user_bubbles": bubbles1,
                    "rendered_user_text": text1,
                    "raw_request": raw1,
                    "check": res1,
                })
                log(f"  {chat_kind} first_words: ok={res1['ok']} fact={res1['fact_line']!r} title={sess_row.get('title')!r}")

                # --- Input 1b: user words mentioning a partner topic with `#` (#6688) ---
                upstream.reset_requests()
                w_mention = f"Please check #<{ref_topic_sid}> before shipping {chat_kind}."
                before = count_results(sid)
                api("POST", f"/api/sessions/{sid}/messages", {"text": w_mention})
                wait_next_result(before, "mention_topic")
                raw_m, text_m = find_matching_request(upstream.requests(), w_mention)
                bubbles_m = [m.get("text", "") for m in list_messages(sid) if m.get("type") == "user"]
                res_m = check_input(
                    chat_kind=chat_kind,
                    input_kind="mention_topic",
                    rendered_text=text_m,
                    expected_words=w_mention,
                    page_user_bubbles=bubbles_m,
                    require_title=False,
                    expected_mention_fragment=f'mentions {ref_topic_sid} "Deploy Plan" of main',
                )
                chat_records.append({
                    "input_kind": "mention_topic",
                    "session_id": sid,
                    "mentioned_topic_id": ref_topic_sid,
                    "expected_words": w_mention,
                    "page_user_bubbles": bubbles_m,
                    "rendered_user_text": text_m,
                    "raw_request": raw_m,
                    "check": res_m,
                })
                log(f"  {chat_kind} mention_topic: ok={res_m['ok']} fact={res_m['fact_line']!r}")

                # --- Input 2: letter #1 from another Session opening a matter ---
                upstream.reset_requests()
                w2 = f"Letter one to {chat_kind}: please confirm item #1."
                before = count_results(sid)
                sent2 = run_cli(
                    cli_bin,
                    ["send", sid],
                    env=caller_env_for(env, sender_sid),
                    cwd=root / "work",
                    stdin_text=w2,
                )
                n1 = parse_sent_number(sent2.stdout)
                wait_next_result(before, "letter_1")
                raw2, text2 = find_matching_request(upstream.requests(), w2)
                res2 = check_input(
                    chat_kind=chat_kind,
                    input_kind="letter_1",
                    rendered_text=text2,
                    expected_words=w2,
                    sender_sid=sender_sid,
                    letter_number=n1,
                )
                chat_records.append({
                    "input_kind": "letter_1",
                    "session_id": sid,
                    "sender_sid": sender_sid,
                    "letter_number": n1,
                    "expected_words": w2,
                    "rendered_user_text": text2,
                    "raw_request": raw2,
                    "check": res2,
                })
                log(f"  {chat_kind} letter_1: ok={res2['ok']} fact={res2['fact_line']!r} how={res2['has_write_back_how']}")

                # --- Input 3: letter #2 (same kind -> Point 3 proof) ---
                upstream.reset_requests()
                w3 = f"Letter two to {chat_kind}: please confirm item #2."
                before = count_results(sid)
                sent3 = run_cli(
                    cli_bin,
                    ["send", sid],
                    env=caller_env_for(env, sender_sid),
                    cwd=root / "work",
                    stdin_text=w3,
                )
                n2 = parse_sent_number(sent3.stdout)
                wait_next_result(before, "letter_2")
                raw3, text3 = find_matching_request(upstream.requests(), w3)
                res3 = check_input(
                    chat_kind=chat_kind,
                    input_kind="letter_2",
                    rendered_text=text3,
                    expected_words=w3,
                    sender_sid=sender_sid,
                    letter_number=n2,
                )
                chat_records.append({
                    "input_kind": "letter_2",
                    "session_id": sid,
                    "sender_sid": sender_sid,
                    "letter_number": n2,
                    "expected_words": w3,
                    "rendered_user_text": text3,
                    "raw_request": raw3,
                    "check": res3,
                })
                log(f"  {chat_kind} letter_2: ok={res3['ok']} fact={res3['fact_line']!r} how={res3['has_write_back_how']}")

                # --- Input 3b: letter answering the reader's own earlier letter (#6674) ---
                q_words = f"Need your go on step 4 for {chat_kind}."
                q_sent = run_cli(
                    cli_bin,
                    ["send", peer_sid, "--when", "later"],
                    env=caller_env_for(env, sid),
                    cwd=root / "work",
                    stdin_text=q_words,
                )
                q_num = parse_sent_number(q_sent.stdout)
                run_cli(
                    cli_bin,
                    ["inbox", "read"],
                    env=caller_env_for(env, peer_sid),
                    cwd=root / "work",
                )
                upstream.reset_requests()
                w_ans = f"Step 4 is approved for {chat_kind}; check the metrics too."
                before = count_results(sid)
                ans_sent = run_cli(
                    cli_bin,
                    ["send", f"{sid}/{q_num}"],
                    env=caller_env_for(env, peer_sid),
                    cwd=root / "work",
                    stdin_text=w_ans,
                )
                a_num = parse_sent_number(ans_sent.stdout)
                wait_next_result(before, "letter_answer")
                raw_a, text_a = find_matching_request(upstream.requests(), w_ans)
                res_a = check_input(
                    chat_kind=chat_kind,
                    input_kind="letter_answer",
                    rendered_text=text_a,
                    expected_words=w_ans,
                    sender_sid=peer_sid,
                    letter_number=a_num,
                    answers_number=q_num,
                    answers_words_prefix='"Need your go on step 4',
                )
                chat_records.append({
                    "input_kind": "letter_answer",
                    "session_id": sid,
                    "sender_sid": peer_sid,
                    "letter_number": a_num,
                    "answers_number": q_num,
                    "expected_words": w_ans,
                    "rendered_user_text": text_a,
                    "raw_request": raw_a,
                    "check": res_a,
                })
                log(f"  {chat_kind} letter_answer: ok={res_a['ok']} fact={res_a['fact_line']!r} how={res_a['has_write_back_how']}")

                # --- Input 4: emoji right before user words ---
                upstream.reset_requests()
                target_msg = latest_result_message(sid)
                w4 = f"After thumbs-up in {chat_kind}: exact words & punctuation?!"
                before = count_results(sid)
                api("PUT", f"/api/sessions/{sid}/messages/{target_msg['id']}/reaction", {"emoji": "👍"})
                api("POST", f"/api/sessions/{sid}/messages", {"text": w4})
                wait_next_result(before, "emoji_then_words")
                raw4, text4 = find_matching_request(upstream.requests(), w4)
                bubbles4 = [m.get("text", "") for m in list_messages(sid) if m.get("type") == "user"]
                res4 = check_input(
                    chat_kind=chat_kind,
                    input_kind="emoji_then_words",
                    rendered_text=text4,
                    expected_words=w4,
                    page_user_bubbles=bubbles4,
                )
                chat_records.append({
                    "input_kind": "emoji_then_words",
                    "session_id": sid,
                    "reacted_message_id": target_msg["id"],
                    "expected_words": w4,
                    "page_user_bubbles": bubbles4,
                    "rendered_user_text": text4,
                    "raw_request": raw4,
                    "check": res4,
                })
                log(f"  {chat_kind} emoji_then_words: ok={res4['ok']} lines={res4['lines']!r}")

                # --- Input 5: Task the Session set itself ---
                upstream.reset_requests()
                task_name = f"self-note-{chat_kind}"
                w5 = f"Self-set task for {chat_kind}: check draft status only."
                due_at = (datetime.now(timezone.utc) + timedelta(seconds=3)).strftime("%Y-%m-%dT%H:%M:%SZ")
                before = count_results(sid)
                run_cli(
                    cli_bin,
                    ["task", "add", "--name", task_name, "--session-id", sid, "--at", due_at, "--message", w5],
                    env=caller_env_for(env, sid),
                    cwd=root / "work",
                )
                wait_next_result(before, "self_task")
                raw5, text5 = find_matching_request(upstream.requests(), w5)
                res5 = check_input(
                    chat_kind=chat_kind,
                    input_kind="self_task",
                    rendered_text=text5,
                    expected_words=w5,
                    task_name=task_name,
                )
                chat_records.append({
                    "input_kind": "self_task",
                    "session_id": sid,
                    "task_name": task_name,
                    "expected_words": w5,
                    "rendered_user_text": text5,
                    "raw_request": raw5,
                    "check": res5,
                })
                log(f"  {chat_kind} self_task: ok={res5['ok']} fact={res5['fact_line']!r}")

                # Final Point 4 check across all user-visible bubbles in the chat.
                all_user_bubbles = [m.get("text", "") for m in list_messages(sid) if m.get("type") == "user"]
                assert all_user_bubbles == [w1, w_mention, w4], (
                    f"{chat_kind} unexpected user bubbles on page: {all_user_bubbles!r}"
                )
                for rec in chat_records:
                    if not rec["check"]["ok"]:
                        all_ok = False
                report["chats"][chat_kind] = chat_records

            # === Chat 4: Partner (`main` Bot), topics ON, Vibey Claude ===
            log("=== Starting Chat 4: partner_main (topics ON, Vibey Claude) ===")
            bots_resp = api("GET", "/api/bots")
            main_bot = next((b for b in (bots_resp.get("bots") or []) if b.get("handle") == "main"), None)
            assert main_bot is not None, f"main Bot missing from /api/bots: {bots_resp}"
            main_sid = main_bot["session_id"]
            api("PATCH", f"/api/sessions/{main_sid}", {"model": ANTH_MODEL})
            partner_records: list[dict[str, Any]] = []

            def wait_result_in(target_sid: str, before_count: int, label: str) -> dict[str, Any]:
                wait_for(
                    lambda: count_results(target_sid) > before_count,
                    timeout=90,
                    interval=0.25,
                    label=f"partner_main {label} result in {target_sid}",
                )
                return latest_result_message(target_sid)

            def wait_partner_harness_turn(expected_words: str, label: str) -> tuple[dict[str, Any], str]:
                """For speaks_by_send Harness turns (letters/tasks) that intentionally emit no room bubble,
                wait for the raw request to arrive and the partner's foreground turn to settle to idle."""
                def _got():
                    for req in reversed(anth.requests()):
                        for txt in reversed(extract_user_texts_from_request(req)):
                            if expected_words in txt:
                                return (req, txt)
                    return None

                matched = wait_for(_got, timeout=90, interval=0.25, label=f"partner_main {label} raw request")
                wait_for(
                    lambda: (api("GET", f"/api/sessions/{main_sid}/bootstrap").get("turn_state") or {}).get("foreground") == "idle",
                    timeout=60,
                    interval=0.25,
                    label=f"partner_main {label} turn idle",
                )
                return matched

            # 4.1 main chat first words
            anth.reset_requests()
            pw1 = "Partner main first words: keep alpha-β-99 exact!"
            before_main = count_results(main_sid)
            api("POST", f"/api/sessions/{main_sid}/messages", {"text": pw1})
            wait_result_in(main_sid, before_main, "main_first_words")
            praw1, ptext1 = find_matching_request(anth.requests(), pw1)
            pbubbles1 = [m.get("text", "") for m in list_messages(main_sid) if m.get("type") == "user"]
            pres1 = check_input(
                chat_kind="partner_main",
                input_kind="first_words",
                rendered_text=ptext1,
                expected_words=pw1,
                page_user_bubbles=pbubbles1,
                require_title=False,
                expected_topic_addr="main",
            )
            partner_records.append({
                "input_kind": "first_words",
                "session_id": main_sid,
                "expected_words": pw1,
                "page_user_bubbles": pbubbles1,
                "rendered_user_text": ptext1,
                "raw_request": praw1,
                "check": pres1,
            })
            log(f"  partner_main first_words: ok={pres1['ok']} fact={pres1['fact_line']!r}")

            # 4.1b main chat mentioning own partner topic with `#` (#6688, no `of main`)
            anth.reset_requests()
            pw_mention = f"Please check #<{ref_topic_sid}> before shipping partner_main."
            before_main = count_results(main_sid)
            api("POST", f"/api/sessions/{main_sid}/messages", {"text": pw_mention})
            wait_result_in(main_sid, before_main, "mention_topic")
            praw_m, ptext_m = find_matching_request(anth.requests(), pw_mention)
            pbubbles_m = [m.get("text", "") for m in list_messages(main_sid) if m.get("type") == "user"]
            pres_m = check_input(
                chat_kind="partner_main",
                input_kind="mention_topic",
                rendered_text=ptext_m,
                expected_words=pw_mention,
                page_user_bubbles=pbubbles_m,
                require_title=False,
                expected_topic_addr="main",
                expected_mention_fragment=f'mentions {ref_topic_sid} "Deploy Plan"',
                forbidden_mention_fragment=f'{ref_topic_sid} "Deploy Plan" of main',
            )
            partner_records.append({
                "input_kind": "mention_topic",
                "session_id": main_sid,
                "mentioned_topic_id": ref_topic_sid,
                "expected_words": pw_mention,
                "page_user_bubbles": pbubbles_m,
                "rendered_user_text": ptext_m,
                "raw_request": praw_m,
                "check": pres_m,
            })
            log(f"  partner_main mention_topic: ok={pres_m['ok']} fact={pres_m['fact_line']!r}")

            # 4.2 main chat letter #1 (opening a matter)
            anth.reset_requests()
            pw2 = "Letter one to partner_main: please confirm item #1."
            psent2 = run_cli(
                cli_bin, ["send", "main"], env=caller_env_for(env, sender_sid), cwd=root / "work", stdin_text=pw2,
            )
            pn1 = parse_sent_number(psent2.stdout)
            praw2, ptext2 = wait_partner_harness_turn(pw2, "letter_1")
            pres2 = check_input(
                chat_kind="partner_main",
                input_kind="letter_1",
                rendered_text=ptext2,
                expected_words=pw2,
                sender_sid=sender_sid,
                letter_number=pn1,
            )
            partner_records.append({
                "input_kind": "letter_1",
                "session_id": main_sid,
                "sender_sid": sender_sid,
                "letter_number": pn1,
                "expected_words": pw2,
                "rendered_user_text": ptext2,
                "raw_request": praw2,
                "check": pres2,
            })
            log(f"  partner_main letter_1: ok={pres2['ok']} fact={pres2['fact_line']!r} how={pres2['has_write_back_how']}")

            # 4.3 main chat letter #2 (Point 3: WRITE_BACK_HOW NOT repeated in Vibey)
            anth.reset_requests()
            pw3 = "Letter two to partner_main: please confirm item #2."
            psent3 = run_cli(
                cli_bin, ["send", "main"], env=caller_env_for(env, sender_sid), cwd=root / "work", stdin_text=pw3,
            )
            pn2 = parse_sent_number(psent3.stdout)
            praw3, ptext3 = wait_partner_harness_turn(pw3, "letter_2")
            pres3 = check_input(
                chat_kind="partner_main",
                input_kind="letter_2",
                rendered_text=ptext3,
                expected_words=pw3,
                sender_sid=sender_sid,
                letter_number=pn2,
            )
            partner_records.append({
                "input_kind": "letter_2",
                "session_id": main_sid,
                "sender_sid": sender_sid,
                "letter_number": pn2,
                "expected_words": pw3,
                "rendered_user_text": ptext3,
                "raw_request": praw3,
                "check": pres3,
            })
            log(f"  partner_main letter_2: ok={pres3['ok']} fact={pres3['fact_line']!r} how={pres3['has_write_back_how']}")

            # 4.3b main chat letter answering partner's own earlier letter (#6674)
            pq_words = "Need your go on step 4 for partner_main."
            pq_sent = run_cli(
                cli_bin,
                ["send", peer_sid, "--when", "later"],
                env=caller_env_for(env, main_sid),
                cwd=root / "work",
                stdin_text=pq_words,
            )
            pq_num = parse_sent_number(pq_sent.stdout)
            run_cli(
                cli_bin,
                ["inbox", "read"],
                env=caller_env_for(env, peer_sid),
                cwd=root / "work",
            )
            anth.reset_requests()
            pw_ans = "Step 4 is approved for partner_main; check the metrics too."
            pans_sent = run_cli(
                cli_bin,
                ["send", f"main/{pq_num}"],
                env=caller_env_for(env, peer_sid),
                cwd=root / "work",
                stdin_text=pw_ans,
            )
            pa_num = parse_sent_number(pans_sent.stdout)
            praw_a, ptext_a = wait_partner_harness_turn(pw_ans, "letter_answer")
            pres_a = check_input(
                chat_kind="partner_main",
                input_kind="letter_answer",
                rendered_text=ptext_a,
                expected_words=pw_ans,
                sender_sid=peer_sid,
                letter_number=pa_num,
                answers_number=pq_num,
                answers_words_prefix='"Need your go on step 4',
            )
            partner_records.append({
                "input_kind": "letter_answer",
                "session_id": main_sid,
                "sender_sid": peer_sid,
                "letter_number": pa_num,
                "answers_number": pq_num,
                "expected_words": pw_ans,
                "rendered_user_text": ptext_a,
                "raw_request": praw_a,
                "check": pres_a,
            })
            log(f"  partner_main letter_answer: ok={pres_a['ok']} fact={pres_a['fact_line']!r} how={pres_a['has_write_back_how']}")

            # 4.4 main chat emoji then words
            anth.reset_requests()
            ptarget_msg = latest_result_message(main_sid)
            pw4 = "After thumbs-up in partner_main: exact words & punctuation?!"
            before_main = count_results(main_sid)
            api("PUT", f"/api/sessions/{main_sid}/messages/{ptarget_msg['id']}/reaction", {"emoji": "👍"})
            api("POST", f"/api/sessions/{main_sid}/messages", {"text": pw4})
            wait_result_in(main_sid, before_main, "emoji_then_words")
            praw4, ptext4 = find_matching_request(anth.requests(), pw4)
            pbubbles4 = [m.get("text", "") for m in list_messages(main_sid) if m.get("type") == "user"]
            pres4 = check_input(
                chat_kind="partner_main",
                input_kind="emoji_then_words",
                rendered_text=ptext4,
                expected_words=pw4,
                page_user_bubbles=pbubbles4,
                expected_topic_addr="main",
            )
            partner_records.append({
                "input_kind": "emoji_then_words",
                "session_id": main_sid,
                "reacted_message_id": ptarget_msg["id"],
                "expected_words": pw4,
                "page_user_bubbles": pbubbles4,
                "rendered_user_text": ptext4,
                "raw_request": praw4,
                "check": pres4,
            })
            log(f"  partner_main emoji_then_words: ok={pres4['ok']} lines={pres4['lines']!r}")

            # 4.5 main chat self-authored Task
            anth.reset_requests()
            ptask_name = "self-note-partner_main"
            pw5 = "Self-set task for partner_main: check draft status only."
            pdue_at = (datetime.now(timezone.utc) + timedelta(seconds=3)).strftime("%Y-%m-%dT%H:%M:%SZ")
            run_cli(
                cli_bin,
                ["task", "add", "--name", ptask_name, "--session-id", main_sid, "--at", pdue_at, "--message", pw5],
                env=caller_env_for(env, main_sid),
                cwd=root / "work",
            )
            praw5, ptext5 = wait_partner_harness_turn(pw5, "self_task")
            pres5 = check_input(
                chat_kind="partner_main",
                input_kind="self_task",
                rendered_text=ptext5,
                expected_words=pw5,
                task_name=ptask_name,
            )
            partner_records.append({
                "input_kind": "self_task",
                "session_id": main_sid,
                "task_name": ptask_name,
                "expected_words": pw5,
                "rendered_user_text": ptext5,
                "raw_request": praw5,
                "check": pres5,
            })
            log(f"  partner_main self_task: ok={pres5['ok']} fact={pres5['fact_line']!r}")

            # 4.6 user words in a topic with `main` -> carries topic address & answered in the topic
            top_sid = api("POST", "/api/sessions", {"partner": "main", "project_id": project_id})["id"]
            anth.reset_requests()
            pw6 = "Topic first words for partner: answer right in this topic!"
            before_top = count_results(top_sid)
            api("POST", f"/api/sessions/{top_sid}/messages", {"text": pw6})
            top_reply1 = wait_result_in(top_sid, before_top, "topic_words_1")
            praw6, ptext6 = find_matching_request(anth.requests(), pw6)
            top_row = wait_titled(top_sid, "partner topic title backfill")
            tbubbles1 = [m.get("text", "") for m in list_messages(top_sid) if m.get("type") == "user"]
            pres6 = check_input(
                chat_kind="partner_main",
                input_kind="topic_words_1",
                rendered_text=ptext6,
                expected_words=pw6,
                page_user_bubbles=tbubbles1,
                session_title=top_row.get("title"),
                require_title=True,
                expected_topic_addr=top_sid,
                expected_project_place=project_place_str,
            )
            partner_records.append({
                "input_kind": "topic_words_1",
                "session_id": top_sid,
                "expected_words": pw6,
                "session_title": top_row.get("title"),
                "topic_reply_text": top_reply1.get("text"),
                "page_user_bubbles": tbubbles1,
                "rendered_user_text": ptext6,
                "raw_request": praw6,
                "check": pres6,
            })
            log(f"  partner_main topic_words_1: ok={pres6['ok']} fact={pres6['fact_line']!r} title={top_row.get('title')!r}")

            # 4.7 Bare CLI `vibe send main` (replaces removed `agent run --bot main --sync` after #6696)
            anth.reset_requests()
            pw7 = "CLI send into partner_main: bare CLI input without caller session."
            cli_proc = subprocess.run(
                [str(cli_bin), "send", "main"],
                input=pw7,
                capture_output=True,
                text=True,
                env=env,
                cwd=str(root / "work"),
                timeout=90,
            )
            cli_raw = cli_proc.stdout.strip() or cli_proc.stderr.strip()
            praw7, ptext7 = wait_partner_harness_turn(pw7, "cli_run")
            pres7 = check_input(
                chat_kind="partner_main",
                input_kind="cli_run",
                rendered_text=ptext7,
                expected_words=pw7,
            )
            if cli_proc.returncode != 0:
                pres7["ok"] = False
                pres7["failures"].append(f"CLI vibe send main exited {cli_proc.returncode}: {cli_raw[:300]!r}")
            partner_records.append({
                "input_kind": "cli_run",
                "session_id": main_sid,
                "expected_words": pw7,
                "cli_exit_code": cli_proc.returncode,
                "cli_output": cli_raw[:500],
                "rendered_user_text": ptext7,
                "raw_request": praw7,
                "check": pres7,
            })
            log(f"  partner_main cli_run: ok={pres7['ok']} rc={cli_proc.returncode} fact={pres7['fact_line']!r}")

            # 4.8 follow-up words in the topic -> AGAIN answered in the topic (not hijacked by CLI run)
            anth.reset_requests()
            pw8 = "Topic follow-up after CLI run: answer in the topic again!"
            before_top2 = count_results(top_sid)
            api("POST", f"/api/sessions/{top_sid}/messages", {"text": pw8})
            top_reply2 = wait_result_in(top_sid, before_top2, "topic_words_2")
            praw8, ptext8 = find_matching_request(anth.requests(), pw8)
            tbubbles2 = [m.get("text", "") for m in list_messages(top_sid) if m.get("type") == "user"]
            pres8 = check_input(
                chat_kind="partner_main",
                input_kind="topic_words_2",
                rendered_text=ptext8,
                expected_words=pw8,
                page_user_bubbles=tbubbles2,
                require_title=False,
                expected_topic_addr=top_sid,
            )
            partner_records.append({
                "input_kind": "topic_words_2",
                "session_id": top_sid,
                "expected_words": pw8,
                "topic_reply_text": top_reply2.get("text"),
                "page_user_bubbles": tbubbles2,
                "rendered_user_text": ptext8,
                "raw_request": praw8,
                "check": pres8,
            })
            log(f"  partner_main topic_words_2: ok={pres8['ok']} fact={pres8['fact_line']!r}")

            # Final Point 4 check across all user-visible bubbles in main_sid and top_sid.
            main_bubbles = [m.get("text", "") for m in list_messages(main_sid) if m.get("type") == "user"]
            top_bubbles = [m.get("text", "") for m in list_messages(top_sid) if m.get("type") == "user"]
            assert main_bubbles == [pw1, pw_mention, pw4], f"partner_main main bubbles mismatch: {main_bubbles!r}"
            assert top_bubbles == [pw6, pw8], f"partner_main topic bubbles mismatch: {top_bubbles!r}"

            for rec in partner_records:
                if not rec["check"]["ok"]:
                    all_ok = False
            report["chats"]["partner_main"] = partner_records

            report["verdict"] = "PASS" if all_ok else "FAIL"
            report["finished_at"] = datetime.now(timezone.utc).isoformat()
        finally:
            try:
                run_cli(cli_bin, ["stop"], env=env, cwd=root / "work", timeout=30)
            except Exception as exc:
                log(f"Warning stopping service: {exc}")

    output_path.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")

    # Print crisp Markdown table to stdout.
    print("\n=== RC32 ROW 3 SUMMARY TABLE ===")
    print("| Chat | Input | OK | Fact line | WRITE_BACK_HOW | Failures |")
    print("| --- | --- | --- | --- | --- | --- |")
    for chat_kind, recs in report["chats"].items():
        for rec in recs:
            chk = rec["check"]
            fact = chk.get("fact_line", "").replace("|", "\\|")
            fails = "; ".join(chk.get("failures", [])).replace("|", "\\|") or "none"
            print(f"| {chat_kind} | {rec['input_kind']} | {'PASS' if chk['ok'] else 'FAIL'} | `{fact}` | {chk.get('has_write_back_how')} | {fails} |")
    print(f"\nVERDICT={report['verdict']}")
    return 0 if report["verdict"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
