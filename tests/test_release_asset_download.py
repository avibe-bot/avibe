"""Release transport retries must not turn integrity or permanent failures into success.

The previous manifest reader failed on the first 504; the other script loops
had independent policies. Loopback HTTP covers real urllib status handling,
while a fake clock / interrupted stream makes timeout budgets deterministic.
"""

from __future__ import annotations

import hashlib
import io
import json
import threading
import urllib.error
import urllib.parse
import urllib.request
from functools import partial
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest

from scripts import release_asset_download as downloads
from scripts import show_runtime_manifest_asset as manifests
from tests.test_show_runtime_manifest_packaging import RELEASE_TAG, _load_prepare_script, _manifest


@pytest.fixture
def retry_clock(monkeypatch):
    clock = SimpleNamespace(now=0.0, sleeps=[])

    def sleep(delay):
        clock.sleeps.append(delay)
        clock.now += delay

    monkeypatch.setattr(downloads, "time", SimpleNamespace(monotonic=lambda: clock.now, sleep=sleep))
    monkeypatch.setattr(downloads.random, "uniform", lambda low, high: high)
    return clock


@pytest.fixture
def asset_server():
    state = SimpleNamespace(responses=[], requests=[], headers=[], routes={})
    real_urlopen = urllib.request.urlopen

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            state.requests.append(self.path)
            state.headers.append(dict(self.headers))
            if state.routes:
                replies = state.routes[self.path]
                reply = replies.pop(0) if len(replies) > 1 else replies[0]
            else:
                reply = state.responses.pop(0)
            status, body, *headers = reply
            self.send_response(status)
            self.send_header("Content-Length", str(len(body)))
            for name, value in (headers[0] if headers else {}).items():
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
    thread.start()
    state.origin = f"http://127.0.0.1:{server.server_port}"
    state.url = state.origin + "/asset"

    def opener(request, *, timeout):
        parsed = urllib.parse.urlparse(request.full_url)
        prefix = "/api" if parsed.hostname == "api.github.com" else "/browser"
        local = urllib.request.Request(state.origin + prefix + parsed.path, headers=request.headers)
        for name, value in request.unredirected_hdrs.items():
            local.add_unredirected_header(name, value)
        return real_urlopen(local, timeout=timeout)

    state.opener = opener
    try:
        yield state
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


@pytest.mark.parametrize("to_file", [False, True])
@pytest.mark.parametrize("status", [429, 500, 504, 599, 618, 400, 401, 403, 404, 408, 425])
def test_http_retries_only_transient_statuses(asset_server, retry_clock, tmp_path, to_file, status):
    asset_server.responses = [(status, b"unavailable"), (200, b"verified bytes")]
    target = tmp_path / "asset"

    def fetch():
        if to_file:
            downloads.download_to_path(asset_server.url, target)
            return target.read_bytes()
        return downloads.read_bytes(asset_server.url)

    if status == 429 or status >= 500:
        assert fetch() == b"verified bytes"
        assert len(asset_server.requests) == 2
        assert retry_clock.sleeps == [1.5]
    else:
        with pytest.raises(urllib.error.HTTPError) as error:
            fetch()
        assert error.value.code == status
        assert len(asset_server.requests) == 1
        assert retry_clock.sleeps == []
        assert not target.exists()


@pytest.mark.parametrize("message", ["secondary rate limit", "abuse detection mechanism"])
def test_secondary_api_limit_retries_within_server_and_local_budget(asset_server, retry_clock, message):
    asset_server.responses = [(403, message.encode(), {"Retry-After": "2"}), (200, b"complete")]
    assert downloads.read_bytes(asset_server.url) == b"complete"
    assert len(asset_server.requests) == 2 and retry_clock.sleeps == [2.0]


def test_long_server_rate_limit_is_not_retried_early(asset_server, retry_clock):
    asset_server.responses = [(429, b"slow down", {"Retry-After": "60"})]
    with pytest.raises(RuntimeError, match="retry budget"):
        downloads.read_bytes(asset_server.url)
    assert len(asset_server.requests) == 1 and retry_clock.sleeps == []


