"""Scratch real-service harness wrapper for rc32 page verification.

Imports ``BrowserMainFlowHarness`` and ``IsolatedAvibeInstance`` from
``tests/e2e/drivers/browser_main_flow_harness.py`` without touching any product
file. Starts two completely independent loopback instances:
  - ``a`` (seeded): logs, 2 Telegram users + 1 bind code, 2 Telegram discovered
    channels, 1 companion device + activity, 1 local Skill, 1 local MCP server,
    and 2 invented Standard Vault entries (no real secret values, never Protected).
  - ``b`` (empty): clean empty stores, plus a control endpoint to truncate logs
    before verifying the empty Logs page.
"""

from __future__ import annotations

import argparse
import http.client
import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
from contextlib import suppress
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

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


SEED_CONSTANTS = {
    "logs": [
        "SMOKE_LOG_ALPHA_ENTRY",
        "SMOKE_LOG_BETA_ENTRY",
        "SMOKE_LOG_GAMMA_ENTRY",
    ],
    "users": ["Alice Smoke", "Bob Smoke"],
    "channels": ["Smoke Ops Room", "Smoke Release Room"],
    "device_name": "Smoke Companion Mac",
    "skill_name": "smoke-demo-skill",
    "mcp_name": "smoke_mcp_alpha",
    "vault_names": ["SMOKE_DEMO_KEY_ALPHA", "SMOKE_DEMO_KEY_BETA"],
}


def _enable_telegram_for_ui_reads(avibe_home: Path) -> None:
    """Enable Telegram in config.json after controller startup so ui_server serves
    Telegram Users & Channels from the local SQLite store while main.py never
    starts a Telegram poller or attempts any external network egress."""
    config_path = avibe_home / "config" / "config.json"
    data = json.loads(config_path.read_text(encoding="utf-8"))
    data["platforms"] = {"enabled": ["telegram"], "primary": "telegram"}
    data["telegram"] = {
        "bot_token": "123456:smoke-local-only-token",
        "require_mention": True,
        "require_bind": False,
        "use_webhook": False,
    }
    config_path.write_text(json.dumps(data, indent=2), encoding="utf-8")
    os.chmod(config_path, 0o600)


def _direct_loopback_probe(inst: IsolatedAvibeInstance) -> dict[str, Any]:
    """Query ui_server directly over 127.0.0.1:<ui_port>, bypassing LoopbackTLSProxy."""
    results: dict[str, Any] = {
        "ui_port": inst.ui_port,
        "tls_proxy_event_streams": inst.tls_proxy.event_stream_stats(),
        "probes": {},
    }
    for path in ("/ready", "/api/vault/secrets"):
        t0 = time.monotonic()
        try:
            conn = http.client.HTTPConnection("127.0.0.1", inst.ui_port, timeout=5.0)
            try:
                conn.request("GET", path, headers={"Host": f"127.0.0.1:{inst.ui_port}"})
                resp = conn.getresponse()
                raw = resp.read(512)
                elapsed_ms = round((time.monotonic() - t0) * 1000, 1)
                results["probes"][path] = {
                    "ok": True,
                    "status": resp.status,
                    "elapsed_ms": elapsed_ms,
                    "body_prefix": raw.decode("utf-8", errors="replace")[:200],
                }
            finally:
                conn.close()
        except Exception as exc:
            elapsed_ms = round((time.monotonic() - t0) * 1000, 1)
            results["probes"][path] = {
                "ok": False,
                "error": f"{type(exc).__name__}: {exc}",
                "elapsed_ms": elapsed_ms,
            }
    return results


def _clear_logs(avibe_home: Path) -> int:
    cleared = 0
    for subdir in ("logs", "runtime"):
        d = avibe_home / subdir
        if not d.exists():
            continue
        for log_file in d.glob("*.log*"):
            if log_file.is_file():
                log_file.write_text("", encoding="utf-8")
                cleared += 1
    return cleared


