"""Request-start cache observations; diagnostics never control C-9's clearing clock.

The durable fingerprint is a chain of hashes and C-9 token estimates, not another
copy of the prompt. A whole shared request uses its reported input count; partial
prefixes are estimates, explicitly distinguished from provider measurements.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from dataclasses import asdict
from itertools import chain
from typing import Any, Mapping, Sequence

from core.agent_core.ai._common import native_hosted_tools
from core.agent_core.ai.provider import ModelRequest
from core.agent_core.ai.wire_json import utf8
from core.agent_core.harness.cache_detail import MAX_TOOLS, ROUTE_DIMENSIONS, safe_tool_name
from core.agent_core.harness.context import cache_ttl_s, message_tokens, request_tokens
from core.agent_core.harness.store import ContextEntry
from core.agent_core.messages import AssistantMessage, message_to_dict


MAX_PREFIX_BOUNDARIES = 32


def _digest(value: Any) -> str:
    # 128-bit digests are sufficient for non-adversarial diagnostic comparisons.
    body = json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(utf8(body)).hexdigest()[:32]


def _prefix_and_tools(
    request: ModelRequest, *, defer_lists: bool,
) -> tuple[list[Sequence[Any]], list[list[str]] | None]:
    native = native_hosted_tools(request)
    definitions = [dict(native[tool.name].declaration or {}) if tool.name in native else asdict(tool) for tool in request.tools]
    static = ((definitions, request_tokens("", request.tools, (), native)),
              (request.system, request_tokens(request.system, (), ())))
    messages = ((message_to_dict(message), message_tokens(message)) for message in request.messages)
    prefix: list[Sequence[Any]] = []
    digest, tokens = "", 0
    for index, (part, size) in enumerate(chain(static, messages)):
        digest = _digest([digest, part])
        tokens += size
        # CPython can stop tracing tuples of scalars during a long stream. Keep every
        # boundary until we know which provider's previous request to compare against.
        prefix.append((digest, tokens, index) if defer_lists else [digest, tokens, index])
    names = [tool.name for tool in request.tools]
    tools = None
    if len(names) <= MAX_TOOLS and all(safe_tool_name(name) for name in names) and len(set(names)) == len(names):
        tools = [[name, _digest(decl)] for name, decl in zip(names, definitions)]
    return prefix, tools


def compact_prefix(prefix: list[Sequence[Any]]) -> list[list[Any]]:
    """Keep tools, system and the exact final boundary, plus bounded partial-prefix samples."""
    if len(prefix) > MAX_PREFIX_BOUNDARIES:
        stride = math.ceil((len(prefix) - 3) / (MAX_PREFIX_BOUNDARIES - 3))
        prefix = [*prefix[:2], *prefix[2:-1:stride], prefix[-1]]
    return [list(part) for part in prefix]


def _route(request: ModelRequest) -> list[Any]:
    # Read only the named v1 inputs, in their original order. The endpoint as a
    # whole is never serialized (it also owns non-diagnostic request material).
    values = [getattr(request if label == "reasoning_effort" else request.endpoint, label) for label in ROUTE_DIMENSIONS]
    if request.endpoint.via_hub:
        # Transport to our local gateway, not the upstream endpoint. Keep v1 slot order.
        values[ROUTE_DIMENSIONS.index("base_url")] = None
    return values


def _is_digest(value: Any) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[a-f0-9]{32}", value) is not None


def _route_detail(before: Any, after: list[str]) -> dict:
    if not isinstance(before, list) or len(before) != len(after) or not all(map(_is_digest, before)):
        return {}
    changed = [label for label, a, b in zip(ROUTE_DIMENSIONS, before, after, strict=True) if a != b]
    return {"dimensions": changed} if changed else {}


def _compare_routes(old: Mapping[str, Any], new: dict[str, Any]) -> tuple[bool | None, dict]:
    """Same route? A legacy aggregate alone can't distinguish a Hub restart from a change."""
    if old['route'] == new['route']:
        return True, {}
    detail = _route_detail(old.get('route_hashes'), new['route_hashes'])
    if new['via_hub'] and 'via_hub' not in old:
        if 'dimensions' not in detail:
            return None, {}
        changed = [dim for dim in detail['dimensions'] if dim != 'base_url']
        return not changed, {'dimensions': changed} if changed else {}
    return False, detail


def _tool_map(raw: Any) -> dict[str, str] | None:
    if not isinstance(raw, list) or len(raw) > MAX_TOOLS:
        return None
    tools = {}
    for item in raw:
        if (not isinstance(item, list) or len(item) != 2 or not safe_tool_name(item[0])
                or item[0] in tools or not _is_digest(item[1])):
            return None
        tools[item[0]] = item[1]
    return tools


