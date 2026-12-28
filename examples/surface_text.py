#!/usr/bin/env python3
"""Loopback Surface adapter: caller-owned STT text in, committed TTS sentences out."""

from __future__ import annotations

import argparse
import asyncio
from contextlib import asynccontextmanager
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import secrets
import sys
import time
from urllib.parse import urlsplit

from websockets.asyncio.client import connect

# Keep the directly runnable repository example on the same protocol policy
# as its server, even when Python places only examples/ on the import path.
if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from core.surface_v1 import MAX_FRAME_BYTES, REQUEST_ID, request_retry_delay  # noqa: E402


def save(path: Path, value) -> None:
    temporary = path.with_suffix(path.suffix + ".tmp")
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as file:
        json.dump(value, file, ensure_ascii=False)
        file.flush()
        os.fsync(file.fileno())
    temporary.replace(path)


def encode_frame(frame: dict) -> str:
    """Check the actual UTF-8 wire bytes before allocating pending work."""
    encoded = json.dumps(frame, ensure_ascii=False)
    if len(encoded.encode("utf-8")) > MAX_FRAME_BYTES:
        raise ValueError("Surface frame exceeds the 4096-byte limit")
    return encoded


class _StopConnection(Exception):
    """End the connection task group after settling public waiters."""


class TextClient:
    """One socket; caller-owned polling and recovery, independent sequential TTS."""

    def __init__(self, uri: str, bearer: str, *, speech_timeout: float = 60):
        address = urlsplit(uri)
        if (address.scheme != "ws" or not address.hostname or address.username or address.password
                or address.query or address.fragment or not ipaddress.ip_address(address.hostname).is_loopback):
            raise ValueError("Use a numeric loopback ws:// URL without credentials or query parameters")
        self.uri, self.bearer = uri, bearer
        self.pending = {}
        self.timings = {}
        self.interval = .225
        if not 0 < speech_timeout < float("inf"):
            raise ValueError("Speech timeout must be a positive finite number")
        self.speech_timeout = speech_timeout

    def _task(self, coroutine):
        task = self.scope.create_task(coroutine)
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)
        return task

    def _fail(self, error):
        """Settle once; TaskGroup alone cancels and joins connection workers."""
        if self.failure is not None:
            return
        self.failure = error
        self.failed_event.set()
        for future in [*self.receipts.values(), *self.pending.values()]:
            if not future.done():
                future.set_exception(self.failure)

    async def _worker(self, run):
        try:
            await run()
        except asyncio.CancelledError:
            if not self.closing and self.failure is None:
                self._fail(ConnectionError("Surface worker cancelled"))
                raise _StopConnection() from None
            raise
        except Exception as error:
            self._fail(error)
            raise _StopConnection() from None

    async def submit(self, request_id: str, text: str | None = None):
        """Submit live STT, or recover by status when text is None; never blocks reads."""
        if not isinstance(request_id, str) or not REQUEST_ID.fullmatch(request_id):
            raise ValueError("Invalid request ID")
        frame = {"type": "request.status" if text is None else "input.text", "request_id": request_id}
        if text is not None:
            frame["text"] = text
        encode_frame(frame)
        if not getattr(self, "socket", None):
            raise RuntimeError("Open the client before submitting")
        if self.failure or self.speech_failure:
            raise self.failure or self.speech_failure
        if request_id in self.pending and not self.pending[request_id].done():
            if self.submissions[request_id] != frame:
                raise ValueError("Request is already active with another payload")
            return
        live_retry = request_id in self.live and self.submissions.get(request_id) == frame
        self.submissions[request_id] = frame
        self.tokens[request_id] = object()
        if not live_retry:
            self.live.discard(request_id)
        self.pending[request_id] = asyncio.get_running_loop().create_future()
        if text is not None:
            self.timings["transcript_final"] = time.monotonic()
        self.drivers[request_id] = self._task(self._worker(lambda: self._follow(frame)))

    async def _exchange(self, frame):
        encoded = encode_frame(frame)
        rid = frame["request_id"]
        future = asyncio.get_running_loop().create_future()
        self.receipts[rid] = future
        try:
            await self.socket.send(encoded)
            return await future
        finally:
            self.receipts.pop(rid, None)

    async def _follow(self, frame):
        rid = frame["request_id"]
        attempt = 0
        try:
            while True:
                event = await self._exchange(frame)
                if self.observe:
                    await self.observe(event)
                if event["type"] == "request.error":
                    if not event.get("retryable"):
                        raise RuntimeError(event["code"])
                    await asyncio.sleep(request_retry_delay(attempt))
                    attempt += 1
                    continue  # Exact original frame, including cursor and input text.
                if event.get("stream_request_id"):
                    self.anchors[rid] = event["stream_request_id"]
                if event["type"] == "input.accepted":
                    if not event.get("duplicate"):
                        self.live.add(rid)
                    self.timings["accepted"] = time.monotonic()
                for row in event["outputs"]:
                    self.revisions[row["output_id"]] = row["revision"]
                    if rid in self.live and row["request_id"] == rid:
                        occurrences = {}
                        for sentence in row["sentences"]:
                            part = sentence["text"]
                            occurrence = occurrences.get(part, 0)
                            occurrences[part] = occurrence + 1
                            key = (row["output_id"], part, occurrence)
                            if key not in self.seen or key == self.active_speech_key:
                                previous = self.queued.get(key)
                                if (previous and previous["revision"] == row["revision"]
                                        and previous["submission"] is self.tokens[rid]):
                                    continue
                                speech_event = {**sentence, "output_id": row["output_id"],
                                    "revision": row["revision"], "speech_key": key,
                                    "request_id": rid, "submission": self.tokens[rid]}
                                self.queued[key] = speech_event
                                if key != self.active_speech_key:
                                    await self.speech.put(speech_event)
                if event.get("outputs_error"):
                    if event["completed"]:
                        self.pending[rid].set_result(event)
                        return
                    if not event.get("retryable"):
                        raise RuntimeError(event["outputs_error"])
                    await asyncio.sleep(request_retry_delay(attempt))
                    attempt += 1
                    continue
                if event.get("dispatch_pending") and frame["type"] == "input.text":
                    await asyncio.sleep(request_retry_delay(attempt))
                    attempt += 1
                    continue
                attempt = 0
                if event["completed"] and event["outputs_complete"]:
                    self.timings["completed"] = time.monotonic()
                    self.pending[rid].set_result(event)
                    return
                frame = {"type": "request.status", "request_id": rid}
                if event.get("outputs_cursor"):
                    frame["outputs_cursor"] = event["outputs_cursor"]
                else:
                    await asyncio.sleep(self.interval)
        except Exception as error:
            if not self.pending[rid].done():
                self.pending[rid].set_exception(error)

    async def wait(self, request_id: str):
        result = await self._wait_or_failure(lambda: asyncio.shield(self.pending[request_id]))
        anchor = self.anchors.get(request_id)
        if anchor and anchor != request_id and anchor in self.pending:
            anchored = await self._wait_or_failure(lambda: asyncio.shield(self.pending[anchor]))
            if not anchored["outputs_complete"]:
                result = {**result, "outputs_complete": False, "outputs_error": anchored.get("outputs_error")}
        await self._wait_or_failure(self.speech.join)
        return result

    async def _wait_or_failure(self, awaitable):
        if self.failure or self.speech_failure:
            raise self.failure or self.speech_failure
        async def settled():
            try:
                return True, await awaitable()
            except (Exception, asyncio.CancelledError) as error:
                return False, error
        work = self._task(settled())
        failed = self._task(self.failed_event.wait())
        try:
            await asyncio.wait({work, failed}, return_when=asyncio.FIRST_COMPLETED)
            if self.failure or self.speech_failure:
                raise self.failure or self.speech_failure
            ok, result = await work
            if not ok:
                raise result
            return result
        finally:
            for task in (work, failed):
                if not task.done():
                    task.cancel()
            await asyncio.gather(work, failed, return_exceptions=True)

    async def resolve_speech(self, action: str) -> None:
        """Explicitly retry once or skip failed speech; the provider may have played part."""
        if action not in ("retry", "skip"):
            raise ValueError("Choose retry or skip; close the context to abort")
        if self.failure:
            raise self.failure
        if self.speech_failure is None or self.speech_choice is None or self.speech_choice.done():
            raise RuntimeError("No speech failure is awaiting a decision")
        self.speech_failure = None
        self.failed_event.clear()
        self.speech_choice.set_result(action)

    def _current_speech(self, event):
        rid = event["request_id"]
        return (rid in self.live and self.tokens.get(rid) is event["submission"]
                and self.revisions.get(event["output_id"]) == event["revision"])

    @asynccontextmanager
    async def open(self, say, *, bot: str = "main", observe=None):
        self.pending, self.receipts, self.drivers, self.submissions = {}, {}, {}, {}
        self.anchors, self.revisions, self.live, self.queued = {}, {}, set(), {}
        self.tokens, self.seen = {}, set()
        self.failure, self.observe = None, observe
        self.speech_failure = self.speech_choice = self.failed_speech = None
        self.active_speech_key = None
        self.closing, self.tasks = False, set()
        self.socket = None
        self.failed_event = asyncio.Event()
        self.speech = asyncio.Queue()
        async with connect(self.uri, additional_headers={"Authorization": "Bearer " + self.bearer},
                           proxy=None, compression=None, ping_interval=None, max_size=None) as socket:
            await socket.send(json.dumps({"type": "surface.open", "protocol": "avibe-surface-v1",
                                          "target": {"bot": bot, "conversation": {"kind": "main"}}}))
            ready = json.loads(await socket.recv())
            if ready.get("type") != "surface.ready" or "request.status" not in ready["manifest"]["capabilities"]:
                raise RuntimeError("Surface text capability is unavailable")
            if observe:
                await observe(ready)

            async def heartbeat():
                while True:
                    await asyncio.sleep(15)
                    await socket.send('{"type":"heartbeat"}')

            async def receive():
                async for raw in socket:
                    event = json.loads(raw)
                    future = self.receipts.get(event.get("request_id"))
                    if future is not None and not future.done():
                        future.set_result(event)
                raise ConnectionError("Surface disconnected; recover by request status")

            async def speak():
                while True:
                    event = await self.speech.get()
                    key = event["speech_key"]
                    if self.queued.get(key) is not event:
                        self.speech.task_done()
                        continue
                    try:
                        if key in self.seen or not self._current_speech(event):
                            continue
                        self.active_speech_key = key
                        # Progress belongs only to this connection. Ambiguous
                        # provider failures require an explicit retry or skip.
                        self.seen.add(key)
                        event = self.queued.get(key, event)
                        self.timings.setdefault("first_sentence", time.monotonic())
                        while self._current_speech(event):
                            try:
                                async with asyncio.timeout(self.speech_timeout):
                                    await say(event["text"])
                                break
                            except (Exception, asyncio.CancelledError) as error:
                                if isinstance(error, asyncio.CancelledError):
                                    if self.closing or asyncio.current_task().cancelling():
                                        raise  # Connection teardown must reach the provider.
                                    error = RuntimeError("Speech provider cancelled")
                                # Keep the sole speaker alive and the rest queued.
                                # An ambiguous provider failure is never auto-retried.
                                self.speech_failure, self.failed_speech = error, event
                                self.speech_choice = asyncio.get_running_loop().create_future()
                                self.failed_event.set()
                                action = await self.speech_choice
                                self.speech_choice = self.failed_speech = None
                                if action == "skip":
                                    break
                                # An unchanged failed sentence can move to the
                                # latest revision while awaiting the decision.
                                event = self.queued.get(key, event)
                    finally:
                        self.queued.pop(key, None)
                        self.active_speech_key = None
                        self.speech.task_done()

            body_error = None
            owner = asyncio.current_task()
            initial_cancels = owner.cancelling()
            self.socket = socket
            try:
                try:
                    async with asyncio.TaskGroup() as self.scope:
                        for run in (heartbeat, receive, speak):
                            self._task(self._worker(run))
                        try:
                            yield self
                        except BaseException as error:
                            # Re-raise the caller's error after children are joined.
                            body_error = error
                        finally:
                            self.closing = True
                            self._fail(ConnectionError("Surface connection closed"))
                            raise _StopConnection()
                except* _StopConnection:
                    pass
            finally:
                for future in [*self.receipts.values(), *self.pending.values()]:
                    if future.done() and not future.cancelled():
                        future.exception()
                    else:
                        future.cancel()
                self.socket = None
                self.seen.clear()
                self.live.clear()
                self.queued.clear()
                self.tokens.clear()
                self.revisions.clear()
                self.speech = asyncio.Queue()
                self.failed_speech = self.speech_choice = None
            if body_error is not None:
                if isinstance(body_error, asyncio.CancelledError) and owner.cancelling() == initial_cancels:
                    raise self.failure  # TaskGroup interrupted the body for a transport failure.
                raise body_error
            if owner.cancelling() > initial_cancels:
                raise asyncio.CancelledError()

    async def run(self, request_id: str, text: str | None, say, *, bot: str = "main", observe=None):
        async with self.open(say, bot=bot, observe=observe):
            await self.submit(request_id, text)
            return await self.wait(request_id)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--credential", type=Path, default=Path("surface-credential.json"))
    parser.add_argument("--init", action="store_true", help="Generate a bearer; print only its digest for the Owner")
    parser.add_argument("--uri", default="ws://127.0.0.1:5123/api/surfaces/v1/conversations")
    parser.add_argument("--request-id")
    parser.add_argument("--text", help="Final STT transcript; omit to query an existing request")
    parser.add_argument("--bot", default="main", help="Protocol binding from the Owner invitation")
    args = parser.parse_args()
    if args.init:
        if args.credential.exists():
            parser.error("Credential file already exists")
        bearer = secrets.token_urlsafe(32)
        save(args.credential, {"bearer": bearer})
        print(hashlib.sha256(bearer.encode("ascii")).hexdigest())
        return
    if not args.request_id:
        parser.error("--request-id is required; preserve it for retries")
    credential = json.loads(args.credential.read_text())
    client = TextClient(args.uri, credential["bearer"])

    async def say(text):
        print(text, flush=True)

    accepted = False
    recovering = args.text is None

    async def observe(event):
        nonlocal accepted, recovering
        if event["type"] == "surface.ready":
            print(event["target"]["display_name"], flush=True)
        if event["type"] == "input.accepted" and not accepted:
            accepted = True
            recovering = bool(event.get("duplicate"))
            if recovering:
                print("Silent recovery: displaying durable text without speech.", flush=True)
        if recovering and event["type"] in ("input.accepted", "request.status"):
            print(json.dumps(event, ensure_ascii=False), flush=True)

    result = asyncio.run(client.run(args.request_id, args.text, say, bot=args.bot, observe=observe))
    print(json.dumps({"completed": result["completed"], "outputs_complete": result["outputs_complete"],
                      "outputs_error": result.get("outputs_error"), "timings": client.timings}))


if __name__ == "__main__":
    main()
