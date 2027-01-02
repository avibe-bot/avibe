"""Generous image-count and raw-byte auto-compaction guardrails (Wave 7 PR 2).

Protects three contracts:
1. Pure budgeting (`request_image_tokens`, `request_image_stats`, `Budget.over_image_guardrail`,
   and `budget`) counts every wire-serialized `ImageBlock` occurrence when `supports_images`
   is True, reports `(0, 0)` when False, and preserves 7-arg `Budget` compatibility.
2. Loop preparation and transitions (`Agent._prepare_conversation`, `_context_transition`,
   `dry_tick`, and live `run`) trigger normal `"checkpoint"` compaction at 80 images or
   36 MiB raw bytes even far below a 1M token window, never prematurely compact below
   thresholds, do zero image-size I/O on text-only or non-vision requests, and never loop
   infinitely or escalate to `context_relief` when `plan.fits` is True.
3. `VibeyContextHost.image_sizes` performs zero SQL queries on empty token sets, chunks
   >500-token lookups via primary-key `SEARCH` on `media_objects`, and clamps NULL/negative
   sizes safely to `0`.
"""

from __future__ import annotations

from dataclasses import replace

import pytest
import sqlalchemy as sa
from sqlalchemy import event

from core.agent_core.agent.events import CompactionFinished, CompactionStarted, RunEnded
from core.agent_core.agent.hooks import AgentInput
from core.agent_core.agent.loop import Agent, _Ladder
from core.agent_core.agent.models import ModelSelection
from core.agent_core.ai.provider import Done, ModelCapabilities, ModelRequest
from core.agent_core.harness.context import (
    KEEP_IMAGE_BYTES,
    MAX_CONTEXT_IMAGES,
    MAX_CONTEXT_IMAGE_BYTES,
    UNPRODUCTIVE_CHECKPOINTS,
    Budget,
    ContextConfig,
    StateRequest,
    budget,
    normal_cut,
    request_image_stats,
    request_image_tokens,
)
from core.agent_core.harness.projection import context_view
from core.agent_core.messages import ImageBlock, TextBlock, ToolCallBlock, ToolResultMessage, UserMessage
from core.agent_core.tools.base import ToolResult
from modules.agents.vibey.context import VibeyContextHost
from storage.models import media_objects, metadata
from tests.agent_core.agent.test_compaction import CHECKPOINT, is_checkpoint
from tests.agent_core.fakes import (
    ENDPOINT,
    FakeJobHost,
    FakeModelRouter,
    FakeTool,
    InMemoryTranscriptStore,
    ScriptedProvider,
    assistant,
    input_row,
    user,
)

# 1M-token window route: 80 images (~128k tokens) is well below the 900k token threshold,
# so any compaction must come from the image guardrail rather than token budget.
LARGE_VISION = ModelSelection(
    ENDPOINT,
    ModelCapabilities(
        context_window=1_000_000,
        input_limit=1_000_000,
        max_output_tokens=16_000,
        supports_tools=True,
        supports_images=True,
    ),
)
LARGE_TEXT_ONLY = ModelSelection(
    ENDPOINT,
    replace(LARGE_VISION.capabilities, supports_images=False),
)


def _img(token: str) -> ImageBlock:
    return ImageBlock("image/png", token)


def _make_request(
    messages,
    *,
    supports_images: bool = True,
    max_tokens: int = 16_000,
) -> ModelRequest:
    return ModelRequest(
        endpoint=ENDPOINT,
        system="",
        messages=tuple(messages),
        tools=(),
        max_tokens=max_tokens,
        supports_images=supports_images,
    )


class _ImageSizeHost:
    def __init__(self, sizes: dict[str, int] | None = None, *, error: Exception | None = None) -> None:
        self.sizes = dict(sizes or {})
        self.error = error
        self.calls: list[tuple[str, ...]] = []

    def earlier_record(self, session_id: str, through_seq: int) -> str | None:
        return None

    async def render_state(self, request: StateRequest) -> list[str]:
        return []

    def user_messages(self, row_ids) -> dict[str, str]:
        return {}

    def skill_contents(self, session_id: str, names, *, cwd) -> dict[str, tuple[str, str]]:
        return {}

    def image_sizes(self, tokens) -> dict[str, int]:
        self.calls.append(tuple(tokens))
        if self.error is not None:
            raise self.error
        return {tok: self.sizes[tok] for tok in tokens if tok in self.sizes}


