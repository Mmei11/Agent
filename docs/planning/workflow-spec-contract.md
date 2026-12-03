# WorkflowSpec / HookBus / Respond 契约规范（R1）

> 日期：2026-12-03
> 状态：R1 契约定稿
> 关联设计：`docs/planning/pi-inspired-workflows.md`、`docs/planning/handoff-2026-12-03.md`

---

## 1. 目标与边界

R1 是 Pi 启发架构重构的第一阶段（契约层），目标是先把**核心运行时接口**定下来，不改变任何用户可见行为与现有 LangGraph 图拓扑：

- **核心极简**：`backend/app/core/` 只认识 `WorkflowSpec`、`TurnContext`、`Plan`、`Hook`、`RespondMessage`，不包含科室、红旗、OCR、药品等业务规则。
- **扩展外置**：安全检查（`final_check`、`output_rail`、`critic`）通过 `HookBus` 的 `post_output` 阶段外置挂载。
- **行为不变**：现有 `output()` 与 `task_output()` 内部改为调用 `respond` 适配器；全量 735 tests 输出保持一致。
- **安全可回退**：提供开关 `WORKFLOW_CORE`（默认 `"1"`，设为 `"0"` 时立即回退到旧路径）。

---

## 2. 核心数据结构（`backend/app/core/contracts.py`）

### 2.1 `WorkflowSpec`

描述一个工作流插件的静态契约：

```python
@dataclass(frozen=True)
class WorkflowSpec:
    name: str
    input_schema: type[BaseModel] | None = None
    state_schema: type[BaseModel] | None = None
    plan_schema: type[BaseModel] | None = None
    system_prompt: str = ""
    tools: frozenset[str] = frozenset()
    hooks: tuple[Hook, ...] = ()
    render_question: Callable[[TurnContext, dict], dict] | None = None
    render_response: Callable[[TurnContext, Plan], RespondMessage] | None = None
    eval_set: str = ""
```

- `name`：工作流唯一标识（如 `health_qa`、`deep_search`、`report`、`drug`）。
- `tools`：允许该工作流调用的工具白名单。
- `hooks`：该工作流挂载的钩子列表（安全类 hook 不可被工作流绕过）。
- `render_response`：将 `TurnContext + Plan` 渲染为统一 `RespondMessage`；缺省时由 `respond` 使用通用渲染器兜底。

### 2.2 `TurnContext`

一次响应或 hook 执行时的只读/受控上下文快照：

```python
class TurnContext(BaseModel):
    session_id: str = ""
    turn_id: int = 0
    mode: str = "health_qa"
    user_message: str = ""
    state: Any = None
    attachments: list[dict] = Field(default_factory=list)
    tool_results: dict[str, Any] = Field(default_factory=dict)
    risk_flags: list[str] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)
```

### 2.3 `Plan`

核心循环与渲染器之间的统一计划对象：

```python
class Plan(BaseModel):
    action: Literal["tool", "respond", "ask"] = "respond"
    tool_name: str = ""
    tool_args: dict[str, Any] = Field(default_factory=dict)
    assessment: str = ""
    advice: list[dict[str, Any]] = Field(default_factory=list)
    warning: str = ""
    question: dict[str, Any] | None = None
    meta: dict[str, Any] = Field(default_factory=dict)
```

- R1 阶段：`output()` 和 `task_output()` 将当前计算好的结构化结果（`final_result` / `task_result`）与渲染文案封装进 `Plan(action="respond", meta=...)` 交给 `respond`。
- R2 阶段：`health_qa` planner 直接产出 `Plan`，`respond` 负责渲染与 `pending_question` 写入。

### 2.4 `RespondMessage`

统一输出信封，保证“一条 agent 消息，不拆成两条”：

```python
class ContentBlock(BaseModel):
    type: Literal["assessment", "advice", "warning", "text", "table", "list", "citation"] = "text"
    title: str = ""
    content: str = ""
    condition: str = ""
    items: list[Any] = Field(default_factory=list)

class PendingQuestion(BaseModel):
    slot: str
    text: str
    why: str = ""
    impact: Literal["disposition", "department"]
    options: list[str] = Field(default_factory=list)
    source: str = ""
    asked_turn: int = 0
    expires_turn: int = 0

class RespondMessage(BaseModel):
    message_id: str = ""
    role: Literal["agent"] = "agent"
    mode: str = "health_qa"
    status: Literal["completed", "risk", "need_more_info", "error"] = "completed"
    text: str = ""
    blocks: list[ContentBlock] = Field(default_factory=list)
    question: PendingQuestion | None = None
    suggested_replies: list[str] = Field(default_factory=list)
    final_result: dict[str, Any] = Field(default_factory=dict)
    task_result: dict[str, Any] = Field(default_factory=dict)
    meta: dict[str, Any] = Field(default_factory=dict)
```

约束（R1 定义，R2 全面启用）：
- `question` 不为空时，`impact` 只能是 `disposition` 或 `department`，且 `suggested_replies` 与 `question.options` 保持一致。
- `status` 覆盖四种结果：`completed`、`risk`、`need_more_info`、`error`。

---

## 3. `HookBus` 契约（`backend/app/core/hooks.py`）

### 3.1 阶段与失败策略

```python
HookStage = Literal["pre_input", "pre_model", "pre_tool", "post_tool", "post_output"]
FailurePolicy = Literal["fail_close", "fail_open"]
```

