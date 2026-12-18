"""Day 14：问诊 Agent 的 FastAPI 接口。案例均为虚构，不涉及真实诊疗。"""

import asyncio
import contextvars
import json
import logging
import os
import threading
import uuid  # 生成会话 ID（UUID 随机字符串）
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from functools import partial
from typing import Literal

from fastapi import (
    Depends,
    FastAPI,
    File,
    Form,
    HTTPException,
    Request,
    Response,
    UploadFile,
)
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field  # 定义请求和响应的数据结构
from sse_starlette.sse import EventSourceResponse  # Phase 6：服务端发送事件流

from backend.app.agent.graph import MAX_FOLLOWUPS, build_graph  # 组装 LangGraph 状态图
from backend.app.accounts import security  # 账号密码校验
from backend.app.accounts import store as account_store  # Phase 7：会话归属
from backend.app.api import inflight  # Phase 6 L3.3：会话在途与流计数
from backend.app.llm.client import use_stream_emitter, use_thinking_emitter
from backend.app.api.accounts import (  # Phase 7：账号
    COOKIE_NAME,
    current_user,
    optional_current_user,
)
from backend.app.api.accounts import router as accounts_router  # Phase 7：账号路由
from backend.app.api.auth import CallerIdentity, caller_key, require_api_key  # 认证
from backend.app.api.limits import (  # Phase 6 L3.3：体积与消息长度边界
    BodySizeLimitMiddleware,
    check_message_length,
)
from backend.app.api.ratelimit import rate_limit  # Phase 6 L3.2：令牌桶限流
from backend.app.config import load_env_file  # 统一读取 .env
from backend.app.core.feature_flags import get_feature_flags
from backend.app.feedback import scores as feedback_scores  # Phase 6 L4：反馈评分
from backend.app.feedback import store as feedback_store  # Phase 6 L4：反馈存储
from backend.app.feedback.store import FeedbackRecord
from backend.app.files import store as file_store
from backend.app.files.store import UploadError
from backend.app.memory.export import memory_payload
from backend.app.observability import current_trace, start_trace  # 一次请求 = 一条 trace
from backend.app.observability.instrument import summarize_node_result  # 节点摘要白名单
from backend.app.observability.redact import redact_text  # 反馈原因脱敏
from backend.app.observability.request_trace import RequestTraceMiddleware  # 请求级 trace
from backend.app.storage import branches as branch_store
from backend.app.storage import events as event_store  # R4：事件日志与分支
from backend.app.storage.saver import DEFAULT_DB_PATH, create_saver  # SQLite saver

logger = logging.getLogger(__name__)

# 只把这些节点的进度推给前端；图内部的 checkpoint 等事件不对外。
STREAM_NODES = {
    "entry_route",
    "intake",
    "risk_check",
    "decision",
    "followup",
    "tool",
    "output",
    "answer",
    "general_answer",
    "deep_search",
    "report",
    "drug",
    "task_output",
}

ENTRY_MODES = {"health_qa", "deep_search", "report", "drug"}

# 客户端断开后，后台线程仍要把本轮跑完；这里持有任务引用，避免被垃圾回收。
_background_tasks: set[asyncio.Task] = set()

# 创建 FastAPI 应用实例，title 和 description 会显示在 Swagger 文档页
app = FastAPI(
    title="智能问诊 Agent API",
    description="仅面向虚构模拟病例的求职演示。不提供真实医疗诊断、治疗或用药指导。",
)

# 体积检查放在最外层：超大 body 在认证、限流、解析之前就被拒绝。
app.add_middleware(BodySizeLimitMiddleware)
# 请求级 trace 包在最外层，认证/限流的 span 才有地方落。
app.add_middleware(RequestTraceMiddleware)

# 账号接口（/auth/*）不走 API Key：浏览器拿不到 key，靠 HttpOnly Cookie。
app.include_router(accounts_router)


@app.get("/health")
def health_check():
    """健康检查端点：返回服务状态、四入口工作流列表与核心特性开关状态。"""
    load_env_file()
    return {
        "status": "ok",
        "workflows": sorted(ENTRY_MODES),
        "feature_flags": get_feature_flags(),
    }


def _parent_trace_attributes() -> dict:
    """把当前请求 trace 的 id 挂到本轮 turn trace 上，方便串联。"""
    parent = current_trace()
    return {"parent.trace_id": parent.trace_id} if parent else {}


def _bind_request_trace_session(session_id: str) -> None:
    """POST /sessions 在请求开始时还没有 id，创建后补绑到请求 trace。

    根 span 在请求结束时才 emit，所以这里改 TraceScope 和被打开 span 的
    session_id，Langfuse 就能把这条请求 trace 归到新会话下。
    """
    scope = current_trace()
    if scope is None or scope.session_id:
        return
    scope.session_id = session_id
    for record in scope.stack:
        record.session_id = session_id


