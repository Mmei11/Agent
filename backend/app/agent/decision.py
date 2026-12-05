"""Phase C：决策、置信度闸门与工具校验。案例均为虚构。"""

import os
from dataclasses import dataclass, field, replace

from pydantic import ValidationError

from backend.app.agent.followup import select_next_field
from backend.app.agent.general import (
    GENERAL_TOPIC_HINTS,
    is_date_question,
    is_stop_phrase,
    looks_like_followup_answer,
)
from backend.app.agent.intake import compute_missing
from backend.app.agent.session_info import is_session_info_query
from backend.app.agent.state import ConsultationState
from backend.app.skills.context import allowed_tools, skill_for
from backend.app.skills.registry import DEFAULT_NAME, list_skill_summaries
from backend.app.skills.router import route_rule
from backend.app.tools.catalog import DEFAULT_CATALOG, ToolCatalog
from backend.app.tools.contract import ToolSpec
from backend.app.workflows.health_qa.policy import health_qa_answer_first_enabled

# 低于这个分数，模型的动作不执行，改由规则决策。
MIN_CONFIDENCE = 0.6
# 单轮最多调用几次工具；防止模型在 decision → tool 之间来回循环。
MAX_TOOL_CALLS = 3

FOLLOWUP_DECLINE_PHRASES = (
    "拒绝补充",
    "拒绝回答",
    "不愿补充",
    "不愿回答",
    "不想补充",
    "不想回答",
    "不想继续说",
    "不再补充",
)


@dataclass(frozen=True)
class Decision:
    """一次决策的归一化结果：模型和规则共用同一种返回形状。"""

    action: str
    reason: str = ""
    confidence: float | None = None
    skill_name: str = ""
    tool_name: str = ""
    tool_args: dict = field(default_factory=dict)
    usage: dict = field(default_factory=dict)


def user_declined_followup(message: str) -> bool:
    """Detect explicit refusal phrases so the graph can stop ordinary follow-up."""
    return any(phrase in message for phrase in FOLLOWUP_DECLINE_PHRASES)


def is_general_chat(state: ConsultationState) -> bool:
    """健康问答里的普通寒暄/身份/日期/致谢；短回答仍留在医疗链路。"""
    if (state.entry_mode or "health_qa") != "health_qa":
        return False
    text = (state.latest_user_message or "").strip()
    if not text:
        return False

    # 已有追问上下文或待确认问题时，短回答优先当作医疗回答，不能误判成寒暄。
    if state.pending_question or (state.skill and state.missing_fields):
        from backend.app.agent.general import looks_like_followup_answer

        if state.pending_question and len(text) <= 20:
            return False
        if looks_like_followup_answer(text):
            return False

    if is_date_question(text) or is_session_info_query(text):
        return True
    if is_stop_phrase(text):
        return True
    if any(hint in text for hint in GENERAL_TOPIC_HINTS):
        return True
    if len(text) <= 20 and any(
        phrase in text
        for phrase in ("你好", "您好", "早上好", "晚上好", "谢谢", "你是谁", "你能做什么", "在吗")
    ):
        return True
    return False


def query_from_facts(collected_facts: dict) -> str:
    """把已收集字段拼成一句检索问句；没有事实时返回空串。"""
    parts: list[str] = []
    for values in collected_facts.values():
        if isinstance(values, list):
            parts.extend(str(value) for value in values if value)
        elif values:
            parts.append(str(values))
    return " ".join(parts).strip()


def missing_for_skill(state: ConsultationState, skill_name: str) -> list[str]:
    manifest = skill_for(state, skill_name).manifest
    return compute_missing(state.collected_facts, manifest.required_fields)


def max_followups_for_skill(
    state: ConsultationState, skill_name: str, default: int = 3
) -> int:
    return skill_for(state, skill_name).manifest.max_questions or default


def validate_skill_choice(
    state: ConsultationState, chosen: str, suggested: str
) -> str:
    """把模型选的协议限制在目录内，并防止每轮来回跳协议。"""
    names = {summary.name for summary in list_skill_summaries()} | {DEFAULT_NAME}
    selected = (chosen or suggested or state.skill or DEFAULT_NAME).strip()
    if selected not in names:
        selected = suggested or state.skill or DEFAULT_NAME

    current = state.skill or ""
    if not current or selected == current:
        return selected
    if current != DEFAULT_NAME:
        priorities = {
            summary.name: summary.priority for summary in list_skill_summaries()
        }
        # 已有高优先级专病协议（如 pediatric_fever=1）时，不被伴随症状（如“有咳嗽”）降级切走。
        if priorities.get(selected, 999) > priorities.get(current, 999):
            return current
    if state.turn_kind == "reassess":
        return selected
    if selected == suggested or route_rule(state.latest_user_message) == selected:
        return selected
    # 当前已有协议、用户没有明确新主诉、规则也不支持切换：保持当前协议。
    return current


