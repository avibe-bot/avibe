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
from modules.agents.opencode.agent import (
    _MAX_OPENCODE_BASE64_BYTES,
    _STEERING_SNAPSHOT_KEY,
    OpenCodeAgent,
    _OpenCodeSteerState,
)
from modules.agents.opencode.client import (
    PROTOCOL_V1,
    PROTOCOL_V2,
    OpenCodeImageAttachment,
    OpenCodeServerClient,
)
from modules.agents.opencode.utils import opencode_model_supports_images
from modules.agents.opencode.v2_client import V2_PLUGIN_ID, OpenCodeV2ServerClient
from modules.im.base import FileAttachment
from tests.test_opencode_restore_polls import _build_agent as _build_restore_agent, _make_poll as _make_restore_poll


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
        assert "big.png: [Image: original 2400x1200" in text_vision
        assert len(images) == 1
        assert images[0].filename == "big.png"
        decoded = base64.b64decode(images[0].data_base64)
        with Image.open(io.BytesIO(decoded)) as fitted:
            assert max(fitted.size) <= MAX_IMAGE_SIDE
            assert fitted.size == (2000, 1000)

    asyncio.run(scenario())


def test_prepare_prompt_inputs_handles_jpg_alias_mislabeled_corrupt_oversized_and_labeled_notes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Contract: image/jpg normalizes to image/jpeg; mislabeled bytes take true decoded MIME; truncated/corrupt/oversized images fall back to path-only without failing the Turn; scale/omission notes name their attachment.
    Regression: Truncated PNG/JPEG, junk bytes, MIME mismatches, or >5 MiB base64 images fail OpenCode's photon resizer or upstream providers; pooled notes without filenames were ambiguous across multiple images.
    Gap: Existing tests only sent valid within-cap images and single-image notes.
    """
    jpg_buf = io.BytesIO()
    Image.new("RGB", (24, 18), color=(10, 120, 220)).save(jpg_buf, format="JPEG")
    jpg_bytes = jpg_buf.getvalue()
    png_bytes = _png_bytes(width=48, height=32, color=(200, 50, 90))

    jpg_path = tmp_path / "photo.jpg"
    jpg_path.write_bytes(jpg_bytes)
    mislabeled_path = tmp_path / "mis.png"
    mislabeled_path.write_bytes(jpg_bytes)
    cut_png_path = tmp_path / "cut.png"
    cut_png_path.write_bytes(png_bytes[: len(png_bytes) // 2])
    cut_jpg_path = tmp_path / "cut.jpg"
    cut_jpg_path.write_bytes(jpg_bytes[: len(jpg_bytes) // 2])
    junk_png_path = tmp_path / "junk.png"
    junk_png_path.write_bytes(b"\x89PNG\r\n\x1a\nnot-a-real-png-body")
    small_path = tmp_path / "small.png"
    small_path.write_bytes(_png_bytes(width=16, height=12))
    large_path = tmp_path / "scaled.png"
    large_path.write_bytes(_png_bytes(width=2400, height=1200))

    agent = object.__new__(OpenCodeAgent)

    async def scenario() -> None:
        # 1. image/jpg alias -> image/jpeg; mislabeled JPEG declared as image/png -> verified image/jpeg.
        text, images = await agent._prepare_prompt_inputs(
            "Check both",
            [
                FileAttachment(name="photo.jpg", mimetype="image/jpg", local_path=str(jpg_path), size=len(jpg_bytes)),
                FileAttachment(name="mis.png", mimetype="image/png", local_path=str(mislabeled_path), size=len(jpg_bytes)),
            ],
            supports_images=True,
        )
        assert str(jpg_path) in text and str(mislabeled_path) in text
        assert [(img.filename, img.mime) for img in images] == [
            ("photo.jpg", "image/jpeg"),
            ("mis.png", "image/jpeg"),
        ]

        # 2. Truncated PNG, truncated JPEG, and PNG-signature + junk all fall back to path-only.
        text_bad, imgs_bad = await agent._prepare_prompt_inputs(
            "Damaged",
            [
                FileAttachment(name="cut.png", mimetype="image/png", local_path=str(cut_png_path), size=cut_png_path.stat().st_size),
                FileAttachment(name="cut.jpg", mimetype="image/jpeg", local_path=str(cut_jpg_path), size=cut_jpg_path.stat().st_size),
                FileAttachment(name="junk.png", mimetype="image/png", local_path=str(junk_png_path), size=junk_png_path.stat().st_size),
            ],
            supports_images=True,
        )
        assert str(cut_png_path) in text_bad
        assert str(cut_jpg_path) in text_bad
        assert str(junk_png_path) in text_bad
        assert imgs_bad == []

        # 3. Two images (one scaled, one small): scale note names only the scaled attachment.
        text_two, imgs_two = await agent._prepare_prompt_inputs(
            "Compare",
            [
                FileAttachment(name="scaled.png", mimetype="image/png", local_path=str(large_path), size=large_path.stat().st_size),
                FileAttachment(name="small.png", mimetype="image/png", local_path=str(small_path), size=small_path.stat().st_size),
            ],
            supports_images=True,
        )
        assert len(imgs_two) == 2
        assert "scaled.png: [Image: original 2400x1200" in text_two
        assert "small.png: [Image:" not in text_two

        # 4. fit_image returns omitted image -> path + labeled omission note kept, no image part.
        monkeypatch.setattr(
            "modules.agents.opencode.agent.fit_image",
            lambda _raw, mime: LoadedImage(None, mime, "[Image omitted: 10000x8000 is too large to downscale to 2000x2000 for this request.]"),
        )
        text_omitted, imgs_omitted = await agent._prepare_prompt_inputs(
            "Too big",
            [FileAttachment(name="small.png", mimetype="image/png", local_path=str(small_path), size=small_path.stat().st_size)],
            supports_images=True,
        )
        assert str(small_path) in text_omitted
        assert "small.png: [Image omitted: 10000x8000" in text_omitted
        assert imgs_omitted == []

        # 5. Fitted base64 exceeding 5 MiB cap -> path kept, no image part, no misleading display note.
        monkeypatch.setattr(
            "modules.agents.opencode.agent.fit_image",
            lambda _raw, mime: LoadedImage("A" * (_MAX_OPENCODE_BASE64_BYTES + 16), mime, "[Image: original 2000x1500]"),
        )
        text_over, imgs_over = await agent._prepare_prompt_inputs(
            "Over cap",
            [FileAttachment(name="small.png", mimetype="image/png", local_path=str(small_path), size=small_path.stat().st_size)],
            supports_images=True,
        )
        assert str(small_path) in text_over
        assert "[Image: original 2000x1500]" not in text_over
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


def test_steer_active_turn_preserves_arrival_order_when_image_prep_is_slow(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Contract: Concurrent steers serialize preparation and dispatch so a later text-only steer cannot overtake an earlier image steer.
    Regression: Preparing images before acquiring any steer lock let a fast text follow-up reach OpenCode ahead of an earlier picture steer.
    Gap: Single-steer tests did not overlap an image steer with a subsequent text steer.
    """
    img_path = tmp_path / "slow.png"
    img_path.write_bytes(_png_bytes(width=16, height=12))
    attachment = FileAttachment(name="slow.png", mimetype="image/png", local_path=str(img_path), size=img_path.stat().st_size)

    real_prepare = OpenCodeAgent._prepare_prompt_inputs

    async def _slow_image_prepare(self, message, files, *, supports_images):
        if files:
            await asyncio.sleep(0.08)
        return await real_prepare(self, message, files, supports_images=supports_images)

    monkeypatch.setattr(OpenCodeAgent, "_prepare_prompt_inputs", _slow_image_prepare)

    async def scenario() -> list[str]:
        written: list[str] = []
        server = SimpleNamespace(
            protocol=PROTOCOL_V1,
            generation_id="gen-order",
            list_messages=AsyncMock(return_value=[]),
            get_session_status=AsyncMock(return_value={"type": "busy"}),
            prompt_async=AsyncMock(side_effect=lambda **kwargs: written.append(kwargs["text"])),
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
                supports_images=True,
                generation=server,
            )
            agent._steering_states = {"base_1": state}
            target = ActiveSteerTarget(
                runtime_key="base_1",
                logical_turn_id="turn_1",
                context=SimpleNamespace(),
                agent=agent,
                agent_request=SimpleNamespace(base_session_id="base_1"),
            )
            first_req = SteerRequest(
                target_session_id="ses_target",
                expected_logical_turn_id="turn_1",
                expected_native_turn_id=state.native_turn_id,
                text="FIRST pic",
                files=(attachment,),
                attempt_id="atm_aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
            )
            second_req = SteerRequest(
                target_session_id="ses_target",
                expected_logical_turn_id="turn_1",
                expected_native_turn_id=state.native_turn_id,
                text="SECOND text",
                files=(),
                attempt_id="atm_bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
            )
            t1 = asyncio.create_task(agent.steer_active_turn(first_req, target))
            await asyncio.sleep(0.02)
            t2 = asyncio.create_task(agent.steer_active_turn(second_req, target))
            r1, r2 = await asyncio.gather(t1, t2)
            assert r1.outcome == SteerOutcome.ACCEPTED
            assert r2.outcome == SteerOutcome.ACCEPTED
            return written
        finally:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

    written = asyncio.run(scenario())
    assert len(written) == 2
    assert written[0].startswith("FIRST pic")
    assert written[1] == "SECOND text"


