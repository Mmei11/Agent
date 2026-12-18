"""R2 health_qa answer-first 计划构建与 RespondMessage 渲染器。"""

from __future__ import annotations

import os
import re
from typing import Any

from backend.app.agent.result import ConsultationResult
from backend.app.clinical.case import ClinicalCase, format_age, format_duration
from backend.app.core.contracts import (
    ContentBlock,
    PendingQuestion,
    Plan,
    RespondMessage,
    TurnContext,
)
from backend.app.memory.summary import SUMMARY_MAX_CHARS
from backend.app.skills.schema import SkillManifest
from backend.app.workflows.health_qa.policy import select_answer_first_question

LIMITATIONS_TEXT = "本系统不提供确诊、处方或用药建议，请咨询专业人员。"
_USER_PERSPECTIVE = re.compile(r"^(?:(?:如果|假如|要是|按|按照|根据|就|像|对|对于|以)\s*)?我")


def _case_summary(case: ClinicalCase) -> str:
    parts: list[str] = []
    if case.age_months is not None:
        parts.append(f"年龄 {format_age(case.age_months)}")
    if case.chief_complaint:
        parts.append(f"主诉为{case.chief_complaint}")
    if case.temperature_c is not None:
        parts.append(f"体温 {case.temperature_c:g} ℃")
    if case.duration_days is not None:
        parts.append(f"持续 {format_duration(case.duration_days)}")
    if case.associated:
        parts.append(f"伴随{'、'.join(case.associated[:3])}")
    return "，".join(parts) if parts else "目前的症状描述"


def _protocol_copy(
    manifest: SkillManifest, summary: str
) -> tuple[str, list[str], list[dict[str, str]], str]:
    guidance = manifest.care_guidance
    if guidance is not None and guidance.assessment_focus:
        assessment = guidance.assessment_focus.replace("{summary}", summary)
        possible_causes = list(guidance.possible_causes or [])
        home_care = (
            guidance.home_care
            or "可先注意休息、规律饮水并密切观察 24–48 小时的变化。"
        )
        if guidance.avoid:
            home_care = f"{home_care} {guidance.avoid}"
        advice = [
            {
                "condition": "如果出现上述危险信号或症状明显加重",
                "content": guidance.urgent_advice
                or "请今天内尽快就医或直接前往急诊，避免延误。",
            },
            {
                "condition": "如果整体平稳且无上述危险信号",
                "content": home_care,
            },
        ]
        return assessment, possible_causes, advice, ""

    assessment = (
        f"结合{summary}，首先需要先排除呼吸困难、胸痛、持续高热或意识改变等急症表现。"
    )
    possible_causes = [
        "常见诱因可能与近期劳累、作息波动、环境刺激或一般性感染相关（仅供参考，不能替代医生诊断）。",
        "不同伴随症状对应的可能原因差异较大，若持续不缓解建议结合线下体检确认。",
    ]
    advice = [
        {
            "condition": "如果症状明显加重或伴随上述危险信号",
            "content": "请今天内尽快就医评估，避免延误。",
        },
        {
            "condition": "如果整体平稳且无危险信号",
            "content": "可先注意休息、规律饮水并密切观察 24–48 小时的变化。",
        },
    ]
    return assessment, possible_causes, advice, ""


def _default_follow_up_prompts(manifest: SkillManifest) -> list[str]:
    guidance = manifest.care_guidance
    if guidance is not None and guidance.follow_up_prompts:
        return list(guidance.follow_up_prompts[:2])
    return ["平时怎么护理缓解？", "什么情况需要去医院？"]


def _as_user_question(prompt: str) -> str:
    # 用用户已描述的情况指代患者，避免把替家人咨询改成自己有症状。
    return prompt if _USER_PERSPECTIVE.match(prompt) else f"按我描述的情况，{prompt}"


