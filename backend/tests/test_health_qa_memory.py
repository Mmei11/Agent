"""健康问答的模型输入回归，覆盖真实图、检查点和两种输出协议。"""

import json
from types import SimpleNamespace

import pytest

from backend.app.agent.graph import build_graph
from backend.app.agent.state import ConsultationState
from backend.app.context.assembler import assemble_answer_context
from backend.app.llm.client import LLMResult, use_stream_emitter
from backend.app.storage.saver import get_saver
from backend.app.workflows.health_qa import responder_llm


@pytest.mark.parametrize("stream", [False, True])
def test_reassessment_reads_detail_outside_window_before_rollup(monkeypatch, tmp_path, stream):
    """窗口已滑过首轮，摘要尚未触发，能否从记忆卡读到用户原话？"""
    monkeypatch.setenv("USE_MODEL", "0")
    monkeypatch.setenv("SEMANTIC_RISK_ENABLED", "0")
    monkeypatch.setenv("NATIVE_TOOL_LOOP_ENABLED", "0")
    monkeypatch.setenv("SUMMARY_ENABLED", "1")
    messages = ["我头痛两天了，我下周要出差", "头痛主要在前额", "没有其他症状", "疼痛不严重"]
    question = "我刚才说什么时候出差？"
    calls = []
    emitted = []

    def capture(messages, *args, **kwargs):
        payload = json.loads(messages[-1]["content"])
        calls.append((kwargs["prompt_name"], payload))
        details = payload.get("session_memory", {}).get("details", [])
        answer = "你之前说下周要出差。" if any("下周" in d["text"] for d in details) else "没有找到时间。"
        usage = LLMResult(answer, "mock", 0, 0, 0, 0)
        if "on_delta" in kwargs:
            kwargs["on_delta"](answer)
            return usage
        return responder_llm.HealthQAAnswerPlan(assessment=answer), usage

    monkeypatch.setattr(responder_llm, "chat_structured", capture)
    monkeypatch.setattr(responder_llm, "chat_stream", capture)
    config = {"configurable": {"thread_id": "travel"}}
    with get_saver(str(tmp_path / "travel.sqlite")) as saver:
        graph = build_graph(checkpointer=saver)
        for text in messages:
            graph.invoke({"latest_user_message": text, "entry_mode": "health_qa"}, config=config)
        monkeypatch.setenv("USE_MODEL", "1")
        with use_stream_emitter(emitted.append if stream else None):
            result = graph.invoke({"latest_user_message": question}, config=config)

    assert result["turn_kind"] == "reassess"
    assert not result["session_memory"].get("summary")
    assert result["session_memory"]["details"][0]["text"] == messages[0]
    (prompt, context), = calls
    assert prompt == ("health_qa.respond_stream" if stream else "health_qa.respond")
    assert context["latest_user_message"] == question
    assert "下周" not in str(context["recent_conversation"])
    assert "出差" not in str(context["collected_facts"])
    assert context["session_memory"]["details"][0] == {"text": messages[0], "turn": 1}
    assert str(context).count("下周") == 1
    assert "下周" in result["rendered_text"]
    if stream:
        assert "下周" in "".join(emitted)


def test_health_history_deduplicates_without_mutating_checkpoint():
    detail = "我下周要出差"
    recent = "我更喜欢下午去"
    question = "我周六也可以"
    state = ConsultationState(
        latest_user_message=question,
        conversation=[
            {"role": "agent", "text": detail, "blocks": [{"text": "内部元数据"}]},
            {"role": "user", "text": recent, "attachments": [{"file_id": "private"}]},
            {"role": "user", "text": question},
        ],
        session_memory={
            "details": [{"text": text, "turn": i} for i, text in enumerate([detail, recent, question], 1)],
            "recent_topic": question,
            "open_questions": ["部位"],
            "summary": "较早的对话",
        },
    )
    original = state.model_dump()
    context = assemble_answer_context(state)
    assert state.model_dump() == original
    assert context["recent_conversation"] == [
        {"role": "agent", "text": detail}, {"role": "user", "text": recent},
    ]
    # 助手复述不等同于用户的原始陈述。
    assert context["session_memory"]["details"] == [{"text": detail, "turn": 1}]
    assert context["session_memory"]["open_questions"] == ["部位"]
    assert str(context).count(question) == str(context).count(recent) == 1


