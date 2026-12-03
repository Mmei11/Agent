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

## 6. 迁移顺序（不 big-bang）

### Phase 1｜抽出 WorkflowSpec + respond + HookBus
- 定义 `WorkflowSpec`、`Plan`、`Hook` 接口。
- 把 `output` / `task_output` 合并为 `respond`。
- 把 `critic`、最终边界检查变成 post_output hooks。
- 图拓扑暂时不变，测试保持绿。

### Phase 2｜health_qa 收进子图
- 把 `intake` / `risk_check` / `followup` / `answer` / `general_answer` 收进 health_qa workflow。
- 核心只保留 `entry_route → planner → tool/respond`。
- 删除旧节点，更新 trace/评测。

### Phase 3｜deep_search / report / drug 变成工作流插件
- 每个工作流只实现 `plan_schema`、`tools`、`hooks`、`render_*`。
- 共用 core planner/tool/respond，不复制安全逻辑。

### Phase 4｜事件日志与分支
- 双写 event log；增加 `GET /sessions/{id}/events` 和 `POST /sessions/{id}/branch`。
- 前端历史里支持“从这一步开新分支”。

### Phase 5｜清理与评测
- 删除旧图节点和重复 safety 尾巴。
- 每个工作流独立 eval；OSCE/标准病人回归。

---

## 7. 结论

- 当前架构的主要问题不是“LangGraph 不好”，而是**核心循环里混入了太多医疗业务节点**：intake/risk/followup/answer/general/critic 都应该是 health_qa 的扩展或 hook。
- pi 给的正确方向是：**核心只保留 plan/tool/respond/event，业务用 WorkflowSpec + hooks 外置**。
- 不建议一次性重写；按 Phase 1–4 渐进，先合并 respond、抽 HookBus，再把 health_qa 收进子图，最后做事件日志与分支。
- 四路工作流共用一套 core，不复制四份安全与工具逻辑；差异只在 plan schema、tools、hooks、renderer、protocol。
