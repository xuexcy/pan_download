
import time
from typing import Any
from urllib.parse import urlsplit

from fastapi import APIRouter, HTTPException

import httpx

from ..pool import probe
from ..api.openlist_api import OpenListError
from ..api.aliyun_api import AliyunAuthError, AliyunError, AliyunNoLink
from ..api.tianyi_api import TianyiAuthError, TianyiError
from ..api.yiyun_api import YiyunError
from ..api.quark_api import QuarkAuthError, QuarkError
from ..api import providers
from ..api.shares import ShareError, parse_share, provider_label
from ..infra import settings, text
from ..pool.aliyun_account import AliyunAccount, borrowed_start
from ..pool.yiyun_account import borrowed_start as yiyun_start
from ..pool.quark_account import QuarkAccount
from ..infra.config import Config, ConfigError, build_config
from .common import AppState, quark_cookie, share_account, share_credential, share_inspect, target_of


def share_tree(files: list[dict[str, Any]]) -> list[dict[str, Any]]:
    root: dict[str, Any] = {"children": {}}
    for item in files:
        rel = str(item.get("rel_path") or "").strip("/")
        if not rel:
            continue
        cursor = root
        parts = rel.split("/")
        for part in parts[:-1]:
            node = cursor["children"].setdefault(part, {"children": {}, "files": 0, "size": 0, "dir": True})
            cursor = node
        cursor["children"][parts[-1]] = {
            "children": {},
            "dir": False,
            "size": int(item.get("size") or 0),
        }

    def fold(name: str, node: dict[str, Any], prefix: str) -> dict[str, Any]:
        rel_path = f"{prefix}/{name}" if prefix else name
        kids = [fold(child, node["children"][child], rel_path) for child in node["children"]]
        kids.sort(key=lambda kid: (not kid["dir"], kid["name"]))
        if node["dir"]:
            total = sum(kid["size"] for kid in kids)
            count = sum(kid["files"] if kid["dir"] else 1 for kid in kids)
            return {"name": name, "rel_path": rel_path, "dir": True, "size": total, "files": count, "children": kids}
        return {"name": name, "rel_path": rel_path, "dir": False, "size": node["size"], "files": 0}

    return [fold(child, root["children"][child], "") for child in root["children"]]


VIDEO_SUFFIX = (
    ".mkv", ".mp4", ".ts", ".m2ts", ".avi", ".mov", ".flv", ".wmv", ".webm",
    ".mpg", ".mpeg", ".m4v", ".rmvb", ".rm", ".vob", ".asf", ".3gp", ".iso",
)


def looks_like_video(name: str) -> bool:
    return str(name or "").lower().endswith(VIDEO_SUFFIX)


