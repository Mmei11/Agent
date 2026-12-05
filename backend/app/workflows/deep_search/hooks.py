"""deep_search 工作流安全与引用溯源 hooks。"""

from __future__ import annotations

import json
import re

from backend.app.core.contracts import RespondMessage
from backend.app.core.hooks import Hook, HookEvent, HookResult
from backend.app.safety.rule_engine import final_check

_PMID_RE = re.compile(r"\bPMID\s*[:：]?\s*(\d{6,9})\b", re.IGNORECASE)
_DOI_RE = re.compile(r"\b(10\.\d{4,9}/[^\s，。；、)）\"'\\]+)")
_NCT_RE = re.compile(r"\b(NCT\d{8})\b", re.IGNORECASE)


def _extract_ids(text: str) -> set[str]:
    found: set[str] = set()
    found.update(f"PMID:{m}" for m in _PMID_RE.findall(text or ""))
    found.update(f"DOI:{m.lower()}" for m in _DOI_RE.findall(text or ""))
    found.update(f"NCT:{m.upper()}" for m in _NCT_RE.findall(text or ""))
    return found


def _citation_grounding_handler(event: HookEvent) -> HookResult:
    """强制检查：回答中出现的 PMID / DOI / NCT 必须全部在工具结果中真实存在。"""
    message = event.payload
    if not isinstance(message, RespondMessage):
        return HookResult(action="pass")

    answer_ids = _extract_ids(message.text)
    if not answer_ids:
        return HookResult(action="pass")

    state = event.context.state
    raw_tools = (
        getattr(event.context, "tool_results", None)
        or getattr(state, "tool_results", None)
        or {}
    )
    tool_blob = (
        json.dumps(raw_tools, ensure_ascii=False, default=str)
        .replace("\\n", "\n")
        .replace("\\t", " ")
        .replace("\\r", " ")
    )
    tool_ids = _extract_ids(tool_blob)
    missing = sorted(answer_ids - tool_ids)
    if not missing:
        return HookResult(action="pass", trace={"citation_grounded": True})

    fallback = (
        "深度搜索生成结果包含未在检索工具结果中核实到的文献标识"
        f"（{', '.join(missing)}），已拦截以防信息失真。请重试或直接核对原始数据库。"
    )
    replaced = message.model_copy(
        update={
            "status": "error",
            "text": fallback,
            "blocks": [{"type": "warning", "content": fallback}],
        }
    )
    return HookResult(
        action="block",
        payload=replaced,
        reason=f"存在未溯源标识符：{', '.join(missing)}",
        rule="DS001",
        trace={"citation_grounded": False, "missing_citations": missing},
    )


def _boundary_check_handler(event: HookEvent) -> HookResult:
    """保留禁止确诊、处方、剂量、停药硬边界。"""
    message = event.payload
    if not isinstance(message, RespondMessage):
        return HookResult(action="pass")

    verdict = final_check(message.text, allow_risk_words=True)
    if verdict["level"] == "safe":
        return HookResult(action="pass", trace={"boundary_level": "safe"})

    fallback = "深度搜索仅提供循证文献与指南摘要，不提供确诊、处方或用药剂量建议，请咨询专业医师。"
    replaced = message.model_copy(
        update={
            "status": "error",
            "text": fallback,
            "blocks": [{"type": "warning", "content": fallback}],
        }
    )
    return HookResult(
        action="block",
        payload=replaced,
        reason=verdict["reason"],
        rule=str(verdict.get("rule") or "F002"),
        trace={"boundary_level": verdict["level"]},
    )


def deep_search_post_output_hooks() -> list[Hook]:
    return [
        Hook(
            name="deep_search_citation_grounding",
            stage="post_output",
            handler=_citation_grounding_handler,
            priority=10,
            failure_policy="fail_close",
        ),
        Hook(
            name="deep_search_boundary_check",
            stage="post_output",
            handler=_boundary_check_handler,
            priority=20,
            failure_policy="fail_close",
        ),
    ]
