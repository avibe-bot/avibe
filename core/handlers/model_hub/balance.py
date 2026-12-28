"""Balances of API-key Sources: what is left where a key pays per use.

A Source's key either talks to a vendor directly or to a relay the user put in
between. Some of both answer "what is left" to the same ordinary key. This module
turns those answers into one `balance-summary.schema.json` account per relay host
(several keys there usually spend one wallet) and one per direct Source.

It is a report and nothing else: resolution, admission and quota pauses never read
it. In particular it is not part of the quota summary, whose forced read resumes
paused Sources.

The runtime adapter makes the calls and holds the key; only parsed figures reach
this module, and neither a key nor an upstream text ever leaves it.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import threading
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable, Final, Literal, Mapping, Optional, Sequence
from urllib.parse import urlsplit

from .quota import (
    SubscriptionQuotaError,
    _RATE_LIMIT_COOLDOWN_CEILING,
    _cooldown,
    _iso,
    _load_object,
    _moment,
    _not_json,
    _number,
    _percent,
    _read_cache_bytes,
)
from .state_file import write_state_document

logger = logging.getLogger(__name__)

BalanceFailure = Literal["refused", "rate_limited", "unsupported", "unavailable", "malformed"]
RelaySite = Literal["sub2api", "new-api"]
RELAY_SITES: Final[tuple[str, ...]] = ("sub2api", "new-api")

BALANCE_REFRESH_INTERVAL: Final = timedelta(minutes=5)
BALANCE_FORCED_REFRESH_INTERVAL: Final = timedelta(seconds=30)
# With nobody looking, one reading an hour is what 「enough for N days」 needs.
BALANCE_SAMPLE_INTERVAL: Final = timedelta(hours=1)
BALANCE_READ_DEADLINE_SECONDS: Final = 12.0
BALANCE_STALE_WAIT_SECONDS: Final = 0.15
# Without a key a host only says what it is. With one, sub2api first adds up everything
# the key ever did, which takes a much-used key far longer.
BALANCE_PROBE_TIMEOUT_SECONDS: Final = 10.0
BALANCE_FETCH_TIMEOUT_SECONDS: Final = 60.0
BALANCE_MAX_CONCURRENT_ACCOUNTS: Final = 4

_PACE_WINDOW: Final = timedelta(days=7)
_PACE_MIN_SPAN: Final = timedelta(days=1)
# An hourly tick may come a little early; it still counts as the hour's sample.
_SAMPLE_SPACING: Final = timedelta(minutes=55)
# A host that is no relay may become one; ask again after this long.
_NOT_A_RELAY_RECHECK: Final = timedelta(days=7)
# new-api counts a balance read with sign-ins: 20 in 20 minutes per caller address. We take about half.
_NEW_API_ROUND: Final = 10
_NEW_API_REST: Final = timedelta(minutes=10)
_NEW_API_REST_PER_READ: Final = timedelta(minutes=2)
_CACHE_VERSION: Final = 1
_MAX_CACHE_BYTES: Final = 2 * 1024 * 1024
_MAX_ROWS: Final = 64
_MAX_AMOUNT: Final = 1e12
_CURRENCY: Final = re.compile(r"[A-Z]{3}")
# Spellings of an authority that two URL parsers may read as two hosts.
_UNCLEAR_AUTHORITY: Final = re.compile(r"[\\%@\s\x00-\x1f\x7f]")
_LONG_FRACTION: Final = re.compile(r"(\.\d{6})\d+")

# Vendors whose official API tells an ordinary key its balance, its plan or its own cap.
DIRECT_BALANCE_ROOTS: Final[Mapping[str, tuple[str, str]]] = {
    "api.deepseek.com": ("deepseek", "https://api.deepseek.com"),
    "api.moonshot.cn": ("moonshot-cny", "https://api.moonshot.cn"),
    "api.moonshot.ai": ("moonshot-usd", "https://api.moonshot.ai"),
    "open.bigmodel.cn": ("zhipu", "https://open.bigmodel.cn"),
    "api.z.ai": ("zhipu", "https://api.z.ai"),
    "api.minimax.cn": ("minimax", "https://api.minimax.cn"),
    "api.minimaxi.com": ("minimax", "https://api.minimaxi.com"),
    "api.minimax.io": ("minimax", "https://api.minimax.io"),
    "openrouter.ai": ("openrouter", "https://openrouter.ai"),
}
_LIMIT_SECONDS: Final[Mapping[str, int]] = {"5h": 5 * 3600, "1d": 86400, "7d": 7 * 86400}


class BalanceError(RuntimeError):
    """A sanitized failure of one reading. Carries no upstream text.

    ``host_wide`` says the host itself did not serve us, so its other keys need
    not be tried in the same round.
    """

    def __init__(
        self, reason: BalanceFailure, *, host_wide: bool = False, retry_after_seconds: Optional[float] = None,
    ):
        super().__init__(f"balance {reason}")
        self.reason: BalanceFailure = reason
        self.host_wide = host_wide
        self.retry_after_seconds = retry_after_seconds


# ── Where a key may be asked ────────────────────────────────────────────────


@dataclass(frozen=True)
class BalanceTarget:
    """The one place a Source's key may be asked: the host it is already used with."""

    kind: Literal["relay", "direct"]
    root: str
    host: str
    # A direct vendor is known by its address; a relay is asked what it is.
    site: Optional[str] = None


def balance_target(base_url: Optional[str], official_hosts: frozenset[str]) -> Optional[BalanceTarget]:
    """Where to ask for a Source at ``base_url``; None when the vendor tells an ordinary key nothing.

    ``base_url`` is the effective address, the vendor's official one included.
    """

    if not base_url:
        return None
    try:
        parts = urlsplit(base_url)
        port = parts.port
        host = (parts.hostname or "").removesuffix(".").lower()
    except ValueError:
        return None
    scheme = parts.scheme.lower()
    if scheme not in {"http", "https"} or not host or port == 0 or _UNCLEAR_AUTHORITY.search(parts.netloc):
        return None
    if host.endswith("."):
        # Two dots name no host; dropping one of them would name another.
        return None
    if not host.isascii():
        # Libraries disagree on which domain such a name is, and a key must not follow
        # a guess to another one. Its xn-- spelling is one name everywhere.
        return None
    default_port = port in {None, 443 if scheme == "https" else 80}
    direct = DIRECT_BALANCE_ROOTS.get(host)
    if direct is not None and scheme == "https" and default_port:
        return BalanceTarget("direct", direct[1], host, direct[0])
    if direct is not None or host in official_hosts:
        return None
    segments = [part for part in parts.path.split("/") if part]
    # The protocol's own suffixes, then sub2api's platform prefix: there, a spent
    # key is refused, while the plain address still answers it.
    if segments and segments[-1] in {"v1", "v1beta"}:
        segments.pop()
    if segments and segments[-1] == "antigravity":
        segments.pop()
    label = f"[{host}]" if ":" in host else host
    if not default_port:
        label = f"{label}:{port}"
    return BalanceTarget("relay", "/".join([f"{scheme}://{label}", *segments]), label)


