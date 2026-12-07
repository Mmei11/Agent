"""Day 6：结构化信息提取。从用户输入中提取必要字段，区分已知与缺失。案例均为虚构。"""

import os
import re

from backend.app.agent.state import ConsultationState
from backend.app.clinical.case import (
    ClinicalCase,
    case_from_facts,
    normalized_facts,
    normalized_value,
    reconcile_associated,
)
from backend.app.memory.session_memory import update_memory
from backend.app.memory.summary import rollup_memory
from backend.app.observability import current_trace, span
from backend.app.safety.input_rail import inspect
from backend.app.workflows.health_qa.policy import (
    detect_department_intent,
    health_qa_answer_first_enabled,
    resolve_pending_question,
)

REQUIRED_FIELDS = ["主要症状", "持续时间", "部位", "程度", "伴随表现", "已知背景"]

# 可选字段：用户提到就提取，不主动追问。
# 单独列出来，是为了让 missing_fields 只由必需字段驱动，不占用追问额度。
OPTIONAL_FIELDS = ["加重缓解因素", "时间模式", "测量值"]

ALL_FIELDS = REQUIRED_FIELDS + OPTIONAL_FIELDS

# 关键词映射：每个字段对应一组触发词
FIELD_KEYWORDS = {
    "主要症状": ["头部不适", "头痛", "头晕", "恶心", "发热", "发烧", "呼吸困难", "咳嗽", "腹痛"],
    "持续时间": ["两天", "三天", "一周", "一天", "几天", "半个月", "一个月"],
    "部位": ["前额", "头部", "胸部", "腹部", "背部", "左侧", "右侧"],
    "程度": ["轻", "明显", "严重", "剧烈", "轻微"],
    # "暂无" 不放在这里：它可能只否认某一个症状（"暂无发热"），
    # 只有笼统否认全部伴随症状才算已收集，交给 ABSENCE_PATTERN 判断。
    "伴随表现": ["恶心", "发热", "胃部不适", "咳嗽", "乏力"],
    "已知背景": ["高血压", "糖尿病", "过敏", "无病史", "既往"],
    "加重缓解因素": ["更明显", "更疼", "加重", "缓解", "就胀", "就喘", "就反酸", "弯腰", "站起来", "爬"],
    "时间模式": ["一阵一阵", "晚上", "夜里", "早上", "每天", "反复", "总醒", "次"],
    "测量值": ["三十八度", "三十九度", "三十七度", "四十度", "℃", "毫米汞柱", "次/分"],
    "年龄": ["岁", "个月", "月龄"],
    "精神状态": ["精神", "嗜睡", "哭闹", "意识"],
}

# 笼统否认全部伴随症状："暂无其他不适""没有其他症状""没有任何不舒服"。
# 模型抽取会把否定表达整体丢掉（"没有发热"不能算发热），但这类表达否认的是
# 整个"伴随表现"字段，本身就是要收集的信息，丢掉会让 Agent 重复追问。
ABSENCE_FIELD = "伴随表现"
ABSENCE_PATTERN = re.compile(
    r"(?:暂无|没有|无|没)(?:任何|明显|其他|其它|别的|别的什么)*(?:不舒服|症状|不适)"
)

# 明确否认既往病史也是“已知背景”，模型偶尔会把它当否定丢掉。
BACKGROUND_ABSENCE_PATTERN = re.compile(
    r"(?:无|没有|否认|未有|无任何)[^，。；\n]{0,8}"
    r"(?:病史|既往史|慢性病|基础病|过敏史)"
)


def extract_absence_phrase(message: str) -> str | None:
    match = ABSENCE_PATTERN.search(message)
    return match.group(0) if match else None


def extract_background_absence_phrase(message: str) -> str | None:
    match = BACKGROUND_ABSENCE_PATTERN.search(message)
    return match.group(0) if match else None


