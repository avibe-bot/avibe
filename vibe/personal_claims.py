"""Installation claim coordinator. HTTP callers cannot choose the mode's acceptance gate."""
from __future__ import annotations

from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass, replace
import hmac
import json
import secrets
import socket
import threading
import time
from typing import ClassVar
from urllib.parse import quote

from config import paths
from config.atomic_io import write_atomic
from vibe.system_secrets import RemoteCredentialUnavailable, instance_proof, remote_config_lock as config_file_lock, resolve_remote_access
from storage.lock import MigrationFileLock, MigrationLockTimeout
from vibe.binding_admission import OperationBusy, admitted
from vibe import desktop_local_instance as local, remote_access
from vibe.desktop_claim_admission import ClaimHome
from vibe.personal_claim_client import (
    OLDER_MODE, ClaimError, ClaimsClient, ConfirmedRefusal, OtherAccountRefusal, ConstrainedClaimsClient, Grant, Pending, Ticket,
    _valid_hostname, from_page, local_origin, loopback_origin, return_proof, text,
)


@contextmanager
def _claim_config_lock(home: ClaimHome | None):
    # Acquiring the config lock can create its directory, and a wait on the
    # lock file doesn't prevent a home move. Check on both sides of acquire.
    if home is not None:
        home.check()
    with config_file_lock():
        if home is not None:
            home.check()
        yield


@dataclass(frozen=True, repr=False)
class _Source:
    installation: str
    revision: str
    device: str
    backend: str

    @classmethod
    def load(cls, on_bound, home):
        # Only an explicit start reaches this reconciliation. Do not retire a still-usable
        # predecessor when a new start, browser grant or mode gate might subsequently fail.
        replaceable = _recover_before_start(on_bound, home)
        with _claim_config_lock(home):
            config, pending = local._config(), local._pending()
            cloud = config.remote_access.vibe_cloud
            if pending != replaceable:
                raise ClaimError("local_binding_changed")
            if cloud.instance_id and cloud.has_credential('instance_secret') and cloud.backend_url:
                raise ClaimError("already_bound")
            if any((cloud.instance_id, cloud.has_any_credential(), cloud.client_id)):
                raise ClaimError("local_binding_unavailable")
            if home is not None:
                home.check()
            installation = local.ensure_installation_id(recover_from=(pending or {}).get("personal_claim"))
            return cls(installation, local.claim_revision(config, installation, pending), socket.gethostname(), cloud.backend_url)

    def client(self):
        return ClaimsClient(self.backend)

    def validate(self, home):
        with _claim_config_lock(home):
            config, identity, pending = local._config(), local._installation_id(), local._pending()
            if self.revision != local.claim_revision(config, identity, pending):
                raise ClaimError("local_binding_changed")
            if home is not None:
                home.check()


@dataclass(frozen=True, repr=False)
class SameAvibeSource(_Source):
    """A computer that has an Avibe signs in again: it gets that one or nothing, and nothing is cleared first."""
    instance: str
    damaged: ClassVar[bool] = False

    @classmethod
    def load(cls):
        with config_file_lock(fresh=True):
            config, pending = local._config(), local._pending()
            cloud = config.remote_access.vibe_cloud
            if not cloud.instance_id or resolve_remote_access(config)[1].state != ("needs_reentry" if cls.damaged else "ok"):
                raise ClaimError("local_binding_changed")
            if pending is not None and not unanswered(pending) and not remote_access._issuer_replay_refused(pending):
                raise ClaimError("pairing_recovery_required")
            installation = local.ensure_installation_id()
            return cls(installation, local.claim_revision(config, installation, pending), socket.gethostname(),
                       cloud.backend_url, cloud.instance_id)


class DamagedSource(SameAvibeSource):
    """The same for a binding that has lost its credentials."""
    damaged = True


@dataclass(frozen=True, repr=False)
class _BoundSource(_Source):
    instance: str
    secret: str

    @classmethod
    def load(cls, on_bound):
        # Never reconcile an uncertain earlier redemption by starting another claim.
        with config_file_lock():
            config, pending = local._config(), local._pending()
            if pending is not None and not remote_access._issuer_replay_refused(pending):
                raise ClaimError("pairing_recovery_required")
            cloud = config.remote_access.vibe_cloud
            if not cloud.instance_id and not (cloud.has_any_credential() or cloud.client_id):
                raise ClaimError('not_bound')
            cloud, status = resolve_remote_access(config)
            if status.error:
                raise ClaimError(status.error)
            if not (cloud.backend_url and cloud.instance_id and cloud.instance_secret):
                raise ClaimError("local_binding_unavailable")
            installation = local.ensure_installation_id()
            return cls(installation, local.claim_revision(config, installation, pending), socket.gethostname(),
                       cloud.backend_url, cloud.instance_id, instance_proof(cloud))

    def client(self):
        return ConstrainedClaimsClient(self.backend, self.instance, self.secret)


def link_to(url: str, instance: str) -> str:
    """The link of a claim, leading to one Avibe: avibe.bot knows which one this computer had only if a claim told it once.

    A signpost for the page and no proof of anything, for whoever likes can write one. Without it the link works as well."""
    return f"{url}?avibe={quote(instance, safe='')}"


def unanswered(record) -> bool:
    """An ordinary key was sent and its answer never came. It cannot be sent again; a new link or key takes its place."""
    return bool(record and record["phase"] == "prepared" and not record.get("redeem_request") and not record.get("desktop_enrollment"))


def login_may_replace(*, bound: bool = False) -> bool:
    """This computer has nothing unfinished but such a record: the one state in which a new link loses nothing.

    ``bound``: it has an Avibe beside it, so that only the owner at a terminal goes on, for that same Avibe.
    """
    with config_file_lock():
        cloud, pending = local._config().remote_access.vibe_cloud, local._pending()
        here = any((cloud.instance_id, cloud.client_id, cloud.has_any_credential()))
        return unanswered(pending) and (bool(cloud.instance_id) if bound else not here)


