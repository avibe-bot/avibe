#!/usr/bin/env python3
"""Publish program layers: one green commit of `master` becomes one signed layer.

`.github/workflows/program-layer.yml` runs these steps, each in its own job:

- ``admit``    decides whether a commit may become a layer, over which sealed
               versions, and what it touches. It needs no secret.
- ``fetch``    brings the two wheels a layer is made from.
- ``assemble`` lays out the layer's files. It needs no secret and runs nothing
               of the layer.
- ``sign``     admits again, assembles again from the same wheel, and signs the
               list of files and the index. Only this step holds the layer key.
- ``control``  signs an index that stops, resumes, withdraws or rehearses.
- ``publish``  writes what was signed to the mirror. It holds no signing key.
- ``keys``     builds the root key's statement, for the person who holds it.
- ``touches``  names the kinds of a set of paths, for whoever merges.

A layer is the wheel that the full run of that very commit built and tested.
Every file of it that has a place in Git is compared with Git before signing,
and nothing else is accepted but the web pages, which that same run built, and
the few files a release generates. See docs/plans/program-layer.md.

Standard library only: it runs as ``python3 -I`` before anything is installed.
"""

from __future__ import annotations

import argparse
import ast
import base64
import contextlib
import hashlib
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import tomllib
import urllib.error
import urllib.request
import zipfile
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Sequence

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "desktop" / "program-layer")]

import _avibe_program_layer as loader  # noqa: E402
from scripts import ci_release_backstop as backstop  # noqa: E402

REPOSITORY = "avibe-bot/avibe"
BASE_URL = "https://dl.avibe.bot/program"
PREFIX = "program/"
SEAL = ROOT / "desktop" / "program-layer"
KEY_NAME = "PROGRAM_LAYER"

#: What needs a person's yes before it travels in a layer, by path.
KINDS = {
    "vault": r"(?:core|vibe|storage)/[^/]*(?:vault|avault)[^/]*(?:\.py$|/)|ui/src/lib/(?:vault|useProtectedVault)[^/]*$",
    # A fault in one of these shuts every device out, or takes one person for another. The Web
    # server itself is not here: the look from outside after the change is for all of it.
    "sign-in": r"(?:core|vibe|storage)/(?:remote_|login_|direct_|tunnel_|personal_claim|binding_(?:reset|admission)\.py$"
    r"|(?:authorization|native_oauth_store|browser_account_authority|instance_address|account_session_revoke|system_secrets"
    r"|device_registry|known_devices|device_guard|device_account_signout)\.py$)",
}
#: The settings file: an older program has to read what a newer one wrote.
SETTINGS = "config/v2_config.py"
_TEST_FILE_RE = re.compile(r"\.test\.tsx?$")

#: The same in every sealed Runtime a layer lies over: what only a new app can change.
_SAME_FILES = ("uv.lock", "desktop/runtime-sources.json", "scripts/show_runtime_source_pin.json")
_ROOTS = "desktop/program-layer/roots.json"
_SHELL = ("desktop/src-tauri/src/", "desktop/runtime-host/src/")
_PROGRAM = ("vibe/", "core/", "config/", "modules/", "storage/", "ui/src/", "main.py")
#: What shapes the database: the migrations, the models and the one file that builds a table without a
#: statement; the epochs (`_STAMPED`) by which an older program accepts or refuses it; and, in the whole
#: program, every statement of this form.
_DATABASE = ("storage/alembic/versions", "storage/models.py", "storage/device_pool_erase.py")
_MIGRATIONS = "storage/alembic/versions/"
_CLIENT = "core/program_layer.py"
#: Named in a layer's list when it brings a migration. Found by comparing commits, so it is not in `KINDS`:
#: no merge needs a mark for it, and no layer that touches anything installs itself.
DATABASE = "database"
_SHAPES = r"(create|alter|drop)[[:space:]]+((virtual|unique)[[:space:]]+)*(table|index|trigger|view)"
_SHAPES_RE = re.compile(_SHAPES.replace("[[:space:]]", r"\s"), re.IGNORECASE)
#: These run the migrations and mend old rows at a start. Going back brings the program back and not
#: a row they rewrote, so in them every statement that writes is compared as well.
_RUNS_MIGRATIONS = ("storage/alembic/env.py", "storage/migrations.py", "storage/migration_policy.py", "storage/compatibility.py")
_REWRITES_RE = re.compile(r"\b(update\s+\S+\s+set|delete\s+from|insert\s+(or\s+\w+\s+)?into|replace\s+into)\b", re.IGNORECASE)
_TAG_RE = re.compile(r"(?:gh-)?v[0-9]+\.[0-9]+\.[0-9]+(?:rc[0-9]+)?")
#: The owner's GitHub account, which everybody merges with. Its number is the same for every reader; the
#: comment's `author_association` is not: a private membership shows as MEMBER to members only, never to this workflow.
_MERGES_AS = 5381613
_CONSENT_RE = re.compile(r"program-layer consent ([0-9a-f]{40}) ((?:deputy|steward) [0-9]+(?: (?:deputy|steward) [0-9]+)?)")

