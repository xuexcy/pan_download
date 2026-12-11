"""骨架测试：不连真机，用 httpx 的 MockTransport 假装 OpenList 和 aria2。"""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from pandl.infra import db
from pandl.api.aria2_api import Aria2Client
from pandl.infra.config import Aria2Conf, Config, DriveConf
from pandl.infra.db import Store
from pandl.api.openlist_api import OpenListClient, OpenListError
from pandl.pool import pipeline
from pandl.pool.pipeline import Worker, base_dir, entry_action, entry_dir


def make_config(tmp_path: Path, **over) -> Config:
    base = dict(
        openlist_base_url="http://ol",
        openlist_token="alist-test",
        db_path=tmp_path / "pool.db",
        poll_interval=0,
        max_attempts=2,
        retry_backoff=0,
        default_aria2="NAS",
        aria2={"NAS": Aria2Conf(name="NAS", rpc_url="http://aria2/jsonrpc", secret="", dest_dir="/dl")},
        drives={"aliyun": DriveConf(key="aliyun", mount="/ali")},
    )
    base.update(over)
    return Config(**base)


class FakeOpenList:

    async def storages(self):
        return []


    """假装 OpenList：/api/fs/get 返回固定 raw_url，可按路径设定大小。"""

    def __init__(self, sizes: dict[str, int] | None = None, *, fail: bool = False):
        self.sizes = sizes or {}
        self.fail = fail

    def handler(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content or b"{}")
        if self.fail:
            return httpx.Response(401, json={"code": 401, "message": "Guest user is disabled"})
        if request.url.path == "/api/fs/list":
            content = [{"name": "阿里云盘", "is_dir": True,
                        "mount_details": {"total_space": 105 * 1024**3, "used_space": 22 * 1024**3,
                                          "free_space": 83 * 1024**3}}]
            return httpx.Response(200, json={"code": 200, "data": {"content": content}})
        path = body["path"]
        size = self.sizes.get(path, 100)
        return httpx.Response(200, json={"code": 200, "data": {
            "name": path.rsplit("/", 1)[-1], "size": size, "is_dir": False,
            "raw_url": f"https://cdn.example/{Path(path).name}", "header": {"User-Agent": "ua"}, "provider": "AliyundriveOpen",
        }})


class FakeAria2:
    """假装 aria2：记住 gid，可以把任务状态推到 complete / error。"""

    def __init__(self):
        self.tasks: dict[str, dict] = {}
        self.calls: list[str] = []
        self.down = False
        # aria2 里排队的文件数：调度器拿它判断「到了排队阈值没有」
        self.waiting = 0
        # 远端 aria2 自己的下载目录（getGlobalOption 的 dir），套件没配目录时拿它兜底
        self.dir = "/downloads"

    def handler(self, request: httpx.Request) -> httpx.Response:
        if self.down:
            raise httpx.ConnectError("boom", request=request)
        payload = json.loads(request.content)
        method, params = payload["method"], payload["params"]
        self.calls.append(method)
        if method == "aria2.addUri":
            gid = f"g{len(self.tasks) + 1}"
            self.tasks[gid] = {
                "gid": gid, "status": "active", "completedLength": "0", "totalLength": "100",
                "downloadSpeed": "0", "errorCode": "0", "errorMessage": "",
                "files": [{"uris": [{"uri": params[0][0]}]}],
                "options": params[1],
            }
            return httpx.Response(200, json={"id": "1", "jsonrpc": "2.0", "result": gid})
        if method == "aria2.tellStatus":
            gid = params[0]
            if gid not in self.tasks:
                return httpx.Response(200, json={"id": "1", "jsonrpc": "2.0",
                                                 "error": {"code": 1, "message": "GID is not found"}})
            return httpx.Response(200, json={"id": "1", "jsonrpc": "2.0", "result": self.tasks[gid]})
        if method in ("aria2.forcePause", "aria2.unpause"):
            # 真 aria2 会真的把任务停住/放开：假接口也得跟着改状态，否则「暂停后是 paused」
            # 这件事在测试里根本不成立（poll 会照着 active 把条目翻回下载中）。
            task = self.tasks.get(params[0])
            if task is not None:
                task["status"] = "paused" if method == "aria2.forcePause" else "active"
            return httpx.Response(200, json={"id": "1", "jsonrpc": "2.0", "result": "OK"})
        if method == "aria2.getVersion":
            return httpx.Response(200, json={"id": "1", "jsonrpc": "2.0", "result": {"version": "1.36.0"}})
        if method == "aria2.getGlobalStat":
            return httpx.Response(200, json={"id": "1", "jsonrpc": "2.0", "result": {
                "numWaiting": str(self.waiting), "numActive": "0", "numStopped": "0",
                "downloadSpeed": "0"}})
        if method == "aria2.getGlobalOption":
            return httpx.Response(200, json={"id": "1", "jsonrpc": "2.0",
                                             "result": {"dir": self.dir, "conf-path": "/config/aria2.conf"}})
        return httpx.Response(200, json={"id": "1", "jsonrpc": "2.0", "result": "OK"})

    def finish(self, gid: str) -> None:
        self.tasks[gid].update(status="complete", completedLength="100", totalLength="100")

    def error(self, gid: str, code: int = 22, message: str = "HTTP response header was bad") -> None:
        self.tasks[gid].update(status="error", errorCode=str(code), errorMessage=message)


