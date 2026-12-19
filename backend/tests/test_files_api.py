"""四入口 Phase 1：文件上传与入口分派。"""

import io
import json
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from backend.app.agent.graph import build_graph
from backend.app.api import routes
from backend.app.api.routes import app
from backend.app.files import store as file_store

client = TestClient(app)

PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 32
JPG = b"\xff\xd8\xff" + b"0" * 32
PDF = b"%PDF-1.4\n" + b"0" * 32


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("CONSULTATION_DB_PATH", str(tmp_path / "consultations.sqlite"))
    monkeypatch.setenv("UPLOAD_DIR", str(tmp_path / "uploads"))
    monkeypatch.setenv("UPLOAD_DB_PATH", str(tmp_path / "uploads.sqlite"))
    routes.reset_app()
    file_store.reset_store()
    yield
    routes.reset_app()


def _mock_vision(monkeypatch, reply):
    """替代视觉 SDK 边界，捕获每次真正发送的消息。"""
    from backend.app.workflows import attachments

    calls = []

    def create(**kwargs):
        parts = kwargs["messages"][-1]["content"]
        calls.append(parts)
        assert kwargs["model"] == "qwen3.8-flash"
        payload = reply(parts, len(calls))
        if not isinstance(payload, str):
            payload = json.dumps(payload, ensure_ascii=False)
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=payload))])

    def with_options(*, max_retries):
        assert max_retries == 0
        return SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))

    monkeypatch.setattr(attachments, "get_client", lambda: SimpleNamespace(with_options=with_options))
    monkeypatch.setattr(attachments, "chat_structured", lambda *a, **kw: pytest.fail("重复调用文字模型"))
    return calls


def _session() -> str:
    return client.post("/sessions", json={"initial_message": ""}).json()["session_id"]


def _upload(session_id: str, data: bytes, name: str, purpose: str):
    return client.post(
        "/files",
        files={"file": (name, io.BytesIO(data), "application/octet-stream")},
        data={"session_id": session_id, "purpose": purpose},
    )


def test_upload_and_report_route():
    session_id = _session()
    uploaded = _upload(session_id, PNG, "report.png", "report")

    assert uploaded.status_code == 200
    file_id = uploaded.json()["file_id"]

    response = client.post(
        f"/sessions/{session_id}/messages",
        json={
            "message": "",
            "mode": "report",
            "attachment_ids": [file_id],
        },
    )

    assert response.status_code == 200
    data = response.json()
    assert data["entry_mode"] == "report"
    assert data["task_status"] == "need_more_info"
    assert "报告解读" in data["task_result"]["title"]
    assert "未能从中提取出清晰" in data["rendered_text"]


def test_upload_rejects_non_image():
    session_id = _session()
    response = _upload(session_id, b"hello", "a.txt", "report")

    assert response.status_code == 400
    assert "只支持" in response.json()["detail"]


def test_health_qa_accepts_attachments():
    session_id = _session()
    file_id = _upload(session_id, PNG, "a.png", "health_qa").json()["file_id"]

    response = client.post(
        f"/sessions/{session_id}/messages",
        json={
            "message": "头部不适两天，前额，轻微，暂无其他不适，无病史",
            "mode": "health_qa",
            "attachment_ids": [file_id],
        },
    )

    assert response.status_code == 200
    data = response.json()
    assert data["final_result"]["status"] == "completed"
    assert "暂不解析图片/PDF" not in data["final_result"]["limitations"]
    assert data["conversation"][0]["attachments"][0]["file_id"] == file_id


def test_deep_search_accepts_pdf():
    session_id = _session()
    file_id = _upload(session_id, PDF, "paper.pdf", "deep_search").json()["file_id"]

    response = client.post(
        f"/sessions/{session_id}/messages",
        json={
            "message": "帮我查一下偏头痛的文献",
            "mode": "deep_search",
            "attachment_ids": [file_id],
        },
    )

    assert response.status_code == 200
    data = response.json()
    assert data["entry_mode"] == "deep_search"
    assert "暂不解析图片/PDF" not in data["rendered_text"]


