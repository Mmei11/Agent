"""Phase 1：统一模型调用出口。全项目只有这里 import openai。

上层只认 LLMResult，不认具体 SDK 的响应对象；
换供应商、换 SDK、加网关，都只改这个文件。
"""

import contextvars
import json
import os
import threading
import time
from collections import deque
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Callable

import instructor
from openai import APIConnectionError, APITimeoutError, DefaultHttpxClient, OpenAI
from pydantic import BaseModel

from backend.app.config import load_env_file
from backend.app.observability import span

DEFAULT_BASE_URL = "https://dashscope.aliyuncs.com/compatible-mode/v1"
DEFAULT_MODEL = "qwen-plus"


def fast_model() -> str | None:
    """轻量判别任务（如语义分诊、critic、摘要）的可选快模型，未配置时回退默认模型。"""
    value = (
        os.getenv("DASHSCOPE_FAST_MODEL", "").strip()
        or os.getenv("FAST_MODEL", "").strip()
    )
    return value or None
DEFAULT_TIMEOUT = 10.0  # 单次尝试的超时，不是整次调用的预算
DEFAULT_MAX_RETRIES = 1  # 运输层重试交给 SDK，内容层修复留给 instructor


@dataclass(frozen=True)
class ToolCallRequest:
    """模型发起的一次原生 Function Calling 工具调用请求。"""

    id: str
    name: str
    arguments: dict


@dataclass(frozen=True)
class LLMResult:
    """一次模型调用的归一化结果。"""

    content: str
    model: str
    input_tokens: int | None
    output_tokens: int | None
    latency_ms: int
    cost_estimate: float | None
    tool_calls: tuple[ToolCallRequest, ...] = ()
    cached_input_tokens: int | None = None


class LLMError(RuntimeError):
    """模型调用失败。retryable 表示同一请求稍后重发是否有意义。"""

    def __init__(self, message: str, *, retryable: bool):
        super().__init__(message)
        self.retryable = retryable


def estimate_cost(
    input_tokens: int | None,
    output_tokens: int | None,
    *,
    price_input_per_1k: float | None = None,
    price_output_per_1k: float | None = None,
) -> float | None:
    """按环境变量里的单价估算成本；拿不到用量或单价时返回 None，不瞎猜价格。

    judge 与业务模型单价不同时，由调用方显式传入单价。
    """
    if input_tokens is None and output_tokens is None:
        # 供应商没返回 usage：没有用量就没有成本，不能记成 0。
        return None
    price_in = price_input_per_1k
    price_out = price_output_per_1k
    if price_in is None:
        price_in = os.getenv("MODEL_PRICE_INPUT_PER_1K")
    if price_out is None:
        price_out = os.getenv("MODEL_PRICE_OUTPUT_PER_1K")
    if not price_in or not price_out:
        return None
    try:
        return round(
            (input_tokens or 0) / 1000 * float(price_in)
            + (output_tokens or 0) / 1000 * float(price_out),
            6,
        )
    except (TypeError, ValueError):
        return None


_client: OpenAI | None = None


class RequestBudget:
    """单进程滑动窗口。按实际出站请求计数，包含识图、结构化校验和 SDK 重试。"""

    def __init__(self, limit: int, clock=time.monotonic):
        if limit < 1:
            raise ValueError("MODEL_REQUESTS_PER_HOUR 必须为正整数")
        self.limit = limit
        self._clock = clock
        self._times = deque()
        self._lock = threading.Lock()

    def retry_after(self, *, reserve: bool = False) -> int:
        with self._lock:
            now = self._clock()
            while self._times and self._times[0] <= now - 3600:
                self._times.popleft()
            if len(self._times) >= self.limit:
                return 1 + int(self._times[0] + 3600 - now)
            if reserve:
                self._times.append(now)
            return 0

    def before_request(self, request) -> None:
        if self.retry_after(reserve=True):
            raise LLMError("本小时模型请求额度已用完", retryable=False)


