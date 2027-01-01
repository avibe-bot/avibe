"""「New devices need my confirmation」: a new device waits without a session until a known one, or this computer, says yes."""

import os
import time

import pytest
from sqlalchemy import select

from storage import device_guard, known_devices
from storage.db import get_cached_sqlite_engine
from storage.importer import ensure_sqlite_state
from storage.models import device_activity_events, remote_device_sessions, remote_known_devices, remote_new_device_mails, state_meta
from tests.test_instance_device_registry import ORIGIN, install, listing, login, report, sign_out  # noqa: F401 - install is a fixture
from tests.test_known_devices import DAY, ask, due_now, fresh, kinds, lapse, new_browser, owed, rows, run_notices, sign_in as whole_sign_in  # noqa: F401
from tests.test_remote_access_vibe_cloud import _session_claims
from tests.ui_server_test_helpers import csrf_headers
from vibe import new_device_notices, remote_access, remote_allow, ui_server

HERE = "http://127.0.0.1:5123"


def sign_in(monkeypatch, config, browser, subject="owner", *, role="owner", source="owner", **more):
    monkeypatch.setattr("tests.test_known_devices._session_claims",
                        lambda cfg, role=role: {**_session_claims(cfg, role=role), "vibe_instance_access_source": source})
    return whole_sign_in(monkeypatch, config, browser, subject, role=role, **more)


def put_guard(browser, on, base=ORIGIN, **more):
    return browser.put("/api/devices/guard", base_url=base, headers=csrf_headers(browser, base), json={"on": on, **more})


def turn(browser, on=True, **more):
    answer = put_guard(browser, on, **more)
    assert answer.status_code == 200, answer.get_data(as_text=True)
    return answer.get_json()


def waiting(browser, base=ORIGIN):
    answer = browser.get("/api/devices/waiting", base_url=base)
    assert answer.status_code == 200, answer.get_data(as_text=True)
    return answer.get_json()["waiting"]


def answer(browser, key, yes, base=ORIGIN):
    return browser.post(f"/api/devices/waiting/{key}", base_url=base, headers=csrf_headers(browser, base), json={"yes": yes})


def stands(browser):
    return browser.get("/auth/new-device/wait", base_url=ORIGIN).get_json()


def is_in(browser):
    return browser.get("/api/devices", base_url=ORIGIN).status_code == 200


@pytest.fixture
def his(install, monkeypatch):  # noqa: F811
    """The owner on a device he uses, with the switch on."""
    phone = new_browser()
    sign_in(monkeypatch, install, phone)
    turn(phone)
    return phone


def knock(install, monkeypatch, subject="owner", **more):  # noqa: F811
    stranger = new_browser()
    sent = sign_in(monkeypatch, install, stranger, subject, **more)
    assert sent.headers["Location"].startswith("/new-device/wait?next=")
    return stranger


def test_a_new_device_gets_a_page_and_no_session(install, monkeypatch, his):  # noqa: F811
    before = len(rows(remote_device_sessions))
    stranger = knock(install, monkeypatch)
    assert len(rows(remote_device_sessions)) == before and not is_in(stranger)
    assert not stranger._client.cookies.get(remote_access.SESSION_COOKIE_NAME)
    told = stands(stranger)
    assert (told["state"], told["known"]) == ("waiting", True) and "account" not in told["device"]
    row, = waiting(his)
    assert (row["display_name"], row["first_seen"]["country"], row["group"]) == ("Safari · iOS", "CN", "mine")
    assert row["until"] == pytest.approx(time.time() + DAY, abs=5)
    assert [mail["kind"] for mail in rows(remote_new_device_mails)][-1] == "asks"
    knocks = len(rows(remote_new_device_mails))
    lapse(stranger)
    sign_in(monkeypatch, install, stranger)
    assert len(waiting(his)) == 1 and len(rows(remote_new_device_mails)) == knocks, "it waits once, however often it tries"


def test_a_yes_lets_this_browser_in_and_no_other(install, monkeypatch, his):  # noqa: F811
    stranger, other = knock(install, monkeypatch), knock(install, monkeypatch)
    first, second = waiting(his)
    assert answer(his, first["id"], True).get_json() == {"state": "yes"}
    assert stands(stranger)["state"] == "in" and stands(other)["state"] == "waiting"
    assert not is_in(stranger), "a yes alone is no session: it signs in once more, through the one door"
    assert sign_in(monkeypatch, install, stranger).headers["Location"] == "/inbox" and is_in(stranger)
    lapse(other)
    assert sign_in(monkeypatch, install, other).headers["Location"].startswith("/new-device/wait")
    shown = next(row for row in listing(his)["mine"] if row.get("first_seen", {}).get("yes", {}).get("by") == "device")
    assert shown["first_seen"]["yes"]["device"] == "Safari · iOS"
    assert kinds()[-3:] == ["letIn", "signedIn", "asked"] or "letIn" in kinds()


def test_who_is_signed_in_when_it_is_turned_on_stays_in(install, monkeypatch):  # noqa: F811
    phone, laptop, lapsed = new_browser(), new_browser(), new_browser()
    for each in (phone, laptop, lapsed):
        sign_in(monkeypatch, install, each)
    # One that an older version signed in and that has not been back since.
    old = new_browser()
    old.set_cookie(remote_access.SESSION_COOKIE_NAME, login(install, "owner", "owner"), domain="alex.avibe.bot")
    assert lapsed.post("/auth/logout", base_url=ORIGIN, headers=csrf_headers(lapsed, ORIGIN), json={}).status_code == 200
    assert turn(phone)["known"] == 3
    assert is_in(laptop) and is_in(old) and is_in(phone)
    # It is known by its browser from its next request on: its sign-in may run out.
    lapse(old)
    with get_cached_sqlite_engine().begin() as conn:
        conn.execute(remote_device_sessions.delete())
    assert sign_in(monkeypatch, install, old).headers["Location"] == "/inbox"
    assert sign_in(monkeypatch, install, lapsed).headers["Location"].startswith("/new-device/wait"), "merely having been here is not enough"


