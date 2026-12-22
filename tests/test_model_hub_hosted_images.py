"""MH-HOSTED-GATEWAY-007: standalone image RPC through a recording engine adapter.

The same paths run through the pinned engine in tests/e2e/test_model_hub_images.py.
"""

from __future__ import annotations

import base64
import json
import struct
from dataclasses import replace
from datetime import timedelta
from unittest.mock import AsyncMock

import aiohttp
import pytest
import yaml

from config.v2_config import ModelHubHostedToolConfig, ModelHubImageModelChoice, ModelHubModelConfig
from core.handlers.model_hub import ModelHubError, hosted_images as images_module
from core.handlers.model_hub import hosted_tools as hosted_tools_module
from core.handlers.model_hub.adapter import RawOutcomeKind
from core.handlers.model_hub.capability_evidence import EvidenceFeature, EvidenceRecord, identity_digest, wire_stamp
from core.handlers.model_hub.rpc import dispatch_model_hub_rpc
from core.handlers.model_hub.stream_wire import ProtocolUsageReport
from core.handlers.model_hub.turn_gateway import ModelHubTurnGateway
from modules.agents.model_hub import ModelHubRuntimeRouter
from tests.agent_core.tools.test_read import _png
from tests.test_model_hub_hosted_evidence import latest_ok
from tests.test_model_hub_l3 import NOW, InvokeHandle, LiveInvokeHandle, _outcome, _source, _usage_of
from tests.test_model_hub_vibey_consumer import _vibey_service
from vibe.backend_model_catalog import HostedToolPrice, ImageModelPrice, ImageModelSpec
from vibe.model_hub_runtime.config import image_prefix, registered_model_ids, render_engine_config
from vibe.model_hub_runtime.state import EngineStateStore

OPENAI = "src_oaiimage01"
GEMINI = "src_gemimage01"
PNG = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
IMAGE = "image_generate"
FEATURE = EvidenceFeature.hosted(IMAGE, "call")


def _sources():
    sources = [
        _source(OPENAI, "OpenAI key", vendor="openai", protocol="openai_responses", model_id="gpt-6-astra"),
        _source(GEMINI, "Gemini key", vendor="gemini", protocol="openai_chat", model_id="gemini-3-flash"),
    ]
    sources[0].models.append(ModelHubModelConfig(id="gpt-image-2", provenance="discovered"))
    sources[1].models.extend(ModelHubModelConfig(id=name, provenance="discovered") for name in (
        "gemini-2.5-flash-image", "gemini-3-pro-image-preview",
    ))
    return sources


def _served(*images, size="1024x1024", quality="medium", usage=None, source_id=OPENAI):
    body = {"created": 1, "data": [{"b64_json": data} for data in images], "size": size, "quality": quality}
    tokens = usage or ProtocolUsageReport.of(input_tokens=20, cached_input_tokens=0, output_tokens=1056)
    return LiveInvokeHandle(
        _outcome(RawOutcomeKind.SUCCESS, source_id=source_id, usage=tokens), (json.dumps(body).encode(),),
    )


def _offered(service):
    card = next(tool for tool in service.hosted_tools_status()["hosted_tools"]["tools"] if tool["name"] == IMAGE)
    return [row["model_id"] for row in card["models"]]


async def _call(service, arguments):
    return await dispatch_model_hub_rpc(service, "generate_image", {"arguments": arguments})


def _legacy_source(tmp_path, *, vendor="openai", protocol="openai_responses", model_id="gpt-image-2"):
    # Shape of an affected relay: 13 discovered chat IDs and a separate successful image call.
    source = _source(OPENAI, "Relay", vendor=vendor, protocol=protocol, model_id="relay-chat-0")
    source.models.extend(ModelHubModelConfig(f"relay-chat-{index}", "discovered") for index in range(1, 13))
    source.base_url = "https://relay.example.test"
    store = EngineStateStore(tmp_path / "engine")
    source.credential_ref = store.store_api_key(
        "fixture-relay-key", vendor=vendor, protocol=protocol, base_url=source.base_url,
    )
    success = EvidenceRecord(
        source.id, model_id, FEATURE, "verified", NOW - timedelta(days=1),
        wire_stamp(engine="model-hub-engine-v8.1.28-4", avibe="3.2.14rc4", source=source, model_id=model_id),
        identity_digest(source), mode="direct",
    )
    (tmp_path / "model_hub_capability_evidence.json").write_text(json.dumps([success.payload()]))
    return source, store, success


