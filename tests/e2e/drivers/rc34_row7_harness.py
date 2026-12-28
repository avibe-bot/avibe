"""Scratch real-service harness for rc34 Row 7 (Points 1-6) verification.

Subclasses BrowserMainFlowHarness / IsolatedAvibeInstance without modifying any product file.
Supports three clean seeding profiles via --profile:
  - general (Points 1, 2, 5, 6): Contacts partners (letters_released=False), 3 Run Detail runs
    (said a word / said nothing / legacy result_text), # mention targets (partner topic, ordinary
    chat, long title), and 4 real /api/media files (txt, png, wav, zip) via rewrite_agent_media.
  - waits (Point 3): 174 enabled task definitions (6 pages) + 1 ordinary chat in Smoke Workspace.
  - inbox3 (Point 4): exactly 3 unread chats so /inbox tab Unread has cleanly 3 rows.
"""

from __future__ import annotations

import argparse
import json
import os
import signal
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

REPO_ROOT = Path(__file__).resolve().parents[3]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from tests.e2e.drivers.browser_main_flow_harness import (  # noqa: E402
    BrowserMainFlowHarness,
    IsolatedAvibeInstance,
)
from tests.fixtures.device_test_helpers import (  # noqa: E402
    register_owned_process,
    unregister_owned_process,
)


