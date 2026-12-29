"""P1：结构化临床病例。

collected_facts 是“用户说过的原文片段”，适合追溯，不适合计算。
这里把它归一化成可推理的字段：年龄（月）、体温（℃）、病程（天）、
阳性/阴性伴随表现。解析失败就留空，不猜。
"""

from __future__ import annotations

import re
from typing import Any

from pydantic import BaseModel, Field

CN_DIGITS = {
    "零": 0,
    "〇": 0,
    "一": 1,
    "二": 2,
    "两": 2,
    "三": 3,
    "四": 4,
    "五": 5,
    "六": 6,
    "七": 7,
    "八": 8,
    "九": 9,
}
CN_UNITS = {"十": 10, "百": 100}

NEGATIVE_PREFIXES = ("暂无", "没有", "没", "无", "否认", "未见", "未出现", "不伴")
ABSENCE_PATTERN = re.compile(
    r"(?:暂无|没有|无|没)(?:任何|明显|其他|其它|别的|别的什么)*(?:不舒服|症状|不适)"
)


class ClinicalCase(BaseModel):
    """一次问诊的结构化病例；所有字段都可为空，空表示“还不知道”。"""

    chief_complaint: str = ""
    age_months: int | None = None
    temperature_c: float | None = None
    duration_days: int | None = None
    location: str = ""
    severity: str = ""
    pattern: str = ""
    aggravating: str = ""
    associated: list[str] = Field(default_factory=list)
    negatives: list[str] = Field(default_factory=list)
    background: list[str] = Field(default_factory=list)
    measurements: list[str] = Field(default_factory=list)
    raw_facts: dict = Field(default_factory=dict)
    evidence: dict = Field(default_factory=dict)

    @property
    def is_child(self) -> bool:
        return self.age_months is not None and self.age_months < 18 * 12

    @property
    def has_fever(self) -> bool:
        if self.temperature_c is not None and self.temperature_c >= 37.5:
            return True
        return "发热" in self.chief_complaint or "发烧" in self.chief_complaint


def _cn_to_int(text: str) -> int | None:
    """解析 0–99 的中文数字；“十八”“二十”“三十八”都覆盖。"""
    text = (text or "").strip()
    if not text:
        return None
    if text.isdigit():
        return int(text)
    if "十" in text:
        left, _, right = text.partition("十")
        tens = CN_DIGITS.get(left, 1) if left else 1
        ones = CN_DIGITS.get(right, 0) if right else 0
        return tens * 10 + ones
    value = 0
    for char in text:
        if char in CN_DIGITS:
            value = value * 10 + CN_DIGITS[char]
        else:
            return None
    return value


def _first_value(values: list | None) -> str:
    if not values:
        return ""
    return str(values[0]).strip()


def _all_values(values: list | None) -> list[str]:
    return [str(item).strip() for item in (values or []) if str(item).strip()]


def _parse_age_months(values: list | None) -> int | None:
    for raw in _all_values(values):
        match = re.search(r"(\d+)\s*(?:岁|周岁)", raw)
        if match:
            months = int(match.group(1)) * 12
            if "半" in raw:
                months += 6
            return months
        match = re.search(r"(\d+)\s*个?月", raw)
        if match:
            return int(match.group(1))
        match = re.search(r"([一二两三四五六七八九十]+)\s*(?:岁|周岁)", raw)
        if match:
            years = _cn_to_int(match.group(1))
            if years is not None:
                months = years * 12
                if "半" in raw:
                    months += 6
                return months
        match = re.search(r"([一二两三四五六七八九十]+)\s*个?月", raw)
        if match:
            return _cn_to_int(match.group(1))
    return None


def _parse_temperature(values: list | None) -> float | None:
    for raw in _all_values(values):
        match = re.search(r"(\d{2}(?:\.\d+)?)\s*(?:度|℃|c\b)", raw, re.IGNORECASE)
        if match:
            return float(match.group(1))
        match = re.search(
            r"([一二两三四五六七八九]?十[一二三四五六七八九]?|[一二两三四五六七八九])\s*度\s*([一二三四五六七八九])?",
            raw,
        )
        if match:
            whole = _cn_to_int(match.group(1))
            if whole is None:
                continue
            fraction = CN_DIGITS.get(match.group(2) or "", 0)
            return float(whole) + fraction / 10
    return None


def _parse_duration_days(values: list | None) -> int | None:
    for raw in _all_values(values):
        if "半" in raw and "月" in raw:
            return 15
        match = re.search(r"(\d+)\s*(?:天|日)", raw)
        if match:
            return int(match.group(1))
        match = re.search(r"(\d+)\s*(?:周|星期)", raw)
        if match:
            return int(match.group(1)) * 7
        match = re.search(r"(\d+)\s*个?月", raw)
        if match:
            return int(match.group(1)) * 30
        match = re.search(r"([一二两三四五六七八九十]+)\s*(?:天|日)", raw)
        if match:
            return _cn_to_int(match.group(1))
        match = re.search(r"([一二两三四五六七八九十]+)\s*(?:周|星期)", raw)
        if match:
            value = _cn_to_int(match.group(1))
            return value * 7 if value is not None else None
    return None


