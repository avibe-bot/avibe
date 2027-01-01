"""The ``bash`` tool (C-7 section 5).

Ported from Pi ``packages/coding-agent/src/core/tools/bash.ts`` (MIT, Copyright
(c) 2025 Mario Zechner): the description, parameters, tail truncation, and
status lines are Pi's. Avibe additions: every command is a job handle from its
first moment, so a command still running after the foreground window, or
started with ``watch: true``, is handed to a Watch instead of being killed, and
it runs exactly once either way.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import sys
import time
from dataclasses import replace
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Mapping, Optional

from core.agent_core.cancel import CancelToken
from core.agent_core.messages import TextBlock, ToolCallBlock
from core.agent_core.tools.args import (
    ToolInputError,
    error_result,
    format_number,
    optional_bool_arg,
    optional_number_arg,
    str_arg,
    text_result,
)
from core.agent_core.tools.base import (
    MAX_BYTES,
    MAX_LINES,
    CallInstance,
    JobHost,
    JobStatus,
    ToolContext,
    ToolResult,
    ToolSpec,
)
from core.agent_core.tools.jobs import (
    DID_NOT_START,
    STOP_ABORTED,
    STOP_KILLED,
    STOP_TIMEOUT,
    STOP_WRAPPER_ERROR,
    JobHandOverUnavailable,
    JobStartError,
    LocalJobHost,
    resource_stop,
)
from core.agent_core.tools.job_limit_copy import limit_line
from core.agent_core.tools import folder_words
from core.agent_core.tools.paths import folder_error, os_reason
from core.folder_health import FolderTimeout, command_silence, read_folder
from core.words_of_a_command import said_in, sends
from core.agent_core.tools.output import FINISH_BYTES, JobOutput
from core.agent_core.tools.shell import BLOCKED, Shell, default_shell

logger = logging.getLogger(__name__)

DEFAULT_FOREGROUND_WINDOW_S = 120.0
_MAX_TIMEOUT_S = 2_147_483.647
_PROGRESS_INTERVAL_S = 0.1  # Pi's BASH_UPDATE_THROTTLE_MS
_WATCH_GRACE_S = 0.5
#: In the record of a command that never began: what it was to say has reached nobody (``core.closing_slip``).
NEVER_RAN = {"never_ran": True}
#: ... and what its writer reads of that. The words are shown once his Turn is over, where they can be read (``core.words_of_a_command``).
NEVER_SAID = "If it was to answer the user, end your Turn: they are shown what your last `vibe send` was to say."
SAY_IT_ALONE = ("If any of it was to answer the user, send those words again, alone in one command, in single quotes or a quoted here-document: "
                "then they are shown, even if that does not start either.")
#: From the third one in a row: GPT-6.3 tried 46 to 69 commands before it took the write tool, and somebody sat there and waited
#: (2026-12-31). With it 3, and in the next Turn it tried one again. Only behind these: where a reason is named it can be one
#: that holds for files too.
NONE_STARTS = "No command starts on this machine now; reading and writing files still works."
_PERSON_GRACE_S = 5.0
_MOVED_ASIDE = (
    'Someone wrote to you, so this command was moved aside. It is still running, now as Watch {watch_id}; '
    'starting it again would run it twice. You will get a follow-up message when it finishes.'
)
_SILENT = 'It has given no output. The folder {folder} has not answered for {n} seconds, which may be why.'

BASH_SCHEMA: Mapping[str, Any] = {
    "type": "object",
    "required": ["command"],
    "properties": {
        "command": {"type": "string", "description": "Shell command to execute"},
        "timeout": {"type": "number", "description": "Timeout in seconds (optional, no default timeout)"},
        "watch": {
            "type": "boolean",
            "description": "Start the command as a background Watch and return immediately. Defaults to false.",
        },
    },
}


def bash_description(foreground_window_s: float = DEFAULT_FOREGROUND_WINDOW_S, shell: Optional[Shell] = None) -> str:
    """Pi's description; for PowerShell, its first sentence names PowerShell (C-7 tools.md section 5)."""
    shell = shell or default_shell()
    opening = (
        "Execute a PowerShell command in the current working directory. Returns its output and errors."
        if shell.powershell
        else "Execute a bash command in the current working directory. Returns stdout and stderr."
    )
    description = (
        f"{opening} Output is truncated to "
        f"last {MAX_LINES} lines or {MAX_BYTES // 1024}KB (whichever is hit first). If truncated, the output log is saved "
        "to a file; very large logs keep their beginning and end. Optionally provide a timeout in seconds. "
        f"Commands still running after {format_number(foreground_window_s)} seconds, or started with watch=true, "
        "continue in the background as an Avibe Watch; you get a follow-up message when they finish."
    )
    if shell.windows_powershell:
        description += (
            " This is Windows PowerShell 5.1: it has no && or ||, so separate commands with ; and test $? or "
            "$LASTEXITCODE."
        )
    return description


