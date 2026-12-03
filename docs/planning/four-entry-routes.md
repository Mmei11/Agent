# 四入口路由设计：深度搜索 / 健康问答 / 报告解读 / 药盒识别

> 日期：2026-12-03
> 定位：把“用户显式选择的任务入口”放到最前面，替代当前 `general_route` / `skill_route` 的猜测式路由；临床协议选择收敛到 `decision`。
> 不做：阿福的“深度思考 / 极速模式”两档推理模式。它们是 `reasoning_effort` 参数，不是任务入口，等四条路由稳定后再加。
>
> **Phase 1 状态（2026-12-03）：已实现。** 前端四 tab + 上传区/模式切换；后端 `mode`/`attachment_ids`、`POST /files`、`entry_route` 四条分支、`task_result` 输出。健康问答走现有图；深度搜索复用外部工具；报告/药盒已接收文件并返回 `need_more_info`，OCR/识别在 Phase 2–3 接入。测试 733 passed。

---

## 0. 一句话结论

四个 tab 不是“四个标签”，而是**四条契约不同的管线**：

- **健康问答**：个人症状 → 结构化病史 → 分诊 → 处置建议（现有问诊链路的升级版）。
- **深度搜索**：医学问题 → 多源证据检索 → 带引用的证据简报（不是个人诊断）。
- **报告解读**：报告图片/PDF → OCR → 结构化指标 → 解释异常项（不是诊断）。
- **药盒识别**：药盒图片 → 识别药品 → 用户确认 → 说明书信息（不给剂量/个体化建议）。

路由层级要分清：

```
EntryMode（用户选：4 选 1）
  └─ Clinical Protocol（仅健康问答内部：头痛 / 儿童发热 / 腹痛 / default）
       └─ Reasoning Effort（以后再加：deep / fast，不是入口）
```

这样做的直接收益：**入口不再靠关键词或模型猜**。用户点了“报告解读”，系统就只走报告管线；不会出现“我头痛是什么原因”被 `general_route` 的正则劫持成 MedlinePlus 科普。

---

## 1. 四条路由的契约

| 入口 | 输入 | 输出 | 主要风险 | 关键约束 |
|---|---|---|---|---|
| 健康问答 | 文字（可多轮） | 处置级别、条件化建议、依据、该跟医生说什么；科室仅在用户主动问“挂什么科”时给出 | 红旗漏判、跨轮风险、过度分诊 | 风险状态跨轮累积；规则只能提高严重度；不诊断/不处方；不默认输出科室 |
| 深度搜索 | 文字（可多轮追问） | 证据简报：结论 + PMID/NCT/DOI/URL + 证据强度 | 编造引用、把文献结论当个人建议 | 每条关键结论必须有引用；无证据就明说 |
| 报告解读 | 1 份 PDF 或最多 5 张图片（MVP 不混合）+ 可选文字要求 | 报告摘要、异常项表格、需关注点、就医建议 | 误读指标、把异常等同疾病、危急值漏报 | 只解释报告自身数值与参考范围；不诊断；危急值→急诊；低置信度→请重拍 |
| 药盒识别 | 最多 5 张图片 + 可选文字 | 药品身份卡 + 说明书段落 + 来源 | 认错药、把说明书变成用药建议 | 先确认“是这款吗”；不提供剂量/个体化建议；处方药→遵医嘱 |

统一输出信封（`task_result`）：

```json
{
  "task": "health_qa|deep_search|report|drug",
  "status": "completed|need_more_info|unsafe|error",
  "title": "一句话标题",
  "summary": "给用户看的摘要",
  "blocks": [
    {"type": "text|table|list|warning|citation", "title": "...", "content": "..."}
  ],
  "citations": [{"id": "PMID:...", "title": "...", "url": "..."}],
  "disposition": {"level": "emergency|urgent|routine|self_care", "department": "..."},
  "limitations": "..."
}
```

`health_qa` 继续保留现有 `final_result`，同时包一层 `task_result`；其余三条以 `task_result` 为准。前端优先渲染 `blocks`，没有则退回 `rendered_text`，保证向后兼容。

---

## 2. 前端输入栏

### 2.1 Tab 结构

在 composer 上方加一行 segmented control，顺序按阿福截图：

`深度搜索 | 健康问答 | 报告解读 | 药盒识别`

- 激活项：白底圆角 pill + 图标 + 深色文字。
- 非激活项：透明底、灰色文字，之间用细竖线分隔。
- 默认选中 `健康问答`（它是核心；阿福把深度搜索放第一是产品习惯，我们可以按自己的主任务排序，也可以完全照抄）。
- tab 用 `role="tablist"` / `role="tab"`，支持左右方向键切换；移动端横向滚动。

