"""Balances of API-key Sources: where a key may be asked, the parsers, the book, and the adapter call."""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
import pytest_asyncio
from aiohttp import web
from aiohttp.test_utils import TestServer
from jsonschema import Draft7Validator, FormatChecker

from core.handlers.model_hub import service as service_module
from core.handlers.model_hub.adapter import RawOutcomeKind
from core.handlers.model_hub.balance import (
    BALANCE_FORCED_REFRESH_INTERVAL,
    BALANCE_REFRESH_INTERVAL,
    DIRECT_BALANCE_ROOTS,
    BalanceBook,
    BalanceError,
    BalanceSourceRef,
    balance_pace,
    balance_target,
    is_sub2api_refusal,
    parse_deepseek,
    parse_sub2api,
    read_balance,
    recognize_site,
)
from core.handlers.model_hub.service import ModelHubError
from tests.test_model_hub_account_refresh import SOURCE_ID, _capped, _request
from tests.test_model_hub_l3 import _outcome, _source
from tests.test_model_hub_retry_policy import clock_service
from vibe.model_hub_runtime import adapter as runtime_adapter_module
from vibe.model_hub_runtime.adapter import CLIProxyEngineAdapter
from vibe.model_hub_runtime.api_key_vendors import official_api_key_hosts
from vibe.model_hub_runtime.state import EngineStateStore

SCHEMA = json.loads(Path("docs/plans/model-hub-contracts/balance-summary.schema.json").read_text(encoding="utf-8"))
NOW = datetime(2026, 12, 24, 12, 0, tzinfo=timezone.utc)
RELAY = "https://relay.example.com"

# Shaped after sub2api v0.2.32 `GET /v1/usage`; every value is made up.
USAGE = {
    "usage": {"today": {"requests": 3, "cost": 9.0, "actual_cost": 1.25}, "total": {"actual_cost": 90.0}},
    "daily_usage": [{"date": "2026-12-23", "cost": 7.0, "actual_cost": 2.5}, {"date": "2026-12-24", "actual_cost": 1.25}],
}
WALLET = {"mode": "unrestricted", "isValid": True, "planName": "钱包余额", "remaining": 128.4, "unit": "USD",
          "balance": 128.4, **USAGE}
CAPPED = {
    "mode": "quota_limited", "isValid": True, "status": "active", "remaining": 30.0, "unit": "USD",
    "quota": {"limit": 100, "used": 70, "remaining": 30, "unit": "USD"},
    "rate_limits": [
        {"window": "5h", "limit": 10, "used": 10.5, "remaining": 0, "window_start": "2026-12-24T09:00:00.123456789+08:00",
         "reset_at": "2026-12-24T22:00:00.123456789+08:00"},
        {"window": "7d", "limit": 50, "used": 0, "remaining": 50, "window_start": None},
    ],
    "expires_at": "2027-03-01T00:00:00Z", "days_until_expiry": 66, **USAGE,
}
PLAN = {
    "mode": "unrestricted", "isValid": True, "planName": "team", "unit": "USD", "remaining": 4.0,
    "subscription": {
        "daily_usage_usd": 6, "weekly_usage_usd": 20, "monthly_usage_usd": 55.5,
        "daily_limit_usd": 10, "weekly_limit_usd": 40, "monthly_limit_usd": None,
        "weekly_window_start": "2026-12-20T00:00:00Z", "expires_at": "2027-01-20T00:00:00Z",
    }, **USAGE,
}


def _ref(source_id: str, base_url: str = RELAY, *, generation: str | None = None, name: str | None = None):
    return BalanceSourceRef(source_id, "openai", name or source_id, f"cred_{source_id}", generation, base_url)


class _Host:
    """One wallet per key group; answers like the adapter and counts what it was asked."""

    def __init__(self, *, site: str | None = "sub2api"):
        self.now = NOW
        self.site = site
        self.wallets: dict[str, float] = {}
        self.answers: dict[str, object] = {}
        self.asked: list[str] = []
        self.recognized: list[str] = []
        self.after_read = lambda: None

    async def recognize(self, root):
        self.recognized.append(root)
        if isinstance(self.site, Exception):
            raise self.site
        return self.site

    async def fetch(self, ref, site, root):
        self.asked.append(ref.source_id)
        answer = self.answers.get(ref.source_id)
        if isinstance(answer, Exception):
            raise answer
        body = answer if answer is not None else {**WALLET, "balance": self.wallets[ref.source_id]}
        reading = (parse_sub2api if site == "sub2api" else parse_deepseek)(json.dumps(body), now=self.now)
        self.after_read()
        return reading

    def book(self, path: Path | None = None) -> BalanceBook:
        return BalanceBook(
            recognize=self.recognize, fetch=self.fetch, now=lambda: self.now,
            official_hosts=official_api_key_hosts, cache_path=path,
        )


def _checked(summary: dict) -> dict:
    Draft7Validator(SCHEMA, format_checker=FormatChecker()).validate(summary)
    return summary


@pytest.mark.parametrize(("base_url", "expected"), [
    ("https://relay.example.com", ("relay", RELAY, None)),
    ("https://Relay.Example.com:443/v1/", ("relay", RELAY, None)),
    ("https://relay.example.com/v1beta", ("relay", RELAY, None)),
    # sub2api refuses a spent key under its platform prefix, and answers it at the root.
    ("https://relay.example.com/antigravity", ("relay", RELAY, None)),
    ("https://relay.example.com/antigravity/v1beta", ("relay", RELAY, None)),
    ("https://example.com/relay/v1?tenant=a", ("relay", "https://example.com/relay", None)),
    ("http://192.168.1.4:8080/v1", ("relay", "http://192.168.1.4:8080", None)),
    ("http://[::1]:8080", ("relay", "http://[::1]:8080", None)),
    ("https://api.deepseek.com/v1", ("direct", "https://api.deepseek.com", "deepseek")),
    ("https://api.moonshot.cn/v1", ("direct", "https://api.moonshot.cn", "moonshot-cny")),
    ("https://api.moonshot.ai/v1", ("direct", "https://api.moonshot.ai", "moonshot-usd")),
    ("https://open.bigmodel.cn/api/coding/paas/v4", ("direct", "https://open.bigmodel.cn", "zhipu")),
    ("https://api.z.ai/api/anthropic", ("direct", "https://api.z.ai", "zhipu")),
    ("https://api.minimax.cn/anthropic", ("direct", "https://api.minimax.cn", "minimax")),
    ("https://openrouter.ai/api/v1", ("direct", "https://openrouter.ai", "openrouter")),
    ("https://api.openai.com/v1", None),
    ("https://api.x.ai/v1", None),
    # Another spelling of an official host is still that host, and never a relay.
    ("https://api.openai.com./v1", None),
    ("https://relay.example.com../v1", None),
    # Two libraries read these as two domains (xn--fa-hia.example, fass.example): never asked.
    ("https://fa\u00df.example/v1", None),
    ("https://\uff41\uff50\uff49.openai.com/v1", None),
    ("https://xn--fa-hia.example/v1", ("relay", "https://xn--fa-hia.example", None)),
    ("https://API.deepseek.com.:443", ("direct", "https://api.deepseek.com", "deepseek")),
    # The key is used elsewhere on that host, so it is not taken to the official address.
    ("http://api.deepseek.com/v1", None),
    ("https://api.deepseek.com:8443/v1", None),
    ("https://user:secret@relay.example.com", None),
    ("https://relay.example.com\\@evil.example/v1", None),
    ("https://relay.example.com:0", None),
    ("ftp://relay.example.com", None),
    (None, None),
])
def test_a_key_is_asked_only_at_the_host_it_is_used_with(base_url, expected):
    target = balance_target(base_url, official_api_key_hosts())
    assert (None if target is None else (target.kind, target.root, target.site)) == expected


