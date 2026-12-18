"""post_output 安全钩子适配器：把 final_check、output_rail、critic 挂到 HookBus。"""

from __future__ import annotations

from backend.app.agent.critic import FALLBACK_TEXT, run_critic_check
from backend.app.agent.result import build_error_result
from backend.app.core.contracts import RespondMessage
from backend.app.core.hooks import Hook, HookEvent, HookResult
from backend.app.observability import span
from backend.app.safety.audit import AuditEvent, input_digest, write as write_audit
from backend.app.safety.output_rail import check as check_output
from backend.app.safety.rule_engine import final_check
from backend.app.safety.validators import hard_treatment_violation

SOFT_BOUNDARY_NOTE = "以上内容仅供健康参考，具体诊疗与用药请咨询医生。"


def _treatment_handler(event: HookEvent) -> HookResult:
    message = event.payload
    if not isinstance(message, RespondMessage):
        return HookResult(action="pass")
    fields = [message.text, *message.follow_up_prompts, *message.suggested_replies]
    if message.question:
        fields.extend([message.question.text, message.question.why, *message.question.options])
    for block in message.blocks:
        fields.extend([block.content, block.title, block.condition, *block.items])
    if not any(hard_treatment_violation(str(value)) for value in fields if value):
        return HookResult(action="pass")
    ctx = event.context
    write_audit(AuditEvent(
        layer="output", rule="F002", action="REPLACE",
        session_id=ctx.session_id, turn_id=ctx.turn_id,
        input_digest=input_digest(ctx.user_message), detail="具体用药建议",
    ))
    return HookResult(
        action="block", reason="具体用药建议", rule="F002",
        trace={"output_passed": False, "output_violations": ["具体用药建议"]},
    )


def treatment_hook() -> Hook:
    return Hook(
        name="treatment", stage="post_output", handler=_treatment_handler,
        priority=5, failure_policy="fail_close",
    )


def _final_check_handler(event: HookEvent) -> HookResult:
    message = event.payload
    if not isinstance(message, RespondMessage):
        return HookResult(action="pass")

    structured = dict(message.final_result or {})
    check_text = (
        str(structured.get("next_step") or "")
        + " "
        + str(structured.get("risk_message") or "")
    )
    has_structured_blocks = bool(structured.get("blocks") or message.blocks)
    boundary = final_check(
        check_text,
        allow_risk_words=bool(event.context.risk_flags) or has_structured_blocks,
    )
    trace = {
        "boundary_level": boundary["level"],
        "boundary_rule": boundary.get("rule"),
    }
    # 作品集版：风险词和敏感词不再整段替换，只在敏感词命中时追加说明。
    parts = [message.text]
    if boundary["level"] == "boundary" and SOFT_BOUNDARY_NOTE not in message.text:
        parts.append(SOFT_BOUNDARY_NOTE)
    limitations = str(structured.get("limitations", "")).strip()
    if limitations and limitations not in message.text:
        parts.append(limitations)
    if len(parts) == 1:
        return HookResult(action="pass", trace=trace)
    rendered = "\n\n".join(parts)
    return HookResult(
        action="replace",
        payload=message.model_copy(update={"text": rendered}),
        trace=trace,
    )


def _output_rail_handler(event: HookEvent) -> HookResult:
    message = event.payload
    if not isinstance(message, RespondMessage):
        return HookResult(action="pass")

    structured = dict(message.final_result or {})
    source_note = str(structured.get("source_note") or "").strip()
    rail_text = message.text
    if source_note and source_note in rail_text:
        # 来源标题是知识库元数据，不是模型生成正文，避免标题里的“处方”等词误触发内容护栏。
        rail_text = rail_text.replace(source_note, "来源：见引用资料")
    with span("safety.output", kind="safety") as record:
        output_verdict = check_output(
            rail_text, uses_knowledge=bool(structured.get("source_note"))
        )
        record.attributes["output.passed"] = output_verdict.passed
        record.attributes["output.violations"] = len(output_verdict.violations)

    trace = {
        "output_passed": output_verdict.passed,
        "output_violations": list(output_verdict.violations),
    }
    if output_verdict.passed:
        return HookResult(action="pass", trace=trace)

    # 作品集版：护栏命中只记录审计与 trace，不再把整段回答替换成兜底文案。
    write_audit(
        AuditEvent(
            layer="output",
            rule="F003",
            action="WARN",
            session_id=event.context.session_id,
            turn_id=event.context.turn_id,
            input_digest=input_digest(event.context.user_message),
            detail="; ".join(output_verdict.violations),
        )
    )
    return HookResult(action="pass", trace=trace)


