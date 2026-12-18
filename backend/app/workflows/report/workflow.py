"""report WorkflowSpec 定义、注册与编排入口。"""

from __future__ import annotations

from backend.app.agent.state import ConsultationState
from backend.app.core.contracts import Plan, RespondMessage, TurnContext, WorkflowSpec
from backend.app.core.hooks import HookBus
from backend.app.core.registry import DEFAULT_WORKFLOW_REGISTRY
from backend.app.core.respond import respond
from backend.app.files.extractor import ATTACHMENT_IMAGE_PROMPT, extract_attachments
from backend.app.observability import current_trace
from backend.app.workflows.report.analyzer import (
    build_report_explanation,
    evaluate_indicators,
    extract_report_indicators,
)
from backend.app.workflows.report.hooks import report_post_output_hooks

def _render_report_response(ctx: TurnContext, plan: Plan) -> RespondMessage:
    return RespondMessage(
        message_id=str(plan.meta.get("message_id") or ""),
        mode="report",
        status="completed" if plan.meta.get("status") == "completed" else "need_more_info",
        text=str(plan.meta.get("rendered_text") or ""),
        blocks=list(plan.meta.get("blocks") or []),
        final_result=dict(plan.meta.get("final_result") or {}),
    )


REPORT_WORKFLOW = WorkflowSpec(
    name="report",
    state_schema=ConsultationState,
    plan_schema=Plan,
    tools=frozenset({"clinical_lab_reference"}),
    hooks=tuple(report_post_output_hooks()),
    render_response=_render_report_response,
)

DEFAULT_WORKFLOW_REGISTRY.register(REPORT_WORKFLOW)


def run_report(state: ConsultationState) -> dict:
    """执行 report 工作流：附件提取 -> 指标解析 -> 参考范围与危急值核查 -> 解释 -> hooks。"""
    scope = current_trace()
    trace_id = scope.trace_id if scope else ""
    user_message = (state.latest_user_message or "").strip()

    effective_attachments = list(
        state.attachments or (state.task_result or {}).get("attachments") or []
    )
    docs = state.attachment_documents
    if docs is None:
        docs = extract_attachments(effective_attachments, image_prompt=ATTACHMENT_IMAGE_PROMPT)
    report_texts = [doc.text for doc in docs if doc.content_category == "lab_report"]
    combined_text = "\n\n".join(
        part for part in [*report_texts, user_message] if part
    )
    extracted = extract_report_indicators(combined_text)
    eval_result = evaluate_indicators(extracted.indicators)
    brief = build_report_explanation(user_message, docs, eval_result)

    ctx = TurnContext(
        session_id=state.session_id,
        branch_id=state.branch_id or "main",
        turn_id=state.turn_id,
        mode="report",
        user_message=user_message,
        state=state,
        attachments=effective_attachments,
        tool_results=eval_result["tool_results"],
    )
    render_plan = Plan(
        action="respond",
        meta={
            "status": brief["status"],
            "rendered_text": brief["text"],
            "blocks": brief["blocks"],
            "final_result": {
                "task": "report",
                "status": brief["status"],
                "title": "报告解读",
                "summary": brief["text"],
                "blocks": brief["blocks"],
                "disposition": {"level": brief["disposition"], "department": ""},
                "limitations": "本系统不提供确诊、处方或用药建议，请咨询专业人员。",
                "attachments": effective_attachments,
            },
        },
    )
    outcome = respond(
        ctx,
        render_plan,
        spec=REPORT_WORKFLOW,
        bus=HookBus(REPORT_WORKFLOW.hooks),
    )

    final_status = "completed" if outcome.message.status == "completed" else "need_more_info"
    if outcome.blocked:
        final_status = "need_more_info"

    task_result = {
        "task": "report",
        "status": final_status,
        "title": "报告解读",
        "summary": outcome.rendered_text,
        "blocks": [b if isinstance(b, dict) else b.model_dump() for b in outcome.message.blocks]
        or [{"type": "text", "content": outcome.rendered_text}],
        "citations": [],
        "disposition": {"level": brief["disposition"], "department": ""},
        "limitations": "本系统不提供确诊、处方或用药建议，请咨询专业人员。",
        "attachments": effective_attachments,
    }

    return {
        "task_status": final_status,
        "task_result": task_result,
        "tool_results": eval_result["tool_results"],
        "trace": [
            {
                "node": "report",
                "ok": final_status == "completed",
                "attachment_count": len(state.attachments or []),
                "indicator_count": len(extracted.indicators),
                "critical_count": len(eval_result["critical_items"]),
                "trace_id": trace_id,
            }
        ],
    }
