"""Unit checks for the release policy; native launch is hosted-only."""
from pathlib import Path

import pytest

from scripts import smoke_published_intel_desktop as smoke


@pytest.mark.parametrize("tag", ["3.2.12", "v03.2.12", "gh-v3.2.12rc8", "v3.2.12\n", "v3.2.12/../x"])
def test_dispatch_rejects_non_stable_tags(tag):
    with pytest.raises(ValueError):
        smoke.approved_mode(tag, "workflow_dispatch")


def test_legacy_pin_is_one_label_rehearsal_not_a_dispatch_option():
    assert smoke.approved_mode("v3.2.11", "pull_request") == "pinned_pre_signed_era"
    assert smoke.approved_mode("v3.2.11", "workflow_dispatch") == "signed"
    assert smoke.approved_mode("v3.2.12", "workflow_dispatch") == "signed"
    with pytest.raises(ValueError):
        smoke.approved_mode("v3.2.12", "pull_request")


def test_missing_signature_fails_before_dmg_download(monkeypatch, tmp_path):
    monkeypatch.setitem(smoke.run.__globals__, "platform", type("Mac", (), {
        "system": lambda: "Darwin", "machine": lambda: "x86_64",
    }))
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("RUNNER_ENVIRONMENT", "github-hosted")
    monkeypatch.setenv("GITHUB_REPOSITORY", smoke.REPO)
    monkeypatch.setenv("GITHUB_EVENT_NAME", "workflow_dispatch")
    monkeypatch.setenv("RELEASE_TAG", "v3.2.11")
    monkeypatch.setattr(smoke, "require_idle_stage2", lambda _root: None)
    monkeypatch.setattr(smoke, "tag_commit", lambda _tag, _root: "1" * 40)
    downloaded = []

    def download(_url: str, dest: Path, _limit: int):
        downloaded.append(dest.name)
        if dest.name.endswith(".SHA256SUMS.sig"):
            raise smoke.MissingAsset
        dest.write_bytes(b"unauthenticated sums")

    monkeypatch.setattr(smoke, "download", download)
    evidence = smoke.Evidence()
    with pytest.raises(smoke.MissingAsset):
        smoke.run(evidence, tmp_path)
    assert evidence.data["mode"] == "signed"
    assert evidence.data["verdicts"]["signed_checksums"] == "missing_asset"
    assert evidence.data["verdicts"]["launch"] == "not_run"
    assert downloaded == [
        "Avibe_3.2.11_x86_64-apple-darwin.SHA256SUMS",
        "Avibe_3.2.11_x86_64-apple-darwin.SHA256SUMS.sig",
    ]


def test_altered_signature_fails_closed(monkeypatch, tmp_path):
    monkeypatch.setattr(smoke, "tag_commit", lambda _tag, _root: "1" * 40)
    prefix = "Avibe_3.2.12-rc.8_aarch64-apple-darwin.SHA256SUMS"
    (tmp_path / prefix).write_bytes(b"synthetic sums")
    (tmp_path / (prefix + ".sig")).write_bytes(b"!!!")
    with pytest.raises(ValueError):
        smoke.signed_digest(smoke.PROOF_TAG, smoke.ARM, tmp_path, tamper=True)
