"""四家网盘的「官方容量接口」：只测解析，不连网。

真实回包形状都是 2026-12-05 在本机用真凭据抓到的（见 `.agent/run/quota_verify.py`）：

- 夸克  `GET  /1/clouddrive/member`                → `{total_capacity, use_capacity}`
- 阿里  `POST /adrive/v1/user/driveCapacityDetails` → `{drive_total_size, drive_used_size}`
- 天翼  `GET  /portal/getUserSizeInfo.action`      → `{cloudCapacityInfo:{…}, familyCapacityInfo:{…}}`
- 移动  `POST /user/disk/quota/detail`             → `{data:{diskSize, freeDiskSize}}`（MB）
"""

from __future__ import annotations

import json
import time

import httpx
import pytest

from pandl.api.aliyun_api import AliyunClient, AliyunError
from pandl.api.quark_api import CAPACITY_WORDS, QuarkCapacity, is_capacity_error
from pandl.api.tianyi_api import TianyiClient, TianyiError
from pandl.api.yiyun_api import YiyunClient

GB = 1024 ** 3
MB = 1024 ** 2


def transport(handler) -> httpx.MockTransport:
    return httpx.MockTransport(handler)


async def test_aliyun_capacity_reads_drive_totals():
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return httpx.Response(
            200,
            json={
                "drive_used_size": 24280630663,
                "drive_total_size": 112742891520,
                "backup_drive_used_size": 23928711098,
                "resource_drive_used_size": 351251909,
            },
        )

    client = AliyunClient("r", access_token="t", transport=transport(handler))
    client._expires_at = time.time() + 3600
    total, used = await client.capacity()
    assert (total, used) == (112742891520, 24280630663)
    assert seen == ["https://api.aliyundrive.com/adrive/v1/user/driveCapacityDetails"]
    await client.aclose()


async def test_aliyun_capacity_without_total_raises():
    client = AliyunClient(
        "r", access_token="t", transport=transport(lambda _: httpx.Response(200, json={}))
    )
    client._expires_at = time.time() + 3600
    with pytest.raises(AliyunError, match="没有返回容量"):
        await client.capacity()
    await client.aclose()


async def test_tianyi_capacity_separates_personal_and_family():
    payload = {
        "res_code": 0,
        "res_message": "成功",
        "cloudCapacityInfo": {
            "freeSize": 29049658534,
            "totalSize": 32212254720,
            "usedSize": 3162596186,
        },
        "familyCapacityInfo": {"freeSize": 32212253630, "totalSize": 32212254720, "usedSize": 1090},
    }
    client = TianyiClient("a", "r")

    async def fake_call(method: str, path: str, params=None, *, family: bool = False) -> str:
        assert (method, path) == ("GET", "/portal/getUserSizeInfo.action")
        return json.dumps(payload)

    client.call = fake_call  # type: ignore[method-assign]
    assert await client.capacity() == (32212254720, 3162596186)
    assert await client.capacity(family=True) == (32212254720, 1090)
    await client.aclose()


async def test_tianyi_capacity_without_block_raises():
    client = TianyiClient("a", "r")

    async def fake_call(*args, **kwargs) -> str:
        return json.dumps({"res_code": 0, "cloudCapacityInfo": {}})

    client.call = fake_call  # type: ignore[method-assign]
    with pytest.raises(TianyiError, match="没有返回容量"):
        await client.capacity()
    await client.aclose()


async def test_yiyun_capacity_converts_megabytes():
    seen: list[str] = []

    async def fake_post(url: str, body: dict, *, allow_retry: bool = True) -> dict:
        seen.append(url)
        assert body == {"userDomainId": ""}
        return {"success": True, "data": {"diskSize": 51200, "freeDiskSize": 51129}}

    client = YiyunClient.from_parts("13686425920", "tok")
    client._post = fake_post  # type: ignore[method-assign]
    total, used = await client.capacity()
    assert total == 51200 * MB
    assert used == (51200 - 51129) * MB
    assert seen == ["https://user-njs.yun.139.com/user/disk/quota/detail"]
    await client.aclose()


async def test_yiyun_capacity_without_size_raises():
    async def fake_post(*args, **kwargs) -> dict:
        return {"success": True, "data": {}}

    client = YiyunClient.from_parts("13686425920", "tok")
    client._post = fake_post  # type: ignore[method-assign]
    with pytest.raises(Exception, match="没有返回容量"):
        await client.capacity()
    await client.aclose()


@pytest.mark.parametrize(
    "message, code",
    [
        ("capacity limit[{0}]", 32003),
        ("空间不足", 0),
        ("剩余空间不足，请清理", 0),
        ("insufficient storage", 0),
        ("QuotaExhausted", 0),
        ("ForbiddenFileSizeExceeded", 0),
        ("quota exceeded", 0),
    ],
)
def test_capacity_words_cover_the_three_other_providers(message, code):
    assert is_capacity_error(message, code) is True


def test_capacity_words_do_not_swallow_unrelated_errors():
    for message in ("转存没有返回新的文件号", "HTTP 403", "登录已失效", "文件不存在"):
        assert is_capacity_error(message, 0) is False


def test_quark_capacity_mentions_the_words_it_matches():
    assert "capacity limit" in CAPACITY_WORDS
    assert issubclass(QuarkCapacity, Exception)
    assert GB == 1024 ** 3
