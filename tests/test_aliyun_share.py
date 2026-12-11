"""阿里云盘分享：取票 → 列分享 → copy 转存 → 副本换直链 → 下完删副本。

阿里云盘跟夸克不一样的地方只有一个：分享里的文件**不能**直接换直链（`share_link`
权限组一律 403，老接口 `get_share_link_download_url` 已经 410 下线，见
docs/pan_progress/aliyun.md 的「B5 实测记录」）。所以这条路必然是「先转存成自己的副本」。
协议细节上还有两处坑，这份测试各盯一遍：

- 转存走 `/adrive/v3/batch`，外层 HTTP 200 不代表成功，成功在内层 `status == 201`；
- 删东西走 `/v2/file/delete`（彻底删，**不进回收站**：阿里的回收站占容量，实测删进
  回收站后 used 不降、清空回收站才降），成功回的是空 body，不能当 JSON 解析失败。
"""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from pandl.api.aliyun_api import AliyunClient, AliyunError
from pandl.api.aria2_api import Aria2Client
from pandl.api.openlist_api import LinkInfo
from pandl.infra import db
from pandl.infra.config import Aria2Conf, Config, DriveConf
from pandl.infra.db import Store
from pandl.pool.aliyun_account import AliyunAccount
from pandl.pool.pipeline import LINK_MODE_OPENLIST, VIA_ALIYUN, VIA_DIRECT, Worker

from test_pipeline import FakeAria2


class FakeAliyunShare:
    """假装阿里云盘：分享里有一集 mkv，转存后自己盘里多一份副本，副本才有直链。"""

    def __init__(self) -> None:
        self.calls: list[str] = []
        self.deleted: list[str] = []
        self.trashed: list[str] = []
        self.copied: list[dict] = []
        self.share_tokens: list[str] = []
        self.created_dirs: list[tuple[str, str]] = []  # (挂在哪一级, 目录名)
        self.dir_seq = 0
        self.batch_inner_status = 201
        self.batch_message = ""
        self.delete_fails = False
        self.share_files: list[dict] | None = None
        self.no_link = False  # 阿里对视频/超大文件只回空 url

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        self.calls.append(f"{request.method} {path}")
        body = json.loads(request.content or b"{}") if request.content else {}

        if path == "/v2/account/token":
            return httpx.Response(
                200, json={"access_token": "AT-1", "refresh_token": "RT-1", "expires_in": 7200}
            )
        if path == "/v2/user/get":
            return httpx.Response(200, json={"default_drive_id": "d-1"})

        if path == "/v2/share_link/get_share_token":
            self.share_tokens.append(str(body.get("share_id") or ""))
            return httpx.Response(200, json={"share_token": "st-1", "expires_in": 7200})

        if path == "/adrive/v2/file/list_by_share":
            if self.share_files is not None:
                return httpx.Response(200, json={"items": self.share_files, "next_marker": ""})
            pdir = str(body.get("parent_file_id") or "root")
            if pdir == "root":
                items = [
                    {"file_id": "sf-dir", "name": "Season 01", "type": "folder"},
                ]
            elif pdir == "sf-dir":
                items = [
                    {
                        "file_id": "sf-1",
                        "name": "S01E01.mkv",
                        "type": "file",
                        "size": 500,
                        "drive_id": "711084",
                    }
                ]
            else:
                items = []
            return httpx.Response(200, json={"items": items, "next_marker": ""})

        if path == "/adrive/v3/file/list":
            # 自己盘：转存目录建出来之前都是空的
            return httpx.Response(200, json={"items": [], "next_marker": ""})

        if path == "/adrive/v2/file/create":
            self.dir_seq += 1
            fid = f"dir{self.dir_seq}"
            self.created_dirs.append((str(body.get("parent_file_id") or ""), str(body.get("name") or "")))
            return httpx.Response(
                201,
                json={
                    "file_id": fid,
                    "file_name": body.get("name"),
                    "parent_file_id": body.get("parent_file_id"),
                    "type": "folder",
                    "drive_id": "d-1",
                },
            )

        if path == "/adrive/v3/batch":
            self.copied.extend(body.get("requests") or [])
            inner = {"file_id": "own-f1", "drive_id": "d-1"}
            if self.batch_inner_status != 201:
                inner = {"code": "QuotaExhausted.Drive", "message": self.batch_message or "空间不足"}
            return httpx.Response(
                200,
                json={
                    "responses": [
                        {"id": "1", "status": self.batch_inner_status, "body": inner}
                    ]
                },
            )

        if path == "/v2/file/get_download_url":
            fid = str(body.get("file_id") or "")
            if self.no_link:
                return httpx.Response(200, json={"url": "", "cdn_url": "", "method": "GET"})
            return httpx.Response(
                200, json={"url": f"https://cn-beijing-data.aliyundrive.net/{fid}?x=1"}
            )

        if path == "/v2/file/delete":
            self.deleted.append(str(body.get("file_id") or ""))
            if self.delete_fails:
                return httpx.Response(500, json={"code": "InternalError", "message": "删不掉"})
            return httpx.Response(200, json={})

        if path == "/v2/recyclebin/trash":
            self.trashed.append(str(body.get("file_id") or ""))
            return httpx.Response(204)

        return httpx.Response(404, json={"code": "NotFound", "message": "not found"})


