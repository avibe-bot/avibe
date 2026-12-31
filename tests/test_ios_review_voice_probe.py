"""Loopback-only checks of the HTTP voice probe and its closed public record."""

from contextlib import ExitStack, contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import base64
import html
import importlib.util
import io
import json
from pathlib import Path
import socket
import sys
import threading
from urllib.parse import parse_qs, urlencode, urlsplit
from uuid import UUID
import wave

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "ios/scripts/review_voice_probe.py"
SPEC = importlib.util.spec_from_file_location("review_voice_probe", SCRIPT)
assert SPEC and SPEC.loader
probe = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = probe
SPEC.loader.exec_module(probe)

PASSWORD, ACCESS, REFRESH = "fake-password!", "fake-access!", "fake-refresh!"
ACCOUNT_COOKIE, INSTANCE_COOKIE, CSRF = "fake-account!", "fake-instance!", "fake-csrf!"
ANON, STATE, CODE = "fake-anon!", "fake-state!", "fake-code!"
POISON = "private@example.invalid\n::error::private transcript\x1b[31m"


def fixture_wav():
    target = io.BytesIO()
    with wave.open(target, "wb") as wav:
        wav.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
        wav.writeframes(b"\x00\x00" * 1600)
    return target.getvalue()


class Mock:
    def __init__(self, mode):
        self.mode = mode
        self.urls = {}
        self.calls = []
        self.errors = []
        self.audio_calls = 0
        self.ids = []

    def audio(self):
        self.audio_calls += 1
        if self.mode == "audio_failed":
            raise probe.ProbeFailure("audio_failed")
        return fixture_wav()

    @contextmanager
    def serve(self):
        fixture = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_GET(self):
                try:
                    fixture.route(self)
                except Exception as exc:
                    fixture.errors.append(exc)
                    self.send_error(500)

            do_POST = do_GET
            do_PUT = do_GET

        with ExitStack() as stack:
            for role in ("account", "instance", "provider"):
                srv = stack.enter_context(ThreadingHTTPServer(("127.0.0.1", 0), Handler))
                srv.role = role
                self.urls[role] = f"http://127.0.0.1:{srv.server_port}"
                thread = threading.Thread(target=srv.serve_forever, args=(0.01,), daemon=True)
                thread.start()
                stack.callback(thread.join)
                stack.callback(srv.shutdown)
            yield probe.Sites(self.urls["account"], self.urls["instance"], (self.urls["provider"],))

    def route(self, req):
        role = req.server.role
        url = urlsplit(req.path)
        path, method, args = url.path, req.command, parse_qs(url.query)
        self.calls.append((role, method, path))
        assert self.calls.count(self.calls[-1]) <= 1 or self.mode == "two_runs"
        account, instance, provider = (self.urls[k] for k in ("account", "instance", "provider"))
        cookies = req.headers.get("Cookie", "")
        body = json.loads(req.rfile.read(int(req.headers["Content-Length"]))) if method == "POST" else None
        mode = self.mode

        def send(status=200, body=None, **headers):
            payload = body if isinstance(body, bytes) else json.dumps(body).encode()
            req.send_response(status)
            req.send_header("Content-Length", str(len(payload)))
            for key, value in headers.items():
                req.send_header(key.replace("_", "-"), value)
            req.end_headers()
            req.wfile.write(payload)

        if role == "account":
            assert INSTANCE_COOKIE not in cookies and CSRF not in cookies
            if (method, path) == ("GET", "/api/config/auth"):
                source = f"{provider}/untrusted" if mode == "foreign_provider" else provider
                key = POISON if mode == "bad_anon" else ANON
                return send(body={"supabase_url": source, "supabase_anon_key": key})
            if (method, path) == ("POST", "/auth/callback"):
                assert body == {"access_token": ACCESS, "refresh_token": REFRESH}
                assert req.headers["Origin"] == account
                return send(body={"next": "/app"}, Set_Cookie=f"account={ACCOUNT_COOKIE}; Path=/")
            assert method == "GET" and f"account={ACCOUNT_COOKIE}" in cookies
            if path == "/api/mobile/session":
                if mode == "mfa":
                    return send(403, {"error": "two_factor_required", "private": POISON})
                rows = [{"host": urlsplit(instance).netloc, "url": instance}]
                if mode == "unlisted":
                    rows = [{"host": urlsplit(instance).netloc, "url": f"{provider}/untrusted"}]
                if mode == "duplicate_instance":
                    rows *= 2
                return send(body={"account": {"email": POISON if mode == "other_account" else probe.EMAIL},
                                  "instances": rows})
            assert args.get("state") == [STATE]
            if path == "/oauth/authorize" and not mode.startswith("one_page"):
                return send(307, Location=f"/oauth/consent?{url.query}")
            if path == "/oauth/consent":
                if mode == "interactive_consent":
                    return send(body=b"<html><form>Consent is required</form></html>")
                finish = f"/oauth/consent/finish?{url.query}&lang=en"
                if mode == "streamed":
                    target = html.escape(finish, quote=True)
                    return send(body=f'<meta id="__next-page-redirect" http-equiv="refresh" content="1;url={target}">'.encode())
                return send(307, Location=finish)
            if path in ("/oauth/consent/finish", "/oauth/authorize"):
                if mode == "consent_changed":
                    return send(307, Location=f"/oauth/consent?{url.query}&show_card=1")
                tail = urlencode({"state": "wrong" if mode.endswith("bad_state") else STATE, "code": CODE})
                site = provider if mode.endswith("foreign_callback") else instance
                return send(302 if mode.startswith("one_page") else 307, Location=f"{site}/auth/callback?{tail}")
        if role == "provider":
            assert not cookies and req.headers["Origin"] == account
            assert (method, path, args) == ("POST", "/auth/v1/token", {"grant_type": ["password"]})
            assert req.headers["apikey"] == ANON and req.headers["Authorization"] == f"Bearer {ANON}"
            assert body == {"email": probe.EMAIL, "password": PASSWORD}
            if mode == "bad_password":
                return send(400, {"error": PASSWORD})
            if mode == "rate_limited":
                return send(429, Retry_After="1")
            if mode == "password_redirect":
                return send(307, Location=f"{account}/do-not-forward")
            return send(body={"access_token": ACCESS, "refresh_token": REFRESH})
        if role == "instance":
            assert ACCOUNT_COOKIE not in cookies and "Authorization" not in req.headers
            if (method, path) == ("GET", "/auth/login"):
                assert args == {"next": ["/"]}
                q = urlencode({"state": STATE, "redirect_uri": f"{instance}/auth/callback", "code_challenge": "pkce"})
                return send(302, Location=f"{account}/oauth/authorize?{q}", Set_Cookie="handshake=fixture; Path=/")
            if (method, path) == ("GET", "/auth/callback"):
                assert "handshake=fixture" in cookies and args == {"state": [STATE], "code": [CODE]}
                if mode == "no_cookie":
                    return send(302, Location="/")
                attributes = {
                    "cookie_no_secure": "Path=/", "cookie_no_path": "Secure",
                    "cookie_domain": "Secure; Path=/; Domain=127.0.0.1",
                    "cookie_wrong_path": "Secure; Path=/auth",
                }.get(mode, "Secure; Path=/")
                return send(302, Location="/", Set_Cookie=f"__Host-vibe_remote_session={INSTANCE_COOKIE}; {attributes}")
            assert INSTANCE_COOKIE in cookies
            if (method, path) == ("GET", "/api/asr/status"):
                if mode == "status_error":
                    return send(503, {"error": POISON})
                if mode == "status_redirect":
                    return send(307, Location=f"{account}/login")
                if mode == "duplicate_consent":
                    return send(body=b'{"consent":null,"available":true,"consent":"granted"}')
                values = {"null": None, "status_fallback": None, "declined": "declined", "poison_consent": POISON}
                payload = {"consent": values.get(mode, "granted"),
                           "available": 1 if mode == "asr_unavailable" else mode != "status_fallback"}
                if mode == "missing_consent":
                    del payload["consent"]
                if mode == "duplicate_csrf_cookie":
                    return send(body=payload, Set_Cookie=f"vibe_csrf_token={CSRF}; Path=/api/asr")
                return send(body=payload)
            if (method, path) == ("GET", "/api/csrf-token"):
                if mode == "bad_csrf":
                    return send(body={"csrf_token": POISON}, Set_Cookie=f"vibe_csrf_token={CSRF}; Path=/")
                if mode == "missing_csrf_cookie":
                    return send(body={"csrf_token": CSRF})
                path = "/api/csrf-token" if mode == "csrf_wrong_path" else "/"
                actual = "other-csrf" if mode == "csrf_wrong_value" else CSRF
                return send(body={"csrf_token": CSRF}, Set_Cookie=f"vibe_csrf_token={actual}; Path={path}")
            if (method, path) == ("POST", "/api/asr/transcribe"):
                assert args == {} and req.headers["Origin"] == instance
                assert req.headers["X-Vibe-CSRF-Token"] == CSRF and f"vibe_csrf_token={CSRF}" in cookies
                assert req.headers["Content-Type"] == "application/json"
                assert set(body) == {"name", "mime", "data", "dictation_id"}
                assert body["name"] == "voice.wav" and body["mime"] == "audio/wav"
                assert base64.b64decode(body["data"], validate=True) == fixture_wav()
                self.ids.append(UUID(body["dictation_id"]))
                if mode == "disconnected":
                    req.close_connection = True
                    return None
                if mode == "asr_redirect":
                    return send(307, Location=f"{provider}/do-not-forward")
                if mode == "revoked":
                    return send(403, {"error": "voice_consent_required", "private": POISON})
                if mode == "server_empty":
                    return send(422, {"error": "transcription_empty"})
                if mode == "oversize":
                    return send(body=b"x" * (probe.MAX_BODY + 1))
                texts = {"empty_text": " \n... ", "partial": "yellow flowerpot", "poison_text": POISON,
                         "bad_text": [POISON], "long": "Yellow flower " + "x" * 2000}
                return send(body={"text": texts.get(mode, "a YELLOW, Flower!"), "private": POISON})
        raise AssertionError(f"unexpected request: {role} {method} {path}")


