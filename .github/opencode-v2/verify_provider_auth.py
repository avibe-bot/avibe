#!/usr/bin/env python3
"""Isolated hosted verification of OpenCode 2 provider credential lifecycle.

Runs strictly against pinned installed artifacts inside disposable directories
with loopback-only URLs and runtime-generated synthetic keys that are never
printed or persisted into reports. No accounts, pairing, OAuth, or external
provider traffic occur.
"""
from __future__ import annotations

import argparse
import hashlib
import importlib.metadata
import json
import os
import secrets
import shutil
import socket
import subprocess as sp
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from http.cookiejar import CookieJar
from pathlib import Path
from typing import Any

PROVIDER_A = "openai"
PROVIDER_B = "anthropic"
BASE_URL_A = "http://127.0.0.1:18999/v1"
BASE_URL_B = "http://127.0.0.1:18998/v1"
UI_BASE = "http://127.0.0.1:5123"
MUTATING = frozenset({"POST", "PUT", "PATCH", "DELETE"})

# Track every generated synthetic secret in memory so final output is asserted leak-free.
_SYNTHETIC_SECRETS: list[str] = []


def _mint_key() -> str:
    k = "sk-synth-loopback-" + secrets.token_hex(16)
    _SYNTHETIC_SECRETS.append(k)
    return k


def _scrub(text: str) -> str:
    out = str(text)
    for secret in _SYNTHETIC_SECRETS:
        out = out.replace(secret, "[REDACTED]")
    return out


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class LocalUiClient:
    def __init__(self, base_url: str = UI_BASE, timeout: float = 90.0) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.jar = CookieJar()
        self.opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}),
            _NoRedirect(),
            urllib.request.HTTPCookieProcessor(self.jar),
        )

    def request(self, method: str, path: str, payload: Any = None) -> tuple[int, dict[str, Any]]:
        method = method.upper()
        url = urllib.parse.urljoin(self.base_url + "/", path.lstrip("/"))
        headers = {"Accept": "application/json", "Origin": self.base_url}
        data = None
        if method in MUTATING:
            csrf = self._csrf()
            headers["X-Vibe-CSRF-Token"] = csrf
            if payload is not None:
                headers["Content-Type"] = "application/json"
                data = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with self.opener.open(req, timeout=self.timeout) as resp:
                raw = resp.read().decode("utf-8", errors="strict")
                return int(resp.status), (json.loads(raw) if raw else {})
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode("utf-8", errors="replace")
            try:
                body = json.loads(raw) if raw else {}
            except Exception:
                body = {"ok": False, "error": f"http_{exc.code}"}
            return int(exc.code), body

    def _csrf(self) -> str:
        status, body = self.request("GET", "/api/csrf-token")
        tok = body.get("csrf_token") if isinstance(body, dict) else None
        if status != 200 or not isinstance(tok, str) or not tok:
            raise RuntimeError(f"csrf_fetch_failed:{status}")
        return tok


def _isolated_env(env_root: Path, venv: Path, opencode_bin: Path) -> dict[str, str]:
    home = env_root / "home"
    avibe_home = env_root / "avibe_home"
    xdg_cfg = env_root / "xdg_config"
    xdg_data = env_root / "xdg_data"
    xdg_state = env_root / "xdg_state"
    xdg_cache = env_root / "xdg_cache"
    tmp_dir = env_root / "tmp"
    for d in (home, avibe_home, xdg_cfg, xdg_data, xdg_state, xdg_cache, tmp_dir):
        d.mkdir(parents=True, exist_ok=True, mode=0o700)
    env = {
        "PATH": f"{venv / 'bin'}:{opencode_bin.parent}:/usr/local/bin:/usr/bin:/bin",
        "HOME": str(home),
        "AVIBE_HOME": str(avibe_home),
        "XDG_CONFIG_HOME": str(xdg_cfg),
        "XDG_DATA_HOME": str(xdg_data),
        "XDG_STATE_HOME": str(xdg_state),
        "XDG_CACHE_HOME": str(xdg_cache),
        "TMPDIR": str(tmp_dir),
        "LANG": "C.UTF-8",
        "AVIBE_RELEASE_INDEX_URL": "http://127.0.0.1:9/releases.json",
        "AVIBE_UPDATE_METADATA_URL": "http://127.0.0.1:9/pypi.json",
        "VIBE_INSTALL_SKIP_ASKILL": "1",
        "VIBE_ASKILL_AUTO_UPDATE": "0",
        "AVAULT_STORE": "file",
        "AVAULT_HOME": str(env_root / "file_vault"),
    }
    return env


