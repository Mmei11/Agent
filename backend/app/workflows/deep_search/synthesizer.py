"""deep_search 证据综合器：生成精简亲和的循证简报，并确保正文角标与右侧引用 100% 一致。"""

from __future__ import annotations

import os
import re

from backend.app.safety.validators import checked_stream
from backend.app.llm.client import LLMError, chat_stream, fast_model, get_stream_emitter
from backend.app.workflows.deep_search.executor import EvidenceItem
from backend.app.workflows.deep_search.planner import SearchPlan

_BRACKET_CITE_RE = re.compile(r"\[(\d+)\]")
_MAX_CITED_DOCS = 10


def _source_tag(item: EvidenceItem) -> str:
    src = (item.source or "").lower()
    title = (item.title or "").lower()
    if "pubmed" in src:
        return "文献"
    if "clinicaltrials" in src:
        return "临床试验"
    if "openfda" in src:
        return "药品监管"
    if "药监" in src or "nmpa" in src:
        return "药品说明"
    if "检验" in src or "糖尿病" in src or "血脂" in src or "心血管" in src:
        return "检验标准"
    if "指南" in src or "指南" in title:
        return "指南"
    if "共识" in src or "共识" in title:
        return "共识"
    return "权威资料"


def _select_diverse_evidences(evidences: list[EvidenceItem], limit: int = _MAX_CITED_DOCS) -> list[EvidenceItem]:
    """按来源多样性轮流精选最多 5 篇高价值证据，避免单一来源刷屏。"""
    if len(evidences) <= limit:
        return list(evidences)

    buckets: dict[str, list[EvidenceItem]] = {}
    for item in evidences:
        buckets.setdefault(_source_tag(item), []).append(item)

    selected: list[EvidenceItem] = []
    keys = list(buckets.keys())
    while len(selected) < limit and any(buckets.values()):
        for k in keys:
            if buckets[k] and len(selected) < limit:
                selected.append(buckets[k].pop(0))
    return selected


def _sync_citations_with_body(
    candidates: list[EvidenceItem],
    body_text: str,
) -> tuple[str, list[dict]]:
    """只保留正文中实际引用到的证据，并按首次出现顺序重编号为 [1]..[N]。"""
_META_BRACKET_RE = re.compile(r"\s*\[[^\]]*[\u4e00-\u9fff]+[^\]]*\]")


def _sync_citations_with_body(
    candidates: list[EvidenceItem],
    body_text: str,
) -> tuple[str, list[dict]]:
    """只保留正文中实际引用到的证据，并按首次出现顺序重编号为 [1]..[N]。

    如果正文认为候选资料均不相关、没有引用任何编号，则返回空 citations，绝不强行硬塞。
    """
    cleaned_body = _META_BRACKET_RE.sub("", body_text or "")
    seen_old: list[int] = []
    for m in _BRACKET_CITE_RE.finditer(cleaned_body):
        num = int(m.group(1))
        if 1 <= num <= len(candidates) and num not in seen_old:
            seen_old.append(num)

    old_to_new = {old: new for new, old in enumerate(seen_old, start=1)}

    def _replace(match: re.Match) -> str:
        old = int(match.group(1))
        new = old_to_new.get(old)
        return f"[{new}]" if new is not None else ""

    synced_text = _BRACKET_CITE_RE.sub(_replace, cleaned_body)
    synced_text = re.sub(r"[ \t]+\n", "\n", synced_text).strip()

    citations: list[dict] = []
    for old_idx in seen_old:
        item = candidates[old_idx - 1]
        d = item.to_dict()
        d["index"] = old_to_new[old_idx]
        d["tag"] = _source_tag(item)
        citations.append(d)

    return synced_text, citations


def _format_rule_brief(
    user_message: str,
    candidates: list[EvidenceItem],
    failed_sources: dict[str, str],
) -> str:
    """无模型或模型异常时的亲和简洁兜底。"""
    if not candidates:
        if failed_sources:
            return (
                "目前外部文献检索源暂时没有返回可用结果，建议您稍后再试，"
                "或者补充更具体的英文疾病名称、PMID 或临床试验 NCT 编号。"
            )
        return (
            f"暂未检索到与“{user_message}”直接匹配的权威文献或临床试验，"
            "您可以换用更具体的症状或英文关键词再试试。"
        )

    lines = [
        f"关于您关心的「{user_message}」，我为您从权威医学资料中挑选了以下重点内容：",
        "### 一、核心要点整理",
    ]
    for idx, item in enumerate(candidates, start=1):
        snippet = re.sub(r"\s+", " ", item.snippet).strip()
        lines.append(f"- **{item.title}**：{snippet} [{idx}]")
    lines.append(
        "以上内容来自权威指南与医学文献，仅供您参考；如果症状持续或加重，建议携带资料向专科医生面诊确认。"
    )
    return "\n\n".join(lines)