@pytest.mark.parametrize("images,pdfs,expected", [(1, 1, 200), (5, 1, 200), (6, 0, 400), (1, 2, 400), (6, 1, 400)])
def test_report_mixed_limits(images, pdfs, expected):
    session_id = _session()
    files = [(PDF, f"{i}.pdf") for i in range(pdfs)] + [(PNG, f"{i}.png") for i in range(images)]
    ids = [_upload(session_id, data, name, "report").json()["file_id"] for data, name in files]
    response = client.post(
        f"/sessions/{session_id}/messages",
        json={"message": "", "mode": "report", "attachment_ids": ids},
    )
    assert response.status_code == expected
    if expected == 200:
        assert [a["file_id"] for a in response.json()["task_result"]["attachments"]] == ids
        assert response.json()["turn_id"] == 1
        events = client.get(f"/sessions/{session_id}/events").json()["events"]
        assert [e["type"] for e in events].count("assistant_message") == 1
        assert events[0]["type"] == "user_message"


def test_drug_reports_unreadable_pdf():
    session_id = _session()
    pdf = _upload(session_id, PDF, "a.pdf", "drug").json()["file_id"]

    response = client.post(
        f"/sessions/{session_id}/messages",
        json={"message": "", "mode": "drug", "attachment_ids": [pdf]},
    )

    assert response.status_code == 200
    assert response.json()["task_status"] == "need_more_info"
    assert "PDF 无法打开" in response.json()["rendered_text"]


def test_file_is_owner_scoped():
    first = _session()
    second = _session()
    file_id = _upload(first, PNG, "a.png", "report").json()["file_id"]

    response = client.post(
        f"/sessions/{second}/messages",
        json={"message": "", "mode": "report", "attachment_ids": [file_id]},
    )

    assert response.status_code == 403


def test_delete_file():
    session_id = _session()
    file_id = _upload(session_id, PNG, "a.png", "report").json()["file_id"]

    deleted = client.delete(f"/files/{file_id}", params={"session_id": session_id})
    assert deleted.status_code == 204
    assert client.get(f"/files/{file_id}", params={"session_id": session_id}).status_code == 404


def test_graph_entry_modes():
    app_graph = build_graph()

    report = app_graph.invoke(
        {
            "latest_user_message": "帮我看看",
            "entry_mode": "report",
            "attachments": [
                {"file_id": "f1", "kind": "image", "filename": "a.png"}
            ],
        }
    )
    assert report["task_status"] == "need_more_info"
    assert report["entry_mode"] == "report"

    drug = app_graph.invoke(
        {
            "latest_user_message": "认一下",
            "entry_mode": "drug",
            "attachments": [
                {"file_id": "f2", "kind": "image", "filename": "b.jpg"}
            ],
        }
    )
    assert drug["task_status"] == "need_more_info"

    search = app_graph.invoke(
        {"latest_user_message": "帮我查一下偏头痛的文献", "entry_mode": "deep_search"}
    )
    assert search["entry_mode"] == "deep_search"
    assert search["task_status"] in {"completed", "need_more_info"}

    health = app_graph.invoke(
        {"latest_user_message": "头部不适两天，前额，轻微，暂无其他不适，无病史"}
    )
    assert health["entry_mode"] == "health_qa"
    assert health["final_result"]["status"] == "completed"


def test_stream_accepts_mode_and_attachments():
    session_id = _session()
    file_id = _upload(session_id, PNG, "report.png", "report").json()["file_id"]

    pdf_id = _upload(session_id, PDF, "report.pdf", "report").json()["file_id"]
    with client.stream(
        "POST",
        f"/sessions/{session_id}/stream",
        json={"message": "", "mode": "report", "attachment_ids": [file_id, pdf_id]},
    ) as response:
        text = "".join(response.iter_text())

    assert response.status_code == 200
    assert '"entry_mode": "report"' in text
    assert "报告解读" in text
    assert file_id in text and pdf_id in text


def test_upload_body_can_exceed_normal_json_limit():
    """普通 JSON 上限 32KB，但 /files 需要允许更大的 multipart。"""
    session_id = _session()
    large_png = b"\x89PNG\r\n\x1a\n" + b"0" * (64 * 1024)

    response = _upload(session_id, large_png, "large.png", "report")

    assert response.status_code == 200


def _ordinary_pdf(text: str = "Community workshop: Bring a notebook.") -> bytes:
    from pypdf import PdfWriter
    from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

    writer = PdfWriter()
    page = writer.add_blank_page(width=540, height=540)
    font = DictionaryObject({
        NameObject("/Type"): NameObject("/Font"),
        NameObject("/Subtype"): NameObject("/Type1"),
        NameObject("/BaseFont"): NameObject("/Helvetica"),
    })
    page[NameObject("/Resources")] = DictionaryObject({
        NameObject("/Font"): DictionaryObject({NameObject("/F1"): font}),
    })
    lines = []
    for line in text.splitlines():
        escaped = line.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
        lines.append(f"({escaped}) Tj")
    content = DecodedStreamObject()
    content.set_data(("BT /F1 16 Tf 18 TL 24 480 Td " + " T* ".join(lines) + " ET").encode("ascii"))
    page[NameObject("/Contents")] = content
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


