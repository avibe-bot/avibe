"""The backends' own MCP config files are the Hub's connection store.

Hub reads the union of:

- Claude ``~/.claude.json`` (or ``$CLAUDE_CONFIG_DIR/.claude.json``) ``mcpServers``
- Codex ``$CODEX_HOME/config.toml`` (default ``~/.codex``) ``[mcp_servers.<name>]``
- OpenCode ``~/.config/opencode/opencode.json`` ``mcp``

as a union. Avibe-added servers live under ``<avibe-home>/mcp``. The Hub
never edits these files except :func:`remove_entry`, which deletes one named
entry and leaves every other byte in place.
For a name present in several files the first source in that order is canonical.
Avibe sessions never load these servers natively; see
the Codex transport and :func:`opencode_disabled_mcp`.
"""

from __future__ import annotations

import copy
import json
import logging
import os
import threading
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Optional

from core.mcp_hub.definition import definition_from_provider
from core.mcp_hub.errors import McpHubError

logger = logging.getLogger(__name__)

CLAUDE, CODEX, OPENCODE, ANTIGRAVITY = "claude", "codex", "opencode", "antigravity"
SOURCES = (CLAUDE, CODEX, OPENCODE, ANTIGRAVITY)

# Native keys that carry no connection meaning for the Hub; kept on rewrite.
_CODEX_KEPT = {"enabled", "startup_timeout_sec", "startup_timeout_ms", "tool_timeout_sec", "enabled_tools", "disabled_tools", "env_vars"}
_OPENCODE_KEPT = {"enabled", "disabled", "timeout"}


def claude_path() -> Path:
    base = os.environ.get("CLAUDE_CONFIG_DIR")
    return (Path(base).expanduser() if base else Path.home()) / ".claude.json"


def codex_path() -> Path:
    from vibe.codex_config import get_codex_config_paths

    return get_codex_config_paths()[0]


def opencode_path() -> Path:
    from vibe.opencode_config import get_opencode_config_paths

    candidates = get_opencode_config_paths()
    return next((path for path in candidates if path.exists()), candidates[0])


def antigravity_path() -> Path:
    return Path.home() / ".gemini" / "config" / "mcp_config.json"


# ---------------------------------------------------------------------------
# File I/O (a file that cannot be parsed is never rewritten)
# ---------------------------------------------------------------------------


_LOAD_CACHE_MAX_ENTRIES = 64
_LOAD_CACHE_LOCK = threading.Lock()
# Bounded LRU cache keyed by (source, resolved_path, mtime_ns, size, ino).
# Stores either (parsed_dict, None) or (None, (error_type, error_message)).
_LOAD_CACHE: OrderedDict[
    tuple[str, str, int, int, int],
    tuple[dict[str, Any] | None, tuple[str, str] | None],
] = OrderedDict()
# Tracks the last unreadable fingerprint logged by read_all() per (source, path)
# so repeated polls against an unchanged malformed file log WARNING only once.
_LOGGED_UNREADABLE: OrderedDict[tuple[str, str], tuple[Any, ...]] = OrderedDict()


def _source_path(source: str) -> Path:
    return {
        CLAUDE: claude_path,
        CODEX: codex_path,
        OPENCODE: opencode_path,
        ANTIGRAVITY: antigravity_path,
    }[source]()


def _cache_put(
    cache_key: tuple[str, str, int, int, int],
    data: dict[str, Any] | None,
    error_info: tuple[str, str] | None,
) -> None:
    with _LOAD_CACHE_LOCK:
        _LOAD_CACHE[cache_key] = (data, error_info)
        _LOAD_CACHE.move_to_end(cache_key)
        while len(_LOAD_CACHE) > _LOAD_CACHE_MAX_ENTRIES:
            _LOAD_CACHE.popitem(last=False)


def _invalidate_cache_for(source: str, path: Path) -> None:
    try:
        resolved_str = str(path.resolve())
    except OSError:
        resolved_str = str(path)
    path_str = str(path)
    with _LOAD_CACHE_LOCK:
        stale = [key for key in _LOAD_CACHE if key[0] == source and key[1] in (resolved_str, path_str)]
        for key in stale:
            _LOAD_CACHE.pop(key, None)
        _LOGGED_UNREADABLE.pop((source, path_str), None)


