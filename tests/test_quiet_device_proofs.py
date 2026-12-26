"""Only private observations, never sign-in authority. Supports AUTH-SETUP-147."""
import base64
import hmac
import json
import random
import sqlite3
import time
from urllib.parse import quote

import pytest
from alembic import command
from sqlalchemy import event
from sqlalchemy.engine import Engine

from storage import device_proofs, device_registry, migrations
from storage import remote_access_authorization_service as auth
from storage.db import get_cached_sqlite_engine
from storage.read_only_query import ReadOnlyQueryError, run_read_only_query
from tests.test_device_relogin import CHROME, begin_relogin, browser, held, sid_of, start
from tests.test_instance_device_registry import ORIGIN, report, sign_out
from tests.test_remote_access_vibe_cloud import _session_claims
from tests.ui_server_test_helpers import _save_config, csrf_headers
from vibe import instance_address, remote_access, ui_server

COOKIE = "__Host-avibe_device_proof"
PAGE = {"Sec-Fetch-Mode": "navigate", "Sec-Fetch-Dest": "document", **CHROME}
DESKTOP = {"User-Agent": "AvibeDesktop/1.0"}
CAPABLE = {**DESKTOP, "X-Avibe-Device-Proof": "1"}
DAY = 86400


@pytest.fixture
def cfg(tmp_path, monkeypatch):
    monkeypatch.setattr(ui_server, "_auth_rate_limited", lambda: False)
    monkeypatch.setattr(remote_access, "publish_browser_session_revoked", lambda *_: None)
    config = _save_config(tmp_path, paired=True, instance_kind="personal")
    cloud = config.remote_access.vibe_cloud
    auth.reconcile_instance_binding(instance_id=cloud.instance_id, instance_kind="personal")
    remote_access._replace_authorization_revision(config, 1)
    return config


def login(c, cfg, monkeypatch, sub="alice", role="member", *, headers=CHROME, source=None):
    asked = begin_relogin(c, cfg) if held(c) else start(c)
    claims = {"nonce": asked["nonce"][0], "email": sub + "@test.invalid", "sub": sub}
    session = _session_claims(cfg, role=role)
    session["vibe_instance_access_source"] = source or ("owner" if role == "owner" else "email")
    monkeypatch.setattr(remote_access, "exchange_oauth_code", lambda *a, **kw: {"claims": claims, "session_claims": session})
    response = c.get("/auth/callback?code=test&state=" + quote(asked["state"][0]), base_url=ORIGIN, headers=headers)
    assert response.status_code == 302 and held(c)
    return response


def get(c):
    return next((x.value for x in c._client.cookies.jar if x.name == COOKIE), None)


def page(c, headers=PAGE):
    response = c.get("/api/config", base_url=ORIGIN, headers=headers)
    assert response.status_code == 200
    return response


def rows(sql="SELECT * FROM remote_device_proofs ORDER BY rowid", params=()):
    with get_cached_sqlite_engine().connect() as conn:
        return conn.exec_driver_sql(sql, params).all()


def write(sql, params=()):
    with get_cached_sqlite_engine().begin() as conn:
        conn.exec_driver_sql(sql, params)


def counts():
    return [json.loads(r[0])["counts"] for r in rows(
        "SELECT value_json FROM state_meta WHERE key GLOB 'remote_access.device_proof.v1.counts.*'")]


