"""Custom LangGraph StateGraph wiring with PostgresSaver (Supabase PostgreSQL 17 ONLY)."""
from __future__ import annotations

import threading
from pathlib import Path
from typing import Any, Optional

import psycopg
from langgraph.checkpoint.postgres import PostgresSaver
from langgraph.graph import END, START, StateGraph
from psycopg_pool import PoolTimeout

from src.orchestrator.nodes.approval_gate import make_approval_gate_node
from src.orchestrator.nodes.event_handler import make_event_handler_node
from src.orchestrator.nodes.executor import (
    make_parallel_batch_executor_node,
    make_specialist_caller_node,
    make_tool_executor_node,
)
from src.orchestrator.nodes.intake import make_intake_node
from src.orchestrator.nodes.planner import make_planner_node
from src.orchestrator.nodes.reporter import make_reporter_node
from src.orchestrator.nodes.router import make_router_node
from src.orchestrator.nodes.side_effect import make_side_effect_node
from src.orchestrator.nodes.verifier import make_verifier_node
from src.orchestrator.state import AgentState, OrchestratorDeps
from src.storage.pg_adapter import PostgresPoolAdapter, _translate_pg_error
from src.utils.errors import DatabaseConfigError

_CKPT_SETUP_LOCK = threading.RLock()
_CKPT_SETUP_KEYS: set[str] = set()


class _CheckpointerLifecycleHandle:
    """Manages lazy PostgresSaver.setup() atop the shared PostgresPoolAdapter without opening a duplicate raw socket."""

    def __init__(self, checkpointer: PostgresSaver, adapter: PostgresPoolAdapter, *, owns_adapter: bool = False) -> None:
        self.checkpointer = checkpointer
        self.adapter = adapter
        self._owns_adapter = owns_adapter
        self._setup_key = f"{adapter.dsn}::{adapter.schema_name or 'public'}"

    def ensure_setup(self) -> None:
        self.adapter.ensure_ready()
        if not self.adapter.schema_name and self._setup_key in _CKPT_SETUP_KEYS:
            return
        with _CKPT_SETUP_LOCK:
            if not self.adapter.schema_name and self._setup_key in _CKPT_SETUP_KEYS:
                return
            try:
                self.checkpointer.setup()
            except (PoolTimeout, psycopg.OperationalError, psycopg.InterfaceError) as exc:
                raise _translate_pg_error(exc, self.adapter.masked_dsn) from exc
            _CKPT_SETUP_KEYS.add(self._setup_key)

    def close(self) -> None:
        if self._owns_adapter:
            self.adapter.close()


def build_amber_graph(
    deps: OrchestratorDeps,
    checkpoint_db_path: Path | str,
    database_url: Optional[str] = None,
    pg_schema: Optional[str] = None,
    *,
    defer_init: bool = False,
) -> tuple[Any, Any]:
    """Build and compile the unified Amber Computer LangGraph StateGraph using Supabase PostgreSQL."""
    # Reuse StateStore's shared, health-checked PostgresPoolAdapter when available to avoid
    # fragile raw unpooled connections and duplicate connection pools.
    store_adapter: Optional[PostgresPoolAdapter] = getattr(deps.store, "pg_adapter", None)
    owns_adapter = False
    if store_adapter is not None:
        adapter = store_adapter
    else:
        dsn = (database_url or "").strip()
        if not dsn.lower().startswith(("postgresql://", "postgres://")):
            from src.config import get_settings

            dsn = (get_settings().database_url or "").strip()
        if not dsn.lower().startswith(("postgresql://", "postgres://")):
            raise DatabaseConfigError(
                "DATABASE_URL (Supabase PostgreSQL 17) is required for LangGraph PostgresSaver; SQLite is disabled."
            )
        adapter = PostgresPoolAdapter(dsn, schema_name=pg_schema, defer_init=defer_init)
        owns_adapter = True

    checkpointer = PostgresSaver(adapter.pool)
    ckpt_handle = _CheckpointerLifecycleHandle(checkpointer, adapter, owns_adapter=owns_adapter)
    if not defer_init:
        ckpt_handle.ensure_setup()

    builder = StateGraph(AgentState)

    builder.add_node("intake_and_sync", make_intake_node(deps))
    builder.add_node("event_handler", make_event_handler_node(deps))
    builder.add_node("planner", make_planner_node(deps))
    builder.add_node("router", make_router_node(deps))
    builder.add_node("tool_executor", make_tool_executor_node(deps))
    builder.add_node("specialist_caller", make_specialist_caller_node(deps))
    builder.add_node("parallel_executor", make_parallel_batch_executor_node(deps))
    builder.add_node("verifier", make_verifier_node(deps))
    builder.add_node("approval_gate", make_approval_gate_node(deps))
    builder.add_node("side_effect_executor", make_side_effect_node(deps))
    builder.add_node("reporter", make_reporter_node(deps))

    # Entry -> intake_and_sync
    builder.add_edge(START, "intake_and_sync")

    # intake_and_sync -> event_handler | planner | router
    builder.add_conditional_edges(
        "intake_and_sync",
        lambda s: s.get("active_route") or "router",
        {
            "event_handler": "event_handler",
            "planner": "planner",
            "router": "router",
        },
    )

    # event_handler -> planner | router
    builder.add_conditional_edges(
        "event_handler",
        lambda s: s.get("active_route") or "planner",
        {
            "planner": "planner",
            "router": "router",
        },
    )

    # planner -> router | approval_gate (if structured output failed after retry -> human escalation)
    builder.add_conditional_edges(
        "planner",
        lambda s: s.get("active_route") or "router",
        {
            "router": "router",
            "approval_gate": "approval_gate",
        },
    )

    # router -> read_tool | synthesis | specialist | parallel_batch | approval_gate | router (dup skip) | event_handler | planner | reporter
    def _route_from_router(s: AgentState) -> str:
        nxt = s.get("active_route")
        allowed = {"read_tool", "synthesis", "specialist", "parallel_batch", "approval_gate", "router", "event_handler", "planner", "report"}
        if nxt not in allowed:
            raise ValueError(f"Unsupported router active_route: {nxt!r}")
        return nxt

    builder.add_conditional_edges(
        "router",
        _route_from_router,
        {
            "read_tool": "tool_executor",
            "synthesis": "tool_executor",
            "specialist": "specialist_caller",
            "parallel_batch": "parallel_executor",
            "approval_gate": "approval_gate",
            "router": "router",
            "event_handler": "event_handler",
            "planner": "planner",
            "report": "reporter",
        },
    )

    # executors -> verifier
    builder.add_edge("tool_executor", "verifier")
    builder.add_edge("specialist_caller", "verifier")
    builder.add_edge("parallel_executor", "verifier")

    # verifier -> router | approval_gate | planner
    builder.add_conditional_edges(
        "verifier",
        lambda s: s.get("active_route") or "router",
        {
            "router": "router",
            "approval_gate": "approval_gate",
            "planner": "planner",
        },
    )

    # approval_gate -> side_effect_executor | planner | router
    builder.add_conditional_edges(
        "approval_gate",
        lambda s: s.get("active_route") or "router",
        {
            "side_effect": "side_effect_executor",
            "planner": "planner",
            "router": "router",
        },
    )

    # side_effect_executor -> router | planner
    builder.add_conditional_edges(
        "side_effect_executor",
        lambda s: s.get("active_route") or "router",
        {
            "router": "router",
            "planner": "planner",
        },
    )

    # reporter -> END
    builder.add_edge("reporter", END)

    compiled = builder.compile(checkpointer=checkpointer)
    return compiled, ckpt_handle
