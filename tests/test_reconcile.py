"""重启对账：靠「已转存 / 已删除」两个标记，把「加了文件」「删了文件」这两步跟云端对齐。

两条规矩：标记写着没做完的，先问云端——副本还在就接着用（别再转一份），已经没了就把标记
清掉、下一轮照常转存；标记写着「正在删」或「删失败」的，再删一次，删完才写 deleted。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from pandl.api.openlist_api import OpenListError
from pandl.infra import db
from pandl.infra.config import Aria2Conf, Config, DriveConf
from pandl.infra.db import Store
from pandl.pool.pipeline import Worker
from pandl.api.quark_api import QuarkError

from test_pipeline import FakeAria2

MOUNT = "/薛成韵-夸克网盘"


class FakeApi:
    def __init__(self, owner: "FakeClient") -> None:
        self.owner = owner

    async def delete(self, fids: list[str]) -> dict:
        self.owner.deleted.append(list(fids))
        return {}


class FakeClient:
    """假装夸克账号：列转存根、按文件号删。"""

    def __init__(self, files: list[dict] | None = None, *, broken: bool = False) -> None:
        self.files = list(files or [])
        self.broken = broken
        self.deleted: list[list[str]] = []
        self.api = FakeApi(self)

    async def walk_files(self, *, start: str = "", depth: int = 4, max_files: int = 50):
        if self.broken:
            raise QuarkError("转存根看不见了")
        return [dict(item) for item in self.files]


class FakeOpenList:
    """只实现对账用到的三件：stat / remove / event 之外的都不碰。"""

    def __init__(self, files: set[str] | None = None, *, unreachable: bool = False) -> None:
        self.files = set(files or ())
        self.unreachable = unreachable
        self.removed: list[str] = []

    async def stat(self, path: str) -> dict:
        if self.unreachable:
            raise OpenListError("连不上 OpenList")
        if path in self.files:
            return {"name": path.rsplit("/", 1)[-1], "is_dir": False, "size": 1}
        raise OpenListError(f"object not found: {path}")

    async def remove(self, path: str) -> None:
        self.removed.append(path)
        self.files.discard(path)


def make(tmp_path: Path, *, files: set[str] | None = None, unreachable: bool = False):
    cfg = Config(
        db_path=tmp_path / "pool.db",
        openlist_base_url="http://ol.local:5255",
        openlist_token="t",
        max_attempts=2,
        retry_backoff=0,
        default_aria2="NAS",
        aria2={"NAS": Aria2Conf(name="NAS", rpc_url="http://aria2/jsonrpc", dest_dir="/dl")},
        drives={
            "quark": DriveConf(key="quark", mount=MOUNT, provider="quark", cookie="c"),
        },
    )
    store = Store(cfg.db_path)
    ol = FakeOpenList(files, unreachable=unreachable)
    client = FakeClient([{"rel_path": "Season 01/ep.mkv", "name": "ep.mkv", "size": 10, "fid": "own-f9"}])
    worker = Worker(cfg, store, ol, {"NAS": FakeAria2()}, quarks={"quark": client})
    return worker, store, ol, client


def share_job(store: Store, *, link_mode: str = "openlist") -> tuple[str, dict]:
    job_id = store.create_job(
        drive="quark",
        mount=MOUNT,
        subpath="",
        name="Ice",
        share_id="cid",
        link_mode=link_mode,
    )
    store.update_job(job_id, transfer_fid="rootfid")
    store.add_share_entries(
        job_id,
        [{"rel_path": "Season 01/ep.mkv", "name": "ep.mkv", "size": 10, "share_fid": "sf1"}],
    )
    entry = store.list_entries(job_id=job_id)[0]
    return job_id, entry


def copy_path(worker: Worker, job: dict, rel: str) -> str:
    drive = worker.cfg.drives[job["drive"]]
    return worker._cloud_path(drive, job, rel)


@pytest.mark.asyncio
async def test_a_transferred_copy_is_adopted_instead_of_transferred_again(tmp_path: Path):
    worker, store, _, client = make(tmp_path)
    job_id, entry = share_job(store)
    job = store.get_job(job_id)
    store.update_entry(entry["id"], transfer_state=db.TRANSFER_PENDING)

    done = await worker.reconcile()

    assert done["adopted"] == 1
    fresh = store.get_entry(entry["id"])
    assert fresh["transfer_state"] == db.TRANSFER_DONE
    assert fresh["cloud_fid"] == "own-f9"


@pytest.mark.asyncio
async def test_a_missing_copy_clears_the_pending_mark(tmp_path: Path):
    worker, store, _, client = make(tmp_path)
    job_id, entry = share_job(store)
    client.files = []
    store.update_entry(entry["id"], transfer_state=db.TRANSFER_PENDING)

    done = await worker.reconcile()

    assert done["adopted"] == 0
    assert store.get_entry(entry["id"])["transfer_state"] == ""


@pytest.mark.asyncio
async def test_an_unreachable_openlist_changes_nothing(tmp_path: Path):
    worker, store, _, client = make(tmp_path, unreachable=True)
    client.broken = True
    job_id, entry = share_job(store)
    store.update_entry(entry["id"], transfer_state=db.TRANSFER_PENDING)

    await worker.reconcile()

    assert store.get_entry(entry["id"])["transfer_state"] == db.TRANSFER_PENDING


@pytest.mark.asyncio
async def test_a_leftover_copy_is_deleted_on_startup(tmp_path: Path):
    worker, store, ol, client = make(tmp_path)
    job_id, entry = share_job(store)
    job = store.get_job(job_id)
    store.update_entry(entry["id"], status=db.STATUS_VERIFIED, cloud_state="")

    done = await worker.reconcile()

    assert done["dropped"] == 1
    assert client.deleted == [["own-f9"]]
    assert store.get_entry(entry["id"])["cloud_state"] == db.CLOUD_DELETED


@pytest.mark.asyncio
async def test_a_failed_delete_is_retried(tmp_path: Path):
    worker, store, ol, client = make(tmp_path)
    job_id, entry = share_job(store)
    store.update_entry(entry["id"], status=db.STATUS_CLEANED, cloud_state=db.CLOUD_FAILED)

    await worker.reconcile()

    assert store.get_entry(entry["id"])["cloud_state"] == db.CLOUD_DELETED


@pytest.mark.asyncio
async def test_a_mount_file_is_left_alone_without_delete_after(tmp_path: Path):
    worker, store, ol, client = make(tmp_path)
    job_id = store.create_job(drive="quark", mount=MOUNT, subpath="", name="顺手")
    store.add_entries(job_id, [("ep.mkv", "ep.mkv", 10)])
    entry = store.list_entries(job_id=job_id)[0]
    store.update_entry(entry["id"], status=db.STATUS_VERIFIED, cloud_state="")
    ol.files.add(f"{MOUNT}/ep.mkv")

    done = await worker.reconcile()

    assert done["dropped"] == 0
    assert ol.removed == []