def _title_from_values(values: dict) -> str:
    """历史列表标题取第一条用户消息；空会话返回空串。"""
    for item in (values or {}).get("conversation") or []:
        if item.get("role") == "user" and item.get("text"):
            return item["text"]
    return ""

# 图是同步的（SqliteSaver 没有异步接口），所以给图单独一个线程池，
# 不跟 FastAPI 的 anyio 线程池抢名额。线程数就是"同时在跑的图"的上限。
_executor: ThreadPoolExecutor | None = None
_executor_lock = threading.Lock()

# 共享一个 saver 和编译后的图。
#
# WHY 不每线程一个连接：L2 实测过每线程连接 + WAL + 64 线程，
# p50 从 250ms 降到 130ms，但 p95 从 400ms 涨到 1050ms——50 个线程
# 同时写 SQLite，busy_timeout 等待把尾部拉长。SqliteSaver 内部本来
# 就有一把 threading.Lock，它天然起到"数据库访问排队"的作用，
# 在本项目这个量级下反而让尾延迟更可预测。
_saver = None
_compiled_app = None
_app_path: str | None = None
_app_lock = threading.Lock()


def _get_executor() -> ThreadPoolExecutor:
    global _executor
    if _executor is None:
        with _executor_lock:
            if _executor is None:
                load_env_file()
                workers = os.getenv("GRAPH_MAX_WORKERS")
                if not workers:
                    # mock 模式是 CPU 密集：线程越多，GIL 竞争越重，8 个左右尾延迟最好。
                    # 模型模式是 I/O 密集：线程大部分时间在等网络，64 个能撑住 50 并发。
                    workers = "64" if os.getenv("USE_MODEL") == "1" else "8"
                _executor = ThreadPoolExecutor(
                    max_workers=int(workers), thread_name_prefix="graph"
                )
    return _executor


async def _run_sync(fn, *args):
    """把同步函数丢进图线程池，并保留当前 ContextVar（trace 依赖它）。"""
    context = contextvars.copy_context()
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(_get_executor(), context.run, fn, *args)


def get_app():
    """返回编译后的图；数据库路径变化时重建（测试会切临时库）。"""
    global _saver, _compiled_app, _app_path

    load_env_file()
    path = os.getenv("CONSULTATION_DB_PATH", DEFAULT_DB_PATH)

    with _app_lock:
        if _compiled_app is None or _app_path != path:
            if _saver is not None:
                _close_saver(_saver)
            _saver = create_saver(path)
            _compiled_app = build_graph(checkpointer=_saver)
            _app_path = path
        return _compiled_app


def _current_saver():
    get_app()
    with _app_lock:
        return _saver


def _close_saver(saver) -> None:
    try:
        saver.conn.close()
    except Exception:
        pass


def reset_app() -> None:
    """关闭当前 saver 并清空缓存；测试在切换临时库时调用。"""
    global _saver, _compiled_app, _app_path
    with _app_lock:
        if _saver is not None:
            _close_saver(_saver)
        _saver = None
        _compiled_app = None
        _app_path = None


# --- 请求和响应 schema ---

class CreateSessionRequest(BaseModel):
    """创建会话的请求体（可选初始消息）。

    前端发 POST /sessions 时，body 是 {"initial_message": "头部不适"}。
    initial_message 可以为空，只创建空会话不处理消息。
    """
    initial_message: str = ""  # 默认空字符串，不是必填
    mode: Literal["health_qa", "deep_search", "report", "drug"] = "health_qa"
    attachment_ids: list[str] = Field(default_factory=list)


class SendMessageRequest(BaseModel):
    """发送消息的请求体。

    前端发 POST /sessions/{id}/messages 时，body 是 {"message": "前两天开始的"}。
    report/drug 模式下 message 可以为空，但必须带附件。
    """
    message: str = ""
    mode: Literal["health_qa", "deep_search", "report", "drug"] = "health_qa"
    attachment_ids: list[str] = Field(default_factory=list)
    branch_id: str = "main"


class CreateBranchRequest(BaseModel):
    """R4：从指定事件开新分支的请求体。"""

    parent_event_id: str = Field(min_length=1)
    title: str = Field(default="", max_length=80)


class FileUploadResponse(BaseModel):
    file_id: str
    kind: str
    mime: str
    size: int
    filename: str
    purpose: str
    expires_at: str


class FeedbackRequest(BaseModel):
    """反馈请求：评分 + 可选原因。"""

    branch_id: str = "main"
    rating: Literal["helpful", "unhelpful"]
    reason: str = Field(default="", max_length=200)


class ClaimSessionRequest(BaseModel):
    """把本机上的游客会话绑定到当前账号。"""

    session_id: str