@pytest.mark.parametrize(("status", "body", "expected"), [
    (401, b'{"code":"API_KEY_REQUIRED","message":"API key is required"}', True),
    (200, b'{"code":"API_KEY_REQUIRED"}', False),
    (401, b'{"error":{"code":"API_KEY_REQUIRED"}}', False),
    (401, b'{"error":{"message":"Authentication Fails"}}', False),
    (404, b"404 page not found", False),
    (401, b"[" * 100_000, False),
])
def test_only_sub2apis_own_refusal_names_a_relay(status, body, expected):
    assert is_sub2api_refusal(status, body) is expected


def test_sub2api_wallet_reports_the_balance_and_what_the_key_really_spent():
    reading = parse_sub2api(json.dumps(WALLET), now=NOW)
    assert reading["basis"] == "balance" and reading["balances"][0]["amount"] == 128.4
    assert (reading["today_spend"], reading["month_spend"]) == (1.25, 3.75)
    # sub2api does not tell a wallet key when it expires; "never" would be a guess.
    assert reading["expiry_known"] is False


def test_sub2api_limited_key_reports_its_limits_and_no_wallet():
    reading = parse_sub2api(json.dumps(CAPPED), now=NOW)
    assert reading["balances"] == [] and reading["basis"] == "key_limit"
    five_hours, week, total = reading["limits"]
    assert five_hours == {"period": "5h", "limit": 10.0, "used": 10.5, "remaining": 0.0, "used_pct": 100.0,
                          "resets_at": "2026-12-24T14:00:00.123456Z"}
    assert week["resets_at"] is None and week["remaining"] == 50.0
    assert (total["period"], total["used_pct"]) == ("total", 70.0)
    assert reading["expires_at"] == "2027-03-01T00:00:00Z"
    unlimited_expiry = parse_sub2api(json.dumps({**CAPPED, "expires_at": None}), now=NOW)
    assert unlimited_expiry["expiry_known"] is True and unlimited_expiry["expires_at"] is None


def test_sub2api_plan_reports_each_period_and_marks_the_unlimited_one():
    day, week, month = parse_sub2api(json.dumps(PLAN), now=NOW)["limits"]
    assert day["remaining"] == 4.0 and day["resets_at"] is None
    assert week["resets_at"] == "2026-12-27T00:00:00Z"
    assert month == {"period": "30d", "limit": None, "used": 55.5, "remaining": None, "used_pct": None, "resets_at": None}
    # The relay clears a finished week at the next request only; until then its figure is last week's.
    assert parse_sub2api(json.dumps(PLAN), now=NOW + timedelta(days=5))["limits"][1]["used"] == 0
    assert parse_sub2api(json.dumps({**PLAN, "subscription": None}), now=NOW)["limits"] == []
    for far in ("9999-12-30T00:00:00Z", "9999-12-24T23:00:00-05:00"):
        plan = {**PLAN["subscription"], "weekly_window_start": far}
        assert parse_sub2api(json.dumps({**PLAN, "subscription": plan}), now=NOW)["limits"][1]["resets_at"] is None


def test_deepseek_reports_each_currency():
    body = {"is_available": True, "balance_infos": [
        {"currency": "CNY", "total_balance": "86.40", "granted_balance": "6.40", "topped_up_balance": "80.00"},
        {"currency": "USD", "total_balance": "-0.10", "granted_balance": "0.00", "topped_up_balance": "-0.10"},
        {"currency": "<b>", "total_balance": "1"},
    ]}
    cny, usd = parse_deepseek(json.dumps(body), now=NOW)["balances"]
    assert cny == {"currency": "CNY", "amount": 86.4, "topped_up": 80.0, "granted": 6.4}
    assert usd["amount"] == -0.1


@pytest.mark.parametrize("body", [
    "", "[]", "null", '{"error":{"message":"x"}}', '{"mode":"unrestricted"}', '{"mode":["x"],"isValid":true}',
    '{"mode":"unrestricted","isValid":true,"balance":"lots"}', '{"mode":"unrestricted","isValid":true,"balance":1e400}',
])
def test_an_unreadable_answer_is_malformed_not_a_figure(body):
    for parse in (parse_sub2api, parse_deepseek):
        with pytest.raises(BalanceError) as caught:
            parse(body, now=NOW)
        assert caught.value.reason == "malformed"


@pytest.mark.parametrize(("points", "expected"), [
    # Falls of 10, 10 and 20 over two days; the top-up of 100 is left out.
    ([(0, 60), (12, 50), (24, 40), (25, 140), (48, 120)], (20.0, 6.0)),
    ([(0, 60), (23, 10)], (None, None)),
    ([(0, 60), (48, 60)], (None, None)),
    ([(0, 10), (48, 110)], (None, None)),
    ([(0, 10), (24, -5)], (15.0, None)),
    ([], (None, None)),
])
def test_pace_adds_up_falls_and_leaves_out_top_ups(points, expected):
    """MH-BALANCE-005"""
    assert balance_pace([(NOW + timedelta(hours=hour), float(amount)) for hour, amount in points]) == expected


@pytest.mark.asyncio
async def test_keys_on_one_wallet_are_one_balance_even_while_it_falls():
    """MH-BALANCE-003"""
    host = _Host()
    host.wallets = {"a": 100.0, "b": 100.0, "c": 100.0, "other": 7.5}

    def spend():
        for key in "abc":
            host.wallets[key] = round(host.wallets[key] - 0.01, 2)

    host.after_read = spend
    summary = _checked(await host.book().summary([_ref(key) for key in host.wallets]))
    [account] = summary["accounts"]
    assert account["host"] == "relay.example.com" and account["display_name"] is None
    assert [(item["amount"], item["source_ids"]) for item in account["balances"]] == [
        (99.96, ["a", "b", "c"]), (7.5, ["other"]),
    ]
    assert host.recognized == [RELAY]