@pytest.mark.parametrize(("vendor", "protocol", "model_id"), [
    ("openai", "openai_responses", "gpt-image-2"),
    ("gemini", "google", "gemini-2.5-flash-image"),
])
async def test_released_image_success_survives_inventory_upgrade(tmp_path, vendor, protocol, model_id):
    """MH-HOSTED-GATEWAY-007: the same historic call drives listing, dispatch, and real engine rendering."""
    source, engine, success = _legacy_source(tmp_path, vendor=vendor, protocol=protocol, model_id=model_id)
    if protocol == "google":
        body = {"candidates": [{"content": {"parts": [{"inlineData": {"mimeType": "image/png", "data": PNG}}]}}]}
        handle = LiveInvokeHandle(_outcome(RawOutcomeKind.SUCCESS, source_id=source.id), (json.dumps(body).encode(),))
    else:
        handle = _served(PNG)
    service = _vibey_service(tmp_path, [source], handles=[handle])
    service.adapter.sync_sources = AsyncMock(side_effect=engine.sync_sources)

    assert service.hosted_evidence().wire_for(source, model_id) != success.wire
    assert _offered(service) == [model_id]
    answer = await _call(service, {"prompt": "White background with a red dot", "model": model_id})
    assert answer["record"]["status"] == "completed"
    assert service.adapter.invocations == [(source.id, model_id, "vibey")]
    (record,) = engine.list_sources()
    assert record.retained_image_model_ids == (model_id,)
    assert record.model_ids == tuple(model.id for model in source.models)
    assert len(record.model_ids) == 13

    instance_dir, secrets = engine.prepare_instance("fixture-install")
    rendered = yaml.safe_load(render_engine_config(
        instance_dir / "config.yaml", host="127.0.0.1", port=18231, auth_dir=engine.auth_dir,
        runtime_secrets=secrets, sources=[record], state_store=engine,
    ))
    if protocol == "google":
        (entry,) = rendered["gemini-api-key"]
    else:
        entry = next(item for item in rendered["openai-compatibility"] if item["prefix"] == image_prefix(record))
        assert model_id not in registered_model_ids(record)
    (model,) = [item for item in entry["models"] if item["alias"] == model_id]
    assert model["name"] == model_id


@pytest.mark.parametrize("changed", ["id", "base_url", "credential_ref", "credential_generation", "removed", "hub-off", "retired"])
async def test_retained_image_never_outlives_its_source_identity_or_inventory_opt_out(tmp_path, changed):
    """MH-HOSTED-GATEWAY-007: an unusable old binding confers no image route or registration."""
    source, _, _ = _legacy_source(tmp_path)
    service = _vibey_service(tmp_path, [source])
    config = service.store.config
    assert _offered(service) == ["gpt-image-2"]
    if changed == "removed":
        config.sources.clear()
    elif changed == "hub-off":
        config.enabled = False
    elif changed == "retired":
        source.models.append(ModelHubModelConfig("gpt-image-2", "discovered", retired=True))
    else:
        setattr(source, changed, {
            "id": "src_replacement",
            "base_url": "https://different.example.test",
            "credential_ref": "cred_replacement",
            "credential_generation": "replacement",
        }[changed])
    assert _offered(service) == []
    assert not any(binding.retained_image_model_ids for binding in service._bindings(config))
    with pytest.raises(ModelHubError, match="image_model_unavailable"):
        await _call(service, {"prompt": "Sky", "model": "gpt-image-2"})
    assert service.adapter.invocations == []


@pytest.mark.parametrize(("status", "code"), [(400, "model_not_found"), (404, "not_found_error")])
async def test_upstream_refusal_suppresses_retained_image_across_restart(tmp_path, status, code):
    """MH-HOSTED-GATEWAY-007: old success cannot reintroduce an absent ID after an upstream refusal."""
    source, _, _ = _legacy_source(tmp_path)
    refusal = _outcome(RawOutcomeKind.HTTP_ERROR, status=status, code=code, source_id=source.id)
    service = _vibey_service(tmp_path, [source], handles=[InvokeHandle(refusal)])
    args = {"prompt": "Sky", "model": "gpt-image-2"}
    assert (await _call(service, args))["record"]["status"] == "failed"
    assert not service._engine_synced
    service = _vibey_service(tmp_path, [source])
    service.avibe_release = "after-the-refusal"
    assert _offered(service) == []
    assert not any(binding.retained_image_model_ids for binding in service._bindings(service.store.config))
    with pytest.raises(ModelHubError, match="image_model_unavailable"):
        await _call(service, args)
    assert service.adapter.invocations == []


