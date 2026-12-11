"""下载池的调度循环（骨架）。

一个 tick 做两件事：
1. `poll`：问 aria2 每个在飞任务到哪了，完成就校验、删云端副本，出错就退避重试；
2. `schedule`：每条「网盘账号 + aria2」队列各往前推一批（转存 → 回查 → 提交占位）。

链接是提交时现取的，不在库里长期保存——过期了就重取，重提带 `continue=true`，
aria2 靠同目录的 `.aria2` 控制文件续传。这样池里没有一条「会过期的数据」需要维护。
"""

from __future__ import annotations

import asyncio
import html
import posixpath
import time
from dataclasses import dataclass, field
from urllib.parse import urlsplit
from typing import Any, Callable

from ..api.aliyun_api import AliyunError, AliyunNoLink
from ..api import providers
from ..api.tianyi_api import TianyiError
from ..api.yiyun_api import YiyunError
from ..api.aria2_api import Aria2Client, Aria2Error, status_progress
from ..api.openlist_api import OpenListClient, OpenListError
from ..api.quark_api import QuarkCapacity, QuarkError, is_capacity_error
from ..infra import db, text
from ..infra.config import Aria2Conf, Config, DriveConf
from ..infra.db import Store
from .aliyun_account import AliyunAccount, borrowed_start
from .accounts import AccountState, Accounts
from .queues import queues_for
from .tianyi_account import TianyiAccount
from .yiyun_account import YiyunAccount, borrowed_start as yiyun_start
from .quark_account import QuarkAccount, borrowed_start as quark_start

# 一次提交要用的东西：地址、给 aria2 的请求头、这条链接是怎么来的
VIA_ALIYUN = "aliyun"
VIA_TIANYI = "tianyi"
VIA_YIYUN = "yiyun"   # 移动云盘官方直链（本项目自己取的）
VIA_PROXY = "proxy"    # 字节由 OpenList 转发（/p/）
LINK_MODE_OPENLIST = "openlist"  # 分享任务的下载链接提供方：转存完交给 OpenList 换链
LINK_MODE_SHARE = "share"  # 分享任务的下载链接提供方：不转存，直接用分享本身取直链
VIA_DIRECT = "direct"  # 驱动直链（raw_url）
VIA_QUARK = "quark"    # 夸克官方直链（本项目自己取的）
# 账号超额（32003）之后的写退避：这段时间里不再去 save，让别的活先跑
QUOTA_BACKOFF_SECONDS = 60.0
# 连续撞 32003 之后拉长到这个间隔：容量不会因为我们多问几次就腾出来
QUOTA_LONG_BACKOFF_SECONDS = 600.0
# 403 = 同一账号接连 save 被 WAF 拦，按盘冷却，从 30 秒起翻倍，最多 30 分钟
COOL_BASE_SECONDS = 30.0
COOL_MAX_SECONDS = 1800.0
SAVE_GAP_SECONDS = 2.0

# 队列以**账号**为单位（2026-12-06 统一）：清云端、算容量、转存都是账号的事，
# aria2 只在最后提交那一步出现。能不能转存再分两条队列，互不挡路。
QUEUE_TRANSFER = "transfer"
QUEUE_DIRECT = "direct"
QUEUE_TEXT = {QUEUE_TRANSFER: "转存队列", QUEUE_DIRECT: "不转存队列"}

# 比整盘还大的文件只在"盘几乎空着"时才试：夸克只校验写之前是否已超额，
# 空盘上它会放行一个 21.49 GiB 的文件写进 10 GiB 的盘（2026-12-06 实况）。
BIG_FILE_FREE_RATIO = 0.9

VIA_TEXT = {
    VIA_PROXY: "代理",
    VIA_DIRECT: "直链",
    VIA_QUARK: "夸克直链",
    VIA_ALIYUN: "阿里云直链",
    VIA_TIANYI: "天翼直链",
    VIA_YIYUN: "移动直链",
}


class _NoLock:
    """没有账号状态时的空锁：`async with` 里什么都不做。"""

    async def __aenter__(self) -> None:
        return None

    async def __aexit__(self, *exc: Any) -> bool:
        return False


NO_LOCK = _NoLock()


@dataclass
class Target:
    url: str
    header: dict[str, str] = field(default_factory=dict)
    via: str = VIA_DIRECT
    host: str = ""
    size: int = 0

# 问 aria2 要哪些字段：进度和速度之外还要 `connections`——夸克是按连接限速的，
# "几条连接、每条摊到多少"比总速度更能说明问题（aria2 1.36 起这个字段叫 connections）。
KEYS = ["gid", "status", "totalLength", "completedLength", "downloadSpeed", "connections",
        "errorCode", "errorMessage", "files"]


# 云端说「这玩意已经不在了」的错误长什么样：只有这种才能当成"已经清干净"。
# 连不上、没权限、token 过期都不算——那会把一次失败当成成功，任务删了副本还留在盘里。
GONE_HINTS = ("not found", "no such", "not exist", "不存在", "已删除")


def _looks_gone(exc: BaseException) -> bool:
    text = str(exc).lower()
    return any(hint in text for hint in GONE_HINTS)


# 分享任务按网盘分派：几家流程一模一样（取分享票据 → 转存一份副本 → 取副本直链 →
# 下完删副本），差别只在用哪个账号客户端、取链算哪种 via、OpenList 那边的驱动叫
# 什么名字（转存落点要按驱动去认挂载点对应的网盘目录）。
SHARE_DRIVERS = {
    "quark": ("Quark", "QuarkUC"),
    # 阿里云盘在 OpenList 里有官方 API 版（`AliyundriveOpen`）和网页版两种驱动
    "aliyun": ("Aliyundrive", "AliyundriveOpen"),
    # 天翼云盘：个人云是 `189CloudPC`，还有 189Cloud/189CloudTV 两种老驱动
    "tianyi": ("189CloudPC", "189Cloud", "189CloudTV"),
    "mobile": ("139Yun", "139yun", "Yun139"),
}
SHARE_VIA = {
    "quark": VIA_QUARK,
    "aliyun": VIA_ALIYUN,
    "tianyi": VIA_TIANYI,
    "mobile": VIA_YIYUN,
}
# 各家的账号客户端挂在 Worker 的哪个属性上（三家的凭据形态完全不同）
SHARE_POOLS = {
    "quark": "quarks",
    "aliyun": "aliyuns",
    "tianyi": "tianyis",
    "mobile": "yiyuns",
}

# 挂载文件的直链（A1）：各家只差「用哪个账号池 / 缺凭据报什么错 / 起始目录从哪来」，
# 取链、拼 Target、提交 aria2 走的是同一条路——不需要为每块盘再写一份。
DIRECT_ROUTES = {
    "quark": {"via": VIA_QUARK, "pool": "quarks", "error": QuarkError,
              "missing": text.NO_QUARK_COOKIE, "start": quark_start},
    "aliyun": {"via": VIA_ALIYUN, "pool": "aliyuns", "error": AliyunError,
               "missing": text.NO_ALIYUN_TOKEN, "start": borrowed_start},
    "tianyi": {"via": VIA_TIANYI, "pool": "tianyis", "error": TianyiError,
               "missing": text.NO_TIANYI_TOKEN, "start": borrowed_start},
    "mobile": {"via": VIA_YIYUN, "pool": "yiyuns", "error": YiyunError,
               "missing": text.NO_YIYUN_TOKEN, "start": yiyun_start},
}


def _share_provider(drive: DriveConf, job: dict[str, Any] | None = None) -> str:
    """这条分享任务属于哪家网盘：任务上记的分享来源优先，其次看账号本身。"""

    code = str((job or {}).get("provider") or "").strip()
    return code or drive.provider_code


class CloudNotClean(Exception):
    """云端副本没清干净：整次删除被中止，任务原样留着。

    单独一个异常类是为了让路由能回 409 + 一句人话，而不是笼统的 500。
    """

    def __init__(self, failed: int, cleaned: int = 0):
        super().__init__(f"还有 {failed} 项云端副本没清掉，任务没有删除")
        self.failed = failed
        self.cleaned = cleaned


def _path_part(text: str) -> str:
    """把一段用户能改的文字变成能进路径的一段：斜杠换下划线，掐掉首尾空白与点。"""
    cleaned = str(text or "").replace("/", "_").replace("\\", "_").strip().strip(".")
    return cleaned or "job"


def job_slug(job: dict[str, Any]) -> str:
    """任务在 aria2 侧的落盘子目录：就是任务名（`<dest>/<任务名>/...`）。

    以前是 `<网盘>-<子路径|root>`，同盘同子路径的任务共用一个 `quark-root/` 目录，
    同名文件会互相覆盖，也看不出哪些文件属于哪个任务。任务名唯一，一层就够。
    """
    return _path_part(job.get("name"))


def base_dir(conf_dest: str, aria2_dir: str) -> str:
    """落盘基路径：套件里配了自己的下载目录就用它，没配就用远端 aria2 自己的 `dir`。

    两个都没有时返回空串——调用方按永久失败处理，**不要**再退回相对路径。
    """
    return (conf_dest or "").strip() or (aria2_dir or "").strip()


def entry_dir(conf_dest: str, job: dict[str, Any], rel_path: str) -> tuple[str, str]:
    """把条目的相对路径拆成 aria2 的 (dir, out)。

    `conf_dest` 必须是**已解析好的绝对基路径**（套件的 `dest_dir`，或远端 aria2 自己的
    `dir`，见 `base_dir`）。传空串只会得到相对名，aria2 会按进程 cwd 解析它（容器里是
    `/`），一般建不出来 → error 18「无法创建指定目录」。
    """
    base = posixpath.join(conf_dest.rstrip("/"), job_slug(job)) if conf_dest else job_slug(job)
    parent = posixpath.dirname(rel_path)
    directory = posixpath.join(base, parent) if parent else base
    return directory, posixpath.basename(rel_path)

def _entry_name(entry: dict[str, Any]) -> str:
    """条目在盘上的文件名（转存回查按它认领）。"""

    return str(entry.get("name") or posixpath.basename(str(entry.get("rel_path") or "")))


def _row_name(row: dict[str, Any]) -> str:
    """列目录返回的一行叫什么。四家网盘的字段名不一样，这里统一一下。"""

    for key in ("file_name", "fileName", "name", "fname"):
        value = row.get(key)
        if value:
            return html.unescape(str(value))
    return ""


def _row_fid(row: dict[str, Any]) -> str:
    """列目录返回的一行的文件号。"""

    for key in ("fid", "file_id", "fileId", "id"):
        value = row.get(key)
        if value:
            return str(value)
    return ""


def _row_size(row: dict[str, Any]) -> int:
    """列目录返回的一行有多大。读不出来就给 0（调用方据此判断"别拿它覆盖原值"）。

    这行的用处只有一个：**分享列表给的大小可能是错的**。139 的 `coSize` 实测会把
    2.98 GB 的片子报成 1.4 MiB，差两千倍；我们自己盘上目录里的 size 才是真的。
    """

    for key in ("size", "file_size", "fileSize", "coSize", "contentSize", "content_size"):
        value = row.get(key)
        if value in (None, ""):
            continue
        try:
            return int(value)
        except (TypeError, ValueError):
            continue
    return 0


def _gb(size: int | float) -> str:
    """字节数给人看的写法（容量判断的提示文案用）。"""

    value = float(size or 0)
    if value >= 1024 ** 3:
        return f"{value / 1024 ** 3:.2f} GB"
    if value >= 1024 ** 2:
        return f"{value / 1024 ** 2:.0f} MB"
    return f"{value / 1024:.0f} KB"


