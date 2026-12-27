"""Gate 3: until a publication the chat's own requests are the same, on the wire, with and without the work beside it."""
import asyncio, hashlib, itertools, re
import pytest
from core.agent_core.ai.preview import preview_wire_request
from core.agent_core.ai.provider import Done
from tests.agent_core.agent.test_compaction import CHECKPOINT, is_checkpoint
from tests.agent_core.fakes import assistant
from tests.test_vibey_agent import _Harness, engine, session  # noqa: F401
from tests.test_vibey_agent_context import _turn, tokens
from tests.test_vibey_checkpoint_beside_chat import Beside
from tests.test_vibey_checkpoint_steps import Barrier, setup_checkpoint


class Media:
    refused_images = None
    async def load(self, token): return b"", "image/png"


async def talk(engine, path, beside, held=True):  # noqa: F811
    async def answer(request, cancel):
        yield Done(assistant(CHECKPOINT if is_checkpoint(request) else "answered"))
    _Harness._serials = itertools.count(1)
    h = setup_checkpoint(engine, path, *[answer] * 60)
    h.controller.hub_limits = {"context_window": 200_000, "max_output_tokens": 32_000}
    hold = Barrier()
    b = Beside(h, *[hold.stream] * 5) if beside else None
    try:
        await _turn(h, tokens(120_000))
        for k in range(9):
            await asyncio.wait_for(_turn(h, f"question {k} " + tokens(2_000)), 10)
    finally:
        hold.release.set()
        if b:
            await b.lane.close()
    bodies = []
    for r in h.provider.requests:
        w = await preview_wire_request(r, gateway=True, media_loader=Media())
        body = w.body.decode() if isinstance(w.body, bytes) else str(w.body)
        body = re.sub(r"\d{4}-\d\d-\d\d[ T]\d\d:\d\d(:\d\d)?(\.\d+)?", "TIME", body)
        bodies.append((len(body), hashlib.sha256(body.encode()).hexdigest()[:12], str(sorted(w.wire.headers))[:0], is_checkpoint(r)))
    return bodies, (len(b.provider.requests) if b else 0)


async def test_same_bytes(engine, session, tmp_path):  # noqa: F811
    from storage.agent_transcript import SQLiteTranscriptStore  # noqa: F401
    without, _ = await talk(engine, tmp_path / "x", False)
    with engine.begin() as conn:
        for table in ("agent_events", "messages", "message_deliveries", "session_turns", "session_cache_state"):
            conn.exec_driver_sql(f"DELETE FROM {table} WHERE session_id='ses_vibey'")
        conn.exec_driver_sql("DELETE FROM state_meta WHERE key LIKE 'checkpoint_%'")
    beside, private = await talk(engine, tmp_path / "x", True)
    same = sum(a == b for a, b in zip(without, beside))
    print("STATE requests", len(without), len(beside), "the same", same, "private requests meanwhile", private, "largest", max(x[0] for x in beside), "checkpoints in the chat", sum(x[3] for x in beside))
    if same != len(without):
        i = next(i for i, (a, b) in enumerate(zip(without, beside)) if a != b)
        print("STATE first difference at", i, without[i], beside[i])
    assert private and without == beside
