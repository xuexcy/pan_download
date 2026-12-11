
import asyncio
import json
import posixpath
import re
import time
from typing import Any

from fastapi import HTTPException, Response

from ..api.aria2_api import Aria2Client
from ..api.openlist_api import OpenListClient, OpenListError
from ..api.aliyun_api import AliyunError
from ..api.tianyi_api import TianyiError
from ..api.yiyun_api import YiyunError
from ..api.quark_api import QuarkError
from ..api import providers
from ..api.shares import ShareError, ShareRef, parse_share, provider_label
from ..infra import auth, db, session_store, text
from ..infra.config import Aria2Conf, Config, ConfigError, DriveConf, web_dir
from ..infra.db import Store
from ..pool.pipeline import Worker, job_slug
from ..pool.aliyun_account import AliyunAccount
from ..pool.quark_account import QuarkAccount
from ..pool.tianyi_account import TianyiAccount, borrowed_family
from ..pool.yiyun_account import YiyunAccount

WEB_DIR = web_dir()

class AppState:
    def __init__(self, cfg: Config):
        self.store = Store(cfg.db_path, logs_dir=cfg.logs_dir)
        # 挂上 /mcp 之后的那个 token 门（没装 fastmcp / 没配 token 时就是 None），
        # 设置页的「测试」拿它走一遍真协议
        self.mcp_gate: Any = None
        self.worker: Worker | None = None
        self.task: asyncio.Task | None = None
        self.share_lists: dict[str, tuple[float, str, list[dict[str, Any]]]] = {}
        # 新建分享任务时目录结构放到后台读：这两个账本让「读着呢」和「读挂了」都看得见
        self.share_tasks: dict[str, asyncio.Task] = {}
        self.share_errors: dict[str, str] = {}
        self.rebuild(cfg)

    def rebuild(self, cfg: Config) -> None:
        old_openlist = getattr(self, "openlist", None)
        old_aria2s = getattr(self, "aria2s", {})
        old_quarks = getattr(self, "quarks", {})
        old_aliyuns = getattr(self, "aliyuns", {})
        old_tianyis = getattr(self, "tianyis", {})
        old_yiyuns = getattr(self, "yiyuns", {})
        self.cfg = cfg
        self.store.set_logs_dir(cfg.logs_dir)   # 设置里改了日志目录：不用重启也跟上
        self.openlist = OpenListClient(cfg.openlist_base_url, cfg.openlist_token, cfg.openlist_timeout)
        self.aria2s = {name: Aria2Client(conf.rpc_url, conf.secret, conf.timeout) for name, conf in cfg.aria2.items()}
        self.quarks = {
            key: QuarkAccount.open(
                key, conf.cookie, root_fid=conf.root_fid, timeout=cfg.openlist_timeout
            )
            for key, conf in cfg.drives.items()
            if conf.provider_code == "quark" and conf.cookie
        }
        self.aliyuns = {
            key: AliyunAccount.open(
                key, conf.refresh_token, root_fid=conf.root_fid, timeout=cfg.openlist_timeout
            )
            for key, conf in cfg.drives.items()
            if conf.provider_code == "aliyun" and conf.refresh_token
        }
        self.tianyis = {
            key: TianyiAccount.open(
                key,
                conf.access_token,
                conf.refresh_token,
                root_fid=conf.root_fid,
                family_id=conf.family_id,
                session_key=str(session_store.load(conf.provider_code).get("session_key") or ""),
                session_secret=str(session_store.load(conf.provider_code).get("session_secret") or ""),
                family_session_key=str(session_store.load(conf.provider_code).get("family_session_key") or ""),
                family_session_secret=str(session_store.load(conf.provider_code).get("family_session_secret") or ""),
                timeout=cfg.openlist_timeout,
            )
            for key, conf in cfg.drives.items()
            if conf.provider_code == "tianyi"
        }
        self.yiyuns = {
            key: YiyunAccount.open(
                key, conf.authorization, root_fid=conf.root_fid, timeout=cfg.openlist_timeout
            )
            for key, conf in cfg.drives.items()
            if conf.provider_code == "mobile" and conf.authorization
        }
        if self.worker:
            self.worker.reconfigure(
                cfg, self.openlist, self.aria2s, self.quarks, self.aliyuns, self.tianyis, self.yiyuns
            )
        else:
            self.worker = Worker(
                cfg, self.store, self.openlist, self.aria2s,
                quarks=self.quarks, aliyuns=self.aliyuns, tianyis=self.tianyis, yiyuns=self.yiyuns,
            )
        if old_openlist is not None:
            asyncio.create_task(
                _quiet_close(
                    old_openlist, old_aria2s, old_quarks, old_aliyuns, old_tianyis, old_yiyuns
                )
            )
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return
        asyncio.create_task(self.sync_accounts())

    async def sync_quark_accounts(self) -> dict[str, QuarkAccount]:
        for key, drive in self.cfg.drives.items():
            if drive.provider_code != "quark" or key in self.quarks or not drive.cookie:
                continue
            self.quarks[key] = QuarkAccount.open(
                key, drive.cookie, root_fid=drive.root_fid or "0",
                timeout=self.cfg.openlist_timeout,
            )
        return self.quarks

    async def sync_accounts(self) -> None:
        await self.sync_quark_accounts()
        await self.sync_aliyun_accounts()
        await self.sync_tianyi_accounts()
        await self.sync_yiyun_accounts()

    async def sync_tianyi_accounts(self) -> dict[str, TianyiAccount]:
        for key, drive in self.cfg.drives.items():
            if drive.provider_code != "tianyi":
                continue
            family_id, family_root = await borrowed_family(self.openlist, drive)
            root_fid = drive.root_fid
            if family_id and (not root_fid or root_fid == "0"):
                root_fid = family_root or root_fid
            account = self.tianyis.get(key)
            if account is not None:
                if family_id and account.family_id != family_id:
                    account.family_id = family_id
                    account.root_fid = root_fid or account.root_fid
                    account._bases.clear()
                continue
            saved = session_store.load(drive.provider_code)
            if len(str(saved.get("session_key") or "")) < 16:
                saved = {}
            if not (saved or drive.access_token or drive.refresh_token):
                continue
            self.tianyis[key] = TianyiAccount.open(
                key,
                drive.access_token,
                drive.refresh_token,
                root_fid=root_fid or "0",
                family_id=family_id,
                session_key=str(saved.get("session_key") or ""),
                session_secret=str(saved.get("session_secret") or ""),
                family_session_key=str(saved.get("family_session_key") or ""),
                family_session_secret=str(saved.get("family_session_secret") or ""),
                timeout=self.cfg.openlist_timeout,
            )
        return self.tianyis

    async def sync_yiyun_accounts(self) -> dict[str, YiyunAccount]:
        for key, drive in self.cfg.drives.items():
            if drive.provider_code != "mobile" or key in self.yiyuns or not drive.authorization:
                continue
            self.yiyuns[key] = YiyunAccount.open(
                key, drive.authorization, root_fid=drive.root_fid,
                timeout=self.cfg.openlist_timeout,
            )
        return self.yiyuns

    async def sync_aliyun_accounts(self) -> dict[str, AliyunAccount]:
        for key, drive in self.cfg.drives.items():
            if drive.provider_code != "aliyun" or key in self.aliyuns or not drive.refresh_token:
                continue
            self.aliyuns[key] = AliyunAccount.open(
                key, drive.refresh_token, root_fid=drive.root_fid or "0",
                timeout=self.cfg.openlist_timeout,
            )
        return self.aliyuns

    async def aclose(self) -> None:
        if self.task:
            self.worker.stop()
            self.task.cancel()
            try:
                await self.task
            except (asyncio.CancelledError, Exception):
                pass
        await self.openlist.aclose()
        for client in self.aria2s.values():
            await client.aclose()
        for client in self.quarks.values():
            await client.aclose()
        for client in self.aliyuns.values():
            await client.aclose()
        for client in self.tianyis.values():
            await client.aclose()
        for client in self.yiyuns.values():
            await client.aclose()
        self.store.close()


