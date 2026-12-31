"""Name the human behind a Chat message on an Organization instance.

A ``messages`` row records *which principal* wrote it -- ``author_id`` is
``local`` for a loopback browser and ``remote:<OIDC sub>`` for a
Cloud-authenticated one -- but no column holds anything a reader recognises. On
a personal instance that is enough: every human row is the owner. On an
organization instance several people share one transcript, so a bubble with no
name cannot be attributed.

The only human-readable identity this machine holds for a subject is the email
Cloud stored in ``remote_access_authorizations`` -- the same source Show Pages
read. Resolution happens here, read-side, and only the *label* (the email's
local part) is written onto a payload: the address itself never leaves this
module, so a transcript that is later shared or exported carries a display name
rather than a mailbox.

Attaching at payload-shaping time rather than at each HTTP surface is what
makes a row keep its sender between the ``message.new`` event and the reload
that follows: both go through ``storage.messages_service``.
"""

from __future__ import annotations

import logging
import json
from typing import Any, Iterable

from sqlalchemy import select
from sqlalchemy.engine import Connection

from storage.models import remote_access_authorizations

logger = logging.getLogger(__name__)

REMOTE_PRINCIPAL_PREFIX = "remote:"
SENDER_LABEL_FIELD = "sender_label"


def organization_instance_id() -> str | None:
    """The paired Instance whose members a transcript here may be named after.

    ``None`` on a personal instance, on an unpaired one, and whenever the config
    cannot be read -- each of which means there is no organization directory to
    resolve a sender against, not a failed transcript request.

    Returning the id rather than a yes/no is what lets the lookup stay scoped:
    an OIDC subject is unique within an Instance, not across them, and a stale
    row from an earlier pairing is explicitly tolerated on disk.
    """
    return paired_instance_id(organization_only=True)


def paired_instance_id(*, organization_only=False) -> str | None:
    """Row summaries can name other people on a personal pairing, too."""
    try:
        from core.services import settings as settings_service

        cloud = settings_service.load_config().remote_access.vibe_cloud
    except Exception:
        logger.debug("Sender identity: instance identity unavailable", exc_info=True)
        return None
    if organization_only and cloud.instance_kind != "organization":
        return None
    return (cloud.instance_id or "").strip() or None


def sender_label_from_email(email: Any) -> str | None:
    """The display label for a stored email: its local part.

    An address with an empty local part falls back to the whole string so a
    reader still gets something stable rather than a blank avatar.
    """
    if not isinstance(email, str):
        return None
    trimmed = email.strip()
    if not trimmed:
        return None
    return trimmed.split("@", 1)[0].strip() or trimmed


def resolve_sender_labels(
    conn: Connection,
    subjects: Iterable[str],
    *,
    instance_id: str,
    owner_subjects: set[str] | None = None,
) -> dict[str, str]:
    """Map OIDC subjects to display labels in one query.

    Scoped to ``instance_id`` because that is what the table's identity key is
    scoped to. Subjects are issued per Instance, so rows left behind by an
    earlier pairing can carry the same subject for a different person; matching
    on the subject alone would let one Instance's address name another's sender.
    Required keyword, so a caller cannot reach the disclosure by forgetting it.

    A subject can hold several authorization rows within an Instance (one per
    granted scope); they describe the same person, so the most recently written
    one that carries an email wins and ties break on ``id`` -- the same subject
    must not label differently between two reads of the same transcript.
    """
    wanted = {subject for subject in subjects if subject}
    if not wanted:
        return {}
    auth = remote_access_authorizations.c
    provenance = () if owner_subjects is None else (
        auth.scope_kind, auth.claims_json,
    )
    try:
        rows = list(
            conn.execute(
                select(
                    *provenance,
                    remote_access_authorizations.c.id,
                    remote_access_authorizations.c.subject,
                    remote_access_authorizations.c.email,
                    remote_access_authorizations.c.updated_at,
                    remote_access_authorizations.c.created_at,
                )
                .where(remote_access_authorizations.c.instance_id == instance_id)
                .where(remote_access_authorizations.c.subject.in_(wanted))
            ).mappings()
        )
    except Exception:
        logger.debug("Sender identity: authorization lookup failed", exc_info=True)
        return {}

    freshest: dict[str, Any] = {}
    for row in rows:
        # Older messages had a subject but no authority snapshot. For list
        # display only, an instance grant can identify the local Owner even
        # after the login expired or was revoked. This never grants access.
        if owner_subjects is not None and row['scope_kind'] == 'instance':
            try:
                claims = json.loads(row['claims_json'])
            except (TypeError, ValueError):
                claims = None
            if isinstance(claims, dict) and (claims.get('vibe_instance_access_source') or claims.get('instance_access_source')) == 'owner':
                owner_subjects.add(row['subject'])
        # Only a row that yields a label competes: a scope grant written
        # without an email says nothing about who the person is, so it must
        # not shadow an older row of the same subject that does.
        label = sender_label_from_email(row["email"])
        if not label:
            continue
        subject = row["subject"]
        key = (row["updated_at"] or row["created_at"] or 0, row["id"] or "")
        current = freshest.get(subject)
        if current is None or key > current[0]:
            freshest[subject] = (key, label)
    return {subject: label for subject, (_key, label) in freshest.items()}


