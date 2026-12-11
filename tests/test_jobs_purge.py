"""删除整条下载任务：暂停 aria2（留痕）→ 清这次任务留在云端的东西 → 删记录。

界面上「删除任务」只删下载任务：盘上已经下好的文件永远不动，后端也没有「顺手删文件」的选项。
aria2 里那条任务不摘：暂停着留在列表里，事后再看还知道下到哪儿了。
"""

from __future__ import annotations

import json

import httpx
import pytest

from pandl.api.aria2_api import Aria2Client
from pandl.api.openlist_api import OpenListClient
from pandl.pool.quark_account import QuarkAccount
from pandl.infra import db
from pandl.infra.config import DriveConf
from pandl.infra.db import Store
from pandl.pool.pipeline import CloudNotClean, Target, Worker

from test_cloud_cleanup import FakeOpenList, add_job, make_config, tree_with
from test_pipeline import FakeAria2


class FakeQuarkDelete:
    """只认「删文件/目录」和「列目录」两个接口：记下 fid，能配合失败。

    `gone=True` 模拟"用户已经自己去网盘把转存目录删了"：列目录报"文件不存在"。
    """

    def __init__(self, *, fail: bool = False, gone: bool = False):
        self.fail = fail
        self.gone = gone
        self.calls: list[list[str]] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/1/clouddrive/file/delete":
            body = json.loads(request.content or b"{}")
            self.calls.append(list(body.get("filelist") or []))
            if self.fail:
                return httpx.Response(200, json={"status": 400, "code": 23001, "message": "删不掉"})
            return httpx.Response(200, json={"status": 200, "code": 0, "data": {}})
        if request.url.path == "/1/clouddrive/file/sort":
            if self.gone:
                return httpx.Response(
                    200, json={"status": 400, "code": 31001, "message": "文件不存在"}
                )
            return httpx.Response(
                200, json={"status": 200, "code": 0, "data": {"list": [], "metadata": {"_total": 0}}}
            )
        return httpx.Response(404, json={"code": 404, "message": "not found"})


def build(cfg, *, tree=None, quark=None, remove_fails: bool = False):
    """和 test_cloud_cleanup.build 一样，只是可以塞一个「假装夸克」的账号进来。

    `remove_fails=True` 让 OpenList 那条兜底也删不掉，用来演「两条路都堵死」。
    """

    store = Store(cfg.db_path)
    fake_ol = FakeOpenList(tree, remove_fails=remove_fails)
    fake_aria = FakeAria2()
    ol = OpenListClient(cfg.openlist_base_url, "t", transport=httpx.MockTransport(fake_ol.handler))
    aria = Aria2Client(cfg.aria2["NAS"].rpc_url, "", transport=httpx.MockTransport(fake_aria.handler))
    worker = Worker(cfg, store, ol, {"NAS": aria}, quarks={"quark": quark} if quark else {})
    return store, worker, fake_ol, fake_aria


def quark_account(fake: FakeQuarkDelete) -> QuarkAccount:
    return QuarkAccount.open("quark", "__pus=abc; __puus=def", transport=httpx.MockTransport(fake.handler))


def share_job(store, *, transfer_fid: str = "d1", count: int = 1) -> str:
    job_id = store.create_job(
        drive="quark", mount="/夸克", subpath="", name="分享任务", delete_after="cloud",
        share_id="abc123", provider="quark",
    )
    store.add_entries(job_id, [(f"S0{i}.mkv", f"S0{i}.mkv", 100) for i in range(count)])
    if transfer_fid:
        store.update_job(job_id, transfer_fid=transfer_fid)
    return job_id


