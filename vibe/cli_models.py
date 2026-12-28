"""Model Hub CLI commands. Load the controller client only on execution."""

from __future__ import annotations

import asyncio
import base64
import json
import os
from argparse import Namespace
from pathlib import Path
from typing import Any, Optional

_LIST_HELP = "vibe models list --help"
_IMAGE_HELP = "vibe models image --help"
_PROMPT_MAX_BYTES = 64 * 1024
# File suffix to the extension of the real format; .jpeg and .jpg are one format.
_IMAGE_SUFFIXES = {"png": "png", "jpg": "jpg", "jpeg": "jpg", "webp": "webp", "gif": "gif"}
_EXAMPLE_OPTIONS = {
    "openai": ["quality", "background", "output_format", "input_fidelity"],
    "gemini": ["image_size"],
    "xai": ["resolution"],
}


def cmd_models_list(args: Namespace) -> int:
    from vibe import cli
    from vibe.cli_agent import list_agent_models

    command = ["vibe", "models", "list"]
    try:
        if args.type == "image":
            return _list_images(args, command)
        if args.agent is not None and not args.agent.strip():
            raise cli.TaskCliError("--agent requires a name", code="invalid_agent_models_target")
        cli._add_optional_arg(command, "--agent", args.agent)
        cli._add_optional_arg(command, "--backend", args.backend)
        return list_agent_models(
            args, name=args.agent, backend=args.backend or "vibey", command=command, help_command=_LIST_HELP,
        )
    except cli.TaskCliError as exc:
        if exc.code == "agent_models_unavailable":
            # The upstream catalog error can include provider diagnostics.
            exc = cli.TaskCliError("Chat models are unavailable.", code=exc.code, details=exc.details)
        cli._print_task_error(exc, help_command=_LIST_HELP)
    except Exception:
        # A failed RPC or incompatible controller must not expose transport details or a raw response.
        cli._print_task_error(
            cli.TaskCliError("Model Hub is unavailable.", code="model_hub_unavailable"), help_command=_LIST_HELP,
        )
    return 1


def _list_images(args: Namespace, command: list[str]) -> int:
    from vibe import cli

    if any(value is not None for value in (args.agent, args.backend, args.provider)):
        raise cli.TaskCliError("--agent, --backend and --provider require --type chat", code="invalid_arguments")
    page = cli._page_request_from_args(args, help_command=_LIST_HELP, default_limit=cli.MAX_PAGE_LIMIT)

    from vibe.backend_model_catalog import IMAGE_MODEL_DESCRIPTION_MAX_CHARS, image_model_family
    from vibe.model_hub_client import ModelHubRemoteService

    status = asyncio.run(ModelHubRemoteService().hosted_tools_status())
    tool = next(item for item in status["hosted_tools"]["tools"] if item["name"] == "image_generate")
    # Resolve the effective pair against the entire inventory, not just the current page or filter.
    effective = tool["effective_default"]
    configured = tool["default_model"]
    default = None
    models = []
    for row in tool["models"]:
        model_id = row["model_id"]
        identity = {"model_id": model_id, "source_id": row["source_id"], "source_name": row.get("source_name")}
        is_default = (
            effective is not None and effective["model_id"] == model_id and effective["source_id"] == row["source_id"]
        )
        if is_default:
            default = identity
        if args.model and model_id != args.model:
            continue
        description = " ".join(row.get("description", "").split())
        price = row.get("price")
        model = {
            **identity,
            "is_default": is_default,
            # Older controllers lack capability metadata; null is unknown, not unsupported.
            "params": row.get("params"),
            "size_forms": row.get("size_forms"),
            "price": {"usd": price["usd"], "basis": price["basis"]} if price is not None else None,
            "billing": row["billing"],
        }
        if examples := _EXAMPLE_OPTIONS.get(image_model_family(model_id)):
            model["example_options"] = examples
        if description and description.casefold() not in {
            model_id.casefold(), model_id[:IMAGE_MODEL_DESCRIPTION_MAX_CHARS].casefold(),
        }:
            model["description"] = description
        models.append(model)

    command.extend(["--type", "image"])
    cli._add_optional_arg(command, "--model", args.model)
    result = cli.page_sequence(models, page)
    cli._print_cli_payload(
        "image_models",
        enabled=tool["enabled"],
        default=default,
        configured_default=(
            {key: configured[key] for key in ("model_id", "source_id", "available")} if configured else None
        ),
        models=result.items,
        **cli._paginated_fields(result, command=command),
    )
    return 0


