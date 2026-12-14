from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import base64
import hashlib
import json
import secrets
import threading

import pytest

from core.browser_tab_holds import (
    BROWSER_DEVICE_KIND,
    BrowserHoldError,
    BrowserLink,
    BrowserTabHoldService,
    linked_browser,
)
from core.mobile_health_contract import MobileError
from storage import device_channel_registry as registry
from storage.db import get_cached_sqlite_engine
from storage.importer import ensure_sqlite_state
from storage.models import device_channel_links as links
from storage.models import remote_device_sessions as sessions


class Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


def browser_link(*, account="account", device="browser", epoch="epoch", version=1):
    return BrowserLink(account, device, epoch, version)


@pytest.mark.parametrize("handover", [False, True], ids=["standing-switch", "manual-handover"])
def test_hold_has_no_idle_or_total_time_limit(handover):
    clock = Clock()
    service = BrowserTabHoldService(clock=clock)
    link = browser_link()
    if handover:
        service.register_handover(
            "request", link, session_id="session", run_chain_id="run",
        )
        hold = service.accept_handover("request", link)
    else:
        hold = service.acquire_direct(link, session_id="session", run_chain_id="run")

    clock.advance(10 * 60 + 1)
    assert service.authorize(
        hold.id, link, session_id="session", run_chain_id="run",
    ) == hold
    clock.advance(50 * 60)
    assert service.authorize(
        hold.id, link, session_id="session", run_chain_id="run",
    ) == hold


def test_one_browser_has_one_atomic_winner():
    service = BrowserTabHoldService()
    link = browser_link()
    barrier = threading.Barrier(8)

    def acquire(index):
        barrier.wait()
        try:
            return service.acquire_direct(
                link, session_id=f"session-{index}", run_chain_id=f"run-{index}",
            ).id
        except BrowserHoldError as error:
            return error.code

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(acquire, range(8)))

    assert sum(result.startswith("bhold_") for result in results) == 1
    assert results.count("busy") == 7


@pytest.mark.parametrize(
    ("link", "session_id", "run_chain_id", "code"),
    [
        (browser_link(account="other"), "session", "run", "link_changed"),
        (browser_link(device="other"), "session", "run", "link_changed"),
        (browser_link(epoch="other"), "session", "run", "link_changed"),
        (browser_link(), "other", "run", "session_mismatch"),
        (browser_link(), "session", "other", "run_chain_mismatch"),
    ],
)
def test_action_admission_is_bound_to_account_device_session_and_run_chain(
    link, session_id, run_chain_id, code,
):
    service = BrowserTabHoldService()
    hold = service.acquire_direct(
        browser_link(), session_id="session", run_chain_id="run",
    )

    with pytest.raises(BrowserHoldError) as error:
        service.authorize(
            hold.id,
            link,
            session_id=session_id,
            run_chain_id=run_chain_id,
        )

    assert error.value.code == code


def test_registered_continuation_keeps_the_hold_until_the_whole_chain_finishes():
    events = []
    service = BrowserTabHoldService(on_end=events.append)
    link = browser_link()
    hold = service.acquire_direct(link, session_id="session", run_chain_id="root")
    service.register_continuation(
        hold.id,
        link,
        session_id="session",
        parent_run_chain_id="root",
        continuation_run_chain_id="continuation",
    )

    assert service.finish_run_chain_member(
        hold.id, session_id="session", run_chain_id="root",
    ) is None
    assert service.authorize(
        hold.id, link, session_id="session", run_chain_id="continuation",
    ) == hold
    ended = service.finish_run_chain_member(
        hold.id, session_id="session", run_chain_id="continuation",
    )

    assert ended is not None and ended.reason == "round_finished"
    assert events == [ended]
    assert service.finish_run_chain_member(
        hold.id, session_id="session", run_chain_id="continuation",
    ) == ended
    assert events == [ended]


def test_cancelled_or_already_used_handover_rejects_stale_clicks():
    service = BrowserTabHoldService()
    link = browser_link()
    service.register_handover(
        "request-a", link, session_id="session", run_chain_id="run",
    )
    service.cancel_handover("request-a")

    with pytest.raises(BrowserHoldError) as error:
        service.accept_handover("request-a", link)
    assert error.value.code == "request_inactive"

    service.register_handover(
        "request-b", link, session_id="session", run_chain_id="run",
    )
    hold = service.accept_handover("request-b", link)
    assert service.accept_handover("request-b", link) == hold


def test_cancel_after_handover_ends_the_hold_once():
    events = []
    service = BrowserTabHoldService(on_end=events.append)
    link = browser_link()
    service.register_handover(
        "request", link, session_id="session", run_chain_id="run",
    )
    hold = service.accept_handover("request", link)

    ended = service.cancel_handover("request")
    assert ended is not None and ended.hold_id == hold.id
    assert ended.reason == "request_cancelled"
    assert service.cancel_handover("request") == ended
    assert events == [ended]


def test_explicit_end_is_immediate_deduplicated_and_late_events_cannot_end_a_new_hold():
    clock = Clock()
    events = []
    service = BrowserTabHoldService(clock=clock, on_end=events.append)
    link = browser_link()
    old = service.acquire_direct(link, session_id="old-session", run_chain_id="old-run")

    ended = service.end_device(
        old.id,
        device_id=link.device_id,
        link_epoch=link.link_epoch,
        reason="taken_back",
    )
    assert ended is not None and ended.ended_at == 0
    assert service.end_device(
        old.id,
        device_id=link.device_id,
        link_epoch=link.link_epoch,
        reason="device_disconnected",
    ) == ended

    new = service.acquire_direct(link, session_id="new-session", run_chain_id="new-run")
    assert service.release(old.id, session_id="old-session") == ended
    assert service.end_device(
        old.id,
        device_id=link.device_id,
        link_epoch=link.link_epoch,
        reason="device_disconnected",
    ) == ended
    assert service.authorize(
        new.id, link, session_id="new-session", run_chain_id="new-run",
    ) == new
    assert events == [ended]


