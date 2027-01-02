"""Contract of the direct-path rendezvous (docs/plans/remote-direct-rendezvous.md)."""

from __future__ import annotations

import pytest

from tests.ui_server_test_helpers import _save_config, csrf_headers, remote_session_cookie
from vibe import direct_rendezvous, remote_access
from vibe.authorization import http_authorization_policy
from vibe.direct_rendezvous import (
    DIRECT_ALPN,
    RENDEZVOUS_TTL_SECONDS,
    DirectEndpoint,
    DirectRendezvous,
    classify_address,
)
from vibe.ui_server import app

ORIGIN = "https://alex.avibe.bot"
REMOTE_PEER = {"REMOTE_ADDR": "203.0.113.10"}
INSTANCE_ENDPOINT = "a" * 64
CLIENT_ENDPOINT = "c" * 64
NOW = 1_800_000_000
PATH = "/api/direct/rendezvous"


class _Clock:
    def __init__(self) -> None:
        self.now = float(NOW)

    def __call__(self) -> float:
        return self.now


def _offer(rendezvous: DirectRendezvous, client: str = CLIENT_ENDPOINT, subject: str = "sub-1") -> dict:
    return rendezvous.offer(
        instance_id="inst_123",
        hostname="alex.avibe.bot",
        subject=subject,
        client_endpoint_id=client,
    )


# --- which addresses a client may be told about -------------------------------


@pytest.mark.parametrize(
    ("address", "expected"),
    [
        ("192.168.1.20:51234", {"kind": "lan", "address": "192.168.1.20:51234"}),
        ("10.0.0.5:1", {"kind": "lan", "address": "10.0.0.5:1"}),
        ("172.31.255.1:65535", {"kind": "lan", "address": "172.31.255.1:65535"}),
        ("[fd12:3456:789a::1]:51234", {"kind": "lan", "address": "[fd12:3456:789a::1]:51234"}),
        ("[240E:B86:551:7700:0:0:0:1]:51234", {"kind": "ipv6", "address": "[240e:b86:551:7700::1]:51234"}),
        # Withheld: no path in this phase can reach them, or they name this machine.
        ("127.0.0.1:51234", None),
        ("[::1]:51234", None),
        ("0.0.0.0:51234", None),
        ("[::]:51234", None),
        ("169.254.10.1:51234", None),
        ("[fe80::1]:51234", None),
        ("[fe80::1%en0]:51234", None),
        ("100.64.0.1:51234", None),
        ("203.0.113.9:51234", None),
        ("8.8.8.8:51234", None),
        ("172.32.0.1:51234", None),
        ("224.0.0.251:5353", None),
        ("[ff02::fb]:5353", None),
        ("[2001:db8::1]:51234", None),
        ("[::ffff:192.168.1.20]:51234", None),
        # Not a socket address.
        ("192.168.1.20", None),
        ("192.168.1.20:0", None),
        ("192.168.1.20:65536", None),
        ("fd12::1:51234", None),
        ("printer.local:51234", None),
        ("", None),
    ],
)
def test_only_lan_and_global_ipv6_socket_addresses_are_candidates(address, expected):
    assert classify_address(address) == expected


# --- the published endpoint and its generations -------------------------------


def test_public_trial_requires_owner_even_with_direct_addresses_and_fences_old_offers():
    rendezvous = DirectRendezvous(_Clock())
    ips = ("192.168.1.20:51234",)
    a = "https://aps1-1.relay.n0.iroh.link./"
    b = "https://use1-1.relay.n0.iroh.link./"
    rendezvous.publish(DirectEndpoint(INSTANCE_ENDPOINT, ips))
    before = _offer(rendezvous)
    def owner_offer():
        return rendezvous.offer(instance_id="inst_123", hostname="alex.avibe.bot", subject="owner",
                                client_endpoint_id=CLIENT_ENDPOINT, is_owner=True)
    revisions = [before["generation"]]
    for url in (None, a, b, None):
        rendezvous.publish(DirectEndpoint(INSTANCE_ENDPOINT, ips, url, "public-trial-v1"))
        assert _offer(rendezvous, client="d" * 64)["status"] == "unavailable"
        assert not rendezvous.is_admitted("d" * 64)
        offer = owner_offer()
        assert offer["endpoint"]["relay"] == ({"policy": "public-trial-v1", "url": url} if url else None)
        revisions.append(offer["generation"])
    assert len(set(revisions)) == len(revisions)
    rendezvous.publish(DirectEndpoint(INSTANCE_ENDPOINT, (), a, "public-trial-v1"))
    assert owner_offer()["endpoint"]["addresses"] == []
    rendezvous.publish(DirectEndpoint(INSTANCE_ENDPOINT, (), None, "public-trial-v1"))
    assert owner_offer()["status"] == "unavailable"


@pytest.mark.parametrize("flap", ["relay", "addresses"])
def test_generation_ignores_unoffered_observations_between_lease_renewals(flap):
    clock = _Clock()
    rv = DirectRendezvous(clock)
    lan, ipv6 = "192.168.1.20:51234", "[2606:4700::1]:51234"
    relay = "https://aps1-1.relay.n0.iroh.link./"
    endpoint = DirectEndpoint(INSTANCE_ENDPOINT, (lan, ipv6), relay, "public-trial-v1")
    owner = dict(
        instance_id="inst_123", hostname="alex.avibe.bot", subject="owner",
        client_endpoint_id=CLIENT_ENDPOINT, is_owner=True,
    )
    rv.publish(endpoint)
    first = rv.offer(**owner)

    # The sidecar reports the connected URL (or null) and IP snapshots, not probe timings.
    clock.now += 20
    if flap == "relay":
        rv.publish(DirectEndpoint(INSTANCE_ENDPOINT, (lan, ipv6), None, "public-trial-v1"))
        assert not rv.relay_connected()
    else:
        rv.publish(DirectEndpoint(INSTANCE_ENDPOINT, (lan,), relay, "public-trial-v1"))
    assert _offer(rv, client="d" * 64)["reason"] == "owner_required"
    clock.now += 26
    rv.publish(endpoint)
    clock.now = NOW + 240
    renewed = rv.offer(**owner)
    assert renewed["endpoint"] == first["endpoint"]
    assert renewed["expires_at"] == first["expires_at"] + 240
    assert renewed["generation"] == first["generation"]


@pytest.mark.parametrize(
    "intermediate",
    [
        None,
        DirectEndpoint("b" * 64, ("10.0.0.5:1",)),
        DirectEndpoint(INSTANCE_ENDPOINT, ("10.0.0.5:1",), relay_policy="public-trial-v1"),
    ],
    ids=["withdrawal", "rekey", "policy"],
)
def test_withdrawal_rekey_and_policy_switch_fence_admissions_even_between_offers(intermediate):
    rv = DirectRendezvous(_Clock())
    endpoint = DirectEndpoint(INSTANCE_ENDPOINT, ("10.0.0.5:1",))
    rv.publish(endpoint)
    first = _offer(rv)
    assert rv.is_admitted(CLIENT_ENDPOINT)
    rv.publish(intermediate)
    assert not rv.is_admitted(CLIENT_ENDPOINT)
    rv.publish(endpoint)
    assert _offer(rv)["generation"] != first["generation"]


def test_offer_and_renewal_logs_only_offer_counts_and_safe_reason(caplog):
    caplog.set_level("INFO", logger="vibe.direct_rendezvous")
    rv = DirectRendezvous()
    relay = next(iter(direct_rendezvous.PUBLIC_TRIAL_RELAYS))
    rv.publish(DirectEndpoint(INSTANCE_ENDPOINT, ("192.168.1.8:3210", "[2606:4700::1]:1234"), relay, "public-trial-v1"))
    args = dict(instance_id="private-instance", hostname="private.example", subject="private-subject", client_endpoint_id=CLIENT_ENDPOINT)
    result = rv.offer(**args, is_owner=True)
    rv.offer(**args, is_owner=True)
    rv.offer(**args, is_owner=False)
    rv.publish(None, reason=CLIENT_ENDPOINT)
    rv.offer(**args)
    lines = [r.getMessage() for r in caplog.records if r.name == "vibe.direct_rendezvous"]
    prefix = f"direct rendezvous generation={result['generation']} "
    assert lines[:2] == [prefix + "public_trial_v1=yes lan=1 ipv6=1 outcome=offered reason=none suppressed=0",
                         prefix + "public_trial_v1=no lan=0 ipv6=0 outcome=refused reason=owner_required suppressed=1"]
    assert len(lines) == 3 and lines[-1].endswith("outcome=refused reason=unavailable suppressed=0")
    for private in (*args.values(), INSTANCE_ENDPOINT, relay, "192.168", "2606:4700"):
        assert private not in "\n".join(lines)


@pytest.mark.parametrize("reason", ["transport_installing", "transport_install_failed"])
def test_install_refusal_log_preserves_fixed_reason(reason, caplog):
    caplog.set_level("INFO", logger="vibe.direct_rendezvous")
    rv = DirectRendezvous()
    rv.publish(None, reason=reason)
    _offer(rv)
    assert caplog.messages[-1].endswith(f"outcome=refused reason={reason} suppressed=0")


def test_repeat_log_window_is_per_caller_and_keeps_permission_codes(monkeypatch, caplog):
    caplog.set_level("INFO", logger="vibe.direct_rendezvous")
    now = [100.0]
    monkeypatch.setattr(direct_rendezvous.time, "monotonic", lambda: now[0])
    rv = DirectRendezvous()
    rv.publish(None, reason="permission_required")
    _offer(rv)
    for i in range(4):
        now[0] += 14
        _offer(rv, client=f"{i:064x}")
    _offer(rv, subject="another-caller")
    now[0] += 4
    _offer(rv)
    rv.publish(None, reason="permission_denied")
    _offer(rv)
    assert [r.getMessage().split("reason=")[1] for r in caplog.records if r.name == "vibe.direct_rendezvous"] == [
        "permission_required suppressed=0", "permission_required suppressed=0",
        "permission_required suppressed=4", "permission_denied suppressed=0",
    ]


def test_offer_describes_the_endpoint_and_admits_the_client():
    clock = _Clock()
    rendezvous = DirectRendezvous(clock)
    rendezvous.publish(
        DirectEndpoint(
            INSTANCE_ENDPOINT,
            ("192.168.1.20:51234", "127.0.0.1:51234", "[240e:b86:551:7700::1]:51234", "192.168.1.20:51234"),
        )
    )

    offer = _offer(rendezvous)

    generation = offer.pop("generation")
    assert generation.endswith(":1")
    assert offer == {
        "version": 1,
        "status": "ready",
        "instance_id": "inst_123",
        "hostname": "alex.avibe.bot",
        "issued_at": NOW,
        "expires_at": NOW + RENDEZVOUS_TTL_SECONDS,
        "alpn": DIRECT_ALPN,
        "endpoint": {
            "id": INSTANCE_ENDPOINT,
            "addresses": [
                {"kind": "lan", "address": "192.168.1.20:51234"},
                {"kind": "ipv6", "address": "[240e:b86:551:7700::1]:51234"},
            ],
            "relay": None,
        },
        "client": {"endpoint_id": CLIENT_ENDPOINT, "admitted_until": NOW + RENDEZVOUS_TTL_SECONDS},
    }
    assert rendezvous.is_admitted(CLIENT_ENDPOINT)
    assert not rendezvous.is_admitted("d" * 64)


def test_admission_listener_notifies_before_offer_return_and_on_extension():
    """The notice hook runs before the route can return and repeats on refresh."""
    rendezvous = DirectRendezvous(_Clock())
    rendezvous.publish(DirectEndpoint(INSTANCE_ENDPOINT, ("192.168.1.20:51234",)))
    events: list[tuple[str, int]] = []
    order: list[str] = []
    rendezvous.set_admission_listener(lambda endpoint_id, ttl, _epoch: (events.append((endpoint_id, ttl)), order.append("notice")))

    _offer(rendezvous)
    order.append("answer")
    _offer(rendezvous)
    order.append("answer")

    assert events == [(CLIENT_ENDPOINT, RENDEZVOUS_TTL_SECONDS)] * 2
    assert order == ["notice", "answer", "notice", "answer"]


def test_admission_listener_reports_early_drops_and_no_listener_is_optional():
    """Evictions send zero, while a rendezvous without a listener remains unchanged."""
    rendezvous = DirectRendezvous(_Clock())
    rendezvous.publish(DirectEndpoint(INSTANCE_ENDPOINT, ("192.168.1.20:51234",)))
    events: list[tuple[str, int]] = []
    rendezvous.set_admission_listener(lambda endpoint_id, ttl, _epoch: events.append((endpoint_id, ttl)))
    clients = [f"{index:064x}" for index in range(9)]
    for client in clients:
        _offer(rendezvous, client=client, subject="same-subject")

    assert events[-2:] == [(clients[0], 0), (clients[-1], RENDEZVOUS_TTL_SECONDS)]
    rendezvous.set_admission_listener(None)
    no_listener = DirectRendezvous(_Clock())
    no_listener.publish(DirectEndpoint(INSTANCE_ENDPOINT, ("192.168.1.20:51234",)))
    assert _offer(no_listener)["status"] == "ready"
    assert no_listener.is_admitted(CLIENT_ENDPOINT)


