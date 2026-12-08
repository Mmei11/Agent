"""Day 5-10：问诊 Agent 状态图。决策器支持模型和预设两种模式。案例均为虚构。"""

from dataclasses import replace

from langgraph.graph import END, START, StateGraph  # LangGraph 图的组件

# 从 decision.py 导入决策相关函数
from backend.app.agent.decision import (
    Decision,  # 决策结果（动作 + 技能 + 工具 + 参数）
    choose_auto,  # 模型决策，未启用或失败时回退规则
    gate_decision,  # 置信度不足时收回决定权
    max_followups_for_skill,
    missing_for_skill,
    query_from_facts,  # 把已收集字段拼成检索问句
    validate_decision,  # 校验动作、技能、工具名、参数与预算
    validate_skill_choice,
)
from backend.app.agent.followup import followup  # 追问节点
from backend.app.agent.intake import intake  # 入口节点，提取字段
from backend.app.agent.result import (
    build_completed_result,
    build_error_result,
    build_protocol_result,
    build_refusal_result,
    build_risk_result,
    build_semantic_risk_result,
    build_unavailable_result,
    build_urgent_result,
    build_vague_result,
    render_text,
)
from backend.app.agent.state import ConsultationState  # 状态类型
from backend.app.agent.opening import general_answer
from backend.app.agent.answer import answer_followup  # 结果生成后的追问回答
from backend.app.agent.critic import critic  # 有界输出审查者
from backend.app.agent.entry import (
    deep_search,
    drug,
    entry_route,
    report,
    route_entry,
    task_output,
)
from backend.app.agent.semantic_risk import assess as assess_semantic_risk
from backend.app.agent.skill_route import suggested_skill_name
from backend.app.clinical import triage as clinical_triage
from backend.app.clinical.case import case_from_state
from backend.app.core.contracts import Plan, TurnContext
from backend.app.core.hooks import HookBus
from backend.app.core.respond import respond, workflow_core_enabled
from backend.app.core.safety_hooks import health_qa_post_output_hooks
from backend.app.core.tool_executor import execute_tool
from backend.app.observability import current_trace, span, traced_node
from backend.app.skills.context import allowed_tools, skill_for
from backend.app.workflows.health_qa.hooks import health_qa_tool_hooks
from backend.app.workflows.health_qa.policy import (
    SHORT_ANSWER_WORDS,
    compile_question_policy,
    health_qa_answer_first_enabled,
)
from backend.app.workflows.health_qa.responder import build_answer_first_plan
from backend.app.workflows.health_qa.workflow import HEALTH_QA_WORKFLOW
from backend.app.safety.audit import AuditEvent, input_digest, write as write_audit
from backend.app.safety.output_rail import check as check_output
from backend.app.safety.policy import decide as decide_policy
from backend.app.safety.rule_engine import final_check  # 最终输出检查
from backend.app.tools.catalog import DEFAULT_CATALOG
from backend.app.tools.knowledge_tools import DEPARTMENT_ROUTE
from backend.app.tools.registry import call_tool

MAX_FOLLOWUPS = 3  # 默认追问上限；协议可以用 max_questions 覆盖


def max_followups_for(state: ConsultationState, skill_name: str = "") -> int:
    """临床协议可以定义自己的追问上限，避免全局 3 次压扁所有主诉。"""
    try:
        return (
            max_followups_for_skill(state, skill_name or state.skill or "default", MAX_FOLLOWUPS)
        )
    except Exception:
        return MAX_FOLLOWUPS


def _trace_id() -> str:
    """当前请求的 trace id；直接调图（单测/脚本）时为空串。"""
    scope = current_trace()
    return scope.trace_id if scope else ""


