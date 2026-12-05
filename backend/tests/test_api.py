"""Day 14 API 接口测试：创建、发消息、查看、删除。案例均为虚构。"""

import json

from fastapi.testclient import TestClient
import pytest

from backend.app.api import routes
from backend.app.api.routes import app

client = TestClient(app)


@pytest.fixture(autouse=True)
def isolated_database(tmp_path, monkeypatch):
    """API 测试不写入本地演示用的 consultations.sqlite。"""
    monkeypatch.setenv("CONSULTATION_DB_PATH", str(tmp_path / "consultations.sqlite"))
    routes.reset_app()
    yield
    routes.reset_app()


@pytest.fixture(autouse=True)
def fake_knowledge_tool(monkeypatch):
    """接口测试不依赖知识库与外部模型；需要别的行为时在用例里再覆盖。"""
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


def test_create_session_empty():
    """创建空会话：返回 session_id 和空状态。"""
    resp = client.post("/sessions", json={"initial_message": ""})
    assert resp.status_code == 200
    data = resp.json()
    assert "session_id" in data
    assert data["collected_facts"] == {}
    assert data["followup_count"] == 0
    sid = data["session_id"]
    assert client.get(f"/sessions/{sid}").status_code == 200
    assert client.post(f"/sessions/{sid}/messages", json={"message": "头部不适"}).status_code == 200


def test_create_session_with_message():
    """创建会话并带初始消息：Agent 处理后返回状态。"""
    resp = client.post("/sessions", json={"initial_message": "头部不适"})
    assert resp.status_code == 200
    data = resp.json()
    assert "头部不适" in str(data["collected_facts"])
    assert len(data["asked_questions"]) > 0


def test_send_message_continues_session():
    """发送消息继续会话：第二次消息能看到第一次的信息。"""
    # 创建会话
    create = client.post("/sessions", json={"initial_message": "头部不适"})
    sid = create.json()["session_id"]

    # 发送第二条消息
    resp = client.post(f"/sessions/{sid}/messages", json={"message": "前两天开始的"})
    assert resp.status_code == 200
    data = resp.json()
    # 两轮信息都在
    assert "头部不适" in str(data["collected_facts"])
    assert "2 天" in str(data["collected_facts"])


def test_send_empty_message_rejected():
    """空消息：返回 400 错误。"""
    create = client.post("/sessions", json={"initial_message": "头部不适"})
    sid = create.json()["session_id"]

    resp = client.post(f"/sessions/{sid}/messages", json={"message": "   "})
    assert resp.status_code == 400


def test_get_session_returns_state():
    """查看会话状态：不处理消息，返回当前状态。"""
    create = client.post("/sessions", json={"initial_message": "头部不适两天"})
    sid = create.json()["session_id"]

    resp = client.get(f"/sessions/{sid}")
    assert resp.status_code == 200
    data = resp.json()
    assert data["session_id"] == sid
    assert "头部不适" in str(data["collected_facts"])


def test_get_unknown_session_404():
    """查看不存在的会话：返回 404。"""
    resp = client.get("/sessions/nonexistent-id")
    assert resp.status_code == 404


def test_get_session_memory_returns_details():
    """记忆导出视图：返回非字段细节与 Markdown。"""
    create = client.post(
        "/sessions",
        json={"initial_message": "头部不适两天，前额，程度轻，伴有恶心，无病史"},
    )
    sid = create.json()["session_id"]
    client.post(f"/sessions/{sid}/messages", json={"message": "我下周要出差"})

    resp = client.get(f"/sessions/{sid}/memory")
    assert resp.status_code == 200
    data = resp.json()
    assert data["session_id"] == sid
    assert "summary" in data
    assert any("出差" in item["text"] for item in data["details"])
    assert "我下周要出差" in data["rendered"]
    assert "未决问题" in data["rendered"]


def test_get_session_memory_empty():
    """空会话也能导出：返回空列表和“暂无”文案。"""
    create = client.post("/sessions", json={"initial_message": ""})
    sid = create.json()["session_id"]

    resp = client.get(f"/sessions/{sid}/memory")
    assert resp.status_code == 200
    data = resp.json()
    assert data["details"] == []
    assert data["summary"] == ""
    assert "暂无记忆细节" in data["rendered"]


def test_get_unknown_session_memory_404():
    assert client.get("/sessions/nonexistent-id/memory").status_code == 404


def test_delete_session():
    """删除会话：返回删除确认。"""
    create = client.post("/sessions", json={"initial_message": ""})
    sid = create.json()["session_id"]

    resp = client.delete(f"/sessions/{sid}")
    assert resp.status_code == 200
    assert resp.json()["status"] == "deleted"
    assert client.get(f"/sessions/{sid}").status_code == 404


