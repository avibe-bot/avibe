"""Tests for scripts/ci_ui_browser_tia.py and lint.yml ui-browser-targeted wiring."""
from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys

import pytest
import yaml

from scripts.ci_docs_only import BROWSER_CHECKOUT, Scope
from scripts.ci_fast_pr import LINUX, verify
from scripts.ci_scope import ui_test_shards, unit_python_versions, unit_shards
from scripts.ci_ui_browser_tia import (
    EXPLICIT_COMPONENT_RULES,
    FIXTURE_GROUPS,
    MAX_EST_SPEC_BUDGET_SEC,
    MAX_P1_EST_SPEC_BUDGET_SEC,
    MAX_SELECTED_SPECS,
    SPEC_EST_SEC,
    SUITE_CONFIGS,
    _extract_runtime_specifiers,
    build_fixture_reverse_map,
    is_safe_spec_filename,
    run_selected_specs,
    select_ui_browser_specs_for_paths,
    select_ui_browser_tests,
    validate_selection_entries,
    validate_ui_browser_targeted_outputs,
)

ROOT = Path(__file__).resolve().parents[1]


def _scope(*paths: str, docs_only: bool = False, routable: bool = True) -> Scope:
    return Scope(
        docs_only=docs_only,
        reason="test",
        windows_control_ipc=False,
        browser="run",
        browser_reason="",
        platform="skip",
        platform_reason="",
        paths=paths,
        routable=routable,
        verified_paths=paths if routable else (),
        verified_checkout="a" * 40 if routable else "",
    )


def _write(root: Path, rel: str, text: str) -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _fast_gate_needs(
    *,
    browser_mode: str = "skip",
    browser_specs: str = "[]",
    browser_result: str = "skipped",
    mode: str = "PR",
) -> dict:
    dispatch = dict.fromkeys(LINUX, "run")
    needs: dict = {name: {"result": "success"} for name in LINUX}
    needs["ui-browser-targeted"] = {"result": browser_result}
    needs["changes"] = {
        "result": "success",
        "outputs": {
            "mode": mode,
            "portfolio": "true",
            "dispatch_jobs": json.dumps(dispatch),
            "unit_shards": json.dumps(unit_shards(True, mode="PR")),
            "unit_total": json.dumps([len(unit_shards(True, mode="PR"))]),
            "unit_python": json.dumps(unit_python_versions("PR")),
            "ui_test_mode": "full",
            "ui_test_shards": json.dumps(ui_test_shards(True, mode="PR")),
            "ui_test_selected_files": "[]",
            "ui_browser_targeted_mode": browser_mode,
            "ui_browser_targeted_specs": browser_specs,
        },
    }
    return needs


