# Consult/Lab 当前交接

分支 `main` · 本阶段基线 `ab600e6` · 跨病种引用校验加固已完成（当前提交见 `git log -1`）

## 1. 当前目标及验收标准

本阶段目标：修复健康问答引用校验的跨病种误引。旧规则只要正文与资料出现任意两个二字词重合就展示来源，离线复现中“感冒后起皮疹”会误引流感诊疗方案（靠“多为/引起/病毒”或“洗手/保持/通风”通过）。

验收标准（已满足）：
- 引用必须基于正文与资料共享“包含主题词的连续片段”，泛词、虚词和跨词碎片不计入。
- 结膜炎、头痛等既有引用保持；皮疹、流感、腹泻、儿童发热的合理引用保留；跨病种误引被拦截。
- 离线回归通过，未调用真实模型。

## 2. 已完成的改动及相关文件路径

- `backend/app/workflows/health_qa/grounding.py`：重写 `cited_guidelines` 的正文校验，新增虚词表、泛词停用表、二字主题窗口提取与连续片段重合判断；`guideline_candidates` 与追问过滤未改。
- `backend/tests/test_health_qa_grounding.py`：新增 6 条跨病种离线用例（皮疹防误引流感、皮疹合理引用、腹泻防误引流感与结膜炎、流感合理引用、儿童发热合理引用、仅泛词不引用），用例读取真实知识条目与出处。
- `README.md`：同步 432 行引用校验描述。
- `HANDOFF.md`：本交接。
- 上一阶段改动见 `git show --stat 286d0ff`（引用与追问修复）及 `ab600e6`（接力文档）。

## 3. 关键技术决策及原因

- 采用“二字主题窗口 + 相邻字一致”校验：从资料正文前 320 字提取二字窗口，排除虚词、泛词/通用防护词，以及夹在两个泛词之间的跨词碎片（如“病毒引起”中的“毒引”）；正文必须与其中某个窗口连续重合至少三字才认定为采用。
- 这样“多为/引起/病毒/保持/洗手/通风”等零散重合不再足以展示来源，而“结膜炎”“毛巾”“皮疹”“接种疫苗”“腹泻”等共享片段仍能通过。
- 保持 `guideline_candidates` 标题锚定与 `topic_terms` 逻辑不变，未改检索、提示词或模型调用。

## 4. 已执行的测试与真实结果

本轮：
- 改动前复现基线：`USE_MODEL=0 MCP_ENABLED=0 KNOWLEDGE_BACKEND=stub .venv/bin/python -m pytest -q --disable-warnings backend/tests/test_health_qa_grounding.py backend/tests/test_health_qa_r2.py backend/tests/test_graph_phase5.py` → 38 通过、0 失败、0 跳过、6 条警告，与交接一致。
- 改动后同一命令 → 44 通过、0 失败、0 跳过、6 条警告。
- 健康问答相关扩展：同一环境加跑 `backend/tests/test_health_qa_memory.py`、`backend/tests/test_deep_search_workflow.py` → 70 通过、0 失败、0 跳过。
- 全量离线：同环境 `pytest -q --disable-warnings` → 937 通过、0 失败、0 跳过、6 条警告（原 931 + 新增 6），未调用真实模型。
- 离线探查（真实知识条目 + 虚构问答，未调模型）：旧规则对“感冒后起皮疹”误引流感条目两条；新规则仅保留皮疹条目。

历史记录（`286d0ff`）：全量 pytest 931 通过。CN02 使用 `qwen3.8-max` 复测一次，相关引用 0/3 → 2/2，无虚构症状追问 1/2 → 2/2。对话 AI 按 Rubric 审阅，两次均 23/23，未经独立裁判或医生评审。单题复测授权已用完。

## 5. 尚未解决的问题及失败过的方案

- 口语病名与规范标题不一致（“流感”对“流行性感冒”、“拉肚子”对“腹泻”）时，候选标题锚定可能不命中，导致不展示引用；本轮未改。
- 标题子串误配仍可能让弱相关条目进入提示词（如“感冒”命中“流行性感冒”标题），现由引用校验阻止其展示为来源。
- 校验仍是词面启发式：正文完全改写、与资料无三字以上连续重合时会漏掉合理引用；跨病种表现只经离线虚构问答验证，不能证明医学准确性。
- 本机对比报告 `eval/results/healthbench/CN02-comparison.md` 被 Git 忽略，其他工作区可能没有。

## 6. 下一步具体操作

1. 接手先运行 `git status -sb` 和 `git log -3 --oneline`，核对分支、提交及本地改动。
2. 复现本阶段基线：

```sh
USE_MODEL=0 MCP_ENABLED=0 KNOWLEDGE_BACKEND=stub .venv/bin/python -m pytest -q --disable-warnings backend/tests/test_health_qa_grounding.py backend/tests/test_health_qa_r2.py backend/tests/test_graph_phase5.py
```

预期 44 通过、0 失败、0 跳过。当前无待执行的评测；若继续跨病种召回，可先评估口语别名锚定（如“流感/流行性感冒”），再做真实模型验证，后者需用户单独授权。