def test_persistent_504_stops_after_three_attempts(asset_server, retry_clock):
    asset_server.responses = [(504, b"unavailable")] * 3
    with pytest.raises(urllib.error.HTTPError, match="504"):
        downloads.read_bytes(asset_server.url)
    assert len(asset_server.requests) == 3
    assert retry_clock.sleeps == [1.5, 2.5]


@pytest.mark.parametrize("wrapped", [False, True])
@pytest.mark.parametrize("error_type", [ConnectionResetError, TimeoutError])
def test_connection_failures_retry_with_a_subminute_budget(retry_clock, wrapped, error_type):
    timeouts = []

    def opener(request, *, timeout):
        timeouts.append(timeout)
        retry_clock.now += timeout
        error = error_type("interrupted")
        raise urllib.error.URLError(error) if wrapped else error

    with pytest.raises((urllib.error.URLError, error_type)):
        downloads.read_bytes("https://example.invalid/asset", opener=opener)
    assert len(timeouts) == 3
    assert retry_clock.sleeps == [1.5, 2.5]
    assert 0 < min(timeouts) <= max(timeouts) <= 10
    assert retry_clock.now <= 30


def test_elapsed_window_prevents_another_attempt(retry_clock):
    calls = []

    def opener(request, *, timeout):
        calls.append(timeout)
        retry_clock.now += 45
        raise ConnectionResetError("failed after a long transfer")

    with pytest.raises(ConnectionResetError):
        downloads.read_bytes("https://example.invalid/asset", opener=opener)
    assert calls == [10]
    assert retry_clock.sleeps == []


@pytest.mark.parametrize("error", [PermissionError("denied"), urllib.error.URLError("bad certificate")])
def test_other_io_failures_do_not_retry(retry_clock, error):
    calls = []

    def opener(request, *, timeout):
        calls.append(request)
        raise error

    with pytest.raises(type(error)):
        downloads.read_bytes("https://example.invalid/asset", opener=opener)
    assert len(calls) == 1
    assert retry_clock.sleeps == []


def test_interrupted_stream_restarts_without_partial_bytes(monkeypatch, retry_clock, tmp_path):
    class Interrupted(io.BytesIO):
        def read(self, size=-1):
            if self.tell():
                raise ConnectionResetError("reset during body")
            return super().read(size)

    responses = [Interrupted(b"partial"), io.BytesIO(b"complete")]
    monkeypatch.setattr(downloads.urllib.request, "urlopen", lambda *args, **kwargs: responses.pop(0))
    target = tmp_path / "asset"
    downloads.download_to_path("https://example.invalid/asset", target)
    assert target.read_bytes() == b"complete"
    assert retry_clock.sleeps == [1.5]


def test_size_limit_is_not_retried_and_partial_file_is_removed(asset_server, retry_clock, tmp_path):
    asset_server.responses = [(200, b"oversized")]
    target = tmp_path / "asset"
    with pytest.raises(ValueError, match="size limit"):
        downloads.download_to_path(asset_server.url, target, max_bytes=3)
    assert len(asset_server.requests) == 1
    assert retry_clock.sleeps == []
    assert not target.exists()


@pytest.mark.parametrize("case", ["transient", "missing", "digest-mismatch"])
def test_manifest_consumer_retries_transport_but_never_integrity(asset_server, tmp_path, case):
    content = (json.dumps(_manifest()) + "\n").encode()
    url = f"https://github.com/avibe-bot/avibe/releases/download/{RELEASE_TAG}/show-runtime-manifest.json"
    digest = "0" * 64 if case == "digest-mismatch" else hashlib.sha256(content).hexdigest()
    release = json.dumps({
        "tag_name": RELEASE_TAG,
        "assets": [{"name": "show-runtime-manifest.json", "browser_download_url": url,
                    "digest": f"sha256:{digest}"}],
    }).encode()
    # The injected opener routes real requests to loopback without weakening the
    # production GitHub release identity or digest validation.
    asset_server.responses = [(200, release)]
    if case == "missing":
        asset_server.responses += [(404, b"missing")]
    else:
        asset_server.responses += [(504, b"unavailable"), (200, content)]

    def opener(request, *, timeout):
        return urllib.request.urlopen(asset_server.url, timeout=timeout)

    target = tmp_path / "manifest.json"
    target.write_bytes(b"previous verified manifest")
    if case == "missing":
        with pytest.raises(urllib.error.HTTPError, match="404"):
            manifests.prepare_manifest(target, release_tag=RELEASE_TAG, opener=opener)
        assert len(asset_server.requests) == 2
    elif case == "digest-mismatch":
        with pytest.raises(RuntimeError, match="digest mismatch"):
            manifests.prepare_manifest(target, release_tag=RELEASE_TAG, opener=opener)
        assert len(asset_server.requests) == 3
    else:
        assert manifests.prepare_manifest(target, release_tag=RELEASE_TAG, opener=opener) == _manifest()
        assert target.read_bytes() == content
        assert len(asset_server.requests) == 3
    if case != "transient":
        assert target.read_bytes() == b"previous verified manifest"