@pytest.mark.parametrize("snapshot_supports_images", [True, None])
def test_restored_poll_snapshot_preserves_supports_images_for_steering(
    tmp_path: Path, snapshot_supports_images: bool | None
) -> None:
    """Contract: Restored OpenCode polls read supports_images from opencode_native_steering (True carries images on steer; legacy snapshots without the key stay path-only).
    Regression: Restoring an active OpenCode poll across restart lost vision capability for steered images or crashed on legacy snapshots without the key.
    Gap: Manual steer state tests did not exercise restore_active_polls snapshot hydration.
    """
    img_path = tmp_path / "restored.png"
    img_path.write_bytes(_png_bytes(width=14, height=10))
    attachment = FileAttachment(name="restored.png", mimetype="image/png", local_path=str(img_path), size=img_path.stat().st_size)

    poll = _make_restore_poll(platform="avibe", base_session_id="ses_wb", opencode_session_id="oc_restored")
    poll.working_path = str(tmp_path)
    steering_meta: dict = {
        "target_session_id": "ses_wb",
        "logical_turn_id": "turn_restored",
        "agent": "build",
    }
    if snapshot_supports_images is not None:
        steering_meta["supports_images"] = snapshot_supports_images
    poll.processing_indicator = {_STEERING_SNAPSHOT_KEY: steering_meta}

    agent, _, _, _ = _build_restore_agent({"oc_restored": poll})
    gate = asyncio.Event()

    async def _hold_poll(_poll_info, _server):
        await gate.wait()
        return True

    agent._poll_loop.run_restored_poll_loop = _hold_poll  # type: ignore[method-assign]

    async def scenario() -> dict:
        await agent.restore_active_polls()
        try:
            state = agent._steering_states["ses_wb"]
            assert state.supports_images is bool(snapshot_supports_images)
            target = ActiveSteerTarget(
                runtime_key="ses_wb",
                logical_turn_id="turn_restored",
                context=SimpleNamespace(),
                agent=agent,
                agent_request=SimpleNamespace(base_session_id="ses_wb"),
            )
            req = SteerRequest(
                target_session_id="ses_wb",
                expected_logical_turn_id="turn_restored",
                expected_native_turn_id=state.native_turn_id,
                text="Restored steer",
                files=(attachment,),
                attempt_id="atm_cccccccccccccccccccccccccccccccc",
            )
            result = await agent.steer_active_turn(req, target)
            assert result.outcome == SteerOutcome.ACCEPTED
            assert len(agent._test_prompt_calls) == 1
            return agent._test_prompt_calls[0]
        finally:
            gate.set()
            task = agent._active_requests.get("ses_wb")
            if task is not None:
                await asyncio.gather(task, return_exceptions=True)

    sent = asyncio.run(scenario())
    assert str(img_path) in sent["text"]
    if snapshot_supports_images:
        assert len(sent["images"]) == 1
        assert sent["images"][0].filename == "restored.png"
    else:
        assert "images" not in sent
