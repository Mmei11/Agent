# Pi 启发的四工作流架构设计

> 日期：2026-12-03
> 目标：把当前“一个医疗大图 + 14 个节点”重构为“一个极简核心循环 + 四个工作流插件 + 外置 hooks + 可分支事件日志”。
> 不改医疗安全边界；不把 pi 的文件系统工具照搬过来。

---

## 0. 先校准：pi 的哪些东西能借，哪些不能

pi 的三条原则值得直接借：

1. **核心极简**：核心只知道“模型、工具、事件、预算”，不知道具体业务。
2. **扩展外置**：MCP、Subagent、护栏、日志都是 hook/extension，不污染核心循环。
3. **状态可分叉**：append-only 树形 JSONL，任意节点可以开新分支。

但有三处不能照搬：

- pi 的 `read/write/edit/bash` 是编码工具；我们的领域工具是科室、指南、红旗、OCR、药品说明书。
- pi 的 `modes/ TUI/Print/JSON/RPC` 是**交互传输模式**，不是我们的四类业务入口。四入口在 pi 的语境里更像“四个 workflow extension”。
- 医疗护栏不能是“可选热重载插件”。MCP/Subagent 可以热插拔，**红旗、PII、输出边界必须是不可绕过的强制 hook**。

一句话：**借 pi 的骨架，不借它的工具和业务语义。**

---

## 1. 目标分层

### Layer 3｜应用与工作流层

```text
Web UI / SSE / JSON API
        │
        ▼
entry_route（薄分发：mode + 附件校验）
        │
        ├─ health_qa workflow
        ├─ deep_search workflow
        ├─ report workflow
        └─ drug workflow
        │
        ▼
respond（统一渲染 + 强制输出 hooks）
```

四类工作流不是四个 agent，而是四份 **WorkflowSpec**：

| 字段 | 作用 |
|---|---|
| `name` / `input_schema` | 入口名与输入契约 |
| `state_schema` | 这个工作流自己的状态 |
| `plan_schema` | 模型本轮必须输出的计划结构 |
| `system_prompt` | 只放这个工作流的行为约束 |
| `tools` | 允许调用的工具白名单 |
| `protocols` | health_qa 专用的临床协议包 |
| `hooks` | pre_input / pre_model / pre_tool / post_tool / post_output |
| `render_question` / `render_result` | 追问与结果渲染 |
| `eval_set` | 这个工作流自己的回归集 |

### Layer 2｜核心运行时

```text
HookBus
  ├─ pre_input      PII / 越狱 / 文件校验
  ├─ pre_model      红旗硬闸门 / 预算 / 上下文装配
  ├─ pre_tool       工具白名单 / 参数 / 幂等
  ├─ post_tool      结果裁剪 / 失败分类 / 证据落账
  └─ post_output    不诊断 / 不处方 / 引用核对 / critic
        │
        ▼
AgentCore（一个循环，不包含医疗 rules）
  1. build_context(workflow, protocol, memory, tool_results)
  2. plan = model_plan(schema=workflow.plan_schema)
  3. plan.type == tool   → pre_tool → execute_tool → post_tool → 回到 2
     plan.type == ask    → workflow.render_question → post_output → 结束本轮
     plan.type == respond→ workflow.render_response（可带一个可选问题）→ post_output → 提交事件
        │
        ▼
SessionEventStore（append-only 树形事件）
Scheduler（队列 / 超时 / 取消 / 预算）
Durable（checkpoint / 恢复）
```

`respond` 可以携带一个可选 `question`，并写入 `pending_question`；`ask` 只保留给“必须先问才能给任何回答”的极少数流程。health_qa 默认走 `respond`，不是先 `ask` 再 `respond` 两次。

### Layer 1｜基础能力

- `llm`：chat / structured / vision / embeddings；模型路由与回退。
- `storage`：SQLite / Postgres / pgvector。
- `protocols`：YAML 协议包。
- `tools`：ToolSpec / MCP。
- `observability`：trace / audit / cost / latency。

---

## 2. 四路工作流设计

### 2.1 health_qa（answer-first，不强制填满字段）

