"""天翼家庭云：同一份登录会话，另一套路径（`/family/file/*`）+ 必带的 familyId。

自家盘和家庭云是两套接口，搞混了会「读得到目录、换不出直链」——所以这里盯住三件事：
家庭云走家庭路径和家庭会话、根目录不再退化成 -11、不是家庭云时不乱发 familyId。
"""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from pandl.api.tianyi_api import TianyiAuthError, TianyiClient
from pandl.pool.tianyi_account import TianyiAccount, borrowed_family

FAMILY_ID = "300001009178754"
FAMILY_ROOT = "124991227300323785"
FILE_ID = "225021289687348320"
CDN = "https://media-qhxn-fj-home.qh6oss.ctyunxs.cn"
PERSONAL = "https://cdn-personal.example"


def make_client(calls: list[tuple[str, dict]]) -> TianyiClient:
    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        params = dict(request.url.params)
        calls.append((path, params))
        if path.startswith("/family/file/listFiles.action"):
            body = {
                "fileListAO": {
                    "count": 1,
                    "fileList": [{"id": FILE_ID, "name": "a.mkv", "size": 1024, "mediaType": 0}],
                    "folderList": [],
                }
            }
            return httpx.Response(200, text=json.dumps(body), headers={"Date": "x"})
        if path.startswith("/family/file/getFileDownloadUrl.action"):
            body = {"fileDownloadUrl": "https://download.cloud.189.cn/family/downloadFile.action?ufi=1"}
            return httpx.Response(200, text=json.dumps(body), headers={"Date": "x"})
        if path.startswith("/listFiles.action"):
            body = {
                "fileListAO": {
                    "count": 1,
                    "fileList": [{"id": FILE_ID, "name": "p.mkv", "size": 2048, "mediaType": 0}],
                    "folderList": [],
                }
            }
            return httpx.Response(200, text=json.dumps(body), headers={"Date": "x"})
        if request.url.host == "download.cloud.189.cn":
            return httpx.Response(302, headers={"Location": CDN + "/file?sign=1"})
        if request.url.host.startswith("media-"):
            return httpx.Response(
                206,
                content=b"x" * 16,
                headers={"Content-Range": "bytes 0-15/1024"},
            )
        return httpx.Response(404, text="no route")

    return TianyiClient(
        "AT",
        session_key="s" * 32,
        session_secret="sec",
        family_session_key="f" * 32,
        family_session_secret="fsec",
        transport=httpx.MockTransport(handler),
    )


def test_family_list_goes_to_the_family_path_with_the_family_id():
    calls: list[tuple[str, dict]] = []
    client = make_client(calls)

    import asyncio

    files = asyncio.run(client.list_family(FAMILY_ID, FAMILY_ROOT))

    assert [item["name"] for item in files] == ["a.mkv"]
    path, params = calls[0]
    assert path == "/family/file/listFiles.action"
    assert params["familyId"] == FAMILY_ID
    assert params["folderId"] == FAMILY_ROOT


def test_family_download_follows_the_302_to_the_cdn():
    calls: list[tuple[str, dict]] = []
    client = make_client(calls)

    import asyncio

    url = asyncio.run(client.family_download_url(FAMILY_ID, FILE_ID))

    assert url.startswith(CDN)
    assert calls[0][0] == "/family/file/getFileDownloadUrl.action"
    assert calls[0][1]["familyId"] == FAMILY_ID and calls[0][1]["fileId"] == FILE_ID


def test_without_a_family_session_it_says_so_instead_of_calling_anyway():
    client = TianyiClient("AT", session_key="s" * 32, session_secret="sec")

    import asyncio

    with pytest.raises(TianyiAuthError) as err:
        asyncio.run(client.list_family(FAMILY_ID, FAMILY_ROOT))
    assert "家庭云" in str(err.value)


def test_account_routes_family_mounts_through_the_family_api():
    calls: list[tuple[str, dict]] = []
    account = TianyiAccount(
        "ty", make_client(calls), root_fid=FAMILY_ROOT, family_id=FAMILY_ID
    )

    import asyncio

    assert account.family is True
    items = asyncio.run(account._list(FAMILY_ROOT))
    assert items and calls[0][0].startswith("/family/")
    url, headers = asyncio.run(account.download(FILE_ID))
    assert url.startswith(CDN)
    assert headers["Referer"] == "https://cloud.189.cn/"


def test_personal_mounts_never_send_a_family_id():
    calls: list[tuple[str, dict]] = []
    account = TianyiAccount("ty", make_client(calls))

    import asyncio

    assert account.family is False
    asyncio.run(account._list("-11"))
    path, params = calls[0]
    assert path == "/listFiles.action"
    assert "familyId" not in params


class FakeOpenList:
    def __init__(self, addition: dict) -> None:
        self.addition = addition
        self.asked: list[str] = []

    async def mount_addition(self, mount: str, *, driver=()) -> dict:
        self.asked.append(mount)
        return self.addition


class Drive:
    def __init__(self, family_id: str = "") -> None:
        self.mount = "/薛成韵-天翼云盘-家庭云"
        self.family_id = family_id


def test_borrowed_family_reads_the_storage_addition():
    import asyncio

    ol = FakeOpenList({"type": "family", "family_id": FAMILY_ID, "root_folder_id": FAMILY_ROOT})
    family_id, root = asyncio.run(borrowed_family(ol, Drive()))

    assert family_id == FAMILY_ID
    assert root == FAMILY_ROOT
    assert ol.asked == ["/薛成韵-天翼云盘-家庭云"]


def test_a_personal_storage_borrows_nothing():
    import asyncio

    ol = FakeOpenList({"type": "personal", "family_id": FAMILY_ID})
    assert asyncio.run(borrowed_family(ol, Drive())) == ("", "")
    assert asyncio.run(borrowed_family(ol, Drive(family_id="300001009178755"))) == (
        "300001009178755",
        "",
    )