def _image_options(args: Namespace) -> dict:
    from core.handlers.model_hub.hosted_images import validate_image_options
    from vibe import cli

    def merge(pairs):
        result = {}
        for key, value in pairs:
            if key in result and json.dumps(result[key]) != json.dumps(value):
                raise cli.TaskCliError("Conflicting image options.", code="invalid_arguments")
            result[key] = value
        return result

    try:
        pairs = []
        for raw in args.options_json or ():
            options = json.loads(raw, object_pairs_hook=merge)
            if not isinstance(options, dict):
                raise ValueError
            pairs.extend(options.items())
        for option in args.option or ():
            key, sep, raw = option.partition("=")
            if not sep or not raw:
                raise cli.TaskCliError("Use --option KEY=VALUE.", code="invalid_arguments")
            try:
                value = json.loads(raw)
            except json.JSONDecodeError:
                value = raw
            pairs.append((key, value))
        return validate_image_options(merge(pairs))
    except cli.TaskCliError:
        raise
    except (ValueError, RecursionError):
        raise cli.TaskCliError(
            "Invalid image options. Use up to 16 non-reserved keys and scalar or short-list values "
            "(4096 bytes total, no URLs).", code="invalid_arguments",
        ) from None


def _out_names_directory(out: str) -> bool:
    """A trailing separator says directory, which ``Path`` would drop."""

    return out.endswith(("/", os.sep))


def _image_arguments(args: Namespace) -> dict[str, Any]:
    from core.agent_core.tools.hosted import MAX_IMAGES, MAX_IMAGE_OUTPUTS, size_form
    from core.agent_core.tools.paths import open_regular
    from core.agent_core.tools.read import ImageUnreadable, read_image
    from vibe import cli

    if str(args.n) not in {str(n) for n in range(1, MAX_IMAGE_OUTPUTS + 1)}:
        raise cli.TaskCliError("--n must be an integer from 1 to 4.", code="invalid_arguments")
    if args.size is not None and not size_form(args.size):
        raise cli.TaskCliError("Use --size WIDTHxHEIGHT or W:H.", code="invalid_arguments")
    if args.model is not None and not args.model.strip():
        raise cli.TaskCliError("--model requires an ID.", code="invalid_arguments")
    if len(args.image or ()) > MAX_IMAGES:
        raise cli.TaskCliError(f"Specify at most {MAX_IMAGES} reference images.", code="invalid_arguments")
    if args.out is not None:
        if not args.out:
            raise cli.TaskCliError("--out requires a path.", code="invalid_arguments")
        destination = Path(args.out).expanduser()
        if (int(args.n) > 1 or _out_names_directory(args.out)) and (
            destination.exists() or destination.is_symlink()
        ) and not destination.is_dir():
            raise cli.TaskCliError("--out must be a directory here.", code="invalid_arguments")
    prompt = args.prompt
    if args.prompt_file is not None:
        try:
            with os.fdopen(open_regular(os.path.expanduser(args.prompt_file)), "rb") as handle:
                raw = handle.read(_PROMPT_MAX_BYTES + 1)
                if len(raw) > _PROMPT_MAX_BYTES:
                    raise cli.TaskCliError("--prompt-file exceeds 64 KiB.", code="invalid_arguments")
                prompt = cli.cli_text.file_text(raw.removeprefix(b"\xef\xbb\xbf"), "--prompt-file")
        except cli.TaskCliError:
            raise
        except (OSError, ValueError):
            raise cli.TaskCliError("Cannot read --prompt-file as UTF-8.", code="invalid_arguments") from None
    if not prompt.strip() or len(prompt.encode()) > _PROMPT_MAX_BYTES:
        raise cli.TaskCliError("Provide a non-blank prompt of at most 64 KiB.", code="invalid_arguments")
    arguments = {"prompt": prompt, "n": int(args.n)}
    if args.model:
        arguments["model"] = args.model
    if args.size:
        arguments["size"] = args.size
    if options := _image_options(args):
        arguments["options"] = options
    if args.image:
        images = []
        for index, path in enumerate(args.image, 1):
            try:
                _, data = read_image(path, os.getcwd())
            except ImageUnreadable as exc:
                reason = {
                    "too_large": "exceeds the inline image size limit",
                    "not_image": "is not a supported image (JPEG, PNG, GIF, WebP)",
                    "unsupported": "has an unsupported image format",
                }.get(exc.kind, "is missing or unreadable")
                raise cli.TaskCliError(f"Reference image {index} {reason}.", code="image_reference_unreadable") from None
            images.append(base64.b64encode(data).decode("ascii"))
        arguments["images"] = images
    return arguments