@pytest.mark.parametrize("remove_in_flight", [False, True], ids=["after-success", "in-flight"])
async def test_removing_a_manual_image_does_not_restore_it_from_success(tmp_path, monkeypatch, remove_in_flight):
    """MH-HOSTED-GATEWAY-007: a result can be delivered without recreating an explicitly removed route."""
    source = _sources()[0]
    source.models[-1].provenance = "manual"
    service = _vibey_service(tmp_path, [source], handles=[_served(PNG)])
    call_upstream = service._hosted_upstream_call

    async def remove_before_settlement(*args, **kwargs):
        result = await call_upstream(*args, **kwargs)
        await service.delete_custom_model(source.id, "gpt-image-2")
        return result

    if remove_in_flight:
        monkeypatch.setattr(service, "_hosted_upstream_call", remove_before_settlement)
    answer = await _call(service, {"prompt": "Sky", "model": "gpt-image-2"})
    assert answer["record"]["status"] == "completed"
    if not remove_in_flight:
        assert latest_ok(service, IMAGE) == (source.id, "gpt-image-2", "direct")
        await service.delete_custom_model(source.id, "gpt-image-2")
    assert _offered(service) == []
    restarted = _vibey_service(tmp_path, service.store.config.sources)
    assert _offered(restarted) == []
    assert not any(binding.retained_image_model_ids for binding in restarted._bindings(restarted.store.config))
    with pytest.raises(ModelHubError, match="image_model_unavailable"):
        await _call(restarted, {"prompt": "Sky", "model": "gpt-image-2"})


async def test_a_live_vibey_turn_cannot_generate_images_even_when_enabled(tmp_path):
    """MH-HOSTED-VIBEY-007: neither the hop nor its gateway token grants image execution."""
    service = _vibey_service(tmp_path, _sources())
    assert "gpt-image-2" in _offered(service)
    gateway = ModelHubTurnGateway(service)
    router = ModelHubRuntimeRouter(service=service, turn_gateway=gateway)
    try:
        hop = await router.resolve_hop("menu-alias", process_scope="vibey:image", turn_id="turn-image")
        assert IMAGE not in hop["hosted_tools"]
        async with aiohttp.ClientSession() as client:
            async with client.post(
                f'{hop["base_url"]}/hosted-tools/{IMAGE}',
                headers={"Authorization": f'Bearer {hop["token"]}', **hop["request_headers"]},
                json={"arguments": {"prompt": "a lighthouse", "model": "gpt-image-2"}},
            ) as response:
                assert response.status == 404
                assert (await response.json())["error"]["code"] == "not_found_error"
        assert service.adapter.invocations == []
    finally:
        await gateway.close()


@pytest.mark.parametrize(("arguments", "expected"), [
    ({}, "gpt-image-2.7"), ({"model": None}, "gpt-image-2.7"), ({"model": ""}, "gpt-image-2.7"),
    ({"model": "gpt-image-2.6"}, "gpt-image-2.6"), ({"model": "relay/art"}, "relay/art"),
])
async def test_discovered_and_explicit_only_images_use_exact_inventory(tmp_path, arguments, expected):
    """MH-HOSTED-GATEWAY-007: Settings and RPC agree; an explicit-only alias isn't advertised."""
    source = _sources()[0]
    source.models.extend(ModelHubModelConfig(id=name, provenance="discovered") for name in (
        "gpt-image-2.6", "gpt-image-2.7", "relay/art",
    ))
    source.models.append(ModelHubModelConfig(id="gpt-image-old", provenance="discovered", retired=True))
    service = _vibey_service(tmp_path, [source], handles=[_served(PNG)])
    service.store.config.hosted_tools[IMAGE] = ModelHubHostedToolConfig(
        enabled=True, default_image=ModelHubImageModelChoice(OPENAI, "gpt-image-2.7"),
    )
    answer = await _call(service, {**arguments, "prompt": "a lighthouse"})
    assert _offered(service) == ["gpt-image-2.7", "gpt-image-2", "gpt-image-2.6"]
    assert answer["execution"]["executor_origin"]["model"] == expected
    assert service.adapter.invocations == [(OPENAI, expected, "vibey")]


@pytest.mark.parametrize("options", [
    None, [], "png", {"nested": {"x": 1}}, {"nested": [[1]]}, {"nested": [{}]}, {"x": [1] * 17},
    {"x": "字" * 1364}, {str(i): 1 for i in range(17)}, {"x": float("inf")}, {"x": float("nan")},
    {"x": "http://host"}, {"x": [1, "  HTTPS://host"]}, {"x": "File://path"}, {"x": ["data:abc"]},
    {"x": "\x01https://host"}, {"x": "\x00\x1f \u00a0data:abc"}, {"x": "ht\ttps://host"}, {"x": "\nfile://path"},
    *[{key: 1} for key in ("model", "prompt", "images", "image", "n", "size", "aspect_ratio", "stream",
                           "response_format", "user", " N", "MODEL", "")],
])
def test_invalid_options_are_rejected_at_the_shared_execution_boundary(options):
    with pytest.raises(images_module.ExecutorCallRefused):
        images_module.parse_image_call({"arguments": {"prompt": "test", "options": options}})


