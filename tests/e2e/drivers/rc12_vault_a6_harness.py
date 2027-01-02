#!/usr/bin/env python3
"""Hosted-Linux harness for Avibe 3.3.1rc12 Row A6 Vault walk.

Starts a real Avibe service strictly from the installed wheel (cwd=/tmp, repo
paths removed from sys.path) inside an ephemeral AVIBE_HOME on 127.0.0.1.
Provides a loopback control server for:
- Running real `vibe` CLI commands from the wheel (`/__control/cli`)
- Reading `vault_requests` and `vault_audit` read-only from SQLite (`/__control/vault-db`)
- Independent secp256k1 signature verification OUTSIDE Avibe using PyCA
  `cryptography` alone (`/__control/verify-secp256k1`), importing zero Avibe code.
"""
from __future__ import annotations

import argparse
import http.cookiejar as _cj
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any
from urllib.parse import parse_qs, urlparse
import urllib.request

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec, utils


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _verify_secp256k1_outside_avibe(
    public_key_hex: str,
    digest_hex: str,
    signature_hex: str,
    scheme: str,
) -> dict[str, Any]:
    """Verify a secp256k1 signature using ONLY the public key and PyCA cryptography."""
    try:
        pub_bytes = bytes.fromhex(public_key_hex)
        digest_bytes = bytes.fromhex(digest_hex)
        sig_bytes = bytes.fromhex(signature_hex)
        if len(digest_bytes) != 32:
            return {"valid": False, "error": f"digest must be 32 bytes, got {len(digest_bytes)}"}
        pub_key = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256K1(), pub_bytes)
        if scheme == "ecdsa-secp256k1-recoverable":
            if len(sig_bytes) != 64:
                return {"valid": False, "error": f"recoverable signature must be 64 bytes, got {len(sig_bytes)}"}
            r = int.from_bytes(sig_bytes[:32], "big")
            s = int.from_bytes(sig_bytes[32:], "big")
            der = utils.encode_dss_signature(r, s)
        elif scheme == "ecdsa-secp256k1-der":
            der = sig_bytes
        else:
            return {"valid": False, "error": f"unsupported scheme: {scheme}"}
        pub_key.verify(der, digest_bytes, ec.ECDSA(utils.Prehashed(hashes.SHA256())))
        return {"valid": True, "error": None}
    except InvalidSignature:
        return {"valid": False, "error": "InvalidSignature"}
    except Exception as exc:
        return {"valid": False, "error": f"{type(exc).__name__}: {exc}"}


