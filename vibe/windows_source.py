"""One-shot Windows avault transport. Only the service supplies a lifetime pipe."""
from __future__ import annotations

from contextlib import ExitStack
from dataclasses import dataclass
import errno
from functools import lru_cache
import json
import os
from pathlib import Path
import subprocess
import threading
from typing import BinaryIO

from core.avault_verification import AvaultVerificationError, VerifiedAvaultLaunch, stage_windows_source_helper
from core.process_isolation import isolated_subprocess_kwargs
from storage.vault_service import SourceError

_LIMIT = 1 << 20


@dataclass(frozen=True)
class Pair:
    launch: VerifiedAvaultLaunch
    image: Path


@lru_cache(maxsize=16)
def _pin(executable: str, digest: str) -> tuple[str, str] | None:
    # Cache the immutable binary's report, never the result of checking either file on disk.
    from vibe import api

    reply = subprocess.run(
        [executable, "source", "helper"], cwd=Path(executable).parent, stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=api._avault_subprocess_env(executable),
        timeout=5, **isolated_subprocess_kwargs(console=False),
    )
    # CLI-only builds either predate the verb (usage exit) or explicitly
    # report no sibling. Neither needs another process on the next page load.
    if reply.returncode == 64:
        return None
    result = json.loads(reply.stdout) if not reply.returncode else None
    if result == {"file": None, "sha256": None}:
        return None
    if (not isinstance(result, dict) or not isinstance(result.get("file"), str)
            or not isinstance(result.get("sha256"), str)):
        raise SourceError("helper_unavailable")
    return result["file"], result["sha256"]


def verified_pair() -> Pair:
    from vibe import api

    try:
        launch = api._prepare_verified_avault_launch()
        if os.name != "nt" or launch.target not in {"windows-x64", "windows-arm64"}:
            raise SourceError("helper_unavailable")
        report = _pin(launch.exec_path, launch.sha256)
        if report is None:
            raise SourceError("helper_unavailable")
        name, pin = report
        return Pair(launch, stage_windows_source_helper(launch, name=name, sha256=pin))
    except (api.AvaultError, AvaultVerificationError, OSError, ValueError, subprocess.SubprocessError):
        raise SourceError("helper_unavailable") from None


def pipe() -> tuple[BinaryIO, BinaryIO]:
    read, write = os.pipe()
    return os.fdopen(read, "rb", buffering=0), os.fdopen(write, "wb", buffering=0)


def _command_stream(fd: int) -> int:
    # A detached caller can lack any of the three standard streams.
    try:
        os.fstat(fd)
    except OSError as exc:
        if exc.errno != errno.EBADF and getattr(exc, "winerror", None) != 6:  # ERROR_INVALID_HANDLE
            raise
        return subprocess.DEVNULL
    return fd


def _spawn(pair: Pair, *, stdio: tuple[int, int, int] | None, inherited: dict[str, BinaryIO]) -> subprocess.Popen:
    import msvcrt
    from vibe import api

    launch = pair.launch
    run = stdio is not None
    env = api._avault_subprocess_env(launch.exec_path, deliver_run=run, path_anchor=launch.resolved_source_path)
    startup = subprocess.STARTUPINFO()
    args = [launch.exec_path, "source", "exchange"]
    if run:
        # Older clients reject this argument before reading a command's stdin.
        args.append("--run-stdio")
    try:
        handles = []
        for name, stream in inherited.items():
            handle = msvcrt.get_osfhandle(stream.fileno())
            handles.append(handle)
            env[name] = str(handle)
            os.set_handle_inheritable(handle, True)
        if handles:
            startup.lpAttributeList = {"handle_list": handles}
        # Specify the three descriptors explicitly: with all three set to None,
        # Popen would not add the caller's redirected streams to the handle list.
        stdin, stdout, stderr = stdio or (subprocess.PIPE, subprocess.PIPE, subprocess.DEVNULL)
        return subprocess.Popen(
            args, env=env, close_fds=True, startupinfo=startup,
            stdin=stdin, stdout=stdout, stderr=stderr, cwd=None if run else launch.exec_dir,
            **({} if run else isolated_subprocess_kwargs(console=False)),
        )
    finally:
        for stream in inherited.values():
            stream.close()


def exchange(pair: Pair, payload: dict, *, lifetime: BinaryIO | None = None, once: dict[str, str] | None = None) -> dict:
    """Submit once. Errors after spawning are ambiguous and can never trigger a replay."""
    operation = payload.get("type")
    run = operation == "deliver.run"
    if (operation in {"source.connect", "source.ensure"}) != (lifetime is not None):
        raise SourceError("failed")
    if operation == "deliver.inject":
        raise SourceError("not_to_file")
    packet = {"once": once, "request": payload} if once else payload
    data = json.dumps(packet, allow_nan=False, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    if len(data) > _LIMIT:
        raise SourceError("too_large")
    try:
        with ExitStack() as stack:
            inherited = {"AVAULT_OP_LIFETIME": lifetime} if lifetime is not None else {}
            stdio = None
            if run:
                # Snapshot before either private pipe can reuse a closed slot.
                stdio = (_command_stream(0), _command_stream(1), _command_stream(2))
                request, send = pipe()
                stack.enter_context(request)
                stack.enter_context(send)
                reader, writer = pipe()
                stack.enter_context(reader)
                stack.enter_context(writer)
                inherited = {"AVAULT_SOURCE_REQUEST": request, "AVAULT_SOURCE_RESULT": writer}
            process = _spawn(pair, stdio=stdio, inherited=inherited)
            try:
                if run:
                    # Read concurrently even during the request write. Neither
                    # pipe is a command stream; either frame may exceed a buffer.
                    result = bytearray()

                    def drain() -> None:
                        try:
                            while len(result) <= _LIMIT:
                                chunk = reader.read(min(65536, _LIMIT + 1 - len(result)))
                                if not chunk:
                                    break
                                result.extend(chunk)
                        except (OSError, ValueError):
                            result.clear()
                        finally:
                            reader.close()

                    worker = threading.Thread(target=drain, daemon=True)
                    worker.start()
                    with send:
                        if send.write(data) != len(data):
                            raise SourceError("failed")
                    process.wait()
                    worker.join(5)
                    if worker.is_alive():
                        raise SourceError("failed")
                    out = result
                else:
                    out, _ = process.communicate(data, timeout=180)
            finally:
                if process.poll() is None:
                    process.kill()
                    process.wait()
                if process.stdin:
                    process.stdin.close()
                if process.stdout:
                    process.stdout.close()
            if process.returncode or not out or len(out) > _LIMIT:
                raise SourceError("failed")
            frame = json.loads(out)
            if not isinstance(frame, dict) or type(frame.get("ok")) is not bool:
                raise SourceError("failed")
            return frame
    except (OSError, ValueError, subprocess.SubprocessError):
        raise SourceError("failed") from None
