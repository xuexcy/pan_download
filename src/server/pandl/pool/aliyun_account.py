"""阿里云盘账号的业务外壳：把「挂载路径」翻译成「阿里云盘里的目录」。

阿里云盘的文件接口只认 file_id（根目录是 `root`），而用户只知道 OpenList 的挂载
路径（`/薛成韵-阿里云盘/剧集`）。"从哪一级开始找文件"是本项目的规矩，不是阿里云盘
的规矩，所以它不放在协议层（`api/aliyun_api.py`）里：

1. 配置里手工填的 `root_fid`（非 0 就是对它）；
2. 账号根目录——挂载指向整个账号时就是这一档；
3. 拿挂载路径的尾巴当路径，逐级缩短去阿里云盘里找目录，覆盖「OpenList 挂的是账号
   里某个子目录」的挂法。

第一个真能找到这个文件的起点胜出，结果按挂载路径缓存。
"""

from __future__ import annotations

import json
from typing import Any

import httpx

from ..api.aliyun_api import (
    ROOT_FID,
    AliyunClient,
    AliyunError,
    download_headers,
)
from ..infra import text


def _is_dir(item: dict[str, Any]) -> bool:
    return str(item.get("type") or "") == "folder"


def _name_of(item: dict[str, Any]) -> str:
    return str(item.get("name") or "")


class AliyunAccount:
    """一个阿里云盘账号：协议客户端 + 「路径从哪开始找」的判断与缓存。"""

    def __init__(self, key: str, api: AliyunClient, root_fid: str = "0"):
        self.key = key
        self.api = api
        self.root_fid = str(root_fid or "0")
        self._bases: dict[str, tuple[str, str]] = {}

    @classmethod
    def open(
        cls,
        key: str,
        refresh_token: str,
        *,
        root_fid: str = "0",
        access_token: str = "",
        timeout: float = 20.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> "AliyunAccount":
        return cls(
            key,
            AliyunClient(
                refresh_token,
                access_token=access_token,
                timeout=timeout,
                transport=transport,
            ),
            root_fid=root_fid,
        )

    @property
    def refresh_token(self) -> str:
        return self.api.refresh_token

    @property
    def home_fid(self) -> str:
        """账号根目录号：阿里云盘的根是 `root`，不是夸克那种 `0`。"""

        return self._start()

    async def capacity(self) -> tuple[int, int]:
        """账号容量：(总, 已用)。阿里有官方接口，不必绕 OpenList。"""

        return await self.api.capacity()

    async def aclose(self) -> None:
        await self.api.aclose()

    def _start(self, root_fid: str = "") -> str:
        value = root_fid or self.root_fid
        return value if value and value != "0" else ROOT_FID

    async def _find_dir(self, path: str, root_fid: str = "") -> str | None:
        fid = self._start(root_fid)
        for part in [p for p in str(path or "").replace("\\", "/").split("/") if p]:
            found = None
            for item in await self.api.list_dir(fid):
                if _is_dir(item) and _name_of(item) == part:
                    found = item
                    break
            if found is None:
                return None
            fid = str(found.get("file_id") or "")
        return fid

    async def _tail_dir(self, mount: str, root_fid: str = "") -> tuple[str, str] | None:
        parts = [p for p in str(mount or "").split("/") if p]
        for size in range(len(parts), 0, -1):
            tail = "/".join(parts[-size:])
            found = await self._find_dir(tail, root_fid)
            if found:
                return found, tail
        return None

    async def resolve(self, rel_path: str, mount: str = "", root_fid: str = "") -> tuple[str, str]:
        cached = self._bases.get(mount)
        if cached:
            return cached
        parts = [p for p in str(mount or "").split("/") if p]
        candidates: list[tuple[str, str]] = []
        if root_fid and root_fid != "0":
            candidates.append((root_fid, "配置里的起始目录"))
        candidates.append((ROOT_FID, "账号根目录"))
        for size in range(len(parts), 0, -1):
            tail = "/".join(parts[-size:])
            base = await self._find_dir(tail, root_fid)
            if base:
                candidates.append((base, tail))
        last: Exception | None = None
        for fid, label in candidates:
            try:
                await self.api.find_fid(rel_path, base=fid)
            except AliyunError as exc:
                last = exc
                continue
            self._bases[mount] = (fid, label)
            return fid, label
        raise last or AliyunError(text.aliyun_not_found(rel_path))

    async def walk_files(
        self, *, max_files: int = 50, depth: int = 4, start: str = "", root_fid: str = ""
    ) -> list[dict[str, Any]]:
        root = start or self._start(root_fid)
        found: list[dict[str, Any]] = []
        queue: list[tuple[str, str, int]] = [(root, "", 0)]
        while queue and len(found) < max_files:
            fid, prefix, level = queue.pop(0)
            for item in await self.api.list_dir(fid):
                name = _name_of(item)
                if _is_dir(item):
                    if level + 1 < depth:
                        queue.append((str(item.get("file_id") or ""), f"{prefix}{name}/", level + 1))
                    continue
                found.append(
                    {
                        "rel_path": f"{prefix}{name}",
                        "name": name,
                        "size": int(item.get("size") or 0),
                        "fid": str(item.get("file_id") or ""),
                    }
                )
                if len(found) >= max_files:
                    break
        return found

    async def acquire(
        self, rel_path: str, mount: str = "", root_fid: str = ""
    ) -> tuple[str, dict[str, str], int]:
        base, _label = await self.resolve(rel_path, mount, root_fid)
        fid, size = await self.api.find_fid(rel_path, base=base)
        url = await self.api.download_url(fid)
        return url, download_headers(), size

    async def download(self, fid: str) -> tuple[str, dict[str, str]]:
        return await self.api.download_url(fid), download_headers()

    async def ping(self, mount: str = "", root_fid: str = "") -> dict[str, Any]:
        start = self._start(root_fid)
        items = await self.api.list_dir(start)
        files = sum(1 for item in items if not _is_dir(item))
        message = f"能读「账号根目录」：{len(items)} 项（其中 {files} 个文件）"
        base = "账号根目录"
        tail = await self._tail_dir(mount, root_fid)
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


async def borrowed_start(openlist: Any, drive: Any) -> str:
    """直连该从哪个目录开始找：配置里的 root_fid 优先，否则读 OpenList 同挂载存储的起始目录。

    OpenList 里的挂载大多指向账号里的某个子目录（比如「alist共享」），而挂载路径是我们
    给它起的名字，跟账号里的目录名对不上。起始目录 id 是 OpenList 自己存着的、不含任何
    凭据，拿来只用一次读，能省掉「同一个文件在两边路径不同」的麻烦。
    """

    configured = str(getattr(drive, "root_fid", "") or "0")
    if configured and configured != "0":
        return configured
    mount = str(getattr(drive, "mount", "") or "").rstrip("/")
    try:
        rows = await openlist.storages()
    except Exception:
        return ""
    for row in rows or []:
        if str(row.get("mount_path") or "").rstrip("/") != mount:
            continue
        addition = row.get("addition")
        if isinstance(addition, str):
            try:
                addition = json.loads(addition)
            except ValueError:
                addition = {}
        return str((addition or {}).get("root_folder_id") or "")
    return ""
