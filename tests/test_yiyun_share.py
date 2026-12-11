"""移动云盘（139）分享：读清单 → 转存 → 换直链 / 不转存直取，两条路各盯一遍。

139 的分享和另外三家都不一样，这份测试盯三件事：

- 分享走的是另一套域名（`share-kd-njs.yun.139.com/yun-share`），**请求体整包 AES 加密**
  （key 是网页里写死的 `PVGDwmcvfs1uV3d1`），回包也常常是密文；
- 分享树里的文件号是 `coID`/`caID`，没有夸克那种 stoken：转存时把「分享者账号」
  当 token 带过去，取直链要在请求体里塞自己的手机号和提取码；
- 转存是异步任务：`data.taskID`（大写 ID）→ 轮询 `queryBatchOprTaskDetail`，
  回来的 `idRspInfo[].rstId` 才是新副本的文件号，不用回目录按名字猜。
"""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from pandl.api.aria2_api import Aria2Client
from pandl.api.openlist_api import LinkInfo
from pandl.api.yiyun_api import (
    SHARE_BASE,
    YiyunClient,
    YiyunError,
    share_decrypt,
    share_encrypt,
)
from pandl.infra import db
from pandl.infra.config import Aria2Conf, Config, DriveConf
from pandl.infra.db import Store
from pandl.pool.pipeline import LINK_MODE_OPENLIST, LINK_MODE_SHARE, VIA_DIRECT, VIA_YIYUN, Worker
from pandl.pool.yiyun_account import YiyunAccount

from test_pipeline import FakeAria2

AUTH = "cGM6MTM2ODY0MjU5MjA6dG9rLWFiYw=="     # base64("pc:13686425920:tok-abc")
ACCOUNT = "13686425920"
SHARE = "2wFGvEyvXaLro"
PWD = "m0a4"
OWNER = "19005069368"
EPISODE = "co-e1"
SEASON = "ca-s1"
HOST = "https://personal-kd-njs.yun.139.com/hcy"