class FakeMountOpenList:
    """只回答一件事：这个挂载点在网盘里对应哪个目录。"""

    def __init__(self, fid: str = "mfid") -> None:
        self.fid = fid
        self.calls: list[tuple[str, tuple[str, ...]]] = []
        self.removed: list[str] = []

    async def mount_root_fid(self, mount: str, *, driver=("",)) -> str:
        self.calls.append((mount, driver))
        return self.fid

    async def remove(self, path: str) -> None:
        self.removed.append(path)


class FakeTransferredOpenList(FakeMountOpenList):
    """B2 用：转存出来的副本 OpenList 看得见，还能换出直链。"""

    def __init__(self, raw_url: str = "https://dl1-v6.aliyundrive.cloud/own-f1") -> None:
        super().__init__()
        self.raw_url = raw_url
        self.paths: list[str] = []
        self.refreshes: list[bool] = []

    async def get_link(self, path: str, *, refresh: bool = False) -> LinkInfo:
        self.paths.append(path)
        self.refreshes.append(bool(refresh))
        return LinkInfo(
            path=path,
            name=path.rsplit("/", 1)[-1],
            size=500,
            raw_url=self.raw_url,
            header={"Referer": "https://www.aliyundrive.com/"},
            sign="sig-1",
            provider="AliyundriveOpen",
        )


def make_client(fake: FakeAliyunShare) -> AliyunClient:
    return AliyunClient(
        "RT-0", timeout=5.0, transport=httpx.MockTransport(fake.handler)
    )


# ---- 协议层 -------------------------------------------------------------


async def test_share_token_list_and_walk_flatten_the_share():
    fake = FakeAliyunShare()
    client = make_client(fake)
    try:
        token = await client.share_token("share123", "")
        assert token == "st-1"
        assert fake.share_tokens == ["share123"]
        files = await client.walk_share("share123", token)
        assert [item["rel_path"] for item in files] == ["Season 01/S01E01.mkv"]
        assert files[0]["share_fid"] == "sf-1"
        assert files[0]["share_token"] == "st-1"
        assert files[0]["size"] == 500
    finally:
        await client.aclose()


async def test_share_root_borrows_the_only_item_as_the_title():
    """阿里云盘不给分享标题（get_share_by_anonymous 已 404）：只有一个文件就拿它当名字。"""

    fake = FakeAliyunShare()
    fake.share_files = [
        {"file_id": "sf-zip", "name": "Terrain Mixer v3.1.3.zip", "type": "file", "size": 66}
    ]
    client = make_client(fake)
    try:
        title, root = await client.share_root("share123", "st-1")
        assert title == "Terrain Mixer v3.1.3"
        assert root == "root"
    finally:
        await client.aclose()


