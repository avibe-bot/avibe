"""Diagnose only a refused wire request; remember original snapshot bytes, not their fitted encoding."""

from __future__ import annotations

import base64
import hashlib
import io
import json
import logging
import re
from dataclasses import dataclass, field
from typing import Callable

from PIL import Image

from core.agent_core.ai.image_limits import MAX_DECODE_PIXELS, LoadedImage, fit_image
from core.agent_core.messages import ImageBlock

_IMAGE_ERROR = re.compile(
    r"\b(?:(?:could not|unable to|failed to) (?:process|decode) (?:the |input )?image|"
    r"invalid image(?: data| format| file| bytes|(?=[.:,;!]|$))|unsupported image (?:format|type)|"
    r"image data you provided does not represent a valid image|image (?:is )?(?:not valid|too large)|"
    r"image (?:size |dimensions? )?exceeds?|image does not match the provided media type|"
    r"too many images|maximum (?:of |number of )?\d+ images|"
    r"invalid_image(?:_format|_data)?|image_too_large|image_parse_error|unsupported_image_format)\b", re.I,
)
_PATH = re.compile(r"(?:messages|contents|input)\.\d+(?:\.(?:content|parts|output)\.\d+|\.functionResponse)*")
_LIMIT = re.compile(r"(?:exceeds?|limit|max(?:imum)?|larger than)\D{0,48}(\d{1,12})\s*(MB|KB|bytes|px|pixels)", re.I)


def unreadable(block: ImageBlock) -> LoadedImage:
    name = "".join(c if c.isprintable() else " " for c in (block.name or "")[:120]).strip()
    return LoadedImage(None, block.mime_type, f"[a picture that could not be read{': ' + name if name else ''}]")


def _suspect(data: str, mime: str, limit: re.Match | None) -> bool:
    try:
        raw = base64.b64decode(data, validate=True)
        with Image.open(io.BytesIO(raw)) as image:
            if limit:
                n, unit = int(limit[1]), limit[2].lower()
                scale = {"mb": 1048576, "kb": 1024, "bytes": 1}.get(unit)
                if (len(raw) > n * scale if scale else max(image.size) > n):
                    return True
            if Image.MIME.get(image.format) not in (None, mime) or image.width * image.height > MAX_DECODE_PIXELS:
                return True
            image.load()  # open alone accepts truncated pixel data
    except (OSError, ValueError, SyntaxError, EOFError, Image.DecompressionBombError):
        return True
    return False


def _pictures(message: dict, path: str = ""):
    """Walk message parts only: neither tool arguments nor plain text are pictures."""
    kind = message.get("type")
    if kind == "image":
        yield path, message["source"]["data"]
    elif kind in ("image_url", "input_image"):
        url = message["image_url"]
        yield path, (url if isinstance(url, str) else url["url"]).partition(";base64,")[2]
    elif "functionResponse" in message:
        yield from _pictures(message["functionResponse"], path + ".functionResponse")
    elif "inlineData" in message:
        yield path, message["inlineData"]["data"]
    else:
        for key in (("content", "parts", "output") if path else ("messages", "contents", "input")):
            items = message.get(key)
            if isinstance(items, list):
                for i, item in enumerate(items):
                    if isinstance(item, dict):
                        yield from _pictures(item, f"{path}.{key}.{i}".lstrip("."))


@dataclass
class ImageTrial:
    omitted: set[str]
    sent: dict[bytes, set[tuple[str, str]]] = field(default_factory=dict)
    recent: set[str] = field(default_factory=set)
    skipped: set[str] = field(default_factory=set)
    records: Callable | None = None

    def remember(self, identity: str, add: set[str] | None = None) -> set[str]:
        try:
            return self.records(identity, add) if self.records else set()
        except Exception:
            logging.getLogger(__name__).warning("Image refusal cache unavailable")
            return set()  # optional evidence must not lose a request or an answer

    def fit(self, block, raw, mime, deadline, known, recent):
        digest = hashlib.sha256(raw).hexdigest()
        if digest in self.omitted or digest in known:
            if digest in self.omitted:
                self.skipped.add(digest)
            return unreadable(block)
        image = fit_image(raw, mime, deadline)
        if image.data is not None:
            key = hashlib.sha256(image.data.encode()).digest()
            self.sent.setdefault(key, set()).add((digest, image.mime_type))
            if recent:
                self.recent.add(digest)
        return image

    def refused(self, detail: str, error: dict, wire: bytes) -> frozenset[str]:
        code = error.get("code")
        if not (_IMAGE_ERROR.search(detail) or isinstance(code, str) and _IMAGE_ERROR.fullmatch(code)):
            return frozenset()
        # A delta may carry none of the pictures prepared for the full history.
        location = _PATH.search(f"{error.get('param')} {detail}".replace("[", ".").replace("]", ""))
        images, named = {}, set()
        for path, data in _pictures(json.loads(wire)):
            for digest, mime in self.sent.get(hashlib.sha256(data.encode()).digest(), ()):
                images[digest] = data, mime
                if location and (path + ".").startswith(location[0] + "."):
                    named.add(digest)
        if not self.omitted:
            if len(named) == 1:
                return frozenset(named)
            limit = _LIMIT.search(detail)
            if bad := {key for key, (data, mime) in images.items() if _suspect(data, mime, limit)}:
                return frozenset(bad)
        return frozenset(self.recent.intersection(images) or images)
