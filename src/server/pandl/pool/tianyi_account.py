from __future__ import annotations

from typing import Any

import httpx

from ..api.tianyi_api import ROOT_ID, TianyiClient, TianyiError, download_headers
from ..infra import text


def _is_dir(item: dict[str, Any]) -> bool:
    return bool(item.get("dir"))


def _name_of(item: dict[str, Any]) -> str:
    return str(item.get("name") or "")


class TianyiAccount:
    def __init__(
        self, key: str, api: TianyiClient, root_fid: str = "0", family_id: str = ""
    ):
        self.key = key
        self.api = api
        self.root_fid = str(root_fid or "0")
        self.family_id = str(family_id or "")
        self._bases: dict[str, tuple[str, str]] = {}

    @classmethod
    def open(
        cls,
        key: str,
        access_token: str,
        refresh_token: str = "",
        *,
        root_fid: str = "0",
        family_id: str = "",
        session_key: str = "",
        session_secret: str = "",
        family_session_key: str = "",
        family_session_secret: str = "",
        timeout: float = 20.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> "TianyiAccount":
        return cls(
            key,
            TianyiClient(
                access_token,
                refresh_token,
                session_key=session_key,
                session_secret=session_secret,
                family_session_key=family_session_key,
                family_session_secret=family_session_secret,
                timeout=timeout,
                transport=transport,
            ),
            root_fid=root_fid,
            family_id=family_id,
        )

    async def aclose(self) -> None:
        await self.api.aclose()

    def _start(self, root_fid: str = "") -> str:
        value = root_fid or self.root_fid
        if value and value != "0":
            return value
        return "" if self.family else ROOT_ID

    @property
    def home_fid(self) -> str:
        """账号根目录编号（和阿里/夸克的同名属性对齐，分享转存落点要用）。"""

        return self._start()

    @property
    def family(self) -> bool:
        """这条挂载是不是家庭云：家庭云走另一套路径，还要带 familyId。"""

        return bool(self.family_id)

    async def capacity(self) -> tuple[int, int]:
        """账号容量：(总, 已用)。个人云和家庭云在同一个接口里，但读的是不同的块。"""

        return await self.api.capacity(family=self.family)

    async def _list(self, folder_id: str) -> list[dict[str, Any]]:
        if self.family:
            return await self.api.list_family(self.family_id, folder_id)
        return await self.api.list_files(folder_id)

    async def _download_url(self, fid: str) -> str:
        if self.family:
            return await self.api.family_download_url(self.family_id, fid)
        return await self.api.download_url(fid)

    async def _find_dir(self, path: str, root_fid: str = "") -> str | None:
        fid = self._start(root_fid)
        for part in [p for p in str(path or "").replace("\\", "/").split("/") if p]:
            found = None
            for item in await self._list(fid):
                if _is_dir(item) and _name_of(item) == part:
                    found = item
                    break
            if found is None:
                return None
            fid = str(found.get("id") or "")
        return fid

    async def _find_file(self, rel_path: str, base: str) -> dict[str, Any] | None:
        parts = [p for p in str(rel_path or "").replace("\\", "/").split("/") if p]
        if not parts:
            return None
        fid = base
        for part in parts[:-1]:
            found = None
            for item in await self._list(fid):
                if _is_dir(item) and _name_of(item) == part:
                    found = item
                    break
            if found is None:
                return None
            fid = str(found.get("id") or "")
        for item in await self._list(fid):
            if not _is_dir(item) and _name_of(item) == parts[-1]:
                return item
        return None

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
        candidates.append((ROOT_ID, "我的文件"))
        for size in range(len(parts), 0, -1):
            tail = "/".join(parts[-size:])
            base = await self._find_dir(tail, root_fid)
            if base:
                candidates.append((base, tail))
        last: Exception | None = None
        for fid, label in candidates:
            try:
                found = await self._find_file(rel_path, fid)
            except TianyiError as exc:
                last = exc
                continue
            if found is not None:
                self._bases[mount] = (fid, label)
                return fid, label
            last = last or TianyiError(text.tianyi_not_found(rel_path))
        raise last or TianyiError(text.tianyi_not_found(rel_path))

    async def walk_files(
        self, *, max_files: int = 50, depth: int = 4, start: str = "", root_fid: str = ""
    ) -> list[dict[str, Any]]:
        root = start or self._start(root_fid)
        found: list[dict[str, Any]] = []
        queue: list[tuple[str, str, int]] = [(root, "", 0)]
        while queue and len(found) < max_files:
            fid, prefix, level = queue.pop(0)
            for item in await self._list(fid):
                name = _name_of(item)
                if _is_dir(item):
                    if level + 1 < depth:
                        queue.append((str(item.get("id") or ""), f"{prefix}{name}/", level + 1))
                    continue
                found.append(
                    {
                        "rel_path": f"{prefix}{name}",
                        "name": name,
                        "size": int(item.get("size") or 0),
                        "fid": str(item.get("id") or ""),
                    }
                )
                if len(found) >= max_files:
                    break
        return found

    async def acquire(
        self, rel_path: str, mount: str = "", root_fid: str = ""
    ) -> tuple[str, dict[str, str], int]:
        base, _label = await self.resolve(rel_path, mount, root_fid)
        found = await self._find_file(rel_path, base)
        if found is None:
            raise TianyiError(text.tianyi_not_found(rel_path))
        url = await self._download_url(str(found.get("id") or ""))
        return url, {}, int(found.get("size") or 0)

    async def download(self, fid: str) -> tuple[str, dict[str, str]]:
        """分享转存出来的副本换直链：天翼的 CDN 认 Referer，跟裸链一起给出去。"""

        return await self._download_url(fid), download_headers()

    async def share_download(
        self, fid: str, share_id: str = "", pwd: str = ""
    ) -> tuple[str, dict[str, str]]:
        """不转存直读分享：分享里的文件号本来就在别人盘里，用自己的会话要链就行。

        `pwd` 只有 139 用得上（它把提取码放在取直链的请求体里），天翼这边收了也不用。
        """

        _ = pwd
        return await self.api.share_download(fid, share_id)

    async def ping(self, mount: str = "", root_fid: str = "") -> dict[str, Any]:
        start = self._start(root_fid)
        items = await self._list(start)
        files = sum(1 for item in items if not _is_dir(item))
        base = "家庭云" if self.family else "我的文件"
        message = f"能读「{base}」：{len(items)} 项（其中 {files} 个文件）"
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


async def borrowed_family(openlist: Any, drive: Any) -> tuple[str, str]:
    """家庭云的家庭编号与根目录：配置里没写就去借 OpenList 那条存储的 addition（只读）。

    返回 `(family_id, root_fid)`；不是家庭云就返回空串，调用方按自家盘处理。
    """

    if drive.family_id:
        return drive.family_id, ""
    try:
        addition = await openlist.mount_addition(
            drive.mount, driver=("189CloudPC", "189Cloud", "189CloudTV")
        )
    except Exception:  # noqa: BLE001 - 借不到就按自家盘处理，不阻断任务
        return "", ""
    if str(addition.get("type") or "").strip().lower() != "family":
        return "", ""
    return (
        str(addition.get("family_id") or "").strip(),
        str(addition.get("root_folder_id") or "").strip(),
    )
