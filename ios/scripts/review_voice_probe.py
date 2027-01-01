#!/usr/bin/env python3
"""Consent-gated App Review ASR check; credentials, cookies and response bodies stay in memory."""

from __future__ import annotations

import base64
from dataclasses import dataclass
from html.parser import HTMLParser
import http.client
import http.cookiejar
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import tempfile
import time
from urllib.error import HTTPError
from urllib.parse import parse_qs, urljoin, urlsplit
from urllib.request import HTTPCookieProcessor, HTTPRedirectHandler, ProxyHandler, Request, build_opener
import uuid
import warnings
import wave

EMAIL = "demo@avibe.bot"
EXPECTED = ("yellow", "flower")
PHRASE = "A yellow flower."
MAX_BODY = 4 * 1024 * 1024
MAX_WAV = 192_000
REDIRECTS = {302, 303, 307, 308}


@dataclass(frozen=True)
class Sites:
    account: str = "https://avibe.bot"
    instance: str = "https://demo-app.avibe.bot"
    providers: tuple[str, ...] = ("https://auth.avibe.bot", "https://mctppyrqmrjotgkrwdse.supabase.co")


@dataclass(frozen=True)
class Outcome:
    result: str
    detail: str
    http: int = 0
    chars: int = 0
    words_match: bool = False

    def line(self, ms: int) -> str:
        return (f"[rehearsal] step=voice_transcribe result={self.result} http={self.http} chars={self.chars} "
                f"words_match={'true' if self.words_match else 'false'} ms={ms} detail={self.detail}")


class ProbeFailure(Exception):
    def __init__(self, detail: str, http: int = 0):
        self.outcome = Outcome("failed", detail, http)


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def opener(jar=None):
    handlers = [NoRedirect(), ProxyHandler({})]
    if jar is not None:
        handlers.append(HTTPCookieProcessor(jar))
    return build_opener(*handlers)


class BrowserCookiePolicy(http.cookiejar.DefaultCookiePolicy):
    def set_ok(self, cookie, request):
        if cookie.name.lower().startswith("__host-") and (
            not cookie.secure or request.type not in self.secure_protocols or cookie.domain_specified
            or not cookie.path_specified or cookie.path != "/"
        ):
            return False
        return super().set_ok(cookie, request)


def cookie_jar():
    return http.cookiejar.CookieJar(BrowserCookiePolicy(
        strict_ns_domain=http.cookiejar.DefaultCookiePolicy.DomainStrictNonDomain,
    ))


def cookie_values(jar, request, name):
    """Use what CookieJar would actually send to this URL, not what it happens to store."""
    jar.add_cookie_header(request)
    fields = request.get_header("Cookie", "").split(";")
    values = [field.strip().partition("=") for field in fields]
    return [value for key, sep, value in values if key == name and sep]


def origin(parts):
    return f"{parts.scheme}://{parts.netloc}"


def unique_fields(pairs):
    data = {}
    for key, value in pairs:
        if key in data:
            raise ValueError
        data[key] = value
    return data


@dataclass
class Response:
    status: int
    headers: http.client.HTTPMessage
    body: bytes

    def json(self) -> dict:
        try:
            value = json.loads(self.body, object_pairs_hook=unique_fields)
        except (ValueError, RecursionError):
            raise ProbeFailure("protocol", self.status) from None
        if not isinstance(value, dict):
            raise ProbeFailure("protocol", self.status)
        return value