@pytest.mark.asyncio
async def test_a_host_that_stops_answering_between_two_reads_of_a_key_is_left_alone():
    host = _Host()
    host.wallets = {"a": 50.0, "b": 50.0, "c": 50.0}
    book, refs = host.book(), [_ref(key) for key in "abc"]
    await book.summary(refs)
    host.asked.clear()
    host.now += BALANCE_REFRESH_INTERVAL

    def spend():
        for key in host.wallets:
            host.wallets[key] -= 1
        if len(host.asked) == 3:
            host.answers = {"a": BalanceError("rate_limited", host_wide=True, retry_after_seconds=1200)}

    host.after_read = spend
    [account] = (await book.summary(refs, force=True))["accounts"]
    # The fourth request was refused: the three figures stand, and nothing more is asked for 20 minutes.
    assert [(item["amount"], item["source_ids"]) for item in account["balances"]] == [(48.0, ["a", "b", "c"])]
    host.now += timedelta(minutes=19)
    await book.summary(refs, force=True)
    assert host.asked == ["a", "b", "c", "a"]


@pytest.mark.asyncio
async def test_a_failed_read_keeps_the_last_figure_and_its_age():
    """MH-BALANCE-004"""
    host = _Host()
    host.wallets = {"a": 50.0, "b": 50.0}
    book = host.book()
    refs = [_ref("a"), _ref("b")]
    await book.summary(refs)
    host.now += timedelta(hours=3)
    host.answers = {"a": BalanceError("unavailable", host_wide=True)}
    host.asked.clear()
    [account] = _checked(await book.summary(refs, force=True))["accounts"]
    # The host did not answer, so its second key was not tried.
    assert host.asked == ["a"]
    assert account["state"] == "stale" and account["error_key"] == "models.balance.error.unavailable"
    assert account["balances"][0]["amount"] == 50.0 and account["balances"][0]["state"] == "stale"
    assert account["fetched_at"] == "2026-12-24T12:00:00Z"
    # One refused key among several does not age the wallet the other still reads.
    host.now += timedelta(hours=1)
    host.answers = {"a": BalanceError("refused")}
    host.wallets["b"] = 40.0
    [account] = _checked(await book.summary(refs, force=True))["accounts"]
    assert account["state"] == "ok" and [source["state"] for source in account["sources"]] == ["stale", "ok"]
    assert [(item["amount"], sorted(item["source_ids"])) for item in account["balances"]] == [(40.0, ["a", "b"])]


@pytest.mark.asyncio
async def test_a_key_that_answers_too_slowly_does_not_hide_the_wallet_the_others_read():
    """MH-BALANCE-004"""
    host = _Host()
    host.wallets = {"b": 50.0, "c": 50.0}
    host.answers = {"a": BalanceError("unavailable")}
    [account] = _checked(await host.book().summary([_ref(key) for key in "abc"]))["accounts"]
    assert host.asked == ["a", "b", "c"]
    assert (account["state"], account["error_key"]) == ("ok", None)
    assert [(item["amount"], item["state"], item["source_ids"]) for item in account["balances"]] == [(50.0, "ok", ["b", "c"])]
    assert [source["error_key"] for source in account["sources"]] == ["models.balance.error.unavailable", None, None]


@pytest.mark.asyncio
async def test_reads_are_rate_limited_and_a_429_is_waited_out():
    host = _Host()
    host.wallets = {"a": 1.0}
    book, refs = host.book(), [_ref("a")]
    await asyncio.gather(book.summary(refs), book.summary(refs, force=True))
    assert host.asked == ["a"]
    host.now += BALANCE_FORCED_REFRESH_INTERVAL - timedelta(seconds=1)
    await book.summary(refs, force=True)
    assert host.asked == ["a"]
    host.now += timedelta(seconds=1)
    host.answers = {"a": BalanceError("rate_limited", host_wide=True, retry_after_seconds=1200)}
    await book.summary(refs, force=True)
    host.now += timedelta(minutes=19)
    await book.summary(refs, force=True)
    assert host.asked == ["a", "a"]
    host.now += timedelta(minutes=1)
    await book.summary(refs)
    assert host.asked == ["a", "a", "a"]


@pytest.mark.asyncio
async def test_a_host_that_is_no_relay_is_asked_without_a_key_once_and_never_with_one():
    """MH-BALANCE-002"""
    host = _Host(site=None)
    book, refs = host.book(), [_ref("a"), _ref("official", "https://api.openai.com/v1")]
    summary = _checked(await book.summary(refs))
    assert summary["accounts"] == [] and sorted(summary["unsupported"]) == ["a", "official"]
    host.now += timedelta(days=1)
    await book.summary(refs)
    assert host.recognized == [RELAY] and host.asked == []
    host.now += timedelta(days=7)
    await book.summary(refs)
    assert host.recognized == [RELAY, RELAY]


@pytest.mark.asyncio
async def test_a_host_that_cannot_be_reached_is_neither_a_relay_nor_unsupported():
    host = _Host(site=BalanceError("unavailable", host_wide=True))
    summary = _checked(await host.book().summary([_ref("a")]))
    assert summary["accounts"] == summary["unsupported"] == [] and host.asked == []


@pytest.mark.asyncio
async def test_a_week_of_hourly_readings_survives_a_restart_and_tells_the_pace(tmp_path):
    """MH-BALANCE-005"""
    host = _Host()
    host.wallets = {"a": 100.0}
    path, refs = tmp_path / "balances.json", [_ref("a")]
    book = host.book(path)
    for _hour in range(24 * 9):
        await book.sample(refs)
        # A second look within the hour adds no sample and asks nobody.
        await book.sample(refs)
        host.now += timedelta(hours=1)
        host.wallets["a"] = round(host.wallets["a"] - 0.25, 2)
    assert len(host.asked) == 24 * 9
    stored = json.loads(path.read_text(encoding="utf-8"))
    [account] = stored["accounts"].values()
    assert len(account["balances"][0]["samples"]) == 24 * 7 + 1

    host.asked.clear()
    reopened = host.book(path)
    [account] = _checked(await reopened.summary(refs))["accounts"]
    balance = account["balances"][0]
    assert balance["amount"] == 46.0 and balance["daily_fall"] == pytest.approx(6.0)
    assert balance["days_left"] == 7.7
    assert 6.9 <= balance["pace_days"] <= 7
    # The relay is not asked again what it is.
    assert host.recognized == [RELAY]


@pytest.mark.asyncio
async def test_a_replaced_key_keeps_nothing_of_the_old_wallet(tmp_path):
    host = _Host()
    host.wallets = {"a": 100.0}
    path = tmp_path / "balances.json"
    book = host.book(path)
    await book.sample([_ref("a")])
    host.now += timedelta(days=2)
    host.wallets["a"] = 5.0
    [account] = (await book.summary([_ref("a", generation="new")]))["accounts"]
    # Otherwise the change of wallet would read as 95 spent.
    assert account["balances"][0]["amount"] == 5.0 and account["balances"][0]["daily_fall"] is None
    assert (await book.summary([]))["accounts"] == []
    assert json.loads(path.read_text(encoding="utf-8"))["accounts"] == {}
    assert "relay.example.com" not in path.read_text(encoding="utf-8")