@pytest.fixture(autouse=True)
def only_loopback(monkeypatch):
    connect = socket.create_connection

    def loopback(addr, *args, **kwargs):
        assert addr[0] == "127.0.0.1"
        return connect(addr, *args, **kwargs)

    monkeypatch.setattr(socket, "create_connection", loopback)


@pytest.fixture
def mock_secure_loopback(monkeypatch):
    # Only the loopback HTTP fixture stands in for HTTPS. Production's exact
    # origin allowlist and the real cookie policy's insecure-origin refusal are unchanged.
    original = probe.BrowserCookiePolicy.__init__

    def init(policy, **kwargs):
        original(policy, secure_protocols=("https", "wss", "http"), **kwargs)

    monkeypatch.setattr(probe.BrowserCookiePolicy, "__init__", init)


def test_host_cookie_rejected_on_insecure_origin():
    jar = probe.cookie_jar()
    request = probe.Request("http://127.0.0.1/auth/callback")
    response = probe.http.client.HTTPMessage()
    response["Set-Cookie"] = f"__Host-vibe_remote_session={INSTANCE_COOKIE}; Secure; Path=/"

    class Headers:
        def info(self):
            return response

    jar.extract_cookies(Headers(), request)
    assert not list(jar)


@pytest.mark.parametrize(("mode", "result", "detail", "http", "consent", "posts"), [
    ("normal", "passed", "ok", 200, "granted", 1),
    ("streamed", "passed", "ok", 200, "granted", 1),
    ("one_page", "passed", "ok", 200, "granted", 1),
    ("one_page_bad_state", "failed", "oidc", 302, None, 0),
    ("one_page_foreign_callback", "failed", "oidc", 302, None, 0),
    ("long", "passed", "ok", 200, "granted", 1),
    ("null", "skipped", "consent_not_granted", 200, "unknown", 0),
    ("status_fallback", "skipped", "consent_not_granted", 200, "unknown", 0),
    ("declined", "skipped", "consent_not_granted", 200, "declined", 0),
    ("missing_consent", "skipped", "consent_not_granted", 200, "unknown", 0),
    ("poison_consent", "skipped", "consent_not_granted", 200, "unknown", 0),
    ("duplicate_consent", "failed", "protocol", 200, None, 0),
    ("revoked", "skipped", "consent_not_granted", 403, "granted", 1),
    ("asr_unavailable", "failed", "asr_unavailable", 200, "granted", 0),
    ("missing_password", "failed", "missing_password", 0, None, 0),
    ("bad_password", "failed", "signin_failed", 400, None, 0),
    ("password_redirect", "failed", "signin_failed", 307, None, 0),
    ("rate_limited", "failed", "rate_limited", 429, None, 0),
    ("other_account", "failed", "signin_failed", 200, None, 0),
    ("unlisted", "failed", "instance_not_listed", 200, None, 0),
    ("duplicate_instance", "failed", "instance_not_listed", 200, None, 0),
    ("mfa", "failed", "interaction_required", 403, None, 0),
    ("interactive_consent", "failed", "interaction_required", 200, None, 0),
    ("consent_changed", "failed", "interaction_required", 307, None, 0),
    ("bad_state", "failed", "oidc", 307, None, 0),
    ("foreign_callback", "failed", "oidc", 307, None, 0),
    ("foreign_provider", "failed", "protocol", 200, None, 0),
    ("bad_anon", "failed", "protocol", 200, None, 0),
    ("no_cookie", "failed", "oidc", 302, None, 0),
    ("cookie_no_secure", "failed", "oidc", 302, None, 0),
    ("cookie_no_path", "failed", "oidc", 302, None, 0),
    ("cookie_domain", "failed", "oidc", 302, None, 0),
    ("cookie_wrong_path", "failed", "oidc", 302, None, 0),
    ("status_error", "failed", "http_error", 503, None, 0),
    ("status_redirect", "failed", "http_error", 307, None, 0),
    ("bad_csrf", "failed", "protocol", 200, "granted", 0),
    ("missing_csrf_cookie", "failed", "protocol", 200, "granted", 0),
    ("csrf_wrong_path", "failed", "protocol", 200, "granted", 0),
    ("csrf_wrong_value", "failed", "protocol", 200, "granted", 0),
    ("duplicate_csrf_cookie", "failed", "protocol", 200, "granted", 0),
    ("audio_failed", "failed", "audio_failed", 0, "granted", 0),
    ("disconnected", "failed", "network", 0, "granted", 1),
    ("asr_redirect", "failed", "http_error", 307, "granted", 1),
    ("server_empty", "failed", "empty_transcript", 422, "granted", 1),
    ("empty_text", "failed", "empty_transcript", 200, "granted", 1),
    ("partial", "failed", "words_mismatch", 200, "granted", 1),
    ("poison_text", "failed", "words_mismatch", 200, "granted", 1),
    ("bad_text", "failed", "protocol", 200, "granted", 1),
    ("oversize", "failed", "protocol", 200, "granted", 1),
])
@pytest.mark.usefixtures("mock_secure_loopback")
def test_http_probe(mode, result, detail, http, consent, posts, capsys):
    fixture = Mock(mode)
    with fixture.serve() as sites:
        outcome, state = probe.run_probe(sites, "" if mode == "missing_password" else PASSWORD, fixture.audio)
    assert fixture.errors == []
    assert (outcome.result, outcome.detail, outcome.http, state) == (result, detail, http, consent)
    assert fixture.calls.count(("instance", "POST", "/api/asr/transcribe")) == posts
    assert fixture.audio_calls == posts + (mode == "audio_failed")
    if state != "granted":
        assert ("instance", "GET", "/api/csrf-token") not in fixture.calls
    if detail == "instance_not_listed":
        assert not any(role == "instance" or path.startswith("/oauth/") for role, _, path in fixture.calls)
    assert all(ident.version == 4 for ident in fixture.ids)
    chars = {"normal": 17, "streamed": 17, "one_page": 17, "long": 999, "partial": 16, "poison_text": len(POISON)}.get(mode, 0)
    match = "true" if result == "passed" else "false"
    assert outcome.line(7) == (f"[rehearsal] step=voice_transcribe result={result} http={http} chars={chars} "
                               f"words_match={match} ms=7 detail={detail}")
    assert capsys.readouterr() == ("", "")


