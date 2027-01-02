"""Hosted proof only. Exercise the actual fixture against a refused launch."""
import socket
from contextlib import aclosing

import pytest

from tests import test_device_session_e2e as session
from tests.test_device_session_e2e import device_codec, device_home, published, voice_codec  # noqa: F401


async def test_fixture_names_real_managed_bind_failure(device_codec, device_home, tmp_path, monkeypatch, published, capsys):
    choose = session._port
    with socket.socket() as blocker:
        def collide():
            port = choose()
            blocker.bind(("127.0.0.1", port))
            blocker.listen()
            return port

        monkeypatch.setattr(session, "_port", collide)
        async with aclosing(session.device_runtime.__wrapped__(
                device_codec, device_home, tmp_path, monkeypatch, published)) as fixture:
            with pytest.raises(pytest.fail.Exception) as failure:
                await anext(fixture)
            report = str(failure.value)
            assert "No live managed listener after restore" in report
            assert "listener_failed at device_listener.py:" in report
            assert "exit=1 diagnostics=['address_in_use']" in report
            assert "127.0.0.1" not in report and str(device_home) not in report
            with capsys.disabled():
                print("RESTORE-EVIDENCE:", report, flush=True)
