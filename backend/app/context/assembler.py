"""健康问答主回答与追问的上下文装配及预算控制。"""

from __future__ import annotations

from typing import Any

from backend.app.context.budget import (
    ANSWER_MEMORY_CHARS,
    ANSWER_MEMORY_ITEMS,
    ANSWER_RECENT_CHARS,
    ANSWER_RECENT_ITEM_CHARS,
    ANSWER_RECENT_ITEMS,
    REFERENCE_MEMORY_CHARS,
    REFERENCE_MEMORY_ITEMS,
    REFERENCE_RECENT_CHARS,
    REFERENCE_RECENT_ITEMS,
)
from backend.app.memory.recall import recall_user_messages
from backend.app.memory.session_memory import DETAIL_MAX_CHARS, memory_view
from backend.app.memory.summary import SUMMARY_MAX_CHARS


def trim_conversation(
    items: list[dict] | None,
    *,
    max_items: int = ANSWER_RECENT_ITEMS,
    max_chars: int = ANSWER_RECENT_CHARS,
) -> list[dict]:
    """从最近往前取，按条数和字符预算裁剪；保持原始顺序。"""
    kept: list[dict] = []
    total = 0

    for item in reversed(items or []):
        text = str(item.get("text", ""))
        if not text:
            continue
        if len(kept) >= max_items or total + len(text) > max_chars:
            break
        kept.append(item)
        total += len(text)

    kept.reverse()
    return kept


def assemble_health_history(
    question: str, conversation: list[dict] | None, session_memory: dict | None,
) -> dict:
    """只构建模型可见的历史切片，不修改 checkpoint 或把历史写入本轮事实。"""
    # intake 已追加本轮原话。带附件时，question 还可能在原话后拼接附件摘录。
    question = question.strip()
    history = conversation or []
    end = len(history)
    tail = history[-(ANSWER_RECENT_ITEMS + 1):]
    query = question
    if tail and tail[-1].get("role") == "user":
        last = str(tail[-1].get("text") or "").strip()
        if last == question or question.startswith(last + "\n\n"):
            tail = tail[:-1]
            end -= 1
            query = last

    recent = trim_conversation(
        [
            {
                "role": item["role"],
                "text": str(item.get("text") or "").strip()[:ANSWER_RECENT_ITEM_CHARS],
            }
            for item in tail[-ANSWER_RECENT_ITEMS:]
            if item.get("role") in {"user", "agent"}
        ]
    )

    # 同一条用户原话只计一次预算。助手复述不能代替用户证据。
    memory = session_memory or {}
    seen = {question[:DETAIL_MAX_CHARS]}
    seen.update(item["text"][:DETAIL_MAX_CHARS] for item in recent if item["role"] == "user")
    details = []
    for item in reversed(memory.get("details") or []):
        text = str(item.get("text") or "").strip()
        if text and text not in seen:
            details.append(item)
            seen.add(text)

    view = memory_view(
        {**memory, "details": details[::-1]},
        max_items=ANSWER_MEMORY_ITEMS,
        max_chars=ANSWER_MEMORY_CHARS,
        max_summary_chars=SUMMARY_MAX_CHARS,
    )
    if not view["recent_topic"] or view["recent_topic"] in seen:
        view.pop("recent_topic")
    context = {"session_memory": view, "recent_conversation": recent}
    visible = {item["text"] for item in recent if item["role"] == "user"}
    visible.update(item["text"] for item in view["details"])
    recalled = recall_user_messages(query, history, end, visible)
    if recalled:
        context["recalled_user_messages"] = recalled
    return context


def assemble_answer_context(state: Any) -> dict:
    """专门追问还需要上一轮结论，包括已触发的风险提示。"""
    return {
        "question": state.latest_user_message,
        "collected_facts": state.collected_facts,
        "final_result": state.final_result,
        **assemble_health_history(
            state.latest_user_message, state.conversation, state.session_memory,
        ),
    }


def assemble_reference_context(state: Any) -> dict:
    """intake / decision 的参考切片。

    只用来理解“刚才说的那个”指什么；抽取仍只认 latest_user_message。
    """
    return {
        "session_memory": memory_view(
            state.session_memory,
            max_items=REFERENCE_MEMORY_ITEMS,
            max_chars=REFERENCE_MEMORY_CHARS,
        ),
        "recent_conversation": trim_conversation(
            state.conversation,
            max_items=REFERENCE_RECENT_ITEMS,
            max_chars=REFERENCE_RECENT_CHARS,
        ),
    }
