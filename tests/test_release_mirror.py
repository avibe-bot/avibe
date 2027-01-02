from __future__ import annotations

import hashlib
import json
import re
import threading
import time
from dataclasses import replace

import pytest

from scripts import release_mirror as mirror
from tests.test_desktop_release import ROOT, workflow


REPOSITORY = "avibe-bot/avibe"


def github_release(
    tag, *, published_at, prerelease=False, draft=False, assets=("a.tgz",), repository=REPOSITORY, body=None
):
    return {
        "tag_name": tag,
        "draft": draft,
        "prerelease": prerelease,
        "published_at": published_at,
        "body": body,
        "assets": [
            {
                "name": name,
                "size": len(name),
                "digest": f"sha256:{hashlib.sha256(name.encode()).hexdigest()}",
                "content_type": "application/x-gtar",
                "browser_download_url": (
                    f"https://github.com/{repository}/releases/download/{tag}/{name.replace('+', '%2B')}"
                ),
            }
            for name in assets
        ],
    }


def releases(*items, repository=REPOSITORY):
    return mirror.parse_releases(repository, items, {item["tag_name"]: "0" * 40 for item in items})


def test_selection_keeps_every_full_release_and_only_the_newest_prereleases():
    parsed = releases(
        github_release("v1.0.0", published_at="2026-01-01T00:00:00Z"),
        github_release("gh-v1.0.1rc1", published_at="2026-01-02T00:00:00Z", prerelease=True),
        github_release("model-hub-engine-v1.0.0-1", published_at="2026-01-03T00:00:00Z"),
        github_release("gh-v1.0.1rc2", published_at="2026-01-04T00:00:00Z", prerelease=True),
        github_release("gh-v1.0.1rc3", published_at="2026-01-05T00:00:00Z", prerelease=True),
        github_release("gh-v1.0.1rc4", published_at="2026-01-06T00:00:00Z", prerelease=True, draft=True),
    )

    assert [release.tag for release in mirror.select(parsed, keep_prereleases=2)] == [
        "gh-v1.0.1rc3", "gh-v1.0.1rc2", "model-hub-engine-v1.0.0-1", "v1.0.0",
    ]


def updater_assets(version):
    """The signed desktop updater set every gated stable must carry, as the release pipeline names it."""
    from scripts import desktop_release, desktop_updater

    return tuple(sorted(set().union(*(desktop_updater.names(version, target) for target in desktop_release.TARGETS))))


V326_UPDATER_ASSETS = updater_assets("3.2.6")
GATED_STABLES = ("3.2.6", "3.2.7", "3.3.0", "4.0.0")


def test_the_gate_requires_exactly_the_pipelines_signed_set():
    assert set(V326_UPDATER_ASSETS) == {
        name
        for target, suffix in (
            ("aarch64-apple-darwin", ".app.tar.gz"),
            ("x86_64-apple-darwin", ".app.tar.gz"),
            ("x86_64-pc-windows-msvc", ".exe"),
        )
        for name in (f"desktop-update-{target}.json", f"desktop-update-{target}.json.sig", f"Avibe_3.2.6_{target}{suffix}")
    }


@pytest.mark.parametrize("version", GATED_STABLES)
def test_a_stable_index_waits_for_each_target_manifest_signature_and_payload(version):
    required = updater_assets(version)
    for missing in required:
        assets = (f"avibe_os-{version}-py3-none-any.whl", *(name for name in required if name != missing))
        (release,) = releases(github_release(f"v{version}", published_at="2026-11-16T00:00:00Z", assets=assets))
        objects = {release.key(asset): asset.size for asset in release.assets}

        result = mirror.plan(REPOSITORY, [release], objects, None)

        assert json.loads(result.index)["releases"] == [], missing
        # Hiding discovery never removes or skips even the already-mirrored core
        # objects; unindexed bytes still go through the normal verification path.
        assert {key for key, _ in result.uploads} == set(objects)
        assert result.deletions == ()
        assert result.changed == ()


@pytest.mark.parametrize("version", GATED_STABLES)
def test_a_stable_index_appears_with_the_unchanged_complete_signed_set(version):
    assets = (f"avibe_os-{version}-py3-none-any.whl", *updater_assets(version))
    (release,) = releases(github_release(f"v{version}", published_at="2026-11-16T00:00:00Z", assets=assets))
    result = mirror.plan(REPOSITORY, [release], {}, None)

    (indexed,) = json.loads(result.index)["releases"]
    assert indexed["tag"] == f"v{version}"
    assert indexed["commit"] == release.commit
    assert indexed["prerelease"] is False
    assert {asset["name"] for asset in indexed["assets"]} == set(assets)
    assert {asset.name for _, asset in result.uploads} == set(assets)
    assert result.deletions == ()


def test_another_versions_signed_set_does_not_open_the_gate():
    assets = ("avibe_os-3.2.7-py3-none-any.whl", *updater_assets("3.2.6"))
    (release,) = releases(github_release("v3.2.7", published_at="2026-11-16T00:00:00Z", assets=assets))

    assert json.loads(mirror.render_index(REPOSITORY, [release]))["releases"] == []


@pytest.mark.parametrize(
    "repository, tag, prerelease",
    [
        # Stables before the full signed set are already listed and stay listed.
        (REPOSITORY, "v3.2.5", False),
        (REPOSITORY, "v3.1.3", False),
        (REPOSITORY, "v2.3.5", False),
        (REPOSITORY, "v1.0.0", False),
        # Pre-releases ship two targets and are never gated.
        (REPOSITORY, "gh-v3.2.7rc6", True),
        (REPOSITORY, "gh-v3.2.6rc16", True),
        # Another repository's release has no desktop set.
        ("avibe-bot/askill", "v3.2.7", False),
        ("avibe-bot/askill", "v3.2.6", False),
    ],
)
def test_the_stable_gate_leaves_older_stables_prereleases_and_other_repositories_unchanged(repository, tag, prerelease):
    parsed = releases(
        github_release(tag, published_at="2026-11-14T00:00:00Z", prerelease=prerelease, repository=repository),
        repository=repository,
    )

    (indexed,) = json.loads(mirror.render_index(repository, parsed))["releases"]
    assert indexed["tag"] == tag
    assert indexed["prerelease"] is prerelease
    assert [asset["name"] for asset in indexed["assets"]] == ["a.tgz"]


@pytest.mark.parametrize("version", GATED_STABLES)
def test_a_pending_stable_preserves_existing_entries_objects_and_installer_aliases(version):
    previous = "3.2.5" if version == "3.2.6" else "3.2.6"
    stable = github_release(
        f"v{previous}", published_at="2026-11-10T00:00:00Z",
        assets=(
            f"Avibe_{previous}_aarch64-apple-darwin.dmg",
            f"Avibe_{previous}_x86_64-apple-darwin.dmg",
            f"Avibe_{previous}_x86_64-pc-windows-msvc.exe",
            *(updater_assets(previous) if previous != "3.2.5" else ()),
        ),
    )
    rc = github_release("gh-v3.2.7rc6", published_at="2026-11-13T00:00:00Z", prerelease=True)
    baseline = mirror.plan(REPOSITORY, releases(stable, rc), {}, None)
    objects = {key: asset.size for key, asset in baseline.uploads}
    objects.update({key: asset.size for key, _, asset in baseline.aliases})
    latest = {key: asset.sha256 for key, _, asset in baseline.aliases}
    pending = github_release(
        f"v{version}", published_at="2026-11-16T00:00:00Z", assets=(f"avibe_os-{version}-py3-none-any.whl",),
    )

    result = mirror.plan(REPOSITORY, releases(stable, rc, pending), objects, baseline.index, latest)

    assert result.index == baseline.index
    assert [key for key, _ in result.uploads] == [f"releases/v{version}/avibe_os-{version}-py3-none-any.whl"]
    assert (result.aliases, result.deletions, result.changed) == ((), (), ())


@pytest.mark.parametrize("complete", [False, True])
@pytest.mark.parametrize("dry_run", [False, True])
@pytest.mark.parametrize("version", ["3.2.6", "3.2.7"])
def test_reconcile_mirrors_core_before_advertising_a_complete_desktop_stable(monkeypatch, complete, dry_run, version):
    tag = f"v{version}"
    assets = (f"avibe_os-{version}-py3-none-any.whl", *(updater_assets(version) if complete else ()))
    item = github_release(tag, published_at="2026-11-16T00:00:00Z", assets=assets)
    written_indexes = []

    class IndexBucket(RecordingBucket):
        def put(self, key, path, **metadata):
            super().put(key, path, **metadata)
            if key == mirror.INDEX_KEY:
                written_indexes.append(json.loads(path.read_bytes()))

    # If this legacy release originally shipped Desktop, its pins survive rollout.
    pins = {f"releases/{tag}/{a['name']}": a['digest'][7:] for a in item['assets'] if a['name'] != assets[0]}
    bucket = IndexBucket({mirror.RETIRED_KEY: 1}, json.dumps(pins).encode())
    monkeypatch.setattr(mirror, "github_releases", lambda repository: [item])
    monkeypatch.setattr(mirror, "tag_commits", lambda repository: {tag: "0" * 40})
    monkeypatch.setattr(mirror, "download", lambda asset, destination: destination.write_bytes(b""))

    assert mirror.reconcile(REPOSITORY, bucket, keep_prereleases=20, dry_run=dry_run) == 0
    if dry_run:
        assert bucket.writes == []
        assert written_indexes == []
    else:
        assert bucket.writes[-1] == mirror.INDEX_KEY
        assert sorted(bucket.writes[:-1]) == [f"releases/{tag}/{name}" for name in sorted(assets)]
        assert [release["tag"] for release in written_indexes[0]["releases"]] == ([tag] if complete else [])


# Installed desktop shells read this index. These models transcribe each
# shipped shell's stable selection; the PR records a run of the real Rust code.
def _semver_stable(tag):
    """desktop/runtime-host/src/update.rs Channel::Stable.version (v3.2.5:31-47, v3.2.6:32-47)."""
    match = re.fullmatch(r"v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)", tag)
    return tuple(int(part) for part in match.groups()) if match else None


def desktop_325_offer(index, current, target):
    """v3.2.5 find_update: Channel::latest (update.rs:63-69) picks the highest stable
    before checking assets; a pick without its signed set is an update error."""
    stable = [(v, r) for r in index["releases"] if not r["prerelease"] and (v := _semver_stable(r["tag"]))]
    if not stable:
        return None
    version, release = max(stable, key=lambda item: item[0])
    if version <= current:
        return None
    names = {asset["name"] for asset in release["assets"]}
    manifest = f"desktop-update-{target}.json"
    if manifest not in names or f"{manifest}.sig" not in names:
        return "error: signed updater metadata unavailable"
    return release["tag"]


def desktop_326_offer(index, current, target):
    """v3.2.6 find_update: Channel::latest_for_target (update.rs:82-100) keeps only
    releases whose target has its complete signed set."""
    candidates = []
    for release in index["releases"]:
        version = _semver_stable(release["tag"])
        if release["prerelease"] or version is None:
            continue
        names = {asset["name"] for asset in release["assets"]}
        if {f"desktop-update-{target}.json", f"desktop-update-{target}.json.sig"} | {
            name for name in updater_assets(release["tag"][1:]) if name.startswith(f"Avibe_") and target in name
        } <= names:
            candidates.append((version, release))
    if not candidates:
        return None
    version, release = max(candidates, key=lambda item: item[0])
    return release["tag"] if version > current else None


@pytest.mark.parametrize("target", ["aarch64-apple-darwin", "x86_64-apple-darwin", "x86_64-pc-windows-msvc"])
@pytest.mark.parametrize(
    "client, current",
    [(desktop_325_offer, (3, 2, 5)), (desktop_325_offer, (3, 2, 6)), (desktop_326_offer, (3, 2, 6))],
)
def test_installed_desktop_shells_see_nothing_new_until_the_stables_desktop_set_exists(client, current, target):
    v326 = github_release(
        "v3.2.6", published_at="2026-11-14T00:00:00Z", assets=("avibe_os-3.2.6-py3-none-any.whl", *V326_UPDATER_ASSETS)
    )
    rc = github_release("gh-v3.2.7rc6", published_at="2026-11-15T00:00:00Z", prerelease=True)
    core_only = github_release("v3.2.7", published_at="2026-11-16T00:00:00Z", assets=("avibe_os-3.2.7-py3-none-any.whl",))
    complete = github_release(
        "v3.2.7", published_at="2026-11-16T00:00:00Z", assets=("avibe_os-3.2.7-py3-none-any.whl", *updater_assets("3.2.7"))
    )
    before = client(json.loads(mirror.render_index(REPOSITORY, releases(v326, rc))), current, target)

    pending = client(json.loads(mirror.render_index(REPOSITORY, releases(v326, rc, core_only))), current, target)
    ready = client(json.loads(mirror.render_index(REPOSITORY, releases(v326, rc, complete))), current, target)

    assert pending == before
    assert ready == "v3.2.7"


