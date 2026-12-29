"""Executable invalidator x consumer matrix for browser account continuity.

Every applicable cell builds the same hermetic world, drives one real consumer
to its decisive window, commits one real invalidation inside that window, and
then asserts the consumer's final local effect against the durable state
captured at the moment the invalidation committed.

The decisive window lies after the consumer obtained the result or authority
it will apply and before its final check: a held account-service reply, the
return of a preflight that a later writer must repeat, the decision capture
that precedes the final writer, or the start of an in-memory delivery. Two
lock phases repeat representative cells with the invalidation committed by
another thread while the consumer is about to take the real config lock or
open its SQLite writer.

Expected outcomes follow the single-commit-point rule; see
docs/plans/browser-continuity-matrix/MATRIX-STATUS.md for the legend.

A cell that fails on the target commit is red. It is reported as xfail only
when the invalidation committed and the oracle failed with that cell's named
symptom; a missed seam, a failed invalidator, a setup error, an unexpected
exception, or a red cell that passes all fail the suite.
"""

from __future__ import annotations

import asyncio
import json
import shutil
import threading
import time
from dataclasses import dataclass, replace
from types import SimpleNamespace

import pytest

from config import v2_config
from config.v2_config import V2Config
from core import device_channel_release
from core.browser_channel_contract import Click, SnapshotResult
from core.handlers import browser_account_channel, browser_channel, devices
from core.mobile_health_contract import MobileError
from storage import device_channel_registry as registry
from storage.device_channel_registry import settings_writer
from tests import browser_continuity_endpoint as endpoint
from tests import browser_continuity_world as world_kit
from tests.browser_continuity_world import (
    APPLIED, CURRENT, DROPPED, FRESH, NA, PENDING, RECONNECT, UNKNOWN, SetupError, require,
)
from vibe import browser_channel_identity as identity
from vibe import remote_access

# Refusals that would tell the browser its link is permanently gone.
_DEFINITIVE = {"invalid_link", "credential_retired", "link_revoked", "credential_reused"}
# Protocol verdicts that settle a handover request.
_SETTLED = {"accepted", "declined", "request_settled", "request_cancelled", "request_expired", "request_unknown"}
# Invalidators whose own writer revokes the link. A definitive answer that a
# consumer derives from that current local row is the truth, not a stale result.
_REVOKING = {"link_revoked", "owner_changed", "pairing_retired"}


@pytest.fixture(scope="module")
def template(tmp_path_factory):
    return world_kit.prepare(tmp_path_factory.mktemp("continuity-template"))


@pytest.fixture(autouse=True)
def _release_home(tmp_path):
    """Remove each cell's copied home (about 2 MB) as soon as the cell ends.

    pytest keeps every tmp_path until the session ends, so hundreds of cells
    would otherwise hold a gigabyte of RAM-backed CI temp space.
    """
    yield
    shutil.rmtree(tmp_path, ignore_errors=True)


@pytest.fixture(scope="module")
def unpublished(tmp_path_factory):
    return world_kit.prepare(tmp_path_factory.mktemp("continuity-unpublished"), published=False)


@pytest.fixture
def world(monkeypatch, tmp_path, template):
    monkeypatch.setattr(browser_channel, "SNAPSHOT_RECONNECT_WAIT", 0.3)
    monkeypatch.setattr(browser_channel, "SNAPSHOT_TIMEOUT", 2.0)
    return world_kit.build(monkeypatch, tmp_path, template)


# ---------------------------------------------------------------------------
# Invalidators: each calls the production writer that makes the change.
# ---------------------------------------------------------------------------

class Clock:
    """Offsets applied by the clock invalidators.

    Monotonic time moves for every module, so an implementation's freshness
    bound sees it wherever it lives. Event loops keep real time so asyncio
    timeouts still measure the test. Wall time moves only where link and
    observation expiry read it.
    """

    def __init__(self):
        self.wall = 0.0
        self.monotonic = 0.0
        self.suspended = 0

    def install(self, monkeypatch):
        real_time, real_monotonic = time.time, time.monotonic

        def monotonic():
            return real_monotonic() + self.monotonic

        monkeypatch.setattr(time, "monotonic", monotonic)
        monkeypatch.setattr(asyncio.base_events.BaseEventLoop, "time", lambda loop: real_monotonic())
        shim = SimpleNamespace(time=lambda: real_time() + self.wall, monotonic=monotonic, sleep=time.sleep)
        for module in (browser_channel, devices):
            monkeypatch.setattr(module, "time", shim)


def _none(world):
    pass


def _receipt_rollover(world):
    # A scope reissue with the same account binding: the registrar keeps the
    # binding and the Controller writes a new local receipt.
    config = V2Config.load(recover=False)
    config.remote_access.vibe_cloud.public_url = "https://renamed.test"
    config.save()
    world.replacement = world.publish()
    require(world.replacement.binding_id == world.registration.binding_id, "rollover changed the binding")
    require(world.replacement.receipt_id != world.registration.receipt_id, "rollover kept the receipt")


def _config_credentials_replaced(world):
    config = V2Config.load(recover=False)
    config.remote_access.vibe_cloud.instance_secret = "replacement-instance-secret"
    config.save()


def _config_damaged(world):
    # An outside edit leaves the pairing intact but makes the file need repair.
    from config import paths
    from config.atomic_io import write_atomic
    from vibe.system_secrets import remote_config_lock

    with remote_config_lock():
        path = paths.get_config_path()
        document = json.loads(path.read_text())
        document["slack"] = "damaged"
        write_atomic(path, json.dumps(document).encode())
    require(V2Config.load().load_warnings, "the outside edit left no load warning")


def _channel_closed(world):
    from vibe import browser_channel_setting as setting

    setting.save_choice(False, world.owner, expected_decision=device_channel_release.decision_id(world.lifetime))


def _controller_stopped(world):
    device_channel_release.stop_browser_controller(world.lifetime)


def _controller_handover(world):
    device_channel_release.stop_browser_controller(world.lifetime)
    world.successor = device_channel_release.start_browser_controller()
    require(world.successor is not None and world.successor != world.lifetime, "no successor Controller started")


def _pairing_retired(world):
    from storage import device_registry
    from vibe.account_session_revoke import pairing_epoch

    config = V2Config.load()
    device_registry.retire_binding(remote_access.device_binding(config), epoch=pairing_epoch(config),
                                   now=int(time.time()))


def _reset_marker(world):
    from vibe import binding_reset

    binding_reset._save({"phase": "local"})


def _link_revoked(world):
    link = world.usable_link()
    require(link is not None, "no usable link to revoke")
    with settings_writer() as db:
        registry.end_signed_scope(db, link["binding"], world_kit.LINKED_SUBJECT, owner=False, caller=None,
                                  device_id=link["device_id"], keeper_device=None, now=int(time.time()))


def _owner_changed(world):
    # Any process's owner probe commits the contrary observation and its
    # revocations, whether or not its own operation then proceeds.
    world.owner_subject = "replacement-owner"
    try:
        devices._live_observation()
    except MobileError:
        pass
    require(world.usable_link() is None, "the contrary observation revoked nothing")


def _observation_expired(world):
    world.clock.suspended = 181


def _assertion_expired(world):
    world.clock.wall = 60 + identity.ASSERTION_CLOCK_LEEWAY_SECONDS + 5


def _authority_aged(world):
    world.clock.monotonic = browser_channel.ACCOUNT_IDLE_MAX_AGE + 1


def _rollover_with_channel_closed(world):
    _receipt_rollover(world)
    _channel_closed(world)


def _rollover_with_config_damaged(world):
    _receipt_rollover(world)
    _config_damaged(world)


def _hold_ended(world):
    require(world.hold_id and world.caller, "no hold to end")
    browser_channel._end_chat_grant(world.caller, world.hold_id, **world.operation_decision())


def _hold_transferred(world):
    # The reply writer moves custody of a parked hold to the Turn that received
    # the user's reply. That Turn is not live in this process.
    caller, hold_id = world.caller, world.hold_id
    require(hold_id and caller, "no hold to transfer")
    writer = world.operation_decision()
    if browser_channel._read_grant(hold_id=hold_id)["wait_started_at"] is None:
        browser_channel._park_grant(caller, hold_id, **writer)
    delivery = world_kit.accept_reply(caller, "turn-transferred")
    browser_channel._resume_grants(caller.session_id, "turn-transferred", _turn_role(delivery), (delivery,), **writer)
    require(browser_channel._read_grant(hold_id=hold_id)["owner_turn_id"] == "turn-transferred",
            "the hold was not transferred")


def _turn_role(delivery):
    from storage.models import message_deliveries

    with devices._preflight_read() as db:
        return db.execute(message_deliveries.select().where(
            message_deliveries.c.id == delivery)).mappings().one()["turn_role"]