class FakeYiyunShare:
    """假装 139：分享里一集 mkv，转存后自己盘里多一份副本，副本才有直链。"""

    def __init__(self) -> None:
        self.calls: list[str] = []
        self.share_pages: list[dict] = []
        self.saves: list[dict] = []
        self.deleted: list[list[str]] = []
        self.tree: dict[str, list[dict]] = {"/": []}
        self.task_status = "2"
        self.task_reason = "0000"
        self.link_fails = False
        self.bad_password = False
        self._next = 1

    # ---- 假服务器 --------------------------------------------------------
    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        self.calls.append(f"{request.method} {path}")
        if path == "/user/route/qryRoutePolicy":
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "code": "0000",
                    "data": {"routePolicyList": [{"modName": "personal", "httpsUrl": HOST}]},
                },
            )
        if path.startswith("/yun-share/"):
            return self._share(request, path.removeprefix("/yun-share"))
        if path == "/hcy/file/list":
            body = json.loads(request.content)
            items = self.tree.get(str(body.get("parentFileId") or "/"), [])
            return self._ok({"items": items, "nextPageCursor": ""})
        if path == "/hcy/file/create":
            body = json.loads(request.content)
            fid = f"own-{self._next}"
            self._next += 1
            self.tree.setdefault(str(body.get("parentFileId") or "/"), []).append(
                {"fileId": fid, "name": body["name"], "type": "folder", "size": 0}
            )
            self.tree.setdefault(fid, [])
            return self._ok({"fileId": fid})
        if path == "/hcy/file/batchDelete":
            body = json.loads(request.content)
            self.deleted.append([str(fid) for fid in body.get("fileIds") or []])
            return self._ok({"taskId": "del-1"})
        if path == "/hcy/file/getDownloadUrl":
            body = json.loads(request.content)
            if self.link_fails:
                return self._ok({"cdnUrl": ""})
            return self._ok({"cdnUrl": f"https://cdn.example/{body.get('fileId')}?x=1"})
        return httpx.Response(404, json={"success": False, "code": "404", "message": path})

    @staticmethod
    def _ok(data: dict) -> httpx.Response:
        return httpx.Response(200, json={"success": True, "code": "0000", "data": data})

    def _share(self, request: httpx.Request, path: str) -> httpx.Response:
        body = json.loads(share_decrypt(request.content))
        return httpx.Response(200, content=self._reply(path, body))

    def _reply(self, path: str, body: dict) -> bytes:
        if path.endswith("/getOutLinkInfoV6"):
            req = body["getOutLinkInfoReq"]
            self.share_pages.append(req)
            if self.bad_password:
                return share_encrypt(
                    json.dumps({"resultCode": "9188", "desc": "提取码错误"}).encode()
                )
            pcaid = req["pCaID"]
            if pcaid == "root":
                page = {
                    "lkName": "动漫 漫画 软件教程",
                    "owner": OWNER,
                    "caLst": [{"caID": SEASON, "caName": "Season 1"}],
                    "coLst": [],
                    "nextPageCursor": "p2",
                }
                if req.get("nextPageCursor") == "p2":
                    page = {
                        "owner": OWNER,
                        "caLst": [],
                        "coLst": [{"coID": "co-cover", "coName": "cover.jpg", "coSize": 12}],
                        "nextPageCursor": "",
                    }
                return share_encrypt(
                    json.dumps({"resultCode": "0", "data": page}).encode()
                )
            if pcaid == SEASON:
                return share_encrypt(
                    json.dumps(
                        {
                            "resultCode": "0",
                            "data": {
                                "owner": OWNER,
                                "caLst": [],
                                "coLst": [
                                    {"coID": EPISODE, "coName": "S02E01.mkv", "coSize": 4445233482}
                                ],
                            },
                        }
                    ).encode()
                )
            return share_encrypt(
                json.dumps(
                    {"resultCode": "0", "data": {"owner": OWNER, "caLst": [], "coLst": []}}
                ).encode()
            )
        if path.endswith("/createOuterLinkBatchOprTask"):
            req = body["createOuterLinkBatchOprTaskReq"]
            self.saves.append(req)
            target = req["taskInfo"]["newCatalogID"]
            for coid in req["taskInfo"]["contentInfoList"]:
                fid = f"own-{self._next}"
                self._next += 1
                self.tree.setdefault(target, []).append(
                    {"fileId": fid, "name": "S02E01.mkv", "type": "file", "size": 4445233482}
                )
            return share_encrypt(json.dumps({"resultCode": "0", "data": {"taskID": "T-9"}}).encode())
        if path.endswith("/queryBatchOprTaskDetail"):
            rows = [
                {"srcId": EPISODE, "rstId": "own-9", "reason": self.task_reason},
            ]
            return share_encrypt(
                json.dumps(
                    {
                        "resultCode": "0",
                        "data": {
                            "batchOprTask": {"taskStatus": self.task_status, "progress": 100},
                            "contentList": {"idRspInfo": rows},
                        },
                    }
                ).encode()
            )
        if path.endswith("/dlFromOutLinkV3"):
            self.share_pages.append(body["dlFromOutLinkReqV3"])
            return share_encrypt(
                json.dumps(
                    {"resultCode": "0", "data": {"redrUrl": f"https://cdn.example/{EPISODE}?sig=1"}}
                ).encode()
            )
        return share_encrypt(json.dumps({"resultCode": "0", "data": {}}).encode())


def make_client(fake: FakeYiyunShare) -> YiyunClient:
    return YiyunClient(AUTH, account=ACCOUNT, timeout=5.0, transport=httpx.MockTransport(fake.handler))


# ---- 协议层 -------------------------------------------------------------


async def test_share_token_returns_the_owner_and_walk_flattens_the_tree():
    fake = FakeYiyunShare()
    client = make_client(fake)
    try:
        token = await client.share_token(SHARE, PWD)
        assert token == OWNER
        files = await client.walk_share(SHARE, token)
        assert [item["rel_path"] for item in files] == ["cover.jpg", "Season 1/S02E01.mkv"]
        assert files[1]["share_fid"] == EPISODE
        assert files[1]["size"] == 4445233482
        assert files[1]["share_token"] == OWNER
        # 根目录那一层翻了两页（nextPageCursor）
        assert [p["pCaID"] for p in fake.share_pages if "pCaID" in p][:2] == ["root", "root"]
        title, root = await client.share_root(SHARE, token)
        assert (title, root) == ("动漫 漫画 软件教程", "root")
    finally:
        await client.aclose()