def _run_in_instance(
    inst: IsolatedAvibeInstance,
    argv: list[str],
    *,
    tag: str,
    stdin_text: str | None = None,
    extra_env: dict[str, str] | None = None,
    timeout: float = 30.0,
) -> tuple[int, str, str]:
    env = inst._child_env(tag)
    if extra_env:
        env.update(extra_env)
    proc = subprocess.Popen(
        argv,
        cwd=str(REPO_ROOT),
        env=env,
        stdin=subprocess.PIPE if stdin_text is not None else subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    register_owned_process(proc, founded_group=True)
    inst._processes.append(proc)
    try:
        stdout_text, stderr_text = proc.communicate(input=stdin_text, timeout=timeout)
    finally:
        unregister_owned_process(proc)
        if proc in inst._processes:
            inst._processes.remove(proc)
    return proc.returncode, stdout_text, stderr_text


def _disable_model_hub(avibe_home: Path) -> None:
    config_path = avibe_home / "config" / "config.json"
    data = json.loads(config_path.read_text(encoding="utf-8"))
    hub = dict(data.get("model_hub") or {})
    hub["enabled"] = False
    hub["runtime_default_applied"] = True
    data["model_hub"] = hub
    config_path.write_text(json.dumps(data, indent=2), encoding="utf-8")
    os.chmod(config_path, 0o600)


def _seed_general(inst: IsolatedAvibeInstance) -> dict[str, Any]:
    seed_code = f"""
import hashlib, json, struct, wave, zipfile, zlib
from datetime import datetime, timezone
from pathlib import Path
from core.bots import BotService
from core.workbench_media import rewrite_agent_media
from storage import messages_service as svc, projects_service, topic_list_setting, workbench_sessions_service as sessions
from storage.agent_session_rows import visible_bot_session_agent_id
from storage.db import get_cached_sqlite_engine

now = datetime.now(timezone.utc).isoformat()
work_dir = Path({str(inst.work_dir)!r})
media_dir = work_dir / "rc34_media"
media_dir.mkdir(parents=True, exist_ok=True)

# Real 4 files for Point 6: text, valid PNG, valid WAV, valid ZIP
txt_path = media_dir / "sample-notes.txt"
txt_bytes = b"Hello from rc34 real-service file card verification!\\nSecond line of sample notes.\\n"
txt_path.write_bytes(txt_bytes)

def make_png(w: int, h: int) -> bytes:
    def chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
    raw = bytearray()
    for y in range(h):
        raw.append(0)
        for x in range(w):
            raw.extend((40 + (x % 180), 160, 120 + (y % 100), 255))
    return (
        b"\\x89PNG\\r\\n\\x1a\\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 6, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(bytes(raw)))
        + chunk(b"IEND", b"")
    )

png_path = media_dir / "sample-photo.png"
png_bytes = make_png(120, 80)
png_path.write_bytes(png_bytes)

wav_path = media_dir / "sample-tone.wav"
with wave.open(str(wav_path), "wb") as wf:
    wf.setnchannels(1)
    wf.setsampwidth(2)
    wf.setframerate(8000)
    wf.writeframes(b"\\x00\\x00\\x20\\x10\\x00\\x00\\xe0\\xef" * 500)
wav_bytes = wav_path.read_bytes()

zip_path = media_dir / "sample-bundle.zip"
with zipfile.ZipFile(str(zip_path), "w", compression=zipfile.ZIP_DEFLATED) as zf:
    zf.writestr("inside.txt", "Packed inside sample-bundle.zip for rc34 verification\\n")
zip_bytes = zip_path.read_bytes()

def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()

engine = get_cached_sqlite_engine()
topic_list_setting.apply(engine, {{"enabled": True}})
with BotService() as bots:
    bots.ensure_main_bot()
    helper_bot = bots.create_bot(
        display_name="Helper Partner",
        handle="helper",
        role="Assists with rc34 contacts check",
    )

with engine.begin() as conn:
    main_agent_id = visible_bot_session_agent_id(conn, "ses_main")
    if not main_agent_id:
        raise RuntimeError("main bot agent_id not found")
    projects = projects_service.list_projects(conn)
    smoke_scope_id = projects[0]["scope_id"] if projects else None

    # Point 2: 3 succeeded Runs (a: said a word in its chat, b: said nothing, c: legacy result_text)
    chat_run = sessions.create_session(
        conn,
        scope_id=smoke_scope_id,
        agent_backend="claude",
        agent_name="claude",
        title="Run Speech Target Chat",
        visibility="foreground",
    )["id"]
    user_msg = svc.append(conn, scope_id=smoke_scope_id, session_id=chat_run, platform="avibe", author="user", message_type="user", text="Please run the check")
    user_msg_id = user_msg["id"]
    said_msg = svc.append(conn, scope_id=smoke_scope_id, session_id=chat_run, platform="avibe", author="agent", message_type="result", text="Spoken answer from run A")
    said_msg_id = said_msg["id"]
    svc.mark_session_read(conn, chat_run)

    for deliv_id, turn_id in (("deliv_word", "turn_word"), ("deliv_nothing", "turn_nothing")):
        conn.exec_driver_sql(
            "INSERT INTO message_deliveries (id, session_id, message_id, priority, state, snapshot_sha256, dispatch_sha256, turn_id, turn_role, turn_position, submitted_at, updated_at, materialized_at) "
            "VALUES (?, ?, ?, 'p1', 'accepted', 'a', 'a', ?, 'initial', 0, ?, ?, ?)",
            (deliv_id, chat_run, user_msg_id, turn_id, now, now, now),
        )
        conn.exec_driver_sql(
            "INSERT INTO session_turns (id, session_id, initial_delivery_id, state, backend, start_attempt_id, start_receipt_outcome, dispatch_text, dispatch_sha256, terminal_outcome, terminal_evidence_json, created_at, updated_at, started_at, terminal_at) "
            "VALUES (?, ?, ?, 'terminal', 'claude', ?, 'accepted', 'Do it', 'a', 'completed', ?, ?, ?, ?, ?)",
            (turn_id, chat_run, deliv_id, f"att_{{turn_id}}", json.dumps({{"speaks_by_send": True}}), now, now, now, now),
        )

    conn.exec_driver_sql(
        "INSERT INTO agent_messages (number, sender_session_id, receiver_session_id, wished, reply_wanted, created_at, room_message_id, sender_turn_id) "
        "VALUES (501, ?, ?, 'now', 0, ?, ?, ?)",
        (chat_run, chat_run, now, said_msg_id, "turn_word"),
    )

    conn.exec_driver_sql(
        "INSERT INTO agent_runs (id, run_type, status, source_kind, agent_name, agent_backend, session_id, result_text, created_at, started_at, completed_at, updated_at, metadata_json) "
        "VALUES ('run_said_word', 'agent_run', 'succeeded', 'agent', 'claude', 'claude', ?, NULL, ?, ?, ?, ?, ?)",
        (chat_run, now, now, now, now, json.dumps({{"turn_id": "turn_word"}})),
    )
    conn.exec_driver_sql(
        "INSERT INTO agent_runs (id, run_type, status, source_kind, agent_name, agent_backend, session_id, result_text, created_at, started_at, completed_at, updated_at, metadata_json) "
        "VALUES ('run_said_nothing', 'agent_run', 'succeeded', 'agent', 'claude', 'claude', ?, NULL, ?, ?, ?, ?, ?)",
        (chat_run, now, now, now, now, json.dumps({{"turn_id": "turn_nothing"}})),
    )
    conn.exec_driver_sql(
        "INSERT INTO agent_runs (id, run_type, status, source_kind, agent_name, agent_backend, session_id, result_text, created_at, started_at, completed_at, updated_at, metadata_json) "
        "VALUES ('run_legacy_text', 'agent_run', 'succeeded', 'agent', 'claude', 'claude', ?, 'Legacy summary output from run C', ?, ?, ?, ?, '{{}}')",
        (chat_run, now, now, now, now),
    )

    # Point 5: # mention targets (partner topic, ordinary chat, long title chat) + composer playground chat
    mention_partner_topic = sessions.create_partner_topic(
        conn,
        agent_id=main_agent_id,
        title="ZZ Alpha Partner Topic",
        project_id=None,
        opened_from=None,
        title_source="user",
    )
    svc.append(conn, scope_id=None, session_id=mention_partner_topic, platform="avibe", author="agent", message_type="result", text="Partner mention target body")
    svc.mark_session_read(conn, mention_partner_topic)

    mention_ordinary_chat = sessions.create_session(
        conn,
        scope_id=smoke_scope_id,
        agent_backend="claude",
        agent_name="claude",
        title="ZZ Alpha Ordinary Chat",
        visibility="foreground",
    )["id"]
    svc.append(conn, scope_id=smoke_scope_id, session_id=mention_ordinary_chat, platform="avibe", author="agent", message_type="result", text="Ordinary mention target body")
    svc.mark_session_read(conn, mention_ordinary_chat)

    mention_long_title = "ZZ Alpha Extremely Long Conversation Title That Must Truncate Cleanly Without Overflowing Narrow 390px Phone Screen"
    mention_long_chat = sessions.create_session(
        conn,
        scope_id=smoke_scope_id,
        agent_backend="claude",
        agent_name="claude",
        title=mention_long_title,
        visibility="foreground",
    )["id"]
    svc.append(conn, scope_id=smoke_scope_id, session_id=mention_long_chat, platform="avibe", author="agent", message_type="result", text="Long title target body")
    svc.mark_session_read(conn, mention_long_chat)

    mention_composer_chat = sessions.create_session(
        conn,
        scope_id=smoke_scope_id,
        agent_backend="claude",
        agent_name="claude",
        title="Composer Mention Playground",
        visibility="foreground",
    )["id"]
    svc.append(conn, scope_id=smoke_scope_id, session_id=mention_composer_chat, platform="avibe", author="agent", message_type="result", text="Ready for hash mentions")
    svc.mark_session_read(conn, mention_composer_chat)

    # Point 6: Chat with 4 real /api/media files via rewrite_agent_media
    chat_files = sessions.create_session(
        conn,
        scope_id=smoke_scope_id,
        agent_backend="claude",
        agent_name="claude",
        title="Media File Cards Chat",
        visibility="foreground",
    )["id"]
    raw_md = "\\n\\n".join([
        "Here are all four files for verification:",
        f"[sample-notes.txt](file://{{txt_path}})",
        f"![sample-photo.png](file://{{png_path}})",
        f"[sample-tone.wav](file://{{wav_path}})",
        f"[sample-bundle.zip](file://{{zip_path}})",
    ])
    rewritten_md = rewrite_agent_media(conn, scope_id=smoke_scope_id, session_id=chat_files, text=raw_md)
    svc.append(conn, scope_id=smoke_scope_id, session_id=chat_files, platform="avibe", author="user", message_type="user", text="Send me the four test files")
    svc.append(conn, scope_id=smoke_scope_id, session_id=chat_files, platform="avibe", author="agent", message_type="result", text=rewritten_md)
    svc.mark_session_read(conn, chat_files)

print(json.dumps({{
    "smoke_scope_id": smoke_scope_id,
    "helper_handle": helper_bot.handle,
    "helper_name": helper_bot.display_name,
    "chat_run": chat_run,
    "said_msg_id": said_msg_id,
    "runs": {{
        "word": "run_said_word",
        "nothing": "run_said_nothing",
        "legacy": "run_legacy_text",
    }},
    "mentions": {{
        "composer_chat": mention_composer_chat,
        "partner_topic": mention_partner_topic,
        "ordinary_chat": mention_ordinary_chat,
        "long_chat": mention_long_chat,
        "long_title": mention_long_title,
    }},
    "files": {{
        "chat_id": chat_files,
        "rewritten_has_media": "/api/media/" in rewritten_md,
        "txt": {{"name": "sample-notes.txt", "size": len(txt_bytes), "sha256": sha256_hex(txt_bytes)}},
        "png": {{"name": "sample-photo.png", "size": len(png_bytes), "sha256": sha256_hex(png_bytes)}},
        "wav": {{"name": "sample-tone.wav", "size": len(wav_bytes), "sha256": sha256_hex(wav_bytes)}},
        "zip": {{"name": "sample-bundle.zip", "size": len(zip_bytes), "sha256": sha256_hex(zip_bytes)}},
    }},
}}))
"""
    code, out, err = _run_in_instance(inst, [sys.executable, "-c", seed_code], tag="rc34_seed_general")
    if code != 0:
        raise RuntimeError(f"rc34 general seed failed (code={code}): stdout={out!r} stderr={err!r}")
    return json.loads(out.splitlines()[-1])


def _seed_waits(inst: IsolatedAvibeInstance) -> dict[str, Any]:
    seed_code = """
import json
from datetime import datetime, timedelta, timezone
from core.bots import BotService
from storage import messages_service as svc, projects_service, topic_list_setting, workbench_sessions_service as sessions
from storage.db import get_cached_sqlite_engine

engine = get_cached_sqlite_engine()
topic_list_setting.apply(engine, {"enabled": True})
with BotService() as bots:
    bots.ensure_main_bot()

now = datetime.now(timezone.utc)
now_iso = now.isoformat()

with engine.begin() as conn:
    projects = projects_service.list_projects(conn)
    smoke_scope_id = projects[0]["scope_id"] if projects else None

    ordinary_chat = sessions.create_session(
        conn,
        scope_id=smoke_scope_id,
        agent_backend="claude",
        agent_name="claude",
        title="Waits Silence Ordinary Chat",
        visibility="foreground",
    )["id"]
    svc.append(conn, scope_id=smoke_scope_id, session_id=ordinary_chat, platform="avibe", author="agent", message_type="result", text="Ordinary chat ready")
    svc.mark_session_read(conn, ordinary_chat)

    # Seed 174 enabled scheduled task rows (6 pages at 30/page) in run_definitions
    for i in range(1, 175):
        tid = f"task_{i:03d}"
        created = (now - timedelta(minutes=200 - i)).isoformat()
        conn.exec_driver_sql(
            "INSERT INTO run_definitions ("
            "  id, definition_type, name, agent_name, session_policy, session_id, prompt, "
            "  schedule_type, cron, timezone, enabled, created_at, updated_at, metadata_json"
            ") VALUES (?, 'scheduled', ?, 'claude', 'existing', ?, ?, 'cron', '0 9 * * *', 'UTC', 1, ?, ?, '{}')",
            (tid, f"Scheduled smoke wait {i:03d}", ordinary_chat, f"SMOKE_PROBE_TASK_{i:03d}", created, created),
        )

print(json.dumps({
    "smoke_scope_id": smoke_scope_id,
    "ordinary_chat": ordinary_chat,
    "task_count": 174,
    "trigger_task_id": "task_001",
}))
"""
    code, out, err = _run_in_instance(inst, [sys.executable, "-c", seed_code], tag="rc34_seed_waits")
    if code != 0:
        raise RuntimeError(f"rc34 waits seed failed (code={code}): stdout={out!r} stderr={err!r}")
    return json.loads(out.splitlines()[-1])


def _seed_inbox3(inst: IsolatedAvibeInstance) -> dict[str, Any]:
    seed_code = """
import json
from core.bots import BotService
from storage import messages_service as svc, projects_service, topic_list_setting, workbench_sessions_service as sessions
from storage.db import get_cached_sqlite_engine

engine = get_cached_sqlite_engine()
topic_list_setting.apply(engine, {"enabled": True})
with BotService() as bots:
    bots.ensure_main_bot()

with engine.begin() as conn:
    projects = projects_service.list_projects(conn)
    smoke_scope_id = projects[0]["scope_id"] if projects else None
    ids = []
    for label in ("Unread Row Bottom", "Unread Row Middle", "Unread Row Top"):
        sid = sessions.create_session(
            conn,
            scope_id=smoke_scope_id,
            agent_backend="claude",
            agent_name="claude",
            title=label,
            visibility="foreground",
        )["id"]
        svc.append(conn, scope_id=smoke_scope_id, session_id=sid, platform="avibe", author="user", message_type="user", text=f"Prompt for {label}")
        svc.append(conn, scope_id=smoke_scope_id, session_id=sid, platform="avibe", author="agent", message_type="result", text=f"Reply for {label}")
        ids.append(sid)

print(json.dumps({
    "smoke_scope_id": smoke_scope_id,
    "unread_bottom": ids[0],
    "unread_middle": ids[1],
    "unread_top": ids[2],
}))
"""
    code, out, err = _run_in_instance(inst, [sys.executable, "-c", seed_code], tag="rc34_seed_inbox3")
    if code != 0:
        raise RuntimeError(f"rc34 inbox3 seed failed (code={code}): stdout={out!r} stderr={err!r}")
    return json.loads(out.splitlines()[-1])


def _seed_partner_topics(inst: IsolatedAvibeInstance, *, topics_enabled: bool = True) -> dict[str, Any]:
    seed_code = f"""
import json, time
from core.bots import BotService
from storage import messages_service as svc, projects_service, topic_list_setting, workbench_sessions_service as sessions
from storage.agent_session_rows import visible_bot_session_agent_id
from storage.db import get_cached_sqlite_engine

engine = get_cached_sqlite_engine()
topic_list_setting.apply(engine, {{"enabled": True}})
with BotService() as bots:
    bots.ensure_main_bot()
    helper_bot = bots.create_bot(
        display_name="Helper No Topics",
        handle="helper",
        role="Partner without any topics for Point 7",
    )

with engine.begin() as conn:
    main_agent_id = visible_bot_session_agent_id(conn, "ses_main")
    if not main_agent_id:
        raise RuntimeError("main bot agent_id not found")
    # Keep main bot as vibey so _visible_bot_sessions() and create_partner_topic() stay intact.
    projects = projects_service.list_projects(conn)
    smoke_scope_id = projects[0]["scope_id"] if projects else None

    topics = []
    for idx in range(1, 6):
        title = f"Partner Topic {{idx:02d}}"
        tid = sessions.create_partner_topic(
            conn,
            agent_id=main_agent_id,
            title=title,
            project_id=None,
            opened_from=None,
            title_source="user",
        )
        svc.append(conn, scope_id=None, session_id=tid, platform="avibe", author="user", message_type="user", text=f"Question {{idx:02d}}")
        svc.append(conn, scope_id=None, session_id=tid, platform="avibe", author="agent", message_type="result", text=f"Latest words in topic {{idx:02d}}")
        if idx != 4:
            svc.mark_session_read(conn, tid)
        topics.append({{"id": tid, "title": title, "unread": 1 if idx == 4 else 0}})
        time.sleep(0.05)

    ended_id = sessions.create_partner_topic(
        conn,
        agent_id=main_agent_id,
        title="Partner Ended Topic",
        project_id=None,
        opened_from=None,
        title_source="user",
    )
    svc.append(conn, scope_id=None, session_id=ended_id, platform="avibe", author="agent", message_type="result", text="Ended topic answer")
    svc.mark_session_read(conn, ended_id)
    sessions.archive_session(conn, ended_id)

if not {topics_enabled!r}:
    topic_list_setting.apply(engine, {{"enabled": False}})

print(json.dumps({{
    "smoke_scope_id": smoke_scope_id,
    "topics_enabled": {topics_enabled!r},
    "helper_handle": helper_bot.handle,
    "helper_name": helper_bot.display_name,
    "topics_oldest_to_newest": topics,
    "ended_topic": {{"id": ended_id, "title": "Partner Ended Topic"}},
}}))
"""
    code, out, err = _run_in_instance(inst, [sys.executable, "-c", seed_code], tag="rc34_seed_partner_topics")
    if code != 0:
        raise RuntimeError(f"rc34 partner_topics seed failed (code={code}): stdout={out!r} stderr={err!r}")
    return json.loads(out.splitlines()[-1])


def _seed_quoting(inst: IsolatedAvibeInstance) -> dict[str, Any]:
    seed_code = f"""
import json, struct, zlib
from pathlib import Path
from core.bots import BotService
from core.workbench_media import rewrite_agent_media
from storage import messages_service as svc, projects_service, topic_list_setting, workbench_sessions_service as sessions
from storage.db import get_cached_sqlite_engine

work_dir = Path({str(inst.work_dir)!r})
media_dir = work_dir / "rc34_quote_media"
media_dir.mkdir(parents=True, exist_ok=True)

def make_png(w: int, h: int) -> bytes:
    def chunk(tag: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
    raw = bytearray()
    for y in range(h):
        raw.append(0)
        for x in range(w):
            raw.extend((80, 140 + (x % 90), 200, 255))
    return (
        b"\\x89PNG\\r\\n\\x1a\\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 6, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(bytes(raw)))
        + chunk(b"IEND", b"")
    )

png_path = media_dir / "quote-photo.png"
png_path.write_bytes(make_png(100, 70))
doc_path = media_dir / "quote-doc.txt"
doc_path.write_bytes(b"Attached document for quote test.\\n")

engine = get_cached_sqlite_engine()
topic_list_setting.apply(engine, {{"enabled": True}})
with BotService() as bots:
    bots.ensure_main_bot()

with engine.begin() as conn:
    projects = projects_service.list_projects(conn)
    smoke_scope_id = projects[0]["scope_id"] if projects else None

    chat_id = sessions.create_session(
        conn,
        scope_id=smoke_scope_id,
        agent_backend="claude",
        agent_name="claude",
        title="Quoting Verification Chat",
        visibility="foreground",
    )["id"]

    svc.append(conn, scope_id=smoke_scope_id, session_id=chat_id, platform="avibe", author="user", message_type="user", text="Tell me about the release")
    msg_whole = svc.append(
        conn,
        scope_id=smoke_scope_id,
        session_id=chat_id,
        platform="avibe",
        author="agent",
        message_type="result",
        text="Alpha lead sentence from partner. Beta picked sentence for partial quote.",
    )
    # Filler rows so jumping back up to msg_whole scrolls meaningfully
    for i in range(1, 10):
        svc.append(conn, scope_id=smoke_scope_id, session_id=chat_id, platform="avibe", author="user", message_type="user", text=f"Filler question {{i}}")
        svc.append(conn, scope_id=smoke_scope_id, session_id=chat_id, platform="avibe", author="agent", message_type="result", text=f"Filler answer {{i}} with enough words to separate the first reply from the bottom of the transcript.")

    img_md = rewrite_agent_media(conn, scope_id=smoke_scope_id, session_id=chat_id, text=f"![](file://{{png_path}})")
    msg_img = svc.append(conn, scope_id=smoke_scope_id, session_id=chat_id, platform="avibe", author="agent", message_type="result", text=img_md)

    file_md = rewrite_agent_media(conn, scope_id=smoke_scope_id, session_id=chat_id, text=f"[quote-doc.txt](file://{{doc_path}})")
    msg_file = svc.append(conn, scope_id=smoke_scope_id, session_id=chat_id, platform="avibe", author="agent", message_type="result", text=file_md)

    svc.mark_session_read(conn, chat_id)

print(json.dumps({{
    "smoke_scope_id": smoke_scope_id,
    "chat_id": chat_id,
    "msg_whole_id": msg_whole["id"],
    "msg_whole_text": "Alpha lead sentence from partner. Beta picked sentence for partial quote.",
    "picked_sentence": "Beta picked sentence for partial quote.",
    "msg_img_id": msg_img["id"],
    "msg_file_id": msg_file["id"],
    "file_name": "quote-doc.txt",
}}))
"""
    code, out, err = _run_in_instance(inst, [sys.executable, "-c", seed_code], tag="rc34_seed_quoting")
    if code != 0:
        raise RuntimeError(f"rc34 quoting seed failed (code={code}): stdout={out!r} stderr={err!r}")
    return json.loads(out.splitlines()[-1])


class Rc34Row7Instance(IsolatedAvibeInstance):
    profile: str = "general"
    seed_meta: dict[str, Any] = {}

    def _seed_config_and_state(self) -> None:
        super()._seed_config_and_state()
        _disable_model_hub(self.avibe_home)
        # Record every literal prompt received by fake-claude into prompts.jsonl (zero product files touched)
        fc_text = self.fake_claude_path.read_text(encoding="utf-8")
        needle = 'user_text = _extract_user_text(message)'
        if needle in fc_text and 'prompts.jsonl' not in fc_text:
            fc_text = fc_text.replace(
                needle,
                needle + '\n            with open(STATE_DIR / "prompts.jsonl", "a", encoding="utf-8") as _pf:\n                _pf.write(json.dumps(user_text) + "\\n")',
                1,
            )
            self.fake_claude_path.write_text(fc_text, encoding="utf-8")
        if self.profile == "general":
            self.seed_meta = _seed_general(self)
        elif self.profile == "waits":
            self.seed_meta = _seed_waits(self)
        elif self.profile == "inbox3":
            self.seed_meta = _seed_inbox3(self)
        elif self.profile == "partner_topics":
            self.seed_meta = _seed_partner_topics(self, topics_enabled=True)
        elif self.profile == "partner_topics_off":
            self.seed_meta = _seed_partner_topics(self, topics_enabled=False)
        elif self.profile == "quoting":
            self.seed_meta = _seed_quoting(self)
        else:
            raise ValueError(f"unknown profile: {self.profile!r}")


class Rc34Row7Harness(BrowserMainFlowHarness):
    def __init__(self, *, host_a: str = "inst-a.localhost", profile: str = "general") -> None:
        super().__init__(host_a=host_a, host_b=None)
        orig = self.instances["a"]
        inst = Rc34Row7Instance(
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
        self.instances["a"] = inst

    def _start_control_server(self) -> None:
        harness = self
        super()._start_control_server()
        assert self._control_server is not None
        orig_handler_cls = self._control_server.RequestHandlerClass

        class ExtendedHandler(orig_handler_cls):  # type: ignore[valid-type, misc]
            def do_POST(self) -> None:  # noqa: N802
                parsed = urlparse(self.path)
                if parsed.path == "/__control/trigger-reply":
                    length = int(self.headers.get("Content-Length", "0") or "0")
                    raw = self.rfile.read(length) if length > 0 else b"{}"
                    body = json.loads(raw.decode("utf-8") or "{}")
                    inst = harness.instances["a"]
                    sid = str(body["session_id"])
                    text = str(body.get("text", "SMOKE_PROBE_RC34"))
                    code, out, err = _run_in_instance(
                        inst,
                        [
                            sys.executable,
                            "-c",
                            "import sys; from vibe.cli import main; sys.argv = ['vibe', *sys.argv[1:]]; raise SystemExit(main() or 0)",
                            "send",
                            sid,
                        ],
                        tag="trigger_reply",
                        stdin_text=text + "\n",
                        extra_env={"AVIBE_SESSION_ID": "ses_main"},
                        timeout=30.0,
                    )
                    self._send_json(200 if code == 0 else 500, {"ok": code == 0, "code": code, "stdout": out, "stderr": err})
                    return

                if parsed.path == "/__control/last-dispatch-text":
                    length = int(self.headers.get("Content-Length", "0") or "0")
                    raw = self.rfile.read(length) if length > 0 else b"{}"
                    body = json.loads(raw.decode("utf-8") or "{}")
                    inst = harness.instances["a"]
                    sid = str(body["session_id"])
                    py_code = "\n".join([
                        "import json, sys",
                        "from storage.db import get_cached_sqlite_engine",
                        "eng = get_cached_sqlite_engine()",
                        "with eng.connect() as c:",
                        "    rows = [r[0] for r in c.exec_driver_sql('SELECT dispatch_text FROM session_turns WHERE session_id=? ORDER BY created_at DESC LIMIT 3', (sys.argv[1],)).all()]",
                        "print(json.dumps({'dispatch_texts': rows}))",
                    ])
                    code, out, err = _run_in_instance(
                        inst,
                        [sys.executable, "-c", py_code, sid],
                        tag="last_dispatch",
                    )
                    prompts_file = inst.fake_claude_state_dir / "prompts.jsonl"
                    claude_prompts = []
                    if prompts_file.exists():
                        for ln in prompts_file.read_text(encoding="utf-8").splitlines():
                            if ln.strip():
                                claude_prompts.append(json.loads(ln))
                    resp_obj = json.loads(out.splitlines()[-1]) if code == 0 and out.strip() else {"ok": False, "stderr": err}
                    resp_obj["claude_prompts"] = claude_prompts
                    self._send_json(200 if code == 0 else 500, resp_obj)
                    return

                if parsed.path == "/__control/withdraw-message":
                    length = int(self.headers.get("Content-Length", "0") or "0")
                    raw = self.rfile.read(length) if length > 0 else b"{}"
                    body = json.loads(raw.decode("utf-8") or "{}")
                    inst = harness.instances["a"]
                    sid = str(body["session_id"])
                    mid = str(body["message_id"])
                    py_code = "\n".join([
                        "import json, sys",
                        "from storage.db import get_cached_sqlite_engine",
                        "eng = get_cached_sqlite_engine()",
                        "with eng.begin() as c:",
                        "    row = c.exec_driver_sql('SELECT content_json FROM messages WHERE id=? AND session_id=?', (sys.argv[2], sys.argv[1])).first()",
                        "    payload = json.loads(row[0] or '{}') if row else {}",
                        "    payload['withdrawn'] = True",
                        "    payload['text'] = ''",
                        "    res = c.exec_driver_sql('UPDATE messages SET content_text=?, content_json=? WHERE id=? AND session_id=?', ('', json.dumps(payload), sys.argv[2], sys.argv[1]))",
                        "    print(json.dumps({'ok': True, 'rowcount': res.rowcount}))",
                    ])
                    code, out, err = _run_in_instance(
                        inst,
                        [sys.executable, "-c", py_code, sid, mid],
                        tag="withdraw_msg",
                    )
                    resp_obj = json.loads(out.splitlines()[-1]) if code == 0 and out.strip() else {"ok": False, "stdout": out, "stderr": err}
                    self._send_json(200 if code == 0 else 500, resp_obj)
                    return
                super().do_POST()

        self._control_server.RequestHandlerClass = ExtendedHandler

    def public_info(self) -> dict[str, Any]:
        inst_a = self.instances["a"]
        return {**super().public_info(), "seed_meta": getattr(inst_a, "seed_meta", {})}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run rc34 Row 7 real-service harness.")
    parser.add_argument("--host-a", default="inst-a.localhost")
    parser.add_argument("--profile", default="general", choices=("general", "waits", "inbox3", "partner_topics", "partner_topics_off", "quoting"))
    parser.add_argument("--ready-file", default="")
    args = parser.parse_args(argv)

    harness = Rc34Row7Harness(host_a=args.host_a, profile=args.profile)
    stop_event = threading.Event()

    def _handle_signal(_signum: int, _frame: Any) -> None:
        stop_event.set()

    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)

    try:
        info = harness.start()
        payload = json.dumps(info, separators=(",", ":"))
        if args.ready_file:
            Path(args.ready_file).write_text(payload, encoding="utf-8")
        else:
            print(payload, flush=True)
        while not stop_event.is_set():
            stop_event.wait(0.25)
    finally:
        harness.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