def row_speakers(conn, writers, reader) -> dict:
    """Project trusted message provenance, never names supplied in content."""
    from storage.resource_access_service import RESOURCE_USER_CONTEXT_METADATA_KEY
    from vibe.authorization import AuthorizationContext, context_from_session_payload, instance_owner_context, same_person

    if not reader or not writers:
        return {}
    if not isinstance(reader, AuthorizationContext):
        reader = context_from_session_payload(reader)
    speakers, others, legacy = {}, {}, set()
    paired = None
    if any(key != 'local' for key, _ in writers.values()):
        paired = paired_instance_id()
    for sid, (key, metadata) in writers.items():
        if key == 'local':
            writer = instance_owner_context()
        else:
            snapshot = metadata.get(RESOURCE_USER_CONTEXT_METADATA_KEY)
            writer = context_from_session_payload(snapshot if isinstance(snapshot, dict) else {})
            if writer.instance_id and writer.instance_id != paired:
                continue
            if isinstance(key, str) and key.startswith('remote:'):
                subject = key.removeprefix('remote:').strip()
                if not subject or writer.subject and subject != writer.subject:
                    continue
                if not writer.subject:
                    legacy.add(sid)
                    writer = AuthorizationContext(is_remote=True, subject=subject)
            elif not writer.subject:
                continue
        if same_person(reader, writer):
            speakers[sid] = {'kind': 'you'}
        elif writer.subject and paired:
            others[sid] = writer.subject
    if others:
        owners = set()
        labels = resolve_sender_labels(conn, others.values(), instance_id=paired,
                                       owner_subjects=owners if legacy and reader.owns_instance else None)
        for sid, subject in others.items():
            if sid in legacy and subject in owners:
                speakers[sid] = {'kind': 'you'}
                continue
            name = labels.get(subject)
            if name and '@' not in name:
                speakers[sid] = {'kind': 'person', 'name': name}
    return speakers


