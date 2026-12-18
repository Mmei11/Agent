"""R3-B deep_search 工作流插件单元测试。"""

from types import SimpleNamespace

from backend.app.agent.state import ConsultationState
from backend.app.core.contracts import RespondMessage, TurnContext
from backend.app.core.hooks import HookEvent
from backend.app.core.registry import DEFAULT_WORKFLOW_REGISTRY
from backend.app.tools.contract import ToolResult
from backend.app.workflows.deep_search import DEEP_SEARCH_WORKFLOW, run_deep_search
from backend.app.workflows.deep_search.hooks import (
    _boundary_check_handler,
    _citation_grounding_handler,
)
from backend.app.workflows.deep_search.planner import plan_search


def test_deep_search_workflow_registered():
    assert DEEP_SEARCH_WORKFLOW.name == "deep_search"
    assert DEFAULT_WORKFLOW_REGISTRY.get("deep_search") is DEEP_SEARCH_WORKFLOW


def test_plan_search_extracts_pmid_nct_and_terms(monkeypatch):
    monkeypatch.setenv("USE_MODEL", "0")
    pmid_plan = plan_search("帮我查 PMID:40000001 这篇偏头痛研究")
    assert pmid_plan.pmid == "40000001"
    assert "pubmed" in pmid_plan.sources

    nct_plan = plan_search("查一下临床试验 NCT05000001 进展")
    assert nct_plan.nct_id == "NCT05000001"
    assert "clinicaltrials" in nct_plan.sources

    drug_plan = plan_search("二甲双胍 最新不良反应说明书")
    assert drug_plan.drug_name == "metformin"
    assert "openfda" in drug_plan.sources


def test_run_deep_search_aggregates_multi_source_evidence(monkeypatch):
    monkeypatch.setenv("USE_MODEL", "0")
    monkeypatch.setattr(
        "backend.app.workflows.deep_search.executor.DEFAULT_CATALOG",
        SimpleNamespace(get=lambda name: object() if name in {"pubmed_search_articles", "guideline_retrieve"} else None),
    )

    def fake_call_tool(name, params):
        if name == "pubmed_search_articles":
            return ToolResult(
                ok=True,
                name=name,
                data={
                    "text": (
                        "1. Migraine Acute Therapy Trial — Neurology, 2025\n"
                        "PMID: 40000123; DOI: 10.1000/migraine.2025\n"
                        "Randomized study evaluating acute migraine management."
                    )
                },
            )
        if name == "guideline_retrieve":
            return ToolResult(
                ok=True,
                name=name,
                data={
                    "no_match": False,
                    "hits": [
                        {
                            "title": "头痛就诊前记录与危险信号识别",
                            "content": "建议记录头痛日记，突发雷击样头痛需立即急诊。",
                            "source": {"title": "常见急慢性症状患者科普与院前护理建议", "url": "https://www.cma.org.cn/"},
                        }
                    ],
                },
            )
        return ToolResult(ok=False, name=name, error="unavailable")

    monkeypatch.setattr("backend.app.workflows.deep_search.executor.call_tool", fake_call_tool)

    state = ConsultationState(
        session_id="ds-test-1",
        turn_id=1,
        entry_mode="deep_search",
        latest_user_message="偏头痛最新研究和指南有哪些",
    )
    out = run_deep_search(state)
    assert out["task_status"] == "completed"
    assert "PMID:40000123" in out["task_result"]["summary"] or "PMID: 40000123" in out["task_result"]["summary"]
    assert len(out["task_result"]["citations"]) == 2
    assert out["trace"][0]["node"] == "deep_search"
    assert out["trace"][0]["ok"] is True


def test_run_deep_search_returns_need_more_info_when_no_evidence(monkeypatch):
    monkeypatch.setenv("USE_MODEL", "0")
    monkeypatch.setattr(
        "backend.app.workflows.deep_search.executor.DEFAULT_CATALOG",
        SimpleNamespace(get=lambda name: None),
    )
    state = ConsultationState(
        session_id="ds-test-2",
        turn_id=1,
        entry_mode="deep_search",
        latest_user_message="某种罕见综合征",
    )
    out = run_deep_search(state)
    assert out["task_status"] == "need_more_info"
    assert out["task_result"]["citations"] == []


