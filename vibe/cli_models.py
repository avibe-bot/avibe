"""Read-only Model Hub CLI commands. Load the controller client only on execution."""

from __future__ import annotations

import asyncio
from argparse import Namespace

_LIST_HELP = "vibe models list --help"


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

    from vibe.backend_model_catalog import IMAGE_MODEL_DESCRIPTION_MAX_CHARS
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
