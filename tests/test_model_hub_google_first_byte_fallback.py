"""A Google subscription with a ready same-model fallback gets a shorter first-byte bound."""

from __future__ import annotations

import asyncio

from aiohttp import web

from core.handlers.model_hub.capability_evidence import EvidenceFeature, EvidenceRecord, identity_digest
from core.handlers.model_hub.request import ModelHubRequest, VibeyStream
from tests.test_model_hub_l3 import _source
from tests.test_model_hub_retry_lifecycle import loopback_engine
from tests.test_model_hub_vibey_consumer import _vibey_service

MODEL = "gemini-4-neon-high"
GOOGLE_SSE = (
    b'data: {"candidates":[{"content":{"role":"model","parts":[{"text":"ok"}]}}]}\n\n'
    b'data: {"candidates":[{"content":{"role":"model","parts":[]},"finishReason":"STOP"}]}\n\n'
)


def _google_source(source_id: str, *, kind: str = "subscription"):
    source = _source(source_id, source_id, vendor="gemini", protocol="google", model_id=MODEL)
    source.kind = kind
    source.billing = "monthly" if kind == "subscription" else "metered"
    source.base_url = None if kind == "subscription" else "https://relay.example/v1"
    return source


def _hops(tmp_path, sources, *, cut_hops=(), refused_effort=None):
    async def run():
        service = _vibey_service(tmp_path, sources)
        service.store.requested_models["vibey"] = "menu-alias"

        async def respond(_request):
            return web.Response(body=GOOGLE_SSE, content_type="text/event-stream")

        async with loopback_engine(tmp_path, service, respond):
            if refused_effort is not None:
                backup = next(source for source in service.store.load().sources if source.id == sources[1].id)
                service.capability_evidence.write_refusal(
                    EvidenceRecord(
                        source_id=backup.id,
                        model_id=MODEL,
                        feature=EvidenceFeature.effort(refused_effort),
                        status="unsupported",
                        observed_at=service.now(),
                        wire=service.hosted_evidence().wire_for(backup, MODEL),
                        source_identity=identity_digest(backup),
                        detail="400 invalid_request_error",
                    ),
                    live=lambda: service.store.load().sources,
                    wire_for=service.hosted_evidence().wire_for,
                )
            body = {"contents": []}
            if refused_effort is not None:
                body["generationConfig"] = {"thinkingConfig": {"thinkingLevel": refused_effort.upper()}}
            request = ModelHubRequest(body, protocol="google", vibey_stream=VibeyStream())
            request.vibey_stream.cut_hops.update(cut_hops)
            resolved = await service.resolve_with_recovery(
                backend="vibey", model_id="menu-alias", request=request, stream=True, supply_channel="hub",
            )
            try:
                return [dict(hop) for hop in request.vibey_stream.hops]
            finally:
                await resolved.handle.close_stream()

    return asyncio.run(run())


def test_google_subscription_with_ready_fallback_gets_short_first_byte_bound(tmp_path):
    primary = _google_source("src_primary01")
    backup = _google_source("src_backup01", kind="api_key")

    hops = _hops(tmp_path, [primary, backup])

    assert len(hops) == 1
    assert hops[0]["source_id"] == primary.id
    assert hops[0]["policy"] == "short"
    assert hops[0]["limit_ms"] == 150000


def test_google_subscription_without_fallback_keeps_full_first_byte_bound(tmp_path):
    primary = _google_source("src_primary01")

    hops = _hops(tmp_path, [primary])

    assert len(hops) == 1
    assert hops[0]["source_id"] == primary.id
    assert hops[0]["policy"] == "short"
    assert hops[0]["limit_ms"] == 300000


def test_google_relay_with_ready_fallback_keeps_full_first_byte_bound(tmp_path):
    primary = _google_source("src_primary01", kind="api_key")
    backup = _google_source("src_backup01")

    hops = _hops(tmp_path, [primary, backup])

    assert len(hops) == 1
    assert hops[0]["source_id"] == primary.id
    assert hops[0]["policy"] == "short"
    assert hops[0]["limit_ms"] == 300000


def test_google_subscription_patient_retry_keeps_full_patience(tmp_path):
    primary = _google_source("src_primary01")
    backup = _google_source("src_backup01")

    hops = _hops(tmp_path, [primary, backup], cut_hops={(primary.id, MODEL)})

    assert len(hops) == 1
    assert hops[0]["source_id"] == primary.id
    assert hops[0]["policy"] == "patient"
    assert hops[0]["limit_ms"] == 600000


def test_ready_fallback_that_refuses_request_effort_keeps_full_first_byte_bound(tmp_path):
    primary = _google_source("src_primary01")
    backup = _google_source("src_backup01", kind="api_key")

    hops = _hops(tmp_path, [primary, backup], refused_effort="high")

    assert len(hops) == 1
    assert hops[0]["source_id"] == primary.id
    assert hops[0]["policy"] == "short"
    assert hops[0]["limit_ms"] == 300000