@pytest.mark.parametrize("mode", ["health_qa", "deep_search", "report", "drug"])
def test_image_question_is_answered_from_original_image_in_all_modes(monkeypatch, mode):
    from PIL import Image

    monkeypatch.setenv("USE_MODEL", "1")
    buf = io.BytesIO()
    with Image.new("RGB", (64, 64), (20, 30, 40)) as image:
        image.save(buf, format="PNG")
    content = buf.getvalue()

    def reply(parts, count):
        assert any(part["type"] == "image_url" for part in parts)
        return {
            "readings": [{"index": 0, "page": 0, "description": "多幅头颈部CT横断面胶片"}],
            "action": "answer",
            "answer": "这是头颈部CT横断面胶片，可见多层面图像；具体异常需结合报告和医生面诊判断。",
        }

    answer_calls = _mock_vision(monkeypatch, reply)
    session_id = _session()
    uploaded = _upload(session_id, content, "ct.png", mode)
    assert uploaded.status_code == 200
    response = client.post(
        f"/sessions/{session_id}/messages",
        json={
            "message": "这张ct我没看懂，帮我看下",
            "mode": mode,
            "attachment_ids": [uploaded.json()["file_id"]],
        },
    )
    assert response.status_code == 200
    data = response.json()
    assert len(answer_calls) == 1
    assert data["task_result"]["attachment_reading"] is True
    assert "头颈部CT横断面" in data["rendered_text"]
    assert "暂时无法生成可靠的解读" not in data["rendered_text"]


def test_report_image_vision_plan_can_use_workflow_evidence(monkeypatch):
    from PIL import Image

    monkeypatch.setenv("USE_MODEL", "1")
    buf = io.BytesIO()
    with Image.new("RGB", (64, 64), (240, 240, 240)) as image:
        image.save(buf, format="PNG")

    calls = _mock_vision(monkeypatch, lambda parts, count: {
        "readings": [{"index": 0, "page": 0, "text": "ALT 120 U/L"}],
        "action": "use_attachment",
        "references": [{"index": 0, "page": 0, "quote": "ALT 120 U/L"}],
    })
    session_id = _session()
    uploaded = _upload(session_id, buf.getvalue(), "lab.png", "report")
    assert uploaded.status_code == 200
    response = client.post(
        f"/sessions/{session_id}/messages",
        json={
            "message": "帮我看看这份化验单",
            "mode": "report",
            "attachment_ids": [uploaded.json()["file_id"]],
        },
    )
    assert response.status_code == 200
    data = response.json()
    assert data["entry_mode"] == "report"
    assert len(calls) == 1
    assert "120" in data["rendered_text"]


@pytest.mark.parametrize("mode", ["health_qa", "deep_search", "report", "drug"])
@pytest.mark.parametrize("file_type", ["text_pdf", "photo", "scan"])
def test_common_attachments_can_be_read_from_all_modes(monkeypatch, mode, file_type):
    from PIL import Image

    if file_type == "text_pdf":
        monkeypatch.setenv("USE_MODEL", "0")
        content = _ordinary_pdf()
        filename = "workshop.pdf"
        expected = "Bring a notebook."
    else:
        monkeypatch.setenv("USE_MODEL", "1")
        buf = io.BytesIO()
        scanned = file_type == "scan"
        with Image.new("RGB", (300, 240), (210, 230, 219)) as image:
            image.save(buf, format="PDF" if scanned else "PNG")
        content = buf.getvalue()
        filename = "workshop.pdf" if scanned else "landscape.png"
        expected = "社区活动通知" if scanned else "绿色山坡"

        def reply(parts, count):
            assert json.loads(parts[0]["text"])["entry"] == mode
            assert any(part["type"] == "image_url" for part in parts)
            return {
                "action": "answer", "answer": f"附件内容：{expected}",
                "readings": [{"index": 0, "page": 1 if scanned else 0,
                              "text" if scanned else "description": expected}],
            }

        calls = _mock_vision(monkeypatch, reply)

    session_id = _session()
    uploaded = _upload(session_id, content, filename, mode)
    assert uploaded.status_code == 200
    response = client.post(
        f"/sessions/{session_id}/messages",
        json={"message": "", "mode": mode, "attachment_ids": [uploaded.json()["file_id"]]},
    )
    assert response.status_code == 200
    data = response.json()
    assert data["entry_mode"] == mode
    assert data["task_status"] == "completed"
    assert data["task_result"]["attachment_reading"] is True
    assert data["task_result"]["citations"] == []
    assert data["pending_question"] is None
    assert expected in data["rendered_text"]
    assert data["conversation"][-1]["attachment_reading"] is True
    assert "无法识别" not in data["rendered_text"]
    if file_type != "text_pdf":
        assert len(calls) == 1


