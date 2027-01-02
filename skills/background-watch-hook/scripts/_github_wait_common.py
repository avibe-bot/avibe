#!/usr/bin/env python3
"""Shared helpers for GitHub polling waiters."""

from __future__ import annotations

import gzip
import http.client
import json
import math
import os
import random
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Generic, Iterator, TypeVar

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows has no flock
    fcntl = None  # type: ignore[assignment]


RETRY_EXIT_CODE = 75
# Cycle completed, nothing worth waking the Agent for. `vibe watch` records the
# cycle and ends or re-arms without creating a follow-up run.
#
# The code alone is not enough: 64 is BSD `sysexits` EX_USAGE, so a watched command
# that rejects its own arguments exits with it and must keep failing loudly. `vibe
# watch` reads a quiet cycle only when the marker is on the waiter's output too, so
# always exit through `no_event()` rather than returning the bare code.
NO_EVENT_EXIT_CODE = 64
NO_EVENT_MARKER = "avibe-watch: no-event"
# Managed stateless polling contract shared with ``core.watch_protocol``: when
# ``POLL_WAIT_ENV == "1"``, a waiter with durable on-disk cursors may emit a
# whole stderr line ``avibe-watch: poll-wait <seconds>`` and exit 75 instead of
# holding Python processes in memory between polls.
POLL_WAIT_ENV = "AVIBE_WATCH_POLL_WAIT"
POLL_WAIT_PREFIX = "avibe-watch: poll-wait "
HTTP_CACHE_VERSION = 1
HTTP_CACHE_MAX_ENTRIES = 64
HTTP_CACHE_MAX_JSON_BYTES = 2 * 1024 * 1024
# `vibe watch` names the watch a waiter is a cycle of here. A waiter that keeps
# per-watch state on disk should own that state by this id, so two identically
# configured watches cannot silently share one file. Absent for a manual run.
WATCH_ID_ENV = "AVIBE_WATCH_ID"
# How many event reports from this watch `vibe watch` has durably queued as a
# follow-up, or empty for none. Flushing stdout proves nothing: the supervisor only
# sees the output once the process has exited, so a waiter that stages the cursors
# covering a reported event records this value with them and a later cycle promotes
# them only if the value has since CHANGED. Treat it as opaque and compare it, nothing
# more. The supervisor bumps it in the same transaction as the follow-up and keeps it
# out of the lifecycle fields a resume resets, so the answer is still there after a
# restart, or when a `once` watch is resumed long after its one report. Absent for a
# manual run, where printing IS the delivery.
LAST_DELIVERY_ENV = "AVIBE_WATCH_LAST_DELIVERY"
# Socket timeout for one GitHub request. Callers that have their own deadline need
# this to size a request budget: a waiter with 20s left cannot afford a fetch that
# is allowed to block for 30.
REQUEST_TIMEOUT_SECONDS = 30
# How to authenticate, for every waiter's refusal. On macOS the GitHub CLI keeps
# its token in the Keychain, which an Avibe running outside the user's desktop
# session cannot read: `gh` then reports the token as invalid and no token is
# found here, although nothing is wrong with the sign-in. So the session is
# checked before anyone is told to sign in again.
AUTHENTICATION_HINT = (
    "Set GITHUB_TOKEN/GH_TOKEN or run 'gh auth login'. On macOS, run 'vibe doctor' first: "
    "if it reports a login-session warning, repair that instead, because signing in again does not help."
)
RETRYABLE_HTTP_STATUS_CODES = {408, 429, 500, 502, 503, 504}
INITIAL_REQUEST_MAX_ATTEMPTS = 3
MAX_QUOTA_WAIT = 65 * 60
DEFAULT_QUOTA_WAIT = 60
INITIAL_REQUEST_BACKOFF_SECONDS = 1.0
NOT_MODIFIED_STATUS = 304
# GitHub compares timestamps at one-second resolution, and a bot that posts a
# review as a batch stamps several comments within the same second. Rewinding the
# `since` filter re-fetches the newest item or two, which the id cursors then
# drop, rather than risking a sibling that lands on the boundary second.
SINCE_REWIND_SECONDS = 2