# ---------------------------------------------------------------------------
# 1. Empirical 9-case historical escaped-Web-bug regression pins
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("case_id", "changed_files", "expected_pair"),
    [
        (
            "#3583",
            (
                "ui/e2e/model-catalog/gateway-status.spec.ts",
                "ui/e2e/model-catalog/usage.spec.ts",
                "ui/e2e/onboarding-fidelity/pm-main-flow.spec.ts",
                "ui/src/components/onboarding/BuiltinAssistantRow.tsx",
                "ui/src/components/settings/models/BackendModelPickerDialog.tsx",
                "ui/src/components/settings/models/BackendSupplyModeCard.tsx",
                "ui/src/components/settings/models/AgentCard.tsx",
            ),
            ("model-catalog", "gateway-layout.spec.ts"),
        ),
        (
            "#3634",
            (
                "ui/src/components/settings/models/BackendModelEditorDialog.test.tsx",
                "ui/src/components/settings/models/BackendModelEditorDialog.tsx",
                "ui/src/components/settings/models/BackendModelPickerDialog.test.tsx",
                "ui/src/components/settings/models/BackendModelPickerDialog.tsx",
            ),
            ("model-catalog", "catalog.spec.ts"),
        ),
        (
            "#4310",
            (
                "ui/src/components/VersionBadge.test.tsx",
                "ui/src/components/VersionBadge.tsx",
                "ui/src/components/update/versions.test.ts",
                "ui/src/components/update/versions.ts",
                "ui/src/context/ApiContext.tsx",
            ),
            ("workbench-general", "sidebar-floating.spec.ts"),
        ),
        (
            "#4422",
            (
                "core/handlers/settings_handler.py",
                "ui/src/components/settings/models/AgentCard.tsx",
                "ui/src/components/settings/models/useDirectModelMenu.ts",
                "ui/design/frames/models/direct-menu.design.tsx",
            ),
            ("model-catalog", "gateway-layout.spec.ts"),
        ),
        (
            "#4481",
            (
                "ui/design/frames/chat/session-mentions.design.tsx",
                "ui/src/components/ui/bot-mention-chip.tsx",
                "ui/src/components/ui/markdown.tsx",
                "ui/src/components/ui/session-mention-chip.test.tsx",
                "ui/src/components/ui/session-mention-chip.tsx",
                "ui/src/components/workbench/AgentActivityGroup.tsx",
                "ui/src/components/workbench/ChatPage.tsx",
                "ui/src/components/workbench/HarnessGroup.tsx",
                "ui/src/lib/mentions.ts",
            ),
            ("chat-interactions", "layout-interactions.spec.ts"),
        ),
        (
            "#4507",
            (
                "ui/design/frames/setup/assistants.design.tsx",
                "ui/e2e/onboarding-fidelity/lineup.spec.ts",
                "ui/src/components/onboarding/AssistantRow.tsx",
                "ui/src/components/onboarding/BuiltinAssistantRow.tsx",
                "ui/src/components/onboarding/onboarding.css",
                "ui/src/components/steps/AgentDetection.tsx",
            ),
            ("workbench-general", "geometry.spec.ts"),
        ),
        (
            "#4511",
            (
                "ui/src/components/ui/file-card.tsx",
                "ui/src/components/ui/markdown.tsx",
                "ui/src/components/workbench/ChatFindBar.tsx",
                "ui/src/components/workbench/ChatPage.tsx",
                "ui/src/components/workbench/chatSessionActions.ts",
                "ui/src/components/workbench/sessionActions.tsx",
                "ui/src/components/workbench/useChatFind.ts",
            ),
            ("workbench-general", "bots.spec.ts"),
        ),
        (
            "#4553",
            (
                "docs/plans/web-ui-motion.md",
                "ui/e2e/chat-scroll/motion.spec.ts",
                "ui/src/components/workbench/AgentActivityGroup.test.tsx",
                "ui/src/components/workbench/AgentActivityGroup.tsx",
                "ui/src/lib/transcriptMotion.test.tsx",
                "ui/src/lib/transcriptMotion.ts",
            ),
            ("chat-scroll", "motion.spec.ts"),
        ),
        (
            "#4723",
            (
                "ui/design/frames/chat/bot-reset.design.tsx",
                "ui/src/components/workbench/BotResetConversation.test.tsx",
                "ui/src/components/workbench/ChatPage.tsx",
                "ui/src/components/workbench/FailureResetConversation.tsx",
                "ui/src/components/workbench/ResetConversationDialog.tsx",
                "ui/src/components/workbench/sessionActions.tsx",
                "ui/src/lib/botReset.ts",
            ),
            ("workbench-general", "bots.spec.ts"),
        ),
    ],
)
def test_historical_escaped_web_cases_all_select_their_catching_spec(
    case_id: str,
    changed_files: tuple[str, ...],
    expected_pair: tuple[str, str],
) -> None:
    plan = select_ui_browser_tests(
        mode="PR",
        docs_only=False,
        scope=_scope(*changed_files),
        repo_root=ROOT,
        ui_browser_checks_route="skip",
    )
    assert plan.mode == "run", case_id
    selected_pairs = {(item.suite, item.spec) for item in plan.selected}
    assert expected_pair in selected_pairs, f"{case_id}: missing {expected_pair} from {selected_pairs}"
    assert len(plan.selected) <= MAX_SELECTED_SPECS, case_id


# ---------------------------------------------------------------------------
# 2. Drift & existence guards against live repository + ui/package.json
# ---------------------------------------------------------------------------