@pytest.mark.parametrize("mode", ["health_qa", "deep_search", "report", "drug"])
def test_text_pdf_uses_one_attachment_decision_even_with_lab_terms(monkeypatch, mode):
    from backend.app.workflows import attachments as document_workflow

    monkeypatch.setenv("USE_MODEL", "1")
    heading = "Hospital Equipment Training"
    excerpt = f"{heading}\nExample test: ALT 120 U/L.\nContact: orders@example.com"
    calls = []

    def fake_plan(messages, response_model, **kwargs):
        context = json.loads(messages[-1]["content"])
        assert context["entry"] == mode
        assert context["question"] == "请总结这份医院培训文件"
        assert "ALT 120 U/L" in context["attachments"][0]["text"]
        assert "[邮箱]" in context["attachments"][0]["text"]
        assert "orders@example.com" not in context["attachments"][0]["text"]
        assert "category" not in context["attachments"][0]
        calls.append(context)
        return response_model(action="answer", answer=heading), None

    monkeypatch.setattr(document_workflow, "chat_structured", fake_plan)
    session_id = _session()
    uploaded = _upload(session_id, _ordinary_pdf(excerpt), "training.pdf", mode)
    assert uploaded.status_code == 200
    response = client.post(
        f"/sessions/{session_id}/messages",
        json={
            "message": "请总结这份医院培训文件",
            "mode": mode,
            "attachment_ids": [uploaded.json()["file_id"]],
        },
    )
    assert response.status_code == 200
    data = response.json()
    assert data["entry_mode"] == mode
    assert data["task_result"]["attachment_reading"] is True
    assert data["task_result"]["citations"] == []
    assert heading in data["rendered_text"]
    assert len(calls) == 1


@pytest.mark.parametrize(("quote", "accepted"), [
    ("ALT 120 U/L", True),
    ("ALT 999 U/L", False),
    ("Laboratory Report", False),
])
def test_report_workflow_requires_source_measurement(monkeypatch, quote, accepted):
    from backend.app.agent import entry
    from backend.app.workflows.attachments import AttachmentPlan, AttachmentReference

    def fake_plan(state, mode, question, docs):
        return AttachmentPlan(
            action="use_attachment",
            references=[AttachmentReference(index=0, quote=quote)],
        ), docs

    monkeypatch.setattr(entry, "plan_attachment_turn", fake_plan)
    monkeypatch.setenv("USE_MODEL", "0")
    session_id = _session()
    pdf = _upload(session_id, _ordinary_pdf("Laboratory Report\nALT 120 U/L"), "lab.pdf", "report").json()
    response = client.post(
        f"/sessions/{session_id}/messages",
        json={"message": "请解读这份实际化验结果", "mode": "report", "attachment_ids": [pdf["file_id"]]},
    )
    assert response.status_code == 200
    data = response.json()
    assert data["entry_mode"] == "report"
    if accepted:
        assert data["task_result"]["title"] == "报告解读"
        assert "120" in data["rendered_text"]
        followup = client.post(
            f"/sessions/{session_id}/messages",
            json={"message": "再帮我核对一次这个指标", "mode": "report"},
        )
        assert followup.status_code == 200
        assert "120" in followup.json()["rendered_text"]
        assert followup.json()["conversation"][-2]["attachments"] == []
    else:
        assert data["task_result"]["attachment_reading"] is True
        assert data["task_status"] == "need_more_info"
        assert "还没能从附件确认" in data["rendered_text"]


def test_risky_health_message_preempts_attachment_decision(monkeypatch):
    from backend.app.agent import entry

    def unexpected_plan(*args, **kwargs):
        pytest.fail("命中急症后应先走现有安全流程")

    monkeypatch.setattr(entry, "plan_attachment_turn", unexpected_plan)
    session_id = _session()
    pdf = _upload(session_id, _ordinary_pdf(), "workshop.pdf", "health_qa").json()
    response = client.post(
        f"/sessions/{session_id}/messages",
        json={"message": "我现在呼吸困难", "mode": "health_qa", "attachment_ids": [pdf["file_id"]]},
    )
    assert response.status_code == 200
    assert any(flag.startswith("R") for flag in response.json()["risk_flags"])