class Worker:
    def __init__(
        self,
        cfg: Config,
        store: Store,
        openlist: OpenListClient,
        aria2s: dict[str, Aria2Client],
        *,
        quarks: dict[str, QuarkAccount] | None = None,
        aliyuns: dict[str, AliyunAccount] | None = None,
        tianyis: dict[str, TianyiAccount] | None = None,
        yiyuns: dict[str, YiyunAccount] | None = None,
        clock: Callable[[], float] = time.time,
    ):
        self.cfg = cfg
        self.store = store
        self.openlist = openlist
        self.aria2s = aria2s
        self.quarks = quarks if quarks is not None else {}
        self.aliyuns = aliyuns if aliyuns is not None else {}
        self.tianyis = tianyis if tianyis is not None else {}
        self.yiyuns = yiyuns if yiyuns is not None else {}
        self._starts: dict[str, str] = {}
        self._share_cache: dict[str, list[dict[str, Any]]] = {}
        # 挂载路径 → 「转存根建在哪个 fid」。一次 tick 里几百个文件只问一次 OpenList。
        self._share_bases: dict[str, str] = {}
        self._share_base_notes: dict[str, str] = {}
        self._ol_refreshed: set[str] = set()
        # OpenList 的 /d/ 入口能不能用：第一次试出来就记住，不必每个文件都探一遍
        self._d_link_ok: bool | None = None
        self._clock = clock
        self._stop = asyncio.Event()
        # 本轮刚失败的条目本轮不再重投，否则 backoff=0 时状态会被立刻改回 queued，
        # 用户看到的"重试中"一闪而过，日志也没法对上。
        self._failed_this_tick: set[str] = set()
        # 正在被删的任务：tick 可能正拿着旧快照提交文件，_submit 见它就得把手缩回来
        self._deleting: set[str] = set()
        # 哪些 aria2 已经排队到水位：到阈值暂停提交，回落到恢复阈值以下再放开（滞回）
        self._queue_full: dict[str, bool] = {}
        # 一轮 tick 里排队数问到就记下来：百来个文件逐个去问一遍只是白扔掉几百次 JSON-RPC
        self._queue_checked: dict[str, bool] = {}
        # 套件没配下载目录时，远端 aria2 的 dir 也只在每轮 tick 里问一次
        self._dir_checked: dict[str, str] = {}
        self._queue_submitted: dict[str, int] = {}
        # 账号级：一账号一把锁、一块盘一份容量读数（见 pool/accounts.py）
        self.accounts = Accounts(
            cfg.drives, openlist, clock=clock, client_of=self._official_client
        )
        # 这一轮问到的 aria2 排队数：同一轮里多队列共用，提交之后本地加回去
        self._queue_waiting: dict[str, int] = {}
        # 每条队列这一轮卡在哪（容量不够 / 名额满 / 账号退避）：只给界面看，不落库
        self._queue_notes: dict[tuple[str, str], dict[str, Any]] = {}

    def client(self, name: str) -> Aria2Client | None:
        """按名字取 aria2。名字空着（历史数据、多套未指定）就回落到默认那套。"""
        return self.aria2s.get(name) or self.aria2s.get(self.cfg.default_aria2)

    def reconfigure(
        self,
        cfg: Config,
        openlist: OpenListClient,
        aria2s: dict[str, Aria2Client],
        quarks: dict[str, QuarkAccount] | None = None,
        aliyuns: dict[str, AliyunAccount] | None = None,
        tianyis: dict[str, TianyiAccount] | None = None,
        yiyuns: dict[str, YiyunAccount] | None = None,
    ) -> None:
        """网页保存设置后热替换：不重启进程，也不动正在跑的条目。"""
        self.cfg, self.openlist, self.aria2s = cfg, openlist, aria2s
        self.quarks = quarks if quarks is not None else {}
        self.aliyuns = aliyuns if aliyuns is not None else {}
        self.tianyis = tianyis if tianyis is not None else {}
        self.yiyuns = yiyuns if yiyuns is not None else {}
        self._starts = {}
        # 换 OpenList 客户端之后容量读数作废，账号表按新配置重建（锁和读数尽量沿用）
        self.accounts.build(cfg.drives)
        # 转存落点是按挂载路径缓存 fid 的：改了 OpenList 存储（换目录、重建存储）之后
        # 必须重新问一次，否则还照旧 fid 往上一个目录里塞。
        self._share_bases = {}
        self._share_base_notes = {}
        self._d_link_ok = None
        self._ol_refreshed = set()

    def suite_for(self, entry: dict[str, Any], job: dict[str, Any] | None) -> Aria2Conf | None:
        """这套文件交给哪套 aria2：条目记的 → 任务选的 → 默认套件。

        条目上的 aria2 是上次提交时写下的：续传必须回到同一台机器、同一个目录，
        所以它优先于任务当前的设置。
        """

        candidates = [
            str(entry.get("aria2") or ""),
            str((job or {}).get("aria2") or ""),
            self.cfg.default_aria2,
        ]
        for name in candidates:
            if name and name in self.cfg.aria2:
                return self.cfg.aria2[name]
        return None

    # ---- 主循环 -------------------------------------------------------
    async def run(self) -> None:
        while not self._stop.is_set():
            try:
                await self.tick()
            except Exception as exc:  # 单次 tick 崩了不该带走整个服务
                self.store.event("error", f"tick 异常：{exc}")
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=self.cfg.poll_interval)
            except asyncio.TimeoutError:
                continue

    def stop(self) -> None:
        self._stop.set()

    def recover(self) -> int:
        """服务起来时收拾上次没走完的状态，然后**按记录的状态接着跑**，返回修了几条。

        只有 `linking` 是"死的"：取直链走到一半进程没了，这一行既没有 gid、又不会被
        `schedule()` 选中（它只挑 pending / retry），不放回去就永远卡在那里。
        `queued` / `downloading` 一律不动：aria2 那边还认这个 gid 就接着报进度；不认了
        `poll()` 会标成失败（界面上写着原因，点「重试」就重来）。暂停的保持暂停——那是用户按的。
        """

        per_job: dict[str, int] = {}
        stuck = self.store.list_entries(statuses=(db.STATUS_LINKING,))
        for entry in stuck:
            self.store.update_entry(entry["id"], status=db.STATUS_PENDING, error="")
            per_job[entry["job_id"]] = per_job.get(entry["job_id"], 0) + 1
        for job_id, count in per_job.items():
            self.store.event("info", f"服务重启：{count} 个取链中的文件回到待下载", job_id=job_id)
        return len(stuck)

    async def refresh_statuses(self) -> int:
        """启动后按 aria2 的真实状态把库里的状态纠正一遍，返回改了几条。

        库里的状态是上次进程退出那一刻的快照，早可能过时：文件也许在 aria2 里已经下完、
        也许被人为暂停了、也许整条被删了。这里逐条问一遍 aria2（只问库里有 gid 的），
        拿到什么就写什么——包括 aria2 说"在跑"而库里写着"暂停"的情况。

        aria2 连不上（没起来、超时）就原样留着：启动时把一批条目改成失败只会让用户困惑，
        交给下一轮 `tick()` 的 `poll()` 去判断。
        """

        touched = 0
        statuses = (db.STATUS_QUEUED, db.STATUS_DOWNLOADING, db.STATUS_PAUSED)
        for entry in self.store.list_entries(statuses=statuses):
            gid = str(entry["gid"] or "")
            client = self.client(entry["aria2"])
            if not gid or client is None:
                continue
            try:
                task = await client.tell_status(gid, KEYS)
            except Aria2Error:
                continue
            if task is None:
                # aria2 重启后把任务忘了：库里写着"下载中"是假的
                self.store.update_entry(
                    entry["id"], status=db.STATUS_REMOVED, gid="", speed=0, conn=0,
                    error="aria2 里已没有这个任务（被外部删除或 aria2 重启）",
                )
                self.store.event(
                    "warn", f"重启后 aria2 里没有这个任务：{entry['rel_path']}",
                    job_id=entry["job_id"], entry_id=entry["id"],
                )
                touched += 1
                continue
            before = (entry["status"], int(entry["done"] or 0), int(entry["speed"] or 0))
            await self._sync_from_task(entry, client, task)
            fresh = self.store.get_entry(entry["id"])
            if fresh is None:
                continue
            after = (fresh["status"], int(fresh["done"] or 0), int(fresh["speed"] or 0))
            if after != before:
                touched += 1
        if touched:
            self.store.event("info", f"重启后按 aria2 的实际状态纠正了 {touched} 个文件")
        return touched

    async def tick(self) -> None:
        self._failed_this_tick.clear()
        self._queue_checked.clear()
        self._queue_submitted.clear()
        self._queue_waiting.clear()
        # 卡住的说明是"这一轮"的事实：先清空，再由这一轮真正跑到的队列重新写
        self._queue_notes.clear()
        self._dir_checked.clear()
        self._share_cache.clear()
        self._ol_refreshed.clear()
        await self.poll()
        await self.schedule()

    # ---- 第一段：问进度 ----------------------------------------------
    async def poll(self) -> None:
        """每轮 tick 的第一件事：把「已经交给 aria2、还没下完」的条目挨个问一遍。

        `queued` / `downloading` / `paused` 三种都要问，一个都不能漏：文件从提交给 aria2
        到它下完，状态**只以 aria2 为准**。以前只问前两种，于是"在 aria2 面板里手工暂停
        或恢复"这个动作池永远看不见——手工恢复了的会一直躺在 paused 显示已暂停，手工
        暂停了的还一直显示下载中。paused 的条目只在 `refresh_statuses()`（启动那一次）
        里核对，等于漏掉了运行期间的每一次变化。
        """

        for entry in self.store.list_entries(
            statuses=(db.STATUS_QUEUED, db.STATUS_DOWNLOADING, db.STATUS_PAUSED)
        ):
            paused = entry["status"] == db.STATUS_PAUSED
            client = self.client(entry["aria2"])
            if client is None or not entry["gid"]:
                if paused:
                    # 停着的文件本来就没在跑；套件被删/改名也先别判失败，等用户点「继续」时再说
                    continue
                await self._fail(entry, "aria2 配置或 gid 丢失，无法跟踪")
                continue
            try:
                task = await client.tell_status(entry["gid"], KEYS)
            except Aria2Error as exc:
                if paused or exc.transient:
                    continue
                await self._fail(entry, f"查询 aria2 失败：{exc}")
                continue
            if task is None:
                if paused:
                    # aria2 已经不认这个 gid（被别处删除 / aria2 重启）：写成「aria2 里没了」，
                    # 不当失败、也不自动重投，用户点「重试」才重来。
                    self._mark_gone(entry)
                    continue
                await self._fail(entry, "aria2 里已没有这个任务（被外部删除或 aria2 重启）")
                continue

            await self._sync_from_task(entry, client, task)

    def _mark_gone(self, entry: dict[str, Any]) -> None:
        """aria2 不认识这个 gid 了：写成 `removed`，留着让人自己决定要不要重试。"""

        self.store.update_entry(
            entry["id"], status=db.STATUS_REMOVED, gid="", speed=0, conn=0,
            error="aria2 里已没有这个任务（被外部删除或 aria2 重启）",
        )
        self.store.event(
            "warn", f"aria2 里已没有这个任务：{entry['rel_path']}",
            job_id=entry["job_id"], entry_id=entry["id"],
        )
        self._refresh_job(entry["job_id"])

    async def _sync_from_task(
        self, entry: dict[str, Any], client: Aria2Client, task: dict[str, Any]
    ) -> None:
        """把一个 aria2 任务当前的状态落到条目上。

        `poll()` 每轮调用，`refresh_statuses()` 启动时调用——两边必须是同一套规则，
        否则「重启时看到的状态」和「跑起来之后的状态」会互相打架。
        """

        done, total = status_progress(task)
        status = str(task.get("status") or "")
        speed = int(task.get("downloadSpeed") or 0) if status == "active" else 0
        # 连接数只在真跑的时候有意义；停着/下完了一律写 0，页面上不会留一串过期的连接
        conn = int(task.get("connections") or 0) if status == "active" else 0
        fields: dict[str, Any] = dict(done=done, total=total, speed=speed, conn=conn)
        # aria2 报的 totalLength 才是这条下载的真大小：分享列表会错（139 把 2.98 GB 报成
        # 1.4 MiB），连它自己盘上副本的元数据也照样错，所以只有这里能拿到真数。差一次改一次。
        if total > 0 and total != int(entry.get("size") or 0):
            old = int(entry.get("size") or 0)
            fields["size"] = total
            entry["size"] = total
            self.store.event(
                "info",
                f"按 aria2 的实际大小改正：{entry['rel_path']} {_gb(old)} → {_gb(total)}",
                job_id=entry["job_id"],
                entry_id=entry["id"],
            )
        self.store.update_entry(entry["id"], **fields)

        if status == "complete":
            if total and done != total:
                await self._park(client, entry["gid"])
                await self._fail(entry, f"下载完成但字节不一致：{done}/{total}")
            else:
                await self._verified(entry)
        elif status == "removed":
            # aria2 那边被移除（别的面板、或 aria2 本身重启）：不要当失败，也不要自动重投，
            # 否则用户在别处删掉的任务会被池一次次复活。
            self.store.update_entry(
                entry["id"], status=db.STATUS_REMOVED, gid="", error="aria2 里被移除了",
                speed=0, conn=0,
            )
            self.store.event(
                "warn", f"aria2 里已移除：{entry['rel_path']}",
                job_id=entry["job_id"], entry_id=entry["id"],
            )
            self._refresh_job(entry["job_id"])
        elif status == "error":
            code = int(task.get("errorCode") or 0)
            message = str(task.get("errorMessage") or status)
            await self._park(client, entry["gid"])
            await self._fail(entry, f"aria2 报错 {code}：{message}", permanent=code in (16, 18))
        elif status == "paused":
            # 用户可能是在页面上点了「暂停」，也可能是在 aria2 那边手动停的：
            # 一律把条目写成 paused，页面上的「继续」按钮才有东西可点。
            if entry["status"] != db.STATUS_PAUSED:
                self.store.update_entry(entry["id"], status=db.STATUS_PAUSED, speed=0, conn=0)
        else:
            # waiting = aria2 收下了但还没轮到它跑，页面显示「排队中」比「下载中」诚实
            want = db.STATUS_QUEUED if status == "waiting" else db.STATUS_DOWNLOADING
            if entry["status"] != want:
                self.store.update_entry(entry["id"], status=want)
            # 任务在 aria2 里活得好好的，上一次的报错就该收掉：不清的话那行会一直挂着
            # 红字，看着像"下载中同时出错了"（重新提交、换了 gid 之后最容易遇到）
            if entry["error"]:
                self.store.update_entry(entry["id"], error="")

    async def _verified(self, entry: dict[str, Any]) -> None:
        self.store.update_entry(entry["id"], status=db.STATUS_VERIFIED, error="", speed=0, conn=0)
        job = self.store.get_job(entry["job_id"])
        drive = self.cfg.drives.get(job["drive"]) if job else None
        note = ""
        # 分享任务必删转存副本、挂载盘任务勾了删源才删；删不掉不能让下载白干，
        # 所以失败只记 cloud_state=failed + 一条 warn，任务照常完成。
        share = bool(job and job.get("share_id"))
        direct = bool(share and str(job.get("link_mode") or "") == LINK_MODE_SHARE)
        if job and drive and (share or job.get("delete_after") == "cloud"):
            account = self.accounts.state(str(job.get("drive") or ""))
            async with (account.lock if account else NO_LOCK):
                cleaned = await self._cleanup_cloud(entry, job, drive)
            if cleaned:
                if share:
                    self.store.update_entry(entry["id"], status=db.STATUS_CLEANED)
                    self.store.event(
                        "info",
                        f"完成：{entry['rel_path']}，"
                        + ("不用删副本（这个任务没转存）" if direct else "转存副本已删"),
                        job_id=entry["job_id"],
                        entry_id=entry["id"],
                    )
                    self._refresh_job(entry["job_id"])
                    if self.store.get_job(entry["job_id"])["status"] == "completed":
                        await self.cleanup_cloud(entry["job_id"])
                    return
                root = self.cloud_root(job, drive)
                mount = "/" + (drive.mount or "/").strip("/")
                directory = posixpath.dirname(
                    posixpath.join(mount, entry["rel_path"])
                )
                busy = self._busy_dirs(entry["job_id"], root, mount)
                dirs = await self._prune_up(directory, root, mount, job_id=entry["job_id"], busy=busy)
                note = "，云端已删" + (f"（顺手清了 {dirs} 个空目录）" if dirs else "")
            else:
                note = "，云端没删掉"
        self.store.update_entry(entry["id"], status=db.STATUS_CLEANED)
        self.store.event(
            "info", f"完成：{entry['rel_path']}{note}", job_id=entry["job_id"], entry_id=entry["id"]
        )
        self._refresh_job(entry["job_id"])
        job = self.store.get_job(entry["job_id"])
        if job and job["status"] == "completed" and job.get("delete_after") == "cloud":
            await self.cleanup_cloud(entry["job_id"])

    def cloud_root(self, job: dict[str, Any], drive: DriveConf) -> str:
        """这个任务在云端的地盘边界：删空目录最多删到它（含它自己的那一级）。

        挂载盘任务是「挂载点 + 任务起点目录」，分享任务将来是转存根
        `/pan_download_share/<share_id>`。上界只到挂载点本身——网盘根目录永远不动。
        """

        mount = "/" + (drive.mount or "/").strip("/")
        sub = (job.get("subpath") or "").strip("/")
        root = posixpath.join(mount, sub) if sub else mount
        return "/" + root.strip("/")

    # 还在等下载/正在下/暂停/重试中的条目：它们的文件此刻可能压根不在云端
    # （分享是"要用才转存"，第 2 集还没转存时 Season 01 看起来就是空的），
    # 所以光问 OpenList"这个目录空不空"不够，还得看本任务里有没有条目还要落在这个目录。
    BUSY_STATUSES = (
        db.STATUS_PENDING,
        db.STATUS_LINKING,
        db.STATUS_QUEUED,
        db.STATUS_DOWNLOADING,
        db.STATUS_RETRY,
        db.STATUS_PAUSED,
        db.STATUS_FAILED,
    )

    def _busy_dirs(self, job_id: str, root: str, mount: str) -> set[str]:
        """这个任务里"还有人要进来"的目录，连同它们的上级，一律不许删。

        只认本任务自己的条目：别的任务在同一个目录里干活由它们自己保护，
        我们这边看到目录非空就不会删。
        """

        busy: set[str] = set()
        for entry in self.store.list_entries(job_id=job_id):
            if entry["status"] not in self.BUSY_STATUSES:
                continue
            cur = posixpath.dirname(
                "/" + posixpath.join(mount.strip("/"), entry["rel_path"]).strip("/")
            )
            while True:
                busy.add(cur)
                if cur == root or cur in ("/", mount):
                    break
                nxt = posixpath.dirname(cur)
                if nxt == cur:
                    break
                cur = nxt
        return busy

    async def _prune_up(
        self, directory: str, root: str, mount: str, *, job_id: str = "", busy: set[str] | None = None
    ) -> int:
        """把 directory 这一条链上的空目录删掉（自底向上），到 root 为止。

        每删一级都要现列一次目录确认真的空了：条目表只能证明"本任务的文件都删了"，
        证明不了这个目录里没有别人放的东东。
        """

        chain: list[str] = []
        cur = "/" + directory.strip("/")
        while True:
            if cur in ("", "/") or cur == mount:
                break
            if root != "/" and not (cur == root or cur.startswith(root + "/")):
                break
            chain.append(cur)
            if cur == root:
                break
            cur = posixpath.dirname(cur)
        deleted = 0
        for target in chain:  # 已经是自底向上的顺序
            if busy and target in busy:
                break  # 这个目录还有没下完的文件要进来，留着
            try:
                kids = await self.openlist.list_dir(target)
            except OpenListError:
                break  # 看不见就停手，别猜
            if kids:
                break
            try:
                await self.openlist.remove(target)
            except OpenListError as exc:
                self.store.event("warn", f"空目录没删掉：{target}（{exc}）", job_id=job_id)
                break
            deleted += 1
            self.store.event("info", f"空了，删掉目录：{target}", job_id=job_id)
        return deleted

    async def _prune_tree(
        self,
        root: str,
        mount: str,
        *,
        depth: int = 0,
        budget: list[int] | None = None,
        job_id: str = "",
        busy: set[str] | None = None,
    ) -> int:
        """兜底清扫：把 root 这棵树里所有空目录自底向上删掉（含 root 自己）。

        只在任务跑完（或人点「补删云端」）时用；限制深度和目录数，免得异常数据把循环拖住。
        """

        budget = budget if budget is not None else [500]
        if depth > 32 or budget[0] <= 0:
            return 0
        try:
            info = await self.openlist.stat(root)
        except OpenListError:
            return 0  # 已经不存在（上一轮删过）或看不见，别对空气下单
        if not info.get("is_dir"):
            return 0
        try:
            kids = await self.openlist.list_dir(root)
        except OpenListError:
            return 0
        deleted = 0
        for kid in kids:
            if not kid.get("is_dir"):
                continue
            budget[0] -= 1
            child = posixpath.join(root, str(kid.get("name") or ""))
            deleted += await self._prune_tree(
                child, mount, depth=depth + 1, budget=budget, job_id=job_id, busy=busy
            )
        try:
            kids = await self.openlist.list_dir(root)
        except OpenListError:
            return deleted
        if kids:
            return deleted
        if root == mount:
            return deleted  # 挂载点本身是用户的网盘根，永远不动
        if busy and root in busy:
            return deleted  # 目录虽空，但本任务还有文件要落进来
        try:
            await self.openlist.remove(root)
        except OpenListError as exc:
            self.store.event("warn", f"空目录没删掉：{root}（{exc}）", job_id=job_id)
            return deleted
        self.store.event("info", f"空了，删掉目录：{root}", job_id=job_id)
        return deleted + 1

    def _cloud_freed(self, entry: dict[str, Any], job: dict[str, Any], drive: Any) -> None:
        """云端副本删掉了：容量读数标脏（下次要用的时候立刻重读）。

        删副本本来就是最该让队列动起来的时刻：标脏之后，同一轮里排队的下一条就能
        读到新的剩余空间，不用等到 5 分钟的兜底。
        """

        account = self.accounts.state(str(job.get("drive") or ""))
        view = account.view(drive) if account else None
        if view is not None:
            view.release(int(entry["size"] or 0))

    async def _cleanup_cloud(self, entry: dict[str, Any], job: dict[str, Any], drive) -> bool:
        """把这一条在网盘上的原件删掉。返回 True 表示确实删掉了。

        只删下载校验通过的那一个文件；地址用「挂载点 + 相对路径」重算，不猜、不顺带删目录。
        """

        if job.get("share_id") and str(job.get("link_mode") or "") == LINK_MODE_SHARE:
            self.store.update_entry(
                entry["id"], cloud_state=db.CLOUD_DELETED, cloud_path="", cloud_fid=""
            )
            return True

        if job.get("share_id"):
            client = self._share_client(drive, job)
            fid = str(entry.get("cloud_fid") or "")
            path = self._cloud_path(drive, job, entry["rel_path"])
            self.store.update_entry(
                entry["id"], cloud_state=db.CLOUD_DELETING, cloud_path=path
            )
            if client is None or not fid:
                if await self._remove_by_path(path):
                    self.store.update_entry(
                        entry["id"], cloud_state=db.CLOUD_DELETED, cloud_fid=""
                    )
                    self.store.event(
                        "info", f"转存副本已删：{entry['rel_path']}（按路径）",
                        job_id=entry["job_id"], entry_id=entry["id"],
                    )
                    self._cloud_freed(entry, job, drive)
                    return True
                self.store.update_entry(entry["id"], cloud_state=db.CLOUD_FAILED)
                self.store.event(
                    "warn",
                    f"转存副本没删掉：{entry['rel_path']}（缺账号凭据或文件号）",
                    job_id=entry["job_id"],
                    entry_id=entry["id"],
                )
                return False
            try:
                how = await self._drop_cloud(client, drive, job, fid, path)
            except (QuarkError, AliyunError, TianyiError, YiyunError) as exc:
                self.store.update_entry(
                    entry["id"], cloud_state=db.CLOUD_FAILED, cloud_path=entry["rel_path"]
                )
                self.store.event(
                    "warn",
                    f"转存副本没删掉：{entry['rel_path']}（{exc}）",
                    job_id=entry["job_id"],
                    entry_id=entry["id"],
                )
                return False
            self.store.update_entry(
                entry["id"], cloud_state=db.CLOUD_DELETED, cloud_fid="",
                cloud_path=entry["rel_path"],
            )
            self.store.event(
                "info",
                f"转存副本已删：{entry['rel_path']}{'（走 OpenList）' if how == 'openlist' else ''}",
                job_id=entry["job_id"],
                entry_id=entry["id"],
            )
            self._cloud_freed(entry, job, drive)
            return True

        path = posixpath.join(drive.mount.rstrip("/") or "/", entry["rel_path"])
        self.store.update_entry(entry["id"], cloud_state=db.CLOUD_DELETING, cloud_path=path)
        try:
            await self.openlist.remove(path)
        except OpenListError as exc:
            # 报错了不一定是没删掉：可能上一轮删成功、也可能是用户自己动手删了。
            # 再 `stat` 一眼，看不见就当清干净了——不然后面重试永远是"还有 N 项没清掉"。
            # 但连不上 / 没权限不能算"看不见"：那会把失败当成功，任务删了文件还在。
            try:
                await self.openlist.stat(path)
            except OpenListError as again:
                if _looks_gone(again) or _looks_gone(exc):
                    self.store.update_entry(
                        entry["id"], cloud_state=db.CLOUD_DELETED, cloud_path=path, cloud_fid=""
                    )
                    self.store.event(
                        "info", f"云端已经没有这个文件了：{path}",
                        job_id=entry["job_id"], entry_id=entry["id"],
                    )
                    self._cloud_freed(entry, job, drive)
                    return True
            self.store.update_entry(
                entry["id"], cloud_state=db.CLOUD_FAILED, cloud_path=path
            )
            self.store.event(
                "warn",
                f"云端没删掉：{entry['rel_path']}（{exc}）",
                job_id=entry["job_id"],
                entry_id=entry["id"],
            )
            return False
        self.store.update_entry(entry["id"], cloud_state=db.CLOUD_DELETED, cloud_path=path)
        self.store.event(
            "info", f"云端已删：{path}", job_id=entry["job_id"], entry_id=entry["id"]
        )
        self._cloud_freed(entry, job, drive)
        return True

    async def _remove_by_path(self, path: str) -> bool:
        """按 OpenList 路径删一次，返回云端是否确实没有它了。"""

        try:
            await self.openlist.remove(path)
            return True
        except OpenListError as exc:
            try:
                await self.openlist.stat(path)
            except OpenListError as again:
                return _looks_gone(again) or _looks_gone(exc)
            return False

    def _needs_cleanup(self, entry: dict[str, Any], job: dict[str, Any]) -> bool:
        """重启后还要不要再删一次：只看标记，不看下载状态。"""

        state = str(entry.get("cloud_state") or "")
        if state == db.CLOUD_DELETED:
            return False
        if state in (db.CLOUD_DELETING, db.CLOUD_FAILED):
            return True
        if entry["status"] not in (db.STATUS_VERIFIED, db.STATUS_CLEANED):
            return False
        return bool(job.get("share_id")) or job.get("delete_after") == "cloud"

    async def _adopt_transferred(self, job: dict[str, Any], drive: DriveConf) -> int:
        """转存那一步对账：账号里那份副本还在，就把文件号补回来，别再转一份。

        不拿 OpenList 问：它对新转存的文件会有一阵子看不见（缓存），拿它当准会误判成
        「没转存」，于是又转一份。直接列账号里转存根下面有什么，最接近真相。
        """

        if str(job.get("link_mode") or "") == LINK_MODE_SHARE:
            return 0
        root = str(job.get("transfer_fid") or "")
        client = self._share_client(drive, job) if job.get("share_id") else None
        if client is None or not root:
            return 0
        pending = [
            entry
            for entry in self.store.list_entries(job_id=job["id"])
            if str(entry.get("transfer_state") or "") != db.TRANSFER_DONE
            and entry["status"] != db.STATUS_REMOVED
        ]
        if not pending:
            return 0
        try:
            files = await client.walk_files(start=root, depth=8, max_files=5000)
        except (QuarkError, AliyunError, TianyiError, YiyunError):
            return 0
        found = {str(item["rel_path"]): str(item["fid"]) for item in files}
        adopted = 0
        for entry in pending:
            fid = found.get(entry["rel_path"])
            if not fid:
                if entry.get("transfer_state"):
                    self.store.update_entry(entry["id"], transfer_state="")
                continue
            self.store.update_entry(
                entry["id"],
                transfer_state=db.TRANSFER_DONE,
                cloud_fid=fid,
                cloud_path=self._cloud_path(drive, job, entry["rel_path"]),
            )
            self.store.event(
                "info",
                f"重启对账：云端已有副本，接着用它：{entry['rel_path']}",
                job_id=job["id"],
                entry_id=entry["id"],
            )
            adopted += 1
        return adopted

    async def reconcile(self) -> dict[str, int]:
        """重启时按「已转存 / 已删除」两个标记，把每一条跟云端对一次账。"""

        adopted = dropped = 0
        jobs = {job["id"]: job for job in self.store.list_jobs()}
        for job in jobs.values():
            drive = self.cfg.drives.get(job.get("drive") or "")
            if drive is None:
                continue
            adopted += await self._adopt_transferred(job, drive)
        for entry in self.store.list_entries():
            job = jobs.get(entry["job_id"])
            if job is None:
                continue
            drive = self.cfg.drives.get(job.get("drive") or "")
            if drive is None or not self._needs_cleanup(entry, job):
                continue
            if await self._cleanup_cloud(entry, job, drive):
                dropped += 1
        if adopted or dropped:
            self.store.event(
                "info", f"启动对账：接上已有副本 {adopted} 条，补删 {dropped} 条"
            )
        return {"adopted": adopted, "dropped": dropped}

    async def cleanup_cloud(self, job_id: str) -> dict[str, Any]:
        """手动补删：把这个任务里「该删但还没删掉」的条目再删一遍。"""

        job = self.store.get_job(job_id)
        if job is None:
            raise LookupError("这个任务已经不在了")
        drive = self.cfg.drives.get(job["drive"])
        if drive is None:
            raise LookupError(f"网盘 {job['drive']} 已不在配置里")
        done = failed = 0
        for entry in self.store.list_entries(job_id):
            if entry["cloud_state"] == db.CLOUD_DELETED:
                continue
            if entry["status"] not in (db.STATUS_VERIFIED, db.STATUS_CLEANED):
                continue
            if await self._cleanup_cloud(entry, job, drive):
                done += 1
            else:
                failed += 1
        if job.get("share_id"):
            dirs = 0
            root_fid = str(job.get("transfer_fid") or "")
            client = self._share_client(drive, job)
            if root_fid and client is not None:
                try:
                    how = await self._drop_cloud(
                        client, drive, job, root_fid, self._cloud_dir(drive, job)
                    )
                    self.store.update_job(job_id, transfer_fid="")
                    dirs = 1
                    self.store.event(
                        "info",
                        "云端收尾：转存目录已清空"
                        + ("（走 OpenList）" if how == "openlist" else ""),
                        job_id=job_id,
                    )
                except (QuarkError, AliyunError, TianyiError, YiyunError) as exc:
                    self.store.event(
                        "warn", f"转存目录没删掉：{exc}", job_id=job_id
                    )
            return {"ok": True, "deleted": done, "failed": failed, "dirs": dirs}

        # 文件删完，目录也该空了：自底向上扫一遍，任务根目录本身也在清扫范围里
        root = self.cloud_root(job, drive)
        mount = "/" + (drive.mount or "/").strip("/")
        busy = self._busy_dirs(job_id, root, mount)
        dirs = await self._prune_tree(root, mount, job_id=job_id, busy=busy)
        if dirs:
            self.store.event("info", f"云端收尾：清掉 {dirs} 个空目录", job_id=job_id)
        return {"ok": True, "deleted": done, "failed": failed, "dirs": dirs}

    # 删除任务时要认的「aria2 里还有活」：暂停中的也算。任务级暂停会把在途条目写成
    # paused，只认 INFLIGHT_STATUSES 就会漏掉它们——任务删了、aria2 里还挂着一批暂停任务。
    STOP_STATUSES = (
        db.STATUS_LINKING,
        db.STATUS_QUEUED,
        db.STATUS_DOWNLOADING,
        db.STATUS_PAUSED,
    )

    def _mark_cloud_failed(self, entries: list[dict[str, Any]], job_id: str, reason: str) -> None:
        """把「云端还没清掉」记到条目上。

        任务没被删掉的时候，页面靠这些 `cloud_state=failed` 的条目标红提示用户
        「先补删云端，清干净才能删任务」——不落到库里就只剩一句转瞬即逝的 toast。
        """

        marked = 0
        for entry in entries:
            if entry.get("cloud_state") == db.CLOUD_DELETED:
                continue
            self.store.update_entry(entry["id"], cloud_state=db.CLOUD_FAILED)
            marked += 1
        if marked:
            self.store.event("warn", f"{reason}（{marked} 项还在云端）", job_id=job_id)

    async def _purge_cloud(self, job: dict[str, Any]) -> tuple[int, int]:
        """清掉这次任务留在云端的东西，返回 (清掉几项, 没清掉的项数)。

        分享任务：删整个转存目录——里面就是这个任务转存进来的全部副本，包括还没下完的；
        没有转存目录号（老数据、上次已清过）就退回去逐个删 cloud_fid，能救几个是几个。
        挂载盘任务：只有建任务时勾了「下完删网盘原件」才动，而且只删真下完的那些。
        盘上已经下好的文件永远不动——那是用户的数据。
        """

        job_id = str(job["id"])
        drive = self.cfg.drives.get(job["drive"])
        share = bool(job.get("share_id"))
        if drive is None:
            return 0, 0
        if not share and job.get("delete_after") != "cloud":
            return 0, 0
        entries = self.store.list_entries(job_id=job_id)
        done = failed = 0

        if share:
            client = self._share_client(drive, job)
            root_fid = str(job.get("transfer_fid") or "")
            fids = [str(e["cloud_fid"]) for e in entries if e.get("cloud_fid")]
            pairs = [
                (str(e["cloud_fid"]), str(e["rel_path"])) for e in entries if e.get("cloud_fid")
            ]
            if client is None:            # 缺凭据：清不了就如实报数量
                self._mark_cloud_failed(entries, job_id, "账号凭据没连上，转存副本没清掉")
                return 0, max(1 if root_fid else 0, len(fids))
            if root_fid:
                # 上次删除可能"其实删掉了只是接口报错"，或者用户已经自己删了：
                # 先看一眼还在不在，别把一次成功当成失败（否则任务永远删不掉）。
                try:
                    await client.api.list_dir(root_fid)
                except (QuarkError, AliyunError, TianyiError, YiyunError) as exc:
                    if _looks_gone(exc):        # 目录确实不在了：算清干净
                        self.store.update_job(job_id, transfer_fid="")
                        return 1, 0
                    # 连不上 / 没权限：别当成删掉了，照旧去删，删不掉就如实报失败
                try:
                    await self._drop_cloud(
                        client, drive, job, root_fid, self._cloud_dir(drive, job)
                    )
                    self.store.update_job(job_id, transfer_fid="")
                    return 1, 0
                except (QuarkError, AliyunError, TianyiError, YiyunError):
                    failed += 1           # 目录删不掉就逐个删，能救几个是几个
            if not fids:
                self._mark_cloud_failed(entries, job_id, "转存目录没删掉")
                return 0, failed
            cleared = 0
            for fid, rel_path in pairs:
                try:
                    await self._drop_cloud(
                        client, drive, job, fid, self._cloud_path(drive, job, rel_path)
                    )
                    cleared += 1
                except (QuarkError, AliyunError, TianyiError, YiyunError):
                    self._mark_cloud_failed(entries, job_id, "转存副本没删掉")
            return cleared, failed + (len(fids) - cleared)

        for entry in entries:
            if entry["status"] not in (db.STATUS_VERIFIED, db.STATUS_CLEANED):
                continue
            if entry["cloud_state"] == db.CLOUD_DELETED:
                continue
            if await self._cleanup_cloud(entry, job, drive):
                done += 1
            else:
                failed += 1
        root = self.cloud_root(job, drive)
        mount = "/" + (drive.mount or "/").strip("/")
        busy = self._busy_dirs(job_id, root, mount)
        done += await self._prune_tree(root, mount, job_id=job_id, busy=busy)
        return done, failed

    async def purge_job(self, job_id: str, *, force: bool = False) -> dict[str, Any]:
        """删除整条下载任务：先把 aria2 的活按暂停 → 再清这次任务留在云端的东西 → 都成了才删账。

        顺序不能反。一个任务的一生是：建日志 → 转存 → 提交 aria2 → 下载 → 清转存副本；
        删除就是把这条链倒着收尾，所以必须先让 aria2 停手，再去动云端——反过来会把
        还在下的文件从云端底下抽走，aria2 那边只会报一堆 404。

        **aria2 那条任务留着**：删除只按暂停，不摘任务也不清记录——文件名、大小、
        进度条、「已暂停」都还在 aria2 里，事后打开 AriaNg 就知道这条下到哪儿了。
        要继续下载是另一回事：直链跟着云端副本一起失效，点继续只会 403，真接着下
        得重新转存、重建任务（`.aria2` 控制文件还在，新任务能接着已下的字节）。

        **云端没清干净就中止**：任务原样留着、条目停在暂停，前端提示「先补删云端」。
        半清不清最坏事——任务删了、转存副本还挂在你盘里，界面上再也找不到它。

        但用户可能就想现在把这条任务从列表里拿掉（残留的云端副本他自己去删）：
        带 `force=True` 时跳过中止，照常删账，把没清掉的项数如实回给前端去提示。

        除此之外什么都不做：盘上已下好的文件一个都不动（界面永远不删用户的数据）。
        """

        job = self.store.get_job(job_id)
        if not job:
            raise LookupError("任务不存在")

        # tick 可能正拿着旧快照在提交文件：先挂上「正在删」，schedule 跳过它，
        # _submit 提交成功后也会回头看一眼这一行还在不在。
        self._deleting.add(job_id)
        try:
            self.store.update_job(job_id, paused=1)   # 双保险：还没开始的调度也停手
            paused, pause_failed = await self._pause_aria2(job_id)
            cloud, cloud_failed = await self._purge_cloud(job)
            if cloud_failed and not force:
                # 中止：任务不删。条目停在 paused，用户点「继续」就能接着下。
                self.store.event(
                    "warn",
                    f"删除已中止：还有 {cloud_failed} 项云端副本没清掉。可以再试一次，"
                    f"或者选「强制删除」把任务从列表里拿掉（云端那些副本要你自己去删）",
                    job_id=job_id,
                )
                raise CloudNotClean(cloud_failed, cloud)
            entries = self.store.delete_job(job_id)
        finally:
            self._deleting.discard(job_id)

        # 任务和它的事件都删了，这条只能记成全局事件，否则会写进一条查不到的任务里
        aria2_failed = len(pause_failed)
        tail = ""
        if aria2_failed:
            tail = f"；{aria2_failed} 条没暂停（详见日志）"
        if cloud_failed:
            tail += f"；强制删除，{cloud_failed} 项云端副本要你自己去删"
        self.store.event(
            "warn" if tail else "info",
            f"任务已删除：{job['name']}（{entries} 个文件，暂停 {paused} 条留在 aria2 里，"
            f"云端清掉 {cloud} 项）{tail}",
        )
        return {
            "ok": True,
            "paused": paused,
            "aria2_failed": aria2_failed,
            "cloud": cloud,
            "cloud_failed": cloud_failed,
            "forced": bool(force and cloud_failed),
            "entries": entries,
        }

    async def _pause_entry(self, entry: dict[str, Any]) -> str:
        """给这一个文件在 aria2 里的那条任务按暂停，返回它算哪一种情况：

        - `idle`：这条在 aria2 里没有活（已完成、已失败、已删、没勾、还没提交、没有 gid）
          ——**一个请求都不发**。删一个已经下完的文件，没有理由去问 aria2 任何事。
        - `paused`：按成了；本来就是暂停的也算（它早就在那儿当痕迹了）。
        - `gone`：aria2 说这条已经没了 / 已经下完，咽掉——那种情况下记录本来就还在。
        - `unreachable`：套件被删掉或改名，连不上。只有这一种要如实报出来。

        「删除任务」就是拿这一条把没完成的文件逐个过一遍：**删任务 == 对每个没完成的文件
        点一次删除**。两个入口共用一个判定，不会出现「任务删了只停一半」。
        """

        gid = str(entry.get("gid") or "")
        if not gid or entry["status"] not in self.STOP_STATUSES:
            return "idle"
        if entry["status"] == db.STATUS_PAUSED:
            return "paused"               # 本来就在 aria2 里停着，别再按一次
        client = self.client(entry["aria2"])
        if client is None:
            return "unreachable"
        try:
            await client.pause(gid)
        except Aria2Error:
            return "gone"                 # 已经下完 / 外面删了：那条记录本身就是痕迹
        self.store.update_entry(entry["id"], status=db.STATUS_PAUSED, speed=0, conn=0)
        return "paused"

    async def _pause_aria2(self, job_id: str) -> tuple[int, set[str]]:
        """把这条任务里没完成的文件逐个按暂停，返回 (暂停了几条, 连不上的条目 id)。

        删除任务只做这一步：**不摘任务、不清记录**。任务、进度条、`.aria2` 控制文件都
        留在 aria2 的暂停列表里，事后打开 AriaNg 还看得见这条下到哪儿了——这就是用户要的
        「留痕」。暂停本身也是可逆的：云端要是没清干净、整次删除被中止，这些条目点「继续」
        就能接着下。

        **已经下完的文件不碰**：`_pause_entry` 一看状态就返回 `idle`，连 RPC 都不发。
        """

        paused = 0
        failed: set[str] = set()      # 记 id 不记数量：别重复报
        for entry in self.store.list_entries(job_id=job_id):
            outcome = await self._pause_entry(entry)
            if outcome == "paused":
                paused += 1
            elif outcome == "unreachable":
                failed.add(entry["id"])
        return paused, failed

    # ---- 第二段：取链并提交 ------------------------------------------
    async def schedule(self) -> None:
        """把每条「网盘账号 + aria2」队列各往前推一批。

        队列形状：谁先提交谁先下（`entries.queue_seq`），队头装不下就整队等，不跳到
        后面挑小的。容量、转存、回查、提交都发生在这一条队列里；真正「同时跑几个」
        仍然是 aria2 的 `max-concurrent-downloads`，这里只管顺序和水位。
        """

        for queue in queues_for(self):
            try:
                await queue.step()
            except (OpenListError, QuarkError, AliyunError, TianyiError, YiyunError) as exc:
                self.store.event("error", f"队列 {queue.label} 出错：{exc}")

    # ---- 队列的四个抓手（被 pool/queues.py 调用） -----------------------
    def now(self) -> float:
        return self._clock()

    def queue_kind(self, job: dict[str, Any]) -> str:
        """这个任务走哪条队列：要转存的进「转存队列」，不转存的进「不转存队列」。

        一个任务整辈子只待在一支队里——转存完的条目仍在转存队列，只是跳过转存那一步。
        """

        if not job.get("share_id"):
            return QUEUE_DIRECT  # 直链 / OpenList 取链：本来就没有副本
        if str(job.get("link_mode") or "") == LINK_MODE_SHARE:
            return QUEUE_DIRECT
        return QUEUE_TRANSFER

    def queue_keys(self) -> list[tuple[AccountState, str]]:
        """按「队头入队序号」列出所有还有活干的 (账号, 队列种类)。"""

        now = self._clock()
        jobs = {j["id"]: j for j in self.store.list_jobs()}
        seen: set[tuple[str, str]] = set()
        found: list[tuple[AccountState, str]] = []
        for entry in self.store.list_entries(
            statuses=(db.STATUS_PENDING, db.STATUS_RETRY), order="queue"
        ):
            job = jobs.get(entry["job_id"])
            drive = self.cfg.drives.get(job["drive"]) if job else None
            if job is None or drive is None:
                continue
            if not self._queue_ready(entry, job, now):
                continue
            account = self.accounts.state(job["drive"])
            if account is None:
                continue
            key = (account.key, self.queue_kind(job))
            if key in seen:
                continue
            seen.add(key)
            found.append((account, key[1]))
        return found

    def queue_items(self, account: AccountState, kind: str) -> list[dict[str, Any]]:
        """这条队列现在能动的条目，按入队序号排好——严格 FIFO 的唯一来源。

        一条账号队列里可能混着几个任务的条目，它们的 aria2 目标可以不同；
        目标记在每条自己的 `_aria2` 上，取决于最后提交那一步。
        """

        now = self._clock()
        jobs = {j["id"]: j for j in self.store.list_jobs()}
        items: list[dict[str, Any]] = []
        for entry in self.store.list_entries(
            statuses=(db.STATUS_PENDING, db.STATUS_RETRY), order="queue"
        ):
            job = jobs.get(entry["job_id"])
            drive = self.cfg.drives.get(job["drive"]) if job else None
            if job is None or drive is None:
                continue
            if self.accounts.state(job["drive"]) is not account:
                continue
            if self.queue_kind(job) != kind:
                continue
            if not self._queue_ready(entry, job, now):
                continue
            items.append(
                {**entry, "_job": job, "_drive": drive, "_aria2": self._aria2_name(entry, job)}
            )
        return items

    async def gate_quotas(self, items: list[dict[str, Any]]) -> dict[str, int]:
        """这一轮涉及的每台 aria2 各还能收几个（一台一个额度，互不相干）。"""

        quotas: dict[str, int] = {}
        for item in items:
            name = str(item.get("_aria2") or "")
            if name in quotas:
                continue
            quotas[name] = await self.gate_quota(name, str(item["job_id"]))
        return quotas

    def _aria2_name(self, entry: dict[str, Any], job: dict[str, Any] | None) -> str:
        conf = self.suite_for(entry, job)
        return conf.name if conf is not None else ""

    def _queue_ready(
        self, entry: dict[str, Any], job: dict[str, Any], now: float
    ) -> bool:
        """这一条现在能不能进队列：任务状态、⏸、待选文件、退避、正在删都要排掉。"""

        if entry["id"] in self._failed_this_tick:
            return False
        if job["paused"] or job["status"] in ("completed", "failed", "cancelled"):
            return False
        if job.get("await_pick") or not float(job.get("configured_at") or 0):
            return False
        if entry["job_id"] in self._deleting:
            return False
        if float(entry.get("next_try_at") or 0) > now:
            return False
        return True

    async def gate_quota(self, aria2: str, job_id: str = "") -> int:
        """这台 aria2 这一轮最多还能收几个（0 = 到水位，本轮别提交）。

        名额 = 暂停阈值 − 当前排队数；到水位就是 0，回落到恢复阈值以下才重新放行
        （滞回见 `_aria2_state`）。队列一轮里提交几个就扣几个。
        """

        full, waiting = await self._aria2_state(aria2, job_id)
        if full:
            return 0
        pause_at = max(int(self.cfg.queue_pause_threshold or 0), 1)
        return max(pause_at - waiting, 0)

    # ---- 队列"卡在哪"（只给界面看，不落库） -----------------------------

    def _note_key(self, account: AccountState, kind: str) -> tuple[str, str]:
        return (account.key, str(kind or QUEUE_TRANSFER))

    def note_wait(self, account: AccountState, kind: str, **fields: Any) -> None:
        """记下这条队列这一轮为什么没动静：容量、名额、账号退避。

        条目本身仍是 `pending`（不制造假状态），但页面上得说得出"在等什么"，
        否则一排待下载看起来像卡死了。
        """

        self._queue_notes[self._note_key(account, kind)] = {**fields, "at": self._clock()}

    def clear_note(self, account: AccountState, kind: str) -> None:
        self._queue_notes.pop(self._note_key(account, kind), None)

    def queue_waiting(
        self, job: dict[str, Any], entries: list[dict[str, Any]] | None = None
    ) -> dict[str, Any] | None:
        """这个任务现在卡在哪（接口里给 `waiting`，页面显示"容量不够，等待中"）。

        **只对"还有条目等着提交"的任务有意义**：队列是账号级的，同一条队列里已经下完的
        任务不该跟着别人一起显示"等待中"——它自己没有要等的东西。
        """

        account = self.accounts.state(str(job.get("drive") or ""))
        if account is None:
            return None
        if int(job.get("paused") or 0):
            return None                      # 手动暂停：那是"我让它别动"，不是"它在等"
        if int(job.get("await_pick") or 0) or not float(job.get("configured_at") or 0):
            return None                      # 还没勾文件 / 还是草稿：根本没进队列
        if entries is None:
            entries = self.store.list_entries(job_id=str(job.get("id") or ""))
        if not any(str(e.get("status") or "") in (db.STATUS_PENDING, db.STATUS_RETRY) for e in entries):
            return None
        # 还有文件在取链/排队/下载 → 这条任务是"进行中"，不是"等待中"：左侧任务卡只留一个
        # 状态值，一边写"等待中"一边写"进行中"是自相矛盾的。`only` 就是这个判断的结果，
        # 页面拿它决定要不要把状态顶成"等待中"；文字（text）照样给，详情里要说明在等什么。
        in_flight = any(
            str(e.get("status") or "")
            in (db.STATUS_LINKING, db.STATUS_QUEUED, db.STATUS_DOWNLOADING)
            for e in entries
        )
        note = self._queue_notes.get(self._note_key(account, self.queue_kind(job)))
        if not note:
            return None
        mine = str(note.get("entry") or "") in {str(e.get("id") or "") for e in entries}
        if str(note.get("reason") or "") == "gate" and note.get("entry") and not mine:
            # 堵住队头的是别的任务的条目、别的 aria2：这条任务确实排在后面，但不能
            # 替那台机器报水位（"非灰机的任务里出现『灰机已排队 22 个』"就是这个 bug）
            return {
                "reason": "gate",
                "text": "前面还有别的任务在等 aria2 名额，等待中",
                "at": float(note.get("at") or 0.0),
                "only": not in_flight,
            }
        return {
            "reason": str(note.get("reason") or ""),
            "text": self._wait_text(note),
            "at": float(note.get("at") or 0.0),
            "only": not in_flight,
        }

    def _wait_text(self, note: dict[str, Any]) -> str:
        reason = str(note.get("reason") or "")
        if reason == "capacity":
            return (
                f"容量不够，等待中（这块盘可用 {_gb(note.get('free') or 0)}，"
                f"这一条要 {_gb(note.get('need') or 0)}）"
            )
        if reason == "gate":
            name = str(note.get("suite") or "")
            waiting = self._queue_waiting.get(name)
            pause_at = max(int(self.cfg.queue_pause_threshold or 0), 1)
            if waiting is None:
                return "aria2 排队到水位了，等待中"
            return f"aria2 {name} 已排队 {waiting} 个（≥{pause_at}），等待中"
        if reason == "quota":
            return f"网盘说没空间，{int(note.get('seconds') or 0)} 秒后再试"
        if reason == "probe":
            return "读不到可信的剩余容量，一次只试一个文件"
        if reason == "big":
            return (
                f"这个文件比整块盘还大（{_gb(note.get('need') or 0)} > "
                f"{_gb(note.get('total') or 0)}），等这块盘空出来再试"
            )
        return "读不到剩余容量，等待中"

    async def _aria2_state(self, aria2: str, job_id: str = "") -> tuple[bool, int]:
        """(是否到水位, 排队数)。一轮 tick 里问一次，提交多少本地加回去。"""

        name = str(aria2 or "") or self.cfg.default_aria2
        if name in self._queue_waiting:
            return bool(self._queue_full.get(name, False)), self._queue_waiting[name]
        client = self.client(name)
        if client is None:
            return False, 0
        waiting = 0
        try:
            stat = await client.global_stat()
        except Aria2Error as exc:
            if not self._queue_full.get(name, False):
                self.store.event(
                    "warn", f"aria2 {name} 的排队数查不到，这一轮照常提交：{exc}", job_id=job_id
                )
        else:
            waiting = int((stat or {}).get("numWaiting") or 0) if isinstance(stat, dict) else 0
        self._queue_waiting[name] = waiting
        pause_at = max(int(self.cfg.queue_pause_threshold or 0), 1)
        resume_at = max(int(self.cfg.queue_resume_threshold or 0), 0)
        full = bool(self._queue_full.get(name, False))
        if not full and waiting >= pause_at:
            full = True
            self.store.event(
                "info",
                f"aria2 {name} 已排队 {waiting} 个（≥{pause_at}），先不提交新文件",
                job_id=job_id,
            )
        elif full and waiting <= resume_at:
            full = False
            self.store.event(
                "info",
                f"aria2 {name} 排队降到 {waiting} 个（≤{resume_at}），继续提交",
                job_id=job_id,
            )
        self._queue_full[name] = full
        return full, waiting

    def _task_gone(self, entry: dict[str, Any]) -> bool:
        """这一行是不是已经不用做了：任务正在被删 / 行被 ✕ 或没勾 / 行已经不在了。

        tick 拿着旧快照跑，取链到提交之间有一大段 await 空档；空档里用户可能正好把
        整个任务删了、或把这一行 ✕ 了。既然要下的东西已经不要了，后面的活都别干——
        否则轻则白跑一次（取链拿到的地址没人用），重则在 aria2 里造出一条没人认领的
        下载，文件会自己下完，谁也说不清它是从哪来的。
        """
        if entry["job_id"] in self._deleting:
            return True
        fresh = self.store.get_entry(entry["id"])
        return fresh is None or fresh["status"] in (
            db.STATUS_CANCELLED, db.STATUS_DELETED, db.STATUS_SKIPPED,
        )

    async def _base_dir(self, conf: Aria2Conf, client: Aria2Client) -> str:
        """这套 aria2 的落盘基路径：配了 `dest_dir` 就用它，没配就问远端 aria2 自己的目录。

        和 OpenList 网页端「发送到 Aria2」同一个做法：先 `aria2.getGlobalOption` 读对方
        的 `dir`，再拼上任务名，发给 aria2 的永远是一条绝对路径。远端 `dir` 也是空的时候
        返回空串，由 `_submit` 判永久失败——**绝不退回相对路径**：aria2 对相对 `dir` 是按
        进程 cwd 解析的（容器里就是 `/`），建不出来就报 error 18「无法创建指定目录」，
        2026-12-01 生产上那条「八仙」就是这么挂的（见 docs/gotchas.md）。
        """
        if conf.dest_dir.strip():
            return conf.dest_dir.strip()
        if conf.name in self._dir_checked:  # 一轮 tick 里同一套 aria2 只问一次
            return self._dir_checked[conf.name]
        option = await client.global_option()
        remote = base_dir("", str(option.get("dir") or ""))
        self._dir_checked[conf.name] = remote
        return remote

    async def _submit(self, entry: dict[str, Any], job: dict[str, Any], drive: DriveConf) -> None:
        conf = self.suite_for(entry, job)
        if conf is None:
            await self._fail(entry, "没有可用的 aria2 套件（设置页先配一套）", permanent=True)
            return
        if self._task_gone(entry):  # 轮到它之前就被删了：连取链都别取
            return
        if self._needs_transfer(entry, job):
            # 转存归账号队列：还没转好就先别取链，下一轮队列会把它转掉
            return
        self.store.update_entry(entry["id"], status=db.STATUS_LINKING, error="")
        try:
            target = await self._link(entry, job, drive)
        except (OpenListError, QuarkError, AliyunError, TianyiError, YiyunError) as exc:
            await self._fail(entry, f"取链失败：{exc}")
            return
        if self._task_gone(entry):  # 取链这几百毫秒里被删了：地址拿到了也不提交
            return
        client = self.aria2s.get(conf.name)
        if client is None:
            await self._fail(entry, f"aria2 {conf.name} 未创建客户端", permanent=True)
            return
        try:
            base = await self._base_dir(conf, client)
        except Aria2Error as exc:
            if exc.transient:  # 远端一时连不上：下一轮再来，别把这一行判死
                return
            await self._fail(entry, f"读 aria2 {conf.name} 的下载目录失败：{exc}", permanent=True)
            return
        if not base:
            await self._fail(
                entry,
                f"aria2 {conf.name} 不知道该往哪下：设置里没填「下载目录」，"
                "远端 aria2 自己的 dir 也是空的",
                permanent=True,
            )
            return
        directory, out = entry_dir(base, job, entry["rel_path"])
        try:
            gid = await client.add_uri(
                target.url, dir=directory, out=out, header=target.header
            )
        except Aria2Error as exc:
            if exc.transient:
                return
            await self._fail(entry, f"提交 aria2 失败：{exc}", permanent=exc.permanent)
            return
        # add_uri 也是 await 出来的空档：这一行在这期间被删了，刚拿到的 gid 得立刻按暂停，
        # 否则文件会自己下完，谁也说不清它从哪来。
        if self._task_gone(entry):
            try:
                await self._park(client, gid)
            except Aria2Error:
                pass
            return
        self.store.update_entry(
            entry["id"],
            status=db.STATUS_QUEUED,
            gid=gid,
            aria2=conf.name,
            via=target.via,
            url_host=target.host,
            total=target.size or int(entry["size"] or 0),
            error="",
        )
        self.store.event(
            "info",
            f"已提交 aria2（{VIA_TEXT.get(target.via, target.via)}）：{entry['rel_path']}"
            f" → {conf.name} · {base}{'' if conf.dest_dir.strip() else '（aria2 默认目录）'}",
            job_id=entry["job_id"],
            entry_id=entry["id"],
        )
        self._refresh_job(entry["job_id"])

    async def _link(
        self, entry: dict[str, Any], job: dict[str, Any], drive: DriveConf
    ) -> Target:
        """决定这条文件用什么地址提交给 aria2。

        两条路，按优先级：
        1. 网盘勾了「直连」→ 本项目调它的接口拿一次性直链（`DIRECT_ROUTES` 里查这家怎么取）；
        2. 其他情况 → OpenList 给的地址，统一拼成它自己那套 `/d/<路径>?sign=` 交出去；
           至于它内部是 302 到网盘 CDN 还是自己转发，由那条存储开没开「Web 代理」决定。

        两条路共用同一套出口：换链是 `_openlist_target()`，路径是 `_link_path()`，网盘拒给直链时
        的降级是 `_degrade()`（记 warn 再走 OpenList）。分享任务就是「挂载 + 先转存一份副本」，
        差别只在路径多两层、且直链要拿转存回来的 `cloud_fid` 去要。
        """

        if job.get("share_id"):
            return await self._link_share(entry, job, drive)

        route = DIRECT_ROUTES.get(drive.provider_code) if drive.direct else None
        if route is not None and providers.supports_direct(drive.provider_code):
            account = getattr(self, route["pool"]).get(drive.key)
            if account is None:
                raise route["error"](route["missing"])
            extra: dict[str, Any] = {}
            start = route["start"]
            if start is not None:
                if drive.key not in self._starts:
                    self._starts[drive.key] = await start(self.openlist, drive)
                extra["root_fid"] = self._starts[drive.key]
            try:
                url, header, size = await account.acquire(
                    entry["rel_path"], mount=drive.mount, **extra
                )
            except AliyunNoLink as exc:
                # 阿里不批发视频/超大文件的直链：只记一句，往下走 OpenList 那条路
                self._degrade(entry, exc)
            else:
                return Target(
                    url=url,
                    header=header,
                    via=route["via"],
                    host=urlsplit(url).netloc,
                    size=size or int(entry["size"] or 0),
                )

        return await self._openlist_target(self._link_path(entry, job, drive), entry)

    # ---- 分享：按需转存 -------------------------------------------------
    # 分享里的文件不能直接下：得先转存成自己网盘里的一份副本，才有 fid 可要直链。
    # 转存是整份复制（占配额），所以转一份、下一份、删一份；任务收尾时把转存根
    # 目录整棵删掉，云端不该剩下任何东西。
    SHARE_ROOT_NAME = "pan_download"

    def _link_path(self, entry: dict[str, Any], job: dict[str, Any], drive: DriveConf) -> str:
        """这条文件在 OpenList 里对应哪个路径。

        挂载任务 = `<挂载点>/<相对路径>`；分享任务多两层 = `<挂载点>/<转存目录>/<任务名>/<相对路径>`
        —— 转存那一步把副本放在哪，这里就得拼成哪，两处共用同一份规则（`_transfer()` 建的目录、
        `_link_transferred()` 要的路径都从这里来）。
        """

        base = str(getattr(drive, "mount", "") or "").rstrip("/")
        if not job.get("share_id"):
            return posixpath.join(base, entry["rel_path"])
        root_name = (
            str(getattr(drive, "share_root", "") or "").strip().strip("/")
            or self.SHARE_ROOT_NAME
        )
        return posixpath.join(base, root_name, str(job["name"]), entry["rel_path"])

    async def _openlist_target(
        self, path: str, entry: dict[str, Any], *, refresh: bool = False
    ) -> Target:
        """唯一一条「让 OpenList 换链」的出口：`raw_url` 连同 via/header 包成 Target。

        挂载任务和分享任务都从这里出去。形态差别（CDN 直链 / `/d/` 一跳 / `/p/` 转发、要不要
        带驱动 header）由 `_via_of()` / `_header_for()` 统一判，调用方不用各写一遍。
        """

        link = await self.openlist.get_link(path, refresh=refresh)
        size = int(link.size or entry["size"] or 0)
        if self._wants_d_link(link) and self._d_link_ok is not False:
            url = self.openlist.d_link(link.path, str(link.sign))
            if self._d_link_ok is None:
                self._d_link_ok = await self.openlist.check_d_link(url)
            if self._d_link_ok:
                return Target(
                    url=url,
                    header={},
                    via=VIA_PROXY if self._via_of(link) == VIA_PROXY else VIA_DIRECT,
                    host=urlsplit(url).netloc,
                    size=size,
                )
            self.store.event(
                "warn",
                f"OpenList 的 /d/ 入口没响应，改用它给的地址：{entry['rel_path']}",
                job_id=entry["job_id"],
                entry_id=entry["id"],
            )
        return Target(
            url=link.raw_url,
            header=self._header_for(link),
            via=self._via_of(link),
            host=urlsplit(link.raw_url).netloc,
            size=size,
        )

    def _degrade(self, entry: dict[str, Any], exc: Exception) -> None:
        """本项目换链被网盘拒了 → 记一条 warn，调用方接着走 OpenList。

        挂载和分享共用这一句：用户看到的是同一件事（这个文件的流量改走 OpenList）。
        """

        self.store.event(
            "warn",
            f"{exc}，这个文件改走 OpenList 流量：{entry['rel_path']}",
            job_id=entry["job_id"],
            entry_id=entry["id"],
        )

    def _wants_d_link(self, link: Any) -> bool:
        """要不要按 OpenList 网页端那条地址提交：有 sign、且不需要驱动 header。

        它网页端「发送到 aria2」用的永远是 `/d/<路径>?sign=`（存储开了 Web 代理时它自己
        转发，没开就 302 到网盘 CDN），所以这里也走同一个入口，两边交给 aria2 的链接
        逐字一致，出问题能对上账。需要 header 的盘（夸克这类）不能换：302 之后 aria2
        带不上凭据，只能用它给的那条 `/p/`。
        """

        if not str(getattr(link, "sign", "") or ""):
            return False
        return not dict(getattr(link, "header", None) or {})

    def _via_of(self, link: Any) -> str:
        """OpenList 把 raw_url 给成自己家的地址时，`/p/` 是它转发字节（流量过它），
        `/d/` 只是 302 一跳（字节还是网盘 CDN 给的），两者不能混。"""
        path = urlsplit(str(getattr(link, "raw_url", "") or "")).path
        if path.startswith("/p/"):
            return VIA_PROXY
        if path.startswith("/d/"):
            return VIA_DIRECT
        host = str(getattr(link, "host", "") or "")
        if host and host == urlsplit(self.cfg.openlist_base_url).netloc:
            return VIA_PROXY
        return VIA_DIRECT

    def _header_for(self, link: Any) -> dict[str, str]:
        """只有直接打到网盘/CDN 时才需要驱动的 header；OpenList 自己的地址由它带凭据。"""
        host = str(getattr(link, "host", "") or "")
        if host and host == urlsplit(self.cfg.openlist_base_url).netloc:
            return {}
        return dict(getattr(link, "header", None) or {})

    async def _link_share(
        self, entry: dict[str, Any], job: dict[str, Any], drive: DriveConf
    ) -> Target:
        client = self._share_client(drive, job)
        if client is None:
            raise self._share_error(drive, job, text.share_no_credential(_share_provider(drive, job), drive.key))
        if str(job.get("link_mode") or "") == LINK_MODE_SHARE:
            return await self._link_shared_direct(entry, job, drive, client)
        fid = str(entry.get("cloud_fid") or "")
        if not fid and str(entry.get("transfer_state") or "") == db.TRANSFER_DONE:
            # 上次转存成功、文件号没来得及写库（进程倒在两步之间）：副本还在原地，
            # 走 OpenList 按路径取链，别再转一份。
            return await self._openlist_target(
                self._cloud_path(drive, job, entry["rel_path"]), entry
            )
        if not fid:
            raise self._share_error(
                drive, job, "这条还没转存（转存由账号队列负责），这一轮先不提交"
            )
        if str(job.get("link_mode") or "") == LINK_MODE_OPENLIST:
            return await self._link_transferred(entry, job, drive, client)
        try:
            url, headers = await client.download(fid)
        except AliyunNoLink as exc:
            # 阿里对自己盘里的副本也不一定给直链：视频、超大文件只回空 url（实测 7.84 GB 的
            # 4K mp4：`url`/`cdn_url` 全空、`punish_flag` 也没被标）。副本已经在「挂载/转存目录/
            # 任务名」下，OpenList 换得出 CDN 直链，就改走它——和挂载那条路是同一个降级。
            self._degrade(entry, exc)
            return await self._link_transferred(entry, job, drive, client)
        return Target(
            url=url,
            header=headers,
            via=SHARE_VIA.get(_share_provider(drive, job), VIA_QUARK),
            host=urlsplit(url).netloc,
            size=int(entry["size"] or 0),
        )

    async def _link_shared_direct(
        self, entry: dict[str, Any], job: dict[str, Any], drive: DriveConf, client: Any
    ) -> Target:
        """B5：不转存，直接拿分享里的文件号问网盘要直链。

        只有自己盘里那份副本才需要清理，这条路没有副本，所以云端那一栏永远不用删。
        """

        provider = _share_provider(drive, job)
        downloader = getattr(client, "share_download", None)
        if downloader is None:
            raise self._share_error(
                drive,
                job,
                f"{providers.label_of(provider)}的分享还不能不转存直接取链，"
                "这个任务把「是否转存」改成转存再试",
            )
        fid = str(entry.get("share_fid") or "")
        if not fid:
            raise self._share_error(drive, job, f"分享里这个文件没有文件号：{entry['rel_path']}")
        # 提取码跟着任务走：139 取直链的请求体里要它，进程重启后的第一轮也拿得到。
        url, headers = await downloader(
            fid, str(job.get("share_id") or ""), pwd=str(job.get("share_pwd") or "")
        )
        return Target(
            url=url,
            header=dict(headers or {}),
            via=SHARE_VIA.get(provider, VIA_QUARK),
            host=urlsplit(url).netloc,
            size=int(entry["size"] or 0),
        )

    def _official_client(self, drive_key: str) -> Any:
        """这块盘背后是哪个账号客户端（用来问官方容量）。

        四家都有官方容量接口了（夸克 `/1/clouddrive/member`、阿里
        `/adrive/v1/user/driveCapacityDetails`、天翼 `/portal/getUserSizeInfo.action`、
        移动 `/user/disk/quota/detail`），只有实现了 `capacity()` 的才用得上，没有的
        退回 OpenList。官方接口比 OpenList 的 `mount_details` 快得多——实测删一个副本
        1 秒内就变，而 OpenList 要滞后一分钟以上。
        """

        for pool in ("quarks", "aliyuns", "tianyis", "yiyuns"):
            client = getattr(self, pool, {}).get(drive_key)
            if client is not None and hasattr(client, "capacity"):
                return client
        return None

    def _share_client(self, drive: DriveConf, job: dict[str, Any] | None = None) -> Any:
        """这条分享任务用哪个账号客户端：三家各自一份凭据（Cookie / refresh_token / 会话）。"""

        provider = _share_provider(drive, job)
        pool = SHARE_POOLS.get(provider, "quarks")
        return getattr(self, pool).get(drive.key)

    def _share_error(
        self, drive: DriveConf, job: dict[str, Any] | None, message: str
    ) -> Exception:
        """同一个失败按网盘抛对应家的错误类型——上层分别是 `except QuarkError` 和
        `except AliyunError`，用错类型会被当成"没料到的情况"变成 500。"""

        provider = _share_provider(drive, job)
        if provider == "aliyun":
            return AliyunError(message)
        if provider == "tianyi":
            return TianyiError(message)
        if provider == "mobile":
            return YiyunError(message)
        return QuarkError(message)

    def _cloud_dir(self, drive: DriveConf, job: dict[str, Any]) -> str:
        """分享任务在云端那一层目录：`<挂载点>/<转存目录>/<任务名>`。"""

        mount = str(getattr(drive, "mount", "") or "").rstrip("/")
        root_name = (
            str(getattr(drive, "share_root", "") or "").strip().strip("/") or self.SHARE_ROOT_NAME
        )
        return posixpath.join(mount, root_name, str(job["name"]))

    def _cloud_path(self, drive: DriveConf, job: dict[str, Any], rel_path: str) -> str:
        """转存副本在 OpenList 眼里的路径（删不掉原生那份时用它兜底）。"""

        return posixpath.join(self._cloud_dir(drive, job), str(rel_path))

    async def _drop_cloud(
        self, client: Any, drive: DriveConf, job: dict[str, Any], fid: str, path: str
    ) -> str:
        """删掉云端一个文件/目录，返回实际走的路子：`native` 或 `openlist`。

        先让账号自己的接口删：阿里云盘那边是彻底删（它的回收站占容量），夸克那边会进
        回收站但不占容量。原生报错再让 OpenList 代删一次——两家这样都不进回收站。两条路
        都不成，就把原生那条异常抛出去，让调用方照旧记 `cloud_state=failed`。
        """

        native: Exception | None = None
        try:
            await client.api.delete([fid])
            return "native"
        except (QuarkError, AliyunError, TianyiError, YiyunError) as exc:
            native = exc
        if self.openlist is not None and path:
            try:
                await self.openlist.remove(path)
                return "openlist"
            except OpenListError:
                pass                      # 兜底也失败了：报原生那条更接近真相
        if native is not None:
            raise native
        raise OpenListError(f"删不掉：{path}")

    async def _link_transferred(
        self,
        entry: dict[str, Any],
        job: dict[str, Any],
        drive: DriveConf,
        client: Any | None = None,
    ) -> Target:
        """B2/B3：转存完的文件已经躺在「挂载目录/转存目录/任务名」下，交给 OpenList 换链。

        转存的那一刻文件是新的，OpenList 那边可能还没索引到，所以每个父目录第一次问
        的时候带一次 refresh，之后同一轮里不再重复刷新。

        `client` 只是用来补问挂载点的：副本已经在了（重启服务后点「继续」、或者本项目
        换链失败降级过来）就跳过转存那一步，`_share_bases` 里也就还没有这个挂载点的记录。
        """

        if self.openlist is None:
            raise self._share_error(
                drive, job, "这个服务没有 OpenList 客户端，分享任务只能走「本项目」换链"
            )
        mount = str(getattr(drive, "mount", "") or "").rstrip("/")
        if mount not in self._share_bases and client is not None:
            await self._share_base_fid(drive, client, job)
        if not self._share_bases.get(mount):
            note = self._share_base_notes.get(mount)
            raise self._share_error(
                drive,
                job,
                f"OpenList 里找不到挂载点 {mount or '(空)'}，它看不见转存出来的文件"
                + (f"（{note}）" if note else "")
                + "；要么把存储修好，要么把这个任务的下载链接提供方改回「本项目」",
            )
        path = self._link_path(entry, job, drive)
        parent = posixpath.dirname(path)
        refresh = parent not in self._ol_refreshed
        if refresh:
            await self._ol_warm(path)
        target = await self._openlist_target(path, entry, refresh=refresh)
        self._ol_refreshed.add(parent)
        return target

    async def _ol_warm(self, path: str) -> None:
        """让 OpenList 看见刚转存出来的目录：从挂载点往下逐级刷一次列表。

        转存是拿 139 的接口直接建目录/塞文件的，OpenList 那边完全不知情；只把最后一级
        父目录 refresh 一下不够——它按路径逐段解析，上层还是旧缓存，于是报
        「failed get link: 资源不存在(00010010)」（2026-12-02 真机连撞三次）。
        每刷过的目录都记进 `_ol_refreshed`，同一轮 tick 里同一层只刷一次。
        """

        lister = getattr(self.openlist, "list_dir", None) if self.openlist is not None else None
        if lister is None:
            return
        parts = [part for part in str(path or "").split("/") if part]
        current = ""
        for part in parts[:-1]:          # 最后一段是文件名，刷它没用
            current = f"{current}/{part}"
            if current in self._ol_refreshed:
                continue
            try:
                await lister(current, refresh=True)
            except OpenListError:
                return                   # 刷不动就让 get_link 去报原始错误，别盖住真相
            self._ol_refreshed.add(current)

    async def _share_base_fid(
        self, drive: DriveConf, client: Any, job: dict[str, Any] | None = None
    ) -> str:
        """转存根建在哪：优先「OpenList 挂载点对应的那个网盘目录」，兜底账号根。

        为什么要问 OpenList：挂载名常常和网盘里的目录名不一样（本机实测 `/薛成韵-夸克网盘`
        指向夸克根下的 `alist共享`），如果照挂载名的字面去网盘里找目录，只会找不到、然后
        悄悄写回账号根 —— 那正是"转存到挂载目录"失效的样子。所以按存储配置里的
        `root_folder_id` 认，认不出来才退回账号根，并把原因记下来（只报一次）。
        驱动名要跟着网盘走：OpenList 里夸克叫 `Quark`，阿里云盘有 `Aliyundrive` 和
        `AliyundriveOpen` 两种（本机这份配置就是后者，按单个名字匹配会白白退回账号根）。
        """

        mount = str(getattr(drive, "mount", "") or "")
        home = str(getattr(client, "home_fid", "") or "0")
        if mount in self._share_bases:
            return self._share_bases[mount] or home
        if self.openlist is None:  # 单测里没有 OpenList：按老行为落账号根
            self._share_bases[mount] = ""
            return home
        driver = SHARE_DRIVERS.get(_share_provider(drive, job), ("Quark",))
        fid = ""
        note = ""
        try:
            fid = await self.openlist.mount_root_fid(mount, driver=driver)
            if not fid:
                note = (
                    f"OpenList 里没找到挂载点 {mount or '(空)'} 的存储根目录"
                    "（存储被删，或 token 不是管理员）"
                )
        except OpenListError as exc:
            note = f"问 OpenList 要挂载点信息失败：{exc}"
        self._share_bases[mount] = fid
        if note:
            self._share_base_notes[mount] = note
        return fid or home

    # ---- 分享：按盘容量装批，一批一次转存，转完回查 ---------------------
    async def _ensure_transfer_root(
        self, job: dict[str, Any], drive: DriveConf, client: Any
    ) -> str:
        """转存根目录的 fid：`<挂载目录>/<转存目录>/<任务名>`，建过就记在任务上。

        目录按任务名分，不按分享 ID：任务名是唯一的（建任务时就查过），所以两个任务看
        同一条分享也各转各的副本，谁下完谁删自己的树，不会互相拆台。
        转存根跟着 OpenList 的挂载点走，见 `_share_base_fid()`。
        """

        root = str(job.get("transfer_fid") or "")
        if root:
            return root
        base_fid = await self._share_base_fid(drive, client, job)
        note = self._share_base_notes.get(str(getattr(drive, "mount", "") or ""))
        if note:
            self.store.event("warn", f"转存落点退回账号根：{note}", job_id=job["id"])
        root_name = (
            str(getattr(drive, "share_root", "") or "").strip().strip("/")
            or self.SHARE_ROOT_NAME
        )
        base = await client.api.ensure_dir(base_fid, root_name)
        root = await client.api.ensure_dir(base, str(job["name"]))
        self.store.update_job(job["id"], transfer_fid=root)
        return root

    async def _share_tree(
        self, job: dict[str, Any], client: Any, token: str
    ) -> list[dict[str, Any]]:
        """分享里有哪些文件。按「任务 + 分享」缓存一轮 tick，几百个文件只走一遍分享树。"""

        share_id = str(job["share_id"])
        key = f"{job['id']}:{share_id}"
        items = self._share_cache.get(key)
        if items is None:
            # 链接指到分享里某个子目录时，树根就记在任务上：重走分享必须从同一层开始，
            # 否则 rel_path 对不上（外层会多一层目录名）。没记就按账号根的那一套默认值。
            root_fid = str(job.get("share_root_fid") or "") or str(
                getattr(client, "home_fid", "") or "0"
            )
            items = await client.api.walk_share(share_id, token, root_fid=root_fid)
            self._share_cache[key] = items
        return items

    async def _share_item(
        self,
        job: dict[str, Any],
        drive: DriveConf,
        client: Any,
        entry: dict[str, Any],
        share_id: str,
        token: str,
        tree: list[dict[str, Any]],
    ) -> dict[str, Any]:
        """把这一条凑成 `save_share()` 要的 item，顺便把最新的文件号写回库。"""

        fresh = None
        for item in tree:
            if item["rel_path"] == entry["rel_path"]:
                fresh = item
                break
        if fresh is None:
            raise self._share_error(drive, job, "分享里找不到这个文件了（分享者可能删了或改名了）")
        if fresh["share_fid"] != entry.get("share_fid") or fresh["share_token"] != entry.get("share_token"):
            self.store.update_entry(
                entry["id"], share_fid=fresh["share_fid"], share_token=fresh["share_token"]
            )
        return {
            "share_fid": fresh["share_fid"],
            "share_token": fresh["share_token"],
            # 天翼转存要文件名和它所在的目录（批处理任务里得带 srcParentId），
            # 另两家忽略这两个多出来的字段。
            "name": fresh.get("name") or "",
            "parent_fid": fresh.get("parent_fid") or "",
            "dir": bool(fresh.get("dir")),
        }

    async def _save_group(
        self,
        job: dict[str, Any],
        drive: DriveConf,
        client: Any,
        parent: str,
        batch: list[dict[str, Any]],
    ) -> tuple[list[str], str]:
        """把这一批文件**一次**提交给网盘，返回 (新副本的 fid 列表, 目标目录 fid)。

        夸克的 `sharepage/save` 一条请求就能带多个文件号，所以一批就是一条请求；
        但一条请求只能指定一个目标目录，所以一批止步于目录边界（见 `pack_batch`）。
        """

        share_id = str(job["share_id"])
        token = await client.api.share_token(share_id, str(job.get("share_pwd") or ""))
        tree = await self._share_tree(job, client, token)
        root = await self._ensure_transfer_root(job, drive, client)
        target_dir = await client.api.ensure_dir(root, parent) if parent else root
        items = [
            await self._share_item(job, drive, client, entry, share_id, token, tree)
            for entry in batch
        ]
        for entry in batch:
            self.store.update_entry(entry["id"], transfer_state=db.TRANSFER_PENDING)
        fids = await client.api.save_share(share_id, token, items, target_dir)
        if not fids:
            raise self._share_error(drive, job, "转存没有返回新的文件号")
        return [str(fid) for fid in fids if fid], target_dir

    async def _confirm_batch(
        self,
        client: Any,
        target_dir: str,
        batch: list[dict[str, Any]],
        fids: list[str],
    ) -> dict[str, tuple[str, int]]:
        """回查目标目录，确认这批文件真的落了盘。返回 `entry_id → (fid, 真实大小)`。

        提交成功不等于转存成功：接口可能回 200 + fid，而任务其实失败了。核对办法：
        列一次目标目录，按文件名认领；目录里看不到这一条就判「未生效」。
        回查接口本身失败、或列出来一条都读不出名字时保持乐观，按接口返回记成功——
        宁可多删一次，也不要因为查不动就把一批文件判死。
        """

        saved = [str(fid) for fid in fids if fid]
        try:
            rows = await client.api.list_dir(target_dir)
        except Exception as exc:
            self.store.event("warn", f"转存后回查目标目录失败，按接口返回记成功：{exc}")
            return {
                entry["id"]: (saved[index] if index < len(saved) else "", 0)
                for index, entry in enumerate(batch)
            }
        if not rows:
            self.store.event("warn", "转存后回查目标目录是空的，按接口返回记成功")
            return {
                entry["id"]: (saved[index] if index < len(saved) else "", 0)
                for index, entry in enumerate(batch)
            }
        by_name: dict[str, dict[str, Any]] = {}
        for row in rows:
            name = _row_name(row)
            if name:
                by_name[name] = row
        confirmed: dict[str, tuple[str, int]] = {}
        for index, entry in enumerate(batch):
            row = by_name.get(_entry_name(entry))
            if row is None:
                continue                        # 目录里没有：判未生效
            # 文件名对上就算确认。文件号仍用提交时返回的那个（与 items 同序）：转存返回和
            # 列表里的编号在有些家并不通用（139 就是这样），拿列表里的去换链会取不到。
            # 目录里看到同名文件只用来证明「这一条确实落了盘」，不用来改写文件号。
            # 大小反过来：**列表里的才可信**，拿它回去改条目上的 size（分享列表可能报错）。
            fid = saved[index] if index < len(saved) else _row_fid(row)
            confirmed[entry["id"]] = (fid, _row_size(row))
        return confirmed

    def _needs_transfer(self, entry: dict[str, Any], job: dict[str, Any]) -> bool:
        """这一条要不要先转存到自己的盘：分享任务、非直连、还没拿到文件号。"""

        if not job.get("share_id"):
            return False
        if str(job.get("link_mode") or "") == LINK_MODE_SHARE:
            return False
        if str(entry.get("cloud_fid") or ""):
            return False
        return str(entry.get("transfer_state") or "") != db.TRANSFER_DONE

    def _fix_size(self, entry: dict[str, Any], real: int) -> None:
        """盘上回查到的大小和分享列表报的不一样时，以盘上的为准写回条目。

        139 的分享列表实测把 2.98 GB 报成 1.4 MiB（`coSize` 不可信，回包里也没有别的
        尺寸字段）：按它装批会一次塞进远超预计的体积，进度条的分母也是错的。这里只用
        **我们自己盘上目录**的读数覆盖；读不到（0）就不动，绝不拿 0 去覆盖原值。
        """

        if real <= 0:
            return
        old = int(entry.get("size") or 0)
        if real == old:
            return
        self.store.update_entry(entry["id"], size=real)
        entry["size"] = real
        self.store.event(
            "info",
            f"按盘上的实际大小改正：{entry['rel_path']} {_gb(old)} → {_gb(real)}",
            job_id=entry["job_id"],
            entry_id=entry["id"],
        )

    def _mark_transferred(
        self,
        entry: dict[str, Any],
        job: dict[str, Any],
        drive: DriveConf,
        fid: str,
        account: AccountState,
    ) -> None:
        """转存确认成功：写回文件号、把这次写入记到对比账本上、记一条事件。"""

        self.store.update_entry(
            entry["id"],
            cloud_fid=fid,
            transfer_state=db.TRANSFER_DONE,
            error="",
            next_try_at=0,
        )
        view = account.view(drive)
        if view is not None:
            view.spend(int(entry["size"] or 0))
        self.store.event(
            "info",
            f"已转存到自己的盘：{entry['rel_path']}",
            job_id=entry["job_id"],
            entry_id=entry["id"],
        )

    async def pack_round(
        self,
        account: AccountState,
        kind: str,
        items: list[dict[str, Any]],
        quotas: dict[str, int],
    ) -> list[dict[str, Any]]:
        """本轮要推进的条目：从队头按 queue_seq 连着取，跨目录、跨 aria2 都行。

        停手只有两个理由：这块盘装不下、某台 aria2 的名额用完。两条都是"整队等"，
        不跳到后面去挑小的。`quotas` 会被就地扣减。
        """

        if not items:
            return []
        head = items[0]
        drive = head["_drive"]
        aria2 = str(head.get("_aria2") or "")

        if kind == QUEUE_DIRECT:
            # 不转存的行：不占容量，只受各自 aria2 的名额限制
            batch = self._take_by_gate(items, quotas)
            if batch:
                self.clear_note(account, kind)
            else:
                self.note_wait(account, kind, reason="gate", suite=aria2, entry=head["id"])
            return batch

        view = account.view(drive)
        if view is None:
            self.note_wait(account, kind, reason="unknown", suite=aria2)
            return [head]
        size = int(head["size"] or 0)
        free = await view.free()  # 先读一次：`total` 要等这次读才知道
        total = int(view.total or 0)
        if total and size > total:
            self.store.update_entry(head["id"], overflow=1)
            if free is None or free < total * BIG_FILE_FREE_RATIO:
                # 盘上还有别人的副本：别放它进来。夸克只校验"写之前是否已超额"，
                # 一旦放行，这一个文件就把整盘吃光（2026-12-06 的 21.49 GiB / 10 GiB）。
                self.note_wait(
                    account,
                    kind,
                    reason="big",
                    need=size,
                    total=total,
                    free=free or 0,
                    suite=aria2,
                )
                return []
            return [head]  # 盘基本空着：让它独占一次
        if free is None:
            self.note_wait(account, kind, reason="unknown", suite=aria2)
            return [head]  # 读数不可信 / 不知道：一次只探一个
        if account.probe_only:
            self.note_wait(account, kind, reason="probe", suite=aria2)
            return [head]

        batch: list[dict[str, Any]] = []
        used = 0
        blocked: dict[str, Any] | None = None
        blocked_gate = ""
        for item in items:
            name = str(item.get("_aria2") or "")
            if int(quotas.get(name, 0)) <= 0:
                blocked, blocked_gate = item, name
                break  # 这台的排名额用完：整队等
            item_size = int(item["size"] or 0)
            if item["_drive"].mount != drive.mount or used + item_size > free:
                blocked = item
                break  # 另一块盘 / 装不下：整队等
            batch.append(item)
            used += item_size
            quotas[name] = int(quotas.get(name, 0)) - 1
        if blocked is None:
            self.clear_note(account, kind)
        elif blocked_gate and not batch:
            # 一个都取不到才是"在等"；取走了一批只是这台名额用完，下一轮接着取
            self.note_wait(account, kind, reason="gate", suite=blocked_gate, entry=blocked["id"])
        elif int(blocked["size"] or 0) > free:
            self.note_wait(
                account,
                kind,
                reason="capacity",
                free=free,
                need=int(blocked["size"] or 0),
                suite=aria2,
            )
        else:
            self.clear_note(account, kind)  # 另一块盘排在前头：不算"等待"
        return batch

    def _take_by_gate(
        self, items: list[dict[str, Any]], quotas: dict[str, int]
    ) -> list[dict[str, Any]]:
        """不转存的条目只按名额取：队头那台满了就整队等（严格 FIFO）。"""

        batch: list[dict[str, Any]] = []
        for item in items:
            name = str(item.get("_aria2") or "")
            if int(quotas.get(name, 0)) <= 0:
                break
            batch.append(item)
            quotas[name] = int(quotas.get(name, 0)) - 1
        return batch

    def has_normal_work(self, account: AccountState, kind: str) -> bool:
        """这条队列里还有没有「不是超容量」的活（超容量条目排在它们后面）。"""

        for item in self.queue_items(account, kind):
            if not int(item.get("overflow") or 0):
                return True
        return False

    async def run_round(self, account: AccountState, batch: list[dict[str, Any]]) -> int:
        """把这一轮取出来的条目推进：按目录分段转存，再逐条提交下载。

        目录只是转存的限制（夸克的 save 一次只收一个目标目录），不是取件的限制。
        返回真正提交给 aria2 的条数。
        """

        groups: dict[tuple[str, str], list[dict[str, Any]]] = {}
        for item in batch:
            key = (str(item["job_id"]), posixpath.dirname(item["rel_path"]))
            groups.setdefault(key, []).append(item)

        failed_groups = 0
        for items in groups.values():
            head = items[0]
            job, drive = head["_job"], head["_drive"]
            if not any(self._needs_transfer(item, item["_job"]) for item in items):
                continue
            client = self._share_client(drive, job)
            if client is None:
                missing = text.share_no_credential(_share_provider(drive, job), drive.key)
                for item in items:
                    await self._fail(item, f"取链失败：{missing}")
                failed_groups += 1
                continue
            parent = posixpath.dirname(head["rel_path"])
            async with account.lock:
                await self._transfer_batch(account, job, drive, client, parent, items)

        submitted = 0
        for item in batch:
            fresh = self.store.get_entry(item["id"])
            if fresh is None or fresh["status"] not in (db.STATUS_PENDING, db.STATUS_RETRY):
                continue  # 转存没成的、被删的、已经在跑的，都不提交
            await self._submit(fresh, self.store.get_job(item["job_id"]), item["_drive"])
            now = self.store.get_entry(item["id"])
            if now is not None and now["status"] in (db.STATUS_QUEUED, db.STATUS_DOWNLOADING):
                submitted += 1
            name = self._aria2_name(fresh, item["_job"])
            self._queue_submitted[name] = self._queue_submitted.get(name, 0) + 1
            if self._queue_submitted[name] >= 20:
                # 攒够 20 条就作废这台 aria2 的读数，下一轮重新问
                self._queue_waiting.pop(name, None)
                self._queue_submitted[name] = 0
        return submitted


    async def _transfer_batch(
        self,
        account: AccountState,
        job: dict[str, Any],
        drive: DriveConf,
        client: Any,
        parent: str,
        batch: list[dict[str, Any]],
    ) -> None:
        """一批一次 save，再回查确认。32003/403 只降级、不判失败。"""

        view = account.view(drive)
        now = self._clock()
        # 同一账号的 save 隔开几秒：一轮里连续转几个目录时，1 秒两连发会被夸克 403 拦掉
        gap = SAVE_GAP_SECONDS - (now - account.last_save_at)
        if account.last_save_at and gap > 0:
            await asyncio.sleep(gap)
            now = self._clock()
        account.last_save_at = now
        try:
            fids, target_dir = await self._save_group(job, drive, client, parent, batch)
        except (QuarkError, AliyunError, TianyiError, YiyunError) as exc:
            # 四家都可能说"没空间"：只有夸克给 32003，其余靠文案。
            # 判成"等一等"而不是"失败"，否则阿里/天翼/移动会白白耗掉 3 次重试。
            if isinstance(exc, QuarkCapacity) or is_capacity_error(
                str(exc), getattr(exc, "code", 0)
            ):
                self._quota_backoff(account, drive, job, batch, view, exc, now)
                return
            if int(getattr(exc, "status", 0) or 0) == 403:
                await self._cool_down(account, drive)
                return
            raise
        confirmed = await self._confirm_batch(client, target_dir, batch, fids)
        for item in batch:
            got = confirmed.get(item["id"])
            if not got or not got[0]:
                await self._fail(item, "转存后目标目录里没有这个文件")
                continue
            fid, real = got
            # 先按盘上的真实大小纠正条目，再记账：容量支出与进度分母都靠这个数
            self._fix_size(item, real)
            self._mark_transferred(item, job, drive, fid, account)
        account.clear_cool()
        # 真的转进去了：退出"一次只探一个"的降级态，否则一次 32003 会跟着这个进程一辈子
        account.probe_only = False

    def _quota_backoff(
        self,
        account: AccountState,
        drive: DriveConf,
        job: dict[str, Any],
        batch: list[dict[str, Any]],
        view: Any,
        exc: Exception,
        now: float,
    ) -> None:
        """账号说没空间：不判失败、不记次数，退避一会儿，以后一次只探一个。

        容量不会因为我们多试几次就腾出来，所以头两次 1 分钟再试，第三次起拉到 10 分钟，
        日志也只记第一次和每十次——2026-12-05 那轮每 64 秒一条 warn 把日志刷满了。
        """

        if view is not None:
            view.mark_dirty()  # 读数说够、账号说不够：以账号为准，下次重读
        account.probe_only = True
        if all(int(item.get("overflow") or 0) for item in batch):
            for item in batch:  # 塞不进去的超容量文件：歇一小时，别每轮撞
                self.store.update_entry(item["id"], next_try_at=now + 3600.0)
        account.quota_hits += 1
        hits = account.quota_hits
        seconds = QUOTA_BACKOFF_SECONDS if hits <= 2 else QUOTA_LONG_BACKOFF_SECONDS
        account.cool_down(now, seconds=seconds)
        if hits == 1 or hits == 3 or hits % 10 == 0:
            self.store.event(
                "warn",
                f"{drive.mount or drive.key} 说没空间了（{exc}），"
                f"{int(seconds)} 秒后再试，之后一次只转一个"
                + ("" if hits == 1 else f"（连续第 {hits} 次）"),
                job_id=str(job.get("id") or ""),
            )

    async def _cool_down(self, account: AccountState, drive: DriveConf) -> None:
        """403 = 这块盘被限流了：指数退避一阵子，期间这条队列不碰转存。"""

        now = self._clock()
        hits = account.cool_hits + 1
        span = min(COOL_BASE_SECONDS * (2 ** (hits - 1)), COOL_MAX_SECONDS)
        account.cool_down(now, seconds=span)
        self.store.event(
            "warn",
            f"{drive.mount or drive.key} 被限流（403），{int(span)} 秒内不再提交转存",
        )

    async def _fail(self, entry: dict[str, Any], message: str, *, permanent: bool = False) -> None:
        attempts = int(entry["attempts"] or 0) + 1
        self._failed_this_tick.add(str(entry["id"]))
        await self._park_entry(entry)
        if permanent or attempts >= self.cfg.max_attempts:
            self.store.update_entry(
                entry["id"], status=db.STATUS_FAILED, attempts=attempts, error=message,
                gid="", speed=0, conn=0,
            )
            self.store.event("error", f"失败：{entry['rel_path']} — {message}",
                             job_id=entry["job_id"], entry_id=entry["id"])
        else:
            # 线性退避，但封顶 30 分钟：max_attempts 调大时不至于退到几小时之后
            delay = min(self.cfg.retry_backoff * attempts, 1800.0)
            self.store.update_entry(
                entry["id"],
                status=db.STATUS_RETRY,
                attempts=attempts,
                error=message,
                speed=0, conn=0,
                next_try_at=self._clock() + delay,
                gid="",
            )
            self.store.event("warn", f"重试 {attempts}/{self.cfg.max_attempts}：{entry['rel_path']} — {message}",
                             job_id=entry["job_id"], entry_id=entry["id"])
        self._refresh_job(entry["job_id"])

    async def _park_entry(self, entry: dict[str, Any]) -> None:
        gid = str(entry["gid"] or "")
        if not gid:
            return
        job = self.store.get_job(str(entry["job_id"])) or {}
        client = self.aria2s.get(str(job.get("aria2") or ""))
        if client is None:
            return
        await self._park(client, gid)

    async def _park(self, client: Aria2Client, gid: str) -> None:
        """把这条 gid 在 aria2 里按暂停，留在那儿当痕迹——不删任务、不清记录。

        对 aria2 的写只有三件事：提交、暂停、继续。所以「这条不要了」也只做到暂停：
        任务、进度、`.aria2` 控制文件都还在，用户打开 AriaNg 看得见它停在哪。
        暂停报错（那边已经下完 / 被外面删了 / gid 根本不在了）一律咽掉——那些情况
        本来就留着记录，没什么可收拾的。
        """

        if not gid:
            return
        try:
            await client.pause(gid)
        except Aria2Error:
            pass

    # ---- 任务级汇总 ---------------------------------------------------
    def _refresh_job(self, job_id: str) -> None:
        summary = self.store.job_summary(job_id)
        inflight = sum(summary.get(s, 0) for s in db.INFLIGHT_STATUSES)
        waiting = summary.get(db.STATUS_PENDING, 0) + summary.get(db.STATUS_RETRY, 0)
        waiting += summary.get(db.STATUS_PAUSED, 0)  # 停着的文件也算「还没干完」
        failed = summary.get(db.STATUS_FAILED, 0)
        cleaned = summary.get(db.STATUS_CLEANED, 0) + summary.get(db.STATUS_VERIFIED, 0)
        # 被用户删掉的行、挑文件时没勾的行、以及 aria2 里没了的行，都算「不用再做」：
        # 不清算成完成的一部分，但也不能让任务永远卡在「进行中」，所以
        # 「已完成 + 不用再做 == 全部」同样算收尾。
        gone = (
            summary.get(db.STATUS_DELETED, 0)
            + summary.get(db.STATUS_SKIPPED, 0)
            + summary.get(db.STATUS_REMOVED, 0)
        )
        everything = sum(summary.values())
        if everything and cleaned + gone == everything:
            status = "completed"
        elif inflight or waiting:
            status = "running"
        elif failed:
            status = "failed"
        else:
            status = "pending"
        job = self.store.get_job(job_id)
        if job and job["status"] != status:
            self.store.update_job(job_id, status=status)


