"""Failed model request artifacts: the exact bytes a model request sent, kept when it did not succeed.

``drive_sse_stream`` stages requests in memory within ``capture_model_requests``. Only a sent request that
fails, is refused, is stopped or has no known outcome is published, as one complete directory:

- ``request.bin``: ``httpx.Request.content`` exactly as sent, never re-serialized.
- ``meta.json``: typed facts only. These are the hop (protocol, provider, model, Source), the URL without its query
  or userinfo, allowlisted headers, the body's size and sha256, the Session and Turn, the state and outcome, the
  HTTP status, and the error kind. Never a credential, never an error message: a provider's message can echo the
  request.
- ``response.bin``: the raw response bytes the transport read anyway, never a read of its own. An HTTP error body
  is what classification read (its first 64 KiB); a stream keeps its first ``STREAM_HEAD_BYTES`` and last
  ``STREAM_TAIL_BYTES``, so a terminal error event survives. ``meta.json`` says whether the body was read to its
  end and what was cut.

A successful ``Done`` or normal ``pause_turn`` releases the capture without writing or waiting. A kept ending
queues one worker write synchronously, so cancellation cannot skip it. The driver waits at most ``ARTIFACT_WAIT_S``
and never past a Stop; on stream close or task cancellation it queues ``unknown`` without waiting. A process
killed mid-request leaves no pending file. Legacy pending attempts still read as ``unknown`` once inactive.

The store root and every export directory are made owner-private by ``core.private_fs`` (on Windows, a protected
DACL inherited by everything created inside). Files are created with ``O_EXCL | O_NOFOLLOW``. All filesystem work
runs on one private worker thread, never on the event loop. A failure to record never changes the request's
outcome; it is logged without payload.

Retention defaults to 7 days and 256 MiB. It runs after every kept ending and on success at most once per
``MAINTENANCE_INTERVAL_S``. Each run removes expired attempts, then
the oldest finished ones while over the quota (strictly: one larger than the quota goes too). An active attempt is
never removed.
"""

from __future__ import annotations

import asyncio
import functools
import hashlib
import json
import logging
import os
import re
import secrets
import shutil
import stat
import threading
import time
from time import monotonic as _monotonic
from collections import deque
from collections.abc import Iterator, Mapping
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, TypeVar
from urllib.parse import urlsplit, urlunsplit

import psutil

from core.read_attribution import count_logical, track_read_op
from core.private_fs import ensure_private_directory

logger = logging.getLogger(__name__)

SCHEMA_VERSION = 1
DEFAULT_RETENTION_S = 7 * 24 * 60 * 60
DEFAULT_QUOTA_BYTES = 256 * 1024 * 1024
#: An HTTP error body is kept as far as it was read, up to this size; anything after it is cut and the cut stated.
ERROR_BODY_LIMIT = 1024 * 1024
#: A stream (HTTP 2xx) keeps its start and its end; the middle of a long one is dropped and the drop stated.
STREAM_HEAD_BYTES = 64 * 1024
STREAM_TAIL_BYTES = 1024 * 1024
#: An interrupted write leaves a ``.partial`` directory; one this old belongs to no live write.
_PARTIAL_GRACE_S = 60 * 60
#: Even a process with only successful requests periodically expires old artifacts, without a timer.
MAINTENANCE_INTERVAL_S = 10 * 60
#: The longest a request, its terminal, or its cleanup waits for an artifact write. A write still running then goes
#: on in the worker (its outcome still retrieved); the request does not wait for diagnostics any longer.
ARTIFACT_WAIT_S = 10.0

REQUEST_FILE = "request.bin"
RESPONSE_FILE = "response.bin"
META_FILE = "meta.json"
_FILES = (REQUEST_FILE, RESPONSE_FILE, META_FILE)

ARTIFACT_ID = re.compile(r"^mr_[0-9]{8}T[0-9]{6}Z_[0-9a-f]{12}$")

