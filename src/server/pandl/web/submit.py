"""把「一条分享」或「一个挂载路径」变成一条立刻能开工的任务。

网页那条路（`web/jobs_routes.py`）带着一身交互状态：先建任务挂起、等用户在右侧勾文件、
草稿还能不配置就先存着。MCP 没有界面，一次调用就得把账建全、立刻进调度，所以这里把
「检查 → 建任务 → 登记文件 → 定下怎么下」收成两件事：

- `submit_share()`：分享链接（可带提取码、可只挑几段路径）→ 一条转存/直取任务；
- `submit_path()`：挂载里的一个目录或一个文件 → 一条 OpenList 直链任务；
- `list_share()`：只读清单，给「先看看里面有什么，再决定下哪几个」用。

同一个分享已经有一条没跑完的任务时**不新建**，直接把新挑的文件补进去：agent 很容易把
同一句话拆成两次调用，重复建任务只会在 aria2 里排两遍同一批文件。

出错一律抛 `SubmitError(code, message, hint)`：MCP 把它翻成
`{"ok": false, "error_code": ..., "message": ..., "hint": ...}`。这里不返回 HTTP 状态码，
那是路由层的事（只有 `job_name` / `match_mount` 抛的 HTTPException 被就地翻成 SubmitError，
免得把「名字不合法」这类判断抄第二遍）。
"""

from __future__ import annotations

import posixpath
from typing import Any, Sequence

from fastapi import HTTPException

from ..api import providers
from ..api.aliyun_api import AliyunAuthError, AliyunError
from ..api.openlist_api import OpenListError, RemoteFile
from ..api.quark_api import QuarkAuthError, QuarkError
from ..api.shares import ShareError, ShareRef, parse_share, provider_label
from ..api.tianyi_api import TianyiAuthError, TianyiError
from ..api.yiyun_api import YiyunAuthError, YiyunError
from ..infra import db, text
from ..infra.config import Config
from ..pool.pipeline import LINK_MODE_OPENLIST, LINK_MODE_SHARE
from .common import (
    AppState,
    drive_for,
    free_name,
    job_aria2,
    job_dest,
    job_name,
    job_share_files,
    match_mount,
    readiness,
    read_snapshot,
    share_account,
    share_cred_hint,
    share_inspect,
    share_snapshot,
)

# 一个任务最多登记多少文件：跟网页新建任务同一个线，别让 agent 一次把整台 NAS 塞满
MAX_FILES = 5000
# 没配 mcp.max_jobs 时的兜底
MAX_JOBS = 50

SHARE_ERRORS = (
    QuarkError,
    QuarkAuthError,
    AliyunError,
    AliyunAuthError,
    TianyiError,
    TianyiAuthError,
    YiyunError,
    YiyunAuthError,
)


class SubmitError(Exception):
    """一句能直接念给 agent 听的话：哪儿不对、该怎么办。"""

    def __init__(self, code: str, message: str, hint: str = "") -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.hint = hint

    def as_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"ok": False, "error_code": self.code, "message": self.message}
        if self.hint:
            out["hint"] = self.hint
        return out


# ---------------------------------------------------------------- 共用的小检查


def _clean_paths(paths: Sequence[str] | None) -> list[str]:
    """页面/agent 传来的路径：去空白、去开头的 /、去重，保持顺序。"""

    seen: set[str] = set()
    out: list[str] = []
    for raw in paths or ():
        item = str(raw or "").strip().strip("/")
        if not item or item in seen:
            continue
        seen.add(item)
        out.append(item)
    return out


def _label(code: str) -> str:
    try:
        return provider_label(code)
    except Exception:  # 家不认识也别把整句错误弄崩
        return code or "网盘"


def _suite(cfg: Config, aria2: str) -> str:
    """任务级 aria2 套件名：空 = 用默认的；写了就必须真的有这一套。"""

    name = (aria2 or "").strip()
    if not name:
        return ""
    if name not in cfg.aria2:
        raise SubmitError(
            "unknown_aria2",
            f"没有叫「{name}」的 aria2 套件",
            f"可用的是：{'、'.join(cfg.aria2) or '（一套都没配）'}",
        )
    return name


def _check_room(state: AppState) -> None:
    """同时在跑的任务上限：agent 一发疯能一口气堆几十条，网页上看得见却点不过来。"""

    limit = int(state.cfg.mcp_max_jobs or MAX_JOBS)
    active = [
        job
        for job in state.store.list_jobs()
        if job.get("status") not in ("completed", "failed", "cancelled")
    ]
    if len(active) >= limit:
        raise SubmitError(
            "too_many_jobs",
            f"已经有 {len(active)} 条没跑完的任务了（上限 {limit} 条）",
            "先把跑完或不要的任务删掉，或者把 MCP 的同时任务上限调大",
        )


