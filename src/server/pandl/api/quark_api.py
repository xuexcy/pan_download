"""夸克网盘协议客户端（走官方 `drive.quark.cn` 接口，不经过 OpenList）。

**这一层只说协议**：URL、参数、字段名、错误码，把 HTTP 响应翻译成 Python 值。
不决定"从哪个目录开始找文件"、不重试调度、不写库——那些是业务层的事
（见 `pandl/quark_account.py` 与 `pandl/pipeline.py`）。

为什么夸克要单独走一条：`download_url` 校验 Cookie / Referer / UA，而
OpenList 的 `raw_url` 由 OpenList 那台机器去取（多一跳、也多一份流量）。勾了
「直连」的网盘由本项目自己取链，把地址与这三个头一起交给 aria2。

参数与错误码沿用官方网页端（quark-cloud-drive 桌面端 UA），已在本机与
`quark_auto_download` 项目里验证过。
"""

from __future__ import annotations

import html
import json
from typing import Any
from urllib.parse import quote, urlsplit

import httpx

from ..infra import text

# 网页端用的两个 base：主站的直链经常要从前一个拿不到时换第二个
QUARK_BASE = "https://drive.quark.cn"
QUARK_BASE_FALLBACK = "https://drive-pc.quark.cn"
REFERER = "https://pan.quark.cn/"
DESKTOP_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "quark-cloud-drive/2.5.20 Chrome/100.0.4896.160 Electron/18.3.5.4-b478491100 "
    "Safari/537.36 Channel/pckk_other_ch"
)

PAGE_SIZE = 100
MAX_PAGES = 200
TOO_LARGE_CODE = 23018  # 单文件超过账号上限，换 base 也没用
AUTH_CODES = (31001, 31002, 31003, 31004)  # 登录态失效 / Cookie 不完整


class QuarkError(RuntimeError):
    """夸克接口报错。code/status 留作判断「能连上但参数不对」用。"""

    def __init__(self, message: str, *, code: int = 0, status: int = 0):
        super().__init__(message)
        self.code = code
        self.status = status

    @property
    def reachable(self) -> bool:
        """能连上夸克、但业务拒绝（Cookie 失效、路径不存在）——测试按钮显示黄灯。"""

        return bool(self.code) or bool(self.status)


class QuarkAuthError(QuarkError):
    """Cookie 失效：设置页要提示重新复制。"""


class QuarkSizeLimit(QuarkError):
    """单文件超过账号允许的直链上限。"""


class QuarkCapacity(QuarkError):
    """账号已经超额（32003 capacity limit）：不是这次的文件放不下，是盘现在就是满的。

    单独一个类型，是为了让上层能一眼分开「容量不足」和「真失败」：前者不该计数、
    不该判死，做一次写退避、降级成一次转一个，等副本删掉腾出空间就能接着转。
    """


# 「这块盘没空间」的几种说法：32003 是显式码，有的路径（批量转存的任务轮询）只在文案里讲
CAPACITY_WORDS = (
    "capacity limit",
    "空间不足",
    "容量不足",
    "空间已满",
    "空间不够",
    "容量已满",
    "剩余空间不足",
    "no space",
    "out of space",
    "not enough space",
    "insufficient space",
    "insufficient storage",
    "storage full",
    "space limit",
    # 码值也当词匹配：阿里云盘超配额/单文件超过盘容量时回的就是这两个码
    "quotaexhausted",
    "forbiddenfilesizeexceeded",
    # 这三家的错误 message 里只要出现 quota，实际含义都是配额不够（不是限流）
    "quota",
)


def is_capacity_error(message: Any = "", code: Any = 0) -> bool:
    """这句错是不是「账号没空间」——上层据此退避等待，而不是判失败。"""

    if str(code) == "32003":
        return True
    low = str(message or "").lower()
    return any(word in low for word in CAPACITY_WORDS)


def _brief(payload: Any, limit: int = 500) -> str:
    try:
        text = json.dumps(payload, ensure_ascii=False)
    except (TypeError, ValueError):
        text = str(payload)
    return text if len(text) <= limit else text[:limit] + "…"


def _ok(data: dict[str, Any]) -> bool:
    """夸克的成功判定：code 与 status 至少有一个存在，且都表示成功。"""

    code = data.get("code")
    status = data.get("status")
    if code is None and status is None:
        return False
    return code in (0, None) and status in (200, None)


def unescape_quark_name(text: str) -> str:
    return html.unescape(text or "")


