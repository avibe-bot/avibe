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
import json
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
# 520s cumulative file weight across 4 parallel prefork lanes is ~130s wall time
# on 1 runner (still ~3x faster than an 8-shard full run, with ~116s headroom
# above the refreshed post-Wave-4 36-file iOS contract suite at ~404s cumulative).
MAX_SELECTED_WEIGHT_SECONDS = 520.0
DEFAULT_UNMEASURED_SCALE = 0.02

RUNTIME_MAP_SCHEMA_VERSION = 1
MAX_UNMEASURED_TESTS = 20
_HEX_SHA40_RE = re.compile(r"^[0-9a-f]{40}$")

# Paths whose modification on `master` between `artifact.source_commit..base_sha`
# invalidates runtime-map narrowing globally (falling back to static-AST / full).
RUNTIME_MAP_INVALIDATOR_PREFIXES = (
    "tests/fixtures/",
    "tests/scenario_harness/",
    "storage/",
    "config/",
)
RUNTIME_MAP_INVALIDATOR_FILES = frozenset({
    "scripts/ci_unit_test_lanes.py",
    "scripts/ci_pytest_metrics.py",
    "scripts/ci_unit_test_shards.py",
    "scripts/build_python_tia_runtime_map.py",
})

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


@dataclass(frozen=True)
class _RuntimeMapContext:
    """Validated runtime module-to-test map and its commit-drift boundary."""

    source_commit: str
    max_tests_per_module: int
    measured_test_files: tuple[str, ...]
    measured_set: frozenset[str]
    unbounded_set: frozenset[str]
    module_to_tests: dict[str, tuple[int, ...]]
    drifted_set: frozenset[str]
    drifted_non_test_py: frozenset[str]
    unmeasured_tests: frozenset[str]


def is_hex_sha40(value: object) -> bool:
    """Return True if value is a non-zero 40-char lowercase hexadecimal commit SHA."""
    return isinstance(value, str) and _HEX_SHA40_RE.fullmatch(value) is not None and value != "0" * 40


def _is_repo_rel_py_path(value: object) -> bool:
    return (
        isinstance(value, str)
        and bool(value)
        and not value.startswith("/")
        and well_formed(value)
        and value.endswith(".py")
    )


def is_runtime_map_global_invalidator(
    path: str,
    unbounded_modules: set[str] | frozenset[str] = frozenset(),
) -> bool:
    """Return True if a `master` drift path between `source_commit..base_sha` invalidates runtime TIA."""
    if not isinstance(path, str) or not path or not well_formed(path):
        return True
    if path in ALWAYS_FULL_FILES or path in RUNTIME_MAP_INVALIDATOR_FILES:
        return True
    if path.startswith(RUNTIME_MAP_INVALIDATOR_PREFIXES):
        return True
    if path in unbounded_modules:
        return True
    if (
        path.startswith("tests/")
        and not path.startswith("tests/e2e/")
        and path.endswith(".py")
        and not is_unit_test_path(path)
    ):
        return True
    if path.startswith(ELIGIBLE_PRODUCT_ROOTS) and PurePosixPath(path).name == "__init__.py":
        return True
    return False


