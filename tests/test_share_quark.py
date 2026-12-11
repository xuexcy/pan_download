"""夸克分享：转存 → 取链 → 下载 → 删副本 → 收尾清空转存目录。"""

from __future__ import annotations

import json
import time
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from pandl.infra import db
from pandl.api.aria2_api import Aria2Client
from pandl.infra.config import Aria2Conf, Config, DriveConf
from pandl.infra.db import Store
from pandl.api.openlist_api import LinkInfo
from pandl.pool.pipeline import (
    LINK_MODE_OPENLIST,
    VIA_DIRECT,
    VIA_PROXY,
    VIA_QUARK,
    Worker,
)
from pandl.pool.quark_account import QuarkAccount

from test_pipeline import FakeAria2


class FakeQuarkShare:
    """假装夸克：分享里有一集，转存后自己盘里多一份副本，直链给 download_url。"""

    def __init__(self) -> None:
        self.save_error: str = ""
        self.calls: list[str] = []
        self.deleted: list[list[str]] = []
        self.dir_seq = 0
        self.dir_parents: list[str] = []  # 每次建目录挂在哪一级（"0" = 账号根）
        self.created_dirs: list[str] = []  # 建出来的目录名，按顺序
        self.saved_dirs: list[str] = []  # 每次转存落到了哪个目录 fid
        self.strict_tokens = False
        self.walk_delay = 0.0   # 秒：把「读分享」拖慢，才看得清请求先回、清单后到

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        self.calls.append(f"{request.method} {path}")
        ok = lambda data: httpx.Response(200, json={"status": 200, "code": 0, "data": data})

        if path == "/1/clouddrive/share/sharepage/token":
            return ok({"stoken": "st-123"})

        if path == "/1/clouddrive/share/sharepage/detail":
            if self.walk_delay:
                time.sleep(self.walk_delay)
            pdir = request.url.params.get("pdir_fid")
            if pdir == "0":
                return ok(
                    {
                        "share": {"title": "测试分享", "fid_list": ["sr"]},
                        "list": [{"fid": "sd1", "file_name": "Season 01", "dir": True, "size": 0}],
                    }
                )
            return ok(
                {
                    "share": {"title": "测试分享", "fid_list": ["sr"]},
                    "list": [
                        {
                            "fid": "sf1",
                            "file_name": "S01E01.mkv",
                            "dir": False,
                            "size": 500,
                            "share_fid_token": "tok-1",
                        }
                    ],
                }
            )

        if path == "/1/clouddrive/file/sort":
            # 自己盘：先是根（有 pan_download_share），创建过就是空目录
            return ok({"list": []})

        if path == "/1/clouddrive/file":
            body = json.loads(request.content or b"{}")
            self.dir_parents.append(str(body.get("pdir_fid") or ""))
            self.created_dirs.append(str(body.get("file_name") or ""))
            self.dir_seq += 1
            return ok({"fid": f"dir{self.dir_seq}"})

        if path == "/1/clouddrive/share/sharepage/save":
            body = json.loads(request.content or b"{}")
            self.saved_dirs.append(str(body.get("to_pdir_fid") or ""))
            self.saved_tokens = list(body.get("fid_token_list") or [])
            self.saved_fids = list(body.get("fid_list") or [])
            if self.strict_tokens and any(tok != "tok-1" for tok in self.saved_tokens):
                return httpx.Response(403, text="<html>forbidden</html>")
            if self.save_error:
                return httpx.Response(
                    200,
                    json={"status": 500, "code": 23005, "message": self.save_error, "data": {}},
                )
            return ok({"task_id": "t-save"})

        if path == "/1/clouddrive/task":
            task = request.url.params.get("task_id")
            if task == "t-save":
                return ok({"status": 2, "save_as": {"save_as_top_fids": ["own-f1"]}})
            return ok({"status": 2})

        if path == "/1/clouddrive/file/download":
            body = json.loads(request.content or b"{}")
            fids = body.get("fids") or []
            return ok([{"fid": fid, "download_url": f"https://dl.quark.example/{fid}?sign=zzz"} for fid in fids])

        if path == "/1/clouddrive/file/delete":
            body = json.loads(request.content or b"{}")
            self.deleted.append(list(body.get("filelist") or []))
            return ok({"task_id": "t-del"})

        return httpx.Response(404, json={"code": 404, "message": "not found"})


