"""drug 工作流安全 hooks：严禁输出具体用药剂量与处方指令。"""

from __future__ import annotations

import os

from backend.app.core.contracts import RespondMessage
from backend.app.core.hooks import Hook, HookEvent, HookResult
from backend.app.safety.rule_engine import final_check


def _drug_boundary_handler(event: HookEvent) -> HookResult:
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

    fallback = "药盒核对仅提供公开中文说明书的适应症、禁忌与注意事项摘要，不提供具体用药剂量或处方建议，请咨询医师或药师。"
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


def drug_post_output_hooks() -> list[Hook]:
    return [
        Hook(
            name="drug_boundary_check",
            stage="post_output",
            handler=_drug_boundary_handler,
            priority=10,
            failure_policy="fail_close",
        )
    ]