async def test_purge_removes_records_entries_and_events(tmp_path):

    store, worker, _fake_ol, _fake_aria = build(make_config(tmp_path), tree=tree_with())
    job_id = add_job(store, delete_after="")
    entry = store.list_entries(job_id=job_id)[0]
    store.update_entry(entry["id"], status=db.STATUS_CLEANED, cloud_state=db.CLOUD_DELETED)
    store.event("info", "随手记一条", job_id=job_id)

    result = await worker.purge_job(job_id)

    assert result["entries"] == 1
    assert store.get_job(job_id) is None
    assert store.list_entries(job_id=job_id) == []
    assert store.list_events(job_id=job_id, limit=50) == []
    # 任务和它的事件都删了，所以只能记一条全局事件（不能写进一个已经不存在的任务）
    global_events = [e for e in store.list_events(limit=20) if not e["job_id"]]
    assert any("任务已删除" in e["message"] for e in global_events)


async def test_purge_pauses_the_files_still_in_aria2(tmp_path):
    """删除任务只按暂停：aria2 里那条任务留着，才有痕迹可看。"""

    store, worker, _fake_ol, fake_aria = build(make_config(tmp_path), tree=tree_with())
    job_id = add_job(store, delete_after="")
    entry = store.list_entries(job_id=job_id)[0]
    store.update_entry(entry["id"], status=db.STATUS_QUEUED, gid="g7", aria2="NAS")
    fake_aria.tasks["g7"] = {"gid": "g7", "status": "active", "completedLength": "0", "totalLength": "100"}

    result = await worker.purge_job(job_id)

    assert result["paused"] == 1
    assert result["aria2_failed"] == 0
    assert "aria2.forcePause" in fake_aria.calls
    assert "aria2.forceRemove" not in fake_aria.calls      # 不摘任务
    assert "aria2.removeDownloadResult" not in fake_aria.calls  # 记录也不清
    assert fake_aria.tasks["g7"]["status"] == "paused"     # 痕迹还在
    assert store.get_job(job_id) is None


async def test_purge_keeps_the_files_already_paused(tmp_path):
    """已经暂停的条目：本来就在 aria2 里当痕迹，删任务时别再动它。"""

    store, worker, _fake_ol, fake_aria = build(make_config(tmp_path), tree=tree_with())
    job_id = add_job(store, delete_after="")
    entry = store.list_entries(job_id=job_id)[0]
    store.update_entry(entry["id"], status=db.STATUS_PAUSED, gid="g9", aria2="NAS")
    fake_aria.tasks["g9"] = {"gid": "g9", "status": "paused", "completedLength": "0", "totalLength": "100"}

    result = await worker.purge_job(job_id)

    assert result["paused"] == 1
    assert "aria2.forcePause" not in fake_aria.calls      # 本来就是暂停的，不用再按一次
    assert "aria2.forceRemove" not in fake_aria.calls
    assert "aria2.removeDownloadResult" not in fake_aria.calls
    assert fake_aria.tasks["g9"]["status"] == "paused"
    assert store.get_job(job_id) is None


async def test_purge_reports_aria2_that_cannot_be_reached(tmp_path):
    """aria2 里挂着 gid，但套件已经不在配置里：停不掉就得说出来，不能假装删干净了。"""

    store, worker, _fake_ol, _fake_aria = build(make_config(tmp_path), tree=tree_with())
    worker.aria2s = {}                    # 套件被删掉/改名了：按名字拿不到客户端
    job_id = add_job(store, delete_after="")
    entry = store.list_entries(job_id=job_id)[0]
    store.update_entry(entry["id"], status=db.STATUS_DOWNLOADING, gid="g1", aria2="NAS")

    result = await worker.purge_job(job_id)

    assert result["aria2_failed"] == 1        # 连不上就得说出来
    assert store.get_job(job_id) is None      # 停不掉也照样删账，但要报出来


async def test_purge_of_a_share_job_deletes_the_transfer_folder(tmp_path):

    fake = FakeQuarkDelete()
    cfg = make_config(
        tmp_path,
        drives={"quark": DriveConf(key="quark", mount="/夸克", provider="quark", cookie="__pus=abc; __puus=def")},
    )
    store, worker, _fake_ol, _fake_aria = build(cfg, tree=tree_with(), quark=quark_account(fake))
    job_id = share_job(store, transfer_fid="d1")
    entry = store.list_entries(job_id=job_id)[0]
    store.update_entry(entry["id"], status=db.STATUS_DOWNLOADING, cloud_fid="f1", gid="g1", aria2="NAS")

    result = await worker.purge_job(job_id)

    assert result["cloud"] == 1
    assert result["cloud_failed"] == 0
    # 删的是整个转存目录：里面就连"转存了但还没下完"的副本一起清掉了
    assert fake.calls == [["d1"]]
    assert store.get_job(job_id) is None


