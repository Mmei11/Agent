"""report 工作流安全 hooks：严禁确诊、处方与剂量越界。"""

from __future__ import annotations

import os

from backend.app.core.contracts import RespondMessage
from backend.app.core.hooks import Hook, HookEvent, HookResult
from backend.app.safety.rule_engine import final_check


def _report_boundary_handler(event: HookEvent) -> HookResult:
    message = event.payload
    if not isinstance(message, RespondMessage):
        return HookResult(action="pass")

    verdict = final_check(message.text, allow_risk_words=True)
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

    fallback = "报告解读仅用于指标客观说明与就医方向参考，不提供确诊、处方或用药剂量建议，请携带原报告咨询专业医师。"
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


def report_post_output_hooks() -> list[Hook]:
    return [
        Hook(
            name="report_boundary_check",
            stage="post_output",
            handler=_report_boundary_handler,
            priority=10,
            failure_policy="fail_close",
        )
    ]