@pytest.mark.usefixtures("mock_secure_loopback")
def test_csrf_cookie_disappearing_during_synthesis_blocks_post(monkeypatch):
    fixture = Mock("normal")
    original = probe.cookie_jar
    jars = []

    def capture_jar():
        jar = original()
        jars.append(jar)
        return jar

    def synthesize():
        jar = jars[-1]
        csrf, = [cookie for cookie in jar if cookie.name == "vibe_csrf_token"]
        jar.clear(csrf.domain, csrf.path, csrf.name)
        return fixture.audio()

    monkeypatch.setattr(probe, "cookie_jar", capture_jar)
    with fixture.serve() as sites:
        outcome, state = probe.run_probe(sites, PASSWORD, synthesize)
    assert fixture.errors == [] and fixture.audio_calls == 1
    assert (outcome.result, outcome.detail, state) == ("failed", "protocol", "granted")
    assert not fixture.ids


@pytest.mark.usefixtures("mock_secure_loopback")
def test_each_run_uses_a_new_dictation_id():
    fixture = Mock("two_runs")
    with fixture.serve() as sites:
        for _ in range(2):
            assert probe.run_probe(sites, PASSWORD, fixture.audio)[0].result == "passed"
    assert fixture.errors == []
    assert len(set(fixture.ids)) == 2


