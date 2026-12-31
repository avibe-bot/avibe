"""Read-only snapshot of currently-running agent instances.

This aggregator runs INSIDE the controller process (reachable only from the
controller's asyncio loop via ``core/internal_server.py``) because every
liveness source it reads is controller in-memory state:

- Claude: ``controller.claude_sessions`` (composite_key -> SDK client),
  ``claude_active_sessions`` (active turn set), ``session_last_activity``.
- Codex: ``CodexAgent._session_mgr`` / ``_turn_registry`` / ``transport_for_session``
  (one transport/pid per working dir, shared by many sessions).
- OpenCode: ``OpenCodeAgent._active_requests`` (no OS subprocess / pid).
- Orphans: the persisted Claude process registry (``claude_processes.json``)
  for ``owner == "session"`` processes that no longer have a live SDK client.

Durations are computed HERE (the controller owns the ``time.monotonic()``
baselines; raw monotonic values are meaningless in the UI process).

Display metadata (platform / scope / title / workdir) is enriched from the
SQLite ``agent_sessions`` + ``scopes`` tables, by adapter Session id or, if
unavailable, ``session_anchor == base_session_id``. ``agent_sessions.agent_status`` is NOT
trusted as a liveness source: it is only written for workbench sessions, so IM
truth comes solely from the in-memory registries above.

The snapshot is strictly read-only; it never mutates sessions, transports, the
process registry, or eviction state.
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
from contextlib import nullcontext
from typing import TYPE_CHECKING, Any, Optional

from core.read_attribution import track_read_op

if TYPE_CHECKING:
    from core.controller import Controller

logger = logging.getLogger(__name__)


def _safe_call(fn, default):
    """Call ``fn`` tolerating ``RuntimeError`` from concurrent mutation.

    Like ``_safe_items`` but for callables that iterate live registries
    internally (e.g. ``CodexSessionManager.all_base_sessions`` unions three
    lock-free dicts that the controller loop may mutate while we run in a worker
    thread). Retries a few times, then returns ``default``.
    """
    for _ in range(3):
        try:
            return fn()
        except RuntimeError:
            continue
    return default


def _safe_items(mapping: Any) -> list:
    """``list(mapping.items())`` tolerant of concurrent mutation.

    The snapshot runs in a worker thread (``asyncio.to_thread``) while the
    controller loop may still mutate these registries, so a plain
    ``list(d.items())`` can raise ``RuntimeError: dictionary changed size during
    iteration``. Reuses ``_safe_call``'s retry-then-default behavior.
    """
    if not hasattr(mapping, "items"):
        return []
    return _safe_call(lambda: list(mapping.items()), [])


def _base_from_composite(composite_key: str) -> str:
    """Recover ``base_session_id`` from a Claude composite key.

    Composite keys are ``f"{base_session_id}:{working_path}"``; subagent bases
    themselves contain a colon (``{platform}_{thread}:{agent_name}``), so a
    naive ``split(":")[0]`` is wrong. ``working_path`` is an absolute path with
    no colon, so the base is everything before the LAST colon.
    """
    base, sep, _workdir = composite_key.rpartition(":")
    return base if sep else composite_key


def _split_scope_id(scope_id: Optional[str]) -> tuple[Optional[str], Optional[str]]:
    """Parse ``<platform>::<scope_type>::<native_id>`` (see make_scope_id) into
    ``(platform, scope_type)``; either may be ``None`` when absent."""
    if not scope_id:
        return None, None
    parts = scope_id.split("::")
    platform = parts[0] or None
    scope_type = parts[1] if len(parts) >= 2 else None
    return platform, scope_type


def _make_row(
    *,
    backend: str,
    state: str,
    session_id: Optional[str] = None,
    base_session_id: Optional[str] = None,
    composite_key: Optional[str] = None,
    workdir: Optional[str] = None,
    pid: Optional[int] = None,
    pid_shared: bool = False,
    native_session_id: Optional[str] = None,
    model: Optional[str] = None,
    elapsed_seconds: Optional[float] = None,
) -> dict[str, Any]:
    """Build one normalized running-agent row.

    ``state`` is one of ``active`` (turn in flight), ``idle`` (connected but no
    active turn), ``orphan`` (process in registry with no live session).
    ``elapsed_seconds`` reads as "busy for" on active rows (seconds since the
    current turn went active) and "idle for" on idle/orphan rows (seconds since
    the last activity); ``None`` when the baseline is unknown.
    """
    return {
        "backend": backend,
        "state": state,
        "base_session_id": base_session_id,
        "composite_key": composite_key,
        "workdir": workdir,
        "pid": pid,
        "pid_shared": pid_shared,
        "native_session_id": native_session_id,
        "model": model,
        "elapsed_seconds": (round(elapsed_seconds, 1) if isinstance(elapsed_seconds, (int, float)) else None),
        # A namespaced runtime base need not equal the Session anchor.
        "session_id": session_id or None,
        "title": None,
        "platform": None,
        "scope_type": None,
        "scope_display_name": None,
        "scope_id": None,
        "visibility": None,
        "trigger_source": None,
        "agent_name": None,
        "openable_in_chat": False,
    }


def _collect_claude(
    controller: "Controller", now: float, seen_native: dict[str, Optional[int]], seen_pids: set[int]
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    try:
        from modules.agents.claude_process_reaper import get_claude_client_pid
    except Exception:  # noqa: BLE001
        get_claude_client_pid = lambda _client: None  # type: ignore[assignment]

    sessions = getattr(controller, "claude_sessions", {}) or {}
    active = getattr(controller, "claude_active_sessions", set()) or set()
    last_activity = getattr(controller, "session_last_activity", {}) or {}
    turn_started = getattr(controller, "session_turn_started", {}) or {}

    for composite_key, client in _safe_items(sessions):
        # composite_key is ``{base}:{abs_workdir}``; split once for both halves.
        ck_base, ck_sep, ck_workdir = composite_key.rpartition(":")
        base = getattr(client, "_vibe_runtime_base_session_id", None) or (ck_base if ck_sep else composite_key)
        native = getattr(client, "_vibe_native_session_id", None)
        model = getattr(client, "_vibe_current_model", None)
        pid = get_claude_client_pid(client)
        is_active = composite_key in active
        # Active rows report turn duration from the idle→active baseline (NOT
        # ``session_last_activity``, which is bumped on every streamed event and
        # would read as seconds-since-last-chunk); idle rows report idle time from
        # last activity. Fall back to last-activity if the turn baseline is missing.
        if is_active:
            ts = turn_started.get(composite_key)
            if not isinstance(ts, (int, float)):
                ts = last_activity.get(composite_key)
            elapsed = (now - ts) if isinstance(ts, (int, float)) else None
        else:
            la = last_activity.get(composite_key)
            elapsed = (now - la) if isinstance(la, (int, float)) else None
        rows.append(
            _make_row(
                backend="claude",
                state="active" if is_active else "idle",
                session_id=getattr(client, "_vibe_agent_session_id", None),
                base_session_id=base,
                composite_key=composite_key,
                workdir=(ck_workdir or None) if ck_sep else None,
                pid=pid,
                native_session_id=native,
                model=model,
                elapsed_seconds=elapsed,
            )
        )
        if native:
            # Map native id → the live client's pid (None when unresolved) so the
            # orphan scan can tell this live process apart from an older one that
            # leaked on reconnect (same native id, different pid). A known pid wins
            # over a None so an unresolved duplicate can't mask it.
            key = str(native)
            if isinstance(pid, int):
                seen_native[key] = pid
            else:
                seen_native.setdefault(key, None)
        if isinstance(pid, int):
            seen_pids.add(pid)
    return rows


def _codex_session_id(session_mgr: Any, base: str) -> Optional[str]:
    lookup = getattr(session_mgr, "get_agent_session_id", None)
    return lookup(base) if callable(lookup) else None


def _collect_codex(controller: "Controller") -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    agent = _get_agent(controller, "codex")
    if agent is None:
        return rows
    session_mgr = getattr(agent, "_session_mgr", None)
    turn_registry = getattr(agent, "_turn_registry", None)
    transport_for_session = getattr(agent, "transport_for_session", None)
    if session_mgr is None or not callable(transport_for_session):
        return rows

    # ``all_base_sessions`` unions three lock-free dicts internally, so guard it
    # against concurrent mutation (we run in a worker thread, §to_thread).
    base_ids = list(_safe_call(session_mgr.all_base_sessions, []))
    # Resolve each base's app-server once, then count sessions per process (so
    # the UI can flag a pid shared across sessions).
    entries: list[tuple[str, Optional[str], bool, Any]] = []
    transport_session_count: dict[int, int] = {}
    for base in base_ids:
        cwd = session_mgr.get_cwd(base)
        active_turn = turn_registry.get_active_turn(base) if turn_registry is not None else None
        # A request already holds the Workbench/runtime turn while ``turn/start`` is
        # in flight, but ``get_active_turn`` stays empty until the turn id finalizes.
        # Treat that pending-start window as active too — otherwise the UI offers
        # Disconnect and the idle ``_end_codex`` path bypasses the canonical stop /
        # terminal-result release and can leave the runtime gate stuck.
        has_pending = (
            bool(turn_registry.has_pending_turn_start(base))
            if turn_registry is not None and hasattr(turn_registry, "has_pending_turn_start")
            else False
        )
        is_active = bool(active_turn) or has_pending
        transport = _safe_call(lambda base=base: transport_for_session(base), None)
        # A transport object can outlive its app-server when the process exits out
        # of band (crash / reader-task failure): it stays bound with ``is_alive``
        # False until a later cleanup removes it. Treat a dead transport as no
        # live transport so it can't surface as a phantom idle row.
        if transport is not None and not getattr(transport, "is_alive", True):
            transport = None
        # Idle eviction drops the app-server transport but preserves cwd/session
        # mappings for resume bookkeeping. Such bases are not live and must not
        # appear as phantom idle rows; keep only a transport-backed base or a still
        # active (or pending-start) turn that needs to remain visible.
        if transport is None and not is_active:
            continue
        entries.append((base, cwd, is_active, transport))
        if transport is not None:
            transport_session_count[id(transport)] = transport_session_count.get(id(transport), 0) + 1

    for base, cwd, is_active, transport in entries:
        pid = getattr(transport, "pid", None) if transport is not None else None
        # No per-session elapsed for codex: an app-server's activity time is shared
        # across every session on that process and is touched on every streaming
        # event, so it reflects neither this session's turn duration nor its idle
        # time. Report ``None`` rather than a misleading value; the row still
        # shows backend / state / pid_shared.
        rows.append(
            _make_row(
                backend="codex",
                state="active" if is_active else "idle",
                session_id=_codex_session_id(session_mgr, base),
                base_session_id=base,
                workdir=cwd,
                pid=pid,
                pid_shared=bool(transport is not None and transport_session_count.get(id(transport), 0) > 1),
                elapsed_seconds=None,
            )
        )
    return rows


def _collect_opencode(controller: "Controller") -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    agent = _get_agent(controller, "opencode")
    if agent is None:
        return rows
    # OpenCode has no owned subprocess (HTTP server + poll loop), so no pid.
    # ``_active_requests`` only holds IN-FLIGHT turn tasks (popped in a finally
    # once the turn settles), so OpenCode only ever surfaces as ``active`` here —
    # connected-but-idle OpenCode sessions are not represented (D2 is honored for
    # claude/codex; OpenCode has no idle-session registry to enumerate).
    active_requests = getattr(agent, "_active_requests", {}) or {}
    for base, task in _safe_items(active_requests):
        if bool(getattr(task, "done", lambda: False)()):
            continue  # finishing — being popped; not a live turn
        rows.append(
            _make_row(
                backend="opencode",
                state="active",
                base_session_id=base,
            )
        )
    return rows


def _collect_vibey(controller: "Controller") -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    agent = _get_agent(controller, "vibey")
    if agent is None:
        return rows
    # Vibey runs in process, so no pid. A Session's runtime holds its Turn's run
    # until the run settles; like OpenCode, Vibey only ever surfaces as ``active``.
    for _session_id, runtime in _safe_items(getattr(agent, "_runtimes", {}) or {}):
        run = getattr(runtime, "run", None)
        if run is None or run.settled:
            continue
        rows.append(
            _make_row(
                backend="vibey",
                state="active",
                base_session_id=run.request.base_session_id,
                workdir=run.cwd or None,
            )
        )
    return rows


def _antigravity_session_id(session: Any) -> Optional[str]:
    # On a subagent's first Turn, the process is bound to a separate native
    # Session. Keep the person's pinned Session across turn completion so both
    # active Stop and idle Disconnect target where the quota wait lives.
    turn = session.active_turn
    if turn is not None and not turn.settled:
        from core.agent_session_context import resolve_context_agent_session_target

        context = getattr(getattr(turn, "request", None), "context", None)
        target = resolve_context_agent_session_target(context)
        if target and target.get("id"):
            return target["id"]
    return getattr(session, "pinned_agent_session_id", None) or getattr(session, "agent_session_id", None) or None


def _collect_antigravity(controller: "Controller", now: float) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    agent = _get_agent(controller, "antigravity")
    if agent is None:
        return rows
    sessions = getattr(agent, "_sessions", {}) or {}
    for runtime_key, session in _safe_items(sessions):
        turn = session.active_turn
        is_active = bool(turn is not None and not turn.settled)
        alive = not session.retired and session.client.is_alive
        if not alive and not is_active:
            continue
        if is_active:
            ts = session.turn_started_at if isinstance(session.turn_started_at, (int, float)) else session.last_activity
        else:
            ts = session.last_activity
        elapsed = (now - ts) if isinstance(ts, (int, float)) else None
        rows.append(
            _make_row(
                backend="antigravity",
                state="active" if is_active else "idle",
                session_id=_antigravity_session_id(session),
                base_session_id=session.base_session_id,
                composite_key=runtime_key,
                workdir=session.workdir or None,
                pid=session.client.pid,
                native_session_id=session.native_session_id,
                model=session.current_model,
                elapsed_seconds=elapsed,
            )
        )
    return rows


def _collect_orphans(seen_native: dict[str, Optional[int]], seen_pids: set[int]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    try:
        from modules.agents.claude_process_reaper import (
            AVIBE_CLAUDE_SESSION_OWNER,
            _load_owned_process_registry,
            _process_ages,
            recorded_process_mismatch,
        )
    except Exception:  # noqa: BLE001
        return rows
    try:
        registry = _load_owned_process_registry()
    except Exception:  # noqa: BLE001
        logger.debug("running_agents: failed to read process registry", exc_info=True)
        return rows

    # Filter to session-owned registry rows not already backed by a live client.
    # The registry accumulates stale rows (the reaper prunes lazily), so an entry
    # alone proves nothing — we must verify the process is genuinely alive and is
    # the one recorded, with the same verdict "end orphan" applies before it kills.
    candidates: list[tuple[Any, int, Optional[str]]] = []
    for record in registry:
        if getattr(record, "owner", None) != AVIBE_CLAUDE_SESSION_OWNER:
            continue
        native = getattr(record, "native_session_id", None)
        record_pid = getattr(record, "pid", None)
        if native and str(native) in seen_native:
            owner_pid = seen_native[str(native)]
            # Skip only when this record IS the live client's own process, or its
            # pid is unresolved so we can't tell them apart. A live client with the
            # same native id but a DIFFERENT pid means an older process leaked on
            # reconnect — let it fall through to the pid/start-time verification so
            # it can still surface (and be killed) as an orphan.
            if owner_pid is None or owner_pid == record_pid:
                continue
        if not isinstance(record_pid, int) or record_pid in seen_pids:
            continue
        candidates.append((record, record_pid, native))

    if not candidates:
        return rows

    for record, record_pid, native in candidates:
        if recorded_process_mismatch(record) is not None:
            continue  # gone, reused, or not provably the recorded process
        ages = _process_ages({record_pid})
        rows.append(
            _make_row(
                backend="claude",
                state="orphan",
                pid=record_pid,
                native_session_id=native,
                elapsed_seconds=ages.get(record_pid),
            )
        )
    return rows


def _get_agent(controller: "Controller", name: str):
    service = getattr(controller, "agent_service", None)
    if service is None:
        return None
    agents = getattr(service, "agents", {}) or {}
    return agents.get(name)


@track_read_op("running_agents")
def _enrich_from_db(rows: list[dict[str, Any]]) -> None:
    """Best-effort: fill platform/scope/title/session_id from agent_sessions.

    Prefer the adapter's exact Session, including for subagents. Only rows
    without that identity need the anchor search. Never infer an anchor by
    splitting a runtime base: both the anchor and name can contain colons.
    """
    ids = {r['session_id'] for r in rows if r.get('session_id')}
    anchors = sorted({r['base_session_id'] for r in rows if r.get('base_session_id') and not r.get('session_id')})
    if not ids and not anchors:
        return
    try:
        from sqlalchemy import bindparam, select, text

        from storage.db import get_cached_sqlite_engine
        from storage.models import agent_sessions, scopes
    except Exception:  # noqa: BLE001
        return

    meta_by_id: dict[str, dict[str, Any]] = {}
    meta_by_anchor: dict[str, list[dict[str, Any]]] = {}
    try:
        # Runs controller-side (this aggregator is only reached from the
        # controller's internal server), so ``get_cached_sqlite_engine()`` resolves
        # the same DB the controller writes. Outer-join ``scopes`` so platform /
        # scope_type / display_name come from the canonical columns rather than
        # only string-splitting ``scope_id``.
        engine = get_cached_sqlite_engine()
        with engine.connect() as conn:
            query = (
                select(
                    agent_sessions.c.id,
                    agent_sessions.c.session_anchor,
                    agent_sessions.c.scope_id,
                    agent_sessions.c.agent_backend,
                    agent_sessions.c.title,
                    agent_sessions.c.workdir,
                    agent_sessions.c.agent_name,
                    agent_sessions.c.last_active_at,
                    agent_sessions.c.visibility,
                    scopes.c.platform.label("scope_platform"),
                    scopes.c.scope_type.label("scope_scope_type"),
                    scopes.c.display_name.label("scope_display_name"),
                    # Only so ``openable_in_chat`` can ask the shared predicate
                    # rather than answer "it exists, so yes" on its own.
                    scopes.c.native_type.label("scope_native_type"),
                )
                .select_from(agent_sessions.outerjoin(scopes, scopes.c.id == agent_sessions.c.scope_id))
            )
            if ids:
                for row in conn.execute(query.where(agent_sessions.c.id.in_(ids))).mappings():
                    meta_by_id[row['id']] = dict(row)
            if anchors:
                # Status and id cannot constrain the winner. Walk distinct scope
                # keys by successor seeks, including NULL and dangling scope IDs,
                # then fetch only matching table rows via the covering index.
                result = conn.execute(query.where(text("""agent_sessions.rowid IN (
                    WITH RECURSIVE keys(scope) AS (
                        SELECT min(scope_id) FROM agent_sessions
                        UNION ALL SELECT (SELECT min(scope_id) FROM agent_sessions
                                          WHERE scope_id > keys.scope)
                        FROM keys WHERE scope IS NOT NULL
                    )
                    SELECT candidate.rowid FROM keys
                    CROSS JOIN agent_sessions AS candidate INDEXED BY uq_agent_sessions_scope_anchor
                    WHERE candidate.scope_id IS keys.scope AND candidate.session_anchor IN :anchors
                )""").bindparams(bindparam("anchors", value=anchors, expanding=True))))
                for row in result.mappings():
                    meta_by_anchor.setdefault(row["session_anchor"], []).append(dict(row))
    except Exception:  # noqa: BLE001
        logger.debug("running_agents: db enrichment failed", exc_info=True)
        return

    for r in rows:
        meta = (meta_by_id.get(r['session_id']) if r.get('session_id') else
                _choose_session_meta(r, meta_by_anchor.get(r.get("base_session_id")) or []))
        if meta:
            _apply_session_meta(r, meta)
        elif r.get("session_id"):
            # A successful miss has no graph node. Keep the runtime reachable
            # as an unlinked row. On a DB error we returned before this loop.
            r["session_id"] = None


def _choose_session_meta(r: dict[str, Any], candidates: list[dict[str, Any]]) -> Optional[dict[str, Any]]:
    """Pick display metadata for one running row.

    ``agent_sessions`` may contain separate rows for the same anchor under
    different backends. Prefer the row matching the live backend; fall back to the
    most recent row only when no backend match exists.
    """
    if not candidates:
        return None
    ordered = sorted(
        candidates,
        key=lambda row: (row.get("last_active_at") or "", row.get("id") or ""),
        reverse=True,
    )
    backend = str(r.get("backend") or "").strip()
    if backend:
        for row in ordered:
            if str(row.get("agent_backend") or "").strip() == backend:
                return row
    return ordered[0]


def _apply_session_meta(r: dict[str, Any], meta: dict[str, Any]) -> None:
    """Fold one ``agent_sessions``⟕``scopes`` row into a running-agent row.

    Pure (no I/O) so it can be unit-tested without a DB.
    """
    from storage.agent_session_rows import session_openable_in_chat

    scope_id = meta.get("scope_id")
    # Canonical scopes columns win; fall back to splitting scope_id when the
    # scope row is missing (FK is nullable / SET NULL).
    split_platform, split_scope_type = _split_scope_id(scope_id)
    platform = meta.get("scope_platform") or split_platform
    r["session_id"] = meta.get("id")
    r["title"] = meta.get("title")
    r["platform"] = platform
    r["scope_id"] = scope_id
    r["scope_type"] = meta.get("scope_scope_type") or split_scope_type
    r["scope_display_name"] = meta.get("scope_display_name")
    r["visibility"] = meta.get("visibility") or "foreground"
    r["agent_name"] = meta.get("agent_name")
    if not r.get("workdir"):
        r["workdir"] = meta.get("workdir")
    # Run lineage owns precise trigger provenance; this live-process view only
    # distinguishes whether a persisted Session exists.
    r["trigger_source"] = r.get("trigger_source") or "human"
    r["openable_in_chat"] = session_openable_in_chat(
        session_id=meta.get("id"), scope_native_type=meta.get("scope_native_type")
    )


async def _end_orphan_pid(pid: int) -> dict[str, Any]:
    """SIGTERM→SIGKILL a leaked Claude process, but ONLY after re-verifying it is
    an avibe-owned, still-alive, identity-matching registry entry — so a bogus or
    reused pid from the client can never make us kill an unrelated process."""
    try:
        from modules.agents.claude_process_reaper import (
            AVIBE_CLAUDE_SESSION_OWNER,
            _build_children_map,
            _descendant_pids,
            _load_owned_process_registry,
            _parse_process_table,
            _process_table,
            _reap_pid_set,
            recorded_process_mismatch,
        )
    except Exception:  # noqa: BLE001
        return {"ok": False, "error": "reaper_unavailable"}
    registry = list(_load_owned_process_registry())
    record = None
    for r in registry:
        if getattr(r, "pid", None) == pid and getattr(r, "owner", None) == AVIBE_CLAUDE_SESSION_OWNER:
            record = r
            break
    if record is None:
        return {"ok": False, "error": "not_an_owned_process", "pid": pid}
    # FAIL CLOSED: refuse to kill unless the record provably names this live
    # process, by the verdict Running's orphan list applies, and say why not.
    mismatch = recorded_process_mismatch(record)
    if mismatch is not None:
        return {"ok": False, "error": mismatch, "pid": pid}
    # NOTE: a microscopic TOCTOU remains between this check and the signal (the pid
    # could exit + be reused in the gap); it's inherent to pid-based signaling and
    # negligible vs. the registration→kill window the start-time match already covers.
    #
    # Reap the orphan root TOGETHER WITH its descendants (e.g. node helper
    # processes), mirroring the background orphan sweep — otherwise killing only
    # the registered root makes the Running tab row disappear while surviving
    # children leak with no registry root a later kill could target. Apply the
    # SAME safety subtractions as the sweep so we never signal the avibe service
    # (or its tree) or a process owned by a DIFFERENT registered session. The
    # blocking process-table read is offloaded so we don't stall the controller
    # loop. If it fails, fall back to the verified root pid alone.
    target_pids = {pid}
    try:
        loop = asyncio.get_running_loop()
        rows = _parse_process_table(await loop.run_in_executor(None, _process_table))
        children = _build_children_map(rows)
        target_pids |= _descendant_pids(rows, pid, children)
        # Never reap the avibe service itself or anything under it.
        service_pid = os.getpid()
        target_pids -= {service_pid} | _descendant_pids(rows, service_pid, children)
        # Never reap a pid owned by a DIFFERENT registry entry (or its descendants):
        # only this verified orphan root + its own helpers are in scope.
        for other in registry:
            other_pid = getattr(other, "pid", None)
            if isinstance(other_pid, int) and other_pid > 0 and other_pid != pid:
                target_pids.discard(other_pid)
                target_pids -= _descendant_pids(rows, other_pid, children)
        # The verified root is always in scope regardless of the subtractions above.
        target_pids.add(pid)
    except Exception:  # noqa: BLE001
        logger.debug("end: orphan descendant expansion failed for %s", pid, exc_info=True)
        target_pids = {pid}
    killed = await _reap_pid_set(target_pids, terminate_timeout=2.0, logger=logger)
    return {"ok": killed > 0, "action": "killed_process", "pid": pid, "reaped_pids": sorted(target_pids)}


def _find_claude_composite_for_base(session_handler: Any, base_session_id: Optional[str]) -> Optional[str]:
    if not base_session_id:
        return None
    sessions = getattr(session_handler, "claude_sessions", {}) or {}
    for composite_key, client in _safe_items(sessions):
        client_base = getattr(client, "_vibe_runtime_base_session_id", None) or _base_from_composite(composite_key)
        if client_base == base_session_id:
            return composite_key
    return None


def _claude_pid_for(
    controller: "Controller", composite_key: Optional[str], base_session_id: Optional[str]
) -> Optional[int]:
    """Resolve the OS pid of a live Claude session (by composite key, else base), or
    ``None``. Used to reap the lingering CLI subprocess after the canonical stop
    disconnects the client — the pid is unresolvable once the client is gone."""
    session_handler = getattr(controller, "session_handler", None)
    if session_handler is None:
        return None
    ck = composite_key or _find_claude_composite_for_base(session_handler, base_session_id)
    sessions = getattr(session_handler, "claude_sessions", {}) or {}
    client = sessions.get(ck) if ck else None
    if client is None:
        return None
    try:
        from modules.agents.claude_process_reaper import get_claude_client_pid

        return get_claude_client_pid(client)
    except Exception:  # noqa: BLE001
        return None


async def _end_claude(controller: "Controller", composite_key: Optional[str], base_session_id: Optional[str]) -> dict[str, Any]:
    session_handler = getattr(controller, "session_handler", None)
    if session_handler is None:
        return {"ok": False, "error": "session_handler_unavailable"}
    ck = composite_key or _find_claude_composite_for_base(session_handler, base_session_id)
    sessions = getattr(session_handler, "claude_sessions", {}) or {}
    client = sessions.get(ck) if ck else None
    if client is None:
        return {"ok": False, "error": "session_not_live"}
    # Capture the OS pid BEFORE teardown — once the client disconnects its
    # transport is gone and the pid is no longer resolvable.
    pid: Optional[int] = None
    try:
        from modules.agents.claude_process_reaper import get_claude_client_pid

        pid = get_claude_client_pid(client)
    except Exception:  # noqa: BLE001
        pid = None
    agent = _get_agent(controller, "claude")
    end_runtime_session = getattr(agent, "end_runtime_session", None)
    try:
        if callable(end_runtime_session):
            ended = await end_runtime_session(ck)
            if ended is False:
                return {"ok": False, "error": "session_not_live"}
        else:
            # Compatibility for teardown while the Claude adapter is not registered.
            try:
                if hasattr(client, "interrupt"):
                    await client.interrupt()
            except Exception:  # noqa: BLE001
                logger.debug("end: claude interrupt failed for %s", ck, exc_info=True)
            await session_handler.cleanup_session(ck, expected_client=client, reason="running_agent_end")
    except Exception as exc:  # noqa: BLE001
        logger.warning("end: claude cleanup_session failed for %s: %s", ck, exc)
        return {"ok": False, "error": "cleanup_failed", "detail": str(exc)}
    # ``disconnect`` only closes the SDK transport; the Claude CLI subprocess can
    # linger (becoming an orphan the reaper would only collect on a later sweep),
    # so "End" wouldn't actually free the process. Reap it promptly if still alive.
    process_killed = False
    if isinstance(pid, int):
        try:
            from modules.agents.claude_process_reaper import _reap_pid_set

            process_killed = (await _reap_pid_set({pid}, terminate_timeout=2.0, logger=logger)) > 0
        except Exception:  # noqa: BLE001
            logger.debug("end: claude pid reap failed for %s", pid, exc_info=True)
    return {"ok": True, "action": "ended", "backend": "claude", "pid": pid, "process_killed": process_killed}


async def _end_codex(controller: "Controller", base_session_id: Optional[str]) -> dict[str, Any]:
    if not base_session_id:
        return {"ok": False, "error": "base_session_id_required"}
    agent = _get_agent(controller, "codex")
    if agent is None:
        return {"ok": False, "error": "codex_unavailable"}
    end_session = getattr(agent, "end_session", None)
    if not callable(end_session):
        return {"ok": False, "error": "codex_registries_unavailable"}
    # The adapter owns End: it serializes it with the Session's turns, releases
    # the Session's thread on an app-server other Sessions still use, or stops
    # the directory's app-servers once this was their last user, and clears the
    # Session only after that succeeded.
    try:
        ended = await end_session(base_session_id)
    except Exception as exc:  # noqa: BLE001
        released = getattr(exc, "reason", None) == "codex_thread_release_unavailable"
        logger.warning("end: codex teardown failed for %s", base_session_id, exc_info=True)
        return {
            "ok": False,
            "error": "thread_release_failed" if released else "transport_retire_failed",
            "detail": str(exc),
        }
    # ``interrupted`` is False when there was no active turn to stop (idle/stale):
    # the session state is still cleared, but the caller can tell nothing was
    # actively interrupted.
    return {
        "ok": True,
        "action": "ended",
        "backend": "codex",
        "interrupted": bool(ended.get("interrupted")),
        "process_killed": bool(ended.get("process_killed")),
    }


async def _end_antigravity(controller: "Controller", base_session_id: Optional[str]) -> dict[str, Any]:
    if not base_session_id:
        return {"ok": False, "error": "base_session_id_required"}
    agent = _get_agent(controller, "antigravity")
    if agent is None:
        return {"ok": False, "error": "antigravity_unavailable"}
    end_session = getattr(agent, "end_session", None)
    if not callable(end_session):
        return {"ok": False, "error": "antigravity_registries_unavailable"}
    try:
        ended = await end_session(base_session_id)
    except Exception as exc:  # noqa: BLE001
        logger.warning("end: antigravity teardown failed for %s", base_session_id, exc_info=True)
        return {
            "ok": False,
            "error": "transport_retire_failed",
            "detail": str(exc),
        }
    return {
        "ok": True,
        "action": "ended",
        "backend": "antigravity",
        "interrupted": bool(ended.get("interrupted")),
        "process_killed": bool(ended.get("process_killed")),
    }


async def _end_opencode(controller: "Controller", base_session_id: Optional[str], *, require_abort: bool = False) -> dict[str, Any]:
    if not base_session_id:
        return {"ok": False, "error": "base_session_id_required"}
    agent = _get_agent(controller, "opencode")
    if agent is None:
        return {"ok": False, "error": "opencode_unavailable"}
    active_requests = getattr(agent, "_active_requests", {}) or {}
    task = active_requests.get(base_session_id)
    session_mgr = getattr(agent, "_session_manager", None)
    get_req = getattr(session_mgr, "get_request_session", None)
    req_info = get_req(base_session_id) if callable(get_req) else None
    if task is not None and not task.done():
        # Active End has already gone through the canonical stop path. Finish
        # interrupting its native poll, but do not retire a shared server here.
        aborted = False
        try:
            # Only the generation running this native turn can abort it.
            bound = getattr(agent, "_bound_generation", None)
            server = bound(base_session_id) if callable(bound) else None
            if req_info and server is not None:
                aborted = await server.abort_session(req_info[0], req_info[1])
        except Exception:  # noqa: BLE001
            logger.debug("end: opencode remote abort failed for %s", base_session_id, exc_info=True)
        task.cancel()
        # Ending the local poll does not prove a shared server stopped the work.
        if require_abort and not aborted:
            return {"ok": False, "error": "stop_failed", "backend": "opencode"}
        return {"ok": True, "action": "ended", "backend": "opencode", "process_killed": False}

    retire_req = getattr(session_mgr, "retire_request_session", None)
    if callable(retire_req):
        retire_req(base_session_id)
    else:
        pop_req = getattr(session_mgr, "pop_request_session", None)
        if callable(pop_req):
            pop_req(base_session_id)
    getattr(agent, "_session_last_activity", {}).pop(base_session_id, None)
    list_all = getattr(session_mgr, "list_all", None)
    if not callable(list_all) or list_all():
        return {"ok": True, "action": "ended", "backend": "opencode", "process_killed": False}
    if any(not request.done() for request in active_requests.values()):
        return {"ok": True, "action": "ended", "backend": "opencode", "process_killed": False}

    # The serve process is shared across Sessions. Retiring the current
    # generation stops it now when idle; work bound to any generation keeps
    # that process until the work drains.
    retire = getattr(agent, "retire_current_generation", None)
    if not callable(retire):
        return {"ok": True, "action": "ended", "backend": "opencode", "process_killed": False}
    try:
        outcome = await retire()
    except Exception as exc:  # noqa: BLE001
        logger.warning("end: opencode idle server retirement failed for %s: %s", base_session_id, exc)
        return {"ok": False, "error": "runtime_retirement_failed", "detail": str(exc)}
    outcome = getattr(outcome, "value", outcome)
    if outcome == "failed":
        # The stop ran and the process survived; its record stays for a retry.
        return {"ok": False, "error": "runtime_retirement_failed", "detail": "OpenCode server did not exit"}
    # "draining": a lease or other work still binds the process, which stops
    # once that drains. Only a confirmed stop reports a killed process.
    return {"ok": True, "action": "ended", "backend": "opencode", "process_killed": outcome == "stopped"}


def _adapter_session_id(
    controller: "Controller", backend: Optional[str], base: Optional[str], composite_key: Optional[str],
) -> Optional[str]:
    """Resolve the current Session from the exact runtime, never a base prefix."""
    if backend == "codex" and base:
        return _codex_session_id(getattr(_get_agent(controller, backend), "_session_mgr", None), base)
    if backend == "claude":
        sessions = getattr(controller, "claude_sessions", {}) or {}
        for key, client in _safe_items(sessions):
            runtime_base = getattr(client, "_vibe_runtime_base_session_id", None) or _base_from_composite(key)
            if (not composite_key or key == composite_key) and runtime_base == base:
                return getattr(client, "_vibe_agent_session_id", None) or None
    if backend == "antigravity":
        sessions = getattr(_get_agent(controller, backend), "_sessions", {}) or {}
        for key, session in _safe_items(sessions):
            if (not composite_key or key == composite_key) and session.base_session_id == base:
                return _antigravity_session_id(session)
    return None


async def _settle_workbench_turn(
    controller: "Controller",
    session_id: Optional[str],
    *,
    backend: Optional[str] = None,
    base_session_id: Optional[str] = None,
) -> Optional[dict[str, Any]]:
    """If a Workbench/chat turn still owns this End/Stop row, stop it through
    ``SessionTurnManager.cancel`` so the turn FSM settles: it interrupts the
    backend, emits the terminal result, AND cancels the ``dispatch_turn`` task the
    Chat page is awaiting. Ownership is either the in-memory task or a leftover
    durable Turn after that task is gone, and both still follow last-only
    identity. Skipping this (and only doing the backend teardown below) would
    leave the chat session stuck "running".

    Returns a success/failure result when the Workbench manager owned the turn;
    returns ``None`` for IM/agent-run turns and when there is no matching owner.
    """
    if not session_id:
        return None
    manager = getattr(controller, "session_turns", None)
    if manager is None or not getattr(manager, "cancel", None):
        return None
    if not _workbench_turn_matches_row(controller, session_id, backend, base_session_id):
        return None
    try:
        # A busy writer can leave an earlier Stop inside the signal lock,
        # before there is any durable control for cancel() to join.
        if signals := getattr(manager, "_signaling_stops", None):
            owner = await asyncio.to_thread(_load_durable_owner, manager, session_id)
            if hasattr(manager, "end_lost_its_hold") and manager.end_lost_its_hold(session_id):
                return {"ok": False, "error": "stop_failed"}
            if owner and owner["id"] in signals:
                return {"ok": True, "action": "stopped", "unconfirmed": owner["id"]}
        result = await manager.cancel(session_id, person_stop=True)
        # Only the held graph path can safely stop a residual adapter after
        # its Turn finished during cancellation.
        if isinstance(result, dict) and (result.get("successor_running") is False or result.get("code") == "not_in_flight"):
            hold = getattr(manager, "_end_queue_holders", {}).get(session_id)
            if hold and asyncio.current_task() in hold.tasks:
                return None
        if isinstance(result, dict) and (result.get("ok") or result.get("code") == "stop_unknown"
                                         or result.get("reason") == "refused"):
            # Teardown and evidence are separate. Free the runtime even when
            # an earlier interrupt still has no answer.
            if not result.get("ok") or (result.get("status") == "cancel_requested" and not result.get("interrupt_accepted")):
                owner = await asyncio.to_thread(_load_durable_owner, manager, session_id)
                if owner and owner.get("control_receipt_outcome") != "accepted":
                    return {"ok": True, "action": "stopped", "backend": result.get("backend"), "unconfirmed": owner["id"]}
            return {
                "ok": True,
                "action": "stopped",
                "turn_settled": True,
                "stop_status": result.get("status"),
                "backend": result.get("backend"),
            }
        return {
            "ok": False,
            "error": (result or {}).get("code") or "stop_failed",
            "turn_settled": False,
            "detail": result,
        }
    except _OwnerReadFailed:
        return {"ok": False, "error": "stop_failed", "unconfirmed": True}
    except Exception:  # noqa: BLE001
        logger.debug("end: workbench turn cancel failed for %s", session_id, exc_info=True)
        return {"ok": False, "error": "stop_failed", "turn_settled": False}


def _workdir_from_composite(composite_key: Optional[str]) -> Optional[str]:
    if not composite_key:
        return None
    _base, sep, workdir = composite_key.rpartition(":")
    return workdir if sep and workdir else None


def _live_workdir_for_backend(
    controller: "Controller",
    backend: Optional[str],
    base_session_id: Optional[str],
    composite_key: Optional[str],
) -> Optional[str]:
    workdir = _workdir_from_composite(composite_key)
    if workdir or not base_session_id:
        return workdir
    if backend == "codex":
        agent = _get_agent(controller, "codex")
        session_mgr = getattr(agent, "_session_mgr", None)
        get_cwd = getattr(session_mgr, "get_cwd", None)
        if callable(get_cwd):
            try:
                return get_cwd(base_session_id)
            except Exception:  # noqa: BLE001
                logger.debug("end: failed to resolve codex cwd for %s", base_session_id, exc_info=True)
    elif backend == "opencode":
        agent = _get_agent(controller, "opencode")
        session_mgr = getattr(agent, "_session_manager", None)
        get_req = getattr(session_mgr, "get_request_session", None)
        if callable(get_req):
            try:
                req_info = get_req(base_session_id)
            except Exception:  # noqa: BLE001
                req_info = None
            if req_info and len(req_info) >= 2:
                return req_info[1]
    elif backend == "antigravity":
        agent = _get_agent(controller, "antigravity")
        sessions = getattr(agent, "_sessions", {}) or {}
        for _key, session in _safe_items(sessions):
            if session.base_session_id == base_session_id and session.workdir:
                return session.workdir
    return None


def _effective_base_session_id(base_session_id: Optional[str], composite_key: Optional[str]) -> Optional[str]:
    return base_session_id or (_base_from_composite(composite_key) if composite_key else None)


def _resolve_session_key_context(
    controller: "Controller",
    target: Any,
) -> dict[str, Any]:
    platform = target.session_key.platform
    channel_id = target.session_key.scope_id
    user_id = "scheduled"
    if target.session_key.is_dm:
        user_id = target.session_key.scope_id
        try:
            settings_managers = getattr(controller, "platform_settings_managers", {}) or {}
            settings_manager = settings_managers.get(platform)
            store = settings_manager.get_store() if settings_manager is not None else None
            bound_user = store.get_user(target.session_key.scope_id, platform=platform) if store is not None else None
        except Exception:  # noqa: BLE001
            bound_user = None
        dm_chat_id = str(getattr(bound_user, "dm_chat_id", "") or "").strip()
        if dm_chat_id:
            channel_id = dm_chat_id
    return {"user_id": user_id, "channel_id": channel_id}


def _build_session_row_stop_context(
    controller: "Controller",
    *,
    backend: Optional[str],
    session_id: Optional[str],
    composite_key: Optional[str],
    base_session_id: Optional[str],
) -> Any:
    """Build a stop context from the agent_sessions row's real scope.

    Running-tab End for a private ``vibe agent run`` targets an agent_sessions
    row whose scope is a placeholder primary-platform channel, not a Workbench
    ``avibe`` session. The Workbench context builder would produce
    ``avibe::<session_id>``, which can stop the backend when backend ids are
    patched in, but cannot find the dispatch sink registered under the original
    scope key. Rebuild the same scope context that ``_execute_agent_run`` used so
    ``controller._get_turn_sink_key`` resolves to the live sink — including the
    row's ``thread_id``, which that key is scoped by.
    """
    if not session_id:
        return None
    try:
        from core.scheduled_tasks import resolve_session_id_target
        from modules.im import MessageContext
    except Exception:  # noqa: BLE001
        return None
    try:
        target = resolve_session_id_target(session_id)
    except Exception:  # noqa: BLE001
        logger.debug("end: failed to resolve stop session target for %s", session_id, exc_info=True)
        return None
    scope_context = _resolve_session_key_context(controller, target)
    platform = target.session_key.platform
    payload = {
        "platform": platform,
        "is_dm": target.session_key.is_dm,
        "turn_source": "scheduled",
        "agent_session_id": session_id,
        "session_key_external": target.session_key.to_key(),
        "delivery_key_external": target.session_key.to_key(),
        "delivery_scope_session_key": target.session_key.session_scope,
        "suppress_delivery": bool(target.suppress_delivery),
        "agent_session_target": {
            "id": target.session_id,
            "agent_id": target.agent_id,
            "agent_name": target.agent_name,
            "agent_backend": target.agent_backend or backend,
            "agent_variant": target.agent_variant,
            "model": target.model,
            "reasoning_effort": target.reasoning_effort,
            "native_session_id": target.native_session_id,
            "workdir": target.workdir,
            "session_anchor": target.session_anchor or base_session_id,
            "metadata": target.metadata or {},
            "suppress_delivery": bool(target.suppress_delivery),
        },
    }
    return MessageContext(
        user_id=scope_context["user_id"],
        channel_id=scope_context["channel_id"],
        platform=platform,
        thread_id=target.session_key.thread_id,
        platform_specific=payload,
    )


def _build_stop_context(
    controller: "Controller",
    *,
    backend: Optional[str],
    session_id: Optional[str],
    composite_key: Optional[str],
    base_session_id: Optional[str],
) -> Any:
    manager = getattr(controller, "session_turns", None)
    build_context = getattr(manager, "_build_context", None)
    context = _build_session_row_stop_context(
        controller,
        backend=backend,
        session_id=session_id,
        composite_key=composite_key,
        base_session_id=base_session_id,
    )
    if context is None and session_id and callable(build_context):
        try:
            workbench_context = build_context(session_id)
            if workbench_context is not None:
                spec = getattr(workbench_context, "platform_specific", None) or {}
                if spec.get("workbench_session_id") == session_id and getattr(workbench_context, "platform", None) == "avibe":
                    context = workbench_context
        except Exception:  # noqa: BLE001
            logger.debug("end: failed to rebuild stop context for %s", session_id, exc_info=True)
    if context is None:
        try:
            from modules.im import MessageContext
        except Exception:  # noqa: BLE001
            return None
        channel_id = session_id or base_session_id or composite_key or "running-agent"
        context = MessageContext(user_id="workbench", channel_id=str(channel_id), platform="avibe")
    if getattr(context, "platform_specific", None) is None:
        context.platform_specific = {}
    payload = context.platform_specific
    payload["suppress_stop_no_active_notice"] = True
    effective_base_session_id = _effective_base_session_id(base_session_id, composite_key)
    if effective_base_session_id:
        payload["backend_base_session_id"] = effective_base_session_id
    if composite_key:
        payload["backend_composite_session_id"] = composite_key
    target = payload.get("agent_session_target")
    if not isinstance(target, dict):
        target = {}
        payload["agent_session_target"] = target
    if session_id and not target.get("id"):
        target["id"] = session_id
    if backend and not target.get("agent_backend"):
        target["agent_backend"] = backend
    if effective_base_session_id and not target.get("session_anchor"):
        target["session_anchor"] = effective_base_session_id
    workdir = _live_workdir_for_backend(controller, backend, effective_base_session_id, composite_key)
    if workdir and not target.get("workdir"):
        target["workdir"] = workdir
    return context


async def _stop_active_agent(
    controller: "Controller",
    *,
    backend: Optional[str],
    session_id: Optional[str],
    composite_key: Optional[str],
    base_session_id: Optional[str],
) -> dict[str, Any]:
    settled = await _settle_workbench_turn(
        controller,
        session_id,
        backend=backend,
        base_session_id=base_session_id,
    )
    if settled is not None:
        if settled.get("backend") is None and backend:
            settled["backend"] = backend
        return settled

    manager = getattr(controller, "session_turns", None) if session_id else None
    hold = getattr(manager, "_end_queue_holders", {}).get(session_id)
    with manager.defer_room_during_stop(session_id) if manager is not None else nullcontext():
        # A busy retirement writer must not hold up the runtime interrupt.
        result = await _stop_runtime_agent(
            controller, backend=backend, session_id=session_id, composite_key=composite_key, base_session_id=base_session_id,
        )
        if manager is None:
            return result
        # The adapter can outlive its Turn. Retire only a queued wait here:
        # manager.cancel could interrupt a different runtime under this Session.
        from storage import quota_continuations
        from storage.quota_callers import PERSON

        try:
            await asyncio.to_thread(
                quota_continuations.cancel_queued, manager._sqlite_engine(), session_id,
                stopped_by=PERSON, matches=hold.allows_wait_retirement if hold else None,
            )
        except Exception:
            # The final check must rule out continuation before reporting success.
            logger.warning("end: queued continuation could not be retired")
    return result


async def _stop_runtime_agent(
    controller: "Controller",
    *,
    backend: Optional[str],
    session_id: Optional[str],
    composite_key: Optional[str],
    base_session_id: Optional[str],
) -> dict[str, Any]:
    """Interrupt only the clicked runtime, without canceling a Session owner."""
    handler = getattr(controller, "command_handler", None)
    handle_stop = getattr(handler, "handle_stop", None)
    if not callable(handle_stop):
        return {"ok": False, "error": "stop_unavailable"}
    context = _build_stop_context(
        controller,
        backend=backend,
        session_id=session_id,
        composite_key=composite_key,
        base_session_id=base_session_id,
    )
    if context is None:
        return {"ok": False, "error": "context_unavailable"}
    sink_binding = None
    bind_sink = getattr(controller, "bind_context_to_turn_sink", None)
    if callable(bind_sink):
        sink_binding = bind_sink(
            context,
            agent_session_id=session_id,
            backend_base_session_id=_effective_base_session_id(base_session_id, composite_key),
        )
    try:
        handled = bool(await handle_stop(context))
    except Exception:  # noqa: BLE001
        logger.debug("end: canonical stop failed for %s", base_session_id or session_id, exc_info=True)
        return {"ok": False, "error": "stop_failed"}
    if handled:
        settle_sink = getattr(controller, "settle_bound_turn_sink", None)
        fallback_settled = bool(settle_sink(sink_binding)) if callable(settle_sink) else False
        return {
            "ok": True,
            "action": "stopped",
            "backend": backend,
            "turn_settled": bool(sink_binding) or fallback_settled,
        }
    payload = getattr(context, "platform_specific", None) or {}
    return {"ok": False, "error": str(payload.get("stop_failure_reason") or "stop_failed")}


def _workbench_turn_matches_row(controller, session_id, backend, base_session_id) -> bool:
    manager = getattr(controller, "session_turns", None)
    if not session_id or manager is None:
        return False
    # A running task knows the actual subagent base. Never override a
    # conflicting live identity with the Session's (main runtime) anchor.
    entries = getattr(manager, "in_flight", None)
    entry = entries.get(session_id) if isinstance(entries, dict) else None
    task = getattr(entry, "task", None)
    if entry is not None and (task is None or not task.done()):
        return _inflight_turn_matches_row(
            controller, session_id=session_id, backend=backend, base_session_id=base_session_id
        )
    return _durable_owner_matches_row(manager, session_id, backend=backend, base_session_id=base_session_id)


def _inflight_turn_matches_row(
    controller: "Controller",
    *,
    session_id: str,
    backend: Optional[str],
    base_session_id: Optional[str],
) -> bool:
    """True when the Workbench turn in flight for ``session_id`` is THIS row's
    runtime (same backend / session anchor), so promoting the row to active and
    canceling that turn is correct.

    The in-flight turn's identity comes from the ``MessageContext`` it started
    under (``platform_specific.agent_session_target`` → ``agent_backend`` /
    ``session_anchor``; same source ``turn_state`` uses). We require a positive
    match on backend and/or anchor and NO conflict on either: a mismatch means a
    different turn is running under the same chat, and "no evidence" is treated as
    not-this-row (the backend-specific checks then decide), so we never cancel an
    unrelated turn.
    """
    manager = getattr(controller, "session_turns", None)
    in_flight = getattr(manager, "in_flight", None)
    if not isinstance(in_flight, dict):
        return False
    entry = in_flight.get(session_id)
    if entry is None:
        return False
    task = getattr(entry, "task", None)
    try:
        if task is not None and hasattr(task, "done") and task.done():
            return False
    except Exception:  # noqa: BLE001
        pass
    payload = getattr(getattr(entry, "context", None), "platform_specific", None) or {}
    target = payload.get("agent_session_target") if isinstance(payload, dict) else None
    target = target if isinstance(target, dict) else {}
    turn_backend = str(target.get("agent_backend") or "").strip()
    turn_anchor = str(payload.get("backend_base_session_id") or target.get("session_anchor") or "").strip()
    row_backend = str(backend or "").strip()
    row_base = str(base_session_id or "").strip()

    backend_conflict = bool(turn_backend and row_backend and turn_backend != row_backend)
    anchor_conflict = bool(turn_anchor and row_base and turn_anchor != row_base)
    if backend_conflict or anchor_conflict:
        return False
    backend_match = bool(turn_backend and turn_backend == row_backend)
    anchor_match = bool(turn_anchor and turn_anchor == row_base)
    return backend_match or anchor_match


class _OwnerReadFailed(Exception):
    """A runtime interrupt alone cannot confirm Stop when ownership is unknown."""


def _load_durable_owner(manager: Any, session_id: str) -> Optional[dict[str, Any]]:
    """Return the SQLite Turn owner for ``session_id``, if one is still active."""
    try:
        reader = getattr(manager, "_durable_schema_available", None)
        engine = getattr(manager, "_sqlite_engine", None)
        if not callable(reader) or not callable(engine) or not reader():
            return None
        from sqlalchemy import select

        from storage import message_deliveries as delivery_store
        from storage.models import agent_sessions

        with engine().connect() as conn:
            owner = delivery_store.active_turn(conn, session_id)
            if owner is None:
                return None
            delivery = delivery_store.get_delivery(conn, owner["initial_delivery_id"])
            route = delivery_store.delivery_admission_context(delivery or {}).get("message_handler_route")
            base = route.get("base_session_id") if isinstance(route, dict) else None
            if not base:
                session = conn.execute(
                    select(agent_sessions.c.session_anchor, agent_sessions.c.workdir).where(agent_sessions.c.id == session_id)
                ).mappings().first() or {}
                base = session.get("session_anchor")
                # Native starts can also record the exact composite identity
                # without an IM admission route. Remove only a known cwd suffix.
                runtime = owner.get("runtime_key") or ""
                cwd = session.get("workdir")
                if cwd and runtime.endswith(f":{cwd}"):
                    base = runtime.removesuffix(f":{cwd}")
            return {**owner, "session_anchor": base}
    except Exception as exc:
        raise _OwnerReadFailed from exc


def _durable_owner_matches_row(
    manager: Any,
    session_id: str,
    *,
    backend: Optional[str],
    base_session_id: Optional[str],
) -> bool:
    """True when the durable owner is THIS End/Stop row's runtime.

    Same last-only identity as ``_inflight_turn_matches_row``: a backend or
    session-anchor conflict is a different turn under the same chat.
    """

    owner = _load_durable_owner(manager, session_id)
    if owner is None:
        return False
    turn_backend = str(owner.get("backend") or "").strip()
    turn_anchor = str(owner.get("session_anchor") or "").strip()
    row_backend = str(backend or "").strip()
    row_base = str(base_session_id or "").strip()
    backend_conflict = bool(turn_backend and row_backend and turn_backend != row_backend)
    anchor_conflict = bool(turn_anchor and row_base and turn_anchor != row_base)
    if backend_conflict or anchor_conflict:
        return False
    backend_match = bool(turn_backend and turn_backend == row_backend)
    anchor_match = bool(turn_anchor and turn_anchor == row_base)
    return backend_match or anchor_match


def _resolve_live_state(
    controller: "Controller",
    *,
    backend: Optional[str],
    session_id: Optional[str],
    composite_key: Optional[str],
    base_session_id: Optional[str],
) -> Optional[str]:
    """Recompute a target's CURRENT ``active``/``idle`` state from live registries.

    The browser sends the ``state`` it last polled, but a row can flip
    idle→active (or active→idle) before the user clicks End. Trusting the stale
    value would route an active turn down the idle teardown — which interrupts
    the turn without releasing the Workbench/AgentService runtime gate or
    emitting the terminal result, leaving the chat stuck. Re-deriving the state
    here lets ``end_running_agent`` always pick the correct path.

    Returns ``"active"``/``"idle"``, or ``None`` when the live state can't be
    determined (caller then falls back to the client-supplied ``state``).
    """
    # A Workbench/chat turn in flight promotes the row to active — but ONLY when
    # that in-flight turn actually belongs to the clicked row. A chat session can
    # hold an idle row for one backend/base while a *different* turn (e.g. a new
    # Claude message after an idle Codex row) runs under the same ``session_id``;
    # promoting on ``session_id`` alone would make the active End cancel that
    # unrelated turn. So compare the in-flight turn's backend / session anchor to
    # the target before trusting it; on conflict or no positive identity match,
    # fall through to the backend-specific live checks below.
    if _workbench_turn_matches_row(controller, session_id, backend, base_session_id):
        return "active"

    if backend == "claude":
        active = getattr(controller, "claude_active_sessions", set()) or set()
        session_handler = getattr(controller, "session_handler", None)
        ck = composite_key or _find_claude_composite_for_base(session_handler, base_session_id)
        if ck is None:
            return None
        return "active" if ck in active else "idle"

    if backend == "codex":
        agent = _get_agent(controller, "codex")
        registry = getattr(agent, "_turn_registry", None)
        if registry is None or not base_session_id:
            return None
        try:
            if registry.get_active_turn(base_session_id):
                return "active"
            if hasattr(registry, "has_pending_turn_start") and registry.has_pending_turn_start(base_session_id):
                return "active"
        except Exception:  # noqa: BLE001
            logger.debug("end: codex live-state check failed for %s", base_session_id, exc_info=True)
            return None
        return "idle"

    if backend == "opencode":
        agent = _get_agent(controller, "opencode")
        active_requests = getattr(agent, "_active_requests", {}) or {}
        task = active_requests.get(base_session_id) if base_session_id else None
        if task is None:
            return "idle"
        try:
            return "idle" if bool(task.done()) else "active"
        except Exception:  # noqa: BLE001
            return "active"

    if backend == "antigravity":
        agent = _get_agent(controller, "antigravity")
        sessions = getattr(agent, "_sessions", {}) or {}
        matched = False
        for key, session in _safe_items(sessions):
            if (composite_key and key == composite_key) or (
                base_session_id and session.base_session_id == base_session_id
            ):
                turn = session.active_turn
                is_active = bool(turn is not None and not turn.settled)
                if is_active:
                    return "active"
                if not session.retired and session.client.is_alive:
                    matched = True
        return "idle" if matched else None

    return None


async def _quota_wait_remains(controller: "Controller", session_id: Optional[str]) -> bool:
    """Report whether an active, non-superseded Model Hub quota wait stays behind
    after an idle Disconnect and can still continue on its managed route."""
    if not session_id:
        return False
    manager = getattr(controller, "session_turns", None)
    can_continue = getattr(manager, "can_continue_after_stop", None)
    get_engine = getattr(manager, "_sqlite_engine", None)
    if manager is None or not callable(can_continue) or not callable(get_engine):
        return False
    from storage import quota_continuations as quota

    def _ending_still_live():
        with get_engine().connect() as conn:
            owner = quota.pending(conn, session_id)
            return owner if owner and quota.current_ending(conn, owner, for_notice=True) else None

    run_off_loop = getattr(manager, "_run_off_loop", None)
    try:
        if await can_continue(session_id) is not True:
            return False
        if callable(run_off_loop):
            live_ending = await run_off_loop(_ending_still_live)
        else:
            live_ending = await asyncio.to_thread(_ending_still_live)
        if not live_ending:
            return False
        wait = quota.native_wait(live_ending)
        if wait.get("native_channel") == "direct":
            return await quota.native_selection(controller, session_id, tuple(wait["original_route"]), "direct") is True
        return await quota.selected_route(controller, session_id) is not None
    except Exception:  # noqa: BLE001
        logger.warning("end: quota wait could not be verified after Disconnect")
        return False


async def _continuation_cleared(manager: Any, session_id: str) -> bool:
    """A wait can be accepted while the adapter is tearing down its runtime."""
    try:
        return await manager.can_continue_after_stop(session_id) is False
    except Exception:
        logger.warning("end: continuation could not be verified after Stop")
        return False


async def _turn_over(manager: Any, session_id: str, turn_id: str) -> bool:
    """A freed runtime settles its Turn a moment later, through its own receiver."""
    async def check() -> bool:
        while True:
            owner = await asyncio.to_thread(_load_durable_owner, manager, session_id)
            if owner is None or owner["id"] != turn_id or owner.get("control_receipt_outcome") == "accepted":
                return True
            await asyncio.sleep(0.1)

    try:
        return await asyncio.wait_for(check(), 2.0)
    except (_OwnerReadFailed, asyncio.TimeoutError):
        return False


async def _end_active_agent(
    controller: "Controller", *, backend: Optional[str], session_id: Optional[str], clicked_session_id: Optional[str],
    composite_key: Optional[str], base_session_id: Optional[str], base: Optional[str], owner_unknown: bool,
) -> dict[str, Any]:
    """Stop the live work, then free its runtime. The caller holds the Session's queue."""
    # Capture the Claude OS pid BEFORE the stop disconnects the client — once
    # the SDK client is gone the pid is no longer resolvable.
    claude_pid = (
        _claude_pid_for(controller, composite_key, base_session_id) if backend == "claude" else None
    )
    claude_process = None
    if claude_pid is not None:
        from modules.agents.claude_process_reaper import get_claude_client_process

        handler = getattr(controller, "session_handler", None)
        key = composite_key or _find_claude_composite_for_base(handler, base_session_id)
        claude_process = get_claude_client_process((getattr(handler, "claude_sessions", None) or {}).get(key))
    # These adapters must release the Session even when Stop fails.
    end_session = None
    if backend == "codex":
        end_session = _end_codex
    elif backend == "antigravity":
        end_session = _end_antigravity

    manager = getattr(controller, "session_turns", None)
    if not owner_unknown:
        try:
            stop_result = await _stop_active_agent(
                controller, backend=backend, session_id=session_id, composite_key=composite_key,
                base_session_id=base,
            )
        except _OwnerReadFailed:
            owner_unknown = True
    if owner_unknown:
        # A failed owner read precedes any interrupt. Do not guess the
        # Turn, but still perform the ordinary adapter Stop exactly once.
        stop_result = await _stop_runtime_agent(
            controller, backend=backend, session_id=session_id, composite_key=composite_key, base_session_id=base,
        )
    unconfirmed = stop_result.pop("unconfirmed", None)
    stop_ok = bool(stop_result.get("ok"))
    claude_left_running = []
    if claude_process is not None:  # Before the hold is asked: no wait may stand between that and the signal.
        from modules.agents.claude_process_reaper import claude_commands

        claude_left_running = await claude_commands(claude_process)
    if session_id and hasattr(manager, "end_lost_its_hold") and manager.end_lost_its_hold(session_id):
        return {"ok": False, "error": "stop_failed"}
    # The canonical stop interrupts the turn (and releases its runtime gate via
    # the turn's own context — verified in Incus) but does NOT free the rest of
    # the runtime. Finish the teardown so the row clears instead of forcing a
    # second Disconnect.
    if end_session is not None:
        # A stale active row must still be clearable when its runtime died.
        # Freeing that runtime does not retire a durable continuation.
        teardown = await end_session(controller, base_session_id)
        if not isinstance(teardown, dict) or not teardown.get("ok"):
            return teardown if isinstance(teardown, dict) else stop_result
        if teardown.get("process_killed"):
            stop_result["process_killed"] = True
    elif backend == "opencode":
        teardown = await _end_opencode(controller, base_session_id, require_abort=bool(unconfirmed))
        if isinstance(teardown, dict) and not teardown.get("ok"):
            # Even a refused abort cancels the poll. Keep the hold through its settlement.
            if not unconfirmed:
                return teardown
            stop_ok, stop_result = False, teardown
        if isinstance(teardown, dict) and teardown.get("process_killed"):
            stop_result["process_killed"] = True
    elif backend == "claude" and isinstance(claude_pid, int):
        # The interrupt may have left its receiver running. Only mark that exact
        # client, synchronously after a signal succeeds and before the receiver runs.
        from modules.agents.claude_process_reaper import (
            _reap_pid_set,
            end_commands_of_killed_claude,
        )

        handler = getattr(controller, "session_handler", None)
        key = composite_key or _find_claude_composite_for_base(handler, base_session_id)
        client = (getattr(handler, "claude_sessions", None) or {}).get(key)
        process = get_claude_client_process(client)
        marked = False

        def mark_stop(pid: int) -> None:
            nonlocal marked
            if (getattr(process, "pid", None) == pid and getattr(process, "returncode", None) is None
                    and not getattr(client, "_vibe_intentional_teardown", False)):
                handler._mark_claude_teardown_intentional(key, client, stopped=True)
                marked = True

        try:
            if getattr(claude_process, "returncode", None) is None:  # Else its number may be somebody else's.
                await _reap_pid_set({claude_pid}, terminate_timeout=2.0, logger=logger, on_signal=mark_stop)
            stop_result["process_killed"] = True
            # The reaper returns immediately after KILL, before the SDK observes exit.
            if marked and getattr(process, "returncode", None) is None:
                await asyncio.wait_for(process.wait(), 0.5)
        except Exception:  # noqa: BLE001
            logger.debug("end: claude reap after stop failed for %s", claude_pid, exc_info=True)
        finally:
            if marked and getattr(process, "returncode", None) is None:
                del client._vibe_intentional_teardown
            # Only now is it known whether Claude left by itself or had to be killed.
            await end_commands_of_killed_claude(claude_process, claude_left_running, logger=logger)
    # The receiver can settle the pressed Turn during this wait. Check for
    # a surviving continuation *after* that final await, including a new cut.
    if unconfirmed is True or (unconfirmed and not await _turn_over(manager, session_id, unconfirmed)):
        stop_result.pop("action", None)
        return {**stop_result, "ok": False, "error": "stop_failed"}
    if session_id and manager is not None:
        cleared = await _continuation_cleared(manager, session_id)
        if clicked_session_id and clicked_session_id != session_id:
            # A stale row never grants permission to cancel its old wait.
            clicked_cleared = await _continuation_cleared(manager, clicked_session_id)
            cleared = cleared and clicked_cleared
        if owner_unknown or not cleared:
            stop_result.pop("action", None)
            return {**stop_result, "ok": False, "error": "stop_failed"}
    if not stop_ok and end_session is None:
        return stop_result
    if not stop_ok:  # Only a successful stale-runtime teardown reaches here.
        result = {"ok": True, "action": "ended", "backend": backend}
        if stop_result.get("process_killed"):
            result["process_killed"] = True
        return result
    return stop_result


