from __future__ import annotations

import json
import random
import re
import time
from typing import Any
from urllib.parse import urlencode

import httpx

WEB_URL = "https://cloud.189.cn"
AUTH_URL = "https://open.e.189.cn"
API_URL = "https://api.cloud.189.cn"

APP_ID = "8025431004"
CLIENT_TYPE = "10020"
PC = "TELEPC"
VERSION = "7.2.4.0"
CHANNEL_ID = "web_cloud.189.cn"
RETURN_URL = "https://m.cloud.189.cn/zhuanti/2020/loginErrorPc/index.html"

UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)


class TianyiLoginError(RuntimeError):
    def __init__(self, message: str, *, status: int = 0) -> None:
        super().__init__(message)
        self.status = status


def headers(referer: str = "") -> dict[str, str]:
    out = {
        "User-Agent": UA,
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        "Cache-Control": "no-cache",
    }
    if referer:
        out["Referer"] = referer
        out["Origin"] = AUTH_URL
    return out


def random_finger() -> str:
    alphabet = "0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ"
    return "".join(random.choice(alphabet) for _ in range(32))


def client_suffix() -> dict[str, str]:
    return {
        "clientType": PC,
        "version": VERSION,
        "channelId": CHANNEL_ID,
        "rand": f"{random.randint(0, 99999)}_{random.randint(0, 9999999999)}",
    }


def poll_date() -> str:
    d = time.localtime()
    base = time.strftime("%Y-%m-%d%H:%M:%S", d)
    return base + str(random.randint(0, 99))


def append_query(url: str, params: dict[str, Any]) -> str:
    joiner = "&" if "?" in url else "?"
    return f"{url}{joiner}{urlencode(params)}"


def form(data: dict[str, Any]) -> dict[str, str]:
    return {k: str(v) for k, v in data.items() if v is not None}


def _match(text: str, pattern: str) -> str:
    found = re.search(pattern, text or "")
    return found.group(1) if found else ""


def _int(value: Any, default: int = -1) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _last_ascii(text: str, name: str) -> str:
    best = ""
    for found in re.finditer(rf'{name}\s*=\s*["\']([^"\']*)["\']', text or ""):
        value = found.group(1)
        if value.isascii() and len(value) >= 8:
            best = value
    return best


async def login_entry(client: httpx.AsyncClient, *, timeout: float = 15.0) -> dict[str, str]:
    url = append_query(
        f"{WEB_URL}/api/portal/unifyLoginForPC.action",
        {
            "appId": APP_ID,
            "clientType": CLIENT_TYPE,
            "returnURL": RETURN_URL,
            "timeStamp": int(time.time() * 1000),
        },
    )
    try:
        res = await client.get(url, headers=headers(), timeout=timeout, follow_redirects=True)
    except httpx.HTTPError as exc:
        raise TianyiLoginError(f"连不上天翼登录页：{exc}") from exc
    final = str(res.url)
    lt = ""
    req_id = ""
    referer = ""
    if "/api/logbox" in final:
        query = httpx.URL(final).params
        lt = query.get("lt") or ""
        req_id = query.get("reqId") or ""
        referer = final
    body = res.text or ""
    if not lt:
        lt = _last_ascii(body, "lt")
    if not req_id:
        req_id = _last_ascii(body, "reqId")
    param_id = _last_ascii(body, "paramId")
    if not referer:
        referer = final
    if not (lt and req_id):
        raise TianyiLoginError("登录页没给出 lt / reqId（页面结构可能变了）")
    return {"lt": lt, "reqId": req_id, "paramId": param_id, "referer": referer}


async def qr_uuid(
    client: httpx.AsyncClient, entry: dict[str, str], finger: str, *, timeout: float = 15.0
) -> dict[str, str]:
    url = f"{AUTH_URL}/api/logbox/oauth2/getUUID.do"
    head = {
        **headers(entry.get("referer") or AUTH_URL),
        "REQID": entry["reqId"],
        "lt": entry["lt"],
        "user-finger": finger,
        "Content-Type": "application/x-www-form-urlencoded;charset=UTF-8",
    }
    try:
        res = await client.post(url, data=form({"appId": APP_ID}), headers=head, timeout=timeout)
    except httpx.HTTPError as exc:
        raise TianyiLoginError(f"申请二维码失败：{exc}") from exc
    try:
        data = res.json()
    except ValueError as exc:
        raise TianyiLoginError(f"申请二维码失败：不是 JSON（HTTP {res.status_code}）") from exc
    uuid = str(data.get("uuid") or "")
    enc = str(data.get("encryuuid") or "")
    if _int(data.get("result"), 0 if (uuid and enc) else -1) != 0 or not uuid or not enc:
        raise TianyiLoginError(str(data.get("msg") or "申请二维码失败"))
    return {"uuid": uuid, "encryuuid": enc}


