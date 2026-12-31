#!/usr/bin/env python3
"""Shared OpenCode mid-command cut & checkpoint verification helpers for signed-App rows.

Used by:
  - rc40 Row 3 (`_probe_rc37_row3_signed.py`): OpenCode Turn cut mid-command across
    all 3 transitions (T1 button rc39->rc40, T2 back.sh rc40->rc39, T3 back.sh rc39->rc40).
  - rc40 Row 8 (`_probe_signed_app_restart_row7.py`): OpenCode Turn active during
    busy `vibe restart` cycles (rc39 baseline vs rc40 candidate).
"""

from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import sqlite3
import subprocess
import threading
import time
from typing import Any
import uuid

import psutil

OC_TOKEN_RE = re.compile(r"OC_TOKEN:([A-Za-z0-9_-]+)")
OC_MENU_MODEL = "claude-opus-5"


@dataclass
class OpenCodePlan:
    token: str
    command: str | None
    answer: str
    tool_call_id: str = field(default_factory=lambda: f"toolu_oc_{uuid.uuid4().hex[:16]}")
    tool_call_hits: int = 0
    final_answer_hits: int = 0
    closing_nudge_hits: int = 0
    tool_call_sent: threading.Event = field(default_factory=threading.Event)
    completed: threading.Event = field(default_factory=threading.Event)


@dataclass
class OpenCodeCutStage:
    label: str
    oc_sid: str
    cut_plan: OpenCodePlan
    cut_turn_id: str
    cut_effect_file: Path
    cut_started_file: Path
    cut_release_file: Path
    queued_plan: OpenCodePlan
    queued_effect_file: Path
    pre_cut_server_pids: tuple[int, ...]
    checkpoint_seen_before_cut: bool
    checkpoint_observed_effects: int | None
    checkpoint_started_effects: int | None


class OpenCodeMockMixin:
    """Attach OpenCode tool_use/tool_result & auxiliary-prompt support to a mock upstream."""

    def init_opencode_plans(self) -> None:
        self.oc_plans: dict[str, OpenCodePlan] = {}
        self.oc_aux_requests: int = 0

    def register_opencode(self, token: str, *, command: str | None) -> OpenCodePlan:
        plan = OpenCodePlan(
            token=token,
            command=command,
            answer=f"OC_ANSWER:{token}",
        )
        with self.lock:
            self.oc_plans[token] = plan
        return plan

    def resolve_opencode_plan(self, messages: list[dict[str, Any]]) -> OpenCodePlan | None:
        for msg in reversed(messages):
            if not isinstance(msg, dict) or msg.get("role") != "user":
                continue
            raw = json.dumps(msg.get("content", ""), ensure_ascii=False)
            matches = OC_TOKEN_RE.findall(raw)
            if matches:
                tok = matches[-1]
                with self.lock:
                    return self.oc_plans.get(tok)
        return None


def messages_have_tool_result(messages: list[dict[str, Any]], tool_call_id: str) -> bool:
    for msg in messages:
        if not isinstance(msg, dict):
            continue
        content = msg.get("content")
        if not isinstance(content, list):
            continue
        for block in content:
            if (
                isinstance(block, dict)
                and block.get("type") == "tool_result"
                and block.get("tool_use_id") == tool_call_id
            ):
                return True
    return False


def is_opencode_auxiliary_request(body: dict[str, Any]) -> bool:
    sys_raw = json.dumps(body.get("system") or "", ensure_ascii=False).lower()
    if any(
        needle in sys_raw
        for needle in (
            "you are a title generator",
            "title generator",
            "generate a brief title",
        )
    ):
        return True
    # Also check non-tool single-turn summary/title prompts with no tools attached.
    if not body.get("tools"):
        if "generate a title" in sys_raw or "compaction" in sys_raw:
            return True
        msg_raw = json.dumps(body.get("messages") or [], ensure_ascii=False).lower()
        if "you are a title generator" in msg_raw or "generate a title" in msg_raw:
            return True
    return False