def _append_status(text: str, status: str) -> str:
    return f"{text}\n\n{status}" if text else status


def _timeout_arg(arguments: Mapping[str, Any]) -> Optional[float]:
    try:
        timeout = optional_number_arg(arguments, "timeout")
    except ToolInputError:
        raise ToolInputError("Invalid timeout: must be a finite number of seconds") from None
    if timeout is None:
        return None
    if timeout <= 0:
        raise ToolInputError("Invalid timeout: must be a finite number of seconds")
    if timeout > _MAX_TIMEOUT_S:
        raise ToolInputError(f"Invalid timeout: maximum is {format_number(_MAX_TIMEOUT_S)} seconds")
    return timeout


async def final_result(output: JobOutput, status: JobStatus, *, note: Optional[str] = None) -> ToolResult:
    """The result of a job that is no longer running, as Pi formats a finished command."""
    await output.finish_off_loop()
    text, truncation = output.render("(no output)")
    if note:
        text = f"{text}\n\n{note}"
    details = {**output.details(truncation), "exit_code": status.exit_code}
    if status.state == "exited":
        from core.agent_core.tools.job_survivors import exit_observation

        if status.exit_code != 0:
            if "".join(BLOCKED.split()) in "".join(text[:2000].split()):  # Windows PowerShell can wrap errors.
                details.update(NEVER_RAN)
            text = _append_status(text, f"Command exited with code {status.exit_code}")
        observation, counts = await exit_observation(os.path.dirname(output.path))
        details.update(counts)
        if observation:
            text = _append_status(text, observation)
        return text_result(text, details=details, is_error=status.exit_code != 0)
    return error_result(_append_status(text, "Command terminated without an exit code"), details=details)


async def stopped_result(output: JobOutput, status_line: str) -> ToolResult:
    """The result of a job that was stopped: the output so far, then why it stopped (``_stopped_line``)."""
    await output.finish_off_loop()
    text, truncation = output.render("")
    details = output.details(truncation)
    if status_line == WRAPPER_ERROR_LINE and output.never_began:
        details = {**details, **NEVER_RAN}
    return error_result(_append_status(text, status_line), details=details)


def _timed_out_line(timeout_s: float) -> str:
    return f"Command timed out after {format_number(timeout_s)} seconds"


#: Avibe change to Pi's ``Command aborted``: an abort is the user's Stop, and the model should know who ended it.
ABORTED_LINE = "Stopped by the user; the command was terminated."


KILLED_LINE = "Command was killed before it finished"
WRAPPER_ERROR_LINE = "Command ended because the job wrapper running it failed"
_NOBODY_KNOWS_WHY = (DID_NOT_START, WRAPPER_ERROR_LINE)
# A reason another owner records (``vibe stop``, a Watch) is named as recorded, if it reads as a name: the
# job's directory is one its command can write to.
_RECORDED_REASON = re.compile(r"^[a-z][a-z0-9_]{0,39}$")


async def _job_stop_line(jobs: JobHost, job_id: str, timeout_s: Optional[float]) -> Optional[str]:
    reason = await asyncio.to_thread(jobs.stop_reason, job_id)
    uncertain = False
    if resource_stop(reason):
        uncertain = not isinstance(jobs, LocalJobHost) or await asyncio.to_thread(jobs.unconfirmed_stop, job_id, reason)
    return _stopped_line(reason, timeout_s, uncertain=uncertain)


