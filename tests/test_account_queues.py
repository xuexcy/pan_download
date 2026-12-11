"""账号队列：一个网盘账号一条严格 FIFO 队列（转存、不转存各一条）。

这里钉住五件事：
1. 同一目录的一批文件只发一条 `save` 请求；
2. 同一个账号的多个任务共用一条队列，谁先入队谁先下；
3. 容量不够、账号超额都**不判失败**：条目原地等，不消耗重试次数；
4. 一台 aria2 只是"出口"：同一账号的条目可以发往不同机器，名额按机器各算各的；
5. 比整盘还大的文件只在盘几乎空着时才放行。
"""

from __future__ import annotations

import json

import httpx
import pytest

from pandl.api.aria2_api import Aria2Client
from pandl.api.openlist_api import DriveCapacity
from pandl.api.tianyi_api import TianyiError
from pandl.infra import db
from pandl.infra.config import Aria2Conf, Config, DriveConf
from pandl.infra.db import Store
from pandl.pool.pipeline import Worker
from pandl.pool.quark_account import QuarkAccount

from test_pipeline import FakeAria2

MOUNT = "/夸克"


class FakeBatchQuark:
    """假装夸克：分享里两个目录各两集；save 收几条就回几个 fid，并真的写进目标目录。"""

    def __init__(self, *, reject_capacity: bool = False) -> None:
        self.reject_capacity = reject_capacity
        # 官方 `member` 接口的读数；默认由 build() 对齐到假 OpenList，测不一致时自己改
        self.mirror_openlist = True
        self.total = 100_000
        self.used = 0
        self.saves: list[tuple[str, list[str]]] = []  # (目标目录 fid, 提交的文件号)
        self.files: dict[str, list[dict]] = {}  # 目录 fid -> 行
        self.created: list[str] = []  # 建出来的目录名
        self.n = 0
        self._pending: list[str] = []
        # >0 时：save 之后目标目录里记这个大小，用来模拟"分享列表报的大小不对"
        self.real_size = 0
        self._names: dict[str, str] = {}  # 分享里的文件号 -> 文件名

    def handler(self, request: httpx.Request) -> httpx.Response:
        ok = lambda data: httpx.Response(200, json={"status": 200, "code": 0, "data": data})
        path = request.url.path
        if path == "/1/clouddrive/member":
            return ok({"total_capacity": self.total, "use_capacity": self.used})
        if path == "/1/clouddrive/share/sharepage/token":
            return ok({"stoken": "st"})
        if path == "/1/clouddrive/share/sharepage/detail":
            pdir = request.url.params.get("pdir_fid")
            here = {
                "0": [
                    {"fid": "d1", "file_name": "S01", "dir": True, "size": 0},
                    {"fid": "d2", "file_name": "S02", "dir": True, "size": 0},
                ],
                "d1": [
                    {"fid": "f11", "file_name": "01.mkv", "dir": False, "size": 100, "share_fid_token": "t11"},
                    {"fid": "f12", "file_name": "02.mkv", "dir": False, "size": 100, "share_fid_token": "t12"},
                ],
                "d2": [
                    {"fid": "f21", "file_name": "01.mkv", "dir": False, "size": 100, "share_fid_token": "t21"},
                ],
            }
            rows = here.get(pdir, [])
            for row in rows:
                self._names[str(row["fid"])] = str(row["file_name"])
            return ok({"share": {"title": "批次分享", "fid_list": ["sr"]}, "list": rows})
        if path == "/1/clouddrive/file/sort":
            return ok({"list": self.files.get(request.url.params.get("pdir_fid") or "", [])})
        if path == "/1/clouddrive/file":
            body = json.loads(request.content or b"{}")
            self.created.append(str(body.get("file_name") or ""))
            return ok({"fid": f"dir-{len(self.created)}"})
        if path == "/1/clouddrive/share/sharepage/save":
            if self.reject_capacity:
                return httpx.Response(
                    200,
                    json={"status": 400, "code": 32003, "message": "capacity limit[0]", "data": {}},
                )
            body = json.loads(request.content or b"{}")
            to_dir = str(body.get("to_pdir_fid") or "")
            names = [str(body.get("pwd_id") or "")]  # 只用来占位，名字在下面按序补
            count = len(list(body.get("fid_list") or []))
            fids = [f"own-{self.n + i + 1}" for i in range(count)]
            self.n += count
            self.saves.append((to_dir, fids))
            if self.real_size:
                share_fids = [str(x) for x in (body.get("fid_list") or [])]
                bucket = self.files.setdefault(to_dir, [])
                for index, fid in enumerate(fids):
                    name = self._names.get(share_fids[index], "") if index < len(share_fids) else ""
                    bucket.append({"fid": fid, "file_name": name, "dir": False, "size": self.real_size})
            self._pending = fids
            return ok({"task_id": "t-save"})
        if path == "/1/clouddrive/task":
            return ok({"status": 2, "save_as": {"save_as_top_fids": self._pending}})
        if path == "/1/clouddrive/file/download":
            body = json.loads(request.content or b"{}")
            return ok(
                [
                    {"fid": fid, "download_url": f"https://dl.quark.example/{fid}?sign=zzz"}
                    for fid in (body.get("fids") or [])
                ]
            )
        return httpx.Response(404, json={"code": 404, "message": "not found"})


