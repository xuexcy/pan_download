"""天翼云盘分享：匿名读元信息 → 列目录 → 批处理转存 → 副本换直链 → 下完删。

天翼和夸克/阿里有三处不一样，这份测试各盯一遍：

- 分享元信息和目录列表是**匿名**接口（`cloud.189.cn/api/open/share/*`），但取链和转存
  要用自己的登录会话（`api.cloud.189.cn` + SessionKey 签名）；
- `listShareDir` 必须同时给 `fileId` 和 `shareDirFileId`，少一个就 400；
- 转存/删除都是**异步批处理任务**：`/portal/createBatchTask.action` 拿 taskId，
  `/portal/checkBatchTask.action` 轮询到 `taskStatus=4`，回来的任务里不带新文件号，
  所以新副本只能靠"转存前后各列一次目录"认出来。

B5（不转存直读分享）已经验过能取到链，但那一路还没接进任务流程，见
docs/pan_progress/tianyi.md。
"""

from __future__ import annotations

import json
from pathlib import Path
from urllib.parse import parse_qs

import httpx
import pytest
from fastapi.testclient import TestClient

from pandl.api.tianyi_api import (
    SHARE_PAGE,
    TianyiClient,
    parse_share_dir,
    parse_share_info,
)
from pandl.api.aria2_api import Aria2Client
from pandl.infra import db
from pandl.infra.config import Aria2Conf, Config, DriveConf
from pandl.infra.db import Store
from pandl.pool.pipeline import VIA_TIANYI, Worker
from pandl.pool.tianyi_account import TianyiAccount

from test_pipeline import FakeAria2

SHARE_CODE = "QrAJbeZjaIBn"
SHARE_ID = "12392119167807"
SHARE_ROOT = "923453225919758141"
SEASON = "823453225919758144"
EPISODE = "123453225919758186"

SHARE_VO = f"""<?xml version="1.0" encoding="UTF-8"?>
<shareVO>
  <shareId>{SHARE_ID}</shareId>
  <fileId>{SHARE_ROOT}</fileId>
  <fileName>Amazing Night S02</fileName>
  <isFolder>true</isFolder>
  <shareMode>3</shareMode>
  <shareType>1</shareType>
  <needAccessCode>1</needAccessCode>
</shareVO>"""


def _listing(folders=(), files=(), count=None) -> str:
    parts = [
        f"<id>{fid}</id><name>{name}</name>" for fid, name in folders
    ]
    body = "".join(f"<folder>{part}</folder>" for part in parts)
    for fid, name, size in files:
        body += f"<file><id>{fid}</id><name>{name}</name><size>{size}</size></file>"
    total = count if count is not None else len(folders) + len(files)
    return f"<listFiles><fileList><count>{total}</count>{body}</fileList></listFiles>"


