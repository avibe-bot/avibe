"""Sound, fail-closed Python Test Impact Analysis (TIA) for fast PRs.

Selects a minimal, verified unit-test subset on 1 runner (4 prefork lanes) for
eligible portfolio PRs (`FAST_PR_ENABLED=true`):
- test-only PRs (`tests/**/test_*.py`)
- `ios/` contract-only PRs
- leaf product Python PRs (`core/`, `modules/`, `vibe/`) with bounded reverse
  AST + literal dependency closures

Non-negotiable fail-closed invariants:
- `MASTER_FULL`, `MG_THIN`, and PRs without `FAST_PR_ENABLED=true` ALWAYS run
  the full suite (`mode="full"`).
- Any non-routable, unknown, shared/config/storage/migration/security/auth/
  Vault/device-cutover, symlink, or deleted non-test file ALWAYS falls back to
  `mode="full"`.
- A deleted `tests/**/test_*.py` file is eligible only if it has zero reverse
  importers/references in the repository and zero scenario-catalog citations.
- Zero selected files, > 80 selected files, > 360s estimated weight, or any
  AST parse error ALWAYS fails closed to `mode="full"`.

Stdlib-only: executed inside the `changes` job before third-party dependencies
are installed.
"""
from __future__ import annotations

import ast
from collections import deque
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
import posixpath
import re
import statistics

from scripts.ci_docs_only import Scope, narrative_path, well_formed
from scripts.ci_unit_test_shards import (
    DEFAULT_PLANNING_WEIGHTS_PATH,
    DEFAULT_TIMINGS_PATH,
    discover_unit_test_files,
    load_timings,
    structural_weight,
)

MAX_SELECTED_FILES = 80
# 360s cumulative file weight across 4 parallel prefork lanes is ~90s wall time
# on 1 runner (well under 2 minutes, with headroom for refreshed post-Wave-1+2
# weights such as the 34-file iOS contract suite at ~261s cumulative).
MAX_SELECTED_WEIGHT_SECONDS = 360.0
DEFAULT_UNMEASURED_SCALE = 0.02

PYTHON_GRAPH_ROOTS = (
    "core",
    "modules",
    "vibe",
    "storage",
    "config",
    "tests",
    "ios",
    "scripts",
)
ELIGIBLE_PRODUCT_ROOTS = ("core/", "modules/", "vibe/")

# Paths that always require the full 8-shard unit suite on PRs.
ALWAYS_FULL_PREFIXES = (
    ".github/",
    "scripts/",
    "config/",
    "storage/",
    "skills/",
    "npm/",
    "patches/",
    "packaging/",
    "assets/",
    "docs/plans/",
    "ui/",
    "desktop/",
    "tests/e2e/",
    "tests/fixtures/",
    "tests/scenario_harness/",
)
ALWAYS_FULL_FILES = frozenset({
    "pyproject.toml",
    "uv.lock",
    "main.py",
    "hatch_build.py",
    "hatch_exact_peer.py",
    "install.sh",
    "install.ps1",
    "Dockerfile",
    ".pre-commit-config.yaml",
    "tests/conftest.py",
    "tests/__init__.py",
    "tests/hang_guard.py",
    "tests/network_guard.py",
    "tests/process_reaper.py",
    "tests/fake_pid_helpers.py",
    "tests/ui_server_test_helpers.py",
    "tests/cli_control_support.py",
    "tests/_fast_sqlite_fixture.py",
})