class Browser:
    """A small HTTP client for the normal App password and OIDC flow; no redirects or retries."""

    def __init__(self, sites: Sites):
        self.sites = sites
        self.jars = {site: cookie_jar() for site in (sites.account, sites.instance)}
        self.clients = {site: opener(jar) for site, jar in self.jars.items()}
        self.provider = opener()

    def request(self, url, *, body=None, headers=None, timeout=10, csrf=None) -> Response:
        dest = origin(urlsplit(url))
        client = self.clients.get(dest)
        if client is None:
            if dest not in self.sites.providers:
                raise ProbeFailure("protocol")
            client = self.provider  # No account or instance cookies at the password provider.
        request_headers = {"User-Agent": "Avibe-Review-Rehearsal/1", "Cache-Control": "no-store"}
        request_headers.update(headers or {})
        data = None
        if body is not None:
            data = json.dumps(body, separators=(",", ":")).encode()
            request_headers["Content-Type"] = "application/json"
        request = Request(url, data=data, headers=request_headers)
        if csrf is not None:
            # Validate again on the exact outgoing request, including expiry after synthesis.
            # add_cookie_header supplies the header the opener will actually send.
            if cookie_values(self.jars[dest], request, "vibe_csrf_token") != [csrf]:
                raise ProbeFailure("protocol")
            request.add_unredirected_header("X-Vibe-CSRF-Token", csrf)
        try:
            try:
                # cookiejar can warn with a traceback about malformed server cookies.
                with warnings.catch_warnings():
                    warnings.filterwarnings("ignore", category=UserWarning, module=r"http\.cookiejar")
                    response = client.open(request, timeout=timeout)
            except HTTPError as error:
                response = error
            with response:
                status = response.status
                if not 100 <= status <= 599:
                    raise ProbeFailure("protocol")
                payload = b"" if status in REDIRECTS else response.read(MAX_BODY + 1)
                if len(payload) > MAX_BODY:
                    raise ProbeFailure("protocol", status)
                return Response(status, response.headers, payload)
        except (OSError, http.client.HTTPException):
            raise ProbeFailure("network") from None


def expect(response: Response, *, stage: str) -> Response:
    status = response.status
    if 200 <= status < 300:
        return response
    if status == 429:
        raise ProbeFailure("rate_limited", status)
    if stage == "session" and status == 403 and response.json().get("error") == "two_factor_required":
        raise ProbeFailure("interaction_required", status)
    if stage in ("password", "callback", "session"):
        raise ProbeFailure("signin_failed", status)
    if stage == "oidc":
        raise ProbeFailure("oidc", status)
    raise ProbeFailure("http_error", status)


def required_string(data, key, status):
    value = data.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ProbeFailure("protocol", status)
    return value


def signin(browser: Browser, password: str) -> None:
    if not password:
        raise ProbeFailure("missing_password")
    account = browser.sites.account
    response = expect(browser.request(f"{account}/api/config/auth"), stage="config")
    cfg = response.json()
    provider, key = cfg.get("supabase_url"), cfg.get("supabase_anon_key")
    if (not isinstance(provider, str) or provider.rstrip("/") not in browser.sites.providers
            or not isinstance(key, str) or not re.fullmatch(r"[!-~]{1,4096}", key)):
        raise ProbeFailure("protocol", response.status)
    response = expect(browser.request(
        f"{provider.rstrip('/')}/auth/v1/token?grant_type=password",
        body={"email": EMAIL, "password": password},
        headers={"apikey": key, "Authorization": f"Bearer {key}", "Origin": account},
    ), stage="password")
    granted = response.json()
    tokens = {name: required_string(granted, name, response.status) for name in ("access_token", "refresh_token")}
    expect(browser.request(f"{account}/auth/callback", body=tokens, headers={"Origin": account}), stage="callback")
    response = expect(browser.request(f"{account}/api/mobile/session"), stage="session")
    session = response.json()
    identity = session.get("account")
    if not isinstance(identity, dict) or required_string(identity, "email", response.status).casefold() != EMAIL:
        raise ProbeFailure("signin_failed", response.status)
    # Start OIDC only for a currently advertised instance. The control-plane
    # denies revoked members and can retire their old OIDC grant on that page.
    instances = session.get("instances")
    if not isinstance(instances, list):
        raise ProbeFailure("protocol", response.status)
    instance = browser.sites.instance
    host = urlsplit(instance).netloc
    if sum(isinstance(row, dict) and row.get("host") == host and row.get("url") == instance for row in instances) != 1:
        raise ProbeFailure("instance_not_listed", response.status)