class FakeSharedOpenList:
    """假装 OpenList：挂载点底下能看见转存出来的文件，并且能换出直链。"""

    def __init__(
        self, *, mount_fid: str = "mfid", sign: str = "sig-1", raw_url: str = "https://cdn.example/quark"
    ) -> None:
        self.mount_fid = mount_fid
        self.sign = sign
        self.raw_url = raw_url
        self.mount_calls: list[tuple[str, str]] = []
        self.paths: list[str] = []
        self.refreshes: list[bool] = []

    async def mount_root_fid(self, mount: str, *, driver: str = "") -> str:
        self.mount_calls.append((mount, driver))
        return self.mount_fid

    async def get_link(self, path: str, *, refresh: bool = False) -> LinkInfo:
        self.paths.append(path)
        self.refreshes.append(bool(refresh))
        return LinkInfo(
            path=path,
            name=path.rsplit("/", 1)[-1],
            size=500,
            raw_url=self.raw_url,
            header={"Referer": "https://pan.quark.cn/"},
            sign=self.sign,
            provider="Quark",
        )


def make_config(tmp_path: Path, *, mount: str = "") -> Config:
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
            "quark": DriveConf(
                key="quark", mount=mount, provider="quark", cookie="__pus=abc; __puus=def"
            )
        },
    )


def build(cfg: Config, *, openlist=None):
    store = Store(cfg.db_path)
    fake_aria = FakeAria2()
    fake_quark = FakeQuarkShare()
    quark = QuarkAccount.open(
        "quark", cfg.drives["quark"].cookie, transport=httpx.MockTransport(fake_quark.handler)
    )
    aria = Aria2Client(
        cfg.aria2["NAS"].rpc_url, "", transport=httpx.MockTransport(fake_aria.handler)
    )
    worker = Worker(cfg, store, openlist, {"NAS": aria}, quarks={"quark": quark})
    return store, worker, fake_aria, fake_quark


def add_share_job(store: Store, *, count: int = 1, link_mode: str = "") -> str:
    job_id = store.create_job(
        drive="quark",
        mount="",
        subpath="",
        name="分享测试",
        delete_after="cloud",
        share_id="share123",
        share_pwd="",
        provider="quark",
        link_mode=link_mode,
    )
    files = [
        {
            "rel_path": f"Season 01/S01E0{i + 1}.mkv",
            "name": f"S01E0{i + 1}.mkv",
            "size": 500,
            "share_fid": f"sf{i + 1}",
            "share_token": f"tok-{i + 1}",
        }
        for i in range(count)
    ]
    store.add_share_entries(job_id, files)
    return job_id


async def test_share_job_transfers_then_hands_direct_link_to_aria2(tmp_path):
    """分享里的文件先转存成自己的副本，再把副本的直链交给 aria2（带三件头）。"""

    cfg = make_config(tmp_path)
    store, worker, fake_aria, fake_quark = build(cfg)
    try:
        job_id = add_share_job(store)
        await worker.tick()

        entry = store.list_entries(job_id=job_id)[0]
        assert entry["status"] == db.STATUS_QUEUED
        assert entry["via"] == VIA_QUARK
        assert entry["cloud_fid"] == "own-f1"
        # 转存时确实带了分享里的文件号 + 票据
        assert fake_quark.saved_fids == ["sf1"]
        assert fake_quark.saved_tokens == ["tok-1"]
        # 转存落在 pan_download_share/<share_id>/Season 01
        assert fake_quark.saved_dirs == ["dir3"]
        uri = fake_aria.tasks["g1"]["files"][0]["uris"][0]["uri"]
        assert uri == "https://dl.quark.example/own-f1?sign=zzz"
        header = fake_aria.tasks["g1"]["options"]["header"]
        assert "Cookie: __pus=abc; __puus=def" in header
        job = store.get_job(job_id)
        assert job["transfer_fid"] == "dir2"  # pan_download_share/<share_id> 这一级
        assert "已转存到自己的盘" in _events(store, job_id)
    finally:
        store.close()


async def test_share_job_deletes_copy_and_clears_transfer_tree(tmp_path):
    """下载完成 → 删转存副本；任务结束时把转存根目录也删掉，云端不留东西。"""

    cfg = make_config(tmp_path)
    store, worker, fake_aria, fake_quark = build(cfg)
    try:
        job_id = add_share_job(store)
        await worker.tick()
        fake_aria.finish("g1")
        await worker.tick()

        entry = store.list_entries(job_id=job_id)[0]
        assert entry["status"] == db.STATUS_CLEANED
        assert entry["cloud_state"] == db.CLOUD_DELETED
        assert ["own-f1"] in fake_quark.deleted
        job = store.get_job(job_id)
        assert job["status"] == "completed"
        # 收尾把转存根目录（dir2）也删了，并且不再记着它
        assert ["dir2"] in fake_quark.deleted
        assert job["transfer_fid"] == ""
        assert "转存目录已清空" in _events(store, job_id)
    finally:
        store.close()


