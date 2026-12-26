"""Encode outgoing requests and their fingerprints, never the stored messages."""

import json
from typing import Any


def utf8(text: str) -> bytes:
    try:
        return text.encode()
    except UnicodeEncodeError:
        # Join adjacent surrogate pairs and replace only unpaired units with U+FFFD.
        return text.encode("utf-16-le", "surrogatepass").decode("utf-16-le", "replace").encode()


def encoded(obj: Any) -> bytes:
    # Same encoder options as HTTPX's compact JSON body.
    return utf8(json.dumps(obj, ensure_ascii=False, separators=(",", ":"), allow_nan=False))


def build_request(build, method, url, *, json, **kwargs):
    try:
        return build(method, url, json=json, **kwargs)
    except UnicodeEncodeError as exc:
        if exc.encoding != "utf-8":
            raise
        return build(method, url, content=encoded(json), **kwargs)
