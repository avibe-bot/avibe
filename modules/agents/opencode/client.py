from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime
import json
import logging
import os
from pathlib import Path
import re
import time
from urllib.parse import quote as _url_quote
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Dict, List, Optional, Sequence

import aiohttp

from core.handlers.model_hub.identifiers import OPENCODE_PROVIDER_BY_NATIVE_PROTOCOL
from vibe.opencode_config import (
    OPENCODE_REASONING_VARIANTS,
    get_opencode_custom_provider_adapter,
    load_first_opencode_user_config,
    opencode_auth_matches_config_profile,
    read_opencode_provider_auth_entries,
)

logger = logging.getLogger(__name__)

PROTOCOL_V1 = "v1"
PROTOCOL_V2 = "v2"
SUPPORTED_PROTOCOLS = frozenset({PROTOCOL_V1, PROTOCOL_V2})

# ``/global/health`` only proves the process is serving. OpenCode bootstraps a
# per-directory instance on that directory's first request, and with any plugin
# configured (Avibe always installs one) the bootstrap waits for OpenCode's own
# npm install into each config directory that has no ``node_modules`` yet: a few
# seconds on a fresh host, longer on a slow line. The bootstrap keeps running
# inside OpenCode if the client gives up, so a later request joins it. This is a
# readiness ceiling, not a request timeout.
DIRECTORY_BOOTSTRAP_TIMEOUT = 300
OPENCODE_LOG_TAIL_BYTES = 2_000_000
_DURABLE_ATTEMPT_ID_RE = re.compile(r"^atm_([0-9a-f]{32})$")
_UNSET = object()


@dataclass(frozen=True)
class OpenCodeImageAttachment:
    """A fitted image attachment ready for OpenCode V1 file parts or V2 files entries."""

    mime: str
    data_base64: str
    filename: Optional[str] = None

    @property
    def data_url(self) -> str:
        return f"data:{self.mime};base64,{self.data_base64}"

    def to_v1_part(self) -> Dict[str, Any]:
        part: Dict[str, Any] = {
            "type": "file",
            "mime": self.mime,
            "url": self.data_url,
        }
        if self.filename:
            part["filename"] = self.filename
        return part

    def to_v2_file(self) -> Dict[str, Any]:
        entry: Dict[str, Any] = {"uri": self.data_url}
        if self.filename:
            entry["name"] = self.filename
        return entry


def _percent_encode_path(path: str) -> str:
    """Percent-encode *path* so non-ASCII project paths remain RFC 7230 header-safe."""
    return _url_quote(path, safe="/")


def project_opencode_model_hub_models(
    providers: list[Any],
    runtime_models: dict[str, Any],
) -> list[Any]:
    projected = [dict(entry) if isinstance(entry, dict) else entry for entry in providers]
    provider_index = {
        entry.get("id"): entry
        for entry in projected
        if isinstance(entry, dict) and isinstance(entry.get("id"), str)
    }
    for public_identifier, model_config in runtime_models.items():
        if not isinstance(public_identifier, str) or not public_identifier:
            continue
        native_protocol = (
            model_config.get("native_protocol")
            if isinstance(model_config, dict)
            else None
        )
        provider_id = OPENCODE_PROVIDER_BY_NATIVE_PROTOCOL.get(native_protocol)
        if provider_id is None:
            continue
        model_id = public_identifier
        provider = provider_index.get(provider_id)
        if provider is None:
            provider = {"id": provider_id, "name": provider_id, "models": {}}
            projected.append(provider)
            provider_index[provider_id] = provider
        raw_models = provider.get("models")
        if isinstance(raw_models, dict):
            models = dict(raw_models)
        elif isinstance(raw_models, list):
            models = {}
            for entry in raw_models:
                if isinstance(entry, str) and entry:
                    models[entry] = {"id": entry}
                    continue
                if not isinstance(entry, dict):
                    continue
                entry_id = entry.get("id") or entry.get("modelID") or entry.get("model_id")
                if isinstance(entry_id, str) and entry_id:
                    models[entry_id] = dict(entry)
        else:
            models = {}
        existing_model = models.get(model_id)
        public_model = dict(existing_model) if isinstance(existing_model, dict) else {}
        if isinstance(model_config, dict):
            public_model.update(model_config)
        public_model.pop("native_protocol", None)
        public_model["id"] = model_id
        metadata = public_model.get("vibe_remote")
        public_metadata = dict(metadata) if isinstance(metadata, dict) else {}
        public_metadata["model_hub_projected"] = True
        public_model["vibe_remote"] = public_metadata
        models[model_id] = public_model
        provider["models"] = models
    return projected


def _public_opencode_catalog(
    payload: Any,
    *,
    runtime_provider_ids: tuple[str, ...],
    model_hub_models: dict[str, Any] | None = None,
) -> Any:
    if not isinstance(payload, dict):
        return payload
    projected = dict(payload)

    def _provider_id(entry: object) -> object:
        if isinstance(entry, dict):
            return entry.get("id") or entry.get("provider_id") or entry.get("name")
        return entry

    for key in ("providers", "all"):
        value = projected.get(key)
        if isinstance(value, list):
            projected[key] = [
                entry
                for entry in value
                if _provider_id(entry) not in runtime_provider_ids
            ]
        elif isinstance(value, dict):
            projected[key] = {
                provider_id: entry
                for provider_id, entry in value.items()
                if provider_id not in runtime_provider_ids
            }

    connected = projected.get("connected")
    if isinstance(connected, list):
        projected["connected"] = [
            provider_id
            for provider_id in connected
            if provider_id not in runtime_provider_ids
        ]

    for key in ("default", "provider"):
        value = projected.get(key)
        if isinstance(value, dict):
            projected[key] = {
                provider_id: entry
                for provider_id, entry in value.items()
                if provider_id not in runtime_provider_ids
            }

    providers = projected.get("providers")
    if model_hub_models and isinstance(providers, list):
        projected["providers"] = project_opencode_model_hub_models(
            providers,
            model_hub_models,
        )

    model = projected.get("model")
    if (
        isinstance(model, str)
        and model.split("/", 1)[0] in runtime_provider_ids
    ):
        projected.pop("model", None)
    return projected


