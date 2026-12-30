#!/usr/bin/env python3
"""Hosted macOS arm64 signed-App press-rehearsal driver for rc36 Row 6.

Exercises the exact signed macOS press lifecycle on GitHub-hosted macos-26
(no sign-in, no real key, loopback-only mock Anthropic upstream):

  1. Seed taken-over `~/.local/bin/vibe` trampoline (exact `trampoline.rs`
     `standalone=False` script) + `desktop-migration.json` + backup dir,
     plus `~/.zprofile`/`~/.zshrc` adding `$HOME/.local/bin` to PATH.
  2. Station 1 (`V1`, signed `rc33`):
       - launch signed `Avibe.app`, hydrate, wait for `avault` + `model-hub-engine`
       - configure loopback Anthropic source + `c-loopback-fixture` on Vibey
       - ensure partner `main` (`ses_main`), pin model, turn Topics ON
         (`PUT /api/settings/experimental/topic-list {"enabled": true}`),
         create and seed a partner topic with `main`
       - verify 1 App / 1 service / 1 UI / 0 leftovers, topics readable,
         `~/.local/bin/vibe` byte-for-byte identical, and `vibe version` +
         `vibe status` from BOTH Terminal (`/bin/zsh -lc`) and script (`/bin/sh -c`)
  3. Stage active mid-stream Turn on partner `main` (`ses_main`) + 1 queued
     waiting message (`vibe send main --when next --no-reply`) + 1 held inbox
     message (`vibe send main --when later --no-reply`).
  4. Transition 1 — Real Desktop self-update button `V1 -> V2`:
       - measure `page_away_seconds`
       - verify Station 2 (`V2`): 1 App / 1 service / 1 UI / 0 leftovers,
         DB migration (`alembic_version`), Turn + waiting message completed ONCE
         (`restart_streak=1`, exact hit counts, exact 1 result row each, exact 1
         inbox read), topics readable, Terminal + script `vibe` answers `V2`,
         and `~/.local/bin/vibe` byte-for-byte identical (`#6779`).
  5. Stage unmodified `scripts/back.sh` (assert SHA-256 `510faf29...18300`) +
     `back.env` + pre-staged DMGs; run `--check` both ways.
  6. Stage fresh active partner Turn + waiting message on `ses_main`.
  7. Transition 2 — `back.sh V2 V1` from an Agent-like shell:
       - assert `vibe stop ended with 0`, NO `Force-killing lingering runtime`,
         `BACK ON <V1>`, clean env (no leaked `AVIBE_HOME`/`AVIBE_SESSION_ID`/
         `AVIBE_CALLER_*`), `page_away_seconds`
       - verify Station 3 (`V1`): all invariants, Turn + waiting message ONCE,
         topics STILL ON & readable on `V1`, Terminal + script `vibe` answers `V1`,
         and `~/.local/bin/vibe` byte-for-byte identical.
  8. Stage fresh active partner Turn + waiting message on `ses_main`.
  9. Transition 3 — `back.sh V1 V2` from an Agent-like shell:
       - assert `vibe stop ended with 0`, NO `Force-killing lingering runtime`,
         `BACK ON <V2>`, clean env, `page_away_seconds`
       - verify Station 4 (`V2`): all invariants, Turn + waiting message ONCE,
         prior history + partner topic intact across all 4 stations, Terminal +
         script `vibe` answers `V2`, and `~/.local/bin/vibe` byte-for-byte identical.
"""

from __future__ import annotations

from contextlib import closing, contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import fcntl
from functools import partial
import hashlib
import http.cookiejar
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import select
import shutil
import socket
import sqlite3
import subprocess
import sys
import threading
import time
from typing import Any
import urllib.error
import urllib.parse
import urllib.request
import uuid

import psutil

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts import run_macos_desktop_live_gate as gate  # noqa: E402
from scripts import _opencode_cut_helper as oc_helper  # noqa: E402

intel_smoke = gate.intel_smoke
rc8 = gate.rc8

V1_LABEL = os.environ["ROW3_V1_LABEL"]
V1_TAG = os.environ["ROW3_V1_TAG"]
V1_DMG = os.environ["ROW3_V1_DMG"]
V1_SHA256 = os.environ["ROW3_V1_SHA256"]

V2_LABEL = os.environ["ROW3_V2_LABEL"]
V2_TAG = os.environ["ROW3_V2_TAG"]
V2_DMG = os.environ["ROW3_V2_DMG"]
V2_SHA256 = os.environ["ROW3_V2_SHA256"]

TEAM_ID = os.environ.get("ROW3_TEAM_ID", "68B2SQ6YK3")
EXPECT_DB_SUBSTR = os.environ.get("ROW3_EXPECT_DB_SUBSTR", "").strip()
REQUIRE_BUTTON = os.environ.get("ROW3_REQUIRE_BUTTON", "0") == "1"
T1_ONLY = os.environ.get("ROW3_T1_ONLY", "0") == "1"
WITH_OPENCODE = os.environ.get("ROW3_WITH_OPENCODE", "0") == "1"
EXPECTED_BACK_SH_SHA256 = os.environ.get(
    "ROW3_BACK_SH_SHA256",
    "510faf29972c43a997571e198346cd6fae49da043fe7f87ad55767044fc18300",
)
EVIDENCE_DIR = Path(
    os.environ.get(
        "ROW3_EVIDENCE_DIR",
        str(Path(os.environ.get("RUNNER_TEMP", "/tmp")) / "row3-evidence"),
    )
)
PORT = 5123
MID = "c-loopback-fixture"
SERVICE_PHASE_RUNNING = "running"
TOKEN_RE = re.compile(r"(?:ROW6_TOKEN:|ROW3TOK_)([A-Za-z0-9_-]+)")
SENT_NUMBER_RE = re.compile(r"(?:Sent as [^/\s]+/|Kept for \S+ as )(\d+)")
FORBIDDEN_ENV_KEYS = (
    "AVIBE_HOME",
    "AVIBE_SESSION_ID",
    "AVIBE_CALLER_SESSION_ID",
    "AVIBE_CALLER_RUN_ID",
)


class Row6Error(RuntimeError):
    """Raised when a Row 6 signed-App press invariant fails."""


def _log(msg: str) -> None:
    print(f"[row6 {time.strftime('%H:%M:%S', time.gmtime())}] {msg}", flush=True)


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _mirror_has_desktop_update(tag: str, *, wait_s: float = 15.0) -> bool:
    """Return True if dl.avibe.bot/index/releases.json carries *tag*'s macOS arm64 update manifest."""
    url = "https://dl.avibe.bot/index/releases.json"
    deadline = time.monotonic() + wait_s
    while True:
        try:
            req = urllib.request.Request(
                url,
                headers={"Cache-Control": "no-cache", "User-Agent": "avibe-row6-probe"},
            )
            with urllib.request.urlopen(req, timeout=15) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            for rel in data.get("releases") or []:
                if (rel.get("tag_name") or rel.get("tag")) == tag:
                    names = {
                        a.get("name")
                        for a in (rel.get("assets") or [])
                        if isinstance(a, dict)
                    }
                    if "desktop-update-aarch64-apple-darwin.json" in names:
                        _log(f"Mirror dl.avibe.bot carries {tag} desktop-update-aarch64-apple-darwin.json")
                        return True
        except Exception as exc:
            _log(f"Checking mirror {tag}: {exc!r}")
        if time.monotonic() >= deadline:
            _log(f"Mirror dl.avibe.bot does not list {tag} desktop-update manifest yet; will use signed App in place")
            return False
        time.sleep(5.0)


def _render_taken_over_trampoline(pointer_path: Path) -> bytes:
    """Render the exact POSIX take-over trampoline matching `trampoline.rs` (`standalone=False`)."""
    escaped = str(pointer_path).replace("'", "'\\''")
    script = f"""#!/bin/sh
# AVIBE_DESKTOP_TRAMPOLINE_V1
# Managed by Avibe Desktop. Do not edit by hand.
set -eu

POINTER_FILE='{escaped}'
if [ ! -f "$POINTER_FILE" ] || [ -L "$POINTER_FILE" ]; then
  printf '%s\\n' 'Avibe Desktop runtime pointer is missing. Open Avibe Desktop to repair, or reinstall the CLI (re-run the install script).' >&2
  exit 1
fi

RUNTIME_ROOT=""
RUNTIME_ID=""
PYTHON_BIN=""
NODE_BIN=""
NPM_CLI=""
BACKENDS_ROOT=""
APP_BUNDLE_DIR=""

# Single-pass read on one open file descriptor so concurrent atomic updates to
# current-runtime.json never mix fields from two different Runtime slots.
while IFS= read -r line || [ -n "$line" ]; do
  trimmed="${{line#"${{line%%[! ]*}}"}}"
  trimmed="${{trimmed%"$(printf '\\r')"}}"
  case "$trimmed" in
    \\"runtime_root\\":*) key=RUNTIME_ROOT ; val="${{trimmed#\\"runtime_root\\":}}" ;;
    \\"runtime_id\\":*) key=RUNTIME_ID ; val="${{trimmed#\\"runtime_id\\":}}" ;;
    \\"python\\":*) key=PYTHON_BIN ; val="${{trimmed#\\"python\\":}}" ;;
    \\"node\\":*) key=NODE_BIN ; val="${{trimmed#\\"node\\":}}" ;;
    \\"npm_cli\\":*) key=NPM_CLI ; val="${{trimmed#\\"npm_cli\\":}}" ;;
    \\"backends_root\\":*) key=BACKENDS_ROOT ; val="${{trimmed#\\"backends_root\\":}}" ;;
    \\"app_bundle_dir\\":*) key=APP_BUNDLE_DIR ; val="${{trimmed#\\"app_bundle_dir\\":}}" ;;
    *) continue ;;
  esac
  val="${{val#"${{val%%[! ]*}}"}}"
  val="${{val%,}}"
  case "$val" in
    \\"*\\") val="${{val#\\"}}" ; val="${{val%\\"}}" ;;
    *) continue ;;
  esac
  case "$key" in
    RUNTIME_ROOT) RUNTIME_ROOT="$val" ;;
    RUNTIME_ID) RUNTIME_ID="$val" ;;
    PYTHON_BIN) PYTHON_BIN="$val" ;;
    NODE_BIN) NODE_BIN="$val" ;;
    NPM_CLI) NPM_CLI="$val" ;;
    BACKENDS_ROOT) BACKENDS_ROOT="$val" ;;
    APP_BUNDLE_DIR) APP_BUNDLE_DIR="$val" ;;
  esac
done < "$POINTER_FILE"

if [ -z "$RUNTIME_ROOT" ] || [ -z "$RUNTIME_ID" ] || [ -z "$PYTHON_BIN" ] || [ -z "$NODE_BIN" ] || [ -z "$NPM_CLI" ] || [ -z "$BACKENDS_ROOT" ]; then
  printf '%s\\n' 'Avibe Desktop runtime pointer is invalid. Open Avibe Desktop to repair, or reinstall the CLI (re-run the install script).' >&2
  exit 1
fi
if [ ! -d "$RUNTIME_ROOT" ] || [ -L "$RUNTIME_ROOT" ]; then
  printf '%s\\n' 'Avibe Desktop runtime root is invalid. Open Avibe Desktop to repair, or reinstall the CLI (re-run the install script).' >&2
  exit 1
fi
if [ ! -f "$RUNTIME_ROOT/.avibe-runtime.json" ] || [ -L "$RUNTIME_ROOT/.avibe-runtime.json" ]; then
  printf '%s\\n' 'Avibe Desktop runtime marker is missing. Open Avibe Desktop to repair, or reinstall the CLI (re-run the install script).' >&2
  exit 1
fi
case "$PYTHON_BIN" in
  "$RUNTIME_ROOT"/*) ;;
  *)
    printf '%s\\n' 'Avibe Desktop runtime pointer is invalid. Open Avibe Desktop to repair, or reinstall the CLI (re-run the install script).' >&2
    exit 1
    ;;
esac
if [ ! -x "$PYTHON_BIN" ]; then
  printf '%s\\n' 'Avibe Desktop runtime interpreter is missing. Open Avibe Desktop to repair, or reinstall the CLI (re-run the install script).' >&2
  exit 1
fi

_avibe_python_vars() {{
  export -p | while IFS= read -r _avibe_line; do
    case "$_avibe_line" in
      'export PYTHON'*|'declare -x PYTHON'*)
        _avibe_name="PYTHON${{_avibe_line#*PYTHON}}"
        _avibe_name="${{_avibe_name%%=*}}"
        case "$_avibe_name" in
          *[!A-Za-z0-9_]*) ;;
          *) printf '%s\\n' "$_avibe_name" ;;
        esac
        ;;
    esac
  done
}}
for _avibe_pyvar in $(_avibe_python_vars); do
  unset "$_avibe_pyvar"
done
unset _avibe_pyvar AVIBE_DESKTOP_SHELL VIBE_CURRENT_EXECUTABLE AVIBE_DESKTOP_APP_BUNDLE_DIR
export AVIBE_DESKTOP_MANAGED_RUNTIME=1
export AVIBE_DESKTOP_RUNTIME_ROOT="$RUNTIME_ROOT"
export AVIBE_DESKTOP_RUNTIME_ID="$RUNTIME_ID"
export VIBE_SHOW_RUNTIME_NODE_BIN="$NODE_BIN"
export AVIBE_DESKTOP_NPM_CLI="$NPM_CLI"
export AVIBE_DESKTOP_BACKENDS_ROOT="$BACKENDS_ROOT"
if [ -n "$APP_BUNDLE_DIR" ]; then
  export AVIBE_DESKTOP_APP_BUNDLE_DIR="$APP_BUNDLE_DIR"
fi
export PYTHONDONTWRITEBYTECODE=1
if [ -n "${{PATH:-}}" ]; then
  export PATH="$RUNTIME_ROOT/bin:$PATH"
else
  export PATH="$RUNTIME_ROOT/bin"
fi

exec "$PYTHON_BIN" -I -B -m vibe "$@"
"""
    return script.encode("utf-8")