def _name(state: AppState, raw: str, fallback: str) -> str:
    """用户给了名字就按网页那套规矩校验，没给就从分享标题/目录名派生一个不重名的。"""

    try:
        if (raw or "").strip():
            return job_name(state, raw.strip())
        return free_name(state, fallback)
    except HTTPException as exc:  # 命名规则只写一遍，在 common.job_name 里
        raise SubmitError("bad_name", str(exc.detail)) from None


def _plan(cfg: Config, share: ShareRef, transfer: bool | None) -> tuple[str, bool]:
    """这条分享怎么下：先转存还是直接取链，以及对应的 link_mode。

    默认按厂商说法（`needs_transfer`），盘上如果写了 `share_default` 就听盘的。
    `link_mode` 的取值跟网页一致：``""`` = 本项目自己取链，``openlist`` = 走 OpenList，
    ``share`` = 不转存、直接从分享取链。
    """

    want = providers.needs_transfer(share.provider) is not False
    drive = drive_for(cfg, share.provider)
    if transfer is None:
        if drive is not None and drive.share_default == "direct":
            want = False
        elif drive is not None and drive.share_default == "transfer":
            want = True
    else:
        want = bool(transfer)

    if not want and not providers.supports_share_direct(share.provider):
        raise SubmitError(
            "transfer_required",
            f"{_label(share.provider)}的分享得先转存到自己盘里才能取到直链",
            "把 transfer 设成 true，或者干脆不传这个参数（默认就按厂商说法）",
        )
    if not want and not providers.supports_direct(share.provider):
        raise SubmitError(
            "transfer_required",
            f"{_label(share.provider)}不转存也没法直接取链",
            "把 transfer 设成 true",
        )
    if want:
        return ("" if providers.supports_direct(share.provider) else LINK_MODE_OPENLIST), True
    return LINK_MODE_SHARE, False


def _resolve_url(cfg: Config, share_url: str, share_pwd: str) -> ShareRef:
    url = (share_url or "").strip()
    if not url:
        raise SubmitError(
            "source_required",
            "要么给 share_url（分享链接），要么给 path（网盘挂载里的路径）",
        )
    try:
        share = parse_share(url, share_pwd or "")
    except ShareError as exc:
        raise SubmitError(
            "share_unrecognized",
            str(exc),
            "支持夸克、阿里云盘、天翼云盘、移动云盘的分享链接，例如 https://pan.quark.cn/s/xxxx",
        ) from None
    if not providers.supports_shares(share.provider):
        raise SubmitError(
            "provider_not_supported",
            f"{_label(share.provider)}的分享还没接下载",
            "目前能下：夸克、阿里云盘、天翼云盘、移动云盘",
        )
    return share


def _account_of(cfg: Config, share: ShareRef) -> Any:
    account = share_account(cfg, share.provider)
    if account is None:
        raise SubmitError(
            "no_account",
            f"这是{_label(share.provider)}的分享，但下载池里没有填了凭据的{_label(share.provider)}账号",
            share_cred_hint(share.provider),
        )
    return account


def _ready(cfg: Config, share: ShareRef) -> None:
    ok, why = readiness(cfg, drive_for(cfg, share.provider), share)
    if not ok:
        raise SubmitError("share_not_ready", why or "这条分享现在下不了")


async def _read_share(state: AppState, share: ShareRef) -> tuple[str, list[dict[str, Any]], str]:
    """读分享清单；各家的报错统一翻成 share_unreadable。"""

    account = _account_of(state.cfg, share)
    try:
        return await share_inspect(state, account, share)
    except SHARE_ERRORS as exc:
        raise SubmitError(
            "share_unreadable",
            text.cant_read_share(exc),
            "链接和提取码再确认一下；夸克/阿里/天翼/移动的分享都可能过期或被取消",
        ) from None


def _pick(files: list[dict[str, Any]], wanted: list[str]) -> tuple[list[dict[str, Any]], list[str]]:
    """按路径挑文件：命中的留下，没命中的单独回给调用方（不整单失败）。"""

    if not wanted:
        return files, []
    by_rel = {str(item.get("rel_path") or ""): item for item in files}
    kept: list[dict[str, Any]] = []
    unmatched: list[str] = []
    for want in wanted:
        hit = by_rel.get(want)
        if hit is None:
            # 允许写目录：`剧集/第一季` 把这一层下面的都带上
            prefix = want.rstrip("/") + "/"
            children = [item for item in files if str(item.get("rel_path") or "").startswith(prefix)]
            if children:
                kept.extend(children)
            else:
                unmatched.append(want)
            continue
        kept.append(hit)
    unique: dict[str, dict[str, Any]] = {}
    for item in kept:
        unique[str(item.get("rel_path") or "")] = item
    return list(unique.values()), unmatched