class _LegacyHost:
    """Custom ContextHost stub without image_sizes (verifies getattr fallback)."""

    def earlier_record(self, session_id: str, through_seq: int) -> str | None:
        return None

    async def render_state(self, request: StateRequest) -> list[str]:
        return []

    def user_messages(self, row_ids) -> dict[str, str]:
        return {}

    def skill_contents(self, session_id: str, names, *, cwd) -> dict[str, tuple[str, str]]:
        return {}


async def _seed_image_units(
    store: InMemoryTranscriptStore,
    unit_count: int,
    *,
    images_per_unit: int = 1,
    session_id: str = "session",
) -> list[str]:
    """Seed committed user+assistant turns carrying ``images_per_unit`` images per turn."""
    tokens: list[str] = []
    for unit_idx in range(unit_count):
        unit_tokens = [f"tok_{unit_idx}_{img_idx}" for img_idx in range(images_per_unit)]
        tokens.extend(unit_tokens)
        content = (TextBlock(text=f"turn {unit_idx}"), *(_img(tok) for tok in unit_tokens))
        await store.consume_input(session_id, f"in_{unit_idx}", UserMessage(content))
        await store.append_response(session_id, assistant(f"ack {unit_idx}"), final=True)
    return tokens


def _make_agent(
    provider: ScriptedProvider,
    store: InMemoryTranscriptStore,
    *,
    selection: ModelSelection = LARGE_VISION,
    host=None,
    tools=(),
) -> Agent:
    return Agent(
        session_id="session",
        models=FakeModelRouter(provider, (selection,)),
        tools=tools,
        hooks=(),
        store=store,
        jobs=FakeJobHost(),
        cwd="/test-owned",
        system="You are helpful.",
        context=ContextConfig(host=host),
    )


# --- 1. Pure helpers and Budget ---------------------------------------------------------


def test_request_image_stats_counts_every_occurrence_and_handles_missing_or_invalid_sizes():
    messages = (
        UserMessage((TextBlock(text="look"), _img("tok_a"), _img("tok_a"))),
        ToolResultMessage("c1", "read", (TextBlock(text="shot"), _img("tok_b"), _img("tok_missing"))),
    )
    assert request_image_tokens(messages) == ("tok_a", "tok_a", "tok_b", "tok_missing")
    assert request_image_stats(messages) == (4, 0)
    assert request_image_stats(
        messages,
        {"tok_a": 1_000, "tok_b": -50, "tok_missing": None},  # type: ignore[dict-item]
    ) == (4, 2_000)
    assert request_image_stats((user("plain text"),), {"tok_a": 1_000}) == (0, 0)


def test_budget_backwards_compatibility_and_guardrail_boundaries():
    legacy = Budget(1_000_000, 1_000_000, 16_000, 30_000, 900_000, 20_000, 50_000)
    assert legacy.image_count == 0
    assert legacy.image_bytes == 0
    assert legacy.over_image_guardrail is False

    # Just below both generous thresholds: 79 images and 36 MiB - 1 byte.
    below_msgs = tuple(UserMessage((_img(f"t{i}"),)) for i in range(MAX_CONTEXT_IMAGES - 1))
    below_sizes = {f"t{i}": 0 for i in range(MAX_CONTEXT_IMAGES - 1)}
    below_sizes["t0"] = MAX_CONTEXT_IMAGE_BYTES - 1
    below_plan = budget(
        _make_request(below_msgs, supports_images=True),
        LARGE_VISION.capabilities,
        transcript=below_msgs,
        image_sizes=below_sizes,
    )
    assert below_plan.est < below_plan.threshold
    assert below_plan.image_count == MAX_CONTEXT_IMAGES - 1
    assert below_plan.image_bytes == MAX_CONTEXT_IMAGE_BYTES - 1
    assert below_plan.over_image_guardrail is False

    # At count threshold (80 images, tiny byte sizes, low token estimate).
    at_count_msgs = tuple(UserMessage((_img(f"c{i}"),)) for i in range(MAX_CONTEXT_IMAGES))
    at_count_plan = budget(
        _make_request(at_count_msgs, supports_images=True),
        LARGE_VISION.capabilities,
        transcript=at_count_msgs,
        image_sizes={f"c{i}": 1024 for i in range(MAX_CONTEXT_IMAGES)},
    )
    assert at_count_plan.est < at_count_plan.threshold
    assert at_count_plan.image_count == MAX_CONTEXT_IMAGES
    assert at_count_plan.over_image_guardrail is True

    # At byte threshold (20 images totaling exactly 36 MiB, low token estimate).
    per_image = MAX_CONTEXT_IMAGE_BYTES // 20
    remainder = MAX_CONTEXT_IMAGE_BYTES - per_image * 20
    at_bytes_msgs = tuple(UserMessage((_img(f"b{i}"),)) for i in range(20))
    at_bytes_sizes = {f"b{i}": per_image + (remainder if i == 0 else 0) for i in range(20)}
    at_bytes_plan = budget(
        _make_request(at_bytes_msgs, supports_images=True),
        LARGE_VISION.capabilities,
        transcript=at_bytes_msgs,
        image_sizes=at_bytes_sizes,
    )
    assert at_bytes_plan.est < at_bytes_plan.threshold
    assert at_bytes_plan.image_count == 20
    assert at_bytes_plan.image_bytes == MAX_CONTEXT_IMAGE_BYTES
    assert at_bytes_plan.over_image_guardrail is True

    # When supports_images=False, images are not serialized on the wire.
    no_vision_plan = budget(
        _make_request(at_count_msgs, supports_images=False),
        LARGE_TEXT_ONLY.capabilities,
        transcript=at_count_msgs,
        image_sizes={f"c{i}": 10 * 1024 * 1024 for i in range(MAX_CONTEXT_IMAGES)},
    )
    assert no_vision_plan.image_count == 0
    assert no_vision_plan.image_bytes == 0
    assert no_vision_plan.over_image_guardrail is False


