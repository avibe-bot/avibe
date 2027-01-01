"""What was written while its chat had no model goes by itself once there is one."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from core.run_settlement import SETTLED_BY_NO_TERMINAL_RESULT
from core.runtime_recovery import SessionDeliveryRecoveryHandler
from core.session_turns import DeliveryRequest
from storage import message_deliveries as store
from tests.test_quota_retry_completion import _accept
from tests.test_session_delivery_fsm import _context, _fsm_schema_template, _seed_session, managers  # noqa: F401
from tests.test_turn_input_handoff import _complete_started

ROUTE = ("codex", "gpt-trial")


class _World:
    """Chats, a Hub that says whether their model can serve, and the lane that looks after what waits."""

    def __init__(self, managers):
        self.manager, self.other, self.engine, _, self.starts = managers
        self.hub = SimpleNamespace(
            route_eligible_for_held_trial=AsyncMock(return_value=False), held_trial_matches_route=AsyncMock(return_value=True),
            supplies_itself=AsyncMock(return_value=False),
        )
        self.seen = 0
        for manager in (self.manager, self.other):
            manager.controller.model_hub_service = self.hub
            manager.controller.scheduled_task_service = Mock(_failure_notice_route=Mock(return_value=ROUTE))
            capture = manager._run

            async def run(*args, _capture=capture, **kwargs):
                await _capture(*args, **kwargs)
                with self.engine.begin() as conn:  # A guarded start needs its receipt before the adapter returns.
                    _accept(conn, kwargs["logical_turn_id"])

            manager._run = run
        self.lane = SessionDeliveryRecoveryHandler(self.manager)

    def model(self, there: bool):
        self.hub.route_eligible_for_held_trial.return_value = there

    def restart(self):
        self.lane = SessionDeliveryRecoveryHandler(self.other)
        self.manager = self.other

    async def write(self, text, sid="ses_fsm", priority="p3", by="user"):
        request = DeliveryRequest(session_id=sid, priority=priority, content=text, source=by, author=by)
        return await self.manager.deliver(request, context=_context(sid))

    async def refused(self, text, sid="ses_fsm", priority="p3", by="user", **mark):
        """Written with no model there: refused before anything was sent."""
        run, self.manager._run = self.manager._run, AsyncMock()
        try:
            item = await self.write(text, sid, priority, by)
        finally:
            self.manager._run = run
        self.manager._settle_durable_prewrite_failure(
            item.turn_id, outcome=SETTLED_BY_NO_TERMINAL_RESULT,
            failure_evidence={"reason": "model_supply_refusal", "requires_explicit_retry": True, **({"until_a_model": True} | mark)},
        )
        return item.delivery_id

    async def look(self, times=1):
        for _ in range(times):
            self.lane._outage_rechecks = {}  # Five seconds later.
            for _ in range(2):  # Once more in the pause, as the lane does after each step.
                for item in self.lane.scan(limit=50, occupied=frozenset())[0]:
                    if not item.cursor_only:
                        await self.lane.process(item)

    def said(self):
        new, self.seen = [text for _, text in self.starts[self.seen:]], len(self.starts)
        return new

    def finish(self):
        with self.engine.begin() as conn:
            _complete_started(conn, self.starts[-1][0])

    def waits(self, sid):
        """What the page is told about each row of this chat's queue."""
        with self.engine.connect() as conn:
            return [(row["text"], row.get("waits_for_model")) for row in store.list_queued(conn, sid)]

    def row(self, delivery_id):
        with self.engine.connect() as conn:
            return store.get_delivery(conn, delivery_id)


@pytest.fixture
def world(managers):
    return _World(managers)


@pytest.mark.asyncio
@pytest.mark.parametrize("restarted", [False, True])
async def test_they_go_once_in_order_and_what_waits_behind_them_follows(world, restarted):
    await world.refused("first")
    for text, by in (("second", "user"), ("task", "harness")):
        assert (await world.write(text, by=by)).state == "queued"
    await world.look(3)
    assert world.said() == []
    if restarted:
        world.restart()
    world.model(True)
    await world.look(3)
    assert world.said() == ["first"]
    world.finish()
    await world.look(3)
    assert "".join(world.said()).replace("\n", "") in {"second", "secondtask"}


