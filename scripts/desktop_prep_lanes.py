"""Run disjoint pure-throughput desktop-shell prep lanes concurrently."""

from __future__ import annotations

import os
import pathlib
import shutil
import subprocess
import sys
import threading
from collections.abc import Sequence
from dataclasses import dataclass
from typing import IO

LaneCommand = tuple[Sequence[str], str]
LaneSpec = tuple[str, Sequence[LaneCommand]]


@dataclass
class LaneResult:
    name: str
    code: int
    reason: str | None = None


def _safe_write(stream: IO[str], text: str, lock: threading.Lock | None = None) -> str | None:
    try:
        if lock is not None:
            with lock:
                stream.write(text)
                stream.flush()
        else:
            stream.write(text)
            stream.flush()
        return None
    except Exception as exc:  # noqa: BLE001
        return f"{type(exc).__name__}: {exc}"


def run_lanes(lanes: Sequence[LaneSpec]) -> int:
    """Execute independent command lanes concurrently with live UTF-8 logging.

    Reconfigures ``sys.stdout`` and ``sys.stderr`` to UTF-8 with
    ``errors='replace'`` before spawning worker threads. Every lane streams
    child output to both ``sys.stdout`` and
    ``$RUNNER_TEMP/desktop-prep-<lane>.log``. If either sink fails mid-stream,
    the error is latched while the consumer thread keeps draining the child's
    pipe to EOF and waits for its real exit code (hard OS-level cancellation
    such as SIGKILL/TerminateProcess cannot run post-cancel cleanup beyond
    already-flushed lines). When multiple lanes fail, all failures and reasons
    are reported to ``sys.stderr`` and the first failing lane's exit code in
    ``lanes`` order is returned.
    """
    out = sys.stdout
    err = sys.stderr
    for stream in (out, err):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            reconfigure(encoding="utf-8", errors="replace")

    log_dir = pathlib.Path(os.environ["RUNNER_TEMP"])
    log_dir.mkdir(parents=True, exist_ok=True)
    lock = threading.Lock()
    results: dict[str, LaneResult] = {}

    def run_lane(name: str, steps: Sequence[LaneCommand]) -> None:
        log_path = log_dir / f"desktop-prep-{name}.log"
        log: IO[str] | None = None
        io_errors: list[str] = []
        try:
            log = log_path.open("w", encoding="utf-8", errors="replace")
        except Exception as exc:  # noqa: BLE001
            io_errors.append(f"log open failed ({type(exc).__name__}: {exc})")

        try:
            for cmd, cwd in steps:
                exe = shutil.which(cmd[0]) or (sys.executable if cmd[0] == "python" else None)
                if not exe:
                    msg = f"executable not found on PATH: {cmd[0]}\n"
                    if log is not None:
                        if err_msg := _safe_write(log, msg):
                            io_errors.append(f"log write failed ({err_msg})")
                    if err_msg := _safe_write(out, f"[{name}] {msg}", lock):
                        io_errors.append(f"stdout write failed ({err_msg})")
                    results[name] = LaneResult(name, 127, f"command not found: {cmd[0]}")
                    return

                try:
                    proc = subprocess.Popen(
                        [exe, *cmd[1:]],
                        cwd=cwd,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.STDOUT,
                        text=True,
                        encoding="utf-8",
                        errors="replace",
                    )
                except OSError as exc:
                    msg = f"failed to launch {cmd[0]} in {cwd}: {exc}\n"
                    if log is not None:
                        if err_msg := _safe_write(log, msg):
                            io_errors.append(f"log write failed ({err_msg})")
                    if err_msg := _safe_write(out, f"[{name}] {msg}", lock):
                        io_errors.append(f"stdout write failed ({err_msg})")
                    results[name] = LaneResult(name, 1, f"launch error ({type(exc).__name__}: {exc})")
                    return

                code = 1
                try:
                    assert proc.stdout is not None
                    for line in proc.stdout:
                        text = line if line.endswith("\n") else f"{line}\n"
                        if log is not None:
                            if err_msg := _safe_write(log, text):
                                if not any(e.startswith("log write failed") for e in io_errors):
                                    io_errors.append(f"log write failed ({err_msg})")
                        if err_msg := _safe_write(out, f"[{name}] {text}", lock):
                            if not any(e.startswith("stdout write failed") for e in io_errors):
                                io_errors.append(f"stdout write failed ({err_msg})")
                finally:
                    if proc.stdout is not None:
                        proc.stdout.close()
                    code = proc.wait()

                if code != 0:
                    detail = f"command {' '.join(cmd)} exited with code {code}"
                    if io_errors:
                        detail = f"{detail}; {'; '.join(io_errors)}"
                    results[name] = LaneResult(name, code, detail)
                    return

            if io_errors:
                results[name] = LaneResult(name, 1, "; ".join(io_errors))
                return
            results[name] = LaneResult(name, 0)
        finally:
            if log is not None:
                try:
                    log.close()
                except Exception as exc:  # noqa: BLE001
                    if name in results and results[name].code == 0:
                        results[name] = LaneResult(
                            name, 1, f"log close failed ({type(exc).__name__}: {exc})"
                        )

    threads = [threading.Thread(target=run_lane, args=(name, steps)) for name, steps in lanes]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    failures: list[LaneResult] = []
    for name, _ in lanes:
        res = results.get(name, LaneResult(name, 1, "lane ended without recording a result"))
        if res.code != 0:
            failures.append(res)

    if failures:
        lines = [
            f"desktop-prep failed ({len(failures)} lane(s); reporting first failure in lane order: {failures[0].name} exit={failures[0].code}):"
        ]
        for fail in failures:
            lines.append(f"  - {fail.name}: exit={fail.code} ({fail.reason or 'non-zero exit'})")
        _safe_write(err, "\n".join(lines) + "\n", lock)
        return failures[0].code
    return 0
