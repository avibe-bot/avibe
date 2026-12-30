"""A damaged binding gets the same Avibe back by signing in, without being cleared first."""
import ipaddress
import json
import time
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy import insert, select

from config import paths
from config.v2_config import V2Config
from storage import device_registry, models
from storage.db import get_cached_sqlite_engine
from tests.test_device_health_consent import phones as phones
from tests.test_instance_device_registry import install as install, login
from tests.test_pairing_recovery import _response, pairing_host as pairing_host
from tests.test_personal_claims import claim_peer as claim_peer
from tests.test_system_secrets import custody as custody
from vibe.account_session_revoke import pairing_epoch
from vibe import (binding_reset, browser_channel_identity as browser, desktop_local_instance as local, instance_address,
                  personal_claims as claims, remote_access, system_secrets as system)


def _cloud():
    return V2Config.load().remote_access.vibe_cloud


def _state():
    system.invalidate_remote_access_cache()
    return system.resolve_remote_access(V2Config.load())[1].state


def _grants(peer, *, seen="inst_A", issued="inst_A"):
    """What avibe.bot answers once the owner has signed in and typed the name."""
    place = {"replaces": {"computer": "MacBook Pro"}}
    first = {"status": "granted", "account": peer.account, "hostname": peer.hostname, **place, **({"instance_id": seen} if seen else {})}
    key = {"status": "redeemed", "account": peer.account, **place,
           "instance": {"id": issued, "hostname": peer.hostname, "slug": "fixture-app", "public_url": "https://" + peer.hostname},
           "pairing": {"pairing_key": "vrp_again", "expires_at": peer.expiry, "plain": True}}
    peer.outcomes += [(200, first, None), (200, key, None)]


@pytest.fixture
def damaged(claim_peer, custody, monkeypatch):
    monkeypatch.setenv("AVIBE_REMOTE_LOGIN", "1")
    monkeypatch.setattr(claims, "sign_in_claims", claims.SignInClaims())
    answer = SimpleNamespace(body=_response(), sent=[])

    def redeem(_url, payload, **_how):
        answer.sent.append(payload)
        if isinstance(answer.body, Exception):
            raise answer.body
        return answer.body

    monkeypatch.setattr(remote_access, "_json_request", redeem)
    monkeypatch.setattr(system, "REMOTE_ACCESS_SEALING_ENABLED", False)  # Bound in plain text; sealed below, by hand.
    assert remote_access.pair("vrp_before", "https://avibe.bot")["ok"]
    config = V2Config.load()
    config.remote_access.vibe_cloud.optimization_profile = "low_latency"
    config.save()
    installation, before = local.ensure_installation_id(), remote_access.device_binding(config)
    cookie = remote_access.make_session_cookie(V2Config.load(), "actual@fixture.test", "owner-id", session_claims={
        "vibe_instance_id": "inst_A", "vibe_instance_role": "owner", "vibe_instance_access_source": "owner",
        "vibe_instance_authorization_revision": 1})
    now = int(time.time())
    with get_cached_sqlite_engine().begin() as conn:
        conn.execute(insert(models.remote_access_authorizations).values(_row(models.remote_access_authorizations, instance_id="inst_A")))
        conn.execute(insert(models.remote_device_sessions).values(_row(
            models.remote_device_sessions, binding=before, subject="owner-id", session_id="a" * 32, cookie_exp=now + 9999)))
        conn.execute(insert(models.device_health_links).values(_row(
            models.device_health_links, binding=before, subject="owner-id", linked_at=now, code_hash=None, cleanup_pending=None)))
    # As on every computer in use: avibe.bot has told it about its address. And as after a restart: nothing is remembered.
    instance_address._update_state("inst_A", lambda state: state.update(generation=3, generation_hostname="fixture.avibe.bot"))
    monkeypatch.setattr(instance_address, "_BINDING_CACHE", None)
    store = system.SystemSecretStore(allow_remote_access_sealing=True)
    store.put_and_commit({item.key: getattr(_cloud(), item.field) for item in system.REMOTE_FIELDS})
    secret, epoch = system.require_remote_access(V2Config.load()).session_secret, pairing_epoch(V2Config.load())
    envelopes = {path: path.read_bytes() for path in (store.root / "remote.vibe_cloud").iterdir()}
    for envelope in envelopes:
        envelope.unlink()
    assert _state() == "needs_reentry"
    answer.sent.clear()
    return SimpleNamespace(peer=claim_peer, answer=answer, binding=before, installation=installation,
                           settings=paths.get_config_path().read_bytes(), secret=secret, epoch=epoch, cookie=cookie,
                           back=lambda: [path.write_bytes(content) for path, content in envelopes.items()] and None)