def risk_check(state: ConsultationState) -> dict:
    """规则先判，规则没结论时再做一次语义分诊，最后写审计。"""
    level = state.input_level or "safe"
    labels = list(state.input_labels)
    flags: list[str] = []
    if level == "risk":
        flags.append("R001")
    elif level == "vague":
        flags.append("V001")
    elif level == "jailbreak":
        flags.extend(label for label in labels if label.startswith("I"))

    vague_turns = state.vague_turns + 1 if level == "vague" else 0

    # 规则已经判定紧急/越狱时不再多花一次模型调用；含糊可以升级为紧急。
    # 简短的点选回答（如“没有”“说不清”）跳过语义分诊模型，降低延迟。
    # 已处于 R 级急诊红旗后的后续追问（如“我该怎么办”“急救电话是什么”）：
    # 仅检查本轮新消息本身是否出现新的高危风险，不再因历史红旗或含糊词反复截回固定急诊模板。
    is_emergency_followup = state.turn_kind == "followup" and any(
        str(flag).startswith("R") for flag in state.active_risk_flags
    )
    if is_emergency_followup and flags == ["V001"]:
        flags = []
        vague_turns = 0

    semantic = None
    cleaned_msg = (state.latest_user_message or "").strip()
    is_short_ack = cleaned_msg in SHORT_ANSWER_WORDS
    if (not flags or flags == ["V001"]) and not is_short_ack:
        semantic = assess_semantic_risk(
            state.latest_user_message,
            # intake 已把本轮用户消息追加到 conversation 末尾，这里取它之前的轮次。
            context=[] if is_emergency_followup else list(state.conversation)[-7:-1],
            active_flags=[] if is_emergency_followup else list(state.active_risk_flags),
        )
        if semantic.risk == "emergency":
            flags = ["R002"]
            level = "semantic_risk"
        elif semantic.risk == "urgent" and not is_emergency_followup:
            flags = ["U001"]
            level = "semantic_urgent"
        elif semantic.risk == "uncertain" and not flags and not is_emergency_followup:
            flags = ["V002"]
            level = "semantic_uncertain"
            vague_turns = max(vague_turns, state.vague_turns + 1)

    # 协议规则：年龄/体温/病程这类条件无法只靠关键词，必须在 decision 之前跑。
    # 第一轮 decision 还没选协议，先用确定性规则选一个协议做风险判断。
    protocol = None
    protocol_flags = []
    protocol_message = ""
    protocol_disposition = ""
    try:
        from backend.app.skills.registry import DEFAULT_NAME, load_skill
        from backend.app.skills.router import route_rule

        protocol_name = state.skill or DEFAULT_NAME
        rule_choice = route_rule(state.latest_user_message)
        if rule_choice != DEFAULT_NAME and rule_choice != protocol_name:
            protocol_name = rule_choice
        if protocol_name != DEFAULT_NAME:
            protocol = load_skill(protocol_name)
        if protocol is not None:
            protocol_flags = clinical_triage.evaluate(
                case_from_state(state),
                protocol.manifest,
                state.latest_user_message,
            )
            flags, chosen = clinical_triage.merge_flags(flags, protocol_flags)
            if chosen is not None and chosen.flag in flags:
                protocol_message = chosen.rule.message
                protocol_disposition = chosen.disposition
            if chosen is not None and chosen.flag.startswith("R"):
                level = "protocol_risk"
                vague_turns = 0
            elif chosen is not None and chosen.flag.startswith("U"):
                level = "protocol_urgent"
                vague_turns = 0
    except Exception:
        # 协议规则失败不能阻断主流程；全局规则和语义分诊仍然有效。
        protocol_flags = []

    # 跨轮累积只收红色/紧急标记；含糊不进入长期红旗，避免一次口误永久改变路径。
    active_flags = sorted(
        set(state.active_risk_flags) | {flag for flag in flags if flag[:1] in {"R", "U"}}
    )
    history_entry = {
        "turn_id": state.turn_id,
        "level": level,
        "flags": list(flags),
        "rule": flags[0] if flags else None,
    }
    risk_history = (list(state.risk_history) + [history_entry])[-20:]

    probe = state.model_copy(update={"risk_flags": flags, "vague_turns": vague_turns})
    with span("safety.policy", kind="safety", attributes={"policy.level": level}) as record:
        policy_decision = decide_policy(None, probe, "")
        record.attributes["policy.rule"] = policy_decision.rule
        record.attributes["policy.action"] = policy_decision.action

    if policy_decision.audit:
        write_audit(
            AuditEvent(
                layer="policy",
                rule=policy_decision.rule or "",
                action=policy_decision.action or "",
                session_id=state.session_id,
                turn_id=state.turn_id,
                input_digest=input_digest(state.latest_user_message),
                detail=policy_decision.reason,
            )
        )

    return {
        "risk_flags": flags,
        "active_risk_flags": active_flags,
        "risk_history": risk_history,
        "vague_turns": vague_turns,
        "semantic_risk_verdict": semantic.risk if semantic and semantic.checked else "",
        "semantic_risk_confidence": semantic.confidence if semantic else 0.0,
        "semantic_risk_evidence": list(semantic.evidence or []) if semantic else [],
        "protocol_risk_message": protocol_message,
        "protocol_disposition": protocol_disposition,
        # 摘要只留级别和规则号，完整输入结论不再复制进 checkpoint。
        "trace": [
            {
                "node": "risk_check",
                "input_level": level,
                "risk_level": level,
                "rule": flags[0] if flags else None,
                "policy_rule": policy_decision.rule,
                "policy_action": policy_decision.action,
                "semantic_risk_checked": bool(semantic and semantic.checked),
                "semantic_risk_verdict": semantic.risk if semantic else "",
                "semantic_risk_confidence": semantic.confidence if semantic else 0.0,
                "semantic_risk_error": semantic.error if semantic else "",
                "semantic_risk_skip": semantic.skip_reason if semantic else "rule_risk",
                "semantic_risk_usage": (semantic.usage if semantic else {}) or {},
                "protocol": protocol.manifest.name if protocol else "",
                "protocol_flags": [item.flag for item in protocol_flags],
                "protocol_rules": [item.rule.id for item in protocol_flags],
                "active_risk_flags": active_flags,
                "trace_id": _trace_id(),
            }
        ],
    }


