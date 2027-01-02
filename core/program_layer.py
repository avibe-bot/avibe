"""The program layers of this desktop Runtime: what is offered, installed, running and gone back from.

A layer is a newer Avibe program that lies over the one sealed in the signed
app (docs/plans/program-layer.md). The sealed loader, `_avibe_program_layer`,
decides which program an interpreter runs and proves every file's signature.
This module is the running program's side of it: it reads the signed index,
installs what the index offers beside the running program, and records which
layer the pointer names. It never restarts anything; `vibe/program_layer_switch.py`
does that.

Every rule about signatures is the loader's, called from here, so what this
module accepts and what the next start accepts cannot differ. Outside an
installed desktop Runtime, or without a root key in the app, there is no loader
to ask and nothing here does anything.

Everything blocks on disk or network. Callers on the controller loop use a thread.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import stat
import sys
import time
import zipfile
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime, timezone
from email.parser import BytesHeaderParser
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping

from config.atomic_io import write_atomic
from core.dependency_network import fetch_bytes, fetch_to_path
from storage.lock import MigrationFileLock

logger = logging.getLogger(__name__)

BASE_URL = "https://dl.avibe.bot/program"
#: Another place to read the channel from, for a check that has to answer in its stead. What is
#: accepted is decided by signatures alone, so a wrong place can only withhold.
BASE_URL_ENV = "AVIBE_PROGRAM_LAYER_URL"
#: What a layer can touch that a person has to agree to: it never installs itself. The signer reads
#: this line of the released app, and offers it no layer of a kind it does not know.
TOUCHES = ("vault", "sign-in", "database")
SEALED = "sealed"

_USER_AGENT = "avibe-program-layer"
_FETCH_TIMEOUT_SECONDS = 15.0
_MAX_DOCUMENT_BYTES = 64 * 1024
_MAX_LIST_BYTES = 8 * 1024 * 1024
_MAX_ARCHIVE_BYTES = 256 * 1024 * 1024
_MAX_UNPACKED_BYTES = 1024 * 1024 * 1024
#: Installing needs the archive, its files and room for the program to run.
_FREE_BYTES_NEEDED = 2 * 1024 * 1024 * 1024
#: The running layer, the one before it, and the one waiting to be used.
_KEPT_LAYERS = 3
#: What `state.json` notes about the last change of program, and what stands there before any.
_CHANGE_NOTES = {"previous": None, "left": None, "failed": [], "stays_until": 0}
_SHA256_RE = re.compile(r"[0-9a-f]{64}")
_NAME_RE = re.compile(r"[0-9]{1,12}-[0-9a-f]{12}")


class LayerError(Exception):
    """Why a layer or the index was not used. ``reason`` is a stable token."""

    def __init__(self, reason: str, detail: str = "") -> None:
        self.reason = reason
        super().__init__(f"{reason}: {detail}" if detail else reason)


@dataclass(frozen=True)
class Offer:
    """The layer the index names, with where its two files are and what they must be."""

    name: str
    version: str
    source_sha: str
    #: The sealed versions it may lie over, each with its own place on `master`.
    over: Mapping[str, int]
    #: The last merge up to this layer that touched each kind, by its place on `master`.
    touched: Mapping[str, int]
    archive_sha256: str
    archive_size: int
    list_sha256: str

    @property
    def sequence(self) -> int:
        return layer_sequence(self.name)


def layer_sequence(name: str | None) -> int:
    """A layer's place on `master`: the number its name begins with. The sealed program is before them all."""

    return int(name.split("-", 1)[0]) if name and _NAME_RE.fullmatch(name) else 0


def sealed_loader() -> Any | None:
    """The app's loader, when this is an installed desktop Runtime that can take layers."""

    try:
        import _avibe_program_layer as loader
    except ImportError:
        return None
    return loader if loader.program_home and loader.PROTOCOL == 1 else None