class DeleteAccountRequest(BaseModel):
    """删除账号前必须再次验证密码。"""

    password: str


class SessionSummary(BaseModel):
    """历史列表的一行；对话内容不在这里，点开时再 GET 完整会话。"""

    session_id: str
    title: str = ""
    pinned: bool = False
    created_at: str
    last_active_at: str


class UpdateSessionRequest(BaseModel):
    """只允许改自己的会话标题或置顶状态。"""

    title: str | None = Field(default=None, max_length=80)
    pinned: bool | None = None


class SessionResponse(BaseModel):
    """会话状态响应。所有接口的返回都用这个格式。

    前端拿到后可以直接渲染：collected_facts 显示已知信息，
    asked_questions 显示追问历史，final_result 显示最终结果。
    """
    session_id: str  # 会话 ID，前端保存用于后续请求
    branch_id: str = "main"
    trace_id: str = ""  # 本轮请求的观测 id，可用于跳转完整轨迹
    entry_mode: str = "health_qa"
    attachments: list = []
    task_status: str = ""
    task_result: dict = {}
    collected_facts: dict = {}  # 已收集的字段，{"主要症状": ["头部不适"], ...}
    missing_fields: list = []  # 仍缺失的字段名
    asked_questions: list = []  # 已问过的问题列表
    followup_count: int = 0  # 已追问次数
    max_followups: int = 3  # 当前协议允许的追问上限
    turn_id: int = 0  # 当前轮次，反馈提交时用来定位
    suggested_replies: list = []  # 当前追问的可点选回答
    pending_question: dict | None = None
    disposition: str = ""
    respond_message: dict = {}
    risk_flags: list = []  # 命中的风险规则
    final_result: dict = {}  # 结构化最终结果
    rendered_text: str = ""  # 给用户直接看的渲染文案
    conversation: list = []  # 完整对话，随检查点保存


def _owner_key(user: dict | None, session_id: str) -> str:
    """登录用户按账号隔离文件；游客按会话 id 隔离。"""
    return str(user["id"]) if user else session_id


def _resolve_attachments(
    file_ids: list[str], owner_key: str, mode: str
) -> list[dict]:
    """校验附件归属、用途与数量，返回可进图的元数据（不含二进制）。"""
    if mode not in ENTRY_MODES:
        raise HTTPException(status_code=400, detail="不支持的任务模式")
    max_files = file_store.MAX_IMAGES + file_store.MAX_PDFS
    if len(file_ids) > max_files:
        raise HTTPException(status_code=400, detail=f"最多上传 {max_files} 个文件")

    records = []
    for file_id in file_ids:
        record = file_store.get_record(file_id)
        if record is None:
            raise HTTPException(status_code=404, detail="附件不存在或已过期")
        if record.owner_key != owner_key:
            raise HTTPException(status_code=403, detail="无权使用该附件")
        if record.purpose != mode:
            raise HTTPException(status_code=400, detail="附件用途与当前模式不匹配")
        records.append(record)

    error = file_store.attachment_error([record.kind for record in records])
    if error:
        raise HTTPException(status_code=400, detail=error)
    return [record.public() for record in records]


class SessionMemoryResponse(BaseModel):
    """会话记忆导出视图：只读，不改变会话状态。"""

    session_id: str
    turn_id: int = 0
    summary: str = ""  # 更早对话的滚动摘要
    details: list = []  # [{"text": "...", "turn": 2}]
    open_questions: list = []  # 仍缺失的字段
    recent_topic: str = ""
    turns: int = 0
    rendered: str = ""  # Markdown 视图


# --- 文件上传（四入口 Phase 1） ---


@app.post(
    "/files",
    response_model=FileUploadResponse,
    dependencies=[Depends(rate_limit)],
)
async def upload_file(
    request: Request,
    file: UploadFile = File(...),
    session_id: str = Form(...),
    purpose: str = Form(...),
    user: dict | None = Depends(optional_current_user),
):
    """上传报告/药盒文件；只做类型、大小、归属校验，不做 OCR。"""
    if hasattr(request.state, "hosted_user") and not await _run_sync(
        account_store.user_owns_session, session_id, user["id"]
    ):
        raise HTTPException(status_code=404, detail="会话不存在")
    file_store.cleanup_expired()
    data = await file.read(file_store.MAX_PDF_BYTES + 1)
    owner_key = _owner_key(user, session_id)
    try:
        record = file_store.save_upload(
            data=data,
            filename=file.filename or "",
            session_id=session_id,
            owner_key=owner_key,
            purpose=purpose,
        )
    except UploadError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return record.public()


@app.get("/files/{file_id}")
async def get_uploaded_file(
    file_id: str,
    session_id: str = "",
    user: dict | None = Depends(optional_current_user),
):
    """按归属返回原文件；前端用它显示缩略图/预览。"""
    record = file_store.get_record(file_id)
    if record is None or record.owner_key != _owner_key(user, session_id):
        raise HTTPException(status_code=404, detail="文件不存在或已过期")
    return FileResponse(
        record.path, media_type=record.mime, filename=record.filename
    )


