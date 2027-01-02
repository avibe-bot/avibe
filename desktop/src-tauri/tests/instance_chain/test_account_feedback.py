"""A4/A5 owning native boundaries over isolated HTTP and actual WKWebView documents.

Uses the existing native probe (in-memory credential substitute, loopback-only
transport mapping) and fixture TLS proxy. Provider/control-plane replies are
synthetic; real NativeSession cookies, AccountFlow, Coordinator and Tauri
admission/cleanup execute. This does not claim a live provider or installed app.
"""

import http.server
import hashlib
import itertools
import json
import os
from pathlib import Path
import plistlib
import queue
import shutil
import subprocess
import threading
import time
from urllib.parse import parse_qs, quote, unquote, urlsplit

import pytest

import app_bodies
import proxy


@pytest.fixture
def account_native(tmp_path, request):
    options = getattr(request, "param", {})
    calls = []
    revocation_received = threading.Event()
    revocation_release = threading.Event()
    local_document_entered = threading.Event()
    local_document_release = threading.Event()
    version_document_entered = threading.Event()
    version_document_release = threading.Event()
    sign_in_entered = threading.Event()
    sign_in_release = threading.Event()
    policy = {"grant": "ok", "factor": False}
    identity = {"account": {"id": "synthetic-account", "email": "user@example.test"}, "instances": []}

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def respond(self):
            size = int(self.headers.get("content-length", "0"))
            raw = self.rfile.read(size) if size else b""
            body = json.loads(raw) if raw else None
            headers = {key.lower(): value for key, value in self.headers.items()}
            calls.append((self.command, self.path, headers, body))
            path = urlsplit(self.path).path
            status, value, cookie = 200, {}, None
            location = None
            content_type = "application/json"
            app_response = app_bodies.response(self.command, self.path) if options.get("actual_ui") else None
            if app_response is not None:
                status, content_type, value = app_response
                if path.startswith("/p/") and policy.get("shared_admission"):
                    status, location = 302, "https://avibe.bot/show-admission"
                if path.startswith("/api/show-pages/") and path.endswith("/access"):
                    value["can_manage"] = options.get("show_manage", True)
                    value["instance_id"] = ("local" if policy.get("paired") else None) if headers["host"].startswith("127.0.0.1:") else headers["host"].split(".")[0]
                elif path.startswith("/api/show-pages/") and options.get("show_visibility"):
                    value.update(visibility=options["show_visibility"], share_id="original-share")
                if path.startswith("/api/show-pages/") and isinstance(value, dict) and "title" in value and policy.get("show_title"):
                    value["title"] = policy["show_title"]
            elif path == "/api/config/auth":
                value = {"supabase_url": "https://provider.fixture.test", "supabase_anon_key": "public-fixture"}
                if policy.get("failure") == "config":
                    status, value = 400, {"error": "synthetic_secret_lowercase"}
            elif path == "/auth/v1/token":
                grant = policy["grant"]
                if grant == "ok":
                    value = {"access_token": "synthetic-access", "refresh_token": "synthetic-refresh"}
                    cookie = "provider_only=synthetic; Path=/; Secure; HttpOnly"
                elif grant == "malformed":
                    value = "invalid-json"
                elif grant == "missing_token":
                    value = {"access_token": "synthetic-access"}
                else:
                    status = 429 if grant == "rate" else 400
                    value = {"error_code": "invalid_credentials" if grant == "invalid" else "unexpected",
                             "error_description": "secret-should-never-reach-reply"}
            elif path == "/api/auth/first-party/start":
                assert headers["origin"] == "https://avibe.bot" and "authorization" not in headers
                assert body == {"kind": "email_code", "email": "user@example.test"}
                value = {"transaction": "t" * 43}
                cookie = "__Host-avibe-sign-in-start=fixture; Secure; HttpOnly; Path=/; SameSite=Lax; Max-Age=600"
            elif path == "/api/auth/first-party/email-code":
                assert headers["origin"] == "https://avibe.bot" and "authorization" not in headers
                assert "__Host-avibe-sign-in-start=fixture" in headers.get("cookie", "")
                assert body == {"transaction": "t" * 43, "email": "user@example.test", "code": "123456"}
                value, cookie = {"bound": True}, "account=synthetic; Path=/; Secure; HttpOnly"
            elif path == "/auth/v1/otp":
                value = {}
            elif path == "/api/desktop/session":
                if policy.get("failure") == "session":
                    status, value = 400, {"error": "synthetic_secret_lowercase"}
                elif policy["factor"]:
                    status, value = 403, {"error": "two_factor_required", "email": "user@example.test",
                                          "gate": policy.get("gate", "challenge"), "methods": ["totp", "passkey"]}
                    cookie = "account_gate=synthetic; Path=/; Secure; HttpOnly"
                else:
                    value, cookie = identity, "account=synthetic; Path=/; Secure; HttpOnly"
            elif path == "/api/two-factor/verify":
                value, cookie = {}, "account=synthetic; Path=/; Secure; HttpOnly"
            elif path == "/api/two-factor/totp/setup":
                value = {"uri": "otpauth://totp/fixture", "qrSvg": "<svg></svg>", "secret": "fixture-secret", "token": "fixture-enroll"}
            elif path == "/api/two-factor/totp":
                policy["mobile_factor"] = False
                value = {"method": {"id": "totp-fixture", "kind": "totp", "name": "Authenticator",
                                    "createdAt": "2026-11-15", "lastUsedAt": None},
                         "recoveryCodes": ["fixture-recovery"]}
                cookie = "account=synthetic; Path=/; Secure; HttpOnly"
            elif path == "/api/mobile/session":
                if self.command == "DELETE":
                    revocation_received.set()
                    if policy.get("hold_revocation"):
                        assert revocation_release.wait(timeout=10), "fixture revocation response not released"
                    value = {}
                elif policy.get("mobile_factor"):
                    status, value = 403, {"error": "two_factor_required", "email": "user@example.test",
                                          "gate": "enroll", "methods": ["totp", "passkey"]}
                elif "account=synthetic" in headers.get("cookie", "") and not policy.get("account_ended"):
                    value = identity
                else:
                    status, value = 401, {"error": "signed_out"}
            elif path == "/auth/login":
                host = headers["host"]
                if policy.get("hold_sign_in"):
                    sign_in_entered.set()
                    assert sign_in_release.wait(timeout=25), "fixture sign-in not released"
                status = 302
                location = "https://avibe.bot/oauth/authorize?state=owned&redirect_uri=" + quote(f"https://{host}/auth/callback", safe="")
            elif path == "/api/desktop/instance-authorization" and policy.get("account_ended"):
                status, value = 401, {"error": "unauthorized"}
            elif path == "/api/desktop/instance-authorization":
                callback = parse_qs(body["authorize_query"])["redirect_uri"][0]
                value = ({"status": "denied"} if body["decision"] == "deny" else
                         {"status": "consent_required", "scope": "openid", "account": identity["account"],
                          "instance": {"id": "studio", "host": "studio.avibe.bot"}}
                         if policy.get("consent") and body["decision"] == "inspect" else
                         {"status": "authorized", "redirect_url": callback + "?code=fixture&state=owned"})
            elif path == "/auth/callback":
                status = 302
                if policy.get("new_device_waits"):
                    location = "/new-device/wait?next=%2F"
                else:
                    session = "again" if policy.get("sign_in_ended") else "fixture"
                    cookie = f"__Host-vibe_remote_session={session}; Secure; HttpOnly; Path=/"
            elif path == "/api/session":
                value = {"remote": True, "authenticated": True, "authorization_state": "current",
                         "sub": "synthetic-account", "instance_id": headers["host"].split(".")[0],
                         "capabilities": {"can_read_instance": True}}
                if options.get("actual_ui"):
                    value.update({"remote": not headers["host"].startswith("127.0.0.1:"),
                                  "instance_kind": "personal", "instance_role": "owner"})
                    value["capabilities"]["can_use_show_pages"] = True
                if policy.get("unreachable"):
                    status, value = 530, {}
                elif policy.get("sign_in_ended") and "__Host-vibe_remote_session=fixture" in headers.get("cookie", ""):
                    value = {"remote": True, "authenticated": False}
            elif path == "/api/desktop/local-instance":
                if policy.get("paired"):
                    value = local_descriptor()
                    if policy.get("public_access"):
                        value["remote_access"].update(requested=True, running=True)
                else:
                    status, value = 404, {"error": "not_supported"}
            elif path == "/api/csrf-token":
                value, cookie = {"csrf_token": "fixture-csrf"}, "vibe_csrf_token=fixture-csrf; Path=/"
            elif path == "/api/desktop/local-instance/prepare":
                assert headers["x-vibe-csrf-token"] == "fixture-csrf"
                value = {"operation_id": "fixture-operation", "local": local_descriptor()}
            elif path == "/api/desktop/instances/ensure-local":
                value = {"outcome": "already_paired", "owner_match": True, "instance_id": "local"}
            elif path == "/fixture-settings.js" and options.get("settings"):
                content_type = "application/javascript"
                value = Path(os.environ["DESKTOP_SETTINGS_FIXTURE"]).joinpath("settings.js").read_text()
            elif path == "/fixture-version.js" and options.get("version"):
                content_type = "application/javascript"
                value = Path(os.environ["DESKTOP_VERSION_FIXTURE"]).joinpath("version.js").read_text()
            elif path == "/fixture-load-blocker.gif" and (options.get("version") or options.get("apps")):
                # React and its native IPC execute while this subresource keeps
                # the genuine candidate's Finished callback pending.
                if policy.get("hold_version_document"):
                    version_document_entered.set()
                    assert version_document_release.wait(timeout=25), "fixture version document not released"
                content_type = "image/gif"
                value = bytes.fromhex("47494638396101000100800000000000ffffff21f90401000000002c00000000010001000002024401003b")
            elif path == "/api/version" and options.get("version"):
                value = {"current": "0.1.0", "latest": None, "update_available": False, "managed_by": "desktop",
                         "phase": "idle", "host_actions": ["check", "prereleases", "auto_update"],
                         "auto_update": True, "prereleases": False}
            elif options.get("apps") and path.startswith("/apps/"):
                content_type = "text/html"
                value = """<!doctype html><html><body><textarea id="app-draft"></textarea>
<script>window.fixtureAppDocument=crypto.randomUUID();window.fixtureLaunches=[];
window.fixtureInitialLaunch=window.__AVIBE_APP_LAUNCH__;
window.addEventListener('avibe:app-launch',event=>window.fixtureLaunches.push(event.detail));</script>
</body></html>"""
            elif options.get("apps") and path == "/fixture-app-state":
                value = {"remote_session": "__Host-vibe_remote_session=fixture" in headers.get("cookie", ""),
                         "account_cookie": "account=synthetic" in headers.get("cookie", "")}
            elif path in ("/", "/sessions/kept", "/settings/general", "/settings/shortcuts", "/settings/notifications"):
                if policy.get("hold_local_document") and path == "/" and headers["host"] == urlsplit(alternate_origin).netloc:
                    local_document_entered.set()
                    assert local_document_release.wait(timeout=15), "fixture local document not released"
                content_type = "text/html"
                value = (Path(os.environ["DESKTOP_SETTINGS_FIXTURE"]).joinpath("index.html").read_text()
                         if options.get("settings") and path == "/settings/notifications"
                         else Path(os.environ["DESKTOP_VERSION_FIXTURE"]).joinpath("index.html").read_text()
                         if options.get("version")
                         else "<!doctype html><html><body>Isolated local Workbench</body></html>")
                if options.get("apps"):
                    value = value.replace("</body>", '<img src="/fixture-load-blocker.gif"></body>')
                if headers["host"] == "studio.avibe.bot" and policy.pop("ends_once_shown", None):
                    # Good until this page has loaded, and ended before it is the open one.
                    policy["sign_in_ended"] = True
                    value = value.replace("</body>", "<script>addEventListener('load',()=>setTimeout(()=>{"
                                          "location='/auth/login?next='+encodeURIComponent('/sessions/kept');},0));</script></body>")
                if policy.get("document_redirect") and headers["host"] == "studio.avibe.bot":
                    status, location = 302, "https://other.avibe.bot/"
            else:
                status, value = 404, {"error": "fixture_unknown_path"}
            data = value if isinstance(value, bytes) else value.encode() if isinstance(value, str) else json.dumps(value).encode()
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            if cookie:
                self.send_header("Set-Cookie", cookie)
            if location:
                self.send_header("Location", location)
            self.end_headers()
            self.wfile.write(data)

        do_GET = do_POST = do_DELETE = respond

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_port}"
    alternate = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler) if options.get("lifecycle") else None
    if alternate:
        threading.Thread(target=alternate.serve_forever, daemon=True).start()
    alternate_origin = f"http://127.0.0.1:{alternate.server_port}" if alternate else None
    mappings = tmp_path / "mappings.json"
    mapped = {"avibe.bot": base, "provider.fixture.test": base, "studio.avibe.bot": base, "other.avibe.bot": base, "local.avibe.bot": base,
              f"127.0.0.1:{server.server_port}": base}
    if alternate:
        mapped[f"127.0.0.1:{alternate.server_port}"] = alternate_origin
    mappings.write_text(json.dumps(mapped))
    tunnel, tunnel_url, fingerprint, hold = proxy.start(tmp_path, mappings)
    config = tmp_path / "native.json"
    config.write_text(json.dumps({"root": str(tmp_path), "backend": base, "provider": base,
                                 "local": base, "proxy": tunnel_url, "mappings": str(mappings)}))
    foreground = not options.get("quiet_only") and os.environ.get("AVIBE_FIXTURE_FOREGROUND") == "1"
    locale = getattr(request.node, "callspec", None)
    locale = locale.params.get("locale", options.get("locale", "en")) if locale else options.get("locale", "en")
    environment = {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "AVIBE_FIXTURE_TLS_SHA256": fingerprint,
                   "AVIBE_FIXTURE_FOREGROUND": "1" if foreground else "0", "AVIBE_FIXTURE_LOCALE": locale}
    if options.get("receipt_observer"):
        environment["AVIBE_FIXTURE_RECEIPT_OBSERVER"] = "1"
    if options.get("shell"):
        environment["AVIBE_FIXTURE_SHELL"] = "1"
    for key in ("HOME", "XDG_CONFIG_HOME", "XDG_CACHE_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME",
                "AVIBE_HOME", "CODEX_HOME", "TMPDIR"):
        destination = tmp_path / key.lower()
        destination.mkdir()
        environment[key] = str(destination)
    if options.get("install_entry"):
        environment["CFFIXED_USER_HOME"] = environment["HOME"]
        host = tmp_path / "inert-host.app"
        (host / "Contents/MacOS").mkdir(parents=True)
        (host / "Contents/Info.plist").write_bytes(plistlib.dumps({
            "CFBundleIdentifier": "bot.avibe.fixture.inert-host",
        }))
        environment["AVIBE_FIXTURE_SHOW_HOST"] = str(host / "Contents/MacOS/not-an-executable")
    executable = Path(os.environ["DESKTOP_NATIVE_PROBE"]).resolve()
    assert not any(part.endswith(".app") for part in executable.parts)
    process = subprocess.Popen([str(executable), str(config)], cwd=tmp_path, env=environment,
                               stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    events = queue.Queue()
    history = []
    log = (tmp_path / "native.log").open("w")

    def collect():
        guard_results = 0
        for line in process.stdout:
            log.write(line)
            log.flush()
            try:
                event = json.loads(line)
                if event.get("event") == "guard_result":
                    guard_results += 1
                    if guard_results > 64:
                        event = {"event": "fixture_guard_limit", "count": guard_results, "limit": 64}
                        log.write(json.dumps(event) + "\n")
                        log.flush()
                        (tmp_path / "guard-limit.json").write_text(json.dumps(event))
                        history.append(event)
                        events.put(event)
                        process.terminate()
                        return
                history.append(event)
                events.put(event)
            except ValueError:
                pass

    threading.Thread(target=collect, daemon=True).start()

    def send(**command):
        process.stdin.write(json.dumps(command) + "\n")
        process.stdin.flush()

    def wait(kind, predicate=lambda _: True, timeout=20, required=True):
        deadline = time.monotonic() + timeout
        while True:
            try:
                value = events.get(timeout=max(.01, deadline - time.monotonic()))
            except queue.Empty:
                if not required:
                    return None
                pytest.fail(f"native {kind} timeout; evidence {tmp_path}")
            if value.get("event") == "fixture_guard_limit":
                pytest.fail(f"native guard loop exceeded {value['limit']} events; evidence {tmp_path}")
            if value.get("event") == kind and predicate(value):
                return value

    asked = itertools.count(1)

    def js(script, label=None, reads=False):
        # The answer is a navigation, which the page can cancel with one of its
        # own. So the page keeps it and is asked for it again. Only what `reads`
        # may run anew, where another page has come up meanwhile.
        number = next(asked)
        run = (f"(window.fixtureAsked??={{}})[{number}]??=Promise.resolve().then(async()=>{{{script}}})"
               ".catch(error=>({error:String(error)}));")
        tell = (f"window.fixtureAsked?.[{number}]?.then(value=>location='fixture-result://probe?value='"
                f"+encodeURIComponent(JSON.stringify({{asked:{number},value}})));")
        attempts = 14 if reads else 7
        for attempt in range(attempts):
            send(action="eval", label=label, script=(run if reads or not attempt else "") + tell)
            answer = wait("javascript", lambda event: isinstance(event["value"], dict) and event["value"].get("asked") == number,
                          timeout=3, required=attempt == attempts - 1)
            if answer:
                return answer["value"].get("value")

    def state():
        send(action="state")
        return wait("state")

    def request(action, generation=None):
        generation = state()["state"]["generation"] if generation is None else generation
        envelope = {"version": 1, "request_id": "feedback-fixture", "expected_generation": generation, "action": action}
        return js("return await window.__TAURI_INTERNALS__.invoke('desktop_client_request',{request:"
                  + json.dumps(envelope) + "});")

    def present(view="account", locale=None):
        suffix = f"?locale={locale}" if locale else ""
        send(action="eval", script=f"location='avibe://desktop/{view}{suffix}';")
        wait("loaded", lambda event: f"view={view}" in event["url"] and
             (locale is None or f"locale={locale}" in event["url"]))
        presentation_ready(view)

    def presentation_ready(view):
        deadline = time.monotonic() + 8
        while True:
            send(action="presentation_status")
            status = wait("presentation_status")
            if status["allowed"] and f"view={view}" in (status["url"] or ""):
                return
            assert time.monotonic() < deadline, status
            time.sleep(.02)

    try:
        wait("native_ready")
        wait("loaded", lambda event: "/account/index.html" in event["url"])
        presentation_ready("account")
        # Send one result only after mount. Repeated fixture-result navigations
        # during module loading can cancel WebKit's pending document work.
        assert js("return await new Promise(resolve=>{"
                  "const poll=setInterval(()=>{if(document.querySelector('h1')){"
                  "clearInterval(poll);clearTimeout(timeout);resolve(true);}},20);"
                  "const timeout=setTimeout(()=>{clearInterval(poll);resolve(false);},8000);"
                  "});", reads=True), "actual AccountApp has not rendered"
        if options.get("apps") or options.get("actual_ui"):
            send(action="presentation_snapshot")
            snapshot = wait("presentation_snapshot")
            assert snapshot["runtime"]["window"] == snapshot["window"], snapshot
        yield {"send": send, "wait": wait, "js": js, "state": state, "request": request, "present": present,
               "calls": calls, "policy": policy, "root": tmp_path, "history": history,
               "identity": identity, "hold": hold, "foreground": foreground,
               "local_origin": base, "alternate_origin": alternate_origin,
               "local_document_entered": local_document_entered, "local_document_release": local_document_release,
               "version_document_entered": version_document_entered, "version_document_release": version_document_release,
               "sign_in_entered": sign_in_entered, "sign_in_release": sign_in_release,
               "revocation_received": revocation_received, "revocation_release": revocation_release}
    finally:
        hold.release.set()
        revocation_release.set()
        local_document_release.set()
        version_document_release.set()
        sign_in_release.set()
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)
        server.shutdown()
        if alternate:
            alternate.shutdown()
        tunnel.shutdown()
        log.close()
        (tmp_path / "process-cleanup.json").write_text(json.dumps({
            "pid": process.pid, "exit_code": process.returncode,
            "executable": str(executable), "environment": environment,
            "server_port": server.server_port, "proxy": tunnel_url,
            "owned_http_and_proxy_shutdown": True,
        }, indent=2))
        # Retain exact wire shape without duplicating the synthetic password/tokens in logs.
        (tmp_path / "http-shapes.json").write_text(json.dumps([
            {"method": method, "path": path, "headers": sorted(headers), "fields": sorted(body or {})}
            for method, path, headers, body in calls
        ], indent=2))


def local_descriptor():
    return {"schema_version": 1, "installation_id": "fixture-installation", "device_name": "Fixture computer",
            "binding_revision": "fixture-binding", "pairing": {"instance_id": "local", "backend_url": "https://avibe.bot",
            "public_url": "https://local.avibe.bot"}, "remote_access": {"configured_enabled": False, "requested": False, "running": False},
            "enrollment": None}


def password(f):
    return f["request"]({"type": "sign_in_password", "email": "user@example.test", "password": "synthetic-password"})


@pytest.mark.parametrize("account_native", [{"receipt_observer": True}], indirect=True)
def test_plain_admitted_signout_returns_native_receipt(account_native):
    """AUTH-SETUP-176: old producer accepted the route but returned no intent."""
    f = account_native
    f["present"]("sign-out", None)
    assert f["request"]({"type": "get_state"}).get("result", {}).get("type") == "sign_out_intent"


@pytest.mark.parametrize("account_native", [{"quiet_only": True}], indirect=True)
def test_account_paste_button_verifies_code_through_native_command(account_native):
    """AUTH-SETUP-182: one click in the bundled AccountApp verifies the code from the archive's reader."""
    f = account_native
    assert not f["foreground"]
    assert f["request"]({"type": "request_otp", "email": "user@example.test"})["ok"]
    assert f["js"]("""
        const deadline = Date.now() + 5000;
        let button;
        do {
            button = [...document.querySelectorAll('button')].find(b => b.textContent.trim() === 'Paste code');
            if (button && !button.disabled) break;
            await new Promise(resolve => setTimeout(resolve, 25));
        } while (Date.now() < deadline);
        if (!button || button.disabled || window.__AVIBE_DESKTOP_CODE_PASTE__ !== true) return false;
        // Even a regression to browser paste must never inspect the system clipboard.
        Object.defineProperty(navigator, 'clipboard', { value: { readText: () => Promise.reject('fixture') } });
        button.click();
        return true;
    """) is True
    eventually(f, lambda state: state["state"]["account"]["status"] == "signed_in")
    codes = [body["code"] for method, path, _, body in f["calls"]
             if method == "POST" and path == "/api/auth/first-party/email-code"]
    assert codes == ["123456"]


