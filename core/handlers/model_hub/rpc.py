"""Allowlisted RPC surface for the controller-owned Model Hub service."""

from __future__ import annotations

import asyncio
from typing import Any
from weakref import WeakKeyDictionary

from config.v2_config import MODEL_HUB_NATIVE_BACKENDS
from core.folder_health import FolderTimeout, read_folder

from .service import BackendName, ModelHubError, ModelHubService
from .usage import USAGE_DEFAULT_WINDOW_DAYS

# What a person saves waits out a routine engine swap here. Later it holds the lock every model request needs.
_SAVES = frozenset({
    "create_source", "patch_source", "replace_credential", "reauth_source", "delete_source", "refresh_source",
    "reenable_search_source", "set_agent_sources", "reorder_agent_chains", "set_agent_mode", "set_agent_models",
    "set_agent_chain", "delete_agent_chain", "add_custom_model", "update_model_reasoning_efforts", "delete_custom_model",
    "set_hosted_tool",
})

_cli_presence_refresh_tasks: WeakKeyDictionary[
    ModelHubService,
    dict[tuple[BackendName, ...] | None, asyncio.Task[None]],
] = WeakKeyDictionary()


async def _refresh_agent_presence(
    service: ModelHubService,
    backends: tuple[BackendName, ...] | None = None,
) -> None:
    """Refresh host CLI facts without blocking the controller event loop."""

    tasks = _cli_presence_refresh_tasks.setdefault(service, {})
    current = tasks.get(backends)
    if current is not None and not current.done():
        await asyncio.shield(current)
        return

    task = _start_agent_presence_refresh(service, backends)
    await asyncio.shield(task)


async def _run_agent_presence_refresh(
    service: ModelHubService,
    backends: tuple[BackendName, ...] | None,
) -> None:
    try:
        await asyncio.to_thread(
            service.refresh_cli_presence,
            include_npm_global=True,
            backends=backends,
        )
    finally:
        current = asyncio.current_task()
        tasks = _cli_presence_refresh_tasks.get(service)
        if tasks is not None and tasks.get(backends) is current:
            tasks.pop(backends, None)
            if not tasks:
                _cli_presence_refresh_tasks.pop(service, None)


def _start_agent_presence_refresh(
    service: ModelHubService,
    backends: tuple[BackendName, ...] | None,
) -> asyncio.Task[None]:
    task = asyncio.create_task(
        _run_agent_presence_refresh(service, backends),
        name="model-hub-cli-presence-refresh",
    )
    _cli_presence_refresh_tasks.setdefault(service, {})[backends] = task
    return task


async def _refresh_payload_backend(
    service: ModelHubService,
    backend: object,
) -> None:
    if backend in MODEL_HUB_NATIVE_BACKENDS:
        await _refresh_agent_presence(service, (backend,))