def _recover_before_start(on_bound, home):
    """Return the *exact* still-prepared record an explicit new claim may supersede."""
    with _claim_config_lock(home):
        pending = local._pending()
        if not pending:
            return None
        if (pending.get("personal_claim") or {}).get("binding_disposition") is not None:
            raise ClaimError("pairing_recovery_required")
        phase = pending["phase"]
        if phase == "revoked":
            cloud = local._config().remote_access.vibe_cloud
            if any((cloud.instance_id, cloud.has_any_credential(), cloud.client_id)):
                raise ClaimError("local_binding_unavailable")
            if home is not None:
                home.check()
            if not remote_access.complete_pairing_revocation(pending["operation_id"]):
                raise ClaimError("pairing_recovery_required")
            return None
        if phase == "prepared":
            if pending.get("desktop_enrollment"):
                raise ClaimError("local_instance_conflict")
            if unanswered(pending):
                return pending
            if not pending.get("personal_claim"):
                raise ClaimError("local_instance_conflict")
            # A missing correlation file need not make a saved request unreplayable.
            # Restore the same ID only if the claim still has its original binding source.
            identity = remote_access._pairing_identity_from_cloud(local._config().remote_access.vibe_cloud)
            if remote_access._pairing_identity_fingerprint(identity) == pending["source_fingerprint"]:
                if home is not None:
                    home.check()
                local.ensure_installation_id(recover_from=pending["personal_claim"])
    if home is not None:
        home.check()
    if phase == "prepared":
        result = remote_access._retry_installation_pairing(pending)
        code, status = result.get("error"), result.get("status")
        cause = result.get("pairing", {}).get("cause")
        if (code == "local_binding_changed" or code == "pairing_redeem_indeterminate" and (
            (status == 409 and cause == "registration_indeterminate") or
            (status in (400, 401, 403, 404, 409, 410, 422) and cause == "pairing_request_failed")
        )):
            return pending  # Snapshot must still match both at start and at accepted handoff.
    else:
        result = remote_access._persist_pairing(None, device_name=pending["device_name"], operation_id=pending["operation_id"])
    if result.get("ok"):
        if on_bound:
            on_bound()
        raise ClaimError("already_bound")
    if result.get("error") in ("pairing_failure_retired", "pairing_key_expired"):
        return None
    raise ClaimError("pairing_recovery_required", result.get("retry_after_seconds", 5))


def _marker(constrained=False):
    return paths.get_state_dir() / ("rebind-claim-outcome.json" if constrained else "personal-claim-outcome.json")


def _outcome(constrained=False):
    """Nonsecret status only. A damaged file reads as absent and the next write replaces it."""
    try:
        saved = json.loads(_marker(constrained).read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError, RecursionError):
        return {}
    except OSError:
        raise ClaimError("local_claim_unavailable") from None
    bound = saved.get("bound", {}) if isinstance(saved, dict) else None
    if not isinstance(bound, dict) or (bound and not all(isinstance(bound.get(k), str) for k in ("claim_id", "generation"))):
        return {}
    return saved


def _record_attempt(ticket, home, *, constrained=False):
    with _claim_config_lock(home):
        saved = _outcome(constrained)
        saved.update(claim_id=ticket.id, expires_at=ticket.expiry)
        if home is not None:
            home.check()
        write_atomic(_marker(constrained), json.dumps(saved))


def _binding_stamp(identity):
    # Off is still bound. Connector preferences and browser-session rotation aren't a rebind.
    return remote_access._pairing_identity_fingerprint({k: identity[k] for k in ("backend_url", "instance_id", "instance_secret")})


def record_bound(claim_id, identity, *, disposition=None):
    """Called under the publication lock before retirement, including by legacy Resume."""
    saved = _outcome(disposition is not None)
    saved["bound"] = {"claim_id": claim_id, "generation": _binding_stamp(identity)}
    if disposition is not None:
        if disposition not in ("existing", "new"):
            raise ClaimError("invalid_claim_response")
        saved["bound"]["binding_disposition"] = disposition
    if saved.get("claim_id") == claim_id:
        saved.pop("claim_id")
        saved.pop("expires_at", None)
    remote_access._check_pairing_home()
    write_atomic(_marker(disposition is not None), json.dumps(saved))


def redirect_origin_allows_auto_accept(origin: str, *, admitted_owner: bool) -> bool:
    """The redirect's local transport requirement, independent of the return proof.

    `admitted_owner` means the existing server-side local-owner admission (loopback or a
    private setup host) held for this request with no forwarding metadata; it never comes
    from the request body. The control-plane origin grammar alone is not authorization, so
    both must hold. Loopback and admitted private-network origins are treated alike.
    """
    return admitted_owner and local_origin(origin)


def _health_connected() -> bool:
    """Whether a phone brought Health here: it has to be connected once more under the new binding. The days stay."""
    from sqlalchemy import select

    from storage.db import get_cached_sqlite_engine
    from storage.models import device_health_links as links

    with get_cached_sqlite_engine().connect() as conn:
        return conn.scalar(select(links.c.mobile_id).where(
            links.c.linked_at.is_not(None), links.c.code_hash.is_(None), links.c.cleanup_pending.is_(None)).limit(1)) is not None