def _save_images(images: list, *, count: int, out: str | None) -> list[dict]:
    from io import BytesIO
    from uuid import uuid4

    from PIL import Image

    from config import paths
    from config.atomic_io import write_atomic
    from vibe import cli

    extensions = {"PNG": "png", "JPEG": "jpg", "GIF": "gif", "WEBP": "webp"}
    if not isinstance(images, list) or not 1 <= len(images) <= count:
        raise cli.TaskCliError("Invalid image response.", code="provider_image_unusable")
    destination = (Path(out).expanduser() if out else paths.get_state_dir() / "media" / "generated-images").absolute()
    # Decode every image before any file is written: a bad later image must not leave earlier ones behind.
    decoded = []
    for item in images:
        try:
            data = base64.b64decode(item["data"], validate=True)
            with Image.open(BytesIO(data), formats=list(extensions)) as image:
                image.load()  # headers alone pass a truncated file: decode the pixels before publishing
                decoded.append((data, *image.size, extensions[image.format], Image.MIME[image.format]))
        except (ValueError, KeyError, TypeError, OSError, Image.DecompressionBombError):
            raise cli.TaskCliError("Invalid image response.", code="provider_image_unusable") from None
    as_directory = out is not None and (count > 1 or _out_names_directory(out) or destination.is_dir())
    files = []
    for index, (data, width, height, ext, mime) in enumerate(decoded, 1):
        if out is None:
            path = destination / f"{uuid4().hex}.{ext}"
        elif as_directory:
            path = destination / f"image-{index}.{ext}"
        else:
            path = destination
            known = destination.suffix.lower().lstrip(".")
            if known in _IMAGE_SUFFIXES and _IMAGE_SUFFIXES[known] != ext:
                # The bytes decide the name: a JPEG is never saved as .png.
                path = destination.with_suffix(f".{ext}")
        try:
            write_atomic(path, data)
        except OSError:
            raise cli.TaskCliError("Cannot save generated image.", code="image_write_failed") from None
        files.append({"path": str(path), "mime_type": mime, "width": width, "height": height, "bytes": len(data)})
    return files


def cmd_models_image(args: Namespace) -> int:
    from core.agent_core.messages import COST_BASES, SOURCE_BILLINGS
    from core.handlers.model_hub import ModelHubError
    from core.handlers.model_hub.events import bounded_diagnostic_detail, redact_untrusted_text
    from core.handlers.model_hub.hosted_executor import FAILURE_CODES
    from vibe import cli
    from vibe.model_hub_client import ModelHubRemoteService

    try:
        arguments = _image_arguments(args)
        answer = asyncio.run(ModelHubRemoteService().generate_image(arguments))
        record = answer["record"]
        if record["status"] != "completed":
            code = record.get("error_code")
            if code not in (*FAILURE_CODES.values(), "image_param_unsupported", "image_model_unavailable"):
                raise ValueError
            message = bounded_diagnostic_detail(record["error"])
            raise cli.TaskCliError(message or "Image generation failed.", code=code)
        execution = answer["execution"]
        cost = execution.get("cost") or {}
        usd, basis, billing = cost.get("usd"), cost.get("basis"), execution["executor_billing"]
        if billing not in SOURCE_BILLINGS or (basis is not None and basis not in COST_BASES):
            raise ValueError
        if usd is not None and type(usd) not in (int, float):
            raise ValueError
        revised = (answer.get("generation") or {}).get("revised_prompt")
        cli._print_cli_payload(
            "generated_images",
            model_id=redact_untrusted_text(execution["executor_origin"]["model"]),
            source_id=redact_untrusted_text(execution["executor_source_id"]),
            source_name=redact_untrusted_text(execution["executor_source_name"]),
            revised_prompt=redact_untrusted_text(revised) if revised else None,
            cost={"usd": usd, "basis": basis, "billing": billing},
            files=_save_images(answer["images"], count=arguments["n"], out=args.out),
        )
        return 0
    except cli.TaskCliError as exc:
        cli._print_task_error(exc, help_command=_IMAGE_HELP)
    except ModelHubError as exc:
        messages = {
            "tool_not_enabled": "Image generation is disabled.",
            "feature_disabled": "Model Hub is disabled.",
            "image_model_unavailable": "No matching image model. Run 'vibe models list --type image'.",
            "invalid_request_error": "Invalid image arguments.",
        }
        code = exc.code if exc.code in messages else "model_hub_unavailable"
        cli._print_task_error(cli.TaskCliError(messages.get(code, "Model Hub is unavailable."), code=code),
                              help_command=_IMAGE_HELP)
    except Exception:
        cli._print_task_error(
            cli.TaskCliError("Model Hub is unavailable.", code="model_hub_unavailable"), help_command=_IMAGE_HELP,
        )
    return 1


