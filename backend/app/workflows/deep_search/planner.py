"""deep_search 查询规划器：把用户自然语言问题拆解为多源检索计划。"""

from __future__ import annotations

import os
import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from backend.app.llm.client import LLMError, chat_structured, fast_model

SearchSource = Literal[
    "pubmed",
    "clinicaltrials",
    "medlineplus",
    "openfda",
    "guideline",
    "nmpa_drug",
    "lab_ref",
]

_PMID_RE = re.compile(r"\bPMID\s*[:：]?\s*(\d{6,9})\b", re.IGNORECASE)
_NCT_RE = re.compile(r"\b(NCT\d{8})\b", re.IGNORECASE)

_TERM_MAP = (
    ("偏头痛", "migraine"),
    ("头痛", "headache"),
    ("流行性感冒", "influenza"),
    ("流感", "influenza"),
    ("发热", "fever"),
    ("发烧", "fever"),
    ("咳嗽", "cough"),
    ("哮喘", "asthma"),
    ("肺炎", "pneumonia"),
    ("高血压", "hypertension"),
    ("糖尿病", "diabetes"),
    ("二甲双胍", "metformin"),
    ("阿司匹林", "aspirin"),
    ("布洛芬", "ibuprofen"),
    ("对乙酰氨基酚", "acetaminophen"),
    ("奥司他韦", "oseltamivir"),
    ("抑郁", "depression"),
    ("焦虑", "anxiety"),
    ("脑卒中", "stroke"),
    ("中风", "stroke"),
    ("胸痛", "chest pain"),
    ("腹痛", "abdominal pain"),
    ("腹泻", "diarrhea"),
    ("皮疹", "skin rash"),
    ("尿路感染", "urinary tract infection"),
    ("早餐", "healthy breakfast nutrition"),
    ("怎么吃", "healthy diet nutrition"),
    ("饮食", "healthy diet nutrition"),
    ("营养", "nutrition balanced diet"),
    ("失眠", "insomnia sleep hygiene"),
    ("睡眠", "sleep health"),
)


class SearchPlan(BaseModel):
    """deep_search 的结构化多源检索计划。"""

    model_config = ConfigDict(extra="forbid")

    english_query: str = Field(
        min_length=1,
        description="用于 PubMed / ClinicalTrials / MedlinePlus 的简明英文检索式",
    )
    chinese_query: str = Field(
        min_length=1,
        description="用于本地权威指南知识库的中文检索词",
    )
    sources: list[SearchSource] = Field(
        default_factory=lambda: ["pubmed", "medlineplus", "guideline"],
        description="需要查询的证据源列表",
    )
    pmid: str | None = Field(default=None, description="用户直接给出的 PMID")
    nct_id: str | None = Field(default=None, description="用户直接给出的 NCT 编号")
    drug_name: str | None = Field(default=None, description="涉及具体药品时的英文通用名")


def _rule_plan(user_message: str) -> SearchPlan:
    """无模型或模型失败时的确定性规则规划兜底。"""
    text = (user_message or "").strip()
    pmid_match = _PMID_RE.search(text)
    nct_match = _NCT_RE.search(text)

    en_terms: list[str] = []
    for zh, en in _TERM_MAP:
        if zh in text and en not in en_terms:
            en_terms.append(en)

    # 保留用户输入里原有的英文医学词
    ascii_tokens = re.findall(r"[A-Za-z][A-Za-z0-9-]{2,}", text)
    for token in ascii_tokens:
        low = token.lower()
        if low in {"pmid", "nct"}:
            continue
        if token not in en_terms:
            en_terms.append(token)

    english_query = " ".join(en_terms[:5]) or "medical clinical guideline"
    sources: list[SearchSource] = []
    if pmid_match or not nct_match:
        sources.append("pubmed")
    if nct_match or any(k in text.lower() for k in ("临床试验", "试验", "研究", "trial", "nct")):
        sources.append("clinicaltrials")
    if any(
        k in text.lower()
        for k in (
            "药", "说明书", "不良反应", "副作用", "禁忌", "otc",
            "布洛芬", "对乙酰氨基酚", "连花清瘟", "奥美拉唑", "蒙脱石",
            "氯雷他定", "西替利嗪", "氨溴索", "达喜", "二甲双胍",
            "氨氯地平", "阿托伐他汀", "阿司匹林",
        )
    ):
        sources.append("nmpa_drug")
    if any(
        k in text.lower()
        for k in (
            "化验", "检验", "指标", "参考范围", "正常值", "危急值", "偏高", "偏低",
            "血常规", "肝功能", "肾功能", "转氨酶", "血红蛋白", "白细胞", "血小板",
            "肌酐", "尿酸", "血钾", "血糖", "糖化", "胆固醇", "甘油三酯", "crp",
            "肌钙蛋白", "d-二聚体", "wbc", "hgb", "plt", "alt", "ast", "hba1c", "ldl",
        )
    ):
        sources.append("lab_ref")
    if any(k in text.lower() for k in ("药", "说明书", "不良反应", "召回", "fda", "metformin", "aspirin", "ibuprofen")):
        sources.append("openfda")
    sources.append("medlineplus")
    sources.append("guideline")

    # 去重保持顺序
    dedup_sources: list[SearchSource] = []
    for s in sources:
        if s not in dedup_sources:
            dedup_sources.append(s)

    drug_name = None
    for drug_zh, drug_en in (
        ("二甲双胍", "metformin"),
        ("阿司匹林", "aspirin"),
        ("布洛芬", "ibuprofen"),
        ("对乙酰氨基酚", "acetaminophen"),
        ("奥司他韦", "oseltamivir"),
    ):
        if drug_zh in text or drug_en in text.lower():
            drug_name = drug_en
            break

    return SearchPlan(
        english_query=english_query,
        chinese_query=text or english_query,
        sources=dedup_sources,
        pmid=pmid_match.group(1) if pmid_match else None,
        nct_id=nct_match.group(1).upper() if nct_match else None,
        drug_name=drug_name,
    )


def plan_search(user_message: str) -> SearchPlan:
    """规划多源深度检索方案：高频医学词直接走极速规则（<5ms），未知长尾词再调用 fast_model。"""
    fallback = _rule_plan(user_message)
    if fallback.pmid or fallback.nct_id:
        return fallback
    if os.getenv("USE_MODEL", "0") != "1":
        return fallback
    # 规则已命中明确医学英文检索式时，直接跳过规划模型调用以节省 ~2.5s 延迟
    if fallback.english_query != "medical clinical guideline":
        return fallback

    system_prompt = (
        "你是医学循证检索规划器。把用户问题转换为结构化多源检索计划：\n"
        "- english_query: 提炼 2-4 个精准英文 MeSH/临床关键词（不要整句翻译，最多 4 个词）。\n"
        "- chinese_query: 提炼中文核心主题词用于检索本地指南库。\n"
        "- sources: 从 pubmed / clinicaltrials / medlineplus / openfda / guideline / nmpa_drug / lab_ref 中选择 2-4 个最相关源"
        "（涉及国内药品/中成药说明书选 nmpa_drug；涉及化验单/检验指标数值参考选 lab_ref）。\n"
        "- drug_name: 若涉及具体药品，填英文通用名（如 metformin），否则 null。"
    )
    try:
        plan, _ = chat_structured(
            [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_message},
            ],
            SearchPlan,
            model=fast_model(),
            temperature=0.0,
        )
        if not plan.sources:
            plan.sources = fallback.sources
        return plan
    except (LLMError, Exception):
        return fallback