class FakeCapacityOpenList:
    """只提供两件东西：转存落点（挂载根 fid）和容量读数。"""

    def __init__(self, *, free: int | None = 10_000, total: int = 100_000, known: bool = True) -> None:
        self.free = free
        self.total = total
        self.known = known
        self.reads: list[bool] = []

    async def mount_root_fid(self, mount: str, *, driver: str = "") -> str:
        return "mfid"

    async def mount_capacity(self, mount: str, *, refresh: bool = True) -> DriveCapacity:
        self.reads.append(refresh)
        if self.free is None:
            return DriveCapacity(mount=mount, total=self.total, used=0, free=0, known=False)
        return DriveCapacity(
            mount=mount, total=self.total, used=self.total - self.free, free=self.free, known=self.known
        )


def make_config(
    tmp_path,
    *,
    aria2: dict[str, Aria2Conf] | None = None,
    pause_at: int = 200,
    resume_at: int = 100,
) -> Config:
    return Config(
        queue_pause_threshold=pause_at,
        queue_resume_threshold=resume_at,
        openlist_base_url="http://ol",
        openlist_token="alist-test",
        db_path=tmp_path / "pool.db",
        poll_interval=0,
        max_attempts=2,
        retry_backoff=0,
        default_aria2="NAS",
        aria2=aria2
        or {"NAS": Aria2Conf(name="NAS", rpc_url="http://aria2/jsonrpc", dest_dir="/dl")},
        drives={
            "quark": DriveConf(
                key="quark", mount=MOUNT, provider="quark", cookie="__pus=abc; __puus=def"
            )
        },
    )


def build(cfg: Config, *, openlist=None, fake_quark=None, fake_aria=None):
    store = Store(cfg.db_path)
    fake_quark = fake_quark or FakeBatchQuark()
    fake_aria = fake_aria or FakeAria2()
    openlist = openlist if openlist is not None else FakeCapacityOpenList()
    if isinstance(openlist, FakeCapacityOpenList) and fake_quark.mirror_openlist:
        fake_quark.total = openlist.total
        fake_quark.used = openlist.total - (openlist.free or 0)
    quark = QuarkAccount.open(
        "quark", cfg.drives["quark"].cookie, transport=httpx.MockTransport(fake_quark.handler)
    )
    # 每套 aria2 一个客户端，共用同一个假 transport（都是同一台假机器）
    arias = {
        name: Aria2Client(name_url.rpc_url, "", transport=httpx.MockTransport(fake_aria.handler))
        for name, name_url in cfg.aria2.items()
    }
    worker = Worker(cfg, store, openlist, arias, quarks={"quark": quark})
    return store, worker, fake_aria, fake_quark, openlist