class _Flow:
    constrained = False
    def __init__(self, mode, locale, *, own=None, origin="", admitted_owner=False, expected=None, expected_account=None, admit=None, begin=None, confirm=None, show=None, on_bound=None):
        self.on_bound = on_bound
        self.own: type[SameAvibeSource] | None = own
        self._home: ClaimHome | None = None
        self.previous_expiry = None
        self.admitted_owner = admitted_owner
        self._cleanup_client = None
        self._decline_attempted = False
        self._declined_upstream = False
        self.mode, self.locale, self.origin = mode, locale, origin
        self.expected, self.confirm, self.show = expected, confirm, show
        self.expected_account, self.admit, self.begin = expected_account, admit, begin
        self.lock = threading.Condition()
        self.ready = threading.Event()
        self.view = {"state": "starting"}
        self.ticket: Ticket | None = None
        self.first = None
        self._browser = self._proof = None
        self.returned = self.cancelled = self.accepting = False

    def update(self, state, **values):
        with self.lock:
            self.view = {"state": state, **values}
            if self.previous_expiry:
                self.view["previous_claim_expires_at"] = self.previous_expiry
            if self.ticket:
                self.view.update(claim_id=self.ticket.id, expires_at=self.ticket.expiry)
            self.lock.notify_all()

    def callback(self, origin, browser, state, *, token=None):
        with self.lock:
            if (not self.ticket or not from_page(self.mode) or self.origin != origin or self.cancelled or self.returned
                    or self.view["state"] not in ("pending", "waiting") or time.time() >= self.ticket.deadline
                    or not self._browser or not self._proof or not _matches(self._browser, browser) or not _matches(self._proof, state)):
                raise ClaimError("invalid_return")
            if self.constrained or self.mode == "page":
                if self._cleanup_client is None:
                    raise ClaimError("invalid_return")
                self._cleanup_client.confirm_return(self.ticket, token)
            elif token is not None:
                raise ClaimError("invalid_return")
            self._browser = self._proof = None
            self.returned = True
            self.lock.notify_all()

    def declined_by_return(self, origin, browser, state):
        """avibe.bot sent this browser back after the person cancelled there.

        The same browser nonce and state proof as a return; it can only end this claim.
        """
        with self.lock:
            if (not self.ticket or not from_page(self.mode) or self.origin != origin or self.cancelled or self.returned
                    or self.view["state"] not in ("pending", "waiting") or time.time() >= self.ticket.deadline
                    or not self._browser or not self._proof or not _matches(self._browser, browser) or not _matches(self._proof, state)):
                raise ClaimError("invalid_return")
            self._browser = self._proof = None
            self._declined_upstream = self._decline_attempted = True  # avibe.bot already declined it
            self.cancelled = True
            self.update("cancelling")
            self.lock.notify_all()

    def cancel(self):
        with self.lock:
            if self.accepting or self.view["state"] in ("bound", "pairing"):
                raise ClaimError("already_started")
            if self.view["state"] in ("error", "declined"):
                return dict(self.view)
            self.cancelled = True
            self._browser = self._proof = None
            self.update("cancelling")
            return dict(self.view)

    def _wait(self, delay, *, interrupt=True):
        with self.lock:
            until = time.monotonic() + min(delay, max(0, self.ticket.deadline - time.time()))
            self.lock.wait_for(lambda: interrupt and self.cancelled, timeout=max(0, until - time.monotonic()))
        self._check_time()

    def _check_time(self):
        if time.time() >= self.ticket.deadline:
            raise ClaimError("fresh_claim_required" if self.accepting else "expired")

    def _execute(self):
        from storage.importer import ensure_sqlite_state

        if self.locale not in ("en", "zh"):
            raise ClaimError("invalid_request")
        if self.mode == "desktop":
            if not isinstance(self, DesktopClaim) or self.constrained:
                raise ClaimError("invalid_request")
            # Recovery itself may replay an earlier request. Check the local authority before
            # touching that journal, and check the actual issuer again before ClaimsClient.start.
            with _claim_config_lock(self._home):
                if local._config().remote_access.vibe_cloud.backend_url not in ("https://avibe.bot", "https://avibe.bot/"):
                    raise ClaimError("invalid_backend")
        if self.own and self.mode != "login":
            raise ClaimError("sign_in_unavailable")
        source = (_BoundSource.load(self.on_bound) if self.constrained else
                  self.own.load() if self.own else _Source.load(self.on_bound, self._home))
        if self.mode == "desktop" and source.backend not in ("https://avibe.bot", "https://avibe.bot/"):
            raise ClaimError("invalid_backend")
        self.previous_expiry = _outcome().get("expires_at") if not self.constrained else None
        if not text(source.device, 120):
            raise ClaimError("invalid_device_name")
        client = source.client()
        state = secrets.token_urlsafe(32) if from_page(self.mode) else ""
        if self.mode == "desktop" and self.cancelled:
            self.update("declined")
            return
        self._check_home()
        if self.begin is not None:
            self.begin()  # Under the claim's lock and before anything is asked for: one process at a time is here.
        try:
            ticket = client.start(source.installation, source.device, self.mode, self.locale, origin=self.origin, state=state)
        except ClaimError as exc:
            if exc.code != "mode_refused":
                raise
            if self.own:  # Only the new word brings the same Avibe back.
                raise ClaimError("sign_in_unavailable") from None
            self.mode = OLDER_MODE[self.mode]
            ticket = client.start(source.installation, source.device, self.mode, self.locale, origin=self.origin, state=state)
        if self.own:
            ticket = replace(ticket, url=link_to(ticket.url, source.instance))
        self.ticket = ticket
        self._cleanup_client = client
        self._check_time()
        with self.lock:
            if self.mode == "desktop" and self.cancelled:
                self.update("declined")
                return
            self.update("pending")
            if from_page(self.mode):
                self._browser = secrets.token_urlsafe(32)
                if self.constrained:
                    self.reset_browser = reset_browser_token(self._browser)
                self._proof = return_proof(state, ticket.id)
                self.first = ({"claim_id": ticket.id, "expires_at": ticket.expiry, "form": {
                    "method": "POST", "action": client.base + "/api/v1/claims/redirect-entry",
                    "fields": {"user_code": ticket.code, "redirect_state": state}, "referrer_policy": "strict-origin",
                }}, self._browser)
                if self.previous_expiry:
                    self.first[0]["previous_claim_expires_at"] = self.previous_expiry
            self.ready.set()
        del state
        if self.show is not None:
            self.show(ticket.url)
        if from_page(self.mode):
            with self.lock:
                self.lock.wait_for(lambda: self.returned or self.cancelled, timeout=max(0, ticket.deadline - time.time()))
        elif self.mode == "desktop":
            self._await_native_arm(ticket, source.device)
        else:
            self._wait(ticket.interval)
        grant = None
        backoff = ticket.interval
        mismatch = other = False
        while True:
            self._check_time()
            try:
                if self.cancelled:
                    # Desktop releases machine admission before best-effort decline I/O
                    # (run's outer finally, _decline_if_live). A cancel avibe.bot already
                    # declined and returned (redirect only) sends nothing more.
                    if self.mode != "desktop" and not self._declined_upstream:
                        self._decline_attempted = True
                        try:
                            client.decline(ticket)
                        except ClaimError as exc:
                            if exc.code in ("control_plane_unreachable", "rate_limited") and self.admit is None:
                                raise  # retried below (the view reads "waiting" meanwhile)
                            # Best effort: a refused decline leaves at most a hold that expires.
                            # Local consent is already fenced, and the person only cancelled. With ``admit``
                            # somebody waits here for this claim to let go: it is said once, never repeated.
                    self.update("declined", code="subject_mismatch" if mismatch else "other_avibe" if other else "declined")
                    return
                if grant is None:
                    self._check_home()
                    try:
                        result = client.observe(ticket)
                    except ConfirmedRefusal as refusal:
                        if not self.constrained or not self.returned:
                            raise ClaimError("installation_unverified") from None
                        source.validate(self._home)
                        with self.lock:
                            if self.cancelled:
                                continue
                            self._decline_attempted = True  # Already terminal; there is no grant to decline.
                            self.refused_revision = source.revision
                            self.update("error", code="installation_unverified", reason_code=refusal.reason,
                                        **({"owner_hint": refusal.owner_hint} if refusal.owner_hint else {}))
                        return
                    except ClaimError as error:
                        if from_page(self.mode) and not self.constrained:
                            if error.code in ("rate_limited", "control_plane_unreachable"):
                                self._wait(max(1, error.retry_after), interrupt=False)
                                raise ClaimError("invalid_return") from None
                            # Preserve terminal producer errors. In particular, an unavailable
                            # binding is not a bad return proof.
                            raise
                        raise
                    # A desktop sheet may have closed while the read was in flight.
                    # Discard even a valid grant before doing any local preflight work.
                    if self.mode == "desktop" and self.cancelled:
                        continue
                    if from_page(self.mode) and isinstance(result, Pending):
                        self._wait(result.delay, interrupt=False)
                        raise ClaimError("invalid_return")
                    if isinstance(result, Grant):
                        if self.own:
                            # Only the owner of this very Avibe can give it, and it opened this computer before: nothing is
                            # left to ask, unless somebody is at a terminal.
                            other = result.instance != source.instance
                            approved = not other and (self.confirm is None or self._asked(result))
                        elif from_page(self.mode):
                            approved = self.returned and redirect_origin_allows_auto_accept(
                                self.origin, admitted_owner=self.admitted_owner,
                            )
                        elif self.mode == "desktop":
                            approved = self._matches_arm(result)
                            mismatch = self.expected != result.subject
                        elif self.expected is not None:
                            approved = self.expected == result.subject
                            mismatch = not approved
                        elif self.expected_account is not None:
                            # Compared once. From here on the account's subject is what is accepted.
                            approved = _names(self.expected_account, result)
                            mismatch = not approved
                        else:
                            approved = self.mode in ("login", "link") and self.confirm is not None and self._asked(result)
                        if not approved:
                            self.cancelled = True
                            continue
                        source.validate(self._home)
                        if remote_access._pairing_local_write_preflight():
                            raise ClaimError("local_binding_unavailable")
                        self._check_home()
                        remote_access._run_pending_deferred_context_migration()
                        self._check_home()
                        ensure_sqlite_state()
                        with self.lock:
                            if self.cancelled:
                                continue
                            self._check_time()
                            if self.admit is not None and self.admit(ticket.id, result) is not True:
                                self.cancelled = True  # Withdrawn meanwhile, in another process.
                                continue
                            # Write before sending: a crash from here until durable pairing handoff is ambiguous.
                            _record_attempt(ticket, self._home, constrained=self.constrained)
                            self.accepting, grant = True, result
                            self.update("accepting", account={"email": grant.email}, hostname=grant.hostname)
                        continue
                else:
                    source.validate(self._home)
                    result = client.accept(ticket, grant)
                    self._check_home()  # the network wait does not pin the pairing destination
                    if not isinstance(result, Pending):
                        # Accept was dispatched, so a mismatch is ambiguous. Never persist a key for another instance.
                        # A new name has no prior id; an issuer that says the hostname already belonged to one is the same refusal.
                        if self.mode == "desktop" and (
                            self._target.existing_id not in (None, result.instance_id)
                            or self._target.existing_id is None and result.binding_disposition == "existing"
                        ):
                            raise ClaimError("fresh_claim_required")
                        if self.own and result.instance_id != source.instance:
                            raise ClaimError("fresh_claim_required")
                        self.update("pairing")
                        health = self.own is not None and _health_connected()
                        paired = remote_access.pair_personal_claim(
                            key=result.key, backend_url=client.base, device=source.device, revision=source.revision,
                            installation=source.installation, subject=grant.subject, claim_id=ticket.id,
                            instance_id=result.instance_id, hostname=grant.hostname,
                            **({"binding_disposition": result.binding_disposition} if self.constrained else {}),
                            **({"plain": True} if result.plain else {}),
                            **({"same_avibe": True, "damaged": source.damaged} if self.own else {}),
                        )
                        self._check_home()
                        if not paired.get("ok"):
                            if paired.get("error") in ("local_binding_changed", "pairing_superseded_after_redeem"):
                                raise ClaimError("local_binding_changed")
                            left = _journal_for(ticket.id, self._home)
                            # Without a saved request there is nothing to continue: only a new link, which may replace it.
                            raise ClaimError("pairing_recovery_required" if left and not unanswered(left) else "fresh_claim_required")
                        if self.mode == "desktop":
                            # Private only: retain the actual redeemed target, not just the
                            # hostname in the public flow view or a later catalog row.
                            self._publication = DesktopPublication(ticket.id, result.instance_id, source.installation, grant.hostname)
                        if self.on_bound:
                            self.on_bound()
                        self.update("bound", account={"email": grant.email}, hostname=grant.hostname,
                                    **({"organization": grant.organization} if grant.organization else {}),
                                    **({"replaces": grant.replaces} if grant.replaces else {}),
                                    # The same name on both sides: it may be this very computer that comes back to its address.
                                    **({"replaces_perhaps": True} if grant.replaces and grant.replaces == source.device else {}),
                                    **({"shared": True} if grant.shared else {}),
                                    **({"health_reconnect": True} if health else {}),
                                    **({"binding_disposition": paired["binding_disposition"]} if self.constrained else {}))
                        return
                delay = max(ticket.interval, result.delay)
                backoff = ticket.interval
            except ClaimError as exc:
                if exc.code not in ("control_plane_unreachable", "rate_limited"):
                    raise
                delay = max(exc.retry_after, backoff)
                backoff = min(60, max(2, backoff * 2))
                self.update("waiting", code=exc.code, retry_after_seconds=delay)
            # Cancellation fences local consent immediately but may not bypass upstream backoff.
            self._wait(delay, interrupt=(self.mode == "desktop" or self.admit is not None) and not self.accepting)

    def _asked(self, grant) -> bool:
        return self.confirm(
            grant.email, grant.hostname, **({"organization": grant.organization} if grant.organization else {}),
            **({"shared": True} if grant.shared else {}), **({"replaces": grant.replaces} if grant.replaces else {})) is True

    def _decline_if_live(self):
        if (not self.accepting and not self._decline_attempted and self._cleanup_client and self.ticket
                and time.time() < self.ticket.deadline):
            self._decline_attempted = True
            try:
                self._cleanup_client.decline(self.ticket)
            except ClaimError:
                pass  # A lost decline is not proof a hosted reservation was released.
        self._cleanup_client = None

    def _check_home(self):
        if self._home is not None:
            self._home.check()

    def run(self):
        try:
            self._check_home()
            with MigrationFileLock(paths.get_state_dir() / "personal-claim.lock", timeout_seconds=0), admitted('pairing'):
                self._check_home()
                try:
                    self._execute()
                finally:
                    if self.mode != "desktop":
                        self._decline_if_live()
        except (ClaimError, local.LocalInstanceError) as exc:
            self.update("error", code=exc.code, **({"retry_after_seconds": exc.retry_after} if getattr(exc, "retry_after", 0) else {}),
                        **({"confirming_account_email": exc.confirming_account_email}
                           if isinstance(exc, OtherAccountRefusal) else {}))
        except OperationBusy:
            self.update("error", code="operation_in_progress")
        except MigrationLockTimeout:
            self.update("error", code="claim_in_progress")
        except Exception:
            # Request bodies, exception locals and underlying HTTP detail are not diagnostics.
            self.update("error", code="fresh_claim_required" if self.accepting else "local_claim_unavailable")
        finally:
            if self.mode == "desktop":
                self._decline_if_live()
            self._browser = self._proof = None
            self.confirm = self.show = None
            self.ready.set()
        return dict(self.view)


