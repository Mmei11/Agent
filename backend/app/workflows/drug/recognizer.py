"""drug 药盒识别与说明书匹配：严格执行“先确认是这款药，再展示说明书”门控。"""

from __future__ import annotations

import os
import re

from backend.app.files.extractor import ExtractedDocument
from backend.app.safety.validators import checked_stream
from backend.app.llm.client import LLMError, chat_stream, fast_model, get_stream_emitter
from backend.app.tools.registry import call_tool

_CONFIRM_WORDS = ("确认，是这款药", "是这款", "就是这款", "确认是", "没错", "对的", "是的", "确认")
_REJECT_WORDS = ("不是这款", "认错了", "不对", "手动输入")
_DRUG_NAME_LINE_RE = re.compile(r"(?:药品名称|通用名|名称)[:：]\s*([^\n，。]+)")


def is_user_confirmation(user_message: str) -> bool:
    text = (user_message or "").strip()
    if not text:
        return False
    if any(w in text for w in _REJECT_WORDS):
        return False
    return any(w in text for w in _CONFIRM_WORDS)


def is_user_rejection(user_message: str) -> bool:
    text = (user_message or "").strip()
    return any(w in text for w in _REJECT_WORDS)


def extract_drug_query(docs: list[ExtractedDocument], user_message: str, prev_candidate: str = "") -> str:
    """提取用于检索 nmpa_drug_lookup 的药品名。"""
    msg = (user_message or "").strip()
    if is_user_confirmation(msg) and prev_candidate:
        return prev_candidate

    for doc in docs:
        if not doc.text:
            continue
        m = _DRUG_NAME_LINE_RE.search(doc.text)
        if m:
            return m.group(1).strip()
        first_line = doc.text.splitlines()[0].strip()
        if first_line:
            return first_line[:40]

    if msg and not is_user_rejection(msg):
        return msg[:60]
    return ""


def lookup_nmpa_drug(query: str) -> dict | None:
    if not query.strip():
        return None
    outcome = call_tool("nmpa_drug_lookup", {"query": query, "top_k": 1})
    if outcome.ok and isinstance(outcome.data, dict) and outcome.data.get("hits"):
        return outcome.data["hits"][0]
    return None


def build_confirm_or_retry_result(
    candidate: dict | None,
    docs: list[ExtractedDocument],
    user_message: str,
) -> dict:
    """确认前阶段：未匹配到清晰药名时请重拍/输入；匹配到候选药时先请用户确认。"""
    names = "、".join(d.filename for d in docs) or "药盒图片"
    if is_user_rejection(user_message):
        text = "好的，没关系，刚才可能是我认错了。请直接输入药盒上的中文通用名（例如：`布洛芬缓释胶囊`、`连花清瘟胶囊`），或者重新拍一张正面清晰的照片，我再帮您核对。"
        return {
            "status": "need_more_info",
            "text": text,
            "blocks": [{"type": "warning", "content": text}],
            "question": None,
            "suggested_replies": [],
            "pending_candidate": "",
        }

    if candidate is None:
        reasons = [d.error for d in docs if d.error]
        hint = f"（{'；'.join(reasons)}）" if reasons else ""
        text = (
            f"已收到 {names}，不过这次我暂时没能识别出明确的药品名称{hint}。"
            "别着急，为了不给错信息，麻烦重新拍一张正面清晰、能看清药品通用名与“国药准字”的照片，"
            "或直接把药盒上的药品名称发给我。"
        )
        return {
            "status": "need_more_info",
            "text": text,
            "blocks": [
                {"type": "list", "title": "已收到图片", "content": names},
                {"type": "warning", "content": text},
            ],
            "question": None,
            "suggested_replies": [],
            "pending_candidate": "",
        }

    brands = f"（{'/'.join(candidate['brand_names'])}）" if candidate.get("brand_names") else ""
    display_name = f"{candidate['generic_name']}{brands}"
    text = f"我先帮您看了一下，您提供的信息里识别到的药品可能是：**{display_name}**。为了不给错信息，想先跟您确认一下：您手边要核对的是这款药吗？"
    question = {
        "slot": "drug_confirm",
        "text": f"请问您要核对的是「{display_name}」吗？",
        "options": ["确认，是这款药", "不是这款，我手动输入药名"],
        "why": "认错药可能带来用药风险，需您确认后再展示对应中文说明书要点。",
        "impact": "disposition",
    }
    return {
        "status": "need_more_info",
        "text": text,
        "blocks": [
            {"type": "assessment", "title": "候选药品识别", "content": text},
        ],
        "question": question,
        "suggested_replies": question["options"],
        "pending_candidate": candidate["generic_name"],
    }