@pytest.fixture()
def rig(tmp_path):
    cfg = make_config(tmp_path)
    store = Store(cfg.db_path)
    fake_ol, fake_aria = FakeOpenList(), FakeAria2()
    ol = OpenListClient("http://ol", "t", transport=httpx.MockTransport(fake_ol.handler))
    aria = Aria2Client("http://aria2/jsonrpc", "", transport=httpx.MockTransport(fake_aria.handler))
    worker = Worker(cfg, store, ol, {"NAS": aria})
    yield cfg, store, worker, fake_ol, fake_aria
    store.close()


def add_job(store: Store, sizes: list[int], *, subpath: str = "影片") -> str:
    job_id = store.create_job(drive="aliyun", mount="/ali", subpath=subpath, name="测试任务")
    store.add_entries(
        job_id,
        [(f"影片/S0{i}.mkv", f"S0{i}.mkv", size) for i, size in enumerate(sizes)],
    )
    return job_id


async def test_submit_then_complete(rig):
    cfg, store, worker, fake_ol, fake_aria = rig
    job_id = add_job(store, [100])
    await worker.tick()  # 取链 + 提交

    entry = store.list_entries(job_id=job_id)[0]
    assert entry["status"] == db.STATUS_QUEUED
    assert entry["gid"] == "g1"
    assert entry["url_host"] == "cdn.example"
    assert fake_aria.tasks["g1"]["options"]["header"] == ["User-Agent: ua"]
    assert fake_aria.tasks["g1"]["options"]["dir"] == "/dl/测试任务/影片"

    fake_aria.finish("g1")
    await worker.tick()
    entry = store.list_entries(job_id=job_id)[0]
    assert entry["status"] == db.STATUS_CLEANED
    assert store.get_job(job_id)["status"] == "completed"


async def test_error_retries_then_fails(rig):
    cfg, store, worker, fake_ol, fake_aria = rig
    job_id = add_job(store, [100])
    await worker.tick()
    fake_aria.error("g1")
    await worker.tick()  # 第一次失败 → retry（max_attempts=2）
    entry = store.list_entries(job_id=job_id)[0]
    assert entry["status"] == db.STATUS_RETRY
    assert entry["attempts"] == 1
    assert fake_aria.tasks["g1"]["status"] == "paused"
    assert "aria2.forcePause" in fake_aria.calls

    await worker.tick()  # 重新取链、重新提交 → g2
    entry = store.list_entries(job_id=job_id)[0]
    assert entry["status"] == db.STATUS_QUEUED
    assert entry["gid"] == "g2"

    fake_aria.error("g2")
    await worker.tick()
    entry = store.list_entries(job_id=job_id)[0]
    assert entry["status"] == db.STATUS_FAILED
    assert store.get_job(job_id)["status"] == "failed"