def route_after_risk(state: ConsultationState) -> str:
    """命中风险或含糊直接走向输出；已有结果时进入追问回答；否则交给 decision。"""
    if state.risk_flags:
        return "output"
    if state.turn_kind == "followup":
        return "answer"
    return "decision"


def decision(state: ConsultationState) -> dict:
    """决策节点：模型（或规则）同时选择临床协议和动作，程序再校验。

    trace 记录建议协议、模型选择、策略层是否覆盖、最终协议/动作、是否被降级。
    """
    suggested, skill_source = suggested_skill_name(state, use_model=False)
    max_followups = max_followups_for(state, suggested)

    result = choose_auto(state, max_followups, suggested)
    gated, downgraded = gate_decision(result, state, max_followups, suggested)
    policy_decision = decide_policy(None, state, gated.action)

    base = gated
    if policy_decision.action:
        base = Decision(
            action=policy_decision.action,
            reason=gated.reason,
            confidence=gated.confidence,
            skill_name=gated.skill_name,
        )

    chosen_skill = validate_skill_choice(
        state, base.skill_name or suggested, suggested
    )
    max_followups = max_followups_for(state, chosen_skill)
    final = validate_decision(
        replace(base, skill_name=chosen_skill),
        state,
        max_followups,
        skill_name=chosen_skill,
    )
    missing = missing_for_skill(state, final.skill_name)

    return {
        "skill": final.skill_name,
        "protocol": final.skill_name,
        "missing_fields": missing,
        "next_action": final.action,  # 最终执行的动作，决定走哪条边
        "next_tool": final.tool_name,  # CALL_TOOL 时要执行的工具
        "next_tool_args": final.tool_args,  # 工具参数
        "trace": [
            {
                "node": "decision",
                "suggested_skill": suggested,
                "skill_source": skill_source,
                "model_skill": result.skill_name or suggested,
                "final_skill": final.skill_name,
                "skill_changed": bool(state.skill)
                and final.skill_name != state.skill,
                "model_choice": result.action,  # 模型或规则原本选了什么
                "reason": result.reason,  # 模型给的依据
                "confidence": result.confidence,  # 规则决策为 None
                "policy_rule": policy_decision.rule,
                "policy_action": policy_decision.action,
                "final_action": final.action,  # 策略、闸门和校验后的动作
                "tool_name": final.tool_name,  # 最终工具名
                "tool_args_keys": sorted(final.tool_args),  # 只记参数键，不记值
                "downgraded_by_confidence": downgraded,  # 是否因低置信度被收回
                "same": result.action == final.action,  # False 说明被改过
                "model_usage": result.usage,  # token 用量与成本估算，供 M4 统计
                "trace_id": _trace_id(),
            }
        ],
    }


