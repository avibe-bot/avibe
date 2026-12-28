"""Controller-owned admission and revocation for the account-linked browser."""

from __future__ import annotations

from dataclasses import dataclass
from functools import partial
import time

from sqlalchemy import select

from core import device_channel_release
from core.browser_tab_holds import BrowserLink
from core.handlers import devices
from core.handlers.browser_channel import Admission, _touch_link
from core.mobile_health_contract import MobileError
from storage import browser_account_links, device_channel_registry as registry
from storage.models import browser_account_links as account_links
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
    *, generation: str | bool | None,
) -> AuthorizationContext | None:
    """Read authority only. None means the account service definitively denied it."""
    from vibe.browser_channel_identity import load_registered_browser_identity

    device_channel_release.require_browser_account_channel(generation=generation)
    registration = load_registered_browser_identity()
    if registration.binding_id != binding_id:
        raise MobileError("invalid_link", 403)
    account = admission.account
    if account is not None and account.key_fingerprint and registration.key_fingerprint != account.key_fingerprint:
        raise MobileError("key_changed", 403)
    if registration.key_version < key_version:
        raise MobileError("key_changed", 403)
    try:
        def before_send():
            device_channel_release.require_browser_account_channel(generation=generation)
            require_current_registration(registration)

        authority = check_browser_account(
            registration.config, subject=admission.link.account_id,
            account_session_id=account_session_id, binding_id=binding_id,
            before_send=before_send,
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
    registration: RegisteredBrowserIdentity, assertion: str, challenge: str, digest: str, *, decision,
) -> None:
    guard = _decision_guard(decision, registration)
    proof = verify_browser_link_assertion(
        registration, assertion, challenge=challenge, digest=digest,
    )
    require_current_registration(registration)
    observation = devices._live_observation(guard=guard)

    def before_send():
        require_current_registration(registration)
        devices._live_observation(guard=guard)

    check_browser_account(
        registration.config, subject=proof.subject, account_session_id=proof.account_session_id,
        binding_id=proof.binding_id,
        before_send=before_send,
    )
    with devices._observed_transaction(observation, guard=guard) as (db, owner, now, _):
        evidence = browser_account_links.BrowserInstallation(
            proof.subject, proof.instance_id, proof.binding_id, proof.account_session_id,
            proof.credential_digest, proof.expires_at + ASSERTION_CLOCK_LEEWAY_SECONDS,
        )
        browser_account_links.install(db, owner, evidence, now)


def authenticate_browser_link(registration: RegisteredBrowserIdentity, digest: str, *, decision) -> BrowserAccountAdmission:
    guard = _decision_guard(decision, registration)
    require_current_registration(registration)
    observation = devices._live_observation(guard=guard)
    with devices._observed_transaction(observation, guard=guard) as (db, owner, now, _):
        row, account_session_id = browser_account_links.known(db, owner, digest, registration.binding_id, now)
        admission = Admission(owner, BrowserLink(row["subject"], row["device_id"], row["epoch"], 1), row["credential_hash"])

    def before_send():
        require_current_registration(registration)
        devices._live_observation(guard=guard)

    try:
        authority = check_browser_account(
            registration.config, subject=admission.link.account_id, account_session_id=account_session_id,
            binding_id=registration.binding_id,
            before_send=before_send,
        )
    except MobileError as error:
        if error.code == "invalid_link":
            revoke_browser_link(admission, decision=decision, registration=registration,
                                account_session_id=account_session_id)
        raise
    with devices._observed_transaction(observation, guard=guard) as (db, owner, now, _):
        current, current_session = browser_account_links.known(db, owner, digest, registration.binding_id, now)
        if current["epoch"] != admission.link.link_epoch or current_session != account_session_id:
            raise MobileError("invalid_link", 403)
        _touch_link(db, admission, now)
    return BrowserAccountAdmission(admission, authority, account_session_id)


def _decision_guard(decision, registration=None):
    return partial(_guard_registration, decision=decision, registration=registration)


def _guard_registration(db, scope, *, decision, registration):
    device_channel_release.check_browser_writer(db, decision, scope=scope)
    if registration is not None:
        require_current_registration(registration, db=db)


def revoke_browser_link(admission: Admission, *, decision, registration=None, account_session_id=None) -> None:
    owner, link = admission.owner, admission.link
    if admission.account is not None:
        account_session_id = admission.account.session_id
        registered_binding = admission.account.binding_id
    elif registration is not None:
        registered_binding = registration.binding_id
    else:
        raise MobileError("authorization_unavailable", 503)
    with devices._scope_write(admission.scope, guard=_decision_guard(decision, registration)) as db:
        # Do not retire a credential that changed account session or binding
        # while an earlier request was waiting for the account service.
        links = registry.links
        registry.revoke(
            db,
            registry.scoped(links, owner, link.device_id, link_subject=link.account_id)
            & (links.c.pairing_epoch == owner.pairing_epoch)
            & (links.c.epoch == link.link_epoch)
            & (links.c.credential_hash == admission.credential_hash)
            & links.c.epoch.in_(select(account_links.c.link_epoch).where(
                account_links.c.account_session_id == account_session_id,
                account_links.c.binding_id == registered_binding,
            )),
            int(time.time()),
        )
