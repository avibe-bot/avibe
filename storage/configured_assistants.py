"""Configured backends and their stable routing Agent. All mutations share one transaction."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from uuid import uuid4

from sqlalchemy import case, func, select
from sqlalchemy.engine import Connection

from storage.agent_session_rows import reserve_write_lock
from storage.models import agents, configured_assistants as definitions

_ID = re.compile(r"assistant-[0-9a-f]{16}\Z")


def configured_id(value: object) -> bool:
    # A namespace check is never evidence that a backend exists or is enabled.
    return isinstance(value, str) and _ID.fullmatch(value) is not None


@dataclass(frozen=True)
class CheckedCommand:
    command: str = field(repr=False)
    can_resume: bool
    models: Sequence[Mapping]


def _name(raw: object) -> str:
    if not isinstance(raw, str) or not raw.strip() or len(raw.strip()) > 100 or not raw.strip().isprintable():
        raise ValueError("invalid_name")
    return raw.strip()


def _menu(rows: Sequence[Mapping]) -> str:
    if len(rows) > 512:
        raise ValueError("invalid_model_menu")
    menu = []
    seen = set()
    for row in rows:
        model = row.get("id")
        if not isinstance(model, str) or not model.strip() or len(model) > 512 or not model.isprintable():
            raise ValueError("invalid_model_menu")
        if model in seen:
            continue
        seen.add(model)
        label = row.get("label")
        entry = {"id": model, "label": label[:512] if isinstance(label, str) and label.isprintable() else model}
        efforts = row.get("reasoning_efforts")
        if isinstance(efforts, list):
            entry["reasoning_efforts"] = [s for s in efforts[:128] if isinstance(s, str) and 0 < len(s) <= 128 and s.isprintable()]
        menu.append(entry)
    return json.dumps(menu, ensure_ascii=False, separators=(",", ":"))


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def settings_rows(conn: Connection, backend: str | None = None) -> list[dict]:
    """Settings writers only. No caller-controlled commands in public Agent reads."""
    stmt = select(definitions).order_by(definitions.c.id)
    if backend is not None:
        stmt = stmt.where(definitions.c.id == backend)
    return [{"id": row.id, "name": row.display_name, "command": row.command, "enabled": bool(row.enabled),
             "capabilities": {"can_resume": bool(row.can_resume), "offers_models": row.models_json != "[]"}}
            for row in conn.execute(stmt)]


def display_names(conn: Connection, backends: set[str]) -> dict[str, str]:
    """Project only current labels, including disabled definitions; never read commands."""
    ids = {key for key in backends if configured_id(key)}
    if not ids:
        return {}
    c = definitions.c
    return dict(conn.execute(select(c.id, c.display_name).where(c.id.in_(ids))).tuples().all())


def interruption_name(conn: Connection, backend: str) -> tuple[bool, str | None]:
    """Resolve a configured backend's stop notice; the bool means removed."""
    from core.vibe_agents import VibeAgentStore, archived_agent_original_name

    live = display_names(conn, {backend}).get(backend)
    if live is not None:
        return False, live
    row = conn.execute(select(agents).where(
        agents.c.id == backend, agents.c.backend == backend,
        agents.c.source == "configured", agents.c.archived_at.is_not(None),
    )).mappings().one_or_none()
    return True, archived_agent_original_name(VibeAgentStore._from_row(row)) if row is not None else None


class ConfiguredAssistantRefusal(Exception):
    """Public reason and authorized display labels; never execution parameters."""

    def __init__(self, code: str, key: str, *, name: str | None = None, agent: str | None = None):
        super().__init__(code)
        self.code, self.key, self.name, self.agent = code, key, name, agent

    def render(self, translate, *, starting=False):
        fields = {key: value for key, value in (("agent", self.agent), ("name", self.name)) if value is not None}
        key = {"disabled": "startDisabled", "removed": "startRemoved"}.get(self.key, self.key) if starting else self.key
        return translate("error.configuredAssistant." + key, **fields)


def assistant_refusal(conn: Connection, backend: str | None, *, agent_name: str | None = None):
    """After caller authorization, project availability without reading the command."""
    if not configured_id(backend):
        return None
    c = definitions.c
    row = conn.execute(select(c.display_name, c.enabled).where(c.id == backend)).first()
    if row is not None and row.enabled:
        return None
    name = row.display_name if row is not None else None
    if agent_name and not configured_id(agent_name):
        key = "agentDisabled" if row is not None else "agentRemoved"
        return ConfiguredAssistantRefusal("agent_assistant_unavailable", key, name=name, agent=agent_name)
    if name is None:
        return ConfiguredAssistantRefusal('assistant_removed', 'removed')
    return ConfiguredAssistantRefusal('assistant_disabled', 'disabled', name=name)