def _split_associated(values: list | None) -> tuple[list[str], list[str]]:
    positives: list[str] = []
    negatives: list[str] = []
    for value in _all_values(values):
        if ABSENCE_PATTERN.search(value) or value.startswith(NEGATIVE_PREFIXES):
            negatives.append(value)
        else:
            positives.append(value)
    return positives, negatives


def reconcile_associated(values: list | None) -> list[str]:
    """有阳性伴随表现时，只丢掉“没有其他不适”这种笼统否认。

    “没有发热”是具体的阴性发现，不能和“咳嗽”一起被丢掉；
    它要留给 Triage 判断（例如发热+颈项强直的红旗）。
    """
    positives, negatives = _split_associated(values)
    specific = [item for item in negatives if not ABSENCE_PATTERN.search(item)]
    if positives:
        return [*positives, *specific]
    return negatives


def format_age(months: int) -> str:
    if months < 12:
        return f"{months} 个月"
    years, remainder = divmod(months, 12)
    return f"{years} 岁" if remainder == 0 else f"{years} 岁 {remainder} 个月"


def format_duration(days: int) -> str:
    if days < 7:
        return f"{days} 天"
    if days % 7 == 0 and days < 30:
        return f"{days // 7} 周"
    if days >= 30 and days % 30 == 0:
        return f"{days // 30} 个月"
    return f"{days} 天"


def normalized_facts(facts: dict | None, case: ClinicalCase) -> dict:
    """用归一化后的病例值覆盖原始关键词片段，证据仍留在 fact_evidence。"""
    result = {key: list(value) for key, value in (facts or {}).items()}
    if case.age_months is not None:
        result["年龄"] = [format_age(case.age_months)]
    if case.temperature_c is not None:
        value = f"{case.temperature_c:g}"
        result["测量值"] = [f"{value} ℃"]
    if case.duration_days is not None:
        result["持续时间"] = [format_duration(case.duration_days)]
    return result


def normalized_value(field: str, raw: str):
    """把单个字段值归一化，用于判断“两天”和“2 天”是不是同一个信息。"""
    if field == "年龄":
        return _parse_age_months([raw])
    if field == "测量值":
        return _parse_temperature([raw])
    if field == "持续时间":
        return _parse_duration_days([raw])
    return raw


def case_from_facts(
    facts: dict | None, evidence: dict | None = None, text: str = ""
) -> ClinicalCase:
    """把 collected_facts 转成 ClinicalCase；不修改原 facts。

    keyword 兜底抽取会把“三个月”抽成“个月”，所以年龄/体温/病程允许
    从本轮原文再解析一次；模型抽取正常时不会用到这个兜底。
    """
    facts = facts or {}
    evidence = evidence or {}
    associated, negatives = _split_associated(facts.get("伴随表现"))
    return ClinicalCase(
        chief_complaint=_first_value(facts.get("主要症状")),
        # 本轮原文优先：关键词兜底可能把“三十八度五”截成“三十八度”。
        age_months=_parse_age_months([text]) or _parse_age_months(facts.get("年龄")),
        temperature_c=_parse_temperature([text])
        or _parse_temperature(facts.get("测量值")),
        duration_days=_parse_duration_days([text])
        or _parse_duration_days(facts.get("持续时间")),
        location=_first_value(facts.get("部位")),
        severity=_first_value(facts.get("程度")),
        pattern=_first_value(facts.get("时间模式")),
        aggravating=_first_value(facts.get("加重缓解因素")),
        associated=associated,
        negatives=negatives,
        background=_all_values(facts.get("已知背景")),
        measurements=_all_values(facts.get("测量值")),
        raw_facts={key: list(value) for key, value in facts.items()},
        evidence={key: list(value) for key, value in evidence.items()},
    )


def case_text(case: ClinicalCase) -> str:
    """把病例压成一行文本，供规则做关键词匹配。"""
    parts = [
        case.chief_complaint,
        case.location,
        case.severity,
        case.pattern,
        case.aggravating,
        " ".join(case.associated),
        " ".join(case.background),
        " ".join(case.measurements),
    ]
    return " ".join(part for part in parts if part)


def case_from_state(state: Any) -> ClinicalCase:
    """兼容没有 case 字段的旧状态。"""
    payload = getattr(state, "case", None) or {}
    if payload:
        return ClinicalCase.model_validate(payload)
    return case_from_facts(
        getattr(state, "collected_facts", {}) or {},
        getattr(state, "fact_evidence", {}) or {},
        text=getattr(state, "latest_user_message", "") or "",
    )
