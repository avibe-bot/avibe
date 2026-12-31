import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.request
from io import BytesIO
from pathlib import Path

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
            response = BytesIO(body if isinstance(body, bytes) else json.dumps(body).encode())
            response.status = status
            return response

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


def fake_notes(commits, *, fail_at=None):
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
        if any(item["sha"] == fail_at for item in part):
            return 200, chat("")
        del remaining[:len(part)]
        return 200, chat(json.dumps({"summary": f"Observed changes through {part[-1]['subject'][:120]}"}))

    return answer


@pytest.fixture
def release_tree(tmp_path, monkeypatch):
    # Older releases can run a newer script from a separate tooling checkout.
    i18n = tmp_path / "ui/src/i18n"
    i18n.mkdir(parents=True)
    for lang, member, feature in (("en", "Teammate", "Cocoon"), ("zh", "队友", "茧房")):
        catalog = json.loads((Path("ui/src/i18n") / f"{lang}.json").read_text(encoding="utf-8"))
        catalog["permissions"]["roles"]["member"] = member
        catalog["settings"]["experimental"]["sourceFilter"]["title"] = feature
        (i18n / f"{lang}.json").write_text(json.dumps(catalog), encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    return i18n


@pytest.fixture
def rehearsal_repo(release_tree, monkeypatch):
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")

    def git(*args, data=None):
        return subprocess.run(["git", *args], input=data, capture_output=True, check=True, text=True).stdout.strip()

    git("init", "-q", "-b", "master")
    stream = []
    for i in range(409):
        subject = f"Fixture commit {i}"
        stream.append(f"commit refs/heads/master\ncommitter Fixture <fixture@example.test> {i + 1} +0000\n"
                      f"data {len(subject)}\n{subject}\n")
    git("fast-import", "--quiet", data="".join(stream))
    git("tag", "v3.2.11", "master~408")
    git("tag", "v3.2.12", "master~2")
    git("tag", "gh-v3.2.12rc9", "master~2")
    git("tag", "v3.2.13", "master")  # A tag beyond the pinned candidate.
    candidate = git("rev-parse", "master~1")
    git("checkout", "--detach", candidate)
    return git, candidate


def rehearsal_args(monkeypatch, repo, notes_range):
    git, candidate = repo
    runner_temp = Path.cwd() / "runner-temp"
    runner_temp.mkdir()
    monkeypatch.setenv("RUNNER_TEMP", str(runner_temp))
    for name in ("NOTES_REHEARSAL_OUT", "GITHUB_ACTIONS", "GITHUB_REF", "GITHUB_REF_TYPE", "TAG"):
        monkeypatch.delenv(name, raising=False)
    for name, value in {
        "NOTES_RANGE": notes_range, "DRY_RUN_SHA": candidate, "GITHUB_REPOSITORY": "avibe-bot/avibe",
        "GITHUB_STEP_SUMMARY": "summary.md", "OPENAI_API_KEY": "fixture-key", "MAX_COMMITS": "",
        "RELEASE_NOTES_API_BASE_URL": "", "RELEASE_NOTES_MODEL": "", "RELEASE_NOTES_MANUAL_MODEL": "",
    }.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(sys, "argv", ["release_notes.py", "rehearse"])
    return git, candidate


@pytest.mark.parametrize(("notes_range", "tip", "count", "parts", "tag_run"), [
    ("v3.2.12..master", "HEAD", 1, 1, False), ("v3.2.12..master", "HEAD", 1, 1, True),
    ("v3.2.11..v3.2.12", "v3.2.12", 406, 13, False),
])
def test_rehearsal_reads_exact_local_range_and_keeps_summary_metrics_only(
    tmp_path, monkeypatch, fake_api, rehearsal_repo, capsys, notes_range, tip, count, parts, tag_run,
):
    git, _ = rehearsal_args(monkeypatch, rehearsal_repo, notes_range)
    if tag_run:
        monkeypatch.setenv("GITHUB_ACTIONS", "true")
        monkeypatch.setenv("GITHUB_REF_TYPE", "tag")
    output = tmp_path / "preview.md"
    if tip != "HEAD":  # Rehearsing a range ending at a tag is not a tag run.
        monkeypatch.setenv("NOTES_REHEARSAL_OUT", str(output))
    left = notes_range.split("..")[0]
    commits = [tuple(line.split(" ", 1)) for line in git("log", "--format=%H %s", f"{left}..{tip}").splitlines()]
    calls = fake_api(fake_notes(commits))
    assert notes.main() == 0
    fields = (tmp_path / "summary.md").read_text().splitlines()
    assert fields[:4] == [f"Commits: {count}", f"Parts: {parts}", f"API calls: {parts + 1}", f"Accounted commits: {count}"]
    assert re.fullmatch(r"Characters out: [1-9][0-9]*", fields[4])
    assert re.fullmatch(r"Seconds: [0-9]+\.[0-9]+", fields[5])
    assert len(fields) == 6 and len(calls) == parts + 1
    assert not (tmp_path / "runner-temp/rehearsal-notes.txt").exists()
    system = json.loads(calls[-1].data)["messages"][0]["content"]
    assert "Teammate/队友" in system and "Cocoon/茧房" in system
    if tip != "HEAD":
        body = output.read_text(encoding="utf-8")
        assert "Upgrade benefit" in body and "升级改进" in body and body.count("**Full Changelog**") == 2
        assert fields[4] == f"Characters out: {len(body)}"
    else:
        assert not output.exists()
    assert not (tmp_path / "release.md").exists() and not (tmp_path / "commits.txt").exists()
    assert capsys.readouterr() == ("", "")


@pytest.mark.parametrize("padding", ["", "改\n" * 190_000, "`" * 400_000], ids=["normal", "utf8", "long-fence"])
def test_actions_rehearsal_fences_notes_after_counts_and_bounds_summary(
    monkeypatch, fake_api, rehearsal_repo, capsys, padding,
):
    rehearsal_args(monkeypatch, rehearsal_repo, "v3.2.12..master")
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    summary = Path("summary.md")
    summary.write_text("Earlier step text\n", encoding="utf-8")
    body = "English\n::warning::x\n```\n</details>\r::set-output name=x::y\n---\n中文\n" + padding
    responses = iter([chat(json.dumps({"summary": "One change"})), chat(body)])
    fake_api(lambda _: (200, json.dumps(next(responses), ensure_ascii=False).encode()))
    assert notes.main() == 0
    assert capsys.readouterr() == ("", "")
    assert summary.stat().st_size <= 1_048_576
    text = summary.read_text(encoding="utf-8")
    counts, preview = text.split("\n<details>", 1)
    assert counts.startswith("Earlier step text\nCommits: 1\n") and "Seconds: " in counts
    artifact = Path("runner-temp/rehearsal-notes.txt").read_bytes().decode("utf-8")
    metrics, full_body = artifact.split("\n\n", 1)
    assert metrics + "\n" == counts.removeprefix("Earlier step text\n")
    assert full_body.startswith("English\n::warning::x\n```\n</details>\r::set-output name=x::y\n")
    assert "\n---\n\n中文" + ("\n" + padding.rstrip() if padding else "") + "\n\n**Full Changelog**" in full_body
    assert full_body.count("**Full Changelog**") == 2 and f"Characters out: {len(full_body)}\n" in counts
    opening, content, closing = preview.split("\n\n", 2)
    assert "<summary>" in opening and closing.startswith("</details>")
    fence, *lines, end = content.splitlines()
    assert fence == end and set(fence) == {"`"} and len(fence) > max(map(len, re.findall(r"`+", "\n".join(lines))))
    assert all(line.startswith("| ") for line in lines)
    assert [line[2:] for line in lines[:5]] == ["English", "::warning::x", "```", "</details>", "::set-output name=x::y"]
    assert "| 中文" in lines
    assert ("truncated" in closing) == bool(padding)
    if not padding:
        assert content.count("**Full Changelog**") == 2


@pytest.mark.parametrize("temp", [None, "", "runner-temp", "missing", "existing", "symlink"])
def test_actions_rehearsal_requires_fresh_runner_artifact_before_inference(monkeypatch, fake_api, rehearsal_repo, temp):
    rehearsal_args(monkeypatch, rehearsal_repo, "v3.2.12..master")
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    artifact = Path("runner-temp/rehearsal-notes.txt")
    if temp is None:
        monkeypatch.delenv("RUNNER_TEMP")
    elif temp == "existing":
        artifact.write_text("keep")
    elif temp == "symlink":
        artifact.symlink_to("other.txt")
    else:
        monkeypatch.setenv("RUNNER_TEMP", temp)
    calls = fake_api(lambda _: pytest.fail("Refuse before inference"))
    assert notes.main() == 1 and not calls
    assert not Path("rehearsal-notes.txt").exists() and not Path("summary.md").exists()


def test_nearly_full_summary_never_cuts_a_line_prefix_or_fence():
    for budget in range(256):
        text = notes.actions_rehearsal_summary("Counts\n", "中文\n" + "`" * 200, budget)
        assert len(text.encode()) <= budget
        if "<details>" in text:
            _, block, closing = text.split("<details>", 1)[1].split("\n\n", 2)
            fence, *lines, end = block.splitlines()
            assert len(fence) >= 3 and fence == end and "truncated" in closing
            assert lines and all(line.startswith("| ") for line in lines)


@pytest.mark.parametrize(("name", "value"), [
    ("TAG", "v3.2.13"), ("GITHUB_REF", "refs/tags/gh-v3.2.13rc1"), ("GITHUB_REF_TYPE", "tag"), ("GITHUB_ACTIONS", "true"),
    ("NOTES_REHEARSAL_OUT", "./summary.md"), ("NOTES_REHEARSAL_OUT", "missing/preview.md"),
    ("NOTES_REHEARSAL_OUT", "existing.md"),
])
def test_rehearsal_refuses_unsafe_output_before_inference(monkeypatch, fake_api, rehearsal_repo, capsys, name, value):
    rehearsal_args(monkeypatch, rehearsal_repo, "v3.2.12..master")
    Path("existing.md").write_text("keep")
    monkeypatch.setenv("NOTES_REHEARSAL_OUT", "preview.md")
    monkeypatch.setenv(name, value)
    calls = fake_api(lambda _: pytest.fail("Refuse before inference"))
    assert notes.main() == 1 and "NOTES_REHEARSAL_OUT" in capsys.readouterr().err
    assert not calls and not Path("preview.md").exists() and not Path("summary.md").exists()
    assert Path("existing.md").read_text() == "keep"


@pytest.mark.parametrize("summary", [None, ""])
def test_local_preview_needs_no_step_summary(monkeypatch, fake_api, rehearsal_repo, summary):
    git, candidate = rehearsal_args(monkeypatch, rehearsal_repo, "v3.2.12..master")
    if summary is None:
        monkeypatch.delenv("GITHUB_STEP_SUMMARY")
    else:
        monkeypatch.setenv("GITHUB_STEP_SUMMARY", summary)
    monkeypatch.setenv("NOTES_REHEARSAL_OUT", "preview.md")
    fake_api(fake_notes([(candidate, git("log", "-1", "--format=%s"))]))
    assert notes.main() == 0
    assert "升级改进" in Path("preview.md").read_text(encoding="utf-8")


def test_rehearsal_missing_accounting_fails_closed_even_for_rc(
    tmp_path, monkeypatch, fake_api, rehearsal_repo, capsys,
):
    git, _ = rehearsal_args(monkeypatch, rehearsal_repo, "v3.2.11..gh-v3.2.12rc9")
    commits = [tuple(line.split(" ", 1)) for line in git("log", "--format=%H %s", "v3.2.11..gh-v3.2.12rc9").splitlines()]
    calls = fake_api(fake_notes(commits, fail_at=commits[-1][0]))
    assert notes.main() == 1
    out, err = capsys.readouterr()
    assert not out and "384 of 406 commits" in err and "fallback" not in err
    assert err.count("outcome=empty_answer") == 2
    assert len(calls) == 14 and calls[-1].data == calls[-2].data
    assert "384 of 406 commits" in (tmp_path / "summary.md").read_text()
    assert not (tmp_path / "release.md").exists()


@pytest.mark.parametrize(("notes_range", "override", "error"), [
    ("v3.2.11...v3.2.12", {}, "notes_range"), ("v3.2.11..master ", {}, "notes_range"),
    ("v3.2.11..HEAD", {}, "notes_range"), ("v3.2.11..v3.2.99", {}, "not resolve"),
    ("v3.2.12..v3.2.11", {}, "ancestor"), ("v3.2.11..v3.2.13", {}, "ancestor"),
    ("v3.2.12..v3.2.12", {}, "no commits"), ("v3.2.11..master", {"MAX_COMMITS": "1"}, "max_commits"),
    ("v3.2.11..master", {"DRY_RUN_SHA": ""}, "dry run"),
    ("v3.2.11..master", {"DRY_RUN_SHA": "2" * 40}, "exact dry-run commit"),
])
def test_rehearsal_rejects_invalid_range_before_any_provider_call(
    tmp_path, monkeypatch, fake_api, rehearsal_repo, capsys, notes_range, override, error,
):
    rehearsal_args(monkeypatch, rehearsal_repo, notes_range)
    for key, value in override.items():
        monkeypatch.setenv(key, value)
    calls = fake_api(lambda _: pytest.fail("Invalid rehearsal must not call the provider"))
    assert notes.main() == 1
    assert error in capsys.readouterr().err
    assert not calls and not (tmp_path / "summary.md").exists()


def test_406_commits_are_all_sent_and_accounted_for_before_bilingual_merge(fake_api, commits, tmp_path):
    calls = fake_api(fake_notes(commits))
    preview = tmp_path / "preview.md"
    summary = tmp_path / "summary.md"
    result = generate(commits, NOTES_REHEARSAL_OUT=str(preview), GITHUB_ACTIONS="true", GITHUB_STEP_SUMMARY=str(summary),
                      RUNNER_TEMP=str(tmp_path))
    assert not preview.exists() and not summary.exists() and not (tmp_path / "rehearsal-notes.txt").exists()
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


@pytest.mark.parametrize("extras", [{}, {"covered_shas": ["short", None, "short"]}], ids=["no-ids", "mangled-ids"])
def test_summary_accounts_for_sent_commits_without_model_ids(fake_api, commits, extras):
    seen = []

    def answer(request):
        prompt = json.loads(request.data)["messages"][-1]["content"]
        _, separator, data = prompt.partition("\nCommit data:\n")
        if not separator:
            return 200, chat("English\n\n---\n\n中文")
        seen.extend((item["sha"], item["subject"]) for item in json.loads(data))
        return 200, chat(json.dumps({"summary": "Fixture summary", **extras}))

    calls = fake_api(answer)
    provider = notes.Provider(notes.DEFAULT_BASE, notes.DEFAULT_MODEL, "fixture-key")
    result = notes.render_notes(provider, commits, {}, 406, "avibe-bot/avibe", "v3.2.11..v3.2.12", "")
    assert seen == commits  # No omissions, repeats or reordered commits across the parts.
    assert result.accounted == 406
    assert len(calls) == 14  # No retry when the only bad data is an unused extra field.
    for call in calls[:-1]:
        prompt = json.loads(call.data)["messages"][-1]["content"]
        assert "covered_shas" not in prompt.partition("\nCommit data:\n")[0]


def test_incomplete_part_plan_cannot_reach_merge(fake_api, commits, monkeypatch):
    monkeypatch.setattr(notes, "plan_parts", lambda *args: [])
    calls = fake_api(lambda _: pytest.fail("An incomplete plan must not reach the merge request"))
    with pytest.raises(notes.NotesError, match="accounted for 0 of 406 commits"):
        generate(commits)
    assert not calls


def test_byte_budget_splits_before_the_commit_count_limit(fake_api):
    commits = [(f"{i:040x}", "改" * 3_000) for i in range(5)]
    calls = fake_api(fake_notes(commits))
    generate(commits)
    assert len(calls) == 4  # 2 + 2 + 1 commits, then the bilingual merge
    for call in calls[:-1]:
        prompt = json.loads(call.data)["messages"][-1]["content"]
        assert len(prompt.split("\nCommit data:\n", 1)[1].encode()) <= 24_000


@pytest.mark.parametrize(("tag", "lang", "key", "blank"), [
    ("v3.2.13", "en", "permissions.roles.member", False), ("gh-v3.2.13rc1", "zh", "permissions.roles.viewer", False),
    ("gh-v3.2.13rc1", "en", "agents.detail.effort", True),
    ("gh-v3.2.13rc1", "zh", "settings.experimental.contextRewrite.title", False),
])
def test_invalid_ui_name_stops_before_inference_or_fallback(release_tree, fake_api, commits, tag, lang, key, blank):
    path = release_tree / f"{lang}.json"
    catalog = json.loads(path.read_text(encoding="utf-8"))
    parent = catalog
    *parts, leaf = key.split(".")
    for part in parts:
        parent = parent[part]
    if blank:
        parent[leaf] = "  "
    else:
        del parent[leaf]
    path.write_text(json.dumps(catalog), encoding="utf-8")
    calls = fake_api(fake_notes(commits[:1]))
    with pytest.raises(notes.NotesError, match=rf"{lang}\.json.*{re.escape(key)}"):
        generate(commits[:1], tag=tag)
    assert not calls


@pytest.mark.parametrize("content", [
    None, "{", "[]", '{"terms":{"Session":"会话"}}', '{"terms":{"Session":" "},"unavailable":["Android app"]}',
    '{"terms":{"Session":"会话"},"unavailable":"Android app"}',
])
def test_invalid_release_terms_stop_before_inference_or_fallback(tmp_path, monkeypatch, fake_api, commits, content):
    path = tmp_path / "release_notes_terms.json"
    monkeypatch.setattr(notes, "TERMS_FILE", path)
    if content is not None:
        path.write_text(content, encoding="utf-8")
    calls = fake_api(fake_notes(commits[:1]))
    with pytest.raises(notes.NotesError, match="release_notes_terms.json"):
        generate(commits[:1], tag="gh-v3.2.13rc1")
    assert not calls


def test_large_summary_set_reduces_all_parts_before_final_merge(fake_api, commits):
    answers = fake_notes(commits)
    covered_parts = set()

    def answer(request):
        prompt = json.loads(request.data)["messages"][-1]["content"]
        if "\nCommit data:\n" in prompt:
            status, _ = answers(request)
            sha = json.loads(prompt.split("\nCommit data:\n", 1)[1])[0]["sha"]
            covered_parts.add(sha)
            return status, chat(json.dumps({"summary": sha + "x" * 1_960}))
        batch = json.loads(prompt.split("\nSummaries:\n", 1)[1])
        if prompt.startswith("Combine ALL"):
            return 200, chat(" ".join(summary[:40] for summary in batch))
        assert {sha for summary in batch for sha in summary.split()} == covered_parts
        return answers(request)

    calls = fake_api(answer)
    assert generate(commits).count("**Full Changelog**:") == 2
    assert len(calls) > len(covered_parts) + 1

    # Even intermediate English summaries must use the UI name, not a translation.
    for call in calls:
        system = json.loads(call.data)["messages"][0]["content"]
        assert "English/Chinese" in system
        assert "Standard/标准档, Protected/保护档" in system
        assert "Settings > Messages/设置 > 消息" in system and "Session/会话" in system
        assert "Deliver right away (steer switch)/立即送达" in system
        assert "goes straight to it (steer behavior)/直接送达" in system
        assert system.index("Session/会话") < system.index("Android app") < system.index("Highlights") < system.index("groundwork")
        assert "Owner/所有者, Member/管理者, Viewer/查看者" in system
        assert "Editor" not in system and "编辑者" not in system
        assert "Restore points/存档点, Context rewrite/上下文改写, Information cocoon/信息茧房, Reasoning effort/推理强度" in system
        assert "In the final release notes, leave out commits that only change tests, CI, release tooling, design frames or plans" in system
        assert "unless they change how installed Avibe behaves" in system
        assert "Never use our internal build-team words: floor, probe, fixture, gate, harness" in system


@pytest.mark.parametrize("stable", [True, False])
def test_unaccounted_part_blocks_stable_or_falls_back_to_the_whole_rc(fake_api, commits, stable, capsys):
    fake_api(fake_notes(commits, fail_at=commits[-1][0]))
    if stable:
        with pytest.raises(notes.NotesError, match="384 of 406 commits"):
            generate(commits)
    else:
        body = generate(commits, tag="gh-v3.2.13rc1")
        assert body.startswith("Fallback release notes:")
        assert [line.split()[1] for line in body.splitlines() if line.startswith("- ")] == [
            sha for sha, _ in commits
        ]
        assert "384 of 406 commits" in capsys.readouterr().err


@pytest.mark.parametrize("transient", [429, 503, None], ids=["rate-limit", "server-error", "network"])
def test_transient_retry_keeps_accounting_and_resends_only_failed_part(fake_api, commits, transient):
    answer = fake_notes(commits)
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
    assert generate(commits).count("**Full Changelog**:") == 2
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


@pytest.mark.parametrize("bad_body", [chat(""), chat("{"), chat("[]"), {"choices": []}, b"{"],
                         ids=["empty", "invalid-json", "invalid-schema", "missing-choice", "invalid-envelope"])
def test_part_response_retries_once_with_same_request(fake_api, commits, bad_body):
    good = fake_notes(commits[:33])
    first = True

    def flaky(request):
        nonlocal first
        if first:
            first = False
            return 200, bad_body
        return good(request)

    calls = fake_api(flaky)
    assert generate(commits[:33]).count("**Full Changelog**:") == 2
    assert len(calls) == 4
    assert calls[0].data == calls[1].data != calls[2].data


def test_oversized_part_reasks_for_less_without_changing_commits_or_byte_limit(fake_api, commits):
    rejected = json.dumps({"summary": "x" * 3284})  # rc12: 3,299 answer characters, valid JSON.
    accepted = "y" * 2998  # Exactly 3,000 serialized bytes with the two quotes.
    replies = iter([rejected, json.dumps({"summary": accepted}), json.dumps({"summary": "Next part"}), "EN\n---\n中文"])
    calls = fake_api(lambda _: (200, chat(next(replies))))
    assert generate(commits[:33]).count("**Full Changelog**") == 2
    prompts = [json.loads(call.data)["messages"][-1]["content"] for call in calls]
    first, retry, following = [prompt.split("\nCommit data:\n") for prompt in prompts[:-1]]
    assert first[1] == retry[1] and first[0] == following[0]
    assert "250 words" in first[0] and "Shorten to 150 words" in retry[0] and "250 words" not in retry[0]
    assert all("3,000 UTF-8 bytes" in header for header in (first[0], retry[0]))
    assert [item["sha"] for part in (retry, following) for item in json.loads(part[1])] == [sha for sha, _ in commits[:33]]
    assert "x" * 100 not in "".join(prompts)
    assert json.loads(prompts[-1].split("\nSummaries:\n")[1]) == [accepted, "Next part"]


def test_rehearsal_two_bad_answers_expose_only_closed_part_facts(
    tmp_path, monkeypatch, fake_api, rehearsal_repo, capsys,
):
    rehearsal_args(monkeypatch, rehearsal_repo, "v3.2.11..v3.2.12")
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    subject = "SUBJECT_SENTINEL\n::error::不要打印"
    hostile = "RESPONSE_SENTINEL\n::error::不要打印"
    commits = [(f"{i:040x}", subject) for i in range(1, 407)]
    monkeypatch.setattr(notes, "rehearsal_commits", lambda *args: commits)
    good = fake_notes(commits)
    attempts = 0
    malformed = chat(hostile)
    malformed["usage"] = {"prompt_tokens": 1825, "completion_tokens": 5}
    bad_schema = chat(json.dumps({"summary": hostile}))
    bad_schema["choices"][0]["finish_reason"] = hostile
    bad_schema["usage"] = {"prompt_tokens": hostile, "completion_tokens": True}

    def answer(request):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return good(request)
        return 200, malformed if attempts == 2 else bad_schema

    calls = fake_api(answer)
    assert notes.main() == 1
    out, err = capsys.readouterr()
    assert not out
    assert len(calls) == 3
    assert calls[1].data == calls[2].data != calls[0].data
    records = json.loads(calls[1].data)["messages"][-1]["content"].split("\nCommit data:\n", 1)[1]
    facts = (
        f"Part 2 (commits=32, bytes={len(records.encode('utf-8'))}): "
        "attempt_1=[outcome=malformed_json, http_status=200, finish_reason=stop, "
        f"prompt_tokens=1825, completion_tokens=5, answer_chars={len(hostile)}, json_parsed=false]; "
        "attempt_2=[outcome=incomplete_completion, http_status=200, finish_reason=other, "
        f"prompt_tokens=unknown, completion_tokens=unknown, "
        f"answer_chars={len(bad_schema['choices'][0]['message']['content'])}, json_parsed=true]; "
        "accounted for 32 of 406 commits"
    )
    assert err == f"::error::Release notes rehearsal failed: {facts}\n"
    assert (tmp_path / "summary.md").read_text() == f"Release notes rehearsal failed: {facts}\n"
    assert not (tmp_path / "runner-temp/rehearsal-notes.txt").exists()
    assert not (tmp_path / "release.md").exists()


def test_length_finish_fails_closed_even_with_valid_part_json(fake_api, commits):
    good = fake_notes(commits[:33])

    def answer(request):
        status, body = good(request)
        if len(calls) == 2:
            body["choices"][0]["finish_reason"] = "length"
            body["usage"] = {"prompt_tokens": 413, "completion_tokens": 4096}
        return status, body

    calls = fake_api(answer)
    with pytest.raises(notes.NotesError, match=(
        r"outcome=truncated, http_status=200, finish_reason=length, prompt_tokens=413, "
        r"completion_tokens=4096, answer_chars=\d+, json_parsed=true\]; accounted for 32 of 33 commits"
    )):
        generate(commits[:33])
    assert len(calls) == 2


def test_parts_work_with_relays_that_reject_explicit_completion_limits(fake_api, commits):
    good = fake_notes(commits[:33])

    def answer(request):
        if "max_completion_tokens" in json.loads(request.data):
            return 400, {"error": "unsupported parameter"}
        return good(request)

    calls = fake_api(answer)
    assert generate(commits[:33]).count("**Full Changelog**:") == 2
    assert len(calls) == 3


def test_nonshrinking_merge_fails_before_another_paid_request():
    class Provider:
        def complete(self, _prompt):
            pytest.fail("A non-shrinking round must not make a request")

    with pytest.raises(notes.NotesError, match="cannot reduce"):
        notes.merge(Provider(), ["\x01" * 2500] * 2, "avibe-bot/avibe", "v3.2.12..v3.2.13", "")


def test_planning_covers_1400_commits_in_order():
    commits = [(f"{i:040x}", f"Change number {i}") for i in range(1400)]
    parts = notes.plan_parts(commits, {}, len(commits))
    assert len(parts) == 44
    assert [json.loads(record)["sha"] for part in parts for record in part] == [sha for sha, _ in commits]


def test_planning_handles_700_commits_and_refuses_oversized_ranges_before_spending(fake_api):
    commits = [(f"{i:040x}", f"Change number {i}") for i in range(3000)]
    calls = fake_api(fake_notes(commits[:700]))
    generate(commits[:700])
    assert len(calls) == 23
    with pytest.raises(notes.NotesError, match="exceeds the 96-attempt budget before generation"):
        generate(commits)
    assert len(calls) == 23


def test_retries_consume_total_attempt_budget(fake_api, monkeypatch, commits):
    monkeypatch.setattr(notes, "MAX_API_ATTEMPTS", 2)
    calls = fake_api(lambda _: (503, {}))
    with pytest.raises(notes.NotesError, match="request_budget_exhausted"):
        generate(commits[:1])
    assert len(calls) == 2


@pytest.mark.parametrize("budget", ["attempts", "deadline"])
def test_part_response_retry_cannot_exceed_global_budget(fake_api, monkeypatch, commits, budget):
    clock = [0]
    if budget == "attempts":
        # Two minimum calls (part + merge) fit; the 503 consumes the spare attempt.
        monkeypatch.setattr(notes, "MAX_API_ATTEMPTS", 2)
    else:
        monkeypatch.setattr(notes, "monotonic", lambda: clock[0])

    def answer(_):
        if budget == "attempts" and len(calls) == 1:
            return 503, {}
        clock[0] = 2160  # The unchanged soft deadline has just expired.
        return 200, chat("")

    calls = fake_api(answer)
    with pytest.raises(notes.NotesError, match=r"outcome=empty_answer.*attempt_2=\[outcome=request_budget_exhausted"):
        generate(commits[:1])
    assert len(calls) == (2 if budget == "attempts" else 1)


@pytest.mark.parametrize(("response", "facts", "attempts"), [
    ((401, {"error": "fixture-key"}), "outcome=http_error, http_status=401", 1),
    ((200, chat("")), "outcome=empty_answer, http_status=200", 2),
    ((200, chat("not JSON")), "outcome=malformed_json, http_status=200", 2),
    ((200, chat("fixture-key")), "outcome=unsafe_output, http_status=200", 1),
    ((200, chat(json.dumps({"summary": "\\\"" * 800}))), "outcome=oversized_summary", 2),
])
def test_bad_provider_answer_is_safe_and_stops_stable(fake_api, commits, response, facts, attempts):
    calls = fake_api(lambda _: response)
    with pytest.raises(notes.NotesError, match="0 of 406 commits") as error:
        generate(commits)
    assert facts in str(error.value)
    assert "fixture-key" not in str(error.value)
    assert len(calls) == attempts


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


@pytest.mark.parametrize("response", [(503, {}), (200, chat("not JSON"))], ids=["transport", "malformed-part"])
def test_failed_partial_rc_falls_back_to_all_commits(fake_api, commits, response):
    fake_api(lambda _: response)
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