def _merge_absence_fact(facts: dict, evidence: dict, message: str) -> None:
    """字段还没被正面信息填过时，把笼统否认记成"无伴随症状"。"""
    if ABSENCE_FIELD in facts:
        return
    phrase = extract_absence_phrase(message)
    if phrase is None:
        return
    facts[ABSENCE_FIELD] = [phrase]
    evidence.setdefault(ABSENCE_FIELD, []).append(phrase)


def _merge_background_absence_fact(
    facts: dict, evidence: dict, message: str
) -> None:
    """模型漏掉“无病史”时，用原文补回已知背景。"""
    if "已知背景" in facts:
        return
    phrase = extract_background_absence_phrase(message)
    if phrase is None:
        return
    facts["已知背景"] = [phrase]
    evidence.setdefault("已知背景", []).append(phrase)



def extract_facts(message: str) -> dict:
    """从用户消息中提取已知字段。未匹配到的字段不写入。

    用关键词匹配：消息里包含某字段的关键词，就记入该字段。
    每个字段的值是列表，保留匹配到的原词，方便多轮追加。
    """
    facts = {}
    for field, keywords in FIELD_KEYWORDS.items():
        matched = [kw for kw in keywords if kw in message]
        if matched:
            facts[field] = matched
    _merge_absence_fact(facts, {}, message)
    return facts


def compute_missing(collected: dict, required_fields: list | None = None) -> list:
    """计算还缺失的字段：默认用全局六字段；技能层可传自己的必需字段。"""
    required = REQUIRED_FIELDS if required_fields is None else required_fields
    return [f for f in required if f not in collected]


def extract_facts_auto(message: str, meta: dict | None = None) -> tuple[dict, dict]:
    """USE_MODEL=1 时走模型抽取，返回（字段值, 证据）；失败或未启用时回退关键词。

    intake 是解析器，只解析本轮原话；多轮指代交给 decision / answer 处理。
    meta 收集本次用了哪个抽取器和用量，由调用方写进 trace。
    """
    if os.getenv("USE_MODEL") == "1" and not health_qa_answer_first_enabled():
        try:
            from backend.app.agent.intake_llm import extract_facts_with_meta

            facts, evidence, usage = extract_facts_with_meta(message)
            # 模型的否定闸门会丢掉"暂无其他不适"；这里按原文补回。
            _merge_absence_fact(facts, evidence, message)
            _merge_background_absence_fact(facts, evidence, message)
            if meta is not None:
                meta.update(
                    {
                        "extractor": "llm",
                        "usage": {
                            "model": usage.model,
                            "input_tokens": usage.input_tokens,
                            "output_tokens": usage.output_tokens,
                            "latency_ms": usage.latency_ms,
                            "cost_estimate": usage.cost_estimate,
                        },
                    }
                )
            return facts, evidence
        except Exception as exc:
            # 模型层出任何问题都不能打断问诊，回退关键词并把原因留在 trace。
            if meta is not None:
                meta.update(
                    {
                        "extractor": "keyword",
                        "fallback": True,
                        "error": type(exc).__name__,
                    }
                )
    elif meta is not None:
        meta["extractor"] = (
            "rule_r2" if health_qa_answer_first_enabled() else "keyword"
        )
    facts = extract_facts(message)
    _merge_absence_fact(facts, {}, message)
    _merge_background_absence_fact(facts, {}, message)
    return facts, {}