def configure_hosted_client(api_key: str, budget: RequestBudget) -> None:
    """仅在公网单进程服务启动时调用，确保所有工作线程复用同一额度。"""
    global _client, _structured_client
    _client = OpenAI(
        api_key=api_key,
        base_url=os.getenv("DASHSCOPE_BASE_URL", DEFAULT_BASE_URL),
        max_retries=DEFAULT_MAX_RETRIES,
        http_client=DefaultHttpxClient(
            event_hooks={"request": [budget.before_request]}, follow_redirects=False
        ),
    )
    _structured_client = None


def get_client() -> OpenAI:
    """懒加载单例。测试时通过 chat(client=...) 注入假对象，不走这里。"""
    global _client
    if _client is None:
        load_env_file()
        api_key = os.getenv("DASHSCOPE_API_KEY")
        if not api_key:
            raise LLMError("缺少 DASHSCOPE_API_KEY", retryable=False)
        _client = OpenAI(
            api_key=api_key,
            base_url=os.getenv("DASHSCOPE_BASE_URL", DEFAULT_BASE_URL),
            max_retries=DEFAULT_MAX_RETRIES,
        )
    return _client


def _is_retryable(exc: Exception) -> bool:
    """判断这个错误再试一次有没有意义。"""
    status = getattr(exc, "status_code", None)
    if status is None:
        # 没有状态码不代表都能重试：只认网络类异常，代码 bug 重试也没用。
        return isinstance(exc, (APIConnectionError, APITimeoutError))
    return status in (408, 429) or status >= 500


_structured_client = None


def _llm_span_attributes(
    *,
    model: str,
    operation: str,
    temperature: float,
    max_tokens: int,
    prompt_name: str = "",
    prompt_version: str = "",
) -> dict:
    """按 OpenTelemetry GenAI 语义命名，换观测平台时映射关系不变。"""
    attributes = {
        "gen_ai.system": "dashscope",
        "gen_ai.operation.name": operation,
        "gen_ai.request.model": model,
        "gen_ai.request.temperature": temperature,
        "gen_ai.request.max_tokens": max_tokens,
    }
    if prompt_name:
        attributes["prompt.name"] = prompt_name
    if prompt_version:
        attributes["prompt.version"] = prompt_version
    return attributes


def _cached_input_tokens(usage) -> int | None:
    """读取供应商返回的缓存命中输入 token；字段缺失返回 None。"""
    if usage is None:
        return None
    details = (
        usage.get("prompt_tokens_details")
        if isinstance(usage, dict)
        else getattr(usage, "prompt_tokens_details", None)
    )
    candidates = []
    if details is not None:
        candidates.append(
            details.get("cached_tokens")
            if isinstance(details, dict)
            else getattr(details, "cached_tokens", None)
        )
    for name in ("prompt_cache_hit_tokens", "cached_tokens"):
        candidates.append(
            usage.get(name) if isinstance(usage, dict) else getattr(usage, name, None)
        )
    for value in candidates:
        if value is not None:
            try:
                return int(value)
            except (TypeError, ValueError):
                return None
    return None


def _record_usage(record, result: LLMResult) -> None:
    """把用量写进当前 span；拿不到的值不写，避免出现误导性的 null。"""
    record.attributes["gen_ai.response.model"] = result.model
    if result.input_tokens is not None:
        record.attributes["gen_ai.usage.input_tokens"] = result.input_tokens
    if result.output_tokens is not None:
        record.attributes["gen_ai.usage.output_tokens"] = result.output_tokens
    if result.cached_input_tokens is not None:
        record.attributes["llm.cached_input_tokens"] = result.cached_input_tokens
    if result.cost_estimate is not None:
        record.attributes["llm.cost_estimate"] = result.cost_estimate
    record.attributes["llm.latency_ms"] = result.latency_ms


def get_structured_client():
    """instructor 包装同一个 OpenAI 客户端，共享地址、Key 和运输层重试。"""
    global _structured_client
    if _structured_client is None:
        _structured_client = instructor.from_openai(get_client(), mode=instructor.Mode.JSON)
    return _structured_client


