# Consult/Lab 当前交接

分支 `main` · 上阶段基线 `ec78d63` · 口语别名锚定已完成（当前提交见 `git log -1`）

## 1. 当前目标及验收标准

本阶段目标：为健康问答的就医指引候选锚定补充口语病名别名，解决“流感”对不上标题“流行性感冒”、“拉肚子”对不上“腹泻”、“发烧”对不上“发热”等漏召回。

验收标准（已满足）：
- 查询含口语别名时，能锚定到对应规范标题的指引候选；别名只放宽候选锚定，不放宽引用校验。
- 不把“感冒”映射为“流行性感冒”，跨病种误引仍被拦截。
- 离线回归与全量测试通过，未调用真实模型。

## 2. 已完成的改动及相关文件路径

- `backend/app/workflows/health_qa/grounding.py`：新增 `_TOPIC_ALIASES` 口语别名表，`guideline_candidates` 发现消息含别名时补充规范标题用词参与锚定；引用校验逻辑未改。
- `backend/tests/test_health_qa_grounding.py`：新增 11 条离线用例（7 条别名参数化锚定，以及只锚定对应主题、流感/腹泻口语查询合理引用、感冒伴发烧起疹子仍不误引流感）。
- `README.md`：同步 432 行候选锚定说明。
- `HANDOFF.md`：本交接。
- 上阶段（`ec78d63`）：收紧跨病种引用校验，见 `git show --stat ec78d63`。

## 3. 关键技术决策及原因

- 别名表放在 `grounding.py`，只覆盖知识库现有标题对应的口语说法：流感→流行性感冒，拉肚子/拉稀/闹肚子→腹泻，发烧/高烧→发热，疹子/红疹→皮疹，肚子疼/肚子痛→腹痛，胸口疼/胸口痛→胸痛，心慌→心悸，头疼→头痛，天旋地转→眩晕，小便疼/小便痛→尿痛。
- 仅在 `guideline_candidates` 中按消息子串命中别名后补充规范词，不放宽引用校验，不改检索层、知识条目或提示词。
- 刻意不把“感冒”映射到“流行性感冒”：普通感冒与流感概念不同，避免制造新的跨病种误引。

## 4. 已执行的测试与真实结果

本轮：
- 改动前离线探查（真实知识条目，未调模型）：“得了流感”“拉肚子怎么护理”“孩子发烧39度”“肚子疼”“胸口疼”均无候选。
- 改动后交接基线命令：`USE_MODEL=0 MCP_ENABLED=0 KNOWLEDGE_BACKEND=stub .venv/bin/python -m pytest -q --disable-warnings backend/tests/test_health_qa_grounding.py backend/tests/test_health_qa_r2.py backend/tests/test_graph_phase5.py` → 55 通过、0 失败、0 跳过、6 条警告。
- 全量离线：同环境 `pytest -q --disable-warnings` → 948 通过、0 失败、0 跳过、6 条警告（上阶段 937 + 新增 11），未调用真实模型。

历史记录（`ec78d63`）：全量离线 pytest 937 通过；交接基线命令 44 通过。`286d0ff` 的 CN02 真模型复测一次（引用 0/3 → 2/2，追问 1/2 → 2/2），单题复测授权已用完。

## 5. 尚未解决的问题及失败过的方案

- 别名表是人工维护的有限集合，未覆盖的口语说法（如“拉肚”“热得厉害”）仍可能无法锚定候选；别名仅在消息原话中做子串匹配，不识别复杂改写。
- 标题子串误配仍可能让弱相关条目进入提示词（如“感冒”命中“流行性感冒”标题），由引用校验阻止展示。
- 引用校验与别名锚定都是词面启发式，只经离线虚构问答验证，不能证明医学准确性。
- 本机对比报告 `eval/results/healthbench/CN02-comparison.md` 被 Git 忽略，其他工作区可能没有。

## 6. 下一步具体操作

1. 接手先运行 `git status -sb` 和 `git log -3 --oneline`，核对分支、提交及本地改动。
2. 复现本阶段基线：

```sh
USE_MODEL=0 MCP_ENABLED=0 KNOWLEDGE_BACKEND=stub .venv/bin/python -m pytest -q --disable-warnings backend/tests/test_health_qa_grounding.py backend/tests/test_health_qa_r2.py backend/tests/test_graph_phase5.py
```

预期 55 通过、0 失败、0 跳过。当前无待执行的评测；如需验证真实模型与口语查询表现，需用户单独授权后调用。
