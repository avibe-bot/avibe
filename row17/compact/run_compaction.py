"""A long GPT conversation is compacted in the middle of a turn, on the real product, over a relay (avibe-bot/avibe#7420).

    run_compaction.py TREE OUT --rehearse          the provider is a pretend one in this process, no key, nothing leaves the machine
    vibe vault run --env PROBE_KEY=AVIBE_SG_TEST_RELAY_KEY -- run_compaction.py TREE OUT --live [--runs 3]

This process holds the key and nothing else does: it is taken out of the environment before anything is started, and is only
ever put into the Authorization header of the connection to RELAY. The Avibe under test (test_zz_compaction.py) is a child of
this process with a cleaned environment; it and its engine know a made-up key, new for each run, that opens this forwarder.

Everything else is passed on as it is, both ways, the relay's own notices too. Written down are sizes, kinds and token counts, no text.
"""
import argparse
import asyncio
import json
import os
import re
import secrets
import shutil
import signal
import sys
import tempfile
import time
from pathlib import Path

from aiohttp import ClientSession, ClientTimeout, TCPConnector, TraceConfig, WSMsgType, WSServerHandshakeError, web

RELAY = "https://ai-relay.chainbot.io"
KEY = os.environ.pop("PROBE_KEY", "")
MOST_REQUESTS = 45  # of one run; at the limit the forwarder closes and the run is over
MODEL = "gpt-6.3-astra"
# On a Mac the child and everything it starts reach this computer only; the forwarder is the one way out. A fence cannot stand
# inside another, so the scene starts the engine without its own (TRIAL_FENCED).
FENCE = ["/usr/bin/sandbox-exec", "-p", '(version 1)(allow default)(deny network-outbound (remote ip "*:*"))(allow network-outbound (remote ip "localhost:*"))'] if sys.platform == "darwin" else []
HOP = {"host", "authorization", "content-length", "connection", "upgrade", "transfer-encoding", "accept-encoding", "keep-alive", "te", "trailer"}


class Stopped(Exception):
    pass


