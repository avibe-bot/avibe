"""Exercise browser ownership across real, overlapping UI processes."""

import os
from contextlib import contextmanager, nullcontext
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
from types import SimpleNamespace

import httpx
import pytest

from config.paths import get_sqlite_state_path
from core import browser_channel_runtime as runtime
from storage.importer import ensure_sqlite_state
from tests.ui_server_test_helpers import _save_config


def test_stopped_controller_keeps_ownership_until_its_work_ends():
    old = runtime.start_owner("controller")
    try:
        with runtime.work(expected_role="controller"):
            runtime.stop_owner(old)
            assert not runtime.join_owner(old, wait=False)
            with pytest.raises(RuntimeError, match="previous runtime"):
                runtime.start_owner("controller")
    finally:
        runtime.stop_owner(old)
        assert runtime.join_owner(old)

    new = runtime.start_owner("controller")
    try:
        runtime.stop_owner(old)
        assert not runtime.join_owner(old, wait=False)
        assert runtime.owner("controller") == new
    finally:
        runtime.stop_owner(new)
        assert runtime.join_owner(new)


@pytest.mark.parametrize("safe", [False, True])
def test_second_main_cannot_release_a_previous_service_lifetime(monkeypatch, tmp_path, safe):
    import main
    from vibe import runtime as service

    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    _save_config(tmp_path, paired=True)
    ensure_sqlite_state()
    owners = []

    class Controller:
        service_lock_safe_to_release = safe

        def run(self):
            owners.append(runtime.owner("controller"))
            assert service.current_process_owns_service_instance()

    @contextmanager
    def prepare():
        service.acquire_service_instance_lock()
        yield lambda _: SimpleNamespace(imported=False, db_path="", backup_path="")

    monkeypatch.setattr(main, "_shipping_preparation", prepare)
    monkeypatch.setattr(main, "_load_controller", lambda config, logger: (lambda _: Controller(), config))
    monkeypatch.setattr(main.signal, "signal", lambda *_: None)
    for name in ("raise_open_file_limit", "observe_service_startup", "setup_logging", "shutdown_service_logging",
                 "start_macos_session_diagnostics", "_stop_owned_desktop_runtime_ui", "_relocate_home_stores"):
        monkeypatch.setattr(main, name, lambda *_: None)
    try:
        main.main()
        assert len(owners) == 1 and owners[0]
        if safe:
            assert not service.service_instance_lock_attached_to_process()
            main.main()
            assert len(owners) == 2 and owners[1] and owners[0] != owners[1]
            assert not service.service_instance_lock_attached_to_process()
        else:
            lock = service.get_service_lock_path().read_bytes()
            assert service.current_process_owns_service_instance()
            with pytest.raises(SystemExit) as refused:
                main.main()
            assert refused.value.code == 2 and len(owners) == 1
            assert service.current_process_owns_service_instance()
            assert not service.service_instance_lock_available()[0]
            assert service.get_service_lock_path().read_bytes() == lock
    finally:
        if service.service_instance_lock_attached_to_process():
            service.release_service_instance_lock()
        if owners and not runtime.unowned():
            assert runtime.join_owner(owners[-1], wait=False)


def _serve(path, release, role):
    from threading import Event, Thread

    from fastapi import FastAPI
    import uvicorn

    from core import device_channel_release
    from vibe.browser_loopback import serving_browser_ui_owner

    app = FastAPI()
    server = uvicorn.Server(uvicorn.Config(app, uds=path, lifespan="off", log_config=None))
    device_channel_release.configure_browser_channel_at_startup()
    publisher_started = Event()
    if role == "controller":
        runtime.start_owner(role)

    @app.get("/probe")
    async def status():
        return {"owner": runtime.owner(role), "started": publisher_started.is_set(),
                "loaded": device_channel_release.browser_account_loaded_generation(),
                "available": device_channel_release.browser_account_channel_available()}

    @app.post("/probe/publish")
    async def publish():
        def pending():
            with runtime.work(expected_role=role):
                publisher_started.set()
                while not release.exists():
                    time.sleep(.01)

        Thread(target=pending, daemon=True).start()
        return {"started": True}

    @app.post("/probe/stop")
    async def stop():
        server.should_exit = True
        return {"stopping": True}

    with serving_browser_ui_owner() if role == "ui" else nullcontext():
        server.run()