async def test_share_root_falls_back_to_the_share_id():
    fake = FakeAliyunShare()
    fake.share_files = [
        {"file_id": "sf-a", "name": "第一季", "type": "folder"},
        {"file_id": "sf-b", "name": "第二季", "type": "folder"},
    ]
    client = make_client(fake)
    try:
        title, _root = await client.share_root("9YYVg9NWKmr", "st-1")
        assert title == "阿里分享 9YYVg9NWKmr"
    finally:
        await client.aclose()


async def test_save_share_reads_the_inner_status_not_the_outer_200():
    """外层永远 200；真正的结果在内层 status 上，201 才算转存成功。"""

    fake = FakeAliyunShare()
    client = make_client(fake)
    try:
        fids = await client.save_share(
            "share123", "st-1", [{"share_fid": "sf-1", "share_token": "st-1"}], "dir1"
        )
        assert fids == ["own-f1"]
        sent = fake.copied[0]["body"]
        assert sent["file_id"] == "sf-1"
        assert sent["share_id"] == "share123"
        assert sent["to_parent_file_id"] == "dir1"
        assert sent["auto_rename"] is True
        assert fake.copied[0]["url"] == "/file/copy"

        fake.batch_inner_status = 400
        fake.batch_message = "空间不足"
        with pytest.raises(AliyunError) as err:
            await client.save_share("share123", "st-1", [{"share_fid": "sf-2"}], "dir1")
        assert "转存失败" in str(err.value)
        assert "空间不足" in str(err.value)
    finally:
        await client.aclose()


async def test_delete_goes_straight_past_the_recyclebin():
    """阿里的回收站占容量，所以转存副本一律彻底删：先 `/v2/file/delete`，不碰回收站。"""

    fake = FakeAliyunShare()
    client = make_client(fake)
    try:
        await client.delete(["own-f1", "dir2"])
        assert fake.deleted == ["own-f1", "dir2"]
        assert fake.trashed == []
    finally:
        await client.aclose()


async def test_trash_is_kept_as_a_manual_escape_hatch():
    """想手工恢复的时候还能走回收站（`trash()` 保留着，只是流水线不用它）。"""

    fake = FakeAliyunShare()
    client = make_client(fake)
    try:
        await client.trash(["own-f1"])
        assert fake.trashed == ["own-f1"]
        assert fake.deleted == []
    finally:
        await client.aclose()


async def test_ensure_dir_creates_one_level_at_a_time():
    fake = FakeAliyunShare()
    client = make_client(fake)
    try:
        fid = await client.ensure_dir("mfid", "pan_download/分享测试")
        assert fid == "dir2"
        assert fake.created_dirs == [("mfid", "pan_download"), ("dir1", "分享测试")]
    finally:
        await client.aclose()


# ---- 流水线 -------------------------------------------------------------


def make_config(tmp_path: Path, *, mount: str = "/薛成韵-阿里云盘") -> Config:
    return Config(
        openlist_base_url="http://ol.local:5255",
        openlist_token="alist-test",
        db_path=tmp_path / "pool.db",
        poll_interval=0,
        max_attempts=2,
        retry_backoff=0,
        default_aria2="NAS",
        aria2={"NAS": Aria2Conf(name="NAS", rpc_url="http://aria2/jsonrpc", dest_dir="/dl")},
        drives={
            "ali": DriveConf(
                key="ali",
                mount=mount,
                provider="aliyun",
                refresh_token="RT-9",
            )
        },
    )


def build(cfg: Config, *, openlist=None):
    store = Store(cfg.db_path)
    fake_aria = FakeAria2()
    fake_ali = FakeAliyunShare()
    account = AliyunAccount(
        "ali", make_client(fake_ali), root_fid="0"
    )
    aria = Aria2Client(
        cfg.aria2["NAS"].rpc_url, "", transport=httpx.MockTransport(fake_aria.handler)
    )
    worker = Worker(cfg, store, openlist, {"NAS": aria}, aliyuns={"ali": account})
    return store, worker, fake_aria, fake_ali