@pytest.mark.parametrize("factor", [None, "totp", "recovery"])
def test_password_native_http_session_and_cookie_isolation(account_native, factor):
    """AUTH-SETUP-171/177: native first factor, factor continuation and cookie authority."""
    f = account_native
    f["policy"]["factor"] = factor is not None
    reply = password(f)
    assert reply["ok"], reply
    expected = "second_factor_required" if factor else "signed_in"
    assert reply["state"]["account"]["status"] == expected
    grant = next(call for call in f["calls"] if call[1].startswith("/auth/v1/token"))
    method, path, headers, body = grant
    assert (method, path) == ("POST", "/auth/v1/token?grant_type=password")
    assert body == {"email": "user@example.test", "password": "synthetic-password"}
    assert headers["apikey"] == "public-fixture"
    assert "authorization" not in headers
    assert headers["origin"] == "https://provider.fixture.test"
    assert "cookie" not in headers
    session = next(call for call in f["calls"] if call[1] == "/api/desktop/session")
    assert session[0] == "POST"
    assert session[2]["origin"] == "https://avibe.bot"
    assert "provider_only" not in session[2].get("cookie", "")
    assert session[3] == {"access_token": "synthetic-access", "refresh_token": "synthetic-refresh"}
    if factor:
        reply = f["request"]({"type": "verify_second_factor", "method": factor, "code": "synthetic-code"})
        assert reply["ok"] and reply["state"]["account"]["status"] == "signed_in", reply
        verification = next(call for call in f["calls"] if call[1] == "/api/two-factor/verify")
        assert "account_gate=synthetic" in verification[2]["cookie"]
        assert verification[3] == {"method": factor, "code": "synthetic-code"}
    assert f["state"]()["credential_count"] == 1
    assert f["js"]("return document.cookie;") == ""
    for forbidden in ("synthetic-password", "synthetic-access", "synthetic-refresh", "provider_only", "account_gate"):
        assert forbidden not in json.dumps(reply)


@pytest.mark.parametrize("grant,code", [
    ("invalid", "invalid_credentials"), ("rate", "rate_limited"), ("unknown", "request_failed"),
    ("malformed", "invalid_response"), ("missing_token", "invalid_response"),
])
def test_password_errors_leave_coherent_native_state_without_provider_details(account_native, grant, code):
    f = account_native
    assert f["request"]({"type": "request_otp", "email": "old@example.test"})["ok"]
    f["policy"]["grant"] = grant
    reply = password(f)
    assert not reply["ok"] and reply["error"]["code"] == code, reply
    assert reply["state"]["account"] == {"status": "signed_out", "identity": None,
                                         "email": None, "gate": None, "methods": []}
    assert f["state"]()["credential_count"] == 0
    assert not any(call[1] == "/api/desktop/session" for call in f["calls"])
    assert "secret-should-never" not in json.dumps(reply)


@pytest.mark.parametrize("stage", ["config", "session"])
def test_password_config_and_session_errors_never_echo_arbitrary_upstream_codes(account_native, stage):
    f = account_native
    f["policy"]["failure"] = stage
    result = password(f)
    assert result["error"]["code"] == "request_failed"
    assert "synthetic_secret" not in json.dumps(result)
    assert f["state"]()["credential_count"] == 0


@pytest.mark.parametrize("email,password_value,error", [
    ("invalid", "synthetic-password", "invalid_email"),
    ("user@example.test", "", "invalid_credentials"),
])
def test_invalid_first_factor_does_not_reach_http(account_native, email, password_value, error):
    f = account_native
    before = len(f["calls"])
    result = f["request"]({"type": "sign_in_password", "email": email, "password": password_value})
    assert result["error"]["code"] == error
    assert len(f["calls"]) == before


def test_cancel_fences_password_response_from_actual_http(account_native):
    f = account_native
    f["send"](action="hold", path="/auth/v1/token")
    f["wait"]("control_ready")
    envelope = {"version": 1, "request_id": "held-password", "expected_generation": f["state"]()["state"]["generation"],
                "action": {"type": "sign_in_password", "email": "user@example.test", "password": "synthetic-password"}}
    f["send"](action="eval", script="window.__TAURI_INTERNALS__.invoke('desktop_client_request',{request:"
              + json.dumps(envelope) + "});")
    f["wait"]("http_held")
    envelope["action"] = {"type": "cancel"}
    f["send"](action="eval", script="window.__TAURI_INTERNALS__.invoke('desktop_client_request',{request:"
              + json.dumps(envelope) + "});")
    eventually(f, lambda _: (active(f)["url"] or "").startswith("http://127.0.0.1"))
    f["send"](action="release")
    f["wait"]("reply", lambda event: event["error"] == "untrusted_desktop_caller")
    assert f["state"]()["credential_count"] == 0
    assert f["state"]()["state"]["account"]["status"] == "signed_out"
    assert not any(call[1] == "/api/desktop/session" for call in f["calls"])


@pytest.mark.parametrize("account_native", [{"receipt_observer": True, "locale": "zh"}], indirect=True)
def test_signout_receipt_repeats_only_in_admitted_document_and_consumes_once(account_native):
    f = account_native
    assert password(f)["ok"]
    # A route alone has no authority, even when it is otherwise trusted.
    f["send"](action="eval", script="location='tauri://localhost/account/index.html?view=sign-out&locale=en';")
    # A5 also rejects direct replacement of the admitted account route.
    assert "view=account" in f["js"]("return location.href;")
    assert "result" not in f["request"]({"type": "get_state"})
    f["present"]("sign-out", "zh")
    one = f["request"]({"type": "get_state"})
    two = f["request"]({"type": "get_state"})
    assert one.get("result", {}).get("type") == "sign_out_intent", one
    assert one["result"] == two["result"]
    receipt = one["result"]
    envelope = {"version": 1, "request_id": "consume", "expected_generation": receipt["generation"],
                "action": {"type": "sign_out", "intent_id": receipt["intent_id"]}}
    f["send"](action="eval", script="window.__TAURI_INTERNALS__.invoke('desktop_client_request',{request:"
              + json.dumps(envelope) + "});")
    f["wait"]("loaded", lambda event: event["url"].startswith("http://127.0.0.1"))
    after = f["state"]()
    assert after["credential_count"] == 0
    assert after["state"]["account"]["status"] == "signed_out"
    assert after["visible"]
    f["present"]()
    replay = f["request"]({"type": "sign_out", "intent_id": receipt["intent_id"]})
    assert not replay["ok"] and replay["error"]["code"] == "invalid_sign_out_intent"
    assert f["state"]()["state"]["generation"] == after["state"]["generation"]


@pytest.mark.parametrize("replacement", ["reload", "route", "owner", "lifecycle"])
@pytest.mark.parametrize("account_native", [{"receipt_observer": True}], indirect=True)
def test_logout_receipt_cannot_reappear_after_document_or_owner_replacement(account_native, replacement):
    f = account_native
    f["present"]("sign-out")
    receipt = f["request"]({"type": "get_state"})["result"]
    if replacement == "reload":
        f["send"](action="eval", script="location.reload();")
        f["wait"]("loaded", lambda event: "view=sign-out" in event["url"])
        assert f["request"]({"type": "get_state"})["error"] == "untrusted_desktop_caller"
        return
    elif replacement == "route":
        f["present"]()
    elif replacement == "lifecycle":
        f["send"](action="local_unavailable")
        f["wait"]("local_unavailable")
    else:
        assert f["request"]({"type": "request_otp", "email": "new@example.test"})["ok"]
    for _ in range(2):
        assert "result" not in f["request"]({"type": "get_state"})
    rejected = f["request"]({"type": "sign_out", "intent_id": receipt["intent_id"]})
    assert not rejected["ok"] and rejected["error"]["code"] == "invalid_sign_out_intent"


@pytest.mark.parametrize("locale,store_failure", [("en", False), ("zh", False), ("zh", True)])
@pytest.mark.parametrize("account_native", [{"receipt_observer": True}], indirect=True)
def test_receipt_cleanup_failure_is_visible_and_only_explicit_current_action_retries(account_native, locale, store_failure):
    """AUTH-SETUP-176: cleanup error survives new receiver without a new intent."""
    f = account_native
    assert password(f)["ok"]
    f["present"]("sign-out", locale)
    receipt = f["request"]({"type": "get_state"})["result"]
    original_receiver = active(f)["label"]
    error = "window_unavailable" if store_failure else "credentials_unavailable"
    f["send"](action="retire_failure" if store_failure else "credential_failure", enabled=True)
    f["wait"]("control_ready")
    envelope = {"version": 1, "request_id": "cleanup-failure", "expected_generation": receipt["generation"],
                "action": {"type": "sign_out", "intent_id": receipt["intent_id"]}}
    f["send"](action="eval", script="window.__TAURI_INTERNALS__.invoke('desktop_client_request',{request:"
              + json.dumps(envelope) + "});")
    f["wait"]("reply", lambda event: event["error"] == error)
    eventually(f, lambda _: owned_error_ready(f, original_receiver))
    state = f["state"]()
    assert state["credential_count"] == (0 if store_failure else 1) and state["erase_calls"] == 1
    assert state["state"]["account"]["status"] == "signed_out"
    assert "view=sign-out" in f["js"]("return location.href;"), "cleanup error lost its owned UI receiver"
    assert f"locale={locale}" in f["js"]("return location.href;")
    # Before the test issues any get_state, the product hook's first request
    # must have rendered the failure. A later manual refresh cannot mask a race.
    deadline = time.monotonic() + 5
    while not f["js"]("return Boolean(document.querySelector('[role=alert]')?.textContent.trim());", reads=True):
        assert time.monotonic() < deadline, "initial error receiver missed cleanup failure"
    failure = f["request"]({"type": "get_state"})
    assert failure["error"]["code"] == error
    assert "result" not in failure
    assert f["request"]({"type": "sign_out", "intent_id": receipt["intent_id"]})["error"]["code"] == "invalid_sign_out_intent"
    assert f["state"]()["erase_calls"] == 1
    assert password(f)["error"]["code"] == error
    f["send"](action="credential_failure", enabled=False)
    f["wait"]("control_ready")
    envelope["expected_generation"] = f["state"]()["state"]["generation"]
    envelope["action"] = {"type": "sign_out"}
    f["send"](action="eval", script="window.__TAURI_INTERNALS__.invoke('desktop_client_request',{request:"
              + json.dumps(envelope) + "});")
    f["wait"]("reply", lambda event: event["error"] == "untrusted_desktop_caller")
    assert f["js"]("return location.protocol;") == "http:"
    assert f["state"]()["credential_count"] == 0
    assert f["state"]()["erase_calls"] == (1 if store_failure else 2)


@pytest.mark.parametrize("decision", ["approve", "cancel", "new_owner", "reload"])
@pytest.mark.parametrize("account_native", [{"receipt_observer": True}], indirect=True)
def test_native_menu_guard_receipt_keeps_actual_source_and_owner(account_native, decision):
    """AUTH-SETUP-176/177: actual menu callback cannot cross a source/owner replacement."""
    f = account_native
    assert password(f)["ok"]
    f["send"](action="escape")
    assert f["wait"]("escaped")["ok"]
    f["js"]("window.addEventListener('avibe:desktop-present',e=>{e.preventDefault();window.fixtureGuard=e.detail;});return true;")
    original = f["state"]()
    f["send"](action="menu")
    deadline = time.monotonic() + 5
    receipt = None
    while not receipt:
        receipt = f["js"]("return window.fixtureGuard || null;")
        assert time.monotonic() < deadline
    assert receipt["view"] == "sign-out"
    assert f["state"]()["state"]["generation"] == original["state"]["generation"]
    if decision == "cancel":
        # Consuming the real event without returning an approval is the guard's
        # cancellation contract; it must never create an automatic fallback.
        assert f["js"]("return location.protocol;") == "http:"
        assert f["state"]()["credential_count"] == 1
        return
    if decision == "new_owner":
        f["send"](action="escape")
        f["wait"]("escaped")
    elif decision == "reload":
        f["send"](action="eval", script="location.reload();")
        f["wait"]("loaded", lambda event: event["url"].startswith("http://127.0.0.1"))
    destination = f"avibe://desktop/sign-out?native_request={receipt['presentationToken']}&locale=zh"
    f["send"](action="eval", script="location=" + json.dumps(destination))
    if decision == "approve":
        f["wait"]("loaded", lambda event: "view=sign-out" in event["url"] and "locale=zh" in event["url"])
        assert f["request"]({"type": "get_state"})["result"]["type"] == "sign_out_intent"
    else:
        # Process another native eval after the attempted navigation callback.
        assert f["js"]("return location.protocol;") == "http:"
        assert f["state"]()["credential_count"] == 1


@pytest.mark.parametrize("account_native", [{"receipt_observer": True}], indirect=True)
def test_new_explicit_escape_supersedes_delayed_cleanup_error_presentation(account_native):
    f = account_native
    assert password(f)["ok"]
    f["present"]("sign-out")
    receipt = f["request"]({"type": "get_state"})["result"]
    for action in ["credential_failure", "hold_error_view"]:
        f["send"](action=action, enabled=True)
        f["wait"]("control_ready")
    envelope = {"version": 1, "request_id": "late-error", "expected_generation": receipt["generation"],
                "action": {"type": "sign_out", "intent_id": receipt["intent_id"]}}
    f["send"](action="eval", script="window.__TAURI_INTERNALS__.invoke('desktop_client_request',{request:"
              + json.dumps(envelope) + "});")
    f["wait"]("error_view_held")
    f["send"](action="escape")
    f["wait"]("loaded", lambda event: event["url"].startswith("http://127.0.0.1"))
    generation = f["state"]()["state"]["generation"]
    f["send"](action="release_error_view")
    f["wait"]("reply", lambda event: event["error"] == "untrusted_desktop_caller")
    assert f["state"]()["state"]["generation"] == generation
    assert f["js"]("return location.protocol;") == "http:"
    assert f["state"]()["erase_calls"] == 1


@pytest.mark.parametrize("source", ["local", "remote"])
def test_back_preserves_actual_workbench_document(account_native, source):
    """A5: Back retains DOM, route, scroll and draft; URL restoration is insufficient."""
    f = account_native
    if source == "local":
        f["send"](action="escape")
        assert f["wait"]("escaped")["ok"]
    else:
        f["identity"]["instances"] = [{"id": "studio", "name": "shared-studio", "host": "studio.avibe.bot",
            "url": "https://studio.avibe.bot", "relationship": "shared", "owner_email": "owner@example.test", "available": True}]
        assert password(f)["ok"]
        f["send"](action="eval", script="window.__TAURI_INTERNALS__.invoke('desktop_client_request',{request:"
                  + json.dumps({"version": 1, "request_id": "select", "expected_generation": f["state"]()["state"]["generation"],
                                "action": {"type": "select_instance", "instance_id": "studio"}}) + "});")
        deadline = time.monotonic() + 15
        while f["state"]()["state"]["connection"]["committed"]["kind"] != "remote":
            assert time.monotonic() < deadline
            time.sleep(.05)
    before = f["js"]("""
        window.feedbackDocument = crypto.randomUUID();
        document.body.innerHTML = '<textarea id="draft"></textarea><div style="height:3000px"></div>';
        document.querySelector('#draft').value = 'unsubmitted fixture';
        history.pushState({}, '', '/?session=retained#draft');
        window.scrollTo(0, 600);
        return {id:window.feedbackDocument,url:location.href,scroll:scrollY,draft:document.querySelector('#draft').value};
    """)
    f["present"]("instances")
    f["send"](action="eval", script="window.__TAURI_INTERNALS__.invoke('desktop_client_request',{request:"
              + json.dumps({"version": 1, "request_id": "back", "expected_generation": f["state"]()["state"]["generation"],
                            "action": {"type": "cancel"}}) + "});")
    deadline = time.monotonic() + 8
    while True:
        f["send"](action="presentation_status")
        status = f["wait"]("presentation_status")
        if status["url"] == before["url"]:
            break
        assert time.monotonic() < deadline, status
        time.sleep(.05)
    after = f["js"]("return {id:window.feedbackDocument ?? null,url:location.href,scroll:scrollY,draft:document.querySelector('#draft')?.value ?? null};")
    assert after == before


def catalog_entry(instance_id="studio"):
    return {"id": instance_id, "name": f"shared-{instance_id}", "host": f"{instance_id}.avibe.bot",
            "url": f"https://{instance_id}.avibe.bot", "relationship": "shared",
            "owner_email": "owner@example.test", "available": True}


def popup_snapshot(f):
    f["send"](action="update_control", operation="snapshot")
    return f["wait"]("popup_snapshot")["popup"]


def popup_request(f, action):
    envelope = {"version": 1, "request_id": "popup-fixture",
                "expected_generation": f["state"]()["state"]["generation"], "action": action}
    return f["js"]("return window.__TAURI_INTERNALS__.invoke('desktop_client_request',{request:"
                   + json.dumps(envelope) + "}).catch(error=>({rejected:String(error)}));", "update-popover")


def committed_remote(f):
    f["identity"]["instances"] = [catalog_entry()]
    assert password(f)["ok"]
    dispatch(f, {"type": "select_instance", "instance_id": "studio"})
    eventually(f, lambda state: state["state"]["connection"]["committed"]["kind"] == "remote")
    label = active(f)["label"]
    marker = f["js"]("""
        window.retainedMarker=crypto.randomUUID();history.pushState({},'', '/?remote=retained');
        const input=document.createElement('textarea');input.id='retained-draft';input.value='unsent fixture';
        document.body.append(input);return [window.retainedMarker,location.href,history.length,input.value];
    """)
    return label, marker


@pytest.mark.parametrize("account_native", [{"shell": True}], indirect=True)
def test_actual_remote_update_popup_retains_document_and_owns_only_update_actions(account_native):
    """AUTH-SETUP-177/178: popup GetState must not borrow Account authority.

    The mechanically integrated native baseline cannot find A5's physical main;
    owner mocks cannot establish real child construction, IPC or DOM consumption.
    """
    f = account_native
    remote, marker = committed_remote(f)
    before = presentation_snapshot(f)
    start = len(f["history"])
    f["send"](action="menu", view="updates")
    eventually(f, lambda _: popup_snapshot(f) is not None or any(
        event.get("event") == "popup_open_rejected" for event in f["history"][start:]))
    assert not [event for event in f["history"][start:] if event.get("event") == "popup_open_rejected"], (
        "actual popup producer rejected A5's physical main", f["history"][start:])
    eventually(f, lambda _: popup_snapshot(f)["visible"])
    popup = popup_snapshot(f)
    assert popup["position"]["x"] < -10000 and not popup["focused"], popup
    eventually(f, lambda _: f["js"]("return Boolean(document.querySelector('[data-update-popover] [role=dialog]'));", "update-popover"))
    reply = popup_request(f, {"type": "get_state"})
    assert reply["ok"] and "result" not in reply, reply
    assert any(event.get("event") == "page_load" and event.get("label") == "update-popover"
               and event.get("finished") for event in f["history"])
    assert f["js"]("return [window.retainedMarker,location.href,history.length,document.querySelector('#retained-draft').value];", remote) == marker
    for action in [{"type": "cancel"}, {"type": "sign_out"}, {"type": "return_local"},
                   {"type": "select_instance", "instance_id": "studio"}]:
        assert popup_request(f, action) == {"rejected": "untrusted_desktop_caller"}, action
    # B1: the popup may drive the selected instance's updater too; the shell
    # answers with its own reply (here the instance is still loading).
    instance = popup_request(f, {"type": "instance_update_refresh"})
    assert "rejected" not in instance and instance["state"]["instance_update"]["instance_id"] == "studio", instance
    # The Workbench, local or remote, can drive neither updater.
    instance_actions = [{"type": "instance_update_refresh"}, {"type": "instance_update_check"},
                        {"type": "instance_update_set_prereleases", "enabled": True},
                        {"type": "instance_update_set_auto_update", "enabled": False},
                        {"type": "instance_update_install", "target_version": "3.2.8rc4"}]
    for action in [{"type": "get_state"}, {"type": "update_set_auto_update", "enabled": False}, *instance_actions]:
        envelope = {"version": 1, "request_id": "remote-cannot-borrow-popup",
                    "expected_generation": f["state"]()["state"]["generation"], "action": action}
        assert f["js"]("return window.__TAURI_INTERNALS__.invoke('desktop_client_request',{request:"
                       + json.dumps(envelope) + "}).then(()=>false,()=>true);", remote)
    # The actual AccountApp toggle invokes the actual private updater preference.
    eventually(f, lambda _: f["js"]("return document.querySelectorAll('[role=switch]').length===2;", "update-popover"))
    initial = f["js"]("return [...document.querySelectorAll('[role=switch]')].map(e=>({name:e.getAttribute('aria-label'),checked:e.getAttribute('aria-checked')}));", "update-popover")
    (f["root"] / "popup-switches.json").write_text(json.dumps(initial, indent=2))
    current = reply["state"]["desktop"]["update"]["autoUpdate"]
    f["js"]("document.querySelectorAll('[role=switch]')[1].click();return true;", "update-popover")
    eventually(f, lambda _: popup_request(f, {"type": "get_state"})["state"]["desktop"]["update"]["autoUpdate"] != current)
    now = presentation_snapshot(f)
    for key in ("owner", "window", "document", "label", "runtime", "returning", "logout"):
        assert now[key] == before[key], (key, before, now)
    assert not [call for call in f["calls"] if call[0] == "DELETE"]
    assert f["state"]()["erase_calls"] == 0
    (f["root"] / "popup-result.json").write_text(json.dumps({"popup": popup, "before": before, "after": now}, indent=2))
    f["send"](action="eval", label="update-popover",
              script="window.dispatchEvent(new KeyboardEvent('keydown',{key:'Escape',bubbles:true}));")
    eventually(f, lambda _: popup_snapshot(f) is None)
    assert f["js"]("return [window.retainedMarker,location.href,history.length,document.querySelector('#retained-draft').value];", remote) == marker


@pytest.mark.parametrize("account_native", [{"shell": True}], indirect=True)
@pytest.mark.parametrize("entry", ["menu:updates", "updater"])
def test_remote_update_popup_requires_recovery_acknowledgement_and_fresh_request(account_native, entry):
    """AUTH-SETUP-176: retained remote selection cannot bypass the Account guard."""
    f = account_native
    remote, marker = committed_remote(f)
    f["present"]("account")
    recovery_page(f)
    original = presentation_snapshot(f)
    before = f["state"]()
    start = len(f["history"])
    ordinary_presentation(f, entry)
    current, callbacks = presentation_outcome(f, start, original["label"])
    assert current["label"] == original["label"] and callbacks[-1]["result"] == '"protected_refused"'
    assert popup_snapshot(f) is None and not current["logout"]
    assert f["js"]("return document.body.innerText.includes('fixture-recovery');")
    assert f["state"]()["erase_calls"] == before["erase_calls"]
    assert f["state"]()["state"]["generation"] == before["state"]["generation"]
    assert not [call for call in f["calls"] if call[0] == "DELETE"]
    f["js"]("[...document.querySelectorAll('button')].find(b=>b.textContent==='I have saved these codes').click();return true;")
    eventually(f, lambda _: f["js"]("return !document.body.innerText.includes('fixture-recovery');"))
    f["send"](action="shell_control", operation="finished")
    f["wait"]("shell_control", lambda event: event["operation"] == "finished")
    assert popup_snapshot(f) is None
    ordinary_presentation(f, entry)
    eventually(f, lambda _: popup_snapshot(f) is not None)
    eventually(f, lambda _: popup_snapshot(f)["visible"])
    assert popup_request(f, {"type": "get_state"})["ok"]
    assert presentation_snapshot(f)["label"] == original["label"]
    assert f["js"]("return [window.retainedMarker,location.href,history.length,document.querySelector('#retained-draft').value];", remote) == marker


