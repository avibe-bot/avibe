"""Controller-owned admission and revocation for the account-linked browser."""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass, field
from functools import partial

from sqlalchemy import select

from config.v2_config import V2Config
from core import device_channel_release
from core.browser_tab_holds import BrowserLink
from core.handlers import devices
from core.handlers.browser_channel import (
    ACCOUNT_ACTIVE_MAX_AGE, ACCOUNT_OPERATION_MAX_AGE, Admission, _touch_link, account_checked_at,
)
from core.mobile_health_contract import MobileError
from storage import browser_account_links, device_channel_registry as registry, device_guard
from storage.models import browser_account_links as account_links
from vibe.authorization import AuthorizationContext
from vibe.browser_account_authority import check_browser_account
from vibe.browser_channel_identity import (
    ASSERTION_CLOCK_LEEWAY_SECONDS,
    RegisteredBrowserIdentity,
    _registered_slot,
    read_registration_evidence,
    require_current_registration,
    verify_browser_link_assertion,
)
from vibe.i18n import t


@dataclass(frozen=True)
class BrowserAccountAdmission:
    admission: Admission
    authority: AuthorizationContext
    account_session_id: str
    checked_at: float = field(compare=False)


class BrowserRegistrationChanged(MobileError):
    """The authenticated link can reconnect under a proven newer registration."""

    def __init__(self):
        super().__init__("authorization_unavailable", 503)


class BrowserLinkRevoked(MobileError):
    """The current local row proves this exact link was revoked."""

    def __init__(self):
        super().__init__("invalid_link", 403)


class BrowserWaitsForOwner(MobileError):
    """New devices need a yes, and this one has none yet. Its credential stays good. ``asks``: it was written down just now."""

    def __init__(self, asks=False):
        super().__init__("new_device_asks" if asks else "new_device_waits", 403)


def require_admission_current(
    db, *, scope, decision=None, generation=None, admission=None, registration=None,
    account_session_id=None, observation=None, checked_at=None, max_age=ACCOUNT_OPERATION_MAX_AGE,
):
    """Classify browser account evidence inside the consumer's final transaction."""
    if admission is not None and admission.account is not None:
        registration = admission.account
        account_session_id = registration.session_id
        if checked_at is None:
            checked_at = registration.checked_at
    if registration is None:
        raise MobileError("authorization_unavailable", 503)

    # Only a validated slot can prove rollover. Check it before any config,
    # lifecycle or link failure can hide a replacement and strand a connection.
    active, key_version, fingerprint = read_registration_evidence()
    if ((active["binding_id"], active["receipt_id"], key_version) !=
            (registration.binding_id, registration.receipt_id, registration.key_version)
            or (registration.key_fingerprint and registration.key_fingerprint != fingerprint)):
        raise BrowserRegistrationChanged

    if generation is None:
        device_channel_release.check_browser_writer(db, decision, scope=scope)
    else:
        current = device_channel_release.capture_browser_decision(generation=generation, db=db)
        if current is not None and current.scope != scope:
            raise MobileError("authorization_unavailable", 503)
    try:
        config = V2Config.load(recover=False)
        if (config.load_warnings or devices._scope(config) != scope
                or registry.device_registry.binding_retired(db, scope[1])):
            raise MobileError("authorization_unavailable", 503)
        _registered_slot(config, db=db, active=active)
    except (OSError, ValueError, RuntimeError):
        raise MobileError("authorization_unavailable", 503) from None

    if admission is not None:
        _require_link_current(db, admission, registration.binding_id, account_session_id)
        # Whoever is connected asks with every operation; whoever only comes is asked in `authenticate_browser_link`.
        if admission.account is not None and not device_guard.link_admits(
                db, binding=admission.owner.binding, subject=admission.link.account_id, link_epoch=admission.link.link_epoch,
                now=int(devices.time.time())):
            raise BrowserLinkRevoked
    if observation is not None:
        devices._require_current_observation(db, observation)
    if checked_at is not None and max_age is not None and not 0 <= account_checked_at() - checked_at < max_age:
        raise MobileError("authorization_unavailable", 503)
    return config


def _require_link_current(db, admission, binding_id, session_id):
    owner, link = admission.owner, admission.link
    links = registry.links
    exact_link = (registry.scoped(links, owner, link.device_id, link_subject=link.account_id)
                  & (links.c.pairing_epoch == owner.pairing_epoch) & (links.c.epoch == link.link_epoch))
    account = db.execute(select(account_links.c.binding_id, account_links.c.account_session_id).where(
        account_links.c.link_epoch == link.link_epoch,
    )).one_or_none()
    if account != (binding_id, session_id):
        raise MobileError("authorization_unavailable", 503)
    if db.scalar(select(links.c.epoch).where(exact_link, links.c.revoked_at.is_not(None))) is not None:
        raise BrowserLinkRevoked
    current = db.execute(select(registry.observations.c.subject, registry.observations.c.pairing_epoch).where(
        registry.observations.c.binding == owner.binding, registry.observations.c.instance_id == owner.instance,
        registry.observations.c.applied > 0,
    )).one_or_none()
    rows = registry.read_links(db, exact_link, int(devices.time.time()), expected_epoch=link.link_epoch)
    if (current != (owner.subject, owner.pairing_epoch) or not rows or rows[0]["link_state"] != "usable"
            or rows[0]["credential_hash"] != admission.credential_hash):
        raise MobileError("authorization_unavailable", 503)


