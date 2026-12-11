from __future__ import annotations

import asyncio
import hashlib
import hmac
import html
import json
import re
import time
from email.utils import formatdate
from typing import Any
from urllib.parse import urlparse

import httpx

from . import tianyi_login_api as login_api
from .tianyi_login_api import API_URL, APP_ID, CHANNEL_ID, PC, UA, VERSION

ROOT_ID = "-11"
PAGE_SIZE = 1000

# 分享那套接口挂在主站上（cloud.189.cn/api/open/share/*），匿名就能列目录；
# 但拿分享里某个文件的直链要用自己的登录会话，那时候还是走 API_URL + 签名。
# 家庭云是另一套路径：同样的签名，但用家庭会话（getSessionForPC 一起发下来的
# familySessionKey），并且每个请求都要带 familyId。
FAMILY_LIST = "/family/file/listFiles.action"
FAMILY_URL = "/family/file/getFileDownloadUrl.action"
FAMILY_REFERER = "https://cloud.189.cn/web/main/family/file/folder/-11"

SHARE_URL = "https://cloud.189.cn"
SHARE_INFO = "/api/open/share/getShareInfoByCode.action"
SHARE_DIR = "/api/open/share/listShareDir.action"
SHARE_PAGE = 200
# 分享里的根目录编号在元信息里（fileId），但列表接口要的是"目录自己的编号"，
# 所以这两层得分开记。

# 转存/删除都是"批处理任务"：create 拿 taskId，check 轮询到 taskStatus=4 才算完。
# 没有一次性 save 接口（saveShareFile 那条要 400，batchSaveShareFile 是 404）。
TASK_CREATE = "/portal/createBatchTask.action"
TASK_CHECK = "/portal/checkBatchTask.action"
TASK_DONE = 4
TASK_TRIES = 60
TASK_PAUSE = 1.0


def download_headers() -> dict[str, str]:
    """给 aria2 的请求头：天翼的 CDN 只认这两个，多给反而容易被挡。"""

    return {"Referer": "https://cloud.189.cn/", "User-Agent": UA}


class TianyiError(RuntimeError):
    def __init__(self, message: str, *, code: str = "", status: int = 0) -> None:
        super().__init__(message)
        self.code = code
        self.status = status

    @property
    def reachable(self) -> bool:
        return bool(self.code or self.status)


class TianyiAuthError(TianyiError):
    pass


def client_params() -> dict[str, str]:
    return {
        **login_api.client_suffix(),
        "clientType": PC,
        "version": VERSION,
        "channelId": CHANNEL_ID,
    }


def _signature(session_key: str, session_secret: str, method: str, path: str, date: str) -> str:
    base = f"SessionKey={session_key}&Operate={method}&RequestURI={path}&Date={date}"
    digest = hmac.new(session_secret.encode(), base.encode(), hashlib.sha1)
    return digest.hexdigest().upper()


def _xml(text: str, key: str) -> str:
    found = re.search(rf"<{key}>([^<]*)</{key}>", text or "")
    return found.group(1) if found else ""


def parse_file_list(text: str) -> dict[str, Any]:
    body = (text or "").strip()
    files: list[dict[str, Any]] = []
    if body.startswith("{"):
        try:
            data = json.loads(body)
            ao = data.get("fileListAO") or {}
            raw = (ao.get("fileList") or data.get("fileList") or data.get("fileInfoList") or [])
            folders = ao.get("folderList") or []
            for item in raw + [{**folder, "isFolder": True} for folder in folders]:
                files.append(
                    {
                        "id": str(item.get("id") or item.get("fileId") or ""),
                        "name": html.unescape(str(item.get("name") or item.get("fileName") or "")),
                        "size": int(item.get("size") or 0),
                        "dir": str(item.get("isFolder") if item.get("isFolder") is not None else item.get("type") or "") in ("true", "1", "folder", "True"),
                        "updated": str(item.get("lastOpTime") or item.get("updateDate") or ""),
                    }
                )
            return {"files": files, "count": len(files)}
        except ValueError:
            pass
    for block in re.findall(r"<file>(.*?)</file>", body, re.S):
        files.append(
            {
                "id": _xml(block, "id"),
                "name": html.unescape(_xml(block, "name")),
                "size": int(_xml(block, "size") or 0),
                "dir": _xml(block, "isFolder").lower() in ("true", "1"),
                "updated": _xml(block, "lastOpTime"),
            }
        )
    return {"files": files, "count": len(files)}


