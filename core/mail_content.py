"""The bounded, signed content of an instance letter, not a transport envelope."""

from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass, fields, replace
from datetime import datetime

from core.mail import MAX_BODY_BYTES, MAX_HOPS, MAX_SUBJECT_CHARS, _LABEL
from core.mail_html import clean
from core.mail_names import check_name

_HEADER_BYTES = 16_380
_CONTENT_TYPE = "text/plain; charset=utf-8"
_UTC = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}[Tt][0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]+)?(?:[Zz]|\+00:00)")
_ID = re.compile(r"[ -~]{1,255}")
_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}")
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029\ud800-\udfff]")


def _uuid(value: object) -> bool:
    return isinstance(value, str) and _UUID.fullmatch(value) is not None


@dataclass(frozen=True)
class Content:
    from_name: str
    to_name: str
    subject: str
    date: str
    hops: int
    message_id: str
    in_reply_to: str | None
    thread_id: str | None
    body: str
    from_avibe: str
    request: str
    receipt: str | None
    type: str = "letter"
    letter: str | None = None
    head: None = None  # No signed list yet. Never advance a clock from an unverified claim.

    def __post_init__(self) -> None:
        check_name(self.from_name)
        check_name(self.to_name)
        if not isinstance(self.from_avibe, str) or not _LABEL.fullmatch(self.from_avibe):
            raise ValueError
        if self.head is not None or not _uuid(self.request) or self.type not in ("letter", "request", "receipt", "stranger", "roster", "not_mine"):
            raise ValueError
        if not isinstance(self.subject, str) or len(self.subject) > MAX_SUBJECT_CHARS or _CONTROL.search(self.subject):
            raise ValueError
        if type(self.hops) is not int or not 0 <= self.hops <= MAX_HOPS:
            raise ValueError
        if not isinstance(self.date, str) or not _UTC.fullmatch(self.date):
            raise ValueError
        datetime.fromisoformat(self.date[:19])
        if self.message_id is None:
            raise ValueError
        for value in (self.message_id, self.in_reply_to, self.thread_id):
            if value is not None and (not isinstance(value, str) or not _ID.fullmatch(value)):
                raise ValueError
        if not isinstance(self.body, str) or len(self.body.encode("utf-8")) > MAX_BODY_BYTES:
            raise ValueError
        if self.type not in ("letter", "stranger") and (self.hops or self.in_reply_to is not None or self.thread_id is not None):
            raise ValueError
        if self.type == "receipt":
            if not _uuid(self.letter) or self.body or self.subject:
                raise ValueError
        elif self.letter is not None:
            raise ValueError
        if self.type == "stranger":  # Nothing comes back for it, so there is nothing to prove.
            if self.receipt is not None or not self.body.strip():
                raise ValueError
        elif self.type in ("roster", "not_mine"):  # Between his own Avibes, for the machine alone.
            if self.receipt is not None or self.subject or not self.body:
                raise ValueError
        elif self.type == "request":
            if self.receipt is not None or len(self.subject) > 64 or len(self.body) > 100 or _CONTROL.search(self.body):
                raise ValueError
        else:
            from vibe.mail_custody import MailCustodyError, decode_field

            try:
                decode_field(self.receipt, 32)
            except MailCustodyError:
                raise ValueError from None


def build_content(letter: Content) -> bytes:
    header = asdict(letter)
    body = header.pop("body").encode("utf-8")
    header["from"] = header.pop("from_name")
    header["to"] = header.pop("to_name")
    header.update(v=2, content_type=_CONTENT_TYPE, headers={})
    data = json.dumps(header, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if len(data) > _HEADER_BYTES:
        raise ValueError
    return len(data).to_bytes(4, "big") + data + body


def _unique(pairs: list[tuple[str, object]]) -> dict:
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError
    return obj


_FIELDS = {field.name for field in fields(Content)} - {"body", "from_name", "to_name"} | {
    "v", "content_type", "headers", "from", "to",
}


def parse_content(data: bytes, *, letter_id: str) -> Content:
    if not 4 <= len(data) <= 4 + _HEADER_BYTES + MAX_BODY_BYTES:
        raise ValueError
    size = int.from_bytes(data[:4], "big")
    if size > _HEADER_BYTES or not 0 <= len(data) - 4 - size <= MAX_BODY_BYTES:
        raise ValueError
    header = json.loads(data[4:4 + size].decode("utf-8"), object_pairs_hook=_unique)
    if not isinstance(header, dict) or header.keys() != _FIELDS:
        raise ValueError
    version = header.pop("v")
    if type(version) is not int or version != 2 or header.pop("content_type") != _CONTENT_TYPE or header.pop("headers") != {}:
        raise ValueError
    if header["type"] in ("request", "stranger", "roster", "not_mine") and header["request"] != letter_id:
        raise ValueError
    letter = Content(from_name=header.pop("from"), to_name=header.pop("to"), **header, body=data[4 + size:].decode("utf-8"))
    if letter.type not in ("letter", "request", "stranger"):
        return letter  # No words in it.
    # Its user cannot see such signs, so the partner does not read them either.
    seen = replace(letter, subject=clean(letter.subject), body=clean(letter.body))
    if letter.type == "letter" and letter.body and not seen.body:
        raise ValueError  # Of nothing else: that is no letter, and an empty one would be a confirmation.
    return seen