DURABLE = {
    "none": (_none, "control: no invalidation"),
    "receipt_rollover": (_receipt_rollover, "vibe/browser_channel_identity.py:433-438 (scope reissue, same binding)"),
    "config_credentials_replaced": (_config_credentials_replaced, "config/v2_config.py:5355 V2Config.save"),
    "config_damaged": (_config_damaged, "config/v2_config.py:4774-4800 (load_warnings on an outside edit)"),
    "channel_closed": (_channel_closed, "vibe/browser_channel_setting.py:153-159,172-174"),
    "controller_stopped": (_controller_stopped, "core/device_channel_release.py:186-191"),
    "controller_handover": (_controller_handover, "core/device_channel_release.py:168-191 (stop, then a successor)"),
    "pairing_retired": (_pairing_retired, "storage/device_registry.py:42-91"),
    "reset_marker": (_reset_marker, "vibe/binding_reset.py:43-49"),
    "link_revoked": (_link_revoked, "storage/device_channel_registry.py:599-641 (sign-out)"),
    "owner_changed": (_owner_changed, "storage/device_channel_registry.py:106-115 via core/handlers/devices.py:72-96"),
    "observation_expired": (_observation_expired, "core/handlers/devices.py:104 (180 s observation bound)"),
    "assertion_expired": (_assertion_expired, "storage/browser_account_links.py:46 (exp + leeway)"),
    "authority_aged": (_authority_aged, "core/handlers/browser_channel.py:50-53,1278-1279"),
    "hold_ended": (_hold_ended, "core/handlers/browser_channel.py:1023-1030 (grant writer)"),
    "hold_transferred": (_hold_transferred, "storage/browser_handover_grants.py:68-72 via "
                         "core/handlers/browser_channel.py:1075-1081"),
    "rollover_with_channel_closed": (_rollover_with_channel_closed, "both writers above, rollover first"),
    "rollover_with_config_damaged": (_rollover_with_config_damaged, "both writers above, rollover first"),
}


# ---------------------------------------------------------------------------
# One invalidation and the schedules that commit it.
# ---------------------------------------------------------------------------

class Invalidation:
    """Commit ``row`` once at the consumer's seam and remember the state it left."""

    phase = "await"

    def __init__(self, row, world):
        self.row, self.world = row, world
        self.reached = self.committed = self.serialized = False
        self.error = None
        self.boundary = None
        self.authority_calls = None

    def __call__(self, *args, **kwargs):
        if self.reached:
            return
        self.reached = True
        self.commit()

    def commit(self):
        try:
            DURABLE[self.row][0](self.world)
            self.boundary = self.world.state()
        except BaseException as error:
            self.error = error
            raise
        self.authority_calls = len(self.world.authority.calls)
        self.committed = True


class LockedInvalidation(Invalidation):
    """Arm at the seam; another thread commits as the consumer reaches its writer.

    ``config``: the consumer is about to take the real config lock. The other
    thread commits under its own locks first, so a consumer that re-reads its
    facts only before the writer observes the change only inside it.

    ``sqlite``: the consumer is about to open its SQLite writer. A config
    writer commits only if it can take the config lock without waiting, which
    is possible exactly when the consumer pinned its config and released the
    lock before SQLite. Otherwise the two are serialized with the consumer
    first, and its effect is expected to apply. A SQLite-only writer
    (``_SQLITE_ONLY``) needs no config lock, so it always wins, even while the
    consumer still holds config.
    """

    def __init__(self, row, world, phase):
        super().__init__(row, world)
        self.phase = phase
        self.armed = False
        self.helper = None

    def __call__(self, *args, **kwargs):
        if self.reached:
            return
        self.reached = self.armed = True

    def opening(self, kind):
        if not self.armed or kind != self.phase or threading.get_ident() == self.helper:
            return
        self.armed = False

        def run():
            self.helper = threading.get_ident()
            try:
                if self.phase == "sqlite" and self.row not in _SQLITE_ONLY:
                    try:
                        with v2_config.try_config_file_lock():
                            pass
                    except TimeoutError:
                        self.serialized = True
                        return
                self.commit()
            except BaseException:  # noqa: BLE001 -- recorded in self.error and re-raised by the test
                pass

        helper = threading.Thread(target=run, name="continuity-invalidator", daemon=True)
        helper.start()
        helper.join(30)
        require(not helper.is_alive(), "the invalidator never finished")


class _ConfigLockProbe:
    """The real config RLock, reporting each fresh blocking acquisition first."""

    def __init__(self, real, opening):
        self._real, self._opening = real, opening

    def acquire(self, blocking=True, timeout=-1):
        if blocking and not self._real._is_owned():
            self._opening("config")
        return self._real.acquire(blocking, timeout)

    def release(self):
        self._real.release()

    def _is_owned(self):
        return self._real._is_owned()

    def __enter__(self):
        self.acquire()
        return self

    def __exit__(self, *exc):
        self._real.release()


class Outcome:
    """The expected outcome, resolved after the schedule ran."""

    def __init__(self, expected, invalidation):
        self.expected, self.invalidation = expected, invalidation

    def value(self):
        return APPLIED if self.invalidation.serialized else self.expected

    def __eq__(self, other):
        return self.value() == other

    def __hash__(self):
        return hash(self.expected)


# ---------------------------------------------------------------------------
# Helpers shared by the consumer drivers.
# ---------------------------------------------------------------------------

def _prepare(world, monkeypatch):
    world.clock = Clock()
    world.owner_subject = world_kit.OWNER_SUBJECT
    world.clock.install(monkeypatch)
    real_elapsed = devices.suspend_elapsed
    monkeypatch.setattr(devices, "suspend_elapsed", lambda: real_elapsed() + world.clock.suspended)

    def live_owner(config):
        world.observer.calls.append(True)
        world.observer.take()
        return {"id": config.remote_access.vibe_cloud.instance_id, "owner_subject": world.owner_subject}

    monkeypatch.setattr(devices, "live_owner", live_owner)


def _after(monkeypatch, owner, name, hook, *, when=lambda *args, **kwargs: True):
    """Run ``hook`` after the named callable returns, the first time ``when`` holds."""
    original = getattr(owner, name)

    def wrapped(*args, **kwargs):
        result = original(*args, **kwargs)
        if when(*args, **kwargs):
            hook()
        return result

    monkeypatch.setattr(owner, name, wrapped)


def _before(monkeypatch, owner, name, hook):
    original = getattr(owner, name)

    def wrapped(*args, **kwargs):
        hook()
        return original(*args, **kwargs)

    monkeypatch.setattr(owner, name, wrapped)


def _decision_hook(monkeypatch, service, hook):
    """Commit the invalidation right after the operation captures its decision.

    This is the last await before every ``_write_operation`` writer.
    """
    original = service.capture_decision

    async def capture():
        decision = await original()
        await asyncio.to_thread(hook)
        return decision

    monkeypatch.setattr(service, "capture_decision", capture)


def _refusal(error: BaseException, name: str):
    """A typed refusal that does not claim a stale definitive verdict."""
    assert isinstance(error, MobileError), f"the refusal is not a typed MobileError: {error!r}"
    if name not in _REVOKING:
        assert error.code not in _DEFINITIVE, f"stale definitive refusal: {error.code}"


def _unchanged(world, invalidation, *keys):
    """Nothing durable changed after the invalidation committed: no stale effect, no stale revocation."""
    if invalidation.serialized:
        return
    require(invalidation.boundary is not None, "the consumer never reached its decisive window")
    current = world.state()
    for key in keys or ("links", "grants", "successors", "key", "journal"):
        assert current[key] == invalidation.boundary[key], f"a stale result changed durable {key}"


def _boundary_grant(invalidation, hold_id):
    return next((row for row in invalidation.boundary["grants"] if row["id"] == hold_id), None)


def _fresh_after(world, invalidation):
    require(invalidation.authority_calls is not None, "the consumer never reached its decisive window")
    return len(world.authority.calls) > invalidation.authority_calls


async def _live_connection(world):
    await asyncio.to_thread(world_kit.install, world)
    return await world_kit.connect(world)


def _grant(hold_id):
    return browser_channel._read_grant(hold_id=hold_id)


def _frames(world, kind):
    return [frame for frame in world.sent if frame.get("type") == kind]


async def _attempt(coroutine):
    try:
        return await coroutine, None
    except Exception as error:  # noqa: BLE001 -- the oracle classifies the refusal
        return None, error


def _reconnect_required(world, name, connection):
    if name in _ROLLOVER:
        assert connection.closed.is_set() and connection.terminal_code is None, \
            "a proven receipt rollover did not release the connection for reconnect"


# ---------------------------------------------------------------------------
# Account consumers.
# ---------------------------------------------------------------------------

async def consumer_install(world, monkeypatch, name, inv, outcome):
    """Install: the authority reply is held after assertion and owner checks."""
    world.authority.hold = inv
    _, error = await _attempt(asyncio.to_thread(world_kit.install, world))
    if outcome == APPLIED:
        assert error is None and len(world.link_rows()) == 1, f"the install did not apply: {error!r}"
        return
    assert error is not None, "a stale install reported success"
    _refusal(error, name)
    _unchanged(world, inv)


async def _authenticated_link(world):
    await asyncio.to_thread(world_kit.install, world)
    world.seen = world_kit.age_link(world)
    return world.usable_link()


async def consumer_authenticate_200(world, monkeypatch, name, inv, outcome):
    """Authenticate success: the authority reply is held before the final touch."""
    await _authenticated_link(world)
    world.authority.hold = inv
    result, error = await _attempt(asyncio.to_thread(
        browser_account_channel.authenticate_browser_link, world.registration, world.digest, decision=world.decision,
    ))
    if outcome == APPLIED:
        assert error is None and result.authority.subject == world_kit.LINKED_SUBJECT, f"not applied: {error!r}"
        assert world.usable_link()["last_seen"] > world.seen, "the link was not touched"
        return
    assert error is not None, "stale authority was returned to the caller"
    _refusal(error, name)
    _unchanged(world, inv)


async def consumer_authenticate_403(world, monkeypatch, name, inv, outcome):
    """Authenticate denial: a late access_denied must not revoke after a change."""
    before = await _authenticated_link(world)
    world.authority.deny = True
    world.authority.hold = inv
    _, error = await _attempt(asyncio.to_thread(
        browser_account_channel.authenticate_browser_link, world.registration, world.digest, decision=world.decision,
    ))
    require(error is not None, "a denied authentication succeeded")
    if outcome == APPLIED:
        revoked = {row["epoch"]: row for row in world.link_rows()}[before["epoch"]]["revoked_at"]
        assert error.code == "invalid_link" and revoked is not None, "the denial did not revoke the link"
        return
    _refusal(error, name)
    _unchanged(world, inv)


