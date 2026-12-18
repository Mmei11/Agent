"""drug WorkflowSpec 定义、注册与两阶段编排入口。"""

from __future__ import annotations

from backend.app.agent.state import ConsultationState
from backend.app.core.contracts import Plan, RespondMessage, TurnContext, WorkflowSpec
from backend.app.core.hooks import HookBus
from backend.app.core.registry import DEFAULT_WORKFLOW_REGISTRY
from backend.app.core.respond import respond
from backend.app.files.extractor import ATTACHMENT_IMAGE_PROMPT, extract_attachments
from backend.app.observability import current_trace
from backend.app.workflows.drug.hooks import drug_post_output_hooks
from backend.app.workflows.drug.recognizer import (
    build_confirm_or_retry_result,
    build_confirmed_label_result,
    extract_drug_query,
    is_user_confirmation,
    lookup_nmpa_drug,
)

def _render_drug_response(ctx: TurnContext, plan: Plan) -> RespondMessage:
    return RespondMessage(
        message_id=str(plan.meta.get("message_id") or ""),
        mode="drug",
        status="completed" if plan.meta.get("status") == "completed" else "need_more_info",
        text=str(plan.meta.get("rendered_text") or ""),
        blocks=list(plan.meta.get("blocks") or []),
        question=plan.question,
        suggested_replies=list(plan.meta.get("suggested_replies") or []),
        final_result=dict(plan.meta.get("final_result") or {}),
    )


DRUG_WORKFLOW = WorkflowSpec(
    name="drug",
    state_schema=ConsultationState,
    plan_schema=Plan,
    tools=frozenset({"nmpa_drug_lookup"}),
    hooks=tuple(drug_post_output_hooks()),
    render_response=_render_drug_response,
)

DEFAULT_WORKFLOW_REGISTRY.register(DRUG_WORKFLOW)


def run_drug(state: ConsultationState) -> dict:
    """执行 drug 两阶段工作流：图像识别/匹配 -> 用户确认 -> 中文说明书核对。"""
    scope = current_trace()
    trace_id = scope.trace_id if scope else ""
    user_message = (state.latest_user_message or "").strip()

    prev_candidate = "" if state.attachments else str((state.task_result or {}).get("pending_candidate") or "")
    docs = state.attachment_documents
    if docs is None:
        docs = extract_attachments(list(state.attachments or []), image_prompt=ATTACHMENT_IMAGE_PROMPT)
    labels = [doc for doc in docs if doc.content_category == "drug_label"]
    query = extract_drug_query(labels, user_message, prev_candidate=prev_candidate)
    candidate = lookup_nmpa_drug(query)

    confirmed = bool(prev_candidate) and is_user_confirmation(user_message) and candidate is not None
    if confirmed:
        result = build_confirmed_label_result(candidate)
    else:
        result = build_confirm_or_retry_result(candidate, docs, user_message)

    tool_results = {f"nmpa:{candidate['id']}": candidate} if candidate else {}
    ctx = TurnContext(
        session_id=state.session_id,
        branch_id=state.branch_id or "main",
        turn_id=state.turn_id,
        mode="drug",
        user_message=user_message,
        state=state,
        attachments=list(state.attachments or []),
        tool_results=tool_results,
    )
    render_plan = Plan(
        action="respond",
        question=result.get("question"),
        meta={
            "status": result["status"],
            "rendered_text": result["text"],
            "blocks": result["blocks"],
            "suggested_replies": result.get("suggested_replies") or [],
            "final_result": {
                "task": "drug",
                "status": result["status"],
                "title": "药盒识别",
                "summary": result["text"],
                "blocks": result["blocks"],
                "disposition": {"level": "", "department": ""},
                "limitations": "本系统不提供确诊、处方或用药建议，请咨询专业人员。",
                "attachments": list(state.attachments or []),
            },
        },
    )
    outcome = respond(
        ctx,
        render_plan,
        spec=DRUG_WORKFLOW,
        bus=HookBus(DRUG_WORKFLOW.hooks),
    )

    final_status = "completed" if outcome.message.status == "completed" else "need_more_info"
    if outcome.blocked:
        final_status = "need_more_info"

    task_result = {
        "task": "drug",
        "status": final_status,
        "title": "药盒识别",
        "summary": outcome.rendered_text,
        "blocks": [b if isinstance(b, dict) else b.model_dump() for b in outcome.message.blocks]
        or [{"type": "text", "content": outcome.rendered_text}],
        "citations": [],
        "pending_candidate": result.get("pending_candidate") or "",
        "disposition": {"level": "", "department": ""},
        "limitations": "本系统不提供确诊、处方或用药建议，请咨询专业人员。",
        "attachments": list(state.attachments or []),
    }

    return {
        "task_status": final_status,
        "task_result": task_result,
        "pending_question": result.get("question"),
        "suggested_replies": list(result.get("suggested_replies") or []),
        "tool_results": tool_results,
        "trace": [
            {
                "node": "drug",
                "ok": final_status == "completed",
                "confirmed": confirmed,
                "candidate": candidate["generic_name"] if candidate else "",
                "attachment_count": len(state.attachments or []),
                "trace_id": trace_id,
            }
        ],
    }
