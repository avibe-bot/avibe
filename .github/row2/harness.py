"""Real-service hosted harness for rc35 Row 2 (#6659 immediate topic creation + rc34 rollback).

Reuses the loopback RS256 OIDC IdP, TLS proxy, and isolated Avibe service launcher from
``tests/e2e/drivers/browser_main_flow_harness.py``, adding:
- Live OIDC identity switching between Owner and a second Manager (member)
- Live version switch (rc35 -> rc34) against the exact same AVIBE_HOME / SQLite / TLS origin
- Direct SQLite ground-truth inspection endpoint for Playwright assertions
"""

from __future__ import annotations

import argparse
from contextlib import suppress
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse


def _load_smoke_module(rc35_root: Path):
    driver_dir = rc35_root / "tests" / "e2e" / "drivers"
    sys.path.insert(0, str(rc35_root))
    sys.path.insert(0, str(driver_dir))
    import browser_main_flow_harness as smoke  # type: ignore[import-not-found]

    return smoke


def main() -> int:
    parser = argparse.ArgumentParser(description="RC35 Row 2 real-service harness")
    parser.add_argument("--rc35-root", required=True)
    parser.add_argument("--rc35-python", required=True)
    parser.add_argument("--rc34-root", required=True)
    parser.add_argument("--rc34-python", required=True)
    parser.add_argument("--ready-file", required=True)
    parser.add_argument("--host", default="inst-a.localhost")
    args = parser.parse_args()

    rc35_root = Path(args.rc35_root).resolve()
    rc34_root = Path(args.rc34_root).resolve()
    # Do NOT call .resolve() on venv python executables: dereferencing the symlink
    # to the base interpreter skips pyvenv.cfg and drops installed site-packages.
    rc35_python = Path(os.path.abspath(args.rc35_python))
    rc34_python = Path(os.path.abspath(args.rc34_python))
    ready_file = Path(os.path.abspath(args.ready_file))

    smoke = _load_smoke_module(rc35_root)
    smoke.REPO_ROOT = rc35_root

    class Row2Instance(smoke.IsolatedAvibeInstance):
        def __init__(self, **kwargs):
            super().__init__(**kwargs)
            self.active_version = "rc35"
            self.draft_chat_id: str | None = None
            self.project_id: str | None = None
            self.active_repo = rc35_root
            self.active_python = rc35_python

        def _child_env(self, role_tag: str) -> dict[str, str]:
            env = super()._child_env(role_tag)
            env["PYTHONPATH"] = f"{smoke.LOOPBACK_GUARD_SITE}{os.pathsep}{self.active_repo}"
            return env

        def _seed_config_and_state(self) -> None:
            super()._seed_config_and_state()
            seed_code = "\n".join(
                [
                    "import json",
                    "from storage import messages_service, projects_service, topic_list_setting, workbench_sessions_service as sessions",
                    "from storage.db import get_cached_sqlite_engine",
                    "engine = get_cached_sqlite_engine()",
                    "with engine.begin() as conn:",
                    "    topic_list_setting.update_settings(conn, {'enabled': True})",
                    "    projects = projects_service.list_projects(conn)",
                    "    proj = projects[0]",
                    "    chat = sessions.create_session(conn, scope_id=proj['scope_id'], agent_backend='claude', title='Prior Draft Chat')",
                    "    messages_service.append(conn, scope_id=proj['scope_id'], session_id=chat['id'], platform='avibe', author='user', source='web', message_type='user', text='Existing note in prior chat')",
                    "    print(json.dumps({'project_id': proj['id'], 'draft_chat_id': chat['id']}))",
                ]
            )
            proc = subprocess.run(
                [str(rc35_python), "-c", seed_code],
                cwd=str(rc35_root),
                env=self._child_env("row2-seed"),
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
            if proc.returncode != 0:
                raise RuntimeError(f"Row2 seed failed: {proc.stderr.strip()}")
            info = json.loads(proc.stdout.strip().splitlines()[-1])
            self.project_id = info["project_id"]
            self.draft_chat_id = info["draft_chat_id"]

        def _spawn(self, argv: list[str], role_tag: str) -> subprocess.Popen[bytes]:
            log_path = self.root_dir / f"{self.active_version}-{role_tag}.log"
            handle = log_path.open("ab")
            self._log_handles.append(handle)
            proc = subprocess.Popen(
                argv,
                cwd=str(self.active_repo),
                env=self._child_env(role_tag),
                stdin=subprocess.DEVNULL,
                stdout=handle,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
            smoke.register_owned_process(proc, founded_group=True)
            self._processes.append(proc)
            return proc

        def start_services(self) -> None:
            if self.dispatch_socket_path.exists():
                with suppress(OSError):
                    self.dispatch_socket_path.unlink()
            self._spawn([str(self.active_python), str(self.active_repo / "main.py")], "controller")
            self._spawn(
                [
                    str(self.active_python),
                    "-c",
                    f"from vibe.ui_server import run_ui_server; run_ui_server('127.0.0.1', {self.ui_port})",
                ],
                "ui_server",
            )
            self._wait_ready(timeout=45.0)

        def stop_services_only(self) -> None:
            for proc in reversed(self._processes):
                if proc.poll() is None:
                    with suppress(OSError):
                        os.killpg(proc.pid, signal.SIGTERM)
            deadline = time.monotonic() + 8.0
            for proc in reversed(self._processes):
                remaining = max(0.0, deadline - time.monotonic())
                with suppress(OSError, subprocess.TimeoutExpired):
                    smoke.reap_child(proc, close_stdin=False, grace=remaining, kill_wait=2.0, founded_group=True)
            self._processes.clear()
            if self.dispatch_socket_path.exists():
                with suppress(OSError):
                    self.dispatch_socket_path.unlink()

        def start(self) -> None:
            try:
                self.tls_proxy.start()
                self.idp.register_client(
                    smoke.OIDCClientSpec(
                        client_id=self.client_id,
                        instance_id=self.instance_id,
                        public_host=self.public_host,
                        tls_port=self.tls_proxy.port,
                        subject=self.subject,
                        email=self.email,
                        role="owner",
                        access_source="owner",
                        instance_kind="personal",
                    )
                )
                self._seed_config_and_state()
                self.start_services()
            except BaseException:
                self.stop()
                raise

        def switch_to_rc34(self) -> None:
            self.stop_services_only()
            self.active_version = "rc34"
            self.active_repo = rc34_root
            self.active_python = rc34_python
            self.start_services()

        def sqlite_path(self) -> Path:
            return self.avibe_home / "state" / "vibe.sqlite"

        def inspect_db(self, sid: str | None) -> dict:
            db = self.sqlite_path()
            conn = sqlite3.connect(str(db), timeout=5.0)
            conn.row_factory = sqlite3.Row
            try:
                out: dict = {"active_version": self.active_version}
                if sid:
                    row = conn.execute(
                        "SELECT id, status, scope_id, visibility, title, metadata_json, composer_draft_text FROM agent_sessions WHERE id=?",
                        (sid,),
                    ).fetchone()
                    out["session_exists"] = row is not None
                    if row is not None:
                        meta = json.loads(row["metadata_json"] or "{}")
                        out["session"] = {
                            "id": row["id"],
                            "status": row["status"],
                            "scope_id": row["scope_id"],
                            "visibility": row["visibility"],
                            "title": row["title"],
                            "opened_empty_by": meta.get("opened_empty_by"),
                            "opened_empty_token": meta.get("opened_empty_token"),
                        }
                    msgs = conn.execute(
                        "SELECT id, author, type, content_text FROM messages WHERE session_id=? ORDER BY rowid ASC",
                        (sid,),
                    ).fetchall()
                    out["messages"] = [dict(m) for m in msgs]
                    out["user_messages"] = [m["content_text"] for m in msgs if m["author"] == "user"]
                    out["saved_draft"] = row["composer_draft_text"] if row is not None and row["composer_draft_text"] else None
                return out
            finally:
                conn.close()

    base_dir = Path(tempfile.mkdtemp(prefix="avibe-row2-"))
    egress_log_path = base_dir / "non_loopback_egress.jsonl"
    cert_path, key_path = smoke._generate_loopback_tls_cert(base_dir, (args.host,))
    idp = smoke.LoopbackOIDCProvider()
    instance = Row2Instance(
        tag="inst_a",
        public_host=args.host,
        instance_id="inst-row2-a",
        client_id="avibe-row2-client-a",
        subject="row2-owner-sub",
        email="owner@row2.local",
        root_dir=base_dir / "inst_a",
        idp=idp,
        cert_path=cert_path,
        key_path=key_path,
        egress_log_path=egress_log_path,
    )
    control_server: ThreadingHTTPServer | None = None
    stop_event = threading.Event()

    def _on_signal(_signum, _frame):
        stop_event.set()

    signal.signal(signal.SIGTERM, _on_signal)
    signal.signal(signal.SIGINT, _on_signal)

    try:
        idp.start()
        instance.start()

        class ControlHandler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, fmt, *a):
                pass

            def _send_json(self, status: int, payload: dict) -> None:
                body = json.dumps(payload).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(body)

            def _read_json(self) -> dict:
                length = int(self.headers.get("Content-Length") or "0")
                raw = self.rfile.read(length) if length else b"{}"
                return json.loads(raw.decode("utf-8"))

            def do_GET(self) -> None:  # noqa: N802
                parsed = urllib.parse.urlsplit(self.path)
                qs = urllib.parse.parse_qs(parsed.query)
                if parsed.path == "/control/db-inspect":
                    sid = (qs.get("sid") or [None])[0]
                    self._send_json(200, instance.inspect_db(sid))
                    return
                if parsed.path == "/control/logs":
                    logs = {}
                    for p in sorted(instance.root_dir.glob("*.log")):
                        text = p.read_text(encoding="utf-8", errors="replace")
                        logs[p.name] = text[-4000:]
                    self._send_json(200, logs)
                    return
                self._send_json(404, {"error": "not_found"})

            def do_POST(self) -> None:  # noqa: N802
                parsed = urllib.parse.urlsplit(self.path)
                body = self._read_json()
                if parsed.path == "/control/oidc-user":
                    with idp._lock:
                        cur = idp._clients[instance.client_id]
                        idp._clients[instance.client_id] = replace(
                            cur,
                            subject=str(body["subject"]),
                            email=str(body["email"]),
                            role=str(body["role"]),
                            access_source=str(body.get("access_source") or ("owner" if body["role"] == "owner" else "email")),
                        )
                    self._send_json(200, {"ok": True, "role": body["role"], "email": body["email"]})
                    return
                if parsed.path == "/control/switch-to-rc34":
                    instance.switch_to_rc34()
                    self._send_json(200, {"ok": True, "active_version": instance.active_version})
                    return
                self._send_json(404, {"error": "not_found"})

        control_server = ThreadingHTTPServer(("127.0.0.1", 0), ControlHandler)
        control_port = int(control_server.server_address[1])
        t = threading.Thread(target=control_server.serve_forever, daemon=True)
        t.start()

        ready_payload = {
            "control_url": f"http://127.0.0.1:{control_port}",
            "origin": instance.origin,
            "idp_origin": idp.issuer,
            "project_id": instance.project_id,
            "draft_chat_id": instance.draft_chat_id,
            "owner": {"subject": instance.subject, "email": instance.email, "role": "owner"},
        }
        ready_file.write_text(json.dumps(ready_payload, indent=2), encoding="utf-8")
        while not stop_event.is_set():
            time.sleep(0.2)
    finally:
        if control_server is not None:
            with suppress(Exception):
                control_server.shutdown()
                control_server.server_close()
        with suppress(Exception):
            instance.stop()
        with suppress(Exception):
            idp.stop()
        with suppress(Exception):
            shutil.rmtree(base_dir, ignore_errors=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