@pytest.mark.parametrize(("mode", "exit_code", "state", "detail"), [
    ("normal", 0, "granted", "ok"), ("null", 0, "unknown", "consent_not_granted"),
    ("declined", 0, "declined", "consent_not_granted"),
    ("missing_consent", 0, "unknown", "consent_not_granted"), ("mfa", 1, None, "interaction_required"),
    ("disconnected", 0, "granted", "network"), ("timeout", 1, None, "timeout"),
    ("internal", 1, None, "internal"),
])
@pytest.mark.usefixtures("mock_secure_loopback")
def test_entrypoint_emits_only_closed_line_and_state(mode, exit_code, state, detail, tmp_path, monkeypatch, capsys):
    fixture = Mock(mode)
    output = tmp_path / "outputs"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    monkeypatch.setenv("PRIVATE_DIR", str(tmp_path))
    monkeypatch.setenv("REHEARSAL_VOICE_PASSWORD", PASSWORD)
    monkeypatch.setattr(probe, "synthesize", lambda _: fixture.audio())
    with fixture.serve() as sites:
        def site_factory():
            if mode == "timeout":
                probe._deadline()
            if mode == "internal":
                raise RuntimeError(POISON)
            return sites

        monkeypatch.setattr(probe, "Sites", site_factory)
        assert probe.main() == exit_code
    info = capsys.readouterr()
    assert info.err == "" and len(info.out.splitlines()) == 1 and info.out.endswith(f"detail={detail}\n")
    assert all(value not in info.out for value in (PASSWORD, ACCESS, REFRESH, INSTANCE_COOKIE, CSRF, POISON, "Flower"))
    assert output.read_text() == f"consent_state={state}\n" if state else not output.exists()


