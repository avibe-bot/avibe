"""Business API for Agent Skills — a thin shell over the ``askill`` CLI.

Wraps ``askill <cmd> --json`` (github.com/avibe-bot/askill, v0.1.13+) so the
Web UI can manage one global or project Skill installation shared by every
backend without owning install logic. The CLI is the source of truth; this
layer maps Avibe concepts onto askill's flags, runs the binary, and parses the
documented ``--json`` contract into plain dicts.

Layering (per ``docs/plans/workbench-dispatch-architecture.md`` §6, and the
build plan in ``docs/plans/workbench-skills-page.md``):

* Transport-agnostic and dependency-injected: the resolved ``askill`` binary
  path is passed in by the caller (``vibe.api`` resolves it via
  ``resolve_cli_path("askill")``), so ``core/`` never imports ``vibe/``.
* Functions return plain ``dict`` payloads (the askill envelope). Failures
  raise ``LookupError("askill_not_found")`` or ``SkillsError(code, message)``
  for the route layer to translate.

Scope-flag note: ``list`` distinguishes ``-g`` / ``-p`` / (all); but
``add`` / ``remove`` / ``check`` / ``update`` only take ``-g`` for global —
project scope is the default and is selected by running with ``cwd`` set to
the project folder.
"""

from __future__ import annotations

import asyncio
from collections import OrderedDict
import copy
from dataclasses import dataclass
import errno
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import threading
import time
from typing import Any, Optional, Sequence

from core.folder_health import FolderTimeout, folder_step, read_folder

logger = logging.getLogger(__name__)

DEFAULT_TIMEOUT = 30.0

# avibe backend id <-> askill agent id. One map, used everywhere.
BACKEND_TO_AGENT: dict[str, str] = {
    "claude": "claude-code",
    "opencode": "opencode",
    "codex": "codex",
    "antigravity": "antigravity",
}
AGENT_TO_BACKEND: dict[str, str] = {agent: backend for backend, agent in BACKEND_TO_AGENT.items()}
_SKILL_RESOURCE_SCOPES = frozenset({"global", "project"})


