"""四入口 Phase 1：文件上传与入口分派。"""

import io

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


def test_drug_rejects_pdf():
    session_id = _session()
    pdf = _upload(session_id, PDF, "a.pdf", "drug").json()["file_id"]

    response = client.post(
        f"/sessions/{session_id}/messages",
        json={"message": "", "mode": "drug", "attachment_ids": [pdf]},
    )

    assert response.status_code == 400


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