def pick_bash_tool_call(body: dict[str, Any], command: str) -> tuple[str, dict[str, Any]]:
    tools = body.get("tools") or []
    bash_name = "bash"
    bash_input: dict[str, Any] = {"command": command}
    found = False
    for tool in tools:
        if not isinstance(tool, dict):
            continue
        tname = str(tool.get("name") or "")
        if tname.lower() in {"bash", "shell"}:
            bash_name = tname
            found = True
            props = (tool.get("input_schema") or {}).get("properties") or {}
            if isinstance(props, dict) and "description" in props:
                bash_input["description"] = "Run deterministic row effect command"
            break
    if not found:
        # OpenCode's bash tool requires description; include it safely as default.
        bash_input["description"] = "Run deterministic row effect command"
    return bash_name, bash_input


def write_anthropic_reply(
    handler: Any,
    *,
    stream: bool,
    model_id: str,
    content_blocks: list[dict[str, Any]],
    stop_reason: str,
) -> None:
    msg_id = f"msg_{uuid.uuid4().hex}"
    if not stream:
        payload = {
            "id": msg_id,
            "type": "message",
            "role": "assistant",
            "model": model_id,
            "content": content_blocks,
            "stop_reason": stop_reason,
            "stop_sequence": None,
            "usage": {"input_tokens": 128, "output_tokens": 16},
        }
        handler._reply_json(payload, status=200)
        return

    handler.send_response(200)
    handler.send_header("Content-Type", "text/event-stream")
    handler.send_header("Cache-Control", "no-cache")
    handler.end_headers()

    def send_sse(ev: dict[str, Any]) -> None:
        frame = f"event: {ev['type']}\ndata: {json.dumps(ev)}\n\n".encode("utf-8")
        handler.wfile.write(frame)
        handler.wfile.flush()

    send_sse(
        {
            "type": "message_start",
            "message": {
                "type": "message",
                "role": "assistant",
                "id": msg_id,
                "model": model_id,
                "content": [],
                "usage": {"input_tokens": 128, "output_tokens": 1},
                "stop_reason": None,
                "stop_sequence": None,
            },
        }
    )
    for idx, block in enumerate(content_blocks):
        if block.get("type") == "tool_use":
            send_sse(
                {
                    "type": "content_block_start",
                    "index": idx,
                    "content_block": {
                        "type": "tool_use",
                        "id": block["id"],
                        "name": block["name"],
                        "input": {},
                    },
                }
            )
            send_sse(
                {
                    "type": "content_block_delta",
                    "index": idx,
                    "delta": {
                        "type": "input_json_delta",
                        "partial_json": json.dumps(block["input"]),
                    },
                }
            )
            send_sse({"type": "content_block_stop", "index": idx})
        else:
            send_sse(
                {
                    "type": "content_block_start",
                    "index": idx,
                    "content_block": {"type": "text", "text": ""},
                }
            )
            send_sse(
                {
                    "type": "content_block_delta",
                    "index": idx,
                    "delta": {"type": "text_delta", "text": str(block.get("text") or "")},
                }
            )
            send_sse({"type": "content_block_stop", "index": idx})

    send_sse(
        {
            "type": "message_delta",
            "delta": {"stop_reason": stop_reason, "stop_sequence": None},
            "usage": {"output_tokens": 16},
        }
    )
    send_sse({"type": "message_stop"})


