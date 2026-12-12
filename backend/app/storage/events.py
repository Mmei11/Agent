"""R4：append-only 事件日志与分支存储层。

设计原则：
1. 事件表 `session_events` 仅支持追加（append-only），禁止修改或删除单条事件（仅允许按保留期批量清理或删除整个会话）。
2. 所有写入在落盘前执行 PII 脱敏（复用 observability.redact）。
3. `EVENT_LOG_ENABLED=0` 时跳过写入；任何写入异常均捕获并记 warning/审计，绝不阻断问诊主流程。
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

MAIN_BRANCH_ID = "main"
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


def _main_branch_pk(session_id: str) -> str:
    """session_branches 主键为 branch_id，主干按 session_id 隔离。"""
    return f"{MAIN_BRANCH_ID}:{session_id}"


def _external_branch_id(session_id: str, stored_branch_id: str) -> str:
    if stored_branch_id == _main_branch_pk(session_id):
        return MAIN_BRANCH_ID
    return stored_branch_id


def _ensure_schema(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS session_events (
            event_id TEXT PRIMARY KEY,
            parent_event_id TEXT,
            session_id TEXT NOT NULL,
            branch_id TEXT NOT NULL,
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
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS session_branches (
            branch_id TEXT PRIMARY KEY,
            session_id TEXT NOT NULL,
            parent_event_id TEXT,
            title TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_session_branches_session
        ON session_branches(session_id, created_at)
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
        "branch_id": row["branch_id"],
        "turn_id": int(row["turn_id"] or 0),
        "type": row["type"],
        "payload": parsed_payload if isinstance(parsed_payload, dict) else {},
        "created_at": row["created_at"],
    }


def _ensure_main_branch(conn: sqlite3.Connection, session_id: str, created_at: str) -> None:
    conn.execute(
        """
        INSERT OR IGNORE INTO session_branches (branch_id, session_id, parent_event_id, title, created_at)
        VALUES (?, ?, NULL, ?, ?)
        """,
        (_main_branch_pk(session_id), session_id, "主干对话", created_at),
    )


def append_event(
    session_id: str,
    event_type: str,
    payload: dict[str, Any] | None = None,
    *,
    branch_id: str = MAIN_BRANCH_ID,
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

    target_branch = (branch_id or MAIN_BRANCH_ID).strip() or MAIN_BRANCH_ID
    eid = event_id or f"evt-{uuid.uuid4().hex[:16]}"
    ts = created_at or _now_iso()
    clean_payload = _sanitize_payload(payload)
    payload_json = json.dumps(clean_payload, ensure_ascii=False, default=str)

    with _connect(db_path) as conn:
        if target_branch == MAIN_BRANCH_ID:
            _ensure_main_branch(conn, session_id, ts)
        else:
            branch_row = conn.execute(
                "SELECT parent_event_id FROM session_branches WHERE branch_id = ? AND session_id = ?",
                (target_branch, session_id),
            ).fetchone()
            if branch_row is None:
                raise LookupError(f"分支不存在: {target_branch}")

        resolved_parent = parent_event_id
        if resolved_parent is None:
            last_row = conn.execute(
                """
                SELECT event_id FROM session_events
                WHERE session_id = ? AND branch_id = ?
                ORDER BY rowid DESC LIMIT 1
                """,
                (session_id, target_branch),
            ).fetchone()
            if last_row is not None:
                resolved_parent = last_row["event_id"]
            elif target_branch != MAIN_BRANCH_ID:
                branch_row = conn.execute(
                    "SELECT parent_event_id FROM session_branches WHERE branch_id = ? AND session_id = ?",
                    (target_branch, session_id),
                ).fetchone()
                if branch_row is not None:
                    resolved_parent = branch_row["parent_event_id"]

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
                target_branch,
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
        "branch_id": target_branch,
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
    branch_id: str = MAIN_BRANCH_ID,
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
            branch_id=branch_id,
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


def _ancestor_chain(
    events_by_id: dict[str, dict[str, Any]], start_event_id: str | None
) -> list[dict[str, Any]]:
    chain: list[dict[str, Any]] = []
    seen: set[str] = set()
    curr = start_event_id
    while curr and curr not in seen:
        seen.add(curr)
        ev = events_by_id.get(curr)
        if ev is None:
            break
        chain.append(ev)
        curr = ev.get("parent_event_id")
    chain.reverse()
    return chain


def list_events(
    session_id: str,
    *,
    branch_id: str | None = None,
    db_path: str | None = None,
) -> list[dict[str, Any]]:
    """查询会话事件。

    - branch_id 为 None：返回该会话全部事件（按插入顺序）。
    - branch_id 指定时：返回从根节点到该分支父节点的祖先链 + 该分支自身事件。
    """
    with _connect(db_path) as conn:
        rows = conn.execute(
            """
            SELECT event_id, parent_event_id, session_id, branch_id, turn_id, type, payload, created_at
            FROM session_events
            WHERE session_id = ?
            ORDER BY rowid ASC
            """,
            (session_id,),
        ).fetchall()
        all_events = [_row_to_event(r) for r in rows]

        if not branch_id:
            return all_events

        target_branch = branch_id.strip()
        if target_branch == MAIN_BRANCH_ID:
            return [ev for ev in all_events if ev["branch_id"] == MAIN_BRANCH_ID]

        branch_row = conn.execute(
            "SELECT parent_event_id FROM session_branches WHERE branch_id = ? AND session_id = ?",
            (target_branch, session_id),
        ).fetchone()
        if branch_row is None:
            return []

        events_by_id = {ev["event_id"]: ev for ev in all_events}
        ancestors = _ancestor_chain(events_by_id, branch_row["parent_event_id"])
        branch_events = [ev for ev in all_events if ev["branch_id"] == target_branch]
        seen_ids = {ev["event_id"] for ev in ancestors}
        return ancestors + [ev for ev in branch_events if ev["event_id"] not in seen_ids]


def list_branches(
    session_id: str, *, db_path: str | None = None
) -> list[dict[str, Any]]:
    """返回会话的所有分支列表。"""
    with _connect(db_path) as conn:
        branch_rows = conn.execute(
            """
            SELECT branch_id, session_id, parent_event_id, title, created_at
            FROM session_branches
            WHERE session_id = ?
            ORDER BY created_at ASC, rowid ASC
            """,
            (session_id,),
        ).fetchall()
        counts = dict(
            conn.execute(
                """
                SELECT branch_id, COUNT(*) AS cnt
                FROM session_events
                WHERE session_id = ?
                GROUP BY branch_id
                """,
                (session_id,),
            ).fetchall()
        )

    branches: list[dict[str, Any]] = []
    has_main = False
    for row in branch_rows:
        ext_id = _external_branch_id(session_id, row["branch_id"])
        if ext_id == MAIN_BRANCH_ID:
            has_main = True
        branches.append(
            {
                "branch_id": ext_id,
                "session_id": row["session_id"],
                "parent_event_id": row["parent_event_id"],
                "title": row["title"] or ("主干对话" if ext_id == MAIN_BRANCH_ID else ""),
                "created_at": row["created_at"],
                "event_count": int(counts.get(ext_id, 0)),
            }
        )

    if not has_main and counts.get(MAIN_BRANCH_ID, 0) > 0:
        branches.insert(
            0,
            {
                "branch_id": MAIN_BRANCH_ID,
                "session_id": session_id,
                "parent_event_id": None,
                "title": "主干对话",
                "created_at": "",
                "event_count": int(counts.get(MAIN_BRANCH_ID, 0)),
            },
        )
    return branches


def get_event_tree(
    session_id: str, *, db_path: str | None = None
) -> dict[str, Any]:
    """返回会话的完整事件树与分支元数据。"""
    events = list_events(session_id, db_path=db_path)
    branches = list_branches(session_id, db_path=db_path)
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
        "branches": branches,
    }


def replay_branch_events(
    session_id: str,
    branch_id: str = MAIN_BRANCH_ID,
    *,
    db_path: str | None = None,
) -> dict[str, Any]:
    """重放指定分支的事件链，还原状态摘要（含 pending_question 快照）。"""
    events = list_events(session_id, branch_id=branch_id, db_path=db_path)
    turn_id = 0
    mode = "health_qa"
    pending_question: dict[str, Any] | None = None
    final_result: dict[str, Any] = {}
    rendered_text = ""
    conversation: list[dict[str, Any]] = []
    risk_flags: list[str] = []
    tool_results: dict[str, Any] = {}
    hook_decisions: list[dict[str, Any]] = []

    for ev in events:
        turn_id = max(turn_id, int(ev.get("turn_id") or 0))
        ev_type = ev["type"]
        payload = ev.get("payload") or {}

        if ev_type == "user_message":
            if payload.get("mode"):
                mode = str(payload["mode"])
            conversation.append(
                {
                    "role": "user",
                    "text": str(payload.get("text") or ""),
                    "turn_id": ev["turn_id"],
                    "event_id": ev["event_id"],
                }
            )
            if "pending_question" in payload:
                pending_question = payload["pending_question"]
        elif ev_type == "tool_result":
            tool_name = str(payload.get("tool_name") or "")
            if tool_name:
                tool_results[tool_name] = {
                    "ok": bool(payload.get("ok", True)),
                    "error": payload.get("error"),
                }
        elif ev_type == "hook_decision":
            hook_decisions.append(dict(payload))
        elif ev_type == "assistant_message":
            if payload.get("mode"):
                mode = str(payload["mode"])
            text = str(payload.get("text") or "")
            rendered_text = text
            entry: dict[str, Any] = {
                "role": "agent",
                "text": text,
                "mode": mode,
                "turn_id": ev["turn_id"],
                "event_id": ev["event_id"],
            }
            if "pending_question" in payload:
                pending_question = payload["pending_question"]
                if pending_question:
                    entry["question"] = pending_question
            conversation.append(entry)
            if isinstance(payload.get("final_result"), dict) and payload["final_result"]:
                final_result = dict(payload["final_result"])
        elif ev_type == "task_state":
            if payload.get("mode"):
                mode = str(payload["mode"])
            if "pending_question" in payload:
                pending_question = payload["pending_question"]
            if isinstance(payload.get("final_result"), dict):
                final_result = dict(payload["final_result"])
            if isinstance(payload.get("risk_flags"), list):
                risk_flags = list(payload["risk_flags"])
            if payload.get("rendered_text"):
                rendered_text = str(payload["rendered_text"])

    return {
        "session_id": session_id,
        "branch_id": branch_id,
        "turn_id": turn_id,
        "entry_mode": mode,
        "pending_question": pending_question,
        "final_result": final_result,
        "rendered_text": rendered_text,
        "risk_flags": risk_flags,
        "tool_results": tool_results,
        "hook_decisions": hook_decisions,
        "conversation": conversation,
        "event_count": len(events),
        "last_event_id": events[-1]["event_id"] if events else None,
    }


def create_branch(
    session_id: str,
    parent_event_id: str,
    title: str = "",
    *,
    branch_id: str | None = None,
    db_path: str | None = None,
) -> dict[str, Any]:
    """从指定 parent_event_id 创建新分支，并返回分支详情与重放状态。"""
    if not session_id or not parent_event_id:
        raise ValueError("session_id 和 parent_event_id 不能为空")

    new_branch_id = (branch_id or f"br-{uuid.uuid4().hex[:12]}").strip()
    if new_branch_id == MAIN_BRANCH_ID:
        raise ValueError("不能将新分支命名为 main")

    ts = _now_iso()
    clean_title = (title or "").strip() or f"分支 {new_branch_id[-6:]}"

    with _connect(db_path) as conn:
        parent_row = conn.execute(
            "SELECT event_id, turn_id FROM session_events WHERE event_id = ? AND session_id = ?",
            (parent_event_id, session_id),
        ).fetchone()
        if parent_row is None:
            raise LookupError(f"父事件不存在: {parent_event_id}")

        conn.execute(
            """
            INSERT INTO session_branches (branch_id, session_id, parent_event_id, title, created_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (new_branch_id, session_id, parent_event_id, clean_title, ts),
        )
        conn.commit()

    replay_state = replay_branch_events(session_id, new_branch_id, db_path=db_path)
    return {
        "branch": {
            "branch_id": new_branch_id,
            "session_id": session_id,
            "parent_event_id": parent_event_id,
            "title": clean_title,
            "created_at": ts,
            "event_count": 0,
        },
        "replay_state": replay_state,
    }


