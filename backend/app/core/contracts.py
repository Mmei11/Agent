"""核心工作流契约：WorkflowSpec、TurnContext、Plan、RespondMessage。

本模块不包含任何医疗业务规则（科室、红旗、OCR、药品），仅定义运行时结构。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Callable, Literal

from pydantic import BaseModel, Field, model_validator

if TYPE_CHECKING:
    from backend.app.core.hooks import Hook

RespondStatus = Literal["completed", "risk", "need_more_info", "error"]
BlockType = Literal["assessment", "advice", "warning", "text", "table", "list", "citation"]


class ContentBlock(BaseModel):
    """统一消息体中的内容块。"""

    type: BlockType = "text"
    title: str = ""
    content: str = ""
    condition: str = ""
    items: list[Any] = Field(default_factory=list)


class PendingQuestion(BaseModel):
    """单轮最多一个高信息增益问题。"""

    slot: str = Field(min_length=1)
    text: str = Field(min_length=1)
    why: str = ""
    impact: Literal["disposition", "department"]
    options: list[str] = Field(default_factory=list)
    source: str = ""
    asked_turn: int = 0
    expires_turn: int = 0


class RespondMessage(BaseModel):
    """统一输出信封：一条 agent 消息，包含正文、结构化块与可选问题卡。"""

    message_id: str = ""
    role: Literal["agent"] = "agent"
    mode: str = "health_qa"
    status: RespondStatus = "completed"
    text: str = ""
    blocks: list[ContentBlock] = Field(default_factory=list)
    question: PendingQuestion | None = None
    suggested_replies: list[str] = Field(default_factory=list)
    follow_up_prompts: list[str] = Field(default_factory=list)
    citations: list[dict[str, Any]] = Field(default_factory=list)
    final_result: dict[str, Any] = Field(default_factory=dict)
    task_result: dict[str, Any] = Field(default_factory=dict)
    meta: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _sync_replies_with_question(self) -> RespondMessage:
        if self.question is not None and not self.suggested_replies and self.question.options:
            self.suggested_replies = list(self.question.options)
        return self


class TurnContext(BaseModel):
    """一次响应或 hook 执行时的上下文快照。"""

    session_id: str = ""
    branch_id: str = "main"
    turn_id: int = 0
    mode: str = "health_qa"
    user_message: str = ""
    state: Any = None
    attachments: list[dict[str, Any]] = Field(default_factory=list)
    tool_results: dict[str, Any] = Field(default_factory=dict)
    risk_flags: list[str] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)


class Plan(BaseModel):
    """核心循环与渲染器之间的统一计划对象。"""

    action: Literal["tool", "respond", "ask"] = "respond"
    tool_name: str = ""
    tool_args: dict[str, Any] = Field(default_factory=dict)
    assessment: str = ""
    advice: list[dict[str, Any]] = Field(default_factory=list)
    warning: str = ""
    question: dict[str, Any] | None = None
    meta: dict[str, Any] = Field(default_factory=dict)


@dataclass(frozen=True)
class WorkflowSpec:
    """工作流插件的静态契约。"""

    name: str
    input_schema: type[BaseModel] | None = None
    state_schema: type[BaseModel] | None = None
    plan_schema: type[BaseModel] | None = None
    system_prompt: str = ""
    tools: frozenset[str] = field(default_factory=frozenset)
    hooks: tuple[Hook, ...] = ()
    render_question: Callable[[TurnContext, dict[str, Any]], dict[str, Any]] | None = None
    render_response: Callable[[TurnContext, Plan], RespondMessage] | None = None
    eval_set: str = ""