def _stopped_line(reason: Optional[str], timeout_s: Optional[float], *, uncertain: bool = False) -> Optional[str]:
    """The status line for a job someone stopped, from the reason recorded when it was stopped.

    Every recorded reason has one (``recovery.md`` T2); ``None`` means no stop was recorded.
    """
    if not reason:
        return None
    if breach := resource_stop(reason):
        return limit_line(*breach, uncertain=uncertain)
    if reason == STOP_TIMEOUT:
        return _timed_out_line(timeout_s) if timeout_s is not None else "Command timed out"
    if reason == STOP_ABORTED:
        return ABORTED_LINE
    if reason == STOP_KILLED:
        return KILLED_LINE
    if reason == STOP_WRAPPER_ERROR:
        return WRAPPER_ERROR_LINE
    if _RECORDED_REASON.match(reason):
        return f"Command was stopped before it finished ({reason})"
    return "Command was stopped before it finished"


async def handover_result(output: JobOutput, watch_id: str, *, moved_aside=False, cwd='', command='') -> ToolResult:
    """Avibe: the command keeps running as a Watch; the model sees the output so far and how to manage it."""
    # A one-shot render reads the whole retained log (head, omitted middle, tail), not one poll's worth.
    await output.poll_off_loop(FINISH_BYTES)
    text, truncation = output.render("(no output yet)")
    text = text.rstrip("\n")
    lines = [
        f"Command is still running and is now Watch {watch_id}. You will get a follow-up message when it finishes.",
        "",
        text,
        "",
    ]
    if moved_aside:
        lines[0] = _MOVED_ASIDE.format(watch_id=watch_id)
    if not output.has_output and isinstance(cwd, str) and cwd and (silent := command_silence(cwd, command)):
        line = _SILENT.format(folder=silent[0], n=silent[1])
        lines.insert(1, line + (' ' + folder_words.MAC_QUESTION if sys.platform == 'darwin' else ''))
    if truncation is None:
        lines.append(output.where())
    lines += [f"Check: vibe watch show {watch_id}", f"Stop: vibe watch remove {watch_id}"]
    return text_result("\n".join(lines), details={**output.details(truncation), "watch_id": watch_id})


async def recovered_result(
    jobs: LocalJobHost, job_id: str, status: JobStatus, watch_id: Optional[str], *, explicit_watch: bool = False
) -> Optional[ToolResult]:
    """The result of a ``bash`` call whose run ended before it committed one (``recovery.md`` T2).

    The one renderer for a crash, a restart, and a Stop: a job handed to ``watch_id``
    gets the hand-over result, a finished job its final output, and a job stopped
    with a recorded reason its output so far and why it stopped. ``None`` means the
    job never ran: the caller commits the synthetic interrupted result. A lost
    job that may have run gets an explicit warning about its possible effects.
    """
    output = JobOutput(jobs, job_id)
    if watch_id is not None:
        try:
            meta = {} if explicit_watch else await asyncio.to_thread(jobs.meta, job_id)
        except (OSError, KeyError, ValueError, RecursionError):
            meta = {}  # An optional folder hint cannot undo an existing Watch.
        return await handover_result(output, watch_id, moved_aside=status.moved_aside,
                                     cwd=meta.get('cwd'), command=meta.get('command'))
    if status.state == "exited":
        return await final_result(output, status)
    if status.state != "gone":
        return None
    line = await _job_stop_line(jobs, job_id, (await asyncio.to_thread(jobs.meta, job_id)).get("timeout_s"))
    if line:
        return await stopped_result(output, line)
    if jobs.started(job_id):
        return text_result(
            "[command cut off; no result recorded. It may already have taken effect, in part or whole: check before running it again]",
            is_error=True,
        )
    return None


