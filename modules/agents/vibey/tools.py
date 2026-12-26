"""Vibey's tools: Pi's coding tools over a Watch-backed job host (C-7).

``ToolSuite`` is the adapter's whole dependency on ``core.agent_core.tools``:
the job host, the tools built over the loop's tracking wrapper (``Agent.jobs``,
so an abort kills foreground commands), the bash renderer recovery uses for open
calls (``recovery.md`` T2), the foreground wait a Turn continued after a restart
gives a surviving job, the lookup from a call instance to its job, and job
pruning.

The job host lives in Watch's ``agent_jobs_dir()``, where ``vibe stop`` and the
job-Watch sweep look, and hands a job over through Watch's own
``hand_over_job``: adopt-or-create the once Watch with target kind ``job``,
keyed by ``job_id`` (J6). Raising means no Watch owns the job; ``bash`` then
keeps the command in the foreground.
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from typing import Any, AsyncIterator, Awaitable, Callable, Mapping, Optional, Sequence

import httpx

from config import v2_config
from core.agent_core.agent.recovery import RecoveryRenderer
from core.agent_core.ai._common import CONNECT_TIMEOUT_S, auth_headers, join_endpoint_url
from core.agent_core.ai.hosted import failure, record_text
from core.agent_core.ai.provider import ModelEndpoint
from core.agent_core.messages import (
    HostedFallback,
    HostedRecord,
    HostedResult,
    TextBlock,
    ToolResultMessage,
    WebFetchRecord,
    message_from_dict,
)
from core.agent_core.tools.base import CallInstance, JobHost, JobStatus, Tool, ToolContext, ToolResult, ToolSpec
from core.agent_core.tools.hosted import hosted_tool_spec
from core.agent_core.tools.jobs import PrunePass
from core.agent_core.tools.shell import default_shell
from modules.agents.vibey.models import HubModelRouter

ImageSink = Callable[[bytes, str, str], Awaitable[str]]
#: Whether a job's tool call has a durable ``tool_result`` (the adapter's half of J5).
CallSettled = Callable[[Mapping[str, Any]], bool]
#: An hourly pass has headroom over 20,000 arrivals/day, even with young entries in the worklist.
_JOB_PRUNE_BATCH = 4096
_JOB_PRUNE_DISCOVERY_S = 5


@dataclass(frozen=True)
class ToolSuite:
    jobs: JobHost
    create_tools: Callable[[JobHost, Optional[ImageSink]], Sequence[Tool]]
    render_recovered: RecoveryRenderer
    #: The job a call instance started, if any.
    find_job: Callable[[CallInstance], Optional[str]]
    prune: Optional[Callable[[CallSettled, PrunePass], Awaitable[list[str]]]] = None
    #: ``(call, job_id, stop)``: a surviving job settled as its live call would, from its launch, or until
    #: ``stop``: its status and Watch (``settle_in_foreground``); ``None`` hands a running job over at once.
    wait_recovered: Optional[Callable[[Any, str, asyncio.Event, float | None], Awaitable[tuple[JobStatus, Optional[str]]]]] = None
    #: The shell commands run in, as the environment block names it (C-7 tools.md section 8).
    shell: str = field(default_factory=lambda: default_shell().describe())
    #: Only the post-readiness recovery worker may enumerate the old job layout.
    find_legacy_jobs: Optional[Callable[[set[CallInstance]], AsyncIterator[tuple[CallInstance, Optional[str]]]]] = None


#: The hand-over route for a job (``hand_over_job``'s keywords), from its owning Turn.
HandOverRoute = Callable[[Mapping[str, Any]], Mapping[str, Any]]


def local_tool_suite(jobs_dir: Optional[str] = None, *, route: Optional[HandOverRoute] = None) -> ToolSuite:
    """Pi's ``read``, ``write``, ``edit``, and ``bash`` over the ``pipe`` job host.

    Every path that creates a job Watch (``watch=true``, the foreground-window hand-over,
    and T2 recovery) goes through the host's ``on_hand_over``, which takes the Watch's
    Agent and authorization from ``route``: the job's owning Turn. ``bash`` and the
    recovered wait use the same default foreground window.
    """
    from core.agent_core.tools.bash import recovered_result, settle_in_foreground
    from core.agent_core.tools.coding import create_coding_tools
    from core.agent_core.tools.jobs import LocalJobHost
    from core.watches import agent_jobs_dir
    from storage.background import SQLiteBackgroundTaskStore

    async def hand_over(meta: Mapping[str, Any]) -> str:
        import core.watches as watches
        from core.vibe_agents import VibeAgentAccessError
        from storage.resource_access_service import ResourceAccessError

        owner = dict(await asyncio.to_thread(route, meta)) if route is not None else {}
        try:
            return await watches.hand_over_job(meta, **owner)
        except (ResourceAccessError, VibeAgentAccessError, ValueError):
            # The Turn's principal may not create this Watch (no Harness edit right, or
            # no access to the Agent): the Watch still owns the job, and its follow-up
            # stays denied.
            fallback = {key: value for key, value in owner.items() if key != "user_context"}
            return await watches.hand_over_job(meta, **fallback, unverifiable_remote=True)

    host = LocalJobHost(str(jobs_dir or agent_jobs_dir()), on_hand_over=hand_over)

    def create_tools(jobs: JobHost, image_sink: Optional[ImageSink]) -> Sequence[Tool]:
        return create_coding_tools(jobs, image_sink=image_sink, shell=host.shell)

    async def render(call: Any, job_id: str, status: Any, watch_id: Optional[str]) -> Any:
        return await recovered_result(host, job_id, status, watch_id, explicit_watch=(call.arguments or {}).get('watch') is True)

    async def wait_recovered(call: Any, job_id: str, stop: asyncio.Event, person_at: float | None):
        return await settle_in_foreground(host, call, job_id, stop=stop, person_at=person_at)

    async def prune(call_settled: CallSettled, report: PrunePass) -> list[str]:
        # Discover a worklist only once per rotation, in bounded off-loop pages. If discovery does
        # not finish in this window, pick up the scanner at the next hourly pass.
        clock = asyncio.get_running_loop().time
        deadline = clock() + _JOB_PRUNE_DISCOVERY_S
        while not await asyncio.to_thread(host.prepare_prune):
            if clock() >= deadline:
                report.stop = "discovery_time_cap"
                return []
            await asyncio.sleep(0.01)

        def remove() -> list[str]:
            # J5: keep each job until it has both a durable result and no unreleased Watch.
            watches = SQLiteBackgroundTaskStore()
            return host.prune(
                call_settled, max_jobs=_JOB_PRUNE_BATCH, unsettled_watches=watches.unsettled_job_watches, report=report,
            )

        return await asyncio.to_thread(remove)

    return ToolSuite(
        jobs=host,
        create_tools=create_tools,
        render_recovered=render,
        find_job=host.find_job,
        find_legacy_jobs=host.find_legacy_jobs,
        prune=prune,
        shell=host.shell.describe(),
        wait_recovered=wait_recovered,
    )


@dataclass(frozen=True)
class HostedTool:
    """One search tool of the Turn (``vibey-hosted-tools.md`` §3.4, §4.1), with one name and schema in both modes.

    On a hop whose route for it is native, the adapter sends the provider's declaration in its spec's place and the
    provider runs the call. A call that reaches ``execute`` is proxied: the gateway runs it on its executor chain,
    which it resolves from the live Turn the request names (§6). The gateway writes the record; this tool writes the
    text the model reads, with the same function that renders a replayed call.
    """

    # Proxied search and fetch calls are read-only and have per-call records, so
    # neighbouring calls from one response may share the loop's concurrent group.
    concurrent = True

    spec: ToolSpec
    #: The hop the Turn runs on now: where the executor endpoint lives, and the token and headers that authorize the
    #: call. A re-resolve can move the Turn to another Source, and the gateway answers only the hop it now holds.
    route: Callable[[], ModelEndpoint] = field(repr=False)
    client: Optional[httpx.AsyncClient] = field(default=None, repr=False)
    speaks_by_send: bool = False

    async def execute(self, arguments: Mapping[str, Any], ctx: ToolContext) -> ToolResult:
        del ctx
        endpoint = self.route()
        hosted = await _gateway_call(endpoint, self.client, self.spec.name, dict(arguments))
        route = endpoint.hosted_tools.get(self.spec.name)
        if route is not None and route.refused and endpoint.source_id:
            # The hop's own Source would run the tool but refused it, so this call is a fallback from it (C-6
            # ``refused``): the card and the IM line say so.
            hosted = replace(hosted, fallback_from=HostedFallback(endpoint.source_id))
        elif route is not None and route.route_switch is not None:
            hosted = replace(hosted, route_switch=route.route_switch)
        query = arguments.get("query")
        return _result(
            self.spec.name, hosted, query=query if isinstance(query, str) else None, speaks_by_send=self.speaks_by_send,
        )


def _result(
    tool: str, hosted: HostedResult, *, query: Optional[str], speaks_by_send: bool = False,
) -> ToolResult:
    """A hosted call's result: its record, and the text the model reads, rendered as a replayed call's is."""

    text = record_text(tool, hosted.record, query=query, speaks_by_send=speaks_by_send)
    failed = hosted.record.status in ("failed", "incomplete")
    details = {"hosted_route_switch": hosted.route_switch} if hosted.route_switch is not None else {}
    return ToolResult(content=(TextBlock(text),), is_error=failed, hosted=hosted, details=details)


async def _gateway_call(
    endpoint: ModelEndpoint, client: Optional[httpx.AsyncClient], tool: str, arguments: Mapping[str, Any]
) -> HostedResult:
    """Run a search or fetch on the gateway's executor endpoint (§6)."""

    def failed(reason: str, code: str) -> HostedResult:
        if tool == "web_fetch":
            # A transport/admission failure still has a portable fetch record;
            # it claims no executor, network attempt or cost.
            requested = arguments.get("url")
            record = WebFetchRecord(
                status="failed", requested_url=requested if isinstance(requested, str) and len(requested) <= 8192 else "",
                content="", size_bytes=0, retrieved_at=datetime.now(timezone.utc).isoformat(),
                error=reason, error_code=code,
            )
            return HostedResult(record=record)
        error, error_code = failure(reason, code)
        return HostedResult(record=HostedRecord(status="failed", error=error, error_code=error_code))

    url = join_endpoint_url(endpoint.base_url, f"/hosted-tools/{tool}")
    content = await asyncio.to_thread(json.dumps, {"arguments": dict(arguments)})
    headers = {**auth_headers(endpoint, provider="openai", gateway=True), "content-type": "application/json"}
    # The gateway bounds the call; only connecting is bounded here.
    timeout = httpx.Timeout(None, connect=CONNECT_TIMEOUT_S)
    try:
        if client is not None:
            response = await client.post(url, content=content, headers=headers, timeout=timeout)
        else:
            # The Model Hub gateway is loopback: an environment or system proxy must never carry it.
            async with httpx.AsyncClient(timeout=timeout, trust_env=False) as own:
                response = await own.post(url, content=content, headers=headers)
    except httpx.HTTPError as error:
        return failed(f"the gateway could not run the call ({type(error).__name__})", "gateway_unreachable")
    if response.status_code != 200:
        reason = f"the gateway refused the call (HTTP {response.status_code} {_error_code(response)})"
        return failed(reason, "gateway_refused")
    try:
        return _hosted_result(tool, await asyncio.to_thread(response.json))
    except (TypeError, ValueError):
        return failed("the gateway answered with no hosted result", "gateway_no_result")


