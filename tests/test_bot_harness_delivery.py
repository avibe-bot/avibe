"""Bot CLI → scheduler → shared delivery owner; only native execution is stubbed."""
from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import select

from core import internal_server
from core.agent_input import WRITE_BACK_HOW
from core.bots import BotService
from core.handlers.delegation_safety_net import DelegationSafetyNet
from core.handlers.message_handler import MessageHandler
from core.scheduled_tasks import ScheduledTaskService, ScheduledTaskStore, TaskExecutionStore
from core.services.agent_steering import SteerOutcome, result as steer_result
from storage import message_deliveries
from storage.models import session_delegations
from tests.send_existing import send_existing
from tests.test_bot_cli import home  # noqa: F401
from tests.test_bot_user_delivery import _start_active_turn
from tests.test_delegation_safety_net import _finish, _notices
from tests.test_internal_server import _build_controller_double

pytestmark = pytest.mark.usefixtures("in_process_cli_control")


def _controller_with(outcome):
    """Two Bots, and a controller whose native execution alone is a stand-in."""
    with BotService() as bots:
        bots.ensure_main_bot()
        bots.create_bot(display_name="Receiver", handle="receiver")
        bots.create_bot(display_name="Sender", handle="sender")
    controller = _build_controller_double()

    async def prepare_input_metadata(context, *, human):
        return await MessageHandler.prepare_input_metadata(object(), context, human=human)

    controller.message_handler.prepare_input_metadata = prepare_input_metadata
    internal_server.create_app(controller)
    controller.platform_settings_managers = {}
    controller.im_clients = {"avibe": SimpleNamespace()}
    controller.get_im_client_for_context = lambda _: SimpleNamespace(
        should_use_thread_for_reply=lambda: True, should_use_thread_for_dm_session=lambda: False,
    )
    controller.config.language = "en"
    controller.session_turns._steer = AsyncMock(return_value=steer_result(outcome, reason="test"))
    controller.session_turns._start_persisted_turn = AsyncMock(return_value=True)
    return controller


@pytest.mark.asyncio
@pytest.mark.parametrize("target", ["--bot=receiver", "--session-id=ses_receiver"])
@pytest.mark.parametrize("sender", ["sender", None], ids=["an-agent", "a-script"])
@pytest.mark.parametrize("flags, words", [([], "write back when done"), (["--queue"], "write back when done"), (["--no-reply", "--callback"], "no reply needed")])
async def test_the_words_of_an_old_command_arrive_and_say_that_it_is_old(home, capsys, monkeypatch, target, sender, flags, words):
    """A script that calls it only when something is on fire must not find out on that day (Product, 2026-12-28)."""
    from vibe import cli

    controller = _controller_with(SteerOutcome.ACCEPTED)
    store = TaskExecutionStore()
    engine = store.sqlite_backend.engine
    _start_active_turn(engine, "ses_receiver", backend="vibey")
    if sender:
        monkeypatch.setenv("AVIBE_SESSION_ID", f"ses_{sender}")
    address = target.partition("=")[2]
    with patch("vibe.cli._task_request_store", return_value=store):
        code = cli.cmd_agent_run(cli.build_parser().parse_args(["agent", "run", target, "--message", "It burns", *flags]))
    said = capsys.readouterr()
    payload = json.loads(said.out)
    now = " ".join(["vibe send", address, *(["--when next"] if "--queue" in flags else []), *([] if "--no-reply" in flags else ["--ask"])])
    assert code == 0 and said.err == f"Old command, gone from 3.2.17. This is now `{now}`, with the text on standard input.\n"
    run = store.get_run(payload["run"]["id"])  # What scripts read from the answer is still there.
    assert run["prompt"] == "It burns" and payload["run"]["number"] == run["metadata"]["message_number"] and payload["ok"] is True
    assert payload["run"]["session_id"] == run["session_id"] == "ses_receiver"
    service = ScheduledTaskService(controller, store=ScheduledTaskStore(home / "tasks.json"), request_store=store)
    result = await service._execute_agent_run(
        session_key=None, post_to=None, deliver_key=None, message=run["prompt"], execution_id=run["id"], session_id=run["session_id"],
        metadata={**run["metadata"], "source_kind": run["source_kind"], "source_actor": run["source_actor"], "callback_session_id": run["callback_session_id"]},
    )
    assert result.error is None
    if "--queue" in flags:
        with engine.connect() as conn:
            assert message_deliveries.get_delivery(conn, store.get_run(run["id"])["delivery_id"])["state"] == "queued"
    else:
        request = controller.session_turns._steer.await_args.args[1]
        line = request.input_metadata.render(request.text, SimpleNamespace(include_time_info=False)).splitlines()[0]
        origin = (
            f"message from sender/{payload['run']['number']}"
            if sender
            else f"message {payload['run']['number']} from the CLI. It has no address, so it cannot be answered."
        )
        # A script has no address to write back to. A Session that asks for nothing says nothing of it.
        owed = f", {words}" if bool(sender) is ("--no-reply" not in flags) else ""
        assert line == f"[Harness: {origin}, sent with an old command, gone from 3.2.17: vibe send {address}{owed}]"
    store.sqlite_backend.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("sender", ["sender", None], ids=["an-agent", "a-script"])