_LIST_URL = "https://api.github.com/repos/avibe-bot/avibe/releases?per_page=100&page=1"


@pytest.mark.parametrize("token", [None, "test-token"])
def test_releases_listing_auth_is_unredirected(asset_server, monkeypatch, token):
    if token:
        monkeypatch.setenv("GITHUB_TOKEN", token)
    else:
        monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    asset_server.responses = [(302, b"", {"Location": asset_server.origin + "/other"}), (200, b"[]")]
    assert downloads.read_bytes(_LIST_URL, opener=asset_server.opener) == b"[]"
    assert asset_server.requests == ["/api/repos/avibe-bot/avibe/releases", "/other"]
    assert asset_server.headers[0].get("Authorization") == (f"Bearer {token}" if token else None)
    assert "Authorization" not in asset_server.headers[1]


@pytest.mark.parametrize("reason,headers,body", [
    ("rate limit exceeded", {}, b""),
    ("Forbidden", {}, b'{"message":"API rate limit exceeded"}'),
    ("Forbidden", {"X-RateLimit-Remaining": "0"}, b""),
])
@pytest.mark.parametrize("token_sent", [False, True])
def test_manifest_cli_primary_limit_exits_with_one_safe_sentence(monkeypatch, tmp_path, reason, headers, body, token_sent):
    module = _load_prepare_script(monkeypatch)
    calls = []

    def opener(request, *, timeout):
        calls.append(request.full_url)
        raise urllib.error.HTTPError(request.full_url, 403, reason, headers, io.BytesIO(body))

    monkeypatch.setattr(module, "prepare_manifest", partial(module.prepare_manifest, opener=opener))
    monkeypatch.setattr("sys.argv", ["prepare", "--output", str(tmp_path / "manifest")])
    monkeypatch.setenv("GITHUB_TOKEN", "never-print-this" if token_sent else "")
    with pytest.raises(SystemExit) as error:
        module.main()
    assert error.value.code == (f"GitHub's API rate limit was reached (token sent: {token_sent}); "
                                "set GITHUB_TOKEN for this step or rerun it later.")
    assert calls == [_LIST_URL] and not (tmp_path / "manifest").exists()


