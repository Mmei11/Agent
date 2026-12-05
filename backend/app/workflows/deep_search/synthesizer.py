"""deep_search 证据综合器：将多源检索证据整理为结构化中文循证简报。"""

from __future__ import annotations

import os

from backend.app.llm.client import LLMError, chat_stream, get_stream_emitter
from backend.app.workflows.deep_search.executor import EvidenceItem
from backend.app.workflows.deep_search.planner import SearchPlan


def _format_rule_brief(
    user_message: str,
    plan: SearchPlan,
    evidences: list[EvidenceItem],
    failed_sources: dict[str, str],
) -> tuple[str, list[dict]]:
    """无模型或模型失败时的确定性简报拼装。"""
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

    lines = [f"围绕「{user_message}」（检索式：`{plan.english_query}`），为您整理多源证据如下："]
    evidence_items: list[str] = []
    for idx, item in enumerate(evidences[:8], start=1):
        id_str = f"（{'；'.join(item.identifiers)}）" if item.identifiers else ""
        snippet = item.snippet.replace("\n", " ").strip()
        row = f"[{item.source}] {item.title}{id_str}：{snippet}"
        lines.append(f"{idx}. {row}")
        evidence_items.append(row)

    note = "以上结果来自权威医学文献/指南题录整理，仅供循证参考，不替代专业医师诊疗。"
    lines.append(note)
    blocks = [
        {
            "type": "assessment",
            "title": "多源检索概览",
            "content": f"共检索到 {len(evidences)} 条相关性较高的证据（检索式：{plan.english_query}）。",
        },
        {
            "type": "list",
            "title": "检索证据明细",
            "items": evidence_items,
        },
        {
            "type": "warning",
            "title": "循证使用边界",
            "content": note,
        },
    ]
    return "\n\n".join(lines), blocks


def synthesize_brief(
    user_message: str,
    plan: SearchPlan,
    search_output: dict,
) -> dict:
    """将检索证据综合为最终简报；USE_MODEL=1 时支持 SSE 流式输出。"""
    evidences: list[EvidenceItem] = list(search_output.get("evidences") or [])
    failed_sources: dict[str, str] = dict(search_output.get("failed_sources") or {})

    if not evidences or os.getenv("USE_MODEL", "0") != "1":
        text, blocks = _format_rule_brief(user_message, plan, evidences, failed_sources)
        return {
            "status": "completed" if evidences else "need_more_info",
            "text": text,
            "blocks": blocks,
            "citations": [item.to_dict() for item in evidences],
        }

    evidence_context = "\n".join(
        f"- [{item.source}] {item.title} | 标识: {', '.join(item.identifiers) or '无'} | 摘要: {item.snippet}"
        for item in evidences[:8]
    )
    system_prompt = (
        "你是医疗循证研究助手（Deep Search 模式）。请严格依据提供的多源检索证据撰写专业、克制的中文研究简报。\n"
        "硬性要求：\n"
        "1. 只总结给定证据里真实存在的内容，原样保留对应 PMID / DOI / NCT 编号与来源名称，严禁编造任何文献或编号。\n"
        "2. 用清晰分点结构输出：**核心发现**、**分源证据要点**（逐条注明来源与编号）、**研究局限与就医边界**。\n"
        "3. 严禁下确诊结论、严禁开具处方或具体用药剂量。"
    )
    user_prompt = (
        f"用户问题：{user_message}\n"
        f"英文检索式：{plan.english_query}\n"
        f"多源证据：\n{evidence_context}"
    )

    try:
        emitter = get_stream_emitter()
        res = chat_stream(
            [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            on_delta=emitter,
            max_tokens=800,
            temperature=0.2,
            prompt_name="deep_search_synthesize",
            prompt_version="v1",
        )
        summary_text = (res.text or "").strip()
        if not summary_text:
            raise LLMError("模型返回空简报")
        blocks = [
            {"type": "assessment", "title": "深度循证简报", "content": summary_text},
            {
                "type": "list",
                "title": "可溯源证据索引",
                "items": [
                    f"[{item.source}] {item.title}"
                    + (f"（{'；'.join(item.identifiers)}）" if item.identifiers else "")
                    for item in evidences[:8]
                ],
            },
        ]
        return {
            "status": "completed",
            "text": summary_text,
            "blocks": blocks,
            "citations": [item.to_dict() for item in evidences],
        }
    except (LLMError, Exception):
        text, blocks = _format_rule_brief(user_message, plan, evidences, failed_sources)
        return {
            "status": "completed" if evidences else "need_more_info",
            "text": text,
            "blocks": blocks,
            "citations": [item.to_dict() for item in evidences],
        }
