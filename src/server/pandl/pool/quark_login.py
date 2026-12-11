from __future__ import annotations

import asyncio
import logging
import secrets
import time
from typing import Any

from ..api import quark_login_api as api
from ..infra.qr import render_svg
from ..infra.settings import mask as mask_cookie

STATUS_PENDING = "pending"
STATUS_CONFIRMED = "confirmed"
STATUS_EXPIRED = "expired"
STATUS_FAILED = "failed"

QR_TTL = 180.0
SESSION_LIMIT = 32


def render_qr_svg(content: str, scale: int = 5) -> str:
    return render_svg(content, scale)


async def validate_cookie(cookie: str, timeout: float = 10.0) -> dict[str, Any]:
    if not cookie.strip():
        return {"ok": False, "message": "Cookie 为空"}
    try:
        facts = await api.check_cookie(cookie, timeout)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "message": f"校验请求失败: {exc}"}
    if facts["status"] == 200 and facts["status_field"] in (200, 0) and facts["code"] in (0, None):
        return {"ok": True, "message": "Cookie 有效"}
    return {
        "ok": False,
        "message": f"Cookie 无效：{facts['message'] or facts['code'] or facts['status']}",
    }


async def warm_cookie(cookie: str, timeout: float = 10.0) -> str:
    return await api.warm_cookie(cookie, timeout)


class _Session:
    def __init__(self, token: str) -> None:
        self.session_id = secrets.token_urlsafe(16)
        self.token = token
        self.content = api.build_scan_content(token)
        self.created_at = time.time()
        self.status = STATUS_PENDING
        self.message = "等待扫码"
        self.cookie = ""
        self.nickname = ""
        self.claimed = False

    @property
    def expired(self) -> bool:
        return time.time() - self.created_at > QR_TTL

    def public(self, *, qr: bool = False) -> dict[str, Any]:
        data: dict[str, Any] = {
            "session_id": self.session_id,
            "status": self.status,
            "message": self.message,
            "scan_url": self.content,
            "expires_in": max(0, int(QR_TTL - (time.time() - self.created_at))),
            "cookie_masked": mask_cookie(self.cookie),
            "nickname": self.nickname,
            "claimed": self.claimed,
        }
        if qr:
            data["qr_svg"] = render_qr_svg(self.content)
        return data


class QuarkQrLogin:
    def __init__(self, logger: logging.Logger | None = None, timeout: float = 10.0) -> None:
        self.logger = logger or logging.getLogger(__name__)
        self.timeout = timeout
        self._sessions: dict[str, _Session] = {}
        self._lock = asyncio.Lock()

    async def start(self) -> dict[str, Any]:
        token = await self._fetch_token()
        sess = _Session(token)
        async with self._lock:
            self._gc_locked()
            self._sessions[sess.session_id] = sess
        self.logger.info("夸克扫码：已生成二维码 session=%s", sess.session_id)
        return sess.public(qr=True)

    async def status(self, session_id: str) -> dict[str, Any] | None:
        async with self._lock:
            sess = self._sessions.get(session_id)
        if sess is None:
            return None
        if sess.status in (STATUS_CONFIRMED, STATUS_FAILED):
            return sess.public()
        if sess.expired:
            async with self._lock:
                sess.status = STATUS_EXPIRED
                sess.message = "二维码已过期，请刷新"
            return sess.public()
        await self._poll_once(sess)
        return sess.public()

    async def claim(self, session_id: str) -> str:
        async with self._lock:
            sess = self._sessions.get(session_id)
            if sess is None or sess.status != STATUS_CONFIRMED or sess.claimed:
                return ""
            sess.claimed = True
            return sess.cookie

    async def cancel(self, session_id: str) -> None:
        async with self._lock:
            self._sessions.pop(session_id, None)

    def _gc_locked(self) -> None:
        now = time.time()
        for sid in [s for s, v in self._sessions.items() if now - v.created_at > QR_TTL * 4]:
            self._sessions.pop(sid, None)
        if len(self._sessions) > SESSION_LIMIT:
            for sid, _ in sorted(self._sessions.items(), key=lambda kv: kv[1].created_at)[
                : len(self._sessions) - SESSION_LIMIT
            ]:
                self._sessions.pop(sid, None)

    async def _fetch_token(self) -> str:
        return await api.create_token(self.timeout)

    async def _poll_once(self, sess: _Session) -> None:
        try:
            payload = await api.poll_ticket(sess.token, self.timeout)
        except Exception as exc:  # noqa: BLE001
            sess.message = f"轮询失败，稍后重试：{exc}"
            return

        status = payload.get("status")
        if status == api.RESP_WAITING:
            sess.message = "等待扫码"
            return
        if status in api.RESP_EXPIRED:
            async with self._lock:
                sess.status = STATUS_EXPIRED
                sess.message = "二维码已失效，请刷新"
            return
        if status != api.RESP_OK:
            sess.message = f"等待确认（{payload.get('message') or status}）"
            return
        ticket = str(((payload.get("data") or {}).get("members") or {}).get("service_ticket") or "")
        if not ticket:
            async with self._lock:
                sess.status = STATUS_FAILED
                sess.message = "已确认登录但没拿到 service_ticket"
            return

        sess.message = "已确认，正在换取 Cookie"
        cookie, nickname = await self._exchange_ticket(ticket)
        if not cookie:
            async with self._lock:
                sess.status = STATUS_FAILED
                sess.message = "换取 Cookie 失败，请重新扫码"
            return
        info = await validate_cookie(cookie, self.timeout)
        if not info.get("ok"):
            async with self._lock:
                sess.status = STATUS_FAILED
                sess.message = f"Cookie 校验不通过：{info.get('message')}"
            return
        async with self._lock:
            sess.cookie = cookie
            sess.nickname = nickname
            sess.status = STATUS_CONFIRMED
            sess.message = "登录成功"
        self.logger.info("夸克扫码成功，昵称=%s", nickname or "(未知)")

    async def _exchange_ticket(self, ticket: str) -> tuple[str, str]:
        cookie, nickname = await api.exchange_ticket(ticket, self.timeout)
        if not cookie:
            return "", ""
        return await warm_cookie(cookie, self.timeout), nickname
