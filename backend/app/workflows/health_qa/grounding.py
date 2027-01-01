"""健康问答的参考资料与可点击追问。只信任本轮可核对的信息。"""

import re
from typing import Any

from backend.app.knowledge.keywords import extract_keywords

# 单独命中泛词（尤其是“传染”“感染”）无法判断病种。
_GENERIC = set(
    "传染 感染 预防 接触 传播 避免 注意 常见 症状 患者 情况 出现 医院 就医 就诊 "
    "急诊 指南 科普 建议 准备 需要 治疗 医生 疾病 风险 可能 严重 如果 可以".split()
)

# 虚词只用来排除跨词或无效窗口，不能当作主题证据。
_FUNCTION_CHARS = set(
    "的了是和与及或等就也都很会能要可应把被为以于而且但并所让使对从到中上下时后前内外间"
    "有无不但之如若需须该这那其"
)
# 各类科普都常见的动词、泛称和通用防护措施，重合不能说明采用了某一条资料。
_EVIDENCE_STOP = _GENERIC | set(
    "多为 引起 导致 造成 保持 减少 增加 防止 出现 可能 注意 建议 需要 情况 时间 持续 "
    "常见 包括 以及 或者 如果 可以 能够 应当 应该 进行 采取 使用 避免 及时 尽快 明显 "
    "严重 轻微 变化 观察 缓解 加重 治疗 药物 用药 症状 患者 人群 身体 生活 日常 习惯 "
    "健康 卫生 清洁 环境 室内 空气 流通 通风 换气 勤洗 洗手 消毒 休息 饮水 喝水 温水 "
    "饮食 清淡 营养 水分 补充 病毒 细菌 感染 传染 传播 物品 食物 水源 预防 防护 措施 "
    "方法 方式 途径 护理 禁忌 医院 医生".split()
)


def _is_stop_word(term: str) -> bool:
    return (
        len(term) == 2
        and term in _EVIDENCE_STOP
        and not (set(term) & _FUNCTION_CHARS)
    )


def _specific_bigrams(text: str) -> set[str]:
    """取正文里可当作主题证据的二字窗口，排除虚词、泛词和跨词碎片。"""
    result: set[str] = set()
    for run in re.findall(r"[一-鿿]+", text):
        for index in range(len(run) - 1):
            term = run[index : index + 2]
            if term in _EVIDENCE_STOP or set(term) & _FUNCTION_CHARS:
                continue
            # “病毒引起”里的“毒引”只是前后两个泛词拼出的碎片，单独重合不算采用。
            left = run[index - 1 : index + 1] if index > 0 else ""
            right = run[index + 1 : index + 3] if index + 3 <= len(run) else ""
            if _is_stop_word(left) or _is_stop_word(right):
                continue
            result.add(term)
    return result


def _shares_grounded_phrase(content: str, answer: str) -> bool:
    """正文需与资料共享含主题词的连续片段，几个泛词的零散重合不算。"""
    for term in _specific_bigrams(content):
        positions = []
        start = content.find(term)
        while start != -1:
            positions.append(start)
            start = content.find(term, start + 1)
        start = answer.find(term)
        while start != -1:
            for pos in positions:
                if pos > 0 and start > 0 and content[pos - 1] == answer[start - 1]:
                    return True
                if (
                    pos + 2 < len(content)
                    and start + 2 < len(answer)
                    and content[pos + 2] == answer[start + 2]
                ):
                    return True
            start = answer.find(term, start + 1)
    return False


# 口语病名与条目标题写法不一致时用于候选锚定，不放宽引用校验。
# “感冒”不映射到“流行性感冒”：普通感冒与流感是不同概念。
_TOPIC_ALIASES = {
    "流感": ("流行性感冒",),
    "拉肚子": ("腹泻",),
    "拉稀": ("腹泻",),
    "闹肚子": ("腹泻",),
    "发烧": ("发热",),
    "高烧": ("发热",),
    "疹子": ("皮疹",),
    "红疹": ("皮疹",),
    "肚子疼": ("腹痛",),
    "肚子痛": ("腹痛",),
    "胸口疼": ("胸痛",),
    "胸口痛": ("胸痛",),
    "心慌": ("心悸",),
    "头疼": ("头痛",),
    "天旋地转": ("眩晕",),
    "小便疼": ("尿痛",),
    "小便痛": ("尿痛",),
}


def guideline_candidates(
    hits: list[dict], message: str, facts: dict[str, Any]
) -> dict[str, dict]:
    """标题需要有主题锚点，或由知识库显式别名命中。正文为空时不生成引用。"""
    symptoms = facts.get("主要症状") or []
    if isinstance(symptoms, str):
        symptoms = [symptoms]
    terms = set(extract_keywords(message)) - _GENERIC
    for alias, canonical_terms in _TOPIC_ALIASES.items():
        if alias in message:
            terms.update(canonical_terms)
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
    return [
        hit for key, hit in candidates.items()
        if key in ids and _shares_grounded_phrase(hit["content"][:320], answer)
    ]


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