@pytest.mark.parametrize("account_native", [{"shell": True}], indirect=True)
@pytest.mark.parametrize("phase", ["build", "finished"])
def test_popup_delayed_native_work_cannot_show_after_source_retirement(account_native, phase):
    """AUTH-SETUP-176: real build/Finished retains its original presentation."""
    f = account_native
    committed_remote(f)
    f["send"](action="update_control", operation="hold", phase=phase)
    f["wait"]("update_control", lambda event: event["operation"] == "hold")
    f["send"](action="menu", view="updates")
    f["wait"]("update_held", lambda event: event["phase"] == phase)
    held = popup_snapshot(f)
    if held:
        assert not held["focused"] and held["position"]["x"] < -10000
        assert not held["visible"], "parented popup became visible before source-fenced Finished"
    # The remote Runtime fixture has no Workbench discard listener. Its actual
    # explicit presentation URL is the independent document-retirement trigger.
    f["present"]("account")
    eventually(f, lambda _: f["js"]("return Boolean(document.querySelector('h1'));"))
    account = active(f)["label"]
    f["send"](action="update_control", operation="release", phase=phase)
    f["wait"]("update_released", lambda event: event["phase"] == phase)
    if phase == "finished":
        f["wait"]("popup_stale_finished")
        eventually(f, lambda _: popup_snapshot(f) is None)
    else:
        f["wait"]("popup_build_settled")
        assert popup_snapshot(f) is None
    # A fresh explicit request supplies the new Account source and remains live.
    f["send"](action="menu", view="updates")
    eventually(f, lambda _: popup_snapshot(f) is not None)
    eventually(f, lambda _: popup_request(f, {"type": "get_state"}).get("ok"))
    assert active(f)["label"] == account
    assert not any(event.get("event") == "popup_shown" for event in f["history"][:next(
        index for index, event in enumerate(f["history"])
        if event.get("event") == "update_released" and event.get("phase") == phase)])


@pytest.mark.parametrize("account_native", [{"shell": True}], indirect=True)
@pytest.mark.parametrize("retirement", ["rebuild", "reload"])
def test_popup_get_state_reply_cannot_cross_same_label_rebuild(account_native, retirement):
    """AUTH-SETUP-177: hold the real result before the actual receiver recheck."""
    f = account_native
    committed_remote(f)
    f["send"](action="menu", view="updates")
    eventually(f, lambda _: popup_snapshot(f) is not None)
    # Initial IPC can complete before the initial Finished. Establish the actual
    # mounted receiver first so that a later Finished belongs to the reload.
    eventually(f, lambda _: popup_snapshot(f)["visible"])
    eventually(f, lambda _: f["js"]("return Boolean(document.querySelector('[data-update-popover] [role=dialog]'));", "update-popover"))
    eventually(f, lambda _: popup_request(f, {"type": "get_state"}).get("ok"))
    f["send"](action="update_control", operation="hold", phase="client")
    f["wait"]("update_control", lambda event: event["operation"] == "hold")
    generation = f["state"]()["state"]["generation"]
    f["send"](action="eval", label="update-popover", script="window.__TAURI_INTERNALS__.invoke('desktop_client_request',{request:"
              + json.dumps({"version": 1, "request_id": "held-popup-state", "expected_generation": generation,
                            "action": {"type": "get_state"}}) + "}).catch(()=>{});")
    f["wait"]("update_held", lambda event: event["phase"] == "client")
    if retirement == "rebuild":
        f["send"](action="update_control", operation="close")
        eventually(f, lambda _: popup_snapshot(f) is None)
        f["send"](action="menu", view="updates")
        eventually(f, lambda _: popup_snapshot(f) is not None)
    else:
        start = len(f["history"])
        f["send"](action="eval", label="update-popover", script="location.reload();")
        eventually(f, lambda _: any(event.get("event") == "page_load" and event.get("label") == "update-popover"
                                   and event.get("finished") for event in f["history"][start:]))
    eventually(f, lambda _: popup_request(f, {"type": "get_state"}).get("ok"))
    marker = f["js"]("window.popupMarker=crypto.randomUUID();return window.popupMarker;", "update-popover")
    f["send"](action="update_control", operation="release", phase="client")
    f["wait"]("update_released", lambda event: event["phase"] == "client")
    stale = f["wait"]("reply", lambda event: event.get("label") == "update-popover" and event.get("error") is not None)
    assert stale["error"] == "untrusted_desktop_caller", stale
    assert f["js"]("return window.popupMarker;", "update-popover") == marker
    assert popup_request(f, {"type": "get_state"})["ok"]


@pytest.mark.parametrize("account_native", [{"shell": True}], indirect=True)
def test_recovery_finalization_retires_an_approved_loading_remote_popup(account_native):
    """AUTH-SETUP-176: material-producing action defeats an approved popup."""
    f = account_native
    committed_remote(f)
    f["present"]("account")
    recovery_page(f, submit=False)
    f["send"](action="update_control", operation="hold", phase="build")
    f["wait"]("update_control", lambda event: event["operation"] == "hold")
    f["send"](action="menu", view="updates")
    f["wait"]("update_held", lambda event: event["phase"] == "build")
    f["send"](action="eval", script="document.querySelector('#factor-code').form.requestSubmit();")
    eventually(f, lambda _: f["js"]("return document.body.innerText.includes('fixture-recovery');"))
    current = presentation_snapshot(f)
    f["send"](action="update_control", operation="release", phase="build")
    f["wait"]("popup_build_settled")
    assert popup_snapshot(f) is None
    start = len(f["history"])
    f["send"](action="menu", view="updates")
    refused, callbacks = presentation_outcome(f, start, current["label"])
    assert callbacks[-1]["result"] == '"protected_refused"' and refused["label"] == current["label"]
    assert popup_snapshot(f) is None
    f["js"]("[...document.querySelectorAll('button')].find(b=>b.textContent==='I have saved these codes').click();return true;")
    eventually(f, lambda _: f["js"]("return !document.body.innerText.includes('fixture-recovery');"))
    assert popup_snapshot(f) is None
    f["send"](action="menu", view="updates")
    eventually(f, lambda _: popup_snapshot(f) is not None)
    assert popup_request(f, {"type": "get_state"})["ok"]


@pytest.mark.parametrize("account_native", [{"shell": True, "lifecycle": True, "version": True}], indirect=True)
@pytest.mark.parametrize("entry", ["rebind", "signout", "preserved-account"])
@pytest.mark.parametrize("late_rejection", [False, True])
def test_actual_version_badge_recovers_after_candidate_publication(account_native, entry, late_rejection):
    """AUTH-SETUP-178: candidate denial must not permanently disable its badge.

    Unlike consumer mocks this holds a real load-blocking image, executes native
    admission and observes the actual JS Any listener on the published child.
    """
    f = account_native
    if entry == "signout":
        assert password(f)["ok"]
    f["send"](action="escape")
    assert f["wait"]("escaped")["ok"]
    original = active(f)["label"]
    if entry in ("signout", "preserved-account"):
        f["present"]("account")
        eventually(f, lambda _: f["js"]("return Boolean(document.querySelector('h1'));"))
    f["policy"]["hold_version_document"] = True
    if late_rejection:
        f["send"](action="update_control", operation="hold", phase="state", exclude=original)
        f["wait"]("update_control", lambda event: event["operation"] == "hold")
    start = len(f["history"])
    if entry == "signout":
        f["policy"]["hold_revocation"] = True
        f["send"](action="menu", view="sign-out")
    else:
        f["send"](action="runtime_rebind", origin=f["alternate_origin"])
        f["wait"]("runtime_rebind")
    assert f["version_document_entered"].wait(timeout=8), "React document's subresource did not start"
    denied = f["wait"]("updater_probe", lambda event: event["label"] != original and "Err" in event["result"])
    candidate = denied["label"]
    assert "Workbench" in denied["result"]["Err"]
    if late_rejection:
        f["wait"]("update_held", lambda event: event["phase"] == "state")
    assert not any(event.get("event") == "page_load" and event.get("label") == candidate
                   and event.get("finished") for event in f["history"][start:])
    marker = f["js"]("""
        document.querySelector('#retained-draft').value='candidate draft';
        return [window.fixtureDocument,location.href,history.length,document.querySelector('#retained-draft').value];
    """, candidate)
    f["version_document_release"].set()
    f["wait"]("replacement_finished", lambda event: event["ok"])
    if entry == "preserved-account":
        denied_retained = f["js"]("return window.__TAURI_INTERNALS__.invoke('desktop_update_state').then(()=>false,()=>true);", candidate)
        assert denied_retained
        account_return_action(f, "back")
    eventually(f, lambda _: active(f)["label"] == candidate)
    if late_rejection:
        # A real post-unlock projection reaches the mounted listener while the
        # earlier genuine rejection is still waiting to return.
        observations = f["js"]("return window.fixtureObservations;", candidate)
        assert any(item.get("event") == "avibe:desktop-client-state" for item in observations)
        f["send"](action="update_control", operation="release", phase="state")
        f["wait"]("update_released", lambda event: event["phase"] == "state")
    admitted = f["js"]("return window.__TAURI_INTERNALS__.invoke('desktop_update_state');", candidate)
    assert "autoUpdate" in admitted, admitted
    # Retain the independent positive native read even when the old consumer
    # remains permanently disabled and the following assertion fails.
    (f["root"] / "candidate-admission.json").write_text(json.dumps({
        "denied": denied, "admitted": admitted, "marker": marker,
        "observations": f["js"]("return window.fixtureObservations;", candidate),
    }, indent=2))
    deadline = time.monotonic() + 5
    while not f["js"]("return window.fixtureListenerSnapshot().length>0;", candidate):
        assert time.monotonic() < deadline, {
            "regression": "same admitted document never restored its updater subscription",
            "native_available": admitted, "candidate": candidate, "original_denial": denied,
        }
        time.sleep(.03)
    f["js"]("document.querySelector('button[aria-controls]').click();return true;", candidate)
    eventually(f, lambda _: f["js"]("return Boolean(document.querySelector('[role=switch][aria-label=\"Update automatically\"]:not(:disabled)'));", candidate))
    listens = f["js"]("return window.fixtureListenerSnapshot();", candidate)
    assert listens and listens[-1]["target"] == {"kind": "Any"}, listens
    assert any(event.get("event") == "updater_ready" and event.get("label") == candidate
               and event["result"] == {"Ok": None} for event in f["history"])
    start_setting = len(f["history"])
    f["js"]("document.querySelector('[role=switch][aria-label=\"Update automatically\"]').click();return true;", candidate)
    eventually(f, lambda _: any(event.get("event") == "updater_setting" and event.get("label") == candidate
                               for event in f["history"][start_setting:]))
    setting = next(event for event in f["history"][start_setting:] if event.get("event") == "updater_setting")
    assert setting["result"] == {"Ok": not admitted["autoUpdate"]}
    eventually(f, lambda _: f["js"]("return window.fixtureObservations.some(item=>item.event==='avibe:desktop-update-state'&&item.payload.autoUpdate==="
                                   + json.dumps(not admitted["autoUpdate"]) + ");", candidate))
    assert f["js"]("return document.querySelector('[role=switch][aria-label=\"Update automatically\"]').getAttribute('aria-checked');", candidate) == str(not admitted["autoUpdate"]).lower()
    assert f["js"]("return [window.fixtureDocument,location.href,history.length,document.querySelector('#retained-draft').value];", candidate) == marker
    if entry == "signout":
        assert f["state"]()["credential_count"] == 0
        assert f["revocation_received"].wait(timeout=5)
        assert sum(method == "DELETE" and path == "/api/mobile/session" for method, path, _, _ in f["calls"]) == 1
        f["revocation_release"].set()
    (f["root"] / "version-consumer-result.json").write_text(json.dumps(f["js"]("return window.fixtureObservations;", candidate), indent=2))


@pytest.mark.parametrize("account_native", [{"shell": True, "lifecycle": True, "version": True}], indirect=True)
def test_recovered_version_badge_consumes_only_the_correlated_pending_open(account_native):
    """AUTH-SETUP-178: observe readiness/receipt before the held follow-up read.

    The pending-open listener normally starts an explicit update check after its
    read. Teardown ends this fixture while that genuine read is held, so this
    case proves delivery/consumption without invoking discovery or installation.
    """
    f = account_native
    f["send"](action="escape")
    assert f["wait"]("escaped")["ok"]
    original = active(f)["label"]
    f["policy"]["hold_version_document"] = True
    f["send"](action="runtime_rebind", origin=f["alternate_origin"])
    assert f["version_document_entered"].wait(timeout=8)
    denied = f["wait"]("updater_probe", lambda event: event["label"] != original and "Err" in event["result"])
    candidate = denied["label"]
    f["send"](action="update_control", operation="hold", phase="state", exclude=original, skip=1)
    f["wait"]("update_control", lambda event: event["operation"] == "hold")
    f["send"](action="shell_control", operation="queue_updates")
    f["wait"]("shell_control", lambda event: event["operation"] == "queue_updates")
    f["send"](action="shell_status")
    pending = f["wait"]("shell_status")["pending_update"]
    assert pending is not None
    start = len(f["history"])
    f["version_document_release"].set()
    eventually(f, lambda _: any(event.get("event") == "update_held" and event["phase"] == "state"
                               for event in f["history"][start:]))
    eventually(f, lambda _: any(event.get("event") == "update_delivery" and event["id"] == pending
                               and event["result"] == '"handled"' for event in f["history"][start:]))
    assert active(f)["label"] == candidate
    f["send"](action="shell_status")
    assert f["wait"]("shell_status")["pending_update"] is None
    f["js"]("return window.__TAURI_INTERNALS__.invoke('desktop_update_panel_ready');", candidate)
    f["send"](action="shell_status")
    assert f["wait"]("shell_status")["pending_update"] is None
    handled = [event for event in f["history"][start:] if event.get("event") == "update_delivery"
               and event["result"] == '"handled"']
    assert len(handled) == 1 and handled[0]["id"] == pending, handled
    assert f["js"]("return Boolean(document.querySelector('[role=dialog]'));", candidate)
    (f["root"] / "pending-open-result.json").write_text(json.dumps({
        "pending": pending, "handled": handled, "consumer": f["js"]("return window.fixtureObservations;", candidate),
        "boundary": "terminated while genuine follow-up state result held, before check/install",
    }, indent=2))


@pytest.mark.parametrize("account_native", [{"shell": True, "version": True}], indirect=True)
def test_candidate_cannot_borrow_a_live_popup_receiver(account_native):
    """AUTH-SETUP-177: an actual candidate cannot borrow a valid popup's admission.

    The live popup is a positive control while an actual remote load remains
    unpublished; role mocks alone do not exercise this simultaneous IPC path.
    """
    f = account_native
    remote, _ = committed_remote(f)
    f["present"]("instances")
    account = active(f)["label"]
    f["identity"]["instances"] = [catalog_entry(), catalog_entry("other")]
    assert f["request"]({"type": "refresh_instances"})["ok"]
    f["send"](action="menu", view="updates")
    eventually(f, lambda _: popup_snapshot(f) is not None)
    eventually(f, lambda _: popup_request(f, {"type": "get_state"}).get("ok"))
    f["policy"]["hold_version_document"] = True
    dispatch(f, {"type": "select_instance", "instance_id": "other"})
    assert f["version_document_entered"].wait(timeout=8)
    candidate = next(view["label"] for view in f["state"]()["views"]
                     if view["label"] not in [remote, account, "update-popover"])
    assert popup_request(f, {"type": "get_state"})["ok"]
    for action in [{"type": "get_state"}, {"type": "update_set_auto_update", "enabled": True}]:
        envelope = {"version": 1, "request_id": "candidate-cannot-borrow-popup",
                    "expected_generation": f["state"]()["state"]["generation"], "action": action}
        result = f["js"]("return window.__TAURI_INTERNALS__.invoke('desktop_client_request',{request:"
                         + json.dumps(envelope) + "}).then(()=>({allowed:true}),error=>({error:String(error)}));", candidate)
        # The real capability boundary rejects this remote candidate before the
        # Rust command owner. A live popup must not lend its local capability.
        assert result.get("error", "").startswith(
            f'desktop_client_request not allowed on window "main", webview "{candidate}"'), result
    assert f["js"]("return window.__TAURI_INTERNALS__.invoke('desktop_update_state').then(()=>false,()=>true);", candidate)
    f["policy"]["hold_version_document"] = False
    f["version_document_release"].set()
    eventually(f, lambda _: active(f)["label"] == candidate)
    assert f["js"]("return window.__TAURI_INTERNALS__.invoke('desktop_update_state').then(()=>false,()=>true);", candidate)
    assert f["js"]("return window.fixtureListenerSnapshot();", candidate) == []
    assert not [event for event in f["history"] if event.get("event") == "updater_setting"
                and event.get("label") == candidate]


@pytest.mark.parametrize("account_native", [{"shell": True, "version": True}], indirect=True)
def test_retired_version_document_cannot_apply_a_delayed_success_to_remote(account_native):
    """AUTH-SETUP-177/178: a real successful read cannot revive a retired document.

    Hold the original local consumer's real native result, commit a remote
    document, then deliver it. This adds native receiver retirement to UI's
    callback-order controls without manufacturing state or completion events.
    """
    f = account_native
    f["identity"]["instances"] = [catalog_entry()]
    assert password(f)["ok"]
    f["send"](action="escape")
    assert f["wait"]("escaped")["ok"]
    local = active(f)["label"]
    eventually(f, lambda _: f["js"]("return window.fixtureListenerSnapshot().length>0;", local))
    eventually(f, lambda _: any(event.get("event") == "updater_ready" and event.get("label") == local
                               and "Ok" in event["result"] for event in f["history"]))
    f["send"](action="update_control", operation="hold", phase="state")
    f["wait"]("update_control", lambda event: event["operation"] == "hold")
    start = len(f["history"])
    f["send"](action="shell_control", operation="queue_updates")
    f["wait"]("shell_control", lambda event: event["operation"] == "queue_updates")
    f["js"]("return window.__TAURI_INTERNALS__.invoke('desktop_update_panel_ready');", local)
    eventually(f, lambda _: any(event.get("event") == "update_held" and event["phase"] == "state"
                               for event in f["history"][start:]))
    held = [event for event in f["history"][start:] if event.get("event") == "updater_probe"
            and event.get("label") == local]
    assert held and "Ok" in held[-1]["result"], held
    f["present"]("instances")
    dispatch(f, {"type": "select_instance", "instance_id": "studio"})
    eventually(f, lambda state: state["state"]["connection"]["committed"]["kind"] == "remote")
    remote = active(f)["label"]
    assert local not in [view["label"] for view in f["state"]()["views"]]
    marker = f["js"]("return window.fixtureDocument;", remote)
    f["send"](action="update_control", operation="release", phase="state")
    f["wait"]("update_released", lambda event: event["phase"] == "state")
    assert f["js"]("return window.__TAURI_INTERNALS__.invoke('desktop_update_state').then(()=>false,()=>true);", remote)
    assert f["js"]("return [window.fixtureDocument,window.fixtureListenerSnapshot()];", remote) == [marker, []]
    assert not [event for event in f["history"] if event.get("event") == "updater_ready"
                and event.get("label") == remote and "Ok" in event["result"]]
    (f["root"] / "retired-success-result.json").write_text(json.dumps({
        "held": held, "retired": local, "remote": remote, "marker": marker,
    }, indent=2))


def dispatch(f, action, request_id="a5-operation"):
    envelope = {"version": 1, "request_id": request_id, "expected_generation": f["state"]()["state"]["generation"],
                "action": action}
    f["send"](action="eval", script="window.__TAURI_INTERNALS__.invoke('desktop_client_request',{request:"
              + json.dumps(envelope) + "}).catch(()=>{});")


def active(f):
    f["send"](action="presentation_status")
    return f["wait"]("presentation_status")


def owned_error_ready(f, previous=None):
    status = active(f)
    return status["allowed"] and status["label"] != previous and "view=sign-out" in (status["url"] or "")


def eventually(f, predicate, timeout=15):
    deadline = time.monotonic() + timeout
    while True:
        state = f["state"]()
        if predicate(state):
            return state
        assert time.monotonic() < deadline, state
        time.sleep(.03)


@pytest.mark.parametrize("escape", ["cancel", "sign_out"])
def test_held_candidate_never_gets_authority_and_escape_retires_only_its_roles(account_native, escape):
    """A5: actual document socket held before retirement; escape must beat its completion."""
    f = account_native
    f["identity"]["instances"] = [catalog_entry()]
    assert password(f)["ok"]
    f["send"](action="escape")
    assert f["wait"]("escaped")["ok"]
    original = active(f)
    marker = f["js"]("window.retainedMarker=crypto.randomUUID();return window.retainedMarker;")
    f["present"]("instances")
    hidden = f["js"]("return window.__TAURI_INTERNALS__.invoke('desktop_client_request',{request:"
                    + json.dumps({"version": 1, "request_id": "hidden", "expected_generation": 0,
                                  "action": {"type": "get_state"}})
                    + "}).then(()=>({allowed:true}),error=>({allowed:false,error:String(error)}));", original["label"])
    assert not hidden["allowed"], hidden
    f["hold"].arm("studio.avibe.bot", "/")
    dispatch(f, {"type": "select_instance", "instance_id": "studio"})
    assert f["hold"].entered.wait(10)
    staged = f["state"]()
    assert staged["state"]["connection"]["committed"]["kind"] == "local"
    assert any(view["label"] == original["label"] for view in staged["views"])
    assert not (f["root"] / "instance-recency.json").exists()
    dispatch(f, {"type": escape})
    eventually(f, lambda state: len(state["views"]) == 1 and not state["views"][0]["label"].startswith("main-account-"))
    f["hold"].release.set()
    if escape == "cancel":
        assert active(f)["label"] == original["label"]
        assert f["js"]("return window.retainedMarker;") == marker
        assert f["state"]()["credential_count"] == 1
    else:
        assert active(f)["label"] != original["label"]
        assert f["state"]()["credential_count"] == 0
    assert not (f["root"] / "instance-recency.json").exists()
    assert f["state"]()["instance_stores"] == 0