@pytest.mark.parametrize(("options", "expected"), [
    ({"background": "transparent"}, {"output_format": "png", "background": "transparent"}),
    ({"output_format": "png", "quality": "high"}, {"output_format": "png", "quality": "high"}),
    ({"background": "transparent", "output_format": "webp"},
     {"background": "transparent", "output_format": "webp", "output_compression": 90}),
    ({"output_format": "png", "output_compression": 75}, {"output_format": "png", "output_compression": 75}),
])
async def test_image_rpc_overrides_only_provider_defaults_and_meters_the_effective_pair(tmp_path, options, expected):
    service = _vibey_service(tmp_path, _sources()[::-1], handles=[_served(PNG)])
    service.store.config.hosted_tools[IMAGE] = ModelHubHostedToolConfig(
        enabled=True, default_image=ModelHubImageModelChoice(OPENAI, "gpt-image-2"),
    )
    result = await dispatch_model_hub_rpc(service, "generate_image", {"arguments": {"prompt": "a cat", "options": options}})
    assert dict(service.adapter.requests[0]) == {"prompt": "a cat", **expected}
    assert result["execution"]["executor_source_name"] == "OpenAI key"
    assert _usage_of(service, OPENAI) and latest_ok(service, IMAGE) == (OPENAI, "gpt-image-2", "direct")


async def test_standalone_call_can_use_an_explicit_alias_without_a_default_but_never_a_disabled_tool(tmp_path):
    relay = _source(OPENAI, "Relay", vendor="custom", protocol="openai_chat", model_id="relay/art")
    service = _vibey_service(tmp_path, [relay], handles=[_served(PNG)])
    args = {"prompt": "edit", "images": [PNG] * 8, "n": 4, "size": "3:2", "options": {"future": [1, True, None]}}
    with pytest.raises(ModelHubError, match="image_model_unavailable"):
        await service.generate_image({"arguments": args})
    args["model"] = "relay/art"
    result = await service.generate_image({"arguments": args})
    assert result["record"]["status"] == "completed"
    assert dict(service.adapter.requests[0]) == {
        "prompt": "edit", "n": 4, "aspect_ratio": "3:2", "future": [1, True, None], "response_format": "b64_json",
        "images": [{"image_url": f"data:image/png;base64,{PNG}"}] * 8,
    }
    service.store.config.hosted_tools[IMAGE] = ModelHubHostedToolConfig(enabled=False)
    with pytest.raises(ModelHubError, match="tool_not_enabled"):
        await service.generate_image({"arguments": args})
    assert len(service.adapter.invocations) == 1


@pytest.mark.parametrize(("status", "code"), [(400, "model_not_found"), (404, "not_found_error")])
async def test_option_refusal_does_not_disable_the_model_or_its_siblings(tmp_path, status, code):
    outcome = _outcome(RawOutcomeKind.HTTP_ERROR, status=status, code=code, source_id=GEMINI)
    service = _vibey_service(tmp_path, [_sources()[1]], handles=[InvokeHandle(outcome), _served(PNG, source_id=GEMINI)])
    result = await service.generate_image({"arguments": {"prompt": "test", "options": {"image_size": "2K"}}})
    assert f"HTTP {status}" in result["record"]["error"]
    assert len(_offered(service)) == 2
    assert (await service.generate_image({"arguments": {"prompt": "test"}}))["record"]["status"] == "completed"
    assert service.adapter.invocations[0] == service.adapter.invocations[1]


async def test_an_image_call_runs_directly_on_the_named_models_source(tmp_path):
    """MH-HOSTED-GATEWAY-007: the model's fixed fields and the call's own, one buffered call, the agreed answer."""

    service = _vibey_service(tmp_path, _sources(), handles=[_served(PNG, PNG, size="1536x1024")])
    answer = await _call(
        service, {"model": "gpt-image-2", "prompt": "a lighthouse", "size": "1536x1024", "n": 2},
    )
    # The default first, then the rest by id.
    assert _offered(service) == ["gpt-image-2", "gemini-2.5-flash-image", "gemini-3-pro-image-preview"]
    assert service.adapter.invocations == [(OPENAI, "gpt-image-2", "vibey")]
    sent = service.adapter.requests[0]
    assert sent.protocol == "openai_images"
    assert dict(sent) == {
        "prompt": "a lighthouse", "size": "1536x1024", "n": 2, "output_format": "jpeg", "output_compression": 90,
    }
    assert answer == {
        "record": {"status": "completed", "sources": []},
        "execution": {
            "mode": "direct",
            "executor_origin": {"provider": "openai", "api": "openai_responses", "model": "gpt-image-2"},
            "executor_source_id": OPENAI,
            "executor_source_name": "OpenAI key",
            "executor_billing": "metered",
        },
        "images": [{"data": PNG}, {"data": PNG}],
        "generation": {"size": "1536x1024", "quality": "medium"},
    }
    assert _usage_of(service, OPENAI)
    assert latest_ok(service, IMAGE) == (OPENAI, "gpt-image-2", "direct")


