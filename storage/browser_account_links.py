"""Account-linked browser admission inside the existing device registry writer."""

from __future__ import annotations

import base64
import secrets
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.dialects.sqlite import insert

from core.mobile_health_contract import MobileError
from storage import device_channel_registry as registry
from storage.models import browser_account_links

_KIND = "browser_extension"
BROWSER_DEVICE_ID_PREFIX = "browser_"


@dataclass(frozen=True)
class BrowserInstallation:
    """One verified protected-channel challenge with current account authority."""
    subject: str
    instance_id: str
    binding_id: str
    account_session_id: str
    credential_digest: str
    expires_at: int


def _digest_hex(value: str) -> str:
    if not isinstance(value, str) or not registry.TOKEN.fullmatch(value):
        raise MobileError("invalid_assertion", 401)
    raw = base64.urlsafe_b64decode(value + "=")
    if base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii") != value:
        raise MobileError("invalid_assertion", 401)
    return raw.hex()


def install(conn, owner: registry.Owner, evidence: BrowserInstallation, now: int) -> str:
    """Install once under the caller's pairing fence, without issuing a Web SID."""
    if (
        not owner.subject
        or owner.instance != evidence.instance_id
        or registry.device_registry.binding_retired(conn, owner.binding)
        or evidence.expires_at <= now
        or not (evidence.subject and evidence.binding_id and evidence.account_session_id)
    ):
        raise MobileError("instance_not_eligible", 403)
    candidate = _digest_hex(evidence.credential_digest)
    reservation = conn.execute(insert(registry.digests).values(digest=candidate, state="open").on_conflict_do_nothing())
    if not reservation.rowcount:
        raise MobileError("credential_reused", 409)
    device = {"device_id": BROWSER_DEVICE_ID_PREFIX + secrets.token_hex(16), "display_name": None}
    epoch = registry._persist_link(conn, owner, evidence.subject, device, candidate, now, _KIND, None)
    conn.execute(browser_account_links.insert().values(
        link_epoch=epoch, binding_id=evidence.binding_id, account_session_id=evidence.account_session_id,
    ))
    return epoch


def known(conn, owner: registry.Owner, digest: str, binding_id: str, now: int):
    key = _digest_hex(digest)
    try:
        link = registry._known_device_digest(conn, key, now, expected_kind=_KIND)
    except MobileError as error:
        # Callers have already checked the current registered binding and pairing.
        # Only the irreversible ledger disposition proves this exact credential can never be used again.
        if error.code == "link_revoked" and conn.scalar(select(registry.digests.c.state).where(
            registry.digests.c.digest == key,
        )) == "retired":
            raise MobileError("credential_retired", 403) from None
        raise
    registry.require_pairing(link, owner)
    evidence = conn.execute(select(browser_account_links).where(
        browser_account_links.c.link_epoch == link["epoch"],
        browser_account_links.c.binding_id == binding_id,
    )).mappings().one_or_none()
    if evidence is None:
        raise MobileError("instance_not_eligible", 403)
    return link, evidence["account_session_id"]
