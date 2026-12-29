"""Phase B：长会话滚动摘要。

只摘要“最近窗口之外”的旧对话，避免把最近几轮又压成摘要。
模型失败时保留旧摘要。首次失败用抽取式兜底，摘录不全时不推进游标。
"""

from __future__ import annotations

from typing import Callable

from backend.app.context.budget import ANSWER_RECENT_ITEMS

# 最近窗口之外累计多少条才触发一次摘要。
SUMMARY_TRIGGER_ITEMS = 12
# 积压时每轮最多补两个常规批次，不向摘要模型发送附件、卡片等旁路数据。
SUMMARY_BATCH_ITEMS = 2 * SUMMARY_TRIGGER_ITEMS
SUMMARY_ITEM_CHARS = 500
# 摘要正文上限，和 SessionSummary.max_length 保持一致。
SUMMARY_MAX_CHARS = 300
# 压缩只允许写这些摘要键；事实、风险、结论等固定字段不由此处触碰。
SUMMARY_UPDATE_KEYS = frozenset(
    {"summary", "summary_upto_index", "summary_turns", "summary_source"}
)

Summarizer = Callable[[str, list[dict]], str]


def _apply_summary_update(result: dict, updates: dict) -> dict:
    """只把白名单里的摘要键写回，防止压缩结果覆盖其他记忆字段。"""
    for key, value in updates.items():
        if key in SUMMARY_UPDATE_KEYS:
            result[key] = value
    return result


def should_rollup(
    memory: dict | None,
    conversation_len: int,
    *,
    recent_items: int = ANSWER_RECENT_ITEMS,
) -> bool:
    """最近窗口之外是否已经积累了足够多的未摘要内容。"""
    end = max(0, conversation_len - recent_items)
    upto = int((memory or {}).get("summary_upto_index") or 0)
    return end - upto >= SUMMARY_TRIGGER_ITEMS


def _extractive_text(turns: list[dict]) -> str:
    """模型不可用时的抽取式兜底，保留角色和原话。"""
    parts = []
    for item in turns:
        text = str(item.get("text", "")).strip()
        if not text:
            continue
        role = "用户" if item.get("role") == "user" else "助手"
        parts.append(f"{role}：{text}")
    return "；".join(parts)


def fallback_summary(turns: list[dict]) -> str:
    return _extractive_text(turns)[:SUMMARY_MAX_CHARS]


def rollup_memory(
    memory: dict | None,
    conversation: list[dict] | None,
    *,
    summarizer: Summarizer | None = None,
) -> dict:
    """按需把旧对话合并进摘要；不触发时原样返回。"""
    result = dict(memory or {})
    conversation = conversation or []

    if not should_rollup(result, len(conversation)):
        return result

    upto = int(result.get("summary_upto_index") or 0)
    end = min(len(conversation) - ANSWER_RECENT_ITEMS, upto + SUMMARY_BATCH_ITEMS)
    turns = []
    for item in conversation[upto:end]:
        text = str(item.get("text") or "")
        if len(text) > SUMMARY_ITEM_CHARS:
            half = SUMMARY_ITEM_CHARS // 2
            text = text[:half] + "…" + text[-(half - 1):]
        turns.append({"role": item.get("role", ""), "text": text})

    previous = str(result.get("summary") or "")[:SUMMARY_MAX_CHARS]
    try:
        if summarizer is None:
            from backend.app.memory.summary_llm import summarize

            summary = summarize(previous, turns)
        else:
            summary = summarizer(previous, turns)
        summary = str(summary or "").strip()[:SUMMARY_MAX_CHARS]
        if not summary:
            raise ValueError("摘要为空")
    except Exception:
        # 模型失败：有旧摘要就保留、游标不动，下一轮重试。
        # 没有旧摘要时用抽取式兜底，至少不让长会话完全失去上下文。
        if not previous:
            fallback = _extractive_text(turns)
            if fallback:
                # 摘录被截断时不能把未展示的消息标成已摘要。下轮重试同一段。
                complete = len(fallback) <= SUMMARY_MAX_CHARS
                _apply_summary_update(
                    result,
                    {
                        "summary": fallback[:SUMMARY_MAX_CHARS],
                        "summary_upto_index": end if complete else upto,
                        "summary_source": "fallback",
                    },
                )
        return result

    return _apply_summary_update(
        result,
        {
            "summary": summary,
            "summary_upto_index": end,
            "summary_turns": len(turns),
            "summary_source": "model",
        },
    )
