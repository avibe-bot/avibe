"""The points of a restart job where a change of program can be refused or taken back."""

from __future__ import annotations

import io
import json
import sys
from contextlib import nullcontext
from types import SimpleNamespace

import pytest

from core.program_layer import SEALED, LayerError
from vibe import program_layer_switch, restart_supervisor, switch_proof
from vibe.program_layer_switch import ProgramSwitch

OLD, NEW = "7301-aaaaaaaaaaaa", "7302-bbbbbbbbbbbb"


class Layers:
    """What `ProgramLayers` answers, with every record kept."""

    available = True

    def __init__(self, tmp_path, *, active=OLD, touches=(), withdrawn=()):
        self.active, self.withdrawn, self.records = active, withdrawn, []
        self.loader = SimpleNamespace(TRY_ENV="AVIBE_PROGRAM_LAYER", ROOTS_PATH=str(tmp_path / "site/roots.json"))
        self.layer = SimpleNamespace(root=str(tmp_path / NEW), about={"touches": list(touches)}, check_all=lambda: None)

    def index(self):
        return None, self.withdrawn

    def touches(self, about):
        return tuple(about["touches"])

    def installed(self, name):
        if name not in (OLD, NEW):
            raise LayerError("layer_refused", name)
        return self.layer

    def commit(self, name, *, came_from, why):
        self.records.append(("commit", name, came_from, why))

    def reject(self, name, *, why):
        self.records.append(("reject", name, why))

    def stay(self, seconds):
        self.records.append(("stay",))


@pytest.fixture
def copies(monkeypatch):
    from storage import daily_backup

    made = []
    monkeypatch.setattr(daily_backup, "has_copy_of", lambda day: bool(made))
    monkeypatch.setattr(daily_backup, "make_copy", lambda *, before=None: made.append(before))
    monkeypatch.setattr(daily_backup, "has_room", lambda: True)
    return made


@pytest.fixture
def switch(tmp_path, monkeypatch, copies):
    monkeypatch.setattr(ProgramSwitch, "_fetch_engine", lambda self, log: "done")
    monkeypatch.setattr(ProgramSwitch, "_reachable_now", lambda self: False)

    def make(program=NEW, *, runs=None, why="update", **about):
        layers = Layers(tmp_path, **about)
        answers(monkeypatch, runs or layers.active)
        return ProgramSwitch(program, why=why, layers=layers), layers

    return make


def answers(monkeypatch, program):
    from vibe import internal_client

    monkeypatch.setattr(internal_client, "health_identity_sync", lambda: {"program": program})


def test_a_change_makes_the_days_copy_first_and_one_more_once_nothing_writes(switch, copies, monkeypatch):
    change, layers = switch()
    assert change.prepare(io.StringIO()) is None
    assert copies == [None]
    change.stopping()
    assert change.stopped() is None
    assert copies == [None, NEW]
    answers(monkeypatch, NEW)
    assert change.ready() is None
    assert layers.records == [("commit", NEW, OLD, "update")]


@pytest.mark.parametrize(
    ("program", "about"),
    [(OLD, {}), ("7303-cccccccccccc", {}), (NEW, {"withdrawn": (NEW,)})],
    ids=["already running", "not installed", "withdrawn"],
)
def test_what_may_not_run_is_refused_before_anything_stops(switch, program, about):
    change, layers = switch(program, **about)
    assert change.prepare(io.StringIO()).startswith("program refused:")
    assert change.go_back() is False and layers.records == []


def test_the_program_that_is_left_is_the_one_that_runs_not_the_one_this_job_was_started_as(switch, monkeypatch):
    # The key of the running layer was thrown out, so the job's own interpreter already runs the sealed program.
    change, layers = switch(SEALED, runs=NEW, active=None, why="withdrawn")
    assert change.prepare(io.StringIO()) is None
    change.stopping()
    answers(monkeypatch, SEALED)
    assert change.ready() is None
    assert layers.records == [("commit", SEALED, NEW, "withdrawn")]


@pytest.mark.parametrize(("program", "record"), [(OLD, ("reject", OLD, "did not start")), (SEALED, ("stay",))])
def test_when_what_is_gone_back_to_does_not_start_it_is_not_tried_every_minute(switch, program, record):
    change, layers = switch(program, active=NEW, why="withdrawn")
    assert change.prepare(io.StringIO()) is None
    change.stopping()
    assert change.go_back() is True and layers.records == [record]


