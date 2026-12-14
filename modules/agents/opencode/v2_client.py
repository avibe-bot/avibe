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
_PLUGIN_READY_POLL_SECONDS = 0.1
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


V2_PLUGIN_SOURCE = """
import { AsyncLocalStorage } from "node:async_hooks"
import { createHash } from "node:crypto"
import { mkdirSync, readFileSync, realpathSync, renameSync, writeFileSync } from "node:fs"
import { join } from "node:path"

const PLUGIN_ID = "avibe-opencode-runtime-v2"
const AVAILABLE_SKILLS_RE = /<available_skills>[\\s\\S]*?<\\/available_skills>/g
const SCRUBBED_ENV_KEYS = ["OPENCODE_PASSWORD", "OPENCODE_SERVER_PASSWORD"]
const HUB_ALLOWED_HEADERS = ["anthropic-beta", "anthropic-version", "openai-beta", "accept", "content-type"]
const LOOPBACK_HOSTS = new Set(["127.0.0.1", "localhost", "::1", "[::1]"])
const toolSessionLocal = new AsyncLocalStorage()
const parentCache = new Map()

function loadHubProjection() {
  const raw = process.env.OPENCODE_CONFIG_CONTENT || ""
  if (!raw) throw new Error("Avibe Model Hub config content is missing")
  const cfg = JSON.parse(raw)
  const providers = cfg && typeof cfg === "object" && cfg.provider && typeof cfg.provider === "object" ? cfg.provider : null
  if (!providers) throw new Error("Avibe Model Hub providers are missing")
  const projection = {}
  for (const [pid, pcfg] of Object.entries(providers)) {
    if (!pcfg || typeof pcfg !== "object") continue
    const opts = pcfg.options && typeof pcfg.options === "object" ? pcfg.options : {}
    const baseURL = String(opts.baseURL || "").replace(/\\/+$/, "")
    const apiKey = String(opts.apiKey || "")
    if (!baseURL || !apiKey) throw new Error(`Avibe Model Hub missing endpoint or token for ${pid}`)
    const parsed = new URL(baseURL)
    if (parsed.protocol !== "http:" || !LOOPBACK_HOSTS.has(parsed.hostname)) {
      throw new Error(`Avibe Model Hub refused non-loopback endpoint for ${pid}`)
    }
    const models = {}
    const rawModels = pcfg.models && typeof pcfg.models === "object" ? pcfg.models : {}
    for (const [mid, mcfg] of Object.entries(rawModels)) {
      const hdrs = mcfg && typeof mcfg === "object" && mcfg.headers && typeof mcfg.headers === "object" ? mcfg.headers : {}
      models[mid] = {
        routeHeader: typeof hdrs["x-avibe-opencode-route"] === "string" ? hdrs["x-avibe-opencode-route"] : "",
      }
    }
    projection[pid] = { baseURL, origin: parsed.origin, apiKey, models }
  }
  if (Object.keys(projection).length === 0) throw new Error("Avibe Model Hub projection is empty")
  return projection
}

function readBindings(path) {
  if (!path) return {}
  try {
    const raw = readFileSync(path, "utf8")
    const parsed = JSON.parse(raw)
    return parsed && typeof parsed === "object" && parsed.sessions && typeof parsed.sessions === "object"
      ? parsed.sessions
      : {}
  } catch {
    return {}
  }
}

function isBindingExpired(entry) {
  if (!entry || typeof entry !== "object") return true
  if (typeof entry.expires_at !== "string" || !entry.expires_at) return false
  const expiresAt = Date.parse(entry.expires_at)
  return !Number.isFinite(expiresAt) || Date.now() >= expiresAt
}

async function resolveBinding(ctx, sessionID) {
  const path = process.env.AVIBE_OPENCODE_CALLER_CONTEXT_PATH || ""
  if (!path || !sessionID) return null
  const bindings = readBindings(path)
  const expectedGen = process.env.AVIBE_OPENCODE_GENERATION_ID || ""
  let current = sessionID
  for (let depth = 0; depth < 8 && current; depth++) {
    const entry = bindings[current]
    if (entry && typeof entry === "object" && entry.env && typeof entry.env === "object") {
      if (!entry.generation_id || !expectedGen || entry.generation_id === expectedGen) {
        if (isBindingExpired(entry)) return null
        return entry
      }
    }
    let parentID = parentCache.get(current)
    if (parentID === undefined) {
      parentID = ""
      try {
        const res = await ctx.client.session.get({ id: current })
        const data = res && (res.data || res)
        if (data && typeof data.parentID === "string") parentID = data.parentID
      } catch {
        parentID = ""
      }
      parentCache.set(current, parentID)
      if (parentCache.size > 512) parentCache.delete(parentCache.keys().next().value)
    }
    current = parentID
  }
  return null
}

function scrubPasswords(env) {
  if (!env || typeof env !== "object") return
  for (const key of SCRUBBED_ENV_KEYS) delete env[key]
}

function writeReadyMarker(ctx, hubMode) {
  const readyDir = process.env.AVIBE_OPENCODE_PLUGIN_READY_DIR || ""
  const generationID = process.env.AVIBE_OPENCODE_GENERATION_ID || ""
  if (!readyDir || !generationID) return
  const loc = ctx && ctx.location ? ctx.location : {}
  const directory = String(loc.directory || (ctx && ctx.directory) || "")
  let canonical = String((loc.project && loc.project.canonical) || directory)
  try {
    if (directory) canonical = realpathSync(directory)
  } catch {
    // keep resolved canonical fallback
  }
  mkdirSync(readyDir, { recursive: true, mode: 0o700 })
  const payload = JSON.stringify({
    plugin_id: PLUGIN_ID,
    generation_id: generationID,
    directory,
    canonical,
    hub_mode: Boolean(hubMode),
  })
  for (const key of new Set([directory, canonical].filter(Boolean))) {
    const digest = createHash("sha256").update(key).digest("hex")
    const target = join(readyDir, `${digest}.json`)
    const tmp = join(readyDir, `.${digest}.${process.pid}.${Date.now()}.tmp`)
    writeFileSync(tmp, payload, { encoding: "utf8", mode: 0o600 })
    renameSync(tmp, target)
  }
}

export default {
  id: PLUGIN_ID,
  async setup(ctx) {
    const hubMode = process.env.AVIBE_OPENCODE_MODEL_HUB === "1"

    await ctx.tool.transform((ed) => {
      ed.remove("question")
      ed.remove("skill")
      for (const tool of ed.list()) {
        if (!tool || !tool.id) continue
        ed.update(tool.id, (target) => {
          if (typeof target.execute !== "function") return
          const prev = target.execute
          target.execute = (input, toolCtx) => {
            const sid = toolCtx && typeof toolCtx.sessionID === "string" ? toolCtx.sessionID : ""
            return sid ? toolSessionLocal.run(sid, () => prev(input, toolCtx)) : prev(input, toolCtx)
          }
        })
      }
    })

    await ctx.skill.transform((ed) => {
      for (const skill of ed.list()) {
        if (skill && skill.id) ed.remove(skill.id)
      }
    })

    await ctx.session.hook("context", (e) => {
      if (!e || !Array.isArray(e.system)) return
      const next = []
      for (const part of e.system) {
        if (typeof part === "string") {
          const cleaned = part.replace(AVAILABLE_SKILLS_RE, "").trim()
          if (cleaned) next.push(cleaned)
        } else if (part && typeof part === "object" && typeof part.text === "string") {
          const cleaned = part.text.replace(AVAILABLE_SKILLS_RE, "").trim()
          if (cleaned) next.push({ ...part, text: cleaned })
        } else {
          next.push(part)
        }
      }
      const readyDir = process.env.AVIBE_OPENCODE_PLUGIN_READY_DIR || ""
      const sid = typeof e.sessionID === "string" ? e.sessionID : ""
      if (readyDir && sid) {
        try {
          const sysPath = join(readyDir, `sys_${createHash("sha256").update(sid).digest("hex")}.txt`)
          const sysText = readFileSync(sysPath, "utf8").trim()
          if (sysText) next.push({ type: "text", text: sysText })
        } catch {
          // no per-turn system prompt for this session
        }
      }
      e.system.splice(0, e.system.length, ...next)
    })

    await ctx.shell.hook("create.before", async (e) => {
      if (!e) return
      e.env = e.env || {}
      scrubPasswords(e.env)
      const sid = (typeof e.sessionID === "string" && e.sessionID) || toolSessionLocal.getStore()
      if (typeof sid !== "string" || !sid) return
      const binding = await resolveBinding(ctx, sid)
      if (!binding) return
      for (const [k, v] of Object.entries(binding.env)) {
        if (typeof k === "string" && typeof v === "string") {
          if (v.length > 0 || k === "AVIBE_BUILTIN_SKILLS_ROOT") e.env[k] = v
        }
      }
      scrubPasswords(e.env)
    })

    if (hubMode) {
      const projection = loadHubProjection()
      await ctx.provider.transform((ed) => {
        for (const rec of ed.list()) {
          const pid = rec && rec.provider ? String(rec.provider.id || "") : ""
          if (!pid) continue
          if (Object.prototype.hasOwnProperty.call(projection, pid)) {
            const prov = projection[pid]
            ed.update(pid, (p) => {
              p.activation = "enabled"
              p.headers = {}
              p.body = {}
              p.settings = { ...(p.settings || {}), transport: "http", baseURL: prov.baseURL, apiKey: prov.apiKey }
            })
          } else {
            ed.remove(pid)
          }
        }
      })

      await ctx.session.hook("model.request", (e) => {
        const pid = e && e.model ? String(e.model.providerID || "") : ""
        const mid = e && e.model ? String(e.model.id || "") : ""
        const prov = projection[pid]
        if (!prov || !Object.prototype.hasOwnProperty.call(prov.models, mid)) {
          throw new Error(`Avibe Model Hub blocked unprojected model: ${pid}/${mid}`)
        }
        e.baseURL = prov.baseURL
        e.headers = {}
      })

      await ctx.session.hook("http.request", async (e) => {
        const pid = e && e.model ? String(e.model.providerID || "") : ""
        const mid = e && e.model ? String(e.model.id || "") : ""
        const prov = projection[pid]
        if (!prov || !Object.prototype.hasOwnProperty.call(prov.models, mid)) {
          throw new Error(`Avibe Model Hub blocked unprojected HTTP model: ${pid}/${mid}`)
        }
        const req = e.request
        const reqUrl = new URL(req.url)
        if (reqUrl.origin !== prov.origin || !req.url.startsWith(`${prov.baseURL}/`)) {
          throw new Error(`Avibe Model Hub blocked off-loopback request: ${req.url}`)
        }
        const headers = new Headers()
        for (const key of HUB_ALLOWED_HEADERS) {
          if (req.headers.has(key)) headers.set(key, req.headers.get(key))
        }
        if (pid === "avibe-anthropic") {
          headers.set("x-api-key", prov.apiKey)
        } else {
          headers.set("authorization", `Bearer ${prov.apiKey}`)
        }
        const routeHeader = prov.models[mid].routeHeader
        if (routeHeader) headers.set("x-avibe-opencode-route", routeHeader)
        const ctype = (req.headers.get("content-type") || "").toLowerCase()
        if (ctype.includes("application/json") && (req.method === "POST" || req.method === "PUT" || req.method === "PATCH")) {
          const payload = await req.clone().json()
          if (payload && typeof payload === "object" && payload.model !== mid) {
            payload.model = mid
            e.request = new Request(req, { headers, body: JSON.stringify(payload) })
            return
          }
        }
        e.request = new Request(req, { headers })
      })

      await ctx.session.hook("experimental.ws.handshake", () => {
        throw new Error("WebSocket model transport is blocked in Avibe Model Hub mode")
      })
    }

    writeReadyMarker(ctx, hubMode)
  },
}
""".lstrip()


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