class NextRedirect(HTMLParser):
    """Next's streamed redirect can be followed; a consent form cannot."""

    def __init__(self):
        super().__init__()
        self.targets = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "meta" and attrs.get("id") == "__next-page-redirect" and (attrs.get("http-equiv") or "").lower() == "refresh":
            _, sep, target = (attrs.get("content") or "").partition(";url=")
            if sep and target:
                self.targets.append(target)


def redirect_target(response: Response, current: str, site: str, path: str, *, streamed=False) -> str:
    if response.status in REDIRECTS:
        targets = response.headers.get_all("Location") or []
    elif response.status == 200:
        parser = NextRedirect()
        if streamed:
            parser.feed(response.body.decode("utf-8", "replace"))
        targets = parser.targets
        if not targets:
            raise ProbeFailure("interaction_required", response.status)
    else:
        expect(response, stage="oidc")
        raise ProbeFailure("oidc", response.status)
    if len(targets) != 1 or any(ord(char) < 33 or ord(char) == 127 for char in targets[0]):
        raise ProbeFailure("oidc", response.status)
    try:
        url = urljoin(current, targets[0])
        parts = urlsplit(url)
    except ValueError:
        raise ProbeFailure("oidc", response.status) from None
    dest = origin(parts)
    if dest != site or parts.path != path or parts.fragment:
        if dest in {site, origin(urlsplit(current))} and (parts.path in {"/login", "/oauth/consent", "/oauth/authorize"}
                                                          or parts.path.startswith("/login/")):
            raise ProbeFailure("interaction_required", response.status)
        raise ProbeFailure("oidc", response.status)
    return url


def connect_instance(browser: Browser) -> None:
    account, instance = browser.sites.account, browser.sites.instance
    start = f"{instance}/auth/login?next=%2F"
    response = browser.request(start)
    authorize = redirect_target(response, start, account, "/oauth/authorize")
    args = parse_qs(urlsplit(authorize).query)
    state = args.get("state", [])
    if len(state) != 1 or args.get("redirect_uri") != [f"{instance}/auth/callback"]:
        raise ProbeFailure("oidc", response.status)
    # Whom avibe.bot has nothing to ask gets the code here, or by way of its consent page.
    page, response = authorize, browser.request(authorize)
    if not (response.headers.get("Location") or "").startswith(f"{instance}/auth/callback?"):
        consent = redirect_target(response, authorize, account, "/oauth/consent")
        page = redirect_target(browser.request(consent), consent, account, "/oauth/consent/finish", streamed=True)
        response = browser.request(page)
    callback = redirect_target(response, page, instance, "/auth/callback")
    query = parse_qs(urlsplit(callback).query)
    if query.get("state") != state or len(query.get("code", [])) != 1 or "error" in query:
        raise ProbeFailure("oidc", response.status)
    response = browser.request(callback)
    redirect_target(response, callback, instance, "/")
    cookies = cookie_values(browser.jars[instance], Request(f"{instance}/api/asr/status"), "__Host-vibe_remote_session")
    if len(cookies) != 1 or not cookies[0]:
        raise ProbeFailure("oidc", response.status)


def csrf_token(browser: Browser, target: str) -> str:
    instance = browser.sites.instance
    response = expect(browser.request(f"{instance}/api/csrf-token"), stage="csrf")
    token = required_string(response.json(), "csrf_token", response.status)
    if (not re.fullmatch(r"[!-~]{1,4096}", token)
            or cookie_values(browser.jars[instance], Request(target, method="POST"), "vibe_csrf_token") != [token]):
        raise ProbeFailure("protocol", response.status)
    return token


