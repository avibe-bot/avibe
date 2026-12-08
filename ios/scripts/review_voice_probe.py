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


def cookie_jar():
    return http.cookiejar.CookieJar(http.cookiejar.DefaultCookiePolicy(
        strict_ns_domain=http.cookiejar.DefaultCookiePolicy.DomainStrictNonDomain,
    ))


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

    def request(self, url, *, body=None, headers=None, timeout=10) -> Response:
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
    identity = response.json().get("account")
    if not isinstance(identity, dict) or required_string(identity, "email", response.status).casefold() != EMAIL:
        raise ProbeFailure("signin_failed", response.status)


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
    consent = redirect_target(browser.request(authorize), authorize, account, "/oauth/consent")
    finish = redirect_target(browser.request(consent), consent, account, "/oauth/consent/finish", streamed=True)
    response = browser.request(finish)
    callback = redirect_target(response, finish, instance, "/auth/callback")
    query = parse_qs(urlsplit(callback).query)
    if query.get("state") != state or len(query.get("code", [])) != 1 or "error" in query:
        raise ProbeFailure("oidc", response.status)
    response = browser.request(callback)
    redirect_target(response, callback, instance, "/")
    if not any(c.name == "__Host-vibe_remote_session" and c.value and not c.is_expired()
               for c in browser.jars[instance]):
        raise ProbeFailure("oidc", response.status)


def csrf_token(browser: Browser) -> str:
    instance = browser.sites.instance
    response = expect(browser.request(f"{instance}/api/csrf-token"), stage="csrf")
    token = required_string(response.json(), "csrf_token", response.status)
    if (not re.fullmatch(r"[!-~]{1,4096}", token)
            or not any(c.name == "vibe_csrf_token" and c.value == token and not c.is_expired()
                       for c in browser.jars[instance])):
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
            consent = "not_granted" if "consent" in data and data["consent"] in (None, "declined") else "unknown"
            return Outcome("skipped", "consent_not_granted", status.status), consent
        consent = "granted"
        if data.get("available") is not True:
            return Outcome("failed", "asr_unavailable", status.status), consent
        token = csrf_token(browser)
        response = browser.request(
            f"{sites.instance}/api/asr/transcribe", timeout=165,
            body={"data": base64.b64encode(make_audio()).decode("ascii"), "name": "voice.wav",
                  "mime": "audio/wav", "dictation_id": str(uuid.uuid4())},
            headers={"Origin": sites.instance, "X-Vibe-CSRF-Token": token},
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
        if consent is not None:
            with open(os.environ["GITHUB_OUTPUT"], "a", encoding="ascii") as output:
                output.write(f"consent_state={consent}\n")
    except ProbeFailure as error:
        outcome, consent = error.outcome, None
    except Exception:
        # No traceback or exception message may carry a URL, header, or body.
        outcome, consent = Outcome("failed", "internal"), None
    print(outcome.line(min(999_999, int((time.monotonic() - start) * 1000))), flush=True)
    # Authentication/interaction failures block the second login. After a trusted
    # status read, the final report can fail ASR independently of the UI path.
    return int(consent is None)


if __name__ == "__main__":
    raise SystemExit(main())
