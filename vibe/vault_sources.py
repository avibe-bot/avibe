"""The 1Password wire. No generic unseal, SDK text or blind-box persistence."""
from __future__ import annotations

import base64
import json
import logging
import os
import secrets
import time
from typing import Any, Callable

from sqlalchemy import case, func, select
from sqlalchemy.engine import Engine

from core.citations import clean_title
from storage import vault_crypto, vault_service as vs, vault_sources as store
from storage.models import state_meta, vault_secrets, vault_sources as accounts, vault_source_vaults as vaults
from vibe.avault_agent import AvaultAgentAuthorizationRequiredError, AvaultAgentError, KEYCHAIN_AUTHORIZATION_REQUIRED_CODE

log = logging.getLogger(__name__)
SourceError = vs.SourceError


def _require(ok: Any, code: str = "failed") -> None:
    if not ok:
        raise SourceError(code)


def _number(n: Any) -> bool:
    return type(n) is int and 0 <= n <= 2**63 - 1


def _id(sid: Any) -> str:
    _require(isinstance(sid, str) and store.SOURCE_ID.fullmatch(sid))
    return sid


def _available() -> None:
    # Local list/search must stay independent of the server and agent manager.
    from vibe import api
    _require(api.avault_supports_onepassword(), "helper_unavailable")


def _exchange(engine: Engine, ids: set[str], payload: dict, *, initial_list: bool = False) -> dict:
    """Busy alone proves refusal before source admission or any handoff."""
    if os.name == "nt":
        return _windows_exchange(engine, ids, payload, initial_list=initial_list)
    for delay in (2, 4):
        try:
            return _exchange_once(engine, ids, payload)
        except SourceError as exc:
            if exc.code != "busy":
                raise
        time.sleep(delay)
        if payload["type"] == "source.connect":
            _require(int(time.time()) < payload["approval"]["expires_at_unix"])
        if not payload["type"].startswith("source."):
            _require_current_sources(engine, payload)
    return _exchange_once(engine, ids, payload)


def _session(request: dict) -> dict:
    from vibe.internal_client import windows_source_session_sync

    # The service charges launch frames even if the caller disappears.
    return _unwrap(request, windows_source_session_sync(request))


def _windows_exchange(engine: Engine, ids: set[str], payload: dict, *, initial_list: bool = False) -> dict:
    from vibe import windows_source as wire

    op = payload["type"]
    if op == "source.forget":
        return _session(payload)
    if op == "source.connect":
        # Taking the protected receiver is single-use, including on failure.
        return _session(dict(payload, generation=wire.verified_pair().launch.sha256))
    if op not in {"source.list", "source.item", "source.status", "deliver.run", "deliver.fetch", "totp"}:
        raise SourceError("not_to_file" if op == "deliver.inject" else "wrong_kind")
    _require(not payload.get("grant_id"), "wrong_kind")
    starts = []
    for attempt in range(2):
        for delay in (0, 2, 4):
            if delay:
                time.sleep(delay)
            once = {}
            try:
                pair = wire.verified_pair()
                if not op.startswith("source."):
                    _require(_require_current_sources(engine, payload) == ids, "not_found")
                # Initial lists run on the session just opened by connect. The
                # candidate is not committed yet, so it must not be restarted.
                if not initial_list:
                    for sid in sorted(ids):
                        launch = _session(dict(type="source.ensure", source_id=sid, generation=pair.launch.sha256))
                        if launch.get("once") is not None:
                            once[sid] = _id(launch["once"])
                            starts.append(sid)
                frame = wire.exchange(pair, payload, once=once)
                _record_costs(engine, ids, frame)
                result = _unwrap(payload, frame)
                break
            except SourceError as exc:
                if exc.code != "busy" or delay == 4:
                    raise
            finally:
                for sid, suffix in once.items():
                    try:
                        _session(dict(type="source.release", source_id=sid, once=suffix))
                    except SourceError:
                        # A lost cleanup acknowledgement cannot undo a handoff.
                        log.warning("Could not confirm private source helper exit")
        if op != "totp" or "next_period" not in result:
            if starts:
                result["one_shot_sources"] = starts
            return result
        end = result["next_period"]
        _require(not attempt and set(result) == {"next_period"} and _number(end))
        wait = end - time.time()
        _require(wait <= 60)
        # No connection, helper lease or service lock spans this cancellable wait.
        time.sleep(max(0.0, wait + 0.025))
        payload = dict(payload, after_wait=True)
    raise SourceError("failed")