#: Headers that name the request's shape and route, never a credential.
_REQUEST_HEADERS = frozenset({
    "accept",
    "anthropic-beta",
    "anthropic-version",
    "content-length",
    "content-type",
    "user-agent",
    "x-avibe-pin-model",
    "x-avibe-pin-source",
})
#: Headers that correlate a response across hops or describe its body.
_RESPONSE_HEADERS = frozenset({
    "content-type",
    "request-id",
    "retry-after",
    "x-avibe-served-hop",
    "x-request-id",
    "x-should-retry",
})

PENDING = "pending"
FAILED = "failed"
CANCELLED = "cancelled"
UNKNOWN = "unknown"

_T = TypeVar("_T")

#: Attempts this process has sent and not yet ended, across every store object. Only these of its own pending
#: attempts are active; retention never removes an active attempt.
_ACTIVE: set[str] = set()
_ACTIVE_LOCK = threading.Lock()


class ArtifactStoreError(RuntimeError):
    """The store cannot be used safely: a path that is not a private directory, or an unknown artifact."""


@dataclass(frozen=True)
class CaptureScope:
    """Where the requests sent in this context are recorded, and the Session and Turn they belong to."""

    store: "RequestArtifactStore"
    session_id: str | None = None
    turn_id: str | None = None
    version: str | None = None


_SCOPE: ContextVar[CaptureScope | None] = ContextVar("avibe_model_request_capture", default=None)


@contextmanager
def capture_model_requests(
    store: "RequestArtifactStore",
    *,
    session_id: str | None = None,
    turn_id: str | None = None,
    version: str | None = None,
) -> Iterator[None]:
    """Stage requests sent in this context and its child tasks; persist only non-successes."""

    token = _SCOPE.set(CaptureScope(store, session_id, turn_id, version))
    try:
        yield
    finally:
        _SCOPE.reset(token)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _new_id() -> str:
    return f"mr_{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}_{secrets.token_hex(6)}"


def safe_url(url: str) -> str:
    """The URL without userinfo, query, or fragment: a key some providers take as a query parameter stays out."""

    parts = urlsplit(url)
    host = parts.hostname or ""
    if parts.port is not None:
        host = f"{host}:{parts.port}"
    return urlunsplit((parts.scheme, host, parts.path, "", ""))


def allowed_headers(headers: Mapping[str, str], allowed: frozenset[str]) -> dict[str, str]:
    return {name.lower(): value for name, value in headers.items() if name.lower() in allowed}


def _process_start(pid: int) -> float | None:
    try:
        return float(psutil.Process(pid).create_time())
    except (psutil.Error, OSError, ValueError):
        return None


def _owner_alive(owner: Any) -> bool:
    if not isinstance(owner, Mapping):
        return False
    pid, started = owner.get("pid"), owner.get("started")
    if not isinstance(pid, int) or pid <= 0:
        return False
    current = _process_start(pid)
    if current is None:
        return False
    # A reused pid belongs to a process started later; the clock's precision differs by platform.
    return not isinstance(started, (int, float)) or abs(current - float(started)) < 1.0