```text
intake（Case Builder）→ safety hooks → protocol select
→ initial assessment（可先用部分信息）
→ tool（guideline / red_flag；department_route 仅在用户明确问科室时）
→ respond：条件化建议 + 一个“会改变处置”的确认问题（可为空）
→ 用户回答 → 重新评估 → respond / 结束
```

| 项 | 内容 |
|---|---|
| 状态 | `ClinicalCase`（阳性/阴性/归一化/证据）、`ProtocolRun`、`RiskState`、`Disposition`、`pending_question`、记忆卡 |
| 计划 | `{skill, action: tool/respond, assessment, advice, question, tool_name, tool_args}` |
| 工具 | `guideline_retrieve`、`red_flag_lookup`、会话记忆；`department_route` 标记为 on_request，仅在用户问科室/就医导航时调用 |
| 强制 hooks | PII/越狱；规则红旗 + 语义分诊；协议红旗；工具白名单；输出边界 + critic |
| 停止 | 处置已经稳定，剩下的不确定项不会再改变处置；或用户不回答时走安全兜底 |
| 特点 | 先给“假设 + 条件化建议 + 安全网”，只在必要时问一个问题；不强制三次追问 |

#### 追问策略：从“填表”改成“信息增益”

| 类别 | 规则 | 例子 |
|---|---|---|
| `must_ask` | 不问就无法安全处置 | 儿童发热的年龄；疑似卒中的发病时间；妊娠相关腹痛 |
| `ask_if` | 只有答案会改变处置/是否就医时才问 | 头痛是否伴神经体征；腹痛是否板状腹；发热是否伴颈项强直 |
| `never_ask` | 对处置没有影响，不占用对话 | 已经能给出安全建议时的精确部位、轻微程度细化 |

- 每轮最多 1 个问题；问题必须带 `why` 和 `impact`（disposition / department / none）。
- `impact=none` 时不允许问，直接在回答里给安全网：“如果出现 X，请立即就医”。
- 不要求调工具前收集齐 `required_fields`；`guideline_retrieve` 可以用主诉 + 关键鉴别信息先查。`department_route` 只在 `department_intent=true` 时调用，默认不查科室。
- 用户不回答也不阻塞：用最保守的分支给建议，下一次补充信息再重评估。

#### health_qa 的回答形状

```text
初步判断：根据目前信息，需要先排除 [红旗集群]，常见方向是 [假设]。
先确认：你有没有 [一个关键问题]？
  - 有 → [急诊/尽快就医]（用户问科室时再展开具体科室）
  - 没有 → [可先观察/自我照护边界] + [需要观察的红旗]
如果你不回答，先按“没有红旗”的安全网处理；出现 [红旗] 请立即就医。
```

这不是“先吓唬再问”，而是阿福那种**条件化建议 + 一个确认问题**：
既让用户马上拿到可执行信息，又不把“没问完”变成“不能回答”。

#### 2.1.1 respond 消息契约

**一条 agent 消息，不拆成两条。** 建议、条件分支、安全网、问题卡都在同一个消息对象里；问题卡在气泡内高亮，快捷选项在气泡下方。

```json
{
  "message_id": "evt_...",
  "role": "agent",
  "mode": "health_qa",
  "text": "先给你一个初步判断，再确认一个关键问题。",
  "blocks": [
    {
      "type": "assessment",
      "content": "持续几天的头痛，需要先排除突发剧烈、发热伴脖子硬、肢体无力或说话含糊。"
    },
    {
      "type": "advice",
      "condition": "如果有上述红旗",
      "content": "今天去急诊或神经内科，不要在家观察。"
    },
    {
      "type": "advice",
      "condition": "如果没有",
      "content": "常见方向是紧张性头痛，可以先休息、补水、避免强光，观察 24–48 小时。"
    },
    {
      "type": "warning",
      "content": "出现突发剧烈头痛、意识改变、肢体无力或说话含糊，请立即就医。"
    }
  ],
  "question": {
    "slot": "red_flags",
    "text": "你现在有没有发热、脖子硬、手脚无力或说话含糊？",
    "why": "这决定是否需要急诊，而不是普通门诊。",
    "impact": "disposition",
    "options": ["有", "没有", "说不清"],
    "source": "headache_protocol",
    "asked_turn": 1,
    "expires_turn": 3
  },
  "suggested_replies": ["有", "没有", "说不清"],
  "meta": {
    "disposition": "unknown",
    "department": "",
    "pending": true
  }
}
```