def native_part_id_for_attempt(attempt_id: str) -> str:
    value = str(attempt_id or "").strip()
    match = _DURABLE_ATTEMPT_ID_RE.fullmatch(value)
    if match is None:
        raise ValueError("OpenCode prompt attempt identity is not canonical")
    return f"prt_{match.group(1)}"


def writes_stable_v1_message_id(server: Any) -> bool:
    """Only this build has verified ordering and migration of caller IDs."""
    return getattr(server, "protocol", PROTOCOL_V1) == PROTOCOL_V1 and getattr(
        server, "binary_version", None
    ) in ("1.19.6", "v1.19.6")


def native_message_id_for_attempt(attempt_id: str) -> str:
    value = str(attempt_id or "").strip()
    match = _DURABLE_ATTEMPT_ID_RE.fullmatch(value)
    if match is None:
        raise ValueError("OpenCode prompt attempt identity is not canonical")
    return f"msg_{match.group(1)}"


async def list_session_messages(
    server: Any,
    session_id: str,
    directory: str,
    *,
    stop_at_ids: Optional[set[str]] = None,
    tail_only: bool = False,
) -> List[Dict[str, Any]]:
    if getattr(server, "protocol", PROTOCOL_V1) == PROTOCOL_V2:
        if tail_only:
            return await server.list_messages(session_id, directory, stop_at_ids=stop_at_ids, tail_only=True)
        return await server.list_messages(session_id, directory, stop_at_ids=stop_at_ids)
    return await server.list_messages(session_id, directory)


class OpenCodePromptRejectedError(RuntimeError):
    def __init__(self, status: int, response_text: str) -> None:
        self.status = status
        self.response_text = response_text
        super().__init__(f"Failed to start async prompt: {status} {response_text}")

    @property
    def is_permanent_input_rejection(self) -> bool:
        return self.status == 400


class OpenCodeDirectoryBootstrapTimeoutError(RuntimeError):
    pass