class FakeTianyiShare:
    """假装天翼云盘：分享里一集 mkv，转存后自己盘里多一份副本，副本才有直链。"""

    def __init__(self) -> None:
        self.calls: list[str] = []
        self.tree: dict[str, list[dict]] = {"-11": []}
        self.made_dirs: list[tuple[str, str]] = []
        self.tasks: list[dict] = []
        self.purged: list[str] = []
        self.recycle_fails = False
        self.deleted: list[str] = []
        self.share_dir_queries: list[dict] = []
        self.seq = 0
        self.task_failed = False
        self._next = 1

    def _fid(self, prefix: str) -> str:
        self.seq += 1
        return f"{prefix}{self.seq}"

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        self.calls.append(f"{request.method} {path}")
        query = parse_qs(request.url.query.decode())
        form = parse_qs(request.content.decode()) if request.content else {}
        params = {**query, **form}

        # —— 匿名的那一半：分享元信息与目录 ——
        if path == "/api/open/share/getShareInfoByCode.action":
            return httpx.Response(200, text=SHARE_VO)
        if path == "/api/open/share/listShareDir.action":
            self.share_dir_queries.append(params)
            # fileId 和 shareDirFileId 必须一致，否则真实接口回 400 InvalidArgument
            if params.get("fileId") != params.get("shareDirFileId"):
                return httpx.Response(
                    400, json={"errorCode": "InvalidArgument", "errorMsg": "shareDirFileId"}
                )
            fid = (params.get("fileId") or [""])[0]
            if fid == SHARE_ROOT:
                return httpx.Response(200, text=_listing(folders=[(SEASON, "Season 1")]))
            if fid == SEASON:
                return httpx.Response(
                    200, text=_listing(files=[(EPISODE, "S02E01.mkv", 4445233482)])
                )
            return httpx.Response(200, text=_listing())

        # —— 自己盘的那一半：签名接口 ——
        if path == "/getSessionForPC.action":
            return httpx.Response(
                200,
                json={
                    "res_code": 0,
                    "sessionKey": "sk-1",
                    "sessionSecret": "ss-1",
                    "familySessionKey": "fk-1",
                    "familySessionSecret": "fs-1",
                },
            )
        if path == "/listFiles.action":
            folder = (params.get("folderId") or ["-11"])[0]
            items = self.tree.get(folder, [])
            dirs = [i for i in items if i["dir"]]
            files = [i for i in items if not i["dir"]]
            return httpx.Response(
                200,
                json={
                    "res_code": 0,
                    "fileListAO": {
                        "count": len(items),
                        "fileList": [
                            {"id": i["id"], "name": i["name"], "size": i["size"]} for i in files
                        ],
                        "folderList": [{"id": d["id"], "name": d["name"]} for d in dirs],
                    },
                },
            )
        if path == "/createFolder.action":
            parent = (params.get("parentFolderId") or ["-11"])[0]
            name = (params.get("folderName") or [""])[0]
            self.made_dirs.append((parent, name))
            fid = self._fid("dir")
            self.tree.setdefault(parent, []).append({"id": fid, "name": name, "dir": True})
            self.tree.setdefault(fid, [])
            return httpx.Response(200, json={"res_code": 0, "id": fid, "name": name})
        if path == "/portal/createBatchTask.action":
            kind = (params.get("type") or [""])[0]
            infos = json.loads((params.get("taskInfos") or ["[]"])[0])
            task_id = f"task-{self._next}"
            self._next += 1
            self.tasks.append(
                {
                    "type": kind,
                    "infos": infos,
                    "target": (params.get("targetFolderId") or [""])[0],
                    "share_id": (params.get("shareId") or [""])[0],
                    "task_id": task_id,
                }
            )
            if kind == "SHARE_SAVE":
                target = (params.get("targetFolderId") or ["-11"])[0]
                for info in infos:
                    fid = self._fid("own")
                    self.tree.setdefault(target, []).append(
                        {
                            "id": fid,
                            "name": info["fileName"],
                            "size": 4445233482,
                            "dir": False,
                        }
                    )
            elif kind == "DELETE":
                for info in infos:
                    self.deleted.append(info["fileId"])
            elif kind == "CLEAR_RECYCLE":
                if self.recycle_fails:
                    return httpx.Response(200, json={"res_code": 0, "taskId": task_id})
                for info in infos:
                    self.purged.append(info["fileId"])
            return httpx.Response(200, json={"res_code": 0, "taskId": task_id})
        if path == "/portal/checkBatchTask.action":
            if self.task_failed or (
                self.recycle_fails and (params.get("type") or [""])[0] == "CLEAR_RECYCLE"
            ):
                return httpx.Response(
                    200, json={"res_code": 0, "taskStatus": 4, "failedCount": 1}
                )
            return httpx.Response(
                200, json={"res_code": 0, "taskStatus": 4, "failedCount": 0, "successedCount": 1}
            )
        if path == "/getFileDownloadUrl.action":
            fid = (params.get("fileId") or [""])[0]
            if fid == EPISODE and not (params.get("shareId") or [""])[0]:
                return httpx.Response(400, json={"res_code": "InvalidArgument", "res_message": "shareId"})
            return httpx.Response(
                200, json={"res_code": 0, "fileDownloadUrl": f"https://api.cloud.189.cn/down/{fid}"}
            )
        if path.startswith("/down/"):
            return httpx.Response(
                302, headers={"Location": "https://media.example.ctyunxs.cn/ep.mp4"}
            )
        if request.url.host == "media.example.ctyunxs.cn":
            return httpx.Response(200, content=b"mp4")
        return httpx.Response(404, json={"errorCode": "NotFound"})


def make_client(fake: FakeTianyiShare) -> TianyiClient:
    return TianyiClient("AT-0", "RT-0", timeout=5.0, transport=httpx.MockTransport(fake.handler))


# ---- 协议层 -------------------------------------------------------------


def test_share_info_reads_the_share_vo():
    info = parse_share_info(SHARE_VO)
    assert info["share_id"] == SHARE_ID
    assert info["file_id"] == SHARE_ROOT
    assert info["file_name"] == "Amazing Night S02"
    assert info["is_folder"] is True
    assert info["share_mode"] == "3"


