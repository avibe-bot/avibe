"""Linux ext4 calibration for the device cut. No default, release selector or startup call.

Predict additional peak bytes before a per-pool margin or existing journals.
Mobile is fitted; main deliberately allows a full checkpoint interval. Neither
budget promises that SQLite can checkpoint with a pinned reader.
"""
from dataclasses import asdict, dataclass

from storage.device_cut_space_inputs import Footprint, UnknownPlan


def _ceil(n: int, d: int) -> int:
    return (n + d - 1) // d


def _blocks(n: int, denominator: int = 1) -> int:
    return 4096 * _ceil(n, 4096 * denominator)


def _wal(page: int, transaction_pages: int) -> int:
    return max(1000, transaction_pages) * (page + 24)


@dataclass(frozen=True)
class CutCost:
    main: int
    mobile: int
    temp: int


# One floor per consuming capacity pool. It covers allocation differences
# between the fitted ext4 filesystem and other filesystems; on the APFS
# holdout it exceeded four times the largest observed pre-margin miss.
# This allowance is not a bound on every filesystem or an extra payload term.
MARGIN_BYTES = 4 * 1024 * 1024


def pool_margin(estimate_bytes: int) -> int:
    """Allocation allowance, once per consuming pool after grouping its estimates."""
    return max(MARGIN_BYTES, _ceil(3 * estimate_bytes, 100)) if estimate_bytes else 0


def estimate(f: Footprint, *, main_mode: str, mobile_mode: str | None) -> CutCost:
    """Explicit caller only. Unknown mode, page size or footprint is not a deficit."""
    if any(type(v) is not int or v < 0 for v in asdict(f).values()):
        raise UnknownPlan('unknown footprint')
    if f.stage_rows > 40_000 or f.evidence_rows > 1_000_000 or f.index_rows > 2_000_000:
        raise UnknownPlan('work exceeds calibrated row range')
    if f.main_page not in (4096, 16384) or main_mode not in ('WAL', 'DELETE'):
        raise UnknownPlan('unmeasured main layout')
    if f.private_page:
        if f.private_page not in (4096, 16384) or mobile_mode not in ('WAL', 'DELETE'):
            raise UnknownPlan('unmeasured private layout')
    elif mobile_mode is not None or f.index_rows or f.index_payload:
        raise UnknownPlan('inconsistent absent private input')

    # Rational coefficients from the frozen sixteen-cell fit; round up once
    # to allocation blocks. Never size from unrelated pages in the live DB.
    main_fixed = 14 * f.main_page
    if main_mode == 'WAL':
        main_fixed += _wal(f.main_page, _ceil(f.stage_payload, f.main_page))
    main = _blocks(main_fixed * 10_000 + 7_200_001 * f.main_page * bool(f.stage_rows)
                   + 17_327 * f.index_rows, 10_000)
    if main_mode == 'DELETE':
        # P5D to P7: 1,413,120 more main bytes for 18,000 more stage rows.
        # Add a separate rounded allowance; preserve the historical predictions.
        main += _blocks(100 * f.stage_rows)
    mobile_fixed = 61_440 + f.index_payload
    if mobile_mode == 'WAL':
        transaction_pages = _ceil(1_263_616 * f.index_rows, 100_000 * f.private_page)
        mobile_fixed += _wal(f.private_page, transaction_pages)
    mobile = _blocks(mobile_fixed * 10_000 + 21_038 * f.evidence_payload
                     + 332_521 * f.evidence_rows + 2_948_356 * f.stage_rows
                     + 57_457 * f.index_rows, 10_000)
    # No observed spill is NOT proof that a later sort needs no space.
    temp = _blocks(2 * f.index_payload) if f.index_rows else 0
    return CutCost(main, mobile, temp)