def _clear_logged_unreadable(source: str, path_str: str) -> None:
    with _LOAD_CACHE_LOCK:
        _LOGGED_UNREADABLE.pop((source, path_str), None)


def _should_log_unreadable(source: str, fingerprint: tuple[Any, ...]) -> bool:
    if len(fingerprint) < 2:
        return True
    slot = (source, str(fingerprint[1]))
    with _LOAD_CACHE_LOCK:
        if _LOGGED_UNREADABLE.get(slot) == fingerprint:
            _LOGGED_UNREADABLE.move_to_end(slot)
            return False
        _LOGGED_UNREADABLE[slot] = fingerprint
        _LOGGED_UNREADABLE.move_to_end(slot)
        while len(_LOGGED_UNREADABLE) > _LOAD_CACHE_MAX_ENTRIES:
            _LOGGED_UNREADABLE.popitem(last=False)
        return True


def _unreadable(source: str, path: Path, exc: Exception) -> McpHubError:
    return McpHubError("invalid_native_config", f"{source} config {path} could not be parsed: {type(exc).__name__}")


def _with_fingerprint(err: McpHubError, fingerprint: tuple[Any, ...]) -> McpHubError:
    err._native_error_fingerprint = fingerprint  # type: ignore[attr-defined]
    return err


def _load(source: str) -> tuple[Path, dict[str, Any]]:
    """Return ``(path, parsed_dict)`` for ``source``, stat-cached across unchanged reads.

    Callers inside this module must treat the returned dict as read-only so cached
    entries cannot be mutated across polls.
    """
    path = _source_path(source)
    path_str = str(path)
    try:
        st = path.stat()
    except FileNotFoundError:
        _clear_logged_unreadable(source, path_str)
        return path, {}
    except (OSError, ValueError) as exc:
        err = _unreadable(source, path, exc)
        raise _with_fingerprint(
            err, (source, path_str, "stat", type(exc).__name__, getattr(exc, "errno", None))
        ) from None

    try:
        resolved_str = str(path.resolve())
    except OSError:
        resolved_str = path_str
    cache_key = (source, resolved_str, st.st_mtime_ns, st.st_size, st.st_ino)

    with _LOAD_CACHE_LOCK:
        cached = _LOAD_CACHE.get(cache_key)
        if cached is not None:
            _LOAD_CACHE.move_to_end(cache_key)
    if cached is not None:
        cached_data, cached_err = cached
        if cached_err is not None:
            err = McpHubError(cached_err[0], cached_err[1])
            raise _with_fingerprint(err, (source, path_str, cache_key))
        assert cached_data is not None
        _clear_logged_unreadable(source, path_str)
        return path, cached_data

    fst = st
    try:
        with path.open("r", encoding="utf-8") as handle:
            fst = os.fstat(handle.fileno())
            text = handle.read()
    except FileNotFoundError:
        _clear_logged_unreadable(source, path_str)
        return path, {}
    except OSError as exc:
        # Do not cache OS-level read failures (e.g. PermissionError) because
        # chmod / transient OS errors do not alter (mtime_ns, size, ino).
        err = _unreadable(source, path, exc)
        raise _with_fingerprint(
            err,
            (
                source,
                path_str,
                "io",
                st.st_mtime_ns,
                st.st_size,
                st.st_ino,
                st.st_mode,
                type(exc).__name__,
                exc.errno,
            ),
        ) from None
    except (UnicodeDecodeError, ValueError) as exc:
        final_key = (source, resolved_str, fst.st_mtime_ns, fst.st_size, fst.st_ino)
        err = _unreadable(source, path, exc)
        _cache_put(final_key, None, (err.type, err.message))
        raise _with_fingerprint(err, (source, path_str, final_key)) from None

    final_key = (source, resolved_str, fst.st_mtime_ns, fst.st_size, fst.st_ino)
    try:
        data = _parse(source, text)
    except Exception as exc:
        err = _unreadable(source, path, exc)
        _cache_put(final_key, None, (err.type, err.message))
        raise _with_fingerprint(err, (source, path_str, final_key)) from None
    if not isinstance(data, dict):
        err = _unreadable(source, path, TypeError("not an object"))
        _cache_put(final_key, None, (err.type, err.message))
        raise _with_fingerprint(err, (source, path_str, final_key)) from None

    _cache_put(final_key, data, None)
    _clear_logged_unreadable(source, path_str)
    return path, data