def _error_code(response: httpx.Response) -> str:
    try:
        error = response.json().get("error")
    except (TypeError, ValueError, AttributeError):
        return ""
    code = error.get("code") or error.get("type") if isinstance(error, Mapping) else None
    return code if isinstance(code, str) else ""


def _hosted_result(tool: str, body: Any) -> HostedResult:
    """The executor's answer, read with the transcript's own reader for ``ToolResultMessage.hosted``."""

    if not isinstance(body, Mapping) or not isinstance(body.get("record"), Mapping):
        raise ValueError("no hosted record")
    hosted = {key: body[key] for key in ("record", "execution") if key in body}
    content = []
    if tool == "web_fetch":
        from core.agent_core.web_fetch import fetch_record_from_dict, frame_fetch_record

        # The gateway owns normalization/cutting. Build the ordinary content
        # from that exact bounded record before C-1 validates both together.
        content = [{"type": "text", "text": frame_fetch_record(fetch_record_from_dict(hosted["record"]))}]
    message = message_from_dict(
        {
            "role": "tool_result",
            "tool_call_id": "proxied",
            "tool_name": tool,
            "content": content,
            "is_error": body["record"].get("status") in ("failed", "incomplete"),
            "hosted": hosted,
        }
    )
    if not isinstance(message, ToolResultMessage) or message.hosted is None:
        raise ValueError("no hosted result")
    return message.hosted


def hosted_tools(
    router: HubModelRouter,
    client: Optional[httpx.AsyncClient] = None,
    *,
    speaks_by_send: bool = False,
) -> tuple[Tool, ...]:
    """Freeze search and fetch declarations in Model Hub order; execute on the current hop."""

    if router.preflight is None:
        return ()
    frozen = router.preflight.endpoint

    def route() -> ModelEndpoint:
        return router.current.endpoint

    return tuple(
        HostedTool(hosted_tool_spec(name), route, client, speaks_by_send=speaks_by_send)
        for name in frozen.hosted_tools if name != "web_fetch" or v2_config.WEB_FETCH_ACTIVE
    )