def _default_tool(
    state: ConsultationState, catalog: ToolCatalog, skill_name: str = ""
) -> ToolSpec | None:
    """按目录顺序找当前技能允许、且还没调用过的只读工具。"""
    allowed = allowed_tools(state, skill_name)
    answer_first = health_qa_answer_first_enabled()
    include_on_request = state.department_intent if answer_first else True
    if answer_first and state.department_intent and "department_route" in allowed:
        dept_spec = catalog.get("department_route")
        if dept_spec is not None and "department_route" not in state.tool_results:
            return dept_spec
    for spec in catalog.auto_callable(include_on_request=include_on_request):
        if spec.name in allowed and spec.name not in state.tool_results:
            return spec
    return None


def _tool_called(state: ConsultationState, skill_name: str = "") -> bool:
    """当前技能允许的工具里，是否至少调用过一个。"""
    allowed = allowed_tools(state, skill_name)
    return any(name in allowed for name in state.tool_results)


def _resolve_tool(
    name: str, state: ConsultationState, catalog: ToolCatalog, skill_name: str = ""
) -> ToolSpec | None:
    """把模型给的工具名解析成可执行的契约；不合法时按保守规则回退。"""
    if state.tool_call_count >= MAX_TOOL_CALLS:
        return None
    answer_first = health_qa_answer_first_enabled()
    if not name:
        # 模型说 CALL_TOOL 但没给名字：没有历史工具时用默认工具，否则收束。
        return None if state.tool_results else _default_tool(state, catalog, skill_name)

    spec = catalog.get(name)
    on_request_ok = (
        True
        if not answer_first or spec is None or spec.activation != "on_request"
        else state.department_intent
    )
    if (
        spec
        and spec.auto_callable
        and on_request_ok
        and name in allowed_tools(state, skill_name)
        and name not in state.tool_results
    ):
        return spec

    if answer_first and spec is not None and spec.activation == "on_request" and not state.department_intent:
        return None

    # 名字非法或已调用过：只在还没调用过任何工具时回退到默认工具。
    return _default_tool(state, catalog, skill_name) if not state.tool_results else None


def _build_args(
    spec: ToolSpec, args: dict | None, state: ConsultationState
) -> dict:
    """补齐 query 并用参数 Schema 校验；失败时退回最小合法形状。"""
    candidate = dict(args or {})
    query = str(candidate.get("query") or "").strip()
    if not query:
        query = (
            query_from_facts(state.collected_facts)
            or state.latest_user_message.strip()
            or "就医咨询"
        )
        candidate["query"] = query

    try:
        spec.params_model(**candidate)
    except ValidationError:
        return {"query": query}
    return candidate


def _can_ask(state: ConsultationState, skill_name: str = "") -> bool:
    """按当前/候选技能的字段与模板判断是否还有值得问的字段。

    当前技能沿用 state.missing_fields（intake/上一轮已算好）；
    切换到新协议时才按协议 required_fields 重新计算。
    """
    skill = skill_for(state, skill_name)
    current = state.skill or DEFAULT_NAME
    if not skill_name or skill_name == current:
        missing = state.missing_fields
    else:
        missing = missing_for_skill(state, skill.manifest.name)
    return (
        select_next_field(
            missing,
            state.asked_questions,
            priority=skill.manifest.followup_priority,
            templates=skill.manifest.question_templates,
        )
        is not None
    )


def rule_action(
    state: ConsultationState, max_followups: int, skill_name: str = ""
) -> str:
    """确定性规则：answer-first 模式不再强制追问或默认调用科室。"""
    if is_general_chat(state):
        return "GENERAL_ANSWER"
    if health_qa_answer_first_enabled():
        if state.department_intent and "department_route" not in state.tool_results:
            return "CALL_TOOL"
        if "guideline_retrieve" in allowed_tools(state, skill_name) and not state.tool_results:
            return "CALL_TOOL"
        return "FINALIZE"

    under_limit = state.followup_count < max_followups
    can_ask = _can_ask(state, skill_name)
    tool_called = _tool_called(state, skill_name)

    if under_limit and can_ask:
        return "ASK_FOLLOWUP"
    if not tool_called:
        return "CALL_TOOL"
    return "FINALIZE"


