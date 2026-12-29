"""仅在询问历史时，从当前会话的用户原话中选取有依据的片段。"""

import re
from heapq import nlargest

from backend.app.agent.memory_ref import is_memory_reference
from backend.app.context.budget import RECALL_ITEM_CHARS, RECALL_ITEMS
from backend.app.observability.redact import redact_text

_FIRST = re.compile(r"最早|最开始|一开始|第一(?:条|句|轮)")
_RECALL = re.compile(r"我(?:说过|提过|说的|提到的)|之前的|当时说|最早|最开始|一开始|第一[条句轮]")
_QUESTION = re.compile(r"[？?]|什么|哪里|几[点号天]|周几|哪|多久|多少|吗|回忆|复述|原话")
_FILLER = re.compile(
    r"你还记得|记得|刚才|刚刚|之前|前面|上次|先前|最早|最开始|一开始|第一[条句轮]|"
    r"什么时候|什么|哪里|哪天|几号|周几|几点|多久|怎么|哪些|哪个|多少|"
    r"提到|提过|说过|讲过|问过|当时|时间|消息|原话|内容|[我您你说的了是吗呢呀]"
)


def _terms(question: str) -> set[str]:
    parts = re.findall(r"[一-鿿]+|[a-z0-9]+", _FILLER.sub(" ", question.lower()))
    terms = set()
    for part in parts:
        if part.isascii():
            if len(part) >= 2:
                terms.add(part)
        else:
            terms.update(part[i:i + 2] for i in range(len(part) - 1))
    return terms


def _excerpt(text: str, position: int) -> str:
    if len(text) <= RECALL_ITEM_CHARS:
        return text
    width = RECALL_ITEM_CHARS - 2
    start = min(max(0, position - width // 2), len(text) - width)
    return ("…" if start else "") + text[start:start + width] + (
        "…" if start + width < len(text) else ""
    )


def recall_user_messages(question: str, history: list[dict], end: int, visible: set[str]) -> list[dict]:
    """按词面重合度、再按时间选取，输出按原顺序排列。没有依据时不补历史。"""
    first = _FIRST.search(question)
    if not (is_memory_reference(question) or (_RECALL.search(question) and _QUESTION.search(question))):
        return []
    terms = _terms(question[:300])
    if not terms and not first:
        return []

    def candidates():
        seen = set(visible)
        indices = range(end) if first else range(end - 1, -1, -1)
        for index in indices:
            item = history[index]
            if item.get("role") != "user" or item.get("mode", "health_qa") != "health_qa":
                continue
            text = str(item.get("text") or "").strip()
            if not text or is_memory_reference(text):
                continue
            lower = text.lower()
            hits = [term for term in terms if term in lower]
            if terms and not hits:
                continue
            # 先脱敏后截取，以免窗口边缘截断号码导致脱敏失效。
            text = redact_text(text)
            lower = text.lower()
            position = min((lower.find(t) for t in hits if t in lower), default=0)
            snippet = _excerpt(text, position)
            if text not in visible and snippet not in seen:
                seen.add(snippet)
                yield len(hits), index, snippet
            if first:
                break

    selected = nlargest(RECALL_ITEMS, candidates())
    return [
        {"message_index": i + 1, "text": text}
        for _, i, text in sorted(selected, key=lambda entry: entry[1])
    ]
