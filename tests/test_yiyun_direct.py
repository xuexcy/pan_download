from __future__ import annotations

import base64
import json

import httpx
import pytest

from pandl.api import yiyun_api as api
from pandl.api import yiyun_login_api as login_api
from pandl.api.aria2_api import Aria2Client
from pandl.infra import aes, qr
from pandl.infra.config import Aria2Conf, Config, DriveConf
from pandl.infra.db import Store
from pandl.pool.pipeline import VIA_TEXT, VIA_YIYUN, Worker
from pandl.pool.yiyun_account import YiyunAccount

from test_links import FakeOpenListSigned
from test_pipeline import FakeAria2

AUTH = base64.b64encode(b"pc:13686425920:tok-abc").decode()


def test_aes_matches_the_published_vectors():
    key128 = bytes.fromhex("000102030405060708090a0b0c0d0e0f")
    key256 = bytes.fromhex(
        "000102030405060708090a0b0c0d0e0f101112131415161718191a1b1c1d1e1f"
    )
    block = bytes.fromhex("00112233445566778899aabbccddeeff")
    assert aes.AES(key128).encrypt_block(block).hex() == "69c4e0d86a7b0430d8cdb78070b4c55a"
    assert aes.AES(key256).encrypt_block(block).hex() == "8ea2b7ca516745bfeafc49904b496089"
    cipher = aes.AES(key256)
    assert cipher.decrypt_block(cipher.encrypt_block(block)) == block


def test_cbc_round_trip_and_envelope():
    key = b"UqEZkrjCKfa02pP6jntzFmkzOz86zHUC"
    plain = json.dumps({"hello": "移动"}, ensure_ascii=False)
    sealed = login_api.envelope(plain)
    assert login_api.unwrap(sealed) == {"hello": "移动"}
    iv = base64.b64decode(sealed)[:16]
    body = base64.b64decode(sealed)[16:]
    assert aes.cbc_decrypt(key, iv, body).decode() == plain


def test_calc_sign_is_uppercase_and_covers_the_body():
    ts = "2026-01-02 03:04:05"
    rand = "abcdefghijklmnop"
    one = login_api.calc_sign('{"a":1}', ts, rand)
    two = login_api.calc_sign('{"a":2}', ts, rand)
    assert one != two and one == one.upper() and len(one) == 32


def test_parse_authorization_accepts_base64_and_plain():
    parsed = api.parse_authorization(AUTH)
    assert parsed["account"] == "13686425920"
    assert parsed["token"] == "tok-abc"
    assert api.parse_authorization('"pc:13686425920:tok-abc"')["token"] == "tok-abc"
    assert api.parse_authorization(f"Basic {AUTH}")["account"] == "13686425920"
    with pytest.raises(api.YiyunAuthError):
        api.parse_authorization("not-a-real-authorization")


class FakeYiyun:
    def __init__(self, files=None):
        self.files = files or {
            "/": [{"fileId": "d1", "name": "影片", "type": "folder"}],
            "d1": [{"fileId": "f1", "name": "S01.mkv", "type": "file", "size": 10}],
        }
        self.calls: list[tuple[str, str]] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        self.calls.append((request.method, request.url.path))
        if "/user/route/qryRoutePolicy" in url:
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "data": {
                        "routePolicyList": [
                            {"modName": "personal", "httpsUrl": "https://hcy.example/o"}
                        ]
                    },
                },
            )
        if "/file/list" in url:
            body = json.loads(request.content.decode())
            fid = body.get("parentFileId")
            return httpx.Response(
                200,
                json={"success": True, "data": {"items": self.files.get(fid, [])}},
            )
        if "/file/getDownloadUrl" in url:
            body = json.loads(request.content.decode())
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "data": {"fileId": body["fileId"], "cdnUrl": "https://cdn.example/x"},
                },
            )
        return httpx.Response(404, json={"success": False, "message": "no route"})


def build(fake: FakeYiyun) -> YiyunAccount:
    return YiyunAccount.open(
        "mobile", AUTH, transport=httpx.MockTransport(fake.handler), timeout=5.0
    )


async def test_account_resolves_and_returns_a_cdn_link():
    fake = FakeYiyun()
    account = build(fake)
    try:
        url, headers, size = await account.acquire("影片/S01.mkv", mount="/移动")
        assert url == "https://cdn.example/x" and size == 10
        assert headers["Referer"] == "https://yun.139.com/w/"
        assert fake.calls[0][1] == "/user/route/qryPolicy" or fake.calls[0][1].endswith(
            "/user/route/qryRoutePolicy"
        )
        again = await account.acquire("影片/S01.mkv", mount="/移动")
        assert again[0] == url
    finally:
        await account.aclose()