async def consumer_ticket(world, monkeypatch, name, inv, outcome):
    """Post-authenticate ticket: the change lands after authentication returns."""
    from core.browser_channel_ipc import _account_admission
    from core.browser_credential_ipc import CredentialEnvelopes, seal_credential

    await asyncio.to_thread(world_kit.install, world)
    service = world_kit.channel(world)
    authenticate = browser_account_channel.authenticate_browser_link
    loop = asyncio.get_running_loop()
    seeded = {}

    def change():
        inv()
        if name == "receipt_rollover" and inv.committed:
            # The current registration is admitted inside the window; the
            # stale admission's rejection must leave that ticket usable.
            try:
                current = world.replacement
                checked_at = time.monotonic()
                result = authenticate(current, world.digest, decision=world.decision)
                admission = replace(result.admission, account=browser_channel.AccountGrant(
                    current.binding_id, current.key_version, current.receipt_id, result.account_session_id,
                    result.authority, checked_at, current.key_fingerprint,
                ))
                seeded["ticket"] = asyncio.run_coroutine_threadsafe(
                    service.issue_admission_ticket(admission), loop).result(5)
            except Exception as error:  # noqa: BLE001 -- raised as a setup error below
                seeded["error"] = error
                return
            # The seed's own authentication may touch the link; the stale
            # consumer is judged from here.
            inv.boundary = world.state()

    _after(monkeypatch, browser_account_channel, "authenticate_browser_link", change)
    envelopes = CredentialEnvelopes()
    recipient = envelopes.issue()
    registration = world.registration
    result, error = await _attempt(_account_admission(service, envelopes, "account-ticket", {
        "binding_id": registration.binding_id, "key_version": registration.key_version,
        "receipt_id": registration.receipt_id, "recipient": recipient,
        "sealed_credential": seal_credential(recipient, world.credential),
    }))
    if "error" in seeded:
        raise SetupError(f"the current registration could not be seeded: {seeded['error']!r}")
    if name == "receipt_rollover" and inv.committed:
        require("ticket" in seeded, "the current registration's ticket was not seeded")
    if outcome == APPLIED:
        assert error is None and result["ticket"] and service._tickets, f"no ticket: {error!r}"
        return
    current = {registry.digest(seeded["ticket"])} if seeded else set()
    assert error is not None and set(service._tickets) == current, "a ticket was issued for a stale admission"
    _refusal(error, name)
    _unchanged(world, inv)
    if seeded:
        attached = await service.attach(seeded["ticket"])
        assert attached.admission.account.receipt_id == world.replacement.receipt_id, \
            "the current registration's ticket was not usable after the stale admission was rejected"


async def consumer_attach(world, monkeypatch, name, inv, outcome):
    """Attach: the change lands after attach's preflight, before its predecessor writer."""
    previous = await _live_connection(world)
    hold_id = await world_kit.hold(world, previous)
    service = world.service
    granted = await asyncio.to_thread(world_kit.admission, world)
    ticket = await service.issue_admission_ticket(granted)
    _after(monkeypatch, browser_channel, "_require_connection", inv)
    connection, error = await _attempt(service.attach(ticket))
    if outcome == APPLIED:
        assert error is None and service._by_device[connection.admission.link.device_id] is connection, \
            f"not attached: {error!r}"
        assert previous.closed.is_set() and connection.predecessor_hold_id == hold_id, "no handover to the successor"
        return
    assert error is not None, "a stale admission was attached"
    _refusal(error, name)
    assert not previous.closed.is_set(), "a stale attach tore down the previous connection"
    _unchanged(world, inv)


async def _refresh(world, monkeypatch, inv, *, deny=False):
    connection = await _live_connection(world)
    hold_id = await world_kit.hold(world, connection)
    original = connection.admission
    world.authority.deny = deny
    world.authority.hold = inv
    await world.service._run_account_refresh(connection, original.account)
    return connection, original, hold_id


def _check_supervisor(world, name, inv, outcome, connection, original, *, deny):
    if outcome == APPLIED:
        if deny:
            assert connection.terminal_code == "invalid_link" and connection.closed.is_set(), "the denial was lost"
            assert world.usable_link() is None, "the denial did not revoke the link"
        else:
            assert connection.admission is not original and not connection.authority_paused, "not applied"
            assert not connection.closed.is_set(), "a current refresh closed the connection"
        return
    assert connection.admission is original, "stale authority was installed"
    _unchanged(world, inv)
    if name in _REVOKING:
        _revoked_disposition(connection, name)
        return
    assert connection.terminal_code is None, "a stale result failed the link"
    if outcome == RECONNECT:
        assert connection.closed.is_set(), "a receipt rollover did not release the connection"
    else:
        assert connection.authority_paused and not connection.closed.is_set(), \
            "an unknown result did not pause the connection"


# One disposition per proven current revocation, whether the late reply was a
# 200 or a 403. A revoked link ends as invalid_link; a retired pairing makes
# the whole channel unavailable, so the channel-wide pause applies instead.
_REVOKED_ENDS = {"link_revoked": True, "owner_changed": True, "pairing_retired": False}


def _revoked_disposition(connection, name):
    """The current row decides the disposition, independent of the late reply."""
    ended = connection.terminal_code == "invalid_link" and connection.closed.is_set()
    paused = (connection.terminal_code is None and connection.authority_paused
              and not connection.closed.is_set())
    if _REVOKED_ENDS[name]:
        assert ended, ("a proven current revocation did not end the connection as invalid_link "
                       f"(terminal={connection.terminal_code!r}, paused={connection.authority_paused})")
    else:
        assert paused, ("a retired pairing did not pause the connection like any unavailable channel "
                        f"(terminal={connection.terminal_code!r}, closed={connection.closed.is_set()})")


async def consumer_refresh_200(world, monkeypatch, name, inv, outcome):
    """Supervisor success: the reply is held while the change commits."""
    connection, original, _ = await _refresh(world, monkeypatch, inv)
    _check_supervisor(world, name, inv, outcome, connection, original, deny=False)


async def consumer_refresh_403(world, monkeypatch, name, inv, outcome):
    """Supervisor denial: a late access_denied after the change."""
    connection, original, _ = await _refresh(world, monkeypatch, inv, deny=True)
    _check_supervisor(world, name, inv, outcome, connection, original, deny=True)


async def consumer_refresh_recovery(world, monkeypatch, name, inv, outcome):
    """Unpause: a paused, parked hold recovers only with current authority and its current row."""
    connection = await _live_connection(world)
    hold_id = await world_kit.hold(world, connection)
    await world.service.wait_for_user(world.caller, hold_id)

    def unavailable():
        raise remote_access.BackendRequestError(503, {"error": "authorization_unavailable"})

    world.authority.hold = unavailable
    await world.service._run_account_refresh(connection, connection.admission.account)
    require(connection.authority_paused and connection.verified_hold_id == hold_id, "the hold did not pause")
    world.sent.clear()
    paused = connection.admission
    world.authority.hold = inv
    await world.service._run_account_refresh(connection, paused.account)
    attached = [frame for frame in _frames(world, "hold.recovery") if frame.get("code") == "attached"]
    if outcome == APPLIED:
        assert attached and not connection.authority_paused, "the paused hold did not recover"
        return
    if outcome == CURRENT:
        # The change lands before the recovery reads the row (the pre-read
        # control); after that read only a synchronous attach follows.
        assert connection.admission is not paused and not connection.authority_paused, "current authority was lost"
        assert not attached, "the recovery attached a hold whose current row no longer allows it"
        assert connection.recovered_hold_id is None, "the recovery recorded a hold its current row does not allow"
        if name == "hold_ended":
            assert connection.verified_hold_id is None, "the recovery kept an ended hold as verified"
        return
    assert not attached, "a stale refresh re-attached the hold"
    assert connection.admission is paused, "stale authority was installed"
    _unchanged(world, inv)
    if name in _REVOKING:
        _revoked_disposition(connection, name)
        return
    if outcome == RECONNECT:
        assert connection.closed.is_set() and connection.terminal_code is None, \
            "a receipt rollover did not release the connection"
    else:
        assert connection.authority_paused and not connection.closed.is_set(), \
            "an unknown result did not pause the connection"


async def consumer_revoke(world, monkeypatch, name, inv, outcome):
    """Active revoke: the change lands after the revoke preflight, before its writer."""
    connection = await _live_connection(world)
    before = world.usable_link()
    _after(monkeypatch, browser_channel, "_require_connection", inv)
    _, error = await _attempt(world.service.revoke_account(connection.id))
    if outcome == APPLIED:
        revoked = {row["epoch"]: row for row in world.link_rows()}[before["epoch"]]["revoked_at"]
        assert error is None and revoked is not None and connection.terminal_code == "invalid_link", "not revoked"
        return
    _unchanged(world, inv)
    if name in _REVOKING:
        # Revoking an already revoked link has nothing stale left to apply.
        if error is not None:
            _refusal(error, name)
        return
    assert error is not None, "a stale revoke reported success"
    _refusal(error, name)
    assert connection.terminal_code is None, "a stale revoke failed the connection"


# ---------------------------------------------------------------------------
# Connection actions that consume the cached account authority.
# ---------------------------------------------------------------------------

async def consumer_create(world, monkeypatch, name, inv, outcome):
    """Create: after the operation captures its decision, before the offer writer."""
    connection = await _live_connection(world)
    caller = world_kit.caller(world)
    _decision_hook(monkeypatch, world.service, inv)
    _, error = await _attempt(world.service.create(caller, connection.admission.link.device_id))
    offers = _frames(world, "handover.offer")
    if outcome == APPLIED:
        assert error is None and offers and world.state()["requests"], f"no offer: {error!r}"
        return
    assert error is not None and not offers, "a stale offer was created"
    _refusal(error, name)
    _unchanged(world, inv, "links", "grants", "requests")


