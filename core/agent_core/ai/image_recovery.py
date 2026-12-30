"""Diagnose only a refused wire request. A rejected optimization is not a rejected snapshot."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import json
import logging
import re
from dataclasses import dataclass, field
from typing import Callable

from PIL import Image

from core.agent_core.ai.body_budget import BodyBudget
from core.agent_core.ai.image_limits import MAX_DECODE_PIXELS, LoadedImage, fit_image
from core.agent_core.messages import ImageBlock
from core.media_types import registered_image_formats

_IMAGE_ERROR = re.compile(
    r"\b(?:input_image image_url could not parse image|(?:could not|unable to|failed to) (?:process|decode) (?:the |input )?image|"
    r"invalid image(?: data| format| file| bytes|(?=[.:,;!]|$))|unsupported image (?:format|type)|"
    r"image data you provided does not represent a valid image|image (?:is )?(?:not valid|too large)|"
    r"image (?:size |dimensions? )?exceeds?|image does not match the provided media type|"
    r"image was specified using the image/[\w.+-]+ media type, but the image appears to be|"
    r"image cannot be empty|you uploaded an unsupported image|"
    r"too many images|maximum (?:of |number of )?\d+ images|"
    r"invalid_image(?:_format|_data)?|image_too_large|image_parse_error|unsupported_image_format)\b", re.I,
)
_PATH = re.compile(r"(?:messages|contents|input)\.\d+(?:\.(?:content|parts|output)\.\d+|\.functionResponse)*")
_CROWD = re.compile(r"too many images|maximum (?:of |number of )?(\d{1,9}) images|\b\d+ \+ \d+ > (\d{1,9})\b", re.I)
_LIMIT = re.compile(r"(?:exceeds?|limit|max(?:imum)?|larger than)\D{0,48}(\d{1,12})\s*(MB|KB|bytes|px|pixels)", re.I)


def unreadable(block: ImageBlock) -> LoadedImage:
    name = "".join(c if c.isprintable() else " " for c in (block.name or "")[:120]).strip()
    return LoadedImage(None, block.mime_type, f"[a picture that could not be read{': ' + name if name else ''}]")


def _suspect(data: str, mime: str, limit: re.Match | None, *, encoded_limit: bool) -> bool:
    try:
        raw = base64.b64decode(data, validate=True)
        with Image.open(io.BytesIO(raw), formats=registered_image_formats()) as image:
            if limit:
                n, unit = int(limit[1]), limit[2].lower()
                scale = {"mb": 1048576, "kb": 1024, "bytes": 1}.get(unit)
                size = len(data) if encoded_limit else len(raw)
                if (size > n * scale if scale else max(image.size) > n):
                    return True
            actual = "image/jpeg" if image.format == "MPO" else Image.MIME.get(image.format)
            if actual not in (None, mime) or image.width * image.height > MAX_DECODE_PIXELS:
                return True
            image.load()  # open alone accepts truncated pixel data
    except (OSError, ValueError, SyntaxError, EOFError, Image.DecompressionBombError):
        return True
    return False


def _pictures(message: dict, path: str = ""):
    """Walk message parts only: neither tool arguments nor plain text are pictures."""
    kind = message.get("type")
    if kind == "image":
        source = message.get("source") or {}
        yield path, source.get("media_type"), source.get("data") or ""
    elif kind in ("image_url", "input_image"):
        url = message.get("image_url")
        header, _, data = (url if isinstance(url, str) else (url or {}).get("url") or "").partition(";base64,")
        yield path, header.removeprefix("data:"), data
    elif "functionResponse" in message:
        yield from _pictures(message["functionResponse"], path + ".functionResponse")
    elif "inlineData" in message:
        yield path, message["inlineData"]["mimeType"], message["inlineData"]["data"]
    else:
        for key in (("content", "parts", "output") if path else ("messages", "contents", "input")):
            items = message.get(key)
            if isinstance(items, list):
                for i, item in enumerate(items):
                    if isinstance(item, dict):
                        yield from _pictures(item, f"{path}.{key}.{i}".lstrip("."))


def stream_refusal(chunk: dict, event: str | None) -> dict | None:
    """Some providers transport an invalid request in the first event of a 200 response."""
    kind = chunk.get("type", event)
    if kind == "response.failed":
        chunk = chunk.get("response", chunk)
        if not isinstance(chunk, dict) or chunk.get("status", "failed") != "failed" or chunk.get("output"):
            return None
    elif kind not in (None, "message", "error") or chunk.get("choices") or chunk.get("candidates"):
        return None
    error = chunk.get("error")
    if isinstance(error, dict) and error.get("type") in ("invalid_request", "invalid_request_error", "upstream_request_invalid"):
        return error
    return None


@dataclass
class ImageTrial:
    omitted: set[str]
    confirmed: set[str]
    named: set[str] = field(default_factory=set)
    sent: dict[tuple[str, bytes], set[str]] = field(default_factory=dict)
    recent: set[str] = field(default_factory=set)
    skipped: set[str] = field(default_factory=set)
    records: Callable | None = None
    ordinary: bool = False
    copies: set[tuple[str, bytes]] = field(default_factory=set)
    switch: set[str] = field(default_factory=set)
    body: BodyBudget | None = None

    async def confirm(self, identity: str | None, images: set[str]) -> None:
        # Keep confirmed omissions for later tool steps even if the optional record cannot be written.
        self.confirmed.update(images)
        if identity and self.records:
            await asyncio.to_thread(self.remember, identity, images)

    def remember(self, identity: str, add: set[str] | None = None) -> set[str]:
        try:
            return self.records(identity, add) if self.records else set()
        except Exception:
            logging.getLogger(__name__).warning("Image refusal cache unavailable")
            return set()  # optional evidence must not lose a request or an answer

    def fit(self, block, raw, mime, deadline, known, recent, rendition=None):
        # Count and omission identities always refer to the original, even across a switch.
        digest = f"{mime}:{hashlib.sha256(raw).hexdigest()}"
        if digest in self.confirmed or digest in known:
            return unreadable(block)
        if digest in self.omitted:
            self.skipped.add(digest)
            return unreadable(block)
        use_copy = rendition and not self.ordinary and f"copy:{digest}" not in known and f"copy:{digest}" not in self.confirmed
        if use_copy:
            data, note = rendition
            image = LoadedImage(base64.b64encode(data).decode("ascii"), "image/webp", note)
        else:
            image = fit_image(raw, mime, deadline)
        if image.data is not None:
            key = image.mime_type, hashlib.sha256(image.data.encode()).digest()
            self.sent.setdefault(key, set()).add(digest)
            if use_copy:
                self.copies.add(key)
            if recent:
                self.recent.add(digest)
        return image

    def refused(self, detail: str, error: dict, wire: bytes, protocol: str) -> frozenset[str]:
        code = error.get("code")
        if not (_IMAGE_ERROR.search(detail) or isinstance(code, str) and _IMAGE_ERROR.fullmatch(code)):
            return frozenset()
        # A delta may carry none of the pictures prepared for the full history.
        details = error.get("details")
        paths = details.get("paths") if isinstance(details, dict) else None

        def normalize(path):
            return path.replace("[", ".").replace("]", "").replace(".tool_result.", ".")

        places = {normalize(p) for p in paths if isinstance(p, str)} if isinstance(paths, list) else set()
        location = _PATH.search(normalize(f"{error.get('param')} {detail}"))
        content = json.loads(wire)
        images, explicit, copies = {}, set(), set()
        for path, mime, data in _pictures(content):
            key = mime, hashlib.sha256(data.encode()).digest()
            for digest in self.sent.get(key, ()):
                if key in self.copies:
                    copies.add(digest)
                images.pop(digest, None)  # for count limits, order duplicates by their newest occurrence
                images[digest] = data, mime
                if path in places:
                    explicit.add(digest)
                if location and path == location[0]:
                    self.named.add(digest)
        if images and _CROWD.search(detail):
            # A count limit is not evidence against any part, even when the error points at the excess one.
            self.named.clear()
            limits = [int(n) for found in _CROWD.finditer(detail) for n in found.groups() if n]
            keep = min(limits[0] if limits else len(images) // 2, len(images) - 1)
            oldest = frozenset(list(images)[: len(images) - keep])
            self.confirmed.update(oldest)  # this run only; never add these to the persistent record
            return oldest
        # Revert the entire optimization before spending either of the ordinary omission retries.
        # Only a copy on this wire (not merely in history) can justify that extra request.
        named = explicit or self.named
        if copies and (not named or copies.intersection(named)):
            self.switch = copies
            self.named.clear()  # the provider has said nothing about the original
            return frozenset(copies)
        if explicit:
            self.named = explicit  # structured paths are exhaustive and outrank both text and local checks
            return frozenset(explicit)
        limit = _LIMIT.search(detail)
        encoded_limit = protocol == "anthropic"
        bad = {key for key, (data, mime) in images.items() if _suspect(data, mime, limit, encoded_limit=encoded_limit)}
        return frozenset((self.named | bad) or self.recent.intersection(images) or images)
