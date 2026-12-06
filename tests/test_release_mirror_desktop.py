"""Signed first-publication admission at the release mirror's read/write boundary."""
import hashlib
import json

import pytest

from scripts import release_mirror as mirror
from tests.test_desktop_updater import signer as signer
from tests.test_release_mirror import github_release, mirror_cycle as mirror_cycle


MAC = "aarch64-apple-darwin"
INTEL = "x86_64-apple-darwin"
WIN = "x86_64-pc-windows-msvc"
RC = "gh-v3.2.12rc4"
STABLE = "v3.2.12"
SHA = "0" * 40


def signed_files(tag, version, target, sign, *, source_fields=None, comment_name=None):
    prefix = f"Avibe_{version}_{target}"
    installer = prefix + (".exe" if target == WIN else ".dmg")
    payload = installer if target == WIN else prefix + ".app.tar.gz"
    update = f"desktop-update-{target}.json"
    source = {"tag": tag, "source_sha": SHA, "version": version, "target": target} | (source_fields or {})
    files = {installer: b"installer", payload: b"payload", prefix + ".runtime-manifest.json": b"{}",
             prefix + ".SIGNATURE": b"policy", prefix + ".SOURCE.json": json.dumps(source).encode(),
             update: b"manifest bytes", update + ".sig": b"manifest signature bytes"}
    sums = prefix + ".SHA256SUMS"
    files[sums] = "".join(f"{hashlib.sha256(files[n]).hexdigest()}  {n}\n" for n in sorted(files)).encode()
    files[sums + ".sig"] = sign(files[sums], comment_name or sums).encode()
    return files


@pytest.fixture
def cycle(mirror_cycle, signer, monkeypatch, tmp_path):
    run, items, writes, blobs, _ = mirror_cycle
    public, sign = signer
    pin = tmp_path / "synthetic-public-key.txt"
    pin.write_text(public + "\n")
    monkeypatch.setattr(mirror, "DESKTOP_PUBLIC_KEY", pin)
    downloads = []
    contents = {}

    def fetch(req, dest, **kwargs):
        downloads.append(req.full_url)
        dest.write_bytes(contents[req.full_url])

    monkeypatch.setattr(mirror, "download_to_path", fetch)

    def publish(tag, files):
        item = github_release(tag, published_at="2026-12-06", prerelease=tag.startswith("gh-"), assets=files)
        for raw in item["assets"]:
            data = files[raw["name"]]
            raw.update(size=len(data), digest="sha256:" + hashlib.sha256(data).hexdigest())
            contents[raw["browser_download_url"]] = data
        items[:] = [item]
        return run()

    return publish, sign, writes, blobs, downloads


def test_squatted_name_is_never_pinned_and_genuine_stage_two_later_completes_discovery(cycle):
    publish, sign, writes, blobs, downloads = cycle
    sets = [signed_files(STABLE, "3.2.12", target, sign) for target in (MAC, INTEL, WIN)]
    dmg = f"Avibe_3.2.12_{MAC}.dmg"
    core = {"avibe_os-3.2.12-py3-none-any.whl": b"core"}
    key = f"releases/{STABLE}/{dmg}"
    assert publish(STABLE, core | {dmg: b"intruder"}) == 1
    assert blobs[f"releases/{STABLE}/avibe_os-3.2.12-py3-none-any.whl"] == b"core"
    assert key not in blobs and all(not url.endswith(dmg) for url in downloads)
    assert json.loads(blobs[mirror.INDEX_KEY])["releases"] == []
    files = core | sets[0] | sets[1] | sets[2]
    # The proof arrived but this one file still does not match it. Other
    # targets and matching names are independent, even within this release.
    assert publish(STABLE, files | {dmg: b"intruder"}) == 1
    assert json.loads(blobs[mirror.INDEX_KEY])["releases"] == []
    assert key not in blobs and f"releases/{STABLE}/Avibe_3.2.12_{WIN}.exe" in blobs
    assert not any(n.startswith("latest/") for n in writes)
    assert publish(STABLE, files) == 0 and blobs[key] == sets[0][dmg]
    assert {n for n in writes if n.startswith("latest/")} == {
        f"latest/Avibe_{MAC}.dmg", f"latest/Avibe_{INTEL}.dmg", f"latest/Avibe_{WIN}.exe"}
    indexed, = json.loads(blobs[mirror.INDEX_KEY])["releases"]
    assert {a["name"] for a in indexed["assets"]} == set(files)
    # On subsequent runs pins suffice, but cannot hide an immutable mismatch.
    downloads.clear()
    assert publish(STABLE, files | {dmg: b"changed"}) == 1 and writes == [] and downloads == []
    assert blobs[key] == sets[0][dmg]