def picker_metadata(conn: Connection, backends: set[str]) -> dict[str, dict]:
    ids = [key for key in backends if configured_id(key)]
    if not ids:
        return {}
    c = definitions.c
    return {row.id: {"backend_display_name": row.display_name, "backend_capabilities": {
        "can_resume": bool(row.can_resume), "offers_models": bool(row.offers_models)}}
        for row in conn.execute(select(c.id, c.display_name, c.can_resume, (c.models_json != "[]").label("offers_models"))
                                .where(c.id.in_(ids)))}


def create(conn: Connection, *, name: str, verified: CheckedCommand, enabled: bool = True) -> str:
    # The primary key is also the CLI routing name and backend id. Renaming a
    # display label never rewrites Tasks, Sessions, or delegation references.
    name = _name(name)
    if type(enabled) is not bool:
        raise ValueError("invalid_enabled")
    backend = "assistant-" + uuid4().hex[:16]
    models = _menu(verified.models)
    now = _now()
    conn.execute(definitions.insert().values(id=backend, display_name=name, command=verified.command,
                 enabled=int(enabled), can_resume=int(verified.can_resume), models_json=models))
    conn.execute(agents.insert().values(id=backend, name=backend, normalized_name=backend, backend=backend,
                 enabled=int(enabled), source="configured", metadata_json="{}", created_at=now, updated_at=now,
                 model=verified.models[0]["id"] if verified.models else None))
    return backend


def change(conn: Connection, backend: str, *, name: str | None = None, enabled: bool | None = None,
           verified: CheckedCommand | None = None) -> None:
    values = {}
    agent_values = {"updated_at": _now()}
    if name is not None:
        values["display_name"] = _name(name)
    if enabled is not None:
        if type(enabled) is not bool:
            raise ValueError("invalid_enabled")
        agent_values["enabled"] = values["enabled"] = int(enabled)
    if verified is not None:
        values.update(command=verified.command, can_resume=int(verified.can_resume), models_json=_menu(verified.models))
        agent_values.update(model=verified.models[0]["id"] if verified.models else None, reasoning_effort=None)
    if not values:
        raise ValueError("invalid_request")
    if conn.execute(definitions.update().where(definitions.c.id == backend).values(**values)).rowcount != 1:
        raise KeyError("assistant_not_found")
    if conn.execute(agents.update().where(agents.c.id == backend, agents.c.backend == backend,
                    agents.c.archived_at.is_(None)).values(**agent_values)).rowcount != 1:
        raise ValueError("assistant_identity_unavailable")


def remove(conn: Connection, backend: str) -> None:
    reserve_write_lock(conn)
    label = conn.scalar(select(definitions.c.display_name).where(definitions.c.id == backend))
    if label is None:
        raise KeyError("assistant_not_found")
    now = _now()
    # Archive readers already know this metadata. Keep a named variant's own label;
    # neither historical identity is a usable target after backend retirement.
    c = agents.c
    archive = func.json_set(c.metadata_json, "$._avibe_archive.original_name",
                            case((c.id == backend, label), else_=c.name), "$._avibe_archive.was_enabled", 0)
    conn.execute(agents.update().where(c.backend == backend, c.archived_at.is_(None))
                 .values(enabled=0, archived_at=now, updated_at=now, metadata_json=archive))
    conn.execute(definitions.delete().where(definitions.c.id == backend))

    # Only deletion rewrites an explicit default. Pick after archiving the whole
    # backend so none of its variants can be the newly persisted default.
    from core.vibe_agents import VibeAgentStore

    default_name = VibeAgentStore._default_agent_name(conn)
    if default_name:
        retiring_default = conn.execute(select(agents).where(
            c.backend == backend, c.name == default_name,
        )).mappings().first()
        if retiring_default is not None:
            replacement = VibeAgentStore._archive_default_replacement(conn, VibeAgentStore._from_row(retiring_default))
            if replacement is None:
                raise ValueError("agent_no_default_replacement")  # roll back archive and removal together
            VibeAgentStore._write_default_agent_name(conn, replacement.name, now=now)