def add_job(store: Store, name: str, paths: list[tuple[str, str, int]], *, aria2: str = "") -> str:
    """建一条分享任务，条目按给定的 (rel_path, share_fid, size) 勾好。"""

    job_id = store.create_job(
        drive="quark", mount=MOUNT, subpath="", name=name,
        delete_after="cloud", share_id="share123", provider="quark", aria2=aria2,
    )
    store.add_share_entries(
        job_id,
        [
            {
                "rel_path": rel,
                "name": rel.rsplit("/", 1)[-1],
                "size": size,
                "share_fid": fid,
                "share_token": fid.replace("f", "t"),
            }
            for rel, fid, size in paths
        ],
    )
    return job_id


def submitted_order(store: Store, worker: Worker) -> list[str]:
    """按当前入队顺序把「能提交的」列出来（用真实队列判断，避免测试自己重写规则）。"""

    jobs = {j["id"]: j for j in store.list_jobs()}
    out: list[str] = []
    keys = worker.queue_keys()
    for account, aria2 in keys:
        for item in worker.queue_items(account, aria2):
            job = jobs.get(item["job_id"])
            assert job is not None
            out.append(item["rel_path"])
    return out


async def test_one_directory_is_one_save_call(tmp_path):
    """同一目录的两集只发一条 save 请求，转存成功后逐条提交下载。"""

    store, worker, fake_aria, fake_quark, _ol = build(make_config(tmp_path))
    job_id = add_job(
        store, "一部剧", [("S01/01.mkv", "f11", 100), ("S01/02.mkv", "f12", 100)]
    )
    await worker.tick()

    assert len(fake_quark.saves) == 1, fake_quark.saves
    _dir, fids = fake_quark.saves[0]
    assert len(fids) == 2
    entries = store.list_entries(job_id=job_id)
    assert [e["status"] for e in entries] == [db.STATUS_QUEUED] * 2
    assert sorted(e["cloud_fid"] for e in entries) == ["own-1", "own-2"]
    store.close()


async def test_two_jobs_share_one_fifo_queue(tmp_path):
    """同一个账号的两个任务共用一条队列：先入队的那条任务的条目全部先走。"""

    store, worker, _aria, fake_quark, _ol = build(make_config(tmp_path))
    first = add_job(store, "先建的", [("S01/01.mkv", "f11", 100)])
    second = add_job(store, "后建的", [("S02/01.mkv", "f21", 100)])

    assert submitted_order(store, worker) == ["S01/01.mkv", "S02/01.mkv"]
    # 一轮只推一批：先入队那条任务的一个目录先走，另一条下一轮才轮到
    await worker.tick()
    await worker.tick()
    order = [
        row["rel_path"]
        for row in store.list_entries(statuses=(db.STATUS_QUEUED, db.STATUS_DOWNLOADING))
    ]
    assert order == ["S01/01.mkv", "S02/01.mkv"]
    # 两个任务的副本落在各自的目录里（各一次 save）
    assert len(fake_quark.saves) == 2
    assert store.list_entries(job_id=first)[0]["cloud_fid"] == "own-1"
    assert store.list_entries(job_id=second)[0]["cloud_fid"] == "own-2"
    store.close()


async def test_capacity_shortage_keeps_entries_waiting(tmp_path):
    """盘上只剩 50、队头要 100：整队等着，不判失败、不消耗次数。"""

    store, worker, _aria, _quark, ol = build(
        make_config(tmp_path), openlist=FakeCapacityOpenList(free=50, total=100_000)
    )
    job_id = add_job(store, "大文件", [("S01/01.mkv", "f11", 100)])
    await worker.tick()

    entry = store.list_entries(job_id=job_id)[0]
    assert entry["status"] == db.STATUS_PENDING
    assert entry["attempts"] == 0
    assert entry["cloud_fid"] == ""
    assert ol.reads  # 确实问过容量
    # 页面上要说出"在等什么"：条目仍是待下载，但任务带一条等待说明
    waiting = worker.queue_waiting(store.get_job(job_id))
    assert waiting is not None
    assert waiting["reason"] == "capacity"
    assert "容量不够" in waiting["text"] and "等待中" in waiting["text"]
    # 一条任务只有"所有文件都在等"才算等待中：这里一个文件都没在跑，所以 only=True
    assert waiting["only"] is True
    store.close()


