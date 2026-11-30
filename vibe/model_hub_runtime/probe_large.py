"""Bound large diagnostic captures independently of the whole-response protocol observer."""
from __future__ import annotations

import codecs
import json
import mmap
from dataclasses import dataclass, field
from typing import BinaryIO

import ijson

from vibe.model_hub_runtime.probe_body import BODY_BYTES, PROBE_READ_BYTES
from vibe.model_hub_runtime.probe_privacy import REDACTED, private_field, private_text

_CHUNK = 64 * 1024


def _long_text(data, start: int, end: int, secrets: tuple[str, ...]) -> bytes:
    # Never release a prefix based only on that prefix. Check the complete logical
    # value. Ambiguous escapes/encodings in an oversized scalar fail closed; the
    # common case (ordinary prose) can be checked with bounded overlapping windows.
    if not secrets or any(len(s) > _CHUNK for s in secrets):
        return REDACTED.encode()
    overlap = max(256, *(len(s) for s in secrets))
    tail = ''
    decoder = codecs.getincrementaldecoder('utf-8')()
    for pos in range(start, end, _CHUNK):
        chunk = data[pos:min(end, pos + _CHUNK)]
        try:
            text = tail + decoder.decode(chunk, final=pos+len(chunk) == end)
        except UnicodeError:
            return REDACTED.encode()
        if any(c in text for c in ('\\', '%', '&')) or private_text(text, secrets):
            return REDACTED.encode()
        tail = text[-overlap:]
    return data[start:min(end, start + BODY_BYTES)].decode('utf-8', errors='ignore').encode()


@dataclass
class _Frame:
    value: dict | list
    parent: dict | list
    slot: int | str
    saved: bool
    key: str = ''
    private: bool = False
    keys: set = field(default_factory=set)


def _large_json(data, secrets: tuple[str, ...]) -> bytes:
    # Shorten huge string tokens *before* handing them to the JSON parser. Retain
    # a bounded tree, but consume every event: late header names/roles still hide
    # their whole record, including values that appeared before the display cut.
    root = {}
    stack: list[_Frame] = []
    retained = 0

    @ijson.coroutine
    def collect():
        nonlocal retained
        while True:
            event, value = yield
            if event in ('end_map', 'end_array'):
                f = stack.pop()
                if f.saved and (f.private or {'model', 'input'} <= f.keys and 'output' not in f.keys):
                    f.parent[f.slot] = REDACTED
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
                if isinstance(parent, list) and slot == 0 and private_field(value):
                    frame.private = True
                if isinstance(slot, str) and (slot.lower() in {'name', 'key', 'field', 'header', 'headername', 'header_name'} and private_field(value)
                                               or slot == 'role' and value in ('user', 'system', 'developer')):
                    frame.private = True
            saved = (not frame or frame.saved) and retained < PROBE_READ_BYTES
            obj = {} if event == 'start_map' else [] if event == 'start_array' else value
            if saved:
                if isinstance(parent, list):
                    parent.append(obj)
                else:
                    parent[slot] = obj
                retained += 16 + (len(slot) if isinstance(slot, str) else 0) + (len(obj) if isinstance(obj, str) else 0)
            if event in ('start_map', 'start_array'):
                if len(stack) > 64:
                    raise ValueError('diagnostic nesting limit')
                stack.append(_Frame(obj, parent, slot, saved))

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
                return b'"[redacted]"'
            pos = closing + 1
            if closing-opening > BODY_BYTES:
                send(last, opening)
                sink.send(json.dumps(_long_text(data, opening+1, closing, secrets).decode(), ensure_ascii=False).encode())
                last = pos
        send(last, len(data))
        sink.close()
        return json.dumps(root.get('root'), ensure_ascii=False, allow_nan=False).encode()
    except (ijson.JSONError, ValueError, UnicodeError, OverflowError, RecursionError):
        return b'"[redacted]"'


def diagnostic_input(reader: BinaryIO, size: int, secrets: tuple[str, ...]) -> tuple[bytes, bool]:
    if size <= PROBE_READ_BYTES:
        return reader.read(), False
    # Large bodies are already in the invocation's private spool. Mapping it
    # doesn't make a second full-size Python copy or change the reader cursor.
    with mmap.mmap(reader.fileno(), 0, access=mmap.ACCESS_READ) as data:
        start = 0
        while start < len(data) and data[start] in b' \r\n\t':
            start += 1
        if data[start:start+1] in (b'{', b'[', b'"'):
            return _large_json(data, secrets), True
        return _long_text(data, 0, len(data), secrets), True
