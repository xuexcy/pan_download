"""夸克扫码登录：状态机、一次性 Cookie、接口路由（全部离线，不碰真实夸克）。"""

from __future__ import annotations

from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from pandl.api import quark_login_api as qa
from pandl.pool import quark_login as ql
from pandl.infra.config import Config, DriveConf
from pandl.web import auth_qr_routes
from pandl.web.app import create_app


def test_build_scan_content_and_qr_svg():
    content = qa.build_scan_content("tok-123")
    assert "https://su.quark.cn/4_eMHBJ" in content
    assert "token=tok-123" in content
    assert "client_id=532" in content
    svg = ql.render_qr_svg(content)
    if svg:  # segno 是可选依赖，装了才有 SVG
        assert "viewBox=" in svg
        assert "<svg" in svg


def test_cookie_helpers_prefer_login_cookies_and_drop_up_ones():
    pairs = qa.cookie_pairs("_UP_X=a; __puus=u; k=k; __pus=p; vcode=v")
    joined = qa.join_cookie_pairs(pairs)
    assert joined.index("__pus=") < joined.index("k=")
    assert "_UP_X" not in joined

    class Cookie:
        def __init__(self, name: str, value: str, domain: str) -> None:
            self.name, self.value, self.domain = name, value, domain

    class Jar:
        def __init__(self) -> None:
            self.jar = [
                Cookie("__pus", "p", ".quark.cn"),
                Cookie("_UP_TRACK", "x", ".quark.cn"),
                Cookie("third", "t", ".example.com"),
            ]

    class Client:
        cookies = Jar()

    assert qa.jar_cookies(Client()) == {"__pus": "p"}  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_quark_login_happy_path_claim_once(monkeypatch):
    """轮询：等待 → 确认 → 兑换 Cookie → 校验 → 只能领一次；轮询里不出明文。"""
    login = ql.QuarkQrLogin(timeout=0.1)
    polls = iter([
        {"status": 50004001},
        {"status": 2000000, "data": {"members": {"service_ticket": "tkt-1"}}},
    ])

    async def fake_token(self) -> str:
        return "tok-1"

    async def fake_poll(self, url: str, *, params: dict[str, Any]) -> httpx.Response:
        return httpx.Response(200, json=next(polls))

    async def fake_exchange(ticket: str) -> tuple[str, str]:
        assert ticket == "tkt-1"
        return "__pus=p; __puus=u", "小王"

    async def fake_validate(cookie: str, timeout: float) -> dict[str, Any]:
        assert cookie == "__pus=p; __puus=u"
        return {"ok": True, "message": "Cookie 有效"}

    class FakeClient:
        def __init__(self, **kwargs: Any) -> None:
            pass

        async def __aenter__(self) -> "FakeClient":
            return self

        async def __aexit__(self, *args: Any) -> None:
            return None

        async def get(self, url: str, *, params: dict[str, Any] | None = None) -> httpx.Response:
            return await fake_poll(self, url, params=params or {})

    monkeypatch.setattr(qa.httpx, "AsyncClient", FakeClient)
    monkeypatch.setattr(ql.QuarkQrLogin, "_fetch_token", fake_token)
    monkeypatch.setattr(ql, "validate_cookie", fake_validate)
    monkeypatch.setattr(login, "_exchange_ticket", fake_exchange)

    start = await login.start()
    sid = start["session_id"]
    assert start["status"] == ql.STATUS_PENDING
    assert start["qr_svg"] == ql.render_qr_svg(start["scan_url"])
    assert start["cookie_masked"] or start["cookie_masked"] == ""

    pending = await login.status(sid)
    assert pending["status"] == ql.STATUS_PENDING
    assert pending["cookie_masked"] == ""

    confirmed = await login.status(sid)
    assert confirmed["status"] == ql.STATUS_CONFIRMED
    assert confirmed["cookie_masked"] != ""
    assert "p" not in confirmed  # 明文不在轮询响应里

    assert await login.claim(sid) == "__pus=p; __puus=u"
    assert await login.claim(sid) == ""

    await login.cancel(sid)
    assert await login.status(sid) is None