def test_generation_changes_exactly_when_the_endpoint_or_its_addresses_change():
    rendezvous = DirectRendezvous(_Clock())
    lan, other_lan = "192.168.1.20:51234", "10.0.0.5:51234"
    addresses = (lan, "[240e:b86:551:7700::1]:51234", other_lan)
    rendezvous.publish(DirectEndpoint(INSTANCE_ENDPOINT, addresses))
    first = _offer(rendezvous)["generation"]

    # The same set in another order, with a withheld address and a repeat.
    rendezvous.publish(DirectEndpoint(INSTANCE_ENDPOINT, (*reversed(addresses), "127.0.0.1:1", addresses[0])))
    unchanged = _offer(rendezvous)["generation"]
    rendezvous.publish(DirectEndpoint(INSTANCE_ENDPOINT, (lan, "[240e:b86:551:7700::2]:51234", other_lan)))
    moved = _offer(rendezvous)["generation"]
    rendezvous.publish(DirectEndpoint(INSTANCE_ENDPOINT, addresses))
    restored = _offer(rendezvous)["generation"]
    still_admitted = rendezvous.is_admitted(CLIENT_ENDPOINT)
    rendezvous.publish(DirectEndpoint("b" * 64, addresses))
    admitted_after_new_key = rendezvous.is_admitted(CLIENT_ENDPOINT)
    rekeyed = _offer(rendezvous)["generation"]

    assert unchanged == first
    assert len({first, moved, restored, rekeyed}) == 4
    assert still_admitted
    assert not admitted_after_new_key
    # Another process never repeats this one's generations.
    assert DirectRendezvous(_Clock())._boot != rendezvous._boot


@pytest.mark.parametrize(
    ("publish", "reason"),
    [
        (None, "not_running"),
        (lambda r: r.publish(None, reason="no_certificate"), "no_certificate"),
        (lambda r: r.publish(DirectEndpoint(INSTANCE_ENDPOINT, ("127.0.0.1:51234",))), "no_reachable_address"),
    ],
)
def test_without_a_dialable_endpoint_the_client_is_told_to_stay_on_the_tunnel(publish, reason):
    rendezvous = DirectRendezvous(_Clock())
    if publish is not None:
        publish(rendezvous)

    offer = _offer(rendezvous)

    assert offer == {
        "version": 1,
        "status": "unavailable",
        "reason": reason,
        "instance_id": "inst_123",
        "hostname": "alex.avibe.bot",
        "retry_after_seconds": 60,
    }
    assert not rendezvous.is_admitted(CLIENT_ENDPOINT)


def test_admission_expires_and_is_bounded_per_subject():
    clock = _Clock()
    rendezvous = DirectRendezvous(clock)
    rendezvous.publish(DirectEndpoint(INSTANCE_ENDPOINT, ("192.168.1.20:51234",)))
    clients = [f"{index:064x}" for index in range(10)]

    for client in clients:
        _offer(rendezvous, client=client, subject="noisy")
    _offer(rendezvous, client=CLIENT_ENDPOINT, subject="quiet")

    assert [rendezvous.is_admitted(client) for client in clients] == [False, False] + [True] * 8
    assert rendezvous.is_admitted(CLIENT_ENDPOINT)
    clock.now += RENDEZVOUS_TTL_SECONDS
    assert not rendezvous.is_admitted(CLIENT_ENDPOINT)


def test_moving_the_retirement_keeps_the_endpoint_and_its_admissions(monkeypatch):
    """While avibe.bot is silent the lifecycle lifts the key's daily limit (remote-direct-lifecycle.md)."""
    elapsed = [100.0]
    monkeypatch.setattr(direct_rendezvous, "suspend_elapsed", lambda: elapsed[0])
    rendezvous = DirectRendezvous(clock=_Clock())
    publisher = rendezvous.claim_publisher()
    rendezvous.publish(DirectEndpoint(INSTANCE_ENDPOINT, ("192.168.1.20:51234",)), retire_at=160.0, publisher=publisher)
    first = _offer(rendezvous)
    assert first["status"] == "ready" and rendezvous.is_admitted(CLIENT_ENDPOINT)
    elapsed[0] = 161.0
    assert not rendezvous.is_admitted(CLIENT_ENDPOINT) and _offer(rendezvous)["status"] == "unavailable"
    rendezvous.set_retirement(None, publisher=object())  # not this lifecycle's endpoint
    assert not rendezvous.is_admitted(CLIENT_ENDPOINT)
    rendezvous.set_retirement(None, publisher=publisher)
    again = _offer(rendezvous)
    assert rendezvous.is_admitted(CLIENT_ENDPOINT)
    assert again["status"] == "ready" and again["generation"] == first["generation"]
    assert again["endpoint"] == first["endpoint"]
    rendezvous.set_retirement(160.0, publisher=publisher)
    assert not rendezvous.is_admitted(CLIENT_ENDPOINT)
    # Nothing is published: there is nothing to move.
    rendezvous.publish(None, publisher=publisher)
    rendezvous.set_retirement(None, publisher=publisher)
    assert _offer(rendezvous)["status"] == "unavailable"


def test_publish_refuses_anything_but_a_public_endpoint_id():
    rendezvous = DirectRendezvous(_Clock())

    for endpoint_id in ("", "A" * 64, "a" * 63, "g" * 64, "a" * 65):
        with pytest.raises(ValueError):
            rendezvous.publish(DirectEndpoint(endpoint_id, ("192.168.1.20:51234",)))


# --- the route ---------------------------------------------------------------


@pytest.fixture
def instance(monkeypatch, tmp_path):
    monkeypatch.setenv("AVIBE_HOME", str(tmp_path))
    config = _save_config(tmp_path)
    rendezvous = DirectRendezvous(_Clock())
    monkeypatch.setattr(direct_rendezvous, "rendezvous", rendezvous)
    return config, rendezvous


def _signed_in(config, role: str = "viewer", subject: str = "sub-viewer"):
    client = app.test_client()
    cookie = remote_session_cookie(config, "viewer@example.com", subject, role=role, access_source="email")
    client.set_cookie(remote_access.SESSION_COOKIE_NAME, cookie, domain="alex.avibe.bot")
    return client


def _post(client, body, *, origin: str = ORIGIN, headers: dict | None = None):
    return client.post(
        PATH,
        base_url=origin,
        environ_base=REMOTE_PEER,
        headers=csrf_headers(client, origin) if headers is None else headers,
        json=body,
    )


def _body(client_endpoint_id: str = CLIENT_ENDPOINT, version: int = 1) -> dict:
    return {"version": version, "client_endpoint_id": client_endpoint_id}


def test_any_signed_in_remote_role_may_ask():
    assert http_authorization_policy("POST", PATH).minimum_role == "viewer"


@pytest.mark.parametrize("role", ["viewer", "editor"])
def test_trial_rendezvous_withholds_peer_admission_and_relay_from_nonowners(instance, role):
    config, rendezvous = instance
    rendezvous.publish(DirectEndpoint(INSTANCE_ENDPOINT, (), "https://aps1-1.relay.n0.iroh.link./", "public-trial-v1"))
    payload = _post(_signed_in(config, role=role), _body()).get_json()
    assert payload["status"] == "unavailable" and "endpoint" not in payload
    assert not rendezvous.is_admitted(CLIENT_ENDPOINT)


def test_trial_consent_only_changes_from_host_shell(instance):
    from vibe import api, cli
    from vibe.authorization import AuthorizationContext, invocation_authority
    from config.v2_config import V2Config

    from vibe import connection_settings as cs

    config = V2Config.load()
    config.remote_access.vibe_cloud.instance_secret = 'test-pairing-credential'
    config.save()
    assert not cs.relay_enrolled(config)
    parser = cli.build_parser()
    def args(state):
        return parser.parse_args(["remote", "direct", "relay", "public-trial", state])

    assert not V2Config.load().remote_access.vibe_cloud.public_relay_trial
    with pytest.raises(ValueError, match="instance host shell"):
        api.save_config({"remote_access": {"vibe_cloud": {"public_relay_trial": True}}})
    with invocation_authority(AuthorizationContext(is_remote=True, instance_role="owner")):
        assert cli.cmd_remote_direct(args("on")) == 1
    assert not V2Config.load().remote_access.vibe_cloud.public_relay_trial
    assert cli.cmd_remote_direct(args("on")) == 0
    assert V2Config.load().remote_access.vibe_cloud.public_relay_trial
    with pytest.raises(ValueError, match="instance host shell"):
        api.save_config({"remote_access": {"vibe_cloud": {"public_relay_trial": False}}})
    assert cli.cmd_remote_direct(args("off")) == 0
    assert not V2Config.load().remote_access.vibe_cloud.public_relay_trial
    assert cs.relay_enrolled(V2Config.load())


def test_path_kind_comes_from_registered_sign_in_not_rendezvous_ua(instance, monkeypatch):
    from storage import device_registry
    from sqlalchemy.exc import OperationalError

    config, rv = instance
    rv.publish(DirectEndpoint(INSTANCE_ENDPOINT, ("192.168.1.20:51234",)))
    epochs = []
    rv.set_admission_listener(lambda peer, ttl, epoch: epochs.append(epoch))
    for i, (ua, expected) in enumerate((("AvibeDesktop/3.2.9-rc.3", "desktop"),
                                         ("AvibeiOS/56.1", "ios"), ("Safari/1", "browser"), ("", "unknown"))):
        peer = f"{i:064x}"
        cookie = remote_access.make_session_cookie(config, "viewer@example.com", "sub-viewer", session_claims={
            "vibe_instance_id": config.remote_access.vibe_cloud.instance_id, "vibe_instance_role": "viewer",
            "vibe_instance_access_source": "email",
        }, device_headers={"User-Agent": ua})
        client = app.test_client()
        client.set_cookie(remote_access.SESSION_COOKIE_NAME, cookie, domain="alex.avibe.bot")
        response = _post(client, _body(peer), headers={**csrf_headers(client, ORIGIN), "User-Agent": "Chrome/1"})
        assert response.get_json()["status"] == "ready"
        assert rv.observe_path(peer, epochs[-1], 1, "open", None) == expected
        assert rv.observe_path(peer, 0, 1, "close", None) == "unknown"
    def unavailable(*args):
        raise OperationalError(None, None, OSError())
    monkeypatch.setattr(device_registry, "session_kind", unavailable)
    assert _post(client, _body(peer)).get_json()["status"] == "ready"
    assert rv.observe_path(peer, epochs[-1], 1, "close", None) == "unknown"


def test_signed_in_viewer_gets_the_endpoint_and_is_admitted(instance):
    config, rendezvous = instance
    rendezvous.publish(DirectEndpoint(INSTANCE_ENDPOINT, ("192.168.1.20:51234",)))

    response = _post(_signed_in(config), _body())

    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "no-store"
    payload = response.get_json()
    assert payload["status"] == "ready"
    assert payload["instance_id"] == config.remote_access.vibe_cloud.instance_id
    assert payload["hostname"] == "alex.avibe.bot"
    assert payload["endpoint"] == {
        "id": INSTANCE_ENDPOINT,
        "addresses": [{"kind": "lan", "address": "192.168.1.20:51234"}],
        "relay": None,
    }
    (grant,) = rendezvous._admissions.values()
    assert rendezvous.is_admitted(CLIENT_ENDPOINT)
    assert (grant.subject, grant.until) == ("sub-viewer", NOW + RENDEZVOUS_TTL_SECONDS)


@pytest.mark.parametrize("steps", [("bind", "waiting", "ownership", "deadline", "foreign"), ("socket",),
                                   # A duration, never negative: after two other entries its codes here are 0 and 1.
                                   ("bind", "bind", "late", "late")])
def test_listener_faults_log_only_the_three_fields_without_changing_the_offer(instance, caplog, steps):
    config, rv = instance
    rv.publish(DirectEndpoint(INSTANCE_ENDPOINT, ("192.168.1.20:51234",)))
    client = _signed_in(config)
    caplog.set_level("INFO", logger="vibe.direct_rendezvous")
    baseline = _post(client, _body()).get_json()
    assert baseline["status"] == "ready" and "listener_faults" not in baseline
    assert not any("listener_fault" in line for line in caplog.messages)
    caplog.clear()
    faults = [{"step": step, "code": i - 2, "background_seconds": i} for i, step in enumerate(steps)]
    response = _post(client, {**_body(), "listener_faults": faults})
    assert response.status_code == 200 and response.get_json() == baseline
    assert [(r.levelname, r.getMessage()) for r in caplog.records if r.name == "vibe.direct_rendezvous"] == [
        ("INFO", f"direct rendezvous listener_fault step={step} code={i - 2} background_seconds={i}")
        for i, step in enumerate(steps)
    ]


def test_invalid_listener_fault_batches_are_ignored_in_full(instance, caplog):
    config, rv = instance
    rv.publish(DirectEndpoint(INSTANCE_ENDPOINT, ("192.168.1.20:51234",)))
    client = _signed_in(config)
    baseline = _post(client, _body()).get_json()
    assert baseline["status"] == "ready"
    caplog.set_level("INFO", logger="vibe.direct_rendezvous")
    good = {"step": "bind", "code": -1, "background_seconds": 0}
    for faults in (None, [], good, [good] * 6, [good, None], [good, {"step": "bind"}],
                   [good, {**good, "extra": "private"}], [good, {**good, "step": "unknown"}],
                   [good, {**good, "step": []}], [good, {**good, "code": False}],
                   [good, {**good, "code": 1.5}], [good, {**good, "background_seconds": True}],
                   [good, {**good, "code": -(2**31) - 1}], [good, {**good, "code": 2**31}],
                   [good, {**good, "background_seconds": 2**31}],
                   [good, {**good, "background_seconds": "1"}], [good, {**good, "background_seconds": -1}],
                   # A late first bind carries how long it took: not a negative number.
                   [good, {**good, "step": "late", "code": -1}]):
        response = _post(client, {**_body(), "listener_faults": faults})
        assert response.status_code == 200 and response.get_json() == baseline
    assert not any("listener_fault" in line for line in caplog.messages)


def _leg_fault(**changes):
    return {"stage": "tls", "code": "closed_by_page", "path": "relay", "strict": False, "ms": 650, "count": 17, **changes}