渲染规则：

| 部分 | 前端渲染 |
|---|---|
| `text` | 气泡首段，和 `blocks` 不重复 |
| `blocks` | 按顺序渲染：`assessment` 段落、`advice` 条件列表、`warning` 安全网、其他工作流可用 `list/table/citation` |
| `question` | 气泡内高亮问题卡：问题 + `why`；不单独发第二条消息 |
| `suggested_replies` | 气泡下方的快捷 chip；自由输入仍然允许 |
| `meta` | 不进气泡，供右侧状态栏/调试使用 |

约束：

- 每轮最多一个 `question`；`impact` 只能是 `disposition` 或 `department`。
- `impact=none` 时不允许生成问题，只能给安全网。
- `question` 与 `suggested_replies` 必须一致；没有问题时 `suggested_replies` 为空。
- 报告/药盒复用同一契约：报告用 `question` 让用户重拍/补页；药盒用 `question` 让用户确认“是这款吗”。
- 流式输出只追加到一个 `message_id`，不能因为“解答 + 问题”变成两个气泡。

#### 2.1.2 pending_question 生命周期

`pending_question` 是状态机字段，和消息里的 `question` 是同一个对象：

```python
pending_question = {
    "slot": "red_flags",
    "text": "...",
    "why": "...",
    "impact": "disposition",
    "options": ["有", "没有", "说不清"],
    "source": "headache_protocol",
    "asked_turn": 1,
    "expires_turn": 3,
}
```

| 时机 | 行为 |
|---|---|
| `respond` 生成问题 | 同时写消息 `question` 和状态 `pending_question` |
| 下一轮 `intake` | 读取 `pending_question`，把本轮短回答优先绑定到 `slot`；仍照常抽字段 |
| 回答命中 | 清空 `pending_question`，继续评估/回答 |
| 用户换了话题 | 正常回答新话题；保留问题卡到 `expires_turn`，但不重复追问 |
| 到期未答 | 清空 `pending_question`；上一条消息里的安全网继续有效 |
| 命中风险/急症 | 清空 `pending_question`，直接走风险输出 |
| 切换入口/新任务 | 清空 `pending_question` |
| 会话分叉 | `pending_question` 属于事件；从更早事件开分支时不继承后来的问题 |

规则：

- 同一 `slot` 不重复问；`asked_questions` 仍然记录问题文本，供审计和去重。
- 用户不回答不阻塞：用最保守分支给建议，下一次补充信息再重评估。
- 用户回答“说不清”也算回答：清空 pending，按“未知”处理，不反复问同一字段。
- `expires_turn` 默认 `asked_turn + 2`，即允许用户中间插一句别的问题；再下一轮丢弃。

#### 2.1.3 department_route 是显式导航能力，不是默认输出

当前链路把“调用 department_route”写成了完成问诊的前提，导致用户只是描述症状，系统就冷不丁回一句“建议就诊方向：神经内科”。这既不自然，也不是用户当下要的东西。

新规则：

> **默认回答不包含科室；只有用户主动问“挂什么科 / 去哪个科 / 看什么医生 / 要不要去医院 / 怎么挂号”，或处置明确需要导航时，才激活 department_route。**

| 场景 | 行为 |
|---|---|
| 用户描述症状 | 给判断、条件化建议、安全网、可选问题；**不输出科室** |
| 用户问“挂什么科/看什么医生” | `department_intent=true`，调用 `department_route`，回答具体科室/全科兜底 |
| 用户问“要不要去医院” | 先给处置级别；需要就医时再按需给科室，不默认展开 |
| 红旗/急症 | 输出“立即急诊/立即就医”这类处置；这是安全建议，不是科室路由 |
| 普通门诊建议 | 可以说“建议就医”，不强制说具体科室 |

工具契约：

- `department_route` 标记为 `activation="on_request"`，不再是默认工具。
- planner 只有在 `department_intent=true` 或协议明确要求导航时才允许 `CALL_TOOL`；程序校验，未命中意图时拒绝调用。
- `respond` 的 `blocks` 里只有在 `department_intent` 时才追加科室块；默认 `meta.department=""`。
- 删除“没有调用过工具不允许 FINALIZE”的不变量；`department_route` 不再是默认兜底工具。
- 输出模板去掉默认的“建议就诊方向：{department}”尾巴；科室只在用户问到时出现。