def test_cookie_is_private_and_not_a_session_or_device_key(cfg, monkeypatch, caplog):
    c = browser()
    response = login(c, cfg, monkeypatch)
    header, = [h for h in response.headers.getlist("set-cookie") if h.startswith(COOKIE + "=")]
    assert set(header.lower().split("; ")[1:]) == {"httponly", "secure", "samesite=lax", "path=/", "max-age=34560000"}
    token = get(c)
    assert len(base64.urlsafe_b64decode(token + "=")) == 32
    proof, = rows()
    digest = hmac.digest(b"session-secret", b"device-proof:v1:" + token.encode(), "sha256").hex()
    assert proof.digest == digest and not proof.preexisting and proof.custody == "cookie"
    assert token not in repr(proof) and proof.email == "alice@test.invalid" and proof.access_source == "email"
    for private in (digest, token):
        assert private not in caplog.text + held(c) + response.text
    with pytest.raises(ReadOnlyQueryError, match="prohibited|not authorized"):
        run_read_only_query("SELECT digest FROM remote_device_proofs", page_request=None)
    stranger = browser()
    stranger.set_cookie(COOKIE, token, domain="alex.avibe.bot")
    assert stranger.get("/api/config", base_url=ORIGIN).status_code in (401, 403)
    sid = sid_of(cfg, held(c))

    def listing():
        return device_registry.list_devices(remote_access.device_binding(cfg), "alice", owner=False, caller=sid,
                                            now=int(time.time()))

    assert report(c, "same").status_code == 200
    before = listing()
    assert before and before[0]["kind"] == "iphone_app"
    write("DELETE FROM remote_device_proofs")
    assert listing() == before
    assert token not in repr(before) and digest not in repr(before)


def test_only_current_personal_members_and_real_owners(cfg, monkeypatch):
    for role, source in [("viewer", "email"), ("owner", "email")]:
        c = browser()
        login(c, cfg, monkeypatch, role=role, source=source)
        assert not get(c)
    cloud = cfg.remote_access.vibe_cloud
    for kind in ("organization", ""):
        cloud.instance_kind = kind
        cfg.save()
        auth.reconcile_instance_binding(instance_id=cloud.instance_id, instance_kind=kind or None)
        c = browser()
        login(c, cfg, monkeypatch)
        assert not get(c)
    assert rows() == [] and counts() == []


def test_shared_browser_and_frozen_role(cfg, monkeypatch):
    c = browser()
    login(c, cfg, monkeypatch)
    alice = get(c)
    login(c, cfg, monkeypatch, "bob")
    assert get(c) and get(c) != alice and counts() == []  # Bob's first proof.
    login(c, cfg, monkeypatch, "alice")
    assert get(c) != alice
    second = get(c)
    login(c, cfg, monkeypatch, role="owner")
    assert get(c) == second
    assert [(p.subject, p.confirmed_role, p.revoked_at) for p in rows()] == [
        ("alice", "member", None), ("bob", "member", None), ("alice", "member", None)]
    assert counts() == [{"browser": {"other": 1, "role": 1}}]


def test_desktop_opt_in_and_counts_for_returning_sign_ins(cfg, monkeypatch):
    c = browser()
    login(c, cfg, monkeypatch, headers=DESKTOP)
    page(c, {**PAGE, **DESKTOP})
    assert not get(c) and not rows()
    login(c, cfg, monkeypatch, headers=CAPABLE)
    assert get(c)
    for headers, value in [(CAPABLE, None), (CAPABLE, "?"), ({"User-Agent": "AvibeiOS/2.1"}, None), (CHROME, None)]:
        c = browser()
        if value:
            c.set_cookie(COOKIE, value, domain="alex.avibe.bot")
        login(c, cfg, monkeypatch, headers=headers)
        assert get(c) and get(c) != value
    # A browser header alone isn't a Desktop callback. A previously
    # cookie-held proof can move to app custody without a second issue.
    login(c, cfg, monkeypatch, headers={**CHROME, "X-Avibe-Device-Proof": "1"})
    old = get(c)
    assert old and rows()[-1].custody == "cookie"
    login(c, cfg, monkeypatch, headers=CAPABLE)
    assert get(c) == old and rows()[-1].custody == "app"
    write("UPDATE remote_device_proofs SET revoked_at=1")
    login(c, cfg, monkeypatch)
    assert counts() == [{"desktop_without": {"app_without": 1, "none": 1}, "desktop_with": {"unknown": 1},
                         "iphone_app": {"none": 1}, "browser": {"none": 1, "ended": 1}}]