async def test_share_without_cookie_fails_with_hint(tmp_path):
    """账号没有 Cookie 时，取链要报一句人能看懂的话，而不是空指针。"""

    cfg = make_config(tmp_path)
    store, worker, fake_aria, _ = build(cfg)
    worker.quarks = {}
    try:
        job_id = add_share_job(store)
        await worker.tick()
        entry = store.list_entries(job_id=job_id)[0]
        assert entry["status"] in (db.STATUS_RETRY, db.STATUS_FAILED)
        assert "Cookie" in entry["error"]
    finally:
        store.close()


def _client(tmp_path) -> tuple[TestClient, Config]:
    from pandl.server import create_app

    cfg = make_config(tmp_path)
    return TestClient(create_app(cfg)), cfg


async def test_transfer_quota_error_waits_instead_of_failing(tmp_path):
    """账号说没空间：不判失败、不记次数，退避一会儿再来，之后一次只探一个。

    2026-12-04 那次 32003 事故的教训：盘满了不是这条文件的问题，判死只会让人手动重试。
    """

    cfg = make_config(tmp_path)
    store, worker, _aria, fake_quark = build(cfg)
    fake_quark.save_error = "空间不足，无法转存"
    job_id = add_share_job(store)
    await worker.tick()
    entry = store.list_entries(job_id)[0]
    assert entry["status"] == db.STATUS_PENDING  # 还在队列里等，不是 failed
    assert entry["attempts"] == 0  # 没消耗重试次数
    assert entry["cloud_fid"] == ""
    said = " | ".join(str(row["message"]) for row in store.list_events(job_id=job_id, limit=100))
    assert "说没空间了" in said and "一次只转一个" in said
    account = worker.accounts.state("quark")
    assert account is not None and account.probe_only  # 降级成一次一个
    store.close()


def test_share_readiness_needs_an_account_with_cookie(tmp_path):
    """夸克分享只要"有 Cookie 的账号"就能建任务，和挂载路径无关。"""

    client, _ = _client(tmp_path)
    data = client.get("/api/shares/parse", params={"url": "https://pan.quark.cn/s/abc123"}).json()
    assert data["provider"] == "quark"
    assert data["ready"] is True
    assert "转存" in data["message"]


def test_other_providers_are_refused_with_honest_reason(tmp_path):
    """别的网盘的分享还没接，要说清楚而不是假装能下。"""

    client, _ = _client(tmp_path)
    data = client.get("/api/shares/parse", params={"url": "https://www.alipan.com/s/abc"}).json()
    assert data["ready"] is False
    assert "阿里云盘" in data["message"] and "refresh_token" in data["message"]


def test_inspect_reports_missing_account(tmp_path):
    """没 Cookie 时 inspect 只回"不支持"，不发网络请求。"""

    from pandl.server import create_app

    cfg = make_config(tmp_path)
    cfg.drives["quark"] = DriveConf(key="quark", mount="", provider="quark", cookie="")
    client = TestClient(create_app(cfg))
    data = client.get("/api/shares/inspect", params={"url": "https://pan.quark.cn/s/abc123"}).json()
    assert data["ok"] is True
    assert data["supported"] is False
    assert "Cookie" in data["message"]


async def test_two_tasks_on_same_share_use_their_own_folders(tmp_path):
    """同一条分享可以建两个任务：目录按任务名分，各转各的，谁也不删谁的树。"""

    cfg = make_config(tmp_path)
    store, worker, _, fake_quark = build(cfg)
    try:
        first = add_share_job(store)
        store.update_job(first, name="第一季")
        second = add_share_job(store)
        store.update_job(second, name="第一季 备用")

        # 一轮只推一批（一个任务的一个目录），两个任务两轮
        await worker.tick()
        await worker.tick()
        one = store.get_job(first)
        two = store.get_job(second)
        assert one["transfer_fid"] and two["transfer_fid"]
        assert one["transfer_fid"] != two["transfer_fid"]
        # 两个任务都能取到链（各自转存各自的一份）；先提交的那条已经被 aria2 接手
        assert all(
            e["status"] in (db.STATUS_QUEUED, db.STATUS_DOWNLOADING)
            for e in store.list_entries(job_id=first) + store.list_entries(job_id=second)
        )
        assert len(fake_quark.saved_dirs) == 2
        assert fake_quark.saved_dirs[0] != fake_quark.saved_dirs[1]
    finally:
        store.close()