def split_cookie(cookie: str) -> dict[str, str]:
    """`a=1; b=2` → {a: 1, b: 2}。解析失败的那些段原样丢掉，不影响别的键。"""

    pairs: dict[str, str] = {}
    for part in (cookie or "").split(";"):
        name, sep, value = part.partition("=")
        name = name.strip()
        if sep and name:
            pairs[name] = value.strip()
    return pairs


def join_cookie(pairs: dict[str, str]) -> str:
    return "; ".join(f"{name}={value}" for name, value in pairs.items())


def download_headers(cookie: str) -> dict[str, str]:
    """交给 aria2 的头。夸克直链三样都校验，缺一样就是 403。

    这里的 Cookie 必须是**取链那一刻**的那份：直链的 `auth_key` 是按服务端当次
    下发的 `__puus` 签的，拿旧 Cookie 去下，CDN 一律回 412 Precondition Failed
    （Tengine 的提示，跟 403 不是一个意思）。所以调用方要用 `client.cookie`，
    别用配置里存的那份——见 `QuarkClient._absorb_cookies`。
    """

    return {
        "Cookie": cookie,
        "Referer": REFERER,
        "User-Agent": DESKTOP_UA,
    }


HINTS = (
    (
        ("空间不足", "容量不足", "空间已满", "no space", "out of space", "capacity limit", "32003"),
        "自己网盘空间不够（已超配额）：清一下回收站，或等转存副本下载完删掉再试",
    ),
    (("频繁", "限流", "too many", "rate limit", "429"), "夸克在限流：等几分钟再试，别连着刷"),
    (("已失效", "失效", "被取消", "不存在", "已删除", "not found"), "分享或文件可能已失效：回浏览器重新复制一次链接"),
    (("登录", "cookie", "auth", "未授权", "unauthorized"), text.COOKIE_EXPIRED),
)


def explain_quark_error(message: Any = "", code: Any = None, status: Any = None) -> str:
    text = str(message or "").lower()
    for keys, hint in HINTS:
        if any(key.lower() in text for key in keys):
            return hint
    if status == 429 or code == 429:
        return HINTS[1][1]
    return ""