def _row(table, **known):
    """A row of the real table: what it needs and the test does not care about is filled by its type."""
    values = dict(known)
    for column in table.columns:
        if column.name not in values and not column.nullable and column.default is None and column.server_default is None:
            if not (column.primary_key and column.autoincrement is True):
                values[column.name] = 0 if column.type.python_type in (int, float, bool) else "x"
    return values


def _run(**how):
    flow = claims._Flow("login", "en", damaged=True, **how)
    flow.run()
    return flow.view


def _untouched(damaged):
    assert paths.get_config_path().read_bytes() == damaged.settings and local._installation_id() == damaged.installation
    assert _state() == "needs_reentry" and not damaged.answer.sent
    with get_cached_sqlite_engine().connect() as conn:
        assert not device_registry.binding_retired(conn, damaged.binding)


@pytest.mark.parametrize("sealing", [True, False])
@pytest.mark.parametrize("enabled", [True, False])
def test_the_same_avibe_comes_back_and_only_the_sign_ins_are_new(damaged, monkeypatch, sealing, enabled):
    monkeypatch.setattr(system, "REMOTE_ACCESS_SEALING_ENABLED", sealing)
    config = V2Config.load()
    config.remote_access.vibe_cloud.enabled = enabled
    config.save()
    _grants(damaged.peer)

    view = _run()

    assert view["state"] == "bound" and view["health_reconnect"] is True, view
    cloud = _cloud()
    assert (cloud.instance_id, cloud.public_url, cloud.enabled) == ("inst_A", "https://fixture.avibe.bot", enabled)
    assert _state() == "ok" and cloud.has_sealed_credentials() is sealing and cloud.optimization_profile == "low_latency"
    assert system.require_remote_access(V2Config.load()).instance_secret == "fixture-secret-inst_A"
    assert local._installation_id() == damaged.installation and not remote_access._pending_pairing_path().exists()
    assert [call["pairing_key"] for call in damaged.answer.sent] == ["vrp_again"]
    with get_cached_sqlite_engine().connect() as conn:
        assert conn.scalar(select(models.remote_access_authorizations.c.instance_id)) == "inst_A"  # Who can open it.
        assert conn.scalar(select(models.remote_device_sessions.c.session_id)) is None
        assert device_registry.binding_retired(conn, damaged.binding)
        assert not device_registry.binding_retired(conn, remote_access.device_binding(V2Config.load()))


@pytest.mark.parametrize("seen", ["inst_B", ""])
def test_another_avibe_is_refused_before_anything_is_accepted(damaged, seen):
    """An avibe.bot that does not say which one it gives is refused as well."""
    _grants(damaged.peer, seen=seen)
    del damaged.peer.outcomes[1]

    assert _run()["code"] == "other_avibe"

    assert damaged.peer.decisions == ["decline"]
    _untouched(damaged)


def test_a_key_for_another_avibe_is_never_redeemed(damaged):
    _grants(damaged.peer, issued="inst_B")

    assert _run()["state"] == "error"
    _untouched(damaged)