def test_leg_faults_log_only_their_fixed_words_and_numbers_without_changing_the_offer(instance, caplog):
    from vibe import direct_rendezvous

    config, rv = instance
    rv.publish(DirectEndpoint(INSTANCE_ENDPOINT, ("192.168.1.20:51234",)))
    client = _signed_in(config)
    caplog.set_level("INFO", logger="vibe.direct_rendezvous")
    baseline = _post(client, _body()).get_json()
    assert baseline["status"] == "ready" and "leg_faults" not in baseline
    assert not any("leg_fault" in line for line in caplog.messages)
    caplog.clear()
    faults = [
        _leg_fault(),
        _leg_fault(stage="dial", code="timeout", path="none", ms=0, count=1),
        _leg_fault(stage="revert", code="unreachable", path="none", strict=True, ms=2**31 - 1, count=2**31 - 1),
        _leg_fault(stage="connect", code="status", path="lan", strict=True, ms=12, count=3),
        _leg_fault(stage="tls", code="lost_race", path="punched", ms=40, count=2),
    ]
    response = _post(client, {**_body(), "leg_faults": faults})
    assert response.status_code == 200 and response.get_json() == baseline
    assert [(r.levelname, r.getMessage()) for r in caplog.records if r.name == "vibe.direct_rendezvous"] == [
        ("INFO", "direct rendezvous leg_fault stage=tls code=closed_by_page path=relay strict=no ms=650 count=17"),
        ("INFO", "direct rendezvous leg_fault stage=dial code=timeout path=none strict=no ms=0 count=1"),
        ("INFO", "direct rendezvous leg_fault stage=revert code=unreachable path=none strict=yes "
                 f"ms={2**31 - 1} count={2**31 - 1}"),
        ("INFO", "direct rendezvous leg_fault stage=connect code=status path=lan strict=yes ms=12 count=3"),
        ("INFO", "direct rendezvous leg_fault stage=tls code=lost_race path=punched strict=no ms=40 count=2"),
    ]
    # Every word of the contract is accepted, one entry at a time.
    for key, words in (("stage", direct_rendezvous._LEG_FAULT_STAGES), ("code", direct_rendezvous._LEG_FAULT_CODES),
                       ("path", direct_rendezvous._LEG_FAULT_PATHS)):
        for word in words:
            caplog.clear()
            _post(client, {**_body(), "leg_faults": [_leg_fault(**{key: word})]})
            assert len([line for line in caplog.messages if f" {key}={word} " in line]) == 1, (key, word)
    assert direct_rendezvous._LEG_FAULT_STAGES == (
        "rendezvous", "dial", "open", "connect", "tls", "health", "handover", "revert")
    assert direct_rendezvous._LEG_FAULT_CODES == (
        "timeout", "refused", "unreachable", "denied", "status", "closed_by_page", "closed_by_peer",
        "lost_race", "proxy_auth", "expired", "other", "invalid_offer", "no_permitted_path",
        "listener_closed", "superseded", "not_ready", "connection_ended", "invalid_head",
        "not_ready_certificate", "not_ready_owner_required", "not_ready_not_running", "not_ready_permission",
        "not_ready_transport", "not_ready_disabled", "not_ready_no_address", "not_ready_other",
        "path_unselected",
        "path_refused_relay", "path_refused_private", "path_refused_cgnat", "path_refused_ula",
        "path_refused_linklocal", "path_refused_loopback", "path_refused_public", "path_refused_global",
        "path_refused_nat64", "path_refused_mapped", "path_refused_other")
    assert direct_rendezvous._LEG_FAULT_PATHS == ("lan", "punched", "relay", "none")
    # It rides beside the iPhone's fields without either changing the other.
    caplog.clear()
    both = _post(client, {**_body(), "leg_faults": [_leg_fault()],
                          "listener_faults": [{"step": "bind", "code": 48, "background_seconds": 0}]})
    assert both.get_json() == baseline
    assert sorted(line.split()[2] for line in caplog.messages if "_fault " in line) == ["leg_fault", "listener_fault"]


def test_invalid_leg_fault_batches_are_ignored_in_full(instance, caplog):
    config, rv = instance
    rv.publish(DirectEndpoint(INSTANCE_ENDPOINT, ("192.168.1.20:51234",)))
    client = _signed_in(config)
    baseline = _post(client, _body()).get_json()
    assert baseline["status"] == "ready"
    caplog.set_level("INFO", logger="vibe.direct_rendezvous")
    good = _leg_fault()
    missing = {key: value for key, value in good.items() if key != "count"}
    for faults in (None, [], good, "tls", [good] * 6, [good, None], [good, missing],
                   [good, {**good, "host": "private.example"}],
                   [good, {**good, "stage": "unknown"}], [good, {**good, "stage": []}], [good, {**good, "stage": 1}],
                   [good, {**good, "stage": "tls\nforged line"}],
                   [good, {**good, "code": "192.168.1.20:51234"}], [good, {**good, "code": {}}],
                   [good, {**good, "code": 502}],
                   [good, {**good, "path": "ipv6"}], [good, {**good, "path": None}], [good, {**good, "path": ["lan"]}],
                   [good, {**good, "strict": 1}], [good, {**good, "strict": "no"}], [good, {**good, "strict": None}],
                   [good, {**good, "ms": -1}], [good, {**good, "ms": 2**31}], [good, {**good, "ms": 1.5}],
                   [good, {**good, "ms": True}], [good, {**good, "ms": "650"}],
                   [good, {**good, "count": 0}], [good, {**good, "count": 2**31}], [good, {**good, "count": 2.0}],
                   [good, {**good, "count": True}], [good, {**good, "count": "17"}]):
        response = _post(client, {**_body(), "leg_faults": faults})
        assert response.status_code == 200 and response.get_json() == baseline, faults
    assert not any("leg_fault" in line for line in caplog.messages)


def test_leg_faults_change_no_answer_and_keep_nothing(instance, caplog):
    config, rv = instance
    client = _signed_in(config)
    caplog.set_level("INFO", logger="vibe.direct_rendezvous")
    # Reported while the instance has no endpoint: the answer is the same
    # unavailable one, and the entries are logged all the same.
    without = _post(client, _body()).get_json()
    assert without["status"] == "unavailable"
    caplog.clear()
    assert _post(client, {**_body(), "leg_faults": [_leg_fault()]}).get_json() == without
    assert sum("leg_fault" in line for line in caplog.messages) == 1
    # Nothing of a report is kept: the next request logs none.
    caplog.clear()
    assert _post(client, _body()).get_json() == without
    assert not any("leg_fault" in line for line in caplog.messages)
    assert "leg_fault" not in repr(vars(rv))
    # A request the route refuses reports nothing.
    caplog.clear()
    refused = _post(client, {"version": 2, "client_endpoint_id": CLIENT_ENDPOINT, "leg_faults": [_leg_fault()]})
    assert refused.status_code == 400
    assert not any("leg_fault" in line for line in caplog.messages)


def _path_use(**changes):
    entry = {"client": "desktop", "age_min": 1, "path": "relay", "handover_rule": "none", "retired_rule": "none"}
    entry.update({key: 0 for key in direct_rendezvous._PATH_USE_COUNTS + direct_rendezvous._PATH_USE_MILLISECONDS})
    return {**entry, **changes}


def test_path_use_logs_only_its_fixed_words_and_numbers_without_changing_the_offer(instance, caplog):
    config, rv = instance
    rv.publish(DirectEndpoint(INSTANCE_ENDPOINT, ("192.168.1.20:51234",)))
    client = _signed_in(config)
    caplog.set_level("INFO", logger="vibe.direct_rendezvous")
    baseline = _post(client, _body()).get_json()
    assert baseline["status"] == "ready" and "path_use" not in baseline
    assert not any("path_use" in line for line in caplog.messages)
    caplog.clear()
    entries = [
        # Seventeen connections: the tunnel won every race against the relay.
        _path_use(tunnel=17, raced=17, tunnel_won=17, tunnel_ms=140, handover_asked=3, handover_refused=3,
                  handover_rule="not_usable", retired=1, retired_rule="no_permitted_path"),
        _path_use(client="ios", app="56.1", age_min=0, path="none", tunnel=4, no_direct=4, retired_rule="background", retired=2),
        _path_use(age_min=1440, app="3.2.9-rc.3", path="lan", direct=2**31 - 1, sticky=2, direct_ms=2**31 - 1, strict=1,
                  tunnel_only=1, direct_failed=1, direct_timed_out=1, direct_won=1, handover_done=1,
                  handover_rule="other_documents", retired_rule="lease"),
    ]
    response = _post(client, {**_body(), "path_use": entries})
    assert response.status_code == 200 and response.get_json() == baseline
    assert [(r.levelname, r.getMessage()) for r in caplog.records
            if r.name == "vibe.direct_rendezvous" and "path_use" in r.getMessage()] == [
        ("INFO", "direct rendezvous path_use client=desktop age_min=1 path=relay"
                 " direct=0 tunnel=17 raced=17 direct_won=0 tunnel_won=17 direct_ms=0 tunnel_ms=140"
                 " no_direct=0 sticky=0 strict=0 tunnel_only=0 direct_failed=0 direct_timed_out=0"
                 " handover_asked=3 handover_done=0 handover_refused=3 handover_rule=not_usable"
                 " retired=1 retired_rule=no_permitted_path"),
        ("INFO", "direct rendezvous path_use client=ios age_min=0 path=none"
                 " direct=0 tunnel=4 raced=0 direct_won=0 tunnel_won=0 direct_ms=0 tunnel_ms=0"
                 " no_direct=4 sticky=0 strict=0 tunnel_only=0 direct_failed=0 direct_timed_out=0"
                 " handover_asked=0 handover_done=0 handover_refused=0 handover_rule=none"
                 " retired=2 retired_rule=background app=56.1"),
        ("INFO", "direct rendezvous path_use client=desktop age_min=1440 path=lan"
                 f" direct={2**31 - 1} tunnel=0 raced=0 direct_won=1 tunnel_won=0 direct_ms={2**31 - 1} tunnel_ms=0"
                 " no_direct=0 sticky=2 strict=1 tunnel_only=1 direct_failed=1 direct_timed_out=1"
                 " handover_asked=0 handover_done=1 handover_refused=0 handover_rule=other_documents"
                 " retired=0 retired_rule=lease app=3.2.9-rc.3"),
    ]
    # Every word of the contract is accepted, one entry at a time, and the lists are pinned.
    for key, words in (("client", direct_rendezvous._PATH_USE_CLIENTS), ("path", direct_rendezvous._LEG_FAULT_PATHS),
                       ("handover_rule", direct_rendezvous._PATH_USE_HANDOVER_RULES),
                       ("retired_rule", direct_rendezvous._PATH_USE_RETIRED_RULES)):
        for word in words:
            caplog.clear()
            _post(client, {**_body(), "path_use": [_path_use(**{key: word})]})
            assert sum(f" {key}={word}" in f"{line} " and "path_use" in line for line in caplog.messages) == 1, (key, word)
    assert direct_rendezvous._PATH_USE_CLIENTS == ("ios", "desktop")
    assert direct_rendezvous._PATH_USE_COUNTS == (
        "direct", "tunnel", "raced", "direct_won", "tunnel_won", "no_direct", "sticky", "strict", "tunnel_only",
        "direct_failed", "direct_timed_out", "handover_asked", "handover_done", "handover_refused", "retired")
    assert direct_rendezvous._PATH_USE_MILLISECONDS == ("direct_ms", "tunnel_ms")
    assert direct_rendezvous._PATH_USE_HANDOVER_RULES == (
        "none", "not_usable", "other_documents", "relay_path", "spacing", "cap", "fruitless")
    assert direct_rendezvous._PATH_USE_RETIRED_RULES == (
        "none", "path_monitor", "lease", "revocation", "strict_revert", "idle", "background",
        "network_change") + direct_rendezvous._LEG_FAULT_CODES
    # Ten entries are taken; it rides beside the other reports.
    caplog.clear()
    both = _post(client, {**_body(), "path_use": [_path_use()] * 10, "leg_faults": [_leg_fault()]})
    assert both.get_json() == baseline
    assert sum("path_use" in line for line in caplog.messages) == 10
    assert sum("leg_fault" in line for line in caplog.messages) == 1


def test_invalid_path_use_batches_are_ignored_in_full(instance, caplog):
    config, rv = instance
    rv.publish(DirectEndpoint(INSTANCE_ENDPOINT, ("192.168.1.20:51234",)))
    client = _signed_in(config)
    baseline = _post(client, _body()).get_json()
    caplog.set_level("INFO", logger="vibe.direct_rendezvous")
    good = _path_use()
    missing = {key: value for key, value in good.items() if key != "retired"}
    for entries in (None, [], good, "relay", [good] * 11, [good, None], [good, missing],
                    [good, {**good, "host": "private.example"}],
                    [good, {**good, "client": "android"}], [good, {**good, "client": 1}],
                    [good, {**good, "path": "ipv6"}], [good, {**good, "path": []}],
                    [good, {**good, "handover_rule": "192.168.1.20:51234"}], [good, {**good, "handover_rule": {}}],
                    [good, {**good, "retired_rule": "relay\nforged line"}], [good, {**good, "retired_rule": None}],
                    [good, {**good, "age_min": -1}], [good, {**good, "age_min": 1441}], [good, {**good, "age_min": True}],
                    [good, {**good, "age_min": 1.0}],
                    [good, {**good, "tunnel": -1}], [good, {**good, "tunnel": 2**31}], [good, {**good, "tunnel": 1.5}],
                    [good, {**good, "tunnel": True}], [good, {**good, "tunnel": "17"}],
                    [good, {**good, "direct_ms": -1}], [good, {**good, "tunnel_ms": 2**31}],
                    [good, {**good, "retired": None}], [good, {**good, "handover_asked": [1]}]):
        response = _post(client, {**_body(), "path_use": entries})
        assert response.status_code == 200 and response.get_json() == baseline, entries
    assert not any("path_use" in line for line in caplog.messages)
    for value in (None, 1, [], "", "x" * 33, "a\nb", "a\tb", "\x7f", "é"):
        response = _post(client, {**_body(), "path_use": [good, {**good, "app": value}]})
        assert response.get_json() == baseline
    assert not any("path_use" in line for line in caplog.messages)
    # A 32-byte build with printable punctuation cannot forge another log field.
    unusual = "x" * 24 + " path=/%"
    _post(client, {**_body(), "path_use": [{**good, "app": unusual}]})
    assert any(line.endswith(" app=" + "x" * 24 + "%20path%3D%2F%25") for line in caplog.messages)
    caplog.clear()
    # Each count and each time is checked on its own.
    for key in direct_rendezvous._PATH_USE_COUNTS + direct_rendezvous._PATH_USE_MILLISECONDS:
        _post(client, {**_body(), "path_use": [{**good, key: -1}]})
    assert not any("path_use" in line for line in caplog.messages)


