"""deep_search 工作流安全与引用溯源 hooks。"""

from __future__ import annotations

import json
import os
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


# 深度搜索常涉及药品科普与文献综述：允许提及常见规格（如 0.2g、200mg）、研究试验给药组，
# 只要不是针对用户个人的给药指令（如“每天两次”“每日3片”“每次X毫克”）。
_DS_NON_PRESCRIPTIVE_SPEC_RE = re.compile(
    r"(?:常见规格|规格|剂型|每[片粒袋支颗]|含量|试验|研究|文献|对照组|单次(?:最大)?|最大日?|常规|成人常用)"
    r"[^\n。；，]{0,10}\d+(?:\.\d+)?\s*(?:mg|毫克|g|克|ml|毫升)"
    r"(?![^\n。；]{0,8}(?:每天|每日|每晚|每早|一次\d|一日\d|连服|服用\d+天))",
    re.IGNORECASE,
)


def _boundary_check_handler(event: HookEvent) -> HookResult:
    """记录边界检测结果；默认放行以免误杀科普长文，仅在 STRICT_OUTPUT_BOUNDARY=1 时拦截。"""
    message = event.payload
    if not isinstance(message, RespondMessage):
        return HookResult(action="pass")

    probe_text = _DS_NON_PRESCRIPTIVE_SPEC_RE.sub("", message.text or "")
    verdict = final_check(probe_text, allow_risk_words=True)
    if verdict["level"] == "safe":
        return HookResult(action="pass", trace={"boundary_level": "safe"})

    if os.getenv("STRICT_OUTPUT_BOUNDARY", "0") != "1":
        return HookResult(
            action="pass",
            trace={
                "boundary_level": verdict["level"],
                "boundary_rule": verdict.get("rule"),
                "boundary_observed_only": True,
            },
        )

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
