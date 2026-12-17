"""The helper boundary never retries or accepts malformed session key material."""

import json
import sys
from types import SimpleNamespace

import pytest

from core.avault_verification import AvaultVerificationError, AvaultVersionTooOldError
from vibe import browser_channel_custody as custody


@pytest.mark.parametrize("failure", ["unverified", "old", "authorization", "timeout", "extra", "short_key", "duplicate"])
def test_helper_failures_withhold_handshake_result(monkeypatch, failure):
    from vibe import api

    monkeypatch.setattr(api, "_avault_store_args", lambda: [])
    launches = []
    runs = []
    epoch = "12" * 32
    key = custody.BrowserStaticKey(custody.encode_field(bytes(32)), custody.encode_field(bytes(60)))

    def prepare(**options):
        launches.append(options)
        if failure == "unverified":
            raise AvaultVerificationError("fixture")
        if failure == "old":
            raise AvaultVersionTooOldError("fixture", actual_version="0.1.19", minimum_version="0.1.20")
        return SimpleNamespace(exec_path="/isolated/staged/avault", exec_dir="/isolated/staged")

    def run(command, directory, payload):
        runs.append(command)
        assert command == ["/isolated/staged/avault", "browser-channel", "respond"]
        assert directory == "/isolated/staged"
        assert json.loads(payload) == {
            "pairing_epoch": epoch, "public_key": key.public_key,
            "sealed_key": key.sealed_key, "flight1": custody.encode_field(bytes(48)),
        }
        if failure in {"authorization", "timeout"}:
            raise custody.BrowserCustodyError("fixture")
        result = {"flight2": custody.encode_field(bytes(48)), "receive_key": key.public_key, "send_key": key.public_key}
        if failure == "extra":
            result["private_key"] = "synthetic prohibited field"
        elif failure == "short_key":
            result["receive_key"] = custody.encode_field(bytes(16))
        if failure == "duplicate":
            return json.dumps(result).encode()[:-1] + b',"flight2":"duplicate"}'
        return json.dumps(result).encode()

    monkeypatch.setattr(custody, "prepare_verified_avault_launch", prepare)
    monkeypatch.setattr(custody, "_pipe", run)
    with pytest.raises(custody.BrowserCustodyError):
        custody.respond("configured-avault", epoch, key, bytes(48))
    assert launches == [{"configured_path": "configured-avault", "min_version": "0.1.20"}]
    assert len(runs) == (0 if failure in {"unverified", "old"} else 1)


@pytest.mark.parametrize("source", [
    "import sys; sys.stdout.write('x' * 65536)",
    "import sys; sys.stdout.write('{}'); sys.exit(77)",
    "import sys, time; sys.stdout.write('{}'); sys.stdout.flush(); time.sleep(2)",
])
def test_pipe_withholds_oversized_partial_or_timed_out_output(tmp_path, monkeypatch, source):
    monkeypatch.setattr(custody, "_HELPER_TIMEOUT", 0.4)
    with pytest.raises(custody.BrowserCustodyError):
        custody._pipe([sys.executable, "-c", "import sys; sys.stdin.read(); " + source], str(tmp_path), b"{}")