async def test_purge_of_a_share_job_falls_back_to_the_cloud_fids(tmp_path):
    """转存目录号没了（老数据/上次已经清过）：退回去逐个删，别让副本变孤儿。"""

    fake = FakeQuarkDelete()
    cfg = make_config(
        tmp_path,
        drives={"quark": DriveConf(key="quark", mount="/夸克", provider="quark", cookie="__pus=abc; __puus=def")},
    )
    store, worker, _fake_ol, _fake_aria = build(cfg, tree=tree_with(), quark=quark_account(fake))
    job_id = share_job(store, transfer_fid="")
    entry = store.list_entries(job_id=job_id)[0]
    store.update_entry(entry["id"], status=db.STATUS_VERIFIED, cloud_fid="f1")

    result = await worker.purge_job(job_id)

    assert result["cloud"] == 1
    assert fake.calls == [["f1"]]


async def test_purge_aborts_and_keeps_the_task_when_cloud_is_not_clean(tmp_path):
    """云端没清干净 → 整次删除中止：任务留着、条目停在暂停、条目上记着 cloud_state=failed。

    半清不清最坏：任务删了、转存副本还挂在你盘里，界面上再也找不到它。
    """

    fake = FakeQuarkDelete(fail=True)
    cfg = make_config(
        tmp_path,
        drives={"quark": DriveConf(key="quark", mount="/夸克", provider="quark", cookie="__pus=abc; __puus=def")},
    )
    store, worker, _fake_ol, fake_aria = build(
        cfg, tree=tree_with(), quark=quark_account(fake), remove_fails=True
    )
    job_id = share_job(store, transfer_fid="")
    entry = store.list_entries(job_id=job_id)[0]
    store.update_entry(entry["id"], status=db.STATUS_DOWNLOADING, gid="g5", aria2="NAS", cloud_fid="f1")
    fake_aria.tasks["g5"] = {
        "gid": "g5", "status": "active", "completedLength": "0", "totalLength": "100",
    }

    with pytest.raises(CloudNotClean) as caught:
        await worker.purge_job(job_id)

    assert caught.value.failed == 1
    assert store.get_job(job_id) is not None          # 任务没被删
    fresh = store.get_entry(entry["id"])
    assert fresh["status"] == db.STATUS_PAUSED        # 先停手了，点「继续」还能接着下
    assert fresh["cloud_state"] == db.CLOUD_FAILED    # 页面上那条红字提示就靠它
    assert "aria2.forcePause" in fake_aria.calls      # 只暂停
    assert "aria2.forceRemove" not in fake_aria.calls # 只暂停，不摘任务


async def test_purge_api_answers_409_when_cloud_is_not_clean(tmp_path, monkeypatch):
    """接口层：云端没清干净回 409，页面上那句「删除被拦住了」就是这条。"""

    from fastapi.testclient import TestClient

    from pandl.server import create_app

    fake = FakeQuarkDelete(fail=True)
    cfg = make_config(
        tmp_path,
        drives={"quark": DriveConf(key="quark", mount="/夸克", provider="quark", cookie="__pus=abc; __puus=def")},
    )
    monkeypatch.setattr(
        "pandl.web.common.OpenListClient",
        lambda *a, **kw: _client(FakeOpenList(tree_with(), remove_fails=True)),
    )
    monkeypatch.setattr("pandl.web.common.Aria2Client", lambda *a, **kw: _aria())

    with TestClient(create_app(cfg)) as client:
        state = client.app.state.pandl
        state.worker.quarks = {"quark": quark_account(fake)}
        job_id = share_job(state.store, transfer_fid="")
        entry = state.store.list_entries(job_id=job_id)[0]
        state.store.update_entry(entry["id"], status=db.STATUS_VERIFIED, cloud_fid="f1")

        res = client.post(f"/api/jobs/{job_id}/purge")

        assert res.status_code == 409, res.text
        assert "云端副本没清掉" in res.json()["detail"]
        assert state.store.get_job(job_id) is not None