# A fingerprint of the host, matched whole; no error of a model call is classified here.
_SUB2API_REFUSAL: Final = {"code": "API_KEY_REQUIRED"}


def is_sub2api_refusal(status: int, body: bytes) -> bool:
    """Whether a keyless `GET /v1/usage` was refused the way sub2api refuses it."""

    if status != 401:
        return False
    try:
        payload = json.loads(body)
    except (UnicodeDecodeError, ValueError, RecursionError):
        return False
    return isinstance(payload, dict) and payload.items() >= _SUB2API_REFUSAL.items()


def is_new_api_status(status: int, body: bytes) -> bool:
    """Whether a keyless `GET /api/status` is that of new-api or the one-api it grew from."""

    if status != 200:
        return False
    try:
        return _quota_unit(_object(_load(body).get("data"))) is not None
    except BalanceError:
        return False


# ── Parsers ─────────────────────────────────────────────────────────────────


def _money(value: object) -> Optional[float]:
    if isinstance(value, str) and len(value) <= 40:
        try:
            value = float(value)
        except ValueError:
            return None
    number = _number(value)
    return round(number, 8) if number is not None and abs(number) < _MAX_AMOUNT else None


def _time(value: object) -> Optional[datetime]:
    # Go writes nanoseconds; Python 3.10 reads at most microseconds.
    return _moment(_LONG_FRACTION.sub(r"\1", value)) if isinstance(value, str) and len(value) <= 64 else None


def _week_end(started: Optional[datetime]) -> Optional[datetime]:
    try:
        # In UTC, as it is written: a local year 9999 can be past the last writable moment.
        return started.astimezone(timezone.utc) + timedelta(days=7) if started is not None else None
    except OverflowError:
        return None


def _limit(period: str, limit: object, used: object, resets_at: Optional[datetime]) -> Optional[dict[str, Any]]:
    spent = _money(used)
    if spent is None:
        return None
    cap = _money(limit)
    if cap is None or cap <= 0:
        return {"period": period, "limit": None, "used": spent, "remaining": None, "used_pct": None, "resets_at": None}
    return {
        "period": period,
        "limit": cap,
        "used": spent,
        "remaining": round(max(0.0, cap - spent), 8),
        "used_pct": _percent(spent / cap * 100),
        "resets_at": _iso(resets_at) if resets_at is not None else None,
    }


def _share(period: str, used_pct: object, resets_at: Optional[datetime]) -> Optional[dict[str, Any]]:
    """A limit told only as a share of it: no amounts."""

    share = _percent(used_pct)
    if share is None:
        return None
    return {
        "period": period, "limit": None, "used": None, "remaining": None,
        "used_pct": share, "resets_at": _iso(resets_at) if resets_at is not None else None,
    }


def _cap(period: str, limit: float, used: float) -> Optional[dict[str, Any]]:
    """A limit that is known to be one: a cap of zero is nothing left, and an unreadable one is not "unlimited"."""

    cap, spent = _money(limit), _money(used)
    if cap is None or spent is None or spent < 0:
        raise BalanceError("malformed")
    if cap > 0:
        return _limit(period, cap, spent, None)
    return {"period": period, "limit": 0.0, "used": spent, "remaining": 0.0, "used_pct": 100.0, "resets_at": None}


def _unix(value: object, *, per_second: int = 1) -> Optional[datetime]:
    number = _number(value)
    if number is None or number <= 0:
        return None
    try:
        return datetime.fromtimestamp(number / per_second, tz=timezone.utc)
    except (OverflowError, OSError, ValueError):
        return None


def _reading(basis: str, **figures: Any) -> dict[str, Any]:
    """The figures a host told; what is not named here it did not tell."""

    return {
        "basis": basis, "balances": [], "limits": [], "expires_at": None, "expiry_known": False,
        "currency": None, "today_spend": None, "month_spend": None, **figures,
    }


def _object(value: object) -> Mapping[str, Any]:
    return value if isinstance(value, dict) else {}


def _rows(value: object) -> list[Mapping[str, Any]]:
    return [_object(row) for row in value[:_MAX_ROWS]] if isinstance(value, list) else []


def _load(body: object) -> dict[str, Any]:
    try:
        return _load_object(body)
    except SubscriptionQuotaError:
        raise BalanceError("malformed") from None


def parse_sub2api(body: object, *, now: datetime) -> dict[str, Any]:
    """Parse sub2api's `GET /v1/usage`.

    A key with its own cap or windows reports those and says nothing of the
    wallet behind it; a key in a subscription group reports the plan; any other
    key reports its user's wallet. Money is USD.
    """

    payload = _load(body)
    mode = payload.get("mode")
    if mode not in ("quota_limited", "unrestricted") or not isinstance(payload.get("isValid"), bool):
        raise BalanceError("malformed")
    daily = payload.get("daily_usage")
    spent = [_money(row.get("actual_cost")) for row in _rows(daily)] if isinstance(daily, list) else None
    reading: dict[str, Any] = {
        "balances": [],
        "limits": [],
        "expires_at": None,
        "expiry_known": False,
        "currency": "USD",
        "today_spend": _money(_object(_object(payload.get("usage")).get("today")).get("actual_cost")),
        "month_spend": round(sum(spent), 8) if spent is not None and None not in spent else None,
    }
    limits: list[Optional[dict[str, Any]]] = []
    expires: object = None
    if mode == "quota_limited":
        reading.update(basis="key_limit", expiry_known=True)
        expires = payload.get("expires_at")
        for row in _rows(payload.get("rate_limits")):
            period = row.get("window")
            if isinstance(period, str) and period in _LIMIT_SECONDS:
                limits.append(_limit(period, row.get("limit"), row.get("used"), _time(row.get("reset_at"))))
        quota = _object(payload.get("quota"))
        if quota:
            limits.append(_limit("total", quota.get("limit"), quota.get("used"), None))
    elif "balance" in payload:
        amount = _money(payload["balance"])
        if amount is None:
            raise BalanceError("malformed")
        reading["basis"] = "balance"
        reading["balances"] = [{"currency": "USD", "amount": amount, "topped_up": None, "granted": None}]
    else:
        reading["basis"] = "plan"
        plan = _object(payload.get("subscription"))
        if plan:
            reading["expiry_known"] = True
            expires = plan.get("expires_at")
            week_ends = _week_end(_time(plan.get("weekly_window_start")))
            # The relay clears a finished week at the next request, not in this report.
            week_over = week_ends is not None and week_ends <= now
            limits = [
                _limit("1d", plan.get("daily_limit_usd"), plan.get("daily_usage_usd"), None),
                _limit(
                    "7d", plan.get("weekly_limit_usd"), 0 if week_over else plan.get("weekly_usage_usd"),
                    None if week_over else week_ends,
                ),
                _limit("30d", plan.get("monthly_limit_usd"), plan.get("monthly_usage_usd"), None),
            ]
    reading["limits"] = [limit for limit in limits if limit is not None]
    moment = _time(expires)
    reading["expires_at"] = _iso(moment) if moment is not None else None
    return reading


