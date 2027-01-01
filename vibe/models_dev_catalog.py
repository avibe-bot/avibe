"""Bounded, cached metadata lookup for the public models.dev catalog."""

from __future__ import annotations

import json
import logging
import os
import re
import stat
import threading
import time
import urllib.error
import urllib.request
from bisect import bisect_left
from collections.abc import Collection, Iterator, Mapping
from pathlib import Path
from types import MappingProxyType
from typing import Any, Callable, Iterable

from config import paths
from config.atomic_io import write_atomic
from config.v2_config import (
    normalize_storable_backend_model_text,
)
from core.handlers.model_hub.catalog_admission import admissible_backend_model
from core.read_attribution import count_logical, track_read_op
from core.handlers.model_hub.identifiers import normalized_model_id


logger = logging.getLogger(__name__)

MODELS_DEV_URL_ENV = "AVIBE_MODELS_DEV_URL"
DEFAULT_MODELS_DEV_URL = "https://models.dev/api.json"
MODELS_DEV_TIMEOUT_SECONDS = 8.0
MODELS_DEV_CACHE_TTL_SECONDS = 3 * 60 * 60
MODELS_DEV_SEARCH_REFRESH_AFTER_SECONDS = 5 * 60
MODELS_DEV_MAX_BYTES = 16 * 1024 * 1024
MODELS_DEV_MAX_MATCHES = 8
_CACHE_LOCK = threading.Lock()
_COPY_ARRIVED: Callable[[], None] | None = None


def _vendor_map_path() -> Path:
    return Path(__file__).with_name("data") / "model_vendors.json"


def load_model_vendor_map() -> dict[str, Any]:
    payload = json.loads(_vendor_map_path().read_text(encoding="utf-8"))
    if (
        not isinstance(payload, dict)
        or payload.get("schema_version") != 1
        or not isinstance(payload.get("families"), list)
        or not isinstance(payload.get("aggregators"), list)
    ):
        raise ValueError("model vendor map is invalid")
    return payload


def _first_party_vendor(
    model_id: str,
    vendor_map: dict[str, Any],
) -> str | None:
    matches = [
        item
        for item in vendor_map["families"]
        if isinstance(item, dict)
        and isinstance(item.get("prefix"), str)
        and isinstance(item.get("vendor_id"), str)
        and model_id.lower().startswith(item["prefix"])
    ]
    if not matches:
        return None
    return max(matches, key=lambda item: len(item["prefix"]))["vendor_id"]


def model_vendor(model_id: str) -> str | None:
    """The first-party vendor of the model family ``model_id`` names, past any provider or Source prefix."""

    return _first_party_vendor(str(model_id or "").rsplit("/", 1)[-1], load_model_vendor_map())


def native_protocol_for_model_id(
    model_id: str,
    *,
    vendor_map: dict[str, Any] | None = None,
) -> str:
    """Derive the OpenCode-facing protocol from the model family authority."""

    family_id = model_id.rsplit("/", 1)[-1]
    resolved_map = vendor_map if vendor_map is not None else load_model_vendor_map()
    return (
        "anthropic"
        if _first_party_vendor(family_id, resolved_map) == "anthropic"
        else "openai_responses"
    )


def _vendor_rank(
    vendor_id: str,
    *,
    first_party_vendor: str | None,
    aggregators: list[str],
) -> tuple[int, int, str]:
    if vendor_id == first_party_vendor:
        return (0, 0, vendor_id)
    if vendor_id in aggregators:
        return (1, aggregators.index(vendor_id), vendor_id)
    return (2, 0, vendor_id)


def _cache_path():
    return paths.get_state_dir() / "models_dev_catalog.json"


def _models_dev_url() -> str:
    return (
        os.environ.get(MODELS_DEV_URL_ENV)
        or DEFAULT_MODELS_DEV_URL
    ).strip()


# Keep the identities cheap to scan and decode nested metadata only for a
# selected model or provider. In particular, don't retain one tree of dicts
# and lists per deployment, or filter out relays needed by exact lookups.
_MODEL_FIELDS = (
    "id", "name", "limit", "modalities", "tool_call", "reasoning", "reasoning_options",
    "release_date", "cost", "experimental",
)