def handle_opencode_post(
    handler: Any,
    upstream: Any,
    body: dict[str, Any],
    *,
    default_model: str,
) -> bool:
    """Handle OpenCode-targeted or OpenCode-auxiliary POST /v1/messages.

    Returns True if handled, False if caller should continue to Vibey token handling.
    """
    msgs = body.get("messages") or []
    stream = bool(body.get("stream"))
    model_id = str(body.get("model") or default_model)

    if not getattr(upstream, "oc_plans", None):
        return False

    # Check OpenCode auxiliary prompts (e.g. title generator) BEFORE token lookup:
    # OpenCode includes the user's message text (and thus OC_TOKEN) inside its
    # title-generator user message while putting "You are a title generator" in system.
    if is_opencode_auxiliary_request(body):
        with upstream.lock:
            upstream.oc_aux_requests += 1
        write_anthropic_reply(
            handler,
            stream=stream,
            model_id=model_id,
            content_blocks=[{"type": "text", "text": "OpenCode Check"}],
            stop_reason="end_turn",
        )
        return True

    oc_plan = upstream.resolve_opencode_plan(msgs)
    if oc_plan is None:
        return False

    # #7081: this stand-in only writes its answer, so Avibe asks the Session once more to say it. At most once per
    # question; it writes the same words again, and any other second request stays a duplicate.
    last_raw = json.dumps(msgs[-1], ensure_ascii=False) if msgs else ""
    if oc_plan.final_answer_hits == 1 and "told nothing since their last message" in last_raw:
        with upstream.lock:
            oc_plan.closing_nudge_hits += 1
            nudge_no = oc_plan.closing_nudge_hits
            if nudge_no > 1:
                upstream.failed = True
                upstream.failure_reasons.append(f"duplicate_opencode_nudge:{oc_plan.token}:hit={nudge_no}")
        if nudge_no > 1:
            handler._reply_json({"error": "duplicate_opencode_nudge"}, status=500)
            return True
        write_anthropic_reply(
            handler, stream=stream, model_id=model_id,
            content_blocks=[{"type": "text", "text": oc_plan.answer}], stop_reason="end_turn",
        )
        return True

    has_result = messages_have_tool_result(msgs, oc_plan.tool_call_id)
    if oc_plan.command is not None and not has_result:
        with upstream.lock:
            upstream.total_post_messages += 1
            oc_plan.tool_call_hits += 1
            hit_no = oc_plan.tool_call_hits
            if hit_no > 1:
                upstream.failed = True
                upstream.failure_reasons.append(
                    f"duplicate_opencode_prompt:{oc_plan.token}:hit={hit_no}"
                )
                handler._reply_json({"error": "duplicate_opencode_prompt"}, status=500)
                return True
        bash_name, bash_input = pick_bash_tool_call(body, oc_plan.command)
        write_anthropic_reply(
            handler,
            stream=stream,
            model_id=model_id,
            content_blocks=[
                {
                    "type": "tool_use",
                    "id": oc_plan.tool_call_id,
                    "name": bash_name,
                    "input": bash_input,
                }
            ],
            stop_reason="tool_use",
        )
        oc_plan.tool_call_sent.set()
        return True

    with upstream.lock:
        upstream.total_post_messages += 1
        oc_plan.final_answer_hits += 1
        hit_no = oc_plan.final_answer_hits
        if hit_no > 1:
            upstream.failed = True
            upstream.failure_reasons.append(
                f"duplicate_opencode_final:{oc_plan.token}:hit={hit_no}"
            )
            handler._reply_json({"error": "duplicate_opencode_final"}, status=500)
            return True

    write_anthropic_reply(
        handler,
        stream=stream,
        model_id=model_id,
        content_blocks=[{"type": "text", "text": oc_plan.answer}],
        stop_reason="end_turn",
    )
    oc_plan.completed.set()
    return True


