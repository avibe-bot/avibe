"""Run the installed predecessor console script, observing the real fast dispatch.

One long-lived interpreter for Terminal; one new process per Agent tool call.
Only the status and synthetic identities leave this process, never the reply.
"""

import contextlib
import io
import json
import os
from pathlib import Path
import runpy
import socket
import sys
import time


class Refused(Exception):
    pass


class Disconnected(Exception):
    """No reply bytes; still requires independent proof of retirement."""


def dispatch(entry, fast, record):
    # A plain successful exit can hide a refusal: main() falls back to the
    # local database. Observe the response before that decision and stop there.
    post, attempt = fast._post_unix_json, fast._try_fast_dispatch
    statuses = []
    received = opened = False
    original_socket = socket.socket

    class ObservedSocket(original_socket):
        def connect(self, address):
            nonlocal opened
            opened = True
            return super().connect(address)

        def recv(self, *args):
            nonlocal received
            chunk = super().recv(*args)
            received |= bool(chunk)
            return chunk

    def observe(*args):
        # Only a boolean, never headers or data. A malformed, mismatched or
        # partial reply can also make the old fast path return None.
        socket.socket = ObservedSocket
        try:
            response = post(*args)
        finally:
            socket.socket = original_socket
        if response is None:
            if opened and not received:
                raise Disconnected
            raise RuntimeError("unverified_reply")
        statuses.append(response[0])
        if response[0] != 200:
            record("refused", response[0])
            raise Refused
        return response

    def required(argv):
        rc = attempt(argv)
        if rc is None:
            if not statuses and not opened:
                raise Disconnected  # socket disappeared before connect
            raise RuntimeError("invalid_dispatch_reply")
        return rc

    fast._post_unix_json, fast._try_fast_dispatch = observe, required
    original = sys.argv
    sys.argv = [str(entry), "task", "list", "--global"]
    out, err = io.StringIO(), io.StringIO()
    try:
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            runpy.run_path(str(entry), run_name="__main__")
    except SystemExit as exc:
        if exc.code == 0 and not err.getvalue() and statuses == [200]:
            return [x["id"] for x in json.loads(out.getvalue())["definitions"] if x["name"] == "ipc-mac-row"]
    finally:
        sys.argv = original
        fast._post_unix_json, fast._try_fast_dispatch = post, attempt
    raise RuntimeError("dispatch_failed")


def main():
    import psutil
    from vibe import __version__, _fast_cli, runtime

    root = Path(__file__).resolve().parent
    role = sys.argv[1]
    task = (root / "task").read_text()
    session = os.environ.get("AVIBE_SESSION_ID")
    socket = Path(_fast_cli._resolve_socket_path(os.environ["AVIBE_HOME"]))
    ancestors = {p.pid for p in psutil.Process().parents()} if role == "agent" else set()

    def controller():
        lock = runtime.read_service_instance_lock_record() or {}
        pid = lock.get("pid")
        if pid and lock.get("start_token") and runtime.service_instance_running(pid) and socket.is_socket():
            return [pid, lock["avibe_version"]]
        return None

    while not (root / "stop").exists():
        start = time.monotonic_ns()
        before = controller()
        parent = before[0] if before and before[0] in ancestors else None

        def record(kind, value):
            row = [start, role, os.getpid(), session, parent, __version__, before, controller(), kind, value]
            with (root / "samples").open("a") as stream:
                stream.write(json.dumps(row) + "\n")

        try:
            if before is None:
                record("gap", None)
            else:
                ids = dispatch(root / "old/bin/vibe", _fast_cli, record)
                if not task or ids != [task]:
                    raise RuntimeError("wrong_task")
                record("ok", 200)
        except Disconnected:
            # Closing the listener precedes unlinking its socket by a short
            # interval. Poll only the identity, never replay the command.
            deadline = time.monotonic() + 1
            while controller() == before and time.monotonic() < deadline:
                time.sleep(0.05)
            record("gap", None)
        except Refused:
            raise SystemExit(1) from None
        except Exception:
            record("error", None)
            raise SystemExit(1) from None
        if role == "agent":
            return
        time.sleep(1)


if __name__ == "__main__":
    main()