_MISSING = object()
_request_deadline: ContextVar[float] = ContextVar("github_request_deadline", default=math.inf)
_T = TypeVar("_T")


class GitHubRequestError(RuntimeError):
    """Base class for failures classified at the GitHub request boundary."""

    retryable = False
    exit_code = 1

    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


class GitHubTransientError(GitHubRequestError):
    """A network or retryable HTTP failure that a bounded waiter may retry."""

    retryable = True


class GitHubRateLimit(GitHubTransientError):
    def __init__(self, code: int, primary: float, secondary: int) -> None:
        kind = "secondary" if secondary else "primary"
        super().__init__(f"GitHub HTTP {code} {kind} rate limit", status_code=code)
        self.primary = primary
        self.secondary = secondary


class GitHubRequestTimeout(GitHubRequestError):
    exit_code = 124


def _quota_error(code: int, headers: Any, *, secondary: bool, rate_limited: bool = False) -> GitHubRateLimit | None:
    headers = {k.lower(): v for k, v in (headers or {}).items()}
    primary_wait = 0.0
    if headers.get("x-ratelimit-remaining", "").strip() == "0":
        try:
            until_reset = int(headers.get("x-ratelimit-reset", "")) - time.time()
        except (ValueError, OverflowError):
            until_reset = 0
        primary_wait = until_reset + random.uniform(1, 5) if until_reset > 0 else DEFAULT_QUOTA_WAIT

    retry_after = headers.get("retry-after")
    secondary_wait = 0
    if secondary or retry_after is not None or (not primary_wait and (code == 429 or rate_limited)):
        try:
            secondary_wait = int(retry_after or "")
        except ValueError:
            pass
        if secondary_wait <= 0:
            secondary_wait = DEFAULT_QUOTA_WAIT
    if primary_wait or secondary_wait:
        return GitHubRateLimit(code, primary_wait, secondary_wait)
    return None


def _request_timeout() -> float:
    deadline = _request_deadline.get()
    if deadline == math.inf:
        return REQUEST_TIMEOUT_SECONDS
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise GitHubRequestTimeout("Timed out during GitHub request")
    return min(remaining, REQUEST_TIMEOUT_SECONDS)


class GitHubTerminalError(GitHubRequestError):
    """A terminal GitHub failure that must stop the waiter."""


class GitHubProtocolError(GitHubTerminalError):
    """A successful response that violates the expected GitHub contract."""


class InitialRequestRetriesExhausted(GitHubTerminalError):
    """A bounded initial GitHub request exhausted its transient retries."""


class GitHubRequestResult(Generic[_T]):
    """One classified request outcome; callers never catch request exceptions."""

    __slots__ = ("error", "value")

    def __init__(
        self,
        *,
        value: _T | None = None,
        error: GitHubRequestError | None = None,
    ) -> None:
        self.value = value
        self.error = error

    @property
    def succeeded(self) -> bool:
        return self.error is None


def _classify_github_exception(
    err: Exception,
    *,
    unauthenticated: bool = False,
) -> GitHubRequestError:
    if isinstance(err, GitHubRequestError):
        return err
    if isinstance(err, urllib.error.HTTPError):
        code = int(err.code)
        reason = str(err.reason)
        if unauthenticated and code in {403, 429}:
            return GitHubTerminalError(
                f"GitHub unauthenticated polling hit a rate limit. {AUTHENTICATION_HINT}",
                status_code=code,
            )
        if code in {403, 429}:
            try:
                secondary = b"secondary rate limit" in err.read(8192).lower()
            except (OSError, http.client.HTTPException):
                secondary = False
            limited = _quota_error(code, err.headers, secondary=secondary)
            if limited is not None:
                return limited
        error_type = GitHubTransientError if code in RETRYABLE_HTTP_STATUS_CODES else GitHubTerminalError
        return error_type(f"GitHub HTTP {code} {reason}", status_code=code)
    if isinstance(err, (urllib.error.URLError, TimeoutError, ConnectionError, OSError)):
        reason = str(getattr(err, "reason", err))
        return GitHubTransientError(f"GitHub network failure: {reason}")
    # `http.client` raises `HTTPException`, not `OSError`, when the transport
    # breaks mid-body: a large PR truncated by the peer surfaces as
    # `IncompleteRead`. It is a network failure like any other, and classifying it
    # terminal killed managed waits on a connection glitch they should have
    # simply re-polled through.
    if isinstance(err, http.client.HTTPException):
        return GitHubTransientError(f"GitHub network failure: {type(err).__name__}: {err}")
    return GitHubTerminalError(
        f"Unexpected GitHub request failure ({type(err).__name__}): {err}"
    )