def build_confirmed_label_result(candidate: dict) -> dict:
    """用户确认后阶段：展示 NMPA 药品中文说明书安全核对卡（无剂量、处方药遵医嘱、不推荐替代）。"""
    brands = f"（常见商品名：{'/'.join(candidate['brand_names'])}）" if candidate.get("brand_names") else ""
    otc_cat = candidate.get("otc_category", "")
    is_rx = "处方药" in otc_cat and "非处方" not in otc_cat and "OTC" not in otc_cat

    rule_summary = (
        f"确认是**{candidate['generic_name']}**{brands}。我帮您把说明书里最需要留意的几点整理出来：\n"
        f"- **分类与适应症**：{otc_cat}；{candidate.get('indications', '')}\n"
        f"- **重点注意事项**：{candidate.get('warnings', '')}\n"
        f"- **禁用人群**：{candidate.get('contraindications', '')}\n"
        f"- **常见不良反应**：{candidate.get('adverse_reactions', '')}"
    )
    if is_rx:
        rule_summary += "\n\n还要特别提醒您：这款属于处方药，须凭医师处方并在医生指导下使用，具体用法和疗程请严格遵医嘱，别自行调整或停用。"

    final_text = rule_summary
    if os.getenv("USE_MODEL", "0") == "1":
        system_prompt = (
            "你是严谨、平和、耐心的药盒核对助手。"
            "你的任务是根据提供的国家药监局说明书摘要，把这次确认的药品用途和安全要点用白话讲清楚。\n"
            "硬性规则：\n"
            "1. **绝不给出具体用药剂量、频次或疗程**（如每日几次、每次几片/毫克）。\n"
            "2. **不推荐、不比较、不暗示任何替代药品**，只讲本次确认的药品。\n"
            "3. 若属于处方药，必须明确提醒“须凭医师处方并在医生指导下使用”。\n"
            "4. 语气自然、克制、耐心，像药师在窗口正常交代：不要刻意称赞用户、不要揣测用户心理、不夸张、不肉麻；直接讲清这药的主要用途与分类、最需要注意的安全点（如避免重复成分、禁用人群）以及出现哪些不适需要及时咨询医生或就医。"
            "不要机械拆成三段模板，不要使用 `###` 标题或“核心用途与分类 / 重点安全提示 / 禁用人群与就医信号”等固定栏目名；用 2–4 个自然段，必要时最多用 2–3 条 `- ` 短要点。\n"
            "5. **严禁使用任何 emoji 符号**；不确诊、不评价个人病情、不编造说明书之外的内容。\n"
            "6. 重点突出重复成分风险、禁忌人群与不良反应就医信号（200-380字）。"
        )
        try:
            res = chat_stream(
                [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": rule_summary},
                ],
                model=fast_model(),
                on_delta=checked_stream(get_stream_emitter()),
                max_tokens=600,
                temperature=0.2,
                timeout=30.0,
                prompt_name="drug_label_summary",
                prompt_version="v3",
            )
            if (res.content or "").strip():
                final_text = res.content.strip()
        except (LLMError, Exception):
            pass

    blocks = [
        {
            "type": "assessment",
            "title": f"{candidate['generic_name']} · 中文说明书核对",
            "content": final_text,
        },
        {
            "type": "list",
            "title": "说明书核对明细",
            "items": [
                f"分类：{otc_cat}",
                f"适应症：{candidate.get('indications', '')}",
                f"注意事项：{candidate.get('warnings', '')}",
                f"禁忌：{candidate.get('contraindications', '')}",
                f"不良反应：{candidate.get('adverse_reactions', '')}",
            ],
        },
        {
            "type": "warning",
            "title": "安全用药边界",
            "content": "具体用量请严格核对药盒内附纸质说明书或遵医师/药师指导，切勿将多种含相同成分的药物叠加服用。",
        },
    ]
    return {
        "status": "completed",
        "text": final_text,
        "blocks": blocks,
        "question": None,
        "suggested_replies": [],
        "pending_candidate": candidate["generic_name"],
    }