def seed_opencode_wrapper_and_permission(home: Path) -> tuple[Path, str]:
    """Create a PATH-stable wrapper for `opencode` and allow tool execution in isolated HOME."""
    opencode_bin = shutil.which("opencode")
    if not opencode_bin:
        raise RuntimeError("opencode_binary_not_found_on_PATH")
    cp_ver = subprocess.run(
        [opencode_bin, "--version"],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    ver_str = (cp_ver.stdout or cp_ver.stderr or "").strip()
    if cp_ver.returncode != 0 or not ver_str:
        raise RuntimeError(f"opencode_version_failed:rc={cp_ver.returncode}:{ver_str[:120]}")

    bin_dir = str(Path(opencode_bin).resolve().parent)
    orig_dir = str(Path(opencode_bin).parent)
    local_bin = home / ".local" / "bin"
    local_bin.mkdir(parents=True, exist_ok=True)
    wrapper = local_bin / "opencode-pinned"
    wrapper.write_text(
        "#!/bin/sh\n"
        f"export PATH={shlex.quote(orig_dir)}:{shlex.quote(bin_dir)}:${{PATH:-/usr/bin:/bin:/usr/sbin:/sbin}}\n"
        f"exec {shlex.quote(opencode_bin)} \"$@\"\n",
        encoding="utf-8",
    )
    wrapper.chmod(0o755)

    oc_cfg_dir = home / ".config" / "opencode"
    oc_cfg_dir.mkdir(parents=True, exist_ok=True)
    major = ver_str.lstrip("v").split(".", 1)[0]
    cfg_obj: dict[str, Any] = {"permission": "allow"}
    if major == "2":
        cfg_obj["policies"] = [{"action": "tool.use", "resource": "*", "effect": "allow"}]
    (oc_cfg_dir / "opencode.json").write_text(
        json.dumps(cfg_obj, indent=2) + "\n",
        encoding="utf-8",
    )
    return wrapper, ver_str


def configure_opencode_hub_session(
    *,
    api: Any,
    opencode_wrapper: Path,
    source_id: str,
    stored_model: str,
    project_dir: Path,
    agent_name: str = "row-opencode",
) -> str:
    """Enable OpenCode, route it via Model Hub to our loopback source, and create a session."""
    api.call(
        "POST",
        "/api/config",
        {"agents": {"opencode": {"enabled": True, "cli_path": str(opencode_wrapper)}}},
    )
    api.call("PUT", "/api/models/agents/opencode/sources", {"order": [source_id]})
    cur_models = api.call("GET", "/api/models/agents/opencode/models")
    baseline = cur_models.get("agent", {}).get("catalog_models") or []
    rows = [
        {
            "id": OC_MENU_MODEL,
            "origin": "manual",
            "supports_tools": True,
            "supports_reasoning": False,
            "reasoning_efforts": [],
            "native_protocol": "anthropic",
        }
    ]
    api.call("PUT", "/api/models/agents/opencode/models", {"baseline": baseline, "models": rows})
    api.call("PATCH", "/api/models/agents/opencode/mode", {"mode": "hub"})
    api.call(
        "PUT",
        f"/api/models/agents/opencode/chain?model={OC_MENU_MODEL}",
        {"hops": [{"source_id": source_id, "model_id": stored_model}]},
    )

    api.call(
        "POST",
        "/api/agents",
        {
            "name": agent_name,
            "backend": "opencode",
            "model": OC_MENU_MODEL,
            "system_prompt": "Execute the requested bash command immediately and reply concisely.",
        },
    )
    project_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    proj = api.call(
        "POST",
        "/api/projects",
        {"folder_path": str(project_dir), "display_name": f"OpenCode {agent_name}"},
    )
    sess = api.call(
        "POST",
        "/api/sessions",
        {
            "project_id": proj["id"],
            "agent_name": agent_name,
            "model": OC_MENU_MODEL,
            "title": f"OpenCode {agent_name}",
        },
    )
    sess_obj = sess.get("session") if isinstance(sess.get("session"), dict) else sess
    sid = str(sess_obj.get("id") or "")
    if not sid.startswith("ses"):
        raise RuntimeError(f"opencode_session_create_failed:{sess}")
    return sid


def warmup_opencode_session(
    *,
    api: Any,
    upstream: Any,
    oc_sid: str,
    timeout: float = 240.0,
) -> float:
    """Run one tiny plain-text OpenCode Turn so cold 1.x directory/Bun bootstrap finishes before timed cuts."""
    t0 = time.monotonic()
    tok = f"oc_warm_{uuid.uuid4().hex[:8]}"
    plan = upstream.register_opencode(tok, command=None)
    resp = api.call(
        "POST",
        f"/api/sessions/{oc_sid}/messages",
        {"text": f"Warmup OC_TOKEN:{tok}"},
    )
    if resp.get("ok") is not True:
        raise RuntimeError(f"opencode_warmup_submit_failed:{resp}")
    if not plan.completed.wait(timeout=timeout):
        raise RuntimeError(
            f"opencode_warmup_timeout:{timeout}s:hits={plan.final_answer_hits}:"
            f"upstream_fail={upstream.failure_reasons[:4]}"
        )
    dl = time.monotonic() + 30.0
    while time.monotonic() < dl:
        st = api.call("GET", f"/api/sessions/{oc_sid}/turn-state")
        if st.get("foreground") == "idle" and st.get("in_flight") is False:
            return round(time.monotonic() - t0, 2)
        time.sleep(0.2)
    raise RuntimeError("opencode_warmup_never_idle")


def live_opencode_generation_pids(avibe_home: Path) -> tuple[int, ...]:
    gen_dir = avibe_home / "runtime" / "opencode" / "generations"
    if not gen_dir.is_dir():
        return ()
    pids: list[int] = []
    for path in sorted(gen_dir.glob("*.json")):
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        pid = doc.get("pid")
        if isinstance(pid, int) and pid > 0 and psutil.pid_exists(pid):
            try:
                if psutil.Process(pid).status() != psutil.STATUS_ZOMBIE:
                    pids.append(pid)
            except psutil.NoSuchProcess:
                pass
    return tuple(sorted(set(pids)))


def _read_checkpoint(avibe_home: Path, turn_id: str) -> dict[str, Any] | None:
    db_path = avibe_home / "state" / "vibe.sqlite"
    with closing(sqlite3.connect(f"{db_path.as_uri()}?mode=ro", uri=True, timeout=5.0)) as conn:
        row = conn.execute(
            "SELECT payload_json FROM runtime_records "
            "WHERE record_type = 'turn_resume_checkpoint' AND record_key = ?",
            (turn_id,),
        ).fetchone()
    if not row or not row[0]:
        return None
    try:
        return json.loads(str(row[0]))
    except ValueError:
        return None


def stage_opencode_mid_command(
    *,
    label: str,
    api: Any,
    upstream: Any,
    avibe_home: Path,
    work_dir: Path,
    oc_sid: str,
    expect_checkpoint: bool,
    start_timeout: float = 120.0,
) -> OpenCodeCutStage:
    """Start an OpenCode Turn mid-bash-command and queue one follow-up Turn behind it."""
    work_dir.mkdir(parents=True, exist_ok=True)
    cut_tok = f"{label}_oc_cut_{uuid.uuid4().hex[:8]}"
    cut_effect = work_dir / f"{cut_tok}.effect"
    cut_started = work_dir / f"{cut_tok}.started"
    cut_release = work_dir / f"{cut_tok}.release"
    cut_cmd = (
        f"printf 'EFFECT:{cut_tok}:%s\\n' \"$$\" >> {shlex.quote(str(cut_effect))} && "
        f"printf 'STARTED:{cut_tok}:%s\\n' \"$$\" > {shlex.quote(str(cut_started))} && "
        f"i=0; while [ ! -f {shlex.quote(str(cut_release))} ] && [ \"$i\" -lt 900 ]; do "
        f"sleep 0.2; i=$((i+1)); done; "
        f"printf 'OC_CMD_DONE:{cut_tok}\\n'"
    )
    cut_plan = upstream.register_opencode(cut_tok, command=cut_cmd)

    resp = api.call(
        "POST",
        f"/api/sessions/{oc_sid}/messages",
        {"text": f"Run bash command OC_TOKEN:{cut_tok}"},
    )
    if resp.get("ok") is not True:
        raise RuntimeError(f"{label}:opencode_submit_failed:{resp}")

    deadline = time.monotonic() + start_timeout
    while not cut_started.is_file():
        if upstream.failed:
            raise RuntimeError(f"{label}:upstream_failed_waiting_oc_start:{upstream.failure_reasons[:4]}")
        if time.monotonic() >= deadline:
            raise RuntimeError(
                f"{label}:opencode_command_never_started:tool_call_sent={cut_plan.tool_call_sent.is_set()} "
                f"hits={cut_plan.tool_call_hits}"
            )
        time.sleep(0.15)

    eff_lines = [ln for ln in cut_effect.read_text(encoding="utf-8").splitlines() if ln.strip()]
    if len(eff_lines) != 1:
        raise RuntimeError(f"{label}:opencode_pre_cut_effect_count_mismatch:{eff_lines}")

    db_path = avibe_home / "state" / "vibe.sqlite"
    with closing(sqlite3.connect(f"{db_path.as_uri()}?mode=ro", uri=True, timeout=5.0)) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT id, state FROM session_turns WHERE session_id = ? AND state = 'active' "
            "ORDER BY created_at DESC, id DESC LIMIT 1",
            (oc_sid,),
        ).fetchone()
    if row is None:
        raise RuntimeError(f"{label}:opencode_active_turn_missing:{oc_sid}")
    cut_turn_id = str(row["id"])

    ckpt: dict[str, Any] | None = None
    if expect_checkpoint:
        ckpt_dl = time.monotonic() + 20.0
        while time.monotonic() < ckpt_dl:
            ckpt = _read_checkpoint(avibe_home, cut_turn_id)
            if ckpt and int(ckpt.get("observed_effect_count") or 0) >= 1:
                break
            time.sleep(0.25)
        if not ckpt or int(ckpt.get("observed_effect_count") or 0) < 1:
            raise RuntimeError(
                f"{label}:expected_turn_resume_checkpoint_missing:turn={cut_turn_id} ckpt={ckpt}"
            )

    pre_pids = live_opencode_generation_pids(avibe_home)
    if not pre_pids:
        raise RuntimeError(f"{label}:opencode_generation_pid_missing_while_running")

    # Queue one follow-up OpenCode message behind the running Turn (with its own 1-shot bash effect).
    q_tok = f"{label}_oc_next_{uuid.uuid4().hex[:8]}"
    q_effect = work_dir / f"{q_tok}.effect"
    q_cmd = f"printf 'EFFECT:{q_tok}:%s\\n' \"$$\" >> {shlex.quote(str(q_effect))} && printf 'OC_NEXT_DONE:{q_tok}\\n'"
    q_plan = upstream.register_opencode(q_tok, command=q_cmd)
    q_resp = api.call(
        "POST",
        f"/api/sessions/{oc_sid}/messages",
        {"text": f"Queued follow-up command OC_TOKEN:{q_tok}"},
    )
    if q_resp.get("ok") is not True:
        raise RuntimeError(f"{label}:opencode_queued_submit_failed:{q_resp}")

    return OpenCodeCutStage(
        label=label,
        oc_sid=oc_sid,
        cut_plan=cut_plan,
        cut_turn_id=cut_turn_id,
        cut_effect_file=cut_effect,
        cut_started_file=cut_started,
        cut_release_file=cut_release,
        queued_plan=q_plan,
        queued_effect_file=q_effect,
        pre_cut_server_pids=pre_pids,
        checkpoint_seen_before_cut=ckpt is not None,
        checkpoint_observed_effects=int(ckpt.get("observed_effect_count")) if ckpt and ckpt.get("observed_effect_count") is not None else None,
        checkpoint_started_effects=int(ckpt.get("observed_started_effect_count")) if ckpt and ckpt.get("observed_started_effect_count") is not None else None,
    )