@app.delete("/files/{file_id}", status_code=204)
async def delete_uploaded_file(
    file_id: str,
    session_id: str = "",
    user: dict | None = Depends(optional_current_user),
):
    record = file_store.get_record(file_id)
    if record is None or record.owner_key != _owner_key(user, session_id):
        raise HTTPException(status_code=404, detail="文件不存在或已过期")
    file_store.delete_record(file_id)
    return Response(status_code=204)


# --- 五个接口 ---

@app.post("/sessions", response_model=SessionResponse, dependencies=[Depends(rate_limit)])
async def create_session(
    req: CreateSessionRequest,
    user: dict | None = Depends(optional_current_user),
):
    """创建新会话。如果传了 initial_message，立即处理。

    流程：生成 session_id → 如果有消息就调图处理 → 返回状态。
    登录状态下创建会自动记到账号的会话历史里。
    """
    session_id = str(uuid.uuid4())  # 生成随机会话 ID，如 "a3f2b1c4-..."
    _bind_request_trace_session(session_id)
    load_env_file()
    if (
        os.getenv("PRIVACY_CONSENT_REQUIRED", "0") == "1"
        and user
        and not user.get("consent_version")
    ):
        raise HTTPException(status_code=403, detail="请先阅读并同意隐私说明")
    check_message_length(req.initial_message)
    owner_key = _owner_key(user, session_id)
    attachments = _resolve_attachments(req.attachment_ids, owner_key, req.mode)
    values = await _run_sync(
        _create_session_sync,
        session_id,
        req.initial_message,
        user["id"] if user else None,
        req.mode,
        attachments,
    )
    return _to_response(session_id, values)


def _create_session_sync(
    session_id: str,
    initial_message: str,
    user_id: str | None = None,
    mode: str = "health_qa",
    attachments: list | None = None,
) -> dict:
    """在工作线程里建会话；同一线程内的 saver 负责写入。"""
    graph = get_app()
    config = {"configurable": {"thread_id": session_id}}
    message = initial_message.strip()
    attachments = attachments or []

    if message or attachments:
        # 新会话的第一轮；trace 在这里开启，图内的节点 span 都挂在它下面。
        with start_trace(
            session_id, turn_id=1, root_attributes=_parent_trace_attributes()
        ):
            graph.invoke(
                {
                    "latest_user_message": message,
                    "session_id": session_id,
                    "entry_mode": mode,
                    "attachments": attachments,
                },
                config=config,
            )
    else:
        # 空会话也落盘，确保返回的 ID 随后能 GET 和发送消息。
        graph.update_state(config, {"session_id": session_id})

    values = _read_values(graph, config)
    if message or attachments:
        event_store.record_completed_turn(values)
    account_store.record_session(session_id, user_id, _title_from_values(values))
    return values


@app.post(
    "/sessions/{session_id}/messages",
    response_model=SessionResponse,
    dependencies=[Depends(rate_limit)],
)
async def send_message(
    session_id: str,
    req: SendMessageRequest,
    user: dict | None = Depends(optional_current_user),
):
    """向已有会话发送消息，返回处理后的状态。

    session_id 从 URL 路径取，如 POST /sessions/a3f2b1c4/messages。
    """
    message = req.message.strip()  # 取消息内容，去首尾空格
    owner_key = _owner_key(user, session_id)
    attachments = _resolve_attachments(req.attachment_ids, owner_key, req.mode)
    if not message and not attachments and req.mode in {"health_qa", "deep_search"}:
        raise HTTPException(status_code=400, detail="消息不能为空")
    if req.mode in {"report", "drug"} and not attachments and not message:
        raise HTTPException(status_code=400, detail="请先上传文件")
    check_message_length(message)

    # 同一会话一次只跑一轮，防止两个请求同时改同一份 checkpoint。
    with inflight.session_guard(session_id):
        values = await _run_sync(
            _run_turn_sync, session_id, message, req.mode, attachments, req.branch_id
        )
    return _to_response(session_id, values)


def _run_turn_sync(
    session_id: str,
    message: str,
    mode: str = "health_qa",
    attachments: list | None = None,
    branch_id: str = "main",
) -> dict:
    """前置检查 + 调图放在同一个线程里，保证用的是同一个 saver 连接。"""
    config, turn_id = _prepare_turn_sync(session_id, branch_id)
    graph = get_app()

    with start_trace(
        session_id, turn_id=turn_id, root_attributes=_parent_trace_attributes()
    ):
        values = graph.invoke(  # checkpointer 自动恢复之前的 state
            {
                "latest_user_message": message,
                "session_id": session_id,
                "entry_mode": mode,
                "attachments": attachments or [],
                "branch_id": branch_id or "main",
            },
            config=config,
        )

    event_store.record_completed_turn(values)
    account_store.touch_session_record(session_id, _title_from_values(values) if branch_id == "main" else "")
    return values