def cmd_models_read(args: Namespace) -> int:
    from vibe import cli

    name = args.models_command
    help_command = f"vibe models {name} --help"
    try:
        from vibe.model_hub_client import ModelHubRemoteService

        read = {
            "sources": _sources, "routes": _routes, "tools": _tools,
            "quota": _quota, "usage": _usage, "status": _status,
        }[name]
        result = read(ModelHubRemoteService(), args)
        cli._print_cli_payload(f"model_hub_{name}", **result)
        return 0
    except cli.TaskCliError as exc:
        cli._print_task_error(exc, help_command=help_command)
    except Exception:
        # Neither an upstream error nor a malformed success is a public diagnostic.
        cli._print_task_error(
            cli.TaskCliError("Model Hub is unavailable.", code="model_hub_unavailable"), help_command=help_command,
        )
    return 1


def _fields(row: dict, *keys: str) -> dict:
    """Only named scalar leaves. Never pass a controller object through by reference."""
    from core.handlers.model_hub.events import redact_untrusted_text

    output = {}
    for key in keys:
        if key not in row:
            continue
        value = row[key]
        if isinstance(value, str):
            # Even display names and model ids can be supplied by a provider or pasted by a user.
            output[key] = redact_untrusted_text(value)
        elif value is None or isinstance(value, (bool, int, float)):
            output[key] = value
    return output


def _order(ids: list | None) -> list[str] | None:
    from core.handlers.model_hub.events import redact_untrusted_text

    if ids is None:
        return None
    if not isinstance(ids, list) or not all(isinstance(item, str) for item in ids):
        raise ValueError("Invalid source order")
    return [redact_untrusted_text(item) for item in ids]


def _health(row: dict) -> dict:
    from core.handlers.model_hub.events import SOURCE_DETAIL_EVENT_REASONS

    state = _fields(row, "status", "retry_at")
    if row.get("detail_key") in SOURCE_DETAIL_EVENT_REASONS:
        state["detail_key"] = row["detail_key"]
    return state


def _source(row: dict) -> dict:
    models = row["models"]
    source = _fields(row, "id", "display_name", "kind", "vendor", "protocol", "supply_channel", "billing",
                     "enabled", "trial_pending", "last_discovered_at")
    source["verification_pending"] = bool(row.get("verification_pending"))
    source["state"] = _health(row["state"])
    source["model_count"] = sum(not model.get("retired") for model in models)
    # Missing on older controllers is unknown, not a clean bill of health.
    source["model_issues"] = [
        {**_fields(issue, "model_id"), **_health(issue)} for issue in row["model_issues"]
    ] if "model_issues" in row else None
    return source


def _sources(service, args: Namespace) -> dict:
    from vibe import cli

    page = cli._page_request_from_args(args, help_command="vibe models sources --help", default_limit=cli.MAX_PAGE_LIMIT)
    rows = service.list_sources(include_model_health=True)
    if args.source is not None:
        rows = [row for row in rows if row["id"] == args.source]
    result = cli.page_sequence(rows, page)
    command = ["vibe", "models", "sources"]
    cli._add_optional_arg(command, "--source", args.source)
    return {"sources": [_source(row) for row in result.items], **cli._paginated_fields(result, command=command)}


def _chain(row: dict) -> dict:
    from core.handlers.model_hub.events import SOURCE_DETAIL_EVENT_REASONS

    chain = _fields(row, "model_id", "route_origin", "supply_state")
    current = row.get("current")
    chain["current"] = _fields(current, "source_id", "model_id") if current else None
    override = row.get("manual_override")
    if override:
        chain["manual_override"] = {
            **_fields(override, "cache_ttl"),
            "hops": [_fields(hop, "source_id", "model_id") for hop in override["hops"]],
        }
    chain["chain"] = []
    for hop in row["chain"]:
        item = _fields(hop, "source_id", "model_id", "channel", "health", "runnable", "recovery", "retry_at")
        reason = hop.get("reason")
        if reason in SOURCE_DETAIL_EVENT_REASONS or reason in (
            "native_cli_unavailable", "models.source.backoff.connection_failed", "source_missing", "model_unsupported",
        ):
            item["reason"] = reason
        chain["chain"].append(item)
    return chain


