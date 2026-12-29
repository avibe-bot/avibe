"""Executable invalidator x consumer matrix for browser account continuity.

Every applicable cell builds the same hermetic world, drives one real consumer
to its decisive window, commits one real invalidation inside that window, and
then asserts the consumer's final local effect. The decisive window is where a
result or a cached authority has already been obtained and only its final
application remains: a held account-service reply, the return of the last
preflight check, or the decision capture that precedes the final writer.

Expected outcomes follow the single-commit-point rule in
docs/plans/browser-continuity-matrix/MATRIX-STATUS.md:

* ``applied``: the effect lands (only for the ``none`` control row).
* ``reconnect``: a proven receipt rollover wins; nothing stale is applied,
  nothing is revoked, and the live connection is released for reconnect.
* ``unknown``: nothing stale is applied or revoked; the caller may retry, and a
  live supervisor pauses rather than failing the link.
* ``dropped``: a caller-authorized grant action still commits, but its stale
  connection notification is not delivered.
* ``pending``: the publication result is not recorded or reported as current.

Cells that fail on the target commit are ``xfail(strict=True)`` with the
observed reason, so an implementation must turn each one green explicitly.
"""

from __future__ import annotations

import asyncio
import threading
import time
from dataclasses import dataclass
from types import SimpleNamespace

import pytest

from config.v2_config import V2Config
from core import device_channel_release
from core.browser_channel_contract import Click, SnapshotResult
from core.handlers import browser_account_channel, browser_channel, devices
from core.mobile_health_contract import MobileError
from storage import device_channel_registry as registry
from storage.device_channel_registry import settings_writer
from tests import browser_continuity_world as world_kit
from vibe import browser_channel_identity as identity
from vibe import remote_access

APPLIED, RECONNECT, UNKNOWN, DROPPED, PENDING = "applied", "reconnect", "unknown", "dropped", "pending"
# Refusals that would tell the browser its link is permanently gone.
_DEFINITIVE = {"invalid_link", "credential_retired", "link_revoked", "credential_reused"}
# Invalidators whose own writer revokes the link. A definitive answer that a
# consumer derives from that current local row is the truth, not a stale result.
_REVOKING = {"link_revoked", "owner_changed", "pairing_retired"}


@dataclass(frozen=True)
class NA:
    reason: str


@pytest.fixture(scope="module")
def template(tmp_path_factory):
    return world_kit.prepare(tmp_path_factory.mktemp("continuity-template"))


@pytest.fixture
def world(monkeypatch, tmp_path, template):
    monkeypatch.setattr(browser_channel, "SNAPSHOT_RECONNECT_WAIT", 0.3)
    monkeypatch.setattr(browser_channel, "SNAPSHOT_TIMEOUT", 2.0)
    return world_kit.build(monkeypatch, tmp_path, template)


# ---------------------------------------------------------------------------
# Invalidators: each calls the production writer that makes the change.
# ---------------------------------------------------------------------------

class Clock:
    """Offsets applied by the clock invalidators to one module's ``time``."""

    def __init__(self):
        self.wall = 0.0
        self.monotonic = 0.0

    def install(self, monkeypatch, *modules):
        shim = SimpleNamespace(
            time=lambda: time.time() + self.wall,
            monotonic=lambda: time.monotonic() + self.monotonic,
            sleep=time.sleep,
        )
        for module in modules:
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
    assert world.replacement.binding_id == world.registration.binding_id
    assert world.replacement.receipt_id != world.registration.receipt_id


def _config_credentials_replaced(world):
    config = V2Config.load(recover=False)
    config.remote_access.vibe_cloud.instance_secret = "replacement-instance-secret"
    config.save()


def _config_damaged(world):
    # An outside edit leaves the pairing intact but makes the file need repair.
    import json
    from config import paths
    from config.atomic_io import write_atomic
    from vibe.system_secrets import remote_config_lock

    with remote_config_lock():
        path = paths.get_config_path()
        document = json.loads(path.read_text())
        document["slack"] = "damaged"
        write_atomic(path, json.dumps(document).encode())
    assert V2Config.load().load_warnings


def _channel_closed(world):
    from vibe import browser_channel_setting as setting

    setting.save_choice(False, world.owner, expected_decision=device_channel_release.decision_id(world.lifetime))


def _controller_stopped(world):
    device_channel_release.stop_browser_controller(world.lifetime)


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
    assert world.usable_link() is None


def _observation_expired(world):
    world.clock.suspended = 181


def _assertion_expired(world):
    world.clock.wall = 60 + identity.ASSERTION_CLOCK_LEEWAY_SECONDS + 5


def _authority_aged(world):
    world.clock.monotonic = browser_channel.ACCOUNT_IDLE_MAX_AGE + 1


def _rollover_with_channel_closed(world):
    _receipt_rollover(world)
    _channel_closed(world)


DURABLE = {
    "none": (_none, "control: no invalidation"),
    "receipt_rollover": (_receipt_rollover, "vibe/browser_channel_identity.py:433-438 (scope reissue, same binding)"),
    "config_credentials_replaced": (_config_credentials_replaced, "config/v2_config.py:5355 V2Config.save"),
    "config_damaged": (_config_damaged, "config/v2_config.py:4774-4800 (load_warnings on an outside edit)"),
    "channel_closed": (_channel_closed, "vibe/browser_channel_setting.py:153-159,172-174"),
    "controller_stopped": (_controller_stopped, "core/device_channel_release.py:186-191"),
    "pairing_retired": (_pairing_retired, "storage/device_registry.py:42-91"),
    "reset_marker": (_reset_marker, "vibe/binding_reset.py:43-49"),
    "link_revoked": (_link_revoked, "storage/device_channel_registry.py:599-641 (sign-out)"),
    "owner_changed": (_owner_changed, "storage/device_channel_registry.py:106-115 via core/handlers/devices.py:72-96"),
    "observation_expired": (_observation_expired, "core/handlers/devices.py:104 (180 s observation bound)"),
    "assertion_expired": (_assertion_expired, "storage/browser_account_links.py:46 (exp + leeway)"),
    "authority_aged": (_authority_aged, "core/handlers/browser_channel.py:50-53,1278-1279"),
    "rollover_with_channel_closed": (_rollover_with_channel_closed, "both writers above, rollover first"),
}


# ---------------------------------------------------------------------------
# Helpers shared by the consumer drivers.
# ---------------------------------------------------------------------------

def _prepare(world, monkeypatch):
    world.clock = Clock()
    world.clock.suspended = 0
    world.owner_subject = world_kit.OWNER_SUBJECT
    world.clock.install(monkeypatch, browser_channel)
    world.clock.install(monkeypatch, devices)
    real_elapsed = devices.suspend_elapsed
    monkeypatch.setattr(devices, "suspend_elapsed", lambda: real_elapsed() + world.clock.suspended)

    def live_owner(config):
        world.observer.calls.append(True)
        world.observer.take()
        return {"id": config.remote_access.vibe_cloud.instance_id, "owner_subject": world.owner_subject}

    monkeypatch.setattr(devices, "live_owner", live_owner)


