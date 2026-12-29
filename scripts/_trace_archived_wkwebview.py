#!/usr/bin/env python3
"""Real macOS Desktop App (Avibe.app WKWebView) scroll & open trace for /archived + /inbox.

Measures baseline performance on an isolated signed Avibe.app with a specified ui/dist
build (default origin/master 8bcfe90626), 400 archived sessions (120 partner topics +
280 project chats across 5 projects), and 200 active Inbox sessions.

Captures in-WebView rAF frame-time histograms, fetch traces (double-fetch check),
real macOS CGEvent scroll-wheel timings, per-process psutil CPU%/RSS for WebContent +
WebKit.GPU + avibe-desktop, best-effort macOS `sample` C++ stack profiles, and isolated
CSS/DOM ablations separating:
  1. `background-attachment: fixed` on `<main id="app-shell-scroll">` (`md:page-glow-console`)
  2. giant `overflow-hidden rounded-xl shadow-elevation-0` wrapper card
  3. `content-visibility: auto` on individual rows
across both Light and Dark themes on `/archived` (400 rows) and `/inbox` 「全部」 (200 rows).
"""

from __future__ import annotations

from collections import Counter
from contextlib import closing
import ctypes
from datetime import datetime, timedelta, timezone
from functools import partial
import http.cookiejar
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import math
import os
from pathlib import Path
import queue
import re
import shutil
import signal
import sqlite3
import subprocess
import sys
import threading
import time
import traceback
from typing import Any
import urllib.error
import urllib.parse
import urllib.request
import uuid

import psutil

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts import run_macos_desktop_live_gate as gate  # noqa: E402

intel_smoke = gate.intel_smoke
rc8 = gate.rc8

APP_TAG = os.environ.get("TRACE_APP_TAG", "gh-v3.2.15rc40")
PREV_TAG = os.environ.get("TRACE_PREV_TAG", "gh-v3.2.15rc39")
APP_SHA256 = os.environ.get(
    "TRACE_APP_SHA256",
    "d5f5c5b551a01916a9e90854c3f0c067ef638e247828d609f26c6dddb9dc164d",
).strip()
UI_SRC_DIR = Path(os.environ["TRACE_UI_SRC_DIR"]).resolve()
UI_DIST_DIR = UI_SRC_DIR / "ui" / "dist"
UI_REF = os.environ.get("TRACE_UI_REF", "unknown")
CANDIDATE_UI_SRC_RAW = os.environ.get("TRACE_CANDIDATE_UI_SRC_DIR", "").strip()
CANDIDATE_UI_SRC_DIR = Path(CANDIDATE_UI_SRC_RAW).resolve() if CANDIDATE_UI_SRC_RAW else None
CANDIDATE_UI_REF = os.environ.get("TRACE_CANDIDATE_UI_REF", "").strip()
ARCHIVED_COUNT = int(os.environ.get("TRACE_ARCHIVED_COUNT", "400"))
INBOX_COUNT = int(os.environ.get("TRACE_INBOX_COUNT", "200"))
EVIDENCE_DIR = Path(
    os.environ.get(
        "TRACE_EVIDENCE_DIR",
        str(Path(os.environ.get("RUNNER_TEMP", "/tmp")) / "trace-archived-wkwebview"),
    )
)
PORT = 5123


class TraceError(RuntimeError):
    """Raised when a trace setup or execution invariant fails."""


def _log(msg: str) -> None:
    print(f"[wk-trace {time.strftime('%H:%M:%S', time.gmtime())}] {msg}", flush=True)


def _seed_isolated_avault_machine_key(avibe_home: Path) -> Path:
    vault_dir = avibe_home / "state" / "vault"
    avibe_home.mkdir(parents=True, exist_ok=True, mode=0o700)
    (avibe_home / "state").mkdir(parents=True, exist_ok=True, mode=0o700)
    vault_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(vault_dir, 0o700)
    key_path = vault_dir / "machine.key"
    fd = os.open(key_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, os.urandom(32))
    finally:
        os.close(fd)
    os.chmod(key_path, 0o600)
    return key_path