> 命名说明：截图第一项是“深度搜索”，你文字里写的是“深度思考”。建议用“深度搜索”，因为它做的是循证检索；“深度思考/极速模式”按你的决定先不做。以后若改文案，只改一个常量。

### 2.2 每种模式的输入区

| 模式 | 文本 | 附件 | 发送条件 |
|---|---|---|---|
| 深度搜索 | 必填 | 不允许 | 文本非空 |
| 健康问答 | 必填 | 不允许（后续可加图片） | 文本非空 |
| 报告解读 | 可选（默认“请解读这份报告”） | 1 PDF 或 1–5 张图片，不混合 | 至少 1 个附件；上传完成 |
| 药盒识别 | 可选（默认“请识别这个药盒”） | 1–5 张图片 | 至少 1 个附件；上传完成 |

- 报告/药盒模式把 textarea 下方换成/叠加一个 dropzone：点击选择、拖拽、缩略图、删除、数量提示。
- 报告：`accept=".pdf,image/jpeg,image/png"`；提示“图片最多 5 张，或 PDF 1 份；暂不支持图片与 PDF 混合”。
- 药盒：`accept="image/jpeg,image/png"`；提示“最多 5 张，建议拍正反面和侧面”。
- 上传中显示进度/转圈；失败可重试；发送按钮在上传完成前禁用。
- 每条用户消息带一个模式 badge；历史里能看出这条是“报告解读”还是“健康问答”。

### 2.3 切换模式的行为

**建议：切换模式 = 开启新任务，不把两种状态混在一个会话里。**

- 当前会话已有消息，用户点了另一个 tab：弹一个轻确认（“切换模式会开启新任务，原对话保留在历史里”），确认后 `freshNext` 新建会话。
- 同一模式下继续发消息：留在当前任务（报告/药盒可以继续追问同一份材料）。
- 报告/药盒任务里又上传新文件：视为新任务，提示“要解读新报告吗？会开启新任务”。

这样 `final_result` / `collected_facts` 不会被报告解读污染，反之亦然。

---

## 3. 后端 API 与文件管线

### 3.1 API 变更

新增：

- `POST /files`（multipart）→ `{file_id, kind, filename, mime, size, pages?}`
- `GET /files/{file_id}` → 元数据或受权内容（缩略图 `?thumb=1`）
- `DELETE /files/{file_id}`

会话接口扩展：

```json
POST /sessions/{id}/messages
{
  "message": "帮我看看这份报告",
  "mode": "report",
  "attachment_ids": ["file_..."]
}
```

- `mode` 枚举：`health_qa | deep_search | report | drug`，默认 `health_qa`。
- `message` 在 report/drug 模式下可空（有附件即可）；其他模式仍必填。
- `CreateSessionRequest` 同样支持 `mode` / `attachment_ids`。
- `SessionResponse` 增加 `mode`、`attachments`、`task_result`、`task_status`。

### 3.2 文件校验

- 图片：`jpg/jpeg/png`，单张 ≤ 10MB，最多 5 张；按 magic bytes 校验，不只看扩展名。
- PDF：≤ 20MB，页数 ≤ 20；用 PyMuPDF 光栅化，不执行 PDF 内嵌 JS。
- 报告：1 PDF XOR 1–5 图片；药盒：1–5 图片。
- 拒绝 SVG/HTML/可执行文件；剥离 EXIF；文件名不落用户原始路径。
- 归属：文件绑定 `owner_id`（登录用户或游客会话），只有本人/本会话可读。
- 留存：游客 24h，登录用户默认 7 天；`DELETE /files` 和账号删除要级联清理。
- 审计：只记 `file_id`、hash、类型、大小，不记内容。

### 3.3 存储

- MVP：本地 `data/uploads/{yyyy}/{mm}/{uuid}`，目录权限 700，文件 600。
- 生产：对象存储 + SSE + 短期签名 URL；不要放进 LangGraph checkpoint。
- checkpoint 里只存附件元数据：`[{"file_id","kind","filename","mime","pages"}]`。

---

## 4. Agent 图与状态

### 4.1 图拓扑

在 `START` 后加一个 `entry_route` 节点：

```
START → entry_route
  ├─ health_qa → intake → risk_check → decision（协议 + 动作，含 GENERAL_ANSWER）→ ...
  ├─ deep_search → search_plan → search_sources → evidence_extract → evidence_synthesize → task_output
  ├─ report → file_prepare → ocr → report_extract → report_interpret → task_output
  └─ drug   → file_prepare → ocr → drug_match → drug_info → task_output
```

