"""Standalone device-cut planning. No migration selector, active profile or startup caller.

The issuer must identify the exact edge, exclude competing device work and
recheck inputs *before* the main seal. This is neither a rollback point nor
proof that space is the sole blocker. No deficit is computed for I/O errors.
"""
from __future__ import annotations

from contextlib import contextmanager, ExitStack
from dataclasses import asdict, dataclass
import os
from pathlib import Path
import tempfile

from storage.device_cut_space_inputs import Footprint, UnknownPlan


@dataclass(frozen=True)
class Profile:
    """All coefficients require isolated upper-envelope measurements; no defaults."""
    schema_pages: int  # extra fixed changed pages per store, including phase/receipt writes
    payload_factor: int  # encoding, indexes, stage/debt, image plus active transaction workspace
    row_bytes: int  # record, b-tree and key overhead
    journal_factor: int  # WAL/rollback and growth/checkpoint headroom
    sort_factor: int  # old private index-build spills on the actual SQLite temp pool
    publication_bytes: int  # fixed image/schema, manifest, sentinel and staging overhead per role
    margin_bytes: int  # calibrated floor per capacity pool; independent of whole database size


@dataclass(frozen=True)
class Location:
    directory: Path
    pool: str  # affirmed shared capacity identity, not merely a mount pathname
    available: int  # fresh caller-verified available bytes, including any known quota


@dataclass(frozen=True)
class Pool:
    roles: tuple[str, ...]
    required: int
    available: int
    identity: str

    @property
    def deficit(self):
        return max(0, self.required - self.available)


@dataclass(frozen=True)
class Plan:
    pools: tuple[Pool, ...]
    reservations: tuple[tuple[str, Path, int], ...]


def plan(facts: Footprint, profile: Profile, *, main: Location, mobile: Location, temp: Location,
         main_journals: int, private_journals: int) -> Plan:
    """No backup pool and no credit for cloning, checkpoints or old backups."""
    if not isinstance(profile, Profile) or not all(type(n) is int and n>0 for n in asdict(profile).values()):
        raise UnknownPlan('capacity calibration unavailable')
    if not all(type(n) is int and n>=0 for n in (*asdict(facts).values(), main_journals,private_journals)):
        raise UnknownPlan('unknown footprint')
    def metadata(size, page):
        return 0 if not page else (profile.schema_pages + (size+page-1)//page) * page
    def data(size,rows):
        return profile.payload_factor * (size + rows * profile.row_bytes)
    evidence = data(facts.evidence_payload, facts.evidence_rows)
    debt = data(facts.stage_payload, facts.stage_rows) + evidence
    indexes = data(facts.index_payload, facts.index_rows)
    state = metadata(facts.main_schema,facts.main_page) + debt
    store = (profile.publication_bytes * (1 + bool(facts.private_page)) + metadata(facts.private_schema,facts.private_page)
             + indexes + evidence + debt)
    costs = {'main': (main, main_journals + state * profile.journal_factor),
             'mobile': (mobile, private_journals + store * profile.journal_factor),
             'temp': (temp, indexes * profile.sort_factor)}
    return _group(costs, profile.margin_bytes)


def _group(costs, margin):
    groups = {}
    for role,(loc,cost) in costs.items():
        if cost == 0:
            continue
        if (not isinstance(loc, Location) or type(loc.pool) is not str or not loc.pool
                or not isinstance(loc.directory, Path) or not loc.directory.is_absolute()
                or type(loc.available) is not int or loc.available < 0):
            raise UnknownPlan('unknown pool or quota')
        groups.setdefault(loc.pool,[]).append((role,loc.available,cost))
    pools = tuple(Pool(tuple(t[0] for t in group), margin + sum(t[2] for t in group),
                       min(t[1] for t in group), identity) for identity, group in groups.items())
    return Plan(pools, tuple((role,loc.directory,cost) for role,(loc,cost) in costs.items() if cost))


class ShortSpace(Exception):
    def __init__(self, pools):
        self.pools = tuple(p for p in pools if p.deficit)
        super().__init__()


def _allocate(file, size):
    # posix_fallocate guarantees blocks on supported Linux filesystems. On
    # macOS write + fsync and check allocated blocks, not the logical length.
    fd = file.fileno()
    if hasattr(os,'posix_fallocate'):
        os.posix_fallocate(fd,0,size)
    else:
        chunk = bytes(min(size,1024*1024))
        left = size
        while left:
            written = os.write(fd, chunk[:left])
            if not written:
                raise OSError('short device reservation write')
            left -= written
    os.fsync(fd)
    stat = os.fstat(fd)
    if stat.st_size < size or stat.st_blocks*512 < size:
        raise UnknownPlan('device reservation was not backed by blocks')


@contextmanager
def reserve(plan: Plan):
    """Use before irreversible work. Release each role immediately before use.

    Unlinked descriptors own the blocks: failed allocation or process death
    cannot leave named data behind. Releasing bytes is not atomic with the
    later SQLite write; never turn post-seal exhaustion into pre-cut deferral.
    """
    if any(pool.deficit for pool in plan.pools):
        raise ShortSpace(plan.pools)
    with ExitStack() as stack:
        held = {}
        for role,path,size in plan.reservations:
            file = stack.enter_context(tempfile.TemporaryFile(dir=path))
            _allocate(file,size)
            held[role] = file
        yield lambda role: held.pop(role).close()