def _matches(expected, actual):
    return isinstance(actual, str) and actual.isascii() and hmac.compare_digest(expected, actual)


def _journal_for(claim_id, home=None):
    with _claim_config_lock(home):
        record = local._pending()
        return record if record and record.get("personal_claim", {}).get("claim_id") == claim_id else None


def recover_pairing(claim_id: str) -> dict:
    """Retry only the existing guarded pairing request, not the one-shot claim acceptance."""
    with MigrationFileLock(paths.get_state_dir() / "personal-claim.lock", timeout_seconds=0):
        record = _journal_for(claim_id)
        if not record or "binding_disposition" in record["personal_claim"] or unanswered(record):
            raise ClaimError("fresh_claim_required")
        if record["phase"] == "prepared":
            result = remote_access._retry_installation_pairing(record)
        else:
            result = remote_access._persist_pairing(None, device_name=record["device_name"], operation_id=record["operation_id"])
        if not result.get("ok"):
            return {"state": "error", "code": "pairing_recovery_required" if _journal_for(claim_id) else "fresh_claim_required"}
        return {"state": "bound", "claim_id": claim_id}


def _names(named: str, grant: Grant) -> bool:
    """Whether a named account is the one that confirmed: its id, or its whole address, A to Z in either case."""
    if "@" not in named:
        return hmac.compare_digest(named.encode(), grant.subject.encode())
    fold = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")
    return hmac.compare_digest(named.translate(fold).encode(), grant.email.translate(fold).encode())


