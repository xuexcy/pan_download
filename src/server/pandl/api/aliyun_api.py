from __future__ import annotations

import asyncio
import time
from typing import Any

import httpx

API_BASE = "https://api.aliyundrive.com"
API_BASE_FALLBACK = "https://openapi.aliyundrive.com"
TOKEN_URL = "https://auth.aliyundrive.com/v2/account/token"

REFERER = "https://www.aliyundrive.com/"
UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)

PAGE_SIZE = 100
MAX_PAGES = 200
ROOT_FID = "root"
EXPIRY_MARGIN = 120.0


class AliyunError(RuntimeError):
    def __init__(self, message: str, *, code: str = "", status: int = 0):
        super().__init__(message)
        self.code = code
        self.status = status

    @property
    def reachable(self) -> bool:
        return bool(self.code or self.status)


class AliyunNoLink(AliyunError):
    """接口通了，但这个文件不给直链（视频、超大文件常见）。"""


class AliyunAuthError(AliyunError):
    pass


def download_headers() -> dict[str, str]:
    return {"Referer": REFERER, "User-Agent": UA}


def _brief(payload: Any, limit: int = 300) -> str:
    text = str(payload or "").strip()
    return text[:limit] + ("…" if len(text) > limit else "")


def _ok(data: dict[str, Any]) -> bool:
    code = str(data.get("code") or "").strip()
    return code in ("", "0", "Success")


