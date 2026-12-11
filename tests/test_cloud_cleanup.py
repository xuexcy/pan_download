"""下载完删云端原件（P0 + 空目录清理）：删的时机、删失败不改任务状态、空目录自底向上清、兜底清扫。"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import httpx
import pytest

from pandl.infra import db
from pandl.api.aria2_api import Aria2Client
from pandl.infra.config import Aria2Conf, Config, DriveConf
from pandl.infra.db import Store
from pandl.api.openlist_api import OpenListClient
from pandl.pool.pipeline import Worker

from test_pipeline import FakeAria2


class FakeOpenList:

    async def storages(self):
        return []


    """一棵能增删的小目录树：fs/list 列目录、fs/remove 删名字（文件和目录都行）。

    `fail_first` 用来模拟"第一次删失败、兜底时删成功"；`remove_fails` 是一直失败。
    """

    def __init__(self, tree: dict[str, list[tuple[str, bool]]] | None = None,
                 *, remove_fails: bool = False, fail_first: int = 0):
        self.tree = {k: list(v) for k, v in (tree or {}).items()}
        self.removed: list[tuple[str, list[str]]] = []
        self.remove_fails = remove_fails
        self.fail_first = fail_first

    def list_tree(self) -> dict[str, list[str]]:
        return {p: sorted(n for n, _ in kids) for p, kids in self.tree.items()}

    def handler(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content or b"{}")
        if request.url.path == "/api/fs/list":
            path = "/" + str(body.get("path") or "/").strip("/")
            kids = self.tree.get(path, [])
            return httpx.Response(200, json={"code": 200, "data": {"content": [
                {"name": name, "is_dir": is_dir, "size": 0 if is_dir else 100}
                for name, is_dir in kids
            ]}})
        if request.url.path == "/api/fs/remove":
            if self.remove_fails or self.fail_first > 0:
                self.fail_first = max(0, self.fail_first - 1)
                return httpx.Response(200, json={"code": 500, "message": "storage: permission denied"})
            directory = "/" + str(body.get("dir") or "/").strip("/")
            names = list(body.get("names") or [])
            self.removed.append((directory, names))
            keep = [(n, d) for n, d in self.tree.get(directory, []) if n not in names]
            self.tree[directory] = keep
            for name in names:  # 目录被删掉时，把它整棵子树也撤掉
                child = f"/{directory.strip('/')}/{name}".replace("//", "/")
                for path in list(self.tree):
                    if path == child or path.startswith(child + "/"):
                        del self.tree[path]
            return httpx.Response(200, json={"code": 200, "data": None})
        path = "/" + str(body.get("path") or "/").strip("/")
        if request.url.path == "/api/fs/get":
            is_dir = path in self.tree
            return httpx.Response(200, json={"code": 200, "data": {
                "name": path.rsplit("/", 1)[-1] or "/", "size": 0, "is_dir": is_dir,
                "raw_url": "" if is_dir else f"https://cdn.example/{Path(path).name}", "header": {},
            }})
        return httpx.Response(200, json={"code": 200, "data": {
            "name": path.rsplit("/", 1)[-1], "size": 100, "is_dir": False,
            "raw_url": f"https://cdn.example/{Path(path).name}",
            "header": {"User-Agent": "ua"}, "provider": "AliyundriveOpen",
        }})


def make_config(tmp_path: Path, **over) -> Config:
    base = dict(
        openlist_base_url="http://ol.local:5255",
        openlist_token="alist-test",
        db_path=tmp_path / "pool.db",
        poll_interval=0,
        max_attempts=2,
        retry_backoff=0,
        default_aria2="NAS",
        aria2={"NAS": Aria2Conf(name="NAS", rpc_url="http://aria2/jsonrpc", dest_dir="/dl")},
        drives={"aliyun": DriveConf(key="aliyun", mount="/ali")},
    )
    base.update(over)
    return Config(**base)


def build(cfg: Config, *, tree=None, remove_fails: bool = False, fail_first: int = 0):
    store = Store(cfg.db_path)
    fake_ol = FakeOpenList(tree, remove_fails=remove_fails, fail_first=fail_first)
    fake_aria = FakeAria2()
    ol = OpenListClient(cfg.openlist_base_url, "t", transport=httpx.MockTransport(fake_ol.handler))
    aria = Aria2Client(cfg.aria2["NAS"].rpc_url, "", transport=httpx.MockTransport(fake_aria.handler))
    worker = Worker(cfg, store, ol, {"NAS": aria})
    return store, worker, fake_ol, fake_aria


def add_job(store: Store, *, delete_after: str = "cloud", count: int = 1, subpath: str = "影片") -> str:
    """建任务并登记 count 个文件（rel_path 都在 subpath 目录下）。"""

    job_id = store.create_job(
        drive="aliyun", mount="/ali", subpath=subpath, name="删源测试", delete_after=delete_after
    )
    prefix = f"{subpath}/" if subpath else ""
    store.add_entries(job_id, [(f"{prefix}S0{i}.mkv", f"S0{i}.mkv", 100) for i in range(count)])
    return job_id


def tree_with(*, files: int = 1, subpath: str = "影片") -> dict[str, list[tuple[str, bool]]]:
    """挂载点 /ali 下有一个任务目录，里面放着待下载的文件。"""

    return {
        "/": [("ali", True)],
        "/ali": [(subpath, True)],
        f"/ali/{subpath}": [(f"S0{i}.mkv", False) for i in range(files)],
    }


def events(store: Store, job_id: str) -> str:
    return "\n".join(f"{e['level']}:{e['message']}" for e in store.list_events(job_id=job_id, limit=200))


async def test_delete_after_cloud_removes_source_file_and_empty_dir(tmp_path):
    """最后一个文件删完，任务目录空了也要删掉（用户要的是腾容量，不是留一堆空壳）。"""

    store, worker, fake_ol, fake_aria = build(make_config(tmp_path), tree=tree_with())
    try:
        job_id = add_job(store)
        await worker.tick()
        fake_aria.finish("g1")
        await worker.tick()

        entry = store.list_entries(job_id=job_id)[0]
        assert entry["status"] == db.STATUS_CLEANED
        assert entry["cloud_state"] == db.CLOUD_DELETED
        assert fake_ol.removed == [
            ("/ali/影片", ["S00.mkv"]),
            ("/ali", ["影片"]),  # 空了，自底向上连目录一起删
        ]
        assert fake_ol.list_tree()["/ali"] == []
        assert store.get_job(job_id)["status"] == "completed"
        assert "云端已删" in events(store, job_id)
        assert "空了，删掉目录：/ali/影片" in events(store, job_id)
    finally:
        store.close()


async def test_mount_root_is_never_deleted(tmp_path):
    """任务起点就是挂载点（subpath 空）时，删到挂载点为止，别把用户的网盘根目录删了。"""

    store, worker, fake_ol, fake_aria = build(
        make_config(tmp_path),
        tree={"/": [("ali", True)], "/ali": [("影片", True)], "/ali/影片": [("S00.mkv", False)]},
    )
    try:
        # 任务是整个挂载点（subpath 空），但文件躺在子目录里：子目录该清，挂载点不该动
        job_id = store.create_job(
            drive="aliyun", mount="/ali", subpath="", name="挂载根测试", delete_after="cloud"
        )
        store.add_entries(job_id, [("影片/S00.mkv", "S00.mkv", 100)])
        await worker.tick()
        fake_aria.finish("g1")
        await worker.tick()

        assert fake_ol.removed == [("/ali/影片", ["S00.mkv"]), ("/ali", ["影片"])]
        # 挂载点 /ali 本身（"ali" 这一项在 / 下）永远不动
        assert not any(d == "/" and names == ["ali"] for d, names in fake_ol.removed)
        assert fake_ol.list_tree()["/"] == ["ali"]
    finally:
        store.close()


async def test_dir_with_pending_file_is_kept(tmp_path):
    """同一个目录里还有没下完的文件，目录不能删。"""

    store, worker, fake_ol, fake_aria = build(make_config(tmp_path), tree=tree_with(files=2))
    try:
        job_id = add_job(store, count=2)
        await worker.tick()
        fake_aria.finish("g1")
        await worker.tick()

        assert fake_ol.removed == [("/ali/影片", ["S00.mkv"])]
        assert fake_ol.list_tree()["/ali/影片"] == ["S01.mkv"]
        entry = store.list_entries(job_id=job_id)[0]
        assert entry["cloud_state"] == db.CLOUD_DELETED
    finally:
        store.close()


async def test_dir_with_queued_entry_is_kept(tmp_path):
    """目录空了也不能立刻删：本任务还有条目要落进这个目录（分享是"要用才转存"，
    第 2 集此刻还不在云端，OpenList 看着就是空的）。"""

    store, worker, fake_ol, fake_aria = build(
        make_config(tmp_path),
        tree={"/": [("ali", True)], "/ali": [("影片", True)], "/ali/影片": [("S00.mkv", False)]},
    )
    try:
        job_id = add_job(store, count=2)  # S00 已在云端，S01 还没转存
        await worker.tick()
        fake_aria.finish("g1")
        await worker.tick()

        assert fake_ol.removed == [("/ali/影片", ["S00.mkv"])]  # 只删了文件
        assert "/ali/影片" in fake_ol.tree                     # 目录留着，等 S01 进来
        entry = store.list_entries(job_id=job_id)[0]
        assert entry["cloud_state"] == db.CLOUD_DELETED
    finally:
        store.close()


async def test_dir_with_failed_entry_is_kept(tmp_path):
    """失败的条目还能被人点「重试失败」，所以它的目录也不能删。"""

    store, worker, fake_ol, fake_aria = build(
        make_config(tmp_path),
        tree={"/": [("ali", True)], "/ali": [("影片", True)], "/ali/影片": [("S00.mkv", False)]},
    )
    try:
        job_id = add_job(store, count=2)
        second = store.list_entries(job_id=job_id)[1]
        store.update_entry(second["id"], status=db.STATUS_FAILED, attempts=3)
        await worker.tick()
        fake_aria.finish("g1")
        await worker.tick()

        assert "/ali/影片" in fake_ol.tree  # 还有一条 failed 等着重试
    finally:
        store.close()


async def test_dir_is_pruned_only_after_last_entry_of_that_dir(tmp_path):
    """同一个目录下的最后一条也删完了，目录才跟着走。"""

    store, worker, fake_ol, fake_aria = build(make_config(tmp_path), tree=tree_with(files=2))
    try:
        job_id = add_job(store, count=2)
        await worker.tick()
        fake_aria.finish("g1")
        await worker.tick()
        assert "/ali/影片" in fake_ol.tree

        fake_aria.finish("g2")
        await worker.tick()
        assert fake_ol.list_tree()["/ali"] == []          # 目录最后被清掉
        assert ("/ali", ["影片"]) in fake_ol.removed
        assert store.get_job(job_id)["status"] == "completed"
    finally:
        store.close()


async def test_without_option_keeps_the_file_and_dirs(tmp_path):
    """没勾删源：一个删除请求都不该发出去。"""

    store, worker, fake_ol, fake_aria = build(make_config(tmp_path), tree=tree_with())
    try:
        job_id = add_job(store, delete_after="")
        await worker.tick()
        fake_aria.finish("g1")
        await worker.tick()

        entry = store.list_entries(job_id=job_id)[0]
        assert entry["cloud_state"] == ""  # 云端标签是空的：没删过就不显示
        assert fake_ol.removed == []
        assert fake_ol.list_tree()["/ali/影片"] == ["S00.mkv"]
    finally:
        store.close()


async def test_delete_failure_does_not_fail_the_download(tmp_path):
    """删不掉只是删不掉：文件已经下好了，任务照样 completed，记 failed 供补删。"""

    store, worker, fake_ol, fake_aria = build(make_config(tmp_path), tree=tree_with(), remove_fails=True)
    try:
        job_id = add_job(store)
        await worker.tick()
        fake_aria.finish("g1")
        await worker.tick()

        entry = store.list_entries(job_id=job_id)[0]
        assert entry["status"] == db.STATUS_CLEANED
        assert entry["cloud_state"] == db.CLOUD_FAILED
        assert store.get_job(job_id)["status"] == "completed"
        assert "云端没删掉" in events(store, job_id)
        assert fake_ol.list_tree()["/ali/影片"] == ["S00.mkv"]
    finally:
        store.close()


async def test_completion_sweep_retries_failed_delete(tmp_path):
    """兜底：任务完成时自动再删一遍——第一次删失败、第二次成功，最后云端什么都不剩。"""

    store, worker, fake_ol, fake_aria = build(make_config(tmp_path), tree=tree_with(), fail_first=1)
    try:
        job_id = add_job(store)
        await worker.tick()
        fake_aria.finish("g1")
        await worker.tick()

        assert fake_ol.list_tree()["/ali"] == []  # 目录也被扫掉了
        assert store.list_entries(job_id=job_id)[0]["cloud_state"] == db.CLOUD_DELETED
        assert "云端收尾" in events(store, job_id)
    finally:
        store.close()


async def test_manual_cleanup_retries_only_unfinished_ones(tmp_path):
    """手动补删：只碰「该删没删掉」的条目，已经删掉的不重复删。"""

    store, worker, fake_ol, fake_aria = build(make_config(tmp_path), tree=tree_with(files=2), remove_fails=True)
    try:
        job_id = add_job(store, count=2)
        await worker.tick()
        for gid in ("g1", "g2"):
            fake_aria.finish(gid)
        await worker.tick()
        assert [e["cloud_state"] for e in store.list_entries(job_id=job_id)] == [
            db.CLOUD_FAILED, db.CLOUD_FAILED,
        ]

        fake_ol.remove_fails = False
        result = await worker.cleanup_cloud(job_id)
        assert result["deleted"] == 2
        assert result["failed"] == 0
        assert result["dirs"] >= 1
        assert fake_ol.list_tree()["/ali"] == []

        again = await worker.cleanup_cloud(job_id)
        assert again == {"ok": True, "deleted": 0, "failed": 0, "dirs": 0}
    finally:
        store.close()


async def test_cleanup_cloud_reports_missing_job(tmp_path):
    store, worker, _, _ = build(make_config(tmp_path))
    try:
        with pytest.raises(LookupError):
            await worker.cleanup_cloud("nope")
    finally:
        store.close()


def test_migration_adds_cloud_columns_to_old_db(tmp_path):
    """老库（没这些列）打开时要能自动补上，别让升级的人一进来就报错。"""

    path = tmp_path / "old.db"
    Store(path).close()
    conn = sqlite3.connect(str(path))
    conn.execute("ALTER TABLE jobs DROP COLUMN delete_after")
    conn.commit()
    conn.close()

    store = Store(path)
    try:
        cols = {row["name"] for row in store._conn.execute("PRAGMA table_info(jobs)")}
        assert "delete_after" in cols
        assert {"share_id", "share_pwd", "provider", "transfer_fid"} <= cols
        assert store.create_job(
            drive="quark", mount="", subpath="", name="分享任务",
            share_id="abc123", provider="quark",
        )
        entry_cols = {row["name"] for row in store._conn.execute("PRAGMA table_info(entries)")}
        assert {"cloud_state", "cloud_path"} <= entry_cols
    finally:
        store.close()


def test_create_job_api_records_delete_after(tmp_path, monkeypatch):
    """接口层：delete_after=cloud 落进 jobs 表，不传就是空（默认保留）。"""

    from fastapi.testclient import TestClient

    from pandl.api.openlist_api import RemoteFile
    from pandl.server import create_app

    cfg = make_config(tmp_path, poll_interval=999)
    monkeypatch.setenv("PAN_DL_CONFIG", str(tmp_path / "none.yaml"))

    async def fake_walk(mount, subpath="", recursive=True, max_files=5000):
        return [RemoteFile(path="/ali/影片/S01.mkv", rel_path="影片/S01.mkv", name="S01.mkv", size=100)]

    async def fake_stat(path):
        return {"name": path.rsplit("/", 1)[-1], "size": 0, "is_dir": True}

    with TestClient(create_app(cfg)) as client:
        state = client.app.state.pandl
        state.openlist.walk = fake_walk
        state.openlist.stat = fake_stat
        res = client.post("/api/jobs", json={"path": "/ali/影片", "delete_after": "cloud"})
        assert res.status_code == 200, res.text
        job_id = res.json()["job_id"]
        assert state.store.get_job(job_id)["delete_after"] == "cloud"
        events_text = "\n".join(e["message"] for e in state.store.list_events(job_id=job_id, limit=50))
        assert "下载完会删源文件" in events_text

        plain = client.post("/api/jobs", json={"path": "/ali/影片"})
        assert plain.status_code == 200
        assert state.store.get_job(plain.json()["job_id"])["delete_after"] == ""


def test_path_job_names_are_deduplicated(tmp_path, monkeypatch):
    """挂载路径任务不带名字也能建（网盘页批量下载就是这么用的），但落下来的名字不能重复。"""

    from fastapi.testclient import TestClient

    from pandl.api.openlist_api import RemoteFile
    from pandl.server import create_app

    cfg = make_config(tmp_path, poll_interval=999)
    monkeypatch.setenv("PAN_DL_CONFIG", str(tmp_path / "none.yaml"))

    async def fake_walk(mount, subpath="", recursive=True, max_files=5000):
        return [RemoteFile(path="/ali/影片/S01.mkv", rel_path="影片/S01.mkv", name="S01.mkv", size=100)]

    async def fake_stat(path):
        return {"name": path.rsplit("/", 1)[-1], "size": 0, "is_dir": True}

    with TestClient(create_app(cfg)) as client:
        state = client.app.state.pandl
        state.openlist.walk = fake_walk
        state.openlist.stat = fake_stat
        first = client.post("/api/jobs", json={"path": "/ali/影片", "name": "影片"}).json()
        second = client.post("/api/jobs", json={"path": "/ali/影片", "name": "影片"}).json()
        assert first["name"] == "影片"
        assert second["name"] == "影片 (2)"
        assert state.store.get_job(second["job_id"])["name"] == "影片 (2)"


def test_pages_expose_the_delete_option(tmp_path):
    """页面得真的带上那个勾选框和「云端」列，否则接口再对用户也摸不到。"""

    from fastapi.testclient import TestClient

    from pandl.server import create_app

    with TestClient(create_app(make_config(tmp_path))) as client:
        drives_page = client.get("/drives").text
        assert 'id="f-del-after"' in drives_page
        assert "下完删网盘原件" in drives_page
        task_page = client.get("/").text
        # 云端那点事现在缩成逐文件行里的一个标签（不再是一列「云端」）：删过才出现，没删过什么都不显示
        assert "cloudCell" in task_page
        assert "保留" not in task_page
        assert "补删云端" in task_page
        assert "jobSource" in task_page
        # 左侧任务卡不再挂「分享」小标签：来源写在卡片 title 和详情那一行里
        assert "分享转存到自己盘里的副本" not in task_page
        assert "搜任务名" not in task_page
        assert 'id="f-status"' in task_page
        assert "补删云端" in task_page
