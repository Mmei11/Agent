"""R2 LLM 驱动的 health_qa 回答与潜在风险可选追问生成。"""

from __future__ import annotations

import json
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from backend.app.llm.client import LLMResult, chat_structured
from backend.app.observability import span
from backend.app.prompts import load_prompt

PROMPT_NAME = "health_qa.respond"
PROMPT_VERSION = "v1"


class AdviceItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    condition: str = Field(description="适用条件，例如：如果出现上述危险信号 / 如果整体平稳")
    content: str = Field(description="具体可执行的建议内容，不含药物剂量或处方")


class OptionalRiskQuestion(BaseModel):
    model_config = ConfigDict(extra="forbid")

    slot: str = Field(min_length=1, description="风险排查槽位，如 red_flags / 年龄 / 精神状态")
    text: str = Field(min_length=1, description="简洁明确的排查问题")
    why: str = Field(min_length=1, description="为什么需要确认这个问题（如何影响就医决定）")
    impact: Literal["disposition", "department"] = "disposition"
    options: list[str] = Field(
        default_factory=lambda: ["有", "没有", "说不清"],
        description="2-4 个简短可点选答案",
    )


class HealthQAAnswerPlan(BaseModel):
    model_config = ConfigDict(extra="forbid")

    assessment: str = Field(min_length=1, description="针对本轮问题的初步判定")
    possible_causes: list[str] = Field(
        default_factory=list,
        description="2-3 条常见可能原因或诱因（科普向，不下确诊）",
    )
    advice: list[AdviceItem] = Field(min_length=1, description="分条件的建议方案")
    warning: str = Field(default="", description="已合并至 advice，留空即可")
    need_question: bool = Field(
        default=False,
        description="仅当存在潜在严重风险且尚未排查时为 true，其余情况为 false",
    )
    question: OptionalRiskQuestion | None = Field(
        default=None,
        description="need_question=true 时给出的最多 1 个风险排查问题",
    )
    follow_up_prompts: list[str] = Field(
        default_factory=list,
        description="2 个基于多轮完整上下文的用户视角后续提问胶囊",
    )
    disposition: Literal["routine", "self_care", "urgent", "unknown"] = "routine"


def generate_answer_plan_with_meta(
    context: dict[str, Any],
) -> tuple[HealthQAAnswerPlan, LLMResult]:
    """调用模型根据当前轮次问题生成结构化回答计划。"""
    system_prompt = load_prompt(PROMPT_NAME, PROMPT_VERSION)
    with span("health_qa.respond_llm", kind="internal") as record:
        plan, usage = chat_structured(
            [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": json.dumps(context, ensure_ascii=False)},
            ],
            HealthQAAnswerPlan,
            max_tokens=700,
            temperature=0.2,
            prompt_name=PROMPT_NAME,
            prompt_version=PROMPT_VERSION,
        )
        record.attributes["health_qa.need_question"] = plan.need_question
        record.attributes["health_qa.disposition"] = plan.disposition
    return plan, usage
