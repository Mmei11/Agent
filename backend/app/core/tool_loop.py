"""core.tool_loop：模型原生多轮 Function Calling（ReAct）工具执行循环。

核心职责：
1. 把 ToolCatalog（含内部工具与外部 MCP 工具）导出为标准 tools Schema；
2. 循环调用 llm.client.chat_with_tools：
   - 若模型发起 tool_calls，经由 core.tool_executor.execute_tool 统一执行
     （自动复用 HookBus 安全门禁、参数校验、超时隔离与 R4 事件日志双写）；
   - 把执行结果包装为 role="tool" 消息喂回模型继续推理；
   - 直到模型给出最终文本，或达到 max_rounds 上限后强制收口。
"""

from __future__ import annotations

from dataclasses import dataclass, field
import json
import os
import re
from typing import Any, Callable

from backend.app.context.budget import TOOL_RESULT_CHARS
from backend.app.core.contracts import TurnContext, WorkflowSpec
from backend.app.core.feature_flags import native_tool_loop_enabled
from backend.app.core.hooks import HookBus
from backend.app.core.tool_executor import ToolExecOutcome, execute_tool
from backend.app.llm.client import LLMResult, ToolCallRequest, chat_with_tools
from backend.app.tools.catalog import DEFAULT_CATALOG, ToolCatalog
from backend.app.tools.contract import ToolResult

DEFAULT_MAX_TOOL_ROUNDS = 4
_DISCLAIMER_TAIL_RE = re.compile(
    r"(?:\n+---\s*)?\n*(?:>\s*)?\*{0,2}免责声明[:：]?\*{0,2}\s*以上信息仅供参考[^\n]*(?:\n(?:>\s*)?[^\n]+)*\s*$",
    re.MULTILINE,
)


def _strip_redundant_disclaimer(text: str) -> str:
    """去掉模型习惯性附在文末的免责声明套话块（前端底部已有统一展示）。"""
    return _DISCLAIMER_TAIL_RE.sub("", text or "").strip()


@dataclass
class ToolLoopResult:
    """一次多轮工具循环的完整结果。"""

    text: str
    rounds: int
    tool_outcomes: list[ToolExecOutcome] = field(default_factory=list)
    tool_results: dict[str, dict[str, Any]] = field(default_factory=dict)
    messages: list[dict[str, Any]] = field(default_factory=list)
    last_llm_result: LLMResult | None = None


def _serialize_tool_calls(calls: tuple[ToolCallRequest, ...]) -> list[dict[str, Any]]:
    return [
        {
            "id": call.id,
            "type": "function",
            "function": {
                "name": call.name,
                "arguments": json.dumps(call.arguments, ensure_ascii=False),
            },
        }
        for call in calls
    ]


def _fit_json_payload(payload: dict[str, Any], max_chars: int) -> str:
    """超长时仍返回合法 JSON，避免把结果在中途截成模型无法解析的碎片。"""
    text = json.dumps(payload, ensure_ascii=False, default=str)
    if len(text) <= max_chars:
        return text
    data = payload.get("data")
    if isinstance(data, dict) and isinstance(data.get("text"), str):
        raw_text = data["text"]
        lo, hi = 0, len(raw_text)
        best: str | None = None
        while lo <= hi:
            mid = (lo + hi) // 2
            candidate_payload = {
                **payload,
                "truncated": True,
                "data": {**data, "text": raw_text[:mid] + "…"},
            }
            candidate = json.dumps(candidate_payload, ensure_ascii=False, default=str)
            if len(candidate) <= max_chars:
                best = candidate
                lo = mid + 1
            else:
                hi = mid - 1
        if best is not None:
            return best
    preview = text[: max(0, max_chars - 80)]
    while True:
        candidate = json.dumps(
            {"ok": payload.get("ok"), "truncated": True, "preview": preview},
            ensure_ascii=False,
            default=str,
        )
        if len(candidate) <= max_chars or not preview:
            return candidate
        preview = preview[: max(0, len(preview) - max(8, len(candidate) - max_chars + 4))]


def _format_outcome_for_model(
    outcome: ToolExecOutcome, *, max_chars: int = TOOL_RESULT_CHARS
) -> str:
    """把工具执行结果归一化为精简 JSON 文本，控制长度避免撑爆上下文。"""
    if outcome.blocked:
        payload: dict[str, Any] = {
            "ok": False,
            "blocked": True,
            "reason": outcome.block_reason or "工具调用被安全规则拦截",
        }
    elif outcome.ok:
        payload = {"ok": True, "data": outcome.data}
    else:
        payload = {
            "ok": False,
            "error": outcome.error or "工具执行失败",
            "error_kind": outcome.error_kind,
        }
    return _fit_json_payload(payload, max_chars)