# --- 2. Loop transition, preview, and live compaction -----------------------------------


async def test_below_thresholds_does_not_trigger_premature_compaction():
    store = InMemoryTranscriptStore()
    tokens = await _seed_image_units(store, MAX_CONTEXT_IMAGES - 1)
    # 79 images totaling ~35.9 MiB (< 36 MiB).
    per_image = (MAX_CONTEXT_IMAGE_BYTES - 100_000) // len(tokens)
    host = _ImageSizeHost({tok: per_image for tok in tokens})
    agent = _make_agent(ScriptedProvider([]), store, host=host)

    preview = await agent.dry_tick(selected=LARGE_VISION)
    assert preview.status == "ready"
    assert preview.transition is None
    assert preview.budget is not None
    assert preview.budget.image_count == MAX_CONTEXT_IMAGES - 1
    assert preview.budget.image_bytes == per_image * len(tokens)
    assert preview.budget.over_image_guardrail is False
    assert len(host.calls) == 1


async def test_count_guardrail_triggers_normal_checkpoint_and_reduces_images():
    store = InMemoryTranscriptStore()
    tokens = await _seed_image_units(store, MAX_CONTEXT_IMAGES)
    host = _ImageSizeHost({tok: 10_000 for tok in tokens})
    provider = ScriptedProvider([[Done(assistant(CHECKPOINT))], [Done(assistant("continued"))]])
    agent = _make_agent(provider, store, host=host)

    preview = await agent.dry_tick(selected=LARGE_VISION)
    assert preview.status == "needs_context_transition"
    assert preview.transition == "checkpoint"
    assert preview.budget is not None
    assert preview.budget.est < preview.budget.threshold
    assert preview.budget.image_count == MAX_CONTEXT_IMAGES

    events = [event async for event in agent.run(input_row("in_next", "keep going"), turn_id="t1")]
    assert isinstance(events[-1], RunEnded) and events[-1].reason == "completed"
    started = [e for e in events if isinstance(e, CompactionStarted)]
    finished = [e for e in events if isinstance(e, CompactionFinished)]
    assert len(started) == 1 and len(finished) == 1 and finished[0].mode == "normal"

    # Request 0 is the checkpoint side turn; Request 1 is the compacted conversation request.
    assert len(provider.requests) == 2
    assert is_checkpoint(provider.requests[0])
    assert not is_checkpoint(provider.requests[1])
    post_images = len(request_image_tokens(provider.requests[1].messages))
    assert 1 <= post_images < 15


