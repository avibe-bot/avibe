"""MH-HOSTED-GATEWAY-007, once per release (``vibey-hosted-tools.md`` §7.4): each image path through the real engine.

A Vibey turn's ``image_generate`` call goes through the production gateway and
the pinned engine to a loopback upstream that answers as the vendor's images
endpoint does. Each path the bundled overlay offers must reach that upstream
with the request the gateway built, and come back as the canonical answer; an
image model the engine itself refuses must never be learned as the upstream's
refusal.

A model whose path is not here ships without an overlay entry. Run it with
``-m e2e_model_hub`` and ``VIBE_MODEL_HUB_ENGINE_MANIFEST_PATH`` set to an
offline manifest of the engine under test.
"""

from __future__ import annotations

import base64
from contextlib import AsyncExitStack, asynccontextmanager
from io import BytesIO

import aiohttp
import pytest
from aiohttp import web
from PIL import Image

from config.v2_config import ModelHubModelConfig
from core.handlers.model_hub import hosted_tools as hosted_tools_module
from core.handlers.model_hub.capability_evidence import EvidenceFeature
from core.handlers.model_hub.turn_gateway import ModelHubTurnGateway
from modules.agents.model_hub import ModelHubRuntimeRouter
from tests.e2e.test_model_hub_runtime import _isolated_engine_adapter
from tests.scenario_harness.model_hub import MemoryModelHubStore, service_for
from tests.test_model_hub_google import _server
from tests.test_model_hub_hosted_evidence import latest_ok
from tests.test_model_hub_l3 import _source
from tests.test_model_hub_vibey_consumer import _vibey_service
from vibe import backend_model_catalog

pytestmark = pytest.mark.e2e_model_hub

# A 1x1 PNG, as an images endpoint returns it in b64_json.
PNG = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR4nGNgZGIGAAAOAAfXb+R4AAAAAElFTkSuQmCC"


@asynccontextmanager
async def _image_turn(tmp_path, monkeypatch, *, vendor, protocol, chat_model, base_path, answer, listed=()):
    """A Vibey turn on one API-key Source, through the production gateway and the pinned engine."""

    requests: list[dict] = []

    async def respond(request):
        if request.path.endswith(":generateContent"):
            assert request.headers.get("x-goog-api-key") == "sk-synthetic-image-e2e"
            assert "Authorization" not in request.headers and not request.query
        else:
            assert request.headers.get("Authorization") == "Bearer sk-synthetic-image-e2e"
            assert "x-goog-api-key" not in request.headers
        assert "X-Session-Id" not in request.headers
        requests.append({"path": request.path, "body": await request.json()})
        status, payload = answer
        return web.json_response(payload, status=status)

    with _isolated_engine_adapter(tmp_path / "engine", monkeypatch) as adapter:
        async with AsyncExitStack() as stack:
            root = await stack.enter_async_context(_server(respond))
            source = _source("src_imagee2e01", "Image key", vendor=vendor, protocol=protocol, model_id=chat_model)
            source.models.extend(ModelHubModelConfig(id=name, provenance="discovered") for name in listed)
            source.base_url = root + base_path
            source.credential_ref = adapter.state_store.store_api_key(
                "sk-synthetic-image-e2e", vendor=vendor, protocol=protocol, base_url=source.base_url,
            )
            (tmp_path / "service").mkdir()
            config = _vibey_service(tmp_path / "service", [source]).store.config
            service = service_for(tmp_path / "service", MemoryModelHubStore(config), adapter)
            await service.runtime_start()
            gateway = ModelHubTurnGateway(service)
            try:
                router = ModelHubRuntimeRouter(service=service, turn_gateway=gateway)
                hop = await router.resolve_hop("menu-alias", process_scope="vibey:image", turn_id="turn-image-e2e")

                async def call(arguments):
                    async with aiohttp.ClientSession() as client:
                        async with client.post(
                            f'{hop["base_url"]}/hosted-tools/image_generate',
                            headers={"Authorization": f'Bearer {hop["token"]}', **hop["request_headers"]},
                            json={"arguments": arguments},
                        ) as response:
                            return response.status, await response.json(content_type=None)

                yield service, source, hop, call, requests
            finally:
                await gateway.close()


SERVED = (200, {"created": 1, "data": [{"b64_json": PNG}], "size": "1536x1024", "quality": "medium",
                "usage": {"input_tokens": 20, "output_tokens": 1056, "total_tokens": 1076}})