class ResponseCapture:
    """The raw response bytes as read, bounded: a whole error body up to its limit, or a stream's head and tail."""

    def __init__(self) -> None:
        self.status: int | None = None
        self.headers: dict[str, str] = {}
        self.total = 0
        self.read_to_end = False
        self._head = bytearray()
        self._tail: deque[bytes] = deque()
        self._tail_size = 0
        self._streaming = False

    def response(self, status: int, headers: Mapping[str, str]) -> None:
        self.status = status
        self.headers = allowed_headers(headers, _RESPONSE_HEADERS)
        self._streaming = 200 <= status < 300

    @property
    def head_limit(self) -> int:
        return STREAM_HEAD_BYTES if self._streaming else ERROR_BODY_LIMIT

    def feed(self, chunk: bytes) -> None:
        if not chunk:
            return
        self.total += len(chunk)
        room = self.head_limit - len(self._head)
        if room > 0:
            self._head += chunk[:room]
            chunk = chunk[room:]
        if chunk and self._streaming:
            if len(chunk) >= STREAM_TAIL_BYTES:
                # One chunk fills the tail alone: only its end is kept, never the chunk itself.
                self._tail.clear()
                self._tail.append(bytes(chunk[-STREAM_TAIL_BYTES:]))
                self._tail_size = STREAM_TAIL_BYTES
                return
            self._tail.append(bytes(chunk))
            self._tail_size += len(chunk)
            # Held strictly within the bound: whole chunks drop first, then the start of the oldest one left.
            while self._tail_size > STREAM_TAIL_BYTES:
                excess = self._tail_size - STREAM_TAIL_BYTES
                first = self._tail[0]
                if len(first) <= excess:
                    self._tail.popleft()
                    self._tail_size -= len(first)
                else:
                    self._tail[0] = first[excess:]
                    self._tail_size -= excess

    def finish(self) -> None:
        self.read_to_end = True


    def _tail_bytes(self) -> bytes:
        return b"".join(self._tail)

    def body(self) -> bytes:
        return bytes(self._head) + self._tail_bytes()

    def summary(self) -> dict[str, Any]:
        tail = self._tail_size
        captured = len(self._head) + tail
        omitted = self.total - captured
        summary: dict[str, Any] = {
            "status": self.status,
            "headers": dict(self.headers),
            "read_bytes": self.total,
            "read_to_end": self.read_to_end,
            "captured_bytes": captured,
            "truncated": omitted > 0,
        }
        if omitted > 0:
            # A stream drops its middle; an error body drops its end (and was not read past its limit).
            summary["truncation"] = "middle" if tail else "end"
            summary["omitted_bytes"] = omitted
            summary["head_bytes"] = len(self._head)
        return summary