@pytest.mark.parametrize("no_reply", [False, True])
async def test_a_partner_that_speaks_with_a_command_is_told_when_its_final_message_is_read(home, capsys, monkeypatch, sender, no_reply):
    """A script has no address, so its Turn keeps the old way. The partner remembers the new one: on the test machine it wrote to
    the user with the command, the words came back to itself, and he saw nothing of them (2026-12-28)."""
    from storage import topic_list_setting

    controller = _controller_with(SteerOutcome.ACCEPTED)
    del controller.session_turns._start_persisted_turn  # Only the program itself is a stand-in here.
    controller.session_turns._run = AsyncMock()
    store = TaskExecutionStore()
    engine = store.sqlite_backend.engine
    with engine.begin() as conn:
        topic_list_setting.update_settings(conn, {"enabled": True})
    if sender:
        monkeypatch.setenv("AVIBE_SESSION_ID", f"ses_{sender}")
    with patch("vibe.cli._task_request_store", return_value=store):
        assert send_existing("receiver", "Tell him the disk is full", no_reply=no_reply) == 0
    run = store.get_run(json.loads(capsys.readouterr().out)["run"]["id"])
    service = ScheduledTaskService(controller, store=ScheduledTaskStore(home / "tasks.json"), request_store=store)
    result = await service._execute_agent_run(
        session_key=None, post_to=None, deliver_key=None, message=run["prompt"], execution_id=run["id"], session_id=run["session_id"],
        metadata={**run["metadata"], "source_kind": run["source_kind"], "source_actor": run["source_actor"], "callback_session_id": run["callback_session_id"]},
    )
    assert result.error is None
    context = controller.session_turns._run.await_args.args[1]
    metadata = await controller.message_handler.prepare_input_metadata(context, human=False)
    line = metadata.render(run["prompt"], SimpleNamespace(include_time_info=False)).splitlines()[0]
    number = run["metadata"]["message_number"]
    owed = ", no reply needed" if no_reply else ""
    told = ", in this Turn the user sees your final message" + ("" if no_reply else ", and it is also the answer to this")
    if sender:
        assert "final message" not in line
    else:
        assert line == f"[Harness: message {number} from the CLI{told}{owed}]"
    assert bool(context.platform_specific.get("speaks_by_send")) is bool(sender)
    # Words said in a topic make their Turn speak, whoever else waits in it. There nobody sees the final message.
    monkeypatch.setattr("storage.turn_speech.facts", lambda *_: {"speaks_by_send": True})
    with engine.connect() as conn:
        delivery = message_deliveries.get_delivery(conn, store.get_run(run["id"])["delivery_id"])
    controller.session_turns._hydrate_delivery_batch_context(context, [delivery])
    metadata = await controller.message_handler.prepare_input_metadata(context, human=False)
    assert "final message" not in metadata.render(run["prompt"], SimpleNamespace(include_time_info=False)).splitlines()[0]
    store.sqlite_backend.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("target", ["receiver", "ses_receiver"])