async def test_unreachable_aria2_does_not_burn_an_attempt(rig):
    cfg, store, worker, fake_ol, fake_aria = rig
    job_id = add_job(store, [100])
    await worker.tick()

    fake_aria.down = True
    await worker.tick()
    entry = store.list_entries(job_id=job_id)[0]
    assert entry["status"] == db.STATUS_QUEUED
    assert entry["attempts"] == 0
    assert entry["gid"] == "g1"
    assert "aria2.forcePause" not in fake_aria.calls

    fake_aria.down = False
    fake_aria.finish("g1")
    await worker.tick()
    assert store.list_entries(job_id=job_id)[0]["status"] == db.STATUS_CLEANED


async def test_entry_pause_and_resume_only_touch_aria2(rig):
    """单个文件的暂停/继续：状态跟着 aria2 走，不动任务级 paused，也不动别的文件。"""
    cfg, store, worker, _ol, fake_aria = rig
    job_id = add_job(store, [10, 10])
    await worker.tick()
    first, second = store.list_entries(job_id=job_id)
    assert first["status"] == db.STATUS_QUEUED and second["status"] == db.STATUS_QUEUED

    assert await entry_action(worker, first["id"], "pause") == {"ok": True, "status": db.STATUS_PAUSED}
    assert "aria2.forcePause" in fake_aria.calls
    assert store.get_entry(first["id"])["status"] == db.STATUS_PAUSED
    assert store.get_entry(second["id"])["status"] == db.STATUS_QUEUED
    assert store.get_job(job_id)["paused"] == 0

    # aria2 那边被手动停了也要把条目写成 paused（否则页面上没有「继续」可点）
    fake_aria.tasks[second["gid"]]["status"] = "paused"
    await worker.tick()
    assert store.get_entry(second["id"])["status"] == db.STATUS_PAUSED

    assert await entry_action(worker, first["id"], "resume") == {"ok": True, "status": db.STATUS_QUEUED}
    assert "aria2.unpause" in fake_aria.calls
    # 停着的文件仍然算「还有活没干完」，任务不是已完成
    assert store.get_job(job_id)["status"] == "running"


def test_poll_asks_aria2_for_connection_count():
    """问进度时要连 `connections` 一起要——夸克按连接限速，没这个数说不清快慢。"""
    assert "connections" in pipeline.KEYS


async def test_connection_count_follows_aria2_and_resets(rig):
    """跑着的时候记 aria2 实际开了几条连接；停/下完一律回 0，页面上不留过期的条数。"""
    cfg, store, worker, _ol, fake_aria = rig
    job_id = add_job(store, [100, 100])
    await worker.tick()
    first = store.list_entries(job_id=job_id)[0]

    fake_aria.tasks[first["gid"]].update(
        status="active", completedLength="10", downloadSpeed="2048", connections="109"
    )
    await worker.tick()
    fresh = store.get_entry(first["id"])
    assert fresh["speed"] == 2048 and fresh["conn"] == 109

    assert await entry_action(worker, first["id"], "pause") == {"ok": True, "status": db.STATUS_PAUSED}
    assert store.get_entry(first["id"])["conn"] == 0

    assert await entry_action(worker, first["id"], "resume") == {"ok": True, "status": db.STATUS_QUEUED}
    fake_aria.finish(first["gid"])
    await worker.tick()
    assert store.get_entry(first["id"])["conn"] == 0


async def test_stale_error_is_cleared_once_the_task_runs(rig):
    """报错清得掉：任务在 aria2 里重新跑起来之后，上一次失败的红字不能一直挂着。"""
    cfg, store, worker, _ol, fake_aria = rig
    job_id = add_job(store, [100, 100])
    await worker.tick()
    first = store.list_entries(job_id=job_id)[0]

    store.update_entry(first["id"], error="aria2 里已没有这个任务（被外部删除或 aria2 重启）")
    fake_aria.tasks[first["gid"]].update(status="active", completedLength="10", downloadSpeed="2048")
    await worker.tick()
    fresh = store.get_entry(first["id"])
    assert fresh["status"] == db.STATUS_DOWNLOADING and fresh["error"] == ""


