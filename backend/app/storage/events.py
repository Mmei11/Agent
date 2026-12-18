"""R4：append-only 会话事件日志存储层（一张会话一条 main 事件链）。

设计原则：
1. 事件表 `session_events` 仅支持追加（append-only），禁止修改或删除单条事件（仅允许按保留期批量清理或删除整个会话）。
2. 所有写入在落盘前执行 PII 脱敏（复用 observability.redact）。
3. `EVENT_LOG_ENABLED=0` 时跳过写入；任何写入异常均捕获并记 warning/审计，绝不阻断问诊主流程。
4. 内部保留历史 `branch_id` 列并固定写入 `main`，兼容已有 SQLite 表结构；不再提供分支能力。
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import threading
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Iterator

from backend.app.observability.redact import redact_value
from backend.app.privacy.retention import cutoff_iso
from backend.app.storage.saver import DEFAULT_DB_PATH

logger = logging.getLogger(__name__)

_MAIN_BRANCH_ID = "main"
VALID_EVENT_TYPES = frozenset(
    {
        "user_message",
        "plan",
        "tool_call",
        "tool_result",
        "hook_decision",
        "assistant_message",
        "task_state",
    }
)

_init_lock = threading.Lock()
_initialized_paths: set[str] = set()


def _db_path(db_path: str | None = None) -> str:
    return db_path or os.getenv("CONSULTATION_DB_PATH", DEFAULT_DB_PATH)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def _ensure_schema(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS session_events (
            event_id TEXT PRIMARY KEY,
            parent_event_id TEXT,
            session_id TEXT NOT NULL,
            branch_id TEXT NOT NULL DEFAULT 'main',
            turn_id INTEGER NOT NULL DEFAULT 0,
            type TEXT NOT NULL,
            payload JSON NOT NULL,
            created_at TEXT NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_session_events_session_branch
        ON session_events(session_id, branch_id, created_at)
        """
    )
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_session_events_parent
        ON session_events(parent_event_id)
        """
    )
    # 强制 append-only：禁止在数据库层修改已有事件记录。
    conn.execute(
        """
        CREATE TRIGGER IF NOT EXISTS trg_session_events_no_update
        BEFORE UPDATE ON session_events
        BEGIN
            SELECT RAISE(ABORT, 'session_events is append-only');
        END
        """
    )
    conn.commit()


@contextmanager
def _connect(db_path: str | None = None) -> Iterator[sqlite3.Connection]:
    path = _db_path(db_path)
    conn = sqlite3.connect(path, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=5000")
        if path not in _initialized_paths:
            with _init_lock:
                if path not in _initialized_paths:
                    _ensure_schema(conn)
                    _initialized_paths.add(path)
        else:
            # 若数据库文件被外部重建/清理，确保表依然存在
            _ensure_schema(conn)
        yield conn
    finally:
        conn.close()


def _sanitize_payload(payload: dict[str, Any] | None) -> dict[str, Any]:
    """对事件载荷执行 PII 脱敏。"""
    if not payload:
        return {}
    sanitized = redact_value(dict(payload))
    return sanitized if isinstance(sanitized, dict) else {"value": sanitized}


def _row_to_event(row: sqlite3.Row) -> dict[str, Any]:
    raw_payload = row["payload"]
    try:
        parsed_payload = json.loads(raw_payload) if isinstance(raw_payload, str) else raw_payload
    except (TypeError, json.JSONDecodeError):
        parsed_payload = {"raw": str(raw_payload)}
    return {
        "event_id": row["event_id"],
        "parent_event_id": row["parent_event_id"],
        "session_id": row["session_id"],
        "turn_id": int(row["turn_id"] or 0),
        "type": row["type"],
        "payload": parsed_payload if isinstance(parsed_payload, dict) else {},
        "created_at": row["created_at"],
    }


def append_event(
    session_id: str,
    event_type: str,
    payload: dict[str, Any] | None = None,
    *,
    parent_event_id: str | None = None,
    turn_id: int = 0,
    event_id: str | None = None,
    created_at: str | None = None,
    db_path: str | None = None,
) -> dict[str, Any]:
    """向 session_events 追加一条不可变事件。"""
    if not session_id:
        raise ValueError("session_id 不能为空")
    if event_type not in VALID_EVENT_TYPES:
        raise ValueError(f"不支持的事件类型: {event_type}")

    eid = event_id or f"evt-{uuid.uuid4().hex[:16]}"
    ts = created_at or _now_iso()
    clean_payload = _sanitize_payload(payload)
    payload_json = json.dumps(clean_payload, ensure_ascii=False, default=str)

    with _connect(db_path) as conn:
        resolved_parent = parent_event_id
        if resolved_parent is None:
            last_row = conn.execute(
                """
                SELECT event_id FROM session_events
                WHERE session_id = ? AND branch_id = ?
                ORDER BY rowid DESC LIMIT 1
                """,
                (session_id, _MAIN_BRANCH_ID),
            ).fetchone()
            if last_row is not None:
                resolved_parent = last_row["event_id"]

        conn.execute(
            """
            INSERT INTO session_events (
                event_id, parent_event_id, session_id, branch_id, turn_id, type, payload, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                eid,
                resolved_parent,
                session_id,
                _MAIN_BRANCH_ID,
                int(turn_id or 0),
                event_type,
                payload_json,
                ts,
            ),
        )
        conn.commit()

    return {
        "event_id": eid,
        "parent_event_id": resolved_parent,
        "session_id": session_id,
        "turn_id": int(turn_id or 0),
        "type": event_type,
        "payload": clean_payload,
        "created_at": ts,
    }