async def test_byte_guardrail_triggers_normal_checkpoint_with_few_images():
    store = InMemoryTranscriptStore()
    # 20 images across 20 turns (~32k tokens > KEEP_MAX=20k, so normal_cut moves older turns out).
    tokens = await _seed_image_units(store, 20)
    per_image = (MAX_CONTEXT_IMAGE_BYTES // 20) + 1  # > 36 MiB total
    host = _ImageSizeHost({tok: per_image for tok in tokens})
    provider = ScriptedProvider([[Done(assistant(CHECKPOINT))], [Done(assistant("done"))]])
    agent = _make_agent(provider, store, host=host)

    preview = await agent.dry_tick(selected=LARGE_VISION)
    assert preview.status == "needs_context_transition"
    assert preview.transition == "checkpoint"
    assert preview.budget is not None
    assert preview.budget.image_count == 20
    assert preview.budget.image_bytes >= MAX_CONTEXT_IMAGE_BYTES
    assert preview.budget.est < preview.budget.threshold

    events = [event async for event in agent.run(input_row("in_next", "next"), turn_id="t1")]
    assert isinstance(events[-1], RunEnded) and events[-1].reason == "completed"
    assert len(provider.requests) == 2
    assert is_checkpoint(provider.requests[0])
    assert len(request_image_tokens(provider.requests[1].messages)) < 20
    _, post_bytes = request_image_stats(provider.requests[1].messages, host.sizes)
    assert post_bytes <= KEEP_IMAGE_BYTES
    assert agent._unproductive == 0


async def test_byte_guardrail_compacts_few_large_image_turns_even_below_token_keep():
    # 10 turns x 5 MiB = 50 MiB raw, but only ~16k tokens (<= KEEP_MAX=20k):
    # token-only normal_cut returns None, while image-byte-capped normal_cut trims to <= 9 MiB in one pass.
    store_10 = InMemoryTranscriptStore()
    tokens_10 = await _seed_image_units(store_10, 10)
    sizes_10 = {tok: 5 * 1024 * 1024 for tok in tokens_10}
    view_10 = context_view((await store_10.load_for_preview("session")).entries)
    assert normal_cut(view_10.units, 20_000) is None  # token-only behavior unchanged
    cut_10 = normal_cut(view_10.units, 20_000, keep_image_bytes=KEEP_IMAGE_BYTES, image_sizes=sizes_10)
    assert cut_10 == 17  # 20 units (10 user+assistant turns); keeps tail with only 1 image (5 MiB <= 9 MiB)
    kept_msgs_10 = tuple(msg for unit in view_10.units[cut_10:] for msg in unit.messages)
    assert request_image_stats(kept_msgs_10, sizes_10) == (1, 5 * 1024 * 1024)

    host_10 = _ImageSizeHost(sizes_10)
    provider_10 = ScriptedProvider([[Done(assistant(CHECKPOINT))], [Done(assistant("trimmed 10"))]])
    agent_10 = _make_agent(provider_10, store_10, host=host_10)

    preview_10 = await agent_10.dry_tick(selected=LARGE_VISION)
    assert preview_10.status == "needs_context_transition"
    assert preview_10.transition == "checkpoint"
    assert preview_10.budget is not None
    assert preview_10.budget.est < preview_10.budget.keep
    assert preview_10.budget.image_bytes == 50 * 1024 * 1024

    events_10 = [event async for event in agent_10.run(input_row("in_next", "continue"), turn_id="t1")]
    assert isinstance(events_10[-1], RunEnded) and events_10[-1].reason == "completed"
    assert len(provider_10.requests) == 2
    assert is_checkpoint(provider_10.requests[0])
    post_count_10, post_bytes_10 = request_image_stats(provider_10.requests[1].messages, sizes_10)
    assert post_count_10 == 1
    assert post_bytes_10 == 5 * 1024 * 1024 <= KEEP_IMAGE_BYTES
    assert agent_10._unproductive == 0

    # 14 turns x 4 MiB = 56 MiB raw (~22.4k tokens): token-only cut would keep 12 turns (48 MiB >= 36 MiB),
    # whereas keep_image_bytes=9 MiB keeps 2 turns (8 MiB << 36 MiB) in a single pass.
    store_14 = InMemoryTranscriptStore()
    tokens_14 = await _seed_image_units(store_14, 14)
    sizes_14 = {tok: 4 * 1024 * 1024 for tok in tokens_14}
    host_14 = _ImageSizeHost(sizes_14)
    provider_14 = ScriptedProvider([[Done(assistant(CHECKPOINT))], [Done(assistant("trimmed 14"))]])
    agent_14 = _make_agent(provider_14, store_14, host=host_14)
    events_14 = [event async for event in agent_14.run(input_row("in_next", "continue"), turn_id="t2")]
    assert isinstance(events_14[-1], RunEnded) and events_14[-1].reason == "completed"
    assert len(provider_14.requests) == 2
    assert is_checkpoint(provider_14.requests[0])
    post_count_14, post_bytes_14 = request_image_stats(provider_14.requests[1].messages, sizes_14)
    assert post_count_14 == 2
    assert post_bytes_14 == 8 * 1024 * 1024 <= KEEP_IMAGE_BYTES
    assert agent_14._unproductive == 0


@pytest.mark.parametrize("trigger", ["count", "bytes"])
async def test_unproductive_image_guardrail_checkpoints_stop_after_cap_in_multi_tool_run(trigger):
    # Pinned in-flight turn carries images that exceed the guardrail on a 1M-window route (est << threshold).
    # Across 4 sequential tool calls, checkpoints cannot drop below INEFFECTIVE_RATIO, so _unproductive must
    # increment and stop compaction cleanly after UNPRODUCTIVE_CHECKPOINTS (2) instead of thrashing every step.
    store = InMemoryTranscriptStore()
    await store.consume_input("session", "old_in", UserMessage((TextBlock(text="old"), _img("old_0"))))
    await store.append_response("session", assistant("old reply"), final=True)

    if trigger == "count":
        pinned_images = tuple(_img(f"pin_{i}") for i in range(MAX_CONTEXT_IMAGES))
        sizes = {"old_0": 1024, **{f"pin_{i}": 1024 for i in range(MAX_CONTEXT_IMAGES)}}
    else:
        pinned_images = (_img("pin_huge"),)
        sizes = {"old_0": 1024, "pin_huge": MAX_CONTEXT_IMAGE_BYTES + 4 * 1024 * 1024}

    tool = FakeTool("noop", result=ToolResult((TextBlock(text="ok"),)))
    # Expected provider call order:
    # 1. Step 1: checkpoint #1 (compacts old_in; pinned still over -> _unproductive=1), then model -> call_1
    # 2. Step 2: [pinned, step1] has no movable unit -> model -> call_2
    # 3. Step 3: [pinned, step1, step2] -> checkpoint #2 (compacts step1; pinned still over -> _unproductive=2=_stopped),
    #            then model -> call_3
    # 4. Step 4: _stopped is True -> NO checkpoint! model -> call_4
    # 5. Step 5: _stopped is True -> NO checkpoint! model -> final reply
    scripts = [
        [Done(assistant(CHECKPOINT))],
        [Done(assistant("step 1", calls=[ToolCallBlock("c1", "noop", {})]))],
        [Done(assistant("step 2", calls=[ToolCallBlock("c2", "noop", {})]))],
        [Done(assistant(CHECKPOINT))],
        [Done(assistant("step 3", calls=[ToolCallBlock("c3", "noop", {})]))],
        [Done(assistant("step 4", calls=[ToolCallBlock("c4", "noop", {})]))],
        [Done(assistant("all steps done"))],
    ]
    provider = ScriptedProvider(scripts)
    agent = _make_agent(provider, store, host=_ImageSizeHost(sizes), tools=(tool,))

    events = [
        event
        async for event in agent.run(
            AgentInput("pinned_in", UserMessage((TextBlock(text="work"), *pinned_images))),
            turn_id="t_multi",
        )
    ]
    assert isinstance(events[-1], RunEnded) and events[-1].reason == "completed"
    compactions = [e for e in events if isinstance(e, CompactionFinished)]
    assert len(compactions) == UNPRODUCTIVE_CHECKPOINTS
    assert agent._unproductive == UNPRODUCTIVE_CHECKPOINTS
    assert len(tool.calls) == 4
    assert [is_checkpoint(req) for req in provider.requests] == [True, False, False, True, False, False, False]


async def test_supports_images_false_and_text_only_skip_image_size_lookup():
    # Case 1: supports_images=False skips host lookup completely even with 80 huge images.
    store = InMemoryTranscriptStore()
    tokens = await _seed_image_units(store, MAX_CONTEXT_IMAGES)
    host = _ImageSizeHost({tok: 10 * 1024 * 1024 for tok in tokens})
    agent = _make_agent(ScriptedProvider([]), store, selection=LARGE_TEXT_ONLY, host=host)
    preview = await agent.dry_tick(selected=LARGE_TEXT_ONLY)
    assert preview.status == "ready"
    assert preview.budget is not None
    assert preview.budget.image_count == 0
    assert preview.budget.image_bytes == 0
    assert preview.budget.over_image_guardrail is False
    assert host.calls == []

    # Case 2: text-only conversation on a vision-capable route also skips host lookup.
    text_store = InMemoryTranscriptStore()
    await text_store.consume_input("session", "u1", user("hello"))
    await text_store.append_response("session", assistant("hi"), final=True)
    text_host = _ImageSizeHost()
    text_agent = _make_agent(ScriptedProvider([]), text_store, host=text_host)
    text_preview = await text_agent.dry_tick(selected=LARGE_VISION)
    assert text_preview.status == "ready"
    assert text_host.calls == []


async def test_legacy_and_failing_hosts_degrade_gracefully_without_blocking_count_guardrail():
    store = InMemoryTranscriptStore()
    await _seed_image_units(store, MAX_CONTEXT_IMAGES)

    # Custom ContextHost without image_sizes attribute still enforces count guardrail.
    legacy_agent = _make_agent(ScriptedProvider([]), store, host=_LegacyHost())
    legacy_preview = await legacy_agent.dry_tick(selected=LARGE_VISION)
    assert legacy_preview.status == "needs_context_transition"
    assert legacy_preview.transition == "checkpoint"
    assert legacy_preview.budget is not None
    assert legacy_preview.budget.image_count == MAX_CONTEXT_IMAGES
    assert legacy_preview.budget.image_bytes == 0

    # Host whose image_sizes raises degrades to count-only guardrail instead of crashing.
    failing_host = _ImageSizeHost(error=RuntimeError("db busy"))
    failing_agent = _make_agent(ScriptedProvider([]), store, host=failing_host)
    failing_preview = await failing_agent.dry_tick(selected=LARGE_VISION)
    assert failing_preview.status == "needs_context_transition"
    assert failing_preview.transition == "checkpoint"
    assert failing_preview.budget is not None
    assert failing_preview.budget.image_count == MAX_CONTEXT_IMAGES
    assert failing_preview.budget.image_bytes == 0


async def test_loop_safety_guards_prevent_infinite_retry_or_context_relief():
    many_images = tuple(_img(f"s{i}") for i in range(MAX_CONTEXT_IMAGES))

    # Case 1: Single un-cuttable unit holding 80 images (normal_cut is None, plan.fits is True).
    # Must send directly without compacting or escalating to context_relief.
    single_store = InMemoryTranscriptStore()
    single_provider = ScriptedProvider([[Done(assistant("ok"))]])
    single_agent = _make_agent(
        single_provider,
        single_store,
        host=_ImageSizeHost({f"s{i}": 1024 for i in range(MAX_CONTEXT_IMAGES)}),
    )
    run_events = [
        event
        async for event in single_agent.run(
            AgentInput("big_img_input", UserMessage((TextBlock(text="all 80"), *many_images))),
            turn_id="t1",
        )
    ]
    assert isinstance(run_events[-1], RunEnded) and run_events[-1].reason == "completed"
    assert not [e for e in run_events if isinstance(e, CompactionStarted)]
    assert len(single_provider.requests) == 1

    # Case 2: Old unit + new unit with 80 images: compacts once, post-compaction still has 80 images
    # (`over_image_guardrail=True`), and `ladder.compacted=True` prevents a second compaction loop.
    still_over_store = InMemoryTranscriptStore()
    await still_over_store.consume_input("session", "old_in", UserMessage((TextBlock(text="old"), _img("old_0"))))
    await still_over_store.append_response("session", assistant("old reply"), final=True)
    still_over_provider = ScriptedProvider([[Done(assistant(CHECKPOINT))], [Done(assistant("finished once"))]])
    still_over_agent = _make_agent(
        still_over_provider,
        still_over_store,
        host=_ImageSizeHost({"old_0": 1024, **{f"s{i}": 1024 for i in range(MAX_CONTEXT_IMAGES)}}),
    )
    still_over_events = [
        event
        async for event in still_over_agent.run(
            AgentInput("big_next", UserMessage((TextBlock(text="80 new"), *many_images))),
            turn_id="t2",
        )
    ]
    assert isinstance(still_over_events[-1], RunEnded) and still_over_events[-1].reason == "completed"
    assert len([e for e in still_over_events if isinstance(e, CompactionStarted)]) == 1
    assert len(still_over_provider.requests) == 2
    assert is_checkpoint(still_over_provider.requests[0])
    assert not is_checkpoint(still_over_provider.requests[1])

    # Case 3: Explicit unit check on _context_transition for ladder.compacted=True and _stopped=True.
    multi_store = InMemoryTranscriptStore()
    tokens = await _seed_image_units(multi_store, MAX_CONTEXT_IMAGES)
    multi_agent = _make_agent(
        ScriptedProvider([]),
        multi_store,
        host=_ImageSizeHost({tok: 1024 for tok in tokens}),
    )
    runtime = await multi_store.load_for_preview("session")
    multi_agent._rows = list(runtime.entries)
    prepared = await multi_agent._prepare_conversation(multi_agent.system, LARGE_VISION)
    assert prepared.budget is not None
    assert prepared.budget.fits is True
    assert prepared.budget.over_image_guardrail is True

    assert multi_agent._context_transition(prepared.request, prepared.view, prepared.budget, _Ladder()) == "checkpoint"
    assert (
        multi_agent._context_transition(
            prepared.request, prepared.view, prepared.budget, _Ladder(compacted=True)
        )
        is None
    )
    multi_agent._unproductive = UNPRODUCTIVE_CHECKPOINTS
    assert multi_agent._context_transition(prepared.request, prepared.view, prepared.budget, _Ladder()) is None


# --- 3. VibeyContextHost.image_sizes against real SQLite media_objects ------------------


def test_vibey_context_host_image_sizes_sqlite_fast_path_chunking_and_pk_plan(tmp_path):
    db_path = tmp_path / "media.db"
    engine = sa.create_engine(f"sqlite:///{db_path}")
    try:
        metadata.create_all(engine, tables=[media_objects])
        rows = [
            {
                "token": f"tok_{i:04d}",
                "kind": "image",
                "source": "tool_read",
                "local_path": f"/tmp/img_{i}.png",
                "size_bytes": i * 1024,
                "created_at": "2026-12-15T00:00:00Z",
            }
            for i in range(1, 1_101)
        ]
        rows.extend(
            [
                {
                    "token": "tok_null",
                    "kind": "image",
                    "source": "tool_read",
                    "local_path": "/tmp/null.png",
                    "size_bytes": None,
                    "created_at": "2026-12-15T00:00:00Z",
                },
                {
                    "token": "tok_neg",
                    "kind": "image",
                    "source": "tool_read",
                    "local_path": "/tmp/neg.png",
                    "size_bytes": -42,
                    "created_at": "2026-12-15T00:00:00Z",
                },
            ]
        )
        with engine.begin() as conn:
            conn.execute(media_objects.insert(), rows)

        executed_sql: list[str] = []

        def _record_sql(_conn, _cursor, statement, _parameters, _context, _executemany):
            executed_sql.append(statement)

        event.listen(engine, "before_cursor_execute", _record_sql)
        host = VibeyContextHost(engine, environment=lambda _: {})

        # Fast path: empty token list executes ZERO SQL queries.
        assert host.image_sizes(()) == {}
        assert host.image_sizes(["", ""]) == {}
        assert executed_sql == []

        # Known, NULL, negative, and missing tokens.
        sample = host.image_sizes(["tok_0001", "tok_0001", "tok_null", "tok_neg", "tok_missing"])
        assert sample == {"tok_0001": 1024, "tok_null": 0, "tok_neg": 0}
        assert len(executed_sql) == 1

        # Pin EXPLAIN QUERY PLAN: primary-key SEARCH, never full table SCAN.
        with engine.connect() as conn:
            plan_rows = conn.exec_driver_sql(
                "EXPLAIN QUERY PLAN SELECT token, size_bytes FROM media_objects WHERE token IN (?, ?)",
                ("tok_0001", "tok_0002"),
            ).all()
        plan_text = " ".join(str(row) for row in plan_rows)
        assert "SEARCH media_objects USING" in plan_text
        assert "SCAN media_objects" not in plan_text

        # Chunking >500 tokens: 1,100 unique tokens -> 3 queries (500 + 500 + 100), all sizes exact.
        executed_sql.clear()
        many_tokens = [f"tok_{i:04d}" for i in range(1, 1_101)]
        many_sizes = host.image_sizes(many_tokens)
        assert len(many_sizes) == 1_100
        assert many_sizes["tok_0001"] == 1024
        assert many_sizes["tok_1100"] == 1_100 * 1024
        assert len(executed_sql) == 3
    finally:
        engine.dispose()