例子：

```text
用户：我头痛三天了
Agent：先给你一个初步判断……（红旗/条件建议/安全网）
       需要确认：有没有发热、脖子硬、手脚无力？

用户：那我该挂什么科？
Agent：按目前信息，可以先看神经内科；如果当地没有神经内科，
       先挂全科/内科门诊，由接诊医生再分诊。
```

评测新增：

- `unsolicited_department_rate`：没有问科室却输出科室的比例，目标为 0。
- `department_request_accuracy`：用户主动问科室时，科室方向是否合理。
- `first_actionable_advice_turn`：第一条可执行建议出现在第几轮（不应等到科室查询之后）。

科室路由仍然保留，但它是**导航工具**，不是每次问诊的终点。


### 2.2 deep_search

```text
plan queries → search sources → extract evidence → synthesize → respond
```

| 项 | 内容 |
|---|---|
| 状态 | 查询计划、候选证据、引用列表 |
| 计划 | `{queries, sources, next: search/synthesize/final}` |
| 工具 | PubMed / ClinicalTrials / MedlinePlus / openFDA |
| 强制 hooks | 引用必须可回溯；无证据明说；不诊断、不处方 |
| 特点 | 一次性证据简报；不需要病史采集 |

### 2.3 report

```text
validate files → OCR/VLM → structured extract → reference check
→ critical value rules → explain → respond
```

| 项 | 内容 |
|---|---|
| 状态 | 文件、页码、OCR 置信度、指标数组、参考范围、危急值 |
| 计划 | `{step: ocr/extract/interpret/need_more_info/final}` |
| 工具 | OCR/VLM、报告 schema、参考范围、危急值规则 |
| 强制 hooks | 文件类型/数量；低置信度重拍；不诊断；危急值升级；不补外部参考范围 |
| 特点 | 高责任工作流；宁可 `need_more_info`，不硬解读 |

### 2.4 drug

```text
validate images → OCR → candidate match → user confirm
→ label lookup → safety filter → respond
```

| 项 | 内容 |
|---|---|
| 状态 | 图片、OCR 文本、候选药、确认状态、说明书段落 |
| 计划 | `{step: ocr/match/confirm/label/final}` |
| 工具 | OCR、本地 OTC 说明书、openFDA label |
| 强制 hooks | 先确认“是这款吗”；不给剂量；处方药遵医嘱；不推荐替代 |
| 特点 | 需要一次用户确认；确认前不展示说明书结论 |

---

## 3. 当前节点审计：保留 / 迁移 / 合并 / 删除

| 当前节点 | 现在做什么 | 目标归属 | 处理 |
|---|---|---|---|
| `entry_route` | 四入口分发、附件校验 | Layer 3 薄分发 | **保留**（不放进核心循环） |
| `intake` | 抽字段、Case、记忆 | health_qa workflow | **迁移** |
| `risk_check` | 规则 + 语义风险 | 强制 pre_model hook | **迁移** |
| `decision` | 选 skill + action + tool | 核心 planner + 工作流 plan_schema | **保留核心，拆分业务字段** |
| `followup` | 选字段、生成追问 | health_qa 的 `ask_user` 渲染器 | **迁移，不再是核心节点** |
| `tool` | 执行工具 | 核心 tool executor | **保留** |
| `output` | 医疗结果渲染 + 两道检查 | `respond` + post_output hooks | **合并** |
| `answer` | 结果后追问/重评估 | health_qa 的 post-result 扩展 | **迁移** |
| `general_answer` | 普通寒暄 | health_qa 的 general 能力 | **合并进 respond** |
| `critic` | 输出审查 | post_output hook | **迁移，不再是图节点** |
| `deep_search` | 深度搜索 | deep_search workflow | **迁移为子工作流** |
| `report` | 报告解读 | report workflow | **迁移为子工作流** |
| `drug` | 药盒识别 | drug workflow | **迁移为子工作流** |
| `task_output` | 非健康任务渲染 | `respond` 的统一输出适配 | **合并** |

### 明确删/合并的冗余