async def test_a_ratio_and_reference_images_map_to_the_endpoints_fields(tmp_path):
    """MH-HOSTED-GATEWAY-007: a ratio goes as aspect_ratio; reference images go as data URLs and make an edit."""

    service = _vibey_service(tmp_path, _sources(), handles=[_served(PNG, source_id=GEMINI), _served(PNG)])
    answer = await _call(service, {"model": "gemini-2.5-flash-image", "prompt": "a cat", "size": "16:9"})
    assert answer["images"] == [{"data": PNG}]
    assert dict(service.adapter.requests[0]) == {"prompt": "a cat", "aspect_ratio": "16:9", "response_format": "b64_json"}
    answer = await _call(service, {"model": "gpt-image-2", "prompt": "make it blue", "images": [PNG]})
    assert answer["images"] == [{"data": PNG}]
    assert service.adapter.requests[1]["images"] == [{"image_url": f"data:image/png;base64,{PNG}"}]


async def test_native_google_refuses_multiple_images_before_dispatch(tmp_path):
    """MH-HOSTED-GATEWAY-007: no unsupported candidate count and no implicit extra paid requests."""
    openai, gemini = _sources()
    gemini.protocol = "google"
    service = _vibey_service(tmp_path, [openai, gemini])
    answer = await _call(service, {"model": "gemini-2.5-flash-image", "prompt": "sky", "n": 2})
    assert answer["record"]["error_code"] == "image_param_unsupported"
    assert "gpt-image-2" in answer["record"]["error"] and "gemini-3-pro-image-preview" not in answer["record"]["error"]
    assert not service.adapter.invocations and not _usage_of(service, GEMINI)


async def test_an_unlisted_image_model_is_refused_unrun(tmp_path):
    """MH-HOSTED-GATEWAY-007: no fallback to the configured default."""
    service = _vibey_service(tmp_path, _sources())
    with pytest.raises(ModelHubError, match="image_model_unavailable"):
        await _call(service, {"model": "dall-e-3", "prompt": "a cat"})
    assert service.adapter.invocations == []


@pytest.mark.parametrize(("arguments", "error"), [
    # This OpenAI-compatible Gemini route takes no reference images.
    ({"model": "gemini-2.5-flash-image", "prompt": "edit", "images": [PNG]},
     "gemini-2.5-flash-image does not take images. Models that take it: gpt-image-2."),
    # GPT Image takes sizes in pixels only.
    ({"model": "gpt-image-2", "prompt": "wide", "size": "16:9"},
     "gpt-image-2 does not take size. Models that take it: gemini-2.5-flash-image, gemini-3-pro-image-preview."),
])
async def test_an_argument_the_model_does_not_take_fails_before_anything_runs(tmp_path, arguments, error):
    """MH-HOSTED-GATEWAY-007: never silently dropped, so an edit never becomes an unrelated generation."""

    service = _vibey_service(tmp_path, _sources())
    answer = await _call(service, arguments)
    assert answer == {"record": {"status": "failed", "error": error, "sources": [], "error_code": "image_param_unsupported"}}
    assert service.adapter.invocations == []


async def test_a_model_gone_before_admission_is_unavailable_and_the_record_names_the_others(tmp_path, monkeypatch):
    """MH-HOSTED-GATEWAY-007: admission rechecks the Source after taking the inventory."""
    service = _vibey_service(tmp_path, _sources())
    load = service.store.load
    initial = replace(load())
    service.store.config.sources = [item for item in service.store.config.sources if item.id != GEMINI]
    snapshots = [initial]
    monkeypatch.setattr(service.store, "load", lambda: snapshots.pop() if snapshots else load())
    answer = await _call(service, {"model": "gemini-3-pro-image-preview", "prompt": "a cat"})
    assert answer["record"]["error_code"] == "image_model_unavailable"
    assert answer["record"]["error"].endswith("Run `vibe models list --type image` to list the available image model IDs.")
    assert "execution" not in answer and service.adapter.invocations == []


NOT_AN_IMAGE = base64.b64encode(b"plain text, not an image").decode()
# Images the RPC and read do not take: a BMP, and an animated PNG whose acTL sits past any sniffed prefix.
BMP = base64.b64encode(struct.pack("<2sIHHIIiiHH", b"BM", 58, 0, 0, 54, 40, 1, 1, 1, 24) + bytes(28)).decode()
LATE_APNG = base64.b64encode(_png(animated=True, padding=10_000)).decode()


