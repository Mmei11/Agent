"""respond：统一响应渲染、post_output hooks 执行与状态提交适配器。"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable

from backend.app.core.feature_flags import workflow_core_enabled

from backend.app.core.contracts import (
    ContentBlock,
    PendingQuestion,
    Plan,
    RespondMessage,
    RespondStatus,
    TurnContext,
    WorkflowSpec,
)
from backend.app.core.hooks import HookBus
from backend.app.storage.events import safe_append_event

DEFAULT_BLOCK_FALLBACK_TEXT = "本系统不提供确诊、处方或用药建议，请咨询专业人员。"

_STATUS_MAP: dict[str, RespondStatus] = {
    "completed": "completed",
    "risk": "risk",
    "risk_route": "risk",
    "refused": "risk",
    "need_more_info": "need_more_info",
    "error": "error",
    "degraded": "error",
    "unsafe": "error",
}


__all__ = [
    "DEFAULT_BLOCK_FALLBACK_TEXT",
    "RespondOutcome",
    "default_render_response",
    "normalize_respond_status",
    "respond",
    "workflow_core_enabled",
]


def normalize_respond_status(raw_status: str) -> RespondStatus:
    """把各路历史状态归一到 completed / risk / need_more_info / error。"""
    return _STATUS_MAP.get((raw_status or "").strip().lower(), "completed")


def _blocks_from_plan(plan: Plan) -> list[ContentBlock]:
    meta_blocks = plan.meta.get("blocks")
    if isinstance(meta_blocks, list) and meta_blocks:
        return [
            item if isinstance(item, ContentBlock) else ContentBlock.model_validate(item)
            for item in meta_blocks
        ]

    blocks: list[ContentBlock] = []
    if plan.assessment:
        blocks.append(ContentBlock(type="assessment", content=plan.assessment))
    for item in plan.advice:
        if isinstance(item, dict):
            blocks.append(
                ContentBlock(
                    type="advice",
                    condition=str(item.get("condition") or ""),
                    content=str(item.get("content") or ""),
                )
            )
    if plan.warning:
        blocks.append(ContentBlock(type="warning", content=plan.warning))
    return blocks


def default_render_response(ctx: TurnContext, plan: Plan) -> RespondMessage:
    """通用渲染器：把 Plan 映射为 RespondMessage，不依赖医疗业务细节。"""
    final_result = dict(plan.meta.get("final_result") or {})
    task_result = dict(plan.meta.get("task_result") or {})
    raw_status = str(
        plan.meta.get("status")
        or task_result.get("status")
        or final_result.get("status")
        or "completed"
    )
    status = normalize_respond_status(raw_status)

    text = str(
        plan.meta.get("rendered_text")
        or plan.meta.get("text")
        or task_result.get("summary")
        or final_result.get("next_step")
        or plan.assessment
        or ""
    )

    question: PendingQuestion | None = None
    if plan.question:
        question = PendingQuestion.model_validate(plan.question)

    suggested_replies = list(plan.meta.get("suggested_replies") or [])
    if question is not None and not suggested_replies:
        suggested_replies = list(question.options)

    return RespondMessage(
        message_id=str(plan.meta.get("message_id") or ""),
        mode=ctx.mode or "health_qa",
        status=status,
        text=text,
        blocks=_blocks_from_plan(plan),
        question=question,
        suggested_replies=suggested_replies,
        final_result=final_result,
        task_result=task_result,
        meta=dict(plan.meta.get("extra_meta") or {}),
    )


@dataclass
class RespondOutcome:
    """respond 执行结果，供图节点直接解包写回 state。"""

    message: RespondMessage
    rendered_text: str
    final_result: dict[str, Any]
    task_result: dict[str, Any]
    conversation_entry: dict[str, Any]
    pending_question: dict[str, Any] | None = None
    blocked: bool = False
    blocked_by: str = ""
    block_reason: str = ""
    block_rule: str = ""
    hook_traces: list[dict[str, Any]] = field(default_factory=list)
    hook_errors: list[dict[str, Any]] = field(default_factory=list)


def respond(
    ctx: TurnContext,
    plan: Plan,
    *,
    spec: WorkflowSpec | None = None,
    bus: HookBus | None = None,
    block_fallback_text: str = DEFAULT_BLOCK_FALLBACK_TEXT,
    block_result_builder: Callable[[str], dict[str, Any]] | None = None,
) -> RespondOutcome:
    """执行 render -> post_output hooks -> commit。"""
    renderer = spec.render_response if (spec and spec.render_response) else default_render_response
    message = renderer(ctx, plan)

    blocked = False
    blocked_by = ""
    block_reason = ""
    block_rule = ""
    hook_traces: list[dict[str, Any]] = []
    hook_errors: list[dict[str, Any]] = []

    if bus is not None:
        outcome = bus.run("post_output", ctx, message)
        hook_traces = outcome.traces
        hook_errors = outcome.errors
        if outcome.blocked:
            blocked = True
            blocked_by = outcome.blocked_by
            block_reason = outcome.reason
            block_rule = outcome.rule
            if isinstance(outcome.payload, RespondMessage) and outcome.payload.status == "error":
                message = outcome.payload
            else:
                fallback_result = (
                    block_result_builder(outcome.reason or "输出内容超出安全边界")
                    if block_result_builder
                    else {
                        "status": "error",
                        "next_step": "输出内容未通过安全检查，请咨询专业人员。",
                        "detail": outcome.reason or "输出内容超出安全边界",
                    }
                )
                message = message.model_copy(
                    update={
                        "status": "error",
                        "text": block_fallback_text,
                        "question": None,
                        "suggested_replies": [],
                        "final_result": fallback_result,
                    }
                )
        elif isinstance(outcome.payload, RespondMessage):
            message = outcome.payload

    conversation_entry: dict[str, Any] = {"role": "agent", "text": message.text}
    if ctx.mode and ctx.mode != "health_qa":
        conversation_entry["mode"] = ctx.mode

    pending_question_dump = message.question.model_dump() if message.question else None
    if ctx.session_id:
        branch_id = ctx.branch_id or "main"
        if blocked:
            safe_append_event(
                ctx.session_id,
                "hook_decision",
                {
                    "stage": "post_output",
                    "blocked": True,
                    "blocked_by": blocked_by,
                    "reason": block_reason,
                    "rule": block_rule,
                },
                branch_id=branch_id,
                turn_id=ctx.turn_id,
            )
        safe_append_event(
            ctx.session_id,
            "assistant_message",
            {
                "mode": message.mode,
                "status": message.status,
                "text": message.text,
                "pending_question": pending_question_dump,
                "suggested_replies": list(message.suggested_replies),
                "final_result": dict(message.final_result),
            },
            branch_id=branch_id,
            turn_id=ctx.turn_id,
        )
        safe_append_event(
            ctx.session_id,
            "task_state",
            {
                "mode": message.mode,
                "status": message.status,
                "pending_question": pending_question_dump,
                "final_result": dict(message.final_result),
                "rendered_text": message.text,
                "risk_flags": list(ctx.risk_flags or []),
            },
            branch_id=branch_id,
            turn_id=ctx.turn_id,
        )

    return RespondOutcome(
        message=message,
        rendered_text=message.text,
        final_result=dict(message.final_result),
        task_result=dict(message.task_result),
        conversation_entry=conversation_entry,
        pending_question=pending_question_dump,
        blocked=blocked,
        blocked_by=blocked_by,
        block_reason=block_reason,
        block_rule=block_rule,
        hook_traces=hook_traces,
        hook_errors=hook_errors,
    )
