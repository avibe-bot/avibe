"""1Password reference identities, projected metadata and request accounting.

No I/O with avault here. A list is reconciled only after *all* its pages/vaults
have arrived. Never build a Sealed out of a reference, even for a single field.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import json
import re
import time
from typing import Any
import unicodedata
import uuid

from sqlalchemy import func, select
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.engine import Connection

from storage.models import (
    state_meta, vault_operation_challenges, vault_requests, vault_secrets, vault_source_requests as counts,
    vault_source_vaults as vaults, vault_sources as accounts,
)

REFERENCE = "op-reference"
ENVELOPE_KEY = "vault.source."
FORGET_KEY = "vault.source-forget."
PAGE_SECONDS = 300
MISS_SECONDS = 60
# Leave room for interactive operations and other clients. Never gate use or a manual refresh.
AUTOMATIC_BUDGET = 800
SOURCE_ID = re.compile(r"[0-9a-f]{32}")
REMOTE_ID = re.compile(r"[a-z0-9]{26}")
FIELD = re.compile(r"[a-z][a-z0-9_]{0,63}")
CODES = frozenset({
    "unreachable", "limit", "member_limit", "busy", "memory_limit", "token_refused", "revoked", "vault_gone", "too_many_vaults",
    "not_found", "too_large", "failed", "agent_required", "helper_unavailable", "cannot_open", "wrong_kind", "not_to_file",
    "pipe_untrusted", "session_unavailable",
})


def is_source(row: dict) -> bool:
    # A predecessor can write a local value into a previously unsealed row.
    # Even before startup repair that value is never a source selector.
    return row.get("source") == REFERENCE and row.get("ciphertext") is None


def gone(row: dict) -> bool:
    if not is_source(row):
        return False
    from storage.vault_service import _public_meta
    return _public_meta(row.get("public_meta")).get("gone") is not False


def require_local(row: dict) -> dict:
    if is_source(row):
        from storage.vault_service import SourceError
        raise SourceError("wrong_kind")
    return row


@dataclass(frozen=True)
class SourceInput:
    envelope: dict = field(repr=False)
    vault_id: str
    item_id: str
    field_id: str

    def wire(self, name: str) -> dict:
        return {"name": name, "tier": "source", "source_envelope": self.envelope,
                "vault_id": self.vault_id, "item_id": self.item_id, "field_id": self.field_id}


def envelope(conn: Connection, source_id: str) -> dict:
    from storage.vault_service import SourceError, _public_meta
    value = _public_meta(conn.scalar(select(state_meta.c.value_json).where(state_meta.c.key == ENVELOPE_KEY + source_id)))
    if value.get("source") != source_id or value.get("domain") != "external-source":
        raise SourceError("cannot_open")
    return value


def fields_known(meta: dict) -> bool:
    return bool(meta.get("updated")) and meta.get("fields_updated") == meta["updated"]


def entries(row: dict, *, strict: bool = False) -> list[dict]:
    from storage.vault_service import SourceError, _public_meta
    meta = _public_meta(row.get("public_meta"))
    if gone(row) or not fields_known(meta):
        if strict:
            raise SourceError("not_found")
        return []
    return [{"name": row["name"] if item["name"] == meta.get("default_field") else f"{row['name']}.{item['name']}",
             "kind": "static", "protection": "standard", "field": item["name"], "field_id": fid}
            for fid, item in meta["field_map"].items() if not item["gone"]]


def field_metadata(row: dict) -> dict:
    from storage.vault_service import _public_meta
    meta = _public_meta(row.get("public_meta"))
    known = fields_known(meta)
    origin = {key: meta.get(key) for key in ("source_id", "vault_id", "vault_title", "item_id", "title", "category")}
    return {"name": row["name"], "kind": "static", "onepassword": {**origin, "fields_known": known},
            "fields": [e["field"] for e in entries(row)], "default_field": meta.get("default_field") if known else None,
            "field_types": meta.get("field_types", {}) if known else {}}


def capture(conn: Connection, row: dict, entry: dict) -> SourceInput:
    from storage.vault_service import SourceError, _public_meta
    meta = _public_meta(row["public_meta"])
    sealed = envelope(conn, meta["source_id"])
    if meta["vault_id"] not in sealed["vaults"] or gone(row):
        raise SourceError("not_found")
    return SourceInput(sealed, meta["vault_id"], meta["item_id"], entry["field_id"])


def _slug(title: str, fallback: str = "") -> str:
    plain = "".join(c for c in unicodedata.normalize("NFKD", title) if not unicodedata.combining(c))
    slug = re.sub("[^a-zA-Z0-9]+", "_", plain).strip("_") or fallback
    if slug and slug[0].isdigit():
        slug = (fallback or "item") + "_" + slug
    return slug[:64]


def _entry_name(entry: dict, hosts: list[str]) -> str:
    from core.avault_verification import _POSIX_STRIPPED_ENV_EXACT
    category = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", entry["category"])
    site = hosts[0].removeprefix("www.") if hosts else ""
    label = (_slug(entry["title"]) or _slug(site) or _slug(category, "item")).upper()
    if (label in _POSIX_STRIPPED_ENV_EXACT or label.startswith(("LD_", "DYLD_", "PYTHON", "BASH_FUNC_", "OP_", "NPM_CONFIG_"))
            or label in {"PATH", "NODE_OPTIONS", "NODE_PATH", "BASH_ENV", "RUBYOPT", "PERL5OPT", "LANG",
                         "LC_ALL", "LC_CTYPE", "SHELLOPTS", "BASHOPTS", "JAVA_TOOL_OPTIONS", "GIT_SSH_COMMAND",
                         "GIT_SSH", "GIT_EXTERNAL_DIFF", "GIT_PAGER", "GIT_ASKPASS", "PERL5LIB", "PROMPT_COMMAND",
                         "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY"}):
        return ("ONEPW_" + label)[:64]
    return label


def bulk_env_name(row: dict, entry: dict, *, env_from: bool) -> str:
    """Do not let a shared-vault writer supply arbitrary new variable names."""
    name, field = row["name"], entry["field"]
    if env_from and field in {"username", "password", "credential", "hostname", "port", "database", "url"}:
        return field.upper()
    if not env_from and entry["name"] == name:
        return name
    return f"ONEPW_{name}_{field.upper()}"


def _taken(conn: Connection) -> set[str]:
    taken = {name.lower() for name in conn.scalars(select(vault_secrets.c.name))}
    taken.update(name.lower() for name in conn.scalars(select(vault_requests.c.secret_name).where(
        vault_requests.c.request_type.in_(("provision", "temporary_provision")), vault_requests.c.status == "pending")) if name)
    return taken


def relinquish(conn: Connection, name: str, *, commit: bool = False) -> bool:
    """Only an explicit local create can move a tombstone off its reserved name."""
    row = conn.execute(select(vault_secrets).where(func.lower(vault_secrets.c.name) == name.lower())).mappings().first()
    if row is None or not gone(row):
        return False
    if commit:
        new = _claim(row["name"], _taken(conn))
        conn.execute(vault_secrets.update().where(vault_secrets.c.id == row["id"]).values(name=new))
    return True


def _retire(conn: Connection, name: str) -> None:
    from storage import vault_service as vs
    vs._expire_envelope_change(conn, name)
    conn.execute(vault_operation_challenges.delete().where(vault_operation_challenges.c.secret_name == name,
                                                         vault_operation_challenges.c.consumed_at.is_(None)))


def adopt_local_edits(conn: Connection) -> None:
    """An older writer may populate a local ciphertext. Split, never overwrite it.

    The old id, ACL and use history follow the local row. The remote entry gets
    a fresh identity, preserving the saved policy but no prior authorizations.
    """
    from storage import vault_service as vs
    c = vault_secrets.c
    candidates = select(vault_secrets).where(c.source == REFERENCE, c.ciphertext.is_not(None))
    for row in conn.execute(candidates).mappings().all():
        meta = vs._public_meta(row["public_meta"])
        local = {k: v for k, v in meta.items() if k not in {"source_id", "vault_id", "item_id", "vault_title", "title",
                                                           "category", "updated", "gone", "fields_updated", "field_map"}}
        if not conn.execute(vault_secrets.update().where(c.id == row["id"], c.source == REFERENCE,
                c.ciphertext.is_not(None), c.updated_at == row["updated_at"]).values(
                    source="manual", public_meta=json.dumps(local), updated_at=vs._next_updated_at(row["updated_at"]))).rowcount:
            continue
        _retire(conn, row["name"])
        if not meta.get("source_id") or not conn.scalar(select(accounts.c.source_id).where(accounts.c.source_id == meta["source_id"])):
            continue
        meta.pop("fields_updated", None)
        name = _claim(row["name"], _taken(conn))
        now = vs._now()
        rid = vs._id("sec")
        conn.execute(vault_secrets.insert().values(id=rid, source=REFERENCE, name=name, policy=row["policy"],
                     public_meta=json.dumps(meta), created_at=now, updated_at=now))
        _register(conn, meta["source_id"], [rid])


def _register(conn: Connection, sid: str, ids: list[str]) -> None:
    from storage import vault_service as vs
    from vibe.authorization import AuthorizationContext
    owner = conn.execute(select(accounts).where(accounts.c.source_id == sid)).mappings().one()
    if owner["connected_by"]:
        context = AuthorizationContext(subject=owner["connected_by"], organization_id=owner["organization_id"])
        for rid in ids:
            vs._register_created_secret_resource_policy(conn, rid, context)


def _claim(base: str, taken: set[str]) -> str:
    name = base
    i = 1
    while name.lower() in taken:
        i += 1
        suffix = f"_{i}"
        name = base[:64 - len(suffix)] + suffix
    taken.add(name.lower())
    return name


def store_fields(conn: Connection, before: dict, fields: list[dict]) -> None:
    from storage import vault_service as vs
    # Preserve edits to tags, description and policy while the item call was in flight.
    c = vault_secrets.c
    conn.execute(vault_secrets.update().where(c.id == before["id"]).values(updated_at=c.updated_at))
    row = vs._require_row(conn, before["name"])
    meta = vs._public_meta(row["public_meta"])
    old = vs._public_meta(before["public_meta"])
    if row["id"] != before["id"] or not is_source(row) or any(
        meta[k] != old[k] for k in ("source_id", "vault_id", "item_id", "updated")
    ):
        raise vs.SourceError("not_found")
    by_id = meta.setdefault("field_map", {})
    taken = {f["name"] for f in by_id.values()}
    for f in by_id.values():
        f["gone"] = True
    for f in fields:
        fid = f["id"]
        kind = f["type"]
        if fid not in by_id:
            # Random custom ids are not labels, even if they consist of lowercase letters.
            base = fid if FIELD.fullmatch(fid) and not REMOTE_ID.fullmatch(fid) else _slug(f["title"], "field").lower()
            by_id[fid] = {"name": _claim("totp" if kind == "Totp" else base, taken)}
        by_id[fid].update(gone=False, type=kind, empty=f["empty"])
    # Built-in field ids observed for Login, ApiCredentials and SshKey only.
    meta["default_field"] = next((by_id[fid]["name"] for fid in ("password", "credential", "private_key")
                                  if fid in by_id and not by_id[fid]["gone"]), None)
    meta["field_types"] = {f["name"]: "totp" for f in by_id.values() if not f["gone"] and f["type"] == "Totp"}
    meta["fields_updated"] = meta["updated"]
    conn.execute(vault_secrets.update().where(c.id == row["id"]).values(
        public_meta=json.dumps(meta), updated_at=vs._next_updated_at(row["updated_at"])))


def record_cost(conn: Connection, source_id: str, amount: int) -> None:
    if not amount:
        return
    hour = int(time.time()) // 3600
    conn.execute(insert(counts).values(source_id=source_id, utc_hour=hour, requests=amount).on_conflict_do_update(
        index_elements=[counts.c.source_id, counts.c.utc_hour], set_={"requests": counts.c.requests + amount}))


def automatic_budget_available(source_id: str):
    hour = int(time.time()) // 3600
    return select(func.coalesce(func.sum(counts.c.requests), 0) < AUTOMATIC_BUDGET).where(
        counts.c.source_id == source_id, counts.c.utc_hour > hour - 24)


def begin_look(conn: Connection, source_id: str, reason: str) -> str | None:
    """Reserve a directory refresh. Opening individual entries never moves its clock."""
    now = int(time.time())
    c = accounts.c
    where = c.source_id == source_id
    if reason != "manual":
        cutoff = now - (PAGE_SECONDS if reason == "page" else MISS_SECONDS)
        where &= (c.last_look <= cutoff) & automatic_budget_available(source_id).scalar_subquery()
    # Atomic across CLI, web and controller. A slow old response must not roll a newer look back.
    look = uuid.uuid4().hex
    changed = conn.execute(accounts.update().where(where).values(last_look=now, look_id=look))
    return look if changed.rowcount else None


def summaries(conn: Connection, *, user_context: Any = None) -> list[dict]:
    from storage import vault_service as vs
    context = vs.resolve_resource_access_context(user_context)
    visible = None
    if not context.is_instance_owner:
        from collections import Counter
        visible = Counter((s["onepassword"]["source_id"], s["onepassword"]["vault_id"])
                          for s in vs.list_secrets(conn, user_context=context) if is_source(s))
    grouped = {}
    for v in conn.execute(select(vaults).order_by(vaults.c.vault_id)).mappings():
        sid, vid = v["source_id"], v["vault_id"]
        if visible is not None and not visible[sid, vid]:
            continue
        grouped.setdefault(sid, []).append({"id": vid, "title": v["title"], "state": v["state"],
                                            "content_version": v["content_version"],
                                            "active_items": v["active_items"] if visible is None else visible[sid, vid]})
    result = []
    for a in conn.execute(select(accounts).order_by(accounts.c.connected_at, accounts.c.source_id)).mappings():
        if a["source_id"] not in grouped:
            continue
        item = {k: a[k] for k in ("source_id", "last_look", "last_code")}
        item["vaults"] = grouped[a["source_id"]]
        if a["retry_until"]:
            item["retry_after_secs"] = max(0, a["retry_until"] - int(time.time()))
        result.append(item)
    return result


def _rows(conn: Connection, sid: str):
    from storage.vault_service import _public_meta
    for row in conn.execute(select(vault_secrets).where(vault_secrets.c.source == REFERENCE,
                                                        vault_secrets.c.ciphertext.is_(None))).mappings():
        meta = _public_meta(row["public_meta"])
        if meta.get("source_id") == sid:
            yield dict(row), meta


def reconcile(conn: Connection, sid: str, changes: dict[str, dict | None], *, replaces: str | None = None) -> None:
    """Caller holds the writer. None marks a bound but missing vault; absent means unchanged."""
    from storage import vault_service as vs
    adopt_local_edits(conn)
    existing = {(m["vault_id"], m["item_id"]): (r, m) for r, m in _rows(conn, replaces or sid)}
    incoming = {(vid, e["id"]): e for vid, data in changes.items() if data for e in data["entries"]}
    # A move may become visible as a copy before the original disappears.
    # Never wait for removal to set the approval floor on a new identity.
    ask_titles = {m["title"] for r, m in existing.values() if vs._secret_always_ask(r)}
    for key, (row, meta) in existing.items():
        if not replaces and key[0] not in changes:
            continue
        entry = incoming.get(key)
        if entry and vs._secret_always_ask(row):
            ask_titles.add(entry["title"])
        if not replaces and entry is None and meta["gone"]:
            continue
        if replaces or not entry or entry["updated"] != meta["updated"]:
            _retire(conn, row["name"])
        if replaces or meta["gone"] or not entry or entry["updated"] != meta["updated"]:
            meta.pop("fields_updated", None)
        meta.update(source_id=sid, gone=entry is None)
        if entry:
            meta.update(title=entry["title"], category=entry["category"], updated=entry["updated"],
                        vault_title=changes[key[0]]["title"])
        if meta != vs._public_meta(row["public_meta"]):
            conn.execute(vault_secrets.update().where(vault_secrets.c.id == row["id"]).values(
                public_meta=json.dumps(meta), updated_at=vs._next_updated_at(row["updated_at"])))
    taken = _taken(conn)
    now = vs._now()
    new_rows = []
    for (vid, iid), entry in incoming.items():
        if (vid, iid) in existing:
            continue
        title = entry["title"]
        policy = vs._normalize_fetch_policy({"allowed_hosts": entry["hosts"]})
        name = _claim(_entry_name(entry, policy.get("allowed_hosts", [])), taken)
        if title in ask_titles:
            policy["always_ask"] = True
        meta = dict(source_id=sid, vault_id=vid, vault_title=changes[vid]["title"], item_id=iid,
                    title=title, category=entry["category"], updated=entry["updated"], gone=False)
        new_rows.append(dict(id=vs._id("sec"), name=name, source=REFERENCE, kind="static", protection="standard",
                             public_meta=json.dumps(meta), policy=json.dumps(policy), created_at=now, updated_at=now))
    if new_rows:
        conn.execute(vault_secrets.insert(), new_rows)
        _register(conn, sid, [r["id"] for r in new_rows])
    for vid, data in changes.items():
        if data is None:
            conn.execute(vaults.update().where(vaults.c.source_id == sid, vaults.c.vault_id == vid).values(
                state="gone", content_version=None, active_items=0))
            continue
        values = dict(title=data["title"], content_version=data["content_version"], state="active", active_items=len(data["entries"]))
        conn.execute(insert(vaults).values(source_id=sid, vault_id=vid, **values).on_conflict_do_update(
            index_elements=[vaults.c.source_id, vaults.c.vault_id], set_=values))


def remove(conn: Connection, sid: str) -> None:
    from storage import vault_service as vs
    adopt_local_edits(conn)
    if not conn.execute(accounts.delete().where(accounts.c.source_id == sid)).rowcount:
        raise vs.SourceError("not_found")
    for row, _ in list(_rows(conn, sid)):
        vs._delete_secret_row(conn, row, reason="source_disconnected")
    conn.execute(vaults.delete().where(vaults.c.source_id == sid))
    conn.execute(state_meta.delete().where(state_meta.c.key == ENVELOPE_KEY + sid))
    conn.execute(state_meta.insert().values(key=FORGET_KEY + sid, value_json="{}", updated_at=vs._now()))
