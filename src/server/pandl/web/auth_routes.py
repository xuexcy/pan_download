
import time
from typing import Any

from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import JSONResponse

from ..infra import auth, text
from ..infra.config import Config
from .common import AppState, issue_cookie


def build(state: AppState, cfg: Config, throttle: auth.Throttle) -> APIRouter:
    router = APIRouter()

    @router.get("/api/auth/state")
    async def auth_state(request: Request) -> dict[str, Any]:
        enabled = bool(state.cfg.access_code_hash)
        return {
            "enabled": enabled,
            "authenticated": (not enabled)
            or auth.valid(state.cfg.access_secret, request.cookies.get(auth.COOKIE_NAME)),
            "session_days": state.cfg.access_session_days,
        }

    @router.post("/api/auth/login")
    async def auth_login(body: dict[str, Any], request: Request) -> Response:
        cfg = state.cfg
        if not cfg.access_code_hash:
            return JSONResponse({"ok": True, "enabled": False})
        who = request.client.host if request.client else "?"
        wait = throttle.blocked(who)
        if wait > 0:
            raise HTTPException(status_code=429, detail=f"访问码错太多次了，{int(wait) + 1} 秒后再试")
        if not auth.verify_code(str(body.get("code") or "").strip(), cfg.access_code_hash):
            throttle.fail(who)
            raise HTTPException(status_code=401, detail=text.ACCESS_BAD)
        throttle.reset(who)
        state.store.event("info", f"访问码登录成功（{who}）")
        return issue_cookie(JSONResponse({"ok": True, "session_days": cfg.access_session_days}), cfg)

    @router.post("/api/auth/logout")
    async def auth_logout() -> Response:
        response = JSONResponse({"ok": True})
        response.delete_cookie(auth.COOKIE_NAME, path="/")
        return response

    @router.post("/api/auth/verify")
    async def auth_verify(body: dict[str, Any]) -> dict[str, Any]:
        """「测试」按钮用：只回答这个访问码对不对，不发 cookie、不计入限流。

        结果里带 checked_at（精确到秒）：设置页要把「什么时候测的」写出来。
        """
        checked_at = time.strftime("%Y-%m-%d %H:%M:%S")
        cfg = state.cfg
        if not cfg.access_code_hash:
            return {"level": "yellow", "ok": True, "message": text.ACCESS_NOT_SET, "checked_at": checked_at}
        code = str(body.get("code") or "").strip()
        if not code:
            return {"level": "yellow", "ok": True, "message": text.ACCESS_EMPTY, "checked_at": checked_at}
        if auth.verify_code(code, cfg.access_code_hash):
            return {"level": "green", "ok": True, "message": text.ACCESS_OK, "checked_at": checked_at}
        return {"level": "red", "ok": True, "message": text.ACCESS_BAD, "checked_at": checked_at}

    
    return router
