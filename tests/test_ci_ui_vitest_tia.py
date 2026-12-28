"""Contract and soundness tests for sound, fail-closed UI Vitest TIA."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import subprocess
import sys

import pytest
import yaml

from scripts.ci_docs_only import Scope
from scripts.ci_fast_pr import LINUX, verify
from scripts.ci_scope import (
    ui_test_shards,
    unit_python_versions,
    unit_shards,
    validate_ui_test_matrix,
)
from scripts.ci_ui_vitest_tia import (
    MAX_UI_SELECTED_FILES,
    UI_DESIGN_GUARD_TESTS,
    UI_FULL_SHARDS,
    UI_SELECTED_SHARDS,
    UI_SRC_TREE_GUARD_TESTS,
    UI_SUBTREE_GUARD_TESTS,
    UiGraphError,
    build_ui_reverse_dependency_graph,
    discover_ui_vitest_files,
    is_safe_vitest_cli_filter,
    is_ui_vitest_path,
    select_ui_vitest_tests,
)

ROOT = Path(__file__).resolve().parents[1]


def _scope(*paths: str, routable: bool = True, platform_reason: str = "ok") -> Scope:
    return Scope(
        docs_only=False,
        reason="test",
        windows_control_ipc=False,
        browser="skip",
        browser_reason="ok",
        platform="skip",
        platform_reason=platform_reason,
        paths=paths,
        routable=routable,
        verified_paths=paths,
    )


def _write(root: Path, rel: str, content: str) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def _make_mini_ui_repo(tmp_path: Path) -> Path:
    _write(
        tmp_path,
        "ui/tsconfig.app.json",
        """{
  /* Bundler mode */
  "compilerOptions": {
    "paths": {
      "@/*": ["./src/*"]
    }
  }
}
""",
    )
    _write(tmp_path, "ui/src/components/leaf/format.ts", "export const fmt = (v: string) => v.trim();\n")
    _write(
        tmp_path,
        "ui/src/components/leaf/Badge.tsx",
        "import { fmt } from './format';\nexport const Badge = () => fmt('ok');\n",
    )
    _write(
        tmp_path,
        "ui/src/components/leaf/Badge.test.tsx",
        "import { Badge } from '@/components/leaf/Badge';\nexport const t = Badge;\n",
    )
    _write(
        tmp_path,
        "ui/src/components/leaf/Other.test.tsx",
        "export const unrelated = true;\n",
    )
    _write(tmp_path, "ui/scripts/designKitGuard.test.mjs", "// guard\n")
    return tmp_path


def test_non_pr_and_non_portfolio_modes_always_fail_closed_to_full(tmp_path: Path) -> None:
    repo = _make_mini_ui_repo(tmp_path)
    sc = _scope("ui/src/components/leaf/Badge.test.tsx")

    for mode, portfolio, route in (
        ("MASTER_FULL", False, "run"),
        ("MG_THIN", False, "run"),
        ("PR", False, "run"),
        ("PR", True, "skip"),
    ):
        plan = select_ui_vitest_tests(
            mode=mode,
            portfolio=portfolio,
            ui_tests_job_route=route,
            scope=sc,
            repo_root=repo,
        )
        assert plan.mode == "full"
        assert plan.shards == UI_FULL_SHARDS
        assert plan.selected_files == ()

    for bad_scope in (
        None,
        _scope("ui/src/components/leaf/Badge.test.tsx", routable=False),
        _scope(),
        _scope("ui/src/components/leaf/Badge.test.tsx", platform_reason="added name CON.txt"),
    ):
        plan = select_ui_vitest_tests(
            mode="PR",
            portfolio=True,
            ui_tests_job_route="run",
            scope=bad_scope,
            repo_root=repo,
        )
        assert plan.mode == "full"
        assert plan.shards == UI_FULL_SHARDS
        assert plan.selected_files == ()


def test_ui_test_only_pr_selects_only_changed_test_on_single_runner(tmp_path: Path) -> None:
    repo = _make_mini_ui_repo(tmp_path)
    plan = select_ui_vitest_tests(
        mode="PR",
        portfolio=True,
        ui_tests_job_route="run",
        scope=_scope("ui/src/components/leaf/Badge.test.tsx"),
        repo_root=repo,
    )
    assert plan.mode == "selected"
    assert plan.shards == UI_SELECTED_SHARDS
    assert plan.selected_files == ("src/components/leaf/Badge.test.tsx",)


def test_leaf_ui_source_pr_traces_transitive_imports_barrels_aliases_mocks_and_readfile(tmp_path: Path) -> None:
    repo = _make_mini_ui_repo(tmp_path)
    # 1. Barrel re-export + extensionless directory index + `.js` -> `.ts` ESM mapping
    _write(repo, "ui/src/components/leaf/barrel/index.ts", "export * from '../format.js';\n")
    _write(repo, "ui/src/components/leaf/ReExport.test.ts", "import { fmt } from './barrel';\nvoid fmt;\n")
    # 2. Side-effect import
    _write(repo, "ui/src/components/leaf/SideEffect.test.ts", "import './format';\n")
    # 3. Static dynamic import + query suffix
    _write(
        repo,
        "ui/src/components/leaf/Lazy.test.ts",
        "export const load = () => import('./format?raw');\n",
    )
    # 4. Vitest mock + typed importActual
    _write(
        repo,
        "ui/src/components/leaf/Mocked.test.ts",
        "vi.mock('@/components/leaf/format', () => ({}));\n"
        "const actual = await vi.importActual<typeof import('./format')>('./format');\n"
        "void actual;\n",
    )
    # 5. readFileSync string-literal reference without ES import
    _write(
        repo,
        "ui/src/components/leaf/SourceContract.test.ts",
        "import { readFileSync } from 'node:fs';\n"
        "const txt = readFileSync(new URL('./format.ts', import.meta.url), 'utf8');\n"
        "void txt;\n",
    )
    # 6. Repo-wide tree guard
    _write(repo, "ui/src/lib/pwaNavigation.test.ts", "// guard\n")

    plan = select_ui_vitest_tests(
        mode="PR",
        portfolio=True,
        ui_tests_job_route="run",
        scope=_scope("ui/src/components/leaf/format.ts"),
        repo_root=repo,
    )
    assert plan.mode == "selected"
    assert plan.shards == (1,)
    assert set(plan.selected_files) == {
        "scripts/designKitGuard.test.mjs",
        "src/components/leaf/Badge.test.tsx",
        "src/components/leaf/Lazy.test.ts",
        "src/components/leaf/Mocked.test.ts",
        "src/components/leaf/ReExport.test.ts",
        "src/components/leaf/SideEffect.test.ts",
        "src/components/leaf/SourceContract.test.ts",
        "src/lib/pwaNavigation.test.ts",
    }
    assert "src/components/leaf/Other.test.tsx" not in plan.selected_files


def test_subtree_guards_included_for_model_hub_leaf_source(tmp_path: Path) -> None:
    repo = _make_mini_ui_repo(tmp_path)
    _write(repo, "ui/src/components/settings/models/helper.ts", "export const x = 1;\n")
    _write(repo, "ui/src/components/settings/models/helper.test.ts", "import { x } from './helper';\nvoid x;\n")
    for guard in UI_SUBTREE_GUARD_TESTS["src/components/settings/models/"]:
        _write(repo, f"ui/{guard}", "// subtree guard\n")

    plan = select_ui_vitest_tests(
        mode="PR",
        portfolio=True,
        ui_tests_job_route="run",
        scope=_scope("ui/src/components/settings/models/helper.ts"),
        repo_root=repo,
    )
    assert plan.mode == "selected"
    for guard in UI_SUBTREE_GUARD_TESTS["src/components/settings/models/"]:
        assert guard in plan.selected_files
    assert "src/components/settings/models/helper.test.ts" in plan.selected_files


def test_mixed_leaf_ui_with_docs_or_pure_python_stays_selected_while_external_ui_inputs_fail_closed(
    tmp_path: Path,
) -> None:
    repo = _make_mini_ui_repo(tmp_path)
    _write(repo, "docs/guide.md", "# Guide\n")
    _write(repo, "core/leaf_helper.py", "X = 1\n")

    for extra in ("docs/guide.md", "core/leaf_helper.py"):
        plan = select_ui_vitest_tests(
            mode="PR",
            portfolio=True,
            ui_tests_job_route="run",
            scope=_scope("ui/src/components/leaf/Badge.test.tsx", extra),
            repo_root=repo,
        )
        assert plan.mode == "selected", extra
        assert plan.selected_files == ("src/components/leaf/Badge.test.tsx",)

    for external in (
        "tests/fixtures/citation_body_digest.json",
        "vibe/data/media_types.json",
        "vibe/i18n/en.json",
        "vibe/ui_server.py",
        "vibe/message_types.json",
        "vibe/support-email.txt",
        "core/bots.py",
        "desktop/src/account.tsx",
        "docs/plans/web-ui-first-load.md",
        "docs/plans/model-hub-contracts/source.schema.json",
        "ios/Avibe/Resources/Localizable.xcstrings",
    ):
        _write(repo, external, "x\n")
        plan = select_ui_vitest_tests(
            mode="PR",
            portfolio=True,
            ui_tests_job_route="run",
            scope=_scope("ui/src/components/leaf/Badge.test.tsx", external),
            repo_root=repo,
        )
        assert plan.mode == "full", external


@pytest.mark.parametrize(
    "protected_path",
    [
        "ui/package.json",
        "ui/package-lock.json",
        "ui/vite.config.ts",
        "ui/vitest.config.ts",
        "ui/tsconfig.app.json",
        "ui/tsconfig.tests.json",
        "ui/scripts/validate-theme.mjs",
        "ui/design/Canvas.tsx",
        "ui/design/frame.ts",
        "ui/design/export/DesignFrame.tsx",
        "ui/design/frames/chat/fixtures.tsx",
        "ui/design/kit/icon.svg",
        "ui/design/kit/example.d.ts",
        "ui/design/kit/example.test.tsx",
        "ui/public/push-sw.js",
        "ui/index.html",
        ".github/workflows/lint.yml",
        "scripts/ci_scope.py",
        "ui/src/App.tsx",
        "ui/src/main.tsx",
        "ui/src/routePages.ts",
        "ui/src/index.css",
        "ui/src/test/setup.ts",
        "ui/src/setupTests.ts",
        "ui/src/i18n/en.json",
        "ui/src/i18n/keyCoverage.test.ts",
        "ui/src/locales/en.json",
        "ui/src/theme/tokens.ts",
        "ui/src/styles/app.css",
        "ui/src/api/client.ts",
        "ui/src/types/common.ts",
        "ui/src/context/ApiContext.tsx",
        "ui/src/store/appStore.ts",
        "ui/src/lib/localStore/index.ts",
        "ui/src/lib/testing/pressOutside.ts",
        "ui/src/vault/client.ts",
        "ui/src/auth/session.ts",
        "ui/src/security/csp.ts",
        "ui/src/sandbox/bridge.ts",
        "ui/src/sign-in/OtpCells.test.tsx",
        "ui/src/features/permissions/PermissionsPage.tsx",
        "ui/src/desktop/AccountApp.tsx",
        "ui/src/mobile/InstanceList.tsx",
        "ui/src/components/onboarding/SetupFlowShell.tsx",
        "ui/src/components/remoteAccess/Panel.tsx",
        "ui/src/components/devices/DevicesPage.tsx",
        "ui/src/assets/logo.png",
        "ui/src/lib/vaultCrypto.ts",
        "ui/src/lib/bootSession.ts",
        "ui/src/lib/desktopShell.ts",
        "ui/src/lib/applicationRoutes.ts",
        "ui/src/components/ui/vault-secret-form.tsx",
        "ui/src/components/leaf/local.css",
        "ui/src/components/leaf/data.json",
        "ui/src/components/leaf/ambient.d.ts",
    ],
)
def test_protected_config_security_shared_and_asset_paths_fail_closed(
    tmp_path: Path, protected_path: str
) -> None:
    repo = _make_mini_ui_repo(tmp_path)
    _write(repo, protected_path, "// changed\n")
    plan = select_ui_vitest_tests(
        mode="PR",
        portfolio=True,
        ui_tests_job_route="run",
        scope=_scope(protected_path),
        repo_root=repo,
    )
    assert plan.mode == "full", protected_path
    assert plan.shards == UI_FULL_SHARDS
    assert plan.selected_files == ()


@pytest.mark.parametrize(
    "bad_source",
    [
        "export const load = (p: string) => import(p);\n",
        "export const load = (p: string) => import(`./leaf/${p}`);\n",
        "export const load = (p: string) => require(p);\n",
        "const mod = './format'; vi.mock(mod);\n",
        "const mod = './format'; vi.doMock(mod);\n",
        "const mod = './format'; await vi.importActual(mod);\n",
        "const mods = import.meta.glob('./**/*.ts');\n",
        "/* unterminated block comment\n",
        "const s = `unterminated template;\n",
    ],
)
def test_dynamic_imports_mocks_globs_and_unparseable_files_fail_closed(
    tmp_path: Path, bad_source: str
) -> None:
    repo = _make_mini_ui_repo(tmp_path)
    _write(repo, "ui/src/components/leaf/Dynamic.ts", bad_source)
    plan = select_ui_vitest_tests(
        mode="PR",
        portfolio=True,
        ui_tests_job_route="run",
        scope=_scope("ui/src/components/leaf/Badge.test.tsx"),
        repo_root=repo,
    )
    assert plan.mode == "full", bad_source


def test_node_modules_glob_and_template_literal_code_text_do_not_false_positive(tmp_path: Path) -> None:
    repo = _make_mini_ui_repo(tmp_path)
    _write(
        repo,
        "ui/src/components/leaf/PdfAssets.ts",
        "const x = import.meta.glob<string>(['/node_modules/pdfjs-dist/wasm/*.wasm', '!**/quickjs-*']);\n"
        "const script = `const m = await import(pathToFileURL(process.argv[1]).href);`;\n"
        "export { x, script };\n",
    )
    plan = select_ui_vitest_tests(
        mode="PR",
        portfolio=True,
        ui_tests_job_route="run",
        scope=_scope("ui/src/components/leaf/Badge.test.tsx"),
        repo_root=repo,
    )
    assert plan.mode == "selected"
    assert plan.selected_files == ("src/components/leaf/Badge.test.tsx",)


def test_deleted_files_and_symlinks_fail_closed_when_unsafe(tmp_path: Path) -> None:
    repo = _make_mini_ui_repo(tmp_path)

    # 1. Deleted non-test UI source file -> ALWAYS full.
    plan = select_ui_vitest_tests(
        mode="PR",
        portfolio=True,
        ui_tests_job_route="run",
        scope=_scope("ui/src/components/leaf/RemovedSource.ts"),
        repo_root=repo,
    )
    assert plan.mode == "full"

    # 2. Deleted standalone test with 0 remaining selected tests -> full (never run 0 tests).
    plan = select_ui_vitest_tests(
        mode="PR",
        portfolio=True,
        ui_tests_job_route="run",
        scope=_scope("ui/src/components/leaf/RemovedOnly.test.tsx"),
        repo_root=repo,
    )
    assert plan.mode == "full"

    # 3. Deleted unreferenced test alongside another edited test -> selected!
    plan = select_ui_vitest_tests(
        mode="PR",
        portfolio=True,
        ui_tests_job_route="run",
        scope=_scope(
            "ui/src/components/leaf/RemovedUnused.test.tsx",
            "ui/src/components/leaf/Badge.test.tsx",
        ),
        repo_root=repo,
    )
    assert plan.mode == "selected"
    assert plan.selected_files == ("src/components/leaf/Badge.test.tsx",)

    # 4. Deleted test that IS still imported by another file -> full.
    _write(
        repo,
        "ui/src/components/leaf/Importer.test.tsx",
        "import { helper } from './RemovedImported.test';\nvoid helper;\n",
    )
    plan = select_ui_vitest_tests(
        mode="PR",
        portfolio=True,
        ui_tests_job_route="run",
        scope=_scope(
            "ui/src/components/leaf/RemovedImported.test.tsx",
            "ui/src/components/leaf/Badge.test.tsx",
        ),
        repo_root=repo,
    )
    assert plan.mode == "full"

    # 5. Deleted test cited in tests/scenarios/ -> full.
    _write(
        repo,
        "tests/scenarios/INDEX.yaml",
        "tests:\n  - ui/src/components/leaf/Cited.test.tsx\n",
    )
    plan = select_ui_vitest_tests(
        mode="PR",
        portfolio=True,
        ui_tests_job_route="run",
        scope=_scope(
            "ui/src/components/leaf/Cited.test.tsx",
            "ui/src/components/leaf/Badge.test.tsx",
        ),
        repo_root=repo,
    )
    assert plan.mode == "full"

    # 6. Symlink changed path -> full.
    symlink_path = repo / "ui/src/components/leaf/Linked.test.tsx"
    symlink_path.symlink_to(repo / "ui/src/components/leaf/Badge.test.tsx")
    plan = select_ui_vitest_tests(
        mode="PR",
        portfolio=True,
        ui_tests_job_route="run",
        scope=_scope("ui/src/components/leaf/Linked.test.tsx"),
        repo_root=repo,
    )
    assert plan.mode == "full"


def test_selection_cap_and_unsafe_vitest_filter_chars_fail_closed(tmp_path: Path) -> None:
    repo = _make_mini_ui_repo(tmp_path)
    # Exceed MAX_UI_SELECTED_FILES
    for idx in range(MAX_UI_SELECTED_FILES + 2):
        _write(
            repo,
            f"ui/src/components/leaf/Many{idx}.test.tsx",
            "import { fmt } from './format';\nvoid fmt;\n",
        )
    plan = select_ui_vitest_tests(
        mode="PR",
        portfolio=True,
        ui_tests_job_route="run",
        scope=_scope("ui/src/components/leaf/format.ts"),
        repo_root=repo,
    )
    assert plan.mode == "full"
    assert f"> {MAX_UI_SELECTED_FILES}" in plan.reason

    # Bracketed filename is rejected as unsafe Vitest CLI regex filter
    repo2 = _make_mini_ui_repo(tmp_path / "r2")
    _write(repo2, "ui/src/components/leaf/[id].test.tsx", "export const x = 1;\n")
    assert is_ui_vitest_path("src/components/leaf/[id].test.tsx")
    assert not is_safe_vitest_cli_filter("src/components/leaf/[id].test.tsx")
    plan2 = select_ui_vitest_tests(
        mode="PR",
        portfolio=True,
        ui_tests_job_route="run",
        scope=_scope("ui/src/components/leaf/[id].test.tsx"),
        repo_root=repo2,
    )
    assert plan2.mode == "full"


def test_validate_ui_test_matrix_and_fast_gate_enforce_invariants() -> None:
    valid_selected = json.dumps(["src/components/leaf/Badge.test.tsx"])
    selected_outputs = {
        "portfolio": "true",
        "dispatch_jobs": json.dumps(dict.fromkeys(LINUX, "run")),
        "unit_shards": json.dumps(unit_shards(True, mode="PR")),
        "unit_total": json.dumps([len(unit_shards(True, mode="PR"))]),
        "unit_python": json.dumps(unit_python_versions("PR")),
        "ui_test_mode": "selected",
        "ui_test_shards": json.dumps([1]),
        "ui_test_selected_files": valid_selected,
        "ui_browser_targeted_mode": "skip",
        "ui_browser_targeted_specs": "[]",
        "desktop_clippy": "skip",
    }
    assert validate_ui_test_matrix(selected_outputs, mode="PR", portfolio=True) == []

    needs = {name: {"result": "success"} for name in LINUX}
    needs["ui-browser-targeted"] = {"result": "skipped"}
    needs["desktop-clippy"] = {"result": "skipped"}
    needs["changes"] = {"result": "success", "outputs": selected_outputs}
    verify("fast-gate", needs)

    # Selected mode forbidden on MASTER_FULL, MG_THIN, and non-portfolio PRs.
    assert validate_ui_test_matrix(selected_outputs, mode="MASTER_FULL", portfolio=False)
    assert validate_ui_test_matrix(selected_outputs, mode="MG_THIN", portfolio=False)
    assert validate_ui_test_matrix(selected_outputs, mode="PR", portfolio=False)

    # Forged selected mode mutations must all fail.
    for key, bad_val in (
        ("ui_test_mode", ""),
        ("ui_test_mode", "partial"),
        ("ui_test_shards", json.dumps([1, 2, 3])),
        ("ui_test_shards", json.dumps([2])),
        ("ui_test_shards", json.dumps([])),
        ("ui_test_shards", "not-json"),
        ("ui_test_selected_files", ""),
        ("ui_test_selected_files", "[]"),
        ("ui_test_selected_files", "not-json"),
        ("ui_test_selected_files", json.dumps(["src/a.test.tsx", "src/a.test.tsx"])),
        ("ui_test_selected_files", json.dumps(["e2e/foo.spec.ts"])),
        ("ui_test_selected_files", json.dumps(["src/components/Foo.tsx"])),
        ("ui_test_selected_files", json.dumps(["../escape.test.ts"])),
        ("ui_test_selected_files", json.dumps(["src/routes/[id].test.tsx"])),
        (
            "ui_test_selected_files",
            json.dumps([f"src/a{i}.test.tsx" for i in range(MAX_UI_SELECTED_FILES + 1)]),
        ),
    ):
        mutated = {**selected_outputs, key: bad_val}
        assert validate_ui_test_matrix(mutated, mode="PR", portfolio=True), (key, bad_val)
        with pytest.raises(ValueError):
            verify("fast-gate", {**needs, "changes": {"result": "success", "outputs": mutated}})

    # Full mode rejects missing/duplicate/reordered shards or non-empty selected_files.
    full_outputs = {
        "ui_test_mode": "full",
        "ui_test_shards": json.dumps(ui_test_shards(True, mode="PR")),
        "ui_test_selected_files": "[]",
    }
    assert validate_ui_test_matrix(full_outputs, mode="PR", portfolio=True) == []
    for key, bad_val in (
        ("ui_test_shards", json.dumps([1, 2])),
        ("ui_test_shards", json.dumps([1, 1, 2])),
        ("ui_test_shards", json.dumps([3, 2, 1])),
        ("ui_test_selected_files", valid_selected),
        ("ui_test_selected_files", "not-json"),
    ):
        assert validate_ui_test_matrix({**full_outputs, key: bad_val}, mode="PR", portfolio=True), (key, bad_val)


def test_real_repo_ui_tree_guards_have_no_drift_and_real_graph_builds_cleanly() -> None:
    """Drift guard: every Vitest test walking `ui/src/` via fs/readdir must be registered."""
    ui_root = ROOT / "ui"
    discovered = set(discover_ui_vitest_files(ui_root))
    assert len(discovered) > 500

    registered = set(UI_SRC_TREE_GUARD_TESTS) | set(UI_DESIGN_GUARD_TESTS)
    for guards in UI_SUBTREE_GUARD_TESTS.values():
        registered.update(guards)
    for guard in sorted(registered):
        assert guard in discovered, f"Registered UI guard missing from discovered Vitest files: {guard}"

    # Every Vitest test using readdirSync/readdir on ui/src/ or ui/design/ must be registered.
    # Tests that only walk tmpdir/e2e/docs contracts are explicitly excluded here.
    non_src_readdir_allowlist = {
        "scripts/lintPolicy.test.mjs",
        "scripts/modelCatalogDiscovery.test.mjs",
        "scripts/typecheck-e2e.test.mjs",
        "src/components/settings/models/contractLocaleKeys.test.ts",
        # Walks ui/e2e/ only (Playwright suite bases). A changed ui/e2e/ path is a
        # non-src UI path, which already routes the whole Vitest suite.
        "src/lib/e2eVoiceWorkletBase.test.ts",
        # ui/vite.mobile.config.ts, ui/src/index.css, ui/package.json, ui/tsconfig*.json,
        # ui/scripts/** and scripts/ios_candidate_proof.py already force mode="full".
        # build_ui_reverse_dependency_graph(..., verify_no_src_design_imports=True)
        # blocks src -> design imports. master-full-backstop runs all three shards,
        # so keep the dual build off the latency-sensitive fast-PR guard lists.
        "scripts/mobileBundleTriggerExclusions.test.mjs",
    }
    unregistered: list[str] = []
    for rel in sorted(discovered):
        if rel in registered or rel in non_src_readdir_allowlist:
            continue
        text = (ui_root / rel).read_text(encoding="utf-8", errors="ignore")
        if re.search(r"\breaddir(?:Sync)?\s*\(", text):
            unregistered.append(rel)
    assert unregistered == [], (
        f"UI Vitest test(s) scanning directories with readdir/readdirSync missing from TIA guard tables: {unregistered}"
    )

    # Real repo dependency graph must build cleanly AND prove zero ui/src/** imports ui/design/**.
    reverse = build_ui_reverse_dependency_graph(
        ui_root,
        discovered_tests=discovered,
        verify_no_src_design_imports=True,
    )
    assert reverse, "Expected non-empty UI reverse dependency graph"

    # Real design-frame + design-kit PR (PR #5144 shape) runs only designKitGuard on 1 shard.
    design_frame = "ui/design/frames/settings/storage-slimming.design.tsx"
    design_kit = "ui/design/kit/StorageSlimmingCard.tsx"
    if (ROOT / design_frame).is_file() and (ROOT / design_kit).is_file():
        design_plan = select_ui_vitest_tests(
            mode="PR",
            portfolio=True,
            ui_tests_job_route="run",
            scope=_scope(design_frame, design_kit),
            repo_root=ROOT,
        )
        assert design_plan.mode == "selected", design_plan.reason
        assert design_plan.shards == UI_SELECTED_SHARDS
        assert design_plan.selected_files == UI_DESIGN_GUARD_TESTS

    # Real leaf UI test selection works on actual repo files.
    plan = select_ui_vitest_tests(
        mode="PR",
        portfolio=True,
        ui_tests_job_route="run",
        scope=_scope("ui/src/components/ui/button.test.tsx"),
        repo_root=ROOT,
    )
    if (ROOT / "ui/src/components/ui/button.test.tsx").is_file():
        assert plan.mode == "selected"
        assert plan.selected_files == ("src/components/ui/button.test.tsx",)

    # Real leaf UI source file in ui/src/pet/ (+ design frame) selects its tests + tree guards on 1 shard.
    leaf_src = "ui/src/pet/fencedSource.ts"
    assert (ROOT / leaf_src).is_file()
    leaf_paths = (leaf_src, design_frame) if (ROOT / design_frame).is_file() else (leaf_src,)
    leaf_plan = select_ui_vitest_tests(
        mode="PR",
        portfolio=True,
        ui_tests_job_route="run",
        scope=_scope(*leaf_paths),
        repo_root=ROOT,
    )
    assert leaf_plan.mode == "selected"
    assert leaf_plan.shards == (1,)
    assert "src/pet/fencedSource.test.ts" in leaf_plan.selected_files
    for guard in UI_SRC_TREE_GUARD_TESTS:
        assert guard in leaf_plan.selected_files


def test_design_frame_and_kit_prs_select_design_guard_and_fail_closed_if_src_imports_design(
    tmp_path: Path,
) -> None:
    """Design frames/kit stay 1-shard selected iff zero ui/src/** or non-guard Vitest file imports design/."""
    repo = _make_mini_ui_repo(tmp_path)
    _write(repo, "ui/design/frames/leaf/example.design.tsx", "export const Frame = () => null;\n")
    _write(repo, "ui/design/kit/ExampleProposal.tsx", "export const Proposal = () => null;\n")

    # 1. Design-frame + design-kit only PR selects designKitGuard on shard 1.
    design_only = select_ui_vitest_tests(
        mode="PR",
        portfolio=True,
        ui_tests_job_route="run",
        scope=_scope(
            "ui/design/frames/leaf/example.design.tsx",
            "ui/design/kit/ExampleProposal.tsx",
        ),
        repo_root=repo,
    )
    assert design_only.mode == "selected", design_only.reason
    assert design_only.shards == UI_SELECTED_SHARDS
    assert design_only.selected_files == ("scripts/designKitGuard.test.mjs",)
    assert "design-frames" in design_only.reason

    # 2. Deleting a retired proposal kit file stays selected (designKitGuard verifies zero orphans).
    retired_plan = select_ui_vitest_tests(
        mode="PR",
        portfolio=True,
        ui_tests_job_route="run",
        scope=_scope("ui/design/kit/RetiredProposal.tsx"),
        repo_root=repo,
    )
    assert retired_plan.mode == "selected", retired_plan.reason
    assert retired_plan.selected_files == ("scripts/designKitGuard.test.mjs",)

    # 3. Mixed leaf ui/src source + design frame runs leaf tests + tree guards on 1 shard.
    mixed = select_ui_vitest_tests(
        mode="PR",
        portfolio=True,
        ui_tests_job_route="run",
        scope=_scope(
            "ui/src/components/leaf/Badge.tsx",
            "ui/design/frames/leaf/example.design.tsx",
        ),
        repo_root=repo,
    )
    assert mixed.mode == "selected", mixed.reason
    assert mixed.shards == UI_SELECTED_SHARDS
    assert set(mixed.selected_files) == {
        "scripts/designKitGuard.test.mjs",
        "src/components/leaf/Badge.test.tsx",
    }

    # 4. If ANY ui/src/** file imports ui/design/** (static import, vi.mock, or readFileSync), fail closed!
    for bad_file, bad_content in (
        (
            "ui/src/components/leaf/BadImport.tsx",
            "import { Proposal } from '../../../design/kit/ExampleProposal';\nexport const X = Proposal;\n",
        ),
        (
            "ui/src/components/leaf/BadMock.test.tsx",
            "vi.mock('../../../design/kit/ExampleProposal', () => ({}));\n",
        ),
        (
            "ui/src/components/leaf/BadRead.test.tsx",
            "import { readFileSync } from 'node:fs';\n"
            "const s = readFileSync('../../../design/kit/ExampleProposal.tsx', 'utf8');\nvoid s;\n",
        ),
    ):
        bad_repo = _make_mini_ui_repo(tmp_path / Path(bad_file).stem)
        _write(bad_repo, "ui/design/frames/leaf/example.design.tsx", "export const Frame = () => null;\n")
        _write(bad_repo, "ui/design/kit/ExampleProposal.tsx", "export const Proposal = () => null;\n")
        _write(bad_repo, bad_file, bad_content)
        bad_plan = select_ui_vitest_tests(
            mode="PR",
            portfolio=True,
            ui_tests_job_route="run",
            scope=_scope("ui/design/frames/leaf/example.design.tsx"),
            repo_root=bad_repo,
        )
        assert bad_plan.mode == "full", (bad_file, bad_plan)
        assert bad_plan.shards == UI_FULL_SHARDS

    # 5. If no design guard test exists in a minimal repo (0 selected), fail closed to full.
    no_guard_repo = _make_mini_ui_repo(tmp_path / "no_guard")
    (no_guard_repo / "ui/scripts/designKitGuard.test.mjs").unlink()
    _write(no_guard_repo, "ui/design/frames/leaf/example.design.tsx", "export const Frame = () => null;\n")
    no_guard_plan = select_ui_vitest_tests(
        mode="PR",
        portfolio=True,
        ui_tests_job_route="run",
        scope=_scope("ui/design/frames/leaf/example.design.tsx"),
        repo_root=no_guard_repo,
    )
    assert no_guard_plan.mode == "full"
    assert no_guard_plan.shards == UI_FULL_SHARDS


def test_ci_scope_emits_ui_vitest_tia_outputs_end_to_end(tmp_path: Path) -> None:
    """End-to-end: scripts/ci_scope.py emits 1-shard selected UI TIA outputs on a leaf UI PR."""
    from tests.test_ci_docs_only import commit, make_repo, synthetic_pr, write

    repo = make_repo(tmp_path / "repo")
    write(repo, "ui/tsconfig.app.json", '{"compilerOptions":{"paths":{"@/*":["./src/*"]}}}\n')
    write(repo, "ui/src/components/leaf/A.test.tsx", "export const a = 1;\n")
    write(repo, "ui/src/components/leaf/B.test.tsx", "export const b = 2;\n")
    commit(repo)

    event, sha = synthetic_pr(
        repo,
        lambda root: write(root, "ui/src/components/leaf/A.test.tsx", "export const a = 2;\n"),
    )
    event_file = tmp_path / "event.json"
    event_file.write_text(json.dumps(event), encoding="utf-8")
    gh_out = tmp_path / "gh_output"
    env = {
        **os.environ,
        "GITHUB_EVENT_NAME": "pull_request",
        "GITHUB_REF": "refs/pull/99/merge",
        "GITHUB_EVENT_PATH": str(event_file),
        "GITHUB_SHA": sha,
        "GITHUB_OUTPUT": str(gh_out),
        "FAST_PR_ENABLED": "true",
    }
    res = subprocess.run(
        [sys.executable, str(ROOT / "scripts/ci_scope.py")],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res.returncode == 0, res.stdout + res.stderr
    outputs = dict(line.split("=", 1) for line in gh_out.read_text(encoding="utf-8").splitlines())
    assert outputs["ui_test_mode"] == "selected"
    assert json.loads(outputs["ui_test_shards"]) == [1]
    assert json.loads(outputs["ui_test_selected_files"]) == ["src/components/leaf/A.test.tsx"]


def test_lint_workflow_wires_ui_vitest_tia_safely() -> None:
    wf = yaml.safe_load((ROOT / ".github/workflows/lint.yml").read_text(encoding="utf-8"))
    changes_out = wf["jobs"]["changes"]["outputs"]
    assert changes_out["ui_test_mode"] == "${{ steps.scope.outputs.ui_test_mode }}"
    assert changes_out["ui_test_shards"] == "${{ steps.scope.outputs.ui_test_shards }}"
    assert changes_out["ui_test_selected_files"] == "${{ steps.scope.outputs.ui_test_selected_files }}"

    ui_tests = wf["jobs"]["ui-tests"]
    assert ui_tests["strategy"]["matrix"]["shard"] == "${{ fromJSON(needs.changes.outputs.ui_test_shards) }}"
    run_step = next(s for s in ui_tests["steps"] if s.get("name") == "Run Vitest")
    assert run_step["env"]["UI_TEST_MODE"] == "${{ needs.changes.outputs.ui_test_mode }}"
    assert run_step["env"]["UI_TEST_SELECTED_FILES"] == "${{ needs.changes.outputs.ui_test_selected_files }}"
    assert run_step["env"]["UI_TEST_SHARD"] == "${{ matrix.shard }}"
    assert run_step["env"]["UI_TEST_TOTAL"] == "${{ strategy.job-total }}"
    assert 'node scripts/ci_vitest_shard.mjs --shard "${UI_TEST_SHARD}" --total "${UI_TEST_TOTAL}" --run' in run_step["run"]
    assert "spawnSync('npx', ['--no-install', 'vitest', 'run', ...files]" in run_step["run"]
    assert "UI_TEST_SELECTED_FILES" not in run_step["run"].split("<<'JS'")[0]


def test_invalid_tsconfig_raises_ui_graph_error_and_fails_closed(tmp_path: Path) -> None:
    repo = _make_mini_ui_repo(tmp_path)
    _write(repo, "ui/tsconfig.app.json", "{ broken json")
    with pytest.raises(UiGraphError):
        build_ui_reverse_dependency_graph(repo / "ui")
    plan = select_ui_vitest_tests(
        mode="PR",
        portfolio=True,
        ui_tests_job_route="run",
        scope=_scope("ui/src/components/leaf/Badge.test.tsx"),
        repo_root=repo,
    )
    assert plan.mode == "full"
