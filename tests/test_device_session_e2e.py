"""Paired hardware crosses a real child/UDS into the ordinary durable Session."""
from __future__ import annotations

import asyncio
import json
import base64
from contextlib import suppress
from dataclasses import replace
import io
import math
import os
from pathlib import Path
import struct
import tempfile
from types import SimpleNamespace
from uuid import uuid4
import wave

import aiohttp
import httpx
import pytest
from sqlalchemy import select

from config import paths
from config.v2_config import V2Config
from core import internal_server
from core.agent_core.ai.provider import Done
from core.agent_core.messages import ToolCallBlock, text
from core.agent_core.tools.base import ToolResult
from core.bots import BotService
from core.handlers.message_handler import MessageHandler
from core.message_dispatcher import ConsolidatedMessageDispatcher
from modules.agents.base import AgentRequest
from storage import voice_hardware_setting
from storage.db import get_cached_sqlite_engine
from storage.importer import ensure_sqlite_state
from storage.models import message_deliveries, messages, session_turns
from tests.agent_core.fakes import FakeTool, assistant
from tests.fixtures.voice_codec import voice_codec  # noqa: F401
from tests.test_device_pairing_v2 import Device, _pinned_context, _port
from tests.test_internal_server import _build_controller_double
from tests.test_vibey_agent import _Harness, published  # noqa: F401
from vibe import voicebox_settings

pytestmark = [pytest.mark.asyncio, pytest.mark.skipif(os.name == "nt", reason="POSIX managed device listener")]
QUESTION = "请检查测试文件，然后告诉我结果。"
ANSWER = "检查完成，测试文件包含三个字。"


@pytest.fixture
def device_home(tmp_path, monkeypatch):
    """Keep the whole child environment test-owned and Unix paths below 104 bytes."""
    with tempfile.TemporaryDirectory(prefix="dvse-", dir="/tmp") as directory:
        home = Path(directory).resolve()
        for name, suffix in {
            "HOME": "", "AVIBE_HOME": ".avibe", "AVAULT_HOME": ".avault",
            "XDG_CONFIG_HOME": ".config", "XDG_DATA_HOME": ".local/share",
            "XDG_CACHE_HOME": ".cache", "XDG_STATE_HOME": ".local/state",
            "XDG_RUNTIME_DIR": ".run", "CODEX_HOME": ".codex", "CLAUDE_CONFIG_DIR": ".claude",
        }.items():
            monkeypatch.setenv(name, str(home / suffix))
        monkeypatch.setattr(Path, "home", lambda: home)
        checkout = Path(__file__).resolve().parents[1]
        monkeypatch.setenv("PYTHONPATH", os.pathsep.join((str(checkout), str(checkout / "packaging/avibe-device"))))
        assert paths.get_state_dir().is_relative_to(home)
        assert voicebox_settings.state_dir().is_relative_to(home)
        # Representative writes precede listener launch and use the production resolvers.
        V2Config.default().save()
        ensure_sqlite_state()
        assert paths.get_config_path().is_relative_to(home)
        yield home


@pytest.fixture
def device_codec(request):
    from tests.fixtures.voice_codec import system_opus

    # Keep this wrapper synchronous so pytest-asyncio resolves the async
    # device_home fixture outside a running event loop on hosts with libopus,
    # while hosts without libopus skip immediately before initializing SQLite.
    system_opus()
    request.getfixturevalue("device_home")
    return request.getfixturevalue("voice_codec")


async def _until(predicate, description, *, timeout=8):
    try:
        async with asyncio.timeout(timeout):
            while not predicate():
                await asyncio.sleep(.01)
    except TimeoutError:
        pytest.fail(description)