def chat_structured(
    messages: list[dict],
    response_model: type[BaseModel],
    *,
    model: str | None = None,
    max_retries: int = 2,
    max_tokens: int = 800,
    temperature: float = 0.0,
    timeout: float = DEFAULT_TIMEOUT,
    structured_client=None,
    prompt_name: str = "",
    prompt_version: str = "",
    price_input_per_1k: float | None = None,
    price_output_per_1k: float | None = None,
) -> tuple[BaseModel, LLMResult]:
    """请求结构化输出，返回（校验后的对象, 归一化用量）。

    max_retries 是内容层重试：校验失败时把错误回喂模型。
    注意：只统计最后一次成功尝试的 usage，失败重试的 token 不在其中。
    """
    active_client = structured_client or get_structured_client()
    active_model = model or os.getenv("DASHSCOPE_MODEL", DEFAULT_MODEL)
    attributes = _llm_span_attributes(
        model=active_model,
        operation="chat",
        temperature=temperature,
        max_tokens=max_tokens,
        prompt_name=prompt_name,
        prompt_version=prompt_version,
    )

    with span("llm.chat_structured", kind="llm", attributes=attributes) as record:
        started = time.perf_counter()
        try:
            parsed, completion = active_client.chat.completions.create_with_completion(
                model=active_model,
                messages=messages,
                response_model=response_model,
                max_retries=max_retries,
                max_tokens=max_tokens,
                temperature=temperature,
                timeout=timeout,
                extra_body={"enable_thinking": False},
            )
        except Exception as exc:
            # 失败原因留在 span 上；异常仍按原有契约包装成 LLMError。
            record.attributes["error.retryable"] = _is_retryable(exc)
            raise LLMError(
                f"结构化输出失败：{type(exc).__name__}",
                retryable=_is_retryable(exc),
            ) from exc

        latency_ms = round((time.perf_counter() - started) * 1000)
        choices = getattr(completion, "choices", None)
        usage = getattr(completion, "usage", None)
        input_tokens = getattr(usage, "prompt_tokens", None)
        output_tokens = getattr(usage, "completion_tokens", None)

        result = LLMResult(
            content=choices[0].message.content if choices else "",
            model=getattr(completion, "model", None) or active_model,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            latency_ms=latency_ms,
            cost_estimate=estimate_cost(
                input_tokens,
                output_tokens,
                price_input_per_1k=price_input_per_1k,
                price_output_per_1k=price_output_per_1k,
            ),
            cached_input_tokens=_cached_input_tokens(usage),
        )
        _record_usage(record, result)
        return parsed, result


def chat(
    messages: list[dict],
    *,
    model: str | None = None,
    response_format: dict | None = None,
    max_tokens: int = 512,
    temperature: float = 0.0,
    timeout: float = 30.0,
    client: OpenAI | None = None,
    prompt_name: str = "",
    prompt_version: str = "",
) -> LLMResult:
    """发一次模型请求，把响应归一化成 LLMResult。"""
    active_client = client or get_client()
    active_model = model or os.getenv("DASHSCOPE_MODEL", DEFAULT_MODEL)
    attributes = _llm_span_attributes(
        model=active_model,
        operation="chat",
        temperature=temperature,
        max_tokens=max_tokens,
        prompt_name=prompt_name,
        prompt_version=prompt_version,
    )

    kwargs = {
        "model": active_model,
        "messages": messages,
        "max_tokens": max_tokens,
        "temperature": temperature,
        "timeout": timeout,
        # 显式关闭思考模式，锁定非思考输出价；否则供应商默认值变化会直接抬高成本。
        "extra_body": {"enable_thinking": False},
    }
    if response_format is not None:
        kwargs["response_format"] = response_format

    with span("llm.chat", kind="llm", attributes=attributes) as record:
        started = time.perf_counter()
        try:
            response = active_client.chat.completions.create(**kwargs)
        except Exception as exc:
            record.attributes["error.retryable"] = _is_retryable(exc)
            # 只暴露异常类型，不带 messages 和 Key，避免敏感内容进日志。
            raise LLMError(
                f"模型调用失败：{type(exc).__name__}",
                retryable=_is_retryable(exc),
            ) from exc

        latency_ms = round((time.perf_counter() - started) * 1000)
        choices = getattr(response, "choices", None)
        if not choices:
            record.attributes["error.retryable"] = False
            raise LLMError("模型返回空 choices", retryable=False)

        usage = getattr(response, "usage", None)
        input_tokens = getattr(usage, "prompt_tokens", None)
        output_tokens = getattr(usage, "completion_tokens", None)
        result = LLMResult(
            content=choices[0].message.content or "",
            model=getattr(response, "model", None) or active_model,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            latency_ms=latency_ms,
            cost_estimate=estimate_cost(input_tokens, output_tokens),
            cached_input_tokens=_cached_input_tokens(usage),
        )
        _record_usage(record, result)
        return result