def test_without_the_gate_desktop_325_would_report_an_update_error():
    # The failure the gate prevents: an ungated index lists the stable as soon as its core mirrors.
    v326 = github_release(
        "v3.2.6", published_at="2026-11-14T00:00:00Z", assets=("avibe_os-3.2.6-py3-none-any.whl", *V326_UPDATER_ASSETS)
    )
    core_only = github_release("v3.2.7", published_at="2026-11-16T00:00:00Z", assets=("avibe_os-3.2.7-py3-none-any.whl",))
    parsed = releases(v326, core_only)
    ungated = json.loads(mirror.render_index(REPOSITORY, parsed))
    ungated["releases"] = [
        {"tag": r.tag, "prerelease": r.prerelease, "assets": [{"name": a.name} for a in r.assets]} for r in parsed
    ]

    assert desktop_325_offer(ungated, (3, 2, 6), "aarch64-apple-darwin") == "error: signed updater metadata unavailable"


def test_the_index_marks_only_releases_whose_notes_ask_for_silence():
    parsed = releases(
        github_release(
            "v3.2.4", published_at="2026-11-01T00:00:00Z",
            body="<!-- avibe:update-notification=none -->\n<!-- vibe-remote:update-notification=none -->\n\nNotes",
        ),
        github_release(
            "v3.2.3", published_at="2026-10-27T00:00:00Z",
            body="<!-- avibe:update-notification=default -->\n\nNotes",
        ),
        github_release("v3.2.2", published_at="2026-10-21T00:00:00Z", body="Notes"),
        github_release("v3.2.1", published_at="2026-10-16T00:00:00Z"),
    )

    assert [release.silent for release in parsed] == [True, False, False, False]
    document = json.loads(mirror.render_index(REPOSITORY, parsed))
    assert [item.get("update_notification") for item in document["releases"]] == ["none", None, None, None]
    # Announced releases keep the bytes an index had before the field existed.
    assert "update_notification" not in mirror.render_index(REPOSITORY, parsed[1:]).decode()


def test_the_index_reads_silence_the_way_the_cli_update_checker_does():
    from core import update_checker

    assert mirror._UPDATE_NOTIFICATION_RE.pattern == update_checker.UPDATE_NOTIFICATION_POLICY_MARKER_RE.pattern
    assert mirror._UPDATE_NOTIFICATION_RE.flags == update_checker.UPDATE_NOTIFICATION_POLICY_MARKER_RE.flags
    for body in (
        None,
        "",
        "<!-- AVIBE:Update-Notification = NONE -->",
        "<!-- avibe:update-notification=default --><!-- avibe:update-notification=none -->",
        "`avibe:update-notification=none`",
    ):
        assert mirror.silent_release_notes(body) is (
            update_checker._parse_update_notification_policy(body) == update_checker.UPDATE_NOTIFICATION_POLICY_NONE
        ), body


def test_an_earlier_pinned_release_keeps_its_silence_from_the_previous_index():
    (silent,) = releases(
        github_release("v3.2.4", published_at="2026-11-01T00:00:00Z", body="<!-- avibe:update-notification=none -->")
    )
    (announced,) = releases(github_release("v3.2.5", published_at="2026-11-02T00:00:00Z"))

    kept = mirror.with_earlier_pins(REPOSITORY, [announced], mirror.render_index(REPOSITORY, [silent]))

    assert [(release.tag, release.silent) for release in kept] == [("v3.2.5", False), ("v3.2.4", True)]


def test_reconcile_plan_trusts_only_objects_the_prior_index_verified():
    (release,) = releases(
        github_release(
            "v1.0.0", published_at="2026-01-01T00:00:00Z",
            assets=("absent.tgz", "indexed.tgz", "replaced.tgz", "truncated.tgz", "unindexed.tgz"),
        ),
    )
    prior = mirror.render_index(
        REPOSITORY, [replace(release, assets=tuple(a for a in release.assets if a.name != "unindexed.tgz"))]
    )
    objects = {release.key(asset): asset.size for asset in release.assets if asset.name != "absent.tgz"}
    objects["releases/v1.0.0/truncated.tgz"] -= 1
    objects["releases/gh-v0.9.0rc1/old.tgz"] = 1
    objects[mirror.index_key(REPOSITORY)] = len(prior)
    objects["thirdparty/uv/uv.tar.gz"] = 1
    objects["askill/releases/v0.1.0/askill-linux-x64"] = 1
    current = replace(
        release,
        assets=tuple(
            replace(asset, sha256="f" * 64) if asset.name == "replaced.tgz" else asset
            for asset in release.assets
        ),
    )

    result = mirror.plan(REPOSITORY, [current], objects, prior)

    assert [key for key, _ in result.uploads] == [
        "releases/v1.0.0/absent.tgz",
        "releases/v1.0.0/truncated.tgz",
        "releases/v1.0.0/unindexed.tgz",
    ]
    original = hashlib.sha256(b"replaced.tgz").hexdigest()
    assert result.changed == (f"AssetDigestMismatch: v1.0.0/replaced.tgz {original} {'f' * 64}",)
    assert result.deletions == ("releases/gh-v0.9.0rc1/old.tgz",)


def test_sibling_repositories_reconcile_only_their_own_root():
    repository = "avibe-bot/askill"
    (release,) = releases(
        github_release("v0.1.15", published_at="2026-01-01T00:00:00Z", assets=("askill-linux-x64",),
                       repository=repository),
        repository=repository,
    )
    objects = {
        "askill/releases/v0.1.14/askill-linux-x64": 1,
        "avault/releases/v0.1.6/manifest.json": 1,
        "releases/v1.0.0/a.tgz": 1,
        "index/releases.json": 1,
    }

    result = mirror.plan(repository, [release], objects, None)

    assert [key for key, _ in result.uploads] == ["askill/releases/v0.1.15/askill-linux-x64"]
    assert result.deletions == ("askill/releases/v0.1.14/askill-linux-x64",)
    assert mirror.index_key(repository) == "askill/index/releases.json"


def test_a_failing_repository_does_not_stop_the_others_but_fails_the_run(monkeypatch, capsys):
    reconciled = []
    lock = threading.Lock()

    def reconcile(repository, bucket, *, keep_prereleases, dry_run, workers=mirror.DEFAULT_WORKERS):
        with lock:
            reconciled.append(repository)
        if repository == "avibe-bot/askill":
            raise mirror.MirrorError("gh api failed: HTTP 403")
        return 0

    monkeypatch.setattr(mirror, "reconcile", reconcile)

    assert mirror.main(["--bucket", "avibe", "--endpoint-url", "https://r2.invalid"]) == 1
    assert set(reconciled) == set(mirror.REPOSITORIES) and len(reconciled) == len(mirror.REPOSITORIES)
    assert "error: avibe-bot/askill: gh api failed: HTTP 403" in capsys.readouterr().err


def test_tmux_builds_mirrors_its_full_releases_but_not_its_rebuilt_preview(monkeypatch):
    repository = "tmux/tmux-builds"
    items = [
        github_release("v3.6b", published_at="2026-05-20T11:54:47Z", assets=("tmux-3.6b-linux-x86_64.tar.gz",),
                       repository=repository),
        github_release("preview", published_at="2026-09-29T11:17:16Z", prerelease=True,
                       assets=("LICENSES.tar.gz",), repository=repository),
    ]
    bucket = RecordingBucket({}, None)
    monkeypatch.setattr(mirror, "Bucket", lambda name, endpoint_url: bucket)
    monkeypatch.setattr(mirror, "github_releases", lambda repository: items)
    monkeypatch.setattr(mirror, "tag_commits", lambda repository: {"v3.6b": "0" * 40, "preview": "1" * 40})
    monkeypatch.setattr(mirror, "download", lambda asset, destination: destination.write_bytes(b""))

    arguments = ["--repository", repository, "--bucket", "avibe", "--endpoint-url", "https://r2.invalid"]
    assert mirror.main(arguments) == 0
    assert bucket.writes == ["tmux/releases/v3.6b/tmux-3.6b-linux-x86_64.tar.gz", "tmux/index/releases.json"]


RIPGREP = "BurntSushi/ripgrep"


def ripgrep_releases():
    """GitHub's view of ripgrep: the release the runtime manifest pins, and an older one without digests."""
    manifest = json.loads(mirror.PINNED_BY_MANIFEST[RIPGREP].read_text(encoding="utf-8"))
    tag = manifest["release_tag"]
    pinned = github_release(tag, published_at="2026-07-15T16:26:10Z", assets=("ripgrep.deb",), repository=RIPGREP)
    for archive in manifest["archives"].values():
        pinned["assets"].append({
            "name": archive["name"], "size": archive["size"], "digest": f"sha256:{archive['sha256']}",
            "content_type": "application/gzip", "browser_download_url": archive["url"],
        })
    older = github_release("14.1.1", published_at="2024-09-09T02:28:54Z", assets=("old.tgz",), repository=RIPGREP)
    older["assets"][0]["digest"] = None
    return manifest, [pinned, older]


def reconcile_ripgrep(monkeypatch, items, bucket):
    monkeypatch.setattr(mirror, "Bucket", lambda name, endpoint_url: bucket)
    monkeypatch.setattr(mirror, "github_releases", lambda repository: items)
    monkeypatch.setattr(mirror, "tag_commits", lambda repository: {item["tag_name"]: "0" * 40 for item in items})
    monkeypatch.setattr(mirror, "download", lambda asset, destination: destination.write_bytes(b""))
    return mirror.main(["--repository", RIPGREP, "--bucket", "avibe", "--endpoint-url", "https://r2.invalid"])


def test_ripgrep_mirrors_only_the_release_its_runtime_manifest_pins(monkeypatch):
    manifest, items = ripgrep_releases()
    bucket = RecordingBucket({}, None)

    assert reconcile_ripgrep(monkeypatch, items, bucket) == 0
    tag = manifest["release_tag"]
    archives = sorted(archive["name"] for archive in manifest["archives"].values())
    assert bucket.writes[-1] == "ripgrep/index/releases.json"
    assert sorted(bucket.writes[:-1]) == [
        f"ripgrep/releases/{tag}/{name}" for name in sorted([*archives, "ripgrep.deb"])
    ]


@pytest.mark.parametrize("index_readable", [True, False])
def test_ripgrep_keeps_the_releases_earlier_manifests_pinned(monkeypatch, index_readable):
    manifest, items = ripgrep_releases()
    (earlier,) = releases(
        github_release("15.1.0", published_at="2025-10-22T13:00:26Z", assets=("ripgrep-15.1.0.tar.gz",),
                       repository=RIPGREP),
        repository=RIPGREP,
    )
    (earlier_asset,) = earlier.assets
    prior = mirror.render_index(RIPGREP, [earlier]) if index_readable else b"{not json"
    written = {}

    class IndexBucket(RecordingBucket):
        def put(self, key, path, **metadata):
            super().put(key, path, **metadata)
            if key == "ripgrep/index/releases.json":
                written.update(json.loads(path.read_bytes()))

    bucket = IndexBucket({earlier.key(earlier_asset): earlier_asset.size, "ripgrep/index/releases.json": 1}, prior)

    # Avibe builds released with the earlier manifest still download that release.
    assert reconcile_ripgrep(monkeypatch, items, bucket) == 0
    assert earlier.key(earlier_asset) not in bucket.writes
    indexed = [release["tag"] for release in written["releases"]]
    assert indexed == ([manifest["release_tag"], "15.1.0"] if index_readable else [manifest["release_tag"]])