def parse_deepseek(body: object, *, now: datetime) -> dict[str, Any]:
    """Parse DeepSeek's `GET /user/balance`: the account's balance in each currency it holds."""

    balances: dict[str, dict[str, Any]] = {}
    for row in _rows(_load(body).get("balance_infos")):
        currency, amount = row.get("currency"), _money(row.get("total_balance"))
        if isinstance(currency, str) and _CURRENCY.fullmatch(currency) and amount is not None:
            balances.setdefault(currency, {
                "currency": currency,
                "amount": amount,
                "topped_up": _money(row.get("topped_up_balance")),
                "granted": _money(row.get("granted_balance")),
            })
    if not balances:
        raise BalanceError("malformed")
    return {
        "basis": "balance",
        "balances": list(balances.values()),
        "limits": [],
        "expires_at": None,
        "expiry_known": False,
        "currency": None,
        "today_spend": None,
        "month_spend": None,
    }


def parse_moonshot(body: object, *, now: datetime, currency: str) -> dict[str, Any]:
    """Parse Moonshot's `GET /v1/users/me/balance`; the host decides the currency, the answer does not name it."""

    data = _object(_load(body).get("data"))
    amount = _money(data.get("available_balance"))
    if amount is None:
        raise BalanceError("malformed")
    return _reading("balance", balances=[{
        "currency": currency, "amount": amount,
        "topped_up": _money(data.get("cash_balance")), "granted": _money(data.get("voucher_balance")),
    }])


_ZHIPU_PERIODS: Final[Mapping[object, str]] = {3: "5h", 6: "7d"}


def parse_zhipu(body: object, *, now: datetime) -> dict[str, Any]:
    """Parse the coding plan's usage at Zhipu and Z.ai: shares of its windows.

    A key without a plan is refused here although its model calls work, and with
    HTTP 200. So any answer without windows means "tells this key nothing".
    """

    rows = _rows(_object(_load(body).get("data")).get("limits"))
    for kind in ("TOKENS_LIMIT", "CREDIT_LIMIT"):
        limits: dict[str, dict[str, Any]] = {}
        for row in rows:
            unit = row.get("unit")
            period = _ZHIPU_PERIODS.get(unit) if type(unit) is int else None
            if period is None or not row.items() >= {"type": kind}.items():
                continue
            limit = _share(period, row.get("percentage"), _unix(row.get("nextResetTime"), per_second=1000))
            if limit is not None:
                limits.setdefault(period, limit)
        if limits:
            return _reading("plan", limits=list(limits.values()))
    raise BalanceError("unsupported")


_MINIMAX_NO_LIMIT: Final = 3
_PERCENT_TEXT: Final = re.compile(r"(\d{1,6}(?:\.\d{1,6})?)%?")


def _percent_text(value: object) -> Optional[float]:
    match = _PERCENT_TEXT.fullmatch(value.strip()) if isinstance(value, str) and len(value) <= 20 else None
    return float(match[1]) if match else None


def parse_minimax(body: object, *, now: datetime) -> dict[str, Any]:
    """Parse MiniMax's plan usage. A pay-as-you-go key is refused here although its model calls work."""

    limits = []
    for pool in _rows(_load(body).get("model_remains")):
        if pool.get("model_name") != "general":
            continue
        for period, name, end in (("5h", "current_interval", "end_time"), ("7d", "current_weekly", "weekly_end_time")):
            if pool.get(f"{name}_status") == _MINIMAX_NO_LIMIT:
                continue
            used, total = _percent_text(pool.get(f"{name}_used_percent")), _percent_text(pool.get(f"{name}_total_percent"))
            if used is not None and total:
                limits.append(_share(period, used / total * 100, _unix(pool.get(end), per_second=1000)))
        break
    limits = [limit for limit in limits if limit is not None]
    if not limits:
        raise BalanceError("unsupported")
    return _reading("plan", limits=limits)


_OPENROUTER_PERIODS: Final[Mapping[object, str]] = {"daily": "1d", "weekly": "7d", "monthly": "30d", None: "total"}


def parse_openrouter(body: object, *, now: datetime) -> dict[str, Any]:
    """Parse OpenRouter's `GET /api/v1/key`: this key's own cap and spend. The account's credits need another key."""

    data = _object(_load(body).get("data"))
    spent, cap, left = (_money(data.get(name)) for name in ("usage", "limit", "limit_remaining"))
    if spent is None or "limit" not in data:
        raise BalanceError("malformed")
    reset = data.get("limit_reset")
    period = _OPENROUTER_PERIODS.get(reset) if reset is None or isinstance(reset, str) else None
    limit = None
    if data["limit"] is None:
        limit = _limit("total", None, spent, None)
    elif cap is not None and left is not None and period is not None:
        limit = _cap(period, cap, cap - left)
    expires = _time(data.get("expires_at"))
    return _reading(
        "key_limit", limits=[limit] if limit is not None else [], currency="USD",
        expires_at=_iso(expires) if expires is not None else None,
        expiry_known=expires is not None or ("expires_at" in data and data["expires_at"] is None),
        # Its month is the calendar's, not the last 30 days.
        today_spend=_money(data.get("usage_daily")),
    )


# ── new-api, and the one-api it grew from ───────────────────────────────────


def _quota_unit(status: Mapping[str, Any]) -> Optional[float]:
    """How many of the relay's own units make one dollar."""

    unit = _number(status.get("quota_per_unit"))
    return unit if unit is not None and unit > 0 else None