@pytest.mark.asyncio
async def test_a_key_that_is_new_on_a_relay_is_read_at_once():
    host = _Host()
    host.wallets = {"a": 9.0, "b": 9.0}
    host.answers = {"b": BalanceError("refused")}
    book = host.book()
    await book.summary([_ref("a"), _ref("b")])
    host.answers = {}
    [account] = (await book.summary([_ref("a"), _ref("b", generation="new")]))["accounts"]
    assert [source["state"] for source in account["sources"]] == ["ok", "ok"]
    assert [item["source_ids"] for item in account["balances"]] == [["a", "b"]]


@pytest.mark.asyncio
async def test_a_round_still_out_for_a_replaced_key_files_nothing():
    host = _Host()
    host.wallets = {"a": 9.0}
    book, release, fetch = host.book(), asyncio.Event(), host.fetch

    async def slow(ref, site, root):
        reading = await fetch(ref, site, root)
        if ref.credential_generation is None:
            await release.wait()
        return reading

    book._fetch = slow
    old = asyncio.create_task(book.summary([_ref("a")]))
    while not host.asked:
        await asyncio.sleep(0)
    host.wallets["a"] = 1.0
    [account] = (await book.summary([_ref("a", generation="new")]))["accounts"]
    release.set()
    await old
    assert account["balances"][0]["amount"] == 1.0
    assert book.exhausted_sources() == {}
    [account] = (await book.summary([_ref("a", generation="new")]))["accounts"]
    assert account["balances"][0]["amount"] == 1.0 and account["state"] == "ok"


@pytest.mark.asyncio
async def test_a_clock_set_back_ends_no_reading_for_good():
    host = _Host()
    host.answers = {"a": BalanceError("rate_limited", host_wide=True)}
    book, refs = host.book(), [_ref("a")]
    await book.summary(refs)
    host.now -= timedelta(days=30)
    host.answers = {"a": WALLET}
    [account] = (await book.summary(refs))["accounts"]
    assert account["state"] == "ok"

    plain = _Host(site=None)
    book = plain.book()
    await book.summary(refs)
    plain.now -= timedelta(days=30)
    await book.summary(refs)
    assert len(plain.recognized) == 2


@pytest.mark.parametrize("content", [
    '{"version":true,"accounts":{},"sites":{}}',
    *(json.dumps({"version": 1, "sites": {}, "accounts": {"x": {"balances": [], "readings": {"a": {
        "grant": ["cred_a", None], "fetched_at": "2026-12-24T11:59:00Z",
        "figures": {"basis": "balance", "balances": balances, "limits": limits, "expires_at": None, "expiry_known": False,
                    "currency": "USD", "today_spend": None, "month_spend": None},
    }}}}}) for balances, limits in ((None, []), ([{"amount": float("nan")}], []), ([], "bad"), ([], [{"used": "\ud800"}]),
                                   ([], [{"limit": None, "used": 1, "remaining": "bad", "used_pct": None, "resets_at": None}]))),
    "", "{}", '{"version":2,"accounts":{},"sites":{}}', '{"version":1,"accounts":{"x":{"readings":{"a":1}}},"sites":{}}',
    "[" * 200_000,
])
@pytest.mark.asyncio
async def test_an_unreadable_file_is_started_over(tmp_path, content):
    host = _Host()
    host.wallets = {"a": 3.0}
    path = tmp_path / "balances.json"
    path.write_text(content, encoding="utf-8")
    [account] = (await host.book(path).summary([_ref("a")]))["accounts"]
    assert account["balances"][0]["amount"] == 3.0


@pytest.mark.asyncio
async def test_exhausted_sources_come_only_from_a_successful_reading():
    host = _Host()
    host.answers = {
        "spent": {**WALLET, "balance": 0}, "owing": {**WALLET, "balance": -2.5}, "fine": WALLET,
        "limited": CAPPED, "dead": BalanceError("refused"),
    }
    book, refs = host.book(), [_ref(key) for key in host.answers]
    assert book.exhausted_sources() == {}
    await book.summary(refs)
    assert book.exhausted_sources() == {"spent": None, "owing": None, "limited": "2026-12-24T14:00:00.123456Z"}
    # A request that went through outranks the reading before it.
    book.served("owing")
    host.now += timedelta(hours=3)
    assert book.exhausted_sources() == {"spent": None}
    host.answers = {key: BalanceError("unavailable", host_wide=True) for key in host.answers}
    await book.summary(refs, force=True)
    assert book.exhausted_sources() == {"spent": None}
    host.answers = {**dict.fromkeys(host.answers, WALLET), "owing": {**WALLET, "balance": -3}}
    host.now += BALANCE_REFRESH_INTERVAL
    await book.summary(refs, force=True)
    assert book.exhausted_sources() == {"owing": None}


# ── The adapter: the only place that holds the key ──────────────────────────

KEY = "sk-a-made-up-key-0001"


@pytest.fixture
def store(tmp_path):
    return EngineStateStore(tmp_path / "engine")


@pytest.fixture
def adapter(store):
    return CLIProxyEngineAdapter(supervisor=SimpleNamespace(state_store=store))


@pytest_asyncio.fixture
async def host():
    """A local relay whose answers a test sets; it records each request's path and Authorization."""

    seen: list[tuple[str, str | None]] = []
    state = SimpleNamespace(status=200, body=json.dumps(WALLET), headers={}, seen=seen, delay=0)

    async def handler(request):
        seen.append((request.path_qs, request.headers.get("Authorization")))
        await asyncio.sleep(state.delay)
        if "Authorization" not in request.headers:
            return web.json_response({"code": "API_KEY_REQUIRED", "message": "API key is required"}, status=401)
        return web.Response(status=state.status, text=state.body, headers=state.headers)

    app = web.Application()
    app.router.add_get("/{path:.*}", handler)
    server = TestServer(app)
    await server.start_server()
    state.root = str(server.make_url("")).rstrip("/")
    yield state
    await server.close()


@pytest.mark.asyncio
async def test_the_key_goes_only_to_its_own_host(adapter, store, host):
    """MH-BALANCE-001"""
    assert await adapter.recognize_relay(host.root) == "sub2api"
    assert host.seen == [("/v1/usage", None)]
    ref = store.store_api_key(KEY, vendor="openai", protocol="openai_responses", base_url=f"{host.root}/v1")
    reading = await adapter.api_key_balance(ref, "sub2api", host.root)
    assert reading["balances"][0]["amount"] == 128.4
    assert host.seen[1:] == [("/v1/usage", f"Bearer {KEY}")]
    assert KEY not in json.dumps(reading)

    # A credential stored for one address is never sent to another, whoever asks.
    elsewhere = store.store_api_key(KEY, vendor="openai", protocol="openai_responses", base_url="https://api.openai.com/v1")
    other_relay = store.store_api_key(KEY, vendor="openai", protocol="openai_responses", base_url=RELAY)
    for bad, site in ((elsewhere, "sub2api"), (other_relay, "sub2api"), (ref, "deepseek"), ("cred_" + "0" * 32, "sub2api")):
        with pytest.raises(BalanceError) as caught:
            await adapter.api_key_balance(bad, site, host.root)
        assert caught.value.reason == "unavailable"
    assert len(host.seen) == 2