async def _quiet_close(
    openlist: OpenListClient,
    aria2s: dict[str, Aria2Client],
    quarks: dict[str, QuarkAccount] | None = None,
    aliyuns: dict[str, AliyunAccount] | None = None,
    tianyis: dict[str, TianyiAccount] | None = None,
    yiyuns: dict[str, YiyunAccount] | None = None,
) -> None:
    try:
        await openlist.aclose()
        for client in aria2s.values():
            await client.aclose()
        for client in (quarks or {}).values():
            await client.aclose()
        for client in (aliyuns or {}).values():
            await client.aclose()
        for client in (tianyis or {}).values():
            await client.aclose()
        for client in (yiyuns or {}).values():
            await client.aclose()
    except Exception:
        pass


def job_aria2(
    state: AppState, entries: list[dict[str, Any]], job: dict[str, Any] | None = None
) -> Aria2Conf | None:

    name = next((e.get("aria2") for e in entries if e.get("aria2")), "")
    for candidate in (name, str((job or {}).get("aria2") or "")):
        if not candidate:
            continue
        try:
            return state.cfg.aria2_conf(candidate)
        except ConfigError:
            continue
    try:
        return state.cfg.aria2_conf()
    except ConfigError:
        return None


def stamp(result: dict[str, Any]) -> dict[str, Any]:
    """在健康检查结果里钉上「这一下的时刻」（精确到秒）。

    只给绿黄红不等于给状态：用户没法判断这个灯是三分钟前测的、还是昨天测完就一直摆着。
    时刻由后端生成，免得浏览器时钟不准。
    """

    return {**result, "checked_at": time.strftime("%Y-%m-%d %H:%M:%S")}