async def test_purge_api_force_deletes_and_reports_what_is_left(tmp_path, monkeypatch):
    """接口层：409 之后用户选「强制删除」，带 {"force": true} 再来一次就该删掉，并说清留下什么。"""

    from fastapi.testclient import TestClient

    from pandl.server import create_app

    fake = FakeQuarkDelete(fail=True)
    cfg = make_config(
        tmp_path,
        drives={"quark": DriveConf(key="quark", mount="/夸克", provider="quark", cookie="__pus=abc; __puus=def")},
    )
    monkeypatch.setattr(
        "pandl.web.common.OpenListClient",
        lambda *a, **kw: _client(FakeOpenList(tree_with(), remove_fails=True)),
    )
    monkeypatch.setattr("pandl.web.common.Aria2Client", lambda *a, **kw: _aria())

    with TestClient(create_app(cfg)) as client:
        state = client.app.state.pandl
        state.worker.quarks = {"quark": quark_account(fake)}
        job_id = share_job(state.store, transfer_fid="")
        entry = state.store.list_entries(job_id=job_id)[0]
        state.store.update_entry(entry["id"], status=db.STATUS_VERIFIED, cloud_fid="f1")

        res = client.post(f"/api/jobs/{job_id}/purge", json={"force": True})

        assert res.status_code == 200, res.text
        body = res.json()
        assert body["forced"] is True
        assert body["cloud_failed"] == 1          # 如实回给前端，页面上那句「云端还有 N 项」用它
        assert state.store.get_job(job_id) is None


async def test_purge_keeps_the_originals_when_delete_after_is_not_cloud(tmp_path):

    store, worker, fake_ol, _fake_aria = build(make_config(tmp_path), tree=tree_with())
    job_id = add_job(store, delete_after="")
    entry = store.list_entries(job_id=job_id)[0]
    store.update_entry(entry["id"], status=db.STATUS_VERIFIED)

    result = await worker.purge_job(job_id)

    assert result["cloud"] == 0
    assert fake_ol.removed == []          # 云端一个字节都没动


async def test_purge_deletes_finished_originals_when_delete_after_is_cloud(tmp_path):

    store, worker, fake_ol, _fake_aria = build(make_config(tmp_path), tree=tree_with())
    job_id = add_job(store, delete_after="cloud")
    entry = store.list_entries(job_id=job_id)[0]
    store.update_entry(entry["id"], status=db.STATUS_VERIFIED)

    result = await worker.purge_job(job_id)

    assert result["cloud"] >= 1
    assert ("/ali/影片", ["S00.mkv"]) in fake_ol.removed


@pytest.mark.asyncio
async def test_purge_reports_missing_job(tmp_path):

    _store, worker, _fake_ol, _fake_aria = build(make_config(tmp_path), tree=tree_with())

    with pytest.raises(LookupError):
        await worker.purge_job("nope")


async def test_schedule_skips_a_job_that_is_being_deleted(tmp_path):

    store, worker, _fake_ol, fake_aria = build(make_config(tmp_path), tree=tree_with())
    job_id = add_job(store, delete_after="")
    worker._deleting.add(job_id)          # purge 正在删这个任务

    await worker.tick()

    assert "aria2.addUri" not in fake_aria.calls
    assert store.list_entries(job_id=job_id)[0]["status"] == db.STATUS_PENDING