def link_claim(*, begin: Callable[[], None], show_link: Callable[[str], None], expected_account: str,
               admit: Callable[[str, Grant], bool], locale="en") -> _Flow:
    """A link claim whose account was named beforehand; its caller runs it, and may cancel it from another thread.

    ``begin()`` comes before the first request. ``admit(claim_id, grant)`` is the last word before the account is accepted: anything but True declines.
    """
    if not text(expected_account, 254) or not callable(begin) or not callable(show_link) or not callable(admit):
        raise ClaimError("link_confirmation_required")
    return _Flow("login", locale, expected_account=expected_account, admit=admit, begin=begin, show=show_link)


def binding_from(claim_id: str) -> bool | None:
    """Whether this computer's binding came from this claim; None while that cannot be said (yet)."""
    with config_file_lock():
        bound = _outcome().get("bound", {})
        cloud = local._config().remote_access.vibe_cloud
        if not cloud.instance_id or not bound:
            return None
        if bound["claim_id"] != claim_id:
            return False
        return _binding_stamp(remote_access._pairing_identity_from_cloud(cloud)) == bound["generation"] or None


def run_link(*, show_link: Callable[[str], None], expected_subject: str | None = None,
             confirm: Callable[..., bool] | None = None, locale="en", own: type[SameAvibeSource] | None = None) -> dict:
    """Supply either a predeclared stable subject or a trusted interactive confirmation adapter.

    ``own``: this computer has an Avibe already, with or without its credentials, and only that one is taken.
    """
    if ((expected_subject is None) == (confirm is None) or expected_subject is not None and not text(expected_subject, 200)
            or confirm is not None and not callable(confirm) or not callable(show_link)):
        return {"state": "error", "code": "link_confirmation_required"}
    return _Flow("login", locale, own=own, expected=expected_subject, confirm=confirm, show=show_link).run()


@dataclass(frozen=True, repr=False)
class DesktopPublication:
    claim_id: str
    instance_id: str
    installation: str
    hostname: str


@dataclass(frozen=True, repr=False)
class _ReviewedTarget:
    hostname: str
    existing_id: str | None