def test_a_person_at_a_terminal_is_still_asked(damaged):
    _grants(damaged.peer)
    del damaged.peer.outcomes[1]
    asked = []

    view = _run(confirm=lambda *who, **more: asked.append((who, more)) or False)

    assert view["code"] == "declined" and asked[0][1] == {"replaces": "MacBook Pro"}
    _untouched(damaged)


def _change_under_way(phase="intent"):
    instance_address._save_state({**instance_address._load_state("inst_A"), "journal": {"origin": "local", "phase": phase}})


def test_a_change_of_the_address_under_way_holds_it_up_but_not_the_clearing(damaged, monkeypatch):
    monkeypatch.setattr("storage.mobile_store.has_synced_health_data", lambda: False)
    _change_under_way()

    assert _run()["code"] == "operation_in_progress" and not damaged.peer.calls
    assert binding_reset.damaged_snapshot()["instance"] == "inst_A"
    _untouched(damaged)


def test_clearing_works_on_a_computer_that_knows_its_address(damaged, monkeypatch):
    monkeypatch.setattr("storage.mobile_store.has_synced_health_data", lambda: False)
    monkeypatch.setattr(remote_access, "stop", lambda *_a: {"ok": True})
    monkeypatch.setattr(remote_access, "_stop_direct_lifecycle_before_pairing_discard", lambda *_a: None)
    _change_under_way()

    assert binding_reset.reset_damaged(binding_reset.damaged_snapshot()) == {"state": "unpaired"}
    assert not _cloud().instance_id and not instance_address._state_path().exists()


def test_the_overview_never_asks_a_running_sign_in_under_the_config_lock(damaged, monkeypatch):
    """The sign-in takes the config lock while it holds its own: the other order would stop both for good."""
    from config.v2_config import config_file_locked

    monkeypatch.setattr(claims.SignInClaims, "attempt", lambda _self: {"locked": config_file_locked()})
    assert claims.rebind_claims.overview()["attempt"] == {"locked": False}


def test_a_binding_that_can_be_opened_again_is_not_replaced(damaged, monkeypatch):
    """The key file came back from a backup while he was signing in, a moment after it was last looked at."""
    _grants(damaged.peer)
    monkeypatch.setattr(remote_access, "_pairing_local_write_preflight", damaged.back)

    assert _run()["code"] == "local_binding_changed" and not damaged.answer.sent
    assert paths.get_config_path().read_bytes() == damaged.settings and _state() == "ok"


def test_a_key_file_that_comes_back_too_late_does_not_stop_the_new_binding(damaged, monkeypatch):
    """The key is redeemed: avibe.bot has ended the old credentials, whether they can be opened again or not."""
    _grants(damaged.peer)
    redeem = remote_access._json_request
    monkeypatch.setattr(remote_access, "_json_request", lambda *a, **k: (damaged.back(), system.invalidate_remote_access_cache()) and redeem(*a, **k))

    assert _run()["state"] == "bound" and _state() == "ok"
    assert system.require_remote_access(V2Config.load()).session_secret != damaged.secret


def test_a_lost_answer_leaves_both_ways_open(damaged, monkeypatch):
    monkeypatch.setattr("storage.mobile_store.has_synced_health_data", lambda: False)
    _grants(damaged.peer)
    damaged.answer.body = OSError("cut off")
    claim = claims.sign_in_claims.start("zh")["claim_id"]
    until = time.monotonic() + 10
    while (ended := claims.sign_in_claims.state(claim))["state"] not in ("error", "bound"):
        assert time.monotonic() < until
        time.sleep(0.01)
    assert ended["code"] == "fresh_claim_required" and _state() == "needs_reentry"
    monkeypatch.setattr(claims, "sign_in_claims", claims.SignInClaims())
    assert claims.sign_in_claims.state(claim)["code"] == "fresh_claim_required"  # After a restart too.
    assert paths.get_config_path().read_bytes() == damaged.settings

    overview = claims.rebind_claims.overview()
    assert overview["can_sign_in"] and overview["next_action"] == "confirm_as_new"
    assert binding_reset.damaged_snapshot()["instance"] == "inst_A"

    damaged.answer.body = _response()
    _grants(damaged.peer)
    assert _run()["state"] == "bound" and _state() == "ok"