class Forwarder:
    def __init__(self, target: str, key: str, guest: str):
        self.target, self.key, self.guest, self.rows, self.stopped = target, key, guest, [], None

    def session(self) -> ClientSession:
        async def no_redirect(*_):
            raise Stopped("the relay redirects; nothing follows")

        trace = TraceConfig()
        trace.on_request_redirect.append(no_redirect)
        return ClientSession(trust_env=False, trace_configs=[trace], connector=TCPConnector(ssl=True), auto_decompress=False,
                             timeout=ClientTimeout(total=None, sock_connect=30, sock_read=600))

    def opens(self, request: web.Request) -> bool:
        return secrets.compare_digest(request.headers.get("Authorization", ""), f"Bearer {self.guest}")

    def headers(self, request: web.Request) -> dict:
        kept = {k: v for k, v in request.headers.items() if k.lower() not in HOP and not k.lower().startswith("sec-websocket")}
        return {**kept, "Authorization": f"Bearer {self.key}", "Accept-Encoding": "identity"}

    def note(self, road: str, raw: str | bytes) -> dict:
        if len(self.rows) >= MOST_REQUESTS:
            self.stopped = f"more than {MOST_REQUESTS} requests"
            raise Stopped(self.stopped)
        body = json.loads(raw)
        whole = raw if isinstance(raw, str) else raw.decode()
        row = {"n": len(self.rows) + 1, "at": round(time.time(), 2), "road": road, "bytes": len(whole.encode()), "items": len(body.get("input", [])),
               "goes_on": "previous_response_id" in body, "summary": "<context-checkpoint-request>" in whole, "model": body.get("model"), "notices": []}
        self.rows.append(row)
        return row

    def seen(self, row: dict | None, text: str) -> None:
        """The key may never come back. The kinds of events and the counts are noted."""
        if self.key and self.key in text:
            self.stopped = "THE KEY CAME BACK in an answer"
            raise Stopped(self.stopped)
        if row is None:
            return
        for line in text.splitlines():
            line = line.removeprefix("data:").strip()
            if not line.startswith("{"):
                continue
            try:
                event = json.loads(line)
            except ValueError:
                continue
            kind = str(event.get("type"))
            if kind == "error" or kind.startswith("response.") and kind.split(".")[1] in ("completed", "failed", "incomplete"):
                answer = event.get("response") or {}
                error = event.get("error") or answer.get("error") or {}
                usage = answer.get("usage") or {}
                row.update(end=kind, seconds=round(time.time() - row["at"], 1), error={k: str(error.get(k))[:80] for k in ("type", "code", "param") if error.get(k)} or None,
                           read=usage.get("input_tokens"), cached=(usage.get("input_tokens_details") or {}).get("cached_tokens"), wrote=usage.get("output_tokens"))
            elif not kind.startswith("response.") or kind == "response.metadata":
                row["notices"].append(kind[:60])

    async def handle(self, request: web.Request) -> web.StreamResponse:
        if not self.opens(request):
            return web.Response(status=401, text="not for you")
        if request.path != "/v1/responses":
            return web.Response(status=404, text="only /v1/responses")
        return await (self.post(request) if request.method == "POST" else self.socket(request))

    async def post(self, request: web.Request) -> web.StreamResponse:
        raw = await request.read()
        row = self.note("http", raw)
        async with self.session() as session, session.post(self.target + "/v1/responses", data=raw, headers=self.headers(request), allow_redirects=False) as far:
            row["status"] = far.status
            reply = web.StreamResponse(status=far.status, headers={"Content-Type": far.headers.get("Content-Type", "text/event-stream")})
            await reply.prepare(request)
            rest, tail = b"", b""
            async for piece in far.content.iter_any():
                if self.key and self.key.encode() in tail + piece:
                    self.seen(None, (tail + piece).decode(errors="replace"))
                tail = (tail + piece)[-200:]
                await reply.write(piece)
                *lines, rest = (rest + piece).split(b"\n")
                self.seen(row, b"\n".join(lines).decode(errors="replace"))
            self.seen(row, rest.decode(errors="replace"))
            await reply.write_eof()
            return reply

    async def socket(self, request: web.Request) -> web.StreamResponse:
        near = web.WebSocketResponse(max_msg_size=0, compress=False)
        async with self.session() as session:
            try:
                far = await session.ws_connect(self.target + "/v1/responses", headers=self.headers(request), max_msg_size=0, compress=0)
            except WSServerHandshakeError as error:
                self.rows.append({"n": len(self.rows) + 1, "at": round(time.time(), 2), "road": "connection", "status": error.status, "end": "refused"})
                return web.Response(status=error.status)
            await near.prepare(request)
            now: list[dict] = []

            async def back() -> None:
                async for message in far:
                    if message.type is WSMsgType.TEXT:
                        self.seen(now[-1] if now else None, message.data)
                        await near.send_str(message.data)
                    elif message.type is WSMsgType.BINARY:
                        self.seen(None, message.data.decode(errors="replace"))
                        await near.send_bytes(message.data)
                await near.close(code=far.close_code or 1000)

            reader = asyncio.create_task(back())
            try:
                async for message in near:
                    if message.type is WSMsgType.TEXT:
                        now.append(self.note("connection", message.data))
                        await far.send_str(message.data)
                    elif message.type is WSMsgType.BINARY:
                        await far.send_bytes(message.data)
            finally:
                reader.cancel()
                await asyncio.gather(reader, return_exceptions=True)
                await far.close()
        return near