def test_share_dir_reads_folders_and_files():
    found = parse_share_dir(_listing(folders=[("d1", "Season 1")], files=[("f1", "a.mkv", 9)]))
    assert [item["name"] for item in found["items"]] == ["Season 1", "a.mkv"]
    assert found["items"][0]["dir"] is True
    assert found["items"][1]["size"] == 9


async def test_walk_share_flattens_the_tree():
    fake = FakeTianyiShare()
    client = make_client(fake)
    try:
        token = await client.share_token(SHARE_CODE, "")
        title, root = await client.share_root(SHARE_CODE, token)
        files = await client.walk_share(SHARE_CODE, token, root_fid=root)
    finally:
        await client.aclose()
    # 天翼没有单独的分享标题接口，标题就用元信息里的 fileName
    assert title == "Amazing Night S02"
    assert root == SHARE_ROOT
    assert [item["rel_path"] for item in files] == ["Season 1/S02E01.mkv"]
    assert files[0]["share_fid"] == EPISODE
    assert files[0]["size"] == 4445233482
    # 转存要用它当 srcParentId
    assert files[0]["parent_fid"] == SEASON
    # 两层都带上了"目录自己的编号"——少一个真接口就 400
    assert len(fake.share_dir_queries) == 2


async def test_share_list_pages_until_the_count_is_reached():
    """`<count>` 说还有下一批就继续翻页：一页没凑齐也能接着要。"""

    fake = FakeTianyiShare()
    handler = fake.handler

    def paged(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/open/share/listShareDir.action":
            page = (parse_qs(request.url.query.decode()).get("pageNum") or ["1"])[0]
            if page == "1":
                return httpx.Response(
                    200, text=_listing(files=[(EPISODE, "a.mkv", 1)], count=2)
                )
            return httpx.Response(200, text=_listing(files=[("f2", "b.mkv", 2)], count=2))
        return handler(request)

    client = TianyiClient("AT-0", "RT-0", timeout=5.0, transport=httpx.MockTransport(paged))
    try:
        items = await client.share_list(SHARE_CODE, "-")
    finally:
        await client.aclose()
    assert [item["name"] for item in items] == ["a.mkv", "b.mkv"]


async def test_save_share_finds_the_new_copy_by_listing_twice():
    fake = FakeTianyiShare()
    client = make_client(fake)
    try:
        token = await client.share_token(SHARE_CODE, "")
        target = await client.create_dir("-11", "pan_download")
        files = await client.walk_share(SHARE_CODE, token, root_fid=SHARE_ROOT)
        fids = await client.save_share(SHARE_CODE, token, files[:1], target)
        # 服务端保留原名，所以副本就看名字；新编号只能靠前后对比认出来
        assert fids == ["own2"]
        sent = fake.tasks[0]
        assert sent["type"] == "SHARE_SAVE"
        assert sent["share_id"] == SHARE_ID
        assert sent["target"] == target
        assert sent["infos"][0] == {
            "fileId": EPISODE,
            "fileName": "S02E01.mkv",
            "isFolder": 0,
            "srcParentId": SEASON,
        }
    finally:
        await client.aclose()


async def test_save_share_reports_a_failed_task():
    from pandl.api.tianyi_api import TianyiError

    fake = FakeTianyiShare()
    fake.task_failed = True
    client = make_client(fake)
    try:
        token = await client.share_token(SHARE_CODE, "")
        files = await client.walk_share(SHARE_CODE, token, root_fid=SHARE_ROOT)
        with pytest.raises(TianyiError) as err:
            await client.save_share(SHARE_CODE, token, files[:1], "-11")
    finally:
        await client.aclose()
    assert err.value.code == "TASK_FAILED"


async def test_delete_also_wipes_the_copy_out_of_the_recyclebin():
    """天翼的回收站占容量：删完得再补一刀 `CLEAR_RECYCLE`，否则副本还压着盘位。"""

    fake = FakeTianyiShare()
    client = make_client(fake)
    try:
        await client.delete(["f1"])
    finally:
        await client.aclose()
    assert fake.deleted == ["f1"]
    assert fake.purged == ["f1"]


async def test_delete_survives_a_recyclebin_that_will_not_empty():
    """回收站里没有它（或者清空失败）不该让删除本身算失败。"""

    fake = FakeTianyiShare()
    fake.recycle_fails = True
    client = make_client(fake)
    try:
        await client.delete(["f1"])
    finally:
        await client.aclose()
    assert fake.deleted == ["f1"]


async def test_delete_sends_a_batch_task_with_only_the_file_id():
    fake = FakeTianyiShare()
    client = make_client(fake)
    try:
        fid = await client.create_dir("-11", "tmp")
        await client.delete([fid])
    finally:
        await client.aclose()
    assert fake.deleted == [fid]
    assert fake.tasks[0] == {
        "type": "DELETE",
        "infos": [{"fileId": fid}],
        "target": "",
        "share_id": "",
        "task_id": "task-1",
    }


async def test_create_dir_walks_one_level_at_a_time():
    fake = FakeTianyiShare()
    client = make_client(fake)
    try:
        fid = await client.ensure_dir("-11", "pan_download/分享测试")
        again = await client.ensure_dir("-11", "pan_download/分享测试")
    finally:
        await client.aclose()
    # 第二遍全命中，不该再建目录
    assert fake.made_dirs == [("-11", "pan_download"), ("dir1", "分享测试")]
    assert fid == again == "dir2"


async def test_share_download_url_asks_with_the_internal_share_id():
    """B5 那条路：拿自己的会话问分享里的文件，接口要的是内部 shareId（不是链接里的 code）。"""

    fake = FakeTianyiShare()
    client = make_client(fake)
    try:
        await client.share_token(SHARE_CODE, "")
        url = await client.share_download_url(EPISODE, SHARE_CODE)
    finally:
        await client.aclose()
    assert url == "https://media.example.ctyunxs.cn/ep.mp4"


# ---- 流水线 -------------------------------------------------------------


def make_config(tmp_path: Path, *, mount: str = "/薛成韵-天翼云盘") -> Config:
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
            "ty": DriveConf(
                key="ty",
                mount=mount,
                provider="tianyi",
                access_token="AT-0",
                refresh_token="RT-0",
            )
        },
    )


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