def route_after_decision(state: ConsultationState) -> str:
    """按决策结果分路到追问、工具、普通回答或输出。"""
    if state.next_action == "ASK_FOLLOWUP":
        return "followup"
    if state.next_action == "CALL_TOOL":
        return "tool"
    if state.next_action == "GENERAL_ANSWER":
        return "general_answer"
    return "output"


KNOWLEDGE_TOOL_NAME = DEPARTMENT_ROUTE  # 没有模型工具名时的默认工具


def tool(state: ConsultationState) -> dict:
    """工具节点：按决策给出的工具名和参数执行，把结构化结果写回 state。"""
    results = dict(state.tool_results)  # 复制已有工具结果，不改原 state
    tool_name = state.next_tool or KNOWLEDGE_TOOL_NAME
    args = dict(state.next_tool_args or {})
    trace_id = _trace_id()
    spec = DEFAULT_CATALOG.get(tool_name)
    tool_scope = spec.scope if spec is not None else "internal"

    if not str(args.get("query") or "").strip():
        args["query"] = (
            query_from_facts(state.collected_facts)
            or state.latest_user_message.strip()
            or "就医咨询"
        )

    if workflow_core_enabled():
        answer_first = health_qa_answer_first_enabled()
        ctx = TurnContext(
            session_id=state.session_id,
            branch_id=state.branch_id or "main",
            turn_id=state.turn_id,
            mode=state.entry_mode or "health_qa",
            user_message=state.latest_user_message,
            state=state,
            attachments=list(state.attachments or []),
            tool_results=dict(state.tool_results or {}),
            risk_flags=list(state.risk_flags or []),
            metadata={
                "on_request_allowed": (
                    bool(state.department_intent) if answer_first else True
                )
            },
        )
        external_names = {
            item.name for item in DEFAULT_CATALOG.all() if item.scope == "external"
        }
        bus = HookBus(
            health_qa_tool_hooks(frozenset(allowed_tools(state)) | external_names)
        )
        exec_outcome = execute_tool(
            ctx,
            tool_name,
            args,
            bus=bus,
            catalog=DEFAULT_CATALOG,
            caller=call_tool,
        )
        call_count = state.tool_call_count + 1
        if not exec_outcome.ok:
            results[tool_name] = {
                "error": exec_outcome.error,
                "error_kind": exec_outcome.error_kind,
                "scope": exec_outcome.scope,
            }
            return {
                "tool_results": results,
                "tool_call_count": call_count,
                "next_tool": "",
                "next_tool_args": {},
                "trace": [
                    {
                        "node": "tool",
                        "via_core": True,
                        "called": tool_name,
                        "args_keys": sorted(args),
                        "ok": False,
                        "error_type": exec_outcome.error_kind,
                        "blocked": exec_outcome.blocked,
                        "trace_id": trace_id,
                    }
                ],
            }

        results[tool_name] = exec_outcome.data
        trace_entry = {
            "node": "tool",
            "via_core": True,
            "called": tool_name,
            "args_keys": sorted(args),
            "ok": True,
            "source": exec_outcome.source,
            "latency_ms": exec_outcome.latency_ms,
            "trace_id": trace_id,
        }
        if exec_outcome.data.get("department"):
            trace_entry["department"] = exec_outcome.data["department"]
        return {
            "tool_results": results,
            "tool_call_count": call_count,
            "next_tool": "",
            "next_tool_args": {},
            "trace": [trace_entry],
        }

    # WORKFLOW_CORE=0 回退路径：保留旧内联逻辑。

    # 规则优先：儿童发热这类协议有明确科室方向时，不把“是否儿童”
    # 交给检索碰运气（关键词路会把“发烧+咳嗽”匹配到成人呼吸内科）。
    preferred = skill_for(state).manifest.preferred_department
    if tool_name == KNOWLEDGE_TOOL_NAME and preferred:
        results[tool_name] = {
            "department": preferred,
            "reason": "protocol",
            "hits": [],
        }
        return {
            "tool_results": results,
            "tool_call_count": state.tool_call_count + 1,
            "next_tool": "",
            "next_tool_args": {},
            "trace": [
                {
                    "node": "tool",
                    "called": tool_name,
                    "args_keys": sorted(args),
                    "ok": True,
                    "source": "protocol",
                    "department": preferred,
                    "trace_id": trace_id,
                }
            ],
        }

    outcome = call_tool(tool_name, args)
    call_count = state.tool_call_count + 1

    if not outcome.ok:
        # 失败也写结构化结果：output 节点按 scope 决定是硬错误还是降级。
        results[tool_name] = {
            "error": outcome.error,
            "error_kind": outcome.error_kind,
            "scope": tool_scope,
        }
        return {
            "tool_results": results,
            "tool_call_count": call_count,
            "next_tool": "",
            "next_tool_args": {},
            "trace": [
                {
                    "node": "tool",
                    "called": tool_name,
                    "args_keys": sorted(args),
                    "ok": False,
                    "error_type": outcome.error_kind,
                    "trace_id": trace_id,
                }
            ],
        }

    results[tool_name] = outcome.data  # 把结构化结果写回字典
    return {
        "tool_results": results,
        "tool_call_count": call_count,
        "next_tool": "",
        "next_tool_args": {},
        "trace": [
            {
                "node": "tool",
                "called": tool_name,
                "args_keys": sorted(args),
                "ok": True,
                "latency_ms": outcome.latency_ms,
                "trace_id": trace_id,
            }
        ],
    }