async def test_entry_actions_reject_wrong_state(rig):
    cfg, store, worker, _ol, _aria = rig
    job_id = add_job(store, [10])
    entry = store.list_entries(job_id=job_id)[0]
    with pytest.raises(ValueError, match="排队中或下载中"):
        await entry_action(worker, entry["id"], "pause")  # pending 还没提交
    with pytest.raises(ValueError, match="不在暂停中"):
        await entry_action(worker, entry["id"], "resume")
    with pytest.raises(ValueError, match="只有失败"):
        await entry_action(worker, entry["id"], "retry")
    with pytest.raises(ValueError, match="不认识的操作"):
        await entry_action(worker, entry["id"], "remove")  # 动作名统一成 delete 了
    with pytest.raises(LookupError):
        await entry_action(worker, "nope", "pause")


async def test_entry_retry_requeues_failed(rig):
    cfg, store, worker, _ol, fake_aria = rig
    job_id = add_job(store, [100])
    await worker.tick()
    fake_aria.error("g1")
    await worker.tick()   # 第一次失败 → retry
    await worker.tick()   # 重新取链、重新提交 → g2
    fake_aria.error("g2")
    await worker.tick()   # max_attempts=2：第二次失败就停在 failed
    entry = store.list_entries(job_id=job_id)[0]
    assert entry["status"] == db.STATUS_FAILED and entry["attempts"] == 2

    assert await entry_action(worker, entry["id"], "retry") == {"ok": True, "status": db.STATUS_PENDING}
    entry = store.get_entry(entry["id"])
    assert entry["attempts"] == 0 and entry["gid"] == "" and entry["error"] == ""
    await worker.tick()
    assert store.get_entry(entry["id"])["status"] == db.STATUS_QUEUED


async def test_entry_delete_does_not_ask_aria2_about_a_finished_file(rig):
    """已下完的行删掉时不该向 aria2 发任何请求：它没有活在那儿，问了也没用。"""

    cfg, store, worker, _ol, fake_aria = rig
    job_id = add_job(store, [100])
    await worker.tick()
    entry = store.list_entries(job_id=job_id)[0]
    fake_aria.finish(entry["gid"])
    await worker.tick()                                    # → verified
    fresh = store.get_entry(entry["id"])
    assert fresh["status"] in (db.STATUS_VERIFIED, db.STATUS_CLEANED)   # 下完了（这盘还会顺手清源）
    assert fresh["gid"] == entry["gid"]                    # gid 还挂着，所以得靠状态判断

    before = len(fake_aria.calls)
    await entry_action(worker, entry["id"], "delete")

    assert [c for c in fake_aria.calls[before:] if c.startswith("aria2.")] == []
    assert store.get_entry(entry["id"])["status"] == db.STATUS_DELETED


async def test_entry_delete_parks_it_in_aria2(rig):
    """✕ 只划账：在 aria2 里按暂停（任务留着当痕迹）、状态写 deleted，盘上和云端的文件都不动。"""
    cfg, store, worker, _ol, fake_aria = rig
    job_id = add_job(store, [10, 10])
    await worker.tick()
    first, second = store.list_entries(job_id=job_id)

    assert await entry_action(worker, first["id"], "delete") == {"ok": True, "status": db.STATUS_DELETED}
    assert "aria2.forcePause" in fake_aria.calls
    assert "aria2.forceRemove" not in fake_aria.calls
    assert fake_aria.tasks[first["gid"]]["status"] == "paused"   # 痕迹留在 aria2 里（按 gid 认，别假设它一定是 g1）
    assert store.get_entry(first["id"])["status"] == db.STATUS_DELETED
    assert store.get_entry(first["id"])["gid"] == ""
    # 还没下完的另一个文件照跑，任务不算完成
    assert store.get_job(job_id)["status"] == "running"

    await entry_action(worker, second["id"], "delete")
    # 全删光了：没有活要干了，任务收尾成 completed（不能永远卡在「进行中」）
    assert store.get_job(job_id)["status"] == "completed"
    with pytest.raises(ValueError, match="已经删掉"):
        await entry_action(worker, second["id"], "delete")
    # 删掉的行不能再重试回来：界面上已经不显示它了，重试会变成幽灵任务
    with pytest.raises(ValueError, match="只有失败"):
        await entry_action(worker, second["id"], "retry")


