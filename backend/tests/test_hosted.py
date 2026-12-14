"""公网入口回归测试。使用临时库、虚构邀请码和进程内模型替身。"""

from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest
from fastapi.testclient import TestClient

from backend.app.api import hosted, routes
from backend.app.files import store as uploads
from backend.app.llm import client

INVITE = "test-only-invitation-1234"
ORIGIN = "https://demo.example"


@pytest.fixture
def web(tmp_path, monkeypatch):
    monkeypatch.setenv("CONSULTATION_DB_PATH", str(tmp_path / "demo.sqlite"))
    monkeypatch.setenv("UPLOAD_DB_PATH", str(tmp_path / "files.sqlite"))
    monkeypatch.setenv("UPLOAD_DIR", str(tmp_path / "uploads"))
    monkeypatch.setenv("DEMO_INVITE_CODE", INVITE)
    monkeypatch.setenv("USE_MODEL", "1")
    monkeypatch.setenv("DASHSCOPE_API_KEY", "offline-test-key")
    monkeypatch.setenv("DASHSCOPE_BASE_URL", "https://model.invalid/v1")
    monkeypatch.setenv("MODEL_REQUESTS_PER_HOUR", "2")
    monkeypatch.setattr(client, "_client", None)
    monkeypatch.setattr(client, "_structured_client", None)
    routes.reset_app()
    (tmp_path / "assets").mkdir()
    (tmp_path / "assets" / "app.js").write_text("/* demo */")
    (tmp_path / "index.html").write_text("<main>demo</main>")
    yield tmp_path
    if client._client:
        client._client.close()
    routes.reset_app()


@pytest.fixture
def app(web):
    return hosted.create_app(web)


def visitor(app):
    browser = TestClient(app, base_url=ORIGIN)
    result = browser.post("/auth/invite", json={"code": INVITE, "consent": True},
                          headers={"Origin": ORIGIN})
    assert result.status_code == 200
    assert INVITE not in result.text and "password_hash" not in result.text
    assert all(item in result.headers["set-cookie"] for item in ("Secure", "HttpOnly"))
    return browser


@pytest.mark.parametrize("key,value", [
    ("DASHSCOPE_API_KEY", ""),
    ("DEMO_INVITE_CODE", ""),
    ("DEMO_INVITE_CODE", "123456"),
    ("DEMO_INVITE_CODE", "offline-test-key"),
    ("MODEL_REQUESTS_PER_HOUR", "0"),
    ("USE_MODEL", "0"),
])
def test_bad_configuration_stops_startup(web, monkeypatch, key, value):
    monkeypatch.setenv(key, value)
    with pytest.raises((RuntimeError, ValueError)):
        hosted.create_app(web)


def test_public_surface_and_invite(app):
    b = TestClient(app, base_url=ORIGIN)
    assert b.get("/health").json() == {"status": "ok"}
    assert b.get("/").headers["cache-control"] == "no-store"
    assert b.get("/assets/app.js").status_code == 200
    for path in ("/docs", "/openapi.json", "/.env", "/auth/register", "/auth/login",
                 "/auth/forgot-password", "/me/sessions/claim"):
        assert b.post(path, json={}).status_code == 404
    for path in ("/sessions", "/sessions/a/stream", "/files"):
        assert b.post(path).status_code == 401
    assert b.get("/files/unknown").status_code == 401
    assert b.post("/auth/invite", json={"code": "wrong", "consent": True}).status_code == 403
    assert b.post("/auth/invite", json={"code": INVITE}).status_code == 403
    body = {"code": INVITE, "consent": True}
    assert b.post("/auth/invite", headers={"origin": "https://other.example"},
                  json=body).status_code == 403
    assert b.get("/auth/me").status_code == 401
    for _ in range(10):
        result = b.post("/auth/invite", json={"code": "wrong"})
    assert result.status_code == 429


def test_invited_users_cannot_share_history_or_files(app):
    a, b = visitor(app), visitor(app)
    sid = a.post("/sessions", json={}).json()["session_id"]
    path = f"/sessions/{sid}"
    assert a.get(path).status_code == 200
    assert b.get("/me/sessions").json() == []
    for suffix in ("", "/memory", "/events", "/branches"):
        assert b.get(path + suffix).status_code == 404
    for suffix in ("/messages", "/stream", "/feedback", "/branches"):
        assert b.post(path + suffix, json={}).status_code == 404
    assert b.delete(path).status_code == 404
    assert b.post("/me/sessions/claim", json={"session_id": sid}).status_code == 404
    assert a.post("/files", headers={"origin": "null"}).status_code == 403
    files = {"file": ("demo.pdf", b"%PDF-1.4 example", "application/pdf")}
    data = {"session_id": sid, "purpose": "report"}
    assert b.post("/files", data=data, files=files).status_code == 404
    fid = a.post("/files", data=data, files=files).json()["file_id"]
    url = f"/files/{fid}"
    assert a.get(url).content == b"%PDF-1.4 example"
    assert b.get(url, params={"session_id": sid}).status_code == 404
    assert b.delete(url).status_code == 404
    assert b.post("/sessions", json={"mode": "report", "attachment_ids": [fid]}).status_code == 403
    assert a.post("/auth/delete", json={"password": INVITE}).status_code == 200
    assert uploads.get_record(fid) is None
    assert a.get(path).status_code == 401
    assert b.get("/auth/me").status_code == 200
    assert b.post("/auth/logout").status_code == 200
    assert b.post("/sessions", json={}).status_code == 401


def test_budget_is_atomic_and_recovers_after_one_hour():
    now = [1.0]
    budget = client.RequestBudget(3, clock=lambda: now[0])
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(lambda _: budget.retry_after(reserve=True), range(20)))
    assert results.count(0) == 3
    with pytest.raises(client.LLMError):
        budget.before_request(None)
    now[0] += 3600
    budget.before_request(None)


def test_budget_covers_model_transport_and_blocks_new_turns(app, monkeypatch):
    browser = visitor(app)
    sid = browser.post("/sessions", json={}).json()["session_id"]
    sent = []

    def fake_send(self, request):
        sent.append(request.url.path)
        return httpx.Response(200, json={"data": []}, request=request)

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", fake_send)
    model = client.get_client().with_options(max_retries=0)
    model.models.list()
    model.models.list()
    with pytest.raises(client.APIConnectionError):
        model.models.list()
    assert len(sent) == 2
    for url in ("/sessions", f"/sessions/{sid}/stream", f"/sessions/{sid}/messages"):
        reply = browser.post(url, json={"message": "模拟演示"})
        assert reply.status_code == 429 and int(reply.headers["retry-after"]) > 0
    assert browser.get(f"/sessions/{sid}").status_code == 200