def verify_opencode_after_cut(
    *,
    stage: OpenCodeCutStage,
    api: Any,
    upstream: Any,
    avibe_home: Path,
    expect_checkpoint_cleaned: bool,
    timeout: float = 120.0,
) -> dict[str, Any]:
    """Verify cut OpenCode Turn ran effect once, settled cleanly, and queued follow-up completed once."""
    # Release marker just in case a surviving server is still running; normal stop already killed it.
    stage.cut_release_file.write_text("released\n", encoding="utf-8")

    # Wait for the queued follow-up OpenCode Turn to complete and the session to return idle.
    if not stage.queued_plan.completed.wait(timeout=timeout):
        st_dbg = api.call("GET", f"/api/sessions/{stage.oc_sid}/turn-state")
        raise RuntimeError(
            f"{stage.label}:opencode_queued_followup_timeout:state={st_dbg} "
            f"cut_hits={stage.cut_plan.tool_call_hits}/{stage.cut_plan.final_answer_hits} "
            f"q_hits={stage.queued_plan.tool_call_hits}/{stage.queued_plan.final_answer_hits} "
            f"upstream_fail={upstream.failure_reasons[:4]}"
        )

    idle_dl = time.monotonic() + 60.0
    while True:
        st = api.call("GET", f"/api/sessions/{stage.oc_sid}/turn-state")
        if (
            st.get("foreground") == "idle"
            and st.get("in_flight") is False
            and st.get("pending_input_count") == 0
        ):
            break
        if time.monotonic() >= idle_dl:
            raise RuntimeError(f"{stage.label}:opencode_session_not_idle:{st}")
        time.sleep(0.25)

    if upstream.failed:
        raise RuntimeError(f"{stage.label}:upstream_failed:{upstream.failure_reasons[:4]}")

    # 1. Pre-cut OpenCode server process must be gone (stopped cleanly by vibe stop).
    surviving_old = [
        pid for pid in stage.pre_cut_server_pids
        if psutil.pid_exists(pid) and psutil.Process(pid).status() != psutil.STATUS_ZOMBIE
    ]
    if surviving_old:
        raise RuntimeError(f"{stage.label}:old_opencode_server_survived:{surviving_old}")

    # 2. Cut Turn: effect executed ONCE, prompt NEVER re-submitted.
    cut_effects = [
        ln for ln in stage.cut_effect_file.read_text(encoding="utf-8").splitlines() if ln.strip()
    ]
    if len(cut_effects) != 1:
        raise RuntimeError(f"{stage.label}:cut_effect_count_not_one:{cut_effects}")
    if stage.cut_plan.tool_call_hits != 1:
        raise RuntimeError(f"{stage.label}:cut_prompt_hits_not_one:{stage.cut_plan.tool_call_hits}")
    if stage.cut_plan.final_answer_hits > 1:
        raise RuntimeError(f"{stage.label}:cut_final_hits_gt_one:{stage.cut_plan.final_answer_hits}")

    # 3. Queued follow-up Turn: effect ONCE, answer ONCE.
    q_effects = [
        ln for ln in stage.queued_effect_file.read_text(encoding="utf-8").splitlines() if ln.strip()
    ]
    if len(q_effects) != 1:
        raise RuntimeError(f"{stage.label}:queued_effect_count_not_one:{q_effects}")
    if stage.queued_plan.tool_call_hits != 1 or stage.queued_plan.final_answer_hits != 1:
        raise RuntimeError(
            f"{stage.label}:queued_hits_mismatch:{stage.queued_plan.tool_call_hits}/{stage.queued_plan.final_answer_hits}"
        )

    # 4. SQLite checks: cut Turn terminal, active_polls empty, checkpoint cleaned on rc40, follow-up result once.
    db_path = avibe_home / "state" / "vibe.sqlite"
    # The reminder is a Turn of its own: between the two the Session may look idle for a moment.
    seen_dl = time.monotonic() + 30.0
    while time.monotonic() < seen_dl:
        with closing(sqlite3.connect(f"{db_path.as_uri()}?mode=ro", uri=True, timeout=5.0)) as conn:
            if conn.execute(
                "SELECT count(*) FROM messages WHERE session_id = ? AND type = 'result' AND content_text LIKE ?",
                (stage.oc_sid, f"%{stage.queued_plan.answer}%"),
            ).fetchone()[0]:
                break
        time.sleep(0.25)
    time.sleep(2.0)
    if upstream.failed:
        raise RuntimeError(f"{stage.label}:upstream_failed_after_reminder:{upstream.failure_reasons[:4]}")
    with closing(sqlite3.connect(f"{db_path.as_uri()}?mode=ro", uri=True, timeout=5.0)) as conn:
        conn.row_factory = sqlite3.Row
        cut_row = conn.execute(
            "SELECT state, terminal_outcome FROM session_turns WHERE id = ?",
            (stage.cut_turn_id,),
        ).fetchone()
        active_polls = conn.execute(
            "SELECT count(*) FROM runtime_records WHERE record_type = 'active_poll'"
        ).fetchone()[0]
        remaining_ckpt = conn.execute(
            "SELECT count(*) FROM runtime_records "
            "WHERE record_type = 'turn_resume_checkpoint' AND record_key = ?",
            (stage.cut_turn_id,),
        ).fetchone()[0]
        q_results = conn.execute(
            "SELECT content_text FROM messages "
            "WHERE session_id = ? AND type = 'result' AND content_text LIKE ?",
            (stage.oc_sid, f"%{stage.queued_plan.answer}%"),
        ).fetchall()
        cut_results = conn.execute(
            "SELECT id, type, content_text FROM messages "
            "WHERE session_id = ? AND json_extract(metadata_json, '$.turn_id') = ? "
            "AND type IN ('result', 'error')",
            (stage.oc_sid, stage.cut_turn_id),
        ).fetchall()

    if cut_row is None or cut_row["state"] != "terminal":
        raise RuntimeError(f"{stage.label}:cut_turn_not_terminal:{dict(cut_row) if cut_row else None}")
    if int(active_polls) != 0:
        raise RuntimeError(f"{stage.label}:active_polls_not_empty:{active_polls}")
    if expect_checkpoint_cleaned and int(remaining_ckpt) != 0:
        raise RuntimeError(f"{stage.label}:checkpoint_not_deleted_on_rc40:{remaining_ckpt}")
    if len(q_results) != 1:
        raise RuntimeError(f"{stage.label}:queued_answer_count_not_one:{len(q_results)}")
    if len(cut_results) > 1:
        raise RuntimeError(f"{stage.label}:cut_turn_emitted_multiple_terminals:{len(cut_results)}")

    return {
        "oc_sid": stage.oc_sid,
        "cut_turn_id": stage.cut_turn_id,
        "cut_terminal_outcome": str(cut_row["terminal_outcome"]),
        "cut_effect_count": len(cut_effects),
        "cut_prompt_hits": stage.cut_plan.tool_call_hits,
        "cut_final_hits": stage.cut_plan.final_answer_hits,
        "cut_terminal_messages": len(cut_results),
        "old_opencode_pids_stopped": list(stage.pre_cut_server_pids),
        "checkpoint_seen_before_cut": stage.checkpoint_seen_before_cut,
        "checkpoint_observed_effects": stage.checkpoint_observed_effects,
        "checkpoint_started_effects": stage.checkpoint_started_effects,
        "checkpoint_remaining_after_cut": int(remaining_ckpt),
        "queued_effect_count": len(q_effects),
        "queued_answer_count": len(q_results),
        "active_polls_after_cut": int(active_polls),
    }
