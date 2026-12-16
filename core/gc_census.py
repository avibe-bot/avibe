"""Bounded local watchdog heap census. Only static labels and aggregate counts leave this module."""

from __future__ import annotations

import gc
import json
import logging
import sys
import time
import types
from collections import Counter, deque

# Never print type.__name__: dynamic types can have user-supplied names.
_TYPES = (
    list,
    tuple,
    dict,
    set,
    frozenset,
    type,
    deque,
    property,
    slice,
    staticmethod,
    classmethod,
    bytearray,
    memoryview,
    types.ModuleType,
    types.FunctionType,
    types.MethodType,
    types.BuiltinFunctionType,
    types.CellType,
    types.CodeType,
    types.FrameType,
    types.GeneratorType,
    types.CoroutineType,
    types.MappingProxyType,
    types.GetSetDescriptorType,
    types.MemberDescriptorType,
    types.MethodDescriptorType,
    types.WrapperDescriptorType,
    types.SimpleNamespace,
    BaseException,
)
_LABELS = {id(t): t.__name__ for t in _TYPES}
_EDGE_LIMIT = 100_000
_PATHS = (
    ("dispatcher", "message_dispatcher"),
    ("gateway", "model_hub_turn_gateway"),
    ("model_hub", "model_hub_service"),
    ("turns", "session_turns"),
    ("config", "config"),
    ("agent_registry", "agent_service.agents"),
    ("vibey_runtimes", "agent_service.agents.@vibey._runtimes"),
    ("transcript_indexes", "agent_service.agents.@vibey.store"),
    ("transcript_locks", "agent_service.agents.@vibey.store._store._locks"),
    ("builtin_catalog", "model_hub_service._builtin_snapshot_cache"),
    ("scheduled_tasks", "scheduled_task_service"),
    ("watches", "watch_service"),
    ("mcp_runtime", "mcp_runtime"),
    ("runtime_work", "runtime_work_supervisor"),
    ("session_manager", "session_manager"),
    ("im_clients", "im_clients"),
)


def _counts(controller):
    snapshot = gc.get_objects()
    counts = Counter(_LABELS.get(id(type(obj)), "other") for obj in snapshot)
    tracked = {id(obj) for obj in snapshot}
    # Reachability under each named root, NOT exclusive retainers. Follow only
    # ordinary containers and already materialized, audited application fields.
    # Never follow a controller backlink, a class, a module, or a function closure.
    owners = {}
    truncated = False
    # Expose the active Session -> run -> agent -> rows chain only. Do not walk
    # arbitrary instance dictionaries (notably host/controller backlinks).
    follow = {}
    for mod, name, member in (
        ("modules.agents.vibey.agent", "_SessionRuntime", "run"),
        ("modules.agents.vibey.agent", "_Run", "agent"),
        ("core.agent_core.agent.loop", "Agent", "_rows"),
    ):
        module = sys.modules.get(mod)
        if type(module) is types.ModuleType:
            cls = vars(module).get(name)
            if cls is not None:
                follow[id(cls)] = member
    for index, (_, field) in enumerate(_PATHS):
        root = controller
        for part in field.split("."):
            if part == "@vibey":
                root = root.get("vibey") if type(root) is dict else None
            else:
                try:
                    attrs = object.__getattribute__(root, "__dict__")
                except AttributeError:
                    root = None
                    break
                root = attrs.get(part) if type(attrs) is dict else None
            if root is None:
                break
        if root is controller:
            continue
        if root is None:
            continue
        mask = 1 << index
        stack = [root]
        visited: set[int] = set()
        edges = 0
        while stack:
            obj = stack.pop()
            key = id(obj)
            if obj is controller or key in visited:
                continue
            in_tracked = key in tracked
            # After gc.freeze(), startup roots and containers leave gc.get_objects()
            # while remaining GC-tracked (gc.is_tracked(obj) is True). Traverse them
            # to attribute post-freeze tracked children without counting frozen
            # objects in owners/covered or spending budget on untracked primitives.
            if not in_tracked and not gc.is_tracked(obj):
                continue
            visited.add(key)
            if in_tracked:
                owners[key] = owners.get(key, 0) | mask
            if (
                type(obj) is dict
                or type(obj) is list
                or type(obj) is tuple
                or type(obj) is set
                or type(obj) is frozenset
            ):
                size = len(obj) * (2 if type(obj) is dict else 1)
                if size > _EDGE_LIMIT - edges:
                    truncated = True
                    continue
                try:
                    children = gc.get_referents(obj)
                except RuntimeError:
                    truncated = True
                    continue
            elif id(type(obj)) in follow:
                if edges >= _EDGE_LIMIT:
                    truncated = True
                    continue
                try:
                    attrs = object.__getattribute__(obj, "__dict__")
                except AttributeError:
                    continue
                if type(attrs) is not dict:
                    continue
                children = [attrs.get(follow[id(type(obj))])]
            elif obj is root:
                # Fixed controller-owned root only; only traverse its already held
                # container referents, never arbitrary user objects/descriptors.
                try:
                    referents = gc.get_referents(obj)
                except RuntimeError:
                    truncated = True
                    continue
                children = [x for x in referents if type(x) is dict or type(x) is list or type(x) is tuple]
            else:
                continue
            if len(children) > _EDGE_LIMIT - edges:
                truncated = True
                continue
            edges += len(children)
            stack.extend(children)
    bins = Counter(owners.values())
    return dict(
        total=len(snapshot),
        types=counts.most_common(30),
        owners={label: bins[1 << i] for i, (label, _) in enumerate(_PATHS)},
        shared=sum(n for mask, n in bins.items() if mask.bit_count() > 1),
        unattributed=len(snapshot) - len(owners),
        covered=len(owners),
        truncated=truncated,
    )


