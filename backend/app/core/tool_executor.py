"""core.tool_executor：通用工具执行器（pre_tool -> execute -> post_tool）。

本模块不认识任何具体业务工具名（如 department_route / guideline_retrieve），
所有工具白名单、按需激活与协议短路逻辑均通过 HookBus 挂载。
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from typing import Any, Callable

from backend.app.core.contracts import TurnContext, WorkflowSpec
from backend.app.core.hooks import HookBus
from backend.app.storage.events import safe_append_event
from backend.app.tools.catalog import DEFAULT_CATALOG, ToolCatalog
from backend.app.tools.contract import ToolResult


@dataclass(frozen=True)
class ToolExecRequest:
    """传递给 pre_tool hooks 的工具调用请求。"""

    tool_name: str
    tool_args: dict[str, Any] = field(default_factory=dict)
    short_circuit_data: dict[str, Any] | None = None
    source: str = "tool"

    def with_short_circuit(
        self, data: dict[str, Any], *, source: str = "hook"
    ) -> ToolExecRequest:
        return replace(self, short_circuit_data=dict(data), source=source)


@dataclass
class ToolExecOutcome:
    """工具执行器返回的归一化结果。"""

    ok: bool
    tool_name: str
    tool_args: dict[str, Any] = field(default_factory=dict)
    data: dict[str, Any] = field(default_factory=dict)
    error: str | None = None
    error_kind: str | None = None
    scope: str = "internal"
    latency_ms: int = 0
    source: str = "tool"
    blocked: bool = False
    block_reason: str = ""
    hook_traces: list[dict[str, Any]] = field(default_factory=list)
    hook_errors: list[dict[str, Any]] = field(default_factory=list)


def execute_tool(
    ctx: TurnContext,
    tool_name: str,
    tool_args: dict[str, Any] | None = None,
    *,
    spec: WorkflowSpec | None = None,
    bus: HookBus | None = None,
    catalog: ToolCatalog = DEFAULT_CATALOG,
    caller: Callable[[str, dict[str, Any]], ToolResult] | None = None,
) -> ToolExecOutcome:
    """执行一次工具调用：pre_tool hooks -> catalog/caller -> post_tool hooks。"""
    request = ToolExecRequest(
        tool_name=tool_name,
        tool_args=dict(tool_args or {}),
    )
    tool_spec = catalog.get(tool_name)
    scope = tool_spec.scope if tool_spec is not None else "internal"

    hook_traces: list[dict[str, Any]] = []
    hook_errors: list[dict[str, Any]] = []
    branch_id = ctx.branch_id or "main"

    if ctx.session_id:
        safe_append_event(
            ctx.session_id,
            "tool_call",
            {
                "tool_name": request.tool_name,
                "tool_args": dict(request.tool_args),
                "scope": scope,
            },
            branch_id=branch_id,
            turn_id=ctx.turn_id,
        )

    if bus is not None:
        pre = bus.run("pre_tool", ctx, request)
        hook_traces.extend(pre.traces)
        hook_errors.extend(pre.errors)
        if pre.blocked:
            if ctx.session_id:
                safe_append_event(
                    ctx.session_id,
                    "hook_decision",
                    {
                        "stage": "pre_tool",
                        "tool_name": request.tool_name,
                        "blocked": True,
                        "blocked_by": pre.blocked_by,
                        "reason": pre.reason,
                        "rule": pre.rule,
                    },
                    branch_id=branch_id,
                    turn_id=ctx.turn_id,
                )
            return ToolExecOutcome(
                ok=False,
                tool_name=request.tool_name,
                tool_args=request.tool_args,
                error=pre.reason or "工具调用被前置钩子拦截",
                error_kind="blocked",
                scope=scope,
                source="pre_tool",
                blocked=True,
                block_reason=pre.reason,
                hook_traces=hook_traces,
                hook_errors=hook_errors,
            )
        if isinstance(pre.payload, ToolExecRequest):
            request = pre.payload

    if request.short_circuit_data is not None:
        outcome = ToolExecOutcome(
            ok=True,
            tool_name=request.tool_name,
            tool_args=request.tool_args,
            data=dict(request.short_circuit_data),
            scope=scope,
            latency_ms=0,
            source=request.source,
            hook_traces=hook_traces,
            hook_errors=hook_errors,
        )
    else:
        invoke = caller if caller is not None else catalog.call
        result = invoke(request.tool_name, request.tool_args)
        if result.ok:
            outcome = ToolExecOutcome(
                ok=True,
                tool_name=request.tool_name,
                tool_args=request.tool_args,
                data=dict(result.data or {}),
                scope=scope,
                latency_ms=result.latency_ms,
                source="tool",
                hook_traces=hook_traces,
                hook_errors=hook_errors,
            )
        else:
            outcome = ToolExecOutcome(
                ok=False,
                tool_name=request.tool_name,
                tool_args=request.tool_args,
                error=result.error,
                error_kind=result.error_kind,
                scope=scope,
                latency_ms=result.latency_ms,
                source="tool",
                hook_traces=hook_traces,
                hook_errors=hook_errors,
            )

    if bus is not None:
        post = bus.run("post_tool", ctx, outcome)
        outcome.hook_traces.extend(post.traces)
        outcome.hook_errors.extend(post.errors)
        if post.blocked:
            outcome.ok = False
            outcome.blocked = True
            outcome.block_reason = post.reason
            outcome.error = post.reason or outcome.error or "工具结果未通过后置校验"
            outcome.error_kind = outcome.error_kind or "blocked"
            if ctx.session_id:
                safe_append_event(
                    ctx.session_id,
                    "hook_decision",
                    {
                        "stage": "post_tool",
                        "tool_name": outcome.tool_name,
                        "blocked": True,
                        "blocked_by": post.blocked_by,
                        "reason": post.reason,
                        "rule": post.rule,
                    },
                    branch_id=branch_id,
                    turn_id=ctx.turn_id,
                )
        elif isinstance(post.payload, ToolExecOutcome):
            outcome = post.payload

    if ctx.session_id:
        safe_append_event(
            ctx.session_id,
            "tool_result",
            {
                "tool_name": outcome.tool_name,
                "ok": outcome.ok,
                "error": outcome.error,
                "error_kind": outcome.error_kind,
                "scope": outcome.scope,
                "latency_ms": outcome.latency_ms,
                "source": outcome.source,
                "blocked": outcome.blocked,
                "data_keys": sorted(outcome.data.keys()) if isinstance(outcome.data, dict) else [],
            },
            branch_id=branch_id,
            turn_id=ctx.turn_id,
        )

    return outcome
