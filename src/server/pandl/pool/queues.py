"""账号队列：一条队列管一个「网盘账号 + 一种方式」，严格 FIFO。

为什么按账号分：清云端、算容量、转存靠的都是账号的凭据与配额，跟哪台机器下载无关；
同一个账号常被好几个任务一起用，各算各的容量就会一起把盘塞爆（2026-12-04 的 32003）。

为什么不按 aria2 分：一台 aria2 只是"下载出口"，同一账号的条目可以发往不同机器
（飞牛、灰机）。闸仍是 **aria2 实例级**的，所以取件时按每台的名额各扣各的——
一台满了就整队等，但不会因为一台满就看不见另一台还有多少空间。

为什么还要分转存/不转存：要转存的一批一次 `save`，不转存的下完直接走直链；
混在一起会让不转存的条目排在转存队列后面等容量，而它其实不需要容量。

每轮一次：清云端（`Worker` 每轮第一步另做）→ 算名额 → 算容量 → 取一批 → 转存 → 提交。

原则：

- **严格 FIFO**：队头装不下、或队头那台 aria2 名额用完，就整队等，不跳到后面挑小的。
- **不记账**：容量只在「我们动过盘 / 过点 / 撞墙 / 用户刷新」时真读一次。
- **装不下不算失败**：条目原地待着，下一轮重新判断，不计 attempts。

真正的搬运活在 `Worker` 里（转存、回查、提交），这里只负责「谁先谁后、一次多少」。
"""

from __future__ import annotations

import logging
from typing import Any

from .accounts import AccountState

log = logging.getLogger("pandl.queue")

KIND_TEXT = {"transfer": "转存队列", "direct": "不转存队列"}


class AccountQueue:
    """一条「账号 + 队列种类」队列。`host` 是调度器，提供搬运能力。"""

    def __init__(self, host: Any, account: AccountState, kind: str):
        self.host = host
        self.account = account
        self.kind = kind

    @property
    def key(self) -> tuple[str, str]:
        return (self.account.key, self.kind)

    @property
    def label(self) -> str:
        return f"{self.account.provider}-{KIND_TEXT.get(self.kind, self.kind)}"

    async def step(self) -> int:
        """这条队列本轮推进一次，返回提交了几条。

        一轮就一件事：按 queue_seq 从队头连着取（跨目录、跨 aria2 都行），
        然后按目录分段转存（夸克的 `save` 只能指定一个目标目录），最后逐条提交下载。
        同一账号两次 `save` 之间留 `SAVE_GAP_SECONDS`（2 秒），踩过「1 秒两连发 → 403」。
        """

        host = self.host
        left = self.account.cooling(host.now())
        if left > 0:
            host.note_wait(self.account, self.kind, reason="quota", seconds=left)
            return 0
        items = host.queue_items(self.account, self.kind)
        if not items:
            host.clear_note(self.account, self.kind)
            return 0
        # 超容量条目（比整盘还大）排在队头时，先让普通条目跑完再回来看它
        if int(items[0].get("overflow") or 0) and host.has_normal_work(self.account, self.kind):
            items = [item for item in items if not int(item.get("overflow") or 0)]
            if not items:
                return 0
        quotas = await host.gate_quotas(items)
        if not any(quotas.values()):
            host.note_wait(
                self.account,
                self.kind,
                reason="gate",
                suite=str(items[0].get("_aria2") or ""),
                entry=str(items[0].get("id") or ""),
            )
            return 0
        batch = await host.pack_round(self.account, self.kind, items, quotas)
        if not batch:
            return 0  # 队头装不下：整队等，下一轮再说（不算失败）；卡在哪由 pack_round 记下
        done = await host.run_round(self.account, batch)
        # 推进了不等于不再等：取件时留下的话（名额用完、装不下）要留到队列真空了再清
        if done and not host.queue_items(self.account, self.kind):
            host.clear_note(self.account, self.kind)
        return done


def queues_for(host: Any) -> list[AccountQueue]:
    """按「队头入队序号」排好所有队列：先提交的先干活。"""

    made: dict[tuple[str, str], AccountQueue] = {}
    for account, kind in host.queue_keys():
        key = (account.key, kind)
        if key in made:
            continue
        made[key] = AccountQueue(host, account, kind)
    return list(made.values())
