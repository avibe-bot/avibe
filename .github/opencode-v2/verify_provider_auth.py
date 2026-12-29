#!/usr/bin/env python3
"""Isolated hosted verification of OpenCode 2 provider credential lifecycle.

Runs strictly inside a verified loopback-only network namespace as the normal
unprivileged user, against pinned installed artifacts inside disposable
directories with runtime-generated synthetic keys that are never printed,
hashed into reports, or persisted in output. Failure output is strictly
structural (stage, code, exception type, status, counts, timings, line number);
raw stderr, body fragments, and untrusted strings are never emitted.
"""
from __future__ import annotations

import argparse
import errno
import hashlib
import importlib.metadata
import json
import math
import os
import secrets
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

# Exact English refusal literals verified against vibe/i18n/en.json
EXPECTED_DISABLED_MSG = "OpenCode is disabled in your settings."
EXPECTED_JSONC_MSG = (
    "Your OpenCode configuration uses opencode.jsonc. "
    "Edit opencode.jsonc directly so your comments stay intact."
)
ALLOWED_REFUSAL_LITERALS = frozenset({EXPECTED_DISABLED_MSG, EXPECTED_JSONC_MSG})

_SYNTHETIC_SECRETS: list[str] = []


class StageFailure(RuntimeError):
    """Structured fail-closed error carrying ONLY static codes and safe numerics."""

    def __init__(
        self,
        stage: str,
        code: str,
        *,
        http_status: int | None = None,
        returncode: int | None = None,
        stderr_bytes: int | None = None,
    ) -> None:
        super().__init__(code)
        self.stage = stage
        self.code = code
        self.http_status = http_status
        self.returncode = returncode
        self.stderr_bytes = stderr_bytes


def _mint_key() -> str:
    k = "sk-synth-loopback-" + secrets.token_hex(16)
    _SYNTHETIC_SECRETS.append(k)
    return k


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

    def request(self, stage: str, method: str, path: str, payload: Any = None) -> tuple[int, dict[str, Any]]:
        method = method.upper()
        url = urllib.parse.urljoin(self.base_url + "/", path.lstrip("/"))
        headers = {"Accept": "application/json", "Origin": self.base_url}
        data = None
        if method in MUTATING:
            csrf = self._csrf(stage)
            headers["X-Vibe-CSRF-Token"] = csrf
            if payload is not None:
                headers["Content-Type"] = "application/json"
                data = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with self.opener.open(req, timeout=self.timeout) as resp:
                raw = resp.read().decode("utf-8", errors="strict")
                parsed = json.loads(raw) if raw else {}
                if type(parsed) is not dict:
                    raise StageFailure(stage, "ui_response_not_object", http_status=int(resp.status))
                return int(resp.status), parsed
        except urllib.error.HTTPError as exc:
            code_int = int(exc.code)
            raw = exc.read().decode("utf-8", errors="replace")
            try:
                body = json.loads(raw) if raw else {}
            except Exception:
                body = {}
            return code_int, body if type(body) is dict else {}
        except StageFailure:
            raise
        except Exception:
            raise StageFailure(stage, "ui_transport_error") from None

    def _csrf(self, stage: str) -> str:
        status, body = self.request(stage, "GET", "/api/csrf-token")
        tok = body.get("csrf_token")
        if status != 200 or type(tok) is not str or not tok:
            raise StageFailure(stage, "csrf_fetch_failed", http_status=status)
        return tok