@app.post("/sessions/{session_id}/stream", dependencies=[Depends(rate_limit)])
async def stream_message(
    session_id: str,
    req: SendMessageRequest,
    request: Request,
    caller: CallerIdentity = Depends(require_api_key),
    user: dict | None = Depends(optional_current_user),
):
    """流式处理一条消息，用 SSE 先推进度、最后推完整结果。

    与 /messages 的区别只在传输方式：图仍然完整跑完并落 checkpoint，
    客户端断开也不会留下半截状态。
    """
    message = req.message.strip()
    owner_key = _owner_key(user, session_id)
    attachments = _resolve_attachments(req.attachment_ids, owner_key, req.mode)
    if not message and not attachments and req.mode in {"health_qa", "deep_search"}:
        raise HTTPException(status_code=400, detail="消息不能为空")
    if req.mode in {"report", "drug"} and not attachments and not message:
        raise HTTPException(status_code=400, detail="请先上传文件")
    check_message_length(message)

    # 先占连接名额，再占会话；任何一步失败都要把前一步释放掉。
    caller_id = caller_key(caller, request)
    if not inflight.open_stream(caller_id):
        raise HTTPException(
            status_code=429,
            detail="并发流数量超限",
            headers={"Retry-After": "1"},
        )
    if not inflight.enter_for_stream(session_id):
        inflight.close_stream(caller_id)
        raise HTTPException(
            status_code=409,
            detail="上一轮还在处理，请稍后再试",
            headers={"Retry-After": "1"},
        )

    queue: asyncio.Queue = asyncio.Queue()
    try:
        config, turn_id = await _run_sync(_prepare_turn_sync, session_id, req.branch_id)
        task = asyncio.create_task(
            _stream_turn(
                config,
                session_id,
                message,
                turn_id,
                queue,
                caller_id,
                req.mode,
                attachments,
                req.branch_id,
            )
        )
    except Exception:
        inflight.leave(session_id)
        inflight.close_stream(caller_id)
        raise

    _background_tasks.add(task)
    task.add_done_callback(_on_background_done)

    return EventSourceResponse(
        _event_stream(queue, session_id, turn_id),
        headers={
            # 代理不能缓冲，否则事件会被攒到整轮结束才发出去。
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
        },
    )


async def _event_stream(queue: asyncio.Queue, session_id: str, turn_id: int):
    """把 worker 线程产出的事件转成 SSE 帧。

    任务在路由里已经创建；这里只负责消费队列，客户端断开也不会取消它。
    """
    finished = False
    try:
        while True:
            event, data = await queue.get()
            if event == "__done__":  # worker 已结束
                finished = True
                break
            yield {"event": event, "data": json.dumps(data, ensure_ascii=False)}
    finally:
        # 客户端断开时 task 继续跑完并落 checkpoint / 审计。
        if not finished:
            logger.info("stream client disconnected; turn %s/%s continues", session_id, turn_id)


async def _stream_turn(
    config: dict,
    session_id: str,
    message: str,
    turn_id: int,
    queue: asyncio.Queue,
    caller_id: str,
    mode: str = "health_qa",
    attachments: list | None = None,
    branch_id: str = "main",
):
    """在线程里跑图，把节点事件推回事件循环。

    图对象在 work 内部获取：每个线程有自己的 saver，图必须在同一个
    线程里创建和使用，不能从请求线程传过来。
    """
    loop = asyncio.get_running_loop()

    def push(event: str, data: dict) -> None:
        # 线程安全地把事件交给事件循环；不阻塞 worker。
        loop.call_soon_threadsafe(queue.put_nowait, (event, data))

    def work() -> None:
        with start_trace(
            session_id, turn_id=turn_id, root_attributes=_parent_trace_attributes()
        ) as scope:
            try:
                graph = get_app()
                push(
                    "meta",
                    {"session_id": session_id, "turn_id": turn_id, "trace_id": scope.trace_id},
                )
                payload = {
                    "latest_user_message": message,
                    "session_id": session_id,
                    "entry_mode": mode,
                    "attachments": attachments or [],
                    "branch_id": branch_id or "main",
                }
                with (
                    use_stream_emitter(lambda delta: push("chunk", {"delta": delta})),
                    use_thinking_emitter(lambda payload: push("thinking", payload)),
                ):
                    for chunk in graph.stream(payload, config=config, stream_mode="debug"):
                        kind = chunk.get("type")
                        body = chunk.get("payload") or {}
                        node = body.get("name")
                        if node not in STREAM_NODES:
                            continue
                        if kind == "task":
                            push("node", {"node": node, "phase": "start"})
                        elif kind == "task_result":
                            push(
                                "node",
                                {
                                    "node": node,
                                    "phase": "end",
                                    "ok": body.get("error") is None,
                                    "summary": summarize_node_result(body.get("result")),
                                },
                            )

                state = graph.get_state(config)
                event_store.record_completed_turn(state.values)
                account_store.touch_session_record(
                    session_id, _title_from_values(state.values) if branch_id == "main" else ""
                )
                push("result", _to_response(session_id, state.values).model_dump())
            except Exception:
                # 堆栈只进服务端日志，前端拿到可重试的稳定提示。
                logger.exception("stream turn failed: %s/%s", session_id, turn_id)
                push("error", {"detail": "本轮处理失败，请重试", "retryable": True})
            finally:
                push("__done__", {})

    try:
        await _run_sync(work)
    finally:
        # 任务无论正常结束、异常还是被取消，都要释放会话与连接名额。
        inflight.leave(session_id)
        inflight.close_stream(caller_id)


