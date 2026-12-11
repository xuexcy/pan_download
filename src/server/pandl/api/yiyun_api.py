from __future__ import annotations

import asyncio
import base64
import binascii
import json
import os
import random
import string
import time
from typing import Any

import httpx

from ..infra.aes import cbc_decrypt, cbc_encrypt

from .yiyun_login_api import (
    BROWSER_UA,
    CHANNEL,
    CHANNEL_SOURCE,
    CLIENT_CODE,
    CLIENT_VERSION,
    YiyunLoginError,
    calc_sign,
    local_ts,
    refresh_authorization,
)

ROUTE_URL = "https://user-njs.yun.139.com/user/route/qryRoutePolicy"
# 容量：另一个域（不带 /hcy），回包里 diskSize/freeDiskSize 的单位是 MB。
QUOTA_URL = "https://user-njs.yun.139.com/user/disk/quota/detail"
_MB = 1024 * 1024
ROOT_ID = "/"
ALPHABET = string.ascii_letters + string.digits

# —— 分享 ————————————————————————————————————————————————
# 分享走另一个域，每个请求体都要 AES 包一层（见 `api/yiyun_aes.py`），header 是网页版那一套：
# 不用 mcloud-sign，也不认个人云的那些 x-yun-* 头。实测（2026-12）四个接口全通。
SHARE_BASE = "https://share-kd-njs.yun.139.com/yun-share"
SHARE_ROOT = "root"  # 分享树根的 pCaID，和个人云的 "/" 不是一回事
SHARE_PAGE = 200  # 一页最多给这么多条；多了靠 nextPageCursor 翻
SHARE_UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10.15; rv:140.0) Gecko/20100101 Firefox/140.0"
SHARE_DEVICEINFO = "||9|12.27.0|firefox|140.0|||linux unknown|1920X526|zh-CN|||"
# 网页版的分享通道自己又套了一层 AES：key 是网页里写死的这 16 个字符（不是个人云那两把）。
SHARE_AES_KEY = b"PVGDwmcvfs1uV3d1"

# 这几个错误码是实测撞过的：原样透出去用户看不懂（desc 里常带 `[501237|...]` 前缀）。
SHARE_ERRORS: dict[str, str] = {
    "9188": "提取码不对",
    "200000727": "分享链接不存在了：分享者取消了，或者链接抄错了",
    "200000400": "移动云盘没认出这个账号：去网盘页重新扫码登录一次",
}


class YiyunError(RuntimeError):
    def __init__(self, message: str, code: str = "", status: int = 0):
        super().__init__(message)
        self.code = code
        self.status = status

    @property
    def reachable(self) -> bool:
        return bool(self.code) or self.status > 0


class YiyunAuthError(YiyunError):
    pass


def parse_authorization(text: str) -> dict[str, Any]:
    raw = str(text or "").strip().strip('"').strip("'")
    if raw.lower().startswith("basic "):
        raw = raw[6:].strip()
    if not raw:
        raise YiyunAuthError("移动云盘还没登录：先扫码，或粘贴网页版的 authorization")
    payload = raw
    if not payload.startswith("pc:"):
        try:
            decoded = base64.b64decode(raw + "=" * (-len(raw) % 4)).decode("utf-8")
        except (binascii.Error, UnicodeDecodeError):
            decoded = ""
        if decoded.startswith("pc:"):
            payload = decoded
    if not payload.startswith("pc:"):
        raise YiyunAuthError("authorization 格式不对：应形如 pc:手机号:令牌（base64 编码）")
    parts = payload.split(":")
    if len(parts) < 3:
        raise YiyunAuthError("authorization 里缺少账号或令牌")
    account = parts[1]
    if not (account.isdigit() and 6 <= len(account) <= 20):
        raise YiyunAuthError("authorization 里的账号不是手机号")
    token = ":".join(parts[2:])
    if not token:
        raise YiyunAuthError("authorization 里没有令牌")
    encoded = base64.b64encode(payload.encode("utf-8")).decode("ascii")
    expire_at = 0
    fields = token.split("|")
    if len(fields) >= 4 and fields[3].isdigit():
        expire_at = int(fields[3])
    return {"authorization": encoded, "account": account, "token": token, "expire_at": expire_at}


