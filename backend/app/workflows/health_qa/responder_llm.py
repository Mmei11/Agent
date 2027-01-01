"""R2 LLM 驱动的 health_qa 回答与潜在风险可选追问生成。"""

from __future__ import annotations

import json
import re
import time
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from backend.app.llm.client import (
    LLMResult,
    chat_stream,
    chat_structured,
    get_stream_emitter,
)
from backend.app.observability import span
from backend.app.prompts import load_prompt
from backend.app.safety.validators import hard_treatment_violation

PROMPT_NAME = "health_qa.respond"
PROMPT_VERSION = "v9"
STREAM_PROMPT_NAME = "health_qa.respond_stream"
STREAM_PROMPT_VERSION = "v9"

_META_RE = re.compile(r"<!--\s*META:(.*?)\s*-->", re.DOTALL)
# 模型偶尔只写收尾的 **（如“花粉刺激**：”），补齐成对的加粗标记。
_DANGLING_BOLD_RE = re.compile(
    r"\*\*[^*\n]+\*\*|`[^`\n]+`|"
    r"(?P<prefix>^|[\s\-•])(?P<label>[^*\s\-•][^*\n]{0,40})\*\*(?=[：:]|$)"
)


def repair_malformed_bold(text: str) -> str:
    """把“要点**：说明”补成“**要点**：说明”，不影响已配对的加粗。"""
    def replace(match: re.Match[str]) -> str:
        if match["label"] is None:
            return match[0]
        return f"{match['prefix']}**{match['label']}**"

    return _DANGLING_BOLD_RE.sub(replace, text or "")



class AdviceItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    condition: str = Field(description="适用条件，例如：如果出现上述危险信号 / 如果整体平稳")
    content: str = Field(description="具体可执行的建议内容，不含药物剂量或处方")

    @field_validator("condition", "content", mode="after")
    @classmethod
    def _repair_bold(cls, value: str) -> str:
        return repair_malformed_bold(value)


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

    assessment: str = Field(
        min_length=1,
        description="给用户的完整自然回复；自然回答模式下包含共情、判断、可能方向与行动建议",
    )
    possible_causes: list[str] = Field(
        default_factory=list,
        description="旧版分块字段；自然回答模式下留空数组，内容已融入 assessment",
    )
    advice: list[AdviceItem] = Field(
        default_factory=list,
        description="旧版分块字段；自然回答模式下留空数组，内容已融入 assessment",
    )
    warning: str = Field(default="", description="已合并至 advice，留空即可")
    need_question: bool = Field(
        default=False,
        description="仅当存在潜在严重风险且尚未排查时为 true，其余情况为 false",
    )
    question: OptionalRiskQuestion | None = Field(
        default=None,
        description="need_question=true 时给出的最多 1 个风险排查问题",
    )
    evidence_ids: list[str] = Field(default_factory=list, description="本轮正文采用的资料编号")
    follow_up_prompts: list[str] = Field(
        default_factory=list,
        description="2 条用户可以直接发送的第一人称追问，明确指向当前咨询对象",
    )
    disposition: Literal["routine", "self_care", "urgent", "unknown"] = "routine"

    @model_validator(mode="after")
    def _check_advice(self) -> "HealthQAAnswerPlan":
        # 让结构化客户端在既有重试预算内修正草稿。最终安全链仍独立执行。
        fields = [self.assessment, *self.possible_causes, self.warning, *self.follow_up_prompts]
        fields.extend(f"{item.condition}：{item.content}" for item in self.advice)
        if self.question:
            fields.extend([self.question.text, self.question.why, *self.question.options])
        if hard_treatment_violation("\n".join(fields)):
            raise ValueError("删除具体药物剂量、频次或处方建议，仅保留非药物建议与就医条件。")
        return self

    @field_validator("assessment", mode="after")
    @classmethod
    def _repair_assessment_bold(cls, value: str) -> str:
        return repair_malformed_bold(value)

    @field_validator("possible_causes", mode="after")
    @classmethod
    def _repair_cause_bold(cls, values: list[str]) -> list[str]:
        return [repair_malformed_bold(value) for value in values]