def _compact_model(model: Any) -> tuple[str | None, str | None, str] | None:
    if not isinstance(model, dict):
        return None
    fields = {key: model[key] for key in _MODEL_FIELDS if key in model}
    return (
        model.get("id") if isinstance(model.get("id"), str) else None,
        model.get("name") if isinstance(model.get("name"), str) else None,
        json.dumps(fields, separators=(",", ":")),
    )


class _CatalogView(Mapping[str, Any]):
    """Read-only publication. Keyed readers own just the providers they request."""

    def __init__(self, catalog: Mapping[str, Any]) -> None:
        providers = {}
        for key, provider in catalog.items():
            if not isinstance(provider, dict):
                providers[key] = None
                continue
            pid = provider.get("id") if isinstance(provider.get("id"), str) else key
            name = provider.get("name") if isinstance(provider.get("name"), str) else pid
            models = provider.get("models")
            rows = tuple((k, _compact_model(m)) for k, m in models.items()) if isinstance(models, dict) else None
            providers[key] = pid, name, rows
        self._providers = MappingProxyType(providers)

    def __iter__(self) -> Iterator[str]:
        return iter(self._providers)

    def __len__(self) -> int:
        return len(self._providers)

    def __getitem__(self, key: str) -> Any:
        provider = self._providers[key]
        if provider is None:
            return None
        pid, name, rows = provider
        models = {k: json.loads(m[2]) if m else None for k, m in rows} if rows is not None else None
        return {"id": pid, "name": name, "models": models}

    def deployments(self):
        for provider in self._providers.values():
            if provider is None:
                continue
            pid, name, rows = provider
            for key, model in rows or ():
                if model is not None:
                    mid, display, fields = model
                    mid = key if mid is None else mid
                    yield pid, name, mid, mid if display is None else display, fields


_snapshot: tuple[tuple, int, Mapping[str, Any]] | None = None


def _identity(path: Path, info: os.stat_result) -> tuple | None:
    if os.name == "nt" or not stat.S_ISREG(info.st_mode) or not info.st_ino:
        return None
    if time.time_ns() - max(info.st_mtime_ns, info.st_ctime_ns) < 2_000_000_000:
        return None
    return path, info.st_dev, info.st_ino, info.st_mtime_ns, info.st_size


@track_read_op("model_catalog_read")
def _read_cache(*, projected: bool = False) -> dict[str, Any]:
    global _snapshot
    try:
        path = _cache_path().resolve()
        info = path.stat()
        key = _identity(path, info)
        cached = _snapshot
        if projected and key and cached and cached[:2] == (key, info.st_ctime_ns):
            count_logical("model_catalog_read", cache_hits=1)
            return dict(cached[2])
        count_logical("model_catalog_read", cache_misses=1)
        for _ in range(2):
            with path.open("rb") as handle:
                before = os.fstat(handle.fileno())
                raw = handle.read()
                count_logical("model_catalog_read", read_bytes=len(raw))
            current = path.stat()
            # On Windows a path and an open handle do not agree about st_ctime: see desktop_bound_observation._file_stamp.
            if (not os.path.samestat(before, current) or before.st_size != current.st_size
                    or before.st_mtime_ns != current.st_mtime_ns
                    or (os.name != "nt" and before.st_ctime_ns != current.st_ctime_ns)):
                continue  # Atomic replacement during the read; retry once.
            payload = json.loads(raw.decode("utf-8"))
            if not isinstance(payload, dict):
                return {}
            if not projected:
                # Full public reads and conditional refresh (including a 304 rewrite)
                # must preserve every field and must never mutate a shared copy.
                return payload
            catalog = payload.get("catalog")
            view = {
                "url": payload.get("url") if isinstance(payload.get("url"), str) else None,
                "fetched_at": payload.get("fetched_at") if isinstance(payload.get("fetched_at"), (int, float)) else None,
                "catalog": _CatalogView(catalog) if isinstance(catalog, dict) else None,
            }
            if key and key == _identity(path, current) and info.st_ctime_ns == current.st_ctime_ns:
                _snapshot = (key, current.st_ctime_ns, MappingProxyType(view))
            return dict(view)
    except (OSError, UnicodeError, json.JSONDecodeError, RuntimeError):
        return {}
    return {}