def _parse(source: str, text: str) -> Any:
    if not text.strip():
        return {}
    if source == CODEX:
        try:
            import tomllib  # type: ignore[attr-defined]
        except ImportError:  # pragma: no cover - py<3.11
            import tomli as tomllib  # type: ignore[no-redef]
        return tomllib.loads(text)
    if source == OPENCODE:
        from vibe.opencode_config import parse_jsonc_object

        return parse_jsonc_object(text)
    return json.loads(text)


def _servers(source: str, data: dict[str, Any]) -> dict[str, Any]:
    value = data.get(_KEY[source])
    if source == OPENCODE and _opencode_v2(data):
        return value["servers"]
    return value if isinstance(value, dict) else {}


def _opencode_v2(data: dict[str, Any]) -> bool:
    """Distinguish the V2 container from a legacy server named ``servers``."""

    mcp = data.get("mcp")
    servers = mcp.get("servers") if isinstance(mcp, dict) else None
    return isinstance(servers, dict) and not (
        isinstance(servers.get("type"), str)
        or isinstance(servers.get("command"), list)
        or isinstance(servers.get("url"), str)
    )


# ---------------------------------------------------------------------------
# Native entry <-> provider shape
# ---------------------------------------------------------------------------


def _from_codex(entry: dict[str, Any]) -> dict[str, Any]:
    server = {key: value for key, value in entry.items() if key not in _CODEX_KEPT}
    if "http_headers" in server:
        server["headers"] = server.pop("http_headers")
    copied = _env_from_codex_env_vars(entry.get("env_vars"))
    if copied:
        explicit = server.get("env") if isinstance(server.get("env"), dict) else {}
        server["env"] = {**copied, **{key: value for key, value in explicit.items() if isinstance(key, str)}}
    return server


def _env_from_codex_env_vars(value: object) -> dict[str, str]:
    """Copy named parent-env keys into the server process; missing names are skipped."""

    if not isinstance(value, list):
        return {}
    copied: dict[str, str] = {}
    for item in value:
        if isinstance(item, str):
            name = item
            source = "local"
        elif isinstance(item, dict) and isinstance(item.get("name"), str):
            name = item["name"]
            raw = item.get("source")
            source = raw if isinstance(raw, str) and raw else "local"
        else:
            continue
        if source != "local" or name not in os.environ:
            continue
        copied[name] = os.environ[name]
    return copied


def _from_opencode(entry: dict[str, Any]) -> dict[str, Any]:
    server = {key: value for key, value in entry.items() if key not in _OPENCODE_KEPT}
    kind = server.pop("type", None)
    if kind == "local":
        command = server.pop("command", None)
        if not isinstance(command, list) or not command:
            raise McpHubError("invalid_definition", "OpenCode local servers need a command array.", field="command")
        server["command"], server["args"] = command[0], command[1:]
        if "environment" in server:
            server["env"] = server.pop("environment")
    elif kind == "remote":
        server["type"] = "http"
        if isinstance(server.get("oauth"), dict) and "scope" in server["oauth"] and "scopes" not in server["oauth"]:
            oauth = dict(server["oauth"])
            scope = oauth.pop("scope")
            if isinstance(scope, str):
                oauth["scopes"] = scope
            server["oauth"] = oauth
    else:
        raise McpHubError("invalid_definition", f"Unsupported OpenCode MCP type {kind!r}.", field="type")
    return server


def _resolve_cwd(path: Path, cwd: str) -> str:
    """A native cwd, made absolute: relative values anchor at the holding file's directory."""

    expanded = os.path.expanduser(cwd)
    return expanded if os.path.isabs(expanded) else os.path.normpath(os.path.join(path.parent, expanded))



def _from_antigravity(entry: dict[str, Any]) -> dict[str, Any]:
    server = dict(entry)
    if "serverUrl" in server and "url" not in server:
        server["url"] = server.pop("serverUrl")
    return server


_READERS: dict[str, Callable[[dict[str, Any]], dict[str, Any]]] = {
    CLAUDE: lambda entry: dict(entry),
    CODEX: _from_codex,
    OPENCODE: _from_opencode,
    ANTIGRAVITY: _from_antigravity,
}