# Security, auth, Vault, signing, pairing, device-cutover, and core runtime
# product files that must never narrow test execution.
SENSITIVE_PRODUCT_PREFIXES = (
    "core/auth",
    "core/vault",
    "core/device_",
    "core/handlers/vault",
    "core/handlers/device",
    "vibe/binding",
    "vibe/device_",
    "vibe/restart_",
)
SENSITIVE_PRODUCT_FILES = frozenset({
    "core/private_fs.py",
    "core/agent_auth_service.py",
    "core/control_ipc.py",
    "core/controller.py",
    "core/internal_server.py",
    "core/managed_runtime.py",
    "vibe/authorization.py",
    "vibe/permissions.py",
    "vibe/remote_access.py",
    "vibe/upgrade.py",
    "vibe/runtime.py",
    "vibe/api.py",
    "vibe/ui_server.py",
    "vibe/cli.py",
    "vibe/paths.py",
    "vibe/personal_claims.py",
    "vibe/account_session_revoke.py",
    "vibe/account_signout_worker.py",
    "vibe/ui_compat.py",
    "vibe/declared_proxy.py",
    "vibe/direct_ingress.py",
    "vibe/network_position.py",
    "vibe/instance_address.py",
})
SENSITIVE_PRODUCT_NAME_RE = re.compile(
    r"auth|sign.?in|log.?in|log.?out|sign.?out|admission|onboard|pairing|binding|"
    r"passkey|credential|remote.?access|device.?(?:claim|trust|cutover)|"
    r"access.?token|vault|sandbox|signing|alembic|migrat",
    re.I,
)

# Repo-wide tests that scan `tests/**/*.py` and must run on any test change.
TESTS_TREE_GUARD_TESTS = (
    "tests/test_ci_docs_only.py",
    "tests/test_ci_scope.py",
    "tests/test_ci_tmpfs_tmpdir.py",
    "tests/test_device_import_integrity.py",
)

# Repo-wide architecture/policy tests that scan product Python packages via
# rglob/os.walk/git ls-files. Guarded against drift by tests/test_ci_python_tia.py.
PRODUCT_TREE_GUARD_TESTS: dict[str, tuple[str, ...]] = {
    "tests/test_device_import_integrity.py": ("core", "modules", "vibe", "storage", "config", "scripts", "tests"),
    "tests/test_i18n_backend_keys.py": ("config", "core", "modules", "storage", "vibe"),
    "tests/test_message_delivery_authority.py": ("core", "modules", "storage", "vibe"),
    "tests/test_vibe_agent_model_prefill.py": ("config", "core", "modules", "vibe", "scripts"),
    "tests/test_backend_registration_contract.py": ("config", "core", "modules", "vibe", "storage", "scripts"),
    "tests/test_device_registry_open_inventory.py": ("vibe", "config", "core", "modules", "storage"),
    "tests/test_service_readiness.py": ("config", "core", "modules", "storage", "vibe"),
    "tests/test_runtime_service_lock.py": ("config", "core", "modules", "storage", "vibe", "scripts"),
    "tests/test_model_hub_structure_guards.py": ("core", "modules", "vibe", "storage", "config"),
    "tests/test_event_loss_is_never_silent.py": ("core", "vibe"),
    "tests/test_native_login_structure_guards.py": ("core", "vibe"),
    "tests/test_queued_message_writer_policy.py": ("core", "storage", "vibe"),
}

SCENARIO_CITATION_TEST = "tests/scenarios/test_catalog_citations.py"
SQLITE_SESSIONS_STORE_TEST = "tests/test_sqlite_sessions_store.py"

_IOS_REF_PATH_RE = re.compile(r"(?<![A-Za-z0-9_])ios/")
_IOS_REF_JOIN_RE = re.compile(r"/\s*['\"]ios['\"]")
_IOS_REF_IMPORT_RE = re.compile(r"\b(?:from|import)\s+ios(?:\.|\b)")
_IOS_ARTIFACT_TOKENS = ("xcstrings", "pbxproj", "InfoPlist")

_REPO_PY_PATH_RE = re.compile(
    r"(?:core|modules|vibe|storage|config|tests|ios|scripts)/[A-Za-z0-9_./-]+\.py"
)
_PY_TOKEN_RE = re.compile(r"[A-Za-z0-9_./-]+\.py")
_REPO_DOTTED_MOD_RE = re.compile(
    r"\b(?:core|modules|vibe|storage|config|tests|ios|scripts)(?:\.[A-Za-z_][A-Za-z0-9_]*)+\b"
)
_SCENARIO_TEST_CITE_RE = re.compile(r"tests/[A-Za-z0-9_./-]+\.py")