_PACKAGES = frozenset({"vibe", "core", "config", "modules", "storage", "avibe_device"})
_IN_GIT = {"vibe/builtin_skills_source/": "skills/", "avibe_device/": "packaging/avibe-device/avibe_device/"}
_STAMPED = "storage/compatibility.py"
_STAMP_RE = re.compile(rb"^VERIFIED_PREDECESSOR_EPOCH: int \| None = (?:None|[1-9][0-9]*)$", re.MULTILINE)
_PAGES = "vibe/ui/dist/"
_FROM_BASE = "vibe/show_runtime_manifest.json"
_VERSION_FILE = "vibe/_version.py"
_NATIVE_MAGIC = (b"\x7fELF", b"MZ", b"\xcf\xfa\xed\xfe", b"\xce\xfa\xed\xfe", b"\xca\xfe\xba\xbe", b"\xca\xfe\xba\xbf")
_NAME_RE = re.compile(r"[0-9]{1,12}-[0-9a-f]{12}")
_INDEX_CACHE = "public, max-age=30"
INDEX_ATTEMPTS = 5
_FILE_CACHE = "public, max-age=31536000, immutable"


class LayerError(RuntimeError):
    """This commit does not become a layer, or this document is not published."""


def _git(*arguments: str, repo: Path = ROOT, nothing: int = 0) -> bytes:
    """`nothing` is the exit code by which a search says that it found nothing."""

    result = subprocess.run(["git", "-C", str(repo), *arguments], capture_output=True, timeout=120)
    if result.returncode not in (0, nothing):
        raise LayerError(f"git {arguments[0]} failed: {result.stderr.decode(errors='replace').strip()[:200]}")
    return result.stdout


def _at(revision: str, path: str, *, repo: Path) -> bytes | None:
    if not _git("ls-tree", revision, "--", path, repo=repo).strip():
        return None
    return _git("show", f"{revision}:{path}", repo=repo)


def touches(paths: Iterable[str]) -> list[str]:
    """The kinds these paths belong to, in the client's order."""

    paths = [path for path in paths if not _TEST_FILE_RE.search(path)]
    return [kind for kind, pattern in KINDS.items() if any(re.match(pattern, path) for path in paths)]


def needs_consent(paths: Iterable[str]) -> bool:
    paths = list(paths)
    return bool(touches(paths)) or SETTINGS in paths


# ----- admission --------------------------------------------------------------


@dataclass(frozen=True)
class Merge:
    """One commit of `master`, its place there and the files it changed."""

    place: int
    sha: str
    files: tuple[str, ...]


@dataclass(frozen=True)
class Plan:
    """What the signed list and the index say about a layer, and where its parts come from."""

    name: str
    version: str
    source_sha: str
    over: dict[str, int]
    touched: dict[str, int]
    #: The yes found for each new merge that needs one, with its letter's number, for whoever compares the two.
    consents: list[dict[str, Any]]
    base_tag: str
    run_id: int
    run_attempt: int


def merges_since(revision: str, source_sha: str, *, repo: Path) -> list[Merge]:
    """The merges after `revision` up to `source_sha`, newest first."""

    place = int(_git("rev-list", "--count", "--first-parent", source_sha, repo=repo))
    raw = _git(
        "log", "--first-parent", "-m", "--no-renames", "--name-only", "-z", "--format=%x01%H", f"{revision}..{source_sha}",
        repo=repo,
    ).decode()
    merges = []
    for block in raw.split("\x01")[1:]:
        sha, *files = [part.strip("\n") for part in block.split("\0")]
        merges.append(Merge(place - len(merges), sha, tuple(name for name in files if name)))
    return merges


def _dependencies(project: bytes) -> tuple[Any, ...]:
    table = tomllib.loads(project.decode())["project"]
    return table.get("requires-python"), tuple(sorted(table.get("dependencies", ())))


def _version(tag: str) -> str:
    from scripts.release_package_version import package_version_from_release_tag

    return package_version_from_release_tag(tag)


def _version_key(tag: str) -> tuple[int, ...]:
    core, _, candidate = _version(tag).partition("rc")
    return *map(int, core.split(".")), int(candidate) if candidate else 1 << 30


def _said(node: ast.Constant | ast.JoinedStr) -> str:
    """What a string says, with a mark where an f-string puts something in."""

    parts = node.values if isinstance(node, ast.JoinedStr) else [node]
    return "".join(part.value if isinstance(part, ast.Constant) and isinstance(part.value, str) else "{}" for part in parts)


def shapes_database(revision: str, *, repo: Path) -> tuple[bytes, frozenset[str]]:
    """What gives the database its form at `revision`: the migrations, and every such statement elsewhere.

    Some stores add their columns and triggers when they are opened, outside the
    migrations. Their statements are compared, not their files: most changes to
    those files, and to the ones that run the migrations, leave the database
    alone. In the latter the statements that rewrite rows count too. The check
    before signing compares a real database as well.
    """

    migrations = _git("ls-tree", revision, "--", *_DATABASE, repo=repo)
    statements = set()
    found = _git("grep", "-lziE", _SHAPES, revision, "--", *_PROGRAM, repo=repo, nothing=1).decode().split("\0")
    for path in {*(name.partition(":")[2] for name in found), *_RUNS_MIGRATIONS}:
        if not path.endswith(".py") or path.startswith(_DATABASE):
            continue
        tree = ast.parse(_at(revision, path, repo=repo) or b"")
        if path == _STAMPED:
            statements |= {ast.unparse(node) for node in tree.body if isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign))}
        spoken = {id(node.value) for node in ast.walk(tree) if isinstance(node, ast.Expr)}  # Docstrings.
        for node in ast.walk(tree):
            if not isinstance(node, (ast.Constant, ast.JoinedStr)) or id(node) in spoken:
                continue
            if _SHAPES_RE.search(text := _said(node)) or path in _RUNS_MIGRATIONS and _REWRITES_RE.search(text):
                statements.add(ast.unparse(node))
    return migrations, frozenset(statements)