class RequestArtifactStore:
    """The private directory of request artifacts. Run filesystem operations off the event loop."""

    def __init__(
        self,
        root: Path,
        *,
        retention_s: float = DEFAULT_RETENTION_S,
        quota_bytes: int = DEFAULT_QUOTA_BYTES,
    ) -> None:
        self.root = Path(root)
        self.retention_s = retention_s
        self.quota_bytes = quota_bytes
        self._ready = False
        self._retained_at: float | None = None
        self._retain_lock = threading.Lock()

    # -- paths -------------------------------------------------------------------------------------------------

    def _ensure_root(self) -> Path:
        """The root, owner-private (``core.private_fs``): created so, or repaired, once per store object. A link or
        a non-directory in its place is refused."""

        if not self._ready:
            ensure_private_directory(self.root)
            if self.root.is_symlink():
                raise ArtifactStoreError(f"{self.root} is not a private directory")
            self._ready = True
            # What earlier processes left behind is pruned before this one adds to it.
            self._retain(force=True)
        return self.root

    def should_maintain(self) -> bool:
        """Claim the next maintenance run, without touching the filesystem or locking across I/O."""

        with self._retain_lock:
            now = _monotonic()
            if self._retained_at is not None and now - self._retained_at < MAINTENANCE_INTERVAL_S:
                return False
            self._retained_at = now
            return True

    def _retain(self, *, force: bool) -> None:
        if force:
            with self._retain_lock:
                self._retained_at = _monotonic()
        elif not self.should_maintain():
            return
        self.prune()

    def path(self, artifact_id: str) -> Path:
        if not ARTIFACT_ID.match(artifact_id):
            raise ArtifactStoreError(f"invalid artifact id: {artifact_id!r}")
        directory = self.root / artifact_id
        try:
            info = os.lstat(directory)
        except FileNotFoundError:
            raise ArtifactStoreError(f"artifact {artifact_id} not found") from None
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
            raise ArtifactStoreError(f"artifact {artifact_id} is not a private directory")
        return directory

    # -- writes ------------------------------------------------------------------------------------------------

    @track_read_op("request_artifact_io")
    def record(
        self, meta: dict[str, Any], body: bytes, outcome: Mapping[str, Any], capture: ResponseCapture | None = None
    ) -> str:
        """Hash and publish a complete non-success on the worker, never a visible pending attempt."""

        root = self._ensure_root()
        artifact_id = _new_id()
        request = dict(meta["request"])
        if "body_sha256" not in request:
            request["body_sha256"] = hashlib.sha256(body).hexdigest()
        final = {**meta, **outcome, "request": request, "id": artifact_id, "finished_at": _now()}
        # Process inspection may read /proc; keep it out of staging too.
        owner = meta.get("owner")
        if owner is not None and "started" not in owner:
            final["owner"] = {**owner, "started": _process_start(owner["pid"])}
        if capture is not None:
            final["response"] = capture.summary()

        partial = root / f".{artifact_id}.partial"
        os.mkdir(partial, 0o700)
        try:
            _write_private(partial / REQUEST_FILE, body)
            if capture is not None and capture.total:
                _write_private(partial / RESPONSE_FILE, capture.body())
            _write_private(partial / META_FILE, _encode(final))
            os.rename(partial, root / artifact_id)
        except BaseException:
            shutil.rmtree(partial, ignore_errors=True)
            raise
        count_logical("request_artifact_io", retained=1)
        self._retain(force=True)
        return artifact_id

    @track_read_op("request_artifact_io")
    def begin(self, meta: dict[str, Any], body: bytes) -> str:
        """Write a pending attempt and return its id; it is active in this process until ``end`` or ``abandon``."""

        root = self._ensure_root()
        self._retain(force=False)
        artifact_id = _new_id()
        partial = root / f".{artifact_id}.partial"
        os.mkdir(partial, 0o700)
        _write_private(partial / REQUEST_FILE, body)
        _write_private(partial / META_FILE, _encode({**meta, "id": artifact_id}))
        os.rename(partial, root / artifact_id)
        with _ACTIVE_LOCK:
            _ACTIVE.add(artifact_id)
        count_logical("request_artifact_io", begins=1)
        return artifact_id

    @track_read_op("request_artifact_io")
    def succeed(self, artifact_id: str) -> None:
        """A semantically successful attempt is not kept."""

        self._remove(self.path(artifact_id))
        self._retain(force=False)

    @track_read_op("request_artifact_io")
    def fail(self, artifact_id: str, outcome: Mapping[str, Any], capture: ResponseCapture | None) -> None:
        """Keep the attempt with its outcome and the response read, then apply retention."""

        directory = self.path(artifact_id)
        meta = self.meta(artifact_id)
        if capture is not None and capture.total:
            _write_private(directory / RESPONSE_FILE, capture.body())
        meta.update(outcome)
        meta["finished_at"] = _now()
        if capture is not None:
            meta["response"] = capture.summary()
        _replace_private(directory / META_FILE, _encode(meta))
        count_logical("request_artifact_io", retained=1)
        self._retain(force=True)

    @track_read_op("request_artifact_io")
    def close(self, artifact_id: str, *, state: str, kind: str) -> None:
        """An attempt that ended with no response to keep: stopped before it was sent (``cancelled``,
        ``not_sent``), or closed with no known outcome (``unknown``). Every reader, in any process, sees it."""

        directory = self.path(artifact_id)
        meta = self.meta(artifact_id)
        meta["state"] = state
        meta["outcome"] = {"kind": kind, "error_kind": None, "http_status": None, "exception_type": None}
        meta["finished_at"] = _now()
        _replace_private(directory / META_FILE, _encode(meta))
        count_logical("request_artifact_io", retained=1)
        self._retain(force=True)

    # -- reads -------------------------------------------------------------------------------------------------

    def meta(self, artifact_id: str) -> dict[str, Any]:
        path = self.path(artifact_id) / META_FILE
        data = json.loads(_read_private(path).decode("utf-8"))
        if not isinstance(data, dict):
            raise ArtifactStoreError(f"artifact {artifact_id} has no readable metadata")
        return data

    def state(self, meta: Mapping[str, Any]) -> str:
        """The attempt's state as a reader should see it: a pending one nobody is still sending is ``unknown``."""

        state = meta.get("state")
        if state != PENDING:
            return str(state)
        return PENDING if self._is_active(meta) else UNKNOWN

    def _is_active(self, meta: Mapping[str, Any]) -> bool:
        owner = meta.get("owner")
        if isinstance(owner, Mapping) and owner.get("pid") == os.getpid():
            with _ACTIVE_LOCK:
                return meta.get("id") in _ACTIVE
        return _owner_alive(owner)

    def entries(self) -> list[dict[str, Any]]:
        """Every readable attempt, newest first, with its effective state and size on disk."""

        try:
            root_info = os.lstat(self.root)
        except FileNotFoundError:
            return []
        if stat.S_ISLNK(root_info.st_mode) or not stat.S_ISDIR(root_info.st_mode):
            raise ArtifactStoreError(f"{self.root} is not a private directory")
        found: list[dict[str, Any]] = []
        with os.scandir(self.root) as listing:
            for entry in listing:
                if not ARTIFACT_ID.match(entry.name) or not entry.is_dir(follow_symlinks=False):
                    continue
                try:
                    meta = self.meta(entry.name)
                except (OSError, ValueError, ArtifactStoreError):
                    continue
                meta["state"] = self.state(meta)
                meta["size_bytes"] = _size(Path(entry.path))
                found.append(meta)
        found.sort(key=lambda meta: str(meta.get("created_at") or ""), reverse=True)
        return found

    # -- retention ---------------------------------------------------------------------------------------------

    @track_read_op("request_artifact_io")
    def prune(self) -> None:
        try:
            root_info = os.lstat(self.root)
        except OSError:
            return
        if stat.S_ISLNK(root_info.st_mode) or not stat.S_ISDIR(root_info.st_mode):
            return
        now = time.time()
        with os.scandir(self.root) as listing:
            for entry in listing:
                if entry.name.endswith(".partial") and entry.is_dir(follow_symlinks=False):
                    try:
                        if now - entry.stat(follow_symlinks=False).st_mtime > _PARTIAL_GRACE_S:
                            self._remove(Path(entry.path))
                    except OSError:
                        continue
        entries = self.entries()
        cutoff = now - self.retention_s
        kept: list[dict[str, Any]] = []
        for meta in entries:
            if meta["state"] != PENDING and _timestamp(meta.get("created_at")) < cutoff:
                self._remove_quietly(meta)
            else:
                kept.append(meta)
        total = sum(int(meta["size_bytes"]) for meta in kept)
        for meta in reversed(kept):  # oldest first
            if total <= self.quota_bytes:
                break
            if meta["state"] == PENDING:
                continue
            self._remove_quietly(meta)
            total -= int(meta["size_bytes"])

    def _remove_quietly(self, meta: Mapping[str, Any]) -> None:
        try:
            self._remove(self.path(str(meta.get("id"))))
        except (OSError, ArtifactStoreError):
            pass

    @staticmethod
    def _remove(directory: Path) -> None:
        info = os.lstat(directory)
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
            raise ArtifactStoreError(f"{directory} is not a private directory")
        shutil.rmtree(directory)
        count_logical("request_artifact_io", removed=1)

    # -- export ------------------------------------------------------------------------------------------------

    def export(self, artifact_id: str, destination: Path) -> Path:
        """Copy one attempt's files into ``destination/<id>/``: a new private directory under a directory the
        caller chose. Only this store's files are read; an existing or linked target is refused."""

        source = self.path(artifact_id)
        destination = Path(destination).expanduser()
        if destination.is_symlink():
            raise ArtifactStoreError(f"{destination} is a symbolic link")
        destination.mkdir(parents=True, exist_ok=True)
        if destination.is_symlink() or not destination.is_dir():
            raise ArtifactStoreError(f"{destination} is not a directory")
        target = destination / artifact_id
        if os.path.lexists(target):
            raise FileExistsError(f"{target} already exists")
        # Owner-private from its creation (on Windows a protected, inherited DACL): the files below start private.
        ensure_private_directory(target)
        if target.is_symlink() or any(target.iterdir()):
            raise ArtifactStoreError(f"{target} is not a new private directory")
        for name in _FILES:
            path = source / name
            try:
                data = _read_private(path)
            except FileNotFoundError:
                continue
            _write_private(target / name, data, export=True)
        return target


