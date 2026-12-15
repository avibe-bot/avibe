"""OpenCode 2.x native HTTP client, plugin, and credential metadata helpers."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import os
import re
import shutil
import sqlite3
import time
from asyncio.subprocess import Process
from importlib.resources import files as _package_files
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional
from urllib.parse import quote as _url_quote

import aiohttp
import psutil

from config.atomic_io import write_atomic
from modules.agents.native_sessions.opencode import OpenCodeNativeSessionProvider
from vibe.opencode_config import normalize_opencode_model_variants
from .server import (
    DEFAULT_OPENCODE_HOST,
    DIRECTORY_BOOTSTRAP_TIMEOUT,
    PROTOCOL_V1,
    PROTOCOL_V2,
    SUPPORTED_PROTOCOLS,
    OpenCodeDirectoryBootstrapTimeoutError,
    OpenCodePromptRejectedError,
    OpenCodeServerClient,
    _OpenCodeGenerationLifecycle,
    _public_opencode_catalog,
    native_message_id_for_attempt,
)

logger = logging.getLogger(__name__)

V2_PLUGIN_ID = "avibe-opencode-runtime-v2"
V2_ATTEMPT_METADATA_KEY = "avibeAttempt"

_MAJOR_VERSION_RE = re.compile(r"^\s*v?(\d+)\.\d+")
_PLUGIN_READY_POLL_SECONDS = 0.05
_PLUGIN_READY_WAIT_SECONDS = 2.0
_MIGRATION_WAIT_TIMEOUT_SECONDS = 30.0
_MIGRATION_POLL_SECONDS = 0.2
_MESSAGE_PAGE_LIMIT = 200
_MESSAGE_MAX_PAGES = 50
_ERROR_DETAIL_LIMIT = 240


class OpenCodeUnsupportedProtocolError(RuntimeError):
    """OpenCode binary or server reported an unsupported or conflicting protocol."""

    def __init__(self, version: str | None, detail: str = "") -> None:
        self.version = str(version or "unknown")
        self.detail = detail
        super().__init__(detail or f"Unsupported OpenCode protocol for version {self.version}")


class OpenCodePluginNotReadyError(RuntimeError):
    """OpenCode 2.x did not complete Avibe managed plugin initialization."""

    def __init__(self, directory: str, detail: str = "") -> None:
        self.directory = directory
        super().__init__(detail or f"OpenCode 2.x managed plugin was not ready for {directory}")


class OpenCodeSessionDirectoryMismatchError(RuntimeError):
    """OpenCode 2.x resolved a location or session outside the requested canonical directory."""

    def __init__(self, expected_directory: str, actual_directory: str | None, detail: str = "") -> None:
        self.expected_directory = expected_directory
        self.actual_directory = actual_directory
        super().__init__(
            detail
            or f"OpenCode 2.x directory mismatch: expected {expected_directory!r}, got {actual_directory!r}"
        )


class OpenCodeHistoryContinuityError(RuntimeError):
    """Saved OpenCode session history cannot be safely continued on this version."""

    def __init__(self, reason: str, detail: str = "") -> None:
        self.reason = reason
        super().__init__(detail or reason)


class OpenCodeForkBoundaryUnavailableError(RuntimeError):
    """An exact running-turn fork boundary could not be resolved on OpenCode 2.x."""

    def __init__(self, source_session_id: str, detail: str = "") -> None:
        self.source_session_id = source_session_id
        super().__init__(
            detail or f"Could not resolve an exact fork boundary for OpenCode session {source_session_id}"
        )


class OpenCodeSharedIntegrationError(ValueError):
    """Deleting an aliased provider would revoke a native credential shared with other providers."""


V2_PLUGIN_SOURCE = _package_files(__package__).joinpath("v2_plugin.js").read_text(encoding="utf-8")


def parse_major_version(version: str | None) -> Optional[int]:
    if not isinstance(version, str):
        return None
    match = _MAJOR_VERSION_RE.match(version)
    return int(match.group(1)) if match else None


def protocol_for_version(version: str | None, *, allow_unknown_as_v1: bool = True) -> str:
    major = parse_major_version(version)
    if major is None:
        if allow_unknown_as_v1:
            return PROTOCOL_V1
        raise OpenCodeUnsupportedProtocolError(version)
    if major == 1:
        return PROTOCOL_V1
    if major == 2:
        return PROTOCOL_V2
    raise OpenCodeUnsupportedProtocolError(version)


def _valid_generation_id(generation_id: str) -> bool:
    return bool(generation_id) and "/" not in generation_id and "\\" not in generation_id and ".." not in generation_id


def generation_auth_path(records_dir: Path, generation_id: str) -> Path:
    return records_dir / f"{generation_id}.auth"


def write_generation_auth_secret(records_dir: Path, generation_id: str, secret: str) -> Path:
    path = generation_auth_path(records_dir, generation_id)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    write_atomic(path, secret, mode=0o600)
    return path


def read_generation_auth_secret(records_dir: Path, generation_id: str) -> Optional[str]:
    if not _valid_generation_id(generation_id):
        return None
    try:
        raw = generation_auth_path(records_dir, generation_id).read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return raw or None


def remove_generation_auth_secret(records_dir: Path, generation_id: str) -> None:
    if not _valid_generation_id(generation_id):
        return
    try:
        generation_auth_path(records_dir, generation_id).unlink(missing_ok=True)
    except OSError:
        logger.debug("Could not remove OpenCode auth secret for %s", generation_id, exc_info=True)


def v2_generation_plugin_dir(records_dir: Path, generation_id: str) -> Path:
    return records_dir / f"{generation_id}.plugin"


def v2_generation_ready_dir(records_dir: Path, generation_id: str) -> Path:
    return records_dir / f"{generation_id}.ready"


def write_v2_generation_plugin(
    records_dir: Path,
    generation_id: str,
    source: str = V2_PLUGIN_SOURCE,
) -> tuple[Path, Path]:
    plugin_dir = v2_generation_plugin_dir(records_dir, generation_id)
    ready_dir = v2_generation_ready_dir(records_dir, generation_id)
    plugin_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    ready_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    write_atomic(plugin_dir / "index.js", source, mode=0o600)
    return plugin_dir, ready_dir


def remove_v2_generation_plugin(records_dir: Path, generation_id: str) -> None:
    if not _valid_generation_id(generation_id):
        return
    for directory in (
        v2_generation_plugin_dir(records_dir, generation_id),
        v2_generation_ready_dir(records_dir, generation_id),
    ):
        if directory.exists():
            shutil.rmtree(directory, ignore_errors=True)


def verify_v2_plugin_ready(
    ready_dir: Path,
    *,
    generation_id: str,
    directories: tuple[str, ...],
    require_hub_mode: Optional[bool] = None,
) -> bool:
    candidates = tuple(dict.fromkeys(d for d in directories if d))
    if not candidates or not ready_dir.is_dir():
        return False
    for directory in candidates:
        marker = ready_dir / f"{hashlib.sha256(directory.encode('utf-8')).hexdigest()}.json"
        if not marker.is_file():
            continue
        try:
            payload = json.loads(marker.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if (
            isinstance(payload, dict)
            and payload.get("plugin_id") == V2_PLUGIN_ID
            and payload.get("generation_id") == generation_id
            and (payload.get("directory") in candidates or payload.get("canonical") in candidates)
            and (require_hub_mode is None or bool(payload.get("hub_mode")) is require_hub_mode)
        ):
            return True
    return False


class OpenCodeV2CredentialReadError(RuntimeError):
    """Raised when OpenCode V2 credential or integration metadata cannot be read conclusively."""


def read_v2_credential_metadata_sync(
    db_path: Path | None = None,
    *,
    strict: bool = False,
) -> list[dict[str, Any]]:
    """Read non-secret metadata rows from OpenCode V2 SQLite `credential` table."""
    path = db_path or OpenCodeNativeSessionProvider.default_db_path()
    if not path.is_file():
        return []
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=1.0)
        try:
            has_table = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='credential' LIMIT 1"
            ).fetchone()
            if not has_table:
                return []
            cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(credential)").fetchall()}
            if not {"id", "integration_id", "active"}.issubset(cols):
                if strict:
                    raise OpenCodeV2CredentialReadError("OpenCode V2 credential table schema is unsupported")
                return []
            select_cols = ["id", "integration_id", "active"] + [
                c for c in ("connector_id", "method_id", "time_created") if c in cols
            ]
            select_exprs = list(select_cols)
            if "value" in cols:
                select_cols.append("auth_type")
                select_exprs.append(
                    "CASE WHEN json_valid(value) THEN COALESCE(json_extract(value, '$.type'), '') ELSE '' END"
                )
            rows = conn.execute(
                f"SELECT {', '.join(select_exprs)} FROM credential ORDER BY id ASC LIMIT 513"
            ).fetchall()
            if len(rows) > 512:
                if strict:
                    raise OpenCodeV2CredentialReadError(
                        "OpenCode V2 credential table exceeds 512-row metadata read limit"
                    )
                rows = rows[:512]
            raw_items = [dict(zip(select_cols, raw)) for raw in rows]
            # Mirror OpenCode 2.x Credential.all / l7(): rows are ordered by
            # (active ASC, time_created ASC, id ASC) with SQLite NULL < 0 < 1,
            # and the last row per non-empty integration_id is the active login.
            def _active_rank(raw_active: Any) -> int:
                if raw_active is None:
                    return 0
                return 2 if bool(raw_active) else 1

            by_integration: dict[str, list[dict[str, Any]]] = {}
            for item in raw_items:
                iid = str(item.get("integration_id") or "").strip()
                if iid:
                    by_integration.setdefault(iid, []).append(item)
            selected_ids: set[str] = set()
            for group in by_integration.values():
                winner = max(
                    group,
                    key=lambda it: (
                        _active_rank(it.get("active")),
                        it.get("time_created") if isinstance(it.get("time_created"), (int, float)) else -1,
                        str(it.get("id") or ""),
                    ),
                )
                winner_id = str(winner.get("id") or "")
                if winner_id:
                    selected_ids.add(winner_id)
            return [
                {
                    "id": str(item.get("id") or ""),
                    "integration_id": str(item.get("integration_id") or ""),
                    "active": bool(
                        str(item.get("integration_id") or "").strip()
                        and str(item.get("id") or "") in selected_ids
                    ),
                    "connector_id": str(item.get("connector_id") or ""),
                    "method_id": str(item.get("method_id") or ""),
                    "auth_type": str(item.get("auth_type") or "").strip().lower(),
                }
                for item in raw_items
            ]
        finally:
            conn.close()
    except sqlite3.Error as exc:
        if strict:
            raise OpenCodeV2CredentialReadError(
                f"Failed to read OpenCode V2 credential metadata: {exc}"
            ) from exc
        return []


def v2_credential_metadata_digest(db_path: Path | None = None) -> Optional[str]:
    rows = read_v2_credential_metadata_sync(db_path=db_path)
    if not rows:
        return None
    canonical = [(r["id"], r["integration_id"], r["active"], r["connector_id"], r["method_id"]) for r in rows]
    return hashlib.sha256(json.dumps(canonical, separators=(",", ":")).encode("utf-8")).hexdigest()


def _pid_in_tree(root_pid: int, candidate_pid: int) -> bool:
    if candidate_pid == root_pid:
        return True
    try:
        return any(child.pid == candidate_pid for child in psutil.Process(root_pid).children(recursive=True))
    except (psutil.Error, OSError):
        return False


def _normalize_v2_error(raw_error: Any) -> Optional[Dict[str, Any]]:
    if not raw_error:
        return None
    if isinstance(raw_error, str):
        safe_msg = OpenCodeServerClient._redact_diagnostic_text(raw_error)
        return {"name": "Error", "message": safe_msg, "data": {"message": safe_msg}}
    if not isinstance(raw_error, dict):
        safe_msg = OpenCodeServerClient._redact_diagnostic_text(str(raw_error))
        return {"name": "Error", "message": safe_msg, "data": {"message": safe_msg}}
    raw_data = raw_error.get("data") if isinstance(raw_error.get("data"), dict) else {}
    data: Dict[str, Any] = dict(raw_data)
    msg = data.get("message") or raw_error.get("message") or raw_error.get("error") or ""
    safe_msg = OpenCodeServerClient._redact_diagnostic_text(str(msg)) if msg else ""
    if safe_msg:
        data["message"] = safe_msg
    result: Dict[str, Any] = {
        "name": str(raw_error.get("name") or raw_error.get("type") or "Error"),
        "message": safe_msg,
    }
    if data:
        result["data"] = data
    return result


def _normalize_v2_parts(content: Any) -> List[Dict[str, Any]]:
    if not isinstance(content, list):
        return []
    parts: List[Dict[str, Any]] = []
    for item in content:
        if not isinstance(item, dict):
            continue
        part = dict(item)
        if part.get("type") == "tool":
            existing_tool = part.get("tool")
            if not (isinstance(existing_tool, str) and existing_tool.strip()):
                tool_name = part.get("name")
                if isinstance(tool_name, str) and tool_name.strip():
                    part["tool"] = tool_name.strip()
            if isinstance(part.get("state"), dict):
                state = dict(part["state"])
                status = state.get("status")
                if status in ("complete", "done"):
                    state["status"] = "completed"
                elif status == "failed":
                    state["status"] = "error"
                part["state"] = state
        parts.append(part)
    return parts


def _extract_location_response_directory(resp: Any) -> Optional[str]:
    obj = resp.get("data") if isinstance(resp, dict) and isinstance(resp.get("data"), dict) else resp
    if isinstance(obj, dict):
        raw = obj.get("directory")
        if isinstance(raw, str) and raw.strip():
            return raw.strip()
    return None


def _extract_session_directory(session: Any) -> Optional[str]:
    if not isinstance(session, dict):
        return None
    loc = session.get("location")
    if isinstance(loc, dict):
        raw = loc.get("directory")
        if isinstance(raw, str) and raw.strip():
            return raw.strip()
    raw = session.get("directory")
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    return None


def _verify_canonical_directory(
    expected_directory: str,
    actual_directory: Optional[str],
    *,
    context: str,
) -> str:
    if not actual_directory:
        raise OpenCodeSessionDirectoryMismatchError(
            expected_directory,
            None,
            f"{context} returned no location directory for {expected_directory}",
        )
    expected_canonical = os.path.realpath(expected_directory)
    actual_canonical = os.path.realpath(actual_directory)
    if actual_canonical != expected_canonical:
        raise OpenCodeSessionDirectoryMismatchError(
            expected_directory,
            actual_directory,
            f"{context} resolved to {actual_canonical!r}, expected {expected_canonical!r}",
        )
    return actual_canonical


_SAFE_V2_INBOX_ID_RE = re.compile(r"^[A-Za-z0-9._:-]+$")
_VALID_V2_SESSION_STATUS_TYPES = frozenset({"running", "busy", "retry", "idle"})
_V2_CONTROL_TIMEOUT = aiohttp.ClientTimeout(total=15)
_V2_READ_TIMEOUT = aiohttp.ClientTimeout(total=30)


def _validate_v2_inbox_item_id(inbox_id: Any) -> str:
    """Validate that a V2 inbox item ID is a single safe URL path segment."""

    if not isinstance(inbox_id, str):
        raise ValueError("inbox_id must be a non-empty string")
    if not inbox_id or inbox_id != inbox_id.strip() or inbox_id in {".", ".."}:
        raise ValueError(f"invalid V2 inbox_id: {inbox_id!r}")
    if not _SAFE_V2_INBOX_ID_RE.fullmatch(inbox_id):
        raise ValueError(f"unsafe V2 inbox_id: {inbox_id!r}")
    return inbox_id


def match_pending_inbox_item_id(items: List[Dict[str, Any]], attempt_id: str) -> Optional[str]:
    """Match an exact V2 inbox item ID for ``attempt_id`` by deterministic ID or metadata."""

    if not attempt_id:
        return None
    expected_id = native_message_id_for_attempt(attempt_id)
    for item in items:
        if not isinstance(item, dict):
            continue
        raw_id = item.get("id")
        item_id = raw_id if isinstance(raw_id, str) and raw_id == raw_id.strip() else ""
        payload = item.get("payload") if isinstance(item.get("payload"), dict) else {}
        meta = payload.get("metadata") if isinstance(payload.get("metadata"), dict) else {}
        id_matched = bool(item_id and item_id == expected_id)
        meta_matched = meta.get(V2_ATTEMPT_METADATA_KEY) == attempt_id
        if id_matched or meta_matched:
            return _validate_v2_inbox_item_id(raw_id)
    return None


class OpenCodeV2ServerClient(OpenCodeServerClient):
    """Focused OpenCode 2.x HTTP client selected at creation time."""

    protocol: str = PROTOCOL_V2

    def __init__(
        self,
        base_url: str,
        *,
        request_timeout_seconds: int = 60,
        model_hub_provider_ids: tuple[str, ...] = (),
        auth_secret: Optional[str] = None,
        generation_id: Optional[str] = None,
        plugin_ready_dir: Optional[Path] = None,
    ) -> None:
        super().__init__(
            base_url,
            request_timeout_seconds=request_timeout_seconds,
            model_hub_provider_ids=model_hub_provider_ids,
        )
        self._auth_secret = auth_secret
        self._v2_generation_id = generation_id
        self._plugin_ready_dir = plugin_ready_dir
        self._protocol_conflict_version: Optional[str] = None

    @property
    def has_auth(self) -> bool:
        return bool(self._auth_secret)

    def _auth_headers(self) -> Dict[str, str]:
        if not self._auth_secret:
            raise RuntimeError("OpenCode 2.x authentication secret is missing")
        encoded = base64.b64encode(f"opencode:{self._auth_secret}".encode("utf-8")).decode("ascii")
        return {"Authorization": f"Basic {encoded}"}

    def _sanitize_error(self, status: int, content_type: str, body_text: str) -> str:
        detail = ""
        if "json" in content_type.lower() and body_text:
            try:
                parsed = json.loads(body_text)
            except ValueError:
                parsed = None
            if isinstance(parsed, dict):
                err = parsed.get("error")
                if isinstance(err, dict):
                    detail = str(err.get("message") or err.get("code") or "")
                elif isinstance(err, str):
                    detail = err
                elif isinstance(parsed.get("message"), str):
                    detail = parsed["message"]
        if detail:
            detail = self._redact_diagnostic_text(detail)[:_ERROR_DETAIL_LIMIT]
            return f"HTTP {status}: {detail}"
        return f"HTTP {status}"

    async def _request_json(
        self,
        method: str,
        path: str,
        *,
        directory: Optional[str] = None,
        params: Optional[Dict[str, str]] = None,
        json_body: Any = None,
        timeout: Optional[aiohttp.ClientTimeout] = None,
        allow_404: bool = False,
        return_status: bool = False,
        ignore_2xx_body: bool = False,
    ) -> Any:
        query: Dict[str, str] = {}
        if directory:
            query["location[directory]"] = directory
        if params:
            query.update(params)
        url = f"{self.base_url}{path}"
        headers = self._auth_headers()
        async with self._request_scope():
            session = await self._get_http_session()
            async with session.request(
                method,
                url,
                params=query or None,
                headers=headers,
                json=json_body,
                allow_redirects=False,
                timeout=timeout if timeout is not None else _V2_READ_TIMEOUT,
            ) as resp:
                status = resp.status
                if allow_404 and status == 404:
                    return (404, None) if return_status else None
                if ignore_2xx_body and status in (200, 201, 202, 204):
                    await resp.read()
                    return (status, {}) if return_status else {}
                ctype = str(resp.headers.get("Content-Type") or "")
                text = await resp.text()
                if status not in (200, 201, 202, 204):
                    summary = self._sanitize_error(status, ctype, text)
                    if return_status:
                        return status, summary
                    raise RuntimeError(f"OpenCode V2 {method} {path} failed: {summary}")
                if status == 204 or not text.strip():
                    return (status, {}) if return_status else {}
                if "json" not in ctype.lower():
                    raise RuntimeError(f"OpenCode V2 {path} returned non-JSON response ({ctype or 'unknown'})")
                try:
                    data = json.loads(text)
                except ValueError as exc:
                    raise RuntimeError(f"OpenCode V2 {path} returned invalid JSON") from exc
                return (status, data) if return_status else data

    async def ensure_directory_ready(self, directory: str) -> None:
        target_directory = os.path.abspath(directory)
        canonical = os.path.realpath(target_directory)
        directories = tuple(dict.fromkeys((directory, target_directory, canonical)))
        timeout = aiohttp.ClientTimeout(total=DIRECTORY_BOOTSTRAP_TIMEOUT)
        try:
            loc_resp = await self._request_json("GET", "/api/location", directory=target_directory, timeout=timeout)
            _verify_canonical_directory(
                target_directory,
                _extract_location_response_directory(loc_resp),
                context="OpenCode V2 /api/location",
            )
            # Trigger domain plugin setup so V2 runs setup(ctx) and writes the ready marker.
            await self._request_json("GET", "/api/agent", directory=target_directory, timeout=timeout)
        except asyncio.TimeoutError as exc:
            raise OpenCodeDirectoryBootstrapTimeoutError(
                f"OpenCode 2.x did not finish bootstrapping {directory} within {DIRECTORY_BOOTSTRAP_TIMEOUT}s"
            ) from exc

        if self._plugin_ready_dir is not None and self._v2_generation_id:
            require_hub = bool(self._active_model_hub_provider_ids())
            deadline = time.monotonic() + min(_PLUGIN_READY_WAIT_SECONDS, float(DIRECTORY_BOOTSTRAP_TIMEOUT))
            while True:
                if await asyncio.to_thread(
                    verify_v2_plugin_ready,
                    self._plugin_ready_dir,
                    generation_id=self._v2_generation_id,
                    directories=directories,
                    require_hub_mode=require_hub,
                ):
                    return
                if time.monotonic() >= deadline:
                    break
                await asyncio.sleep(_PLUGIN_READY_POLL_SECONDS)
            raise OpenCodePluginNotReadyError(directory)

    async def ensure_plugin_ready(self, directory: str) -> None:
        """Verify the managed V2 plugin is active for *directory* without redundant HTTP calls."""
        if self._plugin_ready_dir is None or not self._v2_generation_id:
            return
        target_directory = os.path.abspath(directory)
        canonical = os.path.realpath(target_directory)
        directories = tuple(dict.fromkeys((directory, target_directory, canonical)))
        require_hub = bool(self._active_model_hub_provider_ids())
        if await asyncio.to_thread(
            verify_v2_plugin_ready,
            self._plugin_ready_dir,
            generation_id=self._v2_generation_id,
            directories=directories,
            require_hub_mode=require_hub,
        ):
            return
        await self.ensure_directory_ready(target_directory)

    async def wait_for_migration(self) -> None:
        deadline = time.monotonic() + _MIGRATION_WAIT_TIMEOUT_SECONDS
        last_error: Optional[str] = None
        while time.monotonic() < deadline:
            try:
                status_code, payload = await self._request_json(
                    "GET",
                    "/api/experimental/migration/v1",
                    timeout=aiohttp.ClientTimeout(total=10),
                    return_status=True,
                )
            except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                last_error = type(exc).__name__
                await asyncio.sleep(_MIGRATION_POLL_SECONDS)
                continue
            except (RuntimeError, ValueError) as exc:
                raise OpenCodeHistoryContinuityError(
                    "migration_unavailable",
                    f"OpenCode 2.x returned a malformed migration status response: {exc}",
                ) from exc
            if status_code == 404:
                return
            if status_code in (429, 500, 502, 503, 504):
                last_error = f"HTTP {status_code}"
                await asyncio.sleep(_MIGRATION_POLL_SECONDS)
                continue
            if status_code < 200 or status_code >= 300:
                raise OpenCodeHistoryContinuityError(
                    "migration_unavailable",
                    f"OpenCode 2.x migration status check failed (HTTP {status_code}).",
                )
            if not isinstance(payload, dict):
                raise OpenCodeHistoryContinuityError(
                    "migration_unavailable",
                    "OpenCode 2.x returned a malformed migration status response.",
                )
            status_obj = payload.get("data") if isinstance(payload.get("data"), dict) else payload
            state = str(status_obj.get("status") or "").strip().lower()
            if state == "completed":
                return
            if state in ("error", "failed"):
                raise OpenCodeHistoryContinuityError(
                    "migration_failed",
                    "OpenCode 2.x failed to migrate V1 session history.",
                )
            if state in ("required", "running", "pending", "in_progress", "migrating"):
                await asyncio.sleep(_MIGRATION_POLL_SECONDS)
                continue
            raise OpenCodeHistoryContinuityError(
                "migration_unavailable",
                "OpenCode 2.x returned an unexpected migration status.",
            )
        if last_error:
            raise OpenCodeHistoryContinuityError(
                "migration_unavailable",
                f"OpenCode 2.x migration status remained unavailable ({last_error}).",
            )
        raise OpenCodeHistoryContinuityError(
            "migration_incomplete",
            "OpenCode 2.x did not finish migrating V1 session history in time.",
        )

    async def create_session(self, directory: str, title: Optional[str] = None) -> Dict[str, Any]:
        target_directory = os.path.abspath(directory)
        body: Dict[str, Any] = {"location": {"directory": target_directory}}
        if title:
            body["title"] = title
        resp = await self._request_json("POST", "/api/session", directory=target_directory, json_body=body)
        session = dict(resp["data"]) if isinstance(resp, dict) and isinstance(resp.get("data"), dict) else dict(resp)
        _verify_canonical_directory(
            target_directory,
            _extract_session_directory(session),
            context="OpenCode V2 create_session",
        )
        return session

    async def fork_session(
        self,
        source_session_id: str,
        directory: str,
        message_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        target_directory = os.path.abspath(directory)
        source = await self.get_session(source_session_id, target_directory, raise_on_error=True)
        if source is None:
            raise RuntimeError(f"OpenCode V2 source session {source_session_id} not found")
        body: Dict[str, Any] = {"before": message_id} if message_id else {}
        status, resp = await self._request_json(
            "POST", f"/api/session/{source_session_id}/fork", directory=target_directory, json_body=body,
            return_status=True,
        )
        # A bound session can still be empty if the first prompt never landed.
        if not message_id and status == 400 and resp == f"HTTP 400: Cannot fork empty session: {source_session_id}":
            return await self.create_session(target_directory)
        if status >= 300:
            raise RuntimeError(f"OpenCode V2 POST /api/session/{source_session_id}/fork failed: {resp}")
        forked = dict(resp["data"]) if isinstance(resp, dict) and isinstance(resp.get("data"), dict) else dict(resp)
        _verify_canonical_directory(
            target_directory,
            _extract_session_directory(forked),
            context=f"OpenCode V2 fork_session({source_session_id})",
        )
        return forked

    @staticmethod
    def _write_session_system_prompt(
        plugin_ready_dir: Path,
        session_id: str,
        system: Optional[str],
    ) -> None:
        sys_path = plugin_ready_dir / f"sys_{hashlib.sha256(session_id.encode('utf-8')).hexdigest()}.txt"
        if system and system.strip():
            plugin_ready_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
            write_atomic(sys_path, system, mode=0o600)
        else:
            try:
                sys_path.unlink(missing_ok=True)
            except OSError:
                pass

    async def _prepare_turn_controls(
        self,
        session_id: str,
        directory: str,
        *,
        agent: Optional[str],
        model: Optional[Dict[str, str]],
        reasoning_effort: Optional[str],
        system: Optional[str],
    ) -> None:
        if agent:
            await self._request_json(
                "POST",
                f"/api/session/{session_id}/agent",
                directory=directory,
                json_body={"agent": agent},
                timeout=_V2_CONTROL_TIMEOUT,
            )
        if model and model.get("providerID") and model.get("modelID"):
            model_payload: Dict[str, Any] = {
                "providerID": model["providerID"],
                "id": model["modelID"],
            }
            variant = self._normalize_variant(reasoning_effort)
            if variant:
                model_payload["variant"] = variant
            await self._request_json(
                "POST",
                f"/api/session/{session_id}/model",
                directory=directory,
                json_body={"model": model_payload},
                timeout=_V2_CONTROL_TIMEOUT,
            )
        if self._plugin_ready_dir is not None:
            await asyncio.to_thread(
                self._write_session_system_prompt,
                self._plugin_ready_dir,
                session_id,
                system,
            )

    async def _send_prompt(
        self,
        session_id: str,
        directory: str,
        text: str,
        *,
        agent: Optional[str] = None,
        model: Optional[Dict[str, str]] = None,
        reasoning_effort: Optional[str] = None,
        system: Optional[str] = None,
        attempt_id: Optional[str] = None,
        is_steer: bool = False,
        as_prompt_async: bool = False,
    ) -> Optional[Dict[str, Any]]:
        await self.ensure_plugin_ready(directory)
        if not is_steer:
            await self._prepare_turn_controls(
                session_id,
                directory,
                agent=agent,
                model=model,
                reasoning_effort=reasoning_effort,
                system=system,
            )
        body: Dict[str, Any] = {"text": text, "delivery": "steer"}
        msg_id: Optional[str] = None
        if attempt_id:
            msg_id = native_message_id_for_attempt(attempt_id)
            body["id"] = msg_id
            body["metadata"] = {V2_ATTEMPT_METADATA_KEY: attempt_id}

        self._last_prompt_started_at[session_id] = time.time()
        status, result = await self._request_json(
            "POST",
            f"/api/session/{session_id}/prompt",
            directory=directory,
            json_body=body,
            timeout=aiohttp.ClientTimeout(total=60) if as_prompt_async else aiohttp.ClientTimeout(total=None),
            return_status=True,
            ignore_2xx_body=as_prompt_async,
        )
        if status not in (200, 201, 202, 204):
            if as_prompt_async:
                raise OpenCodePromptRejectedError(status, str(result))
            raise RuntimeError(f"Failed to send OpenCode V2 prompt: {result}")
        if as_prompt_async:
            return None
        data = result.get("data") if isinstance(result, dict) and isinstance(result.get("data"), dict) else {}
        return {
            "info": {"id": str(data.get("id") or msg_id or ""), "role": "user"},
            "parts": [{"type": "text", "text": text}],
        }

    async def send_message(
        self,
        session_id: str,
        directory: str,
        text: str,
        agent: Optional[str] = None,
        model: Optional[Dict[str, str]] = None,
        reasoning_effort: Optional[str] = None,
        *,
        is_steer: bool = False,
    ) -> Dict[str, Any]:
        return (
            await self._send_prompt(
                session_id,
                directory,
                text,
                agent=agent,
                model=model,
                reasoning_effort=reasoning_effort,
                is_steer=is_steer,
                as_prompt_async=False,
            )
            or {}
        )

    async def prompt_async(
        self,
        session_id: str,
        directory: str,
        text: str,
        attempt_id: Optional[str] = None,
        agent: Optional[str] = None,
        model: Optional[Dict[str, str]] = None,
        reasoning_effort: Optional[str] = None,
        system: Optional[str] = None,
        tools: Optional[Dict[str, bool]] = None,
        *,
        is_steer: bool = False,
    ) -> None:
        _ = tools
        await self._send_prompt(
            session_id,
            directory,
            text,
            agent=agent,
            model=model,
            reasoning_effort=reasoning_effort,
            system=system,
            attempt_id=attempt_id,
            is_steer=is_steer,
            as_prompt_async=True,
        )

    async def list_pending_inbox_items(
        self, session_id: str, directory: str
    ) -> List[Dict[str, Any]]:
        """Return all pending V2 inbox items, requiring HTTP 200 and valid item IDs."""
        status, resp = await self._request_json(
            "GET",
            f"/api/session/{session_id}/inbox",
            directory=directory,
            return_status=True,
        )
        if status != 200:
            raise RuntimeError(
                f"OpenCode V2 GET /inbox returned unexpected HTTP {status}"
            )
        if not isinstance(resp, dict) or not isinstance(resp.get("data"), list):
            raise RuntimeError("OpenCode V2 GET /inbox returned malformed payload")
        items: List[Dict[str, Any]] = []
        for item in resp["data"]:
            if not isinstance(item, dict):
                raise RuntimeError("OpenCode V2 GET /inbox returned malformed item")
            try:
                _validate_v2_inbox_item_id(item.get("id"))
            except ValueError as exc:
                raise RuntimeError(f"OpenCode V2 GET /inbox returned item without valid id: {exc}") from exc
            items.append(item)
        return items

    async def cancel_pending_inbox_item(
        self, session_id: str, directory: str, inbox_id: str
    ) -> bool:
        """Delete one exact pending V2 inbox item by validated ID. Returns True on 200/204/404."""
        normalized_id = _validate_v2_inbox_item_id(inbox_id)
        status, body = await self._request_json(
            "DELETE",
            f"/api/session/{session_id}/inbox/{normalized_id}",
            directory=directory,
            allow_404=True,
            return_status=True,
        )
        if status in (200, 204, 404):
            return True
        raise RuntimeError(
            f"OpenCode V2 DELETE /api/session/{session_id}/inbox/{normalized_id} failed: {body}"
        )

    async def find_pending_attempt(
        self, session_id: str, directory: str, attempt_id: str
    ) -> Optional[str]:
        if not attempt_id:
            return None
        items = await self.list_pending_inbox_items(session_id, directory)
        return match_pending_inbox_item_id(items, attempt_id)

    async def list_messages(
        self,
        session_id: str,
        directory: str,
        *,
        stop_at_ids: Optional[set[str]] = None,
        tail_only: bool = False,
    ) -> List[Dict[str, Any]]:
        """Read messages newest-first, deduplicating overlaps and stopping at *stop_at_ids*.

        When *tail_only* is True, stops after the newest page that contains at least
        one usable normalized ``user``/``assistant`` message (skipping pages that
        consist solely of control rows). Raises if pagination hits the page cap
        before exhausting history, reaching *stop_at_ids*, or finding a usable
        message, so truncated evidence never silently settles a turn or leaves an
        empty baseline on a large imported session.
        """
        boundary = {str(mid) for mid in (stop_at_ids or ()) if mid}
        desc_rows: List[Dict[str, Any]] = []
        seen_ids: set[str] = set()
        seen_cursors: set[str] = set()
        cursor: Optional[str] = None
        reached_boundary = False
        has_usable_message = False
        has_more = False

        for _page in range(_MESSAGE_MAX_PAGES):
            # V2 /api/session/:id/message accepts `order` ONLY on page 1 (without `cursor`).
            params: Dict[str, str] = {"limit": str(_MESSAGE_PAGE_LIMIT)}
            if cursor is None:
                params["order"] = "desc"
            else:
                params["cursor"] = cursor
            status, resp = await self._request_json(
                "GET",
                f"/api/session/{session_id}/message",
                directory=directory,
                params=params,
                return_status=True,
            )
            if status != 200:
                raise RuntimeError(
                    f"OpenCode V2 GET /message returned unexpected HTTP {status}"
                )
            if not isinstance(resp, dict) or not isinstance(resp.get("data"), list):
                raise RuntimeError("OpenCode V2 GET /message returned malformed payload")
            batch = resp["data"]
            for item in batch:
                if not isinstance(item, dict):
                    raise RuntimeError("OpenCode V2 GET /message returned malformed item")
                raw_id = item.get("id")
                if not isinstance(raw_id, str) or not raw_id.strip():
                    raise RuntimeError("OpenCode V2 GET /message returned item without valid id")
                row_id = raw_id
                if row_id in seen_ids:
                    continue
                seen_ids.add(row_id)
                if item.get("type") in ("user", "assistant"):
                    has_usable_message = True
                desc_rows.append(item)
                if boundary and row_id in boundary:
                    reached_boundary = True
                    break
            if reached_boundary or (tail_only and has_usable_message):
                has_more = False
                break
            cursor_obj = resp.get("cursor")
            if cursor_obj is None:
                has_more = False
                break
            if not isinstance(cursor_obj, dict):
                raise RuntimeError("OpenCode V2 GET /message returned malformed cursor")
            next_cursor = cursor_obj.get("next")
            if next_cursor is None:
                has_more = False
                break
            if not isinstance(next_cursor, str) or not next_cursor.strip():
                raise RuntimeError("OpenCode V2 GET /message returned malformed cursor.next")
            if next_cursor == cursor or next_cursor in seen_cursors:
                raise RuntimeError("OpenCode V2 GET /message returned repeated cursor.next")
            seen_cursors.add(next_cursor)
            cursor = next_cursor
            has_more = True

        if has_more and not reached_boundary:
            raise RuntimeError(
                f"OpenCode V2 message history for {session_id} exceeded pagination limit before reaching boundary"
            )

        raw_rows = list(reversed(desc_rows))
        normalized: List[Dict[str, Any]] = []
        for row in raw_rows:
            msg_type = row.get("type")
            msg_id = str(row.get("id") or "")
            time_info = dict(row.get("time")) if isinstance(row.get("time"), dict) else {}
            if msg_type == "user":
                text = str(row.get("text") or "")
                info: Dict[str, Any] = {"id": msg_id, "role": "user", "time": time_info}
                part_id: Optional[str] = None
                if isinstance(row.get("metadata"), dict):
                    info["metadata"] = dict(row["metadata"])
                    attempt = row["metadata"].get(V2_ATTEMPT_METADATA_KEY)
                    if isinstance(attempt, str) and attempt.startswith("atm_") and len(attempt) == 36:
                        part_id = f"prt_{attempt[4:]}"
                if part_id is None and msg_id.startswith("msg_") and len(msg_id) == 36:
                    part_id = f"prt_{msg_id[4:]}"
                text_part: Dict[str, Any] = {"type": "text", "text": text}
                if part_id:
                    text_part["id"] = part_id
                parts: List[Dict[str, Any]] = [text_part] if (text or part_id) else []
                normalized.append({"info": info, "parts": parts})
            elif msg_type == "assistant":
                info = {"id": msg_id, "role": "assistant", "time": time_info}
                if isinstance(row.get("agent"), str):
                    info["agent"] = row["agent"]
                if isinstance(row.get("model"), dict):
                    info["providerID"] = row["model"].get("providerID")
                    info["modelID"] = row["model"].get("id")
                    if isinstance(row["model"].get("variant"), str):
                        info["variant"] = row["model"]["variant"]
                if isinstance(row.get("finish"), str):
                    info["finish"] = row["finish"]
                err = _normalize_v2_error(row.get("error"))
                if err is not None:
                    info["error"] = err
                normalized.append({"info": info, "parts": _normalize_v2_parts(row.get("content"))})
            elif msg_type == "idle":
                outcome = str(row.get("outcome") or "")
                if outcome in ("failed", "interrupted"):
                    last_info = normalized[-1]["info"] if normalized else {}
                    if not (last_info.get("role") == "assistant" and last_info.get("error")):
                        err = _normalize_v2_error(row.get("error")) or _normalize_v2_error(
                            {
                                "name": "MessageAbortedError" if outcome == "interrupted" else "Error",
                                "message": f"OpenCode turn {outcome}",
                            }
                        )
                        created = time_info.get("created") or int(time.time() * 1000)
                        normalized.append(
                            {
                                "info": {
                                    "id": msg_id,
                                    "role": "assistant",
                                    "time": {"created": created, "completed": created},
                                    "error": err,
                                },
                                "parts": [],
                            }
                        )
        return normalized

    async def get_version(self) -> Optional[str]:
        try:
            data = await self._request_json(
                "GET", "/api/info", timeout=aiohttp.ClientTimeout(total=5)
            )
            ver = data.get("version") if isinstance(data, dict) else None
            return str(ver) if isinstance(ver, str) and ver.strip() else None
        except Exception as exc:
            logger.debug("OpenCode V2 version check failed: %s", exc)
            return None

    async def get_session_status(
        self, session_id: str, directory: str
    ) -> Optional[Dict[str, Any]]:
        status_code, resp = await self._request_json(
            "GET",
            "/api/session/active",
            directory=directory,
            timeout=_V2_CONTROL_TIMEOUT,
            return_status=True,
        )
        if status_code != 200:
            raise RuntimeError(
                f"OpenCode V2 GET /api/session/active returned unexpected HTTP {status_code}"
            )
        if not isinstance(resp, dict) or not isinstance(resp.get("data"), dict):
            raise RuntimeError("OpenCode V2 GET /api/session/active returned malformed payload")
        data = resp["data"]
        for entry_sid, entry_status in data.items():
            if not isinstance(entry_sid, str) or not entry_sid.strip():
                raise RuntimeError("OpenCode V2 GET /api/session/active returned invalid session key")
            if not isinstance(entry_status, dict):
                raise RuntimeError("OpenCode V2 GET /api/session/active returned malformed status entry")
            entry_type = entry_status.get("type")
            if entry_type not in _VALID_V2_SESSION_STATUS_TYPES:
                raise RuntimeError(
                    f"OpenCode V2 GET /api/session/active returned unsupported status type: {entry_type!r}"
                )
        if session_id not in data:
            return None
        normalized = dict(data[session_id])
        if normalized.get("type") == "running":
            normalized["type"] = "busy"
        return normalized

    async def get_message(self, session_id: str, message_id: str, directory: str) -> Dict[str, Any]:
        for msg in await self.list_messages(session_id, directory, stop_at_ids={message_id}):
            if str((msg.get("info") or {}).get("id") or "") == message_id:
                return msg
        raise RuntimeError(f"OpenCode V2 message {message_id} not found")

    async def abort_session(self, session_id: str, directory: str) -> bool:
        status, _ = await self._request_json(
            "POST",
            f"/api/session/{session_id}/interrupt",
            directory=directory,
            params={"resume": "false"},
            timeout=_V2_CONTROL_TIMEOUT,
            return_status=True,
        )
        return status in (200, 202, 204)

    async def get_session(
        self, session_id: str, directory: str, *, raise_on_error: bool = False
    ) -> Optional[Dict[str, Any]]:
        target_directory = os.path.abspath(directory)
        try:
            resp = await self._request_json(
                "GET", f"/api/session/{session_id}", directory=target_directory, allow_404=True
            )
            if resp is None:
                return None
            session = (
                dict(resp["data"]) if isinstance(resp, dict) and isinstance(resp.get("data"), dict) else dict(resp)
            )
            _verify_canonical_directory(
                target_directory,
                _extract_session_directory(session),
                context=f"OpenCode V2 session {session_id}",
            )
            return session
        except Exception:
            if raise_on_error:
                raise
            return None

    async def get_available_agents(self, directory: str) -> List[Dict[str, Any]]:
        resp = await self._request_json("GET", "/api/agent", directory=directory)
        raw = resp.get("data") if isinstance(resp, dict) else None
        if not isinstance(raw, list):
            return []
        agents: List[Dict[str, Any]] = []
        for item in raw:
            if not isinstance(item, dict):
                continue
            agent_id = str(item.get("id") or "").strip()
            if not agent_id:
                continue
            mode = str(item.get("mode") or "primary")
            hidden = bool(item.get("hidden", False))
            if mode not in ("primary", "all") or hidden:
                continue
            agents.append(
                {
                    "name": agent_id,
                    "display_name": str(item.get("name") or agent_id),
                    "mode": mode,
                    "hidden": hidden,
                    "description": str(item.get("description") or ""),
                }
            )
        return agents

    async def _fetch_provider_catalog(
        self,
        directory: Optional[str],
        *,
        include_integrations: bool = False,
    ) -> Dict[str, Any]:
        # Fetch /api/model before /api/provider: on a cold OpenCode 2.x server,
        # /api/provider can return [] until /api/model initializes the directory.
        model_resp = await self._request_json("GET", "/api/model", directory=directory)
        prov_resp = await self._request_json("GET", "/api/provider", directory=directory)
        int_resp = await self._request_json("GET", "/api/integration", directory=directory)
        providers_raw = prov_resp.get("data") if isinstance(prov_resp, dict) else []
        models_raw = model_resp.get("data") if isinstance(model_resp, dict) else []
        integrations_raw = int_resp.get("data") if isinstance(int_resp, dict) else []

        connections_by_integration: Dict[str, Dict[str, Any]] = {}
        integrations_by_id: Dict[str, Dict[str, Any]] = {}
        for item in integrations_raw if isinstance(integrations_raw, list) else []:
            if not isinstance(item, dict):
                continue
            iid = str(item.get("id") or "").strip()
            if not iid:
                continue
            integrations_by_id[iid] = item
            conns = item.get("connections") if isinstance(item.get("connections"), list) else []
            if not conns:
                continue
            auth_type = "env"
            for conn in conns:
                if isinstance(conn, dict) and conn.get("type") == "credential":
                    method = str(conn.get("method") or "")
                    auth_type = "api" if method == "key" else (method or "oauth")
                    break
            connections_by_integration[iid] = {
                "connected": True,
                "auth_type": auth_type,
                "connections": conns,
            }

        by_id: Dict[str, Dict[str, Any]] = {}
        connected: List[str] = []
        for item in providers_raw if isinstance(providers_raw, list) else []:
            if not isinstance(item, dict):
                continue
            pid = str(item.get("id") or "").strip()
            if not pid:
                continue
            integration_id = str(item.get("integrationID") or pid).strip()
            settings = item.get("settings") if isinstance(item.get("settings"), dict) else {}
            is_public_unauthenticated = (
                pid == "opencode"
                and integration_id not in connections_by_integration
                and settings.get("apiKey") == "public"
            )
            is_connected = (
                integration_id in connections_by_integration
                or (item.get("activation") == "enabled" and not is_public_unauthenticated)
            )
            by_id[pid] = {
                "id": pid,
                "name": str(item.get("name") or pid),
                "models": {},
                "connected": is_connected,
                "integrationID": integration_id,
            }
            if is_connected:
                connected.append(pid)

        for model in models_raw if isinstance(models_raw, list) else []:
            if not isinstance(model, dict):
                continue
            pid = str(model.get("providerID") or "").strip()
            mid = str(model.get("id") or "").strip()
            if not pid or not mid:
                continue
            provider_entry = by_id.setdefault(pid, {"id": pid, "name": pid, "models": {}, "connected": False})
            variants = normalize_opencode_model_variants(model.get("variants"))
            provider_entry["models"][mid] = {
                "id": mid,
                "name": str(model.get("name") or mid),
                "variants": variants,
                "limit": dict(model["limit"]) if isinstance(model.get("limit"), dict) else {},
                "capabilities": dict(model["capabilities"]) if isinstance(model.get("capabilities"), dict) else {},
            }

        if include_integrations:
            for iid, item in integrations_by_id.items():
                if iid in by_id:
                    continue
                is_connected = iid in connections_by_integration
                by_id[iid] = {
                    "id": iid,
                    "name": str(item.get("name") or iid),
                    "models": {},
                    "connected": is_connected,
                    "integrationID": iid,
                }
                if is_connected and iid not in connected:
                    connected.append(iid)

        return {
            "providers": list(by_id.values()),
            "connected": connected,
            "default": {},
            "connections": connections_by_integration,
        }

    async def _get_available_models(
        self,
        directory: str,
        *,
        model_hub_models: dict[str, Any] | None,
    ) -> Dict[str, Any]:
        try:
            catalog = await self._fetch_provider_catalog(directory)
            return _public_opencode_catalog(
                {"providers": catalog["providers"], "default": catalog["default"]},
                runtime_provider_ids=self._active_model_hub_provider_ids(),
                model_hub_models=model_hub_models,
            )
        except Exception as e:
            logger.warning("Failed to get OpenCode V2 available models: %s", e)
            return {"providers": [], "default": {}}

    @staticmethod
    def _merge_config_response(resp: Any) -> Dict[str, Any]:
        if isinstance(resp, dict):
            data = resp.get("data")
            if isinstance(data, dict):
                return dict(data)
            if isinstance(data, list):
                resp = data
            else:
                return dict(resp)
        merged: Dict[str, Any] = {}
        if isinstance(resp, list):
            for layer in resp:
                if not isinstance(layer, dict):
                    continue
                info = layer.get("info")
                if not isinstance(info, dict):
                    continue
                for k, v in info.items():
                    if k in ("policies", "plugins") and isinstance(v, list):
                        prev = merged.get(k)
                        merged[k] = [*(prev if isinstance(prev, list) else []), *v]
                    elif isinstance(v, dict) and isinstance(merged.get(k), dict):
                        merged[k] = {**merged[k], **v}
                    else:
                        merged[k] = v
        return merged

    async def get_default_config(self, directory: str) -> Dict[str, Any]:
        try:
            resp = await self._request_json("GET", "/api/config", directory=directory)
        except Exception as e:
            logger.warning("Failed to get OpenCode V2 default config: %s", e)
            return {}
        data = self._merge_config_response(resp)
        out: Dict[str, Any] = dict(data)
        if isinstance(data.get("model"), dict):
            pid = data["model"].get("providerID")
            mid = data["model"].get("id")
            if pid and mid:
                out["model"] = f"{pid}/{mid}"
        return out

    async def direct_picker_get(self, endpoint: str, directory: str) -> Dict[str, Any]:
        if self._active_model_hub_provider_ids() or endpoint not in (
            "/path",
            "/config",
            "/provider",
            "/config/providers",
        ):
            raise ValueError("not a direct picker read")
        if endpoint == "/path":
            target_directory = os.path.abspath(directory)
            resp = await self._request_json("GET", "/api/location", directory=target_directory)
            reported = _extract_location_response_directory(resp)
            return {"directory": os.path.realpath(reported) if reported else ""}
        if endpoint == "/config":
            resp = await self._request_json("GET", "/api/config", directory=directory)
            return self._merge_config_response(resp)
        if endpoint == "/config/providers":
            catalog = await self._fetch_provider_catalog(directory)
            return {"providers": catalog["providers"], "default": catalog["default"]}
        catalog = await self._fetch_provider_catalog(directory)
        return {"all": catalog["providers"], "connected": catalog["connected"], "default": catalog["default"]}

    async def direct_picker_providers(self, directory: str) -> List[Dict[str, Any]]:
        catalog = await self._fetch_provider_catalog(directory)
        return [p for p in catalog["providers"] if p.get("connected")]

    async def get_providers(self) -> Dict[str, Any]:
        try:
            catalog = await self._fetch_provider_catalog(None, include_integrations=True)
            runtime_ids = self._active_model_hub_provider_ids()
            connections = {
                pid: info
                for pid, info in catalog["connections"].items()
                if pid not in runtime_ids
            }
            return _public_opencode_catalog(
                {
                    "all": catalog["providers"],
                    "connected": catalog["connected"],
                    "default": catalog["default"],
                    "connections": connections,
                },
                runtime_provider_ids=runtime_ids,
            )
        except Exception as e:
            logger.warning("Failed to get OpenCode V2 providers: %s", e)
            return {}

    async def _list_v2_provider_integrations(
        self,
        *,
        strict: bool = False,
    ) -> tuple[Dict[str, str], Dict[str, List[str]]]:
        """Return ``(provider_id -> integration_id, integration_id -> [provider_ids])``."""
        runtime_ids = set(self._active_model_hub_provider_ids())
        resp = await self._request_json("GET", "/api/provider")
        items = resp.get("data") if isinstance(resp, dict) else resp
        if not isinstance(items, list) or not items:
            # A cold Direct V2 server returns an empty /api/provider list until
            # /api/model initializes the provider catalog. Warm it before reading
            # so sole-vs-shared alias checks never see a truncated provider list.
            try:
                await self._request_json("GET", "/api/model")
                resp = await self._request_json("GET", "/api/provider")
                items = resp.get("data") if isinstance(resp, dict) else resp
            except Exception:
                logger.debug("Could not warm V2 provider catalog via /api/model", exc_info=True)
        if strict and not isinstance(items, list):
            raise OpenCodeV2CredentialReadError("Malformed OpenCode V2 /api/provider response")
        loaded_provider_list = isinstance(items, list) and bool(items)
        provider_to_integration: Dict[str, str] = {}
        integration_to_providers: Dict[str, List[str]] = {}

        def _register(pid: str, iid: str) -> None:
            if not pid or pid in runtime_ids:
                return
            resolved_iid = iid or pid
            provider_to_integration.setdefault(pid, resolved_iid)
            providers = integration_to_providers.setdefault(resolved_iid, [])
            if pid not in providers:
                providers.append(pid)

        live_explicit_provider_ids: set[str] = set()
        visible_provider_ids: set[str] = set()
        for item in items if isinstance(items, list) else []:
            if not isinstance(item, dict):
                continue
            pid = str(item.get("id") or "").strip()
            if not pid:
                continue
            visible_provider_ids.add(pid)
            explicit_iid = str(item.get("integrationID") or "").strip()
            if explicit_iid:
                live_explicit_provider_ids.add(pid)
            iid = explicit_iid or pid
            _register(pid, iid)

        # In Hub mode, provider.transform removes native providers from /api/provider.
        # Supplement with /api/config provider integrationID declarations and
        # /api/integration canonical IDs so alias-to-integration ownership stays intact.
        # Always query /api/integration (even in Direct mode) so a cold V2 server
        # initializes its integration registry before connect/key or OAuth calls.
        api_config_provider_ids: set[str] = set()
        try:
            from vibe.opencode_config import iter_opencode_config_providers

            cfg_resp = await self._request_json("GET", "/api/config")
            merged_cfg = self._merge_config_response(cfg_resp)
            for pid, pcfg in iter_opencode_config_providers(merged_cfg).items():
                if not isinstance(pcfg, dict):
                    continue
                api_config_provider_ids.add(pid)
                declared_iid = str(pcfg.get("integrationID") or "").strip()
                if declared_iid:
                    live_explicit_provider_ids.add(pid)
                    _register(pid, declared_iid)
        except Exception:
            logger.debug("Could not supplement V2 provider integrations from /api/config", exc_info=True)

        known_integration_ids: set[str] = set()
        canonical_builtin_ids: set[str] = set()
        connected_integration_ids: set[str] = set()
        try:
            int_resp = await self._request_json("GET", "/api/integration")
            int_items = int_resp.get("data") if isinstance(int_resp, dict) else int_resp
            if strict and not isinstance(int_items, list):
                raise OpenCodeV2CredentialReadError("Malformed OpenCode V2 /api/integration response")
            for item in int_items if isinstance(int_items, list) else []:
                if not isinstance(item, dict):
                    continue
                iid = str(item.get("id") or "").strip()
                if iid:
                    known_integration_ids.add(iid)
                    methods = item.get("methods") if isinstance(item.get("methods"), list) else []
                    if any(
                        isinstance(m, dict) and str(m.get("type") or "").strip() in {"oauth", "env", "external"}
                        for m in methods
                    ):
                        canonical_builtin_ids.add(iid)
                    if isinstance(item.get("connections"), list) and item.get("connections"):
                        connected_integration_ids.add(iid)
                    if runtime_ids or not loaded_provider_list or iid in canonical_builtin_ids or iid in connected_integration_ids:
                        _register(iid, iid)
        except OpenCodeV2CredentialReadError:
            raise
        except Exception as exc:
            if strict:
                raise OpenCodeV2CredentialReadError(
                    f"Failed to read OpenCode V2 /api/integration registry: {exc}"
                ) from exc
            logger.debug("Could not supplement V2 provider integrations from /api/integration", exc_info=True)

        # OpenCode 2.x GET /api/config strips provider `integrationID` fields.
        # Supplement declared aliases from the user's opencode.json when the
        # integration registry is populated, the provider has no proven live
        # canonical mapping or built-in/visible-connected identity, and the target
        # integrationID exists in /api/integration.
        if known_integration_ids:
            try:
                from vibe.opencode_config import iter_opencode_config_providers, load_first_opencode_user_config

                probe = await asyncio.to_thread(load_first_opencode_user_config)
                if probe is not None and isinstance(probe.config, dict):
                    remapped_known_integrations: set[str] = set()
                    for pid, pcfg in iter_opencode_config_providers(probe.config).items():
                        if not isinstance(pcfg, dict) or not pid or pid in runtime_ids:
                            continue
                        declared_iid = str(pcfg.get("integrationID") or "").strip()
                        if not declared_iid or declared_iid == pid:
                            continue
                        if declared_iid not in known_integration_ids:
                            continue
                        if (
                            (pid not in api_config_provider_ids and pid not in known_integration_ids)
                            or pid in live_explicit_provider_ids
                            or pid in canonical_builtin_ids
                            or (pid in connected_integration_ids and pid in visible_provider_ids)
                        ):
                            continue
                        existing_iid = provider_to_integration.get(pid)
                        if existing_iid is not None and existing_iid != pid:
                            continue
                        if (
                            existing_iid == pid
                            and pid not in connected_integration_ids
                            and pid not in known_integration_ids
                            and len(integration_to_providers.get(pid) or []) <= 1
                        ):
                            old_siblings = integration_to_providers.get(pid)
                            if old_siblings and pid in old_siblings:
                                old_siblings.remove(pid)
                                if not old_siblings:
                                    integration_to_providers.pop(pid, None)
                        if pid in known_integration_ids:
                            remapped_known_integrations.add(pid)
                        provider_to_integration[pid] = declared_iid
                        providers = integration_to_providers.setdefault(declared_iid, [])
                        if pid not in visible_provider_ids or pid in known_integration_ids:
                            if declared_iid not in providers:
                                providers.append(declared_iid)
                        if pid not in providers:
                            providers.append(pid)
                    # Order-independent: if a known integration R was remapped on disk (R->T)
                    # and another provider Q points to R, keep R registered on integration R
                    # so disconnecting Q cannot claim sole ownership and delete R's credential.
                    for iid in remapped_known_integrations:
                        if iid in integration_to_providers and iid not in integration_to_providers[iid]:
                            integration_to_providers[iid].append(iid)
            except Exception:
                logger.debug("Could not supplement V2 provider aliases from user opencode.json", exc_info=True)

        return provider_to_integration, integration_to_providers

    async def lookup_integration_aliases(self, provider_id: str) -> tuple[str, List[str]]:
        """Best-effort alias lookup. Falls back to the provider ID; never authorizes deletion."""
        pid = str(provider_id or "").strip()
        if not pid:
            return "", []
        try:
            provider_to_integration, integration_to_providers = await self._list_v2_provider_integrations()
        except Exception as exc:
            logger.debug("Failed to resolve V2 integrationID for %s via /api/provider: %s", pid, exc)
            return pid, [pid]
        iid = provider_to_integration.get(pid, pid)
        siblings = list(integration_to_providers.get(iid) or [pid])
        return iid, siblings

    async def _fetch_provider_auth_methods(self, *, include_form_keys: bool = False) -> Dict[str, List[Dict[str, Any]]]:
        resp = await self._request_json("GET", "/api/integration")
        try:
            provider_to_integration, integration_to_providers = await self._list_v2_provider_integrations()
        except Exception:
            provider_to_integration, integration_to_providers = {}, {}
        items = resp.get("data") if isinstance(resp, dict) else []
        methods_by_integration: Dict[str, List[Dict[str, Any]]] = {}
        for item in items if isinstance(items, list) else []:
            if not isinstance(item, dict):
                continue
            iid = str(item.get("id") or "").strip()
            if not iid:
                continue
            methods: List[Dict[str, Any]] = []
            for m in item.get("methods") if isinstance(item.get("methods"), list) else []:
                if not isinstance(m, dict):
                    continue
                entry: Dict[str, Any] = {
                    "type": str(m.get("type") or "api"),
                    "label": str(m.get("label") or m.get("id") or ""),
                    "methodID": str(m.get("id") or ""),
                }
                if include_form_keys and isinstance(m.get("form"), list):
                    entry["_form_keys"] = [
                        str(field.get("key") or "").strip()
                        for field in m["form"]
                        if isinstance(field, dict) and str(field.get("key") or "").strip()
                    ]
                methods.append(entry)
            if methods:
                methods_by_integration[iid] = methods

        methods_by_provider: Dict[str, List[Dict[str, Any]]] = dict(methods_by_integration)
        for iid, methods in methods_by_integration.items():
            for pid in integration_to_providers.get(iid, ()):
                methods_by_provider.setdefault(pid, methods)
        # An alias resolved to a canonical integration must inherit that canonical
        # integration's auth methods rather than any synthetic key-only entry.
        for pid, target_iid in provider_to_integration.items():
            if target_iid in methods_by_integration:
                methods_by_provider[pid] = methods_by_integration[target_iid]
        return methods_by_provider

    async def get_provider_auth(self) -> Dict[str, Any]:
        try:
            return await self._fetch_provider_auth_methods(include_form_keys=False)
        except Exception as e:
            logger.warning("Failed to get OpenCode V2 provider/auth: %s", e)
            return {}

    async def set_api_key_auth(self, provider_id: str, api_key: str) -> None:
        integration_id, _ = await self.lookup_integration_aliases(provider_id)
        encoded = _url_quote(integration_id, safe="")
        await self._request_json("POST", f"/api/integration/{encoded}/connect/key", json_body={"key": api_key})

    async def remove_provider_auth(self, provider_id: str) -> bool:
        pid = str(provider_id or "").strip()
        try:
            provider_to_integration, integration_to_providers = await self._list_v2_provider_integrations(strict=True)
        except OpenCodeV2CredentialReadError:
            raise
        except Exception as exc:
            raise OpenCodeV2CredentialReadError(
                f"Failed to resolve OpenCode V2 integration for '{pid}': {exc}"
            ) from exc
        resp = await self._request_json("GET", "/api/credential")
        creds = resp.get("data") if isinstance(resp, dict) else None
        if not isinstance(creds, list):
            raise OpenCodeV2CredentialReadError("Malformed OpenCode V2 /api/credential response")
        for cred in creds:
            if (
                not isinstance(cred, dict)
                or not isinstance(cred.get("id"), str)
                or not cred["id"].strip()
                or not isinstance(cred.get("integrationID"), str)
                or not cred["integrationID"].strip()
            ):
                raise OpenCodeV2CredentialReadError("Malformed OpenCode V2 /api/credential entry")
        if pid not in provider_to_integration:
            if creds:
                raise OpenCodeV2CredentialReadError(
                    f"Cannot verify OpenCode V2 integration mapping for '{pid}' while credentials are present"
                )
            db_rows = await asyncio.to_thread(read_v2_credential_metadata_sync, strict=True)
            if any(row.get("active") for row in db_rows):
                raise OpenCodeV2CredentialReadError(
                    f"OpenCode V2 /api/credential returned empty while opencode.db still has active credentials for '{pid}'"
                )
            return False
        integration_id = provider_to_integration[pid]
        siblings = list(integration_to_providers.get(integration_id) or [pid])
        matching_cred_ids = [
            cred["id"].strip()
            for cred in creds
            if cred["integrationID"].strip() == integration_id
        ]
        if not matching_cred_ids:
            db_rows = await asyncio.to_thread(read_v2_credential_metadata_sync, strict=True)
            if any(
                row.get("active") and str(row.get("integration_id") or "").strip() == integration_id
                for row in db_rows
            ):
                raise OpenCodeV2CredentialReadError(
                    f"OpenCode V2 /api/credential did not list active opencode.db login for '{integration_id}'"
                )
            return False
        other_siblings = [s for s in siblings if s != pid]
        if pid != integration_id and other_siblings:
            raise OpenCodeSharedIntegrationError(
                f"Provider '{pid}' shares OpenCode integration '{integration_id}' with "
                f"{', '.join(other_siblings)}; disconnect '{integration_id}' directly to remove the shared credential."
            )
        for cred_id in matching_cred_ids:
            encoded = _url_quote(cred_id, safe="")
            try:
                await self._request_json("DELETE", f"/api/credential/{encoded}", allow_404=False)
            except Exception as exc:
                raise OpenCodeV2CredentialReadError(
                    f"Failed to delete OpenCode V2 credential '{cred_id}' for '{integration_id}': {exc}"
                ) from exc
        post_db_rows = await asyncio.to_thread(read_v2_credential_metadata_sync, strict=True)
        if any(
            row.get("active") and str(row.get("integration_id") or "").strip() == integration_id
            for row in post_db_rows
        ):
            raise OpenCodeV2CredentialReadError(
                f"OpenCode V2 opencode.db still holds an active login for '{integration_id}' after DELETE"
            )
        return True

    async def start_provider_oauth(
        self,
        provider_id: str,
        *,
        method: int = 0,
        prompt_answers: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        integration_id, _ = await self.lookup_integration_aliases(provider_id)
        try:
            auth_map = await self._fetch_provider_auth_methods(include_form_keys=True)
        except Exception:
            auth_map = await self.get_provider_auth()
        methods = auth_map.get(provider_id) or auth_map.get(integration_id) or []
        if method < 0 or method >= len(methods):
            raise RuntimeError(f"OpenCode V2 OAuth method index {method} not found for {provider_id}")
        selected = methods[method]
        method_id = str(selected.get("methodID") or "").strip()
        body: Dict[str, Any] = {}
        if method_id:
            body["methodID"] = method_id
        if isinstance(prompt_answers, dict) and prompt_answers:
            declared_keys = selected.get("_form_keys")
            if isinstance(declared_keys, list) and declared_keys:
                allowed = set(declared_keys)
                answer = {
                    str(k): v
                    for k, v in prompt_answers.items()
                    if str(k) in allowed and v is not None
                }
            else:
                answer = {str(k): v for k, v in prompt_answers.items() if v is not None}
            if answer:
                body["answer"] = answer
        encoded = _url_quote(integration_id, safe="")
        resp = await self._request_json(
            "POST",
            f"/api/integration/{encoded}/connect/oauth",
            json_body=body,
        )
        data = resp.get("data") if isinstance(resp, dict) and isinstance(resp.get("data"), dict) else {}
        return {
            "url": str(data.get("url") or ""),
            "instructions": str(data.get("instructions") or ""),
            "method": str(data.get("mode") or "auto"),
            "attemptID": str(data.get("attemptID") or ""),
        }

    async def wait_provider_oauth(
        self,
        provider_id: str,
        *,
        method: int = 0,
        prompt_answers: Optional[Dict[str, Any]] = None,
        timeout: float = 900.0,
        code: str | None = None,
        attempt_id: str | None = None,
    ) -> Dict[str, Any]:
        _ = (method, prompt_answers)
        if not attempt_id:
            raise RuntimeError("OpenCode V2 OAuth attempt ID is required")
        integration_id, _ = await self.lookup_integration_aliases(provider_id)
        encoded_pid = _url_quote(integration_id, safe="")
        encoded_aid = _url_quote(attempt_id, safe="")
        base_path = f"/api/integration/{encoded_pid}/connect/oauth/{encoded_aid}"
        if code:
            await self._request_json(
                "POST",
                f"{base_path}/complete",
                json_body={"code": code},
                timeout=aiohttp.ClientTimeout(total=timeout),
            )
            return {}
        deadline = time.monotonic() + timeout
        poll_timeout = aiohttp.ClientTimeout(total=15)
        while time.monotonic() < deadline:
            payload = await self._request_json("GET", base_path, timeout=poll_timeout)
            data = payload.get("data") if isinstance(payload, dict) and isinstance(payload.get("data"), dict) else {}
            status = str(data.get("status") or "").lower()
            if status == "complete":
                return {}
            if status in ("failed", "expired"):
                msg = str(data.get("message") or status)
                raise RuntimeError(f"OpenCode V2 OAuth {status}: {msg}")
            await asyncio.sleep(0.5)
        raise TimeoutError("OpenCode V2 OAuth timed out")

    async def cancel_provider_oauth(self, provider_id: str, attempt_id: str) -> None:
        if not attempt_id:
            return
        integration_id, _ = await self.lookup_integration_aliases(provider_id)
        encoded_pid = _url_quote(integration_id, safe="")
        encoded_aid = _url_quote(attempt_id, safe="")
        await self._request_json(
            "DELETE",
            f"/api/integration/{encoded_pid}/connect/oauth/{encoded_aid}",
            allow_404=True,
        )


class OpenCodeV2Generation(_OpenCodeGenerationLifecycle, OpenCodeV2ServerClient):
    """One V2 ``opencode serve`` process sharing the exact generation lifecycle without diamond inheritance."""

    def __init__(
        self,
        *,
        generation_id: str,
        pid: int,
        port: int,
        spec_digest: str,
        process_created_at: float | None,
        process_start_token: str | None = None,
        released_identity: bool = False,
        host: str = DEFAULT_OPENCODE_HOST,
        binary: str = "",
        binary_version: Optional[str] = None,
        auth_secret: Optional[str] = None,
        plugin_ready_dir: Optional[Path] = None,
        caller_context_path: Optional[str] = None,
        model_hub_overlay_hash: Optional[str] = None,
        model_hub_provider_ids: tuple[str, ...] = (),
        active_run_sessions: Iterable[str] = (),
        leases: Optional[Mapping[str, float]] = None,
        started_at: float | None = None,
        desktop_runtime_id: Any = None,
        process: Optional[Process] = None,
        request_timeout_seconds: int = 60,
    ) -> None:
        OpenCodeV2ServerClient.__init__(
            self,
            f"http://{host}:{port}",
            request_timeout_seconds=request_timeout_seconds,
            model_hub_provider_ids=model_hub_provider_ids,
            auth_secret=auth_secret,
            generation_id=generation_id,
            plugin_ready_dir=plugin_ready_dir,
        )
        self._init_generation_lifecycle(
            generation_id=generation_id,
            pid=pid,
            port=port,
            spec_digest=spec_digest,
            process_created_at=process_created_at,
            process_start_token=process_start_token,
            released_identity=released_identity,
            host=host,
            binary=binary,
            binary_version=binary_version,
            caller_context_path=caller_context_path,
            model_hub_overlay_hash=model_hub_overlay_hash,
            active_run_sessions=active_run_sessions,
            leases=leases,
            started_at=started_at,
            desktop_runtime_id=desktop_runtime_id,
            process=process,
        )

    async def is_healthy(self) -> bool:
        try:
            status, data = await self._request_json(
                "GET",
                "/api/info",
                timeout=aiohttp.ClientTimeout(total=5),
                return_status=True,
            )
            if status != 200 or not isinstance(data, dict):
                return False
            raw_version = data.get("version")
            if not isinstance(raw_version, str) or not raw_version.strip():
                return False
            reported = raw_version.strip().lstrip("vV")
            major = parse_major_version(reported)
            if major != 2:
                if major is not None:
                    self._protocol_conflict_version = raw_version.strip()
                return False
            expected_raw = getattr(self, "binary_version", None)
            if isinstance(expected_raw, str) and expected_raw.strip():
                expected = expected_raw.strip().lstrip("vV")
                if parse_major_version(expected) == 2 and reported != expected:
                    self._protocol_conflict_version = raw_version.strip()
                    return False
            info_pid = data.get("pid")
            if isinstance(info_pid, int) and not isinstance(info_pid, bool) and info_pid > 0:
                if not await asyncio.to_thread(_pid_in_tree, self.pid, info_pid):
                    return False
            return True
        except Exception as exc:
            logger.debug("OpenCode V2 health check failed: %s", exc)
            return False