def _extract_citations(
    tool_results: dict[str, Any], *, department_intent: bool
) -> list[dict[str, Any]]:
    citations: list[dict[str, Any]] = []
    seen: set[str] = set()
    tool_order = ["guideline_retrieve"]
    if department_intent:
        tool_order.insert(0, "department_route")
    for name in tool_order:
        hits = (tool_results.get(name) or {}).get("hits") or []
        for hit in hits:
            source = hit.get("source") or {}
            title = str(hit.get("title") or source.get("title") or "").strip()
            source_title = str(source.get("title") or "").strip()
            key = f"{title}|{source_title}"
            if not title or key in seen:
                continue
            seen.add(key)
            citations.append(
                {
                    "title": title,
                    "source_title": source_title,
                    "url": str(source.get("url") or ""),
                    "verified": bool(source.get("verified")),
                    "review_status": str(source.get("review_status") or "pending"),
                }
            )
            if len(citations) >= 5:
                return citations
    return citations


def _format_source_note(hit: dict[str, Any]) -> str:
    source = hit.get("source") or {}
    title = source.get("title") or source.get("id") or hit.get("title") or ""
    if not title:
        return ""
    if not source.get("verified"):
        suffix = "（未核实）"
    elif source.get("review_status") == "source_mapped":
        suffix = "（来源已核对，临床审核待完成）"
    else:
        suffix = ""
    return f"来源：{title}{suffix}"


def _resolve_department(
    *,
    department_intent: bool,
    tool_results: dict[str, Any],
    manifest: SkillManifest,
) -> tuple[str, str]:
    if not department_intent:
        return "", ""
    dept_result = tool_results.get("department_route") or {}
    dept = str(dept_result.get("department") or "").strip()
    if not dept and manifest.preferred_department:
        dept = manifest.preferred_department.strip()
    if dept:
        return (
            dept,
            f"按目前信息，可以先考虑前往【{dept}】就诊；如果当地医院没有对应专科，可先挂全科或内科/急诊初筛。",
        )
    return (
        "",
        "目前尚未匹配到明确专科，建议先挂全科或普通内科门诊，由接诊医生进一步分诊。",
    )


def _already_asked_text(slot: str, text: str, asked_questions: list[str]) -> bool:
    joined = " ".join(asked_questions or [])
    if text and text in joined:
        return True
    if slot and f"[{slot}]" in joined:
        return True
    return False


def _recent_dialogue(conversation: list[dict[str, Any]] | None) -> list[dict[str, str]]:
    items = []
    for entry in (conversation or [])[-6:]:
        role = str(entry.get("role") or "")
        text = str(entry.get("text") or "").strip()
        if role and text:
            items.append({"role": role, "text": text[:300]})
    return items


