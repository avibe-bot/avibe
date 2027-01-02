"""An address that answers a compressed request without having read it (MH-GZIP-003).

The whole road, with the real engine, is in tests/e2e/test_model_hub_engine_wire.py. Here: what counts as a sign, and
what becomes of it when the engine cannot be told.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from core.handlers.model_hub.adapter import RawCallOutcome, RawOutcomeKind
from core.handlers.model_hub.stream_wire import ProtocolUsageReport
from vibe.model_hub_runtime.adapter import CLIProxyEngineAdapter
from vibe.model_hub_runtime.client import EngineInvokeHandle
from vibe.model_hub_runtime.config import goes_compressed
from vibe.model_hub_runtime.state import EngineStateStore, SourceRecord
from vibe.model_hub_runtime.supervisor import EngineUnavailableError

RELAY = "https://relay.example.test/v1"
LARGE = 900_000


def _source(base_url: str | None = RELAY) -> SourceRecord:
    return SourceRecord("src_relay", "custom", "openai_chat", base_url, "cred", (), ("m",), "prefix")


def _said(tokens: int, cached: int = 0) -> ProtocolUsageReport:
    return ProtocolUsageReport.of(input_tokens=tokens, cached_input_tokens=cached, output_tokens=5)


def _adapter(tmp_path, reload=lambda: None) -> CLIProxyEngineAdapter:
    return CLIProxyEngineAdapter(
        supervisor=SimpleNamespace(reload_config_if_running=reload), state_store=EngineStateStore(tmp_path))


@pytest.mark.parametrize(("counts", "source", "sent", "said"), [
    (True, _source(), LARGE, _said(12)),
    (True, _source(), 32 * 1024, _said(499)),
    (False, _source(), 32 * 1024 - 1, _said(12)),  # So small, it went as it is.
    (False, _source(), LARGE, _said(500)),
    (False, _source(), LARGE, _said(9_000)),  # Images: far fewer tokens than the bytes suggest.
    (False, _source(), LARGE, _said(324_261, cached=324_257)),  # Nearly all of it out of the cache.
    (False, _source(), LARGE, _said(0)),  # Many relays leave the count out like this.
    (False, _source(), LARGE, None),
    (False, _source("https://api.openai.com/v1"), LARGE, _said(12)),
    (False, _source(None), LARGE, _said(12)),
])
async def test_only_an_answer_to_next_to_nothing_counts(tmp_path, counts, source, sent, said) -> None:
    adapter = _adapter(tmp_path)
    adapter._notice_nothing_was_read(source, sent, said)
    assert bool(adapter._read_nothing) is counts


@pytest.mark.parametrize(("counts", "stream", "ended"), [
    (True, True, "served"),
    (False, True, None),  # Stopped: the real count comes last.
    (False, True, "failed_terminal"),
    (True, False, RawOutcomeKind.SUCCESS),
    (False, False, RawOutcomeKind.HTTP_ERROR),
])
async def test_only_an_answer_that_came_to_its_end_counts(tmp_path, monkeypatch, counts, stream, ended) -> None:
    async def invoke(source, model_id, request, *, on_encoded, on_transport_done, **_):
        on_encoded(LARGE)
        outcome = asyncio.get_running_loop().create_future()
        if stream:
            async def close() -> None:
                on_transport_done()

            observed = SimpleNamespace(usage=_said(12), terminal_outcome=ended, model_output_started=True)
            return EngineInvokeHandle(stream=None, outcome=outcome, stream_closer=close, observed=observed)
        on_transport_done()
        outcome.set_result(RawCallOutcome(
            kind=ended, http_status=200, error_code=None, redacted_message=None, stream_started=True,
            model_id=model_id, source_id=source.source_id, usage=_said(12)))
        return EngineInvokeHandle(stream=None, outcome=outcome)

    adapter = _adapter(tmp_path)
    adapter.supervisor.client = lambda: SimpleNamespace(invoke=invoke)
    monkeypatch.setattr(adapter.state_store, "get_source", lambda _source_id: _source())
    handle = await adapter.invoke("src_relay", "m", {}, stream, "vibey")
    await handle.close_stream()
    assert bool(adapter._read_nothing) is counts


async def test_it_is_told_once_and_for_that_address_only(tmp_path) -> None:
    reloads = []
    adapter = _adapter(tmp_path, lambda: reloads.append(1))
    other = _source("https://other.example.test/v1")
    adapter._notice_nothing_was_read(_source(), LARGE, _said(12))
    await adapter._take_compression_back()
    assert not goes_compressed(_source(), adapter.state_store) and goes_compressed(other, adapter.state_store)
    adapter._notice_nothing_was_read(_source(), LARGE, _said(12))  # It counts badly, compressed or not.
    assert not adapter._read_nothing and reloads == [1]


async def test_an_engine_that_cannot_be_told_is_asked_once_and_its_next_configuration_says_it(tmp_path) -> None:
    asked = []

    def refuse() -> None:
        asked.append(1)
        raise EngineUnavailableError("models.engine.health_failed")

    adapter = _adapter(tmp_path, refuse)
    adapter._notice_nothing_was_read(_source(), LARGE, _said(12))
    await adapter._take_compression_back()
    adapter._notice_nothing_was_read(_source(), LARGE, _said(12))
    assert asked == [1] and not adapter._read_nothing
    assert not goes_compressed(_source(), adapter.state_store)