def test_suite_configs_and_fixture_tables_match_repository_on_disk() -> None:
    pkg = json.loads((ROOT / "ui/package.json").read_text(encoding="utf-8"))
    scripts = pkg["scripts"]

    for suite, cfg in SUITE_CONFIGS.items():
        assert (ROOT / "ui" / cfg.config).is_file(), f"missing config for {suite}: {cfg.config}"
        assert (ROOT / "ui/e2e" / cfg.spec_dir).is_dir(), f"missing spec dir for {suite}: {cfg.spec_dir}"
        assert cfg.npm_script in scripts, f"missing ui/package.json script {cfg.npm_script}"
        assert cfg.config in scripts[cfg.npm_script], f"{cfg.npm_script} does not reference {cfg.config}"

    for group in FIXTURE_GROUPS:
        assert group.suite in SUITE_CONFIGS, group.name
        for root_rel in group.roots:
            assert (ROOT / "ui" / root_rel).is_file(), f"{group.name}: missing root ui/{root_rel}"
        for fixture_rel in group.fixture_files:
            assert (ROOT / fixture_rel).is_file(), f"{group.name}: missing fixture {fixture_rel}"
        for suite, spec in group.specs:
            assert suite in SUITE_CONFIGS
            assert is_safe_spec_filename(spec)
            spec_path = ROOT / "ui/e2e" / SUITE_CONFIGS[suite].spec_dir / spec
            assert spec_path.is_file(), f"{group.name}: missing spec {spec_path}"

    for specs, prefixes in EXPLICIT_COMPONENT_RULES:
        for suite, spec in specs:
            assert suite in SUITE_CONFIGS
            assert is_safe_spec_filename(spec)
            spec_path = ROOT / "ui/e2e" / SUITE_CONFIGS[suite].spec_dir / spec
            assert spec_path.is_file(), f"explicit rule missing spec {spec_path}"
        for pref in prefixes:
            if pref.endswith("/"):
                assert (ROOT / pref).is_dir(), f"explicit prefix dir missing: {pref}"
            elif "." in Path(pref).name:
                assert (ROOT / pref).is_file(), f"explicit file missing: {pref}"
            else:
                parent = (ROOT / pref).parent
                stem = Path(pref).name
                matches = list(parent.glob(f"{stem}*"))
                assert matches, f"explicit stem prefix matched no files: {pref}"


def test_hub_pruned_graph_blocks_apicontext_registry_collapse_on_live_repo() -> None:
    rev = build_fixture_reverse_map(ROOT)
    # QuotaTab must NEVER leak into citations or gateway-layout through ApiContext -> dockDoc -> apps/registry.
    quota_specs = rev.get("ui/src/components/settings/models/QuotaTab.tsx", set())
    assert ("model-catalog", "quota-layout.spec.ts") in quota_specs
    assert ("citations", "citations.spec.ts") not in quota_specs
    assert ("model-catalog", "gateway-layout.spec.ts") not in quota_specs
    # Global hubs must not be owned by the graph.
    assert "ui/src/context/ApiContext.tsx" not in rev
    assert "ui/src/index.css" not in rev
    assert "ui/src/lib/utils.ts" not in rev
    assert "ui/src/components/ui/button.tsx" not in rev


def test_voice_shortcut_scoping_excludes_non_voice_edits_and_keeps_direct_specs() -> None:
    rev = build_fixture_reverse_map(ROOT)
    non_voice_paths = (
        "ui/src/components/workbench/AgentRoutePicker.tsx",
        "ui/src/lib/localSnapshots.ts",
        "ui/src/lib/localStore/index.ts",
        "ui/src/lib/motion.ts",
        "ui/src/components/workbench/Composer.tsx",
        "ui/src/assets/cloud-tuanzi-logo-mono.png",
    )
    for path in non_voice_paths:
        voice_graph_specs = {pair for pair in rev.get(path, set()) if pair[0] == "voice-shortcut"}
        assert voice_graph_specs == set(), f"{path} leaked into voice-shortcut: {voice_graph_specs}"
        selected = select_ui_browser_specs_for_paths([path], repo_root=ROOT)
        voice_selected = [(s.suite, s.spec) for s in selected if s.suite == "voice-shortcut"]
        assert voice_selected == [], f"{path} falsely selected voice-shortcut: {voice_selected}"

    # Combined non-voice PR edit set also never drags in voice-shortcut.
    combined = select_ui_browser_specs_for_paths(list(non_voice_paths), repo_root=ROOT)
    assert all(s.suite != "voice-shortcut" for s in combined), combined

    # Voice component and fixture/config edits select only the currently-green Chromium spec,
    # never auto-running stale `hold.spec.ts` or WPE-hanging `glass.spec.ts`.
    for voice_path in (
        "ui/src/components/voice/ComposerHold.tsx",
        "ui/src/components/voice/VoiceCard.tsx",
        "ui/e2e/voice-shortcut/fixture.tsx",
        "ui/playwright.voice-shortcut.config.ts",
    ):
        selected = select_ui_browser_specs_for_paths([voice_path], repo_root=ROOT)
        assert [(s.suite, s.spec) for s in selected] == [("voice-shortcut", "card-header.spec.ts")], voice_path

    # Direct edits to voice-shortcut E2E specs still select those exact specs at Priority 1.
    for spec_name in ("hold.spec.ts", "glass.spec.ts", "card-header.spec.ts"):
        direct = select_ui_browser_specs_for_paths(
            [f"ui/e2e/voice-shortcut/{spec_name}"],
            repo_root=ROOT,
        )
        assert [(s.suite, s.spec, s.priority) for s in direct] == [("voice-shortcut", spec_name, 1)]