class VaultA6Controller:
    def __init__(self, vibe_python: str) -> None:
        # Never .resolve() a virtualenv's bin/python symlink (it resolves back to base Python!).
        self.vibe_python = os.path.abspath(vibe_python)
        self.vibe_bin = str(Path(self.vibe_python).parent / "vibe")
        self.work_dir = Path(tempfile.mkdtemp(prefix="avibe_vault_a6_"))
        self.avibe_home = self.work_dir / "avibe_home"
        self.avibe_home.mkdir(parents=True, exist_ok=True)
        self.port = _free_port()
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.meta: dict[str, Any] = {}

    def _env(self) -> dict[str, str]:
        env = dict(os.environ)
        env["AVIBE_HOME"] = str(self.avibe_home)
        env["VIBE_REMOTE_HOME"] = str(self.avibe_home)
        env["AVIBE_UI_PORT"] = str(self.port)
        env["VIBE_UI_PORT"] = str(self.port)
        env["AVIBE_DISABLE_UPDATE_CHECK"] = "1"
        env["AVIBE_DISABLE_AUTO_UPDATE"] = "1"
        env["PATH"] = f"{Path(self.vibe_python).parent}:{self.avibe_home / 'bin'}:{env.get('PATH', '')}"
        env.pop("PYTHONPATH", None)
        return env

    def _wait_api(self, timeout: float = 90.0) -> str:
        deadline = time.monotonic() + timeout
        last_err = ""
        while time.monotonic() < deadline:
            try:
                with urllib.request.urlopen(f"{self.base_url}/api/config", timeout=5) as resp:
                    if resp.status == 200:
                        data = json.loads(resp.read().decode("utf-8"))
                        return str(data.get("version") or "")
            except Exception as exc:
                last_err = str(exc)
            time.sleep(0.5)
        raise RuntimeError(f"Avibe UI API did not become ready at {self.base_url}: {last_err}")

    def start(self) -> dict[str, Any]:
        env = self._env()
        (self.avibe_home / "config").mkdir(parents=True, exist_ok=True)
        pre_cfg = f"""
import importlib.metadata, json, os, sys
os.chdir('/tmp')
sys.path = [p for p in sys.path if p not in ('', '.', '/home/runner/work/avibe/avibe')]
import vibe
from config.v2_config import V2Config
from vibe import api
cfg = V2Config.default()
cfg.language = "en"
cfg.ui.setup_port = {self.port}
cfg.setup_completed = True
cfg.save()
avault_res = api.ensure_avault_installed()
print(json.dumps({{
    "version": importlib.metadata.version("avibe-os"),
    "vibe_file": getattr(vibe, "__file__", ""),
    "avault": avault_res,
}}, ensure_ascii=False))
"""
        sp = subprocess.run(
            [self.vibe_python, "-c", pre_cfg],
            cwd="/tmp",
            env=env,
            capture_output=True,
            text=True,
            timeout=120,
        )
        if sp.returncode != 0:
            raise RuntimeError(f"pre-config / avault bootstrap failed ({sp.returncode}): {sp.stdout}\n{sp.stderr}")
        boot_meta = json.loads([ln for ln in sp.stdout.splitlines() if ln.strip().startswith("{")][-1])

        p = subprocess.run(
            [self.vibe_bin, "start"],
            cwd="/tmp",
            env=env,
            capture_output=True,
            text=True,
            timeout=90,
        )
        if p.returncode != 0:
            raise RuntimeError(f"vibe start failed ({p.returncode}): {p.stdout}\n{p.stderr}")

        api_version = self._wait_api()
        self.meta = {
            **boot_meta,
            "api_version": api_version,
            "avibe_home": str(self.avibe_home),
            "port": self.port,
        }
        return self.meta

    def run_cli(self, argv: list[str], timeout: float = 45.0) -> dict[str, Any]:
        env = self._env()
        proc = subprocess.run(
            [self.vibe_bin, *argv],
            cwd="/tmp",
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        parsed = None
        for stream in (proc.stdout, proc.stderr):
            raw = (stream or "").strip()
            if not raw:
                continue
            try:
                parsed = json.loads(raw)
                break
            except Exception:
                for line in reversed(raw.splitlines()):
                    s = line.strip()
                    if s.startswith("{") and s.endswith("}"):
                        try:
                            parsed = json.loads(s)
                            break
                        except Exception:
                            pass
            if parsed is not None:
                break
        return {
            "returncode": proc.returncode,
            "stdout": proc.stdout,
            "stderr": proc.stderr,
            "json": parsed,
        }

    def build_p2wpkh_context(self, public_key_hex: str) -> dict[str, Any]:
        """Construct a valid synthetic bitcoin-p2wpkh-v1 context for Row 3b (short-form list item)."""
        code = f"""
import json, os, sys
os.chdir('/tmp')
sys.path = [p for p in sys.path if p not in ('', '.', '/home/runner/work/avibe/avibe')]
from storage import vault_bitcoin as vb
pub_hex = {public_key_hex!r}
scripts = vb.ecdsa_key_scripts(pub_hex)
prevout_spk = scripts['p2wpkh']
h160 = prevout_spk[2:]
script_code = b'\\x76\\xa9\\x14' + h160 + b'\\x88\\xac'
recipient_spk = b'\\x00\\x14' + bytes.fromhex('11' * 20)
tx_bytes = (
    (2).to_bytes(4, 'little')
    + b'\\x01'
    + bytes.fromhex('22' * 32)
    + (0).to_bytes(4, 'little')
    + b'\\x00'
    + (0xFFFFFFFD).to_bytes(4, 'little')
    + b'\\x01'
    + (50_000).to_bytes(8, 'little')
    + bytes([len(recipient_spk)]) + recipient_spk
    + (0).to_bytes(4, 'little')
)
unsigned_tx = tx_bytes.hex()
parsed = vb.parse_unsigned_transaction(unsigned_tx)
digest = vb.compute_bip143_sighash(parsed, prevout_amount_sats=51_000, script_code=script_code).hex()
ctx = {{
    'kind': 'bitcoin-p2wpkh-v1',
    'addressType': 'p2wpkh',
    'network': 'regtest',
    'unsignedTransaction': unsigned_tx,
    'prevout': {{'amountSats': 51_000, 'scriptPubKey': prevout_spk.hex()}},
    'sighashType': 1,
    'digestAlgorithm': 'bitcoin-bip143-sighash-all',
    'digest': digest,
}}
print(json.dumps({{'digest': digest, 'context': ctx}}, ensure_ascii=False))
"""
        sp = subprocess.run(
            [self.vibe_python, "-c", code],
            cwd="/tmp",
            env=self._env(),
            capture_output=True,
            text=True,
            timeout=30,
        )
        if sp.returncode != 0:
            raise RuntimeError(f"build_p2wpkh_context failed: {sp.stderr}")
        return json.loads([ln for ln in sp.stdout.splitlines() if ln.strip().startswith("{")][-1])

    def set_language(self, language: str) -> dict[str, Any]:
        """Update the live Avibe instance language via POST /api/config (with CSRF cookie)."""
        jar = _cj.CookieJar()
        opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
        with opener.open(f"{self.base_url}/api/config", timeout=15) as resp:
            _ = resp.read()
        csrf = ""
        for cookie in jar:
            if "csrf" in cookie.name.lower():
                csrf = cookie.value
                break
        data = json.dumps({"language": language}).encode("utf-8")
        req = urllib.request.Request(
            f"{self.base_url}/api/config",
            data=data,
            method="POST",
            headers={
                "Content-Type": "application/json",
                "Origin": self.base_url,
                "X-Vibe-CSRF-Token": csrf,
            },
        )
        with opener.open(req, timeout=15) as resp:
            body = json.loads(resp.read().decode("utf-8"))
            return {"status": resp.status, "language": body.get("language", language)}

    def query_secret_public_key(self, name: str) -> dict[str, Any]:
        """Read ONLY the public_meta signing_public_key column from vault_secrets (never private material)."""
        db_path = self.avibe_home / "state" / "vibe.sqlite"
        con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        try:
            row = con.execute("SELECT public_meta FROM vault_secrets WHERE name = ?", (name,)).fetchone()
            if not row or not row[0]:
                return {"public_key": None, "curve": None}
            meta = json.loads(row[0])
            spk = meta.get("signing_public_key") or {}
            return {"public_key": spk.get("public_key"), "curve": spk.get("curve")}
        finally:
            con.close()

    def query_vault_db(self, request_id: str | None = None) -> dict[str, Any]:
        db_path = self.avibe_home / "state" / "vibe.sqlite"
        con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        try:
            if request_id:
                req_rows = con.execute(
                    "SELECT id, request_type, secret_name, status, created_at, decided_at FROM vault_requests WHERE id = ?",
                    (request_id,),
                ).fetchall()
                audit_rows = con.execute(
                    "SELECT id, ts, event, secret_name, request_id, grant_id FROM vault_audit WHERE request_id = ? ORDER BY ts ASC, id ASC",
                    (request_id,),
                ).fetchall()
            else:
                req_rows = con.execute(
                    "SELECT id, request_type, secret_name, status, created_at, decided_at FROM vault_requests ORDER BY created_at ASC",
                ).fetchall()
                audit_rows = con.execute(
                    "SELECT id, ts, event, secret_name, request_id, grant_id FROM vault_audit ORDER BY ts ASC, id ASC",
                ).fetchall()
            return {
                "requests": [
                    {
                        "id": r[0],
                        "request_type": r[1],
                        "secret_name": r[2],
                        "status": r[3],
                        "created_at": r[4],
                        "decided_at": r[5],
                    }
                    for r in req_rows
                ],
                "audit": [
                    {
                        "id": r[0],
                        "ts": r[1],
                        "event": r[2],
                        "secret_name": r[3],
                        "request_id": r[4],
                        "grant_id": r[5],
                    }
                    for r in audit_rows
                ],
            }
        finally:
            con.close()

    def cleanup(self) -> None:
        try:
            subprocess.run(
                [self.vibe_bin, "stop"],
                cwd="/tmp",
                env=self._env(),
                capture_output=True,
                timeout=45,
                check=False,
            )
        finally:
            shutil.rmtree(self.work_dir, ignore_errors=True)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--ready-file", required=True)
    ap.add_argument("--vibe-python", required=True)
    args = ap.parse_args()

    ctrl = VaultA6Controller(vibe_python=args.vibe_python)
    meta = ctrl.start()
    ctrl_port = _free_port()
    stop_ev = threading.Event()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *a: Any) -> None:
            pass

        def _send(self, code: int, payload: dict[str, Any]) -> None:
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            if parsed.path == "/__control/secret-pubkey":
                qs = parse_qs(parsed.query)
                name = (qs.get("name") or [""])[0]
                self._send(200, {"ok": True, **ctrl.query_secret_public_key(name)})
                return
            if parsed.path == "/__control/vault-db":
                qs = parse_qs(parsed.query)
                req_id = (qs.get("request_id") or [None])[0]
                self._send(200, {"ok": True, **ctrl.query_vault_db(request_id=req_id)})
                return
            self._send(404, {"ok": False})

        def do_POST(self) -> None:
            parsed = urlparse(self.path)
            n = int(self.headers.get("Content-Length", "0") or "0")
            body = json.loads(self.rfile.read(n).decode("utf-8") or "{}") if n else {}
            if parsed.path == "/__control/cli":
                argv = [str(x) for x in (body.get("argv") or [])]
                timeout = float(body.get("timeout", 45.0))
                res = ctrl.run_cli(argv, timeout=timeout)
                self._send(200, {"ok": True, **res})
                return
            if parsed.path == "/__control/set-language":
                lang = str(body.get("language") or "en")
                res = ctrl.set_language(lang)
                self._send(200, {"ok": True, **res})
                return
            if parsed.path == "/__control/build-p2wpkh-context":
                res = ctrl.build_p2wpkh_context(str(body.get("public_key_hex") or ""))
                self._send(200, {"ok": True, **res})
                return
            if parsed.path == "/__control/verify-secp256k1":
                res = _verify_secp256k1_outside_avibe(
                    public_key_hex=str(body.get("public_key_hex") or ""),
                    digest_hex=str(body.get("digest_hex") or ""),
                    signature_hex=str(body.get("signature_hex") or ""),
                    scheme=str(body.get("scheme") or ""),
                )
                self._send(200, {"ok": True, **res})
                return
            self._send(404, {"ok": False})

    httpd = ThreadingHTTPServer(("127.0.0.1", ctrl_port), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()

    Path(args.ready_file).write_text(
        json.dumps(
            {
                "base_url": ctrl.base_url,
                "control_url": f"http://127.0.0.1:{ctrl_port}",
                "meta": meta,
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    signal.signal(signal.SIGTERM, lambda *_: stop_ev.set())
    signal.signal(signal.SIGINT, lambda *_: stop_ev.set())
    while not stop_ev.is_set():
        time.sleep(0.25)

    httpd.shutdown()
    httpd.server_close()
    ctrl.cleanup()
    return 0


if __name__ == "__main__":
    sys.exit(main())
