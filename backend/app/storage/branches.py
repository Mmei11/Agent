"""在分叉点复制状态。每个分支只在自己的 LangGraph thread 上继续。"""

import threading

from backend.app.storage import events

_init_lock = threading.Lock()


def thread_id(session_id: str, branch_id: str = "main") -> str:
    # 历史主线保持原 key。禁止用合成的 thread_id 直接冒充外层会话。
    if ":" in session_id:
        raise LookupError("会话不存在")
    return session_id if branch_id == "main" else f"{session_id}:{branch_id}"


def _config(session_id: str, branch_id: str) -> dict:
    return {"configurable": {"thread_id": thread_id(session_id, branch_id)}}


def _fork_values(graph, session_id: str, branch_id: str) -> dict:
    chain = events.list_events(session_id, branch_id=branch_id)
    if not chain:
        raise LookupError("分支或分叉事件不存在")
    anchor = chain[-1]
    source = anchor["branch_id"]
    turn = anchor["turn_id"]
    completed = anchor["type"] in {"assistant_message", "task_state"}
    # 历史按逆序返回。不能直接复制父线程最新状态，也不能采用下一轮
    # 写入新输入但尚未递增 turn_id 的中间 checkpoint。
    tool_count = sum(
        ev["type"] == "tool_result" and ev["turn_id"] == turn and ev["branch_id"] == source
        for ev in chain
    )
    for snapshot in graph.get_state_history(_config(session_id, source)):
        values = snapshot.values
        if values.get("turn_id") != turn or values.get("branch_id", "main") != source:
            continue
        if completed:
            if not snapshot.next:
                return dict(values)
            continue
        # 用户消息取 intake 后的状态，工具事件最多包含已完成的调用。
        if snapshot.next == ("decision",) and 0 < values.get("tool_call_count", 0) <= tool_count:
            return dict(values)
        if snapshot.next in {("risk_check",), ("report",), ("drug",), ("deep_search",), ("attachment_answer",)}:
            return dict(values)

    # 旧版分支只有事件，没有独立 checkpoint。仅恢复可重放的内容，
    # 不从已混入其他分支的主线猜测缺失的事实、记忆或工具数据。
    replay = events.replay_branch_events(session_id, branch_id)
    return {key: replay[key] for key in (
        "conversation", "turn_id", "entry_mode", "pending_question",
        "final_result", "rendered_text", "risk_flags",
    )}


def config_for(graph, session_id: str, branch_id: str = "main") -> dict:
    config = _config(session_id, branch_id)
    if branch_id == "main":
        return config
    if not events.branch_exists(session_id, branch_id):
        raise LookupError("分支不存在")
    if graph.get_state(config).values:
        return config
    # 老会话可能同时收到恢复页面和继续对话请求，避免重复追加历史消息。
    with _init_lock:
        if graph.get_state(config).values:
            return config
        values = _fork_values(graph, session_id, branch_id)
        values.update(session_id=session_id, branch_id=branch_id)
        # 用终止节点落一个完整快照，不重跑工具、模型或历史事件。
        graph.update_state(config, values, as_node="task_output")
    return config


def delete_session(saver, session_id: str) -> None:
    thread_id(session_id)
    for branch in events.list_branches(session_id):
        if branch["branch_id"] != "main":
            saver.delete_thread(thread_id(session_id, branch["branch_id"]))
    saver.delete_thread(session_id)
    events.delete_session_events(session_id)