def build_answer_first_plan(
    *,
    skill_name: str,
    manifest: SkillManifest,
    case: ClinicalCase,
    collected_facts: dict[str, Any],
    missing_fields: list[str],
    tool_results: dict[str, Any],
    department_intent: bool,
    question: dict[str, Any] | None = None,
    disposition: str = "routine",
    user_message: str = "",
    conversation: list[dict[str, Any]] | None = None,
    asked_questions: list[str] | None = None,
    pending_question: dict[str, Any] | None = None,
    history_summary: str = "",
    turn_id: int = 0,
    use_model: bool | None = None,
) -> Plan:
    """构建 R2 回答 Plan：初步判定 + 可能原因 + 建议方案 + 安全提示 + 潜在风险可选问题。"""
    summary = _case_summary(case)
    assessment, possible_causes, advice, warning = _protocol_copy(manifest, summary)
    follow_up_prompts = _default_follow_up_prompts(manifest)
    chosen_question = question
    chosen_disposition = disposition or "routine"
    llm_usage: dict[str, Any] = {}
    llm_mode = os.getenv("USE_MODEL") == "1" if use_model is None else use_model

    if llm_mode and user_message.strip():
        try:
            from backend.app.workflows.health_qa.responder_llm import (
                generate_answer_plan_with_meta,
            )

            # 键序按稳定性排列：稳定前缀在前、易变内容在后，便于命中前缀缓存。
            llm_ctx = {
                "skill": skill_name,
                "protocol_guidance": (
                    manifest.care_guidance.model_dump()
                    if manifest.care_guidance is not None
                    else {}
                ),
                "collected_facts": collected_facts,
                "asked_questions": list(asked_questions or []),
                "case_summary": summary,
                "history_summary": str(history_summary or "").strip()[:SUMMARY_MAX_CHARS],
                "recent_conversation": _recent_dialogue(conversation),
                "department_intent": department_intent,
                "existing_pending_question": pending_question,
                "latest_user_message": user_message,
            }
            llm_plan, usage = generate_answer_plan_with_meta(llm_ctx)
            llm_usage = {
                "model": usage.model,
                "input_tokens": usage.input_tokens,
                "output_tokens": usage.output_tokens,
                "cached_input_tokens": getattr(usage, "cached_input_tokens", None),
                "latency_ms": usage.latency_ms,
                "cost_estimate": usage.cost_estimate,
            }
            assessment = llm_plan.assessment
            possible_causes = list(llm_plan.possible_causes or [])
            advice = [
                {"condition": item.condition, "content": item.content}
                for item in llm_plan.advice
            ]
            warning = llm_plan.warning
            chosen_disposition = llm_plan.disposition or chosen_disposition
            model_prompts = [
                item.strip() for item in llm_plan.follow_up_prompts if item.strip()
            ]
            if model_prompts:
                follow_up_prompts = model_prompts[:2]

            if pending_question:
                chosen_question = dict(pending_question)
            elif llm_plan.need_question and llm_plan.question is not None:
                q = llm_plan.question
                if not _already_asked_text(q.slot, q.text, list(asked_questions or [])):
                    options = list(q.options or ["有", "没有", "说不清"])[:4]
                    chosen_question = {
                        "slot": q.slot,
                        "text": q.text,
                        "why": q.why,
                        "impact": q.impact,
                        "options": options,
                        "source": f"{skill_name}_llm",
                        "asked_turn": turn_id,
                        "expires_turn": turn_id + 2,
                    }
                else:
                    chosen_question = None
            else:
                chosen_question = None
        except Exception as exc:
            # 只记录错误类型，禁止把包含输入或凭据的异常正文写进 trace。
            llm_usage = {"fallback": True, "error_type": type(exc).__name__}
            if chosen_question is None and turn_id > 0:
                chosen_question = select_answer_first_question(
                    skill_name=skill_name,
                    manifest=manifest,
                    case=case,
                    collected_facts=collected_facts,
                    asked_questions=list(asked_questions or []),
                    pending_question=pending_question,
                    turn_id=turn_id,
                )
    elif chosen_question is None and turn_id > 0:
        chosen_question = select_answer_first_question(
            skill_name=skill_name,
            manifest=manifest,
            case=case,
            collected_facts=collected_facts,
            asked_questions=list(asked_questions or []),
            pending_question=pending_question,
            turn_id=turn_id,
        )

    dept_name, dept_text = _resolve_department(
        department_intent=department_intent,
        tool_results=tool_results,
        manifest=manifest,
    )

    guideline_result = tool_results.get("guideline_retrieve") or {}
    guideline_hits = guideline_result.get("hits") or []
    source_note = ""
    if department_intent and (tool_results.get("department_route") or {}).get("hits"):
        source_note = _format_source_note(tool_results["department_route"]["hits"][0])
    elif guideline_hits:
        source_note = _format_source_note(guideline_hits[0])

    citations = _extract_citations(tool_results, department_intent=department_intent)
    next_step = dept_text if dept_text else (advice[-1]["content"] if advice else assessment)
    final_result = ConsultationResult(
        status="completed",
        known_facts=dict(collected_facts or {}),
        unknowns=list(missing_fields or []),
        tools_used=list(tool_results.keys()),
        next_step=next_step,
        source_note=source_note,
        disposition=chosen_disposition,
        limitations=LIMITATIONS_TEXT,
    ).model_dump()

    return Plan(
        action="respond",
        assessment=assessment,
        advice=advice,
        warning=warning,
        question=chosen_question,
        meta={
            "status": "completed",
            "possible_causes": possible_causes,
            "follow_up_prompts": [
                _as_user_question(prompt.strip())
                for prompt in follow_up_prompts
                if prompt.strip()
            ],
            "citations": citations,
            "department": dept_name,
            "department_text": dept_text,
            "department_intent": department_intent,
            "disposition": chosen_disposition,
            "llm_usage": llm_usage,
            "final_result": final_result,
            "extra_meta": {
                "disposition": chosen_disposition,
                "department": dept_name,
                "pending": chosen_question is not None,
            },
        },
    )


