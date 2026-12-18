"""report 报告解读分析器：指标提取、参考范围核查、危急值规则与结构化解读。"""

from __future__ import annotations

import os
import re

from pydantic import BaseModel, ConfigDict, Field

from backend.app.files.extractor import ExtractedDocument
from backend.app.safety.validators import checked_stream
from backend.app.llm.client import (
    LLMError,
    chat_stream,
    chat_structured,
    fast_model,
    get_stream_emitter,
)
from backend.app.tools.registry import call_tool

_LINE_INDICATOR_RE = re.compile(
    r"([A-Za-z0-9%\u4e00-\u9fff\-+（）()]{2,24})[\s:：]+([0-9]+(?:\.[0-9]+)?)\s*([A-Za-z/μ×\^0-9%⁹*]*)?"
)


class ReportIndicator(BaseModel):
    """单条化验指标提取结果。"""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, description="检验项目名称或缩写")
    value: float | None = Field(default=None, description="数值结果")
    raw_value: str = Field(default="", description="原始测量值字符串")
    unit: str = Field(default="", description="单位")


class ExtractedReport(BaseModel):
    """结构化报告抽取结果。"""

    model_config = ConfigDict(extra="forbid")

    indicators: list[ReportIndicator] = Field(default_factory=list)
    report_type: str = Field(default="临床检验报告", description="报告类型")


def _rule_extract_indicators(raw_text: str) -> ExtractedReport:
    indicators: list[ReportIndicator] = []
    seen: set[str] = set()
    for line in (raw_text or "").splitlines():
        line = line.strip()
        if not line:
            continue
        match = _LINE_INDICATOR_RE.search(line)
        if not match:
            continue
        name = match.group(1).strip("（）():： ")
        val_str = match.group(2)
        unit = (match.group(3) or "").strip()
        if name in seen or len(name) < 2:
            continue
        # 过滤常见非指标数字（如日期/编号）
        if any(skip in name for skip in ("日期", "年", "月", "日", "编号", "床号", "年龄")):
            continue
        seen.add(name)
        try:
            num_val = float(val_str)
        except ValueError:
            num_val = None
        indicators.append(
            ReportIndicator(name=name, value=num_val, raw_value=val_str, unit=unit)
        )
        if len(indicators) >= 20:
            break
    return ExtractedReport(indicators=indicators)


def extract_report_indicators(raw_text: str) -> ExtractedReport:
    """从 OCR/PDF/用户文字中提取结构化检验指标；USE_MODEL=1 时走结构化抽取，失败回退规则。"""
    fallback = _rule_extract_indicators(raw_text)
    if os.getenv("USE_MODEL", "0") != "1" or not raw_text.strip():
        return fallback

    system_prompt = (
        "你是检验报告信息提取器。请从提供的报告文本中提取检验项目名称（name）、"
        "数值（value，非数值可 null）、原始值字符串（raw_value）和单位（unit）。"
        "只提取文本中真实出现的指标，绝不补全或臆造未出现的项目。"
    )
    try:
        parsed, _ = chat_structured(
            [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": raw_text[:4000]},
            ],
            ExtractedReport,
            model=fast_model(),
            temperature=0.0,
        )
        return parsed if parsed.indicators else fallback
    except (LLMError, Exception):
        return fallback


def _format_value_display(ind: ReportIndicator, unit: str) -> str:
    raw = ind.raw_value.strip()
    if not raw and ind.value is not None:
        raw = str(ind.value)
    unit = (unit or "").strip()
    if not raw:
        return "未提供数值"
    if not unit or unit.lower() in raw.lower():
        return raw
    return f"{raw} {unit}"