@pytest.mark.parametrize("failure,code", [
    ("show_failure", "window_unavailable"),
    ("retire_failure", "window_unavailable"),
    ("credential_write_failure", "credentials_unavailable"),
    ("connection_record_failure", "connection_record_unavailable"),
])
def test_terminal_selection_failure_converges_without_success_or_recency(account_native, failure, code):
    """A5: await OS/persistence, keep a visible error receiver and explicit safe cleanup."""
    f = account_native
    f["identity"]["instances"] = [catalog_entry(), catalog_entry("other")]
    assert password(f)["ok"]
    if failure == "retire_failure":
        dispatch(f, {"type": "select_instance", "instance_id": "studio"})
        eventually(f, lambda state: state["state"]["connection"]["committed"]["kind"] == "remote")
        assert f["state"]()["instance_stores"] == 1
    else:
        f["send"](action="escape")
        assert f["wait"]("escaped")["ok"]
    recency_path = f["root"] / "instance-recency.json"
    previous_recency = recency_path.read_bytes() if recency_path.exists() else None
    old = active(f)["label"]
    f["present"]("instances", "zh")
    record_path = f["root"] / "connection.json"
    original_record = record_path.read_bytes()
    if failure == "connection_record_failure":
        record_path.unlink()
        record_path.mkdir()
    else:
        f["send"](action=failure)
        f["wait"]("control_ready")
    dispatch(f, {"type": "select_instance", "instance_id": "other"})
    eventually(f, lambda state: state["state"]["enrollment"]["error_code"] == code)
    eventually(f, lambda _: owned_error_ready(f))
    status = active(f)
    assert "view=sign-out" in status["url"] and "locale=zh" in status["url"], status
    assert all(view["label"] != old for view in f["state"]()["views"])
    assert (recency_path.read_bytes() if recency_path.exists() else None) == previous_recency
    if failure == "connection_record_failure":
        assert record_path.is_dir()
        assert f["request"]({"type": "refresh_instances"})["error"]["code"] == code
        # Only the test-owned failed destination is repaired; native retry must
        # still complete the outstanding cleanup through its original owner.
        record_path.rmdir()
        record_path.write_bytes(original_record)
    else:
        # A switch that failed lands on this computer and forgets nothing: the
        # instance that was open before it is still what the next launch opens.
        remembered = "remote" if failure == "retire_failure" else "local"
        assert json.loads(record_path.read_text())["last_committed"]["kind"] == remembered
    assert f["state"]()["state"]["connection"]["committed"]["kind"] == "local"
    deadline = time.monotonic() + 5
    while not f["js"]("return Boolean(document.querySelector('[role=alert]')?.textContent.trim());", reads=True):
        assert time.monotonic() < deadline
    assert "result" not in f["request"]({"type": "get_state"})
    dispatch(f, {"type": "sign_out"})
    eventually(f, lambda state: state["credential_count"] == 0 and len(state["views"]) == 1
               and not state["views"][0]["label"].startswith("main-account-"))
    eventually(f, lambda _: (active(f)["url"] or "").startswith("http://127.0.0.1"))
    assert f["state"]()["instance_stores"] == 0
    assert json.loads(record_path.read_text())["last_committed"]["kind"] == "local"


@pytest.mark.parametrize("method", ["password", "otp", "totp", "retry"])
def test_native_auth_completion_returns_retained_document_only_after_paired_success(account_native, method):
    """A5: initiating auth owner, rather than a late UI reply, returns the retained page."""
    f = account_native
    f["send"](action="escape")
    assert f["wait"]("escaped")["ok"]
    label = active(f)["label"]
    marker = f["js"]("window.authReturnMarker=crypto.randomUUID();return window.authReturnMarker;")
    f["present"]()
    f["policy"]["paired"] = method != "retry"
    if method == "otp":
        assert f["request"]({"type": "request_otp", "email": "user@example.test"})["ok"]
        action = {"type": "verify_otp", "code": "123456"}
    elif method == "totp":
        f["policy"]["factor"] = True
        assert password(f)["state"]["account"]["status"] == "second_factor_required"
        action = {"type": "verify_second_factor", "method": "totp", "code": "123456"}
    elif method == "retry":
        assert password(f)["ok"]
        assert "view=account" in active(f)["url"]
        # get_state/refresh of an already signed-in account never auto-return.
        assert f["request"]({"type": "get_state"})["ok"]
        assert f["request"]({"type": "refresh_instances"})["ok"]
        assert "view=account" in active(f)["url"]
        f["policy"]["paired"] = True
        action = {"type": "retry_enrollment"}
    else:
        action = {"type": "sign_in_password", "email": "user@example.test", "password": "synthetic-password"}
    dispatch(f, action)
    state = eventually(f, lambda state: len(state["views"]) == 1 and state["views"][0]["label"] == label)
    assert state["state"]["account"]["status"] == "signed_in"
    assert state["state"]["enrollment"]["status"] == "paired_this_account"
    assert f["js"]("return window.authReturnMarker;") == marker
    assert state["credential_count"] == 1
    assert not (f["root"] / "instance-recency.json").exists()


def test_recovery_material_stays_in_owned_receiver_until_ack_and_late_full_event_dies_on_reload(account_native):
    """A5/A4: recovery direct result survives; full state cannot cross actual document reload."""
    f = account_native
    f["policy"].update({"paired": True, "factor": True, "gate": "enroll"})
    assert password(f)["state"]["account"]["gate"] == "enroll"
    assert f["request"]({"type": "begin_totp_enrollment"})["result"]["type"] == "totp_enrollment"
    reply = f["request"]({"type": "finish_totp_enrollment", "code": "123456"})
    assert reply["result"]["recoveryCodes"] == ["fixture-recovery"], reply
    assert reply["state"]["enrollment"]["status"] == "paired_this_account"
    assert "view=account" in active(f)["url"]
    f["send"](action="hold_account_event")
    f["wait"]("account_event_held")
    f["send"](action="eval", script="location.reload();")
    f["wait"]("loaded", lambda event: "view=account" in event["url"])
    f["js"]("window.lateFullEvents=[];window.addEventListener('avibe:desktop-client-state',e=>window.lateFullEvents.push(e.detail));return true;")
    f["send"](action="release_account_event")
    f["wait"]("account_event_released")
    assert f["js"]("return window.lateFullEvents;") == []
    assert f["request"]({"type": "get_state"})["error"] == "untrusted_desktop_caller"


def test_failed_candidate_navigation_retains_source_and_later_local_rebind_keeps_committed_remote(account_native):
    """A5: a real rejected navigation is preterminal; a local rebind cannot displace remote."""
    f = account_native
    f["identity"]["instances"] = [catalog_entry()]
    assert password(f)["ok"]
    f["send"](action="escape")
    assert f["wait"]("escaped")["ok"]
    label = active(f)["label"]
    marker = f["js"]("window.navigationMarker=crypto.randomUUID();return window.navigationMarker;")
    f["present"]("instances")
    f["policy"]["document_redirect"] = True
    dispatch(f, {"type": "select_instance", "instance_id": "studio"})
    f["wait"]("reply", lambda event: event["error"] == "instance_navigation_timeout", timeout=36)
    assert any(view["label"] == label for view in f["state"]()["views"])
    assert not (f["root"] / "instance-recency.json").exists()
    dispatch(f, {"type": "cancel"})
    eventually(f, lambda _: active(f)["label"] == label)
    assert f["js"]("return window.navigationMarker;") == marker
    f["policy"]["document_redirect"] = False
    f["present"]("instances")
    dispatch(f, {"type": "select_instance", "instance_id": "studio"})
    eventually(f, lambda state: state["state"]["connection"]["committed"]["kind"] == "remote")
    remote = active(f)["label"]
    remote_marker = f["js"]("window.remoteMarker=crypto.randomUUID();return window.remoteMarker;")
    for command in ["runtime_offline", "runtime_rebind"]:
        f["send"](action=command)
        f["wait"](command)
    assert active(f)["label"] == remote
    assert f["js"]("return window.remoteMarker;") == remote_marker
    assert json.loads((f["root"] / "instance-recency.json").read_text())["accounts"]["synthetic-account"] == ["studio"]


@pytest.mark.parametrize("account_native", [{"shell": True}], indirect=True)
def test_physical_main_focus_close_resize_updates_and_owned_guide_keep_roles(account_native):
    """A5: actual production main callbacks consume the retained and account child roles."""
    f = account_native
    assert password(f)["ok"]
    f["send"](action="escape")
    assert f["wait"]("escaped")["ok"]
    original = active(f)["label"]
    f["present"]("instances")
    account = active(f)["label"]
    for operation in ["hide", "focus", "close", "focus"]:
        f["send"](action="shell_control", operation=operation)
        f["wait"]("shell_control")
        expected = operation == "focus"
        eventually(f, lambda state: state["visible"] == expected)
        assert active(f)["label"] == account
    for width, height in [(1200, 800), (880, 600)]:
        f["send"](action="shell_control", operation="resize", width=width, height=height)
        f["wait"]("shell_control")
        deadline = time.monotonic() + 5
        while True:
            f["send"](action="shell_control", operation="geometry")
            geometry = f["wait"]("geometry")
            if all(view["size"] == {"width": width * geometry["scale"], "height": height * geometry["scale"]}
                   for view in geometry["views"]):
                break
            assert time.monotonic() < deadline, geometry
        assert geometry["size"] == [width, height]
        assert [button["x"] for button in geometry["buttons"]] == [12, 35, 58]
        assert all(button["top"] == 7 and button["height"] == 14 for button in geometry["buttons"])
        assert {view["physical"] for view in geometry["views"]} == {"main"}
    # The actual UI guide reuses the same admitted document and external-open handler.
    eventually(f, lambda _: f["js"]("return [...document.querySelectorAll('button')].some(b=>b.textContent.includes('Add instance'));"))
    assert f["js"]("""
        const add=[...document.querySelectorAll('button')].find(b=>b.textContent.includes('Add instance'));
        if (!add) return {missing:document.body.innerText}; add.click(); return true;
    """) is True
    eventually(f, lambda _: f["js"]("return Boolean(document.querySelector('a[href=\"https://docs.avibe.bot/get-started/install\"]'));"))
    f["send"](action="eval", script="document.querySelector('a[href=\"https://docs.avibe.bot/get-started/install\"]').click();")
    assert f["wait"]("external_browser_request")["url"] == "https://docs.avibe.bot/get-started/install"
    assert active(f)["label"] == account
    f["send"](action="shell_control", operation="updates")
    f["wait"]("loaded", lambda event: "view=updates" in event["url"])
    assert f["request"]({"type": "get_state"})["ok"]
    dispatch(f, {"type": "cancel"})
    eventually(f, lambda _: active(f)["label"] == original)


@pytest.mark.parametrize("account_native", [{"shell": True}], indirect=True)
def test_actual_main_destruction_retires_document_and_pending_auth_authority(account_native):
    f = account_native
    f["send"](action="hold", path="/auth/v1/token")
    f["wait"]("control_ready")
    dispatch(f, {"type": "sign_in_password", "email": "user@example.test", "password": "synthetic-password"})
    f["wait"]("http_held")
    f["send"](action="shell_control", operation="destroy")
    f["wait"]("shell_control")
    eventually(f, lambda state: state["views"] == [])
    f["send"](action="release")
    f["wait"]("reply", lambda event: event["error"] == "untrusted_desktop_caller")
    state = f["state"]()
    assert state["credential_count"] == 0 and state["state"]["account"]["status"] == "signed_out"
    assert state["views"] == []
    assert not any(call[1] == "/api/desktop/session" for call in f["calls"])


def test_successful_reenrollment_returns_same_remote_without_reordering_recency(account_native):
    f = account_native
    f["identity"]["instances"] = [catalog_entry()]
    assert password(f)["ok"]
    dispatch(f, {"type": "select_instance", "instance_id": "studio"})
    eventually(f, lambda state: state["state"]["connection"]["committed"]["kind"] == "remote")
    label = active(f)["label"]
    marker = f["js"]("window.remoteAuthMarker=crypto.randomUUID();return window.remoteAuthMarker;")
    recency = (f["root"] / "instance-recency.json").read_bytes()
    f["present"]()
    f["policy"]["paired"] = True
    dispatch(f, {"type": "retry_enrollment"})
    eventually(f, lambda state: len(state["views"]) == 1 and active(f)["label"] == label)
    assert f["js"]("return window.remoteAuthMarker;") == marker
    assert (f["root"] / "instance-recency.json").read_bytes() == recency


@pytest.mark.parametrize("write_failure", [False, True])
def test_final_account_ui_recovery_ack_obeys_native_persistence_result(account_native, write_failure):
    """Actual final UI buttons consume native recovery material and its persistence error."""
    f = account_native
    f["send"](action="escape")
    assert f["wait"]("escaped")["ok"]
    label = active(f)["label"]
    f["present"]()
    f["policy"].update({"paired": True, "factor": True, "gate": "enroll"})
    assert password(f)["state"]["account"]["gate"] == "enroll"
    eventually(f, lambda _: f["js"]("return [...document.querySelectorAll('button')].some(b=>b.textContent==='Add authenticator');"))
    f["js"]("[...document.querySelectorAll('button')].find(b=>b.textContent==='Add authenticator').click();return true;")
    eventually(f, lambda _: f["js"]("return Boolean(document.querySelector('#factor-code'));"))
    if write_failure:
        f["send"](action="credential_write_failure")
        f["wait"]("control_ready")
    f["js"]("""
        const input=document.querySelector('#factor-code');
        Object.getOwnPropertyDescriptor(HTMLInputElement.prototype,'value').set.call(input,'123456');
        input.dispatchEvent(new Event('input',{bubbles:true}));return true;
    """)
    eventually(f, lambda _: f["js"]("return !document.querySelector('#factor-code').form.querySelector('button').disabled;"))
    f["js"]("document.querySelector('#factor-code').form.requestSubmit();return true;")
    eventually(f, lambda _: f["js"]("return document.body.innerText.includes('fixture-recovery');"))
    assert "view=account" in active(f)["url"]
    before = f["state"]()["state"]
    assert before["enrollment"]["status"] == "paired_this_account"
    assert before["enrollment"]["error_code"] == ("credentials_unavailable" if write_failure else None)
    f["send"](action="eval", script="[...document.querySelectorAll('button')].find(b=>b.textContent==='I have saved these codes').click();")
    if write_failure:
        eventually(f, lambda _: f["js"]("return !document.body.innerText.includes('fixture-recovery');"))
        assert "view=account" in active(f)["url"]
        assert f["state"]()["state"]["generation"] == before["generation"]
        assert f["state"]()["credential_count"] == 0
    else:
        eventually(f, lambda state: len(state["views"]) == 1 and active(f)["label"] == label)
        assert f["state"]()["credential_count"] == 1


def recovery_page(f, *, hold_finish=False, submit=True):
    """Produce material through the actual AccountApp submit/result owner."""
    f["policy"].update({"paired": True, "factor": True, "gate": "enroll"})
    if f["state"]()["state"]["account"]["status"] == "signed_in":
        # A retained remote connection can encounter a newly required factor
        # on the actual discovery endpoint, without signing out that Runtime.
        f["policy"]["mobile_factor"] = True
        reply = f["request"]({"type": "refresh_instances"})
    else:
        reply = password(f)
    assert reply["state"]["account"]["gate"] == "enroll"
    eventually(f, lambda _: f["js"]("return [...document.querySelectorAll('button')].some(b=>b.textContent==='Add authenticator');"))
    f["js"]("[...document.querySelectorAll('button')].find(b=>b.textContent==='Add authenticator').click();return true;")
    eventually(f, lambda _: f["js"]("return Boolean(document.querySelector('#factor-code'));"))
    # The saved-codes action stays in Account on this real persistence failure,
    # letting a fresh ordinary request exercise the same native guard afterward.
    f["send"](action="credential_write_failure")
    f["wait"]("control_ready")
    if hold_finish:
        f["send"](action="hold", path="/api/two-factor/totp")
        f["wait"]("control_ready")
    f["js"]("""
        const input=document.querySelector('#factor-code');
        Object.getOwnPropertyDescriptor(HTMLInputElement.prototype,'value').set.call(input,'123456');
        input.dispatchEvent(new Event('input',{bubbles:true}));return true;
    """)
    eventually(f, lambda _: f["js"]("return !document.querySelector('#factor-code').form.querySelector('button').disabled;"))
    if not submit:
        return
    f["send"](action="eval", script="document.querySelector('#factor-code').form.requestSubmit();")
    if hold_finish:
        f["wait"]("http_held", lambda event: event["path"] == "/api/two-factor/totp")
    else:
        eventually(f, lambda _: f["js"]("return document.body.innerText.includes('fixture-recovery');"))


def presentation_snapshot(f):
    f["send"](action="presentation_snapshot")
    return f["wait"]("presentation_snapshot")


def foreground_snapshot(f, label):
    """Await positive OS activation, which can follow the guard eval callback."""
    deadline = time.monotonic() + 5
    while True:
        current = presentation_snapshot(f)
        assert current["label"] == label, current
        if (current["visible"] and not current["minimized"] and current["focused"]
                and current["native"]["visible"] and current["native"]["key"]
                and current["native"]["application_active"]):
            return current
        assert time.monotonic() < deadline, current
        time.sleep(.02)


def link_destination(f, path):
    # A fixture-result navigation used for eval would interrupt an in-flight
    # document navigation. Wait for the real Finished event before evaluating.
    eventually(f, lambda _: any(
        event.get("event") == "loaded" and urlsplit(event["url"]).path == path
        for event in f["history"]))
    assert f["js"]("return location.pathname;") == path


def ordinary_presentation(f, entry):
    if entry.startswith("menu:"):
        f["send"](action="menu", view=entry.split(":", 1)[1])
    elif entry == "updater":
        f["send"](action="shell_control", operation="updates")
    elif entry.startswith("url:"):
        f["send"](action="eval", script="location=" + json.dumps("avibe://desktop/" + entry.split(":", 1)[1]))
    else:
        assert entry.startswith("avibe://")
        f["send"](action="native_link", url=entry)


def presentation_outcome(f, start, label):
    """Observe actual native dispatch or replacement, not a quiet time window."""
    deadline = time.monotonic() + 15
    while True:
        snapshot = presentation_snapshot(f)
        callbacks = [event for event in f["history"][start:] if event.get("event") == "guard_result"]
        if callbacks:
            # The callback can arrive after the snapshot command. Read its
            # completed queue state instead of returning that earlier sample.
            return presentation_snapshot(f), callbacks
        if snapshot["label"] != label:
            return snapshot, callbacks
        assert time.monotonic() < deadline, snapshot


@pytest.mark.parametrize("account_native", [{"shell": True}], indirect=True)
@pytest.mark.parametrize("entry,visibility", [
    ("menu:account", "visible"), ("menu:instances", "hide"), ("menu:sign-out", "minimize"),
    ("updater", "hide"), ("menu:account", "background"),
    ("url:account", "visible"), ("url:instances", "visible"),
    ("url:setup-complete", "visible"), ("url:sign-out", "visible"), ("url:updates", "visible"),
    ("avibe://settings", "hide"), ("avibe://settings/shortcuts", "minimize"),
])
def test_recovery_presentation_preserves_receiver_and_foregrounds_then_requires_fresh_request(account_native, entry, visibility):
    """AUTH-SETUP-171/176/177: native presentation cannot acknowledge recovery."""
    f = account_native
    f["send"](action="shell_control", operation="focus")
    f["wait"]("shell_control", lambda event: event["operation"] == "focus")
    recovery_page(f)
    original = presentation_snapshot(f)
    document = f["js"]("window.recoveryMarker=crypto.randomUUID();return [window.__AVIBE_DESKTOP_DOCUMENT__,window.recoveryMarker];")
    before = f["state"]()
    if f["foreground"] and visibility != "visible":
        f["send"](action="shell_control", operation=visibility)
        f["wait"]("shell_control", lambda event: event["operation"] == visibility)
        eventually(f, lambda _: (
            not presentation_snapshot(f)["visible"] if visibility == "hide"
            else not presentation_snapshot(f)["native"]["application_active"] if visibility == "background"
            else presentation_snapshot(f)["minimized"]))
    start = len(f["history"])
    ordinary_presentation(f, entry)
    current, callbacks = presentation_outcome(f, start, original["label"])
    assert current["label"] == original["label"], (entry, original, current)
    assert callbacks and callbacks[-1]["result"] == '"protected_refused"', callbacks
    assert current["document"] == original["document"] and current["owner"] == original["owner"], current
    assert current["pending"] is None and not current["logout"], current
    assert f["js"]("return [window.__AVIBE_DESKTOP_DOCUMENT__,window.recoveryMarker];") == document
    assert f["js"]("return document.body.innerText.includes('fixture-recovery');")
    assert f["state"]()["state"]["generation"] == before["state"]["generation"]
    assert not [call for call in f["calls"] if call[0] == "DELETE"]
    assert f["state"]()["erase_calls"] == before["erase_calls"]
    if f["foreground"]:
        current = foreground_snapshot(f, original["label"])
        (f["root"] / "recovery-foreground.json").write_text(json.dumps(current, indent=2))
    else:
        assert not current["focused"] and not current["native"]["application_active"], current
    f["js"]("[...document.querySelectorAll('button')].find(b=>b.textContent==='I have saved these codes').click();return true;")
    eventually(f, lambda _: f["js"]("return !document.body.innerText.includes('fixture-recovery');"))
    # Explicit real lifecycle/Finished delivery must not replay the refused intent.
    f["send"](action="shell_control", operation="finished")
    f["wait"]("shell_control", lambda event: event["operation"] == "finished")
    unchanged = presentation_snapshot(f)
    assert unchanged["label"] == original["label"] and unchanged["owner"] == original["owner"], unchanged
    assert unchanged["pending"] is None and not unchanged["logout"], unchanged
    if entry in ("menu:sign-out", "url:sign-out"):
        f["policy"]["hold_revocation"] = True
    ordinary_presentation(f, entry)
    eventually(f, lambda _: presentation_snapshot(f)["label"] != original["label"])
    if entry.startswith("avibe://"):
        link_destination(f, "/settings/shortcuts" if entry.endswith("/shortcuts") else "/settings/general")
    elif entry in ("menu:sign-out", "url:sign-out"):
        # This is the full automatic AccountApp receipt consumer, without the
        # separate native receipt-observation hold used by the A4 owner tests.
        settled = eventually(f, lambda state: state["state"]["account"]["status"] == "signed_out"
                             and len(state["views"]) == 1
                             and not state["views"][0]["label"].startswith("main-account-"))
        assert settled["credential_count"] == 0 and settled["erase_calls"] > before["erase_calls"]
        assert settled["state"]["generation"] > before["state"]["generation"]
        # Local completion is observable while the server response is held.
        # Then await the real request event, without imposing arrival order.
        assert not f["revocation_release"].is_set()
        assert f["revocation_received"].wait(timeout=5), "no actual revocation request"
        assert sum(call[0] == "DELETE" and call[1] == "/api/mobile/session" for call in f["calls"]) == 1
        f["revocation_release"].set()
    else:
        destination = "updates" if entry == "updater" else entry.split(":", 1)[1]
        eventually(f, lambda _: f["js"]("return location.search;").startswith("?view=" + destination))


@pytest.mark.parametrize("account_native", [{"shell": True}], indirect=True)
def test_recovery_presentation_during_actual_finalize_preserves_late_material(account_native):
    f = account_native
    recovery_page(f, hold_finish=True)
    before = presentation_snapshot(f)
    start = len(f["history"])
    ordinary_presentation(f, "menu:instances")
    current, callbacks = presentation_outcome(f, start, before["label"])
    assert current["label"] == before["label"], current
    assert callbacks[-1]["result"] == '"protected_refused"'
    assert current["owner"] == before["owner"] and not current["logout"]
    f["send"](action="release")
    eventually(f, lambda _: f["js"]("return document.body.innerText.includes('fixture-recovery');"))
    assert presentation_snapshot(f)["label"] == before["label"]


@pytest.mark.parametrize("account_native", [{"shell": True}], indirect=True)
def test_recovery_presentation_approved_before_finalize_cannot_discard_new_material(account_native):
    f = account_native
    recovery_page(f, submit=False)
    before = presentation_snapshot(f)
    f["send"](action="hold_presentation")
    f["wait"]("control_ready")
    ordinary_presentation(f, "menu:instances")
    held = f["wait"]("presentation_held")
    f["send"](action="eval", script="document.querySelector('#factor-code').form.requestSubmit();")
    eventually(f, lambda _: f["js"]("return document.body.innerText.includes('fixture-recovery');"))
    f["send"](action="release_presentation")
    result = f["wait"]("presentation_finished", lambda event: event["id"] == held["id"])
    assert not result["ok"] and result["error"] == "stale_generation", result
    after = presentation_snapshot(f)
    assert after["label"] == before["label"] and after["document"] == before["document"], after
    assert after["owner"] == before["owner"] and not after["logout"]
    assert f["js"]("return document.body.innerText.includes('fixture-recovery');")


