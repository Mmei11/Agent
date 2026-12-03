"""P1：把 Clinical Protocol 里的规则跑在 ClinicalCase 上。

规则只做一件事：判断“这个病例是否命中某个红旗/处置”。
它不诊断、不检索、不生成文案。命中结果交给 risk_check / output。
"""

from __future__ import annotations

from dataclasses import dataclass

from backend.app.clinical.case import ClinicalCase, case_text
from backend.app.skills.schema import ProtocolRule, SkillManifest


@dataclass(frozen=True)
class ProtocolFlag:
    rule: ProtocolRule
    matched_text: str = ""

    @property
    def flag(self) -> str:
        return self.rule.flag

    @property
    def disposition(self) -> str:
        return self.rule.disposition


def _severity(flag: str) -> int:
    if flag.startswith("R"):
        return 2
    if flag.startswith("U"):
        return 1
    return 0


def _rule_matches(
    rule: ProtocolRule, case: ClinicalCase, message: str
) -> tuple[bool, str]:
    if rule.age_min_months is not None:
        if case.age_months is None or case.age_months < rule.age_min_months:
            return False, ""
    if rule.age_max_months is not None:
        if case.age_months is None or case.age_months > rule.age_max_months:
            return False, ""
    if rule.temperature_min_c is not None:
        if case.temperature_c is None or case.temperature_c < rule.temperature_min_c:
            return False, ""
    if rule.temperature_max_c is not None:
        if case.temperature_c is None or case.temperature_c > rule.temperature_max_c:
            return False, ""
    if rule.duration_min_days is not None:
        if case.duration_days is None or case.duration_days < rule.duration_min_days:
            return False, ""
    if rule.fever and not case.has_fever:
        return False, ""

    if rule.symptom_any:
        text = f"{case_text(case)} {message}".lower()
        matched = next(
            (term for term in rule.symptom_any if term.lower() in text), ""
        )
        if not matched:
            return False, ""
        return True, matched
    return True, ""


def evaluate(
    case: ClinicalCase,
    protocol: SkillManifest,
    message: str = "",
    limit: int = 3,
) -> list[ProtocolFlag]:
    """按协议顺序跑规则，去重后按严重度排序。"""
    found: dict[str, ProtocolFlag] = {}
    for rule in [*protocol.red_flag_rules, *protocol.disposition_rules]:
        matched, text = _rule_matches(rule, case, message)
        if not matched:
            continue
        # 同一规则只保留一次；不同规则可以同时命中，后面取最高级别。
        found.setdefault(rule.id, ProtocolFlag(rule=rule, matched_text=text))
    flags = sorted(found.values(), key=lambda item: _severity(item.flag), reverse=True)
    return flags[:limit]


def merge_flags(
    existing: list[str], protocol_flags: list[ProtocolFlag]
) -> tuple[list[str], ProtocolFlag | None]:
    """把协议命中并入本轮风险标记；只允许提高严重度。"""
    if not protocol_flags:
        return list(existing), None

    chosen = protocol_flags[0]
    current_best = max((_severity(flag) for flag in existing), default=0)
    if _severity(chosen.flag) <= current_best:
        # 已有同级或更高级别的标记，保留原有规则号，协议结果只写 trace。
        return list(existing), chosen

    # 协议升级时替换掉含糊/低级别标记，避免 U001 和 R101 同时出现。
    kept = [flag for flag in existing if _severity(flag) >= _severity(chosen.flag)]
    return [*kept, chosen.flag], chosen