def _pending_same_share(state: AppState, share: ShareRef) -> dict[str, Any] | None:
    for job in state.store.list_jobs():
        if job.get("share_id") != share.share_id:
            continue
        if (job.get("provider") or "") != share.provider:
            continue
        if job.get("status") in ("completed", "failed", "cancelled"):
            continue
        return job
    return None


async def _summary(
    state: AppState,
    job_id: str,
    *,
    reused: bool = False,
    appended: int = 0,
    unmatched: list[str] | None = None,
) -> dict[str, Any]:
    job = state.store.get_job(job_id) or {}
    entries = state.store.list_entries(job_id)
    return {
        "ok": True,
        "job_id": job_id,
        "name": job.get("name", ""),
        "status": job.get("status", ""),
        "provider": job.get("provider", ""),
        "provider_label": _label(job.get("provider", "")) if job.get("provider") else "",
        "share_id": job.get("share_id", ""),
        # 下完要不要删网盘原件（分享是转存副本，挂载路径是用户自己那份）
        "delete_after": job.get("delete_after") or "",
        "files": len(entries),
        "bytes": sum(int(item.get("size") or 0) for item in entries),
        "dest": job_dest(state, job, entries),
        "transfer": bool(job.get("transfer")),
        "link_mode": job.get("link_mode", ""),
        "aria2": job.get("aria2") or state.cfg.default_aria2,
        "reused": reused,
        "appended": appended,
        "unmatched": unmatched or [],
        "paused": bool(job.get("paused")),
        "message": (
            "这条分享已经有一个没跑完的任务了，新挑的文件加进了同一条"
            if reused
            else "建好了，下一轮调度就会开始下"
        ),
    }


# ---------------------------------------------------------------- 对外的三件事


async def list_share(
    state: AppState, *, share_url: str, share_pwd: str = "", path: str = "", limit: int = 300
) -> dict[str, Any]:
    """只读：这条分享里有什么文件（给 agent 先看清单再挑）。

    `path` 只在这个前缀下面回（"看一眼 Season 2 里有什么"）；`limit` 是返回条数上限，
    别对着一个 5000 条的分享把清单整个吐给模型。
    """

    share = _resolve_url(state.cfg, share_url, share_pwd)
    _ready(state.cfg, share)
    title, files, root = await _read_share(state, share)
    prefix = (path or "").strip().strip("/")
    if prefix:
        head = prefix + "/"
        files = [item for item in files if str(item.get("rel_path") or "").startswith(head)]
        if not files:
            raise SubmitError(
                "path_not_found",
                f"分享里没有「{prefix}」这一层",
                "不带 path 再调一次看完整清单",
            )
    cap = max(1, min(int(limit or 300), MAX_FILES))
    shown = [
        {
            "path": str(item.get("rel_path") or ""),
            "name": str(item.get("name") or ""),
            "size": int(item.get("size") or 0),
        }
        for item in files[:cap]
    ]
    return {
        "ok": True,
        "provider": share.provider,
        "provider_label": _label(share.provider),
        "share_id": share.share_id,
        "title": title,
        "root_fid": root,
        "total_files": len(files),
        "total_bytes": sum(int(item.get("size") or 0) for item in files),
        "shown": len(shown),
        "truncated": len(shown) < len(files),
        "files": shown,
        "hint": "把想要的路径放进 submit_download 的 paths 里；不传 paths 就是全下",
    }


