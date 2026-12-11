from __future__ import annotations

import secrets
from typing import Any
from urllib.parse import urlencode

import httpx

from .quark_api import QUARK_BASE_FALLBACK, REFERER

CLIENT_ID = "532"
UC_BIZ_STR = "S:custom|OPT:SAREA@0|OPT:IMMERSIVE@1|OPT:BACK_BTN_STYLE@0"
TOKEN_URL = "https://uop.quark.cn/cas/ajax/getTokenForQrcodeLogin"
POLL_URL = "https://uop.quark.cn/cas/ajax/getServiceTicketByQrcodeToken"
SCAN_PAGE = "https://su.quark.cn/4_eMHBJ"

RESP_OK = 2000000
RESP_WAITING = 50004001
RESP_EXPIRED = (50004002, 50004003)

BROWSER_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)

EXCHANGE_STEPS: tuple[tuple[str, dict[str, str]], ...] = (
    ("https://uop.quark.cn/", {}),
    ("https://pan.quark.cn/", {}),
    ("https://pan.quark.cn/account/info", {"st": "{ticket}", "lw": "scan"}),
    ("https://pan.quark.cn/account/user_login_method_info", {"fr": "pc", "platform": "pc"}),
    ("https://drive-pc.quark.cn/1/clouddrive/auth/pc/flush", {"pr": "ucpro", "fr": "pc", "uc_param_str": ""}),
)

COOKIE_WARM_STEPS = (
    "https://pan.quark.cn/",
    "https://pan.quark.cn/list",
    "https://drive-pc.quark.cn/",
)

COOKIE_PRIORITY = (
    "__pus", "__puus", "__kp", "__uid", "kps", "sign", "vcode",
    "web-grey-id", "web-grey-id.sig",
)


def _request_id() -> str:
    return secrets.token_hex(16)


def headers() -> dict[str, str]:
    return {
        "User-Agent": BROWSER_UA,
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        "Referer": REFERER,
        "Origin": "https://pan.quark.cn",
        "Cache-Control": "no-cache",
    }


def build_scan_content(token: str) -> str:
    query = urlencode({
        "token": token,
        "client_id": CLIENT_ID,
        "ssb": "weblogin",
        "uc_param_str": "",
        "uc_biz_str": UC_BIZ_STR,
    })
    return f"{SCAN_PAGE}?{query}"


def cookie_pairs(header: str) -> dict[str, str]:
    pairs: dict[str, str] = {}
    for part in str(header or "").split(";"):
        if "=" not in part:
            continue
        name, value = part.split("=", 1)
        name, value = name.strip(), value.strip()
        if name and value:
            pairs[name] = value
    return pairs


def join_cookie_pairs(pairs: dict[str, str]) -> str:
    ordered = [n for n in COOKIE_PRIORITY if n in pairs and not n.startswith("_UP_")]
    ordered += [n for n in pairs if n not in ordered and not n.startswith("_UP_")]
    return "; ".join(f"{name}={pairs[name]}" for name in ordered)


def jar_cookies(client: httpx.AsyncClient) -> dict[str, str]:
    picked: dict[str, str] = {}
    for item in client.cookies.jar:
        domain = str(getattr(item, "domain", "") or "")
        name = str(getattr(item, "name", "") or "")
        value = str(getattr(item, "value", "") or "")
        if "quark.cn" not in domain or not name or not value or name.startswith("_UP_"):
            continue
        picked[name] = value
    return picked


async def create_token(timeout: float = 10.0) -> str:
    async with httpx.AsyncClient(timeout=timeout, headers=headers()) as client:
        resp = await client.get(
            TOKEN_URL,
            params={"client_id": CLIENT_ID, "v": "1.2", "request_id": _request_id()},
        )
    payload = resp.json()
    if payload.get("status") != 2000000:
        raise RuntimeError(f"申请二维码失败：{payload.get('message') or payload}")
    token = str(((payload.get("data") or {}).get("members") or {}).get("token") or "")
    if not token:
        raise RuntimeError("申请二维码失败：响应缺少 token")
    return token


async def poll_ticket(token: str, timeout: float = 10.0) -> dict[str, Any]:
    async with httpx.AsyncClient(timeout=timeout, headers=headers()) as client:
        resp = await client.get(
            POLL_URL,
            params={
                "client_id": CLIENT_ID,
                "v": "1.2",
                "token": token,
                "request_id": _request_id(),
            },
        )
    return resp.json()


async def exchange_ticket(ticket: str, timeout: float = 10.0) -> tuple[str, str]:
    nickname = ""
    async with httpx.AsyncClient(timeout=timeout, follow_redirects=True, headers=headers()) as client:
        for url, params in EXCHANGE_STEPS:
            query = {k: (ticket if v == "{ticket}" else v) for k, v in params.items()}
            try:
                resp = await client.get(url, params=query or None)
            except Exception:  # noqa: BLE001
                continue
            if url.endswith("/account/info") and resp.status_code == 200:
                try:
                    data = resp.json().get("data") or {}
                    nickname = str(data.get("nickname") or data.get("nick_name") or "")
                except Exception:  # noqa: BLE001
                    pass
        pairs = jar_cookies(client)
    if "__puus" not in pairs:
        return "", ""
    return join_cookie_pairs(pairs), nickname


async def warm_cookie(cookie: str, timeout: float = 10.0) -> str:
    pairs = cookie_pairs(cookie)
    if not pairs:
        return ""
    async with httpx.AsyncClient(timeout=timeout, follow_redirects=True, headers=headers()) as client:
        for name, value in pairs.items():
            client.cookies.set(name, value, domain=".quark.cn")
        for url in COOKIE_WARM_STEPS:
            try:
                await client.get(url)
            except Exception:  # noqa: BLE001
                continue
        pairs.update(jar_cookies(client))
    return join_cookie_pairs(pairs)


async def check_cookie(cookie: str, timeout: float = 10.0) -> dict[str, Any]:
    async with httpx.AsyncClient(timeout=timeout, headers={**headers(), "Cookie": cookie}) as client:
        resp = await client.get(
            f"{QUARK_BASE_FALLBACK}/1/clouddrive/file/sort",
            params={
                "pr": "ucpro", "fr": "pc", "uc_param_str": "", "pdir_fid": "0",
                "_page": 1, "_size": 1, "_fetch_total": 0,
            },
        )
    payload = resp.json()
    return {
        "status": resp.status_code,
        "code": payload.get("code"),
        "status_field": payload.get("status"),
        "message": payload.get("message") or "",
    }
