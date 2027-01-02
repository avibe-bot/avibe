"""Hosted proof only: hold the actual exit event until the fixture joins its writer."""
from contextlib import contextmanager
import json
import threading

import pytest

from tests import test_device_pairing_v2 as pairing
from tests.test_device_pairing_v2 import plugin, voice_codec  # noqa: F401


@pytest.mark.parametrize("body", [pairing.test_service_starts_and_stops_a_detached_listener,
                                   pairing.test_cross_process_listener_claims_while_the_host_redeems_and_unpairs])
def test_join_precedes_directory_removal(body, monkeypatch, voice_codec, capsys):
    from avibe_device import listener_log, v2_service

    waiting, release, observed = (threading.Event() for _ in range(3))
    event = listener_log.event

    def gate(path, action, origin, **fields):
        if path == root and action == "exit":
            waiting.set()
            assert release.wait(15)
        return event(path, action, origin, **fields)

    try:
        with contextmanager(pairing.short_root.__wrapped__)(monkeypatch) as root:
            factory = v2_service.threading.Thread

            def wrap(**options):
                thread = factory(**options)
                child = options["args"][1]
                join = thread.join

                def at_join(timeout):
                    assert 0 < timeout <= 5
                    assert waiting.wait(5) and child.returncode == 0
                    assert (root / "plugin.log").exists() and not (root / "listener.json").exists()
                    release.set()
                    join(timeout)
                    assert not thread.is_alive()
                    row = json.loads((root / "plugin.log").read_text().splitlines()[-1])
                    assert (row["action"], row["pid"], row["exit_code"]) == ("exit", child.pid, 0)
                    observed.set()

                thread.join = at_join
                return thread

            monkeypatch.setattr(v2_service.threading, "Thread", wrap)
            monkeypatch.setattr(listener_log, "event", gate)
            body(root, monkeypatch, voice_codec)
        assert observed.is_set() and not root.exists()
        with capsys.disabled():
            print("JOIN-PROOF:", body.__name__, "child reaped; join -> exit row -> writer done -> directory removed", flush=True)
    finally:
        release.set()


def test_stuck_writer_fails_closed(monkeypatch, capsys):
    from avibe_device import listener_log, v2_service

    release = threading.Event()
    monkeypatch.setattr(listener_log, "reap", lambda root: release.wait(15))
    try:
        with pytest.raises(pytest.fail.Exception, match="Pairing listener reaper did not finish"):
            with contextmanager(pairing.short_root.__wrapped__)(monkeypatch) as root:
                writer = v2_service.threading.Thread(target=listener_log.reap, args=(root,), daemon=True)
                writer.start()
        assert writer.is_alive()
        with capsys.disabled():
            print("JOIN-PROOF: stuck writer failed with fixed reason", flush=True)
    finally:
        release.set()
        if 'writer' in locals():
            writer.join(5)