def _write_cache(payload: dict[str, Any]) -> None:
    write_atomic(
        _cache_path(),
        json.dumps(
            payload,
            ensure_ascii=True,
            separators=(",", ":"),
        ).encode(),
    )


def _catalog_from_cache(payload: dict[str, Any]) -> dict[str, Any] | None:
    catalog = payload.get("catalog")
    return catalog if isinstance(catalog, dict) else None


def _fetch_catalog(previous: dict[str, Any]) -> dict[str, Any]:
    url = _models_dev_url()
    headers = {
        "User-Agent": "avibe/models-dev-catalog",
        "Cache-Control": "no-cache",
    }
    if previous.get("url") == url:
        if isinstance(previous.get("etag"), str):
            headers["If-None-Match"] = previous["etag"]
        if isinstance(previous.get("last_modified"), str):
            headers["If-Modified-Since"] = previous["last_modified"]
    request = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(  # noqa: S310 - fixed public endpoint or explicit operator override
            request,
            timeout=MODELS_DEV_TIMEOUT_SECONDS,
        ) as response:
            raw = response.read(MODELS_DEV_MAX_BYTES + 1)
            if len(raw) > MODELS_DEV_MAX_BYTES:
                raise ValueError("models.dev catalog exceeded the safety limit")
            catalog = json.loads(raw.decode("utf-8"))
            if not isinstance(catalog, dict):
                raise ValueError("models.dev catalog must be an object")
            payload = {
                "fetched_at": time.time(),
                "url": url,
                "catalog": catalog,
            }
            for header, key in (
                ("ETag", "etag"),
                ("Last-Modified", "last_modified"),
            ):
                value = response.headers.get(header)
                if isinstance(value, str) and value:
                    payload[key] = value
            _write_cache(payload)
            arrived = _COPY_ARRIVED
            if arrived is not None:
                try:
                    arrived()
                except Exception:  # noqa: BLE001 - the copy is saved and every reader sees it
                    logger.warning("models.dev copy arrival signal failed", exc_info=True)
            return catalog
    except urllib.error.HTTPError as exc:
        if exc.code == 304:
            catalog = _catalog_from_cache(previous)
            if catalog is not None:
                previous["fetched_at"] = time.time()
                _write_cache(previous)
                return catalog
        raise


def set_models_dev_copy_arrived(callback: Callable[[], None] | None) -> None:
    """Set the controller-owned signal that a new copy landed in this process.

    A row written while no copy was cached lacks the metadata one gives it, and
    its owner fills it once a copy arrives. Every fetch that saves a copy, in
    the foreground or the background, calls the signal on its own thread, the
    foreground one still holding ``_CACHE_LOCK``, so the signal only hands off.
    """

    global _COPY_ARRIVED
    _COPY_ARRIVED = callback


def load_models_dev_catalog() -> dict[str, Any]:
    with _CACHE_LOCK:
        cached = _read_cache()
        catalog = (
            _catalog_from_cache(cached)
            if cached.get("url") == _models_dev_url()
            else None
        )
        fetched_at = cached.get("fetched_at")
        cache_age = (
            time.time() - float(fetched_at)
            if isinstance(fetched_at, (int, float))
            else None
        )
        fresh = (
            cache_age is not None
            and 0 <= cache_age < MODELS_DEV_CACHE_TTL_SECONDS
        )
        if catalog is not None and fresh:
            return catalog
        try:
            return _fetch_catalog(cached)
        except (OSError, UnicodeError, json.JSONDecodeError, ValueError):
            if catalog is not None:
                return catalog
            raise RuntimeError("models.dev catalog is unavailable") from None


# One background fetch at a time. The claim and the answer to "will one land"
# are read under one lock, so two readers cannot both start a fetch and no
# reader can miss one that finished in between.
_REFRESH_LOCK = threading.Lock()
_refresh_in_flight = False
_last_refresh_failed = False
_last_refresh_started_at: float | None = None