def _encode(meta: Mapping[str, Any]) -> bytes:
    return (json.dumps(meta, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")


def _timestamp(value: Any) -> float:
    try:
        return datetime.fromisoformat(str(value)).timestamp()
    except (TypeError, ValueError):
        return 0.0


def _size(directory: Path) -> int:
    total = 0
    for name in _FILES:
        try:
            total += os.lstat(directory / name).st_size
        except OSError:
            continue
    return total


_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_CLOEXEC = getattr(os, "O_CLOEXEC", 0)
_BINARY = getattr(os, "O_BINARY", 0)


def _write_private(path: Path, data: bytes, *, export: bool = False) -> None:
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _NOFOLLOW | _CLOEXEC | _BINARY, 0o600)
    with os.fdopen(descriptor, "wb") as handle:
        handle.write(data)
    if not export:
        count_logical("request_artifact_io", written_bytes=len(data))


def _replace_private(path: Path, data: bytes) -> None:
    temporary = path.with_name(f".{path.name}.{secrets.token_hex(4)}.tmp")
    _write_private(temporary, data)
    os.replace(temporary, path)


def _read_private(path: Path) -> bytes:
    descriptor = os.open(path, os.O_RDONLY | _NOFOLLOW | _CLOEXEC | _BINARY)
    with os.fdopen(descriptor, "rb") as handle:
        return handle.read()


# -- the attempt the transport drives ---------------------------------------------------------------------------

_executor: ThreadPoolExecutor | None = None
_executor_lock = threading.Lock()


def _worker() -> ThreadPoolExecutor:
    """One private thread: artifact writes keep their order and never run on the event loop."""

    global _executor
    with _executor_lock:
        if _executor is None:
            _executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="avibe-request-artifacts")
        return _executor