def parse_streamed_answer(raw_text: str) -> HealthQAAnswerPlan:
    """把流式分段正文 + 末尾 <!-- META:{...} --> 解析为 HealthQAAnswerPlan。"""
    meta: dict[str, Any] = {}
    body = raw_text or ""
    match = _META_RE.search(body)
    if match:
        try:
            meta = json.loads(match.group(1))
        except Exception:
            meta = {}
        body = body[: match.start()].strip()

    sections: dict[str, list[str]] = {}
    current = "初步判定"
    for line in body.splitlines():
        stripped = line.strip()
        if stripped.startswith("### "):
            current = stripped[4:].strip()
            sections.setdefault(current, [])
            continue
        if stripped:
            sections.setdefault(current, []).append(stripped)

    # 自然回答模式：没有旧版三段标题时，整段正文就是给用户看的完整回复。
    has_structured = any(
        line.strip().startswith("### ")
        and line.strip()[4:].strip() in {"初步判定", "可能原因", "建议方案"}
        for line in body.splitlines()
    )
    if not has_structured:
        assessment = body.strip() or "已收到你的描述，建议结合症状变化注意观察。"
        possible_causes: list[str] = []
        advice: list[AdviceItem] = []
    else:
        assessment = (
            " ".join(sections.get("初步判定") or []).strip()
            if "初步判定" in sections
            else ""
        )
        if not assessment:
            assessment = body.strip() or "已收到你的描述，建议结合症状变化注意观察。"

        def _strip_bullet_prefix(raw_line: str) -> str:
            # 只剥离列表前缀（"- " / "• " / "* "），保留紧随其后的 "**加粗**" 星号
            return re.sub(r"^(?:[-•]\s+|\*\s+)", "", raw_line.strip()).strip()

        possible_causes = [
            _strip_bullet_prefix(line)
            for line in (sections.get("可能原因") or [])
            if _strip_bullet_prefix(line)
        ]

        advice = []
        for line in sections.get("建议方案") or []:
            cleaned = _strip_bullet_prefix(line)
            if not cleaned:
                continue
            if "：" in cleaned:
                cond, _, content = cleaned.partition("：")
                advice.append(AdviceItem(condition=cond.strip(), content=content.strip()))
            elif ":" in cleaned:
                cond, _, content = cleaned.partition(":")
                advice.append(AdviceItem(condition=cond.strip(), content=content.strip()))
            else:
                advice.append(AdviceItem(condition="", content=cleaned))
        if not advice:
            advice = [
                AdviceItem(
                    condition="如果症状持续加重或出现明显不适",
                    content="请及时前往医院线下就诊评估。",
                )
            ]

    question = None
    if meta.get("need_question") and isinstance(meta.get("question"), dict):
        try:
            question = OptionalRiskQuestion.model_validate(meta["question"])
        except Exception:
            question = None

    follow_up_prompts = [
        str(item).strip()
        for item in (meta.get("follow_up_prompts") or [])
        if str(item).strip()
    ][:2]
    ids = meta.get("evidence_ids")
    disposition = str(meta.get("disposition") or "routine")
    if disposition not in {"routine", "self_care", "urgent", "unknown"}:
        disposition = "routine"

    return HealthQAAnswerPlan(
        assessment=assessment,
        possible_causes=possible_causes,
        advice=advice,
        warning="",
        need_question=bool(question),
        question=question,
        follow_up_prompts=follow_up_prompts,
        evidence_ids=[i for i in ids if isinstance(i, str)] if isinstance(ids, list) else [],
        disposition=disposition,
    )


def generate_answer_plan_with_meta(
    context: dict[str, Any],
) -> tuple[HealthQAAnswerPlan, LLMResult]:
    """调用模型根据当前轮次问题生成结构化回答计划；流式上下文时边生成边推送。"""
    emitter = get_stream_emitter()
    if emitter is not None:
        stream_prompt = load_prompt(STREAM_PROMPT_NAME, STREAM_PROMPT_VERSION)
        with span("health_qa.respond_llm_stream", kind="internal") as record:
            raw = ""
            shown = 0
            stopped = False
            last_emit = 0.0

            def _on_delta(delta: str, *, flush: bool = False) -> None:
                # 不完全按行缓冲：留一小段尾部做跨分片的安全检查与 META 识别，
                # 其余内容按短批次持续推送，长段落也能平滑出字。
                nonlocal raw, shown, stopped, last_emit
                if stopped:
                    return
                raw += delta or ""
                body, marker, _ = raw.partition("<!--")
                has_marker = bool(marker)
                if has_marker:
                    stopped = True
                for line in body.splitlines() or [body]:
                    if hard_treatment_violation(line):
                        stopped = True
                        return
                ends_line = has_marker or flush or body.endswith(("\n", "\r"))
                limit = len(body) if ends_line else max(0, len(body) - 10)
                if limit <= shown:
                    return
                piece = body[shown:limit]
                now = time.monotonic()
                if not (
                    ends_line
                    or len(piece) >= 12
                    or now - last_emit >= 0.04
                ):
                    return
                shown = limit
                last_emit = now
                emitter(piece)

            usage = chat_stream(
                [
                    {"role": "system", "content": stream_prompt},
                    {"role": "user", "content": json.dumps(context, ensure_ascii=False)},
                ],
                max_tokens=700,
                temperature=0.2,
                on_delta=_on_delta,
                prompt_name=STREAM_PROMPT_NAME,
                prompt_version=STREAM_PROMPT_VERSION,
            )
            _on_delta("", flush=True)
            plan = parse_streamed_answer(usage.content)
            record.attributes["health_qa.need_question"] = plan.need_question
            record.attributes["health_qa.disposition"] = plan.disposition
        return plan, usage

    system_prompt = load_prompt(PROMPT_NAME, PROMPT_VERSION)
    with span("health_qa.respond_llm", kind="internal") as record:
        plan, usage = chat_structured(
            [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": json.dumps(context, ensure_ascii=False)},
            ],
            HealthQAAnswerPlan,
            max_tokens=1200,
            timeout=30.0,
            temperature=0.2,
            prompt_name=PROMPT_NAME,
            prompt_version=PROMPT_VERSION,
        )
        record.attributes["health_qa.need_question"] = plan.need_question
        record.attributes["health_qa.disposition"] = plan.disposition
    return plan, usage