def test_turning_it_off_lets_nobody_in_whom_an_older_version_signed_in(install, monkeypatch):  # noqa: F811
    """An older version does not know the switch. Back on this one its session does not hold, and off and on is no yes to it."""
    his, old = new_browser(), new_browser()
    sign_in(monkeypatch, install, his)
    mine = {row["key"] for row in rows(remote_known_devices)}
    old.set_cookie(remote_access.SESSION_COOKIE_NAME, login(install, "owner", "owner"), domain="alex.avibe.bot")
    takes_notices(his, "his")
    takes_notices(old, "old")
    turn(his)
    with get_cached_sqlite_engine().begin() as conn:
        conn.execute(remote_known_devices.delete().where(remote_known_devices.c.key.not_in(mine)))  # It writes no device down.
    assert is_in(his) and not is_in(old) and rings() == ["his"]
    turn(his, False)
    assert is_in(his) and not is_in(old) and rings() == ["his"], "a notice needs no session"
    assert turn(his)["known"] == 1
    assert is_in(his) and not is_in(old) and rings() == ["his"]


def test_a_no_wins(install, monkeypatch, his):  # noqa: F811
    refused = knock(install, monkeypatch)
    key = waiting(his)[0]["id"]
    assert answer(his, key, False).get_json() == {"state": "no"}
    assert answer(his, key, True).get_json() == {"state": "no"}, "a yes that comes later"
    assert stands(refused)["state"] == "refused" and not is_in(refused) and not waiting(his)
    unused = knock(install, monkeypatch)
    key = waiting(his)[0]["id"]
    assert [answer(his, key, yes).get_json()["state"] for yes in (True, False)] == ["yes", "no"], "a yes nobody has used"
    assert stands(unused)["state"] == "refused"
    inside = knock(install, monkeypatch)
    key = waiting(his)[0]["id"]
    answer(his, key, True)
    sign_in(monkeypatch, install, inside)
    assert report(inside, "installation-1").status_code == 200 and is_in(inside)
    assert answer(his, key, False).get_json() == {"state": "no"} and not is_in(inside), "and one it has used"


def test_who_may_answer(install, monkeypatch, his):  # noqa: F811
    member = knock(install, monkeypatch, "member", role="member", source="email")
    theirs = waiting(his)[0]
    assert theirs["group"] == "others" and theirs["account"]["email"] == "member@test.invalid"
    assert (stands(member)["known"], stands(member)["invited"]) == (False, True), "nobody but the owner can let him in yet"
    assert answer(his, theirs["id"], True).get_json() == {"state": "yes"}
    sign_in(monkeypatch, install, member, "member", role="member", source="email")
    # A member answers for his own next device, and for nobody else's.
    knock(install, monkeypatch, "member", role="member", source="email")
    own, = waiting(member)
    assert own["group"] == "mine"
    of_owner = stands(knock(install, monkeypatch))
    assert (of_owner["known"], of_owner["invited"]) == (True, False)
    owners = next(row for row in waiting(his) if row["group"] == "mine")
    assert answer(member, owners["id"], True).get_json() == {"state": "gone"} and len(waiting(his)) == 2
    assert answer(member, own["id"], True).get_json() == {"state": "yes"}
    assert put_guard(member, False).status_code == 403


@pytest.mark.parametrize("subject,source", [("maintenance", "public_instance"), ("another", "owner")])
def test_a_borrowed_owner_role_neither_turns_it_nor_answers(install, monkeypatch, his, subject, source):  # noqa: F811
    """avibe.bot's own admin has the owner's role, and avibe.bot could name another owner: neither is the owner who turned it on."""
    helper = knock(install, monkeypatch, subject, source=source)
    answer(his, waiting(his)[0]["id"], True)
    sign_in(monkeypatch, install, helper, subject, source=source)
    assert is_in(helper)
    knock(install, monkeypatch)
    assert waiting(helper) == [] and put_guard(helper, False).status_code == 403
    assert answer(helper, waiting(his)[0]["id"], True).get_json() == {"state": "gone"}


def test_a_waiting_device_answers_for_nobody(install, monkeypatch, his):  # noqa: F811
    stranger = knock(install, monkeypatch)
    assert answer(stranger, waiting(his)[0]["id"], True).status_code in (401, 403)
    assert put_guard(stranger, False).status_code in (401, 403)
    assert stranger.get("/api/devices/waiting", base_url=ORIGIN).status_code in (401, 403)


def test_the_computer_answers_without_a_sign_in_and_nothing_from_the_tunnel_is_the_computer(install, monkeypatch, his):  # noqa: F811
    monkeypatch.setattr("vibe.local_caller.local_caller", lambda *_a, **_k: __import__("vibe.local_caller", fromlist=["Caller"]).Caller("Safari"))
    knock(install, monkeypatch)
    here = new_browser()
    row, = waiting(here, HERE)
    key = row["id"]
    assert row["group"] == "mine", "the owner's own: here he is asked whether it is him, as the waiting page says"
    for headers in ({"CF-Ray": "1"}, {"CF-Connecting-IP": "203.0.113.9"}, {"X-Forwarded-For": "203.0.113.9"}):
        through = here.post(f"/api/devices/waiting/{key}", base_url=HERE, headers={**csrf_headers(here, HERE), **headers}, json={"yes": True})
        assert through.status_code in (401, 403, 503), headers
    assert answer(here, key, True, HERE).get_json() == {"state": "yes"}
    assert put_guard(here, False, HERE).status_code == 200


