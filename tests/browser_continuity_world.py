"""Hermetic world for the browser continuity matrix.

Everything is real except the two network peers: a temporary ``AVIBE_HOME``,
the production config writer, the SQLite registry, an owner decision with a
real Controller lifetime, an ordered receipt published through the real
journal, an RS256-verified browser link, and the Controller's
``BrowserChannel``. The account service and the owner probe are local fakes
whose replies can be held while the test commits an invalidation.
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import secrets
import time
from dataclasses import dataclass, field, replace
from types import SimpleNamespace
from uuid import uuid4

import jwt
from cryptography.hazmat.primitives.asymmetric import rsa, x25519

from core import device_channel_release
from core.browser_channel_contract import Click, HoldProof
from core.caller_context import CallerContext
from core.handlers import browser_account_channel, browser_channel, devices
from storage import device_channel_registry as registry
from storage.device_channel_registry import settings_writer
from storage.importer import ensure_sqlite_state
from storage.models import agent_sessions
from tests.browser_noise_peer import respond_in_fixture
from tests.browser_publication_account import Account
from tests.ui_server_test_helpers import _save_config
from vibe import browser_channel_custody as custody
from vibe import browser_channel_identity as identity
from vibe import browser_publication_recovery as publication_recovery
from vibe import remote_access

OWNER_SUBJECT = "owner"
LINKED_SUBJECT = "linked-account"
CONSENT_NONCE = base64.urlsafe_b64encode(bytes(range(32, 64))).rstrip(b"=").decode("ascii")
_SIGNER = rsa.generate_private_key(public_exponent=65537, key_size=2048)
_JWK = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(_SIGNER.public_key())) | {
    "kid": "current", "use": "sig", "alg": "RS256",
}


APPLIED, RECONNECT, UNKNOWN, DROPPED, PENDING = "applied", "reconnect", "unknown", "dropped", "pending"
FRESH, CURRENT = "fresh", "current"


@dataclass(frozen=True)
class NA:
    reason: str


class SetupError(RuntimeError):
    """The world never reached a consumer's starting state: a harness failure, never a red cell."""


def require(condition, message):
    if not condition:
        raise SetupError(message)