def rand_text(length: int = 16) -> str:
    return "".join(random.choice(ALPHABET) for _ in range(length))


def device_info() -> str:
    return f"||9|{CLIENT_VERSION}|chrome|120.0.0.0|||windows 10||zh-CN|||"


def client_info() -> str:
    return f"||9|{CLIENT_VERSION}|chrome|120.0.0.0|||windows 10||zh-CN|||dW5kZWZpbmVk||"


def base_headers() -> dict[str, str]:
    return {
        "Accept": "application/json, text/plain, */*",
        "Content-Type": "application/json;charset=UTF-8",
        "User-Agent": BROWSER_UA,
        "mcloud-channel": CHANNEL,
        "mcloud-client": CLIENT_CODE,
        "mcloud-version": CLIENT_VERSION,
        "Origin": "https://yun.139.com",
        "Referer": "https://yun.139.com/w/",
        "x-DeviceInfo": device_info(),
        "x-huawei-channelSrc": CHANNEL_SOURCE,
        "x-inner-ntwk": "2",
        "x-m4c-caller": "PC",
        "x-m4c-src": "10002",
        "Inner-Hcy-Router-Https": "1",
    }


def signed_headers(body: str, authorization: str) -> dict[str, str]:
    ts = local_ts()
    rand = rand_text(16)
    headers = base_headers()
    headers.update(
        {
            "Authorization": f"Basic {authorization}",
            "mcloud-sign": f"{ts},{rand},{calc_sign(body, ts, rand)}",
            "mcloud-route": "001",
            "x-SvcType": "1",
            "Caller": "web",
            "CMS-DEVICE": "default",
            "x-yun-api-version": "v1",
            "x-yun-app-channel": CHANNEL_SOURCE,
            "x-yun-channel-source": CHANNEL_SOURCE,
            "x-yun-client-info": client_info(),
            "x-yun-module-type": "100",
            "x-yun-svc-type": "1",
        }
    )
    return headers


def share_encrypt(plain: bytes, key: bytes = SHARE_AES_KEY) -> str:
    """分享请求体：随机 IV + AES-CBC/PKCS7，整包 base64(iv + 密文) 当 body 发出去。"""

    iv = os.urandom(16)
    return base64.b64encode(iv + cbc_encrypt(key, iv, plain)).decode("ascii")


def share_decrypt(payload: bytes, key: bytes = SHARE_AES_KEY) -> bytes:
    """分享回包：正常是 base64(iv + 密文)，偶尔（出错时）直接给明文 JSON。"""

    text = payload.strip()
    if text.startswith(b"{"):
        return text
    compact = b"".join(text.split())
    try:
        raw = base64.b64decode(compact + b"=" * (-len(compact) % 4))
    except binascii.Error as exc:
        raise ValueError(f"不是合法的 base64：{exc}") from exc
    if len(raw) < 32:
        raise ValueError(f"密文太短：{len(raw)} 字节")
    return cbc_decrypt(key, raw[:16], raw[16:])


def share_headers(authorization: str = "") -> dict[str, str]:
    """分享接口的请求头。`authorization` 可空——只看目录/文件名不需要登录，下载才要。"""

    headers = {
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "zh-CN,zh;q=0.8,zh-TW;q=0.7,zh-HK;q=0.5",
        "Content-Type": "application/json;charset=UTF-8",
        "User-Agent": SHARE_UA,
        "X-Deviceinfo": SHARE_DEVICEINFO,
        "hcy-cool-flag": "1",
        "CMS-DEVICE": "default",
        "x-m4c-caller": "PC",
        "X-Yun-Api-Version": "v1",
        "Origin": "https://yun.139.com",
        "Referer": "https://yun.139.com/",
        "x-yun-svc-type": "2",
    }
    token = str(authorization or "").strip()
    if token:
        headers["Authorization"] = f"Basic {token}"
    return headers


