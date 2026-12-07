"""四入口 Phase 1：入口分派与任务输出。

健康问答继续走原图；深度搜索复用现有外部工具；报告/药盒本轮只做
文件接收与路由骨架，OCR/识别放到下一阶段。
"""

from __future__ import annotations

from backend.app.agent.general import is_guideline_question
from backend.app.agent.opening import (
    answer_guideline,
    answer_health_topic,
    answer_research,
)
from backend.app.agent.state import ConsultationState
from backend.app.core.contracts import Plan, TurnContext
from backend.app.core.hooks import HookBus
from backend.app.core.respond import respond, workflow_core_enabled
from backend.app.core.safety_hooks import task_post_output_hooks
from backend.app.observability import current_trace

VALID_MODES = {"health_qa", "deep_search", "report", "drug"}


def _task_result(
    mode: str,
    status: str,
    title: str,
    summary: str,
    *,
    blocks: list | None = None,
    attachments: list | None = None,
) -> dict:
    return {
        "task": mode,
        "status": status,
        "title": title,
        "summary": summary,
        "blocks": blocks or [{"type": "text", "content": summary}],
        "citations": [],
        "disposition": {"level": "", "department": ""},
        "limitations": "本系统不提供确诊、处方或用药建议，请咨询专业人员。",
        "attachments": attachments or [],
    }


def _attachment_names(attachments: list) -> str:
    names = [str(item.get("filename") or item.get("kind") or "文件") for item in attachments]
    return "、".join(names)


def entry_route(state: ConsultationState) -> dict:
    """校验入口模式与附件；健康问答不写 trace，保持既有测试行为。"""
    mode = state.entry_mode or "health_qa"
    if mode not in VALID_MODES:
        mode = "health_qa"
    attachments = list(state.attachments or [])

    if mode == "health_qa":
        # 清掉上一个非健康问答任务的状态，避免 task_status 让本轮误走 task_output。
        return {"entry_mode": mode, "task_status": "", "task_result": {}}

    # 切换到非健康问答模式时清空 health_qa 遗留的 pending_question。
    text = state.latest_user_message.strip()
    scope = current_trace()
    trace_id = scope.trace_id if scope else ""

    if mode == "deep_search":
        if not text:
            return {
                "entry_mode": mode,
                "task_status": "need_more_info",
                "task_result": _task_result(
                    mode, "need_more_info", "深度搜索", "请输入要检索的医学问题。"
                ),
                "trace": [{"node": "entry_route", "mode": mode, "ok": False, "trace_id": trace_id}],
            }
        return {
            "entry_mode": mode,
            "task_status": "running",
            "conversation": [
                {
                    "role": "user",
                    "text": text,
                    "mode": mode,
                    "attachments": attachments,
                }
            ],
            "trace": [{"node": "entry_route", "mode": mode, "ok": True, "trace_id": trace_id}],
        }

    # report / drug：已有会话上下文（例如二次确认“确认，是这款药”或续轮追问）或 drug 手动输入药名时直接放行
    has_prior_context = bool(
        (state.task_result or {}).get("pending_candidate")
        or (state.task_result or {}).get("attachments")
        or any(
            item.get("mode") == mode and item.get("attachments")
            for item in (state.conversation or [])
        )
    )
    if not attachments:
        if has_prior_context or (mode == "drug" and text):
            return {
                "entry_mode": mode,
                "task_status": "running",
                "conversation": [
                    {
                        "role": "user",
                        "text": text,
                        "mode": mode,
                        "attachments": [],
                    }
                ],
                "trace": [{"node": "entry_route", "mode": mode, "ok": True, "trace_id": trace_id}],
            }
        label = "报告解读" if mode == "report" else "药盒识别"
        return {
            "entry_mode": mode,
            "task_status": "need_more_info",
            "task_result": _task_result(
                mode, "need_more_info", label, "请先上传图片或 PDF 文件。"
            ),
            "conversation": [
                {"role": "user", "text": text or f"请{label}", "mode": mode}
            ],
            "trace": [{"node": "entry_route", "mode": mode, "ok": False, "trace_id": trace_id}],
        }

    kinds = [str(item.get("kind") or "") for item in attachments]
    if mode == "report":
        pdf_count = kinds.count("pdf")
        image_count = kinds.count("image")
        invalid = (
            any(kind not in {"pdf", "image"} for kind in kinds)
            or pdf_count > 1
            or image_count > 5
        )
    else:
        invalid = any(kind != "image" for kind in kinds) or len(attachments) > 5
    if invalid:
        label = "报告解读" if mode == "report" else "药盒识别"
        return {
            "entry_mode": mode,
            "task_status": "need_more_info",
            "task_result": _task_result(
                mode,
                "need_more_info",
                label,
                "文件不符合要求：报告支持最多 1 份 PDF 与最多 5 张图片混合上传；药盒只支持最多 5 张图片。",
            ),
            "conversation": [
                {"role": "user", "text": text or f"请{label}", "mode": mode}
            ],
            "trace": [{"node": "entry_route", "mode": mode, "ok": False, "trace_id": trace_id}],
        }

    default_text = "请解读这份报告" if mode == "report" else "请识别这个药盒"
    return {
        "entry_mode": mode,
        "task_status": "running",
        "attachments": attachments,
        "conversation": [
            {
                "role": "user",
                "text": text or default_text,
                "mode": mode,
                "attachments": attachments,
            }
        ],
        "trace": [
            {
                "node": "entry_route",
                "mode": mode,
                "attachment_count": len(attachments),
                "ok": True,
                "trace_id": trace_id,
            }
        ],
    }


