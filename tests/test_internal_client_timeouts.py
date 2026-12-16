"""Transport deadlines must outlast the operations they wait on."""

import inspect
import re
from pathlib import Path

from vibe.model_hub_client import MODEL_HUB_RPC_TIMEOUT_SECONDS
from vibe.runtime import SERVICE_SLOW_START_TIMEOUT_SECONDS


def test_configured_retirement_finishes_inside_the_receipt_deadline() -> None:
    from core.configured_backend_runtime import CONTROLLER_SHUTDOWN_SECONDS, INTERRUPT_SECONDS, RECONCILE_SECONDS
    from modules.agents.acp.agent import CLOSE_EOF_SECONDS, CLOSE_TERM_SECONDS, SHUTDOWN_SECONDS
    from vibe.internal_client import reconcile_agent_backends

    transport = inspect.signature(reconcile_agent_backends).parameters["timeout"].default
    assert CLOSE_EOF_SECONDS + CLOSE_TERM_SECONDS < SHUTDOWN_SECONDS < CONTROLLER_SHUTDOWN_SECONDS
    assert INTERRUPT_SECONDS + SHUTDOWN_SECONDS < RECONCILE_SECONDS < transport


def test_dependency_poller_outlasts_every_install_transport() -> None:
    source = (Path(__file__).resolve().parents[1] / "ui/src/lib/apiClient/domains/modelsApi.ts").read_text()
    match = re.search(r"startAndPollDependencyInstall[\s\S]{0,600}?Date\.now\(\) \+ ([\d_]+)", source)
    assert match, "could not locate dependency install poll deadline"
    budget = int(match.group(1).replace("_", "")) / 1000
    assert SERVICE_SLOW_START_TIMEOUT_SECONDS + MODEL_HUB_RPC_TIMEOUT_SECONDS < budget


def test_opencode_major_upgrade_transport_covers_install_poll_budget() -> None:
    from vibe import api
    from vibe.internal_client import run_opencode_major_upgrade_sync

    transport = inspect.signature(run_opencode_major_upgrade_sync).parameters["timeout"].default
    assert transport >= api._AGENT_INSTALL_POLL_TIMEOUT_SECONDS