@pytest.mark.asyncio
async def test_deepseek_is_asked_at_its_balance_address(adapter, store, monkeypatch):
    asked = []

    async def get(url, key):
        asked.append((url, key))
        return 200, {}, b'{"balance_infos":[{"currency":"CNY","total_balance":"86.40"}]}'

    monkeypatch.setattr(runtime_adapter_module, "_balance_get", get)
    ref = store.store_api_key(KEY, vendor="deepseek", protocol="openai_chat", base_url=None)
    reading = await adapter.api_key_balance(ref, "deepseek", "https://api.deepseek.com")
    assert reading["balances"] == [{"currency": "CNY", "amount": 86.4, "topped_up": None, "granted": None}]
    assert asked == [("https://api.deepseek.com/user/balance", f"Bearer {KEY}")]


@pytest.mark.parametrize(("status", "body", "headers", "reason", "host_wide"), [
    (401, f'{{"code":"INVALID_API_KEY","message":"{KEY}"}}', {}, "refused", False),
    (403, KEY, {}, "refused", False),
    (404, KEY, {}, "unsupported", False),
    (302, "", {"Location": "/elsewhere"}, "unsupported", False),
    (429, KEY, {"Retry-After": "90"}, "rate_limited", True),
    (503, KEY, {}, "unavailable", True),
    (200, KEY, {}, "malformed", False),
    (200, "x" * (256 * 1024 + 1), {}, "malformed", False),
])
@pytest.mark.asyncio
async def test_a_failure_names_a_reason_and_nothing_of_the_key_or_the_answer(
    adapter, store, host, caplog, status, body, headers, reason, host_wide,
):
    """MH-BALANCE-001"""
    caplog.set_level(logging.DEBUG)
    host.status, host.body, host.headers = status, body, headers
    ref = store.store_api_key(KEY, vendor="openai", protocol="openai_responses", base_url=host.root)
    with pytest.raises(BalanceError) as caught:
        await adapter.api_key_balance(ref, "sub2api", host.root)
    assert (caught.value.reason, caught.value.host_wide) == (reason, host_wide)
    assert caught.value.retry_after_seconds == (90 if status == 429 else None)
    # A redirect is not followed: the key would travel with it.
    assert len(host.seen) == 1
    assert KEY not in str(caught.value) + repr(caught.value.__cause__) + caplog.text


@pytest.mark.asyncio
async def test_an_unreachable_host_is_unavailable(adapter, store, unused_tcp_port):
    root = f"http://127.0.0.1:{unused_tcp_port}"
    with pytest.raises(BalanceError) as caught:
        await adapter.recognize_relay(root)
    assert (caught.value.reason, caught.value.host_wide) == ("unavailable", True)
    assert str(unused_tcp_port) not in str(caught.value)


@pytest.mark.asyncio
async def test_a_slow_answer_is_waited_for_and_then_blamed_on_the_key_alone(adapter, store, host, monkeypatch):
    """MH-BALANCE-004"""
    ref = store.store_api_key(KEY, vendor="openai", protocol="openai_responses", base_url=host.root)
    host.delay = 0.3
    # Longer than a host gets to say what it is: summing a much-used key takes its time.
    monkeypatch.setattr(runtime_adapter_module, "BALANCE_PROBE_TIMEOUT_SECONDS", 0.1)
    assert (await adapter.api_key_balance(ref, "sub2api", host.root))["balances"][0]["amount"] == 128.4
    monkeypatch.setattr(runtime_adapter_module, "BALANCE_FETCH_TIMEOUT_SECONDS", 0.1)
    with pytest.raises(BalanceError) as caught:
        await adapter.api_key_balance(ref, "sub2api", host.root)
    assert (caught.value.reason, caught.value.host_wide) == ("unavailable", False)
    # Without a key the short wait holds.
    monkeypatch.setattr(runtime_adapter_module, "BALANCE_FETCH_TIMEOUT_SECONDS", 60)
    with pytest.raises(BalanceError):
        await adapter.recognize_relay(host.root)


# ── Other relays and vendors ────────────────────────────────────────────────

# Shaped after each host's source or documentation; every value is made up.
NEW_API = {"quota_per_unit": 500_000, "display_in_currency": True, "quota_display_type": "USD"}
ONE_API = {"quota_per_unit": 500_000, "display_in_currency": True}
TOKEN = {"object": "token_usage", "total_granted": 5_000_000, "total_used": 1_000_000, "total_available": 4_000_000,
         "unlimited_quota": False, "expires_at": 0}
MOONSHOT = {"code": 0, "data": {"available_balance": 49.5, "voucher_balance": 46.5, "cash_balance": 3.0}, "status": True}
ZHIPU = {"code": 200, "success": True, "data": {"limits": [
    {"type": "TIME_LIMIT", "unit": 5, "number": 1, "percentage": 4},
    {"type": "CREDIT_LIMIT", "unit": 3, "percentage": 99},
    {"type": "TOKENS_LIMIT", "unit": 6, "percentage": 70, "nextResetTime": 1798459200000},
    {"type": "TOKENS_LIMIT", "unit": 3, "percentage": 20},
]}}
MINIMAX = {"base_resp": {"status_code": 0}, "model_remains": [{
    "model_name": "general", "current_interval_used_percent": "8%", "current_interval_total_percent": "100%",
    "current_interval_status": 1, "end_time": 1798113600000, "current_weekly_used_percent": "75%",
    "current_weekly_total_percent": "150%", "current_weekly_status": 1, "weekly_end_time": 1798459200000,
}]}
OPENROUTER = {"data": {"limit": 100, "limit_remaining": 74.5, "limit_reset": "monthly", "usage": 325.5, "usage_daily": 1.5,
                       "usage_monthly": 25.5, "expires_at": "2027-12-31T23:59:59Z"}}


async def _read(site, answers):
    """A reading from the bodies a host gives, and what it was asked with."""

    asked = []

    async def ask(path, form):
        asked.append((path, form))
        answer = answers.get(path, BalanceError("unsupported"))
        if isinstance(answer, Exception):
            raise answer
        return answer if isinstance(answer, bytes) else json.dumps(answer).encode()

    return await read_balance(site, ask, now=NOW), asked


def _limits(reading):
    return [(row["period"], row["limit"], row["used"], row["remaining"], row["used_pct"]) for row in reading["limits"]]


def _new_api(token, status=NEW_API):
    return {"/api/status": {"success": True, "data": status}, "/api/usage/token/": {"code": True, "data": token}}


def _one_api(hard_limit, total_usage, status=ONE_API, **bill):
    return {
        "/api/status": {"success": True, "data": status},
        # A relay without the newer address answers it with its web page.
        "/api/usage/token/": b"<!doctype html>",
        "/v1/dashboard/billing/subscription": {"object": "billing_subscription", "hard_limit_usd": hard_limit, "access_until": 0, **bill},
        "/v1/dashboard/billing/usage": {"object": "list", "total_usage": total_usage},
    }


