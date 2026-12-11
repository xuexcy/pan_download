"""阿里云盘扫码登录：状态机、bizExt 解码、接口路由（全部离线，不碰真实阿里云盘）。"""

from __future__ import annotations

import base64
import json

import pytest
from fastapi.testclient import TestClient

from pandl.api import aliyun_login_api as aa
from pandl.pool import aliyun_login as al
from pandl.web.app import create_app


def make_biz_ext(payload: dict) -> str:
    """按真机响应那样包一层：GB18030 JSON → base64。"""

    text = json.dumps(payload, ensure_ascii=False)
    return base64.b64encode(text.encode("gb18030")).decode("ascii")


def test_decode_biz_ext_handles_both_shapes():
    inner = {"pds_login_result": {"refreshToken": "rt-1", "nickName": "阿薛"}}
    raw = make_biz_ext(inner)
    assert aa.decode_biz_ext(raw)["pds_login_result"]["refreshToken"] == "rt-1"
    # 有的实现会把整串先 json 编码成带引号的字符串
    assert aa.decode_biz_ext(json.dumps(raw))["pds_login_result"]["nickName"] == "阿薛"
    # 已经是 dict / 空 / 垃圾都不该抛
    assert aa.decode_biz_ext(inner)["pds_login_result"]["refreshToken"] == "rt-1"
    assert aa.decode_biz_ext("") == {}
    assert aa.decode_biz_ext("not-base64!!") == {}


class FakeFlow(al.AliyunQrLogin):
    """把网络那一层换成脚本：建码固定，轮询按 scripted 状态走。"""

    def __init__(self, states: list[dict]) -> None:
        super().__init__(timeout=0.1)
        self.states = states
        self.polls = 0

    async def start(self):  # type: ignore[override]
        sess = al._Session("t-1", "ck-1", "https://passport.aliyundrive.com/qrcodeCheck.htm?lgToken=x")
        self._sessions[sess.session_id] = sess
        return sess.public(qr=False)

    async def _poll_once(self, sess):  # type: ignore[override]
        payload = self.states[min(self.polls, len(self.states) - 1)]
        self.polls += 1
        data = payload.get("data") or {}
        state = str(data.get("qrCodeStatus") or "").upper()
        if state == "NEW":
            sess.message = "等待扫码"
        elif state == "SCANED":
            sess.message = "已扫码，请在手机上确认"
        elif state == "CONFIRMED":
            result = aa.decode_biz_ext(data.get("bizExt")).get("pds_login_result") or {}
            sess.refresh_token = str(result.get("refreshToken") or "")
            sess.nickname = str(result.get("nickName") or "")
            sess.status = al.STATUS_CONFIRMED
            sess.message = "登录成功"
        else:
            sess.status = al.STATUS_EXPIRED
            sess.message = "二维码已失效，请刷新"


@pytest.mark.asyncio
async def test_session_goes_pending_then_confirmed_and_claim_is_once():
    flow = FakeFlow([
        {"data": {"qrCodeStatus": "NEW"}},
        {"data": {"qrCodeStatus": "SCANED"}},
        {"data": {"qrCodeStatus": "CONFIRMED",
                  "bizExt": make_biz_ext({"pds_login_result": {"refreshToken": "rt-9", "nickName": "薛"}})}},
    ])
    started = await flow.start()
    sid = started["session_id"]
    assert started["status"] == "pending"

    first = await flow.status(sid)
    assert first["status"] == "pending" and first["message"] == "等待扫码"
    second = await flow.status(sid)
    assert second["message"] == "已扫码，请在手机上确认"
    third = await flow.status(sid)
    assert third["status"] == "confirmed" and third["nickname"] == "薛"
    # 确认后轮询里不能出现明文
    assert "rt-9" not in json.dumps(third, ensure_ascii=False)
    assert third["masked"] != "rt-9"

    got = await flow.claim(sid)
    assert got == {"refresh_token": "rt-9", "nickname": "薛"}
    assert await flow.claim(sid) is None  # 只能领一次
    assert await flow.status(sid) is None  # 领完之后会话就没了


@pytest.mark.asyncio
async def test_expired_qr_stops_polling():
    flow = FakeFlow([{"data": {"qrCodeStatus": "EXPIRED"}}])
    started = await flow.start()
    payload = await flow.status(started["session_id"])
    assert payload["status"] == "expired"
    assert payload["message"] == "二维码已失效，请刷新"


@pytest.mark.asyncio
async def test_tsv_session_expires_on_its_own(monkeypatch):
    flow = FakeFlow([{"data": {"qrCodeStatus": "NEW"}}])
    started = await flow.start()
    monkeypatch.setattr(al, "QR_TTL", -1.0)
    payload = await flow.status(started["session_id"])
    assert payload["status"] == "expired"


class FakeTianyiFlow:
    def __init__(self) -> None:
        self.claimed = False

    async def start(self):
        return {"session_id": "ty1", "status": "pending", "message": "等待扫码", "image": "data:image/png;base64,AA"}

    async def status(self, session_id):
        return {"session_id": session_id, "status": "confirmed", "message": "登录成功"}

    async def cancel(self, session_id):
        return None

    async def claim(self, session_id):
        return {"access_token": "at-1", "refresh_token": "rt-1", "session_key": "sk"}


def test_tianyi_scan_is_wired_and_claims_both_tokens(monkeypatch):
    from pandl.web import netdisk_login_routes as routes

    monkeypatch.setattr(routes, "TianyiQrLogin", lambda log=None: FakeTianyiFlow())
    app = create_app()
    with TestClient(app) as client:
        started = client.post("/api/netdisk/login/tianyi/start")
        assert started.status_code == 200
        body = started.json()
        assert body["session_id"] == "ty1" and body["image"].startswith("data:image/png")
        assert client.get("/api/netdisk/login/tianyi/ty1").json()["status"] == "confirmed"
        claimed = client.post("/api/netdisk/login/tianyi/ty1/claim").json()
        assert claimed["ok"] and claimed["access_token"] == "at-1" and claimed["refresh_token"] == "rt-1"


def test_routes_say_aliyun_only_and_explain_the_rest():
    app = create_app()
    flow = FakeFlow([{"data": {"qrCodeStatus": "NEW"}}])
    app.state.pandl.aliyun_login = flow
    with TestClient(app) as client:
        started = client.post("/api/netdisk/login/aliyun/start")
        assert started.status_code == 200
        sid = started.json()["session_id"]
        assert client.get(f"/api/netdisk/login/aliyun/{sid}").json()["status"] == "pending"
        assert client.get("/api/netdisk/login/aliyun/nope").status_code == 404
        assert client.delete(f"/api/netdisk/login/aliyun/{sid}").json() == {"ok": True}

        for provider in ("p115", "baidu"):
            blocked = client.post(f"/api/netdisk/login/{provider}/start")
            assert blocked.status_code == 501
            detail = blocked.json()["detail"]
            assert "扫码登录还没接" in detail and "Cookie" in detail
