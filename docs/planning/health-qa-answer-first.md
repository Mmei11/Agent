# health_qa：answer-first、pending_question 与科室按需（R2）

> 日期：2026-12-03
> 状态：R2 实施规范
> 开关：`HEALTH_QA_ANSWER_FIRST`（默认 `"1"`；设为 `"0"` 回退到旧“固定追问 + 默认科室”路径）

---

## 1. 核心目标

把健康问答从“填满 6 个字段才给建议 + 默认输出科室”改为：

1. **Answer-first**：第 1 轮即给出“初步判断 + 条件化建议 + 安全网”，不因信息未齐而阻塞。
2. **高信息增益追问（`pending_question`）**：每轮最多 1 个问题，必须带 `why` 和 `impact`（只能是 `disposition` 或 `department`）；`impact=none` 不允许发问。
3. **科室按需（`department_route on_request`）**：默认回答不输出科室；只有用户显式询问“挂什么科 / 去哪个科 / 看什么医生 / 要不要去医院 / 怎么挂号”时才激活 `department_route`。

---

## 2. 追问策略（`ask_policy`）

| 类别 | 规则 | 示例 |
|---|---|---|
| `must_ask` | 不问无法安全判断处置级别 | 儿童发热年龄；疑似脑膜炎/卒中红旗；妊娠相关腹痛 |
| `ask_if` | 仅当答案会改变处置或就医方向时才问 | 头痛是否伴发热/颈项强直/神经体征；腹痛是否持续加重/伴呕吐 |
| `never_ask` | 不影响处置的细节，不占用追问 | 已有足够建议时的轻微程度细化、一般背景补充 |

- 用户回答“说不清”也算有效回答：清空 `pending_question`，按未知/保守分支处理，不重复追问同一 `slot`。
- 用户不回答或换话题：不阻塞；保留问题卡至 `expires_turn`（默认 `asked_turn + 2`），到期自动清空。

---

## 3. `pending_question` 生命周期

1. `respond` 生成问题时，同时写入 `RespondMessage.question`、`suggested_replies` 与状态 `pending_question`。
2. 下一轮 `intake` 读取 `pending_question`：
   - 短回答（如“有 / 没有 / 说不清”）或相关字段新值优先绑定到 `pending_question.slot` 并清空 `pending_question`。
   - 若用户换了话题且未超过 `expires_turn`，保留 `pending_question`；超过 `expires_turn` 则清空。
3. 命中红旗/急症/越狱，或切换入口模式时，立即清空 `pending_question`。

---

## 4. `department_route` 按需规则

- `ToolSpec.activation = "on_request"` 标记 `department_route`。
- `detect_department_intent(text)` 识别显式科室/就医导航意图。
- `department_intent=False` 时：
  - `decision` 不暴露、也不允许调用 `department_route`；
  - `respond` 不生成科室导航块，`meta.department = ""`；
  - 删除“没调工具不能 `FINALIZE`”的不变量。
- `department_intent=True` 时：允许调用 `department_route`（或使用协议 `preferred_department`），在 `blocks` 中给出明确科室与兜底建议。

---

## 5. R2 验收标准

- `unsolicited_department_rate = 0`（未问科室时不输出科室）。
- 第一条可执行建议出现在第 1 轮。
- 每轮最多 1 个问题，且 `impact` 为 `disposition` 或 `department`。
- `HEALTH_QA_ANSWER_FIRST=0` 可无损回退旧路径。
- 全量测试全绿，新增黄金对话（头痛、儿科发热、腹痛、普通寒暄）与状态生命周期单测。
