"""``image_generate`` direct execution (``vibey-hosted-tools.md`` §7.2, §7.4).

A call names one model or takes the turn's default. This module owns what a
call may carry, the images-endpoint request it becomes, and how the endpoint's
answer becomes the canonical record and the image bytes; the service owns the
call itself, and Vibey saves the images through its media sink.
"""

from __future__ import annotations

import base64
import binascii
import json
import re
from dataclasses import dataclass, field
from typing import Any, Final, Mapping

from core.agent_core.messages import IMAGE_MIME_TYPES
# Vibey checks a call by the same bounds and size grammar before sending, so nothing it sends is refused here.
from core.agent_core.tools.hosted import MAX_IMAGES, MAX_IMAGE_OUTPUTS, size_form
from core.agent_core.tools.read import MAX_INLINE_IMAGE_BYTES, detect_supported_image_mime_type
from vibe.backend_model_catalog import IMAGE_CALL_FIELDS, ImageModelSpec, image_model_family

from .hosted_executor import ExecutorCallRefused, Say, failed_record, failure

IMAGE_TIMEOUT_SECONDS: Final = 300.0
# The call's body: its reference images, each within read's inline limit as base64, plus the rest.
IMAGE_CALL_MAX_BYTES: Final = MAX_IMAGES * ((MAX_INLINE_IMAGE_BYTES + 2) // 3 * 4) + 1024 * 1024
# One delivered image, decoded, and every image of one answer.
IMAGE_MAX_BYTES: Final = 24 * 1024 * 1024
IMAGES_TOTAL_MAX_BYTES: Final = 64 * 1024 * 1024
# The endpoint's answer as base64 JSON: the decoded budget, inflated, plus a margin for the rest.
IMAGE_RESPONSE_MAX_BYTES: Final = IMAGES_TOTAL_MAX_BYTES * 4 // 3 + 1024 * 1024
# Where each size form goes on the images endpoints.
_SIZE_FIELDS: Final = {"pixels": "size", "ratio": "aspect_ratio"}


_RESERVED_OPTIONS = IMAGE_CALL_FIELDS | {"image", "response_format", "user"}
_URL_PREFIXES = ("http://", "https://", "file://", "data:")
# What a URL parser skips: leading C0 controls and spaces, and tabs or newlines anywhere.
_URL_NOISE = re.compile(r"^[\x00-\x20\s]+|[\t\n\r]")


def validate_image_options(options: object) -> dict[str, Any]:
    """Only a small JSON object of scalars or short scalar lists, never another input channel."""

    if not isinstance(options, dict) or len(options) > 16:
        raise ValueError("Image options must be an object with at most 16 keys.")
    for key, value in options.items():
        if not isinstance(key, str) or not key or key.strip() != key or key.casefold() in _RESERVED_OPTIONS:
            raise ValueError("Invalid or reserved image option key.")
        items = value if isinstance(value, list) else [value]
        if len(items) > 16:
            raise ValueError("Image option lists can have at most 16 items.")
        for item in items:
            if item is not None and not isinstance(item, (str, bool, int, float)):
                raise ValueError("Image options accept only JSON scalars or lists of scalars.")
            if isinstance(item, str) and _URL_NOISE.sub("", item).lower().startswith(_URL_PREFIXES):
                raise ValueError("Image options cannot contain URLs or data URIs.")
    encoded = json.dumps(options, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()
    if len(encoded) > 4096:
        raise ValueError("Image options exceed 4096 bytes.")
    return options


@dataclass(frozen=True)
class ImageCall:
    model: str
    prompt: str
    size: str | None = None
    n: int | None = None
    # Each reference image's MIME type and base64 data, as read resolved them.
    images: tuple[tuple[str, str], ...] = ()
    options: Mapping[str, Any] = field(default_factory=dict)

    @property
    def given(self) -> tuple[str, ...]:
        """The optional parameters this call names, in catalog order."""

        return tuple(
            name for name, value in (("images", self.images), ("n", self.n), ("size", self.size)) if value
        )


def parse_image_call(payload: object) -> ImageCall:
    """Validate one ``image_generate`` body; parse it off the loop, its images are megabytes."""

    if not isinstance(payload, dict) or set(payload) != {"arguments"}:
        raise ExecutorCallRefused("invalid_request_error", 400)
    arguments = payload["arguments"]
    if not isinstance(arguments, dict) or set(arguments) - {"model", "prompt", "size", "images", "n", "options"}:
        raise ExecutorCallRefused("invalid_request_error", 400)
    model, prompt = arguments.get("model"), arguments.get("prompt")
    size, n, images = arguments.get("size"), arguments.get("n"), arguments.get("images")
    if (
        (model is not None and not isinstance(model, str))
        or not isinstance(prompt, str) or not prompt.strip()
        or (size is not None and size_form(size) is None)
        or (n is not None and (isinstance(n, bool) or not isinstance(n, int) or not 1 <= n <= MAX_IMAGE_OUTPUTS))
        or (images is not None and (not isinstance(images, list) or not 1 <= len(images) <= MAX_IMAGES))
    ):
        raise ExecutorCallRefused("invalid_request_error", 400)
    try:
        options = validate_image_options(arguments.get("options", {}))
    except ValueError:
        raise ExecutorCallRefused("invalid_request_error", 400) from None
    references = []
    for encoded in images or ():
        # Vibey read each one as ``read`` reads it; the gateway checks again as the execution boundary.
        try:
            data = base64.b64decode(encoded, validate=True) if isinstance(encoded, str) else b""
        except (binascii.Error, ValueError):
            data = b""
        mime = _image_mime(data) if 0 < len(data) <= MAX_INLINE_IMAGE_BYTES else None
        if mime is None:
            raise ExecutorCallRefused("invalid_request_error", 400)
        references.append((mime, encoded))
    return ImageCall(model or "", prompt, size, n, tuple(references), options)


def _image_mime(data: bytes) -> str | None:
    """The type of an image a context holds as ``read`` attaches it and the media sink saves it, else None.

    Checked over every byte: an animated PNG's ``acTL`` may sit past any prefix.
    """

    mime = detect_supported_image_mime_type(data)
    return mime if mime in IMAGE_MIME_TYPES else None


def unsupported_argument(call: ImageCall, spec: ImageModelSpec) -> str | None:
    """The first argument the model does not take, or a size in a form it does not accept."""

    for name in call.given:
        if name not in spec.params:
            return name
    if call.n is not None and spec.max_outputs is not None and call.n > spec.max_outputs:
        return f"n > {spec.max_outputs}"
    if call.size is not None and size_form(call.size) not in spec.size_forms:
        return "size"
    return None


def google_image_request(call: ImageCall) -> dict[str, Any]:
    """Use CPA's native Google wire: its images handler requires a catalog hit even for listed IDs."""

    parts: list[dict[str, Any]] = [{"text": call.prompt}]
    parts.extend({"inlineData": {"mimeType": mime, "data": data}} for mime, data in call.images)
    config: dict[str, Any] = {"responseModalities": ["IMAGE"]}
    # Options belong to imageConfig only, never contents or the generation envelope.
    image_config = dict(call.options)
    if "image_size" in image_config:
        image_config["imageSize"] = image_config.pop("image_size")
    if call.size:
        image_config["aspectRatio"] = call.size
    if image_config:
        config["imageConfig"] = image_config
    return {"contents": [{"role": "user", "parts": parts}], "generationConfig": config}


def image_request(call: ImageCall, spec: ImageModelSpec, *, api_key: bool) -> dict[str, Any]:
    """The images-endpoint body: the model's fixed fields, then what the call names.

    The engine routes a body with reference images to ``/v1/images/edits``.
    """

    body: dict[str, Any] = {**spec.request, **call.options, "prompt": call.prompt}
    if call.options.get("background") == "transparent" and "output_format" not in call.options:
        body["output_format"] = "png"
    if body.get("output_format") == "png" and "output_compression" not in call.options:
        body.pop("output_compression", None)
    if call.n is not None:
        body["n"] = call.n
    if call.size is not None:
        body[_SIZE_FIELDS[size_form(call.size)]] = call.size
    if call.images:
        urls = [f"data:{mime};base64,{data}" for mime, data in call.images]
        if api_key and image_model_family(spec.id) == "xai":
            # The compatibility executor passes JSON through. Mirror CPA's native
            # appendXAIImagesEditRefsDoc: singular image, plural images.
            refs = [{"type": "image_url", "url": url} for url in urls]
            if len(refs) == 1:
                body["image"] = refs[0]
            else:
                body["images"] = refs
        else:
            body["images"] = [{"image_url": url} for url in urls]
    return body


@dataclass(frozen=True)
class ImageResult:
    """The record for the call, the images it delivered (base64, in order), and the endpoint's own facts."""

    record: dict[str, Any]
    images: tuple[str, ...] = ()
    generation: Mapping[str, str] | None = None
    usage: Mapping[str, Any] | None = None


def _google_images(answer: object, asked: int) -> list[dict[str, Any]]:
    """Project final inline parts only; never expose reasoning images, URLs or a partial malformed answer."""
    if not isinstance(answer, dict) or answer.get("error"):
        return []
    candidates = answer.get("candidates")
    if not isinstance(candidates, list):
        return []
    data = []
    for candidate in candidates:
        if (
            not isinstance(candidate, dict)
            or candidate.get("finishReason") not in (None, "STOP")
            or candidate.get("finish_reason") not in (None, "STOP")
        ):
            return []
        content = candidate.get("content")
        parts = content.get("parts") if isinstance(content, dict) else None
        if not isinstance(parts, list):
            return []
        for part in parts:
            if not isinstance(part, dict):
                return []
            if part.get("thought"):
                continue
            if "inlineData" not in part and "inline_data" not in part:
                continue
            inline = part.get("inlineData", part.get("inline_data"))
            if not isinstance(inline, dict):
                return []
            data.append({"b64_json": inline.get("data")})
            if len(data) > asked:
                return data
    return data


def image_result(body: bytes | bytearray, say: Say, *, asked: int, google: bool = False) -> ImageResult:
    """The canonical record of one images-endpoint answer to a call that asked for ``asked`` images; parse it off
    the loop.

    Completion is an allow-list: only an answer whose every item is a usable
    base64 image, and that holds no more images than the call asked for,
    completes. An endpoint that answers with URLs only fails, as the gateway
    never fetches an arbitrary URL.
    """

    try:
        answer = json.loads(body)
    except (ValueError, RecursionError):
        return ImageResult(failed_record(failure(say, "modelHub.hostedTools.unreadable")))
    if google:
        answer = {"data": _google_images(answer, asked)}
    data = answer.get("data") if isinstance(answer, dict) else None
    if not isinstance(data, list) or not data or not all(isinstance(item, dict) for item in data):
        return ImageResult(failed_record(failure(say, "modelHub.hostedTools.imageMissing")))
    if len(data) > asked:
        # More is not what the call asked for, and none of it is kept.
        return ImageResult(failed_record(failure(say, "modelHub.hostedTools.tooLarge")))
    images: list[str] = []
    total = 0
    for item in data:
        encoded = item.get("b64_json")
        if not isinstance(encoded, str) or not encoded:
            return ImageResult(failed_record(failure(say, "modelHub.hostedTools.imageMissing")))
        try:
            decoded = base64.b64decode(encoded, validate=True)
        except (binascii.Error, ValueError):
            return ImageResult(failed_record(failure(say, "modelHub.hostedTools.imageUnreadable")))
        total += len(decoded)
        if not decoded or len(decoded) > IMAGE_MAX_BYTES or total > IMAGES_TOTAL_MAX_BYTES:
            return ImageResult(failed_record(failure(say, "modelHub.hostedTools.tooLarge")))
        if _image_mime(decoded) is None:
            return ImageResult(failed_record(failure(say, "modelHub.hostedTools.imageUnreadable")))
        images.append(encoded)
    generation = {
        name: value
        for name, value in (
            ("size", answer.get("size")),
            ("quality", answer.get("quality")),
            ("revised_prompt", data[0].get("revised_prompt")),
        )
        if isinstance(value, str) and value
    }
    usage = answer.get("usage")
    return ImageResult(
        {"status": "completed", "sources": []},
        images=tuple(images),
        generation=generation or None,
        usage=usage if isinstance(usage, Mapping) else None,
    )
