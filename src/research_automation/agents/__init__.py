from __future__ import annotations

from typing import Any

from ..util import UserError
from .base import Agent, AgentContext, AgentError, TurnState, TurnStatus

__all__ = ["Agent", "AgentContext", "AgentError", "TurnState", "TurnStatus", "create_agent"]


def create_agent(role: str, config: dict[str, Any], ctx: AgentContext) -> Agent:
    backend = config.get("backend")
    if backend == "mock":
        from .mock import MockManager, MockWorker

        return (MockManager if role == "manager" else MockWorker)(role, config, ctx)
    if backend == "orca":
        from .orca import OrcaChatAgent

        return OrcaChatAgent(role, config, ctx)
    raise UserError(f"[{role}] の backend「{backend}」には対応していません（mock か orca）")