def _tool_detail(before: Any, after: Any) -> dict:
    old, new = _tool_map(before), _tool_map(after)
    if old is None or new is None:
        return {}
    # Only inversions between surviving tools count; insertion/removal alone is not a reorder.
    common = [name for name in old if name in new]
    rank = {name: i for i, name in enumerate(new)}
    moved = {name for i, a in enumerate(common) for b in common[i + 1:] if rank[a] > rank[b] for name in (a, b)}
    changes = {"added": sorted(new.keys() - old), "removed": sorted(old.keys() - new),
               "declaration_changed": sorted(name for name in common if old[name] != new[name]), "reordered": sorted(moved)}
    return {"changes": {kind: names for kind, names in changes.items() if names}} if any(changes.values()) else {}


def valid_record(value: Any) -> bool:
    """Optional old/damaged metadata is absent, never a Turn failure.

    A missing prefix is a valid historical observation, not a reusable baseline.
    Keeping its clock prevents resurrection of an older inline prefix after a
    representation switch, a historical fork, or an older writer's intervening work.
    """
    try:
        return (
            isinstance(value, Mapping) and value.get("version") == 1
            and all(isinstance(value.get(key), str) for key in ("provider", "model", "route"))
            and type(value["started_at"]) in (float, int) and math.isfinite(value["started_at"])
            and value["started_at"] >= 0 and type(value["context_seq"]) is int and value["context_seq"] >= 0
            and (
                "prefix" not in value
                or (
                    isinstance(value["prefix"], list) and bool(value["prefix"])
                    and all(isinstance(part, list) and len(part) == 3 and isinstance(part[0], str)
                            and type(part[1]) is int and part[1] >= 0
                            and type(part[2]) is int and part[2] >= 0 for part in value["prefix"])
                    and all(a[1] <= b[1] and a[2] < b[2] for a, b in zip(value["prefix"], value["prefix"][1:]))
                )
            )
            and (value.get("input_tokens") is None or (type(value["input_tokens"]) is int and value["input_tokens"] >= 0))
        )
    except (KeyError, TypeError, ValueError, OverflowError):
        return False


def write_breakdown(message: AssistantMessage | None) -> dict[str, int]:
    usage = message.usage if message is not None else None
    if usage is None:
        return {}
    known = dict(usage.cache_writes_by_ttl or {})
    unknown = max(0, usage.cache_write_tokens - sum(known.values()))
    if unknown:
        known["unknown"] = unknown
    return known


