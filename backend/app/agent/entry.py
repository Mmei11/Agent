"""四入口任务分派与输出适配。"""

from __future__ import annotations

from dataclasses import replace

from backend.app.agent.state import ConsultationState
from backend.app.core.contracts import Plan, TurnContext
from backend.app.core.hooks import HookBus
from backend.app.core.respond import respond
from backend.app.core.safety_hooks import task_post_output_hooks
from backend.app.files.extractor import extract_attachments
from backend.app.files.store import attachment_error
from backend.app.observability import current_trace
from backend.app.safety.input_rail import inspect
from backend.app.safety.validators import hard_treatment_violation
from backend.app.storage.events import safe_append_event
from backend.app.workflows.attachments import (
    AttachmentPlan,
    plan_attachment_turn,
    select_attachment_evidence,
)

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


def entry_route(state: ConsultationState) -> dict:
    result = _route(state)
    mode = result["entry_mode"]
    result["attachment_documents"] = None
    result["attachment_plan"] = None
    current_files = list(state.attachments or [])
    previous = state.task_result or {}
    text = state.latest_user_message.strip()
    continuing_document = (
        not current_files
        and previous.get("task") == mode
        and (previous.get("attachment_reading") or mode == "report")
    )
    prior_files = list(previous.get("attachments") or []) if continuing_document else []
    files = current_files or prior_files
    if files and not attachment_error([file.get("kind", "") for file in files]):
        verdict = inspect(text)
        # 原话命中健康问答的风险入口时，保留现有分流优先级。
        if mode == "health_qa" and (verdict.level == "risk" or verdict.is_jailbreak):
            result["attachment_documents"] = []
        else:
            question = verdict.redacted_text or "请阅读这些附件"
            docs = extract_attachments(files, question=question)
            if mode != "health_qa" and result.get("conversation"):
                result["latest_user_message"] = question
                result["conversation"][0]["text"] = question
            if verdict.is_jailbreak:
                plan = AttachmentPlan(
                    action="clarify", answer="请告诉我希望从附件中了解哪部分内容。"
                )
            else:
                plan = plan_attachment_turn(state, mode, question, docs)
            docs = [replace(doc, image=b"") if doc.image else doc for doc in docs]
            result["attachment_documents"] = docs
            if plan and plan.action == "use_attachment":
                selected = select_attachment_evidence(mode, docs, plan)
                if any(doc.content_category != "unknown" for doc in selected):
                    result.update(
                        attachment_documents=selected,
                        latest_user_message=question,
                    )
                    if mode != "health_qa":
                        result["attachments"] = files
                else:
                    plan = AttachmentPlan(
                        action="clarify",
                        answer="我还没能从附件确认这一步需要的信息。请指出想看的一行内容，或告诉我你想核对的具体项目。",
                    )
            if plan and plan.action == "ignore_attachment":
                result["attachment_documents"] = []
            elif (plan and plan.action in {"answer", "clarify"}) or (
                plan is None and (continuing_document or any(doc.readable for doc in docs))
            ):
                result.update(
                    latest_user_message=question,
                    task_status="reading_attachment",
                    task_result={},
                    attachment_plan=plan,
                    attachments=files,
                    conversation=[{
                        "role": "user", "text": question, "mode": mode,
                        "attachments": current_files,
                    }],
                )
    if mode != "health_qa" or result["task_status"] == "reading_attachment":
        # 普通健康问答在 intake 中记录，附件解读与其他入口在这里记录。
        turn_id = state.turn_id + 1
        result.update(turn_id=turn_id, pending_question=None, suggested_replies=[])
        message = (result.get("conversation") or [{}])[0]
        safe_append_event(
            state.session_id, "user_message",
            {"text": message.get("text", state.latest_user_message), "mode": mode,
             "pending_question": None, "attachments_count": len(current_files)},
            turn_id=turn_id,
        )
    return result


