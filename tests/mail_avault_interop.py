"""Run ``python -m tests.mail_avault_interop PATH`` against a trusted local avault build.

Use only synthetic keys, in a temporary Avibe home and an explicit file store.
The verifier still hashes and stages the supplied binary on every call.
"""

import argparse
import hashlib
import json
import os
import tempfile
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from core import avault_verification as verifier
from vibe import mail_custody as mail


def _table(binary: Path, version: str):
    target, _ = verifier.avault_platform_target()
    raw = binary.read_bytes()
    digest = hashlib.sha256(raw).hexdigest()
    return verifier._DigestTable(
        releases={version: {target: (digest, len(raw))}},
        by_target_digest={target: {digest: (version, len(raw))}},
        by_target_sizes={target: frozenset({len(raw)})}, versions=(version,),
    )


def _recipient(slot):
    return mail.MailRecipient(slot.instance_id, slot.seal_key, slot.sign_key, slot.key_id)


def _lifecycle(binary, root):
    from config.v2_config import V2Config
    from storage.importer import ensure_sqlite_state
    from vibe import mail_identity as identity

    config = V2Config.default()
    cloud = config.remote_access.vibe_cloud
    cloud.enabled = True
    cloud.backend_url, cloud.instance_id = "https://backend.test", "Alice"
    cloud.instance_secret, cloud.session_secret = "synthetic-instance", "synthetic-session"
    config.agents.avault.cli_path = binary
    config.save()
    ensure_sqlite_state()
    assert identity.mail_key_path() == root / "state/mail-key.json"
    pending = identity.create_candidate()
    proof = identity.attest_snapshot(pending)
    assert proof.encode() not in identity.mail_key_path().read_bytes()
    active = identity.install_candidate(pending)
    assert identity.attest_snapshot(active, target="current") == proof
    assert identity.read_snapshot() == active
    alice = active.current
    bob = mail.provision(binary, backend_origin=alice.backend_origin, instance_id="Bob")
    other = mail.provision(binary, backend_origin=alice.backend_origin, instance_id="Alice")
    letter_id = str(uuid4())
    content = bytes(range(256)) * 192  # A2 maximum, larger than typical pipe buffers
    outgoing = identity.seal_letter(active, recipient=_recipient(bob), letter_id=letter_id, content=content)
    opened = mail.open_letter(binary, slot=bob, addressed_key_id=bob.key_id,
                              letter={"letter_id": letter_id, "sealed": outgoing})
    assert opened == mail.MailOpenOpened(1, alice.instance_id, alice.seal_key, alice.sign_key, alice.key_id, content)

    def incoming(slot):
        sealed = mail.seal(binary, slot=bob, recipient=_recipient(slot), letter_id=letter_id, content=content)
        return {"letter_id": letter_id, "sealed": sealed}

    good = incoming(alice)
    result = identity.open_letter(active, addressed_key_id=alice.key_id, raw_letter_json=json.dumps(good))
    assert result == mail.MailOpenOpened(1, bob.instance_id, bob.seal_key, bob.sign_key, bob.key_id, content)
    tampered = dict(good, sealed=("B" if good["sealed"][0] == "A" else "A") + good["sealed"][1:])
    assert identity.open_letter(active, addressed_key_id=alice.key_id, letter=tampered) == mail.MailOpenRejected()
    wrong = incoming(other)
    try:
        identity.open_letter(active, addressed_key_id=other.key_id, letter=wrong)
    except mail.MailAddressingMismatchError:
        pass
    else:
        raise AssertionError("Wrongly addressed pull reached open")
    # Directly exercise the helper's K1-slot/K2-ciphertext case, distinct from the row guard.
    assert mail.open_letter(binary, slot=alice, addressed_key_id=alice.key_id, letter=wrong) == mail.MailOpenRejected()
    assert identity.drop_candidate(identity.create_candidate()) == active
    identity.clear_current(active)
    assert identity.read_snapshot().current is None