def test_only_page_issues_for_prior_session_and_no_extra_fetch_queries(cfg, monkeypatch):
    c = browser(remote_access.make_session_cookie(cfg, "a@test.invalid", "alice", session_claims=_session_claims(cfg)))
    monkeypatch.setattr(ui_server, "_UI_STARTED_AT", int(time.time()) + 5)
    page(c, CHROME)  # warm caches

    def statements():
        observed = []

        def capture(conn, cursor, stmt, *args):
            observed.append(stmt)

        event.listen(Engine, "before_cursor_execute", capture)
        try:
            page(c, CHROME)
        finally:
            event.remove(Engine, "before_cursor_execute", capture)
        return observed

    before = statements()
    page(c, {**PAGE, "Sec-Fetch-Dest": "iframe"})
    assert not get(c) and not rows()
    page(c)
    assert get(c) and rows()[0].preexisting
    assert before and statements() == before
    assert not any("proof" in stmt for stmt in before)
    with monkeypatch.context() as patch:
        patch.setattr(device_proofs, "try_admitted_sqlite_writer", lambda: pytest.fail("redundant writer"))
        assert not any(s.startswith(COOKIE) for s in page(c).headers.getlist("set-cookie"))
    write("UPDATE remote_device_proofs SET renewed_at=renewed_at-86400,last_used_at=last_used_at-86400")
    assert any(s.startswith(COOKIE) for s in page(c).headers.getlist("set-cookie"))
    assert rows()[0].last_used_at >= int(time.time()) - 5


@pytest.mark.parametrize("action,ended", [
    ("logout", {0}), ("one_device", {0, 1}), ("own_others", {1, 2}), ("host_all", {0, 1, 2, 3}),
    ("address", {0, 2, 3}), ("unbind", {0, 1, 2, 3}), ("re_pair", {0, 1, 2, 3}),
    ("new_owner", {0, 1, 2, 3}), ("email_owner", set()), ("first_owner", set()),
    ("hand_over", set()), ("external", set()), ("expiry", set()),
    ("desktop_logout", {1}), ("keep", set()), ("keep_after_address", {0, 2, 3}),
])
def test_proof_end_scope(cfg, monkeypatch, action, ended):
    clients = [browser() for _ in range(4)]
    for i, c in enumerate(clients):
        login(c, cfg, monkeypatch, "bob" if i == 3 else "alice", "member" if i == 3 or action == "first_owner" else "owner",
              headers=CAPABLE if i == 1 else CHROME)
    a, b, expired, _ = clients
    assert [p.custody for p in rows()] == ["cookie", "app", "cookie", "cookie"]
    if action in ("one_device", "own_others"):
        assert report(a, "shared").status_code == report(b, "shared").status_code == 200
    before = [r.id for r in rows()]
    # One remote session ran out *before* the action and its row is gone.
    now = int(time.time())
    write("UPDATE remote_device_sessions SET expires_at=1 WHERE session_id=?", (sid_of(cfg, held(expired)),))
    with get_cached_sqlite_engine().begin() as conn:
        device_registry.prune(conn, now)
    binding = remote_access.device_binding(cfg)
    if action in ("address", "keep_after_address"):
        monkeypatch.setattr(instance_address, "_receipt_key", lambda: bytes(32))
        instance_address._end_sessions(instance_address._binding_from_config(cfg), "alex.avibe.bot")
    if action in ("keep", "keep_after_address", "desktop_logout"):
        old, proof = held(b), get(b)
        keep = action != "desktop_logout"
        headers = {**csrf_headers(b, ORIGIN), "X-Avibe-Device-Proof": "keep" if keep else "1"}
        assert b.post("/auth/logout", base_url=ORIGIN, headers=headers, json={}).status_code == 200
        assert held(b) is None and remote_access.parse_session_identity(cfg, old) is None
        assert get(b) == (proof if keep else None)
        if keep:
            login(b, cfg, monkeypatch, role="owner", headers=CAPABLE)
            assert get(b) == proof
    elif action == "logout":
        assert a.post("/auth/logout", base_url=ORIGIN, headers=csrf_headers(a, ORIGIN), json={}).status_code == 200
        assert not get(a)
    elif action == "one_device":
        device, = rows("SELECT device_id FROM remote_device_sessions WHERE session_id=?", (sid_of(cfg, held(a)),))
        assert sign_out(a, device[0] + "/sign-out").status_code == 200
    elif action == "own_others":
        assert sign_out(a, "sign-out-others").status_code == 200
    elif action == "host_all":
        device_registry.sign_out(binding, None, owner=True, caller=None, device_id=None, now=now, lifetime=90 * DAY)
    elif action == "unbind":
        from vibe import binding_reset, direct_certificates
        monkeypatch.setattr(remote_access, "stop", lambda _: {"ok": True})
        monkeypatch.setattr(remote_access, "_stop_direct_lifecycle_before_pairing_discard", lambda _: None)
        monkeypatch.setattr(direct_certificates, "discard_direct_certificates", lambda: None)
        # A pruned session in a no-longer-configured pairing must be covered too.
        write("UPDATE remote_device_proofs SET binding='orphan' WHERE id=?", (before[2],))
        assert binding_reset._advance(binding_reset._seal(cfg))
    elif action == "re_pair":
        device_registry.retire_binding(binding, now=now)
    elif action in ("first_owner", "new_owner", "email_owner"):
        login(browser(), cfg, monkeypatch, "carol", "owner", source="email" if action == "email_owner" else "owner")
    elif action == "hand_over":
        old, proof = held(a), get(a)
        login(a, cfg, monkeypatch, role="owner")
        assert old != held(a) and get(a) == proof and remote_access.parse_session_identity(cfg, old) is None
        assert rows("SELECT proof_id FROM remote_device_sessions WHERE session_id=?", (sid_of(cfg, held(a)),))[0][0] == before[0]
    elif action == "external":
        assert remote_access.revoke_browser_session(remote_access.parse_session_identity(cfg, held(a)))
    assert {i for i, key in enumerate(before) if key in {r.id for r in rows() if r.revoked_at}} == ended
    assert set(before).issubset({r.id for r in rows()})