def test_risk_path_through_api():
    """风险输入通过 API：走固定风险分支。"""
    resp = client.post("/sessions", json={"initial_message": "模拟人物突然呼吸困难"})
    assert resp.status_code == 200
    data = resp.json()
    assert "R001" in data["risk_flags"]


def test_declining_followup_finishes_without_another_question(monkeypatch):
    monkeypatch.setenv("HEALTH_QA_ANSWER_FIRST", "0")
    created = client.post("/sessions", json={"initial_message": "头部不适"}).json()
    sid = created["session_id"]

    response = client.post(
        f"/sessions/{sid}/messages", json={"message": "拒绝补充更多信息"}
    )

    assert response.status_code == 200
    data = response.json()
    assert data["final_result"]["status"] == "completed"
    assert data["followup_count"] == 1
    assert len(data["asked_questions"]) == 1


def test_tool_timeout_returns_structured_error(monkeypatch):
    monkeypatch.setenv("HEALTH_QA_ANSWER_FIRST", "0")
    from backend.app.agent import graph as graph_module
    from backend.app.tools.contract import ToolResult

    monkeypatch.setattr(
        graph_module,
        "call_tool",
        lambda name, params: ToolResult(
            ok=False, name=name, error="执行超过 5.0s", error_kind="timeout"
        ),
    )
    response = client.post(
        "/sessions",
        json={
            "initial_message": "头部不适两天，在胸部，程度轻，暂无其他不适，无病史"
        },
    )

    assert response.status_code == 200
    data = response.json()
    assert data["final_result"]["status"] == "error"
    assert "执行超过" in data["final_result"]["detail"]
    assert "暂时无法整理" in data["final_result"]["next_step"]
    assert "执行超过" not in data["rendered_text"]


def test_risk_session_can_be_followed_up_and_new_case_is_independent():
    risk = client.post("/sessions", json={"initial_message": "模拟人物突然呼吸困难"}).json()
    risk_id = risk["session_id"]
    assert risk["final_result"]["status"] == "risk_route"

    follow = client.post(f"/sessions/{risk_id}/messages", json={"message": "那现在该怎么办"})
    assert follow.status_code == 200
    followed = follow.json()
    # 继续追问不覆盖原来的风险结果，回答追加到对话里。
    assert followed["final_result"]["status"] == "risk_route"
    assert len(followed["conversation"]) == 4

    normal = client.post("/sessions", json={"initial_message": "头部不适两天，前额，程度轻，暂无其他不适，无病史"}).json()
    assert normal["session_id"] != risk_id
    assert normal["risk_flags"] == []
    assert normal["final_result"]["status"] == "completed"
    assert len(normal["conversation"]) == 2


def test_finished_session_accepts_followup_in_same_session():
    created = client.post(
        "/sessions",
        json={"initial_message": "头部不适两天，前额，程度轻，暂无其他不适，无病史"},
    ).json()
    sid = created["session_id"]

    follow = client.post(
        f"/sessions/{sid}/messages", json={"message": "那需要注意什么"}
    ).json()

    assert follow["session_id"] == sid
    assert follow["turn_id"] == 2
    assert len(follow["conversation"]) == 4
    assert follow["final_result"]["status"] == "completed"


def test_conversation_restores_from_sqlite(monkeypatch):
    monkeypatch.setenv("HEALTH_QA_ANSWER_FIRST", "0")
    created = client.post("/sessions", json={"initial_message": "头部不适"}).json()
    sid = created["session_id"]
    assert created["final_result"] == {}
    assert [item["role"] for item in created["conversation"]] == ["user", "agent"]

    updated = client.post(f"/sessions/{sid}/messages", json={"message": "前两天开始的"}).json()
    restored = client.get(f"/sessions/{sid}").json()
    assert restored["conversation"] == updated["conversation"]
    assert [item["role"] for item in restored["conversation"]] == ["user", "agent", "user", "agent"]


def test_create_session_binds_request_trace_to_new_session(tmp_path, monkeypatch):
    """POST /sessions 创建后要把新 id 补绑到请求 trace，否则 session 下只剩轮次 trace。"""
    trace_path = tmp_path / "traces.jsonl"
    monkeypatch.setenv("TRACE_SINK", "jsonl")
    monkeypatch.setenv("TRACE_PATH", str(trace_path))

    sid = client.post("/sessions", json={"initial_message": ""}).json()["session_id"]

    rows = [
        json.loads(line)
        for line in trace_path.read_text(encoding="utf-8").splitlines()
    ]
    roots = [row for row in rows if row["name"] == "http.request"]
    assert roots
    assert roots[-1]["session_id"] == sid
    assert roots[-1]["trace_name"] == "http.request"
