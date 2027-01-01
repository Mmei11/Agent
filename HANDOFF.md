# Consult/Lab 当前交接

分支 `main` · 最近业务代码 `286d0ff` · 接力机制已验证，当前任务完成

## 1. 当前目标及验收标准

任一编程 Agent 只读仓库即可找到当前任务、复现验证并继续工作。六节齐全，入口有效，不含密钥或私人数据。

## 2. 已完成的改动及相关文件路径

- 本阶段新增 `AGENTS.md`、`HANDOFF.md`、`CLAUDE.md`，更新 `README.md` 入口。四份文档同一提交，无运行时代码改动。
- 上一阶段已修复健康问答 CN02 的无关引用与推荐追问虚构症状。核心逻辑在 `backend/app/workflows/health_qa/grounding.py`，生成与展示在同目录 `responder_llm.py` 和 `responder.py`。完整变更见 `git show --stat 286d0ff`。

## 3. 关键技术决策及原因

- 固定约定放在 `AGENTS.md`，进度只更新本文件，避免不同模型持有不同版本。Claude Code 通过 `CLAUDE.md` 引入两份文件。
- 健康问答先向模型提供相关资料，再校验采用的编号和正文重合。追问按钮会原样发送，需避免虚构个人症状。两项均单独检查，原题 Rubric 未覆盖。

## 4. 已执行的测试与真实结果

- 本阶段静态检查通过，覆盖 README 链接、Claude 导入路径、六节非空、源码路径和常见密钥格式。未启动其他模型客户端。
- 在仓库根目录用 Python 3.11 虚拟环境执行下列离线回归，38 通过、0 失败、0 跳过、6 条警告，未调用真实模型。

```sh
USE_MODEL=0 MCP_ENABLED=0 KNOWLEDGE_BACKEND=stub .venv/bin/python -m pytest -q --disable-warnings backend/tests/test_health_qa_grounding.py backend/tests/test_health_qa_r2.py backend/tests/test_graph_phase5.py
```

- 历史记录（`286d0ff`）：全量 pytest 931 通过。CN02 使用 `qwen3.8-max` 复测一次，相关引用 0/3 → 2/2，无虚构症状追问 1/2 → 2/2。对话 AI 按 Rubric 审阅，两次均 23/23，未经独立裁判或医生评审。

## 5. 尚未解决的问题及失败过的方案

- 直接展示检索命中曾误引皮疹和流感资料。当前词语重合校验仍有局限，单题结果无法证明跨病种表现。
- 本机对比报告 `eval/results/healthbench/CN02-comparison.md` 被 Git 忽略，其他工作区可能没有。单题复测授权已用完。

## 6. 下一步具体操作

接手先跑 `git status -sb` 和 `git log -3 --oneline`，核对分支、提交及本地改动。当前无待执行的评测。收到新任务后，先更新第 1 节及本节，再按阶段维护其余内容。若继续健康问答开发，可先运行第 4 节命令复现 38 项基线。
