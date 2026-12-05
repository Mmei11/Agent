"""deep_search 证据综合器：生成对标专业循证风格的中文研究简报与角标引用。"""

from __future__ import annotations

import os
import re

from backend.app.llm.client import LLMError, chat_stream, get_stream_emitter
from backend.app.workflows.deep_search.executor import EvidenceItem
from backend.app.workflows.deep_search.planner import SearchPlan

_BRACKET_CITE_RE = re.compile(r"\[(\d+)\]")


def _source_tag(item: EvidenceItem) -> str:
    src = (item.source or "").lower()
    title = (item.title or "").lower()
    if "pubmed" in src:
        return "文献"
    if "clinicaltrials" in src:
        return "临床试验"
    if "openfda" in src:
        return "药品监管"
    if "指南" in src or "指南" in title:
        return "指南"
    if "共识" in src or "共识" in title:
        return "共识"
    return "权威资料"


def _indexed_citations(evidences: list[EvidenceItem], body_text: str) -> tuple[list[dict], int]:
    """为每条证据分配 1-based 编号，并统计正文中实际引用的篇数。"""
    cited_nums = {int(m) for m in _BRACKET_CITE_RE.findall(body_text or "") if m.isdigit()}
    citations: list[dict] = []
    for idx, item in enumerate(evidences[:12], start=1):
        d = item.to_dict()
        d["index"] = idx
        d["tag"] = _source_tag(item)
        d["cited"] = idx in cited_nums or not cited_nums
        citations.append(d)
    cited_count = sum(1 for c in citations if c["cited"]) if cited_nums else len(citations)
    return citations, cited_count


def _format_rule_brief(
    user_message: str,
    plan: SearchPlan,
    evidences: list[EvidenceItem],
    failed_sources: dict[str, str],
) -> tuple[str, list[dict]]:
    """无模型或模型超时时的确定性简报拼装（含 [1][2] 引用角标）。"""
    if not evidences:
        if failed_sources:
            text = (
                f"当前外部或本地检索源暂未返回可用证据（检索式：`{plan.english_query}`）。"
                "建议稍后重试，或提供更具体的英文疾病/药物名称、PMID 或 NCT 编号。"
            )
        else:
            text = (
                f"暂时没有检索到与“{user_message}”直接匹配的权威文献或临床试验"
                f"（检索式：`{plan.english_query}`）。建议换用更具体的疾病或英文关键词重试。"
            )
        return text, [{"type": "text", "content": text}]

    lines = [
        f"围绕「{user_message}」，已基于检索式 `{plan.english_query}` 完成多源循证资料检索，核心要点整理如下："
    ]
    for idx, item in enumerate(evidences[:8], start=1):
        id_str = f"（{'；'.join(item.identifiers)}）" if item.identifiers else ""
        snippet = re.sub(r"\s+", " ", item.snippet).strip()
        lines.append(f"{idx}. **{item.title}**{id_str}：{snippet} [{idx}]")

    note = "以上内容基于检索到的权威文献与指南整理，仅供循证参考，不替代专业医师当面诊疗。"
    lines.append(note)
    text = "\n\n".join(lines)
    blocks = [{"type": "text", "content": text}]
    return text, blocks


def synthesize_brief(
    user_message: str,
    plan: SearchPlan,
    search_output: dict,
) -> dict:
    """将多源证据综合为带行内引用角标 `[1][2]` 的结构化循证简报（支持 SSE 流式）。"""
    evidences: list[EvidenceItem] = list(search_output.get("evidences") or [])
    failed_sources: dict[str, str] = dict(search_output.get("failed_sources") or {})
    queries = [q for q in (plan.chinese_query, plan.english_query) if q]

    if not evidences or os.getenv("USE_MODEL", "0") != "1":
        text, blocks = _format_rule_brief(user_message, plan, evidences, failed_sources)
        citations, cited_count = _indexed_citations(evidences, text)
        return {
            "status": "completed" if evidences else "need_more_info",
            "text": text,
            "blocks": blocks,
            "citations": citations,
            "search_stats": {
                "retrieved_count": len(evidences),
                "cited_count": cited_count,
                "queries": queries,
                "sources": list(plan.sources),
            },
        }

    evidence_context = "\n".join(
        f"[{idx}] 来源:{item.source} | 标题:{item.title} | 标识:{', '.join(item.identifiers) or '无'} | 原文:{item.snippet}"
        for idx, item in enumerate(evidences[:10], start=1)
    )
    system_prompt = (
        "你是蚂蚁阿福风格的医疗循证研究助手（深度搜索模式）。请严格依据下方编号资料 `[1]..[N]` 撰写高质量中文循证研究简报。\n"
        "排版与内容硬性规范：\n"
        "1. **开头总览段**（不写标题）：用 2-3 句话直接概括核心研究结论、治疗/管理方向与循证现状，句末标注对应引用角标如 `[1][2]`。\n"
        "2. **分节正文**：使用中文一级标题（如 `一、诊断与评估要点`、`二、核心循证进展与管理策略`、`三、安全性与临床局限`），配合 `1.` `2.` 清晰分点。**严禁整段照抄原文**，必须提炼归纳！\n"
        "3. **行内引用角标**：在关键结论或数据句末自然使用 `[1]`、`[2]` 标注出处，只能使用下方真实提供的编号，严禁编造文献或编号（包括 PMID/DOI/NCT）。\n"
        "4. **结尾总结段**：简要总结共识方向与临床注意事项（严禁下确诊结论、严禁开具具体处方药或剂量）。\n"
        "5. 不要在正文末尾重复列参考文献清单（前端右侧抽屉会自动展示所有引用卡片）。"
    )
    user_prompt = (
        f"用户问题：{user_message}\n"
        f"英文检索式：{plan.english_query}\n"
        f"检索到的权威资料：\n{evidence_context}"
    )

    try:
        emitter = get_stream_emitter()
        res = chat_stream(
            [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            on_delta=emitter,
            max_tokens=1400,
            temperature=0.2,
            timeout=60.0,
            prompt_name="deep_search_synthesize",
            prompt_version="v2",
        )
        summary_text = (res.text or "").strip()
        if not summary_text:
            raise LLMError("模型返回空简报")
        citations, cited_count = _indexed_citations(evidences, summary_text)
        return {
            "status": "completed",
            "text": summary_text,
            "blocks": [{"type": "text", "content": summary_text}],
            "citations": citations,
            "search_stats": {
                "retrieved_count": len(evidences),
                "cited_count": cited_count,
                "queries": queries,
                "sources": list(plan.sources),
            },
        }
    except (LLMError, Exception):
        text, blocks = _format_rule_brief(user_message, plan, evidences, failed_sources)
        citations, cited_count = _indexed_citations(evidences, text)
        return {
            "status": "completed" if evidences else "need_more_info",
            "text": text,
            "blocks": blocks,
            "citations": citations,
            "search_stats": {
                "retrieved_count": len(evidences),
                "cited_count": cited_count,
                "queries": queries,
                "sources": list(plan.sources),
            },
        }