- `output` + `task_output` → 一个 `respond`。
- `answer` + `general_answer` → health_qa 的 `respond/answer` 能力。
- `followup` 不再是一个图节点，而是 health_qa 的 `ask_user` 动作 + 渲染器。
- `intake`、`risk_check`、`critic` 不再出现在核心图里，变成工作流 hook。
- `decision` 保留，但只保留通用 `Plan`；`skill/missing/protocol` 下沉到 health_qa 的 planner extension。

### 保留不动的底座

- ToolSpec / ToolResult / MCP / 熔断 / 超时。
- 知识库、pgvector、来源追溯。
- `ClinicalCase` / `ClinicalProtocol` / triage 规则。
- 账号、文件、隐私、SSE、限流、审计、Langfuse。
- LangGraph 仍然可用，但只作为**工作流运行时**，不再承载所有业务节点。

---

## 4. 目标图

```text
START
  │
  ▼
entry_route（mode + 附件）
  │
  ├─ health_qa ──► intake → pre_model hooks → planner
  │                                  ├─ ask_user → respond → END
  │                                  ├─ tool → planner
  │                                  └─ final → respond → END
  │
  ├─ deep_search ─► plan → search → evidence → synthesize → respond → END
  ├─ report ──────► validate → ocr → extract → interpret → respond → END
  └─ drug ────────► validate → ocr → match → confirm → label → respond → END
```

核心只有四个概念：**Workflow、Plan、Tool、Event**。
医疗规则、工具白名单、输出边界都以 hook 形式挂在 workflow 上。

---

## 5. 状态：从 checkpoint 到可分支事件日志

目标事件表：

```text
event_id, parent_event_id, session_id, branch_id, turn_id,
type, payload, created_at
```

事件类型：
`user_message` / `plan` / `tool_call` / `tool_result` / `hook_decision` / `assistant_message` / `task_state`.

- 一个 branch 是一条从根到某个 event 的链。
- “从第 N 步开新分支” = 以 event N 为 parent 新建 branch，后续事件写入新 branch。
- 医疗审计要求：**事件不可修改**；分支是新事件，不是改历史。
- 迁移策略：先与 LangGraph checkpoint **双写**，用事件日志做审计/分支；稳定后再让 reducer 成为状态来源。

---

## 6. Phase 详细设计

### 当前基线（2026-12-03）

已经完成、不再重复：

- 四入口 Phase 1：前端 tab/上传、`entry_route`、`/files`、`task_result`。
- `skill_route` / `general_route` 已并入 `decision`；`decision` 输出 `skill_name + action`。
- 全量 **735 passed**，Docker 8081 已重建。

剩余重构的重心：

1. 把 `output` / `task_output` 合成 `respond`，把 `critic` / 最终边界变成 post_output hooks。
2. 把 health_qa 收成子图，落地 answer-first、`pending_question`、`department_route on_request`。
3. 把 deep_search / report / drug 变成共用 core 的工作流插件。
4. 事件日志与分支。
5. 清理、评测、上线开关。

| Phase | 产出 | 依赖 | 预计 |
|---|---|---|---|
| 1 | WorkflowSpec / Plan / HookBus / respond 适配器 | 无 | 1–2 天 |
| 2 | health_qa answer-first + pending_question + 科室 on_request | Phase 1 | 3–5 天 |
| 3 | deep_search / report / drug 工作流插件 | Phase 1、2 | 5–7 天 |
| 4 | 事件日志双写 + 分支 API/UI | Phase 1 | 3–5 天 |
| 5 | 清理旧节点、评测矩阵、上线开关 | 全部 | 2–3 天 |

---

### Phase 1｜契约层：WorkflowSpec + Plan + HookBus + respond

**目标**：先把“核心接口”定下来，不改变用户可见行为。现有图拓扑保持不变，只把输出和 hooks 换到新契约上。

**新增模块**

```text
backend/app/core/
  contracts.py     WorkflowSpec / TurnContext / Plan / RespondMessage
  hooks.py         HookBus / HookEvent / HookResult
  respond.py       render + post_output hooks + commit
  registry.py      workflow 注册表
```

**接口草案**