@pytest.mark.parametrize(
    "diverge",
    [
        lambda pinned: pinned.update(tag_name="15.2.1"),
        lambda pinned: pinned["assets"].pop(),
        lambda pinned: pinned["assets"][-1].update(digest=f"sha256:{'0' * 64}"),
    ],
    ids=["release-gone", "archive-gone", "archive-changed"],
)
def test_ripgrep_diverging_from_its_manifest_fails_without_touching_the_mirror(monkeypatch, capsys, diverge):
    manifest, items = ripgrep_releases()
    tag = manifest["release_tag"]
    mirrored = {
        f"ripgrep/releases/{tag}/{archive['name']}": archive["size"] for archive in manifest["archives"].values()
    }
    bucket = RecordingBucket({**mirrored, "ripgrep/index/releases.json": 1}, b"{}")
    diverge(items[0])

    # The mirror keeps the verified copy clients try first; the failing run is the alarm.
    assert reconcile_ripgrep(monkeypatch, items, bucket) == 1
    assert bucket.writes == []
    assert "error: BurntSushi/ripgrep: pinned" in capsys.readouterr().err


def test_a_completed_reconcile_is_a_no_op_on_the_next_run():
    selected = releases(
        github_release(
            "v1.0.0", published_at="2026-01-01T00:00:00Z",
            assets=(
                "a.tgz",
                "b+local.whl",
                "Avibe_1.0.0_aarch64-apple-darwin.dmg",
                "Avibe_1.0.0_x86_64-apple-darwin.dmg",
                "Avibe_1.0.0_x86_64-pc-windows-msvc.exe",
            ),
        ),
        github_release("gh-v1.0.1rc1", published_at="2026-01-02T00:00:00Z", prerelease=True),
    )
    first = mirror.plan(REPOSITORY, selected, {}, None)
    objects = {key: asset.size for key, asset in first.uploads}
    latest = {key: asset.sha256 for key, _, asset in first.aliases}

    again = mirror.plan(REPOSITORY, selected, {**objects, **dict.fromkeys(latest, 1)}, first.index, latest)

    assert first.aliases
    assert (again.uploads, again.aliases, again.deletions, again.changed) == ((), (), (), ())
    assert again.index == first.index


@pytest.mark.parametrize("complete", [False, True])
def test_latest_aliases_require_an_index_visible_stable_and_exact_target_names(complete):
    targets = ("aarch64-apple-darwin.dmg", "x86_64-apple-darwin.dmg", "x86_64-pc-windows-msvc.exe")
    extra = "aarch64-apple-darwin-fixed.dmg"
    assets = {f"Avibe_3.2.11_{suffix}" for suffix in (*targets, extra)}
    if complete:
        assets.update(updater_assets("3.2.11"))
    prior = github_release("v1.0.0", published_at="2026-01-01", assets=[f"Avibe_1.0.0_{s}" for s in targets])
    current = github_release("v3.2.11", published_at="2026-01-02", assets=assets)
    stale = f"latest/Avibe_{extra}"
    result = mirror.plan(REPOSITORY, releases(prior, current), {}, None, {stale: "0" * 64})
    chosen = "3.2.11" if complete else "1.0.0"
    assert {(key, source) for key, source, _ in result.aliases} == {
        (f"latest/Avibe_{target}", f"releases/v{chosen}/Avibe_{chosen}_{target}") for target in targets
    }
    assert result.deletions == (stale,)


def test_bucket_puts_release_assets_as_attachments_with_mirror_chosen_mime_types(monkeypatch):
    types = {"x.html": "application/octet-stream", "x.svg": "application/octet-stream",
             "signed.json": "application/json", "archive.tar.gz": "application/gzip", "a.whl": "application/zip"}
    item = github_release("v1.0.0", published_at="2026-01-01", assets=types)
    for raw in item["assets"]:
        raw["content_type"] = "text/html"
    monkeypatch.setattr(mirror, "github_releases", lambda repo: [item])
    monkeypatch.setattr(mirror, "tag_commits", lambda repo: {"v1.0.0": "0" * 40})
    monkeypatch.setattr(mirror, "download", lambda asset, dest: dest.write_bytes(asset.name.encode()))
    puts = {}

    def s3api(*args):
        if args[0] == "list-objects-v2":
            return "{}"
        assert args[0] == "put-object"
        puts[args[args.index("--key") + 1]] = args
        return ""

    # Exercise the actual CLI arguments, not just an intermediate Asset or fake bucket's defaults.
    bucket = mirror.Bucket("test", "https://r2.invalid")
    monkeypatch.setattr(bucket, "_s3api", s3api)
    assert mirror.reconcile(REPOSITORY, bucket, keep_prereleases=20, dry_run=False) == 0
    for name, expected in types.items():
        args = puts[f"releases/v1.0.0/{name}"]
        assert args[args.index("--content-type") + 1] == expected
        assert args[args.index("--content-disposition") + 1] == "attachment"
    assert "--content-disposition" not in puts[mirror.INDEX_KEY]


def test_latest_installers_follow_the_highest_stable_release_that_ships_them():
    installers = (
        "aarch64-apple-darwin.dmg", "x86_64-apple-darwin.dmg", "x86_64-pc-windows-msvc.exe",
    )
    selected = releases(
        github_release(
            "v1.10.0", published_at="2026-01-01T00:00:00Z",
            assets=(*(f"Avibe_1.10.0_{name}" for name in installers), "desktop-update-aarch64-apple-darwin.json"),
        ),
        # A newer stable release with only one installer is not eligible to
        # replace the complete alias set.
        github_release("v1.9.1", published_at="2026-01-05T00:00:00Z",
                       assets=tuple(f"Avibe_1.9.1_{name}" for name in installers)),
        github_release("v1.11.0", published_at="2026-01-06T00:00:00Z",
                       assets=("avibe_os-1.11.0.tar.gz", "Avibe_1.11.0_aarch64-apple-darwin.dmg")),
        github_release("gh-v1.12.0rc1", published_at="2026-01-07T00:00:00Z", prerelease=True,
                       assets=tuple(f"Avibe_1.12.0-rc.1_{name}" for name in installers)),
    )
    latest = {
        "latest/Avibe_aarch64-apple-darwin.dmg": "0" * 64,
        "latest/Avibe_x86_64-apple-darwin.dmg": "0" * 64,
    }

    result = mirror.plan(REPOSITORY, selected, dict.fromkeys(latest, 1), None, latest)

    assert [(key, source) for key, source, _ in result.aliases] == [
        ("latest/Avibe_aarch64-apple-darwin.dmg", "releases/v1.10.0/Avibe_1.10.0_aarch64-apple-darwin.dmg"),
        ("latest/Avibe_x86_64-apple-darwin.dmg", "releases/v1.10.0/Avibe_1.10.0_x86_64-apple-darwin.dmg"),
        ("latest/Avibe_x86_64-pc-windows-msvc.exe", "releases/v1.10.0/Avibe_1.10.0_x86_64-pc-windows-msvc.exe"),
    ]
    assert result.deletions == ()
    # Only Avibe's root carries latest installers.
    assert mirror.plan("avibe-bot/askill", selected, {}, None, latest).aliases == ()


@pytest.mark.parametrize("attached_targets", [(), ("aarch64-apple-darwin",),
                                           ("aarch64-apple-darwin", "x86_64-pc-windows-msvc")])
def test_two_target_rc_index_never_invents_intel_or_changes_stable_aliases(attached_targets):
    from scripts import desktop_release, desktop_updater

    stable = github_release(
        "v3.2.5", published_at="2026-11-10T00:00:00Z",
        assets=tuple(desktop_release.asset_names("3.2.5", target)[0] for target in desktop_release.TARGETS),
    )
    baseline = mirror.plan(REPOSITORY, releases(stable), {}, None)
    latest = {key: asset.sha256 for key, _, asset in baseline.aliases}
    objects = {key: asset.size for key, asset in baseline.uploads}
    objects.update({key: asset.size for key, _, asset in baseline.aliases})
    rc_assets = ["avibe_os-3.2.6rc7.whl"]
    for target in attached_targets:
        rc_assets.extend(desktop_release.asset_names("3.2.6-rc.7", target))
        rc_assets.extend(desktop_updater.names("3.2.6-rc.7", target))
    rc = github_release("gh-v3.2.6rc7", published_at="2026-11-11T00:00:00Z",
                        prerelease=True, assets=tuple(sorted(set(rc_assets))))
    result = mirror.plan(REPOSITORY, releases(stable, rc), objects, baseline.index, latest)
    assert result.aliases == () and result.deletions == ()
    assert len(latest) == 3 and "latest/Avibe_x86_64-apple-darwin.dmg" in latest
    rc_index = next(item for item in json.loads(result.index)["releases"] if item["tag"] == rc["tag_name"])
    assert {asset["name"] for asset in rc_index["assets"]} == set(rc_assets)
    assert all("x86_64-apple-darwin" not in name for name in rc_assets)
    assert all(key.startswith("releases/gh-v3.2.6rc7/") for key, _ in result.uploads)
    assert {asset.name for _, asset in result.uploads} == set(rc_assets)


def test_latest_installers_are_copied_from_their_verified_source_and_stale_ones_removed(monkeypatch):
    item = github_release("v1.0.0", published_at="2026-01-01T00:00:00Z",
                          assets=(
                              "Avibe_1.0.0_aarch64-apple-darwin.dmg",
                              "Avibe_1.0.0_x86_64-apple-darwin.dmg",
                              "Avibe_1.0.0_x86_64-pc-windows-msvc.exe",
                          ))
    bucket = RecordingBucket(
        {
            "latest/Avibe_x86_64-pc-windows-msvc.exe": 1,
            "latest/Avibe_obsolete.exe": 1,
            mirror.RETIRED_KEY: 1,
        },
        json.dumps({f"releases/v1.0.0/{a['name']}": a['digest'][7:] for a in item['assets']}).encode(),
    )
    monkeypatch.setattr(mirror, "github_releases", lambda repository: [item])
    monkeypatch.setattr(mirror, "tag_commits", lambda repository: {"v1.0.0": "0" * 40})
    monkeypatch.setattr(mirror, "download", lambda asset, destination: destination.write_bytes(b""))

    assert mirror.reconcile(REPOSITORY, bucket, keep_prereleases=20, dry_run=False) == 0
    source = "releases/v1.0.0/Avibe_1.0.0_aarch64-apple-darwin.dmg"
    expected_uploads = [
        source,
        "releases/v1.0.0/Avibe_1.0.0_x86_64-apple-darwin.dmg",
        "releases/v1.0.0/Avibe_1.0.0_x86_64-pc-windows-msvc.exe",
    ]
    expected_aliases = [
        "latest/Avibe_aarch64-apple-darwin.dmg",
        "latest/Avibe_x86_64-apple-darwin.dmg",
        "latest/Avibe_x86_64-pc-windows-msvc.exe",
    ]
    assert len(bucket.writes) == 8
    assert sorted(bucket.writes[:3]) == sorted(expected_uploads)
    assert sorted(bucket.writes[3:6]) == sorted(expected_aliases)
    assert bucket.writes[6] == "index/releases.json"
    assert bucket.writes[7] == "latest/Avibe_obsolete.exe"
    copies_by_source = dict(bucket.copies)
    assert sorted(copies_by_source) == sorted(expected_uploads)
    metadata = copies_by_source[source]
    assert metadata["cache_control"] == "public, max-age=60"
    assert metadata["content_disposition"] == 'attachment; filename="Avibe_1.0.0_aarch64-apple-darwin.dmg"'
    assert metadata["sha256"] == hashlib.sha256(b"Avibe_1.0.0_aarch64-apple-darwin.dmg").hexdigest()


class RecordingBucket:
    def __init__(self, objects, index):
        self._objects, self._index, self.writes, self.copies = objects, index, [], []
        self._lock = threading.Lock()

    def objects(self):
        return dict(self._objects)

    def read(self, key):
        return self._index

    def put(self, key, path, **metadata):
        with self._lock:
            self.writes.append(key)

    def copy(self, source, key, **metadata):
        with self._lock:
            self.writes.append(key)
            self.copies.append((source, metadata))

    def sha256(self, key):
        return None

    def delete(self, key):
        with self._lock:
            self.writes.append(key)


