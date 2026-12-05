"""R2 health_qa 追问与科室意图策略：answer-first、pending_question 生命周期。"""

from __future__ import annotations

import os
import re
from typing import Any

from backend.app.clinical.case import ClinicalCase
from backend.app.skills.schema import SkillManifest

DEPARTMENT_INTENT_PATTERNS = (
    re.compile(r"(挂什么科|挂哪个科|看什么科|去哪个科|去什么科|什么科室|哪个科室)"),
    re.compile(r"(看什么医生|找什么医生|怎么挂号|挂号)"),
    re.compile(r"(要不要去医院|需不需要去医院|要去医院吗|就诊方向)"),
)

SHORT_ANSWER_WORDS = {
    "有",
    "没有",
    "无",
    "没",
    "是",
    "不是",
    "会",
    "不会",
    "说不清",
    "不清楚",
    "不知道",
    "不确定",
    "还好",
    "正常",
}

RED_FLAG_QUESTIONS: dict[str, dict[str, Any]] = {
    "headache": {
        "slot": "red_flags",
        "text": "你现在有没有突发剧烈头痛、发热伴脖子硬、手脚无力或说话含糊？",
        "why": "这决定是否需要立即急诊，而不是居家观察或普通门诊。",
        "impact": "disposition",
        "options": ["有", "没有", "说不清"],
    },
    "abdominal_pain": {
        "slot": "red_flags",
        "text": "你现在有没有剧烈腹痛伴腹肌发硬、持续呕吐、便血或高热？",
        "why": "这决定是否需要急诊排查急腹症，而不是先观察。",
        "impact": "disposition",
        "options": ["有", "没有", "说不清"],
    },
    "default": {
        "slot": "red_flags",
        "text": "目前有没有呼吸困难、剧烈疼痛、持续高热或意识改变等急症表现？",
        "why": "这决定是否需要立即急诊，而不是先居家观察。",
        "impact": "disposition",
        "options": ["有", "没有", "说不清"],
    },
}

FIELD_WHY_MAP: dict[str, str] = {
    "年龄": "不同年龄段的处置阈值不同，尤其婴幼儿需要更保守的就医评估。",
    "精神状态": "精神反应与进食饮水情况直接决定是否需要当天尽快就医。",
    "测量值": "具体体温数值有助于判断是否属于高热及是否需要尽快就医。",
    "伴随表现": "是否伴随呼吸、神经或消化道症状会影响处置级别与就医方向。",
    "持续时间": "症状持续时间长短会影响观察边界与是否需要门诊评估。",
}


def health_qa_answer_first_enabled() -> bool:
    """开关：HEALTH_QA_ANSWER_FIRST=0 时回退旧的固定追问 + 默认科室路径。"""
    return os.getenv("HEALTH_QA_ANSWER_FIRST", "1") != "0"


def detect_department_intent(text: str) -> bool:
    """只有用户显式问科室/挂号/要不要去医院时才激活 department_route。"""
    cleaned = (text or "").strip()
    if not cleaned:
        return False
    return any(pattern.search(cleaned) for pattern in DEPARTMENT_INTENT_PATTERNS)


def resolve_pending_question(
    pending: dict[str, Any] | None,
    message: str,
    new_facts: dict[str, list[str]],
    turn_id: int,
) -> tuple[dict[str, Any] | None, dict[str, list[str]], bool]:
    """处理上一轮遗留的 pending_question 生命周期。

    返回：(下一状态 pending_question, 需要绑定到 collected_facts 的新字段, 本轮是否命中回答)
    """
    if not pending:
        return None, {}, False

    slot = str(pending.get("slot") or "").strip()
    options = [str(item).strip() for item in (pending.get("options") or [])]
    expires_turn = int(pending.get("expires_turn") or 0)
    cleaned = (message or "").strip()

    # 1. 字段已在 intake 抽取中被直接提取到（例如问“年龄”时用户答“三岁”）
    if slot and slot in new_facts and new_facts[slot]:
        return None, {}, True

    # 2. 短回答或命中快捷选项（包括“说不清”）：绑定到 slot 并清空 pending
    is_short_reply = (
        cleaned in options
        or cleaned in SHORT_ANSWER_WORDS
        or (len(cleaned) <= 12 and any(word == cleaned for word in options))
    )
    if slot and is_short_reply:
        return None, {slot: [cleaned]}, True

    # 3. 超过有效期仍未回答：过期清空，不阻塞后续对话
    if expires_turn and turn_id > expires_turn:
        return None, {}, False

    # 4. 用户换了话题但未过期：保留一轮，不重复追问
    return dict(pending), {}, False


def compile_question_policy(
    skill_name: str,
    manifest: SkillManifest,
    case: ClinicalCase,
) -> dict[str, list[str]]:
    """从 manifest 声明读取潜在风险排查项；不再硬编码病种分支。"""
    must_ask = list(manifest.must_ask) if manifest.must_ask else ["red_flags"]
    never_ask = [
        field
        for field in manifest.required_fields
        if field not in set(must_ask)
    ]
    return {
        "must_ask": must_ask,
        "ask_if": [],
        "never_ask": never_ask,
    }


def _already_asked(slot: str, question_text: str, asked_questions: list[str]) -> bool:
    joined = " ".join(asked_questions or [])
    if question_text and question_text in joined:
        return True
    if slot and f"[{slot}]" in joined:
        return True
    return False


def select_answer_first_question(
    *,
    skill_name: str,
    manifest: SkillManifest,
    case: ClinicalCase,
    collected_facts: dict[str, Any],
    asked_questions: list[str],
    pending_question: dict[str, Any] | None,
    turn_id: int,
) -> dict[str, Any] | None:
    """选出最多 1 个会改变处置级别的高信息增益问题；无必要时返回 None。"""
    if pending_question:
        return dict(pending_question)

    policy = compile_question_policy(skill_name, manifest, case)
    candidates = [*policy["must_ask"], *policy["ask_if"]]

    for slot in candidates:
        if slot == "red_flags":
            if "red_flags" in collected_facts:
                continue
            if manifest.risk_question is not None:
                template = {
                    "slot": manifest.risk_question.slot,
                    "text": manifest.risk_question.text,
                    "why": manifest.risk_question.why,
                    "impact": "disposition",
                    "options": list(manifest.risk_question.options or ["有", "没有", "说不清"]),
                }
            else:
                template = RED_FLAG_QUESTIONS.get(skill_name, RED_FLAG_QUESTIONS["default"])
            if _already_asked("red_flags", template["text"], asked_questions):
                continue
            return {
                **template,
                "source": f"{skill_name}_protocol",
                "asked_turn": turn_id,
                "expires_turn": turn_id + 2,
            }

        if slot in collected_facts and collected_facts[slot]:
            continue
        if slot == "年龄" and case.age_months is not None:
            continue
        if slot == "测量值" and case.temperature_c is not None:
            continue
        if slot == "持续时间" and case.duration_days is not None:
            continue

        q_text = manifest.question_templates.get(slot, "")
        if not q_text or _already_asked(slot, q_text, asked_questions):
            continue

        options = list(manifest.reply_options.get(slot) or [])
        if "说不清" not in options:
            options.append("说不清")

        return {
            "slot": slot,
            "text": q_text,
            "why": FIELD_WHY_MAP.get(slot, "这有助于确认更稳妥的就医或观察边界。"),
            "impact": "disposition",
            "options": options[:4],
            "source": f"{skill_name}_protocol",
            "asked_turn": turn_id,
            "expires_turn": turn_id + 2,
        }

    return None
