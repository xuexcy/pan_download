from __future__ import annotations

import asyncio
import logging
import secrets
import time
from typing import Any

import httpx

from ..api import yiyun_login_api as api
from ..infra import qr

STATUS_PENDING = "pending"
STATUS_SCANNED = "scanned"
STATUS_CONFIRMED = "confirmed"
STATUS_EXPIRED = "expired"
STATUS_CANCELLED = "cancelled"
STATUS_FAILED = "failed"

QR_TTL = 300.0
SESSION_LIMIT = 32


def mask(value: str) -> str:
    text = str(value or "")
    if not text:
        return ""
    if len(text) <= 8:
        return "*" * len(text)
    return f"{text[:4]}…{text[-2:]}"


class _Session:
    def __init__(self, client: httpx.AsyncClient, ticket: api.QrTicket) -> None:
        self.session_id = secrets.token_urlsafe(16)
        self.client = client
        self.ticket = ticket
        self.created_at = time.time()
        self.status = STATUS_PENDING
        self.message = "等待扫码"
        self.result: dict[str, str] = {}
        self.claimed = False

    @property
    def expired(self) -> bool:
        return time.time() - self.created_at > QR_TTL

    def image(self) -> str:
        return qr.data_uri(self.ticket.content, scale=5)

    def payload(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "session_id": self.session_id,
            "status": self.status,
            "message": self.message,
            "expires_in": max(0, int(QR_TTL - (time.time() - self.created_at))),
            "content": self.ticket.content,
        }
        image = self.image()
        if image:
            out["image"] = image
        if self.result:
            out["masked"] = mask(self.result.get("account") or "")
        return out


class YiyunQrLogin:
    def __init__(self, logger: logging.Logger | None = None, timeout: float = 20.0) -> None:
        self.logger = logger or logging.getLogger(__name__)
        self.timeout = timeout
        self._lock = asyncio.Lock()
        self._sessions: dict[str, _Session] = {}

    async def start(self) -> dict[str, Any]:
        client = httpx.AsyncClient(follow_redirects=True, timeout=self.timeout)
        try:
            ticket = await api.start_qr(client)
        except Exception:
            await client.aclose()
            raise
        sess = _Session(client, ticket)
        async with self._lock:
            self._sessions[sess.session_id] = sess
            self._prune()
        return sess.payload()

    async def status(self, session_id: str) -> dict[str, Any] | None:
        async with self._lock:
            sess = self._sessions.get(session_id)
        if sess is None:
            return None
        if sess.status in (STATUS_CONFIRMED, STATUS_FAILED, STATUS_EXPIRED, STATUS_CANCELLED):
            return sess.payload()
        if sess.expired:
            await self._finish(sess, STATUS_EXPIRED, "二维码已失效，请刷新")
            return sess.payload()
        await self._poll(sess)
        return sess.payload()

    async def claim(self, session_id: str) -> dict[str, Any] | None:
        async with self._lock:
            sess = self._sessions.get(session_id)
            if sess is None or sess.status != STATUS_CONFIRMED or sess.claimed:
                return None
            sess.claimed = True
            data = dict(sess.result)
            self._sessions.pop(session_id, None)
        await self._close(sess)
        return data

    async def cancel(self, session_id: str) -> None:
        async with self._lock:
            sess = self._sessions.pop(session_id, None)
        if sess is not None:
            await self._close(sess)

    async def _poll(self, sess: _Session) -> None:
        try:
            state, payload = await api.poll_qr(sess.client, sess.ticket)
        except api.YiyunLoginError as exc:
            self.logger.warning("移动云盘扫码轮询失败：%s", exc)
            sess.message = str(exc)
            if exc.code in (api.CODE_EXPIRED, api.CODE_CANCELLED):
                await self._finish(sess, STATUS_EXPIRED, "二维码已失效，请刷新")
            return
        if state == "waiting":
            sess.message = "等待扫码"
            return
        if state == "scanned":
            sess.status = STATUS_SCANNED
            sess.message = "已扫码，请在手机上确认"
            return
        if state == "expired":
            await self._finish(sess, STATUS_EXPIRED, "二维码已失效，请刷新")
            return
        if state == "cancelled":
            await self._finish(sess, STATUS_CANCELLED, "你取消了这次登录")
            return
        try:
            result = api.parse_login(payload)
        except api.YiyunLoginError as exc:
            await self._finish(sess, STATUS_FAILED, str(exc))
            return
        sess.result = result
        sess.status = STATUS_CONFIRMED
        sess.message = f"已登录：{mask(result['account'])}"

    async def _finish(self, sess: _Session, status: str, message: str) -> None:
        sess.status = status
        sess.message = message
        await self._close(sess)

    async def _close(self, sess: _Session) -> None:
        try:
            await sess.client.aclose()
        except Exception:
            pass

    def _prune(self) -> None:
        if len(self._sessions) <= SESSION_LIMIT:
            return
        stale = sorted(self._sessions.values(), key=lambda item: item.created_at)
        for sess in stale[: max(0, len(self._sessions) - SESSION_LIMIT)]:
            self._sessions.pop(sess.session_id, None)