def _submit(function: Callable[..., _T], *args: Any) -> asyncio.Future[_T]:
    """Queue ``function`` on the artifact worker; the caller owns the returned future."""

    return asyncio.get_running_loop().run_in_executor(_worker(), functools.partial(function, *args))


class RequestAttempt:
    """One staged request. Detach the capture and queue any write in the same synchronous step, before
    cancellation can interrupt the caller. An explicit id refers to a legacy, already persisted attempt."""

    def __init__(
        self, store: RequestArtifactStore, artifact_id: str | None = None, *,
        meta: dict[str, Any] | None = None, body: bytes | None = None,
    ) -> None:
        self.store = store
        self.id = artifact_id
        self._meta = meta
        self._body = body
        self.capture: ResponseCapture | None = ResponseCapture()
        self.exception_type: str | None = None
        self.ended = False

    def discard(self) -> None:
        self.ended = True
        self._meta = None
        self._body = None
        self.capture = None
        if self.id is not None:
            _release(self.id)

    def succeeded(self) -> asyncio.Future[Any] | None:
        if self.ended:
            return None
        self.discard()
        if self.id is not None:
            return self._queue("remove a successful request", self.store.succeed, self.id)
        if self.store.should_maintain():
            self._queue("prune expired requests", self.store.prune)
        return None

    def failed(
        self, *, kind: str, error_kind: str | None = None, status: int | None = None
    ) -> asyncio.Future[Any] | None:
        return self._keep(CANCELLED if kind == "cancelled" else FAILED, kind, error_kind, status)

    def not_sent(self) -> asyncio.Future[Any] | None:
        if self.ended:
            return None
        self.discard()
        if self.id is None:
            return None
        return self._queue(
            "keep an unsent request", functools.partial(self.store.close, state=CANCELLED, kind="not_sent"), self.id
        )

    def abandon(self) -> asyncio.Future[Any] | None:
        """Closed with no known outcome: its consumer stopped reading, or its task was cancelled."""

        return self._keep(UNKNOWN, UNKNOWN, None, None)

    def _keep(
        self, state: str, kind: str, error_kind: str | None, status: int | None
    ) -> asyncio.Future[Any] | None:
        if self.ended:
            return None
        meta, body, capture = self._meta, self._body, self.capture
        self.discard()
        if state == UNKNOWN:
            if self.id is not None:
                return self._queue(
                    "mark an interrupted request", functools.partial(self.store.close, state=UNKNOWN, kind=UNKNOWN), self.id
                )
            if capture is not None and not capture.total:
                capture = None
        elif status is None and capture is not None:
            status = capture.status
        outcome = {
            "state": state,
            "outcome": {
                "kind": kind,
                "error_kind": error_kind,
                "http_status": status,
                "exception_type": self.exception_type,
            },
        }
        if self.id is not None:
            return self._queue("keep a failed request", self.store.fail, self.id, outcome, capture)
        return self._queue("keep a request", self.store.record, meta, body, outcome, capture)

    def _queue(self, action: str, write: Callable[..., Any], *args: Any) -> asyncio.Future[Any] | None:
        try:
            written = _submit(write, *args)
        except Exception as exc:
            _record_failure(action, exc)
            return None
        written.add_done_callback(functools.partial(_log_write_failure, action))
        return written