@pytest.mark.asyncio
@pytest.mark.parametrize(("vendor", "protocol", "chat_model", "base_path", "arguments", "upstream"), [
    # An OpenAI API key, which the engine serves through its Codex executor's direct Image API path.
    ("openai", "openai_responses", "gpt-6-astra", "/v1",
     {"model": "gpt-image-2", "prompt": "a lighthouse at dusk", "size": "1536x1024"},
     ("/v1/images/generations", {"model": "gpt-image-2", "prompt": "a lighthouse at dusk", "size": "1536x1024",
                                 "output_format": "jpeg", "output_compression": 90})),
    # An edit: the reference image goes as a data URL, and the engine routes the body to the edits endpoint.
    ("openai", "openai_responses", "gpt-6-astra", "/v1",
     {"model": "gpt-image-2", "prompt": "make it blue", "images": [PNG], "n": 1},
     ("/v1/images/edits", {"model": "gpt-image-2", "prompt": "make it blue", "n": 1,
                           "images": [{"image_url": f"data:image/png;base64,{PNG}"}],
                           "output_format": "jpeg", "output_compression": 90})),
    # A Gemini API key: Google's OpenAI-compatible images endpoint, which the engine serves for a flagged model.
    ("gemini", "openai_chat", "gemini-3-flash", "/v1beta/openai",
     {"model": "gemini-2.5-flash-image", "prompt": "a lighthouse at dusk", "size": "16:9", "n": 1},
     ("/v1beta/openai/images/generations", {"model": "gemini-2.5-flash-image", "prompt": "a lighthouse at dusk",
                                            "aspect_ratio": "16:9", "n": 1, "response_format": "b64_json"})),
    ("openai", "openai_responses", "gpt-6-astra", "/v1",
     {"model": "gpt-image-2.7", "prompt": "a cat"},
     ("/v1/images/generations", {"model": "gpt-image-2.7", "prompt": "a cat", "output_format": "jpeg", "output_compression": 90})),
    ("xai", "openai_responses", "grok-4.6", "/v1",
     {"model": "grok-imagine-image-2.0", "prompt": "a cat", "size": "16:9"},
     ("/v1/images/generations", {"model": "grok-imagine-image-2.0", "prompt": "a cat", "aspect_ratio": "16:9", "response_format": "b64_json"})),
    ("xai", "openai_chat", "grok-4.6", "/v1",
     {"model": "grok-imagine-image-quality", "prompt": "a cat", "images": [PNG]},
     ("/v1/images/edits", {"model": "grok-imagine-image-quality", "prompt": "a cat", "response_format": "b64_json",
                           "image": {"type": "image_url", "url": f"data:image/png;base64,{PNG}"}})),
    # Custom keys also pass JSON through: the routed Grok family, not the Source label, dictates edit refs.
    ("custom", "openai_responses", "chat", "/v1",
     {"model": "xai/grok-imagine-image", "prompt": "a cat", "images": [PNG, PNG]},
     ("/v1/images/edits", {"model": "xai/grok-imagine-image", "prompt": "a cat", "response_format": "b64_json",
                           "images": [{"type": "image_url", "url": f"data:image/png;base64,{PNG}"}] * 2})),
    ("gemini", "google", "gemini-3-flash", "",
     {"model": "imagen-next", "prompt": "a cat"},
     ("/v1beta/openai/images/generations", {"model": "imagen-next", "prompt": "a cat", "response_format": "b64_json"})),
], ids=["openai-generate", "openai-edit", "gemini-generate", "future", "xai-responses", "xai-chat", "custom-grok-edit", "imagen"])
async def test_each_offered_image_path_reaches_the_vendors_images_endpoint(
    tmp_path, monkeypatch, vendor, protocol, chat_model, base_path, arguments, upstream,
):
    """MH-HOSTED-GATEWAY-007: the offered model, the request the gateway built, and the canonical answer."""

    async with _image_turn(
        tmp_path, monkeypatch, vendor=vendor, protocol=protocol, chat_model=chat_model, base_path=base_path,
        answer=SERVED, listed=(arguments["model"],),
    ) as (service, source, hop, call, requests):
        assert arguments["model"] in {model["model_id"] for model in hop["hosted_tools"]["image_generate"]["models"]}
        status, answer = await call(arguments)
    assert status == 200, answer
    assert requests == [{"path": upstream[0], "body": upstream[1]}]
    assert answer["record"] == {"status": "completed", "sources": []}
    assert answer["images"] == [{"data": PNG}]
    assert answer["execution"] == {
        "mode": "direct",
        "executor_origin": {"provider": vendor, "api": protocol, "model": arguments["model"]},
        "executor_source_id": source.id,
        "executor_billing": "metered",
        **({"cost": answer["execution"]["cost"]} if "cost" in answer["execution"] else {}),
    }
    assert latest_ok(service, "image_generate") == (source.id, arguments["model"], "direct")