def _exchange_once(engine: Engine, ids: set[str], payload: dict) -> dict:
    """Meter each frame before unwrapping it. Never forward provider text."""
    from vibe import api
    _available()
    manager = api._avault_agent_manager()
    try:
        manager.ensure_current_binary(on_mismatch=api._fail_closed_resident_agent_after_release_failure)
        timeout = None if payload["type"] == "deliver.run" else 180
        frame = manager.direct_client(timeout=timeout).request_frame(payload)
    except AvaultAgentAuthorizationRequiredError:
        raise api._avault_authorization_required(KEYCHAIN_AUTHORIZATION_REQUIRED_CODE) from None
    except (AvaultAgentError, OSError):
        raise SourceError("agent_required") from None
    except ValueError:
        raise SourceError("failed") from None
    _record_costs(engine, ids, frame)
    return _unwrap(payload, frame)


def _record_costs(engine: Engine, ids: set[str], frame: dict) -> None:
    costs = frame.get("requests_by_source")
    if not isinstance(costs, dict) and len(ids) == 1:
        costs = {next(iter(ids)): frame.get("requests")}
    if isinstance(costs, dict):
        try:
            with engine.begin() as conn:
                for sid in ids:
                    if _number(costs.get(sid)):
                        store.record_cost(conn, sid, costs[sid])
        except Exception:
            # Never turn a completed non-idempotent delivery into a retry.
            log.warning("Could not record source request count")


def _unwrap(payload: dict, frame: dict) -> dict:
    from vibe import api

    if frame.get("ok") is not True:
        statuses = frame.get("statuses")
        if isinstance(statuses, list):
            log.info("Source HTTP statuses: %s", [n for n in statuses[:8] if type(n) is int and 100 <= n <= 599])
        code = frame.get("code")
        if code == KEYCHAIN_AUTHORIZATION_REQUIRED_CODE:
            raise api._avault_authorization_required(KEYCHAIN_AUTHORIZATION_REQUIRED_CODE)
        if not payload["type"].startswith("source."):
            if code == "delivery_failed":
                # Only this discriminator carries the ordinary local delivery
                # error. Never classify grants from a provider or unknown frame.
                detail = frame.get("error")
                verb = payload["type"].removeprefix("deliver.")
                if isinstance(detail, str) and detail:
                    if payload.get("grant_id") and api._avault_agent_error_is_missing_grant(detail, verb=verb):
                        raise api.AvaultPreHandoffError("grant is missing or expired")
                    raise api.AvaultError(detail)
            if not isinstance(code, str) or code not in store.CODES:
                raise api.AvaultError("avault agent request failed")
        if not isinstance(code, str) or frame.get("ok") is not False:
            code = "failed"
        retry = frame.get("retry_after_secs")
        raise SourceError(code, retry if _number(retry) else None, operation=payload["type"])
    result = frame.get("result")
    _require(isinstance(result, dict))
    return result


def has_sources(inputs: list[dict]) -> bool:
    return any(isinstance(s["envelope"], store.SourceInput) for s in inputs)


def _require_current_sources(engine: Engine, payload: dict) -> set[str]:
    inputs = payload.get("secrets") or [payload.get("auth", payload)]
    if not payload.get("grant_id"):
        _require(not any(s.get("tier") == "protected" for s in inputs), "wrong_kind")
        payload.pop("grant_id", None)
    current = {}
    with engine.connect() as conn, conn.begin_nested():
        for s in inputs:
            if s.get("tier") == "source":
                sid = s["source_envelope"]["source"]
                if sid not in current:
                    current[sid] = store.envelope(conn, sid)
                _require(current[sid] == s["source_envelope"], "not_found")
    return set(current)


def deliver(payload: dict) -> dict:
    """Send only after ordinary Standard policy and grant checks. No standalone fallback."""
    from vibe import api
    engine = api._vault_engine()
    return _exchange(engine, _require_current_sources(engine, payload), payload)


def _read_title(row: dict) -> None:
    # Shared-vault labels reach approval cards. Clean before naming or storing,
    # never altering the opaque ids used for access and delivery.
    _require(isinstance(row.get("title"), str))
    row["title"] = clean_title(row["title"])


def _remote_rows(rows: Any, *, field: bool = False) -> list[dict]:
    _require(isinstance(rows, list))
    seen = set()
    for row in rows:
        _require(isinstance(row, dict))
        rid = row.get("id")
        _require(isinstance(rid, str) and rid and rid not in seen)
        _require(len(rid.encode()) <= 128 if field else store.REMOTE_ID.fullmatch(rid))
        seen.add(rid)
    return rows


