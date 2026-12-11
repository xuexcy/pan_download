"""网盘扫码登录的 HTTP 接口：建码 → 轮询 → 一次性取回凭据。

阿里云盘、天翼云盘、移动云盘都已接通（协议分别来自飞牛应用、社区项目与本机 NAS 上的应用）。
凭据只在 ``claim`` 这一步以明文出现一次，交给页面填回那一行再走既有的保存路径；
轮询响应里永远只有掩码。
"""

from __future__ import annotations

import logging
from typing import Any

from fastapi import APIRouter, HTTPException

from ..pool.aliyun_login import AliyunQrLogin
from ..pool.tianyi_login import TianyiQrLogin
from ..pool.yiyun_login import YiyunQrLogin
from ..api.providers import label_of
from ..infra import session_store
from ..infra.config import Config
from ..api.shares import normalize_provider
from .common import AppState

log = logging.getLogger(__name__)

QR_ONLY = ("aliyun", "tianyi", "mobile")


def _not_wired(provider: str) -> str:
    label = label_of(provider)
    return (
        f"{label}的扫码登录还没接：现在阿里云盘、天翼云盘、移动云盘可以扫码；"
        f"{label}先用「网盘账号」那一行的 Cookie。"
    )


async def _probe_yiyun(got: dict[str, Any]) -> str:
    from ..pool.yiyun_account import YiyunAccount

    account = YiyunAccount.open("mobile", str(got.get("authorization") or ""))
    try:
        result = await account.ping()
        return str(result.get("message") or "授权可用")
    except Exception as exc:  # noqa: BLE001
        return f"授权拿到了，但列目录没通：{exc}"
    finally:
        await account.aclose()


async def _probe_tianyi(got: dict[str, Any]) -> str:
    """刚扫完码就验一次：会话能不能列目录。失败也只回一句人话，不影响保存。"""

    from ..pool.tianyi_account import TianyiAccount

    account = TianyiAccount.open(
        "tianyi",
        str(got.get("access_token") or ""),
        str(got.get("refresh_token") or ""),
        session_key=str(got.get("session_key") or ""),
        session_secret=str(got.get("session_secret") or ""),
        family_session_key=str(got.get("family_session_key") or ""),
        family_session_secret=str(got.get("family_session_secret") or ""),
    )
    try:
        result = await account.ping()
        return str(result.get("message") or "会话可用")
    except Exception as exc:  # noqa: BLE001
        return f"会话拿到了，但列目录没通：{exc}"
    finally:
        await account.aclose()


def build(state: AppState, cfg: Config) -> APIRouter:
    router = APIRouter()
    aliyun: AliyunQrLogin = getattr(state, "aliyun_login", None) or AliyunQrLogin(log)
    state.aliyun_login = aliyun  # type: ignore[attr-defined]
    tianyi: TianyiQrLogin = getattr(state, "tianyi_login", None) or TianyiQrLogin(log)
    state.tianyi_login = tianyi  # type: ignore[attr-defined]
    yiyun: YiyunQrLogin = getattr(state, "yiyun_login", None) or YiyunQrLogin(log)
    state.yiyun_login = yiyun  # type: ignore[attr-defined]

    def _flow(provider: str) -> AliyunQrLogin | TianyiQrLogin | YiyunQrLogin:
        code = normalize_provider(provider)
        if code not in QR_ONLY:
            raise HTTPException(status_code=501, detail=_not_wired(code))
        if code == "mobile":
            return yiyun
        return tianyi if code == "tianyi" else aliyun

    @router.post("/api/netdisk/login/{provider}/start")
    async def start(provider: str) -> dict[str, Any]:
        flow = _flow(provider)
        try:
            return await flow.start()
        except Exception as exc:  # noqa: BLE001 - 外网/解析失败都给页面一句人话
            reason = str(exc).strip() or type(exc).__name__
            log.warning("申请网盘二维码失败（%s）：%s: %s", provider, type(exc).__name__, reason)
            raise HTTPException(status_code=502, detail=f"申请二维码失败：{reason}") from exc

    @router.get("/api/netdisk/login/{provider}/{session_id}")
    async def poll(provider: str, session_id: str) -> dict[str, Any]:
        flow = _flow(provider)
        payload = await flow.status(session_id)
        if payload is None:
            raise HTTPException(status_code=404, detail="这个二维码已经过期了，请重新生成")
        return payload

    @router.delete("/api/netdisk/login/{provider}/{session_id}")
    async def cancel(provider: str, session_id: str) -> dict[str, Any]:
        await _flow(provider).cancel(session_id)
        return {"ok": True}

    @router.post("/api/netdisk/login/{provider}/{session_id}/claim")
    async def claim(provider: str, session_id: str) -> dict[str, Any]:
        got = await _flow(provider).claim(session_id)
        if not got:
            raise HTTPException(status_code=400, detail="还没有确认登录，或者凭据已经领过了")
        if normalize_provider(provider) == "tianyi" and got.get("session_key"):
            session_store.save("tianyi", got)
            got["probe"] = await _probe_tianyi(got)
        if normalize_provider(provider) == "mobile":
            got["probe"] = await _probe_yiyun(got)
        return {"ok": True, **got}

    return router
