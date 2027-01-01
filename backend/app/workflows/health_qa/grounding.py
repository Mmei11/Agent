"""健康问答的参考资料与可点击追问。只信任本轮可核对的信息。"""

import re
from typing import Any

from backend.app.knowledge.keywords import extract_keywords

# 单独命中泛词（尤其是“传染”“感染”）无法判断病种。
_GENERIC = set(
    "传染 感染 预防 接触 传播 避免 注意 常见 症状 患者 情况 出现 医院 就医 就诊 "
    "急诊 指南 科普 建议 准备 需要 治疗 医生 疾病 风险 可能 严重 如果 可以".split()
)


def guideline_candidates(
    hits: list[dict], message: str, facts: dict[str, Any]
) -> dict[str, dict]:
    """标题需要有主题锚点，或由知识库显式别名命中。正文为空时不生成引用。"""
    symptoms = facts.get("主要症状") or []
    if isinstance(symptoms, str):
        symptoms = [symptoms]
    terms = set(extract_keywords(message)) - _GENERIC
    # 简短的补充回答可能只有时长等信息，允许用已知主诉补全。
    if len(message.strip()) <= 8:
        terms.update(term for term in symptoms if isinstance(term, str) and len(term) >= 2)
    candidates = {}
    for hit in hits:
        if not (hit.get("content") or "").strip() or not (hit.get("source") or {}).get("title"):
            continue
        title = (hit.get("title") or "").split(" - ")[-1]
        if hit.get("matched_by") != "topic" and not any(term in title for term in terms):
            continue
        candidates[f"G{len(candidates) + 1}"] = hit
        if len(candidates) == 3:
            break
    return candidates


def evidence_context(candidates: dict[str, dict]) -> list[dict]:
    return [
        {"id": key, "title": hit["title"], "content": hit["content"][:320]}
        for key, hit in candidates.items()
    ]


def cited_guidelines(candidates: dict[str, dict], ids: list[str], answer: str) -> list[dict]:
    """只展示模型明确采用且正文有对应内容的候选，绝不采纳生成的链接。"""
    selected = []
    for key, hit in candidates.items():
        if key not in ids:
            continue
        # 分句取词，避免长文开头用完检索的关键词预算。
        terms = {
            term for part in re.split(r"[，。；、]", hit["content"][:320])
            for term in extract_keywords(part) if term not in _GENERIC
        }
        # “物品后”不能拆作“物品”和“品后”两次计数。
        matches = [term for term in terms if len(term) == 2 and term in answer]
        if any(b in answer.replace(a, " ") for a in matches for b in matches if a != b):
            selected.append(hit)
    return selected


_PREVENTION = re.compile(r"传染|防护|预防|防范|避免感染|防止感染|交叉感染")
_QUESTION = re.compile(
    r"^我(?:现在这种情况|这种情况|接下来|平时|日常|在家|在公司|在办公室|现在)?"
    r"(?:该|要|应|需|能|可以|怎么|怎样|如何|何时|什么时候|多久|想了解|想知道|是否)"
)
_PERSPECTIVE = re.compile(r"^(?:按|按照|根据|就|像|对|对于|以)?我")


def safe_follow_ups(prompts: list[str], message: str) -> list[str]:
    """按钮会原样发送。优先使用无病情前提的问题，避免点击后写入虚构事实。"""
    prevention = bool(_PREVENTION.search(message))
    defaults = (
        ["我在日常接触中该怎么做好防护？", "我需要留意哪些早期信号？"]
        if prevention else ["我接下来应该注意什么？", "我怎么判断是否需要就医？"]
    )
    result = []
    for raw in prompts:
        prompt = raw.strip()
        if not prompt:
            continue
        # 预防咨询仅允许直接提问，不让“如果我也…”等假设进入下一轮事实提取。
        direct = _QUESTION.match(prompt) and not re.search(r"[，,。；;]|我", prompt[1:])
        if prevention:
            # 与下一轮实际的规则抽取保持一致。局部导入避免 intake 的策略模块循环依赖。
            from backend.app.agent.intake import extract_facts

            if not direct or extract_facts(prompt) or re.search(r"缓解|加重|已经|又开始|不舒服", prompt):
                continue
        elif not direct:
            premise = re.split(r"[，,。；;]", prompt, maxsplit=1)[0]
            if "我" in prompt and premise not in message:
                continue
            if not _PERSPECTIVE.match(prompt):
                prompt = f"按我描述的情况，{prompt}"
        if prompt not in result:
            result.append(prompt)
    return list(dict.fromkeys([*result, *defaults]))[:2]