def _constant(source: bytes | None, name: str) -> Any:
    """The literal a module gives this name at its top, or None."""

    for node in ast.parse(source or b"").body:
        targets = node.targets if isinstance(node, ast.Assign) else [node.target] if isinstance(node, ast.AnnAssign) else []
        if any(isinstance(target, ast.Name) and target.id == name for target in targets):
            try:
                return ast.literal_eval(node.value)
            except ValueError:
                return None
    return None


def database_fits(tag: str, source_sha: str, *, repo: Path) -> bool:
    """Whether the app sealed at `tag` can go on using the database after this commit's program has run.

    Its form is the same, or it only gained something: new migrations beside
    untouched old ones, each declared additive, and the models that go with
    them. An older program opens such a database (storage/compatibility.py).
    The declaration is proven by `check`, with the program's own policy and a
    real database, there and back. The sealed app must know the kind: only then
    does it say what the change touches, and refuse it without a copy.
    """

    (before, statements), (after, later) = (shapes_database(revision, repo=repo) for revision in (tag, source_sha))
    if statements != later:
        return False
    if before == after:
        return True
    words = _git("diff", "--name-status", "--no-renames", "-z", tag, source_sha, "--", *_DATABASE, repo=repo).decode().split("\0")
    changed = dict(zip(words[1::2], words[::2]))
    migrations = [path for path in changed if path.startswith(_MIGRATIONS)]
    return (
        bool(migrations)
        and set(changed) - set(migrations) <= {"storage/models.py"}
        and all(changed[path] == "A" and _constant(_at(source_sha, path, repo=repo), "MIGRATION_COMPATIBILITY") == "additive" for path in migrations)
        and DATABASE in (_constant(_at(tag, _CLIENT, repo=repo), "TOUCHES") or ())
    )


def carries_over(tag: str, source_sha: str, merges: Sequence[Merge], *, repo: Path) -> bool:
    """Whether a layer of this commit may lie over the app sealed at `tag`.

    The app must know the root key and hold the same packages, tools and Python.
    Whoever goes back must be able to use the database he finds. And no merge
    may have changed the app's shell and the program together.
    """

    roots = _at(tag, _ROOTS, repo=repo)
    if roots is None or not loader._key_map(json.loads(roots)["roots"]).items() & _roots().items():
        return False
    if any(_at(tag, path, repo=repo) != _at(source_sha, path, repo=repo) for path in _SAME_FILES):
        return False
    if _dependencies(_at(tag, "pyproject.toml", repo=repo) or b"") != _dependencies(_at(source_sha, "pyproject.toml", repo=repo) or b""):
        return False
    if not database_fits(tag, source_sha, repo=repo):
        return False
    return not any(
        any(path.startswith(_SHELL) for path in merge.files) and any(path.startswith(_PROGRAM) for path in merge.files)
        for merge in merges
    )


def _consent(api: Any, merge: Merge, number: int, head_sha: str, merged_at: Any) -> dict[str, Any]:
    """The gate deputy's or the steward's yes to this very head, as `merge-pr.sh` wrote it before it merged."""

    for comment in backstop._paged(api, f"issues/{number}/comments", query={}):
        found = _CONSENT_RE.fullmatch(str(comment.get("body", "")).strip())
        if (
            found and found[1] == head_sha
            and (comment.get("user") or {}).get("id") == _MERGES_AS
            and comment.get("created_at") == comment.get("updated_at")
            and backstop._timestamp(comment.get("created_at"), context="comment time") <= merged_at
        ):
            return {"pull": number, "head": head_sha, "by": found[2]}
    what = ", ".join([*touches(merge.files), *(["settings"] if SETTINGS in merge.files else [])])
    raise LayerError(f"#{number} touches {what} and carries no consent from before its merge; the next RC brings it")


def _published_wheel(api: Any, tag: str) -> bool:
    release = api.get_optional(f"releases/tags/{tag}")
    name = f"avibe_os-{_version(tag)}-py3-none-any.whl"
    return bool(release) and not release.get("draft") and any(
        asset.get("name") == name and asset.get("state") == "uploaded" for asset in release.get("assets", ())
    )


