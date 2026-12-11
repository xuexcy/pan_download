"""分享链接解析：从一条链接里认出是哪个网盘、分享 ID、提取码。

为什么要单独一层：
- 网页上不该让人先选"这是哪个网盘"，链接本身就写着；选错只会得到一条看不懂的报错。
- 各家链接形态差别很大（有的把 ID 放路径、有的放 query、移动云盘还塞在 # 后面），
  所以按域名分派、各自提取，比一串全局正则好维护。

这里只做"读链接"，不发任何网络请求——能不能下是后面适配器的事。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Callable
from urllib.parse import parse_qs, urlsplit


class ShareError(ValueError):
    """链接认不出来。message 是给人看的中文。"""


@dataclass(frozen=True)
class ShareRef:
    provider: str  # aliyun / quark / tianyi / p115 / mobile / baidu / p123
    label: str  # 阿里云盘
    share_id: str
    pwd: str
    url: str
    kind: str = "share"  # share | path（直接给了已挂载目录）
    # 链接指到分享里的某个子目录时，这一层就是"树根"：只列它下面的东西，
    # 转存也不再套一层目录名。夸克是 #/list/share/<fid> 这种形态。
    fid: str = ""

    @property
    def has_pwd(self) -> bool:
        return bool(self.pwd)


@dataclass(frozen=True)
class _Parts:
    host: str
    path: str
    query: dict[str, list[str]]
    fragment: str


@dataclass(frozen=True)
class Provider:
    code: str
    label: str
    hosts: tuple[str, ...]
    extract: Callable[[_Parts], str | None]
    pwd_keys: tuple[str, ...] = ("pwd", "password", "passcode", "p")


def _path(pattern: str) -> Callable[[_Parts], str | None]:
    rx = re.compile(pattern)

    def extract(parts: _Parts) -> str | None:
        found = rx.search(parts.path)
        return found.group(1) if found else None

    return extract


def _first_qs(keys: tuple[str, ...]) -> Callable[[_Parts], str | None]:
    def extract(parts: _Parts) -> str | None:
        for key in keys:
            values = parts.query.get(key)
            if values and values[0].strip():
                return values[0].strip()
        return None

    return extract


def _tianyi(parts: _Parts) -> str | None:
    """天翼有两种：/web/share?code=xxx 和 /t/xxxx。"""

    from_query = _first_qs(("code",))(parts)
    if from_query:
        return from_query
    return _path(r"^/t/([A-Za-z0-9]+)")(parts)


def _mobile(parts: _Parts) -> str | None:
    """移动云盘把 ID 放在 hash 里：/shareweb/#/w/i/<id>，query 里没有。"""

    found = re.search(r"/w/i/([A-Za-z0-9]+)", parts.fragment)
    if found:
        return found.group(1)
    return _path(r"/w/i/([A-Za-z0-9]+)")(parts)


def _p115(parts: _Parts) -> str | None:
    """115 老链接把提取码放在 #password=xxxx，新链接用 ?password=。"""

    found = _path(r"^/s/([A-Za-z0-9]+)")(parts)
    return found


PROVIDERS: tuple[Provider, ...] = (
    Provider("aliyun", "阿里云盘", ("alipan.com", "aliyundrive.com"), _path(r"^/s/([A-Za-z0-9]+)")),
    Provider("quark", "夸克网盘", ("pan.quark.cn", "quark.cn"), _path(r"^/s/([A-Za-z0-9]+)")),
    Provider("tianyi", "天翼云盘", ("cloud.189.cn",), _tianyi),
    Provider("p115", "115 网盘", ("115.com", "115cdn.com", "anxia.com"), _p115, ("password", "pwd")),
    Provider("mobile", "移动云盘", ("yun.139.com", "caiyun.139.com"), _mobile),
    Provider("baidu", "百度网盘", ("pan.baidu.com", "yun.baidu.com"), _path(r"^/s/([A-Za-z0-9_-]+)")),
    Provider("p123", "123 云盘", ("123pan.com", "123684.com", "123865.com", "123912.com"), _path(r"^/s/([A-Za-z0-9-]+)")),
)