def test_an_agent_answers_neither_here_nor_at_the_terminal(install, monkeypatch, his, capsys):  # noqa: F811
    from vibe.local_caller import Caller

    monkeypatch.setattr("vibe.local_caller.local_caller", lambda *_a, **_k: Caller("curl", "carries a Session", "ses1"))
    knock(install, monkeypatch)
    here = new_browser()
    assert answer(here, waiting(his)[0]["id"], True, HERE).status_code == 403 and put_guard(here, False, HERE).status_code == 403
    assert remote_allow.run() == 1 and "by hand only" in capsys.readouterr().err
    assert len(waiting(his)) == 1


def test_the_terminal_refuses_whatever_descends_from_an_agent(install, monkeypatch, his, capsys):  # noqa: F811
    import subprocess
    import sys
    from pathlib import Path
    from vibe import local_caller, runtime

    knock(install, monkeypatch)
    monkeypatch.setattr("vibe.remote_rebind._interactive", lambda: True)
    monkeypatch.setattr("builtins.input", lambda _question: pytest.fail("it was asked"))
    # The process running this test is the actual parent of each command.
    check = """
import os, sys
sys.path.insert(0, sys.argv[1])
from vibe import local_caller, remote_allow, remote_rebind
assert os.getppid() == int(sys.argv[2])
assert local_caller.paths.get_runtime_dir() == local_caller.Path(sys.argv[3])
local_caller._session = lambda _: None
remote_rebind._interactive = lambda: True
sys.exit(remote_allow.run())
"""
    monkeypatch.delenv('TMUX', raising=False)
    for path in (local_caller.paths.get_runtime_pid_path(), local_caller.paths.get_runtime_ui_pid_path()):
        runtime._write_runtime_pid(path, os.getpid())
        child = subprocess.run([sys.executable, '-IB', '-c', check, str(Path(__file__).resolve().parents[1]),
                                str(os.getpid()), str(path.parent)], stdin=subprocess.DEVNULL, capture_output=True,
                               text=True, timeout=30)
        assert child.returncode == 1 and 'by hand only' in child.stderr
        runtime._forget_pid_record(path, os.getpid())
    parent = os.getppid()
    monkeypatch.setattr(local_caller, '_session', lambda process: 'ses1' if process.pid == parent else None)
    assert remote_allow.run() == 1 and "by hand only" in capsys.readouterr().err
    monkeypatch.setattr(local_caller, '_session', lambda _: None)
    assert not local_caller.agent_at_terminal(), "the command itself is no mark, nor the login Avibe was started from"
    assert len(waiting(his)) == 1


def test_the_terminal_lets_one_in(install, monkeypatch, his, capsys):  # noqa: F811
    first, second = knock(install, monkeypatch), knock(install, monkeypatch)
    said = iter(["yes", "no"])
    monkeypatch.setattr("vibe.remote_rebind._interactive", lambda: True)
    monkeypatch.setattr("vibe.local_caller.agent_at_terminal", lambda: False)
    monkeypatch.setattr("builtins.input", lambda _question: next(said))
    assert remote_allow.waiting_count(install) == 2 and remote_allow.run() == 0
    assert (stands(first)["state"], stands(second)["state"]) == ("in", "refused")
    said = capsys.readouterr().out
    assert "203.0.113.24" in said and "with your account" in said
    knock(install, monkeypatch, "member", role="member", source="email")
    asked = []
    monkeypatch.setattr("builtins.input", lambda question: asked.append(question) or "no")
    assert remote_allow.run() == 0
    assert asked[0].startswith("It is signed in as member@test.invalid.") and "with your account" not in capsys.readouterr().out


def test_turning_it_off_is_no_silent_yes(install, monkeypatch, his):  # noqa: F811
    stranger = knock(install, monkeypatch)
    turn(his, False)
    assert stands(stranger)["state"] == "expired" and not is_in(stranger) and not waiting(his)
    assert sign_in(monkeypatch, install, stranger).headers["Location"] == "/inbox", "it signs in like anybody else"
    assert kinds().count("firstSignedIn") == 2 and is_in(his)


def test_what_ends_a_yes(install, monkeypatch, his):  # noqa: F811
    def confirmed():
        browser = knock(install, monkeypatch)
        answer(his, waiting(his)[0]["id"], True)
        return browser

    late = confirmed()
    with get_cached_sqlite_engine().begin() as conn:
        conn.execute(remote_known_devices.update().where(remote_known_devices.c.waits_until.is_not(None)).values(waits_until=int(time.time())))
    assert sign_in(monkeypatch, install, late).headers["Location"].startswith("/new-device/wait"), "not used within the hour"
    answer(his, waiting(his)[0]["id"], False)
    itself = confirmed()
    sign_in(monkeypatch, install, itself)
    assert itself.post("/auth/logout", base_url=ORIGIN, headers=csrf_headers(itself, ORIGIN), json={}).status_code == 200
    assert sign_in(monkeypatch, install, itself).headers["Location"].startswith("/new-device/wait"), "signed out by itself"
    answer(his, waiting(his)[0]["id"], False)
    removed = confirmed()
    sign_in(monkeypatch, install, removed)
    target = next(row["id"] for row in listing(removed)["mine"] if row["current"])
    assert sign_out(his, target + "/sign-out").status_code == 200
    assert sign_in(monkeypatch, install, removed).headers["Location"].startswith("/new-device/wait"), "removed"
    answer(his, waiting(his)[0]["id"], False)
    gone = confirmed()
    sign_in(monkeypatch, install, gone)
    with get_cached_sqlite_engine().begin() as conn:
        conn.execute(remote_known_devices.update().where(remote_known_devices.c.yes_by == "device").values(last_seen=int(time.time()) - 400 * DAY))
        conn.execute(remote_device_sessions.delete().where(remote_device_sessions.c.session_id.in_(
            select(remote_known_devices.c.session_id).where(remote_known_devices.c.yes_by == "device"))))
    assert sign_in(monkeypatch, install, gone).headers["Location"].startswith("/new-device/wait"), "not here for 400 days"


