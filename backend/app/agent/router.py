"""单路由：判断医疗/普通，普通问题在同一次调用里直接回答。

确定性路径（药品、会话信息、日期、风险规则）在 router 之前处理；
这里只负责剩余追问，避免关键词表漏掉正常问法。
"""

import json

from backend.app.agent.general import DISPLAY_TZ, WEEKDAY_CN
from backend.app.agent.state import ConsultationState
from backend.app.context.assembler import assemble_health_history
from backend.app.llm.client import LLMResult, chat_structured
from backend.app.llm.schemas import RoutedReply
from backend.app.observability import span
from backend.app.prompts import load_prompt

PROMPT_NAME = "router.reply"
PROMPT_VERSION = "v4"

SYSTEM_PROMPT = load_prompt(PROMPT_NAME, PROMPT_VERSION)


def build_router_prompt() -> str:
    from datetime import datetime

    now = datetime.now(DISPLAY_TZ)
    return (
        SYSTEM_PROMPT
        + f"\n\n当前日期时间：{now:%Y-%m-%d %H:%M}，{WEEKDAY_CN[now.weekday()]}（北京时间）。"
        "用户询问当前日期或当前时间时，以这个为准，不要使用训练数据里的日期。"
    )


def route_reply(state: ConsultationState) -> tuple[RoutedReply, LLMResult]:
    """健康问答的普通回复也能读到个人细节，工具请求仍只用本轮输入。"""
    history = assemble_health_history(
        state.latest_user_message, state.conversation, state.session_memory,
    )
    return route(state.latest_user_message, history=history)


def route(message: str, *, history: dict | None = None) -> tuple[RoutedReply, LLMResult]:
    context = {**(history or {}), "latest_user_message": message}
    with span("router.reply", kind="internal") as record:
        reply, usage = chat_structured(
            [
                {"role": "system", "content": build_router_prompt()},
                {"role": "user", "content": json.dumps(context, ensure_ascii=False)},
            ],
            RoutedReply,
            max_tokens=300,
            prompt_name=PROMPT_NAME,
            prompt_version=PROMPT_VERSION,
        )
        record.attributes["router.intent"] = reply.intent
        record.attributes["router.answer_chars"] = len(reply.answer)
    return reply, usage