async def submit_share(
    state: AppState,
    *,
    share_url: str,
    share_pwd: str = "",
    paths: Sequence[str] | None = None,
    name: str = "",
    transfer: bool | None = None,
    aria2: str = "",
) -> dict[str, Any]:
    """一条分享 → 一条任务（同一个分享已有没跑完的任务时，只把新挑的文件补进去）。"""

    cfg = state.cfg
    share = _resolve_url(cfg, share_url, share_pwd)
    _ready(cfg, share)
    wanted = _clean_paths(paths)

    existing = _pending_same_share(state, share)
    if existing is not None:
        return await _extend(state, existing, wanted, name=name, aria2=aria2)

    _check_room(state)
    title, files, root = await _read_share(state, share)
    if not files:
        raise SubmitError(
            "empty_share",
            f"「{title or share.share_id}」里一个文件都没有",
            "确认链接是不是指向某个空目录；夸克分享有时要进子目录才有内容",
        )

    picked, unmatched = _pick(files, wanted)
    if not picked:
        raise SubmitError(
            "path_not_found",
            f"这些路径都不在这个分享里：{'、'.join(unmatched)}",
            "先调 share_files 看清单，路径要跟清单里的 path 一模一样",
        )

    mode, want = _plan(cfg, share, transfer)
    suite = _suite(cfg, aria2)
    job_label = _name(state, name, title or f"{_label(share.provider)} {share.share_id}")
    # 任务挂在「能下这条分享的那块盘」上：没配盘就只能拿 provider 当 key
    drive = drive_for(cfg, share.provider)

    job_id = state.store.create_job(
        drive=drive.key if drive else share.provider,
        mount=drive.mount if drive else "",
        subpath="",
        name=job_label,
        delete_after="cloud" if want else "",
        share_id=share.share_id,
        share_pwd=share.pwd,
        share_url=share.url,
        share_root_fid=root,
        provider=share.provider,
        aria2=suite,
        link_mode=mode,
        # 立刻 configured：网页那套「先挂起等勾选」在这里没意义，agent 一次调用就要结果
        share_files=share_snapshot(title, picked),
        transfer=want,
    )
    state.store.add_share_entries(job_id, picked)
    total = sum(int(item.get("size") or 0) for item in picked)
    state.store.event(
        "info",
        f"MCP 提交了「{job_label}」：{len(picked)} 个文件"
        + ("（先转存到自己盘里，下完即删副本）" if want else "（直接从分享取链，不占盘位）"),
        job_id=job_id,
    )
    out = await _summary(state, job_id, unmatched=unmatched)
    out["files"] = len(picked)
    out["bytes"] = total
    return out


async def _extend(
    state: AppState, job: dict[str, Any], wanted: list[str], *, name: str = "", aria2: str = ""
) -> dict[str, Any]:
    """把新挑的文件补进已经存在的那条任务。

    agent 经常先下第一集，过一会儿又说「再加两集」；这里不新建任务，只追加条目——
    任务名、落盘目录、云端转存目录都还是同一个。
    """

    if name.strip() and name.strip() != job.get("name"):
        raise SubmitError(
            "job_exists",
            f"这条分享已经有一个没跑完的任务「{job.get('name')}」了，名字不能在这儿改",
            "同一个分享的追加只能往原任务里加文件；想换名字请先删掉那条任务",
        )
    if aria2.strip():
        _suite(state.cfg, aria2)  # 只校验，不改变已有任务的套件（改了会把文件劈到两个目录）

    title, listed = read_snapshot(job)
    if not listed:  # 老任务没存清单：现读一次分享，别让「追加」在分享任务上失效
        title, listed = await job_share_files(state, job)
    picked, unmatched = _pick(listed, wanted)
    if not picked:
        raise SubmitError(
            "path_not_found",
            f"这些路径都不在这个分享里：{'、'.join(unmatched) or '（没给 paths）'}",
            "先调 share_files 看清单再挑",
        )

    have = {entry["rel_path"] for entry in state.store.list_entries(job_id=job["id"])}
    fresh = [item for item in picked if str(item.get("rel_path") or "") not in have]
    if not fresh:
        out = await _summary(state, job["id"], reused=True)
        out["message"] = "这几个文件本来就在这条任务里了，没有重复加"
        return out

    state.store.add_share_entries(job["id"], fresh)
    if job.get("status") in ("completed", "failed", "cancelled") or job.get("await_pick"):
        state.store.update_job(job["id"], status="running", paused=0, await_pick=0)
    state.store.event(
        "info",
        f"MCP 又加了 {len(fresh)} 个文件到这条任务",
        job_id=job["id"],
    )
    return await _summary(state, job["id"], reused=True, appended=len(fresh), unmatched=unmatched)


