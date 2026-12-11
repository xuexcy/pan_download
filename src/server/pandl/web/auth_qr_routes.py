"""夸克扫码登录的 HTTP 接口：申请二维码 → 轮询 → 一次性取回 Cookie。

路由挂在访问码后面；明文 Cookie 只在「确认成功 → 前端填入输入框」这一步出现，
轮询响应里只有掩码。扫码换取依赖外网夸克服务，失败时返回红字提示，不阻塞其他设置。
前端拿到 Cookie 后走既有的「保存」按钮（/api/config），与手动粘贴同一条落盘路径。
"""

from __future__ import annotations

import logging
from typing import Any

from fastapi import APIRouter, HTTPException

from ..pool.quark_login import QuarkQrLogin
from ..infra.config import Config
from ..infra import text
from .common import AppState

log = logging.getLogger(__name__)


def build(state: AppState, cfg: Config) -> APIRouter:
    router = APIRouter()
    login: QuarkQrLogin = getattr(state, "quark_login", None) or QuarkQrLogin(log)
    state.quark_login = login  # type: ignore[attr-defined]

    @router.post("/api/quark/login/qr")
    async def start_qr() -> dict[str, Any]:
        try:
            return await login.start()
        except Exception as exc:  # noqa: BLE001 - 外网/解析失败都给页面一句人话
            # httpx 的超时/连接异常 str() 可能为空，带上类型名才能定位（如 ConnectTimeout）。
            reason = str(exc).strip() or type(exc).__name__
            log.warning("申请夸克二维码失败：%s: %s", type(exc).__name__, reason)
            raise HTTPException(status_code=502, detail=text.qr_apply_failed(reason)) from exc

    @router.get("/api/quark/login/qr/{session_id}")
    async def poll_qr(session_id: str) -> dict[str, Any]:
        payload = await login.status(session_id)
        if payload is None:
            raise HTTPException(status_code=404, detail=text.QR_SESSION_GONE)
        return payload

    @router.delete("/api/quark/login/qr/{session_id}")
    async def cancel_qr(session_id: str) -> dict[str, Any]:
        """关闭弹窗时取消会话；没确认的一次性会话直接作废，确认后未领取的 Cookie 也一并丢掉。"""
        await login.cancel(session_id)
        return {"ok": True}

    @router.post("/api/quark/login/cookie/{session_id}")
    async def claim_qr_cookie(session_id: str) -> dict[str, Any]:
        """扫码确认后一次性取出明文 Cookie，交给弹窗的输入框（和普通手动粘贴同一条保存路径）。"""
        cookie = await login.claim(session_id)
        if not cookie:
            raise HTTPException(status_code=400, detail=text.QR_NOT_CLAIMED)
        return {"ok": True, "cookie": cookie}

    return router