class CacheTracker:
    """One Session's most recent request per served provider/model, across restarts."""

    def __init__(self) -> None:
        self.latest: dict[tuple[str, str], Mapping[str, Any]] = {}
        # A runtime checkpoint may omit edits of discarded results. Their
        # diagnostic sequence still matters when returning to an older route.
        self.change_seqs: dict[str, int] = {}

    def restore(self, rows: Sequence[ContextEntry], attempts: Sequence[Mapping[str, Any]]) -> None:
        for raw in [*(row.payload.get("cache") for row in rows if row.kind == "response"), *attempts]:
            if not valid_record(raw) or raw.get("input_tokens") is None:
                continue
            key = (raw["provider"], raw["model"])
            old = self.latest.get(key)
            if (old is None or raw["started_at"] > old["started_at"]
                    or (raw["started_at"] == old["started_at"] and ("prefix" in raw or "prefix" not in old))):
                self.latest[key] = raw

    def begin(
        self, request: ModelRequest, rows: Sequence[ContextEntry], *, now: float,
        causes: Sequence[Mapping[str, Any]] = (), fork: bool = False, defer_prefix_lists: bool = False,
    ) -> dict[str, Any]:
        """Defer JSON lists only when the record cannot be published before finish."""
        endpoint = request.endpoint
        route = _route(request)
        prefix, tools = _prefix_and_tools(request, defer_lists=defer_prefix_lists)
        record = {
            "version": 1, "started_at": now, "provider": endpoint.provider,
            "protocol": endpoint.protocol, "model": endpoint.model_id, "source_id": endpoint.source_id,
            "via_hub": endpoint.via_hub, "route": _digest(route), "route_hashes": [_digest(value) for value in route], "prefix": prefix,
            **({"tool_hashes": tools} if tools is not None else {}),
            "context_seq": max((row.context_seq for row in rows), default=0),
            "lifetime_s": cache_ttl_s(endpoint, request=request), "input_tokens": None,
            "causes": [dict(cause) for cause in causes], "writes_by_ttl": {}, "cache_write_basis": "unknown",
        }
        self._changes(record, rows)
        if fork:
            record["causes"].append({"kind": "fork_start"})
        self._expectation(record)
        return record

    def _changes(self, record: dict[str, Any], rows: Sequence[ContextEntry]) -> None:
        # Recomputed after a gateway supplies the actual served provider/model.
        computed = {"route_changed", "tools_changed", "tool_results_cleared", "checkpoint"}
        record["causes"] = [cause for cause in record["causes"] if cause.get("kind") not in computed]
        previous = self.latest.get((record["provider"], record["model"]))
        if previous is not None:
            same, detail = _compare_routes(previous, record)
            if same is False:
                record["causes"].append({"kind": "route_changed", **detail})
            if previous.get("prefix") and record["prefix"][0][0] != previous["prefix"][0][0]:
                detail = _tool_detail(previous.get("tool_hashes"), record.get("tool_hashes"))
                record["causes"].append({"kind": "tools_changed", **detail})
            for kind, cause in (("context_edit", "tool_results_cleared"), ("compaction", "checkpoint")):
                if self.change_seqs.get(kind, 0) > previous["context_seq"] or any(
                    row.kind == kind and row.context_seq > previous["context_seq"] for row in rows
                ):
                    record["causes"].append({"kind": cause})

    def _expectation(self, record: dict[str, Any]) -> None:
        old = self.latest.get((record["provider"], record["model"]))
        idle = max(0.0, record["started_at"] - old["started_at"]) if old is not None else None
        record.update(idle_s=idle, expected_read=0, expected_read_basis="no_previous_request", reusable_tokens=0,
                      reusable_static_tokens=0, previous_input_tokens=old.get("input_tokens") if old else None)
        if old is None:
            return
        if not old.get("prefix"):
            # A newer prefixless observation supersedes an older inline/state
            # prefix. Historical forks must not borrow the parent's future state.
            record["expected_read_basis"] = "missing_prefix"
            return
        shared = 0
        shared_static = 0
        complete = False
        same, _ = _compare_routes(old, record)
        if same is None:
            record["expected_read_basis"] = "unknown"
            return
        if same:
            current = {part[2]: part for part in record["prefix"]}
            for before in old["prefix"]:
                after = current.get(before[2])
                if after is None or before[0] != after[0]:
                    break
                shared = before[1]
                if before[2] <= 1:
                    shared_static = before[1]
            else:
                complete = True
        total = old["prefix"][-1][1]
        reported = old.get("input_tokens")
        expected = shared * reported // total if reported is not None and total else shared
        basis = "reported_input" if reported is not None and complete else "estimated_prefix"
        static = shared_static * reported // total if reported is not None and total else shared_static
        record.update(reusable_tokens=expected, reusable_static_tokens=static, expected_read_basis=basis)
        if idle <= record["lifetime_s"]:
            record["expected_read"] = expected
        else:
            record["expected_read_basis"] = "expired"

    def finish(
        self, record: dict[str, Any], message: AssistantMessage | None, *, rows: Sequence[ContextEntry] = (),
    ) -> None:
        if message is not None:
            # A gateway can serve a different provider/model from the requested alias.
            record.update(provider=message.origin.provider, model=message.origin.model)
            self._changes(record, rows)
            self._expectation(record)
            if message.usage is not None:
                usage = message.usage
                record["input_tokens"] = usage.input_tokens + usage.cache_read_tokens + usage.cache_write_tokens
                total = record["prefix"][-1][1]
                static = record["prefix"][min(1, len(record["prefix"]) - 1)][1]
                record["static_tokens"] = static * record["input_tokens"] // total if total else 0
        record["writes_by_ttl"] = write_breakdown(message)
        usage = message.usage if message is not None else None
        if usage is None:
            record["cache_write_basis"] = "unknown"
        elif not usage.cache_write_total_reported:
            record["cache_write_basis"] = "incomplete_total"
        elif usage.cache_write_tokens == 0:
            record["cache_write_basis"] = "none"
        elif usage.cache_writes_by_ttl is None:
            record["cache_write_basis"] = "unknown"
        else:
            record["cache_write_basis"] = "reported"
        record["prefix"] = compact_prefix(record["prefix"])
        # A refusal without usage is no evidence that the provider populated its cache.
        if usage is not None:
            self.latest[(record["provider"], record["model"])] = record