async def test_oversize_file_allowed_when_window_empty(rig):
    cfg, store, worker, _ol, _aria = rig
    job_id = add_job(store, [5 * 1024**3])
    await worker.tick()
    entry = store.list_entries(job_id=job_id)[0]
    assert entry["status"] == db.STATUS_QUEUED


async def test_paused_job_not_scheduled(rig):
    cfg, store, worker, _ol, _aria = rig
    job_id = add_job(store, [10])
    store.update_job(job_id, paused=1)
    await worker.tick()
    assert store.list_entries(job_id=job_id)[0]["status"] == db.STATUS_PENDING


async def test_link_failure_backs_off(rig):
    cfg, store, worker, fake_ol, _aria = rig
    fake_ol.fail = True
    job_id = add_job(store, [10])
    await worker.tick()
    entry = store.list_entries(job_id=job_id)[0]
    assert entry["status"] == db.STATUS_RETRY
    assert "token 无效" in entry["error"] or "拒绝访问" in entry["error"]


def test_entry_dir_keeps_subdirs_and_puts_the_job_name_under_it():
    """落盘是 `<dest>/<网盘>-<子路径|root>/<任务名>/<相对路径的父目录>`。

    任务名这一层不能省：同一块盘、同一子路径下的任务以前共用一个 `aliyun-root/`，
    两个任务的同名文件会撞在一起，也分不清哪些文件是哪个任务下的。
    """

    job = {"drive": "aliyun", "subpath": "剧集", "name": "Pocoyo"}
    assert entry_dir("/dl", job, "剧集/S01/E01.mkv") == ("/dl/Pocoyo/剧集/S01", "E01.mkv")
    assert entry_dir("/dl", job, "E01.mkv") == ("/dl/Pocoyo", "E01.mkv")
    assert entry_dir("", job, "E01.mkv") == ("Pocoyo", "E01.mkv")
    # 名字里的斜杠不能变成新目录；空白名字要有兜底
    assert entry_dir("/dl", {"drive": "quark", "name": "a/b"}, "x.mkv") == ("/dl/a_b", "x.mkv")
    assert entry_dir("/dl", {"drive": "quark", "name": "  "}, "x.mkv") == ("/dl/job", "x.mkv")


def test_base_dir_prefers_suite_then_remote_then_empty():
    """落盘基路径的取法：套件的 dest_dir 优先，其次远端 aria2 自己的 dir，两个都没有才空。"""
    assert base_dir("/dl/", "/downloads") == "/dl/"
    assert base_dir("   ", "/downloads") == "/downloads"
    assert base_dir("", "  /downloads  ") == "/downloads"
    assert base_dir("", "") == ""