async def _require_device_restore(controller, server, monkeypatch):
    import threading
    from avibe_device import listener_log
    from core.device_listener import ManagedListeners

    target = voicebox_settings.DEFAULT_MODEL
    root = voicebox_settings.state_dir(target).absolute()
    ensure, event = ManagedListeners.ensure_async, listener_log.event
    evidence = []
    spawned, exited = threading.Event(), threading.Event()

    async def observe(manager, model, *, startup=False):
        try:
            return await ensure(manager, model, startup=startup)
        except Exception as error:
            if startup and model == target:
                # The host logs only a refusal code. Preserve its origin, never exception text.
                tb = error.__traceback__
                while tb.tb_next:
                    tb = tb.tb_next
                code = error.code if isinstance(error, voicebox_settings.VoiceboxError) else None
                reason = code if code in voicebox_settings.ERROR_STATUS else type(error).__name__
                site = tb.tb_frame.f_code
                evidence.append(f"{reason} at {Path(site.co_filename).name}:{tb.tb_lineno} ({site.co_name})")
                cause = error.__cause__ or error.__context__
                if cause is not None:
                    evidence.append(type(cause).__name__)
                if isinstance(cause, OSError):
                    evidence.append(f"errno={cause.errno}")
            raise

    def record(path, action, origin, **fields):
        event(path, action, origin, **fields)
        if path == root and action == "spawn":
            spawned.set()
        if path == root and action == "exit":
            labels = sorted(listener_log.DIAGNOSTICS.intersection(fields["stderr"]))
            evidence.append(f"exit={fields['exit_code']} diagnostics={labels}")
            exited.set()

    with monkeypatch.context() as probe:
        probe.setattr(ManagedListeners, "ensure_async", observe)
        probe.setattr(listener_log, "event", record)
        await _until(lambda: controller._internal_server_listening.is_set() or server.done(), "UDS readiness")
        if server.done():
            server.result()
        # Optional restore completes even on failure. These tests require its actual child.
        await asyncio.wait_for(asyncio.shield(controller._device_listener_restore_task), 12)
        listeners = controller.device_listeners
        owned = listeners._launches.get(target)
        if owned is not None:
            if await asyncio.to_thread(listeners._live, *owned):
                return
            evidence.append("registered launch no longer live")
        # Already failed. Collect only the reaper's diagnostic, never retry startup or readiness.
        if spawned.is_set() and not await asyncio.to_thread(exited.wait, 1):
            evidence.append("exit not recorded")
        pytest.fail("No live managed listener after restore: " + ("; ".join(evidence) or "no launch recorded"))