def rule_decision(
    state: ConsultationState, max_followups: int, skill_name: str = ""
) -> Decision:
    """规则版决策：动作之外，再给出可执行的工具与参数。"""
    action = rule_action(state, max_followups, skill_name)
    if action == "GENERAL_ANSWER":
        return Decision(
            action="GENERAL_ANSWER",
            reason="规则：普通对话，先直接回答",
            skill_name=skill_name,
        )
    if action == "CALL_TOOL":
        spec = _default_tool(state, DEFAULT_CATALOG, skill_name)
        if spec is None:
            return Decision(
                action="FINALIZE", reason="规则：没有可用工具", skill_name=skill_name
            )
        return Decision(
            action="CALL_TOOL",
            reason="规则：先补齐工具结果",
            skill_name=skill_name,
            tool_name=spec.name,
            tool_args=_build_args(spec, {}, state),
        )
    return Decision(action=action, reason="规则兜底", skill_name=skill_name)


def choose_auto(
    state: ConsultationState, max_followups: int, suggested_skill: str = ""
) -> Decision:
    """R2 health_qa 走确定性路由；其他场景 USE_MODEL=1 时问模型，失败回退规则。"""
    if health_qa_answer_first_enabled() and (state.entry_mode or "health_qa") == "health_qa":
        return replace(
            rule_decision(state, max_followups, suggested_skill),
            usage={"mode": "deterministic_r2"},
        )
    if os.getenv("USE_MODEL") != "1":
        return replace(
            rule_decision(state, max_followups, suggested_skill), usage={"mode": "mock"}
        )

    from backend.app.agent.decision_llm import choose_with_meta
    from backend.app.llm.client import LLMError

    try:
        choice, usage = choose_with_meta(state, max_followups)
    except LLMError as exc:
        # 模型挂了也要把问诊走完；原因留在 trace，供事后定位。
        return replace(
            rule_decision(state, max_followups, suggested_skill),
            usage={"mode": "model", "fallback": True, "error": str(exc)},
        )

    return Decision(
        action=choice.action,
        reason=choice.reason,
        confidence=choice.confidence,
        skill_name=choice.skill_name or suggested_skill,
        tool_name=choice.tool_name or "",
        tool_args=dict(choice.tool_args or {}),
        usage={
            "mode": "model",
            "model": usage.model,
            "input_tokens": usage.input_tokens,
            "output_tokens": usage.output_tokens,
            "latency_ms": usage.latency_ms,
            "cost_estimate": usage.cost_estimate,
        },
    )


def gate_decision(
    decision: Decision,
    state: ConsultationState,
    max_followups: int,
    suggested_skill: str = "",
) -> tuple[Decision, bool]:
    """置信度不足时收回决定权，返回（实际采用的决策, 是否降级）。"""
    if decision.confidence is None or decision.confidence >= MIN_CONFIDENCE:
        return decision, False
    return rule_decision(state, max_followups, suggested_skill), True


def gate_by_confidence(
    choice: str,
    confidence: float | None,
    state: ConsultationState,
    max_followups: int,
    suggested_skill: str = "",
) -> tuple[str, bool]:
    """兼容旧接口：只返回动作字符串和是否降级。"""
    decision, downgraded = gate_decision(
        Decision(action=choice, confidence=confidence),
        state,
        max_followups,
        suggested_skill,
    )
    return decision.action, downgraded


def validate_action(model_choice: str, state: ConsultationState, max_followups: int) -> str:
    """旧接口：只校验动作，不处理工具名与参数。

    保留给既有测试和脚本；图内使用 validate_decision。
    """
    under_limit = state.followup_count < max_followups
    can_ask = _can_ask(state)
    tool_called = _tool_called(state)

    if model_choice == "ASK_FOLLOWUP":
        if user_declined_followup(state.latest_user_message):
            return "FINALIZE" if tool_called else "CALL_TOOL"
        if under_limit and can_ask:
            return "ASK_FOLLOWUP"
        if tool_called:
            return "FINALIZE"
        return "CALL_TOOL"

    if model_choice == "CALL_TOOL":
        if not tool_called:
            return "CALL_TOOL"
        return "FINALIZE"

    if not tool_called:
        return "CALL_TOOL"
    return "FINALIZE"