def _refresh_in_background(*, retry_after_seconds: float = 0.0) -> bool:
    """Start a background fetch unless one is running; whether a fetch is expected to land.

    A fetch retried after a failed one is not expected to: the reader says "no
    price" rather than "fetching" for as long as the network keeps failing.
    """

    global _refresh_in_flight, _last_refresh_started_at

    def refresh() -> None:
        global _refresh_in_flight, _last_refresh_failed
        failed = True
        try:
            # Only the read is locked: request-path readers must not wait on the
            # network, and the write is atomic on its own.
            with _CACHE_LOCK:
                cached = _read_cache()
            _fetch_catalog(cached)
            failed = False
        except Exception:  # noqa: BLE001 - a background refresh has no one to report to
            logger.debug("models.dev background refresh failed", exc_info=True)
        finally:
            with _REFRESH_LOCK:
                _refresh_in_flight = False
                _last_refresh_failed = failed

    with _REFRESH_LOCK:
        expected = not _last_refresh_failed
        if _refresh_in_flight:
            return expected
        now = time.monotonic()
        if (
            retry_after_seconds > 0
            and _last_refresh_started_at is not None
            and now - _last_refresh_started_at < retry_after_seconds
        ):
            return expected
        _refresh_in_flight = True
        _last_refresh_started_at = now
    try:
        threading.Thread(target=refresh, name="models-dev-refresh", daemon=True).start()
    except RuntimeError:  # no thread to be had: release the claim, or no fetch ever runs again
        with _REFRESH_LOCK:
            _refresh_in_flight = False
        return False
    return expected


def load_models_dev_catalog_with_date(*, projected: bool = False) -> tuple[Mapping[str, Any], float | None, bool]:
    """The catalog, when it was fetched, and whether a first copy is on its way.

    A stale cached price table is still the best one there is and the reader shows
    its date. With no cached copy at all it starts that fetch and returns an empty
    catalog, so the first read reports nothing as priced rather than holding a page
    on the network; the third value says a fetch is running that should land, so
    the reader can read again soon.
    """

    # Atomic replacement gives readers a complete snapshot. The foreground
    # loader can hold _CACHE_LOCK across a network fetch; never join that wait.
    cached = _read_cache(projected=projected)
    catalog = cached.get("catalog") if cached.get("url") == _models_dev_url() else None
    fetched_at = cached.get("fetched_at")
    fetched = float(fetched_at) if isinstance(fetched_at, (int, float)) and not isinstance(fetched_at, bool) else None
    if isinstance(catalog, Mapping):
        age = time.time() - fetched if fetched is not None else None
        if age is None or not 0 <= age < MODELS_DEV_CACHE_TTL_SECONDS:
            _refresh_in_background()
        return catalog, fetched, False
    return {}, None, _refresh_in_background()


def cached_models_dev_stamp() -> tuple[str, int, int] | None:
    """The cached copy's path, modification time and size, or None without one: a reader's cheap check for a new copy."""

    path = _cache_path()
    try:
        stat = path.stat()
    except OSError:
        return None
    return str(path), stat.st_mtime_ns, stat.st_size


def cached_models_dev_catalog(*, projected: bool = False) -> Mapping[str, Any]:
    """The cached copy as it stands, stale or not, and never a fetch.

    For readers that must not start or wait on network I/O, such as an engine
    sync. The foreground loader holds ``_CACHE_LOCK`` across its fetch, and the
    copy is replaced atomically, so this read takes no lock. The readers above
    keep the copy fresh.
    """

    cached = _read_cache(projected=projected)
    catalog = cached.get("catalog") if cached.get("url") == _models_dev_url() else None
    return catalog if isinstance(catalog, Mapping) else {}


def _search_tokens(query: str) -> tuple[str, ...]:
    lowered = query.strip().lower()
    tokens = [lowered]
    if "/" in lowered:
        tokens.append(lowered.rsplit("/", 1)[-1])
    for prefix in ("claude-avibe-", "anthropic-avibe-", "avibe-"):
        if lowered.startswith(prefix):
            tokens.append(lowered[len(prefix) :])
    return tuple(dict.fromkeys(token for token in tokens if token))


