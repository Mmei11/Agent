"""中文权威医疗辅助工具：国产药品说明书查询与临床检验指标参考范围/危急值核查。

同时注册到 DEFAULT_CATALOG 与 mcp_server，供 deep_search、report、drug
工作流及外部 MCP 客户端统一调用。
"""

from __future__ import annotations

import functools
import json
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from backend.app.tools.contract import ToolSpec

_KNOWLEDGE_DIR = Path(__file__).resolve().parents[1] / "knowledge"


class NmpaDrugLookupParams(BaseModel):
    model_config = ConfigDict(extra="forbid")

    query: str = Field(min_length=1, max_length=120, description="药品通用名、商品名或关键词")
    top_k: int = Field(default=3, ge=1, le=8)


class ClinicalLabRefParams(BaseModel):
    model_config = ConfigDict(extra="forbid")

    query: str = Field(min_length=1, max_length=120, description="检验指标名称、缩写或套餐（如 WBC/ALT/血常规）")
    value: float | None = Field(default=None, description="可选实测数值，用于判定高低与危急值")
    top_k: int = Field(default=3, ge=1, le=8)


@functools.lru_cache(maxsize=1)
def _load_drugs() -> list[dict]:
    path = _KNOWLEDGE_DIR / "nmpa_drugs.json"
    return json.loads(path.read_text(encoding="utf-8"))


@functools.lru_cache(maxsize=1)
def _load_lab_refs() -> list[dict]:
    path = _KNOWLEDGE_DIR / "clinical_lab_refs.json"
    return json.loads(path.read_text(encoding="utf-8"))


def _score_text_match(query: str, primary: list[str], secondary: list[str]) -> float:
    q = query.strip().lower()
    if not q:
        return 0.0

    for item in primary:
        low = item.lower()
        if q == low:
            return 1.0
        if low in q or q in low:
            return 0.85

    for item in secondary:
        low = item.lower()
        if q == low:
            return 0.8
        if low in q or q in low:
            return 0.65

    # 二元组兜底匹配
    if len(q) >= 2:
        joined = " ".join([*primary, *secondary]).lower()
        bigrams = [q[i : i + 2] for i in range(len(q) - 1) if q[i : i + 2].strip()]
        if bigrams:
            hits = sum(1 for bg in bigrams if bg in joined)
            ratio = hits / len(bigrams)
            if ratio >= 0.45:
                return 0.4 * ratio + 0.1
    return 0.0


def nmpa_drug_lookup(params: NmpaDrugLookupParams) -> dict:
    """查询国产常见 OTC 与慢病药品中文说明书摘要（不含个体化剂量指令）。"""
    scored: list[tuple[float, dict]] = []
    for item in _load_drugs():
        primary = [item["generic_name"], *(item.get("brand_names") or [])]
        secondary = [item.get("indications") or ""]
        score = _score_text_match(params.query, primary, secondary)
        if score >= 0.35:
            scored.append((score, item))

    scored.sort(key=lambda pair: pair[0], reverse=True)
    hits = [pair[1] for pair in scored[: params.top_k]]
    return {"no_match": not hits, "hits": hits}


def _evaluate_lab_value(
    item: dict, value: float
) -> Literal["critical_low", "critical_high", "low", "high", "normal"]:
    crit_low = item.get("critical_low")
    crit_high = item.get("critical_high")
    ref_low = item.get("ref_low")
    ref_high = item.get("ref_high")

    if crit_low is not None and value <= float(crit_low):
        return "critical_low"
    if crit_high is not None and value >= float(crit_high):
        return "critical_high"
    if ref_low is not None and value < float(ref_low):
        return "low"
    if ref_high is not None and value > float(ref_high):
        return "high"
    return "normal"


def clinical_lab_reference(params: ClinicalLabRefParams) -> dict:
    """查询国内临床检验指标参考范围与危急值规则。"""
    scored: list[tuple[float, dict]] = []
    for item in _load_lab_refs():
        primary = [item["code"], item["name"], *(item.get("aliases") or [])]
        secondary = [item.get("panel") or ""]
        score = _score_text_match(params.query, primary, secondary)
        if score >= 0.35:
            entry = dict(item)
            if params.value is not None:
                status = _evaluate_lab_value(item, params.value)
                entry["evaluated_value"] = params.value
                entry["evaluated_status"] = status
                entry["is_critical"] = status in {"critical_low", "critical_high"}
            scored.append((score, entry))

    scored.sort(key=lambda pair: pair[0], reverse=True)
    hits = [pair[1] for pair in scored[: params.top_k]]
    return {"no_match": not hits, "hits": hits}


def summarize_nmpa_drug(data: dict) -> str:
    hits = data.get("hits") or []
    if not hits:
        return "未查到匹配的国产药品中文说明书。"
    parts = [
        f"{h['generic_name']}（{h.get('otc_category', '')}）：{h.get('indications', '')[:60]}"
        for h in hits[:3]
    ]
    return "；".join(parts)


def summarize_lab_ref(data: dict) -> str:
    hits = data.get("hits") or []
    if not hits:
        return "未查到匹配的检验指标参考范围。"
    parts = [
        f"{h['name']}({h['code']}): {h['reference_range']}"
        for h in hits[:3]
    ]
    return "；".join(parts)


MEDICAL_ZH_TOOL_SPECS = {
    "nmpa_drug_lookup": ToolSpec(
        name="nmpa_drug_lookup",
        description="查询国产常见 OTC 与慢病药品中文说明书摘要（适应症、禁忌、慎用与不良反应）。",
        params_model=NmpaDrugLookupParams,
        handler=nmpa_drug_lookup,
        timeout_s=3.0,
        empty_result_mode="fail-open",
        risk_class="read_only",
        scope="internal",
        activation="on_request",
        summarize=summarize_nmpa_drug,
    ),
    "clinical_lab_reference": ToolSpec(
        name="clinical_lab_reference",
        description="查询国内常用检验指标（血常规、肝肾功能、血糖血脂、心肌标志物）参考范围与危急值阈值。",
        params_model=ClinicalLabRefParams,
        handler=clinical_lab_reference,
        timeout_s=3.0,
        empty_result_mode="fail-open",
        risk_class="read_only",
        scope="internal",
        activation="on_request",
        summarize=summarize_lab_ref,
    ),
}
