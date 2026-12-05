"""Phase D：技能 manifest 的 Pydantic 契约。

manifest 只描述“这类病人怎么问”，不包含代码。加载失败时注册表会跳过该技能，
并回退到 default。
"""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


class ProtocolRule(BaseModel):
    """一条可执行的临床规则：条件全部满足时给出红旗/处置。

    这是 Protocol 层最小的规则 DSL。条件为空表示“任何情况都匹配”，
    所以每条规则至少要有一个条件字段。
    """

    model_config = ConfigDict(extra="forbid")

    id: str = Field(min_length=1)
    # R1xx = 急诊级；U1xx = 今天内尽快就医。
    flag: str = Field(default="U100", pattern=r"^[RU]\d{3}$")
    disposition: Literal["emergency", "urgent"] = "urgent"
    message: str = ""

    age_min_months: int | None = Field(default=None, ge=0)
    age_max_months: int | None = Field(default=None, ge=0)
    temperature_min_c: float | None = None
    temperature_max_c: float | None = None
    duration_min_days: int | None = Field(default=None, ge=0)
    fever: bool = False
    symptom_any: list[str] = Field(default_factory=list)


class RiskQuestionSpec(BaseModel):
    """协议声明的潜在风险排查问题（最多 1 个）。"""

    model_config = ConfigDict(extra="forbid")

    slot: str = "red_flags"
    text: str = Field(min_length=1)
    why: str = ""
    options: list[str] = Field(default_factory=lambda: ["有", "没有", "说不清"])


class CareGuidanceSpec(BaseModel):
    """协议声明的评估焦点、常见诱因与非药物护理建议。"""

    model_config = ConfigDict(extra="forbid")

    assessment_focus: str = ""
    possible_causes: list[str] = Field(default_factory=list)
    urgent_advice: str = ""
    home_care: str = ""
    avoid: str = ""
    visit_prep: str = ""
    follow_up_prompts: list[str] = Field(default_factory=list)


class SkillManifest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(pattern=r"^[a-z][a-z0-9_]*$")
    title: str
    description: str
    # 数字越小越优先；多个技能同时命中时用它决胜。
    priority: int = 100
    when_to_use: list[str] = Field(default_factory=list)
    required_fields: list[str] = Field(min_length=1)
    optional_fields: list[str] = Field(default_factory=list)
    followup_priority: list[str] = Field(min_length=1)
    question_templates: dict[str, str]
    reply_options: dict[str, list[str]] = Field(default_factory=dict)
    tools: list[str] = Field(default_factory=list)
    output_template: str = ""
    version: str = "v1"

    # --- P1：Clinical Protocol 层 ---
    # 每个协议自己的追问上限；None 时沿用全局 MAX_FOLLOWUPS。
    max_questions: int | None = Field(default=None, ge=1, le=10)
    # 规则优先的科室方向；有值时 department_route 先返回它，再考虑检索。
    preferred_department: str = ""
    # 可执行的临床规则；只能提高严重度，不能降低。
    red_flag_rules: list[ProtocolRule] = Field(default_factory=list)
    disposition_rules: list[ProtocolRule] = Field(default_factory=list)
    evidence_sources: list[str] = Field(default_factory=list)
    review_status: str = "source_mapped"

    # --- R2+：声明式 answer-first 配置（零代码扩展新协议） ---
    must_ask: list[str] = Field(default_factory=list)
    risk_question: RiskQuestionSpec | None = None
    care_guidance: CareGuidanceSpec | None = None

    @model_validator(mode="after")
    def _check_field_coverage(self):
        required = set(self.required_fields)
        missing_priority = required - set(self.followup_priority)
        if missing_priority:
            raise ValueError(
                f"required_fields 未出现在 followup_priority：{sorted(missing_priority)}"
            )

        missing_templates = required - set(self.question_templates)
        if missing_templates:
            raise ValueError(
                f"required_fields 缺少追问模板：{sorted(missing_templates)}"
            )

        if not self.description.strip():
            raise ValueError("description 不能为空；路由摘要需要它")
        for rule in self.red_flag_rules + self.disposition_rules:
            if not any(
                [
                    rule.age_min_months is not None,
                    rule.age_max_months is not None,
                    rule.temperature_min_c is not None,
                    rule.temperature_max_c is not None,
                    rule.duration_min_days is not None,
                    rule.fever,
                    rule.symptom_any,
                ]
            ):
                raise ValueError(f"规则 {rule.id} 没有任何条件，会误命中所有病例")
        return self