async def consumer_click(world, monkeypatch, name, inv, outcome):
    """Click: after the click captures its decision, before the settle writer."""
    connection = await _live_connection(world)
    world_kit.caller(world)
    request_id, target = await world_kit.offer(world, connection)
    _decision_hook(monkeypatch, world.service, inv)
    result, error = await _attempt(world.service.click(
        connection.id, Click(request_id, target, "accept", world_kit.CONSENT_NONCE)))
    code = None if error is not None else result.get("code")
    if outcome == APPLIED:
        assert code == "accepted", f"the click was not accepted: {code or error!r}"
        return
    assert code != "accepted", "a stale click accepted a handover"
    if error is not None:
        _refusal(error, name)
    else:
        boundary = next(row for row in inv.boundary["requests"] if row["id"] == request_id)
        if boundary["state"] == "pending":
            assert code not in _SETTLED, f"a stale click returned a settlement verdict: {code}"
        if name not in _REVOKING:
            assert code not in _DEFINITIVE, f"stale definitive refusal: {code}"
    _unchanged(world, inv, "links", "grants", "requests")


async def consumer_recover(world, monkeypatch, name, inv, outcome):
    """Recover on a new connection: after its decision capture, before the recovery writer."""
    first = await _live_connection(world)
    hold_id = await world_kit.hold(world, first)
    await world.service.detach(first)
    connection = await world_kit.connect(world)
    world.sent.clear()
    _decision_hook(monkeypatch, world.service, inv)
    _, error = await _attempt(world.service.recover_hold(connection.id, world_kit.proof(hold_id)))
    codes = [frame.get("code") for frame in _frames(world, "hold.recovery")]
    if outcome == APPLIED:
        assert error is None and "attached" in codes and connection.recovered_hold_id == hold_id, "not recovered"
        return
    assert "attached" not in codes and connection.recovered_hold_id is None, "a stale recovery attached the hold"
    if error is not None:
        _refusal(error, name)
    if "ended" in codes:
        assert _boundary_grant(inv, hold_id)["ended_reason"], "a stale recovery told the browser a live hold ended"
    _unchanged(world, inv)


async def consumer_take_back(world, monkeypatch, name, inv, outcome):
    """Take-back: after its decision capture, before the end writer."""
    connection = await _live_connection(world)
    hold_id = await world_kit.hold(world, connection)
    _decision_hook(monkeypatch, world.service, inv)
    result, error = await _attempt(world.service.take_back_account_hold(
        connection.id, world_kit.proof(hold_id), "taken_back"))
    if outcome == APPLIED:
        assert error is None and _grant(hold_id)["ended_reason"] == "taken_back", f"not taken back: {error!r}"
        return
    assert _grant(hold_id)["ended_reason"] != "taken_back", "a stale take-back ended the grant"
    if error is not None:
        _refusal(error, name)
    elif result.get("type") == "hold.ended":
        assert _boundary_grant(inv, hold_id)["ended_reason"], "a stale take-back reported a live hold ended"
    _unchanged(world, inv)


async def consumer_offer_frame(world, monkeypatch, name, inv, outcome):
    """Offer delivery: immediately before the frame's read gate."""
    connection = await _live_connection(world)
    world_kit.caller(world)
    request_id, _ = await world_kit.offer(world, connection)
    _before(monkeypatch, browser_channel, "_offer_frame", inv)
    frame, error = await _attempt(world.service.offer_frame(connection, request_id))
    if outcome == APPLIED:
        assert error is None and frame is not None and frame["request_id"] == request_id, "no offer frame"
        return
    assert frame is None, "a stale connection received an offer with its target"
    if error is not None:
        _refusal(error, name)


async def _pending_snapshot(world, monkeypatch, inv=None):
    connection = await _live_connection(world)
    hold_id = await world_kit.hold(world, connection)
    if inv is not None:
        calls = []
        _after(monkeypatch, browser_channel, "_authorized_grant", inv,
               when=lambda *args, **kwargs: not calls.append(1) and len(calls) == 1)
    task = asyncio.create_task(world.service.snapshot(world.caller, hold_id))
    for _ in range(200):
        if connection.snapshot is not None or task.done():
            break
        await asyncio.sleep(0.01)
    return connection, hold_id, task


async def _finish(task):
    task.cancel()
    try:
        await task
    except BaseException:  # noqa: BLE001
        pass


async def consumer_snapshot_request(world, monkeypatch, name, inv, outcome):
    """Snapshot: the change lands after the grant read, before the read is queued."""
    _, _, task = await _pending_snapshot(world, monkeypatch, inv)
    reads = _frames(world, "browser.read")
    ended = task.done() and not task.cancelled()
    error = task.exception() if ended else None
    await _finish(task)
    if outcome == APPLIED:
        assert reads, "no read was queued"
        return
    if outcome == FRESH and reads and _fresh_after(world, inv):
        return
    if outcome == FRESH:
        assert not reads, "an aged grant queued a read without a fresh authority check"
    else:
        assert not reads, "a stale connection was asked to read the page"
    # Still waiting for a current connection is allowed; an end must be a typed refusal.
    if ended:
        assert error is not None, "the snapshot ended without a read and without a typed refusal"
        _refusal(error, name)


async def _queued_read(world, monkeypatch):
    connection, hold_id, task = await _pending_snapshot(world, monkeypatch)
    reads = _frames(world, "browser.read")
    require(reads and connection.snapshot is not None, "no read was queued")
    return connection, hold_id, task, reads[-1]


async def consumer_snapshot_frame(world, monkeypatch, name, inv, outcome):
    """Delivery of a queued read: the change lands as delivery starts, before its gate."""
    connection, _, task, read = await _queued_read(world, monkeypatch)
    await asyncio.to_thread(inv)
    frame = await world.service.snapshot_frame(connection, read)
    await _finish(task)
    if outcome == APPLIED:
        assert frame is not None, "the queued read was not delivered"
        return
    assert frame is None, "a queued read reached a stale connection"


async def consumer_snapshot_upload(world, monkeypatch, name, inv, outcome):
    """Upload acceptance: the change lands as the upload arrives, before its gate."""
    connection, hold_id, task, read = await _queued_read(world, monkeypatch)
    pending = connection.snapshot
    await asyncio.to_thread(inv)
    await world.service.snapshot_result(connection.id, SnapshotResult(hold_id, read["operation_id"], "ok", "page"))
    accepted = (pending.result.done() and not pending.result.cancelled()
                and isinstance(pending.result.result(), SnapshotResult))
    await _finish(task)
    if outcome == APPLIED:
        assert accepted, "the upload was not accepted"
        return
    assert not accepted, "a stale connection's upload was accepted"


async def consumer_snapshot_return(world, monkeypatch, name, inv, outcome):
    """Return to the agent: the change lands after the upload, before the return's gates."""
    connection, hold_id, task, read = await _queued_read(world, monkeypatch)
    await world.service.snapshot_result(connection.id, SnapshotResult(hold_id, read["operation_id"], "ok", "page"))
    require(connection.snapshot is not None and connection.snapshot.result.done(), "the upload was not accepted")
    # The task has not resumed yet: the next connection check is the return's.
    _before(monkeypatch, browser_channel, "_require_connection", inv)
    result, error = await _attempt(asyncio.wait_for(task, 5))
    returned = error is None and result.get("snapshot") == "page"
    if outcome == APPLIED:
        assert returned, f"the snapshot was not returned: {error!r}"
        return
    if outcome == FRESH and returned and _fresh_after(world, inv):
        return
    if outcome == FRESH:
        assert not returned, "an aged grant returned the page without a fresh authority check"
    else:
        assert not returned, "a stale upload was returned to the agent"
    assert error is not None, f"the stale return ended without a typed refusal: {result!r}"
    _refusal(error, name)


# ---------------------------------------------------------------------------
# Grant actions: the grant row authorizes the durable action; the connection
# that receives its notification is a separate, cached authority.
# ---------------------------------------------------------------------------

def _check_grant_action(world, name, inv, outcome, connection, error, changed, notified, *, refuses=True):
    if outcome == APPLIED:
        assert error is None and changed and notified, f"the grant action did not apply: {error!r}"
        return
    if outcome == DROPPED:
        assert error is None and changed, f"the caller's durable action was vetoed: {error!r}"
        assert not notified, "a stale connection was notified"
        _reconnect_required(world, name, connection)
        return
    assert not notified, "a stale connection was notified"
    if refuses:
        assert error is not None, "a grant action reported success after its grant predicate failed"
    if error is not None:
        _refusal(error, name)
    _unchanged(world, inv)


async def _waiting_setup(world, monkeypatch):
    connection = await _live_connection(world)
    hold_id = await world_kit.hold(world, connection)
    world.sent.clear()
    return connection, hold_id


async def consumer_wait_for_user(world, monkeypatch, name, inv, outcome):
    """Wait for user: after its decision capture, before the park writer and notification."""
    connection, hold_id = await _waiting_setup(world, monkeypatch)
    _decision_hook(monkeypatch, world.service, inv)
    _, error = await _attempt(world.service.wait_for_user(world.caller, hold_id))
    _check_grant_action(world, name, inv, outcome, connection, error,
                        _grant(hold_id)["wait_started_at"] is not None, _frames(world, "hold.waiting_for_user"))


async def _resume_setup(world):
    connection = await _live_connection(world)
    hold_id = await world_kit.hold(world, connection)
    caller = world.caller
    await world.service.wait_for_user(caller, hold_id)
    next_turn = "turn-continuity-next"
    delivery = await asyncio.to_thread(world_kit.accept_reply, caller, next_turn)
    world.live_turns.add((caller.session_id, next_turn))
    world.sent.clear()
    connection.custody_projection = None
    return connection, hold_id, next_turn, delivery


