"""deep_search WorkflowSpec 定义、注册与编排入口。"""

from __future__ import annotations

import time
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context

from backend.app.agent.state import ConsultationState
from backend.app.context.budget import (
    DEEP_SEARCH_EXTERNAL_LOOP_BUDGET_S,
    DEEP_SEARCH_EXTERNAL_TOOL_TIMEOUT_S,
    DEEP_SEARCH_TOOL_RESULT_CHARS,
    EVIDENCE_SNIPPET_CHARS,
    EXTERNAL_MCP_EVIDENCE_ITEMS,
)
from backend.app.core.contracts import Plan, RespondMessage, TurnContext, WorkflowSpec
from backend.app.core.hooks import HookBus
from backend.app.core.registry import DEFAULT_WORKFLOW_REGISTRY
from backend.app.core.respond import respond
from backend.app.llm.client import chat_with_tools, emit_thinking_event, fast_model, get_client
from backend.app.observability import current_trace
from backend.app.tools.contract import ToolResult
from backend.app.tools.registry import call_tool
from backend.app.workflows.deep_search.executor import execute_search
from backend.app.workflows.deep_search.hooks import deep_search_post_output_hooks
from backend.app.workflows.deep_search.planner import plan_search
from backend.app.workflows.deep_search.synthesizer import _source_tag, synthesize_brief

_TOOLS = frozenset(
    {
        "pubmed_search_articles",
        "pubmed_fetch_articles",
        "clinicaltrials_search_studies",
        "clinicaltrials_get_study_record",
        "medlineplus_search",
        "openfda_get_drug_label",
        "guideline_retrieve",
        "nmpa_drug_lookup",
        "clinical_lab_reference",
    }
)

# 这些工具已由 execute_search 的主检索链路调用；外部 MCP 循环只做补充检索。
_STANDARD_SOURCE_TOOL_PREFIXES = (
    "pubmed_",
    "clinicaltrials_",
    "medlineplus_",
    "openfda_",
)
_NON_SUPPLEMENTAL_EXTERNAL_TOOLS = frozenset(
    {"convert_time", "get_current_time", "get_time_ago"}
)


# HTTP 的读超时按单次 I/O 计，不能替代整轮墙钟预算。限制后台并发并丢弃迟到结果。
_SUPPLEMENT_POOL = ThreadPoolExecutor(max_workers=4, thread_name_prefix="search-supplement")


def _run_supplement(deadline: float, loop, *args, **kwargs):
    def bounded_llm(messages, **options):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("外部补充检索已超时")
        return chat_with_tools(
            messages, **options, timeout=remaining,
            client=get_client().with_options(max_retries=0),
        )

    future = _SUPPLEMENT_POOL.submit(
        copy_context().run, loop, *args, llm_caller=bounded_llm, **kwargs
    )
    try:
        return future.result(timeout=max(0, deadline - time.monotonic()))
    except TimeoutError:
        future.cancel()
        raise


def _supplemental_external_tools(catalog) -> set[str]:
    return {
        item.name
        for item in catalog.all()
        if item.scope == "external"
        and item.name not in _NON_SUPPLEMENTAL_EXTERNAL_TOOLS
        and not item.name.startswith(_STANDARD_SOURCE_TOOL_PREFIXES)
    }


def _render_deep_search_response(ctx: TurnContext, plan: Plan) -> RespondMessage:
    return RespondMessage(
        message_id=str(plan.meta.get("message_id") or ""),
        mode="deep_search",
        status="completed" if plan.meta.get("status") == "completed" else "need_more_info",
        text=str(plan.meta.get("rendered_text") or ""),
        blocks=list(plan.meta.get("blocks") or []),
        final_result=dict(plan.meta.get("final_result") or {}),
    )


DEEP_SEARCH_WORKFLOW = WorkflowSpec(
    name="deep_search",
    state_schema=ConsultationState,
    plan_schema=Plan,
    tools=_TOOLS,
    hooks=tuple(deep_search_post_output_hooks()),
    render_response=_render_deep_search_response,
)

DEFAULT_WORKFLOW_REGISTRY.register(DEEP_SEARCH_WORKFLOW)