def build(cfg: Config, *, openlist=None):
    store = Store(cfg.db_path)
    fake_aria = FakeAria2()
    fake_ty = FakeTianyiShare()
    account = TianyiAccount("ty", make_client(fake_ty), root_fid="-11")
    aria = Aria2Client(
        cfg.aria2["NAS"].rpc_url, "", transport=httpx.MockTransport(fake_aria.handler)
    )
    worker = Worker(cfg, store, openlist, {"NAS": aria}, tianyis={"ty": account})
    return store, worker, fake_aria, fake_ty


def add_share_job(store: Store, *, name: str = "分享测试") -> str:
    job_id = store.create_job(
        drive="ty",
        mount="",
        subpath="",
        name=name,
        delete_after="cloud",
        share_id=SHARE_CODE,
        share_pwd="",
        provider="tianyi",
        share_root_fid=SHARE_ROOT,
    )
    store.add_share_entries(
        job_id,
        [
            {
                "rel_path": "Season 1/S02E01.mkv",
                "name": "S02E01.mkv",
                "size": 4445233482,
                "share_fid": EPISODE,
                "share_token": "-",
            }
        ],
    )
    return job_id


def _events(store: Store, job_id: str) -> str:
    return " ".join(str(row["message"]) for row in store.list_events(job_id=job_id))


async def test_tianyi_share_transfers_then_hands_the_copy_to_aria2(tmp_path):
    cfg = make_config(tmp_path)
    openlist = FakeMountOpenList()
    store, worker, fake_aria, fake_ty = build(cfg, openlist=openlist)
    try:
        job_id = add_share_job(store)
        await worker.tick()

        entry = store.list_entries(job_id=job_id)[0]
        assert entry["status"] == db.STATUS_QUEUED
        # 走的是本项目自己取的天翼直链，不是 OpenList 代理
        assert entry["via"] == VIA_TIANYI
        assert entry["cloud_fid"].startswith("own")
        # 转存根认的是挂载点对应的网盘目录，驱动名要给一族（189CloudPC 是 OpenList 的叫法）
        assert [call[0] for call in openlist.calls] == ["/薛成韵-天翼云盘"]
        assert "189CloudPC" in openlist.calls[0][1]
        assert fake_ty.made_dirs[0] == ("mfid", "pan_download")
        assert fake_ty.made_dirs[1] == ("dir1", "分享测试")
        uri = fake_aria.tasks["g1"]["files"][0]["uris"][0]["uri"]
        assert uri == "https://media.example.ctyunxs.cn/ep.mp4"
        header = fake_aria.tasks["g1"]["options"]["header"]
        assert "Referer: https://cloud.189.cn/" in header
        assert any(item.startswith("User-Agent: Mozilla/5.0") for item in header)
        assert store.get_job(job_id)["transfer_fid"] == "dir2"
        assert "已转存到自己的盘" in _events(store, job_id)
    finally:
        store.close()