@pytest.mark.parametrize(
    "busy, flags, outcome, expected",
    [
        (True, [], SteerOutcome.ACCEPTED, "accepted"),
        (False, [], SteerOutcome.ACCEPTED, "claimed"),
        (True, ["--queue"], SteerOutcome.ACCEPTED, "queued"),
        (True, ["--no-reply"], SteerOutcome.ACCEPTED, "accepted"),
        (True, ["--queue", "--no-reply"], SteerOutcome.ACCEPTED, "queued"),
        (True, [], SteerOutcome.REFUSED, "queued"),
        (True, [], SteerOutcome.UNKNOWN, "reconciling_steer"),
    ],
)
async def test_bot_dispatch_uses_shared_admission(home, capsys, monkeypatch, busy, flags, outcome, expected, target):
    controller = _controller_with(outcome)
    manager = controller.session_turns
    store = TaskExecutionStore()
    turn_id = None
    run_ids = []
    accepted_pairs = []
    # Different senders must join one running Turn, not one queued Turn per sender.
    for sender in ("main", "sender"):
        monkeypatch.setenv("AVIBE_SESSION_ID", f"ses_{sender}")
        with patch("vibe.cli._task_request_store", return_value=store):
            code = send_existing(target, f"From {sender}", queue="--queue" in flags, no_reply="--no-reply" in flags)
        captured = capsys.readouterr()
        payload = json.loads(captured.out or captured.err)
        assert code == 0, payload
        run_id = payload["run"]["id"]
        run_ids.append(run_id)
        run = store.get_run(run_id)
        assert payload["run"]["number"] == run["metadata"]["message_number"]
        assert run["metadata"]["message_sender"] == sender
        engine = store.sqlite_backend.engine
        if busy and turn_id is None:
            turn_id = _start_active_turn(engine, "ses_receiver", backend="vibey")
        service = ScheduledTaskService(controller, store=ScheduledTaskStore(home / "tasks.json"), request_store=store)
        metadata = {**run["metadata"], "source_kind": run["source_kind"], "source_actor": run["source_actor"],
                    "callback_session_id": run["callback_session_id"]}
        result = await service._execute_agent_run(
            session_key=None, post_to=None, deliver_key=None, message=run["prompt"], execution_id=run_id,
            session_id=run["session_id"], metadata=metadata,
        )
        assert result.error is None
        saved = store.get_run(run_id)
        with engine.connect() as conn:
            delivery = message_deliveries.get_delivery(conn, saved["delivery_id"])
            assert delivery["state"] == expected
            pairs = list(conn.execute(select(session_delegations).where(
                session_delegations.c.sender_session_id == f"ses_{sender}",
                session_delegations.c.recipient_session_id == "ses_receiver",
            )).mappings())
            assert bool(pairs) == (expected == "accepted" and "--no-reply" not in flags)
            if expected == "accepted":
                assert delivery["turn_id"] == turn_id
                assert pairs == [] or pairs[0]["run_id"] == run_id
                accepted_pairs.extend(pairs)
                request = manager._steer.await_args.args[1]
                rendered = request.input_metadata.render(request.text, SimpleNamespace(include_time_info=False))
                quiet = "--no-reply" in flags
                line = f"[Harness: message from {sender}/{payload['run']['number']}{'' if quiet else ', write back when done'}]"
                assert rendered.splitlines()[:-1] == [line, *([] if quiet else [WRITE_BACK_HOW])]
        assert run["metadata"]["callback_mode"] == "failure"
        if not busy:
            manager._start_persisted_turn.assert_awaited_once()
            manager._steer.assert_not_awaited()
            break
    if busy:
        manager._start_persisted_turn.assert_not_awaited()
        assert manager._steer.await_count == (0 if "--queue" in flags else 2)
        if expected == "accepted":
            with engine.connect() as conn:
                assert message_deliveries.list_queued(conn, "ses_receiver") == []
            for call in manager._steer.await_args_list:
                assert call.args[1].expected_logical_turn_id == turn_id
            harness = SimpleNamespace(engine=engine)
            safety_net = DelegationSafetyNet(service)
            assert all(not safety_net._notify(pair) for pair in accepted_pairs)
            _finish(harness, turn_id, [SimpleNamespace(id=run_id) for run_id in run_ids])
            assert all(safety_net._notify(pair) for pair in accepted_pairs)
            assert len(_notices(harness)) == (0 if "--no-reply" in flags else 2)
    store.sqlite_backend.close()
