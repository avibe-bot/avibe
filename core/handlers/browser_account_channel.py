"""Controller-owned admission and revocation for the account-linked browser."""

from __future__ import annotations

from dataclasses import dataclass
import time

from core import device_channel_release
from core.browser_tab_holds import BrowserLink
from core.handlers import devices
from core.handlers.browser_channel import Admission, _touch_link
from core.mobile_health_contract import MobileError
from storage import browser_account_links, device_channel_registry as registry
from vibe.authorization import AuthorizationContext
from vibe.browser_account_authority import check_browser_account
from vibe.browser_channel_identity import (
    ASSERTION_CLOCK_LEEWAY_SECONDS,
    RegisteredBrowserIdentity,
    require_current_registration,
    verify_browser_link_assertion,
)


@dataclass(frozen=True)
class BrowserAccountAdmission:
    admission: Admission
    authority: AuthorizationContext
    account_session_id: str


class BrowserRegistrationChanged(Exception):
    """The authenticated link can reconnect under the new registration."""


def refresh_browser_account(
    admission: Admission, binding_id: str, key_version: int, receipt_id: str, account_session_id: str,
) -> AuthorizationContext | None:
    """Read authority only. None means the account service definitively denied it."""
    from vibe.browser_channel_identity import load_registered_browser_identity

    registration = load_registered_browser_identity()
    if registration.binding_id != binding_id:
        raise MobileError("invalid_link", 403)
    account = admission.account
    if account is not None and account.key_fingerprint and registration.key_fingerprint != account.key_fingerprint:
        raise MobileError("key_changed", 403)
    if registration.key_version < key_version:
        raise MobileError("key_changed", 403)
    try:
        authority = check_browser_account(
            registration.config, subject=admission.link.account_id,
            account_session_id=account_session_id, binding_id=binding_id,
        )
    except MobileError as error:
        if error.code == "invalid_link":
            # The supervisor may have stopped waiting for this blocking read.
            # Only the supervisor can apply the result.
            return None
        raise
    if registration.key_version != key_version or registration.receipt_id != receipt_id:
        raise BrowserRegistrationChanged
    return authority


def install_browser_link(
    registration: RegisteredBrowserIdentity, assertion: str, challenge: str, digest: str,
) -> None:
    if not device_channel_release.browser_account_channel_enabled():
        raise MobileError("not_found", 404)
    proof = verify_browser_link_assertion(
        registration, assertion, challenge=challenge, digest=digest,
    )
    require_current_registration(registration)
    observation = devices._live_observation()
    check_browser_account(
        registration.config, subject=proof.subject, account_session_id=proof.account_session_id,
        binding_id=proof.binding_id,
    )
    with devices._observed_transaction(observation) as (db, owner, now, _):
        require_current_registration(registration, db=db)
        evidence = browser_account_links.BrowserInstallation(
            proof.subject, proof.instance_id, proof.binding_id, proof.account_session_id,
            proof.credential_digest, proof.expires_at + ASSERTION_CLOCK_LEEWAY_SECONDS,
        )
        browser_account_links.install(db, owner, evidence, now)


def authenticate_browser_link(registration: RegisteredBrowserIdentity, digest: str) -> BrowserAccountAdmission:
    if not device_channel_release.browser_account_channel_enabled():
        raise MobileError("not_found", 404)
    require_current_registration(registration)
    observation = devices._live_observation()
    with devices._observed_transaction(observation) as (db, owner, now, _):
        require_current_registration(registration, db=db)
        row, account_session_id = browser_account_links.known(db, owner, digest, registration.binding_id, now)
        admission = Admission(owner, BrowserLink(row["subject"], row["device_id"], row["epoch"], 1), row["credential_hash"])
    try:
        authority = check_browser_account(
            registration.config, subject=admission.link.account_id, account_session_id=account_session_id,
            binding_id=registration.binding_id,
        )
    except MobileError as error:
        if error.code == "invalid_link":
            revoke_browser_link(admission)
        raise
    with devices._observed_transaction(observation) as (db, owner, now, _):
        require_current_registration(registration, db=db)
        current, current_session = browser_account_links.known(db, owner, digest, registration.binding_id, now)
        if current["epoch"] != admission.link.link_epoch or current_session != account_session_id:
            raise MobileError("invalid_link", 403)
        _touch_link(db, admission, now)
    return BrowserAccountAdmission(admission, authority, account_session_id)


def revoke_browser_link(admission: Admission) -> None:
    owner, link = admission.owner, admission.link
    with devices._scope_write(admission.scope) as db:
        links = registry.links
        registry.revoke(
            db,
            registry.scoped(links, owner, link.device_id, link_subject=link.account_id)
            & (links.c.pairing_epoch == owner.pairing_epoch)
            & (links.c.epoch == link.link_epoch)
            & (links.c.credential_hash == admission.credential_hash),
            int(time.time()),
        )