# ---------------------------------------------------------------------------
# Public store
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class NativeServer:
    name: str
    source: str
    path: Path
    definition: Optional[dict[str, Any]]
    error: Optional[McpHubError]
    has_cwd: bool = False
    project: bool = False
    raw: Optional[dict[str, Any]] = None


def _native_enabled(source: str, entry: dict[str, Any]) -> bool:
    """The backend's own off switch. Claude has none; Codex/OpenCode/Antigravity use enabled/disabled."""

    if source == CLAUDE:
        return True
    return entry.get("enabled") is not False and (
        source not in (OPENCODE, ANTIGRAVITY) or entry.get("disabled") is not True
    )


def _from_native(source: str, name: str, entry: dict[str, Any], path: Path) -> dict[str, Any]:
    server = _READERS[source](entry)
    cwd = server.get("cwd")
    if isinstance(cwd, str) and cwd.strip():
        server["cwd"] = _resolve_cwd(path, cwd)
    return definition_from_provider(name, server)


def read_all() -> dict[str, NativeServer]:
    """The union of native servers; the first source holding a name is canonical.

    A file that cannot be parsed is skipped; one bad entry only marks that server.
    Native ``enabled=false`` entries are omitted from Hub lists, matching the
    backend's own off switch. Spawn isolation still disables remaining names.
    """

    servers: dict[str, NativeServer] = {}
    for source in SOURCES:
        try:
            path, data = _load(source)
        except McpHubError as exc:
            # An unparseable file hides only its own servers and is never rewritten.
            fingerprint = getattr(exc, "_native_error_fingerprint", None)
            if fingerprint is None or _should_log_unreadable(source, fingerprint):
                logger.warning("%s", exc.message)
            continue
        for name, entry in _servers(source, data).items():
            if name in servers:
                continue
            try:
                if not isinstance(entry, dict):
                    raise McpHubError("invalid_definition", f"{source} entry {name!r} is not an object.")
                if not _native_enabled(source, entry):
                    continue
                definition = _from_native(source, str(name), entry, path)
                servers[str(name)] = NativeServer(
                    str(name), source, path, definition, None, has_cwd="cwd" in entry
                )
            except McpHubError as cop:
                if isinstance(entry, dict) and not _native_enabled(source, entry):
                    continue
                servers[str(name)] = NativeServer(
                    str(name),
                    source,
                    path,
                    None,
                    cop,
                    has_cwd=isinstance(entry, dict) and "cwd" in entry,
                )
    return servers


def _project_codex_path(root: Path) -> Path:
    return root / ".codex" / "config.toml"


def _project_opencode_paths(root: Path) -> list[Path]:
    return [
        root / "opencode.json",
        root / "opencode.jsonc",
        root / ".opencode" / "opencode.json",
        root / ".opencode" / "opencode.jsonc",
    ]


