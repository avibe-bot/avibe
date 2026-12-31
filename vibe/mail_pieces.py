"""One piece of a letter's file, sealed and opened by avault (mail contract, part F, 1 to 5; avault docs/DESIGN.md, "Binary piece pipes").

The bytes go through a pipe and never through a file. Nothing is decided here about who may send what to whom.
"""
from __future__ import annotations

import json
import threading
from dataclasses import dataclass
from hashlib import sha256
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from vibe.mail_custody import MailRecipient, MailSlot

AVAULT_MAIL_PIECES_MIN_VERSION = "0.1.22"
PIECE, LARGEST = 16 << 20, 2_000_000_000
_FRAME = 4 + 4096
_CAP = _FRAME + PIECE + 65_536 + 48  # Of either pipe, the head before the bytes included.
_AT_ONCE = threading.BoundedSemaphore(2)
_SECONDS = 30.0


def sealed_length(piece: int) -> int:
    """How long a piece of that length is where it waits. It follows from the piece alone, so it says nothing of who sent it."""
    return 48 + 65_536 * -(-(314 + piece) // 65_536)


@dataclass(frozen=True)
class Piece:
    """Which piece of which file of which letter. ``sha256`` is that of the whole file."""
    letter_id: str
    sha256: str
    place: int
    size: int

    def __post_init__(self) -> None:
        from vibe import mail_custody as custody

        custody.validate_letter_id(self.letter_id)
        custody.decode_field(self.sha256, 32)
        if type(self.size) is not int or not 0 <= self.size <= LARGEST or type(self.place) is not int or not 0 <= self.place < self.count:
            raise custody.MailCustodyError()

    @property
    def count(self) -> int:
        return max(1, -(-self.size // PIECE))

    @property
    def length(self) -> int:
        return min(PIECE, self.size - self.place * PIECE)

    @property
    def sealed(self) -> int:
        return sealed_length(self.length)

    def to_wire(self) -> dict[str, Any]:
        return dict(letter_id=self.letter_id, file_sha256=self.sha256, piece_index=self.place, piece_count=self.count, file_len=self.size)


def ready(configured_path: str | None) -> bool | None:
    """Whether the avault here can do this at all. Letters go on with an older one. None: nobody could look, which is no answer."""
    from core.avault_verification import AvaultVerificationError, AvaultVersionTooOldError, prepare_verified_avault_launch

    try:
        prepare_verified_avault_launch(configured_path=configured_path or "avault", min_version=AVAULT_MAIL_PIECES_MIN_VERSION)
    except AvaultVersionTooOldError:
        return False
    except (AvaultVerificationError, OSError, ValueError, RuntimeError):
        return None
    return True


def _ask(configured_path: str, operation: str, head: dict[str, Any], body: bytes) -> tuple[dict[str, Any], bytes]:
    from vibe import mail_custody as custody

    encoded = json.dumps(head, separators=(",", ":"), allow_nan=False).encode("ascii")
    if len(encoded) > 4096 or not _AT_ONCE.acquire(timeout=_SECONDS):
        raise custody.MailCustodyError()
    try:
        said = custody.run_helper(configured_path, operation, len(encoded).to_bytes(4, "big") + encoded + body, _CAP,
                                  minimum=AVAULT_MAIL_PIECES_MIN_VERSION, timeout=_SECONDS)
    finally:
        _AT_ONCE.release()
    size = int.from_bytes(said[:4], "big")
    if not 2 <= size <= 4096 or len(said) < 4 + size:
        raise custody.MailCustodyError()
    reply = custody.parse_document(said[4:4 + size])
    if not isinstance(reply, dict):
        raise custody.MailCustodyError()
    return reply, said[4 + size:]


#: The pair of avibe.bot's mail server, for the files of ordinary mail: its half to seal to, and the number of it. Written here, so avibe.bot cannot hand us
#: another one. None: there is none yet, and such files travel in the call with their mail.
GATEWAY: tuple[str, str] | None = (
    "7xEBoD-arkpL2-kZkBz3fr13A8IqJYj7prSOqigwThs",
    "NEwiGhQnBcy_Hufwr7t8etGmGjPChIUaSqy-UY4VfLA",
)


def seal(configured_path: str, *, slot: MailSlot, recipient: MailRecipient | None, piece: Piece, data: bytes) -> bytes:
    """For that receiver alone; for our mail server where there is none. A piece sealed twice is two different things."""
    from vibe.mail_custody import MailCustodyError

    if len(data) != piece.length or (slot.instance_id == recipient.instance_id if recipient else not GATEWAY):
        raise MailCustodyError()
    to = dict(kind=3, recipient=recipient.to_wire()) if recipient else dict(kind=4, gateway=dict(seal_key=GATEWAY[0], key_id=GATEWAY[1]))
    reply, sealed = _ask(configured_path, "seal-piece", dict(slot=slot.to_wire(), **to, **piece.to_wire()), data)
    if reply != {"status": "sealed"} or len(sealed) != piece.sealed:
        raise MailCustodyError()
    return sealed


def open_piece(configured_path: str, *, slot: MailSlot, sender: MailRecipient, piece: Piece, sealed: bytes) -> bytes | None:
    """The bytes, if this is that piece and comes from the very pair that signed the letter. None: it is not, whoever asks again.
    ``MailCustodyError``: nobody knows, a Keychain that asks for one."""
    from vibe import mail_custody as custody

    if len(sealed) != piece.sealed:
        return None
    reply, data = _ask(configured_path, "open-piece", dict(slot=slot.to_wire(), piece=piece.to_wire()), sealed)
    if reply == {"status": "rejected"} and not data:
        return None
    if (reply.keys() != {"status", "kind", "sender_id", "sender_seal_key", "sender_sign_key", "sender_key_id"} or reply["status"] != "opened"
            or type(reply["kind"]) is not int or reply["kind"] != 3 or len(data) != piece.length):
        raise custody.MailCustodyError()
    if (reply["sender_id"], reply["sender_seal_key"], reply["sender_sign_key"], reply["sender_key_id"]) != (
            sender.instance_id, sender.seal_key, sender.sign_key, sender.key_id):
        return None
    # Of a file in one piece the sum is known already. Of a longer one only the whole of it can be compared.
    return data if piece.count > 1 or custody.encode_field(sha256(data).digest()) == piece.sha256 else None