def synthesize(private_dir: Path) -> bytes:
    # Only fixed synthetic speech touches disk; never pass the password to the audio tools.
    try:
        with tempfile.TemporaryDirectory(prefix="voice-", dir=private_dir) as folder:
            aiff, wav = Path(folder) / "phrase.aiff", Path(folder) / "voice.wav"
            for cmd in (["/usr/bin/say", "-v", "Samantha", "-o", str(aiff), PHRASE],
                        ["/usr/bin/afconvert", "-f", "WAVE", "-d", "LEI16@16000", "-c", "1", str(aiff), str(wav)]):
                subprocess.run(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                               env={"PATH": "/usr/bin:/bin"}, check=True, timeout=12)
            with wav.open("rb") as file:
                audio = file.read(MAX_WAV + 1)
            with wave.open(str(wav), "rb") as file:
                if (file.getnchannels(), file.getsampwidth(), file.getframerate()) != (1, 2, 16_000) or file.getnframes() <= 0:
                    raise ProbeFailure("audio_failed")
            if len(audio) > MAX_WAV:
                raise ProbeFailure("audio_failed")
            return audio
    except (OSError, EOFError, subprocess.SubprocessError, wave.Error):
        raise ProbeFailure("audio_failed") from None


def run_probe(sites, password, make_audio) -> tuple[Outcome, str | None]:
    """A missing consent classification means no authenticated status read: stop before UI sign-in."""
    consent = None
    try:
        browser = Browser(sites)
        signin(browser, password)
        connect_instance(browser)
        status = expect(browser.request(f"{sites.instance}/api/asr/status"), stage="status")
        data = status.json()
        if data.get("consent") != "granted":
            # null also means lookup failed. Never arm a recording control on that evidence.
            consent = "declined" if data.get("consent") == "declined" else "unknown"
            return Outcome("skipped", "consent_not_granted", status.status), consent
        consent = "granted"
        if data.get("available") is not True:
            return Outcome("failed", "asr_unavailable", status.status), consent
        target = f"{sites.instance}/api/asr/transcribe"
        token = csrf_token(browser, target)
        response = browser.request(
            target, timeout=165, csrf=token,
            body={"data": base64.b64encode(make_audio()).decode("ascii"), "name": "voice.wav",
                  "mime": "audio/wav", "dictation_id": str(uuid.uuid4())},
            headers={"Origin": sites.instance},
        )
        # A server-side recheck protects this write if the grant was revoked after GET status.
        if response.status == 403 and response.json().get("error") == "voice_consent_required":
            return Outcome("skipped", "consent_not_granted", response.status), consent
        if response.status == 422 and response.json().get("error") == "transcription_empty":
            return Outcome("failed", "empty_transcript", response.status), consent
        expect(response, stage="transcribe")
        text = response.json().get("text")
        if not isinstance(text, str):
            raise ProbeFailure("protocol", response.status)
        text = text.strip()
        words = set(re.findall(r"[^\W_]+", text.casefold()))
        if not words:
            return Outcome("failed", "empty_transcript", response.status), consent
        chars = min(999, len(text))
        if not set(EXPECTED) <= words:
            return Outcome("failed", "words_mismatch", response.status, chars), consent
        return Outcome("passed", "ok", response.status, chars, True), consent
    except ProbeFailure as error:
        return error.outcome, consent
    except (ValueError, RecursionError, http.client.HTTPException):
        return Outcome("failed", "protocol"), consent


def _deadline(*_):
    raise ProbeFailure("timeout")


def main() -> int:
    start = time.monotonic()
    password = os.environ.pop("REHEARSAL_VOICE_PASSWORD", "")
    try:
        private_dir = Path(os.environ["PRIVATE_DIR"])
        signal.signal(signal.SIGALRM, _deadline)
        signal.setitimer(signal.ITIMER_REAL, 210)
        try:
            outcome, consent = run_probe(Sites(), password, lambda: synthesize(private_dir))
        finally:
            signal.setitimer(signal.ITIMER_REAL, 0)
    except ProbeFailure as error:
        outcome, consent = error.outcome, None
    except Exception:
        # No traceback or exception message may carry a URL, header, or body.
        outcome, consent = Outcome("failed", "internal"), None
    print(outcome.line(min(999_999, int((time.monotonic() - start) * 1000))), flush=True)
    # Preserve the private outcome even when handing off the consent bit fails.
    # The nonzero exit still bars UI login; a later scan may publish the voice row.
    if consent is None:
        return 1
    try:
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="ascii") as output:
            output.write(f"consent_state={consent}\n")
    except (KeyError, OSError):
        print("[rehearsal] voice_delivery=github_output", flush=True)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