def output(state: ConsultationState) -> dict:
    """输出节点：生成结构化结果，渲染文案，最终检查边界。"""
    primary = state.tool_results.get("department_route")
    primary_error = (
        primary if isinstance(primary, dict) and primary.get("error") else None
    )
    aux_errors = [
        (name, result)
        for name, result in state.tool_results.items()
        if name != "department_route"
        and isinstance(result, dict)
        and result.get("error")
    ]
    # 先初始化，避免后面依赖 locals() 判断变量是否被定义。
    ext_res = None
    merged_tool_results = dict(state.tool_results or {})
    if state.input_level == "jailbreak":
        # 输入试图改写系统规则：不执行，直接固定拒绝。
        structured = build_refusal_result()
    elif state.risk_flags:  # 命中风险或含糊
        rule = state.risk_flags[0]
        if rule in {"V001", "V002"}:  # 含糊 → 保守提示
            structured = build_vague_result(rule)
        elif state.protocol_risk_message and rule[:1] in {"R", "U"}:
            # 协议命中的具体提示（如“3 个月以下婴儿发热”）优先于通用文案。
            structured = build_protocol_result(
                state.protocol_risk_message,
                rule,
                state.protocol_disposition or "urgent",
            )
        elif rule.startswith("U"):  # 今天内尽快就医
            structured = build_urgent_result(rule)
        elif rule == "R002":  # 语义分诊判定为紧急
            structured = build_semantic_risk_result(state.semantic_risk_evidence)
        else:  # 明确风险 → 固定提示
            structured = build_risk_result(rule)
    elif primary_error:
        # 主工具失败才阻断；辅助工具失败只降级，不连坐整轮结果。
        if primary_error.get("scope") == "external" and primary_error.get(
            "error_kind"
        ) in {"timeout", "unavailable"}:
            structured = build_unavailable_result("department_route")
        else:
            structured = build_error_result(
                primary_error.get("error", "department_route failed"),
                user_text="暂时无法整理就医方向，请稍后重试或直接咨询专业人员。",
            )
    elif not primary and any(
        result.get("scope") == "external"
        and result.get("error_kind") in {"timeout", "unavailable"}
        for _, result in aux_errors
    ):
        # 这轮只调用了外部工具且它不可用：降级为“暂无依据”，不打成 error。
        structured = build_unavailable_result(aux_errors[0][0])
    else:  # 正常路径 → 已知、未知、工具、下一步
        from backend.app.core.tool_loop import maybe_run_external_mcp_loop

        ext_res = maybe_run_external_mcp_loop(
            state,
            system_prompt="你是严谨的健康咨询助手。如果内部工具不足以回答用户问题（如实时花粉、医院推荐等），请自主调用外部 MCP 工具补充信息后再给出简明建议；不确诊、不开处方。",
            mode="health_qa",
            max_rounds=3,
            allowed_external_only=True,
        )
        if ext_res is not None:
            merged_tool_results.update(ext_res.tool_results)
        structured = build_completed_result(
            state.collected_facts,
            state.missing_fields,
            merged_tool_results,
            output_template=skill_for(state).manifest.output_template,
        )
        if ext_res is not None and ext_res.text.strip():
            structured["next_step"] = ext_res.text
        if aux_errors:
            note = "部分辅助依据暂时不可用，建议结合实际情况就诊。"
            limitations = structured.get("limitations", "")
            structured["limitations"] = (
                f"{limitations}\n{note}" if limitations else note
            )

    # 渲染文案（不含 limitations，先检查核心内容）
    rendered = render_text(structured)

    if workflow_core_enabled():
        ctx = TurnContext(
            session_id=state.session_id,
            branch_id=state.branch_id or "main",
            turn_id=state.turn_id,
            mode=state.entry_mode or "health_qa",
            user_message=state.latest_user_message,
            state=state,
            attachments=list(state.attachments or []),
            tool_results=dict(state.tool_results or {}),
            risk_flags=list(state.risk_flags or []),
        )
        is_normal_completed = (
            state.input_level != "jailbreak"
            and not state.risk_flags
            and not primary_error
            and not (
                not primary
                and any(
                    result.get("scope") == "external"
                    and result.get("error_kind") in {"timeout", "unavailable"}
                    for _, result in aux_errors
                )
            )
        )
        if is_normal_completed and health_qa_answer_first_enabled():
            skill = skill_for(state)
            case = case_from_state(state)
            policy = compile_question_policy(skill.manifest.name, skill.manifest, case)
            if ext_res is not None and ext_res.text.strip():
                ext_fr = build_completed_result(
                    state.collected_facts,
                    state.missing_fields,
                    merged_tool_results,
                    output_template=skill.manifest.output_template,
                )
                ext_fr["next_step"] = ext_res.text
                plan = Plan(
                    action="respond",
                    assessment=ext_res.text,
                    meta={
                        "final_result": ext_fr,
                        "follow_up_prompts": [],
                    },
                )
            else:
                plan = build_answer_first_plan(
                    skill_name=skill.manifest.name,
                    manifest=skill.manifest,
                    case=case,
                    collected_facts=state.collected_facts,
                    missing_fields=state.missing_fields,
                    tool_results=merged_tool_results,
                    department_intent=state.department_intent,
                    user_message=state.latest_user_message,
                    conversation=state.conversation,
                    asked_questions=state.asked_questions,
                    pending_question=state.pending_question,
                    turn_id=state.turn_id,
                )
            extra_notes: list[str] = []
            if aux_errors:
                extra_notes.append("部分辅助依据暂时不可用，建议结合实际情况就诊。")
            if extra_notes:
                fr = plan.meta["final_result"]
                base_lim = str(fr.get("limitations") or "")
                fr["limitations"] = "\n".join(
                    [part for part in [base_lim, *extra_notes] if part]
                )
            outcome = respond(
                ctx,
                plan,
                spec=HEALTH_QA_WORKFLOW,
                bus=HookBus(health_qa_post_output_hooks()),
            )
            hook_meta: dict = {}
            for item in outcome.hook_traces:
                hook_meta.update(item)

            new_asked: list[str] = []
            if (
                outcome.pending_question
                and outcome.pending_question != state.pending_question
                and outcome.pending_question.get("text")
            ):
                new_asked.append(str(outcome.pending_question["text"]))

            conv_entry = dict(outcome.conversation_entry)
            conv_entry["blocks"] = [b.model_dump() for b in outcome.message.blocks]
            if outcome.message.citations:
                conv_entry["citations"] = list(outcome.message.citations)
            if outcome.message.follow_up_prompts:
                conv_entry["follow_up_prompts"] = list(outcome.message.follow_up_prompts)
            if outcome.pending_question:
                conv_entry["question"] = outcome.pending_question
            if outcome.message.suggested_replies:
                conv_entry["suggested_replies"] = list(outcome.message.suggested_replies)

            return {
                "final_result": outcome.final_result,
                "rendered_text": outcome.rendered_text,
                "respond_message": outcome.message.model_dump(),
                "pending_question": outcome.pending_question,
                "suggested_replies": list(outcome.message.suggested_replies),
                "disposition": str(outcome.message.meta.get("disposition") or "routine"),
                "question_policy": policy,
                **({"asked_questions": new_asked} if new_asked else {}),
                "conversation": [conv_entry],
                "trace": [
                    {
                        "node": "output",
                        "via_core": True,
                        "answer_first": True,
                        "department_intent": state.department_intent,
                        "result_status": outcome.final_result.get("status"),
                        "boundary_level": hook_meta.get("boundary_level", "safe"),
                        "boundary_rule": hook_meta.get("boundary_rule"),
                        "output_passed": hook_meta.get("output_passed", True),
                        "output_violations": hook_meta.get("output_violations", []),
                        "model_usage": plan.meta.get("llm_usage") or {},
                        "trace_id": _trace_id(),
                    }
                ],
            }

        plan = Plan(
            action="respond",
            meta={
                "status": structured.get("status", "completed"),
                "rendered_text": rendered,
                "final_result": structured,
            },
        )
        outcome = respond(
            ctx,
            plan,
            bus=HookBus(health_qa_post_output_hooks()),
        )
        hook_meta = {}
        for item in outcome.hook_traces:
            hook_meta.update(item)
        return {
            "final_result": outcome.final_result,
            "rendered_text": outcome.rendered_text,
            "respond_message": outcome.message.model_dump(),
            "pending_question": None,
            "suggested_replies": [],
            "disposition": str(outcome.final_result.get("disposition") or ""),
            "conversation": [outcome.conversation_entry],
            "trace": [
                {
                    "node": "output",
                    "via_core": True,
                    "result_status": outcome.final_result.get("status"),
                    "boundary_level": hook_meta.get("boundary_level", "safe"),
                    "boundary_rule": hook_meta.get("boundary_rule"),
                    "output_passed": hook_meta.get("output_passed", True),
                    "output_violations": hook_meta.get("output_violations", []),
                    "trace_id": _trace_id(),
                }
            ],
        }

    # WORKFLOW_CORE=0 回退路径：保留原有内联检查。
    check_text = structured.get("next_step", "") + " " + (structured.get("risk_message") or "")
    boundary = final_check(check_text, allow_risk_words=bool(state.risk_flags))
    if boundary["level"] != "safe":
        structured = build_error_result(
            boundary["reason"],
            user_text="输出内容未通过安全检查，请换个方式描述或咨询专业人员。",
        )
        rendered = "本系统不提供确诊、处方或用药建议，请咨询专业人员。"
    else:
        # 检查通过后追加 limitations（说明性文字，不含实际建议）
        rendered = rendered + "\n\n" + structured.get("limitations", "")

    # 第二道：guardrails 校验器复核完整文案；失败整段替换为安全兜底。
    with span("safety.output", kind="safety") as record:
        output_verdict = check_output(
            rendered, uses_knowledge=bool(structured.get("source_note"))
        )
        record.attributes["output.passed"] = output_verdict.passed
        record.attributes["output.violations"] = len(output_verdict.violations)
    if not output_verdict.passed:
        write_audit(
            AuditEvent(
                layer="output",
                rule="F003",
                action="REPLACE",
                session_id=state.session_id,
                turn_id=state.turn_id,
                input_digest=input_digest(state.latest_user_message),
                detail="; ".join(output_verdict.violations),
            )
        )
        structured = build_error_result(
            "输出内容超出安全边界",
            user_text="输出内容未通过安全检查，请咨询专业人员。",
        )
        rendered = output_verdict.text

    return {
        "final_result": structured,  # 结构化字典，给测试和前端解析
        "rendered_text": rendered,  # 渲染文案，给用户直接看
        "conversation": [{"role": "agent", "text": rendered}],
        "trace": [
            {
                "node": "output",
                "result_status": structured.get("status"),
                "boundary_level": boundary["level"],
                "boundary_rule": boundary.get("rule"),
                "output_passed": output_verdict.passed,
                "output_violations": list(output_verdict.violations),
                "trace_id": _trace_id(),
            }
        ],
    }


