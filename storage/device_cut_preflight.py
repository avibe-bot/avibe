"""A current pre-seal capacity decision, never an updater exemption or stored receipt."""
from dataclasses import dataclass
from pathlib import Path
from typing import ClassVar

from config import paths
from storage import device_cutover as cut
from storage.device_cut_policy import exact_edge
from storage.device_cut_profile import estimate, MARGIN_BYTES
from storage.device_cut_space import Plan, Pool, _group
from storage.device_cut_space_inputs import observe, UnknownPlan
from storage.device_cutover_admission import CutoverNotReady
from storage.mobile_store_file import require_directory_publication


@dataclass(frozen=True)
class SpaceShort:
    pools: tuple[Pool, ...]
    reason: ClassVar[str] = 'device_cut_space_short'
    update_hold: ClassVar[bool] = True

    @property
    def required_extra_bytes(self) -> int:
        return max(p.deficit for p in self.pools)


def _journals(path):
    total = 0
    for p in cut._sidecars(path):
        try:
            info = p.lstat()
        except FileNotFoundError:
            continue
        if not p.is_file() or p.is_symlink():
            raise UnknownPlan('unknown journal layout')
        total += info.st_size
    return total


def preflight(conn, *, boundary, targets, guard, locate, max_steps, seconds, max_key_bytes) -> Plan | SpaceShort:
    """locate(role, directory) freshly identifies capacity, including applicable quotas.

    For temp, the integration must identify SQLite's actual sort pool. No cached
    Plan or errno is an input. Passing remains a plan, not authority to migrate.
    """
    edge = exact_edge(conn, boundary=boundary, targets=targets, guard=guard)
    if edge is None:
        raise CutoverNotReady('Not the guarded pre-cut edge')
    db = guard.require_registry(conn)
    main = paths.get_sqlite_state_path()
    private = cut._legacy_path()
    with cut._constructor(private), cut._private_input(private, db, guard=guard) as (_, mobile):
        require_directory_publication(private.parent)
        facts = observe(db, mobile, max_steps=max_steps, seconds=seconds, max_key_bytes=max_key_bytes)
        def mode(c):
            return c.execute('PRAGMA journal_mode').fetchone()[0].upper()
        cost = estimate(facts, main_mode=mode(db), mobile_mode=mode(mobile) if mobile is not None else None)
        work = [('main', main.parent, cost.main + _journals(main)),
                ('mobile', private.parent, cost.mobile + _journals(private)), ('temp', None, cost.temp)]
        costs = {}
        for role, directory, size in work:
            if size:
                location = locate(role, directory)
                if directory is not None and (location is None or location.directory != Path(directory)):
                    raise UnknownPlan('unbound capacity location')
                costs[role] = (location, size)
        current = _group(costs, MARGIN_BYTES)
        if exact_edge(conn, boundary=boundary, targets=targets, guard=guard) != edge:
            raise CutoverNotReady('Pre-cut edge changed')
        deficient = tuple(p for p in current.pools if p.deficit)
        return SpaceShort(deficient) if deficient else current
