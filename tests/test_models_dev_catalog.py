from __future__ import annotations

import json
import time
import urllib.error

import pytest

from vibe import models_dev_catalog


def test_catalog_snapshot_identity_isolation_and_freshness(monkeypatch, tmp_path):
    import os
    from core.read_attribution import read_stats_snapshot

    path = tmp_path / "cache.json"
    monkeypatch.setattr(models_dev_catalog, "_cache_path", lambda: path)
    monkeypatch.setattr(models_dev_catalog, "_snapshot", None)
    now = time.time_ns()
    monkeypatch.setattr(time, "time_ns", lambda: now)
    def fixture(value):
        return json.dumps({"url": models_dev_catalog._models_dev_url(), "catalog": {
            "openai": {"models": {"x": {"modalities": {"input": [value]}}}},
        }})

    def read():
        return models_dev_catalog.cached_models_dev_catalog(projected=True)["openai"]["models"]["x"]["modalities"]

    path.write_text(fixture(1))
    assert read()["input"] == [1]
    assert models_dev_catalog._snapshot is None
    now += 10_000_000_000
    read()["input"].append(2)
    if os.name == "nt":
        assert models_dev_catalog._snapshot is None
        return
    counters = lambda: read_stats_snapshot()["logical"]["model_catalog_read"]
    before = counters()
    hit = read()
    assert hit == {"input": [1]}
    hit.clear()
    assert read() == {"input": [1]}
    assert counters()["cache_hits"] == before["cache_hits"] + 2
    assert counters()["read_bytes"] == before["read_bytes"]
    other = tmp_path / "new.json"
    other.write_text(fixture(2))
    stamp = path.stat().st_mtime_ns
    os.utime(other, ns=(stamp, stamp))
    other.replace(path)
    assert read()["input"] == [2]
    path.write_text(fixture(33))
    os.utime(path, ns=(stamp, stamp))
    assert read()["input"] == [33]
    os.utime(path, ns=(stamp, stamp + 1_000_000_000))
    assert read()["input"] == [33]
    assert counters()["cache_misses"] == before["cache_misses"] + 3
    with monkeypatch.context() as patch:
        patch.setattr(os, "name", "nt")
        assert models_dev_catalog._identity(path, path.stat()) is None


def test_projected_read_releases_raw_tree_and_preserves_consumers(tmp_path, monkeypatch):
    """MH-PRICE-014, MH-HOSTED-005, MH-MODALITIES-004: independent views of one revision."""
    import gc
    import os
    import weakref
    from core.handlers.model_hub.pricing import load_price_table
    from vibe import backend_model_catalog

    path = tmp_path / "cache.json"
    monkeypatch.setattr(models_dev_catalog, "_cache_path", lambda: path)
    monkeypatch.setattr(models_dev_catalog, "_snapshot", None)
    now = time.time()
    monkeypatch.setattr(time, "time", lambda: now)
    refreshes = []
    monkeypatch.setattr(models_dev_catalog, "_refresh_in_background", lambda: refreshes.append(True))
    model = {
        "id": "gpt-9", "name": "Nine", "tool_call": True, "reasoning": True,
        "release_date": "2026-01-02", "limit": {"context": 64000, "output": 256},
        "reasoning_options": [{"type": "effort", "values": ["high"]}],
        "modalities": {"input": ["text"], "output": ["text"]},
        "cost": {"input": 2, "output": 5}, "experimental": {"modes": {"fast": {"cost": {"input": 4, "output": 9}}}},
        "description": "kept only by raw reads",
    }
    catalog = {"openai": {"models": {"gpt-9": model}}, "relay": {"models": {"alias": {**model, "name": "Relay"}}}}
    models_dev_catalog._write_cache({"url": models_dev_catalog._models_dev_url(), "fetched_at": now, "catalog": catalog})
    stamp = path.stat().st_ctime_ns + 10_000_000_000
    monkeypatch.setattr(time, "time_ns", lambda: stamp)
    original = json.loads
    parsed = []

    class Raw(dict):
        def __deepcopy__(self, memo):
            pytest.fail("copied the raw model tree")

    def observe(data, *args, **kwargs):
        value = original(data, *args, **kwargs)
        if isinstance(value, dict) and "catalog" in value:
            rows = value["catalog"]["openai"]["models"]
            rows["gpt-9"] = Raw(rows["gpt-9"])
            parsed.append(weakref.ref(rows["gpt-9"]))
        return value

    monkeypatch.setattr(json, "loads", observe)
    price = load_price_table(tmp_path).price("gpt-9")
    assert (price.input, price.output, price.fast.input, price.fast.output) == (2, 5, 4, 9)
    assert backend_model_catalog._search_rows()["gpt-9"]["openai"] == backend_model_catalog.SearchModelInfo(
        True, True, {"input": 2, "output": 5}, "2026-01-02",
    )
    view = models_dev_catalog.cached_models_dev_catalog(projected=True)
    assert models_dev_catalog.text_only_model_ids("openai", ["gpt-9"], view) == {"gpt-9"}
    assert models_dev_catalog.search_models_dev("relay/gpt-9")[0]["display_name"] == "Relay"
    row = models_dev_catalog.exact_models_dev_matches(["gpt-9"], view)["gpt-9"]
    assert (row["context_window"], row["max_output_tokens"], row["reasoning_efforts"]) == (64000, 256, ["high"])
    assert refreshes == []
    now += models_dev_catalog.MODELS_DEV_CACHE_TTL_SECONDS
    hit, _, _ = models_dev_catalog.load_models_dev_catalog_with_date(projected=True)
    assert refreshes == [True]
    gc.collect()
    assert parsed and all(ref() is None for ref in parsed)
    if os.name != "nt":
        assert hit is view and len(parsed) == 1
    models_dev_catalog.cached_models_dev_catalog()["openai"]["models"].clear()
    assert models_dev_catalog.cached_models_dev_catalog() == catalog


