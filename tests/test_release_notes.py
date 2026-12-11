import json
import urllib.error
import urllib.request
from io import BytesIO

import pytest

from scripts import release_notes as notes


def chat(content):
    return {"choices": [{"finish_reason": "stop", "message": {"content": content}}]}


@pytest.fixture
def fake_api(monkeypatch):
    """Intercept the HTTPS transport; no request can reach a real provider."""
    def install(answer):
        calls = []
        monkeypatch.setattr(notes, "sleep", lambda _: None)

        def open_request(request, *, timeout):
            calls.append(request)
            status, body = answer(request)
            if status >= 300:
                raise urllib.error.HTTPError(request.full_url, status, "fixture", {}, None)
            return BytesIO(json.dumps(body).encode())

        monkeypatch.setattr(urllib.request.OpenerDirector, "open", lambda _, *a, **kw: open_request(*a, **kw))
        return calls

    return install


@pytest.fixture
def commits():
    return [(f"{i:040x}", f"User-facing change {i} (#{1000 + i})") for i in range(1, 407)]


def generate(commits, *, tag="v3.2.13", limit="", **env):
    return notes.generate(tag, "v3.2.12", "avibe-bot/avibe", commits, {}, limit, {
        "OPENAI_API_KEY": "fixture-key", **env,
    })


def fake_notes(commits, *, omit=None):
    remaining = list(commits)

    def answer(request):
        payload = json.loads(request.data)
        prompt = payload["messages"][-1]["content"]
        if "\nCommit data:\n" not in prompt:
            assert not remaining
            return 200, chat("## Highlights\n\n- Upgrade benefit\n\n---\n\n## 亮点\n\n- 升级改进")
        part = json.loads(prompt.split("\nCommit data:\n", 1)[1])
        assert 0 < len(part) <= 32
        assert [(item["sha"], item["subject"]) for item in part] == remaining[:len(part)]
        del remaining[:len(part)]
        return 200, chat(json.dumps({
            "covered_shas": [item["sha"] for item in part if item["sha"] != omit],
            "summary": f"Observed changes through {part[-1]['subject'][:120]}",
        }))

    return answer


def test_406_commits_are_all_sent_and_accounted_for_before_bilingual_merge(fake_api, commits):
    calls = fake_api(fake_notes(commits))
    result = generate(commits)
    assert len(calls) > 2
    url = "https://github.com/avibe-bot/avibe/compare/v3.2.12...v3.2.13"
    assert result == (
        f"## Highlights\n\n- Upgrade benefit\n\n**Full Changelog**: {url}\n\n---\n\n"
        f"## 亮点\n\n- 升级改进\n\n**Full Changelog**: {url}\n"
    )
    assert all(call.full_url == "https://api.openai.com/v1/chat/completions" for call in calls)
    assert all(call.get_header("Authorization") == "Bearer fixture-key" for call in calls)
    assert all(json.loads(call.data)["model"] == "gpt-5.6-sol" for call in calls)
    assert commits[-1][1] in json.loads(calls[-1].data)["messages"][-1]["content"]


def test_byte_budget_splits_before_the_commit_count_limit(fake_api):
    commits = [(f"{i:040x}", "改" * 3_000) for i in range(5)]
    calls = fake_api(fake_notes(commits))
    generate(commits)
    assert len(calls) == 4  # 2 + 2 + 1 commits, then the bilingual merge
    for call in calls[:-1]:
        prompt = json.loads(call.data)["messages"][-1]["content"]
        assert len(prompt.split("\nCommit data:\n", 1)[1].encode()) <= 24_000


def test_large_summary_set_reduces_all_parts_before_final_merge(fake_api, commits):
    answers = fake_notes(commits)
    covered_parts = set()

    def answer(request):
        prompt = json.loads(request.data)["messages"][-1]["content"]
        if "\nCommit data:\n" in prompt:
            status, body = answers(request)
            part = json.loads(body["choices"][0]["message"]["content"])
            part["summary"] = part["covered_shas"][0] + "x" * 1_960
            covered_parts.add(part["covered_shas"][0])
            return status, chat(json.dumps(part))
        batch = json.loads(prompt.split("\nSummaries:\n", 1)[1])
        if prompt.startswith("Combine ALL"):
            return 200, chat(" ".join(summary[:40] for summary in batch))
        assert {sha for summary in batch for sha in summary.split()} == covered_parts
        return answers(request)

    calls = fake_api(answer)
    assert generate(commits).count("**Full Changelog**:") == 2
    assert len(calls) > len(covered_parts) + 1