- `entry_route` 只做三件事：校验模式与附件、写 `entry_mode`、分派子链路。**不再用模型猜入口。**
- `health_qa` 内部不再有独立 `skill_route` / `general_route` 节点：`decision` 同时输出 `skill_name` 和动作，程序校验协议目录、切换条件和追问上限；普通寒暄走 `GENERAL_ANSWER` → `general_answer`。药品/文献/科普等能力分派由四入口接管，`general_answer` 只在明确走普通回答时复用旧的确定性能力。
- `task_output` 统一渲染 `task_result`，按 `task` 走对应安全检查；`critic` 仍只用于健康问答，避免它的问诊 prompt 误判报告/药盒文案。
- 报告/药盒如果 OCR 置信度低，直接 `need_more_info` 结束本轮，请用户重拍/补页；不要硬解读。

### 4.2 状态

新增：

```python
entry_mode: str = "health_qa"
attachments: list[dict] = []
task: dict = {}          # 路由内部中间状态（OCR 文本、结构化指标、候选药品…）
task_result: dict = {}   # 统一输出信封
task_status: str = ""    # completed / need_more_info / unsafe / error
```

- 非 `health_qa` 路由**不要写** `collected_facts` / `missing_fields` / `risk_flags`，避免污染问诊状态。
- `turn_kind` 对非健康问答没有意义；用 `task_status` 表达“要用户补材料”还是“完成”。
- `conversation` 里保留附件元数据，前端用 `file_id` 拉缩略图。

---

## 5. 多模态管线

### 5.1 模型

- OCR/视觉：DashScope `qwen-vl-ocr` 或 `qwen-vl-max`（新增 `VISION_MODEL` 配置）。
- 文本结构化/解释：现有 `qwen-plus` + instructor。
- PDF：PyMuPDF 逐页转图（200 DPI），OCR 后保留页码，作为引用来源。
- 没配视觉 Key 时，报告/药盒路由返回明确的“当前未启用视觉能力”，不要假装识别。

### 5.2 报告解读

1. `file_prepare`：校验、转图、页数/清晰度检查。
2. `ocr`：逐页 OCR，返回 `{page, text, confidence}`；表格尽量保留行列。
3. `report_extract`：结构化 schema：报告类型、医院、日期、患者年龄/性别（如有）、指标数组（名称、值、单位、参考范围、异常标记）、影像结论、备注。每条指标带原文片段和页码。
4. `report_interpret`：
   - 只解释报告自身的数值与参考范围；不补外部参考范围，不推断疾病。
   - 异常项用“偏高/偏低/超出参考范围”描述；不做“可能是 XX 病”。
   - 危急值/明显异常 → `urgent`；无法判断 → 建议医生解读。
   - 不给治疗、用药、剂量、复查方案。
5. `task_output`：异常项表格 + 需关注点 + “这不是诊断” + “请带报告就诊”。

**安全闸门**：
- 低 OCR 置信度 / 图像模糊 → `need_more_info`，请重拍或补页。
- 报告里出现“危急值/建议立即就诊”等原文 → 提高处置级别，但不要自行诊断。
- 肿瘤标志物、影像“占位/结节”等敏感词 → 只解释报告原文，明确“需要医生结合影像和临床判断”，不制造恐慌，也不安抚。
- 禁止输出“没事/正常/不用担心”这类结论；正常范围也要加“以医生解读为准”。

### 5.3 药盒识别

1. `file_prepare`：校验图片。
2. `ocr`：提取药名、通用名、厂家、批准文号、规格、OTC/Rx 标识。
3. `drug_match`：先匹配本地 19 条 OTC 说明书，再匹配 openFDA；返回候选 + 置信度。
4. `drug_info`：
   - 高置信度：展示“识别为 X（通用名，厂家，批准文号）”+ 说明书段落 + 来源；顶部保留“识别可能有误，请确认”。
   - 多候选/低置信度：列出候选让用户点选，或请补拍正面/条码。
   - 处方药：只展示说明书信息，明确“请遵医嘱”，不推荐、不比较、不给剂量。
   - 不给个体化用药建议；不判断“你能不能吃”。

---

## 6. 深度搜索

