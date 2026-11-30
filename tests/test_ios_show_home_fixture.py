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


@pytest.mark.parametrize("failure", [None, "trust", "readiness", "consumer", "interrupt"])
def test_selected_fixture_owns_lifecycle_and_cleans_every_exit(tmp_path, monkeypatch, failure):
    calls = []
    files = []
    class Child:
        pid = 1357
        closed = False
        def poll(self):
            return None
        def terminate(self):
            self.closed = True
        def wait(self, timeout):
            assert self.closed
    child = Child()
    def output(args, **kwargs):
        calls.append(args)
        if args[2] == "list":
            return json.dumps({"devices": {"runtime": [{"udid": SOURCE, "deviceTypeIdentifier": "phone"}]}}).encode()
        assert args == ["xcrun", "simctl", "create", "Avibe Show Home CI", "phone", "runtime"]
        return OWNED + "\n"
    def run(args, **kwargs):
        calls.append(args)
        if args[0] == "openssl":
            for flag in ("-keyout", "-out"):
                path = Path(args[args.index(flag) + 1]); path.write_text("synthetic"); files.append(path)
        if "add-root-cert" in args and failure == "trust":
            raise RuntimeError("trust failure")
    def spawn(args):
        calls.append(args)
        assert args[:2] == ["node", "ios/scripts/show_home_fixture.mjs"]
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
                raise RuntimeError("consumer failure")
            if failure == "interrupt":
                signal.getsignal(signal.SIGTERM)(signal.SIGTERM, None)
    if failure:
        with pytest.raises((RuntimeError, ValueError, SystemExit)):
            consume()
    else:
        consume()
    assert calls[-2:] == [["xcrun", "simctl", "shutdown", OWNED], ["xcrun", "simctl", "delete", OWNED]]
    assert not any("reset" in call for call in calls)
    assert child.closed == (failure != "trust")
    assert signal.getsignal(signal.SIGTERM) == original
    assert not list(tmp_path.iterdir())


def test_shard_uses_fixture_owned_destination(tmp_path, monkeypatch):
    from contextlib import contextmanager
    from ios.scripts import pr_xctest_shards as shards
    from scripts import ci_native_pr_tests as native

    @contextmanager
    def prepared(*args):
        yield {"SIMULATOR_ID": OWNED, "TEST_RUNNER_AVIBE_FIXTURE_SHOW_HOME_URL": "https://127.0.0.1:8765"}

    monkeypatch.setenv("SIMULATOR_ID", SOURCE)
    monkeypatch.setattr(native, "fixture_env", prepared)
    monkeypatch.setattr(shards, "runfile", lambda *_: "fixture.xctestrun")
    monkeypatch.setattr(subprocess, "run", lambda *args, **kwargs: None)
    calls = []
    monkeypatch.setattr(native, "run_logged", lambda cmd, env, log: calls.append((cmd, env)))
    shards.run_methods(tmp_path, "AvibeSheetFixtureTests", {"runfile": "fixture.xctestrun"},
                       [PREFIX + "testHome"], tmp_path / "result", tmp_path / "log", tmp_path)
    command, env = calls[0]
    assert command[command.index("-destination") + 1] == "platform=iOS Simulator,id=" + OWNED
    assert env["SIMULATOR_ID"] == OWNED
