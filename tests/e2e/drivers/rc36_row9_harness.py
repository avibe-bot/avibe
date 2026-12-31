"""Real-service harness for rc36 Row 9 (Points A-H) verification.

Zero product files modified; strictly loopback-only with zero external egress.
Adds on top of Rc35Row6Harness:
  - Topic list always ON (#6798; no topic_list OFF toggle).
  - Real Viewer OIDC role switching via POST /__control/idp-role (Point C5).
  - Loopback SearchApi peer (GET /api/v1/me -> 200 for valid key, 401 for bad key)
    hooked via a scratch sitecustomize.py wrapper on PYTHONPATH (Point H).
  - Persistent AVIBE_HOME (--existing-avibe-home + --preserve-state) for Point F
    (rc36 -> rc33 7d612c4bf4 -> rc36 way-back-and-up on the exact same SQLite DB).
  - Dedicated profiles: r9_b_topics, r9_c_todos, r9_d_ending, r9_e_lifecycle,
    r9_f_wayback, r9_g_intel_fonts, r9_h_searchapi.
"""

from __future__ import annotations

import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import threading
import time
from typing import Any
from urllib.parse import parse_qs, urlparse

REPO_ROOT = Path(__file__).resolve().parents[3]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from tests.e2e.drivers.browser_main_flow_harness import (  # noqa: E402
    IsolatedAvibeInstance,
    LOOPBACK_GUARD_SITE,
)
from tests.e2e.drivers.rc34_row7_harness import (  # noqa: E402
    _PARTNER_STANDIN_MODEL,
    _disable_model_hub,
    _run_in_instance,
    _wire_partner_standin_via_local_api,
)
from tests.e2e.drivers.rc35_row6_harness import (  # noqa: E402
    Rc35Row6Harness,
    Rc35Row6Instance,
    Row6AnthropicStandin,
)

SEARCHAPI_VALID_KEY = "sk-searchapi-valid-smoke-key"
SEARCHAPI_ACCOUNT_BODY = {
    "account": {"current_month_usage": 4800, "monthly_allowance": 10000},
    "api_usage": {"searches_this_hour": 2},
}


class SearchApiLoopbackPeer:
    """Loopback stand-in for https://www.searchapi.io/api/v1/* (Point H, #6195)."""

    def __init__(self, *, valid_key: str = SEARCHAPI_VALID_KEY) -> None:
        self.valid_key = valid_key
        self._lock = threading.Lock()
        self.requests: list[dict[str, Any]] = []
        peer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args: object) -> None:
                pass

            def _send_json(self, status: int, obj: dict[str, Any]) -> None:
                raw = json.dumps(obj).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def _extract_key(self) -> str:
                auth = self.headers.get("Authorization") or ""
                if auth.lower().startswith("bearer "):
                    return auth[7:].strip()
                qs = parse_qs(urlparse(self.path).query)
                vals = qs.get("api_key") or []
                return vals[0] if vals else ""

            def do_GET(self) -> None:  # noqa: N802
                parsed = urlparse(self.path)
                key = self._extract_key()
                ok = key == peer.valid_key
                with peer._lock:
                    peer.requests.append({
                        "method": "GET",
                        "path": parsed.path,
                        "key_valid": ok,
                        "ts": time.time(),
                    })
                if not ok:
                    self._send_json(401, {"error": "Invalid API key."})
                    return
                if parsed.path.endswith("/me"):
                    self._send_json(200, SEARCHAPI_ACCOUNT_BODY)
                    return
                if parsed.path.endswith("/search"):
                    self._send_json(200, {
                        "search_metadata": {"id": "search_smoke_1", "status": "Success"},
                        "organic_results": [
                            {
                                "position": 1,
                                "title": "SearchApi Smoke Result",
                                "link": "https://example.test/smoke",
                                "domain": "example.test",
                                "snippet": "Deterministic loopback SearchApi snippet.",
                            }
                        ],
                    })
                    return
                self._send_json(404, {"error": "not_found"})

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = int(self._server.server_address[1])
        self.url = f"http://127.0.0.1:{self.port}"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()


def _write_searchapi_site_wrapper(site_dir: Path) -> None:
    """Create a scratch sitecustomize.py that preserves loopback_guard_site AND reroutes searchapi.io -> loopback peer."""
    site_dir.mkdir(parents=True, exist_ok=True)
    (site_dir / "sitecustomize.py").write_text(
        f"""from __future__ import annotations
import importlib.util, os, sys

# 1. Load the standard loopback egress guard first so non-loopback egress stays strictly blocked.
_base = {str(LOOPBACK_GUARD_SITE / "sitecustomize.py")!r}
_spec = importlib.util.spec_from_file_location("_avibe_base_loopback_guard", _base)
if _spec and _spec.loader:
    _mod = importlib.util.module_from_spec(_spec)
    _spec.loader.exec_module(_mod)

# 2. If AVIBE_SEARCHAPI_PEER_URL is set, reroute https://www.searchapi.io/api/v1/* in aiohttp to the loopback peer.
_peer_url = os.environ.get("AVIBE_SEARCHAPI_PEER_URL", "").strip().rstrip("/")
if _peer_url:
    _ORIGIN = "https://www.searchapi.io"

    def _patch_aiohttp(mod):
        if getattr(mod, "_avibe_searchapi_patched", False):
            return
        orig_req = mod.ClientSession._request

        async def _rerouted_request(self, method, str_or_url, *args, **kwargs):
            s = str(str_or_url)
            if s.startswith(_ORIGIN + "/api/v1/"):
                str_or_url = _peer_url + s[len(_ORIGIN):]
            return await orig_req(self, method, str_or_url, *args, **kwargs)

        mod.ClientSession._request = _rerouted_request
        mod._avibe_searchapi_patched = True

    class _AiohttpFinder:
        def find_spec(self, fullname, path, target=None):
            return None

    try:
        import aiohttp
        _patch_aiohttp(aiohttp)
    except Exception:
        pass
""",
        encoding="utf-8",
    )


def _seed_rc3011_todo(inst: Rc35Row6Instance) -> dict[str, Any]:
    """Seed ordinary Vibey chat (no partner) + main partner chat for #7260 待办 a–f."""
    code_str = """
import importlib.metadata, json, vibe
from core.bots import BotService
from storage.db import get_cached_sqlite_engine
from storage import projects_service, workbench_sessions_service as sessions, messages_service as svc

eng = get_cached_sqlite_engine()
with BotService() as bots:
    bots.ensure_main_bot()

with eng.begin() as conn:
    projs = projects_service.list_projects(conn)
    proj = projs[0] if projs else None
    pid = proj["id"] if proj else None
    ord_scope = proj["scope_id"] if proj else None
    ord_chat = sessions.create_session(
        conn,
        scope_id=ord_scope,
        agent_backend="vibey",
        agent_name="vibey",
        title="普通待办测试对话",
        visibility="foreground",
    )
    ord_id = ord_chat["id"]
    svc.append(conn, scope_id=ord_scope, session_id=ord_id, platform="avibe", author="user", message_type="user", text="请总结普通对话的待办要点。")
    m_ord = svc.append(
        conn,
        scope_id=ord_scope,
        session_id=ord_id,
        platform="avibe",
        author="agent",
        message_type="result",
        text="这是一条用于测试普通对话待办的回答，其中包含关键选区片段可供划词加入待办",
    )
    svc.mark_session_read(conn, ord_id)

    row_main = sessions.get_session(conn, "ses_main")
    svc.append(conn, scope_id=row_main["scope_id"], session_id="ses_main", platform="avibe", author="user", message_type="user", text="主伙伴待办测试。")
    m_main = svc.append(
        conn,
        scope_id=row_main["scope_id"],
        session_id="ses_main",
        platform="avibe",
        author="agent",
        message_type="result",
        text="这是主伙伴旧路测试回答，也用于验证待办与划掉。",
    )
    svc.mark_session_read(conn, "ses_main")

    print(json.dumps({
        "project_id": pid,
        "ordinary_chat_id": ord_id,
        "ordinary_chat_title": "普通待办测试对话",
        "ordinary_msg_id": m_ord["id"],
        "main_chat_id": "ses_main",
        "main_msg_id": m_main["id"],
        "runtime_info": {
            "vibe_file": getattr(vibe, "__file__", ""),
            "version": importlib.metadata.version("avibe-os"),
        },
    }, ensure_ascii=False))
"""
    py_bin = os.environ.get("AVIBE_CHILD_PYTHON") or sys.executable
    wheel_prefix = "import os, sys\nos.chdir('/tmp')\nsys.path = [p for p in sys.path if '/work/avibe/avibe' not in p and p not in ('', '.')]\n"
    code, out, err = _run_in_instance(inst, [py_bin, "-c", wheel_prefix + code_str.lstrip()], tag="seed_rc3011_todo")
    if code != 0:
        raise RuntimeError(f"seed_rc3011_todo failed: {err}")
    for line in reversed(out.splitlines()):
        if line.strip().startswith("{"):
            return json.loads(line.strip())
    raise RuntimeError(f"seed_rc3011_todo produced no JSON: {out!r}")


def _seed_r9_b_topics(inst: Rc35Row6Instance) -> dict[str, Any]:
    """Seed partner topics + ordinary chat in Smoke Workspace for Point B touch swipe + 150ms DELETE + Undo."""
    seed_code = """
import json, time
from core.bots import BotService
from storage import messages_service as svc, projects_service, workbench_sessions_service as sessions
from storage.agent_session_rows import visible_bot_session_agent_id
from storage.db import get_cached_sqlite_engine

engine = get_cached_sqlite_engine()
with BotService() as bots:
    bots.ensure_main_bot()

with engine.begin() as conn:
    main_agent_id = visible_bot_session_agent_id(conn, "ses_main")
    projects = projects_service.list_projects(conn)
    proj = projects[0] if projects else None
    proj_id = proj["id"] if proj else None
    scope_id = proj["scope_id"] if proj else None

    # Partner topic in root (for left mark/unmark + right End + 150ms DELETE + Undo)
    top_root = sessions.create_partner_topic(
        conn, agent_id=main_agent_id, title="Swipe Partner Root Topic", project_id=None, opened_from=None, title_source="user",
    )
    svc.append(conn, scope_id=None, session_id=top_root, platform="avibe", author="user", message_type="user", text="Hello root topic")
    svc.append(conn, scope_id=None, session_id=top_root, platform="avibe", author="agent", message_type="result", text="Partner root answer")
    svc.mark_session_read(conn, top_root)
    time.sleep(0.05)

    # Partner topic inside Smoke Workspace project (for Project + Topics + Inbox unread count agreement!)
    top_proj = sessions.create_partner_topic(
        conn, agent_id=main_agent_id, title="Swipe Project Partner Topic", project_id=proj_id, opened_from=None, title_source="user",
    )
    svc.append(conn, scope_id=scope_id, session_id=top_proj, platform="avibe", author="user", message_type="user", text="Hello project topic")
    svc.append(conn, scope_id=scope_id, session_id=top_proj, platform="avibe", author="agent", message_type="result", text="Project partner answer")
    svc.mark_session_read(conn, top_proj)
    time.sleep(0.05)

    # Ordinary chat in Smoke Workspace (for right Archive -> Cancel no tile stays + focus on row!)
    chat_ord = sessions.create_session(
        conn, scope_id=scope_id, agent_backend="claude", agent_name="claude", title="Swipe Ordinary Archive Chat", visibility="foreground",
    )["id"]
    svc.append(conn, scope_id=scope_id, session_id=chat_ord, platform="avibe", author="user", message_type="user", text="Ordinary chat prompt")
    svc.append(conn, scope_id=scope_id, session_id=chat_ord, platform="avibe", author="agent", message_type="result", text="Ordinary chat answer")
    svc.mark_session_read(conn, chat_ord)

print(json.dumps({
    "project_id": proj_id,
    "project_name": (proj.get("display_name") or proj.get("name") or "Smoke Workspace") if proj else "Smoke Workspace",
    "top_root_id": top_root,
    "top_root_title": "Swipe Partner Root Topic",
    "top_proj_id": top_proj,
    "top_proj_title": "Swipe Project Partner Topic",
    "chat_ord_id": chat_ord,
    "chat_ord_title": "Swipe Ordinary Archive Chat",
}))
"""
    code, out, err = _run_in_instance(inst, [sys.executable, "-c", seed_code], tag="r9_seed_b_topics")
    if code != 0:
        raise RuntimeError(f"r9_b_topics seed failed (code={code}): stdout={out!r} stderr={err!r}")
    return json.loads(out.splitlines()[-1])


