"""aria2 JSON-RPC 客户端。

只包下载池需要的那几个方法。`add_uri` 只交代「下哪个、下到哪」：
- `dir` / `out`：落在哪、叫什么；
- `header`：从驱动那里拿到的 Cookie / Referer / User-Agent，原样转交；
- `continue`：`true` 让 aria2 认领已有的 `.aria2` 控制文件，失败重提是续传而不是重下。

**不传 `split` / `max-connection-per-server` / `min-split-size`**：这些是远端 aria2 的调优参数，
归它的配置文件管。曾经在这里写死 4 条连接，把宿主的 128 条压回 4 条，而夸克是按连接限速的
（单连接 ~40 kB/s），8GB 的任务就卡在 160 kB/s 下不来。详见 docs/gotchas.md「夸克直链」。

**对 aria2 只写三件事：`addUri`（下哪个、下到哪）、`forcePause`（暂停）、`unpause`（继续）；
其余全是读**（`tellStatus` / `tellActive` / `tellWaiting` / `tellStopped` / `getGlobalStat` /
`getGlobalOption`）。
没有 `forceRemove`、没有 `removeDownloadResult`、没有 `changeOption`：任务和记录都留在 aria2 里，
用户打开 AriaNg 还能看见这条下到哪儿了。删任务、删行都只按暂停——留痕，不抹账。
"""

from __future__ import annotations

import itertools
from typing import Any

import httpx


class Aria2Error(RuntimeError):
    """JSON-RPC 层错误（含业务错误码）。"""

    def __init__(self, message: str, *, code: int = 0, transient: bool = False):
        super().__init__(message)
        self.code = code
        self.transient = transient

    @property
    def permanent(self) -> bool:
        # 16=目录不可写、18=建子目录失败，改配置才行，重试没意义
        return self.code in (16, 18)


class Aria2Client:
    def __init__(
        self,
        rpc_url: str,
        secret: str = "",
        timeout: float = 15.0,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ):
        self.rpc_url = rpc_url
        self._client = httpx.AsyncClient(timeout=timeout, transport=transport)
        self._prefix = f"token:{secret}" if secret else ""
        self._ids = itertools.count(1)

    async def aclose(self) -> None:
        await self._client.aclose()

    async def call(self, method: str, params: list[Any] | None = None) -> Any:
        payload = {
            "jsonrpc": "2.0",
            "id": str(next(self._ids)),
            "method": method,
            "params": ([self._prefix] if self._prefix else []) + list(params or []),
        }
        try:
            resp = await self._client.post(self.rpc_url, json=payload)
        except httpx.HTTPError as exc:
            raise Aria2Error(f"连不上 aria2（{self.rpc_url}）：{exc}", transient=True) from exc
        # aria2 的 JSON-RPC 错误也是 HTTP 400 + JSON body，先把 body 读出来再判状态码，
        # 否则 "GID is not found" 这种有用信息会被 "HTTP 400" 盖掉。
        try:
            data = resp.json()
        except ValueError:
            data = None
        if isinstance(data, dict) and data.get("error"):
            err = data["error"] or {}
            raise Aria2Error(str(err.get("message") or "aria2 调用失败"), code=int(err.get("code") or 0))
        if resp.status_code >= 400 or not isinstance(data, dict):
            raise Aria2Error(
                f"aria2 返回 HTTP {resp.status_code}（地址是否漏了 /jsonrpc？）"
            )
        return data.get("result")

    async def version(self) -> dict[str, Any]:
        return await self.call("aria2.getVersion") or {}

    async def add_uri(
        self,
        url: str,
        *,
        dir: str = "",
        out: str = "",
        header: dict[str, str] | None = None,
        extra: dict[str, Any] | None = None,
    ) -> str:
        # 只有「下哪个、下到哪」+ 续传：分片、连接数一律交给远端 aria2 的配置
        options: dict[str, str] = {"continue": "true"}
        if dir:
            options["dir"] = dir
        if out:
            options["out"] = out
        if header:
            # aria2 只接受 "Name: value" 字符串数组，传 dict 会被静默忽略
            options["header"] = [f"{k}: {v}" for k, v in header.items()]
        options.update({k: str(v) for k, v in (extra or {}).items()})
        gid = await self.call("aria2.addUri", [[url], {k: (v if isinstance(v, list) else str(v)) for k, v in options.items()}])
        return str(gid)

    async def tell_status(self, gid: str, keys: list[str] | None = None) -> dict[str, Any] | None:
        params: list[Any] = [gid]
        if keys:
            params.append(keys)
        try:
            return await self.call("aria2.tellStatus", params) or {}
        except Aria2Error as exc:
            if "not found" in str(exc).lower():
                return None
            raise

    async def pause(self, gid: str) -> Any:
        return await self.call("aria2.forcePause", [gid])

    async def unpause(self, gid: str) -> Any:
        return await self.call("aria2.unpause", [gid])

    async def tell_active(self) -> list[dict[str, Any]]:
        return await self.call("aria2.tellActive") or []

    async def tell_waiting(self, offset: int = 0, num: int = 100) -> list[dict[str, Any]]:
        return await self.call("aria2.tellWaiting", [offset, num]) or []

    async def tell_stopped(self, offset: int = 0, num: int = 50) -> list[dict[str, Any]]:
        return await self.call("aria2.tellStopped", [offset, num]) or []

    async def global_stat(self) -> dict[str, Any]:
        return await self.call("aria2.getGlobalStat") or {}

    async def global_option(self) -> dict[str, Any]:
        """远端 aria2 的全局选项。其中 `dir` 是它自己的下载目录。

        套件里没填「下载目录」时用它兜底：先问出对方的 `dir`，再拼上任务名发绝对路径，
        和 OpenList 网页端「发送到 Aria2」一个做法。相对路径不能发——aria2 按进程 cwd
        解析它，容器里就是 `/`，建不出来就报 error 18。详见 docs/gotchas.md。
        """
        return await self.call("aria2.getGlobalOption") or {}


def status_progress(task: dict[str, Any] | None) -> tuple[int, int]:
    """返回 (已完成字节, 总字节)。aria2 里都是字符串。"""
    if not task:
        return (0, 0)
    try:
        return (int(task.get("completedLength") or 0), int(task.get("totalLength") or 0))
    except (TypeError, ValueError):
        return (0, 0)


__all__ = ["Aria2Client", "Aria2Error", "status_progress"]
