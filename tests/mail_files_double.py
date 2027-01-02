"""What avibe.bot and the store do with the files of letters, for tests in one process. The rules are those of avibe-backend's lib/mail/files; what is not
in them is refused here too. The store keeps what was put, so a test sees which bytes lie there and how often each was sent."""
import re
from datetime import timedelta
from hashlib import sha256
from uuid import uuid4

from core import mail_enclosed, mail_goes_up, mail_store
from core.mail_store import Answer, Said
from vibe import mail_custody as custody, mail_identity as identity
from vibe import mail_pieces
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
        self.rows, self.lies, self.puts, self.sealed, self.held = {}, {}, [], [], {}
        self.can = {"One", "Two"}
        self.says = []  # The store's next answers: an Answer instead of taking it, or ("lost", …): it took it, and nobody hears so.
        self.no = {}  # avibe.bot's next word to a call: {"begin": (409, {...})}. Once.
        self.asked = []
        self.relay.files = self
        monkeypatch.setattr(mail_goes_up, "OPEN", True)
        monkeypatch.setattr(mail_goes_up, "_looked", {})
        self.ready = True  # Whether the avault of both can seal a file. None: nobody could look.
        monkeypatch.setattr("vibe.mail_pieces.ready", lambda path: self.ready)
        monkeypatch.setattr(mail_store, "put", self._put)
        monkeypatch.setattr(identity, "seal_piece", self._seal)
        monkeypatch.setattr(mail_store, "get", self._get)
        monkeypatch.setattr(identity, "open_piece", self._open)
        self.patience, self.gets, self.gives, self.over = [], [], [], False  # Gives: the store's next answers to who fetches. Over: seven days are past.

    # avault

    def _seal(self, snapshot, *, recipient, piece, data, config):
        assert snapshot.current and len(data) == piece.length and (recipient is None or recipient.instance_id != snapshot.current.instance_id)
        key_id = recipient.key_id if recipient else mail_pieces.GATEWAY[1]
        self.sealed.append((piece.letter_id, piece.sha256, piece.place, key_id))
        head = f"{key_id} {piece.sha256} {piece.place} {sha256(data).hexdigest()} ".encode()
        self.held[sha256(data).hexdigest().encode()] = data
        return head + b"\0" * (piece.sealed - len(head))

    def _open(self, snapshot, *, sender, piece, sealed, config):
        """By what the real one compares: the receiver's key, the file, the place and the sender's pair."""
        if self.ready is None:
            raise custody.MailCustodyError(authorization_required=True)
        head = sealed.split(b" ", 4)
        signed = self.relay.keys[sender.instance_id]
        right = [snapshot.current.key_id, piece.sha256, str(piece.place)] == [each.decode() for each in head[:3]] and len(sealed) == piece.sealed
        return self.held[bytes(head[3])] if right and (sender.seal_key, sender.sign_key, sender.key_id) == signed.keys() else None

    # The store

    def _get(self, address, length, stop, moving, patience=None):
        self.patience.append(patience)
        key = re.fullmatch(rf"https://{re.escape(_HOST)}/files/(\S+)\?get", address).group(1)
        self.gets.append(key)
        said = self.gives.pop(0) if self.gives else None
        if isinstance(said, Answer):
            return Said(said, f"a stand-in says {said.value}")
        data = said or self.lies.get(key)
        return data if data is not None and len(data) == length else Said(Answer.UNKNOWN, "the store says 404")

    def _put(self, address, sealed, stop, moving):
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
        assert to.keys() in ({"instance_id", "key_id"}, {"gateway"}) and 0 < len(files) <= 100 and all(pieces(each) for each in files)
        peer = to.get("instance_id")
        if not peer:  # An ordinary mail. Only its sender is ours.
            if not self.relay.lays or to["gateway"] != mail_pieces.GATEWAY[1]:
                return 409, {"error": "takes_no_files"}
            to = dict(key_id=to["gateway"])
        elif not self.relay.live(peer):
            return 404, {"error": "no_mailbox"}
        if peer and not self.takes(peer):
            return 409, {"error": "takes_no_files"}
        if peer and self.relay.keys[peer].key_id != to["key_id"]:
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

    def opened(self, name, letter_id, files):
        """What our mail server finds for a mail whose files it is told by their sums: each whole, from the pair that sends. None: not all of it lies there."""
        row = self.rows.get((name, letter_id))
        if not row or not row["whole"] or row["to"] or len(files) != len(row["files"]):
            return None
        found = []
        for file, (place, length) in zip(files, row["files"]):
            heads = [self.lies[f"{place}/{n}"].split(b" ", 4) for n in range(len(pieces(length)))]
            assert [head[:3] for head in heads] == [[mail_pieces.GATEWAY[1].encode(), file["sha256"].encode(), str(n).encode()] for n in range(len(heads))]
            data = b"".join(self.held[bytes(head[3])] for head in heads)
            assert len(data) == file["size"] and mail_enclosed.sum43(sha256(data).digest()) == file["sha256"]
            found.append(data)
        self.drop(name, letter_id)
        return found

    def _got(self, name, sender, letter_id, file):
        row = self.rows.get((sender, letter_id))
        there = row and row["to"] == name and row["sent"] and row["key"] == self.relay.keys[name].key_id and not self.over and file not in row.setdefault("done", set())
        return row if there else None

    def get(self, name, letter_id, file, pieces, **more):
        row = self._got(name, more.pop("from"), letter_id, file)
        assert not more and 0 < len(pieces) <= 4
        if not row:
            return 404, {"error": "gone"}
        return 200, {"pieces": [dict(piece=n, url=f"https://{_HOST}/files/{row['files'][file][0]}/{n}?get") for n in pieces]}

    def done(self, name, letter_id, file, **more):
        if row := self._got(name, more.pop("from"), letter_id, file):
            row["done"].add(file)
            for key in [key for key in self.lies if key.startswith(row["files"][file][0])]:
                del self.lies[key]
        return 200, {"done": True}

    def sends(self, name, body):
        """Why SEND does not take a letter whose files are not whole, or are for another key."""
        row = self.rows.get((name, body["letter_id"]))
        if row and (not row["whole"] or row["key"] != body["recipient_key_id"]):
            return 409, {"error": "files_missing"}
        if row:
            row["sent"] = True

    def unfetched(self, name, kept):
        """What NOTES says to the sender once the seven days are over, until it says that it has it."""
        found = []
        for (who, letter_id), row in self.rows.items():
            left = [n for n in range(len(row["files"])) if n not in row.get("done", ())]
            if who == name and row["sent"] and self.over and left:
                row["told"] = row.get("told") or row.setdefault("id", str(uuid4())) in kept
                found += [] if row["told"] else [dict(id=row["id"], letter_id=letter_id, files=left)]
        return found[:16]

    def beside(self, name, letter):
        """What PULL says to who bears the word: only of a letter that has gone, for the pair it was sealed to."""
        row = next((row for (_, number), row in self.rows.items() if number == letter["letter_id"] and row["to"] == name and row["sent"]), None)
        if not row or self.relay.word != "files" or row["key"] != letter["key_id"]:
            return letter
        until = (self.relay.now + timedelta(days=7)).strftime("%Y-%m-%dT%H:%M:%SZ")
        return dict(letter, files=dict(lengths=[length for _, length in row["files"]], until=until))

    def read(self, name, letter_id):
        """What lies there for each file: the key it is sealed to, the file, and the sum of the piece."""
        row = self.rows[name, letter_id]
        return [[tuple(self.lies[f"{place}/{n}"].split(b" ")[:4]) for n in range(len(pieces(length)))] for place, length in row["files"]]


assert PIECE + 314 <= FULL
