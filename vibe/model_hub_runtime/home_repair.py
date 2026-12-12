"""Read-only adapter from a service-noted Home move to managed engine paths."""

from __future__ import annotations

import os
import stat
from pathlib import Path

from config import home_record, paths
from vibe.model_hub_runtime.journal import JournalError


class RecordedMove(JournalError):
    pass


SETTLING = "engine_home_repair_committed"


def mapped(path: Path, runtime: Path) -> Path | None:
    if runtime.parts[-3:] != ("runtime", "model-hub", "engine") or not path.is_absolute():
        return None
    home = runtime.parents[2]
    candidate = home_record.rebase_into_home(path, home)
    if candidate is None:
        return None
    if ".." in path.parts or ".." in candidate.parts:
        raise JournalError("engine_managed_path_unsafe")
    physical = paths.physical_home(home)
    # Rule 4a can return the physical spelling. A selected spelling must
    # independently be the one this service is using, not a root in the WAL.
    selected = Path(os.environ.get(paths.AVIBE_HOME_ENV) or home).expanduser().absolute()
    for anchor in (physical, home, selected):
        if candidate.is_relative_to(anchor) and paths.physical_home(anchor) == physical:
            base = anchor / "runtime/model-hub/engine"
            if not candidate.is_relative_to(base):
                raise JournalError("engine_managed_path_unsafe")
            return physical / candidate.relative_to(anchor)
    raise JournalError("engine_managed_path_unsafe")


def check_runtime_root(runtime: Path):
    if runtime.parts[-3:] != ("runtime", "model-hub", "engine"):
        return
    for path in (runtime.parent.parent, runtime.parent, runtime, runtime / "versions"):
        try:
            info = path.lstat()
        except FileNotFoundError:
            break
        if not stat.S_ISDIR(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise JournalError("engine_managed_path_unsafe")


def check_tree(runtime: Path):
    def check(path):
        info = path.lstat()
        if (
            stat.S_ISLNK(info.st_mode)
            or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
            or not (stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode))
        ):
            raise JournalError("engine_managed_path_unsafe")

    def failed(exc):
        raise JournalError("engine_managed_path_unsafe") from exc

    check_runtime_root(runtime)
    for parent, dirs, files in os.walk(runtime, onerror=failed, followlinks=False):
        for name in (*dirs, *files):
            check(Path(parent) / name)


def _processes(owner, state, *, retire):
    from types import SimpleNamespace
    from vibe.model_hub_runtime.state import EngineStateStore
    from vibe.model_hub_runtime.supervisor import EngineSupervisor

    if state["preflight"]:
        saved = state["preflight"]
        temporary = EngineSupervisor(installer=SimpleNamespace(), state_store=EngineStateStore(Path(saved["root"])))
        temporary.restored_processes(saved["fingerprint"], retire=retire)
    launch = state["launch"]
    owner.supervisor.restored_processes(launch["fingerprint"] if launch else None, retire=retire)


def settle_processes(owner, state):
    # A crash may separate the commit from this pass. Recheck B's bytes and
    # history before retiring any record, not just the marker in the journal.
    check_tree(owner.manager.runtime_dir)
    if not getattr(owner.channel.verifier, "verifies_binary_before_use", False):
        raise JournalError("engine_verification_unavailable")
    if owner.channel.snapshot() is None and owner.channel.store.state_path.exists():
        raise JournalError("engine_verification_unavailable")
    required = state["pending"]["old"] if state["pending"] else state["active"]
    if required is not None and owner._recovery_target(required, value=state) is None:
        raise JournalError("engine_no_authorized_recovery_target")
    # The local selection is now durably committed. Never pass a copied
    # fingerprint to the ordinary service's orphan reaper. Retry after a
    # crash at this boundary, including after a successful record rename.
    _processes(owner, state, retire=True)
    state.update(launch=None, preflight=None)