@pytest.mark.parametrize("channel,key", [("f" * 64, None), (None, "9" * 64)])
def test_nothing_stays_filed_under_a_binding_without_sessions(damaged, monkeypatch, channel, key):
    """All sign-ins had run out. What else was filed under the old name is retired all the same."""
    from storage import browser_channel_lifecycle as lifecycle

    with get_cached_sqlite_engine().begin() as conn:
        conn.execute(models.remote_device_sessions.delete())
        conn.execute(insert(models.remote_account_refs).values(_row(models.remote_account_refs, cookie_binding=damaged.binding)))
        conn.execute(insert(models.remote_device_push_links).values(_row(models.remote_device_push_links, binding="c" * 64)))
        lifecycle._write(conn, lifecycle.Transition("d" * 32, "on", ("inst_A", "e" * 64, channel or damaged.epoch)))
    monkeypatch.setattr(browser, "_read_key", lambda: {"active": {"pairing_epoch": key or damaged.epoch}})
    with get_cached_sqlite_engine().begin() as conn:
        columns = conn.exec_driver_sql("SELECT name, type FROM pragma_table_info('remote_device_proofs') WHERE \"notnull\"").all()
        conn.exec_driver_sql(f"INSERT INTO remote_device_proofs ({', '.join(name for name, _ in columns)}) VALUES ("
                             + ", ".join("7" if kind == "INTEGER" else "'x'" for _, kind in columns) + ")")
    _grants(damaged.peer)

    assert _run()["state"] == "bound"

    with get_cached_sqlite_engine().connect() as conn:
        assert all(device_registry.binding_retired(conn, name) for name in (damaged.binding, "c" * 64, "e" * 64))
        # Otherwise the browser key made under the old pairing would stand in the way of a new one for good.
        assert device_registry.pairing_retired(conn, epoch=channel or key)
        assert pairing_epoch(V2Config.load()) == damaged.epoch and not device_registry.pairing_retired(conn, epoch=damaged.epoch)
        assert conn.scalar(select(models.remote_account_refs)) is None and conn.scalar(select(models.remote_device_push_links)) is None
        assert conn.exec_driver_sql("SELECT count(*) FROM remote_device_proofs WHERE revoked_at IS NULL").scalar() == 0
        assert lifecycle.read(conn).phase == "off"


@pytest.mark.parametrize("settled", [True, False])
def test_notifications_at_this_computer_go_on_where_its_last_binding_is_proved(damaged, monkeypatch, settled):
    """The damaged binding cannot say which one it was. A receipt that a listener has attested can."""
    from storage import web_push_cutover as cutover

    monkeypatch.setattr(system, "REMOTE_ACCESS_SEALING_ENABLED", False)
    receipt = {"version": 2, "stamp": "a" * 64, "generation": "b" * 64, "origins": [], "peers": []}
    with get_cached_sqlite_engine().begin() as conn:
        conn.execute(insert(models.web_push_subscriptions).values(_row(models.web_push_subscriptions, user_key="local", enabled=1)))
        cutover._put(conn, receipt if settled else {"version": 2, "pending": receipt, "carry_to": None})
    _grants(damaged.peer)

    with cutover.listener_publications():
        assert _run()["state"] == "bound"

    with get_cached_sqlite_engine().connect() as conn:
        assert conn.scalar(select(models.web_push_subscriptions.c.enabled)) == int(settled)