def add_share_job(store: Store, *, name: str = "分享测试") -> str:
    job_id = store.create_job(
        drive="ali",
        mount="",
        subpath="",
        name=name,
        delete_after="cloud",
        share_id="share123",
        share_pwd="",
        provider="aliyun",
        share_root_fid="root",
    )
    store.add_share_entries(
        job_id,
        [
            {
                "rel_path": "Season 01/S01E01.mkv",
                "name": "S01E01.mkv",
                "size": 500,
                "share_fid": "sf-1",
                "share_token": "st-1",
            }
        ],
    )
    return job_id


def _events(store: Store, job_id: str) -> str:
    return " ".join(str(row["message"]) for row in store.list_events(job_id=job_id))


async def test_aliyun_share_transfers_then_hands_the_copy_to_aria2(tmp_path):
    cfg = make_config(tmp_path)
    openlist = FakeMountOpenList()
    store, worker, fake_aria, fake_ali = build(cfg, openlist=openlist)
    try:
        job_id = add_share_job(store)
        await worker.tick()

        entry = store.list_entries(job_id=job_id)[0]
        assert entry["status"] == db.STATUS_QUEUED
        # 走的是本项目自己取的阿里直链，不是 OpenList 的代理
        assert entry["via"] == VIA_ALIYUN
        assert entry["cloud_fid"] == "own-f1"
        # 转存根认的是挂载点对应的网盘目录（驱动名要给一族，见下一条）
        assert [call[0] for call in openlist.calls] == ["/薛成韵-阿里云盘"]
        # 驱动名要给一族：这份配置在 OpenList 里是 AliyundriveOpen，不是 Aliyundrive
        assert "AliyundriveOpen" in openlist.calls[0][1]
        assert fake_ali.created_dirs[0] == ("mfid", "pan_download")
        assert fake_ali.created_dirs[1] == ("dir1", "分享测试")
        uri = fake_aria.tasks["g1"]["files"][0]["uris"][0]["uri"]
        assert uri.startswith("https://cn-beijing-data.aliyundrive.net/own-f1")
        header = fake_aria.tasks["g1"]["options"]["header"]
        assert "Referer: https://www.aliyundrive.com/" in header
        assert any(item.startswith("User-Agent: Mozilla/5.0") for item in header)
        # 转存根记到「<转存目录>/<任务名>」这一级，收尾时整棵删掉
        assert store.get_job(job_id)["transfer_fid"] == "dir2"
        assert "已转存到自己的盘" in _events(store, job_id)
    finally:
        store.close()


async def test_aliyun_share_video_without_a_direct_link_falls_back_to_openlist(tmp_path):
    """阿里连自己盘里的副本都不一定给直链（真机：7.84 GB 的 4K mp4，`url`/`cdn_url` 全空）。

    副本这时候已经躺在「挂载/转存目录/任务名」下，OpenList 换得出 CDN 直链，所以和挂载
    那条路一样降级到它：记一条 warn，文件接着下，不把整个任务算成「取链失败」。
    """

    cfg = make_config(tmp_path)
    openlist = FakeTransferredOpenList()
    store, worker, fake_aria, fake_ali = build(cfg, openlist=openlist)
    try:
        job_id = add_share_job(store)
        fake_ali.no_link = True
        await worker.tick()

        entry = store.list_entries(job_id=job_id)[0]
        assert entry["status"] == db.STATUS_QUEUED
        assert entry["error"] == ""
        # 转存照做，副本还是这个文件号；只是换链交给了 OpenList
        assert entry["cloud_fid"] == "own-f1"
        assert entry["via"] == VIA_DIRECT
        assert openlist.paths == ["/薛成韵-阿里云盘/pan_download/分享测试/Season 01/S01E01.mkv"]
        assert fake_aria.tasks["g1"]["files"][0]["uris"][0]["uri"] == openlist.raw_url
        said = _events(store, job_id)
        assert "直链" in said
        assert "改走 OpenList 流量" in said
    finally:
        store.close()