async def test_submit_parks_the_gid_if_the_row_was_deleted_meanwhile(tmp_path):
    """取链/提交是 await 出来的空档：这中间这一行被 ✕ 了，刚拿到的 gid 必须立刻按暂停。"""

    store, worker, _fake_ol, fake_aria = build(make_config(tmp_path), tree=tree_with())
    job_id = add_job(store, delete_after="")
    entry = store.list_entries(job_id=job_id)[0]
    client = worker.aria2s["NAS"]
    original = client.add_uri

    async def add_uri_then_delete_row(*args, **kwargs):
        gid = await original(*args, **kwargs)
        store.update_entry(entry["id"], status=db.STATUS_DELETED, gid="", speed=0)
        return gid

    client.add_uri = add_uri_then_delete_row
    await worker.tick()

    assert "aria2.forcePause" in fake_aria.calls           # 只按暂停，任务留着当痕迹
    assert "aria2.forceRemove" not in fake_aria.calls
    fresh = store.get_entry(entry["id"])
    assert fresh["status"] == db.STATUS_DELETED
    assert fresh["gid"] == ""


async def test_purge_does_not_ask_aria2_when_everything_is_done(tmp_path):
    """全下完的任务删除时一个 RPC 都不发：任务删除就是「对每个没完成的文件点删除」，
    这里没有没完成的文件，所以没有请求。"""

    store, worker, _fake_ol, fake_aria = build(make_config(tmp_path), tree=tree_with())
    job_id = add_job(store, delete_after="")
    entry = store.list_entries(job_id=job_id)[0]
    store.update_entry(entry["id"], status=db.STATUS_VERIFIED, gid="g9", aria2="NAS")
    fake_aria.tasks["g9"] = {"gid": "g9", "status": "complete",
                             "completedLength": "100", "totalLength": "100"}

    before = len(fake_aria.calls)
    result = await worker.purge_job(job_id)

    assert result["paused"] == 0
    assert [c for c in fake_aria.calls[before:] if c.startswith("aria2.")] == []
    assert store.get_job(job_id) is None


def test_purge_api_deletes_the_task_and_never_touches_files(tmp_path, monkeypatch):

    from fastapi.testclient import TestClient

    from pandl.server import create_app

    drives = {
        "aliyun": DriveConf(key="aliyun", mount="/ali"),
        "local": DriveConf(key="local", mount="/dl"),
    }
    cfg = make_config(tmp_path, drives=drives, poll_interval=999)
    monkeypatch.setenv("PAN_DL_CONFIG", str(tmp_path / "none.yaml"))

    tree = tree_with(files=1)
    tree["/dl"] = [("aliyun-影片", True)]
    tree["/dl/aliyun-影片"] = [("影片", True)]
    tree["/dl/aliyun-影片/影片"] = [("S00.mkv", False)]
    fake_ol = FakeOpenList(tree)
    monkeypatch.setattr("pandl.web.common.OpenListClient", lambda *a, **kw: _client(fake_ol))
    monkeypatch.setattr("pandl.web.common.Aria2Client", lambda *a, **kw: _aria())

    with TestClient(create_app(cfg)) as client:
        state = client.app.state.pandl
        job_id = add_job(state.store, delete_after="")
        entry = state.store.list_entries(job_id=job_id)[0]
        state.store.update_entry(entry["id"], status=db.STATUS_CLEANED, cloud_state=db.CLOUD_DELETED)

        assert client.post("/api/jobs/nope/purge").status_code == 404

        # 老前端会带 {"files": true} 过来：忽略它，盘上一个文件都不许删
        res = client.post(f"/api/jobs/{job_id}/purge", json={"files": True})
        assert res.status_code == 200, res.text
        body = res.json()
        assert body["ok"] is True
        assert body["entries"] == 1
        assert fake_ol.removed == []
        assert state.store.get_job(job_id) is None
        assert all(job["id"] != job_id for job in client.get("/api/overview").json()["jobs"])


def test_task_page_has_the_delete_button(tmp_path):

    from fastapi.testclient import TestClient

    from pandl.server import create_app

    with TestClient(create_app(make_config(tmp_path))) as client:
        page = client.get("/").text
    assert 'data-act="purge"' in page
    assert "删除任务" in page