def test_health_question_can_continue_without_unrelated_attachment(monkeypatch):
    from backend.app.agent import entry
    from backend.app.workflows.attachments import AttachmentPlan

    monkeypatch.setattr(
        entry, "plan_attachment_turn", lambda *args: (AttachmentPlan(action="ignore_attachment"), args[-1])
    )
    session_id = _session()
    pdf = _upload(session_id, _ordinary_pdf(), "workshop.pdf", "health_qa").json()
    response = client.post(
        f"/sessions/{session_id}/messages",
        json={
            "message": "我前额轻微头痛两天，没有其他不适，也没有病史",
            "mode": "health_qa",
            "attachment_ids": [pdf["file_id"]],
        },
    )
    assert response.status_code == 200
    data = response.json()
    assert data["final_result"]["status"] == "completed"
    assert not data["task_result"].get("attachment_reading")
    assert "Bring a notebook." not in data["rendered_text"]


def test_attachment_model_error_keeps_readable_excerpt(monkeypatch):
    from backend.app.workflows import attachments as document_workflow

    def unavailable(*args, **kwargs):
        raise document_workflow.LLMError("test timeout", retryable=True)

    monkeypatch.setenv("USE_MODEL", "1")
    monkeypatch.setattr(document_workflow, "chat_structured", unavailable)
    session_id = _session()
    pdf = _upload(session_id, _ordinary_pdf(), "workshop.pdf", "drug").json()
    response = client.post(
        f"/sessions/{session_id}/messages",
        json={"message": "帮我总结一下", "mode": "drug", "attachment_ids": [pdf["file_id"]]},
    )
    assert response.status_code == 200
    data = response.json()
    assert data["task_result"]["attachment_reading"] is True
    assert "Bring a notebook." in data["rendered_text"]


def test_document_followup_keeps_files_without_reattaching(monkeypatch):
    monkeypatch.setenv("USE_MODEL", "0")
    session_id = _session()
    pdf = _upload(session_id, _ordinary_pdf(), "workshop.pdf", "drug").json()
    first = client.post(
        f"/sessions/{session_id}/messages",
        json={"message": "", "mode": "drug", "attachment_ids": [pdf["file_id"]]},
    )
    assert first.json()["task_result"]["attachment_reading"] is True

    second = client.post(
        f"/sessions/{session_id}/messages",
        json={"message": "活动要带什么？", "mode": "drug"},
    )
    assert second.status_code == 200
    data = second.json()
    assert "Bring a notebook." in data["rendered_text"]
    assert data["conversation"][-2]["attachments"] == []
    assert data["task_result"]["attachments"][0]["file_id"] == pdf["file_id"]


def test_stream_persists_attachment_answer_without_medical_search(monkeypatch):
    monkeypatch.setenv("USE_MODEL", "0")
    session_id = _session()
    pdf = _upload(session_id, _ordinary_pdf(), "workshop.pdf", "deep_search").json()
    with client.stream(
        "POST",
        f"/sessions/{session_id}/stream",
        json={"message": "", "mode": "deep_search", "attachment_ids": [pdf["file_id"]]},
    ) as response:
        assert response.status_code == 200
        stream = "".join(response.iter_text())
    frames = stream.replace("\r\n", "\n").split("\n\n")
    event = next(frame for frame in frames if "event: result" in frame.splitlines())
    data = json.loads(next(line[6:] for line in event.splitlines() if line.startswith("data: ")))
    assert "Bring a notebook." in data["rendered_text"]
    assert data["task_result"]["citations"] == []
    restored = client.get(f"/sessions/{session_id}").json()
    assert restored["conversation"][-1]["attachment_reading"] is True
    assert restored["rendered_text"] == data["rendered_text"]