class DesktopClaim(_Flow):
    """Machine end of one private conversation; not an HTTP, CLI or Harness operation.

    Rust owns the account read/grant. This object owns the local source, verifier, ticket,
    issuer acknowledgement and the final machine decision. It never opens a URL.
    """

    def __init__(self, *, home: ClaimHome, signed_in_subject: str, publish_ticket: Callable[[dict], None], locale="en"):
        if not isinstance(home, ClaimHome) or not text(signed_in_subject, 200) or not callable(publish_ticket):
            raise ClaimError("invalid_request")
        super().__init__("desktop", locale, expected=signed_in_subject)
        self._home = home
        self._publish_ticket = publish_ticket
        self._target: _ReviewedTarget | None = None
        self._publication: DesktopPublication | None = None
        self._used = False

    def take_publication(self) -> DesktopPublication:
        # Only after the worker returns on the original pipe, never from a
        # restored journal or another observation. Not permission to pair again.
        publication, self._publication = self._publication, None
        if not publication or not self.ticket or self.ticket.id != publication.claim_id:
            raise ClaimError("local_binding_changed")
        return publication

    def run(self):
        with self.lock:
            if self._used:
                raise ClaimError("invalid_request")
            self._used = True
            if self.cancelled:
                return {"state": "declined"}
        # Only this synchronous worker's journal operations inherit the admission.
        with remote_access._with_pairing_home(self._check_home):
            return super().run()

    def _await_native_arm(self, ticket, device):
        # Emit only this projection over the private pipe. Never send the verifier, local
        # installation ID, a grant, or a pairing key to Rust.
        self._publish_ticket({"claim_id": ticket.id, "user_code": ticket.code, "user_url": ticket.url,
                              "mode": "desktop", "device_name": device, "expires_at": ticket.expiry,
                              "ordinary_decision_readback": ticket.ordinary_decision_readback})
        with self.lock:
            self.lock.wait_for(lambda: self._target is not None or self.cancelled,
                               timeout=max(0, ticket.deadline - time.time()))
            self._check_time()

    def arm(self, *, claim_id, kind, hostname, existing_instance_id):
        """Only the private adapter may call this after Rust validates its submitted review."""
        with self.lock:
            t = self.ticket
            if (not t or not _matches(t.id, claim_id) or self.view.get("state") != "pending"
                    or self.cancelled or self.accepting or self._target is not None):
                raise ClaimError("decision_changed")
            self._check_time()
            if (not _valid_hostname(hostname) or kind not in ("new", "existing")
                    or (kind == "new" and existing_instance_id is not None)
                    or (kind == "existing" and not text(existing_instance_id, 120))):
                raise ClaimError("decision_changed")
            if kind == "existing" and not t.ordinary_decision_readback:
                raise ClaimError("local_runtime_upgrade_required")
            self._target = _ReviewedTarget(hostname, existing_instance_id)
            self.lock.notify_all()

    def _matches_arm(self, grant):
        target = self._target
        return (target is not None and self.expected == grant.subject and target.hostname == grant.hostname
                and (target.existing_id is None or self.ticket.ordinary_decision_readback))


def reset_browser_token(callback_nonce):
    return hmac.digest(callback_nonce.encode('ascii'), b'avibe-rebind-reset-browser:v1', 'sha256').hex()


_RESET_REASONS = frozenset({'other_account', 'predecessor_unrecoverable'})


class _RebindFlow(_Flow):
    constrained = True
    reset_browser = None
    reset_confirmation = None
    reset_expiry = 0.
    reset_action = None
    unbind_evidence = None
    unbind_operation = None

    def cancel(self):
        with self.lock:
            result = super().cancel()
            self.reset_browser = self.reset_confirmation = None
            return result

    def _execute(self):
        if self.mode != "redirect" or not self.admitted_owner or not loopback_origin(self.origin):
            raise ClaimError("local_operator_required")
        super()._execute()


class RedirectClaims:
    flow_type = _Flow

    @staticmethod
    def _mode():
        """This Avibe redeems an ordinary key too, so avibe.bot offers what comes with one."""
        return "page"

    def __init__(self):
        self._lock = threading.Lock()
        self._flow = None

    def start(self, origin: str, locale: str, *, admitted_owner: bool, on_bound=None):
        if not redirect_origin_allows_auto_accept(origin, admitted_owner=admitted_owner):
            raise ClaimError("link_required")
        with self._lock:
            if self._flow and self._flow.view["state"] not in ("bound", "error", "declined"):
                with self._flow.lock:
                    ticket = self._flow.ticket
                    raise ClaimError("claim_in_progress", 0 if ticket else 1,
                                     claim_id=ticket.id if ticket else None, expires_at=ticket.expiry if ticket else None)
            flow = self._flow = self.flow_type(self._mode(), locale, origin=origin, admitted_owner=admitted_owner, on_bound=on_bound)
            threading.Thread(target=flow.run, name="personal-claim", daemon=True).start()
        flow.ready.wait()
        with flow.lock:
            if flow.first is None:
                raise ClaimError(flow.view.get("code", "local_claim_unavailable"), flow.view.get("retry_after_seconds", 0))
            first, flow.first = flow.first, None
            return first

    def recognizes(self, claim_id):
        with self._lock:
            return bool(self._flow and self._flow.ticket and self._flow.ticket.id == claim_id)

    def _get(self, claim_id):
        with self._lock:
            f = self._flow
            if not f or not f.ticket or f.ticket.id != claim_id:
                raise ClaimError("claim_unavailable")
            return f

    def state(self, claim_id):
        try:
            f = self._get(claim_id)
        except ClaimError:
            view = None
        else:
            with f.lock:
                view = dict(f.view)
            if view["state"] not in ("bound", "error"):
                return view
        with config_file_lock():
            record = _journal_for(claim_id)
            if record and not unanswered(record) and ("binding_disposition" in record["personal_claim"]) == self.flow_type.constrained:
                code = 'issuer_replay_refused' if remote_access._issuer_replay_refused(record) else 'pairing_recovery_required'
                return {"state": "error", "code": code}
            saved = _outcome(self.flow_type.constrained)
            bound = saved.get("bound", {})
            if bound.get("claim_id") == claim_id:
                try:
                    identity = remote_access._pairing_identity_from_cloud(local._config().remote_access.vibe_cloud)
                except RemoteCredentialUnavailable:
                    raise ClaimError("claim_unavailable") from None  # Whether it still stands cannot be read.
                if _binding_stamp(identity) != bound["generation"]:
                    return {"state": "error", "code": "local_binding_changed"}
                if view and view["state"] == "bound":
                    return view
                return {"state": "bound", **({"binding_disposition": bound["binding_disposition"]}
                        if self.flow_type.constrained and bound.get("binding_disposition") in ("new", "existing") else {})}
            if saved.get("claim_id") == claim_id and (view is None or view.get("code") == "pairing_recovery_required"):
                return {"state": "error", "code": "fresh_claim_required", "expires_at": saved.get("expires_at")}
        if view is not None:
            return {"state": "error", "code": "local_binding_changed"} if view["state"] == "bound" else view
        raise ClaimError("claim_unavailable")

    def cancel(self, claim_id):
        return self._get(claim_id).cancel()

    def callback_fields(self, claim_id, fields, cookies, origin, *, direct):
        # The live machine-side flow, not the URL, selects cookie and proof grammar.
        flow = self._get(claim_id)
        expected = {"claim_id", "state"}
        cookie_name = "avibe_claim_browser"
        if flow.constrained:
            if not direct:
                raise ClaimError("invalid_return")
            expected.add(token := "callback_token")
            cookie_name = "avibe_rebind_browser"
        elif flow.mode == "page":
            expected.add(token := "return_token")
        else:
            token = None
        data = dict(fields)
        nonces = [value for name, value in cookies if name == cookie_name]
        if data.get("outcome") == "declined":
            # Cancelled at avibe.bot: the same shape for both kinds, never a callback token.
            expected = {"claim_id", "state", "outcome"}
        if len(fields) != len(expected) or set(data) != expected or data["claim_id"] != claim_id or len(nonces) != 1:
            raise ClaimError("invalid_return")
        if "outcome" in data:
            flow.declined_by_return(origin, nonces[0], data["state"])
        else:
            flow.callback(origin, nonces[0], data["state"], token=data.get(token))
        return cookie_name

    def callback(self, claim_id, origin, browser, state):
        self._get(claim_id).callback(origin, browser, state)