@pytest.mark.parametrize("evidence", ["index", "index-only", "metadata"])
@pytest.mark.parametrize("dry_run", [True, False])
def test_published_bytes_changing_upstream_fails_the_run_even_as_a_dry_run(monkeypatch, capsys, evidence, dry_run):
    item = github_release("v1.0.0", published_at="2026-01-01", assets=("a-new.tgz", "z.tgz"))
    other = "avibe-bot/askill"
    sibling = github_release("v0.1", published_at="2026-01-01", repository=other)
    (release,) = releases(item)
    asset = release.assets[-1]
    prior = mirror.render_index(REPOSITORY, [replace(release, assets=(replace(asset, sha256="f" * 64),))])
    objects = {release.key(asset): asset.size} if evidence != "index-only" else {}
    if evidence != "metadata":
        objects[mirror.INDEX_KEY] = len(prior)
    bucket = RecordingBucket(objects, prior)
    bucket.sha256 = lambda key: "f" * 64
    monkeypatch.setattr(mirror, "Bucket", lambda *args: bucket)
    monkeypatch.setattr(mirror, "github_releases", lambda repo: [item if repo == REPOSITORY else sibling])
    monkeypatch.setattr(mirror, "tag_commits", lambda repo: {"v1.0.0": "0" * 40, "v0.1": "1" * 40})
    downloaded = []

    def download(asset, destination):
        downloaded.append(asset.name)
        destination.write_bytes(asset.name.encode())

    monkeypatch.setattr(mirror, "download", download)
    args = ["--repository", REPOSITORY, "--repository", other, "--bucket", "test", "--endpoint-url", "https://r2.invalid"]
    assert mirror.main([*args, *(["--dry-run"] if dry_run else [])]) == 1
    assert capsys.readouterr().err == f"{REPOSITORY}: AssetDigestMismatch: v1.0.0/z.tgz {'f' * 64} {asset.sha256}\n"
    assert downloaded == ([] if dry_run else ["a.tgz"])
    assert bucket.writes == ([] if dry_run else ["askill/releases/v0.1/a.tgz", "askill/index/releases.json"])


@pytest.fixture
def mirror_cycle(monkeypatch):
    """Run the real CLI repeatedly with GitHub listings and R2 bytes confined to memory."""
    items, blobs, digests = [], {}, {}

    class MemoryBucket(RecordingBucket):
        def objects(self):
            return {key: len(body) for key, body in blobs.items()}

        def put(self, key, path, **metadata):
            body = path.read_bytes()
            with self._lock:
                self.writes.append(key)
                blobs[key], digests[key] = body, metadata["sha256"]

        def copy(self, source, key, **metadata):
            with self._lock:
                self.writes.append(key)
                self.copies.append((source, metadata))
                blobs[key], digests[key] = blobs[source], metadata["sha256"]

        def delete(self, key):
            with self._lock:
                self.writes.append(key)
                del blobs[key], digests[key]

    bucket = MemoryBucket({}, None)
    bucket.sha256, bucket.read = digests.get, blobs.__getitem__
    monkeypatch.setattr(mirror, "Bucket", lambda *args: bucket)
    monkeypatch.setattr(mirror, "github_releases", lambda repo: items)
    monkeypatch.setattr(mirror, "tag_commits", lambda repo: {item["tag_name"]: "0" * 40 for item in items})
    monkeypatch.setattr(mirror, "download_to_path", lambda req, dest, **kwargs: dest.write_bytes(req.full_url.rsplit("/", 1)[1].encode()))

    def run(keep=20):
        bucket.writes.clear()
        return mirror.main(["--repository", REPOSITORY, "--bucket", "test", "--endpoint-url", "https://r2.invalid",
                            "--keep-prereleases", str(keep)])

    return run, items, bucket.writes, blobs, digests


def test_unsupported_avibe_tags_are_reported_before_looking_at_assets(mirror_cycle, capsys):
    run, items, writes, blobs, digests = mirror_cycle
    denied = (
        "install-stable", "other", "v01.2.3", "v1.2.3rc1", "gh-v1.2.3", "gh-v1.2.3rc01",
        "model-hub-engine-v8.1.12-3x", "model-hub-engine-v8.1.12-0",
        "git-runtime-v02.55.0-1", "direct-transport-v0.1.0-01", "iroh-apple-v1.2.0-1",
        "android-v0.1.0", "android-v0.1.0-0", "android-v0.1.0-01", "android-v01.0.0-1",
    )
    items.extend({"tag_name": tag, "draft": False} for tag in denied)  # No assets or usable release metadata.
    legacy = f"releases/{denied[-1]}/archive.tgz"
    blobs[legacy] = b"already served"
    digests[legacy] = hashlib.sha256(blobs[legacy]).hexdigest()
    blobs[mirror.INDEX_KEY] = json.dumps({"releases": [
        {"tag": denied[-1], "assets": [{"name": "archive.tgz", "sha256": digests[legacy]}]},
    ]}).encode()
    assert run() == 0
    assert capsys.readouterr().err.splitlines() == [f"warning: ignoring unsupported Avibe release tag: {tag!r}" for tag in denied]
    assert json.loads(blobs[mirror.INDEX_KEY])["releases"] == []
    assert blobs[legacy] == b"already served"
    assert not any(key.startswith(("releases/", "latest/")) for key in writes)
    items.append(github_release("v1.0.1", published_at="2026-01-01"))
    assert run() == 0 and writes == ["releases/v1.0.1/a.tgz", mirror.INDEX_KEY]
    assert [r["tag"] for r in json.loads(blobs[mirror.INDEX_KEY])["releases"]] == ["v1.0.1"]
    assert blobs[legacy] == b"already served"


@pytest.mark.parametrize("tag", ["model-hub-engine-v8.1.12-3", "git-runtime-v2.55.0-1", "direct-transport-v0.1.0-4"])
def test_runtime_objects_are_immutable_but_never_update_candidates(mirror_cycle, capsys, tag):
    run, items, writes, blobs, _ = mirror_cycle
    rc = "gh-v1.2.4rc1"
    stable = "v1.2.3"
    # Even with installer-shaped filenames, a wheel and notification markers,
    # an unpinned runtime release cannot publish itself as an installer update.
    filenames = ("Avibe_1.2.3_aarch64-apple-darwin.dmg", "Avibe_1.2.3_x86_64-apple-darwin.dmg",
                 "Avibe_1.2.3_x86_64-pc-windows-msvc.exe")
    wheel = "avibe_os-99.0.0-py3-none-any.whl"
    runtime_item = github_release(tag, published_at="2026-01-03", prerelease=True, assets=(*filenames, wheel),
                                 body="<!-- avibe:update-notification=none -->")
    items.extend([github_release(stable, published_at="2026-01-01"),
                  github_release(rc, published_at="2026-01-02", prerelease=True), runtime_item])
    assert run(keep=1) == 0  # A runtime marked prerelease must not evict the older real RC.
    assert {key for key in writes if key.startswith(f"releases/{tag}/")} == {f"releases/{tag}/{n}" for n in (*filenames, wheel)}
    assert not any(key.startswith("latest/") for key in writes)
    assert [r["tag"] for r in json.loads(blobs[mirror.INDEX_KEY])["releases"]] == [rc, stable]
    runtime_item["assets"][-1]["digest"] = "sha256:" + "1" * 64
    assert run() == 1 and writes == []
    assert capsys.readouterr().err == f"{REPOSITORY}: AssetDigestMismatch: {tag}/{wheel} {hashlib.sha256(wheel.encode()).hexdigest()} {'1' * 64}\n"
    assert blobs[f"releases/{tag}/{wheel}"] == wheel.encode()


def test_notes_remain_mutable_and_new_non_desktop_names_can_be_added(mirror_cycle):
    run, items, writes, blobs, _ = mirror_cycle
    rc = github_release("gh-v3.2.7rc1", prerelease=True, published_at="2026-01-01")
    items.append(rc)
    key = "releases/gh-v3.2.7rc1/a.tgz"
    assert run() == 0 and writes == [key, mirror.INDEX_KEY]
    assert blobs[key] == b"a.tgz"
    assert run() == 0 and writes == []

    for policy in ("none", "default"):
        rc["body"] = f"New notes\n<!-- avibe:update-notification={policy} -->"
        assert run() == 0 and writes == [mirror.INDEX_KEY]
        entry, = json.loads(blobs[mirror.INDEX_KEY])["releases"]
        assert entry.get("update_notification", "default") == policy

    rc["assets"] += github_release(rc["tag_name"], published_at="2026-01-01", assets=("core.txt",))["assets"]
    assert run() == 0 and writes == ["releases/gh-v3.2.7rc1/core.txt", mirror.INDEX_KEY]
    assert blobs[key] == b"a.tgz"


def test_pruning_bytes_does_not_reset_a_recreated_tags_digest(mirror_cycle, capsys):
    run, items, writes, blobs, _ = mirror_cycle
    item = github_release("v1.0.0", published_at="2026-01-01")
    items.extend([item, github_release("v1.1.0", published_at="2026-01-02")])
    assert run() == 0
    items.remove(item)
    assert run() == 0
    assert writes == [mirror.RETIRED_KEY, mirror.INDEX_KEY, "releases/v1.0.0/a.tgz"]
    assert "releases/v1.0.0/a.tgz" not in blobs
    items.append(item)
    old = hashlib.sha256(b"a.tgz").hexdigest()
    item["assets"][0]["digest"] = "sha256:" + "1" * 64
    assert run() == 1 and writes == []
    assert capsys.readouterr().err == f"{REPOSITORY}: AssetDigestMismatch: v1.0.0/a.tgz {old} {'1' * 64}\n"


@pytest.mark.parametrize("bad", [None, "sha256:not-hex"])
@pytest.mark.parametrize("source", ["github", "object"])
def test_unindexed_stable_needs_valid_digests_from_both_sides(mirror_cycle, capsys, source, bad):
    run, items, writes, _, digests = mirror_cycle
    item = github_release("v3.2.7", published_at="2026-01-01")  # Core before desktop: no index entry.
    items.append(item)
    assert run() == 0
    assert run() == 0 and writes == []
    if source == "github":
        item["assets"][0]["digest"] = bad
        reason = "no sha256 digest"
    else:
        digests["releases/v3.2.7/a.tgz"] = bad
        reason = "MissingOrInvalidMirrorDigest"
    assert run() == 1 and writes == []
    assert f"{reason}: v3.2.7/a.tgz" in capsys.readouterr().err


def test_an_empty_release_listing_never_plans_deleting_the_mirror():
    with pytest.raises(mirror.MirrorError, match="no published releases"):
        mirror.plan(REPOSITORY, [], {"releases/v1.0.0/a.tgz": 1}, None)


@pytest.mark.parametrize(
    "mutate, message",
    [
        (lambda asset: asset.update(digest=None), "no sha256 digest"),
        (lambda asset: asset.update(digest="md5:" + "0" * 32), "no sha256 digest"),
        (
            lambda asset: asset.update(browser_download_url="https://objects.example/a.tgz"),
            "unexpected download URL",
        ),
    ],
)
def test_assets_outside_the_mirror_contract_fail_closed(mutate, message):
    item = github_release("v1.0.0", published_at="2026-01-01T00:00:00Z")
    mutate(item["assets"][0])

    with pytest.raises(mirror.MirrorError, match=message):
        releases(item)


def test_download_refuses_bytes_that_differ_from_the_github_digest(tmp_path):
    source = tmp_path / "a.tgz"
    source.write_bytes(b"tampered")
    asset = mirror.Asset(
        name="a.tgz",
        size=len(b"tampered"),
        sha256=hashlib.sha256(b"original").hexdigest(),
        url=source.as_uri(),
        content_type="application/x-gtar",
    )

    with pytest.raises(mirror.MirrorError, match="do not match"):
        mirror.download(asset, tmp_path / "download")

    mirror.download(replace(asset, sha256=hashlib.sha256(b"tampered").hexdigest()), tmp_path / "download")
    assert (tmp_path / "download").read_bytes() == b"tampered"


def test_every_publishing_workflow_named_by_the_mirror_trigger_exists():
    names = {
        re.search(r"^name:\s*(.+)$", path.read_text(), re.MULTILINE).group(1).strip()
        for path in (ROOT / ".github/workflows").glob("*.yml")
    }
    triggers = workflow("release-mirror.yml")[True]["workflow_run"]["workflows"]

    assert triggers and set(triggers) <= names


