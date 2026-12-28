"""Ephemeral single-use Anthropic parents. All comparisons use the rendered wire history, not a transcript cursor."""

from __future__ import annotations

import asyncio
import hashlib
import time
from collections import OrderedDict
from dataclasses import dataclass, replace
from typing import Any

from config.paths import get_state_dir
from core.anthropic_thread_errors import thread_error_fields
from core.agent_core.ai._common import PIN_MODEL_HEADER, PIN_SOURCE_HEADER, WireRequest, _header_value
from core.agent_core.ai.provider import CheckpointThread, ModelEndpoint
from core.agent_core.ai.wire_json import encoded

BETA = "message-threads-2026-08-12"
MIN_PARENT_TOKENS = 20_000
MIN_PARENT_TO_STATIC_RATIO = 3
MAX_RESTORABLE_PERCENT = 75
MIN_USAGE_PERCENT = 90
PARENT_SECONDS = 300
MAX_ENTRIES = 4096
# Process-local route memory after a provider thread refusal: use full requests until restart,
# so an engine without the newer thread rule cannot repeat the same refusal every turn.
REFUSED_CONFIGS: set[tuple[bytes, bytes]] = set()
MAX_REFUSED_CONFIGS = 256


def digest(obj: Any) -> bytes:
    return hashlib.sha256(encoded(obj)).digest()


def message_digest(messages) -> bytes:
    h = hashlib.sha256()
    for msg in messages:
        content = msg["content"]
        if isinstance(content, list):
            # Strip only planner-owned block markers. Nested tool input named cache_control is user data.
            content = [{k: v for k, v in b.items() if k != "cache_control"} for b in content]
            if (
                msg["role"] == "user"
                and len(content) == 1
                and content[0].keys() == {"type", "text"}
                and content[0]["type"] == "text"
            ):
                content = content[0]["text"]
        h.update(digest([msg["role"], content]))
    return h.digest()


@dataclass(frozen=True)
class Parent:
    route: bytes
    fixed: bytes
    count: int
    history: bytes
    assistant: bytes
    message_id: str | None  # None: ordinary full witness, never a server parent.
    tokens: int | None  # Only a server parent needs a size for delta admission.
    expires: float
    terminal_mark: bool = False
    carry_projection: str = ""


# Only bounded hashes and opaque ids, never prompts or credentials. Missing/evicted entries cost one full upload.
parents: OrderedDict[str | CheckpointThread, Parent | str] = OrderedDict()
claims: OrderedDict[str | CheckpointThread, object] = OrderedDict()


def forget_checkpoint(key: CheckpointThread) -> None:
    parents.pop(key, None)
    claims.pop(key, None)


def parent_entry(session: str | CheckpointThread | None, *, claim: bool) -> tuple[Parent | None, str]:
    if not session:
        return None, "no_session"
    entry = parents.pop(session, None) if claim else parents.get(session)
    if isinstance(entry, Parent):
        return entry, "bound" if entry.message_id else "full_witness"
    return None, entry or "no_local_entry"


def remember(table, key, value):
    table[key] = value
    table.move_to_end(key)
    if len(table) > MAX_ENTRIES:
        table.popitem(last=False)


def route_key(ep: ModelEndpoint, gateway: bool) -> bytes:
    return digest(
        [
            # A gateway launch and its read-only preview have different transport URLs, not different Sources.
            None if gateway else ep.base_url,
            ep.source_id,
            ep.source_identity,
            ep.provider,
            ep.model_id,
            None
            if gateway
            else [
                ep.token,
                sorted((k.lower(), v) for k, v in ep.request_headers.items() if k.lower() != "anthropic-beta"),
            ],
        ]
    )


