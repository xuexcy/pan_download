from __future__ import annotations

import asyncio
import logging
import secrets
import time
from typing import Any

from ..api import aliyun_login_api as api
from ..infra.qr import render_svg
from ..infra.settings import mask as mask_token

STATUS_PENDING = "pending"
STATUS_CONFIRMED = "confirmed"
STATUS_EXPIRED = "expired"
STATUS_FAILED = "failed"

QR_TTL = 180.0
SESSION_LIMIT = 32


def _render_qr(content: str) -> str:
    try:
        return render_svg(content)
    except Exception:  # noqa: BLE001
        return ""


class _Session:
    def __init__(self, t: str, ck: str, content: str) -> None:
        self.session_id = secrets.token_urlsafe(16)
        self.t = t
        self.ck = ck
        self.content = content
        self.created_at = time.time()
        self.status = STATUS_PENDING
        self.message = "等待扫码"
        self.refresh_token = ""
        self.nickname = ""
        self.claimed = False

    @property
    def expired(self) -> bool:
        return time.time() - self.created_at > QR_TTL

    def public(self, *, qr: bool = False) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "session_id": self.session_id,
            "status": self.status,
            "message": self.message,
            "expires_in": max(0, int(QR_TTL - (time.time() - self.created_at))),
            "masked": mask_token(self.refresh_token),
            "nickname": self.nickname,
        }
        if qr:
            payload["qr_svg"] = _render_qr(self.content)
        return payload


class AliyunQrLogin:
    def __init__(self, logger: logging.Logger | None = None, timeout: float = 10.0) -> None:
        self.logger = logger or logging.getLogger(__name__)
        self.timeout = timeout
        self._lock = asyncio.Lock()
        self._sessions: dict[str, _Session] = {}

    async def start(self) -> dict[str, Any]:
        data = await api.generate(self.timeout)
        t = str(data.get("t") or "")
        ck = str(data.get("ck") or "")
        content = str(data.get("codeContent") or "")
        if not (t and ck and content):
            raise RuntimeError(
                f"申请二维码失败：{data.get('resultCode') or '响应缺少字段'}"
            )
        sess = _Session(t, ck, content)
        async with self._lock:
            self._sessions[sess.session_id] = sess
            self._prune()
        return sess.public(qr=True)

    async def status(self, session_id: str) -> dict[str, Any] | None:
        async with self._lock:
            sess = self._sessions.get(session_id)
        if sess is None:
            return None
        if sess.status in (STATUS_CONFIRMED, STATUS_FAILED, STATUS_EXPIRED):
            return sess.public()
        if sess.expired:
            async with self._lock:
                sess.status = STATUS_EXPIRED
                sess.message = "二维码已失效，请刷新"
            return sess.public()
        await self._poll_once(sess)
        return sess.public()

    async def cancel(self, session_id: str) -> None:
        async with self._lock:
            self._sessions.pop(session_id, None)

    async def claim(self, session_id: str) -> dict[str, Any] | None:
        async with self._lock:
            sess = self._sessions.get(session_id)
            if sess is None or sess.status != STATUS_CONFIRMED or sess.claimed:
                return None
            sess.claimed = True
            token, nickname = sess.refresh_token, sess.nickname
            self._sessions.pop(session_id, None)
        return {"refresh_token": token, "nickname": nickname}

    def _prune(self) -> None:
        if len(self._sessions) <= SESSION_LIMIT:
            return
        for sid in sorted(self._sessions, key=lambda s: self._sessions[s].created_at)[
            : len(self._sessions) - SESSION_LIMIT
        ]:
            self._sessions.pop(sid, None)

    async def _poll_once(self, sess: _Session) -> None:
        try:
            data = await api.query(sess.t, sess.ck, self.timeout)
        except Exception as exc:  # noqa: BLE001
            sess.message = f"轮询失败，稍后重试：{type(exc).__name__}"
            return

        state = str(data.get("qrCodeStatus") or "").upper()
        if state == "NEW":
            sess.message = "等待扫码"
            return
        if state == "SCANED":
            sess.message = "已扫码，请在手机上确认"
            return
        if state in ("EXPIRED", "CANCELED", "CANCELLED"):
            async with self._lock:
                sess.status = STATUS_EXPIRED
                sess.message = "二维码已失效，请刷新" if state == "EXPIRED" else "手机上取消了登录"
            return
        if state != "CONFIRMED":
            sess.message = f"等待扫码（{state or '未知状态'}）"
            return

        result = api.decode_biz_ext(data.get("bizExt")).get("pds_login_result") or {}
        token = str(result.get("refreshToken") or result.get("refresh_token") or "")
        if not token:
            async with self._lock:
                sess.status = STATUS_FAILED
                sess.message = "已确认登录，但响应里没有 refresh_token"
            return
        async with self._lock:
            sess.refresh_token = token
            sess.nickname = str(result.get("nickName") or result.get("userName") or "")
            sess.status = STATUS_CONFIRMED
            sess.message = "登录成功"
        self.logger.info("阿里云盘扫码成功，昵称=%s", sess.nickname or "(未知)")
