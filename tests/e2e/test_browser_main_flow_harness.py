"""Offline (no-browser) verification of the real hosted browser main-flow harness.

Proves without launching any browser or display process that:
- The runtime loopback egress guard rejects and records non-loopback attempts.
- Real ``main.py`` + ``vibe.ui_server`` + loopback TLS proxy + loopback OIDC IdP
  + deterministic fake-claude CLI complete the full auth, CSRF, Turn 1 reply,
  event-stream drop + Turn 2 distinct reply, echo-only negative control, logout
  revocation replay rejection, and cross-instance distinct-hostname server
  rejection with zero non-loopback egress attempts.
"""

from __future__ import annotations

import hashlib
import http.client
import json
import os
import secrets
import socket
import ssl
import subprocess
import sys
import tempfile
import time
import urllib.parse
from http.cookies import SimpleCookie
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from tests.e2e.drivers import browser_main_flow_harness
from tests.e2e.drivers.browser_main_flow_harness import (
    LOOPBACK_GUARD_SITE,
    REPO_ROOT,
    BrowserMainFlowHarness,
    IsolatedAvibeInstance,
)

pytestmark = pytest.mark.reap_processes


def _insecure_ssl_context() -> ssl.SSLContext:
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    return ctx


def _https_request(
    port: int,
    host_header: str,
    method: str,
    path: str,
    *,
    headers: dict[str, str] | None = None,
    body: bytes | None = None,
) -> tuple[int, dict[str, list[str]], bytes]:
    conn = http.client.HTTPSConnection("127.0.0.1", port, timeout=15, context=_insecure_ssl_context())
    try:
        req_headers = {"Host": host_header}
        if headers:
            req_headers.update(headers)
        conn.request(method, path, body=body, headers=req_headers)
        resp = conn.getresponse()
        raw_headers: dict[str, list[str]] = {}
        for name, value in resp.getheaders():
            raw_headers.setdefault(name.lower(), []).append(value)
        return resp.status, raw_headers, resp.read()
    finally:
        conn.close()


def _http_request(
    port: int,
    method: str,
    path: str,
    *,
    headers: dict[str, str] | None = None,
    body: bytes | None = None,
) -> tuple[int, dict[str, list[str]], bytes]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=15)
    try:
        conn.request(method, path, body=body, headers=headers or {})
        resp = conn.getresponse()
        raw_headers: dict[str, list[str]] = {}
        for name, value in resp.getheaders():
            raw_headers.setdefault(name.lower(), []).append(value)
        return resp.status, raw_headers, resp.read()
    finally:
        conn.close()


def _merge_cookies(jar: dict[str, str], set_cookie_headers: list[str]) -> None:
    for raw in set_cookie_headers:
        parsed = SimpleCookie()
        parsed.load(raw)
        for name, morsel in parsed.items():
            if morsel["max-age"] == "0" or morsel.value == "":
                jar.pop(name, None)
            else:
                jar[name] = morsel.value


def _cookie_header(jar: dict[str, str]) -> str:
    return "; ".join(f"{k}={v}" for k, v in jar.items())


def _run_oidc_login(
    *,
    tls_port: int,
    public_host: str,
    idp_port: int,
    next_param: str = "/",
    tamper_state: bool = False,
) -> tuple[int, bytes, dict[str, str]]:
    """Execute the real /auth/login -> IdP /oauth/authorize -> /auth/callback flow."""
    host_header = f"{public_host}:{tls_port}"
    jar: dict[str, str] = {}
    status, headers, body = _https_request(
        tls_port,
        host_header,
        "GET",
        f"/auth/login?{urllib.parse.urlencode({'next': next_param})}",
    )
    assert status == 302, f"expected 302 from /auth/login, got {status}: {body!r}"
    _merge_cookies(jar, headers.get("set-cookie", []))
    idp_loc = headers["location"][0]
    parsed_idp = urllib.parse.urlsplit(idp_loc)
    assert parsed_idp.hostname == "127.0.0.1" and parsed_idp.port == idp_port

    idp_status, idp_headers, idp_body = _http_request(
        idp_port,
        "GET",
        parsed_idp.path + ("?" + parsed_idp.query if parsed_idp.query else ""),
    )
    assert idp_status == 302, f"expected 302 from IdP authorize, got {idp_status}: {idp_body!r}"
    cb_loc = idp_headers["location"][0]
    parsed_cb = urllib.parse.urlsplit(cb_loc)
    assert parsed_cb.scheme == "https"
    assert parsed_cb.hostname == public_host
    assert parsed_cb.port == tls_port
    cb_query = parsed_cb.query
    if tamper_state:
        params = urllib.parse.parse_qs(cb_query, keep_blank_values=True)
        assert params.get("code") and params["code"][0]
        params["state"] = ["tampered-invalid-state"]
        cb_query = urllib.parse.urlencode(params, doseq=True)

    cb_status, cb_headers, cb_body = _https_request(
        tls_port,
        host_header,
        "GET",
        parsed_cb.path + ("?" + cb_query if cb_query else ""),
        headers={"Cookie": _cookie_header(jar)},
    )
    _merge_cookies(jar, cb_headers.get("set-cookie", []))
    return cb_status, cb_body, jar


