"""Only synthetic data. Diagnostic forced scans are not a loaded service benchmark."""

import asyncio
from collections import Counter
from dataclasses import replace
import gc
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
import time


def measure(stage):
    gc.collect(2)
    times = []
    for _ in range(3):
        t = time.perf_counter_ns()
        n = gc.collect(2)
        times.append(round((time.perf_counter_ns() - t) / 1e6, 2))
        assert n >= 0
    from scripts.gc_pair import memory

    rss = memory()["VmRSS"]
    counts = Counter(type(o).__name__ for o in gc.get_objects())
    print(
        "SCAN",
        json.dumps(dict(stage=stage, forced_ms=times, rss_kib=rss, n=sum(counts.values()), top=counts.most_common(14))),
        flush=True,
    )


async def observe(native, width):
    import httpx
    from core.agent_core.ai.openai_responses import OpenAIResponsesAdapter
    from core.agent_core.ai.provider import Done, ThreadObservation
    from core.agent_core.cancel import CancelToken
    from core.agent_core.harness.context import conversation_history
    from tests.agent_core.ai.test_provider_adapters import _request
    from scripts.gc_pair import batch
    import main

    main.observe_service_startup()
    assert main.configure_service_gc()
    gc.collect(2)
    gc.freeze()
    print("CASE", native, width, flush=True)
    measure("base")
    # No extra wire tree is retained by the fixture. Canonical rows and request
    # preparation use the same object shape and call/result count on both paths.
    rows = [batch(i, 1080)[0] for i in range(width)]
    measure("rows")
    histories = [conversation_history(entries, True) for entries in rows]
    measure("projection + detached messages")
    release = asyncio.Event()
    ready = asyncio.Event()
    sent = []
    response = dict(
        type="response.completed",
        response=dict(
            id="resp_fixture",
            status="completed",
            output=[dict(type="message", id="msg_demo", content=[dict(type="output_text", text="done")])],
            usage=dict(input_tokens=2, output_tokens=1),
        ),
    )
    served = dict(provider="openai", api="openai_responses", model="model-x", source="src_native001")

    class Delayed(httpx.AsyncByteStream):
        async def __aiter__(self):
            if len(sent) == width:
                ready.set()
            await release.wait()
            added = dict(type="response.output_item.added", output_index=0, item=dict(type="message", id="msg_demo"))
            delta = dict(type="response.output_text.delta", output_index=0, delta="done")
            for frame in (added, delta, response):
                if native:
                    yield json.dumps(dict(event=frame)).encode() + b"\n"
                else:
                    yield b"data: " + json.dumps(frame).encode() + b"\n\n"
            if native:
                yield (
                    json.dumps(
                        dict(
                            disposition="committed",
                            parent=dict(association="fixture", response="resp_fixture"),
                            frame_bytes=30,
                        )
                    ).encode()
                    + b"\n"
                )

    async def handle(packet):
        assert packet.url.path.endswith("/native") == native
        sent.append((len(packet.content), hashlib.sha256(packet.content).hexdigest()))
        headers = {
            "x-avibe-served-hop": json.dumps(served),
            "content-type": "application/x-ndjson" if native else "text/event-stream",
        }
        return httpx.Response(200, headers=headers, stream=Delayed())

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:

        async def one(i):
            req = _request("openai_responses", base_url="http://127.0.0.1/vibey/v1", messages=histories[i][1])
            ep = replace(
                req.endpoint,
                via_hub=True,
                source_id=served["source"],
                source_identity="fixture-id",
                native_responses_grant="fixture-grant" if native else None,
            )
            req = replace(req, endpoint=ep, thread_observation=ThreadObservation(f"fixture_{i}"))
            adapter = OpenAIResponsesAdapter(client=client, gateway=True)
            last = [e async for e in adapter.stream(req, CancelToken())][-1]
            assert isinstance(last, Done), type(last).__name__
            assert last.message.content[0].text == "done"
            return last.message.content[0].text

        tasks = [asyncio.create_task(one(i)) for i in range(width)]
        barrier = asyncio.create_task(ready.wait())
        try:
            await asyncio.wait([barrier, *tasks], timeout=120, return_when=asyncio.FIRST_COMPLETED)
            if not ready.is_set():
                for task in tasks:
                    if task.done():
                        task.result()
                raise RuntimeError("not all streams ready")
            await asyncio.sleep(0)
            measure("after upload, awaiting first byte")
        finally:
            release.set()
        answers = await asyncio.gather(*tasks)
        assert len(sent) == len(answers) == width
        print(
            "PARITY",
            native,
            width,
            sum(n for n, _ in sent),
            hashlib.sha256(json.dumps(sorted(sent)).encode()).hexdigest(),
            len(answers),
            flush=True,
        )
        measure("after replies")
    histories.clear()
    rows.clear()
    measure("released")
    gc.unfreeze()


if __name__ == "__main__":
    assert sys.platform == "linux" and sys.flags.isolated and sys.dont_write_bytecode and __debug__
    assert os.environ["GITHUB_ACTIONS"] == "true"
    repo = Path.cwd()
    sys.path.insert(0, str(repo))
    from scripts.test_letters import isolate

    root = Path(tempfile.mkdtemp(dir=os.environ["RUNNER_TEMP"], prefix="stream-heap-"))
    isolate(root, repo)
    asyncio.run(observe(sys.argv[1] == "native", int(sys.argv[2])))