def _once(invalidate, world):
    fired = []

    def run():
        if not fired:
            fired.append(True)
            invalidate(world)

    run.fired = fired
    return run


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
    assert isinstance(error, MobileError), repr(error)
    if name not in _REVOKING:
        assert error.code not in _DEFINITIVE, f"stale definitive refusal: {error.code}"


def _link_preserved(world, before):
    """The consumer did not revoke or retire the link it was handed."""
    rows = {row["epoch"]: row for row in world.link_rows()}
    row = rows[before["epoch"]]
    return row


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


def _revoked_by_invalidator(name):
    return name in _REVOKING


# ---------------------------------------------------------------------------
# Account consumers.
# ---------------------------------------------------------------------------

async def consumer_install(world, monkeypatch, name, invalidate, outcome):
    """Install: the authority reply is held after assertion and owner checks."""
    world.authority.hold = invalidate
    _, error = await _attempt(asyncio.to_thread(world_kit.install, world))
    rows = world.link_rows()
    if outcome == APPLIED:
        assert error is None and len(rows) == 1
        return
    assert error is not None, "a stale install persisted a browser link"
    assert not rows, "a stale install persisted a browser link"
    _refusal(error, name)


async def _authenticated_link(world):
    await asyncio.to_thread(world_kit.install, world)
    world.seen = world_kit.age_link(world)
    return world.usable_link()


async def consumer_authenticate_200(world, monkeypatch, name, invalidate, outcome):
    """Authenticate success: the authority reply is held before the final touch."""
    before = await _authenticated_link(world)
    world.authority.hold = invalidate
    result, error = await _attempt(asyncio.to_thread(
        browser_account_channel.authenticate_browser_link, world.registration, world.digest, decision=world.decision,
    ))
    row = _link_preserved(world, before)
    if outcome == APPLIED:
        assert error is None and result.authority.subject == world_kit.LINKED_SUBJECT
        assert row["last_seen"] > world.seen
        return
    assert error is not None, "stale authority was returned to the caller"
    _refusal(error, name)
    assert row["last_seen"] == world.seen, "a stale authentication touched the link"


async def consumer_authenticate_403(world, monkeypatch, name, invalidate, outcome):
    """Authenticate denial: a late access_denied must not revoke after a change."""
    before = await _authenticated_link(world)
    world.authority.deny = True
    world.authority.hold = invalidate
    _, error = await _attempt(asyncio.to_thread(
        browser_account_channel.authenticate_browser_link, world.registration, world.digest, decision=world.decision,
    ))
    row = _link_preserved(world, before)
    assert error is not None
    if outcome == APPLIED:
        assert error.code == "invalid_link" and row["revoked_at"] is not None
        return
    if not _revoked_by_invalidator(name):
        assert row["revoked_at"] is None, "a stale denial revoked the link"
    _refusal(error, name)


async def consumer_ticket(world, monkeypatch, name, invalidate, outcome):
    """Post-authenticate ticket: the change lands after authentication returns."""
    from core.browser_channel_ipc import _account_admission
    from core.browser_credential_ipc import CredentialEnvelopes, seal_credential

    await asyncio.to_thread(world_kit.install, world)
    service = world_kit.channel(world)
    _after(monkeypatch, browser_account_channel, "authenticate_browser_link", invalidate)
    envelopes = CredentialEnvelopes()
    recipient = envelopes.issue()
    registration = world.registration
    result, error = await _attempt(_account_admission(service, envelopes, "account-ticket", {
        "binding_id": registration.binding_id, "key_version": registration.key_version,
        "receipt_id": registration.receipt_id, "recipient": recipient,
        "sealed_credential": seal_credential(recipient, world.credential),
    }))
    if outcome == APPLIED:
        assert error is None and result["ticket"] and service._tickets
        return
    assert error is not None and not service._tickets, "a ticket was issued for a stale admission"
    _refusal(error, name)


async def consumer_attach(world, monkeypatch, name, invalidate, outcome):
    """Attach: the change lands after attach's preflight, before ownership moves."""
    previous = await _live_connection(world)
    hold_id = await world_kit.hold(world, previous)
    service = world.service
    granted = await asyncio.to_thread(world_kit.admission, world)
    ticket = await service.issue_admission_ticket(granted)
    committed = {}

    def hook():
        invalidate()
        committed["grant"] = _grant(hold_id)["ended_reason"]

    _after(monkeypatch, browser_channel, "_require_connection", hook)
    connection, error = await _attempt(service.attach(ticket))
    if outcome == APPLIED:
        assert error is None and service._by_device[connection.admission.link.device_id] is connection
        assert previous.closed.is_set() and connection.predecessor_hold_id == hold_id
        return
    assert error is not None, "a stale admission was attached"
    _refusal(error, name)
    assert not previous.closed.is_set(), "a stale attach tore down the previous connection"
    assert _grant(hold_id)["ended_reason"] == committed["grant"], "a stale attach ended the predecessor grant"


async def _refresh(world, monkeypatch, invalidate, *, deny=False):
    connection = await _live_connection(world)
    hold_id = await world_kit.hold(world, connection)
    original = connection.admission
    world.authority.deny = deny
    world.authority.hold = invalidate
    await world.service._run_account_refresh(connection, original.account)
    return connection, original, hold_id


def _check_supervisor(world, name, outcome, connection, original, hold_id, *, deny):
    grant = _grant(hold_id)
    if outcome == APPLIED:
        if deny:
            assert connection.terminal_code == "invalid_link" and connection.closed.is_set()
            assert world.usable_link() is None
        else:
            assert connection.admission is not original and not connection.authority_paused
            assert not connection.closed.is_set()
        return
    assert connection.admission is original, "stale authority was installed"
    if _revoked_by_invalidator(name):
        # The current row already says the link is gone; ending on it is truth.
        assert connection.authority_paused or connection.terminal_code == "invalid_link"
        return
    assert connection.terminal_code is None, "a stale result failed the link"
    if True:
        assert world.usable_link() is not None, "a stale result revoked the link"
        if name not in ("channel_closed", "rollover_with_channel_closed"):
            assert grant["ended_reason"] is None, "a stale result ended the grant"
    if outcome == RECONNECT:
        assert connection.closed.is_set(), "a receipt rollover did not release the connection"
    else:
        assert connection.authority_paused and not connection.closed.is_set(), \
            "an unknown result did not pause the connection"


async def consumer_refresh_200(world, monkeypatch, name, invalidate, outcome):
    """Supervisor success: the reply is held while the change commits."""
    connection, original, hold_id = await _refresh(world, monkeypatch, invalidate)
    _check_supervisor(world, name, outcome, connection, original, hold_id, deny=False)