def _listing(engine: Engine, sealed: dict, vid: str, *, initial: bool = False) -> dict:
    data = _exchange(engine, {sealed["source"]}, {"type": "source.list", "envelope": sealed, "vault_id": vid},
                     initial_list=initial)
    _require(_number(data.get("content_version")))
    _read_title(data)
    for entry in _remote_rows(data.get("entries")):
        _read_title(entry)
        _require(all(isinstance(entry.get(k), str) for k in ("category", "updated")) and entry["updated"])
        _require(isinstance(entry.get("hosts"), list) and all(isinstance(h, str) for h in entry["hosts"]))
    return data


def _challenge_key(sid: str) -> str:
    return "vault.source-challenge." + sid


def _target(data: dict) -> tuple[str, str | None]:
    _require(isinstance(data, dict))
    sid = _id(data.get("source_id"))
    old = data.get("replace_source_id")
    if old is not None:
        _require(_id(old) != sid)
    return sid, old


def challenge(engine: Engine, data: dict, *, user_context: Any, binding: str) -> dict:
    from vibe import api
    vs.require_instance_owner_access(user_context=user_context)
    sid, old = _target(data)
    _require(binding and not set(data) - {"source_id", "replace_source_id"})
    _available()
    if os.name != "nt":
        key = api.avault_agent_pubkey()
    nonce = base64.b64encode(secrets.token_bytes(32)).decode("ascii")
    now = int(time.time())
    end = now + 300
    record = dict(nonce=nonce, expires_at_unix=end, binding=binding, replaces=old)
    if os.name == "nt":
        from vibe.windows_source import verified_pair
        key = _session(dict(type="source.challenge", source_id=sid, approval=dict(nonce=nonce, expires_at_unix=end),
                            binding=binding, replaces=old, generation=verified_pair().launch.sha256))
    with engine.begin() as conn:
        c = state_meta.c
        valid = case((func.json_valid(c.value_json), c.value_json), else_="{}")
        conn.execute(state_meta.delete().where(c.key.op("GLOB")(_challenge_key("*")),
                     (c.key == _challenge_key(sid)) | (func.json_extract(valid, "$.expires_at_unix") <= now)))
        _require(not conn.scalar(select(accounts.c.source_id).where(accounts.c.source_id == sid)))
        _require(not conn.scalar(select(state_meta.c.key).where(state_meta.c.key == store.FORGET_KEY + sid)))
        if old:
            _require(conn.scalar(select(accounts.c.source_id).where(accounts.c.source_id == old)), "not_found")
        conn.execute(state_meta.insert().values(key=_challenge_key(sid), value_json=json.dumps(record), updated_at=vs._now()))
    return {"ok": True, "public_key": key["public_key"], "fingerprint": key["fingerprint"],
            "nonce": nonce, "expires_at_unix": end}


def _forget(engine: Engine, sid: str) -> None:
    reply = _exchange(engine, {sid}, {"type": "source.forget", "source_id": sid})
    _require(reply.get("forgotten") is True)
    with engine.begin() as conn:
        conn.execute(state_meta.delete().where(state_meta.c.key == store.FORGET_KEY + sid))


def recover(engine: Engine) -> None:
    """Once at service startup. No probes: just local repairs and outstanding forget acknowledgements."""
    with engine.begin() as conn:
        store.adopt_local_edits(conn)
        pending = list(conn.scalars(select(state_meta.c.key).where(state_meta.c.key.startswith(store.FORGET_KEY))))
    for key in pending:
        sid = key[len(store.FORGET_KEY):]
        if store.SOURCE_ID.fullmatch(sid):
            _discard(engine, sid)


def _discard(engine: Engine, sid: str) -> None:
    try:
        _forget(engine, sid)
    except Exception:
        # The swap already committed (or the new candidate never stood). Do not replay it.
        log.warning("Could not forget retired source in resident agent")


def _publish_inventory_update() -> None:
    # Reuse the bridged invalidation, never broadcast a vault name or source id.
    from vibe import api
    api._publish_vaults_updated(scope="secret")


