"""夸克账号的业务外壳：把「挂载路径」翻译成「夸克里的目录」。

夸克只认 fid，而用户只知道 OpenList 的挂载路径（`/薛成韵-夸克网盘/剧集`）。
"从哪一级开始找文件"是本项目的规矩，不是夸克的规矩，所以它不放在协议层
（`api/quark_api.py`）里，而是这一层：

1. 配置里手工填的 `root_fid`（非 0 就是对它）；
2. 账号根目录——挂载指向整个账号时就是这一档，多数人只有这一档；
3. 拿挂载路径的尾巴当路径，逐级缩短去夸克里找目录，覆盖「OpenList 挂的是账号
   里某个子目录」的挂法（如 `/夸克/剧集`）。

第一个真能找到这个文件的起点胜出，结果按挂载路径缓存（挂载改了自然失效，
重建账号时缓存也跟着没）。
"""

from __future__ import annotations

from typing import Any

import httpx

from ..api.quark_api import (
    QuarkClient,
    QuarkError,
    download_headers,
    unescape_quark_name,
)
from ..infra import text


async def borrowed_start(openlist: Any, drive: Any) -> str:
    """直连从哪一级开始找文件：配置里的 root_fid 优先，否则读 OpenList 同挂载存储的起始目录。

    挂载名跟网盘里的目录名常常对不上（`/薛成韵-夸克网盘` 实际指向夸克根下的 `alist共享`），
    照字面找只会找不到；起始目录 id 是 OpenList 自己存着的不含凭据的一份读。
    """

    configured = str(getattr(drive, "root_fid", "") or "0")
    if configured and configured != "0":
        return configured
    mount = str(getattr(drive, "mount", "") or "")
    ask = getattr(openlist, "mount_root_fid", None)
    if ask is None:
        return ""
    try:
        return await ask(mount, driver=("Quark", "QuarkUC"))
    except Exception:
        return ""