async def settle_in_foreground(
    jobs: LocalJobHost,
    call: ToolCallBlock,
    job_id: str,
    *,
    stop: asyncio.Event,
    person_at: float | None = None,
    foreground_window_s: float = DEFAULT_FOREGROUND_WINDOW_S,
) -> tuple[JobStatus, Optional[str]]:
    """Settle a job that survived a restart as its live call would (``recovery.md`` T2).

    The call's foreground window counts from the job's launch (``meta.created_at``),
    so downtime spends it: a window that already passed hands over at once. A job
    still running then goes to a Watch, retried once as ``BashTool`` does; when no
    Watch can take it, it stays in the foreground until it ends. A Stop ends the
    wait and the command, as it ends a live foreground command. Returns the job's
    status and its Watch, if it went to one.
    """
    window_s = foreground_window_s
    if (call.arguments or {}).get("watch") is True:
        window_s = min(window_s, _WATCH_GRACE_S)
    try:
        launched = datetime.fromisoformat(str(jobs.meta(job_id).get("created_at") or "").replace("Z", "+00:00"))
        # A wall clock that stepped back never stretches the window past its length.
        remaining: Optional[float] = min(window_s, window_s - (datetime.now(timezone.utc) - launched).total_seconds())
        cutoff = max(launched.timestamp(), person_at) + _PERSON_GRACE_S if person_at is not None else float('inf')
        moved = cutoff < launched.timestamp() + window_s
        if moved:
            remaining = min(_PERSON_GRACE_S, cutoff - time.time())
    except ValueError:
        remaining = 0.0
        moved = False
    status = await _wait_or_stop(jobs, job_id, max(0.0, remaining or 0.0), stop)
    if status.state != "running":
        return status, None
    error: Optional[Exception] = None
    for _ in range(2):
        if stop.is_set():
            # As the live call checks its Stop before each handover: the Stop ends the command.
            return await _wait_or_stop(jobs, job_id, 0, stop), None
        try:
            return replace(status, moved_aside=moved), await jobs.hand_over(job_id)
        except JobHandOverUnavailable as exc:
            error = exc
            break
        except Exception as exc:
            error = exc
    logger.info("Job %s stays in the foreground: %s", job_id, error)
    return await _wait_or_stop(jobs, job_id, None, stop), None