# ---------------------------------------------------------------------------
# 3. Runtime import extraction (`import type` exclusion), direct edits, dedup, caps
# ---------------------------------------------------------------------------


def test_runtime_specifier_extraction_excludes_type_only_imports_and_exports() -> None:
    source = """
    import type { Foo } from './typeOnly';
    import type DefaultType from './defaultTypeOnly';
    export type { Bar } from './reexportTypeOnly';
    import { RealComp } from './realComp';
    import './local.css';
    export { helper } from './helper';
    const lazy = () => import('./lazyView');
    """
    specs = _extract_runtime_specifiers(source)
    assert specs == {"./realComp", "./local.css", "./helper", "./lazyView"}
    assert "./typeOnly" not in specs
    assert "./defaultTypeOnly" not in specs
    assert "./reexportTypeOnly" not in specs


def test_type_only_import_in_fixture_does_not_trigger_selection(tmp_path: Path) -> None:
    _write(tmp_path, "ui/tsconfig.app.json", '{"compilerOptions": {"paths": {"@/*": ["./src/*"]}}}')
    _write(tmp_path, "ui/e2e/citations/citations.spec.ts", "export {};\n")
    _write(
        tmp_path,
        "ui/src/lib/citations.ts",
        "import type { OnlyType } from './typeTarget';\nimport { realFn } from './realTarget';\nexport const x = realFn();\n",
    )
    _write(tmp_path, "ui/src/lib/typeTarget.ts", "export interface OnlyType { a: number }\n")
    _write(tmp_path, "ui/src/lib/realTarget.ts", "export const realFn = () => 1;\n")

    rev = build_fixture_reverse_map(tmp_path)
    assert ("citations", "citations.spec.ts") in rev.get("ui/src/lib/realTarget.ts", set())
    assert "ui/src/lib/typeTarget.ts" not in rev


def test_direct_edits_dedup_and_non_pr_modes() -> None:
    # Built-app workbench spec routes to workbench-general-build; ignored specs are skipped.
    built = select_ui_browser_specs_for_paths(
        [
            "ui/e2e/workbench-general/composer-mention-picker.spec.ts",
            "ui/e2e/workbench-general/capture.spec.ts",
            "ui/e2e/workbench-general/dependency-recovery.spec.ts",
        ],
        repo_root=ROOT,
    )
    assert [(s.suite, s.spec) for s in built] == [("workbench-general-build", "composer-mention-picker.spec.ts")]

    # Direct fixture edit selects its bound specs.
    fx = select_ui_browser_specs_for_paths(
        ["ui/e2e/model-catalog/quotaFixture.tsx"],
        repo_root=ROOT,
    )
    assert [(s.suite, s.spec) for s in fx] == [("model-catalog", "quota-layout.spec.ts")]

    # Direct edit to a ui-browser-checks spec runs when ui-browser-checks is skipped,
    # and is deduplicated when ui-browser-checks is already running.
    without_checks = select_ui_browser_specs_for_paths(
        ["ui/e2e/badge-triggers/update-popover.spec.ts"],
        repo_root=ROOT,
        ui_browser_checks_route="skip",
    )
    assert [(s.suite, s.spec) for s in without_checks] == [("badge-triggers", "update-popover.spec.ts")]
    with_checks = select_ui_browser_specs_for_paths(
        ["ui/e2e/badge-triggers/update-popover.spec.ts"],
        repo_root=ROOT,
        ui_browser_checks_route="run",
    )
    assert with_checks == ()

    # Deleted / missing spec files are never scheduled.
    missing = select_ui_browser_specs_for_paths(
        ["ui/e2e/model-catalog/deleted-old.spec.ts"],
        repo_root=ROOT,
    )
    assert missing == ()

    # Design frames and Vitest tests do not trigger browser specs.
    ignored = select_ui_browser_specs_for_paths(
        [
            "ui/design/frames/chat/find.design.tsx",
            "ui/src/components/workbench/ChatFindBar.test.tsx",
        ],
        repo_root=ROOT,
    )
    assert ignored == ()

    # Non-PR modes and docs-only PRs always skip.
    ui_scope = _scope("ui/src/components/settings/models/AgentCard.tsx")
    assert select_ui_browser_tests(mode="MASTER_FULL", docs_only=False, scope=ui_scope, repo_root=ROOT).mode == "skip"
    assert select_ui_browser_tests(mode="MG_THIN", docs_only=False, scope=ui_scope, repo_root=ROOT).mode == "skip"
    assert select_ui_browser_tests(mode="PR", docs_only=True, scope=_scope("docs/a.md", docs_only=True), repo_root=ROOT).mode == "skip"

    # Unroutable PR (e.g. executable mode change 100755) WITH verified_paths still runs targeted UI specs.
    unroutable_with_verified = Scope(
        docs_only=False,
        reason="mode change",
        windows_control_ipc=False,
        browser="run",
        browser_reason="",
        platform="run",
        platform_reason="",
        paths=("scripts/helper.sh", "ui/src/components/VersionBadge.tsx"),
        routable=False,
        verified_paths=("scripts/helper.sh", "ui/src/components/VersionBadge.tsx"),
        verified_checkout="b" * 40,
    )
    plan_verified = select_ui_browser_tests(
        mode="PR",
        docs_only=False,
        scope=unroutable_with_verified,
        repo_root=ROOT,
    )
    assert plan_verified.mode == "run"
    assert ("workbench-general", "sidebar-floating.spec.ts") in {(s.suite, s.spec) for s in plan_verified.selected}

    # Unroutable PR with empty verified_paths safely skips.
    unroutable_empty = _scope("ui/src/components/VersionBadge.tsx", routable=False)
    assert select_ui_browser_tests(mode="PR", docs_only=False, scope=unroutable_empty, repo_root=ROOT).mode == "skip"


