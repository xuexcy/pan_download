"""网盘账号：一个账号一份容量读数、一把锁、一份只用来对账的记账。

为什么要按「账号」而不是按「挂载点」：同一个网盘账号可以在 OpenList 里挂两次
（比如 `/薛成韵-夸克网盘` 和 `...2`），配额是**同一个**。两个任务各算各的容量，
就会一起把 10 GB 的盘塞爆（2026-12-04 就是这么撞的 32003）。

这条链路上只有两件东西是账号级的：

- **锁**：读容量、转存、删副本都串行。实测同账号两次 `save` 间隔 1.2 秒会被 WAF 拦成 403；
- **容量读数**：一个挂载点一份读数，但都挂在同一个账号下。

容量**不做账**：默认沿用上次真读的值，只有这四种情况才真去问 OpenList ——

1. 我们动过盘（转存成功 / 删副本成功）；
2. 距上次读超过 `max_age`（默认 5 分钟，兜底外部改动）；
3. 撞了 32003（读数骗人，标脏）；
4. 用户点「刷新容量」/打开网盘页（强制真读）。

`Ledger` 只是把「上次真读之后我们自己加了多少、减了多少」记下来，在每次真读时
算一遍和接口读数的差、写一条日志，用来回答「OpenList 的数到底准不准」。
它**不参与任何判断** —— 判断只用接口读数，这样错也只错一个窗口，不会累积成长期偏差。
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable

from ..api.openlist_api import DriveCapacity, OpenListError
from ..infra.config import DriveConf
from ..infra.units import gb

log = logging.getLogger("pandl.queue")

# 多久没读过就必须重读一次（秒）。官方接口读一次只要 30 ms，所以定成 1 分钟：
# 用户手动改盘（加/删文件）最多一分钟后就能被看见，中间那一段由记账补齐。
DEFAULT_MAX_AGE = 60.0


def credential_of(drive: Any) -> str:
    """这个盘用的是哪份凭据。同一份凭据 = 同一个网盘账号。"""

    for name in ("cookie", "refresh_token", "authorization", "access_token"):
        value = str(getattr(drive, name, "") or "")
        if value:
            return value
    return ""


def account_key(drive: Any) -> str:
    """账号标识：provider + 凭据指纹。

    没有凭据（纯 OpenList 挂载、走 OpenList 自己的存储）时退回「provider:驱动名」，
    这时一个挂载点就是一个账号，也不会错。
    """

    provider = str(getattr(drive, "provider", "") or "")
    if not provider:
        provider = str(getattr(drive, "key", "") or "")
    secret = credential_of(drive)
    if not secret:
        return f"{provider}:{getattr(drive, 'key', '')}"
    return f"{provider}:{hashlib.sha1(secret.encode('utf-8')).hexdigest()[:8]}"


class Ledger:
    """对账用的记账。**不参与判断**，只在真读时算一次差、写一条日志。"""

    def __init__(self) -> None:
        self.spent = 0   # 上次真读之后转存进去的字节数
        self.released = 0  # 上次真读之后删掉的字节数
        self.transfers = 0
        self.deletes = 0
        self.since = 0.0

    def spend(self, size: int) -> None:
        self.spent += max(int(size or 0), 0)
        self.transfers += 1

    def release(self, size: int) -> None:
        self.released += max(int(size or 0), 0)
        self.deletes += 1

    def estimate(self, base: int | None) -> int | None:
        """按记账推算「现在应该剩多少」：上次读数 − 转存 + 删除。"""

        if base is None:
            return None
        return max(int(base) - self.spent + self.released, 0)

    def reset(self, *, now: float) -> None:
        self.spent = 0
        self.released = 0
        self.transfers = 0
        self.deletes = 0
        self.since = now


class CapacityView:
    """一个挂载点的剩余容量（按需真读，不记账）。"""

    def __init__(
        self,
        openlist: Any,
        mount: str,
        *,
        account: str = "",
        clock: Callable[[], float] = time.time,
        max_age: float = DEFAULT_MAX_AGE,
        official: Callable[[], Any] | None = None,
        probe_openlist: bool = True,
    ):
        self.openlist = openlist
        self.mount = "/" + str(mount or "").strip().strip("/")
        self.account = account
        self._clock = clock
        self.max_age = max_age
        # 官方接口的读数函数（`QuarkClient.capacity` 这种），比 OpenList 快得多
        self.official = official
        # 每次真读顺手问一下 OpenList，只为了把「它滞后多少」记进日志（可以关掉）
        self.probe_openlist = probe_openlist
        self.free_bytes: int | None = None
        self.total = 0
        self.known = True
        self.read_at = 0.0
        self.dirty = True
        self.last_error = ""
        self.ledger = Ledger()
        self.reads = 0

    # ---- 记账（只为对账） --------------------------------------------
    def spend(self, size: int) -> None:
        self.ledger.spend(size)

    def release(self, size: int) -> None:
        self.ledger.release(size)

    # ---- 读数 --------------------------------------------------------
    def mark_dirty(self) -> None:
        """我们动过这块盘：下次要读的时候必须重新问。"""

        self.dirty = True

    def invalidate(self) -> None:
        """把读数作废（用户点刷新、换 OpenList 客户端）：下次一定重读。"""

        self.dirty = True
        self.read_at = 0.0

    def stale(self) -> bool:
        if self.dirty or not self.read_at:
            return True
        return self._clock() - self.read_at >= self.max_age

    async def free(self, *, force: bool = False) -> int | None:
        """剩余字节；`None` = 这块盘报不出容量（驱动不实现 / 隐藏了详情）。"""

        if force or self.stale():
            await self._read()
        # 读数之上再叠一层记账：真读之后我们自己写进去、删掉的部分只有记账知道。
        # 每次真读会把记账清零，所以它只补「两次读数之间」那一小段，不会累积成偏差。
        return self.ledger.estimate(self.free_bytes)

    async def _openlist_capacity(self, *, quiet: bool) -> DriveCapacity | None:
        try:
            return await self.openlist.mount_capacity(self.mount, refresh=True)
        except Exception as exc:
            self.last_error = str(exc)
            if not quiet:
                log.warning("容量读取失败 账号=%s 挂载=%s：%s", self.account, self.mount, exc)
            return None

    async def _read(self) -> None:
        now = self._clock()
        source = ""
        total: int | None = None
        used: int | None = None
        if self.official is not None:
            try:
                total, used = await self.official()
                source = "官方"
            except Exception as exc:
                # 官方接口失败就不再问 OpenList：两家走的是同一批上游接口，多半一起挂，
                # 而 OpenList 还会"成功但返回旧值"。沿用上次读数 + 记账更安全。
                self.last_error = str(exc)
                log.warning(
                    "容量读取失败（官方接口，本次沿用上次读数） 账号=%s 挂载=%s：%s",
                    self.account,
                    self.mount,
                    exc,
                )
                self.dirty = False
                if not self.read_at:
                    self.read_at = now
                return
        probe: DriveCapacity | None = None
        if self.probe_openlist:
            # 顺手问一次 OpenList，只为在日志里记下它滞后多少，不参与判断
            probe = await self._openlist_capacity(quiet=True)
        if used is None:  # 这家没有官方接口（阿里/天翼/移动），只能问 OpenList
            cap = probe if probe is not None else await self._openlist_capacity(quiet=False)
            if cap is None:
                self.dirty = False
                if not self.read_at:
                    self.read_at = now
                return
            source = "OpenList"
            total, used = int(cap.total), int(cap.used)
        self.last_error = ""
        if total and used is not None:
            self.total = int(total)
            self.free_bytes = max(int(total) - int(used), 0)
            self.known = True
        else:
            # 这块盘压根不报容量：记成 None，队列退回「一次一个文件」的探测模式
            self.total = 0
            self.free_bytes = None
            self.known = False
        self._log_diff(probe, source, now)
        self.read_at = now
        self.dirty = False
        self.reads += 1

    def _log_diff(self, probe: DriveCapacity | None, source: str, now: float) -> None:
        """把「这次读数」「OpenList 的读数」「记账推算」并排写进日志。

        三列并排是为了回答一个问题：OpenList 的数到底滞后多久、偏多少。等这条日志证明
        它一直跟不上，就可以把 `probe_openlist` 关掉。
        """

        base = self.free_bytes if self.read_at else None
        guess = self.ledger.estimate(base)
        parts = [f"来源={source}", f"剩余={_size_text(self.free_bytes)}"]
        if probe is not None:
            parts.append(
                f"OpenList剩余={_size_text(int(probe.free) if probe.known else None)}"
            )
        parts.append(f"记账推算={_size_text(guess)}")
        if guess is not None and self.free_bytes is not None:
            diff = self.free_bytes - guess
            pct = (abs(diff) / self.free_bytes * 100.0) if self.free_bytes else 0.0
            parts.append(f"差={_signed(diff)}({pct:.1f}%)")
        parts.append(f"期间转存={_size_text(self.ledger.spent)}/{self.ledger.transfers}次")
        parts.append(f"删除={_size_text(self.ledger.released)}/{self.ledger.deletes}次")
        parts.append(f"间隔={0.0 if not self.ledger.since else now - self.ledger.since:.0f}s")
        log.info("容量对账 账号=%s 挂载=%s %s", self.account, self.mount, " ".join(parts))
        self.ledger.reset(now=now)


def _size_text(size: int | None) -> str:
    if size is None:
        return "未知"
    return f"{gb(size, 2):.2f}GB"


def _signed(size: int) -> str:
    sign = "+" if size >= 0 else "-"
    return f"{sign}{gb(abs(size), 2):.2f}GB"


@dataclass
class AccountState:
    """一个网盘账号：锁、每块挂载点的读数、写退避。"""

    key: str
    provider: str
    mount: str = ""
    drives: tuple[str, ...] = ()
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    views: dict[str, CapacityView] = field(default_factory=dict)
    # 32003 / 403 之后的写退避：这段时间里不要再去 save
    cool_until: float = 0.0
    cool_hits: int = 0
    # 这块盘算得够却还挨 32003：以后一次只转一个文件，不再信数字
    probe_only: bool = False
    # 连续撞了几次 32003：头两次 1 分钟再试，之后拉长到 10 分钟，日志也只记首尾
    quota_hits: int = 0
    # 上一次 save 的时间：同一账号两次 save 至少隔开几秒，踩过 1 秒两连发被 403
    last_save_at: float = 0.0

    def view(self, drive: DriveConf | None = None) -> CapacityView | None:
        if drive is not None and drive.mount in self.views:
            return self.views[drive.mount]
        if self.mount and self.mount in self.views:
            return self.views[self.mount]
        return next(iter(self.views.values()), None)

    def cooling(self, now: float) -> float:
        """还在退避里就返回剩余秒数，否则 0。"""

        return max(self.cool_until - now, 0.0)

    def cool_down(self, now: float, *, seconds: float) -> None:
        self.cool_hits += 1
        self.cool_until = now + seconds

    def clear_cool(self) -> None:
        self.cool_until = 0.0
        self.cool_hits = 0
        self.quota_hits = 0


class Accounts:
    """按账号聚合 `conf.drives`：一账号一把锁、一块盘一份读数。"""

    def __init__(
        self,
        drives: dict[str, DriveConf],
        openlist: Any,
        *,
        clock: Callable[[], float] = time.time,
        max_age: float = DEFAULT_MAX_AGE,
        client_of: Callable[[str], Any] | None = None,
    ):
        self.openlist = openlist
        self._clock = clock
        self.max_age = max_age
        # 按 drive.key 取这家网盘自己的客户端；有 `capacity()` 的就用它读容量
        self.client_of = client_of
        self.by_drive: dict[str, str] = {}
        self.states: dict[str, AccountState] = {}
        self.build(drives)

    def build(self, drives: dict[str, DriveConf]) -> None:
        """（重新）按配置铺账号表。已经有的账号沿用原对象——锁和读数都别丢。"""

        by_drive: dict[str, str] = {}
        grouped: dict[str, list[DriveConf]] = {}
        for key, drive in drives.items():
            account = account_key(drive)
            by_drive[key] = account
            grouped.setdefault(account, []).append(drive)

        states: dict[str, AccountState] = {}
        for account, group in grouped.items():
            state = self.states.get(account) or AccountState(
                key=account, provider=group[0].provider or group[0].key
            )
            state.provider = group[0].provider or group[0].key
            state.drives = tuple(d.key for d in group)
            state.mount = group[0].mount
            views: dict[str, CapacityView] = {}
            for drive in group:
                official = self._official_of(drive)
                view = state.views.get(drive.mount)
                if view is None:
                    view = CapacityView(
                        self.openlist,
                        drive.mount,
                        account=account,
                        clock=self._clock,
                        max_age=self.max_age,
                        official=official,
                    )
                else:
                    # OpenList 客户端可能被热替换过：换成新的，并把读数作废
                    if view.openlist is not self.openlist:
                        view.openlist = self.openlist
                        view.invalidate()
                    view.official = official
                views[drive.mount] = view
            state.views = views
            states[account] = state
        self.by_drive = by_drive
        self.states = states

    def _official_of(self, drive: DriveConf) -> Callable[[], Any] | None:
        """这块盘能不能用官方接口读容量。读不到就返回 None，退回 OpenList。"""

        if self.client_of is None:
            return None
        client = self.client_of(drive.key)
        method = getattr(client, "capacity", None) if client is not None else None
        return method if callable(method) else None

    def state(self, drive_key: str) -> AccountState | None:
        account = self.by_drive.get(drive_key)
        return self.states.get(account) if account else None

    def state_for_drive(self, drive: DriveConf) -> AccountState | None:
        return self.state(drive.key)

    def keys(self) -> Iterable[str]:
        return self.states.keys()
