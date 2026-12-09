from __future__ import annotations

import hashlib
import json
import re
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
        assert bucket.writes == [*(f"releases/{tag}/{name}" for name in sorted(assets)), mirror.INDEX_KEY]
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

    def reconcile(repository, bucket, *, keep_prereleases, dry_run):
        reconciled.append(repository)
        if repository == "avibe-bot/askill":
            raise mirror.MirrorError("gh api failed: HTTP 403")
        return 0

    monkeypatch.setattr(mirror, "reconcile", reconcile)

    assert mirror.main(["--bucket", "avibe", "--endpoint-url", "https://r2.invalid"]) == 1
    assert reconciled == list(mirror.REPOSITORIES)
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
    assert bucket.writes == [
        *(f"ripgrep/releases/{tag}/{name}" for name in sorted([*archives, "ripgrep.deb"])),
        "ripgrep/index/releases.json",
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
    assert bucket.writes == [
        source,
        "releases/v1.0.0/Avibe_1.0.0_x86_64-apple-darwin.dmg",
        "releases/v1.0.0/Avibe_1.0.0_x86_64-pc-windows-msvc.exe",
        "latest/Avibe_aarch64-apple-darwin.dmg",
        "latest/Avibe_x86_64-apple-darwin.dmg",
        "latest/Avibe_x86_64-pc-windows-msvc.exe",
        "index/releases.json",
        "latest/Avibe_obsolete.exe",
    ]
    assert [copied for copied, _ in bucket.copies] == [
        source,
        "releases/v1.0.0/Avibe_1.0.0_x86_64-apple-darwin.dmg",
        "releases/v1.0.0/Avibe_1.0.0_x86_64-pc-windows-msvc.exe",
    ]
    metadata = bucket.copies[0][1]
    assert metadata["cache_control"] == "public, max-age=60"
    assert metadata["content_disposition"] == 'attachment; filename="Avibe_1.0.0_aarch64-apple-darwin.dmg"'
    assert metadata["sha256"] == hashlib.sha256(b"Avibe_1.0.0_aarch64-apple-darwin.dmg").hexdigest()


class RecordingBucket:
    def __init__(self, objects, index):
        self._objects, self._index, self.writes, self.copies = objects, index, [], []

    def objects(self):
        return dict(self._objects)

    def read(self, key):
        return self._index

    def put(self, key, path, **metadata):
        self.writes.append(key)

    def copy(self, source, key, **metadata):
        self.writes.append(key)
        self.copies.append((source, metadata))

    def sha256(self, key):
        return None

    def delete(self, key):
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
            super().put(key, path, **metadata)
            blobs[key], digests[key] = path.read_bytes(), metadata["sha256"]

        def delete(self, key):
            super().delete(key)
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
        url = f"https://github.com/{repository}/releases/download/{tag}/{archive['name']}"
        # The mirror holds only the pinned release, so every archive must come from it.
        assert archive["url"] == url
        assert dependency_network.download_sources(url) == [
            f"https://dl.avibe.bot/{mirror.REPOSITORIES[repository]}releases/{tag}/{archive['name']}",
            url,
        ]


def test_the_mirror_never_writes_or_deletes_the_signed_engine_channel_index(monkeypatch, tmp_path):
    """MH-ENGINE-CHANNEL-008: the engine channel index has its own writer (scripts/model_hub_engine_channel.py).
    A mirror run that copied or deleted it could put back an older signed index or drop a
    withdrawal, so no plan names it and the bucket client refuses it outright."""
    from scripts import model_hub_engine_channel

    channel_key = model_hub_engine_channel.INDEX_KEY
    assert mirror.RESERVED_KEYS == {channel_key}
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
