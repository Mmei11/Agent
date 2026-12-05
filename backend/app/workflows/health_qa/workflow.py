"""health_qa WorkflowSpec 定义与注册。"""

from __future__ import annotations

from backend.app.agent.state import ConsultationState
from backend.app.core.contracts import Plan, WorkflowSpec
from backend.app.core.registry import DEFAULT_WORKFLOW_REGISTRY
from backend.app.core.safety_hooks import health_qa_post_output_hooks
from backend.app.workflows.health_qa.hooks import health_qa_tool_hooks
from backend.app.workflows.health_qa.responder import render_health_qa_response

_TOOLS = frozenset({"guideline_retrieve", "red_flag_lookup", "department_route"})

HEALTH_QA_WORKFLOW = WorkflowSpec(
    name="health_qa",
    state_schema=ConsultationState,
    plan_schema=Plan,
    tools=_TOOLS,
    hooks=tuple([*health_qa_tool_hooks(_TOOLS), *health_qa_post_output_hooks()]),
    render_response=render_health_qa_response,
)

DEFAULT_WORKFLOW_REGISTRY.register(HEALTH_QA_WORKFLOW)