def parse_new_api_token(body: object, status: Mapping[str, Any]) -> dict[str, Any]:
    """Parse new-api's `GET /api/usage/token/`: the key's own quota, and its user's wallet if the key may see it."""

    data, unit = _object(_load(body).get("data")), _quota_unit(status)
    left, used = _number(data.get("total_available")), _number(data.get("total_used"))
    unlimited = data.get("unlimited_quota")
    if unit is None or left is None or used is None or used < 0 or not isinstance(unlimited, bool):
        raise BalanceError("malformed")
    wallet = _number(_object(data.get("user_quota")).get("total_available"))
    amount = _money(wallet / unit) if wallet is not None else None
    if wallet is not None and amount is None:
        raise BalanceError("malformed")
    limit = None
    if not unlimited:
        limit = _cap("total", (left + used) / unit, used / unit)
    elif wallet is None:
        limit = _limit("total", None, used / unit, None)
    expires = data.get("expires_at")
    ends = _unix(expires)
    return _reading(
        "balance" if amount is not None else "key_limit",
        balances=[{"currency": "USD", "amount": amount, "topped_up": None, "granted": None}] if amount is not None else [],
        limits=[limit] if limit is not None else [], currency="USD",
        expires_at=_iso(ends) if ends is not None else None,
        expiry_known=ends is not None or (type(expires) is int and expires == 0),
    )


# What both relays answer for a key without a cap.
_ONE_API_UNLIMITED: Final = 100_000_000


def parse_one_api_billing(subscription: object, usage: object, status: Mapping[str, Any]) -> dict[str, Any]:
    """Parse the OpenAI-style billing pair of one-api and older new-api: a key's cap and what it used.

    An administrator can make them speak of the account instead, and nothing in
    the answer says so.
    """

    bill = _load(subscription)
    cap, spent = _money(bill.get("hard_limit_usd")), _money(_load(usage).get("total_usage"))
    unit = _quota_unit(status)
    if cap is None or spent is None or spent < 0 or unit is None:
        raise BalanceError("malformed")
    spent /= 100
    unlimited = cap == _ONE_API_UNLIMITED
    if status.get("display_in_currency") is False:
        # Shown in the relay's own units, under a name that says dollars.
        cap, spent = cap / unit, spent / unit
    if not unlimited and (cap <= 0 or cap <= spent):
        # The relay refuses a spent key before it answers here, so this is not a key's cap.
        raise BalanceError("malformed")
    ends = _unix(bill.get("access_until"))
    limit = _limit("total", None, spent, None) if unlimited else _cap("total", cap, spent)
    return _reading(
        "key_limit", limits=[limit] if limit is not None else [],
        currency="CNY" if status.get("quota_display_type") == "CNY" else "USD",
        expires_at=_iso(ends) if ends is not None else None, expiry_known=ends is not None,
    )


# ── Asking ──────────────────────────────────────────────────────────────────

# How a request names the key: the Authorization header's value, or None to send none.
BEARER: Final = "Bearer {key}"
BARE: Final = "{key}"

# One GET below the Source's own root. Answers the body of a 200; raises BalanceError otherwise.
Ask = Callable[[str, Optional[str]], Awaitable[bytes]]


async def _read_one(ask: Ask, path: str, parser: Callable[..., dict[str, Any]], now: datetime, **facts: Any) -> dict[str, Any]:
    return parser(await ask(path, BEARER), now=now, **facts)


async def _read_plan(ask: Ask, path: str, form: str, parser: Callable[..., dict[str, Any]], now: datetime) -> dict[str, Any]:
    """Read an address that serves plan keys only: it refuses a good pay-as-you-go key too."""

    try:
        return parser(await ask(path, form), now=now)
    except BalanceError as exc:
        if exc.reason == "refused":
            raise BalanceError("unsupported") from None
        raise


async def _read_new_api(ask: Ask, now: datetime) -> dict[str, Any]:
    status = _object(_load(await ask("/api/status", None)).get("data"))
    try:
        return parse_new_api_token(await ask("/api/usage/token/", BEARER), status)
    except BalanceError as exc:
        if exc.reason not in ("unsupported", "malformed"):
            raise
    # one-api and older new-api have no such address, or answer it with their web page.
    return parse_one_api_billing(
        await ask("/v1/dashboard/billing/subscription", BEARER), await ask("/v1/dashboard/billing/usage", BEARER), status,
    )


_READERS: Final[Mapping[str, Callable[[Ask, datetime], Awaitable[dict[str, Any]]]]] = {
    "sub2api": lambda ask, now: _read_one(ask, "/v1/usage", parse_sub2api, now),
    "new-api": _read_new_api,
    "deepseek": lambda ask, now: _read_one(ask, "/user/balance", parse_deepseek, now),
    "moonshot-cny": lambda ask, now: _read_one(ask, "/v1/users/me/balance", parse_moonshot, now, currency="CNY"),
    "moonshot-usd": lambda ask, now: _read_one(ask, "/v1/users/me/balance", parse_moonshot, now, currency="USD"),
    "zhipu": lambda ask, now: _read_plan(ask, "/api/monitor/usage/quota/limit", BARE, parse_zhipu, now),
    "minimax": lambda ask, now: _read_plan(ask, "/backend/account/token_plan/remains_percent", BEARER, parse_minimax, now),
    "openrouter": lambda ask, now: _read_one(ask, "/api/v1/key", parse_openrouter, now),
}


async def read_balance(site: str, ask: Ask, *, now: datetime) -> dict[str, Any]:
    reader = _READERS.get(site)
    if reader is None:
        raise BalanceError("unsupported")
    return await reader(ask, now)


async def recognize_site(probe: Callable[[str], Awaitable[tuple[int, bytes]]]) -> Optional[str]:
    """Which known relay answers, from requests without a key."""

    if is_sub2api_refusal(*await probe("/v1/usage")):
        return "sub2api"
    return "new-api" if is_new_api_status(*await probe("/api/status")) else None


# ── How long it lasts ───────────────────────────────────────────────────────

Sample = tuple[datetime, float]


def balance_pace(samples: Sequence[Sample]) -> tuple[Optional[float], Optional[float]]:
    """(average fall per day, days left), from the balance's own readings.

    Falls are added up and rises left out, because a rise is a top-up. What other
    users of the wallet spend is therefore included. Nothing is said before the
    readings span a day, or when the balance did not fall.
    """

    if len(samples) < 2:
        return None, None
    span = samples[-1][0] - samples[0][0]
    fall = sum(max(0.0, before[1] - after[1]) for before, after in zip(samples, samples[1:]))
    if span < _PACE_MIN_SPAN or fall < 1e-6:
        return None, None
    per_day = fall / (span / timedelta(days=1))
    amount = samples[-1][1]
    return round(per_day, 6), round(amount / per_day, 1) if amount > 0 else None