def test_who_was_signed_out_here_does_not_knock_with_the_same_sign_in(install, monkeypatch, his):  # noqa: F811
    """Until avibe.bot has heard of it, its own sign-in goes on there, and the page or the App comes back with it at once."""
    account = iter(["a", "a", "a", "b"])
    monkeypatch.setattr("vibe.account_session_revoke.verified_reference", lambda _claims: f"asr1_{next(account) * 43}")
    laptop = knock(install, monkeypatch)
    row, = waiting(his)
    answer(his, row["id"], True)
    sign_in(monkeypatch, install, laptop)
    assert is_in(laptop)
    sign_out(his, next(each for each in listing(his)["mine"] if each["kind"] != "host" and not each["current"])["id"] + "/sign-out")
    asked, mails = kinds().count("asked"), rows(remote_new_device_mails)
    sign_in(monkeypatch, install, laptop, status=403)
    assert waiting(his) == [] and kinds().count("asked") == asked and rows(remote_new_device_mails) == mails, "nobody is rung up about it"
    # Signed in anew at avibe.bot it is a new device like any other.
    assert sign_in(monkeypatch, install, laptop).headers["Location"].startswith("/new-device/wait")
    assert len(waiting(his)) == 1


def test_signing_out_the_others_ends_every_yes_and_answers_nobody_who_waits(install, monkeypatch, his):  # noqa: F811
    laptop, stranger = knock(install, monkeypatch), knock(install, monkeypatch)
    answer(his, waiting(his)[0]["id"], True)
    sign_in(monkeypatch, install, laptop)
    with get_cached_sqlite_engine().begin() as conn:  # Its sign-in ran out: it stays known, until somebody signs it out.
        conn.execute(remote_device_sessions.delete().where(remote_device_sessions.c.session_id != conn.scalar(
            select(remote_known_devices.c.session_id).order_by(remote_known_devices.c.first_at).limit(1))))
    assert sign_out(his, "sign-out-others").status_code == 200
    assert is_in(his) and stands(stranger)["state"] == "waiting" and len(waiting(his)) == 1
    lapse(laptop)
    assert sign_in(monkeypatch, install, laptop).headers["Location"].startswith("/new-device/wait")


def test_a_session_that_an_older_version_gave_a_new_device_does_not_count(install, monkeypatch, his):  # noqa: F811
    """Back on 3.2.14 nobody asks. When this version returns, whoever came in meanwhile has to be confirmed."""
    stranger = new_browser()
    with monkeypatch.context() as older:
        older.setattr(device_guard, "is_on", lambda _conn: False)
        stranger.set_cookie(remote_access.SESSION_COOKIE_NAME, login(install, "owner", "owner"), domain="alex.avibe.bot")
    assert not is_in(stranger) and is_in(his)
    config = remote_access.V2Config.load()
    assert remote_access.parse_session_cookie(config, stranger._client.cookies.get(remote_access.SESSION_COOKIE_NAME)) is None, "nor for a stream or a socket"
    assert sign_in(monkeypatch, install, stranger).headers["Location"].startswith("/new-device/wait")


def test_the_link_in_the_mail_refuses_who_still_waits(install, monkeypatch, his):  # noqa: F811
    stranger = knock(install, monkeypatch)
    token = rows(remote_new_device_mails)[-1]["token"]
    assert ask(new_browser(), "/auth/new-device", token)["waiting"] is True
    done = ask(new_browser(), "/auth/new-device/end", token)
    assert (done["state"], done["waiting"]) == ("done", True)
    assert stands(stranger)["state"] == "refused" and not waiting(his) and kinds()[-1] == "keptOut"
    # Refused on his phone, the link has nothing left to do and says so.
    knock(install, monkeypatch)
    token = rows(remote_new_device_mails)[-1]["token"]
    answer(his, waiting(his)[0]["id"], False)
    assert ask(new_browser(), "/auth/new-device", token)["state"] == "gone"


def test_strangers_cannot_fill_the_list(install, monkeypatch, his):  # noqa: F811
    monkeypatch.setattr(ui_server, "_auth_rate_limited", lambda **_: False)
    for _ in range(device_guard.MAX_WAITING):
        knock(install, monkeypatch)
    browser = new_browser()
    assert sign_in(monkeypatch, install, browser).headers["Location"] == "/new-device/wait?full=1&next=%2Finbox"
    assert len(waiting(his)) == device_guard.MAX_WAITING and stands(browser) == {"state": "none"} and not is_in(browser)
    answer(his, waiting(his)[0]["id"], False)
    assert sign_in(monkeypatch, install, browser).headers["Location"].startswith("/new-device/wait")


