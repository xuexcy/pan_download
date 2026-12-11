"""阿里云盘直连：协议客户端、路径→fid 的翻译、以及流水线里那条取链分支。"""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from pandl.api import providers
from pandl.api.aliyun_api import (
    AliyunAuthError,
    AliyunClient,
    AliyunError,
    AliyunNoLink,
    download_headers,
)
from pandl.api.aria2_api import Aria2Client
from pandl.api.openlist_api import OpenListClient
from pandl.infra import db, settings
from pandl.infra.config import Aria2Conf, Config, ConfigError, DriveConf
from pandl.infra.db import Store
from pandl.pool.aliyun_account import AliyunAccount
from pandl.pool.pipeline import VIA_ALIYUN, VIA_DIRECT, Worker

from test_links import FakeOpenListSigned, make_config
from test_pipeline import FakeAria2


class FakeAliyun:
    """假装阿里云盘：根目录一个「影片」目录，里面一个文件，换直链时给一条 cdn 地址。"""

    def __init__(self, *, token_ok: bool = True, empty: bool = False, no_link: bool = False):
        self.token_ok = token_ok
        self.empty = empty
        self.no_link = no_link
        self.calls: list[str] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(f"{request.method} {request.url.path}")
        if request.url.path == "/v2/account/token":
            if not self.token_ok:
                return httpx.Response(
                    400, json={"code": "InvalidParameter.RefreshToken", "message": "refresh token 无效"}
                )
            return httpx.Response(
                200,
                json={
                    "access_token": "AT-1",
                    "refresh_token": "RT-1",
                    "expires_in": 7200,
                },
            )
        if request.url.path == "/v2/user/get":
            return httpx.Response(200, json={"default_drive_id": "d-1"})
        if request.url.path == "/adrive/v3/file/list":
            body = json.loads(request.content or b"{}")
            pdir = str(body.get("parent_file_id") or "root")
            if self.empty:
                items: list[dict] = []
            elif pdir == "root":
                items = [{"file_id": "fid-root", "name": "影片", "type": "folder"}]
            elif pdir == "fid-root":
                items = [{"file_id": "fid-file", "name": "S01.mkv", "type": "file", "size": 123}]
            else:
                items = []
            return httpx.Response(200, json={"items": items, "next_marker": ""})
        if request.url.path == "/v2/file/get_download_url":
            if self.no_link:
                return httpx.Response(200, json={"url": "", "expiration": "x"})
            return httpx.Response(
                200, json={"url": "https://dl.aliyun.example/S01.mkv?auth=1", "expiration": "x"}
            )
        return httpx.Response(404, json={"code": "NotFound", "message": "not found"})


def make_client(fake: FakeAliyun, **over) -> AliyunClient:
    return AliyunClient(
        over.pop("refresh_token", "RT-0"),
        timeout=5.0,
        transport=httpx.MockTransport(fake.handler),
        **over,
    )


async def test_client_refreshes_token_lists_and_resolves_a_download_url():
    fake = FakeAliyun()
    client = make_client(fake)
    try:
        drive = await client.drive_id()
        assert drive == "d-1"
        items = await client.list_dir("root")
        assert items[0]["file_id"] == "fid-root"
        fid, size = await client.find_fid("S01.mkv", base="fid-root")
        assert fid == "fid-file" and size == 123
        url = await client.download_url(fid)
        assert url.startswith("https://dl.aliyun.example/")
        assert client.access_token == "AT-1"
        assert client.refresh_token == "RT-1"
    finally:
        await client.aclose()


async def test_expired_refresh_token_says_to_scan_again():
    fake = FakeAliyun(token_ok=False)
    client = make_client(fake)
    try:
        with pytest.raises(AliyunAuthError) as err:
            await client.list_dir("root")
        assert "refresh_token" in str(err.value)
        assert "扫码" in str(err.value) or "登录" in str(err.value)
    finally:
        await client.aclose()


async def test_missing_file_is_reported_with_the_path():
    fake = FakeAliyun()
    client = make_client(fake)
    try:
        with pytest.raises(AliyunError) as err:
            await client.find_fid("没有这个.mkv", base="fid-root")
        assert "阿里云盘上找不到" in str(err.value)
    finally:
        await client.aclose()


