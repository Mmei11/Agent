"""仅列出实际参与运行控制的特性开关。"""

from __future__ import annotations

import os

FEATURE_FLAG_DEFAULTS: dict[str, str] = {
    "NATIVE_TOOL_LOOP_ENABLED": "1",
    "EVENT_LOG_ENABLED": "1",
}


def is_flag_enabled(name: str, default: str | None = None) -> bool:
    """读取布尔特性开关：默认开启（"1"），仅当显式设为 "0" 时关闭回退。"""
    fallback = default if default is not None else FEATURE_FLAG_DEFAULTS.get(name, "1")
    raw = os.getenv(name, fallback)
    return (raw or "").strip() != "0"


def event_log_enabled() -> bool:
    """EVENT_LOG_ENABLED=1（默认）启用事件日志双写；=0 时关闭，checkpoint 仍为唯一状态源。"""
    return is_flag_enabled("EVENT_LOG_ENABLED")


def native_tool_loop_enabled() -> bool:
    """NATIVE_TOOL_LOOP_ENABLED=1（默认）启用原生 Function Calling 多轮工具循环。"""
    return is_flag_enabled("NATIVE_TOOL_LOOP_ENABLED")


def get_feature_flags() -> dict[str, bool]:
    """返回所有核心特性开关的当前生效状态。"""
    return {
        "NATIVE_TOOL_LOOP_ENABLED": native_tool_loop_enabled(),
        "EVENT_LOG_ENABLED": event_log_enabled(),
    }
