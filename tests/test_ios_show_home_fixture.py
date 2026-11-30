"""The consumer fixture owns its processes, TLS files and simulator trust."""
import json
from pathlib import Path
import signal
import subprocess

import pytest

from ios.scripts.show_home_fixture import PREFIX
from scripts.ci_native_pr_tests import fixture_env


SOURCE = "11111111-1111-4111-8111-111111111111"
OWNED = "22222222-2222-4222-8222-222222222222"


def test_unselected_fixture_does_not_start_anything(tmp_path, monkeypatch):
    def unexpected(*args, **kwargs):
        pytest.fail("Unselected consumer must not run processes")
    monkeypatch.setattr(subprocess, "check_output", unexpected)
    monkeypatch.setattr(subprocess, "Popen", unexpected)
    with fixture_env(set(), {"SIMULATOR_ID": SOURCE}, tmp_path) as env:
        assert env == {"SIMULATOR_ID": SOURCE}
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("failure,shutdown_error,delete_error,stop_error", [
    (failure, None, None, False)
    for failure in (None, "certificate", "create", "boot", "bootstatus", "trust", "spawn", "readiness", "consumer", "interrupt")
] + [
    ("bootstatus", "timeout", None, False),
    ("bootstatus", "timeout", "timeout", False),
    ("boot", "error", "error", False),
    ("consumer", None, "error", False),
    ("consumer", "timeout", "error", True),
    (None, "timeout", None, False),
    (None, None, "error", False),
    (None, None, "timeout", False),
    (None, None, None, True),
])
def test_selected_fixture_owns_lifecycle_and_cleans_every_exit(
    tmp_path, monkeypatch, capsys, failure, shutdown_error, delete_error, stop_error,
):
    calls, files, cleanup_failures = [], [], []
    primary = (subprocess.TimeoutExpired(["xcrun", "simctl", "bootstatus", OWNED, "-b"], 180)
               if failure == "bootstatus" else RuntimeError(f"{failure} failure"))
    if failure == "interrupt":
        primary = None  # The actual installed signal handler creates SystemExit.

    def cleanup_error(kind, command):
        error = (subprocess.TimeoutExpired(command, 60) if kind == "timeout"
                 else subprocess.CalledProcessError(1, command))
        cleanup_failures.append(error)
        raise error

    class Child:
        pid = 1357
        closed = False
        def poll(self):
            return None
        def terminate(self):
            if stop_error:
                cleanup_error("error", ["terminate", str(self.pid)])
            self.closed = True
        def wait(self, timeout):
            assert self.closed
    child = Child()
    def output(args, **kwargs):
        calls.append(args)
        if args[2] == "list":
            return json.dumps({"devices": {"runtime": [{"udid": SOURCE, "deviceTypeIdentifier": "phone"}]}}).encode()
        assert args == ["xcrun", "simctl", "create", "Avibe Show Home CI", "phone", "runtime"]
        if failure == "create":
            raise primary
        return OWNED + "\n"
    def run(args, **kwargs):
        calls.append(args)
        if args[0] == "openssl":
            for flag in ("-keyout", "-out"):
                path = Path(args[args.index(flag) + 1]); path.write_text("synthetic"); files.append(path)
            if failure == "certificate":
                raise primary
        elif args[2] in ("shutdown", "delete"):
            assert kwargs["timeout"] == 60
            kind = shutdown_error if args[2] == "shutdown" else delete_error
            if kind:
                cleanup_error(kind, args)
        elif ((args[2] == "boot" and failure == "boot")
              or (args[2] == "bootstatus" and failure == "bootstatus")
              or ("add-root-cert" in args and failure == "trust")):
            raise primary
    def spawn(args):
        calls.append(args)
        assert args[:2] == ["node", "ios/scripts/show_home_fixture.mjs"]
        if failure == "spawn":
            raise primary
        Path(args[args.index("--report") + 1]).write_text(json.dumps({
            "pid": -1 if failure == "readiness" else child.pid,
            "url": "https://127.0.0.1:8765/e2e/show-home-native/fixture.html",
        }))
        return child
    monkeypatch.setattr(subprocess, "check_output", output)
    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(subprocess, "Popen", spawn)
    original = signal.getsignal(signal.SIGTERM)
    def consume():
        with fixture_env({PREFIX + "testHome"}, {"SIMULATOR_ID": SOURCE}, tmp_path) as env:
            assert env["SIMULATOR_ID"] == OWNED
            assert env["TEST_RUNNER_AVIBE_FIXTURE_SHOW_HOME_URL"].endswith("/fixture.html")
            assert all(path.exists() for path in files)
            if failure == "consumer":
                raise primary
            if failure == "interrupt":
                signal.getsignal(signal.SIGTERM)(signal.SIGTERM, None)
    if failure or shutdown_error or delete_error or stop_error:
        with pytest.raises((RuntimeError, ValueError, SystemExit, subprocess.SubprocessError)) as caught:
            consume()
        if failure == "readiness":
            assert isinstance(caught.value, ValueError)
        elif failure == "interrupt":
            assert isinstance(caught.value, SystemExit)
        elif failure:
            assert caught.value is primary
        else:
            assert caught.value is cleanup_failures[0]
    else:
        consume()
    created = failure not in ("certificate", "create")
    if created:
        assert calls[-2:] == [["xcrun", "simctl", "shutdown", OWNED], ["xcrun", "simctl", "delete", OWNED]]
    else:
        assert not any(call[2] in ("shutdown", "delete") for call in calls if call[0] == "xcrun")
    assert not any("reset" in call for call in calls)
    started = failure in (None, "readiness", "consumer", "interrupt")
    assert child.closed == (started and not stop_error)
    assert signal.getsignal(signal.SIGTERM) == original
    assert not list(tmp_path.iterdir())
    captured = capsys.readouterr()
    for error in cleanup_failures:
        assert str(error) in captured.err
    if delete_error or not created:
        assert "Deleted owned simulator" not in captured.out
    else:
        assert f"Deleted owned simulator {OWNED}" in captured.out