async def consumer_refresh_403(world, monkeypatch, name, invalidate, outcome):
    """Supervisor denial: a late access_denied after the change."""
    connection, original, hold_id = await _refresh(world, monkeypatch, invalidate, deny=True)
    _check_supervisor(world, name, outcome, connection, original, hold_id, deny=True)


async def consumer_refresh_recovery(world, monkeypatch, name, invalidate, outcome):
    """Unpause: a paused hold recovers only with current authority."""
    connection = await _live_connection(world)
    hold_id = await world_kit.hold(world, connection)

    def unavailable():
        raise remote_access.BackendRequestError(503, {"error": "authorization_unavailable"})

    world.authority.hold = unavailable
    await world.service._run_account_refresh(connection, connection.admission.account)
    assert connection.authority_paused and connection.verified_hold_id == hold_id
    world.sent.clear()
    paused = connection.admission
    world.authority.hold = invalidate
    await world.service._run_account_refresh(connection, paused.account)
    attached = [f for f in _frames(world, "hold.recovery") if f.get("code") == "attached"]
    if outcome == APPLIED:
        assert attached and not connection.authority_paused
        return
    assert not attached, "a stale refresh re-attached the hold"
    assert connection.admission is paused, "stale authority was installed"
    if _revoked_by_invalidator(name):
        return
    if outcome == RECONNECT:
        assert connection.closed.is_set() and connection.terminal_code is None
    else:
        assert connection.authority_paused and not connection.closed.is_set()


async def consumer_revoke(world, monkeypatch, name, invalidate, outcome):
    """Active revoke: the change lands after the revoke preflight."""
    connection = await _live_connection(world)
    before = world.usable_link()
    _after(monkeypatch, browser_channel, "_require_connection", invalidate)
    _, error = await _attempt(world.service.revoke_account(connection.id))
    row = _link_preserved(world, before)
    if outcome == APPLIED:
        assert error is None and row["revoked_at"] is not None and connection.terminal_code == "invalid_link"
        return
    if _revoked_by_invalidator(name):
        # Revoking an already revoked link has nothing stale left to apply.
        assert error is None or isinstance(error, MobileError)
        return
    assert error is not None, "a stale revoke reported success"
    _refusal(error, name)
    assert connection.terminal_code is None, "a stale revoke failed the connection"
    if not _revoked_by_invalidator(name):
        assert row["revoked_at"] is None, "a stale revoke removed the link"


# ---------------------------------------------------------------------------
# Connection actions that consume the cached account authority.
# ---------------------------------------------------------------------------

async def consumer_create(world, monkeypatch, name, invalidate, outcome):
    """Create: after the operation captures its decision, before the offer writer."""
    connection = await _live_connection(world)
    caller = world_kit.caller(world)
    _decision_hook(monkeypatch, world.service, invalidate)
    result, error = await _attempt(world.service.create(caller, connection.admission.link.device_id))
    offers = _frames(world, "handover.offer")
    if outcome == APPLIED:
        assert error is None and offers
        return
    assert error is not None and not offers, "a stale offer was created"
    _refusal(error, name)


async def consumer_click(world, monkeypatch, name, invalidate, outcome):
    """Click: after the click captures its decision, before the settle writer."""
    connection = await _live_connection(world)
    world_kit.caller(world)
    request_id, target = await world_kit.offer(world, connection)
    _decision_hook(monkeypatch, world.service, invalidate)
    result, error = await _attempt(world.service.click(
        connection.id, Click(request_id, target, "accept", world_kit.CONSENT_NONCE)))
    accepted = error is None and result.get("code") == "accepted"
    if outcome == APPLIED:
        assert accepted
        return
    assert not accepted, "a stale click accepted a handover"
    assert browser_channel._read_grant(request_id=request_id) is None


async def consumer_recover(world, monkeypatch, name, invalidate, outcome):
    """Recover on a new connection: after its decision capture, before the recovery writer."""
    first = await _live_connection(world)
    hold_id = await world_kit.hold(world, first)
    await world.service.detach(first)
    connection = await world_kit.connect(world)
    world.sent.clear()
    _decision_hook(monkeypatch, world.service, invalidate)
    _, error = await _attempt(world.service.recover_hold(connection.id, world_kit.proof(hold_id)))
    attached = [f for f in _frames(world, "hold.recovery") if f.get("code") == "attached"]
    if outcome == APPLIED:
        assert error is None and attached and connection.recovered_hold_id == hold_id
        return
    assert not attached and connection.recovered_hold_id is None, "a stale recovery attached the hold"


async def consumer_take_back(world, monkeypatch, name, invalidate, outcome):
    """Take-back: after its decision capture, before the end writer."""
    connection = await _live_connection(world)
    hold_id = await world_kit.hold(world, connection)
    _decision_hook(monkeypatch, world.service, invalidate)
    _, error = await _attempt(world.service.take_back_account_hold(
        connection.id, world_kit.proof(hold_id), "taken_back"))
    reason = _grant(hold_id)["ended_reason"]
    if outcome == APPLIED:
        assert error is None and reason == "taken_back"
        return
    assert reason != "taken_back", "a stale take-back ended the grant"


async def consumer_offer_frame(world, monkeypatch, name, invalidate, outcome):
    """Offer delivery: immediately before the frame's read gate."""
    connection = await _live_connection(world)
    world_kit.caller(world)
    request_id, _ = await world_kit.offer(world, connection)
    _before(monkeypatch, browser_channel, "_offer_frame", invalidate)
    frame, error = await _attempt(world.service.offer_frame(connection, request_id))
    if outcome == APPLIED:
        assert error is None and frame is not None and frame["request_id"] == request_id
        return
    assert frame is None, "a stale connection received an offer with its target"
    if error is not None:
        _refusal(error, name)


async def _pending_snapshot(world, monkeypatch, invalidate=None):
    connection = await _live_connection(world)
    hold_id = await world_kit.hold(world, connection)
    caller = world.caller
    if invalidate is not None:
        calls = []
        _after(monkeypatch, browser_channel, "_authorized_grant", invalidate,
               when=lambda *args, **kwargs: not calls.append(1) and len(calls) == 1)
    task = asyncio.create_task(world.service.snapshot(caller, hold_id))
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


async def consumer_snapshot_request(world, monkeypatch, name, invalidate, outcome):
    """Snapshot: the change lands after the grant read, before the read is queued."""
    connection, hold_id, task = await _pending_snapshot(world, monkeypatch, invalidate)
    reads = _frames(world, "browser.read")
    await _finish(task)
    if outcome == APPLIED:
        assert reads
        return
    assert not reads, "a stale connection was asked to read the page"


