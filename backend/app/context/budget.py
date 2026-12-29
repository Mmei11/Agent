"""Phase B：上下文预算。

先用字符预算，不引 tokenizer：目标是“防止某一段无限膨胀”，
不是精确复现模型 token。真实 token 由 trace 的 `gen_ai.usage.*` 统计。
"""

# 回答节点：最近对话
ANSWER_RECENT_ITEMS = 6
ANSWER_RECENT_CHARS = 1200
ANSWER_RECENT_ITEM_CHARS = 300

# 回答节点：会话记忆卡
ANSWER_MEMORY_ITEMS = 8
ANSWER_MEMORY_CHARS = 600

# 按需补充的历史原文
RECALL_ITEMS = 3
RECALL_ITEM_CHARS = 200

# 参考上下文（intake / decision）：只用来理解指代，不当作新事实
REFERENCE_MEMORY_ITEMS = 4
REFERENCE_MEMORY_CHARS = 300
REFERENCE_RECENT_ITEMS = 4
REFERENCE_RECENT_CHARS = 800

# 工具结果 / 外部证据进入模型上下文前的长度上限（原始结果留在 state）
TOOL_RESULT_CHARS = 400
# 深度搜索不压缩证据，保留完整片段供综合引用
EVIDENCE_SNIPPET_CHARS = 1600
# 深度搜索外部 MCP 循环需要读完整检索结果才能继续调用工具
DEEP_SEARCH_TOOL_RESULT_CHARS = 1600
# 每轮外部 MCP 补充证据最多回传多少条给主流程（与前端展示上限一致）
EXTERNAL_MCP_EVIDENCE_ITEMS = 12
# 深度搜索的补充型外部 MCP 只做锦上添花：单次调用限时，整轮补充设总预算，
# 避免 Wikipedia 等第三方限流重试把主流程拖慢数十秒。
DEEP_SEARCH_EXTERNAL_TOOL_TIMEOUT_S = 4.0
DEEP_SEARCH_EXTERNAL_LOOP_BUDGET_S = 6.0