@pytest.mark.parametrize(("answer_body", "error"), [
    ({"created": 1, "data": [{"url": "https://cdn.example/image.png"}]}, "returned no image data"),
    ({"created": 1, "data": []}, "returned no image data"),
    ({"created": 1, "data": [{"b64_json": "not base64!"}]}, "could not be used"),
    ({"created": 1, "data": [{"b64_json": NOT_AN_IMAGE}]}, "could not be used"),
    ({"created": 1, "data": [{"b64_json": BMP}]}, "could not be used"),
    ({"created": 1, "data": [{"b64_json": LATE_APNG}]}, "could not be used"),
    ({"created": 1, "data": [{"b64_json": PNG}, {"b64_json": PNG}], "oversized": True, "n": 2}, "larger than allowed"),
    # An answer with more images than the call asked for, or than one when it named no n, is not kept at all.
    ({"created": 1, "data": [{"b64_json": PNG}] * 2}, "larger than allowed"),
    ({"created": 1, "data": [{"b64_json": PNG}] * 5, "n": 4}, "larger than allowed"),
])
async def test_only_usable_images_complete_the_call(tmp_path, monkeypatch, answer_body, error):
    """MH-HOSTED-GATEWAY-007: completion is an allow-list; a URL is never fetched; the call is still metered."""

    if answer_body.pop("oversized", False):
        monkeypatch.setattr(images_module, "IMAGES_TOTAL_MAX_BYTES", len(base64.b64decode(PNG)) + 1)
    asked = {"n": answer_body.pop("n")} if "n" in answer_body else {}
    handle = LiveInvokeHandle(_outcome(RawOutcomeKind.SUCCESS, source_id=OPENAI, usage=ProtocolUsageReport.of(
        input_tokens=20, cached_input_tokens=0, output_tokens=10,
    )), (json.dumps(answer_body).encode(),))
    service = _vibey_service(tmp_path, _sources(), handles=[handle])
    answer = await _call(service, {"model": "gpt-image-2", "prompt": "a cat", **asked})
    assert answer["record"]["status"] == "failed" and error in answer["record"]["error"]
    # The gateway's own reason carries the code each surface shows it by (#2589); the other models follow in its text.
    assert answer["record"]["error_code"] == {
        "returned no image data": "provider_no_image", "could not be used": "provider_image_unusable",
        "larger than allowed": "provider_too_large",
    }[error]
    assert "images" not in answer and answer["execution"]["executor_source_id"] == OPENAI
    assert _usage_of(service, OPENAI)
    assert latest_ok(service, IMAGE) is None


@pytest.mark.parametrize(("outcome", "refused"), [
    # The endpoint itself is not served: every image model the Source registers there.
    (_outcome(RawOutcomeKind.HTTP_ERROR, status=404, code="not_found_error", source_id=GEMINI),
     {"gemini-2.5-flash-image", "gemini-3-pro-image-preview"}),
    # A refusal naming the model: that model only.
    (_outcome(RawOutcomeKind.HTTP_ERROR, status=400, code="model_not_found", source_id=GEMINI),
     {"gemini-3-pro-image-preview"}),
    # Anything else teaches nothing: a request error, the provider's failure, the engine's own refusal.
    (_outcome(RawOutcomeKind.HTTP_ERROR, status=400, code="invalid_request_error", source_id=GEMINI), set()),
    (_outcome(RawOutcomeKind.HTTP_ERROR, status=503, code="server_error", source_id=GEMINI), set()),
    (_outcome(RawOutcomeKind.NETWORK_ERROR, code="engine_down", source_id=GEMINI), set()),
], ids=["endpoint-not-served", "model-refused", "request-error", "server-error", "engine-refused"])
async def test_only_an_upstream_refusal_of_the_model_or_endpoint_is_learned(tmp_path, outcome, refused):
    """MH-HOSTED-GATEWAY-007: the image narrow rule (§3.2); the next inventory drops what was refused."""

    service = _vibey_service(tmp_path, _sources(), handles=[InvokeHandle(outcome)])
    offered = _offered(service)
    answer = await _call(service, {"model": "gemini-3-pro-image-preview", "prompt": "a cat"})
    assert answer["record"]["status"] == "failed"
    gemini = next(item for item in service.store.config.sources if item.id == GEMINI)
    learned = {
        model for model in ("gemini-2.5-flash-image", "gemini-3-pro-image-preview")
        if service.hosted_evidence().unsupported(gemini, model, FEATURE)
    }
    assert learned == refused
    assert _offered(service) == [model for model in offered if model not in refused]


