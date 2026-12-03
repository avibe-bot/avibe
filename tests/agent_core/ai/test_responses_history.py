"""Adapter-side decisions only; no engine, model, or simulated serving credentials."""

import json
from dataclasses import replace

import httpx
import pytest

from core.agent_core.ai.openai_responses import OpenAIResponsesAdapter, build_responses_payload
from core.agent_core.ai.provider import Done
from core.agent_core.ai.responses_history import DeltaOutcome, HistoryWitness, LocalLineage, RecoveryWindow, TurnScope
from core.agent_core.messages import AssistantMessage, Origin, TextBlock, UserMessage
from tests.agent_core.ai.test_provider_adapters import _events, _request


def user(text):
    return UserMessage((TextBlock(text),))


def assistant(text):
    return AssistantMessage((TextBlock(text),), Origin("openai", "openai_responses", "model-x"), "stop")


def payload(history, **settings):
    req = replace(_request("openai_responses"), messages=tuple(history), **settings)
    return build_responses_payload(req, req.messages)


async def test_default_adapter_only_posts_full_even_after_a_completed_response_with_an_id():
    # Actual client-side HTTP boundary, in-process transport; no provider egress.
    requests = []

    def receive(req):
        requests.append((req.method, json.loads(req.content)))
        event = {
            "type": "response.completed",
            "response": {
                "id": "resp_mock",
                "status": "completed",
                "output": [
                    {"type": "message", "content": [{"type": "output_text", "text": "ack"}]},
                ],
            },
        }
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, text=f"data: {json.dumps(event)}\n\n")

    history = [user("marker")]
    async with httpx.AsyncClient(transport=httpx.MockTransport(receive)) as client:
        adapter = OpenAIResponsesAdapter(client, gateway=True)
        for _ in range(4):
            req = replace(_request("openai_responses"), messages=tuple(history))
            done = (await _events(adapter, req))[-1]
            assert isinstance(done, Done)
            history.extend([done.message, user("next")])
    assert [len(body["input"]) for _, body in requests] == [1, 3, 5, 7]
    assert all(method == "POST" and "previous_response_id" not in b and b["store"] is False for method, b in requests)


def test_full_three_appends_loss_full_and_next_append():
    # Model outputs are predetermined; test the actual request builder against the complete transcript.
    # Nothing here attests to model recall or authenticates an upstream response.
    history = [user("remember violet")]
    witness = None
    lengths = []
    for turn in range(6):
        body = payload(history)
        if turn == 4:
            witness = None  # socket lost: the next request has no local parent
        start = witness.append_offset(body) if witness else None
        expected = body["input"][start or 0 :]
        lengths.append(len(expected))
        if start is not None:
            assert expected == payload([history[-1]])["input"]
        elif turn == 4:
            assert body == payload(history) and body["input"][0] == payload([user("remember violet")])["input"][0]
        reply = assistant("violet" if turn == 3 else "ok")
        witness = HistoryWitness.record(body, payload([reply])["input"])
        history.extend([reply, user("which marker?")])
    assert lengths == [1, 1, 1, 1, 9, 1]


@pytest.mark.parametrize(
    "change", ["edit", "compact", "system", "tools", "model", "reasoning", "no_append", "assistant"]
)
def test_history_or_request_settings_change_is_not_an_exact_append(change):
    a, b, c = user("first"), assistant("second"), user("third")
    witness = HistoryWitness.record(payload([a]), payload([b])["input"])
    nxt = payload([a, b, c])
    if change == "edit":
        nxt["input"][0] = payload([user("edited")])["input"][0]
    elif change == "compact":
        nxt["input"].pop(0)
    elif change == "no_append":
        nxt["input"].pop()
    elif change == "assistant":
        nxt["input"][-1] = nxt["input"][1]
    else:
        nxt[{"system": "instructions"}.get(change, change)] = None
    assert witness.append_offset(nxt) is None
    assert witness.append_offset(payload([a, b, c])) == 2


