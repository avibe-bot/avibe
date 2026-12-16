from __future__ import annotations

import hashlib
import json
import sqlite3
from pathlib import Path
from typing import Any, Iterable, Optional

from modules.agents.native_sessions.opencode import OpenCodeNativeSessionProvider

PROJECT_CONFIG_NAMES = (
    "opencode.json",
    "opencode.jsonc",
    ".opencode/opencode.json",
    ".opencode/opencode.jsonc",
)


class OpenCodeV2CredentialReadError(RuntimeError):
    pass


def read_v2_credential_metadata_sync(
    db_path: Path | None = None,
    *,
    strict: bool = False,
) -> list[dict[str, Any]]:
    path = db_path or OpenCodeNativeSessionProvider.default_db_path()
    if not path.is_file():
        return []
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=1.0)
        try:
            has_table = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='credential' LIMIT 1"
            ).fetchone()
            if not has_table:
                return []
            cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(credential)").fetchall()}
            if not {"id", "integration_id", "active"}.issubset(cols):
                if strict:
                    raise OpenCodeV2CredentialReadError("OpenCode V2 credential table schema is unsupported")
                return []
            select_cols = ["id", "integration_id", "active"] + [
                c for c in ("connector_id", "method_id", "time_created") if c in cols
            ]
            select_exprs = list(select_cols)
            if "value" in cols:
                select_cols.append("auth_type")
                select_exprs.append(
                    "CASE WHEN json_valid(value) THEN COALESCE(json_extract(value, '$.type'), '') ELSE '' END"
                )
            rows = conn.execute(
                f"SELECT {', '.join(select_exprs)} FROM credential ORDER BY id ASC LIMIT 513"
            ).fetchall()
            if len(rows) > 512:
                if strict:
                    raise OpenCodeV2CredentialReadError(
                        "OpenCode V2 credential table exceeds 512-row metadata read limit"
                    )
                rows = rows[:512]
            raw_items = [dict(zip(select_cols, raw)) for raw in rows]

            # Mirror OpenCode 2.x Credential.all: rows order by
            # (active ASC, time_created ASC, id ASC) with SQLite NULL < 0 < 1,
            # and the last row per non-empty integration_id is the active login.
            def _active_rank(raw_active: Any) -> int:
                if raw_active is None:
                    return 0
                return 2 if bool(raw_active) else 1

            by_integration: dict[str, list[dict[str, Any]]] = {}
            for item in raw_items:
                iid = str(item.get("integration_id") or "").strip()
                if iid:
                    by_integration.setdefault(iid, []).append(item)
            selected_ids: set[str] = set()
            for group in by_integration.values():
                winner = max(
                    group,
                    key=lambda it: (
                        _active_rank(it.get("active")),
                        it.get("time_created") if isinstance(it.get("time_created"), (int, float)) else -1,
                        str(it.get("id") or ""),
                    ),
                )
                winner_id = str(winner.get("id") or "")
                if winner_id:
                    selected_ids.add(winner_id)
            return [
                {
                    "id": str(item.get("id") or ""),
                    "integration_id": str(item.get("integration_id") or ""),
                    "active": bool(
                        str(item.get("integration_id") or "").strip()
                        and str(item.get("id") or "") in selected_ids
                    ),
                    "connector_id": str(item.get("connector_id") or ""),
                    "method_id": str(item.get("method_id") or ""),
                    "auth_type": str(item.get("auth_type") or "").strip().lower(),
                }
                for item in raw_items
            ]
        finally:
            conn.close()
    except sqlite3.Error as exc:
        if strict:
            raise OpenCodeV2CredentialReadError(
                f"Failed to read OpenCode V2 credential metadata: {exc}"
            ) from exc
        return []


def has_active_v2_credential(
    provider_id: str,
    *,
    db_path: Path | None = None,
    strict: bool = False,
) -> bool:
    pid = str(provider_id or "").strip()
    if not pid:
        return False
    return any(
        row.get("active") and str(row.get("integration_id") or "").strip() == pid
        for row in read_v2_credential_metadata_sync(db_path=db_path, strict=strict)
    )


def v2_credential_auth_modes(rows: Iterable[dict[str, Any]]) -> dict[str, str]:
    modes: dict[str, str] = {}
    for row in rows:
        iid = str(row.get("integration_id") or "").strip()
        if not iid or not row.get("active"):
            continue
        auth_type = str(row.get("auth_type") or "").strip().lower()
        connector = str(row.get("connector_id") or "").strip().lower()
        method = str(row.get("method_id") or "").strip().lower()
        if auth_type in {"key", "api"}:
            mode = "api"
        elif auth_type == "oauth":
            mode = "oauth"
        elif connector in {"key", "api"} or method in {"key", "api"}:
            mode = "api"
        elif connector or method:
            mode = "oauth"
        else:
            mode = "api"
        modes.setdefault(iid, mode)
    return modes


def v2_credential_metadata_digest(db_path: Path | None = None) -> Optional[str]:
    rows = read_v2_credential_metadata_sync(db_path=db_path)
    if not rows:
        return None
    canonical = [(r["id"], r["integration_id"], r["active"], r["connector_id"], r["method_id"]) for r in rows]
    return hashlib.sha256(json.dumps(canonical, separators=(",", ":")).encode("utf-8")).hexdigest()