def parse_download_url(text: str) -> str:
    body = (text or "").strip()
    if body.startswith("{"):
        try:
            data = json.loads(body)
            for key in ("fileDownloadUrl", "downloadUrl", "url"):
                if data.get(key):
                    return html.unescape(str(data[key]))
        except ValueError:
            pass
    for key in ("fileDownloadUrl", "downloadUrl"):
        value = _xml(body, key)
        if value:
            return html.unescape(value)
    return ""


def _jsonish(text: str) -> dict[str, Any] | None:
    body = (text or "").strip()
    if not body.startswith("{"):
        return None
    try:
        data = json.loads(body)
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def parse_share_info(text: str) -> dict[str, Any]:
    """分享元信息：`<shareVO>` 一段 XML（也兼容 JSON）。

    里面只有分享自己的 id、根文件 id 和名字，没有分享者给的提取码；标题就用 fileName。
    """

    data = _jsonish(text)
    if data is not None:
        vo = data.get("shareVO") if isinstance(data.get("shareVO"), dict) else data
        return {
            "share_id": str(vo.get("shareId") or ""),
            "file_id": str(vo.get("fileId") or ""),
            "file_name": html.unescape(str(vo.get("fileName") or "")),
            "is_folder": str(vo.get("isFolder") or "").lower() in ("true", "1"),
            "share_mode": str(vo.get("shareMode") or ""),
            "share_type": str(vo.get("shareType") or ""),
            "need_access_code": str(vo.get("needAccessCode") or "").lower() in ("true", "1"),
        }
    block = _xml(text, "shareVO") or text
    return {
        "share_id": _xml(block, "shareId"),
        "file_id": _xml(block, "fileId"),
        "file_name": html.unescape(_xml(block, "fileName")),
        "is_folder": _xml(block, "isFolder").lower() in ("true", "1"),
        "share_mode": _xml(block, "shareMode"),
        "share_type": _xml(block, "shareType"),
        "need_access_code": _xml(block, "needAccessCode").lower() in ("true", "1"),
    }


def parse_share_dir(text: str) -> dict[str, Any]:
    """分享里一层目录：`<listFiles>` 下面一堆 `<folder>` 和 `<file>`。"""

    body = text or ""
    items: list[dict[str, Any]] = []
    for block in re.findall(r"<folder>(.*?)</folder>", body, re.S):
        items.append(
            {
                "id": _xml(block, "id"),
                "name": html.unescape(_xml(block, "name")),
                "size": 0,
                "dir": True,
            }
        )
    for block in re.findall(r"<file>(.*?)</file>", body, re.S):
        items.append(
            {
                "id": _xml(block, "id"),
                "name": html.unescape(_xml(block, "name")),
                "size": int(_xml(block, "size") or 0),
                "dir": False,
            }
        )
    count = _xml(body, "count")
    return {"items": items, "count": int(count) if count.isdigit() else len(items)}


