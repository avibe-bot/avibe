"""Detached context editor. The only public projection is the allowlist in Block.detail.

The edit plan addresses whole projection units and individual public text slots,
never provider block indices. Private messages are retained but not addressable.
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field, replace
import json

from core.agent_core.ai.provider import HostedToolRoute
from core.agent_core.harness.context import messages_tokens, request_tokens, text_tokens
from core.agent_core.harness.projection import ContextView
from core.agent_core.messages import (
    AssistantMessage, HostedToolBlock, ImageBlock, Message, TextBlock, ThinkingBlock, ToolCallBlock,
    ToolResultMessage, UserMessage, text,
)
from modules.agents.vibey.system_blocks import SystemBlock, SystemBlocks
from storage.context_versions import PointError
from storage.prompt_overrides import Override


@dataclass(frozen=True, repr=False)
class Block:
    id: str
    kind: str
    messages: tuple[Message, ...] = ()
    system: SystemBlock | None = None

    def _parts(self):
        # One mapping for public detail, search, and the inverse edit operation.
        # Neither private positions nor call IDs appear in the public namespace.
        for index, message in enumerate(self.messages):
            for slot, piece in enumerate(message.content):
                if isinstance(piece, TextBlock) and piece.text is not None:
                    editable = self.kind != "memo" or slot == 0
                    body = piece.text
                    if self.kind == "user":
                        # Vibey appends non-image attachment descriptors to the
                        # same text block. Conservatively keep even a lookalike
                        # suffix immutable. Never infer a file path to read.
                        marker = body.find("[User Attachments]\n- File: ")
                        if marker >= 0:
                            body = body[:marker].rstrip("\n")
                            editable = bool(body)
                    part = {"type": "text", "role": message.role, "text": piece.text, "editable": editable}
                    if editable and body != piece.text:
                        part["edit_text"] = body
                elif isinstance(piece, ImageBlock):
                    part = {"type": "image"}
                elif isinstance(piece, ToolCallBlock):
                    part = {"type": "call", "name": piece.name, "arguments": piece.arguments}
                elif isinstance(piece, HostedToolBlock):
                    part = {"type": "hosted", "name": piece.tool}
                else:
                    continue
                yield index, slot, part
            if index:
                yield index, None, {"type": "result_end", "name": message.tool_name}

    def detail(self) -> dict:
        if self.system:
            return {"text": self.system.text, "edit_text": self.system.edit_text}
        return {"parts": [part for _, _, part in self._parts()]}

    def describe(self, query: str) -> dict | None:
        source = self.system
        data = self.detail()
        if source:
            body = source.text
            editable = source.edit_text is not None
            names = [source.label, source.source_path or ""]
            extra = {"label": source.label, "hint": source.hint, "source_path": source.source_path,
                     "origin": source.origin}
        else:
            parts = data["parts"]
            if not parts:  # private-only assistant message
                return None
            names = [item["name"] for item in parts if "name" in item]
            body = "\n".join(item["text"] if "text" in item else json.dumps(item["arguments"], ensure_ascii=False)
                             for item in parts if "text" in item or "arguments" in item)
            editable = any(item.get("editable") for item in parts)
            extra = {"tools": [part["name"] for part in parts if part["type"] in ("call", "hosted")]}
        if query and not any(query in value.casefold() for value in (self.kind, *names, body)):
            return None
        return {"id": self.id, "kind": self.kind, "editable": editable, "locked": bool(source and not editable),
                "preview": body[:160], "chars": len(body), "estimated_tokens": self.tokens, **extra}

    @property
    def tokens(self) -> int:
        return self.system.estimated_tokens if self.system else messages_tokens(self.messages)

    @property
    def visible(self) -> bool:
        return self.system is not None or next(self._parts(), None) is not None

    def edited(self, changes: dict[int, str]) -> Block:
        messages = list(self.messages)
        touched = {}
        applied = 0
        for number, (index, slot, part) in enumerate(self._parts()):
            if number not in changes:
                continue
            _check(part.get("editable", False), "locked_block")
            original = part.get("edit_text", part["text"])
            replacement = changes[number]
            _check(replacement != original)
            if index not in touched:
                touched[index] = list(messages[index].content)
            touched[index][slot] = text(replacement + part["text"][len(original):])
            applied += 1
        _check(applied == len(changes))
        for index, content in touched.items():
            message = messages[index]
            if isinstance(message, AssistantMessage):
                content = [piece for piece in content if not isinstance(piece, ThinkingBlock)]
            elif isinstance(message, ToolResultMessage):
                # A hosted record is an alternative rendering of the OLD result.
                message = replace(message, hosted=None)
            messages[index] = replace(message, content=tuple(content))
        return replace(self, messages=tuple(messages))


def conversation(view: ContextView) -> list[Block]:
    result = []
    for unit in view.units:
        lead = unit.messages[0]
        # Provider transforms always discard failed attempts and all their
        # results, independently of the target protocol or source identity.
        if isinstance(lead, AssistantMessage) and lead.stop_reason in {"error", "aborted"}:
            continue
        kind = "tool" if len(unit.messages) > 1 or any(isinstance(p, HostedToolBlock) for p in lead.content) else lead.role
        result.append(Block(unit.lead.row_id, kind, unit.messages))
    if view.checkpoint:
        result.insert(view.pinned, Block(view.compaction.row_id, "memo", (view.checkpoint,)))
    return result


@dataclass(frozen=True)
class Insertion:
    role: str
    text: str = field(repr=False)


@dataclass(frozen=True, repr=False)
class Plan:
    conversation: list[Block | Insertion]
    overrides: tuple[Override, ...]
    warnings: list[dict]
    tokens: int
    total: int


def _check(condition: bool, code="invalid_change") -> None:
    if not condition:
        raise PointError(code)


def _body(change: dict) -> str:
    value = change.get("text")
    _check(isinstance(value, str) and bool(value.strip()) and "\x00" not in value)
    try:
        _check(len(value) <= 1_000_000 and len(value.encode()) <= 1_000_000, "limit")
    except UnicodeError:
        raise PointError("invalid_change") from None
    return value


def plan(system: SystemBlocks, history: list[Block], changes: list) -> Plan:
    _check(isinstance(changes, list) and bool(changes))
    _check(len(changes) <= 1024, "limit")
    _check(sum(len(c["text"].encode("utf-8", "surrogatepass")) for c in changes
               if isinstance(c, dict) and isinstance(c.get("text"), str)) <= 4_000_000, "limit")
    sources = {item.id: item for item in system.blocks}
    overrides = {item.block_id: item for item in system.overrides}
    addressable = {block.id for block in history if block.visible}
    deleted = set()
    replacements = defaultdict(dict)
    before = defaultdict(list)
    updates = set()
    for change in changes:
        _check(isinstance(change, dict))
        op = change.get("op")
        if op == "insert":
            _check(set(change) == {"op", "before", "role", "text"})
            anchor, role = change["before"], change["role"]
            _check(anchor is None or (isinstance(anchor, str) and anchor in addressable))
            _check(role in ("user", "assistant"))
            before[anchor].append(Insertion(role, _body(change)))
            continue
        key = change.get("id")
        _check(isinstance(key, str) and key not in deleted and key not in updates)
        if key in sources or key in overrides:
            _check(key not in sources or sources[key].edit_text is not None, "locked_block")
            updates.add(key)
            if op == "clear":
                _check(set(change) == {"op", "id"} and key in overrides)
                del overrides[key]
                continue
            _check(key in sources and op in ("replace", "delete"))
            _check(set(change) == ({"op", "id", "text"} if op == "replace" else {"op", "id"}))
            try:
                overrides[key] = Override(key, "replace" if op == "replace" else "remove",
                                          _body(change) if op == "replace" else None, "preview")
            except ValueError as error:
                raise PointError(str(error)) from None
        elif op == "delete":
            _check(set(change) == {"op", "id"} and key in addressable and key not in replacements)
            deleted.add(key)
        else:
            _check(key in addressable and op == "replace" and set(change) == {"op", "id", "part", "text"})
            part = change["part"]
            _check(type(part) is int and part >= 0 and part not in replacements[key])
            replacements[key][part] = _body(change)

    proposed = tuple(overrides.values())
    prefix = system.candidate(proposed) if updates else system.selected
    if updates:
        # Never silently omit an existing rendered replacement to fit a new one.
        # An inert edit can also mean the selected warm snapshot still
        # mentions a source that has since disappeared or become empty.
        for key in prefix.inert_ids:
            if key in updates or key not in system.inert_ids:
                omitted = any(c.id == key and c.path and c.content for c in prefix.components)
                raise PointError("limit" if omitted else "stale_head")
    native = {
        name: HostedToolRoute(mode="native", replay=False, declaration=raw["declaration"], include=tuple(raw["include"]))
        for name, raw in prefix.hosted.items() if raw["mode"] == "native"
    }
    total = request_tokens(prefix.system, prefix.tools, (), native)
    unchanged = 0 if updates else total
    changed = bool(updates)
    ordered = []
    warnings = []
    for block in history:
        if block.id in before:
            changed = True
            ordered.extend(before[block.id])
        if block.id in deleted:
            changed = True
            continue
        if block.id in replacements:
            changed = True
            edited = block.edited(replacements[block.id])
            if isinstance(block.messages[0], AssistantMessage) and edited.messages[0] is not block.messages[0]:
                warnings.append({"code": "assistant_reasoning_dropped", "id": block.id})
            block = edited
        if not changed:
            unchanged += block.tokens
        ordered.append(block)
    ordered.extend(before[None])
    previous = None
    position = 0
    for item in ordered:
        if isinstance(item, Insertion):
            role = item.role
            total += text_tokens(item.text)
        else:
            lead = item.messages[0]
            role = lead.role
            total += item.tokens
            if not position:
                _check(isinstance(lead, UserMessage) and any(isinstance(p, ImageBlock) or
                       (isinstance(p, TextBlock) and (p.ref or (p.text or "").strip())) for p in lead.content))
            if not item.visible:
                continue
        _check(position > 0 or role == "user")
        if role == previous:
            warnings.append({"code": "adjacent_role", "index": position, "role": role})
        previous = "tool_result" if isinstance(item, Block) and len(item.messages) > 1 else role
        position += 1
    # Before the first Turn or just after a reset, system-only edits need
    # no conversation. Never allow deleting the entire existing conversation.
    _check(position > 0 or not history)
    return Plan(ordered, proposed, warnings, total - unchanged, total)