@pytest.mark.parametrize("repository", sorted(mirror.PINNED_BY_MANIFEST))
def test_pinned_manifest_archives_download_from_the_mirrored_release(repository):
    from core import dependency_network

    manifest = json.loads(mirror.PINNED_BY_MANIFEST[repository].read_text(encoding="utf-8"))
    tag = manifest["release_tag"]
    for archive in manifest["archives"].values():
        root = "https://nodejs.org/dist" if repository == mirror.NODE_REPOSITORY else (
            f"https://github.com/{repository}/releases/download"
        )
        url = f"{root}/{tag}/{archive['name']}"
        # The mirror holds only the pinned release, so every archive must come from it.
        assert archive["url"] == url
        assert dependency_network.download_sources(url) == [
            f"https://dl.avibe.bot/{mirror.REPOSITORIES[repository]}releases/{tag}/{archive['name']}",
            url,
        ]


@pytest.mark.parametrize("change", ["url", "name", "size", "sha256", "release_tag"])
def test_node_mirror_rejects_non_distribution_targets_before_io(monkeypatch, tmp_path, change):
    repo = mirror.NODE_REPOSITORY
    data = json.loads(mirror.PINNED_BY_MANIFEST[repo].read_bytes())
    if change == "release_tag":
        data[change] = "v1/../other"
    else:
        data["archives"]["win32-x64"][change] = {"url": "https://example.org/other", "name": "../other",
            "size": -1, "sha256": "not-a-digest"}[change]
    path = tmp_path / "node.json"
    path.write_text(json.dumps(data))
    monkeypatch.setitem(mirror.PINNED_BY_MANIFEST, repo, path)
    with pytest.raises(mirror.MirrorError, match="distribution manifest"):
        mirror.reconcile(repo, object(), keep_prereleases=0, dry_run=False)


def test_node_mirror_never_replaces_changed_bytes_or_removes_previous_pins(monkeypatch):
    repo = mirror.NODE_REPOSITORY
    release = mirror.node_distribution(mirror.PINNED_BY_MANIFEST[repo])
    keys = {release.key(asset): asset.size for asset in release.assets}
    assert len(keys) == 6 and all(key.startswith("node/releases/") for key in keys)
    bucket = RecordingBucket({"node/releases/v1/legacy.zip": 123}, None)
    monkeypatch.setattr(mirror, "download", lambda asset, path: path.write_bytes(b"test"))
    mirror.reconcile(repo, bucket, keep_prereleases=0, dry_run=False)
    assert set(bucket.writes) == set(keys) | {mirror.index_key(repo)}
    bucket = RecordingBucket(keys, None)
    monkeypatch.setattr(bucket, "sha256", lambda key: "0" * 64)
    with pytest.raises(mirror.AssetIntegrityError):
        mirror.reconcile(repo, bucket, keep_prereleases=0, dry_run=False)
    assert bucket.writes == []


def test_the_mirror_never_writes_or_deletes_the_signed_engine_channel_index(monkeypatch, tmp_path):
    """MH-ENGINE-CHANNEL-008: the engine channel index has its own writer (scripts/model_hub_engine_channel.py).
    A mirror run that copied or deleted it could put back an older signed index or drop a
    withdrawal, so no plan names it and the bucket client refuses it outright."""
    from scripts import model_hub_engine_channel

    channel_key = model_hub_engine_channel.INDEX_KEY
    assert mirror.RESERVED_KEYS == {channel_key, "index/releases.signed.json"}
    (release,) = releases(github_release("v1.0.0", published_at="2026-01-01T00:00:00Z", assets=("a.tgz",)))
    objects = {channel_key: 4096, "releases/gh-v0.9.0rc1/old.tgz": 1}

    result = mirror.plan(REPOSITORY, [release], objects, None)

    planned = {key for key, _ in result.uploads} | set(result.deletions) | {key for key, _, _ in result.aliases}
    assert channel_key not in planned and result.deletions == ("releases/gh-v0.9.0rc1/old.tgz",)

    calls = []
    monkeypatch.setattr(mirror, "_run", lambda command: calls.append(command) or "")
    bucket = mirror.Bucket("avibe", "https://example.invalid")
    body = tmp_path / "body"
    body.write_bytes(b"{}")
    for write in (
        lambda: bucket.put(channel_key, body, content_type="application/json", cache_control="x", sha256="0" * 64),
        lambda: bucket.copy("releases/v1.0.0/a.tgz", channel_key, content_type="x", cache_control="x",
                            content_disposition="x", sha256="0" * 64),
        lambda: bucket.delete(channel_key),
    ):
        with pytest.raises(mirror.MirrorError, match="another writer"):
            write()
    assert calls == []


def test_main_lists_bucket_once_across_all_repositories_and_preserves_root_isolation(monkeypatch):
    listing_calls = 0
    listing_lock = threading.Lock()
    blobs: dict[str, bytes] = {}
    digests: dict[str, str] = {}

    class MultiRepoBucket:
        def __init__(self):
            self._lock = threading.Lock()
            self.writes: list[str] = []

        def objects(self):
            nonlocal listing_calls
            with listing_lock:
                listing_calls += 1
            return {k: len(v) for k, v in blobs.items()}

        def read(self, key):
            return blobs[key]

        def sha256(self, key):
            return digests.get(key)

        def put(self, key, path, **metadata):
            body = path.read_bytes()
            with self._lock:
                self.writes.append(key)
                blobs[key] = body
                digests[key] = metadata["sha256"]

        def copy(self, source, key, **metadata):
            with self._lock:
                self.writes.append(key)
                blobs[key] = blobs[source]
                digests[key] = metadata["sha256"]

        def delete(self, key):
            with self._lock:
                self.writes.append(key)
                del blobs[key], digests[key]

    repo_items = {}
    for repo in mirror.REPOSITORIES:
        if repo in mirror.PINNED_BY_MANIFEST:
            manifest = json.loads(mirror.PINNED_BY_MANIFEST[repo].read_text(encoding="utf-8"))
            tag = manifest["release_tag"]
            item = github_release(tag, published_at="2026-07-01T00:00:00Z", assets=(), repository=repo)
            for archive in manifest["archives"].values():
                item["assets"].append({
                    "name": archive["name"],
                    "size": archive["size"],
                    "digest": f"sha256:{archive['sha256']}",
                    "content_type": "application/gzip",
                    "browser_download_url": archive["url"],
                })
            repo_items[repo] = [item]
        else:
            repo_items[repo] = [
                github_release("v1.0.0", published_at="2026-01-01T00:00:00Z", assets=("pkg.tgz",), repository=repo)
            ]

    bucket = MultiRepoBucket()
    monkeypatch.setattr(mirror, "Bucket", lambda name, endpoint_url: bucket)
    monkeypatch.setattr(mirror, "github_releases", lambda repo: repo_items[repo])
    monkeypatch.setattr(mirror, "tag_commits", lambda repo: {i["tag_name"]: "0" * 40 for i in repo_items[repo]})
    monkeypatch.setattr(mirror, "download", lambda asset, dest: dest.write_bytes(b"x"))

    assert mirror.main(["--bucket", "avibe", "--endpoint-url", "https://r2.invalid"]) == 0
    assert listing_calls == 1
    for repo in mirror.REPOSITORIES:
        assert mirror.index_key(repo) in blobs
        index_doc = json.loads(blobs[mirror.index_key(repo)])
        assert index_doc["repository"] == repo
        assert len(index_doc["releases"]) == 1


def test_reconcile_accepts_prefetched_objects_without_listing_bucket(monkeypatch):
    item = github_release("v1.0.0", published_at="2026-01-01T00:00:00Z", assets=("a.tgz",))

    class NoListBucket(RecordingBucket):
        def objects(self):
            raise AssertionError("bucket.objects() must not be called when objects snapshot is passed")

    bucket = NoListBucket({}, None)
    monkeypatch.setattr(mirror, "github_releases", lambda repo: [item])
    monkeypatch.setattr(mirror, "tag_commits", lambda repo: {"v1.0.0": "0" * 40})
    monkeypatch.setattr(mirror, "download", lambda asset, dest: dest.write_bytes(b"a.tgz"))

    assert mirror.reconcile(REPOSITORY, bucket, keep_prereleases=20, dry_run=False, objects={}) == 0
    assert bucket.writes == ["releases/v1.0.0/a.tgz", mirror.INDEX_KEY]


def test_parallel_reconcile_enforces_strict_phase_barriers_and_cleans_unique_temp_files(monkeypatch):
    installers = (
        "Avibe_1.0.0_aarch64-apple-darwin.dmg",
        "Avibe_1.0.0_x86_64-apple-darwin.dmg",
        "Avibe_1.0.0_x86_64-pc-windows-msvc.exe",
    )
    extra_uploads = tuple(f"extra-{i}.tgz" for i in range(6))
    new_item = github_release("v1.0.0", published_at="2026-01-02T00:00:00Z", assets=(*installers, *extra_uploads))
    old_assets = tuple(f"old-{i}.tgz" for i in range(6))
    old_item = github_release("gh-v0.9.0rc1", published_at="2026-01-01T00:00:00Z", prerelease=True, assets=old_assets)
    (old_release,) = releases(old_item)
    prior_index = mirror.render_index(REPOSITORY, [old_release])

    pins = {f"releases/v1.0.0/{a['name']}": a["digest"][7:] for a in new_item["assets"] if a["name"].startswith("Avibe_")}
    retired_bytes = json.dumps(pins).encode()
    initial_objects = {
        mirror.INDEX_KEY: len(prior_index),
        mirror.RETIRED_KEY: len(retired_bytes),
        "latest/Avibe_stale.exe": 1,
        **{old_release.key(a): a.size for a in old_release.assets},
    }

    events: list[tuple[str, str, float, float]] = []
    event_lock = threading.Lock()
    seen_temp_paths: list[str] = []
    temp_dirs: set = set()
    active_uploads = 0
    max_active_uploads = 0

    def record(phase: str, key: str, start: float, end: float) -> None:
        with event_lock:
            events.append((phase, key, start, end))

    class BarrierBucket:
        def objects(self):
            return dict(initial_objects)

        def read(self, key):
            start = time.monotonic()
            time.sleep(0.01)
            end = time.monotonic()
            record("preflight", key, start, end)
            return prior_index if key == mirror.INDEX_KEY else retired_bytes

        def sha256(self, key):
            start = time.monotonic()
            time.sleep(0.01)
            end = time.monotonic()
            record("preflight", key, start, end)
            return None

        def put(self, key, path, **metadata):
            nonlocal active_uploads, max_active_uploads
            start = time.monotonic()
            assert path.exists()
            if key == mirror.RETIRED_KEY:
                phase = "retire"
            elif key == mirror.INDEX_KEY:
                phase = "index"
            else:
                phase = "upload"
                with event_lock:
                    seen_temp_paths.append(str(path))
                    temp_dirs.add(path.parent)
                    active_uploads += 1
                    max_active_uploads = max(max_active_uploads, active_uploads)
            try:
                time.sleep(0.02 if phase == "upload" else 0.01)
            finally:
                if phase == "upload":
                    with event_lock:
                        active_uploads -= 1
            record(phase, key, start, time.monotonic())

        def copy(self, source, key, **metadata):
            start = time.monotonic()
            time.sleep(0.015)
            record("alias", key, start, time.monotonic())

        def delete(self, key):
            start = time.monotonic()
            time.sleep(0.01)
            record("delete", key, start, time.monotonic())

    def fake_download(asset, destination):
        destination.write_bytes(asset.name.encode())

    monkeypatch.setattr(mirror, "github_releases", lambda repo: [new_item])
    monkeypatch.setattr(mirror, "tag_commits", lambda repo: {"v1.0.0": "0" * 40})
    monkeypatch.setattr(mirror, "download", fake_download)

    assert mirror.reconcile(REPOSITORY, BarrierBucket(), keep_prereleases=20, dry_run=False, workers=4) == 0

    by_phase = {p: [e for e in events if e[0] == p] for p in ("preflight", "upload", "alias", "retire", "index", "delete")}
    assert len(by_phase["upload"]) == 9
    assert len(by_phase["alias"]) == 3
    assert len(by_phase["retire"]) == 1
    assert len(by_phase["index"]) == 1
    assert len(by_phase["delete"]) == 7

    # Strict phase barriers: every earlier phase ends before the next phase starts.
    assert max(e[3] for e in by_phase["preflight"]) <= min(e[2] for e in by_phase["upload"])
    assert max(e[3] for e in by_phase["upload"]) <= min(e[2] for e in by_phase["alias"])
    assert max(e[3] for e in by_phase["alias"]) <= min(e[2] for e in by_phase["retire"])
    assert max(e[3] for e in by_phase["retire"]) <= min(e[2] for e in by_phase["index"])
    assert max(e[3] for e in by_phase["index"]) <= min(e[2] for e in by_phase["delete"])

    # Concurrency actually ran, stayed bounded by workers=4, used unique temp paths, and cleaned them up.
    assert 2 <= max_active_uploads <= 4
    assert len(seen_temp_paths) == len(set(seen_temp_paths)) == 9
    assert all(not mirror.Path(p).exists() for p in seen_temp_paths)
    assert all(not d.exists() for d in temp_dirs)