@pytest.fixture
async def device_runtime(device_codec, device_home, tmp_path, monkeypatch, published):  # noqa: F811
    """Surface's actual Unix listener and dispatch owner, with the real Vibey adapter."""
    engine = get_cached_sqlite_engine()
    with BotService() as bots:
        bot = bots.ensure_main_bot()
        bots.store.update("main", model="test-model")
    entered, release, finished = (asyncio.Event() for _ in range(3))
    effect = tmp_path / "completed.txt"

    async def check_file(arguments, context):
        entered.set()
        await release.wait()
        effect.write_text("已完成", encoding="utf-8")
        finished.set()
        return ToolResult((text(effect.read_text(encoding="utf-8")),))

    tool = FakeTool("check_file", execute=check_file)
    speech_receipts = []

    async def send_reply(arguments, context):
        from core.control_requests import new_request
        from core.handlers.cli_requests import handle_control_request
        from core.speech_route import ENV

        request = replace(new_request("message.send", {
            "message": arguments["message"], "address": arguments.get("address", "main"), "queue": False,
            "no_reply": False, "speech_call": context.env[ENV], "operation_key": uuid4().hex,
        }), caller_env={"AVIBE_SESSION_ID": context.session_id})
        response = await handle_control_request(controller, request.to_payload())
        assert response["payload"]["ok"], response
        speech_receipts.append(response["payload"])
        return ToolResult((text("Sent"),))

    # The real Agent loop supplies the foreground speech token to its bash
    # tool. Only shell execution is replaced; message.send writes its own reply.
    send = FakeTool("bash", execute=send_reply)
    harness = _Harness(engine, tmp_path, "avibe", [
        [Done(assistant("", calls=(ToolCallBlock(id="check_1", name="check_file", arguments={}),)))],
        [Done(assistant("", calls=(ToolCallBlock(id="send_1", name="bash", arguments={"message": ANSWER}),)))],
        [Done(assistant("<silent>Completed.</silent>"))],
    ], tools=[tool, send], session_id=bot.session_id)
    controller = _build_controller_double()
    for name, value in vars(harness.controller).items():
        if name not in {"session_turns", "agent_service", "message_dispatcher"}:
            setattr(controller, name, value)
    controller.config = V2Config.default()
    controller.config.reply_enhancements = True
    controller.processing_indicator = None
    controller.auth_recovery = None
    controller.vibey_recovery = None
    controller.device_chat = None
    controller.device_listeners = None
    controller.device_sessions = None
    controller._delivery_recovery_complete = None
    controller._loop_watchdog = None
    controller._internal_server_listening = asyncio.Event()
    from core.vibe_agents import VibeAgentStore
    controller.vibe_agent_store = VibeAgentStore()
    harness.agent.controller = controller
    controller.get_im_client_for_context = harness.controller.get_im_client_for_context
    controller.get_settings_manager_for_context = harness.controller.get_settings_manager_for_context
    controller._get_settings_key = harness.controller._get_settings_key
    controller.message_dispatcher = ConsolidatedMessageDispatcher(controller)
    controller.emit_agent_message = controller.message_dispatcher.emit_agent_message

    async def prepare(context, *, human):
        return await MessageHandler.prepare_input_metadata(controller.message_handler, context, human=human)

    async def user_name(*args, **kwargs):
        return "Owner"

    async def handle(context, body, **kwargs):
        sid = controller._session_id_from_context(context)
        target = context.platform_specific["agent_session_target"]
        await harness.agent.handle_message(AgentRequest(
            context=context, message=body, user_message=body,
            working_path=str(tmp_path), base_session_id=sid, composite_session_id=sid,
            session_key=controller._get_session_key(context), vibe_agent_model="test-model",
            vibe_agent_name=target["agent_name"], vibe_agent_id=target["agent_id"],
            input_metadata=await prepare(context, human=True),
        ))

    controller.message_handler = SimpleNamespace(
        handle_user_message=handle, prepare_input_metadata=prepare, _input_user_name=user_name,
    )

    def native_start(context, **kwargs):
        turn = context.platform_specific["turn_token"]
        return controller.session_turns.on_native_start(
            context, backend="vibey", runtime_key=controller._get_session_key(context), runtime_turn_id=turn,
        )

    controller.agent_service = SimpleNamespace(
        mark_runtime_turn_started=native_start, release_runtime_turn=lambda *a, **kw: None,
    )
    # The real terminal callback/sink owns release; the internal-server double's
    # default mark_turn_complete also invents a native start, which is not used here.
    def mark_complete(context, *, settled_by=None):
        from core.message_context import resolve_turn_sink_key
        sink = controller.get_turn_sink(resolve_turn_sink_key(controller, context))
        if sink:
            sink["settled_by"] = settled_by
            sink["done_event"].set()
    controller.mark_turn_complete = mark_complete

    calls, speech_texts = [], []

    async def audio_provider(config, action, value, **_):
        from core.handlers.device_voice import _wav

        calls.append(action)
        if action == "transcribe":
            _wav(base64.b64decode(value, validate=True), input_audio=True)
            return {"text": QUESTION}
        assert action == "speech"
        speech_texts.append(value)
        with io.BytesIO() as output:
            with wave.open(output, "wb") as wav:
                wav.setparams((1, 2, 24000, 0, "NONE", "not compressed"))
                wav.writeframes(bytes(1920 * 3))
            return {"audio": base64.b64encode(output.getvalue()).decode("ascii")}
    # Fixed prompts also check the current paired instance at playback. Keep
    # this synthetic identity separate from the provider, which does no I/O.
    monkeypatch.setattr("core.audio_asr.AudioAsrService._runtime_config", lambda _: SimpleNamespace(
        base_url="http://127.0.0.1:0", instance_id="fixture", device_secret="fixture"))
    monkeypatch.setattr("core.handlers.device_voice.cloud_audio", audio_provider)
    monkeypatch.setattr(voicebox_settings, "lan_address", lambda: "127.0.0.1")
    monkeypatch.setattr(voicebox_settings, "LISTENER_PORT", _port())
    with engine.begin() as conn:
        voice_hardware_setting.set_enabled(conn, True)
        voice_hardware_setting.set_desired_running(conn, voicebox_settings.DEFAULT_MODEL, True)
    socket_path = device_home / "ipc.sock"
    monkeypatch.setenv("VIBE_INTERNAL_DISPATCH_SOCKET", str(socket_path))
    server = asyncio.create_task(internal_server.serve(controller, socket_path=socket_path))
    try:
        await _require_device_restore(controller, server, monkeypatch)
        yield SimpleNamespace(controller=controller, harness=harness, engine=engine, entered=entered,
                              release=release, finished=finished, effect=effect, tool=tool, calls=calls, speech_texts=speech_texts,
                              published=published, home=device_home, session_id=bot.session_id, speech_receipts=speech_receipts)
    finally:
        release.set()
        try:
            # Startup restore may already have launched before the test body.
            # Always stop and join its actual Popen, even on setup/assertion failure.
            from avibe_device import v2_service
            from core.device_listener import ManagedListeners

            listeners = controller.device_listeners
            if isinstance(listeners, ManagedListeners):
                await asyncio.to_thread(v2_service.stop, voicebox_settings.state_dir())
                for _, child in tuple(listeners._launches.values()):
                    await asyncio.to_thread(child.wait, timeout=5)
        finally:
            turns = list(controller.session_turns.in_flight.values())
            for turn in turns:
                turn.task.cancel()
            await asyncio.gather(*(turn.task for turn in turns), return_exceptions=True)
            server.cancel()
            with suppress(asyncio.CancelledError):
                await server
            controller.vibe_agent_store.close()