def test_waiting_uses_up_no_sign_in(install, monkeypatch, his):  # noqa: F811
    """Two devices that wait behind one address ask more often in a minute than anybody may sign in."""
    stranger = knock(install, monkeypatch)
    for _ in range(ui_server._AUTH_RATELIMIT_MAX_PER_WINDOW + 1):
        assert stands(stranger)["state"] == "waiting"
    assert stranger.get("/auth/login", base_url=ORIGIN).status_code == 302
    for _ in range(ui_server._WAIT_RATELIMIT_MAX_PER_WINDOW):
        last = stranger.get("/auth/new-device/wait", base_url=ORIGIN).status_code
    assert last == 429


def test_the_mail_that_asks_goes_only_while_somebody_waits(install, monkeypatch, his):  # noqa: F811
    calls, rung = [], []
    monkeypatch.setattr("vibe.account_session_revoke.post_once", lambda _c, _s, body, _r: calls.append(body["kind"]) or (204, None))
    monkeypatch.setattr("core.web_push_notifications.push_new_device", lambda title, *_: rung.append(title) or True)
    with get_cached_sqlite_engine().begin() as conn:
        conn.execute(remote_new_device_mails.delete())
    knock(install, monkeypatch)
    new_device_notices.run_once(lambda: install)
    assert calls == ["asks"] and rung == ["A new device is waiting for you to confirm it"]
    knock(install, monkeypatch)
    for row in waiting(his):
        answer(his, row["id"], True)
    assert not rows(remote_new_device_mails), "it would say that the device is not in yet"


def test_a_new_pairing_starts_with_nobody_known_and_the_switch_still_on(install, monkeypatch, his):  # noqa: F811
    with get_cached_sqlite_engine().begin() as conn:
        known_devices.retire(conn, remote_access.device_binding(install))
        assert device_guard.is_on(conn) and not conn.execute(select(remote_known_devices)).first()


def test_an_address_change_locks_nobody_out(install, monkeypatch, his):  # noqa: F811
    """A browser keeps its cookies per address. The page that was open at the change takes a pass along, good once."""
    from storage import device_registry

    sid = next(row["session_id"] for row in rows(remote_known_devices) if row["session_id"])
    device = ui_server._device_of_session(sid)
    pass_here = ui_server._device_pass_now(device)
    device_registry.sign_out(remote_access.device_binding(install), None, owner=True, caller=None, device_id=None, now=int(time.time()),
                             lifetime=90 * DAY, address_change=True)
    assert not is_in(his)
    forged = pass_here[:-1] + ("A" if pass_here[-1] != "A" else "B")
    late = ui_server._device_pass(install.remote_access.vibe_cloud.session_secret, device, int(time.time()) - 1)
    for wrong in (forged, late, "x"):
        assert sign_in(monkeypatch, install, new_browser(), carry="&carry=" + wrong).headers["Location"].startswith("/new-device/wait")
    there = new_browser()
    assert sign_in(monkeypatch, install, there, carry="&carry=" + pass_here).headers["Location"] == "/inbox" and is_in(there)
    assert sign_in(monkeypatch, install, new_browser(), carry="&carry=" + pass_here).headers["Location"].startswith("/new-device/wait"), "good once"
    # From there he lets his other devices in.
    assert answer(there, waiting(there)[0]["id"], True).get_json() == {"state": "yes"}


@pytest.mark.parametrize("guarded", (True, False))
def test_a_cookie_left_at_the_old_address_is_nobodys_after_an_hour(install, monkeypatch, his, guarded):  # noqa: F811
    """A device that was closed at the change keeps its cookie there. It asks again, as it does at the new address."""
    from storage import device_registry

    closed = knock(install, monkeypatch)
    answer(his, waiting(his)[0]["id"], True)
    sign_in(monkeypatch, install, closed)
    if not guarded:
        turn(his, False)
    sid = next(row["session_id"] for row in rows(remote_known_devices) if row["yes_by"] == "guardOn")
    pass_here = ui_server._device_pass_now(ui_server._device_of_session(sid))
    device_registry.sign_out(remote_access.device_binding(install), None, owner=True, caller=None, device_id=None, now=int(time.time()),
                             lifetime=90 * DAY, address_change=True)
    there = new_browser()
    assert sign_in(monkeypatch, install, there, carry="&carry=" + pass_here).headers["Location"] == "/inbox"
    lapse(there)
    devices, clock = {row["key"] for row in rows(remote_known_devices)}, time.time
    monkeypatch.setattr(time, "time", lambda: clock() + 3700)
    assert sign_in(monkeypatch, install, there).headers["Location"] == "/inbox", "the one that took its pass stays itself"
    assert {row["key"] for row in rows(remote_known_devices)} == devices
    assert sign_in(monkeypatch, install, closed).headers["Location"].startswith("/new-device/wait" if guarded else "/inbox")
    assert {row["key"] for row in rows(remote_known_devices)} != devices, "it is a new device, and told as one"


def test_a_pass_takes_no_device_away_that_is_signed_in(install, monkeypatch, his):  # noqa: F811
    sid = next(row["session_id"] for row in rows(remote_known_devices) if row["session_id"])
    pass_here = ui_server._device_pass_now(ui_server._device_of_session(sid))
    other = knock(install, monkeypatch)
    answer(his, waiting(his)[0]["id"], True)
    sign_in(monkeypatch, install, other)
    before = sorted((row["key"], row["session_id"]) for row in rows(remote_known_devices))
    other.get("/auth/login?next=/&carry=" + pass_here, base_url=ORIGIN)
    assert sorted((row["key"], row["session_id"]) for row in rows(remote_known_devices)) == before and is_in(other) and is_in(his)