def synthesize_brief(
    user_message: str,
    plan: SearchPlan,
    search_output: dict,
) -> dict:
    """将多源证据综合为精简亲和的循证简报，确保正文角标与右侧引用严格一致。"""
    all_evidences: list[EvidenceItem] = list(search_output.get("evidences") or [])
    failed_sources: dict[str, str] = dict(search_output.get("failed_sources") or {})
    queries = [q for q in (plan.chinese_query, plan.english_query) if q]

    retrieved_items = [
        {
            "title": item.title,
            "tag": _source_tag(item),
            "source": item.source,
        }
        for item in all_evidences[:12]
    ]

    candidates = _select_diverse_evidences(all_evidences, limit=_MAX_CITED_DOCS)

    if os.getenv("USE_MODEL", "0") != "1":
        raw_text = _format_rule_brief(user_message, candidates, failed_sources)
        synced_text, citations = _sync_citations_with_body(candidates, raw_text)
        return {
            "status": "completed" if candidates else "need_more_info",
            "text": synced_text,
            "blocks": [{"type": "text", "content": synced_text}],
            "citations": citations,
            "search_stats": {
                "retrieved_count": len(all_evidences),
                "cited_count": len(citations),
                "queries": queries,
                "sources": list(plan.sources),
                "retrieved_items": retrieved_items,
            },
        }

    evidence_context = (
        "\n".join(
            f"[{idx}] ({_source_tag(item)}·{item.source}) {item.title} | 标识:{', '.join(item.identifiers) or '无'} | 要点:{item.snippet}"
            for idx, item in enumerate(candidates, start=1)
        )
        if candidates
        else "（本次未检索到高度匹配的外部或本地文献，请直接基于权威医学/营养学共识解答，勿标注任何数字角标。）"
    )
    system_prompt = (
        "你是专业、自然且有温度的医疗循证助手（深度搜索模式）。请撰写简短干练的中文研究要点。\n"
        "硬性要求：\n"
        "1. **自然切入开头**（1-2句话）：**严禁使用“你好”、“你好呀”、“您好”等固定寒暄开头**，也不要说“基于检索式”等机器腔；请直接针对用户问题给出核心结论或温和共情引入，句式随问题自然变化。\n"
        "2. **充分展开正文**：总字数控制在 **600-1000 字**，分 **3-4 个小节**（使用 `### 一、...`、`### 二、...`、`### 三、...`），每节用 `- **重点词**：说明` 分点提炼，充分覆盖检索到的关键信息与不同来源，不要为省字数过度压缩内容。\n"
        "3. **相关性与严格引用**：下方资料仅作参考。**只有当某条资料与用户问题直接相关时，才在对应句末标注 `[1]`..`[N]`**；如果资料与问题主题无关，**请直接忽略，绝对不要强行引用，也绝对不要输出 `[未直接编号...]`、`[常识]` 等任何中文说明型方括号**！方括号内只能是纯数字或完全不写。\n"
        "4. **禁止文末参考文献**与**安全边界**：不要在正文末尾列参考文献清单；科普药物时聚焦作用机制、常见用途、剂型特点与不良反应警示，不对个人开具具体每日服用次数或用量方案；结尾用一句贴心提醒收尾（不构成确诊或处方，不适及时线下就医）。"
    )
    user_prompt = f"用户问题：{user_message}\n\n可引用资料：\n{evidence_context}"

    try:
        emitter = get_stream_emitter()
        res = chat_stream(
            [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            model=fast_model(),
            on_delta=checked_stream(emitter),
            max_tokens=1600,
            temperature=0.45,
            timeout=45.0,
            prompt_name="deep_search_synthesize",
            prompt_version="v4",
        )
        summary_text = (res.content or "").strip()
        if not summary_text:
            raise LLMError("模型返回空简报")
        # 去掉模型万一自己带出的“参考文献”尾巴
        summary_text = re.split(r"\n+#{1,4}\s*参考文献", summary_text)[0].strip()
        synced_text, citations = _sync_citations_with_body(candidates, summary_text)
        return {
            "status": "completed",
            "text": synced_text,
            "blocks": [{"type": "text", "content": synced_text}],
            "citations": citations,
            "search_stats": {
                "retrieved_count": len(all_evidences),
                "cited_count": len(citations),
                "queries": queries,
                "sources": list(plan.sources),
                "retrieved_items": retrieved_items,
            },
        }
    except (LLMError, Exception):
        raw_text = _format_rule_brief(user_message, candidates, failed_sources)
        synced_text, citations = _sync_citations_with_body(candidates, raw_text)
        return {
            "status": "completed" if candidates else "need_more_info",
            "text": synced_text,
            "blocks": [{"type": "text", "content": synced_text}],
            "citations": citations,
            "search_stats": {
                "retrieved_count": len(all_evidences),
                "cited_count": len(citations),
                "queries": queries,
                "sources": list(plan.sources),
                "retrieved_items": retrieved_items,
            },
        }