async def test_a_wrong_password_is_reported_as_a_wrong_password():
    fake = FakeYiyunShare()
    fake.bad_password = True
    client = make_client(fake)
    try:
        with pytest.raises(YiyunError) as err:
            await client.share_token(SHARE, "nope")
        assert "提取码" in str(err.value)
    finally:
        await client.aclose()


async def test_share_requests_carry_the_encrypted_envelope_and_the_web_headers():
    fake = FakeYiyunShare()
    seen: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.update({k.lower(): v for k, v in request.headers.items()})
        return fake.handler(request)

    client = YiyunClient(AUTH, account=ACCOUNT, transport=httpx.MockTransport(handler))
    try:
        await client.share_token(SHARE, PWD)
        assert seen["x-yun-svc-type"] == "2"
        assert seen["authorization"].startswith("Basic ")
        assert "mcloud-sign" not in seen          # 分享域名不认个人云那套签名
    finally:
        await client.aclose()


async def test_save_share_maps_the_new_fids_back_in_order():
    fake = FakeYiyunShare()
    client = make_client(fake)
    try:
        # 转存前 pipeline 一定先调 share_token（提取码就是那时记下来的）
        await client.share_token(SHARE, PWD)
        root = await client.ensure_dir("/", "pan_download/分享测试")
        fids = await client.save_share(
            SHARE,
            OWNER,
            [{"share_fid": EPISODE, "share_token": OWNER, "name": "S02E01.mkv"}],
            root,
        )
        assert fids == ["own-9"]
        sent = fake.saves[0]
        assert sent["msisdn"] == ACCOUNT
        assert sent["ownerAccount"] == OWNER
        assert sent["taskType"] == 1
        assert sent["taskInfo"]["contentInfoList"] == [EPISODE]
        assert sent["taskInfo"]["newCatalogID"] == root
        assert sent["taskInfo"]["needPassword"] == PWD

        fake.task_reason = "120001002"
        with pytest.raises(YiyunError) as err:
            await client.save_share(
                SHARE, OWNER, [{"share_fid": EPISODE, "share_token": OWNER}], root
            )
        assert "转存被拒" in str(err.value)
    finally:
        await client.aclose()


async def test_ensure_dir_reuses_what_is_already_there():
    fake = FakeYiyunShare()
    client = make_client(fake)
    try:
        first = await client.ensure_dir("/", "pan_download")
        second = await client.ensure_dir("/", "pan_download")
        assert first == second
        assert sum(1 for i in fake.tree["/"] if i["name"] == "pan_download") == 1
    finally:
        await client.aclose()


async def test_share_download_sends_account_and_password():
    fake = FakeYiyunShare()
    client = make_client(fake)
    try:
        url, headers = await client.share_download(EPISODE, SHARE, PWD)
        assert url == f"https://cdn.example/{EPISODE}?sig=1"
        sent = fake.share_pages[-1]
        assert sent["account"] == ACCOUNT
        assert sent["passwd"] == PWD
        assert sent["coIDLst"] == {"item": [EPISODE]}
        assert headers["Referer"] == "https://yun.139.com/"
    finally:
        await client.aclose()


# ---- 流水线 -------------------------------------------------------------

MOUNT = "/薛成韵-中国移动云盘"