def test_a_pass_brings_back_nobody_who_was_signed_out(install, monkeypatch, his):  # noqa: F811
    other = knock(install, monkeypatch)
    answer(his, waiting(his)[0]["id"], True)
    sign_in(monkeypatch, install, other)
    target = next(row for row in listing(other)["mine"] if row["current"])["id"]
    sid = next(row["session_id"] for row in rows(remote_known_devices) if row["device_id"] == target)
    pass_here = ui_server._device_pass_now(ui_server._device_of_session(sid))
    assert sign_out(his, target + "/sign-out").status_code == 200
    assert sign_in(monkeypatch, install, new_browser(), carry="&carry=" + pass_here).headers["Location"].startswith("/new-device/wait")


def takes_notices(browser, name):
    answer = browser.post("/api/web-push/subscriptions", base_url=ORIGIN, headers=csrf_headers(browser, ORIGIN), json={
        "endpoint": "https://web.push.apple.com/" + name, "keys": {"p256dh": "p", "auth": "a"}, "device_id": name})
    assert answer.status_code == 200, answer.get_data(as_text=True)


def rings(subject="owner"):
    from storage import web_push_service

    with get_cached_sqlite_engine().connect() as conn:
        return sorted(row["endpoint"].rsplit("/", 1)[1] for row in web_push_service.list_enabled(conn, user_key="remote:" + subject))


def test_notices_reach_only_confirmed_devices(install, monkeypatch):  # noqa: F811
    """They need no session: who signed in once and is not confirmed would go on reading his messages."""
    phone, stranger = new_browser(), new_browser()
    for browser, name in ((phone, "his"), (stranger, "stranger")):
        sign_in(monkeypatch, install, browser)
        takes_notices(browser, name)
    with get_cached_sqlite_engine().begin() as conn:  # Its sign-in ran out before the switch was turned on.
        conn.execute(remote_device_sessions.update().where(remote_device_sessions.c.session_id == rows(remote_known_devices)[-1]["session_id"])
                     .values(cookie_exp=1, expires_at=1))
    assert rings() == ["his", "stranger"]
    turn(phone)
    assert rings() == ["his"]
    lapse(stranger)
    sign_in(monkeypatch, install, stranger)
    answer(phone, waiting(phone)[0]["id"], True)
    sign_in(monkeypatch, install, stranger)
    takes_notices(stranger, "stranger")
    assert rings() == ["his", "stranger"]
    turn(phone, False)
    assert rings() == ["his", "stranger"]


def test_the_owner_goes_with_the_pairing(install, monkeypatch, his):  # noqa: F811
    """A computer changes hands with the switch on: the new owner is named at the computer, the former one is nobody."""
    from core.handlers import mobile_health
    from storage import device_registry
    from vibe.local_caller import Caller

    monkeypatch.setattr("vibe.local_caller.local_caller", lambda *_a, **_k: Caller("Safari"))
    device_registry.retire_binding(remote_access.device_binding(install), now=int(time.time()) - 1)
    cloud = install.remote_access.vibe_cloud
    cloud.instance_id = "another-pairing"
    install.save()
    monkeypatch.setattr(mobile_health, "remembered_owner", lambda _config: ({"owner_subject": None, "owner": "newowner@test.invalid"}, 0))
    here, new = new_browser(), knock(install, monkeypatch, "newowner")
    assert stands(new)["invited"] is False
    assert answer(here, waiting(here, HERE)[0]["id"], True, HERE).get_json() == {"state": "yes"}
    sign_in(monkeypatch, install, new, "newowner")
    knock(install, monkeypatch, "member", role="member", source="email")
    read = new.get("/api/devices/waiting", base_url=ORIGIN).get_json()
    assert read["guard"] == {"on": True, "can_change": True} and len(read["waiting"]) == 1
    knock(install, monkeypatch, "owner")
    assert stands(knock(install, monkeypatch, "owner"))["invited"] is True, "the former owner is somebody else now"


@pytest.mark.parametrize("way", ["page", "terminal"])
def test_only_the_account_that_got_the_yes_becomes_the_owner(install, monkeypatch, capsys, way):  # noqa: F811
    """Nobody is pinned, and avibe.bot lets an invited account sign in under the owner's address: neither its request, nor
    looking at it, nor a no makes it the owner, and a yes for somebody else does not either."""
    from core.handlers import mobile_health
    from vibe.local_caller import Caller

    monkeypatch.setattr("vibe.local_caller.local_caller", lambda *_a, **_k: Caller("Safari"))
    monkeypatch.setattr("vibe.remote_rebind._interactive", lambda: True)
    monkeypatch.setattr("vibe.local_caller.agent_at_terminal", lambda: False)
    monkeypatch.setattr("config.v2_config.V2Config.load", lambda *_a, **_k: install)
    here, mallory = new_browser(), new_browser()
    sign_in(monkeypatch, install, mallory, "mallory", role="member", source="email")
    monkeypatch.setattr(mobile_health, "remembered_owner", lambda _config: ({"owner_subject": None, "owner": "owner@test.invalid"}, 0))
    assert put_guard(here, True, HERE).status_code == 200

    def says(*said):
        if way == "page":
            for row, yes in zip(waiting(here, HERE), said):
                answer(here, row["id"], yes == "yes", HERE)
        else:
            left = list(said)
            monkeypatch.setattr("builtins.input", lambda _asked: left.pop(0))
            assert remote_allow.run() == 0

    def pinned():
        with get_cached_sqlite_engine().connect() as conn:
            return device_guard.owner_of(conn)

    second = knock(install, monkeypatch, "mallory")
    with get_cached_sqlite_engine().begin() as conn:
        conn.execute(remote_known_devices.update().where(remote_known_devices.c.standing == "waiting").values(email="owner@test.invalid"))
    waiting(here, HERE)
    says("no")
    assert stands(second)["state"] == "refused" and pinned() is None
    knock(install, monkeypatch, "member", role="member", source="email")
    says("yes")
    assert pinned() is None
    knock(install, monkeypatch, "owner")
    says("yes")
    assert pinned() == "owner"
    sign_in(monkeypatch, install, mallory, "mallory")
    assert put_guard(mallory, False).status_code == 403