def connect(engine: Engine, data: dict, *, user_context: Any, binding: str) -> dict:
    context = vs.require_instance_owner_access(user_context=user_context)
    sid, old = _target(data)
    _require(binding and not set(data) - {"source_id", "replace_source_id", "blind_box", "approval"})
    box, approval = data.get("blind_box"), data.get("approval")
    _require(isinstance(box, dict) and set(box) == {"scheme", "enc", "ct"} and all(isinstance(v, str) for v in box.values()))
    _require(isinstance(approval, dict) and set(approval) == {"nonce", "expires_at_unix"})
    _require(_number(approval["expires_at_unix"]) and int(time.time()) < approval["expires_at_unix"] <= int(time.time()) + 300)
    with engine.begin() as conn:
        key = state_meta.c.key == _challenge_key(sid)
        raw = conn.scalar(select(state_meta.c.value_json).where(key))
        _require(raw and json.loads(raw) == {**approval, "binding": binding, "replaces": old})
        _require(conn.execute(state_meta.delete().where(key, state_meta.c.value_json == raw)).rowcount == 1)
        _require(not conn.scalar(select(accounts.c.source_id).where(accounts.c.source_id == sid)))
    request = dict(type="source.connect", source_id=sid, blind_box=box, approval=approval)
    if os.name == "nt":
        request.update(binding=binding, replaces=old)
    try:
        result = _exchange(engine, {sid}, request)
    except Exception:
        if os.name == "nt":
            _discard(engine, sid)
        raise
    try:
        sealed = result.get("envelope")
        ids = sorted(v["id"] for v in _remote_rows(result.get("vaults")))
        _require(0 < len(ids) <= 64 and result.get("source_id") == sid and isinstance(sealed, dict))
        scheme = "machine-dpapi-aesgcm-v1" if os.name == "nt" else "machine-aesgcm-v1"
        expected = dict(v=1, domain="external-source", provider="onepassword", scheme=scheme, source=sid, vaults=ids)
        _require(set(sealed) == set(expected) | {"ciphertext", "nonce", "wrap_meta"})
        _require(all(sealed[k] == v for k, v in expected.items()))
        _require(all(isinstance(sealed[k], str) and sealed[k] for k in ("ciphertext", "nonce", "wrap_meta")))
        changes = {vid: _listing(engine, sealed, vid, initial=True) for vid in ids}
        now = int(time.time())
        with engine.begin() as conn:
            conn.execute(accounts.insert().values(source_id=sid, connected_by=context.subject or "",
                                                  organization_id=context.organization_id, connected_at=now, last_look=now))
            conn.execute(state_meta.insert().values(key=store.ENVELOPE_KEY + sid, value_json=json.dumps(sealed), updated_at=vs._now()))
            store.reconcile(conn, sid, changes, replaces=old)
            if old:
                store.remove(conn, old)
            summary = next(a for a in store.summaries(conn, user_context=context) if a["source_id"] == sid)
    except Exception:
        _discard(engine, sid)
        raise
    _publish_inventory_update()
    if old:
        _discard(engine, old)
    return {"ok": True, "source": summary}


def disconnect(engine: Engine, sid: str, *, user_context: Any) -> dict:
    vs.require_instance_owner_access(user_context=user_context)
    _id(sid)
    with engine.begin() as conn:
        store.remove(conn, sid)
    _publish_inventory_update()
    _discard(engine, sid)
    return {"ok": True}


def _look(engine: Engine, sid: str, reason: str) -> bool:
    """True only when this look committed an inventory or connection status change."""
    with engine.begin() as conn:
        look = store.begin_look(conn, sid, reason)
        if not look:
            return False
        where = (accounts.c.source_id == sid) & (accounts.c.look_id == look)
        # Compare absolute deadlines, not the countdown returned by summaries().
        previous = conn.execute(select(accounts.c.last_code, accounts.c.retry_until).where(where)).one()
        current = {v["vault_id"]: v for v in conn.execute(select(vaults).where(vaults.c.source_id == sid)).mappings()}
    try:
        with engine.connect() as conn:
            sealed = store.envelope(conn, sid)
        status = _exchange(engine, {sid}, dict(type="source.status", envelope=sealed, probe=True))
        rows = _remote_rows(status.get("vaults"))
        _require([v["id"] for v in rows] == sealed["vaults"] == sorted(current))
        changes = {}
        for row in rows:
            vid = row["id"]
            if row.get("gone") is True:
                if current[vid]["state"] != "gone":
                    changes[vid] = None
            else:
                _require(_number(row.get("content_version")))
                if row["content_version"] != current[vid]["content_version"]:
                    changes[vid] = _listing(engine, sealed, vid)
        with engine.begin() as conn:
            if not conn.execute(accounts.update().where(where).values(last_code=None, retry_until=None, look_id=None)).rowcount:
                return False
            if changes:
                store.reconcile(conn, sid, changes)
        return bool(changes) or previous != (None, None)
    except Exception as exc:
        from vibe import api
        code = exc.code if isinstance(exc, SourceError) else "failed"
        if isinstance(exc, api.AvaultAuthorizationRequiredError):
            code = "avault_authorization_required"
        retry = exc.retry_after_secs if isinstance(exc, SourceError) else None
        deadline = int(time.time()) + retry if retry is not None else None
        with engine.begin() as conn:
            updated = conn.execute(accounts.update().where(where).values(last_code=code, look_id=None, retry_until=deadline))
        return updated.rowcount == 1 and previous != (code, deadline)


