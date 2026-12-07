"""R1 单元测试：WorkflowSpec / Plan / HookBus / respond / safety_hooks / 回退开关。"""

from __future__ import annotations

import pytest

from backend.app.agent.entry import task_output
from backend.app.agent.graph import output
from backend.app.agent.state import ConsultationState
from backend.app.core.contracts import (
    Plan,
    RespondMessage,
    TurnContext,
    WorkflowSpec,
)
from backend.app.core.hooks import Hook, HookBus, HookEvent, HookResult
from backend.app.core.registry import WorkflowRegistry
from backend.app.core.respond import respond, workflow_core_enabled
from backend.app.core.safety_hooks import health_qa_post_output_hooks


def _ctx(**kwargs) -> TurnContext:
    defaults = {
        "session_id": "s-r1",
        "turn_id": 1,
        "mode": "health_qa",
        "user_message": "头痛两天",
    }
    defaults.update(kwargs)
    return TurnContext(**defaults)


def test_hook_bus_orders_by_priority_then_registration():
    seen: list[str] = []

    def _rec(name: str):
        def _handler(event: HookEvent) -> HookResult:
            seen.append(name)
            return HookResult(action="pass")

        return _handler

    bus = HookBus(
        [
            Hook(name="p20", stage="post_output", handler=_rec("p20"), priority=20),
            Hook(name="p10_a", stage="post_output", handler=_rec("p10_a"), priority=10),
            Hook(name="other_stage", stage="pre_model", handler=_rec("other"), priority=1),
            Hook(name="p10_b", stage="post_output", handler=_rec("p10_b"), priority=10),
        ]
    )

    outcome = bus.run("post_output", _ctx(), payload="hello")
    assert outcome.blocked is False
    assert seen == ["p10_a", "p10_b", "p20"]
    assert [t["hook"] for t in outcome.traces] == ["p10_a", "p10_b", "p20"]


def test_hook_bus_block_short_circuits_subsequent_hooks():
    seen: list[str] = []

    def _block(event: HookEvent) -> HookResult:
        seen.append("blocker")
        return HookResult(action="block", reason="unsafe", rule="F001")

    def _after(event: HookEvent) -> HookResult:
        seen.append("after")
        return HookResult(action="pass")

    bus = HookBus(
        [
            Hook(name="blocker", stage="post_output", handler=_block, priority=10),
            Hook(name="after", stage="post_output", handler=_after, priority=20),
        ]
    )

    outcome = bus.run("post_output", _ctx(), payload="raw")
    assert outcome.blocked is True
    assert outcome.blocked_by == "blocker"
    assert outcome.rule == "F001"
    assert seen == ["blocker"]


def test_hook_bus_replace_propagates_payload():
    def _add_prefix(event: HookEvent) -> HookResult:
        return HookResult(action="replace", payload=f"prefix:{event.payload}")

    def _add_suffix(event: HookEvent) -> HookResult:
        return HookResult(action="replace", payload=f"{event.payload}:suffix")

    bus = HookBus(
        [
            Hook(name="prefix", stage="post_output", handler=_add_prefix, priority=10),
            Hook(name="suffix", stage="post_output", handler=_add_suffix, priority=20),
        ]
    )

    outcome = bus.run("post_output", _ctx(), payload="body")
    assert outcome.blocked is False
    assert outcome.payload == "prefix:body:suffix"


def test_hook_bus_fail_close_blocks_and_stops():
    seen: list[str] = []

    def _boom(event: HookEvent) -> HookResult:
        raise RuntimeError("boom")

    def _after(event: HookEvent) -> HookResult:
        seen.append("after")
        return HookResult(action="pass")

    bus = HookBus(
        [
            Hook(
                name="safety",
                stage="post_output",
                handler=_boom,
                priority=10,
                failure_policy="fail_close",
            ),
            Hook(name="after", stage="post_output", handler=_after, priority=20),
        ]
    )

    outcome = bus.run("post_output", _ctx(), payload="ok")
    assert outcome.blocked is True
    assert outcome.blocked_by == "safety"
    assert outcome.rule == "HOOK_ERROR"
    assert len(outcome.errors) == 1
    assert seen == []


def test_hook_bus_fail_open_logs_error_and_continues():
    seen: list[str] = []

    def _boom(event: HookEvent) -> HookResult:
        raise TimeoutError("metrics timeout")

    def _after(event: HookEvent) -> HookResult:
        seen.append("after")
        return HookResult(action="pass")

    bus = HookBus(
        [
            Hook(
                name="metrics",
                stage="post_output",
                handler=_boom,
                priority=10,
                failure_policy="fail_open",
            ),
            Hook(name="after", stage="post_output", handler=_after, priority=20),
        ]
    )

    outcome = bus.run("post_output", _ctx(), payload="ok")
    assert outcome.blocked is False
    assert outcome.payload == "ok"
    assert len(outcome.errors) == 1
    assert seen == ["after"]