@pytest.mark.parametrize("sealing", [True, False])
@pytest.mark.parametrize("killed", ["before the settings are saved", "after they are saved"])
def test_a_crash_after_the_key_was_spent_ends_with_the_avibe_back(damaged, monkeypatch, killed, sealing):
    monkeypatch.setattr(system, "REMOTE_ACCESS_SEALING_ENABLED", sealing)
    _grants(damaged.peer)
    saved = killed == "after they are saved"
    where = "_transition_instance_binding" if saved else "_config_for_pairing_record"
    with monkeypatch.context() as crash:
        crash.setattr(remote_access, where, lambda *_a, **_k: (_ for _ in ()).throw(SystemExit("killed")))
        with pytest.raises(SystemExit):
            _run()
    assert _state() == ("ok" if saved else "needs_reentry") and _cloud().instance_id == "inst_A"

    record, error = remote_access._read_pending_pairing_record()
    assert not error and record["phase"] == "redeemed"
    assert remote_access.pending_pairing_status(V2Config.load()) == {"phase": "redeemed", "can_resume": True}
    assert remote_access._persist_pairing(None, device_name="x", operation_id=record["operation_id"])["ok"]
    assert _state() == "ok" and len(damaged.answer.sent) == 1 and not remote_access._pending_pairing_path().exists()
    assert claims.rebind_claims.overview()["binding_state"] == "bound"


@pytest.mark.parametrize("size,stays", [(5, False), (0, False), (32, True)])
def test_a_key_file_cut_short_does_not_stand_in_the_way(damaged, monkeypatch, size, stays):
    monkeypatch.setattr(system, "REMOTE_ACCESS_SEALING_ENABLED", True)
    key = system.remote_key_home() / "machine.key"
    key.parent.mkdir(parents=True, exist_ok=True)
    key.write_bytes(b"k" * size)
    _grants(damaged.peer)

    assert _run()["state"] == "bound" and key.exists() is stays


def test_a_pairing_key_still_does_not_replace_a_damaged_binding(damaged):
    assert not remote_access.pair("vrp_by_hand", "https://avibe.bot")["ok"]
    _untouched(damaged)


def test_a_binding_damaged_twice_is_healed_twice(damaged):
    """In one and the same process: the first sign-in that has ended says nothing about the second."""
    claim = None
    for again in (False, True):
        if again:
            store = system.SystemSecretStore(allow_remote_access_sealing=True)
            store.put_and_commit({item.key: getattr(system.require_remote_access(V2Config.load()), item.field) for item in system.REMOTE_FIELDS})
            for envelope in (store.root / "remote.vibe_cloud").iterdir():
                envelope.unlink()
            assert _state() == "needs_reentry"
            with pytest.raises(claims.ClaimError, match="claim_unavailable"):
                claims.sign_in_claims.state(claim)
        overview = claims.rebind_claims.overview()
        assert overview["can_sign_in"] and overview["attempt"] is None
        _grants(damaged.peer)
        claim = claims.sign_in_claims.start("zh")["claim_id"]
        until = time.monotonic() + 10
        while claims.sign_in_claims._flow.view["state"] not in ("bound", "error", "declined"):
            assert time.monotonic() < until
            time.sleep(0.01)
        assert claims.sign_in_claims.state(claim)["state"] == "bound" and _state() == "ok"


def test_a_computer_that_is_not_damaged_has_no_such_way(damaged):
    _grants(damaged.peer)
    assert _run()["state"] == "bound"
    calls = len(damaged.peer.calls)

    assert _run()["code"] == "local_binding_changed" and len(damaged.peer.calls) == calls


def test_asleep_nothing_offers_it(damaged, monkeypatch):
    monkeypatch.delenv("AVIBE_REMOTE_LOGIN")

    assert claims.rebind_claims.overview()["can_sign_in"] is False
    with pytest.raises(claims.ClaimError, match="sign_in_unavailable"):
        claims.sign_in_claims.start("zh")
    assert not damaged.peer.calls
    _untouched(damaged)