def test_login_role_caps_page_and_only_a_callback_changes_owner(cfg, monkeypatch):
    for role in ("viewer", "member", "owner"):
        c = browser(remote_access.make_session_cookie(cfg, role + "@test.invalid", role,
                                                     session_claims=_session_claims(cfg, role=role)))
        # A new authorization for the same subject has a higher role.
        remote_access.make_session_cookie(cfg, role + "@test.invalid", role, session_claims=_session_claims(cfg))
        page(c)
        if role == "viewer":
            assert not get(c)
        else:
            assert get(c) and rows()[-1].confirmed_role == role
    assert len(rows()) == 2 and not any(p.revoked_at for p in rows())
    login(browser(), cfg, monkeypatch, "new_owner", "owner")
    assert [bool(r.revoked_at) for r in rows()] == [True, True, False]
    page(c)
    assert not rows()[2].revoked_at


@pytest.mark.parametrize("absent", ["session", "link"])
def test_logout_ends_presented_proof_even_without_session_link(cfg, monkeypatch, absent):
    c = browser()
    login(c, cfg, monkeypatch)
    if absent == "session":
        c._client.cookies.delete(remote_access.SESSION_COOKIE_NAME)
    else:
        write("UPDATE remote_device_sessions SET proof_id=NULL")
    assert c.post("/auth/logout", base_url=ORIGIN, headers=csrf_headers(c, ORIGIN), json={}).status_code == 200
    assert not get(c) and rows()[0].revoked_at