@pytest.mark.skipif(os.name != "posix", reason="Private Unix sockets for the isolated processes")
def test_successor_ui_cannot_claim_browser_until_old_publisher_joins(monkeypatch, tmp_path):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    monkeypatch.delenv("AVIBE_BROWSER_EXTENSION_ORIGINS", raising=False)
    _save_config(tmp_path, paired=True)
    ensure_sqlite_state()
    assert get_sqlite_state_path().is_relative_to(tmp_path)
    release = tmp_path / "release-publisher"

    with TemporaryDirectory(prefix="b6160-own-") as short:
        paths = [str(Path(short) / f"{number}.sock") for number in range(2)]
        clients = [httpx.Client(transport=httpx.HTTPTransport(uds=path), base_url="http://probe", timeout=.25)
                   for path in paths]
        children = []

        def spawn(index):
            children.append(subprocess.Popen([sys.executable, "-m", __name__, paths[index], str(release), "ui"],
                                             stdout=subprocess.DEVNULL))

        def wait_for(index, predicate):
            deadline = time.monotonic() + 6
            while time.monotonic() < deadline:
                assert children[index].poll() is None
                try:
                    response = clients[index].get("/probe").raise_for_status().json()
                    if predicate(response):
                        return response
                except (httpx.TransportError, httpx.HTTPStatusError):
                    pass
                time.sleep(.03)
            pytest.fail(f"Probe did not reach expected state for UI process {index}")

        try:
            spawn(0)
            old = wait_for(0, lambda status: status["owner"])["owner"]
            clients[0].post("/probe/publish").raise_for_status()
            wait_for(0, lambda status: status["started"])
            spawn(1)
            assert wait_for(1, lambda status: True)["owner"] is None
            clients[0].post("/probe/stop").raise_for_status()
            assert wait_for(1, lambda status: True)["owner"] is None
            assert children[0].poll() is None
            release.touch()
            assert wait_for(1, lambda status: status["owner"])["owner"] != old
            assert children[0].wait(timeout=5) == 0
        finally:
            release.touch()
            for child in children:
                if child.poll() is None:
                    child.kill()
                child.wait(timeout=5)
            for client in clients:
                client.close()


@pytest.mark.skipif(os.name != "posix", reason="Private Unix sockets for the isolated processes")
@pytest.mark.parametrize("role", ["ui", "controller"])
def test_close_persists_when_only_one_service_restarts(monkeypatch, tmp_path, role):
    from types import SimpleNamespace

    from vibe import browser_channel_setting as setting

    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    monkeypatch.delenv("AVIBE_BROWSER_EXTENSION_ORIGINS", raising=False)
    monkeypatch.setattr(setting, "release_ready", lambda: True)
    _save_config(tmp_path, paired=True)
    ensure_sqlite_state()
    owner = SimpleNamespace(can_change_owner_machine_settings=True, is_remote=False)
    opened = setting.save_choice(True, owner).transition
    with TemporaryDirectory(prefix="b6160-role-") as short:
        path = str(Path(short) / "service.sock")
        args = [sys.executable, "-m", __name__, path, str(tmp_path / "unused"), role]
        children = []

        def spawn_ready():
            process = subprocess.Popen(args, stdout=subprocess.DEVNULL)
            children.append(process)
            until = time.monotonic() + 6
            while time.monotonic() < until:
                assert process.poll() is None
                try:
                    with httpx.Client(transport=httpx.HTTPTransport(uds=path), base_url="http://probe",
                                      timeout=.25) as client:
                        result = client.get("/probe").raise_for_status().json()
                    if result["owner"]:
                        return process, result
                except httpx.TransportError:
                    pass
                time.sleep(.02)
            pytest.fail(f"Browser {role} process did not start")

        try:
            old, before = spawn_ready()
            assert before["loaded"] == opened.id and before["available"]
            old.kill()
            old.wait(timeout=5)
            Path(path).unlink(missing_ok=True)
            # The other side and the plugin are absent. No acknowledgement
            # is needed to commit or read back the close.
            closed = setting.save_choice(False, owner, expected_decision=opened.id).transition
            assert closed.phase == "off" and setting.read_choice().transition == closed
            _, after = spawn_ready()
            assert after["owner"] != before["owner"]
            assert after["loaded"] is False and not after["available"]
            assert setting.read_choice().transition == closed
        finally:
            for child in children:
                if child.poll() is None:
                    child.kill()
                child.wait(timeout=5)


@pytest.mark.parametrize("committed", [False, True])
def test_close_decision_survives_writer_death_only_after_commit(monkeypatch, tmp_path, committed):
    from types import SimpleNamespace

    from storage import browser_channel_lifecycle as lifecycle
    from vibe import browser_channel_setting as setting

    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    monkeypatch.setattr(setting, "release_ready", lambda: True)
    _save_config(tmp_path, paired=True)
    ensure_sqlite_state()
    owner = SimpleNamespace(can_change_owner_machine_settings=True, is_remote=False)
    opened = setting.save_choice(True, owner).transition
    signal = tmp_path / "writer-reached-boundary"
    command = """
import sys, time
from pathlib import Path
from storage import browser_channel_lifecycle as lifecycle
from storage.device_channel_registry import settings_writer
signal = Path(sys.argv[1])
with settings_writer() as db:
    previous = lifecycle.read(db)
    lifecycle.save(db, previous, previous.scope, enabled=False)
    if sys.argv[2] == 'before':
        signal.touch()
        time.sleep(15)
signal.touch()
time.sleep(15)
"""
    child = subprocess.Popen([sys.executable, "-c", command, str(signal), "after" if committed else "before"])
    try:
        deadline = time.monotonic() + 5
        while not signal.exists() and time.monotonic() < deadline:
            assert child.poll() is None
            time.sleep(.01)
        assert signal.exists()
    finally:
        if child.poll() is None:
            child.kill()
        child.wait(timeout=5)
    saved = setting.read_choice()
    if committed:
        assert not saved.enabled and saved.transition.phase == "off"
        assert saved.transition.scope == opened.scope and saved.transition.id != opened.id
    else:
        assert saved.enabled and saved.transition == opened


if __name__ == "__main__":
    _serve(sys.argv[1], Path(sys.argv[2]), sys.argv[3])