def make_config(tmp_path: Path) -> Config:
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
            "mobile": DriveConf(
                key="mobile",
                mount=MOUNT,
                provider="mobile",
                authorization=AUTH,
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
        self.calls.append((mount, tuple(driver) if isinstance(driver, tuple) else (driver,)))
        return self.fid

    async def remove(self, path: str) -> None:
        self.removed.append(path)


class FakeTransferredOpenList(FakeMountOpenList):
    raw_url = "https://ol.example/mount/S02E01.mkv"

    def __init__(self, fid: str = "mfid") -> None:
        super().__init__(fid)
        self.listed: list[str] = []
        self.refreshes: list[bool] = []

    async def list_dir(self, path: str, *, refresh: bool = False) -> list[dict]:
        """刚转存出来的目录 OpenList 还没索引：这里只记谁被刷过。"""

        self.listed.append(path)
        return []

    async def get_link(self, path: str, *, refresh: bool = False) -> LinkInfo:
        self.refreshes.append(bool(refresh))
        return LinkInfo(
            path=path,
            name=path.rsplit("/", 1)[-1],
            size=4445233482,
            raw_url=self.raw_url,
            header={"Referer": "https://yun.139.com/"},
            provider="139Yun",
        )


def build(cfg: Config, *, openlist=None):
    store = Store(cfg.db_path)
    fake = FakeYiyunShare()
    fake_aria = FakeAria2()
    account = YiyunAccount("mobile", make_client(fake))
    aria = Aria2Client(
        cfg.aria2["NAS"].rpc_url, "", transport=httpx.MockTransport(fake_aria.handler)
    )
    worker = Worker(cfg, store, openlist, {"NAS": aria}, yiyuns={"mobile": account})
    return store, worker, fake_aria, fake


def add_share_job(store: Store, *, name: str = "分享测试", link_mode: str = "") -> str:
    job_id = store.create_job(
        drive="mobile",
        mount="",
        subpath="",
        name=name,
        delete_after="cloud",
        share_id=SHARE,
        share_pwd=PWD,
        provider="mobile",
        share_root_fid="root",
    )
    if link_mode:
        store.update_job(job_id, link_mode=link_mode)
    store.add_share_entries(
        job_id,
        [
            {
                "rel_path": "Season 1/S02E01.mkv",
                "name": "S02E01.mkv",
                "size": 4445233482,
                "share_fid": EPISODE,
                "share_token": OWNER,
            }
        ],
    )
    return job_id


def _events(store: Store, job_id: str) -> str:
    return " ".join(str(row["message"]) for row in store.list_events(job_id=job_id))


async def test_mobile_share_transfers_then_hands_the_copy_to_aria2(tmp_path):
    cfg = make_config(tmp_path)
    openlist = FakeMountOpenList()
    store, worker, fake_aria, fake = build(cfg, openlist=openlist)
    try:
        job_id = add_share_job(store)
        await worker.tick()

        entry = store.list_entries(job_id=job_id)[0]
        assert entry["status"] == db.STATUS_QUEUED
        assert entry["via"] == VIA_YIYUN
        assert entry["cloud_fid"] == "own-9"
        # 转存根认的是挂载点对应的网盘目录，驱动名给一族（139Yun/139yun/Yun139）
        assert [call[0] for call in openlist.calls] == [MOUNT]
        assert "139Yun" in openlist.calls[0][1]
        # 转存落点照相对的目录层级一级级建：<转存目录>/<任务名>/<分享里的子目录>
        assert [name for _parent, name in self_dirs(fake)] == [
            "pan_download",
            "分享测试",
            "Season 1",
        ]
        assert store.get_job(job_id)["transfer_fid"] == "own-2"
        uri = fake_aria.tasks["g1"]["files"][0]["uris"][0]["uri"]
        assert uri.startswith("https://cdn.example/own-9")
        # 副本在「我的云盘」里，个人云那条路带的 Referer 是 /w/（分享那条是根路径）
        assert "Referer: https://yun.139.com/w/" in fake_aria.tasks["g1"]["options"]["header"]
        assert "已转存到自己的盘" in _events(store, job_id)
    finally:
        store.close()


def self_dirs(fake: FakeYiyunShare) -> list[tuple[str, str]]:
    made = []
    for fid, items in fake.tree.items():
        for item in items:
            if item["type"] == "folder":
                made.append((fid, item["name"]))
    return made


async def test_mobile_share_in_openlist_mode_hands_the_copy_to_openlist(tmp_path):
    """B2：转存到 OpenList 看得见的位置，让 OpenList 换链。"""

    cfg = make_config(tmp_path)
    openlist = FakeTransferredOpenList()
    store, worker, fake_aria, _fake = build(cfg, openlist=openlist)
    try:
        job_id = add_share_job(store)
        store.update_job(job_id, link_mode=LINK_MODE_OPENLIST)
        await worker.tick()

        entry = store.list_entries(job_id=job_id)[0]
        assert entry["via"] == VIA_DIRECT
        # 原生转存建的目录 OpenList 不知道：取链前要逐级刷一遍（只刷到文件名上层的父目录）
        assert openlist.listed == [
            MOUNT,
            f"{MOUNT}/pan_download",
            f"{MOUNT}/pan_download/分享测试",
            f"{MOUNT}/pan_download/分享测试/Season 1",
        ]
        assert fake_aria.tasks["g1"]["files"][0]["uris"][0]["uri"] == openlist.raw_url
    finally:
        store.close()


async def test_mobile_share_reads_the_share_without_transferring(tmp_path):
    """B5：不转存，直接拿分享里的文件号要链（139 这条实测能拿到 206）。"""

    cfg = make_config(tmp_path)
    store, worker, fake_aria, fake = build(cfg, openlist=FakeMountOpenList())
    try:
        job_id = add_share_job(store, name="不转存", link_mode=LINK_MODE_SHARE)
        await worker.tick()

        entry = store.list_entries(job_id=job_id)[0]
        assert entry["via"] == VIA_YIYUN
        assert entry["cloud_fid"] in ("", None)
        # 一次转存都没发
        assert fake.saves == []
        # 取直链的请求里带了自己的手机号，也带上了任务上的提取码（重启后缓存没了也不怕）
        last = [p for p in fake.share_pages if "coIDLst" in p][-1]
        assert last["account"] == ACCOUNT
        assert last["passwd"] == PWD
        assert fake_aria.tasks["g1"]["files"][0]["uris"][0]["uri"].startswith(
            "https://cdn.example/co-e1"
        )
    finally:
        store.close()


async def test_mobile_share_download_deletes_the_copy_and_the_transfer_dir(tmp_path):
    cfg = make_config(tmp_path)
    store, worker, fake_aria, fake = build(cfg, openlist=FakeMountOpenList())
    try:
        job_id = add_share_job(store)
        await worker.tick()
        fake_aria.finish("g1")
        await worker.tick()

        entry = store.list_entries(job_id=job_id)[0]
        assert entry["status"] == db.STATUS_CLEANED
        assert fake.deleted == [["own-9"], ["own-2"]]
        assert store.get_job(job_id)["transfer_fid"] == ""
        assert "转存目录已清空" in _events(store, job_id)
    finally:
        store.close()


async def test_mobile_share_without_an_account_says_which_credential_is_missing(tmp_path):
    cfg = make_config(tmp_path)
    store, worker, _aria, _fake = build(cfg, openlist=FakeMountOpenList())
    worker.yiyuns = {}
    try:
        job_id = add_share_job(store)
        await worker.tick()
        entry = store.list_entries(job_id=job_id)[0]
        assert entry["status"] in (db.STATUS_RETRY, db.STATUS_FAILED)
        assert "authorization" in entry["error"]
    finally:
        store.close()


def test_share_parse_is_ready_once_the_account_has_authorization(tmp_path):
    """移动分享只要盘上有 authorization 就能建任务：文案里说清落点，不假装能直读。"""

    from fastapi.testclient import TestClient

    from pandl.server import create_app

    cfg = make_config(tmp_path)
    client = TestClient(create_app(cfg))
    data = client.get(
        "/api/shares/parse", params={"url": "https://yun.139.com/shareweb/#/w/i/2wFGvEyvXaLro"}
    ).json()
    assert data["provider"] == "mobile"
    assert data["ready"] is True
    assert "转存" in data["message"] and "pan_download" in data["message"]


def test_share_parse_says_which_credential_is_missing(tmp_path):
    """没有账号时别只回"不支持"：要说清缺的是 authorization，去哪儿拿。"""

    from fastapi.testclient import TestClient

    from pandl.server import create_app

    cfg = make_config(tmp_path)
    cfg.drives["mobile"] = DriveConf(key="mobile", mount="", provider="mobile", authorization="")
    client = TestClient(create_app(cfg))
    data = client.get(
        "/api/shares/parse", params={"url": "https://yun.139.com/shareweb/#/w/i/2wFGvEyvXaLro"}
    ).json()
    assert data["provider"] == "mobile"
    assert data["ready"] is False
    assert "移动云盘" in data["message"] and "扫码" in data["message"]