async def direct_sample(
    openlist: Any,
    account: Any,
    mount: str,
    *,
    provider: str = "",
    transport: httpx.AsyncBaseTransport | None = None,
    timeout: float = 20.0,
    max_files: int = 50,
    root_fid: str = "",
) -> dict[str, Any]:
    def order(name: str, size: int) -> tuple[int, int]:
        skip = 1 if provider == "aliyun" and looks_like_video(name) else 0
        return (skip, size or 0)

    async def attempt(candidates: list[dict[str, Any]]):
        last = ""
        refused: list[str] = []
        for candidate in candidates:
            try:
                if candidate.get("fid"):
                    url, headers = await account.download(str(candidate["fid"]))
                    size = int(candidate.get("size") or 0)
                else:
                    url, headers, size = await account.acquire(
                        str(candidate["rel_path"]), mount, root_fid=root_fid
                    )
            except (AliyunNoLink, QuarkError, AliyunError, TianyiError, YiyunError) as exc:
                refused.append(str(candidate.get("name")))
                last = str(exc)
                continue
            return {"sample": candidate, "url": url, "headers": headers, "size": size,
                    "last": last, "refused": refused}
        return {"sample": None, "last": last, "refused": refused}

    async def native_candidates() -> list[dict[str, Any]]:
        try:
            found = await account.walk_files(max_files=max_files, root_fid=root_fid)
        except (QuarkError, AliyunError, TianyiError, YiyunError):
            return []
        usable = [item for item in found if (item["size"] or 0) > 0] or found
        return [
            {"name": item["name"], "size": item["size"], "rel_path": item["rel_path"],
             "fid": str(item.get("fid") or "")}
            for item in sorted(usable, key=lambda item: order(item["name"], item["size"]))[:5]
        ]

    files: list[Any] = []
    try:
        files = await openlist.walk(mount, "", recursive=True, max_files=max_files)
    except OpenListError:
        files = []
    usable = [item for item in files if (item.size or 0) > 0] or files
    picked = [
        {"name": item.name, "size": item.size, "rel_path": item.rel_path, "fid": ""}
        for item in sorted(usable, key=lambda item: order(item.name, item.size))[:5]
    ]
    tried = list(picked)
    result = await attempt(picked) if picked else {"sample": None, "last": "", "refused": []}
    if result.get("sample") is None:
        extra = await native_candidates()
        if extra:
            tried.extend(extra)
            result = await attempt(extra)
    if result.get("sample") is None:
        last = result.get("last") or "这个账号里没找到能当样本的文件（都是空目录）"
        refused = result.get("refused") or []
        videos = [name for name in refused if looks_like_video(name)]
        if provider == "aliyun" and refused and len(videos) == len(refused):
            message = (
                f"阿里云盘对视频文件不给直链（视频一律回空 url）：这条挂载下能当样本的 "
                f"{len(refused)} 个文件都是视频，视频请走 OpenList；"
                "非视频文件可以直连（同目录放一个 doc/zip 再测就是绿的）"
            )
        elif refused:
            message = f"{last}：试了 {len(refused)} 个文件都不给，这个盘更适合走 OpenList 流量"
        else:
            message = last
        return {"ok": False, "level": "yellow", "message": message,
                "sample": refused[0] if refused else ""}
    sample = result["sample"]
    url = result["url"]
    headers = result["headers"]
    size = result["size"]
    checked = await probe.check_link(url, headers, timeout=timeout, transport=transport)
    if not checked["ok"]:
        message = f"直链取到了但读不出内容：{checked.get('error') or checked.get('status')}"
        level = "yellow"
    elif checked["supports_range"]:
        message = "直链可用，支持 Range（aria2 能多连接）"
        level = "green"
    else:
        message = "直链可用，但不支持 Range（只能单连接）"
        level = "yellow"
    return {
        "ok": checked["ok"],
        "level": level,
        "message": message,
        "sample": sample.get("name", ""),
        "size": size,
        "host": urlsplit(url).netloc if "://" in url else "",
        "header_keys": sorted(headers),
        **checked,
    }


def _stamp(result: dict[str, Any]) -> dict[str, Any]:
    """给"测一下"的结果钉上时刻（精确到秒）。两个按钮都得说清这一下是什么时候测的。"""
    return {**result, "checked_at": time.strftime("%Y-%m-%d %H:%M:%S")}


