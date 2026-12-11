"""天翼云盘（189）直连：会话换取、签名、目录解析、302 换链、账号层与流水线分支。"""

from __future__ import annotations

import hashlib
import hmac
import json
from email.utils import formatdate
from urllib.parse import parse_qs

import httpx
import pytest

from pandl.api import providers
from pandl.api.tianyi_api import (
    TianyiAuthError,
    TianyiClient,
    TianyiError,
    parse_file_list,
    _signature,
)
from pandl.api.aria2_api import Aria2Client
from pandl.infra.config import Aria2Conf, Config, DriveConf
from pandl.infra.db import Store
from pandl.pool import pipeline
from pandl.pool.pipeline import VIA_TIANYI, Worker
from pandl.pool.tianyi_account import TianyiAccount

from test_links import FakeOpenListSigned
from test_pipeline import FakeAria2


class FakeTianyi:
    """假装天翼云盘：我的文件/我的图片/示例图片/1.jpg，换链给一条中转地址，再 302 到 CDN。"""

    def __init__(self, *, session_ok: bool = True, empty: bool = False):
        self.session_ok = session_ok
        self.empty = empty
        self.app_ids: list[str] = []
        self.signed: list[str] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        query = parse_qs(request.url.query.decode())
        if path == "/getSessionForPC.action":
            self.app_ids.append((query.get("appId") or [""])[0])
            if not self.session_ok:
                return httpx.Response(
                    400,
                    json={
                        "res_code": "UserInvalidOpenToken",
                        "res_message": "error in login get unifyAccountInfo is null",
                    },
                )
            return httpx.Response(
                200,
                json={
                    "res_code": 0,
                    "res_message": "成功",
                    "sessionKey": "sk-1",
                    "sessionSecret": "ss-1",
                    "familySessionKey": "fk-1",
                    "familySessionSecret": "fs-1",
                },
            )
        if path == "/listFiles.action":
            self.signed.append(request.headers.get("Signature", ""))
            if not request.headers.get("SessionKey"):
                return httpx.Response(400, json={"errorCode": "InvalidSessionKey"})
            folder = (query.get("folderId") or ["-11"])[0]
            if self.empty:
                return httpx.Response(200, json={"res_code": 0, "fileListAO": {"count": 0}})
            if folder == "-11":
                return httpx.Response(
                    200,
                    json={
                        "res_code": 0,
                        "fileListAO": {
                            "count": 1,
                            "fileList": [],
                            "folderList": [{"id": -12, "name": "我的图片", "parentId": -11}],
                        },
                    },
                )
            if folder == "-12":
                return httpx.Response(
                    200,
                    json={
                        "res_code": 0,
                        "fileListAO": {
                            "count": 1,
                            "fileList": [],
                            "folderList": [{"id": -13, "name": "示例图片", "parentId": -12}],
                        },
                    },
                )
            if folder == "-13":
                return httpx.Response(
                    200,
                    json={
                        "res_code": 0,
                        "fileListAO": {
                            "count": 1,
                            "fileList": [{"id": "f1", "name": "1.jpg", "size": 4231}],
                            "folderList": [],
                        },
                    },
                )
            return httpx.Response(200, json={"res_code": 0, "fileListAO": {"count": 0}})
        if path == "/getFileDownloadUrl.action":
            return httpx.Response(
                200,
                json={
                    "res_code": 0,
                    "fileDownloadUrl": "https://api.cloud.189.cn/down/f1",
                },
            )
        if request.url.host == "api.cloud.189.cn" and path == "/down/f1":
            return httpx.Response(
                302, headers={"Location": "https://media.example.ctyunxs.cn/1.jpg"}
            )
        if request.url.host == "media.example.ctyunxs.cn":
            return httpx.Response(200, content=b"jpg")
        if path == "/api/oauth2/refreshToken.do":
            return httpx.Response(
                200, json={"result": 0, "accessToken": "AT-2", "refreshToken": "RT-2"}
            )
        return httpx.Response(404, json={"errorCode": "NotFound"})


def make_client(fake: FakeTianyi, **over) -> TianyiClient:
    return TianyiClient(
        over.pop("access_token", "AT-0"),
        over.pop("refresh_token", "RT-0"),
        timeout=5.0,
        transport=httpx.MockTransport(fake.handler),
        **over,
    )


@pytest.mark.asyncio
async def test_session_exchange_sends_the_app_id():
    fake = FakeTianyi()
    client = make_client(fake)
    try:
        await client.ensure_session()
    finally:
        await client.aclose()
    assert fake.app_ids == ["8025431004"]
    assert client.session_key == "sk-1"
    assert client.session_secret == "ss-1"