ENTRY_ACTIONS = ("pause", "resume", "retry", "delete")


async def entry_action(worker: Worker, entry_id: str, action: str) -> dict[str, Any]:
    """单个文件上的按钮：暂停 / 继续 / 重试 / ✕（删掉这一行）。

    只有「暂停」「继续」「✕」会去动 aria2；「重试」只是把条目改回待提交，让下一轮
    schedule 现取链接重新提交；「✕」把这一条从任务里删掉——待下载的挪出待下载列表，
    正在下的顺手停掉它在 aria2 里的那条任务，已完成的就只是从表里不显示。

    界面永远不删文件：盘上下的和云端那份都不动。池跑在别的机器旁边，本来也碰不到
    NAS 上的文件（远端 aria2 更是碰不到），删文件得用户自己动手。
    """
    entry = worker.store.get_entry(entry_id)
    if entry is None:
        raise LookupError("这个文件已经不在库里了")
    if action not in ENTRY_ACTIONS:
        raise ValueError(f"不认识的操作：{action}")

    status = entry["status"]
    client = worker.client(entry.get("aria2") or "")
    gid = entry.get("gid") or ""
    job_id = entry["job_id"]
    name = entry["rel_path"]

    if action == "pause":
        if status not in (db.STATUS_QUEUED, db.STATUS_DOWNLOADING):
            raise ValueError("只有排队中或下载中的文件能暂停")
        if client and gid:
            try:
                await client.pause(gid)
            except Aria2Error as exc:
                raise ValueError(f"aria2 没接住暂停请求：{exc}") from exc
        worker.store.update_entry(entry_id, status=db.STATUS_PAUSED, speed=0, conn=0)
        worker.store.event("info", f"暂停文件：{name}", job_id=job_id, entry_id=entry_id)

    elif action == "resume":
        if status != db.STATUS_PAUSED:
            raise ValueError("这个文件不在暂停中")
        if client and gid:
            try:
                await client.unpause(gid)
            except Aria2Error as exc:
                raise ValueError(f"aria2 没接住继续请求：{exc}") from exc
        worker.store.update_entry(entry_id, status=db.STATUS_QUEUED)
        worker.store.event("info", f"继续文件：{name}", job_id=job_id, entry_id=entry_id)

    elif action == "retry":
        if status not in (db.STATUS_FAILED, db.STATUS_CANCELLED, db.STATUS_REMOVED):
            raise ValueError("只有失败、已取消、或 aria2 里没了的文件能重试")
        worker.store.update_entry(
            entry_id, status=db.STATUS_PENDING, attempts=0, next_try_at=0, error="", gid=""
        )
        worker.store.event("info", f"重新排队：{name}", job_id=job_id, entry_id=entry_id)

    else:  # delete：把这一行从任务里删掉
        if status == db.STATUS_DELETED:
            raise ValueError("这一行已经删掉了")
        # 只按暂停：任务留在 aria2 里当痕迹，不删不抹。已经下完/失败/没了的那几种
        # 状态，_pause_entry 直接返回 idle——一个请求都不发（aria2 那边本来就有记录）。
        if await worker._pause_entry(entry) == "unreachable":
            worker.store.event(
                "warn", f"删掉这一行：{name}，但 aria2 套件连不上，那条任务没按暂停",
                job_id=job_id, entry_id=entry_id,
            )
        worker.store.update_entry(entry_id, status=db.STATUS_DELETED, gid="", speed=0, conn=0)
        worker.store.event(
            "info",
            f"删掉这一行：{name}（aria2 里那条任务按暂停留着，盘上和云端的文件都没动）",
            job_id=job_id,
            entry_id=entry_id,
        )

    worker._refresh_job(job_id)
    fresh = worker.store.get_entry(entry_id) or entry
    return {"ok": True, "status": fresh["status"]}


async def pause_job(worker: Worker, job_id: str) -> None:
    worker.store.update_job(job_id, paused=1)
    for entry in worker.store.list_entries(job_id=job_id, statuses=(db.STATUS_QUEUED, db.STATUS_DOWNLOADING)):
        client = worker.client(entry["aria2"])
        if client and entry["gid"]:
            try:
                await client.pause(entry["gid"])
            except Aria2Error:
                pass


async def resume_job(worker: Worker, job_id: str) -> None:
    worker.store.update_job(job_id, paused=0)
    for entry in worker.store.list_entries(job_id=job_id, statuses=(db.STATUS_QUEUED, db.STATUS_DOWNLOADING)):
        client = worker.client(entry["aria2"])
        if client and entry["gid"]:
            try:
                await client.unpause(entry["gid"])
            except Aria2Error:
                pass