@pytest.mark.asyncio
async def test_words_of_an_older_avibe_wait_for_send_now(world):
    old = await world.refused("three weeks old", until_a_model=False)
    world.model(True)
    await world.look(3)
    assert world.said() == [] and store.requires_explicit_start_retry(world.row(old))
    assert (await world.manager.send_now("ses_fsm", expected_delivery_id=old))["status"] in {"claimed", "accepted"}
    assert world.said() == ["three weeks old"]


@pytest.mark.asyncio
@pytest.mark.parametrize("when", ["before", "as it arrives", "after a restart"])
async def test_what_he_takes_back_never_runs(world, when):
    gone = await world.refused("no, leave it")

    def takes_back():
        with world.engine.begin() as conn:
            assert store.retire_queued(conn, "ses_fsm", gone)

    if when == "as it arrives":
        async def there(*_args, **_kwargs):
            if world.row(gone)["state"] == "queued":
                takes_back()
            return True

        world.hub.route_eligible_for_held_trial = there
    else:
        takes_back()
        world.model(True)
        if when == "after a restart":
            world.restart()
    await world.look(3)
    assert world.said() == [] and world.row(gone)["state"] == "retired"


@pytest.mark.asyncio
async def test_one_chat_goes_first_and_the_others_after_its_success(world):
    chats = [f"chat-{n}" for n in range(3)]
    for sid in chats:
        _seed_session(world.engine, sid)
        await world.refused(f"words of {sid}", sid)
    world.model(True)
    await world.look(3)
    assert world.said() == ["words of chat-0"]
    await world.look(3)
    assert world.said() == []
    world.finish()
    with world.engine.begin() as conn:
        store.record_outage_route_success(conn, ROUTE, store.turn_now_iso())
    await world.look(4)
    assert world.said() == ["words of chat-1", "words of chat-2"]


@pytest.mark.asyncio
async def test_a_key_that_is_refused_at_its_first_use_spends_one_chat_only(world):
    """The one that went first fails like any message, with its reason and a Retry. The others still wait."""
    for sid in ("chat-0", "chat-1"):
        _seed_session(world.engine, sid)
        await world.refused(f"words of {sid}", sid)
    world.model(True)
    await world.look(3)
    assert world.said() == ["words of chat-0"]
    world.manager._terminalize_durable_turn(
        world.starts[-1][0], "failed", settled_by="result", evidence_kind="terminal_result",
        evidence={"output_provenance": {"unprocessed_model_route_failure": True, "outage_route": list(ROUTE)}},
    )
    world.model(False)
    # What he writes there now waits behind them, and the page can say what for.
    assert (await world.write("and this", "chat-1")).state == "queued"
    await world.look(3)
    assert world.said() == [] and world.waits("chat-1") == [("words of chat-1", True), ("and this", None)]
    world.model(True)
    await world.look(3)
    assert world.said() == ["words of chat-1"]


@pytest.mark.asyncio
async def test_the_missed_rounds_of_a_task_do_not_all_run_when_the_model_comes(world):
    """A Task that opens a new chat each time leaves one behind at every hour without a model."""
    rounds = [f"round-{n}" for n in range(3)]
    for sid in rounds:
        _seed_session(world.engine, sid)
        await world.refused("look at the mail", sid, by="harness")
        assert world.waits(sid) == [("look at the mail", None)]
    await world.refused("and his words")
    world.model(True)
    await world.look(5)
    assert world.said() == ["and his words"]


@pytest.mark.asyncio
async def test_refused_again_for_want_of_a_model_they_wait_again(world):
    """The model went away between the look and the start."""
    words = await world.refused("first")
    world.model(True)
    run = world.manager._run

    async def gone_again(*_args, **kwargs):
        world.model(False)
        world.manager._settle_durable_prewrite_failure(
            kwargs["logical_turn_id"], outcome=SETTLED_BY_NO_TERMINAL_RESULT,
            failure_evidence={"reason": "model_supply_refusal", "requires_explicit_retry": True, "until_a_model": True},
        )

    world.manager._run = gone_again
    await world.look(3)
    world.manager._run = run
    assert world.said() == [] and store.waits_for_a_model(world.row(words))
    await world.look(3)
    assert world.said() == []
    world.model(True)
    await world.look(3)
    assert world.said() == ["first"]