def admit(source_sha: str, *, api: Any, index: Mapping[str, Any], repo: Path = ROOT) -> Plan:
    """The plan for a layer of this commit, or `LayerError` with the reason there is none."""

    source_sha = backstop._sha(source_sha, context="source")
    if index["hold"]:
        raise LayerError("publishing is stopped; `resume` starts it again")
    place = int(_git("rev-list", "--count", "--first-parent", source_sha, repo=repo))
    published = index.get("place", 0)
    if place <= published:
        raise LayerError(f"place {place} is not after {published}, the newest layer")
    backstop._require_on_master(api, source_sha)
    proof, state, run_id, _jobs = backstop._backstop(api, source_sha)
    if proof is None:
        raise LayerError(f"the full run of {source_sha} is {state} (run {run_id})")

    merged = _git("tag", "--merged", source_sha, "--list", "v*", "gh-v*", repo=repo).decode().split()
    tags = sorted((tag for tag in merged if _TAG_RE.fullmatch(tag)), key=_version_key, reverse=True)[:12]
    # Over the newest released app alone. What came into it without a mark reaches an older app by that release and
    # not by a layer: whoever still runs the older one installs the release first.
    base = next((tag for tag in tags if _published_wheel(api, tag)), None)
    merges = merges_since(base, source_sha, repo=repo) if base else []
    if base is None or not carries_over(base, source_sha, merges, repo=repo):
        raise LayerError("no released app can carry this commit; the next RC brings it")

    sealed = place - len(merges)
    touched: dict[str, int] = {}
    for merge in merges:
        for kind in (*touches(merge.files), *([DATABASE] if any(path.startswith(_MIGRATIONS) for path in merge.files) else [])):
            touched.setdefault(kind, merge.place)
    consents = []
    for merge in merges:
        if merge.place > published:
            number, head_sha, merged_at = backstop._merged_pull(api, merge.sha)
            if needs_consent(merge.files):
                consents.append(_consent(api, merge, number, head_sha, merged_at))
    return Plan(
        name=f"{place}-{source_sha[:12]}", version=f"{_version(base)}.post{place}", source_sha=source_sha,
        over={_version(base): sealed}, touched=touched, consents=consents, base_tag=base, run_id=proof.run_id, run_attempt=proof.run_attempt,
    )


# ----- the files --------------------------------------------------------------


def fetch(plan: Plan, output: Path) -> None:
    """The wheel of this commit's full run, by that run's own record of it, and the released app's."""

    from scripts import release_workflow_artifacts as artifacts
    from scripts.desktop_release import published_wheel
    from scripts.release_asset_download import download_to_path

    run_id = str(plan.run_id)
    for attempt in range(plan.run_attempt, 0, -1):
        # Running only the failed jobs again leaves the wheel to the attempt that built it.
        run = artifacts.gh_json(REPOSITORY, f"actions/runs/{run_id}/attempts/{attempt}")
        try:
            job = artifacts.successful_job(REPOSITORY, run_id, attempt, "build-linux-artifacts", run_started_at=run["run_started_at"])
        except artifacts.ArtifactError:
            continue
        if job is not None:
            break
    else:
        raise LayerError(f"run {run_id} holds no wheel")
    found = artifacts.artifact_for_job(REPOSITORY, run_id, plan.source_sha, "vibe-wheel-linux", job)
    artifacts.download_verified(REPOSITORY, found, output / "wheel")

    base = published_wheel(plan.base_tag)
    if base is None:
        raise LayerError(f"{plan.base_tag} has no published wheel")
    (output / "base").mkdir(parents=True)
    path = output / "base" / base["name"]
    download_to_path(f"https://github.com/{REPOSITORY}/releases/download/{plan.base_tag}/{base['name']}", path, max_bytes=256 * 1024 * 1024)
    if hashlib.sha256(path.read_bytes()).hexdigest() != base["sha256"]:
        raise LayerError(f"{base['name']} is not what its release names")


def _place_in_git(name: str) -> str:
    if name == "vibe/service_main.py":
        return "main.py"
    for prefix, place in _IN_GIT.items():
        if name.startswith(prefix):
            return place + name[len(prefix) :]
    return name


def _wheel_files(wheel: Path) -> dict[str, bytes]:
    with zipfile.ZipFile(wheel) as archive:
        files = {entry.filename: archive.read(entry) for entry in archive.infolist() if not entry.is_dir()}
        if len(files) != sum(not entry.is_dir() for entry in archive.infolist()):
            raise LayerError(f"{wheel.name} names a file twice")
    return files


def _dist_info(files: Mapping[str, bytes], name: str) -> bytes:
    found = [path for path in files if re.fullmatch(rf"avibe_os-[^/]+\.dist-info/{re.escape(name)}", path)]
    if len(found) != 1:
        raise LayerError(f"the wheel holds no {name}")
    return files[found[0]]