def stage_attempt(request: Any, *, endpoint: Any, protocol: str) -> RequestAttempt | None:
    """Hold the exact request bytes and typed facts in memory. No filesystem access, worker or digest."""

    scope = _SCOPE.get()
    if scope is None:
        return None
    try:
        content = request.content
        body = content if isinstance(content, bytes) else bytes(content)
        meta: dict[str, Any] = {
            "schema_version": SCHEMA_VERSION,
            "created_at": _now(),
            "owner": {"pid": os.getpid()},
            "session_id": scope.session_id,
            "turn_id": scope.turn_id,
            "avibe_version": scope.version,
            "request": {
                "method": request.method,
                "url": safe_url(str(request.url)),
                "protocol": protocol,
                "provider": getattr(endpoint, "provider", None),
                "model": getattr(endpoint, "model_id", None),
                "source_id": getattr(endpoint, "source_id", None),
                "headers": allowed_headers(request.headers, _REQUEST_HEADERS),
                "body_bytes": len(body),
            },
        }
        return RequestAttempt(scope.store, meta=meta, body=body)
    except Exception as exc:
        _record_failure("stage a request", exc)
        return None


def _release(artifact_id: str) -> None:
    with _ACTIVE_LOCK:
        _ACTIVE.discard(artifact_id)


def _log_write_failure(action: str, written: Any) -> None:
    """Retrieve a worker write's outcome, so none goes unobserved, and log a failure without payload."""

    if written.cancelled():
        return
    exc = written.exception()
    if exc is not None:
        _record_failure(action, exc)


def note_slow_artifact_write() -> None:
    logger.warning("An artifact write is still running after %ss; not waiting for it", ARTIFACT_WAIT_S)


def _record_failure(action: str, exc: BaseException) -> None:
    logger.warning("Could not %s artifact: %s", action, type(exc).__name__)