def test_share_job_requires_a_name(tmp_path):
    """名字必填：它是云端转存目录，空名字在碰网络之前就该被拒。"""

    client, _ = _client(tmp_path)
    resp = client.post("/api/jobs", json={"url": "https://pan.quark.cn/s/abc123"})
    assert resp.status_code == 400
    assert "任务名必填" in resp.json()["detail"]


def test_share_job_name_must_be_unique_and_usable_as_a_folder(tmp_path):
    """重名、带 / 的名字都拒：名字就是网盘上的目录。"""

    client, cfg = _client(tmp_path)
    store = Store(cfg.db_path)
    try:
        store.create_job(
            drive="quark", mount="", subpath="", name="占着这个名字", share_id="x", provider="quark"
        )
    finally:
        store.close()

    dup = client.post("/api/jobs", json={"url": "https://pan.quark.cn/s/abc123", "name": "占着这个名字"})
    assert dup.status_code == 400
    assert "同名任务" in dup.json()["detail"]

    bad = client.post("/api/jobs", json={"url": "https://pan.quark.cn/s/abc123", "name": "第一季/第二季"})
    assert bad.status_code == 400
    assert "不能有" in bad.json()["detail"]


def _events(store: Store, job_id: str) -> str:
    with store._lock:  # noqa: SLF001 - 测试里直接读事件表更省事
        rows = store._conn.execute(  # noqa: SLF001
            "SELECT level, message FROM events WHERE job_id=? ORDER BY id", (job_id,)
        ).fetchall()
    return "\n".join(f"{row['level']} {row['message']}" for row in rows)


async def test_transfer_refreshes_a_stale_share_token(tmp_path):

    cfg = make_config(tmp_path)
    store, worker, fake_aria, fake_quark = build(cfg)
    fake_quark.strict_tokens = True
    try:
        job_id = add_share_job(store)
        entry = store.list_entries(job_id=job_id)[0]
        store.update_entry(entry["id"], share_token="expired-token")
        await worker.tick()
        fresh = store.list_entries(job_id=job_id)[0]
        assert fresh["status"] == db.STATUS_QUEUED
        assert fresh["share_token"] == "tok-1"
        assert fake_quark.saved_tokens == ["tok-1"]
    finally:
        store.close()


async def test_inspect_lists_items_and_job_can_pick_a_subset(tmp_path):

    from pandl.server import create_app

    cfg = make_config(tmp_path)
    fake = FakeQuarkShare()
    app = create_app(cfg)
    app.state.pandl.quarks["quark"] = QuarkAccount.open(
        "quark", cfg.drives["quark"].cookie, transport=httpx.MockTransport(fake.handler)
    )
    client = TestClient(app)

    data = client.get("/api/shares/inspect", params={"url": "https://pan.quark.cn/s/share123"}).json()
    assert data["ok"] is True and data["supported"] is True
    assert data["files"] == 1
    assert len(data["items"]) == 1
    assert data["items"][0]["rel_path"].endswith("S01E01.mkv")
    assert data["items"][0]["size"] == 500
    assert data["tree"] and isinstance(data["tree"], list)
    assert all(node["dir"] is False for node in data["tree"])

    body = {
        "url": "https://pan.quark.cn/s/share123",
        "name": "挑一个",
        "paths": [data["items"][0]["rel_path"]],
        # 分享任务没有「保留副本」这个选项：传什么都不算数，一律按删源存
        "delete_after": "",
    }
    made = client.post("/api/jobs", json=body)
    assert made.status_code == 200
    assert made.json()["files"] == 1
    job = app.state.pandl.store.get_job(made.json()["job_id"])
    assert job["delete_after"] == "cloud", "分享任务必须下完就删转存副本，不给用户留选项"

    miss = {"url": "https://pan.quark.cn/s/share123", "name": "挑错的", "paths": ["没有这个文件"]}
    bad = client.post("/api/jobs", json=miss)
    assert bad.status_code == 400
    assert "不在这个分享里" in bad.json()["detail"]


