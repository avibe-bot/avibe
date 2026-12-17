"""Exercise a locally built avault against the independent browser initiator.

Run from the repository root with ``python -m tests.browser_avault_interop PATH``.
Every invocation selects an isolated file store and uses generated synthetic keys.
"""

import argparse
import base64
import hashlib
import json
import os
import subprocess
import tempfile
from pathlib import Path
from unittest.mock import patch

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from core import avault_verification as verifier
from tests.browser_noise_peer import NoiseInitiator
from vibe import browser_channel_custody as custody


def _encode(raw):
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _decode(field):
    return base64.urlsafe_b64decode(field + "=" * (-len(field) % 4))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("binary", type=Path)
    binary = parser.parse_args().binary.resolve(strict=True)
    with tempfile.TemporaryDirectory(prefix="browser-interop-") as directory:
        env = {**os.environ, "HOME": directory, "AVAULT_HOME": directory, "AVAULT_STORE": "file"}
        epoch = "12" * 32

        def call(operation, payload):
            return subprocess.run(
                [binary, "--store", "file", "browser-channel", operation],
                env=env, input=json.dumps(payload).encode(), capture_output=True, timeout=3,
            )

        def provision(pairing_epoch):
            reply = call("provision", {"pairing_epoch": pairing_epoch})
            reply.check_returncode()
            result = json.loads(reply.stdout)
            assert result.keys() == {"public_key", "sealed_key"}
            return result

        key = provision(epoch)
        public = _decode(key["public_key"])
        initiator = NoiseInitiator(public)
        first = initiator.write_handshake()
        request = {"pairing_epoch": epoch, **key, "flight1": _encode(first)}
        accepted = call("respond", request)
        accepted.check_returncode()
        result = json.loads(accepted.stdout)
        assert result.keys() == {"flight2", "receive_key", "send_key"}
        assert initiator.read_handshake(_decode(result["flight2"])) == b""
        nonce = bytes(12)
        receive = AESGCM(_decode(result["receive_key"]))
        send = AESGCM(_decode(result["send_key"]))
        payload = "Browser device café 🧪".encode()
        assert receive.decrypt(nonce, initiator.encrypt(payload), b"") == payload
        assert initiator.decrypt(send.encrypt(nonce, payload, b"")) == payload
        replay = call("respond", request)
        replay.check_returncode()
        replay_result = json.loads(replay.stdout)
        assert all(replay_result[field] != result[field] for field in result)
        try:
            AESGCM(_decode(replay_result["receive_key"])).decrypt(nonce, receive.encrypt(nonce, payload, b""), b"")
        except InvalidTag:
            pass
        else:
            raise AssertionError("A transport message crossed Noise sessions")

        target, _ = verifier.avault_platform_target()
        content = binary.read_bytes()
        digest = hashlib.sha256(content).hexdigest()

        def verify_as(version):
            info = (digest, len(content))
            return verifier._DigestTable(
                releases={version: {target: info}},
                by_target_digest={target: {digest: (version, len(content))}},
                by_target_sizes={target: frozenset({len(content)})},
                versions=(version,),
            )

        # Treat the fresh local build as a synthetic release only inside this process.
        # The real verifier hashes the candidate, enforces the floor and stages it.
        sandbox = {"HOME": directory, "AVIBE_HOME": directory, "AVAULT_HOME": directory, "AVAULT_STORE": "file"}
        with patch.dict(os.environ, sandbox), patch.object(verifier, "_os_staging_fallback_candidates", return_value=[]):
            with patch.object(verifier, "_load_digest_table", return_value=verify_as("0.1.19")):
                try:
                    custody.provision(str(binary), epoch)
                except custody.BrowserCustodyError:
                    assert not list(Path(directory).glob("run/verified-avault/0.1.19-*"))
                else:
                    raise AssertionError("Verified but old helper reached execution")
            with patch.object(verifier, "_load_digest_table", return_value=verify_as("0.1.20")):
                adapter_key = custody.provision(str(binary), epoch)
                adapter_peer = NoiseInitiator(_decode(adapter_key.public_key))
                response = custody.respond(str(binary), epoch, adapter_key, adapter_peer.write_handshake())
                assert adapter_peer.read_handshake(response.flight2) == b""
                assert AESGCM(response.receive_key).decrypt(nonce, adapter_peer.encrypt(payload), b"") == payload
                assert adapter_peer.decrypt(AESGCM(response.send_key).encrypt(nonce, payload, b"")) == payload
                assert list(Path(directory).glob("run/verified-avault/0.1.20-*"))

        new_epoch = "34" * 32
        replacement = provision(new_epoch)
        assert replacement["public_key"] != key["public_key"]
        cases = {
            "wrong pairing epoch": {"pairing_epoch": new_epoch},
            "wrong public key": {"public_key": replacement["public_key"]},
            "wrong sealed key": {"sealed_key": replacement["sealed_key"]},
            "noncanonical encoding": {"flight1": _encode(first) + "="},
            "low order point": {"flight1": _encode(bytes(32) + first[32:])},
            "invalid tag": {"flight1": _encode(first[:-1] + bytes([first[-1] ^ 1]))},
            "wrong prologue": {"flight1": _encode(NoiseInitiator(public, prologue=b"other").write_handshake())},
            "unexpected payload": {"flight1": _encode(NoiseInitiator(public).write_handshake(b"extra"))},
            "unexpected suite": {"suite": "other"},
        }
        for case, override in cases.items():
            refused = call("respond", {**request, **override})
            assert refused.returncode != 0 and not refused.stdout, case
        def system(verb, payload):
            return subprocess.run(
                [binary, "--store", "file", "system", verb, "--key", "sys.fixture.browser.test.token"],
                env=env, input=payload, capture_output=True, timeout=3,
            )

        system_envelope = system("seal", bytes(range(32)))
        system_envelope.check_returncode()
        system_record = json.loads(system_envelope.stdout)
        system_capsule = base64.b64decode(system_record["nonce"]) + base64.b64decode(system_record["ciphertext"])
        assert len(system_capsule) == 60
        wrong_domain = call("respond", {**request, "sealed_key": _encode(system_capsule)})
        assert wrong_domain.returncode != 0 and not wrong_domain.stdout
        capsule = _decode(key["sealed_key"])
        wrong_domain = system("unseal", json.dumps({
            **system_record, "nonce": base64.b64encode(capsule[:12]).decode(),
            "ciphertext": base64.b64encode(capsule[12:]).decode(),
        }).encode())
        assert wrong_domain.returncode != 0 and not wrong_domain.stdout
        (Path(directory) / "machine.key").unlink()
        refused = call("respond", request)
        assert refused.returncode != 0 and not refused.stdout
        assert not (Path(directory) / "machine.key").exists()
        print(f"Browser channel interop passed in both directions; {len(cases) + 3} invalid responses withheld.")


if __name__ == "__main__":
    main()