def test_phase2_upload_failure_aborts_before_aliases_index_or_deletions_and_cleans_temp_files(monkeypatch):
    installers = (
        "Avibe_1.0.0_aarch64-apple-darwin.dmg",
        "Avibe_1.0.0_x86_64-apple-darwin.dmg",
        "Avibe_1.0.0_x86_64-pc-windows-msvc.exe",
    )
    item = github_release("v1.0.0", published_at="2026-01-02T00:00:00Z", assets=(*installers, "bad.tgz", "ok.tgz"))
    old_item = github_release("gh-v0.9.0rc1", published_at="2026-01-01T00:00:00Z", prerelease=True, assets=("old.tgz",))
    (old_release,) = releases(old_item)
    prior_index = mirror.render_index(REPOSITORY, [old_release])
    pins = {f"releases/v1.0.0/{a['name']}": a["digest"][7:] for a in item["assets"] if a["name"].startswith("Avibe_")}
    retired_bytes = json.dumps(pins).encode()
    objects = {
        mirror.INDEX_KEY: len(prior_index),
        mirror.RETIRED_KEY: len(retired_bytes),
        old_release.key(old_release.assets[0]): old_release.assets[0].size,
    }
    bucket = RecordingBucket(objects, prior_index)
    bucket.read = lambda key: prior_index if key == mirror.INDEX_KEY else retired_bytes
    seen_paths: list = []
    path_lock = threading.Lock()

    def failing_download(asset, destination):
        with path_lock:
            seen_paths.append(destination)
        destination.write_bytes(asset.name.encode())
        if asset.name == "bad.tgz":
            raise mirror.MirrorError("downloaded bytes do not match GitHub's digest")

    monkeypatch.setattr(mirror, "github_releases", lambda repo: [item])
    monkeypatch.setattr(mirror, "tag_commits", lambda repo: {"v1.0.0": "0" * 40})
    monkeypatch.setattr(mirror, "download", failing_download)

    with pytest.raises(mirror.MirrorError, match="do not match"):
        mirror.reconcile(REPOSITORY, bucket, keep_prereleases=20, dry_run=False, workers=4)

    # No aliases, no retired/index write, no deletions may run after an upload error.
    assert not any(w.startswith("latest/") for w in bucket.writes)
    assert mirror.RETIRED_KEY not in bucket.writes
    assert mirror.INDEX_KEY not in bucket.writes
    assert old_release.key(old_release.assets[0]) not in bucket.writes
    assert all(not p.exists() for p in seen_paths)


def test_phase3_alias_failure_aborts_before_retire_index_or_deletions(monkeypatch):
    installers = (
        "Avibe_1.0.0_aarch64-apple-darwin.dmg",
        "Avibe_1.0.0_x86_64-apple-darwin.dmg",
        "Avibe_1.0.0_x86_64-pc-windows-msvc.exe",
    )
    item = github_release("v1.0.0", published_at="2026-01-02T00:00:00Z", assets=installers)
    old_item = github_release("gh-v0.9.0rc1", published_at="2026-01-01T00:00:00Z", prerelease=True, assets=("old.tgz",))
    (old_release,) = releases(old_item)
    prior_index = mirror.render_index(REPOSITORY, [old_release])
    pins = {f"releases/v1.0.0/{a['name']}": a["digest"][7:] for a in item["assets"]}
    retired_bytes = json.dumps(pins).encode()
    objects = {
        mirror.INDEX_KEY: len(prior_index),
        mirror.RETIRED_KEY: len(retired_bytes),
        old_release.key(old_release.assets[0]): old_release.assets[0].size,
    }

    class FailingCopyBucket(RecordingBucket):
        def read(self, key):
            return prior_index if key == mirror.INDEX_KEY else retired_bytes

        def copy(self, source, key, **metadata):
            if key.endswith(".exe"):
                raise mirror.MirrorError("copy-object failed: HTTP 500")
            super().copy(source, key, **metadata)

    bucket = FailingCopyBucket(objects, prior_index)
    monkeypatch.setattr(mirror, "github_releases", lambda repo: [item])
    monkeypatch.setattr(mirror, "tag_commits", lambda repo: {"v1.0.0": "0" * 40})
    monkeypatch.setattr(mirror, "download", lambda asset, dest: dest.write_bytes(b""))

    with pytest.raises(mirror.MirrorError, match="copy-object failed"):
        mirror.reconcile(REPOSITORY, bucket, keep_prereleases=20, dry_run=False, workers=4)

    assert mirror.RETIRED_KEY not in bucket.writes
    assert mirror.INDEX_KEY not in bucket.writes
    assert old_release.key(old_release.assets[0]) not in bucket.writes


def test_phase1_concurrent_preflight_head_failure_aborts_with_zero_writes(monkeypatch):
    # One unindexed existing object (valid digest) + one unindexed retiring object (invalid digest)
    # plus a new asset waiting to upload: Phase 1 must fail closed with zero downloads or writes.
    new_item = github_release("v3.2.7", published_at="2026-01-02T00:00:00Z", assets=("existing.tgz", "new.tgz"))
    (new_release,) = releases(new_item)
    existing_asset = next(a for a in new_release.assets if a.name == "existing.tgz")
    objects = {
        new_release.key(existing_asset): existing_asset.size,
        "releases/gh-v3.2.6rc1/orphan.tgz": 10,
    }
    bucket = RecordingBucket(objects, None)
    bucket.sha256 = lambda key: existing_asset.sha256 if key == new_release.key(existing_asset) else "not-hex"
    downloaded = []
    monkeypatch.setattr(mirror, "github_releases", lambda repo: [new_item])
    monkeypatch.setattr(mirror, "tag_commits", lambda repo: {"v3.2.7": "0" * 40})
    monkeypatch.setattr(mirror, "download", lambda asset, dest: downloaded.append(asset.name))

    with pytest.raises(mirror.MirrorError, match="MissingOrInvalidMirrorDigest: releases/gh-v3.2.6rc1/orphan.tgz"):
        mirror.reconcile(REPOSITORY, bucket, keep_prereleases=20, dry_run=False, workers=4)

    assert downloaded == []
    assert bucket.writes == []


def test_workers_one_fallback_is_deterministic_and_invalid_workers_rejected(monkeypatch):
    with pytest.raises(SystemExit) as exc_info:
        mirror.main(["--bucket", "avibe", "--endpoint-url", "https://r2.invalid", "--workers", "0"])
    assert exc_info.value.code == 2

    with pytest.raises(ValueError, match="workers must be >= 1"):
        mirror.reconcile(REPOSITORY, RecordingBucket({}, None), keep_prereleases=20, dry_run=True, workers=0)

    seen = []

    def fake_reconcile(repository, bucket, *, keep_prereleases, dry_run, workers=mirror.DEFAULT_WORKERS):
        seen.append((repository, workers))
        return 0

    monkeypatch.setattr(mirror, "reconcile", fake_reconcile)
    # Duplicate --repository arguments are deduplicated so a root never races itself.
    assert mirror.main([
        "--repository", REPOSITORY, "--repository", REPOSITORY, "--repository", "avibe-bot/askill",
        "--bucket", "avibe", "--endpoint-url", "https://r2.invalid", "--workers", "1",
    ]) == 0
    assert seen == [(REPOSITORY, 1), ("avibe-bot/askill", 1)]


def test_parallel_mirror_achieves_major_speedup_with_bounded_concurrency(monkeypatch):
    """Simulate the rc11 workload (6 repos, 10 uploads + 25 deletions) to verify speedup & cap."""
    upload_names = tuple(f"asset-{i:02d}.tgz" for i in range(10))
    delete_names = tuple(f"old-{i:02d}.tgz" for i in range(25))
    avibe_new = github_release("gh-v3.2.12rc11", published_at="2026-12-09T00:00:00Z", prerelease=True, assets=upload_names)
    avibe_old = github_release("gh-v3.2.12rc1", published_at="2026-11-01T00:00:00Z", prerelease=True, assets=delete_names)
    (old_rel,) = releases(avibe_old)
    old_index = mirror.render_index(REPOSITORY, [old_rel])

    repo_items = {REPOSITORY: [avibe_new]}
    for repo in mirror.REPOSITORIES:
        if repo == REPOSITORY:
            continue
        if repo in mirror.PINNED_BY_MANIFEST:
            manifest = json.loads(mirror.PINNED_BY_MANIFEST[repo].read_text(encoding="utf-8"))
            tag = manifest["release_tag"]
            item = github_release(tag, published_at="2026-07-01T00:00:00Z", assets=(), repository=repo)
            for archive in manifest["archives"].values():
                item["assets"].append({
                    "name": archive["name"],
                    "size": archive["size"],
                    "digest": f"sha256:{archive['sha256']}",
                    "content_type": "application/gzip",
                    "browser_download_url": archive["url"],
                })
            repo_items[repo] = [item]
        else:
            repo_items[repo] = [
                github_release("v1.0.0", published_at="2026-01-01T00:00:00Z", assets=("pkg.tgz",), repository=repo)
            ]

    def run_workload(workers: int) -> tuple[float, int, int]:
        inflight = 0
        max_inflight = 0
        list_calls = 0
        lock = threading.Lock()
        blobs: dict[str, bytes] = {mirror.INDEX_KEY: old_index}
        digests: dict[str, str] = {}
        for asset in old_rel.assets:
            blobs[old_rel.key(asset)] = b"x" * asset.size
            digests[old_rel.key(asset)] = asset.sha256
        for repo, items in repo_items.items():
            if repo == REPOSITORY:
                continue
            if repo == mirror.NODE_REPOSITORY:
                rel = mirror.node_distribution(mirror.PINNED_BY_MANIFEST[repo])
            else:
                (rel,) = releases(*items, repository=repo)
            blobs[mirror.index_key(repo)] = mirror.render_index(repo, [rel])
            for asset in rel.assets:
                blobs[rel.key(asset)] = b"x" * asset.size
                digests[rel.key(asset)] = asset.sha256

        def timed_io(delay: float) -> None:
            nonlocal inflight, max_inflight
            with lock:
                inflight += 1
                max_inflight = max(max_inflight, inflight)
            try:
                time.sleep(delay)
            finally:
                with lock:
                    inflight -= 1

        class TimedBucket:
            def objects(self):
                nonlocal list_calls
                with lock:
                    list_calls += 1
                timed_io(0.015)
                return {k: len(v) for k, v in blobs.items()}

            def read(self, key):
                timed_io(0.01)
                return blobs[key]

            def sha256(self, key):
                timed_io(0.01)
                return digests.get(key)

            def put(self, key, path, **metadata):
                timed_io(0.02 if "/releases/" in key or key.startswith("releases/") else 0.01)
                body = path.read_bytes()
                with lock:
                    blobs[key] = body
                    digests[key] = metadata["sha256"]

            def copy(self, source, key, **metadata):
                timed_io(0.01)

            def delete(self, key):
                timed_io(0.01)
                with lock:
                    del blobs[key]

        monkeypatch.setattr(mirror, "Bucket", lambda name, endpoint_url: TimedBucket())
        monkeypatch.setattr(mirror, "github_releases", lambda repo: (timed_io(0.015), repo_items[repo])[1])
        monkeypatch.setattr(
            mirror, "tag_commits",
            lambda repo: (timed_io(0.01), {i["tag_name"]: "0" * 40 for i in repo_items[repo]})[1],
        )
        monkeypatch.setattr(mirror, "download", lambda asset, dest: dest.write_bytes(b"x"))

        t0 = time.monotonic()
        rc = mirror.main([
            "--bucket", "avibe", "--endpoint-url", "https://r2.invalid", "--workers", str(workers),
        ])
        elapsed = time.monotonic() - t0
        assert rc == 0
        return elapsed, max_inflight, list_calls

    serial_elapsed, serial_max, serial_lists = run_workload(workers=1)
    parallel_elapsed, parallel_max, parallel_lists = run_workload(workers=8)

    assert serial_max == 1
    assert serial_lists == 1
    assert parallel_lists == 1
    assert 2 <= parallel_max <= 8
    assert parallel_elapsed < serial_elapsed / 3.0