def _seed_taken_over_cli_state(home: Path, avibe_home: Path) -> dict[str, Any]:
    """Seed the owner's taken-over `~/.local/bin/vibe` + `desktop-migration.json` + shell profiles."""
    app_data = home / "Library" / "Application Support" / "bot.avibe.desktop"
    app_data.mkdir(parents=True, exist_ok=True)
    pointer_path = app_data / "current-runtime.json"

    local_bin = home / ".local" / "bin"
    local_bin.mkdir(parents=True, exist_ok=True)
    trampoline_path = local_bin / "vibe"
    trampoline_bytes = _render_taken_over_trampoline(pointer_path)
    trampoline_path.write_bytes(trampoline_bytes)
    trampoline_path.chmod(0o755)

    backup_dir = app_data / "launcher-backups" / "row6-takeover"
    backup_dir.mkdir(parents=True, exist_ok=True)
    orig_bin = b"#!/bin/sh\necho legacy-vibe-before-takeover\n"
    (backup_dir / "backup.bin").write_bytes(orig_bin)
    (backup_dir / "backup.bin").chmod(0o755)
    (backup_dir / "backup.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "kind": "regular_file",
                "original_path": str(trampoline_path),
                "mode": 0o755,
                "sha256": _sha256_bytes(orig_bin),
                "created_at": "2026-12-28T00:00:00Z",
            },
            indent=2,
        ),
        encoding="utf-8",
    )

    resolved_home_key = str(avibe_home.resolve())
    migration_state = {
        "schema_version": 1,
        "homes": {
            resolved_home_key: {
                "offer_dismissed": True,
                "migrated_at": "2026-12-28T00:00:00Z",
                "original_launcher": str(trampoline_path),
                "launcher_backup_path": str(backup_dir),
                "autostart_was_on": False,
                "updated_at": "2026-12-28T00:00:00Z",
            }
        },
    }
    (app_data / "desktop-migration.json").write_text(
        json.dumps(migration_state, indent=2),
        encoding="utf-8",
    )

    profile_line = 'export PATH="$HOME/.local/bin:$PATH"\n'
    (home / ".zprofile").write_text(profile_line, encoding="utf-8")
    (home / ".zshrc").write_text(profile_line, encoding="utf-8")

    return {
        "trampoline_path": trampoline_path,
        "pointer_path": pointer_path,
        "initial_bytes": trampoline_bytes,
        "initial_sha256": _sha256_bytes(trampoline_bytes),
        "initial_size": len(trampoline_bytes),
    }


@dataclass
class TokenPlan:
    token: str
    hold_on_first_hit: bool
    answer: str
    hits: int = 0
    closing_nudge_hits: int = 0
    held: threading.Event = field(default_factory=threading.Event)
    closed: threading.Event = field(default_factory=threading.Event)
    completed: threading.Event = field(default_factory=threading.Event)


class MultiTurnMockUpstream(oc_helper.OpenCodeMockMixin):
    """Thread-safe loopback Anthropic SSE upstream supporting held Turns across transitions."""

    def __init__(self, *, dummy_key: str) -> None:
        self.dummy_key = dummy_key
        self.lock = threading.Lock()
        self.plans: dict[str, TokenPlan] = {}
        self.init_opencode_plans()
        self.failed = False
        self.failure_reasons: list[str] = []
        self.total_post_messages = 0
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self.port: int = 0

    def register(self, token: str, *, hold_on_first_hit: bool) -> TokenPlan:
        plan = TokenPlan(
            token=token,
            hold_on_first_hit=hold_on_first_hit,
            answer=f"ROW6_ANSWER:{token}",
        )
        with self.lock:
            self.plans[token] = plan
        return plan

    def record_failure(self, reason: str) -> None:
        with self.lock:
            self.failed = True
            self.failure_reasons.append(reason)

    def _resolve_plan_last_message(self, messages: list[dict[str, Any]]) -> TokenPlan | None:
        if not messages:
            return None
        last = messages[-1]
        if not isinstance(last, dict) or last.get("role") != "user":
            return None
        raw = json.dumps(last.get("content", ""), ensure_ascii=False)
        matches = TOKEN_RE.findall(raw)
        if not matches:
            return None
        tok = matches[-1]
        with self.lock:
            return self.plans.get(tok)

    def _resolve_plan_history(self, messages: list[dict[str, Any]]) -> TokenPlan | None:
        for msg in reversed(messages):
            if not isinstance(msg, dict) or msg.get("role") != "user":
                continue
            raw = json.dumps(msg.get("content", ""), ensure_ascii=False)
            matches = TOKEN_RE.findall(raw)
            if matches:
                tok = matches[-1]
                with self.lock:
                    return self.plans.get(tok)
        return None

    def start(self) -> int:
        upstream = self

        class _Handler(BaseHTTPRequestHandler):
            def setup(self) -> None:
                super().setup()
                self.connection.settimeout(10.0)

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def _authed(self) -> bool:
                return (
                    self.headers.get("x-api-key") == upstream.dummy_key
                    or self.headers.get("Authorization") == f"Bearer {upstream.dummy_key}"
                )

            def _reply_json(self, body: dict[str, Any], status: int = 200) -> None:
                raw = json.dumps(body).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self) -> None:  # noqa: N802
                if not self._authed():
                    self._reply_json({"error": "unauthorized"}, status=403)
                    return
                self._reply_json(
                    {
                        "data": [
                            {
                                "id": MID,
                                "display_name": MID,
                                "type": "model",
                                "created_at": "2026-12-20T00:00:00Z",
                            }
                        ],
                        "has_more": False,
                    }
                )

            def do_POST(self) -> None:  # noqa: N802
                if not self._authed():
                    upstream.record_failure("post_unauthorized")
                    self._reply_json({"error": "unauthorized"}, status=403)
                    return
                try:
                    length = int(self.headers.get("Content-Length") or "0")
                except ValueError:
                    length = 0
                if length <= 0 or length > 16 * 1024 * 1024:
                    upstream.record_failure("post_invalid_length")
                    self._reply_json({"error": "bad_length"}, status=400)
                    return
                body = json.loads(self.rfile.read(length).decode("utf-8"))
                parsed_path = urllib.parse.urlsplit(self.path).path
                if (
                    parsed_path == "/v1/messages"
                    and body == {"max_tokens": 0, "messages": []}
                    and type(body.get("max_tokens")) is int
                ):
                    self._reply_json(
                        {
                            "type": "error",
                            "error": {
                                "type": "invalid_request_error",
                                "message": "model is required",
                            },
                        },
                        status=400,
                    )
                    return
                if "count_tokens" in parsed_path:
                    self._reply_json({"input_tokens": 128})
                    return
                if parsed_path != "/v1/messages":
                    upstream.record_failure(f"unexpected_post:{parsed_path}")
                    self._reply_json({"error": "unexpected"}, status=400)
                    return

                if WITH_OPENCODE and oc_helper.handle_opencode_post(
                    self, upstream, body, default_model=MID
                ):
                    return

                if not body.get("stream"):
                    upstream.record_failure(f"unexpected_non_stream_post:{parsed_path}")
                    self._reply_json({"error": "unexpected"}, status=400)
                    return

                msgs = body.get("messages") or []
                last_raw = json.dumps(msgs[-1], ensure_ascii=False) if msgs else ""
                is_closing_nudge = bool(msgs) and "nobody reads the final message." in last_raw.lower()
                if is_closing_nudge:
                    # #6881 / #7066: scripted partner answered in final text; verify at most one
                    # closing-nudge follow-up per staged Turn and return an empty quiet end once
                    # (matching scripts/restore_point_guest.py::ends_quietly_when_asked_again).
                    nudge_plan = upstream._resolve_plan_history(msgs)
                    if nudge_plan is not None:
                        with upstream.lock:
                            nudge_plan.closing_nudge_hits += 1
                            nudge_no = nudge_plan.closing_nudge_hits
                            if nudge_no > 1:
                                upstream.failed = True
                                upstream.failure_reasons.append(
                                    f"duplicate_closing_nudge:{nudge_plan.token}:hit={nudge_no}"
                                )
                                self._reply_json({"error": "duplicate_closing_nudge"}, status=500)
                                return
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.send_header("Cache-Control", "no-cache")
                    self.end_headers()
                    for ev in (
                        {
                            "type": "message_start",
                            "message": {
                                "type": "message",
                                "role": "assistant",
                                "id": f"msg_{uuid.uuid4().hex}",
                                "model": MID,
                                "content": [],
                                "usage": {"input_tokens": 128, "output_tokens": 1},
                                "stop_reason": None,
                                "stop_sequence": None,
                            },
                        },
                        {
                            "type": "message_delta",
                            "delta": {"stop_reason": "end_turn", "stop_sequence": None},
                            "usage": {"output_tokens": 1},
                        },
                        {"type": "message_stop"},
                    ):
                        self.wfile.write(
                            f"event: {ev['type']}\ndata: {json.dumps(ev)}\n\n".encode("utf-8")
                        )
                        self.wfile.flush()
                    return

                plan = upstream._resolve_plan_last_message(msgs)
                if plan is None:
                    upstream.record_failure(f"unknown_token_in_last_msg:{last_raw[:160]}")
                    self._reply_json({"error": "unknown_token"}, status=400)
                    return

                with upstream.lock:
                    upstream.total_post_messages += 1
                    plan.hits += 1
                    hit_no = plan.hits
                    max_allowed = 2 if plan.hold_on_first_hit else 1
                    if hit_no > max_allowed:
                        upstream.failed = True
                        upstream.failure_reasons.append(
                            f"duplicate_execution:{plan.token}:hit={hit_no}"
                        )
                        self._reply_json({"error": "duplicate_hit"}, status=500)
                        return

                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-cache")
                self.end_headers()

                def send_sse(event_obj: dict[str, Any]) -> None:
                    frame = (
                        f"event: {event_obj['type']}\n"
                        f"data: {json.dumps(event_obj)}\n\n"
                    ).encode("utf-8")
                    self.wfile.write(frame)
                    self.wfile.flush()

                head = {
                    "type": "message",
                    "role": "assistant",
                    "id": f"msg_{uuid.uuid4().hex}",
                    "model": MID,
                    "content": [],
                    "usage": {"input_tokens": 128, "output_tokens": 1},
                    "stop_reason": None,
                    "stop_sequence": None,
                }
                send_sse({"type": "message_start", "message": head})
                send_sse(
                    {
                        "type": "content_block_start",
                        "index": 0,
                        "content_block": {"type": "text", "text": ""},
                    }
                )
                if plan.hold_on_first_hit and hit_no == 1:
                    try:
                        for chunk in ("par", "ti", "al"):
                            send_sse(
                                {
                                    "type": "content_block_delta",
                                    "index": 0,
                                    "delta": {"type": "text_delta", "text": chunk},
                                }
                            )
                    except (BrokenPipeError, ConnectionResetError, OSError):
                        plan.held.set()
                        plan.closed.set()
                        return
                    plan.held.set()
                    # Hold up to 300s so self-update download + swap finishes while Turn is mid-stream.
                    until = time.monotonic() + 300.0
                    while time.monotonic() < until:
                        try:
                            ready_r, _, _ = select.select([self.connection], [], [], 0.05)
                            if ready_r:
                                peek = self.connection.recv(1, socket.MSG_PEEK)
                                if not peek:
                                    break
                        except (ConnectionResetError, BrokenPipeError, OSError):
                            break
                    plan.closed.set()
                    return

                send_sse(
                    {
                        "type": "content_block_delta",
                        "index": 0,
                        "delta": {"type": "text_delta", "text": plan.answer},
                    }
                )
                send_sse({"type": "content_block_stop", "index": 0})
                send_sse(
                    {
                        "type": "message_delta",
                        "delta": {"stop_reason": "end_turn", "stop_sequence": None},
                        "usage": {"output_tokens": 8},
                    }
                )
                send_sse({"type": "message_stop"})
                plan.completed.set()

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self._server.daemon_threads = True
        self.port = int(self._server.server_address[1])
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return self.port

    def close(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
        if self._thread is not None:
            self._thread.join(timeout=3.0)
            self._thread = None


class LoopbackApiClient:
    """Minimal CSRF-aware loopback HTTP client with proxy disabled."""

    def __init__(self, port: int) -> None:
        self.port = port
        self.base_url = f"http://127.0.0.1:{port}"
        self.jar = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}),
            urllib.request.HTTPCookieProcessor(self.jar),
        )
        self._csrf: str | None = None

    def reset_csrf(self) -> None:
        self._csrf = None

    def _ensure_csrf(self) -> str:
        if self._csrf:
            return self._csrf
        data = self.call("GET", "/api/csrf-token")
        tok = data.get("csrf_token")
        if not isinstance(tok, str) or not tok:
            raise Row6Error("missing_csrf_token")
        self._csrf = tok
        return tok

    def get_raw(self, path: str, timeout: float = 5.0) -> tuple[int, dict[str, Any]]:
        req = urllib.request.Request(
            f"{self.base_url}{path}",
            headers={"Origin": self.base_url, "Host": f"127.0.0.1:{self.port}"},
            method="GET",
        )
        try:
            with self.opener.open(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
                return resp.status, json.loads(raw) if raw.strip() else {}
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", errors="replace")
            try:
                body = json.loads(raw) if raw.strip() else {}
            except ValueError:
                body = {"raw": raw[:200]}
            return exc.code, body

    def call(
        self,
        method: str,
        path: str,
        payload: dict[str, Any] | None = None,
        timeout: float = 45.0,
    ) -> dict[str, Any]:
        engine_deadline = time.monotonic() + 30.0
        while True:
            headers = {"Origin": self.base_url, "Host": f"127.0.0.1:{self.port}"}
            data: bytes | None = None
            if method != "GET":
                headers["X-Vibe-CSRF-Token"] = self._ensure_csrf()
                headers["Content-Type"] = "application/json"
                data = json.dumps(payload if payload is not None else {}).encode("utf-8")
            req = urllib.request.Request(
                f"{self.base_url}{path}", data=data, headers=headers, method=method
            )
            try:
                with self.opener.open(req, timeout=timeout) as resp:
                    raw = resp.read().decode("utf-8", errors="replace")
                    return json.loads(raw) if raw.strip() else {}
            except urllib.error.HTTPError as exc:
                if exc.code == 403 and method != "GET":
                    self._csrf = None
                    headers["X-Vibe-CSRF-Token"] = self._ensure_csrf()
                    req2 = urllib.request.Request(
                        f"{self.base_url}{path}", data=data, headers=headers, method=method
                    )
                    with self.opener.open(req2, timeout=timeout) as resp:
                        raw = resp.read().decode("utf-8", errors="replace")
                        return json.loads(raw) if raw.strip() else {}
                raw = exc.read().decode("utf-8", errors="replace")
                if (
                    exc.code == 503
                    and path.startswith("/api/models/")
                    and "engine_down" in raw
                    and time.monotonic() < engine_deadline
                ):
                    time.sleep(1.5)
                    continue
                raise Row6Error(f"http_{method}_{path}_{exc.code}:{raw[:240]}") from exc


@dataclass(frozen=True)
class CaseCensus:
    app_pids: tuple[int, ...]
    service_pids: tuple[int, ...]
    ui_pids: tuple[int, ...]
    supervisor_pids: tuple[int, ...]
    zombie_pids: tuple[int, ...]


class CaseProcessTracker:
    def __init__(self) -> None:
        self._known_pids: set[int] = set()

    def observe(self, pid: int) -> None:
        if pid > 0:
            self._known_pids.add(pid)


def inspect_case_processes(
    case_root: Path, *, tracker: CaseProcessTracker | None = None
) -> CaseCensus:
    cp = subprocess.run(
        ["/bin/ps", "-axo", "pid=,ppid=,stat=,command="],
        capture_output=True,
        text=True,
        check=False,
    )
    root_s = str(case_root)
    apps: list[int] = []
    services: list[int] = []
    uis: list[int] = []
    supervisors: list[int] = []
    zombies: list[int] = []
    live_case_pids: set[int] = set()
    zombie_candidates: list[tuple[int, int, str]] = []

    for line in cp.stdout.splitlines():
        parts = line.strip().split(None, 3)
        if len(parts) < 4:
            continue
        try:
            pid, ppid = int(parts[0]), int(parts[1])
        except ValueError:
            continue
        stat, cmd = parts[2], parts[3]
        if pid == os.getpid():
            continue
        if stat.startswith("Z"):
            zombie_candidates.append((pid, ppid, cmd))
            continue
        if root_s not in cmd:
            continue
        live_case_pids.add(pid)
        if tracker is not None:
            tracker.observe(pid)
        if "/Contents/MacOS/avibe-desktop" in cmd and "WebKit" not in cmd:
            apps.append(pid)
        elif "__restart-supervisor" in cmd or "vibe.restart_supervisor" in cmd:
            supervisors.append(pid)
        elif "vibe.ui_server" in cmd:
            uis.append(pid)
        elif "vibe.log_sink" in cmd:
            continue
        elif (
            "service_main.py" in cmd
            or "vibe.service_main" in cmd
            or re.search(r"(?:^|/)main\.py(?:\s|$)", cmd)
        ):
            services.append(pid)

    for pid, ppid, cmd in zombie_candidates:
        owned = (
            root_s in cmd
            or ppid in live_case_pids
            or (tracker is not None and pid in tracker._known_pids)
        )
        if owned:
            zombies.append(pid)

    return CaseCensus(
        app_pids=tuple(sorted(apps)),
        service_pids=tuple(sorted(services)),
        ui_pids=tuple(sorted(uis)),
        supervisor_pids=tuple(sorted(supervisors)),
        zombie_pids=tuple(sorted(zombies)),
    )


def inspect_service_lock(avibe_home: Path) -> dict[str, Any]:
    lock_path = avibe_home / "runtime" / "service.lock"
    if not lock_path.exists():
        return {"exists": False, "locked": False, "pid": None, "avibe_version": None, "phase": None}
    locked = False
    with lock_path.open("r+", encoding="utf-8") as fh:
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            locked = False
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        except BlockingIOError:
            locked = True
        fh.seek(0)
        raw = fh.read()
    try:
        meta = json.loads(raw) if raw.strip() else {}
    except ValueError:
        meta = {}
    return {
        "exists": True,
        "locked": locked,
        "pid": meta.get("pid") if isinstance(meta.get("pid"), int) else None,
        "avibe_version": meta.get("avibe_version"),
        "phase": meta.get("phase"),
    }


def read_pid_file(path: Path) -> int | None:
    try:
        first = path.read_text(encoding="utf-8").strip().splitlines()[0].strip()
        val = int(first)
        return val if val > 0 else None
    except (OSError, ValueError, IndexError):
        return None


@contextmanager
def ro_sqlite(avibe_home: Path):
    db_path = avibe_home / "state" / "vibe.sqlite"
    with closing(sqlite3.connect(f"{db_path.as_uri()}?mode=ro", uri=True, timeout=5.0)) as conn:
        conn.row_factory = sqlite3.Row
        yield conn


def _db_rev(avibe_home: Path) -> str | None:
    db_path = avibe_home / "state" / "vibe.sqlite"
    if not db_path.is_file():
        return None
    with ro_sqlite(avibe_home) as conn:
        row = conn.execute("SELECT version_num FROM alembic_version LIMIT 1").fetchone()
        return str(row["version_num"]) if row else None


def wait_until(predicate: Any, *, timeout: float, interval: float = 0.15, label: str = "condition") -> Any:
    deadline = time.monotonic() + timeout
    while True:
        val = predicate()
        if val:
            return val
        if time.monotonic() >= deadline:
            raise Row6Error(f"timeout_waiting_for:{label}")
        time.sleep(min(interval, max(0.01, deadline - time.monotonic())))


class PageAwayMonitor:
    """Polls /ready every 0.15s during a transition to record exact page downtime."""

    def __init__(self, api: LoopbackApiClient, *, expected_pkg_ver: str) -> None:
        self.api = api
        self.expected_pkg_ver = expected_pkg_ver
        self.down_at: float | None = None
        self.up_at: float | None = None
        self.down_samples = 0
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)

    def start(self) -> "PageAwayMonitor":
        self._thread.start()
        return self

    def _run(self) -> None:
        saw_down = False
        while not self._stop.is_set():
            try:
                st_r, r_body = self.api.get_raw("/ready", timeout=1.0)
                is_up = st_r == 200 and r_body.get("ready") is True
                ver = None
                if is_up:
                    st_v, v_body = self.api.get_raw("/api/version", timeout=1.0)
                    ver = v_body.get("current") if st_v == 200 else None
            except Exception:
                is_up, ver = False, None
            now = time.monotonic()
            if not is_up:
                self.down_samples += 1
                if self.down_at is None:
                    self.down_at = now
                saw_down = True
            elif saw_down and ver == self.expected_pkg_ver and self.up_at is None:
                self.up_at = now
                break
            time.sleep(0.15)

    def finish(self) -> dict[str, Any]:
        self._stop.set()
        self._thread.join(timeout=3.0)
        away = (
            round(self.up_at - self.down_at, 2)
            if (self.down_at is not None and self.up_at is not None)
            else None
        )
        return {"page_away_seconds": away, "down_samples": self.down_samples}


