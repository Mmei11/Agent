"""R2 单元测试与黄金对话：answer-first、pending_question、department_route on_request。"""

from __future__ import annotations

from fastapi.testclient import TestClient

from backend.app.agent.decision import Decision, validate_decision
from backend.app.agent.graph import build_graph
from backend.app.agent.state import ConsultationState
from backend.app.api.routes import app as fastapi_app
from backend.app.storage.saver import get_saver
from backend.app.workflows.health_qa.policy import (
    detect_department_intent,
    resolve_pending_question,
)

client = TestClient(fastapi_app)


def test_detect_department_intent():
    assert detect_department_intent("我头痛三天了") is False
    assert detect_department_intent("孩子发烧38.5度") is False
    assert detect_department_intent("那我该挂什么科？") is True
    assert detect_department_intent("这种情况看什么医生合适") is True
    assert detect_department_intent("请问要不要去医院挂号") is True


def test_validate_decision_blocks_unsolicited_department_route():
    state = ConsultationState(
        latest_user_message="头痛两天",
        collected_facts={"主要症状": ["头痛"]},
        department_intent=False,
    )
    decision = Decision(
        action="CALL_TOOL",
        reason="model tried department",
        confidence=0.95,
        tool_name="department_route",
    )
    final = validate_decision(decision, state, max_followups=3)
    assert final.action == "FINALIZE"
    assert final.tool_name == ""


def test_pending_question_lifecycle_answer_topic_switch_and_expiry():
    pending = {
        "slot": "red_flags",
        "text": "有没有突发剧烈头痛？",
        "why": "决定是否需要急诊",
        "impact": "disposition",
        "options": ["有", "没有", "说不清"],
        "asked_turn": 1,
        "expires_turn": 3,
    }

    # 1. 回答“没有” → 绑定并清空
    nxt, bound, answered = resolve_pending_question(pending, "没有", {}, turn_id=2)
    assert nxt is None
    assert bound == {"red_flags": ["没有"]}
    assert answered is True

    # 2. 回答“说不清” → 同样算回答并清空
    nxt, bound, answered = resolve_pending_question(pending, "说不清", {}, turn_id=2)
    assert nxt is None
    assert bound == {"red_flags": ["说不清"]}
    assert answered is True

    # 3. 换话题（未到期）→ 保留一轮
    nxt, bound, answered = resolve_pending_question(pending, "顺便问下能喝咖啡吗", {}, turn_id=2)
    assert nxt == pending
    assert bound == {}
    assert answered is False

    # 4. 超过 expires_turn → 自动过期清空
    nxt, bound, answered = resolve_pending_question(pending, "还是没回答", {}, turn_id=4)
    assert nxt is None
    assert bound == {}
    assert answered is False


def test_golden_headache_answer_first_then_department_on_request(tmp_path):
    """黄金对话 1（头痛）：第 1 轮即给条件建议 + 1 个高价值问题 + 零科室；追问科室时才给科室。"""
    with get_saver(str(tmp_path / "r2_headache.sqlite")) as saver:
        app = build_graph(checkpointer=saver)
        config = {"configurable": {"thread_id": "r2-headache"}}

        # Turn 1: 仅描述症状
        r1 = app.invoke({"latest_user_message": "我头痛三天了"}, config=config)
        assert r1["final_result"]["status"] == "completed"
        assert "department_route" not in r1.get("tool_results", {})
        assert "建议就诊方向" not in r1["rendered_text"]
        assert "神经内科" not in r1["rendered_text"]
        assert r1["pending_question"] is not None
        assert r1["pending_question"]["impact"] == "disposition"
        assert r1["suggested_replies"] == r1["pending_question"]["options"]
        assert len(r1["respond_message"]["blocks"]) >= 3
        assert len([m for m in r1["conversation"] if m["role"] == "agent"]) == 1

        # Turn 2: 回答问题“没有” → 旧 red_flags 问题已清空并记录，不再重复追问，仍不主动输出科室
        r2 = app.invoke({"latest_user_message": "没有"}, config=config)
        assert r2["final_result"]["status"] == "completed"
        assert "没有" in r2["collected_facts"].get("red_flags", [])
        assert not (r2["pending_question"] and r2["pending_question"]["slot"] == "red_flags")
        assert "神经内科" not in r2["rendered_text"]

        # Turn 3: 显式询问科室 → 激活 department_route
        r3 = app.invoke({"latest_user_message": "那我该挂什么科？"}, config=config)
        assert r3["department_intent"] is True
        assert "department_route" in r3["tool_results"]
        assert "神经内科" in r3["rendered_text"]


def test_golden_pediatric_fever_answer_first_and_risk_clears_pending(tmp_path):
    """黄金对话 2（儿科发热）：首轮给条件建议并问年龄；若补充为 2 个月婴儿则触发急诊红旗并清空 pending。"""
    with get_saver(str(tmp_path / "r2_pediatric.sqlite")) as saver:
        app = build_graph(checkpointer=saver)
        config = {"configurable": {"thread_id": "r2-pediatric"}}

        r1 = app.invoke({"latest_user_message": "孩子发烧一天了"}, config=config)
        assert r1["final_result"]["status"] == "completed"
        assert "儿科" not in r1["rendered_text"]
        assert r1["pending_question"] is not None
        assert r1["pending_question"]["slot"] == "年龄"

        # 补充 2 个月 → 命中婴儿发热红旗 R101，清空 pending_question
        r2 = app.invoke({"latest_user_message": "两个月大"}, config=config)
        assert r2["final_result"]["status"] == "risk_route"
        assert r2["final_result"]["rule"] == "R101"
        assert r2["pending_question"] is None
        assert r2["suggested_replies"] == []


def test_golden_abdominal_pain_and_general_chat(tmp_path):
    """黄金对话 3/4（腹痛 + 普通寒暄）：腹痛首轮给建议与红旗问题；寒暄直接走 GENERAL_ANSWER。"""
    with get_saver(str(tmp_path / "r2_misc.sqlite")) as saver:
        app = build_graph(checkpointer=saver)

        r_abd = app.invoke(
            {"latest_user_message": "肚子疼两天了"},
            config={"configurable": {"thread_id": "r2-abd"}},
        )
        assert r_abd["final_result"]["status"] == "completed"
        assert "消化内科" not in r_abd["rendered_text"]
        assert r_abd["pending_question"]["slot"] == "red_flags"

        r_chat = app.invoke(
            {"latest_user_message": "你好"},
            config={"configurable": {"thread_id": "r2-chat"}},
        )
        assert r_chat["next_action"] == "GENERAL"
        assert r_chat.get("pending_question") is None


def test_api_returns_r2_respond_fields(tmp_path, monkeypatch):
    from backend.app.api import routes as routes_module

    monkeypatch.setenv("CONSULTATION_DB_PATH", str(tmp_path / "r2_api.sqlite"))
    monkeypatch.setattr(routes_module, "_saver", None)
    resp1 = client.post("/sessions", json={"initial_message": "我头痛三天了"})
    assert resp1.status_code == 200
    d1 = resp1.json()
    assert d1["final_result"]["status"] == "completed"
    assert d1["pending_question"]["slot"] == "red_flags"
    assert d1["respond_message"]["blocks"]
    assert d1["suggested_replies"] == ["有", "没有", "说不清"]
    assert "神经内科" not in d1["rendered_text"]

    sid = d1["session_id"]
    resp2 = client.post(f"/sessions/{sid}/messages", json={"message": "该挂什么科"})
    assert resp2.status_code == 200
    d2 = resp2.json()
    assert "神经内科" in d2["rendered_text"]