def share_snapshot(title: str, files: list[dict[str, Any]]) -> str:
    """分享清单落进 `jobs.share_files` 的样子：只留挑文件/转存要用的字段。

    `share_token` 是夸克那边每个文件的临时票据（几分钟就过期），只在服务端流转，
    前端一次都没读过——列表接口里它是被藏掉的。
    """

    kept = [
        {
            "rel_path": str(item.get("rel_path") or ""),
            "name": str(item.get("name") or ""),
            "size": int(item.get("size") or 0),
            "share_fid": str(item.get("share_fid") or ""),
            "share_token": str(item.get("share_token") or ""),
        }
        for item in files
    ]
    return json.dumps({"title": str(title or ""), "files": kept}, ensure_ascii=False)


def read_snapshot(job: dict[str, Any]) -> tuple[str, list[dict[str, Any]]]:
    """读回上面存的那份清单；早先的任务存的是裸数组，也认。"""

    raw = job.get("share_files") or "[]"
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return "", []
    if isinstance(data, list):
        return "", [item for item in data if isinstance(item, dict)]
    if not isinstance(data, dict):
        return "", []
    files = data.get("files")
    return str(data.get("title") or ""), [item for item in files or [] if isinstance(item, dict)]


def job_dest(state: AppState, job: dict[str, Any], entries: list[dict[str, Any]]) -> str:
    """任务的落盘目录，只用于显示。

    套件里没配 `dest_dir` 时，真正的前缀要等提交时问远端 aria2 才知道（它的 `dir`），
    这里用 `…` 占位，别假装就是任务名。
    """
    conf = job_aria2(state, entries, job)
    slug = job_slug(job)
    if conf is None or not conf.dest_dir.strip():
        return f"…/{slug}"
    return posixpath.join(conf.dest_dir.strip().rstrip("/"), slug)


def issue_cookie(response: Response, cfg: Config) -> Response:
    if not (cfg.access_code_hash and cfg.access_secret):
        return response
    value, expires = auth.issue(cfg.access_secret, cfg.access_session_days)
    response.set_cookie(
        auth.COOKIE_NAME,
        value,
        max_age=max(60, expires - int(time.time())),
        httponly=True,
        samesite="lax",
        path="/",
    )
    return response


