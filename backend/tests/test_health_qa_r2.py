"""R2 单元测试与黄金对话：answer-first、pending_question、department_route on_request。"""

from __future__ import annotations

from fastapi.testclient import TestClient

from backend.app.agent.decision import Decision, validate_decision
from backend.app.agent.graph import build_graph
from backend.app.agent.state import ConsultationState
from backend.app.api.routes import app as fastapi_app
from backend.app.storage.saver import get_saver
from backend.app.workflows.health_qa.policy import (
    detect_department_intent,
    resolve_pending_question,
)

client = TestClient(fastapi_app)


def test_detect_department_intent():
    assert detect_department_intent("我头痛三天了") is False
    assert detect_department_intent("孩子发烧38.5度") is False
    assert detect_department_intent("那我该挂什么科？") is True
    assert detect_department_intent("这种情况看什么医生合适") is True
    assert detect_department_intent("请问要不要去医院挂号") is True


def test_validate_decision_blocks_unsolicited_department_route():
    state = ConsultationState(
        latest_user_message="头痛两天",
        collected_facts={"主要症状": ["头痛"]},
        department_intent=False,
    )
    decision = Decision(
        action="CALL_TOOL",
        reason="model tried department",
        confidence=0.95,
        tool_name="department_route",
    )
    final = validate_decision(decision, state, max_followups=3)
    assert final.action == "FINALIZE"
    assert final.tool_name == ""


def test_pending_question_lifecycle_answer_topic_switch_and_expiry():
    pending = {
        "slot": "red_flags",
        "text": "有没有突发剧烈头痛？",
        "why": "决定是否需要急诊",
        "impact": "disposition",
        "options": ["有", "没有", "说不清"],
        "asked_turn": 1,
        "expires_turn": 3,
    }

    # 1. 回答“没有” → 绑定并清空
    nxt, bound, answered = resolve_pending_question(pending, "没有", {}, turn_id=2)
    assert nxt is None
    assert bound == {"red_flags": ["没有"]}
    assert answered is True

    # 2. 回答“说不清” → 同样算回答并清空
    nxt, bound, answered = resolve_pending_question(pending, "说不清", {}, turn_id=2)
    assert nxt is None
    assert bound == {"red_flags": ["说不清"]}
    assert answered is True

    # 3. 换话题（未到期）→ 保留一轮
    nxt, bound, answered = resolve_pending_question(pending, "顺便问下能喝咖啡吗", {}, turn_id=2)
    assert nxt == pending
    assert bound == {}
    assert answered is False

    # 4. 超过 expires_turn → 自动过期清空
    nxt, bound, answered = resolve_pending_question(pending, "还是没回答", {}, turn_id=4)
    assert nxt is None
    assert bound == {}
    assert answered is False


def test_golden_headache_answer_first_then_department_on_request(tmp_path):
    """黄金对话 1（头痛）：第 1 轮即给条件建议 + 1 个高价值问题 + 零科室；追问科室时才给科室。"""
    with get_saver(str(tmp_path / "r2_headache.sqlite")) as saver:
        app = build_graph(checkpointer=saver)
        config = {"configurable": {"thread_id": "r2-headache"}}

        # Turn 1: 仅描述症状
        r1 = app.invoke({"latest_user_message": "我头痛三天了"}, config=config)
        assert r1["final_result"]["status"] == "completed"
        assert "department_route" not in r1.get("tool_results", {})
        assert "建议就诊方向" not in r1["rendered_text"]
        assert "神经内科" not in r1["rendered_text"]
        assert r1["pending_question"] is not None
        assert r1["pending_question"]["impact"] == "disposition"
        assert r1["suggested_replies"] == r1["pending_question"]["options"]
        assert len(r1["respond_message"]["blocks"]) >= 3
        assert len([m for m in r1["conversation"] if m["role"] == "agent"]) == 1

        # Turn 2: 回答问题“没有” → 旧 red_flags 问题已清空并记录，不再无休止追问其他常规字段
        r2 = app.invoke({"latest_user_message": "没有"}, config=config)
        assert r2["final_result"]["status"] == "completed"
        assert "没有" in r2["collected_facts"].get("red_flags", [])
        assert r2["pending_question"] is None
        assert "神经内科" not in r2["rendered_text"]

        # Turn 3: 显式询问科室 → 激活 department_route
        r3 = app.invoke({"latest_user_message": "那我该挂什么科？"}, config=config)
        assert r3["department_intent"] is True
        assert "department_route" in r3["tool_results"]
        assert "神经内科" in r3["rendered_text"]