async def test_waiting_is_only_reported_when_nothing_is_in_flight(tmp_path):
    """任务卡只留一个状态值：还有文件在下载/排队就是"进行中"，不能一边写"等待中"。

    等待说明（text）照样给——详情里要能说清在等什么；只有 only 会变成 False。
    """

    store, worker, _aria, _quark, _ol = build(
        make_config(tmp_path), openlist=FakeCapacityOpenList(free=50, total=100_000)
    )
    job_id = add_job(
        store, "两集", [("S01/01.mkv", "f11", 100), ("S01/02.mkv", "f12", 100)]
    )
    await worker.tick()
    waiting = worker.queue_waiting(store.get_job(job_id))
    assert waiting is not None and waiting["only"] is True

    first = store.list_entries(job_id=job_id)[0]
    store.update_entry(first["id"], status=db.STATUS_DOWNLOADING, gid="g1")
    waiting = worker.queue_waiting(store.get_job(job_id))
    assert waiting is not None
    assert waiting["only"] is False
    assert "容量不够" in waiting["text"]
    store.close()


async def test_capacity_error_backs_off_and_probes_one_file(tmp_path):
    """账号回过 32003：不判失败，标脏重读，改成一次只探一个，退避一阵再来。"""

    store, worker, _aria, quark, _ol = build(
        make_config(tmp_path), fake_quark=FakeBatchQuark(reject_capacity=True)
    )
    job_id = add_job(
        store, "超额", [("S01/01.mkv", "f11", 100), ("S01/02.mkv", "f12", 100)]
    )
    await worker.tick()

    entries = store.list_entries(job_id=job_id)
    assert [e["status"] for e in entries] == [db.STATUS_PENDING] * 2
    assert [e["attempts"] for e in entries] == [0, 0]
    account = worker.accounts.state("quark")
    assert account is not None and account.probe_only
    said = " | ".join(str(row["message"]) for row in store.list_events(job_id=job_id, limit=100))
    assert "说没空间了" in said
    store.close()


async def test_huge_file_only_goes_in_when_the_disk_is_nearly_empty(tmp_path):
    """比整盘还大的文件：盘上还有别人的副本就不放行，腾空了才试一次。

    夸克只校验"写之前账号是否已超额"，空盘上它会放行一个 21.49 GiB 的文件写进 10 GiB
    的盘（2026-12-06 实况），所以这里必须替它把关。
    """

    cfg = make_config(tmp_path)
    ol = FakeCapacityOpenList(free=50_000, total=100_000)  # 盘上还有一半东西
    store, worker, _aria, _quark, _ol = build(cfg, openlist=ol)
    job_id = add_job(store, "超大", [("S01/01.mkv", "f11", 150_000)])  # 比整盘还大

    await worker.tick()
    entry = store.list_entries(job_id=job_id)[0]
    assert entry["status"] == db.STATUS_PENDING
    assert entry["overflow"] == 1
    waiting = worker.queue_waiting(store.get_job(job_id))
    assert waiting is not None and waiting["reason"] == "big"
    assert "空出来" in waiting["text"]

    # 盘腾空了：让它独占一次（官方接口才是读数来源，请空它）
    ol.free = 95_000
    _quark.used = 5_000
    account = worker.accounts.state("quark")
    assert account is not None and account.view() is not None
    account.view().invalidate()
    await worker.tick()
    entry = store.list_entries(job_id=job_id)[0]
    assert entry["status"] in (db.STATUS_QUEUED, db.STATUS_DOWNLOADING)
    store.close()


