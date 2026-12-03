"""WorkflowSpec 注册表：管理各入口对应的工作流契约。"""

from __future__ import annotations

from backend.app.core.contracts import WorkflowSpec


class WorkflowRegistry:
    """线程安全的内存工作流注册表。"""

    def __init__(self) -> None:
        self._specs: dict[str, WorkflowSpec] = {}

    def register(self, spec: WorkflowSpec) -> None:
        self._specs[spec.name] = spec

    def get(self, name: str) -> WorkflowSpec | None:
        return self._specs.get(name)

    def require(self, name: str) -> WorkflowSpec:
        spec = self.get(name)
        if spec is None:
            raise KeyError(f"Unknown workflow: {name}")
        return spec

    def list_names(self) -> list[str]:
        return sorted(self._specs)


DEFAULT_WORKFLOW_REGISTRY = WorkflowRegistry()