def test_busy_after_mandatory_writes_and_missing_table_never_break_login_or_logout(cfg, monkeypatch):
    actual = remote_access.make_session_cookie
    c = browser()
    with get_cached_sqlite_engine().connect() as locker:
        def lock(*args, **kw):
            cookie = actual(*args, **kw)
            locker.exec_driver_sql("BEGIN IMMEDIATE")
            return cookie

        with monkeypatch.context() as patch:
            patch.setattr(remote_access, "make_session_cookie", lock)
            started = time.monotonic()
            login(c, cfg, patch)
            assert locker.in_transaction() and time.monotonic() - started < 3
            assert not get(c)
    assert remote_access.parse_session_identity(cfg, held(c))
    page(c)
    assert get(c)
    write("DROP TABLE remote_device_proofs")
    other = browser()
    login(other, cfg, monkeypatch)
    assert not get(other)
    old = held(c)
    assert c.post("/auth/logout", base_url=ORIGIN, headers=csrf_headers(c, ORIGIN), json={}).status_code == 200
    assert remote_access.parse_session_identity(cfg, old) is None
    assert counts() == [{"storage": {"end_failed": 1}}]


def test_page_writer_budget(cfg, monkeypatch):
    # Measure the whole proof hook (including DB open / close) on real page
    # responses. No flaky wall-time assertions: gate the SQL work instead.
    import statistics

    c = browser(remote_access.make_session_cookie(cfg, "owner@test.invalid", "owner", session_claims=_session_claims(cfg)))
    durations, writes = [], []
    original = ui_server._observe_device_proof
    measuring = False

    def measure(*args, **kw):
        nonlocal measuring
        measuring = True
        started = time.perf_counter()
        original(*args, **kw)
        durations.append((time.perf_counter() - started) * 1000)
        measuring = False

    def count(conn, cursor, stmt, *args):
        if measuring and stmt.startswith(("INSERT", "UPDATE", "DELETE")):
            writes.append(cursor.rowcount)

    monkeypatch.setattr(ui_server, "_observe_device_proof", measure)
    event.listen(Engine, "after_cursor_execute", count)
    try:
        page(c)
        assert get(c)
        print("proof first ms/changes", round(durations[0], 3), sum(writes))
        writes.clear()
        durations.clear()
        for _ in range(12):
            page(c)
        assert len(durations) == 12 and not writes
        print("proof warm median ms", round(statistics.median(durations), 3))
        write("UPDATE remote_device_proofs SET renewed_at=1")
        writes.clear()
        page(c)
        assert writes == [1]
        print("proof renew ms/changes", round(durations[-1], 3), sum(writes))
    finally:
        event.remove(Engine, "after_cursor_execute", count)


def test_generation_and_idle_limit_and_device_cap(cfg, monkeypatch):
    c = browser()
    login(c, cfg, monkeypatch)
    old = get(c)
    write("UPDATE remote_device_proofs SET generation=generation+1")
    login(c, cfg, monkeypatch)
    assert get(c) and get(c) != old
    old = get(c)
    write("UPDATE remote_device_proofs SET last_used_at=?", (int(time.time()) - 400 * DAY,))
    login(c, cfg, monkeypatch)
    assert get(c) and get(c) != old
    assert counts() == [{"browser": {"ended": 2}}]
    # Same writer, 100 more private-window observations, no HTTP load loop.
    identity = remote_access.parse_session_identity(cfg, held(c))
    first = rows()[0].id
    write("UPDATE remote_device_proofs SET last_used_at=last_used_at-10")
    with get_cached_sqlite_engine().begin() as conn:
        for _ in range(100):
            value = device_proofs._observe(conn, cfg.remote_access.vibe_cloud, identity, None, CHROME, False, 0)
            assert value
    active = [p for p in rows() if not p.revoked_at]
    assert len(rows()) == len(active) == 100 and first not in {p.id for p in active}
    assert hmac.digest(b"session-secret", b"device-proof:v1:" + value.encode(), "sha256").hex() in {p.digest for p in active}
    # One older, known device and 99 newer sign-outs. Issuing to a new
    # browser must reclaim a sign-out, not strand the only live device.
    survivor = active[0].id
    write("UPDATE remote_device_proofs SET last_used_at=last_used_at-10 WHERE id=?", (survivor,))
    write("UPDATE remote_device_proofs SET revoked_at=? WHERE id!=?", (int(time.time()), survivor))
    login(browser(), cfg, monkeypatch)
    live = {p.id for p in rows() if p.revoked_at is None}
    assert len(rows()) == 100 and len(live) == 2 and survivor in live