@dataclass(frozen=True)
class TiaPlan:
    """Result of Python unit-test impact analysis."""

    mode: str  # "full" or "selected"
    reason: str
    selected_files: tuple[str, ...] = ()
    estimated_weight_seconds: float = 0.0


def is_unit_test_path(path: str) -> bool:
    """Return True if path matches the unit-test discovery pattern."""
    if not well_formed(path):
        return False
    return (
        path.startswith("tests/")
        and not path.startswith("tests/e2e/")
        and path.endswith(".py")
        and PurePosixPath(path).name.startswith("test_")
    )


def _is_sensitive_product_path(path: str) -> bool:
    if path in SENSITIVE_PRODUCT_FILES or path.startswith(SENSITIVE_PRODUCT_PREFIXES):
        return True
    if PurePosixPath(path).name == "__init__.py":
        return True
    return SENSITIVE_PRODUCT_NAME_RE.search(path) is not None


def _module_name_for_path(rel_path: str) -> str:
    pure = PurePosixPath(rel_path)
    parts = pure.with_suffix("").parts
    if parts and parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


def _package_parts_for_path(rel_path: str) -> tuple[str, ...]:
    pure = PurePosixPath(rel_path)
    if pure.name == "__init__.py":
        return pure.parent.parts
    return pure.parent.parts


def _resolve_relative_module(rel_path: str, module: str | None, level: int) -> str | None:
    if level <= 0:
        return module
    pkg_parts = _package_parts_for_path(rel_path)
    up = level - 1
    if up > len(pkg_parts):
        return None
    base_parts = pkg_parts[: len(pkg_parts) - up] if up else pkg_parts
    if module:
        return ".".join((*base_parts, *module.split(".")))
    return ".".join(base_parts)


def _is_ios_contract_test_text(rel_path: str, text: str) -> bool:
    if PurePosixPath(rel_path).name.startswith("test_ios_"):
        return True
    if _IOS_REF_PATH_RE.search(text) or _IOS_REF_JOIN_RE.search(text) or _IOS_REF_IMPORT_RE.search(text):
        return True
    return any(token in text for token in _IOS_ARTIFACT_TOKENS)


def select_ios_contract_tests(repo_root: Path, discovered: list[str]) -> set[str]:
    """Select every discovered Python unit test that inspects `ios/` or its artifacts."""
    selected: set[str] = set()
    for rel in discovered:
        path = repo_root / rel
        try:
            text = path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        if _is_ios_contract_test_text(rel, text):
            selected.add(rel)
    if "tests/test_ci_scope.py" in discovered:
        selected.add("tests/test_ci_scope.py")
    return selected


def _scenario_cited_test_files(repo_root: Path) -> set[str]:
    scenarios_dir = repo_root / "tests" / "scenarios"
    if not scenarios_dir.is_dir():
        return set()
    cited: set[str] = set()
    for catalog in sorted(scenarios_dir.glob("*/catalog.yaml")):
        try:
            text = catalog.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        for match in _SCENARIO_TEST_CITE_RE.findall(text):
            if not match.startswith("tests/e2e/"):
                cited.add(match)
    return cited


def _collect_repo_python_files(repo_root: Path) -> list[str]:
    files: list[str] = []
    main_py = repo_root / "main.py"
    if main_py.is_file() and not main_py.is_symlink():
        files.append("main.py")
    for top in PYTHON_GRAPH_ROOTS:
        base = repo_root / top
        if not base.is_dir():
            continue
        for path in sorted(base.rglob("*.py")):
            if path.is_symlink() or not path.is_file():
                continue
            rel = path.relative_to(repo_root).as_posix()
            if "tests/e2e/" in rel or "/__pycache__/" in rel:
                continue
            files.append(rel)
    return sorted(set(files))


