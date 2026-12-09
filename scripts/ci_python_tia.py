"""Sound, fail-closed Python Test Impact Analysis (TIA) for fast PRs.

Selects a minimal, verified unit-test subset on 1 runner (4 prefork lanes) for
eligible portfolio PRs (`FAST_PR_ENABLED=true`):
- test-only PRs (`tests/**/test_*.py`)
- `ios/` contract-only PRs
- eligible product Python PRs (`core/`, `modules/`, `vibe/`) using a sound,
  fail-closed hybrid runtime coverage map (`scripts/ci_python_tia_runtime.json`,
  built from green `master` `loaded_repo_modules` telemetry) combined with
  content-digest staleness/change tracking, static AST + string-literal +
  transitive subprocess-launcher closures, and unmeasured-test deltas

Non-negotiable fail-closed invariants:
- `MASTER_FULL`, `MG_THIN`, and PRs without `FAST_PR_ENABLED=true` ALWAYS run
  the full suite (`mode="full"`).
- Any non-routable, unknown, shared/config/storage/migration/security/auth/
  Vault/device-cutover, package `__init__.py`/`__main__.py`, symlink, or
  deleted non-test file ALWAYS falls back to `mode="full"`.
- A deleted `tests/**/test_*.py` file is eligible only if it has zero reverse
  importers/references in the repository and zero scenario-catalog citations.
- Modules exceeding `MAX_SELECTED_FILES` runtime tests (`unbounded_modules`),
  corrupt runtime maps, baseline environment changes (`pyproject.toml`,
  `uv.lock`, non-test `tests/` helpers/fixtures/conftest), stale runtime maps
  (> `MAX_UNMEASURED_TEST_FILES` added/modified/invalidated tests -> static
  fallback), zero selected files, > 80 selected files, > 360s estimated weight,
  or any AST parse error ALWAYS fail closed to `mode="full"` (or pure
  static-AST closure where sound).

Stdlib-only: executed inside the `changes` job before third-party dependencies
are installed.
"""
from __future__ import annotations

import ast
from collections import deque
from dataclasses import dataclass
import hashlib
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
# 360s cumulative file weight across 4 parallel prefork lanes is ~90s wall time
# on 1 runner (well under 2 minutes, with headroom for refreshed post-Wave-1+2
# weights such as the 34-file iOS contract suite at ~261s cumulative).
MAX_SELECTED_WEIGHT_SECONDS = 360.0
DEFAULT_UNMEASURED_SCALE = 0.02

DEFAULT_RUNTIME_MAP_PATH = Path("scripts/ci_python_tia_runtime.json")
RUNTIME_MAP_SCHEMA_VERSION = 1
MAX_UNMEASURED_TEST_FILES = 50
DIGEST_HEX_LEN = 16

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
SNAPSHOT_NON_TEST_PY_ROOTS = ("core", "modules", "vibe", "config", "storage", "tests")
SNAPSHOT_ENV_GUARD_FILES = ("pyproject.toml", "uv.lock")
# Gitignored build-time generated files that do not exist in fresh CI checkouts
# (and vary per local build timestamp/version).
SNAPSHOT_IGNORED_FILES = frozenset({"vibe/_version.py"})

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
    "vibe/_fast_cli.py",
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

# Top-level application/runtime entrypoints (always full when edited directly)
# whose subcommand/route dispatchers lazily import unrelated leaf features.
_TOP_LEVEL_APP_ENTRYPOINTS = frozenset({
    "main.py",
    "config/platform_registry.py",
    "core/controller.py",
    "vibe/__main__.py",
    "vibe/api.py",
    "vibe/cli.py",
    "vibe/runtime.py",
    "vibe/ui_server.py",
    "vibe/upgrade.py",
})
# Subprocess/script-launch capability markers required for a non-test file to be
# treated as an executable subprocess launcher in `reverse_exec_refs`.
_LAUNCHER_CAPABILITY_TOKENS = (
    "subprocess",
    "create_subprocess",
    "Popen",
    "FrozenScript",
    "runpy",
    "importlib",
    "execv",
    "spawn",
    "sys.executable",
    "with_name",
)
# Dynamic-import capability markers in non-test files whose string literals can
# load repo modules at runtime inside subprocess workers without AST Import nodes.
_DYNAMIC_IMPORT_TOKENS = (
    "import_module",
    "__import__",
    "run_module",
    "run_path",
    "spec_from_file_location",
)