@pytest.mark.parametrize("destination", [SOURCE, OWNED])
@pytest.mark.parametrize("dependencies_ready", [False, True])
def test_shard_prepares_companion_on_fixture_destination(tmp_path, monkeypatch, destination, dependencies_ready):
    from contextlib import contextmanager
    from ios.scripts import pr_xctest_shards as shards
    from scripts import ci_native_pr_tests as native

    monkeypatch.chdir(tmp_path)
    if dependencies_ready:
        (tmp_path / "ui/node_modules/vite").mkdir(parents=True)
    active = False
    @contextmanager
    def prepared(*args):
        nonlocal active
        active = True
        yield {"SIMULATOR_ID": destination, "TEST_RUNNER_AVIBE_FIXTURE_SHOW_HOME_URL": "https://127.0.0.1:8765"}
        active = False

    preparations, dependency_installs = [], []
    def prepare(command, **kwargs):
        if command == ["npm", "ci"]:
            assert not active
            assert kwargs == {"cwd": "ui", "check": True}
            dependency_installs.append(command)
            return
        assert active
        preparations.append(command)

    def consume(command, env, log):
        assert active
        assert preparations == [
            ["xcrun", "simctl", "privacy", destination, "grant", "microphone", "bot.avibe.ios.sheet-fixture"],
            ["xcrun", "simctl", "install", destination, tmp_path / "Debug-iphonesimulator/Avibe.app"],
        ]
        calls.append((command, env))

    monkeypatch.setenv("SIMULATOR_ID", SOURCE)
    monkeypatch.setattr(native, "fixture_env", prepared)
    monkeypatch.setattr(shards, "runfile", lambda *_: "fixture.xctestrun")
    monkeypatch.setattr(subprocess, "run", prepare)
    calls = []
    monkeypatch.setattr(native, "run_logged", consume)
    shards.run_methods(tmp_path, "AvibeSheetFixtureTests", {"runfile": "fixture.xctestrun"},
                       [PREFIX + "testHome", "AvibeSheetFixtureTests/TurnLiveActivityLayoutUITests/testLayout"], tmp_path / "result", tmp_path / "log", tmp_path)
    command, env = calls[0]
    assert command[command.index("-destination") + 1] == "platform=iOS Simulator,id=" + destination
    assert env["SIMULATOR_ID"] == destination
    assert len(dependency_installs) == (0 if dependencies_ready else 1)


@pytest.mark.parametrize("destination", [SOURCE, OWNED])
def test_inline_prepares_companion_on_fixture_destination(tmp_path, monkeypatch, destination):
    from contextlib import contextmanager
    from scripts import ci_native_pr_tests as native

    monkeypatch.setenv("SIMULATOR_ID", SOURCE)
    monkeypatch.setenv("RUNNER_TEMP", str(tmp_path))
    monkeypatch.setenv("NATIVE_PATH_RECEIPT", "receipt")
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(tmp_path / "summary"))
    monkeypatch.setenv("PR_FULL_SHARDS", "false")
    monkeypatch.setattr(native, "verified_merge_paths", lambda *_: ("base", []))
    monkeypatch.setattr(native, "changed_sources", lambda *_: {"AvibeSheetFixtureTests": [object()]})
    monkeypatch.setattr(native, "verify_membership", lambda *_: None)
    monkeypatch.setattr(native, "enumerate_tests", lambda *_: (set(), set()))
    methods = {PREFIX + "testHome", "AvibeSheetFixtureTests/VoiceLiveActivityLayoutUITests/testLayout"}
    monkeypatch.setattr(native, "selection", lambda target, *_: ([target], methods if target == "AvibeSheetFixtureTests" else set()))
    installed, microphone, active = set(), set(), False

    @contextmanager
    def prepared(required, env, temp):
        nonlocal active
        active = True
        yield dict(env, SIMULATOR_ID=destination if required else SOURCE)
        active = False

    def prepare(command, **kwargs):
        if command[:2] != ["xcrun", "simctl"]:
            return
        assert active
        if command[2] == "install":
            installed.add(command[3])
        elif command[2] == "privacy":
            microphone.add(command[3])

    def consume(common, target, selectors, required, skip, env, temp, remaining):
        assert active
        selected = env["SIMULATOR_ID"]
        assert common[common.index("-destination") + 1] == "platform=iOS Simulator,id=" + selected
        if target == "AvibeTests":
            installed.add(selected)  # Xcode installs the ordinary test host here.
        else:
            assert selected in installed
            assert selected in microphone
        return 0

    monkeypatch.setattr(native, "fixture_env", prepared)
    monkeypatch.setattr(subprocess, "run", prepare)
    monkeypatch.setattr(native, "execute_tests", consume)
    native.main()