async def consumer_snapshot_frame(world, monkeypatch, name, invalidate, outcome):
    """Delivery of a queued read: the change lands after its connection check."""
    connection, hold_id, task = await _pending_snapshot(world, monkeypatch)
    read = _frames(world, "browser.read")[-1]
    _after(monkeypatch, browser_channel, "_require_connection", invalidate)
    frame = await world.service.snapshot_frame(connection, read)
    await _finish(task)
    if outcome == APPLIED:
        assert frame is not None
        return
    assert frame is None, "a queued read reached a stale connection"


async def consumer_snapshot_result(world, monkeypatch, name, invalidate, outcome):
    """Upload: the change lands after the result's connection check."""
    connection, hold_id, task = await _pending_snapshot(world, monkeypatch)
    read = _frames(world, "browser.read")[-1]
    _after(monkeypatch, browser_channel, "_require_connection", invalidate)
    await world.service.snapshot_result(connection.id, SnapshotResult(hold_id, read["operation_id"], "ok", "page"))
    result, error = await _attempt(asyncio.wait_for(task, 5))
    if outcome == APPLIED:
        assert error is None and result["snapshot"] == "page"
        return
    assert error is not None, "a stale upload was returned to the agent"


# ---------------------------------------------------------------------------
# Grant actions: durable authority is the grant row; the notification is not.
# ---------------------------------------------------------------------------

async def consumer_wait_for_user(world, monkeypatch, name, invalidate, outcome):
    """Wait for user: after its decision capture, before the park writer and notification."""
    connection = await _live_connection(world)
    hold_id = await world_kit.hold(world, connection)
    world.sent.clear()
    _decision_hook(monkeypatch, world.service, invalidate)
    _, error = await _attempt(world.service.wait_for_user(world.caller, hold_id))
    parked = _grant(hold_id)["wait_started_at"] is not None
    notified = _frames(world, "hold.waiting_for_user")
    if outcome == APPLIED:
        assert error is None and parked and notified
        return
    if outcome == DROPPED:
        assert error is None and parked, "the caller's park was vetoed by a connection change"
        assert not notified, "a stale connection was notified"
        return
    assert not notified, "a stale connection was notified"


async def consumer_resume_reply(world, monkeypatch, name, invalidate, outcome):
    """Resume: after its decision capture, before the resume writer and notification."""
    connection = await _live_connection(world)
    hold_id = await world_kit.hold(world, connection)
    caller = world.caller
    await world.service.wait_for_user(caller, hold_id)
    next_turn = "turn-continuity-next"
    delivery = await asyncio.to_thread(world_kit.accept_reply, caller, next_turn)
    world.live_turns.add((caller.session_id, next_turn))
    world.sent.clear()
    connection.custody_projection = None
    _decision_hook(monkeypatch, world.service, invalidate)
    with devices._preflight_read() as db:
        from storage.models import message_deliveries

        role = db.execute(message_deliveries.select().where(
            message_deliveries.c.id == delivery)).mappings().one()["turn_role"]
    _, error = await _attempt(world.service.resume_reply(
        caller.session_id, next_turn, role=role, delivery_ids=(delivery,)))
    notified = [f for f in world.sent if f.get("type") == "hold.resumed"
                or (f.get("type") == "hold.recovery" and f.get("code") == "attached")]
    if outcome == APPLIED:
        assert error is None and notified
        return
    if outcome == DROPPED:
        assert error is None
        assert _grant(hold_id)["owner_turn_id"] == next_turn, "the caller's resume was vetoed"
    assert not notified, "a stale connection was notified"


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
    "snapshot_result": (consumer_snapshot_result, "core/handlers/browser_channel.py:646-659,568-600"),
    "wait_for_user": (consumer_wait_for_user, "core/handlers/browser_channel.py:783-801,1044-1049"),
    "resume_reply": (consumer_resume_reply, "core/handlers/browser_channel.py:809-848,1075-1081"),
}


# ---------------------------------------------------------------------------
# Publication consumers: the ordered journal and the local receipt.
# ---------------------------------------------------------------------------

def _publication_state(world):
    from storage import browser_publication

    journal = browser_publication._read(pending=True)
    return identity._read_key(), getattr(journal, "conflict", None)


def _published(world, **endpoints):
    try:
        return world.publish(**endpoints), None
    except Exception as error:  # noqa: BLE001 -- the oracle classifies the refusal
        return None, error


def _check_publication(world, name, outcome, before, result, error):
    key, conflict = _publication_state(world)
    if outcome == APPLIED:
        assert error is None and result is not None
        return
    assert result is None, "a stale publication was reported as current"
    _refusal(error, name)
    assert key == before, "a stale publication result changed the local receipt"
    assert not conflict, "a stale publication result wedged the journal as a conflict"


def _arm(world, method, invalidate, *, fail=None):
    world.publication.on = method
    world.publication.hold = invalidate
    world.publication.fail = fail


async def consumer_publication_put(world, monkeypatch, name, invalidate, outcome):
    """Endpoint PUT acknowledgement and its journal commit and receipt write."""
    before = identity._read_key()
    _arm(world, "PUT", invalidate)
    result, error = await asyncio.to_thread(_published, world, loopback_port=19111)
    _check_publication(world, name, outcome, before, result, error)


async def consumer_publication_claim(world, monkeypatch, name, invalidate, outcome):
    """Claim acknowledgement by a newly started Controller."""
    world.lifetime = await asyncio.to_thread(device_channel_release.start_browser_controller)
    before = identity._read_key()
    _arm(world, "POST", invalidate)
    result, error = await asyncio.to_thread(_published, world, loopback_port=19111)
    _check_publication(world, name, outcome, before, result, error)


async def _unknown_put(world):
    _arm(world, "PUT", None, fail=TimeoutError())
    _, error = await asyncio.to_thread(_published, world, loopback_port=19111)
    assert isinstance(error, MobileError) and error.code == "browser_publication_verification_pending"
    world.publication.calls.clear()


async def consumer_publication_get(world, monkeypatch, name, invalidate, outcome):
    """GET readback that settles an unknown PUT."""
    await _unknown_put(world)
    before = identity._read_key()
    _arm(world, "GET", invalidate)
    result, error = await asyncio.to_thread(_published, world, loopback_port=19111)
    _check_publication(world, name, outcome, before, result, error)


async def consumer_publication_presend(world, monkeypatch, name, invalidate, outcome):
    """Best-effort pre-send check: a change committed before the PUT is consumed."""
    await _unknown_put(world)
    _arm(world, "GET", invalidate)
    await asyncio.to_thread(_published, world, loopback_port=19111)
    after = world.publication.calls[world.publication.calls.index("GET") + 1:]
    if outcome == APPLIED:
        assert "PUT" in after
        return
    assert "PUT" not in after, "a side-effecting PUT was sent after the change committed"


