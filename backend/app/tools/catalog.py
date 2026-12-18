"""Phase C：工具目录。

决策层、执行层和 MCP 都从同一份目录读取工具声明，避免三处各写一份。
目录只把“只读工具”暴露给模型；写入/敏感工具可以注册，但不会被自动选择。
"""

from __future__ import annotations

import json
from typing import Iterable

from backend.app.tools.contract import ToolResult, ToolSpec, clip_summary
from backend.app.tools.knowledge_tools import KNOWLEDGE_TOOL_SPECS
from backend.app.tools.medical_zh_tools import MEDICAL_ZH_TOOL_SPECS


class ToolCatalog:
    """工具的单一登记处。"""

    def __init__(self, specs: Iterable[ToolSpec] = ()):
        self._specs: dict[str, ToolSpec] = {}
        for spec in specs:
            self.register(spec)

    def register(self, spec: ToolSpec) -> None:
        if spec.name in self._specs:
            raise ValueError(f"工具重复注册：{spec.name}")
        self._specs[spec.name] = spec

    def get(self, name: str) -> ToolSpec | None:
        return self._specs.get(name)

    def names(self) -> list[str]:
        return sorted(self._specs)

    def all(self) -> list[ToolSpec]:
        return [self._specs[name] for name in self.names()]

    def auto_callable(self, *, include_on_request: bool = True) -> list[ToolSpec]:
        return [
            spec
            for spec in self.all()
            if spec.auto_callable
            and (include_on_request or spec.activation == "auto")
        ]

    def prompt_entries(self, *, include_on_request: bool = True) -> list[dict]:
        """给模型看的工具清单：只含允许自动调用的工具。"""
        return [
            {
                "name": spec.name,
                "description": spec.description,
                "risk_class": spec.risk_class,
                "scope": spec.scope,
                "activation": spec.activation,
                "input_schema": spec.params_model.model_json_schema(),
            }
            for spec in self.auto_callable(include_on_request=include_on_request)
        ]

    def openai_tools(
        self,
        *,
        allowed_names: Iterable[str] | None = None,
        include_external: bool = False,
        external_names: Iterable[str] | None = None,
        include_on_request: bool = True,
    ) -> list[dict]:
        """导出 OpenAI / DashScope Function Calling 标准格式的 tools Schema 列表。"""
        allow_set = set(allowed_names) if allowed_names is not None else None
        external_allow = set(external_names) if external_names is not None else None
        items: list[dict] = []
        for spec in self.auto_callable(include_on_request=include_on_request):
            if (
                spec.scope == "external"
                and external_allow is not None
                and spec.name not in external_allow
            ):
                continue
            if allow_set is not None:
                in_whitelist = spec.name in allow_set
                is_allowed_external = include_external and spec.scope == "external"
                if not (in_whitelist or is_allowed_external):
                    continue
            items.append(
                {
                    "type": "function",
                    "function": {
                        "name": spec.name,
                        "description": spec.description,
                        "parameters": spec.params_model.model_json_schema(),
                    },
                }
            )
        return items

    def call(self, name: str, params: dict) -> ToolResult:
        spec = self.get(name)
        if spec is None:
            return ToolResult(
                ok=False,
                name=name,
                error=f"未注册的工具：{name}",
                error_kind="invalid_params",
            )
        return spec.call(params)


DEFAULT_CATALOG = ToolCatalog(
    [*KNOWLEDGE_TOOL_SPECS.values(), *MEDICAL_ZH_TOOL_SPECS.values()]
)


def prompt_tool_results(results: dict) -> dict[str, str]:
    """把原始工具结果压成可进 prompt 的摘要。

    state.tool_results 保留原文，渲染、出处和错误分支都要用；
    只有模型看到的这一份被压缩。
    """
    return {
        name: _summarize_one(name, data) for name, data in (results or {}).items()
    }


def _summarize_one(name: str, data) -> str:
    if isinstance(data, dict) and data.get("error"):
        return clip_summary(
            f"调用失败（{data.get('error_kind') or 'error'}）：{data['error']}"
        )

    spec = DEFAULT_CATALOG.get(name)
    if spec is not None and spec.summarize is not None and isinstance(data, dict):
        return clip_summary(spec.summarize(data))

    # 外部工具未提供摘要函数时的兜底：截断 JSON，至少不把整份结果带进 prompt。
    return clip_summary(json.dumps(data, ensure_ascii=False, default=str))
