"""用虚构场景检查健康问答的资料引用、推荐追问与流式协议。"""

import pytest

from backend.app.agent.decision import default_tool_query
from backend.app.agent.state import ConsultationState
from backend.app.clinical.case import ClinicalCase
from backend.app.llm.client import LLMResult
from backend.app.skills.registry import load_skill
from backend.app.tools import knowledge_tools
from backend.app.workflows.health_qa import responder_llm
from backend.app.workflows.health_qa.grounding import safe_follow_ups
from backend.app.workflows.health_qa.responder import build_answer_first_plan

MESSAGE = "室友眼睛红，怀疑是结膜炎，我怎么预防被传染？"


def _guides():
    return knowledge_tools.guideline_retrieve(
        knowledge_tools.GuidelineRetrieveParams(query=MESSAGE)
    )["hits"]


def _plan(monkeypatch, hits, ids, *, use_model=True):
    seen = {}

    def respond(ctx):
        seen.update(ctx)
        plan = responder_llm.HealthQAAnswerPlan(
            assessment="可能有多种原因。接触物品后要洗手，不共用毛巾。",
            evidence_ids=ids,
            follow_up_prompts=["我眼睛有点痒，是被传染了吗？", "我应该怎么洗手？"],
        )
        return plan, LLMResult(
            content="{}", model="fake", input_tokens=1, output_tokens=1,
            latency_ms=1, cost_estimate=0,
        )

    monkeypatch.setattr(responder_llm, "generate_answer_plan_with_meta", respond)
    plan = build_answer_first_plan(
        skill_name="default", manifest=load_skill("default").manifest,
        case=ClinicalCase(), collected_facts={}, missing_fields=[],
        department_intent=False, user_message=MESSAGE, use_model=use_model,
        tool_results={"guideline_retrieve": {"hits": hits}},
    )
    assert not plan.meta["llm_usage"].get("fallback")
    return seen, plan.meta


def test_guideline_query_keeps_current_topic():
    state = ConsultationState(latest_user_message=MESSAGE, collected_facts={"主要症状": ["发痒"]})
    assert default_tool_query(state, "guideline_retrieve") == MESSAGE
    assert default_tool_query(state, "department_route") == "发痒"


def test_old_false_positives_never_enter_prompt_or_ui(monkeypatch):
    hits = [
        {"title": title, "source": {"title": title}, "content": "预防传染，勤洗手。"}
        for title in ["皮疹与隔离", "流感传播与预防", "流感诊疗方案"]
    ]
    seen, meta = _plan(monkeypatch, hits, ["G1"])
    assert "guideline_evidence" not in seen
    assert not meta["citations"]
    assert not meta["final_result"]["source_note"]


def test_only_referenced_support_is_shown(monkeypatch):
    seen, meta = _plan(monkeypatch, _guides(), ["G1", "G2", "G999"])
    assert [item["id"] for item in seen["guideline_evidence"]] == ["G1", "G2"]
    assert "毛巾" in seen["guideline_evidence"][1]["content"]
    assert [item["url"] for item in meta["citations"]] == [
        "https://www.cdc.gov/conjunctivitis/prevention/index.html"
    ]
    assert "接触预防" in meta["final_result"]["source_note"]
    assert "我应该怎么洗手？" in meta["follow_up_prompts"]
    assert all("痒" not in q for q in meta["follow_up_prompts"])


@pytest.mark.parametrize("ids, use_model", [([], True), (["G9"], True), (["G2"], False)])
def test_no_automatic_credit_for_unused_retrieval(monkeypatch, ids, use_model):
    _, meta = _plan(monkeypatch, _guides(), ids, use_model=use_model)
    assert meta["citations"] == []
    assert not meta["final_result"]["source_note"]


def test_stream_evidence_uses_only_valid_metadata():
    parse = responder_llm.parse_streamed_answer
    assert parse('正文<!-- META:{"evidence_ids":["G1",null]} -->').evidence_ids == ["G1"]
    assert parse('正文<!-- META:{"evidence_ids":"G1"} -->').evidence_ids == []
    assert parse("正文").evidence_ids == []


@pytest.mark.parametrize("prompt", [
    "我现在眼睛痒，怎么办？", "如果我也开始眼痒，需要就医吗？",
    "按我描述的情况，我眼痒严重吗？", "眼痒要紧吗？",
])
def test_click_does_not_create_personal_symptoms(prompt):
    prompts = safe_follow_ups([prompt, prompt], MESSAGE)
    assert len(set(prompts)) == 2
    assert all(p.startswith("我") and "痒" not in p for p in prompts)


def test_prevention_click_cannot_inject_structured_facts():
    from backend.app.agent.intake import extract_facts

    prompts = safe_follow_ups(
        ["我该怎么缓解眼痒？", "我需要观察发热和咳嗽吗？"], "同学感冒了，怎么预防？"
    )
    assert len(prompts) == 2
    assert all(not extract_facts(prompt) and "眼痒" not in prompt for prompt in prompts)


def test_preserve_confirmed_first_person_without_reassigning_a_relatives_symptoms():
    prompt = "我头痛三天了，怎么缓解？"
    assert prompt in safe_follow_ups([prompt], "我头痛三天了")
    assert prompt not in safe_follow_ups([prompt], "我妈妈头痛三天了")
