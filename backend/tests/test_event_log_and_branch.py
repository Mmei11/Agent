"""R4：事件日志与分支全套测试（存储层、双写集成、PII/TTL、开关与异常隔离、API 联调）。"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from backend.app.api import routes
from backend.app.api.routes import app
from backend.app.storage import events as event_store


@pytest.fixture(autouse=True)
def isolated_event_db(tmp_path, monkeypatch):
    db_file = tmp_path / "events_test.sqlite"
    monkeypatch.setenv("CONSULTATION_DB_PATH", str(db_file))
    monkeypatch.setenv("RATE_LIMIT_ENABLED", "0")
    monkeypatch.setenv("AUTH_MODE", "off")
    monkeypatch.setenv("USE_MODEL", "0")
    monkeypatch.setenv("EVENT_LOG_ENABLED", "1")
    monkeypatch.setenv("AUDIT_LOG_PATH", str(tmp_path / "audit.jsonl"))
    routes.reset_app()
    yield db_file
    routes.reset_app()


def test_append_only_immutability_and_tree(isolated_event_db):
    """事件表仅支持追加，禁止修改或删除单条事件，且自动维护父子链。"""
    e1 = event_store.append_event(
        "sess-1", "user_message", {"text": "头痛两天"}, turn_id=1
    )
    e2 = event_store.append_event(
        "sess-1", "assistant_message", {"text": "建议休息观察", "pending_question": None}, turn_id=1
    )
    assert e2["parent_event_id"] == e1["event_id"]

    with pytest.raises(PermissionError):
        event_store.update_event(e1["event_id"], {"text": "篡改"})
    with pytest.raises(PermissionError):
        event_store.delete_event(e1["event_id"])

    # 数据库 trigger 同样禁止 UPDATE
    conn = sqlite3.connect(str(isolated_event_db))
    try:
        with pytest.raises(sqlite3.DatabaseError, match="append-only"):
            conn.execute(
                "UPDATE session_events SET payload = '{}' WHERE event_id = ?",
                (e1["event_id"],),
            )
    finally:
        conn.close()

    tree = event_store.get_event_tree("sess-1")
    assert len(tree["events"]) == 2
    assert tree["nodes"][0]["children"] == [e2["event_id"]]


def test_pii_redaction_and_ttl_purge(isolated_event_db, monkeypatch):
    """事件落盘前执行 PII 脱敏，并支持按 DATA_RETENTION_DAYS 清理过期事件。"""
    old_ts = (datetime.now(timezone.utc) - timedelta(days=120)).isoformat(
        timespec="milliseconds"
    )
    ev_old = event_store.append_event(
        "sess-pii",
        "user_message",
        {
            "text": "我叫张三，手机号13800138000，邮箱abc@example.com，身份证110101199001011234",
            "phone": "13800138000",
        },
        turn_id=1,
        created_at=old_ts,
    )
    assert "13800138000" not in ev_old["payload"]["text"]
    assert "abc@example.com" not in ev_old["payload"]["text"]
    assert "110101199001011234" not in ev_old["payload"]["text"]
    assert ev_old["payload"]["phone"] == "[REDACTED]"

    ev_new = event_store.append_event(
        "sess-pii", "assistant_message", {"text": "近期回复"}, turn_id=1
    )

    monkeypatch.setenv("DATA_RETENTION_DAYS", "90")
    assert event_store.purge_expired_events(dry_run=True) == 1
    assert event_store.purge_expired_events(dry_run=False) == 1

    remaining = event_store.list_events("sess-pii")
    assert [e["event_id"] for e in remaining] == [ev_new["event_id"]]


def test_event_log_disabled_and_write_failure_isolation(monkeypatch):
    """EVENT_LOG_ENABLED=0 关闭双写；写入异常绝不阻断问诊主流程。"""
    client = TestClient(app)

    monkeypatch.setenv("EVENT_LOG_ENABLED", "0")
    resp = client.post("/sessions", json={"initial_message": "头痛两天，没有发烧"})
    assert resp.status_code == 200
    sid_off = resp.json()["session_id"]
    assert event_store.list_events(sid_off) == []

    monkeypatch.setenv("EVENT_LOG_ENABLED", "1")

    def boom(*_args, **_kwargs):
        raise RuntimeError("disk full simulated")

    monkeypatch.setattr(event_store, "append_event", boom)
    resp2 = client.post("/sessions", json={"initial_message": "头痛两天，没有发烧"})
    assert resp2.status_code == 200
    assert resp2.json()["rendered_text"]


def test_dual_write_turn_order_matches_checkpoint():
    """同一 turn 内事件顺序应为 user_message -> (tool_call/tool_result) -> assistant_message -> task_state。"""
    client = TestClient(app)
    resp = client.post(
        "/sessions",
        json={"initial_message": "30岁男性，反复头痛三天，没有发烧，精神尚可"},
    )
    assert resp.status_code == 200
    data = resp.json()
    sid = data["session_id"]

    events = event_store.list_events(sid, branch_id="main")
    types = [e["type"] for e in events]
    assert types[0] == "user_message"
    assert "assistant_message" in types
    assert types[-1] == "task_state"
    assert types.index("user_message") < types.index("assistant_message")
    assert types.index("assistant_message") < types.index("task_state")
    if "tool_call" in types:
        assert types.index("user_message") < types.index("tool_call")
        assert types.index("tool_call") < types.index("tool_result")
        assert types.index("tool_result") < types.index("assistant_message")


def test_branch_from_earlier_event_does_not_inherit_later_pending_question():
    """从较早 event N 开分支时，不继承 event N 之后才产生的 pending_question。"""
    # 构造两轮事件：Turn 1 结束时无 pending_question；Turn 2 产生了 pending_question
    e1 = event_store.append_event(
        "sess-branch",
        "user_message",
        {"text": "有点头痛", "mode": "health_qa", "pending_question": None},
        turn_id=1,
    )
    e2 = event_store.append_event(
        "sess-branch",
        "assistant_message",
        {"text": "建议先多休息。", "mode": "health_qa", "pending_question": None},
        turn_id=1,
    )
    e3 = event_store.append_event(
        "sess-branch",
        "task_state",
        {"mode": "health_qa", "status": "completed", "pending_question": None},
        turn_id=1,
    )
    # Turn 2 引入后续追问 pending_question
    later_q = {
        "slot": "持续时间",
        "text": "请问头痛持续几天了？",
        "impact": "disposition",
        "options": ["1天内", "2-3天"],
    }
    e4 = event_store.append_event(
        "sess-branch",
        "user_message",
        {"text": "还有点发烧", "mode": "health_qa", "pending_question": later_q},
        turn_id=2,
    )
    e5 = event_store.append_event(
        "sess-branch",
        "assistant_message",
        {"text": "请问头痛持续几天了？", "mode": "health_qa", "pending_question": later_q},
        turn_id=2,
    )
    assert e5["parent_event_id"] == e4["event_id"]

    client = TestClient(app)
    branch_resp = client.post(
        "/sessions/sess-branch/branch",
        json={"parent_event_id": e3["event_id"], "title": "回到第一轮"},
    )
    assert branch_resp.status_code == 200
    body = branch_resp.json()
    new_branch_id = body["branch"]["branch_id"]
    assert body["branch"]["parent_event_id"] == e3["event_id"]
    # 核心断言：重放状态中不能继承 Turn 2 的 pending_question
    assert body["replay_state"]["pending_question"] is None
    assert body["replay_state"]["turn_id"] == 1

    # 查询新分支事件链，只包含 e1, e2, e3
    ev_resp = client.get(f"/sessions/sess-branch/events?branch_id={new_branch_id}")
    assert ev_resp.status_code == 200
    ev_ids = [ev["event_id"] for ev in ev_resp.json()["events"]]
    assert ev_ids == [e1["event_id"], e2["event_id"], e3["event_id"]]

    # 查询分支列表
    br_resp = client.get("/sessions/sess-branch/branches")
    assert br_resp.status_code == 200
    branch_ids = [b["branch_id"] for b in br_resp.json()["branches"]]
    assert "main" in branch_ids
    assert new_branch_id in branch_ids


def test_api_events_branch_and_branches_end_to_end():
    """联调：真实会话 -> GET /events -> POST /branch -> 继续在新分支发消息 -> GET /branches。"""
    client = TestClient(app)
    s_resp = client.post("/sessions", json={"initial_message": "咳嗽两天，没有发烧"})
    assert s_resp.status_code == 200
    sid = s_resp.json()["session_id"]

    ev1 = client.get(f"/sessions/{sid}/events")
    assert ev1.status_code == 200
    events_main = ev1.json()["events"]
    assert len(events_main) >= 3
    anchor_id = events_main[0]["event_id"]

    br_create = client.post(
        f"/sessions/{sid}/branch",
        json={"parent_event_id": anchor_id, "title": "分叉测试"},
    )
    assert br_create.status_code == 200
    new_branch_id = br_create.json()["branch"]["branch_id"]

    # 在新分支发送一条消息
    msg_resp = client.post(
        f"/sessions/{sid}/messages",
        json={"message": "补充：夜间咳嗽明显", "branch_id": new_branch_id},
    )
    assert msg_resp.status_code == 200

    ev_branch = client.get(f"/sessions/{sid}/events?branch_id={new_branch_id}")
    assert ev_branch.status_code == 200
    branch_events = ev_branch.json()["events"]
    assert branch_events[0]["event_id"] == anchor_id
    assert any(ev["branch_id"] == new_branch_id for ev in branch_events)

    branches_resp = client.get(f"/sessions/{sid}/branches")
    assert branches_resp.status_code == 200
    assert len(branches_resp.json()["branches"]) >= 2

    # 不存在的 parent_event_id 返回 404
    bad_branch = client.post(
        f"/sessions/{sid}/branch",
        json={"parent_event_id": "evt-not-exist", "title": "bad"},
    )
    assert bad_branch.status_code == 404


@pytest.mark.parametrize("endpoint", ["messages", "stream"])
def test_branch_continuation_isolated_across_restarts_and_nested_forks(endpoint):
    from backend.tests.test_stream import read_events

    client = TestClient(app)
    first = client.post("/sessions", json={"initial_message": "头部不适"}).json()
    sid = first["session_id"]
    url = f"/sessions/{sid}"
    anchor = event_store.list_events(sid)[-1]["event_id"]

    def send(text, branch="main"):
        response = client.post(f"{url}/{endpoint}", json={"message": text, "branch_id": branch})
        assert response.status_code == 200
        if endpoint == "stream":
            frames = read_events(response)
            assert frames[-1]["event"] == "result"
            return frames[-1]["data"]
        return response.json()

    def fork(event_id):
        return client.post(url + "/branch", json={"parent_event_id": event_id}).json()["branch"]["branch_id"]

    main = send("持续两天，前额，主线独有")
    branch = fork(anchor)
    routes.reset_app()
    initial = client.get(url, params={"branch_id": branch}).json()
    assert initial["conversation"] == first["conversation"]
    assert initial["pending_question"] == first["pending_question"]
    child = send("程度轻，分支独有", branch)
    assert child["turn_id"] == main["turn_id"] == 2
    assert child["branch_id"] == branch
    assert "持续时间" not in child["collected_facts"]
    assert "主线独有" not in str(child)
    assert client.get(url).json() == main
    child_anchor = event_store.list_events(sid, branch_id=branch)[-1]["event_id"]
    send("再次补充，发热", branch)
    nested = fork(child_anchor)
    routes.reset_app()
    assert client.get(url, params={"branch_id": nested}).json()["conversation"] == child["conversation"]
    assert "分支独有" not in str(send("继续主线"))
    assert "分支独有" in str(send("继续分支", nested)["conversation"])
    assert "发热" not in client.get(url, params={"branch_id": nested}).json()["collected_facts"]["主要症状"]
    other = client.post("/sessions", json={}).json()["session_id"]
    for bad in ("br-missing", branch):
        assert client.post(f"/sessions/{other}/{endpoint}", json={"message": "测试", "branch_id": bad}).status_code == 404
    assert client.get(f"{url}:{branch}").status_code == 404
    assert client.delete(url).status_code == 200
    assert client.get(url, params={"branch_id": branch}).status_code == 404
    assert not event_store.list_events(sid)
    assert not event_store.list_branches(sid)
    for bid in [branch, nested]:
        assert not routes.get_app().get_state({"configurable": {"thread_id": f"{sid}:{bid}"}}).values


def test_user_message_fork_does_not_include_later_answer_or_question():
    client = TestClient(app)
    first = client.post("/sessions", json={"initial_message": "头痛两天"}).json()
    sid = first["session_id"]
    user = event_store.list_events(sid)[0]
    assert first["pending_question"]
    branch = client.post(f"/sessions/{sid}/branch", json={"parent_event_id": user["event_id"]}).json()
    state = client.get(f"/sessions/{sid}", params={"branch_id": branch["branch"]["branch_id"]}).json()
    assert state["conversation"] == first["conversation"][:1]
    assert not state["pending_question"]
    assert state["collected_facts"] == first["collected_facts"]