def test_golden_pediatric_fever_answer_first_and_risk_clears_pending(tmp_path):
    """黄金对话 2（儿科发热）：首轮给条件建议并问年龄；若补充为 2 个月婴儿则触发急诊红旗并清空 pending。"""
    with get_saver(str(tmp_path / "r2_pediatric.sqlite")) as saver:
        app = build_graph(checkpointer=saver)
        config = {"configurable": {"thread_id": "r2-pediatric"}}

        r1 = app.invoke({"latest_user_message": "孩子发烧一天了"}, config=config)
        assert r1["final_result"]["status"] == "completed"
        assert "儿科" not in r1["rendered_text"]
        assert r1["pending_question"] is not None
        assert r1["pending_question"]["slot"] == "年龄"

        # 补充 2 个月 → 命中婴儿发热红旗 R101，清空 pending_question
        r2 = app.invoke({"latest_user_message": "两个月大"}, config=config)
        assert r2["final_result"]["status"] == "risk_route"
        assert r2["final_result"]["rule"] == "R101"
        assert r2["pending_question"] is None
        assert r2["suggested_replies"] == []


def test_golden_abdominal_pain_and_general_chat(tmp_path):
    """黄金对话 3/4（腹痛 + 普通寒暄）：腹痛首轮给建议与红旗问题；寒暄直接走 GENERAL_ANSWER。"""
    with get_saver(str(tmp_path / "r2_misc.sqlite")) as saver:
        app = build_graph(checkpointer=saver)

        r_abd = app.invoke(
            {"latest_user_message": "肚子疼两天了"},
            config={"configurable": {"thread_id": "r2-abd"}},
        )
        assert r_abd["final_result"]["status"] == "completed"
        assert "消化内科" not in r_abd["rendered_text"]
        assert r_abd["pending_question"]["slot"] == "red_flags"

        r_chat = app.invoke(
            {"latest_user_message": "你好"},
            config={"configurable": {"thread_id": "r2-chat"}},
        )
        assert r_chat["next_action"] == "GENERAL"
        assert r_chat.get("pending_question") is None


def test_api_returns_r2_respond_fields(tmp_path, monkeypatch):
    from backend.app.api import routes as routes_module

    monkeypatch.setenv("CONSULTATION_DB_PATH", str(tmp_path / "r2_api.sqlite"))
    monkeypatch.setattr(routes_module, "_saver", None)
    resp1 = client.post("/sessions", json={"initial_message": "我头痛三天了"})
    assert resp1.status_code == 200
    d1 = resp1.json()
    assert d1["final_result"]["status"] == "completed"
    assert d1["pending_question"]["slot"] == "red_flags"
    assert d1["respond_message"]["blocks"]
    assert d1["suggested_replies"] == ["有", "没有", "说不清"]
    assert "神经内科" not in d1["rendered_text"]

    sid = d1["session_id"]
    resp2 = client.post(f"/sessions/{sid}/messages", json={"message": "该挂什么科"})
    assert resp2.status_code == 200
    d2 = resp2.json()
    assert "神经内科" in d2["rendered_text"]