def test_path_use_optional_page_load_and_stream_reconnect_counts_are_bounded_and_logged(instance, caplog):
    config, rv = instance
    rv.publish(DirectEndpoint(INSTANCE_ENDPOINT, ("192.168.1.20:51234",)))
    client = _signed_in(config)
    baseline = _post(client, _body()).get_json()
    caplog.set_level("INFO", logger="vibe.direct_rendezvous")

    entry = _path_use(
        client="ios",
        app="57.1",
        page_loads=3,
        load_fg=2,
        load_bg=1,
        load_first_fg=1,
        load_process_ended_bg=1,
        load_other_fg=1,
        page_upgrade_reload=1,
        stream_reconnects=2,
        stream_link_ended=1,
        stream_liveness=1,
    )
    response = _post(client, {**_body(), "path_use": [entry]})
    assert response.status_code == 200 and response.get_json() == baseline
    lines = [r.getMessage() for r in caplog.records if r.name == "vibe.direct_rendezvous" and "path_use" in r.getMessage()]
    assert lines == [
        "direct rendezvous path_use client=ios age_min=1 path=relay"
        " direct=0 tunnel=0 raced=0 direct_won=0 tunnel_won=0 direct_ms=0 tunnel_ms=0"
        " no_direct=0 sticky=0 strict=0 tunnel_only=0 direct_failed=0 direct_timed_out=0"
        " handover_asked=0 handover_done=0 handover_refused=0 handover_rule=none"
        " retired=0 retired_rule=none app=57.1"
        " page_loads=3 load_fg=2 load_bg=1 load_first_fg=1 load_process_ended_bg=1 load_other_fg=1"
        " page_upgrade_reload=1 stream_reconnects=2 stream_link_ended=1 stream_liveness=1"
    ]

    # Every optional key is pinned, accepted up to 2**31 - 1, and rejects invalid values.
    assert direct_rendezvous._PATH_USE_PAGE_COUNTS == (
        "page_loads", "load_fg", "load_bg",
        "load_first_fg", "load_first_bg",
        "load_process_ended_fg", "load_process_ended_bg",
        "load_cut_while_loading_fg", "load_cut_while_loading_bg",
        "load_stale_replacement_fg", "load_stale_replacement_bg",
        "load_return_fg", "load_return_bg",
        "load_user_fg", "load_user_bg",
        "load_other_fg", "load_other_bg",
        "page_upgrade_reload", "page_login_redirect", "page_error_reload",
        "stream_reconnects",
        "stream_link_ended", "stream_error", "stream_liveness", "stream_other",
    )
    for key in direct_rendezvous._PATH_USE_PAGE_COUNTS:
        caplog.clear()
        _post(client, {**_body(), "path_use": [_path_use(client="ios", **{key: 2**31 - 1})]})
        assert any(f" {key}=2147483647" in line for line in caplog.messages), key
        caplog.clear()
        for bad in (-1, 2**31, True, 1.0, "1", None):
            _post(client, {**_body(), "path_use": [_path_use(client="ios", **{key: bad})]})
        assert not any("path_use" in line for line in caplog.messages), key
    # Unknown optional fields still drop the batch.
    caplog.clear()
    _post(client, {**_body(), "path_use": [{**entry, "load_unknown_fg": 1}]})
    assert not any("path_use" in line for line in caplog.messages)


def test_public_fault_and_route_fallback_counts_are_bounded_independent_receipts(instance, caplog):
    config, rv = instance
    rv.publish(DirectEndpoint(INSTANCE_ENDPOINT, ("192.168.1.20:51234",)))
    client = _signed_in(config)
    baseline = _post(client, _body()).get_json()
    assert baseline["status"] == "ready"
    caplog.set_level("INFO", logger="vibe.direct_rendezvous")
    causes = ["address_benchmark", "address_private", "address_other", "dns_failed", "connect_timeout",
              "connect_refused", "connect_other"]
    faults = [{"cause": cause, "count": 1} for cause in causes]
    reasons = ["open_failed", "open_timed_out", "retry"]
    fallbacks = [{"reason": reason, "count": 2**31-1} for reason in reasons]

    def ask(a, b):
        caplog.clear()
        reply = _post(client, {**_body(), "public_faults": a, "route_fallbacks": b, "path_use": [_path_use()]})
        assert reply.status_code == 200 and reply.get_json() == baseline
        assert any("direct rendezvous path_use " in line for line in caplog.messages)
        return [line for line in caplog.messages if line.startswith(("direct rendezvous public_fault ",
                                                                     "direct rendezvous route_fallback "))]

    fault_lines = [f"direct rendezvous public_fault cause={cause} count=1" for cause in causes]
    fallback_lines = [f"direct rendezvous route_fallback reason={reason} count=2147483647" for reason in reasons]
    assert ask(faults[:5], fallbacks) == fault_lines[:5] + fallback_lines
    assert ask(faults[5:], []) == fault_lines[5:]
    assert ask(faults[:1] * 2, fallbacks) == fallback_lines
    for key, valid in (("cause", faults[0]), ("reason", fallbacks[0])):
        for bad in (None, [], valid, [valid] * 6, [valid, None], [valid, {key: valid[key]}],
                    [valid, {**valid, "host": "example.invalid"}], [valid, {**valid, key: []}],
                    [valid, {**valid, key: "unexpected"}],
                    *([valid, {**valid, "count": count}] for count in (False, True, 0, -1, 1.0, "1", 2**31))):
            if key == "cause":
                assert ask(bad, fallbacks) == fallback_lines
            else:
                assert ask(faults[:1], bad) == fault_lines[:1]


_RETURN_ROW = {
    "age_s": 42, "bg": "kept", "off_ms": 0, "bind_ms": 45, "on_ms": 46, "select_ms": 46,
    "usable_ms": 355, "pref_ms": 356, "release_ms": 47, "reason": "bind", "old_public": 0,
    "connect_ms": 52, "backend": "public", "first_ms": 355, "end_ms": 9200, "result": "direct",
}
_RETURN_LINE = (
    "direct return age_s=42 bg=kept off_ms=0 bind_ms=45 on_ms=46 select_ms=46 usable_ms=355"
    " pref_ms=356 release_ms=47 reason=bind old_public=0 connect_ms=52 backend=public first_ms=355"
    " end_ms=9200 result=direct app=unknown client=ios"
)


@pytest.fixture
def return_logs(monkeypatch, caplog):
    # Keep even a failing case's diagnostic values out of public CI output.
    messages = []
    caplog.set_level("INFO", logger="vibe.direct_rendezvous")
    monkeypatch.setattr(direct_rendezvous.logger, "handle", lambda record: messages.append(record.getMessage()))
    return messages


def test_a_return_says_what_kept_a_usable_path_from_being_preferred(return_logs):
    for lack in ("probation", "account", "listener", "route", "other"):
        direct_rendezvous.log_returns([dict(_RETURN_ROW, lack=lack)])
        assert return_logs.pop() == f"{_RETURN_LINE} lack={lack}"
    # Any other value is no word: the row is logged as it always was.
    for bad in ("none", "account\nforged", "", 1, None, ["account"]):
        direct_rendezvous.log_returns([dict(_RETURN_ROW, lack=bad)])
        assert return_logs.pop() == _RETURN_LINE
    assert not return_logs


def test_returns_leave_the_offer_and_path_use_unchanged(instance, return_logs, monkeypatch):
    config, rendezvous = instance
    rendezvous.publish(DirectEndpoint(INSTANCE_ENDPOINT, ("192.168.1.20:51234",)))
    client = _signed_in(config)
    body = {**_body(), "path_use": [_path_use(client="ios")]}
    baseline = _post(client, body).get_json()
    assert not any(line.startswith("direct return") for line in return_logs)
    path_use = [line for line in return_logs if " path_use " in line]
    assert len(path_use) == 1
    row = dict(_RETURN_ROW, client="ios", app="92.2", extra="ignored\nfield")
    for batch, expected in (
        ([row, dict(row, reason="pref\nforged"), _RETURN_ROW],
         [_RETURN_LINE.replace("unknown", "92.2"), _RETURN_LINE, "direct return dropped=1"]),
        (None, ["direct return dropped=1"]),
        ([], []),
        ([row] + [_RETURN_ROW] * 8, [_RETURN_LINE] * 8 + ["direct return dropped=1"]),
        ([None] * 1000 + [row] * 8, [_RETURN_LINE.replace("unknown", "92.2")] * 8 + ["direct return dropped=99"]),
    ):
        return_logs.clear()
        response = _post(client, {**body, "returns": batch})
        assert response.status_code == 200 and response.get_json() == baseline
        if [line for line in return_logs if " path_use " in line] != path_use:
            pytest.fail("returns changed the sibling report")
        if [line for line in return_logs if line.startswith("direct return")] != expected:
            pytest.fail("unexpected return log shape or count")
        assert not any("forged" in line or "ignored" in line for line in return_logs)

    def failed_sink(entries):
        raise OSError

    monkeypatch.setattr(direct_rendezvous, "log_returns", failed_sink)
    assert _post(client, {**body, "returns": [row]}).get_json() == baseline


def test_returns_drop_only_invalid_slots_and_never_log_free_text(return_logs):
    bad = [None, [], "text", 0, dict(_RETURN_ROW, old_public=2), dict(_RETURN_ROW, client="desktop")]
    for key, value in _RETURN_ROW.items():
        bad.append({k: v for k, v in _RETURN_ROW.items() if k != key})
        invalid = (False, 1.0, "1", None) if type(value) is int else ([], {}, "forged\nline", "other")
        bad.extend({**_RETURN_ROW, key: item} for item in invalid)
    for invalid in bad:
        return_logs.clear()
        direct_rendezvous.log_returns([invalid, _RETURN_ROW])
        if return_logs != [_RETURN_LINE, "direct return dropped=1"]:
            pytest.fail("malformed slot was logged or suppressed a valid neighbor")


def test_returns_bound_the_last_eight_slots_times_and_build(return_logs):
    row = dict(_RETURN_ROW, age_s=999999, off_ms=-20, end_ms=10**60)
    expected = _RETURN_LINE.replace("age_s=42", "age_s=86400").replace("off_ms=0", "off_ms=-1").replace(
        "end_ms=9200", "end_ms=600000"
    )
    builds = [None, 12, "", "1" * 33, "١", "1\nforged", "text"]
    direct_rendezvous.log_returns([_RETURN_ROW, None] + [dict(row, app=build) for build in builds])
    if return_logs != [expected] * 7 + ["direct return dropped=2"]:
        pytest.fail("unexpected time clamp, build fallback or prefix handling")


_TURN_CARD_ROW = {
    "age_s": 17, "outcome": "no_turn", "lookup": "no_active_turn", "lookup_ms": 38, "running_ms": 4200,
}
_TURN_CARD_LINE = (
    "turn card age_s=17 outcome=no_turn lookup=no_active_turn lookup_ms=38 running_ms=4200 app=unknown client=ios"
)


def test_turn_card_leaves_the_offer_and_path_use_unchanged(instance, return_logs, monkeypatch):
    config, rendezvous = instance
    rendezvous.publish(DirectEndpoint(INSTANCE_ENDPOINT, ("192.168.1.20:51234",)))
    client = _signed_in(config)
    body = {**_body(), "path_use": [_path_use(client="ios")]}
    baseline = _post(client, body).get_json()
    assert not any(line.startswith("turn card") for line in return_logs)
    path_use = [line for line in return_logs if " path_use " in line]
    assert len(path_use) == 1
    row = dict(_TURN_CARD_ROW, client="ios", app="92.2", extra="ignored\nfield")
    for batch, expected in (
        ([row, dict(row, outcome="no_turn\nforged"), _TURN_CARD_ROW],
         [_TURN_CARD_LINE.replace("unknown", "92.2"), _TURN_CARD_LINE, "turn card dropped=1"]),
        (None, ["turn card dropped=1"]),
        ([], []),
        ([row] + [_TURN_CARD_ROW] * 8, [_TURN_CARD_LINE] * 8 + ["turn card dropped=1"]),
        ([None] * 1000 + [row] * 8, [_TURN_CARD_LINE.replace("unknown", "92.2")] * 8 + ["turn card dropped=99"]),
    ):
        return_logs.clear()
        response = _post(client, {**body, "turn_card": batch})
        assert response.status_code == 200 and response.get_json() == baseline
        if [line for line in return_logs if " path_use " in line] != path_use:
            pytest.fail("turn_card changed the sibling report")
        if [line for line in return_logs if line.startswith("turn card")] != expected:
            pytest.fail("unexpected turn card log shape or count")
        assert not any("forged" in line or "ignored" in line for line in return_logs)

    def failed_sink(entries):
        raise OSError

    monkeypatch.setattr(direct_rendezvous, "log_turn_card", failed_sink)
    assert _post(client, {**body, "turn_card": [row]}).get_json() == baseline