@pytest.mark.parametrize("account_native", [{"shell": True}], indirect=True)
def test_recovery_presentation_same_url_delivery_retires_only_old_approval(account_native):
    f = account_native
    recovery_page(f)
    before = presentation_snapshot(f)
    # Observation only; the actual AccountApp listener decides and consumes.
    f["js"]("window.addEventListener('avibe:desktop-present',e=>window.observedPresentation=e.detail);return true;")
    tokens = []
    for _ in range(2):
        start = len(f["history"])
        ordinary_presentation(f, "avibe://settings")
        current, callbacks = presentation_outcome(f, start, before["label"])
        assert current["label"] == before["label"] and callbacks[-1]["result"] == '"protected_refused"'
        tokens.append(f["js"]("return window.observedPresentation.presentationToken;"))
    assert tokens[0] != tokens[1]
    f["send"](action="eval", script="location=" + json.dumps("avibe://desktop/account?native_request=" + tokens[0]))
    assert f["js"]("return document.body.innerText.includes('fixture-recovery');")
    assert presentation_snapshot(f)["owner"] == before["owner"]
    assert presentation_snapshot(f)["approval"] is None
    f["js"]("[...document.querySelectorAll('button')].find(b=>b.textContent==='I have saved these codes').click();return true;")
    eventually(f, lambda _: f["js"]("return !document.body.innerText.includes('fixture-recovery');"))
    f["send"](action="shell_control", operation="finished")
    f["wait"]("shell_control", lambda event: event["operation"] == "finished")
    assert presentation_snapshot(f)["label"] == before["label"]
    ordinary_presentation(f, "avibe://settings")
    eventually(f, lambda _: presentation_snapshot(f)["label"] != before["label"])
    link_destination(f, "/settings/general")


def account_return_action(f, route):
    if route == "escape":
        script = "window.dispatchEvent(new KeyboardEvent('keydown',{key:'Escape',bubbles:true}));"
    elif route == "selected-local":
        script = """document.querySelector('[data-instance-id="local"] button').click();"""
    else:
        script = "[...document.querySelectorAll('button')].find(b=>b.textContent==='Back to Workbench').click();"
    f["send"](action="eval", script=script)
    return f["wait"]("reply", lambda event: event.get("action") == "cancel")


def local_lifecycle(f, operation, origin=None):
    f["send"](action=operation, **({"origin": origin} if origin else {}))
    f["wait"](operation)
    if operation == "runtime_offline":
        navigation = f["wait"]("navigation", lambda event: event["origin"] == "null" and event["path"] == "/")
        assert navigation["allowed"], navigation
    finished = f["wait"]("replacement_finished")
    assert finished["ok"], finished
    return presentation_snapshot(f)


@pytest.mark.parametrize("account_native", [{"shell": True, "lifecycle": True}], indirect=True)
@pytest.mark.parametrize("transition", ["rebind", "offline", "offline-online"])
@pytest.mark.parametrize("route", ["back", "escape", "selected-local"])
def test_retained_local_lifecycle_returns_through_actual_account_action(account_native, transition, route):
    """AUTH-SETUP-176: trusted local publication keeps the retained account return live."""
    f = account_native
    assert password(f)["ok"]
    f["send"](action="escape")
    assert f["wait"]("escaped")["ok"]
    original = active(f)
    f["present"]("instances" if route == "selected-local" else "account")
    eventually(f, lambda _: f["js"]("""return Boolean(document.querySelector('[data-instance-id="local"] button'));"""
                                   if route == "selected-local" else "return [...document.querySelectorAll('button')].some(b=>b.textContent==='Back to Workbench');"))
    account = presentation_snapshot(f)
    if transition.startswith("offline"):
        published = local_lifecycle(f, "runtime_offline")
    if transition != "offline":
        published = local_lifecycle(f, "runtime_rebind", f["alternate_origin"])
    assert published["label"] == account["label"] and published["document"] == account["document"]
    assert published["runtime"]["label"] != original["label"]
    reply = account_return_action(f, route)
    # Successful return retires its invoking document. The command's final
    # receiver fence must withhold its reply, rather than revive old authority.
    assert reply["error"] == "untrusted_desktop_caller", {"reply": reply, "published": published}
    settled = eventually(f, lambda state: len(state["views"]) == 1 and not active(f)["label"].startswith("main-account-"))
    assert settled["state"]["connection"]["committed"]["kind"] == "local"
    destination = active(f)["url"]
    assert destination == ("tauri://localhost/" if transition == "offline" else f["alternate_origin"] + "/")
    if transition != "offline":
        assert active(f)["label"] == published["runtime"]["label"]


@pytest.mark.parametrize("account_native", [{"shell": True, "settings": True}], indirect=True)
def test_retained_notifications_page_replays_native_preference_on_reveal(account_native):
    """Actual SettingsNotificationsPage and native preference owner retain one document."""
    f = account_native
    f["send"](action="escape")
    assert f["wait"]("escaped")["ok"]
    original = active(f)["label"]
    # Mount the actual settings consumer after the local Runtime is admitted,
    # as ordinary Settings navigation does; startup candidates have no authority.
    f["send"](action="eval", script="location='/settings/notifications';")
    f["wait"]("loaded", lambda event: event["url"].endswith("/settings/notifications"))
    selector = '[role="switch"][aria-label="Desktop app notifications"]'
    read_switch = "return document.querySelector(" + json.dumps(selector) + ")?.getAttribute('aria-checked');"
    eventually(f, lambda _: f["js"](read_switch) == "true")
    marker = f["js"]("window.notificationMarker=crypto.randomUUID();history.pushState({fixture:true},'', '/settings/notifications#retained');document.querySelector('#retained-draft').value='unsent fixture draft';return [window.notificationMarker,location.href,history.length];")
    f["js"]("window.preferenceEvents=[];window.miniEvents=[];window.addEventListener('avibe:desktop-notifications',e=>window.preferenceEvents.push(e.detail));window.addEventListener('avibe:desktop-pet-settings',e=>window.miniEvents.push(e.detail));return true;")
    f["present"]("account")
    account = active(f)["label"]
    f["send"](action="shell_control", operation="toggle_notifications")
    f["wait"]("shell_control", lambda event: event["operation"] == "toggle_notifications")
    f["send"](action="shell_status")
    assert f["wait"]("shell_status")["notifications_enabled"] is False
    # Both hidden retained Runtime and active Account remain denied command authority.
    for label in [original, account]:
        denied = f["js"]("return window.__TAURI_INTERNALS__.invoke('desktop_notifications_set_enabled',{enabled:true}).then(()=>false,()=>true);", label)
        assert denied
    assert f["js"]("return window.preferenceEvents;", original) == []
    reveal_start = len(f["history"])
    reply = account_return_action(f, "back")
    assert reply["error"] == "untrusted_desktop_caller"
    eventually(f, lambda _: active(f)["label"] == original)
    # This is a real producer completion (the Mini sibling's reveal callback),
    # followed by the actual retained React switch; no absence sleep is used.
    eventually(f, lambda _: any(event.get("event") == "mini_settings_dispatched" and event["label"] == original
                               for event in f["history"][reveal_start:]))
    assert f["js"](read_switch) == "false"
    assert f["js"]("return [window.notificationMarker,location.href,history.length];") == marker
    assert f["js"]("return document.querySelector('#retained-draft').value;") == "unsent fixture draft"
    assert f["js"]("return window.miniEvents.length;") > 0
    start = len(f["history"])
    f["send"](action="eval", script="document.querySelector(" + json.dumps(selector) + ").click();")
    assert f["wait"]("notification_preference_saved")["enabled"] is True
    eventually(f, lambda _: f["js"](read_switch) == "true")
    saved = [event for event in f["history"][start:] if event.get("event") == "notification_preference_saved"]
    assert len(saved) == 1, saved
    dispatched = [event["label"] for event in f["history"] if event.get("event") == "notification_preference_dispatched"]
    assert set(dispatched) == {original}, dispatched


@pytest.mark.parametrize("account_native", [{"shell": True, "lifecycle": True}], indirect=True)
@pytest.mark.parametrize("navigation_order", ["before-replacement", "candidate-held"])
def test_retained_local_replacement_cannot_reauthorize_a_navigated_return_receipt(account_native, navigation_order):
    """A trusted rebind cannot heal an account receipt invalidated by arbitrary navigation."""
    f = account_native
    f["send"](action="escape")
    assert f["wait"]("escaped")["ok"]
    runtime = active(f)["label"]
    f["present"]("account")
    before = presentation_snapshot(f)
    if navigation_order == "candidate-held":
        f["policy"]["hold_local_document"] = True
        f["send"](action="runtime_rebind", origin=f["alternate_origin"])
        f["wait"]("runtime_rebind")
        assert f["local_document_entered"].wait(10)
    # The new validated local origin is allowed by the real production policy
    # even while its separate candidate is waiting for its document.
    origin = f["alternate_origin"] if navigation_order == "candidate-held" else f["local_origin"]
    f["send"](action="eval", label=runtime, script="location=" + json.dumps(origin + "/settings/general") + ";")
    f["wait"]("loaded", lambda event: event["url"].endswith("/settings/general"))
    navigated = presentation_snapshot(f)
    assert navigated["runtime"]["document"] != before["runtime"]["document"]
    assert navigated["returning"] == before["returning"]
    if navigation_order == "candidate-held":
        f["policy"]["hold_local_document"] = False
        f["local_document_release"].set()
        assert f["wait"]("replacement_finished")["ok"]
        replaced = presentation_snapshot(f)
    else:
        replaced = local_lifecycle(f, "runtime_rebind", f["alternate_origin"])
    assert replaced["runtime"]["label"] != runtime
    reply = account_return_action(f, "back")
    assert {"returning": replaced["returning"], "error": reply["error"], "active": active(f)["label"]} == {
        "returning": before["returning"], "error": "instance_session_missing", "active": before["label"],
    }


@pytest.mark.parametrize("account_native", [{"shell": True, "lifecycle": True}], indirect=True)
def test_retained_local_replacement_new_owner_retires_only_the_held_candidate(account_native):
    """Cancel defeats an in-flight lifecycle load; its late page cannot become a return receipt."""
    f = account_native
    f["send"](action="escape")
    assert f["wait"]("escaped")["ok"]
    original = active(f)["label"]
    marker = f["js"]("window.retainedMarker=crypto.randomUUID();return window.retainedMarker;")
    f["present"]("account")
    account = presentation_snapshot(f)
    f["policy"]["hold_local_document"] = True
    start = len(f["history"])
    f["send"](action="runtime_rebind", origin=f["alternate_origin"])
    f["wait"]("runtime_rebind")
    assert f["local_document_entered"].wait(10)
    held = presentation_snapshot(f)
    assert held["runtime"]["label"] == original and held["returning"] == account["returning"]
    candidate = next(view["label"] for view in f["state"]()["views"]
                     if view["label"] not in [original, account["label"]])
    f["send"](action="eval", script="[...document.querySelectorAll('button')].find(b=>b.textContent==='Back to Workbench').click();")
    eventually(f, lambda _: presentation_snapshot(f)["owner"] != account["owner"])
    f["policy"]["hold_local_document"] = False
    f["local_document_release"].set()
    eventually(f, lambda _: any(event.get("event") == "replacement_finished" and event["owner"] == account["owner"]
                               for event in f["history"][start:]))
    stale = next(event for event in f["history"][start:] if event.get("event") == "replacement_finished"
                 and event["owner"] == account["owner"])
    assert not stale["ok"], stale
    # The new owner's destination follows the current rebind. The old candidate
    # must be retired; it cannot publish itself or lend its label to Cancel.
    settled = eventually(f, lambda state: len(state["views"]) == 1 and active(f)["label"] != account["label"])
    assert candidate not in [view["label"] for view in settled["views"]]
    assert active(f)["url"] == f["alternate_origin"] + "/"
    assert active(f)["label"] != original
    assert f["js"]("return window.retainedMarker ?? null;") is None
    assert marker
    dispatched = [event["label"] for event in f["history"][start:]
                  if event.get("event") in ["notification_preference_dispatched", "mini_settings_dispatched"]]
    assert candidate not in dispatched and account["label"] not in dispatched and original not in dispatched


@pytest.mark.parametrize("account_native", [{"shell": True, "lifecycle": True}], indirect=True)
def test_retained_remote_document_ignores_local_rebind_and_preference_replay(account_native):
    """Local lifecycle changes do not retarget a committed remote return receipt."""
    f = account_native
    f["identity"]["instances"] = [catalog_entry()]
    assert password(f)["ok"]
    dispatch(f, {"type": "select_instance", "instance_id": "studio"})
    eventually(f, lambda state: state["state"]["connection"]["committed"]["kind"] == "remote")
    remote = active(f)["label"]
    marker = f["js"]("window.retainedMarker=crypto.randomUUID();history.pushState({},'', '/?remote=retained');return [window.retainedMarker,location.href,history.length];")
    f["present"]("account")
    account = presentation_snapshot(f)
    start = len(f["history"])
    for operation in ["runtime_offline", "runtime_rebind"]:
        f["send"](action=operation, **({"origin": f["alternate_origin"]} if operation == "runtime_rebind" else {}))
        f["wait"](operation)
        f["wait"]("local_rebound_remote_preserved")
        snapshot = presentation_snapshot(f)
        assert snapshot["runtime"] == account["runtime"]
        assert snapshot["returning"] == account["returning"]
    f["send"](action="shell_control", operation="toggle_notifications")
    f["wait"]("shell_control", lambda event: event["operation"] == "toggle_notifications")
    for label in [remote, account["label"]]:
        assert f["js"]("return window.__TAURI_INTERNALS__.invoke('desktop_notifications_state').then(()=>false,()=>true);", label)
    assert account_return_action(f, "back")["error"] == "untrusted_desktop_caller"
    eventually(f, lambda state: len(state["views"]) == 1 and active(f)["label"] == remote)
    assert f["js"]("return [window.retainedMarker,location.href,history.length];") == marker
    assert not [event for event in f["history"][start:] if event.get("event") in
                ["notification_preference_dispatched", "mini_settings_dispatched"]]


@pytest.mark.parametrize("account_native", [{"shell": True, "lifecycle": True}], indirect=True)
def test_retained_local_return_receipt_survives_lifecycle_retry_after_retirement(account_native):
    """A valid receipt survives a lifecycle-only retry after its old role is actually detached."""
    f = account_native
    f["send"](action="escape")
    assert f["wait"]("escaped")["ok"]
    original = active(f)["label"]
    f["present"]("account")
    account = presentation_snapshot(f)
    f["send"](action="hold_retired_runtime")
    f["wait"]("control_ready")
    f["send"](action="runtime_rebind", origin=f["alternate_origin"])
    f["wait"]("runtime_rebind")
    f["wait"]("runtime_retired_held")
    roles = [view["label"] for view in f["state"]()["views"]]
    assert original not in roles
    candidate = next(label for label in roles if label != account["label"])
    assert f["js"]("return window.__TAURI_INTERNALS__.invoke('desktop_notifications_set_enabled',{enabled:false}).then(()=>false,()=>true);", candidate)
    assert presentation_snapshot(f)["returning"] == account["returning"]
    f["send"](action="runtime_rebind", origin=f["local_origin"])
    f["wait"]("runtime_rebind")
    f["send"](action="release_retired_runtime")
    assert f["wait"]("replacement_finished")["ok"]
    published = presentation_snapshot(f)
    assert published["label"] == account["label"] and published["owner"] == account["owner"]
    assert published["returning"] == {key: published["runtime"][key] for key in ["label", "document"]}
    assert published["runtime"]["label"] != original
    assert account_return_action(f, "back")["error"] == "untrusted_desktop_caller"
    eventually(f, lambda state: len(state["views"]) == 1 and active(f)["label"] == published["runtime"]["label"])
    assert active(f)["url"] == f["local_origin"] + "/"


# W1 owns native admission, state delivery and stores here. The fixture body is
# deliberately a small receiver. The separate actual_ui case serves the exact
# UI lane build; both modes suppress physical presentation in this archive.
def w1_control(f, operation, **values):
    f["send"](action="app_control", operation=operation, **values)
    return f["wait"]("app_control_ready")


def w1_windows(f):
    f["send"](action="app_control", operation="snapshot")
    return f["wait"]("app_snapshot")["windows"]


def w1_launch(f, app="editor", params=None, label=None, new=False, request_id="launch-1", origin=None, title=None):
    request = {"appId": app, "source": "file-browser", "mode": "newWindow" if new else "activate",
               "newWindow": new, "origin": origin or f["js"]("return location.origin;", label),
               "requestId": request_id}
    if params is not None:
        request["params"] = params
    if title is not None:
        request["title"] = title
    if app == "showpage":
        request["sessionId"] = "fixture-session"
    return f["js"]("const request=" + json.dumps(request) + ";return await new Promise(resolve=>{"
                   "const receive=event=>{if(event.detail.requestId===request.requestId){"
                   "window.removeEventListener('avibe:app-launch-result',receive);resolve(event.detail);}};"
                   "window.addEventListener('avibe:app-launch-result',receive);"
                   "location='avibe-app://launch?request='+encodeURIComponent(JSON.stringify(request));});", label)


def w1_body(f, label):
    deadline = time.monotonic() + 10
    while not f["js"]("return Boolean(window.fixtureAppDocument);", label):
        assert time.monotonic() < deadline, "App body did not mount"
    return f["js"]("return {document:window.fixtureAppDocument,snapshot:window.__AVIBE_APP_LAUNCH__,"
                   "draft:document.querySelector('#app-draft').value,initial:window.fixtureInitialLaunch};", label)


def w1_dom(f, expression, label=None):
    deadline = time.monotonic() + 20
    while True:
        value = f["js"]("return Boolean(" + expression + ");", label, reads=True)
        assert not (isinstance(value, dict) and "error" in value), value
        if value is True:
            return value
        assert time.monotonic() < deadline, f["js"]("return document.body.innerText;", label)
        time.sleep(.02)


@pytest.mark.parametrize("account_native", [{"shell": True, "apps": True}], indirect=True)
def test_w1_six_targets_reuse_metadata_and_child_entries_preserve_buffers(account_native):
    f = account_native
    f["send"](action="escape")
    assert f["wait"]("escaped")["ok"]
    main = active(f)["label"]
    marker = f["js"]("window.w1Draft='unsent main';window.w1Id=crypto.randomUUID();return [window.w1Id,location.href];")
    for app, params in [("files", {"path": "/tmp/files"}), ("terminal", {"cwd": "/tmp/terminal"}),
                        ("editor", {"path": "/tmp/first", "mtime": None, "column": 0}),
                        ("showpage", {}), ("preview", {"path": "/tmp/image", "name": "image"}),
                        ("library", {"initialTab": "showpages"})]:
        assert w1_launch(f, app, params, request_id="first-" + app, title="first-" + app)["status"] == "opened"
        entry = next(window for window in w1_windows(f) if window["snapshot"]["appId"] == app)
        body = w1_body(f, entry["label"])
        assert body["initial"]["params"] == params
        assert body["snapshot"]["params"] == params
        assert entry["visible"] is False and entry["focused"] is False
    editor = next(window for window in w1_windows(f) if window["snapshot"]["appId"] == "editor")
    before = f["js"]("document.querySelector('#app-draft').value='unsaved editor';return window.fixtureAppDocument;", editor["label"])
    assert w1_launch(f, "editor", {"path": "/tmp/second"}, label=editor["label"], request_id="from-child",
                     title="second-editor")["status"] == "opened"
    after = w1_body(f, editor["label"])
    assert after["document"] == before and after["draft"] == "unsaved editor"
    assert after["snapshot"]["params"]["path"] == "/tmp/second"
    assert next(entry["title"] for entry in w1_windows(f) if entry["label"] == editor["label"]) == "second-editor"
    assert w1_launch(f, request_id="without-title")["status"] == "opened"
    assert next(entry["title"] for entry in w1_windows(f) if entry["label"] == editor["label"]) == "second-editor"
    assert len(w1_windows(f)) == 6
    assert w1_launch(f, "editor", new=True, request_id="duplicate")["status"] == "opened"
    assert len(w1_windows(f)) == 7
    assert w1_launch(f, "editor", new=True, request_id="duplicate")["status"] == "opened"
    assert len(w1_windows(f)) == 7, "same request must not create another explicit window"
    assert w1_launch(f, origin="https://foreign.example.test", request_id="foreign-origin")["status"] == "fallback"
    assert len(w1_windows(f)) == 7
    denied = f["js"]("return window.__TAURI_INTERNALS__.invoke('open_app_window',{request:{appId:'files',newWindow:false}}).then(()=>null,error=>String(error));", editor["label"])
    assert denied and "not found" not in denied.lower(), denied
    assert f["js"]("return window.__TAURI_INTERNALS__.invoke('open_app_window',{request:{appId:'files',newWindow:false}}).then(()=>true,error=>String(error));", main) is True
    assert f["js"]("return [window.w1Id,location.href];", main) == marker
    assert f["js"]("return window.w1Draft;", main) == "unsent main"
    f["send"](action="app_control", operation="cleanup")
    assert all(result == {"Ok": None} for _, result in f["wait"]("app_cleanup")["results"])
    assert w1_windows(f) == []


@pytest.mark.parametrize("account_native", [{"shell": True, "apps": True}], indirect=True)
def test_w1_remote_session_is_projected_to_disposable_app_and_direct_close_completes(account_native):
    f = account_native
    remote, marker = committed_remote(f)
    assert w1_launch(f, "terminal", {"cwd": "/tmp/remote"})["status"] == "opened"
    entry = w1_windows(f)[0]
    w1_body(f, entry["label"])
    assert Path(entry["directory"]).is_relative_to(f["root"])
    state = f["js"]("return await fetch('/fixture-app-state').then(response=>response.json());", entry["label"])
    assert state == {"remote_session": True, "account_cookie": False}
    f["send"](action="app_control", operation="cookies", label=entry["label"], url="https://studio.avibe.bot/")
    assert "__Host-vibe_remote_session" in f["wait"]("app_cookies")["names"]
    f["send"](action="eval", label=entry["label"], script="location='https://other.avibe.bot/apps/terminal';")
    refused = f["wait"]("app_navigation", lambda event: "other.avibe.bot" in event["url"])
    assert refused["allowed"] is False
    assert f["js"]("return location.origin;", entry["label"]) == "https://studio.avibe.bot"
    assert f["js"]("return [window.retainedMarker,location.href,history.length,document.querySelector('#retained-draft').value];", remote) == marker
    w1_control(f, "close", label=entry["label"])
    deadline = time.monotonic() + 15
    while w1_windows(f):
        assert time.monotonic() < deadline, "child store retirement did not complete"
    assert not Path(entry["directory"]).exists()
    assert f["state"]()["state"]["connection"]["committed"]["kind"] == "remote"
    assert w1_launch(f, request_id="parent-retirement")["status"] == "opened"
    replacement = w1_windows(f)[0]
    w1_body(f, replacement["label"])
    f["send"](action="escape")
    assert f["wait"]("escaped")["ok"]
    assert w1_windows(f) == []
    assert not Path(replacement["directory"]).exists()