def build(state: AppState, cfg: Config) -> APIRouter:
    router = APIRouter()

    @router.get("/api/drives")
    async def drives() -> list[dict[str, Any]]:
        return await drive_rows(state)

    @router.patch("/api/drives/{key}")
    async def patch_drive(key: str, body: dict[str, Any]) -> dict[str, Any]:
        """齿轮里点保存：只动这一块盘，别的盘连字段都不碰。

        页面只提交弹窗里改过或填过的字段，没提交的沿用配置里现有的值。
        """
        try:
            patch = settings.patch_drive(key, body, state.cfg)
            new_cfg = build_config(settings.candidate_raw(patch))
        except ConfigError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        settings.save_patch(patch)
        state.rebuild(new_cfg)
        state.store.event("info", f"网盘「{key}」的设置已保存")
        return {"ok": True, "changed": True, "config": settings.view(new_cfg)}


    @router.get("/api/shares/inspect")
    async def inspect_share(url: str = "", pwd: str = "") -> dict[str, Any]:

        try:
            share = parse_share(url, pwd)
        except ShareError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        why = providers.share_reason(share)
        if why:
            return {
                "ok": True, "supported": False, "provider": share.provider,
                "label": share.label, "share_id": share.share_id,
                "message": why,
            }
        account = share_account(state.cfg, share.provider)
        missing = (
            text.NO_ALIYUN_ACCOUNT if share.provider == "aliyun" else text.NO_QUARK_ACCOUNT
        )
        if account is None:
            return {
                "ok": True, "supported": False, "provider": share.provider,
                "label": share.label, "share_id": share.share_id,
                "message": missing,
            }
        credential, cred_source = share_credential(account)
        if not credential:
            return {
                "ok": True, "supported": False, "provider": share.provider,
                "label": share.label, "share_id": share.share_id,
                "message": missing,
            }
        try:
            title, files, _root = await share_inspect(state, account, share)
        except (QuarkError, QuarkAuthError, AliyunError, AliyunAuthError, TianyiError, TianyiAuthError) as exc:
            return {
                "ok": False, "supported": True, "provider": share.provider,
                "label": share.label, "share_id": share.share_id,
                "message": text.cant_read_share(exc),
            }
        return {
            "ok": True,
            "supported": True,
            "provider": share.provider,
            "label": share.label,
            "share_id": share.share_id,
            "title": title,
            "files": len(files),
            "bytes": sum(int(f.get("size") or 0) for f in files),
            "sample": [f["rel_path"] for f in files[:5]],
            "items": [
                {"rel_path": f["rel_path"], "size": int(f.get("size") or 0)}
                for f in files[:2000]
            ],
            "tree": share_tree(files[:2000]),
            "account": account.key,
            "cred_source": cred_source,
        }

    @router.get("/api/shares/parse")
    async def parse_link(url: str = "", pwd: str = "", path: str = "") -> dict[str, Any]:

        try:
            drive, sub, share, ok, why = target_of(state.cfg, {"url": url, "pwd": pwd, "path": path})
        except HTTPException as exc:
            return {"ok": False, "ready": False, "message": str(exc.detail)}
        return {
            "ok": True,
            "ready": ok,
            "kind": "share" if share else "path",
            "message": why,
            "provider": share.provider if share else drive.provider_code,
            "label": share.label if share else provider_label(drive.provider_code),
            "share_id": share.share_id if share else "",
            "has_pwd": bool(share and share.pwd),
            "subpath": sub,
            "drive": {"key": drive.key, "mount": drive.mount},
        }

    async def drive_rows(app_state: AppState) -> list[dict[str, Any]]:
        try:
            caps = await app_state.openlist.mount_capacities()
            err = ""
        except OpenListError as exc:
            caps, err = {}, str(exc)
        try:
            flags = await app_state.openlist.mount_flags()
        except OpenListError:
            flags = {}
        # 「网盘账号」只显示本项目自己填的 Cookie 状态；不再向 OpenList 同挂载存储借
        rows = []
        for key, drive in app_state.cfg.drives.items():
            cap = caps.get(drive.mount)
            flag = flags.get(drive.mount) or {}
            known = bool(cap and cap.known)
            # 容量只给字节：怎么排版是页面的事（前端 fmtBytes 按 1024，和 OpenList 一样）。
            # 后端先化成 GB 再让前端排版会二次取整——71 MB 会先变 0.1 GB 再变 102 MB。
            total_bytes = cap.total if known else None
            free_bytes = cap.free if known else None
            used_bytes = cap.used if known else None
            rows.append({
                "key": key,
                "mount": drive.mount,
                "provider": drive.provider_code,
                # 配置里原样写的是什么（本地盘是空串）。页面保存时原样回传这个，
                # 不然 key 派生出来的 provider_code（vol2）会被当成新的厂商名。
                "provider_raw": drive.provider,
                "provider_label": provider_label(drive.provider_code),
                "exists": bool(cap),
                "total_bytes": total_bytes,
                "used_bytes": used_bytes,
                "free_bytes": free_bytes,
                "direct": drive.direct,
                "direct_supported": providers.supports_direct(drive.provider_code),
                "probe_supported": providers.has_direct_adapter(drive.provider_code),
                "probe_label": providers.probe_label(drive.provider_code),
                "share_supported": providers.supports_shares(drive.provider_code),
                "share_transfer": providers.needs_transfer(drive.provider_code),
                "share_note": providers.share_note(drive.provider_code),
                "share_direct": providers.supports_share_direct(drive.provider_code),
                # 两条路都通的盘才有「默认下法」可挑（天翼、移动云盘）
                "share_both": bool(
                    providers.needs_transfer(drive.provider_code)
                    and providers.supports_share_direct(drive.provider_code)
                ),
                "share_default": drive.share_default,
                "root_fid": drive.root_fid,
                "share_root": drive.share_root,
                "cookie": settings.mask(drive.cookie),
                "has_cookie": bool(drive.cookie),
                "refresh_token": settings.mask(drive.refresh_token),
                "has_refresh_token": bool(drive.refresh_token),
                "has_access_token": bool(drive.access_token),
                "authorization": settings.mask(drive.authorization),
                "has_authorization": bool(drive.authorization),
                "cookie_len": len(drive.cookie or ""),
                "web_proxy": flag.get("web_proxy"),
                "proxy_range": flag.get("proxy_range"),
                "error": err,
            })
        return rows

    @router.get("/api/openlist/list")
    async def openlist_list(path: str = "/", refresh: bool = False) -> dict[str, Any]:
        target = path or "/"
        try:
            items = await state.openlist.list_dir(target, refresh=refresh)
        except OpenListError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        in_pool = {drive.mount: drive.key for drive in state.cfg.drives.values()}
        entries = []
        for item in items:
            name = str(item.get("name") or "")
            if not name:
                continue
            full = target.rstrip("/") + "/" + name
            details = item.get("mount_details") or {}
            total = int(details.get("total_space") or 0)
            entries.append(
                {
                    "name": name,
                    "path": full,
                    "is_dir": bool(item.get("is_dir")),
                    "size": int(item.get("size") or 0),
                    "modified": str(item.get("modified") or ""),
                    "mount": target == "/" and bool(item.get("is_dir")),
                    "drive": in_pool.get(full),
                    "total_bytes": total or None,
                    # 只报了总量、没报可用：写「—」，别拿 0 冒充（同 mount_capacities）
                    "free_bytes": int(details["free_space"]) if details.get("free_space") is not None else None,
                }
            )
        entries.sort(key=lambda e: (not e["is_dir"], e["name"].lower()))
        parent = target.rstrip("/").rsplit("/", 1)[0] or "/"
        return {"path": target, "parent": parent if target != "/" else None, "entries": entries}

    @router.get("/api/openlist/mounts")
    async def openlist_mounts() -> list[dict[str, Any]]:
        try:
            caps = await state.openlist.mount_capacities()
        except OpenListError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        used = {drive.mount for drive in state.cfg.drives.values()}
        return [
            {
                "mount": cap.mount,
                "used": cap.mount in used,
                "known": cap.known,
                "total_bytes": cap.total if cap.known else None,
                "free_bytes": cap.free if cap.known else None,
            }
            for cap in caps.values()
        ]

    @router.post("/api/drives/{key}/probe")
    async def probe_drive(key: str) -> dict[str, Any]:
        return _stamp(await _probe_drive(key))

    async def _probe_drive(key: str) -> dict[str, Any]:
        try:
            drive = state.cfg.drive(key)
        except ConfigError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        try:
            files = await state.openlist.walk(drive.mount, "", recursive=True, max_files=200)
        except OpenListError as exc:
            raise HTTPException(status_code=502, detail=f"列目录失败：{exc}") from exc
        if not files:
            # 空盘不是"坏了"：挂载可能指着网盘里一个已经被清空的目录。
            # 说清是哪条路径、下一步做什么，别只丢一句"空的"。
            return {
                "ok": False,
                "message": (
                    f"OpenList 里「{drive.mount}」下面没有文件，取不到样本："
                    "往这个目录放一个文件再试，或者把 OpenList 里这条存储的根目录指到有文件的文件夹"
                ),
                "mount": drive.mount,
            }
        sample = min(files, key=lambda f: f.size or 0)
        try:
            link = await state.openlist.get_link(sample.path)
        except OpenListError as exc:
            return {"ok": False, "message": f"取直链失败：{exc}", "sample": sample.name}
        checked = await probe.check_link(link.raw_url, link.header)
        return {
            "ok": checked["ok"],
            "message": "支持 Range，可以多连接" if checked["supports_range"] else (
                "能下但不支持 Range，只能单连接" if checked["ok"] else f"取不到内容：{checked['error']}"
            ),
            "sample": sample.name,
            "size": sample.size,
            "host": link.host,
            "provider": link.provider,
            "header_keys": sorted(link.header or {}),
            **checked,
        }

    
    @router.post("/api/drives/{key}/probe-direct")
    async def probe_direct(key: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        return _stamp(await _probe_direct(key, payload))

    async def _probe_direct(key: str, payload: dict[str, Any] | None) -> dict[str, Any]:
        body = payload or {}
        try:
            drive = state.cfg.drive(key)
        except ConfigError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        provider = drive.provider_code
        if not providers.has_direct_adapter(provider):
            return {"ok": False, "level": "yellow", "message": f"{providers.label_of(provider)}还没有本项目的取链接口，只能走 OpenList"}
        timeout = state.cfg.openlist_timeout
        root_fid = str(body.get("root_fid") or drive.root_fid or "0")
        own_account = True
        if provider == "aliyun" and (not root_fid or root_fid == "0"):
            root_fid = await borrowed_start(state.openlist, drive)
        if provider == "mobile" and (not root_fid or root_fid == "0"):
            root_fid = await yiyun_start(state.openlist, drive)
        if provider == "quark":
            cookie = str(body.get("cookie") or "").strip()
            if not cookie or settings.is_mask(cookie, drive.cookie):
                cookie, source = quark_cookie(drive)
            else:
                source = "刚刚填的"
            if not cookie:
                return {"ok": False, "level": "red", "message": text.FILL_QUARK_COOKIE}
            account: Any = QuarkAccount.open(
                key, cookie, root_fid=root_fid, timeout=timeout
            )
            credential = "Cookie"
        elif provider == "mobile":
            account = state.yiyuns.get(key)
            if account is None:
                await state.sync_yiyun_accounts()
                account = state.yiyuns.get(key)
            if account is None:
                return {"ok": False, "level": "red", "message": text.FILL_YIYUN_TOKEN}
            source = "扫码登录的"
            credential = "authorization"
            own_account = False
        elif provider == "tianyi":
            account = state.tianyis.get(key)
            if account is None:
                await state.sync_tianyi_accounts()
                account = state.tianyis.get(key)
            if account is None:
                return {"ok": False, "level": "red", "message": text.FILL_TIANYI_TOKEN}
            source = "扫码登录的"
            credential = "会话"
            own_account = False
        else:
            token = str(body.get("refresh_token") or "").strip()
            if not token or settings.is_mask(token, drive.refresh_token):
                token = drive.refresh_token
                source = "设置里存的"
            else:
                source = "刚刚填的"
            if not token:
                return {"ok": False, "level": "red", "message": text.FILL_ALIYUN_TOKEN}
            account = AliyunAccount.open(
                key, token, root_fid=root_fid, timeout=timeout
            )
            credential = "refresh_token"
        try:
            try:
                ping = await account.ping(drive.mount)
            except (QuarkError, AliyunError, TianyiError, YiyunError) as exc:
                return {"ok": False, "level": "red", "message": f"读不了账号：{exc}"}
            sample = await direct_sample(
                state.openlist, account, drive.mount, provider=provider,
                timeout=timeout, root_fid=root_fid,
            )
        finally:
            if own_account:
                await account.aclose()
        ok = bool(sample.get("ok"))
        level = "green" if ok and sample.get("level") == "green" else ("yellow" if ok or sample.get("level") == "yellow" else "red")
        message = f"{ping.get('message', '')}；{sample.get('message', '')}"
        if not providers.supports_direct(provider):
            message = f"{message}（这一档不对用户开放，只用来确认凭据能不能换到直链）"
        return {
            "ok": ok,
            "level": level,
            "message": message,
            "account": ping,
            "sample": sample.get("sample", ""),
            "supports_range": bool(sample.get("supports_range")),
            "size": sample.get("size", 0),
            "host": sample.get("host", ""),
            "cookie_source": source,
            "credential": credential,
        }

    return router