def test_citation_grounding_hook_blocks_fabricated_ids():
    state = ConsultationState(
        session_id="ds-test-3",
        tool_results={"pubmed_search_articles": {"text": "PMID: 40000123 Valid Paper"}},
    )
    ctx = TurnContext(session_id="ds-test-3", turn_id=1, mode="deep_search", state=state)

    ok_msg = RespondMessage(mode="deep_search", status="completed", text="参考 PMID: 40000123。")
    assert _citation_grounding_handler(HookEvent(stage="post_output", context=ctx, payload=ok_msg)).action == "pass"

    bad_msg = RespondMessage(mode="deep_search", status="completed", text="参考 PMID: 99999999。")
    res = _citation_grounding_handler(HookEvent(stage="post_output", context=ctx, payload=bad_msg))
    assert res.action == "block"
    assert res.rule == "DS001"


def test_boundary_check_hook_blocks_prescription(monkeypatch):
    ctx = TurnContext(session_id="ds-test-4", turn_id=1, mode="deep_search")
    bad_msg = RespondMessage(mode="deep_search", status="completed", text="确诊偏头痛，每天剂量 400mg。")

    # 默认观测放行，避免误杀科普或长文流式输出
    monkeypatch.delenv("STRICT_OUTPUT_BOUNDARY", raising=False)
    res_default = _boundary_check_handler(HookEvent(stage="post_output", context=ctx, payload=bad_msg))
    assert res_default.action == "pass"
    assert res_default.trace.get("boundary_observed_only") is True

    # 显式开启 STRICT_OUTPUT_BOUNDARY=1 时恢复严格拦截
    monkeypatch.setenv("STRICT_OUTPUT_BOUNDARY", "1")
    res_strict = _boundary_check_handler(HookEvent(stage="post_output", context=ctx, payload=bad_msg))
    assert res_strict.action == "block"


def test_boundary_check_hook_allows_drug_science_popularization():
    """药品科普中的常规规格、参考剂量与安全提示不应被误杀拦截。"""
    ctx = TurnContext(session_id="ds-test-5", turn_id=1, mode="deep_search")
    science_msg = RespondMessage(
        mode="deep_search",
        status="completed",
        text=(
            "布洛芬是一种常用的非甾体抗炎药（NSAIDs），既有非处方药也有部分高规格处方制剂。"
            "临床常见规格为每片0.2g，应在推荐剂量范围内短期对症使用，避免超剂量服药引发胃肠道损伤；"
            "若出现黑便或过敏皮疹应立即停药就医。"
        ),
    )
    res = _boundary_check_handler(HookEvent(stage="post_output", context=ctx, payload=science_msg))
    assert res.action == "pass"


def test_clean_evidence_strips_html_and_ignores_container_headers():
    from backend.app.workflows.deep_search.executor import (
        _extract_pubmed_evidences,
        clean_evidence_text,
        clean_evidence_title,
    )

    assert clean_evidence_title('<span class="qt0">Migraine</span>') == "Migraine"
    assert "[27]" not in clean_evidence_text("偏头痛伴发抑郁[27][],[28][]。")

    raw_pubmed = (
        "## PubMed Search Results\n\n### Summaries\n\n"
        "1. Real Migraine Study\nPMID: 40000999\nSummary text."
    )
    items = _extract_pubmed_evidences(raw_pubmed)
    assert len(items) == 1
    assert items[0].title == "Real Migraine Study"


def test_sync_citations_matches_body_and_caps_at_five():
    from backend.app.workflows.deep_search.executor import EvidenceItem
    from backend.app.workflows.deep_search.synthesizer import _sync_citations_with_body

    candidates = [
        EvidenceItem(source="PubMed", title=f"Doc {i}", snippet="s", identifiers=[])
        for i in range(1, 6)
    ]
    synced_text, citations = _sync_citations_with_body(
        candidates,
        "核心结论见 [3]，另一点见 [1]。",
    )
    assert synced_text == "核心结论见 [1]，另一点见 [2]。"
    assert [c["title"] for c in citations] == ["Doc 3", "Doc 1"]
    assert [c["index"] for c in citations] == [1, 2]


def test_sync_citations_returns_empty_when_body_cites_nothing_and_strips_meta_brackets():
    from backend.app.workflows.deep_search.executor import EvidenceItem
    from backend.app.workflows.deep_search.synthesizer import _sync_citations_with_body

    candidates = [
        EvidenceItem(source="MedlinePlus", title="High Blood Pressure", snippet="s", identifiers=[])
    ]
    synced_text, citations = _sync_citations_with_body(
        candidates,
        "优质蛋白打底 [未直接编号，但属营养学共识基础]。",
    )
    assert synced_text == "优质蛋白打底。"
    assert citations == []