def test_health_history_budgets_keep_latest_message_and_prior_user_details():
    state = ConsultationState(
        latest_user_message="我还想问" + "很长" * 800,
        conversation=[{"role": "agent", "text": str(i) * 900} for i in range(9)],
        session_memory={
            "details": [{"text": str(i) * 90, "turn": i} for i in range(1, 9)],
            "summary": "摘" * 400,
        },
    )
    context = assemble_answer_context(state)
    assert context["question"] == state.latest_user_message
    recent = context["recent_conversation"]
    assert 0 < len(recent) <= 6
    assert recent[-1]["text"] == "8" * 300
    assert sum(len(item["text"]) for item in recent) <= 1200
    memory = context["session_memory"]
    assert memory["summary"] == "摘" * 300
    assert len(memory["details"]) <= 8
    assert sum(len(item["text"]) for item in memory["details"]) <= 600
    assert memory["details"][-1]["turn"] == 8


def test_general_health_reply_reads_history_but_tool_request_stays_scoped(monkeypatch):
    from backend.app.agent import opening, router
    from backend.app.core import tool_loop
    from backend.app.llm.schemas import RoutedReply
    from backend.app.tools import catalog

    monkeypatch.setenv("USE_MODEL", "1")
    monkeypatch.setenv("NATIVE_TOOL_LOOP_ENABLED", "1")
    question = "我之前说的出差时间是什么时候？"
    state = ConsultationState(
        latest_user_message=question,
        session_memory={"details": [{"text": "我下周要出差", "turn": 1}]},
        conversation=[{"role": "user", "text": question}],
    )
    prompts = []
    tool_inputs = []

    def respond(messages, *args, **kwargs):
        prompts.append(json.loads(messages[-1]["content"]))
        reply = RoutedReply(intent="general", answer="你之前说下周要出差。")
        return reply, LLMResult(reply.answer, "mock", 0, 0, 0, 0)

    def tool_request(ctx, messages, **kwargs):
        tool_inputs.append(messages[-1]["content"])
        return tool_loop.ToolLoopResult(text="", rounds=1)

    external_tool = SimpleNamespace(name="demo", scope="external")
    monkeypatch.setattr(catalog.DEFAULT_CATALOG, "all", lambda: [external_tool])
    monkeypatch.setattr(tool_loop, "run_tool_loop", tool_request)
    monkeypatch.setattr(router, "chat_structured", respond)
    result = opening.general_answer(state)
    assert tool_inputs == [question]
    assert result["next_action"] == "GENERAL"
    context, = prompts
    assert context["latest_user_message"] == question
    assert context["session_memory"]["details"] == state.session_memory["details"]


def test_history_only_deduplicates_details_visible_in_truncated_window():
    detail = "我周末方便"
    state = ConsultationState(
        latest_user_message="我之前说的时间是什么？",
        session_memory={"details": [{"turn": 1, "text": detail}]},
        conversation=[
            {"role": "user", "text": detail},
            *[{"role": "agent", "text": "长" * 300} for _ in range(4)],
        ],
    )
    context = assemble_answer_context(state)
    assert detail not in str(context["recent_conversation"])
    assert context["session_memory"]["details"] == state.session_memory["details"]


def test_health_followup_keeps_summary_and_detail_with_emergency_result():
    from backend.app.agent.answer import build_context

    state = ConsultationState(
        latest_user_message="我之前说过的安排是什么？",
        final_result={"status": "risk_route", "disposition": "emergency"},
        session_memory={"summary": "早前提到出差", "details": [{"turn": 2, "text": "我改成下月出差"}]},
    )
    context = build_context(state)
    assert context["session_memory"]["summary"] == "早前提到出差"
    assert context["session_memory"]["details"][0]["text"] == "我改成下月出差"
    assert context["final_result"] == state.final_result