async def test_submit_asks_remote_aria2_for_dir_when_suite_has_none(tmp_path):
    """套件没填「下载目录」→ 先问远端 aria2 自己的 dir，再拼任务名，发的是绝对路径。

    这是 OpenList 网页端「发送到 Aria2」的做法（先 `aria2.getGlobalOption` 读对方的
    `dir`）。以前这里会把任务名当相对路径发出去，aria2 按自己的 cwd 解析 → error 18
    「无法创建指定目录」，生产上那条「八仙」就是这么挂的。
    """
    cfg = make_config(
        tmp_path,
        aria2={"NAS": Aria2Conf(name="NAS", rpc_url="http://aria2/jsonrpc", dest_dir="")},
    )
    store = Store(cfg.db_path)
    fake_ol, fake_aria = FakeOpenList(), FakeAria2()
    ol = OpenListClient("http://ol", "t", transport=httpx.MockTransport(fake_ol.handler))
    aria = Aria2Client("http://aria2/jsonrpc", "", transport=httpx.MockTransport(fake_aria.handler))
    worker = Worker(cfg, store, ol, {"NAS": aria})
    try:
        job_id = add_job(store, [100])
        await worker.tick()
        entry = store.list_entries(job_id=job_id)[0]
        assert entry["status"] == db.STATUS_QUEUED
        assert "aria2.getGlobalOption" in fake_aria.calls
        assert fake_aria.tasks["g1"]["options"]["dir"] == "/downloads/测试任务/影片"
    finally:
        store.close()


async def test_remote_dir_is_asked_once_per_tick(tmp_path):
    """一套没配下载目录的 aria2：一轮 tick 里只问一次远端 dir，不是每个文件问一遍。"""
    cfg = make_config(
        tmp_path,
        aria2={"NAS": Aria2Conf(name="NAS", rpc_url="http://aria2/jsonrpc", dest_dir="")},
    )
    store = Store(cfg.db_path)
    fake_ol, fake_aria = FakeOpenList(), FakeAria2()
    ol = OpenListClient("http://ol", "t", transport=httpx.MockTransport(fake_ol.handler))
    aria = Aria2Client("http://aria2/jsonrpc", "", transport=httpx.MockTransport(fake_aria.handler))
    worker = Worker(cfg, store, ol, {"NAS": aria})
    try:
        add_job(store, [100, 100, 100])
        await worker.tick()
        assert len(fake_aria.tasks) == 3
        assert fake_aria.calls.count("aria2.getGlobalOption") == 1
    finally:
        store.close()


async def test_submit_fails_loudly_when_neither_side_has_a_dir(tmp_path):
    """套件没配、远端 aria2 的 dir 也是空的：当场判永久失败并说清楚。

    绝不退回相对路径——那只会让 aria2 在它自己的 cwd 里建目录失败，报一个
    「无法创建指定目录」，人还得再猜一遍。
    """
    cfg = make_config(
        tmp_path,
        aria2={"NAS": Aria2Conf(name="NAS", rpc_url="http://aria2/jsonrpc", dest_dir="")},
    )
    store = Store(cfg.db_path)
    fake_ol, fake_aria = FakeOpenList(), FakeAria2()
    fake_aria.dir = ""
    ol = OpenListClient("http://ol", "t", transport=httpx.MockTransport(fake_ol.handler))
    aria = Aria2Client("http://aria2/jsonrpc", "", transport=httpx.MockTransport(fake_aria.handler))
    worker = Worker(cfg, store, ol, {"NAS": aria})
    try:
        job_id = add_job(store, [100])
        await worker.tick()
        entry = store.list_entries(job_id=job_id)[0]
        assert entry["status"] == db.STATUS_FAILED
        assert "不知道该往哪下" in entry["error"]
        assert fake_aria.tasks == {}  # 一个字节都没往 aria2 递
    finally:
        store.close()


async def test_capacity_from_mount_details():
    fake = FakeOpenList()
    ol = OpenListClient("http://ol", "t", transport=httpx.MockTransport(fake.handler))
    caps = await ol.mount_capacities()
    cap = caps["/阿里云盘"]
    assert cap.known and cap.total_gb == pytest.approx(105.0, abs=0.1)
    assert cap.free_gb == pytest.approx(83.0, abs=0.1)


async def test_openlist_error_levels():
    fake = FakeOpenList(fail=True)
    ol = OpenListClient("http://ol", "t", transport=httpx.MockTransport(fake.handler))
    with pytest.raises(OpenListError) as info:
        await ol.list_dir("/")
    assert info.value.reachable is True  # 能连上、被拒 → 黄灯