_BY_CODE = {p.code: p for p in PROVIDERS}
KNOWN_PROVIDERS = tuple(p.code for p in PROVIDERS)

# 网盘 key 常见写法和 provider 的对应（配置里没写 provider 时按这个猜）
KEY_ALIASES = {
    "aliyun": "aliyun",
    "alipan": "aliyun",
    "aliyundrive": "aliyun",
    "quark": "quark",
    "tianyi": "tianyi",
    "189cloud": "tianyi",
    "189": "tianyi",
    "p115": "p115",
    "115": "p115",
    "mobile": "mobile",
    "139yun": "mobile",
    "139": "mobile",
    "baidu": "baidu",
    "p123": "p123",
    "123": "p123",
}

_URL_RX = re.compile(r"https?://[^\s，,、\"'）)]+")
_PWD_RX = re.compile(r"(?:提取码|访问码|密码|pwd|password)\s*[:：=]?\s*([A-Za-z0-9]{4,6})", re.IGNORECASE)


def provider_label(code: str) -> str:
    provider = _BY_CODE.get(code)
    return provider.label if provider else code


def normalize_provider(value: str) -> str:
    """把配置里的 provider 写法归一（aliyundrive → aliyun）。"""

    text = (value or "").strip().lower()
    return KEY_ALIASES.get(text, text)


_FID_IN_FRAGMENT = re.compile(r"/share/([0-9A-Za-z]{16,})")


def _fid_of_fragment(parts: _Parts) -> str:
    """夸克网页点进某个文件夹再复制链接：#/list/share/<fid>。挖出来当树根用。"""

    found = _FID_IN_FRAGMENT.search(parts.fragment or "")
    return found.group(1) if found else ""


def _parts_of(url: str) -> _Parts:
    split = urlsplit(url)
    return _Parts(host=(split.hostname or "").lower(), path=split.path or "/",
                  query=parse_qs(split.query), fragment=split.fragment or "")


def _match_host(host: str, provider: Provider) -> bool:
    return any(host == h or host.endswith("." + h) for h in provider.hosts)


def split_link(text: str) -> tuple[str, str]:
    """从一段粘贴文本里挑出链接和提取码。

    用户经常是把「链接：xxx 提取码：abcd」整段粘进来，不该逼他自己拆。
    """

    url_match = _URL_RX.search(text or "")
    url = url_match.group(0).rstrip("。.,;") if url_match else ""
    pwd_match = _PWD_RX.search(text or "")
    return url, (pwd_match.group(1) if pwd_match else "")


def parse_share(text: str, pwd: str = "") -> ShareRef:
    """认出链接属于哪个网盘。认不出就抛 ShareError（带中文原因）。"""

    url, text_pwd = split_link(text)
    if not url:
        raise ShareError("没有认出链接，请粘贴以 http 开头的分享链接")
    parts = _parts_of(url)
    provider = next((p for p in PROVIDERS if _match_host(parts.host, p)), None)
    if provider is None:
        known = "、".join(p.label for p in PROVIDERS)
        raise ShareError(f"暂不认识的网盘域名：{parts.host}（目前支持 {known}）")
    share_id = provider.extract(parts)
    if not share_id:
        raise ShareError(f"{provider.label}链接里没找到分享 ID，请检查链接是否完整")
    found_pwd = pwd.strip()
    if not found_pwd:
        for key in provider.pwd_keys:
            values = parts.query.get(key)
            if values and values[0].strip():
                found_pwd = values[0].strip()
                break
    if not found_pwd and parts.fragment:
        fragment_query = parse_qs(parts.fragment.lstrip("#"))
        for key in provider.pwd_keys:
            values = fragment_query.get(key)
            if values and values[0].strip():
                found_pwd = values[0].strip()
                break
    if not found_pwd:
        found_pwd = text_pwd
    fid = _fid_of_fragment(parts) if provider.code == "quark" else ""
    return ShareRef(
        provider=provider.code, label=provider.label, share_id=share_id,
        pwd=found_pwd, url=url, fid=fid,
    )