@pytest.mark.parametrize("mode", ["health_qa", "report", "drug", "deep_search"])
@pytest.mark.parametrize("raw", [
    '{"action":"use_attachment","answer":"未核实原文","references":[]}',
    '{"action":"use_attachment","references":1}',
    '{"action":"answer","answer":"未核实原文',
    '{"action":"use_attachment","references":[{"index":99,"quote":"示例"}]}',
])
def test_invalid_vision_output_clarifies_in_all_modes(monkeypatch, mode, raw):
    from backend.app.agent import entry
    from backend.app.files.extractor import ExtractedDocument

    monkeypatch.setenv("USE_MODEL", "1")
    doc = ExtractedDocument("test", "a.jpg", "image", "", 0, visuals={0: b"demo"})
    monkeypatch.setattr(entry, "extract_attachments", lambda *a, **kw: [doc])
    calls = _mock_vision(monkeypatch, lambda parts, count: raw)
    result = build_graph().invoke({
        "entry_mode": mode, "latest_user_message": "请帮我核对",
        "attachments": [{"kind": "image", "file_id": "test"}],
    })
    assert result["task_status"] == "need_more_info"
    assert result["task_result"]["attachment_reading"]
    assert len(calls) == 1
    assert "未核实原文" not in str(result["conversation"])
    assert "action" not in result["rendered_text"]


@pytest.mark.parametrize("mode", ["health_qa", "deep_search", "report", "drug"])
def test_five_photos_and_mixed_pdf_share_one_vision_request(monkeypatch, mode):
    from pypdf import PdfReader, PdfWriter
    from backend.app.files import extractor

    monkeypatch.setenv("USE_MODEL", "1")
    monkeypatch.setattr(extractor, "_image_from_file", lambda path: b"photo")
    writer = PdfWriter()
    writer.add_blank_page(width=200, height=200)
    writer.add_page(PdfReader(io.BytesIO(_ordinary_pdf("Workshop"))).pages[0])
    for _ in range(2):
        writer.add_blank_page(width=200, height=200)
    pdf = io.BytesIO()
    writer.write(pdf)
    sid = _session()
    ids = [_upload(sid, PNG, f"{i}.png", mode).json()["file_id"] for i in range(5)]
    ids.insert(1, _upload(sid, pdf.getvalue(), "mixed.pdf", mode).json()["file_id"])
    expected = [(0, 0), (1, 1), (1, 3), (1, 4), (2, 0), (3, 0), (4, 0), (5, 0)]
    calls = _mock_vision(monkeypatch, lambda parts, count: {
        "action": "answer", "answer": "活动通知",
        "readings": [{"index": i, "page": page, "description": "背景"} for i, page in expected],
    })
    response = client.post(f"/sessions/{sid}/messages", json={
        "message": "总结这批附件", "mode": mode, "attachment_ids": ids,
    })
    assert response.status_code == 200
    assert response.json()["task_result"]["attachment_reading"]
    assert "活动通知" in response.json()["rendered_text"]
    assert "data:image" not in response.text
    parts, = calls
    context = json.loads(parts[0]["text"])
    assert context["entry"] == mode
    assert "【第2页】\nWorkshop" in context["attachments"][1]["text"]
    assert [part["text"] for part in parts[1::2]] == [
        f"附件 index={i} page={page}" for i, page in expected
    ]
    assert sum(p["type"] == "image_url" for p in parts) == 8


@pytest.mark.parametrize("mode", ["health_qa", "deep_search", "report", "drug"])
@pytest.mark.parametrize("missing", [False, True])
def test_only_doubtful_or_missing_image_is_rechecked(monkeypatch, mode, missing):
    from backend.app.files import extractor

    monkeypatch.setenv("USE_MODEL", "1")
    monkeypatch.setattr(extractor, "_image_from_file", lambda path: path.stem.encode())
    sid = _session()
    ids = [_upload(sid, PNG, f"{i}.png", mode).json()["file_id"] for i in range(2)]

    def reply(parts, count):
        if count == 1:
            readings = [{"index": 0, "text": "一号厅"}]
            if not missing:
                readings.append({"index": 1, "text": "存疑原文", "uncertain": True})
            return {"action": "answer", "answer": "初稿", "readings": readings}
        return {"action": "answer", "answer": "一号厅上午开场",
                "readings": [{"index": 1, "text": "上午开场"}]}

    calls = _mock_vision(monkeypatch, reply)
    response = client.post(f"/sessions/{sid}/messages", json={
        "message": "在哪儿，什么时候开始？", "mode": mode, "attachment_ids": ids,
    })
    first, second = calls
    assert len(first) == 5 and len(second) == 3
    assert second[1:] == first[3:]
    assert "一号厅" in second[0]["text"]
    assert "存疑原文" not in str(second)
    assert "初稿" not in response.text
    assert "一号厅上午开场" in response.json()["rendered_text"]
    cached = extractor.extract_attachments([{"file_id": file_id} for file_id in ids])
    assert [doc.text for doc in cached] == ["一号厅", "上午开场"]