def _routes(service, args: Namespace) -> dict:
    from core.vibe_agents import VibeAgentAccessError
    from vibe import cli

    backend = args.backend or "vibey"
    agent = None
    if args.agent is not None:
        if not args.agent.strip():
            raise cli.TaskCliError("--agent requires a name", code="invalid_agent_models_target")
        try:
            agent = cli._agent_store(read_only=True).require_accessible(args.agent)
        except VibeAgentAccessError:
            raise cli.TaskCliError("Agent access denied.", code="agent_access_forbidden") from None
        except ValueError:
            raise cli.TaskCliError("Agent not found.", code="agent_not_found") from None
        backend = agent.backend
    # Antigravity is direct-only and has no ModelHubAgentSupplyConfig row.
    supply = {"mode": "direct"} if backend == "antigravity" else service.get_agent_sources(backend)
    target = _fields({"agent": agent.name if agent else None, "backend": backend}, "agent", "backend")
    if supply["mode"] == "direct":
        return {**target, "mode": "direct", "source_order": None, "chains": []}
    if supply["mode"] != "hub":
        raise ValueError("Unknown routing mode")
    # The saved routes map alone omits automatic chains and live hop health.
    return {
        **target, "mode": "hub", "source_order": _order(supply["sources"]["order"]),
        "chains": [_chain(row) for row in service.agent_chains(backend)
                   if args.model is None or row["model_id"] == args.model],
    }


def _tool(row: dict) -> dict:
    tool = _fields(row, "name", "enabled", "prefer_native")
    for key in ("service_order", "executor_order", "effective_order"):
        if key in row:
            tool[key] = _order(row[key])
    for key in ("default_model", "effective_default"):
        if key in row:
            tool[key] = _fields(row[key], "source_id", "model_id", "available") if row[key] else None
    if "executor_candidates" in row:
        candidates = []
        for candidate in row["executor_candidates"]:
            item = _fields(candidate, "kind", "source_id", "model_id", "trial_pending", "cooldown_until")
            if "state" in candidate:
                item["state"] = _health(candidate["state"])
            if "settings" in candidate:
                item["settings"] = _fields(candidate["settings"], "enabled", "results")
            candidates.append(item)
        tool["executor_candidates"] = candidates
    status = row["status"]
    latest = status.get("latest_ok")
    # A refusal's reason comes from provider evidence. Report the affected pair and aspect, not the text.
    tool["status"] = {
        "latest_ok": _fields(latest, "source_id", "model_id", "mode", "at") if latest else None,
        "refused": [_fields(item, "source_id", "model_id", "aspect", "at") for item in status["refused"]],
        "verified": [_fields(item, "source_id", "model_id", "mode", "at") for item in status.get("verified", [])],
    }
    return tool


def _tools(service, args: Namespace) -> dict:
    rows = asyncio.run(service.hosted_tools_status())["hosted_tools"]["tools"]
    from vibe import cli

    return {"tools": [_tool(row) for row in rows if row["name"] in cli.MODEL_HUB_TOOL_NAMES
                      and (args.tool is None or row["name"] == args.tool)]}


def _quota(service, args: Namespace) -> dict:
    summary = asyncio.run(service.quota_summary(force=args.refresh))
    sources = []
    for row in summary["sources"]:
        if args.source is not None and row["source_id"] != args.source:
            continue
        source = _fields(row, "source_id", "vendor", "display_name", "plan", "fetched_at", "state")
        source["windows"] = [
            _fields(window, "id", "kind", "scope_model", "used_pct", "window_seconds", "resets_at")
            for window in row["windows"]
        ]
        sources.append(source)
    quota = _fields(summary, "refresh_interval_seconds")
    quota["sources"] = sources
    if "pending" in summary:
        pending = set(summary["pending"])
        quota["pending"] = [source["source_id"] for source in sources if source["source_id"] in pending]
    return {"quota": quota, "balances": _balances(service, args)}