def safe_append_event(
    session_id: str,
    event_type: str,
    payload: dict[str, Any] | None = None,
    *,
    parent_event_id: str | None = None,
    turn_id: int = 0,
    db_path: str | None = None,
) -> dict[str, Any] | None:
    """安全双写入口：关闭或异常时绝不阻断主流程。"""
    from backend.app.core.feature_flags import event_log_enabled

    if not session_id or not event_log_enabled():
        return None
    try:
        return append_event(
            session_id,
            event_type,
            payload,
            parent_event_id=parent_event_id,
            turn_id=turn_id,
            db_path=db_path,
        )
    except Exception as exc:
        logger.warning(
            "事件日志写入失败（已隔离，不影响主流程）session_id=%s type=%s error=%s",
            session_id,
            event_type,
            exc,
        )
        try:
            from backend.app.safety.audit import write_audit_record

            write_audit_record(
                {
                    "event": "event_log_write_failed",
                    "session_id": session_id,
                    "event_type": event_type,
                    "error": str(exc),
                }
            )
        except Exception:
            pass
        return None


def update_event(*_args: Any, **_kwargs: Any) -> None:
    """显式禁止修改单条事件。"""
    raise PermissionError("session_events 为 append-only 存储，禁止修改已有事件")


def delete_event(*_args: Any, **_kwargs: Any) -> None:
    """显式禁止删除单条事件。"""
    raise PermissionError("session_events 为 append-only 存储，禁止删除单条事件")


def list_events(
    session_id: str,
    *,
    db_path: str | None = None,
) -> list[dict[str, Any]]:
    """按插入顺序返回会话 main 事件链。"""
    with _connect(db_path) as conn:
        rows = conn.execute(
            """
            SELECT event_id, parent_event_id, session_id, turn_id, type, payload, created_at
            FROM session_events
            WHERE session_id = ? AND branch_id = ?
            ORDER BY rowid ASC
            """,
            (session_id, _MAIN_BRANCH_ID),
        ).fetchall()
        return [_row_to_event(r) for r in rows]


def get_event_tree(
    session_id: str, *, db_path: str | None = None
) -> dict[str, Any]:
    """返回会话 main 事件链及其父子关系。"""
    events = list_events(session_id, db_path=db_path)
    children_map: dict[str | None, list[str]] = {}
    for ev in events:
        children_map.setdefault(ev["parent_event_id"], []).append(ev["event_id"])

    nodes = [
        {**ev, "children": children_map.get(ev["event_id"], [])}
        for ev in events
    ]
    return {
        "session_id": session_id,
        "events": events,
        "nodes": nodes,
    }


def purge_expired_events(
    days: int | None = None,
    *,
    dry_run: bool = True,
    db_path: str | None = None,
) -> int:
    """按 DATA_RETENTION_DAYS 清理超过保留期的会话事件。"""
    cutoff = cutoff_iso(days)
    with _connect(db_path) as conn:
        row = conn.execute(
            "SELECT COUNT(*) AS cnt FROM session_events WHERE created_at < ?",
            (cutoff,),
        ).fetchone()
        count = int(row["cnt"] if row else 0)
        if dry_run or count == 0:
            return count

        conn.execute("DELETE FROM session_events WHERE created_at < ?", (cutoff,))
        conn.commit()
    return count


def delete_session_events(session_id: str) -> None:
    """仅在删除整个会话时清理其全部事件（含历史遗留分支数据）。"""
    with _connect() as conn:
        conn.execute("DELETE FROM session_events WHERE session_id = ?", (session_id,))
        has_legacy = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='session_branches'"
        ).fetchone()
        if has_legacy:
            conn.execute(
                "DELETE FROM session_branches WHERE session_id = ?", (session_id,)
            )
        conn.commit()


def record_completed_turn(values: dict) -> None:
    """单次写入图最终输出，避免嵌套 respond 重复记录或留下 critic 替换前的文本。"""
    sid = values.get("session_id")
    if not sid:
        return
    turn_id = values["turn_id"]
    final = values.get("final_result") or {}
    common = {
        "mode": values.get("entry_mode", "health_qa"),
        "status": final.get("status"),
        "pending_question": values.get("pending_question"),
        "final_result": final,
    }
    text = values.get("rendered_text", "")
    safe_append_event(sid, "assistant_message", {
        **common, "text": text, "suggested_replies": values.get("suggested_replies", []),
    }, turn_id=turn_id)
    safe_append_event(sid, "task_state", {
        **common, "rendered_text": text, "risk_flags": values.get("risk_flags", []),
    }, turn_id=turn_id)