async def test_missing_file_is_reported():
    account = build(FakeYiyun())
    try:
        with pytest.raises(api.YiyunError) as err:
            await account.acquire("影片/nope.mkv", mount="/移动")
        assert "找不到" in str(err.value)
    finally:
        await account.aclose()


def _config(tmp_path, *, direct: bool = True) -> Config:
    return Config(
        openlist_base_url="http://ol.local:5255",
        openlist_token="t",
        db_path=tmp_path / "pool.db",
        poll_interval=999.0,
        max_attempts=3,
        retry_backoff=0.0,
        default_aria2="飞牛",
        aria2={"飞牛": Aria2Conf(name="飞牛", rpc_url="http://aria2.local:6800/jsonrpc")},
        drives={
            "mobile": DriveConf(
                key="mobile", mount="/移动", provider="mobile", direct=direct, authorization=AUTH
            )
        },
    )


@pytest.mark.asyncio
async def test_pipeline_marks_the_link_as_yiyun(tmp_path):
    store = Store(tmp_path / "pool.db")
    job_id = store.create_job(drive="mobile", mount="/移动", subpath="影片", name="移动测试")
    store.add_entries(job_id, [("影片/S01.mkv", "S01.mkv", 10)])
    account = build(FakeYiyun())
    aria2 = Aria2Client(
        "http://aria2.local:6800/jsonrpc", "", 5.0, transport=httpx.MockTransport(FakeAria2().handler)
    )
    worker = Worker(
        _config(tmp_path),
        store,
        FakeOpenListSigned(),
        {"飞牛": aria2},
        yiyuns={"mobile": account},
        clock=lambda: 1000.0,
    )
    try:
        await worker.tick()
        entry = store.list_entries(job_id)[0]
        assert entry["via"] == VIA_YIYUN, entry
        assert entry["url_host"] == "cdn.example"
        assert VIA_TEXT["yiyun"] == "移动直链"
    finally:
        await account.aclose()
        await aria2.aclose()
        store.close()


def test_qr_data_uri_is_a_standalone_svg():
    uri = qr.data_uri("https://yun.139.com/w/#/qrcLogin?sID=x")
    assert uri.startswith("data:image/svg+xml;base64,")
    svg = base64.b64decode(uri.split(",", 1)[1]).decode()
    assert 'xmlns="http://www.w3.org/2000/svg"' in svg
    assert "viewBox" not in svg.split(">", 1)[0]


def test_start_treats_zero_and_minus_eleven_as_the_root():
    account = YiyunAccount.open("mobile", AUTH)
    assert account._start("") == "/"
    assert account._start("0") == "/"
    assert account._start("-11") == "/"
    assert account._start("Fpk-1") == "Fpk-1"


class FakeStorages:
    def __init__(self, addition, root_fid="Fpk-1"):
        self.addition = addition
        self.root_fid = root_fid

    async def mount_root_fid(self, mount, *, driver=""):
        return self.root_fid

    async def storages(self):
        return [{"mount_path": "/移动", "driver": "139Yun", "addition": self.addition}]


async def test_borrowed_start_prefers_the_configured_fid_and_reads_storage_otherwise():
    from pandl.pool.yiyun_account import borrowed_start

    drive = DriveConf(key="mobile", mount="/移动", provider="mobile")
    assert await borrowed_start(FakeStorages({}), drive) == "Fpk-1"

    zero = DriveConf(key="mobile", mount="/移动", provider="mobile", root_fid="0")
    plain = FakeStorages({"root_folder_id": "Fpk-2"}, root_fid="")
    assert await borrowed_start(plain, zero) == "Fpk-2"

    fixed = DriveConf(key="mobile", mount="/移动", provider="mobile", root_fid="Fpk-9")
    assert await borrowed_start(FakeStorages({}), fixed) == "Fpk-9"


def test_drives_page_does_not_shadow_the_refresh_function():
    import pathlib as _pathlib
    import re as _re

    page = _pathlib.Path("src/web/drives.html").read_text()
    body = page[page.index("const saveCookie = async () => {"):]
    body = body[: body.index("const clearCookie")]
    assert not _re.search(r"\b(?:const|let|var)\s+refresh\b", body), body[:400]