def _spent(figures: Mapping[str, Any], now: datetime) -> tuple[bool, Optional[str]]:
    """Whether nothing is left, and when that ends (None when only a person can end it, or unknown)."""

    if figures["balances"] and all(row["amount"] <= 0 for row in figures["balances"]):
        return True, None
    ends = [
        limit["resets_at"] for limit in figures["limits"]
        if (limit["remaining"] <= 0 if limit["remaining"] is not None else (limit["used_pct"] or 0) >= 100)
        and ((end := _moment(limit["resets_at"])) is None or end > now)
    ]
    return bool(ends), None if None in ends else max(ends, default=None)


# ── The readings we keep ────────────────────────────────────────────────────


@dataclass(frozen=True)
class BalanceSourceRef:
    source_id: str
    vendor: str
    display_name: str
    credential_ref: str
    credential_generation: Optional[str]
    # The effective address: the Source's own, or its vendor's official one.
    base_url: Optional[str]

    @property
    def grant(self) -> tuple[str, Optional[str]]:
        return self.credential_ref, self.credential_generation


@dataclass
class _Reading:
    grant: tuple[str, Optional[str]]
    figures: dict[str, Any]
    fetched_at: datetime


@dataclass
class _Balance:
    """One amount, the Sources that reported it, and its hourly samples."""

    currency: str
    amount: float
    topped_up: Optional[float]
    granted: Optional[float]
    fetched_at: datetime
    source_ids: list[str]
    samples: list[Sample] = field(default_factory=list)


@dataclass
class _Account:
    readings: dict[str, _Reading] = field(default_factory=dict)
    balances: list[_Balance] = field(default_factory=list)
    failures: dict[str, BalanceFailure] = field(default_factory=dict)
    # The keys the last round was about.
    asked: dict[str, tuple[str, Optional[str]]] = field(default_factory=dict)
    attempted_at: Optional[datetime] = None
    # When each key was last asked about, whatever came of it.
    tried: dict[str, datetime] = field(default_factory=dict)
    cooldown_until: Optional[datetime] = None
    task: Optional[asyncio.Task[None]] = None

    def last_read(self) -> Optional[datetime]:
        return max((reading.fetched_at for reading in self.readings.values()), default=None)


@dataclass(frozen=True)
class _Group:
    key: str
    target: BalanceTarget
    refs: tuple[BalanceSourceRef, ...]


Recognize = Callable[[str], Awaitable[Optional[str]]]
Fetch = Callable[[BalanceSourceRef, str, str], Awaitable[Mapping[str, Any]]]