def test_disconnect_remove_and_restart_are_explicit_ends_without_a_timer():
    reasons = []
    service = BrowserTabHoldService(on_end=lambda event: reasons.append(event.reason))
    link = browser_link()
    first = service.acquire_direct(link, session_id="session", run_chain_id="run-1")
    assert service.end_device(
        first.id,
        device_id=link.device_id,
        link_epoch=link.link_epoch,
        reason="device_disconnected",
    ).hold_id == first.id
    second = service.acquire_direct(link, session_id="session", run_chain_id="run-2")
    assert service.end_device(
        second.id,
        device_id=link.device_id,
        link_epoch=link.link_epoch,
        reason="device_removed",
    ).hold_id == second.id
    third = service.acquire_direct(link, session_id="session", run_chain_id="run-3")
    assert service.shutdown()[0].hold_id == third.id
    assert reasons == ["device_disconnected", "device_removed", "instance_restarted"]

    restarted = BrowserTabHoldService()
    with pytest.raises(BrowserHoldError, match="hold_inactive"):
        restarted.authorize(
            third.id, link, session_id="session", run_chain_id="run-3",
        )


def test_end_record_failure_does_not_escape_into_the_calling_conversation():
    def broken_sink(_event):
        raise RuntimeError("recording unavailable")

    service = BrowserTabHoldService(on_end=broken_sink)
    hold = service.acquire_direct(
        browser_link(), session_id="session", run_chain_id="run",
    )

    assert service.release(hold.id, session_id="session").reason == "agent_released"


@contextmanager
def write(engine):
    with engine.begin() as conn:
        conn.exec_driver_sql("BEGIN IMMEDIATE")
        yield conn


@pytest.fixture
def linked_engine(monkeypatch):
    from core import device_channel_release

    monkeypatch.setattr(device_channel_release, "SHIPS_V1", True)
    ensure_sqlite_state()
    engine = get_cached_sqlite_engine()
    with write(engine) as conn:
        conn.execute(
            sessions.insert().values(
                session_id="browser-sid",
                binding="binding",
                subject="account",
                email="account@example.invalid",
                login_role="owner",
                device_id="browser",
                identity_source="installation",
                kind=BROWSER_DEVICE_KIND,
                display_name="Test browser",
                signed_in_at=1,
                last_active_at=2,
                cookie_exp=10000,
                expires_at=20000,
            )
        )
    return engine


def issue_browser(engine, *, now=100):
    owner = registry.Owner("binding", "instance", "account", "pairing")
    credential = secrets.token_urlsafe(32)
    challenge = base64.urlsafe_b64encode(
        hashlib.sha256(credential.encode()).digest(),
    ).decode().rstrip("=")
    with write(engine) as conn:
        code = registry.issue(
            conn,
            owner,
            "account",
            "browser-sid",
            now,
            challenge=challenge,
            device_kind=BROWSER_DEVICE_KIND,
        )["code"]
        registry.redeem(
            conn,
            owner,
            code,
            credential,
            None,
            now + 1,
            device_kind=BROWSER_DEVICE_KIND,
        )
        conn.execute(
            links.update().where(
                links.c.binding == "binding",
                links.c.subject == "account",
                links.c.device_id == "browser",
            ).values(
                manifest=json.dumps(
                    {
                        "contract": 2,
                        "capabilities": {"tab": {"versions": [1]}},
                    },
                    separators=(",", ":"),
                )
            )
        )
    return credential


def test_hold_uses_a_current_same_account_browser_link_and_capability(linked_engine):
    credential = issue_browser(linked_engine)
    with linked_engine.connect() as conn:
        link = linked_browser(
            conn, credential, account_id="account", now=102,
        )
    hold = BrowserTabHoldService().acquire_direct(
        link, session_id="session", run_chain_id="run",
    )
    assert hold.device_id == "browser"

    with linked_engine.connect() as conn:
        with pytest.raises(BrowserHoldError) as wrong_account:
            linked_browser(conn, credential, account_id="other", now=102)
        assert wrong_account.value.code == "account_mismatch"
        with pytest.raises(MobileError, match="device_kind_mismatch"):
            registry.known_device(
                conn, credential, 102, expected_kind="iphone_app",
            )


def test_revoked_or_incompatible_browser_link_cannot_start_or_continue_a_hold(linked_engine):
    credential = issue_browser(linked_engine)
    with linked_engine.connect() as conn:
        link = linked_browser(conn, credential, account_id="account", now=102)
        with pytest.raises(BrowserHoldError) as incompatible:
            linked_browser(
                conn,
                credential,
                account_id="account",
                now=102,
                instance_versions=(2,),
            )
        assert (incompatible.value.code, incompatible.value.update_side) == (
            "update_required",
            "device",
        )

    service = BrowserTabHoldService()
    hold = service.acquire_direct(link, session_id="session", run_chain_id="run")
    with write(linked_engine) as conn:
        registry.revoke(
            conn,
            registry.scoped(
                links,
                registry.Owner("binding", "instance", "account", "pairing"),
                "browser",
            ),
            103,
        )
    with linked_engine.connect() as conn:
        with pytest.raises(BrowserHoldError) as revoked:
            linked_browser(conn, credential, account_id="account", now=104)
        assert revoked.value.code == "link_revoked"
    assert service.revoke_link(
        link.device_id, link_epoch=link.link_epoch,
    ).hold_id == hold.id