async def test_one_account_is_one_queue_even_with_two_aria2(tmp_path):
    """一个账号只有一条队列：条目各自发往自己的 aria2，队列不按机器分裂。"""

    cfg = make_config(
        tmp_path,
        aria2={
            "NAS": Aria2Conf(name="NAS", rpc_url="http://aria2/jsonrpc", dest_dir="/dl"),
            "远端": Aria2Conf(name="远端", rpc_url="http://aria2/jsonrpc", dest_dir="/dl"),
        },
    )
    store, worker, fake_aria, _quark, _ol = build(cfg)
    add_job(store, "走默认", [("S01/01.mkv", "f11", 100)])
    add_job(store, "走远端", [("S02/01.mkv", "f21", 100)], aria2="远端")

    keys = worker.queue_keys()
    assert [(key[0].provider, key[1]) for key in keys] == [("quark", "transfer")]
    await worker.tick()
    assert len(store.list_entries(statuses=(db.STATUS_QUEUED, db.STATUS_DOWNLOADING))) == 2
    assert fake_aria.calls.count("aria2.getGlobalStat") == 2  # 两台出口各问一次自己的水位
    store.close()


async def test_a_round_never_takes_more_than_one_aria2_can_still_take(tmp_path):
    """一轮取件不超过任何一台的名额：飞牛只剩 1 个名额，就不会从它那儿取 2 个。"""

    cfg = make_config(
        tmp_path,
        aria2={
            "NAS": Aria2Conf(name="NAS", rpc_url="http://aria2/jsonrpc", dest_dir="/dl"),
            "远端": Aria2Conf(name="远端", rpc_url="http://aria2/jsonrpc", dest_dir="/dl"),
        },
        pause_at=1,
        resume_at=0,
    )
    store, worker, fake_aria, _quark, _ol = build(cfg)
    job_id = add_job(
        store, "两条都走默认", [("S01/01.mkv", "f11", 100), ("S01/02.mkv", "f12", 100)]
    )
    remote_job = add_job(store, "走远端", [("S02/01.mkv", "f21", 100)], aria2="远端")

    await worker.tick()

    entries = store.list_entries(job_id=job_id)
    assert [e["status"] for e in entries] == [db.STATUS_QUEUED, db.STATUS_PENDING]
    # 灰机还空着也不许跳过队头：网盘按账号限速，多喂一台只是抢同一份带宽
    assert [e["status"] for e in store.list_entries(job_id=remote_job)] == [db.STATUS_PENDING]
    # 这一轮已经取走一个：名额用完只是"下一轮接着取"，不算在等
    job = store.get_job(job_id)
    assert worker.queue_waiting(job) is None

    # 下一轮飞牛的名额被在下的那个占着（配额 0），这才是真的在等
    fake_aria.waiting = 1
    await worker.tick()
    waiting = worker.queue_waiting(store.get_job(job_id))
    assert waiting is not None and waiting["reason"] == "gate"
    assert "NAS" in waiting["text"] and "等待中" in waiting["text"]
    store.close()


def test_entries_are_numbered_in_path_order(tmp_path):
    """入队序号按 dir/name 发：勾选顺序、入库顺序都不影响谁先下。"""

    store = Store(tmp_path / "pool.db")
    job_id = store.create_job(drive="quark", mount=MOUNT, subpath="", name="顺序")
    store.add_share_entries(
        job_id,
        [
            {"rel_path": "S02/02.mkv", "name": "02.mkv", "size": 900, "share_fid": "a"},
            {"rel_path": "S01/01.mkv", "name": "01.mkv", "size": 300, "share_fid": "b"},
            {"rel_path": "S02/01.mkv", "name": "01.mkv", "size": 800, "share_fid": "c"},
        ],
    )
    order = [
        row["rel_path"] for row in store.list_entries(job_id=job_id, order="queue")
    ]
    assert order == ["S01/01.mkv", "S02/01.mkv", "S02/02.mkv"]
    assert [row["queue_seq"] for row in store.list_entries(job_id=job_id, order="queue")] == [1, 2, 3]
    store.close()


