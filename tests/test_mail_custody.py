"""Mail service boundary: only attributable rows can produce a completed decision."""

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from core.avault_verification import AvaultVerificationError, AvaultVersionTooOldError
from vibe import mail_custody as mail

_VECTORS = Path(__file__).parent / "fixtures/avault/mail_v1.json"
_DATA = json.loads(_VECTORS.read_bytes())
_SLOT = mail.MailSlot.from_wire(_DATA["recipient"]["slot"])
_OTHER = _DATA["sender"]["slot"]
_TO = mail.MailRecipient(**{k: _OTHER[k] for k in ("instance_id", "seal_key", "sign_key", "key_id")})
_ID = _DATA["letters"][0]["letter_id"]
_LETTER = {"letter_id": _ID, "sealed": "A-_"}
_CANARY = "PRIVATE_CONTENT_CANARY"


def test_pinned_mail_v1_vectors():
    assert hashlib.sha256(_VECTORS.read_bytes()).hexdigest() == "91a98fc2a95e90f904d083c0daaa9aa0a07b746a5e81c95933d9976c16421258"


@pytest.mark.parametrize("name,validate", [
    ("instance_id", mail.validate_instance_id), ("letter_id", mail.validate_letter_id),
    ("backend_origin", mail.validate_backend_origin),
    ("base64url", lambda value: mail.encode_field(mail.decode_field(value, len(value) * 6 // 8))),
])
def test_shared_validators(name, validate):
    cases = _DATA["validators"][name]
    for value in cases["valid"]:
        assert validate(value) == value
    for value in cases["invalid"]:
        with pytest.raises(mail.MailCustodyError):
            validate(value)


def test_only_pairing_urls_can_be_normalized():
    normalizable = {
        "HTTPS://example.test": "https://example.test", "https://Bad.test": "https://bad.test",
        "https://host/": "https://host", "https://host:443": "https://host",
        "https://[2001:DB8::1]": "https://[2001:db8::1]", "https://[2001:0db8::1]": "https://[2001:db8::1]",
        "https://[2001:db8:0:0:1::1]": "https://[2001:db8::1:0:0:1]",
    }
    for url in _DATA["validators"]["backend_origin"]["invalid"] + [None, "https://x//", "https://x?", "https://x#"]:
        if url in normalizable:
            assert mail.canonicalize_backend_origin(url) == normalizable[url]
        else:
            with pytest.raises(mail.MailCustodyError):
                mail.canonicalize_backend_origin(url)
    assert mail.canonicalize_backend_origin("HTTPS://EXAMPLE.TEST:443/") == "https://example.test"


@pytest.fixture
def helper(monkeypatch, tmp_path):
    from vibe import api

    monkeypatch.setattr(api, "_avault_store_args", lambda: ["--store", "file"])
    monkeypatch.setenv("AVAULT_STORE", "file")
    launches = []

    def prepare(**kwargs):
        assert kwargs == {"configured_path": "configured", "min_version": "0.1.21"}
        launches.append(kwargs)
        return SimpleNamespace(exec_path="/verified/avault", exec_dir=str(tmp_path))

    monkeypatch.setattr(mail, "prepare_verified_avault_launch", prepare)
    return launches


@pytest.fixture
def wire(helper, monkeypatch):
    state = SimpleNamespace(requests=[], reply=b'{"status":"rejected"}')

    def exchange(command, directory, payload, cap):
        assert command[:-1] == ["/verified/avault", "--store", "file", "mail"]
        assert cap == next(item["bytes"] for item in _DATA["transport"]["caps"] if item["operation"] == command[-1])
        assert not payload.endswith(b"\n") and len(payload) <= cap
        state.requests.append((command[-1], json.loads(payload)))
        return state.reply

    monkeypatch.setattr(mail, "_pipe", exchange)
    return state


def _open(**kwargs):
    return mail.open_letter("configured", slot=_SLOT, addressed_key_id=_SLOT.key_id, **kwargs)


def _seal(content=b"body"):
    return mail.seal("configured", slot=_SLOT, recipient=_TO, letter_id=_ID, content=content)


def test_closed_requests_and_non_open_replies(wire):
    binding = {"backend_origin": _SLOT.backend_origin, "instance_id": _SLOT.instance_id}
    slot = _DATA["recipient"]["slot"]
    wire.reply = json.dumps(slot).encode()
    assert mail.provision("configured", **binding) == _SLOT
    wire.reply = json.dumps({"proof": _DATA["recipient"]["proof"]}).encode()
    assert mail.attest("configured", _SLOT) == _DATA["recipient"]["proof"]
    for bucket in (4096, 16_384, 65_536):
        sealed = mail.encode_field(bytes(bucket + 48))
        wire.reply = json.dumps({"sealed": sealed}).encode()
        assert _seal() == sealed
    assert wire.requests[:3] == [
        ("provision", binding), ("attest", {"slot": slot}),
        ("seal", {"slot": slot, "recipient": _TO.to_wire(), "letter_id": _ID, "content": "Ym9keQ"}),
    ]
    for reply in ({**slot, "proof": "extra"}, {**slot, "instance_id": "other"}, {**slot, "sealed_slot": "AA"}):
        wire.reply = json.dumps(reply).encode()
        with pytest.raises(mail.MailCustodyError):
            mail.provision("configured", **binding)
    for reply in ({"proof": "AA"}, {"proof": _DATA["recipient"]["proof"] + "="}, {"status": "rejected"}):
        wire.reply = json.dumps(reply).encode()
        with pytest.raises(mail.MailCustodyError):
            mail.attest("configured", _SLOT)
    for size in (*_DATA["negative"]["wire_sizes"], 131_120):
        wire.reply = json.dumps({"sealed": mail.encode_field(bytes(size))}).encode()
        with pytest.raises(mail.MailCustodyError):
            _seal()
    count = len(wire.requests)
    with pytest.raises(mail.MailCustodyError):
        _seal("text")
    assert len(wire.requests) == count


def test_instance_content_limit_applies_in_both_directions(wire):
    content = bytes(49_152)
    sealed = mail.encode_field(bytes(65_536 + 48))
    wire.reply = json.dumps({"sealed": sealed}).encode()
    assert _seal(content) == sealed
    for size in (0, 49_153):
        with pytest.raises(mail.MailCustodyError):
            _seal(bytes(size))
    assert len(wire.requests) == 1
    for size in (0, 49_152, 49_153):
        reply = {**_DATA["letters"][0]["open"], "content": mail.encode_field(bytes(size))}
        wire.reply = json.dumps(reply).encode()
        result = _open(letter=_LETTER)
        if size == 49_152:
            assert isinstance(result, mail.MailOpenOpened) and result.content == content
        else:
            assert result == mail.MailOpenUnavailable()


def test_open_requires_one_explicit_input(wire):
    for arguments in ({}, {"letter": None, "raw_letter_json": "null"},
                      {"raw_letter_json": bytearray()}, {"raw_letter_json": memoryview(b"{}")},
                      {"raw_letter_json": _LETTER}):
        with pytest.raises(TypeError):
            _open(**arguments)
    assert not wire.requests
    assert _open(letter=None) == mail.MailOpenRejected()
    assert wire.requests[-1][1]["letter"] is None


def test_preflight_rebuilds_only_the_two_fields_and_never_forwards_raw_json(wire):
    for raw in (_LETTER, json.dumps(_LETTER), json.dumps(_LETTER).encode()):
        assert _open(letter=raw) == mail.MailOpenRejected()
        assert wire.requests[-1] == ("open", {"slot": _SLOT.to_wire(), "letter": _LETTER})
    for size in (1, 1_485_546, 1_485_547):
        valid = {**_LETTER, "sealed": "x" * size}
        assert mail.filter_untrusted_letter(valid) == valid
    malformed = [None, 0, [], {}, {"letter_id": _ID}, {"sealed": "x"}, {**_LETTER, "extra": 1}, b"\xff",
                 json.dumps(_LETTER) + "{}", b'{"sealed":NaN}', "[" * 2000]
    for field in _LETTER:
        malformed.append(json.dumps(_LETTER)[:-1] + f',"{field}":"{_LETTER[field]}"}}')
    malformed.extend({**_LETTER, "letter_id": v} for v in [None, 1, [], *_DATA["validators"]["letter_id"]["invalid"]])
    malformed.extend({**_LETTER, "sealed": v} for v in [None, 1, True, {}, [], "", "\ud800", "é", "AA=", "a+", "A/",
                                                         "\n", "a\n", " x", "x\x00", "x" * 1_485_548])
    for item in malformed:
        assert mail.filter_untrusted_letter(item) is None
        assert _open(letter=item) == mail.MailOpenRejected()
        assert wire.requests[-1] == ("open", {"slot": _SLOT.to_wire(), "letter": None})
    # Use raw JSON to retain duplicate detection through the adapter.
    duplicate = json.dumps(_LETTER)[:-1] + ',"sealed":"abc"}'
    assert _open(raw_letter_json=duplicate.encode()) == mail.MailOpenRejected()
    assert wire.requests[-1][1]["letter"] is None


def test_addressed_to_another_slot_never_reaches_helper_even_as_null(helper):
    k2 = _DATA["replacement"]["slot"]["key_id"]
    ciphertext = next(case["sealed"] for case in _DATA["negative"]["outer"] if case["name"] == "replacement_key")
    for addressed in (None, 1, "", k2, [_SLOT.key_id]):
        with pytest.raises(mail.MailAddressingMismatchError):
            mail.open_letter("configured", slot=_SLOT, addressed_key_id=addressed,
                             letter={"letter_id": _ID, "sealed": ciphertext})
    assert not helper


def test_only_exact_opened_or_rejected_reply_is_a_decision(wire):
    one, two = [letter["open"] for letter in _DATA["letters"]]
    for reply in (one, two):
        wire.reply = json.dumps(reply).encode()
        result = _open(letter=_LETTER)
        assert isinstance(result, mail.MailOpenOpened) and result.kind == reply["kind"]
        assert mail.encode_field(result.content) == reply["content"]
    for change in ({"kind": True}, {"kind": 1.0}, {"kind": 3}, {"kind": 2}, {"sender_id": _SLOT.instance_id},
                   {"sender_id": "smtp.avibe.email"}, {"sender_seal_key": None}, {"sender_key_id": "?"},
                   {"sender_sign_key": "AA"}, {"content": "AB"}, {"extra": "x"}, {"status": "rejected"}):
        wire.reply = json.dumps({**one, **change}).encode()
        assert _open(letter=None) == mail.MailOpenUnavailable()
    for change in ({"sender_id": "other"}, {"sender_seal_key": one["sender_seal_key"]},
                   {"content": mail.encode_field(bytes(1_048_577))}):
        wire.reply = json.dumps({**two, **change}).encode()
        assert _open(letter=None) == mail.MailOpenUnavailable()
    for reply in (b'{}', b'[]', b'{"status":"rejected","extra":0}', b'{"status":"opened"}', b'\xff',
                  b'{"status":"rejected","status":"rejected"}', b'{"status":"rejected"}{}', b'NaN', b'Infinity',
                  b'{"status":"rejected"}\n'):
        wire.reply = reply
        assert _open(letter=None) == mail.MailOpenUnavailable()
    wire.reply = json.dumps({**one, "content": mail.encode_field(_CANARY.encode())}).encode()
    assert _CANARY not in repr(_open(letter=None)) and _SLOT.sealed_slot not in repr(_SLOT)


@pytest.mark.parametrize("failure", ["old", "unverified", "passphrase", "invalid_flags", "environment", "busy"])
def test_pre_launch_failures_are_not_letter_rejections(monkeypatch, helper, failure):
    from vibe import api

    def fail(**kwargs):
        if failure == "old":
            raise AvaultVersionTooOldError("fixture", actual_version="0.1.20", minimum_version="0.1.21")
        raise AvaultVerificationError(_CANARY)

    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: pytest.fail("must not spawn"))
    if failure in ("old", "unverified"):
        monkeypatch.setattr(mail, "prepare_verified_avault_launch", fail)
    elif failure == "environment":
        monkeypatch.setenv("AVAULT_STORE", "file-passphrase")
    elif failure == "busy":
        for _ in range(4):
            assert mail._HELPERS.acquire(blocking=False)
    else:
        args = ["--store", "file-passphrase"] if failure == "passphrase" else ["--store", "file", "other"]
        monkeypatch.setattr(api, "_avault_store_args", lambda: args)
    try:
        assert _open(letter=None) == mail.MailOpenUnavailable()
        with pytest.raises(mail.MailCustodyError) as caught:
            _seal(_CANARY.encode())
        assert not caught.value.authorization_required and _CANARY not in str(caught.value)
    finally:
        if failure == "busy":
            for _ in range(4):
                mail._HELPERS.release()


@pytest.mark.parametrize("exit_code", [77, 70, 0])
def test_early_exit_during_large_write_reaps_and_preserves_authorization(monkeypatch, helper, exit_code):
    real_popen = subprocess.Popen
    children = []

    def start(command, **options):
        assert command[:4] == ["/verified/avault", "--store", "file", "mail"]
        assert options["stderr"] == subprocess.DEVNULL
        assert _CANARY not in repr((command, options["env"]))
        # Even a complete-looking rejection cannot be used after a broken write.
        reply = b'{"status":"rejected"}' if exit_code == 0 else b'{"status":'
        source = (
            "import os,sys; os.close(0); os.write(2,b'avault: mail operation failed\\n'); "
            f"os.write(1,{reply!r}); sys.exit({exit_code})"
        )
        child = real_popen([sys.executable, "-c", source], **options)
        children.append(child)
        return child

    monkeypatch.setattr(subprocess, "Popen", start)
    assert _open(letter={"letter_id": _ID, "sealed": "A" * 1_485_547}) == mail.MailOpenUnavailable(exit_code == 77)
    with pytest.raises(mail.MailCustodyError) as caught:
        _seal(_CANARY.encode() * 2000)
    assert caught.value.authorization_required is (exit_code == 77)
    assert _CANARY not in repr(caught.value)
    assert len(children) == 2 and all(p.returncode == exit_code and p.stdin.closed and p.stdout.closed for p in children)


def test_real_pipe_inclusive_limits_and_no_deadlock_on_opposite_full_pipes(tmp_path, monkeypatch):
    monkeypatch.setenv("AVAULT_STORE", "file")
    for case in _DATA["transport"]["caps"]:
        cap = case["bytes"]
        for size in case["cases"]:
            source = f"import sys; sys.stdout.buffer.write(b'x'*{size}); sys.stdout.flush(); sys.stdin.buffer.read()"
            command = [sys.executable, "-c", source]
            if size <= cap:
                assert mail._pipe(command, str(tmp_path), bytes(size), cap) == b"x" * size
            else:
                with pytest.raises(mail.MailCustodyError):
                    mail._pipe(command, str(tmp_path), b"x", cap)
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: pytest.fail("oversized input spawned avault"))
    with pytest.raises(mail.MailCustodyError):
        mail._pipe([], str(tmp_path), bytes(1_572_865), 1_572_864)


def test_timeout_kills_and_reaps_before_returning_unavailable(monkeypatch, helper):
    children = []
    real_popen = subprocess.Popen

    def start(_, **options):
        child = real_popen([sys.executable, "-c", "import time; time.sleep(10)"], **options)
        children.append(child)
        return child

    monkeypatch.setattr(subprocess, "Popen", start)
    monkeypatch.setattr(mail, "_HELPER_TIMEOUT", 0.2)
    assert _open(letter={**_LETTER, "sealed": "A" * 1_485_547}) == mail.MailOpenUnavailable()
    child, = children
    assert child.returncode not in (None, 0) and child.stdin.closed and child.stdout.closed
    if os.name != "nt":
        with pytest.raises(ChildProcessError):
            os.waitpid(child.pid, os.WNOHANG)
