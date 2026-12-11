"""提交任务只交代「下哪个、下到哪」：分片/连接数这类调优项不归我们传。

起因见 docs/gotchas.md「夸克直链」：这里曾经写死 split=4 / max-connection-per-server=4 /
min-split-size=20M，把远端 aria2.conf 里的 128 条连接压回 4 条；夸克又是按连接限速的
（单连接 ~40 kB/s），8GB 的任务就卡在 160 kB/s。所以这个测试盯着「多传了就报错」。
"""

from __future__ import annotations

import json

import httpx
import pytest

from pandl.api.aria2_api import Aria2Client, Aria2Error

TUNING_KEYS = {
    "split",
    "max-connection-per-server",
    "min-split-size",
    "max-download-limit",
    "max-overall-download-limit",
    "file-allocation",
    "disk-cache",
}


def _client(seen: list[dict]) -> Aria2Client:
    """记下每次 RPC 的参数，永远回一个 gid。"""

    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        seen.append({"method": payload["method"], "params": payload["params"]})
        return httpx.Response(200, json={"id": "1", "jsonrpc": "2.0", "result": "g1"})

    return Aria2Client("http://aria2.local/jsonrpc", "secret", transport=httpx.MockTransport(handler))


@pytest.mark.asyncio
async def test_add_uri_only_says_where_and_what():
    seen: list[dict] = []
    client = _client(seen)
    try:
        gid = await client.add_uri(
            "https://dl.example.com/a.mkv",
            dir="/下载/pan_download",
            out="a.mkv",
            header={"Cookie": "a=1", "Referer": "https://pan.quark.cn/"},
        )
    finally:
        await client.aclose()

    assert gid == "g1"
    params = seen[0]["params"]
    assert params[0] == "token:secret"
    url_list, options = params[1], params[2]
    assert url_list == ["https://dl.example.com/a.mkv"]
    assert options["dir"] == "/下载/pan_download"
    assert options["out"] == "a.mkv"
    # 续传要靠它：重提任务是接着下，不是从 0 重来
    assert options["continue"] == "true"
    # aria2 只认 "Name: value" 字符串数组
    assert options["header"] == ["Cookie: a=1", "Referer: https://pan.quark.cn/"]
    assert not TUNING_KEYS & set(options), f"又把远端调优覆盖了：{TUNING_KEYS & set(options)}"


@pytest.mark.asyncio
async def test_add_uri_passes_nothing_but_continue_when_caller_says_nothing():
    """没有 dir/out/header 时，只剩 continue——分片参数一个都不许自己脑补。"""

    seen: list[dict] = []
    client = _client(seen)
    try:
        await client.add_uri("https://dl.example.com/b.mkv")
    finally:
        await client.aclose()

    assert seen[0]["params"][2] == {"continue": "true"}


def test_client_only_writes_three_things():
    """对 aria2 的写只有三件事：提交、暂停、继续。

    删任务、删行都只按暂停（留痕）。想守住这条，就别让别的写口存在——
    客户端里一旦还有 forceRemove / removeDownloadResult / changeUri / changeOption，
    总有人「顺手清一下」，痕迹就又没了。
    """

    import inspect

    from pandl.api import aria2_api

    source = inspect.getsource(aria2_api)
    for forbidden in ("aria2.forceRemove", "aria2.removeDownloadResult", "aria2.changeUri",
                      "aria2.changeOption", "aria2.purgeDownloadResult", "aria2.shutdown"):
        assert forbidden not in source, f"{forbidden} 是写操作，不该出现在对我们的 aria2 客户端里"
    writes = [name for name in ("add_uri", "pause", "unpause") if hasattr(aria2_api.Aria2Client, name)]
    assert writes == ["add_uri", "pause", "unpause"]


@pytest.mark.asyncio
async def test_extra_options_are_passed_through():
    seen: list[dict] = []
    client = _client(seen)
    try:
        await client.add_uri("https://dl.example.com/c.mkv", extra={"max-connection-per-server": "8"})
    finally:
        await client.aclose()

    assert seen[0]["params"][2]["max-connection-per-server"] == "8"
    assert seen[0]["params"][2]["continue"] == "true"


@pytest.mark.asyncio
async def test_transport_failure_is_marked_transient():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("boom", request=request)

    client = Aria2Client("http://aria2.local/jsonrpc", "secret", transport=httpx.MockTransport(handler))
    try:
        with pytest.raises(Aria2Error) as caught:
            await client.tell_status("g1", ["status"])
    finally:
        await client.aclose()

    assert caught.value.transient is True


@pytest.mark.asyncio
async def test_global_option_reads_the_remote_dir():
    """套件没填下载目录时靠它兜底：读远端 aria2 自己的 `dir`。

    和 OpenList 网页端「发送到 Aria2」同一个做法——参数里只带 token，不传任何目录。
    """
    seen: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        seen.append({"method": payload["method"], "params": payload["params"]})
        return httpx.Response(200, json={"id": "1", "jsonrpc": "2.0",
                                         "result": {"dir": "/downloads", "conf-path": "/config/aria2.conf"}})

    client = Aria2Client("http://aria2.local/jsonrpc", "secret", transport=httpx.MockTransport(handler))
    try:
        option = await client.global_option()
    finally:
        await client.aclose()

    assert seen == [{"method": "aria2.getGlobalOption", "params": ["token:secret"]}]
    assert option["dir"] == "/downloads"