def test_download_headers_look_like_the_web_client():
    header = download_headers()
    assert header["Referer"] == "https://www.aliyundrive.com/"
    assert "Mozilla/5.0" in header["User-Agent"]


async def test_account_finds_the_mount_tail_then_hands_out_a_link():
    fake = FakeAliyun()
    account = AliyunAccount(
        "aliyun", make_client(fake), root_fid="0"
    )
    try:
        base, label = await account.resolve("S01.mkv", mount="/薛成韵-阿里云盘/影片")
        assert base == "fid-root"
        assert label == "影片"
        url, header, size = await account.acquire("S01.mkv", mount="/薛成韵-阿里云盘/影片")
        assert url.startswith("https://dl.aliyun.example/")
        assert size == 123
        assert header["Referer"] == "https://www.aliyundrive.com/"
        # 第二次走缓存：不该再列一次账号根目录
        before = len(fake.calls)
        await account.resolve("S01.mkv", mount="/薛成韵-阿里云盘/影片")
        assert len(fake.calls) == before
    finally:
        await account.aclose()


async def test_account_walks_files_and_pings():
    fake = FakeAliyun()
    account = AliyunAccount("aliyun", make_client(fake))
    try:
        files = await account.walk_files(max_files=5)
        assert [item["rel_path"] for item in files] == ["影片/S01.mkv"]
        ping = await account.ping("/薛成韵-阿里云盘/影片")
        assert ping["ok"] is True
        assert "影片" in ping["message"]
    finally:
        await account.aclose()


async def test_empty_account_says_there_is_nothing_to_sample():
    fake = FakeAliyun(empty=True)
    account = AliyunAccount("aliyun", make_client(fake))
    try:
        assert await account.walk_files(max_files=5) == []
        ping = await account.ping("")
        assert ping["files"] == 0
    finally:
        await account.aclose()


def direct_config(tmp_path: Path, **over) -> Config:
    drives = {
        "ali": DriveConf(
            key="ali",
            mount="/ali",
            provider="aliyun",
            direct=True,
            refresh_token="RT-0",
        )
    }
    return make_config(tmp_path, drives=drives, **over)


def build_direct(cfg: Config, *, account=None) -> tuple[Store, Worker, FakeAria2]:
    store = Store(cfg.db_path)
    fake_aria = FakeAria2()
    ol = OpenListClient(
        cfg.openlist_base_url, "t", transport=httpx.MockTransport(FakeOpenListSigned().handler)
    )
    aria = Aria2Client(
        cfg.aria2["NAS"].rpc_url, "", transport=httpx.MockTransport(fake_aria.handler)
    )
    aliyuns = {} if account is None else {"ali": account}
    worker = Worker(
        cfg, store, ol, {name: aria for name in cfg.aria2}, aliyuns=aliyuns
    )
    return store, worker, fake_aria


def add_ali_job(store: Store) -> str:
    job_id = store.create_job(drive="ali", mount="/ali", subpath="影片", name="阿里直连")
    store.add_entries(job_id, [("影片/S01.mkv", "S01.mkv", 123)])
    return job_id


async def test_aliyun_direct_branch_no_longer_runs(tmp_path):
    cfg = direct_config(tmp_path)
    fake = FakeAliyun()
    account = AliyunAccount("ali", make_client(fake))
    store, worker, fake_aria = build_direct(cfg, account=account)
    try:
        job_id = add_ali_job(store)
        await worker.tick()
        entry = store.list_entries(job_id=job_id)[0]
        assert entry["status"] == db.STATUS_QUEUED
        assert entry["via"] == VIA_DIRECT
        assert entry["url_host"] == "cdn.example"
        assert fake.calls == []
        task = fake_aria.tasks["g1"]
        assert task["files"][0]["uris"][0]["uri"].startswith("https://cdn.example/")
    finally:
        await account.aclose()
        store.close()


async def test_aliyun_no_longer_needs_an_account(tmp_path):
    cfg = direct_config(tmp_path)
    store, worker, fake_aria = build_direct(cfg)
    try:
        job_id = add_ali_job(store)
        await worker.tick()
        entry = store.list_entries(job_id=job_id)[0]
        assert entry["status"] == db.STATUS_QUEUED
        assert entry["via"] == VIA_DIRECT
        assert entry["url_host"] == "cdn.example"
        assert fake_aria.tasks
    finally:
        store.close()