@pytest.mark.asyncio
async def test_poll_expired_and_failed_states(monkeypatch):
    login = ql.QuarkQrLogin()
    payload = iter([
        {"status": 50004002},
        {"status": 2000000, "data": {"members": {}}},
    ])

    async def fake_poll(self, url: str, *, params: dict[str, Any] | None = None) -> httpx.Response:
        return httpx.Response(200, json=next(payload))

    class FakeClient:
        def __init__(self, **kwargs: Any) -> None:
            pass

        async def __aenter__(self) -> "FakeClient":
            return self

        async def __aexit__(self, *args: Any) -> None:
            return None

        async def get(self, url: str, *, params: dict[str, Any] | None = None) -> httpx.Response:
            return await fake_poll(self, url, params=params)

    async def fake_token(self) -> str:
        return "tok"

    monkeypatch.setattr(ql.QuarkQrLogin, "_fetch_token", fake_token)
    monkeypatch.setattr(qa.httpx, "AsyncClient", FakeClient)
    sess = await login.start()
    sid = sess["session_id"]
    expired = await login.status(sid)
    assert expired["status"] == ql.STATUS_EXPIRED
    failed = await login.status(sid)
    assert failed["status"] == ql.STATUS_FAILED
    assert await login.claim(sid) == ""


def test_qr_routes_claim_and_cancel(tmp_path, monkeypatch):
    cfg = Config(openlist_base_url="http://127.0.0.1:1", openlist_token="t", db_path=tmp_path / "pool.db")
    cfg.drives = {"q": DriveConf(key="q", mount="/夸克", provider="quark")}

    class FakeLogin:
        def __init__(self) -> None:
            self.cancelled: list[str] = []
            self.claimed: list[str] = []
            self.cookie = "__pus=p; __puus=u"

        async def start(self) -> dict[str, Any]:
            return {"session_id": "s1", "status": "pending", "qr_svg": "", "scan_url": "https://su.quark.cn/x"}

        async def status(self, session_id: str) -> dict[str, Any] | None:
            if session_id != "s1":
                return None
            return {"session_id": session_id, "status": "confirmed", "cookie_masked": "***"}

        async def claim(self, session_id: str) -> str:
            if session_id != "s1" or self.claimed:
                return ""
            self.claimed.append(session_id)
            return self.cookie

        async def cancel(self, session_id: str) -> None:
            self.cancelled.append(session_id)

    fake = FakeLogin()
    # build() 在 create_app 时构造路由闭包，所以必须在建 app 之前注入
    monkeypatch.setattr(auth_qr_routes, "QuarkQrLogin", lambda *a, **kw: fake)
    client = TestClient(create_app(cfg))
    started = client.post("/api/quark/login/qr")
    assert started.status_code == 200
    assert started.json()["session_id"] == "s1"
    assert client.get("/api/quark/login/qr/s1").json()["status"] == "confirmed"
    assert client.get("/api/quark/login/qr/unknown").status_code == 404
    claimed = client.post("/api/quark/login/cookie/s1")
    assert claimed.status_code == 200
    assert claimed.json()["cookie"] == fake.cookie
    assert client.post("/api/quark/login/cookie/s1").status_code == 400
    assert client.delete("/api/quark/login/qr/s1").json() == {"ok": True}
    assert fake.cancelled == ["s1"]


def test_drives_page_has_qr_ui_and_manual_cookie():
    from pathlib import Path

    html = (Path(__file__).resolve().parents[1] / "src" / "web" / "drives.html").read_text(encoding="utf-8")
    # 轮询响应不带 qr_svg；渲染时不能覆盖已显示的二维码，否则首次轮询（~1.2s）就把图擦掉
    assert "if (data.qr_svg) el(ids.image).innerHTML = data.qr_svg;" in html
    assert 'el(ids.image).innerHTML = data.qr_svg || ""' not in html
    for marker in (
        "id=\"cookie-qr-start\"",
        "id=\"acct-qr-btn\"",
        "/api/quark/login/qr",
        "id=\"cookie-text\"",
        "id=\"acct-cookie\"",
    ):
        assert marker in html, marker