def test_llm_responder_controls_optional_risk_question(monkeypatch):
    from backend.app.clinical.case import ClinicalCase
    from backend.app.llm.client import LLMResult
    from backend.app.skills.registry import load_skill
    from backend.app.workflows.health_qa import responder_llm
    from backend.app.workflows.health_qa.responder import build_answer_first_plan

    monkeypatch.setenv("USE_MODEL", "1")
    manifest = load_skill("headache").manifest
    case = ClinicalCase(chief_complaint="头痛", duration_days=3)

    # 当模型判定无须继续追问潜在风险时，question 必须为空
    monkeypatch.setattr(
        responder_llm,
        "generate_answer_plan_with_meta",
        lambda ctx: (
            responder_llm.HealthQAAnswerPlan(
                evidence_ids=["G1"],
                assessment="针对你提到的恶心，需要结合头痛持续 3 天一起观察。",
                possible_causes=["常见诱因包括紧张性头痛或偏头痛发作伴随自主神经反应（仅供参考，不替代医生诊断）。"],
                advice=[
                    responder_llm.AdviceItem(condition="如果出现喷射性呕吐或意识改变", content="请立即前往急诊。"),
                    responder_llm.AdviceItem(condition="如果目前平稳", content="建议清淡补液、避光休息。"),
                ],
                warning="若呕吐加重或出现视物模糊，请立即就医。",
                need_question=False,
                question=None,
                follow_up_prompts=["头痛伴恶心怎么缓解？", "我现在这种情况需要去医院吗？"],
                disposition="routine",
            ),
            LLMResult(
                content="{}",
                model="qwen-plus",
                input_tokens=100,
                output_tokens=80,
                latency_ms=300,
                cost_estimate=0.001,
            ),
        ),
    )

    plan = build_answer_first_plan(
        skill_name="headache",
        manifest=manifest,
        case=case,
        collected_facts={"主要症状": ["头痛"], "伴随表现": ["恶心"]},
        missing_fields=["部位"],
        tool_results={
            "guideline_retrieve": {
                "hits": [
                    {
                        "title": "头痛就诊准备",
                        "content": "记录头痛持续时间和是否伴有恶心。",
                        "source": {"title": "项目归纳的分诊原则", "verified": True, "review_status": "source_mapped"},
                    }
                ]
            }
        },
        department_intent=False,
        user_message="有恶心",
        turn_id=2,
    )
    assert plan.question is None
    assert len(plan.meta["possible_causes"]) == 1
    assert "恶心" in plan.assessment
    assert plan.meta["follow_up_prompts"] == [
        "按我描述的情况，头痛伴恶心怎么缓解？",
        "我现在这种情况需要去医院吗？",
    ]
    assert len(plan.meta["citations"]) == 1
    assert plan.meta["citations"][0]["title"] == "头痛就诊准备"


def test_offline_follow_ups_reference_the_case_when_asking_for_a_child():
    from backend.app.clinical.case import ClinicalCase
    from backend.app.skills.registry import load_skill
    from backend.app.workflows.health_qa.responder import build_answer_first_plan

    plan = build_answer_first_plan(
        skill_name="pediatric_fever",
        manifest=load_skill("pediatric_fever").manifest,
        case=ClinicalCase(chief_complaint="发热", age_months=24),
        collected_facts={},
        missing_fields=[],
        tool_results={},
        department_intent=False,
        user_message="我家孩子两岁，发烧了",
        use_model=False,
    )

    assert plan.meta["follow_up_prompts"] == [
        "按我描述的情况，物理降温怎么做更安全？",
        "按我描述的情况，什么情况需要马上去急诊？",
    ]


def test_r2_skips_intake_and_decision_llm_and_supports_fast_model(monkeypatch):
    from backend.app.agent.decision import choose_auto
    from backend.app.agent.intake import extract_facts_auto
    from backend.app.llm.client import fast_model

    monkeypatch.setenv("USE_MODEL", "1")

    meta: dict = {}
    facts, _ = extract_facts_auto("我头痛三天了，无病史", meta)
    assert meta["extractor"] == "rule_r2"
    assert "头痛" in facts.get("主要症状", [])

    dec = choose_auto(ConsultationState(latest_user_message="我头痛三天了"), max_followups=3)
    assert dec.usage["mode"] == "deterministic_r2"

    monkeypatch.delenv("DASHSCOPE_FAST_MODEL", raising=False)
    monkeypatch.delenv("FAST_MODEL", raising=False)
    assert fast_model() is None
    monkeypatch.setenv("FAST_MODEL", "qwen-turbo")
    assert fast_model() == "qwen-turbo"