async def test_poll_follows_a_paused_entry_that_gets_resumed_in_aria2(rig):
    """暂停只是"这一刻"的状态：aria2 里一恢复，库里就得跟着回到下载中。

    暂停的条目也必须在 `poll()` 的范围里——否则在 aria2 面板里手工恢复之后，页面会
    永远显示「已暂停」，而文件其实已经在跑了。
    """

    cfg, store, worker, _ol, fake_aria = rig
    job_id = add_job(store, [10])
    await worker.tick()
    entry = store.list_entries(job_id=job_id)[0]
    assert (await entry_action(worker, entry["id"], "pause"))["status"] == db.STATUS_PAUSED

    fake_aria.tasks[entry["gid"]]["status"] = "active"
    await worker.tick()

    assert store.get_entry(entry["id"])["status"] == db.STATUS_DOWNLOADING


async def test_poll_marks_a_paused_entry_whose_gid_is_gone(rig):
    """停着的文件在 aria2 里被删了：写成「aria2 里没了」，不是失败、也不自动重投。"""

    cfg, store, worker, _ol, fake_aria = rig
    job_id = add_job(store, [10])
    await worker.tick()
    entry = store.list_entries(job_id=job_id)[0]
    await entry_action(worker, entry["id"], "pause")
    fake_aria.tasks.pop(entry["gid"])

    await worker.tick()

    fresh = store.get_entry(entry["id"])
    assert fresh["status"] == db.STATUS_REMOVED
    assert "aria2 里已没有" in fresh["error"]
    assert store.get_job(job_id)["status"] != "failed"


async def test_poll_leaves_a_paused_entry_alone_when_aria2_is_unreachable(rig):
    """查不到就下次再说：把一条停着的文件写成失败，只会让用户以为它坏掉了。"""

    cfg, store, worker, _ol, _fake_aria = rig
    job_id = add_job(store, [10])
    await worker.tick()
    entry = store.list_entries(job_id=job_id)[0]
    await entry_action(worker, entry["id"], "pause")

    worker.aria2s = {}
    await worker.tick()

    assert store.get_entry(entry["id"])["status"] == db.STATUS_PAUSED


async def test_submits_in_directory_then_file_order_not_by_size(tmp_path):
    """排队顺序按「目录/文件名」，不按文件大小：小文件不该插到前面去。

    以前 `entries` 表自己按 `size ASC` 排，调度器照那个顺序往 aria2 塞，一批剧集就变成
    一会儿这个目录、一会儿那个目录。这里用一个大小与路径顺序完全相反的组合钉住它。
    """

    cfg = make_config(tmp_path, )
    store = Store(cfg.db_path)
    fake_ol, fake_aria = FakeOpenList(), FakeAria2()
    ol = OpenListClient("http://ol", "t", transport=httpx.MockTransport(fake_ol.handler))
    aria = Aria2Client("http://aria2/jsonrpc", "", transport=httpx.MockTransport(fake_aria.handler))
    worker = Worker(cfg, store, ol, {"NAS": aria})

    job_id = store.create_job(drive="aliyun", mount="/ali", subpath="影片", name="顺序")
    store.add_entries(
        job_id,
        [
            ("影片/b/02.mkv", "02.mkv", 900),   # 入库最早、体积最大
            ("影片/a/01.mkv", "01.mkv", 300),
            ("影片/b/01.mkv", "01.mkv", 800),
            ("影片/a/02.mkv", "02.mkv", 200),   # 入库最晚、体积最小
        ],
    )

    submitted: list[str] = []
    real = worker._submit

    async def spy(entry, job, drive):
        submitted.append(entry["rel_path"])
        await real(entry, job, drive)

    worker._submit = spy
    # 一轮只推一批（一个目录），两个目录就是两轮
    await worker.tick()
    await worker.tick()
    assert submitted == [
        "影片/a/01.mkv",
        "影片/a/02.mkv",
        "影片/b/01.mkv",
        "影片/b/02.mkv",
    ]
    store.close()


