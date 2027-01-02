"""One-shot Windows avault transport. Only the service supplies a lifetime pipe."""
from __future__ import annotations

from contextlib import ExitStack
from dataclasses import dataclass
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
def _pin(executable: str, digest: str) -> tuple[str, str]:
    # Cache the immutable binary's report, never the result of checking either file on disk.
    from vibe import api

    reply = subprocess.run(
        [executable, "source", "helper"], cwd=Path(executable).parent, stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=api._avault_subprocess_env(executable),
        timeout=5, **isolated_subprocess_kwargs(console=False),
    )
    result = json.loads(reply.stdout) if not reply.returncode else None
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
        name, pin = _pin(launch.exec_path, launch.sha256)
        return Pair(launch, stage_windows_source_helper(launch, name=name, sha256=pin))
    except (api.AvaultError, AvaultVerificationError, OSError, ValueError, subprocess.SubprocessError):
        raise SourceError("helper_unavailable") from None


def pipe() -> tuple[BinaryIO, BinaryIO]:
    read, write = os.pipe()
    return os.fdopen(read, "rb", buffering=0), os.fdopen(write, "wb", buffering=0)


def _spawn(pair: Pair, *, run: bool, inherited: BinaryIO | None) -> subprocess.Popen:
    import msvcrt
    from vibe import api

    launch = pair.launch
    env = api._avault_subprocess_env(launch.exec_path, deliver_run=run, path_anchor=launch.resolved_source_path)
    startup = subprocess.STARTUPINFO()
    if inherited is not None:
        handle = msvcrt.get_osfhandle(inherited.fileno())
        startup.lpAttributeList = {"handle_list": [handle]}
        env["AVAULT_SOURCE_RESULT" if run else "AVAULT_OP_LIFETIME"] = str(handle)
        os.set_handle_inheritable(handle, True)
    try:
        # A command stays in its caller's job with ordinary output streams. The
        # launcher can pass only its own lifetime reader, never the service writer.
        return subprocess.Popen(
            [launch.exec_path, "source", "exchange"], env=env, close_fds=True, startupinfo=startup,
            stdin=subprocess.PIPE, stdout=None if run else subprocess.PIPE,
            stderr=None if run else subprocess.DEVNULL, cwd=None if run else launch.exec_dir,
            **({} if run else isolated_subprocess_kwargs(console=False)),
        )
    finally:
        if inherited is not None:
            inherited.close()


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
            inherited = lifetime
            if run:
                reader, writer = pipe()
                stack.callback(reader.close)
                stack.callback(writer.close)
                inherited = writer
            process = _spawn(pair, run=run, inherited=inherited)
            try:
                if run:
                    # Do not mix a child process's arbitrary stdout with control JSON.
                    # Drain during communicate: the result may exceed pipe capacity.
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
                out, _ = process.communicate(data, timeout=None if run else 180)
                if run:
                    worker.join(5)
                    if worker.is_alive():
                        raise SourceError("failed")
                    out = result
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