class QuarkAccount:
    """一个夸克账号：协议客户端 + 「路径从哪开始找」的判断与缓存。"""

    def __init__(self, key: str, api: QuarkClient):
        self.key = key
        self.api = api
        # OpenList 挂载路径 → (起始目录 fid, 给人看的起点名)；见 resolve()
        self._bases: dict[str, tuple[str, str]] = {}

    @classmethod
    def open(
        cls,
        key: str,
        cookie: str,
        *,
        root_fid: str = "0",
        timeout: float = 20.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> "QuarkAccount":
        return cls(
            key,
            QuarkClient(cookie, root_fid=root_fid, timeout=timeout, transport=transport),
        )

    @property
    def cookie(self) -> str:
        return self.api.cookie

    @property
    def root_fid(self) -> str:
        return self.api.root_fid

    @property
    def home_fid(self) -> str:
        """账号根目录号（夸克是 `0`）——跟阿里云盘那边的同名属性对齐，上层不用分家。"""

        return self.api.root_fid or "0"

    async def aclose(self) -> None:
        await self.api.aclose()

    async def capacity(self) -> tuple[int, int]:
        """(总量, 已用) 字节——官方接口的读数，比 OpenList 的 `mount_details` 快。

        实测：删掉一个副本 1 秒内它就变；OpenList 那边要滞后一分钟以上（2026-12-05）。
        所以容量判断优先问这个，读不到才退回 OpenList（见 `pool/accounts.py`）。
        """

        return await self.api.capacity()

    # ---- 挂载路径 → 起始目录 -----------------------------------------
    async def _find_dir(self, path: str, root_fid: str = "") -> str | None:
        """按名字逐段找目录，返回它的 fid；任一段对不上返回 None。"""

        fid = root_fid or self.root_fid
        for part in [p for p in str(path or "").replace("\\", "/").split("/") if p]:
            found = None
            for item in await self.api.list_dir(fid):
                if bool(item.get("dir")) and unescape_quark_name(str(item.get("file_name") or "")) == part:
                    found = item
                    break
            if found is None:
                return None
            fid = str(found.get("fid") or "")
        return fid

    async def _tail_dir(self, mount: str, root_fid: str = "") -> tuple[str, str] | None:
        """拿挂载路径的尾巴去夸克里找目录（从长到短），找到就返回 (fid, 尾巴)。"""

        parts = [p for p in str(mount or "").split("/") if p]
        for size in range(len(parts), 0, -1):
            tail = "/".join(parts[-size:])
            found = await self._find_dir(tail, root_fid)
            if found:
                return found, tail
        return None

    async def resolve(
        self, rel_path: str, mount: str = "", root_fid: str = ""
    ) -> tuple[str, str]:
        """直连要从哪一级开始找文件：返回 (起始 fid, 给人看的起点名)。

        三档候选见模块说明；第一个真能找到这个文件的起点胜出，并按挂载路径缓存。
        """

        cached = self._bases.get(mount)
        if cached:
            return cached
        parts = [p for p in str(mount or "").split("/") if p]
        candidates: list[tuple[str, str]] = []
        prefer = root_fid or self.root_fid
        if prefer and prefer != "0":
            candidates.append((prefer, "给定的起始目录"))
        candidates.append(("0", "账号根目录"))
        for size in range(len(parts), 0, -1):
            tail = "/".join(parts[-size:])
            base = await self._find_dir(tail, prefer)
            if base:
                candidates.append((base, tail))
        last: Exception | None = None
        for fid, label in candidates:
            try:
                await self.api.find_fid(rel_path, base=fid)
            except QuarkError as exc:
                last = exc
                continue
            self._bases[mount] = (fid, label)
            return fid, label
        raise last or QuarkError(text.quark_not_found(rel_path))

    # ---- 取链 / 体检 --------------------------------------------------
    async def walk_files(
        self, *, max_files: int = 50, depth: int = 4, start: str = "", root_fid: str = ""
    ) -> list[dict[str, Any]]:
        prefer = root_fid or self.root_fid
        root = start or (prefer if prefer and prefer != "0" else "0")
        found: list[dict[str, Any]] = []
        queue: list[tuple[str, str, int]] = [(root, "", 0)]
        while queue and len(found) < max_files:
            fid, prefix, level = queue.pop(0)
            for item in await self.api.list_dir(fid):
                name = unescape_quark_name(str(item.get("file_name") or ""))
                if bool(item.get("dir")):
                    if level + 1 < depth:
                        queue.append((str(item.get("fid") or ""), f"{prefix}{name}/", level + 1))
                    continue
                found.append(
                    {
                        "rel_path": f"{prefix}{name}",
                        "name": name,
                        "size": int(item.get("size") or 0),
                        "fid": str(item.get("fid") or ""),
                    }
                )
                if len(found) >= max_files:
                    break
        return found

    async def acquire(
        self, rel_path: str, mount: str = "", root_fid: str = ""
    ) -> tuple[str, dict[str, str], int]:
        """一次拿全：直链 + 给 aria2 的请求头 + 文件大小。`mount` 用来定起点，见 resolve()。"""

        base, _label = await self.resolve(rel_path, mount, root_fid=root_fid)
        fid, size = await self.api.find_fid(rel_path, base=base)
        url = await self.api.download_url(fid)
        return url, download_headers(self.cookie), size

    async def download(self, fid: str) -> tuple[str, dict[str, str]]:
        """已经知道 fid（比如刚转存完的副本）：只换直链与请求头。"""

        return await self.api.download_url(fid), download_headers(self.cookie)

    async def ping(self, mount: str = "") -> dict[str, Any]:
        """网盘页「测试直连」用：读一次账号根目录，并说出挂载子目录对不对得上。

        这里没有具体文件可以试探，所以不假装知道"取链会从哪一级开始"——
        根目录一定读一次，再看挂载路径的尾巴能否对上夸克里的某个目录。
        """

        items = await self.api.list_dir(self.root_fid)
        files = sum(1 for item in items if not item.get("dir"))
        message = f"能读「账号根目录」：{len(items)} 项（其中 {files} 个文件）"
        base = "账号根目录"
        tail = await self._tail_dir(mount)
        if tail:
            base = tail[1]
            message += f"；挂载对应的子目录「{tail[1]}」也在"
        return {
            "ok": True,
            "level": "green",
            "message": message,
            "files": files,
            "items": len(items),
            "base": base,
        }