def test_hook_bus_skips_disabled_hook():
    bus = HookBus(
        [
            Hook(
                name="disabled",
                stage="post_output",
                handler=lambda e: HookResult(action="block", reason="should not run"),
                enabled=lambda ctx: False,
            )
        ]
    )
    outcome = bus.run("post_output", _ctx(), payload="ok")
    assert outcome.blocked is False
    assert outcome.traces[0]["action"] == "skip"


def test_workflow_registry_crud():
    registry = WorkflowRegistry()
    spec = WorkflowSpec(name="health_qa", tools=frozenset({"guideline_retrieve"}))
    registry.register(spec)
    assert registry.get("health_qa") is spec
    assert registry.require("health_qa") is spec
    assert registry.list_names() == ["health_qa"]
    with pytest.raises(KeyError):
        registry.require("missing")


@pytest.mark.parametrize(
    ("raw_status", "expected_status"),
    [
        ("completed", "completed"),
        ("risk_route", "risk"),
        ("need_more_info", "need_more_info"),
        ("error", "error"),
    ],
)
def test_respond_covers_four_statuses(raw_status: str, expected_status: str):
    plan = Plan(
        action="respond",
        meta={
            "status": raw_status,
            "rendered_text": f"status={raw_status}",
            "final_result": {"status": raw_status, "next_step": "ok"},
        },
    )
    outcome = respond(_ctx(), plan)
    assert outcome.message.status == expected_status
    assert outcome.rendered_text == f"status={raw_status}"
    assert outcome.conversation_entry == {"role": "agent", "text": f"status={raw_status}"}


def test_respond_with_question_populates_pending_question_and_replies():
    plan = Plan(
        action="respond",
        assessment="先给你初步判断",
        question={
            "slot": "red_flags",
            "text": "有没有突发剧烈头痛？",
            "why": "决定是否需要急诊",
            "impact": "disposition",
            "options": ["有", "没有", "说不清"],
            "asked_turn": 1,
            "expires_turn": 3,
        },
    )
    outcome = respond(_ctx(), plan)
    assert outcome.pending_question is not None
    assert outcome.pending_question["slot"] == "red_flags"
    assert outcome.message.suggested_replies == ["有", "没有", "说不清"]


def test_respond_custom_renderer_and_post_output_block_clears_question():
    def _custom_render(ctx: TurnContext, plan: Plan) -> RespondMessage:
        return RespondMessage(
            mode=ctx.mode,
            status="completed",
            text="自定义渲染",
            question={
                "slot": "red_flags",
                "text": "有没有发热？",
                "impact": "disposition",
                "options": ["有", "没有"],
            },
        )

    spec = WorkflowSpec(name="health_qa", render_response=_custom_render)
    bus = HookBus(
        [
            Hook(
                name="blocker",
                stage="post_output",
                handler=lambda e: HookResult(action="block", reason="越界", rule="F003"),
            )
        ]
    )
    outcome = respond(_ctx(), Plan(action="respond"), spec=spec, bus=bus)
    assert outcome.blocked is True
    assert outcome.message.status == "error"
    assert outcome.pending_question is None
    assert outcome.message.suggested_replies == []


def test_health_qa_safety_hooks_block_diagnosis():
    state = ConsultationState(
        session_id="s-safe",
        turn_id=1,
        latest_user_message="头痛",
        tool_results={"department_route": {"department": "神经内科", "hits": []}},
    )
    plan = Plan(
        action="respond",
        meta={
            "status": "completed",
            "rendered_text": "你确诊为偏头痛，建议服用布洛芬 400mg。",
            "final_result": {
                "status": "completed",
                "next_step": "你确诊为偏头痛，建议服用布洛芬 400mg。",
                "limitations": "本系统不提供确诊、处方或用药建议，请咨询专业人员。",
            },
        },
    )
    outcome = respond(_ctx(state=state), plan, bus=HookBus(health_qa_post_output_hooks()))
    assert outcome.final_result["status"] == "error"
    assert "本系统不提供确诊" in outcome.rendered_text


def test_output_and_task_output_match_between_core_and_fallback(monkeypatch):
    monkeypatch.setenv("HEALTH_QA_ANSWER_FIRST", "0")
    health_state = ConsultationState(
        session_id="s-compat-1",
        turn_id=1,
        latest_user_message="头痛两天",
        collected_facts={"主要症状": ["头痛"], "持续时间": ["两天"]},
        missing_fields=["部位"],
        tool_results={"department_route": {"department": "神经内科", "hits": []}},
    )
    monkeypatch.setenv("WORKFLOW_CORE", "1")
    assert workflow_core_enabled() is True
    core_out = output(health_state)

    monkeypatch.setenv("WORKFLOW_CORE", "0")
    assert workflow_core_enabled() is False
    legacy_out = output(health_state)

    assert core_out["rendered_text"] == legacy_out["rendered_text"]
    assert core_out["final_result"] == legacy_out["final_result"]
    assert core_out["conversation"] == legacy_out["conversation"]
    assert core_out["trace"][0]["via_core"] is True

    task_state = ConsultationState(
        session_id="s-compat-2",
        turn_id=1,
        entry_mode="report",
        task_status="need_more_info",
        task_result={
            "task": "report",
            "status": "need_more_info",
            "title": "报告解读",
            "summary": "请先上传图片或 PDF 文件。",
            "blocks": [{"type": "text", "content": "请先上传图片或 PDF 文件。"}],
            "citations": [],
            "disposition": {"level": "", "department": ""},
            "limitations": "本系统不提供确诊、处方或用药建议，请咨询专业人员。",
            "attachments": [],
        },
    )
    monkeypatch.setenv("WORKFLOW_CORE", "1")
    core_task = task_output(task_state)

    monkeypatch.setenv("WORKFLOW_CORE", "0")
    legacy_task = task_output(task_state)

    assert core_task["rendered_text"] == legacy_task["rendered_text"]
    assert core_task["final_result"] == legacy_task["final_result"]
    assert core_task["task_result"] == legacy_task["task_result"]
    assert core_task["conversation"] == legacy_task["conversation"]
    assert core_task["trace"][0]["via_core"] is True


