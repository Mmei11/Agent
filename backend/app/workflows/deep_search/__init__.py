"""deep_search 工作流插件。"""

from backend.app.workflows.deep_search.workflow import (
    DEEP_SEARCH_WORKFLOW,
    run_deep_search,
)

__all__ = ["DEEP_SEARCH_WORKFLOW", "run_deep_search"]