def share_failure(payload: dict[str, Any], status: int = 0) -> YiyunError:
    """分享接口的失败回包 → 用户能看懂的一句话。"""

    code = str(payload.get("resultCode") or payload.get("code") or "")
    if code in ("0", "0000"):
        code = ""
    known = SHARE_ERRORS.get(code)
    if known:
        return YiyunError(known, code=code, status=status)
    desc = str(payload.get("desc") or payload.get("message") or "").strip()
    return YiyunError(
        f"移动云盘分享报错：{(desc or code or '未知错误')[:120]}", code=code, status=status
    )


def _share_root_of(fid: str) -> str:
    """pCaID 归一：任务里存的可能是个人云的 `/`、`0`，也可能是空，都当分享根。"""

    text = str(fid or "").strip()
    return SHARE_ROOT if text in ("", "0", "root", "/") else text


def _is_folder(item: dict[str, Any]) -> bool:
    kind = item.get("type") or item.get("fileType") or ""
    return str(kind).lower() in ("folder", "dir", "2") or bool(item.get("isDir"))


def _name_of(item: dict[str, Any]) -> str:
    return str(item.get("name") or item.get("fileName") or "")


class YiyunClient:
    def __init__(
        self,
        authorization: str,
        *,
        account: str = "",
        token: str = "",
        timeout: float = 20.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ):
        parsed = parse_authorization(authorization or token)
        self.authorization = parsed["authorization"]
        self.account = account or parsed["account"]
        self.token = token or parsed["token"]
        self.expire_at = int(parsed["expire_at"] or 0)
        self.timeout = timeout
        self.transport = transport
        self._client: httpx.AsyncClient | None = None
        self._host = ""
        self._refreshed_at = 0.0
        # 分享侧的两份小缓存：提取码按 linkID 记（取直链的接口拿不到任务里的密码），
        # 分享信息记一层（列目录、认标题、认分享者都要用，一次请求能省就省）。
        self._share_pwd: dict[str, str] = {}
        self._share_info: dict[str, dict[str, Any]] = {}

    @classmethod
    def from_parts(
        cls,
        account: str,
        token: str,
        *,
        timeout: float = 20.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> "YiyunClient":
        encoded = base64.b64encode(f"pc:{account}:{token}".encode("utf-8")).decode("ascii")
        return cls(encoded, account=account, token=token, timeout=timeout, transport=transport)

    def client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=self.timeout, transport=self.transport)
        return self._client

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    def update(self, authorization: str) -> None:
        parsed = parse_authorization(authorization)
        self.authorization = parsed["authorization"]
        self.account = parsed["account"]
        self.token = parsed["token"]
        self.expire_at = int(parsed["expire_at"] or 0)

    async def refresh(self) -> str:
        if time.time() - self._refreshed_at < 30:
            raise YiyunAuthError("刚刚续期失败过，等一会儿再试")
        self._refreshed_at = time.time()
        try:
            fresh = await refresh_authorization(
                self.account, self.token, timeout=self.timeout, transport=self.transport
            )
        except YiyunLoginError as exc:
            raise YiyunAuthError(str(exc)) from exc
        self.update(fresh)
        return self.authorization

    async def _post(self, url: str, body: dict[str, Any], *, allow_retry: bool = True) -> dict[str, Any]:
        text = json.dumps(body, separators=(",", ":"), ensure_ascii=False)
        headers = signed_headers(text, self.authorization)
        try:
            response = await self.client().post(url, content=text.encode("utf-8"), headers=headers)
        except httpx.HTTPError as exc:
            raise YiyunError(f"连不上移动云盘：{exc}") from exc
        if response.status_code in (401, 403) and allow_retry:
            await self.refresh()
            return await self._post(url, body, allow_retry=False)
        try:
            payload = response.json()
        except ValueError as exc:
            raise YiyunError(
                f"移动云盘返回的不是 JSON（HTTP {response.status_code}）：{(response.text or '')[:120]}",
                status=response.status_code,
            ) from exc
        code = str(payload.get("code") or "")
        if payload.get("success") or code in ("0000", "0"):
            return payload
        message = str(payload.get("message") or payload.get("desc") or code or "未知错误")
        if "登录" in message or "token" in message.lower() or code in ("2000000001", "1010010014"):
            raise YiyunAuthError(f"移动云盘登录失效：{message}", code=code, status=response.status_code)
        raise YiyunError(f"移动云盘报错：{message}", code=code, status=response.status_code)

    async def host(self) -> str:
        if self._host:
            return self._host
        payload = await self._post(
            ROUTE_URL,
            {"userInfo": {"userType": 1, "accountType": 1, "accountName": self.account}, "modAddrType": 1},
        )
        data = payload.get("data") or {}
        for item in data.get("routePolicyList") or []:
            if str(item.get("modName")) == "personal" and item.get("httpsUrl"):
                self._host = str(item["httpsUrl"]).rstrip("/")
                return self._host
        raise YiyunError("移动云盘没给个人云地址（routePolicyList 里没有 personal）")

    async def capacity(self) -> tuple[int, int]:
        """个人云容量：(总, 已用)，单位字节。

        `POST https://user-njs.yun.139.com/user/disk/quota/detail`，回
        `{"success":true,"data":{"diskSize":51200,"freeDiskSize":51129,…}}`。
        两个字段的**单位是 MB**（51200 MB = 50 GiB），`userDomainId` 传空串也认。
        注意这个域名跟列目录用的个人云域名（`personal-kd-njs.yun.139.com/hcy`）不是
        同一个，别拿 `host()` 拼。
        """

        payload = await self._post(f"{QUOTA_URL}", {"userDomainId": ""})
        data = payload.get("data") or {}
        total_mb = int(data.get("diskSize") or 0)
        free_mb = int(data.get("freeDiskSize") or 0)
        if total_mb <= 0:
            raise YiyunError("移动云盘没有返回容量（data.diskSize 是空的）")
        total = total_mb * _MB
        used = max(total - free_mb * _MB, 0)
        return total, used


    async def list_dir(self, parent_fid: str = ROOT_ID, *, page_size: int = 100) -> list[dict[str, Any]]:
        host = await self.host()
        items: list[dict[str, Any]] = []
        cursor = ""
        for _ in range(200):
            payload = await self._post(
                f"{host}/file/list",
                {
                    "imageThumbnailStyleList": ["Small", "Large"],
                    "orderBy": "updated_at",
                    "orderDirection": "DESC",
                    "pageInfo": {"pageCursor": cursor, "pageSize": page_size},
                    "parentFileId": parent_fid or ROOT_ID,
                },
            )
            data = payload.get("data") or {}
            for raw in data.get("items") or []:
                items.append({"fid": str(raw.get("fileId") or raw.get("contentID") or ""), "name": _name_of(raw), "dir": _is_folder(raw), "size": int(raw.get("size") or 0)})
            cursor = str(data.get("nextPageCursor") or "")
            if not cursor:
                break
        return items

    async def find_fid(self, rel_path: str, base: str = ROOT_ID) -> tuple[str, int]:
        current = base or ROOT_ID
        parts = [part for part in str(rel_path or "").replace("\\", "/").split("/") if part]
        if not parts:
            raise YiyunError("路径是空的")
        size = 0
        for index, part in enumerate(parts):
            items = await self.list_dir(current)
            hit = next((item for item in items if item["name"] == part), None)
            if hit is None:
                raise YiyunError(f"移动云盘上找不到：{'/'.join(parts[:index + 1])}")
            size = hit["size"]
            current = hit["fid"]
        return current, size

    async def download_url(self, fid: str) -> tuple[str, dict[str, str]]:
        host = await self.host()
        payload = await self._post(f"{host}/file/getDownloadUrl", {"fileId": fid})
        data = payload.get("data") or {}
        url = str(data.get("cdnUrl") or data.get("url") or "")
        if not url:
            raise YiyunError("移动云盘没给这个文件直链（链接为空）")
        headers = {"User-Agent": BROWSER_UA, "Referer": "https://yun.139.com/w/"}
        return url, headers

    async def ping(self) -> dict[str, Any]:
        host = await self.host()
        items = await self.list_dir(ROOT_ID)
        folders = sum(1 for item in items if item["dir"])
        files = len(items) - folders
        return {
            "ok": True,
            "host": host,
            "items": len(items),
            "files": files,
            "message": f"能读「我的云盘」：{len(items)} 项（其中 {files} 个文件）",
        }

    # ---- 分享：读清单 / 取直链 / 转存 ---------------------------------
    @property
    def home_fid(self) -> str:
        """转存落点的兜底：139 的「我的云盘」根就是 `/`（不是 `0`）。"""

        return ROOT_ID

    async def _share_post(
        self, path: str, body: dict[str, Any], *, allow_retry: bool = True
    ) -> dict[str, Any]:
        """打一个分享接口：body 按网页版的做法 AES 加密，回包也按同一套解开。"""

        text = json.dumps(body, separators=(",", ":"), ensure_ascii=False)
        content = share_encrypt(text.encode("utf-8")).encode("ascii")
        headers = share_headers(self.authorization)
        try:
            response = await self.client().post(
                f"{SHARE_BASE}{path}", content=content, headers=headers
            )
        except httpx.HTTPError as exc:
            raise YiyunError(f"连不上移动云盘的分享接口：{exc}") from exc
        if response.status_code in (401, 403) and allow_retry:
            await self.refresh()
            return await self._share_post(path, body, allow_retry=False)
        try:
            payload = json.loads(share_decrypt(response.content))
        except ValueError as exc:
            raise YiyunError(
                f"移动云盘分享接口返回的不是 JSON（HTTP {response.status_code}）："
                f"{(response.text or '')[:120]}",
                status=response.status_code,
            ) from exc
        if not isinstance(payload, dict):
            raise YiyunError("移动云盘分享接口返回的结构不认识", status=response.status_code)
        code = str(payload.get("resultCode") or "")
        if code and code not in ("0", "0000"):
            raise share_failure(payload, response.status_code)
        return payload

    async def _share_page(
        self, share_id: str, pwd: str, pcaid: str
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """读一层分享目录，返回 (子目录, 文件)。分页按 nextPageCursor 一路翻到底。"""

        dirs: list[dict[str, Any]] = []
        files: list[dict[str, Any]] = []
        cursor = ""
        for page in range(1, 201):
            req: dict[str, Any] = {
                "account": "",
                "linkID": str(share_id),
                "passwd": str(pwd or ""),
                "caSrt": 0,
                "coSrt": 0,
                "srtDr": 1,
                "bNum": page,
                "eNum": SHARE_PAGE,
                "pCaID": _share_root_of(pcaid),
            }
            if cursor:
                req["nextPageCursor"] = cursor
            payload = await self._share_post(
                "/richlifeApp/devapp/IOutLink/getOutLinkInfoV6", {"getOutLinkInfoReq": req}
            )
            data = payload.get("data") or {}
            # 分享的标题/分享者只在第一页最全：后面几页只带列表，别把已记下的冲掉。
            kept = self._share_info.get(str(share_id)) or {}
            for key in ("lkName", "shareName", "owner", "creator"):
                if data.get(key) and not kept.get(key):
                    kept[key] = data[key]
            self._share_info[str(share_id)] = kept
            dirs.extend(data.get("caLst") or [])
            files.extend(data.get("coLst") or [])
            cursor = str(data.get("nextPageCursor") or "")
            if not cursor:
                break
        return dirs, files

    async def share_token(self, share_id: str, pwd: str = "") -> str:
        """校验一次分享链接，返回「分享者账号」（转存的 ownerAccount 就是它）。

        139 没有夸克那种 stoken：每个请求自带 `linkID + 提取码` 就够，所以这里返回的
        不是票据而是分享者账号。它会被写进每条记录的 `share_token` 里（转存时要用）。
        同时把提取码记在客户端上：`share_download()` 的签名只带 share_id，拿不到任务里的密码。
        """

        dirs, files = await self._share_page(str(share_id), pwd, SHARE_ROOT)
        data = self._share_info.get(str(share_id)) or {}
        owner = str(data.get("owner") or data.get("creator") or "").strip()
        if not owner:
            raise YiyunError("移动云盘没给这条分享的分享者账号，没法转存")
        self._share_pwd[str(share_id)] = str(pwd or "")
        _ = (dirs, files)
        return owner

    async def share_root(self, share_id: str, token: str = "") -> tuple[str, str]:
        """分享的 (标题, 树根)。139 的标题是 `lkName`，树根固定 `root`。"""

        data = self._share_info.get(str(share_id))
        if not data:
            await self.share_token(share_id, self._share_pwd.get(str(share_id), ""))
            data = self._share_info.get(str(share_id)) or {}
        title = str(data.get("lkName") or data.get("shareName") or "").strip()
        return title or "移动云盘分享", SHARE_ROOT

    async def walk_share(
        self, share_id: str, token: str = "", *, root_fid: str = SHARE_ROOT, max_files: int = 5000
    ) -> list[dict[str, Any]]:
        """递归列出分享里的文件（BFS，目录只入队不当结果——和夸克那份同形）。"""

        pwd = str(self._share_pwd.get(str(share_id), ""))
        files: list[dict[str, Any]] = []
        queue: list[tuple[str, str]] = [(_share_root_of(root_fid), "")]
        while queue:
            pcaid, rel_dir = queue.pop(0)
            dirs, chunk = await self._share_page(str(share_id), pwd, pcaid)
            for raw in dirs:
                name = str(raw.get("caName") or "").strip()
                if not name:
                    continue
                queue.append((str(raw.get("caID") or ""), f"{rel_dir}/{name}".strip("/")))
            for raw in chunk:
                name = str(raw.get("coName") or "").strip()
                if not name:
                    continue
                files.append(
                    {
                        "rel_path": f"{rel_dir}/{name}".strip("/"),
                        "name": name,
                        "size": int(raw.get("coSize") or 0),
                        "share_fid": str(raw.get("coID") or ""),
                        "share_token": str(token or ""),
                        "parent_fid": pcaid,
                        "dir": False,
                    }
                )
                if len(files) >= max_files:
                    return files
        return files

    async def create_dir(self, parent_fid: str, name: str) -> str:
        host = await self.host()
        payload = await self._post(
            f"{host}/file/create",
            {
                "parentFileId": parent_fid or ROOT_ID,
                "name": str(name),
                "description": "",
                "type": "folder",
                "fileRenameMode": "force_rename",
            },
        )
        fid = str((payload.get("data") or {}).get("fileId") or "")
        if not fid:
            raise YiyunError(f"创建移动云盘目录失败：{name}")
        return fid

    async def ensure_dir(self, parent_fid: str, rel_dir: str) -> str:
        """逐级确保目录存在，返回最深那一级的 fid（已存在就复用）。"""

        current = parent_fid or ROOT_ID
        for part in [p for p in str(rel_dir or "").replace("\\", "/").split("/") if p]:
            found = ""
            for item in await self.list_dir(current):
                if item["dir"] and item["name"] == part:
                    found = item["fid"]
                    break
            current = found or await self.create_dir(current, part)
        return current

    async def _wait_share_task(
        self, task_id: str, *, timeout: float = 300.0, interval: float = 0.4
    ) -> dict[str, Any]:
        """等一个转存任务跑完，返回它最后的 data 节点（里面的 rstId 就是新副本的文件号）。"""

        deadline = time.monotonic() + max(timeout, 1.0)
        while time.monotonic() < deadline:
            payload = await self._share_post(
                "/richlifeApp/devapp/IBatchOprTask/queryBatchOprTaskDetail",
                {"queryBatchOprTaskDetailReq": {"taskID": task_id, "msisdn": self.account}},
            )
            data = payload.get("data") or {}
            task = data.get("batchOprTask") or {}
            status = str(task.get("taskStatus") or "")
            rows = (data.get("contentList") or {}).get("idRspInfo") or []
            if status in ("2", "3") or str(task.get("progress") or "") == "100":
                bad = [str(row.get("reason") or "") for row in rows if str(row.get("reason") or "0000") != "0000"]
                if rows and len(bad) == len(rows):
                    raise share_failure({"desc": f"转存被拒（{bad[0] or '原因未知'}）"})
                return data
            await asyncio.sleep(interval)
        raise YiyunError(f"移动云盘转存超时（{int(timeout)} 秒还没完成）")

    async def save_share(
        self, share_id: str, token: str, items: list[dict[str, Any]], to_fid: str
    ) -> list[str]:
        """把分享里的文件/目录转存到自己的目录，返回新副本的 fid 列表（顺序跟着 items）。"""

        contents = [str(item["share_fid"]) for item in items if not item.get("dir")]
        catalogs = [str(item["share_fid"]) for item in items if item.get("dir")]
        if not contents and not catalogs:
            return []
        pwd = str(self._share_pwd.get(str(share_id), ""))
        owner = str(token or "").strip()
        if not owner.isdigit():
            data = self._share_info.get(str(share_id)) or {}
            owner = str(data.get("owner") or data.get("creator") or "")
        body = {
            "createOuterLinkBatchOprTaskReq": {
                "msisdn": self.account,
                "ownerAccount": owner,
                "taskType": 1,
                "taskInfo": {
                    "linkID": str(share_id),
                    "needPassword": pwd,
                    "newCatalogID": str(to_fid or ROOT_ID),
                    "newCatalogName": "",
                    "contentInfoList": contents,
                    "catalogInfoList": catalogs,
                },
                "linkID": str(share_id),
                "needPassword": pwd,
            }
        }
        payload = await self._share_post(
            "/richlifeApp/devapp/IBatchOprTask/createOuterLinkBatchOprTask", body
        )
        task_id = str((payload.get("data") or {}).get("taskID") or "")
        if not task_id:
            raise YiyunError("移动云盘没给转存任务号")
        data = await self._wait_share_task(task_id)
        mapping: dict[str, str] = {}
        for row in (data.get("contentList") or {}).get("idRspInfo") or []:
            src = str(row.get("srcId") or "")
            dst = str(row.get("rstId") or "")
            if src and dst:
                mapping[src] = dst
        wanted = contents + catalogs
        fids = [mapping.get(fid, "") for fid in wanted]
        if not any(fids):
            raise YiyunError("转存没有返回新的文件号")
        return [fid for fid in fids if fid]

    async def delete(self, fids: list[str]) -> None:
        """删自己网盘里的文件/目录（删目录会连里面的东西一起删）。"""

        wanted = [str(fid) for fid in fids if fid]
        if not wanted:
            return
        host = await self.host()
        await self._post(f"{host}/file/batchDelete", {"fileIds": wanted})

    async def share_download_url(self, file_id: str, share_id: str = "", pwd: str = "") -> str:
        """分享里的文件换直链：**不转存**那条路（B5）。链接是预签名的，15 分钟就过期。"""

        pwd = str(pwd or self._share_pwd.get(str(share_id), ""))
        payload = await self._share_post(
            "/richlifeApp/devapp/IOutLink/dlFromOutLinkV3",
            {
                "dlFromOutLinkReqV3": {
                    "account": self.account,
                    "linkID": str(share_id),
                    "passwd": pwd,
                    "coIDLst": {"item": [str(file_id)]},
                }
            },
        )
        data = payload.get("data") or {}
        ext = data.get("extInfo") or {}
        url = str(
            data.get("redrUrl")
            or data.get("downloadURL")
            or ext.get("cdnDownloadURL")
            or data.get("cdnUrl")
            or ""
        )
        if not url:
            raise YiyunError("移动云盘没给分享里这个文件的直链")
        return url

    async def share_download(
        self, file_id: str, share_id: str = "", pwd: str = ""
    ) -> tuple[str, dict[str, str]]:
        """不转存直读分享：拿分享里的文件号直接要链，连带该给 aria2 的头。"""

        url = await self.share_download_url(file_id, share_id, pwd)
        return url, {"User-Agent": BROWSER_UA, "Referer": "https://yun.139.com/"}
