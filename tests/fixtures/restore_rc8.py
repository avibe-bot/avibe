"""Frozen format-1 decoder from gh-v3.2.13rc8 (005ed6fd), storage/context_versions.py.

Keep the released function verbatim. No git/network requirement for shallow CI.
"""
from __future__ import annotations

from dataclasses import replace
import hashlib
import json

from core.agent_core.harness.store import ContextEntry
from core.agent_core.messages import AssistantMessage, message_from_dict
from storage import agent_transcript
from storage.context_versions import PointError


def decode(version_id: str, body: bytes) -> tuple[dict, tuple[ContextEntry, ...]]:
    """Verify and materialize detached, already edited units. Never replay calls."""
    if hashlib.sha256(body).hexdigest() != version_id:
        raise PointError("unavailable")
    document = json.loads(body)
    if document["format"] != 1:
        raise PointError("unavailable")
    entries = [ContextEntry(**document[key]) for key in ("compaction", "state") if document[key]]
    for unit in (*document["units"], document.get("memo_inputs", [])):
        for record in unit:
            item = dict(record)
            if "input" in item:
                item["payload"] = {"saved_input": item.pop("input")}  # memo only, not provider content
            if "edit" in item:
                entries.append(ContextEntry(**item.pop("edit")))
            message = message_from_dict(item.pop("message"))
            if isinstance(message, AssistantMessage):
                message = replace(agent_transcript._with_response_metadata(message, item.pop("render")),
                                  transcript_row_id=item["row_id"])
            entries.append(ContextEntry(**item, message=message))
    return document, tuple(sorted(entries, key=lambda entry: entry.context_seq))
