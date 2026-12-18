"""R4：会话级 append-only 事件日志测试（存储、双写、PII/TTL、开关隔离、API）。"""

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
    assert "branch_id" not in e1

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
    assert "branches" not in tree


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

    events = event_store.list_events(sid)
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


def test_session_events_api_is_single_main_chain():
    """每个会话只有一条事件链；分支接口已移除，事件日志仍保留。"""
    client = TestClient(app)
    first = client.post("/sessions", json={"initial_message": "咳嗽两天，没有发烧"})
    assert first.status_code == 200
    sid = first.json()["session_id"]
    assert "branch_id" not in first.json()

    ev1 = client.get(f"/sessions/{sid}/events")
    assert ev1.status_code == 200
    body = ev1.json()
    assert set(body) == {"session_id", "events"}
    events1 = body["events"]
    assert len(events1) >= 3
    for previous, current in zip(events1, events1[1:]):
        assert current["parent_event_id"] == previous["event_id"]
        assert "branch_id" not in current

    assert client.post(
        f"/sessions/{sid}/branch", json={"parent_event_id": events1[0]["event_id"]}
    ).status_code == 404
    assert client.get(f"/sessions/{sid}/branches").status_code == 404

    second = client.post(
        f"/sessions/{sid}/messages", json={"message": "补充：夜间咳嗽明显"}
    )
    assert second.status_code == 200
    assert "branch_id" not in second.json()
    events2 = client.get(f"/sessions/{sid}/events").json()["events"]
    assert events2[: len(events1)] == events1
    assert len(events2) > len(events1)

    assert client.delete(f"/sessions/{sid}").status_code == 200
    assert event_store.list_events(sid) == []
    assert client.get(f"/sessions/{sid}/events").status_code == 404