def github_request(
    operation: Callable[[], _T],
    *,
    unauthenticated: bool = False,
    quota_deadline: float | None = None,
) -> GitHubRequestResult[_T]:
    """Retry quota failures in place up to the monotonic deadline (None: no wait).

    Unbounded watches pass infinity. Settle probes leave waiting disabled: a
    report already in hand must not be delayed by quota recovery.
    """
    multiplier = 1
    deadline = math.inf if quota_deadline is None else quota_deadline
    while True:
        budget = _request_deadline.set(deadline)
        try:
            _request_timeout()  # Includes outer startup retries and successive viewer/state reads.
            value = operation()
            _request_timeout()  # Reject a late snapshot, even after the final page.
            return GitHubRequestResult(value=value)
        except Exception as err:  # noqa: BLE001 - this is the classification boundary
            if deadline != math.inf and time.monotonic() >= deadline:
                return GitHubRequestResult(error=GitHubRequestTimeout("Timed out during GitHub request"))
            error = _classify_github_exception(err, unauthenticated=unauthenticated)
        finally:
            _request_deadline.reset(budget)
        if not isinstance(error, GitHubRateLimit) or quota_deadline is None:
            return GitHubRequestResult(error=error)
        delay = min(MAX_QUOTA_WAIT, max(error.primary, error.secondary * multiplier))
        multiplier = min(MAX_QUOTA_WAIT, multiplier * 2) if error.secondary else 1
        remaining = max(0.0, quota_deadline - time.monotonic())
        print(f"{error}; waiting {min(delay, remaining):.1f}s", file=sys.stderr)
        time.sleep(min(delay, remaining))
        if delay >= remaining or time.monotonic() >= quota_deadline:
            return GitHubRequestResult(error=GitHubRequestTimeout("Timed out waiting for GitHub rate limit reset"))


def retry_initial_request(
    operation: Callable[[], _T],
    *,
    description: str,
    unauthenticated: bool = False,
    quota_deadline: float | None = None,
) -> GitHubRequestResult[_T]:
    """Retry initial network and retryable HTTP failures with bounded backoff."""

    for attempt in range(1, INITIAL_REQUEST_MAX_ATTEMPTS + 1):
        result = github_request(operation, unauthenticated=unauthenticated, quota_deadline=quota_deadline)
        if result.succeeded or result.error is None or not result.error.retryable:
            return result
        failure = str(result.error)

        if attempt == INITIAL_REQUEST_MAX_ATTEMPTS:
            return GitHubRequestResult(
                error=InitialRequestRetriesExhausted(
                    f"{description} failed after {INITIAL_REQUEST_MAX_ATTEMPTS} attempts: {failure}"
                )
            )
        delay = INITIAL_REQUEST_BACKOFF_SECONDS * (2 ** (attempt - 1))
        if quota_deadline is not None:
            delay = min(delay, max(0.0, quota_deadline - time.monotonic()))
        print(
            f"Transient {description} failure on attempt {attempt}/{INITIAL_REQUEST_MAX_ATTEMPTS}: "
            f"{failure}; retrying in {delay:.1f}s",
            file=sys.stderr,
        )
        time.sleep(delay)

    return GitHubRequestResult(error=GitHubTerminalError("unreachable request state"))