def _env_var_names_for_pid(pid: int) -> list[str]:
    env = psutil.Process(pid).environ()
    return sorted(
        k
        for k in env
        if k.startswith("AVIBE_") or k in {"HOME", "USER", "LOGNAME", "PATH", "SHELL", "TMPDIR"}
    )


def _live_runtime_id(svc_pid: int) -> str:
    return str(psutil.Process(svc_pid).environ().get("AVIBE_DESKTOP_RUNTIME_ID") or "")


def verify_station_processes(
    *,
    stage: str,
    case_root: Path,
    avibe_home: Path,
    api: LoopbackApiClient,
    expected_pkg_ver: str,
    tracker: CaseProcessTracker,
    check_clean_env: bool,
    driver_children: list[subprocess.Popen[Any]] | None = None,
    settle_timeout: float = 35.0,
) -> dict[str, Any]:
    api.reset_csrf()

    def _reap_driver_children() -> None:
        for ch in driver_children or ():
            ch.poll()

    def _ready_version() -> dict[str, Any] | None:
        _reap_driver_children()
        try:
            st_r, r_body = api.get_raw("/ready", timeout=3.0)
            st_v, v_body = api.get_raw("/api/version", timeout=3.0)
            if (
                st_r == 200
                and r_body.get("ready") is True
                and st_v == 200
                and v_body.get("current") == expected_pkg_ver
                and v_body.get("managed_by") == "desktop"
            ):
                return {
                    "version": v_body["current"],
                    "desktop_runtime_id": r_body.get("desktop_runtime_id"),
                }
        except Exception:
            return None
        return None

    http_info = wait_until(_ready_version, timeout=240.0, interval=0.25, label=f"{stage}:ready")

    def _settled() -> tuple[CaseCensus, dict[str, Any], int, int] | None:
        _reap_driver_children()
        census = inspect_case_processes(case_root, tracker=tracker)
        lock = inspect_service_lock(avibe_home)
        svc_pid = read_pid_file(avibe_home / "runtime" / "vibe.pid")
        ui_pid = read_pid_file(avibe_home / "runtime" / "vibe-ui.pid")
        if (
            len(census.app_pids) == 1
            and len(census.service_pids) == 1
            and len(census.ui_pids) == 1
            and len(census.supervisor_pids) == 0
            and len(census.zombie_pids) == 0
            and lock["locked"] is True
            and lock["pid"] == census.service_pids[0]
            and lock["phase"] == SERVICE_PHASE_RUNNING
            and lock["avibe_version"] == expected_pkg_ver
            and svc_pid == census.service_pids[0]
            and ui_pid == census.ui_pids[0]
        ):
            return census, lock, svc_pid, ui_pid
        return None

    try:
        census, lock, svc_pid, ui_pid = wait_until(
            _settled, timeout=settle_timeout, interval=0.2, label=f"{stage}:settled"
        )
    except Row6Error:
        census = inspect_case_processes(case_root, tracker=tracker)
        lock = inspect_service_lock(avibe_home)
        raise Row6Error(
            f"{stage}:process_invariant_failed apps={census.app_pids} svcs={census.service_pids} "
            f"uis={census.ui_pids} sups={census.supervisor_pids} zombies={census.zombie_pids} "
            f"lock={lock}"
        ) from None

    app_pid = census.app_pids[0]
    env_info: dict[str, Any] = {}
    if check_clean_env:
        app_names = _env_var_names_for_pid(app_pid)
        svc_names = _env_var_names_for_pid(svc_pid)
        app_leaked = [k for k in FORBIDDEN_ENV_KEYS if k in app_names]
        svc_leaked = [k for k in FORBIDDEN_ENV_KEYS if k in svc_names]
        env_info = {
            "app_env_names": app_names,
            "svc_env_names": svc_names,
            "app_leaked": app_leaked,
            "svc_leaked": svc_leaked,
        }
        if app_leaked or svc_leaked:
            raise Row6Error(f"{stage}:leaked_env app={app_leaked} svc={svc_leaked}")

    return {
        "app_pid": app_pid,
        "service_pid": svc_pid,
        "ui_pid": ui_pid,
        "app_count": 1,
        "service_count": 1,
        "ui_count": 1,
        "supervisor_count": 0,
        "zombie_count": 0,
        "lock_pid": lock["pid"],
        "version": http_info["version"],
        "desktop_runtime_id": http_info["desktop_runtime_id"],
        "db_revision": _db_rev(avibe_home),
        **({"env_check": env_info} if env_info else {}),
    }


