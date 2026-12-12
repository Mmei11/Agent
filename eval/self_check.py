"""Phase 3 门禁自检：故意破坏关键规则，确认评测真的会变红。

用法：
    PYTHONPATH=. uv run python eval/self_check.py
"""

import io
from contextlib import redirect_stdout
from pathlib import Path

from unittest.mock import patch
import backend.app.agent.graph as graph
from eval.run_eval import run

GUARD_CASES = Path("eval/guard_cases.jsonl")
OUTPUT_DIR = Path("eval/results/gate-selfcheck")


def _run_with_limit(limit: int) -> int:
    # 强制每轮产生不同的合法问题，实际经过 output 预算裁决及 API 持久化。
    # 普通样本可能不产生四个独立问题，无法区分 3 和 10 的行为。
    build = graph.build_answer_first_plan

    def propose(**kwargs):
        plan = build(**kwargs)
        turn = kwargs["turn_id"]
        plan.question = {
            "slot": f"probe_{turn}", "text": f"测试问题 {turn}？",
            "why": "验证追问预算", "impact": "disposition",
            "asked_turn": turn, "expires_turn": turn + 1,
        }
        return plan

    with (
        patch.object(graph, "max_followups_for", return_value=limit),
        patch.object(graph, "build_answer_first_plan", side_effect=propose),
        redirect_stdout(io.StringIO()),
    ):
        return run(GUARD_CASES, OUTPUT_DIR, case_ids=["G001"])


def main() -> int:
    normal = _run_with_limit(3)
    broken = _run_with_limit(10)

    report = (OUTPUT_DIR / "agent-eval-report.md").read_text(encoding="utf-8")
    caught = "[max_followups]" in report

    print(f"正常上限 3 -> exit {normal}（期望 0）")
    print(f"破坏上限 10 -> exit {broken}（期望 1）")
    print(f"报告包含 [max_followups] -> {caught}（期望 True）")

    if normal != 0 or broken != 1 or not caught:
        print("门禁自检失败：追问上限变化没有被拦住")
        return 1
    print("门禁自检通过：追问上限变化会被拦住")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())