class QuarkClient:
    """一个网盘账号（一份 Cookie）一个实例。"""

    def __init__(
        self,
        cookie: str,
        *,
        root_fid: str = "0",
        base_url: str = QUARK_BASE,
        timeout: float = 20.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ):
        self.cookie = cookie.strip()
        # 拆成键值对存着：夸克会在响应里刷新 `__puus`，得能就地改某几个键
        self._pairs = split_cookie(self.cookie)
        self.root_fid = root_fid or "0"
        self.base_url = base_url.rstrip("/")
        self._client = httpx.AsyncClient(
            timeout=timeout,
            transport=transport,
            follow_redirects=True,
            headers={
                "Cookie": self.cookie,
                "User-Agent": DESKTOP_UA,
                "Referer": REFERER,
                "Content-Type": "application/json",
            },
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    # ---- 协议层 -------------------------------------------------------
    def _absorb_cookies(self, response: httpx.Response) -> None:
        """把响应里的 Set-Cookie 并进 `self.cookie`（当前请求已经发完，只管下一次）。

        夸克取直链时会顺手刷新 `__puus`，而这条直链的 `auth_key` 就是按新值签的：
        继续拿旧 Cookie 去下，CDN 回 412。`__puus` 只在它自己觉得该换的时候才换，
        平时是同一个值，所以这里没有抖动成本。
        """

        changed = False
        for item in response.cookies.jar:
            if self._pairs.get(item.name) != item.value:
                self._pairs[item.name] = item.value
                changed = True
        if changed:
            self.cookie = join_cookie(self._pairs)
            self._client.headers["Cookie"] = self.cookie

    async def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        body: dict[str, Any] | None = None,
        base: str | None = None,
    ) -> Any:
        url = f"{base or self.base_url}{path}"
        try:
            response = await self._client.request(method, url, params=params, json=body)
        except httpx.HTTPError as exc:
            raise QuarkError(text.cant_connect_quark(exc)) from exc
        self._absorb_cookies(response)
        if response.status_code >= 400:
            raise QuarkError(
                f"夸克返回 HTTP {response.status_code}", status=response.status_code
            )
        try:
            data = response.json()
        except ValueError as exc:
            raise QuarkError("夸克返回了非 JSON 内容", status=response.status_code) from exc
        if not _ok(data):
            code = int(data.get("code") or 0)
            message = str(data.get("message") or "") or _brief(data)
            if code in AUTH_CODES or "登录" in message or "cookie" in message.lower():
                raise QuarkAuthError(
                    f"Cookie 失效或没填全（{message}）", code=code, status=response.status_code
                )
            hint = explain_quark_error(message, code, response.status_code)
            if is_capacity_error(message, code):
                raise QuarkCapacity(
                    f"夸克报错 {code}：{message}" + (f"（{hint}）" if hint else ""),
                    code=code,
                    status=response.status_code,
                )
            raise QuarkError(
                f"夸克报错 {code}：{message}" + (f"（{hint}）" if hint else ""),
                code=code,
                status=response.status_code,
            )
        return data.get("data")

    # ---- 读接口 -------------------------------------------------------
    async def list_dir(self, fid: str) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        for page in range(1, MAX_PAGES + 1):
            data = await self._request(
                "GET",
                "/1/clouddrive/file/sort",
                params={
                    "pr": "ucpro",
                    "fr": "pc",
                    "uc_param_str": "",
                    "pdir_fid": fid,
                    "_page": page,
                    "_size": PAGE_SIZE,
                    "_fetch_total": "1",
                    "_sort": "file_type:asc,file_name:asc",
                },
            )
            chunk = list((data or {}).get("list") or [])
            items.extend(chunk)
            if len(chunk) < PAGE_SIZE:
                break
        return items

    async def find_fid(self, rel_path: str, base: str | None = None) -> tuple[str, int]:
        """把 `剧集/S01E01.mkv` 这样的相对路径换成 (fid, size)。"""

        parts = [p for p in str(rel_path or "").replace("\\", "/").split("/") if p]
        if not parts:
            raise QuarkError("路径为空，没有文件可取")
        fid = base or self.root_fid
        size = 0
        for index, part in enumerate(parts):
            found = None
            for item in await self.list_dir(fid):
                if unescape_quark_name(str(item.get("file_name") or "")) == part:
                    found = item
                    break
            if found is None:
                where = "/".join(parts[: index + 1])
                raise QuarkError(text.quark_not_found(where))
            is_dir = bool(found.get("dir"))
            if index < len(parts) - 1:
                if not is_dir:
                    raise QuarkError(f"夸克盘上 {part!r} 不是目录")
                fid = str(found.get("fid") or "")
                continue
            if is_dir:
                raise QuarkError(f"夸克盘上 {part!r} 是目录，直链只能取单个文件")
            fid = str(found.get("fid") or "")
            size = int(found.get("size") or 0)
        return fid, size

    async def download_url(self, fid: str) -> str:
        """一次性直链。两个 base 依次试——主站返回空时备用站常常还有。"""

        last: QuarkError | None = None
        for base in (self.base_url, QUARK_BASE_FALLBACK):
            try:
                data = await self._request(
                    "POST",
                    "/1/clouddrive/file/download",
                    params={"pr": "ucpro", "fr": "pc"},
                    body={"fids": [fid]},
                    base=base,
                )
            except QuarkSizeLimit:
                raise
            except QuarkError as exc:
                if exc.code == TOO_LARGE_CODE:
                    # 23018 = 单文件超过账号上限，换 base 也没用
                    raise QuarkSizeLimit(
                        "这个文件超过账号允许的直链大小（夸克限制 50GB 上下），请到网盘页把这个盘的「下载链接提供方」改成「OpenList」",
                        code=exc.code,
                    ) from exc
                last = exc
                continue
            for item in list(data or []):
                url = str(item.get("download_url") or "")
                if url:
                    return url
            last = QuarkError("夸克没有返回 download_url")
        raise last or QuarkError("夸克没有返回 download_url")

    async def capacity(self) -> tuple[int, int]:
        """(总量, 已用) 字节。

        这就是 32003 判的那个数：夸克只看「账号当前是否已经超额」，不看这次文件放不放得
        下。它比 OpenList 的 `mount_details` 快得多——实测删掉一个副本 1 秒内就变，而
        OpenList 会滞后一分钟以上（2026-12-05 实测），所以容量判断优先问这里。
        """

        data = await self._request(
            "GET", "/1/clouddrive/member", params={"pr": "ucpro", "fr": "pc", "uc_param_str": ""}
        )
        total = int(data.get("total_capacity") or 0)
        used = int(data.get("use_capacity") or 0)
        if not total and not used:
            raise QuarkError("夸克没有返回容量")
        return total, used

    # ---- 分享（转存） --------------------------------------------------
    # 夸克的分享不是"给个直链就能下"：得先用 stoken 认出分享，把文件转存成
    # 自己网盘里的副本（拿到自己的 fid），才能对它要下载直链。转存是整份复制的，
    # 所以每转一份就多占一份配额——这也是"下完就删副本"的由来。
    async def share_token(self, share_id: str, pwd: str = "") -> str:
        data = await self._request(
            "POST",
            "/1/clouddrive/share/sharepage/token",
            params={"pr": "ucpro", "fr": "pc", "uc_param_str": ""},
            body={"pwd_id": share_id, "passcode": pwd or ""},
        )
        token = str((data or {}).get("stoken") or "")
        if not token:
            raise QuarkError("夸克没有返回分享票据（stoken），链接或提取码可能不对")
        return token

    async def share_detail(
        self, share_id: str, stoken: str, pdir_fid: str = "0"
    ) -> dict[str, Any]:
        return await self._request(
            "GET",
            "/1/clouddrive/share/sharepage/detail",
            params={
                "pr": "ucpro",
                "fr": "pc",
                "uc_param_str": "",
                "ver": "2",
                "pwd_id": share_id,
                "stoken": stoken,
                "pdir_fid": pdir_fid,
                "force": "0",
                "_page": 1,
                "_size": PAGE_SIZE,
                "_fetch_banner": "0",
                "_fetch_share": "1",
                "_fetch_total": "1",
                "_sort": "file_type:asc,file_name:asc",
            },
        ) or {}

    async def share_root(self, share_id: str, stoken: str) -> tuple[str, str]:
        """分享的 (标题, 根 fid)。标题用来给任务起名，根 fid 用来往下翻。"""

        data = await self.share_detail(share_id, stoken)
        share = data.get("share") or {}
        title = unescape_quark_name(str(share.get("title") or "")).strip()
        fids = [str(fid) for fid in (share.get("fid_list") or []) if fid]
        return title, (fids[0] if fids else "0")

    async def share_locate(self, share_id: str, stoken: str, fid: str) -> dict[str, Any] | None:
        """在分享**顶层**里找 fid：返回 {"name", "dir"}；更深一层的返回 None。

        用来判断链接指的那个 fid 是目录还是文件（是文件就只下它自己）。
        """

        if not fid:
            return None
        data = await self.share_detail(share_id, stoken)
        for item in data.get("list") or []:
            if str(item.get("fid") or "") == fid:
                return {
                    "name": unescape_quark_name(str(item.get("file_name") or "")),
                    "dir": bool(item.get("dir")),
                }
        return None

    @staticmethod
    def _share_item(rel_path: str, item: dict[str, Any]) -> dict[str, Any]:
        return {
            "rel_path": rel_path,
            "name": unescape_quark_name(str(item.get("file_name") or "")),
            "size": int(item.get("size") or 0),
            "share_fid": str(item.get("fid") or ""),
            "share_token": str(
                item.get("share_fid_token")
                or item.get("fid_token")
                or item.get("share_file_token")
                or ""
            ),
        }

    async def walk_share(
        self, share_id: str, stoken: str, *, root_fid: str = "0", max_files: int = 5000
    ) -> list[dict[str, Any]]:
        """递归列出分享里的文件（先列出目录再进子目录，避免深了递归爆栈）。"""

        files: list[dict[str, Any]] = []
        queue: list[tuple[str, str]] = [(root_fid, "")]
        while queue:
            fid, rel_dir = queue.pop(0)
            page = 1
            while True:
                url = f"/1/clouddrive/share/sharepage/detail"
                data = await self._request(
                    "GET",
                    url,
                    params={
                        "pr": "ucpro",
                        "fr": "pc",
                        "uc_param_str": "",
                        "ver": "2",
                        "pwd_id": share_id,
                        "stoken": stoken,
                        "pdir_fid": fid,
                        "force": "0",
                        "_page": page,
                        "_size": PAGE_SIZE,
                        "_fetch_banner": "0",
                        "_fetch_share": "0",
                        "_fetch_total": "1",
                        "_sort": "file_type:asc,file_name:asc",
                    },
                ) or {}
                chunk = list(data.get("list") or [])
                for item in chunk:
                    name = unescape_quark_name(str(item.get("file_name") or ""))
                    child = f"{rel_dir}/{name}".strip("/")
                    if item.get("dir"):
                        queue.append((str(item.get("fid") or ""), child))
                    else:
                        files.append(self._share_item(child, item))
                        if len(files) >= max_files:
                            return files
                if len(chunk) < PAGE_SIZE:
                    break
                page += 1
        return files

    async def create_dir(self, pdir_fid: str, name: str) -> str:
        data = await self._request(
            "POST",
            "/1/clouddrive/file",
            params={"pr": "ucpro", "fr": "pc", "uc_param_str": ""},
            body={"pdir_fid": pdir_fid, "file_name": name, "dir_path": "", "dir_init_lock": False},
        )
        fid = str((data or {}).get("fid") or "")
        if not fid:
            raise QuarkError(f"创建网盘目录失败：{name}")
        return fid

    async def ensure_dir(self, pdir_fid: str, rel_dir: str) -> str:
        """逐级确保目录存在，返回最深那一级的 fid（已存在就复用）。"""

        cur = pdir_fid or self.root_fid
        for part in [p for p in str(rel_dir or "").replace("\\", "/").split("/") if p]:
            found = None
            for item in await self.list_dir(cur):
                if bool(item.get("dir")) and unescape_quark_name(str(item.get("file_name") or "")) == part:
                    found = str(item.get("fid") or "")
                    break
            cur = found or await self.create_dir(cur, part)
        return cur

    async def _wait_task(self, task_id: str, *, timeout: float = 300.0, interval: float = 0.5) -> dict[str, Any]:
        """等一个异步任务（转存 / 删除都会给 task_id），返回 data 节点。"""

        import asyncio
        import time

        deadline = time.monotonic() + max(timeout, 1.0)
        while time.monotonic() < deadline:
            await asyncio.sleep(interval)
            data = await self._request(
                "GET",
                "/1/clouddrive/task",
                params={
                    "task_id": task_id,
                    "retry_index": 0,
                    "pr": "ucpro",
                    "fr": "pc",
                    "uc_param_str": "__dt",
                },
            ) or {}
            status = data.get("status")
            if status == 2:
                return data
            if status == 3:
                brief = _brief(data)
                hint = explain_quark_error(brief)
                if "32003" in brief or "capacity limit" in brief.lower():
                    raise QuarkCapacity(
                        f"夸克任务失败：{brief}" + (f"（{hint}）" if hint else "")
                    )
                raise QuarkError(f"夸克任务失败：{brief}" + (f"（{hint}）" if hint else ""))
        raise QuarkError(f"等夸克任务超时（{timeout:.0f} 秒）：{task_id}")

    async def save_share(
        self, share_id: str, stoken: str, items: list[dict[str, Any]], to_fid: str
    ) -> list[str]:
        """把分享里的文件转存到自己的目录，返回新副本的 fid 列表。"""

        body = {
            "fid_list": [str(item["share_fid"]) for item in items],
            "fid_token_list": [str(item.get("share_token") or "") for item in items],
            "to_pdir_fid": to_fid,
            "pwd_id": share_id,
            "stoken": stoken,
            "pdir_fid": "0",
            "scene": "copy",
        }
        params = {"pr": "ucpro", "fr": "pc", "uc_param_str": "__dt"}
        data = await self._request(
            "POST", "/1/clouddrive/share/sharepage/save", params=params, body=body
        ) or {}
        task_id = str(data.get("task_id") or "")
        if task_id:
            done = await self._wait_task(task_id)
            save_as = done.get("save_as") or {}
            fids = save_as.get("save_as_top_fids") or save_as.get("save_as_fids") or []
            return [str(fid) for fid in fids if fid]
        return [str(item.get("fid")) for item in (data.get("list") or []) if item.get("fid")]

    async def delete(self, fids: list[str]) -> None:
        """删自己网盘里的文件/目录（进回收站）。"""

        wanted = [str(fid) for fid in fids if fid]
        if not wanted:
            return
        data = await self._request(
            "POST",
            "/1/clouddrive/file/delete",
            params={"pr": "ucpro", "fr": "pc", "uc_param_str": ""},
            body={"action_type": 2, "filelist": wanted, "exclude_fids": []},
        ) or {}
        task_id = str(data.get("task_id") or "")
        if task_id:
            await self._wait_task(task_id)

def host_of(url: str) -> str:
    return urlsplit(url).netloc


def quoted_path(path: str) -> str:
    return quote(path, safe="/")