def test_catalog_retries_replacement_during_read(monkeypatch, tmp_path):
    import os
    if os.name == "nt":
        pytest.skip("open files cannot be replaced on Windows")
    path = tmp_path / "catalog"
    path.write_text('{"value":1}')
    other = tmp_path / "new"
    other.write_text('{"value":2}')
    monkeypatch.setattr(models_dev_catalog, "_cache_path", lambda: path)
    fstat = os.fstat

    def replace(fd):
        info = fstat(fd)
        if other.exists() and info.st_ino == path.stat().st_ino:
            other.replace(path)
        return info

    monkeypatch.setattr(os, "fstat", replace)
    assert models_dev_catalog._read_cache() == {"value": 2}


class _Response:
    def __init__(self, payload, *, headers=None):
        self.payload = payload
        self.headers = headers or {}

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return None

    def read(self, _limit):
        return json.dumps(self.payload).encode()


def _catalog():
    return {
        "deepseek": {
            "id": "deepseek",
            "name": "DeepSeek",
            "models": {
                "deepseek-v4": {
                    "id": "deepseek-v4",
                    "name": "DeepSeek V4",
                    "reasoning": True,
                    "reasoning_options": [
                        {
                            "type": "effort",
                            "values": ["low", "x" * 65, "high", "low"],
                        }
                    ],
                    "tool_call": True,
                    "modalities": {
                        "input": ["text", "image", "image", "pdf", "unknown"],
                        "output": ["text", "text", "pdf"],
                    },
                    "limit": {"context": 1_048_576, "output": 131_072},
                }
            },
        }
    }


@pytest.mark.real_catalog_refresh
def test_models_dev_search_normalizes_editable_metadata(monkeypatch, tmp_path):
    cache_path = tmp_path / "models-dev.json"
    monkeypatch.setattr(models_dev_catalog, "_cache_path", lambda: cache_path)
    monkeypatch.setattr(
        models_dev_catalog.urllib.request,
        "urlopen",
        lambda request, timeout: _Response(
            _catalog(),
            headers={"ETag": '"catalog-v1"'},
        ),
    )

    matches = models_dev_catalog.search_models_dev("deepseek-v4")

    assert matches == [
        {
            "provider_id": "deepseek",
            "provider_name": "DeepSeek",
            "first_party": True,
            "match_kind": "exact",
            "model_id": "deepseek-v4",
            "models_dev_id": "deepseek/deepseek-v4",
            "display_name": "DeepSeek V4",
            "context_window": 1_048_576,
            "max_output_tokens": 131_072,
            "input_modalities": ["text", "image", "pdf"],
            "output_modalities": ["text"],
            "supports_tools": True,
            "supports_reasoning": True,
            "reasoning_efforts": ["low", "high"],
            "native_protocol": "openai_responses",
        }
    ]
    cached = json.loads(cache_path.read_text(encoding="utf-8"))
    assert cached["etag"] == '"catalog-v1"'
    assert cached["catalog"] == _catalog()


def test_models_dev_search_preserves_validator_accepted_long_names(monkeypatch):
    model_id = "m" * 80
    display_name = "Model " + "x" * 80
    monkeypatch.setattr(
        models_dev_catalog,
        "load_models_dev_catalog",
        lambda: {
            "provider": {
                "name": "Provider",
                "models": {model_id: {"name": display_name}},
            }
        },
    )

    match = models_dev_catalog.search_models_dev(model_id)[0]

    assert match["model_id"] == model_id
    assert match["display_name"] == display_name


@pytest.mark.real_catalog_refresh
def test_models_dev_search_uses_fresh_cache_without_network(monkeypatch, tmp_path):
    cache_path = tmp_path / "models-dev.json"
    monkeypatch.setattr(models_dev_catalog, "_cache_path", lambda: cache_path)
    cache_path.write_text(
        json.dumps(
            {
                "fetched_at": time.time(),
                "url": models_dev_catalog.DEFAULT_MODELS_DEV_URL,
                "catalog": _catalog(),
            }
        ),
        encoding="utf-8",
    )

    def unexpected(*_args, **_kwargs):
        raise AssertionError("fresh cache must avoid network")

    monkeypatch.setattr(models_dev_catalog.urllib.request, "urlopen", unexpected)

    assert models_dev_catalog.search_models_dev("deepseek/deepseek-v4")[0]["models_dev_id"] == "deepseek/deepseek-v4"


@pytest.mark.real_catalog_refresh
def test_models_dev_search_falls_back_to_stale_cache(monkeypatch, tmp_path):
    cache_path = tmp_path / "models-dev.json"
    monkeypatch.setattr(models_dev_catalog, "_cache_path", lambda: cache_path)
    cache_path.write_text(
        json.dumps(
            {
                "fetched_at": 0,
                "url": models_dev_catalog.DEFAULT_MODELS_DEV_URL,
                "catalog": _catalog(),
            }
        ),
        encoding="utf-8",
    )

    def unavailable(*_args, **_kwargs):
        raise urllib.error.URLError("offline")

    monkeypatch.setattr(models_dev_catalog.urllib.request, "urlopen", unavailable)

    assert models_dev_catalog.search_models_dev("DeepSeek V4")[0]["context_window"] == 1_048_576