def read_project(root: Path) -> dict[str, NativeServer]:
    """Read only the explicitly selected project's native files.

    This intentionally does not walk ancestors or subdirectories. The Hub's
    project order is `.mcp.json`, Claude local, Codex, then OpenCode.
    """
    root = root.resolve()
    result: dict[str, NativeServer] = {}

    def add(source: str, path: Path, entries: dict[str, Any]) -> None:
        if not isinstance(entries, dict):
            logger.warning("Skipping %s project MCP map in %s: expected an object", source, path)
            return
        for name, entry in entries.items():
            if name in result:
                continue
            try:
                if not isinstance(entry, dict):
                    raise McpHubError("invalid_definition", f"{source} entry {name!r} is not an object.")
                if not _native_enabled(source, entry):
                    continue
                raw = copy.deepcopy(_READERS[source](entry))
                if isinstance(raw.get("cwd"), str) and raw["cwd"].strip():
                    raw["cwd"] = _resolve_cwd(path, raw["cwd"])
                definition = definition_from_provider(str(name), raw)
                if definition.get("transport", {}).get("type") == "stdio" and "cwd" not in definition["transport"]:
                    definition["transport"]["cwd"] = str(root)
                    raw["cwd"] = str(root)
                result[str(name)] = NativeServer(str(name), source, path, definition, None, "cwd" in entry, True, raw)
            except McpHubError as exc:
                result[str(name)] = NativeServer(
                    str(name),
                    source,
                    path,
                    None,
                    exc,
                    isinstance(entry, dict) and "cwd" in entry,
                    True,
                    copy.deepcopy(entry) if isinstance(entry, dict) else None,
                )

    # Claude local scope is keyed by canonical project root.
    try:
        path, data = _load(CLAUDE)
        projects = data.get("projects") if isinstance(data.get("projects"), dict) else {}
        local = projects.get(str(root), {})
        add(CLAUDE, path, local.get("mcpServers", {}) if isinstance(local, dict) else {})
    except McpHubError:
        pass

    # Codex project config is active only for an explicitly trusted root.
    try:
        _path, global_data = _load(CODEX)
        projects = global_data.get("projects") if isinstance(global_data.get("projects"), dict) else {}
        trusted = projects.get(str(root), {})
        trusted = isinstance(trusted, dict) and trusted.get("trust_level") == "trusted"
        path = _project_codex_path(root)
        if trusted and path.exists():
            data = _parse(CODEX, path.read_text(encoding="utf-8"))
            add(CODEX, path, _servers(CODEX, data))
    except (OSError, ValueError, McpHubError) as exc:
        logger.warning("Skipping Codex project config for %s: %s", root, exc)

    # OpenCode V2 project files accumulate unique names; nearest file wins.
    for path in reversed(_project_opencode_paths(root)):
        if not path.exists():
            continue
        try:
            data = _parse(OPENCODE, path.read_text(encoding="utf-8"))
            add(OPENCODE, path, _servers(OPENCODE, data))
        except (OSError, ValueError, McpHubError) as exc:
            logger.warning("Skipping OpenCode project config %s: %s", path, exc)
            continue

    antigravity_project_path = root / ".agents" / "mcp_config.json"
    if antigravity_project_path.exists():
        try:
            data = _parse(ANTIGRAVITY, antigravity_project_path.read_text(encoding="utf-8"))
            add(ANTIGRAVITY, antigravity_project_path, _servers(ANTIGRAVITY, data))
        except (OSError, ValueError, McpHubError) as exc:
            logger.warning("Skipping Antigravity project config %s: %s", antigravity_project_path, exc)
    return result


def disabled_source(name: str) -> Optional[str]:
    """The first source holding ``name`` as a native ``enabled=false`` entry."""

    for source in SOURCES:
        try:
            _path, data = _load(source)
        except McpHubError:
            continue
        entry = _servers(source, data).get(name)
        if isinstance(entry, dict) and not _native_enabled(source, entry):
            return source
    return None


def disabled_names() -> set[str]:
    """Names whose native entry is ``enabled=false``. Hub lists omit these."""

    names: set[str] = set()
    for source in SOURCES:
        try:
            _path, data = _load(source)
        except McpHubError:
            continue

        for name, entry in _servers(source, data).items():
            if isinstance(entry, dict) and not _native_enabled(source, entry):
                names.add(str(name))
    return names



# ---------------------------------------------------------------------------
# Delete: remove one entry from its native file
# ---------------------------------------------------------------------------

_KEY = {CLAUDE: "mcpServers", CODEX: "mcp_servers", OPENCODE: "mcp", ANTIGRAVITY: "mcpServers"}
# One read-modify-write at a time, so two deletes from one file never lose an edit.
_EDIT_LOCK = threading.Lock()


def _toml_header_path(line: str) -> Optional[tuple[str, ...]]:
    """Key path of a ``[table]`` / ``[[array]]`` header line, else ``None``."""

    stripped = line.strip()
    if not stripped.startswith("["):
        return None
    inner = stripped[2:] if stripped.startswith("[[") else stripped[1:]
    close = inner.find("]]" if stripped.startswith("[[") else "]")
    if close < 0:
        return None
    try:
        node: Any = _parse(CODEX, f"{inner[:close]} = 0")
    except Exception:
        return None
    path: list[str] = []
    while isinstance(node, dict) and len(node) == 1:
        key, node = next(iter(node.items()))
        path.append(key)
    return tuple(path)