def _resumed(world):
    return [frame for frame in world.sent if frame.get("type") == "hold.resumed"
            or (frame.get("type") == "hold.recovery" and frame.get("code") == "attached")]


async def consumer_resume_reply(world, monkeypatch, name, inv, outcome):
    """Resume: after its decision capture, before the resume writer and notification."""
    connection, hold_id, next_turn, delivery = await _resume_setup(world)
    _decision_hook(monkeypatch, world.service, inv)
    _, error = await _attempt(world.service.resume_reply(
        world.caller.session_id, next_turn, role=_turn_role(delivery), delivery_ids=(delivery,)))
    # The reply pipeline cannot act on a refusal, so resume may absorb one.
    _check_grant_action(world, name, inv, outcome, connection, error,
                        _grant(hold_id)["owner_turn_id"] == next_turn, _resumed(world), refuses=False)


async def consumer_resume_reply_send(world, monkeypatch, name, inv, outcome):
    """Resume: during the awaited end projection between the resume writer and its notification."""
    connection, hold_id, next_turn, delivery = await _resume_setup(world)
    service = world.service
    project = service._project_ended
    resuming = None

    async def project_ended(connection):
        # Resume's own awaited projection after its durable transfer committed.
        if (not inv.reached and asyncio.current_task() is resuming
                and (await asyncio.to_thread(_grant, hold_id))["owner_turn_id"] == next_turn):
            await asyncio.to_thread(inv)
        return await project(connection)

    monkeypatch.setattr(service, "_project_ended", project_ended)
    resuming = asyncio.create_task(world.service.resume_reply(
        world.caller.session_id, next_turn, role=_turn_role(delivery), delivery_ids=(delivery,)))
    _, error = await _attempt(resuming)
    if not inv.reached:
        # No await follows the durable result: the change is a later event.
        inv.serialized = True
    # The reply pipeline cannot act on a refusal, so resume may absorb one.
    _check_grant_action(world, name, inv, outcome, connection, error,
                        _grant(hold_id)["owner_turn_id"] == next_turn, _resumed(world), refuses=False)


async def consumer_register_continuation(world, monkeypatch, name, inv, outcome):
    """Continuation: after its decision capture, before the successor writer."""
    from storage.models import run_definitions

    connection = await _live_connection(world)
    hold_id = await world_kit.hold(world, connection)
    caller = world.caller
    await asyncio.to_thread(world_kit.accept_reply, caller, caller.turn_id)
    armed = "2026-12-17T00:00:00+00:00"
    with settings_writer() as db:
        db.execute(run_definitions.insert().values(
            id="continuity-watch", definition_type="watch", enabled=True, session_policy="existing",
            session_id=caller.session_id, created_at=armed, updated_at=armed, last_started_at=armed,
            metadata_json=json.dumps({"resource_user_context": caller.resource_user_context}),
        ))
    _decision_hook(monkeypatch, world.service, inv)
    _, error = await _attempt(world.service.register_continuation(caller, hold_id, "continuity-watch"))
    registered = bool(world.state()["successors"])
    if outcome == APPLIED:
        assert error is None and registered, f"the continuation was not registered: {error!r}"
        return
    assert not registered, "a continuation was registered after its grant predicate failed"
    assert error is not None, "a continuation reported success after its grant predicate failed"
    _refusal(error, name)
    _unchanged(world, inv)


ACCOUNT = {
    "install": (consumer_install, "core/handlers/browser_account_channel.py:71-89"),
    "authenticate_200": (consumer_authenticate_200, "core/handlers/browser_account_channel.py:92-114"),
    "authenticate_403": (consumer_authenticate_403, "core/handlers/browser_account_channel.py:99-108,127-151"),
    "ticket": (consumer_ticket, "core/browser_channel_ipc.py:271-283; core/handlers/browser_channel.py:142-152"),
    "attach": (consumer_attach, "core/handlers/browser_channel.py:324-345,1096-1104"),
    "refresh_200": (consumer_refresh_200, "core/handlers/browser_channel.py:209-288"),
    "refresh_403": (consumer_refresh_403, "core/handlers/browser_channel.py:243-260; browser_account_channel.py:39-68"),
    "refresh_recovery": (consumer_refresh_recovery, "core/handlers/browser_channel.py:272-287"),
    "revoke": (consumer_revoke, "core/handlers/browser_channel.py:290-307"),
    "create": (consumer_create, "core/handlers/browser_channel.py:476-505,1346-1366"),
    "click": (consumer_click, "core/handlers/browser_channel.py:706-781"),
    "recover": (consumer_recover, "core/handlers/browser_channel.py:385-406,1141-1169"),
    "take_back": (consumer_take_back, "core/handlers/browser_channel.py:408-416,1172-1183"),
    "offer_frame": (consumer_offer_frame, "core/handlers/browser_channel.py:507-511,1379-1396"),
    "snapshot_request": (consumer_snapshot_request, "core/handlers/browser_channel.py:513-552"),
    "snapshot_frame": (consumer_snapshot_frame, "core/handlers/browser_channel.py:625-644"),
    "snapshot_upload": (consumer_snapshot_upload, "core/handlers/browser_channel.py:646-659"),
    "snapshot_return": (consumer_snapshot_return, "core/handlers/browser_channel.py:568-600"),
    "wait_for_user": (consumer_wait_for_user, "core/handlers/browser_channel.py:783-801,1044-1049"),
    "resume_reply": (consumer_resume_reply, "core/handlers/browser_channel.py:809-848,1075-1081"),
    "resume_reply_send": (consumer_resume_reply_send, "core/handlers/browser_channel.py:822-844 (an awaited "
                          "projection after the committed transfer, 823-824; none means serialized)"),
    "register_continuation": (consumer_register_continuation, "core/handlers/browser_channel.py:803-807,1052-1060"),
}


# ---------------------------------------------------------------------------
# Publication consumers: the ordered journal and the local receipt.
# ---------------------------------------------------------------------------

def _published(world, **endpoints):
    try:
        return world.publish(**endpoints), None
    except Exception as error:  # noqa: BLE001 -- the oracle classifies the refusal
        return None, error


def _check_publication(world, name, inv, outcome, result, error):
    if outcome == APPLIED:
        assert error is None and result is not None, f"the publication did not apply: {error!r}"
        return
    assert result is None, "a stale publication was reported as current"
    _refusal(error, name)
    # Neither the receipt nor any part of the journal (acknowledgement,
    # intents, high-water mark, conflict) moves on a stale result.
    _unchanged(world, inv, "key", "journal")


def _arm(world, method, inv, *, fail=None):
    world.publication.on = method
    world.publication.hold = inv
    world.publication.fail = fail


async def consumer_publication_put(world, monkeypatch, name, inv, outcome):
    """Endpoint PUT acknowledgement and its journal commit and receipt write."""
    _arm(world, "PUT", inv)
    result, error = await asyncio.to_thread(_published, world, loopback_port=19111)
    _check_publication(world, name, inv, outcome, result, error)


async def consumer_publication_claim(world, monkeypatch, name, inv, outcome):
    """Claim acknowledgement by a newly started Controller."""
    world.lifetime = await asyncio.to_thread(device_channel_release.start_browser_controller)
    _arm(world, "POST", inv)
    result, error = await asyncio.to_thread(_published, world, loopback_port=19111)
    _check_publication(world, name, inv, outcome, result, error)


async def _unknown_put(world, *, landed):
    if landed:
        # The PUT reaches the account; only its reply is lost.
        original = world.account.request

        def lost(config, method, payload=None):
            reply = original(config, method, payload)
            if method == "PUT":
                world.account.request = original
                raise TimeoutError("fixture: account reply lost")
            return reply

        world.account.request = lost
        _arm(world, "PUT", None)
    else:
        _arm(world, "PUT", None, fail=TimeoutError())
    _, error = await asyncio.to_thread(_published, world, loopback_port=19111)
    require(isinstance(error, MobileError) and error.code == "browser_publication_verification_pending",
            f"the unknown PUT was not pending: {error!r}")
    world.publication.calls.clear()


async def consumer_publication_get(world, monkeypatch, name, inv, outcome):
    """GET readback that settles a PUT lost before it landed."""
    await _unknown_put(world, landed=False)
    _arm(world, "GET", inv)
    result, error = await asyncio.to_thread(_published, world, loopback_port=19111)
    _check_publication(world, name, inv, outcome, result, error)


async def consumer_publication_get_landed(world, monkeypatch, name, inv, outcome):
    """GET readback that settles a PUT which landed but whose reply was lost."""
    await _unknown_put(world, landed=True)
    _arm(world, "GET", inv)
    result, error = await asyncio.to_thread(_published, world, loopback_port=19111)
    _check_publication(world, name, inv, outcome, result, error)


async def consumer_publication_presend(world, monkeypatch, name, inv, outcome):
    """Best-effort pre-send check: a change committed before the PUT is consumed."""
    await _unknown_put(world, landed=False)
    _arm(world, "GET", inv)
    await asyncio.to_thread(_published, world, loopback_port=19111)
    after = world.publication.calls[world.publication.calls.index("GET") + 1:]
    if outcome == APPLIED:
        assert "PUT" in after, "no PUT followed the readback"
        return
    assert "PUT" not in after, "a side-effecting PUT was sent after the change committed"


