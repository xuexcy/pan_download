
import time
from typing import Any

from fastapi import APIRouter

from ..api.aria2_api import Aria2Client, Aria2Error
from ..api.openlist_api import OpenListClient, OpenListError
from ..infra import settings, text
from ..infra.config import Config
from ..pool.quark_account import QuarkAccount
from .common import AppState, stamp


def build(state: AppState, cfg: Config) -> APIRouter:
    router = APIRouter()

    async def _openlist_health(base_url: str, token: str, timeout: float) -> dict[str, Any]:
        client = OpenListClient(base_url, token, timeout)
        try:
            info = await client.probe()
        except OpenListError as exc:
            level = "yellow" if exc.reachable else "red"
            href = "连上了，但这套地址/token 用不了" if exc.reachable else "连不上"
            return {"level": level, "ok": False, "message": f"{href}：{exc}"}
        except Exception as exc:
            return {"level": "red", "ok": False, "message": f"连不上：{exc}"}
        finally:
            await client.aclose()
        if not info["count"]:
            return {"level": "yellow", "ok": True, "message": "连上了，但一个挂载都没有（OpenList 里还没加存储？）"}
        if not token:
            return {"level": "yellow", "ok": True, "message": "能读，但没配 token（游客或匿名，可能随时被拒）"}
        return {"level": "green", "ok": True, "message": "连接测试通过", "mounts": info["count"]}

    @router.get("/api/health/openlist")
    async def health_openlist_get() -> dict[str, Any]:
        return stamp(await _openlist_health(state.cfg.openlist_base_url, state.cfg.openlist_token, state.cfg.openlist_timeout))

    @router.post("/api/health/openlist")
    async def health_openlist(body: dict[str, Any] | None = None) -> dict[str, Any]:
        body = body or {}
        base_url = str(body.get("base_url") or state.cfg.openlist_base_url).strip().rstrip("/")
        token = body.get("token")
        if token is None or settings.is_mask(token, state.cfg.openlist_token):
            token = state.cfg.openlist_token
        if not base_url:
            return {"level": "red", "ok": False, "message": "先填 OpenList 地址"}
        timeout = float(body.get("timeout") or state.cfg.openlist_timeout)
        return stamp(await _openlist_health(base_url, str(token), timeout))

    @router.post("/api/health/quark")
    async def health_quark(body: dict[str, Any] | None = None) -> dict[str, Any]:
        return stamp(await _quark_health(body))

    async def _quark_health(body: dict[str, Any] | None) -> dict[str, Any]:
        body = body or {}
        key = str(body.get("key") or "").strip()
        existing = state.cfg.drives.get(key)
        cookie = body.get("cookie")
        if cookie in (None, "") or (existing and settings.is_mask(cookie, existing.cookie)):
            cookie = existing.cookie if existing else ""
        if not cookie:
            return {"level": "red", "ok": False, "message": text.FILL_QUARK_COOKIE}
        if existing and existing.provider_code != "quark":
            return {"level": "yellow", "ok": False, "message": text.NO_DIRECT}
        root_fid = str(body.get("root_fid") or (existing.root_fid if existing else "0")).strip() or "0"
        client = QuarkAccount.open(
            key or "quark", cookie, root_fid=root_fid, timeout=state.cfg.openlist_timeout
        )
        try:
            return await client.ping(existing.mount if existing else "")
        except QuarkAuthError as exc:
            return {"level": "yellow", "ok": False, "message": f"Cookie 用不了：{exc}"}
        except QuarkError as exc:
            level = "yellow" if exc.reachable else "red"
            return {"level": level, "ok": False, "message": str(exc)}
        except Exception as exc:
            return {"level": "red", "ok": False, "message": text.cant_connect_quark(exc)}
        finally:
            await client.aclose()

    @router.get("/api/health/aria2s")
    async def health_aria2_all() -> dict[str, Any]:
        items = []
        for name, conf in state.cfg.aria2.items():
            res = await _aria2_health(conf.rpc_url, conf.secret, conf.timeout)
            items.append({"name": name, "default": name == state.cfg.default_aria2, **stamp(res)})
        return stamp({"default": state.cfg.default_aria2, "items": items})

    @router.get("/api/health/aria2")
    async def health_aria2_get(name: str = "") -> dict[str, Any]:
        conf = state.cfg.aria2.get(name or state.cfg.default_aria2)
        if not conf:
            return stamp({"level": "red", "ok": False, "message": f"没有 aria2 {name!r}"})
        return stamp(await _aria2_health(conf.rpc_url, conf.secret, conf.timeout))

    async def _aria2_health(rpc_url: str, secret: str, timeout: float) -> dict[str, Any]:
        if not rpc_url:
            return {"level": "red", "ok": False, "message": "先填 RPC 地址"}
        client = Aria2Client(rpc_url, secret, timeout)
        try:
            version = await client.version()
            stat = await client.global_stat()
            told = await client.tell_active()
        except Aria2Error as exc:
            text = str(exc)
            level = "yellow" if ("Unauthorized" in text or "auth" in text.lower()) else "red"
            return {"level": level, "ok": False, "message": text}
        except Exception as exc:
            return {"level": "red", "ok": False, "message": str(exc)}
        finally:
            await client.aclose()
        speed = int(stat.get("downloadSpeed") or 0) / 1e6
        return {
            "level": "green",
            "ok": True,
            "message": f"aria2 {version.get('version')}，速度 {speed:.2f} MB/s，活跃 {len(told)}，等待 {stat.get('numWaiting')}",
            "version": version.get("version"),
        }

    @router.post("/api/health/aria2")
    async def health_aria2(body: dict[str, Any] | None = None) -> dict[str, Any]:
        body = body or {}
        name = str(body.get("name") or state.cfg.default_aria2)
        conf = state.cfg.aria2.get(name)
        rpc_url = str(body.get("rpc_url") or (conf.rpc_url if conf else "")).strip()
        secret = body.get("secret")
        if conf and (secret is None or settings.is_mask(secret, conf.secret)):
            secret = conf.secret
        timeout = float(body.get("timeout") or (conf.timeout if conf else 15.0))
        return stamp(await _aria2_health(rpc_url, str(secret or ""), timeout))

    
    return router