def _run_checked(argv: list[str], env: dict[str, str], timeout: float = 120.0) -> str:
    p = sp.run(argv, stdin=sp.DEVNULL, capture_output=True, text=True, env=env, timeout=timeout)
    if p.returncode != 0:
        raise RuntimeError(f"cmd_failed:{argv[0]}:rc={p.returncode}:stderr={_scrub(p.stderr[-300:])}")
    return p.stdout.strip()


def _wait_health(timeout_s: float = 45.0) -> None:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        try:
            with opener.open(f"{UI_BASE}/health", timeout=2.0) as resp:
                if resp.status == 200:
                    return
        except Exception:
            pass
        time.sleep(0.5)
    raise RuntimeError("avibe_health_timeout")


def _wait_port_closed(timeout_s: float = 20.0) -> None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", 5123), timeout=1.0):
                time.sleep(0.4)
                continue
        except ConnectionRefusedError:
            return
        except OSError:
            time.sleep(0.4)
    raise RuntimeError("port_5123_did_not_close")


def _start_avibe(venv: Path, env: dict[str, str]) -> int:
    _run_checked([str(venv / "bin" / "vibe"), "start", "--no-open-browser"], env, timeout=90.0)
    _wait_health()
    pid_txt = (Path(env["AVIBE_HOME"]) / "runtime" / "vibe.pid").read_text(encoding="utf-8").strip()
    return int(pid_txt)


def _stop_avibe(venv: Path, env: dict[str, str]) -> None:
    _run_checked([str(venv / "bin" / "vibe"), "stop"], env, timeout=60.0)
    _wait_port_closed()


def _configure_opencode(ui: LocalUiClient, opencode_bin: Path, *, enabled: bool) -> None:
    st, cfg = ui.request("GET", "/api/config")
    if st != 200 or not isinstance(cfg, dict):
        raise RuntimeError(f"get_config_failed:{st}")
    agents = cfg.setdefault("agents", {})
    oc = agents.setdefault("opencode", {})
    oc["enabled"] = enabled
    oc["cli_path"] = str(opencode_bin)
    st2, res = ui.request("POST", "/api/config", cfg)
    if st2 != 200 or res.get("ok") is False:
        raise RuntimeError(f"post_config_failed:{st2}:err={_scrub(res.get('error') or '')}:msg={_scrub(res.get('message') or '')}")
    # Switch OpenCode to direct (native) credential custody via the supported Model Hub API.
    st3, res3 = ui.request("PATCH", "/api/models/agents/opencode/mode", {"mode": "direct"})
    if st3 != 200 or res3.get("ok") is False:
        raise RuntimeError(f"patch_mode_failed:{st3}:err={_scrub(res3.get('error') or '')}:msg={_scrub(res3.get('message') or '')}")


def _inspect_env_state(venv: Path, env: dict[str, str]) -> dict[str, Any]:
    """Read-only subprocess inspection inside exact isolated env (zero secret values returned)."""
    code = r'''
import json, os, subprocess as sp
from pathlib import Path
from modules.agents.opencode.credentials import read_v2_credential_metadata_sync
from modules.agents.opencode.server import recorded_servers
from vibe.opencode_config import (
    load_first_opencode_user_config,
    opencode_provider_settings,
    read_opencode_provider_auth_entries,
)

probe = load_first_opencode_user_config()
cfg_key_names = sorted(
    pid for pid, pcfg in probe.providers.items()
    if isinstance(opencode_provider_settings(pcfg).get("apiKey"), str)
    and opencode_provider_settings(pcfg).get("apiKey", "").strip()
)
db_path = Path(os.environ["XDG_DATA_HOME"]) / "opencode" / "opencode.db"
v2_rows = read_v2_credential_metadata_sync(db_path=db_path, strict=True)
active_v2 = sorted({
    str(r.get("integration_id") or "").strip()
    for r in v2_rows
    if r.get("active") and str(r.get("integration_id") or "").strip()
})
v1_entries = read_opencode_provider_auth_entries()
v1_names = sorted(k for k in v1_entries.keys() if isinstance(k, str) and k.strip())
servers = [
    {"pid": int(pid), "port": info.get("port"), "protocol": info.get("protocol")}
    for pid, _path, info in recorded_servers()
]
# Also check OS process table for any opencode binary running under this HOME/XDG_DATA_HOME
pg = sp.run(["pgrep", "-x", "opencode"], capture_output=True, text=True)
os_oc_pids = sorted(int(x) for x in pg.stdout.split() if x.isdigit()) if pg.returncode == 0 else []

print(json.dumps({
    "config_path_name": probe.path.name if probe.path else None,
    "config_key_names": cfg_key_names,
    "config_key_count": len(cfg_key_names),
    "v2_total_rows": len(v2_rows),
    "active_v2_names": active_v2,
    "active_v2_count": len(active_v2),
    "v1_names": v1_names,
    "v1_count": len(v1_names),
    "recorded_servers": servers,
    "os_opencode_pids": os_oc_pids,
}, sort_keys=True))
'''
    out = _run_checked([str(venv / "bin" / "python"), "-IBc", code], env, timeout=30.0)
    return json.loads(out)