def _android_github_release(
    tag, *, published_at, apk_bytes=None, sidecar_bytes=None, extra_assets=(),
    body="<!-- avibe:update-notification=none -->\n<!-- vibe-remote:update-notification=none -->\n",
):
    version = tag.removeprefix("android-v")
    apk = f"Avibe_{version}_android.apk"
    sha = f"{apk}.sha256"
    apk_data = apk.encode() if apk_bytes is None else apk_bytes
    apk_digest = hashlib.sha256(apk_data).hexdigest()
    sha_data = f"{apk_digest}  {apk}\n".encode("ascii") if sidecar_bytes is None else sidecar_bytes
    files = {apk: apk_data, sha: sha_data}
    for name in extra_assets:
        files[name] = name.encode()
    item = {
        "tag_name": tag,
        "draft": False,
        "prerelease": True,
        "published_at": published_at,
        "body": body,
        "assets": [
            {
                "name": name,
                "size": len(data),
                "digest": f"sha256:{hashlib.sha256(data).hexdigest()}",
                "content_type": "application/octet-stream",
                "browser_download_url": (
                    f"https://github.com/{REPOSITORY}/releases/download/{tag}/{name.replace('+', '%2B')}"
                ),
            }
            for name, data in files.items()
        ],
    }
    return item, files


def _write_fake_android_tools(
    tools_dir,
    *,
    package_id="bot.avibe.android",
    version_name="0.1.0",
    version_code="1",
    debuggable=False,
    cert_sha256=None,
    v2_verified=True,
    zipalign_rc=0,
):
    from scripts import android_apk_verify

    cert = android_apk_verify.ANDROID_RELEASE_CERT_SHA256 if cert_sha256 is None else cert_sha256
    tools_dir.mkdir(parents=True, exist_ok=True)
    badging = (
        f"package: name='{package_id}' versionCode='{version_code}' versionName='{version_name}'\n"
        + ("application-debuggable\n" if debuggable else "")
    )
    aapt = tools_dir / "aapt"
    aapt.write_text(f"#!/usr/bin/env bash\ncat <<'EOF'\n{badging}EOF\n", encoding="utf-8")
    aapt.chmod(0o755)
    zipalign = tools_dir / "zipalign"
    zipalign.write_text(f"#!/usr/bin/env bash\nexit {zipalign_rc}\n", encoding="utf-8")
    zipalign.chmod(0o755)
    report = (
        "Verifies\n"
        f"Verified using v2 scheme (APK Signature Scheme v2): {'true' if v2_verified else 'false'}\n"
        "Number of signers: 1\n"
        "Signer #1 certificate DN: CN=Avibe Release, O=Avibe\n"
        f"Signer #1 certificate SHA-256 digest: {cert}\n"
    )
    apksigner = tools_dir / "apksigner"
    apksigner.write_text(f"#!/usr/bin/env bash\ncat <<'EOF'\n{report}EOF\n", encoding="utf-8")
    apksigner.chmod(0o755)


def test_android_release_mirrors_as_object_only_and_updates_latest_android_aliases(monkeypatch, tmp_path):
    tag = "android-v0.1.0-1"
    apk = "Avibe_0.1.0-1_android.apk"
    sha = "Avibe_0.1.0-1_android.apk.sha256"
    desktop_installers = (
        "Avibe_1.0.0_aarch64-apple-darwin.dmg",
        "Avibe_1.0.0_x86_64-apple-darwin.dmg",
        "Avibe_1.0.0_x86_64-pc-windows-msvc.exe",
    )
    android_item, android_files = _android_github_release(
        tag, published_at="2026-01-03T00:00:00Z", extra_assets=("Avibe_0.1.0-1_android-debug.apk",),
    )
    items = [
        github_release("v1.0.0", published_at="2026-01-01T00:00:00Z", assets=desktop_installers),
        github_release("gh-v1.0.1rc1", published_at="2026-01-02T00:00:00Z", prerelease=True),
        android_item,
    ]
    tools = tmp_path / "build-tools"
    _write_fake_android_tools(tools, version_name="0.1.0", version_code="1")
    monkeypatch.setenv("ANDROID_BUILD_TOOLS_DIR", str(tools))

    puts = {}
    copies = {}
    desktop_pins = {
        f"releases/v1.0.0/{a['name']}": a["digest"][7:]
        for a in items[0]["assets"]
    }
    retired_bytes = json.dumps(desktop_pins).encode()

    def s3api(*args):
        op = args[0]
        if op == "list-objects-v2":
            return json.dumps({"Contents": [{"Key": mirror.RETIRED_KEY, "Size": len(retired_bytes)}]})
        if op == "get-object":
            dest = mirror.Path(args[args.index("--key") + 2])
            dest.write_bytes(retired_bytes)
            return ""
        if op == "put-object":
            key = args[args.index("--key") + 1]
            puts[key] = args
            return ""
        if op == "copy-object":
            key = args[args.index("--key") + 1]
            copies[key] = args
            return ""
        raise AssertionError(f"unexpected s3api call: {args}")

    monkeypatch.setattr(mirror, "github_releases", lambda repo: items)
    monkeypatch.setattr(mirror, "tag_commits", lambda repo: {item["tag_name"]: "0" * 40 for item in items})
    monkeypatch.setattr(
        mirror,
        "download",
        lambda asset, dest: dest.write_bytes(android_files.get(asset.name, asset.name.encode())),
    )

    bucket = mirror.Bucket("avibe", "https://r2.invalid")
    monkeypatch.setattr(bucket, "_s3api", s3api)
    # keep_prereleases=1: the Android prerelease must not evict gh-v1.0.1rc1.
    assert mirror.reconcile(REPOSITORY, bucket, keep_prereleases=1, dry_run=False) == 0

    # Extra unpinned debug APK on an Android release is withheld.
    assert f"releases/{tag}/Avibe_0.1.0-1_android-debug.apk" not in puts
    apk_put = puts[f"releases/{tag}/{apk}"]
    assert apk_put[apk_put.index("--content-type") + 1] == "application/vnd.android.package-archive"
    assert apk_put[apk_put.index("--cache-control") + 1] == mirror.IMMUTABLE_CACHE_CONTROL
    assert apk_put[apk_put.index("--content-disposition") + 1] == "attachment"

    sha_put = puts[f"releases/{tag}/{sha}"]
    assert sha_put[sha_put.index("--content-type") + 1] == "text/plain"
    assert sha_put[sha_put.index("--cache-control") + 1] == mirror.IMMUTABLE_CACHE_CONTROL

    # Only exact APK + .sha256 receive latest/ aliases; extra APK-like names do not.
    assert set(copies) == {
        "latest/Avibe_aarch64-apple-darwin.dmg",
        "latest/Avibe_x86_64-apple-darwin.dmg",
        "latest/Avibe_x86_64-pc-windows-msvc.exe",
        "latest/Avibe_android.apk",
        "latest/Avibe_android.apk.sha256",
    }
    apk_copy = copies["latest/Avibe_android.apk"]
    assert apk_copy[apk_copy.index("--copy-source") + 1] == f"avibe/releases/{tag}/{apk}"
    assert apk_copy[apk_copy.index("--content-type") + 1] == "application/vnd.android.package-archive"
    assert apk_copy[apk_copy.index("--cache-control") + 1] == mirror.MUTABLE_CACHE_CONTROL
    assert apk_copy[apk_copy.index("--content-disposition") + 1] == f'attachment; filename="{apk}"'

    sha_copy = copies["latest/Avibe_android.apk.sha256"]
    assert sha_copy[sha_copy.index("--copy-source") + 1] == f"avibe/releases/{tag}/{sha}"
    assert sha_copy[sha_copy.index("--content-type") + 1] == "text/plain"
    assert sha_copy[sha_copy.index("--cache-control") + 1] == mirror.MUTABLE_CACHE_CONTROL
    assert sha_copy[sha_copy.index("--content-disposition") + 1] == f'attachment; filename="{sha}"'

    # Android releases never enter index/releases.json; gh-v1.0.1rc1 stays in its RC slot.
    parsed = releases(*items)
    selected = mirror.select(parsed, keep_prereleases=1)
    assert [r["tag"] for r in json.loads(mirror.render_index(REPOSITORY, selected))["releases"]] == [
        "gh-v1.0.1rc1", "v1.0.0",
    ]


def test_latest_android_selects_highest_semver_then_version_code_independently_of_desktop():
    desktop_targets = ("aarch64-apple-darwin.dmg", "x86_64-apple-darwin.dmg", "x86_64-pc-windows-msvc.exe")
    r010_2, _ = _android_github_release("android-v0.1.0-2", published_at="2026-12-24T00:00:00Z")
    r010_10, _ = _android_github_release("android-v0.1.0-10", published_at="2026-12-21T00:00:00Z")
    # Newer Android release with mismatched sidecar content must be skipped.
    r015_bad_sidecar, _ = _android_github_release(
        "android-v0.1.5-11", published_at="2026-12-24T12:00:00Z",
        sidecar_bytes=f"{'0' * 64}  Avibe_0.1.5-11_android.apk\n".encode("ascii"),
    )
    selected = releases(
        github_release(
            "v3.2.15", published_at="2026-12-20T00:00:00Z",
            assets=(*(f"Avibe_3.2.15_{t}" for t in desktop_targets), *updater_assets("3.2.15")),
        ),
        r010_2,
        r010_10,
        r015_bad_sidecar,
        # Incomplete newer Android release (missing .sha256) must not split the latest pair.
        github_release(
            "android-v0.2.0-12", published_at="2026-12-25T00:00:00Z", prerelease=True,
            assets=("Avibe_0.2.0-12_android.apk",),
        ),
    )

    aliases = mirror.latest_installers(selected)
    assert aliases["latest/Avibe_android.apk"][0] == "releases/android-v0.1.0-10/Avibe_0.1.0-10_android.apk"
    assert aliases["latest/Avibe_android.apk.sha256"][0] == "releases/android-v0.1.0-10/Avibe_0.1.0-10_android.apk.sha256"
    assert aliases["latest/Avibe_aarch64-apple-darwin.dmg"][0] == "releases/v3.2.15/Avibe_3.2.15_aarch64-apple-darwin.dmg"

    # Once 0.2.0-12 ships both canonical assets, SemVer 0.2.0 > 0.1.0 wins.
    r020_12, _ = _android_github_release("android-v0.2.0-12", published_at="2026-12-25T00:00:00Z")
    aliases_020 = mirror.latest_installers(releases(r010_10, r020_12))
    assert set(aliases_020) == {"latest/Avibe_android.apk", "latest/Avibe_android.apk.sha256"}
    assert aliases_020["latest/Avibe_android.apk"][0] == "releases/android-v0.2.0-12/Avibe_0.2.0-12_android.apk"
    assert aliases_020["latest/Avibe_android.apk.sha256"][0] == "releases/android-v0.2.0-12/Avibe_0.2.0-12_android.apk.sha256"