def _rig_with(tmp_path, **over):
    cfg = make_config(tmp_path, **over)
    store = Store(cfg.db_path)
    fake_ol, fake_aria = FakeOpenList(), FakeAria2()
    ol = OpenListClient("http://ol", "t", transport=httpx.MockTransport(fake_ol.handler))
    aria = Aria2Client("http://aria2/jsonrpc", "", transport=httpx.MockTransport(fake_aria.handler))
    return cfg, store, Worker(cfg, store, ol, {"NAS": aria}), fake_aria


async def test_submits_every_pending_file_when_the_round_cap_is_zero(tmp_path):
    """并发归 aria2：本地不再按「同时下几个」卡窗口，有待下的就按路径顺序递过去。

    以前本地有个「同时在飞的条目数」窗口（2），不管 aria2 那边排不排得下，本地最多只放
    2 个出去，用户看到的就是「永远只有两个文件在下载」。
    """
    _cfg, store, worker, _fake = _rig_with(tmp_path, )
    job_id = add_job(store, [10, 20, 30, 40, 50])

    submitted: list[str] = []
    real = worker._submit

    async def spy(entry, job, drive):
        submitted.append(entry["rel_path"])
        await real(entry, job, drive)

    worker._submit = spy
    await worker.tick()
    assert submitted == [
        "影片/S00.mkv",
        "影片/S01.mkv",
        "影片/S02.mkv",
        "影片/S03.mkv",
        "影片/S04.mkv",
    ]
    assert len(store.list_entries(job_id=job_id, statuses=(db.STATUS_QUEUED,))) == 5
    store.close()


async def test_stops_submitting_when_aria2_queue_hits_the_pause_threshold(tmp_path):
    """aria2 里排队数到阈值就停手，日志只说一次；回落到恢复阈值以下按名额继续递。"""
    _cfg, store, worker, fake_aria = _rig_with(
        tmp_path,
        queue_pause_threshold=2,
        queue_resume_threshold=1,
    )
    job_id = add_job(store, [10, 20, 30])

    submitted: list[str] = []
    real = worker._submit

    async def spy(entry, job, drive):
        submitted.append(entry["rel_path"])
        await real(entry, job, drive)

    worker._submit = spy

    fake_aria.waiting = 2          # 已经排到暂停阈值：这一轮一个都不许递
    await worker.tick()
    assert submitted == []
    said = " | ".join(str(row["message"]) for row in store.list_events(job_id=job_id, limit=200))
    assert "已排队 2 个" in said

    await worker.tick()            # 还是排队中：不该反复刷同一条日志
    assert submitted == []
    said = " | ".join(str(row["message"]) for row in store.list_events(job_id=job_id, limit=200))
    assert said.count("已排队 2 个") == 1

    # 回落到恢复阈值：重新放行，但名额 = 暂停阈值 2 − 排队 1 = 1，一轮只递一个
    fake_aria.waiting = 1
    await worker.tick()
    assert submitted == ["影片/S00.mkv"]
    said = " | ".join(str(row["message"]) for row in store.list_events(job_id=job_id, limit=200))
    assert "排队降到 1 个" in said
    await worker.tick()
    await worker.tick()
    assert submitted == ["影片/S00.mkv", "影片/S01.mkv", "影片/S02.mkv"]
    store.close()


async def test_a_giant_file_is_submitted_like_any_other(tmp_path):
    """5 GB 这种「一个就顶满」的文件也不再特殊对待：容量闸没了，谁先谁下。"""

    _cfg, store, worker, _fake = _rig_with(tmp_path)
    job_id = store.create_job(drive="aliyun", mount="/ali", subpath="影片", name="大文件")
    store.add_entries(job_id, [("影片/大.mkv", "大.mkv", 5 * 10**9), ("影片/小.srt", "小.srt", 1024)])

    await worker.tick()
    assert {e["rel_path"]: e["status"] for e in store.list_entries(job_id=job_id)} == {
        "影片/大.mkv": db.STATUS_QUEUED,
        "影片/小.srt": db.STATUS_QUEUED,
    }
    store.close()