def test_random_lifecycle_with_three_mutation_controls(cfg, monkeypatch):
    rng = random.Random(9971)
    clients = [browser() for _ in range(3)]
    # Independent expected rows, not the server's checks, lookup or identifiers.
    expected = {}
    issued = {}
    cloud = cfg.remote_access.vibe_cloud
    sessions = {}
    controls = set()
    app_keys = set()

    def check(observed):
        assert len(observed) == len(expected), "eligibility"
        for key, subject, binding, revoked in observed:
            assert [subject, binding] == expected[key][:2], "scope"
            assert (revoked is None) == expected[key][2], "lifetime"

    for action in ["member", "expiry", "viewer", "desktop", "keep", "address"] + rng.choices(
            ["member", "viewer", "support", "desktop", "visit", "expiry", "logout", "keep", "address", "re-pair"], k=45):
        index = rng.randrange(3) if len(controls) == 3 and action not in ("keep", "desktop") else 0
        c = clients[index]
        if action in ("member", "viewer", "support", "desktop"):
            person = rng.choice(["alice", "bob"])
            old = get(c)
            before = set(expected)
            role = {"support": "owner", "desktop": "member"}.get(action, action)
            login(c, cfg, monkeypatch, person, role, source="email", headers=CAPABLE if action == "desktop" else CHROME)
            if role == "member":
                if action == "desktop":
                    app_keys.add(get(c))
                binding = remote_access.device_binding(cfg)
                same = old and expected[old] == [person, binding, True]
                if same:
                    assert get(c) == old
                else:
                    assert get(c) and get(c) not in before
                    expected[get(c)] = [person, binding, True]
                    issued[get(c)] = cloud.session_secret
            else:
                assert get(c) == old
            sessions[index] = action
        elif action in ("re-pair", "address"):
            if action == "address":
                device_registry.sign_out(remote_access.device_binding(cfg), None, owner=True, caller=None,
                                         device_id=None, now=int(time.time()), lifetime=90 * DAY, address_change=True)
            else:
                device_registry.retire_binding(remote_access.device_binding(cfg), now=int(time.time()))
                cloud.session_secret += "z"
                cfg.save()
            for key, facts in expected.items():
                if action != "address" or key not in app_keys:
                    facts[2] = False
            sessions.clear()
            for client in clients:
                client._client.cookies.delete(remote_access.SESSION_COOKIE_NAME)
        elif index in sessions:
            if action == "visit":
                old = get(c)
                page(c)
                assert old == get(c)
            elif action == "expiry":
                write("UPDATE remote_device_sessions SET expires_at=1 WHERE session_id=?", (sid_of(cfg, held(c)),))
                with get_cached_sqlite_engine().begin() as conn:
                    device_registry.prune(conn, int(time.time()))
                c._client.cookies.delete(remote_access.SESSION_COOKIE_NAME)
                del sessions[index]
            elif action in ("logout", "keep"):
                headers = csrf_headers(c, ORIGIN)
                if action == "keep":
                    headers["X-Avibe-Device-Proof"] = "keep"
                elif get(c) in expected:
                    expected[get(c)][2] = False
                sessions.pop(index)
                assert c.post("/auth/logout", base_url=ORIGIN, headers=headers, json={}).status_code == 200
                assert not held(c)
        # Derive the independent lookup from the private cookie, not the link left on the SID.
        keys = {hmac.digest(cloud_secret.encode(), b"device-proof:v1:" + key.encode(), "sha256").hex(): key
                for key, cloud_secret in issued.items()}
        observed = [(keys[p.digest], p.subject, p.binding, p.revoked_at) for p in rows()]
        check(observed)
        # Feed the oracle three intentionally wrong outcomes at the real transitions.
        if action in ("member", "expiry", "viewer") and action not in controls:
            key, person, binding, _ = observed[0]
            mutant = {"member": [(key, "someone-else", binding, None)],
                      "expiry": [(key, person, binding, 1)], "viewer": observed + observed}[action]
            with pytest.raises(AssertionError, match={"member": "scope", "expiry": "lifetime", "viewer": "eligibility"}[action]):
                check(mutant)
            controls.add(action)
    assert controls == {"member", "expiry", "viewer"}