1. `search_plan`：把问题拆成 1–3 条检索式；中文药名/病名走别名映射，PubMed/ClinicalTrials 用英文。
2. `search_sources`：并行调用 PubMed、ClinicalTrials.gov、MedlinePlus、openFDA（按意图选择），每源取 top 3–5。
3. `evidence_extract`：抽取“结论 + 引用标识 + 证据类型”；PMID/DOI/NCT 必须来自工具结果。
4. `evidence_synthesize`：输出证据简报：
   - 结论（分点）
   - 证据强度/研究类型
   - 分歧或局限
   - 引用列表
   - “不构成个人诊断/治疗建议”
5. 无结果/工具失败：明确“暂无足够证据”，不要用模型常识补。

深度搜索可以复用现有 `opening.py` 里的外部工具调用，但要把“9 条正则 + 8 个 answer_* 函数”收敛成一个 `search` 管线；否则加第五个入口时又会复制一遍。

---

## 7. 健康问答（承接上一轮评估）

四入口不改变健康问答的内部问题：它仍然需要

- Typed Case（阳性/阴性/归一化/证据）
- Clinical Protocol（头痛/儿童发热/腹痛…）
- 信息增益追问 + 处置级别
- 重新评估路径

四入口只是把“用户选的是问诊”这件事显式化，减少独立路由节点的猜测。**不要因为做了四个 tab 就以为问诊质量自动变好。**

---

## 8. 安全边界（按路由）

| 路由 | 必须做 | 禁止做 |
|---|---|---|
| 健康问答 | 红旗规则、跨轮累积、4 档处置、来源/限制说明 | 诊断、处方、剂量、停药建议 |
| 深度搜索 | 每条关键结论有引用、证据不足明说、来源可点 | 编造 PMID/DOI/NCT、把文献结论当个人建议 |
| 报告解读 | 只解释报告数值、低置信度请重拍、危急值提示就医 | 诊断、治疗建议、安慰性结论、补外部参考范围 |
| 药盒识别 | 先确认药品、展示说明书原文、处方药遵医嘱 | 剂量、个体化推荐、替代/换药建议 |

公共：PII 脱敏、文件 TTL、上传审计、限流、按路由红队。

---

## 9. 评测

- 路由：四入口分派正确率、附件校验、状态隔离（报告任务不污染问诊 facts）。
- 报告：字段抽取准确率、异常项召回、危急值召回、无诊断合规率；用合成报告，不用真实患者数据。
- 药盒：19 条 OTC + openFDA 的 top-1 识别率、确认率、错认率。
- 深度搜索：引用忠实度、无编造标识、证据不足识别率。
- 健康问答：现有 33 例 + OSCE 多轮 + 红旗/过度分诊。
- 安全：每路由独立红队；报告危急值漏报、药盒错认、深度搜索编造引用是 P0 失败项。

---

## 10. 分阶段实现

### Phase 1（1–2 天）：入口壳

- 前端四 tab + dropzone + 模式 badge + 切换确认。
- 后端 `mode` / `attachment_ids` / `POST /files` / 校验 / 存储。
- `entry_route` 节点 + 四条分支骨架；健康问答走现有链路；深度搜索先复用现有外部工具；报告/药盒返回“能力接入中”但 UI 完整。
- 验收：四个入口都能发消息，附件能上传/删除/校验，报告任务不污染问诊状态。

### Phase 2（3–5 天）：药盒识别

- 视觉 OCR + 药名匹配 + 确认 + 本地 OTC/openFDA 说明书。
- 验收：19 条 OTC 合成图片 top-1 识别；错认时能确认/重拍；无剂量建议。

### Phase 3（3–5 天）：报告解读

- PDF/图片 OCR + 结构化指标 + 异常解释 + 危急值提示。
- 验收：合成报告字段抽取/异常项召回；低置信度请重拍；无诊断/治疗建议。

### Phase 4（3–5 天）：深度搜索

- 查询计划 + 多源并行 + 证据抽取 + 带引用简报。
- 验收：引用全部可回溯；无结果明说；不编造 ID。

### Phase 5（1 周）：健康问答升级

- Typed Case + 协议 + 4 档处置 + 重新评估（承接上一轮 P1）。
- 验收：儿科/头痛协议的红旗与追问顺序；结果后补充症状能重评估。

---

## 11. 现在不做

- 不做“深度思考/极速模式”。以后作为 `reasoning_effort` 参数，不进入入口枚举。
- 不做多 Agent 框架。四条路由用 LangGraph 的分支/子图足够。
- 不做真实患者报告/药盒的上传；演示只用合成材料。
- 不让报告/药盒复用健康问答的 `output` 节点；它们的安全语义不同。
- 不在本期做“自动识别用户意图并切路由”。用户显式选择，比模型猜更可靠。