def build_reverse_dependency_graph(
    repo_root: Path,
    *,
    extra_target_files: tuple[str, ...] = (),
) -> dict[str, set[str]]:
    """Build `{target_py: {dependent_py, ...}}` from AST imports and string literals.

    Raises `SyntaxError` or `OSError` on unreadable/unparseable repository Python
    files so callers fail closed to the full suite.
    """
    py_files = _collect_repo_python_files(repo_root)
    all_targets = set(py_files) | set(extra_target_files)
    module_to_file: dict[str, str] = {}
    basename_to_non_test_files: dict[str, list[str]] = {}
    for rel in sorted(all_targets):
        mod = _module_name_for_path(rel)
        if mod:
            module_to_file[mod] = rel
        name = PurePosixPath(rel).name
        if not rel.startswith("tests/") and name not in ("__init__.py", "__main__.py"):
            basename_to_non_test_files.setdefault(name, []).append(rel)

    def _resolve_mod(mod: str) -> list[str]:
        resolved: list[str] = []
        parts = mod.split(".")
        # Walk from full module up to top-level package so package __init__.py
        # dependencies are also recorded when present.
        for length in range(len(parts), 0, -1):
            prefix = ".".join(parts[:length])
            target = module_to_file.get(prefix)
            if target is not None:
                resolved.append(target)
        return resolved

    reverse: dict[str, set[str]] = {}
    for rel in py_files:
        source = (repo_root / rel).read_bytes()
        tree = ast.parse(source, filename=rel)
        deps: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    deps.update(_resolve_mod(alias.name))
            elif isinstance(node, ast.ImportFrom):
                base_mod = _resolve_relative_module(rel, node.module, node.level)
                if base_mod:
                    deps.update(_resolve_mod(base_mod))
                    for alias in node.names:
                        if alias.name != "*":
                            deps.update(_resolve_mod(f"{base_mod}.{alias.name}"))
            elif isinstance(node, ast.Constant) and isinstance(node.value, str):
                # CI scripts (scripts/ci_*.py) list repo paths in static routing
                # tables rather than importing/executing them; edits to scripts/
                # always fail closed via ALWAYS_FULL_PREFIXES, and real imports
                # in scripts/ are still tracked above.
                if rel.startswith("scripts/"):
                    continue
                text = node.value
                if ".py" in text:
                    if text in all_targets:
                        deps.add(text)
                    else:
                        for candidate in _REPO_PY_PATH_RE.findall(text):
                            if candidate in all_targets:
                                deps.add(candidate)
                    # Also resolve sibling/relative script filenames (e.g.
                    # Path(__file__).with_name("job_wrapper.py")) and bare
                    # non-test helper script names executed via subprocess.
                    rel_dir = PurePosixPath(rel).parent.as_posix()
                    for token in _PY_TOKEN_RE.findall(text):
                        if rel_dir and rel_dir != ".":
                            sibling = posixpath.normpath(f"{rel_dir}/{token}")
                            if sibling in all_targets:
                                deps.add(sibling)
                        base = PurePosixPath(token).name
                        if base in basename_to_non_test_files:
                            deps.update(basename_to_non_test_files[base])
                if "." in text:
                    for dotted in _REPO_DOTTED_MOD_RE.findall(text):
                        deps.update(_resolve_mod(dotted))
        deps.discard(rel)
        for target in deps:
            reverse.setdefault(target, set()).add(rel)
    return reverse


def _load_planning_weights(repo_root: Path) -> dict[str, float]:
    timings = load_timings(repo_root / DEFAULT_TIMINGS_PATH)
    weights_path = repo_root / DEFAULT_PLANNING_WEIGHTS_PATH
    if not weights_path.is_file():
        legacy = repo_root / "scripts/ci_pr_unit_weights.json"
        if legacy.is_file():
            weights_path = legacy
    return {**timings, **load_timings(weights_path)}


