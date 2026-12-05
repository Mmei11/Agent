"""deep_search 多源检索并发执行器与证据提取。"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
import re

from backend.app.tools.catalog import DEFAULT_CATALOG
from backend.app.tools.external_summaries import (
    markdown_text,
    medlineplus_payload,
    summarize_clinicaltrials_record,
    summarize_clinicaltrials_search,
    summarize_openfda_label,
)
from backend.app.tools.registry import call_tool
from backend.app.workflows.deep_search.planner import SearchPlan

_PMID_RE = re.compile(r"\bPMID\s*[:：]?\s*(\d{6,9})\b", re.IGNORECASE)
_DOI_RE = re.compile(r"\b(10\.\d{4,9}/[^\s，。；、)）]+)")
_NCT_RE = re.compile(r"\b(NCT\d{8})\b", re.IGNORECASE)


@dataclass(frozen=True)
class EvidenceItem:
    """标准化后的单条检索证据。"""

    source: str
    title: str
    snippet: str
    identifiers: list[str]
    url: str = ""

    def to_dict(self) -> dict:
        return {
            "source": self.source,
            "title": self.title,
            "snippet": self.snippet,
            "identifiers": self.identifiers,
            "url": self.url,
        }


def _extract_pubmed_evidences(raw_text: str) -> list[EvidenceItem]:
    items: list[EvidenceItem] = []
    if not raw_text.strip():
        return items
    # 按编号条目或双换行拆出文献块
    blocks = re.split(r"\n(?=\d+\.\s+|###\s+)", raw_text.strip())
    for block in blocks[:4]:
        lines = [line.strip() for line in block.splitlines() if line.strip()]
        if not lines:
            continue
        title = re.sub(r"^(?:\d+\.\s+|###\s+)", "", lines[0]).strip("* ")
        pmids = [f"PMID:{m}" for m in _PMID_RE.findall(block)]
        dois = [f"DOI:{m}" for m in _DOI_RE.findall(block)]
        identifiers = [*dict.fromkeys([*pmids, *dois])]
        snippet = " ".join(lines[1:])[:360] if len(lines) > 1 else block[:360]
        if title or identifiers:
            items.append(
                EvidenceItem(
                    source="PubMed",
                    title=title or "PubMed 文献",
                    snippet=snippet,
                    identifiers=identifiers,
                )
            )
    return items


def _run_single_source(source: str, plan: SearchPlan) -> tuple[str, dict | None, list[EvidenceItem], str | None]:
    """执行单个数据源的检索并归一化证据，永不向外抛异常。"""
    if source == "guideline":
        if DEFAULT_CATALOG.get("guideline_retrieve") is None:
            return "guideline_retrieve", None, [], "guideline_retrieve 未注册"
        outcome = call_tool("guideline_retrieve", {"query": plan.chinese_query, "top_k": 3})
        if not outcome.ok or not isinstance(outcome.data, dict):
            return "guideline_retrieve", outcome.data if isinstance(outcome.data, dict) else None, [], outcome.error or "检索失败"
        evidences: list[EvidenceItem] = []
        for hit in outcome.data.get("hits") or []:
            src = hit.get("source") or {}
            evidences.append(
                EvidenceItem(
                    source=src.get("title") or "本地权威指南",
                    title=str(hit.get("title") or "指南条目"),
                    snippet=str(hit.get("content") or "")[:360],
                    identifiers=[],
                    url=str(src.get("url") or ""),
                )
            )
        return "guideline_retrieve", outcome.data, evidences, None

    if source == "pubmed":
        if plan.pmid and DEFAULT_CATALOG.get("pubmed_fetch_articles") is not None:
            outcome = call_tool("pubmed_fetch_articles", {"pmids": [plan.pmid], "includeMesh": False})
            tool_name = "pubmed_fetch_articles"
        elif DEFAULT_CATALOG.get("pubmed_search_articles") is not None:
            outcome = call_tool(
                "pubmed_search_articles",
                {"query": plan.english_query, "maxResults": 3, "summaryCount": 3},
            )
            tool_name = "pubmed_search_articles"
        else:
            return "pubmed_search_articles", None, [], "PubMed 工具未启用"

        if not outcome.ok:
            return tool_name, None, [], outcome.error or "PubMed 调用失败"
        text = markdown_text(outcome.data)
        return tool_name, outcome.data if isinstance(outcome.data, dict) else {"text": text}, _extract_pubmed_evidences(text), None

    if source == "clinicaltrials":
        if plan.nct_id and DEFAULT_CATALOG.get("clinicaltrials_get_study_record") is not None:
            outcome = call_tool("clinicaltrials_get_study_record", {"nctId": plan.nct_id})
            tool_name = "clinicaltrials_get_study_record"
            summary = summarize_clinicaltrials_record(outcome.data) if outcome.ok else ""
        elif DEFAULT_CATALOG.get("clinicaltrials_search_studies") is not None:
            outcome = call_tool(
                "clinicaltrials_search_studies",
                {"query": plan.english_query, "pageSize": 3},
            )
            tool_name = "clinicaltrials_search_studies"
            summary = summarize_clinicaltrials_search(outcome.data) if outcome.ok else ""
        else:
            return "clinicaltrials_search_studies", None, [], "ClinicalTrials 工具未启用"

        if not outcome.ok:
            return tool_name, None, [], outcome.error or "ClinicalTrials 调用失败"
        raw = markdown_text(outcome.data) or summary
        ncts = [f"NCT:{m.upper()}" for m in _NCT_RE.findall(raw)]
        evidences = (
            [
                EvidenceItem(
                    source="ClinicalTrials.gov",
                    title=f"临床试验检索（{plan.nct_id or plan.english_query}）",
                    snippet=(summary or raw)[:380],
                    identifiers=list(dict.fromkeys(ncts)),
                )
            ]
            if (summary or raw).strip()
            else []
        )
        return tool_name, outcome.data if isinstance(outcome.data, dict) else {"text": raw}, evidences, None

    if source == "medlineplus":
        if DEFAULT_CATALOG.get("medlineplus_search") is None:
            return "medlineplus_search", None, [], "MedlinePlus 工具未启用"
        outcome = call_tool("medlineplus_search", {"query": plan.english_query, "limit": 3})
        if not outcome.ok:
            return "medlineplus_search", None, [], outcome.error or "MedlinePlus 调用失败"
        payload = medlineplus_payload(outcome.data)
        evidences: list[EvidenceItem] = []
        for item in (payload.get("results") or payload.get("topics") or [])[:3]:
            if not isinstance(item, dict):
                continue
            evidences.append(
                EvidenceItem(
                    source="MedlinePlus",
                    title=str(item.get("title") or item.get("name") or "健康主题"),
                    snippet=str(item.get("summary") or item.get("snippet") or "")[:360],
                    identifiers=[],
                    url=str(item.get("url") or ""),
                )
            )
        return "medlineplus_search", outcome.data if isinstance(outcome.data, dict) else payload, evidences, None

    if source == "openfda":
        if DEFAULT_CATALOG.get("openfda_get_drug_label") is None:
            return "openfda_get_drug_label", None, [], "openFDA 工具未启用"
        drug_query = plan.drug_name or plan.english_query
        outcome = call_tool(
            "openfda_get_drug_label",
            {"search": f'generic_name:"{drug_query}"', "limit": 3},
        )
        if not outcome.ok:
            return "openfda_get_drug_label", None, [], outcome.error or "openFDA 调用失败"
        summary = summarize_openfda_label(outcome.data)
        evidences = (
            [
                EvidenceItem(
                    source="openFDA",
                    title=f"药品说明书摘要（{drug_query}）",
                    snippet=summary[:380],
                    identifiers=[],
                )
            ]
            if summary.strip()
            else []
        )
        return "openfda_get_drug_label", outcome.data if isinstance(outcome.data, dict) else {"text": summary}, evidences, None

    return source, None, [], f"未知源：{source}"


def execute_search(plan: SearchPlan) -> dict:
    """并发检索所有已规划数据源，汇总 tool_results、evidences 与失败源信息。"""
    tool_results: dict = {}
    evidences: list[EvidenceItem] = []
    failed_sources: dict[str, str] = {}

    if not plan.sources:
        return {"tool_results": tool_results, "evidences": evidences, "failed_sources": failed_sources}

    with ThreadPoolExecutor(max_workers=min(4, len(plan.sources))) as pool:
        futures = [pool.submit(_run_single_source, source, plan) for source in plan.sources]
        for fut in as_completed(futures):
            tool_name, data, items, err = fut.result()
            if data is not None:
                tool_results[tool_name] = data
            if items:
                evidences.extend(items)
            if err:
                failed_sources[tool_name] = err

    return {
        "tool_results": tool_results,
        "evidences": evidences,
        "failed_sources": failed_sources,
    }