async def test_aliyun_share_in_openlist_mode_hands_the_copy_to_openlist(tmp_path):
    """B2：转存到 OpenList 看得见的位置，让 OpenList 换链（2026-11-29 真机验过同一条路）。"""

    cfg = make_config(tmp_path)
    openlist = FakeTransferredOpenList()
    store, worker, fake_aria, fake_ali = build(cfg, openlist=openlist)
    try:
        job_id = add_share_job(store)
        store.update_job(job_id, link_mode=LINK_MODE_OPENLIST)
        await worker.tick()

        entry = store.list_entries(job_id=job_id)[0]
        assert entry["status"] == db.STATUS_QUEUED
        # 地址是 OpenList 给的，不是本项目自己向阿里要的
        assert entry["via"] == VIA_DIRECT
        assert entry["cloud_fid"] == "own-f1"
        # 交给 OpenList 的路径 = 挂载点 + pan_download + 任务名 + 分享里的相对路径
        assert openlist.paths == ["/薛成韵-阿里云盘/pan_download/分享测试/Season 01/S01E01.mkv"]
        # 刚转存出来的文件，第一次取链要带 refresh，否则 OpenList 的目录缓存看不见
        assert openlist.refreshes == [True]
        assert fake_aria.tasks["g1"]["files"][0]["uris"][0]["uri"] == openlist.raw_url
    finally:
        store.close()


async def test_aliyun_share_after_a_restart_still_falls_back_to_openlist(tmp_path):
    """服务重启后再点「继续」：副本已经在，转存那步被跳过，挂载点得现问一次 OpenList。

    以前 `_link_transferred` 只认转存那一步留下的 `_share_bases`，重启后那张表是空的，
    降级会卡在「OpenList 里找不到挂载点」——真机 2026-11-29 23:01 就这么失败过一次。
    """

    cfg = make_config(tmp_path)
    openlist = FakeTransferredOpenList()
    store, worker, fake_aria, fake_ali = build(cfg, openlist=openlist)
    try:
        job_id = add_share_job(store)
        fake_ali.no_link = True
        # 上一轮（重启前）已经转存过：副本文件号在条目上，转存根在任务上
        store.update_job(job_id, transfer_fid="dir2")
        entry = store.list_entries(job_id=job_id)[0]
        store.update_entry(
            entry["id"], cloud_fid="own-f1", status=db.STATUS_PENDING, attempts=0, error=""
        )

        await worker.tick()

        entry = store.list_entries(job_id=job_id)[0]
        assert entry["status"] == db.STATUS_QUEUED
        # 挂载点这里现问了一次（重启后 `_share_bases` 是空的）
        assert [call[0] for call in openlist.calls] == ["/薛成韵-阿里云盘"]
        assert fake_aria.tasks["g1"]["files"][0]["uris"][0]["uri"] == openlist.raw_url
        assert "改走 OpenList 流量" in _events(store, job_id)
    finally:
        store.close()


async def test_aliyun_share_download_deletes_the_copy_and_the_transfer_dir(tmp_path):
    cfg = make_config(tmp_path)
    store, worker, fake_aria, fake_ali = build(cfg, openlist=FakeMountOpenList())
    try:
        job_id = add_share_job(store)
        await worker.tick()
        fake_aria.finish("g1")
        await worker.tick()

        entry = store.list_entries(job_id=job_id)[0]
        assert entry["status"] == db.STATUS_CLEANED
        assert entry["cloud_state"] == db.CLOUD_DELETED
        # 副本彻底删掉（不进回收站：回收站占容量），接着转存根目录也一起删
        assert fake_ali.deleted == ["own-f1", "dir2"]
        assert fake_ali.trashed == []
        assert store.get_job(job_id)["transfer_fid"] == ""
        assert "转存目录已清空" in _events(store, job_id)
    finally:
        store.close()


async def test_aliyun_share_without_an_account_says_which_credential_is_missing(tmp_path):
    """账号没连上时要说清缺的是 refresh_token，而不是空指针或一句"未知错误"。"""

    cfg = make_config(tmp_path)
    store, worker, _aria, _fake = build(cfg, openlist=FakeMountOpenList())
    worker.aliyuns = {}
    try:
        job_id = add_share_job(store)
        await worker.tick()
        entry = store.list_entries(job_id=job_id)[0]
        assert entry["status"] in (db.STATUS_RETRY, db.STATUS_FAILED)
        assert "refresh_token" in entry["error"]
    finally:
        store.close()