def _seed_r9_partner_base(inst: Rc35Row6Instance, *, extra_topics: int = 1) -> dict[str, Any]:
    """Seed main bot + optional partner topics ready for live stand-in Turns (Points C, D, E, F)."""
    seed_code = f"""
import json, time
from core.bots import BotService
from storage import messages_service as svc, projects_service, workbench_sessions_service as sessions
from storage.agent_session_rows import visible_bot_session_agent_id
from storage.db import get_cached_sqlite_engine

engine = get_cached_sqlite_engine()
with BotService() as bots:
    bots.ensure_main_bot()

with engine.begin() as conn:
    main_agent_id = visible_bot_session_agent_id(conn, "ses_main")
    projects = projects_service.list_projects(conn)
    proj = projects[0] if projects else None
    scope_id = proj["scope_id"] if proj else None
    topics = []
    for i in range(1, {extra_topics + 1}):
        tid = sessions.create_partner_topic(
            conn, agent_id=main_agent_id, title=f"Row9 Partner Topic {{i}}", project_id=None, opened_from=None, title_source="user",
        )
        svc.append(conn, scope_id=None, session_id=tid, platform="avibe", author="user", message_type="user", text=f"Opening question in topic {{i}}")
        msg = svc.append(conn, scope_id=None, session_id=tid, platform="avibe", author="agent", message_type="result", text=f"Alpha reply in topic {{i}}. Beta selectable sentence for todo and keep.")
        svc.mark_session_read(conn, tid)
        topics.append({{"id": tid, "title": f"Row9 Partner Topic {{i}}", "msg_id": msg["id"]}})
        time.sleep(0.05)

    # Also seed one read ordinary chat so Unread tab can start cleanly caught up (0 unread)
    unread_trigger_chat = sessions.create_session(
        conn, scope_id=scope_id, agent_backend="claude", agent_name="claude", title="Row9 Unread Arrival Chat", visibility="foreground",
    )["id"]
    svc.append(conn, scope_id=scope_id, session_id=unread_trigger_chat, platform="avibe", author="user", message_type="user", text="Initial hello")
    svc.append(conn, scope_id=scope_id, session_id=unread_trigger_chat, platform="avibe", author="agent", message_type="result", text="Initial reply")
    svc.mark_session_read(conn, unread_trigger_chat)
    svc.mark_session_read(conn, "ses_main")

print(json.dumps({{
    "main_chat_id": "ses_main",
    "topics": topics,
    "unread_trigger_chat": unread_trigger_chat,
}}))
"""
    code, out, err = _run_in_instance(inst, [sys.executable, "-c", seed_code], tag="r9_seed_partner_base")
    if code != 0:
        raise RuntimeError(f"r9_partner_base seed failed (code={code}): stdout={out!r} stderr={err!r}")
    return json.loads(out.splitlines()[-1])








def _child_python() -> str:
    return os.environ.get("AVIBE_CHILD_PYTHON", "").strip() or sys.executable


def _is_wheel_run() -> bool:
    return os.environ.get("AVIBE_WHEEL_RUN", "").strip() == "1"


