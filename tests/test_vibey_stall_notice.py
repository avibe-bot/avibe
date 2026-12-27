"""Gate deputy, #6319: after a second silence the person reads the sentence that names the silence, not the Hub's 'the provider's response was interrupted'."""
from types import SimpleNamespace
import pytest
from core.agent_core.ai.provider import ProviderError
from core.handlers.model_hub.provenance import produce_turn_outcome
from tests.test_vibey_agent import engine, published, session  # noqa: F401
from tests.test_vibey_agent import _Harness, i18n_t


@pytest.mark.parametrize("persisted", [False])
@pytest.mark.parametrize("kind", ["stalled", "server"])
async def test_words(engine, session, tmp_path, published, kind, persisted):
    end = ProviderError(kind, "thread_first_byte_cut", False, silence_exhausted=kind == "stalled")
    harness = _Harness(engine, tmp_path, "telegram", [[end]], language="zh")
    hub = produce_turn_outcome("turn.streamed_fallback", source_transition_persisted=persisted)
    harness.controller.model_hub_turn_gateway = SimpleNamespace(checkpoint_lane=None, correlation=SimpleNamespace(
        terminal_projection=lambda tid, backend: hub, fail_hub_attempt=lambda *a, **k: None))
    await harness.agent.handle_message(harness.request("write the page"))
    assert len(harness.provider.requests) == 1  # A local setup failure can also surface the fallback.
    print("PERSON READS", kind, harness.controller.im_client.sent)
    silence = i18n_t("vibeyAgent.error.stalled", "zh", minutes="10")
    assert (silence in harness.controller.im_client.sent[0]) == (kind == "stalled")
