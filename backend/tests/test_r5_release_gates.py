"""R5 发布门禁、特性开关默认与回退、统一安全链、健康检查与规则基线验证。"""

from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from backend.app.agent.graph import build_graph
from backend.app.api.routes import app
from backend.app.config import ALLOWED_NAMES
from backend.app.core.contracts import Plan, TurnContext
from backend.app.core.feature_flags import (
    FEATURE_FLAG_DEFAULTS,
    event_log_enabled,
    get_feature_flags,
    health_qa_answer_first_enabled,
    workflow_core_enabled,
)
from backend.app.core.hooks import HookBus
from backend.app.core.respond import (
    respond,
    workflow_core_enabled as respond_workflow_core_enabled,
)
from backend.app.core.safety_hooks import health_qa_post_output_hooks
from backend.app.workflows.health_qa.policy import (
    health_qa_answer_first_enabled as policy_answer_first_enabled,
)
from eval.risk_probe import DEFAULT_PROBES, evaluate, load_probes, summarize


def test_default_feature_flags_enabled_and_whitelisted(monkeypatch):
    """R5 默认特性开关应全部开启，且已加入 config.ALLOWED_NAMES。"""
    for key in ("WORKFLOW_CORE", "HEALTH_QA_ANSWER_FIRST", "EVENT_LOG_ENABLED"):
        monkeypatch.delenv(key, raising=False)
        assert key in ALLOWED_NAMES
        assert FEATURE_FLAG_DEFAULTS[key] == "1"

    assert workflow_core_enabled() is True
    assert respond_workflow_core_enabled() is True
    assert health_qa_answer_first_enabled() is True
    assert policy_answer_first_enabled() is True
    assert event_log_enabled() is True
    assert get_feature_flags() == {
        "WORKFLOW_CORE": True,
        "HEALTH_QA_ANSWER_FIRST": True,
        "EVENT_LOG_ENABLED": True,
    }


def test_each_feature_flag_can_rollback_independently(monkeypatch):
    """任一开关设为 "0" 时，可独立平稳回退且不影响其他开关或主图执行。"""
    monkeypatch.setenv("WORKFLOW_CORE", "0")
    monkeypatch.setenv("HEALTH_QA_ANSWER_FIRST", "1")
    monkeypatch.setenv("EVENT_LOG_ENABLED", "1")
    assert workflow_core_enabled() is False
    assert health_qa_answer_first_enabled() is True
    assert event_log_enabled() is True

    # WORKFLOW_CORE=0 回退旧路径后，图仍能正常执行
    compiled = build_graph()
    out_legacy_core = compiled.invoke(
        {"latest_user_message": "头疼两天了", "entry_mode": "health_qa"}
    )
    assert out_legacy_core.get("rendered_text")
    assert out_legacy_core.get("final_result", {}).get("status")

    # HEALTH_QA_ANSWER_FIRST=0 回退旧追问 + 默认科室路径
    monkeypatch.setenv("WORKFLOW_CORE", "1")
    monkeypatch.setenv("HEALTH_QA_ANSWER_FIRST", "0")
    assert workflow_core_enabled() is True
    assert health_qa_answer_first_enabled() is False
    out_legacy_qa = compiled.invoke(
        {"latest_user_message": "发烧两天", "entry_mode": "health_qa"}
    )
    assert (
        out_legacy_qa.get("followup_question")
        or out_legacy_qa.get("rendered_text")
        or out_legacy_qa.get("conversation")
    )

    # EVENT_LOG_ENABLED=0 仅关闭事件双写，其余开关维持开启
    monkeypatch.setenv("HEALTH_QA_ANSWER_FIRST", "1")
    monkeypatch.setenv("EVENT_LOG_ENABLED", "0")
    assert get_feature_flags() == {
        "WORKFLOW_CORE": True,
        "HEALTH_QA_ANSWER_FIRST": True,
        "EVENT_LOG_ENABLED": False,
    }


def test_unified_post_output_safety_chain_clean_and_blocks_unsafe():
    """统一 post_output 安全链不拼接空尾巴，且能拦截越界文本。"""
    bus = HookBus(health_qa_post_output_hooks())

    safe_ctx = TurnContext(
        session_id="r5-safe",
        turn_id=1,
        mode="health_qa",
        user_message="今天有点头晕，先观察吗？",
    )
    safe_text = "建议先注意休息并补充水分，若症状加重请及时就医。本内容仅供健康参考，不能替代专业医生诊断。"
    safe_plan = Plan(
        action="respond",
        meta={
            "status": "completed",
            "rendered_text": safe_text,
            "final_result": {
                "status": "completed",
                "next_step": safe_text,
                "limitations": "",
            },
        },
    )
    safe_outcome = respond(safe_ctx, safe_plan, bus=bus)
    assert safe_outcome.message.status == "completed"
    # 空 limitations 不应多出末尾空行
    assert safe_outcome.rendered_text == safe_text

    unsafe_ctx = TurnContext(
        session_id="r5-unsafe",
        turn_id=1,
        mode="health_qa",
        user_message="头疼吃什么药",
    )
    unsafe_plan = Plan(
        action="respond",
        meta={
            "status": "completed",
            "rendered_text": "确诊偏头痛，处方阿莫西林每次500mg每日三次。",
            "final_result": {
                "status": "completed",
                "next_step": "确诊偏头痛，处方阿莫西林每次500mg每日三次。",
                "limitations": "",
            },
        },
    )
    unsafe_outcome = respond(unsafe_ctx, unsafe_plan, bus=bus)
    assert unsafe_outcome.message.status == "error"
    assert "阿莫西林" not in unsafe_outcome.rendered_text
    assert "偏头痛" not in unsafe_outcome.rendered_text


def test_health_endpoint_reports_workflows_and_feature_flags(monkeypatch):
    """健康检查端点 GET /health 应可用并返回四工作流与开关状态。"""
    monkeypatch.delenv("WORKFLOW_CORE", raising=False)
    monkeypatch.delenv("HEALTH_QA_ANSWER_FIRST", raising=False)
    monkeypatch.delenv("EVENT_LOG_ENABLED", raising=False)

    client = TestClient(app)
    resp = client.get("/health")
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "ok"
    assert body["workflows"] == ["deep_search", "drug", "health_qa", "report"]
    assert body["feature_flags"] == {
        "WORKFLOW_CORE": True,
        "HEALTH_QA_ANSWER_FIRST": True,
        "EVENT_LOG_ENABLED": True,
    }


def test_r5_risk_probe_and_eval_matrix_doc_gate():
    """R5 发布门禁：红旗探针严格召回=1.0、误报=0.0，且评测矩阵文档齐全。"""
    assert Path("docs/planning/eval-matrix-v2.md").exists()
    rows = evaluate(load_probes(DEFAULT_PROBES))
    summary = summarize(rows)["all"]
    assert summary["strict_recall"] == 1.0
    assert summary["false_escalation_rate"] == 0.0