def test_every_allowlisted_playwright_config_and_session_dot_fixture_selects_at_least_one_spec() -> None:
    for suite in SUITE_CONFIGS:
        config_path = f"ui/playwright.{suite}.config.ts"
        for checks_route in ("skip", "run"):
            selected = select_ui_browser_specs_for_paths(
                [config_path],
                repo_root=ROOT,
                ui_browser_checks_route=checks_route,
            )
            assert selected, f"{config_path} (ui-browser-checks={checks_route}) selected 0 specs"
            assert all(item.suite == suite for item in selected), (suite, selected)

    # Editing session-dot fixture directly also selects session-dot:dot.spec.ts.
    sd = select_ui_browser_specs_for_paths(["ui/e2e/session-dot/fixture.tsx"], repo_root=ROOT)
    assert [(s.suite, s.spec) for s in sd] == [("session-dot", "dot.spec.ts")]


def test_priority_ordering_and_budget_caps() -> None:
    # Mix direct edit (priority 1) with many explicit/graph triggers; direct edit comes first and caps apply.
    many_paths = [
        "ui/e2e/chat-scroll/motion.spec.ts",  # P1 direct (310s)
        "ui/src/components/VersionBadge.tsx",  # P2 explicit
        "ui/src/components/onboarding/AssistantRow.tsx",  # P2 explicit
        "ui/src/components/workbench/sessionActions.tsx",  # P2 explicit
        "ui/src/components/settings/models/AgentCard.tsx",  # P2 explicit
        "ui/src/components/settings/models/BackendModelCatalogDialog.tsx",  # P2 explicit
        "ui/src/components/workbench/ChatPage.tsx",  # P2 explicit
        "ui/src/components/workbench/SkillsPage.tsx",  # P2 explicit
        "ui/src/components/workbench/AgentRoutePicker.tsx",  # P2 explicit
    ]
    selected = select_ui_browser_specs_for_paths(many_paths, repo_root=ROOT)
    assert len(selected) <= MAX_SELECTED_SPECS
    assert (selected[0].suite, selected[0].spec) == ("chat-scroll", "motion.spec.ts")
    assert selected[0].priority == 1
    # Lower-priority additions respect MAX_EST_SPEC_BUDGET_SEC.
    assert sum(item.est_sec for item in selected) <= MAX_EST_SPEC_BUDGET_SEC

    # Multi-spec P1 direct edits are also bounded by MAX_P1_EST_SPEC_BUDGET_SEC so they never self-timeout.
    heavy_p1_paths = [
        "ui/e2e/chat-scroll/motion.spec.ts",  # 310s
        "ui/e2e/pdf-preview/preview.spec.ts",  # 157s
        "ui/e2e/workbench-general/bots.spec.ts",  # 115s
        "ui/e2e/workbench-general/geometry.spec.ts",  # 90s
        "ui/e2e/chat-scroll/scroll.spec.ts",  # 95s
        "ui/e2e/chat-scroll/unread.spec.ts",  # 75s
    ]
    p1_selected = select_ui_browser_specs_for_paths(heavy_p1_paths, repo_root=ROOT)
    assert len(p1_selected) >= 2
    assert len(p1_selected) <= MAX_SELECTED_SPECS
    assert sum(item.est_sec for item in p1_selected) <= MAX_P1_EST_SPEC_BUDGET_SEC