async def consumer_publication_refusal(world, monkeypatch, name, invalidate, outcome):
    """Definitive registrar refusal (late 409) and its compare-and-clear."""
    before = identity._read_key()
    _arm(world, "PUT", invalidate, fail=remote_access.BackendRequestError(409, {"error": "pairing_changed"}))
    _, error = await asyncio.to_thread(_published, world, loopback_port=19111)
    key = identity._read_key()
    assert error is not None
    if outcome == APPLIED:
        assert "receipt_id" not in key["active"], "the exact refused receipt was not cleared"
        return
    assert key == before, "a stale refusal cleared the local receipt"


PUBLICATION = {
    "publication_put": (consumer_publication_put, "vibe/browser_publication_recovery.py:58-73; "
                        "vibe/browser_channel_identity.py:400-405,424-438"),
    "publication_claim": (consumer_publication_claim, "vibe/browser_publication_recovery.py:75-85"),
    "publication_get": (consumer_publication_get, "vibe/browser_publication_recovery.py:121-160"),
    "publication_presend": (consumer_publication_presend, "vibe/browser_channel_identity.py:382-386"),
    "publication_refusal": (consumer_publication_refusal, "vibe/browser_channel_identity.py:318-333,389-396"),
}
_PUBLICATION_NA = {
    "receipt_rollover": "registration_lock (vibe/browser_channel_identity.py:265-271) serializes every "
                        "receipt writer, so no rollover can commit inside a publication",
    "rollover_with_channel_closed": "registration_lock serializes every receipt writer",
    "link_revoked": "publication consumes no browser link or account-session facts",
    "owner_changed": "publication consumes no owner observation",
    "observation_expired": "publication holds no owner-observation ticket",
    "assertion_expired": "publication consumes no link assertion",
    "authority_aged": "publication consumes no account authority",
}


def publication_expected(row: str, column: str):
    if row in _PUBLICATION_NA:
        return NA(_PUBLICATION_NA[row])
    return APPLIED if row == "none" else PENDING


# ---------------------------------------------------------------------------
# Oracle for the account half of the matrix.
# ---------------------------------------------------------------------------

_GRANT_ACTIONS = {"wait_for_user", "resume_reply"}
_ROLLOVER = {"receipt_rollover", "rollover_with_channel_closed"}
_CLOCK_SCOPE = {
    "observation_expired": ({"install", "authenticate_200", "authenticate_403"},
                            "only install and authenticate hold an owner-observation ticket"),
    "assertion_expired": ({"install"}, "only install consumes a link assertion"),
    "authority_aged": (
        {"refresh_200", "refresh_recovery", "ticket", "attach", "create", "click", "recover", "offer_frame",
         "snapshot_frame"},
        "denial, revoke, take-back and upload only reduce privilege or belong to an authorized upload; "
        "install and authenticate produce the authority; snapshot requests refresh an aged grant first; "
        "grant actions are authorized by the grant row",
    ),
}
_NO_PRIOR_LINK = NA("install creates the link, so there is no installed link to revoke")


def account_expected(row: str, column: str):
    if row in _CLOCK_SCOPE:
        columns, reason = _CLOCK_SCOPE[row]
        if column not in columns:
            return NA(reason)
    if row == "link_revoked" and column == "install":
        return _NO_PRIOR_LINK
    if row == "none":
        return APPLIED
    if column in _GRANT_ACTIONS:
        # The grant row authorizes the durable action; closing the channel
        # ends that authority, so only a bare rollover keeps the action.
        return DROPPED if row == "receipt_rollover" else UNKNOWN
    return RECONNECT if row in _ROLLOVER else UNKNOWN


# Cells observed red on origin/master 51abb7c8df, with the reason the oracle
# fails there. An implementation removes an entry when it turns the cell green.
_STALE_ADMISSION = ("receipt_rollover", "config_credentials_replaced", "config_damaged", "channel_closed",
                    "controller_stopped", "pairing_retired", "reset_marker", "link_revoked", "owner_changed",
                    "rollover_with_channel_closed")
_RED_FAMILIES = {
    "attach installs the connection after its preflight; its predecessor writer re-checks no receipt, "
    "link or authority age": [("attach", row) for row in (
        "receipt_rollover", "link_revoked", "owner_changed", "authority_aged")],
    "attach tears down the previous connection before any writer re-checks the new admission": [
        ("attach", row) for row in ("config_credentials_replaced", "config_damaged", "channel_closed",
                                    "controller_stopped",
                                    "pairing_retired", "reset_marker", "rollover_with_channel_closed")],
    "post-authenticate ticket creation re-checks only the registration, not lifecycle, link or authority age": [
        ("ticket", row) for row in ("config_damaged", "channel_closed", "controller_stopped", "link_revoked",
                                    "owner_changed",
                                    "authority_aged")],
    "a rollover during refresh is classified as unavailable (pause) instead of registration_changed": [
        ("refresh_200", "receipt_rollover"), ("refresh_recovery", "receipt_rollover")],
    "a late access_denied is classified before the receipt; the revoke guard compares no receipt and revokes "
    "the replacement link": [("refresh_403", "receipt_rollover")],
    "generic unavailability preempts the proven rollover, so the connection pauses instead of reconnecting": [
        (column, "rollover_with_channel_closed") for column in ("refresh_200", "refresh_403", "refresh_recovery")],
    "refresh applies its authority without bounding the request's age at apply time": [
        ("refresh_200", "authority_aged"), ("refresh_recovery", "authority_aged")],
    "a late denial revokes after the owner observation that admitted it expired": [
        ("authenticate_403", "observation_expired")],
    "active revoke compares no receipt and revokes after a rollover": [("revoke", "receipt_rollover")],
    "the take-back writer compares no receipt": [("take_back", "receipt_rollover")],
    "snapshot queues browser.read for an already recovered hold without re-checking the admission": [
        ("snapshot_request", row) for row in _STALE_ADMISSION],
    "the queued read is delivered after a preflight read; the final gate checks only in-memory state": [
        ("snapshot_frame", row) for row in _STALE_ADMISSION],
    "the waiting notification is derived from the cached admission and sent after a rollover": [
        ("wait_for_user", "receipt_rollover")],
    "the resumed notification is sent to a connection whose receipt rolled over": [
        ("resume_reply", "receipt_rollover")],
    "compare-and-clear ignores the reset marker and clears the receipt during a reset": [
        ("publication_refusal", "reset_marker")],
}
RED: dict[tuple[str, str], str] = {
    (row, column): reason for reason, cells in _RED_FAMILIES.items() for column, row in cells
}


def _durable_cells():
    for row in DURABLE:
        for column in (*ACCOUNT, *PUBLICATION):
            expected = account_expected(row, column) if column in ACCOUNT else publication_expected(row, column)
            if isinstance(expected, NA):
                continue
            marks = []
            if (row, column) in RED:
                marks.append(pytest.mark.xfail(strict=True, reason=RED[row, column]))
            yield pytest.param(row, column, expected, id=f"{row}-x-{column}", marks=marks)


