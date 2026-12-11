"""夸克取链会顺手刷新 `__puus`，交给 aria2 的 Cookie 必须是刷新后的那份。

线上故障：转存成功、链接也取到了，aria2 却连挂 3 次 `status=412`。原因是直链的
`auth_key` 按服务端当次下发的 `__puus` 签名，而我们一直拿配置里存的旧 Cookie 去下，
CDN（Tengine）判前置条件不成立就回 412 —— 它和 403 / Cookie 失效是两码事。
"""

from __future__ import annotations

import httpx

from pandl.api.quark_api import QuarkClient, download_headers, split_cookie
from pandl.pool.quark_account import QuarkAccount

COOKIE = "__pus=p1; __puus=old-sig; __kp=k1; ctoken=ct"


class FakeQuark:
    """只认 `/1/clouddrive/file/download`，可选地下发一份新的 `__puus`。"""

    def __init__(self, new_puus: str | None = "new-sig") -> None:
        self.new_puus = new_puus
        self.sent: list[str] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.sent.append(str(request.headers.get("cookie") or ""))
        if request.url.path != "/1/clouddrive/file/download":
            return httpx.Response(404, json={"status": 404, "code": 404, "message": "not found"})
        response = httpx.Response(
            200,
            json={
                "status": 200,
                "code": 0,
                "data": [{"fid": "f1", "download_url": "https://dl.quark.example/a.mkv?auth_key=zzz"}],
            },
        )
        if self.new_puus:
            response.headers["set-cookie"] = f"__puus={self.new_puus}; Path=/"
        return response


async def test_cookie_follows_the_refresh_in_the_same_response():
    fake = FakeQuark()
    client = QuarkClient(COOKIE, transport=httpx.MockTransport(fake.handler))
    try:
        url = await client.download_url("f1")
        assert "auth_key=zzz" in url
        header = download_headers(client.cookie)["Cookie"]
    finally:
        await client.aclose()

    pairs = split_cookie(header)
    assert pairs["__puus"] == "new-sig"  # 换掉了
    assert pairs["__pus"] == "p1" and pairs["__kp"] == "k1"  # 其它键没被抄丢


async def test_next_request_carries_the_refreshed_cookie():
    fake = FakeQuark()
    client = QuarkClient(COOKIE, transport=httpx.MockTransport(fake.handler))
    try:
        await client.download_url("f1")
        await client.download_url("f1")
    finally:
        await client.aclose()
    assert "__puus=old-sig" in fake.sent[0]  # 第一次还是存档里的旧值
    assert "__puus=new-sig" in fake.sent[1]  # 之后都用新的


async def test_no_set_cookie_leaves_the_cookie_alone():
    fake = FakeQuark(new_puus=None)
    client = QuarkClient(COOKIE, transport=httpx.MockTransport(fake.handler))
    try:
        await client.download_url("f1")
        assert client.cookie == COOKIE
    finally:
        await client.aclose()


async def test_account_download_returns_headers_with_the_fresh_cookie():
    """pipeline 走的就是这条：`account.download(fid)` → (url, 头)。"""

    fake = FakeQuark()
    account = QuarkAccount.open("quark", COOKIE, transport=httpx.MockTransport(fake.handler))
    try:
        url, headers = await account.download("f1")
    finally:
        await account.aclose()
    assert url.endswith("auth_key=zzz")
    assert split_cookie(headers["Cookie"])["__puus"] == "new-sig"


class FakeStart:
    def __init__(self, fid="fid-alist"):
        self.fid = fid
        self.asked: list[tuple[str, object]] = []

    async def mount_root_fid(self, mount, *, driver=""):
        self.asked.append((mount, driver))
        return self.fid


async def test_borrowed_start_prefers_the_configured_root_fid():
    from types import SimpleNamespace

    from pandl.pool.quark_account import borrowed_start

    openlist = FakeStart()
    drive = SimpleNamespace(root_fid="configured", mount="/薛成韵-夸克网盘")
    assert await borrowed_start(openlist, drive) == "configured"
    assert openlist.asked == []


async def test_borrowed_start_asks_openlist_for_the_mount_root():
    from types import SimpleNamespace

    from pandl.pool.quark_account import borrowed_start

    openlist = FakeStart("alist-fid")
    drive = SimpleNamespace(root_fid="0", mount="/薛成韵-夸克网盘")
    assert await borrowed_start(openlist, drive) == "alist-fid"
    assert openlist.asked == [("/薛成韵-夸克网盘", ("Quark", "QuarkUC"))]


def test_pipeline_direct_route_for_quark_borrows_the_start():
    from pandl.pool.pipeline import DIRECT_ROUTES
    from pandl.pool.quark_account import borrowed_start

    assert DIRECT_ROUTES["quark"]["start"] is borrowed_start