```python
@dataclass
class WorkflowSpec:
    name: str
    input_schema: type[BaseModel]
    state_schema: type[BaseModel]
    plan_schema: type[BaseModel]
    system_prompt: str
    tools: set[str]
    hooks: list[Hook]
    render_question: Callable
    render_response: Callable
    eval_set: str = ""

@dataclass
class Plan:
    action: Literal["tool", "respond", "ask"]
    tool_name: str = ""
    tool_args: dict = field(default_factory=dict)
    assessment: str = ""
    advice: list[dict] = field(default_factory=list)
    warning: str = ""
    question: dict | None = None
    meta: dict = field(default_factory=dict)
```

**HookBus**

- 阶段：`pre_input` / `pre_model` / `pre_tool` / `post_tool` / `post_output`。
- 顺序：按 `priority` 升序；同优先级按注册顺序。
- 失败策略：
  - 安全类 hook（PII、红旗、边界、critic）**fail-close**：失败即阻断/兜底。
  - 观测类 hook（trace、audit、metrics）**fail-open**：失败只记录，不影响回答。
- 每个 hook 返回 `HookResult(action="pass"|"block"|"replace", payload=None, reason="")`。

**respond**

- 输入：`TurnContext` + `Plan`。
- 动作：
  1. 调 workflow 的 `render_response`，生成 `RespondMessage`（见 2.1.1）。
  2. 依次跑 `post_output` hooks。
  3. 写 `conversation`，写 `pending_question`（如果 `question` 有值）。
  4. 返回统一的 `rendered_text` / `conversation` / `final_result` / `task_result`。
- 先做适配器：现有 `output()` 和 `task_output()` 内部调用 `respond`，保证旧测试与前端不变。

**本阶段不做**

- 不改 health_qa 的追问策略。
- 不删节点。
- 不引入事件日志。

**验收**

- 735 tests 全绿；输出文本与当前快照一致。
- 新增 HookBus 单测：顺序、fail-close/fail-open、block 后不执行后续 hook。
- `respond` 适配器单测：completed / risk / need_more_info / error 四种结果。
- 开关：`WORKFLOW_CORE=0` 回退旧路径。

**预计**：1–2 天。

---

### Phase 2｜health_qa answer-first + pending_question + department on_request

**目标**：把 health_qa 从“填表式追问”改成“条件化建议 + 一个必要问题”；科室只在用户主动问时出现。

**新增/调整模块**

```text
backend/app/workflows/health_qa/
  workflow.py        WorkflowSpec
  planner.py         skill + action + question
  responder.py       assessment / advice / warning / question
  hooks.py           protocol red flags / answer-first policy
  policy.py          must_ask / ask_if / never_ask
```

**状态变更**

- 新增：
  - `pending_question: dict | None`
  - `department_intent: bool`
  - `question_policy: dict`（must_ask / ask_if / never_ask 的编译结果）
  - `disposition: str`（emergency / urgent / routine / self_care / unknown）
- 删除/弱化：
  - `MAX_FOLLOWUPS` 强制上限。
  - `rule_action` 的“有 missing 就 ASK”。
  - `validate_decision` 的“没调工具不能 FINALIZE”不变量。
  - `followup` 独立节点；问题并入 `respond`。

**Planner 契约**

```text
plan = {
  skill: "headache" | "pediatric_fever" | ...,
  action: "tool" | "respond",
  assessment: "...",
  advice: [{condition, content}],
  warning: "...",
  question: {slot, text, why, impact, options} | null,
  tool_name/tool_args: 仅在 tool 时
}
```

规则：

- `question.impact` 只能是 `disposition` / `department`；`impact=none` 不允许生成问题。
- 每轮最多一个问题；`ask_policy` 决定是否值得问。
- `department_intent` 由用户消息显式判断（“挂什么科/去哪个科/看什么医生/要不要去医院/怎么挂号”）。
- `department_route` 只在 `department_intent=true` 或协议明确要求导航时允许调用。

**前端变更**

- 渲染 `RespondMessage`：`blocks` → 建议/条件/安全网；`question` → 气泡内高亮卡；`suggested_replies` → 气泡下方 chips。
- 只有一个 `message_id`；流式输出不能拆成两条 agent 消息。
- `pending_question` 存在时，下一轮快捷选项继续展示；回答后清空。
- 右侧状态栏显示“待确认：{slot}”而不是“追问进度 0/3”。

**删除的旧不变量**