@pytest.mark.parametrize("stable", [True, False])
def test_unaccounted_for_commit_blocks_stable_or_falls_back_to_the_whole_rc(fake_api, commits, stable, capsys):
    fake_api(fake_notes(commits, omit=commits[-1][0]))
    if stable:
        with pytest.raises(notes.NotesError, match="405 of 406 commits"):
            generate(commits)
    else:
        body = generate(commits, tag="gh-v3.2.13rc1")
        assert body.startswith("Fallback release notes:")
        assert [line.split()[1] for line in body.splitlines() if line.startswith("- ")] == [
            sha for sha, _ in commits
        ]
        assert "405 of 406 commits" in capsys.readouterr().err


@pytest.mark.parametrize("transient", [429, 503, None], ids=["rate-limit", "server-error", "network"])
def test_transient_retry_keeps_accounting_and_resends_only_failed_part(fake_api, commits, transient):
    answer = fake_notes(commits, omit=commits[-1][0])
    attempts = 0

    def flaky(request):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            if transient is None:
                raise urllib.error.URLError("fixture-key")
            return transient, {"error": "fixture-key"}
        return answer(request)

    calls = fake_api(flaky)
    with pytest.raises(notes.NotesError, match="405 of 406 commits"):
        generate(commits)
    assert calls[0].data == calls[1].data
    assert all(call.data != calls[0].data for call in calls[2:])


def test_fenced_chunk_and_crlf_final_are_accepted(fake_api, commits):
    answer = fake_notes(commits[:1])

    def wrapped(request):
        status, body = answer(request)
        message = body["choices"][0]["message"]
        content = message["content"]
        message["content"] = (
            f"```json\r\n{content}\r\n```" if content.startswith("{") else content.replace("\n", "\r\n")
        )
        return status, body

    fake_api(wrapped)
    body = generate(commits[:1])
    assert "\n\n---\n\n## 亮点" in body
    assert "\r" not in body


def test_nonshrinking_merge_fails_before_another_paid_request():
    class Provider:
        def complete(self, _prompt):
            pytest.fail("A non-shrinking round must not make a request")

    with pytest.raises(notes.NotesError, match="cannot reduce"):
        notes.merge(Provider(), ["\x01" * 2500] * 2, "avibe-bot/avibe", "v3.2.12..v3.2.13", "")


def test_planning_handles_700_commits_and_refuses_oversized_ranges_before_spending(fake_api):
    commits = [(f"{i:040x}", f"Change number {i}") for i in range(2000)]
    calls = fake_api(fake_notes(commits[:700]))
    generate(commits[:700])
    assert len(calls) == 23
    with pytest.raises(notes.NotesError, match="exceeds the 48-attempt budget before generation"):
        generate(commits)
    assert len(calls) == 23


def test_retries_consume_total_attempt_budget(fake_api, monkeypatch, commits):
    monkeypatch.setattr(notes, "MAX_API_ATTEMPTS", 2)
    calls = fake_api(lambda _: (503, {}))
    with pytest.raises(notes.NotesError, match="request budget exhausted"):
        generate(commits[:1])
    assert len(calls) == 2


@pytest.mark.parametrize("response", [
    (401, {"error": "fixture-key"}), (200, chat("")), (200, chat("not JSON")),
    (200, chat(json.dumps({"covered_shas": [], "summary": "\x01" * 2500}))),
])
def test_bad_provider_answer_is_safe_and_stops_stable(fake_api, commits, response):
    calls = fake_api(lambda _: response)
    with pytest.raises(notes.NotesError, match="0 of 406 commits") as error:
        generate(commits)
    assert "fixture-key" not in str(error.value)
    assert len(calls) == 1


