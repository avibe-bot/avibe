"""Numbered sends must leave the shared executor and controller loop free."""
from argparse import Namespace
import asyncio
import threading
import time
from types import SimpleNamespace

import pytest

from config.v2_config import V2Config, VibeCloudRemoteAccessConfig
from core.control_requests import new_request
from core.handlers.cli_requests import WarmCliStores, handle_control_request
from core.handlers.mail import execute_mail
from core.mail_exchange import Outcome, Result
from core import mail
from storage.db import get_cached_sqlite_engine
from tests.test_mail import NOW, _seed
from vibe import cli
from tests.test_mail_peer import BINDING, BOB, HOME, PeerMailStore, _friend


@pytest.fixture
def store(tmp_path, monkeypatch, sqlite_schema_db_factory):
    path = sqlite_schema_db_factory(tmp_path / "mail.db")
    engine = get_cached_sqlite_engine(path)
    monkeypatch.setattr(cli.paths, "get_sqlite_state_path", lambda: path)
    monkeypatch.setattr(cli, "_ensure_cli_sqlite_state", lambda: None)
    monkeypatch.setattr(mail, "_now", lambda: NOW)
    with engine.begin() as conn:
        _seed(conn)
    return mail.MailStore(engine, _pair_as(HOME.label))


@pytest.fixture
def receipt(store):
    with store.engine.begin() as conn:
        _friend(conn, BOB)
    client = PeerMailStore(store, BINDING, HOME.label)
    queued = client.queue("ses_alice", BOB, "bob", "", "body")
    client.finish(queued.letter_id)
    return Result(Outcome.ACCEPTED, letter_id=queued.letter_id, row_id=queued.envelope.id, to_addr=queued.envelope.to_addr)


def send_req(body):
    return new_request("letter.send", {"address": "bob@there", "message": body}).to_payload()


def _pair_as(label: str) -> V2Config:
    config = V2Config.default()
    config.remote_access.vibe_cloud = VibeCloudRemoteAccessConfig(
        enabled=True,
        public_url=f"https://{label}-app.example.org",
        instance_id=f"inst-{label}",
        instance_secret="fixture-secret",
    )
    config.save()
    return config


@pytest.mark.asyncio
async def test_waiting_remote_sends_use_dedicated_four_thread_pool_and_stop_cleanly(receipt, monkeypatch):
    started = threading.Event()
    release = threading.Event()
    lock = threading.Lock()
    active = 0
    peak = 0
    entered = 0

    class BlockingExchange:
        def send(self, session_id, address, subject, body, *, reply_to=None, topic=None, sends_as=None):
            nonlocal active, peak, entered
            with lock:
                active += 1
                entered += 1
                peak = max(peak, active)
                if entered == 4:
                    started.set()
            release.wait(timeout=5)
            with lock:
                active -= 1
            return receipt

    controller = SimpleNamespace(mail_exchange=BlockingExchange())
    stores = controller.cli_control_stores = WarmCliStores(controller)
    monkeypatch.setenv("AVIBE_SESSION_ID", "ses_alice")

    try:
        # More waiting sends than the default controller pool (os.cpu_count() + 4) and our 4-thread pool.
        count = 20
        tasks = [
            asyncio.create_task(
                handle_control_request(
                    controller,
                    send_req(f"s{i}"),
                )
            )
            for i in range(count)
        ]
        assert await asyncio.to_thread(started.wait, 5)
        await asyncio.sleep(0.05)
        # Only 4 sends run at once on the dedicated pool; the 5th..20th wait their turn.
        assert peak == 4 and active == 4

        # Another task of the service on the shared default pool runs at once, unblocked.
        t0 = time.monotonic()
        other_done = await asyncio.to_thread(lambda: "ok")
        list_resp = await handle_control_request(
            controller,
            new_request("inbox.list", {"address": None, "q": None, "all": False}).to_payload(),
        )
        assert other_done == "ok" and list_resp["exit_code"] == 0 and (time.monotonic() - t0) < 1.0

        release.set()
        results = await asyncio.gather(*tasks)
        assert all(r["exit_code"] == 0 and r["payload"]["outcome"] == "accepted" for r in results)
    finally:
        release.set()
        stores.close()

    # After service stop, no mail-send worker thread stays behind and closed stores return no_exchange.
    assert stores._mail_send_executor is None
    assert not [t for t in threading.enumerate() if t.name.startswith("mail-send") and t.is_alive()]
    after_close = await handle_control_request(
        controller,
        send_req("after"),
    )
    assert after_close["exit_code"] == 1 and after_close["payload"]["outcome"] == "no_exchange"
    assert not [t for t in threading.enumerate() if t.name.startswith("mail-send") and t.is_alive()]

    # A RuntimeError raised inside exchange.send itself must never be rewritten as no_exchange ("Not sent").
    class RuntimeBoomExchange:
        def send(self, *_args, **_kwargs):
            raise RuntimeError("after dispatch")

    boom_controller = SimpleNamespace(mail_exchange=RuntimeBoomExchange())
    boom_stores = boom_controller.cli_control_stores = WarmCliStores(boom_controller)
    try:
        boom_resp = await handle_control_request(
            boom_controller,
            send_req("boom"),
        )
        assert boom_resp["exit_code"] == 1
        assert boom_resp["payload"]["code"] == "task_command_failed"
        assert "outcome" not in boom_resp["payload"]
    finally:
        boom_stores.close()