class Pretend:
    """Only for --rehearse: a provider that reads the files one by one, writes the summary, and remembers per connection."""

    def __init__(self, sends: bool):
        self.sends, self.told, self.rounds, self.n = sends, False, 0, 0

    def answer(self, items: list) -> list[dict]:
        whole = json.dumps(items, ensure_ascii=False)
        self.n += 1
        call = lambda name, **arguments: {"type": "function_call", "id": f"fc_{self.n}", "call_id": f"call_{self.n}", "name": name, "arguments": json.dumps(arguments), "status": "completed"}  # noqa: E731
        say = lambda text: {"type": "message", "id": f"msg_{self.n}", "role": "assistant", "status": "completed", "content": [{"type": "output_text", "text": text, "annotations": []}]}  # noqa: E731
        if "<context-checkpoint-request>" in whole:
            self.rounds += 1
            scratch = re.search(r"Your scratch directory is (\S+?)\. It holds", whole)[1]
            if self.rounds == 1:
                item = call("edit", path=f"{scratch}/mind.md", edits=[{"oldText": "(none yet: mission)", "newText": "- [ ] Read the parts one after the other and add up their numbers."}])
            elif self.rounds == 2:
                item = call("edit", path=f"{scratch}/mind.md", edits=[{"oldText": "(none yet: agreements)", "newText": "- One file at a time; each names the next."}])
            else:
                item = say("<checkpoint>\n# 6. Now\n## Current step\n- Reading the parts of the ledger one after the other and adding up their numbers; the last results stand behind this and are read again word for word, nothing else is open, nobody waits for anything but the total.\n## Next steps\n1. Read the file that the last part names, until one names none, and then say the total in one line.\n</checkpoint>")
        elif "Say hello" in whole and "ledger" not in whole:
            item = say("Hello.")
        else:
            outputs = [each for each in items if each.get("type") == "function_call_output"]
            last = json.dumps(outputs[-1]) if outputs else ""
            named = re.search(r"THE NEXT PART IS (\S+?\.txt)", last)
            first = re.search(r"Begin with (\S+?\.txt)", whole)
            if named or not outputs:
                item = call("read", path=(named or first)[1])
            elif self.sends and not self.told:
                self.told = True
                item = call("bash", command=f"vibe send ses_main <<'MSG_END'\nTOTAL {self.total}\nMSG_END")
            else:
                item = say("{}" if self.sends else f"TOTAL {self.total}")
        begun = {**item, "status": "in_progress", **({"arguments": ""} if "arguments" in item else {"content": []})}
        shown = ({"type": "response.function_call_arguments.delta", "output_index": 0, "item_id": item["id"], "delta": item["arguments"]} if "arguments" in item
                 else {"type": "response.output_text.delta", "output_index": 0, "content_index": 0, "item_id": item["id"], "delta": item["content"][0]["text"]})
        response = {"id": f"resp_{self.n}_{secrets.token_hex(3)}", "object": "response", "status": "in_progress", "output": []}
        size = len(whole) // 4 + 9000  # the instructions and the tools
        return [{"type": "response.created", "response": response}, {"type": "response.output_item.added", "output_index": 0, "item": begun}, shown,
                {"type": "response.output_item.done", "output_index": 0, "item": item},
                {"type": "response.completed", "response": {**response, "status": "completed", "output": [item], "usage": {
                    "input_tokens": size, "input_tokens_details": {"cached_tokens": 0}, "output_tokens": 20, "total_tokens": size + 20}}}]

    async def handle(self, request: web.Request) -> web.StreamResponse:
        if request.method == "POST":
            events = self.answer((await request.json())["input"])
            return web.Response(content_type="text/event-stream", text="".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events))
        socket, memory = web.WebSocketResponse(max_msg_size=0, compress=False), {}
        await socket.prepare(request)
        async for message in socket:
            body = json.loads(message.data)
            items = memory.get(body.get("previous_response_id"), []) + body["input"]
            events = self.answer(items)
            await socket.send_json({"type": "codex.rate_limits", "made_up": True})  # as the relay does
            for event in events:
                await socket.send_json(event)
            memory = {events[-1]["response"]["id"]: items + events[-1]["response"]["output"]}
        return socket


async def serve(handler) -> tuple[web.AppRunner, int]:
    app = web.Application(client_max_size=64 << 20)
    app.router.add_route("*", "/{tail:.*}", handler)
    runner = web.AppRunner(app, access_log=None, shutdown_timeout=2)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    return runner, site._server.sockets[0].getsockname()[1]