def _verify_loopback_netns_and_user(expected_uid: int) -> dict[str, Any]:
    """Fail closed unless running as expected non-root user inside a loopback-only Linux netns."""
    actual_uid = os.getuid()
    actual_euid = os.geteuid()
    if actual_uid != expected_uid or actual_euid != expected_uid or actual_uid == 0:
        raise StageFailure("netns_verify", "unexpected_uid_or_root")

    # 1. Interface list must contain ONLY loopback `lo` in UP state
    p_link = sp.run(["ip", "-o", "link", "show"], stdin=sp.DEVNULL, capture_output=True, text=True, timeout=10.0)
    if p_link.returncode != 0 or p_link.stderr != "":
        raise StageFailure("netns_verify", "ip_link_probe_failed", returncode=p_link.returncode, stderr_bytes=len(p_link.stderr.encode()))
    ifaces: list[str] = []
    lo_up = False
    for line in p_link.stdout.splitlines():
        parts = line.split(":", 2)
        if len(parts) < 3:
            raise StageFailure("netns_verify", "ip_link_malformed")
        name = parts[1].strip().split("@", 1)[0]
        ifaces.append(name)
        if name == "lo" and ("<LOOPBACK,UP" in parts[2] or "state UNKNOWN" in parts[2] or "state UP" in parts[2]):
            lo_up = True
    if ifaces != ["lo"] or not lo_up:
        raise StageFailure("netns_verify", "non_loopback_interface_present")

    # 2. IPv4 & IPv6 non-loopback route tables must be completely empty
    for fam in ("-4", "-6"):
        p_rt = sp.run(["ip", fam, "route", "show"], stdin=sp.DEVNULL, capture_output=True, text=True, timeout=10.0)
        if p_rt.returncode != 0 or p_rt.stderr != "":
            raise StageFailure("netns_verify", "ip_route_probe_failed", returncode=p_rt.returncode, stderr_bytes=len(p_rt.stderr.encode()))
        non_lo = [ln.strip() for ln in p_rt.stdout.splitlines() if ln.strip() and " dev lo " not in f" {ln.strip()} "]
        if non_lo:
            raise StageFailure("netns_verify", "non_loopback_route_present")

    # 3. Direct non-loopback connect attempt MUST fail immediately with ENETUNREACH / EHOSTUNREACH
    blocked_errno: int | None = None
    try:
        with socket.create_connection(("1.1.1.1", 443), timeout=1.0):
            raise StageFailure("netns_verify", "egress_unexpectedly_reachable")
    except OSError as exc:
        blocked_errno = exc.errno
    if blocked_errno not in (errno.ENETUNREACH, errno.EHOSTUNREACH):
        raise StageFailure("netns_verify", "egress_block_not_enetunreach")

    return {
        "ok": True,
        "uid": actual_uid,
        "non_root": actual_uid != 0,
        "interfaces": ifaces,
        "lo_up": lo_up,
        "non_loopback_routes": 0,
        "egress_probe_errno": blocked_errno,
        "egress_blocked_enetunreach": blocked_errno in (errno.ENETUNREACH, errno.EHOSTUNREACH),
    }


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
    return {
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


def _run_checked(stage: str, argv: list[str], env: dict[str, str], timeout: float = 120.0, *, stdin_text: str | None = None) -> str:
    try:
        p = sp.run(
            argv,
            input=stdin_text,
            stdin=(None if stdin_text is not None else sp.DEVNULL),
            capture_output=True,
            text=True,
            env=env,
            timeout=timeout,
        )
    except sp.TimeoutExpired:
        raise StageFailure(stage, "subprocess_timeout") from None
    if p.returncode != 0:
        raise StageFailure(
            stage,
            "subprocess_nonzero_rc",
            returncode=p.returncode,
            stderr_bytes=len((p.stderr or "").encode("utf-8")),
        )
    return (p.stdout or "").strip()


def _wait_health(stage: str, timeout_s: float = 45.0) -> None:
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
    raise StageFailure(stage, "avibe_health_timeout")


def _wait_port_closed(stage: str, timeout_s: float = 20.0) -> None:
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
    raise StageFailure(stage, "port_5123_did_not_close")


def _start_avibe(stage: str, venv: Path, env: dict[str, str]) -> int:
    _run_checked(stage, [str(venv / "bin" / "vibe"), "start", "--no-open-browser"], env, timeout=90.0)
    _wait_health(stage)
    pid_path = Path(env["AVIBE_HOME"]) / "runtime" / "vibe.pid"
    if not pid_path.is_file():
        raise StageFailure(stage, "vibe_pid_missing")
    pid_txt = pid_path.read_text(encoding="utf-8", errors="strict").strip()
    if not pid_txt.isdigit() or int(pid_txt) <= 0:
        raise StageFailure(stage, "vibe_pid_invalid")
    return int(pid_txt)


def _stop_avibe(stage: str, venv: Path, env: dict[str, str]) -> None:
    _run_checked(stage, [str(venv / "bin" / "vibe"), "stop"], env, timeout=60.0)
    _wait_port_closed(stage)


def _configure_opencode(stage: str, ui: LocalUiClient, opencode_bin: Path, *, enabled: bool) -> None:
    st, cfg = ui.request(stage, "GET", "/api/config")
    if st != 200:
        raise StageFailure(stage, "get_config_failed", http_status=st)
    agents = cfg.setdefault("agents", {})
    oc = agents.setdefault("opencode", {})
    oc["enabled"] = enabled
    oc["cli_path"] = str(opencode_bin)
    st2, res = ui.request(stage, "POST", "/api/config", cfg)
    if st2 != 200 or res.get("ok") is False:
        raise StageFailure(stage, "post_config_failed", http_status=st2)
    st3, res3 = ui.request(stage, "PATCH", "/api/models/agents/opencode/mode", {"mode": "direct"})
    if st3 != 200 or res3.get("ok") is False:
        raise StageFailure(stage, "patch_mode_direct_failed", http_status=st3)


def _inspect_env_state(
    stage: str,
    venv: Path,
    env: dict[str, str],
    *,
    expected_b_key: str | None = None,
    expected_b_base_url: str | None = None,
) -> dict[str, Any]:
    """Read-only subprocess inspection inside exact isolated env.

    Fails closed on any pgrep error, stderr, or malformed PID output.
    Compares survivor B's key locally in memory via stdin; returns booleans only (never key values/hashes/prefixes).
    """
    code = r'''
import json, os, subprocess as sp, sys
from pathlib import Path
from modules.agents.opencode.credentials import read_v2_credential_metadata_sync
from modules.agents.opencode.server import recorded_servers
from vibe.opencode_config import (
    load_first_opencode_user_config,
    opencode_provider_settings,
    read_opencode_provider_auth_entries,
)

req = json.loads(sys.stdin.read())
exp_b_key = req.get("expected_b_key")
exp_b_url = req.get("expected_b_base_url")
prov_b = req.get("provider_b")

probe = load_first_opencode_user_config()
cfg_key_names = sorted(
    pid for pid, pcfg in probe.providers.items()
    if isinstance(opencode_provider_settings(pcfg).get("apiKey"), str)
    and opencode_provider_settings(pcfg).get("apiKey", "").strip()
)

b_key_match = None
b_url_match = None
if exp_b_key is not None:
    b_settings = opencode_provider_settings(probe.providers.get(prov_b))
    b_key_match = (b_settings.get("apiKey") == exp_b_key)
if exp_b_url is not None:
    b_settings = opencode_provider_settings(probe.providers.get(prov_b))
    b_url_match = (b_settings.get("baseURL") == exp_b_url)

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
    {"pid": int(pid), "port": int(info["port"]) if info.get("port") is not None else None, "protocol": info.get("protocol")}
    for pid, _path, info in recorded_servers()
]

# Strict OS process probe: only rc 0 (found) or rc 1 (none, empty stdout) with empty stderr allowed.
pg = sp.run(["pgrep", "-x", "opencode"], stdin=sp.DEVNULL, capture_output=True, text=True, timeout=10.0)
if pg.stderr != "" or pg.returncode not in (0, 1):
    sys.exit(42)
if pg.returncode == 1:
    if pg.stdout.strip() != "":
        sys.exit(43)
    os_oc_pids = []
else:
    toks = pg.stdout.split()
    if not toks or any(not t.isdigit() or int(t) <= 0 for t in toks):
        sys.exit(44)
    os_oc_pids = sorted(int(t) for t in toks)

print(json.dumps({
    "config_path_name": probe.path.name if probe.path else None,
    "config_key_names": cfg_key_names,
    "config_key_count": len(cfg_key_names),
    "survivor_b_key_exact_match": b_key_match,
    "survivor_b_base_url_exact_match": b_url_match,
    "v2_total_rows": len(v2_rows),
    "active_v2_names": active_v2,
    "active_v2_count": len(active_v2),
    "v1_names": v1_names,
    "v1_count": len(v1_names),
    "recorded_servers": servers,
    "os_opencode_pids": os_oc_pids,
    "os_opencode_count": len(os_oc_pids),
}, sort_keys=True))
'''
    req_in = json.dumps({
        "provider_b": PROVIDER_B,
        "expected_b_key": expected_b_key,
        "expected_b_base_url": expected_b_base_url,
    })
    out = _run_checked(stage, [str(venv / "bin" / "python"), "-IBc", code], env, timeout=30.0, stdin_text=req_in)
    try:
        parsed = json.loads(out)
    except Exception:
        raise StageFailure(stage, "inspect_invalid_json") from None
    if type(parsed) is not dict:
        raise StageFailure(stage, "inspect_not_dict")
    return parsed


def _create_native_v2_credential(stage: str, venv: Path, env: dict[str, str], provider_id: str, synthetic_key: str) -> dict[str, Any]:
    """Create a synthetic native V2 credential via OpenCode 2's documented global API (POST /api/credential).

    Zero raw SQLite DB writes and zero external egress. Returns structural booleans/PIDs only (no ID prefixes).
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
        sys.exit(51)
    pid, _path, info = servers[0]
    if info.get("protocol") != "v2":
        sys.exit(52)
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
            sys.exit(53)
        return {
            "created": True,
            "api": "POST /api/credential",
            "server_pid": int(pid),
            "protocol": "v2",
            "provider_id": provider_id,
            "active": True,
        }
    finally:
        await client.close_http_session()

print(json.dumps(asyncio.run(run()), sort_keys=True))
'''
    out = _run_checked(stage, [str(venv / "bin" / "python"), "-IBc", code, provider_id], env, timeout=45.0, stdin_text=synthetic_key + "\n")
    try:
        return json.loads(out)
    except Exception:
        raise StageFailure(stage, "native_v2_create_invalid_json") from None


def _provider_flags(stage: str, ui: LocalUiClient) -> dict[str, dict[str, Any]]:
    st, body = ui.request(stage, "GET", "/api/backend/opencode/providers")
    if st != 200 or body.get("ok") is not True:
        raise StageFailure(stage, "get_providers_failed", http_status=st)
    out: dict[str, dict[str, Any]] = {}
    for p in body.get("providers") or []:
        if not isinstance(p, dict):
            continue
        pid = p.get("id")
        if pid in (PROVIDER_A, PROVIDER_B):
            auth_type = p.get("active_auth_type")
            safe_auth = auth_type if auth_type in ("api", "oauth", None) else "other"
            out[pid] = {
                "configured": bool(p.get("configured")),
                "has_auth": bool(p.get("has_auth")),
                "active_auth_type": safe_auth,
            }
    if PROVIDER_A not in out or PROVIDER_B not in out:
        raise StageFailure(stage, "providers_missing_from_catalog")
    return out


def _assert_live_v2_in_os(stage: str, snap: dict[str, Any]) -> int:
    servers = snap.get("recorded_servers") or []
    os_pids = snap.get("os_opencode_pids") or []
    if len(servers) != 1 or servers[0].get("protocol") != "v2":
        raise StageFailure(stage, "opencode_v2_not_sole_live_server")
    pid = int(servers[0]["pid"])
    if pid not in os_pids:
        raise StageFailure(stage, "opencode_v2_pid_not_in_os_table")
    return pid


def _assert_zero_opencode(stage: str, snap: dict[str, Any]) -> None:
    if snap.get("recorded_servers") or snap.get("os_opencode_pids"):
        raise StageFailure(stage, "opencode_expected_stopped_but_running")


def _wait_zero_opencode(
    stage: str,
    venv: Path,
    env: dict[str, str],
    *,
    expected_b_key: str | None = None,
    expected_b_base_url: str | None = None,
    timeout_s: float = 20.0,
) -> dict[str, Any]:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        snap = _inspect_env_state(stage, venv, env, expected_b_key=expected_b_key, expected_b_base_url=expected_b_base_url)
        if not snap["recorded_servers"] and not snap["os_opencode_pids"]:
            return snap
        time.sleep(0.5)
    raise StageFailure(stage, "opencode_stop_timeout")


def _wait_live_opencode_v2(
    stage: str,
    ui: LocalUiClient,
    venv: Path,
    env: dict[str, str],
    *,
    expected_b_key: str | None = None,
    expected_b_base_url: str | None = None,
    timeout_s: float = 45.0,
) -> tuple[dict[str, Any], dict[str, dict[str, Any]], int]:
    """Require BOTH a successful /providers catalog read AND recorded live V2 PID present in OS table."""
    deadline = time.monotonic() + timeout_s
    last_err_code = "opencode_v2_start_timeout"
    while time.monotonic() < deadline:
        st, body = ui.request(stage, "GET", "/api/backend/opencode/providers")
        if st == 200 and body.get("ok") is True:
            snap = _inspect_env_state(stage, venv, env, expected_b_key=expected_b_key, expected_b_base_url=expected_b_base_url)
            servers = snap.get("recorded_servers") or []
            os_pids = snap.get("os_opencode_pids") or []
            if len(servers) == 1 and servers[0].get("protocol") == "v2" and int(servers[0]["pid"]) in os_pids:
                flags = _provider_flags(stage, ui)
                return snap, flags, int(servers[0]["pid"])
            last_err_code = "opencode_v2_pid_missing_after_catalog"
        else:
            last_err_code = "catalog_not_ready"
        time.sleep(1.0)
    raise StageFailure(stage, last_err_code)


def _disk_summary(snap: dict[str, Any]) -> dict[str, Any]:
    return {
        "config_path_name": snap["config_path_name"],
        "config_key_names": snap["config_key_names"],
        "config_key_count": snap["config_key_count"],
        "survivor_b_key_exact_match": snap["survivor_b_key_exact_match"],
        "survivor_b_base_url_exact_match": snap["survivor_b_base_url_exact_match"],
        "active_v2_names": snap["active_v2_names"],
        "active_v2_count": snap["active_v2_count"],
        "v2_total_rows": snap["v2_total_rows"],
        "v1_names": snap["v1_names"],
        "v1_count": snap["v1_count"],
        "os_opencode_count": snap["os_opencode_count"],
    }


def _check_refusal_literal(stage: str, http_status: int, body: dict[str, Any], expected_literal: str) -> str:
    if expected_literal not in ALLOWED_REFUSAL_LITERALS:
        raise StageFailure(stage, "invalid_expected_literal")
    if http_status != 200:
        raise StageFailure(stage, "refusal_unexpected_http", http_status=http_status)
    if body.get("ok") is not False:
        raise StageFailure(stage, "refusal_ok_not_false", http_status=http_status)
    if body.get("message") != expected_literal:
        raise StageFailure(stage, "refusal_message_mismatch", http_status=http_status)
    return expected_literal


def _first_local_tb_line(tb) -> int | None:
    this_file = str(Path(__file__).resolve())
    line_no: int | None = None
    cur = tb
    while cur is not None:
        if str(Path(cur.tb_frame.f_code.co_filename).resolve()) == this_file:
            line_no = cur.tb_lineno
        cur = cur.tb_next
    return line_no


def main() -> int:
    t0_mono = time.monotonic()
    ap = argparse.ArgumentParser()
    ap.add_argument("--venv", required=True)
    ap.add_argument("--opencode-bin", required=True)
    ap.add_argument("--work-root", required=True)
    ap.add_argument("--report", required=True)
    ap.add_argument("--expected-uid", type=int, required=True)
    args = ap.parse_args()

    venv = Path(args.venv).resolve()
    oc_bin = Path(args.opencode_bin).resolve()
    work_root = Path(args.work_root).resolve()
    report_path = Path(args.report).resolve()
    work_root.mkdir(parents=True, exist_ok=True, mode=0o700)

    stage = "init"
    verdict: dict[str, Any] = {
        "ok": False,
        "providers_tested": {"A": PROVIDER_A, "B": PROVIDER_B},
        "isolation": {},
        "checks": {},
        "cleanup": {"attempted": False, "ok": True, "stopped_envs": []},
    }

    active_env: tuple[str, dict[str, str]] | None = None
    try:
        # 0. Verify loopback-only Linux netns + non-root normal user BEFORE starting any service!
        stage = "netns_verify"
        verdict["isolation"] = _verify_loopback_netns_and_user(args.expected_uid)

        stage = "versions"
        verdict["vibe_version"] = _run_checked(stage, [str(venv / "bin" / "vibe"), "version"], {"PATH": str(venv / "bin")})
        verdict["opencode_version"] = _run_checked(stage, [str(oc_bin), "--version"], {"PATH": str(oc_bin.parent)})
        verdict["installed_packages"] = {
            pkg: importlib.metadata.version(pkg)
            for pkg in ("avibe-os", "apscheduler", "opentelemetry-api", "pypdf")
        }

        # =====================================================================
        # ENV 1: Checks 1, 2, and 3
        # =====================================================================
        stage = "env1_start"
        env1 = _isolated_env(work_root / "env1", venv, oc_bin)
        active_env = ("env1", env1)
        vibe_pid_1 = _start_avibe(stage, venv, env1)
        ui = LocalUiClient()
        _configure_opencode(stage, ui, oc_bin, enabled=True)
        _, _, oc_pid_initial = _wait_live_opencode_v2(stage, ui, venv, env1)

        # --- CHECK 1: Two providers A & B -> prove running right before delete -> delete A -> restart ---
        stage = "check1_save_ab"
        key_a_1 = _mint_key()
        key_b_orig = _mint_key()
        st_a, res_a = ui.request(stage, "POST", f"/api/backend/opencode/provider/{PROVIDER_A}/auth", {"api_key": key_a_1, "base_url": BASE_URL_A})
        if st_a != 200 or res_a.get("ok") is not True:
            raise StageFailure(stage, "save_a_failed", http_status=st_a)
        st_b, res_b = ui.request(stage, "POST", f"/api/backend/opencode/provider/{PROVIDER_B}/auth", {"api_key": key_b_orig, "base_url": BASE_URL_B})
        if st_b != 200 or res_b.get("ok") is not True:
            raise StageFailure(stage, "save_b_failed", http_status=st_b)

        # Prove live V2 PID in OS table IMMEDIATELY before running delete AFTER both saves!
        stage = "check1_precheck_before_delete"
        c1_pre_disk, c1_pre_flags, oc_pid_pre_del = _wait_live_opencode_v2(
            stage, ui, venv, env1, expected_b_key=key_b_orig, expected_b_base_url=BASE_URL_B
        )
        if not (c1_pre_flags[PROVIDER_A]["has_auth"] and c1_pre_flags[PROVIDER_B]["has_auth"]):
            raise StageFailure(stage, "precheck_has_auth_false")
        if c1_pre_disk["config_key_names"] != sorted([PROVIDER_A, PROVIDER_B]) or c1_pre_disk["survivor_b_key_exact_match"] is not True:
            raise StageFailure(stage, "precheck_config_keys_invalid")

        stage = "check1_delete_a_running"
        st_d1, res_d1 = ui.request(stage, "DELETE", f"/api/backend/opencode/provider/{PROVIDER_A}/auth")
        if st_d1 != 200 or res_d1.get("ok") is not True:
            raise StageFailure(stage, "delete_a_failed", http_status=st_d1)

        # Read post-delete state AND capture the LAST pre-stop OpenCode generation PID!
        stage = "check1_post_delete"
        c1_post_disk, c1_post_flags, oc_pid_last_pre_stop = _wait_live_opencode_v2(
            stage, ui, venv, env1, expected_b_key=key_b_orig, expected_b_base_url=BASE_URL_B
        )
        if c1_post_flags[PROVIDER_A]["has_auth"] is not False or c1_post_flags[PROVIDER_B]["has_auth"] is not True:
            raise StageFailure(stage, "post_delete_flags_invalid")
        if c1_post_disk["config_key_names"] != [PROVIDER_B] or c1_post_disk["survivor_b_key_exact_match"] is not True or c1_post_disk["survivor_b_base_url_exact_match"] is not True:
            raise StageFailure(stage, "post_delete_survivor_b_drifted")

        # Full restart of BOTH Avibe and OpenCode 2; compare against LAST pre-stop generation!
        stage = "check1_full_restart"
        _stop_avibe(stage, venv, env1)
        _wait_zero_opencode(stage, venv, env1, expected_b_key=key_b_orig, expected_b_base_url=BASE_URL_B)
        vibe_pid_2 = _start_avibe(stage, venv, env1)
        if vibe_pid_2 == vibe_pid_1:
            raise StageFailure(stage, "vibe_pid_did_not_change_on_restart")
        ui = LocalUiClient()
        c1_restart_disk, c1_restart_flags, oc_pid_restarted = _wait_live_opencode_v2(
            stage, ui, venv, env1, expected_b_key=key_b_orig, expected_b_base_url=BASE_URL_B
        )
        if oc_pid_restarted in (oc_pid_initial, oc_pid_pre_del, oc_pid_last_pre_stop):
            raise StageFailure(stage, "opencode_pid_did_not_change_vs_last_pre_stop")
        if c1_restart_flags[PROVIDER_A]["has_auth"] is not False or c1_restart_flags[PROVIDER_B]["has_auth"] is not True:
            raise StageFailure(stage, "post_restart_flags_invalid")
        if c1_restart_disk["config_key_names"] != [PROVIDER_B] or c1_restart_disk["survivor_b_key_exact_match"] is not True or c1_restart_disk["survivor_b_base_url_exact_match"] is not True:
            raise StageFailure(stage, "post_restart_survivor_b_drifted")

        verdict["checks"]["check1_two_providers_and_restart"] = {
            "ok": True,
            "vibe_pid_before_restart": vibe_pid_1,
            "vibe_pid_after_restart": vibe_pid_2,
            "opencode_pid_initial": oc_pid_initial,
            "opencode_pid_immediately_before_delete": oc_pid_pre_del,
            "opencode_pid_last_pre_stop": oc_pid_last_pre_stop,
            "opencode_pid_after_restart": oc_pid_restarted,
            "restarted_distinct_from_last_pre_stop": (vibe_pid_2 != vibe_pid_1 and oc_pid_restarted != oc_pid_last_pre_stop),
            "protocol": "v2",
            "precheck_flags": c1_pre_flags,
            "precheck_disk": _disk_summary(c1_pre_disk),
            "post_delete_flags": c1_post_flags,
            "post_delete_disk": _disk_summary(c1_post_disk),
            "post_restart_flags": c1_restart_flags,
            "post_restart_disk": _disk_summary(c1_restart_disk),
        }

        # --- CHECK 2: Genuinely stopped config-only delete + disabled active native V2 refusal ---
        stage = "check2_stopped_config_only"
        st_a2, res_a2 = ui.request(stage, "POST", f"/api/backend/opencode/provider/{PROVIDER_A}/auth", {"api_key": _mint_key(), "base_url": BASE_URL_A})
        if st_a2 != 200 or res_a2.get("ok") is not True:
            raise StageFailure(stage, "save_a_c2_failed", http_status=st_a2)
        _configure_opencode(stage, ui, oc_bin, enabled=False)
        c2_stop_pre = _wait_zero_opencode(stage, venv, env1, expected_b_key=key_b_orig, expected_b_base_url=BASE_URL_B)
        _assert_zero_opencode(stage, c2_stop_pre)
        if c2_stop_pre["config_key_names"] != sorted([PROVIDER_A, PROVIDER_B]) or c2_stop_pre["active_v2_count"] != 0 or c2_stop_pre["survivor_b_key_exact_match"] is not True:
            raise StageFailure(stage, "c2_stopped_pre_invalid")

        st_d2, res_d2 = ui.request(stage, "DELETE", f"/api/backend/opencode/provider/{PROVIDER_A}/auth")
        if st_d2 != 200 or res_d2.get("ok") is not True:
            raise StageFailure(stage, "stopped_config_only_delete_failed", http_status=st_d2)
        c2_stop_post = _inspect_env_state(stage, venv, env1, expected_b_key=key_b_orig, expected_b_base_url=BASE_URL_B)
        _assert_zero_opencode(stage, c2_stop_post)
        if c2_stop_post["config_key_names"] != [PROVIDER_B] or c2_stop_post["survivor_b_key_exact_match"] is not True or c2_stop_post["survivor_b_base_url_exact_match"] is not True:
            raise StageFailure(stage, "c2_stopped_post_survivor_b_drifted")

        # Re-enable OpenCode & verify via fresh GET
        stage = "check2_reenable_verify"
        _configure_opencode(stage, ui, oc_bin, enabled=True)
        c2_reen_disk, c2_reen_flags, oc_pid_c2_reen = _wait_live_opencode_v2(
            stage, ui, venv, env1, expected_b_key=key_b_orig, expected_b_base_url=BASE_URL_B
        )
        if c2_reen_flags[PROVIDER_A]["has_auth"] is not False or c2_reen_flags[PROVIDER_B]["has_auth"] is not True or c2_reen_disk["survivor_b_key_exact_match"] is not True:
            raise StageFailure(stage, "c2_reenable_state_invalid")

        # 2b. Active native V2 login while disabled MUST refuse with HTTP 200 + exact EXPECTED_DISABLED_MSG!
        stage = "check2_disabled_native_v2_refusal"
        v2_conn_c2 = _create_native_v2_credential(stage, venv, env1, PROVIDER_A, _mint_key())
        c2_nat_pre = _inspect_env_state(stage, venv, env1, expected_b_key=key_b_orig, expected_b_base_url=BASE_URL_B)
        _assert_live_v2_in_os(stage, c2_nat_pre)
        if c2_nat_pre["active_v2_names"] != [PROVIDER_A]:
            raise StageFailure(stage, "c2_native_v2_not_active")
        c2_nat_pre_flags = _provider_flags(stage, ui)
        if c2_nat_pre_flags[PROVIDER_A]["has_auth"] is not True:
            raise StageFailure(stage, "c2_native_v2_not_surfaced")

        _configure_opencode(stage, ui, oc_bin, enabled=False)
        c2_dis_pre = _wait_zero_opencode(stage, venv, env1, expected_b_key=key_b_orig, expected_b_base_url=BASE_URL_B)
        _assert_zero_opencode(stage, c2_dis_pre)
        if c2_dis_pre["active_v2_names"] != [PROVIDER_A]:
            raise StageFailure(stage, "c2_disabled_pre_v2_missing")

        st_ref, res_ref = ui.request(stage, "DELETE", f"/api/backend/opencode/provider/{PROVIDER_A}/auth")
        matched_disabled_msg = _check_refusal_literal(stage, st_ref, res_ref, EXPECTED_DISABLED_MSG)
        c2_dis_post = _inspect_env_state(stage, venv, env1, expected_b_key=key_b_orig, expected_b_base_url=BASE_URL_B)
        _assert_zero_opencode(stage, c2_dis_post)
        if c2_dis_post["active_v2_names"] != [PROVIDER_A] or c2_dis_post["survivor_b_key_exact_match"] is not True:
            raise StageFailure(stage, "c2_disabled_refusal_mutated_state")

        # Re-enable OpenCode -> verify live in OS -> revoke cleanly
        stage = "check2_reenable_revoke_native_v2"
        _configure_opencode(stage, ui, oc_bin, enabled=True)
        _, _, oc_pid_c2_rev_pre = _wait_live_opencode_v2(stage, ui, venv, env1, expected_b_key=key_b_orig, expected_b_base_url=BASE_URL_B)
        st_rev, res_rev = ui.request(stage, "DELETE", f"/api/backend/opencode/provider/{PROVIDER_A}/auth")
        if st_rev != 200 or res_rev.get("ok") is not True:
            raise StageFailure(stage, "c2_reenabled_revoke_failed", http_status=st_rev)
        c2_rev_disk, c2_rev_flags, oc_pid_c2_rev_post = _wait_live_opencode_v2(
            stage, ui, venv, env1, expected_b_key=key_b_orig, expected_b_base_url=BASE_URL_B
        )
        if c2_rev_disk["active_v2_names"] != [] or c2_rev_disk["config_key_names"] != [PROVIDER_B] or c2_rev_disk["survivor_b_key_exact_match"] is not True:
            raise StageFailure(stage, "c2_revoked_state_invalid")

        verdict["checks"]["check2_running_stopped_and_disabled_native_refusal"] = {
            "ok": True,
            "stopped_pre_disk": _disk_summary(c2_stop_pre),
            "stopped_post_disk": _disk_summary(c2_stop_post),
            "stopped_config_only_delete_ok": True,
            "reenabled_opencode_pid": oc_pid_c2_reen,
            "reenabled_flags": c2_reen_flags,
            "reenabled_disk": _disk_summary(c2_reen_disk),
            "native_v2_created": v2_conn_c2,
            "disabled_refusal_http": st_ref,
            "disabled_refusal_ok_flag": False,
            "disabled_refusal_exact_match": True,
            "disabled_refusal_literal": matched_disabled_msg,
            "disabled_pre_disk": _disk_summary(c2_dis_pre),
            "disabled_post_disk": _disk_summary(c2_dis_post),
            "reenabled_pid_before_revoke": oc_pid_c2_rev_pre,
            "reenabled_pid_after_revoke": oc_pid_c2_rev_post,
            "revoked_disk": _disk_summary(c2_rev_disk),
            "revoked_flags": c2_rev_flags,
        }

        # --- CHECK 3: Same-provider V1 auth.json entry beside config key & native V2 on OpenCode 2 ---
        stage = "check3_v1_beside_v2"
        st_a3, res_a3 = ui.request(stage, "POST", f"/api/backend/opencode/provider/{PROVIDER_A}/auth", {"api_key": _mint_key(), "base_url": BASE_URL_A})
        if st_a3 != 200 or res_a3.get("ok") is not True:
            raise StageFailure(stage, "c3_save_a_failed", http_status=st_a3)
        _, _, oc_pid_c3_pre = _wait_live_opencode_v2(stage, ui, venv, env1, expected_b_key=key_b_orig, expected_b_base_url=BASE_URL_B)
        _create_native_v2_credential(stage, venv, env1, PROVIDER_A, _mint_key())

        v1_auth_path = Path(env1["XDG_DATA_HOME"]) / "opencode" / "auth.json"
        v1_auth_path.parent.mkdir(parents=True, exist_ok=True)
        v1_auth_path.write_text(
            json.dumps({
                PROVIDER_A: {"type": "api", "key": _mint_key()},
                PROVIDER_B: {"type": "api", "key": _mint_key()},
            }),
            encoding="utf-8",
        )
        v1_pre_bytes = v1_auth_path.read_bytes()
        c3_pre = _inspect_env_state(stage, venv, env1, expected_b_key=key_b_orig, expected_b_base_url=BASE_URL_B)
        _assert_live_v2_in_os(stage, c3_pre)
        if c3_pre["config_key_names"] != sorted([PROVIDER_A, PROVIDER_B]) or c3_pre["active_v2_names"] != [PROVIDER_A] or c3_pre["v1_names"] != sorted([PROVIDER_A, PROVIDER_B]):
            raise StageFailure(stage, "c3_pre_state_invalid")

        st_d3, res_d3 = ui.request(stage, "DELETE", f"/api/backend/opencode/provider/{PROVIDER_A}/auth")
        if st_d3 != 200 or res_d3.get("ok") is not True:
            raise StageFailure(stage, "c3_delete_failed", http_status=st_d3)
        v1_post_bytes = v1_auth_path.read_bytes()
        c3_post, c3_post_flags, oc_pid_c3_post = _wait_live_opencode_v2(
            stage, ui, venv, env1, expected_b_key=key_b_orig, expected_b_base_url=BASE_URL_B
        )
        if (
            c3_post["config_key_names"] != [PROVIDER_B]
            or c3_post["active_v2_names"] != []
            or c3_post["v1_names"] != sorted([PROVIDER_A, PROVIDER_B])
            or v1_post_bytes != v1_pre_bytes
            or c3_post["survivor_b_key_exact_match"] is not True
            or c3_post_flags[PROVIDER_A]["has_auth"] is not False
            or c3_post_flags[PROVIDER_B]["has_auth"] is not True
        ):
            raise StageFailure(stage, "c3_post_state_invalid")

        verdict["checks"]["check3_v1_auth_json_beside_v2"] = {
            "ok": True,
            "opencode_pid_before_delete": oc_pid_c3_pre,
            "opencode_pid_after_delete": oc_pid_c3_post,
            "pre": _disk_summary(c3_pre),
            "post": _disk_summary(c3_post),
            "v1_bytes_len": len(v1_post_bytes),
            "v1_bytes_exact_unchanged": (v1_post_bytes == v1_pre_bytes),
            "post_flags": c3_post_flags,
        }

        stage = "env1_stop"
        _stop_avibe(stage, venv, env1)
        _wait_zero_opencode(stage, venv, env1)
        verdict["cleanup"]["stopped_envs"].append("env1")
        active_env = None

        # =====================================================================
        # ENV 4: Check 4a — Commented opencode.jsonc refusal BEFORE any key or native V2 removal
        # =====================================================================
        stage = "check4_jsonc_setup"
        env4 = _isolated_env(work_root / "env4_jsonc", venv, oc_bin)
        active_env = ("env4_jsonc", env4)
        key_b_c4 = _mint_key()
        jsonc_path = Path(env4["XDG_CONFIG_HOME"]) / "opencode" / "opencode.jsonc"
        jsonc_path.parent.mkdir(parents=True, exist_ok=True)
        jsonc_path.write_text(
            "// Commented user config that must not be overwritten\n"
            "{\n"
            '  "provider": {\n'
            f'    "{PROVIDER_A}": {{ "options": {{ "apiKey": "{_mint_key()}", "baseURL": "{BASE_URL_A}" }} }},\n'
            f'    "{PROVIDER_B}": {{ "options": {{ "apiKey": "{key_b_c4}", "baseURL": "{BASE_URL_B}" }} }}\n'
            "  }\n"
            "}\n",
            encoding="utf-8",
        )
        jsonc_pre_bytes = jsonc_path.read_bytes()
        jsonc_pre_len = len(jsonc_pre_bytes)
        jsonc_pre_sha = hashlib.sha256(jsonc_pre_bytes).hexdigest()

        _start_avibe(stage, venv, env4)
        ui4 = LocalUiClient()
        _configure_opencode(stage, ui4, oc_bin, enabled=True)
        _, _, oc_pid_c4 = _wait_live_opencode_v2(stage, ui4, venv, env4, expected_b_key=key_b_c4, expected_b_base_url=BASE_URL_B)
        v2_conn_c4 = _create_native_v2_credential(stage, venv, env4, PROVIDER_A, _mint_key())
        c4_pre = _inspect_env_state(stage, venv, env4, expected_b_key=key_b_c4, expected_b_base_url=BASE_URL_B)
        _assert_live_v2_in_os(stage, c4_pre)
        if c4_pre["config_path_name"] != "opencode.jsonc" or c4_pre["config_key_names"] != sorted([PROVIDER_A, PROVIDER_B]) or c4_pre["active_v2_names"] != [PROVIDER_A]:
            raise StageFailure(stage, "c4_jsonc_pre_invalid")

        stage = "check4_jsonc_delete_refusal"
        st_j, res_j = ui4.request(stage, "DELETE", f"/api/backend/opencode/provider/{PROVIDER_A}/auth")
        matched_jsonc_msg = _check_refusal_literal(stage, st_j, res_j, EXPECTED_JSONC_MSG)
        jsonc_post_bytes = jsonc_path.read_bytes()
        jsonc_post_len = len(jsonc_post_bytes)
        jsonc_post_sha = hashlib.sha256(jsonc_post_bytes).hexdigest()
        c4_post = _inspect_env_state(stage, venv, env4, expected_b_key=key_b_c4, expected_b_base_url=BASE_URL_B)
        if (
            jsonc_post_len != jsonc_pre_len
            or jsonc_post_sha != jsonc_pre_sha
            or c4_post["config_key_names"] != sorted([PROVIDER_A, PROVIDER_B])
            or c4_post["active_v2_names"] != [PROVIDER_A]
            or c4_post["survivor_b_key_exact_match"] is not True
        ):
            raise StageFailure(stage, "c4_jsonc_mutated_on_refusal")

        stage = "env4_stop"
        _stop_avibe(stage, venv, env4)
        _wait_zero_opencode(stage, venv, env4)
        verdict["cleanup"]["stopped_envs"].append("env4_jsonc")
        active_env = None

        # =====================================================================
        # ENV 5: Check 4b — Separate writable opencode.json control proving native V2 revocability
        # =====================================================================
        stage = "check4_writable_control"
        env5 = _isolated_env(work_root / "env5_writable_control", venv, oc_bin)
        active_env = ("env5_writable_control", env5)
        key_b_c5 = _mint_key()
        json_ctrl_path = Path(env5["XDG_CONFIG_HOME"]) / "opencode" / "opencode.json"
        json_ctrl_path.parent.mkdir(parents=True, exist_ok=True)
        json_ctrl_path.write_text(
            json.dumps({
                "provider": {
                    PROVIDER_A: {"options": {"apiKey": _mint_key(), "baseURL": BASE_URL_A}},
                    PROVIDER_B: {"options": {"apiKey": key_b_c5, "baseURL": BASE_URL_B}},
                }
            }, indent=2) + "\n",
            encoding="utf-8",
        )
        _start_avibe(stage, venv, env5)
        ui5 = LocalUiClient()
        _configure_opencode(stage, ui5, oc_bin, enabled=True)
        _, _, oc_pid_c5 = _wait_live_opencode_v2(stage, ui5, venv, env5, expected_b_key=key_b_c5, expected_b_base_url=BASE_URL_B)
        v2_conn_c5 = _create_native_v2_credential(stage, venv, env5, PROVIDER_A, _mint_key())
        c5_pre = _inspect_env_state(stage, venv, env5, expected_b_key=key_b_c5, expected_b_base_url=BASE_URL_B)
        _assert_live_v2_in_os(stage, c5_pre)
        if c5_pre["config_path_name"] != "opencode.json" or c5_pre["config_key_names"] != sorted([PROVIDER_A, PROVIDER_B]) or c5_pre["active_v2_names"] != [PROVIDER_A]:
            raise StageFailure(stage, "c5_writable_pre_invalid")

        st_c5, res_c5 = ui5.request(stage, "DELETE", f"/api/backend/opencode/provider/{PROVIDER_A}/auth")
        if st_c5 != 200 or res_c5.get("ok") is not True:
            raise StageFailure(stage, "c5_writable_delete_failed", http_status=st_c5)
        c5_post, _, _ = _wait_live_opencode_v2(stage, ui5, venv, env5, expected_b_key=key_b_c5, expected_b_base_url=BASE_URL_B)
        if c5_post["config_key_names"] != [PROVIDER_B] or c5_post["active_v2_names"] != [] or c5_post["survivor_b_key_exact_match"] is not True:
            raise StageFailure(stage, "c5_writable_post_invalid")

        stage = "env5_stop"
        _stop_avibe(stage, venv, env5)
        _wait_zero_opencode(stage, venv, env5)
        verdict["cleanup"]["stopped_envs"].append("env5_writable_control")
        active_env = None

        verdict["checks"]["check4_jsonc_refusal_and_writable_control"] = {
            "ok": True,
            "jsonc_opencode_pid": oc_pid_c4,
            "jsonc_native_v2_created": v2_conn_c4,
            "jsonc_refusal_http": st_j,
            "jsonc_refusal_ok_flag": False,
            "jsonc_refusal_exact_match": True,
            "jsonc_refusal_literal": matched_jsonc_msg,
            "jsonc_pre_bytes": jsonc_pre_len,
            "jsonc_post_bytes": jsonc_post_len,
            "jsonc_pre_sha256": jsonc_pre_sha,
            "jsonc_post_sha256": jsonc_post_sha,
            "jsonc_bytes_and_sha_unchanged": (jsonc_post_len == jsonc_pre_len and jsonc_post_sha == jsonc_pre_sha),
            "jsonc_pre_disk": _disk_summary(c4_pre),
            "jsonc_post_disk": _disk_summary(c4_post),
            "writable_control_opencode_pid": oc_pid_c5,
            "writable_control_native_v2_created": v2_conn_c5,
            "writable_control_delete_ok": True,
            "writable_control_pre_disk": _disk_summary(c5_pre),
            "writable_control_post_disk": _disk_summary(c5_post),
        }

        verdict["ok"] = True
    except BaseException as exc:
        verdict["ok"] = False
        failure_rec: dict[str, Any] = {
            "stage": exc.stage if isinstance(exc, StageFailure) else stage,
            "code": exc.code if isinstance(exc, StageFailure) else "unexpected_exception",
            "exception_type": type(exc).__name__,
            "first_failing_line": _first_local_tb_line(exc.__traceback__),
            "elapsed_ms": math.ceil(max(0.0, time.monotonic() - t0_mono) * 1000.0),
        }
        if isinstance(exc, StageFailure):
            if exc.http_status is not None:
                failure_rec["http_status"] = exc.http_status
            if exc.returncode is not None:
                failure_rec["returncode"] = exc.returncode
            if exc.stderr_bytes is not None:
                failure_rec["stderr_bytes"] = exc.stderr_bytes
        verdict["failure"] = failure_rec

        # Preserve safe structural fault snapshot BEFORE teardown (never masks first failure)
        if active_env is not None:
            env_name, env_dict = active_env
            try:
                snap = _inspect_env_state("fault_snapshot", venv, env_dict)
                verdict["fault_snapshot"] = {"ok": True, "env": env_name, "disk": _disk_summary(snap)}
            except BaseException as snap_exc:
                verdict["fault_snapshot"] = {"ok": False, "env": env_name, "exception_type": type(snap_exc).__name__}
    finally:
        if active_env is not None:
            env_name, env_dict = active_env
            verdict["cleanup"]["attempted"] = True
            try:
                _stop_avibe("cleanup_stop", venv, env_dict)
                _wait_zero_opencode("cleanup_zero_opencode", venv, env_dict)
                verdict["cleanup"]["stopped_envs"].append(env_name)
            except BaseException as clean_exc:
                verdict["cleanup"]["ok"] = False
                verdict["cleanup"]["failed_env"] = env_name
                verdict["cleanup"]["exception_type"] = type(clean_exc).__name__
                verdict["cleanup"]["code"] = clean_exc.code if isinstance(clean_exc, StageFailure) else "cleanup_exception"
                verdict["ok"] = False

        verdict["elapsed_ms"] = math.ceil(max(0.0, time.monotonic() - t0_mono) * 1000.0)
        rendered = json.dumps(verdict, indent=2, sort_keys=True) + "\n"
        for secret in _SYNTHETIC_SECRETS:
            if secret in rendered:
                # Hard fail without writing leaked content
                sys.stderr.write("verdict_redaction_guard_triggered\n")
                return 2
        report_path.parent.mkdir(parents=True, exist_ok=True)
        report_path.write_text(rendered, encoding="utf-8")

    return 0 if verdict["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