def takes_prereleases() -> bool:
    """Whether this desktop app is on the pre-release channel, the only one that brings layers."""

    from vibe.desktop_update_status import read_desktop_update_status

    status = read_desktop_update_status()
    return bool(status and status["prereleases"])


def _base_url() -> str:
    return os.environ.get(BASE_URL_ENV) or BASE_URL


def _fetch(url: str, limit: int) -> bytes:
    import urllib.request

    def bounded(request: Any, *, timeout: float) -> Any:
        response = urllib.request.urlopen(request, timeout=timeout)  # noqa: S310 - the one fixed https origin
        read = response.read
        response.read = lambda: read(limit + 1)
        return response

    # A CDN edge may keep an object for its `max-age`; the query names this minute's copy.
    request = urllib.request.Request(
        f"{url}?t={int(time.time() // 60)}", headers={"User-Agent": _USER_AGENT, "Accept": "application/json"}
    )
    raw = fetch_bytes(request, timeout=_FETCH_TIMEOUT_SECONDS, opener=bounded, retry_log_level=logging.DEBUG)
    if len(raw) > limit:
        raise LayerError("too_large", url.rsplit("/", 1)[-1])
    return raw


def _strings(value: Any) -> tuple[str, ...]:
    if not isinstance(value, list) or not all(isinstance(item, str) and item for item in value):
        raise ValueError("expected a list of names")
    return tuple(value)


def _places(value: Any, *, allowed: Iterable[str] | None = None) -> dict[str, int]:
    if not isinstance(value, dict) or not all(isinstance(name, str) and type(place) is int for name, place in value.items()):
        raise ValueError("expected places on master")
    if allowed is not None and not set(value) <= set(allowed):
        raise ValueError("unknown name")
    return dict(value)


def _parse_offer(value: Any) -> Offer | None:
    if value is None:
        return None
    if not isinstance(value, dict):
        raise ValueError("expected a layer")
    archive, listing = value["archive"], value["list"]
    offer = Offer(
        name=value["name"], version=value["version"], source_sha=value["source_sha"],
        over=_places(value["over"]), touched=_places(value["touched"], allowed=TOUCHES),
        archive_sha256=archive["sha256"], archive_size=archive["size"], list_sha256=listing["sha256"],
    )
    if (
        not isinstance(offer.name, str) or not _NAME_RE.fullmatch(offer.name)
        or not isinstance(offer.version, str) or not 0 < len(offer.version) <= 96
        or not isinstance(offer.source_sha, str) or offer.name.split("-")[1] != offer.source_sha[:12]
        or not all(isinstance(item, str) and _SHA256_RE.fullmatch(item) for item in (offer.archive_sha256, offer.list_sha256))
        or type(offer.archive_size) is not int or not 0 < offer.archive_size <= _MAX_ARCHIVE_BYTES
    ):
        raise ValueError("invalid layer")
    return offer


def _requirements(metadata: bytes) -> tuple[str | None, frozenset[str]]:
    message = BytesHeaderParser().parsebytes(metadata)
    return message.get("Requires-Python"), frozenset(message.get_all("Requires-Dist") or ())


def _program_metadata(directory: Path) -> bytes:
    found = sorted(directory.glob("avibe_os-*.dist-info/METADATA"))
    if len(found) != 1:
        raise LayerError("metadata_missing", directory.name)
    return found[0].read_bytes()