def test_settings_refuse_aliyun_direct(tmp_path):
    cfg = make_config(
        tmp_path,
        drives={"ali": DriveConf(key="ali", mount="/ali", provider="aliyun")},
    )
    with pytest.raises(ConfigError, match="不能选「本项目」"):
        settings.normalize(
            {"drives": [{"key": "ali", "mount": "/ali", "provider": "aliyun", "direct": True}]},
            cfg,
        )


def test_settings_refuse_aliyun_direct_even_with_a_token(tmp_path):
    cfg = make_config(
        tmp_path,
        drives={"ali": DriveConf(key="ali", mount="/ali", provider="aliyun")},
    )
    with pytest.raises(ConfigError, match="不能选「本项目」"):
        settings.normalize(
            {
                "drives": [
                    {
                        "key": "ali",
                        "mount": "/ali",
                        "provider": "aliyun",
                        "direct": True,
                        "refresh_token": "RT-9",
                    }
                ]
            },
            cfg,
        )


def test_aliyun_direct_is_not_offered():
    assert not providers.supports_direct("aliyun")
    assert "视频" in providers.direct_reason("aliyun")
    # 分享这条路也通了：转存一份副本 → 本项目自己取直链（不转存直读取不到链，
    # 见 docs/pan_progress/aliyun.md 的「B5 实测记录」）
    assert providers.supports_shares("aliyun")
    assert providers.needs_transfer("aliyun") is True


async def test_video_without_a_direct_link_is_reported_as_such():
    fake = FakeAliyun(no_link=True)
    client = make_client(fake)
    try:
        with pytest.raises(AliyunNoLink) as box:
            await client.download_url("fid-file")
        assert "直链" in str(box.value)
        assert "视频" in str(box.value)
    finally:
        await client.aclose()


async def test_direct_sample_says_videos_are_not_offered_when_every_sample_is_refused():
    from pandl.api.openlist_api import RemoteFile
    from pandl.web.drives_routes import direct_sample

    tree = type(
        "Tree",
        (),
        {
            "walk": lambda self, mount, subpath="", **kw: _files([
                RemoteFile(path="/ali/影片/S01.mkv", rel_path="影片/S01.mkv", name="S01.mkv", size=123),
            ])
        },
    )()
    account = AliyunAccount("ali", make_client(FakeAliyun(no_link=True)))
    try:
        result = await direct_sample(tree, account, "/ali", provider="aliyun")
        assert result["ok"] is False
        assert result["level"] == "yellow"
        assert "视频" in result["message"]
        assert "OpenList" in result["message"]
        assert "1 个文件都是视频" in result["message"]
    finally:
        await account.aclose()


async def test_direct_sample_tries_a_non_video_file_before_videos_on_aliyun():
    from pandl.api.openlist_api import RemoteFile
    from pandl.web.drives_routes import direct_sample

    class Account:
        def __init__(self):
            self.tried: list[str] = []

        async def acquire(self, rel_path, mount, root_fid=""):
            self.tried.append(rel_path)
            if rel_path.endswith(".mkv"):
                raise AliyunNoLink("阿里云盘没给这个文件直链（视频文件一律不给；超大文件也常见）")
            return "https://cdn.example/note.txt", {}, 20

        async def download(self, fid):
            raise AliyunNoLink("video")

        async def walk_files(self, **kw):
            return []

    def ranged(request: httpx.Request) -> httpx.Response:
        return httpx.Response(206, headers={"content-range": "bytes 0-0/20"}, content=b"x")

    tree = type(
        "Tree",
        (),
        {
            "walk": lambda self, mount, subpath="", **kw: _files([
                RemoteFile(path="/ali/影片/S01.mkv", rel_path="影片/S01.mkv", name="S01.mkv", size=123),
                RemoteFile(path="/ali/note.txt", rel_path="note.txt", name="note.txt", size=20),
            ])
        },
    )()
    account = Account()
    result = await direct_sample(
        tree, account, "/ali", provider="aliyun", transport=httpx.MockTransport(ranged)
    )
    assert result["ok"] is True
    assert result["sample"] == "note.txt"
    assert account.tried == ["note.txt"]


async def _files(items):
    return items