def test_without_the_days_copy_nothing_stops(switch, monkeypatch):
    from storage import daily_backup

    def no_copy(**_):
        raise daily_backup.DailyBackupError("this file system cannot clone")

    monkeypatch.setattr(daily_backup, "make_copy", no_copy)
    change, _ = switch()
    assert "cannot clone" in change.prepare(io.StringIO())


def test_a_full_disk_refuses_at_the_press_and_is_not_held_against_the_layer(switch, monkeypatch):
    from core import program_layer
    from storage import daily_backup
    from vibe import api

    monkeypatch.setattr(daily_backup, "has_room", lambda: False)
    asked = []
    monkeypatch.setattr(program_layer_switch, "request_change", lambda program, *, why: asked.append(program) or {"ok": None})
    layers = SimpleNamespace(available=True, active=OLD, ready=lambda: {"name": NEW}, way_back=lambda: SEALED)
    monkeypatch.setattr(program_layer, "ProgramLayers", lambda: layers)
    assert api.change_program(NEW) == {"ok": False, "error": "disk_full"}
    assert api.change_program("back") == {"ok": None} and asked == [SEALED]  # Going back needs no copy.
    change, records = switch()
    assert change.prepare(io.StringIO()) == "program refused: the disk is nearly full"
    assert change.go_back() is False and records.records == []


@pytest.mark.parametrize("touches", [(), ("vault",), ("database",)])
def test_a_layer_that_touches_the_vault_or_the_database_does_not_start_without_the_copy_right_before_it(switch, monkeypatch, touches):
    from storage import daily_backup

    change, layers = switch(touches=touches)
    assert change.prepare(io.StringIO()) is None
    change.stopping()

    def full(**_):
        raise daily_backup.DailyBackupError("disk full")

    monkeypatch.setattr(daily_backup, "make_copy", full)
    refusal = change.stopped()
    assert (refusal is None) is (touches == ())
    if touches:
        assert change.go_back() is True
        assert layers.records == [("reject", NEW, "no database copy: disk full")]


def test_a_service_that_runs_another_program_is_not_the_change(switch, monkeypatch):
    # The loader puts the sealed program in place of a layer it refuses, and that one is ready too.
    change, layers = switch()
    change.prepare(io.StringIO())
    change.stopping()
    answers(monkeypatch, SEALED)
    assert SEALED in change.ready()
    assert change.go_back() is True
    assert [record[0] for record in layers.records] == ["reject"]


def test_a_change_whose_last_step_fails_goes_back(switch, monkeypatch):
    change, layers = switch()
    change.prepare(io.StringIO())
    change.stopping()
    answers(monkeypatch, NEW)

    def full(*_args, **_kwargs):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(layers, "commit", full)
    monkeypatch.setattr(layers, "reject", full)
    assert change.ready().startswith("not accepted: OSError")
    assert change.go_back() is True


@pytest.mark.parametrize(("pages", "kept"), [(NEW, True), (None, True), (OLD, False), ("", False)])
def test_pages_that_somebody_else_put_up_are_not_accepted_beside_the_new_service(switch, monkeypatch, pages, kept):
    from vibe import runtime

    change, layers = switch()
    change.prepare(io.StringIO())
    change.stopping()
    answers(monkeypatch, NEW)
    monkeypatch.setattr(runtime, "recorded_ui_started_for", lambda: pages)  # None: it cannot be read and says nothing.
    refusal = change.ready()
    assert (refusal is None) is kept and [record[0] for record in layers.records] == (["commit"] if kept else [])
    if not kept:
        assert "the pages run" in refusal and change.go_back() is True