async def submit_path(
    state: AppState,
    *,
    path: str,
    name: str = "",
    recursive: bool = True,
    aria2: str = "",
    delete_after: str = "",
) -> dict[str, Any]:
    """挂载里的一个目录/文件 → 一条任务（走 OpenList 直链，不碰分享）。"""

    cfg = state.cfg
    raw = (path or "").strip()
    if not raw:
        raise SubmitError(
            "source_required",
            "要么给 share_url（分享链接），要么给 path（网盘挂载里的路径）",
        )
    try:
        drive, sub = match_mount(cfg, raw)
    except HTTPException as exc:
        mounts = "、".join(item.mount for item in cfg.drives.values()) or "（一块盘都没配）"
        raise SubmitError("path_not_mounted", str(exc.detail), f"现有挂载：{mounts}") from None

    ok, why = readiness(cfg, drive, None)
    if not ok:
        raise SubmitError("not_ready", why or "这块盘现在下不了")

    single: RemoteFile | None = None
    if sub:
        info = await _stat(state, drive.mount, sub)
        if not info["is_dir"]:
            single = RemoteFile(
                path=_join(drive.mount, sub),
                rel_path=info["name"],
                name=info["name"],
                size=info["size"],
            )
            # 单文件任务的根目录退到它上一层，rel_path 才是一个文件名
            sub = posixpath.dirname(sub)
    if single is not None:
        files = [single]
    else:
        try:
            files = await state.openlist.walk(
                drive.mount, sub, recursive=bool(recursive), max_files=MAX_FILES
            )
        except OpenListError as exc:
            raise SubmitError("openlist_unreachable", f"读目录失败：{exc}") from None
    if not files:
        raise SubmitError(
            "nothing_to_download",
            f"「{raw}」下面一个文件都没有",
            "确认路径写对了；空目录、只有子目录没有文件都会走到这里",
        )

    _check_room(state)
    suite = _suite(cfg, aria2)
    fallback = f"{drive.key} {single.name}" if single is not None else f"{drive.key} {sub or '根目录'}"
    job_label = _name(state, name, fallback)
    job_id = state.store.create_job(
        drive=drive.key,
        mount=drive.mount,
        subpath=sub,
        name=job_label,
        aria2=suite,
        delete_after="cloud" if (delete_after or "").strip().lower() == "cloud" else "",
    )
    state.store.add_entries(job_id, [(item.rel_path, item.name, item.size) for item in files])
    total = sum(int(item.size or 0) for item in files)
    state.store.event(
        "info", f"MCP 提交了「{job_label}」：{len(files)} 个文件（走 OpenList 直链）", job_id=job_id
    )
    out = await _summary(state, job_id)
    out["path"] = raw
    out["files"] = len(files)
    out["bytes"] = total
    out["truncated"] = len(files) >= MAX_FILES
    return out


async def _stat(state: AppState, mount: str, sub: str) -> dict[str, Any]:
    target = _join(mount, sub)
    try:
        return await state.openlist.stat(target)
    except OpenListError as exc:
        raise SubmitError("openlist_unreachable", f"读不到「{target}」：{exc}") from None


def _join(mount: str, sub: str) -> str:
    parts = [part.strip("/") for part in (mount, sub) if part and part.strip("/")]
    return "/" + "/".join(parts)


# ---------------------------------------------------------------- 读账本（MCP 的三个查询工具）


def job_row(state: AppState, job: dict[str, Any]) -> dict[str, Any]:
    """任务一眼能看懂的摘要：进度按字节算，失败数单列。"""

    entries = state.store.list_entries(job_id=job["id"])
    counts: dict[str, int] = {}
    total = 0
    done = 0
    for entry in entries:
        counts[entry["status"]] = counts.get(entry["status"], 0) + 1
        size = int(entry.get("size") or 0)
        total += size
        if entry["status"] in (db.STATUS_VERIFIED, db.STATUS_CLEANED, db.STATUS_REMOVED):
            done += size
    row: dict[str, Any] = {
        "job_id": job["id"],
        "name": job.get("name", ""),
        "status": job.get("status", ""),
        "paused": bool(job.get("paused")),
        "provider": job.get("provider", ""),
        "provider_label": _label(job.get("provider", "")) if job.get("provider") else "",
        "share_id": job.get("share_id", ""),
        # 下完要不要删网盘原件（分享是转存副本，挂载路径是用户自己那份）
        "delete_after": job.get("delete_after") or "",
        "dest": job_dest(state, job, entries),
        "files": len(entries),
        "bytes": total,
        "done_bytes": done,
        "percent": round(done * 100.0 / total, 1) if total else 0.0,
        "failed": counts.get(db.STATUS_FAILED, 0),
        "counts": counts,
        "created_at": job.get("created_at"),
        "updated_at": job.get("updated_at"),
    }
    # 任务「在跑却一动不动」时，光看 status 是 running 什么也说明不了：容量不够、
    # aria2 排队到水位、网盘说没空间（各家都有，网页上也显示这一句）——谁卡住就说谁。
    suite = job_aria2(state, entries, job)
    row["aria2"] = suite.name if suite else ""
    row["aria2_choice"] = str(job.get("aria2") or "")
    waiting = state.worker.queue_waiting(job)
    if waiting:
        row["waiting"] = waiting.get("text") or ""
    return row
