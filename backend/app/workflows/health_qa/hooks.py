"""health_qa 工作流专属 pre_tool / post_tool 钩子。"""

from __future__ import annotations

from backend.app.core.hooks import Hook, HookEvent, HookResult
from backend.app.core.safety_hooks import on_request_tool_hook, workflow_tool_allowlist_hook
from backend.app.core.tool_executor import ToolExecRequest
from backend.app.skills.context import skill_for
from backend.app.tools.knowledge_tools import DEPARTMENT_ROUTE


def health_qa_preferred_department_hook() -> Hook:
    """临床协议已指定 preferred_department 时，直接短路返回协议科室。"""

    def _handler(event: HookEvent) -> HookResult:
        req = event.payload
        if not isinstance(req, ToolExecRequest):
            return HookResult(action="pass")
        if req.tool_name != DEPARTMENT_ROUTE or event.context.state is None:
            return HookResult(action="pass")

        preferred = skill_for(event.context.state).manifest.preferred_department
        if not preferred:
            return HookResult(action="pass")

        return HookResult(
            action="replace",
            payload=req.with_short_circuit(
                {"department": preferred, "reason": "protocol", "hits": []},
                source="protocol",
            ),
            trace={"department": preferred, "source": "protocol"},
        )

    return Hook(
        name="health_qa_preferred_department",
        stage="pre_tool",
        handler=_handler,
        priority=30,
        failure_policy="fail_open",
    )


def health_qa_tool_hooks(allowed_tools: frozenset[str] | None = None) -> list[Hook]:
    """构建 health_qa 的工具生命周期钩子。"""
    hooks: list[Hook] = []
    if allowed_tools is not None:
        hooks.append(workflow_tool_allowlist_hook(allowed_tools))
    hooks.append(on_request_tool_hook())
    hooks.append(health_qa_preferred_department_hook())
    return hooks