def run_tool_loop(
    ctx: TurnContext,
    messages: list[dict[str, Any]],
    *,
    spec: WorkflowSpec | None = None,
    bus: HookBus | None = None,
    catalog: ToolCatalog = DEFAULT_CATALOG,
    include_external: bool = False,
    external_names: Any = None,
    max_rounds: int = DEFAULT_MAX_TOOL_ROUNDS,
    model: str | None = None,
    max_tokens: int = 1000,
    temperature: float = 0.2,
    tool_result_chars: int = TOOL_RESULT_CHARS,
    finalize_on_max_rounds: bool = True,
    caller: Callable[[str, dict[str, Any]], ToolResult] | None = None,
    llm_caller: Callable[..., LLMResult] = chat_with_tools,
) -> ToolLoopResult:
    """执行多轮 Tool-Calling 循环，返回最终回答与全过程工具执行记录。"""
    allowed_names = spec.tools if (spec is not None and spec.tools) else None
    tools = catalog.openai_tools(
        allowed_names=allowed_names,
        include_external=include_external,
        external_names=external_names,
    )

    history: list[dict[str, Any]] = [dict(msg) for msg in messages]
    all_outcomes: list[ToolExecOutcome] = []
    tool_results_map: dict[str, dict[str, Any]] = {}
    last_llm: LLMResult | None = None
    rounds_used = 0

    for _ in range(max(1, max_rounds)):
        rounds_used += 1
        last_llm = llm_caller(
            history,
            tools=tools or None,
            tool_choice="auto" if tools else "none",
            model=model,
            max_tokens=max_tokens,
            temperature=temperature,
        )
        if not last_llm.tool_calls:
            return ToolLoopResult(
                text=_strip_redundant_disclaimer(last_llm.content or ""),
                rounds=rounds_used,
                tool_outcomes=all_outcomes,
                tool_results=tool_results_map,
                messages=history,
                last_llm_result=last_llm,
            )

        # 1. 把模型本轮发起的 tool_calls 原样记入 assistant 消息
        history.append(
            {
                "role": "assistant",
                "content": last_llm.content or "",
                "tool_calls": _serialize_tool_calls(last_llm.tool_calls),
            }
        )

        # 2. 逐个通过统一执行器执行工具，并把结果以 role="tool" 喂回给模型
        for index, call in enumerate(last_llm.tool_calls, start=1):
            outcome = execute_tool(
                ctx,
                call.name,
                call.arguments,
                spec=spec,
                bus=bus,
                catalog=catalog,
                caller=caller,
            )
            all_outcomes.append(outcome)
            result_key = (
                call.name
                if call.name not in tool_results_map
                else f"{call.name}#{rounds_used}_{index}"
            )
            tool_results_map[result_key] = {
                "ok": outcome.ok,
                "scope": outcome.scope,
                "args": outcome.tool_args,
                "data": outcome.data,
                "error": outcome.error,
                "blocked": outcome.blocked,
            }
            history.append(
                {
                    "role": "tool",
                    "tool_call_id": call.id,
                    "content": _format_outcome_for_model(
                        outcome, max_chars=tool_result_chars
                    ),
                }
            )

    if not finalize_on_max_rounds:
        return ToolLoopResult(
            text="",
            rounds=rounds_used,
            tool_outcomes=all_outcomes,
            tool_results=tool_results_map,
            messages=history,
            last_llm_result=last_llm,
        )

    # 3. 达到 max_rounds 轮上限仍在调工具：最后做一次不带 tools 的总结收口
    rounds_used += 1
    last_llm = llm_caller(
        history,
        tools=None,
        model=model,
        max_tokens=max_tokens,
        temperature=temperature,
    )
    return ToolLoopResult(
        text=_strip_redundant_disclaimer(last_llm.content or ""),
        rounds=rounds_used,
        tool_outcomes=all_outcomes,
        tool_results=tool_results_map,
        messages=history,
        last_llm_result=last_llm,
    )


def maybe_run_external_mcp_loop(
    state: Any,
    *,
    system_prompt: str,
    user_message: str | None = None,
    mode: str = "health_qa",
    max_rounds: int = 3,
    allowed_external_only: bool = False,
) -> ToolLoopResult | None:
    """在真实模型模式下检测外部 MCP 工具并按需触发多轮循环；未触发工具则返回 None。"""
    if os.getenv("USE_MODEL", "0") != "1" or not native_tool_loop_enabled():
        return None
    from backend.app.tools import catalog as catalog_mod

    active_catalog = catalog_mod.DEFAULT_CATALOG
    external_names = {
        item.name for item in active_catalog.all() if item.scope == "external"
    }
    if not external_names:
        return None

    message = (user_message if user_message is not None else getattr(state, "latest_user_message", "") or "").strip()
    if not message:
        return None

    spec = (
        WorkflowSpec(name=f"{mode}_ext", tools=frozenset(external_names))
        if allowed_external_only
        else None
    )
    ctx = TurnContext(
        session_id=str(getattr(state, "session_id", "") or ""),
        turn_id=int(getattr(state, "turn_id", 0) or 0),
        branch_id=str(getattr(state, "branch_id", "") or "main"),
        mode=mode,
        user_message=message,
        state=state,
    )
    enriched_prompt = (
        system_prompt.rstrip()
        + "\n（注意：直接给出核心解答即可，禁止在正文末尾输出“免责声明”引用块或“以上信息仅供参考”套话，页面底部已统一展示。）"
    )
    res = run_tool_loop(
        ctx,
        [
            {"role": "system", "content": enriched_prompt},
            {"role": "user", "content": message},
        ],
        spec=spec,
        catalog=active_catalog,
        include_external=True,
        max_rounds=max_rounds,
    )
    if not res.tool_outcomes or not res.text:
        return None
    return res
