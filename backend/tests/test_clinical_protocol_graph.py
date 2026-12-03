"""P1：Clinical Protocol 接入图后的端到端行为。"""

import pytest
from langgraph.checkpoint.memory import MemorySaver

from backend.app.agent.graph import build_graph


@pytest.fixture(autouse=True)
def _offline(monkeypatch):
    monkeypatch.delenv("USE_MODEL", raising=False)
    monkeypatch.delenv("SEMANTIC_RISK_ENABLED", raising=False)
    monkeypatch.delenv("CRITIC_ENABLED", raising=False)


def _session(thread: str):
    app = build_graph(checkpointer=MemorySaver())
    return app, {"configurable": {"thread_id": thread}}


def _send(app, config, message: str):
    return app.invoke(
        {"latest_user_message": message, "session_id": config["configurable"]["thread_id"]},
        config=config,
    )


def test_child_signal_reroutes_and_triggers_infant_fever_rule():
    app, config = _session("pediatric-reroute")

    first = _send(app, config, "发烧两天了")
    assert first["skill"] == "default"

    second = _send(app, config, "是三个月大的宝宝")

    assert second["skill"] == "default"  # 风险出口不经过 skill_route
    assert second["risk_flags"] == ["R101"]
    assert second["final_result"]["status"] == "risk_route"
    assert second["final_result"]["disposition"] == "emergency"
    assert "R101" not in second["rendered_text"]


def test_pediatric_protocol_prefers_pediatrics_department(monkeypatch):
    monkeypatch.setenv("HEALTH_QA_ANSWER_FIRST", "0")
    app, config = _session("pediatric-department")

    for message in [
        "孩子发烧两天了",
        "六个月",
        "三十八度五",
        "有咳嗽",
        "精神好",
    ]:
        result = _send(app, config, message)

    assert result["final_result"]["status"] == "completed"
    assert result["tool_results"]["department_route"]["department"] == "儿科"
    assert result["collected_facts"]["年龄"] == ["6 个月"]
    assert result["collected_facts"]["测量值"] == ["38.5 ℃"]
    assert "儿科" in result["rendered_text"]


def test_new_material_after_result_reassesses():
    app, config = _session("reassess")

    for message in [
        "头部不适两天了，前额，轻微",
        "没有其他不适",
        "无病史",
    ]:
        result = _send(app, config, message)

    assert result["final_result"]["status"] == "completed"
    assert result["collected_facts"]["伴随表现"] == ["没有其他不适"]

    updated = _send(app, config, "现在又咳嗽得厉害了")

    assert updated["turn_kind"] == "reassess"
    assert updated["final_result"]["status"] == "completed"
    # 旧结论被清掉并重新生成；阴性伴随表现不再和“咳嗽”并存。
    assert updated["collected_facts"]["伴随表现"] == ["咳嗽"]
    assert "咳嗽" in updated["rendered_text"]


def test_headache_thunderclap_protocol_rule():
    app, config = _session("headache-thunderclap")

    result = _send(app, config, "突然炸裂样头痛，一辈子最严重的一次")

    assert result["risk_flags"] == ["R110"]
    assert result["final_result"]["status"] == "risk_route"
    assert result["final_result"]["disposition"] == "emergency"


def test_abdominal_rigid_protocol_rule():
    app, config = _session("abdominal-rigid")

    result = _send(app, config, "肚子痛，一碰就疼，像板子一样硬")

    assert result["risk_flags"] == ["R120"]
    assert result["final_result"]["status"] == "risk_route"
    assert result["final_result"]["disposition"] == "emergency"
