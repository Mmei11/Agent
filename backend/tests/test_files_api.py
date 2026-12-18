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
@pytest.mark.parametrize("file_type", ["text_pdf", "photo", "scan"])
def test_common_attachments_can_be_read_from_all_modes(monkeypatch, mode, file_type):
    from PIL import Image

    from backend.app.files import extractor
    from backend.app.workflows import attachments as document_workflow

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
        calls = []

        def fake_vision(**kwargs):
            parts = kwargs["messages"][-1]["content"]
            assert any(part["type"] == "image_url" for part in parts)
            calls.append(parts)
            payload = {"category": "general", "text": "", "description": "绿色山坡"}
            if scanned:
                payload = {"category": "general", "text": "社区活动通知", "description": ""}
            return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(
                content=json.dumps(payload, ensure_ascii=False)
            ))])

        monkeypatch.setattr(extractor, "get_client", lambda: SimpleNamespace(
            chat=SimpleNamespace(completions=SimpleNamespace(create=fake_vision))
        ))

        def fake_document_chat(messages, **kwargs):
            documents = json.loads(messages[-1]["content"])["documents"]
            assert expected in documents[0]["text"] + documents[0]["description"]
            return SimpleNamespace(content=f"附件内容：{expected}")

        monkeypatch.setattr(document_workflow, "chat", fake_document_chat)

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
@pytest.mark.parametrize("needs_model", [False, True])
def test_text_pdf_with_medical_terms_stays_in_document_workflow(monkeypatch, mode, needs_model):
    from backend.app.files import extractor
    from backend.app.workflows import attachments as document_workflow

    monkeypatch.setenv("USE_MODEL", "1")
    heading = "Team checklist" if needs_model else "City Hospital Procurement Notice"
    excerpt = f"{heading}\nPurchase of a blood glucose meter.\nContact: orders@example.com"
    classifier_calls = []

    def fake_classifier(messages, response_model, **kwargs):
        sample = json.loads(messages[-1]["content"])["pdf_excerpt"]
        assert "[邮箱]" in sample
        assert "orders@example.com" not in sample
        classifier_calls.append(sample)
        return response_model(category="general"), None

    monkeypatch.setattr(extractor, "chat_structured", fake_classifier)
    monkeypatch.setattr(
        document_workflow, "chat", lambda *args, **kwargs: SimpleNamespace(content=heading)
    )
    session_id = _session()
    uploaded = _upload(session_id, _ordinary_pdf(excerpt), "document.pdf", mode)
    assert uploaded.status_code == 200
    response = client.post(
        f"/sessions/{session_id}/messages",
        json={
            "message": "请总结这份医院采购文件",
            "mode": mode,
            "attachment_ids": [uploaded.json()["file_id"]],
        },
    )
    assert response.status_code == 200
    data = response.json()
    assert data["task_result"]["attachment_reading"] is True
    assert data["task_result"]["citations"] == []
    assert heading in data["rendered_text"]
    assert len(classifier_calls) == int(needs_model)


@pytest.mark.parametrize(("source", "category"), [
    ("Laboratory Report\nALT 120 U/L", "lab_report"),
    ("Medication Guide\nActive ingredient: Example\nIndications: See label", "drug_label"),
    ("Discharge Summary\nChief complaint: Persistent cough", "medical"),
    ("Purchase order\nWBC 100 boxes\nALT 500 kits", "general"),
])
def test_text_pdf_rule_classifies_clear_structure_without_model(tmp_path, monkeypatch, source, category):
    from backend.app.files import extractor

    monkeypatch.setenv("USE_MODEL", "1")

    def unexpected_classifier(*args, **kwargs):
        pytest.fail("明确的 PDF 结构无需调用分类模型")

    monkeypatch.setattr(extractor, "chat_structured", unexpected_classifier)
    path = tmp_path / "document.pdf"
    path.write_bytes(_ordinary_pdf(source))
    assert extractor._pdf_content(path, extractor.ATTACHMENT_IMAGE_PROMPT)[2] == category


@pytest.mark.parametrize(("decision", "category"), [
    ("confirmed", "lab_report"),
    ("uncertain", "general"),
    ("unsupported", "general"),
    ("unavailable", "general"),
    ("offline", "general"),
])
def test_ambiguous_pdf_uses_supported_model_decisions(tmp_path, monkeypatch, decision, category):
    from backend.app.files import extractor

    monkeypatch.setenv("USE_MODEL", "0" if decision == "offline" else "1")
    calls = []

    def fake_classifier(messages, response_model, **kwargs):
        calls.append(messages)
        if decision == "unavailable":
            raise extractor.LLMError("test timeout", retryable=True)
        if decision == "uncertain":
            return response_model(category="uncertain"), None
        evidence = "ALT 120 U/L" if decision == "confirmed" else "missing evidence"
        return response_model(category="lab_report", evidence=evidence), None

    monkeypatch.setattr(extractor, "chat_structured", fake_classifier)
    path = tmp_path / "document.pdf"
    path.write_bytes(_ordinary_pdf("ALT 120 U/L"))
    assert extractor._pdf_content(path, extractor.ATTACHMENT_IMAGE_PROMPT)[2] == category
    assert len(calls) == int(decision != "offline")


def test_document_request_keeps_explicit_health_questions_in_medical_workflow():
    from backend.app.files.extractor import ExtractedDocument
    from backend.app.workflows.attachments import use_document_answer

    docs = [ExtractedDocument("1", "采购文件.pdf", "pdf", "采购文件", 1.0, category="general")]
    assert not use_document_answer("health_qa", "我咳嗽三天了，需要去医院吗？", docs)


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
    import json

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