_stream_emitter: contextvars.ContextVar[Callable[[str], None] | None] = (
    contextvars.ContextVar("llm_stream_emitter", default=None)
)
_thinking_emitter: contextvars.ContextVar[Callable[[dict], None] | None] = (
    contextvars.ContextVar("llm_thinking_emitter", default=None)
)


@contextmanager
def use_stream_emitter(emitter: Callable[[str], None] | None):
    """在当前执行上下文绑定增量文本发射器，用于 SSE 实时推字。"""
    token = _stream_emitter.set(emitter)
    try:
        yield
    finally:
        _stream_emitter.reset(token)


def get_stream_emitter() -> Callable[[str], None] | None:
    return _stream_emitter.get()


@contextmanager
def use_thinking_emitter(emitter: Callable[[dict], None] | None):
    """在当前执行上下文绑定思维链阶段发射器，用于 SSE 实时推送检索进展。"""
    token = _thinking_emitter.set(emitter)
    try:
        yield
    finally:
        _thinking_emitter.reset(token)


def emit_thinking_event(payload: dict) -> None:
    emitter = _thinking_emitter.get()
    if emitter is not None:
        emitter(payload)


def chat_stream(
    messages: list[dict],
    *,
    model: str | None = None,
    max_tokens: int = 700,
    temperature: float = 0.2,
    timeout: float = DEFAULT_TIMEOUT,
    client: OpenAI | None = None,
    on_delta: Callable[[str], None] | None = None,
    prompt_name: str = "",
    prompt_version: str = "",
) -> LLMResult:
    """流式调用模型，每收到文本增量即回调 on_delta，最终返回完整 LLMResult。"""
    active_client = client or get_client()
    active_model = model or os.getenv("DASHSCOPE_MODEL", DEFAULT_MODEL)
    attributes = _llm_span_attributes(
        model=active_model,
        operation="chat_stream",
        temperature=temperature,
        max_tokens=max_tokens,
        prompt_name=prompt_name,
        prompt_version=prompt_version,
    )

    kwargs = {
        "model": active_model,
        "messages": messages,
        "max_tokens": max_tokens,
        "temperature": temperature,
        "timeout": timeout,
        "stream": True,
        "stream_options": {"include_usage": True},
        "extra_body": {"enable_thinking": False},
    }

    with span("llm.chat_stream", kind="llm", attributes=attributes) as record:
        started = time.perf_counter()
        chunks: list[str] = []
        input_tokens: int | None = None
        output_tokens: int | None = None
        cached_input_tokens: int | None = None
        model_name = active_model
        try:
            stream = active_client.chat.completions.create(**kwargs)
            for part in stream:
                if getattr(part, "model", None):
                    model_name = part.model
                part_usage = getattr(part, "usage", None)
                if part_usage is not None:
                    input_tokens = getattr(part_usage, "prompt_tokens", input_tokens)
                    output_tokens = getattr(part_usage, "completion_tokens", output_tokens)
                    part_cached = _cached_input_tokens(part_usage)
                    if part_cached is not None:
                        cached_input_tokens = part_cached
                choices = getattr(part, "choices", None) or []
                if not choices:
                    continue
                delta = getattr(choices[0].delta, "content", None) or ""
                if delta:
                    chunks.append(delta)
                    if on_delta is not None:
                        on_delta(delta)
        except Exception as exc:
            record.attributes["error.retryable"] = _is_retryable(exc)
            raise LLMError(
                f"模型流式调用失败：{type(exc).__name__}",
                retryable=_is_retryable(exc),
            ) from exc

        latency_ms = round((time.perf_counter() - started) * 1000)
        result = LLMResult(
            content="".join(chunks),
            model=model_name,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            latency_ms=latency_ms,
            cost_estimate=estimate_cost(input_tokens, output_tokens),
            cached_input_tokens=cached_input_tokens,
        )
        _record_usage(record, result)
        return result