def _sqlite_pool_counts() -> dict[str, int] | None:
    """Return privacy-safe aggregate counters across cached SQLite pools, or None if busy."""
    db_mod = sys.modules.get("storage.db")
    if type(db_mod) is not types.ModuleType:
        return {
            "cached_engines": 0,
            "writable_engines": 0,
            "readonly_engines": 0,
            "pool_size": 0,
            "checkedin": 0,
            "checkedout": 0,
            "overflow": 0,
        }
    ns = vars(db_mod)
    lock = ns.get("_cached_engine_lock")
    engines = ns.get("_cached_engines")
    if lock is None or type(engines) is not dict:
        return None
    acquire = getattr(lock, "acquire", None)
    release = getattr(lock, "release", None)
    if not callable(acquire) or not callable(release):
        return None
    if not acquire(blocking=False):
        return None
    try:
        entries = list(engines.items())
    finally:
        release()
    writable_engines = 0
    readonly_engines = 0
    pool_size = 0
    checkedin = 0
    checkedout = 0
    overflow = 0
    for key, engine in entries:
        read_only = bool(key[1]) if type(key) is tuple and len(key) >= 2 else False
        if read_only:
            readonly_engines += 1
        else:
            writable_engines += 1
        try:
            pool = getattr(engine, "pool", None)
            if pool is None:
                continue
            size_fn = getattr(pool, "size", None)
            checkedin_fn = getattr(pool, "checkedin", None)
            checkedout_fn = getattr(pool, "checkedout", None)
            overflow_fn = getattr(pool, "overflow", None)
            if not (
                callable(size_fn)
                and callable(checkedin_fn)
                and callable(checkedout_fn)
                and callable(overflow_fn)
            ):
                continue
            size_val = int(size_fn())
            checkedin_val = int(checkedin_fn())
            checkedout_val = int(checkedout_fn())
            overflow_val = int(overflow_fn())
        except Exception:
            continue
        pool_size += max(0, size_val)
        checkedin += max(0, checkedin_val)
        checkedout += max(0, checkedout_val)
        # QueuePool.overflow() is negative when below pool_size; clamp per pool so
        # idle slots on one engine never mask active overflow on another.
        overflow += max(0, overflow_val)
    return {
        "cached_engines": len(entries),
        "writable_engines": writable_engines,
        "readonly_engines": readonly_engines,
        "pool_size": pool_size,
        "checkedin": checkedin,
        "checkedout": checkedout,
        "overflow": overflow,
    }


def sample_controller(controller, **trigger) -> dict[str, object]:
    start = time.perf_counter()
    report = _counts(controller)
    report["sqlite_pools"] = _sqlite_pool_counts()
    report.update(trigger)
    report["elapsed_ms"] = round((time.perf_counter() - start) * 1000, 1)
    logging.getLogger("core.loop_watchdog").warning("GC census: %s", json.dumps(report, separators=(",", ":")))
    return report