async def qr_image(
    client: httpx.AsyncClient,
    uuid: str,
    req_id: str,
    referer: str,
    *,
    timeout: float = 15.0,
) -> tuple[bytes, str]:
    url = append_query(f"{AUTH_URL}/api/logbox/oauth2/image.do", {"uuid": uuid, "REQID": req_id})
    try:
        res = await client.get(url, headers=headers(referer), timeout=timeout)
    except httpx.HTTPError as exc:
        raise TianyiLoginError(f"取二维码图片失败：{exc}") from exc
    blob = res.content or b""
    if res.status_code != 200 or len(blob) <= 1000:
        raise TianyiLoginError("二维码图片获取失败，请刷新重试", status=res.status_code)
    return blob, res.headers.get("content-type") or "image/png"


async def qr_state(
    client: httpx.AsyncClient,
    session: dict[str, str],
    *,
    timeout: float = 15.0,
) -> dict[str, Any]:
    url = f"{AUTH_URL}/api/logbox/oauth2/qrcodeLoginState.do"
    head = {
        **headers(session.get("referer") or AUTH_URL),
        "REQID": session["reqId"],
        "lt": session["lt"],
        "user-finger": session["finger"],
        "Content-Type": "application/x-www-form-urlencoded;charset=UTF-8",
    }
    data = {
        "appId": APP_ID,
        "encryuuid": session["encryuuid"],
        "date": poll_date(),
        "uuid": session["uuid"],
        "returnUrl": RETURN_URL,
        "clientType": "1",
        "timeStamp": str(int(time.time() * 1000)),
        "cb_SaveName": "3",
        "isOauth2": "false",
        "state": "",
        "paramId": session.get("paramId") or "",
    }
    try:
        res = await client.post(url, data=form(data), headers=head, timeout=timeout)
    except httpx.HTTPError as exc:
        raise TianyiLoginError(f"轮询失败：{exc}") from exc
    try:
        payload = res.json()
    except ValueError as exc:
        raise TianyiLoginError(f"轮询失败：不是 JSON（HTTP {res.status_code}）") from exc
    return {
        "status": _int(payload.get("status"), 0),
        "message": str(payload.get("msg") or payload.get("message") or ""),
        "redirect": str(payload.get("redirectUrl") or ""),
    }


def parse_session(text: str) -> dict[str, Any]:
    def pick(source: dict[str, Any]) -> dict[str, Any]:
        return {
            "code": _int(source.get("res_code", source.get("resCode")), 0),
            "message": str(source.get("res_message") or source.get("resMsg") or ""),
            "login_name": str(source.get("loginName") or ""),
            "session_key": str(source.get("sessionKey") or ""),
            "session_secret": str(source.get("sessionSecret") or ""),
            "family_session_key": str(source.get("familySessionKey") or ""),
            "family_session_secret": str(source.get("familySessionSecret") or ""),
            "access_token": str(source.get("accessToken") or ""),
            "refresh_token": str(source.get("refreshToken") or ""),
        }

    body = (text or "").strip()
    if body.startswith("{"):
        try:
            return pick(json.loads(body))
        except ValueError:
            pass
    out = {}
    for key in (
        "res_code",
        "res_message",
        "loginName",
        "sessionKey",
        "sessionSecret",
        "familySessionKey",
        "familySessionSecret",
        "accessToken",
        "refreshToken",
    ):
        out[key] = _match(body, rf"<{key}>([^<]*)</{key}>")
    return pick(out)


async def session_by_redirect(
    client: httpx.AsyncClient, redirect_url: str, *, timeout: float = 20.0
) -> dict[str, Any]:
    url = append_query(
        f"{API_URL}/getSessionForPC.action",
        {**client_suffix(), "returnType": "JSON", "redirectURL": redirect_url},
    )
    try:
        res = await client.post(url, headers=headers(), timeout=timeout)
    except httpx.HTTPError as exc:
        raise TianyiLoginError(f"换会话失败：{exc}") from exc
    parsed = parse_session(res.text)
    if parsed["code"] != 0 or not parsed["session_key"]:
        raise TianyiLoginError(parsed["message"] or "换取登录会话失败", status=res.status_code)
    return parsed


async def refresh_access_token(
    refresh_token: str, *, timeout: float = 20.0, transport: httpx.AsyncBaseTransport | None = None
) -> dict[str, Any]:
    if not str(refresh_token or "").strip():
        raise TianyiLoginError("refresh_token 为空")
    url = f"{AUTH_URL}/api/oauth2/refreshToken.do"
    data = {
        "clientId": APP_ID,
        "refreshToken": refresh_token,
        "grantType": "refresh_token",
        "format": "json",
    }
    async with httpx.AsyncClient(transport=transport, timeout=timeout) as client:
        try:
            res = await client.post(
                url,
                data=form(data),
                headers={
                    "Content-Type": "application/x-www-form-urlencoded;charset=UTF-8",
                    "User-Agent": UA,
                },
                timeout=timeout,
            )
        except httpx.HTTPError as exc:
            raise TianyiLoginError(f"续期失败：{exc}") from exc
    try:
        payload = res.json()
    except ValueError as exc:
        raise TianyiLoginError(f"续期失败：不是 JSON（HTTP {res.status_code}）") from exc
    if _int(payload.get("result")) != 0:
        raise TianyiLoginError(str(payload.get("msg") or "refresh_token 用不了，重新扫码登录一次"))
    return {
        "access_token": str(payload.get("accessToken") or ""),
        "refresh_token": str(payload.get("refreshToken") or "") or refresh_token,
    }