_DIGEST_RE = re.compile(rf"^[0-9a-f]{{{DIGEST_HEX_LEN}}}$")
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
_INLINE_IMPORT_RE = re.compile(
    r"\b(?:from|import)\s+((?:core|modules|vibe|storage|config|ios|scripts)\.[A-Za-z_][A-Za-z0-9_.]*)"
)
_INLINE_IMPORT_LIST_RE = re.compile(
    r"\bimport\s+([A-Za-z0-9_.,\s]+)"
)
_INLINE_FROM_IMPORT_RE = re.compile(
    r"\bfrom\s+((?:core|modules|vibe|storage|config|ios|scripts)(?:\.[A-Za-z_][A-Za-z0-9_.]*)?)"
    r"\s+import\s+\(?([A-Za-z0-9_,\s]+)\)?"
)
_INLINE_DASH_M_RE = re.compile(
    r"(?:^|[\s'\"])-m\s+['\"]?((?:core|modules|vibe|storage|config|ios|scripts)(?:\.[A-Za-z_][A-Za-z0-9_.]*)?)"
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
class RuntimeCoverageMap:
    """Validated runtime module-to-test coverage snapshot from green master."""

    source_run_id: int | None
    source_commit: str
    max_bounded_tests: int
    measured_test_files: frozenset[str]
    measured_test_digests: dict[str, str]
    file_digests: dict[str, str]
    unbounded_modules: frozenset[str]
    module_to_tests: dict[str, frozenset[str]]


@dataclass(frozen=True)
class _DependencyGraphs:
    reverse_all: dict[str, set[str]]
    reverse_rt_imports: dict[tuple[str, str], set[tuple[str, str]]]
    reverse_exec_refs: dict[str, set[str]]
    main_entrypoints: frozenset[str]
    sys_modules_mutating_tests: frozenset[str]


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
    if PurePosixPath(path).name in ("__init__.py", "__main__.py"):
        return True
    return SENSITIVE_PRODUCT_NAME_RE.search(path) is not None


def file_content_digest(path: Path) -> str:
    """Return a deterministic 16-hex-char SHA-256 prefix for file contents."""
    return hashlib.sha256(path.read_bytes()).hexdigest()[:DIGEST_HEX_LEN]


def collect_snapshot_file_digests(repo_root: Path) -> dict[str, str]:
    """Return content digests for all non-unit-test Python and env-guard files tracked by a runtime snapshot."""
    digests: dict[str, str] = {}
    for fixed in ("main.py", *SNAPSHOT_ENV_GUARD_FILES):
        disk = repo_root / fixed
        if disk.is_file() and not disk.is_symlink():
            digests[fixed] = file_content_digest(disk)
    for top in SNAPSHOT_NON_TEST_PY_ROOTS:
        base = repo_root / top
        if not base.is_dir():
            continue
        for path in sorted(base.rglob("*.py")):
            if path.is_symlink() or not path.is_file():
                continue
            rel = path.relative_to(repo_root).as_posix()
            if "tests/e2e/" in rel or "/__pycache__/" in rel:
                continue
            if rel in SNAPSHOT_IGNORED_FILES or is_unit_test_path(rel):
                continue
            digests[rel] = file_content_digest(path)
    return digests


def _module_name_for_path(rel_path: str) -> str:
    pure = PurePosixPath(rel_path)
    parts = pure.with_suffix("").parts
    if parts and parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


def _package_parts_for_path(rel_path: str) -> tuple[str, ...]:
    pure = PurePosixPath(rel_path)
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


def _is_main_guard_if(node: ast.If) -> bool:
    if not isinstance(node.test, ast.Compare) or len(node.test.comparators) != 1:
        return False
    left = node.test.left
    right = node.test.comparators[0]
    return (
        isinstance(left, ast.Name)
        and left.id == "__name__"
        and isinstance(right, ast.Constant)
        and right.value == "__main__"
    ) or (
        isinstance(right, ast.Name)
        and right.id == "__name__"
        and isinstance(left, ast.Constant)
        and left.value == "__main__"
    )


def _is_type_checking_if(node: ast.If) -> bool:
    test = node.test
    if isinstance(test, ast.Name) and test.id == "TYPE_CHECKING":
        return True
    if isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING":
        return True
    return False


def _iter_runtime_statements(stmts: list[ast.stmt], *, skip_getattr: bool):
    """Yield AST statements reachable at runtime (excluding `if TYPE_CHECKING:`)."""
    for stmt in stmts:
        if isinstance(stmt, ast.If) and _is_type_checking_if(stmt):
            yield from _iter_runtime_statements(stmt.orelse, skip_getattr=skip_getattr)
            continue
        if skip_getattr and isinstance(stmt, ast.FunctionDef) and stmt.name == "__getattr__":
            continue
        yield stmt
        for field_name in ("body", "orelse", "finalbody"):
            sub = getattr(stmt, field_name, None)
            if isinstance(sub, list):
                yield from _iter_runtime_statements(sub, skip_getattr=skip_getattr)
        for handler in getattr(stmt, "handlers", ()):
            yield from _iter_runtime_statements(handler.body, skip_getattr=skip_getattr)
        for case in getattr(stmt, "cases", ()):
            yield from _iter_runtime_statements(case.body, skip_getattr=skip_getattr)


def _iter_runtime_import_nodes(stmts: list[ast.stmt], *, skip_getattr: bool):
    """Yield `Import`/`ImportFrom` nodes reachable at runtime (excluding `if TYPE_CHECKING:`)."""
    for stmt in _iter_runtime_statements(stmts, skip_getattr=skip_getattr):
        if isinstance(stmt, (ast.Import, ast.ImportFrom)):
            yield stmt


def _iter_runtime_string_constants(
    stmts: list[ast.stmt],
    *,
    skip_getattr: bool,
    doc_ids: set[int],
):
    """Yield non-docstring runtime string literals (excluding `if TYPE_CHECKING:` blocks)."""
    for stmt in _iter_runtime_statements(stmts, skip_getattr=skip_getattr):
        # Skip nested block bodies because `_iter_runtime_statements` visits them separately.
        if isinstance(stmt, (ast.If, ast.For, ast.AsyncFor, ast.While, ast.With, ast.AsyncWith, ast.Try, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            roots: list[ast.AST] = []
            for field in ("test", "iter", "items", "decorator_list", "bases", "keywords"):
                val = getattr(stmt, field, None)
                if isinstance(val, list):
                    roots.extend(val)
                elif isinstance(val, ast.AST):
                    roots.append(val)
        else:
            roots = [stmt]
        for root in roots:
            for node in ast.walk(root):
                if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in doc_ids:
                    yield node.value


def _is_sys_modules_expr(node: ast.AST) -> bool:
    return (
        isinstance(node, ast.Attribute)
        and node.attr == "modules"
        and isinstance(node.value, ast.Name)
        and node.value.id == "sys"
    )


def _is_sys_modules_arg(node: ast.AST) -> bool:
    return _is_sys_modules_expr(node) or (
        isinstance(node, ast.Constant) and node.value == "sys.modules"
    )


def _removes_from_sys_modules(tree: ast.AST) -> bool:
    """Return True if AST can remove or bulk-restore entries from `sys.modules`.

    Tests that bulk-restore `sys.modules` (e.g., `patch.dict(sys.modules, ...)`)
    or delete entries (`del sys.modules[...]`, `sys.modules.pop(...)`,
    `sys.modules.clear()`, `monkeypatch.delitem(sys.modules, ...)`) can evict
    imported modules before end-of-file `loaded_repo_modules` telemetry runs,
    so they conservatively retain full transitive static-AST coverage.
    Plain `sys.modules[k] = v` / `monkeypatch.setitem(sys.modules, k, v)` only
    assigns or restores the named key `k` itself (already covered by direct
    static literal matching when `k` names a repo module) and never evicts
    unrelated transitive imports.
    """
    for node in ast.walk(tree):
        if isinstance(node, ast.Delete):
            for target in node.targets:
                if isinstance(target, ast.Subscript) and _is_sys_modules_expr(target.value):
                    return True
        elif isinstance(node, ast.Call):
            func = node.func
            if isinstance(func, ast.Attribute):
                if func.attr in ("pop", "popitem", "clear") and _is_sys_modules_expr(func.value):
                    return True
                if func.attr in ("dict", "delitem", "patch"):
                    if any(_is_sys_modules_arg(arg) for arg in node.args):
                        return True
                    if any(_is_sys_modules_arg(kw.value) for kw in node.keywords):
                        return True
                if func.attr == "setattr" and len(node.args) >= 2:
                    if (
                        isinstance(node.args[0], ast.Name)
                        and node.args[0].id == "sys"
                        and isinstance(node.args[1], ast.Constant)
                        and node.args[1].value == "modules"
                    ):
                        return True
            elif isinstance(func, ast.Name) and func.id == "patch":
                if any(_is_sys_modules_arg(arg) for arg in node.args):
                    return True
    return False


def _build_dependency_graphs(
    repo_root: Path,
    *,
    extra_target_files: tuple[str, ...] = (),
) -> _DependencyGraphs:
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

    reverse_all: dict[str, set[str]] = {}
    reverse_rt_imports: dict[tuple[str, str], set[tuple[str, str]]] = {}
    reverse_exec_refs: dict[str, set[str]] = {}
    main_entrypoints: set[str] = set()
    sys_modules_mutators: set[str] = set()

    for rel in py_files:
        source = (repo_root / rel).read_bytes()
        tree = ast.parse(source, filename=rel)
        is_test_file = rel.startswith("tests/")
        # CI routing/scope scripts (scripts/ci_*.py) list repo paths in static
        # routing tables rather than executing them; non-CI scripts under
        # scripts/ may act as subprocess launchers imported by tests.
        is_ci_routing_script = rel.startswith("scripts/ci_")
        if is_test_file and _removes_from_sys_modules(tree):
            sys_modules_mutators.add(rel)
        can_launch = False
        has_dynamic_import = False
        if not is_ci_routing_script:
            text_full = source.decode("utf-8", errors="ignore")
            can_launch = any(tok in text_full for tok in _LAUNCHER_CAPABILITY_TOKENS)
            if not is_test_file:
                has_dynamic_import = any(tok in text_full for tok in _DYNAMIC_IMPORT_TOKENS)

        doc_ids: set[int] = set()
        all_deps: set[str] = set()
        exec_deps: set[str] = set()
        has_main = False

        def _record_exec_module(mod_name: str, exec_target: str) -> None:
            exec_deps.add(exec_target)
            all_deps.add(exec_target)
            parts = mod_name.split(".")
            for length in range(1, len(parts) + 1):
                anc = module_to_file.get(".".join(parts[:length]))
                if (
                    anc is not None
                    and anc != exec_target
                    and PurePosixPath(anc).name == "__init__.py"
                ):
                    reverse_rt_imports.setdefault((anc, "eager"), set()).add(
                        (exec_target, "full")
                    )

        def _record_dash_m_target(mod_name: str) -> None:
            exact_target = module_to_file.get(mod_name)
            if exact_target is None:
                return
            if PurePosixPath(exact_target).name == "__init__.py":
                # `python -m pkg` initializes `pkg/__init__.py` and
                # executes `pkg/__main__.py` per runpy.
                pkg_main = PurePosixPath(exact_target).with_name("__main__.py").as_posix()
                if pkg_main in all_targets:
                    _record_exec_module(mod_name, pkg_main)
                else:
                    _record_exec_module(mod_name, exact_target)
            else:
                _record_exec_module(mod_name, exact_target)

        # ast.walk traverses in BFS order, so parent Module/ClassDef/FunctionDef
        # nodes register their docstring ast.Constant ids before those constants
        # are visited.
        for node in ast.walk(tree):
            if isinstance(
                node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)
            ):
                if (
                    node.body
                    and isinstance(node.body[0], ast.Expr)
                    and isinstance(node.body[0].value, ast.Constant)
                    and isinstance(node.body[0].value.value, str)
                ):
                    doc_ids.add(id(node.body[0].value))
            elif not is_test_file and isinstance(node, ast.If):
                if not has_main and _is_main_guard_if(node):
                    has_main = True
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    all_deps.update(_resolve_mod(alias.name))
            elif isinstance(node, ast.ImportFrom):
                base_mod = _resolve_relative_module(rel, node.module, node.level)
                if base_mod:
                    all_deps.update(_resolve_mod(base_mod))
                    for alias in node.names:
                        if alias.name != "*":
                            all_deps.update(_resolve_mod(f"{base_mod}.{alias.name}"))
            elif can_launch and isinstance(node, (ast.List, ast.Tuple)):
                # Detect `["-m", "core.pkg.mod"]` subprocess module invocations.
                elts = node.elts
                for idx in range(len(elts) - 1):
                    cur, nxt = elts[idx], elts[idx + 1]
                    if (
                        isinstance(cur, ast.Constant)
                        and cur.value == "-m"
                        and isinstance(nxt, ast.Constant)
                        and isinstance(nxt.value, str)
                    ):
                        resolved = _resolve_mod(nxt.value)
                        _record_dash_m_target(nxt.value)
                        all_deps.update(resolved)
            elif isinstance(node, ast.Constant) and isinstance(node.value, str):
                # CI routing scripts (scripts/ci_*.py) list repo paths in static
                # routing tables rather than importing/executing them; edits to
                # scripts/ always fail closed via ALWAYS_FULL_PREFIXES, and real
                # imports in scripts/ci_*.py are still tracked above.
                if is_ci_routing_script:
                    continue
                text = node.value
                is_exec_str = can_launch and id(node) not in doc_ids
                if ".py" in text:
                    py_hits: set[str] = set()
                    if text in all_targets:
                        py_hits.add(text)
                    else:
                        for candidate in _REPO_PY_PATH_RE.findall(text):
                            if candidate in all_targets:
                                py_hits.add(candidate)
                    # Also resolve sibling/relative script filenames (e.g.
                    # Path(__file__).with_name("job_wrapper.py")) and bare
                    # non-test helper script names executed via subprocess.
                    rel_dir = PurePosixPath(rel).parent.as_posix()
                    for token in _PY_TOKEN_RE.findall(text):
                        if rel_dir and rel_dir != ".":
                            sibling = posixpath.normpath(f"{rel_dir}/{token}")
                            if sibling in all_targets:
                                py_hits.add(sibling)
                        base = PurePosixPath(token).name
                        if base in basename_to_non_test_files:
                            matches = basename_to_non_test_files[base]
                            all_deps.update(matches)
                            if is_exec_str and len(matches) == 1:
                                exec_deps.update(matches)
                    all_deps.update(py_hits)
                    if is_exec_str:
                        exec_deps.update(py_hits)
                if "." in text:
                    for dotted in _REPO_DOTTED_MOD_RE.findall(text):
                        all_deps.update(_resolve_mod(dotted))
                    if is_exec_str and "import " in text:
                        for inline_mod in _INLINE_IMPORT_RE.findall(text):
                            exact_target = module_to_file.get(inline_mod)
                            if exact_target is not None:
                                _record_exec_module(inline_mod, exact_target)
                        for import_clause in _INLINE_IMPORT_LIST_RE.findall(text):
                            for item in import_clause.split(","):
                                mod_tok = item.strip().split()[0] if item.strip() else ""
                                exact_target = module_to_file.get(mod_tok)
                                if exact_target is not None:
                                    _record_exec_module(mod_tok, exact_target)
                if is_exec_str and "-m" in text:
                    for dash_m_mod in _INLINE_DASH_M_RE.findall(text):
                        _record_dash_m_target(dash_m_mod)
                        all_deps.update(_resolve_mod(dash_m_mod))
                if is_exec_str and "import " in text:
                    for base_mod, names_clause in _INLINE_FROM_IMPORT_RE.findall(text):
                        matched_sub = False
                        for raw_item in names_clause.split(","):
                            parts_item = raw_item.strip().split()
                            if not parts_item:
                                continue
                            imported_name = parts_item[0]
                            sub_mod = f"{base_mod}.{imported_name}"
                            sub_target = module_to_file.get(sub_mod)
                            if sub_target is not None:
                                _record_exec_module(sub_mod, sub_target)
                                matched_sub = True
                        if not matched_sub:
                            base_target = module_to_file.get(base_mod)
                            if base_target is not None:
                                _record_exec_module(base_mod, base_target)

        if has_main:
            main_entrypoints.add(rel)

        # Build runtime-reachable forward import edges for non-test files,
        # skipping `if TYPE_CHECKING:` and separating `__init__.py` eager
        # package initialization from lazy `__getattr__` attribute access.
        if not is_test_file:
            is_init = PurePosixPath(rel).name == "__init__.py"
            modes = ("eager", "full") if is_init else ("full",)
            for mode in modes:
                rt_targets: set[tuple[str, str]] = set()
                for imp in _iter_runtime_import_nodes(tree.body, skip_getattr=(mode == "eager")):
                    if isinstance(imp, ast.Import):
                        for alias in imp.names:
                            parts = alias.name.split(".")
                            for length in range(1, len(parts)):
                                anc = module_to_file.get(".".join(parts[:length]))
                                if anc is not None:
                                    anc_mode = "eager" if PurePosixPath(anc).name == "__init__.py" else "full"
                                    rt_targets.add((anc, anc_mode))
                            target = module_to_file.get(alias.name)
                            if target is not None:
                                rt_targets.add((target, "full"))
                    elif isinstance(imp, ast.ImportFrom):
                        base_mod = _resolve_relative_module(rel, imp.module, imp.level)
                        if not base_mod:
                            continue
                        parts = base_mod.split(".")
                        for length in range(1, len(parts)):
                            anc = module_to_file.get(".".join(parts[:length]))
                            if anc is not None:
                                anc_mode = "eager" if PurePosixPath(anc).name == "__init__.py" else "full"
                                rt_targets.add((anc, anc_mode))
                        base_target = module_to_file.get(base_mod)
                        any_attr = False
                        for alias in imp.names:
                            if alias.name == "*":
                                any_attr = True
                            else:
                                sub_target = module_to_file.get(f"{base_mod}.{alias.name}")
                                if sub_target is not None:
                                    rt_targets.add((sub_target, "full"))
                                else:
                                    any_attr = True
                        if base_target is not None:
                            if PurePosixPath(base_target).name == "__init__.py":
                                rt_targets.add((base_target, "full" if any_attr else "eager"))
                            else:
                                rt_targets.add((base_target, "full"))
                if has_dynamic_import:
                    rel_dir = PurePosixPath(rel).parent.as_posix()
                    for text in _iter_runtime_string_constants(
                        tree.body, skip_getattr=(mode == "eager"), doc_ids=doc_ids
                    ):
                        if "." in text:
                            for dotted in _REPO_DOTTED_MOD_RE.findall(text):
                                parts = dotted.split(".")
                                for length in range(1, len(parts)):
                                    anc = module_to_file.get(".".join(parts[:length]))
                                    if anc is not None:
                                        anc_mode = "eager" if PurePosixPath(anc).name == "__init__.py" else "full"
                                        rt_targets.add((anc, anc_mode))
                                target = module_to_file.get(dotted)
                                if target is not None:
                                    rt_targets.add((target, "full"))
                        if ".py" in text:
                            if text in all_targets:
                                rt_targets.add((text, "full"))
                            else:
                                for candidate in _REPO_PY_PATH_RE.findall(text):
                                    if candidate in all_targets:
                                        rt_targets.add((candidate, "full"))
                            for token in _PY_TOKEN_RE.findall(text):
                                if rel_dir and rel_dir != ".":
                                    sibling = posixpath.normpath(f"{rel_dir}/{token}")
                                    if sibling in all_targets:
                                        rt_targets.add((sibling, "full"))
                                base = PurePosixPath(token).name
                                if base in basename_to_non_test_files and len(basename_to_non_test_files[base]) == 1:
                                    rt_targets.add((basename_to_non_test_files[base][0], "full"))
                rt_targets.discard((rel, mode))
                src_node = (rel, mode)
                for tgt_node in rt_targets:
                    reverse_rt_imports.setdefault(tgt_node, set()).add(src_node)

        all_deps.discard(rel)
        exec_deps.discard(rel)
        for target in all_deps:
            reverse_all.setdefault(target, set()).add(rel)
        for target in exec_deps:
            reverse_exec_refs.setdefault(target, set()).add(rel)

    sys_modules_mutating_tests: set[str] = set()
    for mutator in sys_modules_mutators:
        if is_unit_test_path(mutator):
            sys_modules_mutating_tests.add(mutator)
        else:
            # Propagate non-test `tests/` helpers that mutate `sys.modules` to
            # every unit test importing them.
            queue_m: deque[str] = deque([mutator])
            seen_m: set[str] = {mutator}
            while queue_m:
                cur_m = queue_m.popleft()
                for dep in reverse_all.get(cur_m, ()):
                    if dep.startswith("tests/") and dep not in seen_m:
                        seen_m.add(dep)
                        if is_unit_test_path(dep):
                            sys_modules_mutating_tests.add(dep)
                        else:
                            queue_m.append(dep)

    return _DependencyGraphs(
        reverse_all=reverse_all,
        reverse_rt_imports=reverse_rt_imports,
        reverse_exec_refs=reverse_exec_refs,
        main_entrypoints=frozenset(main_entrypoints),
        sys_modules_mutating_tests=frozenset(sys_modules_mutating_tests),
    )


def build_reverse_dependency_graph(
    repo_root: Path,
    *,
    extra_target_files: tuple[str, ...] = (),
) -> dict[str, set[str]]:
    """Build `{target_py: {dependent_py, ...}}` from AST imports and string literals.

    Raises `SyntaxError` or `OSError` on unreadable/unparseable repository Python
    files so callers fail closed to the full suite.
    """
    return _build_dependency_graphs(
        repo_root,
        extra_target_files=extra_target_files,
    ).reverse_all


def load_runtime_coverage_map(path: Path) -> RuntimeCoverageMap | None:
    """Load and strictly validate a runtime coverage snapshot JSON.

    Returns `None` when the file does not exist (allowing pure static-AST
    fallback in minimal repos). Raises `ValueError` or `OSError` when an
    existing file is unreadable, symlinked, or fails schema validation so
    callers fail closed to `mode="full"`.
    """
    if not path.exists() and not path.is_symlink():
        return None
    if path.is_symlink() or not path.is_file():
        raise ValueError(f"runtime coverage map must be a regular file: {path}")
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError("runtime coverage map root must be a JSON object")

    schema_version = raw.get("schema_version")
    if type(schema_version) is not int or schema_version != RUNTIME_MAP_SCHEMA_VERSION:
        raise ValueError(f"unsupported runtime coverage schema_version: {schema_version!r}")

    source_run_id = raw.get("source_run_id")
    if source_run_id is not None and type(source_run_id) is not int:
        raise ValueError(f"invalid source_run_id: {source_run_id!r}")

    source_commit = raw.get("source_commit")
    if not isinstance(source_commit, str):
        raise ValueError(f"invalid source_commit: {source_commit!r}")

    max_bounded = raw.get("max_bounded_tests")
    if type(max_bounded) is not int or max_bounded < MAX_SELECTED_FILES:
        raise ValueError(
            f"invalid max_bounded_tests ({max_bounded!r}); must be int >= {MAX_SELECTED_FILES}"
        )

    measured_raw = raw.get("measured_test_files")
    if (
        not isinstance(measured_raw, list)
        or not measured_raw
        or any(not isinstance(item, str) or not is_unit_test_path(item) for item in measured_raw)
    ):
        raise ValueError("measured_test_files must be a non-empty list of valid unit test paths")
    if len(set(measured_raw)) != len(measured_raw):
        raise ValueError("measured_test_files contains duplicate entries")

    measured_digests_raw = raw.get("measured_test_digests")
    if (
        not isinstance(measured_digests_raw, list)
        or len(measured_digests_raw) != len(measured_raw)
        or any(
            not isinstance(item, str) or _DIGEST_RE.match(item) is None
            for item in measured_digests_raw
        )
    ):
        raise ValueError(
            "measured_test_digests must match measured_test_files with 16-hex SHA-256 prefixes"
        )
    measured_test_digests = dict(zip(measured_raw, measured_digests_raw, strict=True))

    file_digests_raw = raw.get("file_digests")
    if not isinstance(file_digests_raw, dict):
        raise ValueError("file_digests must be a JSON object")
    file_digests: dict[str, str] = {}
    for rel, digest in file_digests_raw.items():
        if (
            not isinstance(rel, str)
            or not well_formed(rel)
            or not isinstance(digest, str)
            or _DIGEST_RE.match(digest) is None
        ):
            raise ValueError(f"invalid file_digests entry: {rel!r}")
        file_digests[rel] = digest

    unbounded_raw = raw.get("unbounded_modules")
    if not isinstance(unbounded_raw, list) or any(
        not isinstance(item, str) or not well_formed(item) or not item.endswith(".py")
        for item in unbounded_raw
    ):
        raise ValueError("unbounded_modules must be a list of valid repo .py paths")
    if len(set(unbounded_raw)) != len(unbounded_raw):
        raise ValueError("unbounded_modules contains duplicate entries")
    unbounded_set = frozenset(unbounded_raw)

    mapping_raw = raw.get("module_to_tests")
    if not isinstance(mapping_raw, dict):
        raise ValueError("module_to_tests must be a JSON object")

    num_tests = len(measured_raw)
    module_to_tests: dict[str, frozenset[str]] = {}
    for mod, indices in mapping_raw.items():
        if not isinstance(mod, str) or not well_formed(mod) or not mod.endswith(".py"):
            raise ValueError(f"invalid module key in module_to_tests: {mod!r}")
        if mod in unbounded_set:
            raise ValueError(f"module appears in both unbounded_modules and module_to_tests: {mod}")
        if (
            not isinstance(indices, list)
            or not indices
            or len(indices) > max_bounded
            or any(type(i) is not int or i < 0 or i >= num_tests for i in indices)
        ):
            raise ValueError(f"invalid test index list for module {mod}")
        if len(set(indices)) != len(indices):
            raise ValueError(f"duplicate test indices for module {mod}")
        module_to_tests[mod] = frozenset(measured_raw[i] for i in indices)

    return RuntimeCoverageMap(
        source_run_id=source_run_id,
        source_commit=source_commit,
        max_bounded_tests=max_bounded,
        measured_test_files=frozenset(measured_raw),
        measured_test_digests=measured_test_digests,
        file_digests=file_digests,
        unbounded_modules=unbounded_set,
        module_to_tests=module_to_tests,
    )


def _reverse_closure_nodes(
    seeds: list[str] | tuple[str, ...],
    reverse_all: dict[str, set[str]],
) -> set[str]:
    visited: set[str] = set(seeds)
    queue: deque[str] = deque(seeds)
    while queue:
        current = queue.popleft()
        for dep in reverse_all.get(current, ()):
            if dep not in visited:
                visited.add(dep)
                queue.append(dep)
    return visited


def _static_test_closure(
    seeds: list[str] | tuple[str, ...],
    reverse_all: dict[str, set[str]],
    target_tests: set[str] | frozenset[str],
) -> set[str]:
    return _reverse_closure_nodes(seeds, reverse_all) & set(target_tests)


def _transitive_runtime_import_callers(
    seed: str,
    reverse_rt_imports: dict[tuple[str, str], set[tuple[str, str]]],
) -> set[str]:
    """Return all non-test modules that transitively import `seed` at runtime."""
    start = (seed, "full")
    visited: set[tuple[str, str]] = {start}
    queue: deque[tuple[str, str]] = deque([start])
    while queue:
        current = queue.popleft()
        if current[0] in _TOP_LEVEL_APP_ENTRYPOINTS:
            continue
        for dep in reverse_rt_imports.get(current, ()):
            if dep not in visited:
                visited.add(dep)
                queue.append(dep)
    return {rel for rel, _mode in visited}


def _direct_and_test_helper_dependents(
    seed: str,
    reverse_all: dict[str, set[str]],
    discovered_set: set[str],
) -> set[str]:
    """Return unit tests that directly reference `seed` or import a non-test `tests/` helper that does.

    Stops at discovered unit-test files rather than walking test-to-test edges:
    a second test file that imports a helper from a test file containing only a
    string-literal path fixture does not execute `seed`, whereas any test file
    that actually executes `seed` via another test file is already recorded in
    the runtime map (or tracked via `stale_tests` if modified since snapshot).
    """
    selected: set[str] = set()
    visited_helpers: set[str] = set()
    queue: deque[str] = deque()
    for dep in reverse_all.get(seed, ()):
        if dep in discovered_set:
            selected.add(dep)
        elif dep.startswith("tests/") and dep not in visited_helpers:
            visited_helpers.add(dep)
            queue.append(dep)
    while queue:
        current = queue.popleft()
        for dep in reverse_all.get(current, ()):
            if dep in discovered_set:
                selected.add(dep)
            elif dep.startswith("tests/") and dep not in visited_helpers:
                visited_helpers.add(dep)
                queue.append(dep)
    return selected


def _evaluate_runtime_snapshot_drift(
    *,
    repo_root: Path,
    discovered: list[str],
    runtime_map: RuntimeCoverageMap,
    changed_product_py: list[str],
) -> tuple[bool, set[str], set[str]]:
    """Compare live repo file digests against `runtime_map` to detect drift since `source_commit`.

    Returns `(runtime_fresh, stale_tests, changed_non_test_modules)`.
    - Any change to `pyproject.toml`, `uv.lock`, or non-test `tests/` helpers/
      conftest/fixtures invalidates the snapshot (`runtime_fresh=False`).
    - Any added or modified unit test enters `stale_tests`.
    - Any added or modified non-test module enters `changed_non_test_modules`
      (and if bounded in `runtime_map`, its recorded tests also enter
      `stale_tests`).
    - If `len(stale_tests) > MAX_UNMEASURED_TEST_FILES`, returns `runtime_fresh=False`.
    """
    discovered_set = set(discovered)
    current_non_test = collect_snapshot_file_digests(repo_root)
    snap_non_test = runtime_map.file_digests

    # Baseline environment, test support, config/storage, and main.py files are
    # not tracked in `module_to_tests`; any addition, removal, or edit can flip
    # branches in arbitrary tests and invalidates the snapshot conservatively.
    def _is_global_invalidation_path(rel: str) -> bool:
        return (
            rel in SNAPSHOT_ENV_GUARD_FILES
            or rel == "main.py"
            or rel.startswith(("tests/", "config/", "storage/"))
        )

    for rel in set(current_non_test) | set(snap_non_test):
        if _is_global_invalidation_path(rel) and current_non_test.get(rel) != snap_non_test.get(rel):
            return False, set(), set()
        if rel in snap_non_test and rel not in current_non_test:
            # A non-test module recorded at snapshot time was deleted before this
            # PR (e.g., flipping `try: import old except ImportError: import leaf`).
            # Conservatively invalidate the snapshot to pure static-AST closure.
            return False, set(), set()
        if rel not in snap_non_test and rel in current_non_test:
            # A non-test module was added after the snapshot (which can satisfy a
            # previously caught `ImportError` in an unchanged consumer and enable a
            # code path into `prod`). Conservatively invalidate the snapshot.
            return False, set(), set()

    stale_tests: set[str] = set()
    for test_rel in discovered:
        expected = runtime_map.measured_test_digests.get(test_rel)
        if expected is None or file_content_digest(repo_root / test_rel) != expected:
            stale_tests.add(test_rel)

    changed_product_set = set(changed_product_py)
    changed_non_test: set[str] = set()
    for rel, digest in current_non_test.items():
        if _is_global_invalidation_path(rel):
            continue
        if snap_non_test.get(rel) != digest:
            if rel not in changed_product_set and rel in runtime_map.unbounded_modules:
                # An unbounded module (> 80 tests) changed since the snapshot and
                # may alter branches in tests that loaded it -> invalidate snapshot.
                return False, set(), set()
            changed_non_test.add(rel)
            if rel not in changed_product_set and rel in runtime_map.module_to_tests:
                stale_tests.update(runtime_map.module_to_tests[rel] & discovered_set)

    if len(stale_tests) > MAX_UNMEASURED_TEST_FILES:
        return False, stale_tests, changed_non_test

    return True, stale_tests, changed_non_test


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
    used_runtime_map = False

    # Pure ios/ PR with no Python changes avoids full-repo AST parsing.
    if changed_ios_files:
        selected.update(select_ios_contract_tests(repo_root, discovered))

    needs_ast = bool(changed_unit_tests or deleted_unit_tests or changed_product_py or changed_ios_py)
    if needs_ast:
        runtime_map: RuntimeCoverageMap | None = None
        stale_tests: set[str] = set()
        changed_non_test: set[str] = set()
        runtime_fresh = False
        if changed_product_py:
            try:
                runtime_map = load_runtime_coverage_map(repo_root / DEFAULT_RUNTIME_MAP_PATH)
                if runtime_map is not None:
                    runtime_fresh, stale_tests, changed_non_test = _evaluate_runtime_snapshot_drift(
                        repo_root=repo_root,
                        discovered=discovered,
                        runtime_map=runtime_map,
                        changed_product_py=changed_product_py,
                    )
            except (OSError, ValueError) as exc:
                return TiaPlan(
                    "full",
                    f"runtime coverage map invalid ({type(exc).__name__}: {exc}); failing closed",
                )
            if runtime_map is not None and runtime_fresh:
                for prod in changed_product_py:
                    if prod in runtime_map.unbounded_modules:
                        return TiaPlan(
                            "full",
                            f"runtime coverage for {prod} exceeds {runtime_map.max_bounded_tests} "
                            "test files; using full 8 shards",
                        )

        try:
            graphs = _build_dependency_graphs(
                repo_root,
                extra_target_files=tuple(deleted_unit_tests),
            )
        except (OSError, SyntaxError, ValueError) as exc:
            return TiaPlan("full", f"AST dependency graph failed ({type(exc).__name__}); failing closed")
        reverse = graphs.reverse_all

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

        # Test files and ios/*.py changes always use full static-AST closure.
        non_product_seeds = [*changed_unit_tests, *changed_ios_py]
        if non_product_seeds:
            selected.update(_static_test_closure(non_product_seeds, reverse, discovered_set))

        if changed_unit_tests or deleted_unit_tests:
            for guard in TESTS_TREE_GUARD_TESTS:
                if guard in discovered_set:
                    selected.add(guard)
            if any(t in scenario_cited for t in changed_unit_tests):
                if SCENARIO_CITATION_TEST in discovered_set:
                    selected.add(SCENARIO_CITATION_TEST)

        if changed_product_py:
            if runtime_map is None or not runtime_fresh:
                # No snapshot or invalidated/stale snapshot -> pure static-AST fallback.
                selected.update(_static_test_closure(changed_product_py, reverse, discovered_set))
            else:
                def _propagate_module(mod: str, *, reason_prefix: str) -> TiaPlan | None:
                    if mod in runtime_map.unbounded_modules:
                        return TiaPlan(
                            "full",
                            f"{reason_prefix} {mod} exceeds {runtime_map.max_bounded_tests} "
                            "runtime tests; using full 8 shards",
                        )
                    mod_rt = runtime_map.module_to_tests.get(mod)
                    if mod_rt is None:
                        selected.update(_static_test_closure([mod], reverse, discovered_set))
                        return None
                    active_mod_rt = mod_rt & discovered_set
                    if not active_mod_rt:
                        selected.update(_static_test_closure([mod], reverse, discovered_set))
                        return None
                    selected.update(active_mod_rt)
                    selected.update(_direct_and_test_helper_dependents(mod, reverse, discovered_set))
                    return None

                for prod in changed_product_py:
                    rt_tests = runtime_map.module_to_tests.get(prod)
                    if rt_tests is None:
                        # Brand-new or unobserved module in master -> pure static-AST fallback.
                        selected.update(_static_test_closure([prod], reverse, discovered_set))
                        continue
                    active_rt = rt_tests & discovered_set
                    if not active_rt:
                        # All recorded runtime tests disappeared since snapshot -> pure static-AST fallback.
                        selected.update(_static_test_closure([prod], reverse, discovered_set))
                        continue

                    used_runtime_map = True
                    selected.update(active_rt)
                    selected.update(_direct_and_test_helper_dependents(prod, reverse, discovered_set))

                    # Fixed-point subprocess-execution soundness: starting from `prod`,
                    # repeatedly walk transitive runtime imports (including literal
                    # dynamic imports in workers) to locate `__main__` entrypoints and
                    # explicit `-m`/inline-import subprocess targets, propagate every
                    # launcher's coverage (failing closed if unbounded), and enqueue
                    # each launcher so nested `outer -> launcher -> worker -> leaf`
                    # chains are traversed to a fixed point.
                    subproc_queue: deque[str] = deque([prod])
                    processed_subproc_seeds: set[str] = {prod}
                    propagated_launchers: set[str] = set()
                    while subproc_queue:
                        cur_seed = subproc_queue.popleft()
                        rt_callers = _transitive_runtime_import_callers(
                            cur_seed, graphs.reverse_rt_imports
                        )
                        exec_targets = {cur_seed}
                        for caller in sorted(rt_callers):
                            if caller in _TOP_LEVEL_APP_ENTRYPOINTS:
                                continue
                            has_launcher = bool(graphs.reverse_exec_refs.get(caller))
                            if PurePosixPath(caller).name == "__init__.py" and not has_launcher:
                                continue
                            is_exec_target = (
                                has_launcher
                                or (
                                    caller in graphs.main_entrypoints
                                    and not caller.startswith("scripts/")
                                )
                            )
                            if is_exec_target:
                                exec_targets.add(caller)
                                if (
                                    caller != prod
                                    and caller in graphs.main_entrypoints
                                    and not caller.startswith("scripts/")
                                    and (has_launcher or caller not in runtime_map.unbounded_modules)
                                ):
                                    selected.update(
                                        _direct_and_test_helper_dependents(
                                            caller, reverse, discovered_set
                                        )
                                    )

                        for target in sorted(exec_targets):
                            for launcher in sorted(graphs.reverse_exec_refs.get(target, ())):
                                if launcher == prod or launcher in propagated_launchers:
                                    continue
                                propagated_launchers.add(launcher)
                                if launcher in discovered_set:
                                    selected.add(launcher)
                                    continue
                                if launcher.startswith("tests/"):
                                    selected.update(
                                        _direct_and_test_helper_dependents(
                                            launcher, reverse, discovered_set
                                        )
                                    )
                                    continue
                                fail_plan = _propagate_module(
                                    launcher,
                                    reason_prefix=f"subprocess/script caller of {target}",
                                )
                                if fail_plan is not None:
                                    return fail_plan
                                if launcher not in processed_subproc_seeds:
                                    processed_subproc_seeds.add(launcher)
                                    subproc_queue.append(launcher)

                    # Snapshot-drift and sys.modules-mutation soundness: include any
                    # added/modified/invalidated unit test OR any test that mutates/
                    # context-restores `sys.modules` (where end-of-file telemetry can
                    # miss removed imports) that statically reaches `prod`, and
                    # propagate any non-test module modified since the snapshot that
                    # statically reaches `prod` (failing closed if unbounded).
                    static_fallback_tests = stale_tests | (
                        graphs.sys_modules_mutating_tests & discovered_set
                    )
                    if static_fallback_tests or changed_non_test:
                        rev_nodes = _reverse_closure_nodes([prod], reverse)
                        if static_fallback_tests:
                            selected.update(static_fallback_tests & rev_nodes)
                        for mod in sorted((changed_non_test & rev_nodes) - {prod}):
                            fail_plan = _propagate_module(
                                mod,
                                reason_prefix=f"modified dependency of {prod}",
                            )
                            if fail_plan is not None:
                                return fail_plan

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
        categories.append("product-python[runtime+static]" if used_runtime_map else "leaf-python")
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