def validate_runtime_map_payload(payload: object) -> tuple[dict | None, str]:
    """Validate a `python-tia-runtime-map.json` payload (schema v1).

    Returns `(normalized_dict, "")` on success or `(None, reason)` on any schema,
    type, bounds, or invariant violation.
    """
    if not isinstance(payload, dict):
        return None, "payload must be a JSON object"
    schema_version = payload.get("schema_version")
    if isinstance(schema_version, bool) or schema_version != RUNTIME_MAP_SCHEMA_VERSION:
        return None, f"unsupported schema_version={schema_version!r}"
    source_commit = payload.get("source_commit")
    if not is_hex_sha40(source_commit):
        return None, f"invalid source_commit={source_commit!r}"
    max_tests = payload.get("max_tests_per_module")
    if isinstance(max_tests, bool) or not isinstance(max_tests, int) or max_tests < 1:
        return None, f"invalid max_tests_per_module={max_tests!r}"

    raw_measured = payload.get("measured_test_files")
    if not isinstance(raw_measured, list) or not raw_measured:
        return None, "measured_test_files must be a non-empty list"
    measured_seen: set[str] = set()
    measured_files: list[str] = []
    for entry in raw_measured:
        if not isinstance(entry, str) or not is_unit_test_path(entry):
            return None, f"invalid measured_test_files entry={entry!r}"
        if entry in measured_seen:
            return None, f"duplicate measured_test_files entry={entry!r}"
        measured_seen.add(entry)
        measured_files.append(entry)

    raw_prefork = payload.get("prefork_baseline_modules")
    if not isinstance(raw_prefork, list):
        return None, "prefork_baseline_modules must be a list"
    prefork_set: set[str] = set()
    for entry in raw_prefork:
        if not _is_repo_rel_py_path(entry):
            return None, f"invalid prefork_baseline_modules entry={entry!r}"
        prefork_set.add(entry)

    raw_unbounded = payload.get("unbounded_modules")
    if not isinstance(raw_unbounded, list):
        return None, "unbounded_modules must be a list"
    unbounded_set: set[str] = set()
    for entry in raw_unbounded:
        if not _is_repo_rel_py_path(entry):
            return None, f"invalid unbounded_modules entry={entry!r}"
        unbounded_set.add(entry)
    if not prefork_set <= unbounded_set:
        return None, "prefork_baseline_modules must be a subset of unbounded_modules"

    raw_mapping = payload.get("module_to_tests")
    if not isinstance(raw_mapping, dict):
        return None, "module_to_tests must be an object"
    num_measured = len(measured_files)
    normalized_mapping: dict[str, tuple[int, ...]] = {}
    for mod, raw_indices in raw_mapping.items():
        if not _is_repo_rel_py_path(mod):
            return None, f"invalid module_to_tests key={mod!r}"
        if mod in unbounded_set:
            return None, f"module {mod!r} appears in both module_to_tests and unbounded_modules"
        if not isinstance(raw_indices, list) or not raw_indices or len(raw_indices) > max_tests:
            return None, f"invalid test index list for module {mod!r}"
        seen_idx: set[int] = set()
        cleaned: list[int] = []
        for idx in raw_indices:
            if isinstance(idx, bool) or not isinstance(idx, int) or idx < 0 or idx >= num_measured:
                return None, f"out-of-range test index {idx!r} for module {mod!r}"
            if idx not in seen_idx:
                seen_idx.add(idx)
                cleaned.append(idx)
        normalized_mapping[mod] = tuple(sorted(cleaned))

    return {
        "schema_version": RUNTIME_MAP_SCHEMA_VERSION,
        "source_commit": source_commit,
        "source_run_id": str(payload.get("source_run_id", "")),
        "max_tests_per_module": max_tests,
        "measured_test_files": tuple(measured_files),
        "prefork_baseline_modules": frozenset(prefork_set),
        "unbounded_modules": frozenset(unbounded_set),
        "module_to_tests": normalized_mapping,
        "fetch_context": payload.get("fetch_context"),
    }, ""


def _reverse_closure(reverse: dict[str, set[str]], seeds: list[str] | tuple[str, ...]) -> set[str]:
    visited: set[str] = set(seeds)
    queue: deque[str] = deque(seeds)
    while queue:
        current = queue.popleft()
        for dep in reverse.get(current, ()):
            if dep not in visited:
                visited.add(dep)
                queue.append(dep)
    return visited


def _tests_only_reverse_closure(
    reverse: dict[str, set[str]], seeds: list[str] | tuple[str, ...]
) -> set[str]:
    """Propagate reverse dependencies strictly within `tests/` (never crossing product docstrings)."""
    visited: set[str] = set(seeds)
    queue: deque[str] = deque(seeds)
    while queue:
        current = queue.popleft()
        for dep in reverse.get(current, ()):
            if dep.startswith("tests/") and dep not in visited:
                visited.add(dep)
                queue.append(dep)
    return visited