def _parse_tool_calls(message: object) -> tuple[ToolCallRequest, ...]:
    """把 OpenAI / DashScope 返回的 message.tool_calls 归一化为 ToolCallRequest 元组。"""
    raw_calls = getattr(message, "tool_calls", None) or []
    parsed: list[ToolCallRequest] = []
    for call in raw_calls:
        fn = getattr(call, "function", None)
        name = str(getattr(fn, "name", "") or "").strip()
        if not name:
            continue
        raw_args = getattr(fn, "arguments", None)
        args: dict = {}
        if isinstance(raw_args, dict):
            args = raw_args
        elif isinstance(raw_args, str) and raw_args.strip():
            try:
                loaded = json.loads(raw_args)
                if isinstance(loaded, dict):
                    args = loaded
            except json.JSONDecodeError:
                args = {}
        parsed.append(
            ToolCallRequest(
                id=str(getattr(call, "id", "") or ""),
                name=name,
                arguments=args,
            )
        )
    return tuple(parsed)


def chat_with_tools(
    messages: list[dict],
    *,
    tools: list[dict] | None = None,
    tool_choice: str | dict = "auto",
    model: str | None = None,
    max_tokens: int = 800,
    temperature: float = 0.0,
    timeout: float = 30.0,
    client: OpenAI | None = None,
    prompt_name: str = "",
    prompt_version: str = "",
) -> LLMResult:
    """带原生 Function Calling 的单次模型请求：可返回纯文本或 tool_calls。"""
    active_client = client or get_client()
    active_model = model or os.getenv("DASHSCOPE_MODEL", DEFAULT_MODEL)
    attributes = _llm_span_attributes(
        model=active_model,
        operation="chat_with_tools",
        temperature=temperature,
        max_tokens=max_tokens,
        prompt_name=prompt_name,
        prompt_version=prompt_version,
    )

    kwargs = {
        "model": active_model,
        "messages": messages,
        "max_tokens": max_tokens,
        "temperature": temperature,
        "timeout": timeout,
        "extra_body": {"enable_thinking": False},
    }
    if tools:
        kwargs["tools"] = tools
        kwargs["tool_choice"] = tool_choice

    with span("llm.chat_with_tools", kind="llm", attributes=attributes) as record:
        started = time.perf_counter()
        try:
            response = active_client.chat.completions.create(**kwargs)
        except Exception as exc:
            record.attributes["error.retryable"] = _is_retryable(exc)
            raise LLMError(
                f"模型调用失败：{type(exc).__name__}",
                retryable=_is_retryable(exc),
            ) from exc

        latency_ms = round((time.perf_counter() - started) * 1000)
        choices = getattr(response, "choices", None)
        if not choices:
            record.attributes["error.retryable"] = False
            raise LLMError("模型返回空 choices", retryable=False)

        msg = choices[0].message
        tool_calls = _parse_tool_calls(msg)
        usage = getattr(response, "usage", None)
        input_tokens = getattr(usage, "prompt_tokens", None)
        output_tokens = getattr(usage, "completion_tokens", None)
        result = LLMResult(
            content=getattr(msg, "content", None) or "",
            model=getattr(response, "model", None) or active_model,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            latency_ms=latency_ms,
            cost_estimate=estimate_cost(input_tokens, output_tokens),
            tool_calls=tool_calls,
            cached_input_tokens=_cached_input_tokens(usage),
        )
        _record_usage(record, result)
        return result
