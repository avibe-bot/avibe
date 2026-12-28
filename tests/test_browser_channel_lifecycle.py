"""Exercise the durable browser choice and the ordinary service lock on restart."""

from contextlib import contextmanager
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
from types import SimpleNamespace

import httpx
import pytest

from storage.importer import ensure_sqlite_state
from tests.ui_server_test_helpers import _save_config


@pytest.mark.parametrize("safe", [False, True])
def test_second_main_cannot_release_a_previous_service_lifetime(monkeypatch, tmp_path, safe):
    import main
    from vibe import runtime as service

    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    _save_config(tmp_path, paired=True)
    ensure_sqlite_state()
    starts = []

    class Controller:
        service_lock_safe_to_release = safe

        def run(self):
            assert service.current_process_owns_service_instance()
            starts.append(True)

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
        assert len(starts) == 1
        if safe:
            assert not service.service_instance_lock_attached_to_process()
            main.main()
            assert len(starts) == 2
            assert not service.service_instance_lock_attached_to_process()
        else:
            lock = service.get_service_lock_path().read_bytes()
            assert service.current_process_owns_service_instance()
            with pytest.raises(SystemExit) as refused:
                main.main()
            assert refused.value.code == 2 and len(starts) == 1
            assert service.current_process_owns_service_instance()
            assert not service.service_instance_lock_available()[0]
            assert service.get_service_lock_path().read_bytes() == lock
    finally:
        if service.service_instance_lock_attached_to_process():
            service.release_service_instance_lock()



def _serve(path):
    from fastapi import FastAPI
    import uvicorn

    from core import device_channel_release

    app = FastAPI()
    device_channel_release.configure_browser_channel_at_startup()

    @app.get("/probe")
    async def status():
        return {"loaded": device_channel_release.browser_account_loaded_generation(),
                "available": device_channel_release.browser_account_channel_available(generation=device_channel_release.browser_account_loaded_generation())}

    uvicorn.Server(uvicorn.Config(app, uds=path, lifespan="off", log_config=None)).run()


@pytest.mark.skipif(os.name != "posix", reason="Private Unix sockets for the isolated processes")
def test_close_persists_when_only_one_service_restarts(monkeypatch, tmp_path):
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
        args = [sys.executable, "-m", __name__, path]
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
                    return process, result
                except httpx.TransportError:
                    pass
                time.sleep(.02)
            pytest.fail("Browser service process did not start")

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
            assert after["loaded"] is False and not after["available"]
            assert setting.read_choice().transition == closed
        finally:
            for child in children:
                if child.poll() is None:
                    child.kill()
                child.wait(timeout=5)


@pytest.mark.parametrize("committed", [False, True])
def test_close_decision_survives_writer_death_only_after_commit(monkeypatch, tmp_path, committed):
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


def test_expired_request_pruning_limits_both_search_and_deletion(monkeypatch, tmp_path):
    from sqlalchemy import event

    from storage import browser_handover as requests
    from storage.db import get_cached_sqlite_engine
    from storage.device_channel_registry import settings_writer

    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    ensure_sqlite_state()
    with settings_writer() as db:
        for index in range(6):
            requests.create(db, {
                "id": f"page-{index}", "connection_id": "old-connection", "device_id": "browser",
                "account_id": "subject", "session_id": "session", "run_chain_id": "turn",
                "target": "tab", "expires_at": 500 if index == 2 else 10,
                "instance_name": "instance", "chat_title": "synthetic chat title",
            })
    engine = get_cached_sqlite_engine()
    observed = []

    def statement(_, cursor, sql, params, *__):
        if sql.lstrip().startswith("SELECT") and "browser_handover_requests" in sql:
            observed.append((sql, params))

    event.listen(engine, "before_cursor_execute", statement)
    try:
        cursor = requests.prune_expired(engine, 20, limit=2)
    finally:
        event.remove(engine, "before_cursor_execute", statement)
    assert cursor == "page-1"
    [(query, params)] = observed
    with engine.connect() as db:
        with db.exec_driver_sql("EXPLAIN QUERY PLAN " + query, params) as result:
            plan = " ".join(row[3] for row in result)
        assert "SEARCH browser_handover_requests" in plan and "USE TEMP B-TREE" not in plan
        assert [i for i in range(6) if requests.read(db, f"page-{i}")] == [2, 3, 4, 5]
    assert requests.prune_expired(engine, 20, cursor=cursor, limit=2) == "page-3"
    with engine.connect() as db:
        assert requests.read(db, "page-2")["chat_title"] == "synthetic chat title"
        assert requests.read(db, "page-3") is None and requests.read(db, "page-4") is not None


def test_empty_browser_request_cleanup_can_run_while_a_writer_holds_the_lock(monkeypatch, tmp_path):
    from storage import browser_handover
    from storage.agent_session_rows import reserve_write_lock
    from storage.db import get_cached_sqlite_engine

    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    ensure_sqlite_state()
    engine = get_cached_sqlite_engine()
    with engine.begin() as writer:
        reserve_write_lock(writer)
        assert browser_handover.prune_expired(engine, 20) == ""


if __name__ == "__main__":
    _serve(sys.argv[1])
