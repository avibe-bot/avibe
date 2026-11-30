"""Bound large diagnostic captures independently of the whole-response protocol observer."""
from __future__ import annotations

import json
import mmap
from dataclasses import dataclass, field
from typing import BinaryIO

import ijson

from vibe.model_hub_runtime.probe_body import BODY_BYTES, PROBE_READ_BYTES, _USAGE_CONTAINERS, _USAGE_NUMBERS
from vibe.model_hub_runtime.probe_privacy import REDACTED, header_member, http_header, private_field, private_text

_CHUNK = 64 * 1024


def _long_text(data, start, end, secrets, *, quoted=False) -> bytes:
    if not secrets or any(len(s) > _CHUNK for s in secrets):
        return REDACTED.encode()
    tail = ''
    overlap = max(256, *(len(s) for s in secrets))
    prefix = bytearray()
    while start < end:
        stop = min(end, start + _CHUNK)
        # Decode whole UTF-8 characters / JSON escapes; an escaped surrogate
        # pair occupies at most 12 bytes. Check the full decoded logical value.
        for back in range(13):
            part = data[start:stop-back]
            try:
                text = json.loads(b'"' + part + b'"') if quoted else part.decode('utf-8')
                encoded = text.encode('utf-8')
                break
            except (UnicodeError, ValueError):
                if stop == end:
                    return REDACTED.encode()
        else:
            return REDACTED.encode()
        start = stop-back
        checked = tail + text
        if private_text(checked, secrets):
            return REDACTED.encode()
        tail = checked[-overlap:]
        # Keep a full character beyond the public limit as overflow evidence.
        prefix.extend(encoded[:BODY_BYTES + 4 - len(prefix)])
    return prefix.decode('utf-8', errors='ignore').encode()


@dataclass
class _Frame:
    value: dict | list
    parent: dict | list
    slot: int | str
    saved: bool
    key: str = ''
    private: bool = False
    usage: bool = False
    before: int = 0
    lost: bool = False
    keys: set = field(default_factory=set)


def _large_json(data, secrets: tuple[str, ...], model: str) -> tuple[bytes, bool]:
    # Shorten huge string tokens *before* handing them to the JSON parser. Retain
    # a bounded tree, but consume every event: late header names/roles still hide
    # their whole record, including values that appeared before the display cut.
    root = {}
    stack: list[_Frame] = []
    retained = 0
    lost = False

    @ijson.coroutine
    def collect():
        nonlocal retained, lost
        while True:
            event, value = yield
            if event in ('end_map', 'end_array'):
                f = stack.pop()
                if f.saved and (f.private or {'model', 'input'} <= f.keys and 'output' not in f.keys):
                    f.parent[f.slot] = REDACTED
                    retained = f.before + 32
                elif f.lost and stack:
                    stack[-1].lost = True
                elif f.lost:
                    lost = True
                continue
            frame = stack[-1] if stack else None
            if event == 'map_key':
                frame.key = value
                if value in ('model', 'input', 'output'):
                    frame.keys.add(value)
                if value in ('messages', 'contents'):
                    frame.private = True
                continue
            parent = frame.value if frame else root
            slot = len(parent) if isinstance(parent, list) else (frame.key if frame else 'root')
            if frame and isinstance(value, str):
                if isinstance(parent, list) and slot == 0 and (private_field(value) or http_header(value)):
                    frame.private = True
                if header_member(slot, value) or slot == 'role' and value in ('user', 'system', 'developer'):
                    frame.private = True
            usage = bool(frame and frame.usage)
            masked = isinstance(slot, str) and private_field(slot) and not (usage and (
                slot in _USAGE_CONTAINERS and event == 'start_map' or slot in _USAGE_NUMBERS and type(value) is int
            ))
            keep = not frame or frame.saved and not frame.private
            before = retained
            saved = keep and retained < PROBE_READ_BYTES
            if keep and not saved and frame:
                frame.lost = True
            obj = {} if event == 'start_map' else [] if event == 'start_array' else value
            selected_model = len(stack) == 1 and slot in ('model', 'modelVersion') and obj == model
            if masked or (isinstance(obj, str) and private_text(obj, secrets, allow_model_spelling=selected_model)):
                obj = REDACTED
            if saved:
                if isinstance(parent, list):
                    parent.append(obj)
                else:
                    parent[slot] = obj
                retained += 16 + (len(slot) if isinstance(slot, str) else 0) + (len(obj) if isinstance(obj, str) else 0)
            if event in ('start_map', 'start_array'):
                if len(stack) > 64:
                    raise ValueError('diagnostic nesting limit')
                stack.append(_Frame({} if event == 'start_map' and masked else [] if masked else obj,
                                    parent, slot, saved and not masked, before=before,
                                    usage=bool(slot in ('usage', 'usageMetadata') or usage and slot in _USAGE_CONTAINERS)))

    sink = ijson.basic_parse_coro(collect(), use_float=True)
    def send(start, end):
        for i in range(start, end, _CHUNK):
            sink.send(data[i:min(end, i + _CHUNK)])

    pos = last = 0
    try:
        while (opening := data.find(b'"', pos)) != -1:
            closing = opening
            while (closing := data.find(b'"', closing + 1)) != -1:
                first = closing
                while first > opening and data[first-1] == 92:
                    first -= 1
                if (closing-first) % 2 == 0:
                    break
            if closing == -1:
                return b'"[redacted]"', False
            pos = closing + 1
            if closing-opening > BODY_BYTES:
                send(last, opening)
                sink.send(json.dumps(_long_text(data, opening+1, closing, secrets, quoted=True).decode(), ensure_ascii=False).encode())
                last = pos
        send(last, len(data))
        sink.close()
        return json.dumps(root.get('root'), ensure_ascii=False, allow_nan=False).encode(), lost
    except (ijson.JSONError, ValueError, UnicodeError, OverflowError, RecursionError):
        return b'"[redacted]"', False


def diagnostic_input(reader: BinaryIO, size: int, secrets: tuple[str, ...], model: str = '') -> tuple[bytes, bool]:
    if size <= PROBE_READ_BYTES:
        return reader.read(), False
    # Large bodies are already in the invocation's private spool. Mapping it
    # doesn't make a second full-size Python copy or change the reader cursor.
    with mmap.mmap(reader.fileno(), 0, access=mmap.ACCESS_READ) as data:
        start = 0
        while start < len(data) and data[start] in b' \r\n\t':
            start += 1
        if data[start:start+1] in (b'{', b'[', b'"'):
            return _large_json(data, secrets, model)
        return _long_text(data, 0, len(data), secrets), False
