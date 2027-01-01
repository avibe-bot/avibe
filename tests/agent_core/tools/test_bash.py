"""C-7 ``bash``: Pi's results over a job handle, foreground-to-Watch handover, and settlement (J3)."""

from __future__ import annotations

import asyncio
import errno
import functools
import os
import signal
import sys
import time
from dataclasses import replace
from datetime import datetime, timezone

import psutil
import pytest

from core.agent_core.agent.jobs import TrackingJobHost
from core.agent_core.cancel import CancelToken
import core.agent_core.tools.bash as bash_module
from core.agent_core.tools.bash import BashTool, settle_bash_call, settle_in_foreground
import core.agent_core.tools.jobs as jobs_module
from core.agent_core.tools.jobs import LocalJobHost
from core.agent_core.tools.shell import Shell
from tests import hang_guard
from tests.agent_core.tools.conftest import instance, result_text

# Starts real job wrappers: none may outlive its test (tests/process_reaper.py).
pytestmark = pytest.mark.reap_processes

LABEL = "Output log (first 1.0MB, then the last 2.0MB in tail.log beside it)"


class Watches:
    """Adopt-or-create keyed by job id, as the adapter's Watch target is."""

    def __init__(self) -> None:
        self.by_job: dict[str, str] = {}

    async def __call__(self, meta) -> str:
        return self.by_job.setdefault(meta["job_id"], f"wch_{len(self.by_job) + 1}")


def _host(tmp_path, watches=None):
    return LocalJobHost(str(tmp_path / "jobs"), on_hand_over=watches)


