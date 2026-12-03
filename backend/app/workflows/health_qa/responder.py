"""R2 health_qa answer-first 计划构建与 RespondMessage 渲染器。"""

from __future__ import annotations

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
from backend.app.skills.schema import SkillManifest

LIMITATIONS_TEXT = "本系统不提供确诊、处方或用药建议，请咨询专业人员。"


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


def _protocol_copy(skill_name: str, summary: str) -> tuple[str, list[dict[str, str]], str]:
    if skill_name == "pediatric_fever":
        assessment = (
            f"结合{summary}，儿童发热需要先关注精神反应、饮水尿量与呼吸情况，"
            "排除需要尽快就医的急症信号。"
        )
        advice = [
            {
                "condition": "如果出现精神差、嗜睡、呼吸急促、抽搐，或年龄小于 3 个月",
                "content": "请今天内尽快就医或直接前往急诊，避免延误。",
            },
            {
                "condition": "如果孩子精神尚可、能正常饮水且无上述危险信号",
                "content": "可先保证少量多次补液、保持环境舒适与物理降温，并每 4–6 小时复测体温观察变化。",
            },
        ]
        warning = "若出现持续高热不退、精神萎靡、拒食无泪、抽搐或呼吸困难，请立即就医。"
        return assessment, advice, warning

    if skill_name == "headache":
        assessment = (
            f"结合{summary}，头痛首先需要先排除突发剧烈头痛、发热伴颈部发硬、"
            "肢体无力或言语不清等紧急情况；常见方向多为紧张性或功能性头痛。"
        )
        advice = [
            {
                "condition": "如果出现上述危险信号或头痛持续快速加重",
                "content": "请今天内尽快就医或前往急诊，不要自行观察延误。",
            },
            {
                "condition": "如果没有上述危险信号",
                "content": "可先注意休息、补充水分、减少强光与噪声刺激，观察 24–48 小时变化。",
            },
        ]
        warning = "出现突发剧烈如炸裂样头痛、发热伴脖子硬、视物模糊、肢体无力或说话含糊，请立即就医。"
        return assessment, advice, warning

    if skill_name == "abdominal_pain":
        assessment = (
            f"结合{summary}，腹痛首先需要先排除剧烈绞痛、腹部发硬、持续呕吐、"
            "便血或高热等急腹症危险信号；轻度功能性或饮食相关不适可先观察变化。"
        )
        advice = [
            {
                "condition": "如果出现腹痛剧烈难忍、腹部发硬、便血、黑便或持续呕吐无法进水",
                "content": "请今天内尽快就医或直接前往急诊。",
            },
            {
                "condition": "如果没有上述危险信号",
                "content": "可先清淡饮食、少量饮水休息，观察腹痛是否局限或逐渐缓解。",
            },
        ]
        warning = "若腹痛逐渐加重并固定在右下腹、伴高热或持续呕吐，请立即就医。"
        return assessment, advice, warning

    assessment = (
        f"结合{summary}，首先需要先排除呼吸困难、胸痛、持续高热或意识改变等急症表现。"
    )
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
    warning = "如症状持续不缓解、进行性加重或出现新发严重不适，请及时就医。"
    return assessment, advice, warning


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


def build_answer_first_plan(
    *,
    skill_name: str,
    manifest: SkillManifest,
    case: ClinicalCase,
    collected_facts: dict[str, Any],
    missing_fields: list[str],
    tool_results: dict[str, Any],
    department_intent: bool,
    question: dict[str, Any] | None,
    disposition: str = "routine",
) -> Plan:
    """构建 R2 answer-first Plan（含初步判断、条件化建议、安全网、按需科室与最多 1 个问题）。"""
    summary = _case_summary(case)
    assessment, advice, warning = _protocol_copy(skill_name, summary)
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

    next_step = dept_text if dept_text else advice[1]["content"]
    final_result = ConsultationResult(
        status="completed",
        known_facts=dict(collected_facts or {}),
        unknowns=list(missing_fields or []),
        tools_used=list(tool_results.keys()),
        next_step=next_step,
        source_note=source_note,
        disposition=disposition or "routine",
        limitations=LIMITATIONS_TEXT,
    ).model_dump()

    return Plan(
        action="respond",
        assessment=assessment,
        advice=advice,
        warning=warning,
        question=question,
        meta={
            "status": "completed",
            "department": dept_name,
            "department_text": dept_text,
            "department_intent": department_intent,
            "disposition": disposition or "routine",
            "final_result": final_result,
            "extra_meta": {
                "disposition": disposition or "routine",
                "department": dept_name,
                "pending": question is not None,
            },
        },
    )


def render_health_qa_response(ctx: TurnContext, plan: Plan) -> RespondMessage:
    """把 answer-first Plan 渲染为单条 RespondMessage。"""
    blocks: list[ContentBlock] = []
    text_lines: list[str] = []

    if plan.assessment:
        blocks.append(ContentBlock(type="assessment", content=plan.assessment))
        text_lines.append(f"初步判断：{plan.assessment}")

    for item in plan.advice:
        cond = str(item.get("condition") or "").strip()
        content = str(item.get("content") or "").strip()
        if not content:
            continue
        blocks.append(ContentBlock(type="advice", condition=cond, content=content))
        prefix = f"- {cond}：" if cond else "- "
        text_lines.append(f"{prefix}{content}")

    dept_text = str(plan.meta.get("department_text") or "").strip()
    if dept_text:
        blocks.append(ContentBlock(type="text", title="就医方向", content=dept_text))
        text_lines.append(f"就医方向：{dept_text}")

    if plan.warning:
        blocks.append(ContentBlock(type="warning", content=plan.warning))
        text_lines.append(f"安全提示：{plan.warning}")

    question_obj: PendingQuestion | None = None
    suggested_replies: list[str] = []
    if plan.question:
        question_obj = PendingQuestion.model_validate(plan.question)
        suggested_replies = list(question_obj.options)
        text_lines.append(f"先确认：{question_obj.text}")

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
        final_result=final_result,
        meta=dict(plan.meta.get("extra_meta") or {}),
    )