def match_mount(cfg: Config, path: str) -> tuple[DriveConf, str]:

    clean = "/" + (path or "").strip().strip("/")
    best: tuple[str, DriveConf] | None = None
    for drive in cfg.drives.values():
        mount = drive.mount.rstrip("/") or "/"
        if clean == mount or clean.startswith(mount + "/") or mount == "/":
            if best is None or len(mount) >= len(best[0]):
                best = (mount, drive)
    if best is None:
        mounts = "、".join(sorted(d.mount for d in cfg.drives.values())) or "（没有配置网盘）"
        raise HTTPException(status_code=400, detail=f"「{path}」不在任何网盘挂载下；现有挂载：{mounts}")
    mount, drive = best
    return drive, clean[len(mount):].strip("/")

def drive_for(cfg: Config, provider: str) -> DriveConf | None:
    return next((d for d in cfg.drives.values() if d.provider_code == provider), None)


QUARK_DRIVERS = ("Quark", "QuarkUC", "quark", "quark_uc")

# 分享转存要用本项目自己的凭据：夸克认网页 Cookie，阿里云盘认扫码登录换来的
# refresh_token，天翼云盘认扫码登录换来的会话（access_token / refresh_token 在设置里，
# 签名用的 sessionKey 运行时再换）。没有这样凭据的盘不算可用。
SHARE_CRED = {
    "quark": "cookie",
    "aliyun": "refresh_token",
    "tianyi": "access_token",
    "mobile": "authorization",
}


def share_account(cfg: Config, provider: str) -> DriveConf | None:
    """分享转存该用哪个盘：找一家有本项目自己凭据的（见 SHARE_CRED）。"""

    field = SHARE_CRED.get(provider, "cookie")
    same = [
        d for d in cfg.drives.values()
        if d.provider_code == provider and str(getattr(d, field, "") or "")
    ]
    return same[0] if same else None


SHARE_CRED_HINT = {"aliyun": text.TOKEN_HINT, "tianyi": text.TIANYI_HINT, "mobile": text.YIYUN_HINT}


def share_cred_hint(provider: str) -> str:
    """缺凭据时该去填哪一样——三家不是同一个东西，别都提示"填 Cookie"。"""

    return SHARE_CRED_HINT.get(provider, text.COOKIE_HINT)


SHARE_POOLS = {"quark": "quarks", "aliyun": "aliyuns", "tianyi": "tianyis", "mobile": "yiyuns"}


def share_pool(state: AppState, provider: str) -> dict[str, Any]:
    """这一家的账号客户端表：夸克在 state.quarks，阿里在 state.aliyuns，天翼在 state.tianyis。"""

    return getattr(state, SHARE_POOLS.get(provider, "quarks"))


def share_error(provider: str, message: str) -> Exception:
    """同一个失败按网盘抛对应家的错误类型，路由那边分得清是"账号问题"还是"别的"。"""

    if provider == "aliyun":
        return AliyunError(message)
    if provider == "tianyi":
        return TianyiError(message)
    if provider == "mobile":
        return YiyunError(message)
    return QuarkError(message)


async def openlist_storage(state: AppState, drive: DriveConf) -> dict[str, Any]:
    try:
        rows = await state.openlist.storages()
    except OpenListError:
        return {}
    mount = (drive.mount or "").rstrip("/")
    for row in rows:
        if str(row.get("driver") or "") not in QUARK_DRIVERS:
            continue
        if str(row.get("mount_path") or "").rstrip("/") == mount:
            return row
    return {}


def quark_cookie(drive: DriveConf) -> tuple[str, str]:
    """本项目只用自己存的 Cookie；不再向 OpenList 的同挂载存储借。"""

    if drive.cookie:
        return drive.cookie, "设置里填的"
    return "", ""