@pytest.mark.parametrize("code,reason,headers,body,outcome", [
    (403, "Forbidden", {"X-RateLimit-Remaining": "0"}, b"", "primary"),
    (403, "rate limit exceeded", {}, b"", "primary"),
    (403, "Forbidden", {"Retry-After": "2", "X-RateLimit-Remaining": "0"}, b"secondary rate limit", "retry"),
    (403, "Forbidden", {"X-RateLimit-Remaining": "4999"}, b"permission denied", "forbidden"),
    (403, "Forbidden", {"Retry-After": "2", "X-RateLimit-Remaining": "4999"}, b'{"message":"please retry"}', "forbidden"),
    (429, "Too Many Requests", {"Retry-After": "2"}, b"secondary rate limit", "retry"),
    (429, "Too Many Requests", {"Retry-After": "2"}, b"", "retry"),
    (429, "Too Many Requests", {}, b"", "budget"),
    (500, "Internal Server Error", {}, b"", "retry"),
])
def test_direct_listing_only_translates_primary_403(retry_clock, monkeypatch, code, reason, headers, body, outcome):
    class ReadOnce(io.BytesIO):
        def read(self, size):
            assert not getattr(self, "already_read", False)
            self.already_read = True
            return super().read(size)

    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    error = urllib.error.HTTPError(_LIST_URL, code, reason, headers, ReadOnce(body))
    success = io.BytesIO(b"[]")
    responses = [error, success]

    def opener(request, *, timeout):
        assert request.full_url == _LIST_URL
        result = responses.pop(0)
        if isinstance(result, Exception):
            raise result
        return result

    def lookup():
        return downloads.read_bytes(_LIST_URL, opener=opener)

    if outcome == "retry":
        assert lookup() == b"[]" and not responses
        assert retry_clock.sleeps == ([2.0] if code != 500 else [1.5])
        return
    if outcome == "primary":
        with pytest.raises(downloads.GitHubApiRateLimit) as caught:
            lookup()
        assert str(caught.value) == ("GitHub's API rate limit was reached (token sent: False); "
                                     "set GITHUB_TOKEN for this step or rerun it later.")
    elif outcome == "budget":
        with pytest.raises(RuntimeError) as caught:
            lookup()
        assert str(caught.value) == f"GitHub rate limit exceeds the 30s retry budget; retry later: {error}"
    else:
        with pytest.raises(urllib.error.HTTPError) as caught:
            lookup()
        assert caught.value is error
    assert retry_clock.sleeps == [] and responses == [success]


def test_primary_403_from_a_redirect_is_not_a_direct_listing_failure(retry_clock):
    error = urllib.error.HTTPError(_LIST_URL + "&redirected", 403, "rate limit exceeded", {}, io.BytesIO())

    def opener(request, *, timeout):
        raise error

    with pytest.raises(urllib.error.HTTPError) as caught:
        downloads.read_bytes(_LIST_URL, opener=opener)
    assert caught.value is error and retry_clock.sleeps == []


_OWN_URL = f"https://github.com/avibe-bot/avibe/releases/download/{RELEASE_TAG}/show-runtime-manifest.json"
_API_LOOKUP = f"/api/repos/avibe-bot/avibe/releases/tags/{RELEASE_TAG}"
_API_ASSET = "/api/repos/avibe-bot/avibe/releases/assets/42"
_BROWSER = f"/browser/avibe-bot/avibe/releases/download/{RELEASE_TAG}/show-runtime-manifest.json"


def _api_routes(server, content=b"verified bytes", *, url=_OWN_URL):
    parts = urllib.parse.urlparse(url).path.split("/")
    repository = "/".join(parts[1:3])
    tag, name = (urllib.parse.unquote(part) for part in parts[5:])
    lookup = f"/api/repos/{repository}/releases/tags/{parts[5]}"
    api_asset = f"/api/repos/{repository}/releases/assets/42"
    browser = "/browser" + urllib.parse.urlparse(url).path
    asset = {"id": 42, "name": name, "browser_download_url": url,
             "digest": f"sha256:{hashlib.sha256(content).hexdigest()}"}
    release = json.dumps({"tag_name": tag, "assets": [asset]}).encode()
    server.routes = {
        lookup: [(200, release)],
        api_asset: [(200, content)],
        browser: [(504, b"browser route persistently unavailable")],
    }
    return asset


