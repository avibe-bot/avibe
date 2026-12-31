"""One piece of a file through avault: what is asked, and what counts as an answer. The vectors are avault's own (tests/vectors/mail_piece_v1.json, byte for byte)."""
import json
from base64 import urlsafe_b64decode
from hashlib import sha256
from pathlib import Path

import pytest

from vibe import mail_custody as custody, mail_pieces
from vibe.mail_custody import MailCustodyError, MailRecipient, MailSlot
from vibe.mail_pieces import PIECE, Piece

DATA = json.loads((Path(__file__).parent / "fixtures/avault/mail_piece_v1.json").read_text())
PEERS = [case for case in DATA["pieces"] if case["kind"] == 3]
ME, TO = DATA["sender"], DATA["recipient"]


def _pair(of, number=None):
    return MailRecipient(number or of["instance_id"], of["X"], of["A"], of["K"])


def _slot(of):
    return MailSlot("https://avibe.bot", of["instance_id"], of["X"], of["A"], of["K"], custody.encode_field(bytes(93)))


def _of(case):
    said = case["piece"]
    return Piece(said["letter_id"], said["file_sha256"], said["piece_index"], said["file_len"])


def _bytes(piece):
    return bytes((piece.place * PIECE + n) % 256 for n in range(piece.length)) if piece.length < 100_000 else (bytes(range(256)) * (piece.length // 256 + 1))[:piece.length]


def _framed(head, body=b""):
    raw = json.dumps(head).encode()
    return len(raw).to_bytes(4, "big") + raw + body


@pytest.fixture
def avault(monkeypatch):
    """What is asked goes into `asked`; the answer is the next of `says`."""
    asked, says = [], []

    def run(path, operation, payload, cap, *, minimum, timeout):
        size = int.from_bytes(payload[:4], "big")
        assert path == "configured" and minimum == "0.1.22" and timeout == 30 and len(payload) <= cap and size <= 4096
        asked.append((operation, json.loads(payload[4:4 + size]), payload[4 + size:]))
        return says.pop(0)

    monkeypatch.setattr(custody, "run_helper", run)
    return asked, says


def _opened(sender, body, **change):
    return _framed(dict(dict(status="opened", kind=3, sender_id=sender.instance_id, sender_seal_key=sender.seal_key, sender_sign_key=sender.sign_key, sender_key_id=sender.key_id), **change), body)


@pytest.mark.parametrize("case", PEERS, ids=lambda case: case["name"])
def test_each_piece_of_avaults_own_table_is_asked_for_as_it_stands_there(avault, case):
    asked, says = avault
    piece, data = _of(case), _bytes(_of(case))
    assert piece.to_wire() == case["piece"] and piece.length == case["piece_len"] and piece.sealed == case["sealed_bytes"]
    assert custody.encode_field(sha256(data).digest()) == case["piece_sha256"]
    says += [_framed({"status": "sealed"}, bytes(piece.sealed)), _opened(_pair(ME, case["sender_id"]), data)]
    assert mail_pieces.seal("configured", slot=_slot(ME), recipient=_pair(TO), piece=piece, data=data) == bytes(piece.sealed)
    assert mail_pieces.open_piece("configured", slot=_slot(TO), sender=_pair(ME, case["sender_id"]), piece=piece, sealed=bytes(piece.sealed)) == data
    assert asked[0] == ("seal-piece", dict(slot=_slot(ME).to_wire(), kind=3, recipient=_pair(TO).to_wire(), **case["piece"]), data)
    assert asked[1] == ("open-piece", dict(slot=_slot(TO).to_wire(), piece=case["piece"]), bytes(piece.sealed))


SMALL = Piece(PEERS[0]["piece"]["letter_id"], custody.encode_field(sha256(b"hello").digest()), 0, 5)


def _open(piece=SMALL, sealed=None):
    return mail_pieces.open_piece("configured", slot=_slot(TO), sender=_pair(ME), piece=piece, sealed=bytes(piece.sealed) if sealed is None else sealed)


def test_a_piece_counts_only_from_the_pair_that_signed_the_letter(avault):
    says = avault[1]
    other = urlsafe_b64decode(ME["X"] + "=")[::-1]
    for change in (dict(sender_id="Somebody_1"), dict(sender_seal_key=custody.encode_field(other)), dict(sender_sign_key=TO["A"]), dict(sender_key_id=TO["K"])):
        says.append(_opened(_pair(ME), b"hello", **change))
        assert _open() is None
    says += [_framed({"status": "rejected"}), _opened(_pair(ME), b"hallo")]
    assert _open() is None and _open() is None  # Refused, and other bytes than the letter names.
    assert _open(sealed=b"short") is None and len(avault[0]) == 6


@pytest.mark.parametrize("answer", [b"", b"\0\0\0\2{}", _framed({"status": "rejected"}, b"x"), _framed({"status": "opened"}, b"hello"), _opened(_pair(ME), b"hell"), _opened(_pair(ME), b"hello", kind=2),
                                    _opened(_pair(ME), b"hello", kind=True), _opened(_pair(ME), b"hello", more=1), (5000).to_bytes(4, "big") + b"{}", b"\0\0\0\7[1,2,3]", b'\0\0\0\x19{"status":1,"status":"re"}'])
def test_what_is_no_answer_decides_nothing(avault, answer):
    avault[1].extend([answer, answer])
    with pytest.raises(MailCustodyError):
        _open()
    with pytest.raises(MailCustodyError):
        mail_pieces.seal("configured", slot=_slot(ME), recipient=_pair(TO), piece=SMALL, data=b"hello")


def test_the_files_of_an_ordinary_mail_are_sealed_for_the_mail_server_whose_key_stands_in_the_code(avault, monkeypatch):
    asked, says = avault
    says.append(_framed({"status": "sealed"}, bytes(SMALL.sealed)))
    assert mail_pieces.seal("configured", slot=_slot(ME), recipient=None, piece=SMALL, data=b"hello") == bytes(SMALL.sealed)
    seal_key, key_id = mail_pieces.GATEWAY
    assert asked == [("seal-piece", dict(slot=_slot(ME).to_wire(), kind=4, gateway=dict(seal_key=seal_key, key_id=key_id), **SMALL.to_wire()), b"hello")]
    assert custody.encode_field(sha256(b"avibe-mail:gateway-seal-key:v1\0" + custody.decode_field(seal_key, 32)).digest()) == key_id  # As avault asks it.
    monkeypatch.setattr(mail_pieces, "GATEWAY", None)
    with pytest.raises(MailCustodyError):
        mail_pieces.seal("configured", slot=_slot(ME), recipient=None, piece=SMALL, data=b"hello")


def test_nothing_is_asked_with_the_wrong_bytes_or_for_himself(avault):
    for data, to in ((b"hell", _pair(TO)), (b"hello", _pair(ME))):
        with pytest.raises(MailCustodyError):
            mail_pieces.seal("configured", slot=_slot(ME), recipient=to, piece=SMALL, data=data)
    assert avault[0] == []


@pytest.mark.parametrize("place, size", [(1, 5), (-1, 5), (0, -1), (0, 2_000_000_001), (True, 5), (0, True), (1, PIECE), (120, 2_000_000_000)])
def test_a_piece_that_cannot_be_is_none(place, size):
    with pytest.raises(MailCustodyError):
        Piece(SMALL.letter_id, SMALL.sha256, place, size)


def test_the_last_piece_is_the_rest():
    last = Piece(SMALL.letter_id, SMALL.sha256, 119, 2_000_000_000)
    assert (last.count, last.length, Piece(SMALL.letter_id, SMALL.sha256, 1, PIECE + 1).length, Piece(SMALL.letter_id, SMALL.sha256, 0, 0).length) == (120, 2_000_000_000 - 119 * PIECE, 1, 0)
