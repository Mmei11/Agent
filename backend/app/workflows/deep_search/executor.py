"""deep_search 多源检索并发执行器与证据提取（含 HTML/噪声清洗与并发超时保护）。"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeoutError
from dataclasses import dataclass
import html
import re

from backend.app.context.budget import EVIDENCE_SNIPPET_CHARS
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

_PMID_RE = re.compile(r"\bPMID\s*[:：]?\*{0,2}\s*(\d{6,9})\b", re.IGNORECASE)
_DOI_RE = re.compile(r"\b(10\.\d{4,9}/[^\s，。；、)）\"'\\]+)")
_NCT_RE = re.compile(r"\b(NCT\d{8})\b", re.IGNORECASE)

_HTML_TAG_RE = re.compile(r"<[^>]+>")
_EMPTY_CITE_RE = re.compile(r"(?:\[\d+\]\s*\[\s*\]|\[\s*\])")
_MD_HEADING_PREFIX_RE = re.compile(r"^#{1,6}\s*")
_IGNORE_PUBMED_TITLES = {
    "pubmed search results",
    "summaries",
    "search results",
    "results",
    "abstract",
}
_SEARCH_TIMEOUT_S = 12.0


def clean_evidence_text(text: str) -> str:
    """清洗外部与本地文献中的 HTML 标签、Markdown 井号与空引用角标噪声。"""
    if not text:
        return ""
    cleaned = html.unescape(str(text))
    cleaned = _HTML_TAG_RE.sub("", cleaned)
    cleaned = _EMPTY_CITE_RE.sub("", cleaned)
    cleaned = re.sub(r"[,，]\s*(?=[。：:;；])", "", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned


def clean_evidence_title(title: str) -> str:
    """规范化资料标题，去除 Markdown 井号、HTML 标签与冗余前后缀。"""
    cleaned = clean_evidence_text(title)
    cleaned = _MD_HEADING_PREFIX_RE.sub("", cleaned).strip("* ：:")
    return cleaned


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

    # 编号条目优先；标题格式仅以同级文章标题分隔。摘要、方法等章节保留在原文中。
    sections = {"abstract", "methods", "results", "conclusions", "conclusion",
                "background", "introduction", "discussion", "references", "summary"}
    boundaries = list(re.finditer(r"(?m)^\d+\.[ \t]+\S", raw_text))
    if not boundaries:
        headings = [
            match for match in re.finditer(r"(?m)^(#{2,6})[ \t]+(.+)$", raw_text)
            if clean_evidence_title(match[2]).strip("* ").lower()
            not in _IGNORE_PUBMED_TITLES | sections
        ]
        if headings:
            level = len(headings[0][1])
            boundaries = [match for match in headings if len(match[1]) == level]
    starts = [match.start() for match in boundaries] or [0]
    blocks = (raw_text[start:end] for start, end in zip(starts, starts[1:] + [len(raw_text)]))
    for block in blocks:
        lines = [line.strip() for line in block.splitlines() if line.strip()]
        if not lines:
            continue
        first_line = re.sub(r"^(?:\d+\.\s+|#{1,6}\s+)", "", lines[0]).strip("* ")
        title = clean_evidence_title(first_line)
        if not title or title.lower() in _IGNORE_PUBMED_TITLES:
            continue

        pmids = [f"PMID:{m}" for m in _PMID_RE.findall(block)]
        dois = [f"DOI:{m}" for m in _DOI_RE.findall(block)]
        identifiers = [*dict.fromkeys([*pmids, *dois])]
        body = " ".join(lines[1:]) if len(lines) > 1 else block
        snippet = clean_evidence_text(body)[:EVIDENCE_SNIPPET_CHARS]
        items.append(
            EvidenceItem(
                source="PubMed",
                title=title,
                snippet=snippet,
                identifiers=identifiers,
            )
        )
        if len(items) >= 5:
            break
    return items


def _run_single_source(
    source: str, plan: SearchPlan
) -> tuple[str, dict | None, list[EvidenceItem], str | None]:
    """执行单个数据源的检索并归一化证据，永不向外抛异常。"""
    if source == "guideline":
        if DEFAULT_CATALOG.get("guideline_retrieve") is None:
            return "guideline_retrieve", None, [], "guideline_retrieve 未注册"
        outcome = call_tool("guideline_retrieve", {"query": plan.chinese_query, "top_k": 3})
        if not outcome.ok or not isinstance(outcome.data, dict):
            return (
                "guideline_retrieve",
                outcome.data if isinstance(outcome.data, dict) else None,
                [],
                outcome.error or "检索失败",
            )
        evidences: list[EvidenceItem] = []
        for hit in outcome.data.get("hits") or []:
            # 过滤掉纯二元组擦边误召回的低相关性指南（如 0.35 分的无关条目）
            score = hit.get("score")
            if score is not None and float(score) < 0.55:
                continue
            src = hit.get("source") or {}
            raw_title = str(hit.get("title") or "指南条目")
            # 去掉长标题前缀中的 "1 章节 - " 重复层级，保留清晰可读部分
            short_title = raw_title.split(" - ")[-1] if " - " in raw_title else raw_title
            evidences.append(
                EvidenceItem(
                    source=clean_evidence_title(src.get("title") or "本地权威指南"),
                    title=clean_evidence_title(short_title),
                    snippet=clean_evidence_text(str(hit.get("content") or ""))[:EVIDENCE_SNIPPET_CHARS],
                    identifiers=[],
                    url=str(src.get("url") or ""),
                )
            )
        return "guideline_retrieve", outcome.data, evidences, None

    if source == "pubmed":
        if plan.pmid and DEFAULT_CATALOG.get("pubmed_fetch_articles") is not None:
            outcome = call_tool(
                "pubmed_fetch_articles", {"pmids": [plan.pmid], "includeMesh": False}
            )
            tool_name = "pubmed_fetch_articles"
        elif DEFAULT_CATALOG.get("pubmed_search_articles") is not None:
            outcome = call_tool(
                "pubmed_search_articles",
                {"query": plan.english_query, "maxResults": 5, "summaryCount": 5},
            )
            tool_name = "pubmed_search_articles"
        else:
            return "pubmed_search_articles", None, [], "PubMed 工具未启用"

        if not outcome.ok:
            return tool_name, None, [], outcome.error or "PubMed 调用失败"
        text = markdown_text(outcome.data)
        return (
            tool_name,
            outcome.data if isinstance(outcome.data, dict) else {"text": text},
            _extract_pubmed_evidences(text),
            None,
        )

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
        clean_sum = clean_evidence_text(summary or raw)
        evidences = (
            [
                EvidenceItem(
                    source="ClinicalTrials.gov",
                    title=f"临床试验进展（{plan.nct_id or plan.english_query}）",
                    snippet=clean_sum[:EVIDENCE_SNIPPET_CHARS],
                    identifiers=list(dict.fromkeys(ncts))[:4],
                )
            ]
            if clean_sum
            else []
        )
        return (
            tool_name,
            outcome.data if isinstance(outcome.data, dict) else {"text": raw},
            evidences,
            None,
        )

    if source == "medlineplus":
        if DEFAULT_CATALOG.get("medlineplus_search") is None:
            return "medlineplus_search", None, [], "MedlinePlus 工具未启用"
        query = plan.english_query
        outcome = call_tool("medlineplus_search", {"query": query, "limit": 5})
        payload = medlineplus_payload(outcome.data) if outcome.ok else {}
        if outcome.ok and not (payload.get("results") or payload.get("topics")):
            short_query = " ".join(query.split()[:3])
            if short_query and short_query != query:
                retry = call_tool("medlineplus_search", {"query": short_query, "limit": 5})
                if retry.ok:
                    outcome = retry
                    payload = medlineplus_payload(retry.data)
        if not outcome.ok:
            return "medlineplus_search", None, [], outcome.error or "MedlinePlus 调用失败"
        evidences: list[EvidenceItem] = []
        for item in (payload.get("results") or payload.get("topics") or [])[:3]:
            if not isinstance(item, dict):
                continue
            title = clean_evidence_title(item.get("title") or item.get("name") or "健康主题")
            snippet = clean_evidence_text(item.get("summary") or item.get("snippet") or "")[:EVIDENCE_SNIPPET_CHARS]
            if title:
                evidences.append(
                    EvidenceItem(
                        source="MedlinePlus",
                        title=title,
                        snippet=snippet,
                        identifiers=[],
                        url=str(item.get("url") or ""),
                    )
                )
        return (
            "medlineplus_search",
            outcome.data if isinstance(outcome.data, dict) else payload,
            evidences,
            None,
        )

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
        summary = clean_evidence_text(summarize_openfda_label(outcome.data))
        evidences = (
            [
                EvidenceItem(
                    source="openFDA",
                    title=f"FDA 药品说明书摘要（{drug_query}）",
                    snippet=summary[:EVIDENCE_SNIPPET_CHARS],
                    identifiers=[],
                )
            ]
            if summary
            else []
        )
        return (
            "openfda_get_drug_label",
            outcome.data if isinstance(outcome.data, dict) else {"text": summary},
            evidences,
            None,
        )

    if source == "nmpa_drug":
        if DEFAULT_CATALOG.get("nmpa_drug_lookup") is None:
            return "nmpa_drug_lookup", None, [], "nmpa_drug_lookup 未注册"
        outcome = call_tool("nmpa_drug_lookup", {"query": plan.chinese_query, "top_k": 3})
        if not outcome.ok or not isinstance(outcome.data, dict):
            return (
                "nmpa_drug_lookup",
                outcome.data if isinstance(outcome.data, dict) else None,
                [],
                outcome.error or "国产药品说明书查询失败",
            )
        evidences: list[EvidenceItem] = []
        for hit in outcome.data.get("hits") or []:
            snippet = (
                f"[{hit.get('otc_category', '')}] 适应症：{hit.get('indications', '')} "
                f"注意事项：{hit.get('warnings', '')} 禁忌：{hit.get('contraindications', '')}"
            ).strip()
            evidences.append(
                EvidenceItem(
                    source=str(hit.get("source") or "国家药品监督管理局（NMPA）"),
                    title=f"{hit['generic_name']}（{'/'.join(hit.get('brand_names') or [])}）"
                    if hit.get("brand_names")
                    else str(hit["generic_name"]),
                    snippet=clean_evidence_text(snippet)[:EVIDENCE_SNIPPET_CHARS],
                    identifiers=[],
                )
            )
        return "nmpa_drug_lookup", outcome.data, evidences, None

    if source == "lab_ref":
        if DEFAULT_CATALOG.get("clinical_lab_reference") is None:
            return "clinical_lab_reference", None, [], "clinical_lab_reference 未注册"
        outcome = call_tool("clinical_lab_reference", {"query": plan.chinese_query, "top_k": 3})
        if not outcome.ok or not isinstance(outcome.data, dict):
            return (
                "clinical_lab_reference",
                outcome.data if isinstance(outcome.data, dict) else None,
                [],
                outcome.error or "检验指标参考查询失败",
            )
        evidences: list[EvidenceItem] = []
        for hit in outcome.data.get("hits") or []:
            snippet = (
                f"参考范围：{hit.get('reference_range', '')}；"
                f"偏高常见提示：{hit.get('elevated_meaning', '')} "
                f"偏低常见提示：{hit.get('decreased_meaning', '')}"
            ).strip()
            evidences.append(
                EvidenceItem(
                    source=str(hit.get("source") or "全国临床检验操作规程"),
                    title=f"{hit['name']}（{hit['code']} · {hit.get('panel', '')}）",
                    snippet=clean_evidence_text(snippet)[:EVIDENCE_SNIPPET_CHARS],
                    identifiers=[],
                )
            )
        return "clinical_lab_reference", outcome.data, evidences, None

    return source, None, [], f"未知源：{source}"


def execute_search(plan: SearchPlan) -> dict:
    """并发检索所有已规划数据源（总等待上限 12s），汇总 tool_results、evidences 与失败源。"""
    tool_results: dict = {}
    evidences: list[EvidenceItem] = []
    failed_sources: dict[str, str] = {}

    if not plan.sources:
        return {"tool_results": tool_results, "evidences": evidences, "failed_sources": failed_sources}

    pool = ThreadPoolExecutor(max_workers=min(8, len(plan.sources)))
    futures = {pool.submit(_run_single_source, source, plan): source for source in plan.sources}
    try:
        from concurrent.futures import as_completed

        for fut in as_completed(futures, timeout=_SEARCH_TIMEOUT_S):
            try:
                tool_name, data, items, err = fut.result()
                if data is not None:
                    tool_results[tool_name] = data
                if items:
                    evidences.extend(items)
                if err:
                    failed_sources[tool_name] = err
            except Exception as exc:
                src = futures[fut]
                failed_sources[src] = str(exc)
    except FuturesTimeoutError:
        for fut, src in futures.items():
            if not fut.done():
                failed_sources[src] = "检索超时"
    finally:
        pool.shutdown(wait=False, cancel_futures=True)

    return {
        "tool_results": tool_results,
        "evidences": evidences,
        "failed_sources": failed_sources,
    }