@contextmanager
def admission_writer(*, scope, decision=None, generation=None, **evidence):
    config = None

    def check(db):
        nonlocal config
        config = require_admission_current(db, scope=scope, decision=decision, generation=generation, **evidence)

    with device_channel_release.browser_operation_writer(decision=decision, scope=scope, guard=check) as db:
        yield db, config


def refresh_browser_account(
    admission: Admission, binding_id: str, key_version: int, receipt_id: str, account_session_id: str,
    *, generation: str | bool | None,
) -> AuthorizationContext | None:
    """Read authority only. None means the account service definitively denied it."""
    grant = admission.account
    if grant is None or (binding_id, key_version, receipt_id, account_session_id) != (
        grant.binding_id, grant.key_version, grant.receipt_id, grant.session_id,
    ):
        raise MobileError("authorization_unavailable", 503)
    with devices._preflight_read() as db:
        config = require_admission_current(
            db, scope=admission.scope, admission=admission, generation=generation, max_age=None,
        )
    try:
        return check_browser_account(
            config, subject=admission.link.account_id, account_session_id=account_session_id, binding_id=binding_id,
        )
    except MobileError as error:
        if error.code == "invalid_link":
            # Only the supervisor may apply this result.
            return None
        raise


def install_browser_link(
    registration: RegisteredBrowserIdentity, assertion: str, challenge: str, digest: str, *, decision,
) -> None:
    guard = _decision_guard(decision, registration)
    proof = verify_browser_link_assertion(registration, assertion, challenge=challenge, digest=digest)
    require_current_registration(registration)
    observation = devices._live_observation(guard=guard)
    check_browser_account(
        registration.config, subject=proof.subject, account_session_id=proof.account_session_id,
        binding_id=proof.binding_id,
    )
    owner = observation[0]
    scope = owner.instance, owner.binding, owner.pairing_epoch
    with admission_writer(scope=scope, decision=decision, registration=registration, observation=observation) as (db, _):
        evidence = browser_account_links.BrowserInstallation(
            proof.subject, proof.instance_id, proof.binding_id, proof.account_session_id,
            proof.credential_digest, proof.expires_at + ASSERTION_CLOCK_LEEWAY_SECONDS,
        )
        browser_account_links.install(db, owner, evidence, int(devices.time.time()))


def authenticate_browser_link(registration: RegisteredBrowserIdentity, digest: str, *, decision) -> BrowserAccountAdmission:
    guard = _decision_guard(decision, registration)
    require_current_registration(registration)
    observation = devices._live_observation(guard=guard)
    with devices._observed_transaction(observation, guard=guard) as (db, owner, now, _):
        row, account_session_id = browser_account_links.known(db, owner, digest, registration.binding_id, now)
        admission = Admission(owner, BrowserLink(row["subject"], row["device_id"], row["epoch"], 1), row["credential_hash"])
    checked_at = account_checked_at()
    try:
        authority = check_browser_account(
            registration.config, subject=admission.link.account_id, account_session_id=account_session_id,
            binding_id=registration.binding_id,
        )
    except MobileError as error:
        if error.code == "invalid_link":
            revoke_browser_link(admission, decision=decision, registration=registration,
                                account_session_id=account_session_id, observation=observation, checked_at=checked_at)
        raise
    with admission_writer(scope=admission.scope, decision=decision, registration=registration, admission=admission,
                          account_session_id=account_session_id, observation=observation, checked_at=checked_at,
                          max_age=ACCOUNT_ACTIVE_MAX_AGE) as (db, _):
        now, link = int(devices.time.time()), admission.link
        comes = device_guard.link_comes(
            db, binding=admission.owner.binding, identity={"sub": link.account_id, "email": authority.email or ""}, device_id=link.device_id,
            name=t("remote_access.browser_extension_device_name", registration.config.language), link_epoch=link.link_epoch, epoch=admission.owner.pairing_epoch, now=now,
        )
        if comes == "over":
            revoke_current_link(db, admission)
        else:
            _touch_link(db, admission, now)
    if comes == "over":
        raise BrowserLinkRevoked
    if comes != "in":
        raise BrowserWaitsForOwner(comes == "asks")
    return BrowserAccountAdmission(admission, authority, account_session_id, checked_at)


def _decision_guard(decision, registration):
    return partial(_guard_registration, decision=decision, registration=registration)


def _guard_registration(db, scope, *, decision, registration):
    require_admission_current(db, scope=scope, decision=decision, registration=registration)


def revoke_browser_link(admission: Admission, *, decision=None, generation=None, registration=None,
                        account_session_id=None, observation=None, checked_at=None) -> None:
    with admission_writer(scope=admission.scope, decision=decision, generation=generation, admission=admission,
                          registration=registration, account_session_id=account_session_id, observation=observation,
                          checked_at=checked_at, max_age=None if checked_at is None else ACCOUNT_ACTIVE_MAX_AGE) as (db, _):
        revoke_current_link(db, admission)


def revoke_current_link(db, admission):
    """The enclosing admission writer just proved this exact row current."""
    owner, link = admission.owner, admission.link
    links = registry.links
    registry.revoke(
        db, registry.scoped(links, owner, link.device_id, link_subject=link.account_id)
        & (links.c.pairing_epoch == owner.pairing_epoch) & (links.c.epoch == link.link_epoch)
        & (links.c.credential_hash == admission.credential_hash), int(devices.time.time()),
    )
