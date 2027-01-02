"""The signed release list: what the signer accepts, and what a later run may write over.

An installed Avibe takes its wheel from this list alone, so a wrong answer here
reaches every computer that updates itself.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

from scripts import program_layer, release_list
from tests.test_program_layer_loader import Key
from vibe import release_dependencies

ROOT = Path(__file__).resolve().parents[1]


def release(tag, digest="a", *, uploader=release_list.UPLOADER, prerelease=True, draft=False, body="", extra=()):
    version = tag.removeprefix("gh-v").removeprefix("v")
    names = [f"avibe_os-{version}-py3-none-any.whl", *extra]
    return {
        "tag_name": tag, "prerelease": prerelease, "draft": draft, "published_at": f"2027-01-{len(version):02}T00:00:00Z", "body": body,
        "assets": [
            {"name": name, "size": 3, "digest": "sha256:" + digest * 64, "uploader": {"login": uploader},
             "browser_download_url": f"https://github.com/avibe-bot/avibe/releases/download/{tag}/{name}"} for name in names
        ],
    }


def entries(*releases):
    return release_list.listed(releases, {item["tag_name"]: "c" * 40 for item in releases})


def made(found, last=None, **changes):
    options = {"digest": lambda tag, _name: next(e for e in found if e["tag"] == tag)["assets"][0]["sha256"], "ours": lambda _sha: True, "now": lambda: 1000}
    return release_list.next_list(found, last or release_list.last_signed(None), **{**options, **changes})


@pytest.fixture
def keys(monkeypatch):
    root, layer = Key("root"), Key("layer")
    monkeypatch.setattr(release_dependencies, "ROOTS", {"root": root.public.hex()})

    def signed(payload, *, key=layer):
        statement = json.loads(root.seal("keys", {"version": 1, "keys": [layer.entry()]}))
        return json.dumps({**json.loads(key.seal("releases", payload)), "keys": statement}).encode()

    return signed


def test_the_list_holds_the_core_wheels_of_published_releases_and_their_silence():
    silent = release("gh-v3.3.1rc8", body="<!-- avibe:update-notification=none -->", extra=("Avibe.dmg",))
    found = entries(silent, release("gh-v3.3.1rc7"), release("gh-v3.3.1rc9", draft=True), release("model-hub-engine-v1.0.0-1"))
    assert [(e["tag"], [a["name"] for a in e["assets"]], e.get("update_notification")) for e in found] == [
        ("gh-v3.3.1rc8", ["avibe_os-3.3.1rc8-py3-none-any.whl"], "none"), ("gh-v3.3.1rc7", ["avibe_os-3.3.1rc7-py3-none-any.whl"], None),
    ]


def test_a_wheel_that_a_person_attached_stops_the_signer():
    with pytest.raises(release_list.ListError, match="not attached by our release workflow"):
        entries(release("gh-v3.3.1rc7", uploader="somebody"))


def test_only_new_wheels_are_downloaded_and_each_must_be_the_one_github_published():
    found, asked = entries(release("gh-v3.3.1rc7"), release("gh-v3.3.1rc8", "b")), []
    first = made(found[1:])
    second = made(found, first, digest=lambda tag, _name: asked.append(tag) or "b" * 64)
    assert asked == ["gh-v3.3.1rc8"] and len(second["releases"]) == 2
    assert (second["after"], second["sequence"]) == (first["sequence"], first["sequence"] + 1)  # Within one second, too.
    with pytest.raises(release_list.ListError, match="not the one GitHub published"):
        made(found, first, digest=lambda *_: "f" * 64)


@pytest.mark.parametrize("change", [{"digest": "b"}, {"commit": "d" * 40}])
def test_a_signed_release_never_changes(change):
    first = made(entries(release("gh-v3.3.1rc7")))
    found = entries(release("gh-v3.3.1rc7", change.get("digest", "a")))
    found[0]["commit"] = change.get("commit", found[0]["commit"])
    with pytest.raises(release_list.ListError, match="changed since it was signed"):
        made(found, first)


def test_a_release_that_is_not_on_master_is_left_out(capsys):
    found = entries(release("gh-v3.3.1rc7"), release("v3.1.3", prerelease=False))
    found[1]["commit"] = "d" * 40
    assert [e["tag"] for e in made(found, ours=lambda sha: sha == "c" * 40)["releases"]] == ["gh-v3.3.1rc7"]
    assert "v3.1.3 is left out" in capsys.readouterr().out


def test_a_wheel_the_mirror_does_not_have_yet_waits_for_the_next_list(capsys):
    found = entries(release("gh-v3.3.1rc7"), release("gh-v3.3.1rc8"))
    early = made(found, digest=lambda tag, _name: None if tag == "gh-v3.3.1rc8" else "a" * 64)
    assert [e["tag"] for e in early["releases"]] == ["gh-v3.3.1rc7"] and "gh-v3.3.1rc8 is left out" in capsys.readouterr().out
    assert [e["tag"] for e in made(found, early)["releases"]] == ["gh-v3.3.1rc8", "gh-v3.3.1rc7"]


def test_lifting_a_silence_makes_another_list():
    quiet = made(entries(release("v3.3.1", body="<!-- avibe:update-notification=none -->")))
    loud = made(entries(release("v3.3.1")), quiet)
    assert quiet["releases"] != loud["releases"] and "update_notification" not in loud["releases"][0]


def test_taking_back_removes_one_listed_release_for_good():
    found = entries(release("gh-v3.3.1rc7"), release("gh-v3.3.1rc8"))
    first = made(found)
    back = made(found, first, withdraw="gh-v3.3.1rc8")
    assert ([e["tag"] for e in back["releases"]], back["by"]) == (["gh-v3.3.1rc7"], "person")
    later = made(found, back)
    assert ([e["tag"] for e in later["releases"]], later["withdrawn"]) == (["gh-v3.3.1rc7"], ["gh-v3.3.1rc8"])
    for name in ("gh-v3.3.1rc9", "gh-v3.3.1rc8"):  # Not listed, or not any more: nothing can be added or pointed at.
        with pytest.raises(release_list.ListError, match="nothing to take back"):
            made(found, back, withdraw=name)


def test_after_a_key_was_thrown_out_every_wheel_is_looked_at_again(keys, capsys):
    found = entries(release("gh-v3.3.1rc7"), release("gh-v3.3.1rc8"))
    stale = keys({**made(found, made(found), withdraw="gh-v3.3.1rc8"), "sequence": 10**12}, key=Key("layer"))
    last, asked = release_list.last_signed(stale), []
    assert last == {"sequence": 0, "releases": [], "withdrawn": ["gh-v3.3.1rc8"]}
    made(found, last, digest=lambda tag, _name: asked.append(tag) or "a" * 64)
    assert asked == ["gh-v3.3.1rc7"]


class Bucket:
    def __init__(self, stored=None):
        self.stored = stored

    def read(self, _name):
        return None if self.stored is None else (self.stored, "etag")

    def write(self, _name, body, *, etag, cache):
        assert etag == (None if self.stored is None else "etag")
        self.stored = body


def test_a_list_made_before_a_withdrawal_is_never_written_over_it(keys):
    found = entries(release("gh-v3.3.1rc7"), release("gh-v3.3.1rc8"))
    first = made(found[:1])
    late, full = made(found, first, now=lambda: 3000), made(found, first, now=lambda: 2000)
    back = made(found, full, withdraw="gh-v3.3.1rc8", now=lambda: 2500)
    bucket = Bucket()
    for payload in (first, full, back):
        envelope = keys(payload)
        release_list.publish(envelope, mirror=bucket, public=lambda: bucket.stored)
        assert bucket.stored == envelope
    with pytest.raises(program_layer.LayerError):
        release_list.publish(keys(late), mirror=bucket, public=lambda: bucket.stored)
    with pytest.raises(program_layer.LayerError, match="already published"):
        release_list.publish(keys(full), mirror=bucket, public=lambda: bucket.stored)
    with pytest.raises(ValueError, match="does not match"):
        release_list.publish(keys(late, key=Key("layer")), mirror=bucket, public=lambda: bucket.stored)
    assert release_dependencies.signed_releases(bucket.stored)["withdrawn"] == ["gh-v3.3.1rc8"]


def test_the_key_and_the_mirror_are_never_in_one_job():
    workflow = yaml.safe_load((ROOT / ".github/workflows/release-mirror.yml").read_text(encoding="utf-8"))
    jobs = workflow["jobs"]
    assert {name: job["environment"] for name, job in jobs.items()} == {
        "mirror": "release-mirror", "sign-list": "program-layer-signer", "publish-list": "release-mirror",
    }
    for name, job in jobs.items():
        text = json.dumps(job)
        assert ("SIGNING_BUNDLE" in text, "R2_SECRET" in text) == ((True, False) if name == "sign-list" else (False, True))
    assert "refs/heads/master" in jobs["sign-list"]["if"] and "pull_request" not in workflow[True]