def validate_decision(
    decision: Decision,
    state: ConsultationState,
    max_followups: int,
    catalog: ToolCatalog = DEFAULT_CATALOG,
    skill_name: str = "",
) -> Decision:
    """校验动作、工具名、参数和单轮预算；不合法时按保守规则回退。"""
    chosen_skill = decision.skill_name or skill_name or state.skill or "default"
    if decision.action not in {
        "ASK_FOLLOWUP",
        "CALL_TOOL",
        "FINALIZE",
        "GENERAL_ANSWER",
    }:
        return rule_decision(state, max_followups, chosen_skill)

    # 明确的寒暄/致谢/身份问题不进入医疗追问，避免模型误选 ASK_FOLLOWUP。
    if is_general_chat(state) and decision.action != "GENERAL_ANSWER":
        return replace(
            decision,
            action="GENERAL_ANSWER",
            skill_name=chosen_skill,
            tool_name="",
            tool_args={},
        )

    if decision.action == "GENERAL_ANSWER":
        # 防止模型在正在等追问回答时用普通回答逃掉医疗链路。
        if (
            state.skill
            and state.missing_fields
            and looks_like_followup_answer(state.latest_user_message)
        ):
            return rule_decision(state, max_followups, chosen_skill)
        return replace(
            decision,
            action="GENERAL_ANSWER",
            skill_name=chosen_skill,
            tool_name="",
            tool_args={},
        )

    answer_first = health_qa_answer_first_enabled()
    under_limit = state.followup_count < max_followups
    can_ask = _can_ask(state, chosen_skill)

    if decision.action == "ASK_FOLLOWUP":
        if answer_first:
            # R2 answer-first：追问并入 respond，不走独立 followup 节点。
            return replace(
                decision, action="FINALIZE", skill_name=chosen_skill, tool_name="", tool_args={}
            )
        if user_declined_followup(state.latest_user_message) or not (
            under_limit and can_ask
        ):
            fallback = "FINALIZE" if state.tool_results else "CALL_TOOL"
            return validate_decision(
                replace(
                    decision,
                    action=fallback,
                    skill_name=chosen_skill,
                    tool_name="",
                    tool_args={},
                ),
                state,
                max_followups,
                catalog,
                chosen_skill,
            )
        return replace(decision, skill_name=chosen_skill, tool_name="", tool_args={})

    if decision.action == "CALL_TOOL":
        spec = _resolve_tool(decision.tool_name, state, catalog, chosen_skill)
        if spec is None:
            return replace(
                decision,
                action="FINALIZE",
                reason=decision.reason or "没有可用工具",
                skill_name=chosen_skill,
                tool_name="",
                tool_args={},
            )
        return replace(
            decision,
            action="CALL_TOOL",
            skill_name=chosen_skill,
            tool_name=spec.name,
            tool_args=_build_args(spec, decision.tool_args, state),
        )

    # FINALIZE：answer-first 模式仅在用户显式问科室时补调 department_route，不再强制调工具。
    if answer_first:
        if state.department_intent and "department_route" not in state.tool_results:
            dept_spec = catalog.get("department_route")
            if dept_spec is not None and "department_route" in allowed_tools(state, chosen_skill):
                return replace(
                    decision,
                    action="CALL_TOOL",
                    reason=decision.reason or "用户询问科室方向",
                    skill_name=chosen_skill,
                    tool_name=dept_spec.name,
                    tool_args=_build_args(dept_spec, {}, state),
                )
        return replace(
            decision, action="FINALIZE", skill_name=chosen_skill, tool_name="", tool_args={}
        )

    # 旧路径 FINALIZE：完成结果必须包含至少一次工具整理，没调过就先补一次。
    if state.tool_results:
        return replace(
            decision, action="FINALIZE", skill_name=chosen_skill, tool_name="", tool_args={}
        )
    spec = _default_tool(state, catalog, chosen_skill)
    if spec is None:
        return replace(
            decision, action="FINALIZE", skill_name=chosen_skill, tool_name="", tool_args={}
        )
    return replace(
        decision,
        action="CALL_TOOL",
        reason=decision.reason or "补齐工具结果",
        skill_name=chosen_skill,
        tool_name=spec.name,
        tool_args=_build_args(spec, {}, state),
    )