@pytest.mark.parametrize(("usage", "status", "expected"), [
    ((401, b'{"code":"API_KEY_REQUIRED"}'), None, "sub2api"),
    ((404, b""), (200, json.dumps({"data": NEW_API}).encode()), "new-api"),
    ((200, b"<!doctype html>"), (200, json.dumps({"data": ONE_API}).encode()), "new-api"),
    ((404, b""), (200, b'{"data":{"quota_per_unit":0}}'), None),
    ((404, b""), (200, b'{"status":"ok"}'), None),
    ((404, b""), (200, b"[]"), None),
    ((404, b""), (404, json.dumps({"data": NEW_API}).encode()), None),
])
@pytest.mark.asyncio
async def test_a_relay_is_known_by_what_it_says_without_a_key(usage, status, expected):
    answers = {"/v1/usage": usage, "/api/status": status}

    async def probe(path):
        return answers[path]

    assert await recognize_site(probe) == expected


@pytest.mark.asyncio
async def test_new_api_reports_the_keys_quota_and_its_wallet_only_when_told():
    """MH-BALANCE-010"""
    reading, asked = await _read("new-api", _new_api(TOKEN))
    assert asked == [("/api/status", None), ("/api/usage/token/", "Bearer {key}")]
    assert (reading["basis"], reading["balances"], reading["expiry_known"]) == ("key_limit", [], True)
    assert _limits(reading) == [("total", 10.0, 2.0, 8.0, 20.0)]

    wallet, _asked = await _read("new-api", _new_api({**TOKEN, "user_quota": {"total_available": 64_200_000}, "expires_at": 1798459200}))
    assert (wallet["basis"], wallet["balances"][0]["amount"]) == ("balance", 128.4)
    assert _limits(wallet) == [("total", 10.0, 2.0, 8.0, 20.0)] and wallet["expires_at"].startswith("2026-12-28")

    unlimited, _asked = await _read("new-api", _new_api({**TOKEN, "unlimited_quota": True, "total_available": -5}))
    assert _limits(unlimited) == [("total", None, 2.0, None, None)]
    # A key that was given nothing is empty, not unlimited.
    empty, _asked = await _read("new-api", _new_api({**TOKEN, "total_available": 0, "total_used": 0}))
    assert _limits(empty) == [("total", 0.0, 0.0, 0.0, 100.0)]


@pytest.mark.parametrize(("answers", "currency", "limits"), [
    (_one_api(10, 200), "USD", [("total", 10.0, 2.0, 8.0, 20.0)]),
    (_one_api(100_000_000, 200), "USD", [("total", None, 2.0, None, None)]),
    (_one_api(5_000_000, 100_000_000, {**ONE_API, "display_in_currency": False}), "USD", [("total", 10.0, 2.0, 8.0, 20.0)]),
    (_one_api(73, 1460, {**NEW_API, "quota_display_type": "CNY"}), "CNY", [("total", 73.0, 14.6, 58.4, 20.0)]),
])
@pytest.mark.asyncio
async def test_one_api_reports_a_cap_in_the_currency_it_shows(answers, currency, limits):
    """MH-BALANCE-010"""
    reading, _asked = await _read("new-api", answers)
    assert (reading["basis"], reading["currency"], reading["expiry_known"]) == ("key_limit", currency, False)
    assert _limits(reading) == limits


@pytest.mark.asyncio
async def test_one_api_is_not_asked_further_when_the_relay_refuses_or_fails():
    for reason in ("refused", "rate_limited", "unavailable"):
        with pytest.raises(BalanceError) as caught:
            await _read("new-api", {**_one_api(10, 200), "/api/usage/token/": BalanceError(reason)})
        assert caught.value.reason == reason
    # The error of one-api comes with HTTP 200, and more used than given is no key's cap.
    for bill in ({"hard_limit_usd": None}, {"hard_limit_usd": 1}):
        with pytest.raises(BalanceError) as caught:
            await _read("new-api", _one_api(0, 200, **bill))
        assert caught.value.reason == "malformed"


@pytest.mark.parametrize(("site", "currency"), [("moonshot-cny", "CNY"), ("moonshot-usd", "USD")])
@pytest.mark.asyncio
async def test_moonshot_is_in_the_currency_of_its_host(site, currency):
    reading, asked = await _read(site, {"/v1/users/me/balance": MOONSHOT})
    assert asked == [("/v1/users/me/balance", "Bearer {key}")]
    assert reading["balances"] == [{"currency": currency, "amount": 49.5, "topped_up": 3.0, "granted": 46.5}]


@pytest.mark.asyncio
async def test_a_plan_tells_shares_of_its_windows_and_no_amounts():
    """MH-BALANCE-011"""
    zhipu, asked = await _read("zhipu", {"/api/monitor/usage/quota/limit": ZHIPU})
    assert asked == [("/api/monitor/usage/quota/limit", "{key}")]
    assert _limits(zhipu) == [("7d", None, None, None, 70.0), ("5h", None, None, None, 20.0)]
    assert [row["resets_at"] is None for row in zhipu["limits"]] == [False, True]

    minimax, _asked = await _read("minimax", {"/backend/account/token_plan/remains_percent": MINIMAX})
    assert _limits(minimax) == [("5h", None, None, None, 8.0), ("7d", None, None, None, 50.0)]
    no_week = {**MINIMAX, "model_remains": [{**MINIMAX["model_remains"][0], "current_weekly_status": 3}]}
    minimax, _asked = await _read("minimax", {"/backend/account/token_plan/remains_percent": no_week})
    assert [row["period"] for row in minimax["limits"]] == ["5h"]


@pytest.mark.parametrize(("site", "path", "answer"), [
    ("zhipu", "/api/monitor/usage/quota/limit", {"code": 1001, "msg": "no", "success": False}),
    ("zhipu", "/api/monitor/usage/quota/limit", {"code": 200, "data": {}}),
    ("zhipu", "/api/monitor/usage/quota/limit", BalanceError("refused")),
    ("minimax", "/backend/account/token_plan/remains_percent", {"base_resp": {"status_code": 1016}}),
    ("minimax", "/backend/account/token_plan/remains_percent", BalanceError("refused")),
])
@pytest.mark.asyncio
async def test_a_key_without_a_plan_is_told_nothing_not_called_bad(site, path, answer):
    """MH-BALANCE-011"""
    with pytest.raises(BalanceError) as caught:
        await _read(site, {path: answer})
    assert caught.value.reason == "unsupported"


@pytest.mark.parametrize(("over", "expected"), [
    ({}, [("30d", 100.0, 25.5, 74.5, 25.5)]),
    ({"limit_reset": None, "limit_remaining": 0}, [("total", 100.0, 100.0, 0.0, 100.0)]),
    ({"limit": None, "limit_remaining": None, "limit_reset": None}, [("total", None, 325.5, None, None)]),
    ({"limit": 0, "limit_remaining": 0, "limit_reset": None}, [("total", 0.0, 0.0, 0.0, 100.0)]),
    # A window we do not know is left out rather than misnamed.
    ({"limit_reset": "yearly"}, []),
])
@pytest.mark.asyncio
async def test_openrouter_reports_the_keys_own_cap(over, expected):
    reading, _asked = await _read("openrouter", {"/api/v1/key": {"data": {**OPENROUTER["data"], **over}}})
    assert _limits(reading) == expected
    assert (reading["basis"], reading["today_spend"], reading["month_spend"]) == ("key_limit", 1.5, None)
    assert reading["expires_at"].startswith("2027-12-31")


