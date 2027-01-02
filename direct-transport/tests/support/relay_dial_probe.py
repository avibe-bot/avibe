"""PROBE ONLY, never merged. Times dials in the offline namespace and shows what home holds.

For the sidecar with the answer of before (a Retry to every first packet) and as it is now,
a client dials with a fresh endpoint each time: by the relay alone, or by the relay and the
local way on lo together. The sidecar's lines on stderr say which handshakes it began,
finished, left unfinished or refused.
"""

import asyncio
import json
import os
import secrets
import subprocess
import sys
import time
from contextlib import AsyncExitStack

URL = "https://127.0.0.1:33443/"


async def main(binary, relay, delay, local=""):
    token = secrets.token_hex(32)
    async with AsyncExitStack() as cleanup:

        async def spawn(*argv, env=None, errors=None):
            p = await asyncio.create_subprocess_exec(*argv, stdin=-1, stdout=-1, stderr=errors, env=env)

            async def finish():
                if p.returncode is None:
                    p.kill()
                await p.wait()

            cleanup.push_async_callback(finish)
            return p

        async def line(p, prefixes):
            while data := await p.stdout.readline():
                for prefix in prefixes:
                    if data.startswith(prefix):
                        return prefix, data[len(prefix) :].strip()
            raise RuntimeError(f"child exited before {prefixes!r}")

        async def event(p, kind):
            while True:
                value = json.loads(b"{" + (await line(p, [b"{"]))[1])
                if value["type"] == kind:
                    return value
                assert value["type"] != "fatal", value

        def send(p, **value):
            p.stdin.write(json.dumps(value).encode() + b"\n")

        server = await spawn(relay, "--config-path", "relay.toml")
        while True:
            try:
                _, w = await asyncio.open_connection("127.0.0.1", 33443)
            except OSError:
                assert server.returncode is None
                await asyncio.sleep(0.1)
            else:
                w.close()
                await w.wait_closed()
                break

        async def child(role, env=None, errors=None):
            return await spawn(
                binary, "--exact", "relay_interop::" + role, "--ignored", "--nocapture", "--format", "terse",
                env=env, errors=errors,
            )

        async def accept(reader, writer):
            writer.close()

        async with await asyncio.start_server(accept, "127.0.0.1", 0) as listener:
            for variant in ("before", "first_commit_only", "now"):
                tag = f"delay_ms={delay} ways={'relay+local' if local else 'relay'} sidecar={variant}"
                env = dict(os.environ)
                env["AVIBE_PROBE_LINES"] = "1"
                if variant == "before":
                    env["AVIBE_PROBE_OLD_RETRY"] = "1"
                if variant == "first_commit_only":
                    env["AVIBE_PROBE_NO_DEDUP"] = "1"
                before = set(subprocess.run(["ss", "-H", "-uln"], capture_output=True, text=True, check=True).stdout.split())
                sidecar = await child("sidecar", env, errors=asyncio.subprocess.PIPE)
                started = time.monotonic()

                async def held(stream=sidecar.stderr, tag=tag, started=started):
                    while data := await stream.readline():
                        if data.startswith(b"PROBE "):
                            print(f"HOME {tag} at_ms={int((time.monotonic() - started) * 1000)} {data[6:].decode().strip()}", flush=True)

                reading = asyncio.create_task(held())
                send(
                    sidecar,
                    type="start",
                    protocol=1,
                    alpn="avibe-direct/1",
                    relay={"policy": "public-trial-v1"},
                    token=token,
                    max_connections=16,
                    max_streams_per_connection=4,
                    stream_addr=f"127.0.0.1:{listener.sockets[0].getsockname()[1]}",
                )
                ready = await event(sidecar, "ready")
                assert (await event(sidecar, "relay_status"))["url"] == URL
                first = ready["endpoint_id"]
                if local:
                    after = subprocess.run(["ss", "-H", "-uln"], capture_output=True, text=True, check=True).stdout.split()
                    ports = [word.rsplit(":", 1)[1] for word in after if word not in before and word.startswith("0.0.0.0:") and word.rsplit(":", 1)[1].isdigit()]
                    assert ports, after
                    first += f" 127.0.0.1:{ports[0]} 6"
                client = await child("dial_timer")
                client.stdin.write(first.encode() + b"\n")
                while True:
                    prefix, rest = await line(client, [b"KEY ", b"DIAL ", b"DONE"])
                    if prefix == b"KEY ":
                        send(sidecar, type="admission", endpoint_id=rest.decode(), ttl_seconds=60)
                        await sidecar.stdin.drain()
                        await asyncio.sleep(0.1 if local else 0.3 + 4 * int(delay) / 1000)
                        print(f"GO {tag} at_ms={int((time.monotonic() - started) * 1000)}", flush=True)
                        client.stdin.write(b"GO\n")
                    elif prefix == b"DIAL ":
                        print(f"RESULT {tag} {rest.decode()}", flush=True)
                    else:
                        break
                assert await client.wait() == 0
                send(sidecar, type="stop")
                await asyncio.wait_for(sidecar.wait(), 10)
                await reading


if __name__ == "__main__":
    asyncio.run(asyncio.wait_for(main(*sys.argv[1:]), 300))
