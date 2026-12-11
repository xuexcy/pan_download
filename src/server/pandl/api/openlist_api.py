"""OpenList 协议客户端（本项目的网盘底座）。

用到的接口：
- `POST /api/fs/list`：走目录；列根目录时每个挂载点带 `mount_details`（容量）。
- `POST /api/fs/get`：把一个路径换成 `raw_url` + `header`。`raw_url` 可能是驱动的真直链
  （CDN），也可能是 OpenList 自己的 `/d/`（302 一跳）或 `/p/`（它转发字节）——形态由那条
  存储开没开「Web 代理」决定，本项目照用，不改配置。
- `POST /api/fs/remove`：删一个文件或目录（下载完删源 / 清空目录用）。
- `POST /api/fs/get` 也用于 `stat`：判断路径还在不在、是不是目录。

这一层只说协议：不决定要不要删、删到什么程度（上界、空目录、busy 保护都在
`pandl/pipeline.py`），也不改 OpenList 的任何存储配置。
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field
from typing import Any, Iterable
from urllib.parse import quote, urlsplit

import httpx

from ..infra.units import gb


class OpenListError(RuntimeError):
    """OpenList 返回了非 200 的 code，或协议不符。"""

    def __init__(self, message: str, *, code: int = 0, status: int = 0):
        super().__init__(message)
        self.code = code
        self.status = status

    @property
    def reachable(self) -> bool:
        """能连上但业务报错（token 无效、路径不存在）——测试按钮应显示黄灯。"""
        return bool(self.status) and self.status < 500


@dataclass
class DriveCapacity:
    mount: str
    total: int = 0
    used: int = 0
    free: int = 0
    known: bool = False

    @property
    def free_gb(self) -> float:
        return gb(self.free, 2)

    @property
    def total_gb(self) -> float:
        return gb(self.total, 2)


def _capacity_from_details(mount: str, details: dict[str, Any]) -> DriveCapacity:
    """把 `mount_details` 解析成容量。用量和可用一个都没给就当"不知道"，不能当 0。"""

    cap = DriveCapacity(mount=mount)
    total = int(details.get("total_space") or 0)
    used_raw = details.get("used_space")
    free_raw = details.get("free_space")
    if total > 0:
        cap.total = total
    if total > 0 and (used_raw is not None or free_raw is not None):
        if used_raw is None:
            cap.used = max(total - int(free_raw or 0), 0)
        else:
            cap.used = int(used_raw or 0)
        cap.free = int(free_raw or 0) or max(total - cap.used, 0)
        cap.known = True
    return cap


@dataclass
class LinkInfo:
    path: str
    name: str
    size: int
    raw_url: str
    header: dict[str, str] = field(default_factory=dict)
    provider: str = ""
    sign: str = ""  # 私有 OpenList 的 /d/ 代理链要带 ?sign=

    @property
    def host(self) -> str:
        return urlsplit(self.raw_url).netloc


@dataclass
class RemoteFile:
    path: str      # OpenList 绝对路径
    rel_path: str  # 相对任务根目录
    name: str
    size: int


def _join(*parts: str) -> str:
    cleaned = [p.strip("/") for p in parts if p and p.strip("/")]
    return "/" + "/".join(cleaned)


class OpenListClient:
    def __init__(
        self,
        base_url: str,
        token: str,
        timeout: float = 20.0,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ):
        self.base_url = base_url.rstrip("/")
        self._client = httpx.AsyncClient(
            base_url=self.base_url,
            timeout=timeout,
            transport=transport,
            headers={"Authorization": token} if token else {},
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    async def _post(self, path: str, body: dict[str, Any]) -> Any:
        try:
            resp = await self._client.post(path, json=body)
        except httpx.HTTPError as exc:
            raise OpenListError(f"连不上 OpenList（{self.base_url}）：{exc}") from exc
        if resp.status_code == 401:
            raise OpenListError("OpenList 拒绝访问：token 无效或游客被禁用", code=401, status=401)
        if resp.status_code >= 400:
            raise OpenListError(
                f"OpenList 返回 HTTP {resp.status_code}", code=resp.status_code, status=resp.status_code
            )
        try:
            payload = resp.json()
        except ValueError as exc:
            raise OpenListError("OpenList 返回的不是 JSON（地址可能填成了别的服务）") from exc
        code = int(payload.get("code") or 0)
        if code != 200:
            raise OpenListError(
                f"OpenList 报错：{payload.get('message') or '未知'}", code=code, status=code
            )
        return payload.get("data")

    async def storages(self) -> list[dict[str, Any]]:
        try:
            resp = await self._client.get("/api/admin/storage/list")
        except httpx.HTTPError as exc:
            raise OpenListError(f"连不上 OpenList（{self.base_url}）：{exc}") from exc
        if resp.status_code == 401:
            raise OpenListError("OpenList 拒绝访问：token 无效或游客被禁用", code=401, status=401)
        if resp.status_code >= 400:
            raise OpenListError(
                f"OpenList 返回 HTTP {resp.status_code}", code=resp.status_code, status=resp.status_code
            )
        try:
            payload = resp.json()
        except ValueError as exc:
            raise OpenListError("OpenList 返回的不是 JSON（地址可能填成了别的服务）") from exc
        if not isinstance(payload, dict):
            raise OpenListError("OpenList 返回的不是 JSON 对象")
        code = int(payload.get("code") or 0)
        if code != 200:
            raise OpenListError(
                f"OpenList 报错：{payload.get('message') or '未知'}", code=code, status=code
            )
        rows = ((payload.get("data") or {}).get("content")) or []
        for row in rows:
            addition = row.get("addition")
            if isinstance(addition, str):
                try:
                    row["addition"] = json.loads(addition)
                except ValueError:
                    row["addition"] = {}
            elif not isinstance(addition, dict):
                row["addition"] = {}
        return rows

    async def mount_flags(self) -> dict[str, dict[str, Any]]:
        flags: dict[str, dict[str, Any]] = {}
        for row in await self.storages():
            mount = (str(row.get("mount_path") or "").strip().rstrip("/")) or "/"
            flags[mount] = {
                "web_proxy": bool(row.get("web_proxy")),
                "proxy_range": bool(row.get("proxy_range")),
                "driver": str(row.get("driver") or ""),
                "disabled": bool(row.get("disabled")),
            }
        return flags

    async def mount_addition(self, mount: str, *, driver: str | tuple[str, ...] = "") -> dict[str, Any]:
        """OpenList 那条存储的 `addition`（各家驱动自己的参数表，已解析成 dict）。

        只读用途：借它的 `root_folder_id`、`family_id`、`type` 这类"这条挂载到底指向哪"
        的字段，不去改它。
        """

        want = (str(mount or "").strip().rstrip("/")) or "/"
        wanted = {driver.lower()} if isinstance(driver, str) and driver else {
            str(item).lower() for item in (driver if not isinstance(driver, str) else ())
        }
        for row in await self.storages():
            if (str(row.get("mount_path") or "").strip().rstrip("/") or "/") != want:
                continue
            if wanted and str(row.get("driver") or "").lower() not in wanted:
                continue
            addition = row.get("addition") or {}
            return dict(addition) if isinstance(addition, dict) else {}
        return {}

    async def mount_root_fid(self, mount: str, *, driver: str | tuple[str, ...] = "") -> str:
        """OpenList 挂载点对应的网盘目录 fid —— 就是那条存储的 `root_folder_id`。

        挂载名常常**不等于**网盘里的目录名（本机实测：`/薛成韵-夸克网盘` 实际指向夸克根目录下的
        `alist共享`），所以不能拿挂载名的字面去网盘里找目录，只能问存储配置。
        找不到（存储被删、token 不是管理员、老版本没这个字段）返回空串，由调用方兜底。
        """

        want = (str(mount or "").strip().rstrip("/")) or "/"
        # 驱动名只说"这一族"，一家网盘在 OpenList 里常有好几个名字（阿里云盘就叫
        # `Aliyundrive` 和 `AliyundriveOpen` 两种），所以允许给一组。
        wanted = {driver.lower()} if isinstance(driver, str) and driver else {
            str(item).lower() for item in (driver if not isinstance(driver, str) else ())
        }
        for row in await self.storages():
            got = (str(row.get("mount_path") or "").strip().rstrip("/")) or "/"
            if got != want:
                continue
            if wanted and str(row.get("driver") or "").lower() not in wanted:
                continue
            addition = row.get("addition") or {}
            if isinstance(addition, str):
                continue
            fid = str(addition.get("root_folder_id") or "").strip()
            if fid:
                return fid
        return ""

    async def list_dir(self, path: str, *, refresh: bool = False) -> list[dict[str, Any]]:
        data = await self._post(
            "/api/fs/list",
            {"path": path or "/", "password": "", "page": 1, "per_page": 0, "refresh": refresh},
        )
        content = (data or {}).get("content")
        return content or []

    async def stat(self, path: str) -> dict[str, Any]:
        """看一个路径是文件还是目录（网盘页点文件下载时要先分清）。"""
        data = await self._post("/api/fs/get", {"path": path, "password": "", "refresh": True}) or {}
        return {
            "name": str(data.get("name") or path.rstrip("/").rsplit("/", 1)[-1]),
            "is_dir": bool(data.get("is_dir")),
            "size": int(data.get("size") or 0),
            "modified": str(data.get("modified") or ""),
        }

    async def mount_capacities(self, *, refresh: bool = True) -> dict[str, DriveCapacity]:
        """列根目录，把每个挂载点的 mount_details 收集成容量表。

        `refresh=True` 会让 OpenList 重新问一遍每个存储（`fs/list` 的 `refresh` 参数）：
        不带它时拿到的是**上次刷新时的缓存**——在网盘里删了文件、清了回收站，这里还报着旧的占用，
        池按这个数判断容量就会偏。实测夸克：缓存里写着已用 6.1 GB，刷新后 11 MB。

        刷新失败（OpenList 版本老、某个存储挂了）退回不刷新的缓存，至少还有个数；
        `hide_storage_details` 打开时这里全为空——那是部署前提，不是错误。
        """
        items = await self._root_list(refresh)
        result: dict[str, DriveCapacity] = {}
        for item in items:
            name = str(item.get("name") or "")
            details = item.get("mount_details") or {}
            cap = DriveCapacity(mount="/" + name)
            total = int(details.get("total_space") or 0)
            used_raw = details.get("used_space")
            free_raw = details.get("free_space")
            # 有总量、但用量和可用一个都没给：宁可当"不知道"，也不能当"已用 0"——
            # 那会让池以为这块盘是空的（todo 里记着的坑）。总量本身还是真话，先记下。
            if total > 0:
                cap.total = total
            if total > 0 and (used_raw is not None or free_raw is not None):
                if used_raw is None:
                    cap.used = max(total - int(free_raw or 0), 0)   # 只给可用时倒推
                else:
                    cap.used = int(used_raw or 0)
                cap.free = int(free_raw or 0) or max(total - cap.used, 0)
                cap.known = True
            result["/" + name] = cap
        return result

    async def mount_capacity(self, mount: str, *, refresh: bool = True) -> DriveCapacity:
        """只问**一个**挂载点的容量（`fs/get` 响应里的 `mount_details`）。

        比 `mount_capacities()` 便宜：不去惊动别的存储。实测本机夸克盘 29-36 ms；
        查不到时（驱动不实现 GetDetails、或开了 `hide_storage_details`）`known=False`。
        """

        path = "/" + str(mount or "").strip().strip("/")
        try:
            data = await self._post("/api/fs/get", {"path": path, "password": "", "refresh": refresh})
        except OpenListError:
            if not refresh:
                raise
            data = await self._post("/api/fs/get", {"path": path, "password": ""})
        cap = _capacity_from_details(path, (data or {}).get("mount_details") or {})
        if not cap.total and not cap.known and refresh:
            # 老版本 OpenList 的 fs/get 不带 mount_details：退回列根目录的老路
            caps = await self.mount_capacities(refresh=refresh)
            return caps.get(path, cap)
        return cap

    async def _root_list(self, refresh: bool) -> list[dict[str, Any]]:
        """根目录列表；要刷新就真刷新，刷不动就退回缓存。"""
        try:
            return await self.list_dir("/", refresh=refresh)
        except OpenListError:
            if not refresh:
                raise
            return await self.list_dir("/", refresh=False)

    async def remove(self, path: str) -> None:
        """删掉网盘里的一个文件（或目录）。走存储驱动，多数网盘是进回收站。

        只删「这一条」，不递归、不猜：路径拆成 dir + name，交给 OpenList 的 fs/remove。
        失败会抛 OpenListError，调用方（pipeline）把它记在条目的 cloud_state 上。
        """

        clean = "/" + str(path or "").strip().strip("/")
        parent, _, name = clean.rpartition("/")
        if not name:
            raise OpenListError("要删的路径不对（拿不到文件名）")
        await self._post("/api/fs/remove", {"dir": parent or "/", "names": [name]})

    async def get_link(self, path: str, *, refresh: bool = False) -> LinkInfo:
        body: dict[str, Any] = {"path": path, "password": ""}
        if refresh:
            body["refresh"] = True
        data = await self._post("/api/fs/get", body) or {}
        raw_url = str(data.get("raw_url") or "")
        if not raw_url:
            raise OpenListError(f"拿不到直链：{path}（驱动没有返回 raw_url）")
        header = {str(k): str(v) for k, v in (data.get("header") or {}).items() if v}
        return LinkInfo(
            path=path,
            name=str(data.get("name") or path.rsplit("/", 1)[-1]),
            size=int(data.get("size") or 0),
            raw_url=raw_url,
            header=header,
            provider=str(data.get("provider") or ""),
            sign=str(data.get("sign") or ""),
        )

    def d_link(self, path: str, sign: str) -> str:
        """OpenList 网页端点「发送到 aria2」时交给 aria2 的就是这条地址。

        形状照它的前端 `getLinkByDirAndObj(..., "direct", ..., encodeAll=true)`：
        `{api}/d/<逐段 encodeURIComponent 的路径>?sign=<原样>`。两边逐字一致，出问题
        能对上账；`/d/` 是它统一的下载入口，存储开了 Web 代理时它自己转发，没开就 302。
        """

        return f"{self.base_url}/d/{self.encode_path(path)}?sign={sign}"

    @staticmethod
    def encode_path(path: str) -> str:
        """按 `encodeURIComponent` 的口径逐段编码（它对 `!*'()` 不编码，quote 会）。"""

        clean = str(path or "").strip("/")
        return "/".join(quote(part, safe="!*'()") for part in clean.split("/") if part)

    async def check_d_link(self, url: str) -> bool:
        """探一下这条 `/d/` 地址现在还能不能用：200/206 或 3xx 算能用。

        OpenList 升级后若改了这条路由的形状，这里会先失败，调用方退回它给的 `raw_url`。
        """

        try:
            resp = await self._client.get(
                url, headers={"Range": "bytes=0-0"}, follow_redirects=False
            )
        except httpx.HTTPError:
            return False
        return 200 <= resp.status_code < 400

    async def walk(self, mount: str, subpath: str = "", *, recursive: bool = True,
                   max_files: int = 5000) -> list[RemoteFile]:
        """递归列出 mount 下（或 mount/subpath 下）的所有文件。"""
        root = _join(mount, subpath)
        files: list[RemoteFile] = []
        queue: list[tuple[str, str]] = [(root, "")]  # (绝对路径, 相对路径)
        while queue and len(files) < max_files:
            current, rel = queue.pop(0)
            for item in await self.list_dir(current):
                name = str(item.get("name") or "")
                if not name:
                    continue
                item_rel = f"{rel}/{name}" if rel else name
                if item.get("is_dir"):
                    if recursive:
                        queue.append((_join(current, name), item_rel))
                    continue
                files.append(
                    RemoteFile(
                        path=_join(current, name),
                        rel_path=item_rel,
                        name=name,
                        size=int(item.get("size") or 0),
                    )
                )
                if len(files) >= max_files:
                    break
        return files

    async def probe(self) -> dict[str, Any]:
        """给设置页的测试按钮用：能连上且 token 有效才算绿灯。"""
        mounts = await self.mount_capacities()
        return {"mounts": {k: v.total_gb for k, v in mounts.items()}, "count": len(mounts)}


async def gather_capacities(client: OpenListClient, mounts: Iterable[str]) -> dict[str, DriveCapacity]:
    caps = await client.mount_capacities()
    return {m: caps.get(m, DriveCapacity(mount=m)) for m in mounts}


__all__ = [
    "DriveCapacity", "LinkInfo", "OpenListClient", "OpenListError", "RemoteFile",
    "gather_capacities", "asyncio",
]