def intake(state: ConsultationState) -> dict:
    """入口节点：先过输入层，再提取字段，合并多轮信息，更新缺失列表。

    输入层在这里而不是单独一个节点：这样 PII 在进入抽取模型和 checkpoint
    之前就已经脱敏，同时不改变现有图的拓扑与测试断言。
    """
    with span("safety.input", kind="safety") as record:
        verdict = inspect(state.latest_user_message)
        record.attributes.update(
            {
                "input.level": verdict.level,
                "input.labels": list(verdict.labels),
                "input.pii": verdict.has_pii,
            }
        )
    raw_display_message = verdict.redacted_text
    message = raw_display_message
    if state.attachments:
        from backend.app.files.extractor import extract_attachment_context

        att_ctx = extract_attachment_context(
            list(state.attachments),
            image_prompt=(
                "请准确提取这张医疗图片中的核心文字、检验指标、药名或可见症状描述，"
                "简明列出关键信息；若无法识别请说明。"
            ),
        )
        if att_ctx:
            message = f"{message}\n\n{att_ctx}".strip()
    meta = {}
    new_facts, new_evidence = extract_facts_auto(message, meta)
    # 只有“出现了之前没记录过的值”才算实质补充；重复说“头痛”不触发重评估。
    # 归一化后相同的值（“两天” vs “2 天”）也不算新信息。
    def _is_material(field: str, value: str) -> bool:
        existing = state.collected_facts.get(field, [])
        if value in existing:
            return False
        if field in {"年龄", "测量值", "持续时间"} and existing:
            old = normalized_value(field, str(existing[-1]))
            new = normalized_value(field, value)
            if old is not None and new is not None and old == new:
                return False
        return True

    material = any(
        _is_material(field, value)
        for field, values in new_facts.items()
        for value in values
    )

    collected = {k: list(v) for k, v in state.collected_facts.items()}
    for field, values in new_facts.items():
        if field in collected:
            for v in values:
                if v not in collected[field]:
                    collected[field].append(v)
        else:
            collected[field] = list(values)

    evidence = {k: list(v) for k, v in state.fact_evidence.items()}
    for field, fragments in new_evidence.items():
        existing = evidence.setdefault(field, [])
        for fragment in fragments:
            if fragment not in existing:
                existing.append(fragment)

    # “没有其他不适”和后来的“咳嗽”不能同时留在最终结果里。
    if "伴随表现" in collected:
        collected["伴随表现"] = reconcile_associated(collected["伴随表现"])

    missing = compute_missing(collected)
    # 结果后的追问轮不会经过 decision；如果按全局六字段重算，会把
    # pediatric_fever 的“年龄/测量值/精神状态”覆盖掉。这里沿用当前技能。
    if state.skill:
        try:
            from backend.app.skills.context import skill_for

            missing = compute_missing(
                collected, skill_for(state).manifest.required_fields
            )
        except Exception:
            pass
    scope = current_trace()
    # 上一轮已经有结果：如果这轮补充了新材料，回到医疗链路重新评估；
    # 否则按普通追问交给 answer，不覆盖已有结论。
    # 已经出现 R 级红旗的会话不做“自动重评估”：避免用户补一句温度
    # 就把急诊结论悄悄降成普通问诊。新的红旗仍会在 risk_check 里单独触发。
    continuing = bool(state.final_result)
    active_emergency = any(
        str(flag).startswith("R") for flag in state.active_risk_flags
    )
    reassess = continuing and material and not active_emergency
    case = case_from_facts(collected, evidence, text=message)
    # 关键词兜底会把上一轮的“三个月”压成“个月”；本轮原文又没提年龄时，
    # 用上一轮已经归一化好的病例字段补回来。
    if state.case:
        merged = case.model_dump()
        for key, value in state.case.items():
            if merged.get(key) in (None, "", [], {}) and value not in (None, "", [], {}):
                merged[key] = value
        case = ClinicalCase.model_validate(merged)
    case_data = case.model_dump()
    # 输出与检索使用归一化后的值；原始片段仍在 fact_evidence 里。
    collected = normalized_facts(collected, case)
    turn_id = state.turn_id + 1
    answer_first = health_qa_answer_first_enabled()
    department_intent = detect_department_intent(message) if answer_first else False
    next_pending, bound_facts, answered_pending = (
        resolve_pending_question(state.pending_question, message, new_facts, turn_id)
        if answer_first
        else (None, {}, False)
    )
    if bound_facts:
        material = True
        for field, values in bound_facts.items():
            existing = collected.setdefault(field, [])
            for val in values:
                if val not in existing:
                    existing.append(val)
        if state.skill:
            try:
                from backend.app.skills.context import skill_for

                missing = compute_missing(
                    collected, skill_for(state).manifest.required_fields
                )
            except Exception:
                pass
        else:
            missing = compute_missing(collected)

    # R2：answer-first 模式下，已有结果后的后续提问/补充统一走重评估，直接解决用户当前轮次的问题。
    reassess = (
        continuing and not active_emergency
        if answer_first
        else continuing and material and not active_emergency
    )

    memory = update_memory(
        state.session_memory,
        message=message,
        new_facts=new_facts,
        missing_fields=missing,
        turn_id=turn_id,
    )
    # 长会话滚动摘要：只摘要最近窗口之外的旧对话；mock 模式跳过，避免离线测试调用模型。
    summary_before = int(memory.get("summary_upto_index") or 0)
    if os.getenv("SUMMARY_ENABLED", "1") == "1" and os.getenv("USE_MODEL") == "1":
        memory = rollup_memory(memory, state.conversation)
    summary_updated = int(memory.get("summary_upto_index") or 0) != summary_before

    turn_kind = "reassess" if reassess else "followup" if continuing else "consultation"
    if state.session_id:
        from backend.app.storage.events import safe_append_event

        safe_append_event(
            state.session_id,
            "user_message",
            {
                "text": raw_display_message,
                "mode": state.entry_mode or "health_qa",
                "turn_kind": turn_kind,
                "input_level": verdict.level,
                "attachments_count": len(state.attachments or []),
                "pending_question": next_pending,
                "answered_pending": bool(answered_pending),
            },
            branch_id=state.branch_id or "main",
            turn_id=turn_id,
        )

    return {
        "turn_id": turn_id,
        "trace_id": scope.trace_id if scope else "",
        # 用脱敏后的文本回写，后续节点和 checkpoint 都不再持有原始 PII。
        "latest_user_message": message,
        "input_level": verdict.level,
        "input_labels": list(verdict.labels),
        "conversation": [
            {
                "role": "user",
                "text": raw_display_message,
                "attachments": list(state.attachments or []),
            }
        ],
        "session_memory": memory,
        "collected_facts": collected,
        "fact_evidence": evidence,
        "case": case_data,
        "missing_fields": missing,
        "pending_question": next_pending,
        "department_intent": department_intent,
        # 新的一轮开始，工具调度与单轮预算归零；重评估时旧工具结果也作废。
        "next_tool": "",
        "next_tool_args": {},
        "tool_call_count": 0,
        "tool_results": {} if reassess else state.tool_results,
        "turn_kind": (
            "reassess" if reassess else "followup" if continuing else "consultation"
        ),
        # 新的一轮开始，上一轮的追问选项作废。
        "suggested_replies": [],
        "followup_count": 0 if reassess else state.followup_count,
        "final_result": {} if reassess else (state.final_result if continuing else {}),
        "rendered_text": "" if reassess else (state.rendered_text if continuing else ""),
        "respond_message": {} if reassess else (state.respond_message if continuing else {}),
        # 只留摘要：字段值已经在 collected_facts 里，这里只记数量与抽取方式。
        "trace": [
            {
                "node": "intake",
                "fact_count": len(new_facts),
                "missing_count": len(missing),
                "input_level": verdict.level,
                "input_labels": list(verdict.labels),
                "turn_kind": (
                    "reassess"
                    if reassess
                    else "followup"
                    if continuing
                    else "consultation"
                ),
                "reassess": reassess,
                "active_emergency": active_emergency,
                "summary_updated": summary_updated,
                "summary_chars": len(memory.get("summary") or ""),
                "summary_source": memory.get("summary_source", ""),
                "trace_id": scope.trace_id if scope else "",
                **meta,
            }
        ],
    }