def test_entry_route_allows_drug_confirmation_without_new_attachments():
    from backend.app.agent.entry import entry_route

    state = ConsultationState(
        session_id="s-drug-confirm",
        turn_id=2,
        entry_mode="drug",
        latest_user_message="确认，是这款药",
        attachments=[],
        task_result={"pending_candidate": "布洛芬缓释胶囊"},
    )
    out = entry_route(state)
    assert out["task_status"] == "running"
    assert out["trace"][0]["ok"] is True


def test_entry_route_allows_report_mixed_pdf_and_images():
    from backend.app.agent.entry import entry_route

    mixed_state = ConsultationState(
        session_id="s-report-mixed",
        turn_id=1,
        entry_mode="report",
        latest_user_message="请帮我综合解读",
        attachments=[
            {"file_id": "f1", "kind": "pdf", "filename": "report.pdf"},
            {"file_id": "f2", "kind": "image", "filename": "lab1.jpg"},
            {"file_id": "f3", "kind": "image", "filename": "lab2.png"},
        ],
    )
    ok_out = entry_route(mixed_state)
    assert ok_out["task_status"] == "running"
    assert ok_out["trace"][0]["ok"] is True

    two_pdfs = ConsultationState(
        session_id="s-report-2pdf",
        turn_id=1,
        entry_mode="report",
        latest_user_message="请解读",
        attachments=[
            {"file_id": "f1", "kind": "pdf", "filename": "r1.pdf"},
            {"file_id": "f2", "kind": "pdf", "filename": "r2.pdf"},
        ],
    )
    err_out = entry_route(two_pdfs)
    assert err_out["task_status"] == "need_more_info"
    assert err_out["trace"][0]["ok"] is False


def test_health_qa_and_deep_search_extract_attachments(monkeypatch):
    from backend.app.agent.intake import intake
    from backend.app.files.extractor import ExtractedDocument
    from backend.app.workflows.deep_search import workflow as ds_workflow
    from backend.app.workflows.deep_search.planner import SearchPlan

    fake_doc = ExtractedDocument(
        file_id="f-att-1",
        filename="lab.pdf",
        kind="pdf",
        text="空腹血糖 7.8 mmol/L，HbA1c 7.1%。",
        confidence=0.92,
    )
    monkeypatch.setattr(
        "backend.app.files.extractor.extract_attachments",
        lambda attachments, image_prompt: [fake_doc],
    )

    qa_state = ConsultationState(
        session_id="s-qa-att",
        turn_id=0,
        entry_mode="health_qa",
        latest_user_message="帮我看看这结果",
        attachments=[{"file_id": "f-att-1", "kind": "pdf", "filename": "lab.pdf"}],
    )
    qa_out = intake(qa_state)
    assert "空腹血糖 7.8 mmol/L" in qa_out["latest_user_message"]
    assert qa_out["conversation"][0]["text"] == "帮我看看这结果"

    captured_queries: list[str] = []
    monkeypatch.setattr(
        ds_workflow,
        "plan_search",
        lambda q: captured_queries.append(q)
        or SearchPlan(
            chinese_query="空腹血糖升高",
            english_query="elevated fasting glucose",
            sources=["lab_ref"],
        ),
    )
    monkeypatch.setattr(
        ds_workflow,
        "execute_search",
        lambda plan: {"evidences": [], "tool_results": {}},
    )
    monkeypatch.setattr(
        ds_workflow,
        "synthesize_brief",
        lambda q, plan, out: {
            "status": "completed",
            "text": "已结合附件回答",
            "blocks": [],
            "citations": [],
        },
    )
    ds_state = ConsultationState(
        session_id="s-ds-att",
        turn_id=1,
        entry_mode="deep_search",
        latest_user_message="这是什么意思？",
        attachments=[{"file_id": "f-att-1", "kind": "pdf", "filename": "lab.pdf"}],
    )
    ds_out = ds_workflow.run_deep_search(ds_state)
    assert ds_out["task_status"] == "completed"
    assert any("空腹血糖 7.8 mmol/L" in q for q in captured_queries)