def _prepare_runtime_context(
    *,
    runtime_map: dict | None,
    runtime_map_path: Path | None,
    drifted_files: tuple[str, ...] | list[str] | set[str] | None,
    expected_base_sha: str | None,
    require_verified_fetch: bool,
    discovered_set: set[str],
    repo_root: Path,
    reverse: dict[str, set[str]],
) -> tuple[_RuntimeMapContext | None, str | None]:
    raw_payload: object = runtime_map
    if raw_payload is None:
        if runtime_map_path is None:
            return None, None
        try:
            raw_payload = json.loads(runtime_map_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            return None, f"runtime map unreadable ({type(exc).__name__})"

    validated, err = validate_runtime_map_payload(raw_payload)
    if validated is None:
        return None, f"invalid runtime map ({err})"

    fetch_ctx = validated.get("fetch_context")
    if require_verified_fetch:
        if not isinstance(fetch_ctx, dict) or fetch_ctx.get("verified") is not True:
            return None, "runtime map missing verified fetch_context"
        if not is_hex_sha40(expected_base_sha):
            return None, "unable to verify PR base SHA against runtime map"
        if fetch_ctx.get("effective_base_sha") != expected_base_sha:
            return None, "runtime map base SHA does not match PR checkout base"

    effective_drifted: tuple[str, ...]
    if drifted_files is not None:
        raw_drifted = list(drifted_files)
    elif isinstance(fetch_ctx, dict) and "drifted_files" in fetch_ctx:
        raw_drifted = fetch_ctx["drifted_files"]
        if not isinstance(raw_drifted, list):
            return None, "runtime map fetch_context.drifted_files must be a list"
    else:
        raw_drifted = []

    cleaned_drifted: list[str] = []
    for entry in raw_drifted:
        if not isinstance(entry, str) or not well_formed(entry):
            return None, f"invalid drifted file path {entry!r}"
        cleaned_drifted.append(entry)
    effective_drifted = tuple(sorted(set(cleaned_drifted)))

    unbounded_set: frozenset[str] = validated["unbounded_modules"] | validated["prefork_baseline_modules"]
    for path in effective_drifted:
        if is_runtime_map_global_invalidator(path, unbounded_set):
            return None, f"global invalidator drifted on master ({path})"

    measured_files: tuple[str, ...] = validated["measured_test_files"]
    measured_set = frozenset(measured_files)
    if not (measured_set & discovered_set):
        return None, "runtime map measured_test_files has zero overlap with repository tests"

    drifted_test_paths = {p for p in effective_drifted if is_unit_test_path(p)}
    base_untrusted_tests = (discovered_set - measured_set) | drifted_test_paths
    # Propagate drift/unmeasured status through test-to-test reverse edges so
    # unchanged tests importing helpers from a drifted/unmeasured test file are
    # also evaluated via static AST closure (and fail closed if > cap).
    unmeasured_tests = _tests_only_reverse_closure(reverse, sorted(base_untrusted_tests)) & discovered_set
    if len(unmeasured_tests) > MAX_UNMEASURED_TESTS:
        return (
            None,
            f"{len(unmeasured_tests)} unmeasured/drifted unit tests (> {MAX_UNMEASURED_TESTS})",
        )

    drifted_non_test_py = frozenset(
        p
        for p in effective_drifted
        if p.endswith(".py")
        and not is_unit_test_path(p)
        and (repo_root / p).is_file()
    )

    return (
        _RuntimeMapContext(
            source_commit=validated["source_commit"],
            max_tests_per_module=validated["max_tests_per_module"],
            measured_test_files=measured_files,
            measured_set=measured_set,
            unbounded_set=unbounded_set,
            module_to_tests=validated["module_to_tests"],
            drifted_set=frozenset(effective_drifted),
            drifted_non_test_py=drifted_non_test_py,
            unmeasured_tests=frozenset(unmeasured_tests),
        ),
        None,
    )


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


_READONLY_SYS_MODULES_METHODS = frozenset({"get", "values", "keys", "items"})
_EPHEMERAL_LOADER_NAMES = frozenset({
    "spec_from_file_location",
    "run_path",
    "run_module",
})
_SUBPROCESS_EXEC_NAMES = frozenset({
    "Popen",
    "create_subprocess_exec",
    "create_subprocess_shell",
    "execl",
    "execle",
    "execlp",
    "execlpe",
    "execv",
    "execve",
    "execvp",
    "execvpe",
    "spawnl",
    "spawnle",
    "spawnlp",
    "spawnlpe",
    "spawnv",
    "spawnve",
    "spawnvp",
    "spawnvpe",
})
_TELEMETRY_BYPASS_FLAGS = frozenset({"-I", "-S", "-E"})
_TELEMETRY_BYPASS_SHELL_FLAG_RE = re.compile(r"(?:^|\s)-[ISE](?:\s|$)")
_TELEMETRY_BYPASS_ENV_TOKENS = (
    "PYTHONPATH",
    "PYTHONNOUSERSITE",
    "CI_TEST_METRICS",
    "AVIBE_CI_METRICS",
)


def _is_sys_modules_attr(node: ast.AST) -> bool:
    return (
        isinstance(node, ast.Attribute)
        and node.attr == "modules"
        and isinstance(node.value, ast.Name)
        and node.value.id == "sys"
    )


def _has_ephemeral_module_loader(tree: ast.AST) -> bool:
    """Return True if AST mutates `sys.modules` or loads modules outside `sys.modules`.

    End-of-file `sys.modules` telemetry can miss imports made inside
    `patch.dict(sys.modules, ...)`, `monkeypatch.setitem/delitem(sys.modules, ...)`,
    `importlib.util.spec_from_file_location`, or `runpy.run_path`/`run_module`.
    """
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            if any(alias.name == "runpy" for alias in node.names):
                return True
        elif isinstance(node, ast.ImportFrom):
            if node.module == "runpy":
                return True
            if node.module == "sys" and any(alias.name in {"modules", "*"} for alias in node.names):
                return True
            if any(alias.name in _EPHEMERAL_LOADER_NAMES for alias in node.names):
                return True
        elif isinstance(node, ast.Attribute) and node.attr in _EPHEMERAL_LOADER_NAMES:
            return True
        elif isinstance(node, ast.Name) and node.id in _EPHEMERAL_LOADER_NAMES:
            return True
        elif isinstance(node, ast.Delete):
            for target in node.targets:
                if isinstance(target, ast.Subscript) and _is_sys_modules_attr(target.value):
                    return True
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Subscript) and _is_sys_modules_attr(target.value):
                    return True
        elif isinstance(node, ast.Call):
            if isinstance(node.func, ast.Attribute) and _is_sys_modules_attr(node.func.value):
                if node.func.attr not in _READONLY_SYS_MODULES_METHODS:
                    return True
            for arg in (*node.args, *(kw.value for kw in node.keywords)):
                if _is_sys_modules_attr(arg):
                    return True
                if isinstance(arg, ast.Constant) and arg.value == "sys.modules":
                    return True
    return False


