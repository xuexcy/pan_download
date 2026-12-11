"""网页里能改的配置。

`conf/pool.yaml` 是非密基线，网页保存的东西写进 `data/settings.json`（稀疏覆盖层 + 0600，含 Cookie/令牌，所以跟用户数据一起放 data/）。
两边分开的好处：手写 yaml 的注释不会被序列化冲掉；UI 只改一小块时也只落那一块。
"""

from __future__ import annotations

import json
import os
import uuid
from typing import Any

from . import auth, session_store
from ..api import providers
from ..api.shares import KNOWN_PROVIDERS, normalize_provider
from .config import (
    Config,
    ConfigError,
    apply_patch,
    config_path,
    deep_merge,
    read_overrides,
    read_raw,
    settings_path,
)


def mask(secret: str) -> str:
    """把密钥变成能贴到页面上、又不至于泄露的东西。"""
    secret = secret or ""
    if not secret:
        return ""
    if len(secret) <= 8:
        return "…" + secret[-2:]
    return f"{secret[:6]}…{secret[-4:]}"


def is_mask(value: Any, secret: str) -> bool:
    """页面把掩码原样提交回来时，表示"这格没改"。"""
    return isinstance(value, str) and bool(secret) and value == mask(secret)


def save_patch(patch: dict[str, Any], path: str | None = None) -> dict[str, Any]:
    """把补丁合进覆盖层并落盘。补丁里的 None 是墓碑（抹掉更底层的值）。"""
    target = settings_path(path)
    current = read_overrides(path)
    merged = apply_patch(current, patch)
    target.parent.mkdir(parents=True, exist_ok=True)
    # 带 pid + 随机后缀：两个浏览器同时保存时，各自的临时文件互不覆盖
    tmp = target.with_name(f"{target.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
    tmp.write_text(json.dumps(merged, ensure_ascii=False, indent=2, sort_keys=True), encoding="utf-8")
    os.chmod(tmp, 0o600)
    tmp.replace(target)
    return merged


def clear(path: str | None = None) -> None:
    """还原成 yaml 基线：删掉整个覆盖层。"""
    target = settings_path(path)
    if target.exists():
        target.unlink()


def view(cfg: Config) -> dict[str, Any]:
    """给 GET /api/config：密钥只回掩码，另外告诉页面"原来有没有"。"""
    return {
        "openlist": {
            "base_url": cfg.openlist_base_url,
            "token": mask(cfg.openlist_token),
            "has_token": bool(cfg.openlist_token),
            "timeout": cfg.openlist_timeout,
        },
        "pool": {
            "poll_interval": cfg.poll_interval,
            "max_attempts": cfg.max_attempts,
            "retry_backoff": cfg.retry_backoff,
            "queue_pause_threshold": cfg.queue_pause_threshold,
            "queue_resume_threshold": cfg.queue_resume_threshold,
        },
        "aria2": {
            "default": cfg.default_aria2,
            "profiles": [
                {
                    "name": conf.name,
                    "rpc_url": conf.rpc_url,
                    "secret": mask(conf.secret),
                    "has_secret": bool(conf.secret),
                    "dest_dir": conf.dest_dir,
                    "timeout": conf.timeout,
                }
                for conf in cfg.aria2.values()
            ],
        },
        "drives": [
            {
                "key": drive.key,
                "mount": drive.mount,
                "provider": drive.provider,
                "provider_code": drive.provider_code,
                "direct": drive.direct,
                "direct_supported": providers.supports_direct(drive.provider_code),
                "root_fid": drive.root_fid,
                "family_id": drive.family_id,
                "share_root": drive.share_root,
                "share_default": drive.share_default,
                # Cookie / refresh_token 只回掩码：页面能看到"填过没"，但拿不到原文
                "cookie": mask(drive.cookie),
                "has_cookie": bool(drive.cookie),
                "refresh_token": mask(drive.refresh_token),
                "has_refresh_token": bool(drive.refresh_token),
                "access_token": mask(drive.access_token),
                "has_access_token": bool(drive.access_token),
                "authorization": mask(drive.authorization),
                "has_authorization": bool(drive.authorization),
            }
            for drive in cfg.drives.values()
        ],
        "paths": {
            "config_file": str(config_path()),
            "override_file": str(settings_path()),
            "db_file": str(cfg.db_path),
        },
        # 访问码只回"有没有"和有效期：口令本身连掩码都不给，页面那一格永远是空的
        "access": {
            "enabled": bool(cfg.access_code_hash),
            "session_days": cfg.access_session_days,
        },
        # MCP 的 token 回掩码：够页面判断"配过没有"，又不足以被页面脚本原样吐出去
        "mcp": {
            "token": mask(cfg.mcp_token),
            "has_token": bool(cfg.mcp_token),
            "max_jobs": cfg.mcp_max_jobs,
        },
        # 进程日志（按天切）的保留天数；任务日志不按天清，所以这里没有它的天数
        "logs": {"dir": str(cfg.logs_dir), "keep_days": cfg.logs_keep_days},
    }


def _share_root(value: Any, key: str) -> str:
    """分享转存目录名：只允许一个目录名，空 = 用默认的 pan_download。

    它是「<挂载>/<这个名字>/<任务名>/」里的一环，所以不能含 /、不能是 . 或 ..，
    否则用户一填就等于把转存写到别处去了。
    """

    name = str(value or "").strip().strip("/").strip()
    if not name:
        return "pan_download"
    if "/" in name or "\\" in name or name in (".", ".."):
        raise ConfigError(f"网盘「{key}」的转存目录只能是一个目录名（不能带 / 或 ..）：{name}")
    if any(ch in name for ch in ': *?"<>|'):
        raise ConfigError(f'网盘「{key}」的转存目录里不能有 : * ? " < > | 这些字符：{name}')
    return name


def _share_default(value: Any, code: str, key: str) -> str:
    """分享默认下法：只在两条路都通的盘上开放「不转存」。

    选 direct 却是一家只能转存的盘（夸克 / 阿里），新建任务时会拿不到直链——
    与其等到取链那一刻报错，不如保存设置时就拒。
    """

    want = str(value or "").strip().lower()
    if want in ("", "transfer"):
        return want
    if want != "direct":
        raise ConfigError(f"网盘「{key}」的分享默认只能是转存或不转存：{want}")
    if not (providers.needs_transfer(code) and providers.supports_share_direct(code)):
        raise ConfigError(f"网盘「{key}」的分享只能先转存，没法默认成「不转存」")
    return want


def _num(
    value: Any,
    field: str,
    *,
    minimum: float,
    maximum: float | None = None,
    integer: bool = False,
) -> float | int:
    try:
        number = int(value) if integer else float(value)
    except (TypeError, ValueError) as exc:
        raise ConfigError(f"{field} 必须是数字") from exc
    if number < minimum:
        raise ConfigError(f"{field} 不能小于 {minimum}")
    if maximum is not None and number > maximum:
        raise ConfigError(f"{field} 不能大于 {maximum}")
    return number


def aria2_renames(items: Any, current: Config) -> list[tuple[str, str]]:
    """页面把套件名改掉时，列出 (旧名, 新名) 供落库后同步历史条目。"""
    renames: list[tuple[str, str]] = []
    if not isinstance(items, list):
        return renames
    for item in items:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        original = str(item.get("original") or "").strip() or name
        if name and original != name and original in current.aria2:
            renames.append((original, name))
    return renames


def _aria2_patch(items: Any, current: Config) -> dict[str, Any]:
    if not isinstance(items, list):
        raise ConfigError("aria2.profiles 必须是数组")
    existing = {conf.name: conf for conf in current.aria2.values()}
    patch: dict[str, Any] = {}
    seen: set[str] = set()
    for item in items:
        if not isinstance(item, dict):
            raise ConfigError("aria2.profiles 的每一项必须是对象")
        name = str(item.get("name") or "").strip()
        if not name:
            raise ConfigError("aria2 套件名不能为空")
        if name in seen:
            raise ConfigError(f"aria2 套件名「{name}」重复了")
        seen.add(name)
        original = str(item.get("original") or "").strip() or name
        if name in existing and name != original:
            raise ConfigError(f"aria2 套件名「{name}」已经有一个同名的了，换一个")
        old = existing.get(original) or existing.get(name)
        rpc_url = str(item.get("rpc_url") or "").strip()
        if not rpc_url.startswith(("http://", "https://")):
            raise ConfigError(f"aria2「{name}」的 rpc_url 必须以 http:// 或 https:// 开头")
        secret = item.get("secret")
        if old and (secret is None or secret == "" or is_mask(secret, old.secret)):
            secret = old.secret  # 留空或原样回传掩码都表示"不改"（要清空请改 conf/pool.yaml）
        patch[name] = {
            "rpc_url": rpc_url,
            "secret": str(secret or ""),
            "dest_dir": str(item.get("dest_dir") or "").strip(),
            "timeout": _num(
                item.get("timeout", 15), f"aria2「{name}」timeout", minimum=1, maximum=600
            ),
        }
    # 改名：旧键立墓碑，免得覆盖层里留着同名旧配置
    for item in items:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        original = str(item.get("original") or "").strip() or name
        if original != name and original in existing:
            patch[original] = None
    # 页面提交的是"当前这一整套"，所以被删掉的套件要在覆盖层里立墓碑
    for name in existing:
        if name not in seen and name not in patch:
            patch[name] = None
    return patch


def _drive_entry(item: dict[str, Any], key: str, current_drive: Any) -> dict[str, Any]:
    """校验并拼一块盘的补丁：整表保存和单盘保存共用这一份。

    单盘保存时页面只提交改过的字段，所以 `mount` / `provider` 没写就沿用现有值。
    """
    mount = str(item.get("mount") or (current_drive.mount if current_drive else "")).strip()
    if not mount.startswith("/"):
        raise ConfigError(f"网盘「{key}」的挂载路径必须以 / 开头")
    if "provider" in item:
        raw_provider = str(item.get("provider") or "").strip()
    else:
        raw_provider = current_drive.provider if current_drive else ""
    provider = normalize_provider(raw_provider)
    if provider and provider not in KNOWN_PROVIDERS:
        # 页面会把 key 派生出来的 provider_code 原样回传（本地盘 key=vol2 → "vol2"）。
        # 这种「provider 就是 key」的写法按「没填」处理：本地盘没有厂商，别因此存不了设置。
        if provider != normalize_provider(key):
            raise ConfigError(
                f"网盘「{key}」的 provider 不认识：{raw_provider}"
                f"（可选 {'、'.join(sorted(KNOWN_PROVIDERS))}；本地盘留空）"
            )
        provider = ""

    cookie_now = current_drive.cookie if current_drive else ""
    token_now = current_drive.refresh_token if current_drive else ""
    access_now = current_drive.access_token if current_drive else ""
    auth_now = current_drive.authorization if current_drive else ""
    direct_now = current_drive.direct if current_drive else False

    entry: dict[str, Any] = {
        "mount": mount.rstrip("/") or "/",
        "provider": provider,
    }
    if "direct" in item:
        direct = bool(item.get("direct"))
        if direct:
            # provider 没写时按 key 猜（DriveConf.provider_code 就是这么干的），
            # 否则 key=aliyun 不写 provider 也敢开直连，到取直链那一刻才炸。
            why = providers.direct_reason(provider or normalize_provider(key))
            if why:
                raise ConfigError(f"网盘「{key}」：{why}")
        entry["direct"] = direct
    if "family_id" in item:
        entry["family_id"] = str(item.get("family_id") or "").strip()
    if "root_fid" in item:
        entry["root_fid"] = str(item.get("root_fid") or "0").strip() or "0"
    if "share_root" in item:
        entry["share_root"] = _share_root(item.get("share_root"), key)
    if "share_default" in item:
        entry["share_default"] = _share_default(item.get("share_default"), provider or normalize_provider(key), key)
    if "cookie" in item:
        cookie = item.get("cookie")
        if cookie is not None and not is_mask(cookie, cookie_now):
            entry["cookie"] = str(cookie).strip()
    if "access_token" in item:
        token = item.get("access_token")
        if isinstance(token, str) and token.strip() and not is_mask(token, access_now):
            entry["access_token"] = token.strip()
    if "authorization" in item:
        value = item.get("authorization")
        if value is not None and not is_mask(value, auth_now):
            entry["authorization"] = str(value).strip()
    if "refresh_token" in item:
        token = item.get("refresh_token")
        if token is not None and not is_mask(token, token_now):
            entry["refresh_token"] = str(token).strip()

    # 直连只能用本项目自己填的凭据：没有就拒，别等到取直链那一刻才炸。
    cookie_now = entry.get("cookie", cookie_now)
    token_now = entry.get("refresh_token", token_now)
    direct_now = entry.get("direct", direct_now)
    code = provider or normalize_provider(key)
    if direct_now and code == "quark" and not cookie_now:
        raise ConfigError(f"网盘「{key}」：直连要用本项目自己填的 Cookie，先点齿轮填一条")
    if direct_now and code == "aliyun" and not token_now:
        raise ConfigError(
            f"网盘「{key}」：直连要先登录阿里云盘（齿轮里扫码），没登录就只能走 OpenList 流量"
        )
    if direct_now and code == "tianyi":
        saved = session_store.load(code)
        logged_in = bool(saved) or bool(access_now or token_now)
        if not logged_in:
            raise ConfigError(
                f"网盘「{key}」：直连要先扫码登录天翼云盘（齿轮里扫码），没登录就只能走 OpenList 流量"
            )
    if direct_now and code == "mobile":
        if not entry.get("authorization", auth_now):
            raise ConfigError(f"网盘「{key}」：直连要先扫码登录移动云盘")
    return entry


def _drives_patch(items: Any, current: Config) -> dict[str, Any]:
    """整表保存：提交的就是全部盘，没出现的盘写成墓碑（等于删掉）。"""
    if not isinstance(items, list):
        raise ConfigError("drives 必须是数组")
    existing = {drive.key: drive for drive in current.drives.values()}
    patch: dict[str, Any] = {}
    for item in items:
        if not isinstance(item, dict):
            raise ConfigError("drives 的每一项必须是对象")
        key = str(item.get("key") or "").strip()
        if not key:
            raise ConfigError("网盘 key 不能为空")
        patch[key] = _drive_entry(item, key, existing.get(key))
    for key in existing:
        if key not in patch:
            patch[key] = None
    return patch


def patch_drive(key: str, item: Any, current: Config) -> dict[str, Any]:
    """单块盘的保存：只写这一行，别的盘一动不动（不发墓碑）。

    齿轮里点保存走这条：页面只提交弹窗里改过/填过的字段。
    """
    if not isinstance(item, dict):
        raise ConfigError("网盘设置必须是对象")
    name = str(key or "").strip()
    if not name:
        raise ConfigError("网盘 key 不能为空")
    drive = {drive.key: drive for drive in current.drives.values()}.get(name)
    if drive is None:
        raise ConfigError(f"没有网盘「{name}」")
    return {"drives": {name: _drive_entry(item, name, drive)}}


def normalize(body: dict[str, Any], current: Config) -> dict[str, Any]:
    """把页面提交的东西校验成一份可以落盘的补丁。不认识/没改的字段直接不写。"""
    if not isinstance(body, dict):
        raise ConfigError("请求体必须是对象")
    patch: dict[str, Any] = {}

    if "openlist" in body and isinstance(body["openlist"], dict):
        ol = body["openlist"]
        section: dict[str, Any] = {}
        if "base_url" in ol:
            base_url = str(ol.get("base_url") or "").strip().rstrip("/")
            if not base_url.startswith(("http://", "https://")):
                raise ConfigError("OpenList 地址必须以 http:// 或 https:// 开头")
            section["base_url"] = base_url
        if "token" in ol:
            token = ol.get("token")
            if token is not None and not is_mask(token, current.openlist_token) and token != "":
                section["token"] = str(token)
        if "timeout" in ol:
            section["timeout"] = _num(ol.get("timeout"), "OpenList 超时", minimum=1, maximum=600)
        if section:
            patch["openlist"] = section

    if "pool" in body and isinstance(body["pool"], dict):
        pool = body["pool"]
        section = {}
        # 上限是防手滑：轮询 1 小时、超时 10 分钟、并发 64 已经远超合理区间
        for field_name, minimum, maximum, integer in (
            ("poll_interval", 1, 3600, False),
            ("queue_pause_threshold", 1, 10000, True),
            ("queue_resume_threshold", 0, 10000, True),
            ("max_attempts", 1, 100, True),
            ("retry_backoff", 0, 86400, False),
        ):
            if field_name in pool:
                section[field_name] = _num(
                    pool[field_name], field_name, minimum=minimum, maximum=maximum, integer=integer
                )
        if section:
            patch["pool"] = section

    if "logs" in body and isinstance(body["logs"], dict):
        logs = body["logs"]
        section = {}
        if "keep_days" in logs:
            section["keep_days"] = _num(logs["keep_days"], "日志保留天数", minimum=1, maximum=3650, integer=True)
        if "dir" in logs:
            # 目录只做"非空"检查：写不进去是运行期的事，别在保存设置这一步判死
            logs_dir = str(logs.get("dir") or "").strip()
            if not logs_dir:
                raise ConfigError("日志目录不能为空")
            section["dir"] = logs_dir
        if section:
            patch["logs"] = section

    aria2_patch: dict[str, Any] = {}
    if "aria2" in body and isinstance(body["aria2"], dict):
        aria2_body = body["aria2"]
        if "profiles" in aria2_body:
            aria2_patch["profiles"] = _aria2_patch(aria2_body["profiles"], current)
        if "default" in aria2_body:
            default = str(aria2_body.get("default") or "")
            # 改名后默认套件要跟着走，否则默认指向一个已经不存在的名字
            for old, new in aria2_renames(aria2_body.get("profiles"), current):
                if default == old:
                    default = new
            aria2_patch["default"] = default
        if aria2_patch:
            patch["aria2"] = aria2_patch

    if "drives" in body:
        patch["drives"] = _drives_patch(body["drives"], current)

    if "mcp" in body and isinstance(body["mcp"], dict):
        m = body["mcp"]
        section: dict[str, Any] = {}
        token = str(m.get("token") or "").strip()
        clear = bool(m.get("clear"))
        if clear and token and not is_mask(token, current.mcp_token):
            raise ConfigError("要么换新 token，要么关掉 MCP，两件事别一起做")
        if token and not is_mask(token, current.mcp_token):
            if len(token) < 16:
                raise ConfigError("MCP token 至少 16 个字符（这是 agent 的唯一凭据）")
            if len(token) > 128:
                raise ConfigError("MCP token 最多 128 个字符")
            section["token"] = token
        elif clear:
            if not current.mcp_token:
                raise ConfigError("现在没开 MCP，不用关")
            section["token"] = None
        if "max_jobs" in m:
            section["max_jobs"] = _num(m.get("max_jobs"), "MCP 同时任务上限", minimum=1, maximum=1000, integer=True)
        if section:
            patch["mcp"] = section

    if "access" in body and isinstance(body["access"], dict):
        access = body["access"]
        section: dict[str, Any] = {}
        code = str(access.get("code") or "").strip()
        clear = bool(access.get("clear"))
        if clear and code:
            raise ConfigError("要么换成新访问码，要么关掉访问码，两件事别一起做")
        if code:
            if len(code) < 4:
                raise ConfigError("访问码至少 4 个字符")
            if len(code) > 64:
                raise ConfigError("访问码最多 64 个字符")
            # 换码顺带换签名密钥：其它设备上的登录立刻失效，不靠"等它过期"
            section["code_hash"] = auth.hash_code(code)
            section["secret"] = auth.new_secret()
        elif clear:
            if not current.access_code_hash:
                raise ConfigError("现在没开访问码，不用关")
            section["code_hash"] = None
            section["secret"] = None
        if "session_days" in access:
            days = _num(access.get("session_days"), "可访问天数", minimum=1)
            if days > 365:
                raise ConfigError("可访问天数最多 365")
            section["session_days"] = days
        if section:
            patch["access"] = section

    return patch


def candidate_raw(patch: dict[str, Any]) -> dict[str, Any]:
    """把补丁叠到 yaml + 现有覆盖层上，得到一份"保存之后会读到的配置树"。"""
    return deep_merge(read_raw(), apply_patch(read_overrides(), patch))
