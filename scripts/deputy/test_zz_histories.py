"""Random histories across the publication of private checkpoint work, beside a small model of the conversation."""
import asyncio, os, random, re
from dataclasses import replace
import pytest
from core.agent_core.ai.provider import Done, ProviderError
from core.agent_core.messages import UserMessage
from storage import restore_points
from storage.context_return import switch
from tests.agent_core.agent.test_compaction import is_checkpoint
from tests.agent_core.fakes import assistant
from tests.test_restore_points import _save
from tests.test_vibey_agent import _owner_settled, engine, session  # noqa: F401
from tests.test_vibey_agent_context import tokens
from tests.test_vibey_checkpoint_beside_chat import Beside
from tests.test_vibey_checkpoint_steps import setup_checkpoint

MARK = re.compile(r"\b[QA]\d+Z")


def words(message):
    return " ".join(b.text or "" for b in message.content if getattr(b, "text", None) is not None)


def marks(request):
    return [m for message in request.messages for m in MARK.findall(words(message))]


def knows(request):
    seen = " ".join(dict.fromkeys(marks(request)))
    return ("<checkpoint>\n# 1. Self and method\n- terse " + "detail " * 3_000 + "\n# 2. Goals and requirements\n- goal\n# 3. Now and next\n- next\n"
            f"## Exact references\n- {seen}\n</checkpoint>")


@pytest.mark.parametrize("seed", range(int(os.environ.get("FROM", 0)), int(os.environ.get("FROM", 0)) + int(os.environ.get("MANY", 8))))
async def test_history(engine, session, tmp_path, seed):  # noqa: F811
    r = random.Random(seed)
    h = setup_checkpoint(engine, tmp_path)
    h.controller.hub_limits = {"context_window": 200_000, "max_output_tokens": 4_096}
    live, wrong, n = [], [], 0
    held, count = [], dict(turns=0, private=0, sync=0, published=0, waits=0, returns=0, restarts=0, stops=0, errors=0, limits=0)
    halt = asyncio.Event()
    sync = []
    stopping = {"on": False}

    async def chat(request, cancel):
        nonlocal n
        if is_checkpoint(request):
            count["sync"] += 1
            sync.append((len(request.messages), len(marks(request)), marks(request)[:6], [type(m).__name__[:4] for m in request.messages[:5]]))
            yield Done(assistant(knows(request)))
            return
        got = marks(request)
        lost = [m for m in live if m not in got]
        strange = [m for m in got if m not in live]
        start = next((i + 1 for i, m in enumerate(request.messages[:3]) if isinstance(m, UserMessage) and "<context-checkpoint>" in words(m)), 0)
        tail = [m for message in request.messages[start:] for m in MARK.findall(words(message))]
        if lost or strange or len(tail) != len(set(tail)) or tail != [m for m in live if m in tail] or (tail and tail != live[-len(tail):]):
            wrong.append((seed, count["turns"], "lost", lost[:4], "strange", strange[:4], "tail", tail[-6:], "live", live[-6:]))
        if stopping["on"]:
            halt.set()
            await cancel.wait() if hasattr(cancel, "wait") else await asyncio.sleep(30)
            return
        n += 1
        live.append(f"A{n}Z")
        yield Done(assistant(f"A{n}Z " + tokens(r.choice([20, 300, 1500]))))

    async def work(request, cancel):
        count["private"] += 1
        way = r.choices(["now", "hold", "network", "rejected"], [3, 5, 1, 1])[0]
        if way == "hold":
            go = asyncio.Event()
            held.append(go)
            await go.wait()
        if way in ("network", "rejected"):
            count["errors"] += 1
            yield ProviderError("network" if way == "network" else "invalid_request", "no", way == "network")
            return
        yield Done(assistant(knows(request)))

    def beside():
        b = Beside(h, *[work] * 200)
        if os.environ.get('TODAY'):
            h.controller.model_hub_turn_gateway = None
        return b

    class Always:  # the scripted providers never run dry
        def __init__(self, script): self.script = script
        def __bool__(self): return True
        def popleft(self): return self.script

    def endless(b):
        h.provider.scripts, b.provider.scripts = Always(chat), Always(work)
        return b

    b = endless(beside())
    with engine.begin() as conn:
        restore_points.set_enabled(conn, True)
    points = []

    async def turn(size, stop=False):
        nonlocal n
        count["turns"] += 1
        n += 1
        body = f"Q{n}Z " + tokens(size)
        live.append(f"Q{n}Z")
        request = h.request(body)
        stopping["on"] = stop
        halt.clear()
        task = asyncio.create_task(h.agent.handle_message(request))
        if stop:
            for _ in range(100):
                await asyncio.sleep(0.02)
                if halt.is_set() or task.done():
                    break
                if held and _ > 50:
                    held.pop(0).set()
            if not task.done():
                count["stops"] += 1
                await h.agent.handle_stop(replace(request, message="stop"))
        done, _ = await asyncio.wait({task}, timeout=1.0)
        while not done:
            count["waits"] += 1
            if not held:
                done, _ = await asyncio.wait({task}, timeout=6)
                assert done, "nothing holds it, and it does not end"
                break
            held.pop(0).set()
            done, _ = await asyncio.wait({task}, timeout=2.0)
        await task
        stopping["on"] = False
        _owner_settled(engine, request)

    try:
        for _ in range(3):
            await turn(40_000)
        for _ in range(44):
            what = r.choices(["turn", "go", "save", "return", "restart", "stop", "limits", "unpause"], [18, 5, 2, .8, .7, 1, .4, 3])[0]
            if what == "turn":
                await turn(r.choice([500, 3_000, 6_000, 9_000]))
            elif what == "go" and held:
                held.pop(0).set()
                await asyncio.sleep(0.05)
            elif what == "save":
                points.append((_save(engine, session), list(live)))
            elif what == "return" and points:
                pid, then = r.choice(points)
                try:
                    switch(engine, session, pid, save_present=False)
                except Exception as exc:  # evicted or the present one
                    if "busy" in str(exc): raise
                    continue
                live[:] = then
                count["returns"] += 1
            elif what == "restart":
                await b.lane.close()
                held.clear()
                b = endless(beside())
                h.new_agent()
                count["restarts"] += 1
            elif what == "stop":
                await turn(500, stop=True)
            elif what == "limits":
                count["limits"] += 1
                h.controller.hub_limits = {"context_window": r.choice([200_000, 196_000]), "max_output_tokens": 4_096}
            elif what == "unpause":
                b.lane._paused.clear()
        await turn(100)
        count["published"] = [row.kind for row in await h.context_rows()].count("compaction")
    finally:
        for go in held:
            go.set()
        await b.lane.close()
    forms = [(row.payload["mode"], row.payload["reason"], row.payload["tokens_before"], bool(row.payload.get("checkpoint") or row.payload.get("mind") or row.payload.get("summary"))) for row in await h.context_rows() if row.kind == "compaction"]
    print("STATE", seed, count, forms, "SYNC", sync, "KEPT", [MARK.findall(str(row.payload.get("checkpoint") or ""))[:8] for row in await h.context_rows() if row.kind == "compaction"])
    assert not wrong, wrong[:2]