@pytest.mark.parametrize("account_native", [{"shell": True, "apps": True}], indirect=True)
@pytest.mark.parametrize("outcome", ["again", "account", "waits", "late", "still", "window_stays_owed", "store_stays_owed"])
def test_an_ended_remote_sign_in_leaves_none_of_its_documents_on_screen(account_native, outcome):
    """AUTH-SETUP-176: the instance ended this app's sign-in (signed out from its
    list of devices, or run out). Its page asks for the sign-in page, as the real
    one does; the instance's own answer decides what follows, within ten seconds."""
    f = account_native
    remote, marker = committed_remote(f)
    assert w1_launch(f, "terminal", {"cwd": "/tmp/remote"})["status"] == "opened"
    w1_body(f, w1_windows(f)[0]["label"])
    typed = '{"text":"typed, \\"not\\" saved yet </script>"}'
    f["js"]("localStorage.setItem('avibe.session-draft.v1.kept'," + json.dumps(typed) + ");"
            "localStorage.setItem('avibe.other','this view only');return true;", remote)
    stored = lambda: f["js"]("return ['avibe.session-draft.v1.kept','avibe.other'].map(key=>localStorage.getItem(key));", reads=True)
    sign_ins = lambda: len([call for call in f["calls"] if call[1].startswith("/auth/login")])
    before = sign_ins()
    f["policy"].update({
        "again": {"sign_in_ended": True},
        "account": {"sign_in_ended": True, "account_ended": True},
        "waits": {"sign_in_ended": True, "new_device_waits": True},
        "late": {"unreachable": True},
        "still": {},
        "window_stays_owed": {"sign_in_ended": True},
        "store_stays_owed": {"sign_in_ended": True},
    }[outcome])
    if outcome == "store_stays_owed":
        f["send"](action="retire_failure")
        f["wait"]("control_ready")
    if outcome == "window_stays_owed":
        # What its windows still owe (a locked directory on Windows) keeps no ended document.
        w1_control(f, "fail", phase="destroy-app-windows")
    f["send"](action="eval", label=remote,
              script="location='/auth/login?next='+encodeURIComponent('/sessions/kept?tab=files');")

    if outcome in ("late", "still"):
        # Nobody answers, or the sign-in is good: nothing is left and nothing asked anew.
        time.sleep(4)
        assert active(f)["label"] == remote and len(w1_windows(f)) == 1 and sign_ins() == before
        assert f["js"]("return [window.retainedMarker,location.href,history.length,"
                       "document.querySelector('#retained-draft').value];", remote) == marker
        if outcome == "still":
            return
        f["policy"].update({"sign_in_ended": True, "unreachable": False})

    started = time.monotonic()
    gone = lambda state: all(view["label"] != remote for view in state["views"])
    eventually(f, gone, timeout=10)
    left = time.monotonic() - started
    if outcome == "window_stays_owed":
        assert all(window["retired"] and not window["visible"] for window in w1_windows(f))
    else:
        assert w1_windows(f) == [], "a window of the ended sign-in is still there"

    committed = lambda state: state["state"]["connection"]["committed"]["kind"]
    if outcome == "account":
        eventually(f, lambda state: state["state"]["account"]["status"] == "signed_out")
        eventually(f, lambda _: active(f)["allowed"] and "view=account" in (active(f)["url"] or ""))
        # The App's own sign-in, which names the ways to sign in.
        assert w1_dom(f, "[...document.querySelectorAll('button')].some(each=>each.textContent.trim()==='Continue with email')")
        assert f["state"]()["credential_count"] == 0 and f["state"]()["instance_stores"] == 0
    else:
        if outcome == "waits":
            waiting = eventually(f, lambda state: (state["state"].get("instance_switch") or {}).get("error_code"))
            assert waiting["state"]["instance_switch"]["error_code"] == "new_device_waits"
            assert committed(waiting) == "local" and waiting["state"]["account"]["status"] == "signed_in"
            assert "view=instances" in active(f)["url"]
            assert w1_dom(f, "document.querySelector('[data-instance-switch-progress] [role=alert] p + p')")
            f["policy"]["new_device_waits"] = False
            # The press ends this page, so nobody waits for its answer.
            f["send"](action="eval", script="document.querySelector('[data-instance-switch-progress] button').click();")
        # The same place, and no question on the way.
        eventually(f, lambda state: committed(state) == "remote")
        eventually(f, lambda _: active(f)["url"] == "https://studio.avibe.bot/sessions/kept?tab=files")
        assert sign_ins() == before + (2 if outcome == "waits" else 1)
        # What was typed is there for the page to save, once: what is sent or
        # deleted from here on does not come back with a reload.
        assert stored() == [typed, None]
        f["js"]("localStorage.removeItem('avibe.session-draft.v1.kept');return true;")
        f["send"](action="eval", script="location.reload();")
        f["wait"]("loaded", lambda event: event["url"].endswith("/sessions/kept?tab=files"))
        assert stored() == [None, None]
    if outcome == "window_stays_owed":
        assert w1_windows(f), "what the window owes was forgotten"
        w1_control(f, "fail", phase="none")
        f["send"](action="app_control", operation="cleanup")
        assert all(result == {"Ok": None} for _, result in f["wait"]("app_cleanup")["results"])
        assert w1_windows(f) == []
    (f["root"] / "ended-sign-in.json").write_text(json.dumps({
        "outcome": outcome, "left_after_seconds": round(left, 2),
        "settled_after_seconds": round(time.monotonic() - started, 2), "shown": active(f)["url"],
    }))
    if outcome == "account":
        # Signed out means gone, also for the same person who signs in again.
        f["policy"]["account_ended"] = False
        assert password(f)["ok"]
        dispatch(f, {"type": "select_instance", "instance_id": "studio"})
        eventually(f, lambda state: committed(state) == "remote")
        eventually(f, lambda _: active(f)["url"] == "https://studio.avibe.bot/")
        assert stored() == [None, None]
    assert f["state"]()["instance_stores"] == 1


@pytest.mark.parametrize("pressed", ["retry", "another", "approve", "refused_factor"])
def test_a_press_that_finds_the_account_signed_out_ends_at_the_sign_in(account_native, pressed):
    """AUTH-SETUP-176: avibe.bot says so only when something is asked of it. Whoever
    pressed Retry, or chose an instance, is not left on this computer without a word."""
    f = account_native
    signs_in = "[...document.querySelectorAll('button')].some(each=>each.textContent.trim()==='Continue with email')"
    if pressed == "refused_factor":
        # Nothing ended: the page stays, with what was typed in it.
        f["js"]("window.stayed=true;return true;")
        f["policy"]["grant"] = "invalid"
        assert password(f)["error"]["code"] == "invalid_credentials"
        time.sleep(2)
        assert f["js"]("return window.stayed===true;", reads=True)
        return
    if pressed == "retry":
        remote, _ = committed_remote(f)
        f["policy"].update(sign_in_ended=True, new_device_waits=True)
        f["send"](action="eval", label=remote, script="location='/auth/login?next=%2F';")
        eventually(f, lambda state: (state["state"].get("instance_switch") or {}).get("error_code") == "new_device_waits")
        assert w1_dom(f, "document.querySelector('[data-instance-switch-progress] button')")
    else:
        f["identity"]["instances"] = [catalog_entry()]
        assert password(f)["ok"]
        f["present"]("instances")
        if pressed == "approve":
            f["policy"]["consent"] = True
            dispatch(f, {"type": "select_instance", "instance_id": "studio"})
            eventually(f, lambda state: state["state"]["consent"])
    f["policy"]["account_ended"] = True
    if pressed == "approve":
        dispatch(f, {"type": "decide_consent", "approve": True})
    elif pressed == "retry":
        f["send"](action="eval", script="document.querySelector('[data-instance-switch-progress] button').click();")
    else:
        dispatch(f, {"type": "select_instance", "instance_id": "studio"})
    eventually(f, lambda state: state["state"]["account"]["status"] == "signed_out")
    eventually(f, lambda _: active(f)["allowed"] and "view=account" in (active(f)["url"] or ""))
    assert w1_dom(f, signs_in)
    settled = f["state"]()
    assert settled["state"]["connection"]["committed"]["kind"] == "local"
    assert settled["credential_count"] == 0 and settled["instance_stores"] == 0
    # It was offered, not forced: going back leads to this computer.
    dispatch(f, {"type": "cancel"})
    eventually(f, lambda _: (active(f)["url"] or "").startswith(f["local_origin"]))


@pytest.mark.parametrize("account_native", [{"shell": True, "lifecycle": True}], indirect=True)
@pytest.mark.parametrize("moved", [False, True])
@pytest.mark.parametrize("escape", ["cancel", "return_local", None])
def test_going_back_while_an_ended_sign_in_is_made_again_lands_on_this_computer(account_native, moved, escape):
    """AUTH-SETUP-176: nothing stands behind the list then. Whoever does not want
    to wait gets this computer's Workbench, never the ended page or an error."""
    f = account_native
    remote, _ = committed_remote(f)
    f["policy"].update(sign_in_ended=True, hold_sign_in=True)
    f["send"](action="eval", label=remote, script="location='/auth/login?next=%2F';")
    assert f["sign_in_entered"].wait(10)
    waiting = f["state"]()
    assert all(view["label"] != remote for view in waiting["views"])
    assert "view=instances" in active(f)["url"]
    here = f["local_origin"]
    if moved:
        # This computer's Avibe comes up at another address meanwhile.
        here = f["alternate_origin"]
        local_lifecycle(f, "runtime_rebind", here)
    if escape is None:
        f["sign_in_release"].set()
        eventually(f, lambda _: active(f)["url"] == "https://studio.avibe.bot/")
        return
    dispatch(f, {"type": escape})
    eventually(f, lambda _: (active(f)["url"] or "").startswith(here))
    f["sign_in_release"].set()
    time.sleep(2)
    settled = f["state"]()
    assert (active(f)["url"] or "").startswith(here), "they were taken away again"
    assert settled["state"]["connection"]["committed"]["kind"] == "local"
    assert settled["state"]["account"]["status"] == "signed_in" and settled["credential_count"] == 1
    assert settled["instance_stores"] == 0 and len(settled["views"]) == 1


def test_a_sign_in_that_ends_while_its_page_is_just_shown_is_not_missed(account_native):
    """AUTH-SETUP-176: a page asks for the sign-in only once. It may do so after it
    has loaded and before the opening is finished."""
    f = account_native
    f["identity"]["instances"] = [catalog_entry()]
    assert password(f)["ok"]
    f["policy"]["ends_once_shown"] = True
    dispatch(f, {"type": "select_instance", "instance_id": "studio"})
    eventually(f, lambda _: active(f)["url"] == "https://studio.avibe.bot/sessions/kept", timeout=20)
    settled = f["state"]()
    assert settled["state"]["connection"]["committed"]["kind"] == "remote" and settled["instance_stores"] == 1


@pytest.mark.parametrize("account_native", [{"shell": True, "apps": True}], indirect=True)
@pytest.mark.parametrize("fault", ["projection", "destroy"])
def test_w1_store_failure_disposes_or_keeps_the_exact_cleanup_receipt(account_native, fault):
    f = account_native
    committed_remote(f)
    if fault == "projection":
        w1_control(f, "fail", phase=fault)
        assert w1_launch(f)["status"] == "fallback"
        assert w1_windows(f) == []
    else:
        assert w1_launch(f)["status"] == "opened"
        entry = w1_windows(f)[0]
        w1_body(f, entry["label"])
        w1_control(f, "fail", phase=fault)
        f["send"](action="app_control", operation="cleanup")
        result = f["wait"]("app_cleanup")
        assert result["results"][0][1] == {"Err": "fixture native window destruction"}
        retained = w1_windows(f)[0]
        assert retained["retired"] is True and retained["directory"] == entry["directory"]
        assert Path(retained["directory"]).exists(), "failed destruction lost its owning TempDir"
        f["send"](action="escape")
        assert f["wait"]("escaped")["ok"] is False, "parent retirement must await its child store completion"
        assert w1_windows(f)[0]["directory"] == entry["directory"]


@pytest.mark.parametrize("account_native", [{"shell": True, "apps": True}], indirect=True)
@pytest.mark.parametrize("phase", ["launch", "projected"])
def test_w1_held_launch_cannot_cross_main_document_retirement(account_native, phase):
    f = account_native
    f["send"](action="escape")
    assert f["wait"]("escaped")["ok"]
    w1_control(f, "hold", phase=phase)
    request = {"appId": "editor", "source": "dock", "mode": "activate", "newWindow": False,
               "origin": f["local_origin"], "requestId": "retired-request"}
    f["send"](action="eval", script="location='avibe-app://launch?request='+encodeURIComponent(" + json.dumps(json.dumps(request)) + ");")
    f["wait"]("app_held", lambda event: event["phase"] == phase)
    if phase == "projected":
        assert w1_windows(f)[0]["visible"] is False
    f["send"](action="eval", script="location.reload();")
    f["wait"]("loaded", lambda event: event["url"].startswith(f["local_origin"]))
    w1_control(f, "release")
    assert f["wait"]("app_launch_finished")["status"] == "stale"
    assert w1_windows(f) == []
    assert w1_launch(f, request_id="fresh-request")["status"] == "opened"


@pytest.mark.parametrize("account_native", [{"shell": True, "apps": True}], indirect=True)
def test_w1_retired_child_cannot_replay_into_a_same_label_successor(account_native):
    f = account_native
    f["send"](action="escape")
    assert f["wait"]("escaped")["ok"]
    assert w1_launch(f)["status"] == "opened"
    label = w1_windows(f)[0]["label"]
    old_document = w1_body(f, label)["document"]
    w1_control(f, "hold", phase="launch")
    request = {"appId": "terminal", "source": "dock", "mode": "activate", "newWindow": False,
               "origin": f["local_origin"], "requestId": "old-child"}
    f["send"](action="eval", label=label,
              script="location='avibe-app://launch?request='+encodeURIComponent(" + json.dumps(json.dumps(request)) + ");")
    f["wait"]("app_held", lambda event: event["phase"] == "launch")
    w1_control(f, "close", label=label)
    deadline = time.monotonic() + 15
    while w1_windows(f):
        assert time.monotonic() < deadline
    w1_control(f, "release")
    assert f["wait"]("app_launch_finished")["status"] == "stale"
    assert w1_launch(f, request_id="new-child")["status"] == "opened"
    assert w1_windows(f)[0]["label"] == label
    assert w1_body(f, label)["document"] != old_document
    assert len(w1_windows(f)) == 1


@pytest.mark.parametrize("account_native", [{"shell": True, "apps": True, "lifecycle": True}], indirect=True)
def test_w1_account_candidate_and_retained_runtime_cannot_borrow_app_admission(account_native):
    f = account_native
    f["send"](action="escape")
    assert f["wait"]("escaped")["ok"]
    original = active(f)["label"]
    f["present"]("account")
    account = active(f)["label"]
    before = presentation_snapshot(f)
    assert before["returning"] == {key: before["runtime"][key] for key in ["label", "document"]}, before
    f["policy"]["hold_version_document"] = True
    f["send"](action="runtime_rebind", origin=f["alternate_origin"])
    f["wait"]("runtime_rebind")
    assert f["version_document_entered"].wait(10)
    candidate = next(view["label"] for view in f["state"]()["views"] if view["label"] not in [original, account])
    for label in [account, candidate, original]:
        request = {"appId": "editor", "source": "dock", "mode": "activate", "newWindow": False,
                   "origin": f["alternate_origin"], "requestId": "denied-" + label}
        f["send"](action="eval", label=label,
                  script="location='avibe-app://launch?request='+encodeURIComponent(" + json.dumps(json.dumps(request)) + ");")
        assert f["wait"]("app_source_rejected")["label"] == label
        retained = presentation_snapshot(f)
        assert retained["returning"] == before["returning"], retained
        assert retained["runtime"] == before["runtime"], retained
    assert w1_windows(f) == []
    f["policy"]["hold_version_document"] = False
    f["version_document_release"].set()
    assert f["wait"]("replacement_finished")["ok"]
    published = presentation_snapshot(f)
    assert published["returning"] == {key: published["runtime"][key] for key in ["label", "document"]}, published
    reply = account_return_action(f, "back")
    assert reply["error"] == "untrusted_desktop_caller"
    eventually(f, lambda _: active(f)["label"] == candidate)
    assert w1_launch(f, request_id="published")["status"] == "opened"


@pytest.mark.parametrize("account_native", [{"shell": True, "apps": True}], indirect=True)
def test_w1_show_link_success_and_confirmed_failure_preserve_warm_workbench(account_native):
    f = account_native
    f["send"](action="escape")
    assert f["wait"]("escaped")["ok"]
    marker = f["js"]("window.w1Id=crypto.randomUUID();window.w1Draft='unsent';history.pushState({},'', '/?chat=draft');return [window.w1Id,location.href];")
    f["send"](action="native_link", url="avibe://show/first")
    assert f["wait"]("app_launch_finished")["status"] == "opened"
    assert f["js"]("return window.__AVIBE_APP_LAUNCH__??null;") is None
    assert f["js"]("return [window.w1Id,location.href];") == marker
    w1_control(f, "fail", phase="build")
    f["send"](action="native_link", url="avibe://show/failed")
    assert f["wait"]("app_launch_finished")["status"] == "fallback"
    deadline = time.monotonic() + 10
    while not f["js"]("return window.__AVIBE_APP_LAUNCH__?.sessionId==='failed';"):
        assert time.monotonic() < deadline
    deposited = f["js"]("return window.__AVIBE_APP_LAUNCH__;")
    assert deposited["source"] == "deep-link" and deposited["windowId"] == active(f)["label"]
    assert f["js"]("return [window.w1Id,location.href];") == marker
    assert f["js"]("return window.w1Draft;") == "unsent"
    assert len(w1_windows(f)) == 1
    w1_control(f, "hold", phase="launch")
    f["send"](action="native_link", url="avibe://show/ordered")
    f["wait"]("app_held", lambda event: event["phase"] == "launch")
    f["send"](action="native_link", url="avibe://show/ordered")
    f["wait"]("link_received")
    w1_control(f, "release")
    assert f["wait"]("app_launch_finished")["status"] == "stale"
    assert f["wait"]("app_launch_finished")["status"] == "opened"
    assert len([entry for entry in w1_windows(f) if entry["snapshot"].get("sessionId") == "ordered"]) == 1
    assert f["js"]("return window.__AVIBE_APP_LAUNCH__;") == deposited
    assert f["js"]("return [window.w1Id,location.href];") == marker


@pytest.mark.parametrize("account_native", [{"shell": True, "actual_ui": True}], indirect=True)
def test_w1_complete_react_bodies_consume_native_launches_and_preserve_live_state(account_native):
    """Exact built UI + real native owner; Runtime data is private synthetic HTTP."""
    f = account_native
    f["send"](action="escape")
    assert f["wait"]("escaped")["ok"]
    w1_dom(f, "[...document.querySelectorAll('button')].some(button=>button.textContent==='Apps')")
    main = active(f)["label"]
    main_document = f["js"]("window.w1Id=crypto.randomUUID();return window.w1Id;")
    targets = [
        ("files", {"path": "/fixture/files"}, "document.body.innerText.includes('fixture.txt')"),
        ("terminal", {"cwd": "/fixture/one"}, "document.querySelector('.xterm')!==null"),
        ("editor", {"newFileDir": "/fixture"}, "document.querySelector('.monaco-editor textarea')!==null"),
        ("preview", {"path": "/fixture/one.svg", "name": "one.svg", "mime": "image/svg+xml"},
         "document.querySelector('img[alt=\"one.svg\"]')?.complete===true && document.querySelector('img[alt=\"one.svg\"]').naturalWidth>0"),
        ("showpage", {}, "Boolean(document.querySelector('iframe')?.contentDocument?.querySelector('#show-draft'))"),
        ("library", {"initialTab": "showpages"},
         "[...document.querySelectorAll('button')].some(button=>button.textContent.startsWith('ShowPage')&&button.getAttribute('aria-pressed')==='true')"),
    ]
    windows = {}
    for app, params, ready in targets:
        assert w1_launch(f, app, params, request_id="react-" + app)["status"] == "opened"
        window = next(entry for entry in w1_windows(f) if entry["snapshot"]["appId"] == app)
        label = windows[app] = window["label"]
        w1_dom(f, ready, label)
        assert f["js"]("return window.__AVIBE_APP_LAUNCH__.params;", label) == params
        assert window["visible"] is False and window["focused"] is False
        f["js"]("window.w1Id=crypto.randomUUID();return true;", label)
    editor = windows["editor"]
    # Use the shipped accessory action's real executeEdits/onChange path.
    # Hidden WebViews do not establish keyboard or painted-line acceptance.
    # Replace only Copy all's final clipboard effect; its real handler reads
    # the live Monaco model, without touching the operator's clipboard.
    f["js"]("Object.defineProperty(navigator,'clipboard',{configurable:true,value:{"
            "writeText:async text=>{window.fixtureCopiedBuffer=text;}}});"
            "const insert=[...document.querySelectorAll('button')].find(button=>button.textContent==='(');"
            "insert.click();insert.click();return true;", editor)
    read_buffer = ("window.fixtureCopiedBuffer=null;"
                   "[...document.querySelectorAll('button')].filter(button=>button.textContent.trim()==='Copy all')[0].click();"
                   "return window.fixtureCopiedBuffer;")
    assert f["js"](read_buffer, editor) == "(("
    w1_dom(f, "document.querySelector('button .bg-mint')!==null", editor)
    identity = f["js"]("return window.w1Id;", editor)
    assert w1_launch(f, "editor", {"path": "/fixture/two.txt", "filename": "two.txt", "mtime": 1},
                     request_id="react-editor-reuse")["status"] == "opened"
    w1_dom(f, "document.querySelectorAll('.monaco-editor').length===2", editor)
    assert f["js"]("return window.w1Id;", editor) == identity
    assert f["js"](read_buffer, editor) == "(("
    assert f["js"]("return Boolean(document.querySelector('button .bg-mint'));", editor)
    terminal = windows["terminal"]
    assert w1_launch(f, "terminal", {"cwd": "/fixture/two"}, request_id="react-terminal-reuse")["status"] == "opened"
    w1_dom(f, "document.querySelectorAll('.xterm').length===2", terminal)
    assert w1_launch(f, "terminal", {"cwd": "/fixture/two"}, request_id="react-terminal-reuse")["status"] == "opened"
    assert f["js"]("return document.querySelectorAll('.xterm').length;", terminal) == 2
    show = windows["showpage"]
    f["js"]("document.querySelector('iframe').contentDocument.querySelector('#show-draft').value='retained Show draft';return true;", show)
    assert w1_launch(f, "showpage", {}, request_id="react-show-reuse")["status"] == "opened"
    assert f["js"]("return document.querySelector('iframe').contentDocument.querySelector('#show-draft').value;", show) == "retained Show draft"
    assert w1_launch(f, "preview", {"path": "/fixture/two.svg", "name": "two.svg"},
                     request_id="react-preview-reuse")["status"] == "opened"
    w1_dom(f, "document.querySelector('img[alt=\"two.svg\"]')?.complete===true && document.querySelector('img[alt=\"two.svg\"]').naturalWidth>0", windows["preview"])
    assert w1_launch(f, "library", {"initialTab": "apps"}, request_id="react-library-reuse")["status"] == "opened"
    library = windows["library"]
    w1_dom(f, "[...document.querySelectorAll('button')].some(button=>button.textContent.startsWith('Apps')&&button.getAttribute('aria-pressed')==='true')", library)
    # The real Library consumer is also a real child producer. This click must
    # reach native mediation, reuse Files, and leave both documents alive.
    result = f["js"]("const row=[...document.querySelectorAll('[role=\"button\"]')]"
                     ".find(row=>row.textContent.trim().startsWith('Files'));"
                     "if(!row)throw new Error('Files launch row missing');"
                     "return await new Promise(resolve=>{"
                     "window.addEventListener('avibe:app-launch-result',event=>resolve(event.detail),{once:true});"
                     "row.click();});", library)
    assert result["status"] == "opened"
    current = w1_windows(f)
    assert len(current) == 6
    assert next(entry for entry in current if entry["label"] == windows["files"])["snapshot"]["source"] == "library"
    assert f["js"]("return window.w1Id;", main) == main_document
    (f["root"] / "react-dom.json").write_text(json.dumps({
        app: f["js"]("return {url:location.href,snapshot:window.__AVIBE_APP_LAUNCH__,text:document.body.innerText};", label)
        for app, label in windows.items()
    }, indent=2))