class AliyunClient:
    def __init__(
        self,
        refresh_token: str,
        *,
        access_token: str = "",
        base_url: str = API_BASE,
        token_url: str = TOKEN_URL,
        timeout: float = 20.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ):
        self.refresh_token = refresh_token.strip()
        self.access_token = access_token.strip()
        self.base_url = base_url.rstrip("/")
        self.token_url = token_url
        self._expires_at = 0.0
        self._drive_id = ""
        self._client = httpx.AsyncClient(
            timeout=timeout,
            transport=transport,
            follow_redirects=True,
            headers={
                "User-Agent": UA,
                "Referer": REFERER,
                "Origin": "https://www.aliyundrive.com",
                "Content-Type": "application/json",
                "Accept": "application/json, text/plain, */*",
                "x-canary": "client=web,app=adrive,version=v5.0.0",
            },
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    async def _refresh(self) -> str:
        if not self.refresh_token:
            raise AliyunAuthError("没有 refresh_token：网盘页的齿轮里扫码登录，或自己贴一条")
        try:
            response = await self._client.post(
                self.token_url,
                json={"grant_type": "refresh_token", "refresh_token": self.refresh_token},
            )
        except httpx.HTTPError as exc:
            raise AliyunError(f"连不上阿里云盘：{exc}") from exc
        try:
            data = response.json()
        except ValueError as exc:
            raise AliyunError(f"阿里云盘返回的不是 JSON（HTTP {response.status_code}）") from exc
        token = str(data.get("access_token") or "")
        if response.status_code >= 400 or not token:
            message = str(data.get("message") or data.get("code") or _brief(data))
            code = str(data.get("code") or "")
            if response.status_code in (400, 401, 403) or "refresh" in code.lower() or "token" in code.lower():
                raise AliyunAuthError(
                    f"refresh_token 用不了（{message}）：重新扫码登录一次，或贴一条新的",
                    code=code,
                    status=response.status_code,
                )
            raise AliyunError(
                f"换 access_token 失败：{message}", code=code, status=response.status_code
            )
        self.access_token = token
        fresh = str(data.get("refresh_token") or "")
        if fresh:
            self.refresh_token = fresh
        expires_in = float(data.get("expires_in") or 7200)
        self._expires_at = time.time() + max(60.0, expires_in - EXPIRY_MARGIN)
        return token

    async def _bearer(self) -> str:
        if self.access_token and time.time() < self._expires_at:
            return self.access_token
        return await self._refresh()

    async def _request(
        self,
        method: str,
        path: str,
        *,
        body: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
        base: str | None = None,
        share_token: str = "",
        retry_auth: bool = True,
    ) -> Any:
        token = await self._bearer()
        url = f"{base or self.base_url}{path}"
        headers = {"Authorization": f"Bearer {token}"}
        if share_token:
            headers["x-share-token"] = share_token
        try:
            response = await self._client.request(method, url, params=params, json=body, headers=headers)
        except httpx.HTTPError as exc:
            raise AliyunError(f"连不上阿里云盘：{exc}") from exc
        if not response.content.strip():
            # 回收站这类接口成功了什么都不回（204/202 空 body）：不算 JSON 错误
            if response.status_code >= 400:
                raise AliyunError(
                    f"阿里云盘报错：HTTP {response.status_code}", status=response.status_code
                )
            return {}
        try:
            data = response.json()
        except ValueError as exc:
            raise AliyunError(
                f"阿里云盘返回的不是 JSON（HTTP {response.status_code}）：{_brief(response.text)}"
            ) from exc
        if response.status_code in (401, 403) and retry_auth and not share_token:
            self.access_token = ""
            self._expires_at = 0.0
            await self._refresh()
            return await self._request(
                method, path, body=body, params=params, base=base, retry_auth=False
            )
        if response.status_code >= 400 or not _ok(data or {}):
            code = str((data or {}).get("code") or "")
            message = str((data or {}).get("message") or _brief(data))
            lowered = f"{code} {message}".lower()
            if any(word in lowered for word in ("token", "登录", "unauthorized", "not login")):
                raise AliyunAuthError(
                    f"access_token 失效（{message}）：重新扫码登录一次",
                    code=code,
                    status=response.status_code,
                )
            raise AliyunError(
                f"阿里云盘报错：{message}", code=code, status=response.status_code
            )
        return data

    async def drive_id(self) -> str:
        if self._drive_id:
            return self._drive_id
        data = await self._request("POST", "/v2/user/get", body={})
        found = str((data or {}).get("default_drive_id") or "")
        if not found:
            raise AliyunError("阿里云盘没有返回 default_drive_id")
        self._drive_id = found
        return found

    async def capacity(self) -> tuple[int, int]:
        """账号容量：(总, 已用)，单位字节。

        `POST /adrive/v1/user/driveCapacityDetails`——注意是 `v1`，不是 `v1.0`
        （`v1.0` 那条路 404）。官方网页的「容量管理」用同一个接口，回
        `drive_total_size` 与 `drive_used_size`，都是字节；同一个响应里还有
        `backup_drive_used_size`、`resource_drive_used_size` 等分项，别拿来当总量。
        """

        data = await self._request("POST", "/adrive/v1/user/driveCapacityDetails", body={})
        total = int((data or {}).get("drive_total_size") or 0)
        used = int((data or {}).get("drive_used_size") or 0)
        if total <= 0:
            raise AliyunError("阿里云盘没有返回容量（drive_total_size 是空的）")
        return total, used

    async def list_dir(self, fid: str = ROOT_FID) -> list[dict[str, Any]]:
        drive = await self.drive_id()
        items: list[dict[str, Any]] = []
        marker = ""
        for _ in range(MAX_PAGES):
            body = {
                "drive_id": drive,
                "parent_file_id": fid or ROOT_FID,
                "limit": PAGE_SIZE,
                "order_by": "name",
                "order_direction": "ASC",
                "image_thumbnail_process": "image/resize,w_160/format,jpeg",
                "image_url_process": "image/resize,w_1920/format,jpeg",
                "video_thumbnail_process": "video/snapshot,t_1000,f_jpg,ar_auto,w_300",
            }
            if marker:
                body["marker"] = marker
            data = await self._request("POST", "/adrive/v3/file/list", body=body)
            chunk = list((data or {}).get("items") or [])
            items.extend(chunk)
            marker = str((data or {}).get("next_marker") or "")
            if not marker or len(chunk) < PAGE_SIZE:
                break
        return items

    async def find_fid(self, rel_path: str, base: str = ROOT_FID) -> tuple[str, int]:
        fid = base or ROOT_FID
        size = 0
        parts = [p for p in str(rel_path or "").replace("\\", "/").split("/") if p]
        for index, part in enumerate(parts):
            found = None
            for item in await self.list_dir(fid):
                if str(item.get("name") or "") == part:
                    found = item
                    break
            if found is None:
                raise AliyunError(f"阿里云盘上找不到：{'/'.join(parts[: index + 1])}")
            kind = str(found.get("type") or "")
            fid = str(found.get("file_id") or "")
            size = int(found.get("size") or 0)
            if kind != "folder" and index + 1 < len(parts):
                raise AliyunError(f"阿里云盘上「{'/'.join(parts[: index + 1])}」不是目录")
        return fid, size

    # ---- 分享：取票 / 列目录 / 转存 / 删副本 ---------------------------
    # 分享里的文件不能直接取直链（`share_link` 权限组一律 403，老接口已经 410 下线，
    # 详见 docs/pan_progress/aliyun.md 的「B5 实测记录」），能走通的只有一条路：把分享里的
    # 文件 copy 一份到自己盘里，副本才是自己的文件，才有普通直链可取。所以这几个方法
    # 的签名跟夸克那套（api/quark_api.py）保持一样，上层的转存流程两家共用。
    async def share_token(self, share_id: str, pwd: str = "") -> str:
        data = await self._request(
            "POST",
            "/v2/share_link/get_share_token",
            body={"share_id": share_id, "share_pwd": pwd or ""},
        )
        token = str((data or {}).get("share_token") or "")
        if not token:
            raise AliyunError("这个分享没换到 share_token：链接失效、或者提取码不对")
        return token

    async def share_list(
        self, share_id: str, stoken: str, parent_fid: str = ROOT_FID
    ) -> list[dict[str, Any]]:
        """列分享里某一层（`root` 是分享根）。分页走 marker。

        `list_by_share` 限流比自家目录严得多：一层几十个文件、连着翻几页，很容易
        撞上 `TooManyRequests`（实测 2026-11-29）。这不是分享坏了，等一两秒再问就行，
        所以这里自己退让重试，别把一次限流变成"这个分享读不出来"。
        """

        items: list[dict[str, Any]] = []
        marker = ""
        for _ in range(MAX_PAGES):
            body: dict[str, Any] = {
                "share_id": share_id,
                "share_token": stoken,
                "parent_file_id": parent_fid or ROOT_FID,
                "limit": PAGE_SIZE,
                "order_by": "name",
                "order_direction": "ASC",
                "image_thumbnail_process": "image/resize,w_160/format,jpeg",
                "video_thumbnail_process": "video/snapshot,t_1000,f_jpg,ar_auto,w_300",
            }
            if marker:
                body["marker"] = marker
            data = await self._share_request(
                "/adrive/v2/file/list_by_share", body, stoken
            )
            chunk = list((data or {}).get("items") or [])
            items.extend(chunk)
            marker = str((data or {}).get("next_marker") or "")
            if not marker or len(chunk) < PAGE_SIZE:
                break
        return items

    async def _share_request(
        self, path: str, body: dict[str, Any], stoken: str, *, tries: int = 4
    ) -> dict[str, Any]:
        """问分享的接口，撞上限流就等一会再问（1s、2s、4s）。"""

        delay = 1.0
        for attempt in range(tries):
            try:
                return await self._request("POST", path, body=body, share_token=stoken) or {}
            except AliyunError as exc:
                # 限流时 `code` 有时是空的、只有 message 里带 `rule:TooManyRequests`
                if "TooManyRequests" not in f"{exc.code} {exc}" or attempt == tries - 1:
                    raise
                await asyncio.sleep(delay)
                delay *= 2
        return {}

    async def share_root(self, share_id: str, stoken: str) -> tuple[str, str]:
        """分享名与树根号。阿里云盘不给分享标题（`get_share_by_anonymous` 已 404），
        所以名字只能从内容里凑：根上只有一个文件就用它（去掉扩展名），否则用分享号。"""

        items = await self.share_list(share_id, stoken)
        title = ""
        if len(items) == 1:
            name = str(items[0].get("name") or "")
            if str(items[0].get("type") or "") == "file":
                head, dot, tail = name.rpartition(".")
                name = head if dot and head and len(tail) <= 8 else name
            title = name
        return (title or f"阿里分享 {share_id}"), ROOT_FID

    async def walk_share(
        self,
        share_id: str,
        stoken: str,
        *,
        root_fid: str = ROOT_FID,
        max_files: int = 5000,
    ) -> list[dict[str, Any]]:
        """把分享里的文件摊平成清单（相对分享根的路径 + 分享里的 file_id）。

        字段名跟夸克那边一致（`rel_path/name/size/share_fid/share_token`），上层的
        转存流程不用分两家。
        """

        found: list[dict[str, Any]] = []
        queue: list[tuple[str, str]] = [(root_fid or ROOT_FID, "")]
        while queue and len(found) < max_files:
            fid, prefix = queue.pop(0)
            for item in await self.share_list(share_id, stoken, fid):
                name = str(item.get("name") or "")
                if str(item.get("type") or "") == "folder":
                    queue.append((str(item.get("file_id") or ""), f"{prefix}{name}/"))
                    continue
                found.append(
                    {
                        "rel_path": f"{prefix}{name}",
                        "name": name,
                        "size": int(item.get("size") or 0),
                        "share_fid": str(item.get("file_id") or ""),
                        "share_token": stoken,
                    }
                )
                if len(found) >= max_files:
                    break
        return found

    async def create_dir(self, parent_fid: str, name: str) -> str:
        drive = await self.drive_id()
        data = await self._request(
            "POST",
            "/adrive/v2/file/create",
            body={
                "drive_id": drive,
                "parent_file_id": parent_fid or ROOT_FID,
                "name": name,
                "type": "folder",
                "check_name_mode": "refuse",
            },
        )
        fid = str((data or {}).get("file_id") or "")
        if not fid:
            raise AliyunError(f"阿里云盘没建成目录：{name}")
        return fid

    async def ensure_dir(self, parent_fid: str, rel_dir: str) -> str:
        """逐级建目录，返回最末一级的 file_id；已经有了就直接用它的。"""

        fid = parent_fid or ROOT_FID
        for part in [p for p in str(rel_dir or "").replace("\\", "/").split("/") if p]:
            found = None
            for item in await self.list_dir(fid):
                if str(item.get("type") or "") == "folder" and str(item.get("name") or "") == part:
                    found = item
                    break
            fid = str(found.get("file_id") or "") if found else await self.create_dir(fid, part)
        return fid

    async def save_share(
        self,
        share_id: str,
        stoken: str,
        items: list[dict[str, Any]],
        to_fid: str,
    ) -> list[str]:
        """把分享里的文件 copy 到自己盘（转存）。返回新文件的 file_id。

        一个文件一个请求，打包进 `/adrive/v3/batch`：外层 HTTP 200 不代表成功，
        真正的结果在内层的 `status` 上（201 才算转存成功）。
        """

        if not items:
            return []
        drive = await self.drive_id()
        requests = []
        for index, item in enumerate(items):
            requests.append(
                {
                    "body": {
                        "file_id": str(item["share_fid"]),
                        "share_id": share_id,
                        "to_drive_id": drive,
                        "to_parent_file_id": to_fid or ROOT_FID,
                        "auto_rename": True,
                    },
                    "headers": {"Content-Type": "application/json"},
                    "id": str(index + 1),
                    "method": "POST",
                    "url": "/file/copy",
                }
            )
        data = await self._request(
            "POST",
            "/adrive/v3/batch",
            body={"resource": "file", "requests": requests},
            share_token=stoken,
        )
        fids: list[str] = []
        for response in (data or {}).get("responses") or []:
            status = int(response.get("status") or 0)
            body = response.get("body") or {}
            fid = str(body.get("file_id") or "")
            if status in (200, 201) and fid:
                fids.append(fid)
                continue
            message = str(body.get("message") or body.get("code") or f"HTTP {status}")
            raise AliyunError(f"转存失败：{message}", code=str(body.get("code") or ""), status=status)
        return fids

    async def delete(self, fids: list[str]) -> None:
        """彻底删掉自己盘里的文件/目录（不进回收站，删目录会连带整棵）。

        阿里的回收站**占容量**（实测：删进回收站后 used 不降，清空回收站才降），
        转存副本下完就得真删，不能留在回收站里攒着。
        """

        wanted = [fid for fid in fids if fid]
        if not wanted:
            return
        drive = await self.drive_id()
        for fid in wanted:
            await self._request("POST", "/v2/file/delete", body={"drive_id": drive, "file_id": fid})

    async def trash(self, fids: list[str]) -> None:
        """删进回收站（能手工恢复，但继续占容量）。留着做兜底/手工恢复用。"""

        wanted = [fid for fid in fids if fid]
        if not wanted:
            return
        drive = await self.drive_id()
        for fid in wanted:
            await self._request(
                "POST", "/v2/recyclebin/trash", body={"drive_id": drive, "file_id": fid}
            )

    async def download_url(self, fid: str) -> str:
        drive = await self.drive_id()
        last: AliyunError | None = None
        for base in (self.base_url, API_BASE_FALLBACK):
            try:
                data = await self._request(
                    "POST",
                    "/v2/file/get_download_url",
                    body={"drive_id": drive, "file_id": fid, "expire_sec": 14400},
                    base=base,
                )
            except AliyunAuthError:
                raise
            except AliyunError as exc:
                last = exc
                continue
            url = str((data or {}).get("url") or "")
            if url:
                return url
            raise AliyunNoLink(
                "阿里云盘没给这个文件直链（视频文件一律不给；超大文件也常见）"
            )
        raise last or AliyunError("阿里云盘没给这个文件直链")