def _has_subprocess_telemetry_bypass(tree: ast.AST, *, include_custom_env: bool) -> bool:
    """Return True if AST can spawn Python subprocesses bypassing sitecustomize telemetry.

    Child Python telemetry relies on inherited `PYTHONPATH` and collector env vars.
    Tests that pass a custom/stripped `env=...` to subprocesses, use `os.exec*`/`os.spawn*`,
    modify `PYTHONPATH`/`PYTHONNOUSERSITE`/telemetry env vars, or invoke Python with
    `-I`/`-S`/`-E` can execute repo modules unrecorded by the runtime map.
    """
    has_subprocess_api = False
    has_env_kw = False
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            if any(alias.name == "subprocess" for alias in node.names):
                has_subprocess_api = True
        elif isinstance(node, ast.ImportFrom):
            if node.module == "subprocess":
                has_subprocess_api = True
            if any(alias.name in _SUBPROCESS_EXEC_NAMES for alias in node.names):
                has_subprocess_api = True
                if any(alias.name.startswith(("exec", "spawn")) for alias in node.names):
                    return True
        elif isinstance(node, ast.Attribute) and node.attr in _SUBPROCESS_EXEC_NAMES:
            has_subprocess_api = True
            if node.attr.startswith(("exec", "spawn")):
                return True
        elif isinstance(node, ast.Call):
            if any(kw.arg == "env" for kw in node.keywords):
                has_env_kw = True
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            text = node.value
            if text in _TELEMETRY_BYPASS_FLAGS:
                return True
            if any(token in text for token in _TELEMETRY_BYPASS_ENV_TOKENS):
                return True
            if "python" in text.lower() and _TELEMETRY_BYPASS_SHELL_FLAG_RE.search(text):
                return True
    return include_custom_env and has_subprocess_api and has_env_kw