def read_v2_credential_metadata_sync(db_path: Path | None = None) -> list[dict[str, Any]]:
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
                return []
            select_cols = ["id", "integration_id", "active"] + [
                c for c in ("connector_id", "method_id") if c in cols
            ]
            rows = conn.execute(
                f"SELECT {', '.join(select_cols)} FROM credential ORDER BY id ASC LIMIT 512"
            ).fetchall()
            return [
                {
                    "id": str(item.get("id") or ""),
                    "integration_id": str(item.get("integration_id") or ""),
                    "active": bool(item.get("active")),
                    "connector_id": str(item.get("connector_id") or ""),
                    "method_id": str(item.get("method_id") or ""),
                }
                for raw in rows
                for item in (dict(zip(select_cols, raw)),)
            ]
        finally:
            conn.close()
    except sqlite3.Error:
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
        if part.get("type") == "tool" and isinstance(part.get("state"), dict):
            state = dict(part["state"])
            status = state.get("status")
            if status in ("complete", "done"):
                state["status"] = "completed"
            elif status == "failed":
                state["status"] = "error"
            part["state"] = state
        parts.append(part)
    return parts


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
                timeout=timeout,
            ) as resp:
                status = resp.status
                if allow_404 and status == 404:
                    return (404, None) if return_status else None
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
        canonical = os.path.realpath(directory)
        directories = tuple(dict.fromkeys((directory, os.path.abspath(directory), canonical)))
        timeout = aiohttp.ClientTimeout(total=DIRECTORY_BOOTSTRAP_TIMEOUT)
        try:
            await self._request_json("GET", "/api/location", directory=directory, timeout=timeout)
            # Trigger domain plugin setup so V2 runs setup(ctx) and writes the ready marker.
            await self._request_json("GET", "/api/agent", directory=directory, timeout=timeout)
        except asyncio.TimeoutError as exc:
            raise OpenCodeDirectoryBootstrapTimeoutError(
                f"OpenCode 2.x did not finish bootstrapping {directory} within {DIRECTORY_BOOTSTRAP_TIMEOUT}s"
            ) from exc

        if self._plugin_ready_dir is not None and self._v2_generation_id:
            require_hub = bool(self._active_model_hub_provider_ids())
            deadline = time.monotonic() + min(15.0, float(DIRECTORY_BOOTSTRAP_TIMEOUT))
            while time.monotonic() < deadline:
                if verify_v2_plugin_ready(
                    self._plugin_ready_dir,
                    generation_id=self._v2_generation_id,
                    directories=directories,
                    require_hub_mode=require_hub,
                ):
                    return
                await asyncio.sleep(_PLUGIN_READY_POLL_SECONDS)
            raise OpenCodePluginNotReadyError(directory)

    async def wait_for_migration(self) -> None:
        deadline = time.monotonic() + _MIGRATION_WAIT_TIMEOUT_SECONDS
        while time.monotonic() < deadline:
            status_code, payload = await self._request_json(
                "GET",
                "/api/migration/v1",
                timeout=aiohttp.ClientTimeout(total=10),
                return_status=True,
            )
            if status_code == 404 or not isinstance(payload, dict):
                return
            state = str(payload.get("status") or "").lower()
            if state == "completed":
                return
            if state == "error":
                raise OpenCodeHistoryContinuityError(
                    "migration_failed",
                    "OpenCode 2.x failed to migrate V1 session history.",
                )
            await asyncio.sleep(_MIGRATION_POLL_SECONDS)
        raise OpenCodeHistoryContinuityError(
            "migration_incomplete",
            "OpenCode 2.x did not finish migrating V1 session history in time.",
        )

    async def create_session(self, directory: str, title: Optional[str] = None) -> Dict[str, Any]:
        body: Dict[str, Any] = {}
        if title:
            body["title"] = title
        resp = await self._request_json("POST", "/api/session", directory=directory, json_body=body)
        return dict(resp["data"]) if isinstance(resp, dict) and isinstance(resp.get("data"), dict) else dict(resp)

    async def fork_session(
        self,
        source_session_id: str,
        directory: str,
        message_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        body: Dict[str, Any] = {"before": message_id} if message_id else {}
        resp = await self._request_json(
            "POST", f"/api/session/{source_session_id}/fork", directory=directory, json_body=body
        )
        return dict(resp["data"]) if isinstance(resp, dict) and isinstance(resp.get("data"), dict) else dict(resp)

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
                "POST", f"/api/session/{session_id}/agent", directory=directory, json_body={"agent": agent}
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
            )
        if self._plugin_ready_dir is not None:
            sys_path = self._plugin_ready_dir / f"sys_{hashlib.sha256(session_id.encode('utf-8')).hexdigest()}.txt"
            if system and system.strip():
                self._plugin_ready_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
                write_atomic(sys_path, system, mode=0o600)
            else:
                try:
                    sys_path.unlink(missing_ok=True)
                except OSError:
                    pass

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
            timeout=aiohttp.ClientTimeout(total=60 if as_prompt_async else None),
            return_status=True,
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

    async def find_pending_attempt(
        self, session_id: str, directory: str, attempt_id: str
    ) -> Optional[str]:
        if not attempt_id:
            return None
        expected_id = native_message_id_for_attempt(attempt_id)
        resp = await self._request_json(
            "GET", f"/api/session/{session_id}/inbox", directory=directory, allow_404=True
        )
        items = resp.get("data") if isinstance(resp, dict) else None
        if not isinstance(items, list):
            return None
        for item in items:
            if not isinstance(item, dict):
                continue
            item_id = str(item.get("id") or "")
            payload = item.get("payload") if isinstance(item.get("payload"), dict) else {}
            meta = payload.get("metadata") if isinstance(payload.get("metadata"), dict) else {}
            if item_id == expected_id or meta.get(V2_ATTEMPT_METADATA_KEY) == attempt_id:
                return item_id or expected_id
        return None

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
            resp = await self._request_json(
                "GET", f"/api/session/{session_id}/message", directory=directory, params=params
            )
            batch = resp.get("data") if isinstance(resp, dict) else None
            if isinstance(batch, list):
                for item in batch:
                    if not isinstance(item, dict):
                        continue
                    row_id = str(item.get("id") or "")
                    if row_id and row_id in seen_ids:
                        continue
                    if row_id:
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
            cursor_obj = resp.get("cursor") if isinstance(resp, dict) else None
            next_cursor = cursor_obj.get("next") if isinstance(cursor_obj, dict) else None
            if not isinstance(next_cursor, str) or not next_cursor or next_cursor == cursor:
                has_more = False
                break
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
        resp = await self._request_json("GET", "/api/session/active", directory=directory)
        data = resp.get("data") if isinstance(resp, dict) else None
        status = data.get(session_id) if isinstance(data, dict) else None
        if not isinstance(status, dict):
            return None
        normalized = dict(status)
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
            return_status=True,
        )
        return status in (200, 202, 204)

    async def get_session(
        self, session_id: str, directory: str, *, raise_on_error: bool = False
    ) -> Optional[Dict[str, Any]]:
        try:
            resp = await self._request_json(
                "GET", f"/api/session/{session_id}", directory=directory, allow_404=True
            )
            if resp is None:
                return None
            return dict(resp["data"]) if isinstance(resp, dict) and isinstance(resp.get("data"), dict) else dict(resp)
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

    async def _fetch_provider_catalog(self, directory: Optional[str]) -> Dict[str, Any]:
        prov_resp = await self._request_json("GET", "/api/provider", directory=directory)
        model_resp = await self._request_json("GET", "/api/model", directory=directory)
        int_resp = await self._request_json("GET", "/api/integration", directory=directory)
        providers_raw = prov_resp.get("data") if isinstance(prov_resp, dict) else []
        models_raw = model_resp.get("data") if isinstance(model_resp, dict) else []
        integrations_raw = int_resp.get("data") if isinstance(int_resp, dict) else []

        connections_by_integration: Dict[str, Dict[str, Any]] = {}
        for item in integrations_raw if isinstance(integrations_raw, list) else []:
            if not isinstance(item, dict):
                continue
            iid = str(item.get("id") or "").strip()
            conns = item.get("connections") if isinstance(item.get("connections"), list) else []
            if not iid or not conns:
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
            is_connected = integration_id in connections_by_integration or item.get("activation") == "enabled"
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
            resp = await self._request_json("GET", "/api/location", directory=directory)
            data = resp.get("data") if isinstance(resp, dict) and isinstance(resp.get("data"), dict) else {}
            return {"directory": str(data.get("directory") or directory)}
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
            catalog = await self._fetch_provider_catalog(None)
            return {
                "all": catalog["providers"],
                "connected": catalog["connected"],
                "default": catalog["default"],
                "connections": catalog["connections"],
            }
        except Exception as e:
            logger.warning("Failed to get OpenCode V2 providers: %s", e)
            return {}

    async def _list_v2_provider_integrations(self) -> tuple[Dict[str, str], Dict[str, List[str]]]:
        """Return ``(provider_id -> integration_id, integration_id -> [provider_ids])``."""
        resp = await self._request_json("GET", "/api/provider")
        items = resp.get("data") if isinstance(resp, dict) else resp
        provider_to_integration: Dict[str, str] = {}
        integration_to_providers: Dict[str, List[str]] = {}
        for item in items if isinstance(items, list) else []:
            if not isinstance(item, dict):
                continue
            pid = str(item.get("id") or "").strip()
            if not pid:
                continue
            iid = str(item.get("integrationID") or pid).strip() or pid
            provider_to_integration[pid] = iid
            providers = integration_to_providers.setdefault(iid, [])
            if pid not in providers:
                providers.append(pid)
        return provider_to_integration, integration_to_providers

    async def _resolve_integration_id(self, provider_id: str) -> tuple[str, List[str]]:
        """Resolve a provider ID to its V2 integration ID and every provider ID sharing it."""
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

    async def get_provider_auth(self) -> Dict[str, Any]:
        try:
            resp = await self._request_json("GET", "/api/integration")
        except Exception as e:
            logger.warning("Failed to get OpenCode V2 provider/auth: %s", e)
            return {}
        try:
            _, integration_to_providers = await self._list_v2_provider_integrations()
        except Exception:
            integration_to_providers = {}
        items = resp.get("data") if isinstance(resp, dict) else []
        methods_by_provider: Dict[str, List[Dict[str, Any]]] = {}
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
                methods.append(
                    {
                        "type": str(m.get("type") or "api"),
                        "label": str(m.get("label") or m.get("id") or ""),
                        "methodID": str(m.get("id") or ""),
                    }
                )
            if methods:
                methods_by_provider[iid] = methods
                for pid in integration_to_providers.get(iid, ()):
                    methods_by_provider.setdefault(pid, methods)
        return methods_by_provider

    async def set_api_key_auth(self, provider_id: str, api_key: str) -> None:
        integration_id, _ = await self._resolve_integration_id(provider_id)
        encoded = _url_quote(integration_id, safe="")
        await self._request_json("POST", f"/api/integration/{encoded}/connect/key", json_body={"key": api_key})

    async def remove_provider_auth(self, provider_id: str) -> bool:
        pid = str(provider_id or "").strip()
        integration_id, siblings = await self._resolve_integration_id(pid)
        resp = await self._request_json("GET", "/api/credential")
        creds = resp.get("data") if isinstance(resp, dict) else []
        matching_cred_ids = [
            str(cred.get("id") or "").strip()
            for cred in (creds if isinstance(creds, list) else [])
            if isinstance(cred, dict)
            and str(cred.get("integrationID") or "").strip() == integration_id
            and str(cred.get("id") or "").strip()
        ]
        if not matching_cred_ids:
            return False
        other_siblings = [s for s in siblings if s != pid]
        if pid != integration_id and other_siblings:
            raise OpenCodeSharedIntegrationError(
                f"Provider '{pid}' shares OpenCode integration '{integration_id}' with "
                f"{', '.join(other_siblings)}; disconnect '{integration_id}' directly to remove the shared credential."
            )
        for cred_id in matching_cred_ids:
            encoded = _url_quote(cred_id, safe="")
            await self._request_json("DELETE", f"/api/credential/{encoded}", allow_404=True)
        return True

    async def start_provider_oauth(
        self,
        provider_id: str,
        *,
        method: int = 0,
        prompt_answers: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        _ = prompt_answers
        integration_id, _ = await self._resolve_integration_id(provider_id)
        auth_map = await self.get_provider_auth()
        methods = auth_map.get(provider_id) or auth_map.get(integration_id) or []
        if method < 0 or method >= len(methods):
            raise RuntimeError(f"OpenCode V2 OAuth method index {method} not found for {provider_id}")
        method_id = str(methods[method].get("methodID") or "").strip()
        encoded = _url_quote(integration_id, safe="")
        resp = await self._request_json(
            "POST",
            f"/api/integration/{encoded}/connect/oauth",
            json_body={"methodID": method_id} if method_id else {},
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
        integration_id, _ = await self._resolve_integration_id(provider_id)
        encoded_pid = _url_quote(integration_id, safe="")
        encoded_aid = _url_quote(attempt_id, safe="")
        headers = self._auth_headers()
        async with aiohttp.ClientSession() as session:
            if code:
                async with session.post(
                    f"{self.base_url}/api/integration/{encoded_pid}/connect/oauth/{encoded_aid}/complete",
                    headers=headers,
                    json={"code": code},
                    allow_redirects=False,
                    timeout=aiohttp.ClientTimeout(total=timeout),
                ) as resp:
                    text = await resp.text()
                    if resp.status not in (200, 201, 202, 204):
                        summary = self._sanitize_error(resp.status, str(resp.headers.get("Content-Type") or ""), text)
                        raise RuntimeError(f"OpenCode V2 OAuth complete failed: {summary}")
                return {}
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                async with session.get(
                    f"{self.base_url}/api/integration/{encoded_pid}/connect/oauth/{encoded_aid}",
                    headers=headers,
                    allow_redirects=False,
                    timeout=aiohttp.ClientTimeout(total=15),
                ) as resp:
                    text = await resp.text()
                    if resp.status != 200:
                        summary = self._sanitize_error(resp.status, str(resp.headers.get("Content-Type") or ""), text)
                        raise RuntimeError(f"OpenCode V2 OAuth status failed: {summary}")
                    payload = json.loads(text) if text.strip() else {}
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
        integration_id, _ = await self._resolve_integration_id(provider_id)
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
            version = data.get("version")
            if isinstance(version, str) and version.strip():
                major = parse_major_version(version)
                if major is not None and major != 2:
                    self._protocol_conflict_version = version.strip()
                    return False
            info_pid = data.get("pid")
            if isinstance(info_pid, int) and not isinstance(info_pid, bool) and info_pid > 0:
                if not _pid_in_tree(self.pid, info_pid):
                    return False
            return bool(data.get("version") or data.get("capabilities") or data.get("pid"))
        except Exception as exc:
            logger.debug("OpenCode V2 health check failed: %s", exc)
            return False