def test_turn_card_drops_only_invalid_slots_and_never_logs_free_text(return_logs):
    outcomes = (
        "would_start", "started", "create_failed", "already_starting",
        "setting_off", "system_off", "not_active", "not_running",
        "other_instance", "not_confirmed", "no_turn", "already_shown", "no_push_registration",
    )
    lookups = ("none", "pending", "ok", "no_active_turn", "refused", "no_answer", "bad_answer")
    for outcome in outcomes:
        return_logs.clear()
        direct_rendezvous.log_turn_card([dict(_TURN_CARD_ROW, outcome=outcome)])
        assert return_logs == [_TURN_CARD_LINE.replace("outcome=no_turn", f"outcome={outcome}")]
    for lookup in lookups:
        return_logs.clear()
        direct_rendezvous.log_turn_card([dict(_TURN_CARD_ROW, lookup=lookup)])
        assert return_logs == [_TURN_CARD_LINE.replace("lookup=no_active_turn", f"lookup={lookup}")]

    bad = [None, [], "text", 0, dict(_TURN_CARD_ROW, client="desktop"), dict(_TURN_CARD_ROW, client=None)]
    for key, value in _TURN_CARD_ROW.items():
        bad.append({k: v for k, v in _TURN_CARD_ROW.items() if k != key})
        invalid = (False, 1.0, "1", None) if type(value) is int else ([], {}, "forged\nline", "other")
        bad.extend({**_TURN_CARD_ROW, key: item} for item in invalid)
    for invalid in bad:
        return_logs.clear()
        direct_rendezvous.log_turn_card([invalid, _TURN_CARD_ROW])
        if return_logs != [_TURN_CARD_LINE, "turn card dropped=1"]:
            pytest.fail("malformed turn card slot was logged or suppressed a valid neighbor")


def test_turn_card_bounds_the_last_eight_slots_times_and_build(return_logs):
    row = dict(_TURN_CARD_ROW, age_s=999999, lookup_ms=-20, running_ms=10**60)
    expected = (
        _TURN_CARD_LINE.replace("age_s=17", "age_s=86400")
        .replace("lookup_ms=38", "lookup_ms=-1")
        .replace("running_ms=4200", "running_ms=600000")
    )
    builds = [None, 12, "", "1" * 33, "١", "1\nforged", "text"]
    direct_rendezvous.log_turn_card([_TURN_CARD_ROW, None] + [dict(row, app=build) for build in builds])
    if return_logs != [expected] * 7 + ["turn card dropped=2"]:
        pytest.fail("unexpected turn card clamp, build fallback or prefix handling")
    return_logs.clear()
    direct_rendezvous.log_turn_card([dict(_TURN_CARD_ROW, age_s=-5, lookup_ms=-1, running_ms=-1)])
    assert return_logs == [
        "turn card age_s=0 outcome=no_turn lookup=no_active_turn lookup_ms=-1 running_ms=-1 app=unknown client=ios"
    ]


def test_path_guard_batch_is_independent_of_path_use_and_the_offer(instance, caplog):
    config, rv = instance
    rv.publish(DirectEndpoint(INSTANCE_ENDPOINT, ("192.168.1.20:51234",)))
    client = _signed_in(config)
    baseline = _post(client, _body()).get_json()
    assert baseline["status"] == "ready"
    caplog.set_level("INFO", logger="vibe.direct_rendezvous")
    clear = dict(client="ios", age_min=0, path="none", guard_level_s=0, guard_rose="none", held=0)
    held = dict(client="desktop", age_min=1440, path="relay", guard_level_s=600, guard_rose="probation", held=2**31-1)
    raised = {**held, "path": "lan", "guard_level_s": 30, "guard_rose": "adopted", "held": 1}

    def ask(entries):
        caplog.clear()
        response = _post(client, {**_body(), "path_use": [_path_use()], "path_guard": entries})
        assert response.status_code == 200 and response.get_json() == baseline
        assert sum("direct rendezvous path_use " in line for line in caplog.messages) == 1
        return [line for line in caplog.messages if "direct rendezvous path_guard " in line]

    assert ask([clear] * 8 + [raised, held]) == [
        "direct rendezvous path_guard client=ios age_min=0 path=none guard_level_s=0 guard_rose=none held=0"
    ] * 8 + [
        "direct rendezvous path_guard client=desktop age_min=1440 path=lan guard_level_s=30 guard_rose=adopted held=1",
        "direct rendezvous path_guard client=desktop age_min=1440 path=relay guard_level_s=600 guard_rose=probation held=2147483647",
    ]
    for invalid in (None, [], clear, [clear] * 11, [clear, None], [clear, {}],
                    *([clear, {**clear, key: value}] for key, value in (
                        ("extra", "x"), ("client", []), ("path", {}), ("guard_level_s", False),
                        ("guard_level_s", 30.0), ("guard_level_s", 5), ("guard_level_s", 600),
                        ("guard_rose", "adopted"), ("guard_rose", "unknown"), ("guard_rose", []),
                        ("age_min", True), ("age_min", -1), ("age_min", 1441),
                        ("held", False), ("held", 1.0), ("held", -1), ("held", 2**31)))):
        assert ask(invalid) == []


def test_memory_returns_log_four_numbers_and_one_word_each_and_change_nothing(instance, caplog):
    config, rendezvous = instance
    rendezvous.publish(DirectEndpoint(INSTANCE_ENDPOINT, ("192.168.1.20:51234",)))
    client = _signed_in(config)
    plain = _post(client, _body()).get_json()
    caplog.set_level("INFO", logger="vibe.direct_rendezvous")
    caplog.clear()
    rows = [{"asked_ms": 3, "answered_ms": 1180, "dialled_ms": 95, "carried_ms": 1184, "word": "yes"},
            {"asked_ms": 2, "answered_ms": -1, "dialled_ms": 120, "carried_ms": 640, "word": "answer"},
            {"asked_ms": 2, "answered_ms": -1, "dialled_ms": 110, "carried_ms": 131, "word": "ahead"}]
    answer = _post(client, {**_body(), "memory_returns": rows}).get_json()
    assert {k: v for k, v in answer.items() if k not in ("issued_at", "expires_at", "client")} == {
        k: v for k, v in plain.items() if k not in ("issued_at", "expires_at", "client")}
    lines = [r.getMessage() for r in caplog.records if "return_from_memory" in r.getMessage()]
    assert lines == [
        "direct rendezvous return_from_memory asked_ms=3 answered_ms=1180 dialled_ms=95 carried_ms=1184 word=yes client=ios",
        "direct rendezvous return_from_memory asked_ms=2 answered_ms=-1 dialled_ms=120 carried_ms=640 word=answer client=ios",
        "direct rendezvous return_from_memory asked_ms=2 answered_ms=-1 dialled_ms=110 carried_ms=131 word=ahead client=ios",
    ]
    for bad in ([], rows * 5, [{**rows[0], "word": "192.168.1.20"}], [{**rows[0], "asked_ms": -2}],
                [{**rows[0], "carried_ms": 600001}], [{**rows[0], "dialled_ms": True}], [{**rows[0], "host": "x"}],
                [rows[0], {"word": "yes"}], "yes", [{k: v for k, v in rows[0].items() if k != "word"}]):
        caplog.clear()
        assert _post(client, {**_body(), "memory_returns": bad}).get_json()["status"] == "ready"
        assert not [r for r in caplog.records if "return_from_memory" in r.getMessage()]


def test_dial_faults_log_one_fixed_word_and_source_each_and_change_nothing(instance, caplog):
    config, rendezvous = instance
    rendezvous.publish(DirectEndpoint(INSTANCE_ENDPOINT, ("192.168.1.20:51234",)))
    client = _signed_in(config)
    plain = _post(client, _body()).get_json()
    caplog.set_level("INFO", logger="vibe.direct_rendezvous")
    caplog.clear()
    rows = [{"word": "key_changed", "from": "memory", "count": 1}, {"word": "no_answer", "from": "answer", "count": 15},
            {"word": "no_answer", "from": "memory", "count": 2}]
    answer = _post(client, {**_body(), "dial_faults": rows}).get_json()
    assert {k: v for k, v in answer.items() if k not in ("issued_at", "expires_at", "client")} == {
        k: v for k, v in plain.items() if k not in ("issued_at", "expires_at", "client")}
    lines = [r.getMessage() for r in caplog.records if "dial_fault" in r.getMessage()]
    assert lines == [
        "direct rendezvous dial_fault word=key_changed from=memory count=1 client=ios",
        "direct rendezvous dial_fault word=no_answer from=answer count=15 client=ios",
        "direct rendezvous dial_fault word=no_answer from=memory count=2 client=ios",
    ]
    for bad in ([], rows * 3, [{"word": "192.168.1.20", "from": "memory", "count": 1}], [{**rows[0], "from": "page"}],
                [{**rows[0], "count": 0}], [{**rows[0], "count": True}], [{**rows[0], "host": "x"}], [rows[0], rows[0]],
                "no_answer", [rows[0], {"word": "no_answer"}]):
        caplog.clear()
        assert _post(client, {**_body(), "dial_faults": bad}).get_json()["status"] == "ready"
        assert [r for r in caplog.records if "dial_fault" in r.getMessage()] == []


def test_request_faults_log_one_fixed_word_and_what_stood_each_and_change_nothing(instance, caplog):
    config, rendezvous = instance
    rendezvous.publish(DirectEndpoint(INSTANCE_ENDPOINT, ("192.168.1.20:51234",)))
    client = _signed_in(config)
    plain = _post(client, _body()).get_json()
    caplog.set_level("INFO", logger="vibe.direct_rendezvous")
    caplog.clear()
    rows = [{"word": "page_not_ready", "with": "path", "count": 3}, {"word": "refused_401", "with": "dial", "count": 1},
            {"word": "page_not_ready", "with": "none", "count": 40}]
    answer = _post(client, {**_body(), "request_faults": rows}).get_json()
    assert {k: v for k, v in answer.items() if k not in ("issued_at", "expires_at", "client")} == {
        k: v for k, v in plain.items() if k not in ("issued_at", "expires_at", "client")}
    lines = [r.getMessage() for r in caplog.records if "request_fault" in r.getMessage()]
    assert lines == [
        "direct rendezvous request_fault word=page_not_ready with=path count=3 client=ios",
        "direct rendezvous request_fault word=refused_401 with=dial count=1 client=ios",
        "direct rendezvous request_fault word=page_not_ready with=none count=40 client=ios",
    ]
    for bad in ([], rows * 3, [{"word": "192.168.1.20", "with": "path", "count": 1}], [{**rows[0], "with": "memory"}],
                [{**rows[0], "with": None}], [{**rows[0], "count": 0}], [{**rows[0], "count": True}],
                [{**rows[0], "count": 2**31}], [{**rows[0], "host": "x"}], [rows[0], rows[0]],
                "failed", [rows[0], {"word": "failed"}], [{"word": "failed", "from": "memory", "count": 1}]):
        caplog.clear()
        assert _post(client, {**_body(), "request_faults": bad}).get_json()["status"] == "ready"
        assert [r for r in caplog.records if "request_fault" in r.getMessage()] == []
    # Every word the App sends (`DirectRequestFault`, `DirectRequestStanding` in
    # ios/Avibe/DirectHomeKeys.swift), written out here and not taken from the
    # validator: a word that goes missing there would drop the App's whole list.
    words = ("page_not_ready", "refused_401", "refused_403", "refused", "controlled", "failed", "timed_out",
             "cancelled", "stale", "rejected", "other")
    for standing in ("path", "dial", "none"):
        for start in range(0, len(words), 8):
            batch = [{"word": word, "with": standing, "count": 1} for word in words[start:start + 8]]
            caplog.clear()
            assert _post(client, {**_body(), "request_faults": batch}).get_json()["status"] == "ready"
            assert [r.getMessage() for r in caplog.records if "request_fault" in r.getMessage()] == [
                f"direct rendezvous request_fault word={word} with={standing} count=1 client=ios"
                for word in words[start:start + 8]]


def test_startup_is_bounded_and_independent_of_the_offer_and_path_use(instance, caplog):
    config, rv = instance
    rv.publish(DirectEndpoint(INSTANCE_ENDPOINT, ("192.168.1.20:51234",)))
    client = _signed_in(config)
    baseline = _post(client, _body()).get_json()
    caplog.set_level("INFO", logger="vibe.direct_rendezvous")
    cached = dict(bind_ms=240, visible_ms=320, late=False, visible="cached")
    live = dict(bind_ms=2**31-1, visible_ms=0, late=True, visible="live")
    def ask(entries):
        caplog.clear()
        response = _post(client, {**_body(), "path_use": [_path_use(app="56.1")], "startup": entries})
        assert response.get_json() == baseline
        assert any(" path_use " in line and line.endswith(" app=56.1") for line in caplog.messages)
        return [line for line in caplog.messages if " startup " in line]
    first = "direct rendezvous startup bind_ms=240 visible_ms=320 late=no visible=cached"
    last = "direct rendezvous startup bind_ms=2147483647 visible_ms=0 late=yes visible=live"
    assert ask([cached] * 4 + [live]) == [first] * 4 + [last]
    for invalid in (None, [], cached, [cached] * 6, [cached, None], [cached, {"late": True}],
                    *([cached, {**cached, key: value}] for key, value in (
                        ("app", "56.1"), ("bind_ms", True), ("bind_ms", -1), ("visible_ms", 2**31),
                        ("visible_ms", 0.5), ("late", 1), ("visible", {}), ("visible", "none")))):
        assert ask(invalid) == []


def test_handovers_log_each_ask_in_order_without_changing_the_offer(instance, caplog):
    config, rv = instance
    rv.publish(DirectEndpoint(INSTANCE_ENDPOINT, ("192.168.1.20:51234",)))
    client = _signed_in(config)
    baseline = _post(client, _body()).get_json()
    caplog.set_level("INFO", logger="vibe.direct_rendezvous")
    first = dict(age_s=86400, ms=2**31 - 1, refused="none", other="none", closed=2**31 - 1, kept=1, path="lan")
    last = dict(age_s=0, ms=0, refused="other_documents", other="unloaded", closed=0, kept=0, path="relay")
    answer = _post(client, {**_body(), "handovers": [first] * 7 + [last]})
    assert answer.status_code == 200 and answer.get_json() == baseline
    assert [r.getMessage() for r in caplog.records if r.name == "vibe.direct_rendezvous"] == [
        "direct rendezvous handover age_s=86400 ms=2147483647 refused=none other=none closed=2147483647 kept=1 path=lan"
    ] * 7 + ["direct rendezvous handover age_s=0 ms=0 refused=other_documents other=unloaded closed=0 kept=0 path=relay"]