@pytest.mark.parametrize("ids", [["0" * 39 + "1"] * 2, ["0" * 39 + "1", "f" * 40]])
def test_duplicate_or_foreign_shas_are_not_accepted(fake_api, commits, ids):
    fake_api(lambda _: (200, chat(json.dumps({"covered_shas": ids, "summary": "Some notes"}))))
    with pytest.raises(notes.NotesError, match="mismatched commit SHAs; accounted for 1 of 406 commits"):
        generate(commits)


def test_manual_limit_cannot_cut_stable_and_visibly_marks_partial_rc(fake_api, commits, capsys):
    calls = fake_api(fake_notes(commits[:2]))
    with pytest.raises(notes.NotesError, match="2 of 406"):
        generate(commits, limit="2")
    assert not calls
    body = generate(commits, tag="gh-v3.2.13rc1", limit="2")
    assert body.startswith("> **Partial release notes:")
    assert "::warning::" in capsys.readouterr().err


@pytest.mark.parametrize("limit", ["0", "-5", "200; touch pwned", " "])
def test_invalid_manual_limit_is_never_used(fake_api, commits, limit):
    calls = fake_api(lambda _: pytest.fail("provider should not be called for an invalid limit"))
    with pytest.raises(notes.NotesError, match="Invalid max_commits"):
        generate(commits, limit=limit)
    assert not calls


def test_failed_partial_rc_falls_back_to_all_commits(fake_api, commits):
    fake_api(lambda _: (503, {}))
    body = generate(commits, tag="gh-v3.2.13rc1", limit="2")
    assert "Partial release notes" not in body
    assert body.count("\n- ") == 406


@pytest.mark.parametrize("url", [
    "http://relay.example/v1", "https://name:fixture-password@relay.example/v1", "https://bad_host/v1",
    "https://relay.example /v1", "https://relay.example/v1\n", "https://relay.example:99999/v1",
    "https://relay.example/v1?target=elsewhere", "https://relay.example/v1#fragment",
    "https://relay.example\\@somewhere/v1",
])
def test_invalid_endpoint_fails_without_repeating_it(url):
    with pytest.raises(notes.NotesError, match="RELEASE_NOTES_API_BASE_URL") as error:
        notes.provider_config({"RELEASE_NOTES_API_BASE_URL": url})
    assert url not in str(error.value)
    assert "fixture-password" not in str(error.value)


@pytest.mark.parametrize("bad_model", ["  ", "../../api", "x; y", "hello\nworld"])
def test_invalid_model_is_rejected(bad_model):
    with pytest.raises(notes.NotesError, match="model ID"):
        notes.provider_config({"RELEASE_NOTES_MODEL": bad_model})


def test_probe_has_no_inference_and_prefers_manual_model(fake_api):
    calls = fake_api(lambda _: (200, {"id": "manual-model"}))
    notes.probe({
        "OPENAI_API_KEY": "fixture-key",
        "RELEASE_NOTES_API_BASE_URL": "https://relay.example:8443/compatible/v1/",
        "RELEASE_NOTES_MODEL": "repo-model",
        "RELEASE_NOTES_MANUAL_MODEL": "manual-model",
    })
    request, = calls
    assert request.full_url == "https://relay.example:8443/compatible/v1/models/manual-model"
    assert request.get_method() == "GET"
    assert request.data is None
    assert request.get_header("Authorization") == "Bearer fixture-key"
    assert notes.provider_config({"RELEASE_NOTES_MANUAL_MODEL": "", "RELEASE_NOTES_MODEL": "repo-model"})[1] == "repo-model"
    assert notes.provider_config({"RELEASE_NOTES_MODEL": "", "RELEASE_NOTES_API_BASE_URL": ""}) == (
        "https://api.openai.com/v1", "gpt-5.6-sol",
    )


def test_probe_refuses_auth_failure_and_wrong_model(fake_api):
    fake_api(lambda _: (401, {"message": "fixture-key"}))
    with pytest.raises(notes.NotesError, match="HTTP 401") as error:
        notes.probe({"OPENAI_API_KEY": "fixture-key"})
    assert "fixture-key" not in str(error.value)
    fake_api(lambda _: (200, {"id": "different-model"}))
    with pytest.raises(notes.NotesError, match="did not confirm"):
        notes.probe({"OPENAI_API_KEY": "fixture-key"})
