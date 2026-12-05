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


def test_boundary_check_hook_blocks_prescription():
    ctx = TurnContext(session_id="ds-test-4", turn_id=1, mode="deep_search")
    bad_msg = RespondMessage(mode="deep_search", status="completed", text="确诊偏头痛，每天剂量 400mg。")
    res = _boundary_check_handler(HookEvent(stage="post_output", context=ctx, payload=bad_msg))
    assert res.action == "block"
