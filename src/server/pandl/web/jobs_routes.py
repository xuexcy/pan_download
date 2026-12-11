
import asyncio
import json
import posixpath
from typing import Any

from fastapi import APIRouter, HTTPException

from ..api.aliyun_api import AliyunAuthError, AliyunError
from ..api.openlist_api import OpenListError, RemoteFile
from ..api import providers
from ..api.quark_api import QuarkAuthError, QuarkError
from ..api.tianyi_api import TianyiAuthError, TianyiError
from ..api.yiyun_api import YiyunAuthError, YiyunError
from ..api.shares import ShareRef
from ..infra import db, joblog, text
from ..infra.ordering import in_path_order
from ..infra.units import gb_text
from ..infra.config import Config
from ..pool.pipeline import LINK_MODE_OPENLIST, LINK_MODE_SHARE, CloudNotClean, entry_action, pause_job, resume_job
from .common import (
    AppState,
    copy_name,
    free_name,
    job_aria2,
    job_dest,
    job_name,
    job_share_files,
    match_mount,
    mount_path_of,
    readiness,
    read_snapshot,
    share_account,
    share_inspect,
    share_snapshot,
    share_url_of,
    target_of,
)
from .drives_routes import share_tree

LIMIT = 5000  # 单个任务最多登记多少个文件

# 这两个字段只给后端自己用，前端一次都没读过：
# `share_token` 是夸克分享里每个文件的临时票据（几分钟就过期），`share_pwd` 是提取码。
# 别让它们跟着 overview 每 3 秒往浏览器跑一趟——一个文件少几十字节，几千个就是几十 KB。
HIDDEN_ENTRY_FIELDS = ("share_token",)
HIDDEN_JOB_FIELDS = ("share_pwd", "share_root_fid")


def _public(row: dict[str, Any], hidden: tuple[str, ...]) -> dict[str, Any]:
    return {key: value for key, value in row.items() if key not in hidden}



def common_parent(subs: list[str]) -> str:
    """几个相对挂载的路径的公共父目录（"" = 挂载根）。

    只勾一项时退到它的上一层，也就是"这个文件/目录所在的目录"。
    """
    if not subs:
        return ""
    parts = [s.split("/") for s in subs]
    width = min(len(p) for p in parts)
    keep: list[str] = []
    for i in range(width):
        if len({p[i] for p in parts}) != 1:
            break
        keep.append(parts[0][i])
    if len(keep) == width:  # 有一项正好是别人的前缀，父目录得再退一层
        keep = keep[:-1]
    return "/".join(keep)


def rel_under(parent: str, sub: str) -> str:
    """sub 相对 parent 的那一段（parent 为空就是 sub 本身）。"""
    return sub[len(parent):].strip("/") if parent else sub



def start_share_load(state: AppState, job_id: str, account: Any, share: ShareRef) -> None:
    """把「读分享目录结构」扔到后台：新建任务的请求立刻返回，树等清单读完再画。

    以前这一步是同步做的，一次 walk 要几秒，表单就卡在那儿；现在请求只要把任务登记出来
    （`await_pick=1`，调度器不会碰），清单读完再补 `share_files` 和条目。
    读失败不抛给请求（请求早返回了）：记一条 warn 事件 + `share_errors`，前端在树的位置
    显示原因，用户点「刷新清单」能再试一次。
    """

    task = asyncio.create_task(_load_share_list(state, job_id, account, share))
    state.share_tasks[job_id] = task

    def forget(_task: asyncio.Task) -> None:
        state.share_tasks.pop(job_id, None)

    task.add_done_callback(forget)


async def _load_share_list(state: AppState, job_id: str, account: Any, share: ShareRef) -> None:

    if not state.store.get_job(job_id):
        return
    try:
        title, files, root = await share_inspect(state, account, share)
    except Exception as exc:                     # 网络、票据、提取码错都在这里收口
        message = text.cant_read_share(exc)
        state.share_errors[job_id] = message
        state.store.event("warn", message, job_id=job_id)
        return
    state.share_errors.pop(job_id, None)
    if not files:
        state.store.event("warn", "这个分享里没有文件", job_id=job_id)
        return
    state.store.update_job(
        job_id,
        share_files=share_snapshot(title, files),
        share_root_fid=root or "",
    )
    count = state.store.add_share_entries(job_id, files)
    total = sum(int(item.get("size") or 0) for item in files)
    state.store.event(
        "info",
        f"读到分享「{title or ''}」：{count} 个文件，{gb_text(total)}；在右边勾要下的",
        job_id=job_id,
    )


VIA_TEXT_MAP = {"proxy": "走 OpenList 流量", "direct": "不过 OpenList 流量", "quark": "本项目直连", "aliyun": "本项目直连"}