def layer_files(plan: Plan, wheel: Path, base_wheel: Path, *, repo: Path = ROOT) -> dict[str, bytes]:
    """Every file of the layer but its bytecode, each proved to be this commit's.

    The full run stamps a placeholder version and a placeholder Show Runtime
    into its wheel. The version becomes the layer's; the Show Runtime manifest,
    the package's metadata and the one build stamp are the base release's,
    whose packages and Show Runtime this layer runs with.
    """

    built, base = _wheel_files(wheel), _wheel_files(base_wheel)
    listed = _git("ls-tree", "-r", "-z", plan.source_sha, repo=repo).decode().split("\0")
    blobs = {}
    for line in filter(None, listed):
        about, path = line.split("\t", 1)
        mode, _kind, blob = about.split()
        blobs[path] = (mode, blob)

    layer: dict[str, bytes] = {}
    for name, data in built.items():
        top = name.split("/")[0]
        if name in (_VERSION_FILE, _FROM_BASE) or re.fullmatch(r"avibe_os-[^/]+\.dist-info", top):
            continue
        if top not in _PACKAGES or "/" not in name:
            raise LayerError(f"{name} is not part of the program")
        if data.startswith(_NATIVE_MAGIC) or name.endswith((".so", ".pyd", ".dylib", ".dll", ".pth", ".pyc")):
            raise LayerError(f"{name} is native code or runs by itself")
        if not name.startswith(_PAGES):
            mode, blob = blobs.get(_place_in_git(name), (None, None))
            if mode not in ("100644", "100755"):
                raise LayerError(f"{name} has no place in Git at {plan.source_sha}")
            if name == _STAMPED:
                if len(_STAMP_RE.findall(data)) != 1 or len(_STAMP_RE.findall(base.get(name, b""))) != 1:
                    raise LayerError(f"{name} has no build stamp")
                plain = _STAMP_RE.sub(b"VERIFIED_PREDECESSOR_EPOCH: int | None = None", data)
            else:
                plain = data
            if hashlib.sha1(b"blob %d\0" % len(plain) + plain, usedforsecurity=False).hexdigest() != blob:
                raise LayerError(f"{name} is not what Git holds at {plan.source_sha}")
        layer[name] = data
    if f"{_PAGES}index.html" not in layer or not any(name.startswith("core/") for name in layer):
        raise LayerError("the wheel is not whole")

    stamp = _STAMP_RE.search(base[_STAMPED])
    layer[_STAMPED] = _STAMP_RE.sub(stamp[0], layer[_STAMPED])
    layer[_VERSION_FILE] = (
        f"__version__ = version = {plan.version!r}\n"
        f"__version_tuple__ = version_tuple = tuple({plan.version!r}.split('.'))\n"
        "__commit_id__ = commit_id = None\n"
    ).encode()
    layer[_FROM_BASE] = base[_FROM_BASE]
    metadata, count = re.subn(rb"(?m)^Version: .*$", b"Version: " + plan.version.encode(), _dist_info(base, "METADATA"), count=1)
    if count != 1:
        raise LayerError("the base release's metadata names no version")
    folder = f"avibe_os-{plan.version}.dist-info"
    layer[f"{folder}/METADATA"] = metadata
    for name in ("WHEEL", "entry_points.txt"):
        layer[f"{folder}/{name}"] = _dist_info(base, name)
    return layer


def with_bytecode(files: Mapping[str, bytes]) -> dict[str, bytes]:
    """The files and their compiled forms. Compiling reads a source; it does not run it.

    One file after another in one process: compiled side by side, equal sources
    give unequal bytecode, and `sign` has to make the bytes that `check` tried.
    """

    if sys.implementation.name != "cpython" or sys.version_info[:2] != (3, 12):
        raise LayerError("the sealed Runtime is CPython 3.12, and so must be the compiler of its layers")
    with tempfile.TemporaryDirectory(prefix="avibe-layer-") as temporary:
        root = Path(temporary).resolve()
        for name, data in files.items():
            path = root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        subprocess.run(
            [sys.executable, "-I", "-B", "-m", "compileall", "-q", "-j", "1", "--invalidation-mode", "unchecked-hash",
             "-s", str(root), str(root)],
            check=True, timeout=600,
        )
        return {path.relative_to(root).as_posix(): path.read_bytes() for path in sorted(root.rglob("*")) if path.is_file()}