def _estimate_selected_weight(repo_root: Path, selected: list[str]) -> float:
    weights = _load_planning_weights(repo_root)
    ratios = [
        weights[rel] / structural_weight(repo_root / rel)
        for rel in selected
        if rel in weights
    ]
    scale = statistics.median(ratios) if ratios else DEFAULT_UNMEASURED_SCALE
    total = 0.0
    for rel in selected:
        if rel in weights:
            total += float(weights[rel])
        else:
            total += max(1.0, structural_weight(repo_root / rel) * scale)
    return total


def select_unit_tests(
    *,
    mode: str,
    portfolio: bool,
    unit_job_route: str,
    scope: Scope | None,
    repo_root: Path,
) -> TiaPlan:
    """Compute a sound, fail-closed unit-test selection plan."""
    if mode != "PR":
        return TiaPlan("full", f"mode={mode} always runs full unit suite")
    if not portfolio:
        return TiaPlan("full", "FAST_PR_ENABLED is not active")
    if unit_job_route != "run":
        return TiaPlan("full", "unit-test-shards is not dispatched")
    if scope is None or not scope.routable:
        return TiaPlan("full", "diff classification is not routable")
    paths = scope.verified_paths or scope.paths
    if not paths:
        return TiaPlan("full", "no verified changed paths")
    if scope.platform_reason.startswith("added name "):
        return TiaPlan("full", f"non-portable added filename ({scope.platform_reason})")

    changed_unit_tests: list[str] = []
    deleted_unit_tests: list[str] = []
    changed_product_py: list[str] = []
    changed_ios_files: list[str] = []
    changed_ios_py: list[str] = []

    for path in paths:
        if not well_formed(path):
            return TiaPlan("full", f"malformed path: {path!r}")
        if narrative_path(path):
            # Narrative docs do not affect Python unit tests unless deleted in a
            # way that could affect non-doc invariants; require file existence
            # only for non-narrative paths (test_ci_docs_only guards narrative).
            continue
        if path in ALWAYS_FULL_FILES or path.startswith(ALWAYS_FULL_PREFIXES):
            return TiaPlan("full", f"shared/protected path requires full suite: {path}")

        disk_path = repo_root / path
        if disk_path.is_symlink():
            return TiaPlan("full", f"symlink path requires full suite: {path}")

        if path.startswith("tests/"):
            if not is_unit_test_path(path):
                return TiaPlan("full", f"non-test helper/fixture under tests/: {path}")
            if not disk_path.exists():
                deleted_unit_tests.append(path)
            elif not disk_path.is_file():
                return TiaPlan("full", f"non-file path under tests/: {path}")
            else:
                changed_unit_tests.append(path)
            continue

        if path.startswith(ELIGIBLE_PRODUCT_ROOTS) and path.endswith(".py"):
            if not disk_path.is_file():
                return TiaPlan("full", f"deleted/renamed product module requires full suite: {path}")
            if _is_sensitive_product_path(path):
                return TiaPlan("full", f"security/runtime/package boundary requires full suite: {path}")
            changed_product_py.append(path)
            continue

        if path.startswith("ios/"):
            if not disk_path.is_file():
                return TiaPlan("full", f"deleted/renamed ios file requires full suite: {path}")
            changed_ios_files.append(path)
            if path.endswith(".py"):
                changed_ios_py.append(path)
            continue

        return TiaPlan("full", f"ineligible path requires full suite: {path}")

    if not (changed_unit_tests or deleted_unit_tests or changed_product_py or changed_ios_files):
        return TiaPlan("full", "no TIA-eligible non-narrative paths found")

    tests_root = repo_root / "tests"
    if not tests_root.is_dir():
        return TiaPlan("full", "tests/ directory missing; failing closed to full suite")
    discovered = sorted(
        p.relative_to(repo_root).as_posix()
        for p in discover_unit_test_files(tests_root)
    )
    discovered_set = set(discovered)
    if not discovered_set:
        return TiaPlan("full", "no unit test files discovered; failing closed to full suite")

    selected: set[str] = set()

    # Pure ios/ PR with no Python changes avoids full-repo AST parsing.
    if changed_ios_files:
        selected.update(select_ios_contract_tests(repo_root, discovered))

    needs_ast = bool(changed_unit_tests or deleted_unit_tests or changed_product_py or changed_ios_py)
    if needs_ast:
        try:
            reverse = build_reverse_dependency_graph(
                repo_root,
                extra_target_files=tuple(deleted_unit_tests),
            )
        except (OSError, SyntaxError, ValueError) as exc:
            return TiaPlan("full", f"AST dependency graph failed ({type(exc).__name__}); failing closed")

        scenario_cited = _scenario_cited_test_files(repo_root)
        for deleted in deleted_unit_tests:
            importers = reverse.get(deleted)
            if importers:
                return TiaPlan(
                    "full",
                    f"deleted test {deleted} has {len(importers)} reverse reference(s); failing closed",
                )
            if deleted in scenario_cited:
                return TiaPlan(
                    "full",
                    f"deleted test {deleted} is cited in scenario catalog; failing closed",
                )

        seeds = [*changed_unit_tests, *changed_product_py, *changed_ios_py]
        visited: set[str] = set(seeds)
        queue: deque[str] = deque(seeds)
        while queue:
            current = queue.popleft()
            for dep in reverse.get(current, ()):
                if dep not in visited:
                    visited.add(dep)
                    queue.append(dep)
        selected.update(f for f in visited if f in discovered_set)

        if changed_unit_tests or deleted_unit_tests:
            for guard in TESTS_TREE_GUARD_TESTS:
                if guard in discovered_set:
                    selected.add(guard)
            if any(t in scenario_cited for t in changed_unit_tests):
                if SCENARIO_CITATION_TEST in discovered_set:
                    selected.add(SCENARIO_CITATION_TEST)

        if changed_product_py:
            changed_roots = {p.split("/", 1)[0] for p in changed_product_py}
            for guard, scanned_roots in PRODUCT_TREE_GUARD_TESTS.items():
                if guard in discovered_set and (changed_roots & set(scanned_roots)):
                    selected.add(guard)
            for prod in changed_product_py:
                try:
                    prod_text = (repo_root / prod).read_text(encoding="utf-8", errors="ignore")
                except OSError:
                    return TiaPlan("full", f"could not read {prod}; failing closed")
                if "agent_sessions" in prod_text and SQLITE_SESSIONS_STORE_TEST in discovered_set:
                    selected.add(SQLITE_SESSIONS_STORE_TEST)

    selected_list = sorted(f for f in selected if f in discovered_set)
    if not selected_list:
        return TiaPlan("full", "TIA selected 0 unit test files; failing closed to full suite")
    if len(selected_list) > MAX_SELECTED_FILES:
        return TiaPlan(
            "full",
            f"TIA selected {len(selected_list)} files (> {MAX_SELECTED_FILES}); using full 8 shards",
        )
    weight = _estimate_selected_weight(repo_root, selected_list)
    if weight > MAX_SELECTED_WEIGHT_SECONDS:
        return TiaPlan(
            "full",
            f"TIA estimated weight {weight:.1f}s (> {MAX_SELECTED_WEIGHT_SECONDS:.0f}s); using full 8 shards",
        )

    categories: list[str] = []
    if changed_unit_tests or deleted_unit_tests:
        categories.append("tests")
    if changed_product_py:
        categories.append("leaf-python")
    if changed_ios_files:
        categories.append("ios")
    category_label = "+".join(categories)
    return TiaPlan(
        mode="selected",
        reason=(
            f"selected {len(selected_list)}/{len(discovered)} unit test file(s) "
            f"(~{weight:.0f}s total weight across 4 lanes) for {category_label} PR"
        ),
        selected_files=tuple(selected_list),
        estimated_weight_seconds=round(weight, 1),
    )