def no_event(summary: str = "") -> int:
    """End the cycle with nothing to report, and say so where the watch can see it.

    The summary goes to stderr so it stays in the watch log: it is the only record
    of what the waiter saw and chose not to forward, and no Agent turn carries it.
    """

    if summary:
        print(summary, file=sys.stderr)
    print(NO_EVENT_MARKER, file=sys.stderr)
    return NO_EVENT_EXIT_CODE


def get_token() -> str | None:
    for env_name in ("GH_TOKEN", "GITHUB_TOKEN"):
        value = os.environ.get(env_name)
        if value:
            return value

    gh_path = shutil.which("gh")
    if not gh_path:
        return None

    try:
        result = subprocess.run(
            [gh_path, "auth", "token"],
            check=True,
            capture_output=True,
            text=True,
        )
    except Exception:
        return None
    token = result.stdout.strip()
    return token or None


def min_interval_for_unauthenticated(
    requests_per_poll: int,
    *,
    bootstrap_requests: int = 0,
) -> float:
    recurring_requests = max(requests_per_poll, 1)
    hourly_budget = max(1, 60 - max(bootstrap_requests, 0))
    return float(max(60, math.ceil((3600 * recurring_requests) / hourly_budget)))


class ResponseCache:
    """Per-URL ETag cache for conditional REST reads.

    Authorized 304 responses save primary REST quota, not secondary limits
    or the separate GraphQL cost.

    Stateless managed waiters optionally persist only the entries touched in the
    latest cycle via ``load_file`` / ``save_file`` so cross-cycle polls keep 304
    revalidation after releasing the waiter process between intervals.
    """

    __slots__ = ("_entries", "_touched", "revalidated", "downloaded", "_low_core_until", "_empty_core_until")

    def __init__(self) -> None:
        self._entries: dict[str, tuple[str, Any]] = {}
        self._touched: set[str] = set()
        self.revalidated = 0
        self.downloaded = 0
        self._low_core_until = 0
        self._empty_core_until = 0

    def observe_quota(self, headers: Any) -> None:
        # Take the most constrained valid reading in this poll. Do not persist
        # quota hints or issue a separate request for them.
        fields = {k.lower(): v for k, v in (headers or {}).items()}
        if fields.get("x-ratelimit-resource") != "core":
            return
        try:
            limit = int(fields["x-ratelimit-limit"])
            remaining = int(fields["x-ratelimit-remaining"])
            reset = int(fields["x-ratelimit-reset"])
        except (KeyError, TypeError, ValueError):
            return
        if limit > 0 and 0 <= remaining * 4 <= limit and 0 < reset - time.time() <= MAX_QUOTA_WAIT:
            self._low_core_until = max(self._low_core_until, reset)
            if remaining == 0:
                self._empty_core_until = max(self._empty_core_until, reset)

    def quiet_interval(self, interval: float) -> float:
        # Leave the last quarter of a shared hourly bucket more room for
        # interactive requests; never shorten a caller's longer interval.
        now = time.time()
        if self._empty_core_until > now:
            return max(interval, 120.0, self._empty_core_until - now + random.uniform(1, 5))
        return max(interval, 120.0) if self._low_core_until > now else interval

    def etag_for(self, url: str) -> str | None:
        entry = self._entries.get(url)
        if entry is not None:
            self._touched.add(url)
            return entry[0]
        return None

    def store(self, url: str, etag: str, payload: Any) -> None:
        self._entries[url] = (etag, payload)
        self._touched.add(url)

    def evict(self, url: str) -> None:
        self._entries.pop(url, None)
        self._touched.discard(url)

    def payload_for(self, url: str) -> Any:
        entry = self._entries.get(url)
        return _MISSING if entry is None else entry[1]

    def load_file(
        self,
        path: Path | None,
        *,
        owner: str | None = None,
        token_fingerprint: str | None = None,
    ) -> None:
        """Load persisted ETag entries for this watch/token; ignore any cache fault."""
        if path is None:
            return
        try:
            if path.stat().st_size > HTTP_CACHE_MAX_JSON_BYTES:
                return
            with gzip.open(path, "rb") as gz:
                raw = gz.read(HTTP_CACHE_MAX_JSON_BYTES + 1)
            if len(raw) > HTTP_CACHE_MAX_JSON_BYTES:
                return
            data = json.loads(raw.decode("utf-8"))
        except Exception:
            return
        if not isinstance(data, dict) or data.get("version") != HTTP_CACHE_VERSION:
            return
        if data.get("owner") != (owner or "") or data.get("token_fingerprint") != (token_fingerprint or ""):
            return
        entries = data.get("entries")
        if not isinstance(entries, dict):
            return
        for url, pair in list(entries.items())[:HTTP_CACHE_MAX_ENTRIES]:
            if isinstance(url, str) and isinstance(pair, list) and len(pair) == 2 and isinstance(pair[0], str):
                self._entries[url] = (pair[0], pair[1])

    def save_file(
        self,
        path: Path | None,
        *,
        owner: str | None = None,
        token_fingerprint: str | None = None,
    ) -> None:
        """Atomically persist only ETag entries touched in this cycle (best effort)."""
        if path is None:
            return
        candidates: list[tuple[int, str, list[Any]]] = []
        for url in self._touched:
            entry = self._entries.get(url)
            if entry is None:
                continue
            pair = [entry[0], entry[1]]
            try:
                size = len(json.dumps({url: pair}, separators=(",", ":")).encode("utf-8"))
            except Exception:
                continue
            candidates.append((size, url, pair))
        if not candidates:
            self.remove_file(path)
            return
        # Keep smallest touched entries first when a mega-PR overflows the cache
        # byte budget so small endpoints (/pulls/N, /reactions, /runs) still get 304.
        candidates.sort(key=lambda item: (item[0], item[1]))
        header_overhead = len(
            json.dumps(
                {
                    "version": HTTP_CACHE_VERSION,
                    "owner": owner or "",
                    "token_fingerprint": token_fingerprint or "",
                    "entries": {},
                },
                separators=(",", ":"),
            ).encode("utf-8")
        )
        kept: dict[str, list[Any]] = {}
        budget = HTTP_CACHE_MAX_JSON_BYTES - header_overhead
        for size, url, pair in candidates:
            if len(kept) >= HTTP_CACHE_MAX_ENTRIES:
                break
            if size > budget:
                continue
            kept[url] = pair
            budget -= size
        if not kept:
            self.remove_file(path)
            return
        try:
            encoded = json.dumps(
                {
                    "version": HTTP_CACHE_VERSION,
                    "owner": owner or "",
                    "token_fingerprint": token_fingerprint or "",
                    "entries": kept,
                },
                separators=(",", ":"),
            ).encode("utf-8")
            if len(encoded) > HTTP_CACHE_MAX_JSON_BYTES:
                self.remove_file(path)
                return
            compressed = gzip.compress(encoded, compresslevel=1)
            path.parent.mkdir(parents=True, exist_ok=True)
            with _http_cache_lock(path) as locked:
                if not locked:
                    return
                fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
                try:
                    with os.fdopen(fd, "wb") as fp:
                        fp.write(compressed)
                    os.replace(tmp_name, path)
                except Exception:
                    try:
                        os.unlink(tmp_name)
                    except OSError:
                        pass
        except Exception:
            pass

    @staticmethod
    def remove_file(path: Path | None) -> None:
        if path is None:
            return
        with _http_cache_lock(path) as locked:
            if not locked:
                return
            try:
                path.unlink()
            except OSError:
                pass

    def summary(self) -> str:
        total = self.revalidated + self.downloaded
        if not total:
            return "no GitHub requests issued"
        return (
            f"{total} GitHub request(s): {self.revalidated} revalidated as 304 "
            f"(free of rate limit), {self.downloaded} downloaded"
        )