@pytest.mark.parametrize("site", sorted({"new-api", *(site for site, _root in DIRECT_BALANCE_ROOTS.values())}))
@pytest.mark.parametrize("body", [b"[]", b"{}", b'{"data":[]}', b'{"data":{"limits":[1],"limit":"x"},"model_remains":[1]}', b"\xff"])
@pytest.mark.asyncio
async def test_no_reader_makes_a_figure_of_an_unreadable_answer(site, body):
    class Any(dict):
        def get(self, _path, _default=None):
            return body

    with pytest.raises(BalanceError) as caught:
        await _read(site, Any())
    assert caught.value.reason in {"malformed", "unsupported"}


@pytest.mark.asyncio
async def test_a_plan_without_amounts_is_kept_reported_and_known_as_spent(tmp_path):
    """MH-BALANCE-011"""
    host = _Host()
    ref = _ref("src_a", "https://open.bigmodel.cn/api/paas/v4")
    used = 40

    async def fetch(_ref_, site, _root):
        if used is None:
            raise BalanceError("unsupported")
        return (await _read(site, {"/api/monitor/usage/quota/limit": {"data": {"limits": [
            {"type": "TOKENS_LIMIT", "unit": 3, "percentage": used, "nextResetTime": 1798459200000}]}}}))[0]

    host.fetch = fetch
    book = host.book(tmp_path / "balances.json")
    assert _checked(await book.summary([ref]))["accounts"][0]["sources"][0]["limits"][0]["used_pct"] == 40.0
    assert book.exhausted_sources() == {}
    again = host.book(tmp_path / "balances.json")
    used = 100
    host.now += BALANCE_REFRESH_INTERVAL
    account = _checked(await again.summary([ref]))["accounts"][0]
    assert (account["state"], account["balances"]) == ("ok", [])
    assert list(again.exhausted_sources()) == ["src_a"]
    # A plan that ended leaves nothing behind that would read as full after its reset.
    used = None
    host.now += BALANCE_REFRESH_INTERVAL
    summary = _checked(await again.summary([ref]))
    assert (summary["accounts"], summary["unsupported"], again.exhausted_sources()) == ([], ["src_a"], {})
    # Another key of the same vendor without a plan is told nothing: listed, not shown as a fault.
    summary = _checked(await host.book().summary([ref]))
    assert (summary["accounts"], summary["unsupported"]) == ([], ["src_a"])


@pytest.mark.asyncio
async def test_new_api_is_read_no_oftener_than_its_sign_in_limit_allows():
    """MH-BALANCE-010"""
    host = _Host(site="new-api")
    reads = 0

    async def fetch(_ref_, site, _root):
        nonlocal reads
        reads += 1
        return (await _read(site, _new_api({**TOKEN, "user_quota": {"total_available": 500_000}})))[0]

    host.fetch = fetch
    refs, book = [_ref(f"src_{index}") for index in range(3)], host.book()
    await book.summary(refs, force=True)
    assert reads == 3
    host.now += timedelta(minutes=9)
    await book.summary(refs, force=True)
    assert reads == 3
    host.now += timedelta(minutes=1)
    await book.summary(refs)
    assert reads == 6


@pytest.mark.asyncio
async def test_nothing_shortens_the_rest_of_a_relay_that_counts_reads_with_sign_ins(tmp_path):
    """MH-BALANCE-010: a new key, a removed account, an unreadable round, a forced read or a restart would block the user's own sign-in."""

    path, host, reads = tmp_path / "balances.json", _Host(site="new-api"), []
    fails = False

    async def fetch(ref, site, _root):
        reads.append(ref.source_id)
        # A slow relay: the rest counts from the end of the round.
        host.now += timedelta(seconds=30)
        if fails:
            raise BalanceError("malformed")
        # Every key another wallet, so each asks for a second look.
        wallet = {"total_available": 500_000 * (1 + int(ref.source_id[4:]))}
        return (await _read(site, _new_api({**TOKEN, "user_quota": wallet})))[0]

    host.fetch = fetch
    refs = [_ref(f"src_{index}") for index in range(12)]
    book = host.book(path)
    summary = _checked(await book.summary(refs, force=True))
    assert len(reads) == 10
    # The two that did not get their turn say so, and come first next time.
    assert [row["error_key"] for row in summary["accounts"][0]["sources"][-2:]] == ["models.balance.error.rate_limited"] * 2

    host.now += timedelta(minutes=20)
    await book.summary(refs)
    assert len(reads) == 20 and set(reads[10:12]) == {"src_10", "src_11"}

    host.now += timedelta(minutes=19)
    for changed in (refs[:3], [*refs[:3], _ref("src_20", generation="g2")], [], refs):
        await book.summary(changed, force=True)
        await host.book(path).summary(changed, force=True)
    assert len(reads) == 20

    host.now += timedelta(minutes=1)
    fails = True
    await host.book(path).summary(refs, force=True)
    assert len(reads) == 30
    host.now += timedelta(minutes=5)
    await host.book(path).summary(refs, force=True)
    assert len(reads) == 30


@pytest.mark.asyncio
async def test_refused_keys_do_not_keep_the_others_from_their_turn():
    """MH-BALANCE-010"""
    host, reads = _Host(site="new-api"), []

    async def fetch(ref, site, _root):
        reads.append(ref.source_id)
        if ref.source_id != "src_10":
            raise BalanceError("refused")
        return (await _read(site, _new_api(TOKEN)))[0]

    host.fetch = fetch
    refs, book = [_ref(f"src_{index}") for index in range(11)], host.book()
    await book.summary(refs)
    assert "src_10" not in reads
    host.now += timedelta(minutes=20)
    summary = _checked(await book.summary(refs))
    assert reads[10] == "src_10" and summary["accounts"][0]["sources"][10]["state"] == "ok"


@pytest.mark.asyncio
async def test_a_restart_in_the_middle_of_a_round_keeps_the_rest(tmp_path):
    """MH-BALANCE-010"""
    path, host, reads = tmp_path / "balances.json", _Host(site="new-api"), []
    asked = asyncio.Event()

    async def fetch(ref, _site, _root):
        reads.append(ref.source_id)
        asked.set()
        await asyncio.Event().wait()

    host.fetch = fetch
    book = host.book(path)
    reading = asyncio.create_task(book.summary([_ref("src_0")]))
    await asked.wait()
    await book.close()
    await reading
    await host.book(path).summary([_ref("src_0")], force=True)
    assert reads == ["src_0"]