class LoopbackApiClient:
    def __init__(self, port: int) -> None:
        self.port = port
        self.base_url = f"http://127.0.0.1:{port}"
        self.jar = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}),
            urllib.request.HTTPCookieProcessor(self.jar),
        )
        self._csrf: str | None = None

    def _ensure_csrf(self) -> str:
        if self._csrf:
            return self._csrf
        data = self.call("GET", "/api/csrf-token")
        tok = data.get("csrf_token")
        if not isinstance(tok, str) or not tok:
            raise TraceError("missing_csrf_token")
        self._csrf = tok
        return tok

    def get_raw(self, path: str, timeout: float = 5.0) -> tuple[int, dict[str, Any]]:
        req = urllib.request.Request(
            f"{self.base_url}{path}",
            headers={"Origin": self.base_url, "Host": f"127.0.0.1:{self.port}"},
            method="GET",
        )
        try:
            with self.opener.open(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
                return resp.status, json.loads(raw) if raw.strip() else {}
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", errors="replace")
            try:
                body = json.loads(raw) if raw.strip() else {}
            except ValueError:
                body = {"raw": raw[:200]}
            return exc.code, body

    def call(
        self,
        method: str,
        path: str,
        payload: dict[str, Any] | None = None,
        timeout: float = 45.0,
    ) -> dict[str, Any]:
        headers = {"Origin": self.base_url, "Host": f"127.0.0.1:{self.port}"}
        data: bytes | None = None
        if method != "GET":
            headers["X-Vibe-CSRF-Token"] = self._ensure_csrf()
            headers["Content-Type"] = "application/json"
            data = json.dumps(payload if payload is not None else {}).encode("utf-8")
        req = urllib.request.Request(
            f"{self.base_url}{path}", data=data, headers=headers, method=method
        )
        try:
            with self.opener.open(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
                return json.loads(raw) if raw.strip() else {}
        except urllib.error.HTTPError as exc:
            if exc.code == 403 and method != "GET":
                self._csrf = None
                headers["X-Vibe-CSRF-Token"] = self._ensure_csrf()
                req2 = urllib.request.Request(
                    f"{self.base_url}{path}", data=data, headers=headers, method=method
                )
                with self.opener.open(req2, timeout=timeout) as resp:
                    raw = resp.read().decode("utf-8", errors="replace")
                    return json.loads(raw) if raw.strip() else {}
            raw = exc.read().decode("utf-8", errors="replace")
            raise TraceError(f"http_{method}_{path}_{exc.code}:{raw[:240]}") from exc


def _list_webkit_pids() -> dict[str, list[int]]:
    cp = subprocess.run(
        ["/bin/ps", "-axo", "pid=,command="],
        capture_output=True,
        text=True,
        check=False,
    )
    out: dict[str, list[int]] = {"webcontent": [], "gpu": [], "networking": []}
    for line in cp.stdout.splitlines():
        parts = line.strip().split(None, 1)
        if len(parts) < 2:
            continue
        try:
            pid = int(parts[0])
        except ValueError:
            continue
        cmd = parts[1]
        # Never attribute standalone Safari.app Cryptex XPC helpers to Avibe.app's WKWebView.
        if "StagedFrameworks/Safari/" in cmd:
            continue
        if "com.apple.WebKit.WebContent" in cmd:
            out["webcontent"].append(pid)
        elif "com.apple.WebKit.GPU" in cmd:
            out["gpu"].append(pid)
        elif "com.apple.WebKit.Networking" in cmd:
            out["networking"].append(pid)
    return out


def _case_pids(case_root: Path) -> list[int]:
    cp = subprocess.run(
        ["/bin/ps", "-axo", "pid=,command="],
        capture_output=True,
        text=True,
        check=False,
    )
    root_s = str(case_root)
    pids: list[int] = []
    for line in cp.stdout.splitlines():
        parts = line.strip().split(None, 1)
        if len(parts) < 2:
            continue
        try:
            pid = int(parts[0])
        except ValueError:
            continue
        if pid != os.getpid() and root_s in parts[1]:
            pids.append(pid)
    return pids


def _stop_app_and_runtime(case_root: Path, app_pid: int | None, owned_pids: set[int]) -> None:
    if app_pid:
        try:
            os.kill(app_pid, signal.SIGTERM)
        except OSError:
            pass
    deadline = time.monotonic() + 20.0
    while time.monotonic() < deadline:
        live = _case_pids(case_root)
        if not live:
            return
        time.sleep(0.25)
    for pid in set(_case_pids(case_root)) | set(owned_pids):
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            pass
    time.sleep(2.0)
    for pid in _case_pids(case_root):
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            pass
    time.sleep(0.5)


def _seed_sqlite_sessions(
    *,
    db_path: Path,
    projects: list[dict[str, str]],
    bots: list[dict[str, str]],
    archived_count: int,
    inbox_count: int,
) -> dict[str, Any]:
    """Seed realistic archived + active Inbox sessions directly into stopped vibe.sqlite."""
    now = datetime.now(timezone.utc)
    archived_topics = int(archived_count * 0.30)
    inbox_topics = int(inbox_count * 0.30)

    zh_topics = [
        "WKWebView 长列表滚动与主线程重绘排查",
        "发布候选版本回退脚本验证与日志留痕",
        "桌面端通知与多实例切换边界测试",
        "移动端项目列表滚动位置恢复检查",
        "伙伴话题归档与恢复接口联调记录",
        "模型网关配额与切换策略复盘纪要",
        "安全密钥边界与本地存储瘦身规划",
        "收件箱筛选标签与未读计数对齐",
    ]
    en_topics = [
        "Desktop self-update button manifest verification",
        "SQLite WAL checkpoint & busy restart latency",
        "Workbench sidebar project ordering audit",
        "Core Animation fixed-background repaint notes",
        "Remote access tunnel reconnect checklist",
        "Archive search pagination & cursor stability",
    ]

    with closing(sqlite3.connect(str(db_path), timeout=30.0)) as conn:
        conn.execute("PRAGMA foreign_keys = ON")
        sess_cols = {
            row[1] for row in conn.execute("PRAGMA table_info(agent_sessions)").fetchall()
        }
        msg_cols = {
            row[1] for row in conn.execute("PRAGMA table_info(messages)").fetchall()
        }
        required_sess = {
            "id", "scope_id", "agent_id", "agent_name", "agent_backend", "agent_variant",
            "model", "session_anchor", "workdir", "native_session_id", "title", "status",
            "visibility", "pinned", "agent_status", "metadata_json", "created_at",
            "updated_at", "last_active_at",
        }
        missing_sess = required_sess - sess_cols
        if missing_sess:
            raise TraceError(f"missing_agent_sessions_columns:{sorted(missing_sess)}")
        required_msg = {
            "id", "scope_id", "session_id", "platform", "author", "type",
            "content_text", "content_json", "metadata_json", "created_at",
            "updated_at", "read_at", "context_seq",
        }
        missing_msg = required_msg - msg_cols
        if missing_msg:
            raise TraceError(f"missing_messages_columns:{sorted(missing_msg)}")

        def _insert_one(
            *,
            sid: str,
            scope_id: str | None,
            workdir: str | None,
            title: str,
            status: str,
            visibility: str,
            meta: dict[str, Any],
            ts: str,
            agent_id: str | None,
            agent_name: str,
            preview_text: str,
            read_at: str | None,
        ) -> None:
            conn.execute(
                """
                INSERT INTO agent_sessions (
                    id, scope_id, agent_id, agent_name, agent_backend, agent_variant,
                    model, session_anchor, workdir, native_session_id, title, status,
                    visibility, pinned, agent_status, metadata_json, created_at,
                    updated_at, last_active_at
                ) VALUES (?, ?, ?, ?, 'vibey', 'default', 'c-loopback-fixture',
                          ?, ?, ?, ?, ?, ?, 0, 'idle', ?, ?, ?, ?)
                """,
                (
                    sid,
                    scope_id,
                    agent_id,
                    agent_name,
                    f"trace-anchor-{sid}",
                    workdir,
                    f"native-{sid}",
                    title,
                    status,
                    visibility,
                    json.dumps(meta, ensure_ascii=False),
                    ts,
                    ts,
                    ts,
                ),
            )
            mid = f"msg_{sid}"
            conn.execute(
                """
                INSERT INTO messages (
                    id, scope_id, session_id, platform, author, type,
                    author_name, source, content_text, content_json, metadata_json,
                    created_at, updated_at, delivered_at, read_at, context_seq
                ) VALUES (?, ?, ?, 'avibe', 'agent', 'result',
                          ?, 'agent', ?, ?, '{}', ?, ?, ?, ?, 1)
                """,
                (
                    mid,
                    scope_id,
                    sid,
                    agent_name,
                    preview_text,
                    json.dumps({"text": preview_text}, ensure_ascii=False),
                    ts,
                    ts,
                    ts,
                    read_at,
                ),
            )

        # Look up each project's exact scope_id from `scopes` (never hardcode prefix).
        resolved_projects: list[dict[str, str]] = []
        for p in projects:
            row = conn.execute(
                "SELECT id FROM scopes WHERE platform='avibe' AND scope_type='project' AND native_id=?",
                (p["id"],),
            ).fetchone()
            sid_scope = str(row[0]) if row and row[0] else ""
            if not sid_scope:
                raise TraceError(f"missing_project_scope_in_db:{p}")
            resolved_projects.append({**p, "scope_id": sid_scope})
        projects = resolved_projects

        # Look up each bot's authoritative agent_id from agent_sessions.
        resolved_bots: list[dict[str, str]] = []
        for b in bots:
            row = conn.execute(
                "SELECT agent_id FROM agent_sessions WHERE id = ?",
                (b["session_id"],),
            ).fetchone()
            aid = str(row[0]) if row and row[0] else ""
            if aid:
                resolved_bots.append({**b, "agent_id": aid})
        if not resolved_bots:
            raise TraceError(f"no_bot_agent_ids_in_db:{bots}")
        bots = resolved_bots

        # 1. Seed 400 archived sessions (120 partner topics + 280 project chats)
        for i in range(archived_count):
            is_topic = i < archived_topics
            ts = (now - timedelta(minutes=5 + i * 180)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
            proj = projects[i % len(projects)]
            if is_topic:
                bot = bots[i % len(bots)]
                sid = f"toparch{i:06d}"
                # 75% in a project, 25% root-level partner topic
                in_proj = (i % 4) != 0
                scope_id = proj["scope_id"] if in_proj else None
                workdir = proj["workdir"] if in_proj else None
                zh_or_en = zh_topics[i % len(zh_topics)] if i % 3 != 0 else en_topics[i % len(en_topics)]
                title = f"已结束话题 #{i + 1:03d} · {zh_or_en}"
                meta = {
                    "partner": bot["handle"],
                    "partner_agent_id": bot["agent_id"],
                    "title_source": "user",
                    "archived": {"at": ts, "by": "owner"},
                }
                _insert_one(
                    sid=sid,
                    scope_id=scope_id,
                    workdir=workdir,
                    title=title,
                    status="archived",
                    visibility="topic",
                    meta=meta,
                    ts=ts,
                    agent_id=bot["agent_id"],
                    agent_name=bot["display_name"],
                    preview_text=f"归档总结 #{i + 1:03d}：所有检查项已通过并留存记录。",
                    read_at=ts,
                )
            else:
                sid = f"sesarch{i:06d}"
                zh_or_en = zh_topics[i % len(zh_topics)] if i % 2 == 0 else en_topics[i % len(en_topics)]
                title = f"[{proj['display_name']}] #{i + 1:03d} {zh_or_en}"
                meta = {
                    "title_source": "user",
                    "archived": {"at": ts, "by": "owner"},
                }
                _insert_one(
                    sid=sid,
                    scope_id=proj["scope_id"],
                    workdir=proj["workdir"],
                    title=title,
                    status="archived",
                    visibility="foreground",
                    meta=meta,
                    ts=ts,
                    agent_id=None,
                    agent_name="vibey",
                    preview_text=f"项目 {proj['display_name']} 归档会话 #{i + 1:03d} 已结束。",
                    read_at=ts,
                )

        # 2. Seed 200 active Inbox sessions (60 partner topics + 140 project chats)
        for i in range(inbox_count):
            is_topic = i < inbox_topics
            ts = (now - timedelta(minutes=2 + i * 45)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
            proj = projects[i % len(projects)]
            read_at = None if i < 12 else ts
            if is_topic:
                bot = bots[i % len(bots)]
                sid = f"topinbx{i:06d}"
                scope_id = proj["scope_id"] if (i % 3) != 0 else None
                workdir = proj["workdir"] if scope_id else None
                zh_or_en = zh_topics[i % len(zh_topics)]
                title = f"活跃话题 #{i + 1:03d} · {zh_or_en}"
                meta = {
                    "partner": bot["handle"],
                    "partner_agent_id": bot["agent_id"],
                    "title_source": "user",
                }
                _insert_one(
                    sid=sid,
                    scope_id=scope_id,
                    workdir=workdir,
                    title=title,
                    status="active",
                    visibility="topic",
                    meta=meta,
                    ts=ts,
                    agent_id=bot["agent_id"],
                    agent_name=bot["display_name"],
                    preview_text=f"伙伴 {bot['display_name']} 回复 #{i + 1:03d}：已完成当前阶段核查，可以继续推进。",
                    read_at=read_at,
                )
            else:
                sid = f"sesinbx{i:06d}"
                zh_or_en = en_topics[i % len(en_topics)] if i % 2 else zh_topics[i % len(zh_topics)]
                title = f"[{proj['display_name']}] 活跃会话 #{i + 1:03d} · {zh_or_en}"
                _insert_one(
                    sid=sid,
                    scope_id=proj["scope_id"],
                    workdir=proj["workdir"],
                    title=title,
                    status="active",
                    visibility="foreground",
                    meta={"title_source": "user"},
                    ts=ts,
                    agent_id=None,
                    agent_name="vibey",
                    preview_text=f"项目 {proj['display_name']} 会话 #{i + 1:03d} 最新进展：全部单元测试与静态检查已通过。",
                    read_at=read_at,
                )

        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        arch_db = int(
            conn.execute("SELECT count(*) FROM agent_sessions WHERE status='archived'").fetchone()[0]
        )
        act_db = int(
            conn.execute("SELECT count(*) FROM agent_sessions WHERE status='active'").fetchone()[0]
        )
    return {
        "archived_in_db": arch_db,
        "archived_topics_seeded": archived_topics,
        "archived_chats_seeded": archived_count - archived_topics,
        "active_in_db": act_db,
        "inbox_seeded": inbox_count,
    }


def _build_probe_js(probe_base_url: str) -> str:
    """In-WebView JavaScript probe injected before app bundle in index.html."""
    return r"""
(function () {
  if (window.__AVIBE_WK_PROBE__) return;
  const PROBE_URL = __PROBE_URL__;

  const PROBE_ID = 'wk_' + Math.random().toString(36).slice(2, 10);
  // 1. Intercept window.fetch from t=0 to prove exact API call counts (e.g. double-fetch).
  const fetchLog = [];
  const origFetch = window.fetch.bind(window);
  window.fetch = function (input, init) {
    const url = typeof input === 'string' ? input : (input && input.url) || String(input);
    const method = (init && init.method) || (typeof input === 'object' && input && input.method) || 'GET';
    const startMs = performance.now();
    const entry = { url, method, start_ms: Math.round(startMs * 10) / 10, end_ms: null, duration_ms: null, status: null, rows: null };
    if (url.includes('/api/')) {
      fetchLog.push(entry);
    }
    return origFetch(input, init).then(
      (resp) => {
        const endMs = performance.now();
        entry.end_ms = Math.round(endMs * 10) / 10;
        entry.duration_ms = Math.round((endMs - startMs) * 10) / 10;
        entry.status = resp.status;
        if (url.includes('/api/archived-chats') || url.includes('/api/inbox')) {
          resp.clone().json().then((j) => {
            if (j && Array.isArray(j.rows)) entry.rows = j.rows.length;
            else if (j && Array.isArray(j.sessions)) entry.rows = j.sessions.length;
            if (j && typeof j.total === 'number') entry.total = j.total;
          }).catch(() => {});
        }
        return resp;
      },
      (err) => {
        const endMs = performance.now();
        entry.end_ms = Math.round(endMs * 10) / 10;
        entry.duration_ms = Math.round((endMs - startMs) * 10) / 10;
        entry.error = String(err);
        throw err;
      }
    );
  };

  // Observe LongTasks when supported by WebKit.
  const longTasks = [];
  try {
    const po = new PerformanceObserver((list) => {
      for (const e of list.getEntries()) {
        longTasks.push({ start: Math.round(e.startTime), duration: Math.round(e.duration * 10) / 10 });
      }
    });
    po.observe({ entryTypes: ['longtask'] });
  } catch (_) {}

  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
  const nextFrame = () => new Promise((r) => requestAnimationFrame((ts) => r(ts)));

  async function waitFor(fn, timeoutMs, intervalMs) {
    const deadline = performance.now() + (timeoutMs || 15000);
    while (performance.now() < deadline) {
      const val = fn();
      if (val) return val;
      await sleep(intervalMs || 40);
    }
    throw new Error('timeout_waiting_in_webview');
  }

  function percentile(sorted, p) {
    if (!sorted.length) return null;
    const idx = Math.min(sorted.length - 1, Math.max(0, Math.ceil((p / 100) * sorted.length) - 1));
    return Math.round(sorted[idx] * 100) / 100;
  }

  function summarizeDeltas(deltas, jsTimes, extra) {
    const clean = deltas.filter((d) => Number.isFinite(d) && d > 0 && d < 5000);
    const sorted = [...clean].sort((a, b) => a - b);
    const totalMs = clean.reduce((a, b) => a + b, 0);
    const meanMs = clean.length ? totalMs / clean.length : 0;
    const fps = meanMs > 0 ? 1000 / meanMs : 0;
    const jsSorted = [...jsTimes].sort((a, b) => a - b);
    return Object.assign(
      {
        frames: clean.length,
        total_ms: Math.round(totalMs * 10) / 10,
        fps: Math.round(fps * 100) / 100,
        dt_mean_ms: Math.round(meanMs * 100) / 100,
        dt_p50_ms: percentile(sorted, 50),
        dt_p90_ms: percentile(sorted, 90),
        dt_p95_ms: percentile(sorted, 95),
        dt_p99_ms: percentile(sorted, 99),
        dt_max_ms: sorted.length ? Math.round(sorted[sorted.length - 1] * 100) / 100 : null,
        gt_18ms: clean.filter((d) => d > 18).length,
        gt_20ms: clean.filter((d) => d > 20).length,
        gt_33ms: clean.filter((d) => d > 33.4).length,
        gt_50ms: clean.filter((d) => d > 50).length,
        gt_100ms: clean.filter((d) => d > 100).length,
        js_p50_ms: percentile(jsSorted, 50),
        js_p95_ms: percentile(jsSorted, 95),
        js_max_ms: jsSorted.length ? Math.round(jsSorted[jsSorted.length - 1] * 100) / 100 : null,
      },
      extra || {}
    );
  }

  function getScrollOwner() {
    const main = document.getElementById('app-shell-scroll');
    if (main) {
      const oy = getComputedStyle(main).overflowY;
      if ((oy === 'auto' || oy === 'scroll') && main.scrollHeight > main.clientHeight + 20) {
        return { kind: 'main', el: main };
      }
    }
    return { kind: 'window', el: document.scrollingElement || document.documentElement };
  }

  function readScrollY(owner) {
    return owner.kind === 'main' ? owner.el.scrollTop : window.scrollY;
  }

  function writeScrollY(owner, y) {
    if (owner.kind === 'main') owner.el.scrollTop = y;
    else window.scrollTo(0, y);
  }

  function maxScrollY(owner) {
    if (owner.kind === 'main') return Math.max(0, owner.el.scrollHeight - owner.el.clientHeight);
    const se = document.scrollingElement || document.documentElement;
    return Math.max(0, se.scrollHeight - window.innerHeight);
  }

  function archivedLoadedCount() {
    const body = document.querySelector('[data-archived-loaded]');
    if (body) {
      const n = Number(body.getAttribute('data-archived-loaded') || '0');
      if (Number.isFinite(n) && n >= 0) return n;
    }
    return document.querySelectorAll('[data-archived-row]').length;
  }

  function findArchivedLoadMoreButton() {
    return Array.from(document.querySelectorAll('[data-archived-page] button')).find(
      (b) =>
        !b.dataset.archivedRestore &&
        !b.getAttribute('aria-label') &&
        !b.disabled &&
        (b.className || '').includes('text-cyan-ink')
    );
  }

  function pageMetrics() {
    const main = document.getElementById('app-shell-scroll');
    const ms = main ? getComputedStyle(main) : null;
    const se = document.scrollingElement || document.documentElement;
    const archLoaded = document.querySelector('[data-archived-loaded]');
    const archCard = (archLoaded && archLoaded.parentElement) ||
      document.querySelector('[data-archived-page] .rounded-xl.shadow-elevation-0');
    const inboxRow = document.querySelector('[data-inbox-session-id]');
    const inboxCard = inboxRow ? inboxRow.closest('div.rounded-xl') || inboxRow.parentElement?.parentElement : null;
    const card = archCard || inboxCard;
    const cardStyle = card ? getComputedStyle(card) : null;
    const cardRect = card ? card.getBoundingClientRect() : null;
    return {
      pathname: location.pathname,
      theme: document.documentElement.getAttribute('data-theme') || 'system',
      visibility: document.visibilityState,
      has_focus: document.hasFocus(),
      viewport: {
        width: window.innerWidth,
        height: window.innerHeight,
        dpr: window.devicePixelRatio,
        screenX: window.screenX,
        screenY: window.screenY,
        outerWidth: window.outerWidth,
        outerHeight: window.outerHeight,
        screenWidth: window.screen.width,
        screenHeight: window.screen.height,
      },
      scroll_owner: getScrollOwner().kind,
      doc_scroll_height: se ? se.scrollHeight : null,
      main_style: ms ? {
        backgroundAttachment: ms.backgroundAttachment,
        backgroundImage_len: (ms.backgroundImage || '').length,
        backgroundImage_has_radial: (ms.backgroundImage || '').includes('radial-gradient'),
        overflowY: ms.overflowY,
        height_px: main ? Math.round(main.getBoundingClientRect().height) : null,
      } : null,
      card_style: cardStyle ? {
        height_px: cardRect ? Math.round(cardRect.height) : null,
        width_px: cardRect ? Math.round(cardRect.width) : null,
        overflow: cardStyle.overflow,
        borderRadius: cardStyle.borderRadius,
        boxShadow: cardStyle.boxShadow,
      } : null,
      archived_rows_mounted: document.querySelectorAll('[data-archived-row]').length,
      archived_rows: archivedLoadedCount(),
      inbox_rows: document.querySelectorAll('[data-inbox-session-id]').length,
      dom_nodes: document.querySelectorAll('*').length,
      svg_nodes: document.querySelectorAll('svg').length,
    };
  }

  function clearAblations() {
    const st = document.getElementById('__perf_ablation_style');
    if (st) st.remove();
    const bd = document.getElementById('__perf_backdrop');
    if (bd) bd.remove();
  }

  function applyAblation(mode) {
    clearAblations();
    if (mode === 'baseline') return;

    const style = document.createElement('style');
    style.id = '__perf_ablation_style';
    const cssParts = [];

    if (
      mode === 'fixed_backdrop' ||
      mode === 'fixed_backdrop_noshadow' ||
      mode === 'backdrop_plus_cv_noshadow'
    ) {
      const bd = document.createElement('div');
      bd.id = '__perf_backdrop';
      bd.setAttribute('aria-hidden', 'true');
      bd.style.cssText = [
        'position: fixed',
        'top: 0',
        'right: 0',
        'bottom: 0',
        'left: var(--app-sidebar-w, 248px)',
        'background: var(--gradient-console)',
        'pointer-events: none',
        'z-index: 0',
      ].join('; ') + ';';
      document.body.prepend(bd);
      cssParts.push(`
        main#app-shell-scroll {
          background: transparent !important;
          background-image: none !important;
          background-attachment: scroll !important;
          position: relative !important;
          z-index: 1 !important;
        }
      `);
    }

    if (
      mode === 'no_giant_card_clip_shadow' ||
      mode === 'fixed_backdrop_noshadow' ||
      mode === 'backdrop_plus_cv_noshadow'
    ) {
      cssParts.push(`
        [data-archived-page] .rounded-xl.shadow-elevation-0,
        main .rounded-xl.shadow-elevation-0 {
          overflow: visible !important;
          box-shadow: none !important;
          border-radius: 0 !important;
        }
      `);
    }

    if (mode === 'backdrop_plus_cv_noshadow') {
      cssParts.push(`
        [data-archived-page] .rounded-xl.shadow-elevation-0 > div > div,
        [data-inbox-session-id] {
          content-visibility: auto !important;
          contain-intrinsic-size: auto 58px !important;
        }
      `);
    }

    style.textContent = cssParts.join('\n');
    document.head.appendChild(style);
  }

  async function postJson(path, body) {
    const resp = await origFetch(PROBE_URL + path, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    });
    return resp.json().catch(() => ({}));
  }

  async function runRafScroll(durationMs, stepPx, tag) {
    const owner = getScrollOwner();
    writeScrollY(owner, 0);
    await nextFrame();
    await nextFrame();
    const maxY = maxScrollY(owner);
    if (maxY < 100) {
      return { error: 'insufficient_scroll_range', max_scroll_y: maxY };
    }

    const deltas = [];
    const jsTimes = [];
    let scrollEvents = 0;
    const scrollTarget = owner.kind === 'main' ? owner.el : window;
    const onScroll = () => { scrollEvents += 1; };
    scrollTarget.addEventListener('scroll', onScroll, { passive: true });

    const ltStart = longTasks.length;
    await postJson('/marker', { event: 'scroll_start', kind: 'raf', tag, duration_ms: durationMs });

    let y = 0;
    let dir = 1;
    let prevTs = null;
    const startWall = performance.now();
    let totalDistance = 0;

    await new Promise((resolve) => {
      function tick(ts) {
        if (prevTs !== null) {
          deltas.push(ts - prevTs);
        }
        prevTs = ts;
        const t0 = performance.now();
        y += dir * stepPx;
        if (y >= maxY) { y = maxY; dir = -1; }
        else if (y <= 0) { y = 0; dir = 1; }
        writeScrollY(owner, y);
        totalDistance += stepPx;
        jsTimes.push(performance.now() - t0);
        if (performance.now() - startWall >= durationMs) {
          resolve();
          return;
        }
        requestAnimationFrame(tick);
      }
      requestAnimationFrame(tick);
    });

    scrollTarget.removeEventListener('scroll', onScroll);
    const markerResp = await postJson('/marker', { event: 'scroll_end', kind: 'raf', tag });
    return summarizeDeltas(deltas, jsTimes, {
      scroll_kind: 'raf',
      max_scroll_y: Math.round(maxY),
      total_distance_px: Math.round(totalDistance),
      scroll_events: scrollEvents,
      long_tasks: longTasks.slice(ltStart),
      host_metrics: markerResp,
    });
  }

  async function runWheelScroll(durationMs, tag) {
    const owner = getScrollOwner();
    writeScrollY(owner, 0);
    await nextFrame();
    await nextFrame();
    const maxY = maxScrollY(owner);
    if (maxY < 100) {
      return { error: 'insufficient_scroll_range', max_scroll_y: maxY };
    }

    const deltas = [];
    const jsTimes = [];
    let scrollEvents = 0;
    let minY = readScrollY(owner);
    let maxSeenY = minY;
    const scrollTarget = owner.kind === 'main' ? owner.el : window;
    const onScroll = () => {
      scrollEvents += 1;
      const cur = readScrollY(owner);
      if (cur < minY) minY = cur;
      if (cur > maxSeenY) maxSeenY = cur;
    };
    scrollTarget.addEventListener('scroll', onScroll, { passive: true });

    const ltStart = longTasks.length;
    const center = {
      x: Math.round(window.screenX + window.innerWidth * 0.62),
      y: Math.round(window.screenY + window.innerHeight * 0.52),
    };
    await postJson('/marker', {
      event: 'wheel_start',
      kind: 'wheel',
      tag,
      duration_ms: durationMs,
      center,
    });

    let prevTs = null;
    const startWall = performance.now();
    await new Promise((resolve) => {
      function tick(ts) {
        if (prevTs !== null) {
          deltas.push(ts - prevTs);
        }
        prevTs = ts;
        const t0 = performance.now();
        // Touch readScrollY lightly so we observe compositor sync without driving scroll.
        void readScrollY(owner);
        jsTimes.push(performance.now() - t0);
        if (performance.now() - startWall >= durationMs + 250) {
          resolve();
          return;
        }
        requestAnimationFrame(tick);
      }
      requestAnimationFrame(tick);
    });

    scrollTarget.removeEventListener('scroll', onScroll);
    const endY = readScrollY(owner);
    const markerResp = await postJson('/marker', { event: 'wheel_end', kind: 'wheel', tag });
    return summarizeDeltas(deltas, jsTimes, {
      scroll_kind: 'cgevent_wheel',
      max_scroll_y: Math.round(maxY),
      scroll_y_end: Math.round(endY),
      scroll_y_span: Math.round(maxSeenY - minY),
      wheel_moved: (maxSeenY - minY) > 50,
      scroll_events: scrollEvents,
      long_tasks: longTasks.slice(ltStart),
      host_metrics: markerResp,
    });
  }

  async function handleCommand(cmd) {
    const action = cmd.action;
    if (action === 'env') {
      return {
        ua: navigator.userAgent,
        page: pageMetrics(),
      };
    }

    if (action === 'set_theme') {
      document.documentElement.setAttribute('data-theme', cmd.theme);
      await nextFrame();
      await nextFrame();
      await sleep(300);
      return { page: pageMetrics() };
    }

    if (action === 'open_archived') {
      clearAblations();
      // Ensure we start from a sidebar page where [data-archived-entry] exists.
      const entry = await waitFor(() => document.querySelector('[data-archived-entry]'), 20000, 100);
      await sleep(400);
      const fetchStartIdx = fetchLog.length;
      const ltStart = longTasks.length;
      const t0 = performance.now();
      entry.click();
      await waitFor(() => archivedLoadedCount() >= 30, 15000, 16);
      await nextFrame();
      const firstRowMs = Math.round((performance.now() - t0) * 10) / 10;
      await sleep(1200);
      const settledMs = Math.round((performance.now() - t0) * 10) / 10;
      const archFetches = fetchLog
        .slice(fetchStartIdx)
        .filter((f) => f.url.includes('/api/archived-chats'));
      return {
        open_to_first_row_ms: firstRowMs,
        open_to_settled_ms: settledMs,
        archived_fetches: archFetches,
        archived_fetch_count: archFetches.length,
        long_tasks: longTasks.slice(ltStart),
        page: pageMetrics(),
      };
    }

    if (action === 'load_all_archived') {
      const target = cmd.target || 400;
      const pageLoads = [];
      const owner = getScrollOwner();
      for (let step = 0; step < 30; step++) {
        const curCount = archivedLoadedCount();
        if (curCount >= target) break;
        const btn = findArchivedLoadMoreButton();
        if (!btn) {
          writeScrollY(owner, maxScrollY(owner));
          await sleep(250);
          const cur2 = archivedLoadedCount();
          if (cur2 >= target) break;
          if (cur2 === curCount) {
            await sleep(450);
            const btnRetry = findArchivedLoadMoreButton();
            if (!btnRetry) break;
            btnRetry.click();
          }
          continue;
        }
        const t0 = performance.now();
        let maxGap = 0;
        let prev = t0;
        let done = false;
        const rafWatch = () => {
          const now = performance.now();
          if (now - prev > maxGap) maxGap = now - prev;
          prev = now;
          if (!done) requestAnimationFrame(rafWatch);
        };
        requestAnimationFrame(rafWatch);
        btn.click();
        await waitFor(
          () => archivedLoadedCount() > curCount,
          10000,
          20
        );
        await nextFrame();
        done = true;
        const newCount = archivedLoadedCount();
        pageLoads.push({
          step: step + 1,
          rows_after: newCount,
          mounted_after: document.querySelectorAll('[data-archived-row]').length,
          elapsed_ms: Math.round((performance.now() - t0) * 10) / 10,
          max_raf_gap_ms: Math.round(maxGap * 10) / 10,
        });
      }
      writeScrollY(owner, 0);
      await nextFrame();
      await sleep(300);
      return {
        page_loads: pageLoads,
        page: pageMetrics(),
      };
    }

    if (action === 'open_inbox_all') {
      clearAblations();
      const target = cmd.target || 200;
      const inboxLink = await waitFor(
        () => document.querySelector('a[href="/inbox"]'),
        15000,
        100
      );
      inboxLink.click();
      const allBtn = await waitFor(
        () => document.querySelector('[data-inbox-filter="all"]'),
        15000,
        50
      );
      allBtn.click();
      await waitFor(
        () => document.querySelectorAll('[data-inbox-session-id]').length >= 20,
        15000,
        50
      );
      const pageLoads = [];
      const owner = getScrollOwner();
      for (let step = 0; step < 20; step++) {
        const curCount = document.querySelectorAll('[data-inbox-session-id]').length;
        if (curCount >= target) break;
        // Load-more button at bottom of InboxPage has self-center rounded-md border-edge
        const btn = Array.from(document.querySelectorAll('main button')).find((b) => {
          if (b.dataset.inboxControl !== undefined || b.dataset.inboxFilter !== undefined) return false;
          if (b.closest('[data-inbox-session-id]')) return false;
          const cls = b.className || '';
          return cls.includes('self-center') && cls.includes('border-edge');
        });
        if (!btn) {
          await sleep(350);
          if (document.querySelectorAll('[data-inbox-session-id]').length === curCount) break;
          continue;
        }
        const t0 = performance.now();
        btn.click();
        await waitFor(
          () => document.querySelectorAll('[data-inbox-session-id]').length > curCount,
          10000,
          25
        );
        await nextFrame();
        pageLoads.push({
          step: step + 1,
          rows_after: document.querySelectorAll('[data-inbox-session-id]').length,
          elapsed_ms: Math.round((performance.now() - t0) * 10) / 10,
        });
      }
      writeScrollY(owner, 0);
      await nextFrame();
      await sleep(300);
      return {
        page_loads: pageLoads,
        page: pageMetrics(),
      };
    }

    if (action === 'apply_ablation') {
      applyAblation(cmd.mode);
      await nextFrame();
      await nextFrame();
      await sleep(250);
      return { mode: cmd.mode, page: pageMetrics() };
    }

    if (action === 'scroll_raf') {
      return await runRafScroll(cmd.duration_ms || 3500, cmd.step_px || 48, cmd.tag || 'raf');
    }

    if (action === 'scroll_wheel') {
      return await runWheelScroll(cmd.duration_ms || 3000, cmd.tag || 'wheel');
    }

    throw new Error('unknown_command:' + action);
  }

  async function mainLoop() {
    try {
      await postJson('/boot', {
        href: location.href,
        readyState: document.readyState,
        ua: navigator.userAgent,
      });
    } catch (_) {}

    window.addEventListener('error', (e) => {
      void postJson('/log', { kind: 'error', msg: String(e.message || e), filename: e.filename, lineno: e.lineno }).catch(() => {});
    });
    window.addEventListener('unhandledrejection', (e) => {
      void postJson('/log', { kind: 'rejection', msg: String(e.reason || e) }).catch(() => {});
    });

    // Wait for React root to mount; emit DOM snapshot if delayed >8s.
    const mountDeadline = performance.now() + 30000;
    let loggedDiag = false;
    while (performance.now() < mountDeadline) {
      if (document.getElementById('app-shell-scroll')) break;
      if (!loggedDiag && performance.now() > mountDeadline - 22000) {
        loggedDiag = true;
        void postJson('/log', {
          kind: 'waiting_for_shell',
          href: location.href,
          title: document.title,
          visibility: document.visibilityState,
          root_html: (document.getElementById('root')?.innerHTML || '').slice(0, 600),
          body_text: (document.body?.innerText || '').slice(0, 400),
        }).catch(() => {});
      }
      await sleep(100);
    }
    if (!document.getElementById('app-shell-scroll')) {
      await postJson('/log', {
        kind: 'shell_missing',
        href: location.href,
        title: document.title,
        root_html: (document.getElementById('root')?.innerHTML || '').slice(0, 800),
        body_text: (document.body?.innerText || '').slice(0, 500),
      }).catch(() => {});
      return;
    }
    await sleep(600);
    const readyResp = await postJson('/ready', { probe_id: PROBE_ID, ua: navigator.userAgent, page: pageMetrics() });
    if (!readyResp || !readyResp.accepted) {
      return;
    }

    while (true) {
      let cmd;
      try {
        const resp = await origFetch(PROBE_URL + '/command?probe_id=' + encodeURIComponent(PROBE_ID));
        cmd = await resp.json();
      } catch (e) {
        await sleep(300);
        continue;
      }
      if (!cmd || cmd.action === 'idle') {
        await sleep(100);
        continue;
      }
      if (cmd.action === 'done') {
        await postJson('/result', { probe_id: PROBE_ID, id: cmd.id, ok: true, result: { done: true } });
        return;
      }
      try {
        const result = await handleCommand(cmd);
        await postJson('/result', { probe_id: PROBE_ID, id: cmd.id, ok: true, result });
      } catch (err) {
        await postJson('/result', {
          probe_id: PROBE_ID,
          id: cmd.id,
          ok: false,
          error: String(err && err.stack ? err.stack : err),
        });
      }
    }
  }

  window.__AVIBE_WK_PROBE__ = true;
  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', () => { void mainLoop(); });
  } else {
    void mainLoop();
  }
})();
""".replace("__PROBE_URL__", json.dumps(probe_base_url))


class _CGPoint(ctypes.Structure):
    _fields_ = [("x", ctypes.c_double), ("y", ctypes.c_double)]


class CGWheelSender:
    """Best-effort native macOS pixel-delta trackpad scroll via CoreGraphics ctypes."""

    def __init__(self) -> None:
        self._cg = ctypes.CDLL(
            "/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics"
        )
        self._cg.CGEventCreateMouseEvent.restype = ctypes.c_void_p
        self._cg.CGEventCreateMouseEvent.argtypes = [
            ctypes.c_void_p,
            ctypes.c_uint32,
            _CGPoint,
            ctypes.c_uint32,
        ]
        self._cg.CGEventSetLocation.restype = None
        self._cg.CGEventSetLocation.argtypes = [ctypes.c_void_p, _CGPoint]
        self._cg.CGEventCreateScrollWheelEvent2.restype = ctypes.c_void_p
        self._cg.CGEventCreateScrollWheelEvent2.argtypes = [
            ctypes.c_void_p,
            ctypes.c_uint32,
            ctypes.c_uint32,
            ctypes.c_int32,
            ctypes.c_int32,
            ctypes.c_int32,
        ]
        self._cg.CGEventPost.restype = None
        self._cg.CGEventPost.argtypes = [ctypes.c_uint32, ctypes.c_void_p]
        self._cg.CFRelease.restype = None
        self._cg.CFRelease.argtypes = [ctypes.c_void_p]

    def scroll_loop(
        self,
        *,
        x: float,
        y: float,
        duration_s: float,
        stop_evt: threading.Event,
    ) -> dict[str, Any]:
        # kCGHIDEventTap = 0, kCGEventMouseMoved = 5, kCGScrollEventUnitPixel = 0
        pt = _CGPoint(float(x), float(y))
        mv = self._cg.CGEventCreateMouseEvent(None, 5, pt, 0)
        if mv:
            self._cg.CGEventPost(0, mv)
            self._cg.CFRelease(mv)
        time.sleep(0.05)

        t0 = time.monotonic()
        sent = 0
        # Scroll down 1.5s then up 1.5s at ~60Hz, -42px/+42px per tick.
        half = duration_s / 2.0
        while not stop_evt.is_set() and (time.monotonic() - t0) < duration_s:
            elapsed = time.monotonic() - t0
            delta_px = -42 if elapsed < half else 42
            ev = self._cg.CGEventCreateScrollWheelEvent2(None, 0, 1, delta_px, 0, 0)
            if ev:
                self._cg.CGEventSetLocation(ev, pt)
                self._cg.CGEventPost(0, ev)
                self._cg.CFRelease(ev)
                sent += 1
            time.sleep(1.0 / 60.0)
        return {"events_posted": sent, "target": {"x": x, "y": y}}


def _snapshot_cpu_rss(pids: dict[str, list[int]]) -> dict[str, dict[int, dict[str, float]]]:
    snap: dict[str, dict[int, dict[str, float]]] = {}
    for role, plist in pids.items():
        role_map: dict[int, dict[str, float]] = {}
        for pid in plist:
            try:
                p = psutil.Process(pid)
                ct = p.cpu_times()
                mi = p.memory_info()
                role_map[pid] = {
                    "cpu_user": float(ct.user),
                    "cpu_sys": float(ct.system),
                    "rss_mib": round(mi.rss / (1024 * 1024), 2),
                }
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue
        snap[role] = role_map
    return snap


def _diff_cpu_rss(
    before: dict[str, dict[int, dict[str, float]]],
    after: dict[str, dict[int, dict[str, float]]],
    wall_s: float,
) -> dict[str, Any]:
    out: dict[str, Any] = {"wall_s": round(wall_s, 3)}
    denom = max(wall_s, 0.05)
    for role in sorted(set(before) | set(after)):
        total_user = 0.0
        total_sys = 0.0
        max_rss = 0.0
        active_pids: list[int] = []
        per_pid: dict[str, dict[str, float]] = {}
        for pid, a in after.get(role, {}).items():
            active_pids.append(pid)
            max_rss += a["rss_mib"]
            b = before.get(role, {}).get(pid)
            du = max(0.0, a["cpu_user"] - b["cpu_user"]) if b else 0.0
            ds = max(0.0, a["cpu_sys"] - b["cpu_sys"]) if b else 0.0
            total_user += du
            total_sys += ds
            per_pid[str(pid)] = {
                "cpu_pct": round(((du + ds) / denom) * 100.0, 1),
                "rss_mib": a["rss_mib"],
            }
        total_cpu = total_user + total_sys
        out[role] = {
            "pids": active_pids,
            "cpu_pct": round((total_cpu / denom) * 100.0, 1),
            "user_s": round(total_user, 3),
            "sys_s": round(total_sys, 3),
            "rss_mib": round(max_rss, 1),
            "per_pid": per_pid,
        }
    return out


def _summarize_sample_file(path: Path) -> dict[str, Any]:
    """Parse macOS `sample` output for top hot symbols & WebKit paint/scroll signatures."""
    if not path.is_file():
        return {"present": False}
    text = path.read_text(encoding="utf-8", errors="replace")
    keywords = (
        "paintFillLayer",
        "BackgroundAttachmentFixed",
        "RadialGradient",
        "CGContextDrawRadialGradient",
        "BoxShadow",
        "drawBoxShadow",
        "paintBoxDecorations",
        "RenderLayerBacking",
        "ScrollingTree",
        "DisplayList",
        "CA::Layer",
        "CALayer",
        "CGContext",
        "WebCore::Render",
        "WebKit::RemoteLayer",
        "vImage",
        "CGS",
        "Metal",
        "MTL",
        "CoreText",
        "CTLineDraw",
    )
    kw_counts: dict[str, int] = {}
    for kw in keywords:
        cnt = len(re.findall(re.escape(kw), text))
        if cnt:
            kw_counts[kw] = cnt

    # Extract "Sort by top of stack" section (the hottest leaf frames).
    top_leaf: list[str] = []
    marker = "Sort by top of stack"
    idx = text.find(marker)
    if idx != -1:
        for ln in text[idx:].splitlines()[1:25]:
            s = ln.strip()
            if s:
                top_leaf.append(s)

    # Count distinct WebCore / WebKit / CoreGraphics symbols appearing in the call graph.
    sym_counter: Counter[str] = Counter()
    for ln in text.splitlines():
        m = re.search(r"\b(\d+)\s+([A-Za-z_][A-Za-z0-9_:<>~*& ,]+?)\s+\(in\s+([^)]+)\)", ln)
        if not m:
            continue
        cnt = int(m.group(1))
        sym = m.group(2).strip()
        lib = m.group(3).strip()
        if lib in {"WebCore", "WebKit", "CoreGraphics", "QuartzCore", "CoreText", "ImageIO"}:
            sym_counter[f"{lib}::{sym[:80]}"] = max(sym_counter[f"{lib}::{sym[:80]}"], cnt)

    return {
        "present": True,
        "bytes": path.stat().st_size,
        "keyword_hits": kw_counts,
        "top_leaf_lines": top_leaf[:15],
        "top_webkit_cg_symbols": [
            {"symbol": k, "max_samples": v} for k, v in sym_counter.most_common(18)
        ],
    }


class ProbeControllerServer:
    """Loopback HTTP server coordinating commands, metrics, psutil, sample, and CGEvent."""

    def __init__(
        self,
        *,
        evidence_dir: Path,
        sample_tags: set[str],
        get_tracked_pids: Any,
    ) -> None:
        self.evidence_dir = evidence_dir
        self.sample_tags = sample_tags
        self.get_tracked_pids = get_tracked_pids
        self.ready_event = threading.Event()
        self.ready_payload: dict[str, Any] = {}
        self._owner_lock = threading.Lock()
        self.owner_probe_id: str | None = None
        self._cmd_q: queue.Queue[dict[str, Any]] = queue.Queue()
        self._res_lock = threading.Lock()
        self._res_events: dict[str, threading.Event] = {}
        self._res_data: dict[str, dict[str, Any]] = {}
        self._active_lock = threading.Lock()
        self._active_scroll: dict[str, Any] = {}
        self._wheel_sender: CGWheelSender | None = None
        try:
            self._wheel_sender = CGWheelSender()
        except Exception as exc:
            _log(f"CGWheelSender init warning (non-fatal): {exc!r}")
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self.port = 0

    def start(self) -> int:
        ctrl = self

        class _Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, fmt: str, *args: Any) -> None:
                return

            def _send(self, obj: dict[str, Any], status: int = 200) -> None:
                raw = json.dumps(obj).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.send_header("Access-Control-Allow-Origin", "*")
                self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
                self.send_header("Access-Control-Allow-Headers", "Content-Type")
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(raw)

            def do_OPTIONS(self) -> None:  # noqa: N802
                self.send_response(204)
                self.send_header("Access-Control-Allow-Origin", "*")
                self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
                self.send_header("Access-Control-Allow-Headers", "Content-Type")
                self.send_header("Content-Length", "0")
                self.end_headers()

            def do_GET(self) -> None:  # noqa: N802
                parsed = urllib.parse.urlsplit(self.path)
                if parsed.path == "/ping":
                    self._send({"ok": True})
                    return
                if parsed.path == "/command":
                    qs = urllib.parse.parse_qs(parsed.query)
                    pid_tok = (qs.get("probe_id") or [""])[0]
                    with ctrl._owner_lock:
                        owner = ctrl.owner_probe_id
                    if not owner or pid_tok != owner:
                        self._send({"action": "done"})
                        return
                    try:
                        cmd = ctrl._cmd_q.get(timeout=0.5)
                    except queue.Empty:
                        cmd = {"action": "idle"}
                    self._send(cmd)
                    return
                self._send({"error": "not_found"}, status=404)

            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length") or "0")
                raw = self.rfile.read(length) if length > 0 else b"{}"
                body = json.loads(raw.decode("utf-8")) if raw else {}

                if self.path == "/boot":
                    _log(f"WKWebView /boot received: {body}")
                    self._send({"ok": True})
                    return

                if self.path == "/log":
                    _log(f"WKWebView /log: {body}")
                    self._send({"ok": True})
                    return

                if self.path == "/ready":
                    pid_tok = str(body.get("probe_id") or "")
                    ua = str(body.get("ua") or "")
                    vp = (body.get("page") or {}).get("viewport") or {}
                    # Reject standalone Safari.app tabs; only accept Avibe.app's real WKWebView
                    # (whose UA ends with AppleWebKit/... (KHTML, like Gecko) without Safari/).
                    if "Safari/" in ua or int(vp.get("width") or 0) < 800:
                        _log(f"WKWebView /ready REJECTED probe_id={pid_tok} ua={ua[:80]} vp={vp}")
                        self._send({"ok": True, "accepted": False})
                        return
                    with ctrl._owner_lock:
                        if ctrl.owner_probe_id is None:
                            ctrl.owner_probe_id = pid_tok
                            ctrl.ready_payload = body
                            ctrl.ready_event.set()
                            accepted = True
                        else:
                            accepted = (ctrl.owner_probe_id == pid_tok)
                    _log(f"WKWebView /ready probe_id={pid_tok} accepted={accepted} ua={ua[:80]} vp={vp}")
                    self._send({"ok": True, "accepted": accepted})
                    return

                if self.path == "/result":
                    cid = str(body.get("id") or "")
                    with ctrl._res_lock:
                        ctrl._res_data[cid] = body
                        ev = ctrl._res_events.get(cid)
                    if ev:
                        ev.set()
                    self._send({"ok": True})
                    return

                if self.path == "/marker":
                    resp = ctrl._handle_marker(body)
                    self._send(resp)
                    return

                self._send({"error": "not_found"}, status=404)

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self._server.daemon_threads = True
        self.port = int(self._server.server_address[1])
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return self.port

    def _handle_marker(self, body: dict[str, Any]) -> dict[str, Any]:
        ev = str(body.get("event") or "")
        tag = str(body.get("tag") or "scroll")
        if ev in ("scroll_start", "wheel_start"):
            pids = self.get_tracked_pids()
            snap0 = _snapshot_cpu_rss(pids)
            t0 = time.monotonic()
            sample_procs: list[tuple[str, Path, subprocess.Popen[str]]] = []
            if ev == "scroll_start" and tag in self.sample_tags:
                for role in ("webcontent", "gpu"):
                    role_pids = pids.get(role) or []
                    if role_pids:
                        # Pick the heaviest process by RSS (active main-window WebContent, not idle auxiliary).
                        def _rss_of(p: int) -> int:
                            try:
                                return int(psutil.Process(p).memory_info().rss)
                            except Exception:
                                return 0
                        target_pid = max(role_pids, key=_rss_of)
                        out_path = self.evidence_dir / f"sample-{tag}-{role}.txt"
                        try:
                            p = subprocess.Popen(
                                [
                                    "/usr/bin/sample",
                                    str(target_pid),
                                    "3",
                                    "1",
                                    "-mayDie",
                                    "-file",
                                    str(out_path),
                                ],
                                stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE,
                                text=True,
                            )
                            sample_procs.append((role, out_path, p))
                        except Exception as exc:
                            _log(f"sample spawn failed ({tag}/{role}): {exc!r}")

            wheel_thread = None
            wheel_stop = threading.Event()
            wheel_info: dict[str, Any] = {}
            if ev == "wheel_start" and self._wheel_sender is not None:
                center = body.get("center") or {"x": 600, "y": 400}
                dur_s = float(body.get("duration_ms") or 3000) / 1000.0

                def _run_wheel() -> None:
                    try:
                        wheel_info.update(
                            self._wheel_sender.scroll_loop(
                                x=float(center["x"]),
                                y=float(center["y"]),
                                duration_s=dur_s,
                                stop_evt=wheel_stop,
                            )
                        )
                    except Exception as exc:
                        wheel_info["error"] = repr(exc)

                wheel_thread = threading.Thread(target=_run_wheel, daemon=True)
                wheel_thread.start()

            with self._active_lock:
                self._active_scroll[tag] = {
                    "t0": t0,
                    "pids": pids,
                    "snap0": snap0,
                    "sample_procs": sample_procs,
                    "wheel_thread": wheel_thread,
                    "wheel_stop": wheel_stop,
                    "wheel_info": wheel_info,
                }
            return {"started": True, "pids": pids}

        if ev in ("scroll_end", "wheel_end"):
            with self._active_lock:
                rec = self._active_scroll.pop(tag, None)
            if not rec:
                return {"error": "missing_start_marker"}
            if rec["wheel_thread"] is not None:
                rec["wheel_stop"].set()
                rec["wheel_thread"].join(timeout=5.0)
            t1 = time.monotonic()
            pids_now = self.get_tracked_pids()
            merged_pids = {
                role: sorted(set(rec["pids"].get(role, [])) | set(pids_now.get(role, [])))
                for role in set(rec["pids"]) | set(pids_now)
            }
            snap1 = _snapshot_cpu_rss(merged_pids)
            cpu_diff = _diff_cpu_rss(rec["snap0"], snap1, t1 - rec["t0"])
            samples: dict[str, Any] = {}
            for role, out_path, proc in rec["sample_procs"]:
                try:
                    _, err = proc.communicate(timeout=15.0)
                    samples[role] = {
                        "rc": proc.returncode,
                        "file": out_path.name,
                        "stderr_tail": (err or "").strip()[-200:],
                        "summary": _summarize_sample_file(out_path) if proc.returncode == 0 else None,
                    }
                except Exception as exc:
                    proc.kill()
                    samples[role] = {"error": repr(exc)}
            return {
                "cpu_rss": cpu_diff,
                **({"wheel": rec["wheel_info"]} if rec["wheel_info"] else {}),
                **({"samples": samples} if samples else {}),
            }
        return {"ignored": True}

    def run_cmd(self, action: str, *, timeout: float = 90.0, **kwargs: Any) -> dict[str, Any]:
        cid = uuid.uuid4().hex[:12]
        ev = threading.Event()
        with self._res_lock:
            self._res_events[cid] = ev
        self._cmd_q.put({"id": cid, "action": action, **kwargs})
        if not ev.wait(timeout=timeout):
            raise TraceError(f"webview_command_timeout:{action}")
        with self._res_lock:
            self._res_events.pop(cid, None)
            res = self._res_data.pop(cid, {})
        if not res.get("ok"):
            raise TraceError(f"webview_command_failed:{action}:{res.get('error')}")
        return res.get("result") or {}

    def close(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
        if self._thread is not None:
            self._thread.join(timeout=3.0)
            self._thread = None


def _resolve_hydrated_python(home: Path) -> Path:
    pointer_path = (
        home / "Library" / "Application Support" / "bot.avibe.desktop" / "current-runtime.json"
    )
    if not pointer_path.is_file():
        raise TraceError(f"missing_current_runtime_pointer:{pointer_path}")
    pointer = json.loads(pointer_path.read_text(encoding="utf-8"))
    return Path(str(pointer["python"]))


def _patch_src_tree_for_probe(
    *,
    src_root: Path,
    probe_port: int,
    ui_ref: str,
) -> dict[str, Any]:
    """Inject `/__perf_probe.js` into `<src_root>/ui/dist/index.html` and add an outermost
    same-origin `/__perf_probe_api/*` proxy middleware to `<src_root>/vibe/ui_server.py`.

    Leaves `trees.noindex` and signed `Avibe.app` 100% untouched!
    """
    ui_server_path = src_root / "vibe" / "ui_server.py"
    ui_dist = src_root / "ui" / "dist"
    if not ui_server_path.is_file():
        raise TraceError(f"missing_src_ui_server:{ui_server_path}")
    if not (ui_dist / "index.html").is_file():
        raise TraceError(f"missing_src_ui_dist:{ui_dist}")

    src = ui_server_path.read_text(encoding="utf-8")
    marker = "# __AVIBE_PERF_PROBE_PROXY__"
    if marker in src:
        src = src[: src.index(marker)]
    snippet = f"""
{marker}
@app.middleware("http")
async def _avibe_perf_probe_proxy_mw(starlette_request, call_next):
    path = starlette_request.url.path
    if path.startswith("/__perf_probe_api/"):
        import urllib.request as _ur
        from starlette.responses import Response as _StarletteResp
        sub = path[len("/__perf_probe_api"):]
        if starlette_request.url.query:
            sub += "?" + starlette_request.url.query
        target = "http://127.0.0.1:{probe_port}" + sub
        body_bytes = await starlette_request.body() if starlette_request.method == "POST" else None
        def _fwd():
            req = _ur.Request(
                target,
                data=body_bytes,
                method=starlette_request.method,
                headers={{"Content-Type": "application/json"}} if body_bytes is not None else {{}},
            )
            opener = _ur.build_opener(_ur.ProxyHandler({{}}))
            with opener.open(req, timeout=30) as resp:
                return resp.status, resp.read(), resp.headers.get("Content-Type", "application/json")
        st, data, ct = await asyncio.to_thread(_fwd)
        return _StarletteResp(content=data, status_code=st, media_type=ct, headers={{"Cache-Control": "no-store"}})
    return await call_next(starlette_request)
"""
    ui_server_path.write_text(src + snippet, encoding="utf-8")

    for br in (ui_dist / "index.html.br", ui_dist / "index.html.gz"):
        if br.exists():
            br.unlink()

    (ui_dist / "__perf_probe.js").write_text(_build_probe_js("/__perf_probe_api"), encoding="utf-8")

    index_path = ui_dist / "index.html"
    html = index_path.read_text(encoding="utf-8")
    tag = f'<script src="/__perf_probe.js?ref={ui_ref[:10]}"></script>'
    if "__perf_probe.js" not in html:
        if "<head>" in html:
            html = html.replace("<head>", f"<head>\n    {tag}", 1)
        elif "</head>" in html:
            html = html.replace("</head>", f"    {tag}\n  </head>", 1)
        else:
            html = tag + "\n" + html
        index_path.write_text(html, encoding="utf-8")

    return {
        "src_root": str(src_root),
        "ui_dist": str(ui_dist),
        "ui_ref": ui_ref,
    }


def _unmanaged_service_env(desktop_env: dict[str, str], src_root: Path) -> dict[str, str]:
    env = {
        k: v
        for k, v in desktop_env.items()
        if not k.startswith("AVIBE_DESKTOP_")
    }
    env["PYTHONPATH"] = str(src_root)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["AVIBE_PORT"] = str(PORT)
    env["AVIBE_ALLOW_DEV_STATE_MIGRATION"] = "1"
    return env


def _start_unmanaged_service(
    *,
    python_bin: Path,
    src_root: Path,
    desktop_env: dict[str, str],
    api: LoopbackApiClient,
) -> None:
    env = _unmanaged_service_env(desktop_env, src_root)
    cp = subprocess.run(
        [str(python_bin), "-B", "-m", "vibe", "start", "--no-open-browser"],
        cwd=src_root,
        env=env,
        capture_output=True,
        text=True,
        timeout=90,
        check=False,
    )
    if cp.returncode != 0:
        raise TraceError(
            f"unmanaged_vibe_start_failed rc={cp.returncode} out={cp.stdout[-300:]} err={cp.stderr[-300:]}"
        )

    deadline = time.monotonic() + 60.0
    while time.monotonic() < deadline:
        try:
            st, body = api.get_raw("/ready", timeout=2.0)
            if (
                st == 200
                and body.get("product") == "avibe"
                and body.get("ready") is True
                and "desktop_runtime_id" not in body
            ):
                break
        except Exception:
            pass
        time.sleep(0.3)
    else:
        raise TraceError("unmanaged_vibe_ready_timeout")

    # Verify served HTML + same-origin proxy BEFORE launching Avibe.app!
    # Allow brief warm-up right after /ready while ui_server finishes first-request imports.
    root_html = ""
    ping: dict[str, Any] = {}
    verify_deadline = time.monotonic() + 30.0
    last_exc: Exception | None = None
    while time.monotonic() < verify_deadline:
        try:
            with api.opener.open(f"http://127.0.0.1:{PORT}/", timeout=15) as r:
                root_html = r.read().decode("utf-8", errors="replace")
            with api.opener.open(f"http://127.0.0.1:{PORT}/__perf_probe_api/ping", timeout=15) as r:
                ping = json.loads(r.read().decode("utf-8"))
            break
        except Exception as exc:
            last_exc = exc
            time.sleep(0.5)
    else:
        raise TraceError(f"unmanaged_verify_failed:{last_exc!r}")
    if "__perf_probe.js" not in root_html:
        raise TraceError(f"served_index_missing_probe len={len(root_html)}")
    if not ping.get("ok"):
        raise TraceError(f"same_origin_probe_proxy_failed:{ping}")
    _log(f"Unmanaged vibe ready at {src_root} (has_probe=True, proxy_ping=ok)")


def _stop_unmanaged_service(
    *,
    python_bin: Path,
    src_root: Path,
    desktop_env: dict[str, str],
    avibe_home: Path,
) -> None:
    env = _unmanaged_service_env(desktop_env, src_root)
    subprocess.run(
        [str(python_bin), "-B", "-m", "vibe", "stop"],
        cwd=src_root,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    # Ensure vibe.pid and vibe-ui.pid are gone cleanly.
    for pname in ("vibe.pid", "vibe-ui.pid"):
        pfile = avibe_home / "runtime" / pname
        if pfile.is_file():
            try:
                pid = int(pfile.read_text(encoding="utf-8").strip().splitlines()[0])
                os.kill(pid, signal.SIGTERM)
            except Exception:
                pass
    time.sleep(0.8)


def main() -> int:
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    EVIDENCE_DIR.mkdir(parents=True, exist_ok=True)
    tmp = Path(os.environ.get("RUNNER_TEMP", "/tmp")) / "wkwebview-archived-trace"
    shutil.rmtree(tmp, ignore_errors=True)
    case_root, dl_dir = tmp / "case", tmp / "dl"
    case_root.mkdir(parents=True, exist_ok=True)
    dl_dir.mkdir(parents=True, exist_ok=True)

    plan = gate.plan_self_update(PREV_TAG, APP_TAG)
    app_spec = plan["target"]
    home, avibe_home, desktop_env = gate._prepare_env(case_root, seed_workbench=False)
    _seed_isolated_avault_machine_key(avibe_home)
    desktop_env["AVIBE_PORT"] = str(PORT)

    from config.v2_config import V2Config
    from core.services.settings import default_config

    cfg_path = avibe_home / "config" / "config.json"
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    prev_avibe_home = os.environ.get("AVIBE_HOME")
    os.environ["AVIBE_HOME"] = str(avibe_home)
    try:
        cfg = default_config()
        cfg.setup_completed = True
        cfg.platforms.enabled = []
        cfg.platforms.primary = "avibe"
        cfg.ui.setup_host = "127.0.0.1"
        cfg.ui.setup_port = PORT
        cfg.save(cfg_path)
        V2Config.load(cfg_path, recover=False)
    finally:
        if prev_avibe_home is None:
            os.environ.pop("AVIBE_HOME", None)
        else:
            os.environ["AVIBE_HOME"] = prev_avibe_home

    intel_smoke.PORT = PORT
    rc8.PORT = PORT
    gate.PORT = PORT

    owned_pids: set[int] = set()
    app_ref = gate._extract_signed_app(app_spec, dl_dir, case_root / "Applications", token=token)
    if APP_SHA256 and app_ref["dmg_sha256"] != APP_SHA256:
        raise TraceError(f"dmg_sha256_mismatch got={app_ref['dmg_sha256']} exp={APP_SHA256}")

    api = LoopbackApiClient(PORT)
    report: dict[str, Any] = {
        "schema_version": 1,
        "ok": False,
        "app_tag": APP_TAG,
        "app_pkg_version": app_spec.package_version,
        "app_dmg_sha256": app_ref["dmg_sha256"],
        "ui_ref": UI_REF,
        "config": {
            "archived_count": ARCHIVED_COUNT,
            "inbox_count": INBOX_COUNT,
        },
        "error": None,
    }
    ctrl: ProbeControllerServer | None = None
    relaunch_proc: subprocess.Popen[bytes] | None = None

    try:
        # ---------------- PHASE 1: Hydrate runtime + create 5 projects & 3 bots ----------------
        _log(f"Phase 1: Launching signed {APP_TAG} ({app_spec.package_version}) to hydrate...")
        proc1 = gate._launch_and_hydrate(app_ref, desktop_env, case_root, owned_pids, "_hydrate")
        gate._wait_ipc_dependencies(partial(gate._local_request, ipc_setup=True))

        # Ensure `main` partner exists and topics are enabled.
        api.call("GET", "/api/sessions/main")
        try:
            api.call("PUT", "/api/settings/experimental/topic-list", {"enabled": True})
        except TraceError as exc:
            if "_404:" not in str(exc) and "_405:" not in str(exc):
                raise

        for b_def in (
            {"display_name": "产品伙伴", "handle": "product", "role": "Product design"},
            {"display_name": "管家", "handle": "steward", "role": "Gatekeeper"},
        ):
            try:
                api.call("POST", "/api/bots", b_def)
            except TraceError as exc:
                _log(f"POST /api/bots ({b_def['handle']}) note: {exc}")

        bots_raw = (api.call("GET", "/api/bots").get("bots") or [])
        bots: list[dict[str, str]] = []
        for b in bots_raw:
            handle = b.get("handle")
            sid = b.get("session_id")
            if handle and sid:
                bots.append(
                    {
                        "handle": str(handle),
                        "session_id": str(sid),
                        "display_name": str(b.get("display_name") or handle),
                    }
                )
        if not bots:
            raise TraceError(f"no_bots_found:{bots_raw}")

        projects: list[dict[str, str]] = []
        for pname in ("Alpha Core", "Beta Mobile", "Gamma Cloud", "Delta Vault", "Epsilon Docs"):
            pdir = case_root / "projects" / pname.lower().replace(" ", "-")
            pdir.mkdir(parents=True, exist_ok=True)
            presp = api.call(
                "POST",
                "/api/projects",
                {"folder_path": str(pdir), "display_name": pname},
            )
            pid = str(presp["id"])
            projects.append(
                {
                    "id": pid,
                    "scope_id": f"avibe::project::{pid}",
                    "display_name": pname,
                    "workdir": str(pdir),
                }
            )

        _log(f"Phase 1 done: {len(projects)} projects, {len(bots)} bots. Stopping Avibe.app cleanly...")
        _stop_app_and_runtime(case_root, proc1.pid, owned_pids)
        owned_pids.clear()

        # ---------------- PHASE 2: Seed 400 archived + 200 active inbox rows ----------------
        db_path = avibe_home / "state" / "vibe.sqlite"
        seed_info = _seed_sqlite_sessions(
            db_path=db_path,
            projects=projects,
            bots=bots,
            archived_count=ARCHIVED_COUNT,
            inbox_count=INBOX_COUNT,
        )
        report["seed"] = seed_info
        _log(f"Phase 2 done: seeded {seed_info}")

        # ---------------- PHASE 3: Swap ui/dist + start ProbeControllerServer ----------------
        sample_tags = {
            "archived_light_baseline",
            "archived_light_fixed_backdrop",
            "archived_dark_baseline",
            "archived_dark_fixed_backdrop",
            "inbox_light_baseline",
            "inbox_light_fixed_backdrop",
            "inbox_dark_baseline",
            "inbox_dark_fixed_backdrop",
            "cand_archived_light_baseline",
            "cand_archived_dark_baseline",
            "cand_inbox_light_baseline",
            "cand_inbox_dark_baseline",
        }
        pre_webkit = _list_webkit_pids()
        relaunch_pid_holder: dict[str, int | None] = {"app": None}

        def _get_tracked_pids() -> dict[str, list[int]]:
            cur_wk = _list_webkit_pids()
            out: dict[str, list[int]] = {
                "webcontent": cur_wk["webcontent"],
                "gpu": cur_wk["gpu"],
                "networking": cur_wk["networking"],
                "app": [relaunch_pid_holder["app"]] if relaunch_pid_holder["app"] else [],
            }
            # Also track runtime service + ui
            cp = subprocess.run(
                ["/bin/ps", "-axo", "pid=,command="],
                capture_output=True,
                text=True,
                check=False,
            )
            root_s = str(case_root)
            ui_pids, svc_pids = [], []
            for ln in cp.stdout.splitlines():
                parts = ln.strip().split(None, 1)
                if len(parts) < 2 or root_s not in parts[1]:
                    continue
                try:
                    pid = int(parts[0])
                except ValueError:
                    continue
                if "vibe.ui_server" in parts[1]:
                    ui_pids.append(pid)
                elif "service_main" in parts[1]:
                    svc_pids.append(pid)
            out["vibe_ui"] = ui_pids
            out["vibe_service"] = svc_pids
            return out

        ctrl = ProbeControllerServer(
            evidence_dir=EVIDENCE_DIR,
            sample_tags=sample_tags,
            get_tracked_pids=_get_tracked_pids,
        )
        probe_port = ctrl.start()
        hydrated_python = _resolve_hydrated_python(home)
        active_src_root: Path | None = UI_SRC_DIR
        swap_info = _patch_src_tree_for_probe(
            src_root=UI_SRC_DIR,
            probe_port=probe_port,
            ui_ref=UI_REF,
        )
        report["ui_swap"] = {**swap_info, "runtime_python": str(hydrated_python)}
        _log(f"Phase 3: Starting unmanaged baseline vibe from {UI_SRC_DIR} (probe port={probe_port})...")
        _start_unmanaged_service(
            python_bin=hydrated_python,
            src_root=UI_SRC_DIR,
            desktop_env=desktop_env,
            api=api,
        )

        # ---------------- PHASE 4: Launch unmodified signed Avibe.app (adopts unmanaged service) ----------------
        subprocess.run(["/usr/bin/pkill", "-x", "Safari"], capture_output=True, check=False)
        _log(f"Phase 4: Launching unmodified signed Avibe.app to adopt baseline {UI_REF}...")
        relaunch_proc = subprocess.Popen(
            [str(app_ref["binary"])],
            cwd=case_root,
            env=desktop_env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        relaunch_pid_holder["app"] = relaunch_proc.pid
        owned_pids.add(relaunch_proc.pid)

        # Sanity-check backend sees our 400 archived & 200 inbox sessions
        arch_check = api.call("GET", "/api/archived-chats?limit=30")
        inbox_check = api.call("GET", "/api/inbox?limit=100")
        report["api_check"] = {
            "archived_total": arch_check.get("total"),
            "archived_page1_rows": len(arch_check.get("rows") or []),
            "archived_has_next": bool(arch_check.get("next")),
            "inbox_page1_rows": len(inbox_check.get("sessions") or []),
            "inbox_has_next": bool(inbox_check.get("next_cursor")),
        }
        _log(f"Backend API check: {report['api_check']}")
        if int(arch_check.get("total") or 0) < ARCHIVED_COUNT:
            raise TraceError(f"archived_total_too_low:{report['api_check']}")

        _log("Waiting for real Avibe.app WKWebView probe to connect...")
        if not ctrl.ready_event.wait(timeout=60.0):
            raise TraceError("wkwebview_probe_never_connected")
        # Foreground & show Avibe.app main window AFTER its WKWebView connects.
        subprocess.run(
            [
                "/usr/bin/osascript",
                "-e", 'tell application id "bot.avibe.desktop" to reopen',
                "-e", 'tell application id "bot.avibe.desktop" to activate',
            ],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        time.sleep(1.5)
        report["webview_ready"] = ctrl.ready_payload
        report["tracked_pids"] = _get_tracked_pids()
        _log(
            f"WKWebView connected! ua={ctrl.ready_payload.get('ua', '')[:90]} "
            f"viewport={ctrl.ready_payload.get('page', {}).get('viewport')} "
            f"visibility={ctrl.ready_payload.get('page', {}).get('visibility')} "
            f"pids={report['tracked_pids']}"
        )

        # ---- 1. Open /archived (Light) + check double-fetch + 30-row control scroll ----
        ctrl.run_cmd("set_theme", theme="light")
        open_res = ctrl.run_cmd("open_archived")
        report["archived_open"] = open_res
        _log(
            f"/archived open: first_row={open_res['open_to_first_row_ms']}ms "
            f"settled={open_res['open_to_settled_ms']}ms "
            f"fetches={open_res['archived_fetch_count']} "
            f"rows={open_res['page']['archived_rows']}"
        )

        ctrl_30 = ctrl.run_cmd(
            "scroll_raf", duration_ms=3000, step_px=48, tag="archived_light_30rows_control"
        )
        report["archived_30rows_control"] = ctrl_30
        _log(
            f"/archived 30-row control (Light): fps={ctrl_30.get('fps')} "
            f"p95={ctrl_30.get('dt_p95_ms')}ms max={ctrl_30.get('dt_max_ms')}ms "
            f"wc_cpu={ctrl_30.get('host_metrics', {}).get('cpu_rss', {}).get('webcontent', {}).get('cpu_pct')}%"
        )

        # ---- 2. Load ALL 400 archived rows ----
        load_400 = ctrl.run_cmd("load_all_archived", target=ARCHIVED_COUNT, timeout=180.0)
        report["archived_load_400"] = load_400
        _log(
            f"/archived loaded: rows={load_400['page']['archived_rows']} "
            f"dom={load_400['page']['dom_nodes']} svg={load_400['page']['svg_nodes']} "
            f"scrollH={load_400['page']['doc_scroll_height']}px "
            f"cardH={load_400['page']['card_style'].get('height_px')}px"
        )

        # ---- 3. /archived 400-row 4-arm ablation matrix (Light & Dark) ----
        archived_matrix: dict[str, Any] = {}
        arms = (
            "baseline",
            "fixed_backdrop",
            "no_giant_card_clip_shadow",
            "backdrop_plus_cv_noshadow",
        )
        for theme in ("light", "dark"):
            ctrl.run_cmd("set_theme", theme=theme)
            theme_res: dict[str, Any] = {}
            for arm in arms:
                tag = f"archived_{theme}_{arm}"
                abl_meta = ctrl.run_cmd("apply_ablation", mode=arm)
                raf_res = ctrl.run_cmd("scroll_raf", duration_ms=3500, step_px=48, tag=tag)
                fast_res = ctrl.run_cmd(
                    "scroll_raf", duration_ms=3500, step_px=160, tag=f"{tag}_fast"
                )
                theme_res[arm] = {
                    "page": abl_meta["page"],
                    "raf": raf_res,
                    "raf_fast": fast_res,
                }
                wc_cpu = (
                    raf_res.get("host_metrics", {})
                    .get("cpu_rss", {})
                    .get("webcontent", {})
                    .get("cpu_pct")
                )
                gpu_cpu = (
                    raf_res.get("host_metrics", {})
                    .get("cpu_rss", {})
                    .get("gpu", {})
                    .get("cpu_pct")
                )
                fwc_cpu = (
                    fast_res.get("host_metrics", {})
                    .get("cpu_rss", {})
                    .get("webcontent", {})
                    .get("cpu_pct")
                )
                _log(
                    f"[archived {theme} {arm}] smooth(48px): fps={raf_res.get('fps')} "
                    f"p50={raf_res.get('dt_p50_ms')}ms p95={raf_res.get('dt_p95_ms')}ms "
                    f"max={raf_res.get('dt_max_ms')}ms (>20={raf_res.get('gt_20ms')},>33={raf_res.get('gt_33ms')}) "
                    f"WC={wc_cpu}% GPU={gpu_cpu}% | "
                    f"fast(160px): fps={fast_res.get('fps')} p95={fast_res.get('dt_p95_ms')}ms "
                    f"max={fast_res.get('dt_max_ms')}ms (>33={fast_res.get('gt_33ms')}) WC={fwc_cpu}%"
                )
            archived_matrix[theme] = theme_res
        ctrl.run_cmd("apply_ablation", mode="baseline")
        report["archived_400_matrix"] = archived_matrix

        # ---- 4. Second long page: /inbox 「全部」 (200 rows, Light & Dark) ----
        ctrl.run_cmd("set_theme", theme="light")
        inbox_open = ctrl.run_cmd("open_inbox_all", target=INBOX_COUNT, timeout=180.0)
        report["inbox_open_all"] = inbox_open
        _log(
            f"/inbox all loaded: rows={inbox_open['page']['inbox_rows']} "
            f"dom={inbox_open['page']['dom_nodes']} svg={inbox_open['page']['svg_nodes']} "
            f"scrollH={inbox_open['page']['doc_scroll_height']}px"
        )

        inbox_matrix: dict[str, Any] = {}
        inbox_arms = ("baseline", "fixed_backdrop", "no_giant_card_clip_shadow")
        for theme in ("light", "dark"):
            ctrl.run_cmd("set_theme", theme=theme)
            theme_res = {}
            for arm in inbox_arms:
                tag = f"inbox_{theme}_{arm}"
                abl_meta = ctrl.run_cmd("apply_ablation", mode=arm)
                raf_res = ctrl.run_cmd("scroll_raf", duration_ms=3500, step_px=48, tag=tag)
                fast_res = ctrl.run_cmd(
                    "scroll_raf", duration_ms=3500, step_px=160, tag=f"{tag}_fast"
                )
                theme_res[arm] = {
                    "page": abl_meta["page"],
                    "raf": raf_res,
                    "raf_fast": fast_res,
                }
                wc_cpu = (
                    raf_res.get("host_metrics", {})
                    .get("cpu_rss", {})
                    .get("webcontent", {})
                    .get("cpu_pct")
                )
                gpu_cpu = (
                    raf_res.get("host_metrics", {})
                    .get("cpu_rss", {})
                    .get("gpu", {})
                    .get("cpu_pct")
                )
                fwc_cpu = (
                    fast_res.get("host_metrics", {})
                    .get("cpu_rss", {})
                    .get("webcontent", {})
                    .get("cpu_pct")
                )
                _log(
                    f"[inbox {theme} {arm}] smooth(48px): fps={raf_res.get('fps')} "
                    f"p50={raf_res.get('dt_p50_ms')}ms p95={raf_res.get('dt_p95_ms')}ms "
                    f"max={raf_res.get('dt_max_ms')}ms (>20={raf_res.get('gt_20ms')},>33={raf_res.get('gt_33ms')}) "
                    f"WC={wc_cpu}% GPU={gpu_cpu}% | "
                    f"fast(160px): fps={fast_res.get('fps')} p95={fast_res.get('dt_p95_ms')}ms "
                    f"max={fast_res.get('dt_max_ms')}ms (>33={fast_res.get('gt_33ms')}) WC={fwc_cpu}%"
                )
            inbox_matrix[theme] = theme_res
        ctrl.run_cmd("apply_ablation", mode="baseline")
        report["inbox_200_matrix"] = inbox_matrix

        try:
            ctrl.run_cmd("done", timeout=10.0)
        except Exception:
            pass

        # ---------------- PHASE 5 (OPTIONAL): Same-VM Candidate UI+Backend (e.g. PR #6949) ----------------
        if CANDIDATE_UI_SRC_DIR is not None and CANDIDATE_UI_SRC_DIR.is_dir():
            _log(
                f"Phase 5: Stopping Avibe.app & baseline service to switch to candidate {CANDIDATE_UI_REF}..."
            )
            _stop_app_and_runtime(case_root, relaunch_proc.pid, owned_pids)
            _stop_unmanaged_service(
                python_bin=hydrated_python,
                src_root=UI_SRC_DIR,
                desktop_env=desktop_env,
                avibe_home=avibe_home,
            )
            owned_pids.clear()
            relaunch_proc = None
            relaunch_pid_holder["app"] = None
            ctrl.ready_event.clear()
            ctrl.ready_payload = {}
            with ctrl._owner_lock:
                ctrl.owner_probe_id = None

            cand_swap = _patch_src_tree_for_probe(
                src_root=CANDIDATE_UI_SRC_DIR,
                probe_port=probe_port,
                ui_ref=CANDIDATE_UI_REF or "candidate",
            )
            active_src_root = CANDIDATE_UI_SRC_DIR
            _log(f"Phase 5: Starting unmanaged candidate vibe from {CANDIDATE_UI_SRC_DIR}...")
            _start_unmanaged_service(
                python_bin=hydrated_python,
                src_root=CANDIDATE_UI_SRC_DIR,
                desktop_env=desktop_env,
                api=api,
            )
            _log(f"Phase 5: Relaunching unmodified signed Avibe.app to adopt candidate {CANDIDATE_UI_REF}...")
            subprocess.run(["/usr/bin/pkill", "-x", "Safari"], capture_output=True, check=False)
            relaunch_proc = subprocess.Popen(
                [str(app_ref["binary"])],
                cwd=case_root,
                env=desktop_env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            relaunch_pid_holder["app"] = relaunch_proc.pid
            owned_pids.add(relaunch_proc.pid)

            if not ctrl.ready_event.wait(timeout=60.0):
                raise TraceError("candidate_wkwebview_probe_never_connected")
            subprocess.run(
                [
                    "/usr/bin/osascript",
                    "-e", 'tell application id "bot.avibe.desktop" to reopen',
                    "-e", 'tell application id "bot.avibe.desktop" to activate',
                ],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
            time.sleep(1.5)

            ctrl.run_cmd("set_theme", theme="light")
            cand_open = ctrl.run_cmd("open_archived")
            _log(
                f"[candidate] /archived open: first_row={cand_open['open_to_first_row_ms']}ms "
                f"settled={cand_open['open_to_settled_ms']}ms "
                f"fetches={cand_open['archived_fetch_count']} "
                f"loaded={cand_open['page']['archived_rows']} "
                f"mounted={cand_open['page']['archived_rows_mounted']}"
            )
            cand_load_400 = ctrl.run_cmd("load_all_archived", target=ARCHIVED_COUNT, timeout=180.0)
            _log(
                f"[candidate] /archived loaded: loaded={cand_load_400['page']['archived_rows']} "
                f"mounted={cand_load_400['page']['archived_rows_mounted']} "
                f"dom={cand_load_400['page']['dom_nodes']} svg={cand_load_400['page']['svg_nodes']} "
                f"scrollH={cand_load_400['page']['doc_scroll_height']}px"
            )

            cand_matrix: dict[str, Any] = {}
            cand_arms = ("baseline", "fixed_backdrop", "fixed_backdrop_noshadow")
            for theme in ("light", "dark"):
                ctrl.run_cmd("set_theme", theme=theme)
                theme_res = {}
                for arm in cand_arms:
                    tag = f"cand_archived_{theme}_{arm}"
                    abl_meta = ctrl.run_cmd("apply_ablation", mode=arm)
                    raf_res = ctrl.run_cmd("scroll_raf", duration_ms=3500, step_px=48, tag=tag)
                    fast_res = ctrl.run_cmd(
                        "scroll_raf", duration_ms=3500, step_px=160, tag=f"{tag}_fast"
                    )
                    theme_res[arm] = {
                        "page": abl_meta["page"],
                        "raf": raf_res,
                        "raf_fast": fast_res,
                    }
                    wc_cpu = (
                        raf_res.get("host_metrics", {})
                        .get("cpu_rss", {})
                        .get("webcontent", {})
                        .get("cpu_pct")
                    )
                    gpu_cpu = (
                        raf_res.get("host_metrics", {})
                        .get("cpu_rss", {})
                        .get("gpu", {})
                        .get("cpu_pct")
                    )
                    fwc_cpu = (
                        fast_res.get("host_metrics", {})
                        .get("cpu_rss", {})
                        .get("webcontent", {})
                        .get("cpu_pct")
                    )
                    _log(
                        f"[candidate archived {theme} {arm}] smooth(48px): fps={raf_res.get('fps')} "
                        f"p50={raf_res.get('dt_p50_ms')}ms p95={raf_res.get('dt_p95_ms')}ms "
                        f"max={raf_res.get('dt_max_ms')}ms (>20={raf_res.get('gt_20ms')},>33={raf_res.get('gt_33ms')}) "
                        f"WC={wc_cpu}% GPU={gpu_cpu}% | "
                        f"fast(160px): fps={fast_res.get('fps')} p95={fast_res.get('dt_p95_ms')}ms "
                        f"max={fast_res.get('dt_max_ms')}ms (>33={fast_res.get('gt_33ms')}) WC={fwc_cpu}%"
                    )
                cand_matrix[theme] = theme_res
            ctrl.run_cmd("apply_ablation", mode="baseline")

            # Also trace candidate /inbox 「全部」 (200 rows, Light & Dark) for symmetric A/B proof!
            ctrl.run_cmd("set_theme", theme="light")
            cand_inbox_open = ctrl.run_cmd("open_inbox_all", target=INBOX_COUNT, timeout=180.0)
            _log(
                f"[candidate] /inbox all loaded: rows={cand_inbox_open['page']['inbox_rows']} "
                f"dom={cand_inbox_open['page']['dom_nodes']} svg={cand_inbox_open['page']['svg_nodes']} "
                f"scrollH={cand_inbox_open['page']['doc_scroll_height']}px"
            )
            cand_inbox_matrix: dict[str, Any] = {}
            for theme in ("light", "dark"):
                ctrl.run_cmd("set_theme", theme=theme)
                theme_res = {}
                for arm in ("baseline", "no_giant_card_clip_shadow"):
                    tag = f"cand_inbox_{theme}_{arm}"
                    abl_meta = ctrl.run_cmd("apply_ablation", mode=arm)
                    raf_res = ctrl.run_cmd("scroll_raf", duration_ms=3500, step_px=48, tag=tag)
                    fast_res = ctrl.run_cmd(
                        "scroll_raf", duration_ms=3500, step_px=160, tag=f"{tag}_fast"
                    )
                    theme_res[arm] = {
                        "page": abl_meta["page"],
                        "raf": raf_res,
                        "raf_fast": fast_res,
                    }
                    wc_cpu = (
                        raf_res.get("host_metrics", {})
                        .get("cpu_rss", {})
                        .get("webcontent", {})
                        .get("cpu_pct")
                    )
                    gpu_cpu = (
                        raf_res.get("host_metrics", {})
                        .get("cpu_rss", {})
                        .get("gpu", {})
                        .get("cpu_pct")
                    )
                    fwc_cpu = (
                        fast_res.get("host_metrics", {})
                        .get("cpu_rss", {})
                        .get("webcontent", {})
                        .get("cpu_pct")
                    )
                    _log(
                        f"[candidate inbox {theme} {arm}] smooth(48px): fps={raf_res.get('fps')} "
                        f"p50={raf_res.get('dt_p50_ms')}ms p95={raf_res.get('dt_p95_ms')}ms "
                        f"max={raf_res.get('dt_max_ms')}ms (>20={raf_res.get('gt_20ms')},>33={raf_res.get('gt_33ms')}) "
                        f"WC={wc_cpu}% GPU={gpu_cpu}% | "
                        f"fast(160px): fps={fast_res.get('fps')} p95={fast_res.get('dt_p95_ms')}ms "
                        f"max={fast_res.get('dt_max_ms')}ms (>33={fast_res.get('gt_33ms')}) WC={fwc_cpu}%"
                    )
                cand_inbox_matrix[theme] = theme_res
            ctrl.run_cmd("apply_ablation", mode="baseline")

            report["candidate"] = {
                "ui_ref": CANDIDATE_UI_REF,
                "ui_swap": cand_swap,
                "webview_ready": ctrl.ready_payload,
                "tracked_pids": _get_tracked_pids(),
                "archived_open": cand_open,
                "archived_load_400": cand_load_400,
                "archived_400_matrix": cand_matrix,
                "inbox_open_all": cand_inbox_open,
                "inbox_200_matrix": cand_inbox_matrix,
            }
            try:
                ctrl.run_cmd("done", timeout=10.0)
            except Exception:
                pass

        report["ok"] = True
        return 0
    except Exception as exc:
        report["error"] = f"{type(exc).__name__}: {exc}"
        report["traceback"] = traceback.format_exc()
        _log(f"TRACE FAILED: {report['error']}\n{report['traceback']}")
        return 1
    finally:
        if ctrl is not None:
            ctrl.close()
        # Capture desktop bootstrap + ui logs for diagnostics before stopping/cleaning.
        for log_name, src_p in (
            ("tail-bootstrap.log", home / "Library" / "Logs" / "bot.avibe.desktop" / "bootstrap.log"),
            ("tail-vibe_remote.log", avibe_home / "logs" / "vibe_remote.log"),
        ):
            if src_p.is_file():
                try:
                    data = src_p.read_bytes()[-40000:]
                    (EVIDENCE_DIR / log_name).write_bytes(data)
                except OSError:
                    pass
        _stop_app_and_runtime(
            case_root,
            relaunch_proc.pid if relaunch_proc is not None else None,
            owned_pids,
        )
        try:
            _py = _resolve_hydrated_python(home)
            for _sr in (CANDIDATE_UI_SRC_DIR, UI_SRC_DIR):
                if _sr is not None and _sr.is_dir():
                    _stop_unmanaged_service(
                        python_bin=_py,
                        src_root=_sr,
                        desktop_env=desktop_env,
                        avibe_home=avibe_home,
                    )
        except Exception:
            pass
        out_file = EVIDENCE_DIR / "trace-result.json"
        out_file.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
        _log(f"Wrote {out_file} (ok={report['ok']})")


if __name__ == "__main__":
    raise SystemExit(main())
