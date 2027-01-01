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

RASH_ID = "prep-nhc-nhc_common_symptoms_guide-005-b234d606"
DIARRHEA_ID = "prep-nhc-nhc_common_symptoms_guide-003-34763ea7"
DIARRHEA_NOTES_ID = "prep-nhc-nhc_common_symptoms_guide-004-edfca373"
FLU_FIRST_ID = "prep-flu2025-20250310095353434-001-0fbeb456"
FLU_PREVENTION_ID = "prep-flu2025-20250310095353434-030-214bfa41"
PEDIATRIC_FEVER_ID = "prep-who-pediatric_fever_guide-002-d7aa2e26"
ABDOMINAL_PAIN_ID = "prep-cma-cma_specialty_symptoms_guide-003-3b77cbc1"
CHEST_ID = "prep-cma-cma_specialty_symptoms_guide-001-a823ed9d"


def _entry_hit(entry_id):
    from backend.app.knowledge.schema import load_entries, load_sources

    entry = next(item for item in load_entries() if item.id == entry_id)
    source = load_sources()[entry.source_id]
    return {
        "id": entry.id,
        "title": entry.title,
        "content": entry.content,
        "matched_by": "keyword",
        "source": {
            "title": source.title,
            "url": source.url,
            "verified": source.verified,
            "review_status": source.review_status,
        },
    }


def _cited_ids(message, hits, answer):
    from backend.app.workflows.health_qa.grounding import (
        cited_guidelines,
        guideline_candidates,
    )

    candidates = guideline_candidates(hits, message, {})
    cited = cited_guidelines(candidates, list(candidates), answer)
    return [hit["id"] for hit in cited]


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


def test_cold_rash_answer_does_not_cite_flu_guidelines_for_shared_generic_words():
    message = "感冒后全身起皮疹很痒，怎么护理？"
    hits = [_entry_hit(FLU_FIRST_ID), _entry_hit(FLU_PREVENTION_ID), _entry_hit(RASH_ID)]
    answer = "感冒后出现皮疹，多为病毒引起，注意勤洗手、保持室内通风，避免抓挠，防止皮肤破损。"
    assert _cited_ids(message, hits, answer) == [RASH_ID]


def test_rash_answer_still_cites_rash_guideline():
    message = "感冒后全身起皮疹很痒，怎么护理？"
    hits = [_entry_hit(FLU_FIRST_ID), _entry_hit(FLU_PREVENTION_ID), _entry_hit(RASH_ID)]
    answer = "皮疹常见于皮肤过敏，日常应保持患处清洁干燥，避免热水烫洗和剧烈抓挠，防止皮肤破损。"
    assert _cited_ids(message, hits, answer) == [RASH_ID]


def test_diarrhea_answer_does_not_turn_hand_hygiene_into_flu_citation():
    message = "感冒后拉肚子呕吐怎么护理？"
    hits = [
        _entry_hit(DIARRHEA_ID),
        _entry_hit(FLU_PREVENTION_ID),
        _entry_hit("visit-conjunctivitis-prevention"),
    ]
    answer = "急性腹泻呕吐要注意预防脱水，少量多次喝米汤，避免油腻生冷，勤洗手、保持通风。"
    assert _cited_ids(message, hits, answer) == [DIARRHEA_ID]


def test_flu_answer_cites_flu_guideline_with_specific_content():
    message = "流行性感冒怎么预防？"
    hits = [_entry_hit(FLU_FIRST_ID), _entry_hit(FLU_PREVENTION_ID), _entry_hit(RASH_ID)]
    answer = "流感期间要注意休息，接种疫苗是重要预防手段，也要勤洗手、保持通风。"
    assert _cited_ids(message, hits, answer) == [FLU_PREVENTION_ID]


def test_pediatric_fever_answer_cites_fever_guideline():
    message = "孩子发热39度怎么护理？"
    hits = [_entry_hit(PEDIATRIC_FEVER_ID), _entry_hit(FLU_PREVENTION_ID)]
    answer = "孩子发热时可减少衣物，保持室内通风，少量多次饮用温开水，不建议酒精擦浴。"
    assert _cited_ids(message, hits, answer) == [PEDIATRIC_FEVER_ID]


def test_generic_phrases_alone_do_not_ground_a_citation():
    message = "感冒后怎么护理？"
    hits = [_entry_hit(FLU_FIRST_ID), _entry_hit(FLU_PREVENTION_ID)]
    answer = "多为病毒感染，注意洗手、保持通风，减少接触。"
    assert _cited_ids(message, hits, answer) == []


@pytest.mark.parametrize("message, entry_id", [
    ("得了流感，日常要注意什么？", FLU_PREVENTION_ID),
    ("拉肚子怎么护理？", DIARRHEA_ID),
    ("拉稀怎么护理？", DIARRHEA_NOTES_ID),
    ("孩子发烧39度怎么办？", PEDIATRIC_FEVER_ID),
    ("身上起疹子很痒怎么办？", RASH_ID),
    ("肚子疼得厉害怎么办？", ABDOMINAL_PAIN_ID),
    ("胸口疼怎么办？", CHEST_ID),
])
def test_colloquial_topic_aliases_anchor_guideline_candidates(message, entry_id):
    from backend.app.workflows.health_qa.grounding import guideline_candidates

    hit = _entry_hit(entry_id)
    assert list(guideline_candidates([hit], message, {}).values()) == [hit]


def test_only_the_aliased_topic_is_anchored():
    from backend.app.workflows.health_qa.grounding import guideline_candidates

    message = "发烧怎么办？"
    hits = [_entry_hit(RASH_ID), _entry_hit(PEDIATRIC_FEVER_ID)]
    candidates = guideline_candidates(hits, message, {})
    assert [hit["id"] for hit in candidates.values()] == [PEDIATRIC_FEVER_ID]


def test_colloquial_flu_query_cites_grounded_flu_guideline():
    message = "得了流感，日常要注意什么？"
    hits = [_entry_hit(FLU_FIRST_ID), _entry_hit(FLU_PREVENTION_ID), _entry_hit(RASH_ID)]
    answer = "流感期间要注意休息，接种疫苗是重要预防手段，也要勤洗手、保持通风。"
    assert _cited_ids(message, hits, answer) == [FLU_PREVENTION_ID]


def test_colloquial_diarrhea_query_cites_grounded_diarrhea_guideline():
    message = "拉肚子怎么护理？"
    hits = [_entry_hit(DIARRHEA_ID), _entry_hit(FLU_PREVENTION_ID)]
    answer = "急性腹泻呕吐要注意预防脱水，少量多次喝米汤，避免油腻生冷，勤洗手、保持通风。"
    assert _cited_ids(message, hits, answer) == [DIARRHEA_ID]


def test_cold_with_fever_and_rash_still_does_not_cite_flu_guidelines():
    message = "感冒后发烧起疹子，怎么护理？"
    hits = [_entry_hit(FLU_FIRST_ID), _entry_hit(FLU_PREVENTION_ID), _entry_hit(RASH_ID)]
    answer = "感冒后出现皮疹，多为病毒引起，注意勤洗手、保持室内通风，避免抓挠，防止皮肤破损。"
    assert _cited_ids(message, hits, answer) == [RASH_ID]