def _vectors(binary, master):
    from config.atomic_io import write_atomic

    raw = (Path(__file__).parent / "fixtures/avault/mail_v1.json").read_bytes()
    assert hashlib.sha256(raw).hexdigest() == "91a98fc2a95e90f904d083c0daaa9aa0a07b746a5e81c95933d9976c16421258"
    vectors = json.loads(raw)
    for role in ("sender", "replacement", "recipient"):
        record = vectors[role]
        write_atomic(master, mail.decode_field(record["master"], 32))
        slot = mail.MailSlot.from_wire(record["slot"])
        assert mail.attest(binary, slot) == record["proof"]

    def open_as(local, letter):
        return mail.open_letter(binary, slot=local, addressed_key_id=local.key_id, letter=letter)

    for case in vectors["letters"]:
        reply = case["open"]
        opened = open_as(slot, {"letter_id": case["letter_id"], "sealed": case["sealed"]})
        assert isinstance(opened, mail.MailOpenOpened)
        assert {"status": "opened", "kind": opened.kind, "sender_id": opened.sender_id,
                "sender_seal_key": opened.sender_seal_key, "sender_sign_key": opened.sender_sign_key,
                "sender_key_id": opened.sender_key_id, "content": mail.encode_field(opened.content)} == reply
    first = vectors["letters"][0]
    bad = {"letter_id": vectors["negative"]["wrong_letter_id"], "sealed": first["sealed"]}
    assert open_as(slot, bad) == mail.MailOpenRejected()
    negative = vectors["negative"]
    for case in negative["inner"] + negative["outer"]:
        assert open_as(slot, {"letter_id": first["letter_id"], "sealed": case["sealed"]}) == mail.MailOpenRejected(), case["name"]
    assert open_as(slot, None) == mail.MailOpenRejected()
    for case in negative["slots"]:
        changes = case["replace"]
        if "master" in changes:
            write_atomic(master, mail.decode_field(changes["master"], 32))
            assert open_as(slot, bad) == mail.MailOpenUnavailable()
            write_atomic(master, mail.decode_field(vectors["recipient"]["master"], 32))
            continue
        try:
            corrupt = mail.MailSlot.from_wire({**slot.to_wire(), **changes})
        except mail.MailCustodyError:
            assert case["name"] in ("short", "long")
            continue
        assert open_as(corrupt, bad) == mail.MailOpenUnavailable(), case["name"]
        assert open_as(corrupt, None) == mail.MailOpenUnavailable(), case["name"]
    master.unlink()
    assert open_as(slot, None) == mail.MailOpenUnavailable() and not master.exists()
    print(f"Known answers passed: three proofs, both letter kinds, {len(negative['inner']) + len(negative['outer'])} "
          "invalid letters, wrong master, corrupt slot and missing-root checks.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("binary", type=Path)
    binary = parser.parse_args().binary.resolve(strict=True)
    with tempfile.TemporaryDirectory(prefix="mail-interop-") as directory:
        root = Path(directory).resolve()
        store = root / "vault"
        store.mkdir(mode=0o700)
        master = store / "machine.key"
        env = {name: os.environ[name] for name in ("TMPDIR", "SystemRoot", "WINDIR", "GIT_CONFIG_NOSYSTEM") if name in os.environ}
        env.update(HOME=directory, USERPROFILE=directory, PATH=os.defpath, AVIBE_HOME=directory,
                   AVAULT_HOME=str(store), AVAULT_STORE="file", TEMP=directory, TMP=directory)
        with patch.dict(os.environ, env, clear=True), patch.object(verifier, "_os_staging_fallback_candidates", return_value=[]):
            from storage.db import dispose_cached_sqlite_engines
            from vibe import api

            with patch.object(api, "_avault_store_args", return_value=["--store", "file"]):
                with patch.object(verifier, "_load_digest_table", return_value=_table(binary, "0.1.20")):
                    try:
                        mail.provision(str(binary), backend_origin="https://backend.test", instance_id="old")
                    except mail.MailCustodyError as exc:
                        assert not exc.authorization_required and not master.exists()
                    else:
                        raise AssertionError("Old avault reached provision")
                with patch.object(verifier, "_load_digest_table", return_value=_table(binary, "0.1.21")):
                    try:
                        _lifecycle(str(binary), root)
                        assert list(root.glob("run/verified-avault/0.1.21-*"))
                        _vectors(str(binary), master)
                    finally:
                        dispose_cached_sqlite_engines()
    print("Mail interop passed: 0.1.20 refused, 0.1.21 staged, slot lifecycle, two-way delivery, tamper and wrong key.")


if __name__ == "__main__":
    main()