async def dispatch_model_hub_rpc(
    service: ModelHubService,
    operation: str,
    payload: dict[str, Any],
) -> Any:
    if operation in _SAVES and (wait := getattr(getattr(service, "adapter", None), "wait_out_routine_swap", None)) is not None:
        await wait()
    if operation == "list_sources":
        if payload.get("include_model_health") is True:
            return await service.read_sources(include_model_health=True)
        return await service.read_sources()
    if operation == "observe_source":
        return await service.observe_source(payload.get("observation"))
    if operation == "create_source":
        return await service.create_source(payload.get("source"))
    if operation == "probe_source":
        return await service.probe_source(
            payload.get("source_id"), payload.get("probe"), language="zh" if payload.get("language") == "zh" else "en",
        )
    if operation == "patch_source":
        return await service.patch_source(payload.get("source_id"), payload.get("patch"))
    if operation == "replace_credential":
        return await service.replace_credential(
            payload.get("source_id"),
            payload.get("credential"),
        )
    if operation == "reauth_source":
        return await service.reauth_source(
            payload.get("source_id"),
            payload.get("reauth"),
        )
    if operation == "delete_source":
        return await service.delete_source(
            payload.get("source_id"),
            force=payload.get("force") is True,
            confirmed_remove_hops=payload.get("would_remove_hops"),
            confirmed_interruptions=payload.get("would_interrupt"),
        )
    if operation == "refresh_source":
        return await service.refresh_source(
            payload.get("source_id"),
            force=payload.get("force") is True,
            confirmed_remove_hops=payload.get("would_remove_hops"),
            confirmed_interruptions=payload.get("would_interrupt"),
        )
    if operation == "reenable_search_source":
        return await service.reenable_search_source(payload.get("source_id"))
    if operation == "list_agents":
        if payload.get("refresh_cli_presence") is True:
            await _refresh_agent_presence(service)
        return await service.read_agents(registered=await service.picker_registrations())
    if operation == "get_agent_sources":
        return await service.read_agent_sources(payload.get("backend"))
    if operation == "agent_model_candidates":
        service.request_inventory_refresh()
        backend = payload.get("backend")
        if backend in MODEL_HUB_NATIVE_BACKENDS:
            await _refresh_agent_presence(service, (backend,))
            if backend != "opencode":
                await service.reconcile_builtin_models((backend,))
        return await asyncio.to_thread(service.agent_model_candidates, backend, registered=await service.picker_registrations())
    if operation == "set_agent_sources":
        await _refresh_payload_backend(service, payload.get("backend"))
        return await service.set_agent_sources(
            payload.get("backend"),
            payload.get("sources"),
        )
    if operation == "reorder_agent_chains":
        await _refresh_payload_backend(service, payload.get("backend"))
        if "order" in payload:
            return await service.reorder_agent_chains(
                payload.get("backend"),
                payload.get("order"),
                force=payload.get("force") is True,
                confirmed_remove_hops=payload.get("would_remove_hops"),
                confirmed_interruptions=payload.get("would_interrupt"),
            )
        return await service.reorder_agent_chains(payload.get("backend"))
    if operation == "set_agent_mode":
        await _refresh_payload_backend(service, payload.get("backend"))
        return await service.set_agent_mode(payload.get("backend"), payload.get("mode"))
    if operation == "set_agent_models":
        await _refresh_payload_backend(service, payload.get("backend"))
        backend = payload.get("backend")
        return await service.set_agent_models(
            backend,
            payload.get("baseline"),
            payload.get("models"),
            **({"renames": payload["renames"]} if "renames" in payload else {}),
            expected_suppliers=payload.get("expected_suppliers"),
            force=payload.get("force") is True,
            confirmed_remove_hops=payload.get("would_remove_hops"),
            confirmed_interruptions=payload.get("would_interrupt"),
        )
    if operation == "models_dev_matches":
        return await asyncio.to_thread(
            service.models_dev_matches,
            payload.get("query"),
            refresh_if_stale=payload.get("refresh_if_stale") is True,
        )
    if operation == "set_agent_chain":
        return await service.set_agent_chain(
            payload.get("backend"),
            payload.get("model_id"),
            payload.get("chain"),
        )
    if operation == "delete_agent_chain":
        return await service.delete_agent_chain(
            payload.get("backend"), payload.get("model_id"), payload.get("chain"),
        )
    if operation == "preview_agent_chain":
        return await service.read_agent_chain(
            payload.get("backend"), payload.get("model_id"), preview=payload.get("chain"),
        )
    if operation == "add_custom_model":
        return await service.add_custom_model(payload.get("source_id"), payload.get("model"))
    if operation == "update_model_reasoning_efforts":
        return await service.update_model_reasoning_efforts(
            payload.get("source_id"),
            payload.get("model_id"),
            payload.get("model"),
        )
    if operation == "delete_custom_model":
        return await service.delete_custom_model(
            payload.get("source_id"),
            payload.get("model_id"),
            force=payload.get("force") is True,
            confirmed_remove_hops=payload.get("would_remove_hops"),
            confirmed_interruptions=payload.get("would_interrupt"),
        )
    if operation == "list_events":
        return service.list_events(limit=payload.get("limit", 20), before=payload.get("before"))
    if operation == "usage_summary":
        # Reads the ledger file and the config store, and takes the same lock a
        # concurrent `record()` holds across `fsync()`. On the controller loop
        # that is every turn on this machine waiting on one settings page.
        usage_kwargs = {}
        if "days" in payload:
            usage_kwargs["days"] = payload["days"]
        if "window" in payload:
            usage_kwargs["window"] = payload["window"]
        if not usage_kwargs:
            usage_kwargs["days"] = USAGE_DEFAULT_WINDOW_DAYS
        return await asyncio.to_thread(
            service.usage_summary,
            **usage_kwargs,
        )
    if operation == "quota_summary":
        return await service.quota_summary(force=payload.get("force") is True)
    if operation == "balance_summary":
        return await service.balance_summary(force=payload.get("force") is True)
    if operation == "generate_image":
        return await service.generate_image(payload)
    if operation == "hosted_tools_status":
        return await asyncio.to_thread(service.hosted_tools_status)
    if operation == "source_filter_status":
        return await asyncio.to_thread(service.source_filter_status)
    if operation == "source_filter_sessions":
        return await asyncio.to_thread(service.source_filter_sessions, payload)
    if operation == "set_source_filter":
        return await service.set_source_filter(payload)
    if operation == "set_hosted_tool":
        return await service.set_hosted_tool(payload.get("tool"), payload.get("setting"))
    if operation == "clear_hosted_refusals":
        return await service.clear_hosted_refusals(payload.get("tool"), payload.get("target"))
    if operation == "clear_service_cooldown":
        return await service.clear_service_cooldown(
            payload.get("source_id"), payload.get("service_id"), tool=payload.get("tool", "web_search"),
        )
    if operation == "clear_source_evidence":
        return await service.clear_source_evidence(payload.get("source_id"), payload.get("target"))
    if operation == "get_agent_chain":
        return await service.read_agent_chain(payload.get("backend"), payload.get("model_id"))
    if operation == "get_bot_supply":
        return await service.bot_supply()
    if operation == "get_agent_chains":
        return await service.read_agent_chains(payload.get("backend"))
    if operation == "get_opencode_public_models":
        return service.opencode_public_models()
    if operation == "probe_agent":
        return await service.probe_agent(
            payload.get("backend"),
            payload.get("model_id"),
        )
    if operation == "get_turn_provenance":
        return await service.get_turn_provenance_async(payload.get("turn_id"))
    if operation == "get_model_provenance":
        return await asyncio.to_thread(service.get_model_provenance, payload.get("backend"), payload.get("model_id"))
    if operation == "oauth_start":
        return await service.oauth_start(payload.get("oauth"))
    if operation == "oauth_status":
        return await service.oauth_status(payload.get("flow_id"))
    if operation == "oauth_submit":
        return await service.oauth_submit(payload.get("oauth"))
    if operation == "oauth_cancel":
        await service.oauth_cancel(payload.get("flow_id"))
        return None
    if operation == "migration_scan":
        # Takeover changes the journal, native files and Hub store together.
        # Only publish a scan outside that transition. One read-only worker
        # covers discovery (including resolve) and every project; a late
        # result is discarded and keeps its slot until the syscall returns.
        # The 10 s hold for the wait behind a takeover too.
        async def scan() -> dict:
            await service.look_after_the_absent()
            async with service._migration_lock:
                return await read_folder(
                    None, service.migration_scan, opaque_key=(dispatch_model_hub_rpc, operation), timeout=10,
                )

        try:
            return await asyncio.wait_for(scan(), 10)
        except (FolderTimeout, asyncio.TimeoutError):
            # An empty inventory would let the caller proceed to switch modes.
            raise ModelHubError("migration_item_conflict", status=409) from None
    if operation == "migration_apply":
        return await service.migration_apply(
            payload.get("item_ids"), payload.get("clean_api_keys", False),
        )
    if operation == "engine_job":
        return await service.adapter.engine_job(payload.get("operation_id"))
    if operation == "engine_status":
        return await service.engine_status()
    if operation in {"engine_check", "engine_update"}:
        return await service.engine_operation(update=operation == "engine_update")
    if operation == "runtime_status":
        return await service.runtime_status()
    if operation == "runtime_install":
        return await service.runtime_install()
    if operation == "runtime_ensure_dependency":
        return await service.runtime_ensure_dependency(
            force=payload.get("force") is True,
            offline=payload.get("offline") is True,
        )
    if operation == "runtime_start":
        return await service.runtime_start(automatic=payload.get("automatic") is True)
    if operation == "runtime_stop":
        return await service.runtime_stop()
    raise ModelHubError("source_not_found", status=404)