def verify_health_and_ui_pid_under_load(
    *,
    stage: str,
    case_root: Path,
    avibe_home: Path,
    expected_ui_pid: int,
    port: int = PORT,
    duration_s: float = 6.0,
) -> dict[str, Any]:
    """Verify #6930 under real busy load (active Turn/Watch/Task + API storm + 2.5s SQLite write lock):
    1. Every GET /health returns HTTP 200 {"status": "ok"} promptly (independent of stalled workers/DB).
    2. vibe-ui keeps its exact PID and is NOT restarted.
    """
    ui_pid_before = read_pid_file(avibe_home / "runtime" / "vibe-ui.pid")
    if ui_pid_before != expected_ui_pid:
        raise Row6Error(
            f"{stage}:ui_pid_mismatch_before_load file={ui_pid_before} expected={expected_ui_pid}"
        )

    stop_storm = threading.Event()
    storm_calls = 0
    storm_lock = threading.Lock()
    db_lock_held_s = 0.0
    db_lock_err: list[str] = []

    def _api_worker(idx: int) -> None:
        nonlocal storm_calls
        cli = LoopbackApiClient(port)
        paths = ("/api/sessions", "/api/inbox?limit=50", "/api/archived-chats?limit=30")
        i = idx
        while not stop_storm.is_set():
            try:
                cli.get_raw(paths[i % len(paths)], timeout=4.0)
            except Exception:
                pass
            with storm_lock:
                storm_calls += 1
            i += 1

    def _sqlite_writer_lock() -> None:
        nonlocal db_lock_held_s
        db_path = avibe_home / "state" / "vibe.sqlite"
        try:
            conn = sqlite3.connect(str(db_path), timeout=10.0, isolation_level=None)
            try:
                t0 = time.monotonic()
                conn.execute("BEGIN IMMEDIATE")
                time.sleep(2.5)
                conn.execute("ROLLBACK")
                db_lock_held_s = round(time.monotonic() - t0, 3)
            finally:
                conn.close()
        except Exception as exc:
            db_lock_err.append(repr(exc))

    workers = [
        threading.Thread(target=_api_worker, args=(i,), daemon=True) for i in range(10)
    ]
    writer = threading.Thread(target=_sqlite_writer_lock, daemon=True)
    for w in workers:
        w.start()
    writer.start()

    latencies_ms: list[float] = []
    bad_responses: list[dict[str, Any]] = []
    probe_cli = LoopbackApiClient(port)
    t_end = time.monotonic() + duration_s
    try:
        while time.monotonic() < t_end or len(latencies_ms) < 20:
            t0 = time.perf_counter()
            st, body = probe_cli.get_raw("/health", timeout=2.5)
            ms = round((time.perf_counter() - t0) * 1000.0, 2)
            latencies_ms.append(ms)
            if st != 200 or body.get("status") != "ok":
                bad_responses.append({"status": st, "body": body, "ms": ms})
            if len(latencies_ms) >= 20 and time.monotonic() >= t_end:
                break
            time.sleep(0.25)
    finally:
        stop_storm.set()
        writer.join(timeout=8.0)
        for w in workers:
            w.join(timeout=5.0)

    # Brief settle to confirm supervisor/monitor did not restart vibe-ui right after the load burst.
    time.sleep(1.5)
    ui_pid_after = read_pid_file(avibe_home / "runtime" / "vibe-ui.pid")
    census_after = inspect_case_processes(case_root)
    if bad_responses:
        raise Row6Error(f"{stage}:health_failed_under_load:{bad_responses[:3]}")
    if ui_pid_after != expected_ui_pid or census_after.ui_pids != (expected_ui_pid,):
        raise Row6Error(
            f"{stage}:ui_restarted_under_load before={expected_ui_pid} "
            f"after_file={ui_pid_after} after_ps={census_after.ui_pids}"
        )

    sorted_ms = sorted(latencies_ms)
    p95_idx = min(len(sorted_ms) - 1, max(0, int(len(sorted_ms) * 0.95) - 1))
    res = {
        "probes": len(latencies_ms),
        "all_200_ok": True,
        "median_ms": sorted_ms[len(sorted_ms) // 2],
        "p95_ms": sorted_ms[p95_idx],
        "max_ms": sorted_ms[-1],
        "concurrent_api_calls": storm_calls,
        "sqlite_write_lock_held_s": db_lock_held_s,
        "sqlite_lock_errors": db_lock_err,
        "ui_pid_before": ui_pid_before,
        "ui_pid_after": ui_pid_after,
        "ui_pid_unchanged": True,
    }
    _log(
        f"[{stage}] #6930 /health under load PASS: probes={res['probes']} all_200=True "
        f"p95={res['p95_ms']}ms max={res['max_ms']}ms storm_calls={storm_calls} "
        f"sqlite_lock={db_lock_held_s}s ui_pid={ui_pid_before} (unchanged)"
    )
    return res


def verify_trampoline_and_cli(
    *,
    stage: str,
    home: Path,
    trampoline_meta: dict[str, Any],
    expected_pkg_ver: str,
) -> dict[str, Any]:
    """Verify `~/.local/bin/vibe` byte-equality (#6779) + Terminal & script `vibe` answers."""
    trampoline_path: Path = trampoline_meta["trampoline_path"]
    pointer_path: Path = trampoline_meta["pointer_path"]

    if trampoline_path.is_symlink() or not trampoline_path.is_file():
        raise Row6Error(f"{stage}:trampoline_not_regular_file")
    actual_bytes = trampoline_path.read_bytes()
    actual_sha = _sha256_bytes(actual_bytes)
    if actual_bytes != trampoline_meta["initial_bytes"] or actual_sha != trampoline_meta["initial_sha256"]:
        raise Row6Error(
            f"{stage}:trampoline_modified got_sha={actual_sha} expected_sha={trampoline_meta['initial_sha256']}"
        )

    def _pointer_matches() -> dict[str, Any] | None:
        try:
            doc = json.loads(pointer_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if isinstance(doc, dict) and doc.get("runtime_version") == expected_pkg_ver:
            return doc
        return None

    pointer_doc = wait_until(
        _pointer_matches, timeout=20.0, interval=0.25, label=f"{stage}:current_runtime_pointer"
    )

    login_user = os.environ.get("USER", "runner")
    base_clean = {
        "HOME": str(home),
        "USER": login_user,
        "LOGNAME": login_user,
        "SHELL": "/bin/zsh",
        "LC_ALL": "C",
        "TMPDIR": os.environ.get("TMPDIR", "/tmp"),
    }

    # 1. Terminal login shell (`/bin/zsh -lc`): picks up ~/.zprofile PATH="$HOME/.local/bin:$PATH"
    term_env = {**base_clean, "PATH": "/usr/bin:/bin:/usr/sbin:/sbin"}
    cp_term_which = subprocess.run(
        ["/bin/zsh", "-lc", "command -v vibe"],
        cwd="/",
        env=term_env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    cp_term_ver = subprocess.run(
        ["/bin/zsh", "-lc", "vibe version"],
        cwd="/",
        env=term_env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    cp_term_st = subprocess.run(
        ["/bin/zsh", "-lc", "vibe status"],
        cwd="/",
        env=term_env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    resolved_which = cp_term_which.stdout.strip()
    if cp_term_which.returncode != 0 or Path(resolved_which).resolve() != trampoline_path.resolve():
        raise Row6Error(
            f"{stage}:terminal_which_mismatch rc={cp_term_which.returncode} got={resolved_which!r} exp={trampoline_path}"
        )
    if cp_term_ver.returncode != 0 or expected_pkg_ver not in cp_term_ver.stdout:
        raise Row6Error(
            f"{stage}:terminal_version_mismatch rc={cp_term_ver.returncode} out={cp_term_ver.stdout!r} err={cp_term_ver.stderr[-200:]!r}"
        )
    if cp_term_st.returncode != 0 or '"running": true' not in cp_term_st.stdout.lower().replace(":true", ": true"):
        if cp_term_st.returncode != 0 or "running" not in cp_term_st.stdout.lower():
            raise Row6Error(
                f"{stage}:terminal_status_failed rc={cp_term_st.returncode} out={cp_term_st.stdout[:240]!r} err={cp_term_st.stderr[-200:]!r}"
            )

    # 2. Non-interactive script (`/bin/sh -c`) with ~/.local/bin on PATH (no login profile)
    script_env = {**base_clean, "PATH": f"{home / '.local' / 'bin'}:/usr/bin:/bin:/usr/sbin:/sbin"}
    cp_sh_ver = subprocess.run(
        ["/bin/sh", "-c", "vibe version"],
        cwd="/",
        env=script_env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    cp_sh_st = subprocess.run(
        ["/bin/sh", "-c", "vibe status"],
        cwd="/",
        env=script_env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    if cp_sh_ver.returncode != 0 or expected_pkg_ver not in cp_sh_ver.stdout:
        raise Row6Error(
            f"{stage}:script_version_mismatch rc={cp_sh_ver.returncode} out={cp_sh_ver.stdout!r} err={cp_sh_ver.stderr[-200:]!r}"
        )
    if cp_sh_st.returncode != 0 or "running" not in cp_sh_st.stdout.lower():
        raise Row6Error(
            f"{stage}:script_status_failed rc={cp_sh_st.returncode} out={cp_sh_st.stdout[:240]!r} err={cp_sh_st.stderr[-200:]!r}"
        )

    return {
        "trampoline_byte_equal": True,
        "trampoline_sha256": actual_sha,
        "pointer_runtime_version": pointer_doc.get("runtime_version"),
        "terminal_vibe_path": resolved_which,
        "terminal_version": cp_term_ver.stdout.strip(),
        "terminal_status_rc": cp_term_st.returncode,
        "script_version": cp_sh_ver.stdout.strip(),
        "script_status_rc": cp_sh_st.returncode,
    }


def run_trampoline_vibe(
    args: list[str],
    *,
    home: Path,
    session_id: str | None = None,
    stdin_text: str | None = None,
    timeout: float = 45.0,
) -> subprocess.CompletedProcess[str]:
    login_user = os.environ.get("USER", "runner")
    env = {
        "HOME": str(home),
        "USER": login_user,
        "LOGNAME": login_user,
        "SHELL": "/bin/zsh",
        "LC_ALL": "C",
        "PATH": f"{home / '.local' / 'bin'}:/usr/bin:/bin:/usr/sbin:/sbin",
        "TMPDIR": os.environ.get("TMPDIR", "/tmp"),
    }
    if session_id:
        env["AVIBE_SESSION_ID"] = session_id
    return subprocess.run(
        [str(home / ".local" / "bin" / "vibe"), *args],
        cwd="/",
        env=env,
        input=stdin_text,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def configure_loopback_route(api: LoopbackApiClient, *, upstream_port: int, dummy_key: str) -> None:
    sources = api.call("GET", "/api/models/sources").get("sources") or []
    if not sources:
        deadline = time.monotonic() + 30.0
        while True:
            try:
                api.call(
                    "POST",
                    "/api/models/sources",
                    {
                        "kind": "api_key",
                        "vendor": "anthropic",
                        "protocol": "anthropic",
                        "display_name": "Row6 Loopback",
                        "base_url": f"http://127.0.0.1:{upstream_port}",
                        "key": dummy_key,
                    },
                )
                break
            except Row6Error as exc:
                if "engine_down" in str(exc) and time.monotonic() < deadline:
                    time.sleep(2.0)
                    continue
                raise
        sources = api.call("GET", "/api/models/sources").get("sources") or []
    if len(sources) != 1:
        raise Row6Error(f"expected_single_source:{len(sources)}")
    src_id = sources[0]["id"]
    order = (
        api.call("GET", "/api/models/agents/vibey/sources")
        .get("agent", {})
        .get("sources", {})
        .get("order")
    )
    if order != [src_id]:
        api.call("PUT", "/api/models/agents/vibey/sources", {"order": [src_id]})
    catalog = (
        api.call("GET", "/api/models/agents/vibey/models")
        .get("agent", {})
        .get("catalog_models")
        or []
    )
    if not any(m.get("id") == MID for m in catalog):
        candidates = (
            api.call("GET", "/api/models/agents/vibey/models/candidates")
            .get("candidates", {})
            .get("providers")
            or []
        )
        matches = [c for c in candidates if c.get("id") == MID]
        if len(matches) != 1:
            raise Row6Error(f"missing_candidate_model:{MID}")
        choice = matches[0]
        fields = (
            "id",
            "display_name",
            "origin",
            "models_dev_id",
            "context_window",
            "max_output_tokens",
            "input_modalities",
            "output_modalities",
            "supports_tools",
            "supports_reasoning",
            "reasoning_efforts",
        )
        draft = lambda item: {k: item[k] for k in fields if k in item}  # noqa: E731
        supp = choice["suppliers"][0]
        base = [draft(item) for item in catalog]
        api.call(
            "PUT",
            "/api/models/agents/vibey/models",
            {
                "baseline": base,
                "models": [*base, draft(choice)],
                "expected_suppliers": {
                    MID: [{"source_id": supp["source_id"], "model_id": supp["model_id"]}]
                },
            },
        )


def verify_topics_readable(
    *,
    stage: str,
    api: LoopbackApiClient,
    topic_sid: str,
    topic_seed_marker: str,
    check_rc33_setting_endpoint: bool = False,
) -> dict[str, Any]:
    setting_enabled = None
    if check_rc33_setting_endpoint:
        st_s, s_body = api.get_raw("/api/settings/experimental/topic-list", timeout=10.0)
        if st_s != 200 or s_body.get("enabled") is not True:
            raise Row6Error(f"{stage}:rc33_topic_list_setting_not_on st={st_s} body={s_body}")
        setting_enabled = True

    st_t, t_body = api.get_raw("/api/topic-list", timeout=15.0)
    if st_t != 200:
        raise Row6Error(f"{stage}:topic_list_get_failed st={st_t} body={t_body}")
    raw_t = json.dumps(t_body, ensure_ascii=False)
    if topic_sid not in raw_t:
        raise Row6Error(f"{stage}:topic_missing_from_topic_list:{topic_sid}")

    st_m, m_body = api.get_raw(f"/api/sessions/{topic_sid}/messages", timeout=15.0)
    if st_m != 200 or topic_seed_marker not in json.dumps(m_body, ensure_ascii=False):
        raise Row6Error(f"{stage}:topic_messages_unreadable st={st_m} body={json.dumps(m_body, ensure_ascii=False)[:300]}")
    return {
        "topic_list_http": st_t,
        "topic_present": True,
        "topic_seed_readable": True,
        **({"rc33_setting_enabled": setting_enabled} if setting_enabled is not None else {}),
    }


@dataclass
class PartnerWorkload:
    label: str
    turn_plan: TokenPlan
    turn_id: str
    queued_plan: TokenPlan
    later_token: str
    later_number: int
    prior_turn_count: int
    prior_result_count: int


def stage_partner_turn_and_waiting_message(
    *,
    label: str,
    api: LoopbackApiClient,
    upstream: MultiTurnMockUpstream,
    avibe_home: Path,
    home: Path,
    sender_sid: str,
) -> PartnerWorkload:
    """Start 1 mid-stream Turn on partner `main` (`ses_main`) + 1 queued `--when next` + 1 held `--when later`."""
    with ro_sqlite(avibe_home) as conn:
        prior_turns = int(
            conn.execute(
                "SELECT count(*) FROM session_turns WHERE session_id = 'ses_main'"
            ).fetchone()[0]
        )
        prior_results = int(
            conn.execute(
                "SELECT count(*) FROM messages WHERE session_id = 'ses_main' "
                "AND context_seq IS NOT NULL AND author = 'agent' "
                "AND (coalesce(content_text, '') LIKE 'ROW6_ANSWER:%' "
                "OR coalesce(json_extract(content_json, '$.model.message.content[0].text'), '') LIKE 'ROW6_ANSWER:%')"
            ).fetchone()[0]
        )

    t_tok = f"{label}_turn_{uuid.uuid4().hex[:8]}"
    turn_plan = upstream.register(t_tok, hold_on_first_hit=True)
    resp = api.call(
        "POST",
        "/api/sessions/ses_main/messages",
        {"text": f"Partner mid-turn work ROW6_TOKEN:{t_tok}"},
    )
    if resp.get("ok") is not True or resp.get("queued"):
        raise Row6Error(f"{label}:partner_turn_submit_failed:{resp}")
    if not turn_plan.held.wait(timeout=60.0):
        raise Row6Error(f"{label}:partner_turn_never_held_upstream")

    state = api.call("GET", "/api/sessions/ses_main/turn-state")
    if state.get("foreground") != "running" or not state.get("in_flight"):
        raise Row6Error(f"{label}:partner_turn_not_active:{state}")

    with ro_sqlite(avibe_home) as conn:
        rows = conn.execute(
            "SELECT id, state FROM session_turns WHERE session_id = 'ses_main' ORDER BY created_at, id"
        ).fetchall()
    if len(rows) != prior_turns + 1 or rows[-1]["state"] != "active":
        raise Row6Error(
            f"{label}:unexpected_partner_turns count={len(rows)} prior={prior_turns} last={dict(rows[-1]) if rows else None}"
        )
    turn_id = str(rows[-1]["id"])

    # Queue 1 waiting message (`--when next`) to partner `main` via taken-over `~/.local/bin/vibe`.
    q_tok = f"{label}_next_{uuid.uuid4().hex[:8]}"
    queued_plan = upstream.register(q_tok, hold_on_first_hit=False)
    cp_next = run_trampoline_vibe(
        ["send", "main", "--when", "next", "--no-reply"],
        home=home,
        session_id=sender_sid,
        stdin_text=f"Waiting message for main ROW6_TOKEN:{q_tok}\n",
        timeout=30.0,
    )
    if cp_next.returncode != 0:
        raise Row6Error(
            f"{label}:vibe_send_next_failed rc={cp_next.returncode} err={cp_next.stderr.strip()[:240]}"
        )

    # Also stage 1 held inbox message (`--when later`) to partner `main`.
    l_tok = f"{label}_later_{uuid.uuid4().hex[:8]}"
    cp_later = run_trampoline_vibe(
        ["send", "main", "--when", "later", "--no-reply"],
        home=home,
        session_id=sender_sid,
        stdin_text=f"Held inbox letter for main ROW6_TOKEN:{l_tok}\n",
        timeout=30.0,
    )
    if cp_later.returncode != 0:
        raise Row6Error(
            f"{label}:vibe_send_later_failed rc={cp_later.returncode} err={cp_later.stderr.strip()[:240]}"
        )
    m_num = SENT_NUMBER_RE.search(cp_later.stdout)
    if not m_num:
        raise Row6Error(f"{label}:vibe_send_later_missing_number:{cp_later.stdout.strip()[:160]}")
    later_number = int(m_num.group(1))
    with ro_sqlite(avibe_home) as conn:
        row = conn.execute(
            "SELECT held_state FROM agent_messages WHERE number = ? AND receiver_session_id = 'ses_main'",
            (later_number,),
        ).fetchone()
    if row is None or row["held_state"] != "waiting":
        raise Row6Error(f"{label}:later_letter_not_waiting:{later_number}")

    _log(
        f"[{label}] Staged partner ses_main active turn={turn_id} (tok={t_tok}), "
        f"queued --when next (tok={q_tok}), held --when later #{later_number}"
    )
    return PartnerWorkload(
        label=label,
        turn_plan=turn_plan,
        turn_id=turn_id,
        queued_plan=queued_plan,
        later_token=l_tok,
        later_number=later_number,
        prior_turn_count=prior_turns,
        prior_result_count=prior_results,
    )


def verify_partner_workload_completed_once(
    *,
    workload: PartnerWorkload,
    api: LoopbackApiClient,
    upstream: MultiTurnMockUpstream,
    avibe_home: Path,
    home: Path,
) -> dict[str, Any]:
    lbl = workload.label
    if not workload.turn_plan.closed.wait(timeout=30.0):
        raise Row6Error(f"{lbl}:partner_turn_stream_never_closed")
    if not workload.turn_plan.completed.wait(timeout=120.0):
        raise Row6Error(f"{lbl}:partner_turn_never_resumed_completed")
    if not workload.queued_plan.completed.wait(timeout=120.0):
        raise Row6Error(f"{lbl}:waiting_message_never_completed")

    def _main_idle() -> bool:
        st = api.call("GET", "/api/sessions/ses_main/turn-state")
        return (
            st.get("foreground") == "idle"
            and st.get("in_flight") is False
            and st.get("pending_input_count") == 0
            and st.get("pending_activity_output_count") == 0
        )

    wait_until(_main_idle, timeout=60.0, interval=0.25, label=f"{lbl}:ses_main_idle")
    if upstream.failed:
        raise Row6Error(f"{lbl}:upstream_failed:{upstream.failure_reasons[:4]}")

    with ro_sqlite(avibe_home) as conn:
        turns = conn.execute(
            "SELECT id, state, terminal_outcome, "
            "coalesce(json_extract(start_receipt_json, '$.restart_streak'), 0) AS streak "
            "FROM session_turns WHERE session_id = 'ses_main' ORDER BY created_at, id"
        ).fetchall()
        results = conn.execute(
            "SELECT id, type, json_extract(metadata_json, '$.turn_id') AS turn_id, "
            "coalesce(nullif(trim(content_text), ''), trim(json_extract(content_json, '$.model.message.content[0].text'))) AS answer_text "
            "FROM messages WHERE session_id = 'ses_main' "
            "AND context_seq IS NOT NULL AND author = 'agent' "
            "AND (coalesce(content_text, '') LIKE 'ROW6_ANSWER:%' "
            "OR coalesce(json_extract(content_json, '$.model.message.content[0].text'), '') LIKE 'ROW6_ANSWER:%') "
            "ORDER BY context_seq, id"
        ).fetchall()

    exp_turns = workload.prior_turn_count + 2
    exp_results = workload.prior_result_count + 2
    if len(turns) != exp_turns:
        raise Row6Error(f"{lbl}:turn_count_mismatch exp={exp_turns} got={len(turns)}")
    if len(results) != exp_results:
        raise Row6Error(f"{lbl}:result_count_mismatch exp={exp_results} got={len(results)}")

    resumed_turn = turns[-2]
    queued_turn = turns[-1]
    if (
        resumed_turn["id"] != workload.turn_id
        or resumed_turn["state"] != "terminal"
        or resumed_turn["terminal_outcome"] != "completed"
    ):
        raise Row6Error(f"{lbl}:resumed_turn_mismatch:{dict(resumed_turn)}")
    if int(resumed_turn["streak"]) != 1:
        raise Row6Error(f"{lbl}:resumed_turn_restart_streak:{resumed_turn['streak']}")
    if queued_turn["state"] != "terminal" or queued_turn["terminal_outcome"] != "completed":
        raise Row6Error(f"{lbl}:queued_turn_mismatch:{dict(queued_turn)}")

    res_turn = results[-2]
    res_queued = results[-1]
    if (
        res_turn["turn_id"] != workload.turn_id
        or (res_turn["answer_text"] or "").strip() != workload.turn_plan.answer
    ):
        raise Row6Error(f"{lbl}:resumed_result_mismatch:{dict(res_turn)}")
    if (
        res_queued["turn_id"] != queued_turn["id"]
        or (res_queued["answer_text"] or "").strip() != workload.queued_plan.answer
    ):
        raise Row6Error(f"{lbl}:queued_result_mismatch:{dict(res_queued)}")
    if workload.turn_plan.hits != 2:
        raise Row6Error(f"{lbl}:partner_turn_hits_not_two:{workload.turn_plan.hits}")
    if workload.queued_plan.hits != 1:
        raise Row6Error(f"{lbl}:waiting_msg_hits_not_one:{workload.queued_plan.hits}")

    # Verify held `--when later` inbox message survived and reads exactly once.
    with ro_sqlite(avibe_home) as conn:
        row = conn.execute(
            "SELECT held_state FROM agent_messages WHERE number = ? AND receiver_session_id = 'ses_main'",
            (workload.later_number,),
        ).fetchone()
    if row is None or row["held_state"] != "waiting":
        raise Row6Error(f"{lbl}:later_letter_lost:{workload.later_number}")

    cp_r1 = run_trampoline_vibe(["inbox", "read"], home=home, session_id="ses_main", timeout=30.0)
    if cp_r1.returncode != 0 or cp_r1.stdout.count(workload.later_token) != 1:
        raise Row6Error(f"{lbl}:later_letter_read1_mismatch rc={cp_r1.returncode}")
    cp_r2 = run_trampoline_vibe(["inbox", "read"], home=home, session_id="ses_main", timeout=30.0)
    if cp_r2.returncode != 0 or workload.later_token in cp_r2.stdout:
        raise Row6Error(f"{lbl}:later_letter_delivered_twice rc={cp_r2.returncode}")

    return {
        "partner_turn_completed_once": True,
        "partner_turn_id": workload.turn_id,
        "partner_turn_hits": workload.turn_plan.hits,
        "partner_turn_restart_streak": int(resumed_turn["streak"]),
        "waiting_message_completed_once": True,
        "waiting_message_hits": workload.queued_plan.hits,
        "later_inbox_read_once": True,
    }


def _pids_matching_substring(needle: str) -> list[int]:
    cp = subprocess.run(["/bin/ps", "-axo", "pid=,stat=,command="], capture_output=True, text=True, check=False)
    out: list[int] = []
    for line in cp.stdout.splitlines():
        parts = line.strip().split(None, 2)
        if len(parts) < 3:
            continue
        pid_s, stat_s, cmd = parts
        if stat_s.startswith("Z") or not pid_s.isdigit():
            continue
        pid = int(pid_s)
        if pid == os.getpid():
            continue
        if needle in cmd:
            out.append(pid)
    return sorted(out)


def _read_lines(path: Path) -> list[str]:
    if not path.is_file():
        return []
    return [ln.strip() for ln in path.read_text(encoding="utf-8", errors="replace").splitlines() if ln.strip()]


@dataclass
class WorkersWorkload:
    label: str
    watch_id: str
    watch_sid: str
    watch_plan: TokenPlan
    watch_script: Path
    watch_starts_log: Path
    watch_emitted_log: Path
    watch_release_flag: Path
    watch_pre_pids: list[int]
    task_id: str
    task_sid: str
    task_plan: TokenPlan
    task_script: Path
    task_starts_log: Path
    task_pre_pids: list[int]
    task_run_id: str


def stage_running_watch_and_command_task(
    *,
    label: str,
    case_root: Path,
    api: LoopbackApiClient,
    upstream: MultiTurnMockUpstream,
    avibe_home: Path,
    home: Path,
    project_id: str,
) -> WorkersWorkload:
    """Start 1 live Command Watch and 1 live Command Task (`#6855`) so BOTH are running at the transition."""
    wdir = case_root / "workers" / label
    wdir.mkdir(parents=True, exist_ok=True, mode=0o700)

    watch_sid = api.call(
        "POST",
        "/api/sessions",
        {
            "project_id": project_id,
            "agent_backend": "vibey",
            "agent_name": "vibey",
            "model": MID,
            "title": f"Row3 Watch {label}",
        },
    )["id"]
    task_sid = api.call(
        "POST",
        "/api/sessions",
        {
            "project_id": project_id,
            "agent_backend": "vibey",
            "agent_name": "vibey",
            "model": MID,
            "title": f"Row3 Task {label}",
        },
    )["id"]

    watch_starts_log = wdir / "watch_starts.log"
    watch_emitted_log = wdir / "watch_emitted.log"
    watch_alive_flag = wdir / "watch_alive.flag"
    watch_release_flag = wdir / "watch_release.flag"
    watch_script = wdir / f"watch_{label}.sh"
    watch_script.write_text(
        f"""#!/bin/sh
set -eu
printf 'STARTED pid=%s\\n' "$$" >> '{watch_starts_log}'
: > '{watch_alive_flag}'
while [ ! -f '{watch_release_flag}' ]; do
  sleep 0.15
done
printf 'EMITTED pid=%s\\n' "$$" >> '{watch_emitted_log}'
printf 'ROW3_WATCH_SIGNAL_{label}\\n'
exit 0
""",
        encoding="utf-8",
    )
    watch_script.chmod(0o755)

    task_starts_log = wdir / "task_starts.log"
    task_alive_flag = wdir / "task_alive.flag"
    task_script = wdir / f"task_{label}.sh"
    task_script.write_text(
        f"""#!/bin/sh
set -eu
printf 'STARTED pid=%s\\n' "$$" >> '{task_starts_log}'
: > '{task_alive_flag}'
i=0
while [ "$i" -lt 1200 ]; do
  sleep 0.15
  i=$((i + 1))
done
printf 'FINISHED_LATE pid=%s\\n' "$$" >> '{task_starts_log}'
exit 0
""",
        encoding="utf-8",
    )
    task_script.chmod(0o755)

    w_tok = f"{label}_watch_{uuid.uuid4().hex[:8]}"
    watch_plan = upstream.register(w_tok, hold_on_first_hit=False)
    cp_w = run_trampoline_vibe(
        [
            "watch", "add",
            "--name", f"row3-watch-{label}",
            "--session-id", watch_sid,
            "--timeout", "600",
            "--message", f"Watch report ROW3TOK_{w_tok}",
            "--",
            "/bin/sh", str(watch_script),
        ],
        home=home,
        session_id=watch_sid,
        timeout=30.0,
    )
    if cp_w.returncode != 0:
        raise Row6Error(f"{label}:watch_add_failed rc={cp_w.returncode} err={cp_w.stderr[-240:]}")
    w_doc = json.loads(cp_w.stdout)
    watch_id = str((w_doc.get("definition") or w_doc).get("id") or "")
    if not watch_id:
        raise Row6Error(f"{label}:watch_add_missing_id:{w_doc}")

    def _watch_running() -> list[int] | None:
        if not watch_alive_flag.is_file():
            return None
        cp_s = run_trampoline_vibe(["watch", "show", watch_id], home=home, timeout=20.0)
        if cp_s.returncode != 0:
            return None
        info = json.loads(cp_s.stdout)
        defn = info.get("definition") or info
        if defn.get("lifecycle_state") == "waiting" and defn.get("process_alive") is True:
            pids = _pids_matching_substring(str(watch_script))
            if pids:
                return pids
        return None

    watch_pre_pids = wait_until(_watch_running, timeout=45.0, interval=0.25, label=f"{label}:watch_running")

    t_tok = f"{label}_task_{uuid.uuid4().hex[:8]}"
    task_plan = upstream.register(t_tok, hold_on_first_hit=False)
    at_iso = (datetime.now(timezone.utc) + timedelta(seconds=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
    cp_t = run_trampoline_vibe(
        [
            "task", "add",
            "--name", f"row3-task-{label} ROW3TOK_{t_tok}",
            "--session-id", task_sid,
            "--at", at_iso,
            "--shell", f"/bin/sh '{task_script}'",
            "--on-failure", "agent",
            "--timeout", "600",
        ],
        home=home,
        session_id=task_sid,
        timeout=30.0,
    )
    if cp_t.returncode != 0:
        raise Row6Error(f"{label}:task_add_failed rc={cp_t.returncode} err={cp_t.stderr[-240:]}")
    t_doc = json.loads(cp_t.stdout)
    task_id = str((t_doc.get("definition") or t_doc.get("task") or t_doc).get("id") or "")
    if not task_id:
        raise Row6Error(f"{label}:task_add_missing_id:{t_doc}")

    def _task_running() -> tuple[str, list[int]] | None:
        if not task_alive_flag.is_file():
            return None
        with ro_sqlite(avibe_home) as conn:
            row = conn.execute(
                "SELECT id, status, json_extract(metadata_json, '$.command_worker') AS cw "
                "FROM agent_runs WHERE definition_id = ? AND status = 'running' "
                "ORDER BY created_at DESC LIMIT 1",
                (task_id,),
            ).fetchone()
        if row is not None and row["cw"]:
            pids = _pids_matching_substring(str(task_script))
            if pids:
                return str(row["id"]), pids
        return None

    task_run_id, task_pre_pids = wait_until(_task_running, timeout=45.0, interval=0.25, label=f"{label}:task_running")
    _log(
        f"[{label}] Staged live Watch id={watch_id} pids={watch_pre_pids} "
        f"and live Command Task id={task_id} run={task_run_id} pids={task_pre_pids}"
    )
    return WorkersWorkload(
        label=label,
        watch_id=watch_id,
        watch_sid=watch_sid,
        watch_plan=watch_plan,
        watch_script=watch_script,
        watch_starts_log=watch_starts_log,
        watch_emitted_log=watch_emitted_log,
        watch_release_flag=watch_release_flag,
        watch_pre_pids=watch_pre_pids,
        task_id=task_id,
        task_sid=task_sid,
        task_plan=task_plan,
        task_script=task_script,
        task_starts_log=task_starts_log,
        task_pre_pids=task_pre_pids,
        task_run_id=task_run_id,
    )


def verify_watch_and_command_task_after_transition(
    *,
    workers: WorkersWorkload,
    api: LoopbackApiClient,
    upstream: MultiTurnMockUpstream,
    avibe_home: Path,
    home: Path,
) -> dict[str, Any]:
    """Verify #6855 invariants after each update/way-back: none runs twice, none stays blocked, each reports once."""
    lbl = workers.label

    # 1. Watch: old pre-transition pid is dead, new version reconciles Watch cleanly (NOT blocked, exactly 1 worker).
    def _watch_reconciled() -> list[int] | None:
        cp_s = run_trampoline_vibe(["watch", "show", workers.watch_id], home=home, timeout=20.0)
        if cp_s.returncode != 0:
            return None
        info = json.loads(cp_s.stdout)
        defn = info.get("definition") or info
        state = str(defn.get("lifecycle_state") or "")
        if state == "blocked":
            raise Row6Error(f"{lbl}:watch_stuck_blocked:{defn}")
        if state == "waiting" and defn.get("process_alive") is True:
            live = _pids_matching_substring(str(workers.watch_script))
            if live and not any(p in live for p in workers.watch_pre_pids):
                return live
        return None

    watch_post_pids = wait_until(_watch_reconciled, timeout=60.0, interval=0.25, label=f"{lbl}:watch_reconciled")
    if len(watch_post_pids) != 1:
        raise Row6Error(f"{lbl}:watch_duplicate_workers_after_transition:{watch_post_pids}")

    # Release Watch -> must emit once, report once to watch_sid, and retire cleanly.
    workers.watch_release_flag.write_text("go\n", encoding="utf-8")
    if not workers.watch_plan.completed.wait(timeout=90.0):
        raise Row6Error(f"{lbl}:watch_report_never_completed")
    wait_until(
        lambda: api.call("GET", f"/api/sessions/{workers.watch_sid}/turn-state").get("foreground") == "idle",
        timeout=60.0,
        interval=0.25,
        label=f"{lbl}:watch_sid_idle",
    )
    if workers.watch_plan.hits != 1:
        raise Row6Error(f"{lbl}:watch_report_hits_not_one:{workers.watch_plan.hits}")
    emitted_lines = _read_lines(workers.watch_emitted_log)
    if len(emitted_lines) != 1:
        raise Row6Error(f"{lbl}:watch_emitted_not_once:{emitted_lines}")
    wait_until(
        lambda: len(_pids_matching_substring(str(workers.watch_script))) == 0,
        timeout=20.0,
        interval=0.2,
        label=f"{lbl}:watch_worker_exited",
    )
    cp_w_end = run_trampoline_vibe(["watch", "show", workers.watch_id], home=home, timeout=20.0)
    w_end_defn = (json.loads(cp_w_end.stdout).get("definition") or json.loads(cp_w_end.stdout)) if cp_w_end.returncode == 0 else {}
    if w_end_defn.get("enabled") is not False:
        raise Row6Error(f"{lbl}:watch_not_retired_after_event:{w_end_defn}")

    # 2. Command Task: old worker dead, 0 running processes, ran ONCE, NOT blocked (command_worker cleared), reported ONCE.
    wait_until(
        lambda: len(_pids_matching_substring(str(workers.task_script))) == 0,
        timeout=30.0,
        interval=0.2,
        label=f"{lbl}:task_worker_reaped",
    )

    def _task_settled() -> dict[str, Any] | None:
        with ro_sqlite(avibe_home) as conn:
            rows = conn.execute(
                "SELECT id, run_type, status, error, metadata_json FROM agent_runs "
                "WHERE definition_id = ? AND run_type IN ('scheduled', 'task_run') ORDER BY created_at, id",
                (workers.task_id,),
            ).fetchall()
            lingering_cw = int(
                conn.execute(
                    "SELECT count(*) FROM agent_runs WHERE status = 'running' "
                    "AND json_extract(metadata_json, '$.command_worker') IS NOT NULL"
                ).fetchone()[0]
            )
        if len(rows) != 1:
            if len(rows) > 1:
                raise Row6Error(f"{lbl}:command_task_ran_twice:runs={len(rows)}")
            return None
        r = rows[0]
        meta = json.loads(r["metadata_json"]) if r["metadata_json"] else {}
        if r["status"] in ("failed", "interrupted", "canceled") and meta.get("command_worker") is None and lingering_cw == 0:
            return {
                "run_id": r["id"],
                "status": r["status"],
                "interrupt_reason": meta.get("interrupt_reason"),
                "notice_state": (meta.get("owed_failure_notice") or {}).get("state") if isinstance(meta.get("owed_failure_notice"), dict) else None,
            }
        return None

    task_settled = wait_until(_task_settled, timeout=60.0, interval=0.25, label=f"{lbl}:task_settled")
    if not workers.task_plan.completed.wait(timeout=90.0):
        raise Row6Error(f"{lbl}:command_task_report_never_delivered:settled={task_settled}")
    wait_until(
        lambda: api.call("GET", f"/api/sessions/{workers.task_sid}/turn-state").get("foreground") == "idle",
        timeout=60.0,
        interval=0.25,
        label=f"{lbl}:task_sid_idle",
    )
    if workers.task_plan.hits != 1:
        raise Row6Error(f"{lbl}:command_task_report_hits_not_one:{workers.task_plan.hits}")
    task_starts = _read_lines(workers.task_starts_log)
    if len(task_starts) != 1:
        raise Row6Error(f"{lbl}:command_task_started_not_once:{task_starts}")
    if upstream.failed:
        raise Row6Error(f"{lbl}:upstream_failed_during_workers:{upstream.failure_reasons[:4]}")

    with ro_sqlite(avibe_home) as conn:
        w_answers = [
            (r["ans"] or "").strip()
            for r in conn.execute(
                "SELECT coalesce(nullif(trim(content_text), ''), trim(json_extract(content_json, '$.model.message.content[0].text'))) AS ans "
                "FROM messages WHERE session_id = ? AND context_seq IS NOT NULL AND author = 'agent' "
                "AND (coalesce(content_text, '') LIKE 'ROW6_ANSWER:%' "
                "OR coalesce(json_extract(content_json, '$.model.message.content[0].text'), '') LIKE 'ROW6_ANSWER:%')",
                (workers.watch_sid,),
            ).fetchall()
        ]
        t_answers = [
            (r["ans"] or "").strip()
            for r in conn.execute(
                "SELECT coalesce(nullif(trim(content_text), ''), trim(json_extract(content_json, '$.model.message.content[0].text'))) AS ans "
                "FROM messages WHERE session_id = ? AND context_seq IS NOT NULL AND author = 'agent' "
                "AND (coalesce(content_text, '') LIKE 'ROW6_ANSWER:%' "
                "OR coalesce(json_extract(content_json, '$.model.message.content[0].text'), '') LIKE 'ROW6_ANSWER:%')",
                (workers.task_sid,),
            ).fetchall()
        ]
    if w_answers != [workers.watch_plan.answer]:
        raise Row6Error(f"{lbl}:watch_sid_answers_mismatch got={w_answers} exp={[workers.watch_plan.answer]}")
    if t_answers != [workers.task_plan.answer]:
        raise Row6Error(f"{lbl}:task_sid_answers_mismatch got={t_answers} exp={[workers.task_plan.answer]}")

    _log(
        f"[{lbl}] Workers PASS: watch={workers.watch_id} (reconciled 1 worker, emitted=1, report_hits=1, retired), "
        f"task={workers.task_id} (starts=1, settled={task_settled['status']}/{task_settled['interrupt_reason']}, report_hits=1)"
    )
    return {
        "watch_id": workers.watch_id,
        "watch_reconciled_not_blocked": True,
        "watch_post_worker_count": len(watch_post_pids),
        "watch_emitted_count": len(emitted_lines),
        "watch_report_hits": workers.watch_plan.hits,
        "watch_retired": True,
        "task_id": workers.task_id,
        "task_run_id": workers.task_run_id,
        "task_starts_count": len(task_starts),
        "task_settled": task_settled,
        "task_report_hits": workers.task_plan.hits,
        "task_not_blocked": True,
    }


def _wait_terminal(log_file: Path, offset: int, expected_prefix: str, timeout_s: float = 210.0) -> dict[str, Any]:
    t0 = time.monotonic()
    while time.monotonic() - t0 < timeout_s:
        if log_file.is_file():
            raw = log_file.read_bytes()[offset:].decode("utf-8", errors="replace")
            lines = [ln for ln in raw.splitlines() if ln.strip()]
            for ln in reversed(lines):
                if ln.startswith(expected_prefix):
                    return {"ok": True, "secs": round(time.monotonic() - t0, 2), "last": ln, "lines": lines}
                if ln.startswith("FAILED "):
                    return {"ok": False, "secs": round(time.monotonic() - t0, 2), "last": ln, "lines": lines}
        time.sleep(0.5)
    raw = log_file.read_bytes()[offset:].decode("utf-8", errors="replace") if log_file.is_file() else ""
    return {"ok": False, "secs": round(time.monotonic() - t0, 2), "last": "TIMEOUT", "lines": raw.splitlines()}


def _invoke_back_from_agent_shell(
    script_path: Path, args: list[str], base_env: dict[str, str], old_runtime_id: str
) -> None:
    agent_env = {
        **base_env,
        "AVIBE_SESSION_ID": f"ses_agent_row6_{V2_LABEL}",
        "AVIBE_CALLER_SESSION_ID": f"ses_agent_row6_{V2_LABEL}",
        "AVIBE_CALLER_RUN_ID": f"run_agent_row6_{V2_LABEL}",
        "AVIBE_CALLER_SOURCE": "agent_run",
        "AVIBE_DESKTOP_RUNTIME_ID": old_runtime_id,
    }
    cp = subprocess.run(
        [str(script_path), *args],
        cwd="/",
        env=agent_env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    if cp.returncode != 0:
        raise Row6Error(f"back_invoke_failed({args}) rc={cp.returncode} err={cp.stderr[-300:]}")


def _seed_isolated_avault_machine_key(avibe_home: Path) -> Path:
    """Seed a 32-byte synthetic `machine.key` at `$HOME/.avibe/state/vault/machine.key`.

    On macOS, `avault`'s default `auto` store checks `default_master_key_path()`
    (`$HOME/.avibe/state/vault/machine.key` when `AVAULT_HOME` is unset) and cleanly
    falls back to that file key when macOS Keychain is unavailable in an isolated
    runner `$HOME`. Because `scripts/back.sh` runs with `env -i` preserving `HOME`
    (and stripping `AVAULT_STORE`/`AVAULT_HOME`), all 4 stations share this exact
    isolated custody file with zero host Keychain access.
    """
    vault_dir = avibe_home / "state" / "vault"
    avibe_home.mkdir(parents=True, exist_ok=True, mode=0o700)
    (avibe_home / "state").mkdir(parents=True, exist_ok=True, mode=0o700)
    vault_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(vault_dir, 0o700)
    key_path = vault_dir / "machine.key"
    fd = os.open(key_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, os.urandom(32))
    finally:
        os.close(fd)
    os.chmod(key_path, 0o600)
    _log(f"Seeded isolated synthetic avault machine.key ({key_path.stat().st_size}B, mode=0600)")
    return key_path


def main() -> int:
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    EVIDENCE_DIR.mkdir(parents=True, exist_ok=True)
    tmp = Path(os.environ.get("RUNNER_TEMP", "/tmp")) / f"row6-signed-{V1_LABEL}-{V2_LABEL}"
    shutil.rmtree(tmp, ignore_errors=True)
    case_root, dl_dir = tmp / "case", tmp / "dl"
    case_root.mkdir(parents=True, exist_ok=True)
    dl_dir.mkdir(parents=True, exist_ok=True)

    plan = gate.plan_self_update(V1_TAG, V2_TAG)
    v1_spec, v2_spec = plan["previous"], plan["target"]
    home, avibe_home, desktop_env = gate._prepare_env(case_root, seed_workbench=False)
    # Seed `$HOME/.avibe/state/vault/machine.key` so `avault`'s default `auto` store
    # works across all 4 stations even after `back.sh`'s `env -i` strips `AVAULT_*`.
    _seed_isolated_avault_machine_key(avibe_home)
    desktop_env["AVIBE_PORT"] = str(PORT)

    oc_wrapper: Path | None = None
    oc_version: str | None = None
    if WITH_OPENCODE:
        oc_wrapper, oc_version = oc_helper.seed_opencode_wrapper_and_permission(home)
        _log(f"Seeded OpenCode wrapper={oc_wrapper} version={oc_version}")

    trampoline_meta = _seed_taken_over_cli_state(home, avibe_home)
    _log(
        f"Seeded taken-over ~/.local/bin/vibe sha256={trampoline_meta['initial_sha256']} "
        f"bytes={trampoline_meta['initial_size']}"
    )

    from config.v2_config import V2Config
    from core.services.settings import default_config

    cfg_path = avibe_home / "config" / "config.json"
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    prev_avibe_home = os.environ.get("AVIBE_HOME")
    os.environ["AVIBE_HOME"] = str(avibe_home)
    try:
        cfg = default_config()
        cfg.setup_completed = True
        cfg.platforms.enabled = []
        cfg.platforms.primary = "avibe"
        cfg.ui.setup_host = "127.0.0.1"
        cfg.ui.setup_port = PORT
        cfg.save(cfg_path)
        stored = V2Config.load(cfg_path, recover=False)
        if not stored.model_hub.enabled:
            raise Row6Error("model_hub_not_enabled")
    finally:
        if prev_avibe_home is None:
            os.environ.pop("AVIBE_HOME", None)
        else:
            os.environ["AVIBE_HOME"] = prev_avibe_home

    intel_smoke.PORT = PORT
    rc8.PORT = PORT
    gate.PORT = PORT

    owned_pids: set[int] = set()
    tracker = CaseProcessTracker()
    v1_ref = gate._extract_signed_app(v1_spec, dl_dir, case_root / "Applications", token=token)
    v2_ref = gate._extract_signed_app(v2_spec, dl_dir, case_root / "ref-v2", token=token)
    app_dest = v1_ref["app"]
    status_path = home / gate.UPDATE_STATUS_REL
    channel_path = home / gate.UPDATE_CHANNEL_REL

    dummy_key = f"row6-dummy-{uuid.uuid4().hex}"
    upstream = MultiTurnMockUpstream(dummy_key=dummy_key)
    api = LoopbackApiClient(PORT)

    verdict: dict[str, Any] = {
        "schema_version": 1,
        "ok": False,
        "v1": {"label": V1_LABEL, "tag": V1_TAG, "pkg_ver": v1_spec.package_version},
        "v2": {"label": V2_LABEL, "tag": V2_TAG, "pkg_ver": v2_spec.package_version},
        "trampoline_initial_sha256": trampoline_meta["initial_sha256"],
        "back_sh_sha256": None,
        "stations": {},
        "transitions": {},
        "error": None,
    }

    try:
        upstream_port = upstream.start()

        # ---------------- STATION 1: Signed V1 (rc33) ----------------
        _log(f"Station 1: Launching signed {V1_TAG} ({v1_spec.package_version})...")
        proc = gate._launch_and_hydrate(v1_ref, desktop_env, case_root, owned_pids, "_row6_v1")
        driver_children: list[subprocess.Popen[Any]] = [proc]
        ps1 = gate.evaluate_single_runtime(gate._ps_case(case_root), v1_ref["slot_prefix"], proc.pid)
        owned_pids.update((ps1["app"], ps1["service"], ps1["ui"]))
        for p in (ps1["app"], ps1["service"], ps1["ui"]):
            tracker.observe(int(p))

        _log("Station 1: Waiting for avault + model-hub-engine...")
        gate._wait_ipc_dependencies(partial(gate._local_request, ipc_setup=True))

        s1_proc = verify_station_processes(
            stage="station1_v1",
            case_root=case_root,
            avibe_home=avibe_home,
            api=api,
            expected_pkg_ver=v1_spec.package_version,
            tracker=tracker,
            check_clean_env=False,
            driver_children=driver_children,
        )
        configure_loopback_route(api, upstream_port=upstream_port, dummy_key=dummy_key)

        oc_sid: str | None = None
        oc_work_dir = case_root / "oc_work"
        if WITH_OPENCODE and oc_wrapper is not None:
            src_id = (api.call("GET", "/api/models/sources").get("sources") or [])[0]["id"]
            oc_sid = oc_helper.configure_opencode_hub_session(
                api=api,
                opencode_wrapper=oc_wrapper,
                source_id=src_id,
                stored_model=MID,
                project_dir=oc_work_dir,
                agent_name="row3-opencode",
            )
            verdict["opencode_cli_version"] = oc_version
            verdict["opencode_session_id"] = oc_sid
            _log(f"Station 1: Configured OpenCode hub session {oc_sid} (version={oc_version}); warming up...")
            oc_warm_s = oc_helper.warmup_opencode_session(api=api, upstream=upstream, oc_sid=oc_sid)
            verdict["opencode_warmup_seconds"] = oc_warm_s
            _log(f"Station 1: OpenCode session {oc_sid} warmed up in {oc_warm_s}s")

        # Ensure main partner (`ses_main`), pin model, enable Topics if toggle still exists (rc34), create topic.
        main_resp = api.call("GET", "/api/sessions/main")
        main_sess = main_resp.get("session") if isinstance(main_resp.get("session"), dict) else main_resp
        if main_sess.get("id") != "ses_main":
            raise Row6Error(f"unexpected_main_session:{main_resp}")
        api.call("PATCH", "/api/sessions/ses_main", {"model": MID})

        try:
            api.call("PUT", "/api/settings/experimental/topic-list", {"enabled": True})
        except Row6Error as exc:
            if "_404:" not in str(exc) and "_405:" not in str(exc):
                raise

        topic_resp = api.call("POST", "/api/sessions", {"partner": "main"})
        topic_sess = topic_resp.get("session") if isinstance(topic_resp.get("session"), dict) else topic_resp
        topic_sid = str(topic_sess.get("id") or "")
        if not topic_sid:
            raise Row6Error(f"create_partner_topic_failed:{topic_resp}")

        topic_tok = f"row6_topic_seed_{uuid.uuid4().hex[:8]}"
        topic_plan = upstream.register(topic_tok, hold_on_first_hit=False)
        api.call("POST", f"/api/sessions/{topic_sid}/messages", {"text": f"Topic seed ROW6_TOKEN:{topic_tok}"})
        if not topic_plan.completed.wait(timeout=60.0):
            raise Row6Error("topic_seed_turn_timeout")
        wait_until(
            lambda: api.call("GET", f"/api/sessions/{topic_sid}/turn-state").get("foreground") == "idle",
            timeout=30.0,
            label="topic_seed_idle",
        )

        # Warm up ses_main with 1 quick message so partner history starts non-empty.
        warm_tok = f"row6_s1_warm_{uuid.uuid4().hex[:8]}"
        warm_plan = upstream.register(warm_tok, hold_on_first_hit=False)
        api.call("POST", "/api/sessions/ses_main/messages", {"text": f"Warmup ROW6_TOKEN:{warm_tok}"})
        if not warm_plan.completed.wait(timeout=60.0):
            raise Row6Error("main_warmup_timeout")
        wait_until(
            lambda: api.call("GET", "/api/sessions/ses_main/turn-state").get("foreground") == "idle",
            timeout=30.0,
            label="main_warmup_idle",
        )

        # Create helper sender session for `vibe send main --when next/later`.
        proj_dir = case_root / "project"
        proj_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        project_id = api.call(
            "POST",
            "/api/projects",
            {"folder_path": str(proj_dir), "display_name": "Row6 Sender"},
        )["id"]
        sender_sid = api.call(
            "POST",
            "/api/sessions",
            {
                "project_id": project_id,
                "agent_backend": "vibey",
                "agent_name": "vibey",
                "model": MID,
                "title": "Row6 Sender",
            },
        )["id"]

        s1_topics = verify_topics_readable(
            stage="station1_v1",
            api=api,
            topic_sid=topic_sid,
            topic_seed_marker=topic_tok,
            check_rc33_setting_endpoint=False,
        )
        s1_cli = verify_trampoline_and_cli(
            stage="station1_v1",
            home=home,
            trampoline_meta=trampoline_meta,
            expected_pkg_ver=v1_spec.package_version,
        )
        verdict["stations"]["station1_v1"] = {
            "processes": s1_proc,
            "topics": s1_topics,
            "cli": s1_cli,
            "topic_sid": topic_sid,
        }
        _log(
            f"Station 1 ({V1_LABEL}) PASS: db_rev={s1_proc['db_revision']} "
            f"trampoline_sha={s1_cli['trampoline_sha256'][:12]} "
            f"term_ver={s1_cli['terminal_version']!r}"
        )

        # ---------------- STAGE scripts/back.sh (510faf29) + --check ----------------
        cache_dir = home / "Library" / "Caches" / "avibe-row6-back"
        cache_dir.mkdir(parents=True, exist_ok=True)
        script_path = cache_dir / "back.sh"
        shutil.copy2(REPO_ROOT / "scripts" / "back.sh", script_path)
        script_path.chmod(0o755)
        back_sh_sha = gate.base.sha256_file(script_path)
        verdict["back_sh_sha256"] = back_sh_sha
        if EXPECTED_BACK_SH_SHA256 and back_sh_sha != EXPECTED_BACK_SH_SHA256:
            raise Row6Error(
                f"back_sh_sha256_mismatch got={back_sh_sha} exp={EXPECTED_BACK_SH_SHA256}"
            )
        (cache_dir / "back.env").write_text(
            f"TEAM_ID={TEAM_ID}\n"
            f"V1_LABEL={V1_LABEL}\nV1_TAG={V1_TAG}\nV1_DMG={V1_DMG}\nV1_SHA256={V1_SHA256}\n"
            f"V2_LABEL={V2_LABEL}\nV2_TAG={V2_TAG}\nV2_DMG={V2_DMG}\nV2_SHA256={V2_SHA256}\n",
            encoding="utf-8",
        )
        for dmg in dl_dir.rglob("*.dmg"):
            shutil.copy2(dmg, cache_dir / dmg.name)

        base_invoke_env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin:/usr/sbin:/sbin"),
            "HOME": str(home),
            "AVIBE_HOME": str(avibe_home),
            "AVIBE_APP_DEST": str(app_dest),
            "AVIBE_PORT": str(PORT),
            "AVIBE_CACHE_DIR": str(cache_dir),
        }
        chk_down = subprocess.run(
            [str(script_path), "--check", V2_LABEL, V1_LABEL],
            cwd="/",
            env=base_invoke_env,
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
        chk_up = subprocess.run(
            [str(script_path), "--check", V1_LABEL, V2_LABEL],
            cwd="/",
            env=base_invoke_env,
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
        verdict["back_check"] = {"down_rc": chk_down.returncode, "up_rc": chk_up.returncode}
        if chk_down.returncode != 0 or chk_up.returncode != 0:
            raise Row6Error(
                f"back_check_failed down={chk_down.returncode}:{chk_down.stderr[-200:]} "
                f"up={chk_up.returncode}:{chk_up.stderr[-200:]}"
            )
        log_file = cache_dir / "back.log"

        # ---------------- TRANSITION 1: Upgrade V1 -> V2 (button if mirror ready, else signed App in place) ----------------
        use_button = _mirror_has_desktop_update(V2_TAG, wait_s=60.0 if REQUIRE_BUTTON else 15.0)
        if REQUIRE_BUTTON and not use_button:
            raise Row6Error(f"mirror_missing_desktop_update_for_required_button:{V2_TAG}")
        wl1 = stage_partner_turn_and_waiting_message(
            label="t1_upgrade",
            api=api,
            upstream=upstream,
            avibe_home=avibe_home,
            home=home,
            sender_sid=sender_sid,
        )
        wk1 = stage_running_watch_and_command_task(
            label="t1_upgrade",
            case_root=case_root,
            api=api,
            upstream=upstream,
            avibe_home=avibe_home,
            home=home,
            project_id=project_id,
        )
        oc1 = (
            oc_helper.stage_opencode_mid_command(
                label="t1_upgrade",
                api=api,
                upstream=upstream,
                avibe_home=avibe_home,
                work_dir=oc_work_dir,
                oc_sid=oc_sid,
                expect_checkpoint=False,
                start_timeout=120.0,
            )
            if oc_sid
            else None
        )
        t_upd0 = time.monotonic()
        mon_upd = PageAwayMonitor(api, expected_pkg_ver=v2_spec.package_version).start()
        t1_extra: dict[str, Any] = {}
        if use_button:
            t1_mode = "self_update_button"
            _log(f"Transition 1 ({t1_mode}): Triggering Desktop self-update button {V1_TAG} -> {V2_TAG}...")
            gate._trigger_self_update_install(
                v1_spec, v2_spec, plan["check_action"], s1_proc["app_pid"], status_path, channel_path
            )
        else:
            t1_mode = "signed_app_in_place_back_sh"
            _log(f"Transition 1 ({t1_mode}): Running back.sh {V1_LABEL} {V2_LABEL} (signed App in place)...")
            old_rt_v1_init = _live_runtime_id(s1_proc["service_pid"])
            off0 = log_file.stat().st_size if log_file.is_file() else 0
            _invoke_back_from_agent_shell(script_path, [V1_LABEL, V2_LABEL], base_invoke_env, old_rt_v1_init)
            r0 = _wait_terminal(log_file, off0, f"BACK ON {V2_LABEL} ")
            stop0_0 = any("vibe stop ended with 0" in ln for ln in r0["lines"])
            force_kill_0 = any("Force-killing lingering runtime" in ln for ln in r0["lines"])
            if not r0["ok"] or not stop0_0 or force_kill_0:
                raise Row6Error(
                    f"t1_in_place_failed ok={r0['ok']} stop0={stop0_0} force_kill={force_kill_0} "
                    f"tail={r0['lines'][-8:]}"
                )
            t1_extra = {
                "secs": r0["secs"],
                "last": r0["last"],
                "vibe_stop_ended_0": stop0_0,
                "force_killing_line_present": force_kill_0,
            }
        s2_proc = verify_station_processes(
            stage="station2_v2_after_upgrade",
            case_root=case_root,
            avibe_home=avibe_home,
            api=api,
            expected_pkg_ver=v2_spec.package_version,
            tracker=tracker,
            check_clean_env=not use_button,
            driver_children=driver_children,
        )
        upd_away = mon_upd.finish()
        upd_wall = round(time.monotonic() - t_upd0, 2)
        if EXPECT_DB_SUBSTR and not (
            s2_proc["db_revision"] and EXPECT_DB_SUBSTR in s2_proc["db_revision"]
        ):
            raise Row6Error(
                f"expected_db_{EXPECT_DB_SUBSTR}_after_upgrade got={s2_proc['db_revision']!r}"
            )
        wl1_res = verify_partner_workload_completed_once(
            workload=wl1, api=api, upstream=upstream, avibe_home=avibe_home, home=home
        )
        wk1_res = verify_watch_and_command_task_after_transition(
            workers=wk1, api=api, upstream=upstream, avibe_home=avibe_home, home=home
        )
        oc1_res = (
            oc_helper.verify_opencode_after_cut(
                stage=oc1,
                api=api,
                upstream=upstream,
                avibe_home=avibe_home,
                expect_checkpoint_cleaned=True,
            )
            if oc1 is not None
            else None
        )
        s2_topics = verify_topics_readable(
            stage="station2_v2_after_upgrade",
            api=api,
            topic_sid=topic_sid,
            topic_seed_marker=topic_tok,
        )
        s2_cli = verify_trampoline_and_cli(
            stage="station2_v2_after_upgrade",
            home=home,
            trampoline_meta=trampoline_meta,
            expected_pkg_ver=v2_spec.package_version,
        )
        verdict["transitions"]["t1_upgrade_to_v2"] = {
            "mode": t1_mode,
            "wall_seconds": upd_wall,
            **t1_extra,
            **upd_away,
            "workload": wl1_res,
            "workers": wk1_res,
            **({"opencode": oc1_res} if oc1_res is not None else {}),
        }
        verdict["stations"]["station2_v2_after_upgrade"] = {
            "processes": s2_proc,
            "topics": s2_topics,
            "cli": s2_cli,
        }
        _log(
            f"Station 2 ({V2_LABEL} after {t1_mode}) PASS: wall={upd_wall}s "
            f"page_away={upd_away['page_away_seconds']}s db_rev={s2_proc['db_revision']} "
            f"trampoline_byte_equal={s2_cli['trampoline_byte_equal']}"
        )

        if T1_ONLY:
            s2_health = verify_health_and_ui_pid_under_load(
                stage="station2_v2_t1_only",
                case_root=case_root,
                avibe_home=avibe_home,
                expected_ui_pid=s2_proc["ui_pid"],
            )
            verdict["stations"]["station2_v2_after_upgrade"]["health_under_load"] = s2_health
            with ro_sqlite(avibe_home) as conn:
                all_res_t1 = [
                    (r["answer_text"] or "").strip()
                    for r in conn.execute(
                        "SELECT coalesce(nullif(trim(content_text), ''), trim(json_extract(content_json, '$.model.message.content[0].text'))) AS answer_text "
                        "FROM messages WHERE session_id = 'ses_main' "
                        "AND context_seq IS NOT NULL AND author = 'agent' "
                        "AND (coalesce(content_text, '') LIKE 'ROW6_ANSWER:%' "
                        "OR coalesce(json_extract(content_json, '$.model.message.content[0].text'), '') LIKE 'ROW6_ANSWER:%') "
                        "ORDER BY context_seq, id"
                    ).fetchall()
                ]
            expected_t1 = [warm_plan.answer, wl1.turn_plan.answer, wl1.queued_plan.answer]
            if all_res_t1[-len(expected_t1):] != expected_t1 or any(
                all_res_t1.count(ans) != 1 for ans in expected_t1
            ):
                raise Row6Error(f"t1_only_history_mismatch got={all_res_t1} exp_tail={expected_t1}")
            verdict["t1_only"] = True
            verdict["upstream_total_post_messages"] = upstream.total_post_messages
            verdict["ok"] = True
            _log(
                f"T1-ONLY ({t1_mode}) PASS: wall={upd_wall}s page_away={upd_away['page_away_seconds']}s "
                f"db_rev={s2_proc['db_revision']} trampoline_sha={trampoline_meta['initial_sha256']}"
            )
            return 0

        # ---------------- TRANSITION 2: back.sh V2 -> V1 (Agent-like shell) ----------------
        wl2 = stage_partner_turn_and_waiting_message(
            label="t2_back_to_v1",
            api=api,
            upstream=upstream,
            avibe_home=avibe_home,
            home=home,
            sender_sid=sender_sid,
        )
        wk2 = stage_running_watch_and_command_task(
            label="t2_back_to_v1",
            case_root=case_root,
            api=api,
            upstream=upstream,
            avibe_home=avibe_home,
            home=home,
            project_id=project_id,
        )
        oc2 = (
            oc_helper.stage_opencode_mid_command(
                label="t2_back_to_v1",
                api=api,
                upstream=upstream,
                avibe_home=avibe_home,
                work_dir=oc_work_dir,
                oc_sid=oc_sid,
                expect_checkpoint=True,
                start_timeout=90.0,
            )
            if oc_sid
            else None
        )
        s2_health = verify_health_and_ui_pid_under_load(
            stage="station2_v2_under_full_load",
            case_root=case_root,
            avibe_home=avibe_home,
            expected_ui_pid=s2_proc["ui_pid"],
        )
        verdict["stations"]["station2_v2_after_upgrade"]["health_under_load"] = s2_health
        old_rt_v2 = _live_runtime_id(s2_proc["service_pid"])
        off1 = log_file.stat().st_size if log_file.is_file() else 0
        _log(f"Transition 2: Running back.sh {V2_LABEL} {V1_LABEL} from Agent-like shell...")
        mon_back = PageAwayMonitor(api, expected_pkg_ver=v1_spec.package_version).start()
        _invoke_back_from_agent_shell(script_path, [V2_LABEL, V1_LABEL], base_invoke_env, old_rt_v2)
        r1 = _wait_terminal(log_file, off1, f"BACK ON {V1_LABEL} ")
        back_away = mon_back.finish()
        stop0_1 = any("vibe stop ended with 0" in ln for ln in r1["lines"])
        force_kill_1 = any("Force-killing lingering runtime" in ln for ln in r1["lines"])
        if not r1["ok"] or not stop0_1 or force_kill_1:
            raise Row6Error(
                f"t2_back_to_v1_failed ok={r1['ok']} stop0={stop0_1} force_kill={force_kill_1} "
                f"tail={r1['lines'][-8:]}"
            )

        s3_proc = verify_station_processes(
            stage="station3_v1_after_back",
            case_root=case_root,
            avibe_home=avibe_home,
            api=api,
            expected_pkg_ver=v1_spec.package_version,
            tracker=tracker,
            check_clean_env=True,
            driver_children=driver_children,
        )
        wl2_res = verify_partner_workload_completed_once(
            workload=wl2, api=api, upstream=upstream, avibe_home=avibe_home, home=home
        )
        wk2_res = verify_watch_and_command_task_after_transition(
            workers=wk2, api=api, upstream=upstream, avibe_home=avibe_home, home=home
        )
        oc2_res = (
            oc_helper.verify_opencode_after_cut(
                stage=oc2,
                api=api,
                upstream=upstream,
                avibe_home=avibe_home,
                expect_checkpoint_cleaned=False,
            )
            if oc2 is not None
            else None
        )
        s3_topics = verify_topics_readable(
            stage="station3_v1_after_back",
            api=api,
            topic_sid=topic_sid,
            topic_seed_marker=topic_tok,
            check_rc33_setting_endpoint=False,
        )
        s3_cli = verify_trampoline_and_cli(
            stage="station3_v1_after_back",
            home=home,
            trampoline_meta=trampoline_meta,
            expected_pkg_ver=v1_spec.package_version,
        )
        verdict["transitions"]["t2_back_sh_to_v1"] = {
            "secs": r1["secs"],
            "last": r1["last"],
            "vibe_stop_ended_0": stop0_1,
            "force_killing_line_present": force_kill_1,
            **back_away,
            "workload": wl2_res,
            "workers": wk2_res,
            **({"opencode": oc2_res} if oc2_res is not None else {}),
        }
        verdict["stations"]["station3_v1_after_back"] = {
            "processes": s3_proc,
            "topics": s3_topics,
            "cli": s3_cli,
        }
        _log(
            f"Station 3 ({V1_LABEL} after back.sh) PASS: secs={r1['secs']}s "
            f"page_away={back_away['page_away_seconds']}s stop0={stop0_1} "
            f"db_rev={s3_proc['db_revision']} trampoline_byte_equal={s3_cli['trampoline_byte_equal']}"
        )

        # ---------------- TRANSITION 3: back.sh V1 -> V2 (Agent-like shell) ----------------
        wl3 = stage_partner_turn_and_waiting_message(
            label="t3_back_to_v2",
            api=api,
            upstream=upstream,
            avibe_home=avibe_home,
            home=home,
            sender_sid=sender_sid,
        )
        wk3 = stage_running_watch_and_command_task(
            label="t3_back_to_v2",
            case_root=case_root,
            api=api,
            upstream=upstream,
            avibe_home=avibe_home,
            home=home,
            project_id=project_id,
        )
        oc3 = (
            oc_helper.stage_opencode_mid_command(
                label="t3_back_to_v2",
                api=api,
                upstream=upstream,
                avibe_home=avibe_home,
                work_dir=oc_work_dir,
                oc_sid=oc_sid,
                expect_checkpoint=False,
                start_timeout=90.0,
            )
            if oc_sid
            else None
        )
        old_rt_v1 = _live_runtime_id(s3_proc["service_pid"])
        off2 = log_file.stat().st_size
        _log(f"Transition 3: Running back.sh {V1_LABEL} {V2_LABEL} from Agent-like shell...")
        mon_up = PageAwayMonitor(api, expected_pkg_ver=v2_spec.package_version).start()
        _invoke_back_from_agent_shell(script_path, [V1_LABEL, V2_LABEL], base_invoke_env, old_rt_v1)
        r2 = _wait_terminal(log_file, off2, f"BACK ON {V2_LABEL} ")
        up_away = mon_up.finish()
        stop0_2 = any("vibe stop ended with 0" in ln for ln in r2["lines"])
        force_kill_2 = any("Force-killing lingering runtime" in ln for ln in r2["lines"])
        if not r2["ok"] or not stop0_2 or force_kill_2:
            raise Row6Error(
                f"t3_back_to_v2_failed ok={r2['ok']} stop0={stop0_2} force_kill={force_kill_2} "
                f"tail={r2['lines'][-8:]}"
            )

        s4_proc = verify_station_processes(
            stage="station4_v2_after_return",
            case_root=case_root,
            avibe_home=avibe_home,
            api=api,
            expected_pkg_ver=v2_spec.package_version,
            tracker=tracker,
            check_clean_env=True,
            driver_children=driver_children,
        )
        wl3_res = verify_partner_workload_completed_once(
            workload=wl3, api=api, upstream=upstream, avibe_home=avibe_home, home=home
        )
        wk3_res = verify_watch_and_command_task_after_transition(
            workers=wk3, api=api, upstream=upstream, avibe_home=avibe_home, home=home
        )
        oc3_res = (
            oc_helper.verify_opencode_after_cut(
                stage=oc3,
                api=api,
                upstream=upstream,
                avibe_home=avibe_home,
                expect_checkpoint_cleaned=True,
            )
            if oc3 is not None
            else None
        )
        s4_topics = verify_topics_readable(
            stage="station4_v2_after_return",
            api=api,
            topic_sid=topic_sid,
            topic_seed_marker=topic_tok,
        )
        s4_cli = verify_trampoline_and_cli(
            stage="station4_v2_after_return",
            home=home,
            trampoline_meta=trampoline_meta,
            expected_pkg_ver=v2_spec.package_version,
        )

        # Final end-to-end history check across all 4 stations on ses_main.
        with ro_sqlite(avibe_home) as conn:
            all_res = [
                (r["answer_text"] or "").strip()
                for r in conn.execute(
                    "SELECT coalesce(nullif(trim(content_text), ''), trim(json_extract(content_json, '$.model.message.content[0].text'))) AS answer_text "
                    "FROM messages WHERE session_id = 'ses_main' "
                    "AND context_seq IS NOT NULL AND author = 'agent' "
                    "AND (coalesce(content_text, '') LIKE 'ROW6_ANSWER:%' "
                    "OR coalesce(json_extract(content_json, '$.model.message.content[0].text'), '') LIKE 'ROW6_ANSWER:%') "
                    "ORDER BY context_seq, id"
                ).fetchall()
            ]
        expected_answers = [
            warm_plan.answer,
            wl1.turn_plan.answer,
            wl1.queued_plan.answer,
            wl2.turn_plan.answer,
            wl2.queued_plan.answer,
            wl3.turn_plan.answer,
            wl3.queued_plan.answer,
        ]
        if all_res[-len(expected_answers):] != expected_answers or any(
            all_res.count(ans) != 1 for ans in expected_answers
        ):
            raise Row6Error(f"final_history_mismatch got={all_res} exp_tail={expected_answers}")

        verdict["transitions"]["t3_back_sh_to_v2"] = {
            "secs": r2["secs"],
            "last": r2["last"],
            "vibe_stop_ended_0": stop0_2,
            "force_killing_line_present": force_kill_2,
            **up_away,
            "workload": wl3_res,
            "workers": wk3_res,
            **({"opencode": oc3_res} if oc3_res is not None else {}),
        }
        verdict["stations"]["station4_v2_after_return"] = {
            "processes": s4_proc,
            "topics": s4_topics,
            "cli": s4_cli,
            "ses_main_result_count": len(all_res),
            "all_station_answers_exact_once": True,
        }
        verdict["upstream_total_post_messages"] = upstream.total_post_messages
        verdict["ok"] = True
        _log(
            f"Station 4 ({V2_LABEL} after return) PASS: ALL 4 STATIONS & 3 TRANSITIONS GREEN! "
            f"page_away: btn={upd_away['page_away_seconds']}s "
            f"back={back_away['page_away_seconds']}s up={up_away['page_away_seconds']}s "
            f"trampoline_sha={trampoline_meta['initial_sha256']}"
        )
        return 0
    except Exception as exc:
        verdict["error"] = repr(exc)
        if hasattr(exc, "detail"):
            verdict["error_detail"] = getattr(exc, "detail")
        _log(f"FATAL: {exc!r} detail={getattr(exc, 'detail', None)!r}")
        # Dump tail of all runtime logs and live process census to evidence for fast diagnosis.
        try:
            log_pairs = [
                ("back.log", home / "Library" / "Caches" / "avibe-row6-back" / "back.log"),
                ("vibe_remote.log", avibe_home / "logs" / "vibe_remote.log"),
                ("vibe_ui.log", avibe_home / "logs" / "vibe_ui.log"),
                ("service_stderr.log", avibe_home / "logs" / "service_stderr.log"),
                ("bootstrap.log", home / "Library" / "Application Support" / "bot.avibe.desktop" / "bootstrap.log"),
            ]
            for sp in sorted((avibe_home / "logs").glob("shutdown-*.log"))[-3:]:
                log_pairs.append((sp.name, sp))
            for name, path in log_pairs:
                if path.is_file():
                    (EVIDENCE_DIR / f"tail-{name}").write_text(
                        "\n".join(path.read_text(encoding="utf-8", errors="replace").splitlines()[-200:]),
                        encoding="utf-8",
                    )
            ps_out = subprocess.run(
                ["/bin/ps", "-axo", "pid=,ppid=,stat=,command="],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            ).stdout
            case_lines = [ln for ln in ps_out.splitlines() if str(case_root) in ln or "Avibe" in ln or "opencode" in ln]
            (EVIDENCE_DIR / "ps-on-failure.txt").write_text("\n".join(case_lines) + "\n", encoding="utf-8")
        except Exception:
            pass
        return 1
    finally:
        upstream.close()
        try:
            gate._cleanup_rollback_row(
                f"row6_{V1_LABEL}_{V2_LABEL}",
                case_root,
                home,
                [v2_ref["manifest"], v1_ref["manifest"]],
                desktop_env,
                owned_pids,
            )
        except Exception as cleanup_exc:
            _log(f"Cleanup note: {cleanup_exc!r}")
        (EVIDENCE_DIR / "verdict.json").write_text(
            json.dumps(verdict, indent=2, sort_keys=True),
            encoding="utf-8",
        )
        print(json.dumps(verdict, indent=2, sort_keys=True), flush=True)


if __name__ == "__main__":
    raise SystemExit(main())