def _on_background_done(task: asyncio.Task) -> None:
    """后台任务结束时回收引用，并取一次异常避免 "never retrieved" 警告。"""
    _background_tasks.discard(task)
    if task.cancelled():
        return
    error = task.exception()
    if error is not None:
        logger.warning("stream background task failed: %r", error)


def _session_config(session_id: str, branch_id: str = "main") -> dict:
    try:
        return branch_store.config_for(get_app(), session_id, branch_id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


def _prepare_turn_sync(session_id: str, branch_id: str = "main"):
    """校验会话可继续，返回 config 和本轮 turn_id。

    同步接口与流式接口共用同一套前置检查，避免两条路径行为不一致。
    """
    graph = get_app()
    config = _session_config(session_id, branch_id)

    snapshot = graph.get_state(config)
    if snapshot is None or not snapshot.values:
        raise HTTPException(status_code=404, detail="会话不存在")

    # turn_id 在进入图之前算好：intake 节点会把 state.turn_id 加一。
    # 已有 final_result 也允许继续发送：图上会走 answer 节点回答追问。
    turn_id = int((snapshot.values or {}).get("turn_id", 0)) + 1
    return config, turn_id


@app.get(
    "/sessions/{session_id}",
    response_model=SessionResponse,
    dependencies=[Depends(rate_limit)],
)
async def get_session(session_id: str, branch_id: str = "main"):
    """查看会话当前状态，不处理新消息。

    前端可以用这个接口刷新页面后恢复会话显示。
    """
    values = await _run_sync(_read_state_sync, session_id, branch_id)
    return _to_response(session_id, values)


def _read_state_sync(session_id: str, branch_id: str = "main") -> dict:
    config = _session_config(session_id, branch_id)
    return _read_values(get_app(), config)


@app.get(
    "/sessions/{session_id}/memory",
    response_model=SessionMemoryResponse,
    dependencies=[Depends(rate_limit)],
)
async def get_session_memory(session_id: str, branch_id: str = "main"):
    """查看会话记忆卡：只读的非字段细节视图。

    事实与结论仍以 GET /sessions/{session_id} 为准；这里只回答
    “系统跨轮记住了哪些不进字段的细节”。
    """
    values = await _run_sync(_read_state_sync, session_id, branch_id)
    return memory_payload(session_id, values)


@app.get(
    "/sessions/{session_id}/events",
    dependencies=[Depends(rate_limit)],
)
async def get_session_events(session_id: str, branch_id: str | None = None):
    """R4：查看会话事件链（指定 branch_id 时返回该分支完整事件链）。"""
    return await _run_sync(_get_session_events_sync, session_id, branch_id)


def _get_session_events_sync(session_id: str, branch_id: str | None = None) -> dict:
    events = event_store.list_events(session_id, branch_id=branch_id)
    branches = event_store.list_branches(session_id)
    if not events and not branches:
        # 若事件日志为空（例如历史会话或 EVENT_LOG_ENABLED=0），检查 checkpoint 是否存在
        _read_state_sync(session_id)
    return {
        "session_id": session_id,
        "branch_id": branch_id,
        "events": events,
        "branches": branches,
    }


@app.post(
    "/sessions/{session_id}/branch",
    dependencies=[Depends(rate_limit)],
)
async def create_session_branch(session_id: str, req: CreateBranchRequest):
    """R4：从指定事件节点开新分支，并返回分支详情与重放状态摘要。"""
    with inflight.session_guard(session_id):
        return await _run_sync(
            _create_session_branch_sync, session_id, req.parent_event_id, req.title
        )


def _create_session_branch_sync(
    session_id: str, parent_event_id: str, title: str = ""
) -> dict:
    try:
        result = event_store.create_branch(session_id, parent_event_id, title)
        _session_config(session_id, result["branch"]["branch_id"])
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {
        "session_id": session_id,
        **result,
    }


@app.get(
    "/sessions/{session_id}/branches",
    dependencies=[Depends(rate_limit)],
)
async def get_session_branches(session_id: str):
    """R4：返回会话的所有分支列表。"""
    return await _run_sync(_get_session_branches_sync, session_id)


def _get_session_branches_sync(session_id: str) -> dict:
    branches = event_store.list_branches(session_id)
    if not branches:
        _read_state_sync(session_id)
    return {
        "session_id": session_id,
        "branches": branches,
    }


def _read_values(graph, config: dict) -> dict:
    state = graph.get_state(config)  # 从 SQLite 读回该 thread_id 的状态
    if state is None or state.values is None or not state.values:
        raise HTTPException(status_code=404, detail="会话不存在")
    return state.values


@app.delete("/sessions/{session_id}", dependencies=[Depends(rate_limit)])
async def delete_session(session_id: str):
    """删除这个会话的 SQLite 检查点。"""
    # 有轮次在跑时不允许删除，避免把正在写的 checkpoint 抽走。
    with inflight.session_guard(session_id):
        await _run_sync(_delete_session_sync, session_id)
    # 显式删除才清历史行；重置/退出登录不再走这个接口。
    account_store.forget_session(session_id)
    return {"session_id": session_id, "status": "deleted"}


def _delete_session_sync(session_id: str) -> None:
    _session_config(session_id)
    branch_store.delete_session(_current_saver(), session_id)
    feedback_store.delete_for_sessions([session_id])


@app.post("/sessions/{session_id}/feedback", dependencies=[Depends(rate_limit)])
async def submit_feedback(session_id: str, req: FeedbackRequest):
    """提交本轮反馈；同一会话同一轮重复提交会覆盖。"""
    return await _run_sync(
        _save_feedback_sync, session_id, req.rating, req.reason, req.branch_id
    )


def _save_feedback_sync(session_id: str, rating: str, reason: str, branch_id: str = "main") -> dict:
    config = _session_config(session_id, branch_id)
    values = _read_values(get_app(), config)

    turn_id = int(values.get("turn_id", 0))
    if turn_id <= 0:
        raise HTTPException(status_code=409, detail="还没有可评价的轮次")

    trace_id = values.get("trace_id", "")
    safe_reason = redact_text(reason)[:200]
    feedback_store.save(
        FeedbackRecord(
            session_id=branch_store.thread_id(session_id, branch_id),
            turn_id=turn_id,
            rating=rating,
            reason=safe_reason,
            trace_id=trace_id,
        )
    )
    # 评分是旁路：Langfuse 不可达时不影响反馈已保存。
    feedback_scores.emit_score(
        name="user_feedback",
        value=1 if rating == "helpful" else 0,
        trace_id=trace_id,
        session_id=session_id,
        comment=safe_reason,
    )
    return {
        "session_id": session_id,
        "turn_id": turn_id,
        "rating": rating,
        "saved": True,
    }


def _to_response(session_id: str, values: dict) -> SessionResponse:
    """把图的状态字典打包成前端契约，同步、流式和查询接口共用。"""
    from backend.app.skills.registry import max_questions_for

    values = values or {}
    return SessionResponse(
        session_id=session_id,
        branch_id=values.get("branch_id", "main"),
        trace_id=values.get("trace_id", ""),
        entry_mode=values.get("entry_mode", "health_qa") or "health_qa",
        attachments=values.get("attachments", []),
        task_status=values.get("task_status", ""),
        task_result=values.get("task_result", {}),
        collected_facts=values.get("collected_facts", {}),
        missing_fields=values.get("missing_fields", []),
        asked_questions=values.get("asked_questions", []),
        followup_count=values.get("followup_count", 0),
        max_followups=min(MAX_FOLLOWUPS, max_questions_for(values.get("skill") or "default") or MAX_FOLLOWUPS),
        turn_id=values.get("turn_id", 0),
        suggested_replies=values.get("suggested_replies", []),
        pending_question=values.get("pending_question"),
        disposition=values.get("disposition", ""),
        respond_message=values.get("respond_message", {}),
        risk_flags=values.get("risk_flags", []),
        final_result=values.get("final_result", {}),
        rendered_text=values.get("rendered_text", ""),
        conversation=values.get("conversation", []),
    )


# --- 账号的会话历史 ---


@app.get("/me/sessions", response_model=list[SessionSummary])
async def list_my_sessions(user: dict = Depends(current_user), limit: int = 50):
    """当前账号的会话历史，按最近活跃排序。"""
    limit = max(1, min(limit, 100))
    return await _run_sync(account_store.list_sessions, user["id"], limit)


@app.post("/me/sessions/claim")
async def claim_my_session(
    req: ClaimSessionRequest, user: dict = Depends(current_user)
):
    """登录后把本机游客会话归到账号；只能认领没有归属的会话。"""
    result = await _run_sync(
        account_store.claim_session, req.session_id, user["id"]
    )
    if result == "missing":
        raise HTTPException(status_code=404, detail="会话不存在")
    if result == "conflict":
        raise HTTPException(status_code=409, detail="该会话已属于其他账号")
    return {"session_id": req.session_id, "claimed": result == "claimed"}


@app.patch("/me/sessions/{session_id}", response_model=SessionSummary)
async def update_my_session(
    session_id: str,
    req: UpdateSessionRequest,
    user: dict = Depends(current_user),
):
    """重命名或置顶自己的会话。"""
    if req.title is None and req.pinned is None:
        raise HTTPException(status_code=400, detail="没有需要更新的字段")
    title = req.title.strip() if req.title is not None else None
    if req.title is not None and not title:
        raise HTTPException(status_code=400, detail="标题不能为空")

    ok = await _run_sync(
        partial(
            account_store.update_session,
            session_id,
            user["id"],
            title=title,
            pinned=req.pinned,
        )
    )
    if not ok:
        raise HTTPException(status_code=404, detail="会话不存在")

    record = await _run_sync(
        account_store.get_session_record, session_id, user["id"]
    )
    if record is None:
        raise HTTPException(status_code=404, detail="会话不存在")
    return record


@app.delete("/me/sessions/{session_id}")
async def delete_my_session(
    session_id: str, user: dict = Depends(current_user)
):
    """删除自己的会话：先确认归属，再清 checkpoint 和历史行。"""
    if not await _run_sync(
        account_store.user_owns_session, session_id, user["id"]
    ):
        raise HTTPException(status_code=404, detail="会话不存在")

    with inflight.session_guard(session_id):
        await _run_sync(_delete_session_sync, session_id)
    account_store.forget_session(session_id)
    return {"session_id": session_id, "status": "deleted"}


def _export_state(values: dict) -> dict:
    keys = (
        "turn_id",
        "trace_id",
        "skill",
        "latest_user_message",
        "input_level",
        "input_labels",
        "conversation",
        "collected_facts",
        "fact_evidence",
        "missing_fields",
        "asked_questions",
        "suggested_replies",
        "pending_question",
        "disposition",
        "respond_message",
        "risk_flags",
        "tool_results",
        "final_result",
        "rendered_text",
        "session_memory",
        "trace",
    )
    return {key: values.get(key) for key in keys}


def _export_session_sync(row: dict) -> dict:
    sid = row["session_id"]
    branches = []
    for branch in event_store.list_branches(sid):
        bid = branch["branch_id"]
        if bid == "main":
            continue
        # 导出不创建或修改 checkpoint。历史分支可能只剩事件记录。
        thread_id = branch_store.thread_id(sid, bid)
        values = get_app().get_state({"configurable": {"thread_id": thread_id}}).values
        if not values:
            values = event_store.replay_branch_events(sid, bid)
        branches.append({**branch, "state": _export_state(values)})
    return {
        "session": row,
        "state": _export_state(_read_state_sync(sid)),
        "branches": branches,
        "feedback": feedback_store.list_for_session(sid),
    }


@app.get("/auth/export")
async def export_my_data(user: dict = Depends(current_user)):
    """导出账号、会话与问诊状态，供用户保存或迁移。"""
    sessions = await _run_sync(account_store.list_sessions, user["id"], 1000)
    exported = [await _run_sync(_export_session_sync, row) for row in sessions]

    payload = {
        "exported_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "user": {
            "id": user["id"],
            "email": user["email"],
            "display_name": user["display_name"],
            "created_at": user["created_at"],
            "consent_version": user.get("consent_version", ""),
            "consent_at": user.get("consent_at"),
        },
        "sessions": exported,
    }
    return JSONResponse(
        payload,
        headers={
            "Content-Disposition": 'attachment; filename="consultation-export.json"'
        },
    )


@app.post("/auth/delete")
async def delete_my_account(
    req: DeleteAccountRequest,
    response: Response,
    user: dict = Depends(current_user),
):
    """删除账号及其全部会话；必须再次输入密码确认。"""
    if not security.verify_password(req.password, user["password_hash"]):
        raise HTTPException(status_code=401, detail="密码不正确，账号未删除")

    session_ids = await _run_sync(account_store.delete_user, user["id"])
    await _run_sync(file_store.delete_for_owner, user["id"])
    for session_id in session_ids:
        with inflight.session_guard(session_id):
            await _run_sync(_delete_session_sync, session_id)
    response.delete_cookie(COOKIE_NAME, path="/")
    return {"status": "deleted", "sessions": len(session_ids)}