def test_extract_pubmed_evidences_parses_markdown_heading_format():
    from backend.app.workflows.deep_search.executor import _extract_pubmed_evidences

    raw = (
        "## PubMed Search Results\n"
        "**Query:** `insomnia sleep maintenance`\n"
        "**Returned:** 2 of 100\n\n"
        "### Summaries\n\n"
        "#### Sleep physiology, pathophysiology, and sleep hygiene.\n"
        "**PMID:** 36841492\n"
        "**Authors:** Baranwal N, Yu PK\n"
        "**DOI:** 10.1016/j.pcad.2023.02.005\n\n"
        "#### Chronic insomnia and emotional dysregulation.\n"
        "**PMID:** 38811745\n"
        "**Authors:** Riemann D\n"
    )
    items = _extract_pubmed_evidences(raw)
    assert [item.title for item in items] == [
        "Sleep physiology, pathophysiology, and sleep hygiene.",
        "Chronic insomnia and emotional dysregulation.",
    ]
    assert items[0].identifiers == ["PMID:36841492", "DOI:10.1016/j.pcad.2023.02.005"]
    assert items[1].identifiers == ["PMID:38811745"]


def test_medlineplus_retries_with_short_query_when_full_query_empty(monkeypatch):
    from types import SimpleNamespace

    from backend.app.tools.contract import ToolResult
    from backend.app.workflows.deep_search import executor
    from backend.app.workflows.deep_search.planner import SearchPlan

    monkeypatch.setattr(
        executor,
        "DEFAULT_CATALOG",
        SimpleNamespace(get=lambda name: object() if name == "medlineplus_search" else None),
    )
    queries: list[str] = []

    def fake_call_tool(name, params):
        queries.append(params["query"])
        if len(queries) == 1:
            return ToolResult(ok=True, name=name, data={"total": 0, "results": []})
        return ToolResult(
            ok=True,
            name=name,
            data={
                "total": 1,
                "results": [
                    {
                        "title": "Insomnia",
                        "snippet": "Trouble falling or staying asleep.",
                        "url": "https://medlineplus.gov/insomnia.html",
                    }
                ],
            },
        )

    monkeypatch.setattr(executor, "call_tool", fake_call_tool)
    plan = SearchPlan(
        chinese_query="夜间醒来",
        english_query="sleep maintenance insomnia nocturnal awakening daytime somnolence",
        sources=["medlineplus"],
    )
    _, _, evidences, error = executor._run_single_source("medlineplus", plan)
    assert error is None
    assert queries == [
        "sleep maintenance insomnia nocturnal awakening daytime somnolence",
        "sleep maintenance insomnia",
    ]
    assert [item.title for item in evidences] == ["Insomnia"]


def test_synthesize_brief_allows_ten_candidates_and_richer_prompt(monkeypatch):
    from backend.app.llm.client import LLMResult
    from backend.app.workflows.deep_search import synthesizer
    from backend.app.workflows.deep_search.executor import EvidenceItem
    from backend.app.workflows.deep_search.planner import SearchPlan

    monkeypatch.setenv("USE_MODEL", "1")
    monkeypatch.setattr(synthesizer, "get_stream_emitter", lambda: (lambda delta: None))
    captured: dict = {}

    def fake_chat_stream(messages, **kwargs):
        captured["messages"] = messages
        captured["kwargs"] = kwargs
        return LLMResult(
            content="核心结论见 [10]，补充说明见 [1]。",
            model="test",
            input_tokens=10,
            output_tokens=10,
            latency_ms=10,
            cost_estimate=None,
        )

    monkeypatch.setattr(synthesizer, "chat_stream", fake_chat_stream)
    evidences = [
        EvidenceItem(
            source="PubMed" if i % 2 else "MedlinePlus",
            title=f"Doc {i}",
            snippet=f"要点{i}" + "长" * 500,
            identifiers=[f"PMID:{40000000 + i}"],
        )
        for i in range(1, 13)
    ]
    plan = SearchPlan(
        chinese_query="失眠",
        english_query="insomnia",
        sources=["pubmed", "medlineplus"],
    )
    out = synthesizer.synthesize_brief("失眠怎么办", plan, {"evidences": evidences})
    assert "[1]" in out["text"] and "[2]" in out["text"]
    assert [c["title"] for c in out["citations"]] == ["Doc 10", "Doc 1"]
    user_prompt = captured["messages"][-1]["content"]
    import re

    assert len(re.findall(r"^\[\d+\]", user_prompt, re.MULTILINE)) == 10
    assert "长" * 400 in user_prompt
    assert captured["kwargs"]["max_tokens"] == 1600
    assert captured["kwargs"]["prompt_version"] == "v4"