def test_an_organization_is_not_offered_the_switch(install, monkeypatch):  # noqa: F811
    phone = new_browser()
    sign_in(monkeypatch, install, phone)
    install.remote_access.vibe_cloud.instance_kind = "organization"
    install.save()
    with get_cached_sqlite_engine().begin() as conn:
        assert not device_guard.is_on(conn)
    here = new_browser()
    from vibe.local_caller import Caller
    monkeypatch.setattr("vibe.local_caller.local_caller", lambda *_a, **_k: Caller("Safari"))
    assert put_guard(here, True, HERE).status_code == 409
    assert here.get("/api/devices/waiting", base_url=HERE).get_json()["guard"] == {"on": False, "can_change": False}


def gives_up(browser):
    assert browser.post("/auth/new-device/leave", base_url=ORIGIN, headers=csrf_headers(browser, ORIGIN), json={}).status_code == 200


def test_who_gives_up_leaves_no_yes_behind(install, monkeypatch, his):  # noqa: F811
    """The yes and "Sign out" cross: signed out he is a new device again. One that came in keeps its yes."""
    stranger = knock(install, monkeypatch)
    assert answer(his, waiting(his)[0]["id"], True).status_code == 200
    gives_up(stranger)
    assert sign_in(monkeypatch, install, stranger).headers["Location"].startswith("/new-device/wait")
    answer(his, waiting(his)[0]["id"], True)
    assert sign_in(monkeypatch, install, stranger).headers["Location"] == "/inbox"
    gives_up(stranger)
    assert is_in(stranger) and sign_in(monkeypatch, install, stranger).headers["Location"] == "/inbox"


def test_the_waiting_page_is_about_the_account_that_was_tried_last(install, monkeypatch, his):  # noqa: F811
    """One browser asked for two accounts, and the first one is tried again: the page, and giving up, are about that one."""
    clock, right = [int(time.time())], time.time
    monkeypatch.setattr(time, "time", lambda: clock[0])
    shared = knock(install, monkeypatch, "member", role="member", source="email")
    clock[0] += 10
    assert sign_in(monkeypatch, install, shared).headers["Location"].startswith("/new-device/wait")
    assert stands(shared)["invited"] is False
    clock[0] += 10
    assert sign_in(monkeypatch, install, shared, "member", role="member", source="email").headers["Location"].startswith("/new-device/wait")
    assert len(waiting(his)) == 2, "tried again is no second request"
    mine = next(row for row in waiting(his) if row["group"] == "mine")
    assert answer(his, mine["id"], True).get_json() == {"state": "yes"}
    assert (stands(shared)["state"], stands(shared)["invited"]) == ("waiting", True), "the yes was for the other account"
    gives_up(shared)
    assert not waiting(his)
    assert sign_in(monkeypatch, install, shared).headers["Location"] == "/inbox", "that yes is still there"
    # In as one account, the browser asks for the other: the page is about the request, not about the one that is in.
    clock[0] += 60
    assert is_in(shared) and sign_in(monkeypatch, install, shared, "member", role="member", source="email").headers["Location"].startswith("/new-device/wait")
    with get_cached_sqlite_engine().begin() as conn:
        conn.execute(remote_known_devices.update().where(remote_known_devices.c.session_id.is_not(None)).values(last_seen=clock[0] + 5))
    assert stands(shared)["state"] == "waiting"
    monkeypatch.setattr(time, "time", right)


def test_several_at_once_ring_once_in_ten_minutes(install, monkeypatch, his):  # noqa: F811
    """They knock before the first notice is out. Another account's device rings beside them."""
    with get_cached_sqlite_engine().begin() as conn:
        conn.execute(remote_new_device_mails.delete())
    _, rung = run_notices(monkeypatch, *[(204, None)] * 9)
    for subject in ("owner", "owner", "owner", "member"):
        knock(install, monkeypatch, subject, role="owner" if subject == "owner" else "member", source="owner" if subject == "owner" else "email")
    clock = [int(time.time()) + 1]
    monkeypatch.setattr(new_device_notices.time, "time", lambda: clock[0])
    told = []
    for minute in range(0, 31):
        for _ in range(6):
            new_device_notices.run_once(lambda: install)
        told.append(len(rung))
        clock[0] += 60
    assert (told[0], told[9], told[10], told[19], told[20], told[30]) == (2, 2, 3, 3, 4, 4)
    clock[0] -= 31 * 60
    assert not rows(remote_new_device_mails) and len(waiting(his)) == 4