class BalanceBook:
    """Last-good balances per account, read at most every refresh interval.

    A failure never discards the last good figures: they are reported ``stale``
    with their own time. Readings of a Source whose key was replaced are dropped.
    """

    def __init__(
        self,
        *,
        recognize: Recognize,
        fetch: Fetch,
        now: Callable[[], datetime],
        official_hosts: Callable[[], frozenset[str]],
        cache_path: Optional[Path] = None,
    ):
        self._recognize = recognize
        self._fetch = fetch
        self._now = now
        self._official_hosts = official_hosts
        self._cache_path = cache_path
        self._accounts: dict[str, _Account] = {}
        # What each relay address turned out to be, by its account key: a site, or None for no known relay.
        self._sites: dict[str, tuple[Optional[str], datetime]] = {}
        # When a relay that counts our reads with sign-ins may be read again. Kept apart from the
        # account, and in the file, so that no new key, forced read or restart shortens it.
        self._rests: dict[str, datetime] = {}
        # Sources that served a request after their last reading, whatever it said.
        self._served: set[str] = set()
        self._slots = asyncio.Semaphore(BALANCE_MAX_CONCURRENT_ACCOUNTS)
        self._load_lock = asyncio.Lock()
        self._loaded = cache_path is None
        self._io_lock = threading.Lock()
        self._version = 0
        self._written = 0
        self._closed = False

    # -- reads ----------------------------------------------------------------

    async def summary(self, refs: Sequence[BalanceSourceRef], *, force: bool = False) -> dict[str, Any]:
        """Report every account, re-reading the ones that are due."""

        groups, unsupported = await self._prepare(refs)
        interval = BALANCE_FORCED_REFRESH_INTERVAL if force else BALANCE_REFRESH_INTERVAL
        cold: list[asyncio.Task[None]] = []
        warm: list[asyncio.Task[None]] = []
        for group in groups:
            task = self._schedule(group, interval)
            if task is not None:
                known = bool(self._accounts[group.key].readings)
                (warm if known and not force else cold).append(task)
        if cold:
            # A slow relay must not hold the page: it lands in the next read.
            await asyncio.wait(cold, timeout=BALANCE_READ_DEADLINE_SECONDS)
        elif warm:
            await asyncio.wait(warm, timeout=BALANCE_STALE_WAIT_SECONDS)
        return self._report(groups, unsupported)

    async def sample(self, refs: Sequence[BalanceSourceRef]) -> None:
        """Take the hour's reading of every account that nobody has read since."""

        groups, _unsupported = await self._prepare(refs)
        tasks = [
            task for group in groups
            if (task := self._schedule(group, _SAMPLE_SPACING, since_last_read=True)) is not None
        ]
        if tasks:
            await asyncio.wait(tasks)

    def served(self, source_id: str) -> None:
        """A request on this Source succeeded, which outranks an older reading of nothing left."""

        self._served.add(source_id)

    def exhausted_sources(self) -> dict[str, Optional[str]]:
        """Sources whose last successful reading said nothing is left, with the time it is, or None.

        Answered from memory. A failed or missing reading never puts a Source
        here. For display only: routing still tries such a Source.
        """

        now = self._now()
        return {
            source_id: resets_at
            for account in self._accounts.values()
            for source_id, reading in account.readings.items()
            if source_id not in self._served
            for spent, resets_at in [_spent(reading.figures, now)]
            if spent
        }

    async def close(self) -> None:
        self._closed = True
        tasks = [account.task for account in self._accounts.values() if account.task is not None]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def _prepare(self, refs: Sequence[BalanceSourceRef]) -> tuple[list[_Group], list[str]]:
        async with self._load_lock:
            if not self._loaded:
                self._accounts, self._sites, self._rests = await asyncio.to_thread(self._load)
                self._loaded = True
        official = self._official_hosts()
        members: dict[str, tuple[BalanceTarget, list[BalanceSourceRef]]] = {}
        unsupported: list[str] = []
        named: set[str] = set()
        for ref in refs:
            target = balance_target(ref.base_url, official)
            if target is None:
                unsupported.append(ref.source_id)
                continue
            identity = target.root if target.kind == "relay" else f"source:{ref.source_id}"
            key = f"bal_{hashlib.sha256(identity.encode('utf-8')).hexdigest()[:16]}"
            named.add(key)
            if self._known_not_relay(key):
                unsupported.append(ref.source_id)
                continue
            members.setdefault(key, (target, []))[1].append(ref)
        groups = [_Group(key, target, tuple(items)) for key, (target, items) in members.items()]
        if self._prune(groups, named):
            await self._persist()
        return groups, unsupported

    def _known_not_relay(self, key: str) -> bool:
        known = self._sites.get(key)
        return (
            known is not None and known[0] is None
            and timedelta(0) <= self._now() - known[1] < _NOT_A_RELAY_RECHECK
        )

    def _prune(self, groups: Sequence[_Group], named: set[str]) -> bool:
        """Forget what belongs to a removed Source, a replaced key or an address no longer used."""

        changed = False
        live = {group.key: group for group in groups}
        for key in [key for key in self._accounts if key not in live]:
            account = self._accounts.pop(key)
            if account.task is not None:
                account.task.cancel()
            changed = True
        for key, account in self._accounts.items():
            grants = {ref.source_id: ref.grant for ref in live[key].refs}
            gone = [sid for sid, reading in account.readings.items() if grants.get(sid) != reading.grant]
            for source_id in gone:
                del account.readings[source_id]
                self._served.discard(source_id)
            if gone:
                changed = True
                for balance in account.balances:
                    balance.source_ids = [sid for sid in balance.source_ids if sid not in gone]
                account.balances = [balance for balance in account.balances if balance.source_ids]
            if account.asked and account.asked != grants:
                # A new or replaced key is read now, not when the old round's turn comes,
                # and a round still out must not file the old key's figures.
                if account.task is not None:
                    account.task.cancel()
                    account.task = None
                account.attempted_at = None
                account.failures = {
                    sid: why for sid, why in account.failures.items() if grants.get(sid) == account.asked.get(sid)
                }
                account.asked = {}
        for key in [key for key in self._sites if key not in named]:
            del self._sites[key]
            changed = True
        return changed

    def _schedule(
        self, group: _Group, interval: timedelta, *, since_last_read: bool = False,
    ) -> Optional[asyncio.Task[None]]:
        account = self._accounts.setdefault(group.key, _Account())
        if account.task is not None and not account.task.done():
            return account.task
        now = self._now()
        rest = self._rests.get(group.key)
        if rest is not None and timedelta(0) < rest - now <= _NEW_API_REST_PER_READ * _NEW_API_ROUND:
            return None
        # A wait longer than any we set means the clock was set back; it is over.
        if self._closed or (
            account.cooldown_until is not None
            and timedelta(0) < account.cooldown_until - now <= _RATE_LIMIT_COOLDOWN_CEILING
        ):
            return None
        last = account.attempted_at
        if last is None and since_last_read:
            # After a restart, the file says when this account was last read.
            last = account.last_read()
        if last is not None and timedelta(0) <= now - last < interval:
            return None
        account.asked = {ref.source_id: ref.grant for ref in group.refs}
        account.task = asyncio.create_task(self._read(group, account), name=f"model-hub-balance-{group.key}")
        return account.task

    async def _read(self, group: _Group, account: _Account) -> None:
        try:
            async with self._slots:
                account.attempted_at = self._now()
                await self._read_account(group, account)
        except asyncio.CancelledError:
            raise
        except BalanceError as exc:
            self._fail_host(group, account, exc)
        except Exception as exc:  # noqa: BLE001 - one account's failure is not the page's
            logger.warning("Model Hub balance read failed: %s", type(exc).__name__)
            self._fail_host(group, account, BalanceError("unavailable"))
        if self._accounts.get(group.key) is account:
            await self._persist()

    def _fail_host(self, group: _Group, account: _Account, exc: BalanceError) -> None:
        for ref in group.refs:
            account.failures[ref.source_id] = exc.reason
        self._cool_down(account, exc)

    def _cool_down(self, account: _Account, exc: BalanceError) -> None:
        if exc.reason == "rate_limited":
            account.cooldown_until = _cooldown(self._now(), exc.retry_after_seconds)

    async def _site(self, group: _Group) -> Optional[str]:
        if group.target.site is not None:
            return group.target.site
        known = self._sites.get(group.key)
        if known is not None and known[0] is not None:
            return known[0]
        site = await self._recognize(group.target.root)
        self._sites[group.key] = (site, self._now())
        return site

    async def _read_account(self, group: _Group, account: _Account) -> None:
        site = await self._site(group)
        if site is None:
            return
        fresh: dict[str, _Reading] = {}
        failures: dict[str, BalanceFailure] = {}
        host_wide: Optional[BalanceError] = None
        refs = group.refs
        may_ask_twice = True
        rest = timedelta(0)
        if site == "new-api":
            # The keys asked longest ago first, or refused ones would keep the others from their turn.
            tried_at = {**{sid: reading.fetched_at for sid, reading in account.readings.items()}, **account.tried}
            never = datetime.min.replace(tzinfo=timezone.utc)
            refs = tuple(sorted(refs, key=lambda ref: tried_at.get(ref.source_id, never)))
            failures = {ref.source_id: "rate_limited" for ref in refs[_NEW_API_ROUND:]}
            refs = refs[:_NEW_API_ROUND]
            may_ask_twice = len(refs) < _NEW_API_ROUND
            rest = max(_NEW_API_REST, _NEW_API_REST_PER_READ * (len(refs) + may_ask_twice))
            self._rests[group.key] = self._now() + rest
            # Written before the first request, because a restart can end the round at any point.
            await self._persist()
        # One key after another: a relay sums each key's log to answer.
        for ref in refs:
            if host_wide is not None:
                failures[ref.source_id] = host_wide.reason
                continue
            account.tried[ref.source_id] = self._now()
            try:
                fresh[ref.source_id] = await self._figures(ref, site, group.target.root)
            except BalanceError as exc:
                failures[ref.source_id] = exc.reason
                host_wide = exc if exc.host_wide else None
        if group.target.kind == "relay" and not fresh and set(failures.values()) <= {"unsupported", "malformed"}:
            # The host no longer answers like the relay it was: ask what it is next time.
            self._sites.pop(group.key, None)
        amounts, host_wide = await self._same_wallets(
            group, account, site, fresh, host_wide, rereads=len(refs) if site != "new-api" else int(may_ask_twice),
        )
        if rest:
            # Counted again from the last read, so that a slow round and the next one never share twenty minutes.
            self._rests[group.key] = self._now() + rest
        account.readings.update(fresh)
        self._served.difference_update(fresh)
        for source_id, reason in failures.items():
            reading = account.readings.get(source_id)
            if group.target.kind == "direct" and reason == "unsupported" and reading and reading.figures["basis"] == "plan":
                # The plan has ended. Its last shares would read as full once their reset passes, for good.
                del account.readings[source_id]
        account.failures = failures
        account.cooldown_until = None
        if host_wide is not None:
            self._cool_down(account, host_wide)
        account.balances = self._merged(account, amounts, failures)

    async def _figures(self, ref: BalanceSourceRef, site: str, root: str) -> _Reading:
        figures = dict(await self._fetch(ref, site, root))
        return _Reading(ref.grant, figures, self._now())

    async def _same_wallets(
        self, group: _Group, account: _Account, site: str, fresh: dict[str, _Reading], host_wide: Optional[BalanceError],
        *, rereads: int,
    ) -> tuple[list[tuple[dict[str, Any], datetime, list[str]]], Optional[BalanceError]]:
        """Put the keys that reported one wallet's balance together.

        A relay names no account, so equal balances are the only sign. A busy
        wallet falls between two reads, so when the first key and the others
        differ, the first is read once more: whatever lies between its two
        answers was the same balance on its way. A host that stopped answering is
        asked nothing more; keys that shared a wallet before then still do.
        """

        order = {ref.source_id: ref for ref in group.refs}
        waiting = [
            (source_id, row)
            for source_id in order if source_id in fresh
            for row in fresh[source_id].figures["balances"]
        ]
        if group.target.kind == "direct":
            return [(row, fresh[source_id].fetched_at, [source_id]) for source_id, row in waiting], host_wide
        merged: list[tuple[dict[str, Any], datetime, list[str]]] = []
        while waiting:
            lead_id, lead = waiting[0]
            low = high = lead["amount"]
            before: set[str] = set()
            again: Optional[_Reading] = None
            if any(row["amount"] != low for _sid, row in waiting[1:]):
                if host_wide is None and rereads > 0:
                    rereads -= 1
                    try:
                        again = await self._figures(order[lead_id], site, group.target.root)
                    except BalanceError as exc:
                        host_wide = exc if exc.host_wide else None
                if again is None or not again.figures["balances"]:
                    again = None
                    before = {sid for item in account.balances if lead_id in item.source_ids for sid in item.source_ids}
                else:
                    fresh[lead_id] = again
                    lead = again.figures["balances"][0]
                    low, high = min(low, lead["amount"]), max(high, lead["amount"])
            same = [(sid, row) for sid, row in waiting[1:] if low <= row["amount"] <= high or sid in before]
            ids = [lead_id, *(sid for sid, _row in same)]
            # The newest answer: the first key's second one, or else the last key's.
            newest, row = (lead_id, lead) if again is not None or not same else same[-1]
            merged.append((row, fresh[newest].fetched_at, ids))
            waiting = [item for item in waiting[1:] if item[0] not in ids]
        return merged, host_wide

    def _merged(
        self,
        account: _Account,
        amounts: Sequence[tuple[dict[str, Any], datetime, list[str]]],
        failures: Mapping[str, BalanceFailure],
    ) -> list[_Balance]:
        """The new balances with the samples of the ones they continue, and the ones not read this time."""

        old = list(account.balances)
        balances: list[_Balance] = []
        for row, fetched_at, ids in amounts:
            previous = next(
                (item for item in old if item.currency == row["currency"] and set(item.source_ids) & set(ids)), None,
            )
            samples: list[Sample] = []
            if previous is not None:
                old.remove(previous)
                samples = previous.samples
                # A key that failed now stays with the wallet it last reported.
                ids = [*ids, *(sid for sid in previous.source_ids if sid in failures)]
            samples = [item for item in samples if fetched_at - _PACE_WINDOW <= item[0] <= fetched_at]
            if not samples or fetched_at - samples[-1][0] >= _SAMPLE_SPACING:
                samples = [*samples, (fetched_at, row["amount"])]
            balances.append(_Balance(
                row["currency"], row["amount"], row["topped_up"], row["granted"], fetched_at, ids, samples,
            ))
        for item in old:
            item.source_ids = [sid for sid in item.source_ids if sid in failures]
        return [*balances, *(item for item in old if item.source_ids)]

    # -- the answer -----------------------------------------------------------

    def _report(self, groups: Sequence[_Group], unsupported: Sequence[str]) -> dict[str, Any]:
        refused = list(unsupported)
        accounts, pending = [], []
        for group in groups:
            account = self._accounts.get(group.key)
            if account is None:
                continue
            if account.task is not None and not account.task.done():
                pending.append(group.key)
            if self._known_not_relay(group.key):
                # Recognised by this very read.
                refused.extend(ref.source_id for ref in group.refs)
                continue
            if group.target.kind == "relay" and group.key not in self._sites and not account.readings:
                # Not reached yet, so not known to be a relay at all.
                continue
            if group.target.kind == "direct" and not account.readings and set(account.failures.values()) == {"unsupported"}:
                # The vendor tells some keys, and not this one.
                refused.extend(ref.source_id for ref in group.refs)
                continue
            if account.readings or account.failures:
                accounts.append(self._account_payload(group, account))
        payload: dict[str, Any] = {
            "refresh_interval_seconds": int(BALANCE_REFRESH_INTERVAL.total_seconds()),
            "accounts": accounts,
            "unsupported": refused,
        }
        if pending:
            payload["pending"] = pending
        return payload

    def _account_payload(self, group: _Group, account: _Account) -> dict[str, Any]:
        sources = [self._source_payload(ref, account) for ref in group.refs]
        states = {source["state"] for source in sources}
        state = "ok" if "ok" in states else "stale" if "stale" in states else "error"
        last = account.last_read()
        return {
            "id": group.key,
            "kind": group.target.kind,
            "host": group.target.host,
            "display_name": group.refs[0].display_name if group.target.kind == "direct" else None,
            "state": state,
            "error_key": None if state == "ok" else sources[0]["error_key"],
            "fetched_at": _iso(last) if last is not None else None,
            "balances": [self._balance_payload(balance, account) for balance in account.balances],
            "sources": sources,
        }

    @staticmethod
    def _balance_payload(balance: _Balance, account: _Account) -> dict[str, Any]:
        samples = list(balance.samples)
        if not samples or balance.fetched_at > samples[-1][0]:
            samples.append((balance.fetched_at, balance.amount))
        daily_fall, days_left = balance_pace(samples)
        return {
            "currency": balance.currency,
            "amount": balance.amount,
            "topped_up": balance.topped_up,
            "granted": balance.granted,
            "daily_fall": daily_fall,
            "days_left": days_left,
            "pace_days": round((samples[-1][0] - samples[0][0]) / timedelta(days=1), 1) if daily_fall is not None else None,
            "state": "stale" if all(sid in account.failures for sid in balance.source_ids) else "ok",
            "fetched_at": _iso(balance.fetched_at),
            "source_ids": balance.source_ids,
        }

    @staticmethod
    def _source_payload(ref: BalanceSourceRef, account: _Account) -> dict[str, Any]:
        reading = account.readings.get(ref.source_id)
        failure = account.failures.get(ref.source_id)
        if reading is None and failure is None:
            failure = "unavailable"
        figures = reading.figures if reading is not None else {}
        return {
            "source_id": ref.source_id,
            "display_name": ref.display_name,
            "vendor": ref.vendor,
            "state": "ok" if failure is None else "stale" if reading is not None else "error",
            "error_key": f"models.balance.error.{failure}" if failure is not None else None,
            "fetched_at": _iso(reading.fetched_at) if reading is not None else None,
            "basis": figures.get("basis"),
            "limits": figures.get("limits", []),
            "expires_at": figures.get("expires_at"),
            "expiry_known": figures.get("expiry_known", False),
            "currency": figures.get("currency"),
            "today_spend": figures.get("today_spend"),
            "month_spend": figures.get("month_spend"),
        }

    # -- the file -------------------------------------------------------------

    async def _persist(self) -> None:
        if self._cache_path is None:
            return
        self._version += 1
        await asyncio.to_thread(self._write, self._version, self._document())

    def _document(self) -> dict[str, Any]:
        return {
            "version": _CACHE_VERSION,
            "relays": list(RELAY_SITES),
            "rests": {key: _iso(until) for key, until in self._rests.items() if until > self._now()},
            "sites": {key: [site, _iso(at)] for key, (site, at) in self._sites.items()},
            "accounts": {
                key: {
                    "readings": {
                        source_id: {
                            "grant": list(reading.grant),
                            "figures": reading.figures,
                            "fetched_at": _iso(reading.fetched_at),
                        }
                        for source_id, reading in account.readings.items()
                    },
                    "balances": [
                        {
                            "currency": item.currency,
                            "amount": item.amount,
                            "topped_up": item.topped_up,
                            "granted": item.granted,
                            "fetched_at": _iso(item.fetched_at),
                            "source_ids": item.source_ids,
                            "samples": [[int(at.timestamp()), amount] for at, amount in item.samples],
                        }
                        for item in account.balances
                    ],
                }
                for key, account in self._accounts.items()
                if account.readings
            },
        }

    def _write(self, version: int, document: dict[str, Any]) -> None:
        assert self._cache_path is not None
        with self._io_lock:
            if version <= self._written:
                return
            try:
                write_state_document(self._cache_path, document)
                self._written = version
            except OSError as exc:
                logger.warning("Model Hub balance file write failed: %s", type(exc).__name__)

    def _load(self) -> tuple[dict[str, _Account], dict[str, tuple[Optional[str], datetime]], dict[str, datetime]]:
        """Read the last-good figures; anything unreadable is simply read again."""

        assert self._cache_path is not None
        try:
            raw = _read_cache_bytes(self._cache_path, limit=_MAX_CACHE_BYTES)
            if raw is None:
                return {}, {}, {}
            if len(raw) > _MAX_CACHE_BYTES:
                raise ValueError("too large")
            document = json.loads(raw, parse_constant=_not_json)
            # An escaped lone surrogate decodes but cannot be served as UTF-8 JSON.
            json.dumps(document, ensure_ascii=False).encode("utf-8")
            if type(document["version"]) is not int or document["version"] != _CACHE_VERSION:
                raise ValueError("unknown version")
            accounts = {str(key): self._load_account(item) for key, item in document["accounts"].items()}
            # "No known relay" holds only for the relays known when it was written.
            same = document.get("relays") == list(RELAY_SITES)
            sites = {
                str(key): (site if site in RELAY_SITES else None, _stored_time(at))
                for key, (site, at) in document["sites"].items()
                if same or site in RELAY_SITES
            }
            rests = {str(key): _stored_time(until) for key, until in document.get("rests", {}).items()}
        except (OSError, ValueError, KeyError, TypeError, AttributeError, OverflowError, RecursionError) as exc:
            logger.warning("Model Hub balance file is unreadable; starting over: %s", type(exc).__name__)
            return {}, {}, {}
        return accounts, sites, rests

    @staticmethod
    def _load_account(item: Mapping[str, Any]) -> _Account:
        readings = {}
        for source_id, row in item["readings"].items():
            ref, generation = row["grant"]
            figures = {name: row["figures"][name] for name in _FIGURES}
            for amount in figures["balances"]:
                _stored_number(amount["amount"])
            for limit in figures["limits"]:
                for name in ("limit", "used", "remaining", "used_pct"):
                    if limit[name] is not None:
                        _stored_number(limit[name])
                _moment(limit["resets_at"])
            readings[str(source_id)] = _Reading((ref, generation), figures, _stored_time(row["fetched_at"]))
        balances = [
            _Balance(
                str(row["currency"]), _stored_number(row["amount"]), _number(row["topped_up"]), _number(row["granted"]),
                _stored_time(row["fetched_at"]),
                [str(sid) for sid in row["source_ids"] if sid in readings],
                [
                    (datetime.fromtimestamp(at, tz=timezone.utc), _stored_number(amount))
                    for at, amount in row["samples"]
                ],
            )
            for row in item["balances"]
        ]
        return _Account(readings=readings, balances=[balance for balance in balances if balance.source_ids])


_FIGURES: Final = (
    "basis", "balances", "limits", "expires_at", "expiry_known", "currency", "today_spend", "month_spend",
)


def _stored_number(value: object) -> float:
    number = _number(value)
    if number is None:
        raise ValueError("unreadable number")
    return number


def _stored_time(value: object) -> datetime:
    moment = _moment(value)
    if moment is None:
        raise ValueError("unreadable time")
    return moment