@pytest.mark.parametrize("stream", [False, True])
def test_recall_reaches_answer_after_eviction_and_restart(tmp_path, monkeypatch, stream):
    monkeypatch.setenv("USE_MODEL", "0")
    monkeypatch.setenv("SEMANTIC_RISK_ENABLED", "0")
    monkeypatch.setenv("NATIVE_TOOL_LOOP_ENABLED", "0")
    monkeypatch.setenv("SUMMARY_ENABLED", "1")
    from backend.app.memory import summary_llm
    from backend.app.storage.saver import compact_completed_turn

    monkeypatch.setattr(summary_llm, "summarize", lambda *_: "用户有头痛。")
    db = str(tmp_path / "history.sqlite")
    config = {"configurable": {"thread_id": "travel"}}
    first = "我头痛两天了，我下周三要出差"
    with get_saver(db) as saver:
        graph = build_graph(checkpointer=saver)
        for text in [first] + [f"我偏好第{i}天下午去" for i in range(15)]:
            graph.invoke({"latest_user_message": text, "entry_mode": "health_qa"},
                         config=config, durability="exit")
            compact_completed_turn(saver, "travel")

    calls = []

    def capture(messages, *args, **kwargs):
        calls.append(json.loads(messages[-1]["content"]))
        answer = "已查到历史记录。"
        usage = LLMResult(answer, "mock", 0, 0, 0, 0)
        if "on_delta" in kwargs:
            kwargs["on_delta"](answer)
            return usage
        return responder_llm.HealthQAAnswerPlan(assessment=answer), usage

    monkeypatch.setattr(responder_llm, "chat_structured", capture)
    monkeypatch.setattr(responder_llm, "chat_stream", capture)
    monkeypatch.setenv("USE_MODEL", "1")
    with get_saver(db) as saver, use_stream_emitter((lambda _: None) if stream else None):
        result = build_graph(checkpointer=saver).invoke(
            {"latest_user_message": "我之前说什么时候出差？"}, config=config, durability="exit"
        )
    context, = calls
    assert "下周三" not in str(context["recent_conversation"])
    assert "下周三" not in str(context["session_memory"])
    assert "下周三" not in str(result["collected_facts"])
    assert context["session_memory"]["summary"] == "用户有头痛。"
    assert context["recalled_user_messages"] == [{"message_index": 1, "text": first}]


def test_history_recall_limits_scope_budget_and_redacts_before_slicing():
    from backend.app.context.assembler import assemble_health_history

    users = [{"role": "user", "text": f"出差第{i}天"} for i in range(5)]
    users.append({"role": "user", "text": "长" * 500 + "出差 13800138000" + "尾" * 500,
                  "attachments": [{"file_id": "private"}]})
    history = users + [
        {"role": "agent", "text": "出差（助手推测）"},
        {"role": "user", "text": "出差（其他入口）", "mode": "report"},
        {"role": "user", "text": "我之前说出差了吗？"},
    ] + [{"role": "user", "text": "其他内容"}] * 12
    q = "我之前说什么时候出差？"
    data = assemble_health_history(q, history + [{"role": "user", "text": q}], {})
    recalled = data["recalled_user_messages"]
    assert [m["message_index"] for m in recalled] == [4, 5, 6]
    assert all(len(m["text"]) <= 200 and "出差" in m["text"] for m in recalled)
    assert "13800138000" not in str(recalled) and "private" not in str(recalled)
    first = assemble_health_history("我最早说了什么？", history, {})
    assert first["recalled_user_messages"] == [{"message_index": 1, "text": "出差第0天"}]
    for message in ("出差要准备什么？", "我之前说的航班是哪天？"):
        assert "recalled_user_messages" not in assemble_health_history(message, history, {})
    assert "recalled_user_messages" not in assemble_health_history(q, [], {})