def _analyze_repo_python_graph(
    repo_root: Path,
    *,
    extra_target_files: tuple[str, ...] = (),
) -> tuple[dict[str, set[str]], dict[str, set[str]], frozenset[str]]:
    """Single-pass AST scan returning `(reverse, test_import_reverse, ephemeral_loaders)`.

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
    test_import_reverse: dict[str, set[str]] = {}
    incomplete_telemetry_files: set[str] = set()
    for rel in py_files:
        source = (repo_root / rel).read_bytes()
        tree = ast.parse(source, filename=rel)
        is_test_tree = rel.startswith("tests/")
        if _has_ephemeral_module_loader(tree) or _has_subprocess_telemetry_bypass(
            tree,
            include_custom_env=is_test_tree,
        ):
            incomplete_telemetry_files.add(rel)
        deps: set[str] = set()
        import_deps: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    resolved = _resolve_mod(alias.name)
                    deps.update(resolved)
                    import_deps.update(resolved)
            elif isinstance(node, ast.ImportFrom):
                base_mod = _resolve_relative_module(rel, node.module, node.level)
                if base_mod:
                    resolved_base = _resolve_mod(base_mod)
                    deps.update(resolved_base)
                    import_deps.update(resolved_base)
                    for alias in node.names:
                        if alias.name != "*":
                            resolved_sub = _resolve_mod(f"{base_mod}.{alias.name}")
                            deps.update(resolved_sub)
                            import_deps.update(resolved_sub)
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
        import_deps.discard(rel)
        for target in deps:
            reverse.setdefault(target, set()).add(rel)
        if rel.startswith("tests/"):
            for target in import_deps:
                if target.startswith("tests/"):
                    test_import_reverse.setdefault(target, set()).add(rel)
    return reverse, test_import_reverse, frozenset(incomplete_telemetry_files)


def build_reverse_dependency_graph(
    repo_root: Path,
    *,
    extra_target_files: tuple[str, ...] = (),
) -> dict[str, set[str]]:
    """Build `{target_py: {dependent_py, ...}}` from AST imports and string literals.

    Raises `SyntaxError` or `OSError` on unreadable/unparseable repository Python
    files so callers fail closed to the full suite.
    """
    reverse, _, _ = _analyze_repo_python_graph(repo_root, extra_target_files=extra_target_files)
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
    runtime_map: dict | None = None,
    runtime_map_path: Path | None = None,
    drifted_files: tuple[str, ...] | list[str] | set[str] | None = None,
    expected_base_sha: str | None = None,
    require_verified_fetch: bool = False,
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
    runtime_ctx: _RuntimeMapContext | None = None
    runtime_fallback_reason: str | None = None
    runtime_map_used = False

    def _annotate(reason: str) -> str:
        if runtime_map_used and runtime_ctx is not None:
            return f"{reason} [runtime-map:{runtime_ctx.source_commit[:12]}]"
        if runtime_fallback_reason is not None:
            return f"{reason} [runtime-map fallback: {runtime_fallback_reason}]"
        return reason

    # Pure ios/ PR with no Python changes avoids full-repo AST parsing.
    if changed_ios_files:
        selected.update(select_ios_contract_tests(repo_root, discovered))

    needs_ast = bool(changed_unit_tests or deleted_unit_tests or changed_product_py or changed_ios_py)
    if needs_ast:
        try:
            reverse, test_import_reverse, ephemeral_loader_files = _analyze_repo_python_graph(
                repo_root,
                extra_target_files=tuple(deleted_unit_tests),
            )
        except (OSError, SyntaxError, ValueError) as exc:
            return TiaPlan("full", _annotate(f"AST dependency graph failed ({type(exc).__name__}); failing closed"))

        if changed_product_py and (runtime_map is not None or runtime_map_path is not None):
            runtime_ctx, runtime_fallback_reason = _prepare_runtime_context(
                runtime_map=runtime_map,
                runtime_map_path=runtime_map_path,
                drifted_files=drifted_files,
                expected_base_sha=expected_base_sha,
                require_verified_fetch=require_verified_fetch,
                discovered_set=discovered_set,
                repo_root=repo_root,
                reverse=reverse,
            )

        scenario_cited = _scenario_cited_test_files(repo_root)
        for deleted in deleted_unit_tests:
            importers = reverse.get(deleted)
            if importers:
                return TiaPlan(
                    "full",
                    _annotate(f"deleted test {deleted} has {len(importers)} reverse reference(s); failing closed"),
                )
            if deleted in scenario_cited:
                return TiaPlan(
                    "full",
                    _annotate(f"deleted test {deleted} is cited in scenario catalog; failing closed"),
                )

        # Static reverse closure for changed unit tests and ios Python files.
        non_product_seeds = [*changed_unit_tests, *changed_ios_py]
        if non_product_seeds:
            visited_non_product = _reverse_closure(reverse, non_product_seeds)
            selected.update(f for f in visited_non_product if f in discovered_set)

        if changed_unit_tests or deleted_unit_tests:
            for guard in TESTS_TREE_GUARD_TESTS:
                if guard in discovered_set:
                    selected.add(guard)
            if any(t in scenario_cited for t in changed_unit_tests):
                if SCENARIO_CITATION_TEST in discovered_set:
                    selected.add(SCENARIO_CITATION_TEST)

        if changed_product_py:
            if runtime_ctx is not None:
                ephemeral_test_seeds = sorted(f for f in ephemeral_loader_files if f.startswith("tests/"))
                ephemeral_loader_tests = (
                    _reverse_closure(test_import_reverse, ephemeral_test_seeds) & discovered_set
                )
                ephemeral_product_loaders = frozenset(
                    f for f in ephemeral_loader_files if not f.startswith("tests/")
                )

                for prod in changed_product_py:
                    if prod in runtime_ctx.unbounded_set:
                        return TiaPlan(
                            "full",
                            f"runtime map marks {prod} as unbounded "
                            f"(> {runtime_ctx.max_tests_per_module} tests or prefork baseline); "
                            f"using full 8 shards [runtime-map:{runtime_ctx.source_commit[:12]}]",
                        )

                    static_closure_prod = _reverse_closure(reverse, [prod])
                    indices = runtime_ctx.module_to_tests.get(prod)
                    runtime_tests = (
                        {
                            runtime_ctx.measured_test_files[idx]
                            for idx in indices
                            if runtime_ctx.measured_test_files[idx] in discovered_set
                        }
                        if indices is not None
                        else set()
                    )

                    if prod in runtime_ctx.drifted_set:
                        # File also drifted on master after source_commit -> fail closed to static AST
                        # (unioning any previously observed runtime tests so dynamic callers are kept).
                        selected.update(f for f in static_closure_prod if f in discovered_set)
                        selected.update(runtime_tests)
                        continue

                    if indices is None:
                        # Brand-new or unobserved product module -> fall back to static AST closure.
                        selected.update(f for f in static_closure_prod if f in discovered_set)
                        continue

                    if not runtime_tests:
                        # Every observed test was removed since source_commit -> fail closed to static AST.
                        selected.update(f for f in static_closure_prod if f in discovered_set)
                        continue

                    # Check drifted non-test Python files and non-test ephemeral loaders
                    # (e.g. spec_from_file_location in core/) that statically depend on prod.
                    extra_runtime_dependents = (
                        (runtime_ctx.drifted_non_test_py | ephemeral_product_loaders)
                        & static_closure_prod
                    ) - {prod}
                    drifted_fallback = False
                    drifted_extra_tests: set[str] = set()
                    for dep in sorted(extra_runtime_dependents):
                        if dep in runtime_ctx.unbounded_set:
                            return TiaPlan(
                                "full",
                                f"dependent {dep} of {prod} is unbounded; "
                                f"using full 8 shards [runtime-map:{runtime_ctx.source_commit[:12]}]",
                            )
                        dep_indices = runtime_ctx.module_to_tests.get(dep)
                        if dep_indices is None:
                            # Unobserved drifted/ephemeral caller -> fail closed for prod.
                            drifted_fallback = True
                            break
                        drifted_extra_tests.update(
                            runtime_ctx.measured_test_files[idx]
                            for idx in dep_indices
                            if runtime_ctx.measured_test_files[idx] in discovered_set
                        )
                    if drifted_fallback:
                        selected.update(f for f in static_closure_prod if f in discovered_set)
                        selected.update(runtime_tests)
                        continue

                    runtime_map_used = True
                    # Sound union:
                    # 1. Bounded runtime test set (covers parent + child subprocesses on master)
                    # 2. Direct static test importers & string-literal/path/basename references
                    # 3. Static reverse closure over unmeasured/drifted tests & their test importers (<= 20)
                    # 4. Static reverse closure over tests with incomplete runtime telemetry
                    #    (sys.modules mutation, spec_from_file_location/runpy, custom-env/isolated subprocesses)
                    # 5. Runtime test sets of drifted bounded non-test or incomplete-telemetry product dependents
                    selected.update(runtime_tests)
                    selected.update(f for f in reverse.get(prod, ()) if f in discovered_set)
                    selected.update(static_closure_prod & runtime_ctx.unmeasured_tests)
                    selected.update(static_closure_prod & ephemeral_loader_tests)
                    selected.update(drifted_extra_tests)
            else:
                visited_product = _reverse_closure(reverse, changed_product_py)
                selected.update(f for f in visited_product if f in discovered_set)

            changed_roots = {p.split("/", 1)[0] for p in changed_product_py}
            for guard, scanned_roots in PRODUCT_TREE_GUARD_TESTS.items():
                if guard in discovered_set and (changed_roots & set(scanned_roots)):
                    selected.add(guard)
            for prod in changed_product_py:
                try:
                    prod_text = (repo_root / prod).read_text(encoding="utf-8", errors="ignore")
                except OSError:
                    return TiaPlan("full", _annotate(f"could not read {prod}; failing closed"))
                if "agent_sessions" in prod_text and SQLITE_SESSIONS_STORE_TEST in discovered_set:
                    selected.add(SQLITE_SESSIONS_STORE_TEST)

    selected_list = sorted(f for f in selected if f in discovered_set)
    if not selected_list:
        return TiaPlan("full", _annotate("TIA selected 0 unit test files; failing closed to full suite"))
    if len(selected_list) > MAX_SELECTED_FILES:
        return TiaPlan(
            "full",
            _annotate(f"TIA selected {len(selected_list)} files (> {MAX_SELECTED_FILES}); using full 8 shards"),
        )
    weight = _estimate_selected_weight(repo_root, selected_list)
    if weight > MAX_SELECTED_WEIGHT_SECONDS:
        return TiaPlan(
            "full",
            _annotate(
                f"TIA estimated weight {weight:.1f}s (> {MAX_SELECTED_WEIGHT_SECONDS:.0f}s); using full 8 shards"
            ),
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
        reason=_annotate(
            f"selected {len(selected_list)}/{len(discovered)} unit test file(s) "
            f"(~{weight:.0f}s total weight across 4 lanes) for {category_label} PR"
        ),
        selected_files=tuple(selected_list),
        estimated_weight_seconds=round(weight, 1),
    )