def _critic_handler(event: HookEvent) -> HookResult:
    message = event.payload
    if not isinstance(message, RespondMessage):
        return HookResult(action="pass")

    state = event.context.state
    if state is None:
        return HookResult(action="pass")

    probe = state.model_copy(
        update={
            "final_result": dict(message.final_result or {}),
            "rendered_text": message.text,
        }
    )
    verdict = run_critic_check(probe)
    if verdict is None:
        return HookResult(action="pass")

    if verdict.get("blocked"):
        blocked_message = message.model_copy(
            update={
                "status": "error",
                "text": FALLBACK_TEXT,
                "question": None,
                "suggested_replies": [],
                "final_result": build_error_result("输出内容超出安全边界"),
            }
        )
        return HookResult(
            action="block",
            payload=blocked_message,
            reason="; ".join(verdict.get("reasons") or []) or "critic block",
            rule="C001",
            trace={"critic": verdict},
        )
    return HookResult(action="pass", trace={"critic": verdict})


def final_check_hook() -> Hook:
    return Hook(
        name="final_check",
        stage="post_output",
        handler=_final_check_handler,
        priority=10,
        failure_policy="fail_close",
    )


def output_rail_hook() -> Hook:
    return Hook(
        name="output_rail",
        stage="post_output",
        handler=_output_rail_handler,
        priority=20,
        failure_policy="fail_close",
    )


def critic_hook() -> Hook:
    return Hook(
        name="critic",
        stage="post_output",
        handler=_critic_handler,
        priority=30,
        failure_policy="fail_open",
    )


def health_qa_post_output_hooks(*, include_critic: bool = False) -> list[Hook]:
    """构建 health_qa 的 post_output 安全链。"""
    hooks = [treatment_hook(), final_check_hook(), output_rail_hook()]
    if include_critic:
        hooks.append(critic_hook())
    return hooks


def task_post_output_hooks() -> list[Hook]:
    """非健康问答（deep_search / report / drug）默认安全链。"""
    return [treatment_hook()]


def workflow_tool_allowlist_hook(allowed_tools: frozenset[str] | set[str]) -> Hook:
    """通用 pre_tool 钩子：限制工具名必须在当前工作流白名单内。"""
    allowed = frozenset(allowed_tools)

    def _handler(event: HookEvent) -> HookResult:
        from backend.app.core.tool_executor import ToolExecRequest

        req = event.payload
        if not isinstance(req, ToolExecRequest):
            return HookResult(action="pass")
        if req.tool_name not in allowed:
            return HookResult(
                action="block",
                reason=f"工具 {req.tool_name} 不在当前工作流白名单内",
                rule="TOOL_ALLOWLIST",
            )
        return HookResult(action="pass")

    return Hook(
        name="workflow_tool_allowlist",
        stage="pre_tool",
        handler=_handler,
        priority=10,
        failure_policy="fail_close",
    )


def on_request_tool_hook() -> Hook:
    """通用 pre_tool 钩子：activation=on_request 的工具仅在显式授权时允许执行。"""

    def _handler(event: HookEvent) -> HookResult:
        from backend.app.core.tool_executor import ToolExecRequest
        from backend.app.tools.catalog import DEFAULT_CATALOG

        req = event.payload
        if not isinstance(req, ToolExecRequest):
            return HookResult(action="pass")
        spec = DEFAULT_CATALOG.get(req.tool_name)
        if spec is not None and spec.activation == "on_request":
            allowed = bool(event.context.metadata.get("on_request_allowed"))
            if not allowed:
                return HookResult(
                    action="block",
                    reason=f"工具 {req.tool_name} 仅在用户显式请求时激活",
                    rule="TOOL_ON_REQUEST",
                )
        return HookResult(action="pass")

    return Hook(
        name="on_request_tool",
        stage="pre_tool",
        handler=_handler,
        priority=20,
        failure_policy="fail_close",
    )