def _fold(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", value.lower())


def _match_score(
    tokens: tuple[str, ...],
    provider_id: str,
    model_id: str,
    name: str,
) -> int | None:
    identity = f"{provider_id}/{model_id}".lower()
    model_lower = model_id.lower()
    name_lower = name.lower()
    for token in tokens:
        if token == identity:
            return 0
        if token == model_lower:
            return 1
        if _fold(token) == _fold(model_lower):
            return 2
        if token == name_lower:
            return 3
    if any(token in identity or token in name_lower for token in tokens):
        return 4
    return None


def _reasoning_efforts(model: dict[str, Any]) -> list[str] | None:
    options = model.get("reasoning_options")
    if not isinstance(options, list):
        return []
    for option in options:
        if not isinstance(option, dict) or option.get("type") != "effort":
            continue
        values = option.get("values")
        if isinstance(values, list):
            normalized: list[str] = []
            for value in values:
                if not isinstance(value, str):
                    continue
                effort = normalize_storable_backend_model_text(
                    value,
                    field_name="reasoning_efforts",
                )
                if effort is None:
                    continue
                if effort not in normalized:
                    normalized.append(effort)
            return normalized
    return []


def _modalities(model: dict[str, Any], direction: str) -> list[str]:
    modalities = model.get("modalities")
    values = modalities.get(direction) if isinstance(modalities, dict) else None
    if not isinstance(values, list):
        return []
    allowed = (
        {"text", "image", "audio", "video", "pdf"}
        if direction == "input"
        else {"text", "image", "audio", "video"}
    )
    return list(
        dict.fromkeys(
            value
            for value in values
            if isinstance(value, str) and value in allowed
        )
    )


def _deployments(catalog: Mapping[str, Any]):
    if isinstance(catalog, _CatalogView):
        yield from catalog.deployments()
        return
    for provider_key, provider in catalog.items():
        if not isinstance(provider_key, str) or not isinstance(provider, dict):
            continue
        provider_id = (
            provider.get("id")
            if isinstance(provider.get("id"), str)
            else provider_key
        )
        provider_name = (
            provider.get("name")
            if isinstance(provider.get("name"), str)
            else provider_id
        )
        raw_models = provider.get("models")
        if not isinstance(raw_models, dict):
            continue
        for model_key, model in raw_models.items():
            if not isinstance(model_key, str) or not isinstance(model, dict):
                continue
            model_id = (
                model.get("id")
                if isinstance(model.get("id"), str)
                else model_key
            )
            display_name = (
                model.get("name")
                if isinstance(model.get("name"), str)
                else model_id
            )
            yield provider_id, provider_name, model_id, display_name, model


def _catalog_rows(
    catalog: Mapping[str, Any],
    vendor_map: dict[str, Any],
    admit: Any,
) -> dict[str, list[tuple[Any, str, dict[str, Any]]]]:
    """Every admissible catalog copy, grouped by admitted model id.

    ``admit(provider_id, model_id, display_name)`` returns a sort key for a copy
    worth keeping, or ``None`` to skip it before any normalization work.
    """

    candidates: dict[str, list[tuple[Any, str, dict[str, Any]]]] = {}
    for provider_id, provider_name, model_id, display_name, model in _deployments(catalog):
        display_name = normalize_storable_backend_model_text(
            display_name,
            field_name="display_name",
        )
        if display_name is None:
            continue
        score = admit(provider_id, model_id, display_name)
        if score is None:
            continue
        if isinstance(model, str):
            model = json.loads(model)
        reasoning_efforts = _reasoning_efforts(model)
        if reasoning_efforts is None:
            continue
        limit = model.get("limit")
        limit = limit if isinstance(limit, dict) else {}
        row = {
            "provider_id": provider_id,
            "provider_name": provider_name,
            "model_id": model_id,
            "models_dev_id": f"{provider_id}/{model_id}",
            "display_name": display_name,
            "context_window": (
                limit.get("context")
                if isinstance(limit.get("context"), int)
                and not isinstance(limit.get("context"), bool)
                and limit["context"] > 0
                else None
            ),
            "max_output_tokens": (
                limit.get("output")
                if isinstance(limit.get("output"), int)
                and not isinstance(limit.get("output"), bool)
                and limit["output"] > 0
                else None
            ),
            "input_modalities": _modalities(model, "input"),
            "output_modalities": _modalities(model, "output"),
            "supports_tools": (
                model.get("tool_call")
                if isinstance(model.get("tool_call"), bool)
                else None
            ),
            "supports_reasoning": (
                model.get("reasoning")
                if isinstance(model.get("reasoning"), bool)
                else None
            ),
            "reasoning_efforts": reasoning_efforts,
            "native_protocol": native_protocol_for_model_id(
                model_id,
                vendor_map=vendor_map,
            ),
        }
        admitted = admissible_backend_model(
            None,
            row["model_id"],
            {
                "origin": "models_dev",
                "models_dev_id": row["models_dev_id"],
                "display_name": row["display_name"],
                "context_window": row["context_window"],
                "max_output_tokens": row["max_output_tokens"],
                "input_modalities": row["input_modalities"],
                "output_modalities": row["output_modalities"],
                "supports_tools": row["supports_tools"],
                "supports_reasoning": row["supports_reasoning"],
                "reasoning_efforts": row["reasoning_efforts"],
                "native_protocol": row["native_protocol"],
            },
        )
        if admitted is None:
            continue
        row.update(
            {
                "model_id": admitted.id,
                "models_dev_id": admitted.models_dev_id,
                "display_name": admitted.display_name,
                "context_window": admitted.context_window,
                "max_output_tokens": admitted.max_output_tokens,
                "input_modalities": admitted.input_modalities,
                "output_modalities": admitted.output_modalities,
                "supports_tools": admitted.supports_tools,
                "supports_reasoning": admitted.supports_reasoning,
                "reasoning_efforts": admitted.reasoning_efforts,
                "native_protocol": admitted.native_protocol,
            }
        )
        candidates.setdefault(admitted.id, []).append((score, provider_id, row))
    return candidates


def _preferred_copy(
    model_id: str,
    copies: list[tuple[Any, str, dict[str, Any]]],
    vendor_map: dict[str, Any],
    listed_by: Collection[str] = (),
) -> dict[str, Any]:
    first_party_vendor = _first_party_vendor(model_id, vendor_map)
    makers = {provider for _, provider, _ in copies if provider in listed_by} - set(vendor_map["aggregators"])
    if first_party_vendor is None and len(makers) == 1:
        [first_party_vendor] = makers
    _score, _vendor_id, row = min(
        copies,
        key=lambda item: _vendor_rank(
            item[1],
            first_party_vendor=first_party_vendor,
            aggregators=vendor_map["aggregators"],
        ),
    )
    return {**row, "first_party": row["provider_id"] == first_party_vendor}


def _catalog_for_search(*, refresh_if_stale: bool) -> Mapping[str, Any]:
    """Return search data without blocking on a conditional refresh when requested."""

    url = _models_dev_url()
    with _CACHE_LOCK:
        cached = _read_cache(projected=True)
        catalog = cached.get("catalog") if cached.get("url") == url else None
        fetched_at = cached.get("fetched_at")
        cache_age = (
            time.time() - float(fetched_at)
            if isinstance(fetched_at, (int, float)) and not isinstance(fetched_at, bool)
            else None
        )
    if refresh_if_stale and (
        catalog is None
        or cache_age is None
        or cache_age >= MODELS_DEV_SEARCH_REFRESH_AFTER_SECONDS
    ):
        _refresh_in_background(
            retry_after_seconds=MODELS_DEV_SEARCH_REFRESH_AFTER_SECONDS,
        )
    if refresh_if_stale:
        return catalog or {}
    if catalog is not None and cache_age is not None and 0 <= cache_age < MODELS_DEV_CACHE_TTL_SECONDS:
        return catalog
    return load_models_dev_catalog()


def search_models_dev(
    query: str,
    *,
    refresh_if_stale: bool = False,
) -> list[dict[str, Any]]:
    tokens = _search_tokens(query)
    catalog = _catalog_for_search(refresh_if_stale=refresh_if_stale)
    return _lookup((query.strip(),), catalog, suggestions=tokens)[1]


def exact_models_dev_matches(
    model_ids: Iterable[str],
    catalog: Mapping[str, Any],
) -> dict[str, dict[str, Any]]:
    """The preferred models.dev copy for each id that names one exactly.

    Exact means the full ``provider/model`` identity or, failing that, the bare
    model id — the id as given or a relay's last path segment — spelled
    identically. No case, punctuation, or alias folding and no substring hits:
    this answer is applied without the user choosing it, so any looser rule
    lets a near neighbour silently describe a different model.
    """

    matches, _ = _lookup(model_ids, catalog, variants=False)
    return {key: {k: v for k, v in row.items() if k != "match_kind"} for key, row in matches.items()}


# A date token is one suffix even when its year/month/day contain hyphens.
_MONTH = r"(?:0[1-9]|1[0-2])"
_DAY = r"(?:0[1-9]|[12][0-9]|3[01])"
_VARIANT = re.compile(
    rf"-(?:high|medium|low|xhigh|minimal|thinking|tiered|latest|[0-9]{{4}}-{_MONTH}-{_DAY}|(?:[0-9]{{4}})?{_MONTH}{_DAY})\Z"
)
_PARAMETER_FIELDS = (
    "context_window", "max_output_tokens", "input_modalities", "output_modalities",
    "supports_tools", "supports_reasoning", "reasoning_efforts",
)


def _variant_boundaries(leaf: str, vendor_map: dict[str, Any]) -> set[int]:
    """Offsets, not copies of progressively shorter prefixes of an unbounded ID."""
    digit = re.search(r"[0-9]", leaf)
    if not digit or any(c in leaf for c in "*?[]") or _first_party_vendor(leaf, vendor_map) is None:
        return set()
    ends = set()
    end = len(leaf)
    # The longest token, including its leading hyphen, is -YYYY-MM-DD.
    while match := _VARIANT.search(leaf, max(0, end - len("-YYYY-MM-DD")), end):
        end = match.start()
        if end <= digit.start():
            break
        ends.add(end)
    return ends


def _identity_ranker(ids: tuple[str, ...], vendor_map: dict[str, Any], variants: bool):
    """Index requested leaves so only real registered IDs are ever tried as bases."""
    wanted: dict[str, list[str]] = {}
    leaves: dict[str, list[str]] = {}
    ends = {}
    for key in ids:
        leaf = key.rsplit("/", 1)[-1]
        for spelling in dict.fromkeys((key, leaf)):
            wanted.setdefault(spelling, []).append(key)
        if variants and leaf not in ends:
            ends[leaf] = _variant_boundaries(leaf, vendor_map)
        if ends.get(leaf):
            leaves.setdefault(leaf, []).append(key)
    ordered = sorted(leaves)

    def ranks(provider, mid):
        hits = [((0, 0), key) for key in wanted.get(f"{provider}/{mid}", ())]
        hits.extend(((1, 0), key) for key in wanted.get(mid, ()))
        prefix = mid + "-"
        i = bisect_left(ordered, prefix)
        while i < len(ordered) and ordered[i].startswith(prefix):
            leaf = ordered[i]
            if len(mid) in ends[leaf] and _first_party_vendor(mid, vendor_map) == _first_party_vendor(leaf, vendor_map):
                hits.extend(((2, -len(mid)), key) for key in leaves[leaf])
            i += 1
        return hits

    return ranks


def _lookup(
    model_ids: Iterable[str],
    catalog: Mapping[str, Any],
    *,
    variants: bool = True,
    suggestions: tuple[str, ...] = (),
    listed_by: Mapping[str, Collection[str]] = {},
) -> tuple[dict[str, dict[str, Any]], list[dict[str, Any]]]:
    """Resolve identities and optional text suggestions from one catalog admission pass.

    ``listed_by`` names the vendors whose own subscriptions list an id. The only one that also describes it made it,
    where our map does not know the family, behind a provider prefix either.
    """
    ids = tuple(dict.fromkeys(model_ids))
    if not ids or not catalog:
        return {}, []
    vendor_map = load_model_vendor_map()
    ranks = _identity_ranker(ids, vendor_map, variants)

    def admit(provider, mid, name):
        hits = ranks(provider, mid)
        score = _match_score(suggestions, provider, mid, name) if suggestions else None
        return (hits, score) if hits or score is not None else None

    by_request = {}
    text = {}
    for mid, copies in _catalog_rows(catalog, vendor_map, admit).items():
        for (hits, score), provider, row in copies:
            for rank, key in hits:
                by_request.setdefault(key, []).append((rank, provider, row))
            if score is not None:
                text.setdefault(mid, []).append((score, provider, row))

    matches = {}
    for key, copies in by_request.items():
        best = min(rank for rank, _, _ in copies)
        same = [copy for copy in copies if copy[0] == best]
        # Distinct literal prefixes of one ID cannot tie at the same length.
        placed = _first_party_vendor(key.rsplit("/", 1)[-1], vendor_map)
        row = _preferred_copy(same[0][2]["model_id"], same, vendor_map, () if placed else listed_by.get(key, ()))
        if best[0] == 2:
            authorities = [c for c in same if not row["first_party"] or c[1] == row["provider_id"]]
            if any(other[field] != row[field] for _, _, other in authorities for field in _PARAMETER_FIELDS):
                continue
        matches[key] = {**row, "match_kind": "closest" if best[0] == 2 else "exact"}

    rows = []
    if suggestions:
        identity = ids[0]
        match = matches.get(identity)
        ranked = []
        for mid, copies in text.items():
            if match and mid == match["model_id"]:
                if match["match_kind"] == "closest":
                    continue  # The inferred selection below carries the requested ID.
                row = match
            else:
                row = {**_preferred_copy(mid, copies, vendor_map), "match_kind": "closest"}
            # An explicit provider/model identifies a particular deployment even
            # when many first-party text suggestions would otherwise crowd it out.
            qualified = row["match_kind"] == "exact" and row["models_dev_id"] == identity
            ranked.append((not qualified, not row["first_party"], min(c[0] for c in copies),
                           row["display_name"].lower(), mid, row))
        ranked.sort(key=lambda item: item[:-1])
        rows = [row for *_, row in ranked]
        if match and match["match_kind"] == "closest" and admissible_backend_model(None, identity, {}) is not None:
            rows.insert(0, {**match, "model_id": identity})
    return matches, rows[:MODELS_DEV_MAX_MATCHES]


def models_dev_metadata_matches(
    model_ids: Iterable[str], catalog: Mapping[str, Any], *, listed_by: Mapping[str, Collection[str]] = {},
) -> dict[str, dict[str, Any]]:
    """A registered exact match or a guarded base, keyed by the unchanged requested ID."""
    return _lookup(model_ids, catalog, listed_by=listed_by)[0]


def text_only_model_ids(
    provider_id: str,
    model_ids: Iterable[str],
    catalog: Mapping[str, Any],
) -> set[str]:
    """The ids one models.dev provider's own entries declare text-only.

    A provider's entry describes what its upstream accepts; a copy under any
    other provider describes a different deployment and is not read. An id
    matches an entry whose key or ``id`` is the same model identity: trimmed,
    case preserved. It is text-only when every entry it matches has a
    ``modalities.input`` that is a non-empty list of strings which, compared
    as the engine compares them, contains ``text`` and not ``image``. A
    provider whose models cannot be read declares nothing, and says so.
    """

    provider = catalog.get(provider_id)
    if provider is None:
        if catalog:
            logger.warning(
                "models.dev has no provider %s; none of its models is declared text-only", provider_id
            )
        return set()
    models = provider.get("models") if isinstance(provider, dict) else None
    if not isinstance(models, dict):
        logger.warning(
            "models.dev provider %s has no readable models map; none of its models is declared text-only",
            provider_id,
        )
        return set()

    def declares_text_only(declared: object) -> bool:
        if not isinstance(declared, list) or not declared or not all(
            isinstance(value, str) for value in declared
        ):
            return False
        values = {value.strip().lower() for value in declared}
        return "text" in values and "image" not in values

    wanted: dict[str, list[str]] = {}
    for model_id in dict.fromkeys(model_ids):
        wanted.setdefault(normalized_model_id(model_id), []).append(model_id)
    text_only: dict[str, bool] = {}
    for model_key, model in models.items():
        names = {normalized_model_id(str(model_key))}
        if isinstance(model, dict) and isinstance(model.get("id"), str):
            names.add(normalized_model_id(model["id"]))
        modalities = model.get("modalities") if isinstance(model, dict) else None
        verdict = declares_text_only(modalities.get("input") if isinstance(modalities, dict) else None)
        for requested in {requested for name in names for requested in wanted.get(name, ())}:
            text_only[requested] = text_only.get(requested, True) and verdict
    return {requested for requested, verdict in text_only.items() if verdict}