@pytest.mark.parametrize(("token", "unit"), [
    # Divided by a tiny unit these are infinite, which no JSON answer can carry.
    ({"total_available": -1e100, "total_used": 1e100}, 1e-300),
    ({"unlimited_quota": True, "user_quota": {"total_available": 1e300}}, 1e-300),
    # Too large to be read is not "unlimited", and a negative use is not "nothing left".
    ({"total_available": 1e15, "total_used": 0}, 1),
    ({"total_available": 500_000, "total_used": -1_000_000}, 500_000),
])
@pytest.mark.asyncio
async def test_a_relays_odd_numbers_are_malformed_never_a_figure(token, unit):
    """MH-BALANCE-010"""
    # Unreadable here, the relay is asked the older way, which this one does not know.
    with pytest.raises(BalanceError) as caught:
        await _read("new-api", _new_api({**TOKEN, **token}, {**NEW_API, "quota_per_unit": unit}))
    assert caught.value.reason == "unsupported"


@pytest.mark.parametrize(("hard_limit", "total_usage", "unit", "raw"), [
    (0, -200, 500_000, False), (-5, -800, 500_000, False), (5e11, 0, 0.1, True),
])
@pytest.mark.asyncio
async def test_a_finite_cap_never_reads_as_unlimited(hard_limit, total_usage, unit, raw):
    """MH-BALANCE-010"""
    status = {**ONE_API, "quota_per_unit": unit, "display_in_currency": not raw}
    with pytest.raises(BalanceError) as caught:
        await _read("new-api", _one_api(hard_limit, total_usage, status))
    assert caught.value.reason == "malformed"


@pytest.mark.asyncio
async def test_an_odd_share_is_clamped_and_an_odd_expiry_is_unknown():
    pool = {**MINIMAX["model_remains"][0], "current_interval_used_percent": "100000%", "current_interval_total_percent": "0.000001%"}
    reading, _asked = await _read("minimax", {"/backend/account/token_plan/remains_percent": {**MINIMAX, "model_remains": [pool]}})
    assert reading["limits"][0]["used_pct"] == 100.0
    reading, _asked = await _read("new-api", _new_api({**TOKEN, "expires_at": False}))
    assert reading["expiry_known"] is False


@pytest.mark.asyncio
async def test_a_host_that_was_no_relay_is_asked_again_once_we_know_more_relays(tmp_path):
    path = tmp_path / "balances.json"
    host = _Host(site=None)
    await host.book(path).summary([_ref("src_a")])
    await host.book(path).summary([_ref("src_a")])
    assert len(host.recognized) == 1
    document = json.loads(path.read_text(encoding="utf-8"))
    document["relays"] = ["sub2api"]
    path.write_text(json.dumps(document), encoding="utf-8")
    await host.book(path).summary([_ref("src_a")])
    assert len(host.recognized) == 2


@pytest.mark.asyncio
async def test_the_adapter_names_the_key_as_each_vendor_wants_it(adapter, store, monkeypatch):
    """MH-BALANCE-001"""
    asked = []

    async def get(url, authorization):
        asked.append((url, authorization))
        return 200, {}, json.dumps(ZHIPU if "bigmodel" in url else MOONSHOT).encode()

    monkeypatch.setattr(runtime_adapter_module, "_balance_get", get)
    zhipu = store.store_api_key(KEY, vendor="zhipuai", protocol="openai_chat", base_url="https://open.bigmodel.cn/api/paas/v4")
    await adapter.api_key_balance(zhipu, "zhipu", "https://open.bigmodel.cn")
    kimi = store.store_api_key(KEY, vendor="kimi", protocol="openai_chat", base_url=None)
    await adapter.api_key_balance(kimi, "moonshot-cny", "https://api.moonshot.cn")
    assert asked == [
        ("https://open.bigmodel.cn/api/monitor/usage/quota/limit", KEY),
        ("https://api.moonshot.cn/v1/users/me/balance", f"Bearer {KEY}"),
    ]


# ── The service: a report, and an hourly clock ──────────────────────────────


async def _stop(service) -> None:
    async def stopped():
        return None

    service.adapter.stop = stopped
    await service.stop()


@pytest.mark.asyncio
async def test_a_balance_read_lifts_no_pause_and_a_served_request_clears_an_empty_wallet(tmp_path):
    """MH-BALANCE-006: A forced quota read resumes a paused Source; a forced balance read must not, however full the wallet."""

    source = replace(_source(SOURCE_ID, "Relay key", vendor="openai", protocol="openai_responses"), base_url=RELAY)
    service, _clock = clock_service(tmp_path, sources=[source], outcomes=[
        _capped(),
        replace(_outcome(RawOutcomeKind.SUCCESS, source_id=SOURCE_ID, stream_started=True), recovery_verified=True),
    ])
    amount = 500.0

    async def recognize_relay(root):
        return "sub2api"

    async def api_key_balance(credential_ref, site, root):
        return parse_sub2api(json.dumps({**WALLET, "balance": amount}), now=service.now())

    service.adapter.recognize_relay = recognize_relay
    service.adapter.api_key_balance = api_key_balance
    with pytest.raises(ModelHubError):
        await _request(service)
    paused = service.store.load().sources[0].state_for("shared-model")
    assert paused.status == "cooldown"

    summary = _checked(await service.balance_summary(force=True))
    assert summary["accounts"][0]["balances"][0]["amount"] == 500.0
    assert service.store.load().sources[0].state_for("shared-model") == paused
    assert (await service.quota_summary())["sources"] == []

    amount = 0.0
    service.balance._accounts.clear()
    await service.balance_summary()
    assert service.exhausted_balance_sources() == {SOURCE_ID: None}
    service.recovery.clear_source(SOURCE_ID)
    config = service.store.load()
    service.store.save(replace(config, sources=[replace(config.sources[0], model_states={})]))
    assert (await _request(service)).outcome.kind is RawOutcomeKind.SUCCESS
    assert service.exhausted_balance_sources() == {}
    await _stop(service)


@pytest.mark.asyncio
async def test_balances_are_sampled_by_the_clock_only_while_model_hub_is_on(tmp_path, monkeypatch):
    service, _clock = clock_service(tmp_path, sources=[_source(SOURCE_ID, "Key", vendor="openai")], outcomes=[])
    sampled = asyncio.Event()
    refs = []

    async def sample(sources):
        refs.append([source.source_id for source in sources])
        sampled.set()
        raise OSError("disk full")

    monkeypatch.setattr(service.balance, "sample", sample)
    monkeypatch.setattr(service_module, "_BALANCE_TICK", timedelta(milliseconds=1))
    config = service.store.load()
    service.store.save(replace(config, enabled=False))
    service.start_balance_readings()
    await asyncio.sleep(0.05)
    assert refs == []
    service.store.save(replace(service.store.load(), enabled=True))
    # One failed reading does not end the clock.
    for _tick in range(2):
        sampled.clear()
        await asyncio.wait_for(sampled.wait(), 5)
    assert refs[0] == [SOURCE_ID]
    await _stop(service)
    assert service._balance_task is None