@pytest.mark.parametrize("fault", ["missing-sig", "bad-sig", "trusted-filename", "source-tag", "source-version",
                                   "source-target", "source-commit", "unsigned-source", "replay-old-set"])
def test_unverified_or_replayed_target_is_not_discoverable_but_core_and_other_target_continue(cycle, capsys, fault):
    publish, sign, _, blobs, _ = cycle
    version = "3.2.12-rc.4"
    changes = {"source-tag": {"tag": STABLE}, "source-version": {"version": "3.2.11"},
               "source-target": {"target": WIN}, "source-commit": {"source_sha": "1" * 40}}
    files = signed_files(RC, version, MAC, sign, source_fields=changes.get(fault),
                         comment_name="other.SHA256SUMS" if fault == "trusted-filename" else None)
    sig = f"Avibe_{version}_{MAC}.SHA256SUMS.sig"
    if fault == "missing-sig":
        del files[sig]
    elif fault == "bad-sig":
        files[sig] = b"bogus"
    elif fault == "unsigned-source":
        files[f"Avibe_{version}_{MAC}.SOURCE.json"] += b" "
    elif fault == "replay-old-set":
        # Real old signed set, renamed for the new release. The two update
        # manifest names are identical across releases; neither may slip in.
        old = signed_files("gh-v3.2.12rc3", "3.2.12-rc.3", MAC, sign)
        files = {n.replace("-rc.3", "-rc.4"): b for n, b in old.items()}
    good = signed_files(RC, version, WIN, sign) | {"avibe_os-3.2.12rc4.whl": b"core"}
    assert publish(RC, files | good) == 0
    assert {k for k in blobs if k.startswith("releases/")} == {f"releases/{RC}/{n}" for n in good}
    indexed, = json.loads(blobs[mirror.INDEX_KEY])["releases"]
    assert {a["name"] for a in indexed["assets"]} == set(good)
    assert f"{RC}/{MAC}" in capsys.readouterr().err


def test_preexisting_unindexed_desktop_pin_survives_without_evidence_and_still_rejects_replacement(mirror_cycle, cycle):
    _, _, _, blobs, digests = mirror_cycle
    publish, _, writes, _, _ = cycle
    name = f"Avibe_3.2.12_{MAC}.dmg"
    key = f"releases/{STABLE}/{name}"
    blobs[key] = b"verified before rollout"
    digests[key] = hashlib.sha256(blobs[key]).hexdigest()
    other = f"Avibe_3.2.12_{INTEL}.dmg"
    assert publish(STABLE, {name: blobs[key], other: b"unsigned"}) == 1
    assert key not in writes and f"releases/{STABLE}/{other}" not in blobs
    assert publish(STABLE, {name: b"replacement", other: b"unsigned"}) == 1 and writes == []
    assert blobs[key] == b"verified before rollout"


@pytest.mark.parametrize("tag", ["gh-v3.2.12rc3", "v3.2.11", RC, STABLE, "gh-v3.2.13rc1"])
def test_unsigned_new_desktop_names_are_never_admitted(cycle, tag):
    publish, _, _, blobs, _ = cycle
    assert publish(tag, {"manual.dmg": b"unsigned", "desktop-update-unknown.json": b"{}"}) == int(tag == STABLE)
    assert f"releases/{tag}/manual.dmg" not in blobs
    assert f"releases/{tag}/desktop-update-unknown.json" not in blobs


def test_legacy_desktop_serves_only_existing_object_index_or_retirement_pins(mirror_cycle, cycle, capsys):
    _, _, _, blobs, digests = mirror_cycle
    publish, _, _, _, _ = cycle
    tag = "v3.2.11"
    prefix = f"releases/{tag}/"
    legitimate = [f"Avibe_3.2.11_{MAC}.dmg", f"Avibe_3.2.11_{INTEL}.dmg", f"Avibe_3.2.11_{WIN}.exe"]
    sha = hashlib.sha256(b"legitimate").hexdigest()
    blobs[prefix + legitimate[0]] = b"legitimate"
    digests[prefix + legitimate[0]] = sha
    blobs[mirror.INDEX_KEY] = json.dumps({"releases": [{"tag": tag, "assets": [{"name": legitimate[1], "sha256": sha}]}]}).encode()
    blobs[mirror.RETIRED_KEY] = json.dumps({prefix + legitimate[2]: sha}).encode()
    extra = f"Avibe_3.2.11_{MAC}-fixed.dmg"
    assert publish(tag, dict.fromkeys(legitimate, b"legitimate") | {extra: b"intruder"}) == 0
    assert all(blobs[prefix + name] == b"legitimate" for name in legitimate)
    assert prefix + extra not in blobs
    assert f"{tag}/{extra}: no legacy mirror pin" in capsys.readouterr().err