def _lock_path_for_http_cache(path: Path) -> Path | None:
    for suffix in (".http-cache.json.gz", ".http-cache.json"):
        if path.name.endswith(suffix):
            base = path.name[: -len(suffix)]
            if base:
                return path.with_name(f"{base}.lock")
    return None


@contextmanager
def _http_cache_lock(path: Path) -> Iterator[bool]:
    """Serialize HTTP cache writes/removals with the parent state file's sidecar lock.

    Yields ``True`` when the lock is held (or unavailable on non-POSIX/non-cache paths),
    or ``False`` when POSIX lock acquisition fails so callers skip optional cache mutations
    instead of racing unlocked.
    """
    lock_path = _lock_path_for_http_cache(path)
    if fcntl is None or lock_path is None:
        yield True
        return
    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
    handle: int | None = None
    try:
        for _ in range(16):
            fd = os.open(lock_path, flags, 0o600)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX)
                fd_stat = os.fstat(fd)
                path_stat = os.lstat(lock_path)
                if (
                    stat.S_ISREG(fd_stat.st_mode)
                    and fd_stat.st_dev == path_stat.st_dev
                    and fd_stat.st_ino == path_stat.st_ino
                ):
                    handle = fd
                    break
            except OSError:
                pass
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
            os.close(fd)
    except OSError:
        handle = None
    if handle is None:
        yield False
        return
    try:
        yield True
    finally:
        try:
            fcntl.flock(handle, fcntl.LOCK_UN)
        finally:
            os.close(handle)


