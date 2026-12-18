"""三个非深度搜索入口的自然回复风格与结构兼容测试。"""

from __future__ import annotations

from backend.app.agent.entry import task_output
from backend.app.agent.state import ConsultationState
from backend.app.core.contracts import Plan, TurnContext
from backend.app.llm.client import LLMResult
from backend.app.workflows.drug import recognizer as drug_recognizer
from backend.app.workflows.health_qa import responder_llm
from backend.app.workflows.health_qa.responder import render_health_qa_response
from backend.app.workflows.report import analyzer as report_analyzer


def test_health_qa_stream_parser_keeps_natural_reply_as_single_body():
    raw = (
        "突然头痛确实挺难受的，先别太紧张，我们先把需要留意的信号理一理。\n\n"
        "从你的描述看，更像是常见的紧张性头痛或作息波动引起的不适，但还不能完全排除其他原因。\n\n"
        "先找个安静的地方休息、少量多次喝水并记录疼痛变化；如果出现突发剧烈头痛、反复呕吐或意识不清，请立即就医。\n\n"
        '<!-- META:{"need_question":false,"question":null,"follow_up_prompts":["我头痛三天了，怎么缓解？","我这种情况需要去医院吗？"],"disposition":"self_care"} -->'
    )
    plan = responder_llm.parse_streamed_answer(raw)
    assert "突然头痛确实挺难受的" in plan.assessment
    assert "### 初步判定" not in plan.assessment
    assert plan.possible_causes == []
    assert plan.advice == []
    assert plan.disposition == "self_care"
    assert len(plan.follow_up_prompts) == 2


def test_health_qa_natural_plan_renders_one_coherent_text_block():
    body = (
        "突然头痛确实挺难受的，先别太紧张，我陪你一起看。\n\n"
        "从你的描述看，暂时更像是劳累或作息波动引起的不适；先安静休息、规律喝水并观察变化。"
    )
    plan = Plan(
        action="respond",
        assessment=body,
        meta={
            "possible_causes": [],
            "department_text": "如果持续不缓解，可以先去全科门诊评估。",
            "final_result": {"status": "completed", "source_note": ""},
        },
    )
    message = render_health_qa_response(
        TurnContext(session_id="s-style", turn_id=1, mode="health_qa"), plan
    )
    assert len(message.blocks) == 1
    assert message.blocks[0].type == "text"
    assert message.blocks[0].title == ""
    assert "### 初步判定" not in message.text
    assert "可能原因：" not in message.text
    assert "建议方案：" not in message.text
    assert body in message.text
    assert "全科门诊" in message.blocks[0].content


def test_health_qa_natural_plan_allows_empty_structured_arrays():
    plan = responder_llm.HealthQAAnswerPlan(
        assessment="先别担心，先观察一下变化，出现明显加重再及时就医。",
        possible_causes=[],
        advice=[],
        follow_up_prompts=["我接下来怎么观察？"],
        disposition="routine",
    )
    assert plan.possible_causes == [] and plan.advice == []


def test_report_natural_model_reply_keeps_critical_alert_and_detail_blocks(monkeypatch):
    monkeypatch.setenv("USE_MODEL", "1")
    captured: list[list[dict]] = []
    natural = (
        "看到血钾这一项标了异常，心里有点打鼓很正常。这个结果已经达到危急范围，"
        "请先别耽搁，立即前往医院急诊科或联系开单医生复核处理。"
    )

    def fake_chat_stream(messages, **kwargs):
        captured.append(messages)
        return LLMResult(
            content=natural,
            model="test",
            input_tokens=10,
            output_tokens=20,
            latency_ms=10,
            cost_estimate=None,
        )

    monkeypatch.setattr(report_analyzer, "chat_stream", fake_chat_stream)
    item = {
        "matched_name": "血钾（K）",
        "value_display": "6.8 mmol/L",
        "reference_range": "3.5-5.3 mmol/L",
        "status": "critical_high",
        "is_critical": True,
        "meaning": "高钾可能影响心律",
        "source": "测试参考库",
    }
    result = report_analyzer.build_report_explanation(
        "",
        [],
        {"evaluated": [item], "critical_items": [item], "abnormal_items": []},
    )

    assert result["text"] == natural
    assert "不要机械拆成三段模板" in captured[0][0]["content"]
    assert any(b["type"] == "warning" and "危急值" in b["title"] for b in result["blocks"])
    assert any(
        b["type"] == "assessment" and b["content"] == natural
        for b in result["blocks"]
    )
    assert any(
        b["type"] == "list" and b["title"] == "指标核对明细" and b["items"]
        for b in result["blocks"]
    )


def test_drug_natural_model_reply_keeps_label_detail_block(monkeypatch):
    monkeypatch.setenv("USE_MODEL", "1")
    captured: list[list[dict]] = []
    natural = (
        "您先核对药名再使用，这个习惯很好。确认是布洛芬缓释胶囊后，"
        "我帮您把说明书里最需要留意的安全点挑出来说：它属于非处方药，主要用于缓解轻中度疼痛；"
        "如果您正在用其他含相同成分的药，请先咨询医生或药师，避免重复叠加。"
    )

    def fake_chat_stream(messages, **kwargs):
        captured.append(messages)
        return LLMResult(
            content=natural,
            model="test",
            input_tokens=10,
            output_tokens=20,
            latency_ms=10,
            cost_estimate=None,
        )

    monkeypatch.setattr(drug_recognizer, "chat_stream", fake_chat_stream)
    candidate = {
        "generic_name": "布洛芬缓释胶囊",
        "brand_names": ["芬必得"],
        "otc_category": "甲类非处方药",
        "indications": "用于缓解轻至中度疼痛。",
        "warnings": "避免与其他含相同成分的药物同用。",
        "contraindications": "对本品过敏者禁用。",
        "adverse_reactions": "可见恶心、胃部不适。",
    }
    result = drug_recognizer.build_confirmed_label_result(candidate)

    assert result["text"] == natural
    assert "不要机械拆成三段模板" in captured[0][0]["content"]
    assert any(
        b["type"] == "list" and b["title"] == "说明书核对明细" and len(b["items"]) == 5
        for b in result["blocks"]
    )
    assert any(b["type"] == "warning" for b in result["blocks"])


def test_task_output_persists_blocks_and_question_for_frontend_cards():
    question = {
        "slot": "drug_confirm",
        "text": "请问您要核对的是「布洛芬缓释胶囊」吗？",
        "impact": "disposition",
        "options": ["确认，是这款药", "不是这款，我手动输入药名"],
    }
    state = ConsultationState(
        session_id="s-card",
        turn_id=1,
        entry_mode="drug",
        task_status="need_more_info",
        pending_question=question,
        suggested_replies=list(question["options"]),
        task_result={
            "task": "drug",
            "status": "need_more_info",
            "title": "药盒识别",
            "summary": "想先跟您确认一下药品名称。",
            "blocks": [
                {"type": "assessment", "title": "候选药品识别", "content": "想先跟您确认一下药品名称。"}
            ],
            "citations": [],
            "disposition": {"level": "", "department": ""},
            "limitations": "",
            "attachments": [],
        },
    )
    out = task_output(state)
    entry = out["conversation"][0]
    assert entry["mode"] == "drug"
    assert entry["blocks"][0]["type"] == "assessment"
    assert entry["question"]["slot"] == "drug_confirm"
    assert entry["suggested_replies"] == question["options"]