def _process_gone(pid: int, timeout_s: float = 3.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        try:
            if psutil.Process(pid).status() == psutil.STATUS_ZOMBIE:
                return True
        except psutil.NoSuchProcess:
            return True
        time.sleep(0.02)
    return False


async def test_long_output_keeps_the_tail_and_names_the_full_output(tmp_path, make_ctx):
    result = await BashTool(_host(tmp_path)).execute({"command": "seq 1 2500"}, make_ctx())

    path = result.details["output_path"]
    assert not result.is_error
    # One label in every state: the log keeps everything up to the cap, so it is never promised as complete.
    assert result_text(result).endswith(
        f"2499\n2500\n\n[Showing lines 501-2500 of 2500. Output log (first 1.0MB, then the last 2.0MB in tail.log beside it): {path}]"
    )
    assert open(path).read() == "".join(f"{i}\n" for i in range(1, 2501))


async def test_a_log_bounded_on_disk_is_not_called_the_full_output(tmp_path, make_ctx, monkeypatch):
    """J4: the result says the middle is gone instead of promising a complete file."""
    monkeypatch.setattr(jobs_module, "OUTPUT_HEAD_BYTES", 1000)
    monkeypatch.setattr(jobs_module, "OUTPUT_TAIL_BYTES", 2000)

    result = await BashTool(_host(tmp_path)).execute({"command": "seq 1 100000"}, make_ctx())

    text = result_text(result)
    assert text.startswith("1\n2\n3\n")
    path = result.details["output_path"]
    assert f"100000\n\n\n[Output log (first 1000B, then the last 2.0KB in tail.log beside it): {path}]" in text
    assert "Full output" not in text
    assert result.details["omitted_bytes"] == len("".join(f"{i}\n" for i in range(1, 100001))) - 3000


async def test_a_completed_overlong_line_reports_its_size(tmp_path, make_ctx):
    """Avibe fix to Pi: the partial-line notice names the size of the last line even once it is complete."""
    command = "head -c 60000 /dev/zero | tr '\\0' x; echo"

    result = await BashTool(_host(tmp_path)).execute({"command": command}, make_ctx())

    path = result.details["output_path"]
    assert result_text(result).endswith(
        f"\n\n[Showing last 50.0KB of line 1 (line is 58.6KB). Output log (first 1.0MB, then the last 2.0MB in tail.log beside it): {path}]"
    )


async def test_a_line_longer_than_the_normalizer_keeps_reports_its_whole_size(tmp_path, make_ctx):
    command = "head -c 900000 /dev/zero | tr '\\0' x; echo"

    result = await BashTool(_host(tmp_path)).execute({"command": command}, make_ctx())

    assert "[Showing last 50.0KB of line 1 (line is 878.9KB). " in result_text(result)


async def test_output_past_the_head_names_where_its_end_is(tmp_path, make_ctx):
    """Between the 1 MiB head and the 3 MiB bound nothing is dropped, but the end is only in tail.log."""
    result = await BashTool(_host(tmp_path)).execute({"command": "seq 1 200000"}, make_ctx())

    path = result.details["output_path"]
    assert result_text(result).endswith(f"[Showing lines 198001-200000 of 200000. {LABEL}: {path}]")
    with open(os.path.join(os.path.dirname(path), "tail.log"), encoding="utf-8") as handle:
        header, rest = handle.read().split("\n", 1)
    assert header == f"[output from byte {os.path.getsize(path)}]"
    assert rest.endswith("199999\n200000\n")


@pytest.mark.parametrize(("arguments", "expected"), [({"command": "printf '%s' \ud800"}, "\ufffd")])
async def test_a_lone_surrogate_in_the_command_is_sanitized(tmp_path, make_ctx, arguments, expected):
    result = await BashTool(_host(tmp_path)).execute(arguments, make_ctx())

    assert (result.is_error, result_text(result)) == (False, expected)


async def test_a_non_zero_exit_is_an_error_result(tmp_path, make_ctx):
    result = await BashTool(_host(tmp_path)).execute({"command": "echo oops >&2; exit 3"}, make_ctx())

    assert result.is_error
    assert result_text(result) == "oops\n\n\nCommand exited with code 3"


@pytest.mark.skipif(sys.platform not in ('linux', 'darwin'), reason='POSIX session report')
@pytest.mark.parametrize('code', [0, 7])
async def test_exit_names_live_children_without_stopping_or_rewriting_output(tmp_path, make_ctx, code):
    # Job status alone cannot show what a foreground or recovered Agent actually receives.
    host = _host(tmp_path)
    command = f'printf done; sleep 15 >/dev/null 2>&1 & echo $! > child; exit {code}'
    result = await BashTool(TrackingJobHost(host)).execute({'command': command}, make_ctx())
    pid = int((tmp_path / 'child').read_text())
    try:
        suffix = f'\n\nCommand exited with code {code}' if code else ''
        expected = f'done{suffix}\n\nStill running after this command: sleep (pid {pid}).'
        assert result_text(result) == expected
        assert result.is_error == bool(code)
        assert result.details['remaining_programs'] == ['sleep']
        assert result.details['exit_code'] == code
        assert psutil.Process(pid).is_running()
        recovered = await settle_bash_call(host, instance())
        assert result_text(recovered) == expected
        assert (tmp_path / 'jobs' / result.details['job_id'] / 'output.log').read_bytes() == b'done'
    finally:
        await host.kill(result.details['job_id'])


@pytest.mark.skipif(sys.platform not in ('linux', 'darwin'), reason='POSIX session report')
async def test_no_line_for_short_lived_or_absent_children(tmp_path, make_ctx):
    # A first glance at exit alone would turn a short shutdown into a false alarm.
    result = await BashTool(_host(tmp_path)).execute({'command': 'sleep 0.25 & printf done'}, make_ctx())
    assert result_text(result) == 'done'
    assert result.details['remaining_programs'] == []


@pytest.mark.skipif(sys.platform not in ('linux', 'darwin'), reason='POSIX session report')
async def test_exit_line_bounds_programs_and_rejects_untrusted_job_evidence(tmp_path):
    # Real jobs don't deterministically cover hostile names, replacement with a
    # FIFO, or truncation across many programs. Exercise the same result reader.
    import json
    from core.agent_core.tools.job_survivors import exit_observation

    report = tmp_path / 'remaining'
    rows = [[n, 'chrome'] for n in range(411, 415)] + [[420, 'node']]
    report.write_text(json.dumps(rows))
    assert await exit_observation(str(tmp_path)) == (
        'Still running after this command: chrome ×4 (pid 411, 412, 413, 414), node (pid 420).',
        {'remaining_programs': ['chrome', 'node']},
    )
    rows += [[421, '/not/a/path\\nwith\\x1bcontrol'], [422, 'a'], [423, 'b'], [424, 'c'], [425, 'd'], [426, 'e']]
    report.write_text(json.dumps(rows))
    line, counts = await exit_observation(str(tmp_path))
    assert line.endswith('path_with_control (pid 421), a (pid 422), b (pid 423), and 3 more.')
    assert len(line.splitlines()) == 1 and '/not' not in line
    assert len(counts['remaining_programs']) == 8
    report.write_text('[[false, "name"]]')
    assert not (await exit_observation(str(tmp_path)))[0]
    report.unlink()
    os.mkfifo(report)
    assert not (await exit_observation(str(tmp_path)))[0]


async def test_an_out_of_range_timeout_is_an_error_result(tmp_path, make_ctx):
    result = await BashTool(_host(tmp_path)).execute({"command": "true", "timeout": 10**400}, make_ctx())

    assert result.is_error
    assert result_text(result) == "Invalid timeout: must be a finite number of seconds"


async def test_a_nul_byte_in_the_command_is_an_error_result(tmp_path, make_ctx):
    result = await BashTool(_host(tmp_path)).execute({"command": "echo a\x00b"}, make_ctx())

    assert result.is_error
    assert result_text(result) == "Invalid command: contains a NUL byte"


async def test_only_the_recorded_reason_makes_a_gone_job_a_timeout(tmp_path, make_ctx, monkeypatch):
    """A wrapper failure inside a short timeout is reported as what it was, not as the timeout."""
    monkeypatch.setattr(jobs_module, "OUTPUT_HEAD_BYTES", 10)
    host = _host(tmp_path)
    real_start = host.start

    async def start_with_a_distant_deadline(*args, **kwargs):
        # bash keeps the call's 1 s timeout; the job's own deadline lies past the test, so only the
        # wrapper failure stops it, however long the launch takes.
        return await real_start(*args, **{**kwargs, "timeout_s": 3600.0})

    monkeypatch.setattr(host, "start", start_with_a_distant_deadline)
    go = tmp_path / "go"
    command = f"until [ -e {go} ]; do sleep 0.01; done; seq 1 1000; sleep 30"
    running = asyncio.ensure_future(BashTool(host).execute({"command": command, "timeout": 1.0}, make_ctx()))
    found: list[str] = []

    def wrapper_started() -> bool:
        # A call that ended before its wrapper wrote a pid surfaces its own result here.
        assert not running.done(), running.result()
        if not found and (job_id := host.find_job(instance())) is not None:
            found.append(job_id)
        return bool(found) and os.path.exists(os.path.join(host.job_dir(found[0]), "pid"))

    await hang_guard.until(wrapper_started, "the job wrapper to write its pid")
    job_id = found[0]
    # The wrapper cannot write its tail snapshot once the head is full, as on a full disk.
    wrapper_pid = open(os.path.join(host.job_dir(job_id), "pid")).read().strip()
    os.mkdir(os.path.join(host.job_dir(job_id), f"tail.log.{wrapper_pid}.tmp"))
    go.touch()  # only now does the command write

    result = await asyncio.wait_for(running, timeout=10)

    assert host.stop_reason(job_id) == "wrapper_error"
    assert result.is_error and "never_ran" not in result.details  # It ran: only what it wrote could not be kept.
    assert result_text(result).endswith("Command ended because the job wrapper running it failed")


@pytest.mark.parametrize("failure", ["cwd_missing", "cwd_not_accessible", "jobs_dir_not_writable", "shell_missing"])
async def test_a_command_that_cannot_start_has_a_defined_result(tmp_path, make_ctx, failure):
    if failure != "cwd_missing" and hasattr(os, "geteuid") and os.geteuid() == 0:
        pytest.skip("root ignores file modes")
    cwd, jobs_dir, shell = tmp_path, tmp_path / "jobs", None
    if failure == "cwd_missing":
        cwd = tmp_path / "gone"
    elif failure == "cwd_not_accessible":
        cwd = tmp_path / "locked"
        cwd.mkdir(mode=0o000)
    elif failure == "jobs_dir_not_writable":
        jobs_dir.mkdir(mode=0o555)
    else:
        shell = Shell(str(tmp_path / "no-such-shell"))
    locked = {"cwd_not_accessible": cwd, "jobs_dir_not_writable": jobs_dir}.get(failure)
    try:
        host = LocalJobHost(str(jobs_dir), shell=shell)
        result = await BashTool(host).execute({"command": f"touch {tmp_path / 'ran'}"}, make_ctx(cwd=str(cwd)))
    finally:
        if locked is not None:
            os.chmod(locked, 0o755)

    expected = {
        "cwd_missing": f"Working directory does not exist: {cwd}\nCannot execute bash commands.",
        "cwd_not_accessible": f"Working directory is not accessible: {cwd}\nCannot execute bash commands.",
        "jobs_dir_not_writable": "Could not start the command: permission denied.",
        # The wrapper cannot spawn the shell: it records wrapper_error, and the result says so.
        "shell_missing": "Command ended because the job wrapper running it failed",
    }[failure]
    assert (result.is_error, result_text(result)) == (True, expected)
    assert not (tmp_path / "ran").exists()
    assert result.details["never_ran"] is True  # What it was to say to somebody has reached nobody.


SHOWN = "If it was to answer the user, end your Turn: they are shown what your last `vibe send` was to say."
ALONE = ("If any of it was to answer the user, send those words again, alone in one command, in single quotes or a quoted here-document: "
         "then they are shown, even if that does not start either.")


@pytest.mark.parametrize("command, token, told", [
    ("vibe send main/1 <<'M'\nHi\nM", "call", SHOWN), ("vibe send main/1 <<'M'\nHi\nM", None, None), ("ls", "call", None),
    # Nothing is promised that is not kept: these words are not read, and so not shown.
    ("make && vibe send main/1 <<'M'\nBuilt.\nM", "call", ALONE), ("vibe send main/1 <<M\nHi $x\nM", "call", ALONE), ("vibe send --edit main/3 <<'M'\nHi\nM", "call", ALONE),
    # There the user reads the final message.
    ("vibe send main/1 <<'M'\nHi\nM", "rooms:call", None),
])
async def test_who_wanted_to_speak_is_told_what_becomes_of_the_words(tmp_path, make_ctx, command, token, told):
    """Else it tries for ever: GPT-6.3 wrote the same greeting 28 times (2026-12-31)."""
    ctx = make_ctx(cwd=str(tmp_path / "gone"))
    ctx = replace(ctx, env={**ctx.env, **({"AVIBE_SPEECH_CALL": token} if token else {})})
    result = await BashTool(_host(tmp_path)).execute({"command": command}, ctx)
    assert [block.text for block in result.content][1:] == ([told] if told else [])


NONE_STARTS = "No command starts on this machine now; reading and writing files still works."


async def test_from_the_third_that_does_not_start_on_it_is_told_what_still_works(tmp_path, make_ctx):
    """Else it digs on: GPT-6.3 tried 46 to 69 commands before it took the write tool (2026-12-31)."""
    tool, n = BashTool(LocalJobHost(str(tmp_path / "jobs"), shell=Shell(str(tmp_path / "no-such-shell")))), iter(range(9))

    async def run(command="ls", *, token=None):
        ctx = make_ctx(tool_call_id=f"toolu_{next(n)}")
        result = await tool.execute({"command": command}, replace(ctx, env={**ctx.env, **({"AVIBE_SPEECH_CALL": token} if token else {})}))
        assert result.details["never_ran"] is True
        return [block.text for block in result.content][1:]

    assert [await run(), await run(), await run(), await run()] == [[], [], [NONE_STARTS], [NONE_STARTS]]
    # In front of what becomes of his words, which is the last thing it reads.
    assert await run("vibe send main/1 <<'M'\nHi\nM", token="call") == [NONE_STARTS, SHOWN]


@pytest.mark.parametrize("said, told", [
    (["The command did not start."] * 3, [False, False, True]),
    # One that ran begins the count anew, whatever became of it; a wrong argument says nothing of the machine.
    (["The command did not start."] * 2 + ["ran"] + ["The command did not start."] * 3, [False] * 5 + [True]),
    (["The command did not start."] * 2 + ["Invalid timeout"] + ["The command did not start."], [False] * 3 + [True]),
    # Where the reason stands there it can hold for files too: a full disk, a folder that is gone or silent.
    (["Could not start the command: no space left on device."] * 4, [False] * 4), (["Working directory does not exist: /a\nCannot execute bash commands."] * 4, [False] * 4),
])
async def test_what_is_said_of_the_machine_is_said_only_where_it_is_true(tmp_path, make_ctx, monkeypatch, said, told):
    from core.agent_core.tools.args import error_result
    from core.agent_core.tools.bash import NEVER_RAN

    tool, rest = BashTool(_host(tmp_path)), iter(said)

    async def one(_arguments, _ctx):
        text = next(rest)
        return error_result(text, details={"exit_code": 1} if text == "ran" else None if text.startswith("Invalid") else NEVER_RAN)

    monkeypatch.setattr(tool, "_execute", one)
    assert [NONE_STARTS in [block.text for block in (await tool.execute({"command": "ls"}, make_ctx())).content] for _ in said] == told


async def test_the_host_an_agent_gives_its_tools_knows_all_that_they_ask(tmp_path, make_ctx):
    """It passes on only what it names. For want of one name a shell that could not start was a fault of the tool, and nobody was told."""
    from core.agent_core.tools.base import JobHost

    asked = {name for name, value in vars(JobHost).items() if callable(value) and not name.startswith("_")}
    assert "never_began" in asked and not [name for name in asked if not callable(getattr(TrackingJobHost, name, None))]
    host = TrackingJobHost(LocalJobHost(str(tmp_path / "jobs"), shell=Shell(str(tmp_path / "no-such-shell"))))
    ctx = make_ctx()
    result = await BashTool(host).execute({"command": "vibe send main/1 <<'M'\nHi\nM"}, replace(ctx, env={**ctx.env, "AVIBE_SPEECH_CALL": "call"}))
    assert result.is_error and result.details["never_ran"] is True and result.content[-1].text == SHOWN


async def test_a_call_that_has_a_job_already_may_have_run(tmp_path, make_ctx):
    """As after a restart. The folder was there before it was asked for a second time."""
    host = TrackingJobHost(_host(tmp_path))
    first = await BashTool(host).execute({"command": "echo one"}, make_ctx())
    again = await BashTool(host).execute({"command": "echo one"}, make_ctx())
    assert not first.is_error and again.is_error and "already has a job" in result_text(again) and "never_ran" not in again.details


async def test_a_powershell_that_policy_holds_back_ran_nothing(tmp_path, make_ctx):
    """Its message comes in lines as wide as the console. A command that fails by itself did run."""
    said = "Bootstrap : The powershell tool cannot\nrun here: this PowerShell is in\nConstrainedLanguage mode. Nothing was run."
    for words, never_ran in ((said, True), ("The powershell tool is fine", None)):
        result = await BashTool(_host(tmp_path / str(never_ran))).execute({"command": f"printf '%s' '{words}'; exit 1"}, make_ctx(tool_call_id=f"toolu_{never_ran}"))
        assert result.is_error and result.details.get("never_ran") is never_ran


async def test_stdin_is_closed(tmp_path, make_ctx):
    started = time.monotonic()
    result = await BashTool(_host(tmp_path)).execute({"command": 'read x; echo "rc=$?"'}, make_ctx())

    assert result_text(result) == "rc=1\n"
    assert time.monotonic() - started < 5


async def test_timeout_kills_the_tree_including_background_children(tmp_path, make_ctx):
    command = f"sleep 30 & echo $! > {tmp_path / 'bg.pid'}; echo started; sleep 30"

    result = await BashTool(_host(tmp_path)).execute({"command": command, "timeout": 1.5}, make_ctx())

    assert result.is_error
    assert result_text(result) == "started\n\n\nCommand timed out after 1.5 seconds"
    assert _process_gone(int((tmp_path / "bg.pid").read_text()))


async def test_progress_ticks_do_not_restart_job_wait(tmp_path, make_ctx, monkeypatch):
    host = _host(tmp_path)
    waits = 0
    real_wait = host.wait

    async def counted_wait(*args, **kwargs):
        nonlocal waits
        waits += 1
        return await real_wait(*args, **kwargs)

    monkeypatch.setattr(host, "wait", counted_wait)
    # Release the real command only after multiple quiet progress ticks, not after a
    # wall-clock delay that might elapse before the first poll on a busy machine.
    polls = 0
    real_poll = bash_module.JobOutput.poll_off_loop
    finish = tmp_path / "finish"

    async def counted_poll(output):
        nonlocal polls
        changed = await real_poll(output)
        polls += 1
        if polls == 5:
            finish.touch()
        return changed

    monkeypatch.setattr(bash_module.JobOutput, "poll_off_loop", counted_poll)
    result = await BashTool(TrackingJobHost(host)).execute(
        {"command": "while [ ! -f finish ]; do sleep 0.05; done; echo final", "timeout": 10},
        make_ctx(on_progress=lambda _: None),
    )

    assert result_text(result) == "final\n"
    assert polls >= 5
    assert waits == 1


async def test_abort_kills_the_command(tmp_path, make_ctx):
    cancel = CancelToken()
    seen = []

    def progress(tail):
        seen.append(tail)
        cancel.cancel()

    ctx = make_ctx(cancel=cancel, on_progress=progress)
    result = await BashTool(_host(tmp_path)).execute(
        {"command": f"echo $$ > {tmp_path / 'sh.pid'}; echo started; sleep 30"}, ctx
    )

    assert seen == ["started\n"]
    assert result.is_error
    assert result_text(result) == "started\n\n\nStopped by the user; the command was terminated."
    assert _process_gone(int((tmp_path / "sh.pid").read_text()))


@pytest.mark.parametrize(
    ("arguments", "abort", "expected"),
    [
        ({"command": "echo started; sleep 30", "timeout": 1.5}, False, "started\n\n\nCommand timed out after 1.5 seconds"),
        ({"command": "echo started; sleep 30"}, True, "started\n\n\nStopped by the user; the command was terminated."),
    ],
    ids=["timeout", "abort"],
)
async def test_stops_are_reported_through_the_agents_job_host(tmp_path, make_ctx, arguments, abort, expected):
    """bash gets the loop's TrackingJobHost (Agent.jobs); reasoned kills and stop reasons pass through it."""
    cancel = CancelToken()
    ctx = make_ctx(cancel=cancel, on_progress=lambda tail: abort and cancel.cancel())

    result = await BashTool(TrackingJobHost(_host(tmp_path))).execute(arguments, ctx)

    assert (result.is_error, result_text(result)) == (True, expected)


@pytest.mark.parametrize("caller", ["host", "bash"])
async def test_only_a_live_wrapper_decides_at_the_deadline(tmp_path, make_ctx, monkeypatch, caller):
    """Only the wrapper sees the shell exit; the host and bash leave a live wrapper a grace, then stop the job."""
    monkeypatch.setattr(jobs_module, "_WRAPPER_DECIDES_S", 0.6)
    quick_kill = functools.partial(jobs_module._terminate_group, timeout_s=0.3)
    monkeypatch.setattr(jobs_module, "_terminate_group", quick_kill)
    host = _host(tmp_path)
    sh_pid = tmp_path / "sh.pid"
    sh_pid_tmp = tmp_path / "sh.pid.tmp"
    command = f"echo $$ > {sh_pid_tmp} && mv {sh_pid_tmp} {sh_pid}; sleep 30"
    if caller == "bash":
        running = asyncio.ensure_future(BashTool(host).execute({"command": command, "timeout": 60}, make_ctx()))
        job_id = None
        while job_id is None:
            await asyncio.sleep(0.01)
            job_id = host.find_job(instance())
    else:
        job_id = await host.start(
            command,
            cwd=str(tmp_path),
            env={"PATH": os.environ["PATH"]},
            timeout_s=60,
            call=instance(),
        )
        running = asyncio.ensure_future(host.wait(job_id, deadline_s=None))
    wrapper_pid = os.path.join(host.job_dir(job_id), "pid")
    wrapper_pid_val = None
    while True:
        if sh_pid.exists():
            try:
                with open(wrapper_pid, encoding="utf-8") as handle:
                    text = handle.read().strip()
                if text:
                    wrapper_pid_val = int(text)
                    break
            except (OSError, ValueError):
                pass
        await asyncio.sleep(0.01)
    os.kill(wrapper_pid_val, signal.SIGSTOP)  # the wrapper can no longer decide
    shell_pid = int(sh_pid.read_text())
    # The deadline passes now, whatever the launch took; the host reads it from meta.json.
    meta = host.meta(job_id)
    meta["deadline_at"] = jobs_module._iso(datetime.now(timezone.utc))
    host._write_meta(job_id, meta)

    await asyncio.sleep(0.3)  # past the deadline, inside the grace
    alive_in_grace = psutil.pid_exists(shell_pid) and psutil.Process(shell_pid).status() != psutil.STATUS_ZOMBIE
    outcome = await asyncio.wait_for(running, timeout=10)

    assert alive_in_grace
    assert host.stop_reason(job_id) == "timeout"
    if caller == "bash":
        assert result_text(outcome).endswith("Command timed out after 60 seconds")
    else:
        assert outcome.state == "gone"
    assert _process_gone(shell_pid)


@pytest.mark.parametrize("command", ["yes", "yes $'a\\rb'"], ids=["lines", "redraws"])
async def test_a_flood_of_output_never_stalls_the_event_loop(tmp_path, make_ctx, command):
    """Every Session shares the event loop: following a job's output may not hold it, so an abort still lands."""
    cancel = CancelToken()
    lags: list[float] = []

    async def ticker():
        while True:
            before = time.monotonic()
            await asyncio.sleep(0.01)
            lags.append(time.monotonic() - before)

    ticking = asyncio.ensure_future(ticker())
    asyncio.get_running_loop().call_later(1.0, cancel.cancel)
    started = time.monotonic()
    try:
        result = await BashTool(_host(tmp_path)).execute(
            {"command": command}, make_ctx(cancel=cancel, on_progress=lambda tail: None)
        )
    finally:
        ticking.cancel()

    assert result_text(result).endswith("Stopped by the user; the command was terminated.")
    assert time.monotonic() - started < 6.0
    # Following the output costs the loop about 0.1 s at worst (it took 3 to 5 s on the loop before);
    # the host's own small reads may add a slow disk's latency on top (ledger A56).
    assert max(lags) < 1.5, max(lags)


async def test_a_result_never_waits_behind_busy_file_tools(tmp_path, make_ctx):
    """asyncio's default executor is the file tools'; following a job's output has a pool of its own."""
    import threading

    release = threading.Event()
    busy = [asyncio.ensure_future(asyncio.to_thread(release.wait, 10)) for _ in range(64)]
    started = time.monotonic()
    try:
        result = await BashTool(_host(tmp_path)).execute({"command": "echo hi"}, make_ctx())
        took = time.monotonic() - started
    finally:
        release.set()
        await asyncio.gather(*busy)

    assert result_text(result) == "hi\n"
    assert took < 3.0


async def test_a_handover_shows_the_latest_output_however_much_came_before(tmp_path):
    """A one-shot render reads the whole retained log: head, the omitted middle if any, and the tail.

    A fresh ``JobOutput`` (settlement, a recovery handover) renders a job whose end is already on disk.
    """
    host = _host(tmp_path, Watches())
    job_id = await host.start(
        "seq 1 300000; sleep 30",
        cwd=str(tmp_path),
        env={"PATH": os.environ["PATH"]},
        timeout_s=None,
        call=instance(),
    )
    tail = os.path.join(host.job_dir(job_id), "tail.log")
    try:
        for _ in range(500):  # the wrapper snapshots tail.log four times a second
            if os.path.exists(tail) and open(tail, "rb").read().endswith(b"\n300000\n"):
                break
            await asyncio.sleep(0.02)

        result = await settle_bash_call(host, instance())

        text = result_text(result)
        assert text.startswith("Command is still running and is now Watch wch_1.")
        assert "\n300000\n" in text
    finally:
        await host.kill(job_id)


async def test_the_foreground_window_hands_over_and_the_command_runs_once(tmp_path, make_ctx):
    watches = Watches()
    host = _host(tmp_path, watches)
    command = f"echo run >> {tmp_path / 'counter'}; echo working; sleep 2; echo finished"

    result = await BashTool(host, foreground_window_s=1.0).execute({"command": command}, make_ctx())

    job_id = result.details["job_id"]
    path = host.output_path(job_id)
    text = result_text(result)
    assert not result.is_error
    assert text.startswith(
        "Command is still running and is now Watch wch_1. You will get a follow-up message when it finishes.\n\n"
    )
    # A running job's log may still pass the on-disk cap, so it is never called the full output (J4).
    assert text.endswith(
        f"\n\nOutput log (first 1.0MB, then the last 2.0MB in tail.log beside it): {path}\nCheck: vibe watch show wch_1\nStop: vibe watch remove wch_1"
    )
    assert (await host.wait(job_id, deadline_s=5)).exit_code == 0
    assert open(path).read() == "working\nfinished\n"
    assert (tmp_path / "counter").read_text() == "run\n"
    assert watches.by_job == {job_id: "wch_1"}


@pytest.mark.parametrize('case', ['cwd', 'literal', 'output', 'other', 'explicit'])
async def test_silence_explains_only_a_quiet_foreground_handover(tmp_path, make_ctx, monkeypatch, case):
    """A person already waiting gets a fresh window. Never blame a neighbouring folder or hide output."""
    from core.folder_health import report_folder

    watches = Watches()
    host = _host(tmp_path, watches)
    literal = tmp_path / 'quiet'
    cwd = tmp_path / 'project' / 'child'
    cwd.mkdir(parents=True)
    report_folder(literal, 'hang')
    monkeypatch.setattr(bash_module, '_PERSON_GRACE_S', 0.4)
    started = None
    real_start = host.start

    async def start(*args, **kwargs):
        nonlocal started
        job_id = await real_start(*args, **kwargs)
        started = time.monotonic()
        if case == 'cwd':
            report_folder(cwd.parent, 'hang')
        return job_id

    monkeypatch.setattr(host, 'start', start)
    ctx = make_ctx(cwd=str(cwd))
    if case == 'cwd':
        ctx = replace(ctx, person_waiting_since=lambda: 1.0)
    prefix = "printf '\\r'; " if case == 'output' else ''
    path = str(literal) + ('-other' if case == 'other' else '/file')
    try:
        result = await BashTool(host, foreground_window_s=1.5 if case == 'cwd' else 0.6).execute(
            {'command': f'{prefix}sleep 5 # {path}', 'watch': case == 'explicit'}, ctx,
        )
        lines = result_text(result).splitlines()
        if case == 'cwd':
            assert 0.39 <= time.monotonic() - started < 1.4
            assert lines[0] == ('Someone wrote to you, so this command was moved aside. It is still running, now as '
                                'Watch wch_1; starting it again would run it twice. You will get a follow-up message when it finishes.')
        else:
            assert lines[0] == 'Command is still running and is now Watch wch_1. You will get a follow-up message when it finishes.'
        if case in ('cwd', 'literal'):
            folder = cwd.parent if case == 'cwd' else literal
            assert lines[1].startswith(f'It has given no output. The folder {folder} has not answered for ')
            assert ' seconds, which may be why.' in lines[1]
            assert ("A question from macOS may be waiting on the Mac's screen." in lines[1]) == (os.sys.platform == 'darwin')
        else:
            assert lines[1] == ''
    finally:
        report_folder(literal, None)
        report_folder(cwd.parent, None)
        for job_id in watches.by_job:
            await host.kill(job_id)


class SteppedClock:
    """The job host's monotonic wait clock, moved only by the test."""

    def __init__(self) -> None:
        self.now = 0.0
        self.read = asyncio.Event()

    def monotonic(self) -> float:
        self.read.set()
        return self.now


async def test_watch_true_returns_at_once(tmp_path, make_ctx, monkeypatch):
    """At the 0.5 s grace after the command may run, however long the launch itself took."""
    clock = SteppedClock()
    host = _host(tmp_path, Watches())
    real_start = host.start

    async def slow_start(*args, **kwargs):
        job_id = await real_start(*args, **kwargs)
        monkeypatch.setattr(jobs_module, "time", clock)
        clock.now = 100.0  # the launch took 100 s; the grace counts from here
        return job_id

    monkeypatch.setattr(host, "start", slow_start)
    running = asyncio.ensure_future(BashTool(host).execute({"command": "sleep 30", "watch": True}, make_ctx()))

    async def next_read() -> None:
        clock.read.clear()
        reading = asyncio.ensure_future(clock.read.wait())
        await hang_guard.within(
            asyncio.wait({reading, running}, return_when=asyncio.FIRST_COMPLETED), "bash to read its clock or end"
        )
        reading.cancel()

    try:
        while clock.now != 100.0:
            assert not running.done(), running.result()  # a call that failed to start
            await next_read()
        clock.now = 100.49
        # The host reads 100.49, then comes back for another reading: it decided to keep waiting.
        await next_read()
        await next_read()
        assert not running.done()
        clock.now = 100.5
        result = await asyncio.wait_for(running, timeout=10)
    finally:
        running.cancel()
        monkeypatch.setattr(jobs_module, "time", time)  # Real clock for cleanup.

    assert result_text(result).startswith("Command is still running and is now Watch wch_1.")
    assert host.status(result.details["job_id"]).state == "running"
    await host.kill(result.details["job_id"])


async def test_watch_true_keeps_the_result_of_a_command_that_already_ended(tmp_path, make_ctx, monkeypatch):
    """A handover is decided only after a fresh status, so a command that has ended keeps its own result."""
    monkeypatch.setattr(bash_module, "_WATCH_GRACE_S", 30.0)  # the command surely ends within it
    watches = Watches()

    result = await BashTool(_host(tmp_path, watches)).execute({"command": "exit 3", "watch": True}, make_ctx())

    assert result.is_error
    assert result_text(result) == "(no output)\n\nCommand exited with code 3"
    assert watches.by_job == {}


@pytest.mark.parametrize("refreshing_output", [True, False], ids=["slow-refresh", "delayed-wait"])
async def test_handover_rechecks_a_command_that_ended_after_last_sample(tmp_path, make_ctx, monkeypatch, refreshing_output):
    watches = Watches()
    host = _host(tmp_path, watches)
    refreshing = asyncio.Event()
    window_ended = asyncio.Event()
    real_wait, real_poll = host.wait, bash_module.JobOutput.poll_off_loop
    finish = tmp_path / "finish"

    async def finish_command(job_id):
        finish.touch()
        await hang_guard.until(lambda: host.status(job_id).state == "exited", "command to exit before handover")

    async def wait(job_id, *, deadline_s):
        if refreshing_output:
            # Ensure the refresh spans the host's window, even on a busy machine.
            await hang_guard.within(refreshing.wait(), "output refresh to start")
        status = await real_wait(job_id, deadline_s=deadline_s)
        window_ended.set()
        if not refreshing_output and status.state == "running":
            await finish_command(job_id)  # Delivery of the running sample was delayed.
        return status

    async def poll(output):
        refreshing.set()
        await hang_guard.within(window_ended.wait(), "foreground window to expire")
        await finish_command(host.find_job(instance()))
        return await real_poll(output)

    monkeypatch.setattr(host, "wait", wait)
    monkeypatch.setattr(bash_module.JobOutput, "poll_off_loop", poll)
    result = await BashTool(host, foreground_window_s=0.05).execute(
        {"command": "while [ ! -f finish ]; do sleep 0.05; done; echo done", "timeout": 10},
        make_ctx(on_progress=(lambda _: None) if refreshing_output else None),
    )

    assert result_text(result) == "done\n"
    assert watches.by_job == {}


async def test_a_recorded_watch_is_a_handover_even_if_caching_its_id_fails(tmp_path, make_ctx, monkeypatch):
    """hand_over raising means no Watch owns the job; once the Watch exists, the handover stands."""
    watches = Watches()
    host = _host(tmp_path, watches)
    real_write = LocalJobHost._write_meta

    def write_meta(self, job_id, meta):
        if meta.get("watch_id"):
            raise OSError(errno.ENOSPC, "No space left on device")
        real_write(self, job_id, meta)

    monkeypatch.setattr(LocalJobHost, "_write_meta", write_meta)
    result = await BashTool(host).execute({"command": "sleep 5", "watch": True}, make_ctx())

    assert result_text(result).startswith("Command is still running and is now Watch wch_1.")
    assert list(watches.by_job.values()) == ["wch_1"]
    await host.kill(result.details["job_id"])


@pytest.mark.parametrize('person', [False, True])
async def test_a_failing_watch_is_tried_again_before_the_command_stays_in_the_foreground(tmp_path, make_ctx, monkeypatch, person):
    calls = []

    async def failing(meta):
        calls.append(meta["job_id"])
        raise RuntimeError("watch store unavailable")

    ctx = make_ctx()
    if person:
        monkeypatch.setattr(bash_module, '_PERSON_GRACE_S', 0.3)
        ctx = replace(ctx, person_waiting_since=lambda: 1.0)
    result = await BashTool(_host(tmp_path, failing)).execute(
        {'command': 'sleep 1; echo hi', 'watch': not person}, ctx,
    )

    assert len(calls) == 2 and len(set(calls)) == 1
    if person:
        assert result_text(result).strip() == 'hi'
        return
    assert result_text(result) == (
        "hi\n\n\n[Watch unavailable (watch store unavailable); the command ran in the foreground.]"
    )


async def test_failed_handover_does_not_repeat_unchanged_progress(tmp_path, make_ctx, monkeypatch):
    host = _host(tmp_path)
    real_wait, real_poll = host.wait, bash_module.JobOutput.poll_off_loop
    seen = []
    redraw, finish = tmp_path / "redraw", tmp_path / "finish"

    async def wait(job_id, *, deadline_s):
        if deadline_s is None:  # Only redraw after falling back to the foreground.
            redraw.touch()
        elif deadline_s > 0:
            await hang_guard.until(lambda: bool(seen), "initial progress update")
        return await real_wait(job_id, deadline_s=deadline_s)

    async def poll(output):
        changed = await real_poll(output)
        if changed and redraw.exists():
            finish.touch()
        return changed

    monkeypatch.setattr(host, "wait", wait)
    monkeypatch.setattr(bash_module.JobOutput, "poll_off_loop", poll)
    command = (
        "printf working; while [ ! -f redraw ]; do sleep 0.05; done; "
        "printf '\\rworking'; while [ ! -f finish ]; do sleep 0.05; done"
    )
    result = await BashTool(host, foreground_window_s=0.05).execute(
        {"command": command, "timeout": 10}, make_ctx(on_progress=seen.append)
    )
    assert not result.is_error
    assert seen == ["working"]


async def test_without_a_watch_the_command_stays_in_the_foreground(tmp_path, make_ctx):
    result = await BashTool(_host(tmp_path)).execute({"command": "sleep 1; echo hi", "watch": True}, make_ctx())

    assert not result.is_error
    assert result_text(result) == (
        "hi\n\n\n[Watch unavailable (No Watch is available to take over the command.); "
        "the command ran in the foreground.]"
    )


async def test_settlement_reports_each_job_state(tmp_path, make_ctx):
    watches = Watches()
    host = _host(tmp_path, watches)
    # Each call's outcome is fixed by construction, not by timing: the exited one runs with the default
    # window (it cannot be handed over before it ends), the running one never ends.
    foreground = await BashTool(host).execute({"command": "echo out; exit 4"}, make_ctx(tool_call_id="exited"))
    await BashTool(host, foreground_window_s=0.2).execute(
        {"command": "echo still; sleep 30"}, make_ctx(tool_call_id="running")
    )

    recovery = LocalJobHost(str(tmp_path / "jobs"), on_hand_over=watches)

    exited = await settle_bash_call(recovery, instance("exited"))
    assert (result_text(exited), exited.is_error) == (result_text(foreground), True)
    running = await settle_bash_call(recovery, instance("running"))
    assert result_text(running).startswith("Command is still running and is now Watch wch_1.")
    # Settling again adopts the same Watch. (The output may still be arriving, so only the Watch is compared.)
    again = await settle_bash_call(recovery, instance("running"))
    assert result_text(again).startswith("Command is still running and is now Watch wch_1.")
    assert again.details["watch_id"] == running.details["watch_id"] == "wch_1"
    assert await settle_bash_call(recovery, instance("unknown")) is None
    await recovery.kill(running.details["job_id"])
    killed = await settle_bash_call(recovery, instance("running"))
    assert result_text(killed).endswith("Command was killed before it finished")


@pytest.mark.parametrize(
    ("reason", "line"),
    [
        (jobs_module.STOP_TIMEOUT, "Command timed out after 60 seconds"),
        (jobs_module.STOP_ABORTED, "Stopped by the user; the command was terminated."),
        ("killed", "Command was killed before it finished"),
        ("wrapper_error", "Command ended because the job wrapper running it failed"),
        # Recorded by another owner through the job host (``vibe stop`` ends every job).
        ("vibe_stop", "Command was stopped before it finished (vibe_stop)"),
    ],
)
async def test_recovery_settles_a_stopped_job_with_its_output_and_its_recorded_reason(tmp_path, reason, line):
    """T2: a job stopped with a recorded reason settles as its output so far and why it stopped, not as interrupted."""
    host = _host(tmp_path)
    job_id = await host.start(
        "echo so far; sleep 30", cwd=str(tmp_path), env={"PATH": os.environ["PATH"]}, timeout_s=60, call=instance()
    )
    output = host.output_path(job_id)
    await hang_guard.until(
        lambda: os.path.exists(output) and open(output).read() == "so far\n", "the command's first output"
    )
    await host.kill(job_id, reason=reason)

    settled = await settle_bash_call(LocalJobHost(str(tmp_path / "jobs")), instance())

    assert settled is not None
    assert (result_text(settled), settled.is_error) == (f"so far\n\n\n{line}", True)


async def test_a_recovered_stop_keeps_the_output_governance_of_any_result(tmp_path):
    """The tail, its truncation notice and the output log, exactly as a foreground result shows them."""
    host = _host(tmp_path)
    job_id = await host.start(
        "seq 1 3000; sleep 30", cwd=str(tmp_path), env={"PATH": os.environ["PATH"]}, timeout_s=None, call=instance()
    )
    output = host.output_path(job_id)
    await hang_guard.until(
        lambda: os.path.exists(output) and open(output).read().endswith("\n3000\n"), "the command's output"
    )
    await host.kill(job_id)

    settled = await settle_bash_call(LocalJobHost(str(tmp_path / "jobs")), instance())

    assert settled.details["output_path"] == output
    assert result_text(settled).endswith(
        f"2999\n3000\n\n[Showing lines 1001-3000 of 3000. {LABEL}: {output}]\n\nCommand was killed before it finished"
    )


async def test_a_timeout_holds_across_handover_and_a_restart(tmp_path, make_ctx):
    """J3: the deadline is the job's, so the next owner enforces it."""
    result = await BashTool(_host(tmp_path, Watches())).execute(
        {"command": "echo begun; sleep 30", "timeout": 60, "watch": True}, make_ctx()
    )
    job_id = result.details["job_id"]
    assert result_text(result).startswith("Command is still running")
    restarted = LocalJobHost(str(tmp_path / "jobs"))
    output = restarted.output_path(job_id)
    for _ in range(500):
        if open(output).read() == "begun\n":
            break
        await asyncio.sleep(0.02)
    # The deadline passes now, whatever the launch took; only the restarted host is left to enforce it.
    meta = restarted.meta(job_id)
    meta["deadline_at"] = jobs_module._iso(datetime.now(timezone.utc))
    restarted._write_meta(job_id, meta)

    status = await asyncio.wait_for(restarted.wait(job_id, deadline_s=None), timeout=10)

    assert status.state == "gone"
    assert restarted.stop_reason(job_id) == "timeout"
    settled = await settle_bash_call(restarted, instance())
    assert result_text(settled) == "begun\n\n\nCommand timed out after 60 seconds"
    assert not os.path.exists(os.path.join(restarted.job_dir(job_id), "exit"))


async def test_a_stop_during_a_failed_recovered_handover_ends_the_command_before_another_attempt():
    """MESSAGE-DELIVERY-330: a restart rerun's wait checks its Stop before each handover, as the
    live call does, so a Stop that arrives while the first attempt fails ends the command
    instead of a second attempt leaving it running as a Watch."""
    from core.agent_core.messages import ToolCallBlock
    from core.agent_core.tools.base import JobStatus
    from tests.agent_core.fakes import FakeJobHost

    jobs = FakeJobHost()
    jobs.states["job_1"] = JobStatus("running")
    stop, attempts = asyncio.Event(), []
    hand_over = jobs.hand_over

    async def stopped_while_locked(job_id):
        attempts.append(job_id)
        if len(attempts) == 1:
            stop.set()
            raise RuntimeError("the Watch store is locked")
        return await hand_over(job_id)

    jobs.hand_over = stopped_while_locked
    call = ToolCallBlock(id="call_bash", name="bash", arguments={"command": "sleep 60"})

    status, watch_id = await settle_in_foreground(jobs, call, "job_1", stop=stop)

    assert attempts == ["job_1"] and watch_id is None and jobs.watches == {}
    assert jobs.killed == ["job_1"] and status.state != "running"