def test_malformed_handover_batches_leave_other_diagnostics_intact(instance, caplog):
    config, rv = instance
    rv.publish(DirectEndpoint(INSTANCE_ENDPOINT, ("192.168.1.20:51234",)))
    client = _signed_in(config)
    baseline = _post(client, _body()).get_json()
    caplog.set_level("INFO", logger="vibe.direct_rendezvous")
    good = dict(age_s=0, ms=1, refused="not_usable", other="none", closed=0, kept=0, path="none")
    invalid = [None, [], good, [good] * 9, [good, None], [good, {}], [good, {**good, "app": "1"}]]
    for key in ("age_s", "ms", "closed", "kept"):
        for value in (True, 0.5, -1, 86401 if key == "age_s" else 2**31):
            invalid.append([good, {**good, key: value}])
    invalid.extend([[good, {**good, "refused": refused, "other": other}] for refused, other in (
        ("none", "voice"), ("not_usable", "unknown"), ("other_documents", "none"),
    )])
    for key in ("refused", "other", "path"):
        for value in ({}, None, "unrecognized"):
            invalid.append([good, {**good, key: value}])
    for entries in invalid:
        caplog.clear()
        answer = _post(client, {**_body(), "handovers": entries, "slow_store_removals_ms": [10]})
        assert answer.status_code == 200 and answer.get_json() == baseline
        assert [r.getMessage() for r in caplog.records if r.name == "vibe.direct_rendezvous"] == [
            "direct rendezvous slow_store_removal ms=10"
        ]


def test_slow_store_removals_are_logged_in_milliseconds_without_changing_the_offer(instance, caplog):
    config, rv = instance
    rv.publish(DirectEndpoint(INSTANCE_ENDPOINT, ("192.168.1.20:51234",)))
    client = _signed_in(config)
    baseline = _post(client, _body()).get_json()
    caplog.set_level("INFO", logger="vibe.direct_rendezvous")
    response = _post(client, {**_body(), "slow_store_removals_ms": [1200, 485000]})
    assert response.status_code == 200 and response.get_json() == baseline
    assert [r.getMessage() for r in caplog.records if r.name == "vibe.direct_rendezvous"] == [
        "direct rendezvous slow_store_removal ms=1200",
        "direct rendezvous slow_store_removal ms=485000",
    ]


def test_invalid_slow_store_removal_batches_are_ignored_in_full(instance, caplog):
    config, rv = instance
    rv.publish(DirectEndpoint(INSTANCE_ENDPOINT, ("192.168.1.20:51234",)))
    client = _signed_in(config)
    baseline = _post(client, _body()).get_json()
    caplog.set_level("INFO", logger="vibe.direct_rendezvous")
    for durations in (None, [], 1200, [1200] * 6, [1200, None], [1200, -1], [1200, 2**31],
                      [1200, 1.5], [1200, True], [1200, "1"]):
        response = _post(client, {**_body(), "slow_store_removals_ms": durations})
        assert response.status_code == 200 and response.get_json() == baseline
    assert not any("slow_store_removal" in line for line in caplog.messages)


# --- the public road's word on the endpoint key (section 6a) -------------------


def _confirm(client, endpoint_id=INSTANCE_ENDPOINT, *, nonce="5a" * 32, proof=None, origin=ORIGIN, **kwargs):
    proof = direct_rendezvous.confirm_proof(bytes.fromhex(nonce), endpoint_id) if proof is None else proof
    return client.get(f"/api/direct/confirm?n={nonce}&p={proof}", base_url=origin, environ_base=REMOTE_PEER, **kwargs)


def test_the_public_road_says_whether_a_remembered_endpoint_key_is_still_published(instance, caplog, monkeypatch):
    config, rendezvous = instance
    rendezvous.publish(DirectEndpoint(INSTANCE_ENDPOINT, ("192.168.1.20:51234",)))
    monkeypatch.setattr(remote_access, "parse_session_identity", lambda *a, **k: pytest.fail("a session was read"))
    caplog.set_level("DEBUG")
    stranger = app.test_client()
    yes = _confirm(stranger)
    assert (yes.status_code, yes.get_json()) == (200, {"current": True})
    assert yes.headers["Cache-Control"] == "no-store"
    # The page framework's own anti-forgery cookie may ride along, as on every answer; no session does.
    assert remote_access.SESSION_COOKIE_NAME not in (yes.headers.get("Set-Cookie") or "")
    # Another key, or a guess: our own "false", the only answer that is a no.
    for other in ("b" * 64, CLIENT_ENDPOINT):
        no = _confirm(stranger, other)
        assert (no.status_code, no.get_json()) == (200, {"current": False})
    assert _confirm(stranger, proof="0" * 64).get_json() == {"current": False}
    # The same proof with another nonce is another question.
    assert _confirm(stranger, nonce="6b" * 32, proof=direct_rendezvous.confirm_proof(bytes.fromhex("5a" * 32), INSTANCE_ENDPOINT)).get_json() == {"current": False}
    # A signed-in caller gets no more and no less, and nothing about it is logged.
    assert _confirm(_signed_in_without_parsing(config)).get_json() == {"current": True}
    assert [record for record in caplog.records if record.name.startswith(("vibe", "storage", "core"))] == []


def _signed_in_without_parsing(config):
    client = app.test_client()
    client.set_cookie(remote_access.SESSION_COOKIE_NAME, "not.read", domain="alex.avibe.bot")
    return client


@pytest.mark.parametrize("state", ["never published", "withdrawn", "past the key's limit"])
def test_an_instance_that_publishes_nothing_says_not_now_and_never_no(instance, monkeypatch, state):
    config, rendezvous = instance
    if state == "withdrawn":
        rendezvous.publish(DirectEndpoint(INSTANCE_ENDPOINT, ("192.168.1.20:51234",)))
        rendezvous.publish(None, reason="setting_off")
    elif state == "past the key's limit":
        monkeypatch.setattr(direct_rendezvous, "suspend_elapsed", lambda: 200.0)
        rendezvous.publish(DirectEndpoint(INSTANCE_ENDPOINT, ("192.168.1.20:51234",)), retire_at=100.0)
    answer = _confirm(app.test_client())
    assert answer.status_code == 503 and "current" not in answer.get_json()
    assert answer.headers["Cache-Control"] == "no-store"


@pytest.mark.parametrize('origin, peer', [(ORIGIN, REMOTE_PEER), ('http://127.0.0.1:5123', {})])
def test_statement_budget_applies_before_ingress_check(instance, monkeypatch, origin, peer):
    from vibe import ui_server

    monkeypatch.setattr(ui_server, '_auth_ratelimit', type(ui_server._auth_ratelimit)())
    monkeypatch.setattr(ui_server, '_AUTH_RATELIMIT_MAX_PER_WINDOW', 1)
    client = app.test_client()
    path = '/api/direct/home-statement'
    assert client.get(path, base_url=origin, environ_base=peer).status_code == 404
    refused = client.get(path, base_url=origin, environ_base=peer)
    assert refused.status_code == 429 and 'Retry-After' in refused.headers


def test_statement_is_only_in_ready_and_on_currently_admitted_direct_streams(instance, monkeypatch):
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from vibe import ui_compat
    from vibe.home_statement import Statement

    config, rendezvous = instance
    path = '/api/direct/home-statement'
    rendezvous.publish(DirectEndpoint(INSTANCE_ENDPOINT, ('192.168.1.20:51234',)))
    client = app.test_client()

    def read():
        return client.get(path, base_url=ORIGIN, environ_base=REMOTE_PEER)

    assert 'home_statement' not in _offer(rendezvous)
    fields = Statement('inst_123', INSTANCE_ENDPOINT, ('A' * 43,), NOW, NOW + 86400)
    wire = fields.sign(Ed25519PrivateKey.generate())
    rendezvous.publish_statement((fields, wire), publisher=None)
    assert _post(_signed_in(config), _body()).get_json()['home_statement'] == wire
    public = read()
    assert public.status_code == 404 and public.get_json() == {'ok': False, 'error': 'not_found'}
    assert client.get(path, base_url='http://127.0.0.1:5123').status_code == 404
    peer = {'peer': 'unknown'}
    monkeypatch.setattr(ui_compat.CompatRequest, 'direct_ingress', property(lambda self: peer))
    assert read().status_code == 404
    peer['peer'] = CLIENT_ENDPOINT
    answer = read()
    assert answer.status_code == 200 and answer.get_json() == wire and 'no-store' in answer.headers['Cache-Control']
    assert client.post(path, base_url=ORIGIN, environ_base=REMOTE_PEER).status_code in (403, 405)
    from vibe import ui_server
    with monkeypatch.context() as patch:
        patch.setattr(ui_server, '_auth_ratelimit', type(ui_server._auth_ratelimit)())
        patch.setattr(ui_server, '_AUTH_RATELIMIT_MAX_PER_WINDOW', 1)
        assert read().status_code == 200
        refused = read()
        assert refused.status_code == 429 and 'Retry-After' in refused.headers
    peer['peer'] = '3' * 64
    assert read().status_code == 404 and read().get_json() == public.get_json()
    rendezvous.offer(instance_id='inst_123', hostname='alex.avibe.bot', subject='viewer',
                     client_endpoint_id=peer['peer'], session=('binding', 'session'))
    assert read().status_code == 200
    assert rendezvous.end_session('session') == 1
    assert read().status_code == 404
    _offer(rendezvous, client=peer['peer'])
    assert read().status_code == 200
    rendezvous._clock.now += 301
    assert read().status_code == 404
    _offer(rendezvous)
    peer['peer'] = CLIENT_ENDPOINT
    rendezvous.publish_statement(None, publisher=None)
    assert read().status_code == 404 and read().get_json() == public.get_json()
    rendezvous.publish_statement((fields, wire), publisher=None)
    rendezvous.publish(None)
    assert direct_rendezvous.current_home_statement() is None and 'home_statement' not in _offer(rendezvous)


def test_the_direct_ingress_never_confirms_itself(instance, monkeypatch):
    config, rendezvous = instance
    rendezvous.publish(DirectEndpoint(INSTANCE_ENDPOINT, ("192.168.1.20:51234",)))
    from vibe import ui_compat

    with monkeypatch.context() as patch:
        patch.setattr(ui_compat.CompatRequest, "direct_ingress", property(lambda self: {"peer": CLIENT_ENDPOINT}))
        answer = _confirm(app.test_client())
    assert answer.status_code == 404 and "current" not in answer.get_json()
    # Nor under any other name than the instance's own public one.
    other = _confirm(app.test_client(), origin="https://elsewhere.example")
    assert other.status_code != 200 and "current" not in (other.get_json() if other.is_json else {})
    # Nor to the computer itself: a name the gate lets through that is not the public one.
    local = app.test_client().get(
        "/api/direct/confirm?n=" + "5a" * 32 + "&p=" + direct_rendezvous.confirm_proof(bytes.fromhex("5a" * 32), INSTANCE_ENDPOINT),
        base_url="http://127.0.0.1:5123",
    )
    assert local.status_code == 404 and "current" not in local.get_json()


def test_with_remote_access_turned_off_the_answer_is_not_now(instance):
    config, rendezvous = instance
    rendezvous.publish(DirectEndpoint(INSTANCE_ENDPOINT, ("192.168.1.20:51234",)))  # not withdrawn yet
    assert _confirm(app.test_client()).get_json() == {"current": True}
    config.remote_access.vibe_cloud.enabled = False
    config.save()
    answer = _confirm(app.test_client())
    assert answer.status_code == 503 and "current" not in answer.get_json()


def test_an_address_over_its_budget_costs_a_counter_and_reads_no_configuration(instance, monkeypatch):
    from vibe import ui_server

    config, rendezvous = instance
    rendezvous.publish(DirectEndpoint(INSTANCE_ENDPOINT, ("192.168.1.20:51234",)))
    monkeypatch.setattr(ui_server, "_auth_rate_limited", lambda: True)
    real = ui_server._load_remote_access_config
    loads = []

    def counted(*args, **kwargs):
        loads.append(kwargs)
        return real(*args, **kwargs)

    monkeypatch.setattr(ui_server, "_load_remote_access_config", counted)
    assert _confirm(app.test_client()).status_code == 429
    # The session gate reads the pairing fields for every request, from their snapshot; the route adds nothing.
    assert all(call.get("network_only") for call in loads) and len(loads) <= 1


@pytest.mark.parametrize("query", ["", "?n=" + "5a" * 32, "?n=xyz&p=" + "0" * 64, "?n=" + "5A" * 32 + "&p=" + "0" * 64,
                                   "?n=" + "5a" * 31 + "&p=" + "0" * 64])
def test_a_malformed_question_is_no_answer(instance, query):
    config, rendezvous = instance
    rendezvous.publish(DirectEndpoint(INSTANCE_ENDPOINT, ("192.168.1.20:51234",)))
    answer = app.test_client().get("/api/direct/confirm" + query, base_url=ORIGIN, environ_base=REMOTE_PEER)
    assert answer.status_code == 400 and "current" not in answer.get_json()


def test_nobody_elses_asking_costs_an_answer_and_each_address_has_its_own_budget(instance, monkeypatch):
    from vibe import ui_server

    config, rendezvous = instance
    rendezvous.publish(DirectEndpoint(INSTANCE_ENDPOINT, ("192.168.1.20:51234",)))
    monkeypatch.setattr(ui_server, "_auth_ratelimit", type(ui_server._auth_ratelimit)())
    wrong, nonce = "ab" * 32, "5a" * 32

    def ask(address, endpoint_id):
        proof = direct_rendezvous.confirm_proof(bytes.fromhex(nonce), endpoint_id)
        return app.test_client().get(f"/api/direct/confirm?n={nonce}&p={proof}", base_url=ORIGIN,
                                     environ_base={"REMOTE_ADDR": address})

    # Many addresses ask wrongly, each within its own budget: every one gets its true answer.
    # There is no budget of the whole process that they could use up.
    for i in range(1, 36):
        for _ in range(20):
            answer = ask(f"198.51.100.{i}", wrong)
            assert answer.status_code == 200 and answer.get_json() == {"current": False}
    # So the one it is for still gets his yes, and his no: the no is the answer that closes a path.
    one = REMOTE_PEER["REMOTE_ADDR"]
    assert ask(one, INSTANCE_ENDPOINT).get_json() == {"current": True}
    assert ask(one, wrong).get_json() == {"current": False}
    # One address over its own budget is refused, whatever it asks, and that is no answer.
    for _ in range(ui_server._AUTH_RATELIMIT_MAX_PER_WINDOW):
        ask("198.51.100.1", wrong)
    refused = ask("198.51.100.1", INSTANCE_ENDPOINT)
    assert refused.status_code == 429 and not refused.is_json
    assert ask(one, wrong).get_json() == {"current": False}