def test_signed_reasoning_and_parallel_tool_results_need_exact_ids():
    full = payload([user("use tools")])
    output = [
        {"type": "reasoning", "encrypted_content": "sensitive-fixture"},
        *[{"type": "function_call", "call_id": key, "name": "tool", "arguments": "{}"} for key in ("a", "b")],
    ]
    witness = HistoryWitness.record(full, output)
    results = [{"type": "function_call_output", "call_id": key, "output": "ok"} for key in ("b", "a")]
    prefix = [*full["input"], *output]
    assert witness.append_offset({**full, "input": prefix + results}) == 4
    for suffix in (results[:1], [results[0]] * 2, [{**r, "call_id": "foreign"} for r in results]):
        assert witness.append_offset({**full, "input": prefix + suffix}) is None
    output[0]["encrypted_content"] = "changed"
    assert witness.append_offset({**full, "input": prefix + results}) is None
    assert "sensitive-fixture" not in repr(witness)
    assert HistoryWitness.record(full, []) is None
    assert HistoryWitness.record(full, [output[1], output[1]]) is None


@pytest.mark.parametrize(
    "field",
    ["session", "branch", "source", "model", "account", "generation", "registration_epoch", "credential_version"],
)
def test_changing_scope_discards_the_last_witness_even_with_identical_history(field):
    scope = TurnScope(
        "session", "branch", "source", "model-x", "account", "generation-a", "registration-a", "credential-1"
    )
    lineage = LocalLineage()
    witness = HistoryWitness.record(payload([user("first")]), payload([assistant("second")])["input"])
    first = lineage.begin(scope)
    assert first.previous is None
    assert lineage.complete(first, scope, witness)
    changed = lineage.begin(replace(scope, **{field: "different"}))
    assert changed.previous is None
    assert lineage.begin(scope).previous is None


def test_only_the_last_completed_turn_survives_a_late_terminal_or_cancel():
    scope = TurnScope("s", "b", "r", "m", "account", "socket", "reg", "v1")
    lineage = LocalLineage()
    witness = HistoryWitness.record(payload([user("one")]), payload([assistant("two")])["input"])
    first = lineage.begin(scope)
    second = lineage.begin(scope)
    assert not lineage.complete(first, scope, witness)
    assert lineage.complete(second, scope, witness)
    assert not lineage.complete(second, scope, None)  # duplicate terminal must not change committed history
    third = lineage.begin(scope)
    assert third.previous is witness
    assert not lineage.complete(third, replace(scope, generation="later"), witness)
    fourth = lineage.begin(scope)
    assert fourth.previous is None
    lineage.clear()
    assert not lineage.complete(fourth, scope, witness)
    assert lineage.begin(scope).previous is None


def test_a_changed_route_needs_new_admission_even_for_a_known_pre_write_rejection():
    assert not RecoveryWindow().finish(DeltaOutcome.NOT_SENT, was_delta=True, same_route=False)


@pytest.mark.parametrize("reason", [DeltaOutcome.NOT_SENT, DeltaOutcome.PARENT_REJECTED])
def test_definitive_rejection_and_its_later_close_cannot_double_recreate(reason):
    window = RecoveryWindow()
    assert window.finish(reason, was_delta=True, same_route=True)
    assert not window.finish("close", was_delta=True, same_route=True)
    assert not window.finish(reason, was_delta=True, same_route=True)


@pytest.mark.parametrize(
    "fact", ["close", "1008", "unknown", "written", "connection_reset", "previous_response_not_found"]
)
def test_unverified_or_ambiguous_outcome_is_terminal_even_if_late_signals_arrive(fact):
    window = RecoveryWindow()
    assert not window.finish(fact, was_delta=True, same_route=True)
    assert not window.finish(DeltaOutcome.NOT_SENT, was_delta=True, same_route=True)


@pytest.mark.parametrize("blocker", ["partial", "tool", "cancel", "http", "new_socket_full"])
def test_no_replay_after_progress_cancel_or_full(blocker):
    window = RecoveryWindow()
    if blocker in ("partial", "tool", "cancel", "http"):
        window.seal()
    assert not window.finish(DeltaOutcome.PARENT_REJECTED, was_delta=blocker != "new_socket_full", same_route=True)
