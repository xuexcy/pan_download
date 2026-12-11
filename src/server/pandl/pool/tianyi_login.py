from __future__ import annotations

import asyncio
import base64
import logging
import secrets
import time
from typing import Any

import httpx

from ..api import tianyi_login_api as api

STATUS_PENDING = "pending"
STATUS_SCANNED = "scanned"
STATUS_CONFIRMED = "confirmed"
STATUS_EXPIRED = "expired"
STATUS_FAILED = "failed"

QR_TTL = 180.0
SESSION_LIMIT = 32


def mask(value: str) -> str:
    text = str(value or "")
    if not text:
        return ""
    if len(text) <= 8:
        return "*" * len(text)
    return f"{text[:4]}…{text[-2:]}"


class _Session:
    def __init__(self, client: httpx.AsyncClient, entry: dict[str, str], uid: dict[str, str]) -> None:
        self.session_id = secrets.token_urlsafe(16)
        self.client = client
        self.entry = entry
        self.uuid = uid["uuid"]
        self.encryuuid = uid["encryuuid"]
        self.finger = api.random_finger()
        self.created_at = time.time()
        self.status = STATUS_PENDING
        self.message = "等待扫码"
        self.image = ""
        self.session: dict[str, Any] = {}
        self.claimed = False

    @property
    def expired(self) -> bool:
        return time.time() - self.created_at > QR_TTL

    def payload(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "session_id": self.session_id,
            "status": self.status,
            "message": self.message,
            "expires_in": max(0, int(QR_TTL - (time.time() - self.created_at))),
        }
        if self.image:
            out["image"] = self.image
        if self.session:
            out["masked"] = mask(self.session.get("access_token") or "")
            out["nickname"] = self.session.get("login_name") or ""
            out["has_family"] = bool(self.session.get("family_session_key"))
        return out


class TianyiQrLogin:
    def __init__(self, logger: logging.Logger | None = None, timeout: float = 20.0) -> None:
        self.logger = logger or logging.getLogger(__name__)
        self.timeout = timeout
        self._lock = asyncio.Lock()
        self._sessions: dict[str, _Session] = {}

    async def start(self) -> dict[str, Any]:
        client = httpx.AsyncClient(follow_redirects=True, timeout=self.timeout)
        try:
            entry = await api.login_entry(client, timeout=self.timeout)
            uid = await api.qr_uuid(client, entry, api.random_finger(), timeout=self.timeout)
            blob, ctype = await api.qr_image(
                client, uid["uuid"], entry["reqId"], entry["referer"], timeout=self.timeout
            )
        except Exception:
            await client.aclose()
            raise
        sess = _Session(client, entry, uid)
        sess.image = f"data:{ctype};base64,{base64.b64encode(blob).decode()}"
        async with self._lock:
            self._sessions[sess.session_id] = sess
            self._prune()
        return sess.payload()

    async def status(self, session_id: str) -> dict[str, Any] | None:
        async with self._lock:
            sess = self._sessions.get(session_id)
        if sess is None:
            return None
        if sess.status in (STATUS_CONFIRMED, STATUS_FAILED, STATUS_EXPIRED):
            return sess.payload()
        if sess.expired:
            await self._finish(sess, STATUS_EXPIRED, "二维码已失效，请刷新")
            return sess.payload()
        await self._poll_once(sess)
        return sess.payload()

    async def claim(self, session_id: str) -> dict[str, Any] | None:
        async with self._lock:
            sess = self._sessions.get(session_id)
            if sess is None or sess.status != STATUS_CONFIRMED or sess.claimed:
                return None
            sess.claimed = True
            data = dict(sess.session)
            self._sessions.pop(session_id, None)
        await self._close(sess)
        return data

    async def cancel(self, session_id: str) -> None:
        async with self._lock:
            sess = self._sessions.pop(session_id, None)
        if sess is not None:
            await self._close(sess)

    def _prune(self) -> None:
        if len(self._sessions) <= SESSION_LIMIT:
            return
        for sid in sorted(self._sessions, key=lambda s: self._sessions[s].created_at)[
            : len(self._sessions) - SESSION_LIMIT
        ]:
            stale = self._sessions.pop(sid, None)
            if stale is not None:
                asyncio.create_task(self._close(stale))

    async def _finish(self, sess: _Session, status: str, message: str) -> None:
        async with self._lock:
            sess.status = status
            sess.message = message

    async def _poll_once(self, sess: _Session) -> None:
        state = {
            "uuid": sess.uuid,
            "encryuuid": sess.encryuuid,
            "finger": sess.finger,
            "lt": sess.entry["lt"],
            "reqId": sess.entry["reqId"],
            "paramId": sess.entry.get("paramId") or "",
            "referer": sess.entry.get("referer") or "",
        }
        try:
            out = await api.qr_state(sess.client, state, timeout=self.timeout)
        except Exception as exc:  # noqa: BLE001 - 一次轮询失败不该把会话打死
            sess.message = f"轮询失败，稍后重试：{type(exc).__name__}"
            return
        code = out["status"]
        if code == 0:
            redirect = out["redirect"]
            if not redirect:
                await self._finish(sess, STATUS_FAILED, "扫码登录失败：未返回跳转地址")
                return
            try:
                data = await api.session_by_redirect(sess.client, redirect, timeout=self.timeout)
            except Exception as exc:  # noqa: BLE001
                await self._finish(sess, STATUS_FAILED, f"换取登录会话失败：{exc}")
                return
            async with self._lock:
                sess.session = data
                sess.status = STATUS_CONFIRMED
                sess.message = "登录成功"
            return
        if code == -106:
            sess.message = "等待扫码"
            return
        if code == -11002:
            sess.message = "已扫码，请在手机上确认"
            return
        if code in (-11001, -20099):
            await self._finish(sess, STATUS_EXPIRED, "二维码已失效，请刷新")
            return
        await self._finish(sess, STATUS_FAILED, out["message"] or f"扫码状态异常（{code}）")

    async def _close(self, sess: _Session) -> None:
        try:
            await sess.client.aclose()
        except Exception:  # noqa: BLE001
            pass