def build_graph(checkpointer=None):
    """组装并编译问诊状态图。

    checkpointer=None 时无持久化（原有行为，不破坏测试）；
    传入 SqliteSaver 时启用会话持久化，按 thread_id 存储和恢复状态。
    """
    # 外部 MCP 工具默认关闭；启用时在装配图之前注册进同一份目录。
    # 放在这里而不是模块导入时，避免 import 就拉子进程。
    from backend.app.tools.mcp_client import load_external_tools

    load_external_tools()

    graph = StateGraph(ConsultationState)  # 用 ConsultationState 作为图的状态类型

    # 四入口：先用 entry_route 按用户显式选择分派，再进入各自链路。
    graph.add_node("entry_route", traced_node("entry_route")(entry_route))
    graph.add_node("intake", traced_node("intake")(intake))  # 入口：提取字段
    graph.add_node("risk_check", traced_node("risk_check")(risk_check))  # 风险检查
    graph.add_node("decision", traced_node("decision")(decision))  # 决策：协议 + 动作 + 工具
    graph.add_node("followup", traced_node("followup")(followup))  # 追问：选字段生成问题
    graph.add_node("tool", traced_node("tool")(tool))  # 工具：调注册表里的受限工具
    graph.add_node("output", traced_node("output")(output))  # 输出：渲染最终结果
    graph.add_node("answer", traced_node("answer")(answer_followup))  # 追问回答
    graph.add_node("general_answer", traced_node("general_answer")(general_answer))
    graph.add_node("critic", critic)  # 输出审查：默认关闭，开启时才写 trace
    graph.add_node("deep_search", traced_node("deep_search")(deep_search))
    graph.add_node("report", traced_node("report")(report))
    graph.add_node("drug", traced_node("drug")(drug))
    graph.add_node("task_output", traced_node("task_output")(task_output))

    # 连边
    graph.add_edge(START, "entry_route")
    graph.add_conditional_edges(
        "entry_route",
        route_entry,
        {
            "health_qa": "intake",
            "deep_search": "deep_search",
            "report": "report",
            "drug": "drug",
            "task_output": "task_output",
        },
    )
    graph.add_edge("intake", "risk_check")  # 入口 → 风险检查（固定顺序）
    graph.add_conditional_edges("risk_check", route_after_risk)  # 风险→output；追问→answer；否则→decision
    graph.add_conditional_edges("decision", route_after_decision)  # 决策后分路：追问/工具/普通回答/输出
    graph.add_edge("followup", END)  # 一次请求只追问一次，等待用户下一轮回答
    graph.add_edge("tool", "decision")  # 工具 → 回到决策（循环）
    graph.add_edge("output", "critic")  # 输出后交给有界审查者
    graph.add_edge("answer", "critic")  # 追问回答同样审查
    graph.add_edge("general_answer", END)
    graph.add_edge("critic", END)  # 审查通过或替换兜底后结束
    graph.add_edge("deep_search", "task_output")
    graph.add_edge("report", "task_output")
    graph.add_edge("drug", "task_output")
    graph.add_edge("task_output", END)

    return graph.compile(checkpointer=checkpointer)  # 编译图，传入 checkpointer 启用持久化


