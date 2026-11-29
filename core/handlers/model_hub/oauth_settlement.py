"""Bounded, credential-free diagnostics for a terminal Hub OAuth operation."""
from __future__ import annotations

import logging
import re
import time
from contextvars import ContextVar
from dataclasses import dataclass, field


@dataclass
class Settlement:
    started: float = field(default_factory=time.monotonic)
    inventory_wait: bool = False

    def emit(self, operation: str, vendor: str | None, generation: str | None, outcome: str) -> None:
        vendor = vendor if vendor in {"anthropic", "openai", "codex", "gemini", "kimi", "xai"} else "unknown"
        generation = generation if generation and re.fullmatch(r"vp_[0-9a-f]{32}", generation) else "none"
        logging.getLogger(__name__).info(
            "hub_oauth_settlement operation=%s vendor=%s generation=%s outcome=%s duration_ms=%d inventory_wait=%s",
            operation, vendor, generation, outcome, round((time.monotonic() - self.started) * 1000),
            "yes" if self.inventory_wait else "no",
        )


active_settlement: ContextVar[Settlement | None] = ContextVar("hub_oauth_settlement", default=None)


def inventory_wait_started() -> None:
    current = active_settlement.get()
    if current is not None:
        current.inventory_wait = True