class SignInClaims(RedirectClaims):
    """The page's way out of a damaged binding: the link of `vibe remote login`, for the Avibe this computer had."""

    def start(self, locale: str, *, on_bound=None):
        with self._lock:
            if self._flow and self._flow.view["state"] not in ("bound", "error", "declined"):
                with self._flow.lock:
                    ticket = self._flow.ticket
                    raise ClaimError("claim_in_progress", 0 if ticket else 1,
                                     claim_id=ticket.id if ticket else None, expires_at=ticket.expiry if ticket else None)
            flow = self._flow = _Flow("login", locale, own=DamagedSource, on_bound=on_bound)
            threading.Thread(target=flow.run, name="personal-claim", daemon=True).start()
        flow.ready.wait()
        with flow.lock:
            if not flow.ticket:
                raise ClaimError(flow.view.get("code", "local_claim_unavailable"), flow.view.get("retry_after_seconds", 0))
            return {"claim_id": flow.ticket.id, "user_url": flow.ticket.url, "expires_at": flow.ticket.expiry}

    def state(self, claim_id):
        """While he may still open the link, it is said again: he may have left the page or closed the tab."""
        view = super().state(claim_id)
        return {**view, "user_url": self._get(claim_id).ticket.url} if view["state"] in ("pending", "waiting") else view

    def attempt(self):
        """The one under way. An ended one is not asked: how it stands is read with the binding's credentials."""
        ended = ("bound", "error", "declined")
        with self._lock:
            flow = self._flow
        if not flow or not flow.ticket or flow.view["state"] in ended:
            return None
        view = self.state(flow.ticket.id)
        return view if view["state"] not in ended else None


def tunnel_renewed_elsewhere(config) -> bool:
    """True only when this computer's current binding was refused renewal as renewed elsewhere.

    Local and read-only: never raises and never asks the network.
    """
    if config is None:
        return False
    try:
        from vibe import binding_health, tunnel_renewal
        from vibe.binding_admission import reset_in_progress

        if reset_in_progress():
            return False
        pending = local._pending()
        if pending is not None and not remote_access._issuer_replay_refused(pending):
            return False
        cloud = config.remote_access.vibe_cloud
        if not (cloud.instance_id and cloud.has_credential('instance_secret') and cloud.backend_url):
            return False
        if binding_health.rejected_at(config) is not None:
            return False
        status = tunnel_renewal.status(config)
        return status.get('renewal') == 'refused' and status.get('renewal_reason') == 'renewed_elsewhere'
    except Exception:
        return False