def test_android_release_objects_are_immutable_and_idempotent_across_reconciles(mirror_cycle, capsys, monkeypatch, tmp_path):
    run, items, writes, blobs, digests = mirror_cycle
    apk = "Avibe_0.1.0-1_android.apk"
    sha = "Avibe_0.1.0-1_android.apk.sha256"
    android, android_files = _android_github_release("android-v0.1.0-1", published_at="2026-12-25T00:00:00Z")
    tools = tmp_path / "build-tools"
    _write_fake_android_tools(tools, version_name="0.1.0", version_code="1")
    monkeypatch.setenv("ANDROID_BUILD_TOOLS_DIR", str(tools))
    monkeypatch.setattr(
        mirror,
        "download_to_path",
        lambda req, dest, **kwargs: dest.write_bytes(
            android_files.get(req.full_url.rsplit("/", 1)[1], req.full_url.rsplit("/", 1)[1].encode())
        ),
    )

    items.extend([github_release("v1.0.0", published_at="2026-01-01T00:00:00Z"), android])
    assert run() == 0
    assert {f"releases/android-v0.1.0-1/{apk}", f"releases/android-v0.1.0-1/{sha}"} <= set(writes)
    assert {"latest/Avibe_android.apk", "latest/Avibe_android.apk.sha256"} <= set(writes)
    assert [r["tag"] for r in json.loads(blobs[mirror.INDEX_KEY])["releases"]] == ["v1.0.0"]
    # Second reconcile with unchanged GitHub state is a complete no-op (and needs no tools).
    monkeypatch.delenv("ANDROID_BUILD_TOOLS_DIR", raising=False)
    monkeypatch.delenv("ANDROID_HOME", raising=False)
    assert run() == 0 and writes == []
    assert blobs["latest/Avibe_android.apk"] == android_files[apk]
    assert blobs["latest/Avibe_android.apk.sha256"] == android_files[sha]

    # Mutating an already-mirrored Android APK upstream must fail closed without writing.
    android["assets"][0]["digest"] = "sha256:" + "1" * 64
    assert run() == 1 and writes == []
    assert f"AssetDigestMismatch: android-v0.1.0-1/{apk}" in capsys.readouterr().err
    assert blobs[f"releases/android-v0.1.0-1/{apk}"] == android_files[apk]

    # Removing the Android release retires its digests and clears the stale Android latest/ aliases.
    items.remove(android)
    assert run() == 0
    assert mirror.RETIRED_KEY in writes
    assert "latest/Avibe_android.apk" not in blobs
    assert "latest/Avibe_android.apk.sha256" not in blobs
    # Recreating the same tag with different APK bytes is still rejected via retired digests.
    items.append(android)
    assert run() == 1 and writes == []
    assert f"AssetDigestMismatch: android-v0.1.0-1/{apk}" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("fault", "tool_kwargs", "sidecar_override"),
    [
        ("wrong-signer", {"cert_sha256": "b" * 64}, None),
        ("no-v2-sig", {"v2_verified": False}, None),
        ("wrong-package", {"package_id": "bot.avibe.android.debug"}, None),
        ("debuggable", {"debuggable": True}, None),
        ("wrong-version-name", {"version_name": "0.1.0"}, None),
        ("wrong-version-code", {"version_code": "1"}, None),
        ("unaligned", {"zipalign_rc": 1}, None),
        ("bad-sidecar-digest", {}, f"{'0' * 64}  Avibe_9.9.9-99_android.apk\n".encode("ascii")),
        ("bad-sidecar-filename", {}, b"not-a-canonical-sidecar\n"),
        ("missing-tools", None, None),
    ],
)
def test_mirror_rejects_unverified_or_forged_android_release_and_preserves_latest(
    mirror_cycle, capsys, monkeypatch, tmp_path, fault, tool_kwargs, sidecar_override,
):
    run, items, writes, blobs, digests = mirror_cycle
    legit, legit_files = _android_github_release("android-v0.1.0-1", published_at="2026-12-20T00:00:00Z")
    forged, forged_files = _android_github_release(
        "android-v9.9.9-99",
        published_at="2026-12-25T00:00:00Z",
        apk_bytes=b"forged-apk-bytes",
        sidecar_bytes=sidecar_override,
    )
    all_files = {**legit_files, **forged_files}
    monkeypatch.setattr(
        mirror,
        "download_to_path",
        lambda req, dest, **kwargs: dest.write_bytes(
            all_files.get(req.full_url.rsplit("/", 1)[1], req.full_url.rsplit("/", 1)[1].encode())
        ),
    )

    # First mirror a genuine signed Android release.
    good_tools = tmp_path / "good-tools"
    _write_fake_android_tools(good_tools, version_name="0.1.0", version_code="1")
    monkeypatch.setenv("ANDROID_BUILD_TOOLS_DIR", str(good_tools))
    items.extend([github_release("v1.0.0", published_at="2026-01-01T00:00:00Z"), legit])
    assert run() == 0
    assert blobs["latest/Avibe_android.apk"] == legit_files["Avibe_0.1.0-1_android.apk"]

    # Now an attacker or misconfigured publisher attaches a higher android-v9.9.9-99 tag.
    if tool_kwargs is None:
        monkeypatch.delenv("ANDROID_BUILD_TOOLS_DIR", raising=False)
        monkeypatch.delenv("ANDROID_HOME", raising=False)
        monkeypatch.delenv("ANDROID_SDK_ROOT", raising=False)
    else:
        bad_tools = tmp_path / f"bad-tools-{fault}"
        _write_fake_android_tools(
            bad_tools,
            **({"version_name": "9.9.9", "version_code": "99"} | tool_kwargs),
        )
        monkeypatch.setenv("ANDROID_BUILD_TOOLS_DIR", str(bad_tools))

    items.append(forged)
    assert run() == 1
    # Forged assets are never uploaded, pinned, or promoted to latest/.
    assert "releases/android-v9.9.9-99/Avibe_9.9.9-99_android.apk" not in blobs
    assert "releases/android-v9.9.9-99/Avibe_9.9.9-99_android.apk.sha256" not in blobs
    assert blobs["latest/Avibe_android.apk"] == legit_files["Avibe_0.1.0-1_android.apk"]
    assert blobs["latest/Avibe_android.apk.sha256"] == legit_files["Avibe_0.1.0-1_android.apk.sha256"]
    assert "withheld Android release android-v9.9.9-99" in capsys.readouterr().err


@pytest.mark.parametrize("failure_mode", ["timeout", "oserror"])
def test_android_verifier_failure_withholds_android_without_blocking_unrelated_releases(
    mirror_cycle, capsys, monkeypatch, tmp_path, failure_mode,
):
    import subprocess as sp

    run, items, writes, blobs, _ = mirror_cycle
    legit, legit_files = _android_github_release("android-v0.1.0-1", published_at="2026-12-20T00:00:00Z")
    hung, hung_files = _android_github_release("android-v9.9.9-99", published_at="2026-12-25T00:00:00Z")
    all_files = {**legit_files, **hung_files}
    monkeypatch.setattr(
        mirror,
        "download_to_path",
        lambda req, dest, **kwargs: dest.write_bytes(
            all_files.get(req.full_url.rsplit("/", 1)[1], req.full_url.rsplit("/", 1)[1].encode())
        ),
    )

    tools = tmp_path / "build-tools"
    _write_fake_android_tools(tools, version_name="0.1.0", version_code="1")
    monkeypatch.setenv("ANDROID_BUILD_TOOLS_DIR", str(tools))
    items.extend([github_release("v1.0.0", published_at="2026-01-01T00:00:00Z"), legit])
    assert run() == 0

    # Prime admission module and inject either a verifier TimeoutExpired or a file OSError.
    policy = mirror._android_admission_policy()
    verify_ns = policy.__globals__["_verify"]
    real_run = sp.run

    if failure_mode == "timeout":
        def timed_out_run(command, *args, **kwargs):
            if command and str(command[0]).endswith("apksigner"):
                raise sp.TimeoutExpired(command, 120)
            return real_run(command, *args, **kwargs)

        monkeypatch.setattr(verify_ns["subprocess"], "run", timed_out_run)
        expected_err = "timed out after 120s"
    else:
        def failing_hash(_path):
            raise OSError("disk read error")

        monkeypatch.setitem(verify_ns["verify_signed_apk"].__globals__, "file_hash", failing_hash)
        expected_err = "disk read error"
    _write_fake_android_tools(tools, version_name="9.9.9", version_code="99")

    new_core = github_release(
        "v1.1.0", published_at="2026-12-25T01:00:00Z", assets=("avibe_os-1.1.0-py3-none-any.whl",),
    )
    items.extend([new_core, hung])
    assert run() == 1
    # Unrelated Desktop/CLI release still uploaded and published in index/releases.json.
    assert "releases/v1.1.0/avibe_os-1.1.0-py3-none-any.whl" in blobs
    assert [r["tag"] for r in json.loads(blobs[mirror.INDEX_KEY])["releases"]] == ["v1.1.0", "v1.0.0"]
    # Failed Android release is withheld without altering latest/.
    assert "releases/android-v9.9.9-99/Avibe_9.9.9-99_android.apk" not in blobs
    assert blobs["latest/Avibe_android.apk"] == legit_files["Avibe_0.1.0-1_android.apk"]
    err = capsys.readouterr().err
    assert expected_err in err
    assert "withheld Android release android-v9.9.9-99" in err


@pytest.mark.parametrize("mode", ["unset-home", "missing-sdkmanager", "failing-sdkmanager", "preinstalled"])
def test_release_mirror_android_tools_setup_degrades_gracefully_without_blocking_other_mirrors(tmp_path, mode):
    import os
    import subprocess as sp

    wf = workflow("release-mirror.yml")
    step = next(
        s for s in wf["jobs"]["mirror"]["steps"] if s.get("name") == "Ensure Android APK verification tools"
    )
    assert step.get("timeout-minutes") == 5
    assert step.get("continue-on-error") is True
    github_env = tmp_path / "github.env"
    github_path = tmp_path / "github.path"
    github_env.write_text("", encoding="utf-8")
    github_path.write_text("", encoding="utf-8")
    env = {
        "PATH": os.environ["PATH"],
        "GITHUB_ENV": str(github_env),
        "GITHUB_PATH": str(github_path),
    }
    if mode != "unset-home":
        sdk = tmp_path / "android-sdk"
        sdk.mkdir()
        env["ANDROID_HOME"] = str(sdk)
        if mode == "failing-sdkmanager":
            sdkmanager = sdk / "cmdline-tools/latest/bin/sdkmanager"
            sdkmanager.parent.mkdir(parents=True)
            sdkmanager.write_text("#!/usr/bin/env bash\nexit 1\n", encoding="utf-8")
            sdkmanager.chmod(0o755)
        elif mode == "preinstalled":
            _write_fake_android_tools(sdk / "build-tools/35.0.0")

    result = sp.run(
        ["bash", "--noprofile", "--norc", "-c", step["run"]],
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    exported = github_env.read_text(encoding="utf-8")
    if mode == "preinstalled":
        assert f"ANDROID_BUILD_TOOLS_DIR={tmp_path / 'android-sdk' / 'build-tools' / '35.0.0'}" in exported
        assert "::warning::" not in result.stdout
    else:
        assert "ANDROID_BUILD_TOOLS_DIR=" not in exported
        assert "::warning::" in result.stdout


def test_release_mirror_workflow_triggers_only_for_successful_android_dispatches():
    from tests.test_release_verification import _workflow_value

    wf = workflow("release-mirror.yml")
    triggers = wf[True]["workflow_run"]["workflows"]
    assert "Android release APK" in triggers
    condition = wf["jobs"]["mirror"]["if"]
    base = {
        "github.repository": "avibe-bot/avibe",
        "github.event_name": "workflow_run",
        "github.event.workflow.path": ".github/workflows/android-release.yml",
        "github.event.workflow_run.display_title": "Android release APK",
    }
    assert _workflow_value(condition, {**base, "github.event.workflow_run.event": "workflow_dispatch",
                                       "github.event.workflow_run.conclusion": "success"}) is True
    assert _workflow_value(condition, {**base, "github.event.workflow_run.event": "pull_request",
                                       "github.event.workflow_run.conclusion": "success"}) is False
    assert _workflow_value(condition, {**base, "github.event.workflow_run.event": "workflow_dispatch",
                                       "github.event.workflow_run.conclusion": "failure"}) is False
    assert _workflow_value(condition, {**base, "github.event.workflow_run.event": "workflow_dispatch",
                                       "github.event.workflow_run.conclusion": "cancelled"}) is False


def test_android_release_tags_are_ignored_by_update_and_release_selectors():
    from core import update_checker
    from scripts import release_package_version
    from vibe import upgrade

    android_release = {
        "tag_name": "android-v0.1.0-1",
        "draft": False,
        "prerelease": True,
        "body": "<!-- avibe:update-notification=none -->\n<!-- vibe-remote:update-notification=none -->\n",
    }
    stable_release = {"tag_name": "v3.2.15", "draft": False, "prerelease": False, "body": "Notes"}
    assert release_package_version.official_stable_version_key("android-v0.1.0-1") is None
    assert release_package_version.latest_official_release([android_release, stable_release]) == stable_release
    assert update_checker._parse_update_notification_policy(android_release["body"]) == (
        update_checker.UPDATE_NOTIFICATION_POLICY_NONE
    )
    index = {
        "schema_version": 1,
        "repository": "avibe-bot/avibe",
        "releases": [{"tag": "android-v0.1.0-1", "prerelease": True, "assets": []}],
    }
    assert upgrade.select_latest_prerelease(index, upgrade.DEFAULT_RELEASE_INDEX_URL) is None