@pytest.mark.real_catalog_refresh
def test_models_dev_search_without_refresh_revalidates_stale_cache(monkeypatch, tmp_path):
    cache_path = tmp_path / "models-dev.json"
    monkeypatch.setattr(models_dev_catalog, "_cache_path", lambda: cache_path)
    cache_path.write_text(
        json.dumps(
            {
                "fetched_at": 0,
                "url": models_dev_catalog.DEFAULT_MODELS_DEV_URL,
                "catalog": _catalog(),
            }
        ),
        encoding="utf-8",
    )
    replacement = {
        "openai": {
            "name": "OpenAI",
            "models": {"replacement-model": {"name": "Replacement model"}},
        }
    }
    monkeypatch.setattr(models_dev_catalog, "load_models_dev_catalog", lambda: replacement)

    assert models_dev_catalog.search_models_dev("replacement-model")[0]["model_id"] == "replacement-model"


@pytest.mark.real_catalog_refresh
def test_models_dev_stale_cache_is_scoped_to_its_url(monkeypatch, tmp_path):
    cache_path = tmp_path / "models-dev.json"
    monkeypatch.setattr(models_dev_catalog, "_cache_path", lambda: cache_path)
    cache_path.write_text(
        json.dumps(
            {
                "fetched_at": 0,
                "url": models_dev_catalog.DEFAULT_MODELS_DEV_URL,
                "catalog": _catalog(),
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv(
        models_dev_catalog.MODELS_DEV_URL_ENV,
        "https://catalog.example.invalid/api.json",
    )

    def unavailable(*_args, **_kwargs):
        raise urllib.error.URLError("offline")

    monkeypatch.setattr(models_dev_catalog.urllib.request, "urlopen", unavailable)

    with pytest.raises(RuntimeError, match="unavailable"):
        models_dev_catalog.search_models_dev("deepseek-v4")


@pytest.mark.real_catalog_refresh
def test_models_dev_cache_expires_at_the_three_hour_boundary(monkeypatch, tmp_path):
    cache_path = tmp_path / "models-dev.json"
    monkeypatch.setattr(models_dev_catalog, "_cache_path", lambda: cache_path)
    now = 1_000_000.0
    monkeypatch.setattr(models_dev_catalog.time, "time", lambda: now)
    calls = []

    def urlopen(request, timeout):
        calls.append((request, timeout))
        return _Response(_catalog(), headers={"ETag": '"catalog-v2"'})

    monkeypatch.setattr(models_dev_catalog.urllib.request, "urlopen", urlopen)
    cache_path.write_text(
        json.dumps(
            {
                "fetched_at": now - models_dev_catalog.MODELS_DEV_CACHE_TTL_SECONDS + 1,
                "url": models_dev_catalog.DEFAULT_MODELS_DEV_URL,
                "catalog": _catalog(),
            }
        ),
        encoding="utf-8",
    )

    assert models_dev_catalog.load_models_dev_catalog() == _catalog()
    assert calls == []

    cache_path.write_text(
        json.dumps(
            {
                "fetched_at": now - models_dev_catalog.MODELS_DEV_CACHE_TTL_SECONDS,
                "url": models_dev_catalog.DEFAULT_MODELS_DEV_URL,
                "catalog": _catalog(),
            }
        ),
        encoding="utf-8",
    )
    assert models_dev_catalog.load_models_dev_catalog() == _catalog()
    assert len(calls) == 1


@pytest.mark.real_catalog_refresh
def test_models_dev_conditional_not_modified_keeps_the_cached_copy(monkeypatch, tmp_path):
    cache_path = tmp_path / "models-dev.json"
    monkeypatch.setattr(models_dev_catalog, "_cache_path", lambda: cache_path)
    previous = {
        "fetched_at": 10.0,
        "url": models_dev_catalog.DEFAULT_MODELS_DEV_URL,
        "etag": '"catalog-v1"',
        "last_modified": "Tue, 10 Nov 2026 01:00:00 GMT",
        "catalog": _catalog(),
    }
    models_dev_catalog._write_cache(previous)
    monkeypatch.setattr(models_dev_catalog.time, "time", lambda: 42.0)
    seen = {}

    def not_modified(request, timeout):
        seen["etag"] = request.headers.get("If-none-match")
        seen["last_modified"] = request.headers.get("If-modified-since")
        raise urllib.error.HTTPError(
            models_dev_catalog.DEFAULT_MODELS_DEV_URL,
            304,
            "Not Modified",
            {},
            None,
        )

    monkeypatch.setattr(models_dev_catalog.urllib.request, "urlopen", not_modified)

    assert models_dev_catalog._fetch_catalog(previous) == _catalog()
    cached = json.loads(cache_path.read_text(encoding="utf-8"))
    assert seen == {"etag": '"catalog-v1"', "last_modified": "Tue, 10 Nov 2026 01:00:00 GMT"}
    assert cached["catalog"] == _catalog()
    assert cached["fetched_at"] == 42.0
    assert cached["etag"] == '"catalog-v1"'
    assert cached["last_modified"] == "Tue, 10 Nov 2026 01:00:00 GMT"


@pytest.mark.real_catalog_refresh
def test_models_dev_successful_refresh_replaces_the_cached_copy(monkeypatch, tmp_path):
    cache_path = tmp_path / "models-dev.json"
    monkeypatch.setattr(models_dev_catalog, "_cache_path", lambda: cache_path)
    old = {"old": {"models": {"old-model": {"name": "Old"}}}}
    new = {"new": {"models": {"new-model": {"name": "New"}}}}
    previous = {
        "fetched_at": 10.0,
        "url": models_dev_catalog.DEFAULT_MODELS_DEV_URL,
        "etag": '"catalog-v1"',
        "catalog": old,
    }
    models_dev_catalog._write_cache(previous)
    monkeypatch.setattr(models_dev_catalog.time, "time", lambda: 42.0)
    monkeypatch.setattr(
        models_dev_catalog.urllib.request,
        "urlopen",
        lambda request, timeout: _Response(
            new,
            headers={"ETag": '"catalog-v2"', "Last-Modified": "Tue, 10 Nov 2026 02:00:00 GMT"},
        ),
    )

    assert models_dev_catalog._fetch_catalog(previous) == new
    cached = json.loads(cache_path.read_text(encoding="utf-8"))
    assert cached["catalog"] == new
    assert cached["etag"] == '"catalog-v2"'
    assert cached["last_modified"] == "Tue, 10 Nov 2026 02:00:00 GMT"
    assert cached["fetched_at"] == 42.0


@pytest.mark.real_catalog_refresh
def test_models_dev_search_revalidation_shares_one_background_fetch(monkeypatch, tmp_path):
    import threading

    cache_path = tmp_path / "models-dev.json"
    monkeypatch.setattr(models_dev_catalog, "_cache_path", lambda: cache_path)
    models_dev_catalog._write_cache({
        "fetched_at": 0,
        "url": models_dev_catalog.DEFAULT_MODELS_DEV_URL,
        "catalog": _catalog(),
    })
    monkeypatch.setattr(models_dev_catalog.time, "time", lambda: 1_000_000.0)
    monkeypatch.setattr(models_dev_catalog, "_refresh_in_flight", False)
    monkeypatch.setattr(models_dev_catalog, "_last_refresh_failed", False)
    monkeypatch.setattr(models_dev_catalog, "_last_refresh_started_at", None)
    release = threading.Event()
    started = threading.Event()
    calls = []

    def fetch(_previous):
        calls.append(threading.current_thread().name)
        started.set()
        release.wait(timeout=5)
        return _catalog()

    monkeypatch.setattr(models_dev_catalog, "_fetch_catalog", fetch)
    results = []
    readers = [
        threading.Thread(
            target=lambda: results.append(
                models_dev_catalog.search_models_dev(
                    "deepseek-v4",
                    refresh_if_stale=True,
                )
            )
        )
        for _ in range(8)
    ]
    for reader in readers:
        reader.start()
    assert started.wait(timeout=5)
    for reader in readers:
        reader.join(timeout=5)
    release.set()
    for thread in threading.enumerate():
        if thread.name == "models-dev-refresh":
            thread.join(timeout=5)

    assert len(results) == len(readers)
    assert all(result[0]["model_id"] == "deepseek-v4" for result in results)
    assert calls == ["models-dev-refresh"]


@pytest.mark.real_catalog_refresh
def test_models_dev_search_returns_stale_results_when_revalidation_times_out(monkeypatch, tmp_path):
    import threading

    cache_path = tmp_path / "models-dev.json"
    monkeypatch.setattr(models_dev_catalog, "_cache_path", lambda: cache_path)
    models_dev_catalog._write_cache({
        "fetched_at": 0,
        "url": models_dev_catalog.DEFAULT_MODELS_DEV_URL,
        "catalog": _catalog(),
    })
    monkeypatch.setattr(models_dev_catalog.time, "time", lambda: 1_000_000.0)
    monkeypatch.setattr(models_dev_catalog, "_refresh_in_flight", False)
    monkeypatch.setattr(models_dev_catalog, "_last_refresh_failed", False)
    monkeypatch.setattr(models_dev_catalog, "_last_refresh_started_at", None)

    def timed_out(_previous):
        calls.append(True)
        raise TimeoutError("models.dev timed out")

    calls = []
    monkeypatch.setattr(models_dev_catalog, "_fetch_catalog", timed_out)

    matches = models_dev_catalog.search_models_dev(
        "deepseek-v4",
        refresh_if_stale=True,
    )
    for thread in threading.enumerate():
        if thread.name == "models-dev-refresh":
            thread.join(timeout=5)
    retry_matches = models_dev_catalog.search_models_dev(
        "deepseek-v4",
        refresh_if_stale=True,
    )

    assert matches[0]["model_id"] == "deepseek-v4"
    assert retry_matches[0]["model_id"] == "deepseek-v4"
    assert calls == [True]


def test_model_vendor_map_is_versioned_unambiguous_and_ordered():
    vendor_map = models_dev_catalog.load_model_vendor_map()
    families = vendor_map["families"]
    aggregators = vendor_map["aggregators"]

    assert vendor_map["schema_version"] == 1
    assert families
    assert all(set(item) == {"prefix", "vendor_id"} and item["prefix"] and item["vendor_id"] for item in families)
    assert len({item["prefix"] for item in families}) == len(families)
    assert aggregators
    assert len(set(aggregators)) == len(aggregators)
    assert all(isinstance(provider_id, str) and provider_id for provider_id in aggregators)


def test_native_protocol_derivation_uses_every_vendor_family_on_the_last_segment():
    vendor_map = models_dev_catalog.load_model_vendor_map()

    for family in vendor_map["families"]:
        model_id = f"aggregator/nested/{family['prefix']}fixture"
        expected = (
            "anthropic"
            if family["vendor_id"] == "anthropic"
            else "openai_responses"
        )
        assert models_dev_catalog.native_protocol_for_model_id(
            model_id,
            vendor_map=vendor_map,
        ) == expected


def test_models_dev_deduplicates_by_model_id_and_ranks_first_party_then_match(
    monkeypatch,
):
    catalog = {
        "openrouter": {
            "name": "OpenRouter",
            "models": {
                "gpt-target": {"name": "Target proxy"},
                "target": {"name": "Target"},
            },
        },
        "openai": {
            "name": "OpenAI",
            "models": {"gpt-target": {"name": "GPT target"}},
        },
        "zeta": {
            "name": "Zeta",
            "models": {"target": {"name": "Target"}},
        },
    }
    monkeypatch.setattr(
        models_dev_catalog,
        "load_models_dev_catalog",
        lambda: catalog,
    )

    matches = models_dev_catalog.search_models_dev("target")

    assert [item["model_id"] for item in matches] == ["gpt-target", "target"]
    assert matches[0]["provider_id"] == "openai"
    assert matches[0]["first_party"] is True
    assert matches[1]["provider_id"] == "openrouter"
    assert matches[1]["first_party"] is False


def test_models_dev_openai_o_series_does_not_claim_other_o_families(monkeypatch):
    catalog = {
        "openrouter": {
            "name": "OpenRouter",
            "models": {
                "o3-target": {"name": "O3 proxy"},
                "olmo-target": {"name": "OLMo proxy"},
            },
        },
        "openai": {
            "name": "OpenAI",
            "models": {
                "o3-target": {"name": "O3 target"},
                "olmo-target": {"name": "OLMo OpenAI copy"},
            },
        },
    }
    monkeypatch.setattr(
        models_dev_catalog,
        "load_models_dev_catalog",
        lambda: catalog,
    )

    matches = {
        item["model_id"]: item for item in models_dev_catalog.search_models_dev("target")
    }

    assert matches["o3-target"]["provider_id"] == "openai"
    assert matches["o3-target"]["first_party"] is True
    assert matches["olmo-target"]["provider_id"] == "openrouter"
    assert matches["olmo-target"]["first_party"] is False


def test_models_dev_normalizes_each_copy_before_ranking_and_deduplication(
    monkeypatch,
):
    catalog = {
        "openai": {
            "name": "OpenAI",
            "models": {
                "gpt-target": {"name": "   "},
                "gpt-unusable-target": {
                    "name": "Unusable target",
                    "reasoning_options": [
                        {"type": "effort", "values": ["   "]}
                    ],
                },
            },
        },
        "openrouter": {
            "name": "OpenRouter",
            "models": {"gpt-target": {"name": "Valid aggregator copy"}},
        },
    }
    monkeypatch.setattr(
        models_dev_catalog,
        "load_models_dev_catalog",
        lambda: catalog,
    )

    matches = models_dev_catalog.search_models_dev("target")

    assert [item["model_id"] for item in matches] == [
        "gpt-unusable-target",
        "gpt-target",
    ]
    assert matches[0]["reasoning_efforts"] == []
    assert matches[1]["provider_id"] == "openrouter"
    assert matches[1]["first_party"] is False


def test_models_dev_caps_matches_at_eight(monkeypatch):
    catalog = {
        "unknown": {
            "name": "Unknown",
            "models": {f"test-{index:02d}": {"name": f"Test {index:02d}"} for index in range(12)},
        }
    }
    monkeypatch.setattr(
        models_dev_catalog,
        "load_models_dev_catalog",
        lambda: catalog,
    )

    matches = models_dev_catalog.search_models_dev("test")

    assert len(matches) == models_dev_catalog.MODELS_DEV_MAX_MATCHES == 8
    assert [item["model_id"] for item in matches] == sorted(item["model_id"] for item in matches)


def test_metadata_resolves_only_known_variant_suffixes():
    # Synthetic deployments: the same bare ID may have different limits at two relays.
    catalog = {
        "google": {"models": {key: {} for key in ("gemini-9-flash", "gemini-8-flash-image")}},
        "anthropic": {"models": {"claude-opus-9-6": {}, "claude-fable-9-2": {}}},
        "openai": {"models": {"gpt-9-example": {}, "gpt-8": {}}},
        "xai": {"models": {key: {} for key in (
            "grok-9.20-0309-reasoning", "grok-9.20-multi-agent-0309", "grok-9.3", "grok-9.5", "grok-9.7",
        )}},
        "relay-a": {"models": {"gpt-oss-999b": {"limit": {"context": 20}}, "kimi-9": {}}},
        "relay-b": {"models": {"gpt-oss-999b": {"limit": {"context": 30}}, "kimi-9": {}}},
    }
    exact = ["grok-9.20-0309-reasoning", "gemini-8-flash-image", "claude-fable-9-2", "claude-opus-9-6", "gpt-9-example", "gpt-8"]
    closest = {
        "gemini-9-flash-high": "google/gemini-9-flash", "gemini-9-flash-tiered": "google/gemini-9-flash",
        "claude-opus-9-6-thinking": "anthropic/claude-opus-9-6", "grok-9.3-latest": "xai/grok-9.3",
        "grok/grok-9.3-latest": "xai/grok-9.3", "x-ai/grok-9.5-latest": "xai/grok-9.5",
        "xai/grok-9.7-latest": "xai/grok-9.7", "kimi-9-medium": "relay-a/kimi-9",
        **{f"gpt-8-{tail}": "openai/gpt-8" for tail in (
            "low", "minimal", "xhigh", "20260503", "2026-05-03", "0503", "high-0503-latest",
        )},
    }
    unknown = [
        "gpt-oss-999b-medium", "grok-9.20-multi-agent-latest", "composer-9.2", "gpt-reserve", "codex-auto-review",
        "claude-*", "gpt-*", "codex-*", "o1*", "grok", "grok-latest", "gpt-oss-999b-notreal",
        "gemini-9-flash-image-unknown", "claude-opus-999-high", "foo-123-high", "gpt-8-2026-13-45",
        *(f"gpt-8-{suffix}" for suffix in ("fast", "preview", "reasoning", "non-reasoning", "image", "multi-agent", "32b", "2")),
    ]
    rows = models_dev_catalog.models_dev_metadata_matches([*exact, *closest, *unknown], catalog)
    assert {key: row["model_id"] for key, row in rows.items() if row["match_kind"] == "exact"} == {key: key for key in exact}
    assert {key: row["models_dev_id"] for key, row in rows.items() if row["match_kind"] == "closest"} == closest
    assert rows.keys().isdisjoint(unknown)


def test_search_includes_the_longest_registered_base_without_displacing_exact_identity(monkeypatch):
    catalog = {"openai": {"models": {key: {} for key in ("gpt-9", "gpt-9-high", "gpt-9-high-low-extra")}}}
    monkeypatch.setattr(models_dev_catalog, "_catalog_for_search", lambda **_: catalog)
    inferred, suggestion = models_dev_catalog.search_models_dev("relay/gpt-9-high-low")
    assert (inferred["model_id"], inferred["models_dev_id"], inferred["match_kind"]) == (
        "relay/gpt-9-high-low", "openai/gpt-9-high", "closest",
    )
    assert (suggestion["model_id"], suggestion["match_kind"]) == ("gpt-9-high-low-extra", "closest")
    assert [(row["model_id"], row["match_kind"]) for row in models_dev_catalog.search_models_dev("gpt-9-high")] == [
        ("gpt-9-high", "exact"), ("gpt-9-high-low-extra", "closest"),
    ]


def test_search_and_metadata_each_read_catalog_once_and_honor_deployment_authority(monkeypatch):
    class Catalog(dict):
        reads = 0

        def items(self):
            self.reads += 1
            return super().items()

    catalog = Catalog({
        "openai": {"models": {"gpt-9": {"limit": {"context": 9000}}}},
        "relay": {"models": {"gpt-9": {"limit": {"context": 2000}}}},
    })
    monkeypatch.setattr(models_dev_catalog, "_catalog_for_search", lambda **_: catalog)
    for count, (query, expected) in enumerate((
        ("relay/gpt-9", ("exact", "relay/gpt-9", 2000)),
        ("unknown/gpt-9", ("exact", "openai/gpt-9", 9000)),
        ("relay/gpt-9-high", ("closest", "openai/gpt-9", 9000)),
    ), start=1):
        row, = models_dev_catalog.search_models_dev(query)
        assert (row["match_kind"], row["models_dev_id"], row["context_window"]) == expected
        assert catalog.reads == count
    rows = models_dev_catalog.models_dev_metadata_matches(["relay/gpt-9", "gpt-9-high"], catalog)
    assert (rows["relay/gpt-9"]["context_window"], rows["gpt-9-high"]["context_window"]) == (2000, 9000)
    assert catalog.reads == 4


def test_fully_qualified_exact_deployment_precedes_the_search_result_cap(monkeypatch):
    catalog = {
        "relay": {"models": {"gpt-9": {}}},
        "openai": {"models": {"gpt-9": {}, **{f"gpt-9-variant-{i}": {} for i in range(8)}}},
    }
    monkeypatch.setattr(models_dev_catalog, "_catalog_for_search", lambda **_: catalog)
    qualified = models_dev_catalog.search_models_dev("relay/gpt-9")
    assert len(qualified) == 8
    first = qualified[0]
    assert (first["provider_id"], first["model_id"], first["match_kind"]) == ("relay", "gpt-9", "exact")
    assert models_dev_catalog.search_models_dev("gpt-9")[0]["models_dev_id"] == "openai/gpt-9"


def test_disagreeing_first_party_copies_do_not_describe_a_variant():
    copies = {key: {"id": "gpt-9", "limit": {"context": limit}} for key, limit in (("a", 100), ("b", 200))}
    for items in (copies.items(), reversed(copies.items())):
        catalog = {"openai": {"models": dict(items)}}
        assert not models_dev_catalog.models_dev_metadata_matches(["gpt-9-high"], catalog)


def test_ineligible_registered_bases_do_not_describe_variants():
    bases = ("gpt-9*", "gpt-9?", "gpt-9[abc]", "gpt-9]", "foo-123", "gpt-reserve")
    catalog = {"relay": {"models": dict.fromkeys(bases, {})}}
    assert set(models_dev_catalog.exact_models_dev_matches(bases, catalog)) == set(bases)
    assert not models_dev_catalog.models_dev_metadata_matches([key + "-high" for key in bases], catalog)


def test_repeated_variant_tokens_can_only_match_registered_prefixes():
    catalog = {"openai": {"models": {"gpt-9": {}, "gpt-9-high": {}}}}
    model_id = "gpt-9" + "-high" * 512
    row = models_dev_catalog.models_dev_metadata_matches([model_id], catalog)[model_id]
    assert row["models_dev_id"] == "openai/gpt-9-high"


def test_exact_models_dev_matches_never_borrow_a_neighbour():
    catalog = {
        "openrouter": {
            "name": "OpenRouter",
            "models": {
                "gpt-target": {"name": "Proxy"},
                "claude-3-5-target": {"name": "Claude 3.5 proxy"},
            },
        },
        "openai": {
            "name": "OpenAI",
            "models": {
                "gpt-target": {"name": "GPT target"},
                "gpt-target-mini": {"name": "GPT target mini"},
                "foo": {"name": "Foo"},
                "Case-Target": {"name": "Case target"},
            },
        },
    }

    matches = models_dev_catalog.exact_models_dev_matches(
        [
            "gpt-target", "openrouter/gpt-target", "relay/gpt-target-mini",
            "open_router/gpt.target", "claude-3.5-target", "gpt", "gpt-target-max",
            "avibe-foo", "case-target",
        ],
        catalog,
    )

    # A bare id prefers the first-party copy; a full identity names its own.
    assert matches["gpt-target"]["models_dev_id"] == "openai/gpt-target"
    assert matches["openrouter/gpt-target"]["models_dev_id"] == "openrouter/gpt-target"
    # A relay prefix falls back to the last segment.
    assert matches["relay/gpt-target-mini"]["models_dev_id"] == "openai/gpt-target-mini"
    # Only identical spellings match: no punctuation, case, or alias folding and
    # no substrings.
    assert set(matches) == {"gpt-target", "openrouter/gpt-target", "relay/gpt-target-mini"}
    assert models_dev_catalog.exact_models_dev_matches(["gpt-target"], {}) == {}


def _entry(declared: object, **fields: object) -> dict:
    return {**fields, "modalities": {"input": declared}}


@pytest.mark.parametrize(
    ("entries", "requested", "text_only"),
    [
        ({"target": _entry(["text"])}, "target", True),
        ({"target": _entry([" TEXT ", "pdf"])}, "target", True),
        ({"target": _entry(["text", "image"])}, "target", False),
        ({"target": _entry(["text", " Image "])}, "target", False),
        # Undeclared or malformed input leaves the model undeclared.
        ({"target": {"name": "No modalities"}}, "target", False),
        ({"target": _entry([])}, "target", False),
        ({"target": _entry(["text", 1])}, "target", False),
        ({"target": _entry("text")}, "target", False),
        ({"target": "not-an-object"}, "target", False),
        ({"target": _entry(["image"])}, "target", False),
        # Model identity is Avibe's: trimmed, case preserved.
        ({"target": _entry(["text"])}, " target ", True),
        ({"target": _entry(["text"])}, "TARGET", False),
        ({"TARGET": _entry(["text", "image"]), "target": _entry(["text"])}, "TARGET", False),
        # An entry is found by its key or its id; one that disagrees vetoes.
        ({"hosted-7": _entry(["text"], id="target")}, "target", True),
        ({"target": _entry(["text"]), "alias": _entry(["text", "image"], id="target")}, "target", False),
        ({"other": _entry(["text"])}, "target", False),
    ],
)
def test_text_only_reads_the_upstream_providers_own_entry(entries, requested, text_only):
    """MH-MODALITIES-004: a model is text-only when its upstream provider's own entry declares text and no image."""

    catalog = {"deepseek": {"models": entries}}

    assert models_dev_catalog.text_only_model_ids("deepseek", [requested], catalog) == (
        {requested} if text_only else set()
    )


def test_text_only_never_reads_another_providers_copy():
    """MH-MODALITIES-004: a relay's declaration describes the relay, so it neither marks nor vetoes the vendor."""

    catalog = {
        "zhipuai": {"models": {"glm-5.2": _entry(["text"])}},
        "baseten": {"models": {"zai-org/GLM-5.2": _entry(["text", "image"])}},
        "relay": {"models": {"deepseek-model": _entry(["text"])}},
        "deepseek": {"models": {}},
    }

    assert models_dev_catalog.text_only_model_ids("zhipuai", ["glm-5.2"], catalog) == {"glm-5.2"}
    assert models_dev_catalog.text_only_model_ids("deepseek", ["deepseek-model"], catalog) == set()


def test_text_only_warns_about_an_unreadable_provider_without_touching_others(caplog):
    """MH-MODALITIES-004: an unreadable or missing provider declares nothing and says so; other providers are unaffected."""

    catalog = {
        "deepseek": {"models": [_entry(["text"])]},
        "zhipuai": {"models": {"glm-5": _entry(["text"])}},
    }

    with caplog.at_level("WARNING", logger=models_dev_catalog.__name__):
        assert models_dev_catalog.text_only_model_ids("deepseek", ["deepseek-model"], catalog) == set()
        assert models_dev_catalog.text_only_model_ids("zhipuai", ["glm-5"], catalog) == {"glm-5"}
        assert models_dev_catalog.text_only_model_ids("groq", ["model"], catalog) == set()
        # No cached copy yet is not a fault.
        assert models_dev_catalog.text_only_model_ids("groq", ["model"], {}) == set()

    messages = [record.getMessage() for record in caplog.records if record.name == models_dev_catalog.__name__]
    assert len(messages) == 2
    assert "deepseek" in messages[0] and "zhipuai" not in messages[0]
    assert "groq" in messages[1]


def test_cached_catalog_read_does_not_wait_on_a_foreground_fetch(monkeypatch, tmp_path):
    """MH-MODALITIES-002: an engine sync reads the cached copy while a picker fetch holds the cache lock."""

    import threading

    monkeypatch.setattr(models_dev_catalog, "_cache_path", lambda: tmp_path / "models_dev_catalog.json")
    models_dev_catalog._write_cache({"url": models_dev_catalog._models_dev_url(), "fetched_at": 0, "catalog": _catalog()})
    read: list[dict] = []
    with models_dev_catalog._CACHE_LOCK:
        reader = threading.Thread(target=lambda: read.append(models_dev_catalog.cached_models_dev_catalog()))
        reader.start()
        reader.join(timeout=5)
        waited = reader.is_alive()
    reader.join(timeout=5)

    assert not waited
    assert read == [_catalog()]


@pytest.mark.real_catalog_refresh
def test_first_catalog_read_reports_one_fetch_in_flight_until_it_fails(monkeypatch, tmp_path):
    """MH-PRICE-014: With no cached copy, readers start one fetch and say one is coming; after a failure they do not."""

    import threading

    monkeypatch.setattr(models_dev_catalog, "_cache_path", lambda: tmp_path / "models_dev_catalog.json")
    monkeypatch.setattr(models_dev_catalog, "_refresh_in_flight", False, raising=False)
    monkeypatch.setattr(models_dev_catalog, "_last_refresh_failed", False, raising=False)
    release = threading.Event()
    fetches = []

    def fetch(_previous):
        fetches.append(threading.current_thread().name)
        release.wait(timeout=5)
        raise OSError("offline")

    monkeypatch.setattr(models_dev_catalog, "_fetch_catalog", fetch)
    readers = [threading.Thread(target=models_dev_catalog.load_models_dev_catalog_with_date) for _ in range(8)]
    for reader in readers:
        reader.start()
    for reader in readers:
        reader.join(timeout=5)
    assert models_dev_catalog.load_models_dev_catalog_with_date() == ({}, None, True)
    release.set()

    def join_refreshes():
        for thread in threading.enumerate():
            if thread.name == "models-dev-refresh":
                thread.join(timeout=5)

    join_refreshes()
    assert fetches == ["models-dev-refresh"]
    # The fetch failed: the next read retries it, but no longer promises prices.
    assert models_dev_catalog.load_models_dev_catalog_with_date() == ({}, None, False)
    # That retry runs on its own thread: it must finish while this test's fetch
    # and cache path are still patched, not after teardown restores the real ones.
    join_refreshes()


@pytest.mark.real_catalog_refresh
def test_mh_limits_001_every_saved_copy_signals_its_arrival(monkeypatch, tmp_path):
    """MH-LIMITS-001: a copy saved by a foreground or a background fetch signals; no other fetch does.

    Rows written while no copy was cached are filled when one arrives, and the
    copy that most often arrives is the background refresh a picker read starts.
    """

    import threading

    monkeypatch.setattr(models_dev_catalog, "_cache_path", lambda: tmp_path / "models_dev_catalog.json")
    monkeypatch.setattr(models_dev_catalog, "_refresh_in_flight", False)
    monkeypatch.setattr(models_dev_catalog, "_last_refresh_failed", False)
    monkeypatch.setattr(models_dev_catalog, "_COPY_ARRIVED", None)
    arrivals: list[str] = []
    models_dev_catalog.set_models_dev_copy_arrived(lambda: arrivals.append(threading.current_thread().name))
    outcomes: list[object] = []

    def urlopen(_request, timeout):
        outcome = outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    monkeypatch.setattr(models_dev_catalog.urllib.request, "urlopen", urlopen)

    def refresh_in_background(outcome):
        models_dev_catalog._write_cache({**models_dev_catalog._read_cache(), "fetched_at": 0})
        outcomes.append(outcome)
        assert models_dev_catalog.load_models_dev_catalog_with_date()[0] == _catalog()
        for thread in threading.enumerate():
            if thread.name == "models-dev-refresh":
                thread.join(timeout=5)
        assert not outcomes

    outcomes.append(urllib.error.URLError("offline"))
    with pytest.raises(RuntimeError, match="unavailable"):
        models_dev_catalog.load_models_dev_catalog()
    assert arrivals == []

    outcomes.append(_Response(_catalog(), headers={"ETag": "v1"}))
    assert models_dev_catalog.load_models_dev_catalog() == _catalog()
    assert arrivals == [threading.current_thread().name]

    # Unchanged upstream: the copy stays as it was, and nothing arrived.
    refresh_in_background(urllib.error.HTTPError(models_dev_catalog._models_dev_url(), 304, "Not Modified", {}, None))
    assert arrivals == [threading.current_thread().name]

    refresh_in_background(_Response(_catalog(), headers={"ETag": "v2"}))
    assert arrivals == [threading.current_thread().name, "models-dev-refresh"]