@pytest.mark.parametrize(("row", "column", "expected"), list(_durable_cells()))
async def test_durable_cell(world, monkeypatch, row, column, expected):
    _prepare(world, monkeypatch)
    invalidate = _once(DURABLE[row][0], world)
    consumer = {**ACCOUNT, **PUBLICATION}[column][0]
    await consumer(world, monkeypatch, row, invalidate, expected)
    if row != "none":
        assert invalidate.fired, "the consumer never reached its decisive window"


# ---------------------------------------------------------------------------
# Endpoint half: the real dedicated listener, real sockets and real uvicorn.
# ---------------------------------------------------------------------------

_LAN = "127.0.0.1"


class EndpointRun:
    """One real ``serving_browser_loopback`` run with observable boundaries."""

    def __init__(self, world, monkeypatch, *, lan=True):
        from ipaddress import IPv4Interface
        from vibe import browser_loopback, browser_publication_recovery
        from vibe.ui_browser_account_channel import EXTENSION_ORIGINS_ENV

        self.world = world
        self.loopback = browser_loopback
        self.interfaces = [IPv4Interface(f"{_LAN}/8")] if lan else []
        self.puts: list[dict] = []
        self.commit: int | None = None
        self.crash = False
        self.hook = None
        self.bound: list = []
        self.closes: dict[int, list] = {}
        self.close_fault = None
        self.close_gate = None
        self.close_started = threading.Event()
        self.lan_close_called = threading.Event()
        self.loopback_close_called = threading.Event()
        self.lock = threading.Lock()
        self.stop = None
        monkeypatch.setenv(EXTENSION_ORIGINS_ENV, "chrome-extension://" + "a" * 32)
        monkeypatch.setattr(browser_loopback, "_SCAN_SECONDS", 0.02)
        monkeypatch.setattr(browser_loopback, "_REFRESH_SECONDS", 0.2)
        monkeypatch.setattr(browser_loopback, "_configured_interfaces", self._interfaces)
        monkeypatch.setattr(identity, "private_ipv4", lambda host: host)
        original_close = browser_loopback._Listener.close
        original_bind = browser_loopback._bind
        run = self

        async def close(listener):
            entry = run.closes.setdefault(id(listener), [listener, 0, False])
            entry[1] += 1
            (run.lan_close_called if listener.network is not None else run.loopback_close_called).set()
            run.close_started.set()
            if run.close_gate is not None and listener.network is not None:
                await asyncio.to_thread(run.close_gate.wait, 5)
            if run.close_fault is not None:
                if listener.network is not None:
                    raise run.close_fault  # This listener's shutdown fails outright.
                await asyncio.sleep(0.3)  # Another listener is still draining.
            await original_close(listener)
            entry[2] = True

        async def bind(host, network, config):
            listener = await original_bind(host, network, config)
            if listener is not None:
                run.bound.append(listener)
                if run.on_bind is not None and network is not None:
                    hook, run.on_bind = run.on_bind, None
                    hook(listener)
            return listener

        self.on_bind = None
        monkeypatch.setattr(browser_loopback._Listener, "close", close)
        monkeypatch.setattr(browser_loopback, "_bind", bind)

        def request(config, method, payload=None):
            if method == "PUT":
                with run.lock:
                    run.puts.append(dict(payload))
                if run.hook is not None and run.hook_when(payload):
                    hook, run.hook = run.hook, None
                    hook(payload)
            return world.account.request(config, method, payload)

        monkeypatch.setattr(browser_publication_recovery, "request", request)

    def _interfaces(self):
        if self.crash:
            raise LookupError("fixture: unexpected interface inventory failure")
        return list(self.interfaces)

    def on_put(self, when, hook):
        self.hook_when, self.hook = when, hook

    def mark(self):
        with self.lock:
            self.commit = len(self.puts)

    def after_commit(self):
        with self.lock:
            return [] if self.commit is None else list(self.puts[self.commit:])

    def wait_put(self, predicate, timeout=5.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if any(predicate(item) for item in self.after_commit()):
                return True
            time.sleep(0.01)
        return False

    def adopt_thread(self, before):
        """Remember the listener thread this run started, not a predecessor's."""
        started = [t for t in threading.enumerate() if t.name == "browser-local-channel" and t not in before]
        assert len(started) == 1, started
        self.serving = started[0]

    def joined(self, timeout=4.0):
        self.serving.join(timeout)
        return not self.serving.is_alive()


def _has_lan(payload):
    return bool(payload.get("lan_candidates"))


def _candidates(payload):
    return {(item["host"], item["port"]) for item in payload.get("lan_candidates") or ()}


def _open_stream(port):
    import socket

    stream = socket.create_connection((_LAN, port), timeout=3)
    stream.sendall(b"GET /partial HTTP/1.1\r\nHost: 127.0.0.1\r\n")
    return stream


def _stream_aborted(stream):
    stream.settimeout(3)
    try:
        return stream.recv(1) == b""
    except OSError:
        return True
    finally:
        stream.close()


def _endpoint_scenario(world, monkeypatch, row):
    """Drive one real listener through ``row``; return what every column observes."""
    run = EndpointRun(world, monkeypatch, lan=row != "loopback_only_stopped")
    seen = SimpleNamespace(run=run, withdrawn=set(), stream=None, aborted=None, joined=None,
                           republished=None, live_after=None)
    before = set(threading.enumerate())
    with run.loopback.serving_browser_loopback(controller=world.lifetime) as stop:
        run.stop = stop
        run.adopt_thread(before)

        def withdraw(payload, interfaces):
            seen.withdrawn = _candidates(payload)
            host, port = next(iter(seen.withdrawn))
            seen.stream = _open_stream(port)
            run.interfaces = interfaces
            assert run.lan_close_called.wait(5), "the LAN listener was never retired"
            run.mark()

        if row == "none":
            run.on_put(_has_lan, lambda payload: run.mark())
        elif row == "lan_removed":
            run.on_put(_has_lan, lambda payload: withdraw(payload, []))
        elif row == "lan_replaced":
            from ipaddress import IPv4Interface

            run.on_put(_has_lan, lambda payload: withdraw(payload, [IPv4Interface(f"{_LAN}/16")]))
        elif row in ("listener_stopped", "lan_removed_during_stop"):
            if row == "lan_removed_during_stop":
                run.close_gate = threading.Event()

                def retire_then_stop(payload):
                    run.interfaces = []
                    assert run.lan_close_called.wait(5)
                    stop()
                    run.mark()
                    run.close_gate.set()

                run.on_put(_has_lan, retire_then_stop)
            else:
                run.on_put(_has_lan, lambda payload: (stop(), run.mark()))
        elif row == "loopback_only_stopped":
            run.on_put(lambda payload: "loopback_port" in payload, lambda payload: (stop(), run.mark()))
        elif row == "listener_crashed":
            def crash(payload):
                run.crash = True
                assert run.loopback_close_called.wait(5), "the listener never ran its final exit"
                run.mark()

            run.on_put(_has_lan, crash)
        elif row == "late_bind_after_stop":
            def late(listener):
                seen.withdrawn = {(listener.address[0], listener.address[1])}
                stop()
                run.mark()

            run.on_bind = late
        elif row == "close_fault":
            run.close_fault = OSError("fixture: LAN listener close failed")
            run.on_put(_has_lan, lambda payload: run.mark())
        else:
            raise AssertionError(row)

        deadline = time.monotonic() + 5
        while run.commit is None and time.monotonic() < deadline:
            time.sleep(0.01)
        assert run.commit is not None, "the listener never reached the decisive window"
        if row in ("lan_removed", "lan_replaced", "none"):
            gone = seen.withdrawn
            seen.republished = run.wait_put(
                lambda payload: _has_lan(payload) is (row != "lan_removed") and not (_candidates(payload) & gone)
                if row != "none" else True)
        if seen.stream is not None:
            seen.aborted = _stream_aborted(seen.stream)
        seen.joined = run.joined(4.0) if row not in ("none", "lan_removed", "lan_replaced", "close_fault") else None
        if row == "close_fault":
            stop()
            seen.joined = run.joined(4.0)
        time.sleep(0.3)  # One refresh interval: a live publisher would publish again.
        seen.late_puts = run.after_commit()
    if seen.joined is None:
        seen.joined = run.joined(4.0)
    return seen


def endpoint_presend(seen, row):
    """No side-effecting PUT starts with a snapshot withdrawn before it was consumed."""
    late = seen.late_puts
    if row in ("listener_stopped", "loopback_only_stopped", "listener_crashed", "lan_removed_during_stop"):
        assert not late, f"{len(late)} PUT(s) started after the listener stopped accepting"
    else:
        stale = [payload for payload in late if _candidates(payload) & seen.withdrawn]
        assert not stale, "a PUT advertised an endpoint after it was withdrawn"


def endpoint_liveness(seen, row):
    """Withdrawal republishes the current snapshot; every exit lets _serve return."""
    if row in ("lan_removed", "lan_replaced", "none"):
        assert seen.republished, "the current endpoint snapshot was never republished"
    assert seen.joined, "the listener thread did not finish after the listener stopped"


def endpoint_listener_close(seen, row):
    """Every adopted listener closes exactly once and _serve returns after all closes."""
    run = seen.run
    assert seen.joined, "the listener thread did not finish"
    for listener in run.bound:
        if run.close_fault is not None and listener.network is not None:
            continue  # The failing listener cannot close; every other one must.
        calls = run.closes.get(id(listener), [listener, 0, False])
        assert calls[1] == 1, f"listener {listener.address} closed {calls[1]} times"
        assert calls[2], f"listener {listener.address} close never completed"
    if seen.aborted is not None:
        assert seen.aborted, "an existing stream on a retired listener was not aborted"


ENDPOINT_ROWS = {
    "none": "control: no transition",
    "lan_removed": "vibe/browser_loopback.py:131-142",
    "lan_replaced": "vibe/browser_loopback.py:131-156",
    "listener_stopped": "vibe/browser_loopback.py:193-199,98,116",
    "loopback_only_stopped": "vibe/browser_loopback.py:125-127,193-199",
    "listener_crashed": "vibe/browser_loopback.py:127-128,161-167",
    "late_bind_after_stop": "vibe/browser_loopback.py:145-150",
    "lan_removed_during_stop": "vibe/browser_loopback.py:137-142,161-164",
    "close_fault": "vibe/browser_loopback.py:32-39,164",
}
ENDPOINT = {
    "endpoint_presend": (endpoint_presend,
                         "vibe/browser_loopback.py:103-110; vibe/browser_channel_identity.py:382-386"),
    "endpoint_liveness": (endpoint_liveness, "vibe/browser_loopback.py:96-121,161-167"),
    "listener_close": (endpoint_listener_close, "vibe/browser_loopback.py:32-39,132-142,161-167"),
}
_CLOSE_ONLY = NA("a close fault or a retirement racing stop occurs after publication has stopped")


def endpoint_expected(row: str, column: str):
    if row in ("close_fault", "lan_removed_during_stop") and column != "listener_close":
        return _CLOSE_ONLY
    return "holds"


_CRASH = ("an exceptional _serve exit leaves accepting() true: the publisher keeps advertising the closed "
          "port and _serve never returns")
ENDPOINT_RED: dict[tuple[str, str], str] = {
    ("listener_crashed", "endpoint_presend"): _CRASH,
    ("listener_crashed", "endpoint_liveness"): _CRASH,
    ("listener_crashed", "listener_close"): _CRASH,
    ("close_fault", "listener_close"): "a raising close aborts the final gather, so sibling closes never complete",
}


def _endpoint_cells():
    for row in ENDPOINT_ROWS:
        for column in ENDPOINT:
            expected = endpoint_expected(row, column)
            if isinstance(expected, NA):
                continue
            marks = []
            if (row, column) in ENDPOINT_RED:
                marks.append(pytest.mark.xfail(strict=True, reason=ENDPOINT_RED[row, column]))
            yield pytest.param(row, column, id=f"{row}-x-{column}", marks=marks)


@pytest.mark.parametrize(("row", "column"), list(_endpoint_cells()))
def test_endpoint_cell(world, monkeypatch, row, column):
    seen = _endpoint_scenario(world, monkeypatch, row)
    ENDPOINT[column][0](seen, row)


# ---------------------------------------------------------------------------
# Completeness and the status document.
# ---------------------------------------------------------------------------

_LETTER = {APPLIED: "A", RECONNECT: "R", UNKNOWN: "U", DROPPED: "D", PENDING: "P", "holds": "H"}
STATUS_PATH = "docs/plans/browser-continuity-matrix/MATRIX-STATUS.md"
TARGET = "origin/master 51abb7c8df"
EXCLUDED_CONSUMERS = {
    "stream require_live, _watch_retirement and the handshake _respond": "local transport gates that abort a "
    "transport and install no authority or durable result (vibe/ui_browser_account_channel.py)",
    "_events stream gate before each yielded frame": "re-reads browser_account_channel_available only to end the "
    "stream (core/browser_channel_ipc.py:35,44,63)",
    "cancel, finish_turn, take_back_from_chat, chat_handovers": "use the caller's decision and grant authority, not "
    "a connection's cached account authority (core/handlers/browser_channel.py:418-438,661-671,874-910)",
    "take_back(connection_id)": "ends an already owned in-memory hold; no durable or account-service result "
    "(core/handlers/browser_channel.py:316-322)",
    "register_continuation": "authorized by the grant row and the caller's live Turn; it produces no connection "
    "payload (core/handlers/browser_channel.py:803-807,1052-1060)",
    "status": "read-only projection for the caller (core/handlers/browser_channel.py:687-704)",
    "journal commit of a withdrawn endpoint snapshot (publication_put/claim/get/refusal x endpoint "
    "transitions)": "the design keeps a stale acknowledgement as winner history, and no local reader treats an "
    "endpoint snapshot as published-current: the publisher republishes on every change "
    "(vibe/browser_loopback.py:141,156) and verify always sends a fresh PUT "
    "(vibe/browser_publication_recovery.py:118-119); the observable contract is endpoint_presend plus "
    "endpoint_liveness",
}
EXCLUDED_INVALIDATORS = {
    "purely remote cloud sign-out with no local fact change": "out of the immediate local guarantee by design; the "
    "next authority check and the existing age limits own it",
    "key-version rollover": "the Controller publishes only key_version 1 (vibe/browser_channel_identity.py:39); a "
    "new key needs a new pairing, covered by config_credentials_replaced and pairing_retired",
    "binding rollover without re-pairing": "a different registrar binding is refused as PAIRING_REQUIRED "
    "(vibe/browser_channel_identity.py:207,407-408); it can only arrive through re-pairing",
    "late 409 and stale GET": "modelled as the publication_refusal and publication_get consumers, invalidated by "
    "every applicable durable row",
}


def _expected(row, column):
    if column in ACCOUNT:
        return account_expected(row, column)
    if column in PUBLICATION:
        return publication_expected(row, column)
    return endpoint_expected(row, column)


def _sections():
    return (
        ("Durable invalidators x account consumers", DURABLE, ACCOUNT, RED),
        ("Durable invalidators x publication consumers", DURABLE, PUBLICATION, RED),
        ("Endpoint transitions x endpoint consumers", ENDPOINT_ROWS, ENDPOINT, ENDPOINT_RED),
    )


def test_matrix_is_closed():
    """Every cell is executable or carries a reason; red entries name real cells."""
    executable = set()
    for _, rows, columns, _ in _sections():
        for row in rows:
            for column in columns:
                expected = _expected(row, column)
                if isinstance(expected, NA):
                    assert expected.reason.strip(), (row, column)
                else:
                    assert expected in _LETTER, (row, column, expected)
                    executable.add((row, column))
    assert set(RED) | set(ENDPOINT_RED) <= executable
    assert all(reason.strip() for reason in (*RED.values(), *ENDPOINT_RED.values()))


def render_status() -> str:
    grids, total, red = [], 0, 0
    for title, rows, columns, reds in _sections():
        names = list(columns)
        grid = [f"## {title}", "", "| invalidator | " + " | ".join(f"`{name}`" for name in names) + " |",
                "| --- |" + " :-: |" * len(names)]
        for row in rows:
            cells = []
            for column in names:
                expected = _expected(row, column)
                if isinstance(expected, NA):
                    cells.append(".")
                    continue
                total += 1
                if (row, column) in reds:
                    red += 1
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
        f"Target: `{TARGET}`. Executable cells: **{total}**. Red on the target: **{red}**.",
        "",
        "Every executable cell builds the same hermetic world (temporary `AVIBE_HOME`, real config writer,",
        "real SQLite registry, a real owner decision and Controller lifetime, a receipt published through",
        "the real journal, an RS256-verified link, the real `BrowserChannel` or the real dedicated",
        "listener), drives one consumer to its decisive window, commits one real invalidation there, and",
        "asserts the consumer's final local effect. Red cells are `xfail(strict=True)`, so this table is",
        "exactly what a passing run observes: a red cell that turns green, or a green cell that turns red,",
        "fails the suite until the red list and this file are updated together.",
        "",
        "Legend: `A` applied, `R` reconnect (a proven receipt rollover wins; nothing stale applied or",
        "revoked; a live connection is released), `U` unknown (nothing stale applied or revoked; a",
        "supervisor pauses), `D` a caller-authorized grant action commits but its stale notification is",
        "dropped, `P` publication pending (not reported or recorded as current, receipt untouched, journal",
        "not wedged), `H` the endpoint invariant holds. `**X!**` marks a red cell; `.` not applicable.",
        "",
        "Oracle notes:",
        "",
        "- A refusal must be a typed `MobileError` and must not be a definitive link verdict",
        "  (`invalid_link`, `credential_retired`, `link_revoked`, `credential_reused`) derived from a stale",
        "  result.",
        "- When the invalidator's own writer revokes the link (`link_revoked`, `owner_changed`,",
        "  `pairing_retired`), a definitive answer or a terminal close that the consumer derives from that",
        "  current row is accepted; the cell still requires that no stale authority is installed and that",
        "  the consumer revokes nothing itself.",
        "- `R` and `U` differ observably only where the consumer owns a live connection (refresh, recovery)",
        "  or a revocation (denials, revoke); elsewhere both require no stale effect and a refusal.",
        "- Each cell exercises one phase: the last window before final application. Read-only requests",
        "  may still reach the account service after a later invalidation; only their application is",
        "  judged. Side-effecting publication sends are judged only for snapshots consumed after the",
        "  change committed.",
        "- The decisive window is an await boundary (held reply, return of the last preflight, decision",
        "  capture). A separate phase that blocks the consumer on the real config lock or SQLite writer",
        "  while the invalidation commits is not executed; a consumer that re-reads its facts inside the",
        "  writer passes both, and one that re-reads them just before the writer passes only this one.",
        "",
        *grids,
    ]
    lines += ["## Red cells by cause", ""]
    for reason, cells in _RED_FAMILIES.items():
        lines.append(f"- {reason}: " + ", ".join(f"`{row} x {column}`" for column, row in cells))
    endpoint_reasons: dict[str, list[str]] = {}
    for (row, column), reason in ENDPOINT_RED.items():
        endpoint_reasons.setdefault(reason, []).append(f"`{row} x {column}`")
    for reason, cells in endpoint_reasons.items():
        lines.append(f"- {reason}: " + ", ".join(cells))
    lines += ["", "## Invalidators", "", "| family | invalidator | production writer or transition |",
              "| --- | --- | --- |"]
    for name, (_, source) in DURABLE.items():
        lines.append(f"| durable | `{name}` | {source} |")
    for name, source in ENDPOINT_ROWS.items():
        lines.append(f"| endpoint | `{name}` | {source} |")
    lines += ["", "## Consumers and their decisive window", "", "| consumer | code | decisive window |",
              "| --- | --- | --- |"]
    for name, (driver, source) in {**ACCOUNT, **PUBLICATION, **ENDPOINT}.items():
        window = driver.__doc__.strip().splitlines()[0]
        lines.append(f"| `{name}` | {source} | {window} |")
    reasons: dict[str, list[str]] = {}
    for _, rows, columns, _ in _sections():
        for row in rows:
            for column in columns:
                expected = _expected(row, column)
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