async def consumer_publication_refusal(world, monkeypatch, name, inv, outcome):
    """Definitive registrar refusal (late 409) and its compare-and-clear."""
    _arm(world, "PUT", inv, fail=remote_access.BackendRequestError(409, {"error": "pairing_changed"}))
    _, error = await asyncio.to_thread(_published, world, loopback_port=19111)
    require(error is not None, "a refused publication succeeded")
    if outcome == APPLIED:
        assert "receipt_id" not in identity._read_key()["active"], "the exact refused receipt was not cleared"
        return
    _unchanged(world, inv, "key", "journal")


PUBLICATION = {
    "publication_put": (consumer_publication_put, "vibe/browser_publication_recovery.py:58-73; "
                        "vibe/browser_channel_identity.py:400-405,424-438"),
    "publication_claim": (consumer_publication_claim, "vibe/browser_publication_recovery.py:75-85"),
    "publication_get": (consumer_publication_get, "vibe/browser_publication_recovery.py:121-170"),
    "publication_get_landed": (consumer_publication_get_landed, "vibe/browser_publication_recovery.py:121-160"),
    "publication_presend": (consumer_publication_presend, "vibe/browser_channel_identity.py:382-386"),
    "publication_refusal": (consumer_publication_refusal, "vibe/browser_channel_identity.py:318-333,389-396"),
}
_SERIALIZED_WRITERS = ("registration_lock (vibe/browser_channel_identity.py:265-271) serializes every receipt "
                       "writer and Controller start, so none can commit inside a publication")
_PUBLICATION_NA = {
    "receipt_rollover": _SERIALIZED_WRITERS,
    "rollover_with_channel_closed": _SERIALIZED_WRITERS,
    "rollover_with_config_damaged": _SERIALIZED_WRITERS,
    "controller_handover": _SERIALIZED_WRITERS,
    "link_revoked": "publication consumes no browser link or account-session facts",
    "owner_changed": "publication consumes no owner observation",
    "observation_expired": "publication holds no owner-observation ticket",
    "assertion_expired": "publication consumes no link assertion",
    "authority_aged": "publication consumes no account authority",
    "hold_ended": "publication consumes no hold",
    "hold_transferred": "publication consumes no hold",
}


def publication_expected(row: str, column: str):
    if row in _PUBLICATION_NA:
        return NA(_PUBLICATION_NA[row])
    return APPLIED if row == "none" else PENDING


# ---------------------------------------------------------------------------
# Oracle for the account half of the matrix.
# ---------------------------------------------------------------------------

_ROLLOVER = {"receipt_rollover", "rollover_with_channel_closed", "rollover_with_config_damaged"}
# Grant actions are authorized by the grant row and the caller. These rows
# leave the grant predicate intact; every other row fails it (the writer's
# decision or scope check, or a revocation that ended the grant).
_GRANT_INTACT = {"receipt_rollover", "authority_aged"}
_GRANT_ACTIONS = {"wait_for_user", "resume_reply"}
_GRANT_SENDS = {"resume_reply_send"}
_HOLD_ROWS = {"hold_ended", "hold_transferred"}
_HOLD_SCOPE = {
    "hold_ended": {"refresh_recovery", "wait_for_user", "register_continuation"},
    "hold_transferred": {"refresh_recovery", "wait_for_user"},
}
_HOLD_NA = NA("a grant change is judged where a consumer applies a result to a grant revision it read earlier "
              "(paused recovery, park, continuation); every other consumer reads and writes its grant in one "
              "writer, or checks it immediately before a synchronous delivery")
_CLOCK_SCOPE = {
    "observation_expired": ({"install", "authenticate_200", "authenticate_403"},
                            "only install and authenticate hold an owner-observation ticket"),
    "assertion_expired": ({"install"}, "only install consumes a link assertion"),
    "authority_aged": (
        {"authenticate_200", "authenticate_403", "refresh_200", "refresh_403", "refresh_recovery", "ticket",
         "attach", "create", "click", "recover", "offer_frame", "snapshot_request", "snapshot_frame",
         "snapshot_return", "wait_for_user", "resume_reply", "resume_reply_send",
         "register_continuation"},
        "install produces the authority; revoke and take-back only reduce privilege; an upload keeps its age "
        "exemption until its return",
    ),
}
_FRESH_ALLOWED = {"snapshot_request", "snapshot_return"}
_NO_PRIOR_LINK = NA("install creates the link, so there is no installed link to revoke")


def account_expected(row: str, column: str):
    if row in _CLOCK_SCOPE:
        columns, reason = _CLOCK_SCOPE[row]
        if column not in columns:
            return NA(reason)
    if row in _HOLD_ROWS and column not in _HOLD_SCOPE[row]:
        return _HOLD_NA
    if row == "link_revoked" and column == "install":
        return _NO_PRIOR_LINK
    if row == "none":
        return APPLIED
    if column in _GRANT_SENDS:
        return DROPPED  # The durable action committed before the change.
    if column in _GRANT_ACTIONS:
        return DROPPED if row in _GRANT_INTACT else UNKNOWN
    if column == "register_continuation":
        # The successor writer produces no connection payload to drop.
        return APPLIED if row in _GRANT_INTACT else UNKNOWN
    if row in _HOLD_ROWS:
        return CURRENT  # The authority is current; its projection follows the current row.
    if row == "authority_aged" and column in _FRESH_ALLOWED:
        return FRESH
    return RECONNECT if row in _ROLLOVER else UNKNOWN


# ---------------------------------------------------------------------------
# Lock phases: representative cells repeated with the invalidation committed
# by another thread at the consumer's real writer lock.
# ---------------------------------------------------------------------------

LOCKED_COLUMNS = {
    "config": ("install", "authenticate_200", "authenticate_403", "revoke", "create", "click", "take_back",
               "wait_for_user", "resume_reply", "register_continuation", "publication_put"),
    "sqlite": ("install", "authenticate_200", "create", "click", "wait_for_user", "resume_reply",
               "publication_put"),
}
LOCKED_ROWS = {
    "config": ("none", "receipt_rollover", "config_credentials_replaced", "channel_closed", "link_revoked"),
    "sqlite": ("none", "config_credentials_replaced", "config_damaged", "link_revoked"),
}
# Lifecycle writers that take only the SQLite writer, never the config lock.
_SQLITE_ONLY = {"link_revoked"}


def locked_expected(phase, row, column):
    expected = publication_expected(row, column) if column in PUBLICATION else account_expected(row, column)
    if not isinstance(expected, NA) and row not in LOCKED_ROWS[phase]:
        return NA("not repeated in this phase")
    return expected


# ---------------------------------------------------------------------------
# Red cells on the target, by cause. Each names the oracle symptom that must
# appear; an implementation removes an entry when it turns the cell green.
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Red:
    reason: str
    symptom: str


def _cells(section, columns, rows):
    return [(section, row, column) for column in columns for row in rows]


_LIFECYCLE = ("config_credentials_replaced", "config_damaged", "channel_closed", "controller_stopped",
              "controller_handover", "pairing_retired", "reset_marker")
_STALE_ADMISSION = ("receipt_rollover", *_LIFECYCLE, "link_revoked", "owner_changed",
                    "rollover_with_channel_closed", "rollover_with_config_damaged")
