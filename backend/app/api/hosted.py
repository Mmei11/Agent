"""Render 单容器入口。只向持有邀请的访客开放临时工作区，沿用本地问诊 API。"""

import os
import secrets
import uuid
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, SecretStr
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import MutableHeaders

from backend.app.accounts import security, store
from backend.app.api import accounts, routes
from backend.app.api.limits import BodySizeLimitMiddleware
from backend.app.api.ratelimit import RateLimiter
from backend.app.llm import client


class InviteRequest(BaseModel):
    code: SecretStr
    consent: bool = False


class HostedMiddleware:
    """跨站写入保护及响应头。直接转发 ASGI 消息，保持 SSE 流式发送。"""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        request = Request(scope)
        if request.method not in {"GET", "HEAD"}:
            origin = request.headers.get("origin")
            if (origin and origin != "https://" + request.headers.get("host", "")) or (
                request.headers.get("sec-fetch-site") == "cross-site"
            ):
                return await JSONResponse({"detail": "请求来源不匹配"}, 403)(scope, receive, send)

        async def headers_send(message):
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                headers["X-Robots-Tag"] = "noindex, nofollow"
                headers["X-Content-Type-Options"] = "nosniff"
                headers["Referrer-Policy"] = "no-referrer"
                headers["Content-Security-Policy"] = (
                    "frame-ancestors 'none'; base-uri 'none'; object-src 'none'; "
                    "script-src 'self'; connect-src 'self'; img-src 'self' data: blob:"
                )
                if not scope["path"].startswith("/assets/"):
                    headers["Cache-Control"] = "no-store"
            await send(message)

        await self.app(scope, receive, headers_send)


class PrivateAPI:
    """先认证再读请求体。仅转发前端需要的路由，关闭注册、找回密码和游客认领。"""

    def __init__(self, budget: client.RequestBudget):
        self.budget = budget

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await send({"type": "websocket.close"})
        path = scope["path"].rstrip("/")
        if path == "/me/sessions/claim" or not (
            path in {"/auth/me", "/auth/logout", "/auth/export", "/auth/delete",
                     "/me/sessions", "/sessions", "/files"}
            or path.startswith(("/sessions/", "/files/", "/me/sessions/"))
        ):
            raise HTTPException(404)
        request = Request(scope)
        user = await run_in_threadpool(accounts.current_user, request)
        request.state.hosted_user = user
        if path.startswith("/sessions/"):
            session_id = path.split("/", 3)[2]
            if not await run_in_threadpool(store.user_owns_session, session_id, user["id"]):
                raise HTTPException(404, detail="会话不存在")
        if request.method == "POST" and (
            path == "/sessions" or path.endswith(("/messages", "/stream"))
        ):
            retry = self.budget.retry_after()
            if retry:
                raise HTTPException(
                    429, detail="演示模型额度已用完，请稍后再试",
                    headers={"Retry-After": str(retry)},
                )
        await routes.app(scope, receive, send)


def create_app(web_dir: Path = Path("/app/web")) -> FastAPI:
    key = os.getenv("DASHSCOPE_API_KEY", "").strip()
    invite = os.getenv("DEMO_INVITE_CODE", "").strip()
    if not key or os.getenv("USE_MODEL") != "1":
        raise RuntimeError("请配置 DASHSCOPE_API_KEY 并启用 USE_MODEL=1")
    if len(invite) < 16 or invite == key:
        raise RuntimeError("请设置独立的 DEMO_INVITE_CODE，至少 16 个字符")
    if not (web_dir / "index.html").is_file():
        raise RuntimeError("缺少前端构建产物")
    budget = client.RequestBudget(int(os.getenv("MODEL_REQUESTS_PER_HOUR", "60")))
    client.configure_hosted_client(key, budget)
    attempts = RateLimiter("invite", capacity=10, refill_rate=10 / 60)
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(BodySizeLimitMiddleware)
    app.add_middleware(HostedMiddleware)

    @app.get("/health")
    def health():
        return {"status": "ok"}

    @app.get("/")
    def index():
        return FileResponse(web_dir / "index.html")

    @app.get("/favicon.svg")
    def icon():
        return FileResponse(web_dir / "favicon.svg")

    @app.post("/auth/invite")
    def enter(req: InviteRequest, request: Request, response: Response):
        if not attempts.check("global").allowed:
            raise HTTPException(429, detail="访问过于频繁，请稍后再试")
        if not secrets.compare_digest(req.code.get_secret_value().strip().encode(), invite.encode()):
            raise HTTPException(403, detail="邀请码不正确")
        if not req.consent:
            raise HTTPException(403, detail="请先阅读并同意隐私说明")
        # 每次进入都分配独立身份。同一邀请码无法重新登录他人的工作区。
        user = store.create_user(
            email=f"{uuid.uuid4().hex}@guest.invalid",
            display_name="访客",
            password_hash=security.hash_password(invite),
            consent_version=accounts.PRIVACY_VERSION,
        )
        return accounts.open_session(user, request, response, secure=True)

    app.mount("/assets", StaticFiles(directory=web_dir / "assets"))
    app.mount("/", PrivateAPI(budget))
    return app