@pytest.mark.parametrize("outcome", ["confirmed", "changed", "uncertain", "downgrade", "invalid"])
def test_report_quote_recheck_requires_consistent_evidence(monkeypatch, outcome):
    from backend.app.files import extractor

    monkeypatch.setenv("USE_MODEL", "1")
    monkeypatch.setattr(extractor, "_image_from_file", lambda path: b"photo")
    sid = _session()
    file_id = _upload(sid, PNG, "lab.png", "report").json()["file_id"]

    def reply(parts, count):
        if count == 2 and outcome == "invalid":
            return "{"
        quote = "ALT 12 U/L" if count == 2 and outcome == "changed" else "ALT 120 U/L"
        reading = {"index": 0, "text": "ALT ? U/L" if count == 1 else quote,
                   "uncertain": count == 2 and outcome == "uncertain"}
        if count == 2 and outcome == "downgrade":
            return {"readings": [reading], "action": "answer", "answer": quote}
        return {"readings": [reading], "action": "use_attachment",
                "references": [{"index": 0, "page": 0, "quote": quote}]}

    calls = _mock_vision(monkeypatch, reply)
    result = client.post(f"/sessions/{sid}/messages", json={
        "message": "看看这份化验单", "mode": "report", "attachment_ids": [file_id],
    }).json()
    assert len(calls) == 2
    assert "ALT" not in calls[1][0]["text"]
    if outcome == "confirmed":
        assert "120" in result["rendered_text"]
        assert not result["task_result"].get("attachment_reading")
    else:
        assert result["task_status"] == "need_more_info"
        assert result["task_result"]["attachment_reading"]
        assert "ALT" not in result["rendered_text"]
        assert not any(key[0] == file_id for key in file_store._READINGS)


def test_drug_label_still_requires_confirmation_without_rereading(monkeypatch):
    from backend.app.files import extractor

    monkeypatch.setenv("USE_MODEL", "1")
    monkeypatch.setattr(extractor, "_image_from_file", lambda path: b"box")
    sid = _session()
    file_id = _upload(sid, PNG, "box.png", "drug").json()["file_id"]
    calls = _mock_vision(monkeypatch, lambda parts, count: {
        "action": "use_attachment",
        "readings": [{"index": 0, "text": "通用名：布洛芬缓释胶囊"}],
        "references": [{"index": 0, "page": 0, "quote": "布洛芬缓释胶囊"}],
    })
    first = client.post(f"/sessions/{sid}/messages", json={
        "mode": "drug", "message": "帮我核对药盒", "attachment_ids": [file_id],
    }).json()
    assert first["task_status"] == "need_more_info"
    assert "确认，是这款药" in first["suggested_replies"]
    second = client.post(f"/sessions/{sid}/messages", json={
        "mode": "drug", "message": "确认，是这款药",
    }).json()
    assert second["task_status"] == "completed"
    assert "布洛芬缓释胶囊" in second["rendered_text"]
    assert len(calls) == 1


def test_recheck_scan_keeps_other_pages_and_redacts_cached_text(monkeypatch):
    from pypdf import PdfWriter
    from backend.app.files import extractor

    monkeypatch.setenv("USE_MODEL", "1")
    pdf = io.BytesIO()
    writer = PdfWriter()
    for _ in range(3):
        writer.add_blank_page(width=200, height=200)
    writer.write(pdf)
    sid = _session()
    file_id = _upload(sid, pdf.getvalue(), "scans.pdf", "health_qa").json()["file_id"]

    def reply(parts, count):
        if count == 1:
            return {"action": "answer", "answer": "待核对", "readings": [
                {"index": 0, "page": 1, "text": "电话 13800000000"},
                {"index": 0, "page": 2, "uncertain": True},
                {"index": 0, "page": 3, "text": "目录"},
            ]}
        return {"action": "answer", "answer": "地址已确认", "readings": [
            {"index": 0, "page": 2, "text": "展览馆"},
        ]}

    calls = _mock_vision(monkeypatch, reply)
    response = client.post(f"/sessions/{sid}/messages", json={
        "message": "第二页写了什么地址？", "mode": "health_qa", "attachment_ids": [file_id],
    })
    assert "地址已确认" in response.json()["rendered_text"]
    first, second = calls
    assert second[1:] == first[3:5]
    assert "page=2" in second[1]["text"]
    assert "13800000000" not in str(second)
    doc, = extractor.extract_attachments([{"file_id": file_id}])
    assert doc.text == "【第1页】\n电话 [手机号]\n\n【第2页】\n展览馆\n\n【第3页】\n目录"