def repair(owner):
    """Commit only a verified local candidate; old paths and pids are not authority."""
    from core.model_hub_engine_channel import ResolutionAction, authenticate
    from vibe.model_hub_runtime.lifecycle import EngineGeneration

    journal, manager = owner.journal, owner.manager

    def projection():
        check_tree(manager.runtime_dir)
        return journal.load(repairing=True)

    def history():
        if not getattr(owner.channel.verifier, "verifies_binary_before_use", False):
            raise JournalError("engine_verification_unavailable")
        snapshot = owner.channel.snapshot()
        if snapshot is None and owner.channel.store.state_path.exists():
            raise JournalError("engine_verification_unavailable")
        return snapshot

    with owner.mutation():
        state = projection()
        if state is None:
            raise JournalError("engine_selection_changed")
        snapshot = history()
        _processes(owner, state, retire=False)
        pending = state["pending"]
        selected = pending["old"] if pending else state["active"]
        # Staged roles/witnesses do not authorize an engine start. Revalidation
        # of all retained generations still precedes their respective uses.
        if selected is None:
            state["blocked"] = SETTLING
            owner._save(state)
            return
        gen = EngineGeneration.read(selected, manager.runtime_dir)
        decision = owner.channel.resolve(
            current=gen.asset_release_tag, allow_adoption=False, quarantined=frozenset(state["quarantine"])
        )
        options = {}
        same_pin = False
        if decision.action is ResolutionAction.BLOCKED:
            raise JournalError("engine_withdrawn")
        if decision.action is ResolutionAction.WITHDRAW:
            target = decision.target
            if not target or not snapshot or snapshot.payload.release(target.asset_release_tag) != target:
                raise JournalError("engine_withdrawn")
            raw = target.manifest_bytes
            options.update(envelope=snapshot.envelope.raw, minimum=target.min_avibe_version)
            if not decision.download_authorized:
                manager = manager.offline_copy()
        elif owner.package_transition_required(state):
            raw = manager.bundled_manifest_bytes()
        else:
            same_pin = True
            if gen.origin == "bundled":
                raw = manager.bundled_manifest_bytes()
            else:
                env = journal.provenance(gen.envelope_sha256, kind="envelope")
                _, payload = authenticate(env, roots=owner.channel.roots, verifier=owner.channel.verifier)
                release = payload.release(gen.asset_release_tag)
                if release is None:
                    raise JournalError("engine_minimum_or_provenance_invalid")
                raw = release.manifest_bytes
            owner.authorize(gen, value=state, verify_installed=False, manifest_bytes=raw)
            manifest, archive = owner._manifest(gen, raw)
            canonical = manager._manifest_install_dir(manifest, archive)
            canonical = manager.runtime_dir.resolve(strict=True) / canonical.relative_to(manager.runtime_dir)
            at = Path(gen.install_dir)
            if at.parent != canonical.parent or not (at == canonical or at.name.startswith(canonical.name + "-")):
                raise JournalError("engine_generation_identity_invalid")
            if manager._verified_manifest_binary(at, manifest, archive) is not None:
                journal.retain_bytes(raw, kind="manifest")
                state["blocked"] = SETTLING
                owner._save(state)
                return
            options["generation"] = gen

    def settle(staged):
        # The installer fence is held. Re-read both the actual journal and its
        # shared move evidence, re-check authorization, and retain original
        # process records until this publication has succeeded.
        latest = projection()
        if latest != state:
            raise JournalError("engine_selection_changed")
        history()
        owner.authorize(staged, value=latest, manifest_bytes=raw)
        if same_pin:
            if latest["active"] == selected:
                latest["active"] = staged.document()
            if pending and pending["old"] == selected:
                latest["pending"]["old"] = staged.document()
        latest["blocked"] = SETTLING
        return latest

    result = manager.stage_manifest(raw, restore_journal=settle, **options)
    if not result.get("ok"):
        raise JournalError(str(result.get("reason") or "engine_stage_failed"))
