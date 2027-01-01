"""Antigravity agent backend adapter over stdio ACP."""

from __future__ import annotations

import asyncio
import logging
import os
import time
import uuid
import weakref
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from collections.abc import Awaitable
from typing import Any, Callable

from core.agent_input import AgentInputMetadata
from core.agent_output import (
    Narration,
    Notice,
    TurnEnd,
    TurnOutcome,
    emit_output,
)
from core.agent_path import prepend_managed_tools_to_path
from core.backend_failure import emit_backend_failure
from core.caller_context import (
    AVIBE_NATIVE_SESSION_ID_ENV,
    CALLER_CONTEXT_ENV_NAMES,
)
from core.managed_skills import (
    managed_skill_environment,
    managed_skill_project_base,
)
from core.message_output import process_ended, terminal_output_for
from core.native_dispatch_phase import (
    mark_backend_dispatch_attempted,
    mark_prewrite_input_retired,
    mark_prewrite_recovery_required,
)
from core.processing_indicator import STOPPED_REACTION_EMOJI
from core.reply_enhancer import strip_cut_controls
from core.runtime_activation import RuntimeActivationIdentity
from core.seen import taken_into_the_turn
from core.services.agent_steering import (
    ActiveSteerTarget,
    SteerOutcome,
    SteerReconcileRequest,
    SteerRequest,
    SteerResult,
    result as steer_result,
)
from core.services.session_fork import (
    FORK_HANDOFF_MODE_NATIVE,
    FORK_HANDOFF_MODE_SUMMARY,
    build_fork_summary_handoff_text,
    can_use_native_tip_fork,
    clear_pending_fork_handoff,
    pending_native_fork,
    pending_summary_fork_handoff_for_session,
    record_fork_handoff_mode,
)
from core.session_titles import persist_and_publish_session_title
from core.system_prompt_injection import (
    build_system_prompt_injection,
    native_prompt_folder,
    get_enabled_agents_for_prompt,
)
from modules.agents.acp import (
    ACP_AUTH_REQUIRED,
    JSONRPC_METHOD_NOT_FOUND,
    AcpClient,
    AcpConfigOptionUpdate,
    AcpMessageChunkUpdate,
    AcpRpcError,
    AcpSessionInfoUpdate,
    AcpThoughtChunkUpdate,
    AcpToolCallUpdate,
    AcpTransportError,
    AcpUsageUpdate,
    parse_session_update,
)
from modules.agents.acp.runtime_base import AcpRuntimeBase
from modules.agents.acp.permissions import managed_permission_response
from modules.agents.antigravity.auth import (
    agy_version_at_least,
    antigravity_acp_command,
    authenticate_antigravity_client,
    build_antigravity_auth_env,
    is_antigravity_verification_required_reply,
    normalize_antigravity_auth_mode,
    resolve_antigravity_cli_path as resolve_antigravity_cli_path,
)
from modules.agents.antigravity.models import (
    AntigravityModelSelectionError,
    AppliedModelConfig,
    apply_model_and_effort,
    extract_current_model_and_effort,
    extract_initial_default_effort,
    has_model_config_option,
    observation_scope,
    record_antigravity_live_models,
    resolve_requested_model_and_effort,
)
from modules.agents.antigravity.rules import render_session_rules
from modules.agents.base import (
    AgentRequest,
)
from storage import agent_session_rows
from vibe.desktop_backends import desktop_backend_subprocess_environment
from vibe.i18n import t as i18n_t

logger = logging.getLogger(__name__)

# The agy CLI reports a failed Cascade step as one agent_message_chunk framed
# exactly "\n⚠ <message>\n", then ends the turn with end_turn. The frame alone
# is not a failure marker, so the message must also carry a known error phrase.
_CLI_ERROR_STEP_PREFIX = "\n\u26a0 "
_CLI_ERROR_STEP_PHRASES = (
    "Third-party quota reached",  # observed live (third-party model quota)
    "Individual quota reached",  # observed in native ERROR_MESSAGE steps (Gemini quota, 429 QUOTA_EXHAUSTED)
    "You have exhausted your quota on this model",  # agy binary + official changelog
    "Your AI credits balance is too low to continue",  # agy binary + official changelog
    "prepaid balance is insufficient",  # agy binary + official changelog (Enterprise wallet)
    "User location is not supported",  # observed in native ERROR_MESSAGE steps
    "This service has been disabled in this account",  # observed live (account disabled / ToS)
    "Agent execution terminated due to error.",  # agy generic fallback
)


def _cli_error_step_message(chunks: Sequence[str]) -> str | None:
    """Return the message of a trailing known CLI error-step chunk, else None."""
    if not chunks:
        return None
    last = chunks[-1]
    if not (last.startswith(_CLI_ERROR_STEP_PREFIX) and last.endswith("\n")):
        return None
    message = last[len(_CLI_ERROR_STEP_PREFIX):-1].strip()
    if not any(phrase in message for phrase in _CLI_ERROR_STEP_PHRASES):
        return None
    return message


_CLIENT_INFO = {"name": "avibe", "version": "1.0.0"}
_STOP_CANCEL_GRACE_SECONDS = 3.0
_STEER_RECEIPT_TIMEOUT_SECONDS = 1.0
_CATALOG_REFRESH_TIMEOUT_SECONDS = 15.0
_MAX_STEER_ATTEMPTS = 512
_LIVE_CONFIG_FIELDS = frozenset({"idle_timeout_seconds", "auto_update"})
_SELECTION_METADATA_KEY = "antigravity_selection"
_MAX_CACHED_SELECTION_STATES = 512
class AntigravityResumeUnavailableError(RuntimeError):
    """A stored Antigravity native session cannot be resumed; no empty conversation is started instead, which would
    lose the context in silence. ``copy_key``: what the person reads where Antigravity itself refused. Its own
    words name internal calls: they go to the log, never into a chat, a Run's error or a letter."""

    def __init__(self, native_session_id: str, detail: str, copy_key: str | None = None) -> None:
        self.native_session_id = native_session_id
        self.copy_key = copy_key
        super().__init__(detail)


class AntigravityCapabilityError(RuntimeError):
    """Raised when the Antigravity ACP peer lacks a capability Avibe requires."""

    def __init__(self, capability: str, message: str) -> None:
        self.capability = capability
        super().__init__(message)


async def _conversation_gone(launch_env: Mapping[str, str], native_session_id: str) -> bool:
    """Whether the home this start used surely holds the conversation no more. Not known is never "gone"."""
    from core.folder_health import FolderTimeout, read_folder

    home = launch_env.get("USERPROFILE" if os.name == "nt" else "HOME")
    if not home:
        return False
    folder = Path(home) / ".gemini" / "antigravity-cli" / "conversations"

    def look() -> bool:
        os.stat(folder)  # Without its folder Antigravity may keep them elsewhere.
        try:
            os.stat(folder / f"{native_session_id}.db")
        except FileNotFoundError:
            return True
        return False

    try:
        return await read_folder(folder, look)
    except (FolderTimeout, OSError):
        return False


def _config_cli_path(config: Any) -> str:
    cli_path = getattr(config, "cli_path", None) or getattr(config, "binary", None) or "agy"
    text = str(cli_path).strip()
    return text or "agy"


def _config_str(config: Any, field_name: str) -> str:
    value = getattr(config, field_name, None)
    return str(value).strip() if value is not None else ""