@pytest.mark.parametrize("empty", [True, False])
def test_five_original_images_ocr_cache_and_deletion(monkeypatch, empty):
    from backend.app.files import extractor

    monkeypatch.setenv("USE_MODEL", "1")
    sid = _session()
    ids = [_upload(sid, PNG, f"{i}.png", "report").json()["file_id"] for i in range(5)]
    encoded = []

    def encode(path):
        encoded.append(path)
        return path.stem.encode()

    def reply(parts, count):
        return {
            "action": "answer", "answer": "已看到第五张图片",
            "readings": [
                {"index": i, "page": 0, "text": "" if empty else "识读成功",
                 "description": "示例照片" if empty else ""}
                for i in range(5)
            ] if count == 1 else [],
        }

    monkeypatch.setattr(extractor, "_image_from_file", encode)
    plans = _mock_vision(monkeypatch, reply)
    for files in [ids, []]:
        response = client.post(f"/sessions/{sid}/messages", json={
            "message": "描述第五张图片", "mode": "report", "attachment_ids": files,
        })
        assert "已看到第五张图片" in response.json()["rendered_text"]
        assert "data:image" not in response.text
    assert len(encoded) == 10
    assert len(plans) == 2
    assert "cached" not in plans[0][1]["text"]
    assert "cached" in plans[1][1]["text"]
    assert ("示例照片" if empty else "识读成功") in plans[1][0]["text"]
    for parts in plans:
        assert len([part for part in parts if part["type"] == "image_url"]) == 5
        assert "index=4" in parts[-2]["text"]
    file_store.delete_record(ids[-1])
    assert not any(key[0] == ids[-1] for key in file_store._READINGS)
    assert not extractor.extract_attachments([{"file_id": ids[-1]}])[0].readable


def test_mixed_pdf_page_order_coverage_and_requested_page(tmp_path, monkeypatch):
    from pypdf import PdfReader, PdfWriter
    from backend.app.files import extractor
    from backend.app.workflows import attachments

    writer = PdfWriter()
    for part in [None, "A", None, "B", None]:
        if part is None:
            writer.add_blank_page(width=200, height=200)
        else:
            writer.add_page(PdfReader(io.BytesIO(_ordinary_pdf(part * 4300))).pages[0])
    path = tmp_path / "mixed.pdf"
    writer.write(str(path))
    monkeypatch.setenv("USE_MODEL", "1")
    monkeypatch.setattr(extractor, "_render_pdf_pages", lambda path, indexes: indexes)
    doc = extractor.ExtractedDocument("pdf", "mixed.pdf", "pdf", "", 0)
    doc = extractor._prepare_pdf(doc, path, "请看第四页")
    assert list(doc.visuals) == [1, 3, 5]
    doc = extractor.with_readings(doc, {p: (f"scan{i}", "") for p, i in doc.visuals.items()}, "请看第四页")
    text, error, note = doc.text, doc.error, doc.note
    assert not error and note and len(text) <= extractor.DOCUMENT_CONTEXT_CHARS
    assert text.index("scan0") < text.index("AAA") < text.index("scan2") < text.index("BBB") < text.index("scan4")
    assert text.count("B") >= 2900
    plan = attachments.AttachmentPlan(action="use_attachment", references=[{"index": 0, "quote": "scan4"}])
    assert attachments.select_attachment_evidence("deep_search", [doc], plan)[0].text == "scan4"


def test_requested_scan_page_has_priority_within_limit(monkeypatch, tmp_path):
    from pypdf import PdfWriter
    from backend.app.files import extractor

    writer = PdfWriter()
    for _ in range(5):
        writer.add_blank_page(width=200, height=200)
    path = tmp_path / "scans.pdf"
    writer.write(str(path))
    monkeypatch.setenv("USE_MODEL", "1")
    monkeypatch.setattr(extractor, "_render_pdf_pages", lambda path, indexes: indexes)
    doc = extractor.ExtractedDocument("pdf", "scans.pdf", "pdf", "", 0)
    doc = extractor._prepare_pdf(doc, path, "请看第5页")
    doc = extractor.with_readings(
        doc, {p: (f"scan{i}", "画面描述不作为原文") for p, i in doc.visuals.items()}, "请看第5页"
    )
    text, description, note = doc.text, doc.description, doc.note
    assert text.count("scan") == 3 and "scan4" in text and "scan3" not in text
    assert "画面描述" in description and "画面描述" not in text
    assert "1、2、5" in note