def test_ten_clinical_protocols_loaded_and_routed():
    from backend.app.skills.registry import list_skill_summaries, load_skill
    from backend.app.skills.router import route_rule
    from backend.app.workflows.health_qa.policy import select_answer_first_question
    from backend.app.clinical.case import ClinicalCase

    names = {summary.name for summary in list_skill_summaries()}
    expected = {
        "default",
        "pediatric_fever",
        "headache",
        "abdominal_pain",
        "respiratory_cough",
        "chest_discomfort",
        "dizziness_vertigo",
        "gi_diarrhea",
        "skin_rash",
        "urinary_symptoms",
    }
    assert expected.issubset(names)

    cases = [
        ("咳嗽两天还有痰", "respiratory_cough"),
        ("最近总觉得胸闷心慌", "chest_discomfort"),
        ("早上起来天旋地转头晕", "dizziness_vertigo"),
        ("昨晚吃坏肚子一直拉肚子", "gi_diarrhea"),
        ("手臂起了一片红疹很痒", "skin_rash"),
        ("这两天尿频尿痛", "urinary_symptoms"),
    ]
    for msg, skill_name in cases:
        assert route_rule(msg) == skill_name
        skill = load_skill(skill_name)
        assert skill.manifest.care_guidance is not None
        q = select_answer_first_question(
            skill_name=skill_name,
            manifest=skill.manifest,
            case=ClinicalCase(chief_complaint=msg),
            collected_facts={},
            asked_questions=[],
            pending_question=None,
            turn_id=1,
        )
        assert q is not None
        assert q["slot"] == "red_flags"


def test_protocol_duration_elderly_and_guidance_fields():
    from backend.app.clinical import triage as clinical_triage
    from backend.app.clinical.case import ClinicalCase
    from backend.app.skills.registry import load_skill

    # 1. 咳嗽持续 15 天 → 触发 U132 升级提示
    cough = load_skill("respiratory_cough").manifest
    assert cough.care_guidance is not None
    assert cough.care_guidance.avoid
    assert cough.care_guidance.visit_prep
    flags = clinical_triage.evaluate(
        ClinicalCase(chief_complaint="咳嗽", duration_days=15),
        cough,
        "咳嗽半个月了",
    )
    assert any(f.flag == "U132" for f in flags)

    # 2. 70 岁老人发热咳嗽 → 触发 U131
    elder_flags = clinical_triage.evaluate(
        ClinicalCase(chief_complaint="咳嗽发热", age_months=70 * 12, temperature_c=38.5),
        cough,
        "70岁老人发烧咳嗽",
    )
    assert any(f.flag == "U131" for f in elder_flags)

    # 3. 2 岁幼儿腹泻 → 触发 U160
    gi = load_skill("gi_diarrhea").manifest
    toddler_flags = clinical_triage.evaluate(
        ClinicalCase(chief_complaint="腹泻", age_months=24),
        gi,
        "两岁宝宝拉肚子",
    )
    assert any(f.flag == "U160" for f in toddler_flags)


