"""How far can a chat go on beside running work before it has to wait? In thousand tokens, by the size of the window."""
import asyncio
import pytest
from core.agent_core.ai.provider import Done
from core.agent_core.harness import context as ctx
from tests.agent_core.agent.test_compaction import CHECKPOINT, is_checkpoint
from tests.agent_core.fakes import assistant
from tests.test_vibey_agent import engine, session  # noqa: F401
from tests.test_vibey_agent_context import _turn, tokens
from tests.test_vibey_checkpoint_beside_chat import Beside
from tests.test_vibey_checkpoint_steps import Barrier, setup_checkpoint


@pytest.mark.parametrize("window, output", [(64_000, 4_096), (200_000, 32_000), (400_000, 64_000), (1_000_000, 64_000)])
async def test_room(engine, session, tmp_path, window, output, monkeypatch):  # noqa: F811
    plans = []
    real = ctx.budget_with_tokens

    def seen(*a, **k):
        got = real(*a, **k)
        plans.append(got[0])
        return got
    from core.agent_core.agent import loop
    monkeypatch.setattr(loop, "budget_with_tokens", seen, raising=False)

    async def answer(request, cancel):
        yield Done(assistant(CHECKPOINT if is_checkpoint(request) else "ok"))

    h = setup_checkpoint(engine, tmp_path, *[answer] * 400)
    h.controller.hub_limits = {"context_window": window, "max_output_tokens": output}
    hold = Barrier()
    b = Beside(h, *[hold.stream] * 5)
    threshold = min(window - output - min(max(ctx.MARGIN_MIN, int(ctx.MARGIN_RATIO * window)), int(ctx.MARGIN_CAP_RATIO * window)),
                    window - min(ctx.CHECKPOINT_MAX_TOKENS, output) - window // 8, int(.9 * window))
    size, step = 0, max(500, window // 100)
    begun = None
    try:
        await _turn(h, tokens(threshold * 85 // 100)); size += threshold * 85 // 100
        for _ in range(60):
            one = asyncio.create_task(_turn(h, tokens(step)))
            done, _w = await asyncio.wait({one}, timeout=3)
            size += step
            if begun is None and hold.entered.is_set():
                begun = size
            if not done:
                break
        print("STATE window", window, "threshold", threshold, "work begins at", begun, "he waits at", size,
              "room after the threshold", size - threshold, "room in all", size - (begun or size))
    finally:
        hold.release.set()
        await asyncio.wait_for(one, 20)
        await b.lane.close()
