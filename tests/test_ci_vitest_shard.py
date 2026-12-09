"""Soundness and balance contracts for duration-weighted Vitest LPT sharding."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import subprocess

import pytest

ROOT = Path(__file__).resolve().parents[1]
UI_ROOT = ROOT / "ui"
SHARD_SCRIPT = UI_ROOT / "scripts/ci_vitest_shard.mjs"
WEIGHTS_FILE = UI_ROOT / "scripts/ci_vitest_weights.json"
INCLUDE_RE = re.compile(r"\.(?:test|spec)\.[cm]?[jt]sx?$")


def _expected_ui_test_files(ui_root: Path) -> list[str]:
    discovered: list[str] = []
    for dirpath, dirnames, filenames in os.walk(ui_root):
        rel_dir = Path(dirpath).relative_to(ui_root)
        dirnames[:] = [
            d
            for d in sorted(dirnames)
            if d not in {"node_modules", ".git"} and not (rel_dir == Path(".") and d == "e2e")
        ]
        for filename in sorted(filenames):
            if INCLUDE_RE.search(filename):
                discovered.append((rel_dir / filename).as_posix())
    return sorted(discovered)


def _run_shard_cli(*args: str, cwd: Path = UI_ROOT) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["node", str(SHARD_SCRIPT), *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )


def test_real_ui_vitest_shards_form_exact_balanced_partition() -> None:
    expected = _expected_ui_test_files(UI_ROOT)
    assert len(expected) >= 500

    shard_plans = []
    shard_sets: list[set[str]] = []
    for shard in (1, 2, 3):
        result = _run_shard_cli("--shard", str(shard), "--total", "3", "--plan", "--json")
        assert result.returncode == 0, result.stderr
        payload = json.loads(result.stdout)
        assert payload["shard"] == shard
        assert payload["total"] == 3
        assert payload["total_files"] == len(expected)
        files = payload["files"]
        assert files, f"Shard {shard}/3 must not be empty"
        assert len(files) == len(set(files))
        assert not any(f.startswith(("e2e/", "node_modules/")) for f in files)
        shard_plans.append(payload)
        shard_sets.append(set(files))

    # Pairwise disjoint and union equals exact discovered set.
    for i in range(len(shard_sets)):
        for j in range(i + 1, len(shard_sets)):
            overlap = shard_sets[i] & shard_sets[j]
            assert not overlap, f"Shards {i + 1} and {j + 1} overlap: {sorted(overlap)[:5]}"
    assert set().union(*shard_sets) == set(expected)

    # LPT balance: effective and raw test-duration estimates are tightly balanced.
    eff = [plan["estimated_effective_ms"] for plan in shard_plans]
    raw = [plan["estimated_raw_ms"] for plan in shard_plans]
    assert (max(eff) - min(eff)) / max(eff) < 0.05, eff
    assert (max(raw) - min(raw)) / max(raw) < 0.05, raw

    # Substring-colliding pairs must stay in the same shard so Vitest's
    # substring CLI filter never runs any file on two shards.
    for ts_file, tsx_file in (
        (
            "src/components/settings/SettingsDependenciesPage.test.ts",
            "src/components/settings/SettingsDependenciesPage.test.tsx",
        ),
        (
            "src/components/settings/models/SupplyGraph.test.ts",
            "src/components/settings/models/SupplyGraph.test.tsx",
        ),
    ):
        if ts_file in expected and tsx_file in expected:
            owners_ts = [i for i, s in enumerate(shard_sets) if ts_file in s]
            owners_tsx = [i for i, s in enumerate(shard_sets) if tsx_file in s]
            assert owners_ts == owners_tsx, (ts_file, tsx_file, owners_ts, owners_tsx)


def test_vite_config_test_discovery_contract_matches_shard_planner() -> None:
    """Guard against silent Vitest include/exclude drift in ui/vite.config.ts."""
    config_text = (UI_ROOT / "vite.config.ts").read_text(encoding="utf-8")
    match = re.search(r"\btest\s*:\s*\{(?P<body>[^}]*)\}", config_text, re.DOTALL)
    assert match is not None, "Expected test: { ... } block in ui/vite.config.ts"
    body = match.group("body")
    assert "exclude: [...configDefaults.exclude, 'e2e/**']" in body
    for forbidden_key in ("include:", "includeSource:", "dir:", "projects:"):
        assert forbidden_key not in body, f"Update ui/scripts/ci_vitest_shard.mjs for {forbidden_key}"


def test_shard_planner_handles_unmeasured_files_collisions_and_cache_seeding(tmp_path: Path) -> None:
    ui_dir = tmp_path / "ui"
    (ui_dir / "src").mkdir(parents=True)
    (ui_dir / "e2e").mkdir()
    (ui_dir / "node_modules/pkg").mkdir(parents=True)
    (ui_dir / "scripts").mkdir()

    real_files = [
        "src/Heavy.test.tsx",
        "src/Medium.test.tsx",
        "src/Foo.test.ts",
        "src/Foo.test.tsx",
        "src/BrandNewUnmeasured.test.tsx",
    ]
    for rel in real_files:
        (ui_dir / rel).write_text("export {}\n", encoding="utf-8")
    # Excluded by vite.config.ts / Vitest defaults:
    (ui_dir / "e2e/ignore.spec.ts").write_text("export {}\n", encoding="utf-8")
    (ui_dir / "node_modules/pkg/ignore.test.ts").write_text("export {}\n", encoding="utf-8")

    weights_path = ui_dir / "scripts/ci_vitest_weights.json"
    weights_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "per_file_overhead_ms": 500,
                "default_duration_ms": 600,
                "durations_ms": {
                    "src/Heavy.test.tsx": 50000,
                    "src/Medium.test.tsx": 12000,
                    "src/Foo.test.ts": 4000,
                    "src/Foo.test.tsx": 5000,
                },
            }
        ),
        encoding="utf-8",
    )

    shard_files: list[set[str]] = []
    for shard in (1, 2):
        res = _run_shard_cli(
            "--root",
            str(ui_dir),
            "--shard",
            str(shard),
            "--total",
            "2",
            "--plan",
            "--json",
        )
        assert res.returncode == 0, res.stderr
        data = json.loads(res.stdout)
        shard_files.append(set(data["files"]))

    assert not (shard_files[0] & shard_files[1])
    assert shard_files[0] | shard_files[1] == set(real_files)
    # Colliding pair must land in the same shard.
    assert ("src/Foo.test.ts" in shard_files[0]) == ("src/Foo.test.tsx" in shard_files[0])
    # Heavy file must not share a shard with Medium + Foo pair.
    heavy_idx = 0 if "src/Heavy.test.tsx" in shard_files[0] else 1
    assert "src/Medium.test.tsx" in shard_files[1 - heavy_idx]

    # Verify Vitest native results.json cache seeding.
    seed_check = subprocess.run(
        [
            "node",
            "--input-type=module",
            "-e",
            (
                f"import {{ loadWeights, seedVitestDurationCache }} from {json.dumps(SHARD_SCRIPT.as_uri())};"
                f"const w = loadWeights({json.dumps(str(weights_path))}, {{ required: true }});"
                f"const out = seedVitestDurationCache({json.dumps(str(ui_dir))}, {json.dumps(real_files)}, w);"
                "console.log(out);"
            ),
        ],
        capture_output=True,
        text=True,
        timeout=15,
        check=True,
    )
    expected_hash = hashlib.sha1(b"").hexdigest()
    cache_path = ui_dir / "node_modules/.vite/vitest" / expected_hash / "results.json"
    assert Path(seed_check.stdout.strip()) == cache_path
    cache_payload = json.loads(cache_path.read_text(encoding="utf-8"))
    by_key = dict(cache_payload["results"])
    assert by_key[":src/Heavy.test.tsx"] == {"duration": 50000, "failed": False}
    assert by_key[":src/BrandNewUnmeasured.test.tsx"] == {"duration": 600, "failed": False}


@pytest.mark.parametrize(
    "extra_args",
    [
        ("--shard", "0", "--total", "3", "--plan"),
        ("--shard", "4", "--total", "3", "--plan"),
        ("--shard", "1", "--total", "0", "--plan"),
        ("--shard", "1", "--total", "3"),
        ("--shard", "1", "--total", "3", "--plan", "--run"),
    ],
)
def test_shard_planner_rejects_invalid_cli_arguments(extra_args: tuple[str, ...]) -> None:
    res = _run_shard_cli(*extra_args)
    assert res.returncode == 2


def test_shard_planner_fails_closed_on_corrupt_weights_or_too_many_shards(tmp_path: Path) -> None:
    ui_dir = tmp_path / "ui"
    (ui_dir / "src").mkdir(parents=True)
    (ui_dir / "scripts").mkdir()
    (ui_dir / "src/OnlyOne.test.ts").write_text("export {}\n", encoding="utf-8")

    too_many = _run_shard_cli("--root", str(ui_dir), "--shard", "1", "--total", "2", "--plan")
    assert too_many.returncode == 2
    assert "without empty shards" in too_many.stderr

    (ui_dir / "scripts/ci_vitest_weights.json").write_text("{ broken json", encoding="utf-8")
    corrupt = _run_shard_cli("--root", str(ui_dir), "--shard", "1", "--total", "1", "--plan")
    assert corrupt.returncode == 2
    assert "Invalid Vitest weights JSON" in corrupt.stderr