def encoded(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode("ascii")


@dataclass
class Peer:
    """A local account peer. ``hold`` runs inside the request, after the
    consumer sent it and before its reply leaves, exactly once."""

    hold: object = None
    deny: bool = False
    calls: list = field(default_factory=list)
    on: str | None = None  # Only hold a request with this method.
    fail: BaseException | None = None  # Raised once, after the hold, instead of replying.

    def take(self, method=None):
        if self.on is not None and method != self.on:
            return
        hook, self.hold = self.hold, None
        if hook is not None:
            hook()


@dataclass
class World:
    monkeypatch: object
    owner: object
    lifetime: object
    account: Account
    registration: identity.RegisteredBrowserIdentity
    authority: Peer
    observer: Peer
    publication: Peer
    sequence: int = 1
    credential: str = ""
    digest: str = ""
    service: browser_channel.BrowserChannel | None = None
    live_turns: set = field(default_factory=set)
    caller: CallerContext | None = None
    hold_id: str | None = None
    sent: list = field(default_factory=list)

    @property
    def decision(self):
        return device_channel_release.capture_browser_decision(generation=self.lifetime)

    def publish(self, **endpoints):
        self.sequence += 1
        return identity.register_browser_identity(
            generation=self.lifetime, publish_sequence=self.sequence, **endpoints,
        )

    def assertion(self, *, challenge=None, lifetime=60, issued=None):
        cloud = self.registration.config.remote_access.vibe_cloud
        now = int(time.time()) if issued is None else issued
        claims = {
            "v": 1, "iss": cloud.issuer, "aud": f"avibe-browser-link:{cloud.instance_id}",
            "sub": LINKED_SUBJECT, "instance_id": cloud.instance_id,
            "binding_id": self.registration.binding_id, "key_version": 1,
            "challenge": challenge or encoded(secrets.token_bytes(32)),
            "credential_digest": self.digest, "account_session_id": self.account_session_id,
            "jti": secrets.token_hex(8), "iat": now, "exp": now + lifetime,
        }
        token = jwt.encode(claims, _SIGNER, algorithm="RS256",
                           headers={"typ": "avibe-browser-link+jwt", "kid": "current"})
        return token, claims

    # --- Durable observations -------------------------------------------------

    def link_rows(self):
        with devices._preflight_read() as db:
            return [dict(row) for row in db.execute(registry.links.select()).mappings()]

    def usable_link(self):
        rows = [row for row in self.link_rows() if row["revoked_at"] is None and row["credential_hash"]]
        return rows[0] if len(rows) == 1 else None

    def receipt(self):
        return identity._read_key()["active"].get("receipt_id")

    def state(self) -> dict:
        """Every durable fact a consumer could apply a stale result to."""
        from storage import browser_handover
        from storage import browser_publication
        from storage.models import browser_handover_grants, browser_handover_successors

        with devices._preflight_read() as db:
            def rows(table, key):
                return sorted((dict(row) for row in db.execute(table.select()).mappings()), key=lambda r: r[key])

            state = {
                "links": rows(registry.links, "epoch"),
                "grants": rows(browser_handover_grants, "id"),
                "successors": sorted(map(tuple, db.execute(browser_handover_successors.select()).all())),
                "requests": rows(browser_handover.requests, "id"),
            }
        state["key"] = identity._read_key()
        state["journal"] = browser_publication._read(pending=True)
        return state

    def operation_decision(self):
        decision = device_channel_release.capture_browser_decision(generation=self.lifetime)
        return {"decision": decision, "scope": decision.scope}


@dataclass(frozen=True)
class Template:
    """One prepared home: paired config, migrated SQLite, owner decision,
    Controller lifetime and first ordered receipt. Cloned per test."""

    home: object
    lifetime: object
    decision_id: str
    account_row: dict | None


def prepare(home, *, published=True) -> Template:
    """Build the expensive part once. Runs under its own patch context.

    ``published=False`` stops before the first publication: no receipt, no
    account registration and no acknowledgement in the journal."""
    import pytest
    from vibe import browser_channel_setting as setting

    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("AVIBE_HOME", str(home))
        config = _save_config(home, paired=True, instance_kind="organization")
        cloud = config.remote_access.vibe_cloud
        cloud.backend_url = cloud.issuer = "https://backend.test"
        cloud.jwks_uri = "https://backend.test/oauth/jwks.json"
        cloud.public_url = "https://instance.test"
        config.save()
        ensure_sqlite_state()
        _patch_peers_free(patch)
        # A real owner decision and Controller lifetime, never the forced fixture.
        owner = SimpleNamespace(can_change_owner_machine_settings=True, is_remote=False)
        patch.setattr(setting, "release_ready", lambda: True)
        patch.setattr(device_channel_release, "_browser_account_generation", None)
        setting.save_choice(True, owner)
        device_channel_release.configure_browser_channel_at_startup()
        decision_id = device_channel_release._browser_account_generation
        lifetime = device_channel_release.start_browser_controller()
        require(device_channel_release.controller_number(lifetime) is not None, "no Controller lifetime")
        account = Account()
        patch.setattr(publication_recovery, "request", account.request)
        if published:
            identity.register_browser_identity(generation=lifetime, publish_sequence=1)
        return Template(home, lifetime, decision_id, account.row)


def _patch_peers_free(patch):
    _synthetic_custody(patch)
    patch.setattr(jwt.PyJWKClient, "fetch_data", lambda client: {"keys": [_JWK]})
    patch.setattr(remote_access, "_report_runtime_status_async", lambda *args, **kwargs: None)
    patch.setattr(device_channel_release, "SHIPS_BROWSER_ACCOUNT_CHANNEL", False)


def build(monkeypatch, tmp_path, template: Template) -> World:
    import copy
    import shutil
    from vibe import browser_channel_setting as setting

    home = tmp_path / "home"
    shutil.copytree(template.home, home, symlinks=True)
    monkeypatch.setenv("AVIBE_HOME", str(home))
    _patch_peers_free(monkeypatch)
    monkeypatch.setattr(setting, "release_ready", lambda: True)
    monkeypatch.setattr(device_channel_release, "_browser_account_generation", template.decision_id)
    owner = SimpleNamespace(can_change_owner_machine_settings=True, is_remote=False)
    lifetime = template.lifetime
    account = Account()
    account.row = copy.deepcopy(template.account_row)
    publication, authority, observer = Peer(), Peer(), Peer()

    def publication_request(config, method, payload=None):
        publication.calls.append(method)
        publication.take(method)
        if publication.fail is not None and publication.on in (None, method):
            failure, publication.fail = publication.fail, None
            raise failure
        return account.request(config, method, payload)

    monkeypatch.setattr(publication_recovery, "request", publication_request)
    registration = identity.load_registered_browser_identity() if template.account_row is not None else None
    world = World(monkeypatch, owner, lifetime, account, registration, authority, observer, publication)
    world.account_session_id = str(uuid4())
    world.credential = encoded(secrets.token_bytes(32))
    world.digest = identity.credential_digest(world.credential)

    def authorization(config, method, suffix, body, *, timeout):
        require((method, suffix) == ("POST", "browser-link/authorization"), f"unexpected request {method} {suffix}")
        authority.calls.append(dict(body))
        authority.take()
        if authority.deny:
            raise remote_access.BackendRequestError(403, {"error": "access_denied"})
        current = config.remote_access.vibe_cloud
        return {
            **body, "instance_kind": current.instance_kind, "vibe_instance_id": current.instance_id,
            "email": "linked@example.test", "vibe_instance_role": "member",
            "vibe_instance_access_source": "organization_group", "vibe_authorization_revision": 4,
            "vibe_organization_id": "fixture-org", "vibe_organization_member_id": "fixture-member",
            "vibe_organization_role": "member", "vibe_group_ids": ["fixture-group"],
        }

    def live_owner(config):
        observer.calls.append(True)
        observer.take()
        return {"id": config.remote_access.vibe_cloud.instance_id, "owner_subject": OWNER_SUBJECT}

    monkeypatch.setattr(remote_access, "_device_json_request", authorization)
    monkeypatch.setattr(devices, "live_owner", live_owner)
    return world


def _synthetic_custody(monkeypatch):
    stored = {}

    def provision(_, epoch):
        private = x25519.X25519PrivateKey.generate()
        public = encoded(private.public_key().public_bytes_raw())
        capsule = encoded(os.urandom(60))
        stored[capsule] = (epoch, public, private)
        return custody.BrowserStaticKey(public, capsule)

    def respond(_, epoch, key, packet):
        stored_epoch, public, private = stored[key.sealed_key]
        require((epoch, key.public_key) == (stored_epoch, public), "custody key mismatch")
        return custody.BrowserHandshake(*respond_in_fixture(private, packet))

    monkeypatch.setattr(custody, "provision", provision)
    monkeypatch.setattr(custody, "respond", respond)


# --- Steps that put the world into a consumer's starting state ----------------

def install(world: World) -> None:
    token, claims = world.assertion()
    browser_account_channel.install_browser_link(
        world.registration, token, claims["challenge"], world.digest, decision=world.decision,
    )


def admission(world: World) -> browser_channel.Admission:
    """Exactly what the account-ticket IPC builds after authentication."""
    checked_at = time.monotonic()
    result = browser_account_channel.authenticate_browser_link(
        world.registration, world.digest, decision=world.decision,
    )
    registration = world.registration
    return replace(result.admission, account=browser_channel.AccountGrant(
        registration.binding_id, registration.key_version, registration.receipt_id,
        result.account_session_id, result.authority, checked_at, registration.key_fingerprint,
    ))


def channel(world: World) -> browser_channel.BrowserChannel:
    service = browser_channel.BrowserChannel(lambda *pair: pair in world.live_turns, generation=world.lifetime)
    original = service._send

    def send(connection, frame):
        world.sent.append(frame)
        original(connection, frame)

    service._send = send
    world.service = service
    return service


async def connect(world: World):
    service = world.service or channel(world)
    granted = await asyncio.to_thread(admission, world)
    ticket = await service.issue_admission_ticket(granted)
    return await service.attach(ticket)


def caller(world: World, session_id="ses_continuity", turn_id="turn-continuity") -> CallerContext:
    cloud = world.registration.config.remote_access.vibe_cloud
    context = CallerContext(
        session_id, turn_id=turn_id, run_id="run-continuity", is_remote=True,
        resource_user_context={"sub": LINKED_SUBJECT, "vibe_instance_id": cloud.instance_id},
    )
    with settings_writer() as db:
        db.execute(agent_sessions.insert().values(
            id=session_id, scope_id=None, agent_backend="fixture", agent_variant="default",
            session_anchor=session_id, native_session_id=session_id, title="Private",
            status="active", metadata_json="{}", created_at="2026-01-01T00:00:00Z",
            updated_at="2026-01-01T00:00:00Z",
        ))
    world.live_turns.add((session_id, turn_id))
    world.caller = context
    return context


async def offer(world: World, connection):
    caller_context = world.caller or caller(world)
    created = await world.service.create(caller_context, connection.admission.link.device_id)
    with devices._preflight_read() as db:
        from storage import browser_handover

        request = browser_handover.read(db, created["request_id"])
    return created["request_id"], request["target"]


async def hold(world: World, connection) -> str:
    """Accept a handover and attach it to the live owner Turn."""
    request_id, target = await offer(world, connection)
    result = await world.service.click(connection.id, Click(request_id, target, "accept", CONSENT_NONCE))
    require(result["code"] == "accepted", f"handover not accepted: {result}")
    hold_id = result["hold_id"]
    proof = HoldProof(hold_id, None, _consent_digest())
    await world.service.recover_hold(connection.id, proof)
    require(connection.recovered_hold_id == hold_id, f"hold not recovered: {world.sent}")
    marker = next(frame for frame in reversed(world.sent) if isinstance(frame, browser_channel.CustodyProjection)
                  and frame.get("hold_id") == hold_id)
    # Attachment exists only once the stream releases it.
    released = await world.service.custody_frame(connection, marker, stream_available=True)
    require(released is not None and released.get("code") == "attached", f"attachment not released: {released}")
    world.hold_id = hold_id
    return hold_id


def proof(hold_id: str) -> HoldProof:
    return HoldProof(hold_id, None, _consent_digest())


def _consent_digest():
    from core.browser_channel_contract import consent_digest

    return consent_digest(CONSENT_NONCE)


def accept_reply(caller_context: CallerContext, turn_id: str) -> str:
    """Accept one user reply into a new active Turn, as the delivery pipeline does."""
    from storage import message_deliveries

    identity_context = caller_context.resource_user_context
    with settings_writer() as db:
        reply = message_deliveries.enqueue_queued(
            db, scope_id=None, session_id=caller_context.session_id, text="Please continue",
            author_id=f"remote:{identity_context['sub']}", source="user",
            metadata={"resource_user_context": identity_context},
        )
        message_deliveries.insert_turn(
            db, turn_id=turn_id, session_id=caller_context.session_id, initial_delivery_id=reply["id"],
            state="active", backend="fixture",
        )
        attempt_id = message_deliveries.new_attempt_id()
        message_deliveries.cas_delivery(
            db, reply["id"], expected_version=reply["version"], expected_states=("queued",),
            values={"state": "pending_steer", "current_target_turn_id": turn_id,
                    "current_attempt_id": attempt_id, "current_attempt_kind": "steer"},
        )
        accepted = message_deliveries.materialize_acceptance(
            db, delivery_id=reply["id"], expected_attempt_id=attempt_id, turn_id=turn_id,
            evidence={"kind": "fixture"},
        )
        require(accepted["state"] == "accepted", f"reply not accepted: {accepted}")
        return accepted["id"]


def age_link(world: World) -> int:
    """Move last_seen back so a later touch is observable within one second."""
    seen = int(time.time()) - 10
    with settings_writer() as db:
        db.execute(registry.links.update().values(last_seen=seen))
    return seen

