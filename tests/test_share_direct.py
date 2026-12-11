"""B5：分享不转存，直接拿分享里的文件号问网盘要直链。

这条路和「转存副本」那条的区别只有三处：不建目录、不调转存、没有副本要删。测试分四块：
协议层能不能取到链（天翼 `share_download` 的契约）、流水线走不走转存、清理会不会误删、
网页那层给不给这个选项、以及别家（没验过的）会不会被拦住。
"""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from pandl.api import providers
from pandl.api.aria2_api import Aria2Client
from pandl.api.tianyi_api import TianyiClient
from pandl.infra import db
from pandl.infra.config import Aria2Conf, Config, DriveConf
from pandl.pool.pipeline import Target
from pandl.infra.db import Store
from pandl.pool.pipeline import LINK_MODE_SHARE, VIA_TIANYI, Worker
from pandl.pool.tianyi_account import TianyiAccount

from test_pipeline import FakeAria2
from test_tianyi_share import (
    EPISODE,
    SHARE_CODE,
    SHARE_ROOT,
    FakeTianyiShare,
    make_client,
)

MOUNT = "/薛成韵-天翼云盘"


def make_config(tmp_path: Path) -> Config:
    return Config(
        db_path=tmp_path / "pool.db",
        openlist_base_url="http://ol.local:5255",
        openlist_token="t",
        max_attempts=2,
        retry_backoff=0,
        default_aria2="NAS",
        aria2={"NAS": Aria2Conf(name="NAS", rpc_url="http://aria2/jsonrpc", dest_dir="/dl")},
        drives={
            "ty": DriveConf(
                key="ty",
                mount=MOUNT,
                provider="tianyi",
                access_token="AT-0",
                refresh_token="RT-0",
            )
        },
    )


class FakeMountOpenList:
    def __init__(self, fid: str = "mfid") -> None:
        self.fid = fid
        self.calls: list[tuple[str, tuple[str, ...]]] = []
        self.removed: list[str] = []
        self.listed: list[str] = []

    async def mount_root_fid(self, mount: str, *, driver=("",)) -> str:
        self.calls.append((mount, driver))
        return self.fid

    async def remove(self, path: str) -> None:
        self.removed.append(path)

    async def list_dir(self, path: str) -> list[dict]:
        self.listed.append(path)
        return []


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


def add_share_job(store: Store, *, link_mode: str = LINK_MODE_SHARE, name: str = "不转存") -> str:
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
        link_mode=link_mode,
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


async def test_share_download_hands_back_the_link_and_the_cdn_headers():
    fake = FakeTianyiShare()
    client = make_client(fake)
    url, headers = await client.share_download(EPISODE, SHARE_CODE)
    assert url == "https://media.example.ctyunxs.cn/ep.mp4"
    assert headers["Referer"] == "https://cloud.189.cn/"


async def test_share_direct_takes_the_link_without_transferring(tmp_path):
    cfg = make_config(tmp_path)
    openlist = FakeMountOpenList()
    store, worker, fake_aria, fake_ty = build(cfg, openlist=openlist)
    try:
        job_id = add_share_job(store)
        await worker.tick()

        entry = store.list_entries(job_id=job_id)[0]
        assert entry["status"] == db.STATUS_QUEUED
        assert entry["via"] == VIA_TIANYI
        assert entry["url_host"] == "media.example.ctyunxs.cn"
        assert entry["cloud_fid"] == ""
        assert store.get_job(job_id)["transfer_fid"] == ""
        assert fake_ty.tasks == []
        assert fake_ty.made_dirs == []
        uri = fake_aria.tasks["g1"]["files"][0]["uris"][0]["uri"]
        assert uri == "https://media.example.ctyunxs.cn/ep.mp4"
        assert "Referer: https://cloud.189.cn/" in fake_aria.tasks["g1"]["options"]["header"]
        assert "转存" not in _events(store, job_id)
    finally:
        store.close()


async def test_share_direct_cleanup_does_not_touch_the_cloud(tmp_path):
    cfg = make_config(tmp_path)
    openlist = FakeMountOpenList()
    store, worker, fake_aria, fake_ty = build(cfg, openlist=openlist)
    try:
        job_id = add_share_job(store)
        await worker.tick()
        fake_aria.finish("g1")
        await worker.tick()

        entry = store.list_entries(job_id=job_id)[0]
        assert entry["status"] == db.STATUS_CLEANED
        assert entry["cloud_state"] == db.CLOUD_DELETED
        assert fake_ty.deleted == []
        assert openlist.removed == []
        assert "转存副本已删" not in _events(store, job_id)
    finally:
        store.close()


async def test_share_direct_without_a_share_fid_says_what_is_missing(tmp_path):
    from pandl.api.tianyi_api import TianyiError

    cfg = make_config(tmp_path)
    store, worker, _aria, _fake = build(cfg, openlist=FakeMountOpenList())
    try:
        job_id = add_share_job(store)
        store.update_entry(store.list_entries(job_id=job_id)[0]["id"], share_fid="")
        with pytest.raises(TianyiError) as err:
            await worker._link_share(
                store.list_entries(job_id=job_id)[0],
                store.get_job(job_id),
                cfg.drives["ty"],
            )
        assert "没有文件号" in str(err.value)
    finally:
        store.close()


async def test_share_direct_says_so_when_the_provider_cannot_do_it(tmp_path):
    from pandl.api.tianyi_api import TianyiError

    cfg = make_config(tmp_path)
    store, worker, _aria, _fake = build(cfg, openlist=FakeMountOpenList())
    try:
        job_id = add_share_job(store)
        worker.tianyis = {"ty": object()}
        with pytest.raises(TianyiError) as err:
            await worker._link_share(
                store.list_entries(job_id=job_id)[0],
                store.get_job(job_id),
                cfg.drives["ty"],
            )
        assert "不能" in str(err.value) and "转存" in str(err.value)
    finally:
        store.close()


def test_providers_advertise_share_direct_only_where_it_was_verified():
    assert providers.supports_share_direct("tianyi") is True
    assert providers.supports_share_direct("mobile") is True
    for other in ("quark", "aliyun", "p115", "baidu", "p123", ""):
        assert providers.supports_share_direct(other) is False


def test_setup_card_offers_the_no_transfer_mode():
    page = Path("src/web/index.html").read_text(encoding="utf-8")
    assert 'data-setup="transfer"' in page
    assert "不转存" in page
    assert 'id="f-link-mode"' not in page


def test_facts_say_no_transfer_and_share_direct(tmp_path):
    from pandl.server import create_app
    from pandl.web.jobs_routes import _job_facts

    cfg = make_config(tmp_path)
    job = {"share_id": SHARE_CODE, "provider": "tianyi", "drive": "ty", "link_mode": LINK_MODE_SHARE}
    facts = _job_facts(cfg, job, [])
    assert facts["transfer"] is False
    assert facts["link"] == "分享直取"
    app = create_app(cfg)
    assert app is not None


async def test_share_download_works_with_a_cold_cache():
    """服务重启后账号是新建的，缓存里没有分享元信息，也要能当场问出来。"""

    fake = FakeTianyiShare()
    client = make_client(fake)
    client._shares.clear()
    url, headers = await client.share_download(EPISODE, SHARE_CODE)
    assert url == "https://media.example.ctyunxs.cn/ep.mp4"
    assert headers["Referer"] == "https://cloud.189.cn/"
    assert str(client._shares[SHARE_CODE]["share_id"]).isdigit()
