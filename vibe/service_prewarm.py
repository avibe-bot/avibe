"""Private, one-shot handoff from the restart supervisor to the service entry."""
from __future__ import annotations

import os
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import subprocess
    from collections.abc import Callable

GO_FD_ENV = "AVIBE_PREWARM_GO_FD"
ACK_FD_ENV = "AVIBE_PREWARM_ACK_FD"
_PARK_SECONDS = 45.0
_TRANSFER_SECONDS = 5.0


def take_barrier() -> tuple[int, int] | None:
    """Run before application imports. Never pass the capability on to a worker."""
    go = os.environ.pop(GO_FD_ENV, None)
    ack = os.environ.pop(ACK_FD_ENV, None)
    if go is None and ack is None:
        return None
    try:
        reader, writer = int(go), int(ack)
        if reader < 3 or writer < 3 or reader == writer:
            os._exit(0)
        os.set_inheritable(reader, False)
        os.set_inheritable(writer, False)
        return reader, writer
    except (TypeError, ValueError, OverflowError, OSError):
        os._exit(0)


def _close(fd: int | None) -> None:
    if fd is not None:
        try:
            os.close(fd)
        except OSError:
            pass  # Never retry a descriptor number that may already have been reused.


def _remaining(deadline: float) -> float:
    import time

    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError
    return remaining


def wait_for_release(reader: int, writer: int) -> float:
    """Import code, not state. No service cleanup (including atexit) on abort."""
    import json
    import select
    import time

    acknowledged = False
    try:
        import config.v2_config  # noqa: F401
        import storage.db  # noqa: F401
        import storage.importer  # noqa: F401
        import storage.migrations  # noqa: F401
        import fastapi  # noqa: F401
        import uvicorn  # noqa: F401
        import core.controller  # noqa: F401

        parked = time.monotonic()
        deadline = parked + _PARK_SECONDS
        data = bytearray()
        while select.select([reader], [], [], _remaining(deadline))[0]:
            chunk = os.read(reader, 65536)
            if not chunk:
                break
            data.extend(chunk)
        else:
            raise TimeoutError
        env = json.loads(data)
        if not isinstance(env, dict) or not env or GO_FD_ENV in env or ACK_FD_ENV in env:
            raise ValueError
        for key in os.environ.keys() - env.keys():
            del os.environ[key]
        for key, value in env.items():
            if not isinstance(value, str):
                raise ValueError
            if os.environ.get(key) != value:
                os.environ[key] = value
        acknowledged = os.write(writer, b"1") == 1
        return parked
    finally:
        _close(reader)
        _close(writer)
        if not acknowledged:
            os._exit(0)


class ServicePrewarm:
    """Owned by the restart exit stack until the ordinary launch handover succeeds."""

    def __init__(self) -> None:
        self.process: subprocess.Popen | None = None
        self.go: int | None = None
        self.ack: int | None = None

    @property
    def pid(self) -> int | None:
        # Only discount an unreaped child: never ignore a recycled numeric pid.
        if self.process is not None and self.process.poll() is None:
            return self.process.pid
        return None

    def start(self) -> None:
        from contextlib import ExitStack
        from vibe import runtime

        try:
            if runtime.systemd_scope_possible():
                return
            launcher = runtime.current_service_launcher()
            # independent_process_env at the owned spawn strips caller context
            # and desktop shell authority. Only login PATH is still pending.
            env = runtime.service_environment(os.environ)
            with ExitStack() as child_ends:
                reader, self.go = os.pipe()
                child_ends.callback(_close, reader)
                os.set_inheritable(self.go, False)
                self.ack, writer = os.pipe()
                child_ends.callback(_close, writer)
                os.set_inheritable(self.ack, False)
                env.update({GO_FD_ENV: str(reader), ACK_FD_ENV: str(writer)})
                # Capture ownership inside the guarded spawn, including an
                # interruption between its return and the caller's next line.
                def capture(process: subprocess.Popen) -> None:
                    self.process = process

                runtime._spawn_owned_process(
                    [launcher.python, launcher.main], "service_stdout.log", "service_stderr.log", env,
                    pass_fds=(reader, writer), hand_over=capture,
                )
        except Exception:
            self.abort()  # Pipe exhaustion or a failed spawn must not prevent the stop.

    def abort(self) -> None:
        _close(self.go)
        self.go = None
        _close(self.ack)
        self.ack = None
        if self.process is not None:
            try:
                if self.process.poll() is None:
                    self.process.kill()
            except ProcessLookupError:
                pass  # It exited on EOF between poll and kill; still reap it.
            # No cold launch until this exact child (and its log writers) is gone.
            self.process.wait()
            self.process = None

    def _transfer(self, env: dict[str, str]) -> bool:
        import json
        import select
        import time

        if self.pid is None:
            return False
        deadline = time.monotonic() + _TRANSFER_SECONDS
        data = memoryview(json.dumps(env).encode("ascii"))
        # A large environment can fill a pipe while imports are still running.
        os.set_blocking(self.go, False)
        while data:
            if not select.select([], [self.go], [], _remaining(deadline))[1]:
                return False
            try:
                written = os.write(self.go, data)
            except BlockingIOError:
                continue
            data = data[written:]
        _close(self.go)
        self.go = None
        return bool(select.select([self.ack], [], [], _remaining(deadline))[0]) and os.read(self.ack, 1) == b"1"

    def adopt(
        self, env: dict[str, str], hand_over: Callable[[subprocess.Popen], None], withdraw: Callable[[int], None],
    ) -> subprocess.Popen | None:
        """Only a failed transfer may return None. Publication errors propagate."""
        try:
            try:
                if not self._transfer(env):
                    return None
            except (OSError, ValueError):
                return None
            _close(self.ack)
            self.ack = None
            process = self.process
            try:
                hand_over(process)
            except BaseException:
                from vibe import runtime

                self.abort()
                runtime._withdraw_quietly(withdraw, process.pid)
                raise
            self.process = None
            return process
        finally:
            self.abort()
