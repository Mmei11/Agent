"""P1：ClinicalCase 归一化与 Protocol 规则测试。"""

from backend.app.clinical.case import case_from_facts
from backend.app.clinical.triage import evaluate, merge_flags
from backend.app.skills.registry import load_skill


def test_case_parses_age_temperature_and_duration():
    case = case_from_facts(
        {
            "主要症状": ["发热"],
            "年龄": ["六个月"],
            "测量值": ["三十八度五"],
            "持续时间": ["两天"],
            "伴随表现": ["咳嗽", "没有其他不适"],
        }
    )

    assert case.age_months == 6
    assert case.temperature_c == 38.5
    assert case.duration_days == 2
    assert case.has_fever
    assert case.is_child
    assert case.associated == ["咳嗽"]
    assert case.negatives == ["没有其他不适"]


def test_case_parses_digit_temperature_and_years():
    case = case_from_facts(
        {
            "主要症状": ["发烧"],
            "年龄": ["3岁半"],
            "测量值": ["38.5℃"],
            "持续时间": ["一周"],
        }
    )

    assert case.age_months == 42
    assert case.temperature_c == 38.5
    assert case.duration_days == 7


def test_pediatric_protocol_flags_infant_fever():
    protocol = load_skill("pediatric_fever").manifest
    case = case_from_facts(
        {
            "主要症状": ["发热"],
            "年龄": ["两个月"],
            "测量值": ["三十八度"],
        }
    )

    flags = evaluate(case, protocol, "两个月宝宝发烧了")

    assert flags
    assert flags[0].flag == "R101"
    assert flags[0].disposition == "emergency"


def test_pediatric_protocol_flags_dehydration():
    protocol = load_skill("pediatric_fever").manifest
    case = case_from_facts(
        {
            "主要症状": ["发热"],
            "年龄": ["六个月"],
            "测量值": ["三十八度五"],
            "伴随表现": ["尿少", "精神差"],
        }
    )

    flags = evaluate(case, protocol, "")

    assert flags
    assert flags[0].flag in {"U101", "U102"}
    assert flags[0].disposition == "urgent"


def test_headache_protocol_flags_thunderclap():
    protocol = load_skill("headache").manifest
    case = case_from_facts({"主要症状": ["头痛"]})

    flags = evaluate(case, protocol, "突然炸裂样头痛，一辈子最严重的一次")

    assert flags
    assert flags[0].flag == "R110"


def test_merge_flags_never_lowers_severity():
    flags, chosen = merge_flags(["R002"], [])
    assert flags == ["R002"]
    assert chosen is None

    from backend.app.clinical.triage import ProtocolFlag
    from backend.app.skills.schema import ProtocolRule

    urgent = ProtocolFlag(ProtocolRule(id="u", flag="U101", symptom_any=["x"]))
    flags, chosen = merge_flags(["R002"], [urgent])
    assert flags == ["R002"]
    assert chosen.flag == "U101"


def test_reconcile_keeps_specific_negative_findings():
    from backend.app.clinical.case import reconcile_associated

    assert reconcile_associated(["没有其他不适", "咳嗽"]) == ["咳嗽"]
    assert reconcile_associated(["没有发热", "咳嗽"]) == ["咳嗽", "没有发热"]