def _job_facts(cfg: Config, job: dict[str, Any], entries: list[dict[str, Any]]) -> dict[str, Any]:

    share = bool(job.get("share_id"))
    mode = str(job.get("link_mode") or "")
    drive = cfg.drives.get(str(job.get("drive") or ""))
    provider = str(job.get("provider") or "") if share else (drive.provider_code if drive else "")
    configured = bool(float(job.get("configured_at") or 0)) if "configured_at" in job else True
    if not configured:
        link = "还没定"
    elif share:
        if mode == LINK_MODE_OPENLIST:
            link = "OpenList"
        elif mode == LINK_MODE_SHARE:
            link = "分享直取"
        else:
            link = "本项目"
    elif drive is not None and drive.direct and providers.supports_direct(drive.provider_code):
        link = "本项目"
    else:
        link = "OpenList"
    traffic: bool | None = None
    for entry in entries:
        via = str(entry.get("via") or "")
        if not via:
            continue
        traffic = via == "proxy"
        break
    return {
        "provider": provider,
        "provider_label": providers.label_of(provider) if provider else "",
        "configured": configured,
        "transfer": bool(share and (job.get("transfer") or mode != LINK_MODE_SHARE)),
        "link": link,
        "traffic": traffic,
    }


def build(state: AppState, cfg: Config) -> APIRouter:
    router = APIRouter()


    @router.get("/api/overview")
    async def overview() -> dict[str, Any]:
        jobs = []
        for job in state.store.list_jobs():
            raw = in_path_order(state.store.list_entries(job_id=job["id"]))
            aria2 = job_aria2(state, raw, job)
            jobs.append({**_public(job, HIDDEN_JOB_FIELDS),
                         "entries": [_public(entry, HIDDEN_ENTRY_FIELDS) for entry in raw],
                         "summary": state.store.job_summary(job["id"]),
                         "aria2": aria2.name if aria2 else "", "aria2_choice": job["aria2"],
                         "dest": job_dest(state, job, raw),
                         # 这条队列这一轮卡在哪（容量不够 / 名额满 / 账号退避），页面据此说"等待中"
                         "waiting": state.worker.queue_waiting(job, raw),
                         "facts": _job_facts(state.cfg, job, raw)})
        return {
            "jobs": jobs,
            "aria2": state.cfg.default_aria2,
            "aria2_profiles": list(state.cfg.aria2),
            "pool": {
                "poll_interval": state.cfg.poll_interval,
                "queue_pause_threshold": state.cfg.queue_pause_threshold,
                "queue_resume_threshold": state.cfg.queue_resume_threshold,
            },
        }

    @router.get("/api/events")
    async def list_events(limit: int = 300, level: str = "", job_id: str = "") -> dict[str, Any]:
        limit = max(1, min(int(limit), 2000))
        return {
            "events": state.store.list_events(limit=limit, job_id=job_id, level=level),
            "counts": state.store.event_counts(job_id=job_id),
            "limit": limit,
        }

    async def mount_task(body: dict[str, Any], items: list[tuple[Any, str]]) -> dict[str, Any]:
        """同一块盘上的若干项 → 一个任务；只勾一项时走原来的单项目分支。"""
        drive, first = items[0]
        recursive = bool(body.get("recursive", True))
        suite = str(body.get("aria2") or "").strip()
        if suite and suite not in state.cfg.aria2:
            raise HTTPException(status_code=400, detail=f"没有 aria2 套件 {suite!r}")
        delete_after = "cloud" if str(body.get("delete_after") or "") == "cloud" else ""
        extra = "，下载完会删源文件" if delete_after else ""
        # pick=true 是「新建任务」表单来的：条目先登记，等用户在右侧详情里勾完文件再下
        picking = bool(body.get("pick"))
        tail = extra + ("；等你在右侧勾选文件" if picking else "")

        single: RemoteFile | None = None
        if len(items) == 1:
            subpath = first
            if subpath:
                target = posixpath.join(drive.mount.rstrip("/"), subpath.strip("/"))
                try:
                    info = await state.openlist.stat(target)
                except OpenListError as exc:
                    raise HTTPException(status_code=502, detail=f"打不开这个路径：{exc}") from exc
                if not info["is_dir"]:
                    subpath = posixpath.dirname(subpath.strip("/"))
                    single = RemoteFile(
                        path=target, rel_path=info["name"], name=info["name"], size=info["size"]
                    )
            try:
                files = [single] if single else await state.openlist.walk(
                    drive.mount, subpath, recursive=recursive, max_files=LIMIT
                )
            except OpenListError as exc:
                raise HTTPException(status_code=502, detail=f"列目录失败：{exc}") from exc
            if not files:
                raise HTTPException(status_code=404, detail="这个目录下没有文件")
            fallback = f"{drive.key} {single.name}" if single else f"{drive.key} {subpath or '根目录'}"
            name = free_name(state, body.get("name") or fallback)
            job_id = state.store.create_job(
                drive=drive.key, mount=drive.mount, subpath=subpath, name=name, aria2=suite,
                delete_after=delete_after, await_pick=picking,
                configured_at=0.0 if body.get("draft") else None,
            )
            count = state.store.add_entries(job_id, [(f.rel_path, f.name, f.size) for f in files])
            total_bytes = sum(f.size for f in files)
            state.store.event(
                "info", f"新建任务 {name}：{count} 个文件，{gb_text(total_bytes)}{tail}", job_id=job_id
            )
            truncated = bool(body.get("truncated")) or (not single and len(files) >= LIMIT)
            if truncated:
                state.store.event(
                    "warn",
                    f"目录文件太多，只登记了前 {count} 个（单个任务上限 {LIMIT}），其余请分目录再建任务",
                    job_id=job_id,
                )
                return {
                    "id": job_id, "job_id": job_id, "files": count, "bytes": total_bytes,
                    "name": name, "drive": drive.key, "subpath": subpath,
                    "truncated": True, "limit": LIMIT,
                }
            return {
                "id": job_id, "job_id": job_id, "files": count, "bytes": total_bytes,
                "name": name, "drive": drive.key, "subpath": subpath,
            }

        # 多勾：合成一个任务。条目路径相对公共父目录，云端层级原样落盘。
        parent = common_parent([sub for _drive, sub in items])
        files: list[RemoteFile] = []
        seen: set[str] = set()
        duplicates = 0
        truncated = False
        for _drive, sub in items:
            prefix = rel_under(parent, sub)
            target = posixpath.join(drive.mount.rstrip("/"), sub.strip("/")) if sub else drive.mount.rstrip("/")
            try:
                info = {"is_dir": True, "name": ""} if not sub else await state.openlist.stat(target)
            except OpenListError as exc:
                raise HTTPException(status_code=502, detail=f"打不开这个路径：{exc}") from exc
            if info["is_dir"]:
                try:
                    listed = await state.openlist.walk(
                        drive.mount, sub, recursive=recursive, max_files=LIMIT
                    )
                except OpenListError as exc:
                    raise HTTPException(status_code=502, detail=f"列目录失败：{exc}") from exc
                got = [
                    RemoteFile(
                        path=f.path,
                        rel_path=f"{prefix}/{f.rel_path}" if prefix else f.rel_path,
                        name=f.name,
                        size=f.size,
                    )
                    for f in listed
                ]
            else:
                got = [
                    RemoteFile(
                        path=target, rel_path=prefix, name=info["name"], size=info["size"]
                    )
                ]
            for f in got:
                if f.rel_path in seen:  # 勾了目录又勾了里面的文件
                    duplicates += 1
                    continue
                seen.add(f.rel_path)
                files.append(f)
                if len(files) >= LIMIT:
                    truncated = True
                    break
            if truncated:
                break
        if not files:
            raise HTTPException(status_code=404, detail="这些目录下没有文件")

        where = posixpath.basename(parent) if parent else "根目录"
        name = free_name(state, body.get("name") or f"{drive.key} {where} 等 {len(items)} 项")
        job_id = state.store.create_job(
            drive=drive.key, mount=drive.mount, subpath=parent, name=name, aria2=suite,
            delete_after=delete_after, await_pick=picking,
            configured_at=0.0 if body.get("draft") else None,
        )
        count = state.store.add_entries(job_id, [(f.rel_path, f.name, f.size) for f in files])
        total_bytes = sum(f.size for f in files)
        dup = f"，跳过 {duplicates} 个重复项" if duplicates else ""
        state.store.event(
            "info",
            f"新建任务 {name}：合并 {len(items)} 项，{count} 个文件，{gb_text(total_bytes)}{dup}{tail}",
            job_id=job_id,
        )
        if truncated:
            state.store.event(
                "warn",
                f"合并的内容太多，只登记了前 {count} 个（单个任务上限 {LIMIT}），其余请分批再建任务",
                job_id=job_id,
            )
        out = {
            "id": job_id, "job_id": job_id, "files": count, "bytes": total_bytes,
            "name": name, "drive": drive.key, "subpath": parent, "items": len(items),
        }
        if truncated:
            out["truncated"] = True
            out["limit"] = LIMIT  # 页面要把"上限是多少"说给人听，别在网页里再写一遍数字
        return out

    async def picked_tasks(body: dict[str, Any], paths: list[str]) -> dict[str, Any]:
        """网盘页多勾：一块盘一个任务，同一块盘的多项合成一个。"""
        groups: dict[str, list[tuple[Any, str]]] = {}
        order: list[str] = []
        for path in paths:
            drive, sub = match_mount(state.cfg, path)
            ok, why = readiness(state.cfg, drive, None)
            if not ok:
                raise HTTPException(status_code=400, detail=why)
            if drive.key not in groups:
                groups[drive.key] = []
                order.append(drive.key)
            if all(sub != seen for _d, seen in groups[drive.key]):
                groups[drive.key].append((drive, sub))
        made = []
        for key in order:
            named = body.get("name") if len(order) == 1 else ""
            made.append(await mount_task({**body, "name": named}, groups[key]))
        first = made[0]
        out = {
            "jobs": made,
            "id": first["id"],
            "job_id": first["id"],
            "files": sum(j["files"] for j in made),
            "bytes": sum(j["bytes"] for j in made),
            "count": len(made),
        }
        if any(j.get("truncated") for j in made):
            out["truncated"] = True
            out["limit"] = LIMIT  # 页面要说出"上限是多少"，数字只有这里一处
        return out

    @router.post("/api/jobs")
    async def create_job(body: dict[str, Any]) -> dict[str, Any]:
        # 新建任务表单带 pick=true：先只登记，等右侧树里勾完再下（网盘页多勾不带，立即开始）
        picking = bool(body.get("pick"))
        paths = [str(p).strip() for p in (body.get("paths") or []) if str(p).strip()]
        if paths and not str(body.get("url") or "").strip():
            return await picked_tasks(body, paths)
        drive, subpath, share, ready, why = target_of(state.cfg, body)
        if not ready:
            raise HTTPException(status_code=400, detail=why)
        if share is not None:
            account = share_account(state.cfg, share.provider)
            if account is None:
                raise HTTPException(
                    status_code=400,
                    detail=f"识别为{share.label}分享，但还没有能动手的账号：{text.share_needs_credential(share.provider)}",
                )
            link_mode = str(body.get("link_mode") or "").strip()
            if link_mode not in ("", LINK_MODE_OPENLIST, LINK_MODE_SHARE):
                raise HTTPException(status_code=400, detail=f"没有这种下载链接提供方：{link_mode!r}")
            if link_mode == LINK_MODE_SHARE and not providers.supports_share_direct(share.provider):
                raise HTTPException(
                    status_code=400,
                    detail=f"{share.label}的分享还不能不转存直接取链：先在「是否转存」里选转存",
                )
            name = job_name(state, body.get("name"))
            picked = [str(item) for item in (body.get("paths") or []) if str(item).strip()]
            suite = str(body.get("aria2") or "").strip()
            if suite and suite not in state.cfg.aria2:
                raise HTTPException(status_code=400, detail=f"没有 aria2 套件 {suite!r}")
            if picking and not picked:
                # 新建任务表单：目录结构不在这次请求里读。先把任务登记出来（await_pick 挡住
                # 调度），清单交给后台，前端在树的位置显示「正在获取目录结构…」。
                draft = bool(body.get("draft"))
                job_id = state.store.create_job(
                    drive=account.key,
                    mount="",
                    subpath="",
                    name=name,
                    aria2=suite,
                    delete_after="cloud",
                    share_id=share.share_id,
                    share_pwd=share.pwd,
                    share_url=str(body.get("url") or ""),
                    share_root_fid="",
                    provider=share.provider,
                    await_pick=True,
                    link_mode=link_mode,
                    share_files="[]",
                    configured_at=0.0 if draft else None,
                )
                state.store.event(
                    "info", f"新建分享任务 {name}：正在读这条分享的目录结构…", job_id=job_id
                )
                start_share_load(state, job_id, account, share)
                return {
                    "id": job_id,
                    "job_id": job_id,
                    "files": 0,
                    "bytes": 0,
                    "share": True,
                    "provider": share.provider,
                    "title": "",
                    "name": name,
                    "loading": True,
                }
            try:
                title, shared_files, share_root = await share_inspect(state, account, share)
            except (QuarkError, QuarkAuthError, AliyunError, AliyunAuthError, TianyiError, TianyiAuthError, YiyunError, YiyunAuthError) as exc:
                raise HTTPException(status_code=502, detail=text.cant_read_share(exc)) from exc
            if not shared_files:
                raise HTTPException(status_code=404, detail="这个分享里没有文件")
            snapshot = share_snapshot(title, shared_files)
            if picked:
                wanted = set(picked)
                shared_files = [item for item in shared_files if item["rel_path"] in wanted]
                if not shared_files:
                    raise HTTPException(status_code=400, detail="选的文件不在这个分享里")
            job_id = state.store.create_job(
                drive=account.key,
                mount="",
                subpath="",
                name=name,
                aria2=suite,
                delete_after="cloud",
                share_id=share.share_id,
                share_pwd=share.pwd,
                share_url=str(body.get("url") or ""),
                share_root_fid=share_root,
                provider=share.provider,
                await_pick=picking,
                link_mode=link_mode,
                share_files=snapshot,
                configured_at=0.0 if body.get("draft") else None,
            )
            count = state.store.add_share_entries(job_id, shared_files)
            total_bytes = sum(int(f.get("size") or 0) for f in shared_files)
            how = {
                LINK_MODE_OPENLIST: "；交给 OpenList 换链",
                LINK_MODE_SHARE: "；不转存，直接按分享取链",
            }.get(link_mode, "；本项目换链")
            state.store.event(
                "info",
                f"新建分享任务 {name}：{count} 个文件，{gb_text(total_bytes)}"
                + (
                    "（逐个直接取链，不占盘位）"
                    if link_mode == LINK_MODE_SHARE
                    else "（逐个转存下载，下完即删副本）"
                )
                + how
                + ("；等你在右侧勾选文件" if picking else ""),
                job_id=job_id,
            )
            return {
                "id": job_id,
                "job_id": job_id,
                "files": count,
                "bytes": total_bytes,
                "share": True,
                "provider": share.provider,
                "title": title,
                "name": name,
            }

        return await mount_task(body, [(drive, subpath)])

    @router.get("/api/jobs/{job_id}/copy")
    async def job_copy(job_id: str) -> dict[str, Any]:
        """「复制任务」要填进新建表单的三样东西：任务名、来源（分享链接 / 挂载路径）、提取码。

        提取码平时不进 /api/overview（3 秒一次的轮询没必要一直带着它），只有真要复制时
        单独取一次。复制本身不在这里建任务：页面把它填进左上角的新建表单，用户改完点
        「保存」，走的还是 `POST /api/jobs` 那条老路——所以复制出来的任务同样要先选下载
        方式、再勾文件。
        """

        job = state.store.get_job(job_id)
        if not job:
            raise HTTPException(status_code=404, detail="任务不存在")
        share = bool(job.get("share_id"))
        return {
            "id": job["id"],
            "name": job["name"],
            "copy_name": copy_name(state, job["name"]),
            "kind": "share" if share else "path",
            "url": share_url_of(job) if share else "",
            "pwd": str(job.get("share_pwd") or "") if share else "",
            "path": "" if share else mount_path_of(state.cfg, job),
        }

    def _setup_view(job: dict[str, Any]) -> dict[str, Any]:
        """任务「怎么下」的当前值与可选值：新建任务进来先看这张表，保存一次就锁住。"""

        share = bool(job.get("share_id"))
        provider = str(job.get("provider") or "")
        # 分享任务的 drive 是给这次转存的账号：它的「分享默认下法」要读得到，
        # 所以这里不能像以前那样对分享任务把 drive 置空。
        drive = state.cfg.drives.get(job["drive"])
        code = provider or (drive.provider_code if drive else "")
        can_direct = providers.supports_share_direct(code) if share else providers.supports_direct(code)
        if share:
            default_link = "project" if providers.supports_direct(code) else "openlist"
            default_transfer = providers.needs_transfer(code) is not False
            # 齿轮里选了默认就照选：天翼、移动云盘两条路都通，用户不必每次改一次下拉。
            if drive is not None and drive.share_default == "direct":
                default_transfer = False
            elif drive is not None and drive.share_default == "transfer":
                default_transfer = True
        else:
            default_link = "project" if (drive and drive.direct and providers.supports_direct(code)) else "openlist"
            default_transfer = False
        # 「本项目给链」只有真能拿直链时才算一个选项：阿里云盘这一档不对用户开放
        # （providers 里的 direct_off），摆出来也只会被保存接口打回。只剩 OpenList 一条路时
        # 前端把下拉封住，别再让人点开看一个假的第二项（见 index.html 的 locked()）。
        links = ["project", "openlist"] if default_link == "project" else ["openlist"]
        current_link = "openlist" if str(job.get("link_mode") or "") == LINK_MODE_OPENLIST else (
            "project" if str(job.get("link_mode") or "") in ("", LINK_MODE_SHARE) else "openlist"
        )
        configured = bool(float(job.get("configured_at") or 0))
        return {
            "configured": configured,
            "share": share,
            "provider": code,
            "provider_label": providers.label_of(code),
            "mount": job.get("mount") or "",
            "transfer": bool(job.get("transfer")),
            "link": current_link if configured else default_link,
            "default": {
                "transfer": default_transfer,
                "link": default_link,
                "aria2": str(job.get("aria2") or state.cfg.default_aria2 or ""),
            },
            "allowed": {
                "transfer": [True, False] if share and can_direct else ([True] if share else [False]),
                "link": links,
                "link_without_transfer": ["project"] if share else [],
            },
            "can_direct": can_direct,
            "aria2": [
                {"name": conf.name, "dest_dir": conf.dest_dir}
                for conf in state.cfg.aria2.values()
            ],
        }

    @router.get("/api/jobs/{job_id}/setup")
    async def job_setup(job_id: str) -> dict[str, Any]:
        job = state.store.get_job(job_id)
        if not job:
            raise HTTPException(status_code=404, detail="任务不存在")
        return _setup_view(job)

    @router.post("/api/jobs/{job_id}/setup")
    async def save_job_setup(job_id: str, body: dict[str, Any]) -> dict[str, Any]:
        job = state.store.get_job(job_id)
        if not job:
            raise HTTPException(status_code=404, detail="任务不存在")
        share = bool(job.get("share_id"))
        link = str(body.get("link") or "").strip()
        if link not in ("project", "openlist"):
            raise HTTPException(status_code=400, detail="下载链接提供方只能是「本项目」或「OpenList」")
        transfer = bool(body.get("transfer")) if share else False
        suite = str(body.get("aria2") or "").strip()
        if suite and suite not in state.cfg.aria2:
            raise HTTPException(status_code=400, detail=f"没有 aria2 套件 {suite!r}")
        code = str(job.get("provider") or "") or (
            state.cfg.drives[job["drive"]].provider_code if job["drive"] in state.cfg.drives else ""
        )
        if not share:
            drive = state.cfg.drives.get(job["drive"])
            if link == "project" and not (
                drive and drive.direct and providers.supports_direct(code)
            ):
                raise HTTPException(status_code=400, detail=f"{providers.label_of(code)}不能选「本项目给链」：{providers.direct_reason(code)}")
        elif transfer:
            pass
        else:
            if link != "project":
                raise HTTPException(status_code=400, detail="不转存就只能让本项目按分享取链：OpenList 看不到没转存的文件")
            if not providers.supports_share_direct(code):
                raise HTTPException(status_code=400, detail=f"{providers.label_of(code)}的分享还不能不转存直接取链")
        mode = LINK_MODE_SHARE if (share and not transfer) else (LINK_MODE_OPENLIST if link == "openlist" else "")
        state.store.setup_job(job_id, link_mode=mode, aria2=suite, transfer=transfer)
        state.store.event(
            "info",
            f"下载方式已定：{'转存后' if transfer else ('不转存，' if share else '')}{'本项目' if link == 'project' else 'OpenList'}；交给 {suite or state.cfg.default_aria2 or '默认套件'}",
            job_id=job_id,
        )
        return _setup_view(state.store.get_job(job_id))

    @router.post("/api/jobs/{job_id}/pick")
    async def pick_files(job_id: str, body: dict[str, Any]) -> dict[str, Any]:
        """右侧目录树里勾的东西落到这条任务上。两种情形合用同一个入口：

        - **还没挑过**（`await_pick=1`）：勾上的留下，没勾的标成 skipped——树是按「要下
          什么」勾的，没勾的就是这次不要：不进调度、不算进度，界面也不给它标状态。任务
          随即进调度。
        - **已经在下**（追加）：只把「已略过」的条目接回队列，别的条目一个都不碰。正在
          下的不能被勾选搅乱，下完的也不该因为手滑重下一遍。

        两种情形返回同一个形状：`files`/`bytes` 是这次动的条目数与字节数，`dropped` 只在
        挑文件的模式里有（没勾的条数），`appended` 只是给前端选文案用。
        """

        job = state.store.get_job(job_id)
        if not job:
            raise HTTPException(status_code=404, detail="任务不存在")
        if not float(job.get("configured_at") or 0):
            raise HTTPException(
                status_code=409,
                detail="先在上面选好「下载链接提供方」和 aria2，点「保存」之后再勾文件",
            )
        wanted = {str(p) for p in (body.get("paths") or []) if str(p).strip()}
        if not wanted:
            raise HTTPException(status_code=400, detail="至少选一个文件")
        entries = [
            entry for entry in state.store.list_entries(job_id=job_id)
            if entry["status"] != db.STATUS_REMOVED
        ]
        by_path = {entry["rel_path"]: entry for entry in entries}
        unknown = sorted(wanted - set(by_path))
        fresh: set[str] = set()
        if unknown and job.get("share_id"):
            _title, listed = read_snapshot(job)
            known = {str(item["rel_path"]): item for item in listed}
            missing = [path for path in unknown if path not in known]
            if missing:
                raise HTTPException(
                    status_code=400,
                    detail=(
                        f"有 {len(missing)} 个路径不在这次记下的分享清单里（例如 {missing[0]}）；"
                        "分享后来多了文件的话，先点右侧的「刷新清单」读一次"
                    ),
                )
            state.store.add_share_entries(job_id, [known[path] for path in unknown])
            fresh = set(unknown)
            entries = [
                entry for entry in state.store.list_entries(job_id=job_id)
                if entry["status"] != db.STATUS_REMOVED
            ]
            by_path = {entry["rel_path"]: entry for entry in entries}
        elif unknown:
            raise HTTPException(
                status_code=400,
                detail=f"有 {len(unknown)} 个路径不在这条任务里（例如 {unknown[0]}）",
            )
        picked = [by_path[path] for path in wanted]

        if not job.get("await_pick"):
            return _append_files(job, picked, fresh=fresh)

        keep = picked
        drop = [
            entry for entry in entries
            if entry["status"] not in (db.STATUS_DELETED, db.STATUS_SKIPPED)
            and entry["rel_path"] not in wanted
        ]
        dropped = state.store.drop_entries([entry["id"] for entry in drop])
        state.store.update_job(job_id, await_pick=0, paused=0)
        total = sum(int(entry["size"] or 0) for entry in keep)
        state.store.event(
            "info",
            f"选了 {len(keep)} 个文件（{gb_text(total)}）开始下载"
            + (f"，其余 {dropped} 个不再下载" if dropped else ""),
            job_id=job_id,
        )
        return {"files": len(keep), "bytes": total, "dropped": dropped, "appended": False}

    @router.get("/api/jobs/{job_id}/share")
    async def job_share(job_id: str) -> dict[str, Any]:

        job = state.store.get_job(job_id)
        if not job:
            raise HTTPException(status_code=404, detail="任务不存在")
        if not job.get("share_id"):
            raise HTTPException(status_code=400, detail="这条任务不是分享任务")
        title, files = read_snapshot(job)
        entries = state.store.list_entries(job_id=job_id)
        states = {
            entry["rel_path"]: entry["status"]
            for entry in entries
            if entry["status"] != db.STATUS_REMOVED
        }
        # 目录结构可能是刚建任务时扔到后台去读的：读着呢就告诉前端「等着」，读挂了给原因
        loading = job_id in state.share_tasks
        error = state.share_errors.get(job_id, "")
        return {
            "ok": True,
            "title": title,
            "share_id": job["share_id"],
            "files": len(files),
            "bytes": sum(int(item.get("size") or 0) for item in files),
            "tree": share_tree(files),
            "entries": states,
            "stale": not files,
            "loading": loading,
            "message": error or ("" if files else text.SHARE_SNAPSHOT_EMPTY),
        }

    @router.post("/api/jobs/{job_id}/share/refresh")
    async def refresh_job_share(job_id: str) -> dict[str, Any]:

        job = state.store.get_job(job_id)
        if not job:
            raise HTTPException(status_code=404, detail="任务不存在")
        if not job.get("share_id"):
            raise HTTPException(status_code=400, detail="这条任务不是分享任务")
        try:
            title, files = await job_share_files(state, job, max_age=0.0)
        except (QuarkError, QuarkAuthError, AliyunError, AliyunAuthError, TianyiError, TianyiAuthError, ValueError) as exc:
            raise HTTPException(status_code=502, detail=text.cant_read_share(exc)) from exc
        snapshot = share_snapshot(title, files)
        state.store.update_job(job_id, share_files=snapshot)
        state.share_errors.pop(job_id, None)
        state.store.event(
            "info", f"重新读了这条分享：{len(files)} 个文件", job_id=job_id
        )
        states = {
            entry["rel_path"]: entry["status"]
            for entry in state.store.list_entries(job_id=job_id)
            if entry["status"] != db.STATUS_REMOVED
        }
        return {
            "ok": True,
            "title": title,
            "share_id": job["share_id"],
            "files": len(files),
            "bytes": sum(int(item.get("size") or 0) for item in files),
            "tree": share_tree(files),
            "entries": states,
            "stale": False,
            "message": "",
        }

    def _append_files(
        job: dict[str, Any], picked: list[dict[str, Any]], *, fresh: set[str] | None = None
    ) -> dict[str, Any]:
        """把「已略过」的条目接回队列。

        只认 skipped / deleted：前者是挑文件时没勾的，后者是逐行 ✕ 掉的，都还没下过。
        pending/queued/downloading/verified 都说明它已经在流程里了，勾它只会让人以为
        「又能重下一遍」。
        """

        known = fresh or set()
        busy = [
            entry for entry in picked
            if entry["rel_path"] not in known
            and entry["status"] not in (db.STATUS_SKIPPED, db.STATUS_DELETED)
        ]
        if busy:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"有 {len(busy)} 个文件已经在队列里或下完了（例如 {busy[0]['rel_path']}）；"
                    "只有「已略过」的能加回来"
                ),
            )
        for entry in picked:
            state.store.update_entry(
                entry["id"], status=db.STATUS_PENDING, attempts=0, next_try_at=0, error="",
            )
        total = sum(int(entry["size"] or 0) for entry in picked)
        paused = bool(job["paused"]) and job["status"] not in ("completed", "failed", "cancelled")
        if job["status"] in ("completed", "failed", "cancelled"):
            # 任务已经收尾了，加文件就得把它拉回「进行中」，否则调度器一眼就跳过它
            state.store.update_job(job["id"], status="running", paused=0)
        state.store.event(
            "info",
            f"追加 {len(picked)} 个文件（{gb_text(total)}）到队列"
            + ("；任务在暂停中，继续后才开始" if paused else ""),
            job_id=job["id"],
        )
        return {
            "files": len(picked), "bytes": total, "dropped": 0, "appended": True,
            "paused": paused,
        }

    @router.post("/api/jobs/{job_id}/cleanup-cloud")
    async def cleanup_cloud(job_id: str) -> dict[str, Any]:

        try:
            return await state.worker.cleanup_cloud(job_id)
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @router.post("/api/jobs/{job_id}/pause")
    async def pause(job_id: str) -> dict[str, Any]:
        job = state.store.get_job(job_id)
        if not job:
            raise HTTPException(status_code=404, detail="任务不存在")
        if job["status"] in ("completed", "cancelled"):
            raise HTTPException(status_code=400, detail="这个任务已经结束了，没有可暂停的东西")
        await pause_job(state.worker, job_id)
        return {"ok": True}

    @router.post("/api/jobs/{job_id}/resume")
    async def resume(job_id: str) -> dict[str, Any]:
        job = state.store.get_job(job_id)
        if not job:
            raise HTTPException(status_code=404, detail="任务不存在")
        if job.get("await_pick"):
            # 还没选文件的任务「继续」= 全都要：整条任务放行，别让它卡在待选里
            state.store.update_job(job_id, await_pick=0, paused=0)
            state.store.event("info", "没挑文件，整个任务全部下载", job_id=job_id)
            return {"ok": True, "all": True}
        if not job["paused"]:
            raise HTTPException(status_code=400, detail="这个任务没有在暂停状态")
        await resume_job(state.worker, job_id)
        return {"ok": True}

    @router.post("/api/entries/{entry_id}/{action}")
    async def entry_act(entry_id: str, action: str) -> dict[str, Any]:
        if not state.store.get_entry(entry_id):
            raise HTTPException(status_code=404, detail="文件不存在")
        try:
            return await entry_action(state.worker, entry_id, action)
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.post("/api/jobs/{job_id}/retry-failed")
    async def retry_failed(job_id: str) -> dict[str, Any]:
        job = state.store.get_job(job_id)
        if not job:
            raise HTTPException(status_code=404, detail="任务不存在")
        entries = state.store.list_entries(job_id=job_id, statuses=(db.STATUS_FAILED,))
        for entry in entries:
            state.store.update_entry(entry["id"], status=db.STATUS_PENDING, attempts=0, next_try_at=0, error="")
        if entries:
            state.store.update_job(job_id, status="running", paused=0)
        return {"retried": len(entries)}

    @router.patch("/api/jobs/{job_id}")
    async def rename_job(job_id: str) -> dict[str, Any]:
        """任务名建好之后不可改：它同时是本机落盘目录名和云端转存目录名。

        留着这条路由只为把「为什么不给改」讲清楚——老页面、脚本打过来会拿到 405，
        而不是一个看不懂的 404。真要换名字就删了任务重建（已转存的副本会一起清掉）。
        """
        if not state.store.get_job(job_id):
            raise HTTPException(status_code=404, detail="任务不存在")
        raise HTTPException(
            status_code=405,
            detail="任务名建好就不能改了：它同时是本机落盘目录名和云端转存目录名，"
            "改了会把同一个任务的文件劈成两个目录。要换名字请删掉这个任务重建",
        )

    @router.post("/api/jobs/{job_id}/purge")
    async def purge(job_id: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        """删除整条下载任务（界面上的「删除任务」）。

        顺序是「先让 aria2 停手 → 清这次任务转存进云端的副本 → 都成了才删账」。
        **云端没清干净就中止**：回 409，任务原样留着、条目停在暂停，前端提示先补删云端
        或者选「强制删除」——`{"force": true}` 就是那个选项，照删账、把没清掉的项数回给前端。
        **盘上已经下好的文件一个都不动**——后端没有「顺手删文件」这个选项，
        想删数据请自己到 aria2 或网盘里动手。
        """

        if not state.store.get_job(job_id):
            raise HTTPException(status_code=404, detail="任务不存在")
        force = bool((payload or {}).get("force"))
        try:
            return await state.worker.purge_job(job_id, force=force)
        except CloudNotClean as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @router.get("/api/jobs/{job_id}/log")
    async def job_log(job_id: str, tail: int = 0) -> dict[str, Any]:
        """这个任务自己的日志文件（从建立任务开始，每一步的结果与进展）。

        任务记录删掉了日志也还在：它是这个任务的病历，删任务不该连病历一起烧掉。
        """

        text = joblog.read(state.cfg.logs_dir, job_id)
        path = joblog.job_log_path(state.cfg.logs_dir, job_id)
        # tail：详情页里那小块只要末尾几百行，几百 KB 的病历整份送到浏览器没必要
        lines = text.splitlines()
        shown = lines[-tail:] if tail and tail > 0 else lines
        return {
            "job_id": job_id,
            "path": str(path),
            "text": "\n".join(shown),
            "lines": len(lines),
            "truncated": len(shown) < len(lines),
        }

    @router.post("/api/tick")
    async def tick() -> dict[str, Any]:
        await state.worker.tick()
        return {"ok": True}

    
    return router