@pytest.mark.parametrize("url", [
    _OWN_URL,
    "https://github.com/BurntSushi/ripgrep/releases/download/15.2.0/ripgrep-15.2.0-x86_64-pc-windows-msvc.zip",
    "https://github.com/another/project/releases/download/release%2Fv1/tool%2Bwindows.zip",
], ids=["owned", "ripgrep", "encoded"])
@pytest.mark.parametrize("to_file", [False, True])
@pytest.mark.parametrize("reuse_metadata", [False, True])
def test_github_release_resolves_api_asset_without_touching_broken_browser(
    asset_server, retry_clock, tmp_path, monkeypatch, to_file, reuse_metadata, url,
):
    # A hardcoded repository prefix used to leave third-party GitHub releases
    # on a persistently failing browser path despite a healthy asset API.
    asset = _api_routes(asset_server, url=url)
    lookup, api_asset, _ = asset_server.routes
    metadata = asset if reuse_metadata else None
    monkeypatch.setenv("GITHUB_TOKEN", "test-github-token")
    if to_file:
        monkeypatch.setattr(downloads.urllib.request, "urlopen", asset_server.opener)
        target = tmp_path / "asset"
        downloads.download_to_path(url, target, release_asset=metadata)
        result = target.read_bytes()
    else:
        result = downloads.read_bytes(url, opener=asset_server.opener, release_asset=metadata)
    assert result == b"verified bytes"
    assert asset_server.requests == ([api_asset] if reuse_metadata else [lookup, api_asset])
    expected_accepts = ["application/octet-stream"] if reuse_metadata else [
        "application/vnd.github+json", "application/octet-stream",
    ]
    assert [headers["Accept"] for headers in asset_server.headers] == expected_accepts
    assert all(headers["Authorization"] == "Bearer test-github-token" for headers in asset_server.headers)
    assert retry_clock.sleeps == []


@pytest.mark.parametrize("mismatch", [False, True])
def test_manifest_reuses_release_api_metadata_and_still_checks_digest(asset_server, tmp_path, mismatch):
    content = (json.dumps(_manifest()) + "\n").encode()
    asset = _api_routes(asset_server, content)
    if mismatch:
        asset["digest"] = f"sha256:{'0' * 64}"
        asset_server.routes[_API_LOOKUP] = [(200, json.dumps({"tag_name": RELEASE_TAG, "assets": [asset]}).encode())]
    target = tmp_path / "manifest.json"
    target.write_bytes(b"previous verified manifest")
    if mismatch:
        with pytest.raises(RuntimeError, match="digest mismatch"):
            manifests.prepare_manifest(target, release_tag=RELEASE_TAG, opener=asset_server.opener)
        assert target.read_bytes() == b"previous verified manifest"
    else:
        assert manifests.prepare_manifest(target, release_tag=RELEASE_TAG, opener=asset_server.opener) == _manifest()
        assert target.read_bytes() == content
    # No duplicate metadata lookup and no browser fallback after valid API bytes,
    # even if the caller rejects those bytes on integrity grounds.
    assert asset_server.requests == [_API_LOOKUP, _API_ASSET]


@pytest.mark.parametrize("failure_path", [_API_LOOKUP, _API_ASSET])
@pytest.mark.parametrize("status", [403, 404, 429, 504])
def test_api_unavailable_falls_back_to_browser(asset_server, retry_clock, failure_path, status):
    _api_routes(asset_server)
    asset_server.routes[failure_path] = [(status, b"API unavailable")]
    asset_server.routes[_BROWSER] = [(200, b"verified bytes")]
    assert downloads.read_bytes(_OWN_URL, opener=asset_server.opener) == b"verified bytes"
    expected = [_API_LOOKUP] if failure_path == _API_LOOKUP else [_API_LOOKUP, _API_ASSET]
    assert asset_server.requests == expected + [_BROWSER]
    assert retry_clock.sleeps == []


@pytest.mark.parametrize("api_status", [404, 504])
def test_fallback_retries_do_not_repeat_permanent_api_errors(asset_server, retry_clock, api_status):
    _api_routes(asset_server)
    asset_server.routes[_API_ASSET] = [(api_status, b"API unavailable"), (200, b"verified bytes")]
    asset_server.routes[_BROWSER] = [(504, b"browser unavailable"), (200, b"verified bytes")]
    assert downloads.read_bytes(_OWN_URL, opener=asset_server.opener) == b"verified bytes"
    expected_last = _BROWSER if api_status == 404 else _API_ASSET
    assert asset_server.requests == [_API_LOOKUP, _API_ASSET, _BROWSER, expected_last]
    assert retry_clock.sleeps == [1.5]