- **执行顺序**：同一 `stage` 内按 `priority` **升序**执行；`priority` 相同时按**注册顺序**执行。
- **失败策略**：
  - `fail_close`（安全类 hook：PII、红旗、输出边界）：hook 抛出异常时，立即转为 `block`（或由 bus 返回安全兜底结果），**阻断后续 hook**。
  - `fail_open`（观测/辅助类 hook：trace、audit、metrics、超时可跳过的异步复核）：hook 抛出异常时记录错误并继续执行下一个 hook。
- **动作语义**（`HookResult.action`）：
  - `pass`：放行，继续下一个 hook；若携带 `payload` 可合并观测信息。
  - `replace`：替换当前消息/载荷（如追加/改写安全文案），并把新载荷传给后续 hook 继续校验。
  - `block`：立即停止执行后续 hook，由调用方切换为安全兜底输出。

### 3.2 结构定义

```python
@dataclass(frozen=True)
class HookResult:
    action: Literal["pass", "block", "replace"] = "pass"
    payload: Any = None
    reason: str = ""
    rule: str = ""
    trace: dict[str, Any] = field(default_factory=dict)

@dataclass(frozen=True)
class HookEvent:
    stage: HookStage
    context: TurnContext
    payload: Any = None

@dataclass(frozen=True)
class Hook:
    name: str
    stage: HookStage
    handler: Callable[[HookEvent], HookResult]
    priority: int = 100
    failure_policy: FailurePolicy = "fail_close"
    enabled: Callable[[TurnContext], bool] | None = None
```

`HookBus.run(stage, context, payload)` 返回 `HookBusOutcome`：
- `blocked: bool`
- `payload: Any`（最终载荷，可能被 `replace` 或 `block` 更新）
- `reason: str`
- `rule: str`
- `traces: list[dict[str, Any]]`（每个执行过的 hook 的审计摘要）
- `errors: list[dict[str, Any]]`（`fail_open` 捕获到的异常记录）

---

## 4. `respond` 适配器契约（`backend/app/core/respond.py`）

`respond(ctx: TurnContext, plan: Plan, *, spec: WorkflowSpec | None = None, bus: HookBus | None = None) -> RespondOutcome`

执行流程：
1. **render**：优先调用 `spec.render_response(ctx, plan)`，否则使用默认渲染逻辑构造 `RespondMessage`。
2. **post_output hooks**：若传入 `bus`，运行 `bus.run("post_output", ctx, message)`：
   - 若被 `block`：将 `message.status` 设为 `"error"`、`message.text` 替换为安全兜底文案、`message.final_result` 替换为错误结构化结果、`message.question = None`。
   - 若被 `replace`：采用替换后的 `RespondMessage`。
3. **commit**：产出标准化的状态更新载荷：
   - `rendered_text`: 最终给用户的文本
   - `final_result`: 结构化问诊/任务结果
   - `task_result`: 四入口统一信封（如有）
   - `conversation_entry`: 单条 agent 消息对象
   - `pending_question`: 若 `message.question` 存在则序列化，否则为 `None`
   - `hook_traces` / `hook_errors`: 供节点写入 `trace`

### 四种结果映射

| 状态 | 含义 | `RespondMessage.status` |
|---|---|---|
| 正常完成 | 医疗问诊完成或深度搜索成功 | `completed` |
| 风险/含糊/拒绝 | 命中红旗、急诊、含糊提示或越狱拒绝 | `risk` |
| 需补充信息 | 报告/药盒缺少文件、需重拍或深度搜索需更具体问题 | `need_more_info` |
| 失败/被拦截 | 工具不可用、安全边界拦截或 critic 否决 | `error` |

---

## 5. R1 适配器接入与开关

- `backend/app/core/safety_hooks.py`：把 `final_check`、`output_rail.check` 与 `critic` 的核心检查封装为标准 `Hook`：
  - `final_check_hook`（`priority=10`, `failure_policy="fail_close"`）
  - `output_rail_hook`（`priority=20`, `failure_policy="fail_close"`）
  - `critic_hook`（`priority=30`, `failure_policy="fail_open"`，与原 `critic.py` “超时/报错放行”语义一致）
- `output()` 与 `task_output()`：当 `WORKFLOW_CORE != "0"` 时走 `respond` 适配器；`WORKFLOW_CORE == "0"` 时直接走原有内联逻辑，保证零风险回退。
- `critic` 图节点在 R1 保留在图中以维持 14 节点拓扑不变；当 `output()` 已在 `respond` 内通过 `post_output` hook 执行过 critic 时，节点可跳过重复模型调用或保持幂等。

---

## 6. R1 验收清单

1. `docs/planning/workflow-spec-contract.md` 定稿。
2. `backend/app/core/` 落地 `contracts.py`、`hooks.py`、`respond.py`、`registry.py`、`safety_hooks.py`。
3. `HookBus` 单测覆盖：优先级顺序、`block` 短路、`replace` 传递、`fail_close` 阻断、`fail_open` 放行。
4. `respond` 单测覆盖：`completed` / `risk` / `need_more_info` / `error` 四种结果。
5. `WORKFLOW_CORE=0` 回退单测通过。
6. 全量测试 `uv run pytest -q` 全绿（735+ passed）。