class RebindClaims(RedirectClaims):
    flow_type = _RebindFlow

    @staticmethod
    def _mode():
        return "redirect"

    def state(self, claim_id):
        view = super().state(claim_id)
        if view.get("reason_code"):
            flow = self._get(claim_id)
            with config_file_lock():
                revision = local.claim_revision(local._config(), local._installation_id(), local._pending())
            if flow.refused_revision != revision:
                return {"state": "error", "code": "local_binding_changed"}
            if time.time() >= flow.ticket.deadline:
                return {"state": "error", "code": "expired"}
        return view

    def reset_request(self, claim_id, origin, browser, *, confirmation=None, action='legacy'):
        """Preview never seals. Confirm requires the same browser, generation and unspent nonce."""
        from datetime import datetime, timezone
        from vibe import binding_reset
        from storage.mobile_store import health_held

        if action == 'legacy':
            # The page that confirmed only a local reset predates deleting on avibe.bot first.
            raise ClaimError('reload_required')
        try:
            with config_file_lock(before_lock=lambda: admitted('reset'), fresh=True, release_config=True):
                # Serialize superseding start/cancel with the validation + seal, not the cleanup.
                with self._lock:
                    flow = self._flow
                    if flow is None or not flow.ticket or flow.ticket.id != claim_id:
                        raise ClaimError('reset_not_eligible')
                    with flow.lock, config_file_lock():
                        now = time.time()
                        if (not flow.returned or flow.accepting or flow.cancelled or origin != flow.origin
                                or not flow.reset_browser or not _matches(flow.reset_browser, browser)
                                or flow.view.get('code') != 'installation_unverified'
                                or flow.view.get('reason_code') not in _RESET_REASONS or now >= flow.ticket.deadline):
                            raise ClaimError('reset_not_eligible')
                        cfg = local._config()
                        _, custody = resolve_remote_access(cfg)
                        if custody.error:
                            raise ClaimError(custody.error)
                        if local.claim_revision(cfg, local._installation_id(), local._pending()) != flow.refused_revision:
                            raise ClaimError('local_binding_changed')
                        if action not in ('unbind', 'local_after_refusal'):
                            raise ClaimError('invalid_request')
                        if action == 'local_after_refusal':
                            from vibe import binding_unbind, binding_admission
                            if (not flow.unbind_operation or binding_admission.reset_in_progress() or
                                    binding_unbind.last_result(cfg, operation=flow.unbind_operation) !=
                                    {'state': 'not_unbound', 'reason_code': 'invalid_credential'}):
                                raise ClaimError('reset_not_eligible')
                        elif flow.unbind_operation:
                            raise ClaimError('reset_not_eligible')
                        if confirmation is None:
                            # A reset clears kept history too, even with no phone linked.
                            connected = health_held()
                            if action == 'unbind':
                                flow.unbind_evidence = binding_reset._unbind_candidate(cfg)
                            flow.reset_action = action
                            flow.reset_expiry = min(now + 120, flow.ticket.deadline)
                            flow.reset_confirmation = secrets.token_urlsafe(32)
                            return {'confirmation_id': flow.reset_confirmation, 'health_connected': connected,
                                    'expires_at': datetime.fromtimestamp(flow.reset_expiry, timezone.utc).isoformat(),
                                    **({'action': action, 'instance_id': cfg.remote_access.vibe_cloud.instance_id}
                                       if action != 'legacy' else {})}
                        if flow.reset_action != action or not flow.reset_confirmation or not _matches(flow.reset_confirmation, confirmation):
                            raise ClaimError('reset_not_eligible')
                        if now >= flow.reset_expiry:
                            raise ClaimError('confirmation_expired')
                        if action != 'unbind':
                            binding_reset._seal(cfg)
                            flow.reset_browser = None
                        flow.reset_confirmation = None
                    if action == 'unbind':
                        flow.unbind_operation = binding_reset.seal_unbind(flow.unbind_evidence)
                if action == 'unbind':
                    return binding_reset.stop_sealed_unbind()
                try:
                    return binding_reset.resume()
                except Exception:
                    return {'state': 'resetting'}  # The sealed marker retains exclusive ownership.
        except OperationBusy:
            raise ClaimError('operation_in_progress') from None

    def overview(self):
        view = self._overview()
        if 'can_sign_in' in view:
            # Outside the config lock: a flow takes that one while it holds its own.
            view['attempt'] = sign_in_claims.attempt()
        return view

    def _overview(self):
        from vibe import binding_health, binding_reset, instance_address
        from vibe.binding_admission import reset_in_progress

        # No issuer probe, reconciliation or grant mutation on a page refresh.
        with config_file_lock():
            if reset_in_progress():
                try:
                    binding_reset._verify_stage(binding_reset._read(), local._config())
                    state = 'resetting'
                except (ClaimError, OSError, ValueError):
                    state = 'reset_repair_required'
                return {'binding_state': state, 'can_start': False, 'unavailable_reason': state,
                        'next_action': None, 'reason_code': None, 'attempt': None,
                        'connector_still_running': remote_access._is_cloudflared_pid(remote_access._read_pid())}
            cfg, pending = local._config(), local._pending()
            cloud = cfg.remote_access.vibe_cloud
            bound = bool(cloud.instance_id and cloud.has_credential('instance_secret') and cloud.backend_url)
            refused = remote_access._issuer_replay_refused(pending)
            recovering = pending is not None and not refused
            _, custody = resolve_remote_access(cfg)
            if custody.error and cloud.instance_id:
                repair = custody.state == 'needs_reentry' and (not recovering or unanswered(pending))
                return {'binding_state': custody.state, 'can_start': False, 'unavailable_reason': custody.state,
                        'next_action': 'confirm_as_new' if repair else None, 'reason_code': custody.error,
                        'can_sign_in': repair,
                        'connector_still_running': remote_access._is_cloudflared_pid(remote_access._read_pid())}
            state = ("pairing_recovery_required" if recovering else
                     "binding_rejected" if bound and binding_health.rejected_at(cfg) is not None else
                     "bound" if bound else "unpaired")
            if not bound and any((cloud.instance_id, cloud.client_id, cloud.has_any_credential())):
                raise ClaimError("local_binding_unavailable")
            local._installation_id()  # A damaged correlation file is not an unpaired computer.
            renewed_elsewhere = state == "bound" and tunnel_renewed_elsewhere(cfg)
        with self._lock:
            flow = self._flow
            claim_id = flow.ticket.id if flow and flow.ticket else None
        attempt = self.state(claim_id) if claim_id else None
        active = flow and (not attempt or attempt["state"] not in ("error", "bound", "declined"))
        unavailable = ("pairing_recovery_required" if recovering else "not_bound" if not bound else
                       "operation_in_progress" if active or instance_address._journal(instance_address._binding_from_config(cfg)) is not None else None)
        eligible = (unavailable is None and (attempt or {}).get('reason_code') in _RESET_REASONS
                    and flow and flow.reset_browser is not None)
        return {"binding_state": state, "connector_still_running": remote_access._is_cloudflared_pid(remote_access._read_pid()),
                "can_start": unavailable is None, "unavailable_reason": unavailable, "attempt": attempt,
                "next_action": "confirm_as_new" if eligible else "rebind" if unavailable is None else None,
                "reason_code": (attempt or {}).get("reason_code") or ('issuer_replay_refused' if refused else None),
                **({"tunnel_renewed_elsewhere": True} if renewed_elsewhere else {})}


redirect_claims = RedirectClaims()
rebind_claims = RebindClaims()
sign_in_claims = SignInClaims()


def callback_service(claim_id):
    services = [svc for svc in (redirect_claims, rebind_claims) if svc.recognizes(claim_id)]
    if len(services) != 1:
        raise ClaimError("claim_unavailable")
    return services[0]
