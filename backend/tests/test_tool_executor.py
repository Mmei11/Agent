"""R3-A 单元测试：core.tool_executor 与 pre_tool / post_tool hooks。"""

from __future__ import annotations

from backend.app.agent import graph as graph_module
from backend.app.agent.state import ConsultationState
from backend.app.core.contracts import TurnContext
from backend.app.core.hooks import Hook, HookBus, HookEvent, HookResult
from backend.app.core.safety_hooks import (
    on_request_tool_hook,
    workflow_tool_allowlist_hook,
)
from backend.app.core.tool_executor import ToolExecOutcome, execute_tool
from backend.app.tools.contract import ToolResult
from backend.app.workflows.health_qa.hooks import health_qa_tool_hooks


def _ctx(state=None, **metadata) -> TurnContext:
    return TurnContext(
        session_id="s-r3a",
        turn_id=1,
        mode="health_qa",
        user_message="测试工具执行",
        state=state,
        metadata=metadata,
    )


def test_execute_tool_allowlist_blocks_disallowed_tool():
    called = []
    bus = HookBus([workflow_tool_allowlist_hook({"guideline_retrieve"})])
    outcome = execute_tool(
        _ctx(),
        "department_route",
        {"query": "头痛"},
        bus=bus,
        caller=lambda name, args: called.append(name) or ToolResult(ok=True, name=name, data={}),
    )
    assert outcome.ok is False
    assert outcome.blocked is True
    assert outcome.error_kind == "blocked"
    assert called == []


def test_execute_tool_on_request_gate_blocks_without_authorization():
    called = []
    bus = HookBus([on_request_tool_hook()])

    # 1. 未授权时拦截 department_route (activation="on_request")
    blocked = execute_tool(
        _ctx(on_request_allowed=False),
        "department_route",
        {"query": "头痛"},
        bus=bus,
        caller=lambda name, args: called.append(name) or ToolResult(ok=True, name=name, data={}),
    )
    assert blocked.ok is False
    assert blocked.blocked is True
    assert called == []

    # 2. 显式授权后放行
    allowed = execute_tool(
        _ctx(on_request_allowed=True),
        "department_route",
        {"query": "头痛"},
        bus=bus,
        caller=lambda name, args: called.append(name) or ToolResult(ok=True, name=name, data={"department": "神经内科"}),
    )
    assert allowed.ok is True
    assert allowed.data["department"] == "神经内科"
    assert called == ["department_route"]


def test_health_qa_preferred_department_hook_short_circuits_without_calling_tool():
    called = []
    state = ConsultationState(
        skill="pediatric_fever",
        latest_user_message="孩子发烧两天，挂什么科",
        department_intent=True,
    )
    bus = HookBus(health_qa_tool_hooks(frozenset({"department_route", "guideline_retrieve"})))
    outcome = execute_tool(
        _ctx(state=state, on_request_allowed=True),
        "department_route",
        {"query": "发烧"},
        bus=bus,
        caller=lambda name, args: called.append(name) or ToolResult(ok=True, name=name, data={}),
    )
    assert outcome.ok is True
    assert outcome.source == "protocol"
    assert outcome.data == {"department": "儿科", "reason": "protocol", "hits": []}
    assert called == []


def test_execute_tool_runs_post_tool_hooks():
    def _post_annotate(event: HookEvent) -> HookResult:
        out = event.payload
        assert isinstance(out, ToolExecOutcome)
        out.data["annotated"] = True
        return HookResult(action="replace", payload=out)

    bus = HookBus([Hook(name="annotator", stage="post_tool", handler=_post_annotate)])
    outcome = execute_tool(
        _ctx(),
        "guideline_retrieve",
        {"query": "头痛"},
        bus=bus,
        caller=lambda name, args: ToolResult(ok=True, name=name, data={"hits": []}),
    )
    assert outcome.ok is True
    assert outcome.data["annotated"] is True


def test_graph_tool_node_works_with_core_and_fallback(monkeypatch):
    state = ConsultationState(
        latest_user_message="我头痛三天了，挂什么科",
        collected_facts={"主要症状": ["头痛"]},
        department_intent=True,
        next_tool="guideline_retrieve",
        next_tool_args={"query": "头痛"},
    )
    monkeypatch.setattr(
        graph_module,
        "call_tool",
        lambda name, args: ToolResult(ok=True, name=name, data={"no_match": False, "hits": []}, latency_ms=3),
    )

    monkeypatch.setenv("WORKFLOW_CORE", "1")
    core_res = graph_module.tool(state)
    assert core_res["trace"][0]["via_core"] is True
    assert core_res["tool_call_count"] == 1
    assert "guideline_retrieve" in core_res["tool_results"]

    monkeypatch.setenv("WORKFLOW_CORE", "0")
    legacy_res = graph_module.tool(state)
    assert "via_core" not in legacy_res["trace"][0]
    assert legacy_res["tool_results"] == core_res["tool_results"]