def _client(fake_ol):
    return OpenListClient("http://ol.local:5255", "t", transport=httpx.MockTransport(fake_ol.handler))


def _aria():
    return Aria2Client("http://aria2/jsonrpc", "", transport=httpx.MockTransport(FakeAria2().handler))


async def test_submit_does_not_touch_aria2_when_the_job_is_deleted_while_linking(tmp_path):
    """取链这段空档里任务被删了：地址拿到了也不许再往 aria2 里塞任务。

    以前是「先 add_uri，再发现行没了，再 remove」——那一天文件已经开始下了；现在在
    提交之前就复检，aria2 里一条都不该出现。
    """

    store, worker, _fake_ol, fake_aria = build(make_config(tmp_path), tree=tree_with())
    job_id = add_job(store, delete_after="")
    entry = store.list_entries(job_id=job_id)[0]

    async def link_then_purge(*args, **kwargs):
        worker._deleting.add(job_id)      # 用户此刻点了「删除任务」
        store.delete_job(job_id)          # purge 把账删了
        return Target(url="http://link/S00", via="direct", host="pan.quark.cn", size=100)

    worker._link = link_then_purge
    await worker.tick()

    assert "aria2.addUri" not in fake_aria.calls
    assert "aria2.forceRemove" not in fake_aria.calls
    assert store.get_entry(entry["id"]) is None


def test_recover_puts_linking_back_to_pending_and_leaves_the_rest_alone(tmp_path):
    """服务重启后按记录的状态接着跑：只有"取链取到一半"这种死状态要放回待下载。"""

    store, worker, _fake_ol, _fake_aria = build(make_config(tmp_path), tree=tree_with())
    running = add_job(store, delete_after="", count=1)
    entry = store.list_entries(job_id=running)[0]
    store.update_entry(entry["id"], status=db.STATUS_LINKING, error="取直链…")
    paused = store.create_job(drive="aliyun", mount="/ali", subpath="影片", name="用户暂停的", delete_after="")
    store.add_entries(paused, [("S08.mkv", "S08.mkv", 100)])
    store.update_job(paused, paused=1)

    assert worker.recover() == 1

    fresh = store.get_entry(entry["id"])
    assert fresh["status"] == db.STATUS_PENDING
    assert fresh["error"] == ""
    assert store.get_job(running)["paused"] == 0       # 任务本身照旧跑，不再被强行暂停
    assert store.get_job(paused)["paused"] == 1        # 用户按的暂停不动
    assert worker.recover() == 0                      # 再跑一次没东西可修


# ---------------------------------------------------------------- 强制删除

async def test_purge_can_be_forced_when_cloud_will_not_come_clean(tmp_path):
    """云端怎么都删不掉的留客，用户选「强制删除」：任务照删，把没清掉的项数如实回给前端。"""

    fake = FakeQuarkDelete(fail=True)
    cfg = make_config(
        tmp_path,
        drives={"quark": DriveConf(key="quark", mount="/夸克", provider="quark", cookie="__pus=abc; __puus=def")},
    )
    store, worker, _ol, _aria = build(
        cfg, tree=tree_with(), quark=quark_account(fake), remove_fails=True
    )
    job_id = share_job(store)

    result = await worker.purge_job(job_id, force=True)

    assert result["forced"] is True
    assert result["cloud_failed"] == 1
    assert store.get_job(job_id) is None
    global_events = [e for e in store.list_events(limit=20) if not e["job_id"]]
    assert any("强制删除" in e["message"] for e in global_events)


async def test_purge_falls_back_to_openlist_when_the_account_cannot_delete(tmp_path):
    """账号自己的删除接口失灵时让 OpenList 代删，别把任务卡在「云端没清干净」。"""

    fake = FakeQuarkDelete(fail=True)
    cfg = make_config(
        tmp_path,
        drives={"quark": DriveConf(key="quark", mount="/夸克", provider="quark", cookie="__pus=abc; __puus=def")},
    )
    store, worker, fake_ol, _aria = build(cfg, tree=tree_with(), quark=quark_account(fake))
    job_id = share_job(store)          # transfer_fid="d1"

    result = await worker.purge_job(job_id)

    assert result["cloud"] == 1
    assert fake_ol.removed == [("/夸克/pan_download", ["分享任务"])]
    assert store.get_job(job_id) is None