@pytest.mark.asyncio
async def test_remote_send_never_blocks_controller_loop_when_stores_lock_is_held(store, receipt, monkeypatch):
    exchange = SimpleNamespace(send=lambda *args, **kwargs: receipt)
    controller = SimpleNamespace(mail_exchange=exchange)
    stores = controller.cli_control_stores = WarmCliStores(controller)
    monkeypatch.setenv("AVIBE_SESSION_ID", "ses_alice")

    lock_held = threading.Event()
    release_lock = threading.Event()

    def hold_stores_lock():
        with stores._lock:
            lock_held.set()
            release_lock.wait(timeout=5)

    holder = threading.Thread(target=hold_stores_lock, daemon=True)
    holder.start()
    try:
        assert await asyncio.to_thread(lock_held.wait, 5)
        send_task = asyncio.create_task(
            handle_control_request(
                controller,
                send_req("hi"),
            )
        )
        ticks = 0
        t0 = time.monotonic()
        for _ in range(5):
            await asyncio.sleep(0.01)
            ticks += 1
        assert ticks == 5 and (time.monotonic() - t0) < 0.5
        assert not send_task.done()

        release_lock.set()
        resp = await asyncio.wait_for(send_task, timeout=5)
        assert resp["exit_code"] == 0 and resp["payload"]["outcome"] == "accepted"

        # Once _execute hands back _finish, _finish itself never takes WarmCliStores._lock on the loop.
        # Hold the lock in another thread for up to 3s so regressing back to loop-thread locking fails at 2s instead of hanging.
        args = Namespace(mail_command="letter", address="bob@there", message="hello")
        finish = execute_mail(
            store.engine, "ses_alice", args, exchange=exchange, defer_remote=True,
            send_executor=stores.acquire_mail_send_executor,
        )
        assert callable(finish)
        finish_lock_held = threading.Event()
        release_finish_lock = threading.Event()

        def hold_for_finish():
            with stores._lock:
                finish_lock_held.set()
                release_finish_lock.wait(timeout=3.0)

        finish_holder = threading.Thread(target=hold_for_finish, daemon=True)
        finish_holder.start()
        try:
            assert await asyncio.to_thread(finish_lock_held.wait, 5)
            finished = await asyncio.wait_for(finish(), timeout=2)
            assert finished["ok"] is True and finished["outcome"] == "accepted"
        finally:
            release_finish_lock.set()
            finish_holder.join(timeout=5)
    finally:
        release_lock.set()
        holder.join(timeout=5)
        stores.close()


@pytest.mark.asyncio
async def test_remote_send_queue_budget_rejects_expired_waiters_and_admits_brief_ones(receipt, monkeypatch):

    from core.handlers import mail as mail_handler

    assert mail_handler._remote_queue_budget() == 15.0

    clock = [1000.0]
    monkeypatch.setattr(mail_handler, "_monotonic", lambda: clock[0])

    four_active = threading.Event()
    release_blockers = threading.Event()
    lock = threading.Lock()
    entered = []

    class ControlledExchange:
        def send(self, session_id, address, subject, body, *, reply_to=None, topic=None, sends_as=None):
            with lock:
                entered.append(body)
                if len(entered) == 4:
                    four_active.set()
            if body.startswith("block-"):
                release_blockers.wait(timeout=5)
            return receipt

    controller = SimpleNamespace(mail_exchange=ControlledExchange())
    stores = controller.cli_control_stores = WarmCliStores(controller)
    monkeypatch.setenv("AVIBE_SESSION_ID", "ses_alice")

    try:
        blockers = [asyncio.create_task(handle_control_request(controller, send_req(f"block-{i}"))) for i in range(4)]
        assert await asyncio.to_thread(four_active.wait, 5)
        executor = stores._mail_send_executor
        assert executor is not None

        too_late = asyncio.create_task(handle_control_request(controller, send_req("too-late")))
        for _ in range(200):
            if executor._work_queue.qsize() >= 1:
                break
            await asyncio.sleep(0.005)
        assert executor._work_queue.qsize() == 1

        clock[0] = 1015.0
        brief = asyncio.create_task(handle_control_request(controller, send_req("brief")))
        for _ in range(200):
            if executor._work_queue.qsize() >= 2:
                break
            await asyncio.sleep(0.005)
        assert executor._work_queue.qsize() == 2

        clock[0] = 1016.0
        release_blockers.set()
        blocker_res, too_late_res, brief_res = await asyncio.gather(
            asyncio.gather(*blockers), too_late, brief,
        )
        assert all(r["exit_code"] == 0 for r in blocker_res)
        assert too_late_res["exit_code"] == 1 and too_late_res["payload"]["code"] == "no_exchange"
        assert "too-late" not in entered
        assert brief_res["exit_code"] == 0 and brief_res["payload"]["outcome"] == "accepted"
        assert "brief" in entered
    finally:
        release_blockers.set()
        stores.close()