def route_entry(state: ConsultationState) -> str:
    if state.task_status == "need_more_info":
        return "task_output"
    if state.entry_mode == "deep_search":
        return "deep_search"
    if state.entry_mode == "report":
        return "report"
    if state.entry_mode == "drug":
        return "drug"
    return "health_qa"


def deep_search(state: ConsultationState) -> dict:
    """R3-B：优先委托给独立 deep_search 工作流插件；WORKFLOW_CORE=0 回退旧路径。"""
    if workflow_core_enabled():
        from backend.app.workflows.deep_search import run_deep_search

        return run_deep_search(state)

    scope = current_trace()
    trace_id = scope.trace_id if scope else ""
    handlers = [answer_research, answer_health_topic]
    if is_guideline_question(state.latest_user_message):
        handlers.append(answer_guideline)
    for handler in handlers:
        result = handler(state, node="deep_search")
        if result is None:
            continue
        text = str(result.get("rendered_text") or "").strip()
        if not text:
            continue
        return {
            "task_status": "completed",
            "task_result": _task_result(
                "deep_search",
                "completed",
                "深度搜索",
                text,
                blocks=[{"type": "text", "content": text}],
            ),
            "tool_results": result.get("tool_results", {}),
            "trace": [
                {
                    "node": "deep_search",
                    "ok": True,
                    "tool": next(iter((result.get("tool_results") or {})), ""),
                    "trace_id": trace_id,
                }
            ],
        }

    text = (
        "没有匹配到可检索的文献/指南问题。请把问题写得更具体，"
        "或确认外部检索工具已启用。"
    )
    return {
        "task_status": "need_more_info",
        "task_result": _task_result(
            "deep_search", "need_more_info", "深度搜索", text
        ),
        "trace": [{"node": "deep_search", "ok": False, "trace_id": trace_id}],
    }


def report(state: ConsultationState) -> dict:
    """R3-C：优先委托给独立 report 工作流插件；WORKFLOW_CORE=0 回退旧占位路径。"""
    if workflow_core_enabled():
        from backend.app.workflows.report import run_report

        return run_report(state)

    names = _attachment_names(state.attachments)
    text = (
        f"已收到 {len(state.attachments)} 个文件（{names}）。"
        "报告解读的 OCR 与指标提取将在下一阶段接入；当前不会输出解读，"
        "以免在能力未验证时误读报告。你可以先保留这份报告，接入后再回来解读。"
    )
    return {
        "task_status": "need_more_info",
        "task_result": _task_result(
            "report",
            "need_more_info",
            "报告解读",
            text,
            blocks=[
                {"type": "list", "title": "已收到文件", "content": names},
                {"type": "warning", "content": "当前版本尚未接入报告 OCR。"},
            ],
        ),
        "trace": [
            {
                "node": "report",
                "ok": False,
                "attachment_count": len(state.attachments),
                "trace_id": current_trace().trace_id if current_trace() else "",
            }
        ],
    }