class TianyiClient:
    def __init__(
        self,
        access_token: str,
        refresh_token: str = "",
        *,
        session_key: str = "",
        session_secret: str = "",
        family_session_key: str = "",
        family_session_secret: str = "",
        timeout: float = 20.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.access_token = access_token
        self.refresh_token = refresh_token
        self.session_key = session_key
        self.session_secret = session_secret
        self.family_session_key = family_session_key
        self.family_session_secret = family_session_secret
        self.timeout = timeout
        self._transport = transport
        self._client: httpx.AsyncClient | None = None
        self._refresh_at = 0.0
        self._lock = asyncio.Lock()
        # 分享元信息按"链接里的 code"缓存：取票据时顺手存，后面列目录/转存要用内部的
        # shareId 和根目录编号（这两个跟 code 不是一回事）。
        self._shares: dict[str, dict[str, Any]] = {}

    @property
    def home_fid(self) -> str:
        """账号根目录编号：分享转存的落点要它。"""

        return ROOT_ID

    @property
    def cookie(self) -> str:
        return ""

    async def capacity(self, *, family: bool = False) -> tuple[int, int]:
        """容量：(总, 已用)，单位字节。`family=True` 读家庭云那一块。

        `GET /portal/getUserSizeInfo.action` 回的是
        `{"res_code":0,"cloudCapacityInfo":{"totalSize":…,"usedSize":…,"freeSize":…},
        "familyCapacityInfo":{"totalSize":…,"usedSize":…}}`。两块盘分开算——个人云
        30 GiB、家庭云 30 GiB，混着用会对不上挂载点。
        """

        text = await self.call("GET", "/portal/getUserSizeInfo.action", {})
        body = (text or "").strip()
        data: dict[str, Any] = {}
        if body.startswith("{"):
            try:
                data = json.loads(body)
            except ValueError as exc:
                raise TianyiError(f"天翼云盘返回的容量不是合法 JSON：{exc}") from exc
        key = "familyCapacityInfo" if family else "cloudCapacityInfo"
        info = data.get(key) or {}
        total = int(info.get("totalSize") or 0)
        used = int(info.get("usedSize") or 0)
        if total <= 0:
            raise TianyiError(f"天翼云盘没有返回容量（{key}.totalSize 是空的）")
        return total, used

    def client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(transport=self._transport, timeout=self.timeout)
        return self._client

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    async def refresh(self) -> None:
        wait = self._refresh_at - time.time()
        if wait > 0:
            await asyncio.sleep(wait)
        try:
            data = await login_api.refresh_access_token(
                self.refresh_token, timeout=self.timeout, transport=self._transport
            )
        except Exception as exc:  # noqa: BLE001
            if "Too many requests" in str(exc) or "429" in str(exc):
                self._refresh_at = time.time() + 30.0
                raise TianyiError("天翼云盘这次请求被限流，过一会儿再试", code="RATE_LIMIT") from exc
            raise
        self.access_token = data["access_token"] or self.access_token
        self.refresh_token = data["refresh_token"] or self.refresh_token
        self.session_key = ""

    async def ensure_session(self) -> None:
        async with self._lock:
            if self.session_key:
                return
            if not self.session_secret and not self.access_token and not self.refresh_token:
                raise TianyiAuthError(
                    "天翼云盘还没有登录：网盘页 → 账号那一行的齿轮 → 扫码登录一次", code="NO_SESSION"
                )
            if not self.access_token:
                raise TianyiAuthError("没有天翼云盘登录凭据，去网盘页齿轮里扫码登录一次", code="NO_TOKEN")
            try:
                data = await self._session(self.access_token)
            except TianyiAuthError:
                if not self.refresh_token:
                    raise
                await self.refresh()
                data = await self._session(self.access_token)
            self.session_key = data["session_key"]
            self.session_secret = data["session_secret"]
            self.family_session_key = data.get("family_session_key") or ""
            self.family_session_secret = data.get("family_session_secret") or ""
            if data.get("access_token"):
                self.access_token = data["access_token"]
            if data.get("refresh_token"):
                self.refresh_token = data["refresh_token"]

    async def _session(self, access_token: str) -> dict[str, Any]:
        url = login_api.append_query(
            f"{API_URL}/getSessionForPC.action",
            {
                **login_api.client_suffix(),
                "appId": APP_ID,
                "accessToken": access_token,
                "returnType": "JSON",
            },
        )
        client = self.client()
        try:
            res = await client.get(url, headers={"User-Agent": UA}, timeout=self.timeout)
        except httpx.HTTPError as exc:
            raise TianyiError(f"连不上天翼云盘：{exc}") from exc
        parsed = login_api.parse_session(res.text)
        if parsed["code"] != 0 or not parsed["session_key"]:
            message = parsed["message"] or "换取会话失败"
            if "Invalid" in message or "Expired" in message or "res_code" in res.text:
                raise TianyiAuthError(message, code="SESSION", status=res.status_code)
            raise TianyiError(message, code="SESSION", status=res.status_code)
        return parsed

    @property
    def has_family(self) -> bool:
        """账号有没有家庭云：`getSessionForPC` 一起发的家庭会话，没有就说明这个号没开家庭云。"""

        return bool(self.family_session_key and self.family_session_secret)

    async def call(
        self, method: str, path: str, params: dict[str, Any] | None = None, *, family: bool = False
    ) -> str:
        await self.ensure_session()
        try:
            return await self._call_once(method, path, params, family=family)
        except TianyiAuthError:
            if not self.access_token:
                raise
            if family:
                self.family_session_key = ""
                self.family_session_secret = ""
            else:
                self.session_key = ""
                self.session_secret = ""
            await self.ensure_session()
            return await self._call_once(method, path, params, family=family)

    async def _call_once(
        self,
        method: str,
        path: str,
        params: dict[str, Any] | None = None,
        *,
        family: bool = False,
    ) -> str:
        query = {**client_params(), **(params or {})}
        date = formatdate(usegmt=True)
        if family:
            if not self.has_family:
                raise TianyiAuthError(
                    "这个天翼账号没有家庭云会话：家庭云要用开了家庭云的号", code="NO_FAMILY"
                )
            key, secret = self.family_session_key, self.family_session_secret
            referer = FAMILY_REFERER
        else:
            key, secret = self.session_key, self.session_secret
            referer = "https://cloud.189.cn/web/main/file/folder/-11"
        head = {
            "Date": date,
            "SessionKey": key,
            "Signature": _signature(key, secret, method, path, date),
            "User-Agent": UA,
            "Accept": "application/json;charset=UTF-8",
            "Referer": referer,
        }
        client = self.client()
        try:
            if method == "GET":
                res = await client.get(API_URL + path, params=query, headers=head, timeout=self.timeout)
            else:
                res = await client.post(API_URL + path, data=query, headers=head, timeout=self.timeout)
        except httpx.HTTPError as exc:
            raise TianyiError(f"连不上天翼云盘：{exc}") from exc
        code = _xml(res.text, "res_code")
        if res.status_code >= 400 or (code and code != "0"):
            message = _xml(res.text, "res_message") or f"HTTP {res.status_code}"
            if code in ("InvalidSessionKey", "SessionKeyExpired", "UserInvalidOpenToken"):
                if family:
                    self.family_session_key = ""
                    self.family_session_secret = ""
                else:
                    self.session_key = ""
                raise TianyiAuthError(message, code=code, status=res.status_code)
            raise TianyiError(message, code=code, status=res.status_code)
        return res.text

    async def list_files(self, folder_id: str = ROOT_ID) -> list[dict[str, Any]]:
        text = await self.call(
            "GET",
            "/listFiles.action",
            {
                "folderId": folder_id,
                "fileType": "0",
                "mediaAttr": "0",
                "iconOption": "5",
                "pageNum": "1",
                "pageSize": str(PAGE_SIZE),
            },
        )
        return parse_file_list(text)["files"]

    async def list_dir(self, folder_id: str = ROOT_ID) -> list[dict[str, Any]]:
        """和另两家同名：流水线判"转存目录还在不在"时不分网盘都调这个名字。"""

        return await self.list_files(folder_id)

    async def list_family(self, family_id: str, folder_id: str) -> list[dict[str, Any]]:
        """家庭云的目录列表：和自家盘同一个解析器，只是换一套路径与会话。"""

        text = await self.call(
            "GET",
            FAMILY_LIST,
            {
                "familyId": family_id,
                "folderId": folder_id,
                "fileType": "0",
                "mediaAttr": "0",
                "iconOption": "5",
                "pageNum": "1",
                "pageSize": str(PAGE_SIZE),
            },
            family=True,
        )
        return parse_file_list(text)["files"]

    async def family_download_url(self, family_id: str, file_id: str) -> str:
        """家庭云文件：先拿 download.cloud.189.cn 的票据，再跟一次 302 到 CDN。"""

        text = await self.call(
            "GET",
            FAMILY_URL,
            {"familyId": family_id, "fileId": file_id, "dt": "3", "flag": "1"},
            family=True,
        )
        url = parse_download_url(text)
        if not url:
            raise TianyiError("天翼云盘没给这个家庭云文件下载地址（可能没权限或文件已删）", code="NO_URL")
        return await self._follow(url)

    async def download_url(self, file_id: str) -> str:
        text = await self.call(
            "GET", "/getFileDownloadUrl.action", {"fileId": file_id, "dt": "3", "flag": "1"}
        )
        url = parse_download_url(text)
        if not url:
            raise TianyiError("天翼云盘没给这个文件下载地址（可能没权限或文件已删）", code="NO_URL")
        return await self._follow(url)

    async def download(self, file_id: str) -> tuple[str, dict[str, str]]:
        """自己盘上的文件：取链 + 给 aria2 的请求头。"""

        return await self.download_url(file_id), download_headers()

    # ---- 分享 ---- 匿名能读元信息和目录，取链/转存要用自己的登录会话。

    async def _share_get(self, path: str, params: dict[str, Any]) -> str:
        client = self.client()
        try:
            res = await client.get(
                SHARE_URL + path,
                params=params,
                headers={"User-Agent": UA, "Referer": "https://cloud.189.cn/web/share"},
                timeout=self.timeout,
            )
        except httpx.HTTPError as exc:
            raise TianyiError(f"连不上天翼云盘分享接口：{exc}") from exc
        if res.status_code >= 400:
            data = _jsonish(res.text) or {}
            message = str(data.get("errorMsg") or data.get("res_message") or "")
            raise TianyiError(
                message or f"天翼云盘分享接口回了 HTTP {res.status_code}",
                code=str(data.get("errorCode") or ""),
                status=res.status_code,
            )
        return res.text

    async def share_info(self, share_code: str) -> dict[str, Any]:
        info = parse_share_info(await self._share_get(SHARE_INFO, {"shareCode": share_code}))
        if not info["share_id"]:
            raise TianyiError("这个分享打不开：链接可能失效了", code="SHARE")
        return info

    async def share_token(self, share_id: str, pwd: str = "") -> str:
        """换"票据"：天翼不需要单独的 token，元信息拿到手就够了，提取码直接带上。"""

        self._shares[share_id] = {**await self.share_info(share_id), "access_code": pwd}
        return pwd or "-"

    async def share_root(self, share_id: str, stoken: str = "") -> tuple[str, str]:
        info = self._shares.get(share_id) or await self.share_info(share_id)
        name = str(info.get("file_name") or "").strip()
        return name or f"天翼分享 {share_id}", str(info.get("file_id") or ROOT_ID)

    async def share_list(
        self, share_id: str, stoken: str = "", parent_fid: str = ""
    ) -> list[dict[str, Any]]:
        info = self._shares.get(share_id) or await self.share_info(share_id)
        fid = parent_fid or str(info.get("file_id") or "")
        code = "" if stoken == "-" else stoken
        out: list[dict[str, Any]] = []
        for page in range(1, 51):
            body = await self._share_get(
                SHARE_DIR,
                {
                    "pageNum": page,
                    "pageSize": SHARE_PAGE,
                    # 这两个必须一模一样，少一个就 400 InvalidArgument
                    "fileId": fid,
                    "shareDirFileId": fid,
                    "isFolder": "true",
                    "shareId": str(info.get("share_id") or ""),
                    "shareMode": str(info.get("share_mode") or "1"),
                    "iconOption": "5",
                    "accessCode": code,
                    "orderBy": "lastOpTime",
                    "descending": "false",
                },
            )
            found = parse_share_dir(body)
            out.extend(found["items"])
            if not found["items"] or len(out) >= found["count"]:
                break
        return out

    async def walk_share(
        self, share_id: str, stoken: str = "", *, root_fid: str = "", max_files: int = 5000
    ) -> list[dict[str, Any]]:
        """把分享摊平成文件清单（BFS），字段跟夸克/阿里那两家保持一致。"""

        queue: list[tuple[str, str]] = [(root_fid or "", "")]
        seen: set[str] = set()
        files: list[dict[str, Any]] = []
        while queue and len(files) < max_files:
            fid, prefix = queue.pop(0)
            for item in await self.share_list(share_id, stoken, fid):
                rel = f"{prefix}{item['name']}"
                if item["dir"]:
                    if item["id"] in seen:
                        continue
                    seen.add(item["id"])
                    queue.append((item["id"], rel + "/"))
                else:
                    files.append(
                        {
                            "rel_path": rel,
                            "name": item["name"],
                            "size": int(item["size"] or 0),
                            "share_fid": item["id"],
                            "share_token": stoken,
                            "parent_fid": fid,
                        }
                    )
        return files

    async def share_download_url(self, file_id: str, share_id: str = "") -> str:
        """分享里的文件直接用登录会话取链（不转存那格就是这么走的）。"""

        info = self._shares.get(share_id) or {}
        if not info and share_id:
            info = self._shares.setdefault(share_id, await self.share_info(share_id))
        params: dict[str, Any] = {"fileId": file_id, "dt": "1"}
        internal = str((info or {}).get("share_id") or "")
        if internal:
            params["shareId"] = internal
        url = parse_download_url(await self.call("GET", "/getFileDownloadUrl.action", params))
        if not url:
            raise TianyiError("天翼云盘没给这个分享文件的下载地址", code="NO_URL")
        return await self._follow(url)

    async def share_download(self, file_id: str, share_id: str = "") -> tuple[str, dict[str, str]]:
        """不转存直读分享：拿自己的会话要分享文件的直链，连带该给 aria2 的头。"""

        return await self.share_download_url(file_id, share_id), download_headers()

    async def create_dir(self, parent_fid: str, name: str) -> str:
        text = await self.call(
            "POST",
            "/createFolder.action",
            {"parentFolderId": parent_fid or ROOT_ID, "folderName": name},
        )
        data = _jsonish(text) or {}
        fid = str(data.get("id") or "")
        if not fid:
            raise TianyiError("天翼云盘没给出新目录的编号", code="NO_FID")
        return fid

    async def ensure_dir(self, parent_fid: str, rel_dir: str) -> str:
        fid = parent_fid or ROOT_ID
        for part in [p for p in str(rel_dir or "").split("/") if p]:
            found = next(
                (i for i in await self.list_files(fid) if i["dir"] and i["name"] == part), None
            )
            fid = found["id"] if found else await self.create_dir(fid, part)
        return fid

    async def save_share(
        self, share_id: str, stoken: str = "", items: list[dict[str, Any]] | None = None,
        to_fid: str = "",
    ) -> list[str]:
        """转存：云端是批处理任务，回来的任务里不带新编号，只能前后列目录对比。"""

        wanted = [dict(i) for i in (items or []) if i.get("share_fid")]
        if not wanted:
            return []
        info = self._shares.get(share_id) or await self.share_info(share_id)
        target = to_fid or ROOT_ID
        before = {i["id"] for i in await self.list_files(target)}
        infos = [
            {
                "fileId": str(i.get("share_fid") or ""),
                "fileName": str(i.get("name") or ""),
                "isFolder": 1 if i.get("dir") else 0,
                "srcParentId": str(i.get("parent_fid") or ""),
            }
            for i in wanted
        ]
        data = _jsonish(
            await self.call(
                "POST",
                TASK_CREATE,
                {
                    "type": "SHARE_SAVE",
                    "taskInfos": json.dumps(infos, ensure_ascii=False),
                    "targetFolderId": target,
                    "shareId": str(info.get("share_id") or ""),
                },
            )
        ) or {}
        task_id = str(data.get("taskId") or "")
        if not task_id:
            raise TianyiError("天翼云盘没接下这个转存任务", code="NO_TASK")
        await self._wait_task("SHARE_SAVE", task_id, target)
        fids = [i["id"] for i in await self.list_files(target) if i["id"] not in before]
        if not fids:
            raise TianyiError("转存没有返回新的文件号（云端可能没存进去）", code="NO_FID")
        return fids

    async def delete(self, fids: list[str], *, permanent: bool = True) -> None:
        """删除走批处理任务（taskInfos 里只给 fileId 就够，目录整棵删）。

        `DELETE` 只是把文件挪进回收站，而**天翼的回收站占容量**（实测：删掉 7.7 GB 之后
        `used` 一点没降，把回收站清空才降回 0.02 GB）。所以默认再补一刀 `CLEAR_RECYCLE`，
        把刚删的这几个 fid 从回收站里彻底抹掉——网盘盘位小，留一堆副本在回收站里等于没删。
        """

        ids = [str(f) for f in (fids or []) if f]
        if not ids:
            return
        data = _jsonish(
            await self.call(
                "POST",
                TASK_CREATE,
                {"type": "DELETE", "taskInfos": json.dumps([{"fileId": f} for f in ids])},
            )
        ) or {}
        task_id = str(data.get("taskId") or "")
        if task_id:
            await self._wait_task("DELETE", task_id)
        if permanent:
            try:
                await self.clear_recycle(ids)
            except TianyiError:
                # 回收站里没有它（本来就删掉了、或者还在排队）：不算删除失败
                pass

    async def clear_recycle(self, fids: list[str]) -> None:
        """把回收站里的这几个 fid 彻底删掉：`CLEAR_RECYCLE` + taskInfos。"""

        ids = [str(f) for f in (fids or []) if f]
        if not ids:
            return
        data = _jsonish(
            await self.call(
                "POST",
                TASK_CREATE,
                {
                    "type": "CLEAR_RECYCLE",
                    "taskInfos": json.dumps([{"fileId": f} for f in ids]),
                },
            )
        ) or {}
        task_id = str(data.get("taskId") or "")
        if task_id:
            await self._wait_task("CLEAR_RECYCLE", task_id)

    async def empty_recycle(self) -> dict[str, Any]:
        """清空整个回收站（`EMPTY_RECYCLE` 不带 taskInfos）：容量才真的还回来。"""

        data = _jsonish(await self.call("POST", TASK_CREATE, {"type": "EMPTY_RECYCLE"})) or {}
        task_id = str(data.get("taskId") or "")
        if not task_id:
            return {}
        return await self._wait_task("EMPTY_RECYCLE", task_id)

    async def _wait_task(
        self, kind: str, task_id: str, target_folder_id: str = ""
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"type": kind, "taskId": task_id}
        if target_folder_id:
            params["targetFolderId"] = target_folder_id
        for _ in range(TASK_TRIES):
            data = _jsonish(await self.call("GET", TASK_CHECK, params)) or {}
            if int(data.get("taskStatus") or 0) >= TASK_DONE:
                if int(data.get("failedCount") or 0):
                    raise TianyiError("天翼云盘说这批文件没存进去", code="TASK_FAILED")
                return data
            await asyncio.sleep(TASK_PAUSE)
        raise TianyiError("天翼云盘这个任务排队太久，先不等了", code="TASK_TIMEOUT")

    async def _follow(self, url: str) -> str:
        client = self.client()
        try:
            res = await client.get(
                url,
                headers={"User-Agent": UA, "Referer": "https://cloud.189.cn/"},
                timeout=self.timeout,
                follow_redirects=False,
            )
        except httpx.HTTPError as exc:
            raise TianyiError(f"取直链失败：{exc}") from exc
        target = res.headers.get("location") or ""
        if res.status_code in (301, 302, 303, 307, 308) and target:
            return target
        return url

    async def ping(self) -> dict[str, Any]:
        files = await self.list_files()
        dirs = sum(1 for item in files if item["dir"])
        return {
            "ok": True,
            "level": "green",
            "message": f"能读「我的文件」：{len(files)} 项（{dirs} 个目录）",
            "items": len(files),
            "dirs": dirs,
        }

    def host_of(self, url: str) -> str:
        return urlparse(url).netloc