async def end_running_agent(
    controller: "Controller",
    *,
    backend: Optional[str] = None,
    state: Optional[str] = None,
    session_id: Optional[str] = None,
    composite_key: Optional[str] = None,
    base_session_id: Optional[str] = None,
    pid: Optional[int] = None,
) -> dict[str, Any]:
    """Terminate a running agent's LIVE runtime, dispatched by backend + state.

    - orphan → SIGTERM/SIGKILL the leaked (verified, avibe-owned) process.
    - claude → interrupt the turn + disconnect the SDK client + reap the subprocess.
    - codex  → interrupt the turn + clear the session mappings (+ stop the shared
      app-server when this was its last session).
    - opencode → abort an active run; retire the shared serve process when idle
      and no other session owns it.

    For an ACTIVE turn, the stop goes through the canonical per-backend stop path
    (Workbench turns via ``SessionTurnManager.cancel``; IM / agent-run turns via
    ``command_handler.handle_stop``) so the runtime gate / pending requests /
    terminal result are released, then the leftover runtime is freed (codex session
    + transport, opencode task, claude subprocess) so the row clears instead of
    forcing a second Disconnect.

    Runs on the controller event loop (mutates loop-owned registries / awaits
    backend coroutines). There is deliberately NO self-protection: ending the
    current session / avibe's own runtime is allowed by design.
    """
    if state == "orphan":
        if not isinstance(pid, int):
            return {"ok": False, "error": "pid_required_for_orphan"}
        return await _end_orphan_pid(pid)

    # Re-derive the live active/idle state server-side: the client's ``state`` is
    # from its last poll and may be stale (a row can flip idle→active before the
    # user clicks End). The recomputed value decides the teardown path so an
    # active turn never falls through to the idle path (which would skip the
    # canonical stop / gate + terminal-result release).
    base = _effective_base_session_id(base_session_id, composite_key)
    # Only the current Session is a Stop target. The clicked id also matters
    # when deciding whether the browser can safely report success.
    clicked_session_id = session_id
    session_id = _adapter_session_id(controller, backend, base, composite_key) or clicked_session_id
    owner_unknown = False
    try:
        live_state = _resolve_live_state(
            controller, backend=backend, session_id=session_id, composite_key=composite_key, base_session_id=base,
        )
    except _OwnerReadFailed:
        # Still use live adapter state: idle Disconnect and close-after must
        # free their runtimes even when the durable Turn cannot be read.
        owner_unknown = True
        live_state = _resolve_live_state(
            controller, backend=backend, session_id=None, composite_key=composite_key, base_session_id=base,
        )
    if live_state is not None:
        state = live_state

    async def end() -> dict[str, Any]:
        if state == "active":
            return await _end_active_agent(
                controller, backend=backend, session_id=session_id, clicked_session_id=clicked_session_id,
                composite_key=composite_key, base_session_id=base_session_id, base=base, owner_unknown=owner_unknown,
            )

        if backend == "claude":
            return await _end_claude(controller, composite_key, base_session_id)
        if backend == "codex":
            return await _end_codex(controller, base_session_id)
        if backend == "opencode":
            return await _end_opencode(controller, base_session_id)
        if backend == "antigravity":
            return await _end_antigravity(controller, base_session_id)
        if isinstance(pid, int):
            return await _end_orphan_pid(pid)
        return {"ok": False, "error": "unknown_target"}

    hold = getattr(getattr(controller, "session_turns", None), "hold_queue_during_end", None)
    if hold and session_id:
        result = await hold(session_id, end, active=state == "active", row=(backend, base, composite_key))
    else:
        result = await end()
    if (
        state != "active"
        and isinstance(result, dict)
        and result.get("ok")
        and result.get("action") == "ended"
        and await _quota_wait_remains(controller, clicked_session_id or session_id)
    ):
        return {**result, "quota_wait_remains": True}
    return result