def _create_native_v2_credential(venv: Path, env: dict[str, str], provider_id: str, synthetic_key: str) -> dict[str, Any]:
    """Create a synthetic native V2 credential via OpenCode 2's supported global HTTP API (POST /api/credential).

    Zero raw SQLite DB writes and zero external egress. Key is passed via stdin to avoid process argv exposure.
    """
    code = r'''
import asyncio, json, sys
from modules.agents.opencode.server import generation_records_dir, recorded_servers
from modules.agents.opencode.v2_client import OpenCodeV2ServerClient, read_generation_auth_secret

provider_id = sys.argv[1]
api_key = sys.stdin.read().strip()

async def run():
    servers = recorded_servers()
    if len(servers) != 1:
        raise RuntimeError(f"expected_1_recorded_opencode_server_got_{len(servers)}")
    pid, _path, info = servers[0]
    if info.get("protocol") != "v2":
        raise RuntimeError(f"unexpected_protocol:{info.get('protocol')}")
    port = int(info["port"])
    gen_id = str(info.get("generation_id") or "")
    secret = read_generation_auth_secret(generation_records_dir(), gen_id) if gen_id else None
    client = OpenCodeV2ServerClient(
        f"http://127.0.0.1:{port}",
        auth_secret=secret,
        generation_id=gen_id or None,
    )
    try:
        resp = await client._request_json(
            "POST",
            "/api/credential",
            json_body={
                "integrationID": provider_id,
                "label": "synthetic-local",
                "value": {"type": "key", "key": api_key},
                "activate": True,
            },
        )
        data = resp.get("data") if isinstance(resp, dict) else None
        if not isinstance(data, dict) or not data.get("id") or data.get("integrationID") != provider_id or data.get("active") is not True:
            raise RuntimeError("credential_create_unexpected_response")
        return {
            "ok": True,
            "api": "POST /api/credential",
            "server_pid": int(pid),
            "protocol": "v2",
            "provider_id": provider_id,
            "credential_id_prefix": str(data["id"])[:8],
            "active": True,
        }
    finally:
        await client.close_http_session()

print(json.dumps(asyncio.run(run()), sort_keys=True))
'''
    p = sp.run(
        [str(venv / "bin" / "python"), "-IBc", code, provider_id],
        input=synthetic_key + "\n",
        capture_output=True,
        text=True,
        env=env,
        timeout=45.0,
    )
    if p.returncode != 0:
        raise RuntimeError(f"native_v2_connect_failed:rc={p.returncode}:stderr={_scrub(p.stderr[-800:])}")
    return json.loads(p.stdout.strip())


def _provider_flags(ui: LocalUiClient) -> dict[str, dict[str, Any]]:
    st, body = ui.request("GET", "/api/backend/opencode/providers")
    if st != 200 or body.get("ok") is not True:
        raise RuntimeError(f"get_providers_failed:{st}:{_scrub(json.dumps(body)[:200])}")
    out: dict[str, dict[str, Any]] = {}
    for p in body.get("providers") or []:
        pid = p.get("id")
        if pid in (PROVIDER_A, PROVIDER_B):
            out[pid] = {
                "configured": bool(p.get("configured")),
                "has_auth": bool(p.get("has_auth")),
                "active_auth_type": p.get("active_auth_type"),
            }
    if PROVIDER_A not in out or PROVIDER_B not in out:
        raise RuntimeError(f"providers_missing_from_catalog:{sorted(out.keys())}")
    return out


