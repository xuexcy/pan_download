from __future__ import annotations

import json
from typing import Any

import httpx

from ..api.yiyun_api import ROOT_ID, YiyunClient, YiyunError

_EMPTY_FIDS = {"", "0", "-11", "root"}


def _is_dir(item: dict[str, Any]) -> bool:
    return bool(item.get("dir"))


def _name_of(item: dict[str, Any]) -> str:
    return str(item.get("name") or "")


class YiyunAccount:
    def __init__(self, key: str, api: YiyunClient, root_fid: str = ""):
        self.key = key
        self.api = api
        self.root_fid = str(root_fid or "")
        self._bases: dict[str, tuple[str, str]] = {}

    @classmethod
    def open(
        cls,
        key: str,
        authorization: str,
        *,
        root_fid: str = "",
        timeout: float = 20.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> "YiyunAccount":
        return cls(key, YiyunClient(authorization, timeout=timeout, transport=transport), root_fid=root_fid)

    @property
    def authorization(self) -> str:
        return self.api.authorization

    @property
    def account(self) -> str:
        return self.api.account

    @property
    def home_fid(self) -> str:
        """账号根目录。分享转存找落点时，pipeline 拿它当「账号根」的兜底。"""

        return self._start()

    async def capacity(self) -> tuple[int, int]:
        """账号容量：(总, 已用)。移动有官方接口，读出来是 MB，客户端已换算成字节。"""

        return await self.api.capacity()

    async def aclose(self) -> None:
        await self.api.aclose()

    def _start(self, root_fid: str = "") -> str:
        for value in (root_fid, self.root_fid):
            text = str(value or "").strip()
            if text and text not in _EMPTY_FIDS:
                return text
        return ROOT_ID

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
            fid = str(found.get("fid") or "")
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
        start = str(root_fid or "").strip()
        if start and start not in _EMPTY_FIDS:
            candidates.append((start, "配置里的起始目录"))
        candidates.append((ROOT_ID, "我的云盘"))
        for size in range(len(parts), 0, -1):
            tail = "/".join(parts[-size:])
            base = await self._find_dir(tail, root_fid)
            if base:
                candidates.append((base, tail))
        last: Exception | None = None
        for fid, label in candidates:
            try:
                await self.api.find_fid(rel_path, base=fid)
            except YiyunError as exc:
                last = exc
                continue
            self._bases[mount] = (fid, label)
            return fid, label
        raise last or YiyunError(f"移动云盘上找不到：{rel_path}")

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
        base, _label = await self.resolve(rel_path, mount, root_fid)
        fid, size = await self.api.find_fid(rel_path, base=base)
        url, headers = await self.api.download_url(fid)
        return url, headers, size

    async def download(self, fid: str) -> tuple[str, dict[str, str]]:
        return await self.api.download_url(fid)

    async def share_download(
        self, fid: str, share_id: str = "", pwd: str = ""
    ) -> tuple[str, dict[str, str]]:
        """不转存直读分享：分享里的文件在别人盘里，用自己的账号直接要链（B5）。

        `pwd` 是分享提取码：139 取直链时要一起提交，进程重启后内存里那份缓存就没了，
        由 pipeline 从任务上带过来。
        """

        return await self.api.share_download(fid, share_id, pwd)

    async def ping(self, mount: str = "", root_fid: str = "") -> dict[str, Any]:
        start = self._start(root_fid)
        items = await self.api.list_dir(start)
        files = sum(1 for item in items if not _is_dir(item))
        message = f"能读「我的云盘」：{len(items)} 项（其中 {files} 个文件）"
        base = "我的云盘"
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
    configured = str(getattr(drive, "root_fid", "") or "").strip()
    if configured and configured not in _EMPTY_FIDS:
        return configured
    mount = str(getattr(drive, "mount", "") or "")
    finder = getattr(openlist, "mount_root_fid", None)
    if finder is not None:
        try:
            found = await finder(mount, driver=("139Yun", "139yun", "Yun139"))
        except Exception:
            found = ""
        if found:
            return str(found)
    try:
        rows = await openlist.storages()
    except Exception:
        return ""
    for row in rows:
        if str(row.get("mount_path") or "").rstrip("/") != mount.rstrip("/"):
            continue
        addition = row.get("addition")
        if isinstance(addition, str):
            try:
                addition = json.loads(addition)
            except ValueError:
                addition = {}
        return str((addition or {}).get("root_folder_id") or "")
    return ""