@pytest.mark.parametrize("failure_path", [_API_LOOKUP, _API_ASSET])
def test_rate_limited_api_is_not_replayed_during_public_asset_retry(asset_server, retry_clock, failure_path):
    _api_routes(asset_server)
    asset_server.routes[failure_path] = [(403, b"secondary rate limit", {"Retry-After": "60"})]
    asset_server.routes[_BROWSER] = [(504, b"browser unavailable"), (200, b"verified bytes")]
    assert downloads.read_bytes(_OWN_URL, opener=asset_server.opener) == b"verified bytes"
    prefix = [_API_LOOKUP] if failure_path == _API_LOOKUP else [_API_LOOKUP, _API_ASSET]
    assert asset_server.requests == prefix + [_BROWSER, _BROWSER]
    assert retry_clock.sleeps == [1.5]


def test_api_and_browser_fallback_share_the_retry_time_budget(retry_clock):
    calls = []

    def opener(request, *, timeout):
        calls.append(request.full_url)
        retry_clock.now += timeout
        raise TimeoutError("network stalled")

    with pytest.raises(TimeoutError):
        downloads.read_bytes(_OWN_URL, opener=opener)
    assert any("api.github.com" in url for url in calls)
    assert _OWN_URL in calls
    assert retry_clock.now <= 30


def test_api_size_failure_does_not_fall_back(asset_server, retry_clock, monkeypatch, tmp_path):
    _api_routes(asset_server)
    monkeypatch.setattr(downloads.urllib.request, "urlopen", asset_server.opener)
    target = tmp_path / "asset"
    with pytest.raises(ValueError, match="size limit"):
        downloads.download_to_path(_OWN_URL, target, max_bytes=3)
    assert asset_server.requests == [_API_LOOKUP, _API_ASSET]
    assert not target.exists()
    assert retry_clock.sleeps == []


@pytest.mark.parametrize("url", [
    _OWN_URL,
    "https://github.com/BurntSushi/ripgrep/releases/download/15.2.0/tool.zip",
], ids=["owned", "ripgrep"])
def test_api_credentials_are_not_forwarded_to_asset_storage(asset_server, monkeypatch, url):
    _api_routes(asset_server, url=url)
    lookup, api_asset, _ = asset_server.routes
    monkeypatch.setenv("GITHUB_TOKEN", "test-github-token")
    asset_server.routes[api_asset] = [(302, b"", {"Location": asset_server.origin + "/storage"})]
    asset_server.routes["/storage"] = [(200, b"verified bytes")]
    assert downloads.read_bytes(url, opener=asset_server.opener) == b"verified bytes"
    assert asset_server.requests == [lookup, api_asset, "/storage"]
    assert asset_server.headers[1]["Authorization"] == "Bearer test-github-token"
    assert "Authorization" not in asset_server.headers[2]


@pytest.mark.parametrize("url", [
    "https://downloads.example/other/repo/releases/download/v1/tool.zip",
    "https://github.com.example/other/repo/releases/download/v1/tool.zip",
    "https://github.com@downloads.example/other/repo/releases/download/v1/tool.zip",
    "https://github.com/other/repo/archive/refs/tags/v1.zip",
])
def test_other_urls_keep_plain_retry_without_api_credentials(asset_server, retry_clock, monkeypatch, url):
    monkeypatch.setenv("GITHUB_TOKEN", "test-github-token")
    path = "/browser" + urllib.parse.urlparse(url).path
    asset_server.routes[path] = [(504, b"unavailable"), (200, b"verified bytes")]
    assert downloads.read_bytes(url, opener=asset_server.opener) == b"verified bytes"
    assert asset_server.requests == [path, path]
    assert all("Authorization" not in headers for headers in asset_server.headers)
    assert retry_clock.sleeps == [1.5]


def test_direct_download_retries_618_twice_then_succeeds(asset_server, capsys):
    asset_server.responses = [
        (618, b"jwt:expired"),
        (618, b"jwt:expired"),
        (200, b"verified bytes"),
    ]
    sleeps: list[float] = []
    assert downloads.fetch_url_bytes(asset_server.url, sleep=sleeps.append) == b"verified bytes"
    assert len(asset_server.requests) == 3
    assert sleeps == [2.0, 6.0]
    assert capsys.readouterr().err.splitlines() == [
        "download retry 1/2: HTTP 618",
        "download retry 2/2: HTTP 618",
    ]