async def test_transfer_without_a_mount_still_lands_under_the_account_root(tmp_path):
    """没有 OpenList 可比对时退回账号根：宁可建在根下，也不要静默丢转存目录。"""

    cfg = make_config(tmp_path)
    store, worker, _aria, fake_ali = build(cfg, openlist=None)
    try:
        job_id = add_share_job(store)
        await worker.tick()
        assert fake_ali.created_dirs[0] == ("root", "pan_download")
        assert store.list_entries(job_id=job_id)[0]["status"] == db.STATUS_QUEUED
    finally:
        store.close()


# ---- 网页那一层 ---------------------------------------------------------


def test_share_parse_accepts_an_aliyun_link_once_a_token_is_there(tmp_path):
    from pandl.server import create_app

    cfg = make_config(tmp_path)
    client = TestClient(create_app(cfg))
    data = client.get(
        "/api/shares/parse", params={"url": "https://www.alipan.com/s/AbCdEf12345"}
    ).json()
    assert data["provider"] == "aliyun"
    assert data["ready"] is True
    assert "转存" in data["message"]
    assert "阿里云盘" in data["message"]


def test_share_parse_without_a_token_points_at_the_qr_login(tmp_path):
    from pandl.server import create_app

    cfg = make_config(tmp_path)
    cfg.drives["ali"] = DriveConf(key="ali", mount="/阿里", provider="aliyun")
    client = TestClient(create_app(cfg))
    data = client.get(
        "/api/shares/parse", params={"url": "https://www.alipan.com/s/AbCdEf12345"}
    ).json()
    assert data["ready"] is False
    assert "refresh_token" in data["message"]
    assert "扫码" in data["message"]


def test_inspect_lists_the_files_of_an_aliyun_share(tmp_path):
    """网盘页「测一下」：粘贴阿里分享，得真能列出里面有什么。"""

    from pandl.server import create_app

    cfg = make_config(tmp_path)
    app = create_app(cfg)
    client = TestClient(app)
    fake = FakeAliyunShare()
    state = app.state.pandl
    state.aliyuns["ali"] = AliyunAccount("ali", make_client(fake), root_fid="0")
    data = client.get(
        "/api/shares/inspect", params={"url": "https://www.alipan.com/s/AbCdEf12345"}
    ).json()
    assert data["ok"] is True and data["supported"] is True
    assert data["files"] == 1
    assert data["sample"] == ["Season 01/S01E01.mkv"]
    assert data["account"] == "ali"
    assert "cred_source" in data


async def test_copy_cleanup_falls_back_to_openlist_when_the_account_refuses(tmp_path):
    """账号自己的删除接口失灵时让 OpenList 代删：两条路都不往回收站里放东西。"""

    cfg = make_config(tmp_path)
    openlist = FakeMountOpenList()
    store, worker, fake_aria, fake_ali = build(cfg, openlist=openlist)
    fake_ali.delete_fails = True
    try:
        job_id = add_share_job(store)
        await worker.tick()
        fake_aria.finish("g1")
        await worker.tick()

        entry = store.list_entries(job_id=job_id)[0]
        assert entry["status"] == db.STATUS_CLEANED
        assert entry["cloud_state"] == db.CLOUD_DELETED
        # 原生那条路先试过（两次：副本 + 转存目录），失败后交给 OpenList
        assert fake_ali.deleted == ["own-f1", "dir2"]
        assert openlist.removed == [
            "/薛成韵-阿里云盘/pan_download/分享测试/Season 01/S01E01.mkv",
            "/薛成韵-阿里云盘/pan_download/分享测试",
        ]
        assert "走 OpenList" in _events(store, job_id)
        assert store.get_job(job_id)["transfer_fid"] == ""
    finally:
        store.close()