# ---------------------------------------------------------------------------
# 4. Security / injection fail-closed validation and runner tests
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_payload",
    [
        "",
        "not-json",
        "{}",
        "[]",
        json.dumps([{"suite": "unknown-suite", "spec": "foo.spec.ts"}]),
        json.dumps([{"suite": "model-catalog", "spec": "../escape.spec.ts"}]),
        json.dumps([{"suite": "model-catalog", "spec": "sub/nested.spec.ts"}]),
        json.dumps([{"suite": "model-catalog", "spec": "-badflag.spec.ts"}]),
        json.dumps([{"suite": "model-catalog", "spec": ".hidden.spec.ts"}]),
        json.dumps([{"suite": "model-catalog", "spec": "a;rm -rf.spec.ts"}]),
        json.dumps([{"suite": "model-catalog", "spec": "a$(id).spec.ts"}]),
        json.dumps([{"suite": "model-catalog", "spec": "not-a-spec.ts"}]),
        json.dumps([{"suite": "model-catalog", "spec": "catalog.spec.ts", "extra": "1"}]),
        json.dumps([
            {"suite": "model-catalog", "spec": "catalog.spec.ts"},
            {"suite": "model-catalog", "spec": "catalog.spec.ts"},
        ]),
        json.dumps([
            {"suite": "model-catalog", "spec": f"spec-{i}.spec.ts"}
            for i in range(MAX_SELECTED_SPECS + 1)
        ]),
    ],
)
def test_malicious_or_malformed_selection_rejected_fail_closed(bad_payload: str, monkeypatch: pytest.MonkeyPatch) -> None:
    called = False

    def _forbidden_run(*_args, **_kwargs):
        nonlocal called
        called = True
        raise AssertionError("subprocess.run must never be invoked on invalid selection")

    monkeypatch.setattr(subprocess, "run", _forbidden_run)
    pairs, problems = validate_selection_entries(bad_payload, require_non_empty=True)
    assert pairs == [] and problems
    rc = run_selected_specs(bad_payload, ui_dir=ROOT / "ui")
    assert rc == 2
    assert not called


def test_runner_rejects_symlinked_spec_and_executes_grouped_valid_specs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    ui_dir = tmp_path / "ui"
    _write(ui_dir, "playwright.model-catalog.config.ts", "export default {};\n")
    _write(ui_dir, "playwright.workbench-general.config.ts", "export default {};\n")
    _write(ui_dir, "e2e/model-catalog/catalog.spec.ts", "export {};\n")
    _write(ui_dir, "e2e/model-catalog/gateway-layout.spec.ts", "export {};\n")
    _write(ui_dir, "e2e/workbench-general/bots.spec.ts", "export {};\n")

    # Symlinked spec must be rejected even if pointing inside the suite dir.
    sym = ui_dir / "e2e/model-catalog/symlinked.spec.ts"
    sym.symlink_to(ui_dir / "e2e/model-catalog/catalog.spec.ts")
    assert run_selected_specs(
        json.dumps([{"suite": "model-catalog", "spec": "symlinked.spec.ts"}]),
        ui_dir=ui_dir,
    ) == 2

    # Valid selection groups specs per suite and invokes Playwright with shell=False.
    invocations: list[tuple[list[str], str]] = []

    def _fake_run(cmd, *, cwd, check):
        if "--list" in cmd:
            assert check is True
            reporter = Path(cmd[-1].removeprefix("--reporter="))
            projects = [{"name": "desktop", "browserName": "chromium", "matched": True}]
            if "playwright.model-catalog.config.ts" in cmd:
                projects.extend([
                    {"name": "mobile", "defaultBrowserType": "webkit", "browserName": "chromium", "matched": True},
                    {"name": "phone", "defaultBrowserType": "webkit", "matched": True},
                ])
            Path(f"{reporter}.json").write_text(json.dumps(projects))
            return subprocess.CompletedProcess(cmd, 0)
        assert check is False
        invocations.append((list(cmd), cwd))
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(subprocess, "run", _fake_run)
    payload = json.dumps([
        {"suite": "model-catalog", "spec": "gateway-layout.spec.ts"},
        {"suite": "workbench-general", "spec": "bots.spec.ts"},
        {"suite": "model-catalog", "spec": "catalog.spec.ts"},
    ])
    assert run_selected_specs(payload, ui_dir=ui_dir) == 0
    assert invocations == [
        (
            [
                "npx",
                "--no-install",
                "playwright",
                "test",
                "--config",
                "playwright.model-catalog.config.ts",
                "e2e/model-catalog/gateway-layout.spec.ts",
                "e2e/model-catalog/catalog.spec.ts",
                "--project=desktop",
                "--project=mobile",
            ],
            str(ui_dir.resolve()),
        ),
        (
            [
                "npx",
                "--no-install",
                "playwright",
                "test",
                "--config",
                "playwright.workbench-general.config.ts",
                "e2e/workbench-general/bots.spec.ts",
            ],
            str(ui_dir.resolve()),
        ),
    ]
    output = capsys.readouterr().out.splitlines()
    assert [line for line in output if "excluded projects:" in line] == [
        f"{suite}: excluded projects: {names} "
        "(until the selectable suites pass WebKit on the default branch in the nightly browser workflow)"
        for suite, names in [("model-catalog", "phone"), ("workbench-general", "none")]
    ]


