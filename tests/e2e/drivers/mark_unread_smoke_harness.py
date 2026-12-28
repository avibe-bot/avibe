"""Scratch real-service harness for Mark Unread (#6687 + #6689) verification.

Subclasses BrowserMainFlowHarness / IsolatedAvibeInstance without modifying any product file.
Seeds read/unread chats and a partner topic before boot, and exposes two extra local control routes:
  - POST /__control/trigger-reply: runs real `vibe send <session_id>` from main bot so main.py's
    synthetic agent appends a genuine agent reply and broadcasts message.new + inbox.unread.changed
    over SSE without touching Window 1.
  - POST /__control/vibe-topic: runs real `vibe topic --bot main` to inspect the partner's own
    unread count before and after marking the partner topic unread.
"""

from __future__ import annotations

import argparse
import json
import signal
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler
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


def _seed_mark_unread(inst: IsolatedAvibeInstance) -> dict[str, Any]:
    seed_code = """
import json
from core.bots import BotService
from storage import messages_service as svc, projects_service, topic_list_setting, workbench_sessions_service as sessions
from storage.agent_session_rows import visible_bot_session_agent_id
from storage.db import get_cached_sqlite_engine

engine = get_cached_sqlite_engine()
topic_list_setting.apply(engine, {"enabled": True})
with BotService() as bots:
    bots.ensure_main_bot()

def make_chat(conn, title: str, reply_text: str, *, mark_read: bool, scope_id: str | None = None) -> str:
    row = sessions.create_session(
        conn,
        scope_id=scope_id,
        agent_backend="claude",
        agent_name="claude",
        title=title,
        visibility="foreground",
    )
    sid = row["id"]
    svc.append(conn, scope_id=scope_id, session_id=sid, platform="avibe", author="user", message_type="user", text=f"Prompt for {title}")
    svc.append(conn, scope_id=scope_id, session_id=sid, platform="avibe", author="agent", message_type="result", text=reply_text)
    if mark_read:
        svc.mark_session_read(conn, sid)
    return sid

with engine.begin() as conn:
    main_agent_id = visible_bot_session_agent_id(conn, "ses_main")
    if not main_agent_id:
        raise RuntimeError("main bot agent_id not found")
    projects = projects_service.list_projects(conn)
    smoke_scope_id = projects[0]["scope_id"] if projects else None

    # Seed partner topic with 1 user + 1 agent message, marked read so vibe topic starts clean.
    partner_topic = sessions.create_partner_topic(
        conn,
        agent_id=main_agent_id,
        title="Partner Unread Topic",
        project_id=None,
        opened_from=None,
        title_source="user",
    )
    svc.append(conn, scope_id=None, session_id=partner_topic, platform="avibe", author="user", message_type="user", text="Partner topic question")
    svc.append(conn, scope_id=None, session_id=partner_topic, platform="avibe", author="agent", message_type="result", text="Partner topic answer")
    svc.mark_session_read(conn, partner_topic)

    # Seed ordinary chats for Requirements B (Steps 1, 2, 4, 6), 2a (keyboard), 2b (live sync), 2c (badge parity) and A (chat_x last -> top of peek)
    chat_r1 = make_chat(conn, "Swipe Left Read Chat", "Read reply for swipe left", mark_read=True)
    chat_r2 = make_chat(conn, "Swipe Right Read Chat", "Read reply for swipe right", mark_read=True)
    chat_u1 = make_chat(conn, "Swipe Left Unread Chat", "Unread reply for swipe left", mark_read=False)
    chat_u2 = make_chat(conn, "Swipe Right Unread Chat", "Unread reply for swipe right", mark_read=False)
    chat_ma1 = make_chat(conn, "Mark All Hold Alpha", "Unread reply for mark all alpha", mark_read=False)
    chat_ma2 = make_chat(conn, "Mark All Hold Beta", "Unread reply for mark all beta", mark_read=False)
    chat_k1 = make_chat(conn, "Keyboard Desktop Chat", "Read reply for keyboard desktop", mark_read=True)
    chat_k2 = make_chat(conn, "Keyboard Phone Chat", "Read reply for keyboard phone", mark_read=True)
    chat_sync = make_chat(conn, "Two-Page Live Sync Chat", "Read reply for live sync & badge parity", mark_read=True)
    chat_d1 = make_chat(conn, "Desktop Hover Inbox Chat", "Read reply for desktop inbox hover", mark_read=True)
    chat_d2 = make_chat(conn, "Desktop Hover Peek Chat", "Read reply for desktop sidebar peek", mark_read=True)
    chat_x = make_chat(conn, "Deputy Two-Window Chat X", "Initial read reply in Chat X", mark_read=True, scope_id=smoke_scope_id)

print(json.dumps({
    "smoke_scope_id": smoke_scope_id,
    "partner_topic": partner_topic,
    "chat_x": chat_x,
    "chat_r1": chat_r1,
    "chat_r2": chat_r2,
    "chat_u1": chat_u1,
    "chat_u2": chat_u2,
    "chat_ma1": chat_ma1,
    "chat_ma2": chat_ma2,
    "chat_k1": chat_k1,
    "chat_k2": chat_k2,
    "chat_sync": chat_sync,
    "chat_d1": chat_d1,
    "chat_d2": chat_d2,
}))
"""
    code, out, err = _run_in_instance(inst, [sys.executable, "-c", seed_code], tag="mark_unread_seed")
    if code != 0:
        raise RuntimeError(f"mark-unread seed failed (code={code}): stdout={out!r} stderr={err!r}")
    return json.loads(out.splitlines()[-1])