@pytest.mark.parametrize("account_native", [{"shell": True, "apps": True}], indirect=True)
def test_w1_missing_document_token_consumes_show_failure_without_claiming_delivery(account_native):
    """A genuine late eval response cannot turn an unconfirmed deposit into fallback."""
    f = account_native
    f["send"](action="escape")
    assert f["wait"]("escaped")["ok"]
    w1_control(f, "hold", phase="token")
    w1_control(f, "fail", phase="build")
    f["send"](action="native_link", url="avibe://show/token-timeout")
    f["wait"]("app_held", lambda event: event["phase"] == "token")
    assert f["wait"]("show_launch_finished")["status"] == "stale"
    assert w1_windows(f) == []
    assert f["js"]("return window.__AVIBE_APP_LAUNCH__??null;") is None
    w1_control(f, "release")
    f["send"](action="shell_status")
    assert f["wait"]("shell_status")["pending"] is False


@pytest.mark.parametrize("account_native", [{"shell": True, "apps": True}], indirect=True)
def test_w1_main_request_waits_for_app_serializer_without_losing_its_source(account_native):
    """A live main document is not stale merely because its first App is building."""
    f = account_native
    f["send"](action="escape")
    assert f["wait"]("escaped")["ok"]
    main = active(f)["label"]
    w1_control(f, "hold", phase="projected")
    for app, request_id in [("editor", "held-first"), ("files", "queued-second")]:
        request = {"appId": app, "source": "dock", "mode": "activate", "newWindow": False,
                   "origin": f["local_origin"], "requestId": request_id}
        f["send"](action="eval", label=main,
                  script="location='avibe-app://launch?request='+encodeURIComponent(" +
                  json.dumps(json.dumps(request)) + ");")
        if request_id == "held-first":
            f["wait"]("app_held", lambda event: event["phase"] == "projected")
    # Observe the native source decision while the first build still owns A5,
    # rather than releasing immediately after asynchronous eval submission.
    deadline = time.monotonic() + 5
    try:
        while True:
            captured = next((event for event in f["history"]
                             if event.get("requestId") == "queued-second"
                             and event["event"] in ["app_source_rejected", "app_source_captured"]), None)
            if captured is not None:
                break
            assert time.monotonic() < deadline, "second request never reached native source capture"
            time.sleep(.01)
    finally:
        w1_control(f, "release")
    assert captured["event"] == "app_source_captured", captured
    for request_id in ["held-first", "queued-second"]:
        assert f["wait"]("app_launch_finished", lambda event: event["requestId"] == request_id,
                         timeout=5)["status"] == "opened"
    assert {window["snapshot"]["appId"] for window in w1_windows(f)} == {"editor", "files"}


@pytest.mark.parametrize("account_native", [{"shell": True, "apps": True}], indirect=True)
def test_w1_pending_show_resumes_after_app_serializer_without_another_user_action(account_native):
    """Existing pending-link owner must be woken when an App releases A5 serialization."""
    f = account_native
    f["send"](action="escape")
    assert f["wait"]("escaped")["ok"]
    marker = f["js"]("window.w1Id=crypto.randomUUID();return [window.w1Id,location.href];")
    w1_control(f, "hold", phase="projected")
    request = {"appId": "editor", "source": "dock", "mode": "activate", "newWindow": False,
               "origin": f["local_origin"], "requestId": "held-before-show"}
    f["send"](action="eval", script="location='avibe-app://launch?request='+encodeURIComponent(" +
              json.dumps(json.dumps(request)) + ");")
    f["wait"]("app_held", lambda event: event["phase"] == "projected")
    f["send"](action="native_link", url="avibe://show/while-app-builds")
    f["wait"]("link_received")
    f["send"](action="shell_status")
    assert f["wait"]("shell_status")["pending"] is True
    w1_control(f, "release")
    assert f["wait"]("app_launch_finished", lambda event: event["requestId"] == "held-before-show")["status"] == "opened"
    assert f["wait"]("show_launch_finished", timeout=5)["status"] == "opened"
    assert f["js"]("return [window.w1Id,location.href];") == marker
    f["send"](action="shell_status")
    assert f["wait"]("shell_status")["pending"] is False

    # Show fallback has a separate A5 guard. Hold the genuine deposit callback
    # after JS ran, then receive a distinct same-URL delivery under that guard.
    start = len(f["history"])
    w1_control(f, "hold", phase="deposit")
    w1_control(f, "fail", phase="build")
    f["send"](action="native_link", url="avibe://show/during-deposit")
    f["wait"]("app_held", lambda event: event["phase"] == "deposit")
    deposited = f["js"]("return window.__AVIBE_APP_LAUNCH__;")
    assert deposited["sessionId"] == "during-deposit"
    f["send"](action="native_link", url="avibe://show/during-deposit")
    f["wait"]("link_received")
    f["send"](action="shell_status")
    assert f["wait"]("shell_status")["pending"] is True
    w1_control(f, "release")
    deadline = time.monotonic() + 5
    while True:
        outcomes = [event["status"] for event in f["history"][start:]
                    if event["event"] == "show_launch_finished"]
        if len(outcomes) >= 2:
            break
        assert time.monotonic() < deadline, outcomes
        time.sleep(.01)
    assert outcomes == ["stale", "opened"]
    assert f["js"]("return window.__AVIBE_APP_LAUNCH__;") == deposited
    assert f["js"]("return [window.w1Id,location.href];") == marker
    assert len([entry for entry in w1_windows(f)
                if entry["snapshot"].get("sessionId") == "during-deposit"]) == 1
    f["send"](action="shell_status")
    assert f["wait"]("shell_status")["pending"] is False


def show_entry_click(f, session="fixture-session", instance=None):
    f["send"](action="app_control", operation="show-entry", entry={
        "version": 1, "instance": instance or {"kind": "local", "instance_id": None},
        "session_id": session, "show": {"kind": "owner", "session_id": session},
        "title": "Fixture Show",
    })
    return f["wait"]("show_entry_received")


@pytest.mark.parametrize("account_native", [{"shell": True, "apps": True}], indirect=True)
def test_a_show_entry_clicked_after_a_sign_out_elsewhere_goes_on_by_the_sign_in(account_native):
    """AUTH-SETUP-176: the click is kept, and its sign-in comes up instead of an error."""
    f = account_native
    f["identity"]["instances"] = [catalog_entry()]
    assert password(f)["ok"]
    f["send"](action="escape")
    assert f["wait"]("escaped")["ok"]
    f["policy"]["account_ended"] = True
    show_entry_click(f, instance={"kind": "remote", "instance_id": "studio",
                                 "canonical_origin": "https://studio.avibe.bot"})
    eventually(f, lambda state: state["state"]["account"]["status"] == "signed_out")
    eventually(f, lambda _: active(f)["allowed"] and "view=account" in (active(f)["url"] or ""))
    assert w1_dom(f, "[...document.querySelectorAll('button')].some(each=>each.textContent.trim()==='Continue with email')")
    # Signed in there, the click ends where it was meant to.
    f["policy"]["account_ended"] = False
    assert password(f)["ok"]
    f["request"]({"type": "return_home"})
    eventually(f, lambda state: state["state"]["connection"]["committed"]["kind"] == "remote")
    f["wait"]("show_entry_opened")


@pytest.mark.parametrize("account_native", [
    {"shell": True, "actual_ui": True, "install_entry": True, "show_visibility": visibility, "show_manage": False}
    for visibility in ("public", "limited")
], indirect=True)
def test_show_entry_shared_route_rejects_without_writes_but_instance_viewer_installs(account_native):
    """Direct native IPC follows the document route, never a management flag."""
    f = account_native
    f["send"](action="escape")
    assert f["wait"]("escaped")["ok"]
    runtime = active(f)["label"]
    home = f["root"] / "home"
    assert not list(home.rglob("show-entries/*.json")) and not list(home.rglob("*.app"))
    for reveal in (False, True):
        result = f["js"](
            "history.replaceState(null,'','/p/original-share/');"
            "try { return {value:await window.__TAURI_INTERNALS__.invoke('desktop_show_install',"
            "{request:{sessionId:'fixture-session',reveal:" + json.dumps(reveal) + "}})}; }"
            "catch(error) { return {error:String(error)}; }", runtime,
        )
        assert result == {"error": "entry_share_admission_unavailable"}
        assert not list(home.rglob("show-entries/*.json")) and not list(home.rglob("*.app"))
    result = f["js"](
        "try { return await window.__TAURI_INTERNALS__.invoke('desktop_show_status',"
        "{request:{sessionId:'fixture-session'}}); } catch(error) { return {error:String(error)}; }", runtime,
    )
    assert result == {"error": "entry_share_admission_unavailable"}
    assert not list(home.rglob("show-entries/*.json")) and not list(home.rglob("*.app"))
    # The same non-manager has the authenticated Workbench route. Audience is
    # unchanged; installation neither publishes a link nor changes permission.
    result = f["js"]("history.replaceState(null,'','/');"
                     "return await window.__TAURI_INTERNALS__.invoke('desktop_show_install',"
                     "{request:{sessionId:'fixture-session',reveal:false}});", runtime)
    assert result == {"installed": True}
    records = list(home.rglob("show-entries/*.json"))
    assert len(records) == 1 and len(list(home.rglob("*.app"))) == 1
    receipt = json.loads(records[0].read_text())
    assert receipt["entry"]["show"] == {"kind": "owner", "session_id": "fixture-session"}
    assert all(method == "GET" for method, path, *_ in f["calls"] if path.startswith("/api/show-pages/"))
    f["send"](action="app_control", operation="open-installed-entry", key=records[0].stem)
    f["wait"]("show_entry_opened")
    assert len(w1_windows(f)) == 1
    assert w1_windows(f)[0]["snapshot"]["sessionId"] == "fixture-session"


@pytest.mark.parametrize("account_native", [{"shell": True, "actual_ui": True, "install_entry": True}], indirect=True)
def test_show_entry_status_restores_actual_panel_without_mutating_installed_files(account_native):
    """Real share component, native status and installer; no Finder/foreground."""
    f = account_native
    f["send"](action="escape")
    assert f["wait"]("escaped")["ok"]
    runtime = active(f)["label"]
    assert w1_launch(f, "showpage", {}, request_id="status-share")["status"] == "opened"
    show = next(w for w in w1_windows(f) if w["snapshot"]["appId"] == "showpage")["label"]
    w1_dom(f, "Boolean(document.querySelector('[data-native-share-anchor] button'))", show)
    home = f["root"] / "home"
    assert not list(home.rglob("show-entries/*.json")) and not list(home.rglob("*.app"))

    def toggle():
        f["js"]("window.dispatchEvent(new Event('avibe:show-share-open'));return true;", show)

    def button(name):
        return "[...document.querySelectorAll('[role=dialog][data-state=open] button')].some(b=>b.textContent.trim()===" + json.dumps(name) + "&&!b.disabled)"

    def read_status(session="fixture-session", label=runtime):
        return f["js"]("try {return await window.__TAURI_INTERNALS__.invoke('desktop_show_status',"
                       "{request:{sessionId:" + json.dumps(session) + "}});}catch(error){return {error:String(error)};}", label)

    def snapshot(paths):
        return {str(p.relative_to(f["root"])): [hashlib.sha256(p.read_bytes()).hexdigest(), p.stat().st_mtime_ns]
                for p in paths if p.is_file()}

    assert read_status() == {"installed": False}
    toggle()
    w1_dom(f, button("Install as App"), show)
    f["js"]("[...document.querySelectorAll('button')].find(b=>b.textContent.trim()==='Install as App').click();return true;", show)
    w1_dom(f, button("Show in Finder"), show)
    record = next(home.rglob("show-entries/*.json"))
    receipt = json.loads(record.read_text())
    application = Path(receipt["application"])
    assert application.is_relative_to(home)
    paths = [record, *application.rglob("*")]
    installed_files = snapshot(paths)
    assert read_status() == {"installed": True}
    assert read_status("other-show") == {"installed": False}
    assert read_status("other-show", show) == {"error": "forbidden"}
    assert read_status("foo%bar") == {"error": "invalid_request"}
    toggle()
    # Hidden WebViews can retain the closed Radix exit-animation DOM. Observe
    # its real state, not animation removal or a longer wait.
    w1_dom(f, "!document.querySelector('[role=dialog][data-state=open]')", show)
    closed = f["js"]("return [...document.querySelectorAll('[role=dialog]')].map(e=>e.dataset.state);", show)
    (f["root"] / "closed-panel-state.json").write_text(json.dumps(closed))
    toggle()
    w1_dom(f, button("Show in Finder"), show)
    assert f["js"]("return document.body.innerText.includes('Installed');", show)
    # The loaded product page, not a persisted JavaScript boolean, restores it.
    f["js"]("window.statusOldDocument=true;return true;", show)
    f["send"](action="eval", label=show, script="location.reload();")
    # Wait on the native load notification. A fixture-result navigation from
    # an immediate JS poll would cancel the just-requested reload.
    f["wait"]("page_load", lambda event: event["label"] == show and event["finished"])
    w1_dom(f, "!window.statusOldDocument && Boolean(document.querySelector('[data-native-share-anchor] button'))", show)
    toggle()
    w1_dom(f, button("Show in Finder"), show)
    assert snapshot(paths) == installed_files
    assert len(list(home.rglob("show-entries/*.json"))) == 1

    # A corrupt/mismatched receipt or existing bundle is an error, never missing.
    original = record.read_bytes()
    record.write_text("invalid")
    assert read_status() == {"error": "entry_invalid"}
    assert record.read_text() == "invalid"
    record.write_bytes(original)
    info = application / "Contents/Info.plist"
    original_info = info.read_bytes()
    wrong = plistlib.loads(original_info)
    wrong["AvibeShowEntryKey"] = "0" * 64
    info.write_bytes(plistlib.dumps(wrong))
    assert read_status() == {"error": "entry_invalid"}
    assert plistlib.loads(info.read_bytes())["AvibeShowEntryKey"] == "0" * 64
    info.write_bytes(original_info)
    assert read_status() == {"installed": True}
    toggle()
    w1_dom(f, "!document.querySelector('[role=dialog][data-state=open]')", show)
    shutil.rmtree(application)  # Only the exact app this fixture just installed.
    deleted_receipt = snapshot([record])
    assert read_status() == {"installed": False}
    toggle()
    w1_dom(f, button("Install as App"), show)
    assert not f["js"]("return document.querySelector('[role=dialog][data-state=open]').innerText.includes('Installed');", show)
    assert snapshot([record]) == deleted_receipt and not application.exists()
    (f["root"] / "status-result.json").write_text(json.dumps({
        "installed_file_count": len(installed_files), "reads_unchanged": True,
        "reopen_installed": True, "reload_installed": True, "deleted_not_installed": True,
        "other_show_not_installed": True, "invalid_receipt_and_identity_rejected": True,
    }, indent=2))


@pytest.mark.parametrize("account_native", [{"shell": True, "actual_ui": True}], indirect=True)
def test_show_entry_legacy_shared_receipt_rejects_before_instance_selection(account_native):
    f = account_native
    f["send"](action="escape")
    assert f["wait"]("escaped")["ok"]
    runtime = active(f)["label"]
    before = f["state"]()["state"]["connection"]["committed"]
    start = len(f["history"])
    f["send"](action="app_control", operation="show-entry", entry={
        "version": 1, "instance": {"kind": "remote", "instance_id": "studio", "canonical_origin": "https://studio.avibe.bot"},
        "session_id": "fixture-session", "show": {"kind": "shared", "share_id": "original-share"},
        "title": "Fixture Show",
    })
    assert f["wait"]("show_entry_failed")["error"] == "entry_share_admission_unavailable"
    f["wait"]("show_entry_received")
    assert f["state"]()["state"]["connection"]["committed"] == before
    assert active(f)["label"] == runtime
    assert w1_windows(f) == []
    assert not any(event["event"] == "show_entry_opened" for event in f["history"][start:])


@pytest.mark.parametrize("account_native", [{"shell": True, "actual_ui": True, "install_entry": True}], indirect=True)
def test_show_entry_multibyte_basename_install_status_and_reveal_keep_receipt_target(account_native):
    """Use the actual installer; only the final Finder process is observed."""
    f = account_native
    f["policy"]["show_title"] = title = "测" * 79
    f["send"](action="escape")
    assert f["wait"]("escaped")["ok"]
    runtime = active(f)["label"]
    home = f["root"] / "home"

    def invoke(command, **fields):
        return f["js"](
            "try {return await window.__TAURI_INTERNALS__.invoke(" + json.dumps(command) +
            ",{request:" + json.dumps({"sessionId": "fixture-session", **fields}) +
            "});}catch(error){return {error:String(error)};}", runtime,
        )

    result = invoke("desktop_show_install", reveal=False)
    records = list(home.rglob("show-entries/*.json"))
    receipt = json.loads(records[0].read_text()) if records else None
    application = Path(receipt["application"]) if receipt else None
    # Retain the OS observation even when the old code violates the byte budget.
    boundary = {
        "title_bytes": len(title.encode()), "legacy_basename_bytes": len(title.encode()) + 19,
        "install_result": result,
        "actual_basename_bytes": len(application.name.encode()) if application else None,
    }
    (f["root"] / "filename-boundary.json").write_text(json.dumps(boundary, indent=2))
    assert result == {"installed": True}
    assert application.is_relative_to(home) and application.exists()
    assert len(application.name.encode()) <= 255
    key = records[0].stem
    assert application.name.endswith(f" ({key[:12]}).app")
    info = plistlib.loads((application / "Contents/Info.plist").read_bytes())
    assert info["CFBundleDisplayName"] == title and receipt["entry"]["title"] == title
    assert info["AvibeShowEntryKey"] == key
    assert invoke("desktop_show_status") == {"installed": True}
    sealed = {str(p.relative_to(application)): [hashlib.sha256(p.read_bytes()).hexdigest(), p.stat().st_mtime_ns]
              for p in application.rglob("*") if p.is_file()}
    # A changed title must not recompute the destination of an existing receipt.
    f["policy"]["show_title"] = "Renamed fixture Show"
    start = len(f["history"])
    assert invoke("desktop_show_install", reveal=True) == {"installed": True}
    # The reveal runs before the IPC promise completes; js() already consumes
    # its event while waiting for that completion, retaining it in history.
    revealed = next(event for event in f["history"][start:] if event["event"] == "show_entry_reveal")
    assert Path(revealed["application"]) == application
    assert invoke("desktop_show_status") == {"installed": True}
    assert json.loads(records[0].read_text())["application"] == str(application)
    assert len(list(home.rglob("show-entries/*.json"))) == len(list(home.rglob("*.app"))) == 1
    assert {str(p.relative_to(application)): [hashlib.sha256(p.read_bytes()).hexdigest(), p.stat().st_mtime_ns]
            for p in application.rglob("*") if p.is_file()} == sealed
    boundary.update(status_installed=True, reveal_same_target=True, existing_receipt_path_retained=True,
                    existing_application_unchanged=True, finder_launched=False)
    (f["root"] / "filename-boundary.json").write_text(json.dumps(boundary, indent=2))


@pytest.mark.parametrize("account_native", [{"shell": True, "actual_ui": True, "install_entry": True}], indirect=True)
def test_show_entry_colon_install_parse_and_open_actual_consumer(account_native):
    """Actual IPC, isolated-world metadata, Swift installer, receipt and window.

    Only host executable discovery points at an inert test-owned bundle. The
    probe never launches Finder/AppKit; it delivers the installer's actual key
    through the existing native receive path, without pre-seeding a receipt.
    """
    f = account_native
    f["send"](action="escape")
    assert f["wait"]("escaped")["ok"]
    runtime = active(f)["label"]
    home = f["root"] / "home"
    records = lambda: sorted(home.rglob("show-entries/*.json"))
    apps = lambda: sorted(home.rglob("*.app"))
    assert not records() and not apps()

    def install(session):
        return f["js"](
            "try { return {value: await window.__TAURI_INTERNALS__.invoke('desktop_show_install',"
            "{request:{sessionId:" + json.dumps(session) + ",reveal:false}})}; }"
            "catch(error) { return {error:String(error)}; }", runtime,
        )

    for invalid in ("foo%bar", "foo%3Abar", "foo/bar", "foo bar"):
        assert install(invalid) == {"error": "invalid_request"}
        assert not records() and not apps()
    assert install("foo:bar") == {"value": {"installed": True}}
    assert len(records()) == len(apps()) == 1
    receipt = json.loads(records()[0].read_text())
    assert receipt["entry"]["session_id"] == "foo:bar"
    assert receipt["entry"]["show"] == {"kind": "owner", "session_id": "foo:bar"}
    entry = Path(receipt["application"])
    assert entry.is_relative_to(home) and entry == apps()[0]
    subprocess.run(["/usr/bin/codesign", "--verify", "--deep", "--strict", str(entry)], check=True)
    assert install("foo:bar") == {"value": {"installed": True}}
    assert len(records()) == len(apps()) == 1
    key = records()[0].stem
    info = plistlib.loads((entry / "Contents/Info.plist").read_bytes())
    assert info["AvibeShowEntryKey"] == key
    f["send"](action="app_control", operation="open-installed-entry", key=key)
    f["wait"]("show_entry_opened")
    windows = w1_windows(f)
    assert len(windows) == 1 and windows[0]["snapshot"]["sessionId"] == "foo:bar"
    url = f["js"]("return location.href;", windows[0]["label"])
    assert unquote(urlsplit(url).path) == "/apps/show/foo:bar"
    assert urlsplit(url).netloc == urlsplit(f["local_origin"]).netloc
    assert not windows[0]["visible"] and not windows[0]["focused"]


