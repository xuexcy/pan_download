"""对取到的直链做一次"能不能被 aria2 吃"的体检。

只看一件事：**服务端认不认 Range**。aria2 的多连接是从 Range 来的，不支持 Range 的直链
只能单连接，而且续传/换链都不可靠——这是接新网盘时最先该测的东西。
"""

from __future__ import annotations

import httpx


async def check_link(
    url: str,
    header: dict[str, str] | None = None,
    *,
    timeout: float = 20.0,
    transport: httpx.AsyncBaseTransport | None = None,
) -> dict:
    """只读 1 字节，避免为了探测把整个文件拉下来。"""
    headers = {str(k): str(v) for k, v in (header or {}).items() if v}
    headers["Range"] = "bytes=0-0"
    result = {
        "ok": False,
        "status": 0,
        "supports_range": False,
        "content_range": "",
        "content_type": "",
        "bytes": 0,
        "error": "",
    }
    try:
        async with httpx.AsyncClient(timeout=timeout, follow_redirects=True, transport=transport) as client:
            async with client.stream("GET", url, headers=headers) as resp:
                result["status"] = resp.status_code
                result["content_range"] = resp.headers.get("content-range", "")
                result["content_type"] = resp.headers.get("content-type", "")
                result["supports_range"] = resp.status_code == 206 and "bytes" in result["content_range"]
                if resp.status_code < 400:
                    try:
                        async for chunk in resp.aiter_raw():
                            result["bytes"] = len(chunk)
                            break
                    except (httpx.HTTPError, httpx.StreamError):
                        # 头都对但读不出字节（重定向到奇怪的地方、服务端提前断开）
                        result["bytes"] = -1
                else:
                    result["error"] = f"HTTP {resp.status_code}"
    except httpx.HTTPError as exc:
        result["error"] = f"{type(exc).__name__}: {exc}"
    # 200 + 有内容也算能下，只是不支持多连接
    result["ok"] = result["status"] in (200, 206) and not result["error"]
    return result