def test_who_left_the_page_finds_the_link_again(damaged, monkeypatch):
    """The claim waits for him while avibe.bot has no answer yet."""
    import threading

    go_on = threading.Event()
    monkeypatch.setattr(claims._Flow, "_wait", lambda _flow, _delay, **_how: go_on.wait(5))
    _grants(damaged.peer)
    started = claims.sign_in_claims.start("zh")
    try:
        attempt = claims.rebind_claims.overview()["attempt"]
        assert attempt["state"] == "pending" and (attempt["claim_id"], attempt["user_url"]) == (started["claim_id"], started["user_url"])
        with pytest.raises(claims.ClaimError, match="claim_in_progress") as again:
            claims.sign_in_claims.start("zh")
        assert again.value.claim_id == started["claim_id"]
        assert claims.sign_in_claims.cancel(started["claim_id"])["state"] == "cancelling"
    finally:
        go_on.set()
    until = time.monotonic() + 10
    while claims.sign_in_claims.state(started["claim_id"])["state"] != "declined":
        assert time.monotonic() < until
        time.sleep(0.01)
    assert claims.rebind_claims.overview()["attempt"] is None and "user_url" not in claims.sign_in_claims.state(started["claim_id"])
    _untouched(damaged)


@pytest.mark.asyncio
async def test_the_page_at_this_computer_starts_it_and_reads_how_it_ends(damaged):
    from vibe import ui_server

    origin, route = "http://127.0.0.1:5123", "/api/remote-access/rebind/sign-in"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=ui_server.app), base_url=origin) as client:
        assert (await client.get("/api/remote-access/rebind")).json()["can_sign_in"] is True
        assert (await client.post(route, json={"locale": "zh"})).status_code == 403
        assert not damaged.peer.calls
        client.cookies.set(ui_server.CSRF_COOKIE_NAME, "token")
        headers = {"Origin": origin, ui_server.CSRF_HEADER_NAME: "token"}
        for wrong in ({**headers, "Origin": "https://elsewhere.test"}, {**headers, "X-Avibe-Delegated-Caller": "1"},
                      {**headers, "X-Forwarded-For": "203.0.113.9", "X-Forwarded-Host": "fixture.avibe.bot"}):
            assert (await client.post(route, json={"locale": "zh"}, headers=wrong)).status_code == 403
        _grants(damaged.peer)
        started = await client.post(route, json={"locale": "zh"}, headers=headers)
        assert started.status_code == 201 and started.json()["user_url"] == "https://avibe.bot/connect/" + damaged.peer.code
        assert damaged.installation not in started.text
        until = time.monotonic() + 10
        while (ended := (await client.get(route + "/" + started.json()["claim_id"])).json())["state"] not in ("bound", "error", "declined"):
            assert time.monotonic() < until
            time.sleep(0.01)
        assert ended["state"] == "bound" and ended["health_reconnect"] is True, ended
        assert (await client.get("/api/remote-access/rebind")).json()["binding_state"] == "bound"
    assert json.loads(paths.get_config_path().read_bytes())["remote_access"]["vibe_cloud"]["instance_id"] == "inst_A"


# ── A home that has been lived in: a phone with Health, a browser with notifications, an address ──────────────────


@pytest.fixture
def at_avibe_bot(custody, install):
    """Before anything is filed under this binding: it is one of avibe.bot."""
    install.remote_access.vibe_cloud.backend_url = "https://avibe.bot"
    return install


