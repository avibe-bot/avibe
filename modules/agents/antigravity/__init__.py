"""Antigravity agent backend. Auth and model probes do not need the agent."""
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from modules.agents.antigravity.agent import AntigravityAgent

__all__ = ['AntigravityAgent']


def __getattr__(name: str):
    if name == 'AntigravityAgent':
        from modules.agents.antigravity.agent import AntigravityAgent

        return AntigravityAgent
    raise AttributeError(name)