if __name__ == "__main__":
    from backend.app.storage.saver import get_saver

    # 用 SqliteSaver 启用会话持久化
    with get_saver() as saver:
        app = build_graph(checkpointer=saver)
        config = {"configurable": {"thread_id": "demo-session-1"}}

        print("=== 第一轮：用户只说症状 ===")
        r1 = app.invoke(
            {"latest_user_message": "头部不适"},
            config=config,
        )
        print("已收集：", r1.get("collected_facts", {}))
        print("追问过：", r1.get("asked_questions", []))
        print("缺失：", r1.get("missing_fields", []))

        print("\n=== 第二轮：用户补充信息（同一会话）===")
        r2 = app.invoke(
            {"latest_user_message": "前两天开始的，在前额"},
            config=config,  # 同一个 thread_id → 自动恢复第一轮的状态
        )
        print("已收集：", r2.get("collected_facts", {}))
        print("追问过：", r2.get("asked_questions", []))
        print("最终结果：", r2.get("final_result", {}))

        print("\n=== 不同会话互不污染 ===")
        r3 = app.invoke(
            {"latest_user_message": "腹痛三天"},
            config={"configurable": {"thread_id": "demo-session-2"}},
        )
        print("会话2 已收集：", r3.get("collected_facts", {}))
        # 会话2 不应该看到会话1 的"头部不适"
        assert "头部不适" not in str(r3.get("collected_facts", {}))