@pytest.mark.asyncio
@pytest.mark.parametrize(("vendor", "base_path", "model", "edit"), [
    ("gemini", "", "gemini-2.5-flash-image", False),
    ("gemini", "/v1beta", "gemini-3-pro-image-preview", True),
    ("custom", "/relay/v1beta", "gemini-3.1-flash-image", True),
    ("custom", "/relay", "gemini-future-image-preview", True),
    ("custom", "/relay", "namespace/gemini-next-image", False),
    ("gemini", "", "models/gemini-next-image", True),
])
async def test_native_gemini_image(tmp_path, monkeypatch, vendor, base_path, model, edit):
    """MH-HOSTED-GATEWAY-007: no intermediate compatibility request, including beyond CPA's catalog."""
    inline = {"inlineData": {"mimeType": "image/png", "data": PNG}}
    reply = (200, {
        "candidates": [{"content": {"role": "model", "parts": [{"thought": True, **inline}, inline]},
                        "finishReason": "STOP"}],
        "usageMetadata": {"promptTokenCount": 12, "candidatesTokenCount": 40, "totalTokenCount": 52},
    })
    async with _image_turn(
        tmp_path, monkeypatch, vendor=vendor, protocol="google", chat_model="gemini-3-flash",
        base_path=base_path, answer=reply, listed=(model, "imagen-next"),
    ) as (service, source, _hop, call, requests):
        args = {"prompt": "a blue sky", "model": model, "size": "16:9", "options": {"image_size": "2K"}}
        if edit:
            args["images"] = [PNG]
        status, answer = await call(args)
    assert status == 200 and answer["record"]["status"] == "completed", answer
    [request] = requests
    bare = model.removeprefix("models/")
    assert request["path"] == f"{base_path.removesuffix('/v1beta')}/v1beta/models/{bare}:generateContent"
    assert request["body"]["contents"] == [{"role": "user", "parts": [{"text": "a blue sky"}] + ([inline] if edit else [])}]
    assert request["body"]["generationConfig"] == {
        "responseModalities": ["IMAGE"], "imageConfig": {"aspectRatio": "16:9", "imageSize": "2K"},
    }
    assert answer["images"] == [{"data": PNG}]
    with Image.open(BytesIO(base64.b64decode(answer["images"][0]["data"], validate=True))) as image:
        assert image.getpixel((0, 0)) == (1, 2, 3)
    assert latest_ok(service, "image_generate") == (source.id, model, "direct")


@pytest.mark.asyncio
async def test_listed_alias_reaches_the_image_endpoint_without_being_advertised(tmp_path, monkeypatch):
    """MH-HOSTED-GATEWAY-007: never strip a relay's namespace or send it to the chat provider."""
    async with _image_turn(
        tmp_path, monkeypatch, vendor="custom", protocol="openai_responses", chat_model="chat", base_path="/v1",
        answer=SERVED, listed=("gpt-image-2.6", "relay/art"),
    ) as (_service, _source, hop, call, requests):
        assert [m["model_id"] for m in hop["hosted_tools"]["image_generate"]["models"]] == ["gpt-image-2.6"]
        status, answer = await call({"model": "relay/art", "prompt": "a cat"})
    assert status == 200 and answer["images"] == [{"data": PNG}]
    assert requests == [{"path": "/v1/images/generations", "body": {
        "model": "relay/art", "prompt": "a cat", "response_format": "b64_json",
    }}]


@pytest.mark.asyncio
@pytest.mark.parametrize("refusal", ["engine", "upstream"])
async def test_only_an_upstream_refusal_teaches_that_a_source_lacks_an_image_model(tmp_path, monkeypatch, refusal):
    """MH-HOSTED-GATEWAY-007: the engine's own refusal is never learned; the upstream's 404 is, for the endpoint."""

    if refusal == "engine":
        # Simulate a stale offer with no corresponding engine registration.
        grok = backend_model_catalog.ImageModelSpec(
            "grok-imagine-image", "Grok Imagine", ("size",), ("ratio",), kinds=("api_key",),
        )
        monkeypatch.setattr(
            hosted_tools_module, "source_image_models",
            lambda vendor, protocol, listed: (grok,) if vendor == "xai" else (),
        )
        from vibe.model_hub_runtime import config as engine_config

        monkeypatch.setattr(engine_config, "image_model_ids", lambda source: ())
        vendor, chat_model, model = "xai", "grok-4.6", "grok-imagine-image"
    else:
        vendor, chat_model, model = "openai", "gpt-6-astra", "gpt-image-2"
    not_served = (404, {"error": {"message": "Not Found", "type": "invalid_request_error"}})
    async with _image_turn(
        tmp_path, monkeypatch, vendor=vendor, protocol="openai_responses", chat_model=chat_model, base_path="/v1",
        answer=not_served, listed=(model,),
    ) as (service, source, _hop, call, requests):
        status, answer = await call({"model": model, "prompt": "a lighthouse"})
        refused = service.hosted_evidence().unsupported(source, model, EvidenceFeature.hosted("image_generate", "call"))
    assert status == 200 and answer["record"]["status"] == "failed", answer
    assert (len(requests), refused) == ((0, False) if refusal == "engine" else (1, True))