def _balances(service, args: Namespace) -> Optional[list]:
    """Each account's balance or limits; None when Model Hub cannot tell. Never asks a provider early."""

    try:
        accounts = asyncio.run(service.balance_summary())["accounts"]
    except Exception:  # noqa: BLE001 - the quota above still stands
        return None
    rows = []
    for account in accounts:
        sources = [
            {**_fields(source, "source_id", "vendor", "display_name", "state", "fetched_at", "basis", "expires_at",
                       "currency", "today_spend", "month_spend"),
             "limits": [_fields(limit, "period", "limit", "used", "remaining", "used_pct", "resets_at")
                        for limit in source["limits"]]}
            for source in account["sources"]
        ]
        if args.source is not None and all(source["source_id"] != args.source for source in sources):
            continue
        rows.append({
            **_fields(account, "id", "kind", "state", "fetched_at"),
            "balances": [
                {**_fields(balance, "currency", "amount", "topped_up", "granted", "daily_fall", "days_left", "state",
                           "fetched_at"),
                 "source_ids": [str(source_id) for source_id in balance["source_ids"]]}
                for balance in account["balances"]
            ],
            "sources": sources,
        })
    return rows


_COUNTERS = (
    "requests", "token_reports", "input_tokens", "cached_input_tokens", "output_tokens", "fast_requests",
    "cache_write_input_tokens", "cache_write_1h_input_tokens", "cache_write_30m_input_tokens",
    "cache_write_12h_input_tokens", "cache_write_uncaptured_reports", "cache_write_ttl_uncaptured_reports",
    "api_cost_usd", "api_cost_lower_bound", "excluded_tokens", "service_reported_usd", "excluded_service_requests",
)


def _usage(service, args: Namespace) -> dict:
    from core.handlers.model_hub.usage import USAGE_DEFAULT_WINDOW_DAYS, USAGE_WINDOW_KEYS
    from vibe import cli

    if args.window:
        if len(set(args.window)) != 1 or args.window[0] not in USAGE_WINDOW_KEYS:
            raise cli.TaskCliError("Invalid usage window.", code="invalid_arguments")
        summary = asyncio.run(service.usage_summary(window=args.window[0]))
    else:
        # As in GET /api/models/usage, a missing or malformed legacy days parameter uses the default.
        try:
            days = int(args.days or USAGE_DEFAULT_WINDOW_DAYS)
        except ValueError:
            days = USAGE_DEFAULT_WINDOW_DAYS
        summary = asyncio.run(service.usage_summary(days=days))
    usage = _fields(summary, "window_days", "window_key", "from_day", "to_day", "from_at", "to_at", "granularity")
    usage["totals"] = _fields(summary["totals"], *_COUNTERS)
    usage["pricing"] = _fields(summary.get("pricing", {}), "currency", "price_table_date", "service_price_date", "pending")
    usage["sources"] = [
        {**_fields(row, "source_id", "last_metered_at", *_COUNTERS),
         "models": [_fields(model, "model_id", "priced", *_COUNTERS) for model in row["models"]]}
        for row in summary["sources"]
    ]
    usage["services"] = [
        _fields(row, "source_id", "service_id", "tool", "requests", "billable_requests", "uncertain_requests",
                "reported_requests", "reported_usd", "api_cost_usd", "api_cost_lower_bound", "priced")
        for row in summary.get("services", [])
    ]
    return {"usage": usage}


def _status(service, args: Namespace) -> dict:
    from core.handlers.model_hub.events import EVENT_REASON_AUTHORITY
    from vibe import cli

    if args.events_limit < 1:
        raise cli.TaskCliError("--events-limit must be positive.", code="invalid_arguments")
    limit = min(args.events_limit, 100)
    engine = asyncio.run(service.engine_status())
    runtime = asyncio.run(service.runtime_status())
    events = []
    for row in service.list_events(limit=limit)[:limit]:
        event = _fields(row, "id", "ts", "kind", "agent", "model_id", "from_source", "to_source", "severity")
        if row.get("reason") in EVENT_REASON_AUTHORITY:
            event["reason"] = row["reason"]
        events.append(event)
    return {
        "engine": _fields(engine, "state", "update_state", "active_release", "default_release", "available_release",
                          "min_avibe_version", "auto_update", "last_checked_at"),
        "runtime": {
            **_fields(runtime, "enabled", "host_platform", "committed_release", "running_release"),
            "status": _fields(runtime["status"], "installed_version", "verified", "health", "last_check"),
        },
        "events": events,
    }