async def test_official_capacity_wins_over_openlist(tmp_path, caplog):
    """容量以官方接口为准：OpenList 说只剩 1 字节、官方说还剩 10 KB，就得照样装批。

    2026-12-05 那次超额转存就是被 OpenList 的旧读数骗的（它滞后一分钟以上），所以这条
    顺序不能反过来。日志里同时留一道 OpenList 的读数，用来观察它到底差多少。
    """

    caplog.set_level("INFO", logger="pandl.queue")
    fake_quark = FakeBatchQuark()
    fake_quark.mirror_openlist = False
    fake_quark.total = 100_000
    fake_quark.used = 90_000  # 官方：还剩 10 KB
    ol = FakeCapacityOpenList(free=1, total=100_000)  # OpenList：谎报只剩 1 字节
    store, worker, _aria, _fake, _ol = build(make_config(tmp_path), openlist=ol, fake_quark=fake_quark)

    add_job(store, "一部剧", [("S01/01.mkv", "f11", 100), ("S01/02.mkv", "f12", 100)])
    await worker.tick()

    assert len(fake_quark.saves) == 1, "官方读数够装，就该一次装两条"
    assert [r["status"] for r in store.list_entries()] == ["queued", "queued"]
    assert "OpenList剩余=" in caplog.text, "日志要留下 OpenList 的读数好对账"


async def test_official_failure_keeps_last_reading_and_skips_openlist(tmp_path):
    """官方接口读不到就不再问 OpenList：两家同源，而 OpenList 还会给旧值。"""

    fake_quark = FakeBatchQuark()
    fake_quark.mirror_openlist = False
    fake_quark.total = 0
    fake_quark.used = 0  # 官方回"没容量"，capacity() 抛错
    ol = FakeCapacityOpenList(free=100_000, total=100_000)
    store, worker, _aria, _fake, _ol = build(make_config(tmp_path), openlist=ol, fake_quark=fake_quark)

    add_job(store, "一部剧", [("S01/01.mkv", "f11", 100)])
    await worker.tick()

    assert ol.reads == [], "官方失败不应再问 OpenList"
    # 容量未知时退化成「一次一个文件」的探测，照样能往前走
    assert [r["status"] for r in store.list_entries()] == ["queued"]


def test_quota_backoff_grows_and_quiets(tmp_path):
    """连续 32003：头两次 1 分钟，第三次起 10 分钟，事件只记第一次和第三次。"""

    store, worker, _aria, _fake, _ol = build(make_config(tmp_path))
    add_job(store, "一部剧", [("S01/01.mkv", "f11", 100)])
    entry = store.list_entries()[0]
    job = store.list_jobs()[0]
    drive = worker.cfg.drives["quark"]
    account = worker.accounts.state("quark")

    for now in (1_000.0, 1_100.0, 1_200.0):
        worker._quota_backoff(
            account, drive, job, [entry], account.view(drive), RuntimeError("32003"), now
        )

    assert account.quota_hits == 3
    assert account.cool_until == 1_200.0 + 600.0
    warns = [e for e in store.list_events(limit=20) if e["level"] == "warn"]
    assert len(warns) == 2, [w["message"] for w in warns]
    assert "连续第 3 次" in warns[0]["message"]


