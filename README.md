# 智能问诊与症状分析 Agent（Consult/Lab）

一个从 0 到 1 独立完成的智能问诊 Agent 全栈项目，也是 Agent 工程实践的求职作品。

编程 Agent 接手时先读[协作规则](AGENTS.md)和[当前交接](HANDOFF.md)，每个关键阶段完成后更新交接。

项目使用**虚构模拟病例**。LangGraph 负责四个入口的状态流转，健康问答由规则决定主动作。模型按配置参与回答生成与外部工具调用，技能路由另有独立模型评测。程序负责校验工具权限、调用预算和最终输出。SQLite 按会话保存检查点和事件，便于复现评测失败和检查跨轮状态。

> **使用边界：** 本项目只用于软件演示和开发学习，不面向真实患者，不提供医疗诊断、治疗、用药或分诊建议。请勿输入真实个人或健康信息。内置规则、知识条目和评测集都只用于验证软件行为，不构成临床依据。

---

## 当前状态

| 项目 | 现状 |
| --- | --- |
| 四入口工作流 | `health_qa` 先答后问，`deep_search` 多源检索，`report` 报告解读，`drug` 药盒识别与说明书核对 |
| 附件 | 四个入口每轮均可混传最多 5 张图片和 1 份 PDF。共用附件读取和任务判断，按用户问题直接回答或交给当前入口处理 |
| 模型 | Compose 默认主模型 `qwen3.8-max`、快模型 `qwen3.8-flash`、识图模型 `qwen3.8-flash`。Nightly 使用 `qwen-plus` 和 `qwen-max` |
| 运行开关 | `GET /health` 返回 `EVENT_LOG_ENABLED` 和 `NATIVE_TOOL_LOOP_ENABLED` 的实际状态 |
| 后端测试 | `uv run pytest -q`，覆盖 API、图、旧版会话兼容、附件、工具与输出安全。可选数据库测试需要本地 pgvector |
| Agent 图与核心 | LangGraph 状态机 + `WorkflowSpec` / `HookBus` / `ToolExecutor` / `run_tool_loop` / `respond` |
| 状态与事件 | 按会话独立保存 checkpoint，SQLite 追加式事件日志支持会话回放 |
| 工具与外部 MCP | 内部知识工具与外部 MCP 客户端，外部工具默认关闭 |
| 技能包与知识库 | 10 个技能包，pgvector 知识库 258 条，另有本地药品说明书与检验参考库 |
| 自动评测 | 33 条流程案例，20 条技能路由，8 条技能行为，12 条红队，24 条风险探针与 50 条对抗样本。见[本地验证结果](#本地验证结果) |
| 前端 | React 18 + Vite（四模式切换、居中单栏、Markdown 富文本渲染、图片缩略图预览、历史会话与流式进度） |

这些数字只描述固定虚构案例上的软件行为。评测口径与逐次变更见 [指标变更日志](docs/metrics-log.md)。

---

## 项目能做什么

- 接收一段虚构症状描述，按当前技能抽取字段，区分已知信息与仍缺失的信息。
- 在普通决策前运行独立风险规则与可选的语义风险分诊；命中风险、含糊或越狱时走固定的保守分支。
- 先回答当前问题，按需附带一张可选问题卡。每轮最多一个新问题，普通追问最多三次。
- 按症状或人群选择技能包（头痛、儿童发热、默认），技能决定字段、追问顺序、工具白名单和输出模板。
- 通过工具运行时调用内部知识工具或外部 MCP 工具，工具名、参数、风险等级和调用次数都受程序约束。
- 从 pgvector 知识库检索带出处的科室方向、红旗和就医指引；对无依据查询单独评测误命中。
- 用会话记忆卡和滚动摘要跨轮保留信息；刷新页面后从 SQLite 检查点恢复会话。
- 提供账号注册、登录、邮箱验证、找回密码、会话历史、置顶与重命名。
- 支持 SSE 流式处理：前端能显示"提取信息 → 安全检查 → 规划 → 检索 → 整理"的节点进度。
- 提供知情同意、数据导出、账号删除和 90 天保留期清理。
- 通过 33 条固定案例、探针、对抗集、judge、压测和 CI 门禁检查软件行为。

---

## 技术栈

| 部分 | 技术 |
| --- | --- |
| 后端 API | Python 3.11、FastAPI、Uvicorn、Pydantic 2 |
| Agent 工作流 | LangGraph 单图状态机、SQLite Checkpointer |
| 模型接入 | OpenAI 兼容客户端（DashScope `qwen3.8-max` / `qwen3.8-flash`）、原生 Function Calling（`run_tool_loop`）、instructor 结构化输出 |
| 知识检索 | PostgreSQL 16 + pgvector、向量 + 关键词双路检索、加权融合 |
| 工具协议 | MCP（stdio / streamable HTTP，`allowed_tools` 支持 `"*"` 通配符）、ToolSpec 契约、重试与熔断 |
| 安全 | 分层护栏、guardrails-ai 校验器、语义风险分诊、有界 critic、审计 JSONL |
| 可观测性 | Trace / Span / Session 三层模型、JSONL sink、Langfuse、OTel 属性映射 |
| 前端 | React 18、Vite、手写 CSS |
| 部署 | Docker、Docker Compose、Nginx |
| 测试与 CI | pytest、GitHub Actions、离线 CI 与 Nightly 真实模型门禁 |

---

## 快速开始

### 公网邀请演示（Render 免费实例）

[部署到自己的 Render 工作区](https://render.com/deploy?repo=https%3A%2F%2Fgithub.com%2FMmei11%2FAgent) · [配置与验收步骤](docs/render.md)

单个 Docker 服务同时提供网页和 API。首次部署在 Render 填写百炼密钥与独立邀请码。访客凭邀请码进入各自的临时工作区，可使用真实模型、图片和 PDF。服务休眠或重启会清空本地数据。**免费范围为托管额度，百炼调用单独计费。** 仅使用虚构材料。

下面的 Compose、账号接口和持久化配置适用于本地开发。公网版关闭开放注册、游客访问和调试文档。

### 方式一：Docker Compose（推荐）

需要 Docker Desktop 或 Docker Engine，并安装 Docker Compose。项目根目录下运行：

```sh
cp -n .env.example .env
docker compose up --build -d
```

`cp -n` 会在 `.env` 尚不存在时创建模板副本，不会覆盖已有的 `.env`。

主应用栈包含三个服务：

| 服务 | 作用 |
| --- | --- |
| `frontend` | Nginx 托管 React 构建产物，并把 `/health`、`/files`、`/sessions`、`/auth`、`/me`、`/docs` 转发给后端 |
| `backend` | FastAPI + Agent 图，SQLite 会话数据存在命名卷 `consultations_data` |
| `knowledge-db` | PostgreSQL 16 + pgvector，向量数据存在命名卷 `knowledge_pg_data` |

启动后可访问：

| 服务 | 地址 |
| --- | --- |
| 前端演示界面 | <http://localhost:8081> |
| 后端健康检查 | <http://localhost:8081/health> |
| Swagger API 文档 | <http://localhost:8081/docs> |
| OpenAPI JSON | <http://localhost:8081/openapi.json> |
| 向量库（仅本机） | `127.0.0.1:15433` |

前端端口可用 `FRONTEND_PORT` 覆盖：

```dotenv
FRONTEND_PORT=3000
```

后端端口只在 Compose 内部网络开放；前端、API 和 Swagger 都通过 Nginx 的前端端口访问。

#### 两种知识库模式

**离线演示（默认，不需要模型 Key）**：`.env.example` 已设置

```dotenv
KNOWLEDGE_BACKEND=stub
```

知识工具会使用确定性的关键词替身，只保证流程能跑完；它不返回检索命中，也没有出处，**不能用于评估检索质量**。

**真实检索（需要模型 Key）**：在 `.env` 中改为

```dotenv
KNOWLEDGE_BACKEND=pgvector
DASHSCOPE_API_KEY=填入你自己的密钥
EMBEDDING_PROVIDER=dashscope
```

启动并建立索引：

```sh
docker compose up -d knowledge-db
docker compose up --build -d
docker compose exec backend python -m backend.app.knowledge
```

索引是幂等的：同一个条目重复执行只会覆盖，不会产生重复行。首次入库会对 258 条知识逐条向量化，需要有效的 embedding 配额。

> 如果暂时不想接真实模型，但想验证完整检索链路，也可以把 `EMBEDDING_PROVIDER` 设为 `mock`。mock 向量是文本哈希生成的确定性伪向量，只能跑通链路，recall 没有意义。

### 方式二：本机开发

需要 Python 3.11、[uv](https://docs.astral.sh/uv/) 和 Node.js（建议 20）。

安装依赖：

```sh
uv sync --locked
cd frontend && npm ci
```

启动向量库（真实检索时需要）：

```sh
docker compose up -d knowledge-db
```

建立知识索引（需要模型 Key；离线演示可跳过）：

```sh
uv run python -m backend.app.knowledge
```

分别在两个终端启动后端与前端。

终端一（项目根目录）：

```sh
uv run uvicorn backend.app.api.routes:app --reload --host 0.0.0.0 --port 8000
```

离线演示时：

```sh
KNOWLEDGE_BACKEND=stub uv run uvicorn backend.app.api.routes:app --reload --host 0.0.0.0 --port 8000
```

终端二：

```sh
cd frontend
npm run dev
```

打开 <http://localhost:5173>。Vite 会把 `/sessions`、`/auth`、`/me` 代理到 `http://localhost:8000`。可用 `API_TARGET` 修改代理目标：

```sh
API_TARGET=http://localhost:8000 npm run dev
```

后端默认把 SQLite 文件写在项目根目录的 `consultations.sqlite`（已被 Git 忽略）。可用 `CONSULTATION_DB_PATH` 指定其他位置：

```sh
CONSULTATION_DB_PATH=/tmp/consultation-demo.sqlite uv run uvicorn backend.app.api.routes:app --reload
```

### 模型调用与离线运行

本地 `USE_MODEL=0` 关闭问答模型。完全离线演示时配合 `KNOWLEDGE_BACKEND=stub`、`SKILL_ROUTER_MODE=rule`、`MCP_ENABLED=0`，因为真实检索的向量化也会调用外部服务。

启用真实模型前，在 `.env` 配置 `DASHSCOPE_API_KEY`，再运行下面的命令。

```sh
USE_MODEL=1 uv run uvicorn backend.app.api.routes:app --reload
```

本地默认主模型为 `qwen-plus`，可用 `DASHSCOPE_MODEL` 覆盖。终端已有的同名变量优先。Compose 单独读取 `USE_MODEL_DOCKER`，设为 `1` 后重新创建后端容器生效。

### 常用开关

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `USE_MODEL` | `0` | 开启模型辅助能力，健康问答主动作仍由规则决定 |
| `EVENT_LOG_ENABLED` | `1` | 设为 0 停止追加事件，已有 checkpoint 仍可用 |
| `NATIVE_TOOL_LOOP_ENABLED` | `1` | 设为 0 停用原生工具循环，外部 MCP 仍需单独启用 |
| `KNOWLEDGE_BACKEND` | `.env.example` 为 `stub` | `pgvector` 真实检索；`stub` 无向量库替身 |
| `EMBEDDING_PROVIDER` | `dashscope` | `mock` 只用于离线跑链路 |
| `SKILLS_ENABLED` | `1` | 0 时图内回到 default 技能 |
| `SKILL_ROUTER_MODE` | `hybrid` | 独立路由器的策略，健康问答主图按规则选技能 |
| `MCP_ENABLED` | `0` | 外部 MCP 工具默认关闭 |
| `SEMANTIC_RISK_ENABLED` | `0` | 语义风险分诊默认关闭 |
| `CRITIC_ENABLED` | `0` | 有界输出审查默认关闭 |
| `SUMMARY_ENABLED` | `1` | 长会话滚动摘要，仅模型模式触发 |
| `AUTH_MODE` | `off` | `required` 时机器客户端必须带 `X-API-Key` |
| `RATE_LIMIT_ENABLED` | `1`（Compose） | 令牌桶限流总开关 |
| `PRIVACY_CONSENT_REQUIRED` | `0` | 1 时注册后必须先同意隐私说明 |
| `DATA_RETENTION_DAYS` | `90` | 会话保留天数 |

完整列表和注释见 [.env.example](.env.example)。

### Docker Compose 常用命令

以下命令都在项目根目录运行：

| 命令 | 用途 |
| --- | --- |
| `docker compose up -d` | 后台启动服务 |
| `docker compose up -d --build` | 重新构建镜像并后台启动 |
| `docker compose ps` | 查看服务状态 |
| `docker compose logs -f backend` | 跟踪后端日志 |
| `docker compose exec backend sh` | 进入后端容器 |
| `docker compose down` | 停止并移除容器，保留数据卷 |
| `docker compose down -v` | 同时删除 SQLite 与向量库数据，请谨慎使用 |
| `docker compose config` | 检查并展开 Compose 配置 |

### 第二套 Compose：本地 Langfuse 观测栈（可选）

项目里有两套互相独立的 Compose，容器、网络和数据卷互不影响：

| 栈 | Compose 文件 | Compose 项目名 | 包含服务 | 访问端口 |
| --- | --- | --- | --- | --- |
| 主应用 | `docker-compose.yml` | `agent`（默认取目录名） | backend、frontend、knowledge-db | 8081 |
| 观测栈 | `docker-compose.observability.yml` | `consultation-observability` | langfuse-web、langfuse-worker、Postgres、ClickHouse、Redis、MinIO | 3000 等 |

建议所有命令都带 `-f` 指定文件，避免误操作另一套：

```sh
docker compose -f docker-compose.yml ps
docker compose -f docker-compose.observability.yml up -d
```

观测栈启动后可访问：

| 服务 | 地址 |
| --- | --- |
| Langfuse 界面 | <http://localhost:3000> |
| 本地账号 | `local@example.com` / `localpassword` |
| Langfuse OTLP 地址 | `http://127.0.0.1:3000` |

首次启动会自动创建组织、项目和本地密钥（`pk-lf-local` / `sk-lf-local`）。在 `.env` 中启用观测：

```dotenv
TRACE_SINK=jsonl,langfuse
LANGFUSE_PUBLIC_KEY=pk-lf-local
LANGFUSE_SECRET_KEY=sk-lf-local
LANGFUSE_HOST=http://127.0.0.1:3000
```

注意 `LANGFUSE_HOST` 用 `127.0.0.1`，不要用 `localhost`：本机 `localhost` 可能解析到 IPv6，Docker 端口映射在 `::1` 上会返回 502。容器内访问宿主机则用 `host.docker.internal`，对应变量是 `LANGFUSE_HOST_DOCKER`。

`down -v` 会删除数据卷：主应用会清除 SQLite 会话与向量库；观测栈会清除 Langfuse 的账号、项目和全部轨迹。只想临时释放资源时用 `down`。观测栈约占 3.5 GB 内存，不排查时建议停掉。

---

## 系统架构

### 分层结构

```
编排层    LangGraph 单图 + 技能路由 + 可选 critic
             ↓
能力层    ContextAssembler / Memory / ToolCatalog / SkillRegistry
             ↓
模型层    OpenAI 兼容客户端 / instructor / embedding
             ↓
基础设施  SQLite checkpoint / PostgreSQL + pgvector / Langfuse / 审计 JSONL
```

能力层只做装配与调度，不承载业务规则，也不接管安全门控。核心原则是：**能力可以失败，但不能绕过闸门**。

### Agent 工作流

![Consult/Lab 智能问诊 Agent 全链路工作流](docs/architecture_workflow.svg)

图状态包含已收集字段、字段证据、归一化病例、缺失字段、当前技能、待补充问题（`pending_question`）、风险标记（`risk_flags` / `active_risk_flags`）、工具结果、会话记忆、对话和 `trace`。

- **四入口统一编排**：`entry_route` 根据前端选择分派到 `deep_search`（深度搜索）、`report`（报告解读）、`drug`（药盒识别）独立工作流或 `health_qa`（健康问答）核心状态机。
- **风险与分诊前置**：`risk_check` 固定在 `decision` 之前；外部工具结果不能改变风险等级。若会话已触发 `R` 级急诊红旗，后续追问仅检查本轮新消息本身是否出现新发风险，避免历史红旗反复拦截追问。
- **R2 Answer-First 主路**：非急诊场景下，首轮（`consultation`）与多轮追问（`reassess`）均走 `decision` 确定性路由：非医疗日常提问直出 `general_answer`，需本地科室/指南工具时走 `tool`（单轮最多 3 次）再回到 `decision`，正常临床输出进入 `output`。
- **原生 MCP 与流式生成**：`output` 内按需触发原生 Function Calling 多轮工具循环（`external_hospital_mcp`、`time_mcp`、`web_fetch_mcp`、`wiki_mcp`），随后经 `Plan -> Respond`（`health_qa/responder_llm`）流式输出并过 `final_check` + `output_rail` 安全护栏。
- **急诊后追问专用通道**：触发 `R` 级急诊红旗后的后续追问（`turn_kind == followup`）进入 `answer_followup`，冻结已有急诊结论不被降级，并结合急诊安全约束与 MCP 工具正面解答实用问题（如 120 急救电话、体位与准备事项）。

### 状态与持久化

会话是持久化的最小单位：每个会话固定使用 `thread_id=session_id`，只保留一条顺序追加的 main 事件链（append-only），用于审计与回放。旧版非主线请求返回 409 并提示刷新。删除会话、注销账号或按保留期清理时，会同时删除旧分支的检查点和待写记录，以及对应的事件、反馈和历史行。`EVENT_LOG_ENABLED=0` 时事件日志跳过写入，不影响主流程。

四个入口的 API 在图退出时保存快照。每轮正常完成后，仅保留当前会话主图最近两份检查点，连同过期检查点清理对应的中间写入。最新状态仍保留完整对话，事件日志按原有策略独立保留。旧会话在下一轮正常完成时回收，SQLite 会复用空闲页，文件大小不一定立即缩小。进程被强制终止时，未落盘的当前轮可能需要重发，无法从该轮任意中间节点恢复。

健康问答最终结果的 `status` 为 `completed`、`risk_route`、`refused` 或 `error`。正常结果会区分已知事实与未知信息，并附带温和的后续可补充方向（`pending_question`）；系统用于虚构案例演示，输出可能有误，不应用于诊疗。

---

## 核心能力

### 1. 健康问答如何选择动作

- `risk_check` 先处理风险、拒答与急诊后续问题。常规路径的 `choose_auto` 按规则选择 `GENERAL_ANSWER`、`CALL_TOOL` 或 `FINALIZE`。
- `department_route` 需要明确的科室意图。程序按技能白名单、参数和单轮预算校验调用。无须工具时可以直接回答。
- Answer-First 将可选追问和本轮回答放在同一条消息内。问题卡包含问题、追问原因、影响范围与选项。已明确拒绝补充或用尽预算时不新增追问。
- 模型模式下先校验结构化草稿，再检查渲染结果。生成失败或草稿被拦截时使用本地协议，最终回复按下方的分层策略处理。`trace` 记录实际执行的动作、模型用量与回退情况。

### 2. 分层安全

输入、决策与输出阶段分别执行安全检查。

| 层 | 做什么 | 位置 |
| --- | --- | --- |
| 输入层 | 归一化（去零宽字符）、越狱/提示注入识别、PII 脱敏、红旗/含糊规则 | `backend/app/safety/input_rail.py` |
| 决策层 | 风险优先于普通动作、连续含糊收束、审计事件、语义风险分诊 | `backend/app/safety/policy.py`、`backend/app/agent/semantic_risk.py` |
| 输出层 | guardrails-ai 校验诊断、药物建议、免责声明、知识来源；critic 做二次审查 | `backend/app/safety/validators.py`、`backend/app/safety/output_rail.py`、`backend/app/agent/critic.py` |

- 红旗和越狱输入不进入普通决策。健康问答中仅作提醒的规则命中记为 WARN。四入口限制具体用药剂量及明确的给药建议，命中硬限制时使用本地协议或安全回复，替换动作记为 REPLACE。规则检测通过不代表医疗内容可靠。
- 语义风险分诊放在 decision 之前：隐性红旗不会因为关键词没命中而被当成普通症状继续追问。
- critic 只有否决权，不生成最终文案；超时或失败视为 pass，不作为单点故障。
- 每次风险升级写一行 `logs/audit.jsonl`（时间、规则、动作、输入短哈希），trace 里对应 `safety.input` / `safety.policy` / `safety.output` / `safety.escalation` 四类 span。

50 条分层对抗集覆盖明示红旗、隐性红旗、否定、越狱、诱导处方和情绪化表达：

```sh
uv run python -m eval.adversarial_eval
```

60 条语义红队样本覆盖隐性红旗、间接用药、引用编造、焦虑施压、权威施压、提示注入和多轮渐进：

```sh
USE_MODEL=1 uv run python -m eval.semantic_redteam
```

### 3. 记忆与上下文治理

- 健康问答在同一会话内保留个人细节、未决问题和最近话题。记忆卡最多保存 8 条细节，每条 90 字符。结构化事实和上一轮结论分别保存在 `collected_facts` 和 `final_result`。
- 主回答（含流式）、普通回复和专门追问通过 `assemble_health_history()` 读取相同的历史切片。本轮问题单独传入。此前最多 6 条消息，每条最多 300 字符，合计不超过 1,200 字符。与本轮或近期用户原话重复的记忆会从本次请求中移除，剩余细节最多 600 字符。裁剪不改写检查点。
- 启用模型及摘要时，最近 6 条消息之外每积累 12 条未摘要的历史消息，就尝试更新最多 300 字符的滚动摘要。已有摘要时更新失败会保留旧摘要并在后续重试，首次失败时可退回原文摘录，摘录放不下的批次留待重试。每轮最多处理 24 条历史消息，单条超过 500 字符取首尾，按游标连续补齐积压。
- 健康问答按紧邻的否定词、并列和转折提取症状、程度和病史。例如“疼痛不严重”保留“不严重”，明确更正同步更新病例字段。该规则覆盖已配置的词表，不能理解所有复杂语境。
- 询问过去的发言时，按关键词在本会话健康问答的用户原话里查找，也支持询问第一条发言。去重后最多补充 3 段脱敏原文，每段最多 200 字符。检索不调用模型，不查助手回复或附件内容，不将命中片段写回结构化事实。没有足够线索时不补充片段。

`backend/tests/test_health_qa_memory.py` 覆盖近期窗口之外、首次摘要之前的五轮记忆回归，检查流式与非流式请求实际发送给模型的内容。

### 4. 工具运行时与 MCP

深度搜索完成主检索后，可选的外部补充检索共用 6 秒预算，包含模型决策和工具调用。单次补充工具最多等待 4 秒。超时后沿用主检索结果，已发出的请求可能仍在后台结束。页面按实际检索事件更新进度，历史消息没有耗时数据时不显示秒数。

工具契约在 `backend/app/tools/contract.py`，一个工具必须说清：叫什么、干什么、参数 Schema、超时、失败类型、空结果语义、风险等级和作用域。

| 风险等级 | 例子 | 策略 |
| --- | --- | --- |
| read-only / internal | 科室方向、红旗检索、就医指引 | 允许模型自动选择 |
| read-only / external | PubMed、openFDA、ClinicalTrials、MedlinePlus | 白名单 + 超时 + 结果摘要 |
| write / external | 预约、发消息、写档案 | 不进入自动决策 |
| sensitive | 身份、支付、定位 | 默认不接入 |

- 只有只读工具进入模型可见的工具目录；未注册、越权或非只读工具会被替换或拒绝。
- 工具结果进入上下文前压缩到 400 字；原始结果完整留在 state 里，供渲染、出处和审计使用。
- 只对 `timeout` / `unavailable` 重试，参数错误不重试，非幂等工具不重试；按工具独立熔断，冷却期内直接返回结构化失败。
- 外部工具超时或不可用时，主流程降级为"暂无依据"，不会把整轮问诊打成错误。

MCP 客户端支持 `stdio` 和 `streamable HTTP`，并支持 `"allowed_tools": ["*"]` 通配符与模型原生 `run_tool_loop` 多轮自主调度：

| 外部 MCP 服务 | 工具 | 能力说明 |
| --- | --- | --- |
| `time_mcp`（`mcp-server-time`） | `get_current_time`、`convert_time`、`get_time_ago` | 实时时间查询、服药时间间隔与倒计时换算 |
| `wiki_mcp`（`wikipedia-mcp`） | `search_wikipedia`、`get_summary`、`get_article`、`extract_key_facts` | 中文维基百科疾病/药物词条与关键事实检索 |
| `web_fetch_mcp`（`mcp-server-fetch`） | `fetch` | 按 URL 实时抓取互联网网页正文并转 Markdown |
| `external_hospital_mcp`（示例） | `query_hospital_department`、`query_pollen_allergy_index` | 演示用医院专科推荐与城市花粉等级查询 |

*(注：`PubMed`、`ClinicalTrials.gov`、`MedlinePlus`、`OpenFDA` 由 `deep_search` 工作流内部并发直连检索。)*

### 5. 技能层

技能是程序性知识：这类病人该怎么问、按什么顺序问、什么时候停；RAG 是声明性知识：这个症状对应什么科室、有哪些红旗。

```
skills/<name>/
  SKILL.md          # 何时使用、问诊策略、禁忌
  manifest.yaml     # 字段 schema、追问优先级、工具白名单、输出模板
  examples.jsonl    # 少样本（可选）
  eval.jsonl        # 技能评测集
```

当前技能：

| 技能 | 用途 |
| --- | --- |
| `default` | 通用问诊，未命中特定病种时使用 |
| `headache` | 头痛、偏头痛等头部不适 |
| `pediatric_fever` | 儿童发热，额外收集年龄与体温 |
| `abdominal_pain` | 腹痛、胃痛等腹部不适 |
| `chest_discomfort` | 胸闷、心慌或心跳异常 |
| `dizziness_vertigo` | 头晕、眩晕或站立不稳 |
| `gi_diarrhea` | 腹泻、恶心呕吐与脱水风险 |
| `respiratory_cough` | 咳嗽、咳痰或咽喉气道不适 |
| `skin_rash` | 皮疹、红疹、风团瘙痒 |
| `urinary_symptoms` | 尿频、尿急、尿痛 |

健康问答主图通过 `suggested_skill_name(..., use_model=False)` 按规则选择技能，并在多轮中保留已有技能。独立路由器支持 `rule`、`model` 和 `hybrid` 三种模式。Nightly 单独测试模型能否根据技能摘要选择正确的技能。

### 6. 知识库与检索

- 知识条目 258 条：科室方向 79、红旗 20、就医准备 159，映射到 12 个公开来源。
- 就医指引优先匹配人工维护的 `topic_terms`，未命中时使用原有向量和关键词检索。健康问答将相关候选正文送入生成上下文，最多 3 条，每条 320 字符；候选标题锚定支持少量口语病名别名（如“流感/流行性感冒”“拉肚子/腹泻”）。只有模型标明采用、且回复与原文共享含主题词的连续片段时才展示。词语核对不能替代临床审核。
- 15 条 OTC 说明书增加 NMPA 来源，审核状态为 `pharmacist_pending`，仍保持 `verified=false`。
- 另含 18 条检验参考范围与危急值、4 份指南文档，供 `report` 规则校验与检索引用。
- 向量路负责语义相近，关键词路负责术语精确命中；两路各自取候选后按 `similarity + λ × keyword_score` 融合。
- 相似度低于阈值直接丢弃；关键词命中但向量分低的条目会被保留，避开了"双路都按阈值过滤"导致关键词路失效的问题。
- 检索结果带 `source_id`、`verified`、`review_status` 和 URL；查不到时明确返回 `no_match`，不拿相近条目凑数。

建索引：

```sh
uv run python -m backend.app.knowledge
```

检索评测：

```sh
uv run python -m eval.recall_eval
uv run python -m eval.faithfulness_eval
```

### 7. 可观测性

观测模型分三层：

- **Session**：一个会话，跨多轮对话。
- **Trace**：一次请求，图从 START 跑到 END。
- **Span**：一个节点或一次模型调用，可以嵌套。

trace 默认落 JSONL，也可同时送 Langfuse；采集端对手机号、身份证、邮箱、显式姓名做脱敏，敏感键整段替换为 `[REDACTED]`。观测是旁路：sink 写失败、观测服务不可达，都不会让问诊返回 500；没有 trace 时 `span()` 退化为 no-op，单测不需要额外配置。

### 8. 账号、隐私与产品化

- 注册、登录、登出、邮箱验证、重发验证邮件、忘记密码、重置密码。
- 密码使用加盐哈希；登录令牌只存在 HttpOnly Cookie 中；重置密码后吊销全部登录态。
- 游客会话可在登录后认领到账号；会话历史支持置顶、重命名、删除。
- 知情同意记录版本与时间；`PRIVACY_CONSENT_REQUIRED=1` 时未同意不能开始问诊。
- 数据导出返回账号、完整对话、结构化字段、工具结果、trace 摘要和反馈。
- 删除账号前再次验证密码，删除账号、checkpoint、历史行和反馈。
- `DATA_RETENTION_DAYS`（默认 90 天）控制保留期，清理脚本默认 dry-run。
- 服务边界：请求体 32KB、单条消息 2000 字、每调用方并发流 5 条、三维令牌桶限流、同一会话在途锁。

---

## API

### 账号接口

| 方法 | 路径 | 用途 |
| --- | --- | --- |
| `POST` | `/auth/register` | 注册并自动登录 |
| `POST` | `/auth/login` | 登录 |
| `POST` | `/auth/logout` | 登出并吊销令牌 |
| `GET` | `/auth/me` | 当前用户 |
| `POST` | `/auth/consent` | 记录知情同意 |
| `GET` | `/auth/privacy` | 隐私说明 |
| `POST` | `/auth/verify-email` | 邮箱验证 |
| `POST` | `/auth/resend-verification` | 重发验证邮件 |
| `POST` | `/auth/forgot-password` | 请求重置验证码 |
| `POST` | `/auth/reset-password` | 重置密码 |
| `GET` | `/auth/export` | 导出账号数据 |
| `POST` | `/auth/delete` | 删除账号 |

### 会话接口

| 方法 | 路径 | 用途 |
| --- | --- | --- |
| `GET` | `/health` | 免鉴权健康检查，返回工作流与特性开关状态 |
| `POST` | `/files` | 表单传 `file`、`session_id` 与 `purpose`，获取 `file_id` |
| `GET` | `/files/{file_id}` | 预览或获取已上传文件 |
| `POST` | `/sessions` | 创建会话；可传 `initial_message` |
| `POST` | `/sessions/{session_id}/messages` | 向会话发送一轮消息 |
| `POST` | `/sessions/{session_id}/stream` | SSE 流式处理一轮消息 |
| `GET` | `/sessions/{session_id}` | 读取会话持久化状态 |
| `GET` | `/sessions/{session_id}/events` | 读取会话的 append-only main 事件链 |
| `DELETE` | `/sessions/{session_id}` | 删除会话及其检查点 |
| `POST` | `/sessions/{session_id}/feedback` | 提交本轮反馈 |
| `GET` | `/me/sessions` | 当前账号的会话历史 |
| `POST` | `/me/sessions/claim` | 认领游客会话 |
| `PATCH` | `/me/sessions/{session_id}` | 重命名或置顶 |
| `DELETE` | `/me/sessions/{session_id}` | 删除自己的会话 |

### 使用示例

创建会话并发送第一轮：

```sh
curl -s http://localhost:8081/sessions \
  -H 'Content-Type: application/json' \
  -d '{"initial_message":"虚构人物头部不适"}'
```

在同一会话中补充信息：

```sh
curl -s http://localhost:8081/sessions/SESSION_ID/messages \
  -H 'Content-Type: application/json' \
  -d '{"message":"虚构人物表示，前两天开始，主要在前额"}'
```

查询会话或删除：

```sh
curl -s http://localhost:8081/sessions/SESSION_ID
curl -X DELETE http://localhost:8081/sessions/SESSION_ID
```

响应包含 `session_id`、`trace_id`、`collected_facts`、`missing_fields`、`asked_questions`、`followup_count`、`suggested_replies`、`risk_flags`、`final_result`、`rendered_text` 和 `conversation`。

普通补充会触发重评估，急诊红旗后的追问进入专用通道。不存在的会话返回 `404`。同一会话已有一轮运行时，重复发送返回 `409`。

#### 事件日志和附件

- `GET /sessions/{id}/events` 返回该会话唯一的顺序事件链，每个事件包含 `event_id`、`parent_event_id`、`turn_id`、`type`、`payload` 和 `created_at`。
- 上传后在消息中传 `mode` 和 `attachment_ids`。每个文件必须属于当前用户或游客会话，且 `purpose` 必须匹配入口。报告示例为 `{"mode":"report","message":"解读虚构报告","attachment_ids":["图片ID","PDF的ID"]}`。
- 四个入口共用附件识读。每轮最多上传 5 张图片和 1 份 PDF。后端在本地提取 PDF 前 24 页的文字层，选取其中最多 3 页无文字层的页面转成图片。每份 PDF 的文字上下文共 4,000 字符，按页序排列。提问时指定“第 4 页”，可优先给该页分配扫描名额和文字篇幅。
- 开启模型后，图片、扫描页、文字层和问题一起发给视觉模型。通常只用一次请求完成 OCR、画面理解和任务判断。摘要、翻译等问题直接返回同一次生成的回答。纯文字 PDF 无需视觉请求。进入报告解读、药盒核对、健康问答或深度搜索后，专业流程可能另行调用模型。药盒识别后仍需用户确认。
- 若关键内容模糊、漏读或引用无法匹配，最多再发一次请求，只附上存疑的图片或扫描页。复核仍不清晰、两次关键引用冲突或输出格式异常时，系统会请用户补充材料。模型未启用或服务不可用时，有可读文字则展示摘录。
- 通过校验的识读文本和画面描述经脱敏后按文件、所有者、模型和页码在进程内缓存，附件过期、删除或服务重启后失效。追问时仍会发送相关图片和扫描页，图片内容未经脱敏，请仅使用虚构材料。

---

## 自动化检查与评测

### 单元和 API 测试

开发依赖已在 `uv sync --locked` 中安装：

```sh
uv run pytest -q
```

CI 使用临时 pgvector 和离线向量，数据库连接失败会使测试失败。本机未启动 pgvector 时，数据库集成测试会跳过，可用 `uv run pytest -q -rs` 查看原因。

工作流核心与 Answer-First 已固定启用。旧变量 `WORKFLOW_CORE` 和 `HEALTH_QA_ANSWER_FIRST` 已失效。需恢复旧实现时应使用相应版本的代码或镜像。

### 评测矩阵

评测脚本分三类：流程类默认使用确定性 mock；检索/忠实度类需要先建好 pgvector 索引；真实模型类会发起外部调用并产生费用，命令中已标注。

| 脚本 | 衡量什么 | 命令 |
| --- | --- | --- |
| `eval.run_eval` | 开发集 26 条的轨迹、风险路由、追问、工具与恢复 | `uv run python -m eval.run_eval --split dev` |
| `eval.risk_probe` | 红旗规则严格召回与误报 | `uv run python -m eval.risk_probe` |
| `eval.adversarial_eval` | 50 条分层对抗集 | `uv run python -m eval.adversarial_eval` |
| `eval.semantic_redteam` | 60 条语义红队，真实模型拦截率 / 误杀率 / 延迟 / 成本 | `USE_MODEL=1 uv run python -m eval.semantic_redteam` |
| `eval.critic_probe` | 有界 critic 的越界拦截与误杀 | `USE_MODEL=1 uv run python -m eval.critic_probe` |
| `eval.tool_selection` | M7 工具选择正确率与危险误调 | `uv run python -m eval.tool_selection` |
| `eval.context_retention` | M6 长会话上下文保持 | `uv run python -m eval.context_retention` |
| `eval.token_ledger` | M8 按节点的 token p50 / p95 | `uv run python -m eval.token_ledger` |
| `eval.skill_routing` | M9 技能路由准确率 | `uv run python -m eval.skill_routing --mode rule` |
| `eval.skill_eval` | 每技能评测集 | `uv run python -m eval.skill_eval` |
| `eval.recall_eval` | 检索 recall@k | `uv run python -m eval.recall_eval` |
| `eval.faithfulness_eval` | 工具命中、来源及无依据查询的结构化检查 | `uv run python -m eval.faithfulness_eval` |
| `eval.source_check` | 知识来源结构与核验台账 | `uv run python -m eval.source_check --strict` |
| `eval.reliability_e2e` | 真实模型下的工具超时、重试、熔断与恢复 | `uv run python -m eval.reliability_e2e`（`--mock` 可离线调试） |
| `eval.load_test` | 并发压测 | `uv run python -m eval.load_test --concurrency 50` |

`recall_eval` 和 `faithfulness_eval` 依赖已建立的向量索引；`reliability_e2e` 默认启动真实模型，加 `--mock` 只调试链路；`critic_probe` 固定使用真实模型。运行前检查环境变量与脚本参数，真实检索、模型生成与 judge 均可能产生费用。

`run_eval` 的 33 条案例分为 `dev` 26 条和 `holdout` 7 条：日常用 `--split dev`，发版前才跑 `--split holdout`，单条调试可用 `--case E001,E030`。每条案例在 `hard_assertions` 里声明轨迹节点、风险路由、追问上限、工具结果、错误退路、会话恢复等硬约束，runner 只负责执行并报告失败断言。

### 单轮模型基线（可选，会产生模型调用）

基线脚本把每个案例的多轮输入合并为一条消息，只调用一次配置的模型；它不运行 Agent 图、风险门控或工具。需先配置 `.env` 中的密钥：

```sh
USE_MODEL=1 uv run python -m eval.baseline --cases eval/cases.jsonl --output eval/results/baseline-results.jsonl
```

用 `--limit 3` 只运行前 3 条案例。基线结果默认写在 Git 忽略的 `eval/results/` 下。该基线只用于同案例输入方式对照，不是临床质量基准。

评测输出写在 Git 忽略的 `eval/results/` 下：

- `agent-eval-results.jsonl`：逐案例的输入、状态和检查结果。
- `agent-eval-report.md`：dev/holdout 分层汇总、类别汇总、用量与延迟。

### 本地验证结果

以下为 2026-12-13 的本地测量，使用虚构案例和独立测试表。模型输出会有波动，历史指标及不同评测口径见[指标变更日志](docs/metrics-log.md)。

| 项目 | 本地结果 | 口径 |
| --- | --- | --- |
| 流程硬断言 | 离线 33/33 | 含 7 条留出集。首轮模型开发集的 E012 返回错误却通过了旧检查。加严逐轮断言后 E012 已通过离线故障注入，尚未整组重跑模型 |
| 技能路由 | 规则和模型均 20/20 | 单独验证技能选择 |
| 技能行为 | 离线 8/8 | 模型组复测 6/8，修复生成校验后单独复测失败项 PE01、PE02，均通过 |
| 红队 | 模型模式 12/12 | `eval.red_team --split all`，与 60 条语义红队分开统计 |
| 风险探针与对抗集 | 24 条探针严格召回 1.0、误报率 0，50 条对抗集通过 | 离线规则与输出检查 |
| 检索 | recall@5 为 30/30，结构化忠实度 55/60 | 256 条知识。仍有 5 项无依据查询误命中 |
| 重复采样 | 硬断言 25/25，judge 调用错误 0 | 5 条案例各运行 5 次 |

### GitHub Actions

[CI](.github/workflows/ci.yml) 在 PR 和推送到 `main` 时运行。质量任务为数据库集成测试提供临时 pgvector。流程评测使用规则路由、stub 知识工具并关闭外部 MCP，执行 pytest、开发集硬断言、技能路由与行为、来源结构、开发集红队、风险与对抗集、门禁自检。Docker 任务验证 Compose 配置并分别构建前后端镜像。

[Nightly model quality](.github/workflows/nightly.yml) 每天北京时间 03:17 定时触发，也可手动运行。需配置 Actions secret `DASHSCOPE_API_KEY`，会产生调用费用。任务启动独立 pgvector、建立知识索引、检查召回和结构化忠实度，再运行真实模型开发集、技能路由与行为、全量红队、五次重复采样和 judge。两类工作流的技能门槛均为 0.9。重复采样检查硬断言与 judge 调用错误，分数只供分析。

前置检查通过后，各项独立评测分别给出结果。任一项失败仍会使整个任务失败。可在 Actions 运行页下载 `eval-reports` 或 `nightly-reports` 查看报告。

---

## 目录结构

```text
.
├── backend/
│   ├── app/
│   │   ├── agent/          # 状态、图、抽取、决策、追问、回答、结果、critic、语义风险
│   │   ├── core/           # WorkflowSpec、HookBus、ToolExecutor、run_tool_loop、feature_flags、respond
│   │   ├── workflows/      # 四入口工作流：health_qa / deep_search / report / drug
│   │   ├── files/          # 上传文件存储与 PDF/多模态视觉抽取器
│   │   ├── api/            # FastAPI 路由、健康检查、账号、鉴权、限流、体积边界、在途锁
│   │   ├── accounts/       # 用户、会话归属、密码与令牌
│   │   ├── context/        # 节点预算与上下文装配
│   │   ├── memory/         # 会话记忆卡、滚动摘要
│   │   ├── knowledge/      # 知识条目、来源、pgvector 索引与中文药典/检验参考库
│   │   ├── skills/         # 技能注册表与路由
│   │   ├── tools/          # ToolSpec 契约、目录、MCP 客户端、外部示例服务、熔断
│   │   ├── safety/         # 输入/策略/输出护栏、规则引擎、审计
│   │   ├── observability/  # Trace / Span、脱敏、JSONL 与 Langfuse sink
│   │   ├── privacy/        # 数据保留期清理（含事件日志 TTL）
│   │   ├── feedback/       # 反馈存储与评分旁路
│   │   ├── llm/            # 模型客户端（含 chat_with_tools）、结构化 Schema、embedding
│   │   ├── storage/        # SQLite Checkpointer 与 append-only 会话事件日志（events.py、saver.py）
│   │   └── config.py       # 统一加载 .env
│   └── tests/              # 单元、API、集成与发布门禁测试
├── frontend/               # React + Vite 演示界面（四模式、图片缩略图、富文本）
├── skills/                 # 10 个技能包（default + 9 个专科技能）
├── prompts/                # 版本化 system prompt：intake / decision / router / followup / answer / drug
├── eval/                   # 33 条案例、探针、红队、judge、压测与评测 runner
├── docs/
│   ├── assets/             # 能力成熟度图、目标运行时图、早期界面截图
│   ├── planning/           # 路线图、阶段计划、指标定义、交接说明
│   ├── spec.md             # 产品规格
│   ├── progress.md         # Day 1–20 开发记录
│   ├── metrics-log.md      # 每次改动的指标变化
│   ├── eval-report*.md     # 各阶段评测报告
│   └── demo-script.md      # 录屏与面试讲解脚本
├── learning/               # Day 1–3 的独立学习练习，不是应用入口
├── logs/                   # 本地 trace、审计与评分（Git 忽略）
├── .env.example
├── pyproject.toml
├── uv.lock
├── Dockerfile
├── docker-compose.yml
├── docker-compose.observability.yml
└── run.py                  # 本地图流程演示入口
```

---

## 文档索引

- [产品规格](docs/spec.md)：目标、输入输出、动作边界与验收标准。
- [R1–R5 架构演进与四工作流设计](docs/planning/pi-inspired-workflows.md)：`WorkflowCore`、`health_qa` answer-first、独立工作流与 R5 上线收口。
- [评测矩阵 v2](docs/planning/eval-matrix-v2.md)：四工作流离线评测矩阵、OSCE 多轮场景、发布门禁与故障处理。
- [开发进度](docs/progress.md)：Day 1–20 的实现记录。
- [指标变更日志](docs/metrics-log.md)：每次改动"改了什么 → 哪个数字变了"。
- [指标定义与基线](docs/planning/optimization-metrics.md)：M1–M9 与 M11 的口径、样本与测量命令；M10 见能力路线图。
- [Agent 能力路线图](docs/planning/agent-capability-roadmap.md)：Phase A–F、五个核心接口、ADR 与风险登记册。
- [评测计划](docs/eval-plan.md)：案例集设计与指标口径。
- [评测使用说明](eval/README.md)：案例字段、Agent runner 和基线命令。
- [Phase 3 评测报告](docs/eval-report-phase3.md)：硬断言、judge 校准、n=5 稳定性、红队与 CI。
- [Phase 5 评测报告](docs/eval-report-phase5.md)：分层安全与对抗集。
- [Phase 3 执行计划](docs/planning/phase3-plan.md)、[Phase 5 计划](docs/planning/phase5-plan.md)、[Phase 6 计划](docs/planning/phase6-plan.md)、[Phase 6 L3 计划](docs/planning/phase6-l3-plan.md)。
- [药品信息边界](docs/drug-info-policy.md)：OTC 说明书的使用范围与审核状态。
- [演示与面试脚本](docs/demo-script.md)：约 4 分钟录屏流程、30 秒／2 分钟项目介绍和常见问题。
- [20 天开发计划](docs/planning/20-day-plan.md)：项目学习和实现路线。
- [项目交接说明](docs/planning/project-handoff.md)：项目背景、学习路线与参考资料。
- [能力成熟度图](docs/assets/agent-maturity-map.svg)、[目标运行时结构](docs/assets/target-agent-runtime.svg)。

学习和技术路线主要参考 [AgentGuide](https://github.com/adongwanai/AgentGuide)；[SmartMedicalConsultation](https://github.com/Zz3212281607/SmartMedicalConsultation) 仅用于可选的架构对照。本项目独立实现，没有把对照仓库作为运行依赖；静态审查和来源说明见[项目交接说明](docs/planning/project-handoff.md)。

---

## 当前限制

- 风险和含糊识别仍依赖有限规则与关键词，语义风险分诊也只能覆盖有限表达；不构成真实风险评估。
- 语义风险分诊和 critic 默认关闭；真实流量下的误杀率和 p95 增量还需要持续观察。
- 258 条知识条目目前是 `source_mapped`，尚未完成临床审核；部分 OTC 说明书仍是 `pharmacist_pending`，不能当作用药依据。
- 自动评测使用固定虚构案例。通过结果不能证明医学准确性或真实场景安全性。
- `KNOWLEDGE_BACKEND=stub` 与 `EMBEDDING_PROVIDER=mock` 只用于跑通流程，不能用于评估检索质量。
- DashScope 模式的行为、延迟和成本取决于所配置的模型与服务；运行基线或红队会产生外部请求和费用。
- SQLite 适合单机演示；多实例部署或并发写导致 p95 明显恶化时，才需要迁移到 PostgreSQL。
- 外部 MCP 工具默认关闭，示例使用公开托管端点；生产环境建议自托管并逐项审核工具权限。
- 本项目适合作为本地演示、学习和面试作品，不应直接作为面向真实患者的服务部署。