def _remove_codex(text: str, name: str) -> str:
    """Drop ``[mcp_servers.<name>]`` and its sub-tables, line for line."""

    kept: list[str] = []
    dropping = False
    for line in text.splitlines(keepends=True):
        header = _toml_header_path(line)
        if header is not None:
            dropping = header[:2] == (_KEY[CODEX], name)
        if not dropping:
            kept.append(line)
    return "".join(kept)


def _remove_text(source: str, text: str, name: str, container: Optional[tuple[str, ...]] = None) -> str:
    if source == CODEX:
        return _remove_codex(text, name)
    from vibe.opencode_config import remove_jsonc_member

    parent = container or (("mcp", "servers") if source == OPENCODE and _opencode_v2(_parse(source, text)) else (_KEY[source],))
    return remove_jsonc_member(text, parent, name)


def remove_entry(source: str, name: str, *, path: Optional[Path] = None, container: Optional[tuple[str, ...]] = None) -> bool:
    """Delete ``name`` from ``source``'s native file; ``False`` if it is already gone.

    Re-reads the file, so an edit since discovery is respected. The result must
    parse to the original minus that one entry, or nothing is written.
    """

    with _EDIT_LOCK:
        return _remove_entry_locked(source, name, path=path, container=container)


def remove_project_entry(server: NativeServer, root: Path) -> bool:
    """Remove one root-project declaration from a native project source."""
    path = server.path
    if server.source != CLAUDE:
        return remove_entry(server.source, server.name, path=path)
    return remove_entry(server.source, server.name, path=path,
                        container=("projects", str(root.resolve()), "mcpServers"))


def _remove_entry_locked(source: str, name: str, *, path: Optional[Path] = None, container: Optional[tuple[str, ...]] = None) -> bool:
    from config.atomic_io import write_atomic

    if path is None:
        path, _data = _load(source)
    else:
        _data = _parse(source, path.read_text(encoding="utf-8"))
    try:
        text = path.read_text(encoding="utf-8")
        data = _parse(source, text)
    except FileNotFoundError:
        return False
    except Exception as exc:
        raise _unreadable(source, path, exc) from None
    entries = _container_entries(source, data, container)
    if name not in entries:
        return False
    try:
        updated = _remove_text(source, text, name, container)
        expected = json.loads(json.dumps(data, default=str))
        _container_entries(source, expected, container).pop(name)
        actual = json.loads(json.dumps(_parse(source, updated), default=str))
        if container is None and expected[_KEY[source]] == {} and _KEY[source] not in actual:
            expected.pop(_KEY[source])  # an implicit TOML parent table goes with its last child
        if actual != expected:
            raise ValueError("entry is not a standalone block")
    except Exception as exc:
        raise McpHubError(
            "invalid_native_config",
            f"{source} config {path}: could not remove {name!r} without touching other content ({exc}).",
            hint=f"Remove it from {path} by hand.",
        ) from None

    def unchanged() -> None:
        if path.read_text(encoding="utf-8") != text:
            raise McpHubError("native_config_changed", f"{path} changed while removing {name!r}; try again.")

    write_atomic(path, updated, follow_symlinks=True, mode=path.stat().st_mode & 0o777, before_replace=unchanged)
    _invalidate_cache_for(source, path)
    return True


def _container_entries(source: str, data: dict[str, Any], container: Optional[tuple[str, ...]]) -> dict[str, Any]:
    if container is None:
        return _servers(source, data)
    value: Any = data
    for part in container:
        value = value.get(part) if isinstance(value, dict) else None
    return value if isinstance(value, dict) else {}


# ---------------------------------------------------------------------------
# Spawn isolation: Avibe sessions never load native MCP servers
# ---------------------------------------------------------------------------


def _names(source: str) -> list[str]:
    try:
        _path, data = _load(source)
    except McpHubError:
        return []
    return sorted(str(name) for name in _servers(source, data))


def opencode_disabled_mcp() -> dict[str, Any]:
    """Runtime-override ``mcp`` entries that disable every user OpenCode server.

    Each entry is the full native entry with ``enabled: false`` so the override
    stays schema-valid on its own.
    """

    try:
        _path, data = _load(OPENCODE)
    except McpHubError:
        return {}
    return {
        name: {**copy.deepcopy(entry), "enabled": False}
        for name, entry in _servers(OPENCODE, data).items()
        if isinstance(entry, dict)
    }