def test_share_tree_groups_folders_with_sizes_and_counts():

    from pandl.web.drives_routes import share_tree

    files = [
        {"rel_path": "S01/E01.mkv", "size": 100},
        {"rel_path": "S01/E02.mkv", "size": 200},
        {"rel_path": "S01/花絮/clip.mkv", "size": 50},
        {"rel_path": "readme.txt", "size": 5},
    ]
    tree = share_tree(files)
    assert [node["name"] for node in tree] == ["S01", "readme.txt"]
    season, readme = tree
    assert season["dir"] is True
    assert season["files"] == 3
    assert season["size"] == 350
    assert [child["name"] for child in season["children"]] == ["花絮", "E01.mkv", "E02.mkv"]
    extra = season["children"][0]
    assert extra["dir"] is True and extra["files"] == 1 and extra["size"] == 50
    assert season["children"][1]["rel_path"] == "S01/E01.mkv"
    assert readme == {"name": "readme.txt", "rel_path": "readme.txt", "dir": False, "size": 5, "files": 0}


def test_share_tree_ignores_blank_paths():
    from pandl.web.drives_routes import share_tree

    assert share_tree([]) == []
    assert share_tree([{"rel_path": "", "size": 1}]) == []


async def test_openlist_mode_hands_the_transferred_copy_to_openlist(tmp_path):
    """B2：文件转存到 OpenList 看得见的位置，让 OpenList 自己换链（不用本项目的网盘接口）。"""

    cfg = make_config(tmp_path, mount="/夸克")
    fake_ol = FakeSharedOpenList()
    store, worker, fake_aria, fake_quark = build(cfg, openlist=fake_ol)
    try:
        job_id = add_share_job(store, link_mode=LINK_MODE_OPENLIST)
        await worker.tick()

        entry = store.list_entries(job_id=job_id)[0]
        assert entry["status"] == db.STATUS_QUEUED
        assert entry["via"] == VIA_DIRECT
        # 真的转存了一份副本（不是直接拿分享的 fid）
        assert entry["cloud_fid"] == "own-f1"
        assert [call[0] for call in fake_ol.mount_calls] == ["/夸克"]
        assert "Quark" in fake_ol.mount_calls[0][1]
        # 交给 OpenList 的路径 = 挂载点 + pan_download + 任务名 + 分享里的相对路径
        assert fake_ol.paths == ["/夸克/pan_download/分享测试/Season 01/S01E01.mkv"]
        # 刚转存出来的文件，第一次取链要带 refresh，否则 OpenList 的目录缓存看不见
        assert fake_ol.refreshes == [True]
        task = fake_aria.tasks["g1"]
        assert task["files"][0]["uris"][0]["uri"] == "https://cdn.example/quark"
        assert "Referer: https://pan.quark.cn/" in task["options"]["header"]
    finally:
        store.close()


async def test_openlist_mode_d_link_goes_direct(tmp_path):
    """B2'：存储没开 Web 代理时 OpenList 给的是 `/d/` 跳板地址，aria2 直连它（302 后字节来自 CDN）。"""

    cfg = make_config(tmp_path, mount="/夸克")
    fake_ol = FakeSharedOpenList(
        raw_url="http://ol.local:5255/d/pan_download/%E5%88%86%E4%BA%AB%E6%B5%8B%E8%AF%95/S01E01.mkv?sign=sig-9"
    )
    store, worker, fake_aria, fake_quark = build(cfg, openlist=fake_ol)
    try:
        job_id = add_share_job(store, link_mode=LINK_MODE_OPENLIST)
        await worker.tick()

        entry = store.list_entries(job_id=job_id)[0]
        assert entry["via"] == VIA_DIRECT
        task = fake_aria.tasks["g1"]
        uri = task["files"][0]["uris"][0]["uri"]
        assert uri.startswith("http://ol.local:5255/d/")
        assert "sign=sig-9" in uri
        assert not task["options"].get("header")
    finally:
        store.close()


async def test_openlist_mode_marks_openlists_own_address_as_proxy(tmp_path):
    """有些存储开了 Web 代理，OpenList 给的 raw_url 就是它自己的 /p/ 地址：那是代理，不是直链。"""

    cfg = make_config(tmp_path, mount="/夸克")
    fake_ol = FakeSharedOpenList(
        raw_url="http://ol.local:5255/p/%E5%BD%B1%E7%89%87/season%201/S01E01.mkv"
    )
    store, worker, fake_aria, fake_quark = build(cfg, openlist=fake_ol)
    try:
        job_id = add_share_job(store, link_mode=LINK_MODE_OPENLIST)
        await worker.tick()

        entry = store.list_entries(job_id=job_id)[0]
        assert entry["via"] == VIA_PROXY
        assert entry["url_host"] == "ol.local:5255"
        task = fake_aria.tasks["g1"]
        assert task["files"][0]["uris"][0]["uri"].startswith("http://ol.local:5255/p/")
        # 流量本来就在 OpenList 那台机器上，不该再把网盘 Cookie 递给它
        assert not task["options"].get("header")
    finally:
        store.close()