async def once(tree: Path, out: Path, live: bool, number: int) -> dict:
    guest, pretend, runners = "sk-made-up-" + secrets.token_hex(16), Pretend(sends=number % 2 == 0), []
    target = RELAY
    if not live:
        runner, port = await serve(pretend.handle)
        runners.append(runner)
        target = f"http://127.0.0.1:{port}"
    forwarder = Forwarder(target, KEY if live else "sk-the-real-one-of-the-rehearsal", guest)
    runner, port = await serve(forwarder.handle)
    runners.append(runner)
    home = Path(tempfile.mkdtemp(prefix="c-", dir=os.environ.get("TRIAL_TMP") or None))
    numbers = [secrets.randbelow(80) + 11 for _ in range(6)]
    pretend.total = sum(numbers)
    report, log = out / f"run{number}.json", out / f"run{number}.log"
    keep = {k: os.environ[k] for k in ("PATH", "LANG", "TMPDIR", "VIBE_MODEL_HUB_ENGINE_MANIFEST_PATH", "SYSTEMROOT") if k in os.environ}
    env = {**keep, "HOME": str(home), "AVIBE_HOME": str(home / ".avibe"), "PYTHONDONTWRITEBYTECODE": "1", "TRIAL_URL": f"http://127.0.0.1:{port}/v1",
           "TRIAL_GUEST": guest, "TRIAL_MODEL": MODEL, "TRIAL_NUMBERS": json.dumps(numbers), "TRIAL_REPORT": str(report), "TRIAL_FENCED": "1" if FENCE else ""}
    assert not live or KEY not in json.dumps(env)
    report.unlink(missing_ok=True)
    try:
        with log.open("wb") as sink:
            child = await asyncio.create_subprocess_exec(*FENCE, sys.executable, "-m", "pytest", "-q", "-s", "-m", "e2e_model_hub", "-p", "no:cacheprovider", f"--basetemp={home}/t",
                                                         "tests/e2e/test_zz_compaction.py", cwd=tree, env=env, stdout=sink, stderr=sink, start_new_session=True)
            ends = time.monotonic() + 15 * 60
            while child.returncode is None and time.monotonic() < ends and not forwarder.stopped:
                await asyncio.sleep(0.5)
            if child.returncode is None:
                forwarder.stopped = forwarder.stopped or "longer than 15 minutes"
                os.killpg(child.pid, signal.SIGTERM)
                await asyncio.sleep(5)
                if child.returncode is None:
                    os.killpg(child.pid, signal.SIGKILL)
                await child.wait()
    finally:
        for each in runners:
            await each.cleanup()
        shutil.rmtree(home, ignore_errors=True)
    said = json.loads(report.read_text()) if report.exists() else {"verdict": {"the scene came to its end": False}}
    said.update(run=number, live=live, stopped=forwarder.stopped, requests=forwarder.rows, home_gone=not home.exists())
    said["verdict"]["nothing was stopped"] = forwarder.stopped is None
    text = json.dumps(said, ensure_ascii=False, indent=1)
    assert not live or KEY not in text and KEY.encode() not in log.read_bytes()
    report.write_text(text)
    return said


def spent(rows: list[dict]) -> dict:
    read, cached, wrote = (sum(row.get(k) or 0 for row in rows) for k in ("read", "cached", "wrote"))
    return {"requests": len(rows), "input": read, "of it cached": cached, "output": wrote}


async def main() -> int:
    ask = argparse.ArgumentParser()
    ask.add_argument("tree", type=Path)
    ask.add_argument("out", type=Path)
    ask.add_argument("--live", action="store_true")
    ask.add_argument("--rehearse", action="store_true")
    ask.add_argument("--runs", type=int, default=1)
    ask.add_argument("--first", type=int, default=1)
    args = ask.parse_args()
    if args.live == args.rehearse or args.live and not KEY or args.rehearse and KEY:
        raise SystemExit("either --live with PROBE_KEY or --rehearse without it")
    args.out.mkdir(parents=True, exist_ok=True)
    shutil.copy(Path(__file__).with_name("test_zz_compaction.py"), args.tree / "tests/e2e/test_zz_compaction.py")
    good = 0
    try:
        for number in range(args.first, args.first + args.runs):
            said = await once(args.tree.resolve(), args.out.resolve(), args.live, number)
            print(f"run {number}, {'live' if args.live else 'rehearsal'}: {json.dumps(spent(said['requests']))}")
            for what, held in said["verdict"].items():
                print(f"  {'yes' if held else 'NO '}  {what}")
            print("  requests:", " ".join(f"{r['road'][0]}{'+' if r.get('goes_on') else ''}{'S' if r.get('summary') else ''}{r.get('bytes', 0) // 1000}k" for r in said["requests"]))
            print("  notices of the relay:", sorted({n for r in said["requests"] for n in r.get("notices", [])}) or "none", "| facts:", json.dumps(said.get("facts"), ensure_ascii=False)[:900], flush=True)
            counts = all(said["verdict"].values())
            good += counts
            if said["stopped"]:
                print("  STOPPED:", said["stopped"])
                break
    finally:
        (args.tree / "tests/e2e/test_zz_compaction.py").unlink(missing_ok=True)
    print(f"RESULT {good} of {args.runs} runs count")
    return 0 if good == args.runs else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