def purge_expired_events(
    days: int | None = None,
    *,
    dry_run: bool = True,
    db_path: str | None = None,
) -> int:
    """按 DATA_RETENTION_DAYS 清理超过保留期的会话事件及分支元数据。"""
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
        # 活跃会话的旧分支即使不再有事件，也可能保留独立 checkpoint。
        # 保留映射，确保该分支仍可访问并在会话删除时一并清理。
        has_checkpoints = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='checkpoints'"
        ).fetchone()
        sql = """
            DELETE FROM session_branches
            WHERE created_at < ? AND NOT EXISTS (
                SELECT 1 FROM session_events e
                WHERE e.session_id = session_branches.session_id
                  AND e.branch_id = session_branches.branch_id
            )
        """
        if has_checkpoints:
            sql += """
                AND NOT EXISTS (
                    SELECT 1 FROM checkpoints c
                    WHERE c.thread_id = CASE
                        WHEN session_branches.parent_event_id IS NULL THEN session_branches.session_id
                        ELSE session_branches.session_id || ':' || session_branches.branch_id
                    END
                )
            """
        conn.execute(sql, (cutoff,))
        conn.commit()
    return count


def branch_exists(session_id: str, branch_id: str) -> bool:
    with _connect() as conn:
        return conn.execute(
            "SELECT 1 FROM session_branches WHERE session_id = ? AND branch_id = ? AND parent_event_id IS NOT NULL",
            (session_id, branch_id),
        ).fetchone() is not None


def delete_session_events(session_id: str) -> None:
    """仅在删除整个会话时清理其所有事件和分支。"""
    with _connect() as conn:
        conn.execute("DELETE FROM session_events WHERE session_id = ?", (session_id,))
        conn.execute("DELETE FROM session_branches WHERE session_id = ?", (session_id,))
        conn.commit()


def record_completed_turn(values: dict) -> None:
    """单次写入图最终输出，避免嵌套 respond 重复记录或留下 critic 替换前的文本。"""
    sid = values.get("session_id")
    if not sid:
        return
    target = dict(branch_id=values.get("branch_id") or "main", turn_id=values["turn_id"])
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
    }, **target)
    safe_append_event(sid, "task_state", {
        **common, "rendered_text": text, "risk_flags": values.get("risk_flags", []),
    }, **target)