def test_entrypoint_preserves_voice_evidence_when_consent_output_cannot_be_written(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path))  # Opening a directory for append fails.
    monkeypatch.setenv("PRIVATE_DIR", str(tmp_path))
    monkeypatch.setenv("REHEARSAL_VOICE_PASSWORD", PASSWORD)
    monkeypatch.setattr(probe, "run_probe", lambda *_: (probe.Outcome("passed", "ok", 200, 16, True), "granted"))
    assert probe.main() == 1  # Do not authorize the second login.
    output = capsys.readouterr()
    voice, diagnostic = output.out.splitlines()
    assert "result=passed http=200 chars=16 words_match=true" in voice
    assert voice.endswith("detail=ok")
    assert diagnostic == "[rehearsal] voice_delivery=github_output"
    assert output.err == ""


def test_synthesis_is_private_bounded_and_has_no_secret_env(tmp_path, monkeypatch):
    monkeypatch.setenv("REHEARSAL_VOICE_PASSWORD", PASSWORD)
    calls = []

    def audio_command(args, **kwargs):
        calls.append(args)
        assert kwargs["env"] == {"PATH": "/usr/bin:/bin"} and kwargs["timeout"] == 12
        assert kwargs["stdout"] == kwargs["stderr"] == probe.subprocess.DEVNULL
        if args[0] == "/usr/bin/say":
            assert args[-1] == probe.PHRASE
            assert Path(args[-2]).parent.is_relative_to(tmp_path)
        else:
            assert args[:7] == ["/usr/bin/afconvert", "-f", "WAVE", "-d", "LEI16@16000", "-c", "1"]
            Path(args[-1]).write_bytes(fixture_wav())

    monkeypatch.setattr(probe.subprocess, "run", audio_command)
    assert probe.synthesize(tmp_path) == fixture_wav()
    assert len(calls) == 2 and not list(tmp_path.iterdir())