async def test_purge_force_keeps_the_task_when_nothing_failed(tmp_path):

    store, worker, _ol, _aria = build(make_config(tmp_path), tree=tree_with())
    job_id = add_job(store, delete_after="")
    store.update_entry(store.list_entries(job_id=job_id)[0]["id"], status=db.STATUS_CLEANED)

    result = await worker.purge_job(job_id, force=True)

    assert result["forced"] is False        # 本来就没东西要清，不算"强制"
    assert result["cloud_failed"] == 0


async def test_purge_treats_a_deleted_transfer_folder_as_clean(tmp_path):
    """上次删失败、用户自己动手删了：这次先看一眼，目录不在就算清干净，别再拦着不让删。"""

    fake = FakeQuarkDelete(gone=True)
    cfg = make_config(
        tmp_path,
        drives={"quark": DriveConf(key="quark", mount="/夸克", provider="quark", cookie="__pus=abc; __puus=def")},
    )
    store, worker, _ol, _aria = build(
        cfg, tree=tree_with(), quark=quark_account(fake), remove_fails=True
    )
    job_id = share_job(store)

    result = await worker.purge_job(job_id)

    assert result["cloud"] == 1
    assert result["cloud_failed"] == 0
    assert fake.calls == []                 # 已经没了，不用再删一次
    assert store.get_job(job_id) is None


class MissingOpenList(FakeOpenList):
    """`fs/get` 对不在树里的路径报"没找到"：模拟用户已经自己去网盘删了文件。"""

    def handler(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/fs/get":
            body = json.loads(request.content or b"{}")
            path = "/" + str(body.get("path") or "/").strip("/")
            if path not in self.tree:
                return httpx.Response(200, json={"code": 500, "message": "object not found"})
        return super().handler(request)


class UnreachableOpenList(FakeOpenList):
    """网盘根本连不上：remove 和 get 都回同一句"网络不可达"。"""

    def handler(self, request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"code": 500, "message": "network is unreachable"})


async def test_cleanup_cloud_still_reports_failure_when_the_drive_is_unreachable(tmp_path):
    """连不上不是"已经删掉了"：任务不能因为网盘掉线就被删掉，云端那些副本还在。"""

    cfg = make_config(tmp_path)
    store, worker, _ol, _aria = build(cfg, tree=tree_with())
    job_id = add_job(store, delete_after="cloud", count=1)
    entry = store.list_entries(job_id=job_id)[0]
    store.update_entry(entry["id"], status=db.STATUS_VERIFIED)
    fake = UnreachableOpenList(tree_with())
    worker.openlist = OpenListClient("http://ol", "t", transport=httpx.MockTransport(fake.handler))

    with pytest.raises(CloudNotClean):
        await worker.purge_job(job_id)

    assert store.get_job(job_id) is not None
    assert store.get_entry(entry["id"])["cloud_state"] == db.CLOUD_FAILED


async def test_cleanup_cloud_counts_a_file_that_is_already_gone_as_cleaned(tmp_path):
    """挂载盘：remove 报错时先 stat 一眼，查不到就当清干净了（否则永远"还有 1 项没清掉"）。"""

    cfg = make_config(tmp_path)
    store, worker, _ol, _aria = build(cfg, tree=tree_with())
    job_id = add_job(store, delete_after="cloud", count=1)
    entry = store.list_entries(job_id=job_id)[0]
    store.update_entry(entry["id"], status=db.STATUS_VERIFIED)

    gone = MissingOpenList({})              # 树是空的：那个文件确实不在了
    gone.remove_fails = True                # 而且 remove 会像"删个不存在的文件"那样报错
    worker.openlist = OpenListClient(
        cfg.openlist_base_url, "t", transport=httpx.MockTransport(gone.handler)
    )

    result = await worker.purge_job(job_id)

    assert result["cloud"] == 1
    assert result["cloud_failed"] == 0
    assert store.get_job(job_id) is None