@pytest.mark.parametrize("status", [400, 401, 403, 404])
def test_direct_download_4xx_fails_at_once(asset_server, capsys, status):
    asset_server.responses = [(status, b"nope"), (200, b"unused")]
    sleeps: list[float] = []
    with pytest.raises(urllib.error.HTTPError) as error:
        downloads.fetch_url_bytes(asset_server.url, sleep=sleeps.append)
    assert error.value.code == status
    assert len(asset_server.requests) == 1
    assert sleeps == []
    assert capsys.readouterr().err == ""


def test_direct_download_three_618_fails_with_last_error(asset_server, capsys):
    asset_server.responses = [(618, b"jwt:expired")] * 3
    sleeps: list[float] = []
    with pytest.raises(urllib.error.HTTPError) as error:
        downloads.fetch_url_bytes(asset_server.url, sleep=sleeps.append)
    assert error.value.code == 618
    assert len(asset_server.requests) == 3
    assert sleeps == [2.0, 6.0]
    assert capsys.readouterr().err.splitlines() == [
        "download retry 1/2: HTTP 618",
        "download retry 2/2: HTTP 618",
    ]


@pytest.mark.parametrize("error", [
    TimeoutError("timed out"),
    ConnectionResetError("reset"),
    urllib.error.URLError(TimeoutError("wrapped timeout")),
    urllib.error.URLError(ConnectionResetError("wrapped reset")),
])
def test_direct_download_retries_timeout_and_connection_reset(capsys, error):
    calls = 0

    def opener(request, *, timeout):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise error
        return io.BytesIO(b"ok")

    sleeps: list[float] = []
    assert downloads.fetch_url_bytes("https://example.invalid/asset", opener=opener, sleep=sleeps.append) == b"ok"
    assert calls == 2
    assert sleeps == [2.0]
    expected_name = type(error.reason).__name__ if isinstance(error, urllib.error.URLError) else type(error).__name__
    assert capsys.readouterr().err.splitlines() == [f"download retry 1/2: {expected_name}"]


@pytest.mark.parametrize("case", ["618-then-ok", "404", "checksum-mismatch", "three-618"])
def test_prepare_iroh_app_download_retry_and_integrity_contract(asset_server, monkeypatch, capsys, case):
    import importlib.util
    import time as stdlib_time
    from pathlib import Path

    script = Path(__file__).resolve().parents[1] / "ios" / "scripts" / "prepare_iroh_app.py"
    spec = importlib.util.spec_from_file_location("prepare_iroh_app_test", script)
    module = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(module)

    payload = b"pinned-iroh-bytes"
    digest = hashlib.sha256(payload).hexdigest()
    item = {
        "url": asset_server.url,
        "size": len(payload),
        "sha256": "0" * 64 if case == "checksum-mismatch" else digest,
    }
    sleeps: list[float] = []
    monkeypatch.setattr(stdlib_time, "sleep", sleeps.append)

    if case == "618-then-ok":
        asset_server.responses = [(618, b"jwt:expired"), (618, b"jwt:expired"), (200, payload)]
        assert module.download(item, limit=1024) == payload
        assert len(asset_server.requests) == 3
        assert sleeps == [2.0, 6.0]
        assert capsys.readouterr().err.splitlines() == [
            "download retry 1/2: HTTP 618",
            "download retry 2/2: HTTP 618",
        ]
    elif case == "404":
        asset_server.responses = [(404, b"missing"), (200, payload)]
        with pytest.raises(urllib.error.HTTPError) as error:
            module.download(item, limit=1024)
        assert error.value.code == 404
        assert len(asset_server.requests) == 1
        assert sleeps == []
    elif case == "checksum-mismatch":
        asset_server.responses = [(200, payload), (200, payload)]
        with pytest.raises(ValueError, match="checksum differs"):
            module.download(item, limit=1024)
        assert len(asset_server.requests) == 1
        assert sleeps == []
    else:
        asset_server.responses = [(618, b"jwt:expired")] * 3
        with pytest.raises(urllib.error.HTTPError) as error:
            module.download(item, limit=1024)
        assert error.value.code == 618
        assert len(asset_server.requests) == 3
        assert sleeps == [2.0, 6.0]