def drug(state: ConsultationState) -> dict:
    """R3-C：优先委托给独立 drug 工作流插件；WORKFLOW_CORE=0 回退旧占位路径。"""
    if workflow_core_enabled():
        from backend.app.workflows.drug import run_drug

        return run_drug(state)

    names = _attachment_names(state.attachments)
    text = (
        f"已收到 {len(state.attachments)} 张药盒图片（{names}）。"
        "药盒识别的 OCR 与药品匹配将在下一阶段接入；当前不会输出识别结果，"
        "避免在能力未验证时认错药。"
    )
    return {
        "task_status": "need_more_info",
        "task_result": _task_result(
            "drug",
            "need_more_info",
            "药盒识别",
            text,
            blocks=[
                {"type": "list", "title": "已收到图片", "content": names},
                {"type": "warning", "content": "当前版本尚未接入药盒 OCR。"},
            ],
        ),
        "trace": [
            {
                "node": "drug",
                "ok": False,
                "attachment_count": len(state.attachments),
                "trace_id": current_trace().trace_id if current_trace() else "",
            }
        ],
    }


def task_output(state: ConsultationState) -> dict:
    """统一渲染非健康问答任务；写 final_result 让现有结果卡也能显示。"""
    task_result = state.task_result or _task_result(
        state.entry_mode or "health_qa",
        state.task_status or "completed",
        "处理结果",
        state.rendered_text or "本轮已完成。",
    )
    text = str(task_result.get("summary") or state.rendered_text or "本轮已完成。")
    if state.attachments and (state.entry_mode or "") == "deep_search":
        note = "附件已保存，但当前版本暂不解析图片/PDF；本轮回答仅依据文字描述。"
        text = f"{text}\n\n{note}"
        task_result["limitations"] = (
            f"{task_result.get('limitations', '')}\n{note}".strip()
        )
    status = state.task_status or task_result.get("status") or "completed"
    final_result = {
        "status": status,
        "next_step": text,
        "disposition": "",
        "task": state.entry_mode or "health_qa",
        "attachments": state.attachments or [],
        "limitations": task_result.get("limitations") or "",
    }
    scope = current_trace()
    mode = state.entry_mode or "health_qa"
    if workflow_core_enabled():
        ctx = TurnContext(
            session_id=state.session_id,
            branch_id=state.branch_id or "main",
            turn_id=state.turn_id,
            mode=mode,
            user_message=state.latest_user_message,
            state=state,
            attachments=list(state.attachments or []),
            tool_results=dict(state.tool_results or {}),
        )
        plan = Plan(
            action="respond",
            question=state.pending_question,
            meta={
                "status": status,
                "rendered_text": text,
                "final_result": final_result,
                "task_result": task_result,
                "blocks": list(task_result.get("blocks") or []),
                "suggested_replies": list(state.suggested_replies or []),
            },
        )
        outcome = respond(ctx, plan, bus=HookBus(task_post_output_hooks()))
        conversation_entry = dict(outcome.conversation_entry)
        if task_result.get("citations"):
            conversation_entry["citations"] = list(task_result["citations"])
        if task_result.get("search_stats"):
            conversation_entry["search_stats"] = dict(task_result["search_stats"])
        return {
            "task_status": status,
            "task_result": outcome.task_result,
            "rendered_text": outcome.rendered_text,
            "final_result": outcome.final_result,
            "pending_question": state.pending_question,
            "suggested_replies": list(state.suggested_replies or []),
            "respond_message": outcome.message.model_dump(),
            "conversation": [conversation_entry],
            "trace": [
                {
                    "node": "task_output",
                    "via_core": True,
                    "task": mode,
                    "status": status,
                    "trace_id": scope.trace_id if scope else "",
                }
            ],
        }

    return {
        "task_status": status,
        "task_result": task_result,
        "rendered_text": text,
        "final_result": final_result,
        "conversation": [
            {
                "role": "agent",
                "text": text,
                "mode": mode,
            }
        ],
        "trace": [
            {
                "node": "task_output",
                "task": mode,
                "status": status,
                "trace_id": scope.trace_id if scope else "",
            }
        ],
    }