_NOTIFIED = "a stale connection was notified"
_RED_FAMILIES: dict[str, tuple[str, list[tuple[str, str, str]]]] = {
    "attach installs the connection after its preflight; its predecessor writer re-checks no receipt, link or "
    "authority age": ("a stale admission was attached", _cells(
        "account", ["attach"], ["receipt_rollover", "link_revoked", "owner_changed", "authority_aged"])),
    "attach tears down the previous connection before any writer re-checks the new admission": (
        "a stale attach tore down the previous connection", _cells(
            "account", ["attach"], [*_LIFECYCLE, "rollover_with_channel_closed", "rollover_with_config_damaged"])),
    "post-authenticate ticket creation re-checks only the registration, not lifecycle, link or authority age": (
        "a ticket was issued for a stale admission", _cells(
            "account", ["ticket"], ["config_damaged", "channel_closed", "controller_stopped", "controller_handover",
                                    "link_revoked", "owner_changed", "authority_aged"])),
    "a rollover during refresh is classified as unavailable (pause) instead of registration_changed": (
        "a receipt rollover did not release the connection",
        _cells("account", ["refresh_200", "refresh_recovery"], ["receipt_rollover"])),
    "a late access_denied is classified before the receipt; the revoke guard compares no receipt and revokes "
    "the replacement link": ("a stale result changed durable links",
                             _cells("account", ["refresh_403"], ["receipt_rollover"])),
    "generic unavailability preempts a proven rollover, so the connection pauses instead of reconnecting": (
        "a receipt rollover did not release the connection",
        _cells("account", ["refresh_200", "refresh_403", "refresh_recovery"],
               ["rollover_with_channel_closed", "rollover_with_config_damaged"])),
    "refresh applies its authority without bounding the request's age at apply time": (
        "stale authority was installed", _cells("account", ["refresh_200"], ["authority_aged"])),
    "a paused hold re-attaches on a refresh result whose age is not bounded at apply time": (
        "a stale refresh re-attached the hold", _cells("account", ["refresh_recovery"], ["authority_aged"])),
    "a late denial revokes without bounding the request's age at the revoke writer": (
        "a stale result changed durable links", _cells("account", ["refresh_403"], ["authority_aged"])),
    "authenticate maps a late denial to invalid_link and revokes after the request aged or its owner "
    "observation expired": ("stale definitive refusal: invalid_link", _cells(
        "account", ["authenticate_403"], ["authority_aged", "observation_expired"])),
    "authenticate returns its authority without bounding the request's age": (
        "stale authority was returned to the caller", _cells("account", ["authenticate_200"], ["authority_aged"])),
    "active revoke compares no receipt and revokes after a rollover": (
        "a stale result changed durable links",
        _cells("account", ["revoke"], ["receipt_rollover"]) + _cells("config", ["revoke"], ["receipt_rollover"])),
    "the take-back writer compares no receipt": (
        "a stale take-back ended the grant",
        _cells("account", ["take_back"], ["receipt_rollover"]) + _cells("config", ["take_back"], ["receipt_rollover"])),
    "snapshot queues browser.read for an already recovered hold without re-checking the admission": (
        "a stale connection was asked to read the page", _cells("account", ["snapshot_request"], _STALE_ADMISSION)),
    "the park and resume notifications are sent from the cached connection without re-checking its admission": (
        _NOTIFIED,
        _cells("account", ["wait_for_user", "resume_reply"], ["receipt_rollover", "authority_aged"])
        + _cells("config", ["wait_for_user", "resume_reply"], ["receipt_rollover"])
        + _cells("account", ["resume_reply_send"], [
            "receipt_rollover", "config_credentials_replaced", "config_damaged", "controller_stopped",
            "controller_handover", "reset_marker", "authority_aged", "rollover_with_config_damaged"])),
    "a resumed hold whose receipt rolled over keeps its connection instead of releasing it for reconnect": (
        "a proven receipt rollover did not release the connection for reconnect",
        _cells("account", ["resume_reply_send"], ["rollover_with_channel_closed"])),
    "compare-and-clear ignores the reset marker and clears the receipt during a reset": (
        "a stale result changed durable key", _cells("publication", ["publication_refusal"], ["reset_marker"])),
    "the journal commit and the final receipt write never compare the endpoint snapshot; endpoints_current is "
    "checked only before a send, and an identity-only result has no snapshot at all": (
        "a publication that consumed a withdrawn endpoint snapshot was reported as current",
        _cells("endpoint_publication", ["ack_reply", "ack_writer", "readback_landed"],
               ["lan_removed", "listener_stopped"])
        + _cells("endpoint_publication", ["claim_reply"], ["https_only_stopped"])),
    "the verifier commits a high-water bump decided from an observation read for a withdrawn snapshot; the "
    "journal commit re-checks scope, not the endpoint snapshot": (
        "advanced the journal's high-water generation",
        _cells("endpoint_publication", ["frozen_high"], ["lan_removed"])),
    "the verifier commits a conflict decided from an observation read for a withdrawn or stopped snapshot": (
        "ended as browser_publication_pairing_required",
        _cells("endpoint_publication", ["frozen_conflict"], ["lan_removed", "listener_stopped",
                                                             "https_only_stopped"])),
    "after a LAN withdrawal the stale snapshot still sends its identity-only first PUT or claim POST "
    "(endpoints_current guards only endpoint-bearing PUTs) and records the reply as its acknowledgement": (
        "recorded an acknowledgement the frozen evidence and the peer reply do not prove",
        _cells("endpoint_publication", ["first_put", "claim_presend"], ["lan_removed"])),
    "a stopped listener's publisher still sends identity-only PUTs and claim POSTs; endpoints_current guards "
    "only endpoint-bearing PUTs": (
        "a PUT or POST was sent after the listener stopped accepting",
        _cells("endpoint_publication", ["first_put", "claim_presend", "frozen_high"],
               ["listener_stopped", "https_only_stopped"])),
    "a definitive 409 clears the receipt even after its endpoint snapshot was withdrawn": (
        "the stale publication result rewrote or cleared the local receipt",
        _cells("endpoint_publication", ["refusal_409"], ["lan_removed", "listener_stopped"])),
    "an exceptional _serve exit leaves accepting() true: the publisher keeps advertising the closed port": (
        "started after the listener stopped accepting", _cells("listener", ["endpoint_presend"], ["listener_crashed"])),
    "an exceptional _serve exit never lets the listener thread return": (
        "the listener thread did not finish",
        _cells("listener", ["endpoint_liveness", "listener_close"], ["listener_crashed"])),
    "a raising close aborts the final gather, so sibling closes never complete": (
        "close never completed", _cells("listener", ["listener_close"], ["close_fault"])),
    "a late 200 folds _require_connection's owner refusal into authorization_unavailable, so a current owner "
    "change pauses the connection while a late 403 ends it as invalid_link": (
        "a proven current revocation did not end the connection as invalid_link",
        _cells("account", ["refresh_200", "refresh_recovery"], ["owner_changed"])),
}
RED: dict[tuple[str, str, str], Red] = {}


def _register_red():
    for reason, (symptom, cells) in _RED_FAMILIES.items():
        for cell in cells:
            RED[cell] = Red(reason, symptom)


_register_red()


# ---------------------------------------------------------------------------
# Cell runners.
# ---------------------------------------------------------------------------

def _require_reached(invalidation):
    if invalidation.error is not None:
        raise SetupError(f"the invalidator failed: {invalidation.error!r}") from invalidation.error
    if not (invalidation.committed or invalidation.serialized):
        raise SetupError("the consumer never reached its decisive window")


def _judge(red, failure):
    if red is not None and red.symptom in str(failure):
        pytest.xfail(red.reason)


def _green(red):
    if red is not None:
        pytest.fail(f"red cell turned green: remove it from RED and regenerate the status ({red.reason})")


async def _run_durable(world, monkeypatch, section, row, column, expected, invalidation):
    _prepare(world, monkeypatch)
    consumer = {**ACCOUNT, **PUBLICATION}[column][0]
    red = RED.get((section, row, column))
    try:
        await consumer(world, monkeypatch, row, invalidation, Outcome(expected, invalidation))
    except AssertionError as failure:
        _require_reached(invalidation)
        _judge(red, failure)
        raise
    _require_reached(invalidation)
    _green(red)


def _durable_cells():
    for section, columns, expect in (("account", ACCOUNT, account_expected),
                                     ("publication", PUBLICATION, publication_expected)):
        for row in DURABLE:
            for column in columns:
                expected = expect(row, column)
                if not isinstance(expected, NA):
                    yield pytest.param(section, row, column, expected, id=f"{row}-x-{column}")


@pytest.mark.parametrize(("section", "row", "column", "expected"), list(_durable_cells()))
async def test_durable_cell(world, monkeypatch, section, row, column, expected):
    await _run_durable(world, monkeypatch, section, row, column, expected, Invalidation(row, world))


def _locked_cells():
    for phase, columns in LOCKED_COLUMNS.items():
        for row in LOCKED_ROWS[phase]:
            for column in columns:
                expected = locked_expected(phase, row, column)
                if not isinstance(expected, NA):
                    yield pytest.param(phase, row, column, expected, id=f"{phase}-{row}-x-{column}")


@pytest.mark.parametrize(("phase", "row", "column", "expected"), list(_locked_cells()))
async def test_locked_cell(world, monkeypatch, phase, row, column, expected):
    invalidation = LockedInvalidation(row, world, phase)
    with endpoint._writer_hook(lambda: invalidation.opening("sqlite")):
        if phase == "config":
            monkeypatch.setattr(v2_config, "CONFIG_LOCK", _ConfigLockProbe(v2_config.CONFIG_LOCK, invalidation.opening))
        await _run_durable(world, monkeypatch, phase, row, column, expected, invalidation)


def _endpoint_cells():
    for section, rows, columns, expect in (
        ("listener", endpoint.LISTENER_ROWS, endpoint.LISTENER, endpoint.listener_expected),
        ("endpoint_publication", endpoint.PUBLICATION_ROWS, endpoint.PUBLICATION, endpoint.publication_expected),
    ):
        for row in rows:
            for column in columns:
                if not isinstance(expect(row, column), NA):
                    yield pytest.param(section, row, column, id=f"{section}-{row}-x-{column}")


@pytest.mark.parametrize(("section", "row", "column"), list(_endpoint_cells()))
def test_endpoint_cell(request, monkeypatch, tmp_path, section, row, column):
    red = RED.get((section, row, column))
    # The first publication needs a Controller that never published.
    world = world_kit.build(monkeypatch, tmp_path, request.getfixturevalue(
        "unpublished" if column == "first_put" else "template"))
    if section == "listener":
        seen = endpoint.listener_scenario(world, monkeypatch, row)
        oracle = endpoint.LISTENER[column][0]
    else:
        seen = endpoint.publication_scenario(world, monkeypatch, row, column)
        oracle = endpoint.PUBLICATION[column][0]
    try:
        oracle(seen, row) if section == "listener" else oracle(seen, row, column)
    except AssertionError as failure:
        _judge(red, failure)
        raise
    _green(red)


# ---------------------------------------------------------------------------
# Completeness and the status document.
# ---------------------------------------------------------------------------

_LETTER = {APPLIED: "A", RECONNECT: "R", UNKNOWN: "U", DROPPED: "D", PENDING: "P", FRESH: "F", CURRENT: "C",
           "holds": "H"}
