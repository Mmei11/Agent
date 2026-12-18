"""Phase 6 L1：流式接口的事件顺序、错误路径与状态一致性。案例均为虚构。"""

import json

import pytest
from fastapi.testclient import TestClient

from backend.app.api import routes
from backend.app.api.routes import app
from backend.app.observability.instrument import SAFE_KEYS

client = TestClient(app)


@pytest.fixture(autouse=True)
def isolated_database(tmp_path, monkeypatch):
    """流式测试不写入本地演示库。"""
    monkeypatch.setenv("CONSULTATION_DB_PATH", str(tmp_path / "consultations.sqlite"))
    routes.reset_app()
    yield
    routes.reset_app()


@pytest.fixture(autouse=True)
def fake_knowledge_tool(monkeypatch):
    """不依赖知识库与外部模型。"""
    from backend.app.agent import graph as graph_module
    from backend.app.tools.contract import ToolResult

    monkeypatch.setattr(
        graph_module,
        "call_tool",
        lambda name, params: ToolResult(
            ok=True,
            name=name,
            data={"department": "神经内科", "reason": None, "hits": []},
            latency_ms=1,
        ),
    )


def read_events(response) -> list[dict]:
    """把 SSE 帧解析成 [{event, data}]；心跳注释行直接忽略。"""
    events: list[dict] = []
    current: dict = {}
    for line in response.iter_lines():
        if line.startswith("event:"):
            current["event"] = line[len("event:") :].strip()
        elif line.startswith("data:"):
            current["data"] = json.loads(line[len("data:") :].strip())
        elif line == "" and current:
            events.append(current)
            current = {}
    if current:
        events.append(current)
    return events


def stream(client_: TestClient, session_id: str, message: str):
    return client_.post(f"/sessions/{session_id}/stream", json={"message": message})


def test_stream_event_order_and_result_consistency():
    """事件顺序固定：meta → node(start/end)* → result，且结果与 GET 一致。"""
    sid = client.post("/sessions", json={"initial_message": ""}).json()["session_id"]

    resp = stream(client, sid, "头部不适")
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/event-stream")

    events = read_events(resp)
    assert events[0]["event"] == "meta"
    assert events[-1]["event"] == "result"

    meta = events[0]["data"]
    assert meta["session_id"] == sid
    assert meta["turn_id"] == 1
    assert meta["trace_id"]

    # 每个业务节点都成对出现 start / end；debug 模式里的 checkpoint 事件不对外。
    starts = [e["data"]["node"] for e in events if e["event"] == "node" and e["data"]["phase"] == "start"]
    ends = [e["data"]["node"] for e in events if e["event"] == "node" and e["data"]["phase"] == "end"]
    assert starts == ends
    assert {"intake", "risk_check", "decision", "output"} <= set(starts)
    assert set(starts) <= routes.STREAM_NODES

    # 节点摘要只含白名单字段，不把完整 state 或用户原话推给前端。
    for event in events:
        if event["event"] == "node" and event["data"]["phase"] == "end":
            assert set(event["data"]["summary"]) <= set(SAFE_KEYS)

    result = events[-1]["data"]
    assert result["trace_id"] == meta["trace_id"]
    assert result["collected_facts"]

    # 流式与查询接口读到的是同一份 checkpoint。
    state = client.get(f"/sessions/{sid}").json()
    assert result["collected_facts"] == state["collected_facts"]
    assert result["asked_questions"] == state["asked_questions"]
    assert result["followup_count"] == state["followup_count"]


def test_stream_risk_path():
    """风险输入同样走流式：结果状态是 risk_route。"""
    sid = client.post("/sessions", json={"initial_message": ""}).json()["session_id"]

    events = read_events(stream(client, sid, "模拟人物突然呼吸困难"))
    result = events[-1]["data"]
    assert result["final_result"]["status"] == "risk_route"
    assert result["risk_flags"]


def test_stream_unknown_session_404():
    assert stream(client, "missing-session", "头部不适").status_code == 404


