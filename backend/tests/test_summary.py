"""Phase B：滚动摘要的触发、合并与降级。"""

from types import SimpleNamespace

from backend.app.agent.intake import intake
from backend.app.agent.state import ConsultationState
from backend.app.memory.summary import (
    SUMMARY_MAX_CHARS,
    fallback_summary,
    rollup_memory,
    should_rollup,
)


def make_turns(count: int) -> list[dict]:
    return [
        {"role": "user" if index % 2 == 0 else "agent", "text": f"第{index}条"}
        for index in range(count)
    ]


def test_should_rollup_only_outside_recent_window():
    assert should_rollup({}, 20) is True
    assert should_rollup({}, 12) is False


def test_rollup_calls_summarizer_and_advances_index():
    turns = make_turns(20)
    calls = {}

    def fake(previous, items):
        calls["previous"] = previous
        calls["turns"] = items
        return "用户头痛两天，偏好下午就诊。"

    memory = rollup_memory(
        {"summary": "旧摘要", "summary_upto_index": 0},
        turns,
        summarizer=fake,
    )

    assert memory["summary"] == "用户头痛两天，偏好下午就诊。"
    assert memory["summary_upto_index"] == 14  # 20 条减去最近 6 条
    assert memory["summary_source"] == "model"
    assert calls["previous"] == "旧摘要"
    assert len(calls["turns"]) == 14


def test_rollup_skips_below_threshold():
    memory = {"summary": "旧摘要"}
    assert rollup_memory(memory, make_turns(10), summarizer=lambda p, t: "新") == memory


def test_rollup_keeps_previous_summary_on_failure():
    def boom(previous, turns):
        raise RuntimeError("model down")

    memory = rollup_memory(
        {"summary": "旧摘要", "summary_upto_index": 0},
        make_turns(20),
        summarizer=boom,
    )

    assert memory["summary"] == "旧摘要"
    assert memory["summary_upto_index"] == 0


def test_rollup_uses_extractive_fallback_without_previous_summary():
    def boom(previous, turns):
        raise RuntimeError("model down")

    memory = rollup_memory({}, make_turns(20), summarizer=boom)

    assert memory["summary"]
    assert memory["summary_upto_index"] == 14
    assert memory["summary_source"] == "fallback"


def test_fallback_summary_is_capped():
    text = fallback_summary([{"role": "user", "text": "a" * 1000}])
    assert len(text) <= SUMMARY_MAX_CHARS


def test_intake_rolls_up_long_conversation(monkeypatch):
    """长对话进入 intake 时触发摘要，并把结果写回 session_memory。"""
    monkeypatch.setenv("USE_MODEL", "1")
    monkeypatch.setenv("SUMMARY_ENABLED", "1")
    import backend.app.memory.summary_llm as summary_llm

    usage = SimpleNamespace(
        model="fake",
        input_tokens=1,
        output_tokens=1,
        latency_ms=1,
        cost_estimate=0.0,
    )
    monkeypatch.setattr(
        summary_llm,
        "summarize_with_meta",
        lambda previous, turns: ("更早对话摘要", usage),
    )

    state = ConsultationState(
        latest_user_message="继续",
        conversation=[
            {"role": "user" if index % 2 == 0 else "agent", "text": f"第{index}条"}
            for index in range(20)
        ],
    )

    result = intake(state)

    assert result["session_memory"]["summary"] == "更早对话摘要"
    assert result["session_memory"]["summary_upto_index"] == 14
    assert result["trace"][0]["summary_updated"] is True


def test_rollup_only_writes_summary_keys():
    memory = {
        "summary": "旧摘要",
        "summary_upto_index": 0,
        "details": [{"text": "偏好下午就诊", "turn": 1}],
        "open_questions": ["年龄"],
        "recent_topic": "头痛",
        "turns": 3,
    }
    updated = rollup_memory(memory, make_turns(20), summarizer=lambda p, t: "新摘要")

    assert updated["summary"] == "新摘要"
    assert updated["details"] == memory["details"]
    assert updated["open_questions"] == ["年龄"]
    assert updated["recent_topic"] == "头痛"
    assert updated["turns"] == 3
    assert set(updated) - set(memory) <= {"summary_turns", "summary_source"}


def test_intake_rollup_preserves_pinned_state(monkeypatch):
    """长对话触发摘要时，事实、风险结论、待答问题和技能字段不被改写。"""
    monkeypatch.setenv("USE_MODEL", "1")
    monkeypatch.setenv("SUMMARY_ENABLED", "1")
    import backend.app.memory.summary_llm as summary_llm

    usage = SimpleNamespace(
        model="fake",
        input_tokens=1,
        output_tokens=1,
        latency_ms=1,
        cost_estimate=0.0,
    )
    monkeypatch.setattr(
        summary_llm,
        "summarize_with_meta",
        lambda previous, turns: ("更早对话摘要", usage),
    )

    pending = {
        "slot": "red_flags",
        "text": "有没有发热？",
        "options": ["有", "没有", "说不清"],
        "asked_turn": 1,
        "expires_turn": 5,
    }
    final_result = {
        "status": "risk_route",
        "risk_message": "请立即就医",
        "next_step": "急诊",
        "rule": "R001",
    }
    state = ConsultationState(
        latest_user_message="继续",
        collected_facts={"主要症状": ["头痛"]},
        active_risk_flags=["R001"],
        final_result=final_result,
        pending_question=pending,
        skill="headache",
        conversation=[
            {"role": "user" if index % 2 == 0 else "agent", "text": f"第{index}条"}
            for index in range(20)
        ],
    )

    result = intake(state)

    assert result["session_memory"]["summary"] == "更早对话摘要"
    assert result["collected_facts"] == {"主要症状": ["头痛"]}
    assert result["final_result"] == final_result
    assert result["pending_question"] == pending
    assert result["turn_kind"] == "followup"


def test_rollup_catches_up_in_contiguous_bounded_batches():
    turns = make_turns(78)
    turns[1].update(text="开头" + "很长" * 500 + "结尾", attachments=["private"])
    calls = []

    def summarize(previous, items):
        calls.append((previous, items))
        return f"第{len(calls)}批"

    memory = {}
    for index in (24, 48, 72):
        memory = rollup_memory(memory, turns, summarizer=summarize)
        assert memory["summary_upto_index"] == index
    assert [prev for prev, _ in calls] == ["", "第1批", "第2批"]
    items = [item for _, batch in calls for item in batch]
    assert len(items[1]["text"]) == 500 and items[1]["text"].endswith("结尾")
    assert "attachments" not in items[1]
    assert items[2:] == turns[2:72]
    assert len(turns[1]["text"]) > 500


def test_rollup_retries_truncated_fallback_without_skipping_messages():
    turns = make_turns(20)
    turns[0]["text"] = "长" * 400
    memory = rollup_memory({}, turns, summarizer=lambda *_: " ")
    assert memory["summary_source"] == "fallback"
    assert memory["summary_upto_index"] == 0
    assert rollup_memory(memory, turns, summarizer=lambda *_: "") == memory
    calls = []
    updated = rollup_memory(memory, turns, summarizer=lambda _, t: calls.append(t) or "成功")
    assert calls == [turns[:14]]
    assert updated["summary_upto_index"] == 14