@pytest.mark.asyncio
async def test_messages_to_a_bot_that_were_each_refused_go_one_after_the_other(world):
    """They pass what waits, so each one was tried and refused. A Task stands behind them."""
    for text in ("one", "two"):
        await world.refused(text, priority="p1")
    assert (await world.write("task")).state == "queued"
    world.model(True)
    said = []
    for _ in range(3):
        await world.look(4)
        new = world.said()
        said += new
        if new:
            world.finish()
            with world.engine.begin() as conn:
                store.record_outage_route_success(conn, ROUTE, store.turn_now_iso())
    assert "|".join(said).replace("\n", "|").split("|") == ["one", "two", "task"]


@pytest.mark.asyncio
async def test_a_chat_that_goes_back_to_its_own_sign_in_has_a_model_too(world):
    words = await world.refused("first")
    assert store.public_delivery_payload(world.row(words))["waits_for_model"] is True
    world.hub.supplies_itself.return_value = True
    await world.look(3)
    assert world.said() == ["first"]


@pytest.mark.asyncio
async def test_a_model_that_is_switched_off_for_the_whole_instance_is_not_waited_for(world):
    held = await world.refused("first", reason="model_hub_disabled", until_a_model=False)
    world.model(True)
    await world.look(3)
    assert world.said() == [] and "waits_for_model" not in store.public_delivery_payload(world.row(held))


@pytest.mark.asyncio
@pytest.mark.parametrize("priority", ["p1", "p3"])
async def test_later_words_do_not_overtake_while_another_chat_goes_first(world, priority):
    """Seen on an installed service: the first chat was being answered, and here the second message ran before the first."""
    for sid in ("chat-0", "chat-1"):
        _seed_session(world.engine, sid)
        await world.refused(f"first of {sid}", sid, priority)
    for text in ("second", "third"):
        with world.engine.begin() as conn:
            store.enqueue_queued(conn, scope_id=None, session_id="chat-1", text=text)
    world.model(True)
    await world.look(4)
    assert world.said() == ["first of chat-0"]
    world.finish()
    with world.engine.begin() as conn:
        store.record_outage_route_success(conn, ROUTE, store.turn_now_iso())
    await world.look(4)
    assert world.said() == ["first of chat-1"]
    world.finish()
    await world.look(4)
    assert "".join(world.said()).replace("\n", "") in {"second", "secondthird"}


@pytest.mark.asyncio
@pytest.mark.parametrize("platform", ["avibe", "slack"])
@pytest.mark.parametrize("case", ["his words", "a task", "a topic", "hub switched off"])
async def test_the_notice_promises_it_only_where_it_holds(world, platform, case):
    from core.backend_failure import emit_backend_failure
    from core.native_dispatch_phase import DISPATCH_PHASE_PREWRITE, set_dispatch_phase
    from modules.agents.model_hub import ModelSupplyRefusal, hold_refused_input
    from modules.im import MessageContext

    words = await world.refused("first", by="harness" if case == "a task" else "user")
    context = MessageContext(user_id="U1", channel_id="C1", platform=platform, platform_specific={
        "delivery_id": f"{store.TOPIC_INPUT}1" if case == "a topic" else words,
    })
    set_dispatch_phase(context, DISPATCH_PHASE_PREWRITE)
    refusal = ModelSupplyRefusal("Vibey 还没有模型供应商。", fixed_in_models=case != "hub switched off")
    hold_refused_input(context, fixed_in_models=refusal.fixed_in_models)
    controller = SimpleNamespace(
        config=SimpleNamespace(language="zh", remote_access=SimpleNamespace(vibe_cloud=SimpleNamespace(enabled=False, public_url=""))),
        emit_agent_message=AsyncMock(return_value="msg-failed"), session_turns=world.manager,
    )

    await emit_backend_failure(controller, context, "vibey", str(refusal), display_text=f"❌ {refusal}", cause=refusal)

    said = controller.emit_agent_message.await_args_list[0].args[2].split("\n")[0]
    assert said == "❌ Vibey 还没有模型供应商。" + ("接上以后，这条消息会自动发送。" if case == "his words" else "")
    assert world.waits("ses_fsm") == [("first", True if case not in ("a task",) else None)]