class OpenCodeServerClient:
    protocol: str = PROTOCOL_V1

    def __init__(
        self,
        base_url: str,
        *,
        request_timeout_seconds: int = 60,
        model_hub_provider_ids: tuple[str, ...] = (),
        binary_version: Optional[str] = None,
    ) -> None:
        self.base_url = base_url
        self.request_timeout_seconds = request_timeout_seconds
        self.model_hub_provider_ids = tuple(model_hub_provider_ids)
        self.binary_version = binary_version
        self._http_session: Optional[aiohttp.ClientSession] = None
        self._http_session_loop: Optional[asyncio.AbstractEventLoop] = None
        self._lock: Optional[asyncio.Lock] = None
        self._lock_loop: Optional[asyncio.AbstractEventLoop] = None
        self._active_requests = 0
        self._last_prompt_started_at: dict[str, float] = {}
        self.lease_expires_at: Optional[float] = None

    def _get_lock(self) -> asyncio.Lock:
        current_loop = asyncio.get_event_loop()
        if self._lock is None or self._lock_loop is not current_loop:
            self._lock = asyncio.Lock()
            self._lock_loop = current_loop
        return self._lock

    def _active_model_hub_provider_ids(self) -> tuple[str, ...]:
        return self.model_hub_provider_ids

    @asynccontextmanager
    async def _request_scope(self):
        if (
            self.lease_expires_at is not None
            and asyncio.get_running_loop().time() + self.request_timeout_seconds > self.lease_expires_at
        ):
            raise TimeoutError(f"The OpenCode lease on {self.base_url} ends before this request could")
        self._active_requests += 1
        try:
            yield
        finally:
            self._active_requests = max(0, self._active_requests - 1)

    @staticmethod
    def _normalize_variant(reasoning_effort: Optional[str]) -> Optional[str]:
        normalized = (reasoning_effort or "").strip()
        if not normalized or normalized in {"default", "__default__"}:
            return None
        return normalized

    async def _get_http_session(self) -> aiohttp.ClientSession:
        current_loop = asyncio.get_running_loop()
        if self._http_session is None or self._http_session.closed or self._http_session_loop is not current_loop:
            if self._http_session is not None and not self._http_session.closed:
                try:
                    await self._http_session.close()
                except Exception:
                    pass
            total_timeout: Optional[int] = None if self.request_timeout_seconds <= 0 else self.request_timeout_seconds
            self._http_session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=total_timeout))
            self._http_session_loop = current_loop
        return self._http_session

    async def _close_http_session_locked(self) -> None:
        if self._http_session:
            await self._http_session.close()
            self._http_session = None
            self._http_session_loop = None

    async def close_http_session(self, *, loop: asyncio.AbstractEventLoop | None = None) -> None:
        async with self._get_lock():
            if loop is not None and self._http_session_loop is not loop:
                return
            await self._close_http_session_locked()

    async def _request_json(
        self,
        method: str,
        path: str,
        *,
        directory: Optional[str] = None,
        json_body: Any = None,
        timeout: Any = None,
        allow_redirects: Optional[bool] = None,
        ok_statuses: tuple[int, ...] = (200,),
        parse_json: bool = True,
        error_prefix: Optional[str] = None,
        fallback: Any = _UNSET,
    ) -> Any:
        kwargs: Dict[str, Any] = {}
        if directory is not None:
            kwargs["headers"] = {"x-opencode-directory": _percent_encode_path(directory)}
        if json_body is not None:
            kwargs["json"] = json_body
        if timeout is not None:
            kwargs["timeout"] = timeout
        if allow_redirects is not None:
            kwargs["allow_redirects"] = allow_redirects
        async with self._request_scope():
            session = await self._get_http_session()
            request_fn = getattr(session, method.lower())
            try:
                async with request_fn(f"{self.base_url}{path}", **kwargs) as resp:
                    if resp.status not in ok_statuses:
                        if fallback is not _UNSET:
                            return fallback
                        error_text = await resp.text()
                        prefix = error_prefix or f"OpenCode {method} {path} failed"
                        raise RuntimeError(f"{prefix}: {resp.status} {error_text}")
                    if not parse_json:
                        return True
                    return await resp.json()
            except Exception as exc:
                if fallback is _UNSET:
                    raise
                logger.warning("%s: %s", error_prefix or f"OpenCode {method} {path} failed", exc)
                return fallback

    async def is_healthy(
        self,
        *,
        pid: Optional[int] = None,
        binary_version: Optional[str] = None,
    ) -> bool:
        _ = (pid, binary_version)
        try:
            session = await self._get_http_session()
            async with session.get(
                f"{self.base_url}/global/health",
                allow_redirects=False,
                timeout=aiohttp.ClientTimeout(total=5),
            ) as resp:
                if resp.status == 200 and "json" in str(resp.headers.get("Content-Type") or "").lower():
                    data = await resp.json()
                    return bool(isinstance(data, dict) and data.get("healthy", False))
        except Exception as e:
            logger.debug(f"Health check failed: {e}")
        return False

    @staticmethod
    def _extract_json_object(text: str, start: int) -> Optional[str]:
        if start < 0 or start >= len(text) or text[start] != "{":
            return None
        depth = 0
        in_string = False
        escaped = False
        for index in range(start, len(text)):
            char = text[index]
            if in_string:
                if escaped:
                    escaped = False
                elif char == "\\":
                    escaped = True
                elif char == '"':
                    in_string = False
                continue
            if char == '"':
                in_string = True
            elif char == "{":
                depth += 1
            elif char == "}":
                depth -= 1
                if depth == 0:
                    return text[start : index + 1]
        return None

    @staticmethod
    def _safe_url(raw: object) -> str:
        if not isinstance(raw, str) or not raw.strip():
            return ""
        value = raw.strip()
        parsed = urllib.parse.urlsplit(value)
        if not parsed.scheme or not parsed.netloc:
            return urllib.parse.urlunsplit(("", "", parsed.path or value.split("?", 1)[0].split("#", 1)[0], "", ""))[
                :160
            ]
        host = parsed.hostname or parsed.netloc
        port = f":{parsed.port}" if parsed.port else ""
        return urllib.parse.urlunsplit((parsed.scheme, f"{host}{port}", parsed.path or "", "", ""))[:160]

    @staticmethod
    def _redact_diagnostic_text(text: str) -> str:
        if not text:
            return ""

        def _redact_url_query(match: re.Match[str]) -> str:
            value = match.group(0)
            parsed = urllib.parse.urlsplit(value)
            if not parsed.scheme or not parsed.netloc:
                return value
            return urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, parsed.path, "", ""))

        redacted = re.sub(r"https?://[^\s,)>\]}]+", _redact_url_query, text)
        redacted = re.sub(
            r"(?i)\b(authorization)(\s*[:=]\s*)Bearer\s+[A-Za-z0-9._~+/=-]+",
            r"\1\2Bearer [redacted]",
            redacted,
        )
        redacted = re.sub(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]+", "Bearer [redacted]", redacted)
        redacted = re.sub(r"\bsk-[A-Za-z0-9._-]+", "[redacted]", redacted)
        return re.sub(
            r"(?i)\b(api[_-]?key|access[_-]?token|refresh[_-]?token|token|secret|password|x-api-key)"
            r"(\s*[:=]\s*)([^\s,;&]+)",
            r"\1\2[redacted]",
            redacted,
        )

    @staticmethod
    def _log_line_timestamp(line: str) -> Optional[float]:
        marker = "ERROR "
        index = line.find(marker)
        if index < 0:
            return None
        raw = line[index + len(marker) : index + len(marker) + 19]
        try:
            return datetime.strptime(raw, "%Y-%m-%dT%H:%M:%S").timestamp()
        except ValueError:
            return None

    @classmethod
    def _summarize_log_error_payload(cls, payload: object) -> Optional[str]:
        if not isinstance(payload, dict):
            return None
        error = payload.get("error")
        if not isinstance(error, dict):
            error = payload

        name = str(error.get("name") or "OpenCode provider error").strip()
        cause = error.get("cause") if isinstance(error.get("cause"), dict) else {}
        code = str(cause.get("code") or error.get("code") or "").strip()
        url = cls._safe_url(error.get("url") or cause.get("path"))

        response_payload: object = error.get("responseBody")
        if isinstance(response_payload, str):
            try:
                response_payload = json.loads(response_payload)
            except (TypeError, ValueError):
                response_payload = None
        response_error = (
            response_payload.get("error")
            if isinstance(response_payload, dict)
            else None
        )
        if not isinstance(response_error, dict):
            response_error = response_payload if isinstance(response_payload, dict) else {}
        response_code = str(response_error.get("code") or "").strip()
        response_type = str(response_error.get("type") or "").strip()
        status_code = str(error.get("statusCode") or "").strip()

        message = ""
        data = error.get("data")
        if isinstance(data, dict):
            message = str(data.get("message") or "").strip()
        if not message:
            message = str(error.get("message") or "").strip()
        if not message:
            message = str(response_error.get("message") or "").strip()
        message = cls._redact_diagnostic_text(message)

        details = name
        qualifiers = [value for value in (code, response_code, response_type) if value]
        if status_code:
            qualifiers.append(f"HTTP {status_code}")
        if qualifiers:
            details += f" ({'; '.join(dict.fromkeys(qualifiers))})"
        if url:
            details += f" while calling {url}"
        if message and message not in details:
            details += f": {message[:200]}"
        return details[:500]

    @staticmethod
    def _opencode_log_dirs() -> list[Path]:
        candidates: list[Path] = []
        data_home = os.environ.get("XDG_DATA_HOME")
        if data_home:
            candidates.append(Path(data_home).expanduser() / "opencode" / "log")
        candidates.append(Path.home() / ".local" / "share" / "opencode" / "log")
        candidates.append(Path.home() / "Library" / "Application Support" / "opencode" / "log")
        return candidates

    @staticmethod
    def _read_text_tail(path: Path, max_bytes: int = OPENCODE_LOG_TAIL_BYTES) -> str:
        try:
            with path.open("rb") as handle:
                handle.seek(0, os.SEEK_END)
                size = handle.tell()
                offset = max(0, size - max_bytes)
                handle.seek(offset)
                if offset > 0:
                    handle.readline()
                return handle.read(max_bytes).decode(errors="replace")
        except Exception:
            return ""

    def _recent_session_error_sync(self, session_id: str, since: Optional[float] = None) -> Optional[str]:
        if not session_id:
            return None
        log_files: list[Path] = []
        for directory in self._opencode_log_dirs():
            try:
                if directory.is_dir():
                    log_files.extend(path for path in directory.glob("*.log") if path.is_file())
            except Exception:
                continue
        for path in sorted(log_files, key=lambda item: item.stat().st_mtime, reverse=True)[:3]:
            text = self._read_text_tail(path)
            if not text:
                continue
            for line in reversed(text.splitlines()):
                if "ERROR" not in line or f"session.id={session_id}" not in line or "error=" not in line:
                    continue
                if since is not None:
                    log_ts = self._log_line_timestamp(line)
                    if log_ts is None or log_ts < int(since):
                        continue
                start = line.find("error={")
                if start < 0:
                    continue
                blob = self._extract_json_object(line, start + len("error="))
                if not blob:
                    continue
                try:
                    payload = json.loads(blob)
                except Exception:
                    continue
                summary = self._summarize_log_error_payload(payload)
                if summary:
                    return summary
        return None

    def get_last_prompt_started_at(self, session_id: str) -> Optional[float]:
        return self._last_prompt_started_at.get(session_id)

    async def get_recent_session_error(self, session_id: str, since: Optional[float] = None) -> Optional[str]:
        if since is None:
            since = self.get_last_prompt_started_at(session_id)
        return await asyncio.to_thread(self._recent_session_error_sync, session_id, since)

    @staticmethod
    def _diagnostic_payload_message(payload: object) -> str:
        if isinstance(payload, dict):
            error = payload.get("error")
            if isinstance(error, dict):
                message = error.get("message")
                if isinstance(message, str) and message.strip():
                    return OpenCodeServerClient._redact_diagnostic_text(message.strip())[:240]
            message = payload.get("message")
            if isinstance(message, str) and message.strip():
                return OpenCodeServerClient._redact_diagnostic_text(message.strip())[:240]
        return ""

    @staticmethod
    def _auth_json_api_key(provider_id: str) -> Optional[str]:
        if not opencode_auth_matches_config_profile():
            return None
        try:
            auth_entries = read_opencode_provider_auth_entries(logger_instance=logger)
        except Exception as exc:
            logger.debug("Could not read OpenCode auth entries for provider diagnostic: %s", exc)
            return None
        auth_entry = auth_entries.get(provider_id)
        if not isinstance(auth_entry, dict) or auth_entry.get("type") != "api":
            return None
        key = auth_entry.get("key")
        return key if isinstance(key, str) and key else None

    @staticmethod
    def _append_provider_endpoint(base_url: str, endpoint_path: str) -> str:
        return f"{base_url.rstrip('/')}/{endpoint_path.lstrip('/')}"

    @classmethod
    def _suggest_api_base_url(cls, base_url: str) -> str:
        parsed = urllib.parse.urlsplit(base_url.rstrip("/"))
        if parsed.path.rstrip("/").endswith("/v1"):
            return cls._safe_url(base_url)
        path = (parsed.path.rstrip("/") + "/v1") if parsed.path else "/v1"
        return cls._safe_url(urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, path, "", "")))

    @staticmethod
    def _diagnostic_adapter(
        provider_id: str,
        provider_config: Dict[str, Any],
        *,
        is_v2: bool = False,
    ) -> Optional[str]:
        adapter = get_opencode_custom_provider_adapter(provider_id, provider_config)
        if adapter in {"anthropic-compatible", "openai-compatible"}:
            return adapter
        npm = (
            provider_config.get("package") or provider_config.get("npm")
            if is_v2
            else provider_config.get("npm")
        )
        if provider_id == "anthropic" or npm == "@ai-sdk/anthropic":
            return "anthropic-compatible"
        if provider_id == "openai" or npm == "@ai-sdk/openai-compatible":
            return "openai-compatible"
        return None

    def _provider_api_diagnostic_sync(self, provider_id: str, model_id: str) -> Optional[str]:
        probe = load_first_opencode_user_config(logger_instance=logger)
        raw_config = probe.config if isinstance(probe.config, dict) else {}
        is_v2 = getattr(self, "protocol", PROTOCOL_V1) == PROTOCOL_V2
        raw_v1 = raw_config.get("provider")
        v1_entry = raw_v1.get(provider_id) if isinstance(raw_v1, dict) else None
        if not is_v2:
            if not isinstance(v1_entry, dict):
                return None
            provider_config = v1_entry
            options = v1_entry.get("options")
            base_url = options.get("baseURL") if isinstance(options, dict) else None
            api_key = options.get("apiKey") if isinstance(options, dict) else None
            if not isinstance(api_key, str) or not api_key:
                api_key = self._auth_json_api_key(provider_id)
        else:
            raw_v2 = raw_config.get("providers")
            v2_entry = raw_v2.get(provider_id) if isinstance(raw_v2, dict) else None
            if isinstance(v1_entry, dict) and isinstance(v2_entry, dict):
                return None
            if isinstance(v2_entry, dict):
                provider_config = v2_entry
                options = v2_entry.get("settings")
            elif isinstance(v1_entry, dict):
                provider_config = v1_entry
                options = v1_entry.get("options")
            else:
                return None
            base_url = options.get("baseURL") if isinstance(options, dict) else None
            api_key = options.get("apiKey") if isinstance(options, dict) else None
        if not isinstance(base_url, str) or not base_url.strip() or not isinstance(api_key, str) or not api_key:
            return None

        base_url = base_url.rstrip("/")
        adapter = self._diagnostic_adapter(provider_id, provider_config, is_v2=is_v2)
        if adapter == "anthropic-compatible":
            endpoint_path = "/messages"
            headers = {
                "x-api-key": api_key,
                "anthropic-version": "2023-06-01",
                "content-type": "application/json",
            }
            body = {
                "model": model_id,
                "max_tokens": 8,
                "messages": [{"role": "user", "content": "OK"}],
            }
        elif adapter == "openai-compatible":
            endpoint_path = "/chat/completions"
            headers = {
                "authorization": f"Bearer {api_key}",
                "content-type": "application/json",
            }
            body = {
                "model": model_id,
                "messages": [{"role": "user", "content": "OK"}],
                "stream": False,
            }
        else:
            return None

        try:
            request = urllib.request.Request(
                self._append_provider_endpoint(base_url, endpoint_path),
                data=json.dumps(body).encode("utf-8"),
                method="POST",
            )
            for key, value in headers.items():
                request.add_header(key, value)
            try:
                with urllib.request.urlopen(request, timeout=12) as response:
                    content_type = response.headers.get("content-type", "")
                    raw = response.read(2048).decode(errors="replace")
                    if "text/html" in content_type.lower() or raw.lstrip().lower().startswith("<!doctype html"):
                        return (
                            f"Provider Base URL {self._safe_url(base_url)} returned an HTML page instead of an API "
                            f"response; use the API base path, usually {self._suggest_api_base_url(base_url)}."
                        )
                    return None
            except urllib.error.HTTPError as err:
                content_type = err.headers.get("content-type", "")
                raw = err.read(2048).decode(errors="replace")
                if "text/html" in content_type.lower() or raw.lstrip().lower().startswith("<!doctype html"):
                    return (
                        f"Provider Base URL {self._safe_url(base_url)} returned an HTML page instead of an API "
                        f"response; use the API base path, usually {self._suggest_api_base_url(base_url)}."
                    )
                try:
                    payload = json.loads(raw)
                except Exception:
                    payload = {}
                message = self._diagnostic_payload_message(payload)
                if message:
                    return f"Provider API returned HTTP {err.code}: {message}"
                return f"Provider API returned HTTP {err.code}."
            except urllib.error.URLError as err:
                reason = self._redact_diagnostic_text(str(err.reason or err))
                return f"Provider API request failed: {reason[:240]}"
            except (TimeoutError, OSError) as err:
                reason = self._redact_diagnostic_text(str(err))
                return f"Provider API request failed: {reason[:240] or type(err).__name__}"
        except Exception as err:
            logger.debug("OpenCode provider API diagnostic failed for %s/%s: %s", provider_id, model_id, err)
        return None

    async def get_provider_api_diagnostic(self, provider_id: str, model_id: str) -> Optional[str]:
        return await asyncio.to_thread(self._provider_api_diagnostic_sync, provider_id, model_id)

    async def ensure_directory_ready(self, directory: str) -> None:
        try:
            await self._request_json(
                "GET",
                "/path",
                directory=directory,
                timeout=aiohttp.ClientTimeout(total=DIRECTORY_BOOTSTRAP_TIMEOUT),
                parse_json=False,
                error_prefix=f"OpenCode could not prepare {directory}",
            )
        except asyncio.TimeoutError as exc:
            raise OpenCodeDirectoryBootstrapTimeoutError(
                f"OpenCode did not finish preparing {directory} within {DIRECTORY_BOOTSTRAP_TIMEOUT}s"
            ) from exc

    async def create_session(self, directory: str, title: Optional[str] = None) -> Dict[str, Any]:
        body: Dict[str, Any] = {"title": title} if title else {}
        return await self._request_json(
            "POST",
            "/session",
            directory=directory,
            json_body=body,
            error_prefix="Failed to create session",
        )

    async def fork_session(
        self,
        source_session_id: str,
        directory: str,
        message_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        body: Dict[str, Any] = {"messageID": message_id} if message_id else {}
        return await self._request_json(
            "POST",
            f"/session/{source_session_id}/fork",
            directory=directory,
            json_body=body,
            error_prefix="Failed to fork session",
        )

    async def send_message(
        self,
        session_id: str,
        directory: str,
        text: str,
        agent: Optional[str] = None,
        model: Optional[Dict[str, str]] = None,
        reasoning_effort: Optional[str] = None,
        images: Optional[Sequence[OpenCodeImageAttachment]] = None,
    ) -> Dict[str, Any]:
        parts: List[Dict[str, Any]] = [{"type": "text", "text": text}]
        for image in images or ():
            parts.append(image.to_v1_part())
        body: Dict[str, Any] = {"parts": parts}
        if agent:
            body["agent"] = agent
        if model:
            body["model"] = model
        variant = self._normalize_variant(reasoning_effort)
        if variant:
            body["variant"] = variant
        return await self._request_json(
            "POST",
            f"/session/{session_id}/message",
            directory=directory,
            json_body=body,
            error_prefix="Failed to send message",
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
        images: Optional[Sequence[OpenCodeImageAttachment]] = None,
    ) -> None:
        started_at = time.time()
        async with self._request_scope():
            session = await self._get_http_session()

            text_part: Dict[str, Any] = {"type": "text", "text": text}
            if attempt_id:
                text_part["id"] = native_part_id_for_attempt(attempt_id)
            parts: List[Dict[str, Any]] = [text_part]
            for image in images or ():
                parts.append(image.to_v1_part())
            body: Dict[str, Any] = {"parts": parts}
            if attempt_id and writes_stable_v1_message_id(self):
                body["messageID"] = native_message_id_for_attempt(attempt_id)
            if agent:
                body["agent"] = agent
            if model:
                body["model"] = model
            variant = self._normalize_variant(reasoning_effort)
            if variant:
                body["variant"] = variant
            if system:
                body["system"] = system
            if tools:
                body["tools"] = tools

            async with session.post(
                f"{self.base_url}/session/{session_id}/prompt_async",
                json=body,
                headers={"x-opencode-directory": _percent_encode_path(directory)},
            ) as resp:
                if resp.status not in (200, 204):
                    error_text = await resp.text()
                    raise OpenCodePromptRejectedError(resp.status, error_text)
            self._last_prompt_started_at[session_id] = started_at

    async def list_messages(self, session_id: str, directory: str) -> List[Dict[str, Any]]:
        return await self._request_json(
            "GET",
            f"/session/{session_id}/message",
            directory=directory,
            error_prefix="Failed to list messages",
        )

    async def get_version(self) -> Optional[str]:
        try:
            data = await self._request_json(
                "GET",
                "/global/health",
                timeout=aiohttp.ClientTimeout(total=5),
            )
            version = data.get("version") if isinstance(data, dict) else None
            return str(version).strip() if version else None
        except Exception as err:
            logger.debug("Failed to read OpenCode runtime version: %s", err)
            return None

    async def refuse_pending_permissions(self, session_id: str, directory: str, refused: set[str]) -> str | None:
        """Return the failed permission, never a server body or the requested resources."""
        v2 = self.protocol == PROTOCOL_V2
        version = re.fullmatch(r"v?([12])\.([0-9]+)\.([0-9]+)", self.binary_version or "")
        if not version or version[1] != ("2" if v2 else "1"):
            return None
        if not v2 and (int(version[2]), int(version[3])) < (1, 1):
            return None
        if not re.fullmatch(r"[a-zA-Z0-9_-]+", session_id):
            raise ValueError("Invalid OpenCode session ID")
        path = f"/api/session/{session_id}/permission" if v2 else "/permission"
        options: dict[str, Any] = {"directory": directory, "timeout": aiohttp.ClientTimeout(total=5)}
        if not v2:
            options["allow_redirects"] = False
        response = await self._request_json("GET", path, **options)
        rows = response["data"] if v2 else response
        if not isinstance(rows, list):
            return None
        for row in rows:
            # V1 lists requests from other chats too.
            if not isinstance(row, dict) or row.get("sessionID") != session_id:
                continue
            name = row.get("action" if v2 else "permission")
            rid = row.get("id")
            if not (isinstance(name, str) and name) and not (isinstance(rid, str) and rid):
                continue
            if not isinstance(name, str) or not re.fullmatch(r"[a-zA-Z0-9_.-]{1,128}", name):
                name = "permission"
            if not isinstance(rid, str) or not re.fullmatch(r"per_[a-zA-Z0-9_-]+", rid) or rid in refused:
                return name
            key = "permissions" if v2 else "permission"
            message = (
                f"Refused: the user's OpenCode configuration asks a person before {name}, and nobody can "
                f'answer here. The user can allow it under "{key}" in that configuration.'
            )
            payload = {"decision" if v2 else "reply": "reject", "message": message}
            try:
                url = f"{path}/{rid}/reply"
                if v2:
                    status, _ = await self._request_json("POST", url, json_body=payload, return_status=True, **options)
                    accepted = status == 204
                else:
                    accepted = await self._request_json("POST", url, json_body=payload, **options)
                if accepted is not True:
                    return name
            except Exception:
                return name
            refused.add(rid)
        return None

    async def get_session_status(
        self,
        session_id: str,
        directory: str,
    ) -> Optional[Dict[str, Any]]:
        statuses = await self._request_json(
            "GET",
            "/session/status",
            directory=directory,
            error_prefix="Failed to get session status",
        )
        if not isinstance(statuses, dict) or (session_id in statuses and not isinstance(statuses[session_id], dict)):
            raise ValueError("Malformed OpenCode session status")
        return statuses.get(session_id)

    async def get_message(self, session_id: str, message_id: str, directory: str) -> Dict[str, Any]:
        return await self._request_json(
            "GET",
            f"/session/{session_id}/message/{message_id}",
            directory=directory,
            error_prefix="Failed to get message",
        )

    async def abort_session(self, session_id: str, directory: str) -> bool:
        return bool(
            await self._request_json(
                "POST",
                f"/session/{session_id}/abort",
                directory=directory,
                parse_json=False,
                error_prefix=f"Failed to abort session {session_id}",
                fallback=False,
            )
        )

    async def get_session(
        self, session_id: str, directory: str, *, raise_on_error: bool = False
    ) -> Optional[Dict[str, Any]]:
        async with self._request_scope():
            session = await self._get_http_session()
            try:
                async with session.get(
                    f"{self.base_url}/session/{session_id}",
                    headers={"x-opencode-directory": _percent_encode_path(directory)},
                ) as resp:
                    if resp.status == 200:
                        found = await resp.json()
                        if raise_on_error and not (isinstance(found, dict) and found.get("id")):
                            raise RuntimeError(f"get session {session_id}: no session in the answer")  # Not a 404.
                        return found
                    if resp.status == 404:
                        return None
                    if raise_on_error:
                        error_text = await resp.text()
                        raise RuntimeError(
                            f"get session {session_id} failed: HTTP {resp.status} {error_text[:300]}"
                        )
                    return None
            except Exception as e:
                logger.debug(f"Failed to get session {session_id}: {e}")
                if raise_on_error:
                    raise
                return None

    async def get_available_agents(self, directory: str) -> List[Dict[str, Any]]:
        agents = await self._request_json(
            "GET",
            "/agent",
            directory=directory,
            error_prefix="Failed to get available agents",
            fallback=None,
        )
        if not isinstance(agents, list):
            return []
        return [a for a in agents if a.get("mode") == "primary" and not a.get("hidden", False)]

    async def _get_available_models(
        self,
        directory: str,
        *,
        model_hub_models: dict[str, Any] | None,
    ) -> Dict[str, Any]:
        payload = await self._request_json(
            "GET",
            "/config/providers",
            directory=directory,
            error_prefix="Failed to get available models",
            fallback=None,
        )
        if payload is None:
            return {"providers": [], "default": {}}
        return _public_opencode_catalog(
            payload,
            runtime_provider_ids=self._active_model_hub_provider_ids(),
            model_hub_models=model_hub_models,
        )

    async def get_available_models(
        self,
        directory: str,
        *,
        model_hub_models: dict[str, Any] | None = None,
    ) -> Dict[str, Any]:
        return await self._get_available_models(directory, model_hub_models=model_hub_models)

    async def get_native_available_models(self, directory: str) -> Dict[str, Any]:
        return await self._get_available_models(directory, model_hub_models=None)

    async def get_default_config(self, directory: str) -> Dict[str, Any]:
        payload = await self._request_json(
            "GET",
            "/config",
            directory=directory,
            error_prefix="Failed to get default config",
            fallback=None,
        )
        if payload is None:
            return {}
        return _public_opencode_catalog(
            payload,
            runtime_provider_ids=self._active_model_hub_provider_ids(),
        )

    async def set_api_key_auth(self, provider_id: str, api_key: str) -> None:
        await self._request_json(
            "PUT",
            f"/auth/{provider_id}",
            json_body={"type": "api", "key": api_key},
            parse_json=False,
            error_prefix="Failed to set OpenCode auth",
        )

    async def remove_provider_auth(self, provider_id: str) -> bool:
        async with self._request_scope():
            session = await self._get_http_session()
            async with session.delete(f"{self.base_url}/auth/{provider_id}") as resp:
                if resp.status in (200, 204):
                    return True
                if resp.status == 404:
                    return False
                error_text = await resp.text()
                raise RuntimeError(
                    f"Failed to remove OpenCode auth for {provider_id}: {resp.status} {error_text}"
                )

    async def _direct_picker_get(self, endpoint: str, directory: str) -> dict:
        if self._active_model_hub_provider_ids() or endpoint not in (
            "/path",
            "/config",
            "/provider",
            "/config/providers",
        ):
            raise ValueError("not a direct picker read")
        async with self._request_scope():
            session = await self._get_http_session()
            async with session.get(
                f"{self.base_url}{endpoint}",
                headers={"x-opencode-directory": _percent_encode_path(directory)},
                allow_redirects=False,
            ) as response:
                if response.status != 200:
                    raise ValueError("incomplete OpenCode picker response")
                raw = bytearray()
                async for block in response.content.iter_chunked(65536):
                    raw.extend(block)
                    if len(raw) > 8 * 1024 * 1024:
                        raise ValueError("provider list too large")
        answer = json.loads(raw)
        if not isinstance(answer, dict):
            raise ValueError("invalid OpenCode picker response")
        return answer

    async def direct_picker_path(self, directory: str) -> dict:
        return await self._direct_picker_get("/path", directory)

    async def direct_picker_config(self, directory: str) -> dict:
        return await self._direct_picker_get("/config", directory)

    async def direct_picker_providers(self, directory: str) -> list[dict]:
        connections = await self._direct_picker_get("/provider", directory)
        connected = connections.get("connected")
        if not isinstance(connected, list) or not all(
            isinstance(key, str) and key.strip() == key and key and "/" not in key for key in connected
        ):
            raise ValueError("invalid connected provider list")
        if len(set(connected)) != len(connected):
            raise ValueError("duplicate connected provider")
        registry = connections.get("all")
        if isinstance(registry, dict):
            if any(not isinstance(entry, dict) or entry.get("id") != pid for pid, entry in registry.items()):
                raise ValueError("invalid provider registry")
            registry = list(registry.values())
        if not isinstance(registry, list) or not all(
            isinstance(entry, dict) and isinstance(entry.get("id"), str) for entry in registry
        ):
            raise ValueError("invalid provider registry")
        registered = {entry["id"] for entry in registry}
        if len(registered) != len(registry) or not registered.issuperset(connected):
            raise ValueError("incomplete provider registry")
        catalog = (await self._direct_picker_get("/config/providers", directory)).get("providers")
        if not isinstance(catalog, list):
            raise ValueError("invalid provider catalog")
        by_id = {}
        for provider in catalog:
            if not isinstance(provider, dict) or not isinstance(pid := provider.get("id"), str) or pid in by_id:
                raise ValueError("invalid provider catalog entry")
            by_id[pid] = provider
        if set(by_id) != set(connected) or any(not isinstance(by_id[pid].get("models"), dict) for pid in connected):
            raise ValueError("incomplete connected provider catalog")
        return [by_id[pid] for pid in connected]

    async def get_providers(self) -> Dict[str, Any]:
        payload = await self._request_json(
            "GET",
            "/provider",
            error_prefix="Failed to get OpenCode providers",
            fallback=None,
        )
        if payload is None:
            return {}
        return _public_opencode_catalog(
            payload,
            runtime_provider_ids=self._active_model_hub_provider_ids(),
        )

    async def start_provider_oauth(
        self,
        provider_id: str,
        *,
        method: int = 0,
        prompt_answers: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        payload: Dict[str, Any] = {"method": method}
        if prompt_answers:
            payload.update(prompt_answers)
        async with self._request_scope():
            session = await self._get_http_session()
            async with session.post(
                f"{self.base_url}/provider/{provider_id}/oauth/authorize",
                json=payload,
            ) as resp:
                text = await resp.text()
                if resp.status != 200:
                    raise RuntimeError(
                        f"OpenCode authorize failed for {provider_id}: {resp.status} {text}"
                    )
                try:
                    return await resp.json()
                except Exception:  # pragma: no cover - parse-defensive
                    return json.loads(text) if text else {}

    async def wait_provider_oauth(
        self,
        provider_id: str,
        *,
        method: int = 0,
        prompt_answers: Optional[Dict[str, Any]] = None,
        timeout: float = 900.0,
        code: str | None = None,
    ) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            key: value for key, value in (prompt_answers or {}).items() if key not in {"method", "code"}
        }
        payload["method"] = method
        if code is not None:
            payload["code"] = code
        # Dedicated session avoids cross-loop invalidation of the cached session during the long-poll.
        async with aiohttp.ClientSession() as session:
            async with session.post(
                f"{self.base_url}/provider/{provider_id}/oauth/callback",
                json=payload,
                timeout=aiohttp.ClientTimeout(total=timeout),
            ) as resp:
                text = await resp.text()
                if resp.status != 200:
                    raise RuntimeError(
                        f"OpenCode callback failed for {provider_id}: {resp.status} {text}"
                    )
                try:
                    return await resp.json()
                except Exception:  # pragma: no cover - parse-defensive
                    return json.loads(text) if text else {}

    async def forward_oauth_redirect(
        self,
        provider_id: str,
        callback_url: str,
        *,
        timeout: float = 15.0,
    ) -> None:
        parsed = urllib.parse.urlparse(callback_url)
        if parsed.hostname not in {"127.0.0.1", "localhost"}:
            raise ValueError(
                f"callback_url must target 127.0.0.1, got host={parsed.hostname!r}"
            )
        _ = provider_id
        async with aiohttp.ClientSession() as session:
            async with session.get(
                callback_url,
                timeout=aiohttp.ClientTimeout(total=timeout),
                allow_redirects=False,
            ) as resp:
                _ = await resp.read()

    async def get_provider_auth(self) -> Dict[str, Any]:
        payload = await self._request_json(
            "GET",
            "/provider/auth",
            error_prefix="Failed to get OpenCode provider/auth",
            fallback=None,
        )
        return payload if isinstance(payload, dict) else {}

    async def get_provider_settings_bundle(
        self,
        directory: str,
    ) -> tuple[Dict[str, Any], Dict[str, Any], Dict[str, Any]]:
        return await asyncio.gather(
            self.get_providers(),
            self.get_provider_auth(),
            self.get_native_available_models(directory),
            return_exceptions=False,
        )

    def _load_opencode_user_config(self) -> Optional[Dict[str, Any]]:
        probe = load_first_opencode_user_config(logger_instance=logger)
        return probe.config

    def _get_agent_config(self, config: Dict[str, Any], agent_name: Optional[str]) -> Dict[str, Any]:
        if not agent_name:
            return {}
        agents = config.get("agent", {})
        if not isinstance(agents, dict):
            return {}
        agent_config = agents.get(agent_name, {})
        if not isinstance(agent_config, dict):
            return {}
        return agent_config

    def get_explicit_subagent_model(self, agent_name: str) -> Optional[str]:
        config = self._load_opencode_user_config() or {}
        model = self._get_agent_config(config, agent_name).get("model")
        return (model.strip() or None) if isinstance(model, str) else None

    def get_agent_reasoning_effort_from_config(self, agent_name: Optional[str]) -> Optional[str]:
        config = self._load_opencode_user_config()
        if not config:
            return None

        agent_config = self._get_agent_config(config, agent_name)
        reasoning_effort = agent_config.get("reasoningEffort")
        if isinstance(reasoning_effort, str) and reasoning_effort:
            if reasoning_effort in OPENCODE_REASONING_VARIANTS:
                logger.debug(f"Found reasoningEffort '{reasoning_effort}' for agent '{agent_name}' in opencode.json")
                return reasoning_effort
            logger.debug(f"Ignoring unknown reasoningEffort '{reasoning_effort}' for agent '{agent_name}'")

        reasoning_effort = config.get("reasoningEffort")
        if isinstance(reasoning_effort, str) and reasoning_effort:
            if reasoning_effort in OPENCODE_REASONING_VARIANTS:
                logger.debug(f"Using global default reasoningEffort '{reasoning_effort}' from opencode.json")
                return reasoning_effort
            logger.debug(f"Ignoring unknown global reasoningEffort '{reasoning_effort}'")
        return None

    def get_default_agent_from_config(self) -> Optional[str]:
        return "build"
