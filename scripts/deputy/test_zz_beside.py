"""Gate scenes for the memory work beside the chat: what the chat itself sends once it is past the threshold."""
import asyncio
import pytest
from core.agent_core.ai.provider import Done
from tests.agent_core.agent.test_compaction import CHECKPOINT, is_checkpoint
from tests.agent_core.fakes import assistant
from tests.test_vibey_agent import engine, session  # noqa: F401
from tests.test_vibey_agent_context import _turn, tokens
from tests.test_vibey_checkpoint_beside_chat import Beside
from tests.test_vibey_checkpoint_steps import Barrier, setup_checkpoint


def size(request):
    return sum(len(str(b)) for m in request.messages for b in m.content) // 4000


@pytest.mark.parametrize("way", ["today", "cannot start", "slow"])
async def test_a_chat_with_a_price_step(engine, session, tmp_path, way):  # noqa: F811
    """Window 1,050,000 and a price step at 120,000, as gpt-6.3 has at 272,000: the threshold is 108,000."""
    async def answer(request, cancel):
        yield Done(assistant(CHECKPOINT if is_checkpoint(request) else "answered"))

    h = setup_checkpoint(engine, tmp_path, *[answer] * 40)
    h.controller.hub_limits = {"context_window": 1_050_000, "max_output_tokens": 4_096, "context_price_steps": [120_000]}
    hold = Barrier()
    b = None
    if way != "today":
        async def held(request, cancel):
            if not hold.release.is_set():
                await hold.hold()
            yield Done(assistant(CHECKPOINT))
        b = Beside(h, *[held] * 9)
        if way == "cannot start":
            def unavailable(*_):
                raise ValueError("No matching checkpoint route")
            b.lane.open_router = unavailable
    try:
        await _turn(h, tokens(60_000))
        waits = 0
        for n in range(12):
            one = asyncio.create_task(_turn(h, f"question {n} " + tokens(12_000)))
            if way == "slow":
                done, _ = await asyncio.wait({one}, timeout=1.5)
                if not done:  # He waits: only then the work comes to its end.
                    waits += 1
                    hold.release.set()
            await asyncio.wait_for(one, 20)
        if way == "slow":
            print("STATE waits", waits)
        chat = [size(r) for r in h.provider.requests if not is_checkpoint(r)]
        folds = [row.kind for row in await h.context_rows()].count("compaction")
        print("STATE", way, "folds", folds, "thousand tokens per request", chat)
    finally:
        hold.release.set()
        if b:
            await b.lane.close()
    assert max(chat) <= 125, "past the price step"


@pytest.mark.parametrize("way", ["today", "cannot start"])
async def test_what_the_late_fold_is_like(engine, session, tmp_path, way):  # noqa: F811
    """No price step: the chat may run to its hard limit. Is the checkpoint there as good as the one at the threshold?"""
    async def answer(request, cancel):
        yield Done(assistant(CHECKPOINT if is_checkpoint(request) else "answered"))

    h = setup_checkpoint(engine, tmp_path, *[answer] * 90)
    b = None
    if way == "cannot start":
        b = Beside(h)
        def unavailable(*_):
            raise ValueError("No matching checkpoint route")
        b.lane.open_router = unavailable
    try:
        for n in range(24):
            await asyncio.wait_for(_turn(h, f"question {n} " + tokens(4_000)), 20)
        rows = [r.payload for r in await h.context_rows() if r.kind == "compaction"]
        print("STATE", way, [(p["mode"], p["reason"], "before", p["tokens_before"], "after", p["tokens_after_estimate"], "inputs folded", p["summarized_to_seq"]) for p in rows])
        print("STATE", way, "checkpoint requests", sum(is_checkpoint(r) for r in h.provider.requests), "largest", max(size(r) for r in h.provider.requests))
    finally:
        if b:
            await b.lane.close()


@pytest.mark.parametrize("way", ["today", "three others are at work"])
async def test_nothing_is_left_out_when_the_work_never_gets_its_turn(engine, session, tmp_path, way):  # noqa: F811
    """No price step, small steps. The oldest answer must be in what the checkpoint's model reads, as today."""
    import re
    mark = re.compile(r"\bA\d+Z")
    read, n = [], 0

    async def answer(request, cancel):
        nonlocal n
        if is_checkpoint(request):
            read.append(mark.findall(" ".join(b.text or "" for m in request.messages for b in m.content if getattr(b, "text", None))))
            yield Done(assistant(CHECKPOINT))
            return
        n += 1
        yield Done(assistant(f"A{n}Z answered"))

    h = setup_checkpoint(engine, tmp_path, *[answer] * 90)
    h.provider.scripts.popleft()  # the harness's own first answer
    b = None
    if way != "today":
        b = Beside(h)
        for _ in range(3):
            await b.lane._slots.acquire()
    try:
        for k in range(24):
            await asyncio.wait_for(_turn(h, f"question {k} " + tokens(2_500)), 20)
            if any(r.kind == "compaction" for r in await h.context_rows()):
                break
        rows = [(r.payload["mode"], r.payload["reason"], r.payload["tokens_before"]) for r in await h.context_rows() if r.kind == "compaction"]
        print("STATE", way, rows, "answers read", read and (read[0][:3], len(read[0])), "of", n)
        assert read[0][0] == "A1Z", "the oldest part was left out"
    finally:
        if b:
            for _ in range(3):
                b.lane._slots.release()
            await b.lane.close()