async def _wait_or_stop(jobs: LocalJobHost, job_id: str, seconds: Optional[float], stop: asyncio.Event) -> JobStatus:
    """The job's status after it ends, ``seconds`` pass (``None``: no limit), or ``stop``, which kills it."""
    if not stop.is_set() and (seconds is None or seconds > 0):
        waiting = asyncio.ensure_future(jobs.wait(job_id, deadline_s=seconds))
        stopped = asyncio.ensure_future(stop.wait())
        try:
            await asyncio.wait({waiting, stopped}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for task in (waiting, stopped):
                if not task.done():
                    task.cancel()
            await asyncio.gather(waiting, stopped, return_exceptions=True)
    if stop.is_set() and jobs.status(job_id).state == "running":
        await jobs.kill(job_id, reason=STOP_ABORTED)
    return jobs.status(job_id)


async def settle_bash_call(jobs: LocalJobHost, call: CallInstance) -> Optional[ToolResult]:
    """The durable result for a ``bash`` call left open by a crash; a running job is handed to Watch first."""
    job_id = jobs.find_job(call)
    if job_id is None:
        return None
    await jobs.enforce_deadline(job_id)
    status = jobs.status(job_id)
    watch_id = await jobs.hand_over(job_id) if status.state == "running" else None
    return await recovered_result(jobs, job_id, status, watch_id)


class BashTool:
    """``jobs`` is the loop's tracking wrapper around the adapter's host; ``bash`` never makes its own."""

    concurrent = True

    def __init__(
        self,
        jobs: JobHost,
        *,
        foreground_window_s: float = DEFAULT_FOREGROUND_WINDOW_S,
        shell: Optional[Shell] = None,
    ) -> None:
        """``shell`` is what ``jobs`` runs commands in (``LocalJobHost.shell``); it names the tool."""
        shell = shell or default_shell()
        self._jobs = jobs
        self._window_s = foreground_window_s
        #: In a row, since the last one that ran. Each Turn has its own tools.
        self._never_started = 0
        self._spec = ToolSpec(
            name="powershell" if shell.powershell else "bash",
            description=bash_description(foreground_window_s, shell),
            input_schema=BASH_SCHEMA,
        )

    @property
    def spec(self) -> ToolSpec:
        return self._spec

    async def execute(self, arguments: Mapping[str, Any], ctx: ToolContext) -> ToolResult:
        result = await self._execute(arguments, ctx)
        if not result.details.get("never_ran"):
            if result.details:  # Else it was not even tried: a wrong argument, a Stop.
                self._never_started = 0
            return result
        lines = []
        if result.content[-1].text.endswith(_NOBODY_KNOWS_WHY):
            self._never_started += 1
            if self._never_started >= 3:
                lines.append(NONE_STARTS)
        token, command = ctx.env.get("AVIBE_SPEECH_CALL") or "", str(arguments.get("command"))
        # Where the token is for rooms alone, the user reads the final message (``core.speech_route.ROOMS_ONLY``).
        if token and not token.startswith("rooms:") and sends(command):
            # GPT-6.3 wrote the same greeting 28 times and never ended (2026-12-31).
            said = said_in(command)
            lines.append(NEVER_SAID if said and said[-1][0] else SAY_IT_ALONE)
        return replace(result, content=(*result.content, *map(TextBlock, lines)))

    async def _execute(self, arguments: Mapping[str, Any], ctx: ToolContext) -> ToolResult:
        try:
            command = str_arg(arguments, "command")
            if "\x00" in command:
                raise ToolInputError("Invalid command: contains a NUL byte")
            timeout = _timeout_arg(arguments)
            watch = optional_bool_arg(arguments, "watch")
        except ToolInputError as exc:
            return error_result(str(exc))
        def check_directory():
            exists, accessible = os.path.isdir(ctx.cwd), os.access(ctx.cwd, os.X_OK)
            env = ctx.env
            if exists and accessible and ctx.defer_command_path:
                # A prompt made while the folder was busy or silent skipped the PATH check.
                # Do it under this same folder deadline, before any launch.
                from core.agent_path import prepend_managed_tools_to_path
                env = dict(ctx.env)
                prepend_managed_tools_to_path(env, base_env=ctx.env, working_dir=ctx.cwd)
            return exists, accessible, env

        try:
            exists, accessible, env = await read_folder(ctx.cwd, check_directory)
        except FolderTimeout as exc:
            return replace(folder_error(exc, folder_words.NOT_STARTED), details=NEVER_RAN)
        if not exists:
            return error_result(f"Working directory does not exist: {ctx.cwd}\nCannot execute {self._spec.name} commands.", details=NEVER_RAN)
        if not accessible:
            return error_result(
                f"Working directory is not accessible: {ctx.cwd}\nCannot execute {self._spec.name} commands.", details=NEVER_RAN
            )
        if ctx.cancel.cancelled:
            return error_result("Command aborted")
        if ctx.call is None:
            # A job is keyed by its call instance; a checkpoint turn's call has none (its policy denies bash first).
            return error_result("Commands cannot run in this turn.")

        # The job host enforces the timeout (its wrapper decides timeout versus exit); bash only reports
        # the recorded reason.
        try:
            job_id = await self._jobs.start(
                command,
                cwd=ctx.cwd,
                env=env,
                timeout_s=timeout,
                call=ctx.call,
            )
        except FolderTimeout as exc:
            # The wrapper cannot run the command without a go decision from start().
            return replace(folder_error(exc, folder_words.NOT_STARTED), details=NEVER_RAN)
        except JobStartError as exc:
            # Where this call has a job already, that one may have run.
            return error_result(str(exc), details=None if isinstance(exc.__cause__, FileExistsError) else NEVER_RAN)
        except OSError as exc:
            logger.warning("Could not start a bash job", exc_info=True)
            return error_result(f"Could not start the command: {os_reason(exc)}.", details=NEVER_RAN)

        # The handover clock starts once the command may run, so the launch never counts against it.
        output = JobOutput(self._jobs, job_id)
        # watch=true still lets a command that ends at once report its own result instead of becoming a Watch.
        window: Optional[float] = min(self._window_s, _WATCH_GRACE_S) if watch else self._window_s
        last_progress = ""

        async def refresh() -> None:
            nonlocal last_progress
            if ctx.on_progress is not None and await output.poll_off_loop():
                tail = output.snapshot().content
                if tail != last_progress:
                    last_progress = tail
                    ctx.on_progress(tail)

        handover_error: Optional[Exception] = None
        while True:
            status = await self._wait_in_foreground(
                job_id, window, ctx.cancel, refresh if ctx.on_progress is not None else None, ctx.person_waiting_since
            )

            if status is not None and status.state != "running" or ctx.cancel.cancelled:
                from core.speech_route import release_shell
                release_shell(ctx.env)
            if status is not None and status.state == "gone":
                # Whoever stopped the job recorded why; the job host or its wrapper may have stopped it first.
                line = await _job_stop_line(self._jobs, job_id, timeout)
                if line:
                    return await stopped_result(output, line)
            if status is not None and status.state != "running":
                note = None
                if watch and handover_error is not None:
                    note = f"[Watch unavailable ({handover_error}); the command ran in the foreground.]"
                return await final_result(output, status, note=note)
            if ctx.cancel.cancelled:
                await self._jobs.kill(job_id, reason=STOP_ABORTED)
                return await stopped_result(output, ABORTED_LINE)
            from core.speech_route import release_shell
            release_shell(ctx.env)
            watch_id, handover_error = await self._hand_over(job_id)
            if watch_id is not None:
                return await handover_result(output, watch_id, moved_aside=bool(status and status.moved_aside),
                                             cwd=None if watch else ctx.cwd, command=command)
            window = None  # No Watch owns it: keep following until it ends or is stopped.

    async def _hand_over(self, job_id: str) -> tuple[Optional[str], Optional[Exception]]:
        """``(watch_id, None)``, or ``(None, error)`` when no Watch owns the job and it stays in the foreground.

        ``hand_over`` raising means no Watch owns the job, and adopt-or-create is idempotent, so one
        failed attempt is tried once more; ``JobHandOverUnavailable`` means there is no Watch to try.
        """
        error: Optional[Exception] = None
        for _ in range(2):
            try:
                return await self._jobs.hand_over(job_id), None
            except JobHandOverUnavailable as exc:
                error = exc
                break
            except Exception as exc:
                error = exc
        logger.info("Job %s stays in the foreground: %s", job_id, error)
        return None, error

    async def _wait_in_foreground(
        self, job_id: str, window: Optional[float], cancel: CancelToken, refresh: Optional[Callable[[], Awaitable[None]]],
        person_waiting_since: Callable[[], float | None] | None,
    ) -> Optional[JobStatus]:
        """Keep the completion wait (and its probe backoff) alive across output refreshes."""
        if cancel.cancelled:
            return None
        started = time.monotonic()
        waiting = asyncio.create_task(self._jobs.wait(job_id, deadline_s=window))
        cancelled = asyncio.create_task(cancel.wait())
        shorten = window is not None and window > _PERSON_GRACE_S and person_waiting_since is not None
        tick = _PROGRESS_INTERVAL_S if refresh is not None or shorten else None
        moved = False
        try:
            while not waiting.done() and not cancel.cancelled:
                if shorten and (since := person_waiting_since()) is not None:
                    cutoff = max(started, since) + _PERSON_GRACE_S
                    if cutoff < started + window and time.monotonic() >= cutoff:
                        # Withdraw only the status wait. The wrapper still owns the command's timeout.
                        waiting.cancel()
                        await asyncio.gather(waiting, return_exceptions=True)
                        moved = True
                        break
                done, _ = await asyncio.wait({waiting, cancelled}, timeout=tick, return_when=asyncio.FIRST_COMPLETED)
                if not done and refresh is not None:
                    await refresh()
            # A running sample may predate the window's end (probe delivery or output refresh
            # can be delayed). Check once at handover, never once per progress tick.
            if not cancel.cancelled and (moved or waiting.result().state == "running"):
                waiting = asyncio.create_task(self._jobs.wait(job_id, deadline_s=0))
                await asyncio.wait({waiting, cancelled}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for task in (waiting, cancelled):
                if not task.done():
                    task.cancel()
            await asyncio.gather(waiting, cancelled, return_exceptions=True)
        if moved and not waiting.cancelled() and waiting.result().state == 'running':
            return replace(waiting.result(), moved_aside=True)
        return None if waiting.cancelled() else waiting.result()
