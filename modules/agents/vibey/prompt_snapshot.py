"""Vibey's durable cached prefix and Turn-start freshness policy.

This optional state is deliberately outside the transcript. All disk operations
are synchronous and called on the adapter's worker threads (or the fork service's
existing synchronous path). Corruption or write failure only loses the optimization.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import re
import shutil
import stat
import threading
import time
from collections.abc import Set as AbstractSet
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import Any, Mapping, Sequence

from config.atomic_io import write_atomic
from core.read_attribution import track_read_op
from core.agent_core.ai.provider import HostedToolRoute, ModelEndpoint
from core.agent_core.messages import TextBlock
from core.agent_core.tools.base import Tool, ToolContext, ToolResult, ToolSpec
from core.prompt_registry import RenderedPromptBlock, join_prompt_blocks, prompt_module
from modules.agents.vibey import instructions
from modules.agents.vibey.prompt import coding_prompt, preamble, split_avibe_blocks, system_prompt

logger = logging.getLogger(__name__)
DEADLINE_S = 30 * 60
VERSION = 1
DEFAULT_PROMPT_RETENTION_S = 14 * 24 * 3600
DEFAULT_KEEP_RECENT_SESSIONS = 200
DEFAULT_PROMPT_PRUNE_BATCH = 200
_PROMPT_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9_-]+$")
_PROMPT_EXPECTED_FILES = frozenset({"snapshot.json", "pending.json"})
_PROMPT_TEMP_FILE_RE = re.compile(r"^\.(?:snapshot|pending)\.json\..+\.tmp$")
_PROMPT_PRUNE_LOCK = threading.Lock()

# IDs are the extension point for future modules (including Bots). Unknown = 2.
# Presence changes of optional static modules describe configuration, not upgrades.
COMPONENT_TIERS = {
    "agent-identity": 1,
    "coding-rules": 1,
    "instruction-contract": 1,
    "prefix-contract": 1,
    "local-tools": 1,
    "tool-environment": 3,
    "base-capabilities-intro": 1,
    "agent-working-principles": 1,
    "gpt-reporting-prompt": 1,
    "base-capabilities-body": 1,
    "show-pages-prompt": 1,
    "quick-replies-prompt": 1,
    "vault-routing-prompt": 1,
    "harness-routing-prompt": 1,
    "project-context-prompt": 1,
    "skills-prompt": 1,
    "skills-manual-prompt": 1,
    "skills-catalog-heading": 1,
    "skills-pagination-prompt": 1,
    "mcp-capabilities-prompt": 1,
    "mcp-pagination-prompt": 1,
    "session-title-prompt": 1,
    "agent-instructions": 1,
    # A Bot's sections are who it is (docs/plans/bots.md "Prompt drafts"); the roster is someone else's change.
    "bot-identity-prompt": 1,
    "bot-memory-prompt": 1,
    "bot-main-prompt": 1,
    "bot-harness-prompt": 1,
    "harness-agents-prompt": 2,
    "projects-prompt": 2,
    "skills-catalog": 2,
    "skills-more-notice": 2,
    "mcp-catalog": 2,
    "mcp-more-notice": 2,
    "hosted-tools": 2,
}
OPTIONAL_MODULES = frozenset({
    "quick-replies-prompt", "session-title-prompt", "vault-routing-prompt",
    "skills-prompt", "skills-manual-prompt", "skills-catalog-heading", "skills-pagination-prompt",
    "mcp-capabilities-prompt", "mcp-pagination-prompt",
})
# The pending notice's names: every component it can list (tier 2 or 3, or an optional module coming or going) is a
# path or one of these, and the on-demand reload hint (``prompt.INSTRUCTIONS_RELOAD_HINT``) says how to read each one.
CATALOG_NAMES = {
    "harness-agents-prompt": "agents",
    "projects-prompt": "projects",
    "skills-catalog": "skills",
    "skills-more-notice": "skills",
    "skills-prompt": "skills",
    "skills-manual-prompt": "skills",
    "skills-catalog-heading": "skills",
    "skills-pagination-prompt": "skills",
    # Present only while the Vault Skill is offered.
    "vault-routing-prompt": "skills",
    "mcp-catalog": "mcp",
    "mcp-more-notice": "mcp",
    "mcp-capabilities-prompt": "mcp",
    "mcp-pagination-prompt": "mcp",
    "hosted-tools": "tools",
    "tool-environment": "tools",
    "quick-replies-prompt": "settings",
    "session-title-prompt": "settings",
}


def revision(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()


@dataclass(frozen=True)
class Component:
    id: str
    content: str
    # Instruction path identity stays separate from the human-readable notice name.
    path: str | None = None
    global_file: bool = False
    source_revision: str | None = None
    # The authored template, distinguished from its live catalog values.
    contract_revision: str | None = None

    @property
    def revision(self) -> str:
        return revision(self.content)

    @property
    def name(self) -> str:
        return self.path or CATALOG_NAMES.get(self.id, self.id)


@dataclass(frozen=True)
class Prefix:
    system: str
    components: tuple[Component, ...]
    tools: tuple[ToolSpec, ...]
    # Only rendered declaration facts, never auth, URLs, or credential-bearing headers.
    hosted: Mapping[str, Any] = field(default_factory=dict)
    # Observation of the catalog actually offered, not the deferred candidate.
    catalog: Mapping[str, Any] | None = None
    # Optional provenance and span of the rendered project context. Older
    # snapshots still load, but cannot vouch for a particular working folder.
    folder: dict | None = None

    @property
    def revision(self) -> str:
        return revision([self.system, [asdict(tool) for tool in self.tools], self.hosted])


@dataclass(frozen=True)
class Snapshot:
    prefix: Prefix
    applied_at: float
    route: tuple[str, ...]
    checkpoint_seq: int


@dataclass(frozen=True)
class Pending:
    component: str
    name: str
    revision: str
    tier: int
    pending_since: float
    own: bool = False


@dataclass(frozen=True)
class State:
    snapshot: Snapshot
    pending: tuple[Pending, ...] = ()
    written: Mapping[str, str] = field(default_factory=dict)
    # A checkpoint is a one-Turn opportunity, even when the prefix stayed identical.
    observed_checkpoint_seq: int = 0

    @property
    def notice(self) -> str:
        names: dict[str, list[str]] = {}
        for item in self.pending:
            if not item.own:
                names.setdefault(item.name, []).append(item.revision)
        if not names:
            return "current"
        return "pending " + "; ".join(
            f"{name}@{(revs[0] if len(revs) == 1 else revision(revs))[:6]}"
            for name, revs in sorted(names.items())
        )


@dataclass(frozen=True)
class Decision:
    state: State
    reason: str | None
    # Changes first observed or revised this Turn; future metrics consume these facts.
    detected: tuple[Pending, ...] = ()
    applied: tuple[Pending, ...] = ()


def _file_tier(path: str, *, global_file: bool) -> int:
    """The user's global file is 1; a Bot's own memory file, ``~/.avibe/bots/<handle>/AGENTS.md``, is the Bot's own
    writing, 3 (bots.md D11); every other file, the shared ``~/.avibe/bots/AGENTS.md`` included, is 2."""
    if global_file:
        return 1
    from config import paths

    return 3 if os.path.dirname(os.path.dirname(os.path.abspath(path))) == os.path.abspath(paths.get_bots_dir()) else 2


def component_tier(before: Component | None, after: Component | None) -> int:
    component = after or before
    if component.path:
        return COMPONENT_TIERS.get(component.id, _file_tier(component.path, global_file=component.global_file))
    if (before is not None and after is not None and component.id in COMPONENT_TIERS
            and before.contract_revision != after.contract_revision):
        return 1
    # A warm 3.2.13 prefix can still advertise the retired built-in after startup
    # replaced the live catalog. Refresh before the next request, not at the tier-2 deadline.
    if before is not None and before.id == "skills-catalog":
        for row in before.content.splitlines():
            if row.startswith("- use-source-filter-hooks: ") and (after is None or row not in after.content.splitlines()):
                return 1
    if component.id in OPTIONAL_MODULES and (before is None or after is None):
        return 2
    return COMPONENT_TIERS.get(component.id, 2)


def decide(
    previous: State | None, candidate: Prefix, *, now: float, route: tuple[str, ...],
    checkpoint_seq: int, cold: bool,
) -> Decision:
    """Replace the whole prefix, never individual components; continuous edits keep their deadline."""
    if previous is None:
        return Decision(State(Snapshot(candidate, now, route, checkpoint_seq), observed_checkpoint_seq=checkpoint_seq), "session_start")
    if previous.snapshot.route == route and previous.snapshot.prefix.revision == candidate.revision:
        snapshot = previous.snapshot
        if candidate.folder != snapshot.prefix.folder:
            snapshot = replace(snapshot, prefix=replace(snapshot.prefix, folder=candidate.folder))
        return Decision(replace(previous, snapshot=snapshot, pending=(), observed_checkpoint_seq=checkpoint_seq), None)
    old = {item.id: item for item in previous.snapshot.prefix.components}
    fresh = {item.id: item for item in candidate.components}
    prior = {item.component: item for item in previous.pending}
    pending = []
    for key in dict.fromkeys([*old, *fresh]):
        before, after = old.get(key), fresh.get(key)
        if before is not None and after is not None and before.content == after.content:
            continue
        component = after or before
        rev = after.revision if after is not None else revision(None)
        own = bool(after and after.path and after.source_revision
                   and previous.written.get(after.path) == after.source_revision)
        tier = component_tier(before, after)
        earlier = prior.get(key)
        # Authorship controls the notice only; it cannot restart a component's deadline.
        since = earlier.pending_since if earlier else now
        pending.append(Pending(key, component.name, rev, tier, since, own))
    shared = old.keys() & fresh.keys()
    if [key for key in old if key in shared] != [key for key in fresh if key in shared]:
        pending.append(Pending("prefix-order", "prompt-order", revision(list(fresh)), 1, now))
    pending = tuple(pending)
    detected = tuple(item for item in pending if prior.get(item.component) != item)
    reason = None
    if previous.snapshot.route != route or native_revoked(previous.snapshot.prefix.hosted, candidate.hosted):
        reason = "route_change"
    elif any(item.tier == 1 for item in pending):
        reason = "tier1"
    elif pending and cold:
        reason = "cold"
    elif pending and checkpoint_seq > previous.observed_checkpoint_seq:
        reason = "checkpoint"
    elif any(item.tier == 2 and now - item.pending_since >= DEADLINE_S for item in pending):
        reason = "deadline"
    if reason is not None:
        return Decision(State(Snapshot(candidate, now, route, checkpoint_seq), observed_checkpoint_seq=checkpoint_seq), reason, detected, pending)
    return Decision(replace(previous, pending=pending, observed_checkpoint_seq=checkpoint_seq), None, detected)


def route_identity(endpoint: ModelEndpoint, *, agent: str = "", model: str = "", effort: str = "") -> tuple[str, ...]:
    return (endpoint.provider, endpoint.protocol, endpoint.model_id, endpoint.source_id or "",
            endpoint.source_identity or "", agent, model, effort)


def _number(value: Any) -> float:
    if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
        raise ValueError("invalid prompt timestamp")
    return float(value)


def _text(value: Any) -> str:
    if not isinstance(value, str):
        raise ValueError("invalid prompt text")
    return value


def _strings(value: Any) -> dict[str, str]:
    if not isinstance(value, dict):
        raise ValueError("invalid prompt mapping")
    return {_text(key): _text(item) for key, item in value.items()}


def candidate_prefix(
    tools: Sequence[Tool], endpoint: ModelEndpoint, blocks: Sequence[RenderedPromptBlock],
    files: Sequence[instructions.InstructionFile], *, builtin_agent: bool, rg: bool,
    catalog: Mapping[str, Any] | None = None, speaks_by_send: bool = False,
    folder_key: list[str] | None = None, reuse: Prefix | None = None,
) -> Prefix:
    """Compose the system and diagnostic components from the same sources."""
    rendered: dict[str, str] = {}
    if reuse is not None:
        start, end = reuse.folder["span"]
        context = reuse.system[start:end]
        file_components = [item for item in reuse.components if item.path]
        rg = any(item.id == "tool-environment" and item.content == "True" for item in reuse.components)
        catalog = reuse.catalog
    else:
        context = instructions.project_context(files, components=rendered)
        file_components = [Component("file:" + file.path, rendered.get(file.path, ""), file.path,
                                     file.is_global, file.source_revision) for file in files]
    names = [tool.spec.name for tool in tools]
    leading_blocks, trailing_blocks = split_avibe_blocks(blocks)
    system = system_prompt(
        names,
        join_prompt_blocks(trailing_blocks),
        builtin_agent=builtin_agent,
        rg=rg,
        project_context=context,
        leading_sections=join_prompt_blocks(leading_blocks),
        speaks_by_send=speaks_by_send,
    )
    hosted_names = endpoint.hosted_tools
    specs = tuple(tool.spec for tool in tools)
    hosted = hosted_declarations(endpoint)
    components = [
        Component("agent-identity", preamble(builtin_agent)),
        Component("coding-rules", coding_prompt(names, builtin_agent=False, rg=False, speaks_by_send=speaks_by_send)),
        Component(
            "prefix-contract",
            system_prompt(
                (), "<modules>", builtin_agent=False, rg=False,
                project_context="<instructions>", leading_sections="<leading>",
            ),
        ),
        Component("tool-environment", str(rg)),
        Component("instruction-contract", "\n".join((instructions.HEADER, instructions.PRECEDENCE, instructions.SUBTREE,
                                                       instructions.TRUNCATED, instructions.NOT_LOADED,
                                                       str(instructions.LIMIT), str(instructions.OMITTED_ROOM)))),
        Component("local-tools", json.dumps([asdict(tool) for tool in specs if tool.name not in hosted_names])),
        Component("hosted-tools", json.dumps([hosted, [asdict(tool) for tool in specs if tool.name in hosted_names]])),
        *(Component(block.module_id, block.text, contract_revision=revision(prompt_module(block.module_id).source())) for block in leading_blocks),
        *file_components,
        *(Component(block.module_id, block.text, contract_revision=revision(prompt_module(block.module_id).source())) for block in trailing_blocks),
    ]
    start = system.index(context)
    folder = {"key": folder_key, "span": [start, start + len(context)]} if folder_key else None
    return Prefix(system, tuple(components), specs, hosted, catalog, folder)


def with_folder(prefix: Prefix, cwd: str, key: list[str]) -> Prefix | None:
    """A snapshot from before ``folder`` was kept: the paths of its own files say whose folder it read."""
    if prefix.folder:
        return prefix if prefix.folder["key"] == key else None
    opening, closing = "<project_context>\n", "\n</project_context>"
    own = [os.path.dirname(item.path) for item in prefix.components if item.path and not item.global_file]
    if not own or not all(Path(cwd).is_relative_to(directory) for directory in own):
        return None
    if prefix.system.count(opening) != 1 or prefix.system.count(closing) != 1:
        return None
    span = [prefix.system.index(opening), prefix.system.index(closing) + len(closing)]
    return replace(prefix, folder={"key": key, "span": span}) if span[0] < span[1] else None


def hosted_declarations(endpoint: ModelEndpoint) -> dict[str, Any]:
    return {name: {"mode": tool.mode, "declaration": tool.declaration, "include": list(tool.include)}
            for name, tool in endpoint.hosted_tools.items()}


def native_revoked(saved: Mapping[str, Any], live: Mapping[str, Any]) -> bool:
    """A cached native tool executes upstream: losing its live route cannot be deferred."""
    return any(raw["mode"] == "native" and live.get(name, {}).get("mode") != "native" for name, raw in saved.items())


def frozen_hosted(endpoint: ModelEndpoint, saved: Mapping[str, Any]) -> dict[str, HostedToolRoute]:
    """Keep the declared prefix, but never undo a live provider refusal or recovery decision."""
    routes = {}
    for name, raw in saved.items():
        live = endpoint.hosted_tools.get(name)
        if raw["mode"] == "native" and (live is None or live.mode != "native"):
            # A declaration is not an execution grant. This also covers a fresh
            # resolution inside the Turn, where the system snapshot cannot change.
            if live is not None:
                routes[name] = live
            continue
        if live is not None and (live.refused or live.route_switch):
            routes[name] = live
        else:
            routes[name] = HostedToolRoute(
                mode=raw["mode"], declaration=raw["declaration"], include=tuple(raw["include"]),
                replay=live.replay if live is not None else False,
            )
    return routes


class FrozenTool:
    """A saved declaration with the live executor; the snapshot grants no execution authority."""

    def __init__(self, spec: ToolSpec, tool: Tool | None) -> None:
        self.spec, self._tool = spec, tool
        self.concurrent = getattr(tool, "concurrent", False)
        # The declaration alone cannot authorize a detached read (notably one
        # with the starting Turn's external after_read filter).
        from core.agent_core.tools.read import ReadTool
        self.checkpoint_read = type(tool) is ReadTool

    async def execute(self, arguments: Mapping[str, Any], ctx: ToolContext) -> ToolResult:
        if self._tool is None:
            return ToolResult((TextBlock(f"Tool {self.spec.name} is no longer available; check the current configuration."),), True)
        return await self._tool.execute(arguments, ctx)


def frozen_tools(saved: Sequence[ToolSpec], live: Sequence[Tool]) -> tuple[Tool, ...]:
    executors = {tool.spec.name: tool for tool in live}
    return tuple(FrozenTool(spec, executors.get(spec.name)) for spec in saved)


class SnapshotStore:
    def __init__(self, root: Path) -> None:
        self.root = root

    def directory(self, session_id: str) -> Path:
        if not session_id or any(char not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-" for char in session_id):
            raise ValueError("invalid snapshot Session id")
        return self.root / "prompts" / session_id

    def load(self, session_id: str) -> State | None:
        try:
            directory = self.directory(session_id)
            with track_read_op("prompt_snapshot_load") as span:
                def read_json(name: str):
                    data = (directory / name).read_bytes()
                    span.consumed_bytes += len(data)
                    return json.loads(data.decode("utf-8"))

                raw = read_json("snapshot.json")
                waiting = read_json("pending.json")
            if raw["version"] != VERSION or waiting["version"] != VERSION:
                raise ValueError("unknown prompt state version")
            data = raw["prefix"]
            components = []
            for item in data["components"]:
                component = Component(**item)
                _text(component.id)
                _text(component.content)
                if component.path is not None:
                    _text(component.path)
                if component.source_revision is not None:
                    _text(component.source_revision)
                if component.contract_revision is not None:
                    _text(component.contract_revision)
                if type(component.global_file) is not bool:
                    raise ValueError("invalid global instruction flag")
                components.append(component)
            if len({item.id for item in components}) != len(components):
                raise ValueError("duplicate prompt component")
            tools = []
            for item in data["tools"]:
                tool = ToolSpec(**item)
                _text(tool.name)
                _text(tool.description)
                if not isinstance(tool.input_schema, dict):
                    raise ValueError("invalid tool schema")
                # An old warm prefix would otherwise keep advertising this retired
                # function until the tier-2 deadline, even without an executor.
                if tool.name == "image_generate":
                    return None
                tools.append(tool)
            if len({item.name for item in tools}) != len(tools):
                raise ValueError("duplicate tool")
            hosted = data["hosted"]
            if not isinstance(hosted, dict):
                raise ValueError("invalid hosted declarations")
            for name, item in hosted.items():
                _text(name)
                if set(item) != {"mode", "declaration", "include"} or not isinstance(item["include"], list):
                    raise ValueError("invalid hosted declaration fields")
                HostedToolRoute(mode=item["mode"], replay=False, declaration=item["declaration"], include=tuple(item["include"]))
            catalog = data.get("catalog")
            if catalog is not None and not isinstance(catalog, dict):
                raise ValueError("invalid prompt catalog observation")
            system = _text(data["system"])
            folder = data.get("folder")
            if folder is not None:
                if not isinstance(folder["key"], list) or not all(isinstance(part, str) for part in folder["key"]):
                    raise ValueError("invalid project context key")
                start, end = folder["span"]
                if not 0 <= start < end <= len(system) or not system[start:end].startswith("<project_context>"):
                    raise ValueError("invalid project context span")
            prefix = Prefix(system, tuple(components), tuple(tools), hosted, catalog, folder)
            if raw["revision"] != prefix.revision or waiting["snapshot_revision"] != prefix.revision:
                raise ValueError("inconsistent prompt state")
            if not isinstance(raw["route"], list):
                raise ValueError("invalid prompt route")
            route = tuple(_text(item) for item in raw["route"])
            seq = raw["checkpoint_seq"]
            observed_seq = waiting["observed_checkpoint_seq"]
            if any(type(value) is not int or value < 0 for value in (seq, observed_seq)):
                raise ValueError("invalid checkpoint seq")
            pending = []
            for item in waiting["components"]:
                change = Pending(**item)
                for value in (change.component, change.name, change.revision):
                    _text(value)
                if type(change.tier) is not int or change.tier not in (1, 2, 3) or type(change.own) is not bool:
                    raise ValueError("invalid prompt tier")
                _number(change.pending_since)
                pending.append(change)
            return State(Snapshot(prefix, _number(raw["applied_at"]), route, seq), tuple(pending),
                         _strings(waiting["written"]), observed_seq)
        except (OSError, ValueError, TypeError, KeyError, AttributeError, RecursionError, OverflowError):
            return None

    def save(self, session_id: str, state: State, *, snapshot: bool) -> bool:
        try:
            directory = self.directory(session_id)
            if snapshot:
                data = asdict(state.snapshot)
                if state.snapshot.prefix.folder is None:
                    data["prefix"].pop("folder")
                self._write(directory / "snapshot.json", {
                    "version": VERSION, **data, "revision": state.snapshot.prefix.revision,
                })
            self._write(directory / "pending.json", {
                "version": VERSION, "snapshot_revision": state.snapshot.prefix.revision,
                "components": [asdict(item) for item in state.pending], "written": dict(state.written),
                "observed_checkpoint_seq": state.observed_checkpoint_seq,
            })
            return True
        except (OSError, ValueError, TypeError, RecursionError, OverflowError):
            logger.warning("Could not persist optional prompt state for Session %s", session_id)
            return False

    def record_write(self, session_id: str, path: str, revision: str) -> None:
        from modules.agents.vibey.instructions import CANDIDATES

        if Path(path).name not in CANDIDATES:
            return
        state = self.load(session_id)
        if state is not None:
            written = {**state.written, path: revision}
            self.save(session_id, replace(state, written=written), snapshot=False)

    def inherit(self, source: str, target: str) -> None:
        """Copy at reservation, not first use (the source may advance before then)."""
        state = self.load(source)
        if state is None:
            return
        try:
            # Read once more as bytes to preserve the source file exactly; atomic replacement
            # plus the revision link makes a concurrent source update degrade to fresh.
            data = (self.directory(source) / "snapshot.json").read_bytes()
            self._write_bytes(self.directory(target) / "snapshot.json", data)
            self.save(target, replace(state, written={}), snapshot=False)
        except (OSError, ValueError):
            logger.warning("Could not inherit optional prompt snapshot for Session %s", target)

    def prune(
        self,
        *,
        active_session_ids: AbstractSet[str] | None = None,
        max_age_seconds: float = DEFAULT_PROMPT_RETENTION_S,
        keep_recent_sessions: int = DEFAULT_KEEP_RECENT_SESSIONS,
        max_entries_per_pass: int = DEFAULT_PROMPT_PRUNE_BATCH,
        now: float | None = None,
    ) -> PromptPruneStats:
        return prune_prompt_snapshots(
            self.root / "prompts",
            active_session_ids=active_session_ids,
            max_age_seconds=max_age_seconds,
            keep_recent_sessions=keep_recent_sessions,
            max_entries_per_pass=max_entries_per_pass,
            now=now,
        )

    @staticmethod
    def _write(path: Path, data: Any) -> None:
        SnapshotStore._write_bytes(path, json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode())

    @staticmethod
    @track_read_op("prompt_save")
    def _write_bytes(path: Path, data: bytes) -> None:
        write_atomic(path, data)


@dataclass(frozen=True)
class PromptPruneStats:
    """Structured summary of one bounded prompt-snapshot retention pass."""

    scanned: int = 0
    deleted: int = 0
    skipped_active: int = 0
    skipped_recent: int = 0
    skipped_kept: int = 0
    skipped_invalid: int = 0
    bytes_reclaimed: int = 0
    has_more: bool = False


def _inspect_prompt_dir(directory: str) -> tuple[float, int] | None:
    """Return ``(newest_mtime, total_bytes)`` for a flat prompt snapshot directory, or ``None`` if unexpected."""
    try:
        dir_info = os.lstat(directory)
    except OSError:
        return None
    if stat.S_ISLNK(dir_info.st_mode) or not stat.S_ISDIR(dir_info.st_mode):
        return None
    newest_mtime = -1.0
    total_bytes = 0
    found = False
    try:
        with os.scandir(directory) as entries:
            for index, entry in enumerate(entries):
                if index >= 16:
                    return None
                info = entry.stat(follow_symlinks=False)
                if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
                    return None
                if entry.name not in _PROMPT_EXPECTED_FILES and not _PROMPT_TEMP_FILE_RE.fullmatch(entry.name):
                    return None
                found = True
                if info.st_mtime > newest_mtime:
                    newest_mtime = info.st_mtime
                total_bytes += info.st_size
    except OSError:
        return None
    if not found:
        return None
    return newest_mtime, total_bytes


def prune_prompt_snapshots(
    prompts_dir: str | os.PathLike[str],
    *,
    active_session_ids: AbstractSet[str] | None = None,
    max_age_seconds: float = DEFAULT_PROMPT_RETENTION_S,
    keep_recent_sessions: int = DEFAULT_KEEP_RECENT_SESSIONS,
    max_entries_per_pass: int = DEFAULT_PROMPT_PRUNE_BATCH,
    now: float | None = None,
) -> PromptPruneStats:
    """Safely prune stale optional prompt snapshot directories under ``prompts_dir``.

    Preserves every session in ``active_session_ids``, every snapshot modified within
    ``max_age_seconds``, and the newest ``keep_recent_sessions`` sessions overall.
    Never follows symlinks or deletes unexpected files/subdirectories.
    """
    if max_entries_per_pass <= 0:
        return PromptPruneStats()
    raw_root = os.fspath(prompts_dir)
    try:
        root_info = os.lstat(raw_root)
    except OSError:
        return PromptPruneStats()
    if stat.S_ISLNK(root_info.st_mode) or not stat.S_ISDIR(root_info.st_mode):
        return PromptPruneStats()

    resolved_root = os.path.realpath(raw_root)
    now_ts = time.time() if now is None else now
    cutoff = now_ts - max_age_seconds
    active_set = frozenset(active_session_ids) if active_session_ids else frozenset()
    keep_recent = max(0, keep_recent_sessions)

    scanned = 0
    skipped_active = 0
    skipped_recent = 0
    skipped_kept = 0
    skipped_invalid = 0
    deleted = 0
    bytes_reclaimed = 0

    with _PROMPT_PRUNE_LOCK:
        valid: list[tuple[str, str, float]] = []
        try:
            with os.scandir(resolved_root) as listing:
                for entry in listing:
                    scanned += 1
                    name = entry.name
                    if not _PROMPT_SESSION_ID_RE.fullmatch(name):
                        skipped_invalid += 1
                        continue
                    try:
                        entry_info = os.lstat(entry.path)
                    except OSError:
                        continue
                    if stat.S_ISLNK(entry_info.st_mode) or not stat.S_ISDIR(entry_info.st_mode):
                        skipped_invalid += 1
                        continue
                    resolved_entry = os.path.realpath(entry.path)
                    try:
                        if (
                            os.path.commonpath([resolved_root, resolved_entry]) != resolved_root
                            or resolved_entry == resolved_root
                        ):
                            skipped_invalid += 1
                            continue
                    except ValueError:
                        skipped_invalid += 1
                        continue
                    inspected = _inspect_prompt_dir(resolved_entry)
                    if inspected is None:
                        skipped_invalid += 1
                        continue
                    newest_mtime, _size = inspected
                    valid.append((name, resolved_entry, newest_mtime))
        except OSError:
            return PromptPruneStats()

        # Rank newest first so the top ``keep_recent`` sessions are always preserved.
        valid.sort(key=lambda item: (-item[2], item[0]))
        eligible: list[tuple[float, str, str]] = []
        for idx, (name, path, newest_mtime) in enumerate(valid):
            if name in active_set:
                skipped_active += 1
                continue
            if newest_mtime > cutoff:
                skipped_recent += 1
                continue
            if idx < keep_recent:
                skipped_kept += 1
                continue
            eligible.append((newest_mtime, name, path))

        # Reclaim oldest stale snapshots first within the per-pass budget.
        eligible.sort(key=lambda item: (item[0], item[1]))
        has_more = len(eligible) > max_entries_per_pass

        for _mtime, _name, path in eligible[:max_entries_per_pass]:
            try:
                entry_info = os.lstat(path)
            except FileNotFoundError:
                continue
            except OSError:
                skipped_invalid += 1
                continue
            if stat.S_ISLNK(entry_info.st_mode) or not stat.S_ISDIR(entry_info.st_mode):
                skipped_invalid += 1
                continue
            resolved_entry = os.path.realpath(path)
            try:
                if (
                    os.path.commonpath([resolved_root, resolved_entry]) != resolved_root
                    or resolved_entry == resolved_root
                ):
                    skipped_invalid += 1
                    continue
            except ValueError:
                skipped_invalid += 1
                continue
            inspected = _inspect_prompt_dir(resolved_entry)
            if inspected is None:
                skipped_invalid += 1
                continue
            fresh_mtime, fresh_size = inspected
            if fresh_mtime > cutoff:
                skipped_recent += 1
                continue
            try:
                shutil.rmtree(resolved_entry)
            except FileNotFoundError:
                continue
            except OSError:
                continue
            deleted += 1
            bytes_reclaimed += fresh_size

    return PromptPruneStats(
        scanned=scanned,
        deleted=deleted,
        skipped_active=skipped_active,
        skipped_recent=skipped_recent,
        skipped_kept=skipped_kept,
        skipped_invalid=skipped_invalid,
        bytes_reclaimed=bytes_reclaimed,
        has_more=has_more,
    )