def test_who_holds_the_account_cannot_keep_the_phone_ringing(install, monkeypatch, his):  # noqa: F811
    stranger = knock(install, monkeypatch)
    for _ in range(3):
        gives_up(stranger)
        lapse(stranger)
        sign_in(monkeypatch, install, stranger)
        assert len(waiting(his)) == 1, "the card and the list have it at once"
    # None has rung yet, so the one that waits now rings at once: nobody comes unannounced by leaving in between.
    due = lambda: [mail["next_at"] - mail["created_at"] for mail in rows(remote_new_device_mails) if mail["kind"] == "asks"]  # noqa: E731
    assert due() == [0]
    _, rung = run_notices(monkeypatch, *[(204, None)] * 9)
    due_now()
    while rows(remote_new_device_mails):
        new_device_notices.run_once(lambda: install)
    told = len(rung)
    gives_up(stranger)
    lapse(stranger)
    sign_in(monkeypatch, install, stranger)
    new_device_notices.run_once(lambda: install)
    wait, = due()
    assert 590 <= wait <= 600 and len(waiting(his)) == 1 and len(rung) == told
    later = time.time() + 601
    monkeypatch.setattr(new_device_notices.time, "time", lambda: later)
    new_device_notices.run_once(lambda: install)
    assert len(rung) == told + 1, "later, and not left out"


@pytest.mark.parametrize("years", [2, -2])
def test_a_clock_that_was_wrong_locks_nobody_out(install, monkeypatch, his, years):  # noqa: F811
    """The clock of the computer jumps, and is set right later: each time the computer itself can still let a device in."""
    clock, right = [time.time() + years * 365 * DAY], time.time
    monkeypatch.setattr(time, "time", lambda: clock[0])
    for _ in range(2):
        phone = knock(install, monkeypatch)
        with get_cached_sqlite_engine().begin() as conn:
            binding = remote_access.device_binding(install)
            asked = [row["key"] for row in device_guard.waiting(conn, binding, None, int(clock[0]))]
            assert asked and device_guard.answer(conn, binding=binding, key=asked[-1], yes=True, by="host", device=None, actor="host",
                                                 actor_subject=None, now=int(clock[0])) == "yes"
        assert sign_in(monkeypatch, install, phone).headers["Location"] == "/inbox" and is_in(phone)
        clock[0] = right()


def test_the_session_check_stays_bounded(install, monkeypatch, his):  # noqa: F811
    """What it asks, as SQLite plans it without statistics: the session's own row, never all confirmed devices."""
    from sqlalchemy import Engine, event

    asked = []

    def hear(_conn, _cursor, sql, parameters, *_):
        asked.append((sql, parameters))

    sid = next(row["session_id"] for row in rows(remote_known_devices) if row["session_id"])
    with get_cached_sqlite_engine().connect() as conn:
        event.listen(Engine, "before_cursor_execute", hear)
        try:
            assert device_guard.holds(conn, sid) and not device_guard.holds(conn, "another")
        finally:
            event.remove(Engine, "before_cursor_execute", hear)
        plans = {" ".join(row[3] for row in conn.exec_driver_sql("EXPLAIN QUERY PLAN " + sql, parameters)) for sql, parameters in asked}
    assert len(asked) == 4 and len(plans) == 2
    assert all("SEARCH" in plan and ("ix_rkd_session" in plan or "state_meta" in plan) for plan in plans), plans


def test_it_is_off_unless_he_turns_it_on(install):  # noqa: F811
    ensure_sqlite_state()
    with get_cached_sqlite_engine().connect() as conn:
        assert not device_guard.is_on(conn) and conn.execute(select(device_activity_events)).first() is None


@pytest.mark.parametrize("named", [None, {"owner_subject": None, "owner": "owner@test.invalid"}])
def test_turned_on_at_the_computer_nobody_is_the_owner_because_avibe_bot_says_so_later(install, monkeypatch, named):  # noqa: F811
    from core.handlers import mobile_health
    from core.mobile_health_contract import MobileError
    from vibe.local_caller import Caller

    def remembered(_config):
        if named is None:
            raise MobileError("cloud_unavailable", 503)
        return named, 0

    monkeypatch.setattr("vibe.local_caller.local_caller", lambda *_a, **_k: Caller("Safari"))
    monkeypatch.setattr(mobile_health, "remembered_owner", remembered)
    phone, member, here = new_browser(), new_browser(), new_browser()
    sign_in(monkeypatch, install, phone)
    sign_in(monkeypatch, install, member, "member", role="member", source="email")
    assert put_guard(here, True, HERE).status_code == 200
    # Now avibe.bot calls the member the owner.
    sign_in(monkeypatch, install, member, "member")
    knock(install, monkeypatch)
    waits, = waiting(here, HERE)
    assert put_guard(member, False).status_code == 403 and answer(member, waits["id"], True).get_json() == {"state": "gone"}
    # The one who was named by his address when it was turned on is still he; with nobody named, only this computer is.
    assert put_guard(phone, False).status_code == (200 if named else 403)
    assert put_guard(here, False, HERE).status_code == 200


def test_somebody_who_was_invited_does_not_fill_the_owners_list(install, monkeypatch, his):  # noqa: F811
    monkeypatch.setattr(ui_server, "_auth_rate_limited", lambda **_: False)
    for _ in range(device_guard.MAX_WAITING):
        knock(install, monkeypatch, "member", role="member", source="email")
    assert "full=1" in sign_in(monkeypatch, install, new_browser(), "member", role="member", source="email").headers["Location"]
    assert stands(knock(install, monkeypatch))["state"] == "waiting"


def test_a_page_that_connects_is_told_to_ask_when_home_cannot_read_who_waits(install, monkeypatch):  # noqa: F811
    from sqlalchemy.exc import OperationalError

    assert ui_server._somebody_waits() is False
    monkeypatch.setattr("storage.db.get_cached_sqlite_engine", lambda **_: (_ for _ in ()).throw(OperationalError("select", {}, Exception("busy"))))
    assert ui_server._somebody_waits() is True
