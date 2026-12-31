"""Tests for OpenCode image attachment parts across V1/V2 protocols, vision gating, scaling, and steering."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import json
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiohttp import web
from PIL import Image

from core.agent_core.ai.image_limits import MAX_IMAGE_SIDE, LoadedImage
from core.services.agent_steering import ActiveSteerTarget, SteerOutcome, SteerRequest
from modules.agents.model_hub import ModelHubLaunch
from modules.agents.opencode.agent import OpenCodeAgent, _OpenCodeSteerState
from modules.agents.opencode.client import (
    PROTOCOL_V1,
    PROTOCOL_V2,
    OpenCodeImageAttachment,
    OpenCodeServerClient,
)
from modules.agents.opencode.utils import opencode_model_supports_images
from modules.agents.opencode.v2_client import V2_PLUGIN_ID, OpenCodeV2ServerClient
from modules.im.base import FileAttachment


def _png_bytes(width: int = 8, height: int = 6, color: tuple[int, int, int] = (200, 30, 40)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (width, height), color=color).save(buf, format="PNG")
    return buf.getvalue()


def _write_ready_marker(ready_dir: Path, directory: str, generation_id: str = "gen-img") -> None:
    ready_dir.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256(directory.encode("utf-8")).hexdigest()
    (ready_dir / f"{digest}.json").write_text(
        json.dumps(
            {
                "plugin_id": V2_PLUGIN_ID,
                "generation_id": generation_id,
                "directory": directory,
                "canonical": directory,
                "hub_mode": False,
            }
        ),
        encoding="utf-8",
    )


def test_v1_http_client_sends_file_parts_for_prompt_async_and_send_message() -> None:
    """Contract: OpenCode V1 send_message and prompt_async send image attachments as data-URL file parts beside the text part.
    Regression: OpenCode V1 requests only sent a single text part, forcing the model to read image paths from disk.
    Gap: Existing V1 client tests cover text parts and attempt IDs but never serialize image file parts over HTTP.
    """
    raw = _png_bytes()
    b64 = base64.b64encode(raw).decode("ascii")
    image = OpenCodeImageAttachment(mime="image/png", data_base64=b64, filename="sample.png")
    received: list[tuple[str, dict]] = []

    async def scenario() -> None:
        async def handle_prompt_async(req: web.Request) -> web.Response:
            received.append((req.path, await req.json()))
            return web.Response(status=204)

        async def handle_send_message(req: web.Request) -> web.Response:
            received.append((req.path, await req.json()))
            return web.json_response({"info": {"id": "msg_1", "role": "user"}, "parts": []})

        app = web.Application()
        app.router.add_post("/session/{session_id}/prompt_async", handle_prompt_async)
        app.router.add_post("/session/{session_id}/message", handle_send_message)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        client = OpenCodeServerClient(f"http://127.0.0.1:{port}")
        try:
            await client.prompt_async(
                session_id="ses_1",
                directory="/repo",
                text="Look at this\n\n[User Attachments]\n- Image: /tmp/sample.png (image/png)",
                attempt_id="atm_1234567890abcdef1234567890abcdef",
                images=[image],
            )
            await client.send_message(
                session_id="ses_1",
                directory="/repo",
                text="Sync check",
                images=[image],
            )
            await client.prompt_async(
                session_id="ses_1",
                directory="/repo",
                text="Text only",
            )
        finally:
            await client.close_http_session()
            await runner.cleanup()

    asyncio.run(scenario())

    assert len(received) == 3

    async_path, async_body = received[0]
    assert async_path == "/session/ses_1/prompt_async"
    assert async_body["parts"] == [
        {
            "type": "text",
            "text": "Look at this\n\n[User Attachments]\n- Image: /tmp/sample.png (image/png)",
            "id": "prt_1234567890abcdef1234567890abcdef",
        },
        {
            "type": "file",
            "mime": "image/png",
            "url": f"data:image/png;base64,{b64}",
            "filename": "sample.png",
        },
    ]

    sync_path, sync_body = received[1]
    assert sync_path == "/session/ses_1/message"
    assert sync_body["parts"] == [
        {"type": "text", "text": "Sync check"},
        {
            "type": "file",
            "mime": "image/png",
            "url": f"data:image/png;base64,{b64}",
            "filename": "sample.png",
        },
    ]

    _, text_only_body = received[2]
    assert text_only_body["parts"] == [{"type": "text", "text": "Text only"}]


def test_v2_http_client_sends_files_entries_for_prompt_async_and_send_message(tmp_path: Path) -> None:
    """Contract: OpenCode V2 prompt_async and send_message send image attachments in body['files'] using data-URL uri/name entries.
    Regression: OpenCode V2 prompt requests only sent text and delivery, dropping image attachments.
    Gap: Existing V2 client tests do not exercise PromptInput.files over HTTP.
    """
    raw = _png_bytes()
    b64 = base64.b64encode(raw).decode("ascii")
    image = OpenCodeImageAttachment(mime="image/png", data_base64=b64, filename="shot.png")
    work_dir = str(tmp_path)
    ready_dir = tmp_path / "ready"
    _write_ready_marker(ready_dir, work_dir)
    received: list[dict] = []

    async def scenario() -> None:
        async def handle_prompt(req: web.Request) -> web.Response:
            received.append(await req.json())
            return web.json_response({"data": {"id": "msg_v2_1"}}, status=202)

        async def handle_ok(_req: web.Request) -> web.Response:
            return web.json_response({"data": {}})

        app = web.Application()
        app.router.add_post("/api/session/{session_id}/prompt", handle_prompt)
        app.router.add_post("/api/session/{session_id}/agent", handle_ok)
        app.router.add_post("/api/session/{session_id}/model", handle_ok)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        client = OpenCodeV2ServerClient(
            f"http://127.0.0.1:{port}",
            generation_id="gen-img",
            auth_secret="secret",
            plugin_ready_dir=ready_dir,
        )
        try:
            await client.prompt_async(
                session_id="ses_v2",
                directory=work_dir,
                text="See attached\n\n[User Attachments]\n- Image: /tmp/shot.png (image/png)",
                attempt_id="atm_abcdef1234567890abcdef1234567890",
                images=[image],
            )
            sync_resp = await client.send_message(
                session_id="ses_v2",
                directory=work_dir,
                text="Sync V2",
                images=[image],
            )
            assert len(sync_resp["parts"]) == 2
            assert sync_resp["parts"][1]["type"] == "file"
            await client.prompt_async(
                session_id="ses_v2",
                directory=work_dir,
                text="No files",
                is_steer=True,
            )
        finally:
            await client.close_http_session()
            await runner.cleanup()

    asyncio.run(scenario())

    assert len(received) == 3
    assert received[0]["files"] == [{"uri": f"data:image/png;base64,{b64}", "name": "shot.png"}]
    assert received[0]["id"] == "msg_abcdef1234567890abcdef1234567890"
    assert received[1]["files"] == [{"uri": f"data:image/png;base64,{b64}", "name": "shot.png"}]
    assert "files" not in received[2]


@pytest.mark.parametrize(
    ("model_info", "expected"),
    [
        ({"capabilities": {"input": {"text": True, "image": True}, "attachment": True}}, True),
        ({"capabilities": {"input": {"text": True, "image": False}, "attachment": True}}, False),
        ({"capabilities": {"tools": True, "input": ["text", "image"], "output": ["text"]}}, True),
        ({"capabilities": {"tools": True, "input": ["text"], "output": ["text"]}}, False),
        ({"modalities": {"input": ["text", "image"], "output": ["text"]}}, True),
        ({"modalities": {"input": ["text"], "output": ["text"]}}, False),
        ({"attachment": True}, True),
        ({"attachment": False}, False),
        ({}, None),
        (None, None),
    ],
)
def test_opencode_model_supports_images_across_catalog_shapes(model_info: dict | None, expected: bool | None) -> None:
    """Contract: Vision detection handles OpenCode V1.19.6 capabilities dict, V2 capabilities list, V1.0.0/Hub modalities list, and undeclared models.
    Regression: Sending image parts to a text-only model crashes V1.0.0 or injects OpenCode's 'ERROR: Cannot read' prompt on V1.19.6/V2.
    Gap: No existing test checks vision capability parsing across OpenCode catalog versions.
    """
    assert opencode_model_supports_images(model_info) is expected


def test_resolve_model_supports_images_prefers_model_hub_launch() -> None:
    """Contract: Model Hub launch vision metadata takes precedence; undeclared models stay path-only.
    Regression: Manual or text-only Model Hub models without vision would receive image parts and fail or error in OpenCode.
    Gap: Model Hub launch vision gating was not tested for OpenCode.
    """
    model_dict = {"providerID": "anthropic", "modelID": "claude-sonnet-4-6"}
    vision_catalog = {
        "providers": [
            {"id": "anthropic", "models": {"claude-sonnet-4-6": {"modalities": {"input": ["text", "image"]}}}}
        ]
    }
    text_only_launch = ModelHubLaunch(
        backend="opencode",
        channel="hub",
        requested_model="deepseek-r1",
        target_model="deepseek-r1",
        runtime_model="deepseek-r1",
        source_id="src_1",
        supports_images=False,
    )
    vision_launch = ModelHubLaunch(
        backend="opencode",
        channel="hub",
        requested_model="claude-sonnet-4-6",
        target_model="claude-sonnet-4-6",
        runtime_model="claude-sonnet-4-6",
        source_id="src_1",
        supports_images=True,
    )
    unknown_launch = ModelHubLaunch(
        backend="opencode",
        channel="hub",
        requested_model="custom-model",
        target_model="custom-model",
        runtime_model="custom-model",
        source_id="src_1",
        supports_images=None,
    )

    assert OpenCodeAgent._resolve_model_supports_images(model_dict, vision_catalog, text_only_launch) is False
    assert OpenCodeAgent._resolve_model_supports_images(model_dict, None, vision_launch) is True
    assert OpenCodeAgent._resolve_model_supports_images(model_dict, {}, unknown_launch) is False
    assert OpenCodeAgent._resolve_model_supports_images(model_dict, vision_catalog, None) is True


def test_prepare_prompt_inputs_scales_large_image_off_loop_and_keeps_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Contract: Vision models get fitted image attachments off the event loop while keeping attachment paths in text; non-image files and non-vision models stay path-only.
    Regression: Large images were unscaled or read on the event loop, or image paths disappeared from text.
    Gap: OpenCode had no image preparation path using Vibey's fit_image off the event loop.
    """
    large_png = tmp_path / "big.png"
    large_png.write_bytes(_png_bytes(width=2400, height=1200))
    doc_pdf = tmp_path / "notes.pdf"
    doc_pdf.write_bytes(b"%PDF-1.4\n")
    missing_img = tmp_path / "missing.png"

    files = [
        FileAttachment(name="big.png", mimetype="image/png", local_path=str(large_png), size=large_png.stat().st_size),
        FileAttachment(name="notes.pdf", mimetype="application/pdf", local_path=str(doc_pdf), size=doc_pdf.stat().st_size),
        FileAttachment(name="missing.png", mimetype="image/png", local_path=str(missing_img), size=100),
    ]

    fit_threads: list[int] = []
    real_fit_image = __import__("core.agent_core.ai.image_limits", fromlist=["fit_image"]).fit_image

    def _spy_fit_image(raw: bytes, mime_type: str, jpeg_deadline=None) -> LoadedImage:
        fit_threads.append(threading.get_ident())
        return real_fit_image(raw, mime_type, jpeg_deadline)

    monkeypatch.setattr("modules.agents.opencode.agent.fit_image", _spy_fit_image)

    agent = object.__new__(OpenCodeAgent)

    async def scenario() -> None:
        loop_tid = threading.get_ident()

        # Non-vision model: no disk read, no fit_image call, path stays in text.
        text_only, no_images = await agent._prepare_prompt_inputs("Check this", files, supports_images=False)
        assert no_images == []
        assert fit_threads == []
        assert str(large_png) in text_only
        assert str(doc_pdf) in text_only

        # Vision model: fits large PNG off the event loop, keeps all paths in text, skips PDF and missing image.
        text_vision, images = await agent._prepare_prompt_inputs("Check this", files, supports_images=True)
        assert len(fit_threads) == 1
        assert fit_threads[0] != loop_tid
        assert str(large_png) in text_vision
        assert str(doc_pdf) in text_vision
        assert "original 2400x1200" in text_vision
        assert len(images) == 1
        assert images[0].filename == "big.png"
        decoded = base64.b64decode(images[0].data_base64)
        with Image.open(io.BytesIO(decoded)) as fitted:
            assert max(fitted.size) <= MAX_IMAGE_SIDE
            assert fitted.size == (2000, 1000)

    asyncio.run(scenario())