def render_health_qa_response(ctx: TurnContext, plan: Plan) -> RespondMessage:
    """把 answer-first Plan 渲染为单条 RespondMessage；自然回答输出为连贯正文。"""
    blocks: list[ContentBlock] = []
    text_lines: list[str] = []

    possible_causes = [
        str(item).strip()
        for item in (plan.meta.get("possible_causes") or [])
        if str(item).strip()
    ]
    has_sections = bool(possible_causes or plan.advice)
    dept_text = str(plan.meta.get("department_text") or "").strip()

    if not has_sections and plan.assessment:
        body = plan.assessment
        if dept_text:
            body = f"{body}\n\n{dept_text}"
        blocks.append(ContentBlock(type="text", title="", content=body))
        text_lines.append(body)
    elif plan.assessment:
        blocks.append(
            ContentBlock(
                type="assessment",
                title="初步判定",
                content=plan.assessment,
            )
        )
        text_lines.append(f"初步判定：{plan.assessment}")

    if possible_causes:
        blocks.append(
            ContentBlock(
                type="list",
                title="可能原因",
                items=possible_causes,
            )
        )
        text_lines.append("可能原因：")
        for cause in possible_causes:
            text_lines.append(f"- {cause}")

    if plan.advice:
        text_lines.append("建议方案：")
    for idx, item in enumerate(plan.advice):
        cond = str(item.get("condition") or "").strip()
        content = str(item.get("content") or "").strip()
        if not content:
            continue
        blocks.append(
            ContentBlock(
                type="advice",
                title="建议方案" if idx == 0 else "",
                condition=cond,
                content=content,
            )
        )
        prefix = f"- {cond}：" if cond else "- "
        text_lines.append(f"{prefix}{content}")

    if dept_text and has_sections:
        blocks.append(ContentBlock(type="text", title="就医方向", content=dept_text))
        text_lines.append(f"就医方向：{dept_text}")

    question_obj: PendingQuestion | None = None
    suggested_replies: list[str] = []
    if plan.question:
        question_obj = PendingQuestion.model_validate(plan.question)
        suggested_replies = list(question_obj.options)
        text_lines.append(f"需要确认：{question_obj.text}")

    final_result = dict(plan.meta.get("final_result") or {})
    source_note = str(final_result.get("source_note") or "").strip()
    if source_note:
        blocks.append(ContentBlock(type="citation", content=source_note))
        text_lines.append(source_note)

    return RespondMessage(
        mode=ctx.mode or "health_qa",
        status="completed",
        text="\n".join(text_lines),
        blocks=blocks,
        question=question_obj,
        suggested_replies=suggested_replies,
        follow_up_prompts=list(plan.meta.get("follow_up_prompts") or []),
        citations=list(plan.meta.get("citations") or []),
        final_result=final_result,
        meta=dict(plan.meta.get("extra_meta") or {}),
    )