@pytest.mark.asyncio
async def test_session_without_app_id_is_reported_clearly():
    fake = FakeTianyi(session_ok=False)
    client = make_client(fake)
    try:
        with pytest.raises(TianyiAuthError) as err:
            await client.ensure_session()
    finally:
        await client.aclose()
    assert err.value.code == "SESSION"
    assert "unifyAccountInfo" in str(err.value)


def test_list_files_parses_file_list_ao():
    payload = {
        "res_code": 0,
        "fileListAO": {
            "count": 2,
            "fileList": [{"id": "f1", "name": "a.jpg", "size": 10}],
            "folderList": [{"id": -12, "name": "我的图片"}],
        },
    }
    parsed = parse_file_list(json.dumps(payload))
    assert parsed["count"] == 2
    assert [item["name"] for item in parsed["files"]] == ["a.jpg", "我的图片"]
    assert parsed["files"][1]["dir"] is True
    assert parsed["files"][0]["dir"] is False
    assert parsed["files"][0]["size"] == 10


@pytest.mark.asyncio
async def test_download_url_follows_the_redirect_to_the_cdn():
    fake = FakeTianyi()
    client = make_client(fake, session_key="sk-1", session_secret="ss-1")
    try:
        url = await client.download_url("f1")
    finally:
        await client.aclose()
    assert url == "https://media.example.ctyunxs.cn/1.jpg"


def test_signature_is_uppercase_hmac_sha1():
    date = formatdate(usegmt=True)
    expected = hmac.new(
        b"ss", f"SessionKey=sk&Operate=GET&RequestURI=/x.action&Date={date}".encode(), hashlib.sha1
    ).hexdigest().upper()
    assert _signature("sk", "ss", "GET", "/x.action", date) == expected


@pytest.mark.asyncio
async def test_account_resolves_nested_path_and_acquires():
    fake = FakeTianyi()
    account = TianyiAccount.open(
        "tianyi", "AT-0", "RT-0", transport=httpx.MockTransport(fake.handler)
    )
    try:
        url, header, size = await account.acquire("我的图片/示例图片/1.jpg", mount="/天翼")
    finally:
        await account.aclose()
    assert url == "https://media.example.ctyunxs.cn/1.jpg"
    assert header == {}
    assert size == 4231


@pytest.mark.asyncio
async def test_account_reports_a_missing_file():
    fake = FakeTianyi()
    account = TianyiAccount.open(
        "tianyi", "AT-0", "RT-0", transport=httpx.MockTransport(fake.handler)
    )
    try:
        with pytest.raises(TianyiError) as err:
            await account.acquire("没有这个.mkv", mount="/天翼")
    finally:
        await account.aclose()
    assert "找不到" in str(err.value)


def _config(tmp_path, *, direct: bool = True) -> Config:
    db_path = tmp_path / "pool.db"
    return Config(
        openlist_base_url="http://ol.local:5255",
        openlist_token="t",
        db_path=db_path,
        poll_interval=999.0,
        max_attempts=3,
        retry_backoff=0.0,
        default_aria2="飞牛",
        aria2={"飞牛": Aria2Conf(name="飞牛", rpc_url="http://aria2.local:6800/jsonrpc")},
        drives={
            "tianyi": DriveConf(
                key="tianyi", mount="/天翼", provider="tianyi", direct=direct, access_token="AT-0"
            )
        },
    )


@pytest.mark.asyncio
async def test_pipeline_uses_the_tianyi_direct_link(tmp_path):
    store = Store(tmp_path / "pool.db")
    job_id = store.create_job(drive="tianyi", mount="/天翼", subpath="我的图片", name="天翼测试")
    store.add_entries(job_id, [("我的图片/示例图片/1.jpg", "1.jpg", 4231)])
    cfg = _config(tmp_path)
    fake = FakeTianyi()
    account = TianyiAccount.open(
        "tianyi", "AT-0", "RT-0", transport=httpx.MockTransport(fake.handler)
    )
    aria2 = Aria2Client("http://aria2.local:6800/jsonrpc", "", 5.0, transport=httpx.MockTransport(FakeAria2().handler))
    worker = Worker(
        cfg,
        store,
        FakeOpenListSigned(),
        {"飞牛": aria2},
        tianyis={"tianyi": account},
        clock=lambda: 1000.0,
    )
    try:
        await worker.tick()
    finally:
        await account.aclose()
        await aria2.aclose()
    entries = store.list_entries(job_id)
    assert entries[0]["status"] == "queued"
    assert entries[0]["via"] == VIA_TIANYI
    assert entries[0]["url_host"] == "media.example.ctyunxs.cn"
    assert fake.signed, "应该至少列过一次目录"


def test_providers_mark_tianyi_as_direct():
    assert providers.supports_direct("tianyi") is True
    assert "扫码" in providers.direct_reason("tianyi") or providers.direct_reason("tianyi") == ""


def test_pipeline_module_exposes_the_via_label():
    assert pipeline.VIA_TEXT[VIA_TIANYI] == "天翼直链"