@pytest.fixture
def first_write(instance, caplog, monkeypatch):
    _, rv = instance
    rv.publish(DirectEndpoint(INSTANCE_ENDPOINT, ("192.168.1.20:51234",)))
    clock = _Clock()
    clock.now = 0
    monkeypatch.setattr(direct_rendezvous, "monotonic_ns", lambda: clock.now * 1_000_000)
    caplog.set_level("INFO", logger="vibe.direct_rendezvous")
    # The keys of these tests are the iPhone App's unless a test says otherwise: only its
    # link can be one from memory. Every answer given in them is given to the App.
    for key in (CLIENT_ENDPOINT, "0" * 64, *(f"{n:064x}" for n in range(1, 80))):
        rv._admissions[key] = direct_rendezvous._Admission("sub-1", 2**62, None, 0, "ios")
    admit = rv._admit
    monkeypatch.setattr(rv, "_admit", lambda key, subject, until, now, session, kind: admit(
        key, subject, until, now, session, "iphone_app"))
    return rv, clock, lambda: [m for m in caplog.messages if m.startswith("direct first_write ")]


async def _arrival(method, *, peer=CLIENT_ENDPOINT, ua=b"AvibeiOS/56.1 private", direct=True):
    from vibe.direct_ingress import DIRECT_INGRESS_SCOPE_KEY
    from vibe.ui_server import _DirectIngressLiveHostMiddleware

    scope = {"type": "websocket" if method == "WS" else "http", "method": method, "path": "/private",
             "headers": [(b"host", b"alex.avibe.bot"), (b"user-agent", ua)]}
    if direct:
        scope[DIRECT_INGRESS_SCOPE_KEY] = {"peer": peer}
    reached = []

    async def inner(request, receive, send):
        reached.append(request)

    await _DirectIngressLiveHostMiddleware(inner)(scope, None, None)
    assert reached == [scope]


def test_first_write_names_the_request_by_its_routes_template_and_nothing_else(first_write):
    rv, clock, lines = first_write
    head = "direct first_write client=ios link=memory after_open_ms=0 asked_before_open_ms=-1 word=none word_before_write_ms=-1"
    asked = []

    def named(value):
        def route():
            asked.append(value)
            if isinstance(value, Exception):
                raise value
            return value
        return route

    # A template as the code declares it is logged as it is; the name is asked once, for the first write only.
    rv.observe_path(CLIENT_ENDPOINT, 1, 1, "open", None)
    rv.note_write(CLIENT_ENDPOINT, "ios", named("/api/vault/secrets/{name}/signing-policy"))
    rv.note_write(CLIENT_ENDPOINT, "ios", named("/api/second"))
    assert lines() == [f"{head} before_yes=yes told=none route=/api/vault/secrets/{{name}}/signing-policy rendezvous=no"]
    assert asked == ["/api/vault/secrets/{name}/signing-policy"]
    # Anything that could carry an address, a value or a second line is one fixed word.
    for ordinal, bad in enumerate(("/api/x?token=abc", "/api/a b", "/api/a\nforged=1", "", "x" * 121, 7, None,
                                   RuntimeError("no router")), start=2):
        rv.observe_path(CLIENT_ENDPOINT, 1, ordinal, "open", None)
        rv.observe_path(CLIENT_ENDPOINT, 1, ordinal - 1, "close", None)
        rv.note_write(CLIENT_ENDPOINT, "ios", named(bad))
        assert lines()[-1].endswith(" route=other rendezvous=no"), lines()[-1]
    # The App's own request, which the page's hold does not hold, is named as such.
    rv.observe_path(f"{8:064x}", 1, 1, "open", None)
    assert rv.note_write(f"{8:064x}", "ios", named("/api/direct/rendezvous")) == " route=/api/direct/rendezvous rendezvous=yes"
    assert lines()[-1].endswith(" route=/api/direct/rendezvous rendezvous=yes")
    # Without a namer the line is as it was; a write that is not a link's first gives nothing back.
    rv.observe_path(f"{9:064x}", 1, 1, "open", None)
    assert rv.note_write(f"{9:064x}", "ios") == ""
    assert " route=" not in lines()[-1]
    assert rv.note_write(f"{9:064x}", "ios", named("/api/second")) is None


async def test_the_answer_to_a_links_first_write_gets_one_line_with_its_status_only(first_write, caplog):
    from vibe.direct_ingress import DIRECT_INGRESS_SCOPE_KEY
    from vibe.ui_server import _DirectIngressLiveHostMiddleware

    rv, clock, _ = first_write
    rv.observe_path(CLIENT_ENDPOINT, 1, 1, "open", None)
    sent = []

    async def send(message):
        sent.append(message)

    async def inner(scope, receive, send):
        await send({"type": "http.response.start", "status": 403, "headers": [(b"set-cookie", b"secret=1")]})
        await send({"type": "http.response.body", "body": b"private"})
        await send({"type": "http.response.start", "status": 200, "headers": []})

    def scope():
        return {"type": "http", "method": "POST", "path": "/private", "root_path": "",
                "headers": [(b"host", b"alex.avibe.bot"), (b"user-agent", b"AvibeiOS/56.1")],
                DIRECT_INGRESS_SCOPE_KEY: {"peer": CLIENT_ENDPOINT}}

    await _DirectIngressLiveHostMiddleware(inner)(scope(), None, send)
    answered = [m for m in caplog.messages if m.startswith("direct first_write answered ")]
    assert len(answered) == 1 and answered[0].startswith("direct first_write answered status=403 after_ms=")
    assert answered[0].endswith(" route=none rendezvous=no")
    assert "secret" not in answered[0] and "private" not in answered[0]
    # Everything the route sent went on unchanged, and a later write of the link gets no line.
    assert [m["type"] for m in sent] == ["http.response.start", "http.response.body", "http.response.start"]
    await _DirectIngressLiveHostMiddleware(inner)(scope(), None, send)
    assert len([m for m in caplog.messages if m.startswith("direct first_write answered ")]) == 1


def test_the_declared_route_template_never_repeats_what_was_asked_for():
    from vibe.ui_server import _declared_route_template

    def scope(method, path):
        return {"type": "http", "method": method, "path": path, "root_path": "", "headers": []}

    secret = "s3cr3t-name-0123456789"
    assert (_declared_route_template(scope("POST", f"/api/vault/secrets/{secret}/signing-policy"))
            == "/api/vault/secrets/{name}/signing-policy")
    assert _declared_route_template(scope("POST", "/api/direct/rendezvous")) == "/api/direct/rendezvous"
    assert _declared_route_template(scope("POST", f"/nothing/{secret}")) == "none"
    for method, path in (("POST", f"/api/vault/secrets/{secret}/signing-policy"), ("PUT", f"/nothing/{secret}")):
        assert secret not in _declared_route_template(scope(method, path))


def test_only_the_iphone_apps_link_can_be_one_from_memory(first_write):
    rv, clock, lines = first_write
    tail = "word=none word_before_write_ms=-1"

    def kind_of(key, kind):
        rv._admissions[key].client = kind

    # The desktop app asks over its old link, lets it go 200 ms later and dials what it was
    # told: its answer lies BEFORE its last link's close. It has no memory to dial from, so
    # the link was asked for, and its refresh four minutes on is no write before the yes.
    desktop = f"{70:064x}"
    kind_of(desktop, "desktop")
    rv.observe_path(desktop, 1, 1, "open", None)
    clock.now = 1_000
    rv._first_writes.offered(desktop, direct_ingress=True)
    clock.now = 1_200
    rv.observe_path(desktop, 1, 1, "close", None)
    clock.now = 1_500
    rv.observe_path(desktop, 1, 2, "open", None)
    clock.now = 241_500
    rv.note_write(desktop, "web")
    assert lines()[-1] == f"direct first_write client=web link=asked after_open_ms=240000 asked_before_open_ms=500 {tail} before_yes=na told=same"

    # The iPhone App in the very same order: it may have dialled what it remembered, with an
    # ordinary admission, inside the 300 seconds of its last answer. That stays a link from memory.
    phone = f"{71:064x}"
    rv.observe_path(phone, 1, 1, "open", None)
    clock.now = 242_000
    rv._first_writes.offered(phone, direct_ingress=True)
    clock.now = 242_200
    rv.observe_path(phone, 1, 1, "close", None)
    clock.now = 242_500
    rv.observe_path(phone, 1, 2, "open", None)
    clock.now = 243_000
    rv.note_write(phone, "ios")
    assert lines()[-1] == f"direct first_write client=ios link=memory after_open_ms=500 asked_before_open_ms=500 {tail} before_yes=yes told=same"

    # An admission whose kind is not known, and a key with no admission at all: the line
    # calls the link neither asked nor from memory, and says nothing about the yes.
    for number, kind in ((72, "unknown"), (73, "browser"), (74, None)):
        key = f"{number:064x}"
        if kind is None:
            del rv._admissions[key]
        else:
            kind_of(key, kind)
        rv.observe_path(key, 1, 1, "open", None)
        rv.note_write(key, "ios")
        assert lines()[-1] == "direct first_write client=ios link=unknown after_open_ms=-1 asked_before_open_ms=-1 word=none word_before_write_ms=-1 before_yes=na told=none"


def _told(rv, key, generation, *, public=True):
    rv._first_writes.offered(key, direct_ingress=not public, generation=generation)


def _line(lines):
    return lines()[-1].removeprefix("direct first_write client=ios ")


def test_a_key_told_a_new_generation_dialled_what_it_was_told(first_write):
    rv, clock, lines = first_write
    phone, other = f"{60:064x}", f"{61:064x}"
    for key in (phone, other):
        rv.observe_path(key, 1, 1, "open", None)
        clock.now += 10
        _told(rv, key, "boot:1", public=False)
        clock.now += 10
        rv.observe_path(key, 1, 1, "close", None)

    # The phone comes back hours later: the remembered link opens, its request is answered
    # with a generation it was not told before, it lets that link go unused 250 ms later and
    # dials what it was told. That link was asked for, though the answer lies before the close.
    clock.now = 30_000_000
    rv.observe_path(phone, 1, 2, "open", None)
    clock.now += 800
    _told(rv, phone, "boot:2")
    clock.now += 250
    rv.observe_path(phone, 1, 2, "close", None)
    clock.now += 50
    rv.observe_path(phone, 1, 3, "open", None)
    clock.now += 1_950
    rv.note_write(phone, "ios")
    # The stay's word, given while the replaced link stood, is this link's too.
    assert _line(lines) == ("link=asked after_open_ms=1950 asked_before_open_ms=300 word=answer "
                            "word_before_write_ms=2250 before_yes=na told=new")

    # BY KEY: another phone of the same home, in the same order, was told only what it knew.
    # What the first phone was told changes nothing for it: its link is one from memory, and
    # the word its replaced link had is not carried over.
    rv.observe_path(other, 1, 2, "open", None)
    clock.now += 800
    _told(rv, other, "boot:1")
    clock.now += 250
    rv.observe_path(other, 1, 2, "close", None)
    clock.now += 50
    rv.observe_path(other, 1, 3, "open", None)
    clock.now += 100
    rv.note_write(other, "ios")
    assert _line(lines) == ("link=memory after_open_ms=100 asked_before_open_ms=300 word=none "
                            "word_before_write_ms=-1 before_yes=yes told=same")


def test_only_an_answer_before_the_opening_and_still_in_force_makes_a_link_asked(first_write):
    rv, clock, lines = first_write
    tail = "word=none word_before_write_ms=-1"

    def known(key):
        rv.observe_path(key, 1, 1, "open", None)
        clock.now += 10
        _told(rv, key, "boot:1", public=False)
        clock.now += 10
        rv.observe_path(key, 1, 1, "close", None)

    # AFTER the opening: the link was dialled from memory, whatever it is told later.
    late = f"{62:064x}"
    known(late)
    clock.now += 30_000_000
    rv.observe_path(late, 1, 2, "open", None)
    clock.now += 100
    _told(rv, late, "boot:2", public=False)
    clock.now += 100
    rv.note_write(late, "ios")
    assert _line(lines) == f"link=memory after_open_ms=200 asked_before_open_ms=30000010 {tail} before_yes=yes told=none"

    # An answer that has run out (300 s) admits nothing: a link opened after it was not dialled under it.
    stale = f"{63:064x}"
    known(stale)
    clock.now += 10
    rv.observe_path(stale, 1, 2, "open", None)
    clock.now += 10
    _told(rv, stale, "boot:2", public=False)
    clock.now += 10
    rv.observe_path(stale, 1, 2, "close", None)
    clock.now += 300_001
    rv.observe_path(stale, 1, 3, "open", None)
    rv.note_write(stale, "ios")
    assert _line(lines) == f"link=memory after_open_ms=0 asked_before_open_ms=300011 {tail} before_yes=yes told=none"

    # A key's FIRST answer here proves no change: what it was told before is not known.
    first = f"{64:064x}"
    rv.observe_path(first, 1, 1, "open", None)
    clock.now += 10
    _told(rv, first, "boot:2", public=False)
    clock.now += 10
    rv.observe_path(first, 1, 1, "close", None)
    clock.now += 10
    rv.observe_path(first, 1, 2, "open", None)
    rv.note_write(first, "ios")
    assert _line(lines) == f"link=memory after_open_ms=0 asked_before_open_ms=20 {tail} before_yes=yes told=same"