def github_get(url: str, token: str | None, *, cache: ResponseCache | None = None) -> Any:
    request = urllib.request.Request(url)
    request.add_header("Accept", "application/vnd.github+json")
    request.add_header("User-Agent", "background-watch-hook/0.1.0")
    if token:
        request.add_header("Authorization", f"Bearer {token}")
    etag = cache.etag_for(url) if cache is not None else None
    if etag:
        request.add_header("If-None-Match", etag)

    try:
        with urllib.request.urlopen(request, timeout=_request_timeout()) as response:
            payload = json.loads(response.read().decode("utf-8"))
            if cache is not None:
                cache.downloaded += 1
                if token:
                    cache.observe_quota(response.headers)
                response_etag = response.headers.get("ETag")
                if response_etag:
                    cache.store(url, response_etag, payload)
                else:
                    cache.evict(url)
            return payload
    except urllib.error.HTTPError as err:
        if err.code == NOT_MODIFIED_STATUS and etag and cache is not None:
            payload = cache.payload_for(url)
            if payload is not _MISSING:
                if token:
                    cache.observe_quota(err.headers)
                cache.revalidated += 1
                return payload
        raise


def github_graphql(query: str, variables: dict[str, Any], token: str) -> dict[str, Any]:
    request = urllib.request.Request(
        "https://api.github.com/graphql",
        data=json.dumps({"query": query, "variables": variables}).encode("utf-8"),
        method="POST",
    )
    request.add_header("Accept", "application/vnd.github+json")
    request.add_header("Content-Type", "application/json")
    request.add_header("User-Agent", "background-watch-hook/0.1.0")
    request.add_header("Authorization", f"Bearer {token}")
    with urllib.request.urlopen(request, timeout=_request_timeout()) as response:
        payload = json.loads(response.read().decode("utf-8"))
    if not isinstance(payload, dict):
        raise RuntimeError("GitHub GraphQL returned an unexpected payload")
    if payload.get("errors"):
        errors = payload["errors"]
        # GraphQL can throttle a query inside HTTP 200. Do not accept partial
        # data or turn unrelated permission/schema errors into infinite retries.
        if isinstance(errors, list) and all(
            isinstance(e, dict) and (
                e.get("type") in {"RATE_LIMIT", "RATE_LIMITED"}
                or "secondary rate limit" in str(e.get("message", "")).lower()
            )
            for e in errors
        ):
            limited = _quota_error(200, response.headers, secondary=any(
                "secondary rate limit" in str(e.get("message", "")).lower() for e in errors
            ), rate_limited=True)
            if limited is not None:
                raise limited
        raise RuntimeError(f"GitHub GraphQL error: {errors}")
    data = payload.get("data")
    if not isinstance(data, dict):
        raise RuntimeError("GitHub GraphQL response has no data object")
    return data


