"""Lossless disk-only storage for Sources this release cannot interpret."""
from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Literal


@dataclass(frozen=True)
class SetAsideSource:
    id: str | None
    display_name: str | None
    reason: Literal["set_aside"] = "set_aside"

    def to_payload(self) -> dict:
        return {"id": self.id, "display_name": self.display_name, "reason": self.reason}


def _source_spans(text: str) -> list[tuple[int, int]]:
    """Locate array elements in an already decoded document, not lookalike keys in strings.

    Match json.loads (including escaped and last-wins object keys). Only the
    exceptional downgrade path needs this second walk. Never re-encode a
    Source: even a numeric value might lose precision.
    """
    decode = json.JSONDecoder().raw_decode

    def skip(i: int) -> int:
        while text[i] in " \n\r\t":
            i += 1
        return i

    start = skip(0)
    for name in ("model_hub", "sources"):
        i = skip(start + 1)
        while text[i] != "}":
            key, i = decode(text, i)
            i = skip(skip(i) + 1)
            if key == name:
                start = i
            _, i = decode(text, i)
            i = skip(i)
            if text[i] == ",":
                i = skip(i + 1)
    spans = []
    i = skip(start + 1)
    while text[i] != "]":
        _, end = decode(text, i)
        spans.append((i, end))
        i = skip(end)
        if text[i] == ",":
            i = skip(i + 1)
    return spans


class SourceArchive:
    """Private to V2Config. Never part of a client payload or engine snapshot."""

    def __init__(self, text: str, document: dict, indices: tuple[int, ...], ids: set[str]):
        spans = _source_spans(text)
        self.entries = [(i, text[slice(*spans[i])]) for i in indices]
        self.ids = ids
        rows = [document["model_hub"]["sources"][i] for i in indices]
        self.nonces = {row["client_nonce"] for row in rows if isinstance(row, dict) and isinstance(row.get("client_nonce"), str)}
        self.native_vendors = {
            row["vendor"] for row in rows if isinstance(row, dict) and row.get("supply_channel") == "native_cli"
            and isinstance(row.get("vendor"), str)
        }
        self.indices = {}
        for key in ("model_hub_target_health", "model_hub_manual_test_proofs"):
            values = document.get(key)
            if isinstance(values, dict):
                self.indices[key] = {k: v for k, v in values.items() if k in ids}
        self.orders = {}
        self.routes = {}
        for backend, agent in (document["model_hub"].get("agents") or {}).items():
            order = (agent.get("sources") or {}).get("order", [])
            self.orders[backend] = [(i, sid) for i, sid in enumerate(order) if sid in ids]
            for model, route in agent["routes"].items():
                self.routes[backend, model] = [(i, hop) for i, hop in enumerate(route["hops"]) if hop["source_id"] in ids]
        self.tools = document["model_hub"].get("hosted_tools")

    def render(self, payload: dict) -> str:
        """Splice only into freshly generated source slots, never by text substitution."""
        for key, entries in self.indices.items():
            if entries:
                payload.setdefault(key, {}).update(entries)
        hub = payload["model_hub"]
        if any(
            row["id"] in self.ids or row.get("client_nonce") in self.nonces
            or (row["supply_channel"] == "native_cli" and row["vendor"] in self.native_vendors)
            for row in hub["sources"]
        ):
            raise ValueError("Model Hub Source identity already reserved")
        for backend, agent in hub["agents"].items():
            order = list(agent["sources"]["order"])
            for i, sid in self.orders.get(backend, ()):
                order.insert(i, sid)
            agent["sources"]["order"] = order
            # Iterate the edited routes, never the originals: a reset or model
            # removal must win, including a route with no visible hops.
            for model, route in agent["routes"].items():
                for i, hop in self.routes.get((backend, model), ()):
                    route["hops"].insert(i, hop)
        if isinstance(self.tools, dict):
            for name, saved in self.tools.items():
                if not isinstance(saved, dict):
                    continue
                tool = hub.get("hosted_tools", {}).get(name)
                if tool is None:
                    continue
                for key in ("executors", "services", "executor_order_kinds"):
                    if isinstance(saved.get(key), dict):
                        for sid in self.ids & saved[key].keys():
                            tool.setdefault(key, {})[sid] = saved[key][sid]
                for key in ("executor_order", "service_order"):
                    if isinstance(saved.get(key), list) and key in tool:
                        for i, sid in enumerate(saved[key]):
                            if isinstance(sid, str) and sid in self.ids and sid not in tool[key]:
                                tool[key].insert(i, sid)
        rows = hub["sources"]
        slots = []
        for index, raw in self.entries:
            slots.append((min(index, len(rows)), raw))
            rows.insert(index, None)
        text = json.dumps(payload, indent=2)
        spans = _source_spans(text)
        pieces = []
        last = 0
        for index, raw in slots:
            start, end = spans[index]
            pieces.extend((text[last:start], raw))
            last = end
        return "".join((*pieces, text[last:]))
