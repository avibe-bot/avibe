"""What avibe.bot and the store do with the files of letters, for tests in one process. The rules are those of avibe-backend's lib/mail/files; what is not
in them is refused here too. The store keeps what was put, so a test sees which bytes lie there and how often each was sent."""
import re
from hashlib import sha256
from uuid import uuid4

from core import mail_goes_up, mail_store
from core.mail_store import Answer, Said
from vibe import mail_identity as identity
from vibe.mail_pieces import PIECE

FULL = 16_842_800
_HOST = "0123456789abcdef0123456789abcdef.r2.cloudflarestorage.com"


def pieces(length):
    """How long each piece of a file is that lies there with so many bytes, or None: no file has that length."""
    count, rest = divmod(length, FULL)
    if rest and (rest % 65_536 != 48 or rest < 65_584):
        return None
    return [FULL] * count + ([rest] if rest else [])


class Files:
    def __init__(self, homes, monkeypatch):
        self.homes, self.relay = homes, homes.relay
        self.rows, self.lies, self.puts, self.sealed = {}, {}, [], []
        self.can = {"One", "Two"}
        self.says = []  # The store's next answers: an Answer instead of taking it, or ("lost", …): it took it, and nobody hears so.
        self.no = {}  # avibe.bot's next word to a call: {"begin": (409, {...})}. Once.
        self.asked = []
        self.relay.files = self
        monkeypatch.setattr(mail_goes_up, "OPEN", True)
        monkeypatch.setattr(mail_store, "put", self._put)
        monkeypatch.setattr(identity, "seal_piece", self._seal)

    # avault

    def _seal(self, snapshot, *, recipient, piece, data, config):
        assert snapshot.current and len(data) == piece.length and recipient.instance_id != snapshot.current.instance_id
        self.sealed.append((piece.letter_id, piece.sha256, piece.place, recipient.key_id))
        head = f"{recipient.key_id} {piece.sha256} {piece.place} {sha256(data).hexdigest()} ".encode()
        return head + b"\0" * (piece.sealed - len(head))

    # The store

    def _put(self, address, sealed, stop):
        said = self._answer(address, sealed)
        return Said(said, "" if said == Answer.ASK else f"a stand-in says {said.value}")

    def _answer(self, address, sealed):
        assert mail_store._ADDRESS.fullmatch(address)
        key, length = re.fullmatch(rf"https://{re.escape(_HOST)}/files/(\S+)\?length=(\d+)", address).groups()
        self.puts.append(key)
        said = self.says.pop(0) if self.says else None
        if callable(said):
            said = said()
        if isinstance(said, Answer):
            return said
        if len(sealed) != int(length):
            return Answer.NOT_NOW
        self.lies.setdefault(key, sealed)
        return Answer.UNKNOWN if said else Answer.ASK

    # avibe.bot

    def call(self, name, action, body):
        self.asked.append(action)
        if action in self.no:
            return self.no.pop(action)
        assert body.pop("key_id") == self.relay.keys[name].key_id
        return getattr(self, action)(name, **body)

    def takes(self, name):
        return name in self.can

    def begin(self, name, to, letter_id, files):
        assert to.keys() == {"instance_id", "key_id"} and 0 < len(files) <= 100 and all(pieces(each) for each in files)
        peer = to["instance_id"]
        if not self.relay.live(peer):
            return 404, {"error": "no_mailbox"}
        if not self.takes(peer):
            return 409, {"error": "takes_no_files"}
        if self.relay.keys[peer].key_id != to["key_id"]:
            return 409, {"error": "key_changed"}
        row = self.rows.get((name, letter_id))
        if row and row["sent"]:
            return 409, {"error": "state_changed"}
        if row and row["to"] != peer or row and row["key"] == to["key_id"] and [length for _, length in row["files"]] != files:
            return 409, {"error": "other_files"}
        if not row or row["key"] != to["key_id"]:
            self.rows[name, letter_id] = row = dict(to=peer, key=to["key_id"], files=[(uuid4().hex, length) for length in files], whole=False, sent=False)
        return 200, {"places": [place for place, _ in row["files"]]}

    def _of(self, name, place):
        return next(((row, length) for (who, _), row in self.rows.items() if who == name for each, length in row["files"] if each == place), (None, 0))

    def put(self, name, place, pieces):
        row, length = self._of(name, place)
        if not row:
            return 404, {"error": "gone"}
        if row["whole"]:
            return 409, {"error": "state_changed"}
        lengths = globals()["pieces"](length)
        assert 0 < len(pieces) <= 4 and all(0 <= n < len(lengths) for n in pieces)
        return 200, {"pieces": [dict(piece=n, there=True) if f"{place}/{n}" in self.lies else
                                dict(piece=n, url=f"https://{_HOST}/files/{place}/{n}?length={lengths[n]}") for n in pieces]}

    def whole(self, name, letter_id):
        row = self.rows.get((name, letter_id))
        if not row:
            return 404, {"error": "gone"}
        if row["sent"]:
            return 409, {"error": "state_changed"}
        missing = [[n, piece] for n, (place, length) in enumerate(row["files"]) for piece in range(len(pieces(length))) if f"{place}/{piece}" not in self.lies]
        if missing:
            return 409, {"error": "files_missing", "missing": missing}
        row["whole"] = True
        return 200, {"whole": True}

    def drop(self, name, letter_id):
        row = self.rows.get((name, letter_id))
        if row and not row["sent"]:
            del self.rows[name, letter_id]
            for place, _ in row["files"]:
                for key in [key for key in self.lies if key.startswith(place)]:
                    del self.lies[key]
        return 200, {"dropped": True}

    def sends(self, name, body):
        """Why SEND does not take a letter whose files are not whole, or are for another key."""
        row = self.rows.get((name, body["letter_id"]))
        if row and (not row["whole"] or row["key"] != body["recipient_key_id"]):
            return 409, {"error": "files_missing"}
        if row:
            row["sent"] = True

    def read(self, name, letter_id):
        """What lies there for each file: the key it is sealed to, the file, and the sum of the piece."""
        row = self.rows[name, letter_id]
        return [[tuple(self.lies[f"{place}/{n}"].split(b" ")[:4]) for n in range(len(pieces(length)))] for place, length in row["files"]]


assert PIECE + 314 <= FULL