def test_prepare_prompt_inputs_handles_jpg_alias_and_omitted_or_oversized_images(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Contract: image/jpg is normalized to image/jpeg; fit_image omissions append their note without sending a file part; outputs over OpenCode's 20 MiB limit are skipped.
    Regression: Non-canonical image/jpg would be dropped as non-image, or oversized/undecodable images would trigger OpenCode 400 AttachmentError.
    Gap: Edge cases for image/jpg normalization, fit_image omission notes, and OpenCode's 20 MiB cap were untested.
    """
    jpg_buf = io.BytesIO()
    Image.new("RGB", (12, 10), color=(10, 120, 220)).save(jpg_buf, format="JPEG")
    jpg_path = tmp_path / "photo.jpg"
    jpg_path.write_bytes(jpg_buf.getvalue())
    huge_path = tmp_path / "huge.png"
    huge_path.write_bytes(_png_bytes(width=4, height=4))

    agent = object.__new__(OpenCodeAgent)

    async def scenario() -> None:
        # 1. image/jpg alias -> normalized to image/jpeg and sent.
        text, images = await agent._prepare_prompt_inputs(
            "Photo",
            [FileAttachment(name="photo.jpg", mimetype="image/jpg", local_path=str(jpg_path), size=jpg_path.stat().st_size)],
            supports_images=True,
        )
        assert str(jpg_path) in text
        assert len(images) == 1
        assert images[0].mime == "image/jpeg"
        assert images[0].filename == "photo.jpg"

        # 2. fit_image returns omitted image -> path + omission note kept, no image part.
        monkeypatch.setattr(
            "modules.agents.opencode.agent.fit_image",
            lambda _raw, mime: LoadedImage(None, mime, "[Image omitted: 10000x8000 is too large to downscale to 2000x2000 for this request.]"),
        )
        text_omitted, imgs_omitted = await agent._prepare_prompt_inputs(
            "Too big",
            [FileAttachment(name="huge.png", mimetype="image/png", local_path=str(huge_path), size=huge_path.stat().st_size)],
            supports_images=True,
        )
        assert str(huge_path) in text_omitted
        assert "[Image omitted: 10000x8000" in text_omitted
        assert imgs_omitted == []

        # 3. Fitted output exceeding OpenCode's 20 MiB cap -> path kept, no image part.
        monkeypatch.setattr(
            "modules.agents.opencode.agent.fit_image",
            lambda _raw, mime: LoadedImage("A" * ((20 * 1024 * 1024 * 4 // 3) + 16), mime),
        )
        text_over, imgs_over = await agent._prepare_prompt_inputs(
            "Over cap",
            [FileAttachment(name="huge.png", mimetype="image/png", local_path=str(huge_path), size=huge_path.stat().st_size)],
            supports_images=True,
        )
        assert str(huge_path) in text_over
        assert imgs_over == []

    asyncio.run(scenario())


@pytest.mark.parametrize("protocol", [PROTOCOL_V1, PROTOCOL_V2])
def test_steer_active_turn_carries_images_only_for_vision_model(tmp_path: Path, protocol: str) -> None:
    """Contract: Messages joining a running OpenCode Turn (steer) carry fitted image attachments when the Turn's model supports vision, and path-only text otherwise.
    Regression: Steered image messages dropped image parts even though initial turns carried them.
    Gap: Existing OpenCode steering tests only send text-only follow-ups.
    """
    img_path = tmp_path / "join.png"
    img_path.write_bytes(_png_bytes(width=16, height=12))
    attachment = FileAttachment(name="join.png", mimetype="image/png", local_path=str(img_path), size=img_path.stat().st_size)

    async def run_steer(*, supports_images: bool) -> dict:
        captured: dict = {}
        server = SimpleNamespace(
            protocol=protocol,
            generation_id="gen-1",
            list_messages=AsyncMock(return_value=[]),
            get_session_status=AsyncMock(return_value={"type": "busy"}),
            prompt_async=AsyncMock(side_effect=lambda **kwargs: captured.update(kwargs)),
        )
        task = asyncio.create_task(asyncio.sleep(10))
        try:
            agent = object.__new__(OpenCodeAgent)
            agent.controller = MagicMock()
            agent._active_requests = {"base_1": task}
            agent._session_manager = SimpleNamespace(
                get_request_session=lambda base_id: ("ses_native", str(tmp_path), "sk_1") if base_id == "base_1" else None
            )
            state = _OpenCodeSteerState(
                task=task,
                base_session_id="base_1",
                target_session_id="ses_target",
                logical_turn_id="turn_1",
                native_session_id="ses_native",
                directory=str(tmp_path),
                agent="build",
                model={"providerID": "anthropic", "modelID": "claude-sonnet-4-6"},
                reasoning_effort=None,
                system=None,
                baseline_message_ids=set(),
                supports_images=supports_images,
                generation=server,
            )
            agent._steering_states = {"base_1": state}

            steer_req = SteerRequest(
                target_session_id="ses_target",
                expected_logical_turn_id="turn_1",
                expected_native_turn_id=state.native_turn_id,
                text="Also see this",
                files=(attachment,),
                attempt_id="atm_11111111111111111111111111111111",
            )
            target = ActiveSteerTarget(
                runtime_key="base_1",
                logical_turn_id="turn_1",
                context=SimpleNamespace(),
                agent=agent,
                agent_request=SimpleNamespace(base_session_id="base_1"),
            )
            result = await agent.steer_active_turn(steer_req, target)
            assert result.outcome == SteerOutcome.ACCEPTED
            return captured
        finally:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

    vision_kwargs = asyncio.run(run_steer(supports_images=True))
    assert str(img_path) in vision_kwargs["text"]
    assert len(vision_kwargs["images"]) == 1
    assert vision_kwargs["images"][0].filename == "join.png"
    assert vision_kwargs["images"][0].mime == "image/png"

    text_only_kwargs = asyncio.run(run_steer(supports_images=False))
    assert str(img_path) in text_only_kwargs["text"]
    assert "images" not in text_only_kwargs