def archive(files: Mapping[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as target:
        for name in sorted(files):
            entry = zipfile.ZipInfo(name, (1980, 1, 1, 0, 0, 0))
            entry.external_attr = 0o100644 << 16
            entry.compress_type = zipfile.ZIP_DEFLATED
            target.writestr(entry, files[name])
    return buffer.getvalue()


# ----- signed documents -------------------------------------------------------


def _roots() -> dict[str, str]:
    return loader._key_map(json.loads((SEAL / "roots.json").read_bytes())["roots"])


def layer_keys(raw: bytes | None = None) -> tuple[dict[str, Any], dict[str, str]]:
    """The root's statement in this checkout and the keys it names. Empty roots mean nothing is published yet."""

    if not _roots():
        raise LayerError("uncommissioned: the app carries no root key")
    if raw is None:
        path = SEAL / "keys.json"
        if not path.is_file():
            raise LayerError("uncommissioned: the root has named no layer key")
        raw = path.read_bytes()
    statement = _opened("keys", raw, _roots())
    return statement, loader._key_map(statement["keys"])


def _opened(kind: str, raw: bytes, keys: dict[str, str]) -> dict[str, Any]:
    try:
        return loader.opened(kind, raw, keys)
    except loader.Refused as exc:
        raise LayerError(str(exc)) from None


Signer = Callable[[bytes], str]


def seal(kind: str, payload: Mapping[str, Any], *, key_id: str, keys: dict[str, str], sign: Signer) -> bytes:
    """A signed envelope, checked the way the app's loader checks it."""

    raw = json.dumps({"schema_version": 1, "kind": kind, **payload}, sort_keys=True, separators=(",", ":")).encode()
    envelope = json.dumps(
        {
            "schema_version": 1, "key_id": key_id, "payload": base64.b64encode(raw).decode("ascii"),
            "signature": sign(loader.digest_to_sign(kind, raw)),
        },
        separators=(",", ":"),
    ).encode()
    _opened(kind, envelope, keys)
    return envelope


def root_statement(version: int, keys: Mapping[str, str], *, root: str, signature: str | None) -> bytes:
    """`keys.json`, or without a signature what the root key has to sign: the bytes themselves, so that whoever
    signs sees the list and not its digest.

    The keys named here are all the keys there are: a key left out is thrown out
    on every computer that reads the statement.
    """

    payload = {"version": version, "keys": [{"key_id": name, "public_key": public} for name, public in sorted(keys.items())]}
    if signature is not None:
        return seal("keys", payload, key_id=root, keys=_roots(), sign=lambda _digest: signature)
    raw = json.dumps({"schema_version": 1, "kind": "keys", **payload}, sort_keys=True, separators=(",", ":")).encode()
    content = b"avibe:program-layer:keys:v1\n" + raw
    if hashlib.sha256(content).digest() != loader.digest_to_sign("keys", raw):
        raise LayerError("the app's loader checks other bytes than these")
    return content


@contextlib.contextmanager
def signer(avault: str, bundle: Mapping[str, Any]):
    """The layer key inside a throwaway avault home. The key itself never leaves avault."""

    from scripts.model_hub_engine_manifest_publish import disposable_avault

    with disposable_avault(avault, bundle) as (_verified, call):
        def sign(digest: bytes) -> str:
            request = {"name": KEY_NAME, "key_envelope": bundle["envelope"], "digest": digest.hex(), "scheme": "ecdsa-secp256k1-der"}
            return json.loads(call(["sign"], json.dumps(request).encode()))["signature"].lower()

        yield sign


# ----- the index --------------------------------------------------------------


def fetch_public(name: str, *, limit: int = 64 * 1024, base: str = BASE_URL) -> bytes | None:
    request = urllib.request.Request(
        f"{base}/{name}?t={time.time_ns()}", headers={"User-Agent": "avibe-program-layer-publisher", "Cache-Control": "no-cache"}
    )
    for delay in (1, 3, 0):
        try:
            with urllib.request.urlopen(request, timeout=20) as response:  # noqa: S310 - the one fixed https origin
                raw = response.read(limit + 1)
            if len(raw) > limit:
                raise LayerError(f"{name} is too large")
            return raw
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                return None
            problem = f"HTTP {exc.code}"
        except OSError as exc:
            problem = type(exc).__name__
        if delay:
            time.sleep(delay)
    raise LayerError(f"{name} cannot be read ({problem})")


def claimed(raw: bytes) -> list[str]:
    """The withdrawals a document names, whoever signed it."""

    try:
        names = json.loads(base64.b64decode(json.loads(raw)["payload"]))["withdrawn"]
        return [name for name in names if isinstance(name, str)]
    except (KeyError, TypeError, ValueError):
        return []


def current_index(keys: dict[str, str], raw: bytes | None) -> dict[str, Any]:
    """The newest index with its layer's place.

    Without one, or with one that these keys did not sign, publishing is stopped
    until a person's `resume`. That is so at the very beginning, and after the
    root threw out the key that signed the last one. The withdrawals such an
    index names are kept, although nobody vouches for them: the worst a false
    one can do is to withdraw.
    """

    begin = {"sequence": 0, "hold": True, "layer": None, "withdrawn": [], "place": 0}
    if raw is None:
        return begin
    try:
        value = _opened("index", raw, keys)
    except LayerError as exc:
        print(f"::warning title=Index not accepted::{exc}")
        return {**begin, "withdrawn": [name for name in claimed(raw) if _NAME_RE.fullmatch(name)]}
    return {**value, "place": value.get("place", 0)}


def next_sequence(index: Mapping[str, Any]) -> int:
    """Later runs of this workflow have higher numbers, so a stop outranks the publication it overtakes."""

    number = int(os.environ["GITHUB_RUN_NUMBER"]) * 100 + int(os.environ["GITHUB_RUN_ATTEMPT"])
    if number <= index["sequence"]:
        raise LayerError(f"a newer run has signed sequence {index['sequence']}")
    return number


def control(index: Mapping[str, Any], action: str, name: str) -> dict[str, Any]:
    """The index after a person's word.

    Withdrawing stops too: the next layer would carry the same fault. While a
    person rehearses, layers are signed as ever and none is published.
    """

    withdrawn = list(index["withdrawn"])
    if action == "withdraw":
        if not _NAME_RE.fullmatch(name):
            raise LayerError("name the layer to withdraw, as in 7301-0123456789ab")
        withdrawn = [*[item for item in withdrawn if item != name], name]
    elif action not in ("stop", "resume", "rehearse"):
        raise LayerError(f"unknown action {action!r}")
    return {
        "sequence": next_sequence(index), "after": index["sequence"], "by": "person", "hold": action in ("stop", "withdraw"),
        "rehearse": action == "rehearse", "place": index["place"], "layer": None, "withdrawn": withdrawn,
    }


def may_replace(new: Mapping[str, Any], stored: Mapping[str, Any]) -> None:
    """Refuse to write over an index this one was not made from, unless a person's word overtakes a layer."""

    if new["sequence"] <= stored["sequence"]:
        raise LayerError(f"sequence {stored['sequence']} is already published")
    if new["by"] != "person" and new["after"] != stored["sequence"]:
        raise LayerError("the index changed since this layer was signed")
    if not set(stored["withdrawn"]) <= set(new["withdrawn"]):
        raise LayerError("this index would forget a withdrawal")


# ----- the mirror -------------------------------------------------------------


class Mirror:
    """The bucket's objects under one prefix, through its S3 API."""

    def __init__(self, bucket: str, endpoint: str, prefix: str = PREFIX) -> None:
        self._end = ["--bucket", bucket, "--endpoint-url", endpoint]
        self._prefix = prefix

    def _call(self, *arguments: str) -> subprocess.CompletedProcess:
        return subprocess.run(["aws", "s3api", *arguments, *self._end], capture_output=True, timeout=300)

    def read(self, name: str) -> tuple[bytes, str] | None:
        listing = self._call("list-objects-v2", "--prefix", self._prefix + name, "--output", "json")
        if listing.returncode:
            raise LayerError("the mirror could not be listed")
        contents = (json.loads(listing.stdout) if listing.stdout.strip() else {}).get("Contents") or []
        if not any(item.get("Key") == self._prefix + name for item in contents):
            return None
        with tempfile.TemporaryDirectory(prefix="avibe-layer-") as temporary:
            path = Path(temporary) / "object"
            fetched = self._call("get-object", "--key", self._prefix + name, "--output", "json", str(path))
            if fetched.returncode:
                raise LayerError(f"{name} could not be read from the mirror")
            return path.read_bytes(), json.loads(fetched.stdout)["ETag"]

    def write(self, name: str, body: bytes, *, etag: str | None, cache: str, content_type: str = "application/json") -> None:
        condition = ["--if-match", etag] if etag else ["--if-none-match", "*"]
        with tempfile.TemporaryDirectory(prefix="avibe-layer-") as temporary:
            path = Path(temporary) / "object"
            path.write_bytes(body)
            written = self._call(
                "put-object", "--key", self._prefix + name, "--body", str(path), "--content-type", content_type,
                "--cache-control", cache, "--metadata", f"sha256={hashlib.sha256(body).hexdigest()}", *condition,
            )
        if written.returncode:
            raise LayerError(f"{name} was not written: it changed since it was read, or the mirror refused")


def publish(
    signed: Path, *, mirror: Any, keys_raw: bytes, public: Callable[[str], bytes | None] = fetch_public,
    sleep: Callable[[float], None] = time.sleep,
) -> None:
    """Write the keys, the layer's two files and last the index, then read the index as a client does."""

    statement, keys = layer_keys(keys_raw)
    stored = mirror.read("keys.json")
    if stored is None or stored[0] != keys_raw:
        if stored is not None and _opened("keys", stored[0], _roots())["version"] >= statement["version"]:
            raise LayerError("the mirror already holds a newer word of the root key")
        mirror.write("keys.json", keys_raw, etag=stored[1] if stored else None, cache=_INDEX_CACHE)
    if not (signed / "index.json").is_file():
        return

    envelope = (signed / "index.json").read_bytes()
    index = _opened("index", envelope, keys)
    layer = index["layer"]
    if index["rehearse"] and index["by"] == "run":
        print(f"::notice title=Rehearsal::{layer['name']} is signed and not published; its files are this run's artifact")
        return
    if layer is not None:
        for suffix, digest, kind in (
            ("zip", layer["archive"]["sha256"], "application/zip"), ("json", layer["list"]["sha256"], "application/json"),
        ):
            body = (signed / f"layer.{suffix}").read_bytes()
            if hashlib.sha256(body).hexdigest() != digest:
                raise LayerError(f"layer.{suffix} is not what the index names")
            name = f"layers/{layer['name']}.{suffix}"
            there = mirror.read(name)
            if there is None or there[0] != body:
                mirror.write(name, body, etag=there[1] if there else None, cache=_FILE_CACHE, content_type=kind)
    for attempt in range(1, INDEX_ATTEMPTS + 1):
        stored = mirror.read("index.json")
        if stored is not None and stored[0] == envelope:
            break
        if stored is not None:
            may_replace(index, current_index(keys, stored[0]))
        try:
            mirror.write("index.json", envelope, etag=stored[1] if stored else None, cache=_INDEX_CACHE)
            break
        except LayerError:
            # Another run wrote in between. A person's word overtakes it; a layer is refused by `may_replace`.
            if attempt == INDEX_ATTEMPTS:
                raise
            sleep(2)
    for _attempt in range(12):
        if public("index.json") == envelope:
            return
        sleep(5)
    raise LayerError("the index is written, but clients do not read it yet")


# ----- commands ---------------------------------------------------------------


def _api() -> backstop.GitHubApi:
    return backstop.GitHubApi(REPOSITORY, os.environ.pop("GH_TOKEN", ""))


def _output(**values: str) -> None:
    if "GITHUB_OUTPUT" not in os.environ:
        return
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
        for name, value in values.items():
            print(f"{name}={value}", file=output)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    step = commands.add_parser("admit")
    step.add_argument("--sha", required=True)
    step.add_argument("--plan", type=Path, required=True)
    step = commands.add_parser("fetch")
    step.add_argument("--plan", type=Path, required=True)
    step.add_argument("--output", type=Path, required=True)
    for name in ("assemble", "sign"):
        step = commands.add_parser(name)
        step.add_argument("--plan", type=Path, required=True)
        step.add_argument("--wheel", type=Path, required=True)
        step.add_argument("--base-wheel", type=Path, required=True)
        step.add_argument("--output", type=Path, required=True)
    step.add_argument("--avault", required=True)
    step.add_argument("--checked", required=True, help="the SHA-256 of the archive that `check` tried")
    step = commands.add_parser("control")
    step.add_argument("--action", required=True)
    step.add_argument("--name", default="")
    step.add_argument("--avault", required=True)
    step.add_argument("--output", type=Path, required=True)
    commands.add_parser("publish").add_argument("--signed", type=Path, required=True)
    step = commands.add_parser("keys")
    step.add_argument("--version", type=int, required=True)
    step.add_argument("--key", action="append", required=True, metavar="ID=PUBLIC_KEY")
    step.add_argument("--root", required=True, help="the root key's ID in roots.json")
    what = step.add_mutually_exclusive_group(required=True)
    what.add_argument("--to-sign", type=Path, metavar="FILE", help="writes what the root key has to sign, and prints its SHA-256")
    what.add_argument("--signature", help="the root key's signature of that file; writes keys.json")
    commands.add_parser("touches").add_argument("paths", nargs="*")
    args = parser.parse_args(argv)

    if args.command == "touches":
        paths = args.paths or sys.stdin.read().split("\n")
        print("\n".join([*touches(paths), *(["settings"] if SETTINGS in paths else [])]))
        return 0
    if args.command == "keys":
        made = root_statement(args.version, dict(item.split("=", 1) for item in args.key), root=args.root, signature=args.signature)
        if args.signature is None:
            args.to_sign.write_bytes(made)
            print(hashlib.sha256(made).hexdigest())
        else:
            (SEAL / "keys.json").write_bytes(made)
        return 0
    if args.command == "fetch":
        fetch(Plan(**json.loads(args.plan.read_bytes())), args.output)
        return 0
    if args.command == "assemble":
        plan = Plan(**json.loads(args.plan.read_bytes()))
        body = archive(with_bytecode(layer_files(plan, args.wheel, args.base_wheel)))
        args.output.write_bytes(body)
        _output(sha256=hashlib.sha256(body).hexdigest())
        return 0

    if os.environ.get("GITHUB_REPOSITORY") != REPOSITORY or os.environ.get("GITHUB_REF") != "refs/heads/master":
        raise LayerError("layers are published by the workflow of master only")
    if args.command == "publish":
        account = os.environ["R2_ACCOUNT_ID"]
        if not re.fullmatch("[0-9a-f]{32}", account):
            raise LayerError("invalid mirror endpoint")
        publish(args.signed, mirror=Mirror("avibe", f"https://{account}.r2.cloudflarestorage.com"), keys_raw=(SEAL / "keys.json").read_bytes())
        return 0

    try:
        _statement, keys = layer_keys()
        index = current_index(keys, fetch_public("index.json"))
        if args.command == "admit":
            plan = admit(args.sha, api=_api(), index=index)
    except (LayerError, backstop.ReleaseBackstopError) as exc:
        if args.command != "admit":
            raise
        # A commit that is no layer is an ordinary end, said where a person looks.
        print(f"::notice title=No layer::{exc}")
        return 0
    if args.command == "admit":
        args.plan.write_text(json.dumps(asdict(plan)), encoding="utf-8")
        print(json.dumps(asdict(plan), indent=1))
        _output(name=plan.name, base_tag=plan.base_tag)
        return 0

    bundle = json.loads(os.environ.pop("PROGRAM_LAYER_SIGNING_BUNDLE"))
    key_id = bundle["key_id"]
    if key_id not in keys:
        raise LayerError("the root key does not name this signer's key")
    args.output.mkdir(parents=True, exist_ok=True)
    if args.command == "control":
        new = control(index, args.action, args.name)
    else:
        plan = Plan(**json.loads(args.plan.read_bytes()))
        if admit(plan.source_sha, api=_api(), index=index) != plan:
            raise LayerError("the plan changed since it was checked")
        files = with_bytecode(layer_files(plan, args.wheel, args.base_wheel))
        body = archive(files)
        if hashlib.sha256(body).hexdigest() != args.checked:
            raise LayerError("this is not the archive that was checked")
        about = {
            "name": plan.name, "version": plan.version, "source_sha": plan.source_sha, "over": plan.over,
            "touched": plan.touched, "consents": plan.consents,
        }
        listed = {name: hashlib.sha256(data).hexdigest() for name, data in files.items()}
    with signer(args.avault, bundle) as sign:
        if args.command == "sign":
            listing = seal("layer", {**about, "protocol": loader.PROTOCOL, "files": listed}, key_id=key_id, keys=keys, sign=sign)
            (args.output / "layer.zip").write_bytes(body)
            (args.output / "layer.json").write_bytes(listing)
            new = {
                "sequence": next_sequence(index), "after": index["sequence"], "by": "run", "hold": False,
                "rehearse": index.get("rehearse", False),
                "place": int(plan.name.split("-")[0]), "withdrawn": index["withdrawn"],
                "layer": {
                    **about, "archive": {"size": len(body), "sha256": hashlib.sha256(body).hexdigest()},
                    "list": {"sha256": hashlib.sha256(listing).hexdigest()},
                },
            }
        (args.output / "index.json").write_bytes(seal("index", new, key_id=key_id, keys=keys, sign=sign))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (LayerError, backstop.ReleaseBackstopError) as exc:
        sys.exit(f"::error::{exc}")