async def test_other_provider_capacity_error_waits_instead_of_failing(tmp_path):
    """阿里/天翼/移动说"没空间"：也走退避等待，不能当普通失败烧掉重试次数。

    只有夸克给 32003 这个码，另外三家只能靠文案认。以前 `except QuarkError` 捕不到它们的
    异常，异常一路冒到 schedule，每 5 秒记一条错误事件，条目还留在 pending 干耗。
    """

    store, worker, _aria, _fake, _ol = build(make_config(tmp_path))
    job_id = add_job(store, "一部剧", [("S01/01.mkv", "f11", 100)])
    entry = store.list_entries(job_id=job_id)[0]
    job = store.get_job(job_id)
    drive = worker.cfg.drives["quark"]
    account = worker.accounts.state("quark")

    async def boom(*_a, **_k):
        raise TianyiError("空间不足，转存失败", code="QUOTA")

    worker._save_group = boom  # type: ignore[method-assign]
    await worker._transfer_batch(account, job, drive, None, "S01", [entry])

    after = store.get_entry(entry["id"])
    assert after["status"] == db.STATUS_PENDING, after["status"]
    assert after["attempts"] == 0
    assert account.probe_only is True
    assert account.cooling(worker.now()) > 0
    events = [e["message"] for e in store.list_events(limit=10)]
    assert any("没空间" in m for m in events), events
    store.close()


async def test_successful_batch_leaves_probe_mode(tmp_path):
    """降级成「一次只探一个」之后，真的转进去一批就该退出，否则一次 32003 跟一辈子。"""

    store, worker, _aria, fake_quark, _ol = build(make_config(tmp_path))
    job_id = add_job(store, "一部剧", [("S01/01.mkv", "f11", 100)])
    account = worker.accounts.state("quark")
    account.probe_only = True

    await worker.tick()

    assert account.probe_only is False
    assert len(fake_quark.saves) == 1
    assert [r["status"] for r in store.list_entries(job_id=job_id)] == ["queued"]
    store.close()


async def test_listing_size_is_corrected_from_the_disk(tmp_path):
    """分享列表报的大小不可信时，转存回查拿盘上的真实大小写回条目。

    139 实测把 2.98 GB 报成 1.4 MiB（`coSize` 不可信）：按错的数装批会一次塞进远超
    预计的体积，进度条的分母也是错的。回查读的是我们自己盘上的目录，那里的 size 才准。
    """

    fake = FakeBatchQuark()
    fake.real_size = 5_000
    store, worker, _aria, _quark, _ol = build(make_config(tmp_path), fake_quark=fake)
    job_id = add_job(store, "大小纠正", [("S01/01.mkv", "f11", 100)])

    await worker.tick()

    entry = store.list_entries(job_id=job_id)[0]
    assert entry["size"] == 5_000, entry
    assert entry["status"] == db.STATUS_QUEUED
    said = " | ".join(str(row["message"]) for row in store.list_events(job_id=job_id, limit=100))
    assert "按盘上的实际大小改正" in said, said
    store.close()


async def test_unknown_size_never_overwrites_the_listing(tmp_path):
    """回查读不出大小时（列表里没这个字段）不许拿 0 覆盖原值。"""

    store, worker, _aria, _quark, _ol = build(make_config(tmp_path))
    job_id = add_job(store, "读不出大小", [("S01/01.mkv", "f11", 100)])

    await worker.tick()

    assert store.list_entries(job_id=job_id)[0]["size"] == 100
    store.close()


async def test_aria2_total_length_corrects_the_listing_size(tmp_path):
    """aria2 报的 totalLength 是唯一可信的大小：分享列表和盘上元数据都可能报错。

    139 实测把 2.98 GB 报成 1.4 MiB，转存出来的副本在它自己盘上也照样报 1.4 MiB，
    所以回查纠正不了，只有等 aria2 拿到 Content-Length 才知道真大小。
    """

    store, worker, fake_aria, _quark, _ol = build(make_config(tmp_path))
    job_id = add_job(store, "aria2 纠正", [("S01/01.mkv", "f11", 100)])

    await worker.tick()
    entry = store.list_entries(job_id=job_id)[0]
    fake_aria.tasks[entry["gid"]]["totalLength"] = "5000"

    await worker.tick()

    entry = store.list_entries(job_id=job_id)[0]
    assert entry["size"] == 5_000, entry
    assert entry["total"] == 5_000
    said = " | ".join(str(row["message"]) for row in store.list_events(job_id=job_id, limit=100))
    assert "按 aria2 的实际大小改正" in said, said
    store.close()


