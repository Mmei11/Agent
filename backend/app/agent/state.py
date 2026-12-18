"""Day 5：定义问诊 Agent 的状态。案例均为虚构，不涉及真实诊疗。"""

import operator
from typing import Annotated

from langgraph.channels import UntrackedValue
from pydantic import BaseModel, Field

from backend.app.files.extractor import ExtractedDocument
from backend.app.workflows.attachments import AttachmentPlan

# trace 只保留最近这么多条，避免 checkpoint 随对话轮次无限膨胀。
# 评测集最多 4 轮、约 24 条，80 条留有充足余量。
MAX_TRACE_ENTRIES = 80


def _append_trace(left: list, right: list) -> list:
    """追加但截断：只保留最近的记录，旧记录由外部观测库负责保存。"""
    return (list(left) + list(right))[-MAX_TRACE_ENTRIES:]


# 安全审查者 block 时，需要把本轮已经写入的 agent 消息原地替换掉，
# 否则 checkpoint 里会留下“原结果 + 兜底”两句互相矛盾的话。
CONVERSATION_REPLACE_LAST = "__replace_last__"


def merge_conversation(left: list, right: list) -> list:
    """默认追加；带 __replace_last__ 标记的条目替换最后一条 agent 消息。"""
    items = list(left or [])
    for item in right or []:
        if isinstance(item, dict) and item.get(CONVERSATION_REPLACE_LAST):
            replacement = {
                key: value
                for key, value in item.items()
                if key != CONVERSATION_REPLACE_LAST
            }
            for index in range(len(items) - 1, -1, -1):
                if items[index].get("role") == "agent":
                    items[index] = replacement
                    break
            else:
                items.append(replacement)
        else:
            items.append(item)
    return items


class ConsultationState(BaseModel):
    """LangGraph 在节点之间传递的状态。

    用 Annotated[list, operator.add] 声明的字段，多个节点返回的值会追加，
    不会互相覆盖。其余字段由节点直接写入最新值。
    """

    # --- 会话标识 ---
    session_id: str = ""
    turn_id: int = 0

    # --- 四入口（Phase 1） ---
    # entry_mode: health_qa / deep_search / report / drug
    entry_mode: str = "health_qa"
    # attachments: 上传文件的元数据，不含二进制；由 API 校验后传入。
    attachments: list = []
    # 完整的附件提取结果只在本轮节点间传递，不进检查点。
    attachment_documents: Annotated[list[ExtractedDocument] | None, UntrackedValue] = None
    attachment_plan: Annotated[AttachmentPlan | None, UntrackedValue] = None
    task_status: str = ""
    task_result: dict = {}

    # --- 用户输入 ---
    latest_user_message: str = ""
    # --- 输入层结论（Phase 5）---
    # input_level: safe / vague / risk / jailbreak；intake 写入，risk_check 读取。
    input_level: str = ""
    input_labels: list = []
    # 对话按轮追加，供刷新页面时从 SQLite 检查点恢复。
    conversation: Annotated[list, merge_conversation] = []

    # --- 会话记忆（Phase B）---
    # 只存“没进结构化字段、但值得跨轮记住”的用户细节：
    # {"details": [{"text": "...", "turn": 2}], "open_questions": [...],
    #  "recent_topic": "...", "turns": 4}
    # 事实仍以 collected_facts 为准，结论仍以 final_result 为准，不在这里复制。
    session_memory: dict = {}

    # --- 信息收集 ---
    # collected_facts：{"症状": "头痛", "部位": "前额", ...}
    # 你来决定用 dict 还是 list，以及是否需要追加合并
    collected_facts: dict = {}

    # fact_evidence：{"主要症状": ["一阵一阵胀痛"], ...}
    # 每个值的原文出处，和 collected_facts 同步跨轮合并；关键词模式为空。
    fact_evidence: dict = {}

    # missing_fields：还没收集到的字段名，每轮重新计算（覆盖）
    missing_fields: list = []

    # skill：当前会话选中的技能名；decision 写入，followup/tool/output 读取。
    skill: str = ""
    # protocol：健康问答内部的临床协议名；与 skill 同值，单独保留给新协议层。
    protocol: str = ""
    # case：从 collected_facts 归一化出的结构化病例（P1 逐步接入）。
    case: dict = {}


    # asked_questions：已问过的问题，只增不减
    asked_questions: Annotated[list, operator.add] = []

    # suggested_replies：当前追问的可点选回答，每轮覆盖；收束时清空。
    suggested_replies: list = []

    # --- R2：answer-first / pending_question / 按需科室 ---
    pending_question: dict | None = None
    department_intent: bool = False
    question_policy: dict = {}
    disposition: str = ""
    respond_message: dict = {}

    # --- R4：事件日志与分支 ---
    branch_id: str = "main"

    # --- 追踪与控制 ---
    followup_count: int = 0
    # 连续含糊轮数：命中 vague 时 +1，正常轮重置为 0；供策略层决定何时收束。
    vague_turns: int = 0
    risk_flags: list = []  # 每轮风险筛查覆盖上轮结果
    # 跨轮累积的红色/紧急标记（R001/R002/U001）。只用于语义分诊的上下文，
    # 不直接决定本轮出口；本轮是否收束仍看 risk_flags。
    active_risk_flags: list = []
    # 风险审计历史：每轮一条，最多保留 20 条，避免 checkpoint 膨胀。
    risk_history: list = []
    # Phase E：语义风险识别的依据与结论，供 output 渲染和审计。
    semantic_risk_verdict: str = ""
    semantic_risk_confidence: float = 0.0
    semantic_risk_evidence: list = []
    # Clinical Protocol 命中的用户可读提示；比通用“紧急处理”更具体。
    protocol_risk_message: str = ""
    protocol_disposition: str = ""
    tool_results: dict = {}

    # --- Phase C：本轮工具调度 ---
    # decision 写入待执行工具与参数，tool 节点执行后清空。
    next_tool: str = ""
    next_tool_args: dict = {}
    # 本轮已调用工具次数；intake 每轮重置，用于单轮调用预算。
    tool_call_count: int = 0

    # next_action：决策节点选出的动作
    next_action: str = ""

    # turn_kind：consultation = 正常收集；followup = 已有结果后的继续提问。
    # intake 根据上一轮是否已有 final_result 判断，决定后续走回答节点。
    turn_kind: str = ""

    # --- 输出 ---
    # final_result：结构化结果字典，给测试和前端解析用
    final_result: dict = {}
    # rendered_text：从结构化结果渲染的文案，给用户直接看
    rendered_text: str = ""

    # trace_id：本轮请求在外部观测库里的 id，用于从会话跳转到完整轨迹。
    trace_id: str = ""

    # trace：每一步的摘要，只增不减但会被截断到 MAX_TRACE_ENTRIES。
    # 完整细节（模型输入、工具返回）由 observability 的 sink 保存，不再塞进 checkpoint。
    trace: Annotated[list, _append_trace] = []