def attach_sender_labels(
    conn: Connection,
    payloads: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Add ``sender_label`` to the remote-authored rows of one page.

    Cheap by construction: a page with no ``remote:`` author -- every personal
    instance, and every loopback or agent row on an organization one -- returns
    before the config read and before the query. A row whose subject has no
    stored email simply gets no field, and the UI renders it as an unknown
    sender.
    """
    by_subject: dict[str, list[dict[str, Any]]] = {}
    for payload in payloads:
        author_id = payload.get("author_id")
        if not isinstance(author_id, str) or not author_id.startswith(REMOTE_PRINCIPAL_PREFIX):
            continue
        subject = author_id[len(REMOTE_PRINCIPAL_PREFIX) :].strip()
        if subject:
            by_subject.setdefault(subject, []).append(payload)
    if not by_subject:
        return payloads
    instance_id = organization_instance_id()
    if not instance_id:
        return payloads

    resolved = resolve_sender_labels(conn, by_subject.keys(), instance_id=instance_id)
    for subject, label in resolved.items():
        for payload in by_subject[subject]:
            payload[SENDER_LABEL_FIELD] = label
    return payloads


def resolve_owner_label(conn: Connection, *, instance_id: str) -> str | None:
    """Display label for the instance Owner on a paired instance (for another reader)."""
    auth = remote_access_authorizations.c
    try:
        rows = list(
            conn.execute(
                select(auth.id, auth.email, auth.claims_json, auth.updated_at, auth.created_at)
                .where(auth.instance_id == instance_id, auth.scope_kind == "instance")
            ).mappings()
        )
    except Exception:
        logger.debug("Sender identity: owner lookup failed", exc_info=True)
        return None
    freshest: tuple[tuple[Any, str], str] | None = None
    for row in rows:
        try:
            claims = json.loads(row["claims_json"] or "{}")
        except (TypeError, ValueError):
            continue
        if not isinstance(claims, dict):
            continue
        source = claims.get("vibe_instance_access_source") or claims.get("instance_access_source")
        if source != "owner":
            continue
        label = sender_label_from_email(row["email"])
        if not label or "@" in label:
            continue
        key = (row["updated_at"] or row["created_at"] or 0, row["id"] or "")
        if freshest is None or key > freshest[0]:
            freshest = (key, label)
    return freshest[1] if freshest is not None else None


def attach_topic_actors(
    conn: Connection,
    payloads: list[dict[str, Any]],
    *,
    authorization_context: Any = None,
) -> list[dict[str, Any]]:
    """Resolve read-side ``topic_actor`` on partner-main-chat ``topic_opened`` / ``topic_ended`` lines.

    Never stores the word "You" / "你": decides per reader on every HTTP read and SSE delivery.
    Legacy lines written without ``metadata.actor_kind`` stay unset so they keep their old text.
    """
    from core.bots import list_bots_in
    from storage.agent_session_rows import bot_handle_for_session
    from storage.messages_service import TOPIC_LIFECYCLE_EVENTS
    from vibe.authorization import (
        AuthorizationContext,
        context_from_session_payload,
        default_authorization_context,
    )

    targets: list[tuple[dict[str, Any], str]] = []
    for payload in payloads:
        if payload.get("author") != "system" or payload.get("type") != "notify":
            continue
        meta = payload.get("metadata")
        if not isinstance(meta, dict) or meta.get("event") not in TOPIC_LIFECYCLE_EVENTS:
            continue
        actor_kind = meta.get("actor_kind")
        if actor_kind in ("partner", "person"):
            targets.append((payload, actor_kind))
    if not targets:
        return payloads

    if authorization_context is None:
        reader = default_authorization_context()
    elif isinstance(authorization_context, AuthorizationContext):
        reader = authorization_context
    else:
        reader = context_from_session_payload(authorization_context)

    remote_subjects: set[str] = set()
    needs_owner_label = False
    needs_partner = False
    for payload, actor_kind in targets:
        if actor_kind == "partner":
            needs_partner = True
            continue
        author_id = str(payload.get("author_id") or "").strip()
        if author_id == "local":
            if not reader.owns_instance:
                needs_owner_label = True
        elif author_id.startswith(REMOTE_PRINCIPAL_PREFIX):
            subject = author_id[len(REMOTE_PRINCIPAL_PREFIX) :].strip()
            if subject and not (reader.subject and reader.subject == subject):
                remote_subjects.add(subject)

    bots_by_handle = {bot.handle: bot for bot in list_bots_in(conn)} if needs_partner else {}
    paired = paired_instance_id() if (remote_subjects or needs_owner_label) else None
    owner_subjects: set[str] = set()
    labels = (
        resolve_sender_labels(
            conn,
            remote_subjects,
            instance_id=paired,
            owner_subjects=owner_subjects,
        )
        if remote_subjects and paired
        else {}
    )
    owner_label = resolve_owner_label(conn, instance_id=paired) if (needs_owner_label and paired) else None

    for payload, actor_kind in targets:
        if actor_kind == "partner":
            sid = str(payload.get("session_id") or "")
            handle = bot_handle_for_session(conn, sid)
            bot = bots_by_handle.get(handle) if handle else None
            name = (bot.display_name or "").strip() if bot is not None else ""
            if not name and bot is not None and bot.builtin:
                from vibe.i18n import t as i18n_t

                try:
                    from config.v2_config import V2Config

                    lang = V2Config.load().language or "en"
                except Exception:
                    lang = "en"
                name = i18n_t("error.bots.mainBotDefaultName", lang)
            if not name and handle:
                name = handle
            if name or handle:
                payload["topic_actor"] = {
                    "kind": "partner",
                    **({"name": name} if name else {}),
                    **({"handle": handle} if handle else {}),
                }
            continue

        author_id = str(payload.get("author_id") or "").strip()
        if author_id == "local":
            if reader.owns_instance:
                payload["topic_actor"] = {"kind": "you"}
            elif owner_label:
                payload["topic_actor"] = {"kind": "person", "name": owner_label}
            else:
                payload["topic_actor"] = {"kind": "owner"}
        elif author_id.startswith(REMOTE_PRINCIPAL_PREFIX):
            subject = author_id[len(REMOTE_PRINCIPAL_PREFIX) :].strip()
            if not subject:
                continue
            if reader.subject and reader.subject == subject:
                payload["topic_actor"] = {"kind": "you"}
            elif reader.owns_instance and subject in owner_subjects:
                payload["topic_actor"] = {"kind": "you"}
            else:
                name = labels.get(subject)
                if name and "@" not in name:
                    payload["topic_actor"] = {"kind": "person", "name": name}
                elif subject in owner_subjects:
                    payload["topic_actor"] = {"kind": "owner"}
    return payloads