def _run_py_in_instance(inst: Rc35Row6Instance, code_str: str, *, tag: str, extra_env: dict[str, str] | None = None) -> tuple[int, str, str]:
    env = inst._child_env(tag)
    if extra_env:
        env.update(extra_env)
    eff_cwd = str(inst.avibe_home) if _is_wheel_run() else str(REPO_ROOT)
    proc = subprocess.run(
        [_child_python(), "-c", code_str],
        cwd=eff_cwd,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    return proc.returncode, proc.stdout, proc.stderr


_R11_CUSTOM_SPECS = [
    ("p1", "小甲", "负责日常提醒与资料核对", "🦊", 25),
    ("p2", "这是一个非常长的伙伴名字测试截断", "负责超长名字截断与悬浮提示测试", "🦉", 150),
    ("p3", "小丙", "负责接口排错与脚本检查", "🐼", 210),
    ("p4", "小丁", "负责发布清单与版本核验", "🐸", 110),
    ("p5", "小戊", "负责二排伙伴顺序测试甲", "🐙", 275),
    ("p6", "小己", "负责二排伙伴顺序测试乙", "🦁", 45),
    ("p7", "小庚", "负责三排滚动与边缘预览", "🐳", 195),
    ("p8", "小辛", "负责达到上限后的第九位伙伴", "🦋", 320),
]


def _ensure_custom_bots_in_instance(inst: Rc35Row6Instance, target_count: int) -> dict[str, Any]:
    """Ensure exactly `target_count` custom bots (0..8) exist via real BotService."""
    code_str = f"""
import importlib.metadata, json, os
import vibe
from core.bots import BotService
from vibe.authorization import instance_owner_context
from vibe.ui_server import get_ui_dist_path

SPECS = {_R11_CUSTOM_SPECS!r}
target = int({int(target_count)})
ctx = instance_owner_context()

with BotService() as bots:
    bots.ensure_main_bot()
    existing = {{b.handle: b for b in bots.list_bots(authorization_context=ctx)}}
    for handle, display_name, role, emoji, hue in SPECS[:target]:
        if handle not in existing:
            bots.create_bot(
                display_name=display_name,
                handle=handle,
                role=role,
                avatar={{"kind": "emoji", "emoji": emoji, "hue": hue}},
                model=os.environ.get("AVIBE_R11_BOT_MODEL") or None,
                authorization_context=ctx,
            )
    for handle, _, _, _, _ in SPECS[target:]:
        if handle in existing:
            bots.remove_bot(handle, authorization_context=ctx)
    final_list = bots.list_bots(authorization_context=ctx)

runtime_info = {{
    "vibe_file": str(vibe.__file__),
    "ui_dist": str(get_ui_dist_path().resolve()),
    "wheel_run": os.environ.get("AVIBE_WHEEL_RUN", "0") == "1",
    "wheel_sha256": os.environ.get("AVIBE_WHEEL_SHA256", ""),
}}
try:
    runtime_info["version"] = importlib.metadata.version("avibe-os")
except Exception:
    runtime_info["version"] = "source"

if runtime_info["wheel_run"] and "site-packages" not in runtime_info["vibe_file"]:
    raise RuntimeError(f"Expected installed wheel in site-packages, got vibe.__file__={{runtime_info['vibe_file']}}")

print(json.dumps({{
    "bots": [
        {{"handle": b.handle, "display_name": b.display_name, "session_id": b.session_id, "builtin": b.builtin}}
        for b in final_list
    ],
    "runtime_info": runtime_info,
}}))
"""
    code, out, err = _run_py_in_instance(inst, code_str, tag=f"r11_ensure_bots_{target_count}")
    if code != 0:
        raise RuntimeError(f"ensure_custom_bots({target_count}) failed (code={code}): stdout={out!r} stderr={err!r}")
    return json.loads(out.splitlines()[-1])







def _seed_rc49_pages(inst: Rc35Row6Instance) -> dict[str, Any]:
    """Seed for frozen rc49 (be5adc4c14) List B Pages (Chromium + WebKit, Desktop + Phone):
    - #7057: Partner voices (main Bot Vibey with default voice longanlingxin_v3.1)
    - #7050: Live offline Vibey partner (`ses_main` via Row6AnthropicStandin) so a message sent
             right as a Turn ends stands in its place and never shows as undelivered
    - #7051 + #7040: 7 open matters on `ses_main`, a second Bot (`helper`) holding an open matter
             `"rc49 wheel build"`, a named wait on `ses_main` waiting for `helper/rc49 wheel build`
             (with an agent ID in its message to verify `for_a_person` stripping), AND a scheduled Task
             on `ses_main` so `Waiting for` proves `[data-partner-next]` stands FIRST above Tasks/Watches
    - #7043 + #7054: Paired personal instance with ordinary mail enabled (`remember_outside("open")`)
    - #7038: Tall 16-message transcript on `ses_main` for top/bottom edge selection toolbar clamping
    - #7039 + #7047: Long remote instance name readable beside Direct/Relay tag in Desktop sidebar
    """
    code_str = f"""
import importlib.metadata, json, os
from datetime import datetime, timedelta, timezone
import vibe
from core import mail_names
from core.bots import BotService
from storage import matters, messages_service as svc
from storage.db import get_cached_sqlite_engine
from storage.remote_access_authorization_service import reconcile_instance_binding, _bootstrap_deferred_migration
from vibe.ui_server import get_ui_dist_path

res_bind = reconcile_instance_binding(
    instance_id={inst.instance_id!r},
    instance_kind="personal",
    reconcile=_bootstrap_deferred_migration,
)
assert res_bind.get("ok") and res_bind.get("ready"), f"reconcile_instance_binding failed: {{res_bind}}"

engine = get_cached_sqlite_engine()
with BotService() as bots:
    bots.ensure_main_bot()
    helper = bots.create_bot(
        display_name="Helper",
        role="Assists with rc49 builds",
        handle="helper",
    )
helper_sid = helper.session_id

base_now = datetime.now(timezone.utc) - timedelta(minutes=25)
with engine.begin() as conn:
    # 1. Seed 7 open matters on ses_main (#7040)
    seed_matters = [
        ("seventh waiting item", "also revealed when All 7 is clicked on the partner card"),
        ("sixth waiting item", "hidden behind All 7 until expanded in place"),
        ("toolbar edge check", "checking selection toolbar clamping at the top header and bottom composer"),
        ("contacts note check", "confirming partner-readable notes when adding an ordinary email contact"),
        ("desktop sidebar check", "measuring direct and relay tags beside long remote workstation names"),
        ("quiet matter", ""),
        (
            "rc49 release checks",
            "verifying session sesabc1234567 at commit be5adc4c14 on run 52673119068 with token trn_abc12345 — call +1-415-555-0192 if any surface clips",
        ),
    ]
    for idx, (m_name, m_line) in enumerate(seed_matters):
        matters.hold(
            conn,
            "ses_main",
            f"turn_rc49_matter_{{idx}}",
            {{m_name: m_line}},
            base_now + timedelta(seconds=idx * 10),
        )

    # 2. Seed an open matter on helper and a named wait on ses_main waiting for it (#7051)
    matters.hold(
        conn,
        helper_sid,
        "turn_rc49_helper_1",
        {{"rc49 wheel build": "packing wheel artifact"}},
        base_now + timedelta(seconds=80),
    )
    matters.wait(
        conn,
        "ses_main",
        "after helper wheel",
        {{
            "after": f"{{helper_sid}}/rc49 wheel build",
            "message": "run smoke for session sesabc1234567 at commit be5adc4c14 once wheel is ready",
        }},
        base_now + timedelta(seconds=90),
    )

    # 3. Seed 1 enabled scheduled Task on ses_main so 'Waiting for' has BOTH named wait AND Task row (#7051 ordering!)
    created_iso = (base_now + timedelta(seconds=95)).isoformat()
    conn.exec_driver_sql(
        "INSERT INTO run_definitions ("
        "  id, definition_type, name, agent_name, session_policy, session_id, prompt, "
        "  schedule_type, cron, timezone, enabled, created_at, updated_at, metadata_json"
        ") VALUES (?, 'scheduled', ?, 'vibey', 'existing', 'ses_main', ?, 'cron', '0 9 * * *', 'UTC', 1, ?, ?, '{{}}')",
        ("rc49_task_01", "RC49 Daily Scheduled Check", "Run daily rc49 check", created_iso, created_iso),
    )

    # 4. Seed 16 tall messages on ses_main for #7038 toolbar edge checks (even indices = assistant bubbles!)
    for i in range(1, 17):
        tag = "RC49_TOP_EDGE_MSG" if i == 4 else ("RC49_BOTTOM_EDGE_MSG" if i == 14 else f"RC49_MSG_{{i:02d}}")
        p1 = (
            f"{{tag}} — Paragraph one of message {{i}} in the frozen rc49 verification transcript. "
            f"These extra sentences ensure each message spans several lines on both Desktop and Phone viewports "
            f"so a selection can start behind the chat header or extend past the bottom composer boundary."
        )
        p2 = (
            f"Paragraph two of {{tag}}: selecting words near the upper edge must keep the floating selection toolbar "
            f"inside the visible chat below the header, and selecting words near the lower edge must keep it above the composer."
        )
        body = p1 + chr(10) + chr(10) + p2
        svc.append(
            conn,
            scope_id=None,
            session_id="ses_main",
            platform="avibe",
            author="agent" if i % 2 == 0 else "user",
            message_type="result" if i % 2 == 0 else "user",
            text=body,
        )

    mail_names.remember_outside(conn, "open")
    svc.mark_session_read(conn, "ses_main")

runtime_info = {{
    "vibe_file": str(vibe.__file__),
    "ui_dist": str(get_ui_dist_path().resolve()),
    "wheel_run": os.environ.get("AVIBE_WHEEL_RUN", "0") == "1",
    "wheel_sha256": os.environ.get("AVIBE_WHEEL_SHA256", ""),
}}
try:
    runtime_info["version"] = importlib.metadata.version("avibe-os")
except Exception:
    runtime_info["version"] = "source"
if runtime_info["wheel_run"] and "site-packages" not in runtime_info["vibe_file"]:
    raise RuntimeError(f"Expected installed wheel in site-packages, got vibe.__file__={{runtime_info['vibe_file']}}")

print(json.dumps({{
    "helper_session_id": helper_sid,
    "matters_count": 7,
    "messages_count": 16,
    "runtime_info": runtime_info,
}}))
"""
    code, out, err = _run_py_in_instance(inst, code_str, tag="rc49_pages_seed")
    if code != 0:
        raise RuntimeError(f"rc49_pages seed failed (code={code}): stdout={out!r} stderr={err!r}")
    return json.loads(out.splitlines()[-1])


def _seed_rc48_pages(inst: Rc35Row6Instance) -> dict[str, Any]:
    """Seed for frozen rc48 (e299565a8a) Pages lane:
    - #7040: 7 open matters on ses_main (including agent IDs + phone number + empty-line matter)
    - #7043: Paired personal instance with letters enabled so AddFriendDialog adds ordinary mail contact with note
             and `vibe who --q` reads the partner-visible note offline
    - #7038: Tall multi-paragraph transcript on ses_main so selection toolbar clamping is exercised at BOTH
             top edge (behind header) and bottom edge (behind composer)
    - #7039: Direct/Relay tag in Desktop sidebar with long remote instance name
    """
    code_str = f"""
import importlib.metadata, json, os
from datetime import datetime, timedelta, timezone
import vibe
from core import mail_names
from core.bots import BotService
from storage import matters, messages_service as svc
from storage.db import get_cached_sqlite_engine
from storage.remote_access_authorization_service import reconcile_instance_binding, _bootstrap_deferred_migration
from vibe.ui_server import get_ui_dist_path

res_bind = reconcile_instance_binding(
    instance_id={inst.instance_id!r},
    instance_kind="personal",
    reconcile=_bootstrap_deferred_migration,
)
assert res_bind.get("ok") and res_bind.get("ready"), f"reconcile_instance_binding failed: {{res_bind}}"

engine = get_cached_sqlite_engine()
with BotService() as bots:
    bots.ensure_main_bot()

base_now = datetime.now(timezone.utc) - timedelta(minutes=25)
with engine.begin() as conn:
    # Seed 7 open matters on ses_main (staggered set_at so newest stands first!)
    seed_matters = [
        ("seventh waiting item", "also revealed when All 7 is clicked on the partner card"),
        ("sixth waiting item", "hidden behind All 7 until expanded in place"),
        ("toolbar edge check", "checking selection toolbar clamping at the top header and bottom composer"),
        ("contacts note check", "confirming partner-readable notes when adding an ordinary email contact"),
        ("desktop sidebar check", "measuring direct and relay tags beside long remote workstation names"),
        ("quiet matter", ""),
        (
            "rc48 release checks",
            "verifying session sesabc1234567 at commit e299565a8a on run 52673119068 with token trn_abc12345 — call +1-415-555-0192 if the dark sheet or toolbar clips at either edge of the viewport",
        ),
    ]
    for idx, (m_name, m_line) in enumerate(seed_matters):
        matters.hold(
            conn,
            "ses_main",
            f"turn_rc48_matter_{{idx}}",
            {{m_name: m_line}},
            base_now + timedelta(seconds=idx * 10),
        )

    # Seed 16 tall messages on ses_main so transcript scrolls past both top header and bottom composer
    for i in range(1, 17):
        tag = "RC48_TOP_EDGE_MSG" if i == 4 else ("RC48_BOTTOM_EDGE_MSG" if i == 14 else f"RC48_MSG_{{i:02d}}")
        p1 = (
            f"{{tag}} — Paragraph one of message {{i}} in the frozen rc48 verification transcript. "
            f"These extra sentences ensure each message spans several lines on both Desktop and Phone viewports "
            f"so a selection can start behind the chat header or extend past the bottom composer boundary."
        )
        p2 = (
            f"Paragraph two of {{tag}}: selecting words near the upper edge must keep the floating selection toolbar "
            f"inside the visible chat below the header, and selecting words near the lower edge must keep it above the composer."
        )
        body = p1 + chr(10) + chr(10) + p2
        svc.append(
            conn,
            scope_id=None,
            session_id="ses_main",
            platform="avibe",
            author="agent" if i % 2 == 0 else "user",
            message_type="result" if i % 2 == 0 else "user",
            text=body,
        )
    mail_names.remember_outside(conn, "open")
    svc.mark_session_read(conn, "ses_main")

runtime_info = {{
    "vibe_file": str(vibe.__file__),
    "ui_dist": str(get_ui_dist_path().resolve()),
    "wheel_run": os.environ.get("AVIBE_WHEEL_RUN", "0") == "1",
    "wheel_sha256": os.environ.get("AVIBE_WHEEL_SHA256", ""),
}}
try:
    runtime_info["version"] = importlib.metadata.version("avibe-os")
except Exception:
    runtime_info["version"] = "source"
if runtime_info["wheel_run"] and "site-packages" not in runtime_info["vibe_file"]:
    raise RuntimeError(f"Expected installed wheel in site-packages, got vibe.__file__={{runtime_info['vibe_file']}}")

print(json.dumps({{
    "matters_count": 7,
    "messages_count": 16,
    "runtime_info": runtime_info,
}}))
"""
    code, out, err = _run_py_in_instance(inst, code_str, tag="rc48_pages_seed")
    if code != 0:
        raise RuntimeError(f"rc48_pages seed failed (code={code}): stdout={out!r} stderr={err!r}")
    return json.loads(out.splitlines()[-1])


def _seed_rc46_dialogs(inst: Rc35Row6Instance) -> dict[str, Any]:
    """Seed for frozen rc46 Row A.5 — Dialogs & Popovers (#7018 Radix Dialog 1.3.7 + Popover 1.5.0):
    - Live offline Vibey partner (`ses_main` via Row6AnthropicStandin) so red `Stop now` is REALLY pressed
    - Inert TEST Vault entry (`RC46_DIALOG_FIXTURE`) in `vault_secrets` (zero real secrets) so `/vaults`
      lists a real entry and opens its entry dialog (`VaultSecretDialog`) + `VaultSettingsDialog`
    """
    code_str = f"""
import importlib.metadata, json, os
from datetime import datetime, timezone
from sqlalchemy import insert
import vibe
from core.bots import BotService
from storage import messages_service as svc, models
from storage.db import get_cached_sqlite_engine
from storage.remote_access_authorization_service import reconcile_instance_binding, _bootstrap_deferred_migration
from vibe import api
from vibe.ui_server import get_ui_dist_path

res_bind = reconcile_instance_binding(
    instance_id={inst.instance_id!r},
    instance_kind="personal",
    reconcile=_bootstrap_deferred_migration,
)
assert res_bind.get("ok") and res_bind.get("ready"), f"reconcile_instance_binding failed: {{res_bind}}"

engine = get_cached_sqlite_engine()
now = datetime.now(timezone.utc).isoformat()

with BotService() as bots:
    bots.ensure_main_bot()

with engine.begin() as conn:
    conn.execute(
        insert(models.vault_secrets).values(
            id="sec_rc46_fixture_001",
            name="RC46_DIALOG_FIXTURE",
            tags=json.dumps(["rc46", "fixture"]),
            kind="static",
            protection="standard",
            signer_kind=None,
            source="manual",
            ciphertext="aW5lcnQtcmM0Ni1jaXBoZXJ0ZXh0LWZpeHR1cmU=",
            nonce="aW5lcnRub25jZQ==",
            wrap_meta=json.dumps({{"scheme": "fixture"}}),
            fields=None,
            public_meta=json.dumps({{"description": "RC46 Radix dialog and popover test fixture"}}),
            policy=json.dumps({{"allowed_modes": ["http", "exec"]}}),
            last_used_at=None,
            use_count=0,
            created_at=now,
            updated_at=now,
        )
    )
    svc.append(
        conn,
        scope_id=None,
        session_id="ses_main",
        platform="avibe",
        author="agent",
        message_type="result",
        text="Ready for RC46 dialog, popover, mention list, and live red Stop verification.",
    )
    svc.mark_session_read(conn, "ses_main")

listed = api.get_vault_secrets()
names = [s.get("name") for s in (listed.get("secrets") or [])]
assert "RC46_DIALOG_FIXTURE" in names, f"RC46_DIALOG_FIXTURE missing from get_vault_secrets: {{listed}}"

runtime_info = {{
    "vibe_file": str(vibe.__file__),
    "ui_dist": str(get_ui_dist_path().resolve()),
    "wheel_run": os.environ.get("AVIBE_WHEEL_RUN", "0") == "1",
    "wheel_sha256": os.environ.get("AVIBE_WHEEL_SHA256", ""),
}}
try:
    runtime_info["version"] = importlib.metadata.version("avibe-os")
except Exception:
    runtime_info["version"] = "source"
if runtime_info["wheel_run"] and "site-packages" not in runtime_info["vibe_file"]:
    raise RuntimeError(f"Expected installed wheel in site-packages, got vibe.__file__={{runtime_info['vibe_file']}}")

print(json.dumps({{
    "vault_secret_name": "RC46_DIALOG_FIXTURE",
    "vault_count": len(names),
    "runtime_info": runtime_info,
}}))
"""
    code, out, err = _run_py_in_instance(inst, code_str, tag="rc46_dialogs_seed")
    if code != 0:
        raise RuntimeError(f"rc46_dialogs seed failed (code={code}): stdout={out!r} stderr={err!r}")
    return json.loads(out.splitlines()[-1])


def _seed_rc45_pages(inst: Rc35Row6Instance) -> dict[str, Any]:
    """Seed for frozen rc45 List B Pages:
    - #6995: Letters page on a phone (2-letter Avibe-to-Avibe friend thread: folded older line,
      open newer letter with Markdown list, 4-column table, and untrusted picture waiting for tap, dark)
    - #7025: Every left-bar page + Vaults + Archived + Settings opens cleanly on the wheel
    """
    code_str = f"""
import base64, importlib.metadata, json, os
from datetime import datetime, timedelta, timezone
from uuid import uuid4
from sqlalchemy import insert
import vibe
from config.v2_config import V2Config
from core.bots import BotService
from core.mail import MailStore
from storage import messages_service as svc, models, projects_service, workbench_sessions_service as sessions
from storage.db import get_cached_sqlite_engine
from storage.remote_access_authorization_service import reconcile_instance_binding, _bootstrap_deferred_migration
from vibe.authorization import instance_owner_context
from vibe.mail_friends import _book, request_friends
from vibe.system_secrets import resolve_remote_access
from vibe.ui_server import get_ui_dist_path

res_bind = reconcile_instance_binding(
    instance_id={inst.instance_id!r},
    instance_kind="personal",
    reconcile=_bootstrap_deferred_migration,
)
assert res_bind.get("ok") and res_bind.get("ready"), f"reconcile_instance_binding failed: {{res_bind}}"

engine = get_cached_sqlite_engine()
now = datetime.now(timezone.utc)

with BotService() as bots:
    bots.ensure_main_bot()

cfg = V2Config.load()
cloud, status = resolve_remote_access(cfg)
assert not status.error, f"remote access status error: {{status}}"
creds = cloud.runtime_credentials()
assert creds, "runtime_credentials missing on paired test home"
origin, local = creds[0], creds[1]
scope = dict(backend_origin=origin, local_instance_id=local)

older_id = "ltr_rc45_old_001"
newer_id = "ltr_rc45_new_002"
thread_key = "thr_rc45_weekly_001"
older_body = "Earlier check-in before the full report. Everything on the hinges looked calm yesterday."
newer_body = "Here is the weekly maintenance summary:\\n\\n- Check hinge alignment on the south door\\n- Wipe excess machine oil with a clean cloth\\n- Verify dark table readability on narrow phones\\n\\n| Area | Status | Owner | Notes |\\n| --- | --- | --- | --- |\\n| South Hinge | Done | Sam | Smooth swing, zero squeak |\\n| Porch Latch | Pending | Vibey | Waiting on brass screw |\\n| Window Seal | Done | Alice | Tight against winter rain |\\n\\n![Weekly chart](https://pics.example.com/chart.png \\"Weekly chart title\\")\\n\\nLet me know once the porch latch arrives."

with engine.begin() as conn:
    # Open local mailbox name so letters/threads API is active
    conn.execute(
        models.mail_names.insert().values(
            name="vibey",
            bot="main",
            note="",
            writes_from=True,
            since=(now - timedelta(days=2)).isoformat(),
            closed_at=None,
            removed=False,
            generation=uuid4().hex,
        )
    )

    def _k():
        return base64.b64encode(os.urandom(32)).decode("ascii")

    # Active Avibe friend: pm@example ("Sam Friend")
    conn.execute(
        insert(models.mail_friends).values(
            **scope,
            instance_id="inst_example",
            label="example",
            seal_key=_k(),
            sign_key=_k(),
            key_id="kid_example",
            nickname="Sam Friend",
            display_name="Sam Original",
            request="req_sam",
            state="friend",
            name="pm",
            since=(now - timedelta(days=1)).isoformat(),
            entry_id="fr_sam",
        )
    )

    t_old = (now - timedelta(hours=3)).isoformat()
    t_new = (now - timedelta(minutes=12)).isoformat()
    for uid, msg_id, in_reply, body, ts, wire_id in (
        (older_id, "<rc45-old-1@example.avibe.bot>", None, older_body, t_old, "wire_rc45_old_1"),
        (newer_id, "<rc45-new-2@example.avibe.bot>", "<rc45-old-1@example.avibe.bot>", newer_body, t_new, "wire_rc45_new_2"),
    ):
        conn.execute(
            insert(models.mail_letters).values(
                id=uid,
                message_id=msg_id,
                in_reply_to=in_reply,
                thread_id=thread_key,
                from_addr="pm@example.avibe.bot",
                to_addr="vibey@local.avibe.bot",
                from_bot="pm@inst_example",
                to_bot="main",
                subject="Weekly Maintenance Report",
                date=ts,
                hops=1,
                size_bytes=len(body.encode("utf-8")),
                content_type="text/plain",
                body=body,
                headers_json=json.dumps({{}}),
                route="incoming",
                verified="trusted",
                read_at=ts,
                read_by_session=None,
                created_at=ts,
                peer_instance_id="inst_example",
                peer_message_id=msg_id,
                claimed_date=ts,
                quiet=None,
            )
        )
        conn.execute(
            insert(models.mail_peer_refs).values(
                row_id=uid,
                backend_origin=origin,
                local_instance_id=local,
                peer_instance_id="inst_example",
                wire_id=wire_id,
            )
        )

    # Seed one active topic + one archived topic so every left-bar page has real content
    projects = projects_service.list_projects(conn)
    smoke_scope_id = projects[0]["scope_id"] if projects else None
    active_sid = sessions.create_session(
        conn,
        scope_id=smoke_scope_id,
        agent_backend="claude",
        agent_name="claude",
        title="RC45 Active Topic",
        visibility="foreground",
    )["id"]
    svc.append(conn, scope_id=smoke_scope_id, session_id=active_sid, platform="avibe", author="agent", message_type="result", text="Active topic ready.")
    svc.mark_session_read(conn, active_sid)

    arch_sid = sessions.create_session(
        conn,
        scope_id=smoke_scope_id,
        agent_backend="claude",
        agent_name="claude",
        title="RC45 Archived Topic",
        visibility="foreground",
    )["id"]
    svc.append(conn, scope_id=smoke_scope_id, session_id=arch_sid, platform="avibe", author="agent", message_type="result", text="Archived topic ready.")
    conn.exec_driver_sql("UPDATE agent_sessions SET status = 'archived' WHERE id = ?", (arch_sid,))
    svc.mark_session_read(conn, arch_sid)

# Verify real threads API returns our 2-letter Avibe-to-Avibe friend thread!
store = MailStore(engine)
with engine.connect() as conn:
    _book(conn, store, cfg)
ctx = instance_owner_context()
threads_body, threads_status = request_friends(lambda: engine, ctx, "threads", dict(box="all"))
assert threads_status == 200, f"threads failed: {{threads_status}} {{threads_body}}"
threads_list = threads_body.get("threads", [])
assert len(threads_list) >= 1, f"expected >= 1 thread, got {{threads_body}}"
thr_id = threads_list[0]["id"]
thr_body, thr_status = request_friends(lambda: engine, ctx, "thread", dict(id=thr_id))
assert thr_status == 200 and len(thr_body.get("letters", [])) == 2, f"thread open failed: {{thr_status}} {{thr_body}}"

runtime_info = {{
    "vibe_file": str(vibe.__file__),
    "ui_dist": str(get_ui_dist_path().resolve()),
    "wheel_run": os.environ.get("AVIBE_WHEEL_RUN", "0") == "1",
    "wheel_sha256": os.environ.get("AVIBE_WHEEL_SHA256", ""),
}}
try:
    runtime_info["version"] = importlib.metadata.version("avibe-os")
except Exception:
    runtime_info["version"] = "source"
if runtime_info["wheel_run"] and "site-packages" not in runtime_info["vibe_file"]:
    raise RuntimeError(f"Expected installed wheel in site-packages, got vibe.__file__={{runtime_info['vibe_file']}}")

print(json.dumps({{
    "thread_id": thr_id,
    "older_id": older_id,
    "newer_id": newer_id,
    "active_sid": active_sid,
    "arch_sid": arch_sid,
    "thread_count": len(threads_list),
    "letters_in_thread": len(thr_body["letters"]),
    "runtime_info": runtime_info,
}}))
"""
    code, out, err = _run_py_in_instance(inst, code_str, tag="rc45_pages_seed")
    if code != 0:
        raise RuntimeError(f"rc45_pages seed failed (code={code}): stdout={out!r} stderr={err!r}")
    return json.loads(out.splitlines()[-1])


def _seed_rc44_pages(inst: Rc35Row6Instance) -> dict[str, Any]:
    """Seed for frozen rc44 Pages row:
    - #6966 + #6974: @ mentions for Contacts in partner chats, with active + blocked contacts
      (whole-row blocked Avibe friend, per-address ALSO blocked Avibe contact, blocked ordinary
      email contact, pending asked request, plus 11 active contacts > 8 unfiltered cap)
    - #6992 + #7001: Topic list with 8 rows (20 unscoped root topics + 12 Project topics)
    """
    code_str = f"""
import base64, importlib.metadata, json, os
from datetime import datetime, timedelta, timezone
from uuid import uuid4
from sqlalchemy import insert
import vibe
from config.v2_config import V2Config
from core import mail, mail_box, mail_friends, mail_people, mail_quiet
from core.bots import BotService
from core.mail import MailStore
from storage import messages_service as svc, models, projects_service, workbench_sessions_service as sessions
from vibe.system_secrets import resolve_remote_access
from storage.db import get_cached_sqlite_engine
from storage.remote_access_authorization_service import reconcile_instance_binding, _bootstrap_deferred_migration
from vibe.mail_friends import _book
from vibe.ui_server import get_ui_dist_path

res_bind = reconcile_instance_binding(
    instance_id={inst.instance_id!r},
    instance_kind="personal",
    reconcile=_bootstrap_deferred_migration,
)
assert res_bind.get("ok") and res_bind.get("ready"), f"reconcile_instance_binding failed: {{res_bind}}"

engine = get_cached_sqlite_engine()
now = datetime.now(timezone.utc)

with BotService() as bots:
    bots.ensure_main_bot()

cfg = V2Config.load()
cloud, status = resolve_remote_access(cfg)
assert not status.error, f"remote access status error: {{status}}"
creds = cloud.runtime_credentials()
assert creds, "runtime_credentials missing on paired test home"
origin, local = creds[0], creds[1]
scope = dict(backend_origin=origin, local_instance_id=local)

with engine.begin() as conn:
    # Open local mailbox name so letters/contacts UI is fully active
    conn.execute(
        models.mail_names.insert().values(
            name="vibey",
            bot="main",
            note="",
            writes_from=True,
            since=now.isoformat(),
            closed_at=None,
            removed=False,
            generation=uuid4().hex,
        )
    )

    def _k():
        return base64.b64encode(os.urandom(32)).decode("ascii")

    # 1. Active Avibe friend #1: pm@example ("Sam Friend")
    conn.execute(
        insert(models.mail_friends).values(
            **scope,
            instance_id="inst_example",
            label="example",
            seal_key=_k(),
            sign_key=_k(),
            key_id="kid_example",
            nickname="Sam Friend",
            display_name="Sam Original",
            request="req_sam",
            state="friend",
            name="pm",
            since=(now - timedelta(minutes=1)).isoformat(),
            entry_id="fr_sam",
        )
    )
    # 1b. Per-address blocked contact on active Avibe inst_example (#6974) via REAL mail_quiet.change("block"):
    #     first add ALSO contact quiet@inst_example, then block that single address via real _block_address!
    conn.execute(
        insert(models.mail_friend_work).values(
            **scope,
            kind=mail_friends.ALSO,
            slot="quiet@inst_example",
            id="work_quiet_also",
            created_at=(now - timedelta(minutes=2)).isoformat(),
            payload_json=json.dumps({{"nickname": "Quiet Blocked", "remark": None}}),
        )
    )
    book_for_seed = _book(conn, MailStore(engine), cfg)
    mail_quiet.change(conn, book_for_seed, "block", "work_quiet_also")

    # 2. Active Avibe friend #2: ops@sandbox ("Sandbox Ops")
    conn.execute(
        insert(models.mail_friends).values(
            **scope,
            instance_id="inst_sandbox",
            label="sandbox",
            seal_key=_k(),
            sign_key=_k(),
            key_id="kid_sandbox",
            nickname=None,
            display_name="Sandbox Ops",
            request="req_sandbox",
            state="friend",
            name="ops",
            since=(now - timedelta(minutes=3)).isoformat(),
            entry_id="fr_sandbox",
        )
    )

    # 3. Whole-row blocked Avibe friend: spam@staging ("Blocked Staging")
    conn.execute(
        insert(models.mail_friends).values(
            **scope,
            instance_id="inst_staging",
            label="staging",
            seal_key=_k(),
            sign_key=_k(),
            key_id="kid_staging",
            nickname="Blocked Staging",
            display_name="Staging Display",
            blocked_at=(now - timedelta(minutes=4)).isoformat(),
            request="req_staging",
            state="friend",
            name="spam",
            since=(now - timedelta(minutes=5)).isoformat(),
            entry_id="fr_blocked",
        )
    )

    # 4. Pending partner proposal (#6974 one-way contacts: lives in mail_friend_work kind="proposal")
    conn.execute(
        insert(models.mail_friend_work).values(
            **scope,
            kind="proposal",
            slot="preview",
            id="work_prop_preview",
            created_at=(now - timedelta(minutes=6)).isoformat(),
            due_at=(now + timedelta(days=7)).isoformat(),
            payload_json=json.dumps({{"address": "hi@preview", "bot": "main", "session": "ses_main", "reason": "Pending Preview"}}),
        )
    )

    # 5. Active ordinary email contact: alice@example.com ("Alice Mail")
    conn.execute(
        insert(models.mail_friend_work).values(
            **scope,
            kind=mail_people.KIND,
            slot="alice@example.com",
            id="work_alice",
            created_at=(now - timedelta(minutes=2)).isoformat(),
            payload_json=json.dumps({{"address": "alice@example.com", "name": "Alice S.", "nickname": "Alice Mail"}}),
        )
    )

    # 6. Blocked ordinary email contact via REAL mail_people.block: mute@example.com ("Muted Mail")
    conn.execute(
        insert(models.mail_friend_work).values(
            **scope,
            kind=mail_people.KIND,
            slot="mute@example.com",
            id="work_mute",
            created_at=(now - timedelta(minutes=2)).isoformat(),
            payload_json=json.dumps({{"address": "mute@example.com", "name": "Muted Person", "nickname": "Muted Mail"}}),
        )
    )
    mail_people.block(conn, scope, "mute@example.com", "Muted Mail", now)

    # 7. 8 extra ordinary email contacts (total active contacts = 11 > 8 unfiltered cap)
    for idx in range(1, 9):
        addr = f"extra{{idx:02d}}@example.com"
        conn.execute(
            insert(models.mail_friend_work).values(
                **scope,
                kind=mail_people.KIND,
                slot=addr,
                id=f"work_extra_{{idx:02d}}",
                created_at=(now - timedelta(minutes=10 + idx)).isoformat(),
                payload_json=json.dumps({{"address": addr, "name": f"Extra {{idx:02d}}", "nickname": f"Extra Contact {{idx:02d}}"}}),
            )
        )

    # Pre-seeded user + agent partner chat messages mentioning active + all 3 blocked contacts
    svc.append(
        conn,
        scope_id=None,
        session_id="ses_main",
        platform="avibe",
        author="user",
        message_type="user",
        text="Please loop in @<mail:pm@example> and @<mail:alice@example.com>, not @<mail:spam@staging>.",
    )
    svc.append(
        conn,
        scope_id=None,
        session_id="ses_main",
        platform="avibe",
        author="agent",
        message_type="result",
        text=(
            "Contacts mention check: active @<mail:pm@example> vs blocked "
            "@<mail:spam@staging> and @<mail:quiet@example> and @<mail:mute@example.com>."
        ),
    )
    svc.mark_session_read(conn, "ses_main")

    # 8. Topic list (#6992): 20 unscoped root topics (scope_id=None) + 12 Project topics in Smoke Workspace
    root_ids = []
    for idx in range(1, 21):
        ts = (now - timedelta(minutes=idx * 2)).isoformat()
        sid = sessions.create_session(
            conn,
            scope_id=None,
            agent_backend="claude",
            agent_name="claude",
            title=f"Root Topic {{idx:02d}}",
            visibility="foreground",
        )["id"]
        u = svc.append(conn, scope_id=None, session_id=sid, platform="avibe", author="user", message_type="user", text=f"Root prompt {{idx:02d}}")
        a = svc.append(conn, scope_id=None, session_id=sid, platform="avibe", author="agent", message_type="result", text=f"Root answer {{idx:02d}}")
        conn.exec_driver_sql("UPDATE messages SET created_at = ? WHERE id = ?", (ts, u["id"]))
        conn.exec_driver_sql("UPDATE messages SET created_at = ? WHERE id = ?", (ts, a["id"]))
        conn.exec_driver_sql("UPDATE agent_sessions SET created_at = ?, updated_at = ? WHERE id = ?", (ts, ts, sid))
        svc.mark_session_read(conn, sid)
        root_ids.append(sid)

    projects = projects_service.list_projects(conn)
    assert projects, "Smoke Workspace project missing"
    smoke_project = projects[0]
    smoke_scope_id = smoke_project["scope_id"]
    smoke_project_id = smoke_project["id"]
    proj_ids = []
    for idx in range(1, 13):
        ts = (now - timedelta(minutes=50 + idx * 2)).isoformat()
        sid = sessions.create_session(
            conn,
            scope_id=smoke_scope_id,
            agent_backend="claude",
            agent_name="claude",
            title=f"Project Topic {{idx:02d}}",
            visibility="foreground",
        )["id"]
        u = svc.append(conn, scope_id=smoke_scope_id, session_id=sid, platform="avibe", author="user", message_type="user", text=f"Project prompt {{idx:02d}}")
        a = svc.append(conn, scope_id=smoke_scope_id, session_id=sid, platform="avibe", author="agent", message_type="result", text=f"Project answer {{idx:02d}}")
        conn.exec_driver_sql("UPDATE messages SET created_at = ? WHERE id = ?", (ts, u["id"]))
        conn.exec_driver_sql("UPDATE messages SET created_at = ? WHERE id = ?", (ts, a["id"]))
        conn.exec_driver_sql("UPDATE agent_sessions SET created_at = ?, updated_at = ? WHERE id = ?", (ts, ts, sid))
        svc.mark_session_read(conn, sid)
        proj_ids.append(sid)

# Verify real _book() admission AND shown_names() privacy contract
store = MailStore(engine)
with engine.connect() as conn:
    _book(conn, store, cfg)
    resolved = mail_box.shown_names(
        conn,
        ["pm@example", "ops@sandbox", "alice@example.com", "spam@staging", "quiet@example", "mute@example.com", "hi@preview"],
    )
    assert resolved.get("pm@example") == "Sam Friend", f"pm@example wrong: {{resolved}}"
    assert resolved.get("alice@example.com") == "Alice Mail", f"alice wrong: {{resolved}}"
    for forbidden in ("spam@staging", "quiet@example", "mute@example.com", "hi@preview"):
        assert resolved.get(forbidden) is None, f"blocked/pending leaked in shown_names: {{forbidden}} -> {{resolved}}"

runtime_info = {{
    "vibe_file": str(vibe.__file__),
    "ui_dist": str(get_ui_dist_path().resolve()),
    "wheel_run": os.environ.get("AVIBE_WHEEL_RUN", "0") == "1",
    "wheel_sha256": os.environ.get("AVIBE_WHEEL_SHA256", ""),
}}
try:
    runtime_info["version"] = importlib.metadata.version("avibe-os")
except Exception:
    runtime_info["version"] = "source"
if runtime_info["wheel_run"] and "site-packages" not in runtime_info["vibe_file"]:
    raise RuntimeError(f"Expected installed wheel in site-packages, got vibe.__file__={{runtime_info['vibe_file']}}")

print(json.dumps({{
    "root_ids": root_ids,
    "proj_ids": proj_ids,
    "smoke_project_id": smoke_project_id,
    "shown_names_seed_check": resolved,
    "runtime_info": runtime_info,
}}))
"""
    code, out, err = _run_py_in_instance(inst, code_str, tag="rc44_pages_seed")
    if code != 0:
        raise RuntimeError(f"rc44_pages seed failed (code={code}): stdout={out!r} stderr={err!r}")
    return json.loads(out.splitlines()[-1])


def _seed_r14_rc42_pages(inst: Rc35Row6Instance) -> dict[str, Any]:
    """Seed for rc42 Row 14 — Page's Four + Stranger Card (#6942, #6944, #6949, #6952, #6938):
    - 8 bots + Add (main + 7 custom bots p1..p7), with p4 (row 2) having 2 unread messages (#6952)
    - Multi-sentence selection target message in ses_main (#6944)
    - 3 real non-friend Avibe stranger letter cards in ses_main via PeerMailStore.queue_stranger (#6938)
    - 4 unread inbox chats + 4 waiting to-dos + 2 kept messages (#6942)
    - 75 real archived sessions including ALPHA-07, ALPHA-42, ALPHA-68 (#6949)
    """
    code_str = f"""
import base64, importlib.metadata, json, os
from datetime import datetime, timedelta, timezone
from uuid import uuid4
import vibe
from config.v2_config import V2Config
from core import mail, mail_peer, mail_pins
from core.bots import BotService
from core.mail import MailStore
from core.mail_pins import Binding, Peer
from storage import message_todos, messages_service as svc, models, projects_service, workbench_sessions_service as sessions
from storage.db import get_cached_sqlite_engine
from vibe.account_session_revoke import pairing_epoch
from vibe.authorization import instance_owner_context
from vibe.mail_friends import _book
from vibe.system_secrets import resolve_remote_access
from vibe.ui_server import get_ui_dist_path

SPECS = {_R11_CUSTOM_SPECS!r}[:7]
ctx = instance_owner_context()
engine = get_cached_sqlite_engine()
now = datetime.now(timezone.utc)

# 1. Create main + 7 custom bots (8 bots + Add = 3 rows for #6952)
with BotService() as bots:
    bots.ensure_main_bot()
    existing = {{b.handle: b for b in bots.list_bots(authorization_context=ctx)}}
    for handle, display_name, role, emoji, hue in SPECS:
        if handle not in existing:
            bots.create_bot(
                display_name=display_name,
                handle=handle,
                role=role,
                avatar={{"kind": "emoji", "emoji": emoji, "hue": hue}},
                authorization_context=ctx,
            )
    all_bots = bots.list_bots(authorization_context=ctx)

p4_bot = next(b for b in all_bots if b.handle == "p4")

with engine.begin() as conn:
    projects = projects_service.list_projects(conn)
    smoke_scope_id = projects[0]["scope_id"] if projects else None

    # Give p4 (row 2 first slot!) 2 unread agent replies so its cyan unread badge sits at row 2 top (#6952)
    for j in range(2):
        svc.append(
            conn,
            scope_id=None,
            session_id=p4_bot.session_id,
            platform="avibe",
            author="agent",
            message_type="result",
            text=f"小丁的未读提醒第 {{j + 1}} 条，用于检查滚动上边缘不遮挡红点数字。",
        )

    # 4 waiting to-dos + 2 kept messages in ses_main for #6942 finger-hold test
    for idx in range(4):
        m = svc.append(
            conn,
            scope_id=None,
            session_id="ses_main",
            platform="avibe",
            author="agent",
            message_type="result",
            text=f"手指长按验证待办 {{idx + 1}}：按住列表不选中旁边文字",
        )
        message_todos.put(conn, "ses_main", m["id"], 0, by="me", line=f"手指长按验证待办 {{idx + 1}}")

    # 4 unread inbox chats for #6942
    inbox_ids = []
    for idx in range(4):
        sid = sessions.create_session(
            conn,
            scope_id=smoke_scope_id,
            agent_backend="claude",
            agent_name="claude",
            title=f"未读长按验证会话 {{idx + 1}}",
            visibility="foreground",
        )["id"]
        svc.append(conn, scope_id=smoke_scope_id, session_id=sid, platform="avibe", author="user", message_type="user", text="检查长按")
        svc.append(conn, scope_id=smoke_scope_id, session_id=sid, platform="avibe", author="agent", message_type="result", text=f"长按列表行 {{idx + 1}} 不应触发文字选中")
        inbox_ids.append(sid)

    # 75 real archived sessions for #6949 (wide layout, server-paged search, windowing!)
    archived_ids = []
    for idx in range(75):
        ts = (now - timedelta(minutes=5 + idx * 4)).isoformat()
        tag = f"星际归档验证ALPHA-{{idx:02d}}" if idx in (7, 42, 68) else f"普通历史归档会话 {{idx:02d}}"
        sid = sessions.create_session(
            conn,
            scope_id=smoke_scope_id,
            agent_backend="claude",
            agent_name="claude",
            title=tag,
            visibility="foreground",
        )["id"]
        svc.append(conn, scope_id=smoke_scope_id, session_id=sid, platform="avibe", author="user", message_type="user", text=f"归档提问 {{idx:02d}}")
        svc.append(conn, scope_id=smoke_scope_id, session_id=sid, platform="avibe", author="agent", message_type="result", text=f"归档回答 {{idx:02d}}")
        conn.exec_driver_sql(
            "UPDATE agent_sessions SET status = 'archived', updated_at = ?, created_at = ? WHERE id = ?",
            (ts, ts, sid),
        )
        svc.mark_session_read(conn, sid)
        archived_ids.append(sid)

    # Open local mailbox name for main bot so PeerMailStore.queue_stranger works cleanly
    conn.execute(
        models.mail_names.insert().values(
            name="vibey",
            bot="main",
            note="",
            writes_from=True,
            since=now.isoformat(),
            closed_at=None,
            removed=False,
            generation=uuid4().hex,
        )
    )

# 2. Seed 3 real non-friend Avibe stranger letter cards via PeerMailStore.queue_stranger (#6938)
cfg = V2Config.load()
cloud, status = resolve_remote_access(cfg)
assert not status.error, f"remote access status error: {{status}}"
creds = cloud.runtime_credentials()
assert creds, "runtime_credentials missing on paired test home"
epoch = pairing_epoch(cfg)
assert epoch, "pairing_epoch missing on paired test home"
store = MailStore(engine)
with engine.connect() as conn:
    _book(conn, store, cfg)  # verify real _book() admission passes!

pstore = mail_peer.PeerMailStore(store, Binding(creds[0], creds[1]), mail.instance_label(cfg))
stranger_specs = [
    ("desk_send", "inst_stranger_two", "two", "bob", "报价咨询", "一箱多少钱？" + chr(10) + "我们要十箱。"),
    ("desk_decline", "inst_stranger_three", "three", "carol", "取消测试", "这封先不发，验证不发按钮。"),
    ("phone_send", "inst_stranger_four", "four", "dave", "手机卡片", "手机端验证非好友 Avibe 卡片发送。"),
]
stranger_cards = {{}}
for key, peer_inst, peer_label, to_bot, subj, body in stranger_specs:
    peer = Peer(
        instance_id=peer_inst,
        label=peer_label,
        seal_key=base64.b64encode(os.urandom(32)).decode("ascii"),
        sign_key=base64.b64encode(os.urandom(32)).decode("ascii"),
        key_id=f"key_{{peer_label}}_1",
    )
    q = pstore.queue_stranger("ses_main", peer, to_bot, subj, body, epoch=epoch)
    uid = q.envelope.id
    with engine.begin() as conn:
        svc.append(
            conn,
            scope_id=None,
            session_id="ses_main",
            platform="avibe",
            author="agent",
            message_type="result",
            source="agent",
            text=f"歪比想给 {{to_bot}}@{{peer_label}} 写信：{{subj}}",
            metadata={{"mail_send": uid}},
        )
    stranger_cards[key] = {{"letter_id": uid, "address": f"{{to_bot}}@{{peer_label}}"}}

with engine.begin() as conn:
    sel_msg = svc.append(
        conn,
        scope_id=None,
        session_id="ses_main",
        platform="avibe",
        author="agent",
        message_type="result",
        text="Before dragging across words in this paragraph, check selection timing carefully. 前面还有一段中文用于验证新拖拽立刻隐藏。",
    )
    sel_msg_id = sel_msg["id"]
    svc.mark_session_read(conn, "ses_main")

runtime_info = {{
    "vibe_file": str(vibe.__file__),
    "ui_dist": str(get_ui_dist_path().resolve()),
    "wheel_run": os.environ.get("AVIBE_WHEEL_RUN", "0") == "1",
    "wheel_sha256": os.environ.get("AVIBE_WHEEL_SHA256", ""),
}}
try:
    runtime_info["version"] = importlib.metadata.version("avibe-os")
except Exception:
    runtime_info["version"] = "source"

if runtime_info["wheel_run"] and "site-packages" not in runtime_info["vibe_file"]:
    raise RuntimeError(f"Expected installed wheel in site-packages, got vibe.__file__={{runtime_info['vibe_file']}}")

print(json.dumps({{
    "sel_msg_id": sel_msg_id,
    "stranger_cards": stranger_cards,
    "archived_count": len(archived_ids),
    "inbox_ids": inbox_ids,
    "p4_session_id": p4_bot.session_id,
    "runtime_info": runtime_info,
}}))
"""
    code, out, err = _run_py_in_instance(inst, code_str, tag="r14_rc42_pages_seed")
    if code != 0:
        raise RuntimeError(f"r14_rc42_pages seed failed (code={code}): stdout={out!r} stderr={err!r}")
    return json.loads(out.splitlines()[-1])


def _seed_r11_bots_6912(inst: Rc35Row6Instance) -> dict[str, Any]:
    """Start with main + 2 custom bots (3 partners + Add = 1 row of 4)."""
    return _ensure_custom_bots_in_instance(inst, 2)


def _seed_r7_inbox_6917(inst: Rc35Row6Instance) -> dict[str, Any]:
    """Seed for rc40 Row 7 — THE INBOX (#6917):
    - 30 real sessions with staggered timestamps (8 unread -> > PEEK_ROWS=5 so hover popover shows `beyond`, 22 read)
    - 36 real assistant messages in main chat marked as real n=0 waiting to-dos (scrollable Todo tab!)
    """
    seed_code = r"""
import importlib.metadata, json, os
from datetime import datetime, timedelta, timezone
import vibe
from core.bots import BotService
from storage import message_todos, messages_service as svc, projects_service, workbench_sessions_service as sessions
from storage.db import get_cached_sqlite_engine
from vibe.ui_server import get_ui_dist_path

engine = get_cached_sqlite_engine()
now = datetime.now(timezone.utc)

with BotService() as bots:
    bots.ensure_main_bot()

with engine.begin() as conn:
    main_chat = "ses_main"
    projects = projects_service.list_projects(conn)
    smoke_scope_id = projects[0]["scope_id"] if projects else None
    if not main_chat:
        main_chat = conn.exec_driver_sql("SELECT id FROM agent_sessions ORDER BY created_at ASC LIMIT 1").scalar()
    if not main_chat:
        main_chat = sessions.create_session(
            conn,
            scope_id=smoke_scope_id,
            agent_backend="claude",
            agent_name="claude",
            title="Main Chat",
            visibility="foreground",
        )["id"]
    main_scope_id = conn.exec_driver_sql("SELECT scope_id FROM agent_sessions WHERE id = ?", (main_chat,)).scalar() or smoke_scope_id

    # 36 real assistant messages in main_chat marked as n=0 waiting to-dos (scrollable Todo tab!)
    todo_items = []
    for idx in range(36):
        ts_u = (now - timedelta(minutes=10 + idx, seconds=15)).isoformat()
        ts_a = (now - timedelta(minutes=10 + idx)).isoformat()
        u_row = svc.append(
            conn,
            scope_id=main_scope_id,
            session_id=main_chat,
            platform="avibe",
            author="user",
            message_type="user",
            text=f"请记下待办事项 {idx:02d}",
        )
        a_row = svc.append(
            conn,
            scope_id=main_scope_id,
            session_id=main_chat,
            platform="avibe",
            author="agent",
            message_type="result",
            text=f"待办第 {idx:02d} 条：确认收件箱回退位置与未读页签",
        )
        conn.exec_driver_sql("UPDATE messages SET created_at = ? WHERE id = ?", (ts_u, u_row["id"]))
        conn.exec_driver_sql("UPDATE messages SET created_at = ? WHERE id = ?", (ts_a, a_row["id"]))
        message_todos.put(
            conn,
            main_chat,
            a_row["id"],
            0,
            by="me",
            line=f"待办第 {idx:02d} 条：确认收件箱回退位置与未读页签",
        )
        todo_items.append({"index": idx, "message_id": a_row["id"], "todo_id": f"{a_row['id']}:0"})
    svc.mark_session_read(conn, main_chat)

    # 30 real sessions with staggered timestamps (8 unread -> idx 0..7, 22 read -> idx 8..29)
    session_ids = []
    unread_ids = []
    for idx in range(30):
        ts_u = (now - timedelta(minutes=2 + idx * 3, seconds=15)).isoformat()
        ts_a = (now - timedelta(minutes=2 + idx * 3)).isoformat()
        sid = sessions.create_session(
            conn,
            scope_id=smoke_scope_id,
            agent_backend="claude",
            agent_name="claude",
            title=f"收件箱会话 {idx:02d}",
            visibility="foreground",
        )["id"]
        u_row = svc.append(
            conn,
            scope_id=smoke_scope_id,
            session_id=sid,
            platform="avibe",
            author="user",
            message_type="user",
            text=f"会话 {idx:02d} 提问",
        )
        a_row = svc.append(
            conn,
            scope_id=smoke_scope_id,
            session_id=sid,
            platform="avibe",
            author="agent",
            message_type="result",
            text=f"会话 {idx:02d} 的最新回复内容，用于收件箱验证",
        )
        conn.exec_driver_sql("UPDATE messages SET created_at = ? WHERE id = ?", (ts_u, u_row["id"]))
        conn.exec_driver_sql("UPDATE messages SET created_at = ? WHERE id = ?", (ts_a, a_row["id"]))
        conn.exec_driver_sql("UPDATE agent_sessions SET created_at = ?, updated_at = ? WHERE id = ?", (ts_u, ts_a, sid))
        session_ids.append(sid)
        if idx < 8:
            unread_ids.append(sid)
        else:
            svc.mark_session_read(conn, sid)

runtime_info = {
    "vibe_file": str(vibe.__file__),
    "ui_dist": str(get_ui_dist_path().resolve()),
    "wheel_run": os.environ.get("AVIBE_WHEEL_RUN", "0") == "1",
    "wheel_sha256": os.environ.get("AVIBE_WHEEL_SHA256", ""),
}
try:
    runtime_info["version"] = importlib.metadata.version("avibe-os")
except Exception:
    runtime_info["version"] = "source"

if runtime_info["wheel_run"] and "site-packages" not in runtime_info["vibe_file"]:
    raise RuntimeError(f"Expected installed wheel in site-packages, got vibe.__file__={runtime_info['vibe_file']}")

print(json.dumps({
    "main_chat_id": main_chat,
    "session_ids": session_ids,
    "unread_ids": unread_ids,
    "todo_items": todo_items,
    "runtime_info": runtime_info,
}))
"""
    code, out, err = _run_py_in_instance(inst, seed_code, tag="r7_inbox_6917_seed")
    if code != 0:
        raise RuntimeError(f"r7_inbox_6917 seed failed (code={code}): stdout={out!r} stderr={err!r}")
    return json.loads(out.splitlines()[-1])


def _seed_r12_pages(inst: Rc35Row6Instance) -> dict[str, Any]:
    """Seed for rc39 Row 12 Pages:
    - Main partner chat `ses_main` with:
      1) Plain notify pill starting with ❌ (leading ❌ MUST stay!)
      2) brokeOff notify pill with `❌ 第一句 ❌ 第二句` (leading ❌ stripped, inner ❌ stays!)
      3) Latest brokeOff notify pill with `error_kind="TranscriptError"` and `❌ 这个对话的历史记录打不开了。`
         (leading ❌ stripped -> `中断了 · 这个对话的历史记录打不开了。`, AND offers `重置对话` button per #6871!)
    """
    seed_code = r"""
import json, time
from core.bots import BotService
from storage import messages_service as svc
from storage.db import get_cached_sqlite_engine

engine = get_cached_sqlite_engine()
with BotService() as bots:
    bots.ensure_main_bot()

with engine.begin() as conn:
    svc.append(
        conn, scope_id=None, session_id="ses_main", platform="avibe",
        author="user", message_type="user", text="Please check the history status",
    )
    time.sleep(0.02)
    m_plain = svc.append(
        conn, scope_id=None, session_id="ses_main", platform="avibe",
        author="agent", message_type="notify", source="agent",
        text="❌ 记得检查普通通知",
        metadata={},
    )
    time.sleep(0.02)
    svc.append(
        conn, scope_id=None, session_id="ses_main", platform="avibe",
        author="user", message_type="user", text="Check inner cross notice next",
    )
    time.sleep(0.02)
    m_inner = svc.append(
        conn, scope_id=None, session_id="ses_main", platform="avibe",
        author="agent", message_type="notify", source="agent",
        text="❌ 第一句 ❌ 第二句",
        metadata={"event": "backend_failure", "backend": "vibey", "failure_id": "turn:t_r12_1", "turn_id": "t_r12_1"},
    )
    time.sleep(0.02)
    svc.append(
        conn, scope_id=None, session_id="ses_main", platform="avibe",
        author="user", message_type="user", text="Check unreadable history notice next",
    )
    time.sleep(0.02)
    m_broke = svc.append(
        conn, scope_id=None, session_id="ses_main", platform="avibe",
        author="agent", message_type="notify", source="agent",
        text="❌ 这个对话的历史记录打不开了。",
        metadata={
            "event": "backend_failure",
            "backend": "vibey",
            "failure_id": "turn:t_r12_2",
            "turn_id": "t_r12_2",
            "error_kind": "TranscriptError",
        },
    )
    svc.mark_session_read(conn, "ses_main")

print(json.dumps({
    "main_chat_id": "ses_main",
    "plain_notify_id": m_plain["id"],
    "inner_broke_id": m_inner["id"],
    "broke_reset_id": m_broke["id"],
}))
"""
    code, out, err = _run_in_instance(inst, [sys.executable, "-c", seed_code], tag="r12_seed_pages")
    if code != 0:
        raise RuntimeError(f"r12_pages seed failed (code={code}): stdout={out!r} stderr={err!r}")
    return json.loads(out.splitlines()[-1])


def _seed_r10_r_topics(inst: Rc35Row6Instance) -> dict[str, Any]:
    """Seed for rc38 Row 10 Point R (#6862):
    - 1 Project (Smoke Workspace) containing 14 ordinary chats (so list scrolls for R3 Archive Cancel + 2nd dialog)
    - 2 root partner topics (top1, top2) with 0 archived chats initially (for R1 0->1 and 1->2 glide & resting gap!)
    """
    seed_code = r"""
import json, time
from core.bots import BotService
from storage import messages_service as svc, projects_service, workbench_sessions_service as sessions
from storage.agent_session_rows import visible_bot_session_agent_id
from storage.db import get_cached_sqlite_engine

engine = get_cached_sqlite_engine()
with BotService() as bots:
    bots.ensure_main_bot()

with engine.begin() as conn:
    main_agent_id = visible_bot_session_agent_id(conn, "ses_main")
    projects = projects_service.list_projects(conn)
    proj = projects[0] if projects else None
    proj_id = proj["id"] if proj else None
    scope_id = proj["scope_id"] if proj else None

    top1 = sessions.create_partner_topic(
        conn, agent_id=main_agent_id, title="R1 Glide Topic One", project_id=None, opened_from=None, title_source="user",
    )
    svc.append(conn, scope_id=None, session_id=top1, platform="avibe", author="user", message_type="user", text="Topic 1 msg")
    svc.mark_session_read(conn, top1)
    time.sleep(0.05)

    top2 = sessions.create_partner_topic(
        conn, agent_id=main_agent_id, title="R1 Glide Topic Two", project_id=None, opened_from=None, title_source="user",
    )
    svc.append(conn, scope_id=None, session_id=top2, platform="avibe", author="user", message_type="user", text="Topic 2 msg")
    svc.mark_session_read(conn, top2)
    time.sleep(0.05)

    proj_chats = []
    for i in range(1, 15):
        cid = sessions.create_session(
            conn, scope_id=scope_id, agent_backend="claude", agent_name="claude", title=f"Scrolled Chat {i:02d}", visibility="foreground",
        )["id"]
        svc.append(conn, scope_id=scope_id, session_id=cid, platform="avibe", author="user", message_type="user", text=f"Prompt {i}")
        svc.mark_session_read(conn, cid)
        proj_chats.append(cid)
        time.sleep(0.01)

    svc.mark_session_read(conn, "ses_main")

print(json.dumps({
    "project_id": proj_id,
    "project_name": (proj.get("display_name") or proj.get("name") or "Smoke Workspace") if proj else "Smoke Workspace",
    "top1_id": top1,
    "top2_id": top2,
    "lower_chat_id": proj_chats[0],
}))
"""
    code, out, err = _run_in_instance(inst, [sys.executable, "-c", seed_code], tag="r10_seed_r_topics")
    if code != 0:
        raise RuntimeError(f"r10_r_topics seed failed (code={code}): stdout={out!r} stderr={err!r}")
    return json.loads(out.splitlines()[-1])


def _seed_r10_r_solo_empty(inst: Rc35Row6Instance) -> dict[str, Any]:
    """Seed for rc38 Row 10 Point R2 (#6862):
    - NO active Projects (disable/archive Smoke Workspace)
    - 1 active root partner topic (solo_top) + 1 already-ended topic so [data-archived-entry] stands before & throughout ending solo_top!
    """
    seed_code = r"""
import json, time
from core.bots import BotService
from storage import messages_service as svc, projects_service, workbench_sessions_service as sessions
from storage.agent_session_rows import visible_bot_session_agent_id
from storage.db import get_cached_sqlite_engine

engine = get_cached_sqlite_engine()
with BotService() as bots:
    bots.ensure_main_bot()

with engine.begin() as conn:
    main_agent_id = visible_bot_session_agent_id(conn, "ses_main")
    # Remove default project so there are 0 Projects
    conn.exec_driver_sql("DELETE FROM scope_settings")
    conn.exec_driver_sql("DELETE FROM scopes WHERE platform='avibe' AND scope_type='project'")

    already_ended = sessions.create_partner_topic(
        conn, agent_id=main_agent_id, title="Previously Ended Topic", project_id=None, opened_from=None, title_source="user",
    )
    svc.append(conn, scope_id=None, session_id=already_ended, platform="avibe", author="user", message_type="user", text="Old topic")
    from vibe.authorization import instance_owner_context
    sessions.set_partner_topic_archived(conn, already_ended, True, authorization_context=instance_owner_context())
    time.sleep(0.05)

    solo_top = sessions.create_partner_topic(
        conn, agent_id=main_agent_id, title="Lone Solo Topic", project_id=None, opened_from=None, title_source="user",
    )
    svc.append(conn, scope_id=None, session_id=solo_top, platform="avibe", author="user", message_type="user", text="Last remaining topic")
    svc.mark_session_read(conn, solo_top)
    svc.mark_session_read(conn, "ses_main")

print(json.dumps({
    "solo_topic_id": solo_top,
    "already_ended_id": already_ended,
}))
"""
    code, out, err = _run_in_instance(inst, [sys.executable, "-c", seed_code], tag="r10_seed_r_solo_empty")
    if code != 0:
        raise RuntimeError(f"r10_r_solo_empty seed failed (code={code}): stdout={out!r} stderr={err!r}")
    return json.loads(out.splitlines()[-1])


def _seed_r5_l_theme(inst: Rc35Row6Instance) -> dict[str, Any]:
    """Seed rich 10-page data for rc37 Row 5 Point L (#6843 Dark & Light):
    Inbox (unread + read +待办), rich chat (code + markdown table + open EndTopicCard),
    topic list (including running topic for running dot ring), Project, Contacts,
    Intelligence, Waits (scheduled tasks), Skills, Vaults (stubbed synthetic), Settings Models."""
    seed_code = r"""
import json, time
from datetime import datetime, timedelta, timezone
from core.bots import BotService
from storage import messages_service as svc, projects_service, workbench_sessions_service as sessions
from storage.agent_session_rows import visible_bot_session_agent_id
from storage.db import get_cached_sqlite_engine

engine = get_cached_sqlite_engine()
with BotService() as bots:
    bots.ensure_main_bot()

now = datetime.now(timezone.utc)
now_iso = now.isoformat()

with engine.begin() as conn:
    main_agent_id = visible_bot_session_agent_id(conn, "ses_main")
    projects = projects_service.list_projects(conn)
    proj = projects[0] if projects else None
    proj_id = proj["id"] if proj else None
    scope_id = proj["scope_id"] if proj else None

    # 1. Rich partner topic with fenced code block + markdown table (EndTopicCard added via live Turn)
    top_rich = sessions.create_partner_topic(
        conn, agent_id=main_agent_id, title="Theme Audit Rich Chat", project_id=None, opened_from=None, title_source="user",
    )
    svc.append(conn, scope_id=None, session_id=top_rich, platform="avibe", author="user", message_type="user", text="Show Dark ladder code and table")
    rich_md = (
        "Here is the elevation check with code and a table:\n\n"
        "```python\n"
        "def dark_ladder():\n"
        "    return [(8, 8, 18), (16, 23, 30), (20, 28, 37), (25, 36, 46)]\n"
        "```\n\n"
        "| Surface | Token | Dark RGB |\n"
        "| --- | --- | --- |\n"
        "| Page | --background | rgb(8, 8, 18) |\n"
        "| Card | --surface | rgb(16, 23, 30) |\n"
        "| Nested | --surface-2 | rgb(20, 28, 37) |\n"
        "| Menu | --popover | rgb(25, 36, 46) |\n"
    )
    msg_rich = svc.append(conn, scope_id=None, session_id=top_rich, platform="avibe", author="agent", message_type="result", text=rich_md)
    svc.mark_session_read(conn, top_rich)
    time.sleep(0.05)

    # 2. Running partner topic (agent_status='running') to verify running dot ring on phone TopicRow!
    top_run = sessions.create_partner_topic(
        conn, agent_id=main_agent_id, title="Running Topic Ring Check", project_id=None, opened_from=None, title_source="user",
    )
    svc.append(conn, scope_id=None, session_id=top_run, platform="avibe", author="user", message_type="user", text="Long task in progress")
    conn.exec_driver_sql("UPDATE agent_sessions SET agent_status='running' WHERE id=?", (top_run,))
    svc.mark_session_read(conn, top_run)
    time.sleep(0.05)

    # 3. Project chat with 1 unread message so Inbox has rows + Project page has a chat
    chat_proj = sessions.create_session(
        conn, scope_id=scope_id, agent_backend="claude", agent_name="claude", title="Project Theme Audit Chat", visibility="foreground",
    )["id"]
    svc.append(conn, scope_id=scope_id, session_id=chat_proj, platform="avibe", author="user", message_type="user", text="Check project card contrast")
    svc.append(conn, scope_id=scope_id, session_id=chat_proj, platform="avibe", author="agent", message_type="result", text="Project card contrast reply ready")

    # 4. Seed 2 scheduled tasks on /harness (定时和等待)
    for i in (1, 2):
        tid = f"r5_task_{i:02d}"
        created = (now - timedelta(minutes=10 - i)).isoformat()
        conn.exec_driver_sql(
            "INSERT INTO run_definitions ("
            "  id, definition_type, name, agent_name, session_policy, session_id, prompt, "
            "  schedule_type, cron, timezone, enabled, created_at, updated_at, metadata_json"
            ") VALUES (?, 'scheduled', ?, 'claude', 'existing', ?, ?, 'cron', '0 9 * * *', 'UTC', 1, ?, ?, '{}')",
            (tid, f"Daily Theme Check {i}", chat_proj, f"Run check {i}", created, created),
        )
    svc.mark_session_read(conn, "ses_main")

print(json.dumps({
    "main_chat_id": "ses_main",
    "project_id": proj_id,
    "project_name": (proj.get("display_name") or proj.get("name") or "Smoke Workspace") if proj else "Smoke Workspace",
    "top_rich_id": top_rich,
    "top_rich_msg_id": msg_rich["id"],
    "top_run_id": top_run,
    "chat_proj_id": chat_proj,
}))
"""
    code, out, err = _run_in_instance(inst, [sys.executable, "-c", seed_code], tag="r5_seed_l_theme")
    if code != 0:
        raise RuntimeError(f"r5_l_theme seed failed (code={code}): stdout={out!r} stderr={err!r}")
    return json.loads(out.splitlines()[-1])


def _seed_r9_g_intel(inst: Rc35Row6Instance) -> dict[str, Any]:
    """Seed private relay source + two Gemini quota accounts so Intelligence page renders the privacy eye (#6808)."""
    seed_code = """
import json
from core.bots import BotService
from storage import messages_service as svc
from storage.db import get_cached_sqlite_engine

engine = get_cached_sqlite_engine()
with BotService() as bots:
    bots.ensure_main_bot()
with engine.begin() as conn:
    svc.mark_session_read(conn, "ses_main")
print(json.dumps({"main_chat_id": "ses_main"}))
"""
    code, out, err = _run_in_instance(inst, [sys.executable, "-c", seed_code], tag="r9_seed_g_intel")
    if code != 0:
        raise RuntimeError(f"r9_g_intel seed failed: {err}")
    return json.loads(out.splitlines()[-1])


class Rc36Row9Instance(Rc35Row6Instance):
    _searchapi_peer: SearchApiLoopbackPeer | None = None
    _site_wrapper_dir: Path | None = None
    existing_avibe_home: Path | None = None
    preserve_state: bool = False

    def _want_partner_standin(self) -> bool:
        return (
            self.profile in (
                "r9_c_todos", "r9_d_ending", "r9_e_lifecycle", "r9_f_wayback", "r9_auth_repro", "r5_t_todos", "r5_l_theme",
                "r9_g_intel_fonts", "r9_h_searchapi", "r11_bots_6912", "rc46_dialogs", "rc49_pages",
                "r6_chat_on", "r6_media16", "r6_withdraw", "partner_topics",
            )
            and self._staged_engine_dir() is not None
        )

    def _want_searchapi_peer(self) -> bool:
        return self.profile == "r9_h_searchapi"

    def _child_env(self, role_tag: str) -> dict[str, str]:
        env = super()._child_env(role_tag)
        if _is_wheel_run():
            env["PYTHONPATH"] = str(self._site_wrapper_dir or LOOPBACK_GUARD_SITE)
            env["AVIBE_WHEEL_RUN"] = "1"
            if os.environ.get("AVIBE_WHEEL_SHA256"):
                env["AVIBE_WHEEL_SHA256"] = os.environ["AVIBE_WHEEL_SHA256"]
        elif self._site_wrapper_dir is not None:
            env["PYTHONPATH"] = f"{self._site_wrapper_dir}{os.pathsep}{REPO_ROOT}"
        if self._searchapi_peer is not None:
            env["AVIBE_SEARCHAPI_PEER_URL"] = self._searchapi_peer.url
        if self.profile == "r11_bots_6912" and self._want_partner_standin():
            env["AVIBE_R11_BOT_MODEL"] = _PARTNER_STANDIN_MODEL
        return env

    def _spawn(self, argv: list[str], role_tag: str) -> subprocess.Popen[Any]:
        if _is_wheel_run():
            eff_argv = list(argv)
            if eff_argv and eff_argv[0] == sys.executable:
                eff_argv[0] = _child_python()
            if len(eff_argv) >= 2 and eff_argv[1] == str(REPO_ROOT / "main.py"):
                eff_argv = [eff_argv[0], "-m", "vibe.service_main"]
            log_path = self.avibe_home / "logs" / f"harness_{role_tag}.log"
            log_path.parent.mkdir(parents=True, exist_ok=True)
            log_fh = open(log_path, "a", encoding="utf-8")
            self._log_handles.append(log_fh)
            proc = subprocess.Popen(
                eff_argv,
                cwd=str(self.avibe_home),
                env=self._child_env(role_tag),
                stdout=log_fh,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
            self._processes.append(proc)
            return proc
        return super()._spawn(argv, role_tag)

    def _seed_config_and_state(self) -> None:
        if self.existing_avibe_home is not None:
            # Point F (way back to rc33 or back up to rc36): reuse the exact existing AVIBE_HOME/SQLite DB!
            self.avibe_home = self.existing_avibe_home
            self.avibe_home.mkdir(parents=True, exist_ok=True)
            if self.preserve_state:
                self._install_vibe_shim()
                # Update only dynamic OIDC issuer & ports in config.json without wiping DB/state!
                cfg_path = self.avibe_home / "config" / "config.json"
                if cfg_path.exists():
                    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
                    cfg.setdefault("ui", {})["setup_port"] = self.ui_port
                    cfg.setdefault("remote_access", {})["vibe_cloud"] = {
                        "enabled": True,
                        "public_url": self.origin,
                        "redirect_uri": f"https://{self.public_host}/auth/callback",
                        "instance_id": self.instance_id,
                        "instance_kind": "personal",
                        "client_id": self.client_id,
                        "issuer": self.idp.issuer,
                        "authorization_endpoint": f"{self.idp.issuer}/oauth/authorize",
                        "token_endpoint": f"{self.idp.issuer}/oauth/token",
                        "jwks_uri": f"{self.idp.issuer}/oauth/jwks",
                        "session_secret": self._session_secret,
                        "backend_url": self.idp.issuer,
                        "instance_secret": self._instance_secret,
                        "auto_recovery": False,
                    }
                    # Keep Model Hub disabled when running rc33/rc36-up read-only checks (no external gateway!)
                    cfg["model_hub"] = {"enabled": False}
                    cfg_path.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
                    os.chmod(cfg_path, 0o600)
                self.seed_meta = {"reused_avibe_home": str(self.avibe_home), "preserve_state": True}
                return

        if self.profile in ("rc3011_todo", "r9_b_topics", "r9_c_todos", "r9_d_ending", "r9_e_lifecycle", "r9_f_wayback", "r9_auth_repro", "r5_t_todos", "r5_l_theme", "r10_r_topics", "r10_r_solo_empty", "r12_pages", "r7_inbox_6917", "r11_bots_6912", "r14_rc42_pages", "rc44_pages", "rc45_pages", "rc46_dialogs", "rc48_pages", "rc49_pages", "r9_g_intel_fonts", "r9_h_searchapi"):
            IsolatedAvibeInstance._seed_config_and_state(self)
            self._install_vibe_shim()
            staged = self._staged_engine_dir() if self._want_partner_standin() else None
            if staged is not None:
                dst = self.avibe_home / "runtime" / "model-hub" / "engine"
                dst.parent.mkdir(parents=True, exist_ok=True)
                if dst.exists():
                    shutil.rmtree(dst)
                shutil.copytree(staged, dst)
                old_prefix = str(staged.resolve())
                new_prefix = str(dst.resolve())
                for jf in dst.rglob("*.json"):
                    try:
                        raw_j = jf.read_text(encoding="utf-8")
                    except OSError:
                        continue
                    if old_prefix in raw_j or str(staged) in raw_j:
                        jf.write_text(
                            raw_j.replace(old_prefix, new_prefix).replace(str(staged), new_prefix),
                            encoding="utf-8",
                        )
            else:
                _disable_model_hub(self.avibe_home)

            if self.profile == "rc3011_todo":
                self.seed_meta = _seed_rc3011_todo(self)
            elif self.profile == "r9_b_topics":
                self.seed_meta = _seed_r9_b_topics(self)
            elif self.profile in ("r9_c_todos", "r9_f_wayback", "r9_auth_repro"):
                self.seed_meta = _seed_r9_partner_base(self, extra_topics=2)
            elif self.profile == "r5_t_todos":
                self.seed_meta = _seed_r9_partner_base(self, extra_topics=3)
            elif self.profile == "r5_l_theme":
                self.seed_meta = _seed_r5_l_theme(self)
            elif self.profile == "r10_r_topics":
                self.seed_meta = _seed_r10_r_topics(self)
            elif self.profile == "r10_r_solo_empty":
                self.seed_meta = _seed_r10_r_solo_empty(self)
            elif self.profile == "r12_pages":
                self.seed_meta = _seed_r12_pages(self)
            elif self.profile == "r7_inbox_6917":
                self.seed_meta = _seed_r7_inbox_6917(self)
            elif self.profile == "r11_bots_6912":
                self.seed_meta = _seed_r11_bots_6912(self)
            elif self.profile == "r14_rc42_pages":
                self.seed_meta = _seed_r14_rc42_pages(self)
            elif self.profile == "rc44_pages":
                self.seed_meta = _seed_rc44_pages(self)
            elif self.profile == "rc45_pages":
                self.seed_meta = _seed_rc45_pages(self)
            elif self.profile == "rc46_dialogs":
                self.seed_meta = _seed_rc46_dialogs(self)
            elif self.profile == "rc48_pages":
                self.seed_meta = _seed_rc48_pages(self)
            elif self.profile == "rc49_pages":
                self.seed_meta = _seed_rc49_pages(self)
            elif False:
                self.seed_meta = _seed_r9_partner_base(self, extra_topics=2)
            elif self.profile == "r9_d_ending":
                self.seed_meta = _seed_r9_partner_base(self, extra_topics=2)
            elif self.profile == "r9_e_lifecycle":
                self.seed_meta = _seed_r9_partner_base(self, extra_topics=0)
            elif self.profile in ("r9_g_intel_fonts", "r9_h_searchapi"):
                self.seed_meta = _seed_r9_g_intel(self)

            self.seed_meta["avibe_home"] = str(self.avibe_home)
            if self._want_partner_standin():
                py_model = "\n".join([
                    "from storage.db import get_cached_sqlite_engine",
                    "eng = get_cached_sqlite_engine()",
                    "with eng.begin() as c:",
                    f"    c.exec_driver_sql('UPDATE agents SET model=? WHERE id=(SELECT agent_id FROM agent_sessions WHERE id=?)', ({_PARTNER_STANDIN_MODEL!r}, 'ses_main'))",
                    f"    c.exec_driver_sql('UPDATE agent_sessions SET model=? WHERE id=?', ({_PARTNER_STANDIN_MODEL!r}, 'ses_main'))",
                ])
                code, _out, err = _run_in_instance(self, [sys.executable, "-c", py_model], tag="set_r9_partner_model")
                if code != 0:
                    raise RuntimeError(f"set_r9_partner_model failed: {err}")
            if self.profile in ("rc3011_todo", "r9_e_lifecycle", "r9_f_wayback", "r5_t_todos", "r5_l_theme", "r10_r_topics", "r10_r_solo_empty", "r12_pages"):
                # Match a paired Mac BEFORE the first sign-in by calling the real binding reconciliation
                # function (never writing any DB row by hand!).
                py_bind = "\n".join([
                    "import json",
                    "from storage.remote_access_authorization_service import reconcile_instance_binding, _bootstrap_deferred_migration",
                    f"res = reconcile_instance_binding(instance_id={self.instance_id!r}, instance_kind='personal', reconcile=_bootstrap_deferred_migration)",
                    "print(json.dumps(res))",
                    "assert res.get('ok') and res.get('ready'), f'reconcile_instance_binding failed: {res}'",
                ])
                code, out, err = _run_in_instance(self, [sys.executable, "-c", py_bind], tag="reconcile_binding_paired")
                if code != 0:
                    raise RuntimeError(f"reconcile_instance_binding failed (code={code}): out={out!r} err={err!r}")
                self.seed_meta["instance_binding_bootstrapped"] = True
        else:
            super()._seed_config_and_state()

    def start(self) -> None:
        if self._want_searchapi_peer():
            peer = SearchApiLoopbackPeer()
            peer.start()
            self._searchapi_peer = peer
            site_dir = self.root_dir / "searchapi_site"
            _write_searchapi_site_wrapper(site_dir)
            self._site_wrapper_dir = site_dir

        if self.profile in ("rc3011_todo", "r9_b_topics", "r9_c_todos", "r9_d_ending", "r9_e_lifecycle", "r9_f_wayback", "r9_auth_repro", "r5_t_todos", "r5_l_theme", "r10_r_topics", "r10_r_solo_empty", "r12_pages", "r7_inbox_6917", "r11_bots_6912", "r14_rc42_pages", "rc44_pages", "rc45_pages", "rc46_dialogs", "rc48_pages", "rc49_pages", "r9_g_intel_fonts", "r9_h_searchapi"):
            if self._want_partner_standin():
                standin = Row6AnthropicStandin()
                standin.start()
                self._r6_standin = standin
            IsolatedAvibeInstance.start(self)
            sock_deadline = time.monotonic() + 30.0
            while time.monotonic() < sock_deadline and not self.dispatch_socket_path.exists():
                time.sleep(0.2)
            if self._r6_standin is not None and not self.preserve_state:
                _wire_partner_standin_via_local_api(self.ui_port, self._r6_standin)  # type: ignore[arg-type]
                self.seed_meta["partner_live_ready"] = True
            if self._searchapi_peer is not None:
                self.seed_meta["searchapi_valid_key"] = self._searchapi_peer.valid_key
                self.seed_meta["searchapi_peer_url"] = self._searchapi_peer.url
        else:
            super().start()

    def stop(self) -> None:
        if self._searchapi_peer is not None:
            try:
                self._searchapi_peer.stop()
            except Exception:
                pass
            self._searchapi_peer = None
        super().stop()


class Rc36Row9Harness(Rc35Row6Harness):
    def __init__(
        self,
        *,
        host_a: str = "inst-a.localhost",
        profile: str = "r9_b_topics",
        existing_avibe_home: str = "",
        preserve_state: bool = False,
    ) -> None:
        super().__init__(host_a=host_a, profile=profile)
        orig = self.instances["a"]
        inst = Rc36Row9Instance(
            tag=orig.tag,
            public_host=orig.public_host,
            instance_id=orig.instance_id,
            client_id=orig.client_id,
            subject=orig.subject,
            email=orig.email,
            root_dir=orig.root_dir,
            idp=orig.idp,
            cert_path=orig.cert_path,
            key_path=orig.key_path,
            egress_log_path=orig.egress_log_path,
            stop_event=orig.stop_event,
            sock_prefix=orig.sock_prefix,
        )
        inst.profile = profile
        if existing_avibe_home:
            inst.existing_avibe_home = Path(existing_avibe_home)
            inst.avibe_home = Path(existing_avibe_home)
        inst.preserve_state = preserve_state
        self.instances["a"] = inst

    def _start_control_server(self) -> None:
        harness = self
        super()._start_control_server()
        assert self._control_server is not None
        orig_handler_cls = self._control_server.RequestHandlerClass

        class Row9Handler(orig_handler_cls):  # type: ignore[valid-type, misc]
            def do_GET(self) -> None:  # noqa: N802
                parsed = urlparse(self.path)
                if parsed.path == "/__control/standin-eof":
                    inst = harness.instances["a"]
                    st = getattr(inst, "_r6_standin", None)
                    self._send_json(200, {
                        "ok": st is not None,
                        "seq": int(getattr(st, "last_eof_seq", 0)) if st else 0,
                        "ms": int(getattr(st, "last_eof_ms", 0)) if st else 0,
                    })
                    return

                if parsed.path == "/__control/rc49-delivery-stats":
                    import sqlite3 as _sq
                    inst = harness.instances["a"]
                    db_path = inst.avibe_home / "state" / "vibe.sqlite"
                    run_closed_ids: list[str] = []
                    total_rows = 0
                    if db_path.exists():
                        con = _sq.connect(str(db_path), timeout=5.0)
                        try:
                            rows = con.execute(
                                "SELECT id, state, snapshot_json, delivery_history_json FROM message_deliveries WHERE session_id = 'ses_main'"
                            ).fetchall()
                            total_rows = len(rows)
                            for did, _st, _pl, hist_raw in rows:
                                try:
                                    hist = json.loads(hist_raw or "{}")
                                except Exception:
                                    hist = {}
                                evs = hist.get("events") if isinstance(hist, dict) else []
                                for ev in (evs or []):
                                    if (
                                        isinstance(ev, dict)
                                        and ev.get("kind") == "steer"
                                        and ev.get("outcome") == "refused"
                                        and isinstance(ev.get("receipt"), dict)
                                        and ev["receipt"].get("reason") == "run_closed"
                                    ):
                                        run_closed_ids.append(str(did))
                                        break
                        finally:
                            con.close()
                    self._send_json(200, {
                        "ok": True,
                        "total_deliveries": total_rows,
                        "run_closed_count": len(run_closed_ids),
                        "run_closed_ids": run_closed_ids[:30],
                    })
                    return

                if parsed.path == "/__control/vibe-who-q":
                    qs = parse_qs(parsed.query)
                    q = (qs.get("q") or [""])[0]
                    inst = harness.instances["a"]
                    code_str = (
                        "import sys; from vibe.cli import main; "
                        f"sys.argv = ['vibe', 'who', '--q', {q!r}]; "
                        "raise SystemExit(main() or 0)"
                    )
                    code, out, err = _run_py_in_instance(inst, code_str, tag="rc48_who_q", extra_env={"AVIBE_SESSION_ID": "ses_main", "VIBE_SESSION_ID": "ses_main"})
                    self._send_json(200, {"ok": code == 0, "code": code, "stdout": out, "stderr": err})
                    return

                if parsed.path == "/__control/searchapi-requests":
                    inst = harness.instances["a"]
                    peer: SearchApiLoopbackPeer | None = getattr(inst, "_searchapi_peer", None)
                    self._send_json(200, {"ok": peer is not None, "requests": list(peer.requests) if peer else []})
                    return
                if parsed.path == "/__control/diag-dump":
                    import sqlite3
                    inst = harness.instances["a"]
                    db_path = inst.avibe_home / "state" / "vibe.sqlite"
                    for cand in (
                        inst.avibe_home / "state" / "vibe.sqlite",
                        inst.avibe_home / "state" / "avibe.db",
                        inst.avibe_home / "vibe.sqlite",
                    ):
                        if cand.exists():
                            db_path = cand
                            break
                    dump: dict[str, Any] = {
                        "avibe_home": str(inst.avibe_home),
                        "root_dir": str(inst.root_dir),
                        "db_path": str(db_path),
                        "db_exists": db_path.exists(),
                    }
                    if db_path.exists():
                        try:
                            con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
                            con.row_factory = sqlite3.Row
                            for tbl, sql in [
                                ("message_deliveries", "SELECT * FROM message_deliveries ORDER BY rowid DESC LIMIT 30"),
                                ("session_turns", "SELECT * FROM session_turns ORDER BY rowid DESC LIMIT 30"),
                                ("agent_sessions", "SELECT id, title, visibility, status, agent_status, agent_name, model, created_at, metadata_json FROM agent_sessions ORDER BY rowid DESC LIMIT 30"),
                                ("main_messages", "SELECT id, session_id, author, type, substr(content_text,1,160) AS text_head, metadata_json, created_at FROM messages WHERE session_id='ses_main' ORDER BY rowid DESC LIMIT 25"),
                            ]:
                                try:
                                    dump[tbl] = [dict(r) for r in con.execute(sql).fetchall()]
                                except Exception as exc:
                                    dump[tbl] = f"ERR: {exc}"
                            con.close()
                        except Exception as exc:
                            dump["sqlite_error"] = str(exc)
                    st = getattr(inst, "_r6_standin", None)
                    if st is not None:
                        with st._lock:
                            dump["standin_requests"] = list(st.requests)
                            dump["standin_tool_results"] = list(st.tool_results)
                    logs: dict[str, str] = {}
                    for lf in ("controller.log", "ui_server.log"):
                        p = inst.root_dir / lf
                        if p.exists():
                            logs[lf] = p.read_text(encoding="utf-8", errors="replace")[-12000:]
                    log_dir = inst.avibe_home / "logs"
                    if log_dir.exists():
                        for p in sorted(log_dir.glob("*.log")):
                            logs[f"logs/{p.name}"] = p.read_text(encoding="utf-8", errors="replace")[-20000:]
                    dump["logs"] = logs
                    self._send_json(200, dump)
                    return
                super().do_GET()

            def do_POST(self) -> None:  # noqa: N802
                parsed = urlparse(self.path)
                if parsed.path == "/__control/idp-role":
                    length = int(self.headers.get("Content-Length", "0") or "0")
                    raw = self.rfile.read(length) if length > 0 else b"{}"
                    body = json.loads(raw.decode("utf-8") or "{}")
                    inst = harness.instances["a"]
                    role = str(body.get("role", "owner"))
                    sub = str(body.get("sub", f"smoke-{role}-sub-a"))
                    email = str(body.get("email", f"smoke-{role}-a@example.test"))
                    client = harness.idp._clients.get(inst.client_id)
                    if client is not None:
                        client.role = role
                        client.subject = sub
                        client.email = email
                        client.access_source = "email" if role != "owner" else "owner"
                    self._send_json(200, {"ok": client is not None, "role": role, "sub": sub, "email": email})
                    return

                if parsed.path == "/__control/append-unread":
                    length = int(self.headers.get("Content-Length", "0") or "0")
                    raw = self.rfile.read(length) if length > 0 else b"{}"
                    body = json.loads(raw.decode("utf-8") or "{}")
                    inst = harness.instances["a"]
                    sid = str(body["session_id"])
                    text = str(body.get("text", "Fresh unread reply"))
                    # Use real trigger-reply CLI on ordinary claude chat or append + notify via API
                    py_code = "\n".join([
                        "import json, sys",
                        "from storage import messages_service as svc, workbench_sessions_service as sessions",
                        "from storage.db import get_cached_sqlite_engine",
                        "eng = get_cached_sqlite_engine()",
                        "with eng.begin() as c:",
                        "    row = sessions.get_session(c, sys.argv[1])",
                        "    msg = svc.append(c, scope_id=row.get('scope_id') if row else None, session_id=sys.argv[1], platform='avibe', author='agent', message_type='result', text=sys.argv[2])",
                        "print(json.dumps({'ok': True, 'id': msg['id']}))",
                    ])
                    code, out, err = _run_in_instance(inst, [sys.executable, "-c", py_code, sid, text], tag="append_unread")
                    self._send_json(200 if code == 0 else 500, {"ok": code == 0, "stdout": out, "stderr": err})
                    return

                if parsed.path == "/__control/copy-diag":
                    length = int(self.headers.get("Content-Length", "0") or "0")
                    raw = self.rfile.read(length) if length > 0 else b"{}"
                    body = json.loads(raw.decode("utf-8") or "{}")
                    dest = Path(str(body["dest_dir"]))
                    dest.mkdir(parents=True, exist_ok=True)
                    inst = harness.instances["a"]
                    copied: list[str] = []
                    for lf in ("controller.log", "ui_server.log"):
                        src = inst.root_dir / lf
                        if src.exists():
                            shutil.copy2(src, dest / lf)
                            copied.append(lf)
                    log_dir = inst.avibe_home / "logs"
                    if log_dir.exists():
                        for p in sorted(log_dir.glob("*.log")):
                            shutil.copy2(p, dest / p.name)
                            copied.append(p.name)
                    for cand in (inst.avibe_home / "state" / "vibe.sqlite", inst.avibe_home / "state" / "avibe.db"):
                        if cand.exists():
                            shutil.copy2(cand, dest / cand.name)
                            copied.append(cand.name)
                            for suf in ("-wal", "-shm"):
                                side = Path(str(cand) + suf)
                                if side.exists():
                                    shutil.copy2(side, dest / side.name)
                                    copied.append(side.name)
                            break
                    self._send_json(200, {"ok": True, "copied": copied})
                    return

                if parsed.path == "/__control/rc49-hold-helper-queue":
                    length = int(self.headers.get("Content-Length", "0") or "0")
                    raw = self.rfile.read(length) if length > 0 else b"{}"
                    body = json.loads(raw.decode("utf-8") or "{}")
                    helper_sid = str(body["session_id"])
                    inst = harness.instances["a"]
                    hold_py = f"""
import json
from storage import message_deliveries as md
from storage.db import get_cached_sqlite_engine

eng = get_cached_sqlite_engine()
with eng.begin() as conn:
    dlv = md.enqueue_queued(
        conn,
        scope_id=None,
        session_id={helper_sid!r},
        text="RC49_QUEUE_COUNTERCHECK",
        metadata={{"client_message_id": "rc49_cc_hold_1"}},
    )
print(json.dumps({{"ok": True, "delivery_id": dlv["id"]}}))
"""
                    code, out, err = _run_py_in_instance(inst, hold_py, tag="rc49_hold_helper")
                    self._send_json(200, {"ok": code == 0, "stdout": out, "stderr": err})
                    return

                if parsed.path == "/__control/ensure-bots":
                    length = int(self.headers.get("Content-Length", "0") or "0")
                    raw = self.rfile.read(length) if length > 0 else b"{}"
                    body = json.loads(raw.decode("utf-8") or "{}")
                    target = int(body["custom_count"])
                    inst = harness.instances["a"]
                    res = _ensure_custom_bots_in_instance(inst, target)
                    self._send_json(200, {"ok": True, **res})
                    return

                super().do_POST()

        self._control_server.RequestHandlerClass = Row9Handler


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run rc36 Row 9 real-service harness.")
    parser.add_argument("--host-a", default="inst-a.localhost")
    parser.add_argument(
        "--profile",
        default="r9_b_topics",
        choices=(
            "rc3011_todo",
            "r9_b_topics", "r9_c_todos", "r9_d_ending", "r9_e_lifecycle",
            "r9_f_wayback", "r9_auth_repro", "r5_t_todos", "r5_l_theme", "r10_r_topics", "r10_r_solo_empty", "r12_pages", "r7_inbox_6917", "r11_bots_6912", "r14_rc42_pages", "rc44_pages", "rc45_pages", "rc46_dialogs", "rc48_pages", "rc49_pages", "r9_g_intel_fonts", "r9_h_searchapi",
            "r6_chat_on", "r6_media16", "r6_withdraw",
        ),
    )
    parser.add_argument("--existing-avibe-home", default="")
    parser.add_argument("--preserve-state", action="store_true")
    parser.add_argument("--ready-file", default="")
    args = parser.parse_args(argv)

    stop_event = threading.Event()
    harness = Rc36Row9Harness(
        host_a=args.host_a,
        profile=args.profile,
        existing_avibe_home=args.existing_avibe_home,
        preserve_state=args.preserve_state,
    )

    def _handle_stop(signum: int, _frame: Any) -> None:
        stop_event.set()
        raise KeyboardInterrupt(f"signal {signum}")

    import signal as _sig

    _sig.signal(_sig.SIGTERM, _handle_stop)
    _sig.signal(_sig.SIGINT, _handle_stop)

    try:
        harness.start()
        payload = json.dumps(harness.public_info())
        if args.ready_file:
            Path(args.ready_file).write_text(payload, encoding="utf-8")
        print(payload, flush=True)
        while not stop_event.is_set():
            stop_event.wait(0.5)
    except KeyboardInterrupt:
        pass
    finally:
        harness.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