@pytest.mark.parametrize("candidate", [
    {"content": {"parts": [{"thought": True, "inlineData": {"data": PNG}}]}},
    {"content": {"parts": [{"inlineData": {"data": PNG}}]}, "finishReason": "IMAGE_SAFETY"},
    {"content": {"parts": [{"inline_data": {"data": PNG}}]}, "finish_reason": "IMAGE_SAFETY"},
    {"content": {"parts": [{"inlineData": {"data": PNG}}]}, "finishReason": "STOP", "finish_reason": "IMAGE_SAFETY"},
    {"content": {"parts": [{"inline_data": {"data": PNG}}]}, "finishReason": "IMAGE_SAFETY", "finish_reason": "STOP"},
    {"content": {"parts": [{"fileData": {"fileUri": "https://example.invalid/image"}}]}},
    {"content": {"parts": [{"inlineData": {"data": PNG}}, {"inlineData": {"data": PNG}}]}},
    {"content": {"parts": [{"inlineData": {"data": "not base64"}}]}},
])
async def test_google_does_not_deliver_drafts_blocked_or_invalid_images(tmp_path, candidate):
    """MH-HOSTED-GATEWAY-007: a native success envelope alone cannot authorize an image result."""
    source = replace(_sources()[1], protocol="google")
    handle = LiveInvokeHandle(_outcome(RawOutcomeKind.SUCCESS, source_id=GEMINI),
                              (json.dumps({"candidates": [candidate]}).encode(),))
    service = _vibey_service(tmp_path, [source], handles=[handle])
    answer = await _call(service, {"prompt": "sky"})
    assert answer["record"]["status"] == "failed" and "images" not in answer
    assert len(service.adapter.invocations) == 1 and latest_ok(service, IMAGE) is None


@pytest.mark.parametrize(("model", "refused"), [
    ("gemini-2.5-flash-image", {"gemini-2.5-flash-image"}),
    ("imagen-next", {"imagen-next", "imagen-later"}),
])
async def test_google_404_is_scoped_to_the_endpoint(tmp_path, model, refused):
    """MH-HOSTED-GATEWAY-007: a missing model URL is not a missing shared images endpoint, or vice versa."""
    source = replace(_sources()[1], protocol="google")
    source.models.extend(ModelHubModelConfig(id=name, provenance="discovered") for name in ("imagen-next", "imagen-later"))
    outcome = _outcome(RawOutcomeKind.HTTP_ERROR, status=404, code="not_found_error", source_id=GEMINI)
    service = _vibey_service(tmp_path, [source], handles=[InvokeHandle(outcome)])
    offered = _offered(service)
    answer = await _call(service, {"model": model, "prompt": "sky"})
    assert answer["record"]["status"] == "failed"
    assert set(offered) - set(_offered(service)) == refused


async def test_explicit_alias_refusal_does_not_disable_siblings_or_retry_the_alias(tmp_path):
    """A listed chat ID can return an ambiguous 404. It is not an endpoint probe."""
    source = _sources()[0]
    outcome = _outcome(RawOutcomeKind.HTTP_ERROR, status=404, code="not_found_error", source_id=OPENAI)
    service = _vibey_service(tmp_path, [source], handles=[InvokeHandle(outcome)])
    args = {"model": "gpt-6-astra", "prompt": "a cat"}
    answer = await _call(service, args)
    assert answer["record"]["status"] == "failed" and _offered(service) == ["gpt-image-2"]
    with pytest.raises(ModelHubError, match="image_model_unavailable"):
        await _call(service, args)
    assert service.adapter.invocations == [(OPENAI, "gpt-6-astra", "vibey")]


async def test_a_custom_relay_offers_the_image_models_it_lists_until_its_endpoint_refuses_them(tmp_path):
    """MH-HOSTED-GATEWAY-007: a custom relay that lists an image model of the vendor whose protocol it speaks offers
    it (#2873); a relay without the images endpoint refuses once, and the next inventory omits it."""

    relay = _source("src_relayimg1", "OpenAI relay", vendor="custom", protocol="openai_responses", model_id="gpt-6-luna")
    relay.models.append(ModelHubModelConfig(id="gpt-image-2", provenance="discovered"))
    not_served = _outcome(RawOutcomeKind.HTTP_ERROR, status=404, code="not_found_error", source_id=relay.id)
    service = _vibey_service(tmp_path, [relay], handles=[InvokeHandle(not_served)])
    offered = _offered(service)
    answer = await _call(service, {"model": "gpt-image-2", "prompt": "a cat"})
    assert offered == ["gpt-image-2"] and _offered(service) == []
    assert service.adapter.invocations == [(relay.id, "gpt-image-2", "vibey")]
    assert answer["record"]["status"] == "failed"
    live = next(item for item in service.store.config.sources if item.id == relay.id)
    assert service.hosted_evidence().unsupported(live, "gpt-image-2", FEATURE)