def sync(engine: Engine, *, reason: str, user_context: Any = None) -> dict:
    _require(reason in {"manual", "page", "miss"})
    if reason == "manual" and not vs.resolve_resource_access_context(user_context).is_instance_owner:
        reason = "miss"
    with engine.connect() as conn:
        sources = store.summaries(conn, user_context=user_context)
    changed = False
    for account in sources:
        if _look(engine, account["source_id"], reason):
            changed = True
    if changed:
        _publish_inventory_update()
    with engine.connect() as conn:
        return {"ok": True, "sources": store.summaries(conn, user_context=user_context)}


def search(engine: Engine, *, query: str | None, open_writer: Callable[[], Engine], load_fields: bool,
           **filters: Any) -> list[dict]:
    """CLI only: try all local metadata first. Titles are never delivery selectors."""
    def local_matches() -> list[dict]:
        with engine.connect() as conn:
            return vs.list_secrets(conn, query=query, **filters)

    rows = local_matches()
    if not query:
        return rows
    writer = None
    if not rows:
        with engine.connect() as conn:
            if not conn.scalar(select(accounts.c.source_id).limit(1)):
                return rows
        writer = open_writer()
        sync(writer, reason="miss")
        rows = local_matches()
    if load_fields and any(row["name"] == query and store.is_source(row) and not row["onepassword"]["fields_known"]
                           for row in rows):
        prepare(writer or open_writer(), [query])
        rows = local_matches()
    return rows


def prepare_selection(engine: Engine, selector: dict | None, *, name: str = "", user_context: Any = None) -> None:
    normalized = vs._source_selector_payload(selector)
    refs = [vs._parse_env_selector(spec)[1] for spec in normalized.get("env", [])]
    refs.extend(normalized.get("env_from", []))
    if name:
        refs.append(name)
    prepare(engine, refs, tags=normalized.get("tags"), user_context=user_context)


def prepare(engine: Engine, refs: list[str], *, tags: list[str] | None = None, user_context: Any = None,
            opening: bool = False) -> None:
    """Demand load before opening delivery/approval transactions; never on a bulk list."""
    names = {ref.split(".", 1)[0] for ref in refs if vault_crypto.is_valid_secret_name(ref.split(".", 1)[0])}
    with engine.connect() as conn:
        if not conn.scalar(select(accounts.c.source_id).limit(1)):
            return
        c = vault_secrets.c
        matches = conn.execute(select(c.name, c.source, c.public_meta, c.ciphertext.is_not(None).label("has_value"))
                               .where(c.name.in_(names))).mappings()
        missing = names.difference(r["name"] for r in matches if r["has_value"] or not store.gone(r))
    if missing:
        sync(engine, reason="miss", user_context=user_context)
    with engine.connect() as conn:
        if tags:
            for row in vs.list_secrets(conn, user_context=user_context):
                if store.is_source(row) and set(tags).intersection(row["tags"]):
                    names.add(row["name"])
        candidates = [r["name"] for r in conn.execute(select(c.name, c.source, c.public_meta).where(
            c.source == store.REFERENCE, c.ciphertext.is_(None), c.name.in_(names))).mappings() if not store.gone(r)]
    for name in candidates:
        with engine.connect() as conn:
            before = vs.require_secret_access(conn, name, user_context=user_context)
            meta = vs._public_meta(before["public_meta"])
            if not store.is_source(before) or store.fields_known(meta):
                continue
            sealed = store.envelope(conn, meta["source_id"])
            if opening and not vs.resolve_resource_access_context(user_context).is_instance_owner:
                _require(conn.scalar(store.automatic_budget_available(meta["source_id"])), "member_limit")
        result = _exchange(engine, {meta["source_id"]}, dict(type="source.item", envelope=sealed,
                           vault_id=meta["vault_id"], item_id=meta["item_id"]))
        fields = _remote_rows(result.get("fields"), field=True)
        for f in fields:
            _read_title(f)
            _require(isinstance(f.get("type"), str) and type(f.get("empty")) is bool)
        with engine.begin() as conn:
            store.store_fields(conn, before, fields)