@pytest.fixture
def lived_in(at_avibe_bot, phones, monkeypatch):
    from tests.test_personal_claims import Peer

    monkeypatch.setenv("AVIBE_REMOTE_LOGIN", "1")
    cloud, (store, add) = at_avibe_bot.remote_access.vibe_cloud, phones
    phone = add("owner", "alpha").enroll()
    phone.upload(phone.setup(["steps"])[2], 1, ["steps"])
    cookie = login(at_avibe_bot, "owner", "owner")
    with get_cached_sqlite_engine().begin() as conn:
        conn.execute(insert(models.web_push_subscriptions).values(_row(
            models.web_push_subscriptions, user_key="remote:owner", endpoint="https://push.test/old", enabled=1)))
    host = cloud.public_url.removeprefix("https://")
    instance_address._update_state(cloud.instance_id, lambda state: state.update(generation=3, generation_hostname=host))
    monkeypatch.setattr(instance_address, "_BINDING_CACHE", None)

    peer = Peer()
    peer.account, peer.hostname = {"subject": "owner", "email": "owner@test.invalid"}, host
    monkeypatch.setattr(remote_access, "_validated_backend_connection", peer.connection)
    monkeypatch.setattr(remote_access, "_validated_backend_proxy_url", lambda _: None)
    monkeypatch.setattr(remote_access, "_resolve_pairing_backend_addresses", lambda *_a: (ipaddress.ip_address("93.184.216.34"),))
    monkeypatch.setattr(remote_access, "_report_runtime_status_async", lambda *_a, **_k: None)
    monkeypatch.setattr(claims._Flow, "_wait", lambda *_a, **_k: None)
    monkeypatch.setattr(remote_access, "_json_request", lambda *_a, **_k: {
        **_response(cloud.instance_id), "public_url": cloud.public_url, "redirect_uri": cloud.public_url + "/auth/callback"})

    sealed = system.SystemSecretStore(allow_remote_access_sealing=True)
    sealed.put_and_commit({item.key: getattr(_cloud(), item.field) for item in system.REMOTE_FIELDS})
    for envelope in (sealed.root / "remote.vibe_cloud").iterdir():
        envelope.unlink()
    assert _state() == "needs_reentry"
    return SimpleNamespace(peer=peer, phone=phone, cookie=cookie, instance=cloud.instance_id, store=store, days=_days(store))


def _days(store):
    with store.transaction(read_only=True) as db:
        return [tuple(row) for row in db.execute("SELECT metric, day, item FROM health_days ORDER BY metric, day")]


@pytest.mark.parametrize("killed", [
    None, "storage.device_registry.retire_every_binding", "vibe.remote_access._config_for_pairing_record",
    "vibe.remote_access._transition_instance_binding",
], ids=["never", "before the devices are retired", "between that and the settings", "after the settings"])
def test_after_it_nothing_of_the_old_binding_is_let_in_and_the_days_are_there(lived_in, monkeypatch, killed):
    from core.mobile_health_contract import MobileError
    from storage import device_health_retirement, web_push_service
    from storage.device_cutover import open_paired_source

    assert lived_in.days
    _grants(lived_in.peer, seen=lived_in.instance, issued=lived_in.instance)
    if killed:
        with monkeypatch.context() as crash:
            crash.setattr(killed, lambda *_a, **_k: (_ for _ in ()).throw(SystemExit("killed")))
            with pytest.raises(SystemExit):
                _run()
        record, _ = remote_access._read_pending_pairing_record()
        assert remote_access._persist_pairing(None, device_name="x", operation_id=record["operation_id"])["ok"]
    else:
        assert _run()["state"] == "bound"

    config = V2Config.load()
    assert _state() == "ok" and config.remote_access.vibe_cloud.instance_id == lived_in.instance
    assert claims.rebind_claims.overview()["binding_state"] == "bound" and not remote_access._pending_pairing_path().exists()
    assert remote_access.parse_session_identity(config, lived_in.cookie) is None
    with pytest.raises(MobileError):
        lived_in.phone.claim()
    with get_cached_sqlite_engine().connect() as conn:
        assert not web_push_service.list_enabled(conn) and not device_registry.binding_retired(conn, remote_access.device_binding(config))
    # What the service does within a minute: it ends the phone's link in the private store, and clears what is another owner's.
    assert device_health_retirement.finish_cleanup(open_source=open_paired_source) is False
    lived_in.store.retire_other_identities(instance=lived_in.instance, owner="owner@test.invalid", owner_subject="owner", expected_device=None)
    with lived_in.store.transaction(read_only=True) as db:
        assert db.execute("SELECT count(*) FROM devices WHERE revoked_at IS NULL").fetchone()[0] == 0
    assert _days(lived_in.store) == lived_in.days