def test_stream_empty_message_400():
    sid = client.post("/sessions", json={"initial_message": ""}).json()["session_id"]
    assert stream(client, sid, "   ").status_code == 400


def test_stream_finished_session_accepts_followup():
    """已经出结果后继续发送，流式返回重评估回答。"""
    sid = client.post(
        "/sessions",
        json={"initial_message": "头部不适两天，前额，程度轻，暂无其他不适，无病史"},
    ).json()["session_id"]

    response = stream(client, sid, "再补充一句")
    assert response.status_code == 200

    events = read_events(response)
    result = next(item["data"] for item in events if item["event"] == "result")
    assert result["final_result"]["status"] == "completed"
    assert len(result["conversation"]) == 4
    assert any(
        item["event"] == "node" and item["data"].get("node") == "output"
        for item in events
    )


def test_send_message_still_works():
    """旧同步接口保持原契约，不被流式改造影响。"""
    sid = client.post("/sessions", json={"initial_message": ""}).json()["session_id"]
    resp = client.post(f"/sessions/{sid}/messages", json={"message": "头部不适"})
    assert resp.status_code == 200
    assert resp.json()["collected_facts"]


def test_parse_streamed_answer_parses_sections_and_meta():
    from backend.app.workflows.health_qa.responder_llm import parse_streamed_answer

    raw = (
        "### 初步判定\n"
        "头痛三天了，先别慌，但要先排除急症信号。\n\n"
        "### 可能原因\n"
        "- 熬夜或精神紧张（仅供参考，不能替代医生诊断）\n\n"
        "### 建议方案\n"
        "- 如果出现高热或脖子硬：立即前往急诊\n"
        "- 如果目前平稳：注意休息并补充水分\n\n"
        '<!-- META:{"need_question":true,"question":{"slot":"red_flags","text":"有没有发热或脖子硬？","why":"排查急症","impact":"disposition","options":["有","没有","说不清"]},"follow_up_prompts":["头痛怎么缓解？","需要去医院吗？"],"disposition":"routine"} -->'
    )
    plan = parse_streamed_answer(raw)
    assert "头痛三天了" in plan.assessment
    assert len(plan.possible_causes) == 1
    assert len(plan.advice) == 2
    assert plan.need_question is True
    assert plan.question is not None and plan.question.slot == "red_flags"
    assert plan.follow_up_prompts == ["头痛怎么缓解？", "需要去医院吗？"]


def test_parse_streamed_answer_repairs_unpaired_bold():
    from backend.app.workflows.health_qa.responder_llm import parse_streamed_answer

    raw = (
        "### 初步判定\n"
        "连续打喷嚏，考虑过敏性鼻炎。\n\n"
        "### 可能原因\n"
        "- 花粉刺激**：春季花粉浓度高。\n"
        "- 环境变化**：气温波动让鼻腔更敏感。\n"
        "- **温差 10℃**：保留已有的粗体。\n\n"
        "### 建议方案\n"
        "- 如果出现**喘憋**：立即前往急诊\n"
        "- 如果整体平稳：**观察 1 天**：记录变化\n"
        "- 如果出现剧烈腹痛、频繁呕吐、便血或发热**：立即前往急诊\n"
        "- 如果症状缓解：继续观察**\n"
    )
    plan = parse_streamed_answer(raw)
    assert plan.possible_causes == [
        "**花粉刺激**：春季花粉浓度高。",
        "**环境变化**：气温波动让鼻腔更敏感。",
        "**温差 10℃**：保留已有的粗体。",
    ]
    assert plan.advice[0].condition == "如果出现**喘憋**"
    assert plan.advice[1].content == "**观察 1 天**：记录变化"
    assert plan.advice[2].condition == "**如果出现剧烈腹痛、频繁呕吐、便血或发热**"
    assert plan.advice[2].content == "立即前往急诊"
    assert plan.advice[3].content == "**继续观察**"