def latest_timestamp(items: list[dict[str, Any]]) -> str | None:
    """Newest ``updated_at``/``created_at`` across items.

    GitHub emits a fixed-width UTC form (``2026-08-04T06:47:12Z``), so a string
    comparison orders these correctly without parsing every candidate.
    """

    newest = ""
    for item in items:
        for key in ("updated_at", "created_at"):
            value = item.get(key)
            if isinstance(value, str) and value > newest:
                newest = value
    return newest or None


def since_param(items: list[dict[str, Any]]) -> str | None:
    """A ``since`` value for the next poll that cannot skip an item."""

    newest = latest_timestamp(items)
    if not newest:
        return None
    try:
        parsed = datetime.fromisoformat(newest.replace("Z", "+00:00"))
    except ValueError:
        return None
    rewound = parsed - timedelta(seconds=SINCE_REWIND_SECONDS)
    return rewound.strftime("%Y-%m-%dT%H:%M:%SZ")


def later_since(previous: str | None, items: list[dict[str, Any]]) -> str | None:
    """Advance a ``since`` filter, never rewinding it."""

    candidate = since_param(items)
    if not candidate:
        return previous
    if previous and previous >= candidate:
        return previous
    return candidate


def get_authenticated_login(
    token: str | None,
    *,
    raise_on_error: bool = False,
) -> str | None:
    if not token:
        return None

    try:
        payload = github_get("https://api.github.com/user", token)
    except Exception:
        if raise_on_error:
            raise
        return None

    if not isinstance(payload, dict):
        if raise_on_error:
            raise GitHubProtocolError("GitHub viewer response is not an object")
        return None
    login = payload.get("login")
    if isinstance(login, str) and login:
        return login
    if raise_on_error:
        raise GitHubProtocolError("GitHub viewer response has no login")
    return None


def list_paginated(
    base_url: str,
    token: str | None,
    *,
    cache: ResponseCache | None = None,
) -> list[dict[str, Any]]:
    items, _request_count = list_paginated_with_count(base_url, token, cache=cache)
    return items


def list_paginated_with_count(
    base_url: str,
    token: str | None,
    *,
    stop_after_id: int | None = None,
    max_pages: int | None = None,
    cache: ResponseCache | None = None,
) -> tuple[list[dict[str, Any]], int]:
    items: list[dict[str, Any]] = []
    page = 1
    request_count = 0
    while True:
        separator = "&" if "?" in base_url else "?"
        url = f"{base_url}{separator}per_page=100&page={page}"
        payload = github_get(url, token, cache=cache)
        request_count += 1
        if not isinstance(payload, list):
            raise RuntimeError(f"Expected a JSON list from {url}")
        if not payload:
            break
        page_items = [item for item in payload if isinstance(item, dict)]
        items.extend(page_items)
        if stop_after_id is not None and stop_after_id > 0:
            if any(isinstance(item.get("id"), int) and int(item["id"]) <= stop_after_id for item in page_items):
                break
        if max_pages is not None and page >= max_pages:
            break
        if len(payload) < 100:
            break
        page += 1
    return items, request_count


def squash(text: str | None, *, limit: int = 140) -> str:
    compact = " ".join((text or "").split())
    if len(compact) <= limit:
        return compact
    return compact[: limit - 1].rstrip() + "…"


def max_id(items: list[dict[str, Any]]) -> int:
    values = [int(item["id"]) for item in items if isinstance(item.get("id"), int)]
    return max(values, default=0)


def filter_new(items: list[dict[str, Any]], since_id: int) -> list[dict[str, Any]]:
    return sorted(
        [item for item in items if isinstance(item.get("id"), int) and int(item["id"]) > since_id],
        key=lambda item: (str(item.get("created_at") or ""), int(item["id"])),
    )


def requests_per_poll(*collections: list[dict[str, Any]]) -> int:
    requests = 0
    for items in collections:
        requests += max(1, (len(items) // 100) + 1)
    return requests
