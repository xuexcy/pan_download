from __future__ import annotations

import base64
import binascii
import json
from typing import Any

import httpx

GENERATE_URL = "https://passport.aliyundrive.com/newlogin/qrcode/generate.do"
QUERY_URL = "https://passport.aliyundrive.com/newlogin/qrcode/query.do"

GENERATE_PARAMS = {"appName": "aliyun_drive", "fromSite": "52", "appEntrance": "web"}
QUERY_PARAMS = {"appName": "aliyun_drive", "fromSite": "52", "_bx-v": "2.0.31"}

BROWSER_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)


def headers() -> dict[str, str]:
    return {
        "User-Agent": BROWSER_UA,
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        "Referer": "https://www.aliyundrive.com/",
        "Origin": "https://www.aliyundrive.com",
        "Cache-Control": "no-cache",
    }


def decode_biz_ext(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    text = str(raw or "").strip()
    if not text:
        return {}
    for candidate in (text, text.strip('"')):
        blob = candidate.replace("\\/", "/")
        try:
            payload = base64.b64decode(blob, validate=False)
        except (binascii.Error, ValueError):
            continue
        for encoding in ("gb18030", "utf-8"):
            try:
                data = json.loads(payload.decode(encoding))
            except (UnicodeDecodeError, json.JSONDecodeError):
                continue
            if isinstance(data, dict):
                return data
    return {}


async def generate(timeout: float = 10.0) -> dict[str, Any]:
    async with httpx.AsyncClient(timeout=timeout, headers=headers()) as client:
        resp = await client.get(GENERATE_URL, params=GENERATE_PARAMS)
    payload = resp.json()
    return (payload.get("content") or {}).get("data") or {}


async def query(t: str, ck: str, timeout: float = 10.0) -> dict[str, Any]:
    async with httpx.AsyncClient(timeout=timeout, headers=headers()) as client:
        resp = await client.post(QUERY_URL, params=QUERY_PARAMS, data={"t": t, "ck": ck})
    payload = resp.json()
    return (payload.get("content") or {}).get("data") or {}