def test_stream_emits_chunk_events_during_llm_stream(monkeypatch):
    from backend.app.llm.client import LLMResult
    from backend.app.workflows.health_qa import responder_llm

    monkeypatch.setenv("USE_MODEL", "1")
    monkeypatch.setenv("SEMANTIC_RISK_ENABLED", "0")
    monkeypatch.setenv("CRITIC_ENABLED", "0")

    def fake_chat_stream(messages, **kwargs):
        on_delta = kwargs.get("on_delta")
        parts = [
            "### 初步判定\n",
            "先观察症状变化。",
            "\n### 建议方案\n- 注意休息。\n",
            '<!-- META:{"need_question":false,"question":null,"follow_up_prompts":["怎么缓解？","要就医吗？"],"disposition":"routine"} -->',
        ]
        for p in parts:
            if on_delta:
                on_delta(p)
        return LLMResult(
            content="".join(parts),
            model="qwen-plus",
            input_tokens=10,
            output_tokens=20,
            latency_ms=50,
            cost_estimate=None,
        )

    monkeypatch.setattr(responder_llm, "chat_stream", fake_chat_stream)

    sid = client.post("/sessions", json={"initial_message": ""}).json()["session_id"]
    response = stream(client, sid, "我头痛三天了")
    assert response.status_code == 200

    events = read_events(response)
    chunks = [item["data"]["delta"] for item in events if item["event"] == "chunk"]
    joined = "".join(chunks)
    assert len(chunks) >= 2
    assert "先观察症状变化" in joined
    assert "META" not in joined
    result = next(item["data"] for item in events if item["event"] == "result")
    assert result["final_result"]["status"] == "completed"


def test_stream_does_not_preview_rejected_advice_split_across_chunks(monkeypatch):
    from backend.app.llm.client import LLMResult
    from backend.app.workflows.health_qa import responder_llm

    monkeypatch.setenv("USE_MODEL", "1")
    monkeypatch.setenv("SKILL_ROUTER_MODE", "rule")

    def fake_chat_stream(messages, **kwargs):
        chunks = ["### 初步判定\n测试。\n### 建议方案\n", "- 测试：每次 1", "片。\n", "<!-", "- META:{} -->"]
        for chunk in chunks:
            kwargs["on_delta"](chunk)
        return LLMResult("".join(chunks), "test", 1, 1, 1, None)

    monkeypatch.setattr(responder_llm, "chat_stream", fake_chat_stream)
    sid = client.post("/sessions", json={}).json()["session_id"]
    events = read_events(stream(client, sid, "头痛三天"))
    assert "每次 1片" not in str(events)
    assert "META" not in str(events)
    assert events[-1]["data"]["final_result"]["status"] == "completed"


def test_answer_stream_emits_inside_long_line(monkeypatch):
    from backend.app.llm.client import LLMResult, use_stream_emitter
    from backend.app.workflows.health_qa import responder_llm

    long_line = "吃辣后肚子不舒服多半是肠胃受到刺激，先别太紧张，注意观察症状变化。"
    full = (
        "### 初步判定\n"
        f"{long_line}\n"
        "### 建议方案\n"
        "- 如果整体平稳：注意休息并补充水分。\n"
        '<!-- META:{"need_question":false,"question":null,"follow_up_prompts":[],"disposition":"routine"} -->'
    )

    def fake_chat_stream(messages, **kwargs):
        on_delta = kwargs["on_delta"]
        for i in range(0, len(full), 3):
            on_delta(full[i : i + 3])
        return LLMResult(full, "test", 1, 1, 1, None)

    monkeypatch.setattr(responder_llm, "chat_stream", fake_chat_stream)
    chunks: list[str] = []
    with use_stream_emitter(chunks.append):
        responder_llm.generate_answer_plan_with_meta({"latest_user_message": "吃辣后肚子不舒服"})

    joined = "".join(chunks)
    assert long_line in joined
    assert "META" not in joined and "<!--" not in joined
    start = joined.index(long_line)
    end = start + len(long_line)
    cursor = 0
    boundaries = 0
    for chunk in chunks:
        nxt = cursor + len(chunk)
        if cursor > start and nxt < end:
            boundaries += 1
        cursor = nxt
    assert boundaries >= 1