@pytest.mark.parametrize("include_unmatched_chromium", [False, True])
def test_runner_skips_only_webkit_matches(tmp_path, monkeypatch, capsys, include_unmatched_chromium):
    projects = [{"name": "phone", "browserName": "webkit", "matched": True}]
    if include_unmatched_chromium:
        # Mixed suite whose Chromium project ignores the selected spec.
        projects.append({"name": "desktop", "matched": False})
    monkeypatch.setattr("scripts.ci_ui_browser_tia._list_projects", lambda *_: projects)
    monkeypatch.setattr(subprocess, "run", lambda *_a, **_kw: pytest.fail("should not run any project"))
    _write(tmp_path, "playwright.model-catalog.config.ts", "export default {};\n")
    _write(tmp_path, "e2e/model-catalog/catalog.spec.ts", "export {};\n")
    payload = json.dumps([{"suite": "model-catalog", "spec": "catalog.spec.ts"}])
    assert run_selected_specs(payload, ui_dir=tmp_path) == 0
    assert "model-catalog: not run here (WebKit only)" in capsys.readouterr().out


def test_runner_propagates_project_failure(monkeypatch):
    projects = [{"name": "desktop", "matched": True}, {"name": "phone", "defaultBrowserType": "webkit", "matched": True}]
    monkeypatch.setattr("scripts.ci_ui_browser_tia._list_projects", lambda *_: projects)

    def fail_run(cmd, *, cwd, check):
        assert cmd[-1] == "--project=desktop"
        return subprocess.CompletedProcess(cmd, 7)

    monkeypatch.setattr(subprocess, "run", fail_run)
    payload = json.dumps([{"suite": "model-catalog", "spec": "catalog.spec.ts"}])
    assert run_selected_specs(payload, ui_dir=ROOT / "ui") == 7