def test_loopback_egress_guard_blocks_and_logs_non_loopback_attempts(tmp_path: Path) -> None:
    """S2 guard must actively reject and log non-loopback socket/DNS calls while allowing loopback."""
    audit_log = tmp_path / "egress.jsonl"
    env = {
        **os.environ,
        "PYTHONPATH": f"{LOOPBACK_GUARD_SITE}{os.pathsep}{REPO_ROOT}",
        "AVIBE_LOOPBACK_GUARD_LOG": str(audit_log),
        "AVIBE_LOOPBACK_GUARD_TAG": "unit-guard",
    }
    probe = """
import json, socket
results = {}
try:
    socket.getaddrinfo("example.invalid", 443)
    results["dns"] = "unexpected_allow"
except PermissionError:
    results["dns"] = "blocked"
try:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.connect(("198.51.100.1", 443))
    results["ip"] = "unexpected_allow"
except PermissionError:
    results["ip"] = "blocked"
srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
srv.bind(("127.0.0.1", 0))
srv.listen(1)
port = srv.getsockname()[1]
cli = socket.create_connection(("127.0.0.1", port), timeout=2)
cli.close()
srv.close()
results["loopback"] = "allowed"
print(json.dumps(results))
"""
    proc = subprocess.run(
        [sys.executable, "-c", probe],
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
        check=True,
    )
    assert json.loads(proc.stdout.strip()) == {
        "dns": "blocked",
        "ip": "blocked",
        "loopback": "allowed",
    }
    entries = [json.loads(line) for line in audit_log.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(entries) == 2
    assert {e["host"] for e in entries} == {"example.invalid", "198.51.100.1"}


@pytest.fixture(autouse=True)
def _show_seed_timings(capsys, monkeypatch) -> None:
    # CI uses pytest -q: let just the timing line through on passing tests.
    report = browser_main_flow_harness._report_seed_time

    def show(tag: str, elapsed: float) -> None:
        with capsys.disabled():
            report(tag, elapsed)

    monkeypatch.setattr(browser_main_flow_harness, "_report_seed_time", show)


@pytest.fixture
def unstarted_instance(tmp_path: Path):
    # These tests never bind a socket, so don't need the harness's short socket directory.
    with patch.object(tempfile, "TemporaryDirectory", return_value=tempfile.TemporaryDirectory(dir=tmp_path)):
        harness = BrowserMainFlowHarness(root_dir=tmp_path / "harness")
    try:
        yield harness.instances["a"]
    finally:
        harness.stop()


def test_seed_timeout_reports_threads_and_output_tails(unstarted_instance: IsolatedAvibeInstance) -> None:
    code = """
import sys, threading, time
def sleeping_worker():
    time.sleep(30)
threading.Thread(target=sleeping_worker).start()
print('discard-me' + 'x' * 131072 + 'stdout end')
print('stderr end', file=sys.stderr)
time.sleep(30)
"""
    with pytest.raises(RuntimeError, match="Timed out seeding isolated state for a") as error:
        unstarted_instance._run_seed(code, timeout=0.6)
    message = str(error.value)
    assert "in sleeping_worker" in message and "in <module>" in message
    assert "stdout end" in message and "stderr end" in message
    assert "discard-me" not in message and len(message) < 10000


def test_premature_exit_reports_child_and_redacted_output(unstarted_instance: IsolatedAvibeInstance) -> None:
    inst = unstarted_instance
    inst._spawn([sys.executable, "-c", "import time; time.sleep(30)"], "controller")
    code = """
import sys
print('discard-me' + 'x' * 10000 + 'stdout end')
print('stderr end', file=sys.stderr)
sys.exit(7)
"""
    child = inst._spawn([sys.executable, "-u", "-c", code], "ui_server")
    assert child.wait(timeout=5) == 7
    logs = inst.avibe_home / "logs"
    logs.mkdir()
    (logs / "vibe_ui.log").write_text(f"{inst._session_secret} {inst._instance_secret} startup failed")
    with pytest.raises(RuntimeError, match="Child process exited prematurely") as error:
        inst._wait_ready(timeout=2)
    message = str(error.value)
    assert "ui_server" in message and f"pid={child.pid}" in message and "code=7" in message
    assert "stdout end" in message and "stderr end" in message
    assert "startup failed" in message
    assert "discard-me" not in message and len(message) < 3500
    assert inst._instance_secret not in message and inst._session_secret not in message


def test_ready_timeout_reports_missing_socket_and_child_output(unstarted_instance: IsolatedAvibeInstance) -> None:
    inst = unstarted_instance
    for role in ("controller", "ui_server"):
        inst._spawn([sys.executable, "-c", "import time; time.sleep(30)"], role)
        (inst.root_dir / f"{role}.log").write_text(f"{inst._instance_secret} {role} starting")
    logs = inst.avibe_home / "logs"
    logs.mkdir()
    (logs / "vibe_remote.log").write_text(f"{inst._session_secret} controller progress")
    with pytest.raises(RuntimeError, match="did not become ready") as error:
        inst._wait_ready(timeout=0.1)
    message = str(error.value)
    assert "waiting for dispatch socket" in message
    assert message.count("alive") == 2
    assert "controller starting" in message and "ui_server starting" in message
    assert "controller progress" in message
    assert inst._instance_secret not in message and inst._session_secret not in message


@pytest.mark.reap_processes
def test_real_hosted_harness_end_to_end_positive_and_negative_controls(tmp_path: Path) -> None:
    """Verify full isolated dual-instance stack offline (zero browsers, zero non-loopback egress)."""
    with BrowserMainFlowHarness(
        host_a="inst-a.localhost",
        host_b="inst-b.localhost",
        root_dir=tmp_path / "harness",
        sock_prefix=f"avibe-t-{secrets.token_hex(3)}-",
    ) as harness:
        inst_a = harness.instances["a"]
        inst_b = harness.instances["b"]
        host_a = f"inst-a.localhost:{inst_a.tls_proxy.port}"
        host_b = f"inst-b.localhost:{inst_b.tls_proxy.port}"

        # BSMOKE-001-NEG: unauthenticated /api/sessions rejected with 401.
        status, _, _ = _https_request(inst_a.tls_proxy.port, host_a, "GET", "/api/sessions")
        assert status == 401

        # BSMOKE-002-NEG: tampered state with a REAL handshake cookie & REAL valid IdP code
        # must be rejected by the product itself (`invalid_oauth_state`) with 0 token exchanges.
        before_tamper = harness.idp.stats()
        tamper_status, tamper_body, tamper_jar = _run_oidc_login(
            tls_port=inst_a.tls_proxy.port,
            public_host="inst-a.localhost",
            idp_port=harness.idp.port,
            tamper_state=True,
        )
        after_tamper = harness.idp.stats()
        assert tamper_status == 400
        assert b"invalid_oauth_state" in tamper_body
        assert b"handshake_cookie_present: true" in tamper_body
        assert after_tamper["authorize_count"] - before_tamper["authorize_count"] == 1
        assert after_tamper["token_exchange_count"] - before_tamper["token_exchange_count"] == 0
        assert "__Host-vibe_remote_session" not in tamper_jar

        # BSMOKE-002-NEG: wrong nonce, wrong instance_id, and IdP token rejection each reach
        # `/oauth/token` (delta == 1) and yield their distinct product rejection code.
        expected_error_markers = {
            "wrong_nonce": b"invalid_oauth_nonce",
            "wrong_instance": b"remote_pairing_mismatch",
            "reject_token": b"oauth_exchange_failed",
        }
        for neg_mode, marker in expected_error_markers.items():
            before_neg = harness.idp.stats()
            harness.idp.set_mode(neg_mode)
            neg_status, neg_body, neg_jar = _run_oidc_login(
                tls_port=inst_a.tls_proxy.port,
                public_host="inst-a.localhost",
                idp_port=harness.idp.port,
            )
            after_neg = harness.idp.stats()
            assert neg_status == 400, f"mode={neg_mode} unexpectedly returned {neg_status}"
            assert marker in neg_body, f"mode={neg_mode} missing expected marker {marker!r}"
            assert b"invalid_oauth_state" not in neg_body
            assert after_neg["token_exchange_count"] - before_neg["token_exchange_count"] == 1
            assert "__Host-vibe_remote_session" not in neg_jar
        harness.idp.set_mode("normal")

        # BSMOKE-002: positive real OIDC login sets __Host-vibe_remote_session.
        cb_status, _, jar_a = _run_oidc_login(
            tls_port=inst_a.tls_proxy.port,
            public_host="inst-a.localhost",
            idp_port=harness.idp.port,
        )
        assert cb_status == 302
        assert "__Host-vibe_remote_session" in jar_a
        saved_cookie_a = jar_a["__Host-vibe_remote_session"]

        sess_status, _, sess_body = _https_request(
            inst_a.tls_proxy.port,
            host_a,
            "GET",
            "/api/session",
            headers={"Cookie": _cookie_header(jar_a)},
        )
        assert sess_status == 200
        sess_json = json.loads(sess_body.decode("utf-8"))
        assert sess_json["remote"] is True
        assert sess_json["authenticated"] is True
        assert sess_json["authorization_state"] == "current"

        # BSMOKE-003-NEG: missing CSRF token on POST /api/sessions rejected with 403.
        csrf_fail_status, _, _ = _https_request(
            inst_a.tls_proxy.port,
            host_a,
            "POST",
            "/api/sessions",
            headers={
                "Cookie": _cookie_header(jar_a),
                "Origin": inst_a.origin,
                "Content-Type": "application/json",
            },
            body=json.dumps({"title": "should-fail-no-csrf"}).encode("utf-8"),
        )
        assert csrf_fail_status == 403

        # Fetch real CSRF token and create real session.
        csrf_status, csrf_headers, csrf_body = _https_request(
            inst_a.tls_proxy.port,
            host_a,
            "GET",
            "/api/csrf-token",
            headers={"Cookie": _cookie_header(jar_a)},
        )
        assert csrf_status == 200
        _merge_cookies(jar_a, csrf_headers.get("set-cookie", []))
        csrf_token = json.loads(csrf_body.decode("utf-8"))["csrf_token"]

        projects_status, _, projects_body = _https_request(
            inst_a.tls_proxy.port,
            host_a,
            "GET",
            "/api/projects",
            headers={"Cookie": _cookie_header(jar_a)},
        )
        assert projects_status == 200, projects_body
        projects_list = json.loads(projects_body.decode("utf-8"))["projects"]
        assert len(projects_list) >= 1
        project_id = projects_list[0]["id"]

        # Exercise Workbench startup reads (/api/version, /api/workbench/projects-bootstrap)
        # to prove they stay strictly on loopback (zero pypi.org / dl.avibe.bot egress).
        for startup_path in ("/api/version", "/api/workbench/projects-bootstrap"):
            st, _, bd = _https_request(
                inst_a.tls_proxy.port,
                host_a,
                "GET",
                startup_path,
                headers={"Cookie": _cookie_header(jar_a)},
            )
            assert st == 200, f"{startup_path} failed: {st} {bd!r}"

        create_status, _, create_body = _https_request(
            inst_a.tls_proxy.port,
            host_a,
            "POST",
            "/api/sessions",
            headers={
                "Cookie": _cookie_header(jar_a),
                "Origin": inst_a.origin,
                "X-Vibe-CSRF-Token": csrf_token,
                "Content-Type": "application/json",
            },
            body=json.dumps(
                {"project_id": project_id, "title": "smoke-offline-session", "agent_name": "claude"}
            ).encode("utf-8"),
        )
        assert create_status in (200, 201), create_body
        created = json.loads(create_body.decode("utf-8"))
        session_id = created.get("id") or created["session"]["id"]

        def _send_and_wait_messages(probe_text: str, *, expect_reply_prefix: str | None) -> list[dict[str, Any]]:
            post_status, _, post_body = _https_request(
                inst_a.tls_proxy.port,
                host_a,
                "POST",
                f"/api/sessions/{session_id}/messages",
                headers={
                    "Cookie": _cookie_header(jar_a),
                    "Origin": inst_a.origin,
                    "X-Vibe-CSRF-Token": csrf_token,
                    "Content-Type": "application/json",
                },
                body=json.dumps({"text": probe_text}).encode("utf-8"),
            )
            assert post_status in (200, 201, 202), post_body
            deadline = time.monotonic() + 25.0
            last_msgs: list[dict[str, Any]] = []
            while time.monotonic() < deadline:
                m_status, _, m_body = _https_request(
                    inst_a.tls_proxy.port,
                    host_a,
                    "GET",
                    f"/api/sessions/{session_id}/messages",
                    headers={"Cookie": _cookie_header(jar_a)},
                )
                assert m_status == 200
                last_msgs = json.loads(m_body.decode("utf-8"))["messages"]
                if expect_reply_prefix is not None:
                    if any(
                        m.get("author") == "agent" and expect_reply_prefix in str(m.get("text") or "")
                        for m in last_msgs
                    ):
                        return last_msgs
                else:
                    # Wait for turn to settle with user row present and no pending in-flight turn.
                    t_status, _, t_body = _https_request(
                        inst_a.tls_proxy.port,
                        host_a,
                        "GET",
                        f"/api/sessions/{session_id}/turn-state",
                        headers={"Cookie": _cookie_header(jar_a)},
                    )
                    if t_status == 200:
                        t_state = json.loads(t_body.decode("utf-8"))
                        has_user = any(
                            m.get("author") == "user" and probe_text in str(m.get("text") or "")
                            for m in last_msgs
                        )
                        if has_user and not t_state.get("in_flight"):
                            return last_msgs
                time.sleep(0.15)
            raise AssertionError(f"Timed out waiting for turn settlement; messages={last_msgs!r}")

        # Turn 1 (S3): independent deterministic reply (NOT user echo).
        probe_1 = "SMOKE_PROBE_1_ALPHA"
        expected_1 = f"SMOKE_AGENT_REPLY::turn-1::{hashlib.sha256(probe_1.encode()).hexdigest()[:8]}"
        msgs_1 = _send_and_wait_messages(probe_1, expect_reply_prefix=expected_1)
        agent_replies_1 = [
            str(m.get("text") or "") for m in msgs_1 if m.get("author") == "agent" and "SMOKE_AGENT_REPLY::" in str(m.get("text") or "")
        ]
        assert any(expected_1 in r for r in agent_replies_1)
        assert expected_1 != probe_1

        # Open a real /api/events stream via TLS proxy and sever it via drop_event_streams().
        raw_sock = socket.create_connection(("127.0.0.1", inst_a.tls_proxy.port), timeout=5)
        tls_sock = _insecure_ssl_context().wrap_socket(raw_sock, server_hostname="inst-a.localhost")
        try:
            req = (
                f"GET /api/events HTTP/1.1\r\n"
                f"Host: {host_a}\r\n"
                f"Accept: text/event-stream\r\n"
                f"Cookie: {_cookie_header(jar_a)}\r\n\r\n"
            )
            tls_sock.sendall(req.encode("ascii"))
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline and inst_a.tls_proxy.event_stream_stats()["active"] < 1:
                time.sleep(0.05)
            assert inst_a.tls_proxy.event_stream_stats()["active"] >= 1
            dropped = inst_a.tls_proxy.drop_event_streams()
            assert dropped >= 1
        finally:
            tls_sock.close()

        # Turn 2 (S3): second send after stream drop produces a DIFFERENT real reply.
        probe_2 = "SMOKE_PROBE_2_BETA"
        expected_2 = f"SMOKE_AGENT_REPLY::turn-2::{hashlib.sha256(probe_2.encode()).hexdigest()[:8]}"
        msgs_2 = _send_and_wait_messages(probe_2, expect_reply_prefix=expected_2)
        assert expected_2 != expected_1
        assert any(m.get("author") == "agent" and expected_2 in str(m.get("text") or "") for m in msgs_2)

        # BSMOKE-004-NEG: controlled agent error leaves user echo but zero SMOKE_AGENT_REPLY for probe 3.
        inst_a.set_agent_mode("error")
        probe_3 = "SMOKE_PROBE_3_ERROR_NEG"
        expected_3_digest = hashlib.sha256(probe_3.encode()).hexdigest()[:8]
        msgs_3 = _send_and_wait_messages(probe_3, expect_reply_prefix=None)
        assert any(m.get("author") == "user" and probe_3 in str(m.get("text") or "") for m in msgs_3)
        assert not any(
            m.get("author") == "agent" and expected_3_digest in str(m.get("text") or "")
            for m in msgs_3
        )
        inst_a.set_agent_mode("reply")

        # S1: Instance B on distinct hostname rejects Instance A's real signed cookie.
        cross_sess_status, _, cross_sess_body = _https_request(
            inst_b.tls_proxy.port,
            host_b,
            "GET",
            "/api/session",
            headers={"Cookie": f"__Host-vibe_remote_session={saved_cookie_a}"},
        )
        assert cross_sess_status == 200
        assert json.loads(cross_sess_body.decode("utf-8"))["authenticated"] is False
        cross_api_status, _, _ = _https_request(
            inst_b.tls_proxy.port,
            host_b,
            "GET",
            "/api/sessions",
            headers={"Cookie": f"__Host-vibe_remote_session={saved_cookie_a}"},
        )
        assert cross_api_status == 401

        # BSMOKE-005 & BSMOKE-005-NEG: real logout revokes cookie; replay rejected with 401.
        logout_status, logout_headers, logout_body = _https_request(
            inst_a.tls_proxy.port,
            host_a,
            "POST",
            "/auth/logout",
            headers={
                "Cookie": _cookie_header(jar_a),
                "Origin": inst_a.origin,
                "X-Vibe-CSRF-Token": csrf_token,
                "Content-Type": "application/json",
            },
            body=b"{}",
        )
        assert logout_status == 200, logout_body
        assert json.loads(logout_body.decode("utf-8"))["ok"] is True
        _merge_cookies(jar_a, logout_headers.get("set-cookie", []))
        assert "__Host-vibe_remote_session" not in jar_a

        replay_sess_status, _, replay_sess_body = _https_request(
            inst_a.tls_proxy.port,
            host_a,
            "GET",
            "/api/session",
            headers={"Cookie": f"__Host-vibe_remote_session={saved_cookie_a}"},
        )
        assert replay_sess_status == 200
        assert json.loads(replay_sess_body.decode("utf-8"))["authenticated"] is False
        replay_api_status, _, _ = _https_request(
            inst_a.tls_proxy.port,
            host_a,
            "GET",
            "/api/sessions",
            headers={"Cookie": f"__Host-vibe_remote_session={saved_cookie_a}"},
        )
        assert replay_api_status == 401
        replay_events_status, _, _ = _https_request(
            inst_a.tls_proxy.port,
            host_a,
            "GET",
            "/api/events",
            headers={"Cookie": f"__Host-vibe_remote_session={saved_cookie_a}"},
        )
        assert replay_events_status == 401

        # S2: Zero non-loopback egress attempts across all processes.
        # On Linux CI (where browser smokes execute), the audit must be strictly empty.
        # On macOS local dev, main.py unconditionally runs macos_session_diagnostics'
        # api.github.com:443 DNS probe (which our guard still blocks before egress).
        egress_entries = harness.read_egress_audit()
        if sys.platform != "darwin":
            assert egress_entries == []
        else:
            unexpected = [
                e for e in egress_entries
                if not (e.get("host") == "api.github.com" and e.get("port") == 443 and e.get("api") == "socket.getaddrinfo")
            ]
            assert unexpected == []


@pytest.mark.reap_processes
def test_startup_cancellation_reaps_descendants_without_affecting_sibling_instance(tmp_path: Path) -> None:
    """P2 #4765298131: SIGTERM during startup reaps every spawned descendant and temp state without touching a sibling."""
    import psutil

    harness_script = REPO_ROOT / "tests" / "e2e" / "drivers" / "browser_main_flow_harness.py"
    sibling_sock_prefix = f"avibe-sb-{secrets.token_hex(3)}-"
    cancel_sock_prefix = f"avibe-sc-{secrets.token_hex(3)}-"
    cancel_tmp = tmp_path / "cancel-tmp"
    cancel_tmp.mkdir(parents=True, exist_ok=True)
    with BrowserMainFlowHarness(
        host_a="localhost",
        root_dir=tmp_path / "sibling",
        sock_prefix=sibling_sock_prefix,
    ) as sibling:
        sibling_inst = sibling.instances["a"]
        sibling_pids = {proc.pid for proc in sibling_inst._processes}
        assert sibling_pids and all(psutil.pid_exists(pid) for pid in sibling_pids)

        # Launch a second independent harness CLI process inside a test-owned TMPDIR + unique
        # socket prefix and cancel it mid-startup with SIGTERM once controller + ui_server
        # descendants have spawned (while _wait_ready() is polling), before ready-file appears.
        ready_file = tmp_path / "cancelled-ready.json"
        cancel_env = {**os.environ, "TMPDIR": str(cancel_tmp)}
        # Snapshot output even if the CLI is still running, without blocking on a pipe.
        stdout, stderr = tmp_path / "cancelled.stdout", tmp_path / "cancelled.stderr"
        with stdout.open("wb") as out, stderr.open("wb") as err:
            cancelled = subprocess.Popen(
                [
                    sys.executable,
                    str(harness_script),
                    "--host-a",
                    "localhost",
                    "--ready-file",
                    str(ready_file),
                    "--sock-prefix",
                    cancel_sock_prefix,
                ],
                cwd=str(REPO_ROOT),
                env=cancel_env,
                stdin=subprocess.DEVNULL,
                stdout=out,
                stderr=err,
            )
        observed_descendants: set[int] = set()
        try:
            parent_proc = psutil.Process(cancelled.pid)
            deadline = time.monotonic() + 20.0
            while time.monotonic() < deadline:
                if cancelled.poll() is not None:
                    break
                children = parent_proc.children(recursive=True)
                for child in children:
                    observed_descendants.add(child.pid)
                if len(children) >= 2 and not ready_file.exists():
                    break
                time.sleep(0.03)

            assert len(observed_descendants) >= 2, (
                f"expected controller + ui_server descendants before SIGTERM, saw {observed_descendants}; "
                f"cancelled.poll()={cancelled.poll()}\n"
                f"stdout tail: {browser_main_flow_harness.output_tail(stdout)}\n"
                f"stderr tail: {browser_main_flow_harness.output_tail(stderr)}"
            )
            cancelled.terminate()
            exit_code = cancelled.wait(timeout=10.0)
            assert exit_code == 0
        finally:
            if cancelled.poll() is None:
                cancelled.kill()
                cancelled.wait(timeout=5.0)

        # Every descendant spawned by the cancelled harness must be reaped (no orphans),
        # and only the cancelled run's owned temp/socket directories are checked (never global globs).
        reap_deadline = time.monotonic() + 5.0
        while time.monotonic() < reap_deadline:
            alive = [pid for pid in observed_descendants if psutil.pid_exists(pid)]
            if not alive:
                break
            time.sleep(0.05)
        alive_after = [pid for pid in observed_descendants if psutil.pid_exists(pid)]
        assert alive_after == [], f"orphaned descendants survived startup SIGTERM: {alive_after}"
        leftover_tmp = list(cancel_tmp.glob("avibe-main-flow-smoke-*"))
        leftover_sock = list(Path("/tmp").glob(f"{cancel_sock_prefix}*"))
        assert leftover_tmp == [], f"leftover temp dirs: {leftover_tmp}"
        assert leftover_sock == [], f"leftover socket dirs: {leftover_sock}"

        # Parallel sibling instance must be completely unaffected and still answering HTTPS /api/session.
        assert all(psutil.pid_exists(pid) for pid in sibling_pids)
        status, _, body = _https_request(
            sibling_inst.tls_proxy.port,
            f"localhost:{sibling_inst.tls_proxy.port}",
            "GET",
            "/api/session",
        )
        assert status == 200
        assert json.loads(body.decode("utf-8"))["remote"] is True
