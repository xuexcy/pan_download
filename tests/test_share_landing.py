"""分享转存的落点：`<OpenList 挂载点>/<转存目录>/<任务名>/`，不是账号根。

本机实测过的那条坑：`/薛成韵-夸克网盘` 这个挂载在 OpenList 里指向夸克根目录下的
`alist共享`，而挂载名本身在夸克里根本不存在。所以落点只能按存储配置的
`root_folder_id` 认，认不出来才退回账号根（并在任务事件里说清楚）。
"""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest

from pandl.api.aria2_api import Aria2Client
from pandl.api.openlist_api import OpenListClient, OpenListError
from pandl.infra.config import Aria2Conf, Config, DriveConf
from pandl.infra.db import Store
from pandl.pool.pipeline import Worker
from pandl.pool.quark_account import QuarkAccount

from test_pipeline import FakeAria2
from test_share_quark import FakeQuarkShare, add_share_job


class FakeOpenList:
    """只实现转存落点要问的那一件事。"""

    def __init__(self, fid: str = "mountroot", *, error: str = "") -> None:
        self.fid = fid
        self.error = error
        self.asked: list[tuple[str, str]] = []

    async def mount_root_fid(self, mount: str, *, driver: str = "") -> str:
        self.asked.append((mount, driver))
        if self.error:
            raise OpenListError(self.error)
        return self.fid


def make_config(tmp_path: Path, *, mount: str = "/薛成韵-夸克网盘", share_root: str = "pan_download") -> Config:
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
                key="quark",
                mount=mount,
                provider="quark",
                cookie="__pus=abc; __puus=def",
                share_root=share_root,
            )
        },
    )


def build(cfg: Config, openlist) -> tuple[Store, Worker, FakeAria2, FakeQuarkShare]:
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


async def test_transfer_lands_under_the_mount_point(tmp_path):
    cfg = make_config(tmp_path)
    openlist = FakeOpenList("mountroot")
    store, worker, _aria, fake_quark = build(cfg, openlist)
    try:
        job_id = add_share_job(store)
        await worker.tick()

        # 建目录的第一级父目录必须是挂载点对应的 fid，而不是账号根 "0"
        assert fake_quark.dir_parents[0] == "mountroot"
        # 挂载点只问一次，之后走缓存
        assert [call[0] for call in openlist.asked] == ["/薛成韵-夸克网盘"]
        assert "Quark" in openlist.asked[0][1]
        job = store.get_job(job_id)
        assert job["transfer_fid"]
    finally:
        store.close()


async def test_share_root_name_is_used(tmp_path):
    cfg = make_config(tmp_path, share_root="转存暂存")
    store, worker, _aria, fake_quark = build(cfg, FakeOpenList("mountroot"))
    try:
        add_share_job(store)
        await worker.tick()
        assert "转存暂存" in fake_quark.created_dirs
        assert "pan_download" not in fake_quark.created_dirs
    finally:
        store.close()


async def test_falls_back_to_root_and_says_why(tmp_path):
    cfg = make_config(tmp_path)
    store, worker, _aria, _fake_quark = build(cfg, FakeOpenList(error="token 不是管理员"))
    try:
        job_id = add_share_job(store)
        await worker.tick()
        # 退回账号根，但任务事件里留一句话，别让它悄悄写错地方
        events = [row["message"] for row in store.list_events(job_id=job_id)]
        assert any("转存落点退回账号根" in msg and "token 不是管理员" in msg for msg in events)
    finally:
        store.close()


async def test_empty_mount_search_result_falls_back(tmp_path):
    cfg = make_config(tmp_path)
    store, worker, _aria, fake_quark = build(cfg, FakeOpenList(""))
    try:
        job_id = add_share_job(store)
        await worker.tick()
        assert fake_quark.dir_parents[0] == "0"
        events = [row["message"] for row in store.list_events(job_id=job_id)]
        assert any("转存落点退回账号根" in msg for msg in events)
    finally:
        store.close()


async def test_mount_root_fid_reads_storage_config():
    """OpenList 的哪条存储对应这个挂载点、它的 root_folder_id 是多少。"""

    rows = [
        {
            "driver": "Quark",
            "mount_path": "/薛成韵-夸克网盘2",
            "addition": {"root_folder_id": "other"},
        },
        {"driver": "Quark", "mount_path": "/薛成韵-夸克网盘/", "addition": {"root_folder_id": "afe0"}},
        {"driver": "Aliyundrive", "mount_path": "/薛成韵-夸克网盘", "addition": {"root_folder_id": "al"}},
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/admin/storage/list"
        return httpx.Response(200, json={"code": 200, "data": {"content": rows}})

    client = OpenListClient("http://ol.local", "alist-test", transport=httpx.MockTransport(handler))
    try:
        assert await client.mount_root_fid("/薛成韵-夸克网盘", driver="Quark") == "afe0"
        # 不指定 driver 时会撞上同名挂载的阿里云存储，但只要能拿到一个 fid 就够用
        assert await client.mount_root_fid("/薛成韵-夸克网盘") == "afe0"
        assert await client.mount_root_fid("/不存在的挂载") == ""
    finally:
        await client.aclose()