async def test_tianyi_share_download_deletes_the_copy_and_the_transfer_dir(tmp_path):
    cfg = make_config(tmp_path)
    store, worker, fake_aria, fake_ty = build(cfg, openlist=FakeMountOpenList())
    try:
        job_id = add_share_job(store)
        await worker.tick()
        fake_aria.finish("g1")
        await worker.tick()

        entry = store.list_entries(job_id=job_id)[0]
        assert entry["status"] == db.STATUS_CLEANED
        assert entry["cloud_state"] == db.CLOUD_DELETED
        # 副本先删、再删整个转存目录
        assert len(fake_ty.deleted) == 2
        assert fake_ty.deleted[0].startswith("own")
        assert fake_ty.deleted[1] == "dir2"
        assert "转存副本已删" in _events(store, job_id)
    finally:
        store.close()


async def test_tianyi_share_without_an_account_says_which_credential_is_missing(tmp_path):
    from pandl.api.tianyi_api import TianyiError

    cfg = make_config(tmp_path)
    store, worker, _aria, _fake = build(cfg)
    try:
        job_id = add_share_job(store)
        worker.tianyis = {}
        with pytest.raises(TianyiError) as err:
            await worker._link_share(
                store.list_entries(job_id=job_id)[0],
                store.get_job(job_id),
                cfg.drives["ty"],
            )
    finally:
        store.close()
    assert "天翼云盘分享" in str(err.value)
    assert "会话" in str(err.value)


async def test_purge_takes_the_copy_and_the_transfer_dir(tmp_path):
    """删任务时云端要清干净：目录还在就先看它、再整棵删掉（这里同时盯 `list_dir` 这个别名）。"""

    cfg = make_config(tmp_path)
    store, worker, fake_aria, fake_ty = build(cfg, openlist=FakeMountOpenList())
    try:
        job_id = add_share_job(store)
        await worker.tick()
        fake_aria.finish("g1")
        await worker.tick()  # 下完 + 删副本，任务到 cleaned

        # 让云端副本"又回来了"：模拟上次只删掉一半的情况
        store.update_job(job_id, transfer_fid="dir2")
        cleared, failed = await worker._purge_cloud(store.get_job(job_id))
        assert (cleared, failed) == (1, 0)
        assert store.get_job(job_id)["transfer_fid"] == ""
        assert "dir2" in fake_ty.deleted
    finally:
        store.close()


# ---- 网页那一层 ---------------------------------------------------------


def test_share_parse_accepts_a_tianyi_link_once_a_session_is_there(tmp_path):
    from pandl.server import create_app

    cfg = make_config(tmp_path)
    client = TestClient(create_app(cfg))
    data = client.get(
        "/api/shares/parse", params={"url": f"https://cloud.189.cn/web/share?code={SHARE_CODE}"}
    ).json()
    assert data["provider"] == "tianyi"
    assert data["ready"] is True
    assert "转存" in data["message"]
    assert "天翼云盘" in data["message"]


def test_share_parse_without_a_session_points_at_the_qr_login(tmp_path):
    from pandl.server import create_app

    cfg = make_config(tmp_path)
    cfg.drives["ty"] = DriveConf(key="ty", mount="/天翼", provider="tianyi")
    client = TestClient(create_app(cfg))
    data = client.get(
        "/api/shares/parse", params={"url": f"https://cloud.189.cn/web/share?code={SHARE_CODE}"}
    ).json()
    assert data["ready"] is False
    assert "扫码" in data["message"]


def test_inspect_lists_the_files_of_a_tianyi_share(tmp_path):
    """网盘页「测一下」：粘贴天翼分享，得真能列出里面有什么。"""

    from pandl.server import create_app

    cfg = make_config(tmp_path)
    app = create_app(cfg)
    client = TestClient(app)
    fake = FakeTianyiShare()
    app.state.pandl.tianyis["ty"] = TianyiAccount("ty", make_client(fake), root_fid="-11")
    data = client.get(
        "/api/shares/inspect", params={"url": f"https://cloud.189.cn/web/share?code={SHARE_CODE}"}
    ).json()
    assert data["ok"] is True and data["supported"] is True
    assert data["files"] == 1
    assert data["sample"] == ["Season 1/S02E01.mkv"]
    assert data["account"] == "ty"
    assert data["cred_source"] == "设置里扫码登录的"