HARNESS_OWNERSHIP_CANDIDATE_LIMIT = 101


def snapshot_running_agents(
    controller: "Controller",
    *,
    ownership_candidate_run_ids: Optional[list[str]] = None,
) -> dict[str, Any]:
    """Return a read-only snapshot of all currently-running agent instances.

    Shape::

        {
          "ok": True,
          "agents": [ { backend, state, base_session_id, platform, scope_type,
                        scope_display_name, title, workdir, pid, pid_shared,
                        native_session_id, model, elapsed_seconds, trigger_source,
                        session_id, agent_name, openable_in_chat }, ... ],
          "counts": { "total", "active", "idle", "orphan",
                      "by_backend": {claude, codex, opencode, vibey} },
        }

    One row per live SESSION (F1): a Codex pid shared by several sessions yields
    one row per session, each flagged ``pid_shared``.
    """
    # ``now`` is MONOTONIC: only valid against the controller's monotonic
    # activity baselines (claude/codex). The orphan path deliberately uses a
    # separate wall-clock baseline (``time.time()`` vs ``ps`` start time) — do
    # NOT feed this ``now`` into orphan elapsed math.
    now = time.monotonic()
    seen_native: dict[str, Optional[int]] = {}
    seen_pids: set[int] = set()
    rows: list[dict[str, Any]] = []
    rows.extend(_collect_claude(controller, now, seen_native, seen_pids))
    rows.extend(_collect_codex(controller))
    rows.extend(_collect_opencode(controller))
    rows.extend(_collect_vibey(controller))
    rows.extend(_collect_antigravity(controller, now))
    rows.extend(_collect_orphans(seen_native, seen_pids))

    _enrich_from_db(rows)

    # Single pass over rows for both the state tallies and the per-backend counts.
    states: dict[str, int] = {"active": 0, "idle": 0, "orphan": 0}
    by_backend: dict[str, int] = {}
    for r in rows:
        states[r["state"]] = states.get(r["state"], 0) + 1
        by_backend[r["backend"]] = by_backend.get(r["backend"], 0) + 1

    ownership_requested = ownership_candidate_run_ids is not None
    candidates = {
        str(run_id)
        for run_id in (ownership_candidate_run_ids or [])
        if str(run_id or "").strip()
    }
    ownership_available = not ownership_requested
    ownership_error = None if not ownership_requested else "ownership_provider_unavailable"
    owned_run_ids: list[str] = []
    scheduled_tasks = getattr(controller, "scheduled_task_service", None)
    ownership_provider = getattr(
        scheduled_tasks,
        "snapshot_owned_agent_run_ids",
        None,
    )
    if ownership_requested and callable(ownership_provider):
        try:
            owned_run_ids = sorted(
                str(run_id)
                for run_id in ownership_provider(candidates)
                if str(run_id or "").strip()
            )
            ownership_available = True
            ownership_error = None
        except Exception:
            logger.warning("running-agents ownership snapshot failed", exc_info=True)
            ownership_error = "ownership_probe_failed"

    return {
        "ok": True,
        "agents": rows,
        "owned_run_ids": owned_run_ids,
        "ownership_available": ownership_available,
        "ownership_error": ownership_error,
        "counts": {
            "total": len(rows),
            "active": states["active"],
            "idle": states["idle"],
            "orphan": states["orphan"],
            "by_backend": by_backend,
        },
    }