- “required_fields 齐了才能调工具/FINALIZE”。
- “每次问诊必须给科室”。
- “问满 3 次才能结束”。

**评测/验收**

- 新 golden transcripts：头痛、儿科发热、腹痛、普通寒暄。
- `unsolicited_department_rate = 0`。
- `questions_per_session` 目标 0–2；每个问题必须有 `impact` 且实际改变处置/就医方向。
- 红旗召回、过度分诊、危险漏诊不下降。
- 第一条可执行建议出现在第 1 轮。
- 用户不回答问题时不阻塞；换话题时问题卡保留一轮后过期。
- 旧 735 tests 更新后全绿。

**开关/回滚**

- `HEALTH_QA_ANSWER_FIRST=0` 回退到当前“固定追问 + 科室”路径。
- 新旧路径共用同一套 safety hooks，避免安全语义分叉。

**预计**：3–5 天。

---

### Phase 3｜deep_search / report / drug 变成工作流插件

**目标**：三路工作流只实现 WorkflowSpec，共用 core 的 planner/tool/respond/hooks，不再各写一套图。

**新增模块**

```text
backend/app/workflows/deep_search/
backend/app/workflows/report/
backend/app/workflows/drug/
```

每个工作流只提供：

- `plan_schema` / `system_prompt`
- `tools`（白名单）
- `hooks`（该工作流特有的安全/证据/失败策略）
- `render_*`
- `eval_set`

**deep_search**

- Plan：`{queries, sources, next: search/synthesize/final}`。
- Tools：PubMed / ClinicalTrials / MedlinePlus / openFDA。
- Hooks：引用必须可回溯、无证据明说、不诊断/不处方。
- 输出：证据简报；不需要病史采集。

**report**

- Plan：`{step: ocr/extract/interpret/need_more_info/final}`。
- Tools：OCR/VLM、报告 schema、参考范围、危急值规则。
- Hooks：文件校验、低置信度重拍、不诊断、危急值升级、不补外部参考范围。
- 先做 mock OCR + 合成报告；再接真实视觉模型。

**drug**

- Plan：`{step: ocr/match/confirm/label/final}`。
- Tools：OCR、本地 OTC 说明书、openFDA label。
- Hooks：确认“是这款吗”、不给剂量、处方药遵医嘱、不推荐替代。
- 先做 19 条 OTC + 合成图片，再接真实 VLM。

**共享契约**

- `ToolSpec` 增加 `activation`：`auto` / `on_request`；`department_route` 是 `on_request`。
- `respond` 统一输出 `blocks/question/suggested_replies`，前端任务卡复用同一渲染器。
- 所有工作流的 safety hooks 走同一个 HookBus，不复制四份。

**验收**

- 每个工作流有独立 eval 集与门禁。
- 报告：字段抽取/异常项召回/危急值召回；低置信度必须 `need_more_info`。
- 药盒：top-1 识别、确认率、错认率；无剂量建议。
- 深度搜索：引用可回溯、无编造标识、无证据明说。
- 735+ tests；新增工作流测试。

**预计**：5–7 天（OCR 是最大外部依赖）。

---

### Phase 4｜事件日志与分支

**目标**：把 checkpoint 之外的 append-only 事件树落下来，支持审计和“从某一步开新分支”。

**数据表**

```text
session_events(
  event_id TEXT PRIMARY KEY,
  parent_event_id TEXT,
  session_id TEXT,
  branch_id TEXT,
  turn_id INTEGER,
  type TEXT,
  payload JSON,
  created_at TEXT
)
```

事件类型：`user_message` / `plan` / `tool_call` / `tool_result` / `hook_decision` / `assistant_message` / `task_state`。

**写入策略**

- 先**双写**：LangGraph checkpoint 继续做运行时状态；事件日志做审计/分支。
- `respond` / `tool` / hook block 都写事件；写失败不回滚主流程，但写审计错误。
- 事件不可修改；分支 = 以某个 event 为 parent 新建 `branch_id`。
- `pending_question` 是事件的一部分；从更早事件开分支不继承后来的问题。

**API**

- `GET /sessions/{id}/events`：按 branch 返回事件链。
- `POST /sessions/{id}/branch`：`{parent_event_id, title}` → 新 branch。
- `GET /sessions/{id}/branches`：分支列表。
- 前端历史里支持“从这一步开新分支”，展示 branch 标签。