class MarkUnreadInstance(IsolatedAvibeInstance):
    seed_meta: dict[str, Any] = {}

    def _seed_config_and_state(self) -> None:
        super()._seed_config_and_state()
        self.seed_meta = _seed_mark_unread(self)


class MarkUnreadSmokeHarness(BrowserMainFlowHarness):
    def __init__(self, *, host_a: str = "inst-a.localhost") -> None:
        super().__init__(host_a=host_a, host_b=None)
        orig = self.instances["a"]
        self.instances["a"] = MarkUnreadInstance(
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

    def _start_control_server(self) -> None:
        harness = self
        super()._start_control_server()
        assert self._control_server is not None
        orig_handler_cls = self._control_server.RequestHandlerClass

        class ExtendedHandler(orig_handler_cls):  # type: ignore[valid-type, misc]
            def do_POST(self) -> None:  # noqa: N802
                parsed = urlparse(self.path)
                if parsed.path in ("/__control/trigger-reply", "/__control/vibe-topic"):
                    length = int(self.headers.get("Content-Length", "0") or "0")
                    raw = self.rfile.read(length) if length > 0 else b"{}"
                    body = json.loads(raw.decode("utf-8") or "{}")
                    inst = harness.instances["a"]

                    if parsed.path == "/__control/trigger-reply":
                        sid = str(body["session_id"])
                        text = str(body.get("text", "Trigger real agent reply for mark-unread test"))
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

                    if parsed.path == "/__control/vibe-topic":
                        bot_name = str(body.get("bot", "main"))
                        code, out, err = _run_in_instance(
                            inst,
                            [
                                sys.executable,
                                "-c",
                                "import sys; from vibe.cli import main; sys.argv = ['vibe', *sys.argv[1:]]; raise SystemExit(main() or 0)",
                                "topic",
                                "--bot",
                                bot_name,
                            ],
                            tag="vibe_topic",
                            extra_env={"AVIBE_SESSION_ID": "ses_main"},
                            timeout=30.0,
                        )
                        self._send_json(200 if code == 0 else 500, {"ok": code == 0, "code": code, "stdout": out, "stderr": err})
                        return
                super().do_POST()

        self._control_server.RequestHandlerClass = ExtendedHandler

    def public_info(self) -> dict[str, Any]:
        inst_a = self.instances["a"]
        return {**super().public_info(), "seed_meta": getattr(inst_a, "seed_meta", {})}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run Mark Unread (#6687+#6689) real-service harness.")
    parser.add_argument("--host-a", default="inst-a.localhost")
    parser.add_argument("--ready-file", default="")
    args = parser.parse_args(argv)

    harness = MarkUnreadSmokeHarness(host_a=args.host_a)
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