@pytest.mark.no_sqlite_template
def test_additive_upgrade_old_writer_and_upgrade_again(tmp_path):
    path = tmp_path / "fixture.sqlite"
    head = "20261225_0146"
    prev = migrations._script_directory(migrations.alembic_config(path)).get_revision(head).down_revision
    migrations.run_migrations(path, revision=prev)
    old_insert = ("INSERT INTO remote_device_sessions(session_id,binding,subject,email,login_role,device_id,identity_source,"
                  "kind,signed_in_at,last_active_at,cookie_exp,expires_at) VALUES(?, 'b','u','e','member','d','session',"
                  "'browser',1,1,2,3)")
    with sqlite3.connect(path) as db:
        db.execute(old_insert, ("before",))
    migrations.run_migrations(path, revision=head)
    with sqlite3.connect(path) as db:
        db.execute("INSERT INTO remote_device_proofs VALUES('p','stub','b',1,'u','e','member','email','browser',"
                   "NULL,'cookie',1,1,1,1,NULL)")
    command.downgrade(migrations.alembic_config(path), prev)
    with sqlite3.connect(path) as db:
        db.execute(old_insert, ("after",))
    migrations.run_migrations(path, revision=head)
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT proof_id FROM remote_device_sessions").fetchall() == [(None,), (None,)]
        assert db.execute("SELECT preexisting FROM remote_device_proofs").fetchall() == [(1,)]


@pytest.mark.parametrize("failure", ["ABORT", "ROLLBACK", "count_rollback"])
def test_a_lost_transaction_is_never_reported_as_a_sign_out(cfg, monkeypatch, failure):
    """Ending a proof may fail alone. If SQLite dropped the whole transaction with it, the tombstone is gone too:
    a copied cookie would open the Avibe again after a sign-out that said ok."""
    c = browser()
    login(c, cfg, monkeypatch)
    copied = held(c)
    if failure == "count_rollback":
        write("CREATE TRIGGER lose_count BEFORE INSERT ON state_meta "
              "WHEN NEW.key GLOB 'remote_access.device_proof.v1.counts.*' BEGIN SELECT RAISE(ROLLBACK, 'disk trouble'); END")
    mode = 'ABORT' if failure == 'count_rollback' else failure
    write("CREATE TRIGGER lose BEFORE UPDATE ON remote_device_proofs WHEN NEW.revoked_at IS NOT NULL "
          f"BEGIN SELECT RAISE({mode}, 'disk trouble'); END")
    response = c.post("/auth/logout", base_url=ORIGIN, headers=csrf_headers(c, ORIGIN))
    write("DROP TRIGGER lose")
    thief = browser()
    thief.set_cookie(remote_access.SESSION_COOKIE_NAME, copied, domain="alex.avibe.bot")
    if failure == "ABORT":
        assert response.status_code == 200
        assert thief.get("/api/config", base_url=ORIGIN).status_code == 401
    else:
        assert response.status_code == 503 and not response.get_json()["ok"]
        assert rows("SELECT 1 FROM remote_device_sessions")  # still listed, so it can be signed out again