async def test_disconnect_during_tool_keeps_the_bound_session_reply(device_runtime, monkeypatch):
    """Voice waiting ends; real admitted work completes and publishes its committed Web row once."""
    from avibe_device import v2_service
    from avibe_device.codec import Codec
    from avibe_device.host import Host, HostFailure
    from avibe_device.server import AUDIO
    from avibe_device.v2 import Identity
    from core.device_listener import ManagedListeners
    from vibe import ui_server

    runtime = device_runtime
    listeners = runtime.controller.device_listeners
    assert isinstance(listeners, ManagedListeners)
    root = voicebox_settings.state_dir()
    assert root.is_relative_to(runtime.home)
    launch = await listeners.ensure_async(voicebox_settings.DEFAULT_MODEL)
    assert launch.pid != os.getpid() and launch.root == root
    address = v2_service.status(root)["listener"]
    base = f'https://127.0.0.1:{address["port"]}/device/v2'
    board = Device(Identity(root).fingerprint())
    try:
        # An ordinary local client has the general IPC bearer, but no managed
        # listener identity. This exercises the actual parent-process UDS peer.
        with pytest.raises(HostFailure, match="device_voice_unavailable"):
            await Host().call("status")
        async with aiohttp.ClientSession(trust_env=False) as client:
            pin = _pinned_context(root)
            async with client.post(base + "/claim", json=board.claim_body(), ssl=pin) as response:
                assert response.status == 200
                claimed = await response.json()
            assert v2_service.bind(root, code=claimed["code"], bot="main")["paired"]
            async with client.ws_connect(base + "/ws", headers=board.ws_headers(), ssl=pin) as ws:
                await ws.send_json({"type": "hello", "version": 2, "features": {"avibe_voice": 1}, "audio_params": AUDIO})
                hello = await ws.receive_json(timeout=8)
                assert hello["type"] == "hello"
                await ws.send_json({"type": "listen", "state": "detect", "protocol_version": 1,
                                    "route_revision": 4, "wakeword_id": "xiaowai-xiaowai", "session_id": hello["session_id"]})
                start = await ws.receive_json(timeout=8)
                assert start["type"] == "listen" and start["state"] == "start"
                await ws.send_json(start)
                codec = Codec()
                pcm = struct.pack("<960h", *[int(6000 * math.sin(2 * math.pi * 440 * i / 16000)) for i in range(960)])
                for frame in [pcm] * 4 + [bytes(1920)] * 14:
                    await ws.send_bytes(codec.encode(frame))
                    await asyncio.sleep(.002)
                stop = await ws.receive_json(timeout=8)
                assert stop == {**start, "state": "stop"}
                await ws.send_json(stop)
                await asyncio.wait_for(runtime.entered.wait(), 8)
                speech = await ws.receive_json(timeout=8)
                assert speech["type"] == "tts" and speech["state"] == "start"
                assert speech["request_id"] == start["request_id"]
                assert not runtime.effect.exists() and not runtime.release.is_set()
                assert runtime.calls == ["transcribe", "speech"]
                assert runtime.speech_texts == ["I'll ask Vibey to handle it."]
                assert runtime.session_id in runtime.controller.session_turns.in_flight
                [conversation] = runtime.controller.device_sessions.conversations.values()
                assert conversation.binding.launch == launch
                await ws.close()
            # The device disconnects before acknowledging the handoff envelope.
            # Work remains owned by the shared Session turn.
            await _until(lambda: not runtime.controller.device_sessions.conversations, "device wait closed")
            assert runtime.session_id in runtime.controller.session_turns.in_flight
            assert not runtime.finished.is_set()
            runtime.release.set()
            await asyncio.wait_for(runtime.finished.wait(), 8)
            await _until(lambda: runtime.session_id not in runtime.controller.session_turns.in_flight, "Session terminal")
            # A new managed listener and owner recover the committed reply
            # without another transcript, even if no completion tick survived.
            child = listeners._launches[voicebox_settings.DEFAULT_MODEL][1]
            await asyncio.to_thread(v2_service.stop, root)
            await asyncio.to_thread(child.wait, timeout=5)
            from core.handlers.device_session import DeviceSessions
            previous_owner = runtime.controller.device_sessions
            runtime.controller.device_sessions = DeviceSessions(runtime.controller, listeners, previous_owner.wakes)
            restarted = await listeners.ensure_async(voicebox_settings.DEFAULT_MODEL)
            assert restarted.launch_id != launch.launch_id
            address = v2_service.status(root)["listener"]
            base = f'https://127.0.0.1:{address["port"]}/device/v2'
            from tests.test_device_host_compatibility import _drain

            async with client.ws_connect(base + "/ws", headers=board.ws_headers(), ssl=pin) as ws:
                await ws.send_json({"type": "hello", "version": 2, "features": {"avibe_voice": 1}, "audio_params": AUDIO})
                hello = await ws.receive_json(timeout=8)
                await ws.send_json({"type": "listen", "state": "detect", "protocol_version": 1,
                                    "route_revision": 4, "wakeword_id": "xiaowai-xiaowai", "session_id": hello["session_id"]})
                start = await ws.receive_json(timeout=8)
                assert start["type"] == "listen" and start["state"] == "start"
                await ws.send_json(start)
                stop = await ws.receive_json(timeout=8)
                assert stop == {**start, "state": "stop"}
                await ws.send_json(stop)
                # Exercise the actual signed connection's drain IPC while a
                # second connection owns SQLite's writer. Only release it in
                # the retry gap after BEGIN IMMEDIATE returned SQLITE_BUSY.
                import threading
                import time
                from core.handlers import device_session

                loop = asyncio.get_running_loop()
                busy, resume = asyncio.Event(), threading.Event()
                def pause(seconds):
                    loop.call_soon_threadsafe(busy.set)
                    assert resume.wait(5)

                with monkeypatch.context() as patch:
                    patch.setattr(device_session, "time", SimpleNamespace(
                        time=time.time, monotonic=time.monotonic, monotonic_ns=time.monotonic_ns, sleep=pause))
                    blocker = runtime.engine.connect()
                    blocker.exec_driver_sql("BEGIN IMMEDIATE")
                    draining = asyncio.create_task(_drain(ws))
                    waiting = asyncio.create_task(busy.wait())
                    try:
                        done, _ = await asyncio.wait({draining, waiting}, timeout=8, return_when=asyncio.FIRST_COMPLETED)
                        if draining in done:
                            await draining
                        assert waiting in done and not draining.done()
                        blocker.rollback()
                        resume.set()
                        following = await asyncio.wait_for(draining, 8)
                    finally:
                        resume.set()
                        blocker.rollback()
                        blocker.close()
                        waiting.cancel()
                        draining.cancel()
                        await asyncio.gather(waiting, draining, return_exceptions=True)
                assert following["request_id"] != start["request_id"]
                assert runtime.speech_texts[-1] == ANSWER
                await ws.close()
        assert runtime.effect.read_text(encoding="utf-8") == "已完成"
        assert len(runtime.tool.calls) == 1
        with runtime.engine.connect() as conn:
            inputs = conn.execute(select(messages).where(messages.c.session_id == runtime.session_id,
                                                          messages.c.type == "user")).mappings().all()
            replies = conn.execute(select(messages).where(messages.c.session_id == runtime.session_id,
                                                           messages.c.type == "result")).mappings().all()
            delivery = conn.execute(select(message_deliveries).where(message_deliveries.c.session_id == runtime.session_id)).mappings().one()
            turn = conn.execute(select(session_turns).where(session_turns.c.session_id == runtime.session_id)).mappings().one()
        assert [row["content_text"] for row in inputs] == [QUESTION]
        assert [row["content_text"] for row in replies] == [ANSWER]
        assert delivery["state"] == "accepted"
        from storage.message_deliveries import initial_delivery_event
        from core.agent_core.messages import TextBlock

        fact = initial_delivery_event(delivery)["context"]["surface_request"]
        assert fact["kind"] == fact["origin"] == "voice_hardware"
        assert fact["policy"] == "can_act" and fact["launch_id"] == launch.launch_id
        provider_request = runtime.harness.provider.requests[0]
        rendered = "\n".join(block.text for message in provider_request.messages
                             for block in message.content if isinstance(block, TextBlock))
        assert 'through the voice hardware "CoreS3"' in rendered
        assert "Avibe cannot tell who speaks into it" in provider_request.system + rendered
        assert turn["state"] == "terminal" and turn["terminal_outcome"] == "completed"
        rows = await runtime.harness.context_rows()
        assert [row.kind for row in rows] == ["input", "response", "tool_result", "response", "tool_result", "response"]
        assert len(runtime.speech_receipts) == 1
        from storage.models import state_meta
        with runtime.engine.connect() as conn:
            raw = conn.scalar(select(state_meta.c.value_json).where(state_meta.c.key == voice_hardware_setting.PENDING_KEY))
        [entry] = json.loads(raw)["requests"].values()
        assert list(entry["settled"]) == [replies[0]["id"]]
        from core.speech import spoken
        with runtime.engine.connect() as conn:
            [committed] = spoken(conn, turn["id"])
        assert committed.message_id == replies[0]["id"]
        assert sum(name == "message.new" and value["id"] == replies[0]["id"]
                   for name, value in runtime.published) == 1
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=ui_server.app), base_url="http://localhost") as web:
            response = await web.get(f"/api/sessions/{runtime.session_id}/messages")
            assert response.status_code == 200, response.text
            [shown] = [row for row in response.json()["messages"] if row["id"] == replies[0]["id"]]
            assert shown["text"] == ANSWER
    finally:
        await asyncio.to_thread(v2_service.stop, root)
        await _until(lambda: v2_service.status(root)["listener"] is None, "managed child stopped")
