"""Day 6 组件测试：结构化提取覆盖完整、缺失、模糊、否定、多轮追加。案例均为虚构。"""

from types import SimpleNamespace

import pytest

from backend.app.agent.intake import (
    compute_missing,
    extract_absence_phrase,
    extract_facts,
    extract_facts_auto,
    intake,
)
from backend.app.agent.state import ConsultationState


@pytest.fixture(autouse=True)
def _force_mock(monkeypatch):
    """默认让本文件跑关键词路径，避免本机 USE_MODEL=1 影响单测。"""
    monkeypatch.delenv("USE_MODEL", raising=False)


def test_complete_extraction():
    """完整输入：五个字段命中，只缺已知背景。"""
    facts = extract_facts("头部不适两天，前额，程度轻，暂无其他不适")
    assert "主要症状" in facts
    assert "持续时间" in facts
    assert "部位" in facts
    assert "程度" in facts
    assert "伴随表现" in facts
    missing = compute_missing(facts)
    assert missing == ["已知背景"]


def test_missing_fields():
    """信息不足：只命中部分字段，缺失字段正确列出。"""
    facts = extract_facts("头部不适")
    assert facts["主要症状"] == ["头部不适"]
    missing = compute_missing(facts)
    assert "持续时间" in missing
    assert "程度" in missing
    assert "伴随表现" in missing
    assert "已知背景" in missing


def test_vague_description():
    """模糊表述：没有明确症状关键词，只有模糊的时间线索。"""
    facts = extract_facts("最近几天觉得不太舒服")
    assert "主要症状" not in facts
    assert "程度" not in facts
    assert "部位" not in facts


def test_negation():
    """否定句：'暂无其他不适' 提取为伴随表现，不当作缺失。"""
    facts = extract_facts("头部不适，暂无其他不适")
    assert facts["伴随表现"] == ["暂无其他不适"]


def test_complete_case_is_not_missing_associated():
    """回归：信息足够案例里说了'暂无其他不适'，不应再缺伴随表现。"""
    facts = extract_facts("头部不适两天，前额，程度轻，暂无其他不适，无病史")
    assert compute_missing(facts) == []


@pytest.mark.parametrize(
    "phrase",
    ["暂无其他不适", "没有其他不适", "无其它不适", "没有其他症状", "无明显不适", "没有任何不舒服"],
)
def test_blanket_negation_variants(phrase):
    """各种"否认全部伴随症状"的说法都算已收集。"""
    assert extract_facts(f"头部不适，{phrase}")["伴随表现"] == [phrase]


def test_specific_negation_is_not_blanket():
    """只否认某一个症状时，不能把整个伴随表现字段标成已收集。"""
    assert extract_absence_phrase("头部不适，暂无发热") is None


def test_positive_associated_wins_over_blanket_negation():
    """已经说了有伴随症状，就不再追加"无其他不适"。"""
    assert extract_facts("头部不适，有恶心，暂无其他不适")["伴随表现"] == ["恶心"]


def test_empty_input():
    """空输入：不提取任何字段，全部缺失。"""
    facts = extract_facts("")
    assert facts == {}
    assert len(compute_missing(facts)) == 6


def test_whitespace_only():
    """仅空格：跟空输入一样。"""
    facts = extract_facts("   ")
    assert facts == {}


def test_multi_turn_append():
    """多轮追加：第二轮补充的字段合并进已有 collected_facts。"""
    state = ConsultationState(
        latest_user_message="前两天开始的，在前额",
        collected_facts={"主要症状": ["头部不适"]},
    )
    result = intake(state)
    assert "主要症状" in result["collected_facts"]
    assert "部位" in result["collected_facts"]
    assert "持续时间" in result["collected_facts"]


def test_dedup_same_field():
    """同一字段重复关键词不重复追加。"""
    state = ConsultationState(
        latest_user_message="头部不适",
        collected_facts={"主要症状": ["头部不适"]},
    )
    result = intake(state)
    assert result["collected_facts"]["主要症状"] == ["头部不适"]


def test_intake_keeps_skill_specific_missing_fields():
    """结果后的追问轮不经过 skill_route，intake 仍按当前技能重算缺失字段。"""
    state = ConsultationState(
        latest_user_message="有咳嗽",
        skill="pediatric_fever",
        collected_facts={
            "主要症状": ["发热"],
            "持续时间": ["两天"],
            "年龄": ["六个月"],
            "测量值": ["三十八度五"],
            "伴随表现": ["咳嗽"],
        },
        final_result={"status": "completed"},
    )

    result = intake(state)

    assert result["missing_fields"] == ["精神状态"]


@pytest.mark.parametrize(("message", "expected"), [
    ("疼痛不严重", "不严重"), ("不算严重", "不算严重"), ("不太明显", "不太明显"),
    ("不是不严重", "严重"), ("没有那么剧烈", "没有那么剧烈"),
    ("原来严重，现在轻微", "轻微"), ("不严重，后来很严重", "严重"),
    ("严重吗？", None), ("严不严重？", None), ("无明显不适", None), ("减轻了", None),
])
def test_severity_preserves_polarity(message, expected):
    result = intake(ConsultationState(latest_user_message=message))
    assert result["collected_facts"].get("程度") == ([expected] if expected else None)
    assert result["case"]["severity"] == (expected or "")


def test_denial_scope_in_lists_and_background():
    message = "头痛，没有发热、咳嗽，但有恶心。没有高血压，有糖尿病"
    case = intake(ConsultationState(latest_user_message=message))["case"]
    assert case["chief_complaint"] == "头痛"
    assert case["associated"] == ["恶心"]
    assert case["negatives"] == ["没有发热", "没有咳嗽"]
    assert case["background"] == ["没有高血压", "糖尿病"]
    assert extract_facts("不是没有发热")["主要症状"] == ["发热"]
    assert "主要症状" not in extract_facts("有没有发热？")


def test_corrections_replace_old_facts_and_case():
    state = ConsultationState()
    for text in ["发热、咳嗽，疼痛严重", "没有发烧和咳嗽，疼痛不严重", "继续"]:
        data = intake(state.model_copy(update={"latest_user_message": text}))
        state = state.model_copy(update=data)
    assert "主要症状" not in state.collected_facts
    assert not state.case["chief_complaint"] and not state.case["associated"]
    assert state.case["severity"] == "不严重"
    assert state.case["negatives"] == ["没有发烧", "没有咳嗽"]
    updated = intake(state.model_copy(update={"latest_user_message": "现在有发热，疼痛严重"}))
    assert updated["case"]["negatives"] == ["没有咳嗽"]
    assert updated["case"]["associated"] == ["发热"]
    assert updated["collected_facts"]["程度"] == ["严重"]


def test_denied_modifier_and_history_question_do_not_reverse_facts():
    result = intake(ConsultationState(latest_user_message="腹痛，但没有剧烈腹痛"))
    assert result["case"]["chief_complaint"] == "腹痛"
    assert result["case"]["negatives"] == ["没有剧烈腹痛"]
    assert not result["case"]["severity"]
    result = intake(ConsultationState(latest_user_message="我之前说过发热还是咳嗽？"))
    assert result["collected_facts"] == {}


def test_negated_change_keeps_polarity_on_correction():
    result = intake(ConsultationState(
        latest_user_message="没有加重，也没缓解",
        collected_facts={"加重缓解因素": ["加重", "弯腰"]},
    ))
    assert result["collected_facts"]["加重缓解因素"] == ["弯腰", "没有加重", "没缓解"]