def test_llm_ctx_includes_history_summary(monkeypatch):
    from backend.app.clinical.case import ClinicalCase
    from backend.app.llm.client import LLMResult
    from backend.app.skills.registry import load_skill
    from backend.app.workflows.health_qa import responder_llm
    from backend.app.workflows.health_qa.responder import build_answer_first_plan

    monkeypatch.setenv("USE_MODEL", "1")
    captured: dict = {}

    def fake_generate(ctx):
        captured.update(ctx)
        return (
            responder_llm.HealthQAAnswerPlan(
                assessment="针对你描述的情况先做观察。",
                possible_causes=["常见诱因包括作息波动（仅供参考，不能替代医生诊断）。"],
                advice=[
                    responder_llm.AdviceItem(condition="如果症状加重", content="请立即前往急诊。"),
                    responder_llm.AdviceItem(condition="如果目前平稳", content="注意休息并观察变化。"),
                ],
                warning="",
                need_question=False,
                question=None,
                follow_up_prompts=["接下来怎么护理？", "什么时候需要就医？"],
                disposition="routine",
            ),
            LLMResult(
                content="{}",
                model="qwen-plus",
                input_tokens=100,
                output_tokens=80,
                latency_ms=300,
                cost_estimate=0.001,
            ),
        )

    monkeypatch.setattr(responder_llm, "generate_answer_plan_with_meta", fake_generate)

    def call(**overrides):
        captured.clear()
        kwargs = dict(
            skill_name="headache",
            manifest=load_skill("headache").manifest,
            case=ClinicalCase(chief_complaint="头痛"),
            collected_facts={"主要症状": ["头痛"]},
            missing_fields=[],
            tool_results={},
            department_intent=False,
            user_message="头还是有点痛",
            turn_id=2,
        )
        kwargs.update(overrides)
        return build_answer_first_plan(**kwargs)

    pending = {"slot": "red_flags", "text": "有没有发热？", "options": ["有", "没有"]}
    call(session_memory={"summary": "更早对话摘要：头痛三天，无发热"}, pending_question=pending)
    assert captured["session_memory"]["summary"] == "更早对话摘要：头痛三天，无发热"
    assert captured["collected_facts"] == {"主要症状": ["头痛"]}
    assert captured["skill"] == "headache"
    assert captured["existing_pending_question"] == pending
    assert list(captured) == [
        "skill",
        "protocol_guidance",
        "collected_facts",
        "asked_questions",
        "case_summary",
        "session_memory",
        "recent_conversation",
        "department_intent",
        "existing_pending_question",
        "latest_user_message",
    ]

    call()
    assert captured["session_memory"]["summary"] == ""

    call(session_memory={"summary": "摘" * 400})
    assert len(captured["session_memory"]["summary"]) == 300


def test_output_passes_session_memory_summary_to_plan(monkeypatch):
    from backend.app.agent import graph as graph_module
    from backend.app.agent.state import ConsultationState
    from backend.app.core.contracts import Plan

    monkeypatch.delenv("USE_MODEL", raising=False)
    captured: dict = {}

    def fake_plan(**kwargs):
        captured.update(kwargs)
        return Plan(
            action="respond",
            meta={
                "final_result": {"status": "completed", "limitations": ""},
                "follow_up_prompts": [],
            },
        )

    monkeypatch.setattr(graph_module, "build_answer_first_plan", fake_plan)
    state = ConsultationState(
        latest_user_message="头还是有点痛",
        collected_facts={"主要症状": ["头痛"]},
        missing_fields=[],
        session_memory={"summary": "更早对话摘要：头痛三天"},
    )
    graph_module.output(state)

    assert captured["session_memory"]["summary"] == "更早对话摘要：头痛三天"


def test_emergency_context_preserves_final_result_with_summary():
    from backend.app.agent.state import ConsultationState
    from backend.app.context.assembler import assemble_answer_context

    final_result = {
        "status": "risk_route",
        "risk_message": "请立即就医",
        "next_step": "急诊",
        "rule": "R001",
        "disposition": "emergency",
        "limitations": "本系统不提供确诊、处方或用药建议，请咨询专业人员。",
    }
    state = ConsultationState(
        latest_user_message="等救护车时该怎么做？",
        collected_facts={"主要症状": ["胸痛"]},
        final_result=final_result,
        session_memory={"summary": "更早摘要"},
        conversation=[
            {"role": "user", "text": "胸口突然很痛"},
            {"role": "agent", "text": "请立即联系急救"},
        ],
    )

    ctx = assemble_answer_context(state)

    assert ctx["final_result"] == final_result
    assert ctx["collected_facts"] == {"主要症状": ["胸痛"]}
    assert ctx["session_memory"]["summary"] == "更早摘要"