def _run_seed_subprocess(inst: IsolatedAvibeInstance, code: str) -> str:
    proc = subprocess.Popen(
        [sys.executable, "-c", code],
        cwd=str(REPO_ROOT),
        env=inst._child_env("rc32_seed"),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    register_owned_process(proc, founded_group=True)
    inst._processes.append(proc)
    try:
        stdout_text, stderr_text = proc.communicate(timeout=30)
    finally:
        unregister_owned_process(proc)
        if proc in inst._processes:
            inst._processes.remove(proc)
    if proc.returncode != 0:
        raise RuntimeError(
            f"rc32 seed failed for {inst.tag} (code={proc.returncode}): "
            f"stdout={stdout_text!r} stderr={stderr_text!r}"
        )
    return stdout_text.strip()


def _seed_instance_a(inst: IsolatedAvibeInstance) -> dict[str, Any]:
    # 1. Seed logs in AVIBE_HOME/logs/vibe_remote.log
    logs_dir = inst.avibe_home / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    log_lines = [
        "2026-12-28 01:00:01,100 - INFO - [smoke.py:11] - SMOKE_LOG_ALPHA_ENTRY service started cleanly",
        "2026-12-28 01:00:02,200 - WARNING - [smoke.py:22] - SMOKE_LOG_BETA_ENTRY sample warning line",
        "2026-12-28 01:00:03,300 - INFO - [smoke.py:33] - SMOKE_LOG_GAMMA_ENTRY ready for inspection",
    ]
    (logs_dir / "vibe_remote.log").write_text("\n".join(log_lines) + "\n", encoding="utf-8")

    # 2. Seed local Skill in instance-isolated HOME/.agents/skills/smoke-demo-skill/SKILL.md
    skill_dir = inst.root_dir / "home" / ".agents" / "skills" / SEED_CONSTANTS["skill_name"]
    skill_dir.mkdir(parents=True, exist_ok=True)
    (skill_dir / "SKILL.md").write_text(
        "\n".join(
            [
                "---",
                f"name: {SEED_CONSTANTS['skill_name']}",
                "description: Smoke test local skill seeded offline for rc32 verification.",
                "---",
                "",
                "# Smoke Demo Skill",
                "",
                "Seeded locally for rc32 real-service browser verification.",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    # 3. Seed SQLite stores + MCP package in an isolated child process with AVIBE_HOME set.
    seed_script = f"""
import base64, json, time
from config.v2_config import V2Config
from config.v2_settings import SettingsStore, UserSettings
from core import chat_discovery
from core.mcp_hub import definition as mcp_definition
from core.mcp_hub import repository as mcp_repository
from storage import device_activity, device_registry, vault_service
from storage.db import get_cached_sqlite_engine
from storage.vault_crypto import Sealed
from vibe.device_metadata import device_key
from vibe.remote_access import device_binding

now = int(time.time())
binding = device_binding(V2Config.load())
subject = {inst.subject!r}
email = {inst.email!r}

# Users + bind code (Telegram)
store = SettingsStore()
store.set_users_for_platform("telegram", {{
    "tg_u_alice": UserSettings(
        display_name="Alice Smoke",
        display_name_custom=True,
        is_admin=True,
        bound_at="2026-12-27T10:00:00+00:00",
        enabled=True,
        dm_chat_id="900001",
    ),
    "tg_u_bob": UserSettings(
        display_name="Bob Smoke",
        display_name_custom=True,
        is_admin=False,
        bound_at="2026-12-27T11:00:00+00:00",
        enabled=True,
        dm_chat_id="900002",
    ),
}})
bind_code = store.create_bind_code("one_time")
bind_code_value = getattr(bind_code, "code", str(bind_code))
store.close()

# Telegram discovered channels (pure SQLite, zero network)
chat_discovery.remember_chat(
    "telegram",
    "-100991001",
    name="Smoke Ops Room",
    native_type="supergroup",
    is_private=False,
)
chat_discovery.remember_chat(
    "telegram",
    "-100991002",
    name="Smoke Release Room",
    native_type="supergroup",
    is_private=False,
)

# Companion device + device activity (record_session also logs signedIn for this device)
device_registry.record_session(
    binding,
    {{
        "browser_session_id": "smoke-companion-sid-1",
        "sub": subject,
        "email": email,
        "auth_time": now - 120,
        "exp": now + 86400,
    }},
    "owner",
    {{
        "kind": "browser",
        "display_name": "Smoke Companion Mac",
        "app_version": "3.2.0",
        "system_version": "macOS 15",
    }},
    expires_at=now + 86400,
    now=now - 120,
    fresh=True,
)

companion_device_id = device_key(binding, subject, "session", "smoke-companion-sid-1")
engine = get_cached_sqlite_engine()
with engine.begin() as conn:
    device_activity.record(
        conn,
        kind="remoteAccessOn",
        binding=binding,
        subject=subject,
        device=companion_device_id,
        now=now - 300,
    )

# Local MCP server (published snapshot, zero network)
mcp_def = mcp_definition.definition_from_provider(
    "smoke_mcp_alpha",
    {{"command": "python3", "args": ["-c", "pass"]}},
)
mcp_repository.write_avibe_definition(mcp_def)
mcp_repository.publish(
    "smoke_mcp_alpha",
    definition=mcp_def,
    manifest={{"serverName": "smoke_mcp_alpha", "toolCount": 1}},
    tools=[{{"name": "smoke_ping", "description": "Offline smoke probe tool", "inputSchema": {{"type": "object", "properties": {{}}}}}}],
    commands=[],
)

# Two invented Standard Vault entries (no real secret values, never Protected)
vault_seeded = []
vault_error = None
try:
    with engine.begin() as conn:
        for vname, vdesc in (
            ("SMOKE_DEMO_KEY_ALPHA", "Invented smoke entry alpha"),
            ("SMOKE_DEMO_KEY_BETA", "Invented smoke entry beta"),
        ):
            vault_service.create_secret(
                conn,
                name=vname,
                sealed=Sealed(
                    ciphertext=base64.b64encode(b"smoke-invented-placeholder-no-secret").decode("ascii"),
                    nonce=base64.b64encode(b"000000000000").decode("ascii"),
                    wrap_meta='{{"v":1,"alg":"smoke-placeholder"}}',
                ),
                protection="standard",
                kind="static",
                description=vdesc,
                tags=["smoke"],
            )
            vault_seeded.append(vname)
except Exception as exc:
    vault_error = f"{{type(exc).__name__}}: {{exc}}"

print(json.dumps({{
    "bind_code": bind_code_value,
    "vault_seeded": vault_seeded,
    "vault_error": vault_error,
}}))
"""
    raw = _run_seed_subprocess(inst, seed_script)
    last_line = raw.splitlines()[-1] if raw else "{}"
    result = json.loads(last_line)
    return {
        **SEED_CONSTANTS,
        "bind_code": result.get("bind_code", ""),
        "vault_seeded": result.get("vault_seeded", []),
        "vault_error": result.get("vault_error"),
    }


class EmptyInstance(IsolatedAvibeInstance):
    """Empty service with Model Hub engine switched off so its log stays genuinely empty (deputy 15889)."""

    def _seed_config_and_state(self) -> None:
        super()._seed_config_and_state()
        config_path = self.avibe_home / "config" / "config.json"
        data = json.loads(config_path.read_text(encoding="utf-8"))
        hub = dict(data.get("model_hub") or {})
        hub["enabled"] = False
        hub["runtime_default_applied"] = True
        data["model_hub"] = hub
        config_path.write_text(json.dumps(data, indent=2), encoding="utf-8")
        os.chmod(config_path, 0o600)


class Rc32PagesHarness(BrowserMainFlowHarness):
    def __init__(self, *, host_a: str = "inst-a.localhost", host_b: str = "inst-b.localhost") -> None:
        super().__init__(host_a=host_a, host_b=host_b)
        orig_b = self.instances["b"]
        self.instances["b"] = EmptyInstance(
            tag=orig_b.tag,
            public_host=orig_b.public_host,
            instance_id=orig_b.instance_id,
            client_id=orig_b.client_id,
            subject=orig_b.subject,
            email=orig_b.email,
            root_dir=orig_b.root_dir,
            idp=orig_b.idp,
            cert_path=orig_b.cert_path,
            key_path=orig_b.key_path,
            egress_log_path=orig_b.egress_log_path,
            stop_event=orig_b.stop_event,
            sock_prefix=orig_b.sock_prefix,
        )
        self.seed_meta: dict[str, Any] = {}
        self._extra_control_server: ThreadingHTTPServer | None = None
        self._extra_control_thread: threading.Thread | None = None
        self.extra_control_port = 0

    def start(self) -> dict[str, Any]:
        info = super().start()
        # Seed instance 'a' stores + enable Telegram for UI reads on both instances
        # AFTER controller startup so main.py never starts a Telegram poller.
        inst_a = self.instances["a"]
        inst_b = self.instances["b"]
        self.seed_meta = _seed_instance_a(inst_a)
        _enable_telegram_for_ui_reads(inst_a.avibe_home)
        _enable_telegram_for_ui_reads(inst_b.avibe_home)
        self._start_extra_control()
        return self.public_info()

    def _start_extra_control(self) -> None:
        harness = self

        class ExtraHandler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def do_GET(self) -> None:  # noqa: N802
                parsed = urllib.parse.urlsplit(self.path)
                if parsed.path == "/__rc32/direct-probe":
                    params = urllib.parse.parse_qs(parsed.query)
                    tag = (params.get("instance") or ["b"])[0]
                    inst = harness.instances.get(tag)
                    if inst is None:
                        body = json.dumps({"error": "unknown_instance"}).encode("utf-8")
                        self.send_response(404)
                    else:
                        body = json.dumps(_direct_loopback_probe(inst)).encode("utf-8")
                        self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.send_header("Connection", "close")
                    self.end_headers()
                    self.wfile.write(body)
                    return
                body = b'{"error":"not_found"}'
                self.send_response(404)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self) -> None:  # noqa: N802
                parsed = urllib.parse.urlsplit(self.path)
                if parsed.path == "/__rc32/clear-logs":
                    params = urllib.parse.parse_qs(parsed.query)
                    tag = (params.get("instance") or ["b"])[0]
                    inst = harness.instances.get(tag)
                    if inst is None:
                        body = json.dumps({"error": "unknown_instance"}).encode("utf-8")
                        self.send_response(404)
                    else:
                        count = _clear_logs(inst.avibe_home)
                        body = json.dumps({"ok": True, "cleared": count}).encode("utf-8")
                        self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.send_header("Connection", "close")
                    self.end_headers()
                    self.wfile.write(body)
                    return
                body = b'{"error":"not_found"}'
                self.send_response(404)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(body)

        self._extra_control_server = ThreadingHTTPServer(("127.0.0.1", 0), ExtraHandler)
        self.extra_control_port = int(self._extra_control_server.server_address[1])
        self._extra_control_thread = threading.Thread(
            target=self._extra_control_server.serve_forever,
            name="rc32-extra-control",
            daemon=True,
        )
        self._extra_control_thread.start()

    def public_info(self) -> dict[str, Any]:
        base = super().public_info()
        return {
            **base,
            "rc32_control_url": f"http://127.0.0.1:{self.extra_control_port}",
            "seed_meta": self.seed_meta,
        }

    def stop(self) -> None:
        if self._extra_control_server is not None:
            with suppress(Exception):
                self._extra_control_server.shutdown()
            with suppress(Exception):
                self._extra_control_server.server_close()
            self._extra_control_server = None
        super().stop()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run rc32 pages smoke harness.")
    parser.add_argument("--host-a", default="inst-a.localhost")
    parser.add_argument("--host-b", default="inst-b.localhost")
    parser.add_argument("--ready-file", default="")
    args = parser.parse_args(argv)

    harness = Rc32PagesHarness(host_a=args.host_a, host_b=args.host_b)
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