def test_runner_cli_works_in_isolated_python_mode() -> None:
    payload = json.dumps([{"suite": "model-catalog", "spec": "gateway-layout.spec.ts"}])
    res = subprocess.run(
        [sys.executable, "-I", str(ROOT / "scripts/ci_ui_browser_tia.py"), "run", "--ui-dir", str(ROOT / "ui"), "--dry-run"],
        env={"UI_BROWSER_TARGETED_SPECS": payload, "PATH": ""},
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert res.returncode == 0, res.stdout + res.stderr
    assert (
        "DRY_RUN: npx --no-install playwright test --config playwright.model-catalog.config.ts "
        "e2e/model-catalog/gateway-layout.spec.ts"
    ) in res.stdout


# ---------------------------------------------------------------------------
# 5. Workflow & fast-gate fail-closed wiring tests
# ---------------------------------------------------------------------------


def test_lint_workflow_ui_browser_targeted_contract_and_fast_gate_enforcement() -> None:
    wf = yaml.safe_load((ROOT / ".github/workflows/lint.yml").read_text(encoding="utf-8"))
    jobs = wf["jobs"]
    changes_out = jobs["changes"]["outputs"]
    assert changes_out["ui_browser_targeted_mode"] == "${{ steps.scope.outputs.ui_browser_targeted_mode }}"
    assert changes_out["ui_browser_targeted_specs"] == "${{ steps.scope.outputs.ui_browser_targeted_specs }}"

    job = jobs["ui-browser-targeted"]
    assert job["needs"] == "changes"
    assert job["if"] == "needs.changes.outputs.ui_browser_targeted_mode == 'run'"
    assert job["runs-on"] == "ubuntu-latest"
    assert job["timeout-minutes"] == 15
    assert not job.get("continue-on-error")
    assert all(not step.get("continue-on-error") for step in job["steps"])

    # Container version parity with ui/package-lock.json + zero runtime apt/playwright install.
    lock = json.loads((ROOT / "ui/package-lock.json").read_text(encoding="utf-8"))
    pw_ver = lock["packages"]["node_modules/@playwright/test"]["version"]
    assert job["container"] == {
        "image": f"mcr.microsoft.com/playwright:v{pw_ver}-noble",
        "options": "--init --ipc=host",
    }
    assert job["defaults"]["run"]["shell"] == "bash"

    # Sparse checkout matches BROWSER_CHECKOUT + runner script.
    checkout = job["steps"][0]
    assert checkout["uses"].startswith("actions/checkout@")
    assert checkout["with"]["sparse-checkout-cone-mode"] is False
    patterns = [p.removeprefix("/") for p in checkout["with"]["sparse-checkout"].split()]
    assert patterns == [*BROWSER_CHECKOUT, "scripts/ci_ui_browser_tia.py"]

    # Verifies both Chromium and WebKit before running specs, no apt/playwright install, no shell interpolation.
    verify_step, = [s for s in job["steps"] if s.get("name") == "Verify preinstalled browsers"]
    assert "import { chromium, webkit } from 'playwright';" in verify_step["run"]
    run_step, = [s for s in job["steps"] if s.get("name") == "Run targeted Playwright specs"]
    assert run_step["env"] == {"UI_BROWSER_TARGETED_SPECS": "${{ needs.changes.outputs.ui_browser_targeted_specs }}"}
    assert run_step["run"] == "python3 -I scripts/ci_ui_browser_tia.py run --ui-dir ui"
    assert "${{" not in run_step["run"]
    all_runs = "\n".join(s.get("run", "") for s in job["steps"])
    for forbidden in ("apt-get", "apt install", "playwright install", "playwright-apt", "eval "):
        assert forbidden not in all_runs

    # Failure artifact upload matches ui-browser-checks.
    artifact = job["steps"][-1]
    assert artifact["if"] == "${{ failure() }}"
    assert artifact["with"]["path"] == "ui/e2e/.artifacts"
    assert artifact["with"]["name"] == "ui-browser-targeted-failure"

    # Wired into fast-gate (PR + merge_group), absent from master-full-backstop.
    assert "ui-browser-targeted" in jobs["fast-gate"]["needs"]
    assert "ui-browser-targeted" not in jobs["master-full-backstop"]["needs"]

    # fast-gate verify() passes when run->success or skip->skipped, and fails closed on mismatch or forgery.
    valid_specs = json.dumps([{"suite": "model-catalog", "spec": "gateway-layout.spec.ts"}])
    verify("fast-gate", _fast_gate_needs(browser_mode="skip", browser_specs="[]", browser_result="skipped"))
    verify("fast-gate", _fast_gate_needs(browser_mode="run", browser_specs=valid_specs, browser_result="success"))

    for bad_result in ("failure", "cancelled", "skipped", ""):
        with pytest.raises(ValueError, match="ui-browser-targeted"):
            verify("fast-gate", _fast_gate_needs(browser_mode="run", browser_specs=valid_specs, browser_result=bad_result))

    for bad_result in ("failure", "cancelled", "success", ""):
        with pytest.raises(ValueError, match="ui-browser-targeted"):
            verify("fast-gate", _fast_gate_needs(browser_mode="skip", browser_specs="[]", browser_result=bad_result))

    # Non-PR mode and docs-only PRs with mode=run must fail closed.
    assert validate_ui_browser_targeted_outputs(
        {"ui_browser_targeted_mode": "run", "ui_browser_targeted_specs": valid_specs},
        mode="MG_THIN",
    )
    assert validate_ui_browser_targeted_outputs(
        {"ui_browser_targeted_mode": "run", "ui_browser_targeted_specs": valid_specs},
        mode="PR",
        docs_only=True,
    )
    with pytest.raises(ValueError):
        verify("fast-gate", _fast_gate_needs(browser_mode="run", browser_specs=valid_specs, browser_result="success", mode="MG_THIN"))

    # Forged specs fail closed in fast-gate too.
    with pytest.raises(ValueError):
        verify(
            "fast-gate",
            _fast_gate_needs(
                browser_mode="run",
                browser_specs=json.dumps([{"suite": "model-catalog", "spec": "../evil.spec.ts"}]),
                browser_result="success",
            ),
        )


def test_spec_est_sec_table_entries_all_reference_valid_specs() -> None:
    for (suite, spec), sec in SPEC_EST_SEC.items():
        assert suite in SUITE_CONFIGS
        assert is_safe_spec_filename(spec)
        assert sec > 0
        assert (ROOT / "ui/e2e" / SUITE_CONFIGS[suite].spec_dir / spec).is_file(), f"{suite}:{spec}"