# ---------------------------------------------------------------- 重启后对状态

def _seed_running(store, fake_aria, *, status: str, gid: str = "g9", task: dict | None = None) -> tuple[str, dict]:
    """造一条"库里写着在跑"的条目，顺便安排好 aria2 那边的样子。"""

    job_id = add_job(store, delete_after="", count=1)
    entry = store.list_entries(job_id=job_id)[0]
    store.update_entry(entry["id"], status=status, gid=gid, aria2="NAS")
    if task is not None:
        fake_aria.tasks[gid] = {"gid": gid, "files": [], **task}
    return entry["id"], store.get_entry(entry["id"])


async def test_refresh_statuses_picks_up_a_download_that_finished_while_we_were_down(tmp_path):

    store, worker, _ol, fake_aria = build(make_config(tmp_path), tree=tree_with())
    entry_id, _ = _seed_running(store, fake_aria, status=db.STATUS_DOWNLOADING, task={
        "status": "complete", "completedLength": "100", "totalLength": "100",
        "downloadSpeed": "0", "errorCode": "0", "errorMessage": "",
    })

    assert await worker.refresh_statuses() == 1

    assert store.get_entry(entry_id)["status"] in (db.STATUS_VERIFIED, db.STATUS_CLEANED)


async def test_refresh_statuses_follows_aria2_when_someone_paused_it(tmp_path):

    store, worker, _ol, fake_aria = build(make_config(tmp_path), tree=tree_with())
    entry_id, _ = _seed_running(store, fake_aria, status=db.STATUS_DOWNLOADING, task={
        "status": "paused", "completedLength": "40", "totalLength": "100",
        "downloadSpeed": "0", "errorCode": "0", "errorMessage": "",
    })

    assert await worker.refresh_statuses() == 1
    fresh = store.get_entry(entry_id)
    assert fresh["status"] == db.STATUS_PAUSED
    assert fresh["done"] == 40


async def test_refresh_statuses_flips_paused_back_when_aria2_says_it_is_running(tmp_path):

    store, worker, _ol, fake_aria = build(make_config(tmp_path), tree=tree_with())
    entry_id, _ = _seed_running(store, fake_aria, status=db.STATUS_PAUSED, task={
        "status": "active", "completedLength": "10", "totalLength": "100",
        "downloadSpeed": "2048", "errorCode": "0", "errorMessage": "",
    })

    assert await worker.refresh_statuses() == 1
    fresh = store.get_entry(entry_id)
    assert fresh["status"] == db.STATUS_DOWNLOADING
    assert fresh["speed"] == 2048


async def test_refresh_statuses_marks_entries_aria2_forgot_as_gone(tmp_path):

    store, worker, _ol, _fake_aria = build(make_config(tmp_path), tree=tree_with())
    entry_id, _ = _seed_running(store, fake_aria=None or _fake_aria, status=db.STATUS_DOWNLOADING, gid="vanish")

    assert await worker.refresh_statuses() == 1
    fresh = store.get_entry(entry_id)
    assert fresh["status"] == db.STATUS_REMOVED
    assert "aria2" in fresh["error"]


async def test_refresh_statuses_leaves_everything_alone_when_aria2_is_down(tmp_path):

    store, worker, _ol, fake_aria = build(make_config(tmp_path), tree=tree_with())
    entry_id, _ = _seed_running(store, fake_aria, status=db.STATUS_DOWNLOADING, task={
        "status": "active", "completedLength": "10", "totalLength": "100",
        "downloadSpeed": "0", "errorCode": "0", "errorMessage": "",
    })
    worker.aria2s = {}                       # aria2 没起来

    assert await worker.refresh_statuses() == 0
    assert store.get_entry(entry_id)["status"] == db.STATUS_DOWNLOADING