@dataclass
class ReplayShape:
    """Only bind a response whose block stream the ordinary renderer consumed in order."""

    started: bool = False
    index: int = -1
    block: str | None = None
    has_delta: bool = False
    veto: str = "stream_lifecycle"
    veto_detail: str | None = None

    def reject(self, detail: str) -> bool:
        # Callers pass fixed labels, never response data. Preserve the first failing guard.
        if self.veto_detail is None:
            self.veto_detail = detail
        return False

    def accepts(self, kind, chunk):
        if kind == "ping":
            return True
        if kind == "message_start":
            repeated = self.started
            self.started = True
            if repeated:
                return self.reject("duplicate_message_start")
            if not isinstance(chunk.get("message"), dict):
                return self.reject("invalid_message_start")
            return not chunk["message"].get("content") or self.reject("nonempty_message_start")
        if not self.started:
            return self.reject("event_before_message_start")
        if kind == "content_block_start":
            block = chunk["content_block"]
            allowed = {
                "text": {"type", "text", "citations"},
                "thinking": {"type", "thinking", "signature"},
                "redacted_thinking": {"type", "data"},
                "tool_use": {"type", "name", "id", "input"},
            }
            tag = block["type"]
            if tag == "tool_use" and "caller" in block:
                # An explicit direct invocation is the ordinary client tool call; it has no server-side
                # execution context. Never erase an executor identity or an unknown caller extension.
                if block["caller"] != {"type": "direct"}:
                    self.veto = "unsupported_tool_caller"
                    return False
                allowed[tag].add("caller")
            if tag not in allowed or set(block) - allowed[tag]:
                self.veto = "unsupported_block_shape"
                return False
            if self.has_delta or self.block is not None or chunk["index"] != self.index + 1:
                return self.reject("block_start_out_of_order")
            self.index += 1
            self.block = tag
            return True
        if kind == "content_block_stop":
            if self.block is None or self.index != chunk["index"]:
                return self.reject("block_stop_out_of_order")
            self.block = None
            return True
        if kind == "content_block_delta":
            delta = chunk["delta"]
            expected = {
                "text_delta": ("text", "text"),
                "thinking_delta": ("thinking", "thinking"),
                "signature_delta": ("thinking", "signature"),
                "input_json_delta": ("tool_use", "partial_json"),
            }.get(delta.get("type"))
            if expected is None or set(delta) != {"type", expected[1]}:
                return self.reject("unsupported_delta_shape")
            return (self.index == chunk["index"] and self.block == expected[0]) or self.reject("block_delta_out_of_order")
        if kind == "message_delta":
            if self.has_delta:
                return self.reject("duplicate_message_delta")
            self.has_delta = True
            usage = chunk.get("usage") or {}
            iterations = usage.get("iterations") or []
            if isinstance(iterations, list) and any(
                isinstance(i, dict) and i.get("type") == "fallback_message" for i in iterations
            ):
                self.veto = "provider_fallback"
                return False
            if self.block is not None:
                return self.reject("message_delta_before_block_stop")
            return (isinstance(iterations, list) and all(isinstance(i, dict) for i in iterations)) or self.reject("invalid_usage_iterations")
        if kind != "message_stop":
            return self.reject("unexpected_event")
        return (self.has_delta and self.block is None) or self.reject("message_stop_out_of_order")


@dataclass
class Attempt:
    wire: WireRequest
    mode: str
    reason: str | None
    prior: Parent | None
    fixed: bytes
    history: bytes
    record: dict
    capture_witness: bool


def _cache_plan(full: dict) -> tuple[str | None, int | None]:
    """CPA keeps three explicit breakpoints for threads. Keep the ordinary path when dropping the older
    user breakpoint could put its warmed prefix beyond the cache's 20-block lookup window."""
    static = sum("cache_control" in b for b in full.get("tools", ()))
    system = full.get("system")
    if isinstance(system, list):
        static += sum("cache_control" in b for b in system)
    marks = []
    # A deferred search can finish in a later assistant message, after client tool results.
    pending: set[str] = set()
    offset = 0
    for i, msg in enumerate(full["messages"]):
        blocks = msg["content"]
        if isinstance(blocks, list):
            for block in blocks:
                kind = block.get("type")
                if kind == "server_tool_use":
                    key = block.get("id")
                    if (
                        block.get("name") != "web_search" or not isinstance(key, str) or not key
                        or key in pending or msg["role"] != "assistant"
                    ):
                        return "native_history", None
                    pending.add(key)
                elif kind == "web_search_tool_result":
                    key = block.get("tool_use_id")
                    if not isinstance(key, str) or key not in pending or msg["role"] != "assistant":
                        return "native_history", None
                    pending.remove(key)
                if "cache_control" in block:
                    marks.append((offset, i))
                offset += 1
        else:
            offset += 1
    if pending:
        return "native_history", None
    if static + len(marks) <= 3:
        return None, None
    if (len(marks) != 2 or static != 2 or marks[0][1] == marks[1][1]
            or any(full["messages"][index]["role"] != "user" for _, index in marks)):
        return "preserve_cache_breakpoints", None
    if offset > 20 or marks[-1][0] - marks[0][0] >= 20:
        return "preserve_cache_breakpoints", marks[0][1]
    return None, marks[0][1]


def _reaches_parent_mark(assistant: dict, suffix: list) -> bool:
    # Positions after the previous request's final block: a lookup covers itself and 19 predecessors.
    content = assistant["content"]
    distance = len(content) if isinstance(content, list) else 1
    for msg in suffix:
        blocks = msg["content"]
        for block in blocks if isinstance(blocks, list) else (blocks,):
            distance += 1
            if distance >= 20:
                return False
            if isinstance(block, dict) and "cache_control" in block:
                return True
    return False


def terminal_mark(body: dict) -> bool:
    messages = body["messages"]
    blocks = messages[-1]["content"] if messages else None
    return bool(isinstance(blocks, list) and blocks and "cache_control" in blocks[-1])