@pytest.mark.parametrize(
    ("record", "who", "waits"),
    [
        ({"program": NEW, "state": "running"}, "job", True),
        ({"program": NEW, "state": "failed"}, "job", True),  # Said for a moment, before the same job goes back.
        ({"program": NEW, "state": "running"}, "gone", False),
        ({"program": NEW, "state": "failed"}, "ended, not collected", False),
        ({"program": NEW, "state": "running"}, "a later process with that number", False),
        ({"program": NEW, "state": "failed"}, "parent", False),  # The job's own last way back is a `vibe start`.
        ({"state": "running"}, "job", False),  # An ordinary restart: both are the same program.
        ({}, "job", False),
    ],
)
def test_a_start_that_meets_a_change_of_program_waits_for_its_end(monkeypatch, tmp_path, record, who, waits):
    """The desktop app starts Avibe by itself after six seconds without an answer; the change may take longer."""

    import subprocess
    from time import sleep as real_sleep

    from vibe import runtime

    path = tmp_path / "restart_status.json"
    monkeypatch.setattr(runtime, "get_restart_status_path", lambda: path)
    monkeypatch.setattr(restart_supervisor, "_CHANGE_POLL_SECONDS", 0.01)
    job = subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"], stdin=subprocess.PIPE)
    try:
        token = "another" if who.startswith("a later") else runtime.process_start_token(job.pid)
        path.write_text(json.dumps({**record, "supervisor_pid": job.pid, "supervisor_start_token": token}))
        if who == "parent":
            monkeypatch.setattr(restart_supervisor.os, "getppid", lambda: job.pid)
        if who == "gone":
            job.communicate(b"\n")
        if who.startswith("ended"):
            job.stdin.close()
            while runtime.pid_alive(job.pid):
                real_sleep(0.01)
        looks = []

        def sleep(_seconds):  # The job ends while the start waits.
            looks.append(job.poll())
            job.communicate(b"\n")

        monkeypatch.setattr(restart_supervisor.time, "sleep", sleep)
        told = []
        assert restart_supervisor.wait_for_a_change_of_program(lambda: told.append("waiting")) is waits
        assert looks == ([None] if waits else []) and told == (["waiting"] if waits else [])
    finally:
        job.kill()
        job.wait()