def _wait_zero_opencode(venv: Path, env: dict[str, str], timeout_s: float = 20.0) -> dict[str, Any]:
    deadline = time.monotonic() + timeout_s
    last: dict[str, Any] = {}
    while time.monotonic() < deadline:
        last = _inspect_env_state(venv, env)
        if not last["recorded_servers"] and not last["os_opencode_pids"]:
            return last
        time.sleep(0.5)
    raise RuntimeError(f"opencode_still_running:{last.get('recorded_servers')}:{last.get('os_opencode_pids')}")


def _wait_live_opencode_v2(ui: LocalUiClient, venv: Path, env: dict[str, str], timeout_s: float = 45.0) -> dict[str, Any]:
    deadline = time.monotonic() + timeout_s
    last: dict[str, Any] = {}
    while time.monotonic() < deadline:
        try:
            _provider_flags(ui)
        except Exception:
            pass
        last = _inspect_env_state(venv, env)
        if len(last["recorded_servers"]) == 1 and last["recorded_servers"][0]["protocol"] == "v2":
            return last
        time.sleep(1.0)
    raise RuntimeError(f"opencode_v2_did_not_start:{last.get('recorded_servers')}")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--venv", required=True)
    ap.add_argument("--opencode-bin", required=True)
    ap.add_argument("--work-root", required=True)
    ap.add_argument("--report", required=True)
    args = ap.parse_args()

    venv = Path(args.venv).resolve()
    oc_bin = Path(args.opencode_bin).resolve()
    work_root = Path(args.work_root).resolve()
    report_path = Path(args.report).resolve()
    work_root.mkdir(parents=True, exist_ok=True, mode=0o700)

    vibe_ver = _run_checked([str(venv / "bin" / "vibe"), "version"], {"PATH": str(venv / "bin")})
    oc_ver = _run_checked([str(oc_bin), "--version"], {"PATH": str(oc_bin.parent)})
    deps = {}
    for pkg in ("avibe-os", "apscheduler", "opentelemetry-api", "pypdf"):
        deps[pkg] = importlib.metadata.version(pkg)

    verdict: dict[str, Any] = {
        "ok": False,
        "vibe_version": vibe_ver,
        "opencode_version": oc_ver,
        "installed_packages": deps,
        "providers_tested": {"A": PROVIDER_A, "B": PROVIDER_B},
        "checks": {},
    }

    active_env: dict[str, str] | None = None
    try:
        # =====================================================================
        # ENV 1: Checks 1, 2, and 3
        # =====================================================================
        env1 = _isolated_env(work_root / "env1", venv, oc_bin)
        active_env = env1
        vibe_pid_1 = _start_avibe(venv, env1)
        ui = LocalUiClient()
        _configure_opencode(ui, oc_bin, enabled=True)
        live_1 = _wait_live_opencode_v2(ui, venv, env1)
        oc_pid_1 = live_1["recorded_servers"][0]["pid"]

        # --- CHECK 1: Two providers A & B -> delete A -> fresh read + Avibe & OpenCode restart ---
        st_a, res_a = ui.request("POST", f"/api/backend/opencode/provider/{PROVIDER_A}/auth", {"api_key": _mint_key(), "base_url": BASE_URL_A})
        assert st_a == 200 and res_a.get("ok") is True, f"save_A_failed:http={st_a}:err={_scrub(res_a.get('error') or '')}:msg={_scrub(res_a.get('message') or '')}"
        st_b, res_b = ui.request("POST", f"/api/backend/opencode/provider/{PROVIDER_B}/auth", {"api_key": _mint_key(), "base_url": BASE_URL_B})
        assert st_b == 200 and res_b.get("ok") is True, f"save_B_failed:http={st_b}:err={_scrub(res_b.get('error') or '')}:msg={_scrub(res_b.get('message') or '')}"

        c1_pre_flags = _provider_flags(ui)
        c1_pre_disk = _inspect_env_state(venv, env1)
        assert c1_pre_flags[PROVIDER_A]["has_auth"] is True and c1_pre_flags[PROVIDER_B]["has_auth"] is True
        assert c1_pre_disk["config_key_names"] == sorted([PROVIDER_A, PROVIDER_B])

        st_d1, res_d1 = ui.request("DELETE", f"/api/backend/opencode/provider/{PROVIDER_A}/auth")
        assert st_d1 == 200 and res_d1.get("ok") is True, f"delete_A_c1_failed:http={st_d1}:err={_scrub(res_d1.get('error') or '')}:msg={_scrub(res_d1.get('message') or '')}"

        c1_post_flags = _provider_flags(ui)
        c1_post_disk = _inspect_env_state(venv, env1)
        assert c1_post_flags[PROVIDER_A]["has_auth"] is False and c1_post_flags[PROVIDER_B]["has_auth"] is True
        assert c1_post_disk["config_key_names"] == [PROVIDER_B]

        # Restart BOTH Avibe and OpenCode 2
        _stop_avibe(venv, env1)
        _wait_zero_opencode(venv, env1)
        vibe_pid_2 = _start_avibe(venv, env1)
        assert vibe_pid_2 != vibe_pid_1
        ui = LocalUiClient()
        live_2 = _wait_live_opencode_v2(ui, venv, env1)
        oc_pid_2 = live_2["recorded_servers"][0]["pid"]
        assert oc_pid_2 != oc_pid_1
        c1_restart_flags = _provider_flags(ui)
        c1_restart_disk = _inspect_env_state(venv, env1)
        assert c1_restart_flags[PROVIDER_A]["has_auth"] is False and c1_restart_flags[PROVIDER_B]["has_auth"] is True
        assert c1_restart_disk["config_key_names"] == [PROVIDER_B]

        verdict["checks"]["check1_two_providers_and_restart"] = {
            "ok": True,
            "initial_vibe_pid": vibe_pid_1,
            "restarted_vibe_pid": vibe_pid_2,
            "initial_opencode_pid": oc_pid_1,
            "restarted_opencode_pid": oc_pid_2,
            "protocol": "v2",
            "precheck_flags": c1_pre_flags,
            "precheck_disk": {k: c1_pre_disk[k] for k in ("config_key_names", "config_key_count", "active_v2_names", "active_v2_count", "v1_names", "v1_count")},
            "post_delete_flags": c1_post_flags,
            "post_delete_disk": {k: c1_post_disk[k] for k in ("config_key_names", "config_key_count", "active_v2_names", "active_v2_count")},
            "post_restart_flags": c1_restart_flags,
            "post_restart_disk": {k: c1_restart_disk[k] for k in ("config_key_names", "config_key_count", "active_v2_names", "active_v2_count")},
        }

        # --- CHECK 2: Running vs Stopped (enabled=false, 0 PIDs) + disabled native V2 refusal ---
        # 2a. Save A config key while running, disable OpenCode -> verify 0 PIDs -> config-only delete succeeds
        st_a2, res_a2 = ui.request("POST", f"/api/backend/opencode/provider/{PROVIDER_A}/auth", {"api_key": _mint_key(), "base_url": BASE_URL_A})
        assert st_a2 == 200 and res_a2.get("ok") is True
        _configure_opencode(ui, oc_bin, enabled=False)
        c2_stopped_pre = _wait_zero_opencode(venv, env1)
        assert c2_stopped_pre["config_key_names"] == sorted([PROVIDER_A, PROVIDER_B])
        assert c2_stopped_pre["active_v2_count"] == 0

        st_d2, res_d2 = ui.request("DELETE", f"/api/backend/opencode/provider/{PROVIDER_A}/auth")
        assert st_d2 == 200 and res_d2.get("ok") is True, f"stopped_config_only_delete_failed:http={st_d2}:msg={_scrub(res_d2.get('message') or '')}"
        c2_stopped_post = _inspect_env_state(venv, env1)
        assert c2_stopped_post["config_key_names"] == [PROVIDER_B]
        assert not c2_stopped_post["recorded_servers"] and not c2_stopped_post["os_opencode_pids"]

        # Re-enable OpenCode & verify via GET
        _configure_opencode(ui, oc_bin, enabled=True)
        live_3 = _wait_live_opencode_v2(ui, venv, env1)
        c2_reenabled_flags = _provider_flags(ui)
        assert c2_reenabled_flags[PROVIDER_A]["has_auth"] is False and c2_reenabled_flags[PROVIDER_B]["has_auth"] is True

        # 2b. Active native V2 login while disabled MUST REFUSE rather than succeed!
        v2_conn_c2 = _create_native_v2_credential(venv, env1, PROVIDER_A, _mint_key())
        c2_native_pre = _inspect_env_state(venv, env1)
        assert c2_native_pre["active_v2_names"] == [PROVIDER_A]
        c2_native_pre_flags = _provider_flags(ui)
        assert c2_native_pre_flags[PROVIDER_A]["has_auth"] is True

        _configure_opencode(ui, oc_bin, enabled=False)
        c2_native_disabled_pre = _wait_zero_opencode(venv, env1)
        assert c2_native_disabled_pre["active_v2_names"] == [PROVIDER_A]

        st_ref, res_ref = ui.request("DELETE", f"/api/backend/opencode/provider/{PROVIDER_A}/auth")
        assert res_ref.get("ok") is False, f"disabled_native_v2_delete_should_refuse:http={st_ref}:ok={res_ref.get('ok')}"
        c2_native_disabled_post = _inspect_env_state(venv, env1)
        assert c2_native_disabled_post["active_v2_names"] == [PROVIDER_A], "active V2 credential must survive disabled refusal"

        # Re-enable OpenCode and revoke cleanly
        _configure_opencode(ui, oc_bin, enabled=True)
        live_4 = _wait_live_opencode_v2(ui, venv, env1)
        st_rev, res_rev = ui.request("DELETE", f"/api/backend/opencode/provider/{PROVIDER_A}/auth")
        assert st_rev == 200 and res_rev.get("ok") is True, f"reenabled_native_v2_delete_failed:http={st_rev}:msg={_scrub(res_rev.get('message') or '')}"
        c2_native_revoked = _inspect_env_state(venv, env1)
        assert c2_native_revoked["active_v2_names"] == [] and c2_native_revoked["config_key_names"] == [PROVIDER_B]

        verdict["checks"]["check2_running_stopped_and_disabled_native_refusal"] = {
            "ok": True,
            "stopped_config_only_delete_ok": True,
            "stopped_server_pids_observed": len(c2_stopped_pre["os_opencode_pids"]),
            "reenabled_opencode_pid": live_3["recorded_servers"][0]["pid"],
            "reenabled_flags": c2_reenabled_flags,
            "native_v2_created_via_api": v2_conn_c2,
            "disabled_native_v2_refusal_ok_flag": res_ref.get("ok"),
            "disabled_native_v2_refusal_http": st_ref,
            "disabled_native_v2_refusal_message": _scrub(res_ref.get("message") or ""),
            "disabled_native_v2_preserved": c2_native_disabled_post["active_v2_names"],
            "reenabled_native_v2_revoked": c2_native_revoked["active_v2_names"],
            "reenabled_pid_after_revoke": live_4["recorded_servers"][0]["pid"],
        }

        # --- CHECK 3: Same-provider V1 auth.json entry beside config key & native V2 on OpenCode 2 ---
        st_a3, res_a3 = ui.request("POST", f"/api/backend/opencode/provider/{PROVIDER_A}/auth", {"api_key": _mint_key(), "base_url": BASE_URL_A})
        assert st_a3 == 200 and res_a3.get("ok") is True
        _wait_live_opencode_v2(ui, venv, env1)
        _create_native_v2_credential(venv, env1, PROVIDER_A, _mint_key())

        v1_auth_path = Path(env1["XDG_DATA_HOME"]) / "opencode" / "auth.json"
        v1_auth_path.parent.mkdir(parents=True, exist_ok=True)
        v1_auth_path.write_text(
            json.dumps({
                PROVIDER_A: {"type": "api", "key": _mint_key()},
                PROVIDER_B: {"type": "api", "key": _mint_key()},
            }),
            encoding="utf-8",
        )
        c3_pre = _inspect_env_state(venv, env1)
        assert c3_pre["config_key_names"] == sorted([PROVIDER_A, PROVIDER_B])
        assert c3_pre["active_v2_names"] == [PROVIDER_A]
        assert c3_pre["v1_names"] == sorted([PROVIDER_A, PROVIDER_B])

        st_d3, res_d3 = ui.request("DELETE", f"/api/backend/opencode/provider/{PROVIDER_A}/auth")
        assert st_d3 == 200 and res_d3.get("ok") is True, f"c3_delete_failed:http={st_d3}:msg={_scrub(res_d3.get('message') or '')}"
        c3_post = _inspect_env_state(venv, env1)
        c3_post_flags = _provider_flags(ui)
        assert c3_post["config_key_names"] == [PROVIDER_B]
        assert c3_post["active_v2_names"] == []
        assert c3_post["v1_names"] == sorted([PROVIDER_A, PROVIDER_B])
        assert c3_post_flags[PROVIDER_A]["has_auth"] is False
        assert c3_post_flags[PROVIDER_B]["has_auth"] is True

        verdict["checks"]["check3_v1_auth_json_beside_v2"] = {
            "ok": True,
            "pre": {k: c3_pre[k] for k in ("config_key_names", "config_key_count", "active_v2_names", "active_v2_count", "v1_names", "v1_count")},
            "post": {k: c3_post[k] for k in ("config_key_names", "config_key_count", "active_v2_names", "active_v2_count", "v1_names", "v1_count")},
            "post_flags": c3_post_flags,
        }

        _stop_avibe(venv, env1)
        _wait_zero_opencode(venv, env1)
        active_env = None

        # =====================================================================
        # ENV 4: Check 4a — Commented opencode.jsonc refusal BEFORE any key or native V2 removal
        # =====================================================================
        env4 = _isolated_env(work_root / "env4_jsonc", venv, oc_bin)
        active_env = env4
        jsonc_path = Path(env4["XDG_CONFIG_HOME"]) / "opencode" / "opencode.jsonc"
        jsonc_path.parent.mkdir(parents=True, exist_ok=True)
        jsonc_content = (
            "// Commented user config that must not be overwritten\n"
            "{\n"
            '  "provider": {\n'
            f'    "{PROVIDER_A}": {{ "options": {{ "apiKey": "{_mint_key()}", "baseURL": "{BASE_URL_A}" }} }},\n'
            f'    "{PROVIDER_B}": {{ "options": {{ "apiKey": "{_mint_key()}", "baseURL": "{BASE_URL_B}" }} }}\n'
            "  }\n"
            "}\n"
        )
        jsonc_path.write_text(jsonc_content, encoding="utf-8")
        jsonc_pre_bytes = jsonc_path.read_bytes()
        jsonc_pre_len = len(jsonc_pre_bytes)
        jsonc_pre_sha = hashlib.sha256(jsonc_pre_bytes).hexdigest()

        _start_avibe(venv, env4)
        ui4 = LocalUiClient()
        _configure_opencode(ui4, oc_bin, enabled=True)
        live_4_jsonc = _wait_live_opencode_v2(ui4, venv, env4)
        # Establish independently revocable synthetic native V2 credential for A via OpenCode 2's own API
        v2_conn_c4 = _create_native_v2_credential(venv, env4, PROVIDER_A, _mint_key())
        c4_pre = _inspect_env_state(venv, env4)
        assert c4_pre["config_path_name"] == "opencode.jsonc"
        assert c4_pre["config_key_names"] == sorted([PROVIDER_A, PROVIDER_B])
        assert c4_pre["active_v2_names"] == [PROVIDER_A]

        st_j, res_j = ui4.request("DELETE", f"/api/backend/opencode/provider/{PROVIDER_A}/auth")
        assert res_j.get("ok") is False, f"jsonc_delete_should_refuse:http={st_j}:ok={res_j.get('ok')}"
        jsonc_post_bytes = jsonc_path.read_bytes()
        jsonc_post_len = len(jsonc_post_bytes)
        jsonc_post_sha = hashlib.sha256(jsonc_post_bytes).hexdigest()
        c4_post = _inspect_env_state(venv, env4)

        assert jsonc_post_len == jsonc_pre_len and jsonc_post_sha == jsonc_pre_sha, "opencode.jsonc modified on refusal!"
        assert c4_post["config_key_names"] == sorted([PROVIDER_A, PROVIDER_B]), "config key removed on refusal!"
        assert c4_post["active_v2_names"] == [PROVIDER_A], "native V2 credential was removed before JSONC refusal!"

        _stop_avibe(venv, env4)
        _wait_zero_opencode(venv, env4)
        active_env = None

        # =====================================================================
        # ENV 5: Check 4b — Separate writable opencode.json control proving synthetic native V2 is revocable
        # =====================================================================
        env5 = _isolated_env(work_root / "env5_writable_control", venv, oc_bin)
        active_env = env5
        json_ctrl_path = Path(env5["XDG_CONFIG_HOME"]) / "opencode" / "opencode.json"
        json_ctrl_path.parent.mkdir(parents=True, exist_ok=True)
        json_ctrl_path.write_text(
            json.dumps({
                "provider": {
                    PROVIDER_A: {"options": {"apiKey": _mint_key(), "baseURL": BASE_URL_A}},
                    PROVIDER_B: {"options": {"apiKey": _mint_key(), "baseURL": BASE_URL_B}},
                }
            }, indent=2) + "\n",
            encoding="utf-8",
        )
        _start_avibe(venv, env5)
        ui5 = LocalUiClient()
        _configure_opencode(ui5, oc_bin, enabled=True)
        live_5_ctrl = _wait_live_opencode_v2(ui5, venv, env5)
        v2_conn_c5 = _create_native_v2_credential(venv, env5, PROVIDER_A, _mint_key())
        c5_pre = _inspect_env_state(venv, env5)
        assert c5_pre["config_path_name"] == "opencode.json"
        assert c5_pre["config_key_names"] == sorted([PROVIDER_A, PROVIDER_B])
        assert c5_pre["active_v2_names"] == [PROVIDER_A]

        st_c5, res_c5 = ui5.request("DELETE", f"/api/backend/opencode/provider/{PROVIDER_A}/auth")
        assert st_c5 == 200 and res_c5.get("ok") is True, f"writable_control_delete_failed:http={st_c5}:msg={_scrub(res_c5.get('message') or '')}"
        c5_post = _inspect_env_state(venv, env5)
        assert c5_post["config_key_names"] == [PROVIDER_B]
        assert c5_post["active_v2_names"] == []

        _stop_avibe(venv, env5)
        _wait_zero_opencode(venv, env5)
        active_env = None

        verdict["checks"]["check4_jsonc_refusal_and_writable_control"] = {
            "ok": True,
            "jsonc_opencode_pid": live_4_jsonc["recorded_servers"][0]["pid"],
            "jsonc_native_v2_created_via_api": v2_conn_c4,
            "jsonc_refusal_http": st_j,
            "jsonc_refusal_ok_flag": res_j.get("ok"),
            "jsonc_refusal_message": _scrub(res_j.get("message") or ""),
            "jsonc_pre_bytes": jsonc_pre_len,
            "jsonc_post_bytes": jsonc_post_len,
            "jsonc_pre_sha256": jsonc_pre_sha,
            "jsonc_post_sha256": jsonc_post_sha,
            "jsonc_bytes_and_sha_unchanged": (jsonc_post_len == jsonc_pre_len and jsonc_post_sha == jsonc_pre_sha),
            "jsonc_pre_state": {k: c4_pre[k] for k in ("config_path_name", "config_key_names", "active_v2_names")},
            "jsonc_post_state": {k: c4_post[k] for k in ("config_path_name", "config_key_names", "active_v2_names")},
            "writable_control_opencode_pid": live_5_ctrl["recorded_servers"][0]["pid"],
            "writable_control_native_v2_created_via_api": v2_conn_c5,
            "writable_control_delete_ok": res_c5.get("ok"),
            "writable_control_pre": {k: c5_pre[k] for k in ("config_path_name", "config_key_names", "active_v2_names")},
            "writable_control_post": {k: c5_post[k] for k in ("config_path_name", "config_key_names", "active_v2_names")},
        }

        verdict["ok"] = True
    except BaseException as exc:
        verdict["ok"] = False
        verdict["failure"] = _scrub(f"{type(exc).__name__}: {exc}")
        raise
    finally:
        if active_env is not None:
            try:
                _stop_avibe(venv, active_env)
            except Exception:
                pass
        rendered = json.dumps(verdict, indent=2, sort_keys=True) + "\n"
        for secret in _SYNTHETIC_SECRETS:
            if secret in rendered:
                raise RuntimeError("secret_leak_detected_in_verdict")
        report_path.parent.mkdir(parents=True, exist_ok=True)
        report_path.write_text(rendered, encoding="utf-8")

    return 0 if verdict["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