async def test_finished_job_does_not_borrow_the_queue_wait(tmp_path):
    """同一条队列里已经下完的任务不显示"等待中"：它自己没有要等的东西。

    队列是账号级的：别人队的头被容量卡住时，这条已经下完的任务不该跟着挂"等待中"。
    """

    store, worker, _aria, _quark, _ol = build(
        make_config(tmp_path), openlist=FakeCapacityOpenList(free=0, total=100_000)
    )
    done_job = add_job(store, "早就下完的", [("S01/01.mkv", "f11", 100)])
    entry = store.list_entries(job_id=done_job)[0]
    store.update_entry(entry["id"], status=db.STATUS_CLEANED)
    store.update_job(done_job, status="completed")
    waiting_job = add_job(store, "在等的", [("S02/01.mkv", "f21", 100)])

    await worker.tick()

    jobs = {job["id"]: job for job in store.list_jobs()}
    assert worker.queue_waiting(jobs[waiting_job])["reason"] == "capacity"
    assert worker.queue_waiting(jobs[done_job]) is None
    store.close()


async def test_paused_job_does_not_show_as_waiting(tmp_path):
    """手动暂停的任务不算"在等"：那是"我让它别动"。"""

    store, worker, _aria, _quark, _ol = build(
        make_config(tmp_path), openlist=FakeCapacityOpenList(free=0, total=100_000)
    )
    job_id = add_job(store, "暂停的", [("S01/01.mkv", "f11", 100)])
    store.update_job(job_id, paused=1)

    await worker.tick()

    job = store.get_job(job_id)
    assert worker.queue_waiting(job) is None
    store.close()


async def test_gate_running_out_mid_round_is_not_reported_as_waiting(tmp_path):
    """这一轮已经取走一批、只是这台名额用完：下一轮接着取，不该挂"等待中"。"""

    store, worker, _aria, _quark, _ol = build(make_config(tmp_path, pause_at=1, resume_at=0))
    job_id = add_job(
        store, "一集一集来", [("S01/01.mkv", "f11", 100), ("S01/02.mkv", "f12", 100)]
    )

    await worker.tick()

    job = store.get_job(job_id)
    assert worker.queue_waiting(job) is None
    assert len(store.list_entries(statuses=(db.STATUS_QUEUED, db.STATUS_DOWNLOADING))) == 1
    store.close()


async def test_gate_note_names_only_the_job_that_owns_the_blocked_entry(tmp_path):
    """队头堵在灰机上时，走飞牛的任务不该显示"灰机已排队 N 个"。

    队列是账号级的：排在后面的任务确实在等，但堵住队头的是别人、是另一台 aria2，
    把另一台机器的水位报给这条任务就是张冠李戴（线上出现过）。
    """

    cfg = make_config(
        tmp_path,
        aria2={
            "NAS": Aria2Conf(name="NAS", rpc_url="http://aria2/jsonrpc", dest_dir="/dl"),
            "远端": Aria2Conf(name="远端", rpc_url="http://aria2/jsonrpc", dest_dir="/dl"),
        },
        pause_at=1,
        resume_at=0,
    )
    store, worker, fake_aria, _quark, _ol = build(cfg)
    head_job = add_job(store, "走远端", [("S01/01.mkv", "f11", 100)], aria2="远端")
    behind_job = add_job(store, "走 NAS", [("S02/01.mkv", "f21", 100)], aria2="NAS")
    fake_aria.waiting = 5                       # 两台出口都塞满

    await worker.tick()

    head = worker.queue_waiting(store.get_job(head_job))
    assert head["reason"] == "gate" and "远端" in head["text"] and "等待中" in head["text"]
    behind = worker.queue_waiting(store.get_job(behind_job))
    assert behind["reason"] == "gate"
    assert "远端" not in behind["text"] and "NAS" not in behind["text"]
    assert "别的任务" in behind["text"]
    store.close()
