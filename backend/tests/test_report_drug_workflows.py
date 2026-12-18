"""R3-C report 报告解读与 drug 药盒识别工作流单元测试。"""

from backend.app.agent.state import ConsultationState
from backend.app.core.registry import DEFAULT_WORKFLOW_REGISTRY
from backend.app.files.extractor import ExtractedDocument
from backend.app.workflows.drug import DRUG_WORKFLOW, run_drug
from backend.app.workflows.report import REPORT_WORKFLOW, run_report


def test_report_and_drug_workflows_registered():
    assert DEFAULT_WORKFLOW_REGISTRY.get("report") is REPORT_WORKFLOW
    assert DEFAULT_WORKFLOW_REGISTRY.get("drug") is DRUG_WORKFLOW


def test_report_workflow_detects_critical_and_abnormal_values(monkeypatch):
    monkeypatch.setenv("USE_MODEL", "0")
    monkeypatch.setattr(
        "backend.app.workflows.report.workflow.extract_attachments",
        lambda attachments, image_prompt: [
            ExtractedDocument(
                file_id="f1",
                filename="lab.pdf",
                kind="pdf",
                text="血钾: 6.8 mmol/L\n谷丙转氨酶: 120 U/L",
                confidence=0.92,
                category="lab_report",
            )
        ],
    )
    state = ConsultationState(
        session_id="rpt-1",
        turn_id=1,
        entry_mode="report",
        attachments=[{"file_id": "f1", "filename": "lab.pdf", "kind": "pdf"}],
    )
    out = run_report(state)
    assert out["task_status"] == "completed"
    assert out["task_result"]["disposition"]["level"] == "urgent"
    assert "危急值" in out["task_result"]["summary"]
    assert out["trace"][0]["critical_count"] == 1


def test_report_workflow_returns_need_more_info_when_unreadable(monkeypatch):
    monkeypatch.setenv("USE_MODEL", "0")
    monkeypatch.setattr(
        "backend.app.workflows.report.workflow.extract_attachments",
        lambda attachments, image_prompt: [
            ExtractedDocument(
                file_id="f2",
                filename="blur.png",
                kind="image",
                text="",
                confidence=0.0,
                error="图片模糊",
            )
        ],
    )
    state = ConsultationState(
        session_id="rpt-2",
        turn_id=1,
        entry_mode="report",
        attachments=[{"file_id": "f2", "filename": "blur.png", "kind": "image"}],
    )
    out = run_report(state)
    assert out["task_status"] == "need_more_info"
    assert "未能从中提取出清晰" in out["task_result"]["summary"]


def test_drug_workflow_requires_confirmation_before_showing_label(monkeypatch):
    monkeypatch.setenv("USE_MODEL", "0")
    monkeypatch.setattr(
        "backend.app.workflows.drug.workflow.extract_attachments",
        lambda attachments, image_prompt: [
            ExtractedDocument(
                file_id="d1",
                filename="box.jpg",
                kind="image",
                text="药品名称：布洛芬缓释胶囊\n规格：0.3g",
                confidence=0.9,
                category="drug_label",
            )
        ],
    )
    # 第 1 轮：识别出候选药，必须先请求确认，不展示适应症/不良反应
    turn1_state = ConsultationState(
        session_id="drug-1",
        turn_id=1,
        entry_mode="drug",
        attachments=[{"file_id": "d1", "filename": "box.jpg", "kind": "image"}],
    )
    out1 = run_drug(turn1_state)
    assert out1["task_status"] == "need_more_info"
    assert out1["pending_question"] is not None
    assert "确认，是这款药" in out1["suggested_replies"]
    assert "消化道溃疡" not in out1["task_result"]["summary"]

    # 第 2 轮：用户点击“确认，是这款药”后，展示完整中文说明书核对卡
    monkeypatch.setattr(
        "backend.app.workflows.drug.workflow.extract_attachments",
        lambda attachments, image_prompt: [],
    )
    turn2_state = ConsultationState(
        session_id="drug-1",
        turn_id=2,
        entry_mode="drug",
        latest_user_message="确认，是这款药",
        task_result=out1["task_result"],
    )
    out2 = run_drug(turn2_state)
    assert out2["task_status"] == "completed"
    assert "布洛芬缓释胶囊" in out2["task_result"]["summary"]
    assert "适应症" in out2["task_result"]["summary"]


def test_report_format_preserves_zero_and_avoids_duplicate_unit():
    from backend.app.workflows.report.analyzer import ReportIndicator, evaluate_indicators

    for raw, value, expected in [
        ("", 0.0, "0.0 mmol/L"), ("0", 0.0, "0 mmol/L"),
        ("0 mmol/L", 0.0, "0 mmol/L"), ("", None, "未提供数值"),
    ]:
        indicator = ReportIndicator(name="血钾", raw_value=raw, value=value, unit="mmol/L")
        result = evaluate_indicators([indicator])
        assert result["evaluated"][0]["value_display"] == expected