def share_credential(drive: DriveConf) -> tuple[str, str]:
    """分享转存要用的那一样凭据，和它从哪来——夸克 Cookie，阿里 refresh_token，天翼会话。"""

    if drive.provider_code == "mobile":
        token = str(drive.authorization or "")
        return token, ("设置里扫码登录的" if token else "")
    if drive.provider_code in ("aliyun", "tianyi"):
        field = SHARE_CRED.get(drive.provider_code, "refresh_token")
        token = str(getattr(drive, field, "") or "")
        return token, ("设置里扫码登录的" if token else "")
    return quark_cookie(drive)


async def quark_account(state: AppState, drive: DriveConf) -> tuple[QuarkAccount | None, str]:

    account = state.quarks.get(drive.key)
    if account is not None:
        return account, "缓存"
    cookie, source = quark_cookie(drive)
    if not cookie:
        return None, ""
    await state.sync_accounts()
    return state.quarks.get(drive.key), source

def readiness(cfg: Config, drive: DriveConf | None, share: ShareRef | None) -> tuple[bool, str]:

    if share is None:
        if drive is None:
            return False, "设置里还没有对应的网盘"
        if drive.direct and drive.provider_code == "quark" and not drive.cookie:
            return False, f"{drive.mount} 选了「直连网盘」，但还没填 Cookie：{text.NO_QUARK_COOKIE}"
        if drive.direct and drive.provider_code == "tianyi":
            saved = session_store.load(drive.provider_code)
            if len(str(saved.get("session_key") or "")) < 16:
                saved = {}
            if not (saved or drive.access_token or drive.refresh_token):
                return False, (
                    f"{drive.mount} 选了「直连网盘」，但还没登录天翼云盘：{text.FILL_TIANYI_TOKEN}"
                )
        if drive.direct and drive.provider_code == "mobile" and not drive.authorization:
            return False, (
                f"{drive.mount} 选了「直连网盘」，但还没登录移动云盘：{text.FILL_YIYUN_TOKEN}"
            )
        if drive.direct and drive.provider_code == "aliyun" and not drive.refresh_token:
            return False, (
                f"{drive.mount} 选了「直连网盘」，但还没登录阿里云盘：{text.FILL_ALIYUN_TOKEN}"
            )
        return True, f"已挂载路径：{drive.mount}"
    why = providers.share_reason(share)
    if why:
        return False, f"识别为{share.label}分享（ID {share.share_id}）：{why}"
    account = share_account(cfg, share.provider)
    if account is None:
        return False, (
            f"识别为{share.label}分享（ID {share.share_id}），但下载池里还没有可用的{share.label}账号："
            f"去网盘页加一个并填好凭据（{share_cred_hint(share.provider)}）——分享转存要用它"
        )
    root = getattr(account, "share_root", "") or "pan_download"
    return True, (
        f"识别为{share.label}分享（ID {share.share_id}）。保存后逐个转存到「{account.key}」挂载目录下的 "
        f"{root}/<任务名>/ 再下载，每个文件下完就删副本（目录名在网盘齿轮里可改）"
    )

def target_of(cfg: Config, body: dict[str, Any]) -> tuple[DriveConf, str, ShareRef | None, bool, str]:

    link = str(body.get("url") or "").strip()
    path = str(body.get("path") or "").strip()
    if link:
        try:
            share = parse_share(link, str(body.get("pwd") or ""))
        except ShareError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        drive = drive_for(cfg, share.provider)
        ok, why = readiness(cfg, drive, share)
        if drive is None:
            raise HTTPException(status_code=400, detail=why)
        return drive, "", share, ok, why
    if path:
        drive, sub = match_mount(cfg, path)
        ok, why = readiness(cfg, drive, None)
        return drive, sub, None, ok, why
    drive_key = str(body.get("drive") or "").strip()
    subpath = str(body.get("subpath") or "").strip().strip("/")
    try:
        drive = cfg.drive(drive_key)
    except ConfigError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    ok, why = readiness(cfg, drive, None)
    return drive, subpath, None, ok, why