@pytest.mark.parametrize("arguments", [
    {"model": "gpt-image-2", "prompt": "a cat", "style": "vivid"},
    {"model": "gpt-image-2", "prompt": " "},
    {"model": "gpt-image-2", "prompt": "a cat", "n": 5},
    {"model": "gpt-image-2", "prompt": "a cat", "size": "large"},
    {"model": "gpt-image-2", "prompt": "a cat", "images": [PNG] * 9},
    {"model": "gpt-image-2", "prompt": "a cat", "images": ["not base64!"]},
    {"model": "gpt-image-2", "prompt": "a cat", "images": [NOT_AN_IMAGE]},
    {"model": "gpt-image-2", "prompt": "a cat", "images": [BMP]},
])
async def test_a_malformed_image_call_is_refused_before_anything_runs(tmp_path, arguments):
    """MH-HOSTED-GATEWAY-007: the RPC is the execution boundary."""
    service = _vibey_service(tmp_path, _sources())
    with pytest.raises(ModelHubError, match="invalid_request_error") as error:
        await _call(service, arguments)
    assert error.value.status == 400 and service.adapter.invocations == []


async def test_an_image_call_body_is_bounded_by_its_reference_images(tmp_path, monkeypatch):
    """MH-HOSTED-GATEWAY-007: enforce the image payload bound at the internal RPC transport."""
    import httpx

    from core import internal_server
    from tests.test_internal_server import _build_controller_double

    assert images_module.IMAGE_CALL_MAX_BYTES > 8 * (images_module.MAX_INLINE_IMAGE_BYTES * 4 // 3)
    monkeypatch.setattr(images_module, "IMAGE_CALL_MAX_BYTES", 1024)
    controller = _build_controller_double()
    controller.model_hub_service = _vibey_service(tmp_path, _sources())
    transport = httpx.ASGITransport(app=internal_server.create_app(controller))
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.post("/internal/model-hub", json={
            "operation": "generate_image", "payload": {"arguments": {"prompt": "x" * 2048}},
        })
    assert response.status_code == 413 and response.json()["error"] == "invalid_request_error"
    assert controller.model_hub_service.adapter.invocations == []


PRICED = ImageModelSpec(
    "gpt-image-2", "GPT Image 2", ("n", "size"), ("pixels",), kinds=("api_key",),
    prices=(
        ImageModelPrice(HostedToolPrice("image", 40, None, "https://example.test/pricing"), size="1024x1024"),
        ImageModelPrice(HostedToolPrice("image", 70, None, "https://example.test/pricing"), size="1536x1024"),
    ),
)


@pytest.mark.parametrize(("size", "cost"), [
    ("1536x1024", {"basis": "list", "usd": 0.14}),
    # No price for the size it delivered, and no token price held: unpriced, never zero.
    ("1024x1536", None),
])
async def test_an_image_call_costs_its_delivered_images_at_their_list_price(tmp_path, monkeypatch, size, cost):
    """MH-HOSTED-GATEWAY-007: the price that applies to what was delivered, times the images delivered."""

    monkeypatch.setattr(
        hosted_tools_module, "source_image_models", lambda vendor, protocol, listed: (PRICED,) if vendor == "openai" else (),
    )
    service = _vibey_service(tmp_path, [replace(_sources()[0])], handles=[_served(PNG, PNG, size=size)])
    answer = await _call(service, {"model": "gpt-image-2", "prompt": "a cat", "n": 2})
    assert answer["record"]["status"] == "completed"
    assert answer["execution"].get("cost") == cost


@pytest.mark.parametrize(("protocol", "endpoint"), [
    ("openai_images", "/v1/images/generations"),
    ("google_images", "/v1beta/models/retry-advice/model-a:generateContent"),
])
@pytest.mark.parametrize("status", [200, 502], ids=["served", "refused"])
async def test_an_image_answer_is_bounded_while_it_downloads(monkeypatch, status, protocol, endpoint):
    """MH-HOSTED-GATEWAY-007: a relay that never stops is cut at the bound, before it reaches the disk spool."""

    from aiohttp import web

    from tests.test_model_hub_retry_advice import _engine, _source as _engine_source
    from vibe.model_hub_runtime import client as client_module

    assert client_module._BUFFERED_RESPONSE_MAX_BYTES[protocol] == images_module.IMAGE_RESPONSE_MAX_BYTES
    monkeypatch.setitem(client_module._BUFFERED_RESPONSE_MAX_BYTES, protocol, 256 * 1024)
    sent = []

    async def respond(request):
        response = web.StreamResponse(status=status, headers={"Content-Type": "application/json"})
        await response.prepare(request)
        try:
            for _ in range(64):
                chunk = b"x" * (64 * 1024)
                await response.write(chunk)
                sent.append(len(chunk))
        except (ConnectionResetError, RuntimeError):
            pass
        return response

    async with _engine(respond) as (client, requests):
        handle = await client.invoke(
            _engine_source("google" if protocol == "google_images" else "openai_responses"),
            "model-a", {"prompt": "a cat"}, stream=False, request_protocol=protocol,
        )
        outcome = await handle.outcome()
        await handle.close_stream()
    assert requests[0][0] == endpoint
    assert (outcome.kind, outcome.error_code, outcome.http_status) == (
        RawOutcomeKind.NETWORK_ERROR, "response_too_large", status,
    )
    assert handle.stream is None