@pytest.mark.parametrize("account_native", [{"shell": True, "actual_ui": True}], indirect=True)
def test_show_entry_resumes_retained_runtime_and_same_show_without_losing_editor(account_native):
    """Real Account/React/Monaco documents; only final AppKit effects suppressed.

    Regression: using Cancel to dismiss Account retires every App document and
    loses the Editor buffer. Coordinator unit mocks cannot observe that loss.
    """
    f = account_native
    f["send"](action="escape")
    assert f["wait"]("escaped")["ok"]
    w1_dom(f, "[...document.querySelectorAll('button')].some(button=>button.textContent==='Apps')")
    assert w1_launch(f, "editor", {"newFileDir": "/fixture"})["status"] == "opened"
    editor = next(w for w in w1_windows(f) if w["snapshot"]["appId"] == "editor")["label"]
    w1_dom(f, "document.querySelector('.monaco-editor textarea')!==null", editor)
    identity = f["js"]("window.entryDocument=crypto.randomUUID();"
                       "Object.defineProperty(navigator,'clipboard',{configurable:true,value:{"
                       "writeText:async text=>{window.fixtureCopiedBuffer=text;}}});"
                       "return window.entryDocument;", editor)
    read_buffer = ("window.fixtureCopiedBuffer=null;"
                   "[...document.querySelectorAll('button')].find(b=>b.textContent.trim()==='Copy all').click();"
                   "return window.fixtureCopiedBuffer;")
    # Monaco creates DOM before onMount publishes the editor ref. Wait for the
    # real Copy all handler to read its model before exercising accessory edits.
    deadline = time.monotonic() + 15
    while f["js"](read_buffer, editor) is None:
        assert time.monotonic() < deadline, "Monaco onMount did not publish its model"
        time.sleep(.02)
    f["js"]("const insert=[...document.querySelectorAll('button')].find(b=>b.textContent==='(');"
            "insert.click();insert.click();return true;", editor)
    assert f["js"](read_buffer, editor) == "(("
    show_entry_click(f)
    f["wait"]("show_entry_opened")
    before = w1_windows(f)
    show = next(w for w in before if w["snapshot"].get("sessionId") == "fixture-session")
    w1_dom(f, "Boolean(document.querySelector('iframe')?.contentDocument?.querySelector('#show-draft'))", show["label"])
    show_document = f["js"]("window.entryDocument=crypto.randomUUID();"
                            "document.querySelector('iframe').contentDocument.querySelector('#show-draft').value='retained';return window.entryDocument;", show["label"])
    runtime = presentation_snapshot(f)["runtime"]
    f["present"]("account")
    assert presentation_snapshot(f)["runtime"] == runtime
    show_entry_click(f)
    try:
        f["wait"]("show_entry_opened")
    finally:
        (f["root"] / "same-show-final.json").write_text(json.dumps({
            "presentation": presentation_snapshot(f),
            "apps": w1_windows(f),
            "editor": f["js"]("return window.entryDocument;", editor),
            "editor_buffer": f["js"](read_buffer, editor),
            "show": f["js"]("return [window.entryDocument,document.querySelector('iframe').contentDocument.querySelector('#show-draft').value];", show["label"]),
            "expected_editor": identity, "expected_show": show_document,
            "before_apps": before, "before_runtime": runtime,
        }, indent=2))
    assert presentation_snapshot(f)["runtime"] == runtime
    after = w1_windows(f)
    assert sorted((w["label"], w["document"]) for w in after) == sorted((w["label"], w["document"]) for w in before)
    assert f["js"]("return window.entryDocument;", editor) == identity
    assert f["js"](read_buffer, editor) == "(("
    assert f["js"]("return [window.entryDocument,document.querySelector('iframe').contentDocument.querySelector('#show-draft').value];", show["label"]) == [show_document, "retained"]
    show_entry_click(f, "second-show")
    f["wait"]("show_entry_opened")
    assert len(w1_windows(f)) == 3
    assert f["js"](read_buffer, editor) == "(("
    assert all(not w["visible"] and not w["focused"] for w in w1_windows(f))


@pytest.mark.parametrize("account_native", [{"shell": True, "actual_ui": True}], indirect=True)
@pytest.mark.parametrize("failed_cleanup", [False, True])
def test_show_entry_new_click_before_effect_prevents_old_show_activation(account_native, failed_cleanup):
    """Hold after real document load, before the shared activation permit.

    A late metadata/document completion must not activate A after B/C arrive;
    a final-state-only assertion would miss an intermediate wrong focus.
    """
    f = account_native
    f["send"](action="escape")
    assert f["wait"]("escaped")["ok"]
    w1_control(f, "hold", phase="show-effect")
    show_entry_click(f, "show-a")
    f["wait"]("app_held", lambda e: e["phase"] == "show-effect")
    old = next(w for w in w1_windows(f) if w["snapshot"].get("sessionId") == "show-a")["label"]
    show_entry_click(f, "show-b")
    show_entry_click(f, "show-c")
    if failed_cleanup:
        w1_control(f, "fail", phase="destroy")
    w1_control(f, "release")
    # #6225: a one-shot destroy failure on the stale show-a window is retried
    # when prepare_show settles for show-c; show-a is still never activated and
    # show-c opens only once show-a's retirement completes.
    f["wait"]("show_entry_opened")
    if failed_cleanup:
        assert sum(
            1 for e in f["history"]
            if e.get("event") == "window_destroy_failed" and e["label"] == old
        ) == 1
    windows = w1_windows(f)
    assert [w["snapshot"].get("sessionId") for w in windows] == ["show-c"]
    assert old not in [w["label"] for w in windows]
    effects = [e["label"] for e in f["history"] if e.get("event") == "show_activation_suppressed"]
    assert old not in effects
    assert effects == [windows[0]["label"]]


@pytest.mark.parametrize("account_native", [{"shell": True, "actual_ui": True}], indirect=True)
@pytest.mark.parametrize("mode", ["ordinary", "bound", "recovery", "recovery_replacement", "recovery_latest", "recovery_ordinary_then_entry", "cancel", "replacement", "consent", "consent_deny"])
def test_show_entry_actual_account_login_returns_to_its_native_destination(account_native, mode):
    """AccountApp's real automatic return differs only for its native association.

    Mocked bridge tests cannot establish that the native document is the one
    associated with this entry, nor that selection resumes after the real IPC.
    """
    f = account_native
    bound = mode != "ordinary"
    f["identity"]["instances"] = [catalog_entry()]
    if mode in ("recovery", "recovery_replacement", "recovery_latest", "recovery_ordinary_then_entry"):
        f["policy"].update(factor=True, gate="enroll")
    if mode in ("consent", "consent_deny"):
        f["policy"]["consent"] = True
    if bound:
        f["send"](action="escape")
        assert f["wait"]("escaped")["ok"]
        entry_start = len(f["history"])
        show_entry_click(f, instance={"kind": "remote", "instance_id": "studio",
                                     "canonical_origin": "https://studio.avibe.bot"})
        f["wait"]("loaded", lambda e: "view=account" in e["url"])
    w1_dom(f, "[...document.querySelectorAll('button')].some(b=>b.textContent==='Continue with email')")
    f["js"]("[...document.querySelectorAll('button')].find(b=>b.textContent==='Continue with email').click();return true;")
    w1_dom(f, "document.querySelector('#mobile-login-email')!==null")
    f["js"]("[...document.querySelectorAll('button')].find(b=>b.textContent==='Sign in with password').click();return true;")
    w1_dom(f, "document.querySelector('#mobile-login-password')!==null")
    f["js"]("for(const [id,value] of [['mobile-login-email','user@example.test'],['mobile-login-password','synthetic-password']]){"
            "const input=document.getElementById(id);Object.getOwnPropertyDescriptor(HTMLInputElement.prototype,'value').set.call(input,value);"
            "input.dispatchEvent(new Event('input',{bubbles:true}));}return true;")
    w1_dom(f, "!document.querySelector('#mobile-login-password').form.querySelector('button[type=submit]').disabled")
    if mode in ("cancel", "replacement"):
        f["send"](action="hold", path="/auth/v1/token")
        f["wait"]("control_ready")
    f["send"](action="eval", script="document.querySelector('#mobile-login-password').form.requestSubmit();")
    if mode in ("cancel", "replacement"):
        f["wait"]("http_held", lambda e: e["path"] == "/auth/v1/token")
        if mode == "cancel":
            dispatch(f, {"type": "cancel"})
            f["wait"]("reply", lambda e: e.get("action") == "cancel")
        else:
            show_entry_click(f, "replacement")
        f["send"](action="release")
        eventually(f, lambda _: any(e.get("event") == "reply" and e.get("action") == "sign_in_password" for e in f["history"]))
        if mode == "replacement":
            f["wait"]("show_entry_opened")
            windows = w1_windows(f)
            assert [w["snapshot"].get("sessionId") for w in windows] == ["replacement"]
        else:
            eventually(f, lambda _: (active(f)["url"] or "").startswith(f["local_origin"]))
            assert w1_windows(f) == []
        assert f["state"]()["state"]["connection"]["committed"]["kind"] == "local"
        return
    if mode in ("recovery", "recovery_replacement", "recovery_latest", "recovery_ordinary_then_entry"):
        w1_dom(f, "[...document.querySelectorAll('button')].some(b=>b.textContent==='Add authenticator')")
        f["js"]("[...document.querySelectorAll('button')].find(b=>b.textContent==='Add authenticator').click();return true;")
        w1_dom(f, "document.querySelector('#factor-code')!==null")
        f["js"]("const input=document.querySelector('#factor-code');"
                "Object.getOwnPropertyDescriptor(HTMLInputElement.prototype,'value').set.call(input,'123456');"
                "input.dispatchEvent(new Event('input',{bubbles:true}));return true;")
        w1_dom(f, "!document.querySelector('#factor-code').form.querySelector('button').disabled")
        f["send"](action="eval", script="document.querySelector('#factor-code').form.requestSubmit();")
        w1_dom(f, "document.body.innerText.includes('fixture-recovery')")
        assert w1_windows(f) == []
        assert not [e for e in f["history"] if e.get("event") == "show_entry_opened"]
        if mode in ("recovery_replacement", "recovery_latest", "recovery_ordinary_then_entry"):
            # The user has not acknowledged the actual recovery-code page.
            # A second local entry must retain that exact document until they do.
            account = active(f)["label"]
            identity = f["js"]("window.recoveryDocument=crypto.randomUUID();return window.recoveryDocument;", account)
            if mode == "recovery_ordinary_then_entry":
                start = len(f["history"])
                ordinary_presentation(f, "menu:instances")
                snapshot, callbacks = presentation_outcome(f, start, account)
                assert snapshot["label"] == account and snapshot["approval"] is None, (snapshot, callbacks)
                assert any(json.loads(event["result"]) == "protected_refused" for event in callbacks)
                (f["root"] / "ordinary-refusal.json").write_text(json.dumps(snapshot, indent=2))
            if mode == "recovery_latest":
                start = len(f["history"])
                show_entry_click(f, "superseded")
                presentation_outcome(f, start, account)
            show_entry_click(f, "replacement")
            deadline = time.monotonic() + 2
            while time.monotonic() < deadline:
                state = f["state"]()
                assert account in [v["label"] for v in state["views"]], state
                assert not [e for e in f["history"] if e.get("event") == "show_entry_opened"]
                assert f["js"]("return [window.recoveryDocument,document.body.innerText.includes('fixture-recovery')];", account) == [identity, True]
                time.sleep(.02)
            (f["root"] / "before-codes-ack.json").write_text(json.dumps({
                "presentation": presentation_snapshot(f), "account_document": identity,
                "views": f["state"]()["views"], "apps": w1_windows(f),
            }, indent=2))
            # The product click can synchronously navigate to its native approval
            # URL. A fixture-result navigation in the same microtask would race
            # it. Send only the click, then observe the actual native terminal.
            f["send"](action="eval", label=account,
                      script="[...document.querySelectorAll('button')].find(b=>b.textContent==='I have saved these codes').click();")
            try:
                f["wait"]("show_entry_opened")
            finally:
                (f["root"] / "after-codes-ack.json").write_text(json.dumps({
                    "presentation": presentation_snapshot(f), "views": f["state"]()["views"],
                    "apps": w1_windows(f),
                }, indent=2))
            assert [w["snapshot"].get("sessionId") for w in w1_windows(f)] == ["replacement"]
            assert len([e for e in f["history"] if e.get("event") == "show_entry_opened"]) == 1
            assert f["state"]()["state"]["connection"]["committed"]["kind"] == "local"
            return
        f["send"](action="eval", script="[...document.querySelectorAll('button')].find(b=>b.textContent==='I have saved these codes').click();")
    if mode in ("consent", "consent_deny"):
        w1_dom(f, "[...document.querySelectorAll('[role=dialog] button')].some(b=>b.textContent==='Allow and connect')")
        assert w1_windows(f) == []
        (f["root"] / "consent-buttons.json").write_text(json.dumps(f["js"](
            "return [...document.querySelectorAll('[role=dialog] button')].map(b=>({text:b.textContent,disabled:b.disabled}));"
        ), indent=2))
        if mode == "consent_deny":
            # Account uses the Desktop locale resource, whose actual label is
            # "Decline"; the ordinary Web locale's "Don't allow" is unrelated.
            f["send"](action="eval", script="[...document.querySelectorAll('[role=dialog] button')].find(b=>b.textContent==='Decline').click();")
            try:
                reply = f["wait"]("reply", lambda e: e.get("action") == "decide_consent")
            finally:
                (f["root"] / "consent-final.json").write_text(json.dumps({
                    "presentation": presentation_snapshot(f), "state": f["state"]()["state"],
                    "apps": w1_windows(f),
                }, indent=2))
            assert reply["error"] == "consent_denied", reply
            assert not [e for e in f["history"] if e.get("event") == "show_entry_opened"]
            assert w1_windows(f) == []
            assert f["state"]()["state"]["connection"]["committed"]["kind"] == "local"
            return
        f["send"](action="eval", script="[...document.querySelectorAll('[role=dialog] button')].find(b=>b.textContent==='Allow and connect').click();")
        reply = f["wait"]("reply", lambda e: e.get("action") == "decide_consent")
        # A successful selection can retire this exact caller before its reply.
        # Its late IPC denial must not be "fixed" by weakening native admission.
        assert reply["error"] in (None, "untrusted_desktop_caller"), reply
    if bound:
        f["wait"]("show_entry_opened")
        windows = w1_windows(f)
        assert len(windows) == 1 and windows[0]["snapshot"]["sessionId"] == "fixture-session"
        assert f["js"]("return location.origin;", windows[0]["label"]) == "https://studio.avibe.bot"
        assert f["state"]()["state"]["connection"]["committed"]["instance_id"] == "studio"
        account_loads = [e for e in f["history"][entry_start:]
                         if e.get("event") == "loaded" and "view=account" in e.get("url", "")]
        assert len(account_loads) == 1, account_loads
        assert sum(e.get("event") == "show_entry_opened" for e in f["history"][entry_start:]) == 1
    else:
        eventually(f, lambda _: (active(f)["url"] or "").startswith(f["local_origin"]))
        assert w1_windows(f) == []
        assert f["state"]()["state"]["connection"]["committed"]["kind"] == "local"
    assert f["state"]()["state"]["account"]["status"] == "signed_in"
    assert not [e for e in f["history"] if e.get("event") == "show_entry_failed"]


def show_entry_outcome(f, start):
    """Observe the actual consumer terminal, including a wrong successful open."""
    eventually(f, lambda _: any(
        e.get("event") in ("show_entry_opened", "show_entry_failed")
        for e in f["history"][start:]
    ))
    return next(e for e in f["history"][start:]
                if e.get("event") in ("show_entry_opened", "show_entry_failed"))


@pytest.mark.parametrize("account_native", [{"shell": True, "actual_ui": True}], indirect=True)
@pytest.mark.parametrize("attempt", range(3))
def test_show_entry_returns_from_remote_to_paired_local_show(account_native, attempt):
    """F2: ordinary account selection, then an entry bound to discovered local ID."""
    f = account_native
    f["policy"]["paired"] = True
    f["identity"]["instances"] = [catalog_entry()]
    assert password(f)["ok"]
    dispatch(f, {"type": "select_instance", "instance_id": "studio"})
    eventually(f, lambda s: s["state"]["connection"]["committed"].get("instance_id") == "studio")
    assert active(f)["url"].startswith("https://studio.avibe.bot/")
    start = len(f["history"])
    show_entry_click(f, "paired-local-show", {"kind": "local", "instance_id": "local"})
    outcome = show_entry_outcome(f, start)
    state = f["state"]()["state"]
    (f["root"] / "paired-local-result.json").write_text(json.dumps({
        "outcome": outcome, "local": state["local"], "enrollment": state["enrollment"],
        "committed": state["connection"]["committed"],
    }, indent=2))
    assert outcome["event"] == "show_entry_opened", outcome
    assert state["connection"]["committed"]["instance_id"] == "local"
    window = w1_windows(f)[0]
    assert window["snapshot"]["sessionId"] == "paired-local-show"
    assert f["js"]("return location.origin;", window["label"]) == f["local_origin"]


@pytest.mark.parametrize("account_native", [{"shell": True, "actual_ui": True}], indirect=True)
def test_show_entry_account_cleanup_failure_blocks_until_retry_clears(account_native):
    """F4 (#6225): while account destruction keeps failing, clicks fail closed
    and open nothing; once the fault clears, the next click retries retirement,
    destroys the old account view, and only then opens the Show window."""
    f = account_native
    f["send"](action="escape")
    assert f["wait"]("escaped")["ok"]
    w1_dom(f, "[...document.querySelectorAll('button')].some(b=>b.textContent==='Apps')")
    f["present"]("account")
    account = active(f)["label"]
    # Existing archive-only fault seam fails the actual destroy_completed call,
    # before OS removal; this is not a mock Show result or a production change.
    w1_control(f, "fail", phase="account-destroy")
    start = len(f["history"])
    show_entry_click(f, "first")
    first = show_entry_outcome(f, start)
    assert first["event"] == "show_entry_failed", first
    assert any(e.get("event") == "account_destroy_failed" and e["label"] == account
               for e in f["history"][start:])
    assert account in [v["label"] for v in f["state"]()["views"]]
    # Re-arming the fault keeps the second click blocked while the view stays alive.
    w1_control(f, "fail", phase="account-destroy")
    start = len(f["history"])
    show_entry_click(f, "second")
    second = show_entry_outcome(f, start)
    assert second["event"] == "show_entry_failed", second
    assert any(e.get("event") == "account_destroy_failed" and e["label"] == account
               for e in f["history"][start:])
    assert account in [v["label"] for v in f["state"]()["views"]]
    assert w1_windows(f) == []
    # Once the fault clears, the third click retries retirement and opens.
    start = len(f["history"])
    show_entry_click(f, "third")
    third = show_entry_outcome(f, start)
    result = {"first": first, "second": second, "third": third, "account": account,
              "views": f["state"]()["views"], "apps": w1_windows(f)}
    (f["root"] / "account-cleanup-result.json").write_text(json.dumps(result, indent=2))
    assert third["event"] == "show_entry_opened", result
    assert account not in [v["label"] for v in result["views"]], result
    assert [w["snapshot"].get("sessionId") for w in result["apps"]] == ["third"], result


@pytest.mark.parametrize("account_native", [{"shell": True, "apps": True, "actual_ui": True}], indirect=True)
@pytest.mark.parametrize("mode", ["local", "public-local", "remote"])
def test_show_https_links_keep_subpage_reuse_and_instance_cookies(account_native, mode):
    """The shipping click listener, native owner and React frame consume the same URL."""
    f = account_native
    remote = mode == "remote"
    if remote:
        committed_remote(f)
    elif mode == "public-local":
        f["policy"].update(paired=True, public_access=True)
        f["send"](action="escape")
        assert f["wait"]("escaped")["ok"]
        # The full shell's readiness monitor performs this descriptor read.
        # The finite fixture has no background monitor.
        f["send"](action="app_control", operation="refresh-local")
        f["wait"]("local_descriptor_refreshed")
        assert f["state"]()["state"]["local"]["remote_access_url"] == "https://local.avibe.bot"
    else:
        f["send"](action="escape")
        assert f["wait"]("escaped")["ok"]
    origin = f["js"]("return location.origin;")
    link_origin = "https://local.avibe.bot" if mode == "public-local" else origin

    def click(url, modifiers=None):
        # Observe the native outcome directly; a JS-result wait can consume a
        # faster browser fallback event before the caller starts waiting for it.
        f["send"](action="eval", script="(()=>{const a=document.createElement('a');a.href="
                  + json.dumps(url) + ";a.target='_blank';"
                  "a.textContent='Show link';document.body.append(a);"
                  "a.dispatchEvent(new MouseEvent('click',{bubbles:true,cancelable:true,button:0,..."
                  + json.dumps(modifiers or {}) + "}));a.remove();})();")

    path = "/show/fixture-session/wake-routing?q=two#faces"
    click(link_origin + path)
    assert f["wait"]("app_launch_finished")["status"] == "opened"
    windows = w1_windows(f)
    assert len(windows) == 1
    label = windows[0]["label"]
    expected = origin + "/show/fixture-session/wake-routing?q=two&vibe-embed=1#faces"
    w1_dom(f, "document.querySelector('iframe')?.contentWindow?.location.href===" + json.dumps(expected), label)
    document = f["js"]("window.linkDocument=crypto.randomUUID();return window.linkDocument;", label)
    second = "/show/fixture-session/second?mode=full#end"
    click(link_origin + second)
    assert f["wait"]("app_launch_finished")["status"] == "opened"
    assert [window["label"] for window in w1_windows(f)] == [label]
    expected = origin + "/show/fixture-session/second?mode=full&vibe-embed=1#end"
    w1_dom(f, "document.querySelector('iframe')?.contentWindow?.location.href===" + json.dumps(expected), label)
    assert f["js"]("return window.linkDocument;", label) == document
    requests = [call for call in f["calls"] if call[1].startswith("/show/fixture-session/")]
    assert len(requests) >= 2
    for _, _, headers, _ in requests:
        assert ("__Host-vibe_remote_session=fixture" in headers.get("cookie", "")) == remote
        assert "account=synthetic" not in headers.get("cookie", "")

    shared = link_origin + "/p/public-one/chapter?q=2#faces"
    click(shared)
    assert f["wait"]("app_launch_finished")["status"] == "opened"
    shared_window = next(window for window in w1_windows(f) if window["snapshot"]["appId"] == "sharedshow")
    w1_dom(f, "Boolean(document.querySelector('#shared-route'))", shared_window["label"])
    assert f["js"]("return location.href;", shared_window["label"]) == shared
    assert f["js"]("return window.__AVIBE_APP_LAUNCH_PROTOCOL__ ?? null;", shared_window["label"]) is None
    assert len(w1_windows(f)) == 2
    other = "https://other.avibe.bot/show/other-session/"
    click(other)
    assert f["wait"]("external_browser_request")["url"] == other
    assert len(w1_windows(f)) == 2
    # Shared reuse navigates the existing window and keeps its original origin.
    shared_next = link_origin + "/p/public-one/second?view=full#end"
    click(shared_next)
    assert f["wait"]("app_launch_finished")["status"] == "opened"
    # The JS result probe navigates to a fixture scheme. Wait for the real
    # request first so the probe cannot cancel WebKit's pending navigation.
    deadline = time.monotonic() + 10
    while not any(call[1] == "/p/public-one/second?view=full" for call in f["calls"]):
        assert time.monotonic() < deadline, "shared reuse did not request the destination"
        time.sleep(.02)
    w1_dom(f, "location.href===" + json.dumps(shared_next), shared_window["label"])
    assert len(w1_windows(f)) == 2
    # Limited admission redirects remain server-owned. Hand the original /p
    # link to the browser rather than granting an external origin native access.
    f["policy"]["shared_admission"] = True
    limited = link_origin + "/p/limited-one/?invite=fixture#faces"
    click(limited)
    assert f["wait"]("external_browser_request")["url"] == limited
    shared_requests = [call for call in f["calls"] if call[1].startswith("/p/")]
    assert len(shared_requests) >= 3
    for _, _, headers, _ in shared_requests:
        assert ("__Host-vibe_remote_session=fixture" in headers.get("cookie", "")) == remote
        assert "account=synthetic" not in headers.get("cookie", "")