class ProgramLayers:
    """The `program` directory of the desktop app, from inside the running program."""

    def __init__(
        self,
        loader: Any | None = None,
        *,
        fetch: Callable[[str, int], bytes] = _fetch,
        download: Callable[..., None] = fetch_to_path,
    ) -> None:
        self.loader = sealed_loader() if loader is None else loader
        self._fetch, self._download = fetch, download
        self.home = Path(self.loader.program_home) if self.loader else None

    # ----- what this computer knows -----------------------------------------

    @property
    def available(self) -> bool:
        """Whether this is a desktop Runtime whose app carries a root key.

        Never on Windows: its file system cannot clone the database, and no
        layer starts without that copy. Offered there, each would be refused.
        """

        if self.loader is None or sys.platform == "win32":
            return False
        try:
            return bool(json.loads(Path(self.loader.ROOTS_PATH).read_bytes())["roots"])
        except (OSError, ValueError, KeyError, TypeError):
            return False

    @property
    def active(self) -> str | None:
        """The layer this very process runs, or None for the sealed program."""

        return self.loader.active if self.loader else None

    def _state(self) -> dict[str, Any]:
        """Nothing yet, or damaged, is empty. One that cannot be read just now raises.

        Written over, it would forget how new the last index was and which
        layers failed here.
        """

        try:
            state = json.loads((self.home / "state.json").read_bytes())
        except (FileNotFoundError, ValueError):
            return {}
        return state if isinstance(state, dict) and state.get("schema_version") == 1 else {}

    def _update(self, **changes: Any) -> None:
        with MigrationFileLock(self.home / ".state.lock"):
            write_atomic(self.home / "state.json", json.dumps({**self._state(), "schema_version": 1, **changes}))

    def _opened(self, kind: str, raw: bytes, keys: dict[str, str] | None = None) -> dict[str, Any]:
        try:
            return self.loader.opened(kind, raw, keys or self.loader.signing_keys(str(self.home)))
        except self.loader.Refused as exc:
            raise LayerError("signature_refused", str(exc)) from exc

    def index(self) -> tuple[Offer | None, tuple[str, ...]]:
        """The accepted index, proved again: the layer it offers and the layers it withdraws.

        An offer this program does not understand, as one of a later kind, is
        none. It must not keep a withdrawal beside it from being heard.
        """

        try:
            raw = (self.home / "index.json").read_bytes()
        except FileNotFoundError:
            return None, ()
        value = self._opened("index", raw)
        try:
            withdrawn = _strings(value["withdrawn"])
        except (KeyError, TypeError, ValueError) as exc:
            raise LayerError("index_invalid", type(exc).__name__) from exc
        try:
            return _parse_offer(value["layer"]), withdrawn
        except (KeyError, TypeError, ValueError) as exc:
            logger.warning("The offered program layer is not understood: %s", type(exc).__name__)
            return None, withdrawn

    def refresh(self) -> None:
        """Read the root's list of keys and the index, and keep each only if it is not older than what is here.

        With either unread or refused nothing new comes; what is installed stays.
        """

        roots = self.loader._key_map(json.loads(Path(self.loader.ROOTS_PATH).read_bytes())["roots"])
        self.home.mkdir(parents=True, exist_ok=True)
        keys = self._fetch(f"{_base_url()}/keys.json", _MAX_DOCUMENT_BYTES)
        self._keep_newer("keys.json", keys, "keys", "version", roots)
        index = self._fetch(f"{_base_url()}/index.json", _MAX_DOCUMENT_BYTES)
        self._keep_newer("index.json", index, "index", "sequence", None)

    def _keep_newer(self, name: str, raw: bytes, kind: str, order: str, keys: dict[str, str] | None) -> None:
        value = self._opened(kind, raw, keys)
        new = value.get(order)
        if type(new) is not int or new < 1:
            raise LayerError(f"{kind}_invalid", order)
        with MigrationFileLock(self.home / ".state.lock"):
            state = self._state()
            seen = state.get(f"{kind}_{order}", 0)
            if keys is None and state.get(f"{kind}_key") not in self.loader.signing_keys(str(self.home)):
                seen = 0  # The word of a key that was thrown out since: it must not hold back what replaces it.
            digest = hashlib.sha256(raw).hexdigest()
            if new < seen:
                raise LayerError(f"{kind}_replayed", f"{new} after {seen}")
            if new == seen and digest != state.get(f"{kind}_sha256"):
                raise LayerError(f"{kind}_equivocation", str(new))
            kept = self.home / name
            if new == seen and kept.is_file() and kept.read_bytes() == raw:
                return  # A damaged one is written again: with it no later word could be proved, a withdrawal neither.
            write_atomic(kept, raw.decode("utf-8"))
            write_atomic(
                self.home / "state.json",
                json.dumps({
                    **state, "schema_version": 1, f"{kind}_{order}": new, f"{kind}_sha256": digest,
                    f"{kind}_key": json.loads(raw)["key_id"],
                }),
            )

    def installed(self, name: str) -> Any:
        """The loader's proof that this layer may run on this Runtime; `LayerError` when it may not."""

        try:
            return self.loader.Layer(str(self.home), name)
        except self.loader.Refused as exc:
            raise LayerError("layer_refused", str(exc)) from exc

    def ready(self) -> dict[str, Any] | None:
        """The newer layer that is installed and waiting, with what it touches.

        None once pre-releases are switched off: the index is not read any more
        then, so nobody would hear that the waiting layer was withdrawn.
        """

        if not takes_prereleases():
            return None
        offer, withdrawn = self.index()
        if offer is None or not self._fits(offer, withdrawn) or not (self.home / "layers" / f"{offer.name}.json").is_file():
            return None
        layer = self.installed(offer.name)
        return {
            "name": offer.name, "version": offer.version, "touches": list(self.touches(layer.about)),
            "changes": offer.sequence - self._running_place(offer.over),  # Merges since the program that runs.
        }

    def touches(self, about: Mapping[str, Any]) -> tuple[str, ...]:
        """What changing from the running program to this layer touches, by the layer's signed list."""

        return tuple(kind for kind in TOUCHES if about["touched"].get(kind, 0) > self._running_place(about["over"]))

    def _running_place(self, over: Mapping[str, int]) -> int:
        return layer_sequence(self.active) or over.get(self.loader.sealed_version(), 0)

    def _fits(self, offer: Offer, withdrawn: tuple[str, ...]) -> bool:
        return (
            offer.name not in withdrawn
            and offer.name not in self._state().get("failed", ())
            and self.loader.sealed_version() in offer.over
            and offer.sequence > self._running_place(offer.over)
        )

    def must_leave(self) -> str | None:
        """Why the running layer may not stay: withdrawn, or signed by a key the root no longer names."""

        if self.active is None or self._state().get("stays_until", 0) > time.time():
            return None
        try:
            if self.active in self.index()[1]:
                return "withdrawn"
        except LayerError:
            pass  # An index that cannot be read withdraws nothing.
        return None if self._key_stands(self.active) else "signed by a key this Avibe does not accept any more"

    def _key_stands(self, name: str) -> bool:
        """Whether the root still names the key of this layer. What cannot be read right now has said nothing."""

        try:
            keys = self.loader.signing_keys(str(self.home))
            return json.loads((self.home / "layers" / f"{name}.json").read_bytes())["key_id"] in keys
        except (self.loader.Refused, OSError, ValueError, KeyError, TypeError):
            return True

    def previous(self) -> str:
        """Where going back leads: the layer that ran before this one, unless it was left for a reason, else the sealed program."""

        state = self._state()
        name = state.get("previous")
        if isinstance(name, str) and name not in (SEALED, self.active, *state.get("failed", ())):
            try:
                if name not in self.index()[1]:
                    self.installed(name)
                    return name
            except LayerError:
                pass
        return SEALED

    def way_back(self) -> str:
        """`previous`, once every file of it was compared: going back never stops at a damaged layer."""

        name = self.previous()
        if name != SEALED:
            try:
                self.installed(name).check_all()
            except (LayerError, self.loader.Refused, OSError) as exc:
                logger.warning("Program layer %s is damaged; back leads to the app's own program: %s", name, exc)
                return SEALED
        return name

    # ----- installing -------------------------------------------------------

    def install_offered(self) -> str | None:
        """Install the offered layer beside the running program. Return its name when it is new here."""

        offer, withdrawn = self.index()
        if offer is None or not self._fits(offer, withdrawn):
            return None
        directory = self.home / "layers" / offer.name
        if directory.is_dir() and directory.with_name(f"{offer.name}.json").is_file():
            return None
        if shutil.disk_usage(self.home).free < _FREE_BYTES_NEEDED:
            raise LayerError("disk_full")
        incoming = self.home / "incoming"
        shutil.rmtree(incoming, ignore_errors=True)
        incoming.mkdir(parents=True)
        try:
            listing = self._fetch(f"{_base_url()}/layers/{offer.name}.json", _MAX_LIST_BYTES)
            if hashlib.sha256(listing).hexdigest() != offer.list_sha256:
                raise LayerError("list_mismatch")
            about = self._opened("layer", listing)
            files = about.get("files")
            if not isinstance(files, dict) or not files or (about.get("over"), about.get("touched")) != (offer.over, offer.touched):
                raise LayerError("list_invalid")
            archive = incoming / "layer.zip"
            self._download(
                f"{_base_url()}/layers/{offer.name}.zip", archive, timeout=_FETCH_TIMEOUT_SECONDS, size=offer.archive_size
            )
            unpacked = incoming / offer.name
            self._unpack(archive, offer, files, unpacked)
            self._require_same_dependencies(unpacked)
            directory.parent.mkdir(exist_ok=True)
            # The list goes last: a directory without it is not a layer.
            directory.with_name(f"{offer.name}.json").unlink(missing_ok=True)
            shutil.rmtree(directory, ignore_errors=True)
            os.replace(unpacked, directory)
            (incoming / "list.json").write_bytes(listing)
            os.replace(incoming / "list.json", directory.with_name(f"{offer.name}.json"))
            try:
                self.installed(offer.name).check_all()
            except self.loader.Refused as exc:
                self._remove(offer.name)
                raise LayerError("layer_refused", str(exc)) from exc
        finally:
            shutil.rmtree(incoming, ignore_errors=True)
        self.prune(keep={offer.name})
        return offer.name

    def _unpack(self, archive: Path, offer: Offer, files: dict[str, str], target: Path) -> None:
        digest = hashlib.sha256()
        with archive.open("rb") as handle:
            while block := handle.read(1 << 20):
                digest.update(block)
        if archive.stat().st_size != offer.archive_size or digest.hexdigest() != offer.archive_sha256:
            raise LayerError("archive_mismatch")
        written, total = set(), 0
        try:
            with zipfile.ZipFile(archive) as source:
                for entry in source.infolist():
                    if entry.is_dir():
                        continue
                    # The signed list is the only authority on names, so nothing can be written outside the target.
                    parts = entry.filename.split("/")
                    if (
                        entry.filename not in files or entry.filename in written or "\\" in entry.filename
                        or any(part in ("", ".", "..") or ":" in part for part in parts)
                        or stat.S_ISLNK(entry.external_attr >> 16)
                    ):
                        raise LayerError("archive_entry", entry.filename)
                    total += entry.file_size
                    if total > _MAX_UNPACKED_BYTES:
                        raise LayerError("too_large", "unpacked")
                    data = source.read(entry)
                    if hashlib.sha256(data).hexdigest() != files[entry.filename]:
                        raise LayerError("archive_entry", entry.filename)
                    path = target.joinpath(*parts)
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_bytes(data)
                    written.add(entry.filename)
        except (zipfile.BadZipFile, EOFError, ValueError) as exc:
            raise LayerError("archive_invalid", type(exc).__name__) from exc
        if written != set(files):
            raise LayerError("archive_incomplete")

    def _require_same_dependencies(self, directory: Path) -> None:
        """A layer brings no packages, so it must ask for exactly those the sealed Runtime has."""

        sealed = _program_metadata(Path(self.loader.ROOTS_PATH).parent)
        if _requirements(sealed) != _requirements(_program_metadata(directory)):
            raise LayerError("needs_new_app", "dependencies")

    def _remove(self, name: str) -> None:
        directory = self.home / "layers" / name
        directory.with_name(f"{name}.json").unlink(missing_ok=True)
        shutil.rmtree(directory, ignore_errors=True)

    def prune(self, *, keep: Iterable[str] = ()) -> None:
        """Remove layers nothing can go to any more. A layer a living process runs from is left."""

        kept = {self.active, self._state().get("previous"), self._pointed(), *keep}
        layers = self.home / "layers"
        names = {path.name.removesuffix(".json") for path in layers.iterdir()} if layers.is_dir() else set()
        old = sorted((name for name in names if name not in kept), key=layer_sequence, reverse=True)
        in_use = _commands_running() if old else ()
        if in_use is None:
            return
        for name in old[max(0, _KEPT_LAYERS - len(names & kept)) :]:
            if not any(str(layers / name) in command for command in in_use):
                self._remove(name)

    # ----- the pointer ------------------------------------------------------

    def _pointer(self) -> dict[str, Any]:
        try:
            value = json.loads((self.home / "current.json").read_bytes())
        except (OSError, ValueError):
            return {}
        return value if isinstance(value, dict) else {}

    def _pointed(self) -> str | None:
        value = self._pointer().get("layer")
        return value if isinstance(value, str) else None

    def commit(self, name: str, *, came_from: str, why: str) -> None:
        """Name the program every later start runs. Called once that program is ready.

        A layer that is gone back from is not offered on this computer again.
        The pointer moves last, and stands as it was when this raises: the
        caller then goes back to the program that ran before.
        """

        state = self._state()
        failed = state.get("failed", [])
        if layer_sequence(name) < layer_sequence(came_from):
            failed = [*(item for item in failed if item != came_from), came_from][-20:]
        left = self._left(came_from, "withdrawn") if why == "withdrawn" else None
        pointer, before = self.home / "current.json", self._pointer()
        after = {"schema_version": 1, "layer": name, "version": self._version_of(name)}
        self.started()
        self._update(previous=came_from, left=left, failed=failed, stays_until=0)
        try:
            if name == SEALED:
                pointer.unlink(missing_ok=True)
            else:
                write_atomic(pointer, json.dumps(after))
        except BaseException:
            # A write can fail after the new file is already in its place.
            if self._pointer() != before:
                write_atomic(pointer, json.dumps(before)) if before else pointer.unlink(missing_ok=True)
            with suppress(OSError):
                self._update(**{key: state.get(key, empty) for key, empty in _CHANGE_NOTES.items()})
            raise
        self.record(came_from, name, why)

    def reject(self, name: str, *, why: str) -> None:
        """A layer that did not become the program: do not offer it again on this computer."""

        failed = [item for item in self._state().get("failed", []) if item != name]
        self._update(failed=[*failed, name][-20:], left=self._left(name, "failed"))
        self.record(name, None, why)

    def _version_of(self, name: str) -> str | None:
        """What a person calls this program."""

        if name == SEALED:
            return self.loader.sealed_version()
        try:
            return self._opened("layer", (self.home / "layers" / f"{name}.json").read_bytes()).get("version")
        except (OSError, LayerError):
            pointer = self._pointer()  # A layer whose key was thrown out can no longer be opened.
            return pointer.get("version") if pointer.get("layer") == name else None

    def unaccepted(self) -> bool:
        """Whether this process was started on trial and the pointer names another program.

        So it is while its restart job looks at it, and for good once that job
        was cut off. A pointer that cannot be read now has said nothing.
        """

        if self.loader is None or self.loader.tried is None:
            return False
        try:
            accepted = json.loads((self.home / "current.json").read_bytes())["layer"]
        except FileNotFoundError:
            accepted = SEALED
        except (OSError, ValueError, KeyError, TypeError):
            return False
        return accepted != (self.active or SEALED)

    def stay(self, seconds: float) -> None:
        """Leaving the running layer failed: do not restart again and again for it."""

        self._update(stays_until=time.time() + seconds)

    def _left(self, name: str, why: str) -> dict[str, Any]:
        """The layer this computer left without being asked, for the panel to say so until the next change."""

        return {"version": self._version_of(name), "why": why, "app": self.loader.sealed_version()}

    def started(self) -> None:
        """This program is ready: the loader's count of starts that were not begins again.

        Said by the service when it is ready, and by a `vibe start` that finds
        it ready, since the loader counted that start too.
        """

        if self.home is not None:
            (self.home / "starts.json").unlink(missing_ok=True)

    def settle(self) -> None:
        """At the start of the service: drop a pointer to a layer that may not run.

        Else every `vibe` command would run another program than this service.
        The loader's own reason is not asked for: it may have been given to the
        process that started this one.
        """

        if self.loader is None or self.loader.tried is not None:
            return
        pointed = self._pointed()
        if pointed is None or pointed == self.active:
            return
        try:
            if self.loader._given_up(str(self.home), pointed, False):
                why = f"not ready in {self.loader.MAX_FAILED_STARTS} starts"
            else:
                self.installed(pointed).check_all()
                return  # A change is under way, and the pointer still names the program it leaves.
        except (LayerError, self.loader.Refused, OSError) as exc:
            if _could_not_look(exc):
                logger.warning("Program layer %s was not used, and could not be read now either: %s", pointed, exc)
                return
            why = str(exc)
        logger.warning("Program layer %s was not used: %s", pointed, why)
        (self.home / "current.json").unlink(missing_ok=True)
        try:
            over = self._opened("layer", (self.home / "layers" / f"{pointed}.json").read_bytes()).get("over") or ()
        except (OSError, LayerError):
            over = (self.loader.sealed_version(),)
        if self.loader.sealed_version() in over:
            self.reject(pointed, why=f"not started: {why}")
        else:
            self.record(pointed, SEALED, "a new app")

    def record(self, came_from: str | None, to: str | None, why: str) -> None:
        """One line per change of program, for whoever counts what was taken back."""

        line = {"at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "from": came_from, "to": to, "why": why}
        try:
            with (self.home / "history.jsonl").open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(line) + "\n")
        except OSError:
            logger.warning("Could not record a change of program", exc_info=True)

    def status(self) -> dict[str, Any] | None:
        """What `/api/version` says about layers; None where there are none."""

        if not self.available:
            return None
        try:
            ready = self.ready()
        except LayerError as exc:
            logger.debug("No program layer is ready: %s", exc)
            ready = None
        previous = self.previous()
        left = self._state().get("left")
        return {
            "active": self.active,
            "sealed_version": self.loader.sealed_version(),
            "ready": ready,
            "back": None if previous == (self.active or SEALED) else {"name": previous, "version": self._version_of(previous)},
            "left": {"version": left["version"], "why": left["why"]} if left and left["app"] == self.loader.sealed_version() else None,
        }


def _could_not_look(exc: BaseException | None) -> bool:
    """Whether a file was there and could not be read, as with too many open files: that says nothing about the layer."""

    while exc is not None:
        if isinstance(exc, OSError) and not isinstance(exc, FileNotFoundError):
            return True
        exc = exc.__cause__ or exc.__context__
    return False


def _commands_running() -> list[str] | None:
    """The command lines on this computer, or None when they cannot be read: then every layer counts as used."""

    import psutil

    try:
        return [" ".join(process.info["cmdline"] or ()) for process in psutil.process_iter(["cmdline"])]
    except (OSError, psutil.Error):
        return None