async def test_openlist_mode_without_a_mount_point_fails_with_a_hint(tmp_path):
    """OpenList 里没有这个挂载点时，说清原因，而不是让 aria2 去下一个 404 地址。"""

    cfg = make_config(tmp_path, mount="/夸克")
    fake_ol = FakeSharedOpenList(mount_fid="")
    store, worker, fake_aria, fake_quark = build(cfg, openlist=fake_ol)
    try:
        job_id = add_share_job(store, link_mode=LINK_MODE_OPENLIST)
        await worker.tick()

        entry = store.list_entries(job_id=job_id)[0]
        assert entry["status"] == db.STATUS_RETRY
        assert "挂载点" in entry["error"]
        assert fake_ol.paths == []
        assert not fake_aria.tasks
    finally:
        store.close()


def test_the_form_can_pick_who_hands_out_the_link():
    """页面上要能选「本项目换链 / 交给 OpenList 换链」，且只对分享链接显示。"""

    html = (Path(__file__).resolve().parents[1] / "src" / "web" / "index.html").read_text(
        encoding="utf-8"
    )
    assert 'data-setup="link"' in html
    assert "下载链接提供方" in html
    assert "/setup`" in html
    assert 'id="f-link-mode"' not in html


def test_create_with_pick_does_not_wait_for_the_share_walk(tmp_path):
    """新建任务不再等目录结构：请求立刻回来，清单后台读，读完树和条目都补上。

    以前 walk_share 是同步做的，几秒钟里表单一直转圈。现在请求只把任务登记出来
    （`await_pick=1`，调度器不碰），前端先在树的位置写「正在获取目录结构…」。
    """

    from pandl.server import create_app

    cfg = make_config(tmp_path)
    fake = FakeQuarkShare()
    app = create_app(cfg)
    with TestClient(app) as client:
        # 注入假夸克要在 lifespan 起来之后：启动时 sync_accounts 会按配置重建账号
        app.state.pandl.quarks["quark"] = QuarkAccount.open(
            "quark", cfg.drives["quark"].cookie, transport=httpx.MockTransport(fake.handler)
        )
        made = client.post(
            "/api/jobs",
            json={"url": "https://pan.quark.cn/s/share123", "name": "先建再说", "pick": True},
        )
        assert made.status_code == 200, made.text
        body = made.json()
        assert body["loading"] is True
        assert body["files"] == 0 and body["bytes"] == 0

        job_id = body["job_id"]
        store = app.state.pandl.store
        job = store.get_job(job_id)
        assert (job["await_pick"], job["paused"]) == (1, 1), "还没挑文件，调度器不能碰"
        for _ in range(200):
            data = client.get(f"/api/jobs/{job_id}/share").json()
            if not data["loading"]:
                break
            time.sleep(0.02)

        assert data["loading"] is False
        assert data["files"] == 1 and data["tree"], "后台读完：树要能画出来"
        assert data["entries"], "条目也一起登记好，树上的状态才有得画"
        assert "正在读这条分享的目录结构" in _events(store, job_id)
        assert "读到分享" in _events(store, job_id)


def test_quark_share_setup_view_forces_transfer(tmp_path):
    """夸克分享必须转存：可选项只有一个，前端据此把「是否转存」封住；aria2 只给真名。"""

    client, cfg = _client(tmp_path)
    store = Store(cfg.db_path)
    try:
        job_id = store.create_job(
            drive="quark",
            mount="",
            subpath="",
            name="夸克分享",
            share_id="share123",
            provider="quark",
            await_pick=True,
            configured_at=0.0,
        )
    finally:
        store.close()
    view = client.get(f"/api/jobs/{job_id}/setup").json()
    assert view["share"] is True
    assert view["allowed"]["transfer"] == [True]
    assert view["default"]["transfer"] is True
    # 夸克能直连：转存之后本项目换链、OpenList 换链两条路都通
    assert view["allowed"]["link"] == ["project", "openlist"]
    assert view["aria2"] == [{"name": "NAS", "dest_dir": "/dl"}]
    assert view["default"]["aria2"] == "NAS"