async def share_inspect(
    app_state: AppState, account: DriveConf, share: ShareRef
) -> tuple[str, list[dict[str, Any]], str]:
    """列出这条分享里能下的文件，返回 (标题, 文件, 实际当树根用的 fid)。

    链接指到分享里的某个子目录时（只有夸克能给到这一层：`#/list/share/<fid>`），**就只列
    那一层**：树根是它、`rel_path` 从它下面算起，转存时也不会多套一层目录名
    （否则 `B ハ佡/4K HDR.mkv` 会在自己盘上变成 `<挂载>/<转存目录>/<任务名>/B ハ佡/4K HDR.mkv`）。
    返回的 fid 要存进任务：后面转存时重走一遍分享，得用同一个根，不然文件对不上。
    """

    await app_state.sync_accounts()
    provider = account.provider_code
    client = share_pool(app_state, provider).get(account.key)
    if client is None:
        missing = {
            "aliyun": text.NO_ALIYUN_TOKEN,
            "tianyi": text.NO_TIANYI_TOKEN,
            "mobile": text.NO_YIYUN_TOKEN,
        }.get(provider, text.NO_QUARK_COOKIE)
        raise share_error(provider, missing)
    token = await client.api.share_token(share.share_id, share.pwd)
    title, root = await client.api.share_root(share.share_id, token)
    if provider != "quark" or not share.fid:
        files = await client.api.walk_share(share.share_id, token, root_fid=root)
        return title, files, root
    top = await client.api.share_locate(share.share_id, token, share.fid)
    if top and top["dir"] and top["name"]:
        # 任务名默认用那一层的目录名，比整条分享的标题准
        title = top["name"]
    files = await client.api.walk_share(share.share_id, token, root_fid=share.fid)
    if not files:
        # 链接指的也可能是个文件（当目录列当然是空的）：退回整条分享，只认它自己，
        # `rel_path` 照实带路径——这样转存时和"从根走"是同一套目录。
        everything = await client.api.walk_share(share.share_id, token, root_fid=root)
        same = [item for item in everything if item["share_fid"] == share.fid]
        if same:
            return title, same, root
    return title, files, share.fid


SHARE_TTL = 60.0


def share_ref_of(job: dict[str, Any]) -> ShareRef:
    provider = str(job.get("provider") or "")
    return ShareRef(
        provider=provider,
        label=provider_label(provider),
        share_id=str(job.get("share_id") or ""),
        pwd=str(job.get("share_pwd") or ""),
        url=str(job.get("share_url") or ""),
        fid=str(job.get("share_root_fid") or ""),
    )


async def job_share_files(
    state: AppState, job: dict[str, Any], *, max_age: float = SHARE_TTL
) -> tuple[str, list[dict[str, Any]]]:
    share = share_ref_of(job)
    if not share.share_id:
        raise ValueError("这条任务不是分享任务")
    key = f"{share.share_id}|{share.pwd}|{share.fid}"
    hit = state.share_lists.get(key)
    now = time.monotonic()
    if hit and now - hit[0] < max_age:
        return hit[1], hit[2]
    account = share_account(state.cfg, share.provider)
    if account is None:
        missing = {
            "aliyun": text.NO_ALIYUN_ACCOUNT,
            "tianyi": text.NO_TIANYI_ACCOUNT,
            "mobile": text.NO_YIYUN_ACCOUNT,
        }.get(share.provider, text.NO_QUARK_ACCOUNT)
        raise share_error(share.provider, missing)
    title, files, _root = await share_inspect(state, account, share)
    state.share_lists[key] = (now, title, files)
    return title, files


NAME_MAX = 120
BAD_NAME_CHARS = set('/\\:*?"<>|')
def job_name(state_: AppState, raw: Any) -> str:
    """建任务时校验名字。名字建好后不可改（见 `rename_job`）：它就是目录名。"""
    name = str(raw or "").strip()
    if not name:
        raise HTTPException(
            status_code=400,
            detail=(
                "任务名必填：起个名字，分享转存时云端目录就是「转存目录」/<任务名>/"
                "（转存目录在网盘齿轮里改，默认 pan_download）"
            ),
        )
    if len(name) > NAME_MAX:
        raise HTTPException(status_code=400, detail=f"任务名最多 {NAME_MAX} 个字")
    bad = sorted({ch for ch in name if ch in BAD_NAME_CHARS})
    if bad:
        raise HTTPException(
            status_code=400,
            detail=f"任务名里不能有 {' '.join(bad)}：它会变成网盘上的目录名",
        )
    for other in state_.store.list_jobs():
        if (other["name"] or "").strip() == name:
            raise HTTPException(
                status_code=400,
                detail=f"已经有同名任务「{name}」（{other['status']}），换一个——"
                "分享转存目录按任务名分，重名会互相覆盖",
            )
    return name