def test_pubmed_keeps_sections_with_parent_article():
    from backend.app.workflows.deep_search.executor import _extract_pubmed_evidences

    for title in ("1. Trial A", "#### Trial A"):
        items = _extract_pubmed_evidences(
            title + "\n**PMID:** 12345678\n### Abstract\nprobe\n### Methods\nabc"
        )
        assert len(items) == 1
        assert items[0].identifiers == ["PMID:12345678"]
        assert "probe" in items[0].snippet and "abc" in items[0].snippet


def test_supplement_deadline_covers_model_and_tools(monkeypatch):
    import time
    from threading import Event
    from unittest.mock import Mock
    from backend.app.workflows.deep_search import workflow

    monkeypatch.setenv("USE_MODEL", "1")
    monkeypatch.setenv("NATIVE_TOOL_LOOP_ENABLED", "1")
    monkeypatch.setattr(workflow, "DEEP_SEARCH_EXTERNAL_LOOP_BUDGET_S", 0.35)
    monkeypatch.setattr(workflow, "_supplemental_external_tools", lambda catalog: {"extra"})
    monkeypatch.setattr(workflow, "plan_search", lambda q: SimpleNamespace(
        english_query="test", chinese_query="测试", sources=[]))
    main = {"evidences": [], "tool_results": {"primary": {"ok": True}}}
    monkeypatch.setattr(workflow, "execute_search", lambda plan: main)
    monkeypatch.setattr(workflow, "synthesize_brief", lambda q, plan, result: {
        "status": "completed", "text": "主检索完成", "blocks": [], "citations": [],
    })
    client = Mock()
    monkeypatch.setattr(workflow, "get_client", lambda: client)
    events = []
    monkeypatch.setattr(workflow, "emit_thinking_event", lambda data: events.append(data["stage"]))
    for slow in ("model", "tool"):
        release = Event()
        started = Event()
        timeouts = []

        def wait(**kw):
            timeouts.append(kw.get("timeout", kw.get("timeout_s")))
            started.set()
            release.wait(2)
            return None

        def loop(*args, **kw):
            if slow == "model":
                kw["llm_caller"]([])
            else:
                kw["caller"]("extra", {})

        monkeypatch.setattr("backend.app.core.tool_loop.run_tool_loop", loop)
        monkeypatch.setattr(workflow, "chat_with_tools", lambda *a, **kw: wait(**kw))
        monkeypatch.setattr(workflow, "call_tool", lambda *a, **kw: wait(**kw))
        before = time.monotonic()
        try:
            result = workflow.run_deep_search(ConsultationState(latest_user_message="测试"))
            assert time.monotonic() - before < 1
            assert result["tool_results"] == main["tool_results"]
            assert result["trace"][0]["supplement_status"] == "timeout"
            assert 250 <= result["task_result"]["search_stats"]["duration_ms"] < 1000
            assert events[-3:] == ["searching", "retrieved", "synthesizing"]
            assert started.is_set() and 0 < timeouts[0] <= 0.35
            if slow == "model":
                client.with_options.assert_called_once_with(max_retries=0)
        finally:
            release.set()


def test_no_second_llm_round_after_deadline(monkeypatch):
    import pytest
    from unittest.mock import Mock
    from backend.app.workflows.deep_search import workflow

    clock = [0.0]
    monkeypatch.setattr(workflow, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    monkeypatch.setattr(workflow, "get_client", Mock())
    model = Mock()
    monkeypatch.setattr(workflow, "chat_with_tools", model)

    def loop(*, llm_caller):
        llm_caller([])
        clock[0] = 7.0
        llm_caller([])

    with pytest.raises(TimeoutError):
        workflow._run_supplement(6.0, loop)
    assert model.call_count == 1
    assert model.call_args.kwargs["timeout"] == 6