def evaluate_indicators(indicators: list[ReportIndicator]) -> dict:
    """逐项调用 clinical_lab_reference 核查参考范围与危急值。"""
    evaluated: list[dict] = []
    critical_items: list[dict] = []
    abnormal_items: list[dict] = []
    tool_results: dict = {}

    for ind in indicators:
        payload: dict = {"query": ind.name, "top_k": 1}
        if ind.value is not None:
            payload["value"] = ind.value
        outcome = call_tool("clinical_lab_reference", payload)
        if outcome.ok and isinstance(outcome.data, dict) and outcome.data.get("hits"):
            hit = outcome.data["hits"][0]
            tool_results[f"lab:{hit['code']}"] = hit
            status = hit.get("evaluated_status") or "unknown"
            is_critical = bool(hit.get("is_critical"))
            record = {
                "name": ind.name,
                "matched_name": f"{hit['name']}（{hit['code']}）",
                "value_display": _format_value_display(
                    ind,
                    str(ind.unit or hit.get("unit", "")),
                ),
                "reference_range": hit.get("reference_range", ""),
                "status": status,
                "is_critical": is_critical,
                "meaning": (
                    hit.get("elevated_meaning", "")
                    if status in {"high", "critical_high"}
                    else hit.get("decreased_meaning", "")
                    if status in {"low", "critical_low"}
                    else "在成人常见参考范围内"
                ),
                "source": hit.get("source", "全国临床检验操作规程"),
            }
            evaluated.append(record)
            if is_critical:
                critical_items.append(record)
            elif status in {"high", "low"}:
                abnormal_items.append(record)
        else:
            evaluated.append(
                {
                    "name": ind.name,
                    "matched_name": ind.name,
                    "value_display": _format_value_display(
                        ind, str(ind.unit)
                    ),
                    "reference_range": "本地参考库暂未收录（请以化验单印刷参考区间为准）",
                    "status": "unmatched",
                    "is_critical": False,
                    "meaning": "",
                    "source": "",
                }
            )

    return {
        "evaluated": evaluated,
        "critical_items": critical_items,
        "abnormal_items": abnormal_items,
        "tool_results": tool_results,
    }


def _status_badge(status: str) -> str:
    return {
        "critical_high": "⚠️ 危急高值",
        "critical_low": "⚠️ 危急低值",
        "high": "↑ 偏高",
        "low": "↓ 偏低",
        "normal": "正常范围",
        "unmatched": "请对照原单参考范围",
    }.get(status, status)