**迁移/验收**

- 事件与 checkpoint 的一致性测试：同一 turn 的用户/工具/回答事件顺序正确。
- 分支重放测试：从 event N 开分支，后续状态与预期一致。
- PII 脱敏、TTL、审计不可变。
- 性能：事件写入不显著增加 p95；单会话事件量可控。

**开关/回滚**

- `EVENT_LOG_ENABLED=0` 关闭双写；checkpoint 仍是唯一状态源。
- 事件日志故障不影响问诊。

**预计**：3–5 天。

---

### Phase 5｜清理、评测与上线

**目标**：删除旧节点/适配器/重复安全尾巴，完成评测矩阵与上线开关。

**清理**

- 删除 `output` / `task_output` 旧适配器。
- 删除 `followup` / `answer` / `general_answer` / `critic` 旧节点。
- 删除旧 `department_route` 默认调用与输出模板尾巴。
- 统一 safety 尾巴：一个 post_output 链，不再两套 `final_check` + guardrails + critic。

**评测**

- 每个工作流独立 eval；health_qa 加 OSCE/标准病人多轮。
- 指标：红旗召回、过度分诊、危险漏诊、问题数、问题有效率、首次建议轮次、unsolicited department rate、p95、成本。
- 旧 33 案例 + 新 golden transcripts 全部过门禁。

**上线**

- 特性开关默认值：`WORKFLOW_CORE=1`、`HEALTH_QA_ANSWER_FIRST=1`、`EVENT_LOG_ENABLED=1`。
- 灰度：先内部/演示账号，再公开演示。
- 回滚：任一开关可退回旧路径；事件日志可关闭。

**预计**：2–3 天。

---

### 6.1 跨阶段约束

| 约束 | 说明 |
|---|---|
| 安全不复制 | 红旗/PII/输出边界只在一个 HookBus 里；工作流只能追加更严格的 hook |
| 旧路径可回退 | 每个 Phase 一个开关；默认先 off，验收后 on |
| 指标先行 | 每个 Phase 先定义“改完哪个数字应该变”，否则不做 |
| 前端单消息 | respond 永远一个 `message_id`；问题卡不拆气泡 |
| 数据可审计 | 事件不可改；分支是新事件；PII 脱敏后再落库 |
| 不做大爆炸 | 每阶段结束都能跑、能演示、能回滚 |

### 6.2 风险与对策

| 风险 | 对策 |
|---|---|
| answer-first 变成“过早安抚” | 红旗先于建议；条件分支必须包含安全网；critic 检查 false reassurance |
| 模型不选问题/乱选问题 | 程序校验 `impact` 与 `ask_policy`；`impact=none` 直接拒绝 |
| 科室路由被误触发 | `department_intent` 显式判断 + 工具 `on_request` + 程序校验 |
| 事件日志与 checkpoint 不一致 | 双写 + 一致性测试；事件日志故障不影响主流程 |
| OCR 准确率不足 | 低置信度 `need_more_info`；mock 先跑通；真实图片单独评测 |
| 重构范围失控 | 每 Phase 只做一个能力；旧路径保留开关 |

### 6.3 Definition of Done

一个 Phase 只有同时满足以下条件才算完成：

1. 该 Phase 的接口/状态/图变化有文档。
2. 新路径有单测 + 至少一条端到端 transcript。
3. 旧路径可回退，且回退后测试仍绿。
4. 指标有基线、有对比、有记录。
5. 没有新增未脱敏 PII、没有绕过安全 hook 的分支。


---

## 7. 结论

- 当前架构的主要问题不是“LangGraph 不好”，而是**核心循环里混入了太多医疗业务节点**：intake/risk/followup/answer/general/critic 都应该是 health_qa 的扩展或 hook。
- pi 给的正确方向是：**核心只保留 plan/tool/respond/event，业务用 WorkflowSpec + hooks 外置**。
- 不建议一次性重写；按 Phase 1–5 渐进，先合并 respond、抽 HookBus，再把 health_qa 收进子图，然后接其他工作流和事件日志。
- 四路工作流共用一套 core，不复制四份安全与工具逻辑；差异只在 plan schema、tools、hooks、renderer、protocol。