class SkillsError(Exception):
    """A failure with a stable ``code`` the route layer maps to HTTP/i18n."""

    def __init__(self, code: str, message: str, *, details: Any = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details


class SkillAccessError(SkillsError):
    """Raised when a remote caller cannot use or manage a Skill resource."""

    def __init__(self) -> None:
        super().__init__("resource_access_forbidden", "Skill access is not permitted.")


def _subprocess_env(askill_path: str) -> dict[str, str]:
    """Env for the askill subprocess with the binary's own dir leading PATH.

    askill is a Node CLI (``#!/usr/bin/env node``); when ``resolve_cli_path``
    finds an npm/nvm install outside the service PATH, the shebang still needs
    ``node`` — which lives alongside the askill binary — to be resolvable, else
    every Skills action fails with no output. Mirrors
    ``vibe.api._command_env_for`` (kept local so ``core`` stays free of ``vibe``
    imports).
    """
    env = {**os.environ, "PATH": os.environ.get("PATH", "")}
    binary_dir = os.path.dirname(os.path.abspath(askill_path))
    if binary_dir:
        entries = [e for e in env["PATH"].split(os.pathsep) if e and e != binary_dir]
        env["PATH"] = os.pathsep.join([binary_dir, *entries])
    return env


_StatSig = tuple[int, int, int, int, int, int]
_SKILLS_LIST_CACHE_MAX_ENTRIES = 64
_SKILLS_CACHE_RACY_NS = 50_000_000  # 50 ms (> Linux 4–10 ms coarse timer ticks)
_SKILLS_CACHE_COARSE_RACY_NS = 2_000_000_000  # 2 s for 1-second-resolution filesystems


@dataclass(frozen=True)
class _SkillsListCacheEntry:
    fingerprint: Any
    payload: dict[str, Any]


_SKILLS_LIST_CACHE: OrderedDict[tuple[Any, ...], _SkillsListCacheEntry] = OrderedDict()
_SKILLS_LIST_CACHE_EPOCH = 0
_SKILLS_LIST_CACHE_LOCK = threading.Lock()


def _invalidate_skills_list_cache() -> None:
    global _SKILLS_LIST_CACHE_EPOCH
    with _SKILLS_LIST_CACHE_LOCK:
        _SKILLS_LIST_CACHE_EPOCH += 1
        _SKILLS_LIST_CACHE.clear()


def _stat_sig(path: Path, *, follow_symlinks: bool = True) -> _StatSig | None:
    try:
        st = os.stat(path) if follow_symlinks else os.lstat(path)
    except (ValueError, OSError):
        return None
    return (st.st_dev, st.st_ino, st.st_mode, st.st_size, st.st_mtime_ns, st.st_ctime_ns)


def _sig_is_cacheable(sig: _StatSig | None, snapshot_ns: int) -> bool:
    if sig is None:
        return True
    ctime_ns = sig[5]
    window_ns = (
        _SKILLS_CACHE_COARSE_RACY_NS
        if ctime_ns % 1_000_000_000 == 0
        else _SKILLS_CACHE_RACY_NS
    )
    return (snapshot_ns - ctime_ns) >= window_ns


def _skills_dir_tree_sig(
    skills_dir: Path,
    sigs_out: list[_StatSig],
) -> tuple[_StatSig | None, tuple[Any, ...]]:
    """Fingerprint a skills directory and each child skill entry (including SKILL.md).

    Used for both canonical ``.agents/skills`` directories and agent-specific /
    ``--copy`` skill directories (such as ``~/.claude/skills`` or ``$CODEX_HOME/skills``)
    so editing or deleting a copied/agent-local ``SKILL.md`` invalidates the cache
    even when the parent ``skills/`` directory's own mtime does not change.
    """
    dir_sig = _stat_sig(skills_dir)
    if dir_sig is None:
        return None, ()
    sigs_out.append(dir_sig)
    entries: list[tuple[str, _StatSig | None, _StatSig | None, _StatSig | None]] = []
    try:
        with os.scandir(skills_dir) as it:
            for entry in it:
                entry_path = Path(entry.path)
                lsig = _stat_sig(entry_path, follow_symlinks=False)
                ssig = _stat_sig(entry_path, follow_symlinks=True)
                md_sig = _stat_sig(entry_path / "SKILL.md", follow_symlinks=True)
                for sig in (lsig, ssig, md_sig):
                    if sig is not None:
                        sigs_out.append(sig)
                entries.append((entry.name, lsig, ssig, md_sig))
    except OSError:
        return dir_sig, ()
    entries.sort()
    return dir_sig, tuple(entries)


def _child_skills_tree_sigs(
    root: Path,
    *,
    dot_only: bool,
    skip_names: frozenset[str],
    sigs_out: list[_StatSig],
) -> tuple[tuple[str, tuple[_StatSig | None, tuple[Any, ...]]], ...]:
    found: list[tuple[str, tuple[_StatSig | None, tuple[Any, ...]]]] = []
    try:
        with os.scandir(root) as it:
            for entry in it:
                name = entry.name
                if name in skip_names:
                    continue
                if dot_only and not name.startswith("."):
                    continue
                try:
                    if not entry.is_dir(follow_symlinks=True):
                        continue
                except OSError:
                    continue
                skills_tree = _skills_dir_tree_sig(Path(entry.path) / "skills", sigs_out)
                if skills_tree[0] is not None:
                    found.append((name, skills_tree))
    except OSError:
        return ()
    found.sort()
    return tuple(found)


def _list_scope_from_args(args: list[str]) -> str | None:
    if args == ["list"]:
        return "all"
    if args == ["list", "-g"]:
        return "global"
    if args == ["list", "-p"]:
        return "project"
    return None


def _skills_list_cache_key_and_fingerprint(
    askill_path: str,
    args: list[str],
    cwd: Optional[str],
) -> tuple[tuple[Any, ...], Any, list[_StatSig]] | None:
    scope = _list_scope_from_args(args)
    if scope is None:
        return None
    effective_cwd: str | None = None
    if scope != "global":
        raw_cwd = cwd if cwd is not None else os.getcwd()
        effective_cwd = os.path.realpath(os.path.abspath(raw_cwd))

    env_key = (
        os.environ.get("HOME"),
        os.environ.get("USERPROFILE"),
        os.environ.get("XDG_CONFIG_HOME"),
        os.environ.get("CODEX_HOME"),
        os.environ.get("CLAUDE_CONFIG_DIR"),
        os.environ.get("OPENCODE_CONFIG_DIR"),
    )
    cache_key = (askill_path, tuple(args), effective_cwd, env_key)

    sigs: list[_StatSig] = []
    fp_parts: list[Any] = []
    bin_sig = _stat_sig(Path(askill_path))
    if bin_sig is not None:
        sigs.append(bin_sig)
    fp_parts.append(("bin", bin_sig))

    if scope in {"all", "global"}:
        home = Path(os.path.expanduser("~"))
        xdg = Path(os.environ.get("XDG_CONFIG_HOME") or (home / ".config"))
        agents_sig = _stat_sig(home / ".agents")
        lock_sig = _stat_sig(home / ".agents" / ".skill-lock.json")
        for sig in (agents_sig, lock_sig):
            if sig is not None:
                sigs.append(sig)
        canonical_sig = _skills_dir_tree_sig(home / ".agents" / "skills", sigs)
        agent_dirs_sig = _child_skills_tree_sigs(
            home,
            dot_only=True,
            skip_names=frozenset({".", "..", ".agents"}),
            sigs_out=sigs,
        )
        xdg_agent_dirs_sig = _child_skills_tree_sigs(
            xdg,
            dot_only=False,
            skip_names=frozenset({".", ".."}),
            sigs_out=sigs,
        )
        extra_skill_dirs = list(
            dict.fromkeys(
                [
                    home / ".gemini" / "antigravity" / "global_skills",
                    home / ".gemini" / "antigravity-cli" / "skills",
                    home / ".gemini" / "config" / "skills",
                    home / ".codeium" / "windsurf" / "skills",
                    xdg / "opencode" / "skills",
                    home / ".config" / "opencode" / "skills",
                    xdg / "goose" / "skills",
                    xdg / "agents" / "skills",
                    home / ".config" / "agents" / "skills",
                    xdg / "crush" / "skills",
                    home / ".config" / "crush" / "skills",
                    home / ".pi" / "agent" / "skills",
                    home / ".augment" / "rules",
                    *(
                        Path(raw) / "skills"
                        for env_var in ("CODEX_HOME", "CLAUDE_CONFIG_DIR", "OPENCODE_CONFIG_DIR")
                        if (raw := os.environ.get(env_var))
                    ),
                ]
            )
        )
        extra_sigs: list[tuple[str, tuple[_StatSig | None, tuple[Any, ...]]]] = []
        for extra_path in extra_skill_dirs:
            extra_sigs.append((str(extra_path), _skills_dir_tree_sig(extra_path, sigs)))

        detection_dirs = list(
            dict.fromkeys(
                [
                    home / ".gemini" / "antigravity",
                    home / ".codeium" / "windsurf",
                    xdg / "opencode",
                    home / ".config" / "opencode",
                    xdg / "goose",
                    xdg / "amp",
                    home / ".config" / "crush",
                    home / ".pi" / "agent",
                    home / ".kimi",
                    home / ".augment",
                    Path("/etc/codex"),
                    *(
                        Path(raw)
                        for env_var in ("CODEX_HOME", "CLAUDE_CONFIG_DIR", "OPENCODE_CONFIG_DIR")
                        if (raw := os.environ.get(env_var))
                    ),
                ]
            )
        )
        detection_sigs: list[tuple[str, _StatSig | None]] = []
        for det_dir in detection_dirs:
            sig = _stat_sig(det_dir)
            if sig is not None:
                sigs.append(sig)
            detection_sigs.append((str(det_dir), sig))

        fp_parts.append(
            (
                "global",
                agents_sig,
                lock_sig,
                canonical_sig,
                agent_dirs_sig,
                xdg_agent_dirs_sig,
                tuple(extra_sigs),
                tuple(detection_sigs),
            )
        )

    if scope in {"all", "project"} and effective_cwd is not None:
        proj = Path(effective_cwd)
        proj_agents_sig = _stat_sig(proj / ".agents")
        proj_lock_sig = _stat_sig(proj / "skills-lock.json")
        proj_dot_lock_sig = _stat_sig(proj / ".agents" / ".skill-lock.json")
        for sig in (proj_agents_sig, proj_lock_sig, proj_dot_lock_sig):
            if sig is not None:
                sigs.append(sig)
        proj_canonical_sig = _skills_dir_tree_sig(proj / ".agents" / "skills", sigs)
        proj_agent_dirs_sig = _child_skills_tree_sigs(
            proj,
            dot_only=True,
            skip_names=frozenset({".", "..", ".agents", ".git"}),
            sigs_out=sigs,
        )
        proj_extra_sigs = (
            ("skills", _skills_dir_tree_sig(proj / "skills", sigs)),
            (".augment/rules", _skills_dir_tree_sig(proj / ".augment" / "rules", sigs)),
        )
        fp_parts.append(
            (
                "project",
                proj_agents_sig,
                proj_lock_sig,
                proj_dot_lock_sig,
                proj_canonical_sig,
                proj_agent_dirs_sig,
                proj_extra_sigs,
            )
        )

    return cache_key, tuple(fp_parts), sigs


async def _list_fingerprint(askill_path, args, cwd):
    # This optional scan also follows links in unrelated home/config trees.
    # It must neither mark the Project silent nor prevent an uncached list.
    scan = _skills_list_cache_key_and_fingerprint
    try:
        return await read_folder(None, lambda: scan(askill_path, args, cwd), opaque_key=(scan, cwd or ""))
    except FolderTimeout:
        return None


async def _project_command(cmd, cwd, timeout, *, writes):
    """The supervisor changes directory in its child, never on the Web loop."""
    from core.command_runner import SupervisedCommandStartupError, run_supervised_command
    from core.process_isolation import DEFAULT_PROCESS_TERMINATE_TIMEOUT_SECONDS
    from core.watch_worker import WATCH_WORKER_ERROR_PREFIX, decode_watch_worker_spawn_errno

    # The supervisor signals the whole tree on timeout. Even the drain after
    # SIGKILL may stick on a volume, so bound our wait for that cleanup too.
    task = asyncio.create_task(run_supervised_command(
        command=cmd, cwd=cwd, timeout_seconds=timeout, label="askill", env=_subprocess_env(cmd[0]),
        hide_console=True,
    ))
    try:
        done, _ = await asyncio.wait([task], timeout=timeout + DEFAULT_PROCESS_TERMINATE_TIMEOUT_SECONDS + 2)
        result = task.result() if done else None
    except (SupervisedCommandStartupError, FileNotFoundError) as exc:
        # The supervisor itself failed, not necessarily the askill binary.
        raise SkillsError("askill_no_output", "askill produced no output") from exc
    finally:
        if not task.done():
            task.cancel()
            task.add_done_callback(lambda t: t.exception() if not t.cancelled() else None)
            await asyncio.sleep(0)  # Deliver cancellation to the supervisor before answering.
    if result is None or result.timed_out:
        # A command can also be waiting on the network. Require independent
        # evidence against the folder before naming it in the response.
        def probe():
            # While this probe is stuck, a repeat must not promise that the
            # command's last syscall changed nothing.
            if writes:
                folder_step(publish=True)
            return os.path.isdir(cwd)

        try:
            await read_folder(cwd, probe)
        except FolderTimeout as exc:
            exc.pending_write |= writes
            raise
        raise SkillsError('askill_timeout', f'askill timed out after {timeout:.0f}s')
    if not result.stdout and WATCH_WORKER_ERROR_PREFIX in result.stderr:
        # Never expose the supervisor protocol, including host paths. ENOENT
        # may be chdir racing a move, not a missing executable.
        if not await read_folder(cwd, lambda: os.path.isdir(cwd)):
            raise SkillsError("project_dir_missing", f"project folder not found: {cwd}")
        if decode_watch_worker_spawn_errno(result.stderr) == errno.ENOENT:
            raise LookupError("askill_not_found")
        raise SkillsError("askill_no_output", "askill produced no output")
    return result.stdout.encode(), result.stderr.encode()


async def _run_askill(
    askill_path: str,
    args: list[str],
    *,
    cwd: Optional[str] = None,
    timeout: float = DEFAULT_TIMEOUT,
) -> dict[str, Any]:
    """Run ``askill <args> --json`` and parse stdout as JSON.

    In ``--json`` mode askill emits a machine-readable envelope even on a
    non-zero exit, so we parse stdout regardless of the return code and let
    callers branch on ``data["ok"]`` / ``data["error"]``. Spawn, timeout, and
    parse failures raise (``LookupError`` for a missing binary, ``SkillsError``
    otherwise).
    """
    if not askill_path:
        raise LookupError("askill_not_found")
    if cwd is not None and not await read_folder(cwd, lambda: os.path.isdir(cwd)):
        # A deleted/moved project folder also makes create_subprocess_exec raise
        # FileNotFoundError; distinguish it from a missing askill binary so the
        # UI reports the actionable problem (the project path) not "not installed".
        raise SkillsError("project_dir_missing", f"project folder not found: {cwd}")

    use_list_cache = os.name == "posix" and _list_scope_from_args(args) is not None
    cache_key: tuple[Any, ...] | None = None
    fp_before: Any = None
    sigs_before: list[_StatSig] = []
    snapshot_ns = 0
    epoch_before = -1
    if use_list_cache:
        snapshot_ns = time.time_ns()
        computed = await _list_fingerprint(askill_path, args, cwd)
        if computed is not None:
            cache_key, fp_before, sigs_before = computed
            with _SKILLS_LIST_CACHE_LOCK:
                epoch_before = _SKILLS_LIST_CACHE_EPOCH
                cached = _SKILLS_LIST_CACHE.get(cache_key)
                if cached is not None and cached.fingerprint == fp_before:
                    _SKILLS_LIST_CACHE.move_to_end(cache_key)
                    return copy.deepcopy(cached.payload)

    is_mutation = bool(args and args[0] in {"add", "remove", "update"})
    cmd = [askill_path, *args, "--json"]
    try:
        if cwd is not None:
            preview = len(args) == 3 and args[0] == "add" and args[-1] == "--list"
            out, err = await _project_command(cmd, cwd, timeout, writes=is_mutation and not preview)
        else:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                env=_subprocess_env(askill_path),
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            try:
                out, err = await asyncio.wait_for(proc.communicate(), timeout=timeout)
            except asyncio.TimeoutError:
                proc.kill()
                await proc.communicate()
                logger.info("askill timed out after %ss: %s", timeout, " ".join(args))
                raise SkillsError("askill_timeout", f"askill timed out after {timeout:.0f}s")
    except FileNotFoundError as err:
        raise LookupError("askill_not_found") from err
    finally:
        if is_mutation:
            _invalidate_skills_list_cache()

    text = (out or b"").decode("utf-8", errors="replace").strip()
    if not text:
        detail = (err or b"").decode("utf-8", errors="replace").strip()
        logger.info("askill produced no stdout (%s): %s", " ".join(args), detail[:300])
        raise SkillsError("askill_no_output", detail or "askill produced no output")
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        logger.info("askill emitted non-JSON output (%s): %s", " ".join(args), text[:300])
        raise SkillsError("askill_bad_json", "could not parse askill output") from exc
    if not isinstance(data, dict):
        raise SkillsError("askill_bad_json", "askill output was not a JSON object")

    if (
        use_list_cache
        and cache_key is not None
        and data.get("ok") is True
        and all(_sig_is_cacheable(sig, snapshot_ns) for sig in sigs_before)
    ):
        computed_after = await _list_fingerprint(askill_path, args, cwd)
        if computed_after is not None and computed_after[1] == fp_before:
            entry = _SkillsListCacheEntry(fingerprint=fp_before, payload=copy.deepcopy(data))
            with _SKILLS_LIST_CACHE_LOCK:
                if _SKILLS_LIST_CACHE_EPOCH == epoch_before:
                    _SKILLS_LIST_CACHE[cache_key] = entry
                    _SKILLS_LIST_CACHE.move_to_end(cache_key)
                    while len(_SKILLS_LIST_CACHE) > _SKILLS_LIST_CACHE_MAX_ENTRIES:
                        _SKILLS_LIST_CACHE.popitem(last=False)
    return data


def _agent_flags(backends: Optional[list[str]]) -> list[str]:
    """Expand selected Vibe backends into a single variadic ``-a`` flag.

    askill parses ``-a, --agent <agents...>`` as one variadic option and each
    later ``-a`` *replaces* the previous values (``options.agent = values``), so
    multiple agents must share one flag — ``-a claude-code opencode`` — not
    repeated ``-a`` flags, or only the last agent would receive the operation.
    """
    agents: list[str] = []
    for backend in backends or []:
        agent = BACKEND_TO_AGENT.get(backend)
        if not agent:
            raise SkillsError("invalid_backend", f"unknown backend: {backend}")
        agents.append(agent)
    return ["-a", *agents] if agents else []


def _list_scope_flag(scope: str) -> list[str]:
    """Scope flags for ``list`` (supports -g / -p / all)."""
    if scope == "global":
        return ["-g"]
    if scope == "project":
        return ["-p"]
    if scope == "all":
        return []
    raise SkillsError("invalid_scope", f"unknown scope: {scope}")


def _target_scope_flag(scope: str) -> list[str]:
    """Scope flag for ``add`` / ``remove`` / ``check`` / ``update``.

    These commands only take ``-g`` for global; project scope is the default
    and is selected by running with ``cwd`` = the project folder (no flag).
    """
    if scope == "global":
        return ["-g"]
    if scope == "project":
        return []
    raise SkillsError("invalid_scope", f"unknown scope: {scope}")


def _cwd_for(scope: str, project_dir: Optional[str]) -> Optional[str]:
    # Project scope is selected by running in the project folder; refuse to fall
    # back to the server's own cwd when a project-scoped op arrives without one.
    if scope == "project" and not project_dir:
        raise SkillsError("project_required", "a project is required for project-scoped skills")
    return project_dir if scope != "global" else None


def resolve_resource_access_context(user_context: Any = None):
    """Resolve request context for Skill ACL checks."""

    from storage import resource_access_service

    return resource_access_service.resolve_resource_access_context(user_context)


def _normalize_skill_name(name: Any) -> str:
    normalized = re.sub(r"[^a-z0-9]+", "-", str(name or "").strip().lower()).strip("-")
    if not normalized:
        raise SkillsError("invalid_skill", "skill name is required")
    return normalized


def _backend_from_agent_ref(value: Any) -> str | None:
    candidates: list[Any]
    if isinstance(value, dict):
        candidates = [value.get("backend"), value.get("id"), value.get("name")]
    else:
        candidates = [value]
    for candidate in candidates:
        normalized = str(candidate or "").strip().lower()
        if normalized in BACKEND_TO_AGENT:
            return normalized
        if normalized in AGENT_TO_BACKEND:
            return AGENT_TO_BACKEND[normalized]
    return None


def _normalized_backends(backends: Optional[list[str]]) -> list[str]:
    result: list[str] = []
    for backend in backends or []:
        normalized = _backend_from_agent_ref(backend)
        if normalized is None:
            raise SkillsError("invalid_backend", f"unknown backend: {backend}")
        if normalized not in result:
            result.append(normalized)
    return result


def _normalize_project_id(project_id: Any) -> str:
    cleaned = str(project_id or "").strip()
    if (
        not cleaned
        or len(cleaned) > 64
        or any(ord(char) < 32 or ord(char) == 127 for char in cleaned)
        or not re.fullmatch(r"[A-Za-z0-9_-]+", cleaned)
    ):
        raise SkillsError("invalid_project_id", "project id is required")
    return cleaned


def _project_resource_segment(
    scope: str,
    project_dir: Optional[str],
    *,
    project_id: Optional[str] = None,
) -> str:
    if scope == "global":
        return "global"
    if scope != "project":
        raise SkillsError("invalid_scope", f"unknown scope: {scope}")
    if project_id:
        return f"project-{_normalize_project_id(project_id)}"
    if not project_dir:
        raise SkillsError("project_required", "a project is required for project-scoped skills")
    canonical_path = os.path.normcase(os.path.realpath(os.path.abspath(project_dir)))
    return f"project-{hashlib.sha256(canonical_path.encode('utf-8')).hexdigest()[:24]}"


def skill_resource_id(
    backend: str,
    *,
    scope: str,
    project_dir: Optional[str],
    project_id: Optional[str] = None,
    name: str,
) -> str:
    """Return the stable local ACL descriptor for one backend-specific Skill."""

    normalized_backend = _backend_from_agent_ref(backend)
    if normalized_backend is None:
        raise SkillsError("invalid_backend", f"unknown backend: {backend}")
    if scope not in _SKILL_RESOURCE_SCOPES:
        raise SkillsError("invalid_scope", f"unknown scope: {scope}")
    return ":".join(
        [
            normalized_backend,
            scope,
            _project_resource_segment(scope, project_dir, project_id=project_id),
            _normalize_skill_name(name),
        ]
    )


def get_skill_resource_metadata(resource_id: str) -> dict[str, str] | None:
    """Resolve the display name encoded by a validated Skill resource ID."""

    parts = str(resource_id or "").split(":")
    if len(parts) != 4:
        return None
    backend, scope, project_segment, name = parts
    if (
        _backend_from_agent_ref(backend) != backend
        or scope not in _SKILL_RESOURCE_SCOPES
        or not project_segment
    ):
        return None
    try:
        if _normalize_skill_name(name) != name:
            return None
    except SkillsError:
        return None
    return {"display_name": name}


def _skill_scope(skill: dict[str, Any], requested_scope: str) -> str | None:
    scope = str(skill.get("scope") or "").strip().lower()
    if scope in _SKILL_RESOURCE_SCOPES:
        return scope
    if requested_scope in _SKILL_RESOURCE_SCOPES:
        return requested_scope
    return None


def _skill_backend_entries(skill: dict[str, Any], selected_backends: Optional[list[str]]) -> list[tuple[str, int | None]]:
    raw_agents = skill.get("agents")
    if isinstance(raw_agents, list):
        result: list[tuple[str, int | None]] = []
        for index, agent in enumerate(raw_agents):
            backend = _backend_from_agent_ref(agent)
            if backend is not None:
                result.append((backend, index))
        if selected_backends:
            selected = set(_normalized_backends(selected_backends))
            result = [item for item in result if item[0] in selected]
        return result
    return [(backend, None) for backend in _normalized_backends(selected_backends)]


def _skill_resource_descriptors(
    skills: list[dict[str, Any]],
    *,
    requested_scope: str,
    project_dir: Optional[str],
    project_id: Optional[str],
    backends: Optional[list[str]],
) -> list[dict[str, Any]]:
    descriptors: list[dict[str, Any]] = []
    for skill_index, skill in enumerate(skills):
        scope = _skill_scope(skill, requested_scope)
        name = skill.get("name")
        if scope is None or not isinstance(name, str):
            continue
        try:
            entries = _skill_backend_entries(skill, backends)
            for backend, agent_index in entries:
                descriptors.append(
                    {
                        "id": skill_resource_id(
                            backend,
                            scope=scope,
                            project_dir=project_dir,
                            project_id=project_id,
                            name=name,
                        ),
                        "skill_index": skill_index,
                        "agent_index": agent_index,
                    }
                )
        except SkillsError:
            # A malformed askill row must not become visible to a remote caller.
            continue
    return descriptors


def _filter_skill_listing(
    result: dict[str, Any],
    *,
    scope: str,
    project_dir: Optional[str],
    project_id: Optional[str],
    backends: Optional[list[str]],
    user_context: Any = None,
) -> dict[str, Any]:
    """Filter askill's value-free list payload through local Skill ACLs."""

    if not result.get("ok") or not isinstance(result.get("skills"), list):
        return result
    context = resolve_resource_access_context(user_context)
    project_editor = _project_role_allows_editor(context, project_id)
    instance_member = context.has_role("member")
    if (project_editor and instance_member) or (project_editor and scope == "project") or (
        instance_member and scope == "global"
    ):
        return result

    raw_skills = [dict(skill) for skill in result["skills"] if isinstance(skill, dict)]
    descriptors = _skill_resource_descriptors(
        raw_skills,
        requested_scope=scope,
        project_dir=project_dir,
        project_id=project_id,
        backends=backends,
    )
    allowed: set[tuple[int, int | None]] = set()
    if descriptors:
        from storage import resource_access_service
        from storage.db import get_cached_sqlite_engine

        engine = get_cached_sqlite_engine()
        with engine.connect() as connection:
            accessible = resource_access_service.filter_accessible_resources(
                context,
                "skill",
                descriptors,
                connection=connection,
            )
        allowed = {(item["skill_index"], item["agent_index"]) for item in accessible}

    filtered_skills: list[dict[str, Any]] = []
    for skill_index, skill in enumerate(raw_skills):
        skill_scope = _skill_scope(skill, scope)
        if (project_editor and skill_scope == "project") or (
            instance_member and skill_scope == "global"
        ):
            filtered_skills.append(skill)
            continue
        matching = [item for item in descriptors if item["skill_index"] == skill_index]
        if not matching or not any(
            (item["skill_index"], item["agent_index"]) in allowed for item in matching
        ):
            continue
        raw_agents = skill.get("agents")
        if isinstance(raw_agents, list):
            skill["agents"] = [
                agent
                for agent_index, agent in enumerate(raw_agents)
                if (skill_index, agent_index) in allowed
            ]
            if not skill["agents"]:
                continue
        filtered_skills.append(_remote_safe_skill_payload(skill))

    filtered = dict(result)
    filtered["skills"] = filtered_skills
    if isinstance(result.get("summary"), dict):
        summary = dict(result["summary"])
        summary["global"] = sum(1 for skill in filtered_skills if skill.get("scope") == "global")
        summary["project"] = sum(1 for skill in filtered_skills if skill.get("scope") == "project")
        filtered["summary"] = summary
    return filtered


def _remote_safe_skill_payload(skill: dict[str, Any]) -> dict[str, Any]:
    """Return the installed-Skill fields safe to expose across the tunnel."""

    projected = {
        key: skill[key]
        for key in (
            "name",
            "scope",
            "description",
            "version",
            "tags",
            "sourceType",
            "installedAt",
            "updatedAt",
            "status",
            "localVersion",
            "remoteVersion",
        )
        if key in skill
    }
    projected["path"] = ""
    raw_agents = skill.get("agents")
    if isinstance(raw_agents, list):
        projected["agents"] = [
            {key: agent[key] for key in ("id", "name") if key in agent}
            for agent in raw_agents
            if isinstance(agent, dict)
        ]
    return projected


def _project_role_allows_editor(user_context: Any, project_id: Optional[str]) -> bool:
    """Return whether the caller has effective Editor access to a project."""

    context = resolve_resource_access_context(user_context)
    if context.is_instance_owner:
        return True
    if not project_id:
        return context.has_role("member")

    from storage import project_access_service
    from storage.db import get_cached_sqlite_engine

    engine = get_cached_sqlite_engine()
    with engine.connect() as connection:
        role = project_access_service.get_effective_project_role(
            connection,
            context,
            str(project_id),
        )
    return project_access_service.role_allows(role, "editor")


def require_project_editor_access(user_context: Any, project_id: Optional[str]) -> None:
    """Require effective project Editor access for a project-scoped mutation."""

    if project_id and not _project_role_allows_editor(user_context, project_id):
        raise SkillAccessError()


def _resource_ids_for_skill_name(
    name: str,
    *,
    scope: str,
    project_dir: Optional[str],
    project_id: Optional[str],
    backends: Optional[list[str]],
) -> list[str]:
    return [
        skill_resource_id(
            backend,
            scope=scope,
            project_dir=project_dir,
            project_id=project_id,
            name=name,
        )
        for backend in _normalized_backends(backends) or list(BACKEND_TO_AGENT)
    ]


def _require_skill_management_access(
    resource_ids: list[str],
    *,
    user_context: Any,
    allow_missing_policy: bool,
) -> None:
    from storage import resource_access_service
    from storage.db import get_cached_sqlite_engine

    context = resolve_resource_access_context(user_context)
    if context.has_role("member"):
        return
    engine = get_cached_sqlite_engine()
    with engine.connect() as connection:
        found_policy = False
        for resource_id in resource_ids:
            policy = resource_access_service.get_resource_policy("skill", resource_id, connection=connection)
            if policy is None:
                continue
            found_policy = True
            if resource_access_service.can_manage_resource_acl(
                context,
                "skill",
                resource_id,
                connection=connection,
            ):
                # Backend ids are legacy aliases for one logical Skill. Any
                # manageable alias grants the same unified operation.
                return
        if not found_policy and (allow_missing_policy or context.is_instance_owner):
            return
        raise SkillAccessError()


def _require_skill_create_access(user_context: Any) -> None:
    context = resolve_resource_access_context(user_context)
    if context.has_role("member"):
        return
    raise SkillAccessError()


async def _require_skill_use_access(
    context: Any,
    *,
    scope: str,
    project_dir: Optional[str],
) -> None:
    """Require Instance use and Project chat access before invoking askill."""

    if (
        not context.can_use_resource("skill")
        and not context.has_role("member")
    ):
        raise SkillAccessError()
    if context.has_role("member"):
        return
    if not project_dir:
        if scope in {"all", "global"}:
            return
        raise SkillAccessError()

    from sqlalchemy import select

    from storage import project_access_service
    from storage.db import get_cached_sqlite_engine
    from storage.models import scope_settings, scopes

    resolved_dir = await read_folder(
        project_dir, lambda: os.path.realpath(os.path.abspath(os.path.expanduser(project_dir))),
    )
    engine = get_cached_sqlite_engine()
    with engine.connect() as connection:
        project_id = connection.execute(
            select(scopes.c.native_id)
            .select_from(scopes.join(scope_settings, scope_settings.c.scope_id == scopes.c.id))
            .where(
                scopes.c.platform == "avibe",
                scopes.c.scope_type == "project",
                scope_settings.c.workdir == resolved_dir,
            )
            .limit(1)
        ).scalar_one_or_none()
        role = (
            project_access_service.get_effective_project_role(
                connection,
                context,
                str(project_id),
            )
            if project_id
            else None
        )
    if not project_access_service.role_allows(role, "editor"):
        raise SkillAccessError()


def _skill_names_from_payload(payload: dict[str, Any]) -> list[str]:
    names: list[str] = []
    direct = payload.get("skill")
    if isinstance(direct, str):
        names.append(direct)
    for key in ("skills", "results"):
        entries = payload.get(key)
        if not isinstance(entries, list):
            continue
        for entry in entries:
            if isinstance(entry, str):
                names.append(entry)
                continue
            if not isinstance(entry, dict):
                continue
            for candidate in (entry.get("skill"), entry.get("name")):
                if isinstance(candidate, str):
                    names.append(candidate)
                    break
    return list(dict.fromkeys(name for name in names if name.strip()))


def _register_created_skill_policies(
    names: list[str],
    *,
    scope: str,
    project_dir: Optional[str],
    project_id: Optional[str],
    backends: list[str],
    user_context: Any,
) -> None:
    from storage import resource_access_service
    from storage.db import get_cached_sqlite_engine

    context = resolve_resource_access_context(user_context)
    if not context.subject:
        return
    engine = get_cached_sqlite_engine()
    with engine.begin() as connection:
        for name in names:
            for backend in backends:
                resource_access_service.ensure_resource_policy(
                    connection,
                    resource_kind="skill",
                    resource_id=skill_resource_id(
                        backend,
                        scope=scope,
                        project_dir=project_dir,
                        project_id=project_id,
                        name=name,
                    ),
                    organization_id=context.organization_id,
                    owner_user_id=context.subject,
                    owner_email=context.email,
                    access_level="private",
                    created_by_user_id=context.subject,
                    updated_by_user_id=context.subject,
                )


def _delete_skill_policies(resource_ids: list[str]) -> None:
    if not resource_ids:
        return
    from storage import resource_access_service
    from storage.db import get_cached_sqlite_engine
    from storage.importer import ensure_sqlite_state

    ensure_sqlite_state()
    engine = get_cached_sqlite_engine()
    with engine.begin() as connection:
        for resource_id in resource_ids:
            resource_access_service.delete_resource_policy(connection, "skill", resource_id)


def _skill_agent_ids(skill: dict[str, Any]) -> list[str]:
    """Return the askill agent ids that actually contain a Skill."""

    raw_agents = skill.get("agents")
    if not isinstance(raw_agents, list):
        return []
    agent_ids: list[str] = []
    for agent in raw_agents:
        value = agent.get("id") if isinstance(agent, dict) else agent
        agent_id = str(value or "").strip()
        if agent_id and agent_id not in agent_ids:
            agent_ids.append(agent_id)
    return agent_ids


def _installed_skill_targets_from_listing(
    listing: dict[str, Any],
    name: str,
    *,
    scope: str,
    project_dir: Optional[str],
    project_id: Optional[str],
    backends: Optional[list[str]],
    allow_unknown_agents: bool = False,
) -> tuple[list[str], list[str]]:
    if not listing.get("ok"):
        error = listing.get("error")
        if isinstance(error, dict):
            code = str(error.get("code") or "askill_error")
            message = str(error.get("message") or "askill listing failed")
            details = error.get("details")
        else:
            code = "askill_error"
            message = str(listing.get("message") or error or "askill listing failed")
            details = None
        raise SkillsError(code, message, details=details)
    if not isinstance(listing.get("skills"), list):
        raise SkillsError("askill_bad_response", "askill list returned no skills array")
    target_name = _normalize_skill_name(name)
    resource_ids: list[str] = []
    agent_ids: list[str] = []
    for skill in listing["skills"]:
        if not isinstance(skill, dict):
            continue
        try:
            row_name = _normalize_skill_name(skill.get("name"))
        except SkillsError:
            continue
        if row_name != target_name:
            continue
        row_scope = _skill_scope(skill, scope)
        if row_scope is None:
            continue
        for agent_id in _skill_agent_ids(skill):
            if agent_id not in agent_ids:
                agent_ids.append(agent_id)
        entries = _skill_backend_entries(skill, backends) if backends else _skill_backend_entries(skill, None)
        if not entries and not allow_unknown_agents:
            raise SkillAccessError()
        for backend, _agent_index in entries:
            resource_ids.append(
                skill_resource_id(
                    backend,
                    scope=row_scope,
                    project_dir=project_dir,
                    project_id=project_id,
                    name=str(skill["name"]),
                )
            )
    return list(dict.fromkeys(resource_ids)), agent_ids


async def _installed_skill_targets(
    askill_path: str,
    name: str,
    *,
    scope: str,
    project_dir: Optional[str],
    project_id: Optional[str],
    backends: Optional[list[str]],
    allow_unknown_agents: bool = False,
) -> tuple[list[str], list[str]]:
    listing = await _run_askill(
        askill_path,
        ["list", *_list_scope_flag(scope), *_agent_flags(backends)],
        cwd=_cwd_for(scope, project_dir),
    )
    return _installed_skill_targets_from_listing(
        listing,
        name,
        scope=scope,
        project_dir=project_dir,
        project_id=project_id,
        backends=backends,
        allow_unknown_agents=allow_unknown_agents,
    )


# --- public API -----------------------------------------------------------


async def list_skills(
    askill_path: str,
    *,
    scope: str = "all",
    project_dir: Optional[str] = None,
    project_id: Optional[str] = None,
    backends: Optional[list[str]] = None,
    user_context: Any = None,
) -> dict[str, Any]:
    """List installed skills. ``scope`` is ``all`` | ``global`` | ``project``.

    Project-scoped lists run with ``cwd=project_dir`` so askill resolves the
    repo's ``.agents/skills``. Each item carries description / version / tags /
    source / installSource / timestamps natively (askill v0.1.13+).
    """
    context = resolve_resource_access_context(user_context)
    await _require_skill_use_access(context, scope=scope, project_dir=project_dir)
    _agent_flags(backends)  # Retained request field: validate, then apply unified semantics.
    args = ["list", *_list_scope_flag(scope)]
    result = await _run_askill(askill_path, args, cwd=_cwd_for(scope, project_dir))
    return _filter_skill_listing(
        result,
        scope=scope,
        project_dir=project_dir,
        project_id=project_id,
        backends=None,
        user_context=context,
    )


async def preview_source(
    askill_path: str,
    source: str,
    *,
    project_dir: Optional[str] = None,
    project_id: Optional[str] = None,
    user_context: Any = None,
) -> dict[str, Any]:
    """Discover the skills a source contains without installing.

    Maps to ``askill add <source> --list --json``. ``source`` is a slug
    (``gh:owner/repo[@name]``), a GitHub URL, or a local directory.
    """
    if not source:
        raise SkillsError("missing_source", "no source provided")
    context = resolve_resource_access_context(user_context)
    if project_dir and project_id:
        require_project_editor_access(context, project_id)
    else:
        _require_skill_create_access(context)
    return await _run_askill(askill_path, ["add", source, "--list"], cwd=project_dir)


async def add_skill(
    askill_path: str,
    source: str,
    *,
    scope: str = "project",
    project_dir: Optional[str] = None,
    project_id: Optional[str] = None,
    backends: Optional[list[str]] = None,
    all_skills: bool = False,
    skill: Optional[str] = None,
    copy: bool = False,
    user_context: Any = None,
) -> dict[str, Any]:
    """Install skill(s) from a source. Non-interactive (``-y``).

    ``askill add <source> [-g] -a claude-code opencode codex [--all|--skill <name>] [--copy] -y``.
    ``skill`` installs one named skill from a multi-skill source (use this for
    local dirs, where ``source@name`` is ambiguous); ``all_skills`` installs
    every discovered skill. ``scope`` must be ``global`` or ``project``.
    """
    if not source:
        raise SkillsError("missing_source", "no source provided")
    if scope not in ("global", "project"):
        raise SkillsError("invalid_scope", "install scope must be global or project")
    _agent_flags(backends)  # Backward-compatible input validation; selection is intentionally ignored.
    context = resolve_resource_access_context(user_context)
    if scope == "project":
        require_project_editor_access(context, project_id)
    if not (
        context.is_instance_owner
        or context.has_role("member")
    ):
        _require_skill_create_access(context)
        target_names = [skill] if skill else []
        if not target_names:
            preview = await _run_askill(askill_path, ["add", source, "--list"], cwd=_cwd_for(scope, project_dir))
            if preview.get("ok"):
                target_names = _skill_names_from_payload(preview)
        if not target_names:
            raise SkillAccessError()
        for target_name in target_names:
            _require_skill_management_access(
                _resource_ids_for_skill_name(
                    target_name,
                    scope=scope,
                    project_dir=project_dir,
                    project_id=project_id,
                    backends=None,
                ),
                user_context=context,
                allow_missing_policy=True,
            )
        listing = await _run_askill(
            askill_path,
            ["list", *_list_scope_flag(scope)],
            cwd=_cwd_for(scope, project_dir),
        )
        for target_name in target_names:
            installed_resource_ids, _installed_agent_ids = _installed_skill_targets_from_listing(
                listing,
                target_name,
                scope=scope,
                project_dir=project_dir,
                project_id=project_id,
                backends=None,
            )
            if installed_resource_ids:
                _require_skill_management_access(
                    installed_resource_ids,
                    user_context=context,
                    allow_missing_policy=False,
                )
    args = [
        "add",
        source,
        *_target_scope_flag(scope),
        *_agent_flags(list(BACKEND_TO_AGENT)),
    ]
    if skill:
        args += ["--skill", skill]
    if all_skills:
        args.append("--all")
    if copy:
        args.append("--copy")
    args.append("-y")
    result = await _run_askill(askill_path, args, cwd=_cwd_for(scope, project_dir))
    # askill returns ok=True even when a `@name` selector (or empty source)
    # matched no skill — it just installs nothing (results/summary null). Surface
    # that as a failure so the UI never reports success for a skill that never
    # landed (e.g. ``gh:owner/repo@does-not-exist``).
    if result.get("ok") and result.get("action") == "install":
        summary = result.get("summary")
        installed = (
            summary.get("skills")
            if isinstance(summary, dict) and isinstance(summary.get("skills"), int)
            else sum(1 for r in (result.get("results") or []) if isinstance(r, dict) and r.get("success"))
        )
        if not installed:
            return {
                "ok": False,
                "error": {
                    "code": "nothing_installed",
                    "message": "No matching skill was found in this source — nothing was installed.",
                },
            }
    if result.get("ok"):
        names = _skill_names_from_payload(result)
        if not names and skill:
            names = [skill]
        if names:
            _register_created_skill_policies(
                names,
                scope=scope,
                project_dir=project_dir,
                project_id=project_id,
                backends=list(BACKEND_TO_AGENT),
                user_context=context,
            )
    return result


async def remove_skill(
    askill_path: str,
    name: str,
    *,
    scope: str = "project",
    project_dir: Optional[str] = None,
    project_id: Optional[str] = None,
    backends: Optional[list[str]] = None,
    user_context: Any = None,
) -> dict[str, Any]:
    """Remove one logical Skill installation from every askill agent link.

    The optional legacy ``backends`` field is validated but no longer narrows removal.
    """
    if not name:
        raise SkillsError("missing_skill", "no skill name provided")
    if scope not in ("global", "project"):
        raise SkillsError("invalid_scope", "remove scope must be global or project")
    _agent_flags(backends)
    context = resolve_resource_access_context(user_context)
    if scope == "project":
        require_project_editor_access(context, project_id)
    if not (
        context.is_instance_owner
        or context.has_role("member")
    ):
        _require_skill_create_access(context)
        resource_ids, agent_ids = await _installed_skill_targets(
            askill_path,
            name,
            scope=scope,
            project_dir=project_dir,
            project_id=project_id,
            backends=None,
        )
        if not resource_ids:
            raise SkillAccessError()
        _require_skill_management_access(
            resource_ids,
            user_context=context,
            allow_missing_policy=False,
        )
    else:
        _resource_ids, agent_ids = await _installed_skill_targets(
            askill_path,
            name,
            scope=scope,
            project_dir=project_dir,
            project_id=project_id,
            backends=None,
            allow_unknown_agents=True,
        )
    # Askill defaults to detected agents, which can omit an installed link when
    # that agent is not currently detectable. Use the exact links from `list`
    # instead, including third-party agents such as Trae. If the Skill is an
    # orphan with no links (or the list did not find it), leave `-a` out so
    # askill can perform its canonical-directory cleanup or report not-found.
    args = [
        "remove",
        name,
        *_target_scope_flag(scope),
    ]
    if agent_ids:
        args.extend(["-a", *agent_ids])
    result = await _run_askill(askill_path, args, cwd=_cwd_for(scope, project_dir))
    if result.get("ok"):
        _delete_skill_policies(
            _resource_ids_for_skill_name(
                name,
                scope=scope,
                project_dir=project_dir,
                project_id=project_id,
                backends=None,
            )
        )
    return result


async def find_skills(
    askill_path: str,
    query: str = "",
    *,
    user_context: Any = None,
) -> dict[str, Any]:
    """Search the askill.sh registry. Maps to ``askill find <query>``.

    Returns ``{ok, query, filters, sort, pagination, count, skills[]}`` where
    each skill carries ``aiScore`` / ``aiBreakdown`` / ``stars`` / ``tags``.
    """
    _require_skill_create_access(resolve_resource_access_context(user_context))
    args = ["find"]
    if query:
        args.append(query)
    return await _run_askill(askill_path, args)


async def check(
    askill_path: str,
    *,
    scope: str = "project",
    project_dir: Optional[str] = None,
    project_id: Optional[str] = None,
    user_context: Any = None,
) -> dict[str, Any]:
    """Check installed skills for available updates (no install).

    Maps to ``askill check [-g] --json``. Returns ``{ok, summary, skills[]}``;
    each skill has ``status`` (``update_available`` | ``up_to_date`` |
    ``uncheckable``) plus ``localVersion`` / ``remoteVersion``.
    """
    context = resolve_resource_access_context(user_context)
    await _require_skill_use_access(context, scope=scope, project_dir=project_dir)
    args = ["check", *_target_scope_flag(scope)]
    result = await _run_askill(askill_path, args, cwd=_cwd_for(scope, project_dir))
    filtered = _filter_skill_listing(
        result,
        scope=scope,
        project_dir=project_dir,
        project_id=project_id,
        backends=list(BACKEND_TO_AGENT),
        user_context=context,
    )
    if _project_role_allows_editor(context, project_id) or not isinstance(filtered.get("summary"), dict):
        return filtered
    skills = filtered.get("skills") if isinstance(filtered.get("skills"), list) else []
    statuses = [str(skill.get("status") or "") for skill in skills if isinstance(skill, dict)]
    filtered["summary"] = {
        "total": len(skills),
        "updateAvailable": statuses.count("update_available"),
        "upToDate": statuses.count("up_to_date"),
        "uncheckable": statuses.count("uncheckable"),
    }
    return filtered


async def update(
    askill_path: str,
    name: str,
    *,
    scope: str = "project",
    project_dir: Optional[str] = None,
    project_id: Optional[str] = None,
    user_context: Any = None,
) -> dict[str, Any]:
    """Update one installed skill. Maps to ``askill update <name> [-g] -y``."""
    if not name:
        raise SkillsError("missing_skill", "no skill name provided")
    if scope not in ("global", "project"):
        raise SkillsError("invalid_scope", "update scope must be global or project")
    context = resolve_resource_access_context(user_context)
    if scope == "project":
        require_project_editor_access(context, project_id)
    if not (
        context.is_instance_owner
        or context.has_role("member")
    ):
        _require_skill_create_access(context)
        resource_ids, _installed_agent_ids = await _installed_skill_targets(
            askill_path,
            name,
            scope=scope,
            project_dir=project_dir,
            project_id=project_id,
            backends=None,
        )
        _require_skill_management_access(
            resource_ids,
            user_context=context,
            allow_missing_policy=False,
        )
    args = ["update", name, *_target_scope_flag(scope), "-y"]
    return await _run_askill(askill_path, args, cwd=_cwd_for(scope, project_dir))