def test_a_job_that_hangs_does_not_keep_avibe_from_being_started(monkeypatch):
    now = [0.0]
    monkeypatch.setattr(restart_supervisor, "_change_of_program_under_way", lambda: True)
    monkeypatch.setattr(restart_supervisor.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(restart_supervisor.time, "sleep", lambda _seconds: now.__setitem__(0, now[0] + 60))
    # Not over: a start that began again would only wait once more.
    assert restart_supervisor.wait_for_a_change_of_program() is False
    assert now[0] == restart_supervisor._CHANGE_LIMIT_SECONDS


@pytest.mark.parametrize(
    ("command", "again"),
    [
        (["-I", "-B", "-m", "vibe", "start", "--no-open-browser", "--desktop-receipt"], True),
        (["-I", "-B", "-m", "vibe"], True),
        (["-I", "-B", "-m", "vibe", "remote", "login"], False),  # It starts Avibe on its way, and would do all of it twice.
        (["/elsewhere/bin/vibe", "start"], False),
    ],
)
def test_a_start_that_has_waited_begins_again_as_the_program_that_came_out(monkeypatch, command, again):
    from vibe import cli

    begun = []
    monkeypatch.setattr(cli.sys, "orig_argv", ["python", *command])
    monkeypatch.setattr(cli.os, "execv", lambda path, argv: begun.append((path, argv)))
    cli._start_as_the_program_that_came_out()
    assert begun == ([(sys.executable, [sys.executable, *command])] if again else [])


@pytest.mark.parametrize("by_the_app", [True, False])
def test_a_start_asks_for_a_change_of_program_before_it_touches_anything(monkeypatch, capsys, by_the_app):
    from vibe import cli, runtime

    class Waits(Exception):
        pass

    def wait(tell):
        tell()
        raise Waits

    monkeypatch.setattr(restart_supervisor, "wait_for_a_change_of_program", wait)
    for name in ("start_service", "start_ui", "write_status", "claim_desktop_runtime_start"):
        monkeypatch.setattr(runtime, name, lambda *_a, **_k: pytest.fail("touched before the change had ended"))
    with pytest.raises(Waits):
        cli.cmd_start(open_browser=False, desktop_receipt=by_the_app)
    # In a terminal somebody would look at nothing; what the app starts answers with its receipt alone.
    assert ("Avibe is being updated" in capsys.readouterr().out) is not by_the_app


@pytest.mark.parametrize(
    ("started_for", "service", "starting", "active", "foreign"),
    [
        (NEW, OLD, None, OLD, True),  # The change to NEW was cut off, and OLD is started again.
        (NEW, SEALED, None, None, True),
        (NEW, NEW, None, OLD, False),  # A start of OLD that finds a whole NEW leaves it alone.
        (NEW, NEW, None, None, False),
        (OLD, NEW, None, NEW, True),
        (NEW, None, None, OLD, True),  # No service to compare with: the program that asks.
        (NEW, None, None, NEW, False),
        (NEW, None, NEW, OLD, False),  # The job itself, starting NEW.
        (None, NEW, None, OLD, False),
    ],
)
def test_pages_are_taken_over_only_when_they_are_the_program_of_the_service(monkeypatch, started_for, service, starting, active, foreign):
    from core import program_layer
    from vibe import runtime

    name = "AVIBE_PROGRAM_LAYER"
    monkeypatch.setattr(program_layer, "sealed_loader", lambda: SimpleNamespace(TRY_ENV=name, active=active))
    environ = {name: started_for} if started_for else {}
    monkeypatch.setattr(runtime.psutil, "Process", lambda pid: SimpleNamespace(environ=lambda: environ))
    monkeypatch.setattr(runtime, "_program_of_the_service", lambda: service)
    monkeypatch.delenv(name, raising=False)
    if starting:
        monkeypatch.setenv(name, starting)
    assert runtime._ui_of_another_program(1) is foreign


def test_only_the_two_processes_of_the_new_program_are_told_what_to_run(switch, monkeypatch, tmp_path):
    change, _ = switch()
    monkeypatch.delenv("AVIBE_PROGRAM_LAYER", raising=False)
    with change.starting() as launcher:
        assert launcher.main == str(tmp_path / NEW / "vibe" / "service_main.py")
        assert program_layer_switch.os.environ["AVIBE_PROGRAM_LAYER"] == NEW
        assert len(program_layer_switch.os.environ[switch_proof.SECRET_ENV]) == 64
    assert "AVIBE_PROGRAM_LAYER" not in program_layer_switch.os.environ
    assert switch_proof.SECRET_ENV not in program_layer_switch.os.environ


def test_going_back_makes_no_copy_and_the_layer_left_is_not_offered_again(switch, copies, monkeypatch):
    change, layers = switch(OLD, active=NEW)
    assert change.prepare(io.StringIO()) is None
    change.stopping()
    assert change.stopped() is None and copies == []
    answers(monkeypatch, OLD)
    assert change.ready() is None
    assert layers.records == [("commit", OLD, NEW, "update")]


class Web:
    """This computer's public address, answered by the Web UI that holds `secret`."""

    def __init__(self, secret=None, login="https://avibe.bot/oauth/authorize?client_id=x"):
        self.secret, self.login, self.asked = secret, login, []

    def get(self, url, *, timeout, allow_redirects, headers=None):
        self.asked.append((url, headers))
        if url.endswith("/health"):
            challenge = headers[switch_proof.CHALLENGE]
            proof = {switch_proof.PROOF: switch_proof.digest(self.secret, challenge)} if self.secret else {}
            return SimpleNamespace(status_code=200, headers=proof)
        return SimpleNamespace(status_code=302 if self.login else 503, headers={"Location": self.login} if self.login else {})


def outside(
    switch, monkeypatch, web, *, inside=None, address="https://alex.avibe.bot/health", enabled=True, touches=("sign-in",), before=False,
):
    from config.v2_config import V2Config
    from vibe import remote_access

    monkeypatch.setattr(ProgramSwitch, "_reachable_now", lambda self: before)
    change, layers = switch(touches=touches)
    change.prepare(io.StringIO())
    change.stopping()
    answers(monkeypatch, NEW)
    now = [0.0]
    monkeypatch.setattr(program_layer_switch.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(program_layer_switch.time, "sleep", lambda seconds: now.__setitem__(0, now[0] + seconds))
    config = SimpleNamespace(remote_access=SimpleNamespace(vibe_cloud=SimpleNamespace(enabled=enabled)))
    monkeypatch.setattr(V2Config, "load", classmethod(lambda cls: config))
    monkeypatch.setattr(remote_access, "_public_health_url", lambda loaded: address)
    monkeypatch.setattr(remote_access, "_public_probe_session", lambda: nullcontext(web))
    monkeypatch.setattr(ProgramSwitch, "_inside", lambda self: inside)
    if web.secret == "right":
        web.secret = change._secret
    return change, layers, now


def test_a_layer_that_touches_sign_in_is_kept_once_it_answers_from_outside(switch, monkeypatch):
    web = Web("right")
    change, layers, _ = outside(switch, monkeypatch, web)
    assert change.ready() is None
    assert [record[0] for record in layers.records] == ["commit"]
    assert [url for url, _ in web.asked] == ["https://alex.avibe.bot/health", "https://alex.avibe.bot/auth/login?next=%2F"]
    assert all("cookie" not in {name.lower() for name in headers or {}} for _, headers in web.asked)


def test_any_layer_has_to_answer_from_outside_when_the_program_before_did(switch, monkeypatch):
    web = Web("right")
    change, layers, _ = outside(switch, monkeypatch, web, touches=(), before=True, inside="not asked")
    assert change.ready() is None and layers.records[0][0] == "commit"
    assert web.asked[0][0] == "https://alex.avibe.bot/health"

    change, layers, now = outside(switch, monkeypatch, Web("right", login=None), touches=(), before=True)
    assert change.ready() == "not reachable from outside: the sign-in page does not open" and now[0] >= 120
    assert change.go_back() is True and layers.records[0][:2] == ("reject", NEW)

    web = Web(None, login=None)  # It did not answer before either: that is not this layer's doing.
    change, layers, _ = outside(switch, monkeypatch, web, touches=(), before=False)
    assert change.ready() is None and layers.records[0][0] == "commit" and web.asked == []


REACHABLE_NOW = ProgramSwitch._reachable_now


@pytest.mark.parametrize(
    ("web", "enabled", "address", "answer"),
    [
        (Web(None), True, "https://alex.avibe.bot/health", True),
        (Web(None, login=None), True, "https://alex.avibe.bot/health", False),
        (Web(None), True, None, False),
        (Web(None), False, "https://alex.avibe.bot/health", False),
        (None, True, "https://alex.avibe.bot/health", False),
    ],
    ids=["the sign-in page opens", "it does not", "no address", "remote access is off", "no line"],
)
def test_whether_the_address_answers_before_the_change(switch, monkeypatch, web, enabled, address, answer):
    change, _, _ = outside(switch, monkeypatch, web or Web(None), enabled=enabled, address=address)
    if web is None:
        from vibe import remote_access

        def no_line():
            raise OSError("no route to host")

        monkeypatch.setattr(remote_access, "_public_probe_session", no_line)
    assert REACHABLE_NOW(change) is answer


def test_without_remote_access_there_is_no_outside_and_with_it_an_address_is_needed(switch, monkeypatch):
    web = Web("right")
    change, _, _ = outside(switch, monkeypatch, web, address=None, enabled=False)
    assert change.ready() is None and web.asked == []
    change, _, now = outside(switch, monkeypatch, Web("right"), address=None)
    assert change.ready() == "not reachable from outside: there is no public address" and now[0] >= 120


@pytest.mark.parametrize(
    ("web", "inside"),
    [(Web("0" * 64), None), (Web(None), None), (Web("right", login=None), None), (Web("right", login="http://avibe.bot/"), None),
     (Web("right"), "vault (OperationalError)")],
    ids=["another program answers", "no proof", "no sign-in page", "not https", "the vault cannot be read"],
)
def test_without_it_the_old_program_returns_after_two_minutes(switch, monkeypatch, web, inside):
    change, layers, now = outside(switch, monkeypatch, web, inside=inside)
    assert change.ready().startswith("not reachable from outside:")
    assert 120 <= now[0] < 130
    assert change.go_back() is True and layers.records[0][:2] == ("reject", NEW)


def test_the_proof_answers_only_a_challenge_and_only_for_ten_minutes(monkeypatch):
    now = [0.0]
    monkeypatch.setattr(switch_proof.time, "monotonic", lambda: now[0])
    monkeypatch.setenv(switch_proof.SECRET_ENV, "ab" * 32)
    switch_proof.take_secret()
    assert switch_proof.SECRET_ENV not in program_layer_switch.os.environ
    challenge = "cd" * 32
    assert switch_proof.answer(challenge) == {switch_proof.PROOF: switch_proof.digest("ab" * 32, challenge)}
    assert switch_proof.answer(None) == switch_proof.answer("cd") == switch_proof.answer("zz" * 32) == {}
    now[0] = 600.0
    assert switch_proof.answer(challenge) == {}
    monkeypatch.setenv(switch_proof.SECRET_ENV, "nonsense")
    switch_proof.take_secret()
    assert switch_proof.answer(challenge) == {}


@pytest.mark.parametrize(("stopped", "runs"), [(True, 2), (False, 1)])
def test_the_job_starts_the_old_program_again_only_when_it_had_stopped_it(monkeypatch, stopped, runs):
    jobs = []

    class Switch:
        def __init__(self, program, *, why):
            assert (program, why) == (NEW, "update")
            self.came_from = OLD

        def go_back(self):
            return stopped

    def job(**kwargs):
        jobs.append(kwargs)
        return 3 if kwargs.get("switch") else 0

    monkeypatch.setattr(restart_supervisor, "ProgramSwitch", Switch)
    monkeypatch.setattr(restart_supervisor, "_run_restart_job", job)
    code = restart_supervisor.main(["--job-id", "j", "--delay-seconds", "2", "--trigger", "update", "--program", NEW])
    assert code != 0 and len(jobs) == runs
    if stopped:
        assert (jobs[1]["trigger"], jobs[1]["delay_seconds"], jobs[1].get("switch")) == ("program-layer-back", 0.0, None)
        assert jobs[1]["back_to"] == OLD  # The record says so, and no other restart begins beside it.


@pytest.mark.parametrize("breaks", [lambda: 4, lambda: 1 / 0])
@pytest.mark.parametrize("change_breaks", [lambda: 3, lambda: 1 / 0])
def test_when_going_back_fails_too_a_new_interpreter_starts_what_is_whole(monkeypatch, breaks, change_breaks):
    ran = []
    monkeypatch.setattr(restart_supervisor, "ProgramSwitch", lambda program, *, why: SimpleNamespace(came_from=OLD, go_back=lambda: True))
    monkeypatch.setattr(restart_supervisor, "_run_restart_job", lambda **job: change_breaks() if job.get("switch") else breaks())
    monkeypatch.setattr(restart_supervisor.subprocess, "run", lambda command, **_: ran.append(command))
    assert restart_supervisor.main(["--job-id", "j", "--trigger", "update", "--program", NEW]) != 0
    assert ran == [[sys.executable, "-I", "-B", "-m", "vibe", "start", "--no-open-browser"]]


def test_a_change_does_not_start_beside_a_restart_that_is_under_way(monkeypatch, tmp_path):
    import os

    from vibe import runtime

    started, path = [], tmp_path / "restart_status.json"
    monkeypatch.setattr(runtime, "get_restart_status_path", lambda: path)
    monkeypatch.setattr(restart_supervisor.subprocess, "Popen", lambda command, **_: started.append(command) or SimpleNamespace(pid=1))
    monkeypatch.setattr(restart_supervisor, "remote_restart_refusal", lambda: None)
    monkeypatch.setattr(restart_supervisor, "outside_desktop_session", lambda: False)
    monkeypatch.setattr(restart_supervisor, "get_running_vibe_path", lambda vibe_path=None: "/app/bin/vibe")
    running = {"state": "running", "supervisor_pid": os.getpid(), "supervisor_start_token": runtime.process_start_token(os.getpid())}
    path.write_text(json.dumps(running))
    assert restart_supervisor.schedule_restart(trigger="withdrawn", program=SEALED)["error"] == "update_in_progress"
    assert started == [] and json.loads(path.read_text()) == running
    # An ordinary restart may follow another one, as before, but not a change of program.
    path.write_text(json.dumps({**running, "program": NEW}))
    refusal = restart_supervisor.schedule_restart(trigger="cli")
    assert refusal["ok"] is False and refusal["message"] and started == []
    path.write_text(json.dumps({**running, "program": NEW, "supervisor_pid": 2**22 + 1}))  # Cut off: nothing runs.
    assert restart_supervisor.schedule_restart(trigger="cli")["ok"] is None and len(started) == 1
    started.clear()
    path.write_text(json.dumps({**running, "state": "succeeded"}))
    assert restart_supervisor.schedule_restart(trigger="withdrawn", program=SEALED)["ok"] is None and len(started) == 1


def test_the_restart_command_carries_the_program(monkeypatch, tmp_path):
    seen = {}
    monkeypatch.setattr(restart_supervisor.subprocess, "Popen", lambda command, **_: seen.update(command=command) or SimpleNamespace(pid=1))
    monkeypatch.setattr(restart_supervisor, "remote_restart_refusal", lambda: None)
    monkeypatch.setattr(restart_supervisor, "outside_desktop_session", lambda: False)
    monkeypatch.setattr(restart_supervisor, "get_running_vibe_path", lambda vibe_path=None: "/app/bin/vibe")
    restart_supervisor.schedule_restart(trigger="update", program=NEW)
    assert seen["command"][0] == "/app/bin/vibe" and seen["command"][-2:] == ["--program", NEW]
    assert json.dumps(seen["command"])


def test_only_the_web_ui_is_given_the_secret_it_answers_with(switch, monkeypatch, tmp_path):
    import os

    from vibe import runtime

    change, _ = switch()
    with change.starting():
        assert os.environ[switch_proof.SECRET_ENV] == change._secret
        service = runtime.service_environment(os.environ)
    # The service never takes it out, and hands its environment on to every command of an Agent.
    assert switch_proof.SECRET_ENV not in service and service["AVIBE_PROGRAM_LAYER"] == NEW


def test_the_version_is_still_answered_when_the_layers_cannot_be_read(monkeypatch):
    from core import program_layer
    from vibe import api

    def broken(self):
        raise OSError(24, "Too many open files")

    monkeypatch.setattr(api, "_program_layer_status", None)
    monkeypatch.setattr(program_layer.ProgramLayers, "status", broken)
    assert api.program_layer_status() is None


@pytest.mark.parametrize(
    ("record", "says"),
    [
        ({"program": NEW, "state": "running"}, "changing"),
        ({"program": NEW, "state": "failed"}, "failed"),
        ({"program": NEW, "state": "succeeded"}, None),
        ({"program": OLD, "state": "running"}, "changing"),  # On the way back to it.
        ({"state": "running"}, None),  # An ordinary restart.
        ({}, None),
    ],
)
def test_a_page_is_told_whether_a_change_is_under_way_or_failed(monkeypatch, tmp_path, record, says):
    import os

    from vibe import api, runtime

    path = tmp_path / "restart_status.json"
    path.write_text(json.dumps({"supervisor_pid": os.getpid(), "supervisor_start_token": runtime.process_start_token(os.getpid()), **record}))
    monkeypatch.setattr(runtime, "get_restart_status_path", lambda: path)
    monkeypatch.setattr(api, "_program_layer_status", (api.time.monotonic(), {"active": NEW}))
    assert api.program_layer_status() == {"active": NEW, "change": says}
    monkeypatch.setattr(api, "_program_layer_status", (api.time.monotonic(), None))
    assert api.program_layer_status() is None


@pytest.mark.parametrize(("on_trial", "says"), [(False, "failed"), (True, "changing")])
def test_a_change_whose_job_was_killed_is_over_once_the_program_of_before_runs(monkeypatch, tmp_path, on_trial, says):
    """Killed half way, everything runs again within seconds, and no page may say "restarting" for minutes."""

    import subprocess
    import sys

    from core import program_layer
    from vibe import api, runtime

    job = subprocess.Popen([sys.executable, "-c", "pass"])
    job.wait()
    path = tmp_path / "restart_status.json"
    path.write_text(json.dumps({"program": NEW, "state": "running", "supervisor_pid": job.pid, "supervisor_start_token": "gone"}))
    monkeypatch.setattr(runtime, "get_restart_status_path", lambda: path)
    monkeypatch.setattr(api, "_program_layer_status", (api.time.monotonic(), {"active": None}))
    # On trial with nobody left to accept it, the new program leaves by itself: that is not over yet.
    monkeypatch.setattr(program_layer.ProgramLayers, "unaccepted", lambda self: on_trial)
    assert api.program_layer_status() == {"active": None, "change": says}
