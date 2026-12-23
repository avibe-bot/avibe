"""The bounded, signed content of an instance letter, not a transport envelope."""

from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass, fields
from datetime import datetime

from core.bots import is_valid_handle
from core.mail import MAX_BODY_BYTES, MAX_HOPS, MAX_SUBJECT_CHARS

_HEADER_BYTES = 16_380
_CONTENT_TYPE = "text/plain; charset=utf-8"
_UTC = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}[Tt][0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]+)?(?:[Zz]|\+00:00)")
_ID = re.compile(r"[ -~]{1,255}")


@dataclass(frozen=True)
class Content:
    from_bot: str
    to_bot: str
    subject: str
    date: str
    hops: int
    message_id: str
    in_reply_to: str | None
    thread_id: str | None
    body: str

    def __post_init__(self) -> None:
        if not is_valid_handle(self.from_bot) or not is_valid_handle(self.to_bot):
            raise ValueError
        if not isinstance(self.subject, str) or len(self.subject) > MAX_SUBJECT_CHARS or re.search(
            r"[\x00-\x1f\x7f-\x9f\u2028\u2029\ud800-\udfff]", self.subject,
        ):
            raise ValueError
        if type(self.hops) is not int or not 0 <= self.hops <= MAX_HOPS:
            raise ValueError
        if not isinstance(self.date, str) or not _UTC.fullmatch(self.date):
            raise ValueError
        datetime.fromisoformat(self.date[:19])  # Check calendar and clock, not just the spelling.
        if self.message_id is None:
            raise ValueError
        for value in (self.message_id, self.in_reply_to, self.thread_id):
            if value is not None and (not isinstance(value, str) or not _ID.fullmatch(value)):
                raise ValueError
        if len(self.body.encode("utf-8")) > MAX_BODY_BYTES:
            raise ValueError


def build_content(letter: Content) -> bytes:
    header = asdict(letter)
    body = header.pop("body").encode("utf-8")
    header.update(v=1, content_type=_CONTENT_TYPE, headers={})
    data = json.dumps(header, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if len(data) > _HEADER_BYTES:
        raise ValueError
    return len(data).to_bytes(4, "big") + data + body


def _unique(pairs: list[tuple[str, object]]) -> dict:
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError
    return obj


_FIELDS = {field.name for field in fields(Content)} - {"body"} | {"v", "content_type", "headers"}


def parse_content(data: bytes) -> Content:
    if not 4 <= len(data) <= 4 + _HEADER_BYTES + MAX_BODY_BYTES:
        raise ValueError
    size = int.from_bytes(data[:4], "big")
    if size > _HEADER_BYTES or not 0 <= len(data) - 4 - size <= MAX_BODY_BYTES:
        raise ValueError
    header = json.loads(data[4:4 + size].decode("utf-8"), object_pairs_hook=_unique)
    if not isinstance(header, dict) or header.keys() != _FIELDS:
        raise ValueError
    version = header.pop("v")
    if type(version) is not int or version != 1 or header.pop("content_type") != _CONTENT_TYPE or header.pop("headers") != {}:
        raise ValueError
    return Content(**header, body=data[4 + size:].decode("utf-8"))