def record_http_error(record: dict, status: int, body: str, *, hub: bool = False) -> None:
    record.update(thread_error_fields(status, body, hub=hub))


def note_thread_refusal(route: bytes, fixed: bytes) -> bool:
    key = (route, fixed)
    if key in REFUSED_CONFIGS or len(REFUSED_CONFIGS) >= MAX_REFUSED_CONFIGS:
        return False
    REFUSED_CONFIGS.add(key)
    return True


def _continuation_budget(full: dict, suffix: list, parent_tokens: int) -> str | None:
    # Same four UTF-8 bytes/token estimate as the context planner, but over rendered JSON
    # so tool schemas, block framing and structured results are included. Not a tokenizer.
    suffix_bytes = len(encoded(suffix))
    static_bytes = len(encoded([full.get("tools"), full.get("system")]))
    restorable_bytes = static_bytes + 1 + suffix_bytes  # comma before the final array element
    estimated_tokens = (restorable_bytes + 3) // 4
    if parent_tokens < MIN_PARENT_TO_STATIC_RATIO * estimated_tokens:
        return "large_static_or_delta"
    # Bound the bare suffix independently. A relay can also restore the real system/tools
    # without restoring the conversation: budget all that text at one token per UTF-8 byte,
    # leaving headroom below the first-event floor. Neither estimate proves provenance.
    if parent_tokens < MIN_PARENT_TO_STATIC_RATIO * suffix_bytes:
        return "dense_delta_risk"
    if 100 * restorable_bytes > MAX_RESTORABLE_PERCENT * parent_tokens:
        return "restorable_text_risk"
    return None


def contains_search(messages: list) -> bool:
    return any(
        block.get("type") in ("server_tool_use", "web_search_tool_result")
        for msg in messages if isinstance(msg["content"], list) for block in msg["content"]
    )


def _contains_image(messages: list) -> bool:
    def has_image(content) -> bool:
        return isinstance(content, list) and any(
            block.get("type") == "image" or (block.get("type") == "tool_result" and has_image(block.get("content")))
            for block in content
        )

    return any(has_image(message["content"]) for message in messages)


async def plan_send(
    wire,
    ep,
    *,
    gateway: bool,
    session: str | CheckpointThread | None,
    parent: Parent | None,
    repair: bool = False,
    ordinary: str | None = None,
    create_only: bool = False,
    carry_projection: str = "",
) -> Attempt:
    route = route_key(ep, gateway)
    if not ordinary:
        if not session:
            ordinary = "side_or_pause"
        elif isinstance(session, CheckpointThread) and session.refused:
            ordinary = "thread_refused"
        elif gateway and (not ep.source_id or ep.portable):
            ordinary = "unbound_source"
        elif parent is not None and parent.carry_projection != carry_projection:
            ordinary = "carry_projection_changed"
        elif repair:
            ordinary = "history_repair"
    if isinstance(session, CheckpointThread) and session.first_parent_of:
        chat, session.first_parent_of = session.first_parent_of, None
        # Check the *actual* serialized prefix with the ordinary planner. An ineligible parent must neither
        # change the checkpoint's create/cache plan nor be consumed. A preview or a witness cannot claim it.
        candidate = parents.get(chat)
        if (not ordinary and not create_only and parent is None and isinstance(candidate, Parent)
                and candidate.message_id and candidate.route == route and candidate.carry_projection == carry_projection):
            delta = await asyncio.to_thread(prepare, wire, ep, gateway, candidate, route, None, checkpoint=True)
            # Planning yields. Claim only the exact object inspected, in one loop turn, before exposing the delta.
            if delta.mode == "continue" and parents.get(chat) is candidate and candidate.expires > time.monotonic():
                del parents[chat]
                return delta
    return await asyncio.to_thread(prepare, wire, ep, gateway, parent, route, ordinary,
                                   create_only=create_only, checkpoint=isinstance(session, CheckpointThread))