def free_name(state_: AppState, raw: Any) -> str:

    base = str(raw or "").strip() or "未命名任务"
    base = "".join("_" if ch in BAD_NAME_CHARS else ch for ch in base)[: NAME_MAX - 4]
    taken = {(job["name"] or "").strip() for job in state_.store.list_jobs()}
    if base not in taken:
        return base
    for i in range(2, 1000):
        candidate = f"{base} ({i})"
        if candidate not in taken:
            return candidate
    raise HTTPException(status_code=400, detail="同名任务太多，换一个名字")

COPY_SUFFIX = "-副本"
_COPY_SUFFIX_RX = re.compile(rf"{re.escape(COPY_SUFFIX)}(?: \(\d+\))?$")

def copy_name(state_: AppState, raw: Any) -> str:
    """复制任务时给新任务起的名：原名加「-副本」，再重名就往后退成「-副本 (2)」。

    复制出来还是一条要保存的新任务，所以这里只给一个不重名的建议值，用户改不改都行
    （保存时 `job_name` 还会照常校验一次）。复制一条副本时先把旧的后缀摘掉，
    否则多复制几次会攒出「xxx-副本-副本-副本」。
    """
    base = str(raw or "").strip() or "未命名任务"
    base = _COPY_SUFFIX_RX.sub("", base).strip() or "未命名任务"
    base = "".join("_" if ch in BAD_NAME_CHARS else ch for ch in base)
    taken = {(job["name"] or "").strip() for job in state_.store.list_jobs()}
    for i in range(1, 1000):
        tail = COPY_SUFFIX if i == 1 else f"{COPY_SUFFIX} ({i})"
        candidate = f"{base[: max(1, NAME_MAX - len(tail))]}{tail}"
        if candidate not in taken:
            return candidate
    raise HTTPException(status_code=400, detail="同名任务太多，换一个名字")

# 分享任务的老数据里没存 origin 链接时，按 provider 拼一条能重新认出来的（只用于复制表单）。
SHARE_LINK = {
    "quark": "https://pan.quark.cn/s/{share_id}",
    "aliyun": "https://www.alipan.com/s/{share_id}",
    "tianyi": "https://cloud.189.cn/t/{share_id}",
    "p115": "https://115.com/s/{share_id}",
    "mobile": "https://yun.139.com/shareweb/#/w/i/{share_id}",
    "baidu": "https://pan.baidu.com/s/{share_id}",
    "p123": "https://www.123pan.com/s/{share_id}",
}

def share_url_of(job: dict[str, Any]) -> str:
    """分享任务的来源链接：优先用建任务时存下的原文（子目录 `#/list/share/…` 也在里面）。"""

    url = str(job.get("share_url") or "").strip()
    if url:
        return url
    share_id = str(job.get("share_id") or "").strip()
    template = SHARE_LINK.get(str(job.get("provider") or "").strip())
    return template.format(share_id=share_id) if template and share_id else ""

def mount_path_of(cfg: Config, job: dict[str, Any]) -> str:
    """挂载任务在新建表单里的写法：挂载点 + 子路径，和用户当初粘的那条一样。"""

    mount = str(job.get("mount") or "").rstrip("/")
    if not mount:
        drive = cfg.drives.get(str(job.get("drive") or ""))
        mount = (drive.mount if drive else "").rstrip("/")
    subpath = str(job.get("subpath") or "").strip("/")
    if not mount:
        return ""
    return f"{mount}/{subpath}" if subpath else mount