def test_an_answer_that_is_not_ready_tells_a_key_nothing(first_write, instance, monkeypatch):
    rv, clock, lines = first_write
    key = f"{65:064x}"
    rv.observe_path(key, 1, 1, "open", None)
    _told(rv, key, "boot:1", public=False)
    before = (rv._first_writes.history[key].generation, rv._first_writes.history[key].told_new)
    # A refusal and a withdrawal carry no generation to dial: nothing is noted for the key.
    for status in ("refused", "unavailable"):
        monkeypatch.setattr(rv, "_offer_locked", lambda *a, _s=status, **k: {"status": _s, "generation": "boot:9"})
        assert _offer(rv, key)["status"] == status
        assert (rv._first_writes.history[key].generation, rv._first_writes.history[key].told_new) == before


async def test_first_write_sees_only_direct_http_and_the_first_public_yes(first_write):
    rv, clock, lines = first_write
    await _arrival("POST")  # no open yet
    rv.observe_path(CLIENT_ENDPOINT, 1, 1, "open", None)
    await _arrival("POST", direct=False)
    for method in ("GET", "HEAD", "OPTIONS", "WS"):
        await _arrival(method)
    assert not lines()
    clock.now = 100
    assert _confirm(app.test_client()).get_json() == {"current": True}
    clock.now = 150
    rv.observe_path(CLIENT_ENDPOINT, 1, 1, "change", None)
    assert _confirm(app.test_client()).get_json() == {"current": True}
    clock.now = 180
    await _arrival("POST")
    await _arrival("PUT")
    # Through the ingress the line names the request by its route's template; `/private` has none.
    assert lines() == ["direct first_write client=ios link=memory after_open_ms=180 asked_before_open_ms=-1 "
                       "word=yes word_before_write_ms=80 before_yes=no told=none route=none rendezvous=no"]


async def test_first_write_counts_from_the_last_close_not_the_age_of_the_offer(first_write, instance):
    config, rv = instance
    _, clock, lines = first_write
    assert _post(_signed_in(config), _body()).get_json()["status"] == "ready"
    clock.now = 200
    rv.observe_path(CLIENT_ENDPOINT, 1, 1, "open", None)
    await _arrival("PATCH", ua=b"AvibeDesktop/3")
    clock.now = 300
    assert _confirm(app.test_client()).get_json() == {"current": True}
    clock.now = 400
    rv.observe_path(CLIENT_ENDPOINT, 1, 1, "close", None)
    clock.now = 30_000
    _offer(rv, "d" * 64)
    rv.observe_path(CLIENT_ENDPOINT, 1, 2, "open", None)
    assert _confirm(app.test_client(), CLIENT_ENDPOINT).get_json() == {"current": False}
    clock.now = 30_005
    await _arrival("DELETE", ua=b"private")
    clock.now = 30_010
    assert _confirm(app.test_client()).get_json() == {"current": True}
    await _arrival("POST")
    assert lines() == [
        "direct first_write client=desktop link=asked after_open_ms=0 asked_before_open_ms=200 "
        "word=none word_before_write_ms=-1 before_yes=na told=same route=none rendezvous=no",
        "direct first_write client=web link=memory after_open_ms=5 asked_before_open_ms=30000 "
        "word=none word_before_write_ms=-1 before_yes=yes told=none route=none rendezvous=no",
    ]


@pytest.mark.parametrize(("route", "word"), [
    ("public", "word=answer word_before_write_ms=20 before_yes=no told=none"),
    ("direct", "word=none word_before_write_ms=-1 before_yes=yes told=none"),
    ("yes-first", "word=yes word_before_write_ms=30 before_yes=no told=none"),
    ("answer-first", "word=answer word_before_write_ms=20 before_yes=no told=none"),
    ("other-peer", "word=none word_before_write_ms=-1 before_yes=yes told=none"),
])
def test_first_write_uses_the_first_public_word_for_the_open_link(first_write, instance, monkeypatch, route, word):
    from vibe import ui_compat

    config, rv = instance
    _, clock, lines = first_write
    rv.observe_path(CLIENT_ENDPOINT, 1, 1, "open", None)
    clock.now = 10
    if route == "yes-first":
        assert _confirm(app.test_client()).get_json() == {"current": True}
    clock.now = 20
    with monkeypatch.context() as patch:
        if route == "direct":
            patch.setattr(ui_compat.CompatRequest, "direct_ingress", property(lambda self: {"peer": CLIENT_ENDPOINT}))
        peer = "d" * 64 if route == "other-peer" else CLIENT_ENDPOINT
        assert _post(_signed_in(config), _body(peer)).get_json()["status"] == "ready"
    clock.now = 30
    if route == "answer-first":
        assert _confirm(app.test_client()).get_json() == {"current": True}
    clock.now = 40
    rv.note_write(CLIENT_ENDPOINT, "ios")
    assert lines() == ["direct first_write client=ios link=memory after_open_ms=40 asked_before_open_ms=-1 " + word]


def test_first_write_counts_a_yes_before_open_but_not_a_renewal_or_a_later_offer(first_write):
    from tests.test_direct_lasting_admission import _ask, _proven, _verdict

    rv, clock, lines = first_write
    _proven(rv)
    rv.observe_path(CLIENT_ENDPOINT, 1, 1, "open", None)
    clock.now = 10
    rv.observe_path(CLIENT_ENDPOINT, 1, 1, "close", None)
    clock.now = 20
    assert rv.renew_lasting(_verdict(rv, True)) == (1, 0, 0)
    assert _confirm(app.test_client()).get_json() == {"current": True}
    clock.now = 70
    rv.observe_path(CLIENT_ENDPOINT, 1, 2, "open", None)
    clock.now = 80
    _ask(rv)
    rv.note_write(CLIENT_ENDPOINT, "ios")
    assert lines() == ["direct first_write client=ios link=memory after_open_ms=10 asked_before_open_ms=70 "
                       "word=yes word_before_write_ms=60 before_yes=no told=same"]


def test_first_write_consumes_ambiguous_links_together_and_forgets_closed_links(first_write):
    rv, clock, lines = first_write
    rv.observe_path(CLIENT_ENDPOINT, 1, 1, "open", None)
    rv.observe_path(CLIENT_ENDPOINT, 1, 2, "open", None)
    rv.note_write(CLIENT_ENDPOINT, "ios")
    rv.observe_path(CLIENT_ENDPOINT, 1, 1, "close", None)
    rv.note_write(CLIENT_ENDPOINT, "ios")
    rv.observe_path(CLIENT_ENDPOINT, 1, 2, "close", None)
    clock.now = 1
    _offer(rv)
    clock.now = 3
    rv.observe_path(CLIENT_ENDPOINT, 1, 3, "open", None)
    rv.note_write(CLIENT_ENDPOINT, "ios")
    rv.observe_path(CLIENT_ENDPOINT, 1, 4, "open", None)
    rv.clear_paths()
    rv.note_write(CLIENT_ENDPOINT, "ios")
    assert lines() == [
        "direct first_write client=ios link=unknown after_open_ms=-1 asked_before_open_ms=-1 "
        "word=none word_before_write_ms=-1 before_yes=na told=none",
        "direct first_write client=ios link=asked after_open_ms=0 asked_before_open_ms=2 "
        "word=none word_before_write_ms=-1 before_yes=na told=same",
    ]


def test_first_write_without_a_close_counts_only_a_recent_offer_and_yeses_since_open(first_write):
    rv, clock, lines = first_write
    _offer(rv)
    clock.now = 300_000
    assert _confirm(app.test_client()).get_json() == {"current": True}
    clock.now += 1
    rv.observe_path(CLIENT_ENDPOINT, 1, 1, "open", None)
    rv.note_write(CLIENT_ENDPOINT, "ios")
    assert lines() == ["direct first_write client=ios link=memory after_open_ms=0 asked_before_open_ms=300001 "
                       "word=none word_before_write_ms=-1 before_yes=yes told=none"]


async def test_a_failed_first_write_diagnostic_changes_no_answer(first_write, monkeypatch):
    rv, _, lines = first_write
    rv.observe_path(CLIENT_ENDPOINT, 1, 1, "open", None)

    def broken_clock():
        raise RuntimeError("diagnostic unavailable")

    monkeypatch.setattr(direct_rendezvous, "monotonic_ns", broken_clock)
    await _arrival("POST")
    assert _confirm(app.test_client()).get_json() == {"current": True}
    assert _offer(rv)["status"] == "ready"
    assert not lines()


def test_first_write_never_treats_eviction_as_proof_of_memory(first_write):
    rv, clock, lines = first_write
    for i in range(65):
        rv.observe_path(f"{i:064x}", 1, i, "open", None)
    rv.note_write("0" * 64, "ios")
    assert not lines()
    rv.note_write(f"{1:064x}", "ios")
    assert lines() == ["direct first_write client=ios link=memory after_open_ms=0 asked_before_open_ms=-1 "
                       "word=none word_before_write_ms=-1 before_yes=yes told=none"]
    rv.clear_paths()
    for i in range(257):
        _offer(rv, f"{i:064x}")
    clock.now = 1
    rv.observe_path("0" * 64, 1, 100, "open", None)
    rv.note_write("0" * 64, "ios")
    assert lines()[1:] == ["direct first_write client=ios link=unknown after_open_ms=-1 asked_before_open_ms=-1 "
                           "word=none word_before_write_ms=-1 before_yes=na told=none"]


def test_a_ready_answer_names_the_sign_in_by_an_opaque_tag(instance):
    config, rendezvous = instance
    rendezvous.publish(DirectEndpoint(INSTANCE_ENDPOINT, ("192.168.1.20:51234",)))
    cookie = remote_session_cookie(config, "viewer@example.com", "sub-viewer", role="viewer", access_source="email")
    identity = remote_access.parse_session_identity(config, cookie)
    first = app.test_client()
    first.set_cookie(remote_access.SESSION_COOKIE_NAME, cookie, domain="alex.avibe.bot")
    tag = _post(first, _body()).get_json()["client"]["sign_in"]
    assert len(tag) == 32 and set(tag) <= set("0123456789abcdef")
    assert identity["browser_session_id"] not in tag and tag not in identity["browser_session_id"]
    # The same sign-in, the same tag; another sign-in of the same person, another.
    assert _post(first, _body("d" * 64)).get_json()["client"]["sign_in"] == tag
    assert _post(_signed_in(config), _body()).get_json()["client"]["sign_in"] != tag
    assert direct_rendezvous.sign_in_tag((identity["_device_binding"], identity["browser_session_id"])) == tag
    # Without a registered session there is none.
    assert "sign_in" not in _offer(rendezvous)["client"]


def test_before_a_transport_exists_the_answer_is_unavailable(instance):
    config, _rendezvous = instance

    response = _post(_signed_in(config), _body())

    assert response.status_code == 200
    assert response.get_json() == {
        "version": 1,
        "status": "unavailable",
        "reason": "not_running",
        "instance_id": config.remote_access.vibe_cloud.instance_id,
        "hostname": "alex.avibe.bot",
        "retry_after_seconds": 60,
    }


def test_anonymous_and_local_callers_learn_nothing(instance):
    config, rendezvous = instance
    rendezvous.publish(DirectEndpoint(INSTANCE_ENDPOINT, ("192.168.1.20:51234",)))
    anonymous = app.test_client()
    local = app.test_client()

    anonymous_response = _post(anonymous, _body())
    local_response = local.post(
        PATH,
        base_url="http://127.0.0.1:5123",
        headers=csrf_headers(local, "http://127.0.0.1:5123"),
        json=_body(),
    )

    assert anonymous_response.status_code == 401
    assert anonymous_response.get_json() == {"ok": False, "error": "remote_access_login_required"}
    assert local_response.status_code == 403
    assert local_response.get_json() == {"ok": False, "error": "remote_session_required"}
    assert rendezvous._admissions == {}


def test_request_without_the_csrf_token_is_refused(instance):
    config, rendezvous = instance
    rendezvous.publish(DirectEndpoint(INSTANCE_ENDPOINT, ("192.168.1.20:51234",)))

    response = _post(_signed_in(config), _body(), headers={"Origin": ORIGIN})

    assert response.status_code == 403
    assert rendezvous._admissions == {}


@pytest.mark.parametrize(
    "body",
    [
        _body(version=2),
        _body(client_endpoint_id="C" * 64),
        _body(client_endpoint_id="c" * 63),
        _body(client_endpoint_id="../" + "c" * 61),
        {"version": 1},
        {"client_endpoint_id": CLIENT_ENDPOINT},
        ["version", 1],
    ],
)
def test_malformed_request_is_refused(instance, body):
    config, rendezvous = instance
    rendezvous.publish(DirectEndpoint(INSTANCE_ENDPOINT, ("192.168.1.20:51234",)))

    response = _post(_signed_in(config), body)

    assert response.status_code == 400
    assert response.get_json() == {"ok": False, "error": "invalid_request"}
    assert rendezvous._admissions == {}


def test_session_on_a_custom_hostname_stays_on_the_tunnel(instance, monkeypatch):
    config, rendezvous = instance
    rendezvous.publish(DirectEndpoint(INSTANCE_ENDPOINT, ("192.168.1.20:51234",)))
    monkeypatch.setattr(remote_access, "active_hostnames", lambda config: frozenset({"workbench.example.com"}))
    client = app.test_client()
    cookie = remote_session_cookie(config, "viewer@example.com", "sub-viewer", role="viewer", access_source="email")
    client.set_cookie(remote_access.SESSION_COOKIE_NAME, cookie, domain="workbench.example.com")

    response = _post(client, _body(), origin="https://workbench.example.com")

    assert response.status_code == 200
    assert response.get_json() == {
        "version": 1,
        "status": "unavailable",
        "reason": "hostname_not_direct",
        "instance_id": config.remote_access.vibe_cloud.instance_id,
        "hostname": "alex.avibe.bot",
        "retry_after_seconds": 60,
    }
    assert rendezvous._admissions == {}