def prepare(
    wire: WireRequest,
    ep: ModelEndpoint,
    gateway: bool,
    parent: Parent | None,
    route: bytes,
    ordinary: str | None,
    *,
    create_only: bool = False,
    checkpoint: bool = False,
) -> Attempt:
    full = wire.body
    msgs = full["messages"]
    headers = dict(wire.headers)
    names = [k for k in headers if k.lower() == "anthropic-beta"]
    betas = [t.strip() for k in names for t in headers.pop(k).split(",") if t.strip() and t.strip() != BETA]
    fixed = digest(
        [
            {
                k: v
                for k, v in full.items()
                if k not in ("messages", "max_tokens", "metadata", "stop_sequences", "stream")
            },
            sorted(set(betas)),
        ]
    )
    body = full
    reason = ordinary
    cache_reason = None
    omitted_mark = None
    if not ordinary:
        cache_reason, omitted_mark = _cache_plan(full)
        if cache_reason == "native_history":
            ordinary = cache_reason
    matched_append = False
    capture_witness = False
    refused_route = (route, fixed) in REFUSED_CONFIGS
    mode = "full" if ordinary or refused_route or (get_state_dir() / "disable-message-threads").exists() else "create"
    if mode == "full":
        reason = ordinary or ("thread_refused" if refused_route else "disabled")
    elif parent is not None:
        n = parent.count
        if parent.expires <= time.monotonic():
            reason = "expired"
        elif route != parent.route:
            reason = "route_changed"
        elif fixed != parent.fixed:
            reason = "settings_changed"
        elif (
            len(msgs) <= n + 1
            or message_digest(msgs[:n]) != parent.history
            or message_digest([msgs[n]]) != parent.assistant
        ):
            reason = "history_changed"
        else:
            matched_append = True
            suffix = msgs[n + 1 :]
            # Paired searches are safe in the verified prefix, never in a delta.
            if contains_search(suffix):
                mode, reason = "full", "native_history"
            # Encoded bytes bound text, not the tokens billed for decoded pixels. Never rely on the
            # usage heuristic for a suffix containing images, including a tool's returned images.
            elif _contains_image(suffix):
                mode, reason = "full", "image_delta"
                capture_witness = omitted_mark is not None
            elif parent.message_id is None:
                pass  # A full-history create neither restores parent tokens nor needs a small suffix.
            elif parent.tokens is None or parent.tokens < MIN_PARENT_TOKENS:
                reason = "small_parent"
            elif budget_reason := _continuation_budget(full, suffix, parent.tokens):
                reason = budget_reason
            elif parent.terminal_mark and not _reaches_parent_mark(msgs[n], suffix):
                mode, reason = "full", "terminal_marker_out_of_reach"
                capture_witness = omitted_mark is not None
            elif not create_only:
                mode = "continue"
                body = {k: v for k, v in full.items() if k not in ("system", "tools")}
                body.update(messages=suffix, thread={"type": "continue", "previous_message_id": parent.message_id})
    # Only a create actually sends the marker-stripped full history. For a verified delta,
    # the unsent full body's lookup windows are irrelevant.
    delta_rejection = (
        reason if parent is not None and parent.message_id and mode != "continue" and not ordinary else None
    )
    # A checkpoint starts without a witness. Keep both user lookups: the single system block
    # immediately after the marked final tool already looks back to that tool's cache entry.
    share_static = (
        checkpoint and omitted_mark is not None and full.get("tools") and "cache_control" in full["tools"][-1]
        and isinstance(full.get("system"), list) and len(full["system"]) == 1
        and full["system"][0].get("cache_control") == full["tools"][-1]["cache_control"]
    )
    if mode == "create" and cache_reason and not share_static:
        reason = cache_reason
        if matched_append and omitted_mark is not None:
            reason = "full_history_create"
        else:
            mode = "full"
            capture_witness = omitted_mark is not None
    if mode == "create":
        body = {**full, "thread": {"type": "create"}}
        if share_static:
            last = {k: v for k, v in full["tools"][-1].items() if k != "cache_control"}
            body["tools"] = [*full["tools"][:-1], last]
        elif omitted_mark is not None:
            # Change only the copy used for create. The ordinary replay keeps every original byte.
            msg = msgs[omitted_mark]
            unmarked = [{k: v for k, v in b.items() if k != "cache_control"} for b in msg["content"]]
            body["messages"] = [*msgs[:omitted_mark], {**msg, "content": unmarked}, *msgs[omitted_mark + 1 :]]
    if mode != "full":
        betas.append(BETA)
        if gateway:
            headers[PIN_SOURCE_HEADER] = ep.source_id
            if _header_value(ep.model_id):
                headers.setdefault(PIN_MODEL_HEADER, ep.model_id)
            if mode == "continue":
                headers["x-avibe-thread-declarations"] = encoded(
                    [[tool["name"], tool["type"]] for tool in full.get("tools", ()) if tool.get("type")]
                ).decode("ascii")
    if betas:
        headers["anthropic-beta"] = ",".join(betas)
    # The transport records actual bytes only once a send is handed to HTTPX.
    # A plain send needs no extra serialization to measure the counterfactual.
    full_body = encoded(full) if mode != "full" else None
    record = {"mode": mode, "reason": reason, "full_bytes": len(full_body) if full_body else 0}
    if delta_rejection and delta_rejection != reason:
        record["delta_rejection"] = delta_rejection
    return Attempt(
        replace(wire, headers=headers, body=body),
        mode,
        reason,
        parent,
        fixed,
        message_digest(msgs) if mode != "full" or capture_witness else b"",
        record,
        capture_witness,
    )