def run_deep_search(state: ConsultationState) -> dict:
    """执行 plan -> multi-source search -> synthesize -> post_output hooks 全流程。"""
    started = time.monotonic()
    scope = current_trace()
    trace_id = scope.trace_id if scope else ""
    raw_query = (state.latest_user_message or "").strip()
    query = raw_query
    if state.attachments:
        from backend.app.files.extractor import extract_attachments, format_attachment_context

        docs = state.attachment_documents
        if docs is None:
            docs = extract_attachments(list(state.attachments))
        att_ctx = format_attachment_context([
            doc for doc in docs if doc.content_category == "medical"
        ])
        if att_ctx:
            query = f"{raw_query}\n\n{att_ctx}".strip()

    plan = plan_search(query)
    queries = [q for q in (plan.chinese_query, plan.english_query) if q]
    emit_thinking_event(
        {
            "stage": "searching",
            "queries": queries,
            "sources": list(plan.sources),
        }
    )

    search_output = execute_search(plan)
    all_evidences = list(search_output.get("evidences") or [])

    # 第 3 步：若挂载了外部 MCP 工具且处于真实模型模式，允许主模型自主补充检索外部证据
    import os
    from backend.app.core.feature_flags import native_tool_loop_enabled
    from backend.app.tools.catalog import DEFAULT_CATALOG

    supplement_status = "disabled"
    external_names = _supplemental_external_tools(DEFAULT_CATALOG)
    if (
        external_names
        and os.getenv("USE_MODEL", "0") == "1"
        and native_tool_loop_enabled()
    ):
        from backend.app.core.tool_loop import run_tool_loop
        from backend.app.workflows.deep_search.executor import EvidenceItem

        ext_spec = WorkflowSpec(name="deep_search_ext", tools=frozenset(external_names))
        ext_ctx = TurnContext(
            session_id=state.session_id,
            turn_id=state.turn_id,
            mode="deep_search",
            user_message=raw_query,
            state=state,
        )
        supplement_deadline = time.monotonic() + DEEP_SEARCH_EXTERNAL_LOOP_BUDGET_S

        def _bounded_supplemental_caller(tool_name: str, params: dict) -> ToolResult:
            remaining = supplement_deadline - time.monotonic()
            if remaining <= 0.2:
                return ToolResult(
                    ok=False,
                    name=tool_name,
                    error="外部补充检索超出时间预算",
                    error_kind="timeout",
                )
            return call_tool(
                tool_name,
                params,
                timeout_s=min(DEEP_SEARCH_EXTERNAL_TOOL_TIMEOUT_S, remaining),
                max_attempts=1,
            )

        try:
            loop_out = _run_supplement(
                supplement_deadline, run_tool_loop,
                ext_ctx,
                [
                    {
                        "role": "system",
                        "content": (
                            "你只负责判断是否需要调用外部 MCP 工具补充外部资料，"
                            "不要直接回答用户问题。需要时调用工具；"
                            "不需要时必须只回复：无需外部补充。"
                        ),
                    },
                    {"role": "user", "content": query},
                ],
                spec=ext_spec,
                include_external=True,
                external_names=external_names,
                max_rounds=2,
                model=fast_model(),
                max_tokens=256,
                temperature=0.0,
                tool_result_chars=DEEP_SEARCH_TOOL_RESULT_CHARS,
                finalize_on_max_rounds=False,
                caller=_bounded_supplemental_caller,
            )
            tool_results = dict(search_output.get("tool_results") or {})
            added_evidence = 0
            for outcome in loop_out.tool_outcomes:
                if added_evidence >= EXTERNAL_MCP_EVIDENCE_ITEMS:
                    break
                if not outcome.ok or not outcome.data:
                    continue
                tool_results[outcome.tool_name] = outcome.data
                snippet = str(outcome.data.get("text") or outcome.data)[:EVIDENCE_SNIPPET_CHARS]
                all_evidences.append(
                    EvidenceItem(
                        source="external_mcp",
                        title=f"外部 MCP 工具：{outcome.tool_name}",
                        snippet=snippet,
                        identifiers=(),
                    )
                )
                added_evidence += 1
            search_output = {
                **search_output,
                "evidences": all_evidences,
                "tool_results": tool_results,
            }
            supplement_status = "completed"
        except TimeoutError:
            supplement_status = "timeout"
        except Exception:
            supplement_status = "unavailable"
    emit_thinking_event(
        {
            "stage": "retrieved",
            "queries": queries,
            "retrieved_count": len(all_evidences),
            "retrieved_items": [
                {
                    "title": item.title,
                    "tag": _source_tag(item),
                    "source": item.source,
                }
                for item in all_evidences[:12]
            ],
        }
    )

    emit_thinking_event({"stage": "synthesizing"})
    brief = synthesize_brief(query, plan, search_output)
    brief["search_stats"] = {
        **(brief.get("search_stats") or {}),
        "duration_ms": round((time.monotonic() - started) * 1000),
    }

    probe_state = state.model_copy(
        update={"tool_results": dict(search_output.get("tool_results") or {})}
    )
    ctx = TurnContext(
        session_id=state.session_id,
        turn_id=state.turn_id,
        mode="deep_search",
        user_message=query,
        state=probe_state,
    )
    render_plan = Plan(
        action="respond",
        meta={
            "status": brief["status"],
            "rendered_text": brief["text"],
            "blocks": brief["blocks"],
            "final_result": {
                "task": "deep_search",
                "status": brief["status"],
                "title": "深度搜索",
                "summary": brief["text"],
                "blocks": brief["blocks"],
                "citations": brief["citations"],
                "search_stats": brief.get("search_stats") or {},
                "disposition": {"level": "", "department": ""},
                "limitations": "本系统不提供确诊、处方或用药建议，请咨询专业人员。",
                "attachments": list(state.attachments or []),
            },
        },
    )
    outcome = respond(
        ctx,
        render_plan,
        spec=DEEP_SEARCH_WORKFLOW,
        bus=HookBus(DEEP_SEARCH_WORKFLOW.hooks),
    )

    final_status = "completed" if outcome.message.status == "completed" else "need_more_info"
    if outcome.blocked:
        final_status = "need_more_info"

    task_result = {
        "task": "deep_search",
        "status": final_status,
        "title": "深度搜索",
        "summary": outcome.rendered_text,
        "blocks": [b if isinstance(b, dict) else b.model_dump() for b in outcome.message.blocks]
        or [{"type": "text", "content": outcome.rendered_text}],
        "citations": brief["citations"],
        "search_stats": brief.get("search_stats") or {},
        "disposition": {"level": "", "department": ""},
        "limitations": "本系统不提供确诊、处方或用药建议，请咨询专业人员。",
        "attachments": list(state.attachments or []),
    }

    return {
        "task_status": final_status,
        "task_result": task_result,
        "tool_results": search_output.get("tool_results") or {},
        "trace": [
            {
                "node": "deep_search",
                "supplement_status": supplement_status,
                "ok": not outcome.blocked and bool(brief["citations"]),
                "english_query": plan.english_query,
                "sources": list(plan.sources),
                "hits": len(brief["citations"]),
                "blocked": outcome.blocked,
                "trace_id": trace_id,
            }
        ],
    }