STATUS_PATH = "docs/plans/browser-continuity-matrix/MATRIX-STATUS.md"
TARGET = "origin/master 4f555291fa"
EXCLUDED_CONSUMERS = {
    "stream require_live, _watch_retirement and the handshake _respond": "local transport gates that abort a "
    "transport and install no authority or durable result (vibe/ui_browser_account_channel.py)",
    "_events stream gate before each yielded frame": "re-reads browser_account_channel_available only to end the "
    "stream (core/browser_channel_ipc.py:35,44,63)",
    "cancel, finish_turn, take_back_from_chat, chat_handovers": "use the caller's decision and grant authority, not "
    "a connection's cached account authority (core/handlers/browser_channel.py:418-438,661-671,874-910)",
    "take_back(connection_id)": "ends an already owned in-memory hold; no durable or account-service result "
    "(core/handlers/browser_channel.py:316-322)",
    "status": "read-only projection for the caller (core/handlers/browser_channel.py:687-704)",
    "wait_for_user notification after the park writer": "sent synchronously from the writer's own payload with no "
    "intervening await (core/handlers/browser_channel.py:787-793), so a change after the park writer is a later "
    "event; wait_for_user covers a change before that writer",
}
EXCLUDED_INVALIDATORS = {
    "purely remote cloud sign-out with no local fact change": "out of the immediate local guarantee by design; the "
    "next authority check and the existing age limits own it",
    "key-version rollover": "the Controller publishes only key_version 1 (vibe/browser_channel_identity.py:39); a "
    "new key needs a new pairing, covered by config_credentials_replaced and pairing_retired",
    "binding rollover without re-pairing": "a different registrar binding is refused as PAIRING_REQUIRED "
    "(vibe/browser_channel_identity.py:207,407-408); it can only arrive through re-pairing",
    "in-place replacement of a link's credential or account-session evidence": "no production writer does it for "
    "an account link: install always creates a new device and epoch (storage/browser_account_links.py:54-58) and "
    "nothing updates browser_account_links; the old link stays usable until a revocation, which link_revoked and "
    "owner_changed cover; the consumers' own same-epoch session comparisons "
    "(core/handlers/browser_account_channel.py:110-112) therefore guard a state no writer produces",
}


def _expected(section, row, column):
    if section == "account":
        return account_expected(row, column)
    if section == "publication":
        return publication_expected(row, column)
    if section in LOCKED_COLUMNS:
        return locked_expected(section, row, column)
    if section == "listener":
        return endpoint.listener_expected(row, column)
    return endpoint.publication_expected(row, column)


def _sections():
    return (
        ("account", "Durable invalidators x account consumers", DURABLE, ACCOUNT),
        ("publication", "Durable invalidators x publication consumers", DURABLE, PUBLICATION),
        ("config", "Config-lock phase (representative)", LOCKED_ROWS["config"], LOCKED_COLUMNS["config"]),
        ("sqlite", "SQLite-writer phase (representative)", LOCKED_ROWS["sqlite"], LOCKED_COLUMNS["sqlite"]),
        ("endpoint_publication", "Endpoint transitions x publication results", endpoint.PUBLICATION_ROWS,
         endpoint.PUBLICATION),
        ("listener", "Endpoint transitions x listener consumers", endpoint.LISTENER_ROWS, endpoint.LISTENER),
    )


def test_matrix_is_closed():
    """Every cell is executable or carries a reason; red entries name executable cells."""
    executable = set()
    for section, _, rows, columns in _sections():
        for row in rows:
            for column in columns:
                expected = _expected(section, row, column)
                if isinstance(expected, NA):
                    assert expected.reason.strip(), (section, row, column)
                else:
                    assert expected in _LETTER, (section, row, column, expected)
                    executable.add((section, row, column))
    assert set(RED) <= executable, sorted(set(RED) - executable)
    assert all(red.reason.strip() and red.symptom.strip() for red in RED.values())


def _window(section, column):
    if section == "endpoint_publication":
        return endpoint.publication_doc(column)
    driver = {**ACCOUNT, **PUBLICATION, **endpoint.LISTENER}[column][0]
    return driver.__doc__.strip().splitlines()[0]


def render_status() -> str:
    grids, total, red_total = [], 0, 0
    for section, title, rows, columns in _sections():
        names = list(columns)
        grid = [f"## {title}", "", "| invalidator | " + " | ".join(f"`{name}`" for name in names) + " |",
                "| --- |" + " :-: |" * len(names)]
        for row in rows:
            cells = []
            for column in names:
                expected = _expected(section, row, column)
                if isinstance(expected, NA):
                    cells.append(".")
                    continue
                total += 1
                if (section, row, column) in RED:
                    red_total += 1
                    cells.append(f"**{_LETTER[expected]}!**")
                else:
                    cells.append(_LETTER[expected])
            grid.append(f"| `{row}` | " + " | ".join(cells) + " |")
        grids += [*grid, ""]
    lines = [
        "# Browser continuity matrix: status",
        "",
        "Generated from `tests/test_browser_continuity_matrix.py` by",
        "`python -m tests.test_browser_continuity_matrix`. Do not edit by hand.",
        "",
        f"Target: `{TARGET}`. Executable cells: **{total}**. Red on the target: **{red_total}**.",
        "",
        "Every executable cell builds the same hermetic world (temporary `AVIBE_HOME`, real config writer,",
        "real SQLite registry, a real owner decision and Controller lifetime, a receipt published through",
        "the real journal, an RS256-verified link, the real `BrowserChannel` or the real dedicated",
        "listener), drives one consumer to its decisive window, commits one real invalidation there, and",
        "asserts the consumer's final local effect against the durable state captured when the",
        "invalidation committed.",
        "",
        "A red cell is reported as xfail only when its invalidation committed and the oracle failed with",
        "the cell's named symptom. A missed seam, a failed invalidator, a setup error, an unexpected",
        "exception, a different symptom, or a red cell that passes all fail the suite, so this table is",
        "exactly what a passing run observes.",
        "",
        "Legend:",
        "",
        "- `A` applied.",
        "- `R` reconnect: a proven receipt rollover wins; nothing stale is applied or revoked, nothing",
        "  durable changes after the invalidation, and a live connection is released.",
        "- `U` unknown: nothing stale is applied or revoked and nothing durable changes after the",
        "  invalidation; the caller may retry and a supervisor pauses.",
        "- `D` dropped: the caller-authorized durable grant action commits, its notification to the stale",
        "  connection is not delivered, and a proven rollover also releases the connection.",
        "- `F` fresh: the effect may apply only after a fresh account check that follows the aging.",
        "- `C` current: the account result is current and applies; its hold projection follows the grant",
        "  row as it stands after the change.",
        "- `P` pending: the publication result is not reported or recorded as current; the receipt and",
        "  the journal (acknowledgement, intents, high-water mark, conflict) do not move on a stale result.",
        "  For endpoint withdrawals, winner history may be kept, recovery reconciles the account's real",
        "  winner without replaying the removed endpoint, and the journal is not wedged.",
        "- `H` the endpoint invariant holds.",
        "- `**X!**` marks a red cell; `.` not applicable.",
        "",
        "Oracle notes:",
        "",
        "- A refusal must be a typed `MobileError` and must not be a definitive link verdict",
        "  (`invalid_link`, `credential_retired`, `link_revoked`, `credential_reused`) derived from a stale",
        "  result.",
        "- When the invalidator's own writer revokes the link (`link_revoked`, `owner_changed`,",
        "  `pairing_retired`), a definitive answer derived from that current row is accepted, but only",
        "  with provenance: the durable state after the consumer must equal the state captured when the",
        "  invalidation committed, so a late success and a late denial end in the same state.",
        "- The decisive window closes at the consumer's final check. Where an in-memory delivery is",
        "  gated by a check followed only by synchronous application, a change after that check is a",
        "  later event, so the change is committed as the delivery starts instead.",
        "- Lock phases: in the config phase another thread commits while the consumer is about to take",
        "  the real config lock, so only a check inside the writer observes the change. In the SQLite",
        "  phase another thread commits only if it can take the config lock without waiting, which is",
        "  possible exactly when the consumer pinned its config and released the lock before SQLite;",
        "  otherwise the consumer is serialized first and its effect is expected to apply.",
        "- Read-only requests may still reach the account service after a later invalidation; only",
        "  their application is judged. Side-effecting publication sends are judged only for snapshots",
        "  consumed after the change committed.",
        "",
        *grids,
    ]
    lines += ["## Red cells by cause", ""]
    for reason, (symptom, cells) in _RED_FAMILIES.items():
        lines.append(f"- {reason} (symptom: \"{symptom}\"): "
                     + ", ".join(f"`{section}: {row} x {column}`" for section, row, column in cells))
    lines += ["", "## Invalidators", "", "| family | invalidator | production writer or transition |",
              "| --- | --- | --- |"]
    for name, (_, source) in DURABLE.items():
        lines.append(f"| durable | `{name}` | {source} |")
    for name, source in endpoint.PUBLICATION_ROWS.items():
        lines.append(f"| endpoint (publication) | `{name}` | {source} |")
    for name, source in endpoint.LISTENER_ROWS.items():
        lines.append(f"| endpoint (listener) | `{name}` | {source} |")
    lines += ["", "## Consumers and their decisive window", "", "| consumer | code | decisive window |",
              "| --- | --- | --- |"]
    for section, columns in (("account", ACCOUNT), ("publication", PUBLICATION),
                             ("endpoint_publication", endpoint.PUBLICATION), ("listener", endpoint.LISTENER)):
        for name, (_, source) in columns.items():
            lines.append(f"| `{name}` | {source} | {_window(section, name)} |")
    reasons: dict[str, list[str]] = {}
    for section, _, rows, columns in _sections():
        for row in rows:
            for column in columns:
                expected = _expected(section, row, column)
                if isinstance(expected, NA):
                    reasons.setdefault(expected.reason, []).append(f"`{row} x {column}`")
    lines += ["", "## Not applicable", ""]
    for reason, cells in reasons.items():
        lines.append(f"- {reason} ({len(cells)} cells).")
    lines += ["", "## Deliberately outside the matrix", ""]
    for name, reason in {**EXCLUDED_CONSUMERS, **EXCLUDED_INVALIDATORS}.items():
        lines.append(f"- {name}: {reason}.")
    return "\n".join(lines) + "\n"


def test_status_document_is_current():
    from pathlib import Path

    path = Path(__file__).resolve().parents[1] / STATUS_PATH
    assert path.read_text() == render_status(), "regenerate with: python -m tests.test_browser_continuity_matrix"


if __name__ == "__main__":
    from pathlib import Path

    target = Path(__file__).resolve().parents[1] / STATUS_PATH
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(render_status())
    print(target)
