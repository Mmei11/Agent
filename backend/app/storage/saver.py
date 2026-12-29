"""Day 13：SqliteSaver 工厂。提供创建和获取 checkpointer 的方法。案例均为虚构。"""

import logging
import os
import sqlite3

from langgraph.checkpoint.sqlite import SqliteSaver


logger = logging.getLogger(__name__)

DEFAULT_DB_PATH = "consultations.sqlite"  # 默认 SQLite 文件路径，已被 .gitignore 忽略


def get_saver(db_path: str | None = None):
    """返回 SqliteSaver 上下文管理器。

    使用方式：
        with get_saver() as saver:
            app = build_graph(checkpointer=saver)
            app.invoke(input, config=...)

    db_path 为 None 时用默认路径；也可传自定义路径。
    SQLite 文件被 .gitignore 忽略（*.sqlite）。
    """
    path = db_path or os.getenv("CONSULTATION_DB_PATH", DEFAULT_DB_PATH)
    return SqliteSaver.from_conn_string(path)


def create_saver(db_path: str | None = None) -> SqliteSaver:
    """创建一个独占连接的 saver，供每个工作线程各持一份。

    WHY 不用共享连接：SqliteSaver 内部有一把 threading.Lock，所有线程的
    checkpoint 读写都会排在这把锁上。每线程一个连接可以保留 SQLite 自己的
    读并发（WAL 下读不阻塞写），写仍然由数据库串行化。

    busy_timeout 让并发写在锁冲突时等待而不是立刻抛 database is locked。
    """
    path = db_path or os.getenv("CONSULTATION_DB_PATH", DEFAULT_DB_PATH)
    conn = sqlite3.connect(path, check_same_thread=False)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=5000")
    conn.execute("PRAGMA synchronous=NORMAL")
    return SqliteSaver(conn)


def compact_completed_turn(saver: SqliteSaver, session_id: str) -> None:
    """仅在主图正常返回、仍持有本会话写锁时调用。保留最近两份自包含快照。

    当前图的持久化通道均为完整值。如将来引入 DeltaChannel，需另行保留它的祖先链。
    事件、历史消息和其他线程的写入均独立于此处的过期快照。
    """
    if not session_id or ":" in session_id:
        return
    try:
        with saver.cursor(transaction=False) as cur, saver.conn:
            row = cur.execute(
                "SELECT checkpoint_id FROM checkpoints "
                "WHERE thread_id=? AND checkpoint_ns='' "
                "ORDER BY checkpoint_id DESC LIMIT 1 OFFSET 1",
                (session_id,),
            ).fetchone()
            if row is None:
                return
            cutoff = row[0]
            for table in ("writes", "checkpoints"):
                cur.execute(
                    f"DELETE FROM {table} WHERE thread_id=? AND checkpoint_ns='' "
                    "AND checkpoint_id < ?",
                    (session_id, cutoff),
                )
            cur.execute(
                "UPDATE checkpoints SET parent_checkpoint_id=NULL "
                "WHERE thread_id=? AND checkpoint_ns='' AND checkpoint_id=? "
                "AND parent_checkpoint_id IS NOT NULL",
                (session_id, cutoff),
            )
    except sqlite3.Error:
        # 旧快照回收失败可在下轮重试，不能让客户端重复提交已经完成的消息。
        logger.warning("本轮未能回收旧检查点", exc_info=True)


def delete_session_threads(saver: SqliteSaver, session_id: str) -> None:
    """同时清理旧版 session_id:branch_id，即使分支索引已经被删除。"""
    if not session_id or ":" in session_id:
        raise ValueError("无效的会话 ID")
    # 二进制排序下，冒号与分号相邻。范围查询可走 thread_id 索引，
    # 也不会把 '_'、'%' 解释成通配符。
    keys = (session_id, session_id + ":", session_id + ";")
    with saver.cursor(transaction=False) as cur, saver.conn:
        for table in ("checkpoints", "writes"):
            cur.execute(
                f"DELETE FROM {table} WHERE thread_id = ? "
                "OR (thread_id >= ? AND thread_id < ?)",
                keys,
            )