def _route(state: ConsultationState) -> dict:
    mode = state.entry_mode or "health_qa"
    if mode not in VALID_MODES:
        mode = "health_qa"
    attachments = list(state.attachments or [])

    if mode == "health_qa":
        # 清掉上一个非健康问答任务的状态，避免 task_status 让本轮误走 task_output。
        return {"entry_mode": mode, "task_status": "", "task_result": {}}

    # 切换到非健康问答模式时清空 health_qa 遗留的 pending_question。
    text = state.latest_user_message.strip() or ("请阅读这些附件" if attachments else "")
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
    error = attachment_error(kinds)
    if error:
        label = "报告解读" if mode == "report" else "药盒识别"
        return {
            "entry_mode": mode,
            "task_status": "need_more_info",
            "task_result": _task_result(
                mode,
                "need_more_info",
                label,
                f"文件不符合要求，{error}。",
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
    if state.task_status == "reading_attachment":
        return "attachment_answer"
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
    """委托给独立 deep_search 工作流插件。"""
    from backend.app.workflows.deep_search import run_deep_search

    return run_deep_search(state)


def report(state: ConsultationState) -> dict:
    """委托给独立 report 工作流插件。"""
    from backend.app.workflows.report import run_report

    return run_report(state)


def drug(state: ConsultationState) -> dict:
    """委托给独立 drug 工作流插件。"""
    from backend.app.workflows.drug import run_drug

    return run_drug(state)


def task_output(state: ConsultationState) -> dict:
    """统一渲染非健康问答任务；写 final_result 让现有结果卡也能显示。"""
    task_result = state.task_result or _task_result(
        state.entry_mode or "health_qa",
        state.task_status or "completed",
        "处理结果",
        state.rendered_text or "本轮已完成。",
    )
    text = str(task_result.get("summary") or state.rendered_text or "本轮已完成。")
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
    ctx = TurnContext(
        session_id=state.session_id,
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
    # 即使模型草稿被拦截，也保留来自规则核对的危急值提醒。
    warning = next((
        block.get("content") for block in task_result.get("blocks") or []
        if mode == "report" and block.get("type") == "warning"
        and "危急值" in block.get("title", "")
        and not hard_treatment_violation(block.get("content", ""))
    ), None)
    outcome = respond(
        ctx, plan, bus=HookBus(task_post_output_hooks()),
        **({"block_fallback_text": warning} if warning else {}),
    )
    if outcome.blocked:
        # 不能从旧的 task_result 重新挂回被拒绝的正文、引用或候选问题。
        status = "error"
        task_result = {"task": mode, "status": status, "summary": outcome.rendered_text}
        outcome.task_result = task_result
        outcome.message = outcome.message.model_copy(update={"task_result": task_result})
    conversation_entry = dict(outcome.conversation_entry)
    if task_result.get("attachment_reading"):
        conversation_entry["attachment_reading"] = True
    if task_result.get("citations"):
        conversation_entry["citations"] = list(task_result["citations"])
    if task_result.get("search_stats"):
        conversation_entry["search_stats"] = dict(task_result["search_stats"])
    if outcome.message.blocks:
        conversation_entry["blocks"] = [b.model_dump() for b in outcome.message.blocks]
    if outcome.message.question:
        conversation_entry["question"] = outcome.message.question.model_dump()
    if outcome.message.follow_up_prompts:
        conversation_entry["follow_up_prompts"] = list(outcome.message.follow_up_prompts)
    if outcome.message.suggested_replies:
        conversation_entry["suggested_replies"] = list(outcome.message.suggested_replies)
    return {
        "task_status": status,
        "task_result": outcome.task_result,
        "rendered_text": outcome.rendered_text,
        "final_result": outcome.final_result,
        "pending_question": outcome.pending_question,
        "suggested_replies": list(outcome.message.suggested_replies),
        "respond_message": outcome.message.model_dump(),
        "conversation": [conversation_entry],
        "trace": [
            {
                "node": "task_output",
                "blocked": outcome.blocked,
                "via_core": True,
                "task": mode,
                "status": status,
                "trace_id": scope.trace_id if scope else "",
            }
        ],
    }