def build_report_explanation(
    user_message: str,
    docs: list[ExtractedDocument],
    eval_result: dict,
) -> dict:
    """生成报告解读结构化响应；无有效指标时严格走 need_more_info 不硬解读。"""
    evaluated: list[dict] = eval_result["evaluated"]
    critical_items: list[dict] = eval_result["critical_items"]
    abnormal_items: list[dict] = eval_result["abnormal_items"]

    if not evaluated:
        reasons = [d.error for d in docs if d.error]
        reason_hint = f"（{'；'.join(reasons)}）" if reasons else ""
        names = "、".join(d.filename for d in docs) or "上传文件"
        text = (
            f"已收到 {names}，不过这次我**未能从中提取出清晰**的检验指标与数值{reason_hint}。"
            "先别着急，为了不误读，麻烦重新上传光线充足、文字清晰的正面报告照片（或 PDF 电子报告），"
            "也可以直接把关键指标名称和数值发给我（例如：`谷丙转氨酶 120 U/L`）。"
        )
        blocks = [
            {"type": "list", "title": "已接收文件", "content": names},
            {"type": "warning", "content": text},
        ]
        return {
            "status": "need_more_info",
            "disposition": "need_more_info",
            "text": text,
            "blocks": blocks,
        }

    item_lines = [
        f"{item['matched_name']}：{item['value_display']}（{_status_badge(item['status'])}）｜参考：{item['reference_range']}"
        for item in evaluated
    ]

    # 规则汇总兜底正文
    rule_parts: list[str] = []
    if critical_items:
        crit_names = "、".join(f"{c['matched_name']}（{c['value_display']}）" for c in critical_items)
        rule_parts.append(
            f"**紧急提示**：报告中的 **{crit_names}** 已达到危急值范围，请**立即前往医院急诊科**，或马上联系开单医生复核处理。"
        )
    elif abnormal_items:
        abn_names = "、".join(f"{a['matched_name']}（{_status_badge(a['status'])}）" for a in abnormal_items)
        rule_parts.append(
            f"这次共核对 {len(evaluated)} 项指标，其中 **{abn_names}** 超出了常见参考区间。"
            "单次结果会受采血状态、作息和近期用药等因素影响，建议带上原报告和近期用药情况，到相应门诊请医生结合症状判断。"
        )
    else:
        rule_parts.append(
            f"这次共核对 {len(evaluated)} 项指标，已收录项目均在成人常见参考区间内。"
            "检查结果仍需结合您的实际感受，最终以接诊医生评估为准。"
        )

    for item in [*critical_items, *abnormal_items]:
        if item.get("meaning"):
            rule_parts.append(f"- **{item['matched_name']}（{item['value_display']}）**：{item['meaning']}")

    rule_text = "\n\n".join(rule_parts)
    final_text = rule_text

    if os.getenv("USE_MODEL", "0") == "1":
        context_lines = "\n".join(
            f"- {item['matched_name']} | 实测: {item['value_display']} | 状态: {_status_badge(item['status'])} | 参考: {item['reference_range']} | 说明: {item['meaning']}"
            for item in evaluated
        )
        system_prompt = (
            "你是严谨、平和、友好的临床检验报告解读助手。"
            "你的任务是根据提供的指标核对结果，用清楚、通俗的话说明这次结果意味着什么、接下来怎么做，同时守住医学边界。\n"
            "硬性规则：\n"
            "1. 如果存在危急值，必须在第一段开头醒目提醒“立即前往急诊科或联系主诊医生”，危急提示必须是最醒目的第一信息。\n"
            "2. 严格使用提供的参考范围与说明，**不要补充未在结果中出现的外部参考范围、数值或疾病**。\n"
            "3. **严禁下确诊结论、严禁开具处方药或具体剂量**，不推荐具体药物，不保证“肯定没事”。\n"
            "4. 语气自然、克制、专业，像医生在门诊正常沟通：可以有一句简短回应，但不要肉麻、不要刻意煽情、不要揣测用户没有表达的心理活动（如“看到报告心里打鼓”“全是正常范围反而更不踏实”），不要用“我陪你一项一项看”这类过度安慰的话。"
            "不要机械拆成三段模板，不要使用 `###` 标题或“核心异常解读 / 常见可能原因 / 就医与复查建议”等固定栏目名；用 2–4 个自然段即可，确需列行动项时最多用 2–3 条 `- ` 短要点。\n"
            "5. 严禁使用任何 emoji 符号，不使用过度亲昵或夸张的称呼。\n"
            "6. 重点解释偏高/偏低项的常见原因及就医前准备，语言简洁清晰（250-450字）。"
        )
        try:
            res = chat_stream(
                [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": f"用户补充说明：{user_message or '无'}\n\n核对结果：\n{context_lines}"},
                ],
                model=fast_model(),
                on_delta=checked_stream(get_stream_emitter()),
                max_tokens=700,
                temperature=0.2,
                timeout=30.0,
                prompt_name="report_interpret",
                prompt_version="v3",
            )
            if (res.content or "").strip():
                final_text = res.content.strip()
        except (LLMError, Exception):
            pass

    blocks: list[dict] = []
    if critical_items:
        crit_str = "、".join(f"{c['matched_name']} {c['value_display']}" for c in critical_items)
        blocks.append(
            {
                "type": "warning",
                "title": "危急值提醒 · 请立即前往急诊",
                "content": f"报告中的 {crit_str} 已达到危急值范围，先别耽搁，请立即前往医院急诊或马上联系开单医生复核处理。",
            }
        )
    blocks.append({"type": "assessment", "title": "报告解读要点", "content": final_text})
    blocks.append({"type": "list", "title": "指标核对明细", "items": item_lines})
    blocks.append(
        {
            "type": "warning",
            "title": "解读边界提示",
            "content": "检验结果受采血状态、医院检测方法学及个体差异影响，本解读仅供就医参考，不替代医师当面诊断。",
        }
    )

    return {
        "status": "completed",
        "disposition": "urgent" if critical_items else "routine",
        "text": final_text,
        "blocks": blocks,
    }
