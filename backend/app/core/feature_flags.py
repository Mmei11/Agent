"""R5 统一特性开关管理：确保核心运行开关默认开启且支持 "0" 平稳回退。"""

from __future__ import annotations

import os

FEATURE_FLAG_DEFAULTS: dict[str, str] = {
    "WORKFLOW_CORE": "1",
    "HEALTH_QA_ANSWER_FIRST": "1",
    "EVENT_LOG_ENABLED": "1",
}


def is_flag_enabled(name: str, default: str | None = None) -> bool:
    """读取布尔特性开关：默认开启（"1"），仅当显式设为 "0" 时关闭回退。"""
    fallback = default if default is not None else FEATURE_FLAG_DEFAULTS.get(name, "1")
    raw = os.getenv(name, fallback)
    return (raw or "").strip() != "0"


def workflow_core_enabled() -> bool:
    """WORKFLOW_CORE=1（默认）走统一 Respond/HookBus 核心；=0 时回退旧节点内联路径。"""
    return is_flag_enabled("WORKFLOW_CORE", "1")


def health_qa_answer_first_enabled() -> bool:
    """HEALTH_QA_ANSWER_FIRST=1（默认）走先答后问；=0 时回退旧固定追问与默认科室路径。"""
    return is_flag_enabled("HEALTH_QA_ANSWER_FIRST", "1")


def event_log_enabled() -> bool:
    """EVENT_LOG_ENABLED=1（默认）启用事件日志双写；=0 时关闭，checkpoint 仍为唯一状态源。"""
    return is_flag_enabled("EVENT_LOG_ENABLED", "1")


def native_tool_loop_enabled() -> bool:
    """NATIVE_TOOL_LOOP_ENABLED=1（默认）启用原生 Function Calling 多轮工具循环。"""
    return is_flag_enabled("NATIVE_TOOL_LOOP_ENABLED", "1")


def get_feature_flags() -> dict[str, bool]:
    """返回所有核心特性开关的当前生效状态。"""
    return {
        "WORKFLOW_CORE": workflow_core_enabled(),
        "HEALTH_QA_ANSWER_FIRST": health_qa_answer_first_enabled(),
        "EVENT_LOG_ENABLED": event_log_enabled(),
    }
