"""配置加载。

优先级：代码默认值 < `conf/pool.yaml`（非密基线） < `data/settings.json`（网页写下的覆盖层，含凭据） < 环境变量。
网页只把"动过的键"写进覆盖层（稀疏），所以手写 yaml 的注释不会因为点了一次保存就消失。
删除一个键用 `null` 当墓碑：合并时把这一层抹掉，露出 yaml 里的原值。
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

PANDL_DIR = Path(__file__).resolve().parent.parent  # src/server/pandl
SRC_DIR = PANDL_DIR.parents[1]  # src：后端 src/server、前端 src/web 各占一半
REPO_ROOT = SRC_DIR.parent  # 仓库根：conf/（系统设置）、data/（用户数据）、src/ 都挂在这
CONF_DIR = REPO_ROOT / "conf"  # 只放非密基线：pool.yaml（地址、阈值、容量这些能进文档的东西）
DATA_DIR = REPO_ROOT / "data"  # 用户数据：SQLite 任务库、日志、以及网页写下的覆盖层
DEFAULT_CONFIG_PATH = CONF_DIR / "pool.yaml"
# 覆盖层里有 Cookie / 令牌 / 访问码口令摘要，属于"凭据"而不是"配置"：
# 跟着 data/ 走（不进版本库、部署时也不搬到 NAS 上），conf/ 里只有能公开的基线。
DEFAULT_SETTINGS_PATH = DATA_DIR / "settings.json"
WEB_DIR = SRC_DIR / "web"


class ConfigError(RuntimeError):
    """配置缺失或格式错误，重试不可能成功。"""


@dataclass(frozen=True)
class DriveConf:
    """一个网盘的接入配置。

    mount 是它在 OpenList 里的挂载路径（本项目只读，不会新建存储）。
    """

    key: str
    mount: str
    provider: str = ""  # aliyun / quark / tianyi / p115 / mobile / baidu / p123；空则按 key 猜
    # 直链模式：不走 OpenList，直接拿网盘官方的下载地址（夸克 / 阿里 / 天翼 / 移动）
    direct: bool = False
    cookie: str = ""  # 直链要的网页登录 Cookie
    refresh_token: str = ""  # 扫码登录换来的长期凭据（阿里云盘 / 天翼云盘）
    access_token: str = ""  # 天翼云盘：扫码登录时一并给的会话凭据，用来换 sessionKey
    authorization: str = ""  # 移动云盘：扫码换来的 pc:手机号:令牌（base64）
    root_fid: str = "0"  # 目录 fid；空/0 = 网盘根目录
    # 天翼家庭云：家庭编号（存储配置里的 family_id）。填了就走家庭云那套路径，
    # 空着就是自家盘。家庭云和自家盘是两套接口，root_fid 也各算各的。
    family_id: str = ""
    # 分享转存的根目录名：建在「OpenList 挂载点对应的那个网盘目录」下面，
    # 于是转存副本在 NAS 上就是 <挂载>/<share_root>/<任务名>/，而不是账号根。
    share_root: str = "pan_download"
    # 这家盘的分享默认怎么下："" 按厂商说法（要转存就转存），"transfer" 先转存，
    # "direct" 不转存直接取链。只有两条路都通的盘（天翼、移动云盘）才有得选。
    share_default: str = ""

    @property
    def provider_code(self) -> str:
        """这个盘是哪家网盘。没写 provider 就按 key 猜（aliyun/189cloud/139yun 都能认）。"""

        from ..api.shares import normalize_provider

        return normalize_provider(self.provider or self.key)



@dataclass(frozen=True)
class Aria2Conf:
    """一套 aria2。

    dest_dir 是 aria2 所在机器上的落盘根目录（远端就是容器内路径）。
    """

    name: str
    rpc_url: str
    secret: str = ""
    dest_dir: str = ""
    timeout: float = 15.0


@dataclass
class Config:
    openlist_base_url: str
    openlist_token: str
    openlist_timeout: float = 20.0
    db_path: Path = field(default_factory=lambda: DATA_DIR / "pool.db")
    poll_interval: float = 5.0
    # **并发和总量都不在这里**：同一个文件开几条连接、同时跑几个文件、一次塞多少，都是 aria2
    # 自己的事（`max-concurrent-downloads`），本项目只负责把文件递过去、再盯着它。
    # aria2 排队阈值（跟 quark_auto_download 的叫法一致）：排队数到 pause 就暂停提交新文件，
    # 回落到 resume 以下再恢复——滞回，别在阈值上来回抖
    queue_pause_threshold: int = 200
    queue_resume_threshold: int = 100
    max_attempts: int = 3
    retry_backoff: float = 30.0
    default_aria2: str = ""
    aria2: dict[str, Aria2Conf] = field(default_factory=dict)
    drives: dict[str, DriveConf] = field(default_factory=dict)
    # 访问码：只留哈希与签名密钥（页面里看不到口令本身），空哈希 = 没开门
    access_code_hash: str = ""
    access_secret: str = ""
    access_session_days: float = 7.0
    # MCP：给 agent 用的接口，挂在 /mcp。token 为空 = 不挂载（跟访问码一样"没配就没有"）——
    # 它跟访问码是两套东西：访问码是给人开网页的，token 是给 agent 调工具的，互相不认。
    mcp_token: str = ""
    # 同时在跑的任务上限：agent 一发疯能一口气堆几十条，网页上看得见但点不过来
    mcp_max_jobs: int = 50
    # 数据目录：任务日志、进程日志都往这儿写。logs_keep_days 只管「按日切分的进程日志」，
    # 任务日志跟着任务记录一起留（那是这个任务的病历，不按天清）。
    logs_dir: Path = field(default_factory=lambda: DATA_DIR / "logs")
    logs_keep_days: int = 15

    def drive(self, key: str) -> DriveConf:
        if key not in self.drives:
            raise ConfigError(f"未配置网盘 {key!r}，可选：{', '.join(self.drives) or '（空）'}")
        return self.drives[key]

    def aria2_conf(self, name: str = "") -> Aria2Conf:
        key = name or self.default_aria2
        if not key or key not in self.aria2:
            raise ConfigError(f"未配置 aria2 {key!r}，可选：{', '.join(self.aria2) or '（空）'}")
        return self.aria2[key]


def _share_default(value: Any, key: str) -> str:
    """分享默认下法：空 = 按厂商说法，transfer = 先转存，direct = 不转存直接取链。

    只在「两条路都通」的盘上有意义；这里只校验取值，能不能这么选由 settings 层盯着。
    """

    want = str(value or "").strip().lower()
    if want in ("", "transfer", "direct"):
        return want
    raise ConfigError(f"网盘「{key}」的 share_default 只能是 transfer 或 direct：{want}")


def _as_float(value: Any, default: float) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _as_int(value: Any, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def config_path(path: str | Path | None = None) -> Path:
    return Path(path or os.environ.get("PAN_DL_CONFIG") or DEFAULT_CONFIG_PATH)


def settings_path(path: str | Path | None = None) -> Path:
    return Path(path or os.environ.get("PAN_DL_SETTINGS") or DEFAULT_SETTINGS_PATH)


def web_dir(path: str | Path | None = None) -> Path:
    """前端静态资源目录（仓库里的 src/web）；PAN_DL_WEB_DIR 可整体指到别处。"""
    return Path(path or os.environ.get("PAN_DL_WEB_DIR") or WEB_DIR)


def deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    """override 覆盖 base；override 里的 None 表示"把 base 的这一项删掉"。"""
    out = dict(base)
    for key, value in (override or {}).items():
        if value is None:
            out.pop(key, None)
        elif isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = deep_merge(out[key], value)
        else:
            out[key] = value
    return out


def apply_patch(base: dict[str, Any], patch: dict[str, Any]) -> dict[str, Any]:
    """像 deep_merge，但 None **原样写进去**（存的是墓碑本身，不是删除）。

    覆盖层要能跨多次保存记住"这里被删过"，所以墓碑必须留在文件里；
    真正的删除发生在读取时（`deep_merge(基线, 覆盖层)` 把 None 当作 pop）。
    """
    out = dict(base or {})
    for key, value in (patch or {}).items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = apply_patch(out[key], value)
        else:
            out[key] = value
    return out


def read_raw(path: str | Path | None = None) -> dict[str, Any]:
    cfg_path = config_path(path)
    if not cfg_path.exists():
        raise ConfigError(f"配置文件不存在：{cfg_path}（可从 conf/pool.example.yaml 复制）")
    raw = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}
    if not isinstance(raw, dict):
        raise ConfigError(f"配置文件顶层必须是映射：{cfg_path}")
    return raw


def read_overrides(path: str | Path | None = None) -> dict[str, Any]:
    """读网页写下的覆盖层；坏文件当作空，不让一个手滑的 JSON 把服务卡死。"""
    target = settings_path(path)
    if not target.exists():
        return {}
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def build_config(raw: dict[str, Any]) -> Config:
    ol = raw.get("openlist") or {}
    base_url = str(os.environ.get("PAN_DL_OPENLIST_URL") or ol.get("base_url") or "").rstrip("/")
    token = str(os.environ.get("PAN_DL_OPENLIST_TOKEN") or ol.get("token") or "")
    if not base_url:
        raise ConfigError("缺 openlist.base_url")

    pool = raw.get("pool") or {}
    db_path = Path(pool.get("db_path") or DATA_DIR / "pool.db").expanduser()
    if not db_path.is_absolute():
        # yaml 里写 data/pool.db 这种相对路径时按仓库根解释，不跟着启动时的 CWD 跑
        db_path = REPO_ROOT / db_path

    aria2_raw = raw.get("aria2") or {}
    profiles_raw = aria2_raw.get("profiles") or {}
    aria2: dict[str, Aria2Conf] = {}
    for name, item in profiles_raw.items():
        item = item or {}
        aria2[str(name)] = Aria2Conf(
            name=str(name),
            rpc_url=str(os.environ.get(f"PAN_DL_ARIA2_{name}_URL") or item.get("rpc_url") or ""),
            secret=str(os.environ.get(f"PAN_DL_ARIA2_{name}_SECRET") or item.get("secret") or ""),
            dest_dir=str(item.get("dest_dir") or ""),
            timeout=_as_float(item.get("timeout"), 15.0),
        )

    access = raw.get("access") or {}
    mcp = raw.get("mcp") or {}
    logs = raw.get("logs") or {}
    logs_dir = Path(logs.get("dir") or DATA_DIR / "logs").expanduser()
    if not logs_dir.is_absolute():
        logs_dir = REPO_ROOT / logs_dir

    drives_raw = raw.get("drives") or {}
    drives: dict[str, DriveConf] = {}
    for key, item in drives_raw.items():
        item = item or {}
        mount = str(item.get("mount") or "").strip()
        if not mount:
            raise ConfigError(f"网盘 {key} 缺 mount")
        env_cookie = os.environ.get(f"PAN_DL_DRIVE_{str(key).upper()}_COOKIE")
        drives[str(key)] = DriveConf(
            key=str(key),
            mount=mount.rstrip("/") or "/",
            provider=str(item.get("provider") or "").strip().lower(),
            direct=bool(item.get("direct", False)),
            cookie=str(env_cookie or item.get("cookie") or ""),
            refresh_token=str(
                os.environ.get(f"PAN_DL_DRIVE_{str(key).upper()}_REFRESH_TOKEN")
                or item.get("refresh_token")
                or ""
            ),
            access_token=str(
                os.environ.get(f"PAN_DL_DRIVE_{str(key).upper()}_ACCESS_TOKEN")
                or item.get("access_token")
                or ""
            ),
            authorization=str(
                os.environ.get(f"PAN_DL_DRIVE_{key.upper()}_AUTHORIZATION")
                or item.get("authorization")
                or ""
            ),
            root_fid=str(item.get("root_fid") or "0").strip() or "0",
            family_id=str(item.get("family_id") or "").strip(),
            share_root=str(item.get("share_root") or "").strip().strip("/") or "pan_download",
            share_default=_share_default(item.get("share_default"), str(key)),
        )

    cfg = Config(
        openlist_base_url=base_url,
        openlist_token=token,
        openlist_timeout=_as_float(ol.get("timeout"), 20.0),
        db_path=db_path,
        poll_interval=_as_float(pool.get("poll_interval"), 5.0),
        queue_pause_threshold=_as_int(pool.get("queue_pause_threshold"), 200),
        queue_resume_threshold=_as_int(pool.get("queue_resume_threshold"), 100),
        max_attempts=_as_int(pool.get("max_attempts"), 3),
        retry_backoff=_as_float(pool.get("retry_backoff"), 30.0),
        default_aria2=str(aria2_raw.get("default") or (next(iter(aria2), ""))),
        aria2=aria2,
        drives=drives,
        access_code_hash=str(access.get("code_hash") or ""),
        access_secret=str(access.get("secret") or ""),
        access_session_days=_as_float(access.get("session_days"), 7.0),
        mcp_token=str(os.environ.get("PAN_DL_MCP_TOKEN") or mcp.get("token") or ""),
        mcp_max_jobs=_as_int(mcp.get("max_jobs"), 50),
        logs_dir=logs_dir,
        logs_keep_days=_as_int(logs.get("keep_days"), 15),
    )
    return cfg


def load_config(path: str | Path | None = None) -> Config:
    raw = deep_merge(read_raw(path), read_overrides())
    cfg = build_config(raw)
    cfg.db_path.parent.mkdir(parents=True, exist_ok=True)
    return cfg