def build_antigravity_env(
    antigravity_config: Any,
    *,
    cli_path: str = "agy",
    base_env: Mapping[str, str] | None = None,
    working_dir: str | None = None,
    caller_env: Mapping[str, str] | None = None,
    managed_skills_env: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Build the subprocess environment for an Avibe-managed ``agy acp`` child."""
    source = os.environ if base_env is None else base_env
    env = {k: v for k, v in source.items() if k not in CALLER_CONTEXT_ENV_NAMES}

    desktop_env = desktop_backend_subprocess_environment("antigravity", cli_path, env)
    if desktop_env is not None:
        env = desktop_env

    prepend_managed_tools_to_path(env, base_env=env, working_dir=working_dir)

    if managed_skills_env:
        env.update(managed_skills_env)

    if caller_env:
        env.update(caller_env)

    env = build_antigravity_auth_env(antigravity_config, base_env=env)
    return env


def _launch_config_snapshot(config: Any) -> dict[str, Any]:
    if config is None:
        return {}
    return {
        key: value
        for key, value in vars(config).items()
        if key not in _LIVE_CONFIG_FIELDS
    }


@dataclass(frozen=True)
class AntigravityLaunchSpec:
    """Process-level inputs for one per-runtime-key ``agy acp`` child."""

    command: tuple[str, ...]
    cwd: str
    auth_fingerprint: str
    caller_env: tuple[tuple[str, str], ...]
    managed_skills_env: tuple[tuple[str, str], ...]
    managed_path: str
    rules_dirs: tuple[str, ...]
    rules_digest: str
    renewal_epoch: int


@dataclass
class _Joined:
    """Inputs that were written to agy while a turn of it ran, after ``received`` of its updates."""

    inputs: tuple[str, ...]
    received: int
    #: Whether the request that was on its way then has to end first. None: not all that came before them is looked at yet.
    behind: bool | None = None


@dataclass
class _ActiveTurn:
    request: AgentRequest
    runtime_key: str
    native_session_id: str
    turn_id: str
    started_at: float
    reply_message_id: str | None = None
    reply_chunks: list[str] = field(default_factory=list)
    thought_chunks: list[str] = field(default_factory=list)
    tool_calls: dict[str, dict[str, Any]] = field(default_factory=dict)
    cancelled: bool = False
    settled: bool = False
    prompt_accepted: bool = False
    prompt_written: bool = False
    close_after_reply: bool = False
    evidence: asyncio.Task | None = None
    prompt_task: asyncio.Task[dict[str, Any]] | None = None
    prompt_tasks: list[asyncio.Task[dict[str, Any]]] = field(default_factory=list)
    responded_prompts: set[asyncio.Task[dict[str, Any]]] = field(default_factory=set)
    prompt_changed: asyncio.Event = field(default_factory=asyncio.Event)
    steer_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    #: Tools at work, by id: while one is, no request to the model is on its way.
    running: set[str] = field(default_factory=set)
    #: This agy has named the tokens of a request.
    names_tokens: bool = False
    #: What was put into this turn and is not read yet.
    joined: list[_Joined] = field(default_factory=list)

    def note_read(self, update: Any, number: int) -> None:
        """agy closes every request to its model with a ``usage_update`` that names its tokens, and the next one holds what was put
        into the turn meanwhile. A tool call right behind that is still of the closed one, so the next word, or the next such
        close, tells that they were read (seen with agy 1.6.7). An agy that names no tokens tells nothing. ``number``: which of
        its updates this is, by their arrival: one can wait here for long, and what came before the words does not speak of them."""
        for each in self.joined:
            if each.behind is None and number > each.received:
                each.behind = not (self.running and self.names_tokens)
        if isinstance(update, AcpToolCallUpdate):
            if update.status in ("completed", "failed"):
                self.running.discard(update.tool_call_id)
            elif update.status or update.kind == "tool_call":
                self.running.add(update.tool_call_id)
            return
        closed = isinstance(update, AcpUsageUpdate) and "turnUsage" in (((update.raw.get("_meta") or {}).get("antigravity")) or {})
        self.names_tokens |= closed
        if not closed and not isinstance(update, (AcpMessageChunkUpdate, AcpThoughtChunkUpdate)):
            return
        for each in [each for each in self.joined if each.behind is False]:
            self.joined.remove(each)
            taken_into_the_turn(each.inputs)
        for each in self.joined:
            each.behind = each.behind and not closed


@dataclass
class _SteerAttempt:
    target: ActiveSteerTarget
    predecessor: asyncio.Task[dict[str, Any]]
    prompt: asyncio.Task[dict[str, Any]] | None = None
    write_started: bool = False
    prewrite_receipt: SteerResult | None = None


class _SteerPrewriteRejected(Exception):
    def __init__(self, receipt: SteerResult) -> None:
        self.receipt = receipt


@dataclass(frozen=True)
class _PersistedSelectionState:
    default_efforts: dict[str, str] = field(default_factory=dict)
    current_effort: str | None = None
    native_session_id: str | None = None


def _serialize_selection_state(
    *,
    default_efforts: Mapping[str, str],
    current_effort: str | None,
    native_session_id: str | None,
) -> dict[str, Any]:
    cleaned_defaults = {
        str(model).strip(): str(effort).strip()
        for model, effort in sorted(default_efforts.items())
        if isinstance(model, str) and isinstance(effort, str) and model.strip() and effort.strip()
    }
    cleaned_effort = (
        current_effort.strip()
        if isinstance(current_effort, str) and current_effort.strip()
        else None
    )
    cleaned_native = (
        native_session_id.strip()
        if isinstance(native_session_id, str) and native_session_id.strip()
        else None
    )
    payload: dict[str, Any] = {
        "default_efforts": cleaned_defaults,
        "current_effort": cleaned_effort,
    }
    if cleaned_native is not None:
        payload["native_session_id"] = cleaned_native
    return payload


def _parse_selection_state(raw: Any) -> _PersistedSelectionState | None:
    if not isinstance(raw, Mapping):
        return None
    raw_defaults = raw.get("default_efforts")
    default_efforts: dict[str, str] = {}
    if isinstance(raw_defaults, Mapping):
        for model, effort in raw_defaults.items():
            if isinstance(model, str) and isinstance(effort, str):
                cleaned_model = model.strip()
                cleaned_effort = effort.strip()
                if cleaned_model and cleaned_effort:
                    default_efforts[cleaned_model] = cleaned_effort
    raw_effort = raw.get("current_effort")
    current_effort = (
        raw_effort.strip()
        if isinstance(raw_effort, str) and raw_effort.strip()
        else None
    )
    raw_native = raw.get("native_session_id")
    native_session_id = (
        raw_native.strip()
        if isinstance(raw_native, str) and raw_native.strip()
        else None
    )
    return _PersistedSelectionState(
        default_efforts=default_efforts,
        current_effort=current_effort,
        native_session_id=native_session_id,
    )


def _load_persisted_selection_state(
    agent_session_id: str,
    *,
    expected_native_session_id: str | None = None,
    db_path: Path | None = None,
) -> _PersistedSelectionState | None:
    raw = agent_session_rows.load_agent_session_metadata_entry(
        agent_session_id,
        _SELECTION_METADATA_KEY,
        db_path=db_path,
    )
    parsed = _parse_selection_state(raw)
    if parsed is None:
        return None
    if (
        expected_native_session_id
        and parsed.native_session_id
        and parsed.native_session_id != expected_native_session_id
    ):
        return None
    return parsed


def _save_persisted_selection_state(
    agent_session_id: str,
    *,
    default_efforts: Mapping[str, str],
    current_effort: str | None,
    native_session_id: str | None,
    db_path: Path | None = None,
) -> bool:
    serialized = _serialize_selection_state(
        default_efforts=default_efforts,
        current_effort=current_effort,
        native_session_id=native_session_id,
    )
    return agent_session_rows.save_agent_session_metadata_entry(
        agent_session_id,
        _SELECTION_METADATA_KEY,
        serialized,
        db_path=db_path,
    )


@dataclass
class _RuntimeSession:
    runtime_key: str
    base_session_id: str
    session_key: str
    agent_session_id: str
    workdir: str
    spec: AntigravityLaunchSpec
    client: AcpClient
    writer: str = ""
    pinned_agent_session_id: str | None = None
    native_session_id: str | None = None
    config_options: tuple[dict[str, Any], ...] = ()
    current_model: str | None = None
    current_effort: str | None = None
    default_efforts: dict[str, str] = field(default_factory=dict)
    selection_dirty: bool = False
    persist_selection_to_db: bool = True
    last_persisted_selection: tuple[str | None, tuple[tuple[str, str], ...], str | None] | None = None
    activation: RuntimeActivationIdentity | None = None
    active_turn: _ActiveTurn | None = None
    last_activity: float = field(default_factory=time.monotonic)
    turn_started_at: float | None = None
    retired: bool = False
    intentional_teardown: bool = False
    exit_failure: tuple[str, str] | None = None
    reported_title: str | None = None
    pending_fork_handoff: str | None = None


def _specs_compatible(existing: _RuntimeSession, desired: AntigravityLaunchSpec) -> bool:
    """Compare launch specs while allowing native_session_id to appear once bound."""
    if (
        existing.spec.command != desired.command
        or existing.spec.cwd != desired.cwd
        or existing.spec.auth_fingerprint != desired.auth_fingerprint
        or existing.spec.managed_skills_env != desired.managed_skills_env
        or existing.spec.managed_path != desired.managed_path
        or existing.spec.rules_dirs != desired.rules_dirs
        or existing.spec.rules_digest != desired.rules_digest
        or existing.spec.renewal_epoch != desired.renewal_epoch
    ):
        return False

    if existing.spec.caller_env == desired.caller_env:
        return True

    old_env = dict(existing.spec.caller_env)
    new_env = dict(desired.caller_env)
    if (
        existing.native_session_id
        and AVIBE_NATIVE_SESSION_ID_ENV not in old_env
        and new_env.get(AVIBE_NATIVE_SESSION_ID_ENV) == existing.native_session_id
    ):
        new_without_native = {k: v for k, v in new_env.items() if k != AVIBE_NATIVE_SESSION_ID_ENV}
        return old_env == new_without_native
    return False


def _pinned_agent_session_id(request: AgentRequest) -> str | None:
    from core.agent_session_context import resolve_context_agent_session_target

    target = resolve_context_agent_session_target(request.context)
    pinned = target.get("id") if isinstance(target, Mapping) else None
    return str(pinned).strip() or None if pinned else None


def prior_writer_gone(payload: dict) -> bool:
    """Exclude another copy of the launched ACP writer, not commands it started."""
    import psutil

    from core.process_isolation import probe_process_liveness, processes_carrying_marker, process_identity_from_payload

    owner = process_identity_from_payload(payload, payload.get("pid"))
    writer = Path(payload.get("writer") or "").name.casefold()
    if not writer or not owner or owner.pid <= 0:
        return False

    def possible_writer(child: psutil.Process) -> bool:
        try:
            image = Path(child.exe().removesuffix(" (deleted)")).name.casefold()
            if not image or image == writer:
                return True
            if image.removesuffix(".exe") in {"node", "nodejs", "bash", "sh"} or image.startswith("python"):
                # A non-option can be the value of an interpreter flag, not the script.
                names = {Path(a).name.casefold() for a in child.cmdline()[1:] if a and not a.startswith("-")}
                return not names or bool(names & {writer, "agy"})
            return False
        except (psutil.NoSuchProcess, ProcessLookupError):
            return False  # Vanished or a zombie; cannot write.
        except (psutil.Error, OSError):
            return True  # Inaccessible is not gone.

    try:
        if probe_process_liveness(owner.pid, expected_identity=owner) != "gone":
            return False  # Includes a reused PID or a marked copy in another home.
        for child in processes_carrying_marker(owner.worker_fingerprint, unreadable_may_match=possible_writer):
            try:
                if child.create_time() < owner.create_time or possible_writer(child) or not child.is_running():
                    return False
            except (psutil.NoSuchProcess, ProcessLookupError):
                continue
    except (psutil.Error, OSError):
        return False
    return True


class AntigravityAgent(AcpRuntimeBase):
    """Avibe agent adapter directly composing ``AcpClient`` for ``agy acp``."""

    name = "antigravity"
    attachment_namespace = "antigravity"

    def __init__(
        self,
        controller: Any,
        antigravity_config: Any = None,
        *,
        rules_base_dir: Path | None = None,
    ) -> None:
        super().__init__(controller)
        self.antigravity_config = (
            antigravity_config
            if antigravity_config is not None
            else getattr(controller.config, "antigravity", None)
        )
        self._rules_base_dir = rules_base_dir
        self._sessions: dict[str, _RuntimeSession] = {}
        self._session_locks: weakref.WeakValueDictionary[str, asyncio.Lock] = weakref.WeakValueDictionary()
        self._selection_states: dict[str, _PersistedSelectionState] = {}
        self._steer_attempts: dict[tuple[str, str, str, str], _SteerAttempt] = {}
        self._renewal_epoch: int = 0
        self._shutting_down: bool = False
        self._background_tasks: set[asyncio.Task[Any]] = set()

    async def _build_launch(
        self,
        request: AgentRequest,
        *,
        runtime_key: str,
        resolved_model: str,
    ) -> tuple[AntigravityLaunchSpec, dict[str, str], dict[str, Any] | None]:
        from config.workdirs import ensure_workdir
        from core.folder_health import read_folder

        if request.working_path:
            await read_folder(request.working_path, lambda: ensure_workdir(request.working_path, refuse_former=True))
        cli_path = await asyncio.to_thread(
            resolve_antigravity_cli_path,
            _config_cli_path(self.antigravity_config),
        )
        command = tuple(antigravity_acp_command(
            cli_path,
            execution=True,
            subagent_name=request.subagent_name,
        ))

        caller_env = self._caller_env(request)
        skills_project_base = managed_skill_project_base(request.context)
        def environment():
            skills = managed_skill_environment(request.working_path, project_base=skills_project_base)
            return skills, build_antigravity_env(
                self.antigravity_config, cli_path=cli_path, working_dir=request.working_path,
                caller_env=caller_env, managed_skills_env=skills,
            )

        managed_skills_env, launch_env = await read_folder(request.working_path, environment)

        enabled_agents = await asyncio.to_thread(get_enabled_agents_for_prompt, self.controller)
        platform = (
            request.context.platform
            or (request.context.platform_specific or {}).get("platform")
            or getattr(self.controller, "primary_platform", None)
        )
        skill_catalog_sink: list[dict[str, Any]] = []
        prompt_text = await asyncio.to_thread(
            build_system_prompt_injection,
            agent_instructions=request.vibe_agent_system_prompt or "",
            backend=self.name,
            include_quick_replies=bool(getattr(self.config, "reply_enhancements", True)) and platform != "wechat",
            context=request.context,
            fallback_platform=getattr(self.controller, "primary_platform", None),
            enabled_agents=enabled_agents,
            **await native_prompt_folder(request.working_path, skills_project_base),
            skill_catalog_sink=skill_catalog_sink,
            model=resolved_model,
        )
        rendered_rules = await asyncio.to_thread(
            render_session_rules,
            runtime_key,
            prompt_text,
            base_dir=self._rules_base_dir,
        )

        spec = AntigravityLaunchSpec(
            command=command,
            cwd=request.working_path,
            auth_fingerprint=await asyncio.to_thread(observation_scope, self.antigravity_config),
            caller_env=tuple(sorted(caller_env.items())),
            managed_skills_env=tuple(sorted(managed_skills_env.items())),
            managed_path=launch_env.get("PATH", ""),
            rules_dirs=rendered_rules.directories,
            rules_digest=rendered_rules.digest,
            renewal_epoch=self._renewal_epoch,
        )
        skill_catalog = skill_catalog_sink[0] if skill_catalog_sink else None
        return spec, launch_env, skill_catalog

    def _cache_session_selection_state(
        self,
        session: _RuntimeSession,
    ) -> _PersistedSelectionState | None:
        native_id = (session.native_session_id or "").strip()
        if not native_id:
            return None
        state = _PersistedSelectionState(
            default_efforts=dict(session.default_efforts),
            current_effort=session.current_effort,
            native_session_id=native_id,
        )
        self._selection_states.pop(native_id, None)
        self._selection_states[native_id] = state
        while len(self._selection_states) > _MAX_CACHED_SELECTION_STATES:
            oldest_key = next(iter(self._selection_states))
            self._selection_states.pop(oldest_key, None)
        return state

    async def _persist_session_selection_state(self, session: _RuntimeSession) -> None:
        state = self._cache_session_selection_state(session)
        if state is None or not session.persist_selection_to_db or not session.agent_session_id:
            return
        fingerprint = (
            state.native_session_id,
            tuple(sorted(state.default_efforts.items())),
            state.current_effort,
        )
        if session.last_persisted_selection == fingerprint:
            return
        saved = await asyncio.to_thread(
            _save_persisted_selection_state,
            session.agent_session_id,
            default_efforts=state.default_efforts,
            current_effort=state.current_effort,
            native_session_id=state.native_session_id,
        )
        if saved:
            session.last_persisted_selection = fingerprint

    async def _restore_selection_state(
        self,
        *,
        agent_session_id: str,
        native_session_id: str,
        fallback_native_id: str | None = None,
        load_from_db: bool = True,
    ) -> _PersistedSelectionState | None:
        mem_state = self._selection_states.get(native_session_id)
        if mem_state is None and fallback_native_id and fallback_native_id != native_session_id:
            mem_state = self._selection_states.get(fallback_native_id)

        db_state: _PersistedSelectionState | None = None
        if load_from_db and agent_session_id:
            expected_native = fallback_native_id or native_session_id
            db_state = await asyncio.to_thread(
                _load_persisted_selection_state,
                agent_session_id,
                expected_native_session_id=expected_native,
            )
            if db_state is None and expected_native != native_session_id:
                db_state = await asyncio.to_thread(
                    _load_persisted_selection_state,
                    agent_session_id,
                    expected_native_session_id=native_session_id,
                )

        if mem_state is None and db_state is None:
            return None
        merged_defaults: dict[str, str] = {}
        if db_state is not None:
            merged_defaults.update(db_state.default_efforts)
        if mem_state is not None:
            merged_defaults.update(mem_state.default_efforts)
            current_effort = mem_state.current_effort
        else:
            assert db_state is not None
            current_effort = db_state.current_effort
        return _PersistedSelectionState(
            default_efforts=merged_defaults,
            current_effort=current_effort,
            native_session_id=native_session_id,
        )

    async def _close_session(
        self,
        session: _RuntimeSession,
        *,
        intentional: bool = True,
        retire_activation: bool = True,
    ) -> bool:
        if session.native_session_id and (session.default_efforts or session.current_effort is not None):
            self._cache_session_selection_state(session)
        session.retired = True
        if intentional:
            session.intentional_teardown = True
        if self._sessions.get(session.runtime_key) is session:
            self._sessions.pop(session.runtime_key, None)
        if retire_activation:
            self._retire_activation(session)
        was_alive = session.client.is_alive
        await session.client.close()
        return was_alive

    async def _get_or_create_session(
        self,
        request: AgentRequest,
        *,
        runtime_key: str,
        agent_session_id: str,
        spec: AntigravityLaunchSpec,
        launch_env: dict[str, str],
        refresh: _RuntimeSession | None = None,
    ) -> _RuntimeSession:
        async with self._session_lock(runtime_key):
            resume = (request.context.platform_specific or {}).get("native_restart")
            existing = self._sessions.get(runtime_key)
            if resume and (resume.get("auth_scope") != spec.auth_fingerprint or (existing and (
                    existing.active_turn or existing.native_session_id != resume["thread_id"]))):
                raise AcpTransportError("Antigravity restart binding changed")
            previous_native_id: str | None = None
            if refresh is not None:
                # Never replace a successor or reopen a binding retired during admission.
                if existing is not refresh or refresh.retired or refresh.active_turn or not refresh.native_session_id:
                    raise AcpTransportError("Antigravity session no longer idle for catalog refresh")
            if existing is not None:
                if (
                    refresh is None
                    and not existing.retired
                    and existing.client.is_alive
                    and _specs_compatible(existing, spec)
                ):
                    existing.agent_session_id = agent_session_id or existing.agent_session_id
                    existing.pinned_agent_session_id = _pinned_agent_session_id(request)
                    existing.session_key = request.session_key
                    existing.last_activity = time.monotonic()
                    return existing
                previous_native_id = existing.native_session_id
                try:
                    await self._close_session(existing, intentional=True, retire_activation=True)
                except asyncio.CancelledError:
                    # A refresh deadline must not orphan the retired subprocess.
                    await existing.client.close()
                    raise

            client = AcpClient(spec.command, cwd=spec.cwd, env=launch_env)
            session = _RuntimeSession(
                runtime_key=runtime_key,
                base_session_id=request.base_session_id,
                session_key=request.session_key,
                agent_session_id=agent_session_id,
                pinned_agent_session_id=_pinned_agent_session_id(request),
                workdir=request.working_path,
                spec=spec,
                client=client,
                writer=await asyncio.to_thread(os.path.realpath, spec.command[0]),
            )

            async def _notify(method: str, params: dict[str, Any]) -> None:
                await self._handle_notification(session, method, params)

            async def _server_req(method: str, params: dict[str, Any]) -> dict[str, Any]:
                return await self._handle_server_request(session, method, params)

            client.on_notification(_notify)
            client.on_server_request(_server_req)

            fork_handoff_mode: str | None = None
            try:
                await client.start()
                await client.initialize(client_info=_CLIENT_INFO, client_capabilities={})
                await authenticate_antigravity_client(
                    client,
                    _config_str(self.antigravity_config, "auth_mode"),
                )
                if spec.rules_dirs and not client.supports_additional_directories:
                    raise AntigravityCapabilityError(
                        "sessionCapabilities.additionalDirectories",
                        (
                            "Antigravity ACP server does not advertise "
                            "sessionCapabilities.additionalDirectories, so Avibe cannot attach "
                            "Agent instructions and tool-policy rules. Upgrade the Antigravity CLI "
                            "(agy) or enable additionalDirectories support before retrying."
                        ),
                    )
                add_dirs = list(spec.rules_dirs) if spec.rules_dirs else None

                use_backend_anchor = self._uses_namespaced_backend_session(
                    request.context,
                    subagent_name=request.subagent_name,
                )
                stored_native_id = refresh.native_session_id if refresh is not None else await asyncio.to_thread(
                    self._resolve_stored_native_session_id,
                    request,
                    previous_native_session_id=previous_native_id,
                )
                pending_fork = (
                    None
                    if (stored_native_id or use_backend_anchor)
                    else pending_native_fork(request.context, self.name)
                )

                if resume and stored_native_id != resume["thread_id"]:
                    raise AcpTransportError("Original Antigravity conversation unavailable")
                if stored_native_id:
                    if not client.supports_resume:
                        raise AntigravityResumeUnavailableError(
                            stored_native_id,
                            "ACP server does not advertise session/resume",
                        )
                    try:
                        resp = await client.session_resume(
                            stored_native_id,
                            request.working_path,
                            mcp_servers=(),
                            additional_directories=add_dirs,
                        )
                    except AcpRpcError as exc:
                        if exc.code == ACP_AUTH_REQUIRED:
                            raise
                        gone = await _conversation_gone(launch_env, stored_native_id)
                        raise AntigravityResumeUnavailableError(
                            stored_native_id, "Antigravity could not open the conversation of this chat",
                            "vibeyAgent.error.historyUnreadable" if gone else "error.chatNotOpened",
                        ) from exc
                    native_session_id = str(resp.get("sessionId") or stored_native_id)
                    if (refresh is not None or resume) and native_session_id != stored_native_id:
                        raise AcpTransportError("Antigravity resumed a different session")
                else:
                    resp = None
                    if pending_fork is not None and client.supports_fork:
                        # Older servers accept but ignore fork metadata and copy the entire tip.
                        step = pending_fork.get("antigravity_message_id")
                        if step:
                            can_native_fork = agy_version_at_least(client.agent_info.get("version"), "1.5.28")
                        else:
                            can_native_fork = await asyncio.to_thread(can_use_native_tip_fork, pending_fork)
                        if not can_native_fork:
                            logger.info(
                                "Skipping native Antigravity session/fork for %s because source %s "
                                "cannot be forked at boundary %s; falling back to bounded summary handoff",
                                agent_session_id or runtime_key,
                                pending_fork.get("source_session_id"),
                                pending_fork.get("source_message_id"),
                            )
                        else:
                            try:
                                resp = await client.session_fork(
                                    pending_fork["source_native_session_id"],
                                    request.working_path,
                                    mcp_servers=(),
                                    additional_directories=add_dirs,
                                    meta={"jetbrains": {"air": {"fork": {"messageId": step}}}} if step else None,
                                )
                                fork_handoff_mode = FORK_HANDOFF_MODE_NATIVE
                            except AcpRpcError as exc:
                                if exc.code != JSONRPC_METHOD_NOT_FOUND and not (step and exc.code == -32602):
                                    raise
                                resp = None

                    if resp is None:
                        resp = await client.session_new(
                            request.working_path,
                            mcp_servers=(),
                            additional_directories=add_dirs,
                        )
                        if pending_fork is not None:
                            fork_handoff_mode = FORK_HANDOFF_MODE_SUMMARY
                            if not (request.input_metadata is not None and request.input_metadata.handoff):
                                session.pending_fork_handoff = await asyncio.to_thread(
                                    build_fork_summary_handoff_text,
                                    pending_fork,
                                    backend=self.name,
                                )

                    native_session_id = str(resp.get("sessionId") or "")
                    if not native_session_id:
                        raise AcpTransportError("ACP session creation response missing sessionId")

                raw_options = resp.get("configOptions")
                session.native_session_id = native_session_id
                session.config_options = (
                    tuple(dict(item) for item in raw_options if isinstance(item, Mapping))
                    if isinstance(raw_options, list)
                    else ()
                )
                await asyncio.to_thread(
                    record_antigravity_live_models,
                    self.antigravity_config,
                    resp,
                    auth_fingerprint=spec.auth_fingerprint,
                )
                session.activation = self._attach_activation(runtime_key)
                self._sessions[runtime_key] = session
            except BaseException:
                session.retired = True
                await client.close()
                raise

            if refresh is not None:
                # Only the transport changed. Keep the original binding, fork handoff
                # and effort baseline; a fresh client must explicitly set the model.
                session.agent_session_id = refresh.agent_session_id
                session.pinned_agent_session_id = refresh.pinned_agent_session_id
                session.persist_selection_to_db = refresh.persist_selection_to_db
                session.pending_fork_handoff = refresh.pending_fork_handoff
                session.default_efforts.update(refresh.default_efforts)
                session.current_effort = refresh.current_effort
                return session

            bound_id = None if resume else self.bind_agent_session_id(request, native_session_id)
            if bound_id:
                session.agent_session_id = bound_id
            reserved_id = self._reserved_agent_session_id(request.context)
            session.persist_selection_to_db = not (
                use_backend_anchor and reserved_id and session.agent_session_id == reserved_id
            )

            if stored_native_id:
                restored = await self._restore_selection_state(
                    agent_session_id=session.agent_session_id,
                    native_session_id=native_session_id,
                    fallback_native_id=stored_native_id,
                    load_from_db=session.persist_selection_to_db,
                )
                if restored is not None:
                    session.default_efforts.update(restored.default_efforts)
                    session.current_effort = restored.current_effort
            elif fork_handoff_mode == FORK_HANDOFF_MODE_NATIVE and isinstance(pending_fork, Mapping):
                source_native_id = str(pending_fork.get("source_native_session_id") or "").strip()
                source_session_id = str(
                    pending_fork.get("source_session_id")
                    or pending_fork.get("fork_source_session_id")
                    or ""
                ).strip()
                inherited = await self._restore_selection_state(
                    agent_session_id=source_session_id,
                    native_session_id=source_native_id,
                    load_from_db=bool(source_session_id),
                )
                if inherited is not None:
                    session.default_efforts.update(inherited.default_efforts)
                    session.current_effort = inherited.current_effort
            seeded_default = extract_initial_default_effort(
                session.config_options,
                allow_current_value=not stored_native_id and not (
                    fork_handoff_mode == FORK_HANDOFF_MODE_NATIVE and isinstance(pending_fork, Mapping)
                ),
            )
            if seeded_default is not None:
                init_model, init_effort = seeded_default
                session.default_efforts[init_model] = init_effort
            if session.default_efforts or session.current_effort is not None:
                await self._persist_session_selection_state(session)
            if fork_handoff_mode == FORK_HANDOFF_MODE_SUMMARY:
                await emit_output(self.controller, request.context, Notice(text=i18n_t(
                    "antigravityNotice.summaryFork", self._language(),
                )))
            if fork_handoff_mode and session.agent_session_id:
                await asyncio.to_thread(
                    record_fork_handoff_mode,
                    session.agent_session_id,
                    mode=fork_handoff_mode,
                    pending=(
                        bool(session.pending_fork_handoff)
                        if fork_handoff_mode == FORK_HANDOFF_MODE_SUMMARY
                        else False
                    ),
                )
            elif (
                stored_native_id
                and not use_backend_anchor
                and session.agent_session_id
                and not (request.input_metadata is not None and request.input_metadata.handoff)
            ):
                pending_summary_fork = await asyncio.to_thread(
                    pending_summary_fork_handoff_for_session,
                    session.agent_session_id,
                )
                if pending_summary_fork is not None:
                    session.pending_fork_handoff = await asyncio.to_thread(
                        build_fork_summary_handoff_text,
                        pending_summary_fork,
                        backend=self.name,
                    )
            return session

    async def _handle_server_request(
        self,
        session: _RuntimeSession,
        method: str,
        params: dict[str, Any],
    ) -> dict[str, Any]:
        turn = session.active_turn
        return managed_permission_response(
            method, params, session_id=session.native_session_id,
            active=not session.retired and turn is not None and not turn.settled and not turn.cancelled,
        )

    async def _handle_notification(
        self,
        session: _RuntimeSession,
        method: str,
        params: dict[str, Any],
    ) -> None:
        if method != "session/update":
            return
        # Late notifications from a retired binding can never affect a successor.
        if session.retired or self._sessions.get(session.runtime_key) is not session:
            return

        try:
            update = parse_session_update(params)
        except ValueError as exc:
            logger.debug("Ignoring malformed ACP session/update: %s", exc)
            return

        if session.native_session_id and update.session_id != session.native_session_id:
            return

        if isinstance(update, AcpConfigOptionUpdate):
            session.config_options = update.config_options
            seeded_default = extract_initial_default_effort(
                session.config_options,
                allow_current_value=False,
            )
            if seeded_default is not None:
                upd_model, upd_effort = seeded_default
                session.default_efforts[upd_model] = upd_effort
            return

        if isinstance(update, AcpSessionInfoUpdate):
            if update.title and update.title.strip():
                session.reported_title = update.title.strip()
                self._schedule_live_title_backfill(session, session.reported_title)
            return

        turn = session.active_turn
        if turn is None or turn.settled:
            return
        # A completed reply may arrive while session/cancel is in flight. Keep its
        # text until the newest native result decides completed versus stopped.
        if turn.cancelled and not isinstance(update, AcpMessageChunkUpdate):
            return

        if isinstance(update, AcpMessageChunkUpdate):
            step = update.raw.get("messageId")
            turn.reply_message_id = step.strip() if isinstance(step, str) else None
        turn.prompt_accepted = True
        session.last_activity = time.monotonic()
        turn.note_read(update, session.client.handled + 1)

        if (turn.prompt_written and not turn.cancelled and turn.evidence is None
                and turn.prompt_task not in turn.responded_prompts
                and isinstance(update, (AcpMessageChunkUpdate, AcpThoughtChunkUpdate, AcpToolCallUpdate))):
            from core.process_isolation import serialize_process_identity

            identity = getattr(session.client, "process_identity", None)
            if identity and (turn.request.context.platform_specific or {}).get("turn_token"):
                owner = dict(serialize_process_identity(identity), writer=session.writer)
                turn.evidence = asyncio.create_task(self._record_evidence(turn, owner))
        await self._emit_turn_update(session, turn, update)

    async def _record_evidence(self, turn, owner):
        token = (turn.request.context.platform_specific or {}).get("turn_token")
        manager = getattr(self.controller, "session_turns", None)
        if token and manager and hasattr(type(manager), "record_acp_evidence"):
            native = f"antigravity:{turn.native_session_id}:{turn.turn_id}"
            try:
                await manager.record_acp_evidence(token, native, owner)
            except Exception:
                logger.warning("Antigravity input receipt unavailable", exc_info=True)

    def _language(self) -> str:
        return str(getattr(self.config, "language", "en") or "en")

    @staticmethod
    def _classify_failure(error: Exception, *, language: str = "en") -> tuple[str, str, str | None]:
        if isinstance(error, AntigravityCapabilityError):
            diagnostic = str(error)
            display = i18n_t(
                "error.antigravityCapabilityMissing",
                language,
                capability=error.capability,
            )
            return diagnostic, f"❌ {display}", "capability_missing"
        if isinstance(error, AntigravityModelSelectionError) and error.reason == "model_option_unavailable":
            return str(error), f"❌ {i18n_t('error.antigravityNoSelectableModels', language)}", error.reason
        if isinstance(error, AcpRpcError) and error.code == ACP_AUTH_REQUIRED:
            if isinstance(error.data, Mapping) and error.data.get("verification_required"):
                diagnostic = (
                    f"Antigravity authentication required (ACP {error.code}, verification required): "
                    f"{error.message}"
                )
                display = i18n_t(
                    "error.antigravityVerificationRequired",
                    language,
                    detail=error.message,
                )
                return diagnostic, f"❌ {display}", "auth_required"
            diagnostic = f"Antigravity authentication required (ACP {error.code}): {error.message}"
            display = i18n_t(
                "error.antigravityAuthRequired",
                language,
                code=error.code,
                detail=error.message,
            )
            return diagnostic, f"❌ {display}", "auth_required"
        if isinstance(error, FileNotFoundError) or (
            isinstance(error, AcpTransportError) and isinstance(error.__cause__, FileNotFoundError)
        ):
            diagnostic = f"Antigravity CLI not found: {error}"
            display = i18n_t("error.antigravityCliNotFound", language, detail=str(error))
            return diagnostic, f"❌ {display}", "cli_not_found"
        if isinstance(error, OSError) or (
            isinstance(error, AcpTransportError) and isinstance(error.__cause__, OSError)
        ):
            diagnostic = f"Antigravity CLI failed to launch: {error}"
            display = i18n_t("error.antigravityLaunchFailed", language, detail=str(error))
            return diagnostic, f"❌ {display}", "launch_failed"
        diagnostic = str(error)
        if isinstance(error, AntigravityResumeUnavailableError) and error.copy_key:
            return diagnostic, f"❌ {i18n_t(error.copy_key, language, backend='Antigravity')}", None
        display = i18n_t("error.antigravityError", language, detail=diagnostic)
        return diagnostic, f"❌ {display}", None

    def _schedule_live_title_backfill(self, session: _RuntimeSession, title: str) -> None:
        if not session.agent_session_id or not session.native_session_id:
            return

        async def _persist() -> None:
            await asyncio.to_thread(
                self._persist_live_title,
                session.agent_session_id,
                session.native_session_id or "",
                title,
            )

        task = asyncio.create_task(_persist())
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)

    def _persist_live_title(self, agent_session_id: str, native_session_id: str, title: str) -> None:
        try:
            persist_and_publish_session_title(
                agent_session_id=agent_session_id,
                backend=self.name,
                native_session_id=native_session_id,
                title=title,
                source="backend",
                confidence="high",
            )
        except Exception:
            logger.debug("Antigravity live title backfill skipped", exc_info=True)

    async def _settle_turn_stopped(self, turn: _ActiveTurn) -> None:
        if turn.settled:
            return
        turn.settled = True
        await emit_output(
            self.controller,
            turn.request.context,
            TurnEnd(
                outcome=TurnOutcome.STOPPED,
                silent=True,
                output=terminal_output_for(turn.request),
            ),
        )
        await self._remove_ack_reaction(turn.request, terminal_emoji=STOPPED_REACTION_EMOJI)

    async def _settle_turn_teardown(self, turn: _ActiveTurn) -> None:
        if turn.settled:
            return
        turn.settled = True
        await emit_output(
            self.controller,
            turn.request.context,
            TurnEnd(
                outcome=TurnOutcome.TEARDOWN,
                silent=True,
                output=terminal_output_for(turn.request),
            ),
        )
        await self._remove_ack_reaction(turn.request)

    async def _settle_turn_done(self, session: _RuntimeSession, turn: _ActiveTurn) -> None:
        if turn.settled:
            return
        final_text = "".join(turn.reply_chunks)
        if is_antigravity_verification_required_reply(final_text):
            err = AcpRpcError(
                ACP_AUTH_REQUIRED,
                final_text.strip()[:400],
                data={"verification_required": True},
            )
            await self._settle_turn_failure(session, turn, turn.request, err)
            return
        error_message = _cli_error_step_message(turn.reply_chunks)
        if error_message is not None:
            # A failed Cascade step arrives as one framed chunk before end_turn.
            turn.reply_chunks.pop()
            await self._settle_turn_failure(session, turn, turn.request, RuntimeError(error_message))
            return
        turn.settled = True
        output = terminal_output_for(turn.request)
        if turn.reply_message_id:
            output = replace(output, metadata={
                **output.metadata,
                "antigravity_step": {"session": turn.native_session_id, "message": turn.reply_message_id},
            })
        await self.emit_result_message(
            turn.request.context,
            final_text,
            output=output,
            subtype="success",
            started_at=turn.started_at,
            request=turn.request,
        )
        if session.native_session_id and not session.reported_title:
            self._maybe_backfill_session_title(turn.request, session.native_session_id)

    async def _flush_partial_reply(self, turn: _ActiveTurn) -> None:
        text = strip_cut_controls("".join(turn.reply_chunks)).strip()
        turn.reply_chunks.clear()
        if text and not is_antigravity_verification_required_reply(text):
            await emit_output(self.controller, turn.request.context, Narration(text=text, unfinished=True))

    async def _settle_turn_incomplete(
        self, session: _RuntimeSession, turn: _ActiveTurn, *, stop_reason: str,
    ) -> None:
        if turn.settled:
            return
        turn.settled = True
        await self._flush_partial_reply(turn)
        output = terminal_output_for(turn.request)
        if stop_reason in ("max_tokens", "max_turn_requests"):
            diagnostic = f"Antigravity turn stopped incomplete ({stop_reason})."
            localized = i18n_t("error.antigravityTurnIncomplete", self._language(), reason=stop_reason)
        elif stop_reason == "refusal":
            logger.warning(
                "Antigravity turn refused: session=%s",
                session.agent_session_id or session.native_session_id,
            )
            localized = i18n_t("error.antigravityTurnRefused", self._language())
            diagnostic = localized
            output = replace(output, metadata={**output.metadata, "error_kind": "refusal"})
        elif stop_reason:
            diagnostic = f"Antigravity turn ended with unexpected stopReason: {stop_reason}."
            localized = i18n_t("error.antigravityTurnUnexpectedStop", self._language(), reason=stop_reason)
        else:
            diagnostic = "Antigravity turn ended without a stopReason."
            localized = i18n_t("error.antigravityTurnMissingStopReason", self._language())
        await emit_backend_failure(
            self.controller, turn.request.context, self.name, diagnostic,
            display_text=f"❌ {localized}", request=turn.request, output=output,
        )
        await self._remove_ack_reaction(turn.request)

    async def _settle_turn_failure(
        self,
        session: _RuntimeSession | None,
        turn: _ActiveTurn | None,
        request: AgentRequest,
        error: Exception,
    ) -> None:
        if turn is not None:
            if turn.settled:
                return
            turn.settled = True
            if getattr(self.controller, "shutdown_requested", False) is True and not turn.cancelled:
                preserve = getattr(getattr(self.controller, "session_turns", None), "preserve_native_cut", None)
                if callable(preserve) and preserve((request.context.platform_specific or {}).get("turn_token")) is True:
                    # EOF before runtime teardown is not a failed answer. The
                    # shutdown owner closes the client; startup owns the Turn.
                    return
            await self._flush_partial_reply(turn)
        diagnostic, display_text, _ = self._classify_failure(error, language=self._language())
        # The chat text omits protocol detail (ACP code, capability name); keep it in the log.
        logger.warning("Antigravity turn failed: %s", diagnostic)
        output = terminal_output_for(request)
        if session is not None and not session.client.is_alive:
            session.exit_failure = (diagnostic, display_text)
            output = process_ended(output) if session.client.exited else output
            await self._close_session(session, intentional=False, retire_activation=True)
        await emit_backend_failure(
            self.controller,
            request.context,
            self.name,
            diagnostic,
            display_text=display_text,
            request=request,
            output=output,
            cause=error,
        )
        await self._remove_ack_reaction(request)

    async def _refuse_disabled_turn(self, request: AgentRequest) -> None:
        language = self._language()
        await emit_backend_failure(
            self.controller,
            request.context,
            self.name,
            "antigravity backend disabled",
            display_text=f"❌ {i18n_t('error.agentRuntimeRetired', language, agent='Antigravity')}",
            request=request,
        )
        await self._remove_ack_reaction(request)

    @staticmethod
    def _invalidate_session_selection(
        session: _RuntimeSession,
        error: BaseException,
    ) -> None:
        """Invalidate cached selection state after any failed model/effort apply.

        Preserves ``default_efforts`` and any active or server-mutated
        ``current_effort`` override so the next turn (even after transport
        eviction or restart) explicitly reapplies the requested model and
        restores the baseline effort when an override is cleared.
        """
        session.current_model = None
        session.selection_dirty = True
        if not isinstance(error, AntigravityModelSelectionError):
            return
        if error.model and error.default_effort:
            session.default_efforts[error.model] = error.default_effort
        if error.config_options and has_model_config_option(error.config_options):
            session.config_options = error.config_options
            seeded_default = extract_initial_default_effort(
                error.config_options,
                allow_current_value=False,
            )
            if seeded_default is not None:
                init_model, init_effort = seeded_default
                session.default_efforts[init_model] = init_effort
            observed_model, observed_effort = extract_current_model_and_effort(error.config_options)
            known_default = session.default_efforts.get(observed_model) if observed_model else None
            if observed_effort is not None and (
                error.reason == "effort_mismatch"
                or (known_default is not None and observed_effort != known_default)
            ):
                session.current_effort = observed_effort

    async def _apply_session_selection(
        self, session: _RuntimeSession, model: str, effort: str | None,
    ) -> AppliedModelConfig:
        assert session.native_session_id is not None
        try:
            return await apply_model_and_effort(
                session.client,
                session.native_session_id,
                session.config_options,
                model=model,
                effort=effort,
                current_model=session.current_model,
                current_effort=session.current_effort,
                default_effort=session.default_efforts.get(model),
                force_reapply=session.selection_dirty,
            )
        except BaseException as exc:
            self._invalidate_session_selection(session, exc)
            if isinstance(exc, Exception):
                await self._persist_session_selection_state(session)
            else:
                self._cache_session_selection_state(session)
            raise

    async def _prompt_blocks(
        self, client: AcpClient, request: AgentRequest, input_metadata: AgentInputMetadata | None,
    ) -> list[dict[str, Any]]:
        # Older agy advertised embeddedContext before it accepted video and PDF alongside audio.
        return await asyncio.to_thread(
            self._build_prompt_blocks_sync, request, input_metadata,
            supports_images=client.supports_images,
            supports_audio=client.supports_audio,
            supports_media_resources=client.supports_audio and client.supports_embedded_context,
        )

    async def handle_message(self, request: AgentRequest) -> None:
        if self._shutting_down or getattr(self.antigravity_config, "enabled", True) is False:
            await self._refuse_disabled_turn(request)
            return

        resume = (request.context.platform_specific or {}).get("native_restart")
        runtime_key = self.runtime_turn_key(request)
        resolved_model, resolved_effort = resolve_requested_model_and_effort(request)
        if not resolved_model:
            err = AntigravityModelSelectionError(
                "No Antigravity model selected; Avibe requires an explicit model and never falls back to the CLI default.",
                reason="model_selection_missing",
            )
            mark_prewrite_recovery_required(request.context, err.reason)
            await self._settle_turn_failure(None, None, request, err)
            return

        from modules.agents.model_hub import launch_for_context

        launch = launch_for_context(request.context)
        channel = launch.channel if launch is not None else "direct"
        source_id = launch.source_id if launch is not None else None
        agent_session_id = (self._reserved_agent_session_id(request.context) if resume
                            else self.ensure_agent_session_id(request)) or ""
        session: _RuntimeSession | None = None
        turn: _ActiveTurn | None = None

        try:
            if resume and (
                not agent_session_id or request.vibe_agent_id != resume.get("agent_id")
                or request.working_path != resume.get("cwd") or request.subagent_name
                or request.input_metadata or request.files or channel != resume.get("channel")
                or source_id != resume.get("source_id") or (launch and launch.backend != self.name)
            ):
                raise AcpTransportError("Antigravity restart route changed")
            if resume:
                # Reuse the reserved row for the capability prompt; never ensure or bind a new one.
                self._pin_agent_session_id(request.context, agent_session_id)
            if (
                normalize_antigravity_auth_mode(self.antigravity_config) == "gemini-api-key"
                and not _config_str(self.antigravity_config, "api_key")
            ):
                raise AcpRpcError(ACP_AUTH_REQUIRED, "Gemini API key is not configured.")
            spec, launch_env, skill_catalog = await self._build_launch(
                request,
                runtime_key=runtime_key,
                resolved_model=resolved_model,
            )
            session = await self._get_or_create_session(
                request,
                runtime_key=runtime_key,
                agent_session_id=agent_session_id,
                spec=spec,
                launch_env=launch_env,
            )
            try:
                applied = await self._apply_session_selection(session, resolved_model, resolved_effort)
            except AntigravityModelSelectionError as missing:
                # Both checks precede all config writes. Never replay a rejected
                # selection or a prompt, and never use the CLI default instead.
                if resume or missing.reason not in {"model_option_unavailable", "model_unsupported"}:
                    raise
                try:
                    session = await asyncio.wait_for(
                        self._get_or_create_session(
                            request, runtime_key=runtime_key, agent_session_id=agent_session_id,
                            spec=spec, launch_env=launch_env, refresh=session,
                        ),
                        timeout=_CATALOG_REFRESH_TIMEOUT_SECONDS,
                    )
                except (asyncio.TimeoutError, AcpTransportError, AntigravityResumeUnavailableError) as exc:
                    logger.info("Antigravity catalog refresh failed: %s", exc)
                    raise missing from exc
                applied = await self._apply_session_selection(session, resolved_model, resolved_effort)
            if resume and (session.native_session_id != resume["thread_id"] or session.pending_fork_handoff
                           or applied.model != resume["model"] or applied.effort != resume.get("reasoning_effort")):
                raise AcpTransportError("Antigravity restart selection changed")
            if resolved_effort is not None and applied.effort != resolved_effort:
                await emit_output(self.controller, request.context, Notice(text=i18n_t(
                    "antigravityNotice.effortAdjusted" if applied.effort else "antigravityNotice.noEffort",
                    self._language(), model=applied.model, effort=applied.effort or "",
                )))
            session.config_options = applied.config_options
            session.current_model = applied.model
            session.current_effort = applied.effort
            session.selection_dirty = False
            if applied.default_effort is not None:
                session.default_efforts[applied.model] = applied.default_effort
            if applied.config_options:
                await asyncio.to_thread(
                    record_antigravity_live_models,
                    self.antigravity_config,
                    applied.config_options,
                    auth_fingerprint=spec.auth_fingerprint,
                )
            await self._persist_session_selection_state(session)
        except AntigravityResumeUnavailableError as exc:
            logger.warning("Antigravity session %s was not resumed: %s", exc.native_session_id, exc.__cause__ or exc)
            mark_prewrite_input_retired(request.context, "native_session_not_found", unsent=True)
            await self._settle_turn_failure(session, None, request, exc)
            return
        except AntigravityModelSelectionError as exc:
            mark_prewrite_recovery_required(request.context, exc.reason)
            await self._settle_turn_failure(session, None, request, exc)
            return
        except Exception as exc:
            _, _, prewrite_reason = self._classify_failure(exc)
            if prewrite_reason:
                mark_prewrite_recovery_required(request.context, prewrite_reason)
            await self._settle_turn_failure(session, None, request, exc)
            return

        input_metadata = request.input_metadata
        delivering_fork_handoff = False
        if session.pending_fork_handoff:
            handoff_text = session.pending_fork_handoff
            if input_metadata is None:
                input_metadata = AgentInputMetadata(handoff=handoff_text)
                delivering_fork_handoff = True
            elif not input_metadata.handoff:
                input_metadata = replace(input_metadata, handoff=handoff_text)
                delivering_fork_handoff = True

        prompt_blocks = await self._prompt_blocks(session.client, request, input_metadata)

        now = time.monotonic()
        turn = _ActiveTurn(
            request=request,
            runtime_key=runtime_key,
            native_session_id=session.native_session_id,
            turn_id=uuid.uuid4().hex,
            started_at=request.started_at,
        )
        session.active_turn = turn
        session.turn_started_at = now
        session.last_activity = now

        async def fence():
            await self.controller.session_turns.fence_native_restart(request.context)
            if (self._shutting_down or session.retired or session.intentional_teardown or turn.cancelled
                    or session.active_turn is not turn or session.native_session_id != resume["thread_id"]):
                raise AcpTransportError("Antigravity restart interrupted")

        def written():
            turn.prompt_written = True
            if resume:
                started()

        def started():
            mark_backend_dispatch_attempted(request.context)
            self.record_run_route(request.context, applied.model, applied.effort)
            payload = request.context.platform_specific or {}
            if ("run_route" in payload and request.vibe_agent_id and request.working_path and session.native_session_id
                    and not request.subagent_name and not payload.get("routing_subagent")):
                payload["run_route"].update(
                    thread_id=session.native_session_id, cwd=request.working_path, channel=channel, source_id=source_id,
                    agent_id=request.vibe_agent_id, selection=request.vibe_agent_model, auth_scope=spec.auth_fingerprint,
                )
            self.mark_runtime_turn_started(request.context, activation_identity=session.activation)

        turn.prompt_task = self._start_turn_prompt(
            session, turn, prompt_blocks, before_write=fence if resume else None, on_written=written,
        )
        if not resume:
            started()

        if skill_catalog is not None:
            from core.skill_observability import accept_catalog

            accept_catalog(self.controller, request.context, skill_catalog, backend=self.name)

        fork_handoff_cleared = False

        async def _mark_fork_handoff_delivered() -> None:
            nonlocal fork_handoff_cleared
            if not delivering_fork_handoff or fork_handoff_cleared:
                return
            fork_handoff_cleared = True
            session.pending_fork_handoff = None
            if session.agent_session_id:
                await asyncio.to_thread(clear_pending_fork_handoff, session.agent_session_id)

        refusal_retried = False
        try:
            while True:
                response = await self._wait_prompt_chain(turn)
                turn.prompt_accepted = True
                await _mark_fork_handoff_delivered()
                raw_stop_reason = response.get("stopReason")
                stop_reason = raw_stop_reason.strip() if isinstance(raw_stop_reason, str) else ""
                if (
                    stop_reason == "refusal"
                    and not resume
                    and not refusal_retried
                    and not turn.cancelled
                    and not session.retired
                    and not session.intentional_teardown
                    and session.client.is_alive
                    and not turn.tool_calls
                    and not turn.thought_chunks
                    and not "".join(turn.reply_chunks).strip()
                    and len(turn.prompt_tasks) == 1
                ):
                    retrying = False
                    async with turn.steer_lock:
                        if (
                            not turn.cancelled
                            and not session.retired
                            and not session.intentional_teardown
                            and session.client.is_alive
                            and not turn.tool_calls
                            and not turn.thought_chunks
                            and not "".join(turn.reply_chunks).strip()
                            and len(turn.prompt_tasks) == 1
                        ):
                            refusal_retried = True
                            retrying = True
                            logger.warning(
                                "Antigravity refused a request; sending it once more: session=%s",
                                session.agent_session_id or session.native_session_id,
                            )
                            turn.prompt_task = self._start_turn_prompt(session, turn, prompt_blocks)
                            turn.prompt_changed.set()
                    if retrying:
                        continue
                break
            if refusal_retried:
                outcome = (
                    "stopped"
                    if turn.cancelled or stop_reason == "cancelled"
                    else "answered"
                    if stop_reason == "end_turn"
                    else "refused again"
                    if stop_reason == "refusal"
                    else f"incomplete ({stop_reason or 'missing'})"
                )
                logger.info(
                    "Antigravity refusal retry %s: session=%s",
                    outcome,
                    session.agent_session_id or session.native_session_id,
                )
            if stop_reason == "end_turn" and "".join(turn.reply_chunks).strip():
                await self._settle_turn_done(session, turn)
            elif turn.cancelled or stop_reason == "cancelled":
                await self._settle_turn_stopped(turn)
            elif stop_reason == "end_turn":
                await self._settle_turn_done(session, turn)
            else:
                await self._settle_turn_incomplete(session, turn, stop_reason=stop_reason)
        except asyncio.CancelledError:
            if turn.cancelled:
                if turn.prompt_accepted:
                    await _mark_fork_handoff_delivered()
                await self._settle_turn_stopped(turn)
            elif session.intentional_teardown:
                if turn.prompt_accepted:
                    await _mark_fork_handoff_delivered()
                await self._settle_turn_teardown(turn)
            else:
                if turn.prompt_accepted:
                    session.pending_fork_handoff = None
                raise
        except (AcpTransportError, AcpRpcError) as exc:
            if turn.prompt_accepted:
                await _mark_fork_handoff_delivered()
            if turn.cancelled:
                await self._settle_turn_stopped(turn)
            elif session.intentional_teardown:
                await self._settle_turn_teardown(turn)
            else:
                await self._reclaim_orphaned_prompts(session, turn)
                await self._settle_turn_failure(session, turn, request, exc)
        except Exception as exc:
            if turn.prompt_accepted:
                await _mark_fork_handoff_delivered()
            if turn.cancelled:  # Asked before the reclaim, which sets it too: a stopped answer leaves no half.
                turn.reply_chunks.clear()
            await self._reclaim_orphaned_prompts(session, turn)
            await self._settle_turn_failure(session, turn, request, exc)
        finally:
            for pending_prompt in turn.prompt_tasks:
                if not pending_prompt.done():
                    pending_prompt.cancel()
            if session.active_turn is turn:
                session.active_turn = None
                session.turn_started_at = None
                session.last_activity = time.monotonic()
            if turn.close_after_reply and not session.retired:
                await self._close_session(session)

    def _start_turn_prompt(
        self,
        session: _RuntimeSession,
        turn: _ActiveTurn,
        blocks: Sequence[Mapping[str, Any]],
        *,
        before_write: Callable[[], Awaitable[None] | None] | None = None,
        on_written: Callable[[], None] | None = None,
        attempt: _SteerAttempt | None = None,
    ) -> asyncio.Task[dict[str, Any]]:
        task_ref: list[asyncio.Task[dict[str, Any]] | None] = [None]

        def _mark_responded() -> None:
            if task_ref[0] is not None:
                turn.responded_prompts.add(task_ref[0])

        async def _run() -> dict[str, Any]:
            try:
                return await session.client.session_prompt(
                    turn.native_session_id,
                    blocks,
                    timeout=None,
                    before_write=before_write,
                    on_response=_mark_responded,
                    **({"on_written": on_written} if on_written else {}),
                )
            except _SteerPrewriteRejected as exc:
                if attempt is not None:
                    attempt.prewrite_receipt = exc.receipt
                return {}
            finally:
                # Both Stop and the normal runner can deliver a finished prompt.
                # Retire the witness before either sees it done, never for a superseded steer.
                if (turn.evidence and task_ref[0] is turn.prompt_task
                        and task_ref[0] in turn.responded_prompts):
                    # A store worker may join an outstanding transaction on cancellation.
                    # Leave it running rather than making a finished answer wait for the lock.
                    await asyncio.wait({turn.evidence}, timeout=0.2)
                    closing = asyncio.create_task(self._record_evidence(turn, None))
                    self._background_tasks.add(closing)
                    closing.add_done_callback(self._background_tasks.discard)
                    if not (await asyncio.wait({closing}, timeout=0.5))[0]:
                        logger.warning("ACP return receipt delayed; preserve the answer")

        task = asyncio.create_task(_run())
        task_ref[0] = task
        turn.prompt_tasks.append(task)
        task.add_done_callback(self._consume_prompt_result)
        return task

    async def _cancel_and_drain_prompts(
        self,
        session: _RuntimeSession,
        turn: _ActiveTurn,
        prompts: Sequence[asyncio.Task[dict[str, Any]]],
    ) -> None:
        live = [task for task in prompts if not task.done()]
        deadline = time.monotonic() + _STOP_CANCEL_GRACE_SECONDS
        cancel_timed_out = False

        if session.client.is_alive:
            try:
                await asyncio.wait_for(
                    session.client.session_cancel(turn.native_session_id),
                    timeout=max(0.0, deadline - time.monotonic()),
                )
            except asyncio.TimeoutError:
                cancel_timed_out = True
                logger.warning("Antigravity session/cancel timed out during stop; closing session")
            except AcpTransportError as exc:
                logger.debug("Antigravity session/cancel failed during stop: %s", exc)

        if cancel_timed_out or not session.client.is_alive:
            for task in live:
                if not task.done():
                    task.cancel()
            await self._close_session(session, intentional=True, retire_activation=True)
            return

        if not live:
            return

        remaining = deadline - time.monotonic()
        if remaining <= 0:
            for task in live:
                if not task.done():
                    task.cancel()
            await self._close_session(session, intentional=True, retire_activation=True)
            return

        _, pending = await asyncio.wait(live, timeout=remaining)
        still_running = [task for task in pending if not task.done()]
        if still_running:
            for task in still_running:
                task.cancel()
            await self._close_session(session, intentional=True, retire_activation=True)

    async def _reclaim_orphaned_prompts(self, session: _RuntimeSession, turn: _ActiveTurn) -> None:
        """Cancel or terminate any predecessor prompt still running on the peer."""
        orphans = [
            task
            for task in turn.prompt_tasks
            if not task.done() and task not in turn.responded_prompts
        ]
        if not orphans:
            return
        turn.cancelled = True
        await self._cancel_and_drain_prompts(session, turn, orphans)

    @staticmethod
    def _complete_latest_reply(turn: _ActiveTurn) -> bool:
        prompt = turn.prompt_task
        if prompt is None or not prompt.done() or prompt.cancelled() or not "".join(turn.reply_chunks).strip():
            return False
        try:
            return prompt.result().get("stopReason") == "end_turn"
        except Exception:
            return False

    async def handle_stop(self, request: AgentRequest) -> bool:
        runtime_key = self.runtime_turn_key(request)
        session = self._sessions.get(runtime_key)
        if session is None or session.active_turn is None or session.active_turn.settled:
            request.stop_failure_reason = "not_active"
            return False

        turn = session.active_turn
        if self._complete_latest_reply(turn):
            await self._settle_turn_done(session, turn)
            return True
        turn.cancelled = True
        prompts = [turn.prompt_task] if turn.prompt_task is not None else []
        await self._cancel_and_drain_prompts(session, turn, prompts)

        if self._complete_latest_reply(turn):
            await self._settle_turn_done(session, turn)
        else:
            await self._settle_turn_stopped(turn)
        return True

    # ------------------------------------------------------------------
    # Native steering: one logical Turn owns a chain of ACP prompt requests.
    # ------------------------------------------------------------------

    @staticmethod
    def _consume_prompt_result(task: asyncio.Task[dict[str, Any]]) -> None:
        # Superseded requests have no terminal authority, including on late failure.
        if not task.cancelled():
            task.exception()

    @staticmethod
    async def _wait_prompt_chain(turn: _ActiveTurn) -> dict[str, Any]:
        while True:
            prompt = turn.prompt_task
            assert prompt is not None
            turn.prompt_changed.clear()
            changed = asyncio.create_task(turn.prompt_changed.wait())
            try:
                await asyncio.wait((prompt, changed), return_when=asyncio.FIRST_COMPLETED)
            finally:
                changed.cancel()
            if prompt is not turn.prompt_task:
                continue
            return prompt.result()

    def _live_steer_turn(self, target: ActiveSteerTarget) -> tuple[_RuntimeSession, _ActiveTurn] | None:
        session = self._sessions.get(target.runtime_key)
        turn = session.active_turn if session else None
        if (
            self._shutting_down or session is None or session.retired or session.intentional_teardown
            or not session.client.is_alive or turn is None or turn.cancelled or turn.settled
            or turn.prompt_task is None or turn.prompt_task.done()
            or turn.prompt_task in turn.responded_prompts
        ):
            return None
        if str((turn.request.context.platform_specific or {}).get("turn_token") or "") != target.logical_turn_id:
            return None
        return session, turn

    def _steer_unavailable_receipt(self, target: ActiveSteerTarget) -> SteerResult:
        session = self._sessions.get(target.runtime_key)
        if session is not None and (
            self._shutting_down or session.retired or session.intentional_teardown
            or not session.client.is_alive or (session.active_turn is not None and session.active_turn.cancelled)
        ):
            return steer_result(SteerOutcome.REFUSED, reason="runtime_closing", backend=self.name)
        return steer_result(SteerOutcome.NOT_ACTIVE, reason="not_active", backend=self.name)

    def steering_native_turn_id(self, target: ActiveSteerTarget) -> str | None:
        live = self._live_steer_turn(target)
        if live is None:
            return None
        session, turn = live
        return f"antigravity:{session.native_session_id}:{turn.turn_id}"

    @staticmethod
    def _steer_key(request: SteerRequest | SteerReconcileRequest) -> tuple[str, str, str, str]:
        return (request.target_session_id, request.expected_logical_turn_id,
                request.expected_native_turn_id, request.attempt_id)

    def _steer_receipt(self, attempt: _SteerAttempt) -> SteerResult:
        if attempt.prewrite_receipt is not None:
            return attempt.prewrite_receipt
        if attempt.write_started and attempt.predecessor.done() and not attempt.predecessor.cancelled():
            try:
                response = attempt.predecessor.result()
            except Exception:
                pass
            else:
                if response.get("stopReason") == "end_turn":
                    return steer_result(SteerOutcome.ACCEPTED, backend=self.name)
        return steer_result(SteerOutcome.UNKNOWN, reason="acceptance_unconfirmed", backend=self.name)

    def reconciliation_steer_target(self, request: SteerReconcileRequest) -> ActiveSteerTarget | None:
        attempt = self._steer_attempts.get(self._steer_key(request))
        return attempt.target if attempt else None

    async def steer_active_turn(self, request: SteerRequest, target: ActiveSteerTarget) -> SteerResult:
        if request.expected_logical_turn_id != target.logical_turn_id:
            return steer_result(SteerOutcome.REFUSED, reason="logical_turn_mismatch", backend=self.name)
        previous_attempt = self._steer_attempts.get(self._steer_key(request))
        if previous_attempt is not None:
            return self._steer_receipt(previous_attempt)
        live = self._live_steer_turn(target)
        if live is None:
            return self._steer_unavailable_receipt(target)
        if self.steering_native_turn_id(target) != request.expected_native_turn_id:
            return steer_result(SteerOutcome.REFUSED, reason="native_turn_mismatch", backend=self.name)
        if not request.attempt_id:
            return steer_result(SteerOutcome.REFUSED, reason="missing_attempt_identity", backend=self.name)
        session, turn = live
        steered_request = replace(turn.request, message=request.text, user_message=request.text, files=list(request.files))
        try:
            blocks = await self._prompt_blocks(session.client, steered_request, request.input_metadata)
        except Exception:
            return steer_result(SteerOutcome.REFUSED, reason="unsupported_content", backend=self.name)
        async with turn.steer_lock:
            previous_attempt = self._steer_attempts.get(self._steer_key(request))
            if previous_attempt is not None:
                return self._steer_receipt(previous_attempt)
            current = self._live_steer_turn(target)
            if current is None or current[1] is not turn:
                return self._steer_unavailable_receipt(target)
            assert turn.prompt_task is not None
            attempt = _SteerAttempt(target, turn.prompt_task)
            self._steer_attempts[self._steer_key(request)] = attempt
            while len(self._steer_attempts) > _MAX_STEER_ATTEMPTS:
                self._steer_attempts.pop(next(iter(self._steer_attempts)))

            def claim_prompt() -> None:
                # Runs synchronously under AcpClient's write lock immediately before stdin.write.
                current = self._live_steer_turn(target)
                if current is None or current[1] is not turn or turn.prompt_task is not attempt.predecessor:
                    raise _SteerPrewriteRejected(self._steer_unavailable_receipt(target))
                attempt.write_started = True
                if request.input_ids:
                    turn.joined.append(_Joined(request.input_ids, session.client.received))
                turn.prompt_task = attempt.prompt
                turn.prompt_changed.set()

            attempt.prompt = self._start_turn_prompt(
                session, turn, blocks, before_write=claim_prompt, attempt=attempt,
            )
            await asyncio.wait(
                (attempt.predecessor, attempt.prompt), timeout=_STEER_RECEIPT_TIMEOUT_SECONDS,
                return_when=asyncio.FIRST_COMPLETED,
            )
            if not attempt.write_started and attempt.prewrite_receipt is None:
                attempt.prompt.cancel()
                attempt.prewrite_receipt = (
                    self._steer_unavailable_receipt(target) if attempt.predecessor.done()
                    else steer_result(SteerOutcome.REFUSED, reason="write_not_started", backend=self.name)
                )
            return self._steer_receipt(attempt)

    async def reconcile_steer_attempt(self, request: SteerReconcileRequest, target: ActiveSteerTarget) -> SteerResult:
        del target
        attempt = self._steer_attempts.get(self._steer_key(request))
        if attempt is None:
            return steer_result(SteerOutcome.UNKNOWN, reason="attempt_not_found", backend=self.name)
        return self._steer_receipt(attempt)

    # ------------------------------------------------------------------
    # AgentService, Runtime Ownership, and Lifecycle Parity Hooks
    # ------------------------------------------------------------------

    async def end_session(self, base_session_id: str) -> dict[str, bool]:
        matching_keys = [
            key
            for key, session in list(self._sessions.items())
            if session.base_session_id == base_session_id
        ]
        interrupted = False
        process_killed = False
        for key in matching_keys:
            async with self._session_lock(key):
                session = self._sessions.get(key)
                if session is None:
                    continue
                turn = session.active_turn
                if turn is not None and not turn.settled:
                    interrupted = True
                    turn.cancelled = True
                    if session.client.is_alive:
                        try:
                            await session.client.session_cancel(turn.native_session_id)
                        except AcpTransportError as exc:
                            logger.debug("Antigravity session/cancel failed during end_session: %s", exc)
                    if turn.prompt_task is not None and not turn.prompt_task.done():
                        turn.prompt_task.cancel()
                    await self._settle_turn_stopped(turn)
                killed = await self._close_session(session, intentional=True, retire_activation=True)
                process_killed = process_killed or killed
        return {"interrupted": interrupted, "process_killed": process_killed}

    async def clear_sessions(self, session_key: str) -> int:
        keys_to_clear = self.runtime_turn_keys_for_session_key(session_key)
        agent_map = self.sessions.list_agent_sessions(session_key, self.name)
        stored_count = len(agent_map) if isinstance(agent_map, Mapping) else 0
        self.sessions.clear_agent_sessions(session_key, self.name)

        cleared = 0
        for key in keys_to_clear:
            async with self._session_lock(key):
                session = self._sessions.get(key)
                if session is not None:
                    await self._close_session(session, intentional=True, retire_activation=True)
                    cleared += 1
        return cleared or stored_count

    def _idle_eviction_after(self, session: _RuntimeSession, idle_timeout: float) -> float | None:
        if session.spec.renewal_epoch != self._renewal_epoch:
            return 0.0
        return idle_timeout if idle_timeout > 0 else None

    async def adopt_model_hub_catalog(self) -> None:
        """No-op for Direct-only Antigravity: each turn selects model/effort at admission."""

    async def renew_runtime(self, antigravity_config: Any, *, config_save: bool = False) -> None:
        """Adopt persisted runtime config without interrupting live turns."""
        previous = self.antigravity_config
        self.antigravity_config = antigravity_config
        if hasattr(self.controller.config, "antigravity"):
            self.controller.config.antigravity = antigravity_config
        if config_save and _launch_config_snapshot(previous) == _launch_config_snapshot(antigravity_config):
            return
        self._renewal_epoch += 1

    async def reap_runtime_generations(self) -> None:
        """Reclaim idle sessions belonging to superseded renewal epochs."""
        await self.evict_idle_transports(0.0)

    async def refresh_auth_state(self) -> None:
        """Stop all live runtimes so subsequent turns launch with fresh credentials."""
        base_session_ids = {session.base_session_id for session in self._sessions.values()}
        turn_manager = getattr(self.controller, "session_turns", None)
        release = getattr(turn_manager, "release_for_backend_refresh", None)
        if callable(release) and base_session_ids:
            await release(backend=self.name, base_session_ids=base_session_ids)

        for key in list(self._sessions.keys()):
            async with self._session_lock(key):
                session = self._sessions.get(key)
                if session is None:
                    continue
                turn = session.active_turn
                session.intentional_teardown = True
                if turn is not None and not turn.settled and turn.prompt_task is not None and not turn.prompt_task.done():
                    turn.prompt_task.cancel()
                await self._close_session(session, intentional=True, retire_activation=True)

    async def refresh_runtime_config(self, antigravity_config: Any) -> None:
        """Reload persisted runtime config and retire cached sessions."""
        self.antigravity_config = antigravity_config
        if hasattr(self.controller.config, "antigravity"):
            self.controller.config.antigravity = antigravity_config
        self._renewal_epoch += 1
        await self.refresh_auth_state()

    async def shutdown_runtime(self, settle_reason: str | None = None) -> None:
        """Shut down all Antigravity subprocesses cleanly."""
        self._shutting_down = True
        for key in list(self._sessions.keys()):
            async with self._session_lock(key):
                session = self._sessions.get(key)
                if session is None:
                    continue
                session.intentional_teardown = True
                turn = session.active_turn
                if turn is not None and not turn.settled:
                    prompt = turn.prompt_task
                    if settle_reason is None and prompt in turn.responded_prompts:
                        # end_turn can precede the processing of the last chunks.
                        # Stop the writer, not the notification worker. If the
                        # drain outlasts our budget, the runner owns retirement.
                        session.client.close_input()
                        turn.close_after_reply = True
                        await asyncio.wait({prompt}, timeout=1.0)
                        if prompt.done() and not session.retired:
                            turn.close_after_reply = False
                            await self._close_session(session)
                        continue
                    if settle_reason is None and not turn.cancelled:
                        # A service stop leaves the durable owner to startup recovery.
                        turn.settled = True
                        if prompt:
                            prompt.cancel()
                    if session.client.is_alive:
                        try:
                            await session.client.session_cancel(turn.native_session_id)
                        except AcpTransportError as exc:
                            logger.debug("Antigravity session/cancel failed during shutdown: %s", exc)
                    if turn.prompt_task is not None and not turn.prompt_task.done():
                        turn.prompt_task.cancel()
                    if settle_reason is not None:
                        await self._settle_turn_teardown(turn)
                await self._close_session(session, intentional=True, retire_activation=True)